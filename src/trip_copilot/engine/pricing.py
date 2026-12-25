"""Quote-local arithmetic. No price, tax, stock or baggage lookup by product name."""

from dataclasses import dataclass, field
from typing import TypedDict

from ..models import (
    MAX_FEN,
    Bundle,
    Charge,
    PriceDisplayState,
    Quote,
    StayOffer,
    Transfer,
    TransportOffer,
    TripQuery,
)

DIRECTION = {"out": "去程", "back": "返程"}
SLOTS = {
    "out_start": "去程到站接驳",
    "out_end": "去程到店接驳",
    "back_start": "返程到站接驳",
    "back_end": "返程回家接驳",
}

Product = TransportOffer | StayOffer | Bundle


@dataclass(slots=True)
class Bill:
    charges: list[Charge] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    reference_fen: int | None = None
    reference_detail: str = ""
    known: int = 0
    estimates: int = 0
    has_estimates: bool = False

    def add(self, label: str, amount: int, estimated: bool, source: str, detail: str):
        if estimated:
            self.has_estimates = True
            self.estimates += amount
        else:
            self.known += amount
        if amount <= MAX_FEN:
            self.charges.append(
                Charge(
                    label=label,
                    amount_fen=amount,
                    estimated=estimated,
                    source=source,
                    detail=detail,
                )
            )


def display_state(total: int | None, estimated: bool, reference: int | None) -> PriceDisplayState:
    if total is not None:
        return "estimated" if estimated else "verified"
    return "reference_only" if reference is not None else "unpriced"


class ReferenceSummary(TypedDict, total=False):
    reference_subtotal_fen: int
    reference_covered_items: list[str]
    reference_missing_items: list[str]
    reference_assumptions: list[str]


def reference_summary(
    bills: list[Bill], charges: list[Charge], missing: list[str]
) -> ReferenceSummary:
    fares = [bill for bill in bills if bill.reference_fen is not None]
    if not fares:
        return {"reference_missing_items": missing}
    subtotal = sum(b.reference_fen for b in fares)
    if subtotal > MAX_FEN:
        missing.append("票面参考小计超过金额上限，请单独核对票价和人数")
        return {"reference_missing_items": missing}
    assumptions = ["按单人票面价乘成人数，假设每人同价。未计行李加价，同价库存待核实。"]
    if charges:
        assumptions.append("账单已列费用另计，不含在参考小计内。")
    return {
        "reference_subtotal_fen": subtotal,
        "reference_covered_items": [b.reference_detail for b in fares],
        "reference_missing_items": missing,
        "reference_assumptions": assumptions,
    }


def yuan(fen: int) -> str:
    return f"{fen // 100}.{fen % 100:02d}"


def product_label(item: Product) -> str:
    if isinstance(item, TransportOffer):
        return DIRECTION[item.direction] + "票"
    if isinstance(item, StayOffer):
        return "住宿"
    return "往返套餐" if item.stay_id else "往返联票"


def coverage_error(query: TripQuery, item: Product) -> str | None:
    """Reject extrapolation of a quote covering a different party or stay."""
    q = item.quote
    if q.adults is not None and q.adults != query.adults:
        return "报价人数与出行人数不符"
    if isinstance(item, StayOffer) or isinstance(item, Bundle) and item.stay_id:
        if q.rooms is not None and q.rooms != query.rooms:
            return "报价间数与所需房间不符"
        if q.nights is not None and q.nights != query.nights:
            return "报价晚数与住宿晚数不符"
    return None


def _charge(bill: Bill, q: Quote, label: str, amount: int, detail: str, estimated: bool) -> None:
    bill.add(label, amount, estimated, q.source, f"{detail} · {q.id} · {q.observed_at.isoformat()}")


