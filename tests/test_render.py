"""The report is a presentation boundary, not a second pricing engine."""

import asyncio
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from trip_copilot.cli import app
from trip_copilot.engine.combine import build_report
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import CN, Charge, Combination, ProviderStatus, Snapshot, TripReportPayload
from trip_copilot.pipeline import generate
from trip_copilot.report import render

FIXTURE = Path(__file__).parent / "fixtures" / "sha-ctu-weekend.json"
NODE = shutil.which("node")


@pytest.fixture
def payload():
    snapshot = Snapshot.model_validate_json(FIXTURE.read_bytes())
    c = Combination(
        id="out1|back1|stay1|",
        out_id="out1",
        back_id="back1",
        stay_id="stay1",
        group="estimated",
        price_display_state="estimated",
        known_fen=340000,
        estimated_fen=12000,
        total_fen=352000,
        balance_fen=48000,
        out_minutes=415,
        back_minutes=395,
        charges=[
            Charge(label="去返票", amount_fen=250000),
            Charge(label="全团行李", amount_fen=10000),
            Charge(label="住宿", amount_fen=80000),
            Charge(label="接驳", amount_fen=12000, estimated=True),
        ],
    )
    return TripReportPayload(
        **dict(snapshot),
        generated_at=datetime(2026, 12, 21, 9, tzinfo=CN),
        combinations=[c],
        recommended_ids=[c.id],
        selected_id=c.id,
    )


def extract(html):
    body = re.search(r'<script type="application/json" id="trip-data">(.*?)</script>', html, re.S)
    assert body
    data = json.loads(body[1])
    catalog = data.pop("charge_catalog")
    for combo in data["combinations"]:
        combo["charges"] = [catalog[i] for i in combo.pop("charge_ids")]
    return data


def script(html):
    return re.search(r"<script>(.*?)</script>", html, re.S)[1]


def test_quoted_diagnostics_and_public_hotel_link(payload):
    payload.issues += [
        "Authorization: Bearer PRIVATE_TEST_VALUE",
        '{"token": "PRIVATE_TEST_VALUE"}',
        "Cookie: test=abc; flag=PRIVATE_TEST_VALUE",
    ]
    public = "https://rollinggo.cn/pages/hotel/detail/index?hotelId=123"
    payload.stays[0].quote.link = public
    html = render(payload)
    assert "PRIVATE_TEST_VALUE" not in html and public in html
    payload.stays[0].quote.link = public + "&order=PRIVATE_ORDER"
    html = render(payload)
    assert "PRIVATE_ORDER" not in html and public not in html


def test_candidate_shows_unit_price_without_inventing_currency(payload):
    quote = payload.transports[0].quote
    quote.basis, quote.currency, quote.raw_price, quote.amount_fen = "lead", None, "420", None
    entry = extract(render(payload))["transports"][0]["quote"]
    assert entry["reference"] == "420.00 币种待核"
    assert "raw_price" not in entry


@pytest.mark.parametrize("raw", ["7xx", "¥1xx", "7xx PRIVATE", "¥1xx<script>", "123456789xx"])
def test_only_short_price_masks_are_exported(payload, raw):
    quote = payload.stays[0].quote
    quote.basis, quote.raw_price, quote.amount_fen = "lead", raw, None
    entry = extract(render(payload))["stays"][0]["quote"]
    assert entry.get("raw_price") == (raw if raw in ("7xx", "¥1xx") else None)


def test_combination_export_preserves_offsets_and_scrubs_reference_lines(payload):
    combo = payload.combinations[0]
    combo.hotel_at = datetime.fromisoformat("2027-01-02T00:30:00+08:00")
    combo.expires_at = datetime.fromisoformat("2027-01-01T16:30:00Z")
    payload.query.start_location = "PRIVATE_HOME"
    combo.reference_covered_items = ["起点 PRIVATE_HOME"]
    combo.reference_missing_items = ["PRIVATE_HOME 接驳费"]
    combo.reference_assumptions = ["从 PRIVATE_HOME 出发"]
    item = extract(render(payload))["combinations"][0]
    assert item["hotel_at"] == "2027-01-02T00:30:00+08:00"
    assert item["expires_at"] == "2027-01-01T16:30:00Z"
    assert item["reference_covered_items"] == ["起点 〔已隐去〕"]
    assert item["reference_missing_items"] == ["〔已隐去〕 接驳费"]
    assert item["reference_assumptions"] == ["从 〔已隐去〕 出发"]
    assert combo.reference_assumptions == ["从 PRIVATE_HOME 出发"]


def test_shared_charges_and_empty_reference_fields_round_trip(payload):
    other = payload.transports[0].model_copy(deep=True)
    other.quote.id = "other"
    other.quote.amount_fen += 5000
    payload.transports.append(other)
    report = build_report(payload, payload.generated_at)
    first, second = report.combinations
    first.warnings.append("仅第一组")
    assert "仅第一组" not in second.warnings
    rows = extract(render(report))["combinations"]
    assert [r["total_fen"] for r in rows] == [352000, 362000]
    for row, combo in zip(rows, report.combinations, strict=True):
        assert row["charges"] == [charge.model_dump(mode="json") for charge in combo.charges]
        assert row["reference_subtotal_fen"] is None
        assert row["reference_covered_items"] == row["reference_missing_items"] == []
        assert row["reference_assumptions"] == []
    assert TripReportPayload.model_validate_json(report.model_dump_json()) == report


def test_self_contained_and_deterministic(payload):
    html = render(payload)
    assert html == render(payload)
    assert 'lang="zh-CN"' in html and "window.__TRIP_DATA__" in html
    assert "default-src 'none'" in html and "connect-src 'none'" in html
    digest = base64.b64encode(hashlib.sha256(script(html).encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in html
    assert not re.search(r"<(?:script|link|img|iframe)\b[^>]*(?:src|href)=", html, re.I)
    assert not re.search(r"fetch\(|XMLHttpRequest|WebSocket|innerHTML|eval\(", script(html))
    data = extract(html)
    assert data["schema_version"] == 2 and data["demo"]
    assert data["selected_id"] == data["combinations"][0]["id"]
    assert data["combinations"] == [payload.combinations[0].model_dump(mode="json")]
    assert "amount_fen" not in data["transports"][0]["quote"]
    assert "amount_fen" not in data["transfers"][0]
    ids = re.findall(r'\bid="([^"]+)"', html.split("<script")[0])
    assert len(ids) == len(set(ids))
    assert {
        "weight",
        "within",
        "filter-out",
        "filter-back",
        "bill",
        "scatter",
        "copy",
        "refundable",
        "conflict",
        "provider-status",
        "unlock",
        "checklist",
    } <= set(ids)


def test_public_fields_and_script_escaping(payload):
    payload.query.start_location = "PRIVATE_HOME_123"
    payload.query.end_location = "PRIVATE_OFFICE_456"
    payload.stays[0].location = "30.123456,104.123456"
    quote = payload.transports[0].quote
    quote.notes = "PRIVATE_NOTE"
    quote.raw_price = "RAW_UPSTREAM"
    quote.link = "https://www.12306.cn/index/?session=LINK_PRIVATE#booking"
    payload.provider_status["demo"].reason = "token=TOKEN_PRIVATE"
    payload.issues = ["PRIVATE_HOME_123", "http://example.invalid/?cookie=COOKIE_PRIVATE"]
    payload.combinations[0].charges[0].detail = "密钥=KEY_PRIVATE"
    attack = "</script><img src=x onerror=alert(1)><script>\u2028&\u2029"
    payload.stays[0].hotel = attack
    payload.combinations[0].warnings = [attack]
    payload.provider_status[attack] = payload.provider_status["demo"]
    html = render(payload)
    for value in (
        "PRIVATE",
        "RAW_UPSTREAM",
        "30.123456",
        "104.123456",
        "start_location",
        "end_location",
        '"notes"',
        '"location"',
        '"raw_price"',
        "<img",
        "</script><",
    ):
        assert value not in html
    assert html.count("</script>") == 2
    data = extract(html)
    assert data["stays"][0]["hotel"] == attack
    assert attack in data["provider_status"]
    assert data["combinations"][0]["warnings"] == [attack]
    assert data["transports"][0]["quote"]["link"] == "https://www.12306.cn/index/"
    assert quote.notes == "PRIVATE_NOTE" and "LINK_PRIVATE" in quote.link


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,abc",
        "http://www.12306.cn/",
        "https://www.12306.cn.example.org/",
        "https://www.12306.cn@evil.example/",
        "https://user:password@www.12306.cn/",
        "https://www.12306.cn:443/",
        "https://www.12306.cn/order?secret=abc",
        "https://www.tuniu.com/%2F%2Fevil",
        "https://www.fliggy.com\\@example.org",
        "https://[broken/",
        "https://127.0.0.1/",
    ],
)
def test_untrusted_links_omitted(payload, url):
    payload.stays[0].quote.link = url
    assert "link" not in extract(render(payload))["stays"][0]["quote"]


