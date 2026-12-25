from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trip_copilot.engine.combine import build_report
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import CN, ProviderStatus


@pytest.fixture
def sample():
    return read_snapshot(Path("tests/fixtures/sha-ctu-weekend.json"), {})


NOW = datetime(2026, 12, 23, 10, tzinfo=CN)


def choice(sample):
    return build_report(sample, NOW).combinations[0]


def test_transfer_source_and_leave_time(sample):
    sample.transfers[0].source = "failed"
    sample.provider_status["failed"] = ProviderStatus(status="expired")
    assert choice(sample).group == "pending"
    sample.provider_status.clear()
    sample.demo = False
    now = datetime(2027, 1, 8, 18, 0, tzinfo=CN)
    for item in [*sample.transports, *sample.stays]:
        item.quote.observed_at = now
    c = build_report(sample, now).combinations[0]
    assert c.group == "pending" and "建议动身时间" in " ".join(c.warnings)
    assert c.expires_at < now


def test_explicit_room_name(sample):
    sample.query.room_type = "不匹配的房型"
    assert choice(sample).group == "excluded"
    sample.query.room_type = sample.stays[0].room
    assert choice(sample).group == "estimated"


def test_impossible_checkin_and_pending_package():
    s = read_snapshot(Path("examples/weekend.json"), {}, True)
    s.bundles[1].stay_confirmed = False
    package = next(c for c in build_report(s, NOW).combinations if c.bundle_id == "package")
    assert "套餐住宿尚未确认" in " ".join(package.warnings)
    s.stays[0].earliest = datetime(2027, 1, 10, 18, 0, tzinfo=CN)
    c = next(c for c in build_report(s, NOW).combinations if c.id == "out1|back1|stay1|")
    assert any("最早入住" in x for x in c.excluded)


def test_door_to_door_by_direction_local_time_and_mode(sample):
    out, back = sample.transports
    out.depart_at = out.depart_at.astimezone(UTC)
    back.arrive_at = back.arrive_at.astimezone(UTC)
    c = choice(sample)
    assert (c.out_minutes, c.back_minutes) == (35 + 120 + 190 + 30 + 40, 40 + 120 + 170 + 30 + 35)
    assert c.hotel_at == datetime(2027, 1, 8, 23, 10, tzinfo=CN)
    assert c.home_at == datetime(2027, 1, 10, 22, 35, tzinfo=CN)
    assert not c.excluded
    sample.query.flight_buffer_min = 90
    back.mode = "rail"
    c = choice(sample)
    assert c.out_minutes == 385 and c.back_minutes == 295
    assert c.home_at == datetime(2027, 1, 10, 22, 15, tzinfo=CN)


def test_midnight_hold_and_no_invented_deadline(sample):
    sample.transports[0].arrive_at = datetime(2027, 1, 9, 1, 15, tzinfo=CN)
    s = sample.stays[0]
    s.hold_until = datetime(2027, 1, 8, 22, 30, tzinfo=CN)
    c = choice(sample)
    assert c.hotel_at == datetime(2027, 1, 9, 2, 25, tzinfo=CN)
    assert c.group == "excluded" and "留房" in " ".join(c.excluded)
    assert "跨日" in " ".join(c.warnings)
    assert c.total_fen == 352000
    s.hold_until, s.earliest = None, datetime(2027, 1, 8, 14, tzinfo=CN)
    c = choice(sample)
    assert c.group == "pending" and "确认凌晨留房" in " ".join(c.warnings)
    s.hold_until = c.hotel_at
    assert choice(sample).group == "estimated"


def test_monday_home_allowed_unless_deadline(sample):
    sample.transports[1].arrive_at = datetime(2027, 1, 10, 23, 10, tzinfo=CN)
    c = choice(sample)
    assert c.home_at == datetime(2027, 1, 11, 0, 15, tzinfo=CN)
    assert "跨日" in " ".join(c.warnings) and c.group == "estimated"
    assert "周一到家" in " ".join(c.warnings)
    sample.query.arrive_by = c.home_at - timedelta(minutes=16)
    c = choice(sample)
    assert c.group == "excluded" and "最晚到家" in " ".join(c.excluded)
    sample.query.arrive_by = c.home_at
    assert choice(sample).group == "estimated"


