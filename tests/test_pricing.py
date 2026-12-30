from datetime import datetime, timedelta
from pathlib import Path

import pytest

from trip_copilot.engine.combine import build_report
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import CN, MAX_FEN, Bundle, Snapshot, Transfer, TripReportPayload

NOW = datetime(2026, 12, 23, 10, tzinfo=CN)


@pytest.fixture
def sample():
    return read_snapshot(Path("tests/fixtures/sha-ctu-weekend.json"), {})


def one(sample):
    report = build_report(sample, NOW)
    (choice,) = report.combinations
    return choice


def test_reference_roundtrip(sample):
    original = sample.model_dump_json()
    report = build_report(sample, NOW)
    (c,) = report.combinations
    assert (c.known_fen, c.estimated_fen, c.total_fen, c.balance_fen) == (
        340000,
        12000,
        352000,
        48000,
    )
    assert c.group == "estimated"
    assert c.price_display_state == "estimated" and c.reference_subtotal_fen is None
    assert len(c.charges) == 8
    assert all(x.source and x.detail for x in c.charges)
    assert "2026-12-21" in c.charges[0].detail
    assert not c.missing
    assert report.recommended_ids == [c.id] and c.id == report.selected_id
    assert TripReportPayload.model_validate_json(report.model_dump_json()) == report
    assert sample.model_dump_json() == original
    for transfer in sample.transfers:
        transfer.estimated = False
    known = one(sample)
    assert (known.group, known.total_fen, known.known_fen) == ("complete", 352000, 352000)
    assert known.id == c.id
    assert known.price_display_state == "verified"


def test_reference_fares_are_not_strict_charges(sample):
    for product in [*sample.transports, *sample.stays]:
        product.quote.basis = "lead"
        product.quote.available = None
        product.quote.tax_included = None
    sample.transfers.clear()
    sample.transports[0].quote.amount_fen = 75000
    sample.transports[1].quote.amount_fen = 54500
    c = one(sample)
    assert c.price_display_state == "reference_only"
    assert (c.known_fen, c.estimated_fen, c.total_fen, c.balance_fen) == (0, 0, None, None)
    assert c.reference_subtotal_fen == 259000
    assert len(c.reference_covered_items) == 2
    assert "750.00" in c.reference_covered_items[0]
    assert "2 人" in c.reference_covered_items[1]
    gaps = " ".join(c.reference_missing_items)
    assert all(x in gaps for x in ("税费", "行李", "接驳", "2 晚", "同价"))
    assert c.reference_assumptions
    sample.transports[0].quote.currency = "USD"
    assert one(sample).reference_subtotal_fen == 109000
    sample.transports[1].quote.basis = "known"
    c = one(sample)
    assert c.known_fen == 109000 and c.reference_subtotal_fen is None
    sample.transports[1].quote.amount_fen = None
    assert one(sample).price_display_state == "unpriced"


def test_only_documented_free_charges_allow_zero_total(sample):
    for item in [*sample.transports, *sample.stays]:
        item.quote.amount_fen = 0
        item.quote.baggage_fen = 0
    for item in sample.transfers:
        item.amount_fen = 0
        item.estimated = False
    c = one(sample)
    assert (c.price_display_state, c.total_fen) == ("verified", 0)
    sample.transfers[0].estimated = True
    assert one(sample).total_fen is None
    sample.transports[0].quote.basis = "lead"
    c = one(sample)
    assert c.price_display_state == "unpriced" and c.reference_subtotal_fen is None
    assert c.total_fen is c.balance_fen is None


def test_missing_fare_preserves_other_costs(sample):
    sample.transports[1].quote.amount_fen = None
    c = one(sample)
    assert (c.known_fen, c.estimated_fen) == (220000, 12000)
    assert c.group == "pending" and "返程" in " ".join(c.missing)
    assert c.total_fen is c.balance_fen is None
    assert not c.frontier and not build_report(sample, NOW).recommended_ids
    sample.transports[0].quote.amount_fen = None
    assert one(sample).known_fen == 90000


@pytest.mark.parametrize("condition", ["first_night", "unknown", "lead", "USD", None])
def test_no_starting_price_or_unknown_currency(sample, condition):
    q = sample.stays[0].quote
    if condition in ("first_night", "unknown"):
        q.unit = condition
    elif condition == "lead":
        q.basis = condition
    else:
        q.currency = condition
    c = one(sample)
    assert c.known_fen == 260000 and c.missing and c.total_fen is None


