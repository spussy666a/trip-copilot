"""In-memory Streamable HTTP and FlyAI command tests."""

import asyncio
import json
import subprocess

import httpx
import pytest

from trip_copilot.providers.fliggy import CLI, check_node_runtime
from trip_copilot.providers.mcp import Client, Limited


@pytest.mark.parametrize(
    "provider,tool,url",
    [
        ("tuniu", "searchLowestPriceTrain", "https://openapi.tuniu.cn/hybrid/mcp/train"),
        ("tuniu", "multiCabinDetails", "https://openapi.tuniu.cn/hybrid/mcp/flight"),
        ("tuniu", "tuniuHotelDetail", "https://openapi.tuniu.cn/hybrid/mcp/hotel"),
        ("rollinggo", "getHotelDetail", "https://mcp.rollinggo.cn/mcp"),
    ],
)
async def test_handshake_and_tool(provider, tool, url):
    methods = []

    def reply(req):
        assert req.method == "POST" and str(req.url) == url
        assert req.headers["Authorization"] == "Bearer sample"
        data = json.loads(req.content)
        method = data["method"]
        methods.append(method)
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "example"},
                json={
                    "jsonrpc": "2.0",
                    "id": data["id"],
                    "result": {"protocolVersion": "2025-06-18"},
                },
            )
        assert req.headers["Mcp-Session-Id"] == "example"
        assert req.headers["MCP-Protocol-Version"] == "2025-06-18"
        if method == "notifications/initialized":
            assert "id" not in data
            return httpx.Response(202)
        assert data["params"] == {"name": tool, "arguments": {"n": 1}}
        message = {
            "jsonrpc": "2.0",
            "id": data["id"],
            "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
        }
        if methods.count(method) == 1:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                text=": example\n\nevent: message\ndata: " + json.dumps(message) + "\n\n",
            )
        message["result"] = {"structuredContent": {"ok": True}}
        return httpx.Response(200, json=message)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        client = Client(http, provider, "sample")
        for _ in range(2):
            assert await client.call(tool, {"n": 1}) == {"ok": True}
    assert methods == ["initialize", "notifications/initialized", "tools/call", "tools/call"]


async def test_whitelist():
    def reply(req):
        pytest.fail("unexpected call")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        for name in (
            "saveOrder",
            "cancelOrder",
            "tuniuHotelCreateOrder",
            "createPackage",
            "hotelPriceConfirm",
            "getBookingRequiredInfo",
            "createHotelBookingWithPaymentURL",
            "unknown",
        ):
            for provider in ("tuniu", "rollinggo"):
                with pytest.raises(ValueError):
                    await Client(http, provider, "sample").call(name, {})
        with pytest.raises(ValueError):
            await Client(http, "tuniu", "sample").call("searchHotels", {})


@pytest.mark.parametrize(
    "status,error", [(401, PermissionError), (429, Limited), (302, httpx.HTTPStatusError)]
)
async def test_transport_error(status, error):
    def reply(req):
        return httpx.Response(
            status, headers={"Location": "https://example.invalid", "Retry-After": "70"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(reply), follow_redirects=True
    ) as http:
        with pytest.raises(error):
            await Client(http, "rollinggo", "sample").call("searchHotels", {})


async def test_node_argv(monkeypatch):
    cmds = []

    class Process:
        returncode = 0

        async def communicate(self):
            return b'{"status":0,"data":{"itemList":[]}}', None

    async def launch(*args, **kwargs):
        cmds.append(args)
        assert "shell" not in kwargs and "TUNIU_ACCESS_TOKEN" not in kwargs["env"]
        return Process()

    monkeypatch.setattr(
        "trip_copilot.providers.fliggy.check_node_runtime", lambda node: "Node v22.24.0"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    client = CLI("node", "flyai-bundle.cjs")
    await client.call(
        "search-flight",
        {
            "origin": "上海",
            "destination": "成都 & 其他",
            "dep-date": "2027-01-08",
            "journey-type": "1",
            "dep-hour-start": "18",
            "dep-hour-end": "23",
        },
    )
    assert cmds == [
        (
            "node",
            "flyai-bundle.cjs",
            "search-flight",
            "--origin",
            "上海",
            "--destination",
            "成都 & 其他",
            "--dep-date",
            "2027-01-08",
            "--journey-type",
            "1",
            "--dep-hour-start",
            "18",
            "--dep-hour-end",
            "23",
        )
    ]
    for tool, args in [
        ("book", {}),
        ("search-flight", {"unknown": "test"}),
        ("search-flight", {"origin": "--help"}),
    ]:
        with pytest.raises(ValueError):
            await client.call(tool, args)
    assert len(cmds) == 1


@pytest.mark.parametrize("version", ["v24.19.0", "v22.24.0", "bad"])
def test_runtime_preflight(monkeypatch, version):
    def probe(argv, **kwargs):
        assert argv == ["node", "-v"] and kwargs["timeout"] <= 2
        return subprocess.CompletedProcess(argv, 0, (version + "\n").encode())

    monkeypatch.setattr(subprocess, "run", probe)
    runtime = check_node_runtime("node")
    if version == "bad":
        assert runtime is None
    else:
        assert version in runtime
        assert ("建议" in runtime) == version.startswith("v24")


@pytest.mark.parametrize(
    "exit_code,diagnostic,expected",
    [(3221226505, b"UV_HANDLE_CLOSING", "本机"), (1, b"ECONNRESET", "连接"), (0, b"", "上游")],
)
async def test_flyai_errors_never_accept_crashed_stdout(
    monkeypatch, exit_code, diagnostic, expected
):
    class Process:
        returncode = exit_code

        async def communicate(self):
            result = {"status": 0 if exit_code else 400, "data": {"itemList": [{"price": 1}]}}
            return json.dumps(result).encode(), diagnostic + b" token=PRIVATE " * 300

    async def launch(*args, **kwargs):
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(
        "trip_copilot.providers.fliggy.check_node_runtime", lambda node: "Node v24.19.0"
    )
    with pytest.raises(RuntimeError) as captured:
        await CLI("node", "flyai.cjs").call("search-flight", {})
    message = str(captured.value)
    assert expected in message and "PRIVATE" not in message and len(message) <= 240
    if exit_code:
        assert str(exit_code) in message and diagnostic.decode() in message and "v24" in message