@pytest.mark.parametrize(
    "link",
    [
        "http://www.fliggy.com/",
        "javascript:alert(1)",
        "https://user@www.fliggy.com/",
        "https://www.fliggy.com:443/",
        "https://evil.fliggy.com/",
        "https://fliggy.com.evil/",
        "https://www.alitrip.com./",
        "https://www.alitrip.com\\@evil/",
        "https://www.alitrip.com/?sid=123",
        "https://www.alitrip.com/%0A",
        "https://www.alitrip.com/\n",
        "https://www.alitrip.com/#token=example",
        "https://hotel.fliggy.com/hotel_detail2.htm?shid=12&%2574oken=x",
        "https://hotel.fliggy.com/hotel_detail2.htm?shid=12%26session=123",
        "https://hotel.fliggy.com/hotel_detail2.htm?shid=12&phone=123",
        "https://hotel.fliggy.com/hotel_detail2.htm?shid=12&shid=123",
        "https://www.alitrip.com/?redirect=https://evil.example/",
        "https://www.tuniu.com/",
        "https://www.fliggy.com/\x7f",
    ],
)
def test_flyai_unsafe_links_fall_back_to_channel(payload, link):
    from trip_copilot.providers.fliggy import safe_link

    assert safe_link(link, hotel=True) is None
    quote = payload.stays[0].quote
    quote.source, quote.link = "fliggy", link
    exported = extract(render(payload))["stays"][0]["quote"]
    assert exported["link"] == "https://www.fliggy.com/"
    assert exported["entry"]["tier"] == "channel_entry"


def flyai_stay(payload, ids, link):
    from trip_copilot.providers import fliggy
    from trip_copilot.providers.base import Page

    page = Page(observed_at=payload.generated_at, expires_at=payload.generated_at)
    item = {"name": "样例旅店", "price": "¥297", "detailUrl": link, **ids}
    fliggy.parse_hotels(page, {"data": {"itemList": [item]}}, payload.query)
    (stay,) = page.offers
    return stay


def test_flyai_official_link_scope_and_tiers(payload):
    link = "https://hotel.alitrip.com/hotel_detail2.htm?shid=123"
    link += (
        f"&cityName=成都&checkInDate={payload.query.checkin}&checkOutDate={payload.query.checkout}"
    )
    payload.transports[0].quote.source, payload.transports[0].quote.link = "fliggy", link
    payload.stays.append(flyai_stay(payload, {"shId": 123}, link))
    data = extract(render(payload))
    assert data["transports"][0]["quote"]["entry"]["tier"] == "channel_entry"
    hotel = data["stays"][-1]["quote"]
    assert hotel["link"] == link and hotel["entry"]["tier"] == "verified_deep_link"


@pytest.mark.parametrize(
    "ids,params,valid",
    [
        ({"shId": 5678}, "shid=1234", False),
        ({"shid": "5678"}, "hotelId=1234", False),
        ({"shId": 1234, "SHID": 5678}, "shId=1234", False),
        ({"shId": 1234, "hotelId": 5678}, "shId=1234", False),
        ({"shId": 1234}, "shId=1234&shid=1234", False),
        ({"shId": 1234}, "shid=1234&hotelId=5678", False),
        ({}, "shid=1234", False),
        ({"shId": None}, "shid=1234", False),
        ({"shId": "1234"}, "shId=1234", True),
        ({"SHID": 1234}, "SHID=1234", True),
        ({"shid": 1234}, "hotelId=1234", True),
    ],
)
def test_flyai_m1_hotel_identity(payload, ids, params, valid):
    link = "https://hotel.fliggy.com/hotel_detail.htm?" + params
    if valid:
        link = link.split("?")[0] + "?shid=1234"
    link += (
        f"&cityName=成都&checkInDate={payload.query.checkin}&checkOutDate={payload.query.checkout}"
    )
    stay = flyai_stay(payload, ids, link)
    assert stay.quote.link == (link if valid else None)
    assert stay.property_key is None and stay.quote.amount_fen == 29700
    payload.stays.append(stay)
    q = extract(render(payload))["stays"][-1]["quote"]
    assert q["link"] == (link if valid else "https://www.fliggy.com/")
    assert q["entry"]["tier"] == ("verified_deep_link" if valid else "channel_entry")


@pytest.mark.parametrize("stored_id", [5678, "5678", None])
def test_flyai_m1_export_rechecks_old_or_replaced_link(payload, stored_id):
    link = "https://hotel.fliggy.com/hotel_detail2.htm?shid=1234"
    stay = flyai_stay(payload, {"shId": stored_id}, None)
    stay.quote.link = link
    payload.stays.append(stay)
    q = extract(render(payload))["stays"][-1]["quote"]
    assert q["link"] == "https://www.fliggy.com/"
    assert q["entry"]["tier"] == "channel_entry"


@pytest.mark.skipif(not NODE or not os.getenv("CHROME_PATH"), reason="Requires offline Chrome")
def test_flyai_l1_first_and_later_copies(tmp_path, payload):
    outbound = Snapshot(
        query=payload.query,
        transports=[t for t in payload.transports if t.direction == "out"],
        stays=payload.stays,
        provider_status={
            "fliggy.flight.out": ProviderStatus(status="ok", reason="仅查去程，未查返程")
        },
    )
    files = []
    for label, data in (("one", build_report(outbound, payload.generated_at)), ("round", payload)):
        file = tmp_path / f"{label}.html"
        file.write_text(render(data), encoding="utf8")
        files.append(str(file))
    program = r"""
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright-core");
(async () => {
    const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,
        args:["--disable-background-networking","--disable-sync"]});
    try {
        const page = await browser.newPage({offline:true, serviceWorkers:"block"});
        let errors = 0, external = 0;
        page.on("pageerror", () => errors++);
        page.on("console", m => { if (m.type() === "error") errors++; });
        page.on("request", r => { if (!r.url().startsWith("file:")) external++; });
        await page.route(/^https?:/, route => route.abort());
        await page.addInitScript(() => Object.defineProperty(navigator, "clipboard",
            {value:{writeText: async value => { window.copied = value; }}}));
        const samples = [];
        for (const file of process.argv.slice(1)) {
            await page.goto(pathToFileURL(file).href);
            for (const phase of ["initial", "reset", "reload"]) {
                if (phase === "reset") await page.click("#reset");
                if (phase === "reload") await page.reload();
                await page.evaluate(() => { window.copied = ""; });
                await page.click(phase === "reset" ? "#copy-again" : "#copy");
                samples.push(await page.evaluate(() => [
                    document.querySelector("#route").textContent,
                    document.querySelector("#checklist").value.split("\n")[0],
                    window.copied.split("\n")[0], window.copied.includes("上海 ⇄ 成都")
                ]));
            }
        }
        console.log(JSON.stringify({samples, errors, external}));
    } finally { await browser.close(); }
})().catch(e => {console.error(e.message);process.exitCode=1});
"""
    result = subprocess.run(
        [NODE, "-e", program, *files], check=True, timeout=120, capture_output=True
    )
    audit = json.loads(result.stdout)
    print(audit)
    assert audit["errors"] == audit["external"] == 0
    one, both = "上海 → 成都", "上海 ⇄ 成都"
    assert audit["samples"][:3] == [[one, one, one, False]] * 3
    for title, first, copied, round_trip in audit["samples"][3:]:
        assert title == both and first == copied and first.startswith(both) and round_trip


