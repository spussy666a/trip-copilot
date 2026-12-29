"""Render a self-contained, shareable comparison without the private input snapshot."""

import base64
import hashlib
import re
from collections.abc import Sequence
from functools import cache
from importlib.resources import files
from urllib.parse import unquote, urlsplit

from pydantic_core import to_json

from ..config import SOURCES
from ..engine.comparison import compare_cross_platform, ticket_rights
from ..engine.pricing import display_state
from ..models import TripQuery, TripReportPayload, VerificationEntry, parse_fen

# A link is only a starting point for manual verification. Never forward a
# deep-link payload, a redirect, an arbitrary subdomain, or a booking path.
_HOMES = {
    "www.12306.cn",
    "kyfw.12306.cn",
    "12306.cn",
    "fliggy.com",
    "www.fliggy.com",
    "hotel.fliggy.com",
    "sjipiao.fliggy.com",
    "www.tuniu.com",
    "tuniu.com",
    "flight.tuniu.com",
    "hotel.tuniu.com",
    "rollinggo.store",
    "www.rollinggo.store",
}
_PUBLIC_PATHS = {
    ("www.12306.cn", "/index/"),
    ("www.12306.cn", "/index/index.html"),
    ("kyfw.12306.cn", "/otn/leftTicket/init"),
}
_QUOTE = {
    "id",
    "source",
    "observed_at",
    "expires_at",
    "available",
    "reference_quantity",
    "terms",
    "link",
    "basis",
    "unit",
    "tax_included",
    "baggage_included",
    "adults",
    "rooms",
    "nights",
}
# Positive lists keep new fields private. Only the engine builds bills. Individual
# offers have a display-only reference so incomplete search prices remain useful.
_PUBLIC = {
    "schema_version": True,
    "demo": True,
    "legacy": True,
    "generated_at": True,
    "query": {
        "origin",
        "destination",
        "depart",
        "return_date",
        "checkin",
        "checkout",
        "adults",
        "rooms",
        "occupancy",
        "bags_kg",
        "hotel_area",
        "room_type",
        "timezone",
        "currency",
        "out_window",
        "back_window",
        "arrive_by",
        "hotel_by",
        "budget_fen",
        "modes",
        "hard_budget",
        "refundable_only",
        "time_weight",
        "flight_buffer_min",
        "flight_exit_min",
        "rail_buffer_min",
        "rail_exit_min",
    },
    "transports": {
        "__all__": {
            "quote": _QUOTE,
            "direction": True,
            "mode": True,
            "code": True,
            "seat": True,
            "origin": True,
            "destination": True,
            "depart_at": True,
            "arrive_at": True,
            "included_kg": True,
            "purchase_condition": True,
            "separate": True,
        }
    },
    "stays": {
        "__all__": {
            "quote": _QUOTE,
            "hotel": True,
            "room": True,
            "plan": True,
            "capacity": True,
            "bed": True,
            "window": True,
            "breakfasts": True,
            "refundable": True,
            "cancel_by": True,
            "confirmed": True,
            "earliest": True,
            "hold_until": True,
            "desk_24h": True,
            "desk_source": True,
            "checkin": True,
            "checkout": True,
            "separate": True,
        }
    },
    "bundles": {
        "__all__": {
            "quote": _QUOTE,
            "out_id": True,
            "back_id": True,
            "stay_id": True,
            "stay_confirmed": True,
            "differences": True,
            "includes_transfers": True,
        }
    },
    "transfers": {
        "__all__": {
            "slot",
            "minutes",
            "transport_id",
            "stay_id",
            "unit",
            "cars",
            "estimated",
            "source",
            "observed_at",
        }
    },
    "provider_status": {
        "__all__": {
            "status",
            "reason",
            "observed_at",
            "retry_at",
            "missing_fields",
            "calls",
            "attempts",
            "upstream_window",
            "upstream_count",
            "possibly_truncated",
        }
    },
    "issues": True,
    "selected_id": True,
    "recommended_ids": True,
}
# Scrub accidental credentials and raw URLs in free-form diagnostics as well.
# Every match needs a URL/path separator, an assignment, a coordinate comma
# or a bearer header. Avoid scanning every word for embedded credential names.
_PRIVATE_MARKER = re.compile(r"[:/=,，]|bearer", re.IGNORECASE)
_PRIVATE_TEXT = re.compile(
    r"""(?i)(?:https?://|javascript:|data:text/|bearer\s+)[^\s，。]*"""
    r"""|["']?(?:[\w.-]*(?:token|api[-_]?key|secret|authorization|password|session|cookie|order|credential|signature|booking|openid|passwd|authcode)[\w.-]*"""
    r"""|sid|sign|auth|pwd|key|签名|密钥|订单号|会话)["']?\s*[:=]\s*[^\r\n]*"""
    r"""|(?:[a-z]:[\\/]|file:/|/(?:home|users)/)[^\r\n]*"""
    r"|[-+]?\d{1,3}\.\d{4,}\s*[,，]\s*[-+]?\d{1,3}\.\d{4,}"
)
_SCRIPT_ESCAPES = {
    "<": r"\u003c",
    ">": r"\u003e",
    "&": r"\u0026",
    "\u2028": r"\u2028",
    "\u2029": r"\u2029",
}


