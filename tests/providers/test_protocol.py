"""In-memory Streamable HTTP and FlyAI command tests."""

import asyncio
import json

import httpx
import pytest

from trip_copilot.providers.fliggy import CLI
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

    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "sample-only")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    client = CLI("node", "flyai-bundle.cjs")
    await client.call(
        "search-flight",
        {
            "origin": "上海",
            "destination": "成都 & 其他",
            "dep-date": "2027-01-08",
            "journey-type": "1",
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
