"""Offline contracts only. Never consult real credentials, tools or transports."""

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing, nullcontext
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from trip_copilot import config, pipeline
from trip_copilot.cache import Cache, digest
from trip_copilot.cli import app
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


@pytest.mark.parametrize("failure", [False, True])
def test_flyai_command_is_one_way_and_credential_free(monkeypatch, isolated, failure):
    calls = []
    monkeypatch.setattr(pipeline, "secret", isolated)
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    monkeypatch.setattr(fliggy, "installed", lambda: fliggy.CLI("node", "local.cjs"))
    monkeypatch.setenv("TUNIU_API_KEY", KEY)
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", TOKEN)

    async def launch(node, entry, tool, *params, **kwargs):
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
