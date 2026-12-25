"""Independent observations, dated risk and public verification entries."""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from trip_copilot.engine.combine import build_report
from trip_copilot.engine.comparison import compare_cross_platform
from trip_copilot.models import CN, Snapshot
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
    assert all(p["delta_fen"] is None for p in result if p["left"] == "stay1")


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
    assert all(
        p["delta_fen"] is None for p in compare_cross_platform(s, NOW) if p["left"] == "out1"
    )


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
