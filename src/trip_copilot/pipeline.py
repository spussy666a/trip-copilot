"""One validation boundary and one deadline for all optional queries."""

import asyncio
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from time import monotonic

from .config import channels, secret
from .models import CN, ProviderStatus, Snapshot, TripQuery, TripReportPayload


async def probe(provider: str, depart: date) -> TripReportPayload | None:
    """Single-source live search. No input data, cache, return leg or hotel."""
    from .engine.combine import build_report
    from .providers import fliggy, mcp, tuniu
    from .providers.base import Runner
    from .resolver import merge

    if provider not in ("fliggy", "tuniu") or depart <= datetime.now(CN).date():
        raise ValueError("单向实查仅允许未来日期和指定来源")
    # v2 needs a return date even for a report containing only outbound offers.
    query = TripQuery(
        origin="上海", destination="成都", depart=depart, return_date=depart + timedelta(days=1)
    )
    snapshot = Snapshot(query=query)
    key = secret("TUNIU_API_KEY") if provider == "tuniu" else None
    if provider == "tuniu" and not key:
        return None
    if key is not None and not mcp.valid_api_key(key):
        snapshot.provider_status["tuniu.flight.out"] = ProviderStatus(
            status="unauthorized", calls=0, reason="凭据格式无效，未发起查询"
        )
    else:
        if provider == "tuniu":
            call = partial(mcp.tuniu_search, api_key=key)
            collect = tuniu.probe
        else:
            call = fliggy.installed()
            collect = fliggy.collect
        run = Runner(provider, query, None, False, call, monotonic(), probe=True)
        run.allowed = {"flight", "rail"}
        await collect(run)
        snapshot.provider_status.update(run.status)
        merge(snapshot, run.offers)
    flight = snapshot.provider_status[f"{provider}.flight.out"]
    flight.reason = " · ".join(filter(None, ("单向仅查去程，未查返程和住宿", flight.reason)))
    report = build_report(snapshot, datetime.now(CN))
    report.requested_sources = [f"{provider}.flight", f"{provider}.rail"]
    report.issues = [
        "单向实查上海至成都，仅查去程航班和 G 字头列车首页。返程与住宿日期为格式占位，未查询。",
        "请展开单项候选。票价和各席余量仅供参考，未核实全团同价库存。",
    ]
    return report


async def generate(
    snapshot: Snapshot,
    *,
    enabled: set[str],
    offline: bool,
    cache_dir: Path,
    routes=(),
    timeout: float = 14.0,
) -> TripReportPayload:
    from .engine.combine import build_report
    from .providers import collect
    from .providers.amap import collect_routes

    if snapshot.demo and enabled:
        raise ValueError("演示不能启用在线查询")
    selected = channels(enabled)
    requested = sorted(
        provider if provider == "amap" else f"{provider}.{part}"
        for provider, parts in selected.items()
        for part in parts
        if part not in ("flight", "rail") or part in snapshot.query.modes
    )
    current = snapshot.model_copy(deep=True)
    if not snapshot.demo:
        sources = enabled - {"amap"}
        if sources:

            async def pull():
                return await collect(
                    snapshot.model_copy(deep=True),
                    enabled=sources,
                    offline=offline,
                    cache_dir=cache_dir,
                )

            async def drive():
                return await collect_routes(snapshot.model_copy(deep=True), routes)

            tasks = {"providers": asyncio.create_task(pull())}
            if routes and "amap" in enabled and not offline:
                tasks["amap"] = asyncio.create_task(drive())
            _, pending = await asyncio.wait(tasks.values(), timeout=timeout)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for name, t in tasks.items():
                if t in pending or t.cancelled():
                    current.provider_status[name] = ProviderStatus(
                        status="timeout", reason="已到查询时限，保留手填与已返回结果"
                    )
                elif t.exception():
                    current.provider_status[name] = ProviderStatus(
                        status="error", reason="查询未完成，请检查来源版本或配置"
                    )
                elif name == "providers":
                    current = t.result()
                else:
                    current.transfers = t.result().transfers
                    current.provider_status.update(t.result().provider_status)
        elif routes and "amap" in enabled and not offline:
            try:
                await asyncio.wait_for(collect_routes(current, routes), timeout)
            except TimeoutError:
                current.provider_status["amap"] = ProviderStatus(
                    status="timeout", reason="接驳查询超时"
                )
        for provider in ("fliggy", "tuniu", "rollinggo", "amap"):
            if provider not in selected and not any(
                x.quote.source == provider
                for x in (*current.transports, *current.stays, *current.bundles)
            ):
                current.provider_status.setdefault(
                    provider, ProviderStatus(status="disabled", reason="未启用")
                )
        current = Snapshot.model_validate(current.model_dump())
    report = build_report(current, datetime.now(CN))
    report.requested_sources = requested
    if not report.transports:
        report.issues.append("没有交通候选，请核对日期、时窗和已启用来源。")
    if not report.stays:
        report.issues.append("没有房型候选，可手填指定日期的具体房价计划。")
    if report.legacy:
        report.issues.append("旧版演示仅含去程和住宿，缺少返程，金额为小计。")
    return report