def test_partial_and_diagnostic(payload):
    payload.legacy = True
    c = payload.combinations[0]
    c.total_fen = c.balance_fen = c.back_id = None
    c.group, c.missing = "pending", ["缺返程"]
    html = render(payload)
    data = extract(html)
    assert "去程小计" in html and data["legacy"]
    assert data["combinations"][0]["total_fen"] is None
    assert data["combinations"][0]["missing"] == ["缺返程"]
    payload.combinations.clear()
    payload.transports.clear()
    payload.stays.clear()
    payload.selected_id = None
    payload.recommended_ids = []
    payload.issues = ["来源超时"]
    html = render(payload)
    assert "本次没有可展示的组合" in html
    assert extract(html)["issues"] == ["来源超时"]


def test_private_note_cannot_damage_structure(payload):
    payload.stays[0].quote.notes = "1"
    payload.issues = ["Authorization: Bearer DO_NOT_EXPORT", "31.123456, 121.456789"]
    html = render(payload)
    assert "DO_NOT_EXPORT" not in html and "121.456789" not in html
    data = extract(html)
    assert data["stays"][0]["quote"]["id"] == "stay1"
    assert data["generated_at"] == payload.generated_at.isoformat()
    assert data["selected_id"] == payload.selected_id


def test_future_schema_fails_closed(payload):
    with pytest.raises(ValueError, match="schema_version"):
        render(payload.model_copy(update={"schema_version": 3}))


@pytest.fixture
def replay(tmp_path, monkeypatch):
    async def local(tool, args):
        if tool == "search-hotel":
            return {"data": {"itemList": [{"name": "合成样例酒店"}]}}
        date = args["dep-date"]
        segment = {
            "marketingTransportNo": "G100" if tool == "search-train" else "TC100",
            "depStationName": args["origin"],
            "arrStationName": args["destination"],
            "depDateTime": f"{date} 19:00:00",
            "arrDateTime": f"{date} 22:00:00",
        }
        item = {"adultPrice": 750, "journeys": [{"journeyType": "直达", "segments": [segment]}]}
        return {"data": {"itemList": [item]}}

    monkeypatch.setattr("trip_copilot.providers.secret", lambda name: None)
    monkeypatch.setattr("trip_copilot.providers.fliggy.installed", lambda **_: local)

    def run(query, prime, enabled, transfers=()):
        snapshot = Snapshot(query=query, transfers=list(transfers))
        if prime:
            asyncio.run(generate(snapshot, enabled=prime, offline=False, cache_dir=tmp_path))
        return asyncio.run(generate(snapshot, enabled=enabled, offline=True, cache_dir=tmp_path))

    return run


@pytest.mark.parametrize(
    "prime,enabled,missing",
    [
        ({"fliggy.flight"}, {"fliggy.flight", "fliggy.hotel"}, {"fliggy.hotel"}),
        ({"fliggy.flight", "fliggy.hotel"}, {"fliggy"}, {"fliggy.rail"}),
        ({"fliggy.flight"}, {"fliggy.flight", "rollinggo.hotel"}, {"rollinggo.hotel"}),
        (set(), {"fliggy.flight"}, {"fliggy.flight"}),
    ],
)
def test_requested_sources_survive_cache_misses(payload, replay, prime, enabled, missing):
    report = replay(payload.query, prime, enabled)
    public = extract(render(report))
    assert public["rerun_command"] is None
    assert set(public["requested_sources"]) == prime | missing
    statuses = public["provider_status"]
    assert statuses["amap"]["status"] == "disabled"
    assert {
        k.removesuffix(".out").removesuffix(".back")
        for k, v in statuses.items()
        if v["status"] == "cache_miss"
    } == missing
    assert bool(report.transports) == bool(prime)


@pytest.mark.parametrize("sources", [{"fliggy.flight"}, {"fliggy"}])
def test_complete_sources_and_missing_provenance(payload, replay, sources):
    report = replay(payload.query, sources, sources)
    public = extract(render(report))
    expected = (
        ["fliggy.flight"]
        if sources == {"fliggy.flight"}
        else ["fliggy.flight", "fliggy.hotel", "fliggy.rail"]
    )
    assert public["requested_sources"] == expected
    assert sorted(re.findall(r"--provider (\S+)", public["rerun_command"])) == expected
    assert extract(render(build_report(report, report.generated_at)))["rerun_command"]
    old = report.model_dump(exclude={"requested_sources"})
    assert extract(render(TripReportPayload.model_validate(old)))["rerun_command"] is None
    del report.provider_status["fliggy.flight.out"]
    assert extract(render(report))["rerun_command"] is None


def test_manual_transfer_changes_cutoff_and_blocks_direct_command(payload, replay):
    sources = {"fliggy.flight", "fliggy.hotel"}
    payload.query.hotel_by = datetime.fromisoformat("2027-01-08T23:00+08:00")
    plain = replay(payload.query, sources, sources)
    assert not plain.combinations[0].excluded
    assert extract(render(plain))["rerun_command"]
    manual = replay(payload.query, set(), sources, [payload.transfers[1]])
    assert any("最晚到店" in m for m in manual.combinations[0].excluded)
    assert extract(render(manual))["rerun_command"] is None


@pytest.mark.skipif(not NODE or not os.getenv("CHROME_PATH"), reason="Requires offline Chrome")
def test_replay_copy_button_uses_the_full_request_or_instructions(tmp_path, payload, replay):
    flight = {"fliggy.flight"}
    full = flight | {"fliggy.hotel"}
    query = payload.query
    query.hotel_area = "春熙路2号"
    query.hotel_by = datetime.fromisoformat("2027-01-08T23:00+08:00")
    before = replay(query, set(), full)
    partial = replay(query, flight, full)
    mixed = replay(query, set(), flight | {"rollinggo.hotel"})
    direct = replay(query, set(), flight)
    missing_rail = replay(query, full, {"fliggy"})
    manual = replay(query, set(), full, [payload.transfers[1]])
    query.modes = ["flight"]
    restricted = replay(query, {"fliggy"}, {"fliggy"})
    unknown = before.model_copy(update={"requested_sources": None})
    reports = [direct, restricted, before, partial, mixed, missing_rail, manual, unknown]
    files = []
    for index, report in enumerate(reports):
        file = tmp_path / f"replay-{index}.html"
        file.write_text(render(report), encoding="utf8")
        files.append(str(file))
    program = r"""
const assert = require("node:assert/strict");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright-core");
(async()=>{
    const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,
        args:["--disable-background-networking","--disable-sync"]});
    try {
        const page = await browser.newPage({offline:true, serviceWorkers:"block",
            permissions:["clipboard-read","clipboard-write"]});
        await page.route(/^https?:/,route=>route.abort());
        await page.clock.setFixedTime(new Date(Date.now()+3600000));
        for (const [i,file] of process.argv.slice(1).entries()) {
            await page.goto(pathToFileURL(file).href);
            const button=page.locator("#copy-rerun");
            assert.ok(await button.isVisible());
            const expected=await page.locator("#rerun-command").inputValue();
            if(i<2){
                assert.equal(await button.innerText(),"复制重查命令");
                assert.match(expected,/--hotel-area 春熙路2号/);
                const providers=Array.from(expected.matchAll(/--provider (\S+)/g),m=>m[1]);
                assert.deepEqual(providers,i ? ["fliggy.flight","fliggy.hotel"] : ["fliggy.flight"]);
            }else{
                assert.equal(await button.innerText(),"复制重查说明");
                assert.match(expected,/手填接驳.*--input trip.json.*--provider/);
                assert.doesNotMatch(expected,/uv run|rollinggo/);
            }
            await button.click();
            await page.waitForFunction(()=>document.querySelector("#toast").textContent.includes("已复制"));
            assert.ok(await page.evaluate(async text=>await navigator.clipboard.readText()===text,expected));
        }
    } finally { await browser.close(); }
})().catch(e=>{console.error(e.message);process.exitCode=1});
"""
    subprocess.run([NODE, "-e", program, *files], check=True, timeout=60)