def test_group_order_and_per_person_tax(sample):
    q = sample.transports[0].quote
    q.amount_fen, q.tax_fen, q.tax_included = 68000, 5000, False
    assert one(sample).known_fen == 146000 + 10000 + 120000 + 80000
    q.tax_included = True
    assert one(sample).known_fen == 346000
    q.unit, q.amount_fen, q.tax_included = "group", 136000, False
    assert one(sample).known_fen == 351000
    q.tax_included = None
    c = one(sample)
    assert c.total_fen is None and "税" in " ".join(c.missing)
    assert c.known_fen == 346000


def test_party_luggage_fee_once_and_only_if_needed(sample):
    t = sample.transports[0]
    t.quote.baggage_fen = None
    c = one(sample)
    assert "行李" in " ".join(c.missing) and c.total_fen is None
    t.included_kg = 20
    assert one(sample).total_fen == 342000
    t.included_kg = 5
    t.quote.baggage_fen = 0
    assert one(sample).total_fen == 342000
    t.quote.baggage_fen = 10000
    sample.query.bags_kg = [0, 0]
    assert one(sample).total_fen == 342000


def test_room_night_totals_averages_and_itemized_tax(sample):
    sample.query.rooms, sample.query.occupancy = 2, [1, 1]
    s = sample.stays[0]
    q = s.quote
    q.rooms = 2
    assert one(sample).known_fen == 420000
    q.unit = "nightly_average"
    c = one(sample)
    assert (c.known_fen, c.estimated_fen) == (260000, 172000)
    q.tax_included = None
    assert one(sample).total_fen is None
    q.unit, q.tax_included, q.tax_fen = "room_night", False, 500
    s.nightly_fen = [39001, 40100]
    assert one(sample).known_fen == 260000 + 79101 * 2 + 500 * 4
    s.nightly_fen.pop()
    assert one(sample).total_fen is None
    q.unit, q.amount_fen, q.tax_included = "group", 100000, True
    assert one(sample).known_fen == 360000


def test_transfer_specificity_cars_people_and_missing_amount(sample):
    sample.transfers.extend(
        [
            Transfer(slot="out_start", transport_id="out1", minutes=10, amount_fen=50),
            Transfer(slot="out_start", stay_id="stay1", minutes=20, amount_fen=100),
            Transfer(
                slot="out_start",
                transport_id="out1",
                stay_id="stay1",
                minutes=30,
                amount_fen=200,
                unit="person",
            ),
        ]
    )
    sample.transfers[1].cars = 3
    c = one(sample)
    assert c.out_minutes == 410
    assert c.estimated_fen == 400 + 9000 + 6000
    sample.transfers[-1].amount_fen = None
    c = one(sample)
    assert c.total_fen is None and c.out_minutes == 410 and c.estimated_fen == 15000
    assert "去程到站" in " ".join(c.missing)


def add_bundle(sample, *, package=True):
    quote = sample.transports[0].quote.model_copy(
        update={
            "id": "bundle",
            "source": "整包",
            "unit": "group",
            "amount_fen": 310000 if package else 250000,
            "rooms": 1 if package else None,
            "nights": 2 if package else None,
            "baggage_included": package,
            "baggage_fen": None if package else 10000,
        }
    )
    bundle = Bundle(
        quote=quote,
        out_id="out1",
        back_id="back1",
        stay_id="stay1" if package else None,
        stay_confirmed=True if package else None,
    )
    sample.bundles.append(bundle)
    return bundle


def test_round_trip_ticket_never_split_or_scaled(sample):
    add_bundle(sample, package=False)
    for t in sample.transports:
        t.separate = False
    c = one(sample)
    assert c.bundle_id == "bundle" and c.total_fen == 352000
    assert len([x for x in c.charges if x.source == "整包"]) == 2
    assert not any(x.source == "演示票务" for x in c.charges)
    assert c.stay_id == "stay1"


