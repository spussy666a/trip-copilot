"""Build the version-2 lookup table from one snapshot, without I/O or clock reads."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from itertools import product

from ..models import (
    Bundle,
    Combination,
    Snapshot,
    Transfer,
    TransportOffer,
    TripReportPayload,
)
from .comparison import compare_packages
from .pricing import (
    DIRECTION,
    SLOTS,
    Bill,
    Product,
    display_state,
    price_product,
    price_transfer,
    reference_summary,
)
from .ranking import recommend
from .risk import (
    Journey,
    Risk,
    check_budget,
    check_departure,
    check_room,
    check_sale,
    journey,
)


@dataclass(slots=True)
class Sale:
    item: Product
    bill: Bill
    risk: Risk

    @property
    def price(self) -> int:
        return sum(c.amount_fen for c in self.bill.charges)


@dataclass(slots=True)
class Route:
    journey: Journey
    transfers: dict[str, Bill]


def _limit(sales: list[Sale], limit: int, name: str, issues: list[str]) -> list[Sale]:
    """Retain feasible sales first, alternating modes and price/time/risk extremes."""
    if len(sales) <= limit:
        return sales
    issues.append(f"本次已查{name} {len(sales)} 条，分层保留 {limit} 条")
    strata = defaultdict(list)
    for sale in sales:
        quality = 2 if sale.risk.excluded else int(sale.risk.pending or bool(sale.bill.missing))
        mode = getattr(sale.item, "mode", "")
        strata[quality, mode].append(sale)
    selected = {}
    for level in (0, 1, 2):
        orders = []
        for quality, mode in sorted(strata):
            if quality != level:
                continue
            group = strata[quality, mode]
            orders.append(sorted(group, key=lambda s: (s.price, s.item.quote.id)))
            if mode:
                orders.append(
                    sorted(
                        group, key=lambda s: (s.item.arrive_at - s.item.depart_at, s.item.quote.id)
                    )
                )
            orders.append(
                sorted(group, key=lambda s: (len(s.risk.warnings), s.price, s.item.quote.id))
            )
        for i in range(max(map(len, orders), default=0)):
            for order in orders:
                if i < len(order):
                    selected[order[i].item.quote.id] = order[i]
                    if len(selected) == limit:
                        return list(selected.values())
    return list(selected.values())


class _Builder:
    def __init__(self, snapshot: Snapshot, now: datetime):
        self.query = query = snapshot.query
        self.snapshot = snapshot
        self.now = now
        self.transports = {t.quote.id: t for t in snapshot.transports}
        self.stays = {s.quote.id: s for s in snapshot.stays}
        self.routes: dict[tuple[str, str | None], Route] = {}
        self.transfers = {
            (t.slot, t.transport_id, t.stay_id): (t, price_transfer(query, t))
            for t in snapshot.transfers
        }
        self.issues = [
            f"{name} · {status.reason or status.status}"
            for name, status in sorted(snapshot.provider_status.items())
            if status.status not in ("ok", "cached")
        ]
        if snapshot.legacy:
            self.issues.append("旧预览仅有单程与住宿小计，缺返程，不能作为往返总价")

    def _sale(self, item: Product) -> Sale:
        risk = check_sale(self.snapshot, item, self.now)
        departure_cutoff = None if self.snapshot.demo else self.now
        if isinstance(item, Bundle):
            for ref in (item.out_id, item.back_id):
                risk.extend(check_departure(self.query, self.transports[ref], departure_cutoff))
            if item.stay_id:
                risk.extend(
                    check_room(self.query, self.stays[item.stay_id], self.now, package=True)
                )
        elif isinstance(item, TransportOffer):
            risk.extend(check_departure(self.query, item, departure_cutoff))
        else:
            risk.extend(check_room(self.query, item, self.now, package=False))
        return Sale(item, price_product(self.query, item), risk)

    def _match(self, slot: str, ticket: str, stay: str | None) -> tuple[Transfer | None, Bill]:
        # At equal specificity prefer the station/transport-specific route.
        for key in (
            (slot, ticket, stay),
            (slot, ticket, None),
            (slot, None, stay),
            (slot, None, None),
        ):
            if key in self.transfers:
                return self.transfers[key]
        return None, Bill(missing=[SLOTS[slot] + "缺价"])

    def _route(self, ticket: str, stay: str | None) -> Route:
        key = ticket, stay
        if key not in self.routes:
            t = self.transports[ticket]
            start_slot, end_slot = t.direction + "_start", t.direction + "_end"
            start, a = self._match(start_slot, ticket, stay)
            end, b = self._match(end_slot, ticket, stay)
            leg = journey(
                self.query, t, start and start.minutes, end and end.minutes, self.stays.get(stay)
            )
            for transfer in (start, end):
                if transfer is None:
                    continue
                status = self.snapshot.provider_status.get(transfer.source)
                if status and status.status not in ("ok", "cached"):
                    leg.risk.verify(SLOTS[transfer.slot] + "来源异常 · " + status.status)
                if (
                    not self.snapshot.demo
                    and transfer.observed_at
                    and transfer.observed_at > self.now
                ):
                    leg.risk.verify(SLOTS[transfer.slot] + "采集时间在未来")
            if not self.snapshot.demo and leg.start_at:
                leg.risk.expires_at = leg.start_at
                if leg.start_at <= self.now:
                    leg.risk.verify(DIRECTION[t.direction] + "建议动身时间已过")
            self.routes[key] = Route(leg, {start_slot: a, end_slot: b})
        return self.routes[key]

    def _combine(
        self,
        sales: list[Sale],
        out_id: str | None,
        back_id: str | None,
        stay_id: str | None,
        bundle: Bundle | None = None,
    ) -> Combination:
        risk = Risk()
        charges, missing = [], []
        for sale in sales:
            risk.extend(sale.risk)
            charges.extend(sale.bill.charges)
            missing.extend(sale.bill.missing)
        if stay_id is None:
            missing.append("缺少住宿报价")
        legs = {}
        for direction, ticket in (("out", out_id), ("back", back_id)):
            if ticket is None:
                missing.append(f"缺少{DIRECTION[direction]}交通报价")
                continue
            route = self._route(ticket, stay_id)
            legs[direction] = route.journey
            risk.extend(route.journey.risk)
            for slot, bill in route.transfers.items():
                if bundle and slot in bundle.includes_transfers:
                    continue
                charges.extend(bill.charges)
                missing.extend(bill.missing)
        out, back = legs.get("out"), legs.get("back")
        if out and back:
            arrived = out.end_at or self.transports[out_id].arrive_at
            leaves = back.start_at or self.transports[back_id].depart_at
            if arrived >= leaves:
                risk.excluded.append("去程抵达与返程出发时间冲突")
            earliest = self.stays[stay_id].earliest if stay_id else None
            if earliest and earliest >= leaves:
                risk.excluded.append("最早入住时间不早于返程动身时间")
        known = estimates = 0
        has_estimates = False
        for charge in charges:
            if charge.estimated:
                estimates += charge.amount_fen
                has_estimates = True
            else:
                known += charge.amount_fen
        if not missing and not (known + estimates) and (has_estimates or not charges):
            missing.append("请核实全部费用是否免费")
        total = None if missing else known + estimates
        reference = reference_summary([s.bill for s in sales], charges, missing) if missing else {}
        balance = check_budget(self.query, risk, known, total, has_estimates)
        if risk.excluded:
            group = "excluded"
        elif missing or risk.pending:
            group = "pending"
        else:
            group = "estimated" if has_estimates else "complete"
        bundle_id = bundle.quote.id if bundle else None
        # Key characters exclude '|'. Empty segments represent absent coverage only.
        cid = "|".join((out_id or "", back_id or "", stay_id or "", bundle_id or ""))
        return Combination(
            id=cid,
            out_id=out_id,
            back_id=back_id,
            stay_id=stay_id,
            bundle_id=bundle_id,
            charges=charges,
            known_fen=known,
            estimated_fen=estimates,
            total_fen=total,
            balance_fen=balance,
            price_display_state=display_state(
                total, has_estimates, reference.get("reference_subtotal_fen")
            ),
            **reference,
            missing=missing,
            reasons=[],
            warnings=risk.warnings,
            excluded=risk.excluded,
            group=group,
            out_minutes=out and out.minutes,
            back_minutes=back and back.minutes,
            hotel_at=out and out.end_at,
            home_at=back and back.end_at,
            expires_at=risk.expires_at,
        )

    def _directions(self, independent: list[Sale], direction: str) -> list[Sale]:
        sales = [s for s in independent if s.item.direction == direction]
        for mode in dict.fromkeys(self.query.modes):
            group = [s for s in sales if s.item.mode == mode]
            name = DIRECTION[direction] + ("飞机" if mode == "flight" else "高铁")
            if not group:
                self.issues.append(f"{name} · 来源未返回可独立购买的班次")
            elif all(s.risk.excluded for s in group):
                reasons = sorted({r for s in group for r in s.risk.excluded})
                self.issues.append(f"{name}无解 · " + "、".join(reasons))
        return _limit(sales, 20, DIRECTION[direction], self.issues)

    def generate(self) -> list[Combination]:
        independent = [self._sale(t) for t in self.snapshot.transports if t.separate]
        outgoing = self._directions(independent, "out")
        returning = self._directions(independent, "back")
        rooms = _limit(
            [self._sale(s) for s in self.snapshot.stays if s.separate], 10, "住宿", self.issues
        )
        bundles = [self._sale(b) for b in self.snapshot.bundles]
        tickets = _limit([s for s in bundles if not s.item.stay_id], 20, "联票", self.issues)
        packages = _limit([s for s in bundles if s.item.stay_id], 20, "套餐", self.issues)
        results = []
        # An absent dimension has one empty choice, never a fabricated offer.
        if outgoing or returning or (rooms and not tickets):
            for out, back, room in product(
                outgoing or [None], returning or [None], rooms or [None]
            ):
                results.append(
                    self._combine(
                        [s for s in (out, back, room) if s],
                        out and out.item.quote.id,
                        back and back.item.quote.id,
                        room and room.item.quote.id,
                    )
                )
        for sale in tickets + packages:
            b = sale.item
            for room in [None] if b.stay_id else rooms or [None]:
                results.append(
                    self._combine(
                        [sale, room] if room else [sale],
                        b.out_id,
                        b.back_id,
                        b.stay_id or (room and room.item.quote.id),
                        b,
                    )
                )
        if not results:
            self.issues.append("没有可展示的独立报价、联票或套餐")
        elif all(c.group == "excluded" for c in results):
            self.issues.append(
                "所有方案均不可行，首个冲突 · " + min(results, key=lambda c: c.id).excluded[0]
            )
        elif not any(c.group in ("complete", "estimated") for c in results):
            self.issues.append("暂无可比的往返方案，请核对缺价、时间、库存和有效期")
        return results


def build_report(snapshot: Snapshot, now: datetime) -> TripReportPayload:
    """Compute once per sale and per transport/room pair, then join by stable IDs."""
    builder = _Builder(snapshot, now)
    combinations = builder.generate()
    compare_packages(snapshot, combinations)
    recommended = recommend(combinations, snapshot.query.time_weight)
    if isinstance(snapshot, TripReportPayload):
        selected = snapshot.selected_id
        if selected and not any(c.id == selected for c in combinations):
            builder.issues.append("原选择在本次结果中无匹配，请解除选择后重新比较")
    else:
        selected = combinations[0].id if combinations else None
    return TripReportPayload(
        **{key: getattr(snapshot, key) for key in Snapshot.model_fields},
        generated_at=now,
        combinations=combinations,
        recommended_ids=recommended,
        selected_id=selected,
        issues=builder.issues,
    )
