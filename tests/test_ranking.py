from datetime import datetime, timedelta
from pathlib import Path

import pytest

from trip_copilot.engine.combine import _Builder, build_report
from trip_copilot.engine.ranking import rank_combinations, recommend
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import CN, Bundle, Combination

NOW = datetime(2026, 12, 23, 10, tzinfo=CN)


def point(identifier, cost, duration, group="complete", risk=False):
    return Combination(
        id=identifier,
        group=group,
        total_fen=cost,
        out_minutes=duration,
        back_minutes=20,
        warnings=["确认取消政策"] if risk else [],
    )


def test_numerically_tied_scores_use_lower_cost():
    choices = [point("a", 100, 20), point("b", 200, 10), point("c", 400, 0)]
    assert rank_combinations(choices, 0.4)[0].id == "a"


def test_frontier_duplicates_equal_duration_and_equal_price():
    choices = [
        point("a", 300, 5),
        point("b", 100, 20),
        point("c", 150, 20),
        point("d", 300, 8),
        point("e", 100, 20),
        point("f", 180, 11),
        point("g", 200, 15),
    ]
    recommend(choices, 0.5)
    assert {c.id for c in choices if c.frontier} == {"a", "b", "e", "f"}
    assert all(c.reasons for c in choices if not c.frontier)
    assert rank_combinations(choices, 0)[0].id == "b"
    assert rank_combinations(choices, 1)[0].id == "a"
    assert rank_combinations(choices, 0.5)[0].id == "f"


def test_zero_ranges_tie_breaks_and_no_bill_rewrite():
    choices = [point("a", 100, 10, risk=True), point("d", 100, 10), point("b", 100, 10)]
    before = [c.model_dump() for c in choices]
    for weight in (0, 0.1, 0.5, 1):
        assert [c.id for c in rank_combinations(choices, weight)] == ["b", "d", "a"]
    assert [c.model_dump() for c in choices] == before
    assert recommend(choices, 0.3) == ["b"]
    assert {"综合推荐", "省时", "省钱"} <= set(choices[0].reasons)


def test_compare_only_within_evidence_group():
    choices = [
        point("pending", 50, 10, "pending"),
        point("excluded", 30, 2, "excluded"),
        point("estimate", 80, 20, "estimated"),
        point("complete", 90, 25),
    ]
    assert recommend(choices, 0.5) == ["complete"]
    assert [c.id for c in choices] == ["complete", "estimate", "pending", "excluded"]
    assert {c.id for c in choices if c.frontier} == {"complete", "estimate"}


def test_filtering_refreshes_frontier_without_stale_reasons():
    a, b = point("a", 100, 5), point("b", 140, 10)
    b.reasons.append("套餐权益待核")
    assert recommend([a, b], 0.5) == ["a"]
    assert not b.frontier
    assert recommend([b], 0.5) == ["b"]
    assert b.frontier and b.reasons == ["套餐权益待核", "综合推荐", "省钱", "省时"]


def test_refresh_preserves_expired_selection_without_recommending_it():
    snapshot = many_offers(2, 1)
    snapshot.transports[1].quote.expires_at = NOW + timedelta(seconds=30)
    before = build_report(snapshot, NOW)
    chosen = next(c for c in before.combinations if c.out_id == snapshot.transports[1].quote.id)
    before.selected_id = chosen.id
    after = build_report(before, NOW + timedelta(minutes=1))
    assert after.selected_id == chosen.id and chosen.id not in after.recommended_ids
    refreshed = next(c for c in after.combinations if c.id == chosen.id)
    assert refreshed.total_fen == chosen.total_fen and refreshed.group == "pending"


def many_offers(tickets=20, rooms=10):
    s = read_snapshot(Path("tests/fixtures/sha-ctu-weekend.json"), {})

    def copy_offer(item, index):
        copy = item.model_copy(deep=True)
        copy.quote.id += f".{index}"
        copy.quote.amount_fen += index * 100
        if hasattr(copy, "mode"):
            copy.arrive_at -= timedelta(minutes=index)
            if index % 5 == 4:
                copy.mode, copy.seat = "rail", "二等座"
        return copy

    s.transports = [copy_offer(t, i) for t in s.transports for i in range(tickets)]
    s.stays = [copy_offer(s.stays[0], i) for i in range(rooms)]
    return s


def test_stable_ids_ordering_and_mixed_modes():
    sample = many_offers(5, 2)
    first = build_report(sample, NOW)
    sample.transports.reverse()
    sample.stays.reverse()
    second = build_report(sample, NOW)
    assert first.recommended_ids == second.recommended_ids
    assert [c.id for c in first.combinations] == [c.id for c in second.combinations]
    assert len(set(c.id for c in first.combinations)) == 50
    modes = {t.quote.id: t.mode for t in first.transports}
    assert {(modes[c.out_id], modes[c.back_id]) for c in first.combinations} == {
        ("flight", "flight"),
        ("rail", "rail"),
        ("flight", "rail"),
        ("rail", "flight"),
    }
    sample.query.modes = ["rail"]
    report = build_report(sample, NOW)
    assert sum(c.group == "estimated" for c in report.combinations) == 2
    assert all(
        modes[c.out_id] == modes[c.back_id] == "rail"
        for c in report.combinations
        if c.id in report.recommended_ids
    )


def test_stratification_and_four_thousand_join_limit():
    report = build_report(many_offers(22, 12), NOW)
    assert len(report.combinations) == 4000
    assert len({c.id for c in report.combinations}) == 4000
    modes = {t.quote.id: t.mode for t in report.transports}
    assert {modes[c.out_id] for c in report.combinations} == {"rail", "flight"}
    assert any("保留" in issue for issue in report.issues)
    assert report.recommended_ids and any(c.frontier for c in report.combinations)


