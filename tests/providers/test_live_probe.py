"""Offline contracts only. Never consult real credentials, tools or transports."""

import asyncio
import base64
import html
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import date
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
import typer
from typer.testing import CliRunner

from trip_copilot import cli, config, pipeline
from trip_copilot.cache import Cache, digest
from trip_copilot.cli import app
from trip_copilot.models import ProviderStatus, Snapshot
from trip_copilot.providers import fliggy, mcp
from trip_copilot.report import render

DAY = date(2099, 1, 8)
KEY = "fixture-key-only"
TOKEN = "fixture-oauth-only"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(os, "environ", {"USERPROFILE": str(tmp_path)})
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setitem(sys.modules, "winreg", None)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected transport or credential access")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(fliggy, "installed", forbidden)
    monkeypatch.setattr(mcp.Client, "call", forbidden)
    return forbidden


@pytest.mark.parametrize(
    "name", ["TUNIU_API_KEY", "TUNIU_ACCESS_TOKEN", "ROLLINGGO_API_KEY", "TRIP_AMAP_KEY"]
)
def test_live_secret_precedence(name, isolated, tmp_path, monkeypatch):
    # pytest's own temporary directory can be inside a checkout.
    monkeypatch.setattr(config, "_in_checkout", lambda _: False)
    calls = []
    registry = {}

    def open_key(root, key):
        assert root == "HKCU" and key == "Environment"
        return nullcontext("read-only")

    def query(handle, requested):
        assert handle == "read-only" and requested == name
        calls.append(requested)
        if requested not in registry:
            raise FileNotFoundError
        return registry[name], 1

    winreg = SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        REG_SZ=1,
        REG_EXPAND_SZ=2,
        OpenKey=open_key,
        QueryValueEx=query,
        EnumValue=isolated,
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    assert config.secret(name) is None
    path = tmp_path / ".trip-copilot/secrets.env"
    path.parent.mkdir()
    path.write_text(f"# comment\nOTHER=ignore\n{name}=from=file\n", encoding="utf-8-sig")
    assert config.secret(name) == "from=file"
    path.write_text(f"{name}=$(echo literal)\n", encoding="utf8")
    assert config.secret(name) == "$(echo literal)"
    registry[name] = " registry "
    assert config.secret(name) == "registry"
    registry[name] = "new"
    assert config.secret(name) == "new"
    monkeypatch.setenv(name, "process")
    assert config.secret(name) == "process"
    assert calls == [name] * 5
    monkeypatch.setenv(name, " ")
    winreg.QueryValueEx = lambda *_: (_ for _ in ()).throw(PermissionError())
    assert config.secret(name) == "$(echo literal)"
    path.write_bytes(b"\xff")
    assert config.secret(name) is None
    with pytest.raises(ValueError):
        config.secret("UNRELATED")


def test_file_is_external_and_key_specific(tmp_path, monkeypatch, isolated):
    (tmp_path / ".git").touch()
    path = tmp_path / ".trip-copilot/secrets.env"
    path.parent.mkdir()
    path.write_text("TUNIU_API_KEY=checkout", encoding="utf8")
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setitem(
        sys.modules, "winreg", SimpleNamespace(OpenKey=isolated, HKEY_CURRENT_USER=0)
    )
    monkeypatch.setattr(Path, "open", isolated)
    assert config.secret("TUNIU_API_KEY") is None
    monkeypatch.setenv("USERPROFILE", ".")
    assert config.secret("TUNIU_API_KEY") is None


FLY = "FLYAI_API_KEY"
FLY_ARGS = [
    "probe",
    "--provider",
    "fliggy",
    "--require-key",
    "--depart",
    str(DAY),
    "--checkin",
    str(DAY),
    "--checkout",
    "2099-01-10",
    "--output",
    "probe.html",
]


def test_flyai_hot_read_without_trimming(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_in_checkout", lambda _: False)
    file = tmp_path / ".trip-copilot/secrets.env"
    file.parent.mkdir()
    registry = {}

    def query(_, name):
        assert name == FLY
        return registry.get(name, ""), 1

    monkeypatch.setitem(
        sys.modules,
        "winreg",
        SimpleNamespace(
            HKEY_CURRENT_USER=0,
            REG_SZ=1,
            REG_EXPAND_SZ=2,
            OpenKey=lambda *args: nullcontext(),
            QueryValueEx=query,
        ),
    )
    assert config.secret(FLY) is None
    file.write_text(f"{FLY}=file-one\n", encoding="utf-8-sig")
    assert config.secret(FLY) == "file-one"
    for bad in (b"file-two ", b"bad\rvalue", b"\xff", b"bad\nvalue", b""):
        file.write_bytes(FLY.encode() + b"=" + bad + b"\r\n")
        with pytest.raises(config.InvalidFlyAIKey):
            config.secret(FLY)
    registry[FLY] = "registry-one"
    assert config.secret(FLY) == "registry-one"
    registry[FLY] = "registry-two"
    monkeypatch.setenv(FLY, "")
    assert config.secret(FLY) == "registry-two"
    registry[FLY] = " registry-two"
    with pytest.raises(config.InvalidFlyAIKey):
        config.secret(FLY)
    monkeypatch.setenv(FLY, KEY)
    assert config.secret(FLY) == KEY
    monkeypatch.setenv(FLY, TOKEN)
    assert config.secret(FLY) == TOKEN


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "  ",
        " bad",
        "bad ",
        "bad value",
        "bad\n",
        "\rbad",
        "a\tb",
        "a\x7fb",
        "\x00no",
        "键",
        "bad\u00a0",
    ],
)
def test_flyai_rejected_before_preflight(monkeypatch, bad, isolated):
    monkeypatch.setattr(fliggy, "check_node_runtime", isolated)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", isolated)
    if bad is not None:
        monkeypatch.setenv(FLY, bad)
    result = CliRunner().invoke(app, FLY_ARGS)
    assert result.exit_code == (3 if bad is None else 1)
    assert "调用 0 次" in result.output
    assert ("未检测到" if bad is None else "格式无效") in result.output
    assert not Path(".cache").exists() and not Path(".trip-copilot").exists()


def fly_reply(tool):
    if tool == "search-hotel":
        item = {
            "name": "样例酒店",
            "shId": 1234,
            "price": "¥297",
            "detailUrl": "https://hotel.fliggy.com/hotel_detail2.htm?shid=1234",
        }
    else:
        rail = tool == "search-train"
        seg = {
            "marketingTransportNo": "G706" if rail else "MU5419",
            "seatClassName": "二等座" if rail else "经济舱",
            "depStationName": "上海",
            "arrStationName": "成都",
            "depDateTime": f"{DAY} 08:00",
            "arrDateTime": f"{DAY} 15:00",
            "quantity": None if rail else "1",
        }
        item = {
            "price" if rail else "ticketPrice": "957.00" if rail else "400.00",
            "journeys": [{"journeyType": "直达", "segments": [seg]}],
            "jumpUrl": "https://sjipiao.fliggy.com/" if not rail else "https://evil.invalid/",
        }
    return {"status": 0, "data": {"itemList": [item]}}


