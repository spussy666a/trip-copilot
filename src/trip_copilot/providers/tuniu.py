"""Tuniu domestic one-way fares and optional hotel fallback."""

import re
from collections import deque
from time import monotonic

from ..engine.pricing import price_product
from ..models import ProviderStatus, StayOffer, TransportOffer, parse_fen
from ..resolver import unknown_evidence
from . import base
from .base import Page, Runner, count, currency, local, matches, route, rows
from .rollinggo_mcp import (
    cancellation,
    hotel_context,
    hotel_details,
    rate_fields,
    room_fields,
    unique_rates,
)

SEATS = {
    "edz": "二等座",
    "ydz": "一等座",
    "swz": "商务座",
    "tdz": "特等座",
    "dw": "动卧",
    "ydw": "一等卧",
    "edw": "二等卧",
    "gjrw": "高级软卧",
    "rw": "软卧",
    "rz": "软座",
    "yw": "硬卧",
    "yz": "硬座",
    "wz": "无座",
}


def _flight(page: Page, data, flight, cabin, q, direction, detail):
    if flight.get("type", "直飞") not in ("直飞", "direct"):
        page.reason = "部分或全部航班非直飞"
        return
    code = flight["flightNumber"]
    dep = local(flight["departureTime"])
    seat = cabin.get("cabinClass")
    kg = re.fullmatch(
        r"免费托运行李额\s*([0-9]{1,2})\s*(?:公斤|kg)", cabin.get("baggageInfo") or "", re.I
    )
    price = cabin.get("basePrice")
    # The domestic flight contract explicitly quotes basePrice and totalTax
    # in yuan. https://open.tuniu.com/mcp/docs/apidoc/mcp/flightMCP.html
    unit_currency = currency(data, flight, cabin, default="CNY")
    tax = parse_fen(cabin.get("totalTax"), unit_currency)
    available = count(cabin.get("remainingSeats"))
    terms = cabin.get("refundChangeRule")
    allowance = int(kg[1]) if kg else None
    identity = (
        "flight",
        direction,
        code,
        dep.isoformat(),
        seat,
        cabin.get("cabinPriceId"),
        price,
        detail,
        flight["departureAirport"],
        flight["arrivalAirport"],
        flight["arrivalTime"],
    )
    known = detail and seat and cabin.get("cabinPriceId") and parse_fen(price) is not None
    quote = page.quote(
        "tuniu",
        identity,
        price,
        currency=unit_currency,
        unit="person",
        basis="known" if known else "lead",
        tax_included=cabin.get("taxIncluded", False),
        tax_fen=tax,
        available=available,
        terms=None if unknown_evidence(terms) else terms,
        baggage_included=allowance > 0 if allowance is not None else None,
    )
    offer = TransportOffer(
        quote=quote,
        direction=direction,
        mode="flight",
        code=code,
        origin=flight["departureAirport"],
        destination=flight["arrivalAirport"],
        seat=seat,
        depart_at=dep,
        arrive_at=local(flight["arrivalTime"]),
        included_kg=allowance,
        purchase_condition=cabin.get("buyCondition"),
        origin_gcj02=flight.get("departureGcj02"),
        destination_gcj02=flight.get("arrivalGcj02"),
    )
    if matches(offer, q):
        page.offers.append(offer)
    else:
        page.reason = "部分或全部航班不在所选日期与时窗内"


def flights(page, data, q, direction, selected=None):
    if data["successCode"] is not True:
        raise ValueError
    if selected is None:
        page.add_rows(
            rows(data, "data"), lambda item: _flight(page, data, item, item, q, direction, False)
        )
    else:
        (flight,) = rows(data, "flightInfo")
        if (
            flight["flightNumber"] != selected.code
            or local(flight["departureTime"]) != selected.depart_at
            or local(flight["arrivalTime"]) != selected.arrive_at
            or flight["departureAirport"] != selected.origin
            or flight["arrivalAirport"] != selected.destination
        ):
            raise ValueError("航班详情与搜索条件不一致")
        page.add_rows(
            rows(data, "cabinInfo"),
            lambda item: _flight(page, data, flight, item, q, direction, True),
        )