def test_mixed_leads_keep_early_round_trip_even_when_cheaper_choices_exist():
    s = many_offers(35, 1)
    for i, t in enumerate(s.transports):
        t.quote.basis = "lead"
        t.quote.available = None
        t.mode = "flight"
        if i % 35 < 32:
            t.quote.amount_fen = None
        if i % 35 != 34:
            t.destination += "异站"
    report = build_report(s, NOW)
    selected = next(c for c in report.combinations if c.id == report.selected_id)
    assert selected.reference_subtotal_fen and not report.recommended_ids
    assert any(
        c.out_id == "out1.34" and c.back_id == "back1.34" and c.reference_subtotal_fen == 263600
        for c in report.combinations
    )
    assert any("截断 15" in reason for reason in report.issues)


def test_station_pair_survives_when_neither_cheapest_nor_earliest():
    sample = many_offers(30, 1)
    for i, item in enumerate(sample.transports):
        item.mode = "flight"
        item.quote.basis = "lead"
        if i % 30 != 15:
            item.destination += str(i)
    report = build_report(sample, NOW)
    assert any(c.out_id == "out1.15" and c.back_id == "back1.15" for c in report.combinations)


@pytest.mark.parametrize("expired_peer", [False, True])
def test_expired_leads_cannot_displace_the_only_current_departure(expired_peer):
    s = many_offers(21, 1)
    s.transports = s.transports[:22]
    for i, t in enumerate(s.transports[:21]):
        t.mode = "flight"
        t.quote.basis = "lead"
        t.quote.available = None
        t.quote.amount_fen = 75000 if i == 20 else 20000
        t.quote.expires_at = NOW + timedelta(minutes=5) if i == 20 else NOW
        t.arrive_at += timedelta(minutes=2 * i)
    if expired_peer:
        s.transports[-1].quote.expires_at = NOW
    report = build_report(s, NOW)
    assert len(report.combinations) == 20
    current = [c for c in report.combinations if c.out_id == "out1.20"]
    assert len(current) == 1 and current[0].reference_subtotal_fen == 150000
    assert not report.recommended_ids
    if expired_peer:
        assert all(c.expires_at <= NOW and not c.frontier for c in report.combinations)
    else:
        assert report.selected_id == current[0].id


def test_expired_stays_only_fill_spare_places_and_all_expired_never_rank():
    s = many_offers(1, 11)
    for room in s.stays[:10]:
        room.quote.expires_at = NOW
    s.stays[-1].quote.available = None
    s.stays[-1].quote.basis = "lead"
    s.stays[-1].quote.amount_fen = None
    report = build_report(s, NOW)
    assert len(report.combinations) == 10
    assert any(c.stay_id == "stay1.10" and not c.expires_at for c in report.combinations)
    assert report.selected_id.endswith("|stay1.10|")
    s.stays[-1].quote.expires_at = NOW
    for ticket in s.transports:
        ticket.quote.expires_at = NOW
    report = build_report(s, NOW)
    assert len(report.combinations) == 10
    assert not report.recommended_ids
    assert all(c.expires_at <= NOW and not c.frontier for c in report.combinations)


def test_trial_skips_expired_pair_before_accepting_a_current_pair():
    s = many_offers(21, 1)
    s.transports = s.transports[:23]
    for t in s.transports:
        t.mode = "flight"
    early, later = s.transports[-2:]
    early.quote.expires_at = NOW
    early.quote.amount_fen = 20000
    later.quote.amount_fen = 80000
    s.query.hard_budget = True
    s.query.budget_fen = 300000
    s.transports[20].quote.basis = "lead"
    s.transports[20].quote.amount_fen = 75000
    s.transports[20].arrive_at += timedelta(minutes=40)
    report = build_report(s, NOW)
    usable = [c for c in report.combinations if not c.expires_at and not c.excluded]
    assert [(c.out_id, c.back_id) for c in usable] == [("out1.20", later.quote.id)]


@pytest.mark.parametrize(
    "mode,rename,expected",
    [("rail", False, 2), ("rail", True, 2), ("flight", False, 0), ("flight", True, 1)],
)
def test_station_matching_checks_mode_at_both_ends(mode, rename, expected):
    sample = many_offers(1, 1)
    out, back = sample.transports
    back.mode = mode
    back.origin = out.destination + ("站" if rename else "")
    back.destination = out.origin
    (choice,) = build_report(sample, NOW).combinations
    warnings = [w for w in choice.warnings if "分别安排接驳" in w]
    assert len(warnings) == expected
    if mode == "rail":
        assert all("机场与车站不同" in w for w in warnings)
        assert any("出发地" in w for w in warnings) and any("目的地" in w for w in warnings)


@pytest.mark.parametrize("constraint", ["hotel_by", "arrive_by", "hold", "hard_budget", "transfer"])
def test_hard_constraints_precede_limit(constraint):
    s = many_offers(25, 1)
    for t in s.transports:
        t.mode = "flight"
        t.arrive_at += timedelta(minutes=int(t.quote.id.split(".")[-1]))
    direction = "back" if constraint == "arrive_by" else "out"
    for t in s.transports:
        if t.direction == direction and not t.quote.id.endswith(".24"):
            if constraint == "hard_budget":
                t.quote.amount_fen = 999999
            elif constraint == "transfer":
                s.transfers.append(
                    s.transfers[1].model_copy(update={"transport_id": t.quote.id, "minutes": 200})
                )
            else:
                t.arrive_at += timedelta(hours=2)
    if constraint == "hard_budget":
        s.query.hard_budget = True
    elif constraint == "arrive_by":
        s.query.arrive_by = datetime(2027, 1, 10, 23, tzinfo=CN)
    elif constraint == "hold":
        s.stays[0].hold_until = datetime(2027, 1, 8, 23, 30, tzinfo=CN)
    else:
        s.query.hotel_by = datetime(2027, 1, 8, 23, 30, tzinfo=CN)
    report = build_report(s, NOW)
    assert report.recommended_ids
    assert {getattr(c, direction + "_id") for c in report.combinations} == {direction + "1.24"}
    assert any("硬约束" in msg and "24" in msg for msg in report.issues)