def fake_flyai_process(monkeypatch, reply):
    calls = []
    busy = False
    monkeypatch.setenv(FLY, KEY)
    monkeypatch.setenv("TUNIU_API_KEY", TOKEN)
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    monkeypatch.setattr(
        fliggy,
        "installed",
        lambda *, access, probe=False: fliggy.CLI("node", "local.cjs", access=access),
    )

    async def launch(node, entry, tool, *args, **kwargs):
        nonlocal busy
        assert not busy
        busy = True
        env = kwargs["env"]
        assert env[FLY] == KEY and TOKEN not in str(env)
        assert KEY not in str((node, entry, tool, args))
        assert Path(env["HOME"]).is_dir() and env["HOME"] == env["USERPROFILE"]
        assert env["HOME"] != os.environ["USERPROFILE"]
        calls.append((tool, dict(zip(args[::2], args[1::2], strict=True))))
        result = reply(tool)
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(json.dumps(result).encode())
        stderr.feed_data(b"x" * 4090 + KEY.encode())
        stdout.feed_eof()
        stderr.feed_eof()

        async def wait():
            nonlocal busy
            await asyncio.sleep(0)
            busy = False
            return 0

        return SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    return calls


def test_flyai_serial_prices_and_safe_output(monkeypatch, isolated):
    monkeypatch.setattr(Cache, "batch", isolated)
    monkeypatch.setattr(Cache, "read", isolated)
    monkeypatch.setattr(Cache, "queue", isolated)
    encoded = "%66ixture%2Dkey-only"

    def reply(tool):
        data = fly_reply(tool)
        data["message"] = KEY
        item = data["data"]["itemList"][0]
        if tool == "search-flight":
            item["journeys"][0]["segments"][0]["seatClassName"] = encoded
        if tool == "search-train":
            item["jumpUrl"] = "https://www.fliggy.com/?tracking=" + KEY
        return data

    calls = fake_flyai_process(monkeypatch, reply)
    result = CliRunner().invoke(app, FLY_ARGS)
    assert result.exit_code == 0, result.output
    assert [t for t, _ in calls] == ["search-flight", "search-train", "search-hotel"]
    for _, args in calls[:2]:
        assert args["--dep-date"] == str(DAY) and args["--journey-type"] == "1"
        assert (args["--origin"], args["--destination"]) == ("上海", "成都")
    assert calls[-1][1] == {
        "--dest-name": "成都",
        "--check-in-date": str(DAY),
        "--check-out-date": "2099-01-10",
    }
    html = Path("probe.html").read_text(encoding="utf8")
    assert all(v not in html + result.output for v in (KEY, TOKEN, encoded, "¥0"))
    assert result.output.count("调用 1") == result.output.count("返回 1") == 3
    for v in ("400.00 CNY", "957.00 CNY", "297.00 CNY", "房型、税费、可订库存", "未查返程"):
        assert v in html
    assert "594.00 CNY" not in html and html.count('"total_fen":null') == 2
    assert html.count('"price_display_state":"reference_only"') == 2
    assert "https://hotel.fliggy.com/hotel_detail2.htm?shid=1234" not in html
    assert "https://sjipiao.fliggy.com/" in html and "https://www.fliggy.com/" in html
    assert '"reference_quantity":1' in html and '"reference_quantity":null' in html


@pytest.mark.parametrize("fail_at", ["search-flight", "search-train"])
@pytest.mark.parametrize("error", [401, 403, 429, "http", "timeout", "exception"])
async def test_flyai_denial_stops_serial_probe(monkeypatch, fail_at, error):
    def reply(tool):
        if tool != fail_at:
            return fly_reply(tool)
        if error == "timeout":
            raise TimeoutError(KEY)
        if error == "exception":
            raise RuntimeError("%66ixture%252Dkey-only")
        if error == "http":
            return {"status": -1, "message": "HTTP 403 Forbidden"}
        return {"status": 0, "data": {"errorCode": error, "itemList": []}}

    calls = fake_flyai_process(monkeypatch, reply)
    report = await pipeline.probe(
        "fliggy", DAY, require_key=True, checkin=DAY, checkout=date(2099, 1, 10)
    )
    assert len(calls) == (1 if fail_at == "search-flight" else 2)
    last = list(report.provider_status.values())[-1]
    assert last.status == {429: "limited", "timeout": "timeout", "exception": "error"}.get(
        error, "unauthorized"
    )
    assert KEY not in report.model_dump_json() + render(report)
    assert "ixture%252Dkey" not in report.model_dump_json() + render(report)


async def test_flyai_exception_reason_is_not_exported(monkeypatch):
    monkeypatch.setenv(FLY, KEY)

    async def fail(*args):
        raise fliggy.QueryFailure("%66ixture%252Dkey-only " + KEY)

    monkeypatch.setattr(fliggy, "installed", lambda **_: fail)
    report = await pipeline.probe("fliggy", DAY, require_key=True)
    assert "诊断已隐去" in report.provider_status["fliggy.flight.out"].reason
    for value in (KEY, "%66ixture%252Dkey-only"):
        assert value not in report.model_dump_json() + render(report)


@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize(
    "fields,message,expected",
    [
        ({"errorCode": 503}, "", "error"),
        ({"errorCode": "503"}, "HTTP 429", "error"),
        ({"errorCode": 401}, "HTTP 429", "unauthorized"),
        ({"error": {"statusCode": 403}}, "HTTP 429", "unauthorized"),
        ({"httpStatusCode": 429}, "HTTP 401", "limited"),
        ({"success": False}, "", "error"),
        ({}, "HTTP 429请求过于频繁", "limited"),
        ({}, "HTTP 401未授权", "unauthorized"),
        ({}, "HTTP 403禁止访问", "unauthorized"),
        ({}, "上游HTTP status 429请稍候", "limited"),
    ],
    ids=[
        "503",
        "503-first",
        "401-first",
        "403-nested",
        "429-first",
        "false",
        "http429",
        "http401",
        "http403",
        "http-status",
    ],
)
def test_flyai_h1_stop_on_failure(monkeypatch, at, fields, message, expected):
    order = ["search-flight", "search-train", "search-hotel"]

    def reply(tool):
        data = fly_reply(tool)
        if tool == order[at]:
            data["message"] = message
            data["data"].update(fields)
        return data

    calls = fake_flyai_process(monkeypatch, reply)
    result = CliRunner().invoke(app, FLY_ARGS)
    assert [tool for tool, _ in calls] == order[: at + 1]
    assert result.exit_code == 1 and f" · {expected} · 调用 1" in result.output
    assert "fliggy.hotel" not in result.output
    assert ("ticketPrice 400.00" in result.output) == bool(at)


@pytest.mark.parametrize(
    "message", ["429.00 CNY", "¥429", "price 429", "429 条", "HTTP 429.00", "HTTP 4290"]
)
def test_flyai_h1_prices_are_not_denials(monkeypatch, message):
    def reply(tool):
        data = fly_reply(tool)
        data["message"] = message
        data["data"].update(count=429, price=403, requestId=401)
        return data

    calls = fake_flyai_process(monkeypatch, reply)
    result = CliRunner().invoke(app, FLY_ARGS)
    assert [tool for tool, _ in calls] == ["search-flight", "search-train", "search-hotel"]
    assert result.exit_code == 0 and result.output.count(" · ok · ") == 3


