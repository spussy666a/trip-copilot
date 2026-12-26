"""Run only an existing FlyAI Node installation, without a shell or npm."""

import asyncio
import json
import os
import re
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path

from ..config import FLIGGY_BUNDLE, FLIGGY_VERIFIED_NODE_MAJOR
from ..models import ProviderStatus, StayOffer, TransportOffer
from .base import Page, QueryFailure, Runner, count, currency, local, matches, route, rows
from .mcp import check_error

STDERR_LIMIT = 4096
TRAVEL_FLAGS = {
    "origin",
    "destination",
    "dep-date",
    "journey-type",
    "dep-hour-start",
    "dep-hour-end",
}
FLAGS = {
    "search-flight": TRAVEL_FLAGS,
    "search-train": TRAVEL_FLAGS,
    "search-hotel": {"dest-name", "poi-name", "check-in-date", "check-out-date"},
}


def _environment():
    allowed = {
        "PATH",
        "HOME",
        "USERPROFILE",
        "TMP",
        "TEMP",
        "SYSTEMROOT",
        "LOCALAPPDATA",
        "APPDATA",
        "LANG",
    }
    return {k: os.environ[k] for k in allowed if k in os.environ}


def check_node_runtime(node: str) -> str | None:
    try:
        result = subprocess.run(
            [node, "-v"],
            env=_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except subprocess.TimeoutExpired:
        raise QueryFailure("本机 Node 版本预检超时，请检查 node -v") from None
    except OSError:
        raise QueryFailure("本机 Node 版本预检无法启动，请检查 node -v") from None
    if result.returncode:
        raise QueryFailure(f"本机 Node 版本预检失败，node -v 退出码 {result.returncode}")
    version = result.stdout.strip()
    if not re.fullmatch(rb"v[0-9]{1,3}\.[0-9]{1,4}\.[0-9]{1,4}", version):
        return None
    label = "Node " + version.decode()
    if int(version[1:].split(b".")[0]) != FLIGGY_VERIFIED_NODE_MAJOR:
        label += f"（兼容性未验证，建议使用 Node {FLIGGY_VERIFIED_NODE_MAJOR}）"
    return label


def _exit_error(runtime: str, code: int, stderr: bytes) -> QueryFailure:
    markers = re.findall(
        rb"\b(?:UV_HANDLE_CLOSING|ERR_MODULE_NOT_FOUND|MODULE_NOT_FOUND|ECONNRESET|"
        rb"ECONNREFUSED|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|UND_ERR_CONNECT_TIMEOUT|"
        rb"ERR_TLS_CERT_ALTNAME_INVALID|ERR_INVALID_ARG_TYPE|ERR_UNSUPPORTED_NODE_MODULES_TYPE_STRIPPING)\b",
        stderr[:STDERR_LIMIT],
    )
    detail = " ".join(m.decode() for m in dict.fromkeys(markers))[:80]
    if b"UV_HANDLE_CLOSING" in markers:
        cause = "本机 Node 运行异常，请核对飞猪 CLI 兼容性"
    elif "MODULE_NOT_FOUND" in detail:
        cause = "本机缺少飞猪 CLI 依赖"
    elif any(x in detail for x in ("ECONN", "ENOTFOUND", "ETIMEDOUT", "EAI_AGAIN")):
        cause = "连接飞猪失败，请检查网络"
    else:
        cause = "飞猪 CLI 异常退出"
    return QueryFailure(f"{cause} · {runtime} · 退出码 {code} · {detail or '无公开错误码'}")


def _tools():
    return Path.home() / ".trip-copilot" / "tools"


def _entry():
    if "FLIGGY_CLI_PATH" in os.environ:
        return Path(os.environ["FLIGGY_CLI_PATH"])
    candidates = [_tools() / FLIGGY_BUNDLE]
    if appdata := os.getenv("APPDATA"):
        candidates.append(Path(appdata) / "npm" / FLIGGY_BUNDLE)
    if shim := shutil.which("flyai"):
        path = Path(shim).resolve()
        candidates.append(
            path if path.suffix.lower() in (".js", ".cjs", ".mjs") else path.parent / FLIGGY_BUNDLE
        )
    return next((p for p in candidates if p.is_absolute() and p.is_file()), None)


def installed():
    """An explicit path is authoritative. Never execute a shell shim or install a package."""
    try:
        entry = _entry()
        if (
            not entry
            or not entry.is_absolute()
            or not entry.is_file()
            or entry.suffix.lower() not in (".js", ".cjs", ".mjs")
        ):
            raise QueryFailure("飞猪 CLI 入口缺失或无效，请核对 FLIGGY_CLI_PATH 绝对路径")
        if "FLIGGY_NODE_PATH" in os.environ:
            node = Path(os.environ["FLIGGY_NODE_PATH"])
        else:
            node = _tools() / "node22" / ("node.exe" if os.name == "nt" else "bin/node")
            if not node.is_file():
                node = Path(shutil.which("node22") or shutil.which("node") or "")
        if (
            not node.is_absolute()
            or not node.is_file()
            or not os.access(node, os.X_OK)
            or (os.name == "nt" and node.suffix.lower() != ".exe")
        ):
            raise QueryFailure("找不到可执行的 Node 22，请核对 FLIGGY_NODE_PATH 绝对路径")
    except (OSError, ValueError, RuntimeError) as exc:
        reason = str(exc) if isinstance(exc, QueryFailure) else "飞猪本机工具路径无效"
        return CLI(None, None, error=reason)
    cli = CLI(str(node), entry)
    if cli.runtime and not cli.runtime.startswith(f"Node v{FLIGGY_VERIFIED_NODE_MAJOR}."):
        cli.preflight_error = f"版本预检不兼容 · {cli.runtime}，请设置 FLIGGY_NODE_PATH"
        cli.runtime = None
    return cli


async def _read_stderr(stream: asyncio.StreamReader) -> bytes:
    prefix = bytearray()
    while chunk := await stream.read(STDERR_LIMIT):
        if len(prefix) < STDERR_LIMIT:
            prefix.extend(chunk[: STDERR_LIMIT - len(prefix)])
    return bytes(prefix)


async def _reap(proc, tasks):
    if proc.returncode is None:
        with suppress(OSError):
            proc.kill()
    for task in tasks:
        task.cancel()
    if isinstance(proc, asyncio.subprocess.Process):
        # A paused pipe can keep wait() blocked even after the child exits.
        with suppress(OSError):
            proc._transport.close()
    await asyncio.gather(*tasks, return_exceptions=True)
    await proc.wait()


class CLI:
    def __init__(self, node, entry, *, error=None):
        self.command = (node, str(entry))
        if error:
            self.preflight_error = error
            self.runtime = None
            return
        self.preflight_error = "本机 Node 版本预检未识别版本号，请检查 node -v"
        try:
            self.runtime = check_node_runtime(node)
        except QueryFailure as exc:
            self.runtime = None
            self.preflight_error = str(exc)

    async def call(self, tool: str, args: dict, *, status: ProviderStatus | None = None):
        if tool not in FLAGS or args.keys() - FLAGS[tool]:
            raise ValueError("未允许的飞猪命令")
        if not self.runtime:
            raise QueryFailure(self.preflight_error)
        argv = []
        for k, v in args.items():
            if k.startswith("dep-hour-") and not re.fullmatch(r"(?:[01]?[0-9]|2[0-3])", v):
                raise ValueError("飞猪出发小时无效")
            if not v or v.startswith("-") or re.search(r"[\x00-\x1f]", v):
                raise ValueError("飞猪参数无效")
            argv.extend(["--" + k, v])
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command,
                tool,
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_environment(),
            )
        except (asyncio.CancelledError, TimeoutError):
            if status is not None:
                status.calls = None
            raise
        tasks = []
        try:
            if status is not None and status.calls is not None:
                status.calls += 1
            tasks.append(asyncio.create_task(proc.stdout.read()))
            tasks.append(asyncio.create_task(_read_stderr(proc.stderr)))
            tasks.append(asyncio.create_task(proc.wait()))
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            data, stderr, code = (task.result() for task in tasks)
        except BaseException:
            cleanup = asyncio.gather(_reap(proc, tasks), return_exceptions=True)
            while not cleanup.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise
        if code:
            raise _exit_error(self.runtime, code, stderr)
        result = json.loads(data)
        if result["status"] != 0:
            try:
                check_error(result)
            except RuntimeError:
                raise QueryFailure("飞猪上游接口报错，未采用报价") from None
        return result

    __call__ = call