@pytest.mark.parametrize("area,rooms", [("春熙路", 1), ("春熙路2号", 2)])
def test_rerun_only_repeats_public_fliggy_conditions(
    payload, area, rooms, tmp_path, monkeypatch, replay
):
    payload.query.hotel_area = area
    payload.query.rooms = rooms
    payload.query.occupancy = [2] if rooms == 1 else [1, 1]
    payload.query.room_type = "双床房"
    payload.query.bags_kg = [23, 10]
    payload.query.modes = ["flight"]
    payload.query.hard_budget = payload.query.refundable_only = True
    payload.query.budget_fen = 400001
    payload.query.hotel_by = datetime.fromisoformat("2027-01-09T00:30+08:00")
    payload.query.arrive_by = datetime.fromisoformat("2027-01-11T00:45+08:00")
    payload = replay(payload.query, {"fliggy"}, {"fliggy"})
    assert set(payload.requested_sources) == {"fliggy.flight", "fliggy.hotel"}
    assert "fliggy.rail.out" not in payload.provider_status
    command = extract(render(payload))["rerun_command"]
    assert "--from 上海 --to 成都" in command and f"--adults 2 --rooms {rooms}" in command
    assert "--out-window 18:00-23:59 --back-window 18:00-23:59" in command
    assert "--provider fliggy.flight --provider fliggy.hotel" in command
    assert not re.search(r"PRIVATE|unsafe|&|tuniu|fliggy.rail|[\\/]", command)
    assert f"--hotel-area {area}" in command and "--room-type 双床房" in command
    seen = []

    async def local(snapshot, *, enabled, **kwargs):
        seen.append((snapshot.query, enabled))
        return payload

    monkeypatch.setattr("trip_copilot.pipeline.generate", local)
    monkeypatch.chdir(tmp_path)
    argv = shlex.split(command)
    assert argv[:4] == ["uv", "run", "trip-copilot", "plan"]
    result = CliRunner().invoke(app, argv[3:])
    assert result.exit_code == 0
    assert seen == [(payload.query, {"fliggy.flight", "fliggy.hotel"})]


@pytest.mark.parametrize(
    "unsupported",
    [
        {"origin": "上海; unsafe"},
        {"hotel_area": "春熙路 & unsafe"},
        {"room_type": "双床房$(unsafe)"},
        {"start_location": "PRIVATE"},
        {"end_location": "PRIVATE"},
        {"flight_buffer_min": 99},
        {"time_weight": 0.9},
    ],
)
def test_rerun_never_silently_drops_conditions(payload, unsupported):
    payload.demo = False
    payload.transfers = []
    payload.requested_sources = ["fliggy.hotel"]
    payload.provider_status = {"fliggy.hotel": ProviderStatus(status="ok")}
    payload.query = payload.query.model_copy(update=unsupported)
    public = extract(render(payload))
    assert public["rerun_command"] is None
    assert "PRIVATE" not in json.dumps(public)


@pytest.mark.parametrize(
    "keys",
    [
        [],
        ["fliggy"],
        ["fliggy.flight.out"],
        ["fliggy.hotel.extra"],
        ["tuniu.hotel"],
        ["tuniu", "fliggy.hotel"],
        ["fliggy.rail", "amap"],
    ],
)
def test_rerun_needs_an_exact_source_selection(payload, keys):
    payload.demo = False
    payload.transfers = []
    payload.requested_sources = ["fliggy.hotel"]
    payload.provider_status = {key: ProviderStatus(status="ok") for key in keys}
    payload.provider_status["fliggy.rail.out"] = ProviderStatus(status="disabled")
    assert extract(render(payload))["rerun_command"] is None


@pytest.mark.skipif(not NODE, reason="Budget filtering requires Node.js")
@pytest.mark.parametrize("limit", [400000, 440000, 450000])
@pytest.mark.parametrize("risk", ["stock", "confirmation", "conflict", "expired"])
def test_verified_cost_filters_independently_of_risk(limit, risk):
    now = datetime(2026, 12, 23, 10, tzinfo=CN)
    snapshot = read_snapshot(FIXTURE, {"budget_fen": limit})
    for item in snapshot.transfers:
        item.estimated = False
    quote = snapshot.transports[0].quote
    quote.amount_fen = 109000
    if risk == "stock":
        quote.available = None
    elif risk == "confirmation":
        snapshot.stays[0].confirmed = False
    elif risk == "conflict":
        quote.available = 0
    else:
        quote.expires_at = now
    report = build_report(snapshot, now)
    (c,) = report.combinations
    assert c.price_display_state == "verified" and c.known_fen == c.total_fen == 440000
    assert c.balance_fen == limit - 440000
    assert c.group == ("excluded" if risk == "conflict" else "pending")
    assert c.excluded if risk == "conflict" else c.warnings
    assert not c.frontier and not report.recommended_ids
    html = render(report)
    program = (
        script(html).split("(() => {", 1)[0]
        + r"""
const assert = require("node:assert/strict");
const {data,risk,limit,now} = JSON.parse(require("node:fs").readFileSync(0,"utf8"));
const index = comparisonIndex(data);
const get = budget => index.filter({budget}, {}, .5, Date.parse(now));
const result = get("");
const expected = risk==="expired" ? "expired" : risk==="conflict" ? "excluded" : "pending";
assert.equal(result.groups[expected].length,1);
assert.equal(result.best,null);
assert.equal(result.counts.unknown,0);
for(const category of ["within","over"]) {
    const n = Number(risk!=="expired" && (category==="within") === (limit>=440000));
    assert.equal(result.counts[category],n);
    const filtered = get(category);
    assert.equal(filtered.visible.size,n);
    assert.equal(filtered.best,null);
    assert.equal(filtered.groups[expected].length,n);
}
"""
    )
    case = dict(data=extract(html), risk=risk, limit=limit, now=now.isoformat())
    subprocess.run([NODE, "-e", program], input=json.dumps(case), text=True, check=True, timeout=15)


