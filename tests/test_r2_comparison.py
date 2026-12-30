"""Independent observations, dated risk and public verification entries."""

import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from trip_copilot.engine.combine import build_report
from trip_copilot.engine.comparison import compare_cross_platform
from trip_copilot.models import CN, Bundle, Snapshot
from trip_copilot.report import _safe_link, render

NOW = datetime(2026, 12, 23, 10, tzinfo=CN)
HOTEL = "https://rollinggo.cn/pages/hotel/detail/index?hotelId=123"


def matched():
    s = Snapshot.model_validate_json(
        (Path(__file__).parent / "fixtures/sha-ctu-weekend.json").read_bytes()
    )
    out = s.transports[0]
    out.quote.source = "tuniu"
    out.included_kg = 20
    out.quote.baggage_fen = None
    out.quote.baggage_included = True
    out.quote.terms = "起飞前可退，手续费 10%"
    stay = s.stays[0]
    stay.quote.source = "rollinggo"
    stay.property_key = "registry-1"
    stay.quote.link = HOTEL
    for item, target, source, extra in [
        (out, s.transports, "渠道乙", 1000),
        (stay, s.stays, "tuniu", 2500),
    ]:
        other = item.model_copy(deep=True)
        other.quote.source = source
        other.quote.id += "-second"
        other.quote.amount_fen += extra
        other.quote.observed_at += timedelta(seconds=45)
        target.append(other)
    return s


def exported(s):
    html = render(build_report(s, NOW))
    data = json.loads(
        re.search(r'<script type="application/json" id="trip-data">(.*?)</script>', html, re.S)[1]
    )
    return html, data


def test_same_terms_offer_totals_and_provenance():
    s = matched()
    s.transports[-1].code = "tc 101"
    s.stays[-1].hotel = "春熙路·青禾旅店 "
    before = s.model_dump_json()
    html, data = exported(s)
    assert s.model_dump_json() == before
    assert [p["delta_fen"] for p in data["comparisons"]] == [2000, 5000]
    assert data["comparisons"][0]["left_fen"] == 130000
    assert data["comparisons"][1]["right_fen"] == 85000
    assert "registry-1" not in html and "09:00:45" in html


@pytest.mark.parametrize(
    "field,value",
    [
        ("bed", None),
        ("window", "无窗"),
        ("breakfasts", 0),
        ("refundable", False),
        ("capacity", 1),
        ("confirmed", False),
        ("property_key", "another"),
        ("property_key", None),
        ("checkin", None),
        ("room", "其他房型"),
        ("cancel_by", None),
        ("plan", None),
        ("quote.terms", None),
        ("quote.tax_included", None),
        ("quote.available", 0),
        ("quote.basis", "estimate"),
        ("quote.nights", 1),
        ("quote.rooms", 2),
        ("quote.adults", None),
        ("quote.expires_at", NOW),
    ],
)
def test_missing_or_different_rights(field, value):
    s = matched()
    room = s.stays[-1]
    target = room.quote if field.startswith("quote.") else room
    setattr(target, field.split(".")[-1], value)
    result = compare_cross_platform(s, NOW)
    (pair,) = [p for p in result if p["left"] == "stay1"]
    assert pair["delta_fen"] is None and pair["differences"]
    if field == "room":
        assert "房型" in pair["differences"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("seat", "公务舱"),
        ("included_kg", None),
        ("included_kg", 15),
        ("code", "TC202"),
        ("origin", "另一个机场"),
        ("destination", "另一个机场"),
        ("arrive_at", NOW),
        ("depart_at", NOW),
        ("quote.terms", "未知"),
        ("quote.baggage_included", None),
        ("quote.available", 1),
        ("quote.adults", 1),
        ("quote.currency", "USD"),
        ("quote.basis", "lead"),
        ("quote.observed_at", NOW + timedelta(seconds=1)),
    ],
)
def test_transport_identity_and_eligibility(field, value):
    s = matched()
    ticket = s.transports[-1]
    target = ticket.quote if field.startswith("quote.") else ticket
    setattr(target, field.split(".")[-1], value)
    pairs = [p for p in compare_cross_platform(s, NOW) if p["left"] == "out1"]
    if field in {"code", "origin", "destination", "arrive_at", "depart_at"}:
        assert pairs == []
    else:
        (pair,) = pairs
        assert pair["delta_fen"] is None and pair["differences"]


