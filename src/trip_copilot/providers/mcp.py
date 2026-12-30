"""Minimal Streamable HTTP client for two fixed, read-only tool sets."""

import json
import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx

from ..models import CN

SERVICES = {
    "tuniu": {
        "searchLowestPriceFlight": "flight",
        "multiCabinDetails": "flight",
        "searchLowestPriceTrain": "train",
        "tuniuHotelSearch": "hotel",
        "tuniuHotelDetail": "hotel",
    },
    "rollinggo": {"searchHotels": "hotel", "getHotelDetail": "hotel"},
}
VERSION = "2025-06-18"
_ERROR_TAG = re.compile(r"\[((?:[^\W\d]|/|\d{4}-)[\w ./+:-]*)\]\s*")
_HTTP_STATUS = re.compile(r"\bhttp(?:/\d[.\d]*)?(?: status(?: code)?)?[ :=]+(401|403|429)\b", re.I)


class Limited(Exception):
    def __init__(self, retry_after: str = "", *, until=None):
        self.local = until is not None
        if self.local:
            self.retry_at = until
            return
        now = datetime.now(CN)
        try:
            if retry_after.isdigit():
                self.retry_at = now + timedelta(seconds=int(retry_after))
            else:
                self.retry_at = parsedate_to_datetime(retry_after).astimezone(CN)
        except (TypeError, ValueError, OverflowError):
            self.retry_at = now + timedelta(minutes=1)
        self.retry_at = max(now + timedelta(seconds=1), self.retry_at)


def _error_code(data):
    for field in ("statusCode", "errorCode", "code", "status"):
        code = data.get(field)
        if isinstance(code, (int, str)) and re.fullmatch(r"[45][0-9]{2}", str(code)):
            return str(code)
    return None


def _raise_code(code):
    if code == "429":
        raise Limited()
    if code in ("401", "403"):
        raise PermissionError
    raise RuntimeError("供应商拒绝查询")


def _reject_constant(_):
    raise ValueError