@pytest.mark.skipif(not NODE or not os.getenv("CHROME_PATH"), reason="Requires offline Chrome")
def test_legacy_card_and_summary_show_positive_subtotal_only(tmp_path):
    report = build_report(
        read_snapshot(Path("docs/demo/workbench-preview.html"), {}),
        datetime(2026, 12, 23, 10, tzinfo=CN),
    )
    assert not report.recommended_ids
    positive, zero = tmp_path / "legacy.html", tmp_path / "unknown.html"
    positive.write_text(render(report), encoding="utf8")
    for c in report.combinations:
        c.known_fen = c.estimated_fen = 0
    zero.write_text(render(report), encoding="utf8")
    program = r"""
const assert = require("node:assert/strict");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright-core");
(async()=>{
    const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,
        args:["--disable-background-networking","--disable-sync"]});
    try {
        const page = await browser.newPage({offline:true, serviceWorkers:"block"});
        for (const [index,file] of process.argv.slice(1).entries()) {
            await page.goto(pathToFileURL(file).href);
            const price = index ? "价格待核实" : "¥2,180";
            assert.equal(await page.locator("#total").innerText(),price);
            assert.match(await page.locator("#evidence").innerText(),/去程小计.*含住宿/);
            const card = await page.locator(".candidate .price").first().innerText();
            assert.match(card,/去程小计.*含住宿/);
            assert.ok(card.includes(price));
            assert.doesNotMatch(card,/往返总价|全团总价|¥0/);
            assert.doesNotMatch(await page.locator("#balance").innerText(),/¥/);
            assert.equal(await page.locator("#scatter").getAttribute("data-count"),"0");
            assert.equal(await page.locator("#budgets").isVisible(),false);
        }
    } finally { await browser.close(); }
})().catch(e=>{console.error(e.message);process.exitCode=1});
"""
    subprocess.run([NODE, "-e", program, str(positive), str(zero)], check=True, timeout=60)


@pytest.mark.skipif(not NODE, reason="Budget filtering requires Node.js")
def test_budget_counts_do_not_promote_estimates_or_expired_references(payload):
    html = render(payload)
    program = (
        script(html).split("(() => {", 1)[0]
        + r"""
const assert = require("node:assert/strict");
const data = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const [estimate] = data.combinations;
const verified = {...estimate, price_display_state:"verified", group:"complete"};
const unknown = {...estimate, price_display_state:"unpriced", group:"pending",
    known_fen:0, total_fen:null, balance_fen:null, missing:["房费"]};
const reference = {...unknown, price_display_state:"reference_only", reference_subtotal_fen:259000};
assert.equal(dataTier(data, estimate, "estimated"), "演示样例");
data.demo = false;
assert.equal(dataTier(data, verified, "complete"), "已核实报价");
assert.equal(dataTier(data, reference, "pending"), "候选参考");
assert.equal(dataTier(data, verified, "expired"), "历史过期");
data.combinations = [
    {...verified, id:"a"}, {...verified, id:"b", known_fen:410000, total_fen:410000, balance_fen:-10000},
    {...unknown, id:"c"}, {...reference, id:"d"}, {...estimate, id:"e"},
    {...reference, id:"f", reference_subtotal_fen:400000},
    {...reference, id:"g", expires_at:"2026-01-01T00:00:00Z"}
];
const index = comparisonIndex(data);
for(const [i,budget] of ["within","over","unknown","reference","estimated","referenceHigh"].entries()) {
    const result = index.filter({budget}, {}, .5, Date.parse("2026-12-25T00:00:00Z"));
    assert.equal(result.counts[budget],1);
    assert.deepEqual([...result.visible].map(c=>c.id),["abcdef"[i]]);
}
"""
    )
    subprocess.run(
        [NODE, "-e", program], input=json.dumps(extract(html)), text=True, check=True, timeout=15
    )


@pytest.mark.skipif(not NODE, reason="Pure JS interaction tests require Node.js")
def test_offline_ranking_filter_and_expiry(payload):
    # Run the same pure code shipped in the report, with no browser or network.
    html = render(payload)
    program = script(html).split("(() => {", 1)[0]
    program += r"""
const assert = require("node:assert/strict");
const data = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const template = data.combinations[0];
const out = data.transports[0];
data.transports.push({...out, mode:"rail", quote:{...out.quote,id:"rail"}});
data.bundles.push({quote:{id:"pack"},out_id:"out1",back_id:"back1",stay_id:"stay1"});
function add(id, price, time, overrides = {}) {
    data.combinations.push({...template, id, total_fen:price, out_minutes:time, ...overrides});
}
data.combinations = [];
add("cheap",300000,500);
add("fast",400000,100,{out_id:"rail"});
add("match",300000,500);
add("dominated",300000,550);
add("worse",310000,500);
add("pack",340000,300,{bundle_id:"pack"});
add("missing",null,20,{missing:["缺价"],balance_fen:null});
add("risk",1,1,{excluded:["已售罄"]});
add("expired",2,2,{expires_at:"2026-01-01T08:00:00+08:00"});
const index = comparisonIndex(data);
const now = Date.parse("2026-12-01T00:00:00Z");
const get = (filters,locks,w) => index.filter(filters,locks,w,now);
const before = JSON.stringify(data.combinations);
let result = get({}, {}, 0);
assert.equal(result.best.items[0].id,"cheap");
assert.deepEqual(result.best.frontier.map(c=>c.id),["cheap","match","pack","fast"]);
assert.equal(result.groups.pending[0].id,"missing");
assert.equal(result.groups.excluded[0].id,"risk");
assert.equal(result.groups.expired[0].id,"expired");
assert.equal(get({}, {back:"back1",stay:"stay1"},1).best.items[0].id,"fast");
assert.equal(get({out:"rail"},{out:"out1"},0).visible.size,0);
assert.equal(get({out:"rail"},{},0).best.items[0].id,"fast");
assert.equal(get({}, {bundle:"pack"},0).visible.size,1);
assert.equal(get({}, {stay:"stay1"},0).visible.has(index.ids.get("pack")),false);
assert.equal(get({within:true}, {},0).groups.pending.length,0);
assert.equal(JSON.stringify(data.combinations),before);
data.transports[0].quote.expires_at = "2026-11-30T00:00:00Z";
data.stays[0].refundable = false;
const reopened = comparisonIndex(data);
const live = reopened.filter({}, {}, 0, now);
assert.deepEqual(live.groups.estimated.map(c=>c.id),["pack","fast"]);
assert.equal(live.groups.expired.some(c=>c.id==="cheap"),true);
assert.equal(reopened.filter({refundable:true}, {}, 0, now).visible.size,0);
data.legacy = true;
assert.equal(comparisonIndex(data).filter({}, {},.5,now).best,null);
"""
    subprocess.run(
        [NODE, "-e", program],
        input=json.dumps(extract(html)),
        text=True,
        capture_output=False,
        check=True,
        timeout=15,
    )


@pytest.mark.parametrize("kind", ["online", "ticket", "room", "bundle"])
@pytest.mark.parametrize("supplement", [False, True])
def test_local_offers_require_import(payload, replay, tmp_path, kind, supplement):
    sources = {"fliggy.flight", "fliggy.hotel"}
    replay(payload.query, sources, sources)
    query = Snapshot(query=payload.query)
    extra = query.model_copy(deep=True)
    if kind in ("ticket", "bundle"):
        extra.transports = payload.transports
        for ticket in extra.transports:
            ticket.quote.source = "fliggy"
    if kind == "room":
        extra.stays = payload.stays
    if kind == "bundle":
        from trip_copilot.models import Bundle

        quote = extra.transports[0].quote.model_copy(update={"id": "local"})
        extra.bundles = [Bundle(quote=quote, out_id="out1", back_id="back1")]
    primary, addition, out = (tmp_path / x for x in ("trip.json", "extra.json", "result.html"))
    primary.write_text((query if supplement else extra).model_dump_json(), encoding="utf8")
    addition.write_text(extra.model_dump_json(), encoding="utf8")
    args = ["plan", "--input", str(primary), "--offline", "--cache-dir", str(tmp_path)]
    if supplement:
        args.extend(["--supplement", str(addition)])
    for source in sorted(sources):
        args.extend(["--provider", source])
    result = CliRunner().invoke(app, [*args, "--output", str(out)])
    assert result.exit_code == 0
    public = extract(out.read_text("utf8"))
    assert public["requested_sources"] == sorted(sources)
    assert public["provider_status"]["fliggy.flight.out"]["status"] == "cached"
    assert bool(public["rerun_command"]) == (kind == "online")


