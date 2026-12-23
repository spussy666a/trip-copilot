"""Read only JSON. Legacy HTML is data, never evaluated as a script."""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from .models import CN, Snapshot, parse_fen


def legacy(text: str) -> dict:
    m = re.search(r"window\.__TRIP_DATA__\s*=\s*(\{.*?\n\s*\});", text, re.DOTALL)
    if not m:
        raise ValueError("未识别旧预览")
    literal = re.sub(r"(?P<prefix>[\{,]\s*)([A-Za-z_]\w*)\s*:", r'\g<prefix>"\2":', m[1])
    raw = json.loads(literal)
    if raw.get("schema_version") != "1.0" or not raw.get("is_demo"):
        raise ValueError("仅支持导入 1.0 演示")
    old = raw["query"]
    q = dict(
        origin=old["origin"],
        destination=old["destination"],
        depart=old["depart_date"],
        return_date=old["return_date"],
        adults=old["adults"],
        hotel_area="",
        budget_fen=parse_fen(old["budget_cny"]),
    )

    def quote(item, unit):
        return dict(
            id=item["id"],
            source="旧预览",
            currency="CNY",
            amount_fen=parse_fen(item["total_price_cny"]),
            unit=unit,
            basis="known",
            tax_included=True,
            adults=old["adults"],
            observed_at=datetime.fromisoformat(item["fetched_at"]).replace(tzinfo=CN),
        )

    def at(t):
        return datetime.fromisoformat(old["depart_date"] + "T" + t[:5]).replace(
            tzinfo=CN
        ) + timedelta(days=int("+1" in t))

    transports = [
        dict(
            quote=quote(t, "group"),
            direction="out",
            mode=t["mode"],
            origin=t["origin_name"],
            destination=t["destination_name"],
            code=t["code"],
            depart_at=at(t["depart_time"]),
            arrive_at=at(t["arrive_time"]),
        )
        for t in raw["transport_options"]
    ]
    stays = [
        dict(
            quote={**quote(s, "group"), "rooms": 1, "nights": s["nights"]},
            hotel=s["hotel_name"],
            room=s["room_name"],
            plan="旧演示房型",
            capacity=s["max_guests"],
            bed=s["bed_type"],
            window=s["window_type"],
            refundable=s["is_refundable"],
            desk_24h=s["has_24h_front_desk"],
            checkin=old["checkin_date"],
            checkout=old["checkout_date"],
        )
        for s in raw["room_rates"]
    ]
    return dict(
        query=q,
        transports=transports,
        stays=stays,
        legacy=True,
        demo=True,
        provider_status={
            s["key"]: dict(status="disabled", reason="旧演示，只有去程")
            for s in raw["provider_status"]
        },
    )


def read_snapshot(path: Path | None, overrides: dict, mock: bool = False) -> Snapshot:
    raw = {}
    if path:
        text = path.read_text(encoding="utf-8-sig")
        raw = legacy(text) if path.suffix.lower() == ".html" else json.loads(text)
    if not isinstance(raw, dict) or raw.get("schema_version", 2) != 2:
        raise ValueError("schema_version 不支持，请升级生成器")
    if not isinstance(raw.get("query", {}), dict):
        raise ValueError("query 必须为对象")
    query = raw.get("query", {})
    bound = any(raw.get(k) for k in ("transports", "stays", "transfers", "bundles"))
    for k, v in overrides.items():
        if v is not None:
            if bound and k in {"origin", "destination"} and v != query.get(k):
                raise ValueError(f"{k} 与快照绑定的路线不同，请另用不含旧报价的输入重新查询")
            if k == "hotel_area" and raw.get("stays") and v != query.get(k, ""):
                raise ValueError("hotel_area 与快照住宿区域不符，请先移除原有住宿报价")
            query[k] = v
    raw["query"] = query
    if mock and not raw.get("demo"):
        raise ValueError("--mock 只接收 demo=true 的合成样例")
    return Snapshot.model_validate(raw)
