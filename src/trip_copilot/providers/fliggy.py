"""Run only an existing FlyAI Node installation, without a shell or npm."""

import asyncio
import base64
import html
import json
import os
import re
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from ..cache import digest
from ..config import FLIGGY_BUNDLE, FLIGGY_VERIFIED_NODE_MAJOR, validate_flyai
from ..models import LinkAudit, ProviderStatus, StayOffer, TransportOffer, parse_fen
from .base import Page, QueryFailure, Runner, count, currency, local, matches, quote_id, route, rows
from .mcp import Limited

STDERR_LIMIT = 4096
_HTTP_ERROR = re.compile(
    r"(?i)http(?:/[0-9.]{1,8})?(?:\s+status(?:\s+code)?)?[\s:=]+"
    r"([45][0-9]{2})(?![0-9]|\.[0-9])"
)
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


class Access:
    """One validated credential snapshot for the process, cache namespace and output checks."""

    def __init__(self, key: str | None):
        self.key = validate_flyai(key)
        self.scope = "personal_key:" + digest(key)[:24] if key else "trial"
        self._variants = ()
        if key:
            encoded = base64.b64encode(key.encode()).decode().rstrip("=")
            self._variants = (
                key,
                json.dumps(key)[1:-1],
                encoded,
                encoded.replace("+", "-").replace("/", "_"),
            )

    def contains(self, value: str) -> bool:
        if not self.key:
            return False
        for _ in range(5):
            if any(part in value for part in self._variants):
                return True
            decoded = html.unescape(unquote(value))
            if decoded == value:
                return False
            value = decoded
        return True  # Refuse opaque, multiply encoded input.

    def scrub(self, obj):
        if not self.key:
            return obj
        if isinstance(obj, dict):
            return {k: self.scrub(v) for k, v in obj.items() if not self.contains(k)}
        if isinstance(obj, list):
            return [self.scrub(v) for v in obj]
        if isinstance(obj, str) and self.contains(obj):
            return None
        return obj


def _environment():
    return {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "LANG") if k in os.environ}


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


def installed(*, access=None, probe=False):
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
    cli = CLI(str(node), entry, access=access)
    if cli.runtime and not cli.runtime.startswith(f"Node v{FLIGGY_VERIFIED_NODE_MAJOR}."):
        cli.preflight_error = f"版本预检不兼容 · {cli.runtime}，请设置 FLIGGY_NODE_PATH"
        cli.runtime = None
    if probe and cli.runtime:
        try:
            manifest = json.loads((entry.parent.parent / "package.json").read_bytes())
            compatible = (
                cli.runtime == "Node v22.24.0"
                and manifest.get("name") == "@fly-ai/flyai-cli"
                and manifest.get("version") == "1.0.16"
            )
        except (OSError, ValueError, AttributeError):
            compatible = False
        if not compatible:
            cli.preflight_error = "版本预检失败，实查需要 Node 22.24.0 和 FlyAI 1.0.16"
            cli.runtime = None
    return cli


