"""Synthetic hotel, flight, quota and transfer contracts. No vendor environment needed."""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

import httpx
import pytest

from trip_copilot.cache import Cache, digest
from trip_copilot.engine.combine import build_report
from trip_copilot.engine.comparison import compare_cross_platform
from trip_copilot.engine.pricing import price_product
from trip_copilot.models import CN, Snapshot
from trip_copilot.providers import amap, base, fliggy, rollinggo_mcp, tuniu
from trip_copilot.resolver import merge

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


PROVIDERS = ["rollinggo", "tuniu"]
NOW = datetime(2026, 12, 23, 10, tzinfo=CN)


def first_rate(provider):
    data = hotel_data(provider, 1)
    if provider == "rollinggo":
        plans = data["roomRatePlans"]
        plans[0].update(totalPrice="685.20", taxIncluded=True)
        room = plans[0]["roomInfo"]
    else:
        room = data["roomTypes"][0]
        plans = room["ratePlans"]
    del plans[1:]
    return data, room, plans


def parse_rates(provider, data, q=None):
    page = base.Page(observed_at=NOW, expires_at=NOW + timedelta(minutes=10))
    parse = rollinggo_mcp.detail if provider == "rollinggo" else tuniu.hotel_detail
    parse(page, data, q or trip().query, 1)
    return page


def late_arrival(provider, data):
    s = trip()
    s.stays = parse_rates(provider, data).offers
    s.transports[0].arrive_at = datetime(2027, 1, 8, 23, 40, tzinfo=CN)
    c = build_report(s, NOW).combinations[0]
    assert c.hotel_at == datetime(2027, 1, 9, 0, 50, tzinfo=CN)
    assert c.total_fen == (340520 if provider == "rollinggo" else 338210)
    return s.stays[0], c


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("level", ["hotel", "room", "plan"])
@pytest.mark.parametrize(
    "override", [{}, {"holdUntil": None}, {"hold_until": " "}, {"holdUntil": "04:00"}]
)
def test_hold_deadline_survives_empty_fields_and_conflicts(provider, level, override):
    data, room, plans = first_rate(provider)
    data["policies"].pop("holdUntil")
    plans[0].update(override)
    target = {"hotel": data["policies"], "room": room, "plan": plans[0]}[level]
    target["hold_until" if level != "hotel" else "holdUntil"] = "22:30"
    stay, c = late_arrival(provider, data)
    assert stay.desk_24h and stay.hold_until == datetime(2027, 1, 8, 22, 30, tzinfo=CN)
    assert c.group == "excluded" and "22:30" in " ".join(c.excluded)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "value,day,hour,group",
    [
        ("18:00Z", 9, 2, "estimated"),
        ("18:00+00:00", 9, 2, "estimated"),
        ("2027-01-08T18:00Z", 9, 2, "estimated"),
        ("04:00", 9, 4, "estimated"),
        ("2027-01-08T04:00+08:00", 8, 4, "excluded"),
        ("22:30+08:00", 8, 22, "excluded"),
        ("12:00", None, None, "pending"),
        ("离店当日", None, None, "pending"),
    ],
)
def test_hold_timezone_and_room_night(provider, value, day, hour, group):
    data, _, _ = first_rate(provider)
    data["policies"]["holdUntil"] = value
    stay, c = late_arrival(provider, data)
    assert c.group == group
    if day is None:
        assert stay.hold_until is None and "留房" in " ".join(c.warnings)
    else:
        assert (stay.hold_until.day, stay.hold_until.hour) == (day, hour)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "desc,policy,allowed",
    [
        ("免费取消", "不可取消", False),
        ("不可取消", "免费取消", False),
        (None, "免费取消", True),
        ("免费取消", None, True),
        (None, "不可取消", False),
        ("不可取消", None, False),
    ],
)
def test_refund_filter_and_terms_agree(provider, desc, policy, allowed):
    data, _, plans = first_rate(provider)
    plan = plans[0]
    for k, v in [("cancelDesc", desc), ("cancelPolicy", policy)]:
        plan.pop(k, None)
        if v:
            plan[k] = v
    s = trip()
    s.query.refundable_only = True
    s.stays = parse_rates(provider, data).offers
    stay = s.stays[0]
    assert stay.refundable is allowed
    assert ("免费取消" if allowed else "不可取消") in stay.quote.terms
    assert (build_report(s, NOW).combinations[0].group == "estimated") is allowed


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "change", ["identical", "available", "price", "count", "other_plan", "other_seller"]
)
def test_duplicate_rate_order_independent(provider, change):
    data, _, plans = first_rate(provider)
    second = deepcopy(plans[0])
    if change == "price":
        second["totalPrice" if provider == "rollinggo" else "rmbPrices"] = "590"
    elif change in ("available", "count"):
        second[change] = 0
    elif change == "other_plan":
        second["ratePlanId" if provider == "rollinggo" else "vendorRatePlanId"] = 9
    elif change == "other_seller":
        second["vendorId"] = 9
    plans.append(second)
    outcomes = []
    for _ in range(2):
        page = parse_rates(provider, data)
        s = trip()
        s.stays = []
        merge(s, page.offers)
        r = build_report(s, NOW)
        conflicted = change in {"price", "available", "count"}
        assert len(s.stays) == (0 if conflicted else 1 if change == "identical" else 2)
        if conflicted:
            assert not r.recommended_ids and not any(
                c.total_fen is not None for c in r.combinations
            )
            assert page.skipped and "冲突" in page.reason
        else:
            assert r.recommended_ids
        outcomes.append(
            (sorted(r.recommended_ids), sorted((c.id, c.group) for c in r.combinations))
        )
        plans.reverse()
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize("key", ["adultCount", "adultNum", "adults"])
@pytest.mark.parametrize("rooms,per_room", [(1, 1), (1, 2), (2, 1), (2, 2)])
def test_rollinggo_per_room_coverage(key, rooms, per_room):
    s = trip()
    q = s.query
    q.rooms = rooms
    q.adults = rooms * 2
    q.occupancy = [2] * rooms
    q.bags_kg = [0] * q.adults
    data, _, plans = first_rate("rollinggo")
    plans[0].update({key: per_room, "roomCount": rooms})
    stay = parse_rates("rollinggo", data, q).offers[0]
    if per_room == 2:
        assert stay.quote.adults == q.adults and price_product(q, stay).known == 68520
    else:
        assert stay.quote.basis == "lead" and not price_product(q, stay).charges
        assert stay.quote.adults == rooms * per_room
        if rooms == 1:
            s.stays = [stay, parse_rates("tuniu", first_rate("tuniu")[0]).offers[0]]
            (pair,) = compare_cross_platform(s, NOW)
            assert pair["delta_fen"] is None


