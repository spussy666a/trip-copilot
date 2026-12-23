"""Tuniu domestic one-way fares and optional hotel fallback."""

import re
from datetime import datetime, time

from ..models import CN, StayOffer, TransportOffer, parse_fen
from .base import Page, Runner, count, currency, local, matches, refundable, route, rows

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
    terms = " · ".join(
        x
        for x in (
            cabin.get("buyCondition"),
            cabin.get("refundChangeRule"),
            cabin.get("baggageInfo"),
        )
        if x
    )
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
        terms=terms or None,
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
        included_kg=int(kg[1]) if kg else None,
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


def trains(page, data, q, direction):
    if data["successCode"] is not True:
        raise ValueError

    def parse(item):
        code = item["trainNum"]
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
    if data["hotelId"] != hotel_id:
        raise ValueError("酒店不匹配")
    start = (data.get("policies") or {}).get("checkInTime")
    earliest = datetime.combine(q.checkin, time.fromisoformat(start), CN) if start else None

    def parse(room, plan):
        identity = (
            "hotel",
            hotel_id,
            str(q.checkin),
            str(q.checkout),
            room["roomTypeId"],
            plan["vendorRatePlanId"],
        )
        terms = plan.get("cancelDesc")
        # rmbPrices does not tell us which nights or taxes this covers.
        quote = page.quote(
            "tuniu",
            identity,
            plan.get("rmbPrices"),
            currency=currency(data, room, plan, default="CNY"),
            available=count(plan.get("count")),
            terms=terms,
        )
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=data["hotelName"],
                room=room["roomTypeName"],
                plan=plan["ratePlanName"],
                bed=room.get("bedType"),
                capacity=count(room.get("maxOccupancy")),
                refundable=refundable(terms),
                earliest=earliest,
                checkin=q.checkin,
                checkout=q.checkout,
            )
        )

    def room_plans(room):
        page.add_rows(rows(room, "ratePlans"), lambda plan: parse(room, plan))

    page.add_rows(rows(data, "roomTypes"), room_plans)


async def collect(run: Runner):
    q = run.query
    # The account is shared across services. Search first. Remaining slots go
    # to one matching flight per direction, then to the backup lodging search.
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
                    best = min(
                        candidates,
                        key=lambda o: (
                            o.quote.amount_fen if o.quote.amount_fen is not None else float("inf")
                        ),
                    )
                    selected.append((direction, best, {**args, "flightNo": best.code}))

    for direction, best, args in selected:
        await run.request(
            f"flight.{direction}.detail",
            "multiCabinDetails",
            args,
            lambda p, d: flights(p, d, q, direction, best),
            detail=True,
            context=(
                best.origin,
                best.destination,
                best.depart_at.isoformat(),
                best.arrive_at.isoformat(),
            ),
        )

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
        "hotel", "tuniuHotelSearch", search, lambda p, d: hotels(p, d, q), hotel=True
    )
    if page and page.hotel_ids:
        hotel_id = page.hotel_ids[0]
        await run.request(
            "hotel.detail",
            "tuniuHotelDetail",
            {**dates, "hotelId": hotel_id, "roomNum": q.rooms},
            lambda p, d: hotel_detail(p, d, q, hotel_id),
            detail=True,
            hotel=True,
        )