@pytest.mark.parametrize("state", ["verified", "estimated", "unpriced", "zero"])
def test_direct_redraw_of_old_v2_prices(payload, state):
    raw = payload.model_dump()
    c = raw["combinations"][0]
    for key in list(c):
        if key.startswith("reference_") or key == "price_display_state":
            del c[key]
    c["balance_fen"] = None
    if state == "verified":
        c.update(group="pending", estimated_fen=0, total_fen=340000)
        c["charges"].pop()
    elif state == "unpriced":
        c.update(group="pending", total_fen=None, missing=["待核实"])
    elif state == "zero":
        c.update(group="complete", known_fen=0, estimated_fen=0, total_fen=0, charges=[])
        state = "unpriced"
    report = TripReportPayload.model_validate(raw)
    (item,) = extract(render(report))["combinations"]
    assert item["price_display_state"] == state
    assert item["balance_fen"] == {"verified": 60000, "estimated": 48000, "unpriced": None}[state]
    assert report.combinations[0].balance_fen is None
    if state == "unpriced":
        assert item["total_fen"] is None


@pytest.mark.parametrize(
    "tail,reason",
    [
        ("?shid=1234", "scope"),
        ("?shid=1234&cityName=上海&checkInDate=2027-01-08&checkOutDate=2027-01-10", "scope"),
        ("?shid=1234&cityName=成都&checkInDate=2027-01-07&checkOutDate=2027-01-10", "scope"),
        ("?shid=1234&signature=PRIVATE", "signature"),
        ("?shid=1234&redirect=https://evil.invalid/PRIVATE", "unsafe"),
        ("?shid=5678&cityName=成都&checkInDate=2027-01-08&checkOutDate=2027-01-10", "identity"),
    ],
)
def test_scoped_link_or_search(payload, tail, reason):
    from trip_copilot.providers.fliggy import inspect_link

    url = "https://hotel.fliggy.com/hotel_detail2.htm" + tail
    link, audit = inspect_link(url, store=1234, query=payload.query)
    assert link is None and audit.reason == reason
    assert audit.tier == "channel_entry"
    assert not any(
        raw in audit.model_dump_json()
        for raw in ("PRIVATE", "1234", "5678", "evil.invalid", "2027")
    )
    stay = flyai_stay(payload, {"shId": 1234}, url)
    payload.stays.append(stay)
    public = extract(render(payload))["stays"][-1]["quote"]
    assert (
        public["entry"]["tier"] == "channel_entry" and public["link"] == "https://www.fliggy.com/"
    )


def budget_page():
    sample = read_snapshot(FIXTURE, {})
    sample.query.bags_kg = [0, 0]
    sample.query.budget_fen = 323400
    sample.transfers.clear()
    for product in [*sample.transports, *sample.stays]:
        q = product.quote
        q.source, q.basis, q.tax_included, q.available = "fliggy", "lead", None, None
        q.amount_fen = 40000
    room = sample.stays[0]
    room.quote.unit, room.quote.amount_fen = "unknown", 29700
    for i, price in enumerate((45000, 180000)):
        other = room.model_copy(deep=True)
        other.hotel = f"备选分店{i}"
        other.quote.id, other.quote.amount_fen = f"s{i}", price
        sample.stays.append(other)
    return build_report(sample, datetime(2026, 12, 23, 10, tzinfo=CN))


@pytest.mark.skipif(not NODE or not os.getenv("CHROME_PATH"), reason="Requires offline Edge")
def test_budget_controls_clipboard_and_expiry(tmp_path):
    report = budget_page()
    for t in report.transports:
        t.quote.expires_at = datetime(2099, 1, 8, tzinfo=CN)
    page = tmp_path / "budget.html"
    page.write_text(render(report), encoding="utf8")
    program = r"""
const assert=require("node:assert/strict");
const {pathToFileURL}=require("node:url");
const {chromium}=require("playwright-core");
(async()=>{
const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,
  args:["--disable-background-networking","--disable-sync"]});
try {
for (const width of [1440,390]){
 const page=await browser.newPage({offline:true,permissions:["clipboard-read","clipboard-write"],
   viewport:{width,height:900},serviceWorkers:"block"});
 const errors=[];
 page.on("pageerror",e=>errors.push(e.message));
 page.on("console",m=>{if(m.type()==="error")errors.push(m.text())});
 page.on("request",r=>{if(!r.url().startsWith("file:"))errors.push("external")});
 await page.route(/^https?:/,r=>r.abort());
 await page.addInitScript(()=>{window.open=(...args)=>window.opened=args});
 await page.goto(pathToFileURL(process.argv[1]).href);
 const text=sel=>page.locator(sel).innerText(), attr=(sel,key)=>page.locator(sel).getAttribute("data-"+key);
 assert.deepEqual(errors,[]);
 assert.equal(await text("#total"),"¥3,234");
 assert.match(await text("#balance"),/余 ¥0/);
 assert.equal(await attr("#scatter","count"),"3");
 assert.equal(await attr("#current","id"),await attr("#recommendations .candidate:first-child","id"));
 for(const state of ["within","possible","over"])assert.equal(await text("[data-budget="+state+"] b"),"1");
 await page.locator("#lock-out").click();
 await page.selectOption("#stay","s0");
 assert.equal(await attr("#current","id"),"out1|back1|s0|");
 assert.equal(await text("#total"),"¥3,540");
 await page.selectOption("#scenario","low");
 assert.equal(await text("#total"),"¥2,290");
 assert.equal(await text("#within b"),"2");
 await page.click("#copy");
 const read=()=>page.evaluate(()=>navigator.clipboard.readText());
 assert.equal((await read()).replace(/\r\n/g,"\n"),await page.locator("#checklist").inputValue());
 assert.match(await read(),/低口径预计 ¥2,290/);
 await page.click("#links [data-search=out1]");
 assert.match(await read(),/TC101.*上海.*成都.*2027-01-08.*2 位成人/);
 assert.deepEqual(await page.evaluate(()=>window.opened),["https://www.fliggy.com/","_blank","noopener,noreferrer"]);
 await page.click("#links [data-search=s0]");
 assert.match(await read(),/备选分店0.*2027-01-08.*2027-01-10.*1 间/);
 await page.selectOption("#time-basis","door");
 assert.equal(await attr("#scatter","count"),"0");
 assert.ok(await page.locator("#recommendations .candidate").count());
 await page.check("#strict");
 assert.equal(await page.locator("#recommendations .candidate").count(),0);
 assert.equal(await page.isVisible("#total"),false);
 await page.click("#reset");
 assert.equal(await attr("#scatter","count"),"3");
 assert.equal(await page.isDisabled("#out"),true);
 assert.equal(await page.locator("#lock-out").getAttribute("aria-pressed"),"false");
 assert.equal(await text("#total"),"¥3,234");
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 await page.evaluate(()=>{Date.now=()=>Date.parse("2099-02-01");document.dispatchEvent(new Event("visibilitychange"))});
 assert.equal(await attr("#scatter","count"),"0");
 assert.match(await text("#fresh"),/过期/);
 assert.equal(await page.locator("#recommendations .candidate").count(),0);
 assert.deepEqual(errors,[]);
 await page.close();
}
} finally {await browser.close()}
})().catch(e=>{console.error(e.stack);process.exitCode=1});
"""
    subprocess.run([NODE, "-e", program, str(page)], check=True, timeout=120)