def test_flyai_h1_failed_empty_page_is_not_success(monkeypatch):
    calls = []

    async def reply(tool, args):
        calls.append(tool)
        if tool == "search-train":
            return {"status": 0, "data": {"errorCode": 503, "itemList": []}}
        return fly_reply(tool)

    monkeypatch.setenv(FLY, KEY)
    monkeypatch.setattr(fliggy, "installed", lambda **_: reply)
    result = CliRunner().invoke(app, FLY_ARGS)
    assert calls == ["search-flight", "search-train"]
    assert result.exit_code == 1 and "fliggy.rail.out · error" in result.output


def flyai_export(html):
    return json.loads(html.split('id="trip-data">', 1)[1].split("</script>", 1)[0])


@pytest.mark.parametrize("at", ["flight", "rail"])
@pytest.mark.parametrize(
    "status,message,expected",
    [
        (0, "HTTP 429. Too Many Requests", "limited"),
        (0, "HTTP status code: 403 Forbidden", "unauthorized"),
        (0, "HTTP: 401 Unauthorized", "unauthorized"),
        (0, "HTTP=429", "limited"),
        (0, "HTTP status=403", "unauthorized"),
        (0, "HTTP 429请求过于频繁", "limited"),
        (-1, "请求过于频繁", "limited"),
        (-1, "认证失败", "unauthorized"),
        (0, "请求过于频繁", "ok"),
        (0, "认证失败", "ok"),
    ],
)
def test_flyai_final_denial(monkeypatch, at, status, message, expected):
    tools = ["search-flight", "search-train", "search-hotel"]
    index = int(at == "rail")

    def reply(tool):
        data = fly_reply(tool)
        if tool == tools[index]:
            data.update(status=status, message=message)
        return data

    calls = fake_flyai_process(monkeypatch, reply)
    result = CliRunner().invoke(app, FLY_ARGS)
    exported = flyai_export(Path("probe.html").read_text(encoding="utf8"))
    observed = exported["provider_status"][f"fliggy.{at}.out"]
    actual = [tool for tool, _ in calls]
    kept = [t["code"] for t in exported["transports"]]
    retry = bool(observed.get("retry_at"))
    print(actual, result.exit_code, observed["status"], "retry", retry, "retained", kept)
    failed = expected != "ok"
    assert actual == (tools[: index + 1] if failed else tools)
    assert result.exit_code == int(failed) and observed["status"] == expected
    assert f" · {expected} · 调用 1" in result.output and retry == (expected == "limited")
    assert kept == (["MU5419"][:index] if failed else ["MU5419", "G706"])
    assert len(exported["stays"]) == int(not failed)


@pytest.mark.parametrize(
    "rows",
    [
        [(1111, 1211, 450), (2222, 2322, 299)],
        [(1111, 1211, 450), (1111, 2322, 450)],
        [(1111, 1211, 450)] * 2,
    ],
    ids=["conflicts", "same-price", "duplicate"],
)
async def test_flyai_final_hotel_merge(monkeypatch, rows):
    async def run(ordered):
        def reply(tool):
            data = fly_reply(tool)
            if tool == "search-hotel":
                data["data"]["itemList"] = [
                    {
                        "name": "样例酒店",
                        "shId": store,
                        "hotelId": other,
                        "price": f"¥{price}",
                        "detailUrl": f"https://hotel.fliggy.com/hotel_detail2.htm?shid={store}",
                    }
                    for store, other, price in ordered
                ]
            return data

        calls = fake_flyai_process(monkeypatch, reply)
        report = await pipeline.probe(
            "fliggy", DAY, require_key=True, checkin=DAY, checkout=date(2099, 1, 10)
        )
        assert [tool for tool, _ in calls] == ["search-flight", "search-train", "search-hotel"]
        assert all(stay.property_key is None and not stay.quote.link for stay in report.stays)
        quotes = [item["quote"] for item in flyai_export(render(report))["stays"]]
        assert all(q["entry"]["tier"] == "channel_entry" for q in quotes)
        assert all(q["link"] == "https://www.fliggy.com/" for q in quotes)
        prices = {s.quote.id: s.quote.amount_fen for s in report.stays}
        public = {q["id"]: q["reference"] for q in quotes}
        print(ordered, prices, public, "channel_entry", len(quotes))
        assert len(public) == len(report.stays) == len(quotes) == len(prices)
        return prices, public

    forward = await run(rows)
    reverse = await run(rows[::-1])
    expected = sorted(price for _, _, price in set(rows))
    assert forward == reverse
    assert sorted(forward[0].values()) == [price * 100 for price in expected]
    assert sorted(forward[1].values()) == [f"{price}.00 CNY" for price in expected]


@pytest.mark.parametrize("case", ["historical", "cached", "invalid"])
def test_flyai_m2_plan_uses_only_current_credential_failure(monkeypatch, isolated, case):
    sample = Path(__file__).parents[1] / "fixtures/sha-ctu-weekend.json"
    snapshot = Snapshot.model_validate_json(sample.read_bytes())
    snapshot.demo = False
    snapshot.provider_status["fliggy"] = ProviderStatus(
        status="unauthorized", reason="historic-diagnostic"
    )
    Path("old.json").write_text(snapshot.model_dump_json(), encoding="utf8")
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", opened.append)
    monkeypatch.setattr(fliggy, "check_node_runtime", isolated)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", isolated)
    args = ["plan", "--input", "old.json", "--output", "plan.html", "--open"]
    if case != "historical":
        args.extend(["--provider", "fliggy.hotel"])
    if case == "cached":

        async def hotel(tool, args):
            assert tool == "search-hotel"
            return fly_reply(tool)

        monkeypatch.setenv(FLY, KEY)
        monkeypatch.setattr(fliggy, "installed", lambda **_: hotel)
        asyncio.run(
            pipeline.generate(
                snapshot, enabled={"fliggy.hotel"}, offline=False, cache_dir=config.DEFAULT_CACHE
            )
        )
        monkeypatch.setattr(fliggy, "installed", isolated)
    if case == "invalid":
        monkeypatch.setenv(FLY, " invalid-value")
    else:
        args.append("--offline")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == (1 if case == "invalid" else 0)
    assert "historic-diagnostic" not in result.output and "invalid-value" not in result.output
    if case == "invalid":
        assert not opened and result.stderr.strip() == "FLYAI_API_KEY 格式无效，调用 0 次"
    else:
        assert opened == [Path("plan.html").resolve().as_uri()]
        html = Path("plan.html").read_text(encoding="utf8")
        assert "historic-diagnostic" in html
        if case == "cached":
            assert '"fliggy.hotel":{"status":"cached"' in html