def _safe_link(value: str | None) -> str | None:
    if not value or not value.isascii() or any(ord(c) <= 32 or c == "\\" for c in value):
        return None
    public = re.fullmatch(
        r"https://rollinggo\.cn/pages/hotel/detail/index\?hotelId=[1-9][0-9]{0,17}"
        r"(?:&(?:utm_source|utm_medium|utm_campaign)=[A-Za-z0-9_-]+)*",
        value,
    )
    if public:
        return value.partition("&")[0]
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    host = url.netloc.lower()
    if url.scheme != "https" or host not in _HOMES:
        return None
    if url.path not in ("", "/") and (host, url.path) not in _PUBLIC_PATHS:
        return None
    return f"https://{host}{url.path or '/'}"


_CHANNELS = {
    "fliggy": "https://www.fliggy.com/",
    "tuniu": "https://www.tuniu.com/",
    "rollinggo": "https://www.rollinggo.store/",
    "12306": "https://www.12306.cn/index/",
}


def _verification(product, hotel):
    quote = product.quote
    source = quote.source.lower()
    if source == "fliggy":
        from ..providers.fliggy import hotel_link, safe_link

        link = hotel_link(product) if hotel else safe_link(quote.link)
        return VerificationEntry(
            tier="verified_deep_link" if link and urlsplit(link).path != "/" else "channel_entry",
            url=link or _CHANNELS[source],
            login="飞猪需登录或扫码后核价",
        )
    link = _safe_link(quote.link)
    deep = bool(link and link.startswith("https://rollinggo.cn/"))
    if deep and (not hotel or source in _CHANNELS and source != "rollinggo"):
        link = None
    if source in _CHANNELS and link and not deep:
        host = urlsplit(link).netloc
        if host.split(".")[-2] != source:
            link = None
    url = link or _CHANNELS.get(source)
    return VerificationEntry(
        tier="verified_deep_link"
        if deep and link
        else "channel_entry"
        if url
        else "manual_checklist",
        url=url,
        login="飞猪需登录或扫码后核价"
        if source == "fliggy" or url and "fliggy.com/" in url
        else "可能需要登录"
        if url
        else "",
    )


_RERUN_FLAGS = {
    "origin": "from",
    "destination": "to",
    "depart": "depart",
    "return_date": "return",
    "checkin": "checkin",
    "checkout": "checkout",
    "out_window": "out-window",
    "back_window": "back-window",
    "adults": "adults",
    "rooms": "rooms",
    "occupancy": "occupancy",
    "bags_kg": "bags-kg",
    "modes": "mode",
    "hotel_area": "hotel-area",
    "room_type": "room-type",
    "hotel_by": "hotel-by",
    "arrive_by": "arrive-by",
    "budget_fen": "budget",
    "hard_budget": "hard-budget",
    "refundable_only": "refundable-only",
}