async def _read_stderr(stream: asyncio.StreamReader, access: Access) -> tuple[bytes, str | None]:
    """Drain the pipe even after a denial or a redacted/truncated diagnostic."""
    prefix = bytearray()
    tail = b""
    denial = None
    truncated = False
    while True:
        chunk = await stream.read(STDERR_LIMIT)
        window = tail + chunk
        text = window.decode("utf-8", "replace")
        if not denial and (match := _HTTP_ERROR.search(text)):
            # A trailing "429" or "429." could still become a number on the next read.
            if not chunk or text[match.end() : match.end() + 2] not in ("", "."):
                denial = match[1]
        if not chunk:
            # Check the entire bounded prefix, even when the stream returned tiny fragments.
            # Truncation could otherwise expose just the start of an encoded credential.
            if access.key and (truncated or access.contains(prefix.decode("utf-8", "replace"))):
                return b"", denial
            return bytes(prefix), denial
        tail = window[-128:]
        space = STDERR_LIMIT - len(prefix)
        prefix.extend(chunk[:space])
        truncated |= len(chunk) > space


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
    def __init__(self, node, entry, *, error=None, access=None):
        self.command = (node, str(entry))
        self.access = access or Access(None)
        if error:
            self.preflight_error = error
            self.runtime = None
            return
        self.preflight_error = "本机 Node 版本预检未识别版本号，请检查 node -v"
        try:
            self.runtime = check_node_runtime(node)
        except QueryFailure as exc:
            self.runtime = None
            if not self.access.contains(str(exc)):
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
        if any(self.access.contains(arg) for arg in (*self.command, tool, *argv)):
            raise QueryFailure("飞猪查询参数无效")
        try:
            with TemporaryDirectory(prefix="flyai-") as home:
                env = _environment()
                for name in (
                    "HOME",
                    "USERPROFILE",
                    "TMP",
                    "TEMP",
                    "TMPDIR",
                    "APPDATA",
                    "LOCALAPPDATA",
                    "XDG_CONFIG_HOME",
                    "XDG_CACHE_HOME",
                ):
                    env[name] = home
                if self.access.key:
                    env["FLYAI_API_KEY"] = self.access.key
                return await self._execute(tool, argv, env, status)
        except TimeoutError:
            raise TimeoutError from None
        except Exception as exc:
            if self.access.contains(str(exc)):
                raise QueryFailure("飞猪查询失败，诊断已隐去") from None
            raise

    async def _execute(self, tool, argv, env, status):
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command,
                tool,
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=env["HOME"],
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
            tasks.append(asyncio.create_task(_read_stderr(proc.stderr, self.access)))
            tasks.append(asyncio.create_task(proc.wait()))
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            data, (stderr, denial), code = (task.result() for task in tasks)
        except BaseException:
            cleanup = asyncio.gather(_reap(proc, tasks), return_exceptions=True)
            while not cleanup.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise
        if code:
            if denial:
                _failure(denial)
            if match := _HTTP_ERROR.search(data.decode("utf-8", "replace")):
                _failure(match[1])
            raise _exit_error(self.runtime, code, stderr)
        try:
            result = json.loads(data)
        except ValueError:
            if denial:
                _failure(denial)
            if match := _HTTP_ERROR.search(data.decode("utf-8", "replace")):
                _failure(match[1])
            raise ValueError("飞猪响应格式无效") from None
        _check_business(result)
        if denial:
            _failure(denial)
        if result["status"] != 0:
            _failure(None)
        return self.access.scrub(result)

    __call__ = call


def _failure(code):
    if code == "429":
        raise Limited()
    if code in ("401", "403"):
        raise PermissionError
    raise QueryFailure("飞猪上游接口报错，未采用报价")


def _check_business(obj):
    # Inspect every envelope before looking at any message. Never scan item prices or counts.
    pending = [obj]
    messages = []
    failed = False
    while pending:
        part = pending.pop()
        if not isinstance(part, dict):
            continue
        pending.extend((part.get("data"), part.get("error")))
        for name in ("httpStatus", "httpStatusCode", "statusCode", "errorCode", "code", "status"):
            value = part.get(name)
            if value is None or value == "":
                continue
            code = str(value).strip()
            if re.fullmatch(r"[45][0-9]{2}", code):
                _failure(code)
            if code not in ("0", "200", "OK", "SUCCESS"):
                failed = True
        if part.get("error") or part.get("success") is False or part.get("isError") is True:
            failed = True
        for name in ("message", "msg", "systemMessage", "errorMessage", "error"):
            if isinstance(part.get(name), str):
                messages.append(part[name])
    for text in messages:
        if match := _HTTP_ERROR.search(text):
            _failure(match[1])
    if failed:
        # Plain language is meaningful only after an explicit business failure.
        for text in messages:
            if any(word in text for word in ("限流", "频繁", "超过调用限制")):
                raise Limited()
            if any(word in text for word in ("鉴权", "认证失败", "未授权", "授权失败", "禁止访问")):
                raise PermissionError
        _failure(None)


def _price(item):
    value = next(
        (
            item[k]
            for k in ("adultPrice", "ticketPrice", "price")
            if item.get(k) is not None and str(item[k]).strip()
        ),
        None,
    )
    return None if parse_fen(value) == 0 else value


_PUBLIC_HOST = re.compile(r"(?:(?:www|hotel|sjipiao|train|h5)\.)?(fliggy|alitrip)\.com")
_HOTEL_PATH = re.compile(r"/hotel_detail2?\.htm")


def _param(name):
    key = name.lower()
    if key in ("shid", "hotelid", "flightno", "trainno"):
        return "product"
    if key in ("checkindate", "checkoutdate", "depdate", "date"):
        return "date"
    if key in ("city", "cityname", "origin", "destination"):
        return "city"
    if re.search("sign|token|auth|session|key|cookie|credential", key):
        return "signature"
    if re.search("redirect|target|url|jump", key):
        return "redirect"
    return "other"