def test_coordinates_and_different_sellers():
    s = matched()
    for room in s.stays:
        room.property_key = None
        room.gcj02 = (104.2, 30.5)
    assert compare_cross_platform(s, NOW)[1]["delta_fen"] == 5000
    s.stays[-1].gcj02 = (104.3, 30.5)
    assert compare_cross_platform(s, NOW)[1]["delta_fen"] is None
    s.stays[-1].quote.source = "ROLLINGGO"
    assert len(compare_cross_platform(s, NOW)) == 1


def test_no_splice():
    s = matched()
    a, b = s.transports[0].quote, s.transports[-1].quote
    a.available = None
    b.amount_fen = None
    assert compare_cross_platform(s, NOW)[0]["delta_fen"] is None
    report = build_report(s, NOW)
    assert not report.recommended_ids and all(c.group == "pending" for c in report.combinations)
    assert all(c.total_fen is None for c in report.combinations if c.out_id == b.id)
    assert a.available is None and b.amount_fen is None


@pytest.mark.parametrize(
    "suffix",
    [
        "&orderNo=HIDDEN",
        "&access_token=HIDDEN",
        "&sEsSiOn_id=HIDDEN",
        "#HIDDEN",
        "&redirectUrl=HIDDEN",
        "&hotelId=2",
        "%26sid=HIDDEN",
        "&%6frder=HIDDEN",
        "&pay=HIDDEN",
    ],
)
def test_entry_fail_closed(suffix):
    s = matched()
    s.stays[0].quote.link = HOTEL + suffix
    s.stays[0].quote.terms = "sessionKey=HIDDEN"
    s.transports[0].quote.link = "https://router.feizhu.com/?auth=HIDDEN"
    s.transports[0].quote.source = "fliggy"
    s.transports[0].quote.terms = "Access%5FToken%3DHIDDEN"
    s.stays[0].desk_source = "order_no=HIDDEN"
    s.query.hotel_area = r"C:\Users\HIDDEN\files"
    html, data = exported(s)
    assert "HIDDEN" not in html and HOTEL not in html
    assert data["stays"][0]["quote"]["entry"]["tier"] == "channel_entry"
    assert "扫码" in data["transports"][0]["quote"]["entry"]["login"]
    assert data["transports"][1]["quote"]["entry"]["tier"] == "manual_checklist"
    assert _safe_link(HOTEL + suffix) is None


def test_product_path_only():
    s = matched()
    s.stays[0].quote.link = HOTEL + "&utm_source=HIDDEN"
    html, data = exported(s)
    assert "HIDDEN" not in html and data["stays"][0]["quote"]["link"] == HOTEL
    assert data["stays"][0]["quote"]["entry"]["tier"] == "verified_deep_link"


def overnight():
    s = matched()
    s.transports.pop()
    s.transports[0].arrive_at = datetime(2027, 1, 8, 23, 40, tzinfo=CN)
    s.stays.append(s.stays[0].model_copy(deep=True))
    for i, room in enumerate(s.stays):
        room.hotel = ["截止 22:30 店", "全天前台店", "待确认店"][i]
        room.quote.id = f"stay{i + 1}"
        room.hold_until = datetime(2027, 1, 8, 22, 30, tzinfo=CN) if i == 0 else None
        room.desk_source = room.quote.source if i < 2 else None
        room.desk_24h = True if i < 2 else None
    return s


def test_explicit_hold_beats_desk_and_unknown_is_pending():
    s = overnight()
    results = {c.stay_id: c for c in build_report(s, NOW).combinations}
    assert all(c.hotel_at.strftime("%H:%M") == "00:50" for c in results.values())
    assert results["stay1"].group == "excluded" and "22:30" in " ".join(results["stay1"].excluded)
    assert results["stay2"].group == "estimated" and "凌晨" not in " ".join(
        results["stay2"].warnings
    )
    assert results["stay3"].group == "pending" and "确认凌晨留房" in " ".join(
        results["stay3"].warnings
    )


def test_sensitive_ids_never_escape_through_charges_or_comparisons():
    s = matched()
    s.stays[0].quote.id = "SESSION-PRIVATE"
    html, data = exported(s)
    assert "PRIVATE" not in html
    key = data["stays"][0]["quote"]["id"]
    assert key == data["comparisons"][1]["left"]
    assert any(c["stay_id"] == key and key in c["id"] for c in data["combinations"])