REVIEW_CASES = (
    "hotel",
    "free",
    "unknown",
    "mixed",
    "over",
    "expired",
    "tax",
    "bags",
    "missing",
    "refund-valid",
    "refund-conflict",
    "refund-unknown",
    "refund-package",
    "sources",
    "limited",
    "rate-stop",
    "offline",
    "original-estimate",
    "original-refund",
    "bound-rail-before",
    "bound-rail-equal",
    "bound-rail-after",
    "bound-flight-equal",
    "bound-flight-open",
    "bound-earliest",
)


def review_page(case):
    from trip_copilot.models import Bundle

    s = read_snapshot(FIXTURE, {})
    now = datetime(2026, 12, 23, 10, tzinfo=CN)
    for t in s.transfers:
        t.estimated = False
    room = s.stays[0]
    if case in ("free", "hotel", "unknown"):
        room.quote.amount_fen = 0
        if case != "hotel":
            for t in s.transports:
                t.quote.amount_fen = t.quote.baggage_fen = 0
            for transfer in s.transfers:
                transfer.amount_fen = 0
        if case == "unknown":
            s.transports[0].quote.basis = "lead"
    if case in ("mixed", "over"):
        s.query.budget_fen = 300000
        if case == "mixed":
            lead = s.transports[0].model_copy(deep=True)
            lead.quote.id, lead.quote.basis, lead.quote.amount_fen = "lead", "lead", 35000
            s.transports.append(lead)
    if case.startswith("refund-"):
        s.query.refundable_only = True
        room.cancellation_conflict = case == "refund-conflict"
        if case == "refund-unknown":
            room.refundable = None
        if case == "refund-package":
            room.separate = False
            s.bundles = [
                Bundle(
                    quote=room.quote.model_copy(update=dict(id="p", unit="group")),
                    out_id="out1",
                    back_id="back1",
                    stay_id="stay1",
                    stay_confirmed=True,
                )
            ]
    if case in ("expired", "tax"):
        s.query.bags_kg = [0, 0]
        s.query.budget_fen = 217000 if case == "tax" else 400000
        s.transfers.clear()
        for item in (*s.transports, room):
            q = item.quote
            q.basis, q.tax_included, q.available, q.amount_fen = "lead", None, None, 40000
        room.quote.amount_fen, room.quote.unit = 29700, "unknown"
        if case == "expired":
            room.quote.expires_at = datetime(2027, 1, 1, tzinfo=CN)
        else:
            room.quote.tax_included, room.quote.tax_fen = False, 2000
    if case in ("bags", "missing"):
        s.transfers.clear()
        if case == "missing":
            s.transports[1].quote.baggage_included = False
    if case.startswith("original-"):
        room.quote.amount_fen = 0
        s.transfers[0].estimated = True
        room.quote.expires_at = datetime(2027, 1, 1, tzinfo=CN)
        if case == "original-refund":
            s.query.refundable_only = True
            room.refundable = None
    if case.startswith("bound-"):
        s.query.back_window = "00:00-23:59"
        room.hold_until = None
        out, back = s.transports
        s.transfers[2].minutes = None
        if case.startswith("bound-rail"):
            out.mode = back.mode = "rail"
            out.seat = back.seat = "二等座"
            s.query.rail_buffer_min = 0
            s.transfers[1].minutes = 20
            back.depart_at = datetime(2027, 1, 10, 8, tzinfo=CN)
            delta = {"before": -1, "equal": 0, "after": 1}[case.split("-")[-1]]
            out.arrive_at = back.depart_at + timedelta(minutes=delta - 30)
        else:
            s.transfers[1].minutes = None
            out.arrive_at = datetime(2027, 1, 10, 2, 25, tzinfo=CN)
            back.depart_at = datetime(
                2027, 1, 10, 4, 55 if case == "bound-flight-equal" else 56, tzinfo=CN
            )
            if case == "bound-earliest":
                room.earliest = datetime(2027, 1, 10, 2, 56, tzinfo=CN)
    if case in ("sources", "limited", "rate-stop", "offline"):
        names = ["flight.out", "flight.back", "rail.out", "rail.back", "hotel"]
        s.provider_status = {
            "fliggy." + name: ProviderStatus(status="ok", calls=1) for name in names
        }
        for name in ("rollinggo", "tuniu", "amap"):
            s.provider_status[name] = ProviderStatus(status="disabled")
        if case == "limited":
            s.provider_status["fliggy.rail.back"].status = "limited"
        if case in ("rate-stop", "offline"):
            for index, name in enumerate(names):
                started = int(case == "rate-stop" and index == 0)
                s.provider_status["fliggy." + name] = ProviderStatus(
                    status="limited" if case == "rate-stop" else "cache_miss",
                    calls=started,
                    attempts=started,
                    reason="HTTP 429" if started else "未尝试",
                )
    return build_report(s, now)


@pytest.fixture(scope="module")
def review_dom(tmp_path_factory):
    folder = tmp_path_factory.mktemp("review")
    for case in REVIEW_CASES:
        (folder / f"{case}.html").write_text(render(review_page(case)), encoding="utf8")
    program = r"""
const fs=require("node:fs"),path=require("node:path"),{pathToFileURL}=require("node:url");
const {chromium}=require("playwright-core"),dir=process.argv[1];
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,
    args:["--disable-background-networking","--disable-sync","--no-first-run","--disable-gpu"]});
 const results={};
 try {
 for (const name of process.argv.slice(2)) {
   console.log("offline Edge",name);
   const page=await browser.newPage({offline:true, serviceWorkers:"block",
     permissions:["clipboard-read","clipboard-write"],viewport:{width:1440,height:900}});
   const errors=[], records=results[name]={errors};
   page.setDefaultTimeout(4000);
   page.on("pageerror",e=>errors.push(e.message));
   page.on("console",m=>{if(m.type()==="error")errors.push(m.text())});
   page.on("request",r=>{if(!r.url().startsWith("file:"))errors.push("external")});
   await page.route(/^https?:/,r=>r.abort());
   await page.addInitScript(()=>{
     Date.now=()=>Date.parse("2026-12-29T08:00:00Z");
     const ctx=CanvasRenderingContext2D.prototype, draw=ctx.fillText;
     window.stars=0;
     ctx.fillText=function(t,...args){if(t==="★")window.stars++;return draw.call(this,t,...args)};
   });
   await page.goto(pathToFileURL(path.join(dir,name+".html")).href);
   const snap=async (key,copy=false,shot=false)=>{
     const state=records[key]=await page.evaluate(()=>{
       const $=s=>document.querySelector(s), id=s=>$(s)?.dataset.id||"", txt=s=>$(s)?.innerText||"";
       const btn=$("#recommendations [data-select]");
       return {id:id("#current"),group:$("#current").dataset.group, rec:id("#recommendations .candidate"),
         tab:$("#tabs [aria-pressed=true]")?.dataset.group, chosen:id("#candidates .chosen"),
         stars:window.stars, chart:id("#scatter"),points:+$("#scatter").dataset.count,
         total:txt("#total"), balance:txt("#balance"), headline:txt("#headline"),
         summary:txt("#evidence")+" "+txt("#subtotal")+" "+txt("#assumptions"),
         bill:txt("#bill-sum"),charges:txt("#charges"),source:txt("#source-link"),
         sourceDetail:$("#source-link").title,risk:txt("#risk"),visible:!!$("#total").getClientRects().length,
         strict:$("#strict").checked,within:$("#within").getAttribute("aria-pressed"),
         possible:+txt("[data-budget=possible] b"), refund:$("#refundable").checked,
         locked:$("#lock-stay")?.getAttribute("aria-pressed"),
         action:btn?.innerText,enabled:!!btn&&!btn.disabled};
     });
     if(copy && await page.isVisible("#copy")){
        await page.click("#copy");
        await page.waitForFunction(async()=> (await navigator.clipboard.readText()).replace(/\r\n/g,"\n")===
          document.querySelector("#checklist").value);
        state.clip=await page.evaluate(()=>navigator.clipboard.readText());
     }
     if(shot)await page.screenshot({fullPage:true,path:path.join(dir,"review-"+name+"-"+key+".png")});
   };
   try {
     await snap("open",["expired","bags","missing","original-estimate"].includes(name),
        name.startsWith("bound-") || ["mixed","expired","sources","refund-conflict","tax","free",
          "original-estimate","rate-stop","offline"].includes(name));
     if(name.startsWith("original-")||name.startsWith("bound-")){
        await page.selectOption("#scenario","low");await snap("low");
        await page.check("#strict");await snap("strict",false,name==="original-estimate");
        if(name==="original-estimate"){
          await page.uncheck("#strict");
          await page.evaluate(()=>{Date.now=()=>Date.parse("2027-01-02");document.dispatchEvent(new Event("visibilitychange"))});
          await snap("after");
        }
     }
     if(["hotel","free","unknown","over"].includes(name)){
        await page.check("#strict");await snap("strict",name!=="over");
        if(name==="over"){
          await page.click("#within");await snap("empty",false,true);
          if(records.empty.enabled)await page.click("#recommendations [data-select]");
          await snap("restored",true,true);
        }
     }
     if(name==="mixed"){
        await page.click("#tabs [data-group=complete]");
        await page.evaluate(()=>{window.stars=0;document.dispatchEvent(new Event("visibilitychange"))});
        await snap("manual");await page.click("#reset");await snap("reset",false,true);
     }
     if(name==="tax"||name.startsWith("refund-")){
        await page.selectOption("#scenario","low");await snap("low",name==="tax");
        await page.click("#reset");await snap("reset");
        await page.selectOption("#filter-out","rail");
        if(await page.isVisible("#conflict button"))await page.click("#conflict button");
        await snap("cleared");
     }
     if(name==="expired"){
        await page.click("#lock-stay");
        await page.evaluate(()=>{Date.now=()=>Date.parse("2027-01-02");document.dispatchEvent(new Event("visibilitychange"))});
        await snap("after",true,true);
     }
   }catch(e){errors.push(e.message)}
   await page.close();
 }
 }finally{await browser.close()}
 fs.writeFileSync(path.join(dir,"review-dom.json"),JSON.stringify(results,null,2));
})().catch(e=>{console.error(e.stack);process.exitCode=1});
"""
    subprocess.run([NODE, "-e", program, str(folder), *REVIEW_CASES], timeout=150, check=True)
    return json.loads((folder / "review-dom.json").read_text(encoding="utf8"))


