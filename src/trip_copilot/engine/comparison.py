"""Explain package differences. Only identical, independently priced references prove savings."""

import re
from datetime import datetime

from ..models import MAX_FEN, Combination, Snapshot, StayOffer, TripReportPayload
from ..resolver import comparison_pairs, normalized, same_property, unknown_evidence
from .pricing import DIRECTION, price_product, product_label, yuan
from .risk import check_departure, check_room, check_sale


def _room_differences(left: StayOffer, right: StayOffer) -> list[str]:
    fields = {
        "hotel": "门店",
        "room": "房型",
        "plan": "价计划",
        "bed": "床型",
        "window": "窗型",
        "breakfasts": "早餐",
        "refundable": "退改",
        "cancel_by": "取消截止",
        "hold_until": "留房时间",
        "confirmed": "确认方式",
        "checkin": "入住日",
        "checkout": "退房日",
    }
    return [
        label for field, label in fields.items() if getattr(left, field) != getattr(right, field)
    ]


def _ticket_clauses(terms):
    # The bundle has one seller statement, not separate limits for each leg.
    # Only accept whole, unambiguous clauses. Duplicate declarations need review.
    refund, allowances, conditions = [], [], []
    for clause in re.split(r"[;；\n]", terms or ""):
        clause = clause.strip()
        if match := re.fullmatch(r"免费托运行李额\s*(\d{1,2})\s*(?:公斤|kg)", clause, re.I):
            allowances.append(int(match[1]))
        elif match := re.fullmatch(r"购票条件[：:]\s*(.+)", clause):
            conditions.append(match[1])
        elif clause:
            refund.append(clause)
    return tuple(
        items[0] if len(items) == 1 else None for items in (refund, allowances, conditions)
    )


def _baggage_charged(item, combinations: list[Combination]) -> bool:
    """A quoted supplement is not proof that the seller's bill includes it."""
    q = item.quote
    if q.baggage_fen is None:
        return False
    label = product_label(item) + "托运行李"
    found = False
    for c in combinations:
        sales = (c.bundle_id,) if c.bundle_id else (c.out_id, c.back_id)
        if q.id not in sales or c.total_fen is None:
            continue
        fees = [line for line in c.charges if line.label == label]
        if (
            len(fees) != 1
            or fees[0].source != q.source
            or fees[0].estimated
            or fees[0].amount_fen != q.baggage_fen
            or sum(line.amount_fen for line in c.charges) != c.total_fen
        ):
            return False
        found = True
    return found


def ticket_rights(snapshot: Snapshot, combinations: list[Combination] | None = None) -> dict:
    """Only explicit whole-ticket conditions can establish rights on both legs."""
    if not snapshot.bundles:
        return {}
    if combinations is None:
        combinations = snapshot.combinations if isinstance(snapshot, TripReportPayload) else []
    # Each traveller must fit the allowance on each leg. Unused kilos cannot be pooled.
    required = max(snapshot.query.bags_kg)
    tickets = {t.quote.id: t for t in snapshot.transports}
    rights = {}
    for bundle in snapshot.bundles:
        if bundle.stay_id:
            continue
        q = bundle.quote
        refund, kg, purchase = _ticket_clauses(q.terms)
        differences = []
        if kg is not None and required > kg and not _baggage_charged(bundle, combinations):
            reason = "金额未知" if q.baggage_fen is None else "未入账或凭据不全"
            differences.append(f"联票超额行李补费待核（{reason}）")
        for leg in (tickets[bundle.out_id], tickets[bundle.back_id]):
            name = DIRECTION[leg.direction]
            if unknown_evidence(refund) or leg.quote.terms != refund:
                differences.append(name + "退改条款")
            if (
                kg is None
                or q.baggage_included is not (kg > 0)
                or leg.quote.baggage_included != q.baggage_included
                or leg.included_kg != kg
            ):
                differences.append(name + "行李")
            elif required > kg and not _baggage_charged(leg, combinations):
                differences.append(name + "超额行李补费待核")
            if unknown_evidence(purchase) or leg.purchase_condition != purchase:
                differences.append(name + "购票条件")
        rights[q.id] = dict(
            terms=refund,
            included_kg=kg,
            purchase_condition=purchase,
            differences=differences,
            comparable=not (differences or bundle.differences or bundle.includes_transfers),
        )
    return rights


