"""Optional driving estimates. Only explicitly supplied GCJ-02 points leave this process."""

import asyncio
import json
import math
import os
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
from pydantic import Field

from ..cache import Cache, digest
from ..config import DEFAULT_CACHE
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
    items = json.loads(data)
    if not isinstance(items, list) or not 1 <= len(items) <= 4:
        raise ValueError("routes 只支持一次行程的 1 至 4 段")
    transfers = list(s.transfers)
    routes = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("接驳格式不符")
        if item.get("slot") in ("out_end", "back_start"):
            ticket = next((t for t in s.transports if t.quote.id == item.get("transport_id")), None)
            room = next((h for h in s.stays if h.quote.id == item.get("stay_id")), None)
            if ticket and room:
                points = (
                    (ticket.destination_gcj02, room.gcj02)
                    if item["slot"] == "out_end"
                    else (room.gcj02, ticket.origin_gcj02)
                )
                item.setdefault("origin", points[0])
                item.setdefault("destination", points[1])
        r = Route.model_validate(item)
        r.coordinates()
        routes.append(r)
        transfers.append(Transfer(slot=r.slot, transport_id=r.transport_id, stay_id=r.stay_id))
    Snapshot.model_validate({**s.model_dump(), "transfers": transfers})
    return routes


def estimate(route: Route, data: dict, now: datetime) -> Transfer:
    if str(data["status"]) != "1":
        raise ValueError("高德未返回可用路径")
    info = data["route"]
    raw = info["paths"][0]["cost"]["duration"]
    if type(raw) not in (str, int) or not str(raw).isascii() or not str(raw).isdigit():
        raise ValueError("无效的路径时间")
    seconds = int(raw)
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


async def collect_routes(
    s: Snapshot, routes: list[Route], *, transport=None, cache_dir=DEFAULT_CACHE, offline=False
) -> Snapshot:
    key = None if offline else os.environ.get("TRIP_AMAP_KEY")
    enabled = not offline and (key or isinstance(transport, httpx.MockTransport))
    pending = []
    now = datetime.now(CN)
    with Cache(cache_dir).batch(offline=offline) as cache:
        for route in routes:
            name = f"amap.{route.slot}"
            if name in s.provider_status:
                name += f".{len(s.provider_status)}"
            s.provider_status[name] = ProviderStatus(status="cache_miss", reason="接驳缓存未命中")
            identifier = digest("amap-driving-v1", route.model_dump(mode="json"))
            cached = cache.read(identifier)
            if cached:
                try:
                    item = Transfer.model_validate_json(cached)
                    if (
                        item.observed_at
                        and timedelta() <= now - item.observed_at < timedelta(minutes=10)
                        and item.slot == route.slot
                        and item.transport_id == route.transport_id
                        and item.stay_id == route.stay_id
                        and item.cars == route.cars
                        and item.minutes
                        and item.unit == "car"
                        and item.source == "高德 · 驾车估计"
                        and item.estimated
                    ):
                        s.transfers.append(item)
                        s.provider_status[name] = ProviderStatus(
                            status="cached",
                            observed_at=item.observed_at,
                            reason="接驳估算缓存"
                            if item.amount_fen is not None
                            else "耗时缓存，车费待核",
                        )
                        continue
                except ValueError:
                    pass
            if enabled:
                pending.append((name, route, identifier))
            elif not offline:
                s.provider_status[name] = ProviderStatus(
                    status="disabled", reason="高德未配置，保留手填接驳"
                )
        if not pending:
            return s
        async with httpx.AsyncClient(
            timeout=3, trust_env=False, transport=transport, follow_redirects=False
        ) as client:

            async def fetch(name, route, identifier):
                try:
                    start, end = route.coordinates()
                    resp = await client.get(
                        "https://restapi.amap.com/v5/direction/driving",
                        params={
                            "origin": start,
                            "destination": end,
                            "show_fields": "cost",
                            "key": key,
                        },
                    )
                    if resp.status_code == 429:
                        s.provider_status[name] = ProviderStatus(
                            status="limited", reason="HTTP 429 · 本段限流，耗时和车费待核", calls=1
                        )
                        return
                    resp.raise_for_status()
                    item = estimate(route, resp.json(), datetime.now(CN))
                    s.transfers.append(item)
                    cache.queue(identifier, item.model_dump_json())
                    result = ProviderStatus(
                        status="ok" if item.amount_fen is not None else "partial",
                        reason="接驳按车估算"
                        if item.amount_fen is not None
                        else "只返回耗时，车费待核",
                        observed_at=item.observed_at,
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

            await asyncio.gather(*(fetch(*item) for item in pending))
    return s