def test_package_savings_only_when_identical(sample):
    for item in sample.transports + sample.stays:
        item.quote.terms = "相同退改与行李条件，含双早"
    b = add_bundle(sample)
    pkg, independent = build_report(sample, NOW).combinations
    assert independent.total_fen == 352000
    assert pkg.total_fen == 322000 and pkg.bundle_id == "bundle"
    assert len(pkg.charges) == 5
    assert "预计节省 300.00 元" in " ".join(pkg.reasons)
    b.differences = ["无早餐", "不可退"]
    pkg = next(c for c in build_report(sample, NOW).combinations if c.bundle_id)
    assert "无早餐" in " ".join(pkg.warnings) and "不可退" in " ".join(pkg.reasons)
    assert "节省" not in " ".join(pkg.reasons)
    b.differences.clear()
    b.includes_transfers = ["out_start", "back_end"]
    pkg = next(c for c in build_report(sample, NOW).combinations if c.bundle_id)
    assert pkg.total_fen == 316000 and len(pkg.charges) == 3


@pytest.mark.parametrize(
    "terms", [None, "", "出发前可退改，需核对费用", "前一天 18:00 前可免费取消"]
)
def test_missing_or_partially_matching_terms_cannot_prove_savings(sample, terms):
    b = add_bundle(sample)
    b.quote.terms = terms
    pkg = next(c for c in build_report(sample, NOW).combinations if c.bundle_id)
    assert "条款" in " ".join(pkg.reasons) and "节省" not in " ".join(pkg.reasons)


def test_package_room_changes_have_specific_reasons(sample):
    b = add_bundle(sample)
    room = sample.stays[0].model_copy(deep=True)
    room.quote.id, room.breakfasts, room.refundable = "package-room", 0, False
    room.separate = False
    sample.stays.append(room)
    b.stay_id = room.quote.id
    pkg = next(c for c in build_report(sample, NOW).combinations if c.bundle_id)
    explanation = " ".join(pkg.reasons)
    assert "早餐" in explanation and "退改" in explanation and "节省" not in explanation


def test_duplicate_package_coverage_is_not_recommended(sample):
    b = add_bundle(sample)
    b.includes_transfers = ["out_start", "out_start"]
    report = build_report(sample, NOW)
    pkg = next(c for c in report.combinations if c.bundle_id)
    assert pkg.group == "excluded" and "重复" in " ".join(pkg.excluded)
    assert pkg.id not in report.recommended_ids


def test_bundle_never_uses_reference_stock_expiry_or_fees(sample):
    b = add_bundle(sample)
    for ref in sample.transports + sample.stays:
        ref.separate = False
        ref.quote.available = 0
        ref.quote.expires_at = NOW - timedelta(hours=1)
        ref.quote.amount_fen = None
    sample.stays[0].confirmed = False
    c = one(sample)
    assert c.group == "estimated" and c.expires_at is None and c.total_fen == 322000
    b.quote.available = None
    assert one(sample).group == "pending"
    b.quote.available = 1
    assert one(sample).group == "excluded"


def test_do_not_fill_missing_fare_from_another_seller(sample):
    cheap = sample.transports[0]
    other = cheap.model_copy(deep=True)
    other.quote.id, other.quote.source, other.quote.amount_fen = "other", "乙", None
    cheap.quote.available = None
    sample.transports.append(other)
    report = build_report(sample, NOW)
    assert not report.recommended_ids
    assert {c.group for c in report.combinations} == {"pending"}
    assert {c.total_fen for c in report.combinations} == {None, 352000}


@pytest.mark.parametrize(
    ("missing", "subtotal"), [("out", 200000), ("back", 220000), ("stay", 260000)]
)
def test_partial_choices_without_fabricated_offers(sample, missing, subtotal):
    if missing == "stay":
        sample.stays.clear()
    else:
        sample.transports = [t for t in sample.transports if t.direction != missing]
    c = one(sample)
    assert c.group == "pending" and c.known_fen == subtotal and c.total_fen is None
    assert getattr(c, missing + "_id") is None


def test_no_offer_and_legacy_regression(sample):
    empty = build_report(Snapshot(query=sample.query), NOW)
    assert not empty.combinations and not empty.recommended_ids and empty.issues
    legacy = read_snapshot(Path("docs/demo/workbench-preview.html"), {})
    report = build_report(legacy, NOW)
    assert len(report.combinations) == 20 and not report.recommended_ids
    subtotals = [c.known_fen for c in report.combinations]
    assert min(subtotals) == 166400 and max(subtotals) == 234000
    assert all(c.total_fen is None and c.back_id is None for c in report.combinations)