def trains(page, data, q, direction, *, g_only=False):
    if data["successCode"] is not True:
        raise ValueError

    def parse(item):
        code = item["trainNum"]
        if g_only and not re.fullmatch(r"G[0-9]+", code):
            return
        if not code.startswith(("G", "D", "C")) or item.get("trainType") in (
            "transfer",
            "中转",
            "换乘",
        ):
            page.reason = "部分或全部车次非直达高铁或动车"
            return
        dep = local(item["departureTime"])
        arr = local(item["arrivalTime"])
        price = item["price"]
        if not isinstance(price, dict):
            raise ValueError
        found = False
        for key, seat in SEATS.items():
            amount = price.get(key + "Price")
            if parse_fen(amount) is None:
                continue
            found = True
            available = count((item.get("seatAvailable") or {}).get(key + "Num"))
            quote = page.quote(
                "tuniu",
                ("rail", direction, code, dep.isoformat(), seat),
                amount,
                currency=currency(data, item, price),
                unit="person",
                basis="known",
                tax_included=True,
                available=available,
            )
            offer = TransportOffer(
                quote=quote,
                direction=direction,
                mode="rail",
                code=code,
                seat=seat,
                origin=item["departStationName"],
                destination=item["destStationName"],
                depart_at=dep,
                arrive_at=arr,
            )
            if matches(offer, q):
                page.offers.append(offer)
            else:
                page.reason = "部分或全部车次不在所选日期与时窗内"
        if not found:
            page.reason = "没有可核对的同席别价格"

    page.add_rows(rows(data, "data"), parse)


def hotels(page, data, q):
    if data["success"] is not True:
        raise ValueError

    def parse(item):
        hotel_id = count(item["hotelId"])
        if not hotel_id:
            raise ValueError
        quote = page.quote(
            "tuniu",
            ("hotel", hotel_id, str(q.checkin), str(q.checkout)),
            item.get("lowestPrice"),
            currency=currency(data, item, default="CNY"),
        )
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=item["hotelName"],
                room=item.get("roomName"),
                window=item.get("roomWindow"),
                checkin=q.checkin,
                checkout=q.checkout,
            )
        )
        page.hotel_ids.append(hotel_id)

    page.add_rows(rows(data, "hotels"), parse)


def hotel_detail(page, data, q, hotel_id):
    if (
        data.get("success", True) is not True
        or count(data["hotelId"]) != hotel_id
        or data.get("checkIn", str(q.checkin)) != str(q.checkin)
        or data.get("checkOut", str(q.checkout)) != str(q.checkout)
    ):
        raise ValueError("酒店不匹配")

    rates = []

    def identify(room, plan):
        identity = (
            "hotel",
            hotel_id,
            str(q.checkin),
            str(q.checkout),
            room["roomTypeId"],
            plan["vendorRatePlanId"],
        )
        rates.append((room, plan, identity))

    def parse(room, plan, identity):
        terms, can_cancel, conflict = cancellation(data, room, plan)
        price = plan.get("totalPrice", plan.get("rmbPrices"))
        if not isinstance(price, (str, int, float)) or isinstance(price, bool):
            price = None
        unit_currency = currency(data, room, plan, default="CNY")
        fields = rate_fields(data, room, plan, q)
        if parse_fen(price, unit_currency) is None:
            fields["basis"] = "lead"
        quote = page.quote(
            "tuniu",
            identity,
            price,
            currency=unit_currency,
            terms=terms,
            **fields,
        )
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=data["hotelName"],
                room=room["roomTypeName"],
                plan=plan["ratePlanName"],
                refundable=can_cancel,
                cancellation_conflict=conflict,
                **room_fields(data, room, plan, q, "tuniu"),
            )
        )

    def room_plans(room):
        plans = rows(room, "ratePlans")
        info = {k: v for k, v in room.items() if k != "ratePlans"}
        page.add_rows(plans, lambda plan: identify(info, plan))

    page.add_rows(rows(data, "roomTypes"), room_plans)
    unique_rates(page, rates, parse)


def _ranked(q, direction, candidates, args):
    # Break ties deterministically. At neutral preference an hour saved offsets 60 yuan.
    first = min(o.arrive_at for o in candidates)

    def priority(offer):
        price = offer.quote.amount_fen
        minutes = (offer.arrive_at - first).total_seconds() / 60
        return (
            price is None,
            (price or 0) * (1 - q.time_weight) + minutes * 100 * q.time_weight,
            offer.arrive_at,
            offer.code,
        )

    seen = set()
    for best in sorted(candidates, key=priority):
        if best.code not in seen:
            seen.add(best.code)
            yield direction, best, args, len(seen)