def inspect_link(value, *, store=None, query=None):
    """Only enum metadata survives a rejected URL. Never synthesize a product URL."""
    present = isinstance(value, str) and bool(value)
    audit = LinkAudit(
        present=present,
        domain="none",
        path="none",
        params=[],
        reason="unsafe" if present else "missing",
    )
    if not present or len(value) > 8192 or re.search(r"[\x00-\x20\\\x7f]", value):
        return None, audit
    try:
        url = urlsplit(value)
        pairs = parse_qsl(url.query, keep_blank_values=True, max_num_fields=64, errors="strict")
    except ValueError:
        return None, audit
    host = _PUBLIC_HOST.fullmatch(url.netloc)
    audit.domain = host[1] if host else "other"
    audit.path = (
        "home"
        if url.path in ("", "/")
        else "hotel_detail"
        if _HOTEL_PATH.fullmatch(url.path)
        else "other"
    )
    audit.params = sorted({_param(k) for k, _ in pairs})
    if "signature" in audit.params:
        audit.reason = "signature"
        return None, audit
    if not host or not value.startswith("https://") or "#" in value or "redirect" in audit.params:
        return None, audit
    if audit.path == "home" and "?" not in value:
        audit.reason = "home"
        return f"https://{url.netloc}/", audit
    audit.reason = "template"
    if audit.path != "hotel_detail" or not url.netloc.startswith("hotel.") or not query:
        return None, audit
    params = dict(pairs)
    audit.reason = "identity"
    if (
        len(params) != len(pairs)
        or not re.fullmatch("[1-9][0-9]{0,17}", str(store))
        or params.get("shid") != str(store)
    ):
        return None, audit
    audit.reason = "scope"
    if params != {
        "shid": str(store),
        "cityName": query.destination,
        "checkInDate": str(query.checkin),
        "checkOutDate": str(query.checkout),
    } or not re.fullmatch(
        r"shid=\d+&cityName=(?:%[A-Fa-f0-9]{2}|[\u3400-\u9fffA-Za-z])+"
        r"&checkInDate=[0-9-]+&checkOutDate=[0-9-]+",
        url.query,
    ):
        return None, audit
    audit.reason, audit.tier = "matched", "verified_deep_link"
    return value, audit


def safe_link(value, *, hotel=False):
    return inspect_link(value)[0]


def _hotel_identity(store, name, checkin, checkout):
    return ("hotel", store, name, str(checkin), str(checkout))


def hotel_link(stay: StayOffer, query):
    link = stay.quote.link
    if not link or "?" not in link:
        return safe_link(link)
    if stay.city != query.destination or (stay.checkin, stay.checkout) != (
        query.checkin,
        query.checkout,
    ):
        return None
    store = link.partition("?shid=")[2].partition("&")[0]
    verified, audit = inspect_link(link, store=store, query=query)
    if audit.reason != "matched":
        return None
    for value in (store, int(store)):
        identity = _hotel_identity(value, stay.hotel, stay.checkin, stay.checkout)
        if stay.quote.id == quote_id("fliggy", identity):
            return verified
    return None


def parse_travel(page: Page, data, q, mode, direction, *, probe=False, audits=None):
    _check_business(data)
    ticket_example = ""

    def parse(item):
        nonlocal ticket_example
        link, audit = inspect_link(item.get("jumpUrl") if isinstance(item, dict) else None)
        if audits is not None:
            audits.append(audit)
        (journey,) = rows(item, "journeys")
        if journey.get("journeyType") != "直达":
            page.reason = "仅保留直达班次"
            return
        (seg,) = rows(journey, "segments")
        code = seg["marketingTransportNo"]
        if probe and mode == "rail" and not re.fullmatch(r"G[0-9]+", code):
            return
        if mode == "rail" and not code.startswith(("G", "D", "C")):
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
        quantity = seg.get("quantity", item.get("quantity"))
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
            link=link,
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
    initial_count = len(page.offers)
    page.add_rows(items, parse)
    if mode == "rail" and len(page.offers) == initial_count and not page.reason:
        page.reason = "无匹配高铁或动车"
    if ticket_example:
        page.reason = " · ".join(filter(None, (page.reason, ticket_example)))


