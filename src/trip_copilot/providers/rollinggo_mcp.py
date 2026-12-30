"""Mainland redirect mode. No price lock, booking, or order tools."""

import re
from datetime import datetime, time, timedelta
from time import monotonic

from ..cache import digest
from ..models import CN, DEFAULT_HOTEL_TOP_K, ProviderStatus, StayOffer, parse_fen
from . import base
from .base import Runner, count, currency, local, refundable, rows


def _time(value, day, *, hold=False, earliest=None):
    """Anchor short hotel times in their stated zone before converting to China time."""
    if not value:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", value):
        return local(value)
    if not re.match(r"^\d{2}:\d{2}", value):
        raise ValueError("日期或时刻不明")
    clock = time.fromisoformat(value)
    at = datetime.combine(day, clock, clock.tzinfo or CN).astimezone(CN)
    if hold and at.date() == day:
        if at.hour < 6 and (not earliest or at < earliest):
            at += timedelta(days=1)
        elif earliest and at < earliest:
            raise ValueError("留房日期不明")
    return at


def _values(levels, *keys):
    for level in levels:
        for fields in (level, level.get("policies") or {}):
            for key in keys:
                value = fields.get(key)
                if isinstance(value, str):
                    value = value.strip()
                if value is not None and value != "":
                    yield value


def _policy(data, room, plan, day):
    earliest = None
    deadlines = set()
    uncertain = False
    # A later room or rate may narrow check-in, but cannot redate a parent's hold.
    for level in (data, room, plan):
        for raw in _values((level,), "earliest", "checkInTime"):
            try:
                at = _time(raw, day)
            except (ValueError, TypeError, OverflowError):
                continue
            if at is not None:
                earliest = at
                break
        for raw in _values((level,), "hold_until", "holdUntil"):
            try:
                at = _time(raw, day, hold=True, earliest=earliest)
            except (ValueError, TypeError, OverflowError):
                at = None
            if at is None:
                uncertain = True
            else:
                deadlines.add(at)
    # Keep the strictest explicit limit even if another level claims a later hold.
    return dict(
        earliest=earliest,
        hold_until=min(deadlines, default=None),
        hold_uncertain=uncertain or len(deadlines) > 1,
    )


def cancellation(data, room, plan):
    terms = set(_values((data, room, plan), "cancelPolicy", "cancelDesc"))
    if len(terms) <= 1:
        text = next(iter(terms), None)
        return text, refundable(text), False
    if any(refundable(text) is False for text in terms):
        return "退改信息冲突，按不可取消处理", False, True
    return "退改信息冲突，须核实", None, True


def room_fields(data, room, plan, q, source):
    """Only explicit hotel policy evidence can resolve a late arrival."""
    levels = (plan, room, data)

    def first(*keys):
        return next(_values(levels, *keys), None)

    desks = list(_values(levels, "desk_24h", "desk24h"))
    desk = desks[0] if desks and all(x is desks[0] for x in desks) else None
    request = first("isOnRequest")
    window = first("hasWindow")
    return dict(
        capacity=count(first("maxOccupancy")),
        bed=first("bedTypeDescription", "bedType"),
        window=("有窗" if window else "无窗") if isinstance(window, bool) else first("roomWindow"),
        breakfasts=count(first("mealAmount", "breakfasts")),
        cancel_by=local(plan["cancelBy"]) if plan.get("cancelBy") else None,
        confirmed=not request if isinstance(request, bool) else None,
        checkin=q.checkin,
        checkout=q.checkout,
        **_policy(data, room, plan, q.checkin),
        desk_24h=desk if isinstance(desk, bool) else None,
        desk_source=source if isinstance(desk, bool) else None,
        property_key=data.get("propertyKey"),
        gcj02=data.get("gcj02"),
    )


def hotel_context(q):
    return None if q.hotel_top_k == DEFAULT_HOTEL_TOP_K else ("top-k", q.hotel_top_k)


_SELLER_FIELDS = ("vendorId", "supplierId", "sellerId")


def _seller_fields(row):
    # Missing and blank IDs convey the same evidence, including in duplicate checks.
    result = row.copy()
    for key in _SELLER_FIELDS:
        value = row.get(key)
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == "":
            result.pop(key, None)
        else:
            result[key] = value
    return result


