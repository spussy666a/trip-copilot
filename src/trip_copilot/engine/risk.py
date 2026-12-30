"""Feasibility checks for sales and dated door-to-door journeys."""

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from math import ceil

from ..models import CN, Bundle, Snapshot, StayOffer, TransportOffer, TripQuery
from .pricing import DIRECTION, SLOTS, Product, coverage_error, product_label, yuan


@dataclass(slots=True)
class Risk:
    warnings: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    pending: bool = False
    expires_at: datetime | None = None

    def verify(self, message: str) -> None:
        self.warnings.append("待核实 · " + message)
        self.pending = True

    def extend(self, other: "Risk") -> None:
        if other.warnings:
            self.warnings.extend(other.warnings)
        if other.excluded:
            self.excluded.extend(other.excluded)
        self.pending |= other.pending
        if other.expires_at and (not self.expires_at or other.expires_at < self.expires_at):
            self.expires_at = other.expires_at


def expired(expires_at: datetime | None, now: datetime) -> bool:
    return expires_at is not None and expires_at <= now


def check_sale(snapshot: Snapshot, item: Product, now: datetime) -> Risk:
    """Use only the seller of this particular ticket, room or whole package."""
    query, quote = snapshot.query, item.quote
    label = product_label(item)
    risk = Risk(expires_at=quote.expires_at)
    mismatch = coverage_error(query, item)
    if mismatch:
        risk.excluded.append(label + mismatch)
    if not snapshot.demo:
        if quote.observed_at > now:
            risk.verify(f"{label}采价时间在未来")
        ttl = timedelta(minutes=10 if isinstance(item, StayOffer) else 5)
        local_expiry = quote.observed_at + ttl
        if not risk.expires_at or local_expiry < risk.expires_at:
            risk.expires_at = local_expiry
    if expired(risk.expires_at, now):
        risk.verify(f"{label}报价已过期，仅供复盘")
    status = snapshot.provider_status.get(quote.source)
    if status and status.status not in ("ok", "cached"):
        risk.verify(f"{label}来源异常 · {status.reason or status.status}")

    lodging = isinstance(item, StayOffer)
    noun = "房间" if lodging else "同席座位"
    needed = query.rooms if lodging else query.adults
    if quote.available is None:
        risk.verify(f"{label}{noun}余量未知")
    elif quote.available == 0:
        risk.excluded.append(f"{label}无房" if lodging else f"{label}已售罄")
    elif quote.available < needed:
        risk.excluded.append(f"{label}{noun}余量不足，剩 {quote.available}，需要 {needed}")
    if isinstance(item, StayOffer):
        if item.confirmed is not True:
            risk.verify("住宿订单需酒店确认" if item.confirmed is False else "住宿确认方式未知")
    if isinstance(item, Bundle):
        if item.stay_id and item.stay_confirmed is not True:
            risk.verify("套餐住宿尚未确认")
        if len(item.includes_transfers) != len(set(item.includes_transfers)):
            risk.excluded.append(f"{label}接驳覆盖重复")
        for difference in item.differences:
            risk.warnings.append(f"{label}条件差异 · {difference}")
    return risk


def check_departure(query: TripQuery, t: TransportOffer, now: datetime | None) -> Risk:
    risk = Risk()
    name = DIRECTION[t.direction]
    day, window = (
        (query.depart, query.out_window)
        if t.direction == "out"
        else (query.return_date, query.back_window)
    )
    depart, arrive = t.depart_at.astimezone(CN), t.arrive_at.astimezone(CN)
    if now is not None and depart <= now:
        risk.excluded.append(f"{name}班次已出发")
    if t.mode not in query.modes:
        risk.excluded.append(f"{name}交通方式不符合要求")
    if depart.date() != day or not window[:5] <= depart.strftime("%H:%M") <= window[6:]:
        risk.excluded.append(f"{name}出发日期或时窗不符，要求 {day} {window}")
    if not t.seat:
        risk.verify(f"{name}舱位或席别未明确")
    if t.direction == "back" and depart.hour < 8:
        risk.warnings.append("返程早班，请提前确认离店手续及到站接驳")
    if arrive.date() != depart.date():
        risk.warnings.append(f"{name}班次跨日，{arrive:%m-%d %H:%M} 到站")
    return risk