def parse_hotels(page: Page, data, q, *, audits=None):
    _check_business(data)

    def parse(item):
        if not isinstance(item, dict):
            if audits is not None:
                audits.append(inspect_link(None)[1])
            raise ValueError("酒店信息格式无效")
        identifiers = {k: v for k, v in item.items() if k.lower() in ("shid", "hotelid")}
        ids = [v for k, v in identifiers.items() if k.lower() == "shid"]
        store = ids[0] if len(ids) == 1 else None
        if any(str(v) != str(store) for v in identifiers.values()):
            store = None
        link, audit = inspect_link(item.get("detailUrl"), store=store, query=q)
        if audits is not None:
            audits.append(audit)
        if any(
            item.get(key) and item[key] != expected
            for key, expected in (
                ("cityName", q.destination),
                ("checkInDate", str(q.checkin)),
                ("checkOutDate", str(q.checkout)),
            )
        ):
            audit.reason, audit.tier = "scope", "channel_entry"
            raise ValueError("酒店城市或日期不符")
        # The quote digest sorts mapping keys. Conflicts distinguish offers but never
        # establish a trusted scalar store number for a deep link or shared property.
        identity = store if store is not None else ("unverified", identifiers)
        quote = page.quote(
            "fliggy",
            _hotel_identity(identity, item["name"].strip(), q.checkin, q.checkout),
            _price(item),
            link=link,
            reference_quantity=count(item.get("quantity")),
            currency=currency(data, data["data"], item, default="CNY"),
        )
        stay = StayOffer(
            quote=quote,
            hotel=item["name"],
            city=q.destination,
            checkin=q.checkin,
            checkout=q.checkout,
        )
        quote.link = hotel_link(stay, q)
        page.offers.append(stay)

    items = rows(data["data"], "itemList")
    page.upstream_count = len(items)
    page.possibly_truncated = len(items) >= 10 or data["data"].get("hasMore") is True
    page.add_rows(items, parse)


async def _request(run, name, tool, args, parse, **options):
    audits = []
    run.started = monotonic()
    page = await run.request(name, tool, args, lambda p, d: parse(p, d, audits), **options)
    if status := run.status.get("fliggy." + name):
        status.links = audits
    return page


async def _travel_request(run: Runner, mode, direction):
    q = run.query
    origin, dest, date, window = route(q, direction)
    start, end = window[:2], window[6:8]
    return await _request(
        run,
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
        lambda p, d, a: parse_travel(p, d, q, mode, direction, probe=run.probe, audits=a),
        track_launch=isinstance(run.call, CLI),
        upstream_window=f"{start}-{end}",
    )


def _hotel_request(run: Runner):
    q = run.query
    args = {
        "dest-name": q.destination,
        "check-in-date": str(q.checkin),
        "check-out-date": str(q.checkout),
    }
    if q.hotel_area:
        args["poi-name"] = q.hotel_area
    return _request(
        run,
        "hotel",
        "search-hotel",
        args,
        lambda p, d, a: parse_hotels(p, d, q, audits=a),
        hotel=True,
        track_launch=isinstance(run.call, CLI),
    )


async def collect(run: Runner):
    if run.probe:
        for mode in ("flight", "rail"):
            page = await _travel_request(run, mode, "out")
            if page is None or run.status[f"fliggy.{mode}.out"].status in ("invalid", "expired"):
                break
        else:
            if run.allowed and "hotel" in run.allowed:
                await _hotel_request(run)
    else:
        # Runner retries HTTP transports. FlyAI requests are single attempts, including
        # when an injected transport reports an HTTP error instead of a CLI failure.
        if run.call and not isinstance(run.call, CLI):
            call = run.call

            async def once(tool, args):
                try:
                    return await call(tool, args)
                except httpx.TimeoutException:
                    raise TimeoutError from None
                except httpx.HTTPStatusError as exc:
                    _failure(str(exc.response.status_code))
                except httpx.ConnectError:
                    raise QueryFailure("连接飞猪失败") from None

            run.call = once
        for mode in dict.fromkeys(run.query.modes):
            for direction in ("out", "back"):
                await _travel_request(run, mode, direction)
        await _hotel_request(run)
    for status in run.status.values():
        if (
            status.calls
            and isinstance(run.call, CLI)
            and run.call.runtime
            and status.status != "error"
        ):
            status.reason = " · ".join(filter(None, (status.reason, run.call.runtime)))