@pytest.mark.parametrize(
    "adults,outbound,inbound,expected",
    [
        (2, 500_000_000_000, None, 10**12),
        (2, 500_000_000_001, None, None),
        (2, 499_999_999_999, 1, 10**12),
        (1, 10**12, 1, None),
    ],
)
def test_reference_limit_is_local_to_combination(sample, adults, outbound, inbound, expected):
    sample.query.adults = adults
    sample.query.occupancy = [adults]
    sample.query.bags_kg = [0] * adults
    out, back = sample.transports
    for t, amount in ((out, outbound), (back, inbound)):
        t.quote.adults = adults
        t.quote.basis = "lead"
        t.quote.amount_fen = amount
    normal = out.model_copy(deep=True)
    normal.quote.id = "normal"
    normal.quote.amount_fen = 75000
    sample.transports.append(normal)
    choices = {c.out_id: c for c in build_report(sample, NOW).combinations}
    c = choices[out.quote.id]
    assert c.reference_subtotal_fen == expected
    assert choices["normal"].reference_subtotal_fen == adults * (75000 + (inbound or 0))
    assert c.total_fen is None and c.balance_fen is None
    if expected is None:
        assert c.price_display_state == "unpriced"
        assert any("上限" in item for item in c.reference_missing_items)
        assert not c.reference_covered_items


@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("estimated", [False, True])
def test_strict_total_boundary(sample, estimated, extra):
    for transfer in sample.transfers:
        transfer.estimated = estimated
    sample.transfers[0].amount_fen = MAX_FEN - 349000 + extra
    c = one(sample)
    if not extra:
        assert c.total_fen == MAX_FEN
        assert c.known_fen + c.estimated_fen == MAX_FEN
        assert c.balance_fen == 400000 - MAX_FEN
        assert c.price_display_state == ("estimated" if estimated else "verified")
    else:
        assert c.known_fen is c.estimated_fen is c.total_fen is c.balance_fen is None
        assert c.price_display_state == "unpriced" and c.group == "pending"
        assert any("超过金额上限" in m for m in c.missing)


@pytest.mark.parametrize("part", ["price", "tax", "transfer", "estimated", "night"])
def test_strict_multiplication_overflow(sample, part):
    q = sample.transports[0].quote
    if part == "tax":
        q.tax_included, q.tax_fen = False, MAX_FEN
    elif part == "night":
        sample.stays[0].quote.amount_fen = MAX_FEN
    elif part == "transfer":
        sample.transfers[0].cars = 2
        sample.transfers[0].amount_fen = MAX_FEN
    else:
        q.amount_fen = MAX_FEN
        if part == "estimated":
            q.basis = "estimate"
    c = one(sample)
    assert c.known_fen is c.estimated_fen is c.total_fen is c.balance_fen is None
    assert c.price_display_state == "unpriced"
    assert any("超过金额上限" in m for m in c.missing)
    assert all(0 < charge.amount_fen < MAX_FEN for charge in c.charges)


@pytest.fixture
def reference_trip(sample):
    sample.query.bags_kg = [0, 0]
    sample.transfers.clear()
    for item in (*sample.transports, *sample.stays):
        q = item.quote
        q.basis, q.available, q.tax_included, q.tax_fen = "lead", None, None, None
        q.amount_fen = 40000
    room = sample.stays[0]
    room.quote.amount_fen, room.quote.unit = 29700, "unknown"
    room.room = room.plan = room.capacity = None
    return sample


def test_budget_is_separate_from_strict_evidence(reference_trip):
    c = one(reference_trip)
    assert c.total_fen is c.balance_fen is None and c.estimated_fen == 0
    assert c.price_display_state == "reference_only" and c.group == "pending"
    b = c.budget
    assert (b.main_fen, b.low_fen) == (323400, 213700)
    assert sum(x.main_fen for x in b.lines) == b.main_fen
    assert sum(x.low_fen for x in b.lines) == b.low_fen
    assert all(x.source and x.formula and x.unit for x in b.lines)
    assert b.transport_minutes > 0 and c.out_minutes is c.back_minutes is None
    assert "2026-12-05" in str(b.assumptions) and "按晚" in str(b.assumptions)
    assert not c.charges and not c.excluded