def _price(item):
    return next(
        (
            item[k]
            for k in ("adultPrice", "ticketPrice", "price")
            if item.get(k) is not None and str(item[k]).strip()
        ),
        None,
    )


def parse_travel(page: Page, data, q, mode, direction, *, probe=False):
    ticket_example = ""

    def parse(item):
        nonlocal ticket_example
        (journey,) = rows(item, "journeys")
        if journey.get("journeyType") != "直达":
            page.reason = "无匹配直达班次"
            return
        (seg,) = rows(journey, "segments")
        code = seg["marketingTransportNo"]
        if probe and mode == "rail" and not re.fullmatch(r"G[0-9]+", code):
            return
        if mode == "rail" and not code.startswith(("G", "D", "C")):
            page.reason = "无匹配高铁或动车"
            return
        if any(
            real and real.rstrip("市") != expected.rstrip("市")
            for real, expected in zip(
                (seg.get("depCityName"), seg.get("arrCityName")),
                route(q, direction)[:2],
                strict=True,
            )
        ):
            page.reason = "城市不匹配"
            return
        dep, arr = local(seg["depDateTime"]), local(seg["arrDateTime"])
        seat = seg.get("seatClassName")
        price = _price(item)
        quantity = item.get("quantity")
        if mode == "rail" and seat:
            quantity = seg.get("quantity", quantity)
        quote = page.quote(
            "fliggy",
            (
                mode,
                direction,
                code,
                seg["depStationName"],
                dep.isoformat(),
                seg["arrStationName"],
                arr.isoformat(),
                seat,
                price,
            ),
            price,
            unit="person",
            reference_quantity=count(quantity),
            currency=currency(data, data["data"], item, journey, seg, default="CNY"),
        )
        offer = TransportOffer(
            quote=quote,
            direction=direction,
            mode=mode,
            code=code,
            seat=seat,
            origin=seg["depStationName"],
            destination=seg["arrStationName"],
            depart_at=dep,
            arrive_at=arr,
        )
        if matches(offer, q):
            page.offers.append(offer)
            if (
                probe
                and mode == "flight"
                and not ticket_example
                and quote.amount_fen
                and price == item.get("ticketPrice")
                and re.fullmatch(r"[A-Z0-9]{2}[0-9]{3,4}", code)
            ):
                ticket_example = f"{code} · ticketPrice {quote.amount_fen / 100:.2f} 元，仅供参考"
        else:
            page.reason = "部分或全部班次不在所选日期与时窗内"

    items = rows(data["data"], "itemList")
    page.upstream_count = len(items)
    page.possibly_truncated = len(items) >= 10 or data["data"].get("hasMore") is True
    page.add_rows(items, parse)
    if ticket_example:
        page.reason = " · ".join(filter(None, (page.reason, ticket_example)))