def _rerun(data: dict, original: TripQuery) -> str | None:
    sources = data["requested_sources"]
    if not sources or data["demo"] or data["legacy"] or data["transfers"]:
        return None
    for key in ("origin", "destination", "hotel_area", "room_type"):
        value = data["query"][key]
        if value and not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9]{1,100}", value):
            return None
    query = {key: data["query"][key] for key in _RERUN_FLAGS}
    if TripQuery.model_validate(query) != original:
        return None
    expected = set()
    args = ["uv run trip-copilot plan --no-llm"]
    for source in sources:
        provider, _, part = source.partition(".")
        if provider != "fliggy":
            return None
        if part == "hotel":
            expected.add(source)
        elif part in query["modes"]:
            expected.update((source + ".out", source + ".back"))
        else:
            return None
        args.extend(["--provider", source])
    statuses = data["provider_status"]
    if expected != {k for k, v in statuses.items() if v["status"] != "disabled"}:
        return None
    if any(
        statuses[k]["status"] not in ("ok", "cached", "expired", "empty", "partial")
        for k in expected
    ):
        return None
    for key, flag in _RERUN_FLAGS.items():
        value = query[key]
        if value is None or value == "" or value is False:
            continue
        if value is True:
            args.append("--" + flag)
            continue
        if key == "budget_fen":
            value = f"{value // 100}.{value % 100:02}"
        for item in value if isinstance(value, list) else [value]:
            args.extend(["--" + flag, str(item)])
    return " ".join(args)