@pytest.mark.parametrize(
    "km,tax,fee,expected,low",
    [
        (800, None, None, 295400, 213700),
        (801, False, None, 323400, 293700),
        (900, True, 20000, 243400, 213700),
        (500, False, 9000, 279400, 249700),
        (500, None, 9000, 279400, 213700),
    ],
)
def test_budget_per_adult_and_leg(reference_trip, km, tax, fee, expected, low):
    reference_trip.query.flight_km = km
    for t in reference_trip.transports:
        t.quote.tax_included, t.quote.tax_fen = tax, fee
    b = one(reference_trip).budget
    assert (b.main_fen, b.low_fen) == (expected, low)


def test_budget_transfer_credit_and_train(reference_trip):
    s = reference_trip
    for t in s.transports:
        t.mode = "rail"
    s.query.transfer_reserve_fen = 24003
    s.transfers = [Transfer(slot="out_start", amount_fen=1200, unit="person")]
    b = one(s).budget
    assert b.main_fen == 160000 + 59400 + 2400 + 18002
    assert b.low_fen == 160000 + 29700 + 2400 + 18002
    assert not any("燃油" in x.formula for x in b.lines)
    s.stays[0].quote.unit = "room_night"
    assert one(s).budget.low_fen == b.main_fen


def test_budget_round_trip_bundle(reference_trip):
    s = reference_trip
    quote = s.transports[0].quote.model_copy(
        update={"id": "through", "unit": "group", "amount_fen": 150000}
    )
    s.bundles = [
        Bundle(
            quote=quote, out_id="out1", back_id="back1", includes_transfers=["out_start", "out_end"]
        )
    ]
    c = next(c for c in build_report(s, NOW).combinations if c.bundle_id)
    assert (c.budget.main_fen, c.budget.low_fen) == (301400, 191700)


@pytest.mark.parametrize(
    "fault",
    [
        "masked",
        "zero",
        "currency",
        "expired",
        "stock",
        "capacity",
        "hold",
        "window",
        "missing",
        "sold",
        "future",
    ],
)
def test_no_budget_for_incomplete_or_impossible_trip(reference_trip, fault):
    s = reference_trip
    q = s.transports[0].quote
    if fault == "masked":
        q.raw_price, q.amount_fen = "9xx", None
    elif fault == "zero":
        q.amount_fen = 0
    elif fault == "currency":
        q.currency = None
    elif fault == "expired":
        q.expires_at = NOW
    elif fault in ("stock", "sold"):
        q.available = int(fault == "stock")
    elif fault == "capacity":
        s.stays[0].capacity = 1
    elif fault == "hold":
        s.stays[0].hold_until = s.transports[0].arrive_at
    elif fault == "window":
        s.query.out_window = "19:00-21:00"
    elif fault == "future":
        q.observed_at = NOW + timedelta(minutes=1)
    else:
        s.transports.pop()
    report = build_report(s, NOW)
    b = report.combinations[0].budget
    assert b.main_fen is b.low_fen is None and b.subtotal_fen
    assert (b.missing or b.blocked) and not report.budget_recommended_ids


@pytest.mark.parametrize(
    "out_end,back_start,hour,minute,feasible",
    [
        (None, None, 2, 45, False),
        (None, None, 4, 54, False),
        (None, None, 4, 55, False),
        (None, None, 4, 56, True),
        (40, None, 5, 34, False),
        (None, 40, 5, 34, False),
        (40, None, 5, 35, False),
        (None, 40, 5, 35, False),
        (40, None, 5, 36, True),
        (None, 40, 5, 36, True),
        (0, 0, 4, 54, False),
        (0, 0, 4, 55, False),
        (0, 0, 4, 56, True),
        (40, 40, 6, 14, False),
        (40, 40, 6, 15, False),
        (40, 40, 6, 16, True),
    ],
)
def test_phase_a_review_connection(sample, out_end, back_start, hour, minute, feasible):
    sample.query.back_window = "00:00-23:59"
    sample.stays[0].hold_until = None
    sample.transports[0].arrive_at = datetime(2027, 1, 10, 2, 25, tzinfo=CN)
    sample.transports[1].depart_at = datetime(2027, 1, 10, hour, minute, tzinfo=CN)
    sample.transfers[1].minutes, sample.transfers[2].minutes = out_end, back_start
    report = build_report(sample, NOW)
    (c,) = report.combinations
    print(
        "connection",
        out_end,
        back_start,
        hour,
        minute,
        c.id,
        c.excluded,
        c.budget.main_fen,
        report.budget_recommended_ids,
    )
    assert (c.out_minutes is None) == (out_end is None)
    assert (c.back_minutes is None) == (back_start is None)
    assert (c.hotel_at is None) == (out_end is None)
    assert ("去程抵达与返程出发时间冲突" in c.excluded) is not feasible
    assert (c.budget.main_fen is not None) is feasible
    assert bool(report.budget_recommended_ids) is feasible
    if not feasible:
        assert c.group == "excluded" and not report.recommended_ids
        assert "去程抵达与返程出发时间冲突" in c.budget.blocked
        assert c.budget.low_fen is None


