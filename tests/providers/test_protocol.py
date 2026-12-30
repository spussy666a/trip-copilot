"""In-memory Streamable HTTP and FlyAI command tests."""

import asyncio
import json
import os
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from trip_copilot.models import Snapshot, TripQuery
from trip_copilot.pipeline import generate
from trip_copilot.providers import base, collect, fliggy
from trip_copilot.providers.fliggy import CLI, check_node_runtime
from trip_copilot.providers.mcp import Client, Limited


@pytest.fixture(autouse=True)
def no_real_access(monkeypatch):
    monkeypatch.setattr("trip_copilot.providers.secret", lambda name: None)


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


class Process:
    def __init__(self, stdout=b'{"status":0,"data":{"itemList":[]}}', stderr=b"", code=0):
        self.returncode = code
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        for stream, data in ((self.stdout, stdout), (self.stderr, stderr)):
            stream.feed_data(data)
            stream.feed_eof()

    async def wait(self):
        return self.returncode


async def test_node_argv(monkeypatch):
    cmds, probes = [], []
    safe = dict.fromkeys(("PATH", "SYSTEMROOT", "LANG"), "test-only")
    fake = dict.fromkeys(
        [
            "TUNIU_API_KEY",
            "TUNIU_ACCESS_TOKEN",
            "ROLLINGGO_API_KEY",
            "TRIP_AMAP_KEY",
            "FLYAI_API_KEY",
            "NODE_OPTIONS",
            "OTHER_SENTINEL",
            "USERPROFILE",
            "HOME",
            "APPDATA",
        ],
        "sample-only",
    )
    monkeypatch.setattr(os, "environ", safe | fake)

    def probe(args, **kwargs):
        probes.append(args)
        assert kwargs["env"] == safe and "shell" not in kwargs
        return subprocess.CompletedProcess(args, 0, b"v22.24.0")

    async def launch(*args, **kwargs):
        cmds.append(args)
        assert "shell" not in kwargs
        assert set(kwargs["env"].values()).isdisjoint(fake.values())
        for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "XDG_CONFIG_HOME"):
            assert kwargs["env"][name] == kwargs["cwd"] != "sample-only"
        return Process()

    monkeypatch.setattr(subprocess, "run", probe)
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
    assert len(cmds) == 1 and probes == [["node", "-v"]]


@pytest.mark.parametrize("suffix", [".JS", ".CjS", ".mJs"])
def test_flyai_mixed_case_entry(tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(os, "environ", {})
    script = tmp_path / ("flyai" + suffix)
    script.touch()
    monkeypatch.setattr(shutil, "which", lambda _: str(script))
    assert fliggy._entry() == script.resolve()


def test_verified_tools_and_explicit_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(os, "environ", {})
    tools = tmp_path / ".trip-copilot/tools"
    node = tools / "node22" / ("node.exe" if os.name == "nt" else "bin/node")
    entry = tools / fliggy.FLIGGY_BUNDLE
    explicit = (tmp_path / "node.exe", tmp_path / "verified.cjs")
    for path in (node, entry, *explicit):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o700)
    checks = []

    def version(path):
        checks.append(path)
        return "Node v22.24.0"

    monkeypatch.setattr(fliggy, "check_node_runtime", version)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert fliggy.installed().command == (str(node), str(entry))
    monkeypatch.setenv("FLIGGY_NODE_PATH", str(explicit[0]))
    monkeypatch.setenv("FLIGGY_CLI_PATH", str(explicit[1]))
    assert fliggy.installed().command == tuple(map(str, explicit))
    assert checks == [str(node), str(explicit[0])]