def _public_data(payload: TripReportPayload) -> dict:
    data = payload.model_dump(mode="json", include=_PUBLIC)
    outbound = payload.provider_status.get("fliggy.flight.out")
    data["one_way"] = bool(
        outbound
        and "未查返程" in outbound.reason
        and "fliggy.flight.back" not in payload.provider_status
        and not any(t.direction == "back" for t in payload.transports)
    )
    private = {payload.query.start_location, payload.query.end_location}
    private.update(s.location for s in payload.stays)
    for items in (payload.transports, payload.stays, payload.bundles):
        private.update(item.quote.notes for item in items)
    # A provider may echo a private field in a diagnostic. Never copy it into
    # the report. Cache repeated strings across the many identical charge lines.
    hidden = sorted(private - {""}, key=len, reverse=True)
    ids = {o.quote.id for o in (*payload.transports, *payload.stays, *payload.bundles)}
    aliases = {}
    for original in sorted(ids):
        if re.search(
            r"(?i)token|session|order|secret|credential|api[-_]?key|cookie|password", original
        ) or any(len(value) >= 4 and value in original for value in hidden):
            alias = "ref-" + hashlib.sha256(original.encode()).hexdigest()[:24]
            while alias in ids:
                alias += "x"
            aliases[original] = alias
            ids.add(alias)

    def public_id(value):
        if not aliases or not value:
            return value
        return "|".join(aliases.get(part, part) for part in value.split("|"))

    @cache
    def clean(value: str) -> str:
        for original, alias in aliases.items():
            value = value.replace(original, alias)
        for raw in hidden:
            value = value.replace(raw, "〔已隐去〕")
        if "%" in value:
            decoded = unquote(unquote(value))
            if _PRIVATE_TEXT.search(decoded) or any(raw in decoded for raw in hidden):
                return "〔已隐去〕"
        if not _PRIVATE_MARKER.search(value):
            return value
        return _PRIVATE_TEXT.sub("〔已隐去〕", value)

    # Do not apply arbitrary user note substrings to timestamps, stable IDs,
    # enums or other structural fields. A one-character note could corrupt them.
    text_fields = {
        "origin",
        "destination",
        "hotel_area",
        "room_type",
        "source",
        "code",
        "seat",
        "hotel",
        "room",
        "plan",
        "window",
        "bed",
        "terms",
        "purchase_condition",
        "desk_source",
        "reason",
        "issues",
        "differences",
        "missing_fields",
    }

    def scrub(obj, field):
        if isinstance(obj, str):
            if field in (
                "id",
                "transport_id",
                "stay_id",
                "out_id",
                "back_id",
                "selected_id",
                "recommended_ids",
            ):
                return public_id(obj)
            return clean(obj) if field in text_fields else obj
        if isinstance(obj, list):
            return [scrub(v, field) for v in obj]
        if isinstance(obj, dict):
            return {k: scrub(v, k) for k, v in obj.items()}
        return obj

    data["provider_status"] = {clean(k): v for k, v in data["provider_status"].items()}
    rights = ticket_rights(payload)
    for key, value in data.items():
        if key in ("transports", "stays", "bundles"):
            for entry, product in zip(value, getattr(payload, key), strict=True):
                quote = product.quote
                if quote.id in rights:
                    entry["rights"] = rights[quote.id].copy()
                    if quote.terms and clean(quote.terms) != quote.terms:
                        entry["rights"].update(terms=None, purchase_condition=None)
                unit_price = quote.amount_fen
                if unit_price is None:
                    unit_price = parse_fen(quote.raw_price)
                if unit_price is not None and (unit_price or quote.source != "fliggy"):
                    currency = (
                        quote.currency
                        if re.fullmatch("[A-Z]{3}", quote.currency or "")
                        else "币种待核"
                    )
                    entry["quote"]["reference"] = (
                        f"{unit_price // 100}.{unit_price % 100:02} {currency}"
                    )
                elif re.fullmatch(r"[¥￥]?[0-9]{1,5}[xX]{1,3}", quote.raw_price or ""):
                    entry["quote"]["raw_price"] = quote.raw_price
                entry["quote"].pop("link", None)
                verification = _verification(product, key == "stays")
                entry.update(scrub(entry, key))
                entry["quote"]["entry"] = verification.model_dump(exclude={"url"})
                if verification.url:
                    entry["quote"]["link"] = verification.url
        else:
            data[key] = scrub(value, key)
    data["comparisons"] = compare_cross_platform(payload, payload.generated_at)
    different = {
        key
        for pair in data["comparisons"]
        if pair["differences"]
        for key in (pair["left"], pair["right"])
    }
    for bundle in payload.bundles:
        evidence = rights.get(bundle.quote.id)
        if evidence and not evidence["comparable"]:
            different.update((bundle.out_id, bundle.back_id))
    if aliases:
        for pair in data["comparisons"]:
            for side in ("left", "right"):
                pair[side] = public_id(pair[side])
    requested = payload.requested_sources
    allowed = {f"{name}.{part}" for name, parts in SOURCES.items() for part in parts} | {"amap"}
    data["requested_sources"] = requested if set(requested or ()) <= allowed else None
    data["rerun_command"] = None if payload.has_local_offers else _rerun(data, payload.query)
    # Each sale is shared by many combinations. The HTML wire format stores
    # each sanitized charge once. The view resolves references before ranking.
    charge_ids = {}
    catalog = data["charge_catalog"] = []

    def clean_lines(values: Sequence[str]) -> tuple[str, ...]:
        return tuple(map(clean, values)) if values else ()

    data["combinations"] = []
    for c in payload.combinations:
        state, balance, total = c.price_display_state, c.balance_fen, c.total_fen
        if state == "unpriced" and "price_display_state" not in c.model_fields_set:
            estimated = (
                c.group == "estimated"
                or bool(c.estimated_fen)
                or any(x.estimated for x in c.charges)
            )
            if c.missing or total == 0 and (estimated or not c.charges):
                total = None
            state = display_state(total, estimated, c.reference_subtotal_fen)
            budget = payload.query.budget_fen
            balance = budget - total if budget is not None and total is not None else None
        references = []
        item = {
            "id": c.id,
            "out_id": c.out_id,
            "back_id": c.back_id,
            "stay_id": c.stay_id,
            "bundle_id": c.bundle_id,
            "known_fen": c.known_fen,
            "estimated_fen": c.estimated_fen,
            "total_fen": total,
            "balance_fen": balance,
            "price_display_state": state,
            "reference_subtotal_fen": c.reference_subtotal_fen,
            "reference_covered_items": clean_lines(c.reference_covered_items),
            "reference_missing_items": clean_lines(c.reference_missing_items),
            "reference_assumptions": clean_lines(c.reference_assumptions),
            "missing": clean_lines(c.missing),
            "warnings": clean_lines(c.warnings),
            "excluded": clean_lines(c.excluded),
            "group": c.group,
            "out_minutes": c.out_minutes,
            "back_minutes": c.back_minutes,
            "hotel_at": c.hotel_at,
            "home_at": c.home_at,
            "expires_at": c.expires_at,
            "frontier": c.frontier,
            "reasons": clean_lines(c.reasons),
            "charge_ids": references,
        }
        if different and not different.isdisjoint((c.out_id, c.back_id, c.stay_id)):
            item["different_terms"] = True
            item["reasons"] = tuple(
                r for r in item["reasons"] if r != "省钱" and not r.startswith("同组 ")
            )
        if aliases:
            for field in ("id", "out_id", "back_id", "stay_id", "bundle_id"):
                item[field] = public_id(item[field])
        for charge in c.charges:
            reference = id(charge)
            index = charge_ids.get(reference)
            if index is None:
                index = charge_ids[reference] = len(catalog)
                catalog.append(
                    {
                        "label": clean(charge.label),
                        "amount_fen": charge.amount_fen,
                        "estimated": charge.estimated,
                        "detail": clean(charge.detail),
                        "source": clean(charge.source),
                    }
                )
            references.append(index)
        data["combinations"].append(item)
    return data


