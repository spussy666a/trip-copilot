"""One validation boundary and one deadline for all optional queries."""

import asyncio
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from time import monotonic

from .config import channels, secret
from .models import CN, ProviderStatus, Snapshot, TripQuery, TripReportPayload


async def probe(
    provider: str,
    depart: date,
    *,
    require_key=False,
    checkin: date | None = None,
    checkout: date | None = None,
) -> TripReportPayload | None:
    """Single-source search. An explicit stay enables one additional FlyAI call."""
    from .engine.combine import build_report
    from .providers import fliggy, mcp, tuniu
    from .providers.base import Runner
    from .resolver import merge

    if provider not in ("fliggy", "tuniu") or depart <= datetime.now(CN).date():
        raise ValueError("单向实查仅允许未来日期和指定来源")
    if (
        (checkin is None) != (checkout is None)
        or provider != "fliggy"
        and (checkout or require_key)
    ):
        raise ValueError("飞猪住宿需同时指定入住和离店日期")
    # v2 needs a return date even for a report containing only outbound offers.
    query = TripQuery(
        origin="上海",
        destination="成都",
        depart=depart,
        return_date=checkout or depart + timedelta(days=1),
        checkin=checkin,
        checkout=checkout,
    )
    snapshot = Snapshot(query=query)
    key = secret("TUNIU_API_KEY" if provider == "tuniu" else "FLYAI_API_KEY")
    if (provider == "tuniu" or require_key) and not key:
        return None
    if provider == "tuniu" and not mcp.valid_api_key(key):
        snapshot.provider_status["tuniu.flight.out"] = ProviderStatus(
            status="unauthorized", calls=0, reason="凭据格式无效，未发起查询"
        )
    else:
        access = None
        if provider == "tuniu":
            call = partial(mcp.tuniu_search, api_key=key)
            collect = tuniu.probe
        else:
            access = fliggy.Access(key)
            call = fliggy.installed(access=access, probe=True)
            collect = fliggy.collect
        run = Runner(provider, query, None, False, call, monotonic(), probe=True, access=access)
        run.allowed = {"flight", "rail"}
        if checkout:
            run.allowed.add("hotel")
        await collect(run)
        snapshot.provider_status.update(run.status)
        merge(snapshot, run.offers)
    flight = snapshot.provider_status[f"{provider}.flight.out"]
    scope = "仅查去程，未查返程" if checkout else "单向仅查去程，未查返程和住宿"
    flight.reason = " · ".join(filter(None, (scope, flight.reason)))
    report = build_report(snapshot, datetime.now(CN))
    report.requested_sources = [f"{provider}.flight", f"{provider}.rail"]
    report.issues = [
        "单向实查上海至成都，仅查去程航班和 G 字头列车首页。返程与住宿日期为格式占位，未查询。",
        "请展开单项候选。票价和各席余量仅供参考，未核实全团同价库存。",
    ]
    if checkout:
        report.requested_sources.append("fliggy.hotel")
        report.issues = [
            f"{depart} 上海至成都单向，仅查首页直达航班和 G 字头列车，未查返程。"
            f"成都酒店查询范围为 {checkin} 入住至 {checkout} 离店。",
            "票价仅供参考，航段余量不代表同价库存，列车余量未知时不能推断有票或售罄。",
            "酒店展示价仅供参考，计价单位、房型、税费、可订库存和整段含税总价均未知。",
        ]
    report.issues.insert(0, "缺返程，请运行 plan 往返查询。")
    return report


async def generate(
    snapshot: Snapshot,
    *,
    enabled: set[str],
    offline: bool,
    cache_dir: Path,
    routes=(),
    timeout: float | None = None,
    require_key: bool = False,
) -> TripReportPayload | None:
    from .engine.combine import build_report
    from .providers import collect, flyai_access
    from .providers.amap import collect_routes

    if snapshot.demo and enabled:
        raise ValueError("演示不能启用在线查询")
    selected = channels(enabled)
    if require_key and ("fliggy" not in selected or offline):
        raise ValueError("需要飞猪在线查询")
    if timeout is None:
        timeout = 45.0 if "fliggy" in selected else 14.0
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
            # Validate this run before starting any tasks. A replay's old status is only data.
            access = flyai_access() if "fliggy" in selected else None

            if require_key and not access.key:
                return None

            async def pull():
                return await collect(
                    snapshot.model_copy(deep=True),
                    enabled=sources,
                    offline=offline,
                    cache_dir=cache_dir,
                    flyai=access,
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
    report.require_key = require_key
    if not report.transports:
        report.issues.append("没有交通候选，请核对日期、时窗和已启用来源。")
    if not report.stays:
        report.issues.append("没有房型候选，可手填指定日期的具体房价计划。")
    if report.legacy:
        report.issues.append("旧版演示仅含去程和住宿，缺少返程，金额为小计。")
    return report
