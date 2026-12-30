"""Quote-local arithmetic. No price, tax, stock or baggage lookup by product name."""

from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from typing import TypedDict

from ..models import (
    MAX_FEN,
    BudgetBill,
    BudgetLine,
    Bundle,
    Charge,
    Combination,
    PriceDisplayState,
    Quote,
    Snapshot,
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


def _needs_baggage_fee(query: TripQuery, item: Product) -> bool:
    required = max(query.bags_kg)
    if not required or isinstance(item, StayOffer):
        return False
    if isinstance(item, TransportOffer) and item.included_kg is not None:
        return item.included_kg < required
    return item.quote.baggage_included is not True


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
    if not _needs_baggage_fee(query, item):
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


def _reserve_product(query: TripQuery, product: Product, flights: int) -> tuple[BudgetLine, ...]:
    q, label = product.quote, product_label(product)
    room = isinstance(product, StayOffer)
    nightly = room and product.nightly_fen and (q.unit != "group" or q.amount_fen is None)
    if q.currency != "CNY" or coverage_error(query, product):
        return ()
    lines = []
    source = f"{q.source} · {q.id} · {q.observed_at.isoformat()}"

    def add(name, unit, formula, main, low=None, note=""):
        if main > MAX_FEN:
            raise OverflowError
        lines.append(
            BudgetLine(
                label=name,
                source=source,
                unit=unit,
                formula=formula,
                main_fen=main,
                low_fen=main if low is None else low,
                assumption=note,
            )
        )

    try:
        if nightly:
            if len(product.nightly_fen) != query.nights or not all(product.nightly_fen):
                return ()
            factor = query.rooms * query.nights
            for i, price in enumerate(product.nightly_fen, 1):
                add(
                    f"住宿第 {i} 晚",
                    "每间",
                    f"{yuan(price)} 元 × {query.rooms} 间",
                    price * query.rooms,
                )
        else:
            price = q.amount_fen
            if not price or q.unit == "first_night" and query.nights > 1:
                return ()
            low, note = None, ""
            if q.unit == "group":
                factor, unit, formula = 1, "全团", "整单计 1 次"
            elif q.unit == "person" or not room and q.unit == "unknown":
                factor, unit, formula = query.adults, "每人", f"{query.adults} 人"
                if q.unit == "unknown":
                    note = "票价单位待核，暂按每人计算"
            elif room:
                factor, unit = query.rooms * query.nights, "每间每晚"
                formula = f"{query.rooms} 间 × {query.nights} 晚"
                if q.unit == "unknown":
                    low = price * query.rooms
                    note = "住宿按参考起价按晚预留，具体房型与库存未核。低口径按每间整住价"
            else:
                return ()
            add(label, unit, f"{yuan(price)} 元 × {formula}", price * factor, low, note)

        if q.tax_included is not True:
            unknown = q.tax_included is None
            if q.tax_fen is not None:
                low_factor = query.rooms if room and not nightly and q.unit == "unknown" else factor
                formula = f"{yuan(q.tax_fen)} 元 × {factor}"
                if not unknown and low_factor != factor:
                    formula += f"（低口径按整住 × {low_factor}）"
                add(
                    label + "税费",
                    "按报价单位",
                    formula,
                    q.tax_fen * factor,
                    0 if unknown else q.tax_fen * low_factor,
                    "税费是否另付待核，低口径假设已含" if unknown else "",
                )
            elif flights:
                short = query.flight_km is not None and query.flight_km <= 800
                fuel = query.short_fuel_fen if short else query.long_fuel_fen
                distance = "≤800 km" if short else ">800 km"
                fee = (query.fund_fen + fuel) * query.adults * flights
                add(
                    label + "机建燃油预留",
                    "成人每航段",
                    f"（民航发展基金 {yuan(query.fund_fen)} + 燃油 {yuan(fuel)}）元 × {query.adults} 人 × {flights} 段",
                    fee,
                    0 if unknown else fee,
                    f"境内成人直飞按 {distance} 档预留，参考 2026-12-05 起售口径，可调整，非实收。"
                    + ("低口径假设已含" if unknown else "明示另付，两口径均保留"),
                )
        if _needs_baggage_fee(query, product) and q.baggage_fen is not None:
            add(label + "托运行李", "全团", f"{yuan(q.baggage_fen)} 元 × 1", q.baggage_fen)
    except OverflowError:
        return ()
    return tuple(lines)


class BudgetPricing:
    """Share immutable price lines across combinations, independent of strict totals."""

    def __init__(self, snapshot: Snapshot, now: datetime):
        self.query = query = snapshot.query
        self.now = now
        self.products = {
            x.quote.id: x for x in (*snapshot.transports, *snapshot.stays, *snapshot.bundles)
        }
        self.lines = {}
        self.uncovered_bags = set()
        for key, item in self.products.items():
            if isinstance(item, Bundle):
                flights = sum(
                    self.products[k].mode == "flight" for k in (item.out_id, item.back_id)
                )
            else:
                flights = int(isinstance(item, TransportOffer) and item.mode == "flight")
            self.lines[key] = _reserve_product(query, item, flights)
            if flights and _needs_baggage_fee(query, item) and item.quote.baggage_fen is None:
                self.uncovered_bags.add(key)
        self.transfers = {}
        share, extra = divmod(query.transfer_reserve_fen, 4)
        self.reserves = {}
        for i, label in enumerate(SLOTS.values()):
            amount = share + int(i < extra)
            self.reserves[label] = BudgetLine(
                label=label,
                source="可调预算假设",
                unit="全团每段",
                formula=f"{yuan(query.transfer_reserve_fen)} 元按四段均分，余分按顺序分配",
                main_fen=amount,
                low_fen=amount,
                assumption="接驳只为缺价段预留，已有报价优先",
            )

    def bill(self, c: Combination) -> BudgetBill:
        lines, missing, notes = [], [], []
        blocked = list(c.excluded)
        bundle = self.products.get(c.bundle_id)
        keys = [(c.bundle_id, "联票")] if bundle else [(c.out_id, "去程"), (c.back_id, "返程")]
        if not bundle or not bundle.stay_id:
            keys.append((c.stay_id, "住宿"))
        if self.query.refundable_only and c.stay_id:
            if bundle and bundle.stay_id:
                blocked.append("套餐可退条款未经证实")
            elif not self.products[c.stay_id].refundable_at(self.now):
                blocked.append("未证实符合住宿可退要求")
        for key, label in keys:
            if key in self.uncovered_bags:
                notes.append(product_label(self.products[key]) + "额外托运费用未覆盖，请核对额度")
            if not key or not self.lines[key]:
                missing.append(f"请补充{label}的完整人民币正价及适用范围")
                continue
            product = self.products[key]
            q = product.quote
            if q.observed_at > self.now:
                blocked.append(label + "采价时间在未来")
            if q.tax_included is not True and q.tax_fen is None and isinstance(product, StayOffer):
                notes.append("房费税费待核，未另计未知附加费")
            if q.available is None:
                notes.append("按同价计算，同价库存待核")
            lines.extend(self.lines[key])
        if c.expires_at and c.expires_at <= self.now:
            blocked.append("报价已过期")
        if c.known_fen is None:
            blocked.append("费用超出金额上限")
        if any("采集时间在未来" in w for w in c.warnings):
            blocked.append("接驳采集时间在未来")
        minutes = None
        if c.out_id and c.back_id:
            legs = [self.products[k] for k in (c.out_id, c.back_id)]
            minutes = sum(ceil((t.arrive_at - t.depart_at).total_seconds() / 60) for t in legs)
            if not max(self.query.bags_kg) and any(t.mode == "flight" for t in legs):
                notes.append("默认不另购托运行李，额外费用未覆盖")
        priced = {x.label: x for x in c.charges if x.label in self.reserves}
        for slot, label in SLOTS.items():
            if bundle and slot in bundle.includes_transfers:
                continue
            if charge := priced.get(label):
                if id(charge) not in self.transfers:
                    self.transfers[id(charge)] = BudgetLine(
                        label=label,
                        source=charge.source,
                        unit="按接驳报价",
                        formula=charge.detail,
                        main_fen=charge.amount_fen,
                        low_fen=charge.amount_fen,
                        assumption="接驳采用已给估算" if charge.estimated else "",
                    )
                lines.append(self.transfers[id(charge)])
            elif not missing and not blocked:
                lines.append(self.reserves[label])
        main = sum(x.main_fen for x in lines)
        low = sum(x.low_fen for x in lines)
        if main > MAX_FEN:
            blocked.append("预计合计超过金额上限")
        complete = not (missing or blocked)
        if not complete:
            lines = [line for line in lines if not line.assumption]
        subtotal = sum(line.main_fen for line in lines)
        notes.extend(x.assumption for x in lines if x.assumption)
        return BudgetBill(
            lines=tuple(lines),
            subtotal_fen=subtotal if 0 < subtotal <= MAX_FEN else None,
            main_fen=main if complete else None,
            low_fen=low if complete else None,
            transport_minutes=minutes,
            missing=tuple(missing),
            blocked=tuple(blocked),
            expires_at=c.expires_at,
            assumptions=tuple(dict.fromkeys(notes)),
        )