@pytest.mark.parametrize("mode,kind", [("flight", "机场"), ("rail", "车站")])
def test_station_changes_and_unknown_late_transfers(sample, mode, kind):
    out, back = sample.transports
    out.mode = back.mode = mode
    out.destination = "成都天府"
    out.arrive_at = datetime(2027, 1, 9, 0, 20, tzinfo=CN)
    back.destination = "上海浦东"
    back.arrive_at = datetime(2027, 1, 10, 22, 55, tzinfo=CN)
    sample.transfers.clear()
    c = choice(sample)
    warnings = " ".join(c.warnings)
    assert "异" + kind in warnings
    assert all(x in warnings for x in ("天府", "双流", "浦东", "虹桥", "凌晨", "可能周一到家"))
    assert c.home_at is c.hotel_at is None


def test_crossing_midnight_does_not_imply_room_already_checked_out(sample):
    sample.transports[0].arrive_at = datetime(2027, 1, 9, 1, 15, tzinfo=CN)
    sample.query.checkout = sample.stays[0].checkout = sample.query.checkin + timedelta(days=1)
    sample.stays[0].quote.nights = 1
    c = choice(sample)
    assert c.hotel_at.date() == sample.query.checkout
    assert c.group == "estimated" and c.total_fen == 312000


def test_missing_transfer_times_are_not_free_or_zero_minutes(sample):
    sample.query.arrive_by = datetime(2027, 1, 10, 23, tzinfo=CN)
    sample.transfers[-1].minutes = None
    sample.transfers[0].minutes = None
    c = choice(sample)
    assert c.hotel_at is not None and c.home_at is None
    assert c.back_minutes is c.out_minutes is None
    assert c.total_fen == 352000 and c.group == "pending"
    assert "按时到家" in " ".join(c.warnings)
    sample.transfers.clear()
    c = choice(sample)
    assert c.hotel_at is c.home_at is c.total_fen is None
    assert len(c.missing) == 4 and c.known_fen == 340000


@pytest.mark.parametrize("direction", ["out", "back"])
def test_window_not_relaxed_if_no_train(sample, direction):
    t = next(t for t in sample.transports if t.direction == direction)
    t.mode = "rail"
    setattr(sample.query, direction + "_window", "19:00-20:00")
    report = build_report(sample, NOW)
    assert report.combinations[0].group == "excluded" and not report.recommended_ids
    assert any("高铁" in issue and "时窗" in issue for issue in report.issues)
    assert report.query.depart == sample.query.depart


def test_hotel_arrival_limit_independent_of_flight(sample):
    sample.query.hotel_by = sample.transports[0].arrive_at + timedelta(minutes=30)
    assert "最晚到店" in " ".join(choice(sample).excluded)
    sample.query.hotel_by = None
    sample.transports[0].depart_at -= timedelta(days=1)
    assert "日期" in " ".join(choice(sample).excluded)


def test_room_capacity_occupancy_and_availability(sample):
    s = sample.stays[0]
    s.capacity = 1
    assert "容量" in " ".join(choice(sample).excluded)
    sample.query.rooms, sample.query.occupancy, s.quote.rooms = 2, [1, 1], 2
    assert not choice(sample).excluded
    s.quote.available = 1
    assert "房间余量不足" in " ".join(choice(sample).excluded)
    s.quote.available = 0
    assert "无房" in " ".join(choice(sample).excluded)
    s.quote.available = 2
    s.confirmed = False
    assert choice(sample).group == "pending"


