"""Explain package differences. Only identical, independently priced references prove savings."""

from datetime import datetime

from ..models import MAX_FEN, Combination, Snapshot, StayOffer
from ..resolver import comparison_pairs, normalized, same_property, unknown_evidence
from .pricing import price_product, yuan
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


def compare_packages(snapshot: Snapshot, combinations: list[Combination]) -> None:
    if not snapshot.bundles:
        return
    bundles = {b.quote.id: b for b in snapshot.bundles}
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
        if c.group not in ("estimated", "complete") or c.group != other.group:
            continue
        out, back, stay = tickets[c.out_id], tickets[c.back_id], stays[c.stay_id]
        if b.stay_id and (
            not stay.bed or not stay.window or stay.breakfasts is None or stay.refundable is None
        ):
            c.reasons.append("住宿权益不完整，无法核对同款价差")
            continue
        terms = {out.quote.terms, back.quote.terms}
        if b.stay_id:
            terms.add(stay.quote.terms)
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