@pytest.mark.parametrize("bad", ["missing", "relative", "shim", "node", "v24"])
async def test_installed_fails_closed(tmp_path, monkeypatch, bad):
    node, entry = tmp_path / "node.exe", tmp_path / "verified.cjs"
    node.touch(mode=0o700)
    entry.touch()
    monkeypatch.setattr(
        os, "environ", {"FLIGGY_NODE_PATH": str(node), "FLIGGY_CLI_PATH": str(entry)}
    )
    monkeypatch.setattr(shutil, "which", lambda *_: pytest.fail("unexpected fallback"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *_a, **_k: pytest.fail("launch"))
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v24.19.0")
    if bad == "node":
        node.unlink()
    if bad == "relative":
        monkeypatch.setenv("FLIGGY_NODE_PATH", "node.exe")
    if bad == "missing":
        entry.unlink()
    if bad == "shim":
        shim = tmp_path / "flyai.cmd"
        shim.touch()
        monkeypatch.setenv("FLIGGY_CLI_PATH", str(shim))
    with pytest.raises(base.QueryFailure) as err:
        await fliggy.installed().call("search-train", {})
    assert "FLIGGY_" in str(err.value) and str(tmp_path) not in str(err.value)
    assert ("不兼容" in str(err.value)) == (bad == "v24")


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
    "node_version,cli_version",
    [
        ("v22.24.0", "1.0.16"),
        ("v22.23.0", "1.0.16"),
        ("v22.24.0", "1.0.15"),
    ],
)
def test_flyai_probe_preflight_is_pinned_and_keyless(
    monkeypatch, tmp_path, node_version, cli_version
):
    node, entry = tmp_path / "node.exe", tmp_path / "dist/flyai-bundle.cjs"
    entry.parent.mkdir()
    entry.touch()
    node.touch(mode=0o700)
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "@fly-ai/flyai-cli", "version": cli_version})
    )
    key = "synthetic-test-only"
    monkeypatch.setattr(
        os,
        "environ",
        {
            "FLIGGY_NODE_PATH": str(node),
            "FLIGGY_CLI_PATH": str(entry),
            "FLYAI_API_KEY": key,
            "NODE_OPTIONS": "unsafe",
        },
    )

    def version(args, **kwargs):
        assert args == [str(node), "-v"] and kwargs["env"] == {}
        return subprocess.CompletedProcess(args, 0, node_version.encode())

    monkeypatch.setattr(subprocess, "run", version)
    call = fliggy.installed(access=fliggy.Access(key), probe=True)
    assert bool(call.runtime) == ((node_version, cli_version) == ("v22.24.0", "1.0.16"))


@pytest.mark.parametrize(
    "echo", ["fixture+only", "%66ixture%2bonly", "fixture%252Bonly", "Zml4dHVyZStvbmx5"]
)
async def test_flyai_scrub_before_truncation_and_diagnostics(monkeypatch, echo):
    key = "fixture+only"
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    client = CLI("node", "local.cjs", access=fliggy.Access(key))
    errors = Mock(wraps=fliggy._exit_error)
    monkeypatch.setattr(fliggy, "_exit_error", errors)
    mode = 0

    async def launch(*args, **kwargs):
        if mode == 2:
            raise OSError(echo)
        return Process(
            json.dumps({"status": 0, "message": echo, "data": {"name": echo}}).encode(),
            b"x" * 4090 + echo.encode(),
            mode,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    data = await client.call("search-flight", {})
    assert echo not in json.dumps(data)
    for mode in (1, 2):
        with pytest.raises(base.QueryFailure) as exc:
            await client.call("search-flight", {})
        assert echo not in str(exc.value) and key not in str(exc.value)
    assert errors.call_args.args[-1] == b""


@pytest.mark.parametrize(
    "exit_code,diagnostic,expected",
    [(3221226505, b"UV_HANDLE_CLOSING", "本机"), (1, b"ECONNRESET", "连接"), (0, b"", "上游")],
)
async def test_flyai_errors_never_accept_crashed_stdout(
    monkeypatch, exit_code, diagnostic, expected
):
    async def launch(*args, **kwargs):
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        result = {"status": 0 if exit_code else 400, "data": {"itemList": [{"price": 1}]}}
        return Process(
            json.dumps(result).encode(), diagnostic + b" token=PRIVATE " * 300, exit_code
        )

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


@pytest.mark.parametrize("version", ["22.24.0", "24.19.0"])
@pytest.mark.parametrize("code", [3221226505, -1073740791])
@pytest.mark.parametrize("clue", [b"", b"UV_HANDLE_CLOSING"])
def test_crash_diagnosis_needs_evidence(version, code, clue, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, f"v{version}".encode()),
    )
    error = str(fliggy._exit_error(check_node_runtime("node"), code, clue))
    assert version in error and str(code) in error
    assert ("UV_HANDLE_CLOSING" in error) == bool(clue)
    if not clue:
        assert "异常退出" in error and "不兼容" not in error
    if version.startswith("22."):
        assert "切换" not in error and "建议使用 Node 22" not in error