@pytest.mark.parametrize("case,total", [("hotel", 272000), ("free", 0), ("unknown", None)])
def test_phase_a_review_verified_zero(sample, case, total):
    from trip_copilot.engine.ranking import budget_picks

    sample.stays[0].quote.amount_fen = 0
    for transfer in sample.transfers:
        transfer.estimated = False
    if case != "hotel":
        for item in sample.transports:
            item.quote.amount_fen = item.quote.baggage_fen = 0
        for transfer in sample.transfers:
            transfer.amount_fen = 0
    if case == "unknown":
        sample.transports[0].quote.basis = "lead"
    report = build_report(sample, NOW)
    (c,) = report.combinations
    expected = [] if total is None else [c.id]
    print("zero", case, c.id, c.group, c.total_fen, report.budget_recommended_ids)
    assert c.total_fen == total and report.recommended_ids == expected
    assert report.budget_recommended_ids == expected
    for low in [False, True]:
        assert budget_picks([c], 0.5, 400000, verified_only=True, low=low) == expected
        assert budget_picks([c], 0.5, 400000, low=low) == expected


@pytest.mark.parametrize("case", ["conflict", "unknown", "package", "valid"])
def test_phase_a_review_refundable(sample, case):
    from trip_copilot.engine.ranking import budget_picks

    sample.query.refundable_only = True
    for t in sample.transfers:
        t.estimated = False
    room = sample.stays[0]
    room.cancellation_conflict = case == "conflict"
    if case == "unknown":
        room.refundable = None
    if case == "package":
        room.separate = False
        sample.bundles = [
            Bundle(
                quote=room.quote.model_copy(update=dict(id="p", unit="group")),
                out_id="out1",
                back_id="back1",
                stay_id="stay1",
                stay_confirmed=True,
            )
        ]
    report = build_report(sample, NOW)
    c = next(c for c in report.combinations if c.stay_id)
    print("refund", case, c.id, c.group, c.budget.main_fen, report.budget_recommended_ids)
    assert c.group == ("complete" if case == "valid" else "pending")
    assert (c.budget.main_fen is not None) == (case == "valid")
    for low in [True, False]:
        assert budget_picks(report.combinations, 0.5, 400000, low=low) == (
            [c.id] if case == "valid" else []
        )


@pytest.mark.parametrize(
    "included,main,low", [(False, 327400, 215700), (None, 327400, 213700), (True, 323400, 213700)]
)
def test_phase_a_review_unit_tax(reference_trip, included, main, low):
    reference_trip.query.budget_fen = 217000
    q = reference_trip.stays[0].quote
    q.tax_included, q.tax_fen = included, 2000
    bill = one(reference_trip).budget
    print(
        "unit_tax",
        included,
        bill.main_fen,
        bill.low_fen,
        [(x.label, x.main_fen, x.low_fen) for x in bill.lines],
    )
    assert (bill.main_fen, bill.low_fen) == (main, low)
    assert sum(x.main_fen for x in bill.lines) == main
    assert sum(x.low_fen for x in bill.lines) == low
    if included is False:
        tax = next(x for x in bill.lines if x.label == "住宿税费")
        assert (tax.main_fen, tax.low_fen) == (4000, 2000)
        assert low <= reference_trip.query.budget_fen < main