def unique_rates(page, rates, parse):
    """Decide duplicates before parsing, so even conflicting raw counts stay visible."""
    unique = {}
    conflicts = set()

    def collect(row):
        room, plan, identity = row
        nested = plan.get("roomInfo") is room
        room, plan = _seller_fields(room), _seller_fields(plan)
        if nested:
            plan["roomInfo"] = room
        seller = tuple(plan.get(k, room.get(k)) for k in _SELLER_FIELDS)
        if any(x is not None for x in seller):
            identity = (*identity, seller)
        key = digest(identity)
        previous = unique.get(key)
        if previous is None:
            unique[key] = (room, plan, identity)
        elif digest(*previous[:2]) != digest(room, plan):
            conflicts.add(key)

    page.add_rows(rates, collect)
    if conflicts:
        page.skipped += len(conflicts)
        page.reason = "同一价计划有冲突，已跳过"
    page.add_rows(
        (row for key, row in unique.items() if key not in conflicts),
        lambda row: parse(*row),
    )


def rate_fields(data, room, plan, q, *, per_room=False, average=False):
    """A nightly average is never a guaranteed total, even when tax is included."""
    levels = (data, room, plan)
    flags = [
        level[key]
        for level in levels
        for key in ("taxIncluded", "isTaxIncluded", "includeTax", "includesTax", "tax_included")
        if key in level
    ]
    # RollingGo defines averagePrice as tax-inclusive per room per night.
    tax = (
        True
        if (flags or average) and all(x is True for x in flags)
        else (False if any(x is False for x in flags) else None)
    )
    available = plan.get("available")
    stock = [
        count(plan[k])
        for k in ("available", "count")
        if k in plan and not isinstance(plan[k], bool)
    ]
    remaining = min(stock) if stock and None not in stock else None
    if available is False or 0 in stock:
        remaining = 0
    fields = dict(available=remaining, tax_included=tax)
    expected = {
        "checkIn": str(q.checkin),
        "checkOut": str(q.checkout),
        "nights": q.nights,
        "stayNights": q.nights,
        "roomNum": q.rooms,
        "rooms": q.rooms,
        "roomCount": q.rooms,
        "adults": q.adults,
        "adultNum": q.adults,
    }
    if per_room:
        if not q.occupancy or len(set(q.occupancy)) != 1:
            return fields
        levels = tuple(
            part for level in levels for part in (level, level.get("occupancyParam") or {})
        )
        # The request and response both describe adults per room. Never use a
        # mismatching echo as evidence for the requested party.
        keys = ("adultCount", "adultNum", "adults")
        adults = {count(level[k]) for level in levels for k in keys if k in level}
        if adults and adults != {q.occupancy[0]}:
            if len(adults) == 1 and (actual := adults.pop()) and 0 < actual * q.rooms <= 99:
                fields["adults"] = actual * q.rooms
            return fields
        expected.update(dict.fromkeys(keys, q.occupancy[0]))
    if any(str(level[k]) != str(v) for level in levels for k, v in expected.items() if k in level):
        return fields
    covered = any(
        ("checkIn" in level and "checkOut" in level) or "nights" in level or "stayNights" in level
        for level in levels
    )
    units = [x[k] for x in levels for k in ("priceUnit", "priceBasis") if k in x]
    unit = units[0] if units else ("nightly_average" if average else None)
    if not units and "totalPrice" in plan:
        unit = "stay_total"
    if (
        not covered
        or tax is not True
        or any(x != unit for x in units)
        or average
        and unit != "nightly_average"
    ):
        return fields
    if "totalPrice" in plan and unit == "nightly_average":
        return fields
    if unit == "nightly_average":
        fields.update(unit="nightly_average", basis="estimate")
    elif unit in ("group", "stay_total") and (
        q.rooms == 1 or any(k in x for x in levels for k in ("roomNum", "rooms", "roomCount"))
    ):
        fields.update(unit="group", basis="known")
    else:
        return fields
    fields.update(adults=q.adults, rooms=q.rooms, nights=q.nights)
    return fields


async def hotel_details(run, page, tool, params, parse):
    if not page:
        return
    ids = list(dict.fromkeys(page.hotel_ids))
    selected = ids[: run.query.hotel_top_k]
    reasons = []
    if len(selected) < len(ids):
        reasons.append(f"按 Top-K 仅查前 {len(selected)} 家，共 {len(ids)} 家")
    for i, hotel_id in enumerate(selected):
        if monotonic() >= run.started + base.TOTAL_SECONDS:
            reasons.append(f"详情超时，剩余 {len(selected) - i} 家未查")
            break
        name = "hotel.detail" + (f".{i + 1}" if i else "")
        # A blocked account can still read an unexpired page without reserving quota.
        detail = await run.request(
            name,
            tool,
            params(hotel_id),
            lambda p, d, hid=hotel_id: parse(p, d, run.query, hid),
            hotel=True,
            detail=True,
            context=("hotel-rates-v3", run.query.hotel_top_k),
        )
        key = f"{run.provider}.{name}"
        status = run.status[key] = run.status[key].model_copy()
        conflict = detail.reason if detail and detail.skipped else ""
        status.reason = " · ".join(filter(None, (f"第 {i + 1} 家", status.reason, conflict)))
        if status.status in ("limited", "timeout", "unauthorized"):
            reasons.append(f"第 {i + 1} 家详情未取得")
    if reasons:
        status = run.status[f"{run.provider}.hotel"]
        status.possibly_truncated = True
        status.reason = " · ".join(filter(None, (status.reason, *reasons)))


