"""Explicit opt-in collection. Offline replay never starts Node or an HTTP client."""

import asyncio
import os
from contextlib import AsyncExitStack
from pathlib import Path
from time import monotonic

import httpx

from ..cache import Cache
from ..config import InvalidFlyAIKey, channels, secret
from ..models import ProviderStatus, Snapshot
from ..resolver import merge
from . import fliggy, rollinggo_mcp, tuniu
from .base import Runner
from .mcp import Client

ADAPTERS = {"fliggy": fliggy, "tuniu": tuniu, "rollinggo": rollinggo_mcp}


def flyai_access():
    return fliggy.Access(secret("FLYAI_API_KEY"))


async def _run(provider, snapshot, cache, offline, start, allowed, access):
    async with AsyncExitStack() as stack:
        call = None
        if provider == "fliggy" and access is None:
            access = flyai_access()
        if not offline:
            if provider == "fliggy":
                call = fliggy.installed(access=access)
            else:
                key = os.getenv(
                    "TUNIU_ACCESS_TOKEN" if provider == "tuniu" else "ROLLINGGO_API_KEY"
                )
                if key:
                    http = await stack.enter_async_context(
                        httpx.AsyncClient(timeout=4, trust_env=False)
                    )
                    call = Client(http, provider, key).call
        runner = Runner(provider, snapshot.query, cache, offline, call, start, access=access)
        runner.allowed = allowed
        await ADAPTERS[provider].collect(runner)
        return runner


async def collect(
    snapshot: Snapshot,
    *,
    enabled: set[str],
    offline: bool,
    cache_dir: Path,
    flyai: fliggy.Access | None = None,
) -> Snapshot:
    selected = channels(enabled)
    if selected.keys() - ADAPTERS.keys() or (enabled and snapshot.demo):
        raise ValueError("未允许的查询")
    start = monotonic()
    out = snapshot.model_copy(deep=True)
    names = [p for p in ADAPTERS if p in selected]
    if not names:
        return out
    with Cache(cache_dir).batch(offline=offline) as cache:
        results = await asyncio.gather(
            *(
                _run(
                    p,
                    snapshot,
                    cache,
                    offline,
                    start,
                    selected[p],
                    flyai if p == "fliggy" else None,
                )
                for p in names
            ),
            return_exceptions=True,
        )
    for name, result in zip(names, results, strict=True):
        if isinstance(result, InvalidFlyAIKey):
            out.provider_status[name] = ProviderStatus(status="unauthorized", reason=str(result))
        elif isinstance(result, BaseException):
            out.provider_status[name] = ProviderStatus(status="error", reason="来源暂不可用")
        else:
            out.provider_status.update(result.status)
            merge(out, result.offers)
    return out