@pytest.mark.parametrize("missing", [None, "去程", "返程"])
def test_phase_a_review_baggage(sample, missing):
    sample.transfers.clear()
    if missing == "去程":
        sample.transports[0].quote.baggage_fen = None
    if missing == "返程":
        sample.transports[1].quote.baggage_included = False
    b = one(sample).budget
    warnings = [n for n in b.assumptions if "托运" in n and "未覆盖" in n]
    print("baggage", missing, warnings, b.main_fen)
    assert len(warnings) == int(bool(missing))
    assert not missing or missing in warnings[0]
    assert [x.main_fen for x in b.lines if "托运" in x.label] == (
        [] if missing == "去程" else [10000]
    )


@pytest.mark.parametrize("kind", ["rail", "earliest"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_final_review_stay_interval(sample, kind, delta):
    from trip_copilot.engine.combine import _Builder

    sample.query.rail_buffer_min = 0
    sample.query.back_window = "00:00-23:59"
    out, back = sample.transports
    out.mode = back.mode = "rail"
    out.seat = back.seat = "二等座"
    back.depart_at = datetime(2027, 1, 10, 8, tzinfo=CN)
    room = sample.stays[0]
    room.hold_until = None
    sample.transfers[1].minutes = 20
    sample.transfers[2].minutes = None
    boundary = back.depart_at + timedelta(minutes=delta)
    out.arrive_at = boundary - timedelta(minutes=30)
    if kind == "earliest":
        out.arrive_at -= timedelta(minutes=60)
        room.earliest = boundary
    reason = (
        "最早入住时间不早于返程动身时间" if kind == "earliest" else "去程抵达与返程出发时间冲突"
    )
    builder = _Builder(sample, NOW)
    probe = builder._trial(builder._sale(out), builder._sale(back), builder._sale(room), None)
    report = build_report(sample, NOW)
    (c,) = report.combinations
    print(
        kind, boundary, c.id, c.excluded, c.group, c.budget.main_fen, report.budget_recommended_ids
    )
    assert c.hotel_at == out.arrive_at + timedelta(minutes=30)
    assert c.back_minutes is None and builder._route("back1", "stay1", ()).journey.start_at is None
    assert not report.recommended_ids
    if delta < 0:
        assert isinstance(probe, type(c)) and not c.excluded
        assert c.budget.main_fen is not None and report.budget_recommended_ids == [c.id]
    else:
        assert probe == reason and reason in c.excluded and reason in c.budget.blocked
        assert c.group == "excluded" and c.budget.main_fen is c.budget.low_fen is None
        assert not report.budget_recommended_ids


@pytest.mark.parametrize("case", ["estimated", "complete", "unknown", "expired", "refund"])
def test_final_review_original_bill(sample, case):
    from trip_copilot.engine.ranking import budget_picks

    room = sample.stays[0]
    room.quote.amount_fen = 0
    for i, transfer in enumerate(sample.transfers):
        transfer.estimated = i == 0 and case != "complete"
    if case == "unknown":
        room.quote.basis = "lead"
    if case == "expired":
        room.quote.expires_at = NOW
    if case == "refund":
        sample.query.refundable_only = True
        room.refundable = None
    report = build_report(sample, NOW)
    (c,) = report.combinations
    expected = [c.id] if case in ("estimated", "complete") else []
    print(
        "free stay",
        case,
        c.id,
        c.group,
        c.price_display_state,
        c.total_fen,
        c.estimated_fen,
        c.budget.main_fen,
        report.recommended_ids,
        report.budget_recommended_ids,
    )
    assert c.budget.main_fen is None
    if case == "unknown":
        assert c.total_fen is None
    else:
        assert c.total_fen == sum(ch.amount_fen for ch in c.charges) == 272000
        assert c.estimated_fen == (0 if case == "complete" else 3000)
    if expected:
        assert c.group == case and report.selected_id == c.id
        assert c.price_display_state == ("estimated" if case == "estimated" else "verified")
    assert report.recommended_ids == expected
    assert report.budget_recommended_ids == expected
    for low in (False, True):
        assert budget_picks([c], 0.25, 400000, low=low) == expected
        assert budget_picks([c], 0.25, 400000, low=low, verified_only=True) == (
            expected if case == "complete" else []
        )