def _link(data):
    expected = f"https://rollinggo.cn/pages/hotel/detail/index?hotelId={data['hotelId']}"
    return expected if data.get("bookingUrl") == expected else None


def hotels(page, data, q):
    if data.get("success", True) is not True:
        raise ValueError

    def parse(item):
        if item.get("areaCode", "CN") != "CN":
            return
        hotel_id = item["hotelId"]
        if type(hotel_id) is not int or hotel_id <= 0:
            raise ValueError
        price = item.get("price") or item.get("priceInfo") or {}
        amount = (
            price.get("lowestPrice", price.get("minPrice"))
            if price.get("hasPrice", True) is True
            else None
        )
        quote = page.quote(
            "rollinggo",
            ("hotel", hotel_id, str(q.checkin), str(q.checkout)),
            amount,
            currency=currency(data, item, price),
            unit="first_night",
            link=_link(item),
        )
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=item.get("name") or item.get("hotelName"),
                checkin=q.checkin,
                checkout=q.checkout,
            )
        )
        page.hotel_ids.append(hotel_id)

    page.add_rows(
        rows(data, "hotelInformationList" if "hotelInformationList" in data else "hotelList"), parse
    )


def detail(page, data, q, hotel_id):
    if (
        data["success"] is not True
        or type(data["hotelId"]) is not int
        or data["hotelId"] != hotel_id
        or data["checkIn"] != str(q.checkin)
        or data["checkOut"] != str(q.checkout)
    ):
        raise ValueError("酒店或日期不匹配")

    rates = []

    def identify(plan):
        room = plan.get("roomNameCn") or plan["roomName"]
        identity = ("hotel", hotel_id, str(q.checkin), str(q.checkout), plan["ratePlanId"], room)
        rates.append((plan.get("roomInfo") or {}, plan, identity))

    def parse(info, plan, identity):
        room = plan.get("roomNameCn") or plan["roomName"]
        average = "totalPrice" not in plan and "averagePrice" in plan
        price = plan.get("averagePrice") if average else plan.get("totalPrice")
        unit_currency = currency(data, info, plan)
        fields = rate_fields(data, info, plan, q, per_room=True, average=average)
        if parse_fen(price, unit_currency) is None:
            fields["basis"] = "lead"
        terms, can_cancel, conflict = cancellation(data, info, plan)
        quote = page.quote(
            "rollinggo",
            identity,
            price,
            currency=unit_currency,
            **fields,
            terms=terms,
            link=_link(data),
        )
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=data["name"],
                room=room,
                plan=plan["ratePlanName"],
                refundable=can_cancel,
                cancellation_conflict=conflict,
                **room_fields(data, info, plan, q, "rollinggo"),
            )
        )

    page.add_rows(rows(data, "roomRatePlans"), identify)
    unique_rates(page, rates, parse)


async def collect(run: Runner):
    q = run.query
    if q.nights > 28 or len(set(q.occupancy)) != 1:
        run.status["rollinggo.hotel"] = ProviderStatus(
            status="disabled", reason="仅支持每间人数相同、最多 28 晚"
        )
        return
    place = q.destination + q.hotel_area
    args = {
        "place": place,
        "placeType": "景点" if q.hotel_area else "城市",
        "originQuery": f"{place}附近，{q.checkin} 入住 {q.nights} 晚，{q.adults} 位成人 {q.rooms} 间",
        "checkInParam": {
            "checkInDate": str(q.checkin),
            "stayNights": q.nights,
            "adultCount": q.occupancy[0],
        },
    }
    page = await run.request(
        "hotel",
        "searchHotels",
        args,
        lambda p, d: hotels(p, d, q),
        hotel=True,
        context=hotel_context(q),
    )

    def params(hotel_id):
        return {
            "hotelId": hotel_id,
            "dateParam": {"checkInDate": str(q.checkin), "checkOutDate": str(q.checkout)},
            "occupancyParam": {"roomCount": q.rooms, "adultCount": q.occupancy[0], "childCount": 0},
        }

    await hotel_details(run, page, "getHotelDetail", params, detail)
