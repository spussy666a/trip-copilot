"""CLI boundaries, offline zero calls and shareable output."""

import asyncio
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from trip_copilot.cli import app
from trip_copilot.inputs import read_snapshot
from trip_copilot.pipeline import generate
from trip_copilot.providers.amap import collect_routes, validate_routes

SAMPLE = Path("tests/fixtures/sha-ctu-weekend.json")


def snapshot():
    return read_snapshot(SAMPLE, {})


def test_unknown_version_and_zero_calls(monkeypatch, tmp_path):
    f = tmp_path / "unknown.json"
    f.write_text('{"schema_version": 99}', encoding="utf8")
    before = f.read_bytes()
    result = CliRunner().invoke(app, ["plan", "--input", str(f), "--provider", "tuniu"])
    assert result.exit_code == 2 and "schema_version" in result.output
    assert f.read_bytes() == before


def test_key_probe_is_explicit_and_never_uses_oauth(monkeypatch, tmp_path):
    from trip_copilot import pipeline

    seen = []

    def unavailable(name):
        seen.append(name)
        return None

    def forbidden(*a, **kw):
        pytest.fail("unexpected network")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(pipeline, "secret", unavailable)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "synthetic-oauth")
    args = ["probe", "--provider", "tuniu", "--depart", "2099-01-08"]
    runner = CliRunner()
    for invalid in (["--mock"], ["--offline"], ["--return", "2099-01-09"], ["--provider", "12306"]):
        assert runner.invoke(app, args + invalid).exit_code == 2
    assert not seen
    result = runner.invoke(app, args)
    assert result.exit_code == 3 and "调用 0 次" in result.output
    assert seen == ["TUNIU_API_KEY"] and not Path(".trip-copilot").exists()
    monkeypatch.delenv("TUNIU_ACCESS_TOKEN")
    monkeypatch.setenv("TUNIU_API_KEY", "synthetic-key")
    monkeypatch.setattr(pipeline, "secret", forbidden)
    plan = [
        "plan",
        "--from",
        "上海",
        "--to",
        "成都",
        "--depart",
        "2099-01-08",
        "--return",
        "2099-01-09",
        "--provider",
        "tuniu",
    ]
    for flags in ([], ["--offline"]):
        assert runner.invoke(app, plan + flags).exit_code == 3
    assert runner.invoke(app, ["plan", "--mock"]).exit_code == 0
    assert not Path(".trip-copilot").exists()


def test_compatible_evidence_without_starting_vendor_tools(tmp_path):
    primary = snapshot()
    ticket = primary.transports.pop()
    ticket.mode, ticket.seat, ticket.quote.source = "rail", "二等座", "铁路手填"
    addon = type(primary)(query=primary.query, demo=True, transports=[ticket])
    first, other = tmp_path / "base.json", tmp_path / "addon.json"
    first.write_text(primary.model_dump_json(), encoding="utf8")
    other.write_text(addon.model_dump_json(), encoding="utf8")
    output = tmp_path / "full.html"
    args = ["plan", "--offline", "--input", str(first), "--supplement", str(other)]
    assert CliRunner().invoke(app, args + ["--output", str(output)]).exit_code == 0
    assert "铁路手填" in output.read_text(encoding="utf8")
    assert CliRunner().invoke(app, args + ["--supplement", str(other)]).exit_code == 2
    addon.query.destination = "杭州"
    other.write_text(addon.model_dump_json(), encoding="utf8")
    assert CliRunner().invoke(app, args).exit_code == 2
    assert (
        CliRunner().invoke(app, ["plan", "--input", str(first), "--provider", "12306"]).exit_code
        == 2
    )


def test_bad_routes():
    s = snapshot()
    with pytest.raises(ValueError):
        validate_routes(b'[{"origin":[1,20],"destination":[100,30],"slot":"out_end"}]', s)


async def test_amap_mock_transport(monkeypatch):
    s = snapshot()
    s.transfers = []
    routes = validate_routes(b'[{"origin":[121,31],"destination":[120,30],"slot":"out_start"}]', s)
    monkeypatch.setenv("TRIP_AMAP_KEY", "test-only")

    def drive(req):
        assert req.url.path == "/v5/direction/driving" and req.method == "GET"
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {"taxi_cost": "32.40", "paths": [{"cost": {"duration": "421"}}]},
            },
        )

    await collect_routes(s, routes, transport=httpx.MockTransport(drive))
    assert s.transfers[0].minutes == 8 and s.transfers[0].amount_fen == 3240
    assert s.transfers[0].unit == "car" and s.transfers[0].estimated


async def test_saved_offer_does_not_require_reconnecting(tmp_path, monkeypatch):
    from datetime import datetime

    from trip_copilot.models import CN

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 23, 12, tzinfo=tz)

    monkeypatch.setattr("trip_copilot.pipeline.datetime", Frozen)
    s = snapshot()
    s.demo = False
    for item in [*s.transports, *s.stays]:
        item.quote.observed_at = Frozen.now(CN)
        item.quote.source = "fliggy"
    report = await generate(s, enabled=set(), offline=True, cache_dir=tmp_path)
    assert report.recommended_ids
    assert all(p.calls == 0 for p in report.provider_status.values())