def station_changes(out: TransportOffer, back: TransportOffer) -> list[str]:
    same_mode = out.mode == back.mode
    if same_mode and out.origin == back.destination and out.destination == back.origin:
        return []
    kind = "异机场" if out.mode == "flight" else "异车站"
    out_kind = back_kind = ""
    if not same_mode:
        kind = "机场与车站不同"
        out_kind, back_kind = ("机场", "车站") if out.mode == "flight" else ("车站", "机场")
    return [
        f"往返{kind} · {side}为{out_kind}{a}和{back_kind}{b}，请分别安排接驳"
        for side, a, b in (
            ("出发地", out.origin, back.destination),
            ("目的地", out.destination, back.origin),
        )
        if not same_mode or a != b
    ]


def check_room(query: TripQuery, stay: StayOffer, now: datetime, *, package: bool) -> Risk:
    risk = Risk()
    if not stay.room or not stay.plan:
        risk.verify("具体房型或价计划不明")
    if query.room_type and stay.room and query.room_type not in stay.room:
        risk.excluded.append("房型与指定条件不符")
    if stay.hold_uncertain:
        risk.verify("留房截止时间冲突或日期不明，请向酒店确认")
    if stay.earliest and stay.earliest.astimezone(CN).date() > query.checkout:
        risk.excluded.append("最早入住时间已超过退房日期")
    if stay.earliest and stay.hold_until and stay.earliest > stay.hold_until:
        risk.excluded.append(f"最早入住晚于留房截止 {stay.hold_until.astimezone(CN):%m-%d %H:%M}")
    if (stay.checkin and stay.checkin != query.checkin) or (
        stay.checkout and stay.checkout != query.checkout
    ):
        risk.excluded.append("入住或退房日期与查询不符")
    elif stay.checkin is None or stay.checkout is None:
        risk.verify("住宿起止日期不明")
    if stay.capacity is None:
        risk.verify("房间容量未知")
    elif max(query.occupancy) > stay.capacity:
        risk.excluded.append(f"单间入住人数超过容量 {stay.capacity} 人")
    if query.checkout < query.return_date:
        risk.warnings.append("退房至返程间有住宿空档，请核对行李寄存和住宿")
    if package:
        # The reference describes a room. Its seller does not guarantee package rights.
        if query.refundable_only:
            risk.verify("套餐是否可退须单独核对")
        return risk
    if stay.cancellation_conflict:
        risk.verify("住宿退改条款冲突")
    if stay.refundable is False or (stay.cancel_by is not None and stay.cancel_by <= now):
        message = "住宿不可退" if stay.refundable is False else "住宿免费取消截止时间已过"
        if query.refundable_only:
            risk.excluded.append(message + "，不符合可退要求")
        else:
            risk.warnings.append(message + "，请先确认往返交通")
    elif stay.refundable is None:
        if query.refundable_only:
            risk.verify("住宿退改政策不明")
        else:
            risk.warnings.append("住宿退改政策不明，需核对")
    return risk


@dataclass(slots=True)
class Journey:
    risk: Risk
    minutes: int | None
    start_at: datetime | None
    end_at: datetime | None
    latest_start: datetime
    earliest_end: datetime