@pytest.mark.parametrize("case", ["timeout", "exit", "malformed", "launch", "ok"])
async def test_preflight_once_and_actual_launch_count(tmp_path, monkeypatch, case):
    probes, starts = [], []

    def probe(args, **kwargs):
        probes.append(args)
        if case == "timeout":
            raise subprocess.TimeoutExpired(args, 2)
        return subprocess.CompletedProcess(
            args, 17 if case == "exit" else 0, b"bad" if case == "malformed" else b"v22.24.0"
        )

    async def launch(*args, **kwargs):
        if case == "launch":
            raise OSError("synthetic")
        starts.append(args)
        return Process()

    monkeypatch.setattr(subprocess, "run", probe)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(fliggy, "installed", lambda **_: CLI("node", "local.cjs"))
    q = TripQuery(
        origin="上海",
        destination="成都",
        depart="2027-01-08",
        return_date="2027-01-10",
        out_window="18:30-20:00",
        back_window="19:30-22:00",
    )
    sample = Snapshot(query=q)
    report = await collect(sample, enabled={"fliggy"}, offline=False, cache_dir=tmp_path)
    assert probes == [["node", "-v"]] and len(report.provider_status) == 5
    assert len(starts) == (5 if case == "ok" else 0)
    assert sum(s.attempts for s in report.provider_status.values()) == (
        1 if case == "launch" else 5
    )
    for label, status in report.provider_status.items():
        assert status.calls == int(case == "ok")
        assert status.attempts in (0, 1)
        if case != "ok":
            assert status.status == "error" and status.upstream_window is None
            if case != "launch":
                assert "预检" in status.reason
        elif label != "fliggy.hotel":
            assert status.upstream_window == ("18-20" if label.endswith("out") else "19-22")
    if case == "ok":
        cached = await collect(sample, enabled={"fliggy"}, offline=True, cache_dir=tmp_path)
        assert len(probes) == 1 and len(starts) == 5
        for key, status in cached.provider_status.items():
            assert status.calls == 0 and not status.attempts
            assert status.upstream_window == report.provider_status[key].upstream_window


@pytest.mark.parametrize("offset", [0, 1])
async def test_stderr_limit_drains_both_streams_without_parsing_failure(monkeypatch, offset):
    marker = b"UV_HANDLE_CLOSING"
    data = b" " * (4096 - len(marker) + offset) + marker + b" ECONNRESET " * 50000
    proc = Process(b'{"status":0}' + b" " * 500000, data, 3)
    captured = Mock(wraps=fliggy._exit_error)
    loads = Mock(wraps=json.loads)

    async def launch(*args, **kwargs):
        return proc

    monkeypatch.setattr(fliggy, "_exit_error", captured)
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(fliggy, "json", Mock(loads=loads))
    with pytest.raises(RuntimeError) as exc:
        await CLI("node", "local.cjs").call("search-flight", {})
    loads.assert_not_called()
    assert captured.call_args.args[2] == data[:4096]
    assert proc.stdout.at_eof() and proc.stderr.at_eof()
    assert ("UV_HANDLE_CLOSING" in str(exc.value)) == (offset == 0)
    assert "ECONNRESET" not in str(exc.value)