@pytest.mark.parametrize(
    "private",
    [
        "bEaReR\tHIDDEN",
        "custom.sessionKey=HIDDEN",
        "签名: HIDDEN",
        "/home/HIDDEN",
        "104.1234,30.5678",
        "104.1234，30.5678",
        "token%253DHIDDEN",
    ],
)
def test_export_redacts_each_private_text_form(private):
    s = matched()
    s.stays[0].quote.terms = private
    html, data = exported(s)
    assert private not in html and "HIDDEN" not in html
    assert data["stays"][0]["quote"]["terms"] == "〔已隐去〕"


def test_plain_text_still_respects_private_notes_per_report():
    s = matched()
    quote = s.stays[0].quote
    quote.terms = "核对房型"
    quote.notes = "核对房型"
    assert exported(s)[1]["stays"][0]["quote"]["terms"] == "〔已隐去〕"
    quote.notes = ""
    assert exported(s)[1]["stays"][0]["quote"]["terms"] == "核对房型"


def test_different_room_types_keep_comparison_without_savings():
    s = matched()
    s.transports.pop()
    s.stays[1].room = "街景双床房"
    s.stays[1].bed = "双床"
    for _ in range(2):
        _, data = exported(s)
        (pair,) = data["comparisons"]
        assert pair["delta_fen"] is None and {"房型", "床型"} <= set(pair["differences"])
        assert not any("可少花" in r for c in data["combinations"] for r in c["reasons"])
        assert {c["total_fen"] for c in data["combinations"]} == {342000, 347000}
        s.stays.reverse()


@pytest.mark.parametrize(
    "placeholder",
    [None, "", " ", "unknown", "UNKNOWN", "null", "N/A", "-", "0", "TBD", "未知", "待确认"],
)
def test_property_placeholders_are_not_shared_ids(placeholder):
    s = matched()
    s.transports.pop()
    for room in s.stays:
        room.property_key = placeholder
    (pair,) = compare_cross_platform(s, NOW)
    assert pair["delta_fen"] is None and "门店身份" in pair["differences"]
    s = Snapshot.model_validate(s.model_dump())
    assert all(room.property_key is None for room in s.stays)
    for room in s.stays:
        room.gcj02 = (104.2, 30.5)
    assert compare_cross_platform(s, NOW)[0]["delta_fen"] == 5000
    s.stays[1].gcj02 = (104.3, 30.5)
    assert compare_cross_platform(s, NOW)[0]["delta_fen"] is None


def test_shared_registry_precedes_room_name_and_coordinates_must_agree():
    s = matched()
    s.transports.pop()
    s.stays[1].hotel = "青禾旅店春熙路分店"
    (pair,) = compare_cross_platform(s, NOW)
    assert pair["delta_fen"] == 5000
    s.stays[0].gcj02 = (104.2, 30.5)
    s.stays[1].gcj02 = (104.3, 30.5)
    assert compare_cross_platform(s, NOW)[0]["delta_fen"] is None


def test_each_side_keeps_actual_coverage_and_baggage():
    s = matched()
    s.stays[1].quote.adults = 1
    _, data = exported(s)
    assert [
        tuple(item["quote"][k] for k in ("adults", "rooms", "nights")) for item in data["stays"]
    ] == [(2, 1, 2), (1, 1, 2)]
    assert data["comparisons"][1]["delta_fen"] is None
    assert "人数" in data["comparisons"][1]["differences"]
    assert [
        (t["quote"]["baggage_included"], t["included_kg"])
        for t in data["transports"]
        if t["direction"] == "out"
    ] == [(True, 20), (True, 20)]


def test_purchase_conditions_are_independent_and_redacted():
    s = matched()
    s.transports[-1].purchase_condition = "sessionKey=HIDDEN"
    html, data = exported(s)
    assert "HIDDEN" not in html
    pair = data["comparisons"][0]
    assert pair["delta_fen"] is None and "购票条件" in pair["differences"]
    assert data["transports"][-1]["purchase_condition"] == "〔已隐去〕"


@pytest.mark.parametrize(
    "hotel,registry,point,expected",
    [
        ("同址另一家酒店", None, (104.2, 30.5), None),
        ("春熙路·青禾旅店　", None, (104.2, 30.5), 5000),
        ("青禾旅店别名", "branch", (104.2, 30.5), 5000),
        ("青禾旅店别名", "branch", (104.1, 30.5), None),
        ("春熙路·青禾旅店", None, None, None),
    ],
)
def test_property_name_and_coordinates_gate_all_savings(hotel, registry, point, expected):
    s = matched()
    s.transports.pop()
    a, b = s.stays
    a.gcj02, b.gcj02 = (104.2, 30.5), point
    a.property_key = b.property_key = registry
    b.hotel = hotel
    for _ in range(2):
        _, data = exported(s)
        (pair,) = data["comparisons"]
        assert pair["delta_fen"] == expected
        assert ("门店身份" in pair["differences"]) == (expected is None)
        if expected is None:
            assert not any("可少花" in r for c in data["combinations"] for r in c["reasons"])
            assert not any("省钱" in c["reasons"] for c in data["combinations"])
        s.stays.reverse()