@pytest.mark.parametrize(
    "options",
    [
        ["--checkin", str(DAY)],
        ["--checkout", "2099-01-10"],
        ["--checkin", str(DAY), "--checkout", str(DAY)],
        ["--checkin", "2099-01-07", "--checkout", "2099-01-10"],
    ],
)
def test_flyai_bad_dates_have_no_side_effects(monkeypatch, isolated, options):
    monkeypatch.setattr(pipeline, "secret", isolated)
    result = CliRunner().invoke(app, FLY_ARGS[:6] + options)
    assert result.exit_code == 2 and not Path("outputs").exists()


@pytest.mark.parametrize("failure", [False, True])
def test_flyai_command_is_one_way_and_credential_free(monkeypatch, isolated, failure):
    calls = []
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    monkeypatch.setattr(fliggy, "installed", lambda **_: fliggy.CLI("node", "local.cjs"))
    monkeypatch.setenv("TUNIU_API_KEY", KEY)
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", TOKEN)

    async def launch(node, entry, tool, *params, **kwargs):
        assert "FLYAI_API_KEY" not in kwargs["env"]
        assert KEY not in str(kwargs) and TOKEN not in str(kwargs)
        args = dict(zip(params[::2], params[1::2], strict=True))
        assert args == {
            "--origin": "上海",
            "--destination": "成都",
            "--dep-date": str(DAY),
            "--journey-type": "1",
            "--dep-hour-start": "00",
            "--dep-hour-end": "23",
        }
        calls.append(tool)
        train = tool == "search-train"
        segment = {
            "depStationName": "虹桥",
            "arrStationName": "天府",
            "depDateTime": f"{DAY} 07:10",
            "arrDateTime": f"{DAY} 14:50",
            "seatClassName": "二等座" if train else "经济舱",
            "quantity": 4,
        }
        items = [
            {
                "ticketPrice": "7xx" if train else 580,
                "journeys": [
                    {"journeyType": "直达", "segments": [segment | {"marketingTransportNo": code}]}
                ],
            }
            for code in (["D9", "G55"] if train else ["TC1234"])
        ]
        data = {"status": 0, "data": {"itemList": items, "hasMore": True}}
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(json.dumps(data).encode())
        stderr.feed_data(KEY.encode())
        stdout.feed_eof()
        stderr.feed_eof()
        return SimpleNamespace(
            stdout=stdout, stderr=stderr, wait=lambda: asyncio.sleep(0, result=int(failure))
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    result = CliRunner().invoke(
        app, ["probe", "--provider", "fliggy", "--depart", str(DAY), "--output", "fly.html"]
    )
    assert result.exit_code == int(failure), result.output
    html = Path("fly.html").read_text(encoding="utf8")
    assert KEY not in html + result.output and TOKEN not in html + result.output
    assert not Path(".trip-copilot").exists() and not Path(".cache").exists()
    if failure:
        assert calls == ["search-flight"] and "TC1234" not in html
    else:
        assert calls == ["search-flight", "search-train"]
        assert "TC1234 · ticketPrice 580.00" in result.output
        assert '"G55"' in html and '"D9"' not in html and '"7xx"' in html
        assert result.output.count("调用 1") == 2
        assert '"reference_quantity":4' in html and '"possibly_truncated":true' in html


def replay(monkeypatch, calls, reply):
    monkeypatch.setenv("TUNIU_API_KEY", KEY)
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("ROLLINGGO_API_KEY", "fixture-other")
    monkeypatch.setenv("TUNIU_ACCOUNT_ALIAS", "same")

    async def handle(self, req):
        body = json.loads(req.content)
        calls.append(body["params"]["name"])
        assert req.method == "POST" and body["method"] == "tools/call"
        service = {"searchLowestPriceFlight": "flight", "searchLowestPriceTrain": "train"}[
            calls[-1]
        ]
        assert str(req.url) == "https://openapi.tuniu.cn/hybrid/mcp/" + service
        assert req.headers["apiKey"] == KEY and "authorization" not in req.headers
        assert req.headers["mcp-protocol-version"] == "2024-11-05"
        assert TOKEN not in str(req.headers) and "fixture-other" not in str(req.headers)
        assert KEY not in str(body) and "cookie" not in req.headers
        assert body["params"]["arguments"] == {
            "departureCityName": "上海",
            "arrivalCityName": "成都",
            "departureDate": str(DAY),
        }
        return reply(service)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)


def success(service):
    item = {"departureTime": f"{DAY} 10:20", "arrivalTime": f"{DAY} 15:20"}
    if service == "flight":
        items = [
            item
            | {
                "flightNumber": "TC1234",
                "departureAirport": "浦东",
                "arrivalAirport": "天府",
                "basePrice": "600",
                "totalTax": "80",
            }
        ]
    else:
        items = [
            item
            | {
                "trainNum": code,
                "departStationName": "上海虹桥",
                "destStationName": "成都东",
                "price": {"edzPrice": "720"},
                "seatAvailable": {"edzNum": 3},
            }
            for code in ("D1", "G2", "C3", "G?")
        ]
    payload = {"successCode": True, "data": items, "totalPageNum": 2, "queryId": "private-page"}
    msg = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": payload}}
    if service == "train":
        msg["result"] = {"content": [{"type": "text", "text": json.dumps(payload)}]}
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="data: " + json.dumps(msg) + "\n\n",
        )
    return httpx.Response(200, json=msg, headers={"set-cookie": "sid=private-cookie"})


def quota_count():
    db_path = Path(".trip-copilot/providers.sqlite3")
    with closing(sqlite3.connect(db_path)) as db:
        tables = db.execute("select name from sqlite_master where type='table'").fetchall()
        assert ("response",) not in tables
        return db.execute(
            "select count(*) from quota where account=?", (digest("tuniu", "same"),)
        ).fetchone()[0]