def compare_packages(snapshot: Snapshot, combinations: list[Combination]) -> None:
    if not snapshot.bundles:
        return
    bundles = {b.quote.id: b for b in snapshot.bundles}
    rights = ticket_rights(snapshot, combinations)
    stays = {s.quote.id: s for s in snapshot.stays}
    tickets = {t.quote.id: t for t in snapshot.transports}
    separate = {(c.out_id, c.back_id, c.stay_id): c for c in combinations if not c.bundle_id}
    for c in combinations:
        if not c.bundle_id:
            continue
        b = bundles[c.bundle_id]
        if b.differences:
            c.reasons.append("与单买条件不同 · " + "、".join(b.differences))
            continue
        if b.includes_transfers:
            c.reasons.append("已包含部分或全部接驳，需核对接驳权益")
            continue
        other = separate.get((c.out_id, c.back_id, c.stay_id))
        if not other:
            if b.stay_id:
                room = stays[b.stay_id]
                alternatives = [
                    _room_differences(room, s)
                    for s in snapshot.stays
                    if s.separate
                    and s.hotel == room.hotel
                    and (c.out_id, c.back_id, s.quote.id) in separate
                ]
                if alternatives:
                    differences = min(alternatives, key=lambda d: (len(d), d))
                    if differences:
                        c.reasons.append("与单买住宿条件不同 · " + "、".join(differences))
                        continue
            c.reasons.append("缺少完全一致的独立报价，无法核对同款价差")
            continue
        if not b.stay_id and (differences := rights[c.bundle_id]["differences"]):
            c.reasons.append("联票与单买权益不同或待核 · " + "、".join(differences))
            continue
        if c.group not in ("estimated", "complete") or c.group != other.group:
            continue
        out, back, stay = tickets[c.out_id], tickets[c.back_id], stays[c.stay_id]
        if b.stay_id and (
            not stay.bed or not stay.window or stay.breakfasts is None or stay.refundable is None
        ):
            c.reasons.append("住宿权益不完整，无法核对同款价差")
            continue
        if b.stay_id:
            terms = {out.quote.terms, back.quote.terms, stay.quote.terms}
            if not b.quote.terms or terms != {b.quote.terms}:
                c.reasons.append("退改条款缺失或有差异，需逐项核对")
                continue
        delta = other.total_fen - c.total_fen
        qualifier = "预计" if c.group == "estimated" else ""
        result = "节省" if delta > 0 else "多付" if delta < 0 else "相同"
        amount = f" {yuan(abs(delta))} 元" if delta else ""
        c.reasons.append(f"与同款单买相比{qualifier}{result}{amount}")


def _differences(a, b):
    differences = []

    def require(label, left, right):
        if unknown_evidence(left) or unknown_evidence(right) or left != right:
            differences.append(label)

    x, y = a.quote, b.quote
    require("退改条款", x.terms, y.terms)
    require("税费口径", x.tax_included, y.tax_included)
    if isinstance(a, StayOffer):
        if not same_property(a, b):
            differences.append("门店身份")
        for key, label in (
            ("room", "房型"),
            ("bed", "床型"),
            ("window", "窗型"),
            ("capacity", "容量"),
            ("breakfasts", "早餐"),
            ("refundable", "可退性"),
            ("checkin", "入住日"),
            ("checkout", "退房日"),
            ("confirmed", "确认方式"),
        ):
            require(label, getattr(a, key), getattr(b, key))
        for key, label in (("adults", "人数"), ("nights", "晚数"), ("rooms", "间数")):
            require(label, getattr(x, key), getattr(y, key))
        for key, label in (
            ("cancel_by", "取消截止"),
            ("hold_until", "留房截止"),
            ("desk_24h", "前台"),
            ("earliest", "入住时间"),
        ):
            if getattr(a, key) != getattr(b, key):
                differences.append(label)
        if (
            unknown_evidence(a.plan)
            or unknown_evidence(b.plan)
            or normalized(a.plan) != normalized(b.plan)
        ):
            differences.append("价计划")
    else:
        require("舱席", a.seat, b.seat)
        if a.purchase_condition != b.purchase_condition:
            differences.append("购票条件")
        if x.adults != y.adults:
            differences.append("人数")
        if (
            a.included_kg != b.included_kg
            or x.baggage_included != y.baggage_included
            or x.baggage_fen != y.baggage_fen
            or a.mode == "flight"
            and a.included_kg is None
        ):
            differences.append("行李")
        if any(unknown_evidence(v) for v in (a.code, a.origin, a.destination)):
            differences.append("班次或站点")
    return differences


def compare_cross_platform(snapshot: Snapshot, now: datetime):
    """Report quote-local prices only. No combination or inventory is changed."""
    prices = {}

    def evaluate(item):
        if item.quote.id not in prices:
            risk = check_sale(snapshot, item, now)
            if isinstance(item, StayOffer):
                risk.extend(check_room(snapshot.query, item, now, package=False))
            else:
                risk.extend(check_departure(snapshot.query, item, None if snapshot.demo else now))
            bill = price_product(snapshot.query, item)
            priced = (
                item.quote.basis == "known"
                and not risk.pending
                and not risk.excluded
                and not bill.has_estimates
                and not bill.missing
                and bill.charges
                and bill.known <= MAX_FEN
                and not unknown_evidence(item.quote.source)
                and item.quote.observed_at <= now
            )
            prices[item.quote.id] = (bill.known if priced else None, risk.expires_at)
        return prices[item.quote.id]

    comparisons = []
    for left, right in comparison_pairs(snapshot):
        a, until_a = evaluate(left)
        b, until_b = evaluate(right)
        differences = _differences(left, right)
        if a is None or b is None:
            differences.append("价格、库存或有效期")
        comparisons.append(
            dict(
                left=left.quote.id,
                right=right.quote.id,
                left_fen=a,
                right_fen=b,
                delta_fen=None if differences else abs(a - b),
                differences=differences,
                expires_at=min((t for t in (until_a, until_b) if t), default=None),
            )
        )
    return comparisons