def roundtrip_rooms(side="back", price=40000, verified=False):
    sample = read_snapshot(Path("tests/fixtures/sha-ctu-weekend.json"), {})
    out, back = sample.transports
    out.separate = side in ("out", "both")
    back.separate = side in ("back", "both")
    ticket = back.quote.model_copy(update={"id": "rt", "unit": "group", "amount_fen": 260000})
    sample.bundles = [Bundle(quote=ticket, out_id="out1", back_id="back1")]
    for transfer in sample.transfers:
        transfer.estimated = not verified
    sample.stays = [sample.stays[0].model_copy(deep=True) for _ in range(11)]
    for i, room in enumerate(sample.stays):
        room.quote.id = f"h{i:02}"
        room.quote.amount_fen = price if i == 10 else 30000 if i else 50000
        if i < 10:
            room.hold_until = datetime(2027, 1, 8, 22, tzinfo=CN)
    return sample


@pytest.mark.parametrize("side", ["back", "out"])
@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("variant", ["original", "highest", "reverse", "swap", "ten"])
def test_room_limit_prefers_live_roundtrip_over_one_way(side, verified, variant):
    price = 60000 if variant == "highest" else 40000
    sample = roundtrip_rooms(side, price, verified)
    target = sample.stays[-1]
    if variant == "swap":
        sample.stays[0].quote.id, target.quote.id = "h10", "h00"
    elif variant == "ten":
        sample.stays.pop(-2)
    elif variant == "reverse":
        sample.stays.reverse()
    if side == "out":
        sample.query.arrive_by = datetime(2027, 1, 10, 23, tzinfo=CN)
        for room in sample.stays:
            if room is not target:
                room.hold_until = target.hold_until
                sample.transfers.append(
                    sample.transfers[3].model_copy(update={"stay_id": room.quote.id, "minutes": 95})
                )
    report = build_report(sample, NOW)
    assert len({c.stay_id for c in report.combinations}) == 10
    assert report.recommended_ids == [f"out1|back1|{target.quote.id}|rt"]
    (trip,) = [c for c in report.combinations if c.group in ("complete", "estimated")]
    assert trip.id == report.selected_id == report.recommended_ids[0]
    assert trip.group == ("complete" if verified else "estimated")
    assert trip.price_display_state == ("verified" if verified else "estimated")
    assert trip.hotel_at == datetime(2027, 1, 8, 23, 10, tzinfo=CN)
    assert trip.total_fen == 272000 + 2 * price
    assert trip.balance_fen == 400000 - trip.total_fen
    assert sum(c.group == "pending" for c in report.combinations) == 10
    conflict = "最晚到家" if side == "out" else "最晚留房"
    assert sum(conflict in " ".join(c.excluded) for c in report.combinations) == 9


@pytest.mark.parametrize("side", ["none", "both"])
def test_room_limit_with_complete_transport(side):
    sample = roundtrip_rooms(side)
    if side == "both":
        sample.bundles.clear()
    report = build_report(sample, NOW)
    assert {c.stay_id for c in report.combinations} == {"h10"}
    assert report.recommended_ids == ["out1|back1|h10|" + ("rt" if side == "none" else "")]


@pytest.mark.parametrize("case", ["expired", "blocked", "all_conflict"])
def test_room_limit_keeps_one_way_or_conflict_diagnostics(case):
    sample = roundtrip_rooms("out" if case == "all_conflict" else "back")
    if case == "expired":
        sample.stays[-1].quote.amount_fen = 20000
        sample.bundles[0].quote.expires_at = NOW
    else:
        sample.stays[-1].hold_until = sample.stays[0].hold_until
    report = build_report(sample, NOW)
    assert not report.recommended_ids
    if case == "all_conflict":
        assert all("最晚留房" in " ".join(c.excluded) for c in report.combinations)
        assert any("所有方案均不可行" in reason for reason in report.issues)
    else:
        pending = [c for c in report.combinations if not c.bundle_id]
        assert len(pending) == 10
        assert all(c.group == "pending" and "缺少去程交通报价" in c.missing for c in pending)
        assert ("h10" in {c.stay_id for c in pending}) == (case == "expired")


def available_rooms(side="back", verified=False, live=False):
    sample = roundtrip_rooms(side, verified=verified)
    for room in sample.stays:
        room.hold_until = sample.stays[-1].hold_until
    if live:
        sample.demo = False
        for item in sample.transports + sample.bundles + sample.stays:
            item.quote.observed_at = NOW
    return sample


def only_recommendation(report, identifier, verified=False, balance=48000):
    assert report.recommended_ids == [identifier]
    (trip,) = [c for c in report.combinations if c.group in ("complete", "estimated")]
    assert trip.id == report.selected_id == identifier
    assert trip.group == ("complete" if verified else "estimated")
    assert (trip.total_fen, trip.balance_fen) == (352000, balance)
    assert not trip.expires_at or trip.expires_at > NOW


@pytest.mark.parametrize("side", ["back", "none", "independent", "mixed"])
@pytest.mark.parametrize("verified,live", [(False, False), (True, True)])
@pytest.mark.parametrize("variant", ["original", "reverse", "ten"])
def test_tier_room_with_complete_transfer(side, verified, live, variant):
    sample = available_rooms("both" if side in ("independent", "mixed") else side, verified, live)
    if side == "independent":
        sample.bundles.clear()
    if side == "mixed":
        sample.transports[0].quote.available = None
    sample.transfers[1].stay_id = "h10"
    if variant == "reverse":
        sample.stays.reverse()
    elif variant == "ten":
        sample.stays.pop(-2)
    report = build_report(sample, NOW)
    only_recommendation(report, "out1|back1|h10|" + ("rt" if sample.bundles else ""), verified)
    assert len({c.stay_id for c in report.combinations}) == 10
    assert all(c.group == "pending" for c in report.combinations if c.stay_id != "h10")


