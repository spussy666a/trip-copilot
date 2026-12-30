"""Synthetic records shaped like public examples. No external CLI, keys or network."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from statistics import quantiles
from time import perf_counter

import httpx
import pytest

from trip_copilot.cache import Cache
from trip_copilot.engine.pricing import price_product
from trip_copilot.models import CN, Snapshot, TripQuery
from trip_copilot.providers import base, collect, fliggy, rollinggo_mcp, tuniu
from trip_copilot.providers.mcp import Client, Limited

ALL = {"fliggy", "tuniu", "rollinggo"}


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for key in (
        "FLYAI_API_KEY",
        "ROLLINGGO_API_KEY",
        "TUNIU_ACCESS_TOKEN",
        "TUNIU_API_KEY",
        "FLIGGY_CLI_PATH",
        "TUNIU_ACCOUNT_ALIAS",
        "FLIGGY_ACCOUNT_ALIAS",
        "ROLLINGGO_ACCOUNT_ALIAS",
    ):
        monkeypatch.delenv(key, raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("external call")

    monkeypatch.setattr("trip_copilot.config._user_environment", lambda _: "")
    monkeypatch.setattr("trip_copilot.config._user_file", lambda _: None)
    monkeypatch.setattr(fliggy, "installed", lambda **_: None)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


@pytest.fixture
def snapshot():
    return Snapshot(
        query=TripQuery(
            origin="上海",
            destination="成都",
            depart="2027-01-08",
            return_date="2027-01-10",
            adults=2,
            hotel_area="春熙路",
            out_window="18:00-23:59",
        )
    )


def page():
    now = datetime.now(CN)
    return base.Page(observed_at=now, expires_at=now + timedelta(minutes=5))


def trip(day, mode):
    return {
        "marketingTransportNo": "TC1234" if mode == "flight" else "G1234",
        "depStationName": "出发站",
        "arrStationName": "到达站",
        "depDateTime": day + " 20:00",
        "arrDateTime": day + " 23:10",
    }


def fly_item(day, mode):
    return {
        "adultPrice": "¥400.00",
        "journeys": [{"journeyType": "直达", "segments": [trip(day, mode)]}],
        "jumpUrl": "javascript:alert(1)",
    }


def fake_flyai(calls):
    async def call(tool, args):
        calls.append((tool, args))
        if tool == "search-hotel":
            items = [
                {"name": "样例酒店", "price": "¥618", "detailUrl": "http://invalid.example/private"}
            ]
        else:
            items = [fly_item(args["dep-date"], "flight" if tool == "search-flight" else "rail")]
        return {"data": {"itemList": items}, "status": 0}

    return call


async def test_fliggy_windows_and_minute_filter(snapshot, monkeypatch):
    snapshot.query.out_window = "18:45-19:55"
    snapshot.query.back_window = "20:00-22:15"
    calls = []

    async def search(tool, args):
        calls.append((tool, args))
        items = [
            fly_item(args["dep-date"], "flight" if tool == "search-flight" else "rail")
            for _ in range(10)
        ]
        for item in items:
            if args["origin"] == "上海":
                item["journeys"][0]["segments"][0]["depDateTime"] = args["dep-date"] + " 18:44"
        return {"data": {"itemList": items}}

    monkeypatch.setattr(fliggy, "installed", lambda **_: search)
    result = await run(snapshot, {"fliggy.flight", "fliggy.rail"})
    assert len(calls) == 4
    for _, args in calls:
        hours = ("18", "19") if args["origin"] == "上海" else ("20", "22")
        assert (args["dep-hour-start"], args["dep-hour-end"]) == hours
    assert {t.direction for t in result.transports} == {"back"}
    for key, status in result.provider_status.items():
        assert status.upstream_window == ("18-19" if key.endswith("out") else "20-22")
        assert status.upstream_count == 10 and status.possibly_truncated
        assert status.status == ("empty" if key.endswith("out") else "ok")


def test_fliggy_fares_quantity_and_arrival_identity(snapshot):
    q = snapshot.query
    data = []
    for station, minute in [("双流", "10"), ("天府", "10"), ("天府", "15")]:
        row = fly_item(str(q.depart), "flight")
        segment = row["journeys"][0]["segments"][0]
        segment.update(arrStationName=station, arrDateTime=f"{q.depart} 23:{minute}")
        row.update(adultPrice="", ticketPrice="750.00", price="7xx", quantity="3")
        data.append(row)
    p = page()
    fliggy.parse_travel(p, {"data": {"itemList": data}}, q, "flight", "out")
    assert len({t.quote.id for t in p.offers}) == 3
    for t in p.offers:
        assert t.quote.amount_fen == 75000 and t.quote.basis == "lead"
        assert t.quote.reference_quantity == 3 and t.quote.available is None
    train = fly_item(str(q.depart), "rail")
    train.update(ticketPrice="300", price="7xx")
    fliggy.parse_travel(p, {"data": {"itemList": [train]}}, q, "rail", "out")
    assert p.offers[-1].quote.amount_fen == 40000
    train.update(ticketPrice=None, adultPrice=None)
    fliggy.parse_travel(p, {"data": {"itemList": [train]}}, q, "rail", "out")
    assert p.offers[-1].quote.raw_price == "7xx" and p.offers[-1].quote.amount_fen is None
    hotel = {"name": "旅店", "price": "¥1xx", "quantity": 2}
    fliggy.parse_hotels(p, {"data": {"itemList": [hotel]}}, q)
    assert p.offers[-1].quote.reference_quantity == 2 and p.offers[-1].quote.available is None


def test_fliggy_seat_quantity_is_only_a_hint(snapshot):
    q = snapshot.query
    items = []
    for seat, quantity in (("一等座", "0"), ("二等座", 7), ("商务座", "有")):
        item = fly_item(str(q.depart), "rail")
        item.update(adultPrice=None, ticketPrice="¥7xx", quantity=88)
        item["journeys"][0]["segments"][0].update(seatClassName=seat, quantity=quantity)
        items.append(item)
    p = page()
    fliggy.parse_travel(p, {"data": {"itemList": items, "hasMore": True}}, q, "rail", "out")
    assert p.upstream_count == 3 and p.possibly_truncated
    assert [o.quote.reference_quantity for o in p.offers] == [0, 7, None]
    assert [o.seat for o in p.offers] == ["一等座", "二等座", "商务座"]
    for offer in p.offers:
        assert offer.quote.raw_price == "¥7xx" and offer.quote.amount_fen is None
        assert offer.quote.available is None and offer.quote.basis == "lead"


def tn_flight(day):
    return {
        "flightNumber": "TC1234",
        "departureAirport": "出发站",
        "arrivalAirport": "到达站",
        "departureTime": day + " 20:00",
        "arrivalTime": day + " 23:10",
        "basePrice": "600",
        "remainingSeats": "9",
        "type": "直飞",
        "cabinClass": "经济舱",
    }


def tn_cabin():
    return {
        "basePrice": "680",
        "totalTax": "50",
        "remainingSeats": "2",
        "cabinPriceId": "private-id",
        "refundChangeRule": "起飞前收费",
        "baggageInfo": "免费托运行李额 20 公斤",
        "cabinClass": "经济舱",
    }


def tn_train(day):
    return {
        "trainNum": "G1234",
        "currency": "CNY",
        "departStationName": "出发站",
        "destStationName": "到达站",
        "trainType": "direct",
        "departureTime": day + " 20:00",
        "arrivalTime": day + " 23:10",
        "price": {"edzPrice": "523.5", "ydzPrice": "", "swzPrice": "1000"},
        "seatAvailable": {"edzNum": 1, "ydzNum": 50, "swzNum": "有"},
    }


def tn_response(tool, args):
    day = args.get("departureDate")
    if tool == "searchLowestPriceFlight":
        return {"successCode": True, "data": [tn_flight(day)]}
    if tool == "multiCabinDetails":
        assert args["flightNo"] == "TC1234"
        return {"successCode": True, "flightInfo": [tn_flight(day)], "cabinInfo": [tn_cabin()]}
    if tool == "searchLowestPriceTrain":
        return {"successCode": True, "data": [tn_train(day)]}
    if tool == "tuniuHotelSearch":
        return {
            "success": True,
            "hotels": [{"hotelId": 42, "hotelName": "样例酒店", "lowestPrice": 200}],
        }
    assert tool == "tuniuHotelDetail" and args["hotelId"] == 42 and args["roomNum"] == 1
    return {
        "hotelId": 42,
        "hotelName": "样例酒店",
        "policies": {"checkInTime": "14:00"},
        "roomTypes": [
            {
                "roomTypeId": "A",
                "roomTypeName": "大床房",
                "maxOccupancy": 2,
                "ratePlans": [
                    {
                        "vendorRatePlanId": "B",
                        "ratePlanName": "不可取消",
                        "cancelDesc": "不可取消",
                        "rmbPrices": "662",
                        "count": 3,
                        "preBookParam": "private-booking-param",
                    }
                ],
            }
        ],
    }


def rolling_response(tool, args):
    if tool == "searchHotels":
        return {
            "success": True,
            "hotelInformationList": [
                {
                    "hotelId": 43,
                    "name": "样例酒店",
                    "price": {"currency": "CNY", "hasPrice": True, "lowestPrice": 400},
                    "bookingUrl": "https://rollinggo.cn/pages/hotel/detail/index?hotelId=43&token=private",
                }
            ],
        }
    assert tool == "getHotelDetail"
    return {
        "success": True,
        "hotelId": 43,
        "name": "样例酒店",
        "checkIn": "2027-01-08",
        "checkOut": "2027-01-10",
        "bookingUrl": "https://rollinggo.cn/pages/hotel/detail/index?hotelId=43",
        "roomRatePlans": [
            {
                "roomNameCn": "景观房",
                "ratePlanId": "private-id",
                "ratePlanName": "双早",
                "averagePrice": 400,
                "currency": "CNY",
                "mealAmount": 2,
                "isOnRequest": True,
                "cancelPolicy": "不可取消",
                "roomInfo": {"hasWindow": False, "maxOccupancy": 2},
            }
        ],
    }


def install_replays(monkeypatch):
    calls = []

    async def call(self, tool, args):
        calls.append((tool, args))
        return (tn_response if self.provider == "tuniu" else rolling_response)(tool, args)

    monkeypatch.setattr(Client, "call", call)
    monkeypatch.setenv("ROLLINGGO_API_KEY", "sample-only")
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "sample-only")
    monkeypatch.setattr(fliggy, "installed", lambda **_: fake_flyai(calls))
    return calls


async def run(snapshot, enabled=ALL, offline=False, root=Path("cache")):
    return await collect(snapshot, enabled=enabled, cache_dir=root, offline=offline)


async def test_flyai_cache_tracks_credentials_and_redacts_echo(snapshot, monkeypatch):
    from trip_copilot import config
    from trip_copilot.pipeline import generate
    from trip_copilot.report import render

    calls = []
    monkeypatch.setattr("trip_copilot.providers.secret", config.secret)

    def installed(*, access):
        async def fetch(tool, args):
            calls.append(access.scope)
            await asyncio.sleep(0)
            return {"data": {"itemList": [{"name": "测试旅店", "price": prices[access.key]}]}}

        return fetch

    monkeypatch.setattr(fliggy, "installed", installed)
    prices = {None: "¥2xx", "fake-A+": "¥297", "fake-B+": "¥310"}
    enabled = {"fliggy.hotel"}
    for key, price in prices.items():
        monkeypatch.setenv("FLYAI_API_KEY", key or "")
        assert not (await run(snapshot, enabled, offline=True)).stays
        first = await run(snapshot, enabled)
        assert first.stays[0].quote.raw_price == price
        assert not price_product(snapshot.query, first.stays[0]).charges
        for offline in (True, False):
            replay = await run(snapshot, enabled, offline=offline)
            assert replay.stays == first.stays and replay.provider_status["fliggy.hotel"].calls == 0
    assert len(set(calls)) == len(calls) == 3 and calls[0] == "trial"
    assert all(v.startswith("personal_key:") for v in calls[1:])
    monkeypatch.setenv("FLYAI_API_KEY", "fake-A+")
    assert (await run(snapshot, enabled)).stays[0].quote.raw_price == "¥297"
    assert len(calls) == 3
    monkeypatch.setenv("FLYAI_API_KEY", " fake-A+")
    denied = await run(snapshot, enabled)
    assert denied.provider_status["fliggy"].status == "unauthorized" and len(calls) == 3
    assert not denied.stays

    monkeypatch.setenv("FLYAI_API_KEY", "fake-C+")
    encoded = "%66ake-C%252B"

    async def echo(*args):
        return {"data": {"itemList": [{"name": encoded, "price": "¥300"}]}}

    monkeypatch.setattr(fliggy, "installed", lambda **_: echo)
    report = await generate(snapshot, enabled=enabled, offline=False, cache_dir=Path("cache"))
    assert not report.stays and report.provider_status["fliggy.hotel"].status == "error"
    payload = render(report) + report.model_dump_json()
    cache = Path("cache/providers.sqlite3").read_bytes()
    for v in ("fake-A+", "fake-B+", "fake-C+", encoded):
        assert v not in payload and v.encode() not in cache


async def test_flyai_concurrent_runs_keep_their_own_scope(snapshot, monkeypatch):
    from contextvars import ContextVar

    identity = ContextVar("identity")
    monkeypatch.setattr("trip_copilot.providers.secret", lambda _: identity.get())
    barrier = asyncio.Barrier(2)

    def installed(*, access):
        async def call(*args):
            await asyncio.wait_for(barrier.wait(), timeout=3)
            price = "¥297" if access.key == "example-A" else "¥301"
            return {"data": {"itemList": [{"name": "酒店", "price": price}]}}

        return call

    monkeypatch.setattr(fliggy, "installed", installed)

    async def task(key, offline):
        identity.set(key)
        report = await run(snapshot, {"fliggy.hotel"}, offline)
        return report.stays[0].quote.raw_price

    for offline in (False, True):
        assert await asyncio.gather(task("example-A", offline), task("example-B", offline)) == [
            "¥297",
            "¥301",
        ]


async def test_flyai_unscoped_cache_not_reused(snapshot, monkeypatch):
    # A low-level v2 reader can still replay the old namespace, but a new plan cannot guess its owner.
    with Cache(Path("cache")).batch(offline=False) as cache:
        old = base.Runner("fliggy", snapshot.query, cache, False, fake_flyai([]), base.monotonic())
        old.allowed = {"hotel"}
        await fliggy.collect(old)
        assert old.offers
    for key in ("", "personal-example"):
        monkeypatch.setenv("FLYAI_API_KEY", key)
        report = await run(snapshot, {"fliggy.hotel"}, offline=True)
        assert report.provider_status["fliggy.hotel"].status == "cache_miss"


@pytest.mark.parametrize("price", [0, "0.00", "¥0", None, "¥2xx", "9xx"])
def test_flyai_no_false_zero_or_hotel_inventory(snapshot, price):
    p = page()
    fliggy.parse_hotels(
        p, {"data": {"itemList": [{"name": "门店", "price": price}]}}, snapshot.query
    )
    offer = p.offers[0]
    assert offer.room is offer.plan is offer.quote.available is offer.quote.tax_included is None
    assert offer.quote.amount_fen is None and offer.quote.basis == "lead"
    assert offer.quote.raw_price == (price if "x" in str(price) else None)
    assert not price_product(snapshot.query, offer).charges


async def test_selected_capability_only(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    result = await run(snapshot, {"tuniu.flight"})
    assert result.transports and not result.stays
    assert len(calls) == 4
    assert {name for name, _ in calls} == {"searchLowestPriceFlight", "multiCabinDetails"}
    assert all(name.startswith("tuniu.flight.") for name in result.provider_status)
    calls.clear()
    result = await run(snapshot, {"tuniu.hotel"})
    assert result.stays and not result.transports
    # The four prior flight calls leave one shared slot, even after switching channels.
    assert [name for name, _ in calls] == ["tuniuHotelSearch"]
    assert result.provider_status["tuniu.hotel.detail"].status == "limited"
    with pytest.raises(ValueError):
        await run(snapshot, {"tuniu.order"})
    assert len(calls) == 1


async def test_unconfigured(snapshot):
    result = await run(snapshot)
    assert not result.stays and not result.transports
    assert all(x.status == "disabled" and x.calls == 0 for x in result.provider_status.values())
    assert not Path("cache").exists() and not Path(".trip-copilot").exists()
    assert await run(snapshot, set()) == snapshot
    with pytest.raises(ValueError):
        await run(snapshot, {"unknown"})


@pytest.mark.parametrize(
    "code,expected",
    [(401, "unauthorized"), ("403", "unauthorized"), (429, "limited"), ("429", "limited")],
)
async def test_business_errors_block_followups(snapshot, monkeypatch, code, expected):
    calls = []

    async def reply(self, url, headers, method, params):
        calls.append(method)
        if method == "initialize":
            return {"protocolVersion": "2025-06-18"}
        if method == "tools/call":
            return {"structuredContent": {"code": code}}

    monkeypatch.setattr(Client, "_post", reply)
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "sample")
    result = await run(snapshot, {"tuniu"})
    assert all(s.status == expected for s in result.provider_status.values())
    assert calls == ["initialize", "notifications/initialized", "tools/call"]


@pytest.mark.parametrize("level", ["response", "plan"])
@pytest.mark.parametrize("value", [None, False, "unknown"])
def test_tax_override_blocks_estimate(snapshot, level, value):
    q = snapshot.query
    data = rolling_response("getHotelDetail", {})
    target = data if level == "response" else data["roomRatePlans"][0]
    target["taxIncluded"] = value
    p = page()
    rollinggo_mcp.detail(p, data, q, 43)
    stay = p.offers[0]
    assert stay.quote.tax_included is not True and stay.quote.basis == "lead"
    assert not price_product(q, stay).charges


@pytest.mark.parametrize("part", ["response", "flight", "cabin"])
def test_currency_conflicts(snapshot, part):
    q = snapshot.query
    day = str(q.depart)
    result = tn_response("multiCabinDetails", {"departureDate": day, "flightNo": "TC1234"})
    result["currency"] = "CNY"
    target = {
        "response": result,
        "flight": result["flightInfo"][0],
        "cabin": result["cabinInfo"][0],
    }[part]
    target["currency"] = "USD"
    found = page()
    tuniu.flights(found, tn_response("searchLowestPriceFlight", {"departureDate": day}), q, "out")
    p = page()
    tuniu.flights(p, result, q, "out", found.offers[0])
    quote = p.offers[0].quote
    assert quote.basis == "lead" and quote.currency != "CNY"
    assert quote.tax_fen is None and quote.amount_fen is None


def test_rail_undocumented_currency(snapshot):
    q = snapshot.query
    result = tn_response("searchLowestPriceTrain", {"departureDate": str(q.depart)})
    result["data"][0].pop("currency")
    p = page()
    tuniu.trains(p, result, q, "out")
    assert p.offers[0].quote.basis == "lead" and p.offers[0].quote.amount_fen is None


async def test_rescheduled_flight_never_reuses_old_details(snapshot, monkeypatch):
    snapshot.query.modes = ["flight"]
    now = datetime.now(CN)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(base, "datetime", Clock)
    monkeypatch.setattr("trip_copilot.cache.time", lambda: now.timestamp())
    calls = []

    async def changed(self, tool, args):
        calls.append(tool)
        data = tn_response(tool, args)
        if tool == "searchLowestPriceFlight" and args["departureCityName"] == "上海":
            if len(calls) == 1:
                data["expiresAt"] = (now + timedelta(seconds=30)).isoformat()
            else:
                data["data"][0]["arrivalAirport"] = "改降"
        return data

    monkeypatch.setattr(Client, "call", changed)
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "sample")
    first = await run(snapshot, {"tuniu"})
    assert first.provider_status["tuniu.flight.out.detail"].status == "ok"
    now += timedelta(seconds=61)
    result = await run(snapshot, {"tuniu"})
    assert calls.count("multiCabinDetails") == 3
    assert result.provider_status["tuniu.flight.out.detail"].status == "invalid"
    assert result.provider_status["tuniu.flight.back.detail"].status == "cached"
    assert all(o.destination == "改降" for o in result.transports if o.direction == "out")


async def test_three_sources_and_source_locality(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    result = await run(snapshot)
    assert len(calls) == 12
    assert [name for name, _ in calls if name.startswith(("searchLowest", "multiCabin"))] == [
        "searchLowestPriceFlight",
        "searchLowestPriceFlight",
        "searchLowestPriceTrain",
        "searchLowestPriceTrain",
        "multiCabinDetails",
    ]
    assert result.provider_status["tuniu.flight.back.detail"].status == "limited"
    assert result.provider_status["tuniu.flight.back.detail"].retry_at
    assert sum(s.calls for s in result.provider_status.values()) == 12
    same = [o for o in result.transports if o.code == "TC1234" and o.direction == "out"]
    assert len(same) == 3
    lead = next(o for o in same if o.quote.source == "fliggy")
    assert (
        lead.quote.amount_fen == 40000
        and lead.quote.basis == "lead"
        and lead.quote.available is None
    )
    assert not price_product(snapshot.query, lead).charges and not lead.quote.link
    detail = next(o for o in same if o.quote.basis == "known")
    assert detail.quote.available == 2 and detail.included_kg == 20
    assert sum(c.amount_fen for c in price_product(snapshot.query, detail).charges) == 146000
    assert not any(o.quote.link for o in result.stays if o.quote.basis == "lead")
    assert "private" not in result.model_dump_json()
    assert b"private" not in Path("cache/providers.sqlite3").read_bytes()
    assert b"sample-only" not in Path(".trip-copilot/providers.sqlite3").read_bytes()
    assert not snapshot.transports
    print("tools/call or CLI", [s for s, _ in calls])


async def test_tuniu_rail_and_backup_hotel(snapshot, monkeypatch):
    install_replays(monkeypatch)
    snapshot.query.modes = ["rail"]
    result = await run(snapshot, {"tuniu"})
    out = [o for o in result.transports if o.direction == "out"]
    assert [(o.seat, o.quote.amount_fen, o.quote.available) for o in out] == [
        ("二等座", 52350, 1),
        ("商务座", 100000, None),
    ]
    assert all(o.quote.basis == "lead" for o in result.stays)
    stay = result.stays[-1]
    assert stay.room == "大床房" and stay.quote.available == 3
    assert stay.earliest.hour == 14 and stay.hold_until is None
    assert not price_product(snapshot.query, stay).charges
    assert "private" not in result.model_dump_json()


async def test_rollinggo(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    snapshot.query.adults = 4
    snapshot.query.rooms = 2
    snapshot.query.occupancy = [2, 2]
    snapshot.query.bags_kg = [0] * 4
    result = await run(snapshot, {"rollinggo"})
    assert calls[0][1]["checkInParam"]["adultCount"] == 2
    assert calls[1][1]["occupancyParam"] == {"adultCount": 2, "roomCount": 2, "childCount": 0}
    first, detail = result.stays
    assert first.quote.unit == "first_night" and not price_product(snapshot.query, first).charges
    assert detail.quote.unit == "nightly_average" and detail.quote.basis == "estimate"
    assert not detail.confirmed and detail.window == "无窗" and detail.breakfasts == 2
    assert detail.quote.link == "https://rollinggo.cn/pages/hotel/detail/index?hotelId=43"
    assert price_product(snapshot.query, detail).charges[0].amount_fen == 160000
    assert detail.quote.available is None
    snapshot.query.occupancy = [1, 3]
    assert not (await run(snapshot, {"rollinggo"})).stays
    assert len(calls) == 2


def test_wrong_detail_and_currency(snapshot):
    q = snapshot.query
    detail = rolling_response("getHotelDetail", {})
    detail["roomRatePlans"][0].pop("currency")
    p = page()
    rollinggo_mcp.detail(p, detail, q, 43)
    assert p.offers[0].quote.amount_fen is None
    assert not price_product(q, p.offers[0]).charges
    with pytest.raises(ValueError):
        rollinggo_mcp.detail(page(), detail, q, 42)
    flight = tn_flight(str(q.depart))
    p = page()
    tuniu.flights(p, {"successCode": True, "data": [flight]}, q, "out")
    flight["flightNumber"] = "XX999"
    with pytest.raises(ValueError):
        tuniu.flights(
            page(),
            {"successCode": True, "flightInfo": [flight], "cabinInfo": [tn_cabin()]},
            q,
            "out",
            p.offers[0],
        )


def test_times_and_seats(snapshot):
    q = snapshot.query
    p = page()
    original = fly_item(str(q.depart), "flight")
    original["journeys"][0]["segments"][0]["arrDateTime"] = "2027-01-09 01:00"
    early = fly_item(str(q.depart), "flight")
    early["journeys"][0]["segments"][0]["depDateTime"] = "2027-01-08 17:59"
    fliggy.parse_travel(p, {"data": {"itemList": [original, early, {}]}}, q, "flight", "out")
    assert len(p.offers) == 1 and p.offers[0].arrive_at.day == 9
    assert p.skipped == 1
    for count, expected in [
        (0, 0),
        ("1", 1),
        ("有", None),
        ("2+", None),
        ("", None),
        (None, None),
        (True, None),
    ]:
        assert base.count(count) == expected


async def test_cache_scope_and_replay(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    original = await run(snapshot, {"rollinggo"})
    original_time = original.stays[-1].quote.observed_at
    assert (await run(snapshot, {"rollinggo"})).provider_status[
        "rollinggo.hotel"
    ].status == "cached"
    monkeypatch.delenv("ROLLINGGO_API_KEY")
    assert (await run(snapshot, {"rollinggo"}, True)).stays[-1].quote.observed_at == original_time
    snapshot.query.hotel_area = "新区域"
    assert not (await run(snapshot, {"rollinggo"}, True)).stays
    snapshot.query.hotel_area = "春熙路"
    snapshot.query.room_type = "双床房"
    assert not (await run(snapshot, {"rollinggo"}, True)).stays
    snapshot.query.room_type = ""
    monkeypatch.setenv("ROLLINGGO_ACCOUNT_ALIAS", "other")
    assert not (await run(snapshot, {"rollinggo"}, True)).stays
    monkeypatch.delenv("ROLLINGGO_ACCOUNT_ALIAS")
    snapshot.query.adults = 1
    snapshot.query.occupancy = [1]
    snapshot.query.bags_kg = [0]
    assert not (await run(snapshot, {"rollinggo"}, True)).stays
    monkeypatch.setenv("ROLLINGGO_API_KEY", "replay-only")
    await run(snapshot, {"rollinggo"})
    snapshot.query.adults, snapshot.query.occupancy, snapshot.query.bags_kg = 2, [2], [0, 0]
    snapshot.query.room_type = "双床房"
    assert not (await run(snapshot, {"rollinggo"}, True)).stays
    assert len(calls) == 4


async def test_hot_cache(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    cold = await run(snapshot)
    num = len(calls)
    samples = []
    for _ in range(20):
        start = perf_counter()
        replay = await run(snapshot, offline=True)
        samples.append(round((perf_counter() - start) * 1000, 3))
        assert len(replay.transports) == len(cold.transports) and len(replay.stays) == len(
            cold.stays
        )
        assert all(x.calls == 0 for x in replay.provider_status.values())
    p95 = quantiles(samples, n=100, method="inclusive")[94]
    print("offline cached collect ms", samples, "p95", round(p95, 3), "calls", len(calls) - num)
    assert len(calls) == num and p95 < 500


def test_quota_concurrency(tmp_path):
    cache = Cache(tmp_path)
    for i in range(4):
        assert cache.reserve("user", now=0) is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(lambda _: Cache(tmp_path).reserve("user", now=1), range(2)))
    assert decisions.count(None) == 1 and decisions.count(60) == 1
    for i in range(45):
        assert cache.reserve("user", now=(i // 5 + 1) * 61) is None
    assert cache.reserve("user", now=700) == 86400
    assert cache.reserve("other", now=700) is None
    assert cache.reserve("user", now=86400) is None


async def test_quota_independent_of_cache_and_key(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    await run(snapshot, {"tuniu"})
    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "other-sample")
    result = await run(snapshot, {"tuniu"}, root=Path("other"))
    assert len(calls) == 5
    assert all(s.status == "limited" and s.calls == 0 for s in result.provider_status.values())


async def test_retry_charged_and_bounded(snapshot, monkeypatch):
    calls = []

    async def fail(self, tool, args):
        calls.append(tool)
        raise httpx.ConnectError("simulated")

    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "sample")
    monkeypatch.setattr(Client, "call", fail)
    result = await run(snapshot, {"tuniu"})
    assert calls == ["searchLowestPriceFlight"] * 4 + ["searchLowestPriceTrain"]
    assert result.provider_status["tuniu.flight.out"].calls == 2
    assert result.provider_status["tuniu.rail.out"].calls == 1
    assert result.provider_status["tuniu.rail.back"].status == "limited"


async def test_expiry_preserves_original_observation(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    now = datetime.now(CN)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(base, "datetime", Clock)
    first = await run(snapshot, {"fliggy"})
    now += timedelta(minutes=6)
    replay = await run(snapshot, {"fliggy"}, offline=True)
    assert replay.provider_status["fliggy.flight.out"].status == "expired"
    assert replay.provider_status["fliggy.hotel"].status == "cached"
    assert replay.transports == first.transports
    refreshed = await run(snapshot, {"fliggy"})
    assert refreshed.provider_status["fliggy.flight.out"].status == "ok"
    assert refreshed.provider_status["fliggy.hotel"].status == "cached"
    assert len(calls) == 9


async def test_rate_limit_across_instances(snapshot, monkeypatch):
    calls = []

    async def limited(self, *args):
        calls.append(args)
        raise Limited("120")

    monkeypatch.setenv("TUNIU_ACCESS_TOKEN", "sample")
    monkeypatch.setattr(Client, "call", limited)
    for _ in range(2):
        result = await run(snapshot, {"tuniu"})
        assert all(s.status == "limited" and s.retry_at for s in result.provider_status.values())
    assert len(calls) == 1


async def test_quota_failure_stops_tuniu(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)
    Path(".trip-copilot").touch()
    result = await run(snapshot, {"tuniu", "rollinggo"})
    assert all(name in ("searchHotels", "getHotelDetail") for name, _ in calls)
    assert result.stays and not result.transports


async def test_timeout_isolated(snapshot, monkeypatch):
    calls = install_replays(monkeypatch)

    async def hangs(*args):
        await asyncio.sleep(30)

    monkeypatch.setattr(fliggy, "installed", lambda **_: hangs)
    monkeypatch.setattr(base, "SEARCH_SECONDS", 0.3)
    start = perf_counter()
    result = await run(snapshot, {"fliggy", "rollinggo"})
    spent = perf_counter() - start
    print(
        "simulated cold deadline 300ms",
        round(spent * 1000, 3),
        "ms",
        len(calls),
        "other source calls",
    )
    assert spent < 2 and result.stays
    assert result.provider_status["fliggy.flight.out"].status == "timeout"


@pytest.mark.parametrize("response,status", [(None, "invalid"), ([], "empty"), ({}, "invalid")])
async def test_unexpected(snapshot, monkeypatch, response, status):
    async def reply(*args):
        return {"data": {"itemList": response}}

    monkeypatch.setattr(fliggy, "installed", lambda **_: reply)
    result = await run(snapshot, {"fliggy"})
    assert all(s.status == status and s.calls == 1 for s in result.provider_status.values())


@pytest.mark.parametrize(
    "failure,expected",
    [
        (httpx.ReadTimeout("slow"), "timeout"),
        (TimeoutError(), "timeout"),
        (RuntimeError(), "error"),
        (None, "empty"),
        (PermissionError(), "unauthorized"),
        (Limited("60"), "limited"),
    ],
)
async def test_five_route_stop_or_preserve_alternative(snapshot, monkeypatch, failure, expected):
    from trip_copilot.engine.combine import build_report

    calls = []

    async def request(tool, args):
        if not calls:
            calls.append((tool, args))
            if failure:
                raise failure
            return {"data": {"itemList": []}}
        return await fake_flyai(calls)(tool, args)

    monkeypatch.setattr(fliggy, "installed", lambda **_: request)
    result = await run(snapshot, {"fliggy"})
    assert result.provider_status["fliggy.flight.out"].status == expected
    if expected in ("unauthorized", "limited"):
        assert len(calls) == 1
        assert sum(x.calls for x in result.provider_status.values()) == 1
    else:
        assert len(calls) == 5
        report = build_report(result, datetime.now(CN))
        assert report.budget_recommended_ids
        rails = {t.quote.id for t in report.transports if t.mode == "rail"}
        assert any(
            c.budget.main_fen and {c.out_id, c.back_id} == rails for c in report.combinations
        )


@pytest.mark.parametrize("codes", [("K1", "G706", "G1446", "T2"), ("G706", "D8"), ("K1", "T2"), ()])
def test_phase_a_review_rail_page(snapshot, codes):
    q = snapshot.query
    items = []
    for code in codes:
        item = fly_item(str(q.depart), "rail")
        item["journeys"][0]["segments"][0]["marketingTransportNo"] = code
        items.append(item)
    p = page()
    fliggy.parse_travel(p, {"data": {"itemList": items}}, q, "rail", "out")
    kept = [offer.code for offer in p.offers]
    print("rail", codes, kept, p.reason)
    assert kept == [code for code in codes if code.startswith(("G", "D", "C"))]
    assert ("无匹配高铁或动车" in (p.reason or "")) == (not kept)