@pytest.mark.skipif(not NODE or not os.getenv("CHROME_PATH"), reason="Requires offline Edge")
@pytest.mark.parametrize("case", REVIEW_CASES)
def test_phase_a_review_dom(review_dom, case):
    r = review_dom[case]
    assert not r["errors"]
    first = r["open"]
    if case in ("hotel", "free"):
        price = "¥0" if case == "free" else "¥2,720"
        for state in [first, r["strict"]]:
            assert state["total"] == price and state["group"] == "complete"
            assert state["rec"] == state["chosen"] == state["id"] == state["chart"]
        assert price in r["strict"]["clip"] and "正价" not in r["strict"]["clip"]
    elif case == "unknown":
        assert not first["rec"] and not r["strict"]["rec"] and first["total"] != "¥0"
    elif case == "mixed":
        for state in [first, r["reset"]]:
            assert state["total"] == "¥2,920" and state["tab"] == "budget"
            assert (
                state["id"]
                == state["rec"]
                == state["chosen"]
                == state["chart"]
                == "lead|back1|stay1|"
            )
            assert state["points"] == 1 and state["stars"]
        assert r["manual"]["tab"] == "complete" and not r["manual"]["chart"]
    elif case == "over":
        empty, restored = r["empty"], r["restored"]
        assert empty["enabled"] and "选用" in empty["action"] and not empty["chosen"]
        assert restored["strict"] and restored["within"] == "false"
        assert restored["id"] == restored["rec"] == restored["chosen"] == empty["rec"]
        assert "¥3,520" in restored["bill"] and "¥3,520" in restored["clip"]
        assert "差 ¥520" in restored["balance"]
    elif case == "expired":
        assert first["points"] == 1 and first["rec"] and "¥3,234" in first["clip"]
        after = r["after"]
        assert after["locked"] == "true" and after["group"] == "expired"
        assert not after["rec"] and not after["points"] and after["id"] == first["id"]
        for text in (after["summary"], after["clip"], after["bill"]):
            assert "历史" in text and "¥3,234" in text and "参考小计 ¥3,234" not in text
        for text in (after["charges"], after["clip"]):
            assert "机建燃油预留" in text and "接驳" in text
    elif case.startswith("refund-"):
        for state in [first, r["low"], r["reset"], r["cleared"]]:
            assert bool(state["rec"]) == (case == "refund-valid")
            assert state["refund"] and state["points"] == int(case == "refund-valid")
    elif case == "tax":
        assert first["total"] == "¥3,274" and first["possible"] == 1
        assert r["low"]["total"] == "¥2,157" and "余 ¥13" in r["low"]["balance"]
        assert "住宿税费" in r["low"]["clip"] and "¥20" in r["low"]["clip"]
    elif case in ("bags", "missing"):
        for text in [first["summary"], first["clip"]]:
            if case == "bags":
                assert "托运费用未覆盖" not in text
            else:
                assert "返程票额外托运费用未覆盖" in text
        assert "去程票托运行李" in first["clip"] and "¥100" in first["clip"]
    elif case.startswith("bound-"):
        feasible = case in ("bound-rail-before", "bound-flight-open")
        for state in (first, r["low"]):
            assert bool(state["rec"]) == feasible and state["points"] == int(feasible)
            if feasible:
                assert state["rec"] == state["id"] == state["chart"]
            else:
                reason = (
                    "最早入住时间不早于返程动身时间"
                    if case == "bound-earliest"
                    else "去程抵达与返程出发时间冲突"
                )
                assert state["group"] == "excluded" and reason in state["risk"]
        assert not r["strict"]["rec"] and not r["strict"]["points"]
    elif case.startswith("original-"):
        assert not r["strict"]["rec"] and not r["strict"]["points"] and not r["strict"]["visible"]
        for state in (first, r["low"]):
            if case == "original-refund":
                assert state["refund"] and not state["rec"] and not state["points"]
            else:
                assert state["total"] == "¥2,720" and state["group"] == "estimated"
                assert state["rec"] == state["id"] == state["chart"] == "out1|back1|stay1|"
                assert "预计总额 ¥2,720" in state["bill"] and "正价" not in state["risk"]
        if case == "original-estimate":
            assert "预计总额 ¥2,720" in first["clip"] and "正价" not in first["clip"]
            assert (
                r["after"]["group"] == "expired"
                and not r["after"]["rec"]
                and not r["after"]["points"]
            )
    else:
        degraded = {"sources": 0, "limited": 1, "rate-stop": 5, "offline": 5}[case]
        assert "已启用 5" in first["source"] and "未启用 3" in first["source"]
        assert f"受限 {degraded}" in first["source"] and "已查" not in first["source"]
        if case in ("rate-stop", "offline"):
            starts = int(case == "rate-stop")
            assert first["sourceDetail"].count("尝试 1 次，实际启动飞猪 CLI 1 次") == starts
            assert first["sourceDetail"].count("尝试 0 次，实际启动飞猪 CLI 0 次") == 5 - starts
