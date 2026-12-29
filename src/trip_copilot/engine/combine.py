"""Build the version-2 lookup table from one snapshot, without I/O or clock reads."""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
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
    BudgetPricing,
    Product,
    display_state,
    price_product,
    price_transfer,
    reference_summary,
)
from .ranking import budget_picks, comparison_price, protected_choices, recommend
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
    bill: Bill


class _Tier(IntEnum):
    COMPLETE = 0
    ESTIMATED = 1
    PENDING = 2
    PARTIAL_OR_EXPIRED = 3
    EXCLUDED = 4


def _tier(match: Combination | str, now: datetime) -> _Tier:
    if isinstance(match, str) or match.excluded:
        return _Tier.EXCLUDED
    if expired(match.expires_at, now) or not (match.out_id and match.back_id):
        return _Tier.PARTIAL_OR_EXPIRED
    if match.group == "complete":
        return _Tier.COMPLETE
    return _Tier.ESTIMATED if match.group == "estimated" else _Tier.PENDING


def _limit(
    sales: list[Sale],
    limit: int,
    name: str,
    issues: list[str],
    witness: Callable[[Sale], Combination | str],
    paired: set[str],
    now: datetime,
    protect: Callable[[dict[str, Sale], int], list[str]] | None = None,
    preserve: list[Combination] | None = None,
) -> list[Sale]:
    if len(sales) <= limit:
        if preserve is not None:
            for sale in sales:
                if not sale.risk.excluded:
                    match = witness(sale)
                    if _tier(match, now) <= _Tier.ESTIMATED:
                        preserve.append(match)
        return sales
    strata = defaultdict(list)
    matches = {}
    rejected = Counter()
    for sale in sales:
        match = sale.risk.excluded[0] if sale.risk.excluded else witness(sale)
        if isinstance(match, str):
            rejected[match] += 1
            continue
        stale = expired(sale.risk.expires_at, now)
        history_only = expired(match.expires_at, now)
        quality = 2 if sale.price is None else int(sale.risk.pending or bool(sale.bill.missing))
        tier = _tier(match, now)
        if tier <= _Tier.ESTIMATED and preserve is not None:
            matches[sale.item.quote.id] = match
        priority = (tier, history_only, stale, quality)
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
    ids = list(selected)
    retained_ids = protect(selected, limit) if protect and len(ids) > limit else ids[:limit]
    retained = [selected[key] for key in retained_ids]
    if preserve is not None:
        preserve.extend(matches[key] for key in retained_ids if key in matches)
    removed = rejected.total()
    detail = "、".join(f"{cause} {n} 条" for cause, n in rejected.most_common(3))
    issues.append(
        f"{name}共 {len(sales)} 条，硬约束过滤 {removed} 条"
        + (f"（{detail}）" if detail else "")
        + f"，按可推荐性、有效期、方式、价格、到达时间和往返站点分层保留 {len(retained)} 条，"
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
        self.routes: dict[tuple[str, str | None, tuple[str, ...]], Route] = {}
        self.witnesses = {}
        self.transfers = {
            (t.slot, t.transport_id, t.stay_id): (t, price_transfer(query, t))
            for t in snapshot.transfers
        }
        priced = [
            t for t in snapshot.transfers if t.amount_fen is not None and t.minutes is not None
        ]
        self.missing_slots = SLOTS.keys() - {t.slot for t in priced}
        self.unverified_slots = SLOTS.keys() - {t.slot for t in priced if not t.estimated}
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

    def _route(self, ticket: str, stay: str | None, included: tuple[str, ...]) -> Route:
        key = ticket, stay, included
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
            bill = Bill()
            for slot, part in ((start_slot, a), (end_slot, b)):
                if slot not in included:
                    bill.charges.extend(part.charges)
                    bill.missing.extend(part.missing)
                    bill.known += part.known
                    bill.estimates += part.estimates
                    bill.has_estimates |= part.has_estimates
            self.routes[key] = Route(leg, bill)
        return self.routes[key]

    def _connection(self, stay_id, out, back):
        arrived, leaves = out.earliest_end, back.latest_start
        earliest = self.stays[stay_id].earliest if stay_id else None
        # Equal bounds with a missing transfer are inconclusive. With both endpoints
        # measured, the original strict rule still requires a positive stay.
        measured = out.end_at is not None and back.start_at is not None
        errors = []
        if arrived > leaves or (arrived == leaves and measured):
            errors.append("去程抵达与返程出发时间冲突")
        if earliest and (earliest > leaves or (earliest == leaves and back.start_at)):
            errors.append("最早入住时间不早于返程动身时间")
        return errors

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
        included = tuple(bundle.includes_transfers) if bundle else ()
        outbound = self._route(out_id, stay_id, included) if out_id else None
        inbound = self._route(back_id, stay_id, included) if back_id else None
        for direction, route in (("out", outbound), ("back", inbound)):
            if route is None:
                missing.append(f"缺少{DIRECTION[direction]}交通报价")
            else:
                risk.extend(route.journey.risk)
                bills.append(route.bill)
        out, back = outbound and outbound.journey, inbound and inbound.journey
        if out and back:
            risk.warnings.extend(station_changes(self.transports[out_id], self.transports[back_id]))
            risk.excluded.extend(self._connection(stay_id, out, back))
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
        details = {}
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
                details.update(reference_summary([s.bill for s in sales], charges, missing))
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
        if missing:
            details["missing"] = missing
        if risk.excluded:
            details["excluded"] = risk.excluded
        if risk.warnings:
            details["warnings"] = risk.warnings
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
                total, has_estimates, details.get("reference_subtotal_fen")
            ),
            **details,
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

    def _probe(self, sales, out_id, back_id, stay_id, bundle) -> Combination | str:
        key = out_id, back_id, stay_id, bundle and bundle.quote.id
        if key in self.witnesses:
            return self.witnesses[key]
        included = tuple(bundle.includes_transfers) if bundle else ()
        out = self._route(out_id, stay_id, included) if out_id else None
        back = self._route(back_id, stay_id, included) if back_id else None
        for route in (out, back):
            if route and route.journey.risk.excluded:
                return route.journey.risk.excluded[0]
        if out and back:
            for reason in self._connection(stay_id, out.journey, back.journey):
                return reason
        if self.query.hard_budget:
            bills = [s.bill for s in sales]
            bills.extend(route.bill for route in (out, back) if route)
            known = sum(b.known for b in bills)
            complete = out and back and stay_id and not any(b.missing for b in bills)
            if known + (sum(b.estimates for b in bills) if complete else 0) > self.query.budget_fen:
                return "费用超过预算硬上限"
        match = self._combine(sales, out_id, back_id, stay_id, bundle)
        if match.excluded:
            return match.excluded[0]
        self.witnesses[key] = match
        return match

    def _historical(self, sale: Sale, rooms) -> bool:
        if expired(sale.risk.expires_at, self.now):
            return True
        if self.snapshot.demo or not isinstance(sale.item, TransportOffer):
            return False
        for room in rooms or [None]:
            route = self._route(sale.item.quote.id, room and room.item.quote.id, ())
            if not expired(route.journey.risk.expires_at, self.now):
                return False
        return True

    def _trial(self, out, back, room, ticket) -> Combination | str | None:
        sales = [s for s in (out, back, ticket, room) if s]
        if self.query.hard_budget and sum(s.bill.known for s in sales) > self.query.budget_fen:
            return None
        bundle = ticket and ticket.item
        return self._probe(
            sales,
            bundle.out_id if bundle else out and out.item.quote.id,
            bundle.back_id if bundle else back and back.item.quote.id,
            (bundle and bundle.stay_id) or (room and room.item.quote.id),
            bundle,
        )

    def _witness(self, outgoing=(), returning=(), rooms=(), bundles=()) -> Combination | str:
        match = self._feasible(outgoing, returning, rooms, bundles)
        if not isinstance(match, Combination) or match.group != "estimated":
            return match
        if self.unverified_slots:
            if not any(self.unverified_slots.issubset(s.item.includes_transfers) for s in bundles):
                return match

        def verified(sale):
            return not (
                sale.risk.excluded
                or sale.risk.pending
                or sale.bill.missing
                or sale.bill.has_estimates
            )

        pools = []
        for group in (outgoing, returning, rooms, bundles):
            choices = [s for s in group if verified(s)] if group else [None]
            if not choices:
                return match
            pools.append(choices)
        return self._upgrade(match, product(*pools), *pools)

    def _feasible(self, outgoing, returning, rooms, bundles) -> Combination | str:
        groups = outgoing, returning, rooms, bundles
        first = None
        if not self.snapshot.demo:
            first = tuple(choices[0] if choices else None for choices in groups)
            if all(
                not s.risk.excluded
                and not expired(s.risk.expires_at, self.now)
                and (len(pool) == 1 or not (s.risk.pending or s.bill.missing))
                for pool, s in zip(groups, first, strict=True)
                if s
            ):
                initial = self._trial(*first)
                if isinstance(initial, Combination) and not expired(initial.expires_at, self.now):
                    if _tier(initial, self.now) <= _Tier.ESTIMATED or any(
                        s and (s.risk.pending or s.bill.missing) for s in first
                    ):
                        return initial
            else:
                first = None

        reason = "已知费用超过预算硬上限"
        if self.query.hard_budget:
            minima = []
            for pool in groups:
                floor = min((s.bill.known for s in pool if not s.risk.excluded), default=None)
                if pool and floor is None:
                    return pool[0].risk.excluded[0]
                minima.append(floor or 0)
            spare = self.query.budget_fen - sum(minima)
            if spare < 0:
                return reason
            groups = tuple(
                [s for s in pool if s.bill.known <= floor + spare] if len(pool) > 1 else pool
                for pool, floor in zip(groups, minima, strict=True)
            )

        pools = []
        for choices in groups:
            if not choices:
                pools.append([(0, [None])])
                continue
            buckets = defaultdict(list)
            for sale in choices:
                if sale.risk.excluded:
                    continue
                if self._historical(sale, rooms):
                    level = 3
                elif sale.risk.pending or sale.bill.missing:
                    level = 2 if sale.price is None else 1
                else:
                    level = 0
                buckets[level].append(sale)
            if not buckets:
                return choices[0].risk.excluded[0]
            pools.append(sorted(buckets.items()))

        def level_of(layer):
            return max(level for level, _ in layer)

        fallback = None
        complete = bool(bundles or (outgoing and returning and rooms))
        for layer in sorted(product(*pools), key=level_of):
            level = level_of(layer)
            if level == 3 and fallback:
                return fallback
            groups = [pool for _, pool in layer]
            if self.query.hard_budget:
                floor = sum(min(s.bill.known for s in pool) for pool in groups if pool[0])
                if floor > self.query.budget_fen:
                    continue
            trials = product(*groups)
            for args in trials:
                if first and all(x is y for x, y in zip(args, first, strict=True)):
                    match = initial
                    first = None
                else:
                    match = self._trial(*args)
                if match is None:
                    continue
                if isinstance(match, str):
                    reason = match
                elif level == 3:
                    return match
                elif expired(match.expires_at, self.now):
                    fallback = match
                elif level or not complete or _tier(match, self.now) <= _Tier.ESTIMATED:
                    return match
                else:
                    return self._upgrade(match, trials, *groups)
        return fallback or reason

    def _upgrade(self, fallback, trials, outgoing, returning, rooms, bundles):
        """Skip routes that cannot improve the current evidence."""
        verified_only = fallback.group == "estimated"

        def usable(ticket, stay, included=()):
            route = self._route(ticket, stay, included)
            risk = route.journey.risk
            return not (
                risk.excluded or risk.pending or route.bill.missing
                or (verified_only and route.bill.has_estimates)
            )

        if bundles[0]:
            for _, _, room, sale in trials:
                ticket = sale.item
                stay = ticket.stay_id or (room and room.item.quote.id)
                included = tuple(ticket.includes_transfers)
                if usable(ticket.out_id, stay, included) and usable(ticket.back_id, stay, included):
                    match = self._trial(None, None, room, sale)
                    if match and _tier(match, self.now) < _tier(fallback, self.now):
                        return match
        else:
            for room in rooms:
                stay = room.item.quote.id
                outs = [s for s in outgoing if usable(s.item.quote.id, stay)]
                if not outs:
                    continue
                backs = [s for s in returning if usable(s.item.quote.id, stay)]
                for out, back in product(outs, backs):
                    match = self._trial(out, back, room, None)
                    if match and _tier(match, self.now) < _tier(fallback, self.now):
                        return match
        return fallback

    def _separate(self, outgoing, returning, rooms) -> Iterator[Combination]:
        for out, back, room in product(outgoing or [None], returning or [None], rooms or [None]):
            out_id = out and out.item.quote.id
            back_id = back and back.item.quote.id
            stay_id = room and room.item.quote.id
            cached = self.witnesses.get((out_id, back_id, stay_id, None))
            yield cached or self._combine(
                [s for s in (out, back, room) if s], out_id, back_id, stay_id
            )

    def _bundled(self, sales, rooms) -> Iterator[Combination]:
        for sale in sales:
            b = sale.item
            for room in [None] if b.stay_id else rooms or [None]:
                stay_id = b.stay_id or (room and room.item.quote.id)
                cached = self.witnesses.get((b.out_id, b.back_id, stay_id, b.quote.id))
                yield cached or self._combine(
                    [sale, room] if room else [sale], b.out_id, b.back_id, stay_id, b
                )

    def _limit_direction(self, group, peers, rooms, direction, protect, preserve=None):
        paired = set()

        def witness(sale):
            t = sale.item
            same, other = [], []
            for peer in sorted(peers, key=lambda s: s.item.quote.id):
                (other if station_changes(t, peer.item) else same).append(peer)

            def best(opposite):
                sides = ([sale], opposite) if direction == "out" else (opposite, [sale])
                return self._witness(*sides, rooms)

            if not same:
                return best(other)
            match = best(same)
            tier = _tier(match, self.now)
            ceiling = _Tier.COMPLETE
            if sale.risk.pending or sale.bill.missing or self.missing_slots:
                ceiling = _Tier.PENDING
            elif sale.bill.has_estimates or self.unverified_slots:
                ceiling = _Tier.ESTIMATED
            if other and tier > ceiling:
                alternative = best(other)
                if _tier(alternative, self.now) < tier:
                    return alternative
            if tier <= _Tier.PENDING:
                paired.add(t.quote.id)
            return match

        return _limit(
            group, 20, DIRECTION[direction], self.issues, witness, paired, self.now,
            protect=protect, preserve=preserve,
        )

    def _cover_shortfall(self, matches, field, order, limit, substitute):
        """Check partners outside the initial union if no single deletion suffices."""
        supports = defaultdict(dict)
        unique = Counter()
        for i, c in enumerate(matches):
            key = getattr(c, field)
            supports[key][i] = c
            for peer in order:
                if peer != key and (alt := substitute(i, peer, expand=True)):
                    supports[peer][i] = alt
            if sum(i in options for options in supports.values()) == 1:
                unique[key] += 1

        remaining = set(range(len(matches)))
        kept = set()
        while remaining and len(kept) < limit:
            def value(key):
                gained = remaining.intersection(supports[key])
                verified = sum(matches[i].group == "complete" for i in gained)
                return unique[key], verified, len(gained)

            key = max((k for k in order if k not in kept), key=value)
            kept.add(key)
            for i in remaining.intersection(supports[key]):
                matches[i] = supports[key][i]
                remaining.remove(i)
        for key in order:
            if len(kept) == limit:
                break
            kept.add(key)
        return kept

    def generate(self) -> list[Combination]:
        independent = [self._sale(t) for t in self.snapshot.transports if t.separate]
        outgoing = self._directions(independent, "out")
        returning = self._directions(independent, "back")
        rooms = [self._sale(s) for s in self.snapshot.stays if s.separate]
        bundles = [self._sale(b) for b in self.snapshot.bundles]
        tickets = [s for s in bundles if not s.item.stay_id]
        packages = [s for s in bundles if s.item.stay_id]

        def room_trials(room):
            if not tickets:
                return self._witness(outgoing, returning, [room])
            if not (outgoing and returning):
                bundled = self._witness(rooms=[room], bundles=tickets)
                if _tier(bundled, self.now) <= _Tier.PENDING or not (outgoing or returning):
                    return bundled
                separate = self._witness(outgoing, returning, [room])
            else:
                separate = self._witness(outgoing, returning, [room])
                if _tier(separate, self.now) == _Tier.COMPLETE:
                    return separate
                bundled = self._witness(rooms=[room], bundles=tickets)
            return min(
                (separate, bundled),
                key=lambda c: (
                    _tier(c, self.now),
                    isinstance(c, Combination) and expired(c.expires_at, self.now),
                ),
            )

        def bundle_trials(sale):
            return self._witness(rooms=[] if sale.item.stay_id else rooms, bundles=[sale])

        def protect(matches, field, departures=()):
            room_count = len(matches)
            if departures:
                matches = matches + departures
            if not matches:
                return None

            def partners(ranked, limit):
                order = list(ranked)
                active = set(order[:limit])
                active.update(getattr(c, field) for c in matches)
                if len(active) <= limit:
                    return order[:limit]
                sales = {s.item.quote.id: s for s in outgoing + returning + rooms}

                def substitute(i, key, expand=False):
                    sale = ranked[key]
                    if sale.risk.pending or sale.bill.missing:
                        return None
                    c = matches[i]
                    room = sales[c.stay_id]
                    requirement = "stay_id" if i < room_count else "out_id"
                    for alt in matches:
                        if (
                            getattr(alt, field) == key
                            and getattr(alt, requirement) == getattr(c, requirement)
                            and _tier(alt, self.now) <= _tier(c, self.now)
                        ):
                            return alt
                    if field == "bundle_id":
                        alt = self._trial(None, None, room, sale)
                    elif field == "out_id":
                        alt = self._trial(sale, sales[c.back_id], room, None)
                    else:
                        alt = self._trial(sales[c.out_id], sale, room, None)
                    if alt and _tier(alt, self.now) <= _tier(c, self.now):
                        return alt
                    if not expand or field == "bundle_id":
                        return None
                    if field == "out_id":
                        alt = self._witness([sale], returning, [room])
                    elif requirement == "out_id":
                        alt = self._witness([sales[c.out_id]], [sale], rooms)
                    else:
                        alt = self._witness(outgoing, [sale], [room])
                    return alt if _tier(alt, self.now) <= _tier(c, self.now) else None

                # A partner inside the original cutoff may be redundant too.
                for key in reversed(order):
                    if len(active) <= limit:
                        break
                    if key not in active:
                        continue
                    replacements = {}
                    for i, c in enumerate(matches):
                        if getattr(c, field) != key:
                            continue
                        for peer in order:
                            if peer != key and peer in active:
                                alt = substitute(i, peer)
                                if alt:
                                    replacements[i] = alt
                                    break
                        else:
                            break
                    else:
                        active.remove(key)
                        for i, alt in replacements.items():
                            matches[i] = alt
                if len(active) > limit:
                    active = self._cover_shortfall(matches, field, order, limit, substitute)
                kept = [key for key in order if key in active]
                missing = sum(getattr(c, field) not in active for c in matches)
                if missing:
                    self.issues.append(f"截断后仍有 {missing} 组搭配缺少同等级对端")
                return kept

            return partners

        room_matches = [] if max(len(outgoing), len(returning), len(tickets)) > 20 else None
        rooms = _limit(
            rooms, 10, "住宿", self.issues, room_trials, set(), self.now, preserve=room_matches
        )
        paired = [c for c in room_matches or () if not c.bundle_id]
        out_matches = [] if len(returning) > 20 else None
        outgoing = self._limit_direction(
            outgoing, returning, rooms, "out", protect(paired, "out_id"), out_matches
        )
        returning = self._limit_direction(
            returning, outgoing, rooms, "back", protect(paired, "back_id", out_matches)
        )
        bundled = [c for c in room_matches or () if c.bundle_id]
        tickets = _limit(
            tickets, 20, "联票", self.issues, bundle_trials, set(), self.now,
            protect(bundled, "bundle_id"),
        )
        packages = _limit(packages, 20, "套餐", self.issues, bundle_trials, set(), self.now)
        results = []
        if outgoing or returning or (rooms and not tickets):
            results.extend(self._separate(outgoing, returning, rooms))
        results.extend(self._bundled(tickets + packages, rooms))
        if not self.snapshot.legacy:
            pricing = BudgetPricing(self.snapshot, self.now)
            for c in results:
                c.budget = pricing.bill(c)
        if len(results) > 4000:
            self.issues.append(f"独立方案与联票套餐共 {len(results)} 组，按可行性和费用截断至 4000 组")
            keep = protected_choices(results, self.query.time_weight, self.query.budget_fen)

            def priority(c):
                main = comparison_price(c)
                low = comparison_price(c, low=True)
                return (
                    c.id not in keep,
                    main is None,
                    _tier(c, self.now),
                    main,
                    low,
                    c.total_fen is None,
                    c.total_fen,
                    c.id,
                )

            results.sort(key=priority)
            del results[4000:]
        if not results:
            self.issues.append("没有可展示的独立报价、联票或套餐")
        elif all(c.group == "excluded" for c in results):
            self.issues.append(
                "所有方案均不可行，首个冲突 · " + min(results, key=lambda c: c.id).excluded[0]
            )
        return results


def build_report(snapshot: Snapshot, now: datetime) -> TripReportPayload:
    """Compute once per sale and per transport/room pair, then join by stable IDs."""
    builder = _Builder(snapshot, now)
    combinations = builder.generate()
    compare_packages(snapshot, combinations)
    recommended = recommend(combinations, snapshot.query.time_weight)
    picks = budget_picks(combinations, snapshot.query.time_weight, snapshot.query.budget_fen)
    if combinations and not (picks or recommended) and not all(c.excluded for c in combinations):
        builder.issues.append("暂无可比的往返方案，请核对缺价、时间、库存和有效期")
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
            if not (picks or recommended)
            else (picks or recommended)[0]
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
        has_local_offers=isinstance(snapshot, TripReportPayload) and snapshot.has_local_offers,
        generated_at=now,
        combinations=combinations,
        recommended_ids=recommended,
        budget_recommended_ids=picks,
        selected_id=selected,
        issues=builder.issues,
    )
