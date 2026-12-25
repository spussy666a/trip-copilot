"""Mainland redirect mode. No price lock, booking, or order tools."""

from datetime import datetime, time
from time import monotonic

from ..models import CN, ProviderStatus, StayOffer, parse_fen
from . import base
from .base import Runner, count, currency, local, refundable, rows


def _time(value, day):
    if not value:
        return None
    if len(value) >= 16:
        return local(value)
    return datetime.combine(day, time.fromisoformat(value), CN)


def room_fields(data, room, plan, q, source):
    """Only explicit hotel policy evidence can resolve a late arrival."""
    policy = {**data, **(data.get("policies") or {}), **room, **plan}
    desk = policy.get("desk_24h", policy.get("desk24h"))
    request = policy.get("isOnRequest")
    window = policy.get("hasWindow")
    return dict(
        capacity=count(policy.get("maxOccupancy")),
        bed=policy.get("bedTypeDescription") or policy.get("bedType"),
        window=("有窗" if window else "无窗")
        if isinstance(window, bool)
        else policy.get("roomWindow"),
        breakfasts=count(plan.get("mealAmount", plan.get("breakfasts"))),
        refundable=refundable(plan.get("cancelPolicy") or plan.get("cancelDesc")),
        cancel_by=local(plan["cancelBy"]) if plan.get("cancelBy") else None,
        confirmed=not request if isinstance(request, bool) else None,
        checkin=q.checkin,
        checkout=q.checkout,
        earliest=_time(policy.get("earliest", policy.get("checkInTime")), q.checkin),
        hold_until=_time(policy.get("hold_until", policy.get("holdUntil")), q.checkin),
        desk_24h=desk if isinstance(desk, bool) else None,
        desk_source=source if isinstance(desk, bool) else None,
        property_key=data.get("propertyKey"),
        gcj02=data.get("gcj02"),
    )


def rate_fields(data, room, plan, q, *, average=False):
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
        if not run.offline and (run.blocked or monotonic() >= run.started + base.TOTAL_SECONDS):
            reasons.append(
                f"{run.blocked.reason if run.blocked else '详情超时'}，剩余 {len(selected) - i} 家未查"
            )
            break
        name = "hotel.detail" + (f".{i + 1}" if i else "")
        await run.request(
            name,
            tool,
            params(hotel_id),
            lambda p, d, hid=hotel_id: parse(p, d, run.query, hid),
            hotel=True,
            detail=True,
        )
        status = run.status[f"{run.provider}.{name}"]
        status.reason = " · ".join(filter(None, (f"第 {i + 1} 家", status.reason)))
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

    def parse(plan):
        info = plan.get("roomInfo") or {}
        room = plan.get("roomNameCn") or plan["roomName"]
        average = "totalPrice" not in plan and "averagePrice" in plan
        price = plan.get("averagePrice") if average else plan.get("totalPrice")
        unit_currency = currency(data, info, plan)
        fields = rate_fields(data, info, plan, q, average=average)
        if parse_fen(price, unit_currency) is None:
            fields["basis"] = "lead"
        identity = ("hotel", hotel_id, str(q.checkin), str(q.checkout), plan["ratePlanId"], room)
        quote = page.quote(
            "rollinggo",
            identity,
            price,
            currency=unit_currency,
            **fields,
            terms=plan.get("cancelPolicy"),
            link=_link(data),
        )
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=data["name"],
                room=room,
                plan=plan["ratePlanName"],
                **room_fields(data, info, plan, q, "rollinggo"),
            )
        )

    page.add_rows(rows(data, "roomRatePlans"), parse)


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
        "hotel", "searchHotels", args, lambda p, d: hotels(p, d, q), hotel=True
    )

    def params(hotel_id):
        return {
            "hotelId": hotel_id,
            "dateParam": {"checkInDate": str(q.checkin), "checkOutDate": str(q.checkout)},
            "occupancyParam": {"roomCount": q.rooms, "adultCount": q.occupancy[0], "childCount": 0},
        }

    await hotel_details(run, page, "getHotelDetail", params, detail)
