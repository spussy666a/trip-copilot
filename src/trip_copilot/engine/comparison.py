"""Explain package differences. Only identical, independently priced references prove savings."""

from ..models import Combination, Snapshot, StayOffer
from .pricing import yuan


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