def test_invalid_coordinates_cannot_identify_a_branch():
    s = matched()
    s.transports.pop()
    for stay in s.stays:
        stay.property_key = None
        stay.gcj02 = (0, 0)
    (pair,) = compare_cross_platform(s, NOW)
    assert pair["delta_fen"] is None and "门店身份" in pair["differences"]


def through_ticket(*, identical=False):
    s = matched()
    s.transports.pop()
    s.stays.pop()
    for t in s.transports:
        t.included_kg = 20
        t.quote.baggage_included = True
        t.quote.baggage_fen = None
        t.quote.terms = "不可退"
        t.purchase_condition = (
            "不限" if identical else ("限成人" if t.direction == "out" else "限会员")
        )
    quote = s.transports[0].quote.model_copy(
        update=dict(
            id="through",
            source="联票卖家",
            amount_fen=232000 if identical else 222000,
            unit="group",
            baggage_included=identical,
            baggage_fen=None if identical else 10000,
            terms="不可退；免费托运行李额 20 公斤；购票条件：不限" if identical else "不可退",
        )
    )
    s.bundles = [Bundle(quote=quote, out_id="out1", back_id="back1")]
    return s


def test_round_trip_savings_require_both_legs_and_seller_rights():
    for identical in [False, True]:
        s = through_ticket(identical=identical)
        report = build_report(s, NOW)
        bundle, single = report.combinations
        assert bundle.bundle_id == "through" and single.total_fen - bundle.total_fen == 18000
        _, data = exported(s)
        if identical:
            assert "与同款单买相比预计节省 180.00 元" in bundle.reasons
        else:
            assert "行李" in " ".join(bundle.reasons) and "购票条件" in " ".join(bundle.reasons)
            assert not any(
                "节省" in text or "可少花" in text or text == "省钱"
                for c in data["combinations"]
                for text in c["reasons"] + c["warnings"]
            )


def through_ticket_with_fees(kg, fee):
    s = through_ticket(identical=True)
    for leg in s.transports:
        leg.included_kg = kg
        leg.quote.baggage_included = kg > 0
        leg.quote.baggage_fen = 5000
    q = s.bundles[0].quote
    q.terms = f"不可退；免费托运行李额 {kg} 公斤；购票条件：不限"
    q.baggage_included = kg > 0
    q.baggage_fen = fee
    return s


@pytest.mark.parametrize(
    "kg,fee,single_total,bundle_total,comparable",
    [
        pytest.param(15, 10000, 352000, 324000, False, id="quoted-not-charged"),
        pytest.param(15, None, 352000, 324000, False, id="unknown-fee"),
        pytest.param(20, None, 342000, 324000, True, id="covered"),
        pytest.param(0, 10000, 352000, 334000, True, id="all-fees-charged"),
    ],
)
def test_through_ticket_excess_baggage(kg, fee, single_total, bundle_total, comparable):
    s = through_ticket_with_fees(kg, fee)
    assert s.query.bags_kg == [20, 0]
    bundle, single = build_report(s, NOW).combinations
    assert (bundle.total_fen, single.total_fen) == (bundle_total, single_total)
    assert [c.amount_fen for c in bundle.charges if "托运行李" in c.label] == (
        [10000] if kg == 0 else []
    )
    assert [c.amount_fen for c in single.charges if "托运行李" in c.label] == (
        [5000, 5000] if kg < 20 else []
    )
    _, data = exported(s)
    reasons = next(c["reasons"] for c in data["combinations"] if c["bundle_id"])
    for lines in (bundle.reasons, reasons):
        if comparable:
            assert "与同款单买相比预计节省 180.00 元" in lines
        else:
            assert any("联票超额行李补费待核" in line for line in lines)
            assert not any("节省" in line for line in lines)
    assert data["bundles"][0]["rights"]["comparable"] is comparable
    if not comparable:
        assert all(c["different_terms"] for c in data["combinations"])
        assert not any(
            re.search("节省|可少花|省钱", line)
            for c in data["combinations"]
            for line in c["reasons"] + c["warnings"]
        )