async def flight_details(run, selected):
    """Give each direction its first try before spending quota on fallbacks."""
    q = run.query
    queues = deque(_ranked(q, *leg) for leg in selected)
    while queues:
        queue = queues.popleft()
        entry = next(queue, None)
        if entry is None:
            continue
        direction, best, args, rank = entry
        if monotonic() >= run.started + base.TOTAL_SECONDS:
            status = run.status["tuniu.flight." + direction]
            status.possibly_truncated = True
            status.reason = "详情超时，未继续递补"
            continue
        name = f"flight.{direction}.detail" + (f".{rank}" if rank > 1 else "")
        # Runner reads fresh cache entries before checking the account block.
        page = await run.request(
            name,
            "multiCabinDetails",
            {**args, "flightNo": best.code},
            lambda p, d: flights(p, d, q, direction, best),
            detail=True,
            context=(
                "flight-terms-v2",
                best.origin,
                best.destination,
                best.depart_at.isoformat(),
                best.arrive_at.isoformat(),
            ),
        )
        key = "tuniu." + name
        status = run.status[key] = run.status[key].model_copy()
        label = "首选" if rank == 1 else "递补"
        status.reason = " · ".join(filter(None, (label + " " + best.code, status.reason)))
        offers = page.offers if page and status.status != "expired" else ()
        shortfalls = []
        for offer in offers:
            missing = price_product(q, offer).missing
            if offer.quote.available is None:
                missing.append("同舱库存未知")
            elif offer.quote.available < q.adults:
                missing.append("同舱库存不足")
            if not missing and offer.quote.basis == "known":
                break
            shortfalls.extend(missing or ["缺少可核对票价"])
        else:
            if shortfalls:
                status.reason += " · " + "、".join(dict.fromkeys(shortfalls))
            queues.append(queue)


async def probe(run: Runner):
    """Exactly one first-page request per mode, stopping on the first failure."""
    q = run.query
    args = {
        "departureCityName": q.origin,
        "arrivalCityName": q.destination,
        "departureDate": str(q.depart),
    }

    def parse(page, data):
        page.upstream_count = len(rows(data, "data"))
        page.possibly_truncated = (count(data.get("totalPageNum")) or 0) > 1
        if mode == "flight":
            flights(page, data, q, "out")
        else:
            trains(page, data, q, "out", g_only=True)
        if page.possibly_truncated:
            page.reason = "仅查首页，可能截断"

    for mode, tool in (("flight", "searchLowestPriceFlight"), ("rail", "searchLowestPriceTrain")):
        if mode == "rail" and run.probe_limit == 1:
            run.status["tuniu.rail.out"] = ProviderStatus(
                status="limited", calls=0, reason="启动时配额仅余一次，未查询列车"
            )
            break
        page = await run.request(f"{mode}.out", tool, args, parse)
        if page is None or run.status[f"tuniu.{mode}.out"].status in ("invalid", "expired"):
            break


async def collect(run: Runner):
    q = run.query

    selected = []
    for mode in ("flight", "rail"):
        if mode not in q.modes:
            continue
        tool = "searchLowestPriceFlight" if mode == "flight" else "searchLowestPriceTrain"
        parser = flights if mode == "flight" else trains
        for direction in ("out", "back"):
            origin, dest, date, window = route(q, direction)
            args = {
                "departureCityName": origin,
                "arrivalCityName": dest,
                "departureDate": str(date),
            }
            params = {**args, "departureTime": window}
            if mode == "flight":
                params["searchType"] = "TIME"
            page = await run.request(
                f"{mode}.{direction}", tool, params, lambda p, d: parser(p, d, q, direction)
            )
            if mode == "flight" and page:
                candidates = [
                    o
                    for o in page.offers
                    if o.quote.available is None or o.quote.available >= q.adults
                ]
                if candidates:
                    selected.append((direction, candidates, args))

    await flight_details(run, selected)

    dates = {
        "checkIn": str(q.checkin),
        "checkOut": str(q.checkout),
        "adultNum": q.adults,
        "childNum": 0,
    }
    search = {**dates, "cityName": q.destination}
    if q.hotel_area:
        search["poiName"] = q.hotel_area
    page = await run.request(
        "hotel",
        "tuniuHotelSearch",
        search,
        lambda p, d: hotels(p, d, q),
        hotel=True,
        context=hotel_context(q),
    )
    await hotel_details(
        run,
        page,
        "tuniuHotelDetail",
        lambda hid: {**dates, "hotelId": hid, "roomNum": q.rooms},
        hotel_detail,
    )