@pytest.mark.parametrize("key", [None, "diagnostic-fixture+only"], ids=["trial", "personal"])
@pytest.mark.parametrize(
    "tail",
    [
        "HTTP 429请求过于频繁",
        "HTTP 401未授权",
        "HTTP 403禁止访问",
        "HTTP 429.00 CNY",
        "HTTP 4290",
        "429.00 CNY",
        "failure",
    ],
)
async def test_flyai_m3_bounded_stderr(monkeypatch, key, tail):
    limit = 4096
    echo = b"diagnostic-fixture%252Bonly" if key else b"test"
    start = b"x" * (limit - 10) + echo
    # A decimal point or an extra digit can arrive on the next read.
    offset = 8 if tail in ("HTTP 429.00 CNY", "HTTP 4290") else 6
    body = start.ljust(3 * limit - offset, b" ") + tail.encode()
    proc = Process(stderr=body.ljust(1024 * 1024, b" "), code=int(tail == "failure"))
    sizes = []
    read = proc.stderr.read

    async def track(n=-1):
        sizes.append(n)
        return await read(n)

    async def launch(*args, **kwargs):
        return proc

    proc.stderr.read = track
    capture = Mock(wraps=fliggy._exit_error)
    monkeypatch.setattr(fliggy, "_exit_error", capture)
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    cli = CLI("node", "local.cjs", access=fliggy.Access(key))
    error = None
    try:
        await cli.call("search-flight", {})
    except (PermissionError, Limited, base.QueryFailure) as exc:
        error = exc
    assert proc.stderr.at_eof() and sizes and all(0 < n <= limit for n in sizes)
    if tail == "failure":
        assert isinstance(error, base.QueryFailure)
        retained = capture.call_args.args[-1]
        assert len(retained) <= limit
        assert not key or b"diagnostic" not in retained + str(error).encode()
    elif tail.startswith(("HTTP 401", "HTTP 403")):
        assert isinstance(error, PermissionError)
    elif tail.startswith("HTTP 429请"):
        assert isinstance(error, Limited)
    else:
        assert error is None


@pytest.mark.parametrize("short", [False, True], ids=["4096", "short"])
@pytest.mark.parametrize(
    "left,right,expected",
    [
        ("HTTP 429", ". Too Many Requests", "429"),
        ("HTTP 429.", " Too Many Requests", "429"),
        ("HTTP status co", "de: 403 Forbidden", "403"),
        ("HTTP: 4", "01 Unauthorized", "401"),
        ("HTTP", "=429", "429"),
        ("HTTP status=", "403", "403"),
        ("HTTP 42", "9请求过于频繁", "429"),
        ("HTTP 429", "", "429"),
        ("HTTP 429.", "", "429"),
        ("HTTP 429", ".00 CNY", None),
        ("HTTP 429.", "00 CNY", None),
        ("HTTP 429", "0", None),
        ("HTTP 429.", "00 CNY HTTP: 401", "401"),
    ],
)
async def test_flyai_final_stderr_boundaries(left, right, expected, short):
    # Split after left at the end of the second 4096-byte read, or at every byte.
    limit = 4096
    head = b"x" * (limit - 5) + b"mock%252Bcredential"
    prefix = head.ljust(2 * limit - len(left), b" ")
    body = (left + right).encode()
    pieces = [head[:limit], head[limit:], prefix[len(head) :]]
    if short:
        pieces.extend(body[i : i + 1] for i in range(len(body)))
    else:
        pieces = [prefix[:limit], prefix[limit:] + left.encode()]
        if right:
            pieces.append(right.encode())
    sizes = []

    class Pipe:
        async def read(self, n=-1):
            assert 0 < n <= limit
            sizes.append(n)
            return pieces.pop(0) if pieces else b""

    kept, code = await fliggy._read_stderr(Pipe(), fliggy.Access("mock+credential"))
    print("reads", len(sizes), "max", max(sizes), "retained", len(kept), "code", code)
    assert not pieces and not kept and code == expected


