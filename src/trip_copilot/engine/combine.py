"""Build the version-2 lookup table from one snapshot, without I/O or clock reads."""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import product, zip_longest

from ..models import (
    MAX_FEN,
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
    expired,
    journey,
    station_changes,
)


@dataclass(slots=True)
class Sale:
    item: Product
    bill: Bill
    risk: Risk

    @property
    def price(self) -> int | None:
        amount = self.bill.known + self.bill.estimates
        if amount > MAX_FEN:
            return None
        if self.bill.charges:
            return amount
        return (
            self.bill.reference_fen
            or (self.item.quote.amount_fen if self.item.quote.currency == "CNY" else None)
            or None
        )


@dataclass(slots=True)
class Route:
    journey: Journey
    transfers: dict[str, Bill]


def _limit(
    sales: list[Sale],
    limit: int,
    name: str,
    issues: list[str],
    trials: Callable[[Sale], Iterator[Combination]],
    paired: set[str],
    now: datetime,
) -> list[Sale]:
    if len(sales) <= limit:
        return sales
    strata = defaultdict(list)
    rejected = Counter()
    for sale in sales:
        rejection = next(iter(sale.risk.excluded), None)
        stale = expired(sale.risk.expires_at, now)
        history_only = False
        if not rejection:
            for c in trials(sale):
                if c.excluded:
                    if not history_only:
                        rejection = c.excluded[0]
                    continue
                rejection = None
                history_only = expired(c.expires_at, now)
                if not history_only or stale:
                    break
        if rejection:
            rejected[rejection] += 1
            continue
        quality = 2 if sale.price is None else int(sale.risk.pending or bool(sale.bill.missing))
        priority = (history_only, stale, quality)
        strata[priority, getattr(sale.item, "mode", "")].append(sale)

    selected = {}
    for level in sorted({priority for priority, _ in strata}):
        orders = []
        for priority, mode in sorted(strata):
            if priority != level:
                continue
            group = strata[priority, mode]
            orders.append(sorted(group, key=lambda s: (s.price, s.item.quote.id)))
            if mode:
                early = sorted(group, key=lambda s: (s.item.arrive_at, s.item.quote.id))
                orders.append(early)
                orders.append([s for s in early if s.item.quote.id in paired])
                stations = {}
                for sale in early:
                    stations.setdefault((sale.item.origin, sale.item.destination), sale)
                orders.append(list(stations.values()))
            else:
                orders.append(sorted(group, key=lambda s: (len(s.risk.warnings), s.item.quote.id)))
        for batch in zip_longest(*orders):
            for sale in batch:
                if sale is not None:
                    selected[sale.item.quote.id] = sale
    retained = list(selected.values())[:limit]
    removed = rejected.total()
    detail = "、".join(f"{cause} {n} 条" for cause, n in rejected.most_common(3))
    issues.append(
        f"{name}共 {len(sales)} 条，硬约束过滤 {removed} 条"
        + (f"（{detail}）" if detail else "")
        + f"，按有效期、方式、价格、到达时间和往返站点分层保留 {len(retained)} 条，"
        f"超出上限截断 {len(selected) - len(retained)} 条"
    )
    if not selected:
        issues.append(f"{name}无可行搭配，仅保留一条冲突供核对")
        return [min(sales, key=lambda s: s.item.quote.id)]
    return retained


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
        bills, missing = [], []
        for sale in sales:
            risk.extend(sale.risk)
            bills.append(sale.bill)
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
                bills.append(bill)
        out, back = legs.get("out"), legs.get("back")
        if out and back:
            risk.warnings.extend(station_changes(self.transports[out_id], self.transports[back_id]))
            arrived = out.end_at or self.transports[out_id].arrive_at
            leaves = back.start_at or self.transports[back_id].depart_at
            if arrived >= leaves:
                risk.excluded.append("去程抵达与返程出发时间冲突")
            earliest = self.stays[stay_id].earliest if stay_id else None
            if earliest and earliest >= leaves:
                risk.excluded.append("最早入住时间不早于返程动身时间")
        charges = []
        known = estimates = 0
        has_estimates = False
        for bill in bills:
            charges.extend(bill.charges)
            if bill.missing:
                missing.extend(bill.missing)
            known += bill.known
            estimates += bill.estimates
            has_estimates |= bill.has_estimates
        amount = known + estimates
        reference = {}
        if amount > MAX_FEN:
            if self.query.hard_budget and (not missing or known > self.query.budget_fen):
                risk.excluded.append("费用超过预算硬上限")
            missing.append("行程费用超过金额上限，请分项核对")
            known = estimates = total = balance = None
        else:
            if not missing and not amount and (has_estimates or not charges):
                missing.append("请核实全部费用是否免费")
            total = None if missing else amount
            if missing:
                reference = reference_summary([s.bill for s in sales], charges, missing)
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
        return sales

    def _separate(self, outgoing, returning, rooms) -> Iterator[Combination]:
        for out, back, room in product(outgoing or [None], returning or [None], rooms or [None]):
            yield self._combine(
                [s for s in (out, back, room) if s],
                out and out.item.quote.id,
                back and back.item.quote.id,
                room and room.item.quote.id,
            )

    def _bundled(self, sales, rooms) -> Iterator[Combination]:
        for sale in sales:
            b = sale.item
            for room in [None] if b.stay_id else rooms or [None]:
                yield self._combine(
                    [sale, room] if room else [sale],
                    b.out_id,
                    b.back_id,
                    b.stay_id or (room and room.item.quote.id),
                    b,
                )

    def _limit_direction(self, group, peers, rooms, direction):
        paired = set()

        def trials(sale):
            t = sale.item
            opposite = sorted(
                peers, key=lambda p: (bool(station_changes(t, p.item)), p.item.quote.id)
            )
            for peer in opposite or [None]:
                other = [peer] if peer else []
                sides = ([sale], other) if direction == "out" else (other, [sale])
                for candidate in self._separate(*sides, rooms):
                    if (
                        not candidate.excluded
                        and not expired(candidate.expires_at, self.now)
                        and peer
                        and not station_changes(t, peer.item)
                    ):
                        paired.add(t.quote.id)
                    yield candidate

        return _limit(group, 20, DIRECTION[direction], self.issues, trials, paired, self.now)

    def generate(self) -> list[Combination]:
        independent = [self._sale(t) for t in self.snapshot.transports if t.separate]
        outgoing = self._directions(independent, "out")
        returning = self._directions(independent, "back")
        rooms = [self._sale(s) for s in self.snapshot.stays if s.separate]
        bundles = [self._sale(b) for b in self.snapshot.bundles]
        tickets = [s for s in bundles if not s.item.stay_id]
        packages = [s for s in bundles if s.item.stay_id]

        def room_trials(room):
            if outgoing or returning or not tickets:
                yield from self._separate(outgoing, returning, [room])
            yield from self._bundled(tickets, [room])

        def bundle_trials(sale):
            return self._bundled([sale], rooms)

        rooms = _limit(rooms, 10, "住宿", self.issues, room_trials, set(), self.now)
        outgoing = self._limit_direction(outgoing, returning, rooms, "out")
        returning = self._limit_direction(returning, outgoing, rooms, "back")
        tickets = _limit(tickets, 20, "联票", self.issues, bundle_trials, set(), self.now)
        packages = _limit(packages, 20, "套餐", self.issues, bundle_trials, set(), self.now)
        results = []
        if outgoing or returning or (rooms and not tickets):
            results.extend(self._separate(outgoing, returning, rooms))
        results.extend(self._bundled(tickets + packages, rooms))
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
        selected = (
            next(
                (
                    c.id
                    for c in combinations
                    if c.group == "pending"
                    and c.reference_subtotal_fen is not None
                    and not expired(c.expires_at, now)
                ),
                None,
            )
            if not recommended
            else recommended[0]
        )
        if not selected and combinations:
            selected = next(
                (c.id for c in combinations if not expired(c.expires_at, now) and not c.excluded),
                combinations[0].id,
            )
    return TripReportPayload(
        **{key: getattr(snapshot, key) for key in Snapshot.model_fields},
        requested_sources=snapshot.requested_sources
        if isinstance(snapshot, TripReportPayload)
        else None,
        generated_at=now,
        combinations=combinations,
        recommended_ids=recommended,
        selected_id=selected,
        issues=builder.issues,
    )