@pytest.mark.parametrize("value", [None, "", 1, "unknown"])
def test_rollinggo_inconsistent_occupancy(value):
    d, room, plans = first_rate("rollinggo")
    room["adultCount"] = value
    plans[0]["adultNum"] = 2
    assert parse_rates("rollinggo", d).offers[0].quote.basis == "lead"


def scheduled_flights(calls, *, fail_out=False, fail_back=False, tax=True, amount=None):
    def flight(code, back):
        day = "2027-01-10" if back else "2027-01-08"
        return dict(
            flightNumber=code,
            basePrice=450 + int(code[-1]),
            remainingSeats=4,
            cabinClass="经济舱",
            departureTime=day + " 19:00",
            arrivalTime=day + " 22:00",
            departureAirport="成都双流" if back else "上海虹桥",
            arrivalAirport="上海虹桥" if back else "成都双流",
        )

    async def call(tool, args):
        back = args["departureCityName"] != "上海"
        if tool == "searchLowestPriceFlight":
            calls.append(args["departureDate"])
            codes = ["TC200", "TC201"] if back else ["TC101", "TC102", "TC103"]
            return dict(successCode=True, data=[flight(code, back) for code in codes])
        code = args["flightNo"]
        calls.append(code)
        if (back and fail_back) or (not back and fail_out):
            raise RuntimeError
        cabin = dict(
            cabinPriceId="fixture",
            basePrice=450,
            totalTax=50,
            taxIncluded=False,
            remainingSeats=4,
            cabinClass="经济舱",
            baggageInfo="免费托运行李额 20 公斤",
            refundChangeRule="不可退",
        )
        if code == "TC101":
            cabin.update(taxIncluded=tax, totalTax=amount)
        return dict(successCode=True, flightInfo=[flight(code, back)], cabinInfo=[cabin])

    return call


