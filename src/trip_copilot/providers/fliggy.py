"""Run only an existing FlyAI Node installation, without a shell or npm."""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

from ..models import StayOffer, TransportOffer
from .base import Page, Runner, currency, local, matches, route, rows
from .mcp import check_error

TRAVEL_FLAGS = {"origin", "destination", "dep-date", "journey-type"}
FLAGS = {
    "search-flight": TRAVEL_FLAGS,
    "search-train": TRAVEL_FLAGS,
    "search-hotel": {"dest-name", "poi-name", "check-in-date", "check-out-date"},
}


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
    return CLI(node, path).call


class CLI:
    def __init__(self, node, entry):
        self.command = (node, str(entry))

    async def call(self, tool: str, args: dict):
        if tool not in FLAGS or args.keys() - FLAGS[tool]:
            raise ValueError("未允许的飞猪命令")
        argv = []
        for k, v in args.items():
            if not v or v.startswith("-") or re.search(r"[\x00-\x1f]", v):
                raise ValueError("飞猪参数无效")
            argv.extend(["--" + k, v])
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in (
                "PATH",
                "HOME",
                "USERPROFILE",
                "TMP",
                "TEMP",
                "SYSTEMROOT",
                "LOCALAPPDATA",
                "APPDATA",
                "LANG",
            )
        }
        proc = await asyncio.create_subprocess_exec(
            *self.command,
            tool,
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            data, _ = await proc.communicate()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise RuntimeError("飞猪查询失败")
        result = json.loads(data)
        if result["status"] != 0:
            check_error(result)
        return result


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
        quote = page.quote(
            "fliggy",
            (mode, direction, code, dep.isoformat(), seat, item.get("adultPrice")),
            item.get("adultPrice"),
            unit="person",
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

    page.add_rows(rows(data["data"], "itemList"), parse)


def parse_hotels(page: Page, data, q):
    def parse(item):
        quote = page.quote(
            "fliggy",
            ("hotel", item.get("shId"), item["name"], str(q.checkin), str(q.checkout)),
            item.get("price"),
            currency=currency(data, data["data"], item, default="CNY"),
        )
        page.offers.append(
            StayOffer(quote=quote, hotel=item["name"], checkin=q.checkin, checkout=q.checkout)
        )

    page.add_rows(rows(data["data"], "itemList"), parse)


async def collect(run: Runner):
    q = run.query
    requests = []
    for mode in dict.fromkeys(q.modes):
        tool = "search-flight" if mode == "flight" else "search-train"
        for direction in ("out", "back"):
            origin, dest, date, _ = route(q, direction)
            args = {
                "origin": origin,
                "destination": dest,
                "dep-date": str(date),
                "journey-type": "1",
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