def _base(query: TripQuery, item: Product, bill: Bill, label: str) -> None:
    q = item.quote
    stay = isinstance(item, StayOffer)
    lodging = stay or isinstance(item, Bundle) and item.stay_id
    if q.basis == "lead":
        if isinstance(item, TransportOffer) and q.unit == "person" and q.amount_fen:
            bill.reference_fen = q.amount_fen * query.adults
            bill.reference_detail = f"{label}面价 {yuan(q.amount_fen)} 元 × {query.adults} 人"
            bill.missing.append(f"{label}税费及同价余量待核实")
        elif stay:
            bill.missing.append(f"缺少 {query.rooms} 间 {query.nights} 晚的房费及税费")
        else:
            bill.missing.append(f"{label}缺少可核对的全程报价")
        return
    if q.unit in ("unknown", "first_night") or (
        not stay and q.unit in ("room_night", "nightly_average")
    ):
        bill.missing.append(f"{label}仅有首夜价或计价单位不明，无法计算全程")
        return
    if q.unit == "group" and q.adults is None:
        bill.missing.append(f"{label}全团报价覆盖人数不明")
        return
    if lodging and q.unit in ("person", "group"):
        dated = stay and item.checkin == query.checkin and item.checkout == query.checkout
        if q.rooms is None or q.nights is None and not dated:
            bill.missing.append(f"{label}全程报价覆盖间数或晚数不明")
            return

    estimated = q.basis == "estimate"
    if q.unit == "person":
        factor, units = query.adults, f"{query.adults} 人"
    elif q.unit == "group":
        factor, units = 1, f"全团 {query.adults} 人，计 1 次"
    else:
        factor, units = query.rooms * query.nights, f"{query.rooms} 间 × {query.nights} 晚"

    if stay and item.nightly_fen and (q.unit != "group" or q.amount_fen is None):
        if len(item.nightly_fen) != query.nights:
            bill.missing.append("住宿逐晚报价未覆盖全部晚数")
            return
        for day, price in enumerate(item.nightly_fen, 1):
            _charge(
                bill,
                q,
                f"住宿第 {day} 晚",
                price * query.rooms,
                f"{yuan(price)} 元 × {query.rooms} 间",
                estimated,
            )
    elif q.amount_fen is None:
        bill.missing.append(f"{label}缺价")
    elif q.unit == "nightly_average" and q.tax_included is not True:
        bill.missing.append("住宿均价未明确含税，无法估算全程")
        return
    else:
        if q.unit == "nightly_average":
            estimated = True
            units += "（含税均价，可能有舍入差异）"
        if lodging and q.unit in ("person", "group"):
            units += f" · {query.rooms} 间 {query.nights} 晚"
        detail = f"{yuan(q.amount_fen)} 元 × {units}"
        if q.tax_included:
            detail += " · 含税"
        _charge(bill, q, label, q.amount_fen * factor, detail, estimated)

    if q.tax_included is False and q.tax_fen is not None:
        _charge(
            bill,
            q,
            label + "税费",
            q.tax_fen * factor,
            f"{yuan(q.tax_fen)} 元 × {units}",
            estimated,
        )
    elif q.tax_included is not True:
        bill.missing.append(f"{label}税费或含税状态待核实")


def price_product(query: TripQuery, item: Product) -> Bill:
    q = item.quote
    label = product_label(item)
    mismatch = coverage_error(query, item)
    if mismatch:
        return Bill(missing=[label + mismatch])
    if q.currency != query.currency:
        return Bill(missing=[f"{label}币种缺失或非人民币"])

    bill = Bill()
    _base(query, item, bill, label)
    required = max(query.bags_kg)
    if isinstance(item, StayOffer) or not required:
        return bill
    allowance = item.included_kg if isinstance(item, TransportOffer) else None
    if allowance is not None and allowance >= required:
        return bill
    if allowance is None and q.baggage_included is True:
        return bill
    if q.baggage_fen is not None and q.basis != "lead":
        _charge(
            bill, q, label + "托运行李", q.baggage_fen, "全团加价，计 1 次", q.basis == "estimate"
        )
    else:
        bill.missing.append(f"{label}托运行李额度或费用待核实")
    return bill


def price_transfer(query: TripQuery, transfer: Transfer) -> Bill:
    label = SLOTS[transfer.slot]
    if transfer.amount_fen is None:
        return Bill(missing=[label + "缺价"])
    if transfer.unit == "person":
        factor, unit = query.adults, "人"
    else:
        factor, unit = transfer.cars, "车"
    observed = transfer.observed_at.isoformat() if transfer.observed_at else "未提供采集时间"
    bill = Bill()
    bill.add(
        label,
        transfer.amount_fen * factor,
        transfer.estimated,
        transfer.source,
        f"{yuan(transfer.amount_fen)} 元 × {factor} {unit} · {observed}",
    )
    return bill
