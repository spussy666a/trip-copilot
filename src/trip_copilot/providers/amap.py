"""Optional driving estimates. Only explicitly supplied GCJ-02 points leave this process."""

import asyncio
import math
import os
from datetime import datetime
from decimal import Decimal

import httpx
from pydantic import Field, TypeAdapter

from ..models import CN, Key, ProviderStatus, Record, Slot, Snapshot, Transfer


class Route(Record):
    slot: Slot
    origin: tuple[float, float]
    destination: tuple[float, float]
    transport_id: Key | None = None
    stay_id: Key | None = None
    cars: int = Field(default=1, gt=0, le=99)

    def coordinates(self):
        results = []
        for x, y in (self.origin, self.destination):
            if not (73 <= x <= 136 and 3 <= y <= 54):
                raise ValueError("routes 仅支持境内经纬度")
            results.append(f"{x:.6f},{y:.6f}")
        return results


def validate_routes(data: bytes, s: Snapshot) -> list[Route]:
    routes = TypeAdapter(list[Route]).validate_json(data)
    if not 1 <= len(routes) <= 4:
        raise ValueError("routes 只支持一次行程的 1 至 4 段")
    transfers = list(s.transfers)
    for r in routes:
        r.coordinates()
        transfers.append(Transfer(slot=r.slot, transport_id=r.transport_id, stay_id=r.stay_id))
    Snapshot.model_validate({**s.model_dump(), "transfers": transfers})
    return routes


def estimate(route: Route, data: dict, now: datetime) -> Transfer:
    if str(data["status"]) != "1":
        raise ValueError("高德未返回可用路径")
    info = data["route"]
    seconds = int(info["paths"][0]["cost"]["duration"])
    if seconds <= 0:
        raise ValueError("无效的路径时间")
    value = info.get("taxi_cost")
    fare = None
    if value not in (None, "", []):
        amount = Decimal(str(value))
        if amount.is_finite() and amount > 0:
            fare = math.ceil(amount * 100)
    return Transfer(
        slot=route.slot,
        transport_id=route.transport_id,
        stay_id=route.stay_id,
        source="高德 · 驾车估计",
        observed_at=now,
        minutes=math.ceil(seconds / 60),
        cars=route.cars,
        amount_fen=fare,
        estimated=True,
    )


async def collect_routes(s: Snapshot, routes: list[Route], *, transport=None) -> Snapshot:
    key = os.environ.get("TRIP_AMAP_KEY")
    if not key:
        s.provider_status["amap"] = ProviderStatus(
            status="disabled", reason="高德未配置，保留手填接驳"
        )
        return s
    async with httpx.AsyncClient(
        timeout=3, trust_env=False, transport=transport, follow_redirects=False
    ) as client:

        async def fetch(route):
            name = f"amap.{route.slot}"
            try:
                start, end = route.coordinates()
                resp = await client.get(
                    "https://restapi.amap.com/v5/direction/driving",
                    params={"origin": start, "destination": end, "show_fields": "cost", "key": key},
                )
                resp.raise_for_status()
                now = datetime.now(CN)
                item = estimate(route, resp.json(), now)
                s.transfers.append(item)
                result = ProviderStatus(
                    status="ok" if item.amount_fen is not None else "partial",
                    reason="接驳按车估算"
                    if item.amount_fen is not None
                    else "只返回耗时，车费待核",
                    observed_at=now,
                    calls=1,
                )
            except (httpx.TimeoutException, TimeoutError):
                result = ProviderStatus(status="timeout", reason="路径查询超时", calls=1)
            except (
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                ArithmeticError,
                AttributeError,
            ):
                result = ProviderStatus(status="error", reason="接驳缺失，请手填核实", calls=1)
            s.provider_status[name] = result

        await asyncio.gather(*(fetch(r) for r in routes))
    return s