@pytest.mark.parametrize("index,direction", [(0, "去程"), (1, "返程")])
def test_through_ticket_excess_baggage_needs_confirmed_fee_on_each_leg(index, direction):
    s = through_ticket_with_fees(0, 10000)
    s.query.bags_kg = [0, 20]
    s.transports[index].quote.basis = "estimate"
    _, data = exported(s)
    rights = data["bundles"][0]["rights"]
    assert rights["differences"] == [direction + "超额行李补费待核"]
    assert not rights["comparable"]
    assert not any("节省" in r for c in data["combinations"] for r in c["reasons"])


def test_explicit_ticket_conditions_can_be_reordered_but_not_contradictory():
    s = through_ticket(identical=True)
    b = s.bundles[0]
    b.quote.terms = "购票条件:不限；不可退；免费托运行李额20kg"
    assert "预计节省 180.00 元" in " ".join(build_report(s, NOW).combinations[0].reasons)
    b.quote.terms += "；购票条件:限学生"
    assert "节省" not in " ".join(build_report(s, NOW).combinations[0].reasons)


@pytest.mark.parametrize("leg", [0, 1])
@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("terms", None, "退改"),
        ("terms", "可退", "退改"),
        ("baggage_included", None, "行李"),
        ("baggage_included", False, "行李"),
        ("included_kg", None, "行李"),
        ("included_kg", 30, "行李"),
        ("purchase_condition", None, "购票"),
        ("purchase_condition", "限新客", "购票"),
    ],
)
def test_through_ticket_single_leg_missing_or_different(leg, field, value, reason):
    s = through_ticket(identical=True)
    ticket = s.transports[leg]
    setattr(ticket.quote if field in {"terms", "baggage_included"} else ticket, field, value)
    c = next(c for c in build_report(s, NOW).combinations if c.bundle_id)
    text = " ".join(c.reasons)
    assert ("去程" if leg == 0 else "返程") + reason in text
    assert "节省" not in text


@pytest.mark.parametrize("terms", [None, "未知", "不可退", "不可退；免费托运行李额 20 公斤"])
def test_through_ticket_never_assumes_missing_seller_evidence(terms):
    s = through_ticket(identical=True)
    s.bundles[0].quote.terms = terms
    _, data = exported(s)
    assert not any("节省" in r or "可少花" in r for c in data["combinations"] for r in c["reasons"])


@pytest.mark.skipif(not shutil.which("node"), reason="Offline report logic requires Node.js")
def test_current_seller_rights_on_ticket_switch_and_checklist():
    s = through_ticket()
    s.transports[0].purchase_condition += " sessionKey=HIDDEN"
    html, data = exported(s)
    assert "HIDDEN" not in html
    # Exercise the shipped display and checklist functions with local text-only controls.
    script = html[html.index("    const names =") : html.index("    function setup()")]
    checklist = html[html.index("    function checklist(") : html.index("    let toastTimer")]
    program = (
        """
const assert = require("node:assert/strict");
const data = JSON.parse(require("fs").readFileSync(0,"utf8")), query = data.query;
const ids = new Map(), meta = new Map(), groupOf = c => c.group;
const controls = {}, $ = key => controls[key] ||= {append(){}, replaceChildren(){}};
const document = {createElement(){ return {append(){},dataset:{}} }};
"""
        + script
        + checklist
        + r"""
const [out, back] = data.transports;
for (const bundle of [null, data.bundles[0], null]) {
    current = data.combinations.find(c=>c.bundle_id===(bundle?.quote.id||null));
    current.charges = current.charge_ids.map(i=>data.charge_catalog[i]);
    meta.set(current,{out,back,bundle,sales:(bundle?[bundle]:[out,back]).map(t=>t.quote)});
    const segments = [flightInfo(out,bundle),flightInfo(back,bundle)];
    checklist([]);
    const copy = $("checklist").value;
    assert.match(copy,/托运需求.*20.*0/);
    for (const text of [...segments,copy]) {
        if (bundle) {
            assert.doesNotMatch(text,/限成人|限会员|免费额度 20 kg/);
            assert.match(text,/不含托运行李/);
        } else {
            assert.match(text,/免费额度 20 kg/);
            assert.match(text,/限成人|限会员/);
        }
    }
    if (bundle) assert.match(copy,/联票托运行李.*100/);
    else assert.match(copy,/限成人.*已隐去[^\n]*\n.*限会员/);
}
"""
    )
    subprocess.run(
        [shutil.which("node"), "-e", program],
        input=json.dumps(data),
        text=True,
        check=True,
        timeout=30,
    )