def parse_hotels(page: Page, data, q):
    def parse(item):
        quote = page.quote(
            "fliggy",
            ("hotel", item.get("shId"), item["name"], str(q.checkin), str(q.checkout)),
            _price(item),
            reference_quantity=count(item.get("quantity")),
            currency=currency(data, data["data"], item, default="CNY"),
        )
        page.offers.append(
            StayOffer(quote=quote, hotel=item["name"], checkin=q.checkin, checkout=q.checkout)
        )

    page.add_rows(rows(data["data"], "itemList"), parse)


def _travel_request(run: Runner, mode, direction):
    q = run.query
    origin, dest, date, window = route(q, direction)
    start, end = window[:2], window[6:8]
    return run.request(
        f"{mode}.{direction}",
        "search-flight" if mode == "flight" else "search-train",
        {
            "origin": origin,
            "destination": dest,
            "dep-date": str(date),
            "journey-type": "1",
            "dep-hour-start": start,
            "dep-hour-end": end,
        },
        lambda p, d: parse_travel(p, d, q, mode, direction, probe=run.probe),
        track_launch=isinstance(run.call, CLI),
        upstream_window=f"{start}-{end}",
    )


async def collect(run: Runner):
    q = run.query
    if run.probe:
        for mode in ("flight", "rail"):
            page = await _travel_request(run, mode, "out")
            if page is None or run.status[f"fliggy.{mode}.out"].status in ("invalid", "expired"):
                break
    else:
        requests = [
            _travel_request(run, mode, direction)
            for mode in dict.fromkeys(q.modes)
            for direction in ("out", "back")
        ]
        args = {
            "dest-name": q.destination,
            "check-in-date": str(q.checkin),
            "check-out-date": str(q.checkout),
        }
        if q.hotel_area:
            args["poi-name"] = q.hotel_area
        requests.append(
            run.request(
                "hotel",
                "search-hotel",
                args,
                lambda p, d: parse_hotels(p, d, q),
                hotel=True,
                track_launch=isinstance(run.call, CLI),
            )
        )
        await asyncio.gather(*requests)
    for status in run.status.values():
        if (
            status.calls
            and isinstance(run.call, CLI)
            and run.call.runtime
            and status.status != "error"
        ):
            status.reason = " · ".join(filter(None, (status.reason, run.call.runtime)))
