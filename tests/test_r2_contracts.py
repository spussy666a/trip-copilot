"""Synthetic hotel, flight, quota and transfer contracts. No vendor environment needed."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

import httpx
import pytest

from trip_copilot.cache import Cache
from trip_copilot.engine.combine import build_report
from trip_copilot.engine.pricing import price_product
from trip_copilot.models import CN, Snapshot
from trip_copilot.providers import amap, base, rollinggo_mcp, tuniu

SAMPLE = Path(__file__).parent / "fixtures/sha-ctu-weekend.json"


def trip():
    return Snapshot.model_validate_json(SAMPLE.read_bytes())


def hotel_data(provider, hotel_id):
    common = dict(
        hotelId=hotel_id,
        checkIn="2027-01-08",
        checkOut="2027-01-10",
        propertyKey=f"branch-{hotel_id}",
        success=True,
        currency="CNY",
        policies={"checkInTime": "14:00", "holdUntil": "2027-01-09 04:00", "desk24h": True},
    )
    hotel = f"春熙路 · 青禾 {hotel_id} 店"
    room = {"hasWindow": True, "maxOccupancy": 2, "bedType": "大床"}
    plan = dict(ratePlanName="双早灵活价", mealAmount=2, isOnRequest=False, available=3)
    if provider == "rollinggo":
        a = dict(
            plan,
            roomInfo=room,
            roomNameCn="街景房",
            ratePlanId=1,
            averagePrice=300 + hotel_id,
            cancelPolicy="免费取消",
        )
        b = dict(
            a,
            ratePlanId=2,
            ratePlanName="含早申请价",
            roomNameCn="花园房",
            isOnRequest=True,
            averagePrice=350 + hotel_id,
        )
        return dict(
            common,
            name=hotel,
            roomRatePlans=[a, b],
            bookingUrl=f"https://rollinggo.cn/pages/hotel/detail/index?hotelId={hotel_id}",
        )
    a = dict(
        plan,
        vendorRatePlanId=1,
        priceUnit="stay_total",
        taxIncluded=True,
        count=2,
        cancelDesc="免费取消",
        rmbPrices="662.10",
    )
    b = dict(
        plan, vendorRatePlanId=2, ratePlanName="首夜参考", rmbPrices="259", cancelDesc="不可取消"
    )
    return dict(
        common,
        hotelName=hotel,
        roomTypes=[dict(room, roomTypeName="街景房", roomTypeId=1, ratePlans=[a, b])],
    )


async def replay(provider, q, directory, call, part="hotel"):
    with Cache(directory).batch(offline=False) as cache:
        run = base.Runner(provider, q, cache, False, call, monotonic())
        run.allowed = {part}
        await (rollinggo_mcp if provider == "rollinggo" else tuniu).collect(run)
    return run


def hotel_call(provider, calls, bad=None):
    async def call(tool, args):
        calls.append((tool, args.get("hotelId")))
        if tool in {"searchHotels", "tuniuHotelSearch"}:
            items = [dict(hotelId=i, hotelName=f"春熙路 · 青禾 {i} 店") for i in range(1, 6)]
            return dict(success=True, hotelList=items, hotels=items)
        assert tool in {"getHotelDetail", "tuniuHotelDetail"}
        if bad == args["hotelId"]:
            raise RuntimeError
        return hotel_data(provider, args["hotelId"])

    return call


@pytest.mark.parametrize(
    "provider,k,details",
    [
        ("rollinggo", 5, 5),
        ("rollinggo", 2, 2),
        ("rollinggo", 0, 0),
        ("tuniu", 5, 4),
        ("tuniu", 2, 2),
    ],
)
async def test_top_k(tmp_path, monkeypatch, provider, k, details):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    q.hotel_top_k = k
    calls = []
    run = await replay(provider, q, tmp_path, hotel_call(provider, calls))
    assert [i for _, i in calls] == [None, *range(1, details + 1)]
    rooms = [x for x in run.offers if x.room]
    assert len(rooms) == 2 * details
    assert len({s.quote.id for s in rooms}) == len(rooms)
    if k < 5:
        assert run.status[provider + ".hotel"].possibly_truncated
    if provider == "tuniu" and k == 5:
        assert run.status["tuniu.hotel.detail.5"].status == "limited"
    for i, stay in enumerate(rooms):
        assert stay.earliest.hour == 14 and stay.hold_until.hour == 4
        assert stay.desk_24h and stay.desk_source == provider
        assert stay.capacity == 2 and stay.bed == "大床" and stay.window == "有窗"
        assert stay.breakfasts == 2
        assert stay.quote.available == (3 if provider == "rollinggo" or i % 2 else 2)
        bill = price_product(q, stay)
        if provider == "rollinggo":
            assert stay.confirmed == (i % 2 == 0)
            assert bill.estimates == (301 + i // 2 + 50 * (i % 2)) * 200
            assert not bill.known
        elif i % 2:
            assert stay.quote.basis == "lead" and not bill.charges
        else:
            assert bill.known == 66210 and not bill.missing


async def test_bad_detail_does_not_drop_siblings(tmp_path):
    calls = []
    run = await replay("rollinggo", trip().query, tmp_path, hotel_call("rollinggo", calls, 2))
    assert run.status["rollinggo.hotel.detail.2"].status == "error"
    assert len(calls) == 6 and len(run.offers) == 13


async def test_detail_deadline(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(base, "TOTAL_SECONDS", 0)
    run = await replay("rollinggo", trip().query, tmp_path, hotel_call("rollinggo", calls))
    assert len(calls) == 1 and "超时" in run.status["rollinggo.hotel"].reason


@pytest.mark.parametrize(
    "changes",
    [
        {"nights": 1},
        {"adultNum": 1},
        {"roomNum": 2},
        {"taxIncluded": None},
        {"taxIncluded": False},
        {"includesTax": False},
        {"priceUnit": "first_night"},
        {"priceUnit": None},
        {"currency": "USD"},
        {"rmbPrices": "¥3xx"},
        {"rmbPrices": [123, 234]},
        {"checkIn": "2027-01-09"},
    ],
)
def test_ambiguous_rate_is_never_multiplied(changes):
    d = hotel_data("tuniu", 1)
    d["roomTypes"][0]["ratePlans"][0].update(changes)
    now = datetime.now(CN)
    page = base.Page(observed_at=now, expires_at=now + timedelta(minutes=5))
    q = trip().query
    tuniu.hotel_detail(page, d, q, 1)
    assert page.offers[0].quote.basis == "lead"
    assert not price_product(q, page.offers[0]).charges


@pytest.mark.parametrize(
    "value,expected", [(True, None), (False, 0), ("有", None), ("3", 3), (0, 0)]
)
def test_availability_is_a_count(value, expected):
    d = hotel_data("rollinggo", 1)
    d["roomRatePlans"][0].update(available=value, isOnRequest="false")
    now = datetime.now(CN)
    page = base.Page(observed_at=now, expires_at=now + timedelta(minutes=5))
    rollinggo_mcp.detail(page, d, trip().query, 1)
    assert page.offers[0].quote.available == expected
    assert page.offers[0].confirmed is None


def flight_call(calls, failure="error"):
    flights = [
        dict(
            flightNumber=code,
            basePrice=price,
            remainingSeats=seats,
            cabinClass="经济舱",
            departureTime="2027-01-08 19:00",
            arrivalTime="2027-01-08 " + arr,
            departureAirport="上海虹桥",
            arrivalAirport="成都双流",
        )
        for code, price, arr, seats in [
            ("TC100", 200, "21:00", 1),
            ("TC101", 400, "23:00", 3),
            ("TC102", 490, "22:00", 4),
        ]
    ]

    async def call(tool, args):
        if tool == "searchLowestPriceFlight":
            calls.append(args["departureDate"])
            return dict(
                successCode=True, data=flights if args["departureCityName"] == "上海" else []
            )
        assert tool == "multiCabinDetails"
        code = args["flightNo"]
        calls.append(code)
        if code == "TC101":
            if failure == "error":
                raise RuntimeError
            if failure == "timeout":
                raise TimeoutError
            return dict(successCode=True, flightInfo=[flights[1]], cabinInfo=[])
        assert code == "TC102"
        cabin = dict(
            cabinPriceId="fixture",
            basePrice=490,
            totalTax=50,
            remainingSeats=4,
            cabinClass="经济舱",
            baggageInfo="免费托运行李额 20 公斤",
            refundChangeRule="不可退",
        )
        return dict(successCode=True, flightInfo=[flights[2]], cabinInfo=[cabin])

    return call


@pytest.mark.parametrize("failure", ["error", "timeout", "empty", "prefer_time"])
async def test_flight_fallback_and_charged_attempts(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    calls = []
    q = trip().query
    if failure == "prefer_time":
        q.time_weight = 0.9
    run = await replay("tuniu", q, tmp_path, flight_call(calls, failure), "flight")
    assert calls[2:] == (["TC102"] if failure == "prefer_time" else ["TC101", "TC102"])
    assert run.offers[-1].quote.basis == "known" and run.offers[-1].code == "TC102"
    assert sum(s.calls for s in run.status.values()) == len(calls)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(lambda _: Cache(tmp_path / ".trip-copilot").reserve(run.account), range(12))
        )
    assert results.count(None) == 5 - len(calls)


def quota_race(tmp_path):
    def contest(at):
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(lambda _: Cache(tmp_path).reserve("shared", now=at), range(12)))

    assert contest(0).count(None) == 5
    assert set(contest(59.999)) == {60}
    for i in range(1, 10):
        assert contest(60 * i).count(None) == 5
    assert set(contest(86400 - 0.01)) == {86400}
    assert contest(86400).count(None) == 5


def test_quota_window_boundaries(tmp_path):
    quota_race(tmp_path)


async def transfer_case(tmp_path):
    s = trip()
    s.transfers = []
    s.transports[0].destination_gcj02 = (104.1, 30.5)
    s.transports[1].origin_gcj02 = (104.2, 30.6)
    s.stays[0].gcj02 = (104.3, 30.7)
    specs = [
        dict(slot="out_end", transport_id="out1", stay_id="stay1"),
        dict(slot="back_start", transport_id="back1", stay_id="stay1"),
    ]
    routes = amap.validate_routes(json.dumps(specs).encode(), s)
    calls = []

    def drive(req):
        calls.append(req.url.params["origin"])
        if len(calls) == 2:
            return httpx.Response(429)
        return httpx.Response(
            200,
            json=dict(
                status="1", route={"taxi_cost": "32.40", "paths": [{"cost": {"duration": "421"}}]}
            ),
        )

    transport = httpx.MockTransport(drive)
    await amap.collect_routes(
        s.model_copy(deep=True), routes[:1], transport=transport, cache_dir=tmp_path
    )
    offline = await amap.collect_routes(
        s.model_copy(deep=True), routes, offline=True, cache_dir=tmp_path
    )
    assert (
        len(offline.transfers) == 1
        and offline.provider_status["amap.back_start"].status == "cache_miss"
    )
    await amap.collect_routes(s, routes, transport=transport, cache_dir=tmp_path)
    assert calls == ["104.100000,30.500000", "104.300000,30.700000"]
    assert s.provider_status["amap.out_end"].status == "cached"
    assert s.provider_status["amap.back_start"].status == "limited"
    assert s.transfers[0].observed_at == offline.transfers[0].observed_at
    assert s.transfers[0].amount_fen == 3240 and s.transfers[0].minutes == 8
    return s


async def test_amap_per_leg(tmp_path):
    s = await transfer_case(tmp_path)
    c = build_report(s, datetime.now(CN)).combinations[0]
    assert c.home_at is None and c.total_fen is None and c.hotel_at and c.known_fen == 340000
    assert not c.excluded
    with pytest.raises(ValueError):
        amap.validate_routes(b'[{"slot":"back_end","transport_id":"back1"}]', s)


def test_rollinggo_explicit_tax_inclusive_total():
    d = hotel_data("rollinggo", 1)
    d["roomRatePlans"][0].update(totalPrice="685.20", taxIncluded=True)
    now = datetime.now(CN)
    page = base.Page(observed_at=now, expires_at=now + timedelta(minutes=5))
    q = trip().query
    rollinggo_mcp.detail(page, d, q, 1)
    bill = price_product(q, page.offers[0])
    assert bill.known == 68520 and not bill.has_estimates
