"""One validation boundary and one deadline for all optional queries."""

import asyncio
from datetime import datetime
from pathlib import Path

from .config import channels
from .models import CN, ProviderStatus, Snapshot, TripReportPayload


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