def test_probe_cli_first_pages_only(monkeypatch):
    calls = []
    replay(monkeypatch, calls, success)
    args = ["probe", "--provider", "tuniu", "--depart", str(DAY), "--output", "live.html"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert CliRunner().invoke(app, args).exit_code == 2
    assert calls == ["searchLowestPriceFlight", "searchLowestPriceTrain"]
    assert quota_count() == 2 and result.output.count("调用 1") == 2
    text = Path("live.html").read_text(encoding="utf8")
    assert all(
        x not in text + result.output for x in (KEY, TOKEN, "private-page", "private-cookie")
    )
    assert '"TC1234"' in text and '"G2"' in text
    assert not any(code in text for code in ('"D1"', '"C3"', '"G?"'))
    assert "仅查首页" in text and "未查询" in text


@pytest.mark.parametrize("used", [4, 5, 49, 50])
async def test_atomic_remaining(monkeypatch, used):
    from time import time

    cache = Cache(Path(".trip-copilot"))
    for i in range(used):
        when = time() if used <= 5 else time() - 86400 + 3600 + i * 60
        assert cache.reserve(digest("tuniu", "same"), now=when) is None
    calls = []
    replay(monkeypatch, calls, success)
    report = await pipeline.probe("tuniu", DAY)
    allowed = int(used in (4, 49))
    assert calls == ["searchLowestPriceFlight"] * allowed
    assert quota_count() == used + allowed
    last = list(report.provider_status.values())[-1]
    assert last.status == "limited" and last.calls == 0


@pytest.mark.parametrize(
    "error,expected",
    [
        (401, "unauthorized"),
        (403, "unauthorized"),
        (429, "limited"),
        (503, "error"),
        (302, "error"),
        ("expired-session", "error"),
        ("rpc", "limited"),
        ("tool", "unauthorized"),
        ("timeout", "timeout"),
        ("connect", "error"),
        ("unexpected", "error"),
        ("echo", "invalid"),
    ],
)
async def test_failure_spends_one_and_stops(monkeypatch, error, expected):
    def fail(service):
        if isinstance(error, int):
            return httpx.Response(error, headers={"Location": "https://example.invalid/"}, text=KEY)
        if error == "expired-session":
            return httpx.Response(400, text="session required")
        if error == "timeout":
            raise httpx.ReadTimeout(KEY)
        if error == "connect":
            raise httpx.ConnectError(KEY)
        if error == "unexpected":
            raise Exception(KEY)
        data = {"jsonrpc": "2.0", "id": 1}
        if error == "rpc":
            data["error"] = {"code": -32000, "message": "HTTP 429 " + KEY}
        elif error == "tool":
            data["result"] = {"isError": True, "content": [{"type": "text", "text": "401 " + KEY}]}
        else:
            data["result"] = {
                "structuredContent": {"successCode": True, "data": [{"flightNumber": KEY}]}
            }
        return httpx.Response(200, json=data)

    calls = []
    replay(monkeypatch, calls, fail)
    report = await pipeline.probe("tuniu", DAY)
    status = report.provider_status["tuniu.flight.out"]
    assert calls == ["searchLowestPriceFlight"] and quota_count() == status.calls == 1
    assert status.status == expected and not report.transports
    assert KEY not in render(report) + report.model_dump_json()
    if expected == "limited":
        second = await pipeline.probe("tuniu", DAY)
        assert second.provider_status["tuniu.flight.out"].calls == 0 and quota_count() == 1


async def test_key_transport_rejects_scope():
    for name, args in (("multiCabinDetails", {}), ("searchLowestPriceTrain", {"pageNum": 2})):
        with pytest.raises(ValueError):
            await mcp.tuniu_search(name, args, api_key=KEY)


def quota_state(now):
    with closing(sqlite3.connect(".trip-copilot/providers.sqlite3")) as db:
        account = digest("tuniu", "same")
        times = [r[0] for r in db.execute("SELECT at FROM quota WHERE account=?", (account,))]
        paused = db.execute("SELECT until FROM pause WHERE account=?", (account,)).fetchone()
        return (
            len(times),
            5 - sum(t > now - 60 for t in times),
            50 - sum(t > now - 86400 for t in times),
            bool(paused),
        )


@pytest.mark.parametrize("age,remaining", [(59, (4, 45)), (56, (0, 45)), (86399, (4, 1))])
async def test_probe_initial_cap_survives_window_rollover(monkeypatch, age, remaining):
    now = 2_000_000_000
    monkeypatch.setattr("trip_copilot.cache.time", lambda: now)
    cache = Cache(Path(".trip-copilot"))
    history = [now - age] * 4 if age < 60 else [now - age + 120 * i for i in range(49)]
    for at in history:
        assert cache.reserve(digest("tuniu", "same"), now=at) is None
    calls = []
    observed = []

    def advance(service):
        nonlocal now
        observed.append(quota_state(now))
        now += 2
        return success(service)

    replay(monkeypatch, calls, advance)
    report = await pipeline.probe("tuniu", DAY)
    assert calls == ["searchLowestPriceFlight"]
    assert observed == [(5, 0, 45, False) if age < 60 else (50, 4, 0, False)]
    assert quota_state(now) == (len(history) + 1, *remaining, False)
    assert report.provider_status["tuniu.flight.out"].calls == 1
    train = report.provider_status["tuniu.rail.out"]
    assert train.status == "limited" and train.calls == 0 and not train.retry_at


async def test_probe_does_not_precharge_rail_or_bypass_competing_reservation(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr("trip_copilot.cache.time", lambda: now)
    account = digest("tuniu", "same")
    for _ in range(3):
        assert Cache(Path(".trip-copilot")).reserve(account) is None
    calls, observed = [], []

    def compete(service):
        # An independent connection consumes the last slot while flight is in progress.
        observed.append(quota_state(now))
        observed.append(Cache(Path(".trip-copilot")).reserve(account))
        return success(service)

    replay(monkeypatch, calls, compete)
    report = await pipeline.probe("tuniu", DAY)
    assert observed == [(4, 1, 46, False), None]
    assert calls == ["searchLowestPriceFlight"]
    assert quota_state(now) == (5, 0, 45, False)
    train = report.provider_status["tuniu.rail.out"]
    assert train.status == "limited" and train.calls == 0 and train.retry_at.timestamp() == now + 60


async def test_concurrent_probes_share_last_two_slots(monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr("trip_copilot.cache.time", lambda: now)
    account = digest("tuniu", "same")
    for _ in range(3):
        assert Cache(Path(".trip-copilot")).reserve(account) is None
    calls = []
    replay(monkeypatch, calls, success)
    send = httpx.AsyncHTTPTransport.handle_async_request
    flights = asyncio.Barrier(2)

    async def synchronize(self, request):
        response = await send(self, request)
        await asyncio.wait_for(flights.wait(), timeout=5)
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", synchronize)
    reports = await asyncio.gather(*(pipeline.probe("tuniu", DAY) for _ in range(2)))
    assert calls == ["searchLowestPriceFlight"] * 2
    assert quota_state(now) == (5, 0, 45, False)
    for report in reports:
        assert report.provider_status["tuniu.flight.out"].status == "ok"
        rail = report.provider_status["tuniu.rail.out"]
        assert rail.status == "limited" and rail.calls == 0
    assert sum(bool(r.provider_status["tuniu.rail.out"].retry_at) for r in reports) == 1


@pytest.mark.parametrize(
    "invalid", ["bad\nheader", "非ASCII", "bad\x7fvalue"], ids=["control", "unicode", "delete"]
)
async def test_probe_rejects_malformed_before_runner_and_http(monkeypatch, invalid):
    from trip_copilot.providers import base

    calls = []
    replay(monkeypatch, calls, success)
    monkeypatch.setenv("TUNIU_API_KEY", invalid)
    runner = base.Runner
    built = []

    def track(*args, **kwargs):
        built.append(True)
        return runner(*args, **kwargs)

    monkeypatch.setattr(base, "Runner", track)
    report = await pipeline.probe("tuniu", DAY)
    status = report.provider_status["tuniu.flight.out"]
    assert status.calls == 0 and not calls and not built
    assert status.status == "unauthorized" and not Path(".trip-copilot").exists()
    assert invalid not in render(report) and invalid not in report.model_dump_json()
    with pytest.raises(PermissionError):
        await mcp.tuniu_search(
            "searchLowestPriceFlight",
            {"departureCityName": "上海", "arrivalCityName": "成都", "departureDate": str(DAY)},
            api_key=invalid,
        )
    assert not calls


@pytest.mark.parametrize(
    "layer, fields, expected",
    [
        ("rpc", {"code": 401, "requestId": "test-429-xyz"}, "unauthorized"),
        ("rpc", {"code": 400, "price": 429}, "error"),
        ("rpc", {"code": 500, "message": "elapsed=403"}, "error"),
        ("tool", {"statusCode": "403", "message": "HTTP 429"}, "unauthorized"),
        ("tool", {"code": 500, "requestId": "test-401-xyz", "message": "票价 429 元"}, "error"),
        ("business", {"errorCode": 429, "message": "HTTP 401"}, "limited"),
        ("business", {"code": 400, "message": "price=429"}, "error"),
        ("rpc", {"code": -32000, "message": "HTTP 403 Forbidden"}, "unauthorized"),
        ("http", {"code": 401}, "unauthorized"),
        ("http", {"code": 429}, "limited"),
    ],
)
async def test_probe_classifies_only_error_evidence(monkeypatch, layer, fields, expected):
    calls = []

    def reply(service):
        if layer == "http":
            return httpx.Response(fields["code"])
        data = {"jsonrpc": "2.0", "id": 1}
        if layer == "rpc":
            data["error"] = fields
        elif layer == "tool":
            data["result"] = {"isError": True, **fields}
        else:
            data["result"] = {"structuredContent": {"successCode": False, **fields}}
        return httpx.Response(200, json=data)

    replay(monkeypatch, calls, reply)
    first = await pipeline.probe("tuniu", DAY)
    status = first.provider_status["tuniu.flight.out"]
    assert status.status == expected and status.calls == 1
    assert calls == ["searchLowestPriceFlight"] and quota_count() == 1
    assert quota_state(0)[-1] == (expected == "limited")
    second = await pipeline.probe("tuniu", DAY)
    allowed = int(expected != "limited")
    assert second.provider_status["tuniu.flight.out"].calls == allowed
    assert calls == ["searchLowestPriceFlight"] * (1 + allowed) and quota_count() == 1 + allowed


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"code":429,"message":"busy"}', "limited"),
        ('{"code":401,"requestId":"test-429-xyz"}', "unauthorized"),
        ('{"code":"403","price":429}', "unauthorized"),
        ('{"status":"401","message":"HTTP 429"}', "unauthorized"),
        ('{"statusCode":403,"msg":"too many requests"}', "unauthorized"),
        ('{"errorCode":"429","message":"HTTP 401"}', "limited"),
        ('{"code":500,"message":"HTTP 429"}', "error"),
        ('{"message":"HTTP 403 Forbidden","requestId":"HTTP 429"}', "unauthorized"),
        ('{"requestId":"HTTP 429","price":401,"elapsed":403}', "error"),
        ('{"code":{"message":"HTTP 429"},"message":"elapsed=403, price=401"}', "error"),
        ('{"requestId":"HTTP 401","price":429,"elapsed":403}', "error"),
        ('{"requestId":"HTTP 403","price":401,"elapsed":429}', "error"),
        ('{"code":429,', "error"),
        ('{"code":429,"elapsed":NaN}', "error"),
        ('{"code":429,"elapsed":Infinity}', "error"),
        ('{"code":429,"elapsed":-Infinity}', "error"),
        ('{"requestId":"HTTP 429",', "error"),
        ('[{"requestId":"HTTP 403"}]', "error"),
        ('["HTTP 429 Too Many Requests"]', "error"),
        ('[{"code":429}] HTTP 401', "error"),
        ('{"tag":"[tools/call] HTTP 429"', "error"),
        ("HTTP 429 Too Many Requests", "limited"),
        ("[upstream] HTTP 403 Forbidden", "unauthorized"),
        ("[tools/call] HTTP 429 Too Many Requests", "limited"),
        ("[upstream]HTTP 429", "limited"),
        ("[2026-12-27T05:00:00+08:00] HTTP 401 Unauthorized", "unauthorized"),
        ("[2026-12-27T05:00:00+08:00]HTTP 403 Forbidden", "unauthorized"),
        ("[tools/call] requestId=429", "error"),
        ("[upstream] 票价 429 元", "error"),
        ("[tools/call] elapsed=403", "error"),
        ("[upstream] busy", "error"),
        ("[HTTP 429] failed", "error"),
        ("[upstream] requestId=HTTP 429", "error"),
        ("[upstream] too many requests", "error"),
        ("[upstream] HTTP 4290 Too Many Requests", "error"),
        ("[upstream] HTTP 403x Unauthorized", "error"),
        ("[upstream] HTTP 500 details: HTTP 429", "error"),
        ("[429] HTTP 401", "error"),
        *[
            (f"[upstream]{space}HTTP {code}", "limited" if code == 429 else "unauthorized")
            for space in ("\n", "\r\n", "\u3000", "\u00a0")
            for code in (429, 401, 403)
        ],
        ("[tools/call]\tHTTP 429", "limited"),
        ("[tools/call][upstream]HTTP 401", "unauthorized"),
        ("[2026-12-27T05:00:00+08:00]\r\n\u3000[tools/call]\t \n\u00a0HTTP 429", "limited"),
        ("[upstream] \t[tools/call]\u00a0\n[source]HTTP 403", "unauthorized"),
        ("[upstream]\nrequestId=429", "error"),
        ("[upstream] note\nHTTP 429", "error"),
        ("[tools/call]\u3000票价 429", "error"),
        ("[tools/call]\u3000price=429", "error"),
        ("[upstream]\r\nelapsed=403", "error"),
        ("[upstream]\r\n耗时 403", "error"),
        ("[tools/call]\r\n\u3000[upstream]\u00a0note\nHTTP 429", "error"),
        ("[tools/call]\n[HTTP 429]\tbusy", "error"),
        ("[upstream]\n[null] HTTP 401", "error"),
        ("[upstream]\n[tools/call]\u3000HTTP 4290", "error"),
        ("[upstream]\r\nHTTP 403x", "error"),
        ('{"code":429}', "limited"),
    ],
)
async def test_probe_tool_error_text(monkeypatch, text, expected):
    calls = []

    def reply(service):
        result = {"isError": True, "content": [{"type": "text", "text": text}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    def pauses():
        with closing(sqlite3.connect(".trip-copilot/providers.sqlite3")) as db:
            return db.execute("SELECT account, until FROM pause").fetchall()

    replay(monkeypatch, calls, reply)
    first = (await pipeline.probe("tuniu", DAY)).provider_status["tuniu.flight.out"]
    assert first.status == expected and first.calls == 1
    assert calls == ["searchLowestPriceFlight"] and quota_count() == 1
    saved = pauses()
    if expected == "limited":
        assert saved == [(digest("tuniu", "same"), first.retry_at.timestamp())]
    else:
        assert not saved and not first.retry_at
    second = (await pipeline.probe("tuniu", DAY)).provider_status["tuniu.flight.out"]
    allowed = int(expected != "limited")
    assert second.status == expected and second.calls == allowed
    assert second.retry_at == first.retry_at
    assert calls == ["searchLowestPriceFlight"] * (1 + allowed)
    assert quota_count() == 1 + allowed and pauses() == saved


def test_tool_text_state_precedence_and_success():
    content = [{"type": "text", "text": '{"code":401,"message":"HTTP 429"}'}]
    with pytest.raises(mcp.Limited):
        mcp._payload({"isError": True, "code": 429, "content": content})
    with pytest.raises(PermissionError):
        mcp._payload({"isError": True, "content": [{"type": "text", "text": "429"}, *content]})
    payload = {"success": True, "message": "HTTP 429", "data": [{"price": 401}]}
    result = {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]}
    assert mcp._payload(result) == payload


@pytest.mark.parametrize("layer", ["http", "rpc"])
async def test_denial_precedes_tool_text(monkeypatch, layer):
    calls = []

    def reply(service):
        content = [{"type": "text", "text": '{"code":429,"message":"busy"}'}]
        if layer == "http":
            return httpx.Response(401, json={"isError": True, "content": content})
        error = {"code": 403, "content": content}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": error})

    replay(monkeypatch, calls, reply)
    first = (await pipeline.probe("tuniu", DAY)).provider_status["tuniu.flight.out"]
    assert first.status == "unauthorized" and first.calls == 1
    assert calls == ["searchLowestPriceFlight"] and quota_count() == 1 and not quota_state(0)[-1]


@pytest.mark.parametrize(
    "code,expected",
    [(401, "unauthorized"), (403, "unauthorized"), (429, "limited"), (500, "error")],
)
async def test_http_exception_uses_response_status(monkeypatch, code, expected):
    calls = []

    def raise_status(service):
        request = httpx.Request("POST", "https://example.invalid")
        response = httpx.Response(code, request=request, headers={"Retry-After": "90"})
        raise httpx.HTTPStatusError("elapsed=403, price=429", request=request, response=response)

    replay(monkeypatch, calls, raise_status)
    report = await pipeline.probe("tuniu", DAY)
    assert calls == ["searchLowestPriceFlight"] and quota_count() == 1
    assert report.provider_status["tuniu.flight.out"].status == expected
    assert quota_state(0)[-1] == (code == 429)


def invoke_probe(target):
    return CliRunner().invoke(
        app, ["probe", "--provider", "tuniu", "--depart", str(DAY), "--output", str(target)]
    )


def test_probe_direction_in_visible_source_reason(monkeypatch):
    calls = []
    replay(monkeypatch, calls, success)
    assert invoke_probe("direction.html").exit_code == 0
    html = Path("direction.html").read_text(encoding="utf8")
    payload = json.loads(html.split('id="trip-data">', 1)[1].split("</script>", 1)[0])
    reason = payload["provider_status"]["tuniu.flight.out"]["reason"]
    assert "仅查去程，未查返程和住宿" in reason and "仅查首页" in reason
    assert not payload["stays"] and all(t["direction"] == "out" for t in payload["transports"])


@pytest.mark.parametrize("filename", ["invalid?.html", "taken.html"])
def test_probe_output_error_precedes_quota(monkeypatch, filename):
    calls = []
    replay(monkeypatch, calls, success)
    target = Path(filename)
    if filename == "taken.html":
        target.write_bytes(b"keep")
    result = invoke_probe(target)
    assert result.exit_code == 2 and not calls
    assert "占位" not in result.output
    assert not Path(".trip-copilot").exists()
    if filename == "taken.html":
        assert target.read_bytes() == b"keep"


def test_probe_output_winner_alone_may_query(monkeypatch, capsys):
    target = Path("race.html")
    calls = []
    replay(monkeypatch, calls, success)
    gate = Barrier(2, timeout=10)
    original = Path.open

    def contend(self, mode="r", *args, **kwargs):
        if self == target and "x" in mode:
            gate.wait()
        return original(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", contend)

    def attempt():
        try:
            cli.probe("tuniu", str(DAY), target)
        except typer.Exit as exc:
            return exc.exit_code
        return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == [0, 2]
    assert "占位" not in capsys.readouterr().err
    assert calls == ["searchLowestPriceFlight", "searchLowestPriceTrain"] and quota_count() == 2
    assert "TC1234" in target.read_text(encoding="utf8")


@pytest.mark.parametrize("change", ["empty", "nonempty", "replace", "abort"])
def test_probe_cleans_only_its_own_empty_output(monkeypatch, change):
    target = Path("aborted.html")
    seen = []

    def missing(name):
        seen.append(target.is_file())
        if change == "abort":
            raise RuntimeError
        if change == "nonempty":
            target.write_bytes(b"other data")
        if change == "replace":
            other = Path("other.html")
            other.touch()
            try:
                other.replace(target)
            except PermissionError:
                # Windows can prevent replacement until the exclusive owner closes.
                assert os.name == "nt"
        return None

    monkeypatch.setattr(pipeline, "secret", missing)
    result = invoke_probe(target)
    assert seen == [True] and result.exit_code == (1 if change == "abort" else 3)
    assert not Path(".trip-copilot").exists()
    if change == "nonempty":
        assert target.read_bytes() == b"other data"
    elif change == "replace" and not Path("other.html").exists():
        assert target.read_bytes() == b""
    elif os.name == "nt":
        assert not target.exists()
    else:
        assert target.read_bytes() == b""
        assert "保留" in result.stderr and str(target) in result.stderr


@pytest.mark.parametrize("change", ["empty", "replace", "write"])
def test_posix_probe_retains_output_without_path_deletion(monkeypatch, change):
    target = Path("reports/aborted.html")
    other = Path("competitor")
    body = {"empty": b"", "replace": b"r" * 100, "write": b"w" * 99}[change]
    other.write_bytes(body)
    discard = cli._discard_empty
    deleted = []
    snapshots = []

    def after_close(path, created):
        def snapshot():
            stat = path.stat()
            return SimpleNamespace(
                st_dev=stat.st_dev,
                st_ino=10 if os.path.samestat(created, stat) else 12,
                st_ctime_ns=stat.st_ctime_ns,
                st_size=stat.st_size,
            )

        initial = snapshot()
        if change == "replace":
            other.replace(path)
        elif change == "write":
            path.write_bytes(body)
        current = snapshot()
        snapshots.extend([(initial.st_ino, initial.st_size), (current.st_ino, current.st_size)])
        # A path check could return the original snapshot just before the conflicting edit.
        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", lambda _: initial)
            patch.setattr(os, "unlink", deleted.append)
            patch.setattr(os, "remove", deleted.append)
            discard(path, initial)

    monkeypatch.setattr(cli, "os", SimpleNamespace(name="posix", path=os.path, fstat=os.fstat))
    monkeypatch.setattr(cli, "_discard_empty", after_close)
    monkeypatch.setattr(pipeline, "secret", lambda _: None)
    result = invoke_probe(target)
    assert result.exit_code == 3 and not Path(".trip-copilot").exists()
    assert snapshots == [(10, 0), (12 if change == "replace" else 10, len(body))]
    assert not deleted and target.read_bytes() == body
    assert "保留" in result.stderr and "占位文件" in result.stderr and str(target) in result.stderr
    assert "已删除" not in result.stderr


def test_posix_notice_only_after_creation(monkeypatch):
    def fail_stat(fd):
        raise OSError

    monkeypatch.setattr(cli, "os", SimpleNamespace(name="posix", fstat=fail_stat))
    monkeypatch.setattr(pipeline, "secret", lambda _: pytest.fail("unexpected lookup"))
    target = Path("empty.html")
    result = invoke_probe(target)
    assert result.exit_code == 1 and target.read_bytes() == b""
    assert "保留" in result.stderr and "占位文件" in result.stderr and str(target) in result.stderr
    for invalid in (target, "invalid?.html"):
        refused = invoke_probe(invalid)
        assert refused.exit_code == 2 and "占位" not in refused.output
    assert target.read_bytes() == b"" and not Path(".trip-copilot").exists()


@pytest.mark.parametrize("body", [b"", b"other data"])
def test_probe_never_removes_a_replacement_after_close(monkeypatch, body):
    target = Path("released.html")
    other = Path("competitor")
    other.write_bytes(body)
    cleanup = cli._discard_empty

    def replace_before_cleanup(path, created):
        other.replace(path)
        cleanup(path, created)

    monkeypatch.setattr(cli, "_discard_empty", replace_before_cleanup)
    monkeypatch.setattr(pipeline, "secret", lambda _: None)
    result = invoke_probe(target)
    assert result.exit_code == 3 and target.read_bytes() == body
    assert not other.exists() and not Path(".trip-copilot").exists()


def test_probe_does_not_overwrite_foreign_bytes(monkeypatch):
    target = Path("shared.html")
    calls = []

    def reply(service):
        if service == "flight":
            target.write_bytes(b"other data")
        return success(service)

    replay(monkeypatch, calls, reply)
    assert invoke_probe(target).exit_code == 1
    assert target.read_bytes() == b"other data"
    assert calls == ["searchLowestPriceFlight", "searchLowestPriceTrain"] and quota_count() == 2


PLAN = [
    "plan",
    "--provider",
    "fliggy",
    "--require-key",
    "--from",
    "上海",
    "--to",
    "成都",
    "--depart",
    str(DAY),
    "--return",
    "2099-01-10",
    "--adults",
    "2",
    "--rooms",
    "1",
    "--hotel-area",
    "春熙路",
    "--budget",
    "4000",
    "--output",
    "round.html",
]


@pytest.mark.parametrize("key,exit_code", [(None, 3), (" invalid", 1), ("bad\n", 1)])
def test_plan_missing_or_invalid_key_never_launches(key, exit_code, monkeypatch, isolated):
    if key is not None:
        monkeypatch.setenv(FLY, key)
    monkeypatch.setattr(fliggy, "check_node_runtime", isolated)
    result = CliRunner().invoke(app, PLAN)
    assert result.exit_code == exit_code and "调用 0 次" in result.output
    assert not Path("round.html").exists() and not Path(".cache").exists()


def test_plan_registry_only_five_calls_and_no_encoded_echo(monkeypatch):
    key = 'fixture-373"<>&+/%???~'
    monkeypatch.setattr(sys.modules[__name__], "KEY", key)
    variants = [
        key,
        json.dumps(key)[1:-1],
        html.escape(key),
        quote(key, safe=""),
        quote(quote(key, safe=""), safe=""),
        base64.b64encode(key.encode()).decode(),
        base64.urlsafe_b64encode(key.encode()).decode(),
    ]
    assert len(set(variants)) == 7

    def reply(tool):
        result = fly_reply(tool)
        item = result["data"]["itemList"][0]
        if tool != "search-hotel":
            seg = item["journeys"][0]["segments"][0]
            if calls[-1][1]["--origin"] == "成都":
                seg.update(
                    depDateTime="2099-01-10 08:00",
                    arrDateTime="2099-01-10 13:00",
                    depStationName="成都",
                    arrStationName="上海",
                )
            item["jumpUrl"] = "https://www.fliggy.com/?signature=" + variants[2]
            seg["seatClassName"] = variants[len(calls)]
        for v in variants:
            row = json.loads(json.dumps(item))
            if tool == "search-hotel":
                row.update(name=v, detailUrl="https://hotel.fliggy.com/?secret=" + v)
            else:
                row["journeys"][0]["segments"][0]["depStationName"] = v
            result["data"]["itemList"].append(row)
        return result

    calls = fake_flyai_process(monkeypatch, reply)
    monkeypatch.delenv(FLY)
    reads = []

    def registry(_, name):
        reads.append(name)
        return key, 1

    monkeypatch.setitem(
        sys.modules,
        "winreg",
        SimpleNamespace(
            HKEY_CURRENT_USER=0,
            REG_SZ=1,
            REG_EXPAND_SZ=2,
            OpenKey=lambda *_: nullcontext(),
            QueryValueEx=registry,
        ),
    )
    result = CliRunner().invoke(app, PLAN)
    assert result.exit_code == 0 and reads == [FLY]
    assert [tool for tool, _ in calls] == ["search-flight"] * 2 + ["search-train"] * 2 + [
        "search-hotel"
    ]
    for index, (_, args) in enumerate(calls[:4]):
        expected = ("成都", "上海", "2099-01-10") if index % 2 else ("上海", "成都", str(DAY))
        assert (args["--origin"], args["--destination"], args["--dep-date"]) == expected
        assert (args["--dep-hour-start"], args["--dep-hour-end"]) == ("00", "23")
    assert calls[-1][1] == {
        "--dest-name": "成都",
        "--check-in-date": str(DAY),
        "--check-out-date": "2099-01-10",
        "--poi-name": "春熙路",
    }
    files = [p.read_bytes() for p in Path(".").rglob("*") if p.is_file()]
    for value in variants:
        assert all(
            value.encode() not in raw
            for raw in [*files, result.output.encode(), str(calls).encode()]
        )
    report = flyai_export(Path("round.html").read_text(encoding="utf8"))
    assert len(report["combinations"]) == 4 and report["budget_recommended_ids"]
    assert sum(len(p["links"]) for p in report["provider_status"].values()) == 40
    assert any(c["budget"]["main_fen"] == 323400 for c in report["combinations"])


def test_probe_120_one_way_combinations(monkeypatch):
    def reply(tool):
        data = fly_reply(tool)
        rows = data["data"]["itemList"]
        for i in range(1, 10 if tool == "search-hotel" else 6):
            row = json.loads(json.dumps(rows[0]))
            if tool == "search-hotel":
                row.update(name=f"测试旅馆{i}", shId=900 + i)
            else:
                row["journeys"][0]["segments"][0]["marketingTransportNo"] = (
                    f"MU{5000 + i}" if tool == "search-flight" else f"G{700 + i}"
                )
            rows.append(row)
        return data

    calls = fake_flyai_process(monkeypatch, reply)
    result = CliRunner().invoke(app, FLY_ARGS)
    assert result.exit_code == 0 and len(calls) == 3
    exported = flyai_export(Path("probe.html").read_text(encoding="utf8"))
    assert exported["one_way"] and len(exported["combinations"]) == 120
    assert not exported["budget_recommended_ids"] and "缺返程，请运行 plan" in str(
        exported["issues"]
    )
    assert all(
        not c["back_id"] and c["budget"]["main_fen"] is None for c in exported["combinations"]
    )
