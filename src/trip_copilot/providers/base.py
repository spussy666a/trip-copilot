"""Single boundary for cache freshness, deadlines and per-capability diagnostics."""

import asyncio
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

import httpx
from pydantic import AwareDatetime

from ..cache import Cache, digest
from ..models import (
    CN,
    HourWindow,
    ProviderStatus,
    Quote,
    Record,
    StayOffer,
    TransportOffer,
    TripQuery,
)
from .mcp import Limited, check_http_denial

SEARCH_SECONDS = 8
TOTAL_SECONDS = 13
PROBE_SECONDS = 20
PARSE_ERRORS = (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError)


class QueryFailure(RuntimeError):
    """Safe channel diagnostic produced by a provider adapter."""


def local(value: str) -> datetime:
    if not isinstance(value, str) or len(value) < 16:
        raise ValueError("需要完整日期时间")
    d = datetime.fromisoformat(value)
    return d.astimezone(CN) if d.tzinfo else d.replace(tzinfo=CN)


def count(value) -> int | None:
    return int(value) if re.fullmatch(r"[0-9]{1,12}", str(value).strip()) else None


def currency(*levels: dict, default: str | None = None) -> str | None:
    """Resolve only consistent currencies. An explicit conflict defeats any default."""
    values = [part[k] for part in levels for k in ("currency", "currencyCode") if k in part]
    if not values:
        return default
    first = values[0]
    if (
        isinstance(first, str)
        and re.fullmatch("[A-Z]{3}", first)
        and all(x == first for x in values)
    ):
        return first
    return None


def rows(data: dict, key: str) -> list:
    result = data[key]
    if not isinstance(result, list):
        raise ValueError(key)
    return result


def route(q: TripQuery, direction: str):
    if direction == "out":
        return q.origin, q.destination, q.depart, q.out_window
    return q.destination, q.origin, q.return_date, q.back_window


def matches(offer: TransportOffer, q: TripQuery):
    _, _, day, window = route(q, offer.direction)
    dep = offer.depart_at.astimezone(CN)
    return dep.date() == day and window[:5] <= dep.strftime("%H:%M") <= window[6:]


def refundable(policy: str | None):
    if policy in ("不可取消", "不可免费取消", "不可退"):
        return False
    if policy == "免费取消":
        return True
    return None


def quote_id(provider, identity):
    return provider + "-" + digest(identity)[:24]


class Page(Record):
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    offers: list[TransportOffer | StayOffer] = []
    hotel_ids: list[int] = []
    skipped: int = 0
    reason: str = ""
    upstream_window: HourWindow | None = None
    upstream_count: int | None = None
    possibly_truncated: bool = False

    def quote(self, provider, identity, price, *, currency=None, **kwargs) -> Quote:
        if price is not None and type(price) not in (float, int, str):
            raise ValueError("价格格式")
        if currency != "CNY":
            kwargs.update(basis="lead", tax_fen=None)
        return Quote(
            id=quote_id(provider, identity),
            source=provider,
            observed_at=self.observed_at,
            expires_at=self.expires_at,
            currency=currency,
            raw_price=str(price) if price is not None else None,
            **kwargs,
        )

    def add_rows(self, items, parse):
        """One malformed item must not discard valid siblings."""
        for item in items:
            try:
                parse(item)
            except PARSE_ERRORS:
                self.skipped += 1

    def status(self, cached=False) -> ProviderStatus:
        missing = set()
        for offer in self.offers:
            q = offer.quote
            if q.basis == "lead" or q.amount_fen is None:
                missing.add("可核对报价")
            if q.available is None:
                missing.add("同价余量")
            if q.currency != "CNY":
                missing.add("人民币币种")
            if q.tax_included is not True and q.tax_fen is None:
                missing.add("税费")
        status = "cached" if cached else "ok"
        reason = self.reason
        if not self.offers:
            status = "empty"
            reason = reason or "来源未返回候选"
        if self.skipped:
            status = "partial" if self.offers else "invalid"
            reason = f"有 {self.skipped} 条数据格式不明或缺字段"
        if self.expires_at <= datetime.now(CN):
            status = "expired"
            reason = "缓存已过期，仅供复盘"
        return ProviderStatus(
            status=status,
            reason=reason,
            observed_at=self.observed_at,
            missing_fields=sorted(missing),
            upstream_window=self.upstream_window,
            upstream_count=self.upstream_count,
            possibly_truncated=self.possibly_truncated,
        )