async def test_flyai_m3_personal_timeout_reaps_all(monkeypatch):
    class Hanging(Process):
        def kill(self):
            self.returncode = -1

        async def wait(self):
            if self.returncode is None:
                await asyncio.Event().wait()
            return self.returncode

    proc = Hanging(stderr=b"x" * 1048576, code=None)

    async def launch(*args, **kwargs):
        return proc

    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    cli = CLI("node", "local.cjs", access=fliggy.Access("synthetic-only"))
    before = asyncio.all_tasks()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cli.call("search-flight", {}), 0.2)
    assert proc.returncode == -1 and proc.stderr.at_eof()
    assert not asyncio.all_tasks() - before


@pytest.mark.skipif(not shutil.which("node"), reason="Needs local Node for pipe backpressure")
async def test_real_pipes_and_timeout_reap(monkeypatch, tmp_path):
    launch = asyncio.create_subprocess_exec
    processes = []

    async def record(*args, **kwargs):
        proc = await launch(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    entry = tmp_path / "local.cjs"
    entry.write_text(
        """process.stderr.write("x".repeat(1048576));
process.stdout.write(JSON.stringify({status:0,data:"x".repeat(1048576)}));
if (process.argv[2] === "search-train") setInterval(()=>{},1000);
""",
        encoding="utf8",
    )
    cli = CLI(shutil.which("node"), entry)
    result = await asyncio.wait_for(cli.call("search-flight", {}), timeout=8)
    assert len(result["data"]) == 1048576
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cli.call("search-train", {}), timeout=0.8)
    assert len(processes) == 2 and processes[-1].returncode is not None
    assert processes[-1].stdout.at_eof() and processes[-1].stderr.at_eof()


@pytest.mark.parametrize("real", [False, True], ids=["memory", "node"])
@pytest.mark.parametrize("fault", ["stdout", "stderr", "timeout", "cancel"])
async def test_abnormal_pipe_exit_collects_all_tasks(monkeypatch, tmp_path, real, fault):
    node = shutil.which("node")
    if real and not node:
        pytest.skip("Needs local Node for process cleanup")
    entry = tmp_path / "pipes.cjs"
    entry.write_text(
        'process.stderr.write("!");'
        'process.stdout.write(\'{"status":0}\' + " ".repeat(1048576));'
        'process.stderr.write("x".repeat(1048576));setInterval(()=>{},1000);',
        encoding="utf8",
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    errors = []
    before = asyncio.all_tasks()
    processes = []
    create = asyncio.create_subprocess_exec
    primary = OSError("pipe failed")
    deadline = asyncio.timeout(None)
    injected = []
    exited = asyncio.Event()

    class Child(Process):
        def kill(self):
            self.returncode = -1
            exited.set()
            if fault == "timeout":
                raise ProcessLookupError

        async def wait(self):
            await exited.wait()
            return self.returncode

    async def launch(*args, **kwargs):
        try:
            async with asyncio.timeout(15):
                proc = await create(*args, **kwargs) if real else Child(stderr=b"abc", code=None)
                processes.append(proc)
                stream = proc.stderr if fault == "stderr" else proc.stdout
                assert await stream.read(1), "child exited before fault injection"
        except OSError as exc:
            pytest.fail(f"child startup failed before fault injection ({type(exc).__name__})")
        deadline.reschedule(loop.time() + 6)

        async def fail(*args):
            injected.append(fault)
            if fault == "cancel":
                raise asyncio.CancelledError
            if fault == "timeout":
                deadline.reschedule(loop.time())
                with suppress(asyncio.CancelledError):
                    await asyncio.sleep(0.1)
                raise OSError("secondary cleanup failure")
            raise primary

        stream.read = fail
        return proc

    loads = Mock(wraps=json.loads)
    monkeypatch.setattr(fliggy, "json", Mock(loads=loads))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: "Node v22.24.0")
    loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
    try:
        error = {"timeout": TimeoutError, "cancel": asyncio.CancelledError}.get(fault, OSError)
        with pytest.raises(error) as caught:
            async with deadline:
                await CLI(node or "node", entry).call("search-flight", {})
        assert injected == [fault]
        assert deadline.expired() == (fault == "timeout")
        if error is OSError:
            assert caught.value is primary
        loads.assert_not_called()
        assert processes[0].returncode is not None, "child not reaped after injection"
        await asyncio.sleep(0)
        assert not asyncio.all_tasks() - before
        assert errors == []
    finally:
        loop.set_exception_handler(previous)
        for proc in processes:
            if proc.returncode is None:
                if real:
                    proc._transport.close()
                else:
                    exited.set()
                await proc.wait()