def test_remaining_seats_and_other_sources_are_independent(sample):
    q = sample.transports[0].quote
    sample.provider_status["别家"] = ProviderStatus(status="timeout", reason="查询超时")
    assert choice(sample).group == "estimated"
    q.available = 1
    assert "余量不足" in " ".join(choice(sample).excluded)
    q.available = 0
    assert "售罄" in " ".join(choice(sample).excluded)
    q.available = None
    assert choice(sample).group == "pending"
    q.available = 2
    sample.provider_status[q.source] = ProviderStatus(status="invalid", reason="字段异常")
    c = choice(sample)
    assert "字段异常" in " ".join(c.warnings) and c.group == "pending"


def test_expiry_retains_old_quote_but_not_current_ranking(sample):
    q = sample.transports[0].quote
    q.expires_at = NOW
    sample.stays[0].quote.expires_at = NOW + timedelta(minutes=15)
    report = build_report(sample, NOW)
    (c,) = report.combinations
    assert c.expires_at == NOW and c.total_fen == 352000 and c.group == "pending"
    assert "已过期" in " ".join(c.warnings)
    assert report.selected_id == c.id and not report.recommended_ids


def test_budget_preference_and_hard_ceiling_including_lower_bound(sample):
    sample.transports[0].quote.amount_fen = 95000
    c = choice(sample)
    assert c.group == "estimated" and c.known_fen == 400000
    assert c.total_fen == 412000 and c.balance_fen == -12000
    assert "预计超预算 120.00 元" in c.warnings
    sample.query.hard_budget = True
    assert choice(sample).group == "excluded"
    sample.transports[1].quote.amount_fen = None
    assert choice(sample).group == "pending"
    sample.query.budget_fen = 250000
    c = choice(sample)
    assert c.group == "excluded" and c.balance_fen is None
    assert "至少超预算 300.00 元" in " ".join(c.excluded)


def test_refund_policy_and_deadline(sample):
    stay = sample.stays[0]
    stay.refundable = False
    assert "不可退" in " ".join(choice(sample).warnings)
    sample.query.refundable_only = True
    assert choice(sample).group == "excluded"
    stay.refundable = None
    assert choice(sample).group == "pending"
    stay.refundable, stay.cancel_by = True, NOW
    assert "截止时间已过" in " ".join(choice(sample).excluded)


def test_coverage_mismatch_does_not_extend_the_old_price(sample):
    sample.stays[0].quote.nights = 1
    c = choice(sample)
    assert c.group == "excluded" and c.known_fen == 260000 and c.total_fen is None
    assert "晚数" in " ".join(c.excluded)


@pytest.mark.parametrize(("item", "minutes"), [("out", 5), ("back", 5), ("stay", 10)])
def test_live_local_expiry_and_shorter_supplier_deadlines(sample, item, minutes):
    sample.demo = False
    offers = dict(zip(("out", "back", "stay"), sample.transports + sample.stays, strict=True))
    for offer in offers.values():
        offer.quote.observed_at = NOW
    q = offers[item].quote
    q.observed_at = NOW - timedelta(minutes=minutes)
    expired = choice(sample)
    assert expired.expires_at == NOW and expired.group == "pending"
    assert expired.total_fen == 352000 and "过期" in " ".join(expired.warnings)
    q.observed_at += timedelta(seconds=2)
    q.expires_at = NOW + timedelta(hours=1)
    assert choice(sample).expires_at == NOW + timedelta(seconds=2)
    q.expires_at = NOW + timedelta(seconds=1)
    assert choice(sample).expires_at == q.expires_at and choice(sample).group == "estimated"


def test_future_quote_and_past_departure_cannot_win(sample):
    sample.demo = False
    for item in sample.transports + sample.stays:
        item.quote.observed_at = NOW
    sample.transports[0].quote.observed_at += timedelta(seconds=1)
    c = choice(sample)
    assert c.group == "pending" and "未来" in " ".join(c.warnings)
    assert not build_report(sample, NOW).recommended_ids
    report = build_report(sample, sample.transports[0].depart_at)
    assert not report.recommended_ids
    assert "已出发" in " ".join(report.combinations[0].excluded)