def check_error(data):
    # Structured errors win. IDs, prices, timing fields and arbitrary metadata are not messages.
    objects = [data, data.get("data"), data.get("structuredContent")]
    plain = []
    for item in data.get("content") or ():
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        text = item.get("text")
        if not isinstance(text, str):
            continue
        text = text.strip()
        if text.startswith(("{", "[")):
            try:
                parsed = json.loads(text, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                # Only accept an HTTP status immediately after the leading tags.
                pos = 0
                while tag := _ERROR_TAG.match(text, pos):
                    if tag[1].strip() in ("true", "false", "null", "NaN", "Infinity"):
                        break
                    pos = tag.end()
                if pos and (status := _HTTP_STATUS.match(text, pos)):
                    plain.append(status[0])
                continue
            if isinstance(parsed, dict):
                objects.append(parsed)
        else:
            plain.append(text)

    messages = []
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        if code := _error_code(obj):
            _raise_code(code)
        for field in ("message", "msg", "errorMessage", "error_description"):
            if isinstance(obj.get(field), str):
                messages.append(obj[field])
    for text in plain:
        # Some MCP tools prefix their error text with the status alone.
        if match := re.match(r"^(401|403|429)(?:\s|[:：]|$)", text):
            _raise_code(match[1])
        messages.append(text)
    msg = "\n".join(messages).lower()
    if match := _HTTP_STATUS.search(msg):
        _raise_code(match[1])
    if any(
        x in msg
        for x in (
            "限流",
            "频繁",
            "超过调用限制",
            "rate limit",
            "too many requests",
            "quota exceeded",
        )
    ):
        raise Limited()
    if any(x in msg for x in ("unauthorized", "鉴权", "认证失败")):
        raise PermissionError
    raise RuntimeError("供应商拒绝查询")


async def _message(response: httpx.Response, request_id: int):
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        lines = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                lines.append(line[5:].lstrip())
            if not line and lines:
                data = json.loads("\n".join(lines))
                if data.get("id") == request_id:
                    return data
                lines.clear()
        raise ValueError("缺少 MCP 事件")
    return json.loads(await response.aread())


def check_http_denial(response: httpx.Response):
    if response.status_code == 429:
        raise Limited(response.headers.get("Retry-After", ""))
    if response.status_code in (401, 403):
        raise PermissionError


async def _post(http, url, headers, body):
    method = body["method"]
    notify = method == "notifications/initialized"
    async with http.stream(
        "POST", url, headers=headers, json=body, follow_redirects=False
    ) as response:
        check_http_denial(response)
        response.raise_for_status()
        if method == "initialize" and "mcp-session-id" in response.headers:
            headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        if notify:
            return
        data = await _message(response, body["id"])
        if data.get("jsonrpc") != "2.0" or data.get("id") != body["id"]:
            raise ValueError("MCP 请求不匹配")
        if "error" in data:
            check_error(data["error"])
        return data["result"]


def _payload(result):
    if result.get("isError") or _error_code(result):
        check_error(result)
    payload = result.get("structuredContent")
    if payload is None:
        strings = [item["text"] for item in result["content"] if item.get("type") == "text"]
        if len(strings) != 1:
            raise ValueError("未识别的 MCP 内容")
        payload = json.loads(strings[0])
    if not isinstance(payload, dict):
        raise ValueError("未识别的 MCP 对象")
    if (
        payload.get("success") is False
        or payload.get("successCode") is False
        or _error_code(payload)
    ):
        check_error(payload)
    return payload


def valid_api_key(value: str) -> bool:
    return bool(value) and value.isascii() and value.isprintable() and value == value.strip()


async def tuniu_search(tool: str, args: dict, *, api_key: str) -> dict:
    """Static production apiKey transport from tuniu-cli 1.1.4. No session replay."""
    if tool not in ("searchLowestPriceFlight", "searchLowestPriceTrain"):
        raise ValueError("单向实查只允许搜索")
    if not valid_api_key(api_key):
        raise PermissionError
    if set(args) != {"departureCityName", "arrivalCityName", "departureDate"} or (
        args["departureCityName"],
        args["arrivalCityName"],
    ) != ("上海", "成都"):
        raise ValueError("单向实查参数错误")
    service = SERVICES["tuniu"][tool]
    url = f"https://openapi.tuniu.cn/hybrid/mcp/{service}"
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2024-11-05",
        "apiKey": api_key,
    }
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }
    async with httpx.AsyncClient(timeout=15, trust_env=False) as http:
        payload = _payload(await _post(http, url, headers, body))
    if json.dumps(api_key)[1:-1] in json.dumps(payload, ensure_ascii=False):
        raise ValueError("响应包含凭据，已丢弃")
    return payload


class Client:
    def __init__(self, http: httpx.AsyncClient, provider: str, credential: str):
        self.http = http
        self.provider = provider
        self.headers = {"Accept": "application/json, text/event-stream"}
        self.headers["Authorization"] = "Bearer " + credential
        self.sessions = {}
        self.sequence = 0

    async def _post(self, url, headers, method, params):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        notify = method == "notifications/initialized"
        if not notify:
            self.sequence += 1
            body["id"] = self.sequence
        return await _post(self.http, url, headers, body)

    async def call(self, tool: str, args: dict) -> dict:
        if tool not in SERVICES.get(self.provider, {}):
            raise ValueError("未允许的 MCP 查询")
        service = SERVICES[self.provider][tool]
        if self.provider == "tuniu":
            url = f"https://openapi.tuniu.cn/hybrid/mcp/{service}"
        else:
            url = "https://mcp.rollinggo.cn/mcp"
        if service not in self.sessions:
            headers = self.headers.copy()
            result = await self._post(
                url,
                headers,
                "initialize",
                {
                    "protocolVersion": VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "trip-copilot", "version": "0.1.0"},
                },
            )
            version = result["protocolVersion"]
            if version not in ("2025-03-26", VERSION, "2025-11-25"):
                raise ValueError("不支持的 MCP 协议版本")
            headers["MCP-Protocol-Version"] = version
            await self._post(url, headers, "notifications/initialized", {})
            self.sessions[service] = headers
        result = await self._post(
            url, self.sessions[service], "tools/call", {"name": tool, "arguments": args}
        )
        return _payload(result)