async def test_unconfigured_and_failure(monkeypatch, tmp_path):
    from trip_copilot import providers

    s = snapshot()
    s.demo = False

    async def slow(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(providers, "collect", slow)
    result = await generate(s, enabled={"fliggy"}, offline=False, cache_dir=tmp_path, timeout=0.01)
    assert result.provider_status["providers"].status == "timeout"
    assert result.combinations[0].known_fen == 340000


async def test_open_result_and_share_only(monkeypatch, tmp_path):
    from trip_copilot.report import render

    s = snapshot()
    s.query.start_location = "HOME_PRIVATE_TOKEN"
    s.stays[0].location = "PRIVATE_COORDINATES"
    s.transports[0].quote.notes = "PRIVATE_NOTES"
    s.transports[0].quote.link = "https://www.12306.cn/order?token=ORDER_SECRET"
    s.stays[0].room = "</script><script>bad()</script>"
    p = await generate(s, enabled=set(), offline=True, cache_dir=tmp_path)
    html = render(p)
    for marker in [
        "HOME_PRIVATE_TOKEN",
        "PRIVATE_COORDINATES",
        "PRIVATE_NOTES",
        "ORDER_SECRET",
        "<script>bad()",
    ]:
        assert marker not in html
    assert "window.__TRIP_DATA__" in html
    assert type(p).model_validate_json(p.model_dump_json()) == p


def test_zero_call_empty_diagnostic(tmp_path, monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("unexpected network")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    f = tmp_path / "none.html"
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "--from",
            "上海",
            "--to",
            "成都",
            "--depart",
            "2027-01-08",
            "--return",
            "2027-01-10",
            "--output",
            str(f),
            "--offline",
        ],
    )
    assert result.exit_code == 3 and f.exists(), result.output
    assert "没有交通候选" in f.read_text(encoding="utf8")
    old = f.read_bytes()
    assert CliRunner().invoke(app, ["plan", "--mock", "--output", str(f)]).exit_code == 1
    assert old == f.read_bytes()


def test_no_llm_still_queries(monkeypatch, tmp_path):
    from trip_copilot import providers

    calls = []

    async def stub(s, **kwargs):
        calls.append(kwargs["enabled"])
        return s

    monkeypatch.setattr(providers, "collect", stub)
    args = [
        "plan",
        "--from",
        "上海",
        "--to",
        "成都",
        "--depart",
        "2027-01-08",
        "--return",
        "2027-01-10",
        "--provider",
        "fliggy",
        "--no-llm",
        "--output",
        str(tmp_path / "no.html"),
    ]
    assert CliRunner().invoke(app, args + ["--out-window", "25:00-26:11"]).exit_code == 2
    assert not calls
    assert CliRunner().invoke(app, args).exit_code == 3
    assert calls == [{"fliggy"}]


@pytest.mark.parametrize(
    "flags",
    [
        ["--offline"],
        ["--depart", "2001-01-01"],
        ["--long-fuel", "9xx"],
        ["--transfer-reserve", "-5"],
    ],
)
def test_require_key_invalid_plan_is_side_effect_free(monkeypatch, tmp_path, flags):
    from trip_copilot import providers

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid input must not reach credential access")

    monkeypatch.setattr(providers, "flyai_access", forbidden)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "--from",
            "上海",
            "--to",
            "成都",
            "--depart",
            "2099-01-08",
            "--return",
            "2099-01-10",
            "--provider",
            "fliggy",
            "--require-key",
            *flags,
        ],
    )
    assert result.exit_code == 2 and not list(tmp_path.iterdir())


def test_adjustable_reserves_do_not_create_verified_price(tmp_path):
    import json
    import re

    sample = snapshot()
    sample.transfers.clear()
    sample.query.bags_kg = [0, 0]
    for offer in sample.transports:
        offer.quote.tax_included = None
        offer.quote.available = None
        offer.quote.basis = "lead"
    path = tmp_path / "inputs.json"
    path.write_text(sample.model_dump_json(), encoding="utf8")
    output = tmp_path / "plan.html"
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "--input",
            str(path),
            "--offline",
            "--fund",
            "55.01",
            "--flight-km",
            "800",
            "--short-fuel",
            "88.02",
            "--transfer-reserve",
            "135.17",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0
    html = output.read_text(encoding="utf8")
    data = json.loads(re.search(r'id="trip-data">(.*?)</script>', html, re.S)[1])
    (c,) = data["combinations"]
    assert c["total_fen"] is None
    assert c["budget"]["main_fen"] == 250000 + 80000 + 4 * 14303 + 13517
    assert c["budget"]["low_fen"] == 250000 + 80000 + 13517
