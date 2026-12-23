"""Mainland redirect mode. No price lock, booking, or order tools."""

from ..models import ProviderStatus, StayOffer, parse_fen
from .base import Runner, count, currency, refundable, rows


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
        or data["hotelId"] != hotel_id
        or data["checkIn"] != str(q.checkin)
        or data["checkOut"] != str(q.checkout)
    ):
        raise ValueError("酒店或日期不匹配")

    def parse(plan):
        info = plan.get("roomInfo") or {}
        request = plan.get("isOnRequest")
        room = plan.get("roomNameCn") or plan["roomName"]
        price = plan.get("averagePrice")
        unit_currency = currency(data, plan)
        # https://docs.rollinggo.store/zh/guides/tools §3 defines averagePrice
        # as a tax-inclusive, discounted per-room nightly average. Any explicit
        # conflict or unknown flag in the actual response overrides that contract.
        flags = [
            level[key]
            for level in (data, plan)
            for key in ("taxIncluded", "isTaxIncluded", "includeTax", "includesTax", "tax_included")
            if key in level
        ]
        included = all(value is True for value in flags)
        tax = True if included else (False if any(value is False for value in flags) else None)
        estimated = included and parse_fen(price, unit_currency) is not None
        identity = ("hotel", hotel_id, str(q.checkin), str(q.checkout), plan["ratePlanId"], room)
        quote = page.quote(
            "rollinggo",
            identity,
            price,
            currency=unit_currency,
            unit="nightly_average",
            tax_included=tax,
            basis="estimate" if estimated else "lead",
            adults=q.adults,
            rooms=q.rooms,
            nights=q.nights,
            terms=plan.get("cancelPolicy"),
            link=_link(data),
        )
        window = info.get("hasWindow")
        page.offers.append(
            StayOffer(
                quote=quote,
                hotel=data["name"],
                room=room,
                plan=plan["ratePlanName"],
                capacity=count(info.get("maxOccupancy")),
                bed=plan.get("bedTypeDescription"),
                window=("有窗" if window else "无窗") if isinstance(window, bool) else None,
                breakfasts=count(plan.get("mealAmount")),
                refundable=refundable(quote.terms),
                confirmed=not request if isinstance(request, bool) else None,
                checkin=q.checkin,
                checkout=q.checkout,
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
    if page and page.hotel_ids:
        hotel_id = page.hotel_ids[0]
        params = {
            "hotelId": hotel_id,
            "dateParam": {"checkInDate": str(q.checkin), "checkOutDate": str(q.checkout)},
            "occupancyParam": {"roomCount": q.rooms, "adultCount": q.occupancy[0], "childCount": 0},
        }
        await run.request(
            "hotel.detail",
            "getHotelDetail",
            params,
            lambda p, d: detail(p, d, q, hotel_id),
            hotel=True,
            detail=True,
        )