def alternate_tickets(sample, count, early=False, lead=True):
    other = sample.transports[0].model_copy(deep=True)
    other.quote.id = "out2"
    other.separate = False
    if early:
        other.arrive_at = datetime(2027, 1, 8, 20, 30, tzinfo=CN)
    else:
        other.destination = "成都天府"
    sample.transports.append(other)
    for i in range(count):
        ticket = sample.bundles[0].model_copy(deep=True)
        ticket.out_id = "out2"
        if lead:
            ticket.quote.id = f"rt{i + 2}"
            ticket.quote.basis = "lead"
            ticket.quote.amount_fen = None
        else:
            ticket.quote.id = f"cheap{i:02}"
            ticket.quote.amount_fen = 205000
        sample.bundles.append(ticket)


@pytest.mark.parametrize("status", ["lead", "expired", "sold"])
@pytest.mark.parametrize("reverse", [False, True])
def test_tier_early_lead_cannot_displace_recommendable_ticket(reverse, status):
    sample = roundtrip_rooms(verified=reverse)
    alternate_tickets(sample, 1, early=True)
    if status == "expired":
        sample.bundles[-1].quote.expires_at = NOW
    elif status == "sold":
        sample.bundles[-1].quote.available = 0
    if reverse:
        sample.bundles.reverse()
    report = build_report(sample, NOW)
    only_recommendation(report, "out1|back1|h10|rt", reverse)
    others = [c for c in report.combinations if c.bundle_id == "rt2"]
    assert len(others) == 10
    assert all(c.hotel_at == datetime(2027, 1, 8, 21, 40, tzinfo=CN) for c in others)
    assert all(c.group == ("excluded" if status == "sold" else "pending") for c in others)


@pytest.mark.parametrize("count", [1, 30])
@pytest.mark.parametrize("variant", ["original", "reverse", "ten"])
def test_tier_hard_budget_preserves_only_priced_roundtrip(count, variant):
    sample = available_rooms(verified=True, live=True)
    sample.query.hard_budget = True
    sample.query.budget_fen = 352000
    if variant == "ten":
        sample.stays.pop(-2)
    end = sample.transfers.pop(1)
    for room in sample.stays:
        cost = 3000 if room.quote.id == "h10" else 24000
        transfer = end.model_copy(update={"stay_id": room.quote.id, "amount_fen": cost})
        sample.transfers.append(transfer)
    alternate_tickets(sample, count)
    if variant == "reverse":
        sample.stays.reverse()
        sample.bundles.reverse()
    report = build_report(sample, NOW)
    only_recommendation(report, "out1|back1|h10|rt", verified=True, balance=0)
    assert len({c.bundle_id for c in report.combinations if c.bundle_id}) == min(20, count + 1)
    assert sum(c.group == "excluded" and c.bundle_id == "rt" for c in report.combinations) == 9


@pytest.mark.parametrize("reverse", [True, False])
def test_tier_ticket_overflow_with_priced_but_incomplete_alternatives(reverse):
    sample = available_rooms("none", verified=True, live=True)
    sample.transfers[1].transport_id = "out1"
    sample.transfers[1].stay_id = "h10"
    alternate_tickets(sample, 30, lead=False)
    if reverse:
        sample.bundles.reverse()
    report = build_report(sample, NOW)
    only_recommendation(report, "out1|back1|h10|rt", verified=True)
    assert len(report.combinations) == 200


@pytest.mark.parametrize("direction", ["out", "back", "both", "cross"])
def test_tier_direction_overflow_preserves_compatible_peers(direction):
    sample = available_rooms("both")
    sample.bundles.clear()
    sample.stays = sample.stays[::10] if direction == "cross" else sample.stays[-1:]
    for item in list(sample.transports):
        leg = item.direction
        if direction not in (leg, "both", "cross"):
            continue
        sample.transports.remove(item)
        access = next(t for t in sample.transfers if t.slot == leg + "_end")
        sample.transfers.remove(access)
        for i in range(21):
            flight = item.model_copy(deep=True)
            flight.quote.id = f"{leg}{i:02}"
            if i < 20:
                flight.quote.amount_fen -= 1000
            sample.transports.append(flight)
            if i == 20 or direction == "cross":
                route = {"transport_id": flight.quote.id, "stay_id": "h10" if i == 20 else "h00"}
                sample.transfers.append(access.model_copy(update=route))
    report = build_report(sample, NOW)
    out = "out1" if direction == "back" else "out20"
    back = "back1" if direction == "out" else "back20"
    if direction == "cross":
        assert report.recommended_ids == ["out20|back20|h10|"]
        trip = report.combinations[0]
        assert (trip.group, trip.total_fen, trip.balance_fen) == ("estimated", 352000, 48000)
        assert {c.stay_id for c in report.combinations if c.group == "estimated"} == {"h00", "h10"}
    else:
        only_recommendation(report, f"{out}|{back}|h10|")


@pytest.mark.parametrize("case", ["pending", "expired", "excluded"])
def test_tier_unavailable_roundtrip_retains_diagnostics(case):
    sample = available_rooms("none")
    if case == "pending":
        sample.transfers.pop(1)
    if case == "expired":
        sample.bundles[0].quote.expires_at = NOW
    if case == "excluded":
        sample.bundles[0].quote.available = 0
    report = build_report(sample, NOW)
    assert not report.recommended_ids
    if case == "excluded":
        assert all(c.excluded for c in report.combinations)
        assert any("已售罄" in issue for issue in report.issues)
    else:
        assert len(report.combinations) == 10
        assert all(c.group == "pending" and not c.frontier for c in report.combinations)
        for trip in report.combinations:
            assert trip.expires_at == NOW if case == "expired" else trip.missing