@cache
def _template() -> tuple[str, str]:
    def read(name: str) -> str:
        return files(__package__).joinpath(name).read_text(encoding="utf-8")

    # Apply the title at setup, before the first checklist and subsequent refreshes.
    workbench = read("workbench.js")
    arrow = 'data.legacy ? " → " : " ⇄ "'
    heading = 'join([$("route").textContent, data.demo && "演示数据", $("trip").textContent])'
    if workbench.count(arrow) != 1 or workbench.count(heading) != 1:
        raise ValueError("工作台标题模板不匹配")
    workbench = workbench.replace(arrow, "data.one_way || " + arrow).replace(
        heading,
        r'data.one_way ? $("route").textContent + "\n" + $("trip").textContent : ' + heading,
    )
    script = read("ranking.js") + "\n" + workbench
    # The combination checklist is hidden for a one-way probe. Its public
    # verification entries are also useful next to the individual offers.
    script += """
(() => {
    const data = window.__TRIP_DATA__;
    const offers = document.querySelectorAll("#offers .offer");
    [...data.transports, ...data.stays].forEach(({quote}, i) => {
        if (quote.source !== "fliggy" || !quote.link || !offers[i]) return;
        const a = document.createElement("a");
        a.href = quote.link;
        a.rel = "noopener noreferrer";
        a.target = "_blank";
        a.dataset.tier = quote.entry.tier;
        a.textContent = quote.entry.tier === "verified_deep_link"
            ? "飞猪 · 商品详情 ↗" : "飞猪 · 渠道入口，需重新检索 ↗";
        offers[i].append(a);
    });
    if (data.one_way) {
        document.getElementById("raw-options").open = true;
        const issues = document.querySelector("#issues details");
        if (issues) issues.open = true;
        document.getElementById("query-summary").textContent = "仅查去程 · 查看全部条件";
    }
})();
"""
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    html = (
        read("workbench.html")
        .replace("@@DIGEST@@", digest)
        .replace("@@STYLE@@", read("workbench.css"))
        .replace("@@SCRIPT@@", script)
    )
    before, after = html.split("@@DATA@@", 1)
    return before, after


def render(payload: TripReportPayload) -> str:
    """Return UTF-8 HTML text, including only the public subset of the v2 payload."""
    if payload.schema_version != 2:
        raise ValueError("schema_version 不支持，请升级报告生成器")
    before, after = _template()
    data = to_json(_public_data(payload)).decode("utf-8")
    # Bulk replacements avoid a Python-level character pass over multi-MB reports.
    for char, escaped in _SCRIPT_ESCAPES.items():
        data = data.replace(char, escaped)
    return "".join((before, data, after))