class Runner:
    def __init__(
        self,
        provider: str,
        query: TripQuery,
        cache: Cache | None,
        offline: bool,
        call,
        started: float,
        *,
        probe: bool = False,
        access=None,
    ):
        if probe and (offline or cache is not None):
            raise ValueError("单向实查禁止混入缓存")
        self.probe = probe
        self.probe_limit = 3 if provider == "fliggy" else 2
        self.access = access
        self.provider = provider
        self.allowed: set[str] | None = None
        self.query = query
        self.cache = cache
        self.offline = offline
        self.call = call
        self.started = started
        self.status = {}
        self.offers = []
        self.blocked = None
        self.quota = None
        alias = os.getenv(provider.upper() + "_ACCOUNT_ALIAS") or "default"
        self.account = digest(provider, alias)
        if access is not None:
            self.account = digest(provider, alias, access.scope)
        self.query_key = digest("v2", self.account, query.model_dump(mode="json"))

    def _reserve(self):
        if self.provider == "tuniu":
            first = self.quota is None
            if first:
                self.quota = Cache(Path.home() / ".trip-copilot")
            if first and self.probe:
                retry, remaining = self.quota.reserve_with_remaining(self.account)
                # An expiring window must not expand this run's initial budget.
                self.probe_limit = 0 if retry is not None else min(2, 1 + remaining)
            else:
                retry = self.quota.reserve(self.account)
            if retry is not None:
                raise Limited(until=datetime.fromtimestamp(retry, CN))

    async def _fetch(self, tool, args, deadline, status):
        for trial in range(1 if self.probe else 2):
            if monotonic() >= deadline:
                raise TimeoutError
            self._reserve()
            try:
                async with asyncio.timeout(max(0, deadline - monotonic())):
                    if status.attempts is not None:
                        status.attempts += 1
                        return await self.call(tool, args, status=status)
                    status.calls += 1
                    return await self.call(tool, args)
            except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError):
                    check_http_denial(exc.response)
                    if exc.response.status_code not in (502, 503, 504):
                        raise
                if self.probe or trial or deadline - monotonic() < 1:
                    raise

    async def request(
        self,
        name,
        tool,
        args,
        parse,
        *,
        detail=False,
        hotel=False,
        context=None,
        track_launch=False,
        upstream_window=None,
    ) -> Page | None:
        if self.probe:
            # Only FlyAI may append a single explicitly selected hotel search.
            sequence = ("flight.out", "rail.out", "hotel")
            if len(self.status) >= self.probe_limit or name != sequence[len(self.status)]:
                raise ValueError("单向实查不允许追加请求")
            if self.provider == "fliggy" and (
                tool != ("search-flight", "search-train", "search-hotel")[len(self.status)]
                or any(s.status not in ("ok", "partial", "empty") for s in self.status.values())
            ):
                raise ValueError("飞猪单向实查顺序或状态无效")
        if self.allowed is not None and name.partition(".")[0] not in self.allowed:
            return None
        key = digest(self.query_key, name, tool, args, context)
        label = self.provider + "." + name
        cached = self.cache.read(key) if self.cache else None
        if cached:
            try:
                page = Page.model_validate_json(cached)
                if self.access and self.access.contains(page.model_dump_json()):
                    raise ValueError("忽略不安全的缓存")
                if self.offline or page.expires_at > datetime.now(CN):
                    self.status[label] = page.status(cached=True)
                    self.offers.extend(page.offers)
                    return page
            except PARSE_ERRORS:
                pass
        if self.offline or self.call is None:
            reason = (
                "离线无匹配缓存"
                if self.offline
                else ("未找到已安装的飞猪 CLI" if self.provider == "fliggy" else "未配置凭据")
            )
            self.status[label] = ProviderStatus(
                status="cache_miss" if self.offline else "disabled", reason=reason
            )
            return None
        if self.blocked:
            self.status[label] = self.blocked.model_copy(
                update={
                    "calls": 0,
                    "attempts": 0 if track_launch else None,
                    "upstream_window": None,
                }
            )
            return None
        deadline = self.started + (TOTAL_SECONDS if detail else SEARCH_SECONDS)
        if self.probe:
            deadline = monotonic() + PROBE_SECONDS
        status = ProviderStatus(status="error", attempts=0 if track_launch else None)
        self.status[label] = status
        try:
            result = await self._fetch(tool, args, deadline, status)
            now = datetime.now(CN)
            end = now + timedelta(minutes=10 if hotel else 5)
            if result.get("expiresAt"):
                end = min(end, local(result["expiresAt"]))
            page = Page(observed_at=now, expires_at=end, upstream_window=upstream_window)
            parse(page, result)
            if self.access and self.access.contains(page.model_dump_json()):
                raise QueryFailure("返回内容含敏感字段，未采用")
            final = page.status()
            final.calls = status.calls
            final.attempts = status.attempts
            self.status[label] = final
            if self.cache and final.status not in ("invalid", "expired"):
                self.cache.queue(key, page.model_dump_json())
            self.offers.extend(page.offers)
            return page
        except Limited as exc:
            status.status = "limited"
            status.retry_at = exc.retry_at
            status.reason = (
                "查询受限，可于 " + exc.retry_at.isoformat(timespec="seconds") + " 后再试"
            )
            self.blocked = status
            if self.quota and not exc.local:
                try:
                    self.quota.pause(self.account, exc.retry_at.timestamp())
                except (sqlite3.Error, OSError):
                    pass
        except PermissionError:
            status.status = "unauthorized"
            status.reason = "授权失败，请核对凭据"
            self.blocked = status
        except (TimeoutError, httpx.TimeoutException):
            status.status = "timeout"
            status.reason = "查询超时"
        except (sqlite3.Error, OSError):
            status.reason = (
                "配额记录不可用，暂停查询" if self.provider == "tuniu" else "无法访问查询工具"
            )
            self.blocked = status
        except PARSE_ERRORS:
            status.status = "invalid"
            status.reason = "响应格式不符，未采用"
        except QueryFailure as exc:
            status.reason = str(exc) if self.provider == "fliggy" else "供应商查询失败"
            if self.access and self.access.contains(status.reason):
                status.reason = "飞猪查询失败，诊断已隐去"
        except (httpx.HTTPError, RuntimeError):
            status.reason = "供应商查询失败"
        except Exception:
            if not self.probe:
                raise
            status.reason = "单向查询异常，已停止"
        status.upstream_window = upstream_window if status.calls else None
        return None