def test_tier_redundant_partner_does_not_replace_cheaper_complete_tickets():
    sample = available_rooms("none", verified=True)
    sample.stays = sample.stays[-1:]
    alternate_tickets(sample, 20, lead=False)
    for reverse in (False, True):
        if reverse:
            sample.bundles.reverse()
        report = build_report(sample, NOW)
        assert {c.bundle_id for c in report.combinations} == {f"cheap{i:02}" for i in range(20)}
        assert report.recommended_ids == ["out2|back1|h10|cheap00"]


def test_tier_pending_routes_do_not_expand_the_full_product(monkeypatch):
    sample = many_offers(30, 30)
    sample.transfers.pop(1)
    calls = 0
    original = _Builder._probe

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(_Builder, "_probe", counted)
    report = build_report(sample, NOW)
    assert not report.recommended_ids and len(report.combinations) == 4000
    assert calls <= 90


@pytest.mark.parametrize("case", ["expired", "budget", "last", "unknown"])
def test_trial_work_is_bounded_without_losing_the_only_match(case, monkeypatch):
    sample = many_offers(30, 30)
    sample.query.hard_budget = case != "expired"
    sample.query.budget_fen = {"budget": 330000, "last": 352000, "unknown": 210000}.get(
        case, 400000
    )
    for i, item in enumerate([*sample.transports, *sample.stays]):
        if hasattr(item, "mode"):
            item.mode = "flight"
        item.quote.amount_fen -= (i % 30) * 100
        if case == "expired" and getattr(item, "direction", "") == "back":
            item.quote.expires_at = NOW
        if case in ("last", "unknown") and i % 30 < 29:
            item.quote.amount_fen += 20000
    if case == "unknown":
        sample.transports[29].quote.basis = "lead"
        sample.transports[29].quote.amount_fen = None
    calls = 0
    original = _Builder._combine

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(_Builder, "_combine", counted)
    report = build_report(sample, NOW)
    assert calls <= len(report.combinations) + 90
    if case == "expired":
        assert len(report.combinations) == 4000
        assert all(c.expires_at == NOW for c in report.combinations)
        assert not report.recommended_ids
    else:
        (c,) = report.combinations
        if case == "budget":
            assert c.excluded and not report.recommended_ids
        else:
            assert c.id == "out1.29|back1.29|stay1.29|"
            if case == "unknown":
                assert c.total_fen is None and c.known_fen == 200000
                assert c.group == "pending" and not report.recommended_ids
            else:
                assert c.total_fen == 352000 and report.recommended_ids == [c.id]


def test_expired_transfer_start_reuses_history_until_a_live_route_is_found(monkeypatch):
    s = many_offers(21, 11)
    s.demo = False
    now = datetime(2027, 1, 8, 17, tzinfo=CN)
    for item in [*s.transports, *s.stays]:
        item.quote.observed_at = now
        if hasattr(item, "mode"):
            item.mode = "flight"
    s.transports[20].depart_at += timedelta(hours=1)
    s.transports[20].arrive_at += timedelta(hours=2)
    calls = 0
    original = _Builder._combine

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(_Builder, "_combine", counted)
    report = build_report(s, now)
    assert calls <= len(report.combinations) + 2 * (42 + 11)
    assert report.recommended_ids
    assert all(key.startswith("out1.20|") for key in report.recommended_ids)


def coverage_offers(known=False, live=False):
    sample = many_offers(21, 2)
    sample.demo = not live
    sample.query.hard_budget = True
    sample.query.budget_fen = 352000
    out, back = sample.transports[:20], sample.transports[21:]
    sample.transports = out + back
    for transfer in sample.transfers:
        transfer.estimated = False
    start = sample.transfers.pop(2)
    for i, room in enumerate(sample.stays):
        room.quote.id = ("h00", "h10")[i]
        room.quote.amount_fen = 40000 - 1000 * i
        room.quote.observed_at = NOW
    for index, item in enumerate(sample.transports):
        i = index if item.direction == "out" else index - 20
        item.quote.id = f"{item.direction}{i:02}"
        item.quote.observed_at = NOW
        item.code = f"TC{100 + index}"
        item.mode, item.seat = "flight", "经济舱"
        item.arrive_at += timedelta(minutes=i)
        if item.direction == "out":
            item.quote.amount_fen = 65000 + 100 * i
            if not known and i < 19:
                item.quote.basis = "estimate"
        else:
            item.quote.amount_fen = 61000 if i == 20 else 60000 - 100 * i
            route = {"transport_id": item.quote.id, "stay_id": "h10" if i == 20 else "h00"}
            sample.transfers.append(start.model_copy(update=route))
    return sample


def assert_return_coverage(report, known=False):
    eligible = [c for c in report.combinations if c.group in ("complete", "estimated")]
    assert {c.out_id for c in eligible} == {f"out{i:02}" for i in range(20)}
    assert {c.stay_id for c in eligible} == {"h00", "h10"}
    assert len({c.back_id for c in report.combinations}) == 20
    cheapest = min(eligible, key=lambda c: c.total_fen)
    assert (cheapest.id, cheapest.total_fen) == ("out00|back19|h00|", 348200)
    if known:
        assert report.recommended_ids == [cheapest.id]
    else:
        (verified,) = [c for c in eligible if c.group == "complete"]
        assert report.recommended_ids == ["out19|back19|h00|"]
        assert report.selected_id == verified.id
        assert (verified.total_fen, verified.balance_fen) == (352000, 0)


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("live", [False, True])
def test_return_coverage_is_independent_of_both_directions(known, live):
    sample = coverage_offers(known, live)
    out, back = sample.transports[:20], sample.transports[20:]
    signatures = set()
    for departures in (out, out[::-1]):
        for returns in (back, back[::-1], back[7:] + back[:7]):
            sample.transports = departures + returns
            report = build_report(sample, NOW)
            assert_return_coverage(report, known)
            signatures.add(tuple(c.id for c in report.combinations))
    assert len(signatures) == 1