def journey(
    query: TripQuery,
    transport: TransportOffer,
    start: int | None,
    end: int | None,
    stay: StayOffer | None,
) -> Journey:
    """Compute an endpoint even if the access time at the other end is missing."""
    t = transport
    out = t.direction == "out"
    name = DIRECTION[t.direction]
    risk = Risk()
    depart, arrive = t.depart_at.astimezone(CN), t.arrive_at.astimezone(CN)
    buffer, exit_time = (
        (query.flight_buffer_min, query.flight_exit_min)
        if t.mode == "flight"
        else (query.rail_buffer_min, query.rail_exit_min)
    )
    earliest = arrive + timedelta(minutes=exit_time)
    latest = depart - timedelta(minutes=buffer)
    start_at = None if start is None else latest - timedelta(minutes=start)
    end_at = None if end is None else earliest + timedelta(minutes=end)
    if start is None:
        risk.verify(SLOTS[t.direction + "_start"] + "耗时未知")
    if end is None:
        risk.verify(SLOTS[t.direction + "_end"] + "耗时未知")
    minutes = None
    if start_at is not None and end_at is not None:
        minutes = ceil((end_at - start_at).total_seconds() / 60)
    if start_at and start_at.date() < depart.date():
        risk.warnings.append(f"{name}需提前一天出发接驳，{start_at:%m-%d %H:%M} 动身")
    if end_at and end_at.date() > depart.date() and arrive.date() == depart.date():
        risk.warnings.append(f"{name}接驳后跨日，{end_at:%m-%d %H:%M} 抵达")
    limit = query.hotel_by if out else query.arrive_by
    goal = "到店" if out else "到家"
    if limit:
        if (end_at or earliest) > limit:
            risk.excluded.append(f"{name}超过最晚{goal}时间 {limit.astimezone(CN):%m-%d %H:%M}")
        elif end_at is None:
            risk.verify(f"能否按时{goal}尚不确定")
    if out and stay:
        _check_arrival(risk, query, stay, earliest, end_at)
    if out and end_at and end_at.hour < 6 and not (stay and _staffed(stay)):
        risk.warnings.append(f"凌晨到店 · {end_at:%m-%d %H:%M}，请核对首晚留房和前台接待")
    if not out and depart.weekday() == 6:
        if end_at and end_at.weekday() == 0:
            risk.warnings.append(f"周一到家 · {end_at:%m-%d %H:%M}，请预留休息时间")
        elif end_at is None and (earliest.date() > depart.date() or earliest.hour >= 23):
            risk.verify(f"可能周一到家，最早 {earliest:%m-%d %H:%M} 出站，回家接驳耗时未知")
    # Unknown access takes at least zero minutes. Bounds are never reported as observations.
    return Journey(risk, minutes, start_at, end_at, start_at or latest, end_at or earliest)


def _staffed(stay: StayOffer) -> bool:
    return stay.desk_24h is True and bool(stay.desk_source)


def _check_arrival(
    risk: Risk, query: TripQuery, stay: StayOffer, earliest: datetime, hotel_at: datetime | None
) -> None:
    if stay.hold_until and (hotel_at or earliest) > stay.hold_until:
        risk.excluded.append(
            f"高危 · 到店晚于最晚留房时间 {stay.hold_until.astimezone(CN):%m-%d %H:%M} · {stay.quote.source}"
        )
    if hotel_at is None:
        if earliest.date() > query.checkout:
            risk.excluded.append("最早出站已超过退房日期")
        if not _staffed(stay) and (earliest.time() >= time(23) or earliest.date() > query.checkin):
            risk.verify("深夜抵达，需确认凌晨留房和接驳")
        return
    # A Saturday 02:25 arrival can still use a Friday night reservation.
    if hotel_at.date() > query.checkout:
        risk.excluded.append("到店时已超过退房日期")
    if stay.earliest and hotel_at < stay.earliest:
        risk.warnings.append(f"早于最早入住时间 {stay.earliest.astimezone(CN):%m-%d %H:%M}，需等候")
    if hotel_at.date() < query.checkin or (
        hotel_at.date() == query.checkin
        and hotel_at.hour < 6
        and (not stay.earliest or hotel_at < stay.earliest)
    ):
        risk.verify("高危 · 到店早于所订房晚，需确认前一晚住宿")
    if not stay.hold_until and not _staffed(stay):
        if hotel_at.date() > query.checkin:
            risk.verify("高危 · 跨日到店，需确认凌晨留房")
        elif hotel_at.hour >= 23 and stay.desk_24h is not True:
            risk.verify("高危 · 深夜到店，需确认前台接待和最晚留房时间")


def check_budget(
    query: TripQuery, risk: Risk, known: int, total: int | None, estimated: bool
) -> int | None:
    budget = query.budget_fen
    if budget is None:
        return None
    balance = budget - (known if total is None else total)
    if balance < 0:
        prefix = "已知小计至少" if total is None else ("预计" if estimated else "")
        message = f"{prefix}超预算 {yuan(-balance)} 元"
        if query.hard_budget:
            risk.excluded.append(message + "，超过硬上限")
        else:
            risk.warnings.append(message)
    return None if total is None else balance
