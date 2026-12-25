"""Run only an existing FlyAI Node installation, without a shell or npm."""

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from ..config import FLIGGY_VERIFIED_NODE_MAJOR
from ..models import StayOffer, TransportOffer
from .base import Page, QueryFailure, Runner, count, currency, local, matches, route, rows
from .mcp import check_error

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
    return {k: os.environ[k] for k in os.environ if k.upper() in allowed}


def check_node_runtime(node: str) -> str | None:
    try:
        result = subprocess.run(
            [node, "-v"],
            env=_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    version = result.stdout.strip()
    if result.returncode or not re.fullmatch(rb"v[0-9]{1,3}\.[0-9]{1,4}\.[0-9]{1,4}", version):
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
        stderr[:4096],
    )
    detail = " ".join(m.decode() for m in dict.fromkeys(markers))[:80]
    if b"UV_HANDLE_CLOSING" in markers or code in (3221226505, -1073740791):
        cause = f"本机运行环境不兼容，请用 node -v 检查并切换到 Node {FLIGGY_VERIFIED_NODE_MAJOR}"
    elif "MODULE_NOT_FOUND" in detail:
        cause = "本机缺少飞猪 CLI 依赖"
    elif any(x in detail for x in ("ECONN", "ENOTFOUND", "ETIMEDOUT", "EAI_AGAIN")):
        cause = "连接飞猪失败，请检查网络"
    else:
        cause = "飞猪 CLI 执行失败"
    return QueryFailure(f"{cause} · {runtime} · 退出码 {code} · {detail or '无公开错误码'}")


def installed():
    node = shutil.which("node")
    if not node:
        return None
    entry = os.getenv("FLIGGY_CLI_PATH")
    if entry:
        path = Path(entry)
    else:
        shim = shutil.which("flyai")
        if not shim:
            return None
        path = Path(shim).resolve()
        if path.suffix.lower() in (".cmd", ".bat", ".ps1", ""):
            path = path.parent / "node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs"
    if (
        not path.is_absolute()
        or not path.is_file()
        or path.suffix.lower() not in (".js", ".cjs", ".mjs")
    ):
        return None
    return CLI(node, path)


class CLI:
    def __init__(self, node, entry):
        self.command = (node, str(entry))
        self.runtime = check_node_runtime(node)

    async def call(self, tool: str, args: dict):
        if tool not in FLAGS or args.keys() - FLAGS[tool]:
            raise ValueError("未允许的飞猪命令")
        if not self.runtime:
            raise QueryFailure("本机 Node 版本检查失败，请运行 node -v 并使用 Node 22")
        argv = []
        for k, v in args.items():
            if k.startswith("dep-hour-") and not re.fullmatch(r"(?:[01]?[0-9]|2[0-3])", v):
                raise ValueError("飞猪出发小时无效")
            if not v or v.startswith("-") or re.search(r"[\x00-\x1f]", v):
                raise ValueError("飞猪参数无效")
            argv.extend(["--" + k, v])
        proc = await asyncio.create_subprocess_exec(
            *self.command,
            tool,
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_environment(),
        )
        try:
            data, stderr = await proc.communicate()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise _exit_error(self.runtime, proc.returncode, stderr or b"")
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


def parse_travel(page: Page, data, q, mode, direction):
    def parse(item):
        (journey,) = rows(item, "journeys")
        if journey.get("journeyType") != "直达":
            page.reason = "无匹配直达班次"
            return
        (seg,) = rows(journey, "segments")
        code = seg["marketingTransportNo"]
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
            reference_quantity=count(item.get("quantity")),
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
        else:
            page.reason = "部分或全部班次不在所选日期与时窗内"

    items = rows(data["data"], "itemList")
    page.upstream_count = len(items)
    page.possibly_truncated = len(items) >= 10 or data["data"].get("hasMore") is True
    page.add_rows(items, parse)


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


async def collect(run: Runner):
    q = run.query
    requests = []
    windows = {}
    for mode in dict.fromkeys(q.modes):
        tool = "search-flight" if mode == "flight" else "search-train"
        for direction in ("out", "back"):
            origin, dest, date, window = route(q, direction)
            start, end = window[:2], window[6:8]
            windows[f"fliggy.{mode}.{direction}"] = f"{start}-{end}"
            args = {
                "origin": origin,
                "destination": dest,
                "dep-date": str(date),
                "journey-type": "1",
                "dep-hour-start": start,
                "dep-hour-end": end,
            }
            requests.append(
                run.request(
                    f"{mode}.{direction}",
                    tool,
                    args,
                    lambda p, d, m=mode, leg=direction: parse_travel(p, d, q, m, leg),
                )
            )
    args = {
        "dest-name": q.destination,
        "check-in-date": str(q.checkin),
        "check-out-date": str(q.checkout),
    }
    if q.hotel_area:
        args["poi-name"] = q.hotel_area
    requests.append(
        run.request("hotel", "search-hotel", args, lambda p, d: parse_hotels(p, d, q), hotel=True)
    )
    await asyncio.gather(*requests)
    for label, status in run.status.items():
        if status.calls or status.upstream_count is not None:
            status.upstream_window = windows.get(label)
        if (
            status.calls
            and isinstance(run.call, CLI)
            and run.call.runtime
            and status.status != "error"
        ):
            status.reason = " · ".join(filter(None, (status.reason, run.call.runtime)))