@pytest.mark.parametrize("back_fails,prior", [(False, 0), (True, 0), (False, 1), (True, 2)])
async def test_round_robin_flight_details(tmp_path, monkeypatch, back_fails, prior):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    s = trip()
    s.query.modes = ["flight"]
    s.transports.pop()
    calls = []
    cache = Cache(tmp_path / ".trip-copilot")
    account = base.Runner("tuniu", s.query, cache, False, None, monotonic()).account
    for _ in range(prior):
        assert cache.reserve(account) is None
    run = await replay(
        "tuniu",
        s.query,
        tmp_path,
        scheduled_flights(calls, fail_out=True, fail_back=back_fails),
        "flight",
    )
    assert calls[2:] == ["TC101", "TC200", "TC102"][: 3 - prior]
    assert sum(x.calls for x in run.status.values()) == 5 - prior
    assert cache.reserve(account) is not None
    merge(s, run.offers)
    totals = {
        c.total_fen
        for c in build_report(s, datetime.now(CN)).combinations
        if c.group == "estimated"
    }
    assert totals == (set() if back_fails else {332000})


@pytest.mark.parametrize("flag", [True, False, None])
@pytest.mark.parametrize("amount", [None, 0, 50])
async def test_flight_tax_matches_pricing(flag, amount, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    q.modes = ["flight"]
    calls = []
    run = await replay(
        "tuniu", q, tmp_path, scheduled_flights(calls, tax=flag, amount=amount), "flight"
    )
    first = next(t for t in run.offers if t.code == "TC101" and t.quote.basis == "known")
    sufficient = flag is True or (flag is False and amount is not None)
    assert (not price_product(q, first).missing) is sufficient
    assert calls[2:] == ["TC101", "TC200"] + ([] if sufficient else ["TC102"])


@pytest.mark.parametrize("rule", ["未知", "", None, "不可退"])
def test_refund_evidence_independent_of_baggage(rule):
    s = trip()
    p = base.Page(observed_at=NOW, expires_at=NOW + timedelta(minutes=5))
    flight = dict(
        flightNumber="TC102",
        departureTime="2027-01-08 19:00",
        arrivalTime="2027-01-08 22:00",
        departureAirport="上海虹桥",
        arrivalAirport="成都双流",
    )
    cabin = dict(
        cabinPriceId="fixture",
        basePrice=490,
        totalTax=50,
        remainingSeats=4,
        cabinClass="经济舱",
        baggageInfo="免费托运行李额 20 公斤",
        refundChangeRule=rule,
        buyCondition="须提前一天购票",
    )
    tuniu._flight(p, {}, flight, cabin, s.query, "out", True)
    a = p.offers[0]
    b = a.model_copy(deep=True)
    b.quote.source = "卖家乙"
    b.quote.id = "other"
    b.quote.amount_fen += 1000
    s.transports = [a, s.transports[1], b]
    (pair,) = compare_cross_platform(s, NOW)
    if rule == "不可退":
        assert pair["delta_fen"] == 2000
    else:
        assert pair["delta_fen"] is None and "退改条款" in pair["differences"]
    assert a.included_kg == 20 and a.quote.baggage_included is True
    assert a.purchase_condition == "须提前一天购票"
    assert a.quote.terms == ("不可退" if rule == "不可退" else None)


async def test_flight_fallback_reads_fresh_cache_when_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    records = []
    for expected in [4, 1, 0]:
        calls = []
        s = trip()
        run = await replay("tuniu", s.query, tmp_path, flight_call(calls), "flight")
        assert len(calls) == expected == sum(v.calls for v in run.status.values())
        s.transports.pop(0)
        merge(s, run.offers)
        assert any(
            c.total_fen == 320000 and c.group == "estimated"
            for c in build_report(s, datetime.now(CN)).combinations
        )
        (sale,) = [x for x in run.offers if x.quote.basis == "known"]
        records.append((sale.quote.id, sale.quote.observed_at, sale.quote.expires_at))
    assert len(set(records)) == 1
    assert run.status["tuniu.flight.out.detail"].status == "limited"
    assert run.status["tuniu.flight.out.detail.2"].status == "cached"


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("stale", [False, True])
async def test_hotel_fallback_reads_only_fresh_cache(provider, stale, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    q.hotel_top_k = 4
    calls = []
    initial = hotel_call(provider, calls, 1)

    async def seed(tool, args):
        d = await initial(tool, args)
        if stale and "hotelId" in args:
            d["expiresAt"] = (datetime.now(CN) + timedelta(seconds=20)).isoformat()
        return d

    first = await replay(provider, q, tmp_path, seed)
    before = [o for o in first.offers if o.room]
    assert len(calls) == 5 and len(before) == 6
    if stale:
        later = datetime.now(CN) + timedelta(seconds=30)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return later

        monkeypatch.setattr(base, "datetime", Clock)
    calls.clear()

    async def block(tool, args):
        calls.append(args["hotelId"])
        raise base.Limited("60")

    run = await replay(provider, q, tmp_path, block)
    assert calls == ([1] if provider == "rollinggo" else [])
    assert [o for o in run.offers if o.room] == ([] if stale else before)
    assert [run.status[f"{provider}.hotel.detail.{i}"].status for i in (2, 3, 4)] == [
        "limited" if stale else "cached"
    ] * 3
    assert all(run.status[f"{provider}.hotel.detail.{i}"].calls == 0 for i in (2, 3, 4))


@pytest.mark.parametrize("k", [0, 1, 5, 10])
async def test_v2_fliggy_cache_and_query_round_trip(tmp_path, monkeypatch, k):
    monkeypatch.delenv("FLIGGY_ACCOUNT_ALIAS", raising=False)
    s = trip()
    s.query.hotel_top_k = k
    q = Snapshot.model_validate_json(s.model_dump_json()).query
    assert q.hotel_top_k == k
    # Generated from the unmodified R1 archive using the weekend fixture and default alias.
    key = "440de741d257f89a9d47ba615c07246f5d8a50131bc9f7ab1d07fdaf22ba626b"
    assert (
        digest(
            "v2", digest("fliggy", "default"), q.model_dump(mode="json", exclude={"hotel_top_k"})
        )
        == key
    )
    args = {
        "dest-name": q.destination,
        "check-in-date": str(q.checkin),
        "check-out-date": str(q.checkout),
        "poi-name": q.hotel_area,
    }
    now = datetime.now(CN)
    page = base.Page(observed_at=now, expires_at=now + timedelta(minutes=10), offers=s.stays)
    # R1 Page has no shared-property or desk provenance fields.
    old = page.model_dump(mode="json")
    for field in [
        "property_key",
        "gcj02",
        "desk_source",
        "hold_uncertain",
        "cancellation_conflict",
    ]:
        old["offers"][0].pop(field, None)
    with Cache(tmp_path).batch(offline=False) as cache:
        cache.queue(digest(key, "hotel", "search-hotel", args, None), json.dumps(old))
    with Cache(tmp_path).batch(offline=True) as cache:
        run = base.Runner("fliggy", q, cache, True, None, monotonic())
        await fliggy.collect(run)
        assert run.query_key == key and len(run.offers) == 1
        assert run.status["fliggy.hotel"].status == "cached"


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_strategy_scope_and_detail_version(tmp_path, monkeypatch, provider):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    calls = []
    with Cache(tmp_path).batch(offline=False) as cache:
        before = base.Runner(provider, q, cache, False, None, monotonic())
        old_key = digest("v2", before.account, q.model_dump(mode="json", exclude={"hotel_top_k"}))
        assert before.query_key == old_key
        # Old detail has the same request but lacks the new normalization guarantees.
        params = (
            {
                "hotelId": 1,
                "dateParam": {"checkInDate": str(q.checkin), "checkOutDate": str(q.checkout)},
                "occupancyParam": {"roomCount": 1, "adultCount": 2, "childCount": 0},
            }
            if provider == "rollinggo"
            else {
                "hotelId": 1,
                "roomNum": 1,
                "checkIn": str(q.checkin),
                "checkOut": str(q.checkout),
                "adultNum": 2,
                "childNum": 0,
            }
        )
        now = datetime.now(CN)
        invalid = base.Page(
            observed_at=now, expires_at=now + timedelta(minutes=5), offers=trip().stays
        )
        cache.queue(
            digest(
                old_key,
                "hotel.detail",
                "getHotelDetail" if provider == "rollinggo" else "tuniuHotelDetail",
                params,
                None,
            ),
            invalid.model_dump_json(),
        )
    for k in (5, 1, 2, 1):
        q.hotel_top_k = k
        called = []

        async def one(tool, args):
            d = await hotel_call(provider, called)(tool, args)
            for key in ("hotelList", "hotels"):
                if key in d:
                    d[key] = d[key][:1]
            return d

        run = await replay(provider, q, tmp_path, one)
        assert run.query_key == old_key
        calls.append([i for _, i in called])
        assert not any(o.quote.id == "stay1" for o in run.offers)
    assert calls[0] == [None, 1] and calls[1] == [None, 1] and calls[2][0] is None and not calls[3]
    assert run.status[provider + ".hotel.detail"].status == "cached"


@pytest.mark.parametrize("expired", [True, False])
async def test_limited_flight_obeys_expiry_and_total_deadline(expired, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    calls = []
    upstream = flight_call(calls)

    async def seed(tool, args):
        d = await upstream(tool, args)
        if tool == "multiCabinDetails":
            d["expiresAt"] = (datetime.now(CN) + timedelta(seconds=20)).isoformat()
        return d

    await replay("tuniu", q, tmp_path, seed, "flight")
    await replay("tuniu", q, tmp_path, seed, "flight")
    assert len(calls) == 5
    if expired:
        later = datetime.now(CN) + timedelta(seconds=30)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return later

        monkeypatch.setattr(base, "datetime", Clock)
    else:
        monkeypatch.setattr(base, "TOTAL_SECONDS", 0)
    run = await replay("tuniu", q, tmp_path, seed, "flight")
    assert len(calls) == 5 and not any(o.quote.basis == "known" for o in run.offers)
    if expired:
        assert run.status["tuniu.flight.out.detail.2"].status == "limited"
    else:
        assert "超时" in run.status["tuniu.flight.out"].reason


@pytest.mark.parametrize("provider", PROVIDERS)
def test_conflicting_rate_does_not_remove_valid_sibling(provider):
    d = hotel_data(provider, 1)
    rates = d["roomRatePlans"] if provider == "rollinggo" else d["roomTypes"][0]["ratePlans"]
    rates.append(dict(rates[0], available=0))
    page = parse_rates(provider, d)
    assert page.skipped and len(page.offers) == 1
    assert page.offers[0].plan == rates[1]["ratePlanName"]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_missing_hold_without_desk_and_conflicting_late_limits(provider):
    d, room, plans = first_rate(provider)
    d["policies"].pop("holdUntil")
    d["policies"].pop("desk24h")
    stay, c = late_arrival(provider, d)
    assert not stay.hold_until and not stay.desk_source and c.group == "pending"
    room["policies"] = {"holdUntil": "04:00", "desk24h": True}
    plans[0]["hold_until"] = "03:00"
    stay, c = late_arrival(provider, d)
    assert stay.hold_uncertain and c.group == "pending"
    assert "冲突" in " ".join(c.warnings)


async def test_top_k_does_not_partition_tuniu_flight_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    q.time_weight = 0.9
    calls = []
    first = await replay("tuniu", q, tmp_path, flight_call(calls), "flight")
    assert len(calls) == 3
    for k in [0, 1, 10]:
        q.hotel_top_k = k
        again = await replay("tuniu", q, tmp_path, flight_call(calls), "flight")
        assert len(calls) == 3 and again.offers == first.offers
        assert again.status["tuniu.flight.out.detail"].status == "cached"


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("field", ["vendorId", "sellerId", "supplierId"])
@pytest.mark.parametrize("change", ["stock", "price", "duplicate"])
def test_seller_blanks_cannot_split_conflicting_rates(provider, field, change):
    data, _, plans = first_rate(provider)
    plan_key = "ratePlanId" if provider == "rollinggo" else "vendorRatePlanId"
    price_key = "totalPrice" if provider == "rollinggo" else "rmbPrices"
    original = plans[0]
    other = deepcopy(original)
    if change == "stock":
        other["available"] = 0
    if change == "price":
        other[price_key] = "123.45"
    sibling = dict(original, **{plan_key: 2}, ratePlanName="兄弟价")
    seller = dict(original, **{field: "seller-B"}, ratePlanName="独立卖家")
    for blank in [None, "", " \t "]:
        other[field] = blank
        for order in ("AB", "BA", "ABBA"):
            plans[:] = [original if k == "A" else other for k in order] + [seller, sibling]
            page = parse_rates(provider, data)
            expected = {"兄弟价", "独立卖家"}
            if change == "duplicate":
                expected.add(original["ratePlanName"])
            assert {s.plan for s in page.offers} == expected
            assert len(page.offers) == len(expected)
            assert bool(page.skipped) == (change != "duplicate")
            s = trip()
            s.stays = page.offers
            report = build_report(s, NOW)
            assert len(report.combinations) == len(expected) and report.recommended_ids
            assert {c.total_fen for c in report.combinations} == {
                340520 if provider == "rollinggo" else 338210
            }


@pytest.mark.parametrize("provider", PROVIDERS)
def test_room_seller_survives_empty_plan_field(provider):
    data, room, plans = first_rate(provider)
    room["sellerId"] = "seller-A"
    plans.append(dict(plans[0], sellerId="  ", available=0))
    plans.append(dict(plans[0], sellerId="seller-B", ratePlanName="独立卖家"))
    page = parse_rates(provider, data)
    assert page.skipped and [o.plan for o in page.offers] == ["独立卖家"]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("level", ["room", "plan"])
@pytest.mark.parametrize("later_hold", [None, "04:00"])
def test_hold_resolved_before_later_checkin_override(provider, level, later_hold):
    data, room, plans = first_rate(provider)
    data["policies"]["holdUntil"] = "22:30"
    child = room if level == "room" else plans[0]
    child["checkInTime"] = "23:30"
    if later_hold:
        child["hold_until"] = later_hold
    stay, c = late_arrival(provider, data)
    assert stay.earliest == datetime(2027, 1, 8, 23, 30, tzinfo=CN)
    assert stay.hold_until == datetime(2027, 1, 8, 22, 30, tzinfo=CN)
    assert c.group == "excluded" and "22:30" in " ".join(c.excluded)


@pytest.mark.parametrize(
    "provider,part", [("tuniu", "flight"), ("tuniu", "hotel"), ("rollinggo", "hotel")]
)
async def test_blocked_detail_labels_are_local(provider, part, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    q = trip().query
    calls = []
    search = scheduled_flights(calls) if part == "flight" else hotel_call(provider, calls)

    async def block(tool, args):
        if "flightNo" in args or "hotelId" in args:
            calls.append("blocked")
            raise PermissionError
        return await search(tool, args)

    run = await replay(provider, q, tmp_path, block, part)
    assert calls.count("blocked") == 1
    assert run.blocked.reason == "授权失败，请核对凭据"
    details = [s for name, s in run.status.items() if ".detail" in name]
    assert len(details) == 5 and sum(s.calls for s in details) == 1
    labels = (
        ["首选 TC101", "首选 TC200", "递补 TC102", "递补 TC201", "递补 TC103"]
        if part == "flight"
        else [f"第 {i} 家" for i in range(1, 6)]
    )
    assert [s.reason for s in details] == [f"{label} · {run.blocked.reason}" for label in labels]


@pytest.mark.parametrize(
    "patch,reason",
    [
        ({"baggageInfo": "免费托运行李额 0 公斤"}, "托运行李"),
        ({"taxIncluded": None}, "税费"),
        ({"remainingSeats": 1}, "库存不足"),
        ({"remainingSeats": None}, "库存未知"),
    ],
)
async def test_detail_fallback_explains_actual_shortfall(patch, reason, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    calls = []
    upstream = scheduled_flights(calls)

    async def change(tool, args):
        response = await upstream(tool, args)
        if args.get("flightNo") == "TC101":
            response["cabinInfo"][0].update(patch)
        return response

    run = await replay("tuniu", trip().query, tmp_path, change, "flight")
    assert calls[2:] == ["TC101", "TC200", "TC102"]
    detail = run.status["tuniu.flight.out.detail"].reason
    assert reason in detail
    for wrong in {"托运行李", "税费", "库存不足", "库存未知"} - {reason}:
        assert wrong not in detail
    assert "递补 TC102" in run.status["tuniu.flight.out.detail.2"].reason