async def launch_report(case, tmp_path, monkeypatch):
    entered = []

    async def launch(*args, **kwargs):
        entered.append(args[2])
        if case in ("inner", "batch"):
            await asyncio.Event().wait()
        if case == "failed":
            raise OSError("synthetic")
        return Process()

    runtime = None if case == "rejected" else "Node v22.24.0"
    monkeypatch.setattr(fliggy, "check_node_runtime", lambda _: runtime)
    monkeypatch.setattr(fliggy, "installed", lambda **_: CLI("node", "local.cjs"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(base, "SEARCH_SECONDS", 0.2 if case == "inner" else 8)
    sample = Snapshot(
        query=TripQuery(
            origin="上海",
            destination="成都",
            depart="2027-01-08",
            return_date="2027-01-10",
            out_window="18:30-20:00",
        )
    )
    report = await generate(
        sample,
        enabled={"fliggy.flight"},
        offline=False,
        cache_dir=tmp_path,
        timeout=0.3 if case == "batch" else 2,
    )
    assert len(entered) == {"rejected": 0, "failed": 1, "batch": 1}.get(case, 2)
    return report


@pytest.mark.parametrize("case", ["inner", "batch", "failed", "rejected", "started"])
async def test_launch_progress_survives_generate(case, tmp_path, monkeypatch):
    report = await launch_report(case, tmp_path, monkeypatch)
    assert report.requested_sources == ["fliggy.flight"]
    status = report.provider_status["providers" if case == "batch" else "fliggy.flight.out"]
    assert status.attempts == (None if case == "batch" else 1)
    assert status.calls == (None if case in ("inner", "batch") else int(case == "started"))
    assert status.upstream_window == ("18-20" if case == "started" else None)
    if case in ("inner", "batch"):
        assert status.status == "timeout"


@pytest.mark.skipif(not shutil.which("node") or not os.getenv("CHROME_PATH"), reason="Needs Chrome")
def test_launch_progress_in_offline_reports(tmp_path, monkeypatch):
    from trip_copilot.report import render

    files = []
    for case in ("inner", "batch", "failed", "rejected", "started"):
        report = asyncio.run(launch_report(case, tmp_path / case, monkeypatch))
        file = tmp_path / f"{case}.html"
        file.write_text(render(report), encoding="utf8")
        files.append(str(file))
    program = r"""
const assert = require("node:assert/strict");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright-core");
(async()=>{
    const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,
        args:["--disable-background-networking","--disable-sync"]});
    try {
        const page=await browser.newPage({offline:true,serviceWorkers:"block"});
        await page.route(/^https?:/,route=>route.abort());
        for (const [i,file] of process.argv.slice(1).entries()) {
            await page.goto(pathToFileURL(file).href);
            const row=page.locator(".source").filter({hasText:i===1?"providers":"fliggy.flight.out"});
            const count=i<2?"飞猪 CLI 启动状态未确认":"实际启动飞猪 CLI "+Number(i===4)+" 次";
            const text=await row.innerText();
            const sources=await page.locator("#provider-status").innerText();
            assert.ok(text.includes(count));
            assert.ok((await page.locator("#source-link").getAttribute("title")).includes(count));
            if(i!==1) assert.match(text,/尝试 1 次/);
            if(i<2){
                assert.ok((await page.locator("#issues").innerText()).includes(count));
                assert.doesNotMatch(sources,/调用 0 次|实际启动/);
            }
            if(i===4) assert.match(text,/已下发出发小时 18-20/);
            else assert.doesNotMatch(sources,/出发小时/);
        }
    } finally { await browser.close(); }
})().catch(e=>{console.error(e.message);process.exitCode=1});
"""
    subprocess.run(["node", "-e", program, *files], check=True, timeout=60)
