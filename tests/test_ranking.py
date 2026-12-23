from datetime import datetime, timedelta
from pathlib import Path

from trip_copilot.engine.combine import build_report
from trip_copilot.engine.ranking import rank_combinations, recommend
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import CN, Combination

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