def test_return_coverage_reference_and_redundant_partners():
    sample = coverage_offers()
    out, back = sample.transports[:20], sample.transports[20:]
    transfers = sample.transfers

    def without(removed):
        sample.transports = out + [b for b in back if b not in removed]
        keys = {b.quote.id for b in removed}
        sample.transfers = [t for t in transfers if t.transport_id not in keys]
        return build_report(sample, NOW)

    full = without(back[-1:]).combinations + without(back[:-1]).combinations
    assert len({c.id for c in full}) == len(full) == 840
    groups = ("complete", "estimated", "pending", "excluded")
    assert [sum(c.group == g for c in full) for g in groups] == [1, 210, 419, 210]
    for unused in back[:19]:
        assert_return_coverage(without([unused]))


@pytest.mark.parametrize("shareable", [True, False])
def test_return_coverage_across_stays_and_grades(shareable):
    sample = coverage_offers(known=True)
    hotel = datetime(2027, 1, 9, 20, tzinfo=CN)
    for room in sample.stays:
        room.hold_until = hotel + timedelta(hours=1)
    for i, item in enumerate(sample.transports[:20]):
        item.arrive_at = hotel - timedelta(minutes=i + sample.query.flight_exit_min + 40)
    for i, transfer in enumerate(sample.transfers[3:-1]):
        start = hotel + timedelta(minutes=1 - i)
        before = sample.transports[20 + i].depart_at - start
        transfer.minutes = int(before.total_seconds() // 60) - sample.query.flight_buffer_min
    if not shareable:
        sample.stays[1].quote.basis = "estimate"
    for _ in range(2):
        report = build_report(sample, NOW)
        verified = {c.id for c in report.combinations if c.group == "complete"}
        first = "out00|back20|h10|" if shareable else "out00|back00|h00|"
        assert verified == {first} | {f"out{i:02}|back{i:02}|h00|" for i in range(1, 20)}
        assert any("缺少同等级对端" in issue for issue in report.issues) == (not shareable)
        sample.stays.reverse()


def station_offers(count=21, live=False, status="current"):
    sample = many_offers(21, 2)
    sample.demo = not live
    sample.query.hard_budget = True
    sample.query.budget_fen = 390000
    same, other = sample.transports[31], sample.transports[21]
    sample.transports = sample.transports[:count] + [same, other]
    for index, item in enumerate(sample.transports):
        item.mode, item.seat = "flight", "经济舱"
        item.code = f"TC{100 + index}"
        item.quote.observed_at = NOW
    for room in sample.stays:
        room.quote.observed_at = NOW
    for transfer in sample.transfers:
        transfer.estimated = False
    sample.transports[10].depart_at += timedelta(minutes=30)
    other.destination = "上海浦东"
    end, home = sample.transfers[1], sample.transfers[3]
    end.amount_fen = 20000
    access = end.model_copy(update={"transport_id": "out1.10", "amount_fen": 3000})
    ride = home.model_copy(update={"transport_id": same.quote.id, "amount_fen": 30000})
    unknown = ride.model_copy(update={"stay_id": "stay1.0", "minutes": None})
    sample.transfers.extend([access, ride, unknown])
    if status == "expired":
        same.quote.expires_at = NOW
    elif status == "sold":
        same.quote.available = 0
    elif status == "lower":
        same.quote.basis = "estimate"
    elif status == "leads":
        sample.query.budget_fen = 240000
        ride.amount_fen = unknown.amount_fen = 140000
        for item in sample.transports[:-1]:
            item.quote.basis = "lead"
    return sample


@pytest.mark.parametrize("count", [20, 21])
@pytest.mark.parametrize("live", [False, True])
def test_station_evidence_across_rooms(count, live):
    sample = station_offers(count, live)
    signatures = set()
    for _ in range(2):
        report = build_report(sample, NOW)
        verified = [c for c in report.combinations if c.group == "complete"]
        (same,) = [c for c in verified if c.back_id == "back1.10"]
        assert same.id == "out1.10|back1.10|stay1.1|"
        assert (same.total_fen, same.balance_fen) == (383200, 6800)
        cheapest = min(verified, key=lambda c: c.total_fen)
        assert (cheapest.id, cheapest.total_fen) == ("out1.10|back1.0|stay1.0|", 354000)
        assert min(c.out_minutes + c.back_minutes for c in verified) == 760
        assert cheapest.id in report.recommended_ids and same.id in report.recommended_ids
        signatures.add(tuple(c.id for c in report.combinations))
        sample.stays.reverse()
    assert len(signatures) == 1


@pytest.mark.parametrize("status", ["expired", "sold", "lower", "leads"])
def test_station_evidence_respects_current_grade(status):
    sample = station_offers(live=True, status=status)
    for _ in range(2):
        report = build_report(sample, NOW)
        same = [c for c in report.combinations if c.back_id == "back1.10"]
        if status == "leads":
            assert not report.recommended_ids
            assert any(c.out_id == "out1.10" and c.group == "pending" for c in same)
        else:
            assert report.recommended_ids
            assert all(c.id not in report.recommended_ids for c in same)
            assert all(c.out_id != "out1.10" for c in report.combinations)
        sample.stays.reverse()


def test_live_trials_create_routes_only_for_examined_pairs():
    sample = many_offers(60, 60)
    sample.demo = False
    for item in [*sample.transports, *sample.stays]:
        item.quote.observed_at = NOW
        if hasattr(item, "mode"):
            item.mode = "flight"
    builder = _Builder(sample, NOW)
    results = builder.generate()
    assert len(results) == 4000
    assert all(not c.excluded and c.expires_at > NOW for c in results)
    assert len(builder.routes) <= 600


def test_reserve_ranking_4000_and_nearest_without_breaking_hard_constraints():
    from trip_copilot.engine.ranking import budget_picks

    sample = many_offers(22, 12)
    sample.transfers.clear()
    sample.query.budget_fen = 100
    for item in (*sample.transports, *sample.stays):
        item.quote.basis, item.quote.available, item.quote.tax_included = "lead", None, None
    sample.transports[0].quote.available = 0
    report = build_report(sample, NOW)
    assert len(report.combinations) == 4000
    comparable = [c for c in report.combinations if c.budget.main_fen]
    assert len(comparable) == 4000
    assert not report.recommended_ids
    assert report.budget_recommended_ids == [report.selected_id]
    choice = next(c for c in comparable if c.id == report.selected_id)
    assert choice.budget.main_fen == min(c.budget.main_fen for c in comparable)
    assert choice.out_id != sample.transports[0].quote.id
    assert not budget_picks(comparable, 0.5, None, verified_only=True)
    assert all(c.total_fen is None and c.budget.transport_minutes > 0 for c in comparable)
    low = budget_picks(comparable, 0.5, 100, low=True)
    assert len(low) == 1
    assert next(c.budget.low_fen for c in comparable if c.id == low[0]) == min(
        c.budget.low_fen for c in comparable
    )


@pytest.mark.parametrize(
    "out,masked,limit,strict",
    [
        ("out19", False, 150000, False),
        ("out00", False, 150000, False),
        ("out19", True, 150000, False),
        ("out19", False, 100000, False),
        ("out19", False, 150000, True),
    ],
)
def test_phase_a_review_cap(out, masked, limit, strict):
    sample = many_offers()
    sample.query.budget_fen = limit
    sample.query.bags_kg = [0, 0]
    if strict:
        for transfer in sample.transfers:
            transfer.estimated = False
    else:
        sample.transfers.clear()
    for i, item in enumerate(sample.transports):
        item.mode = "flight"
        item.quote.id = f"{item.direction}{i % 20:02}"
        if masked and item.direction == "out":
            item.quote.amount_fen, item.quote.raw_price = None, "4xx"
        if not strict:
            item.quote.basis, item.quote.available = "lead", None
    for i, room in enumerate(sample.stays):
        room.quote.id = f"h{i:02}"
    before = build_report(sample, NOW)
    assert len(before.combinations) == 4000
    quote = sample.stays[0].quote.model_copy(
        update=dict(id="pkg", basis="lead", amount_fen=122000 if strict else 110000, unit="group")
    )
    sample.bundles = [
        Bundle(quote=quote, out_id=out, back_id="back19", stay_id="h09", stay_confirmed=True)
    ]
    report = build_report(sample, NOW)
    packages = [c for c in report.combinations if c.bundle_id]
    print(
        "capacity",
        out,
        masked,
        limit,
        strict,
        report.selected_id,
        [(c.id, c.budget.main_fen) for c in packages],
        report.recommended_ids,
    )
    assert len(report.combinations) == 4000 and any("4001" in issue for issue in report.issues)
    assert report.recommended_ids == before.recommended_ids
    assert [c.id for c in packages] == [f"{out}|back19|h09|pkg"]
    assert packages[0].budget.main_fen == 134000
    assert report.selected_id == packages[0].id
    assert report.budget_recommended_ids == [report.selected_id]
    if masked:
        assert sum(c.budget.main_fen is not None for c in report.combinations) == 1
    sample.transports.reverse()
    sample.stays.reverse()
    reversed_report = build_report(sample, NOW)
    assert [c.id for c in reversed_report.combinations] == [c.id for c in report.combinations]
    assert reversed_report.recommended_ids == report.recommended_ids


def test_phase_a_review_low_winner():
    from trip_copilot.engine.ranking import budget_picks

    sample = many_offers()
    sample.query.bags_kg = [0, 0]
    sample.query.budget_fen = 145000
    for t in sample.transports:
        t.mode = "flight"
    for t in sample.transfers:
        t.estimated = False
    for name, price, tax in [("main", 130000, True), ("low", 110000, None)]:
        quote = sample.stays[-1].quote.model_copy(
            update=dict(id=name, basis="lead", amount_fen=price, tax_included=tax, unit="group")
        )
        sample.bundles.append(
            Bundle(
                quote=quote,
                out_id=sample.transports[19].quote.id,
                back_id=sample.transports[-1].quote.id,
                stay_id=sample.stays[-1].quote.id,
                stay_confirmed=True,
            )
        )
    report = build_report(sample, NOW)
    picks = budget_picks(report.combinations, 0.5, 125000, low=True)
    print("two winners", report.selected_id, picks, report.recommended_ids)
    assert len(report.combinations) == 4000 and report.recommended_ids
    assert report.selected_id.endswith("|main") and picks[0].endswith("|low")


def _score_interval(rows):
    """Independent reference using only integer prices, travel minutes and stable IDs."""
    low, high = min(x[1] for x in rows), max(x[1] for x in rows)
    fast, slow = min(x[2] for x in rows), max(x[2] for x in rows)

    def key(row):
        cid, price, duration = row
        score = 0.75 * (price - low) / (high - low or 1) + 0.25 * (duration - fast) / (
            slow - fast or 1
        )
        return round(score, 12), price, duration, cid

    best = min(rows, key=key)
    cheap = min(rows, key=lambda x: (x[1], x[2], x[0]))
    quick = min(rows, key=lambda x: (x[2], x[1], x[0]))
    return (low, high, fast, slow), list(dict.fromkeys([best[0], cheap[0], quick[0]]))


@pytest.mark.parametrize("reverse", [False, True])
def test_final_review_before_cap(reverse):
    from trip_copilot.engine.ranking import budget_picks

    s = many_offers()
    s.query.time_weight = 0.25
    s.query.budget_fen = 1000000
    s.query.bags_kg = [0, 0]
    s.transfers.clear()
    outbound = [(20000, 190), (47000, 120), (85000, 100)] + [(90000, 188)] * 17
    for i, t in enumerate(s.transports):
        price, minutes = outbound[i] if i < 20 else (20000, 170)
        t.mode = "flight"
        t.quote.id = f"{t.direction}{i % 20:02}"
        t.quote.basis, t.quote.amount_fen = "lead", price
        t.arrive_at = t.depart_at + timedelta(minutes=minutes)
    for i, h in enumerate(s.stays):
        h.quote.id, h.quote.amount_fen = f"h{i:02}", 20000
    s.bundles = [
        Bundle(
            quote=s.stays[-1].quote.model_copy(
                update=dict(id="package", basis="lead", unit="group", amount_fen=900000)
            ),
            out_id="out19",
            back_id="back19",
            stay_id="h09",
            stay_confirmed=True,
            includes_transfers=["out_start", "out_end", "back_start", "back_end"],
        )
    ]
    # Pre-cap oracle is the full Cartesian product and package. No builder or
    # production ranker is used to compute the expected interval or IDs.
    before = [
        (f"out{i:02}|back{j:02}|h{k:02}|", 2 * price + 2 * 20000 + 2 * 20000 + 24000, minutes + 170)
        for i, (price, minutes) in enumerate(outbound)
        for j in range(20)
        for k in range(10)
    ]
    before.append(("out19|back19|h09|package", 900000, 358))
    interval, leaders = _score_interval(before)
    assert len(before) == 4001 and interval == (144000, 900000, 270, 360)
    assert leaders == [f"out{i:02}|back00|h00|" for i in (1, 0, 2)]
    if reverse:
        s.transports.reverse()
        s.stays.reverse()
    report = build_report(s, NOW)
    assert len(report.combinations) == 4000
    expected = {cid: (price, duration) for cid, price, duration in before}
    results = []
    for low in (False, True):
        after = [
            (c.id, c.budget.low_fen if low else c.budget.main_fen, c.budget.transport_minutes)
            for c in report.combinations
        ]
        assert all(expected[cid] == (price, duration) for cid, price, duration in after)
        actual, reference = _score_interval(after)
        picks = budget_picks(report.combinations, 0.25, s.query.budget_fen, low=low)
        print(
            "cap",
            reverse,
            "low" if low else "main",
            "before",
            interval,
            leaders,
            "after",
            actual,
            picks,
        )
        results.append((actual, reference, picks))
    assert results == [(interval, leaders, leaders)] * 2
    assert report.budget_recommended_ids == leaders


@pytest.mark.parametrize("group", ["pending", "complete", "estimated"])
def test_final_review_scoped_ranges(group):
    from trip_copilot.engine.ranking import budget_picks, protected_choices

    sample = many_offers(1, 1)
    original = build_report(sample, NOW).combinations[0]
    rows = []
    # name, main, low, transport minutes, door-to-door minutes
    for name, main, low, transport, door in [
        ("cheap", 100, 100, 230, 400),
        ("fast", 350, 300, 100, 350),
        ("high", 490, 420, 220, 380),
        ("slow", 320, 300, 260, 410),
        ("doorQuick", 340, 300, 200, 310),
        ("doorSlow", 330, 300, 205, 440),
        ("highLow", 650, 495, 210, 400),
        ("slowLow", 630, 400, 280, 415),
        ("outside", 800, 700, 400, 600),
        ("highTie", 490, 420, 220, 380),
    ]:
        b = original.budget.model_copy(
            update=dict(main_fen=main, low_fen=low, transport_minutes=transport)
        )
        rows.append(
            original.model_copy(
                update=dict(
                    id=name,
                    group=group,
                    budget=b,
                    total_fen=None if group == "pending" else main,
                    out_minutes=door - 100,
                    back_minutes=100,
                )
            )
        )
    for order in (rows, list(reversed(rows))):
        keep = protected_choices(order, 0.25, 500)
        print("filtered ranges", group, sorted(keep))
        assert {"cheap", "fast", "high", "slow", "doorQuick", "doorSlow"} <= keep
        if group == "pending":
            assert {"highLow", "slowLow"} <= keep
        remaining = [c for c in order if c.id in keep]
        for low in (False, True):

            def interval(items):
                points = [
                    (
                        c.total_fen
                        if c.total_fen is not None
                        else (c.budget.low_fen if low else c.budget.main_fen),
                        c.budget.transport_minutes,
                        c.out_minutes + c.back_minutes,
                    )
                    for c in items
                ]
                return [
                    (min(col), max(col))
                    for col in zip(*(p for p in points if p[0] <= 500), strict=True)
                ]

            assert interval(remaining) == interval(rows)
            assert budget_picks(remaining, 0.25, 500, low=low) == budget_picks(
                rows, 0.25, 500, low=low
            )
            assert budget_picks(remaining, 0.25, 50, low=low) == ["cheap"]
    assert protected_choices(rows, 0.25, 500) == protected_choices(rows[::-1], 0.25, 500)


def test_final_review_missing_duration():
    from trip_copilot.engine.ranking import budget_picks, protected_choices

    original = build_report(many_offers(1, 1), NOW).combinations[0]
    choices = []
    for key, price, minutes in [
        ("cheap", 100, 300),
        ("unknown", 150, None),
        ("quick", 200, 90),
        ("costly", 500, 200),
    ]:
        b = original.budget.model_copy(
            update=dict(main_fen=price, low_fen=price, transport_minutes=minutes)
        )
        choices.append(
            original.model_copy(
                update=dict(
                    id=key,
                    budget=b,
                    group="pending",
                    total_fen=None,
                    out_minutes=None,
                    back_minutes=None,
                )
            )
        )
    # Like the page, use price alone if not all times are known. A missing
    # duration must survive truncation and must never count as a zero-minute trip.
    assert budget_picks(choices, 0.95, 500) == ["cheap", "quick"]
    assert "unknown" in protected_choices(choices, 0.95, 500)
    assert budget_picks([choices[1]], 0.95, 500) == ["unknown"]
