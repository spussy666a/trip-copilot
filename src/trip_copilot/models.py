"""Version 2. All monetary fields ending in _fen are integer CNY cents."""

import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

CN = ZoneInfo("Asia/Shanghai")
DEFAULT_HOTEL_TOP_K = 5
MAX_FEN = 10**12
Fen = Annotated[int, Field(strict=True, ge=0, le=MAX_FEN)]
Count = Annotated[int, Field(strict=True, ge=1, le=99)]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,96}$")]
Name = Annotated[str, Field(min_length=1, max_length=160)]
Direction = Literal["out", "back"]
Mode = Literal["flight", "rail"]
HourWindow = Annotated[str, Field(pattern=r"^[0-9]{2}-[0-9]{2}$")]
PriceDisplayState = Literal["verified", "estimated", "reference_only", "unpriced"]
Slot = Literal["out_start", "out_end", "back_start", "back_end"]
Point = tuple[Annotated[float, Field(ge=73, le=136)], Annotated[float, Field(ge=3, le=54)]]


class VerificationEntry(BaseModel):
    tier: Literal["verified_deep_link", "channel_entry", "manual_checklist"]
    url: str | None = None
    login: str = ""


def parse_fen(raw: object, currency: str | None = "CNY") -> int | None:
    if currency != "CNY" or raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if s == "免费":
        return 0
    if not re.fullmatch(r"(?:¥|￥|CNY)?\s*(?:\d{1,3}(?:,\d{3})+|\d{1,11})(?:\.\d{1,2})?元?", s):
        return None
    result = int(Decimal(re.sub(r"[^\d.]", "", s)) * 100)
    return result if result <= MAX_FEN else None


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class TripQuery(Record):
    origin: Name
    destination: Name
    depart: date
    return_date: date
    checkin: date | None = None
    checkout: date | None = None
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    currency: Literal["CNY"] = "CNY"
    adults: Count = 1
    rooms: Count = 1
    hotel_top_k: int = Field(default=DEFAULT_HOTEL_TOP_K, strict=True, ge=0, le=10)
    occupancy: list[Count] = []
    bags_kg: list[Annotated[int, Field(strict=True, ge=0, le=100)]] = []
    hotel_area: str = ""
    room_type: str = Field(default="", max_length=100)
    start_location: str = ""
    end_location: str = ""
    out_window: str = "00:00-23:59"
    back_window: str = "00:00-23:59"
    arrive_by: AwareDatetime | None = None
    hotel_by: AwareDatetime | None = None
    budget_fen: Fen | None = None
    fund_fen: Fen = Field(default=5000, exclude_if=lambda n: n == 5000)
    short_fuel_fen: Fen = Field(default=8000, exclude_if=lambda n: n == 8000)
    long_fuel_fen: Fen = Field(default=15000, exclude_if=lambda n: n == 15000)
    transfer_reserve_fen: Fen = Field(default=24000, exclude_if=lambda n: n == 24000)
    flight_km: int | None = Field(
        default=None, strict=True, gt=0, le=50000, exclude_if=lambda n: n is None
    )
    hard_budget: bool = False
    refundable_only: bool = False
    modes: list[Mode] = ["flight", "rail"]
    time_weight: float = Field(default=0.5, ge=0, le=1)
    flight_buffer_min: int = Field(default=120, ge=90, le=120)
    rail_buffer_min: int = Field(default=40, ge=0, le=240)
    flight_exit_min: int = Field(default=30, ge=0, le=240)
    rail_exit_min: int = Field(default=10, ge=0, le=240)

    @field_validator("out_window", "back_window")
    @classmethod
    def check_window(cls, v):
        if (
            not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", v)
            or v[:5] > v[6:]
        ):
            raise ValueError("时窗应为 HH:MM-HH:MM，同一天且起点不晚于终点")
        return v

    @model_validator(mode="after")
    def validate_inputs(self):
        if self.origin == self.destination:
            raise ValueError("destination 与 origin 不能相同")
        if self.return_date <= self.depart:
            raise ValueError("return_date 必须晚于 depart")
        self.checkin = self.checkin or self.depart
        self.checkout = self.checkout or self.return_date
        if not self.depart <= self.checkin < self.checkout <= self.return_date:
            raise ValueError("checkin / checkout 需在去返之间且连续至少一晚")
        for name, d, w in (
            ("arrive_by", self.return_date, self.back_window),
            ("hotel_by", self.depart, self.out_window),
        ):
            limit = getattr(self, name)
            if limit and limit < datetime.combine(d, time.fromisoformat(w[:5]), CN):
                raise ValueError(f"{name} 早于出发时窗")
        if not self.occupancy and self.rooms == 1:
            self.occupancy = [self.adults]
        if len(self.occupancy) != self.rooms or sum(self.occupancy) != self.adults:
            raise ValueError("occupancy 分房人数必须匹配 rooms 和 adults")
        self.bags_kg = self.bags_kg or [0] * self.adults
        if len(self.bags_kg) != self.adults:
            raise ValueError("bags_kg 须逐位填写")
        if not self.modes or self.hard_budget and self.budget_fen is None:
            raise ValueError("modes 不能为空，硬预算需 budget_fen")
        return self

    @property
    def nights(self) -> int:
        return (self.checkout - self.checkin).days


class Quote(Record):
    id: Key
    source: Name
    observed_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    currency: str | None = None
    raw_price: str | None = None
    amount_fen: Fen | None = None
    unit: Literal["person", "group", "room_night", "nightly_average", "first_night", "unknown"] = (
        "unknown"
    )
    basis: Literal["known", "estimate", "lead"] = "lead"
    tax_included: bool | None = None
    tax_fen: Fen | None = None  # per quoted unit
    available: Annotated[int, Field(strict=True, ge=0)] | None = None
    reference_quantity: Annotated[int, Field(strict=True, ge=0)] | None = None
    adults: Count | None = None
    rooms: Count | None = None
    nights: Count | None = None
    baggage_included: bool | None = None
    baggage_fen: Fen | None = None  # additional amount for entire party
    link: str | None = None
    terms: str | None = None
    notes: str = ""  # private, never exported

    @model_validator(mode="after")
    def validate_quote(self):
        if self.expires_at and self.expires_at < self.observed_at:
            raise ValueError("expires_at 早于 observed_at")
        if self.raw_price is not None and self.amount_fen is None:
            self.amount_fen = parse_fen(self.raw_price, self.currency)
        return self


class TransportOffer(Record):
    quote: Quote
    direction: Direction
    mode: Mode
    code: Name
    origin: Name
    destination: Name
    origin_city: Name | None = None
    destination_city: Name | None = None
    depart_at: AwareDatetime
    arrive_at: AwareDatetime
    seat: str | None = None
    included_kg: int | None = Field(default=None, ge=0)
    purchase_condition: str | None = None
    origin_gcj02: Point | None = None
    destination_gcj02: Point | None = None
    separate: bool = True

    @model_validator(mode="after")
    def check_dates(self):
        if self.arrive_at <= self.depart_at:
            raise ValueError("arrive_at 必须晚于 depart_at，跨日请填写完整日期")
        return self


def property_id(value: str | None) -> str | None:
    """Reject common missing-value sentinels before validating a registry key."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("门店标识必须为字符串")
    key = value.strip()
    token = re.sub(r"[\W_]+", "", key.casefold())
    if (
        token
        in {
            "",
            "unknown",
            "undefined",
            "none",
            "null",
            "na",
            "nil",
            "tbd",
            "unspecified",
            "unavailable",
            "unset",
            "notset",
            "notavailable",
            "notprovided",
            "default",
            "missing",
            "未知",
            "待确认",
            "不详",
            "待核实",
            "暂无",
            "未提供",
            "无",
        }
        or not token.strip("0")
        or key == "-1"
    ):
        return None
    return key


class StayOffer(Record):
    quote: Quote
    hotel: Name
    city: Name | None = None
    room: str | None = None
    plan: str | None = None
    checkin: date | None = None
    checkout: date | None = None
    capacity: Count | None = None
    bed: str | None = None
    window: str | None = None
    breakfasts: int | None = Field(default=None, ge=0)
    refundable: bool | None = None
    cancellation_conflict: bool = False
    cancel_by: AwareDatetime | None = None
    confirmed: bool | None = None
    earliest: AwareDatetime | None = None
    hold_until: AwareDatetime | None = None
    hold_uncertain: bool = False
    desk_24h: bool | None = None
    desk_source: Name | None = None
    property_key: Key | None = None  # shared property registry, never a vendor's hotelId
    gcj02: Point | None = None
    nightly_fen: list[Fen] = []  # one price per night per room
    separate: bool = True
    location: str = ""  # private address for optional routing

    def refundable_at(self, now: datetime) -> bool:
        return (
            self.refundable is True
            and not self.cancellation_conflict
            and (self.cancel_by is None or self.cancel_by > now)
        )

    @field_validator("property_key", mode="before")
    @classmethod
    def normalize_property_key(cls, value):
        return property_id(value)


class Transfer(Record):
    slot: Slot
    transport_id: Key | None = None
    stay_id: Key | None = None
    minutes: int | None = Field(default=None, ge=0, le=1440)
    amount_fen: Fen | None = None
    unit: Literal["car", "person"] = "car"
    cars: Count = 1
    estimated: bool = True
    source: Name = "手填"
    observed_at: AwareDatetime | None = None


class Bundle(Record):
    quote: Quote
    out_id: Key
    back_id: Key
    stay_id: Key | None = None  # package if present, round-trip ticket otherwise
    stay_confirmed: bool | None = None  # evidence from the package seller
    includes_transfers: list[Slot] = []
    differences: list[str] = []


class LinkAudit(Record):
    present: bool
    domain: Literal["fliggy", "alitrip", "other", "none"]
    path: Literal["home", "hotel_detail", "other", "none"]
    params: list[Literal["product", "date", "city", "signature", "redirect", "other"]]
    reason: Literal[
        "missing", "unsafe", "signature", "scope", "identity", "template", "matched", "home"
    ]
    tier: Literal["channel_entry", "verified_deep_link"] = "channel_entry"


class ProviderStatus(Record):
    status: Literal[
        "ok",
        "cached",
        "disabled",
        "cache_miss",
        "timeout",
        "limited",
        "empty",
        "error",
        "invalid",
        "expired",
        "unauthorized",
        "partial",
    ]
    reason: str = ""
    observed_at: AwareDatetime | None = None
    retry_at: AwareDatetime | None = None
    missing_fields: list[str] = []
    calls: int | None = Field(
        default_factory=lambda data: None if data.get("status") == "timeout" else 0, ge=0
    )
    attempts: int | None = Field(default=None, ge=0)
    upstream_window: HourWindow | None = None
    upstream_count: int | None = Field(default=None, ge=0)
    possibly_truncated: bool = False
    links: list[LinkAudit] = []


class Snapshot(Record):
    schema_version: Literal[2] = 2
    query: TripQuery
    demo: bool = False
    legacy: bool = False
    transports: list[TransportOffer] = []
    stays: list[StayOffer] = []
    transfers: list[Transfer] = []
    bundles: list[Bundle] = []
    provider_status: dict[str, ProviderStatus] = {}

    @model_validator(mode="after")
    def validate_coverage(self):
        for t in self.transports:
            start, end = self.query.origin, self.query.destination
            if t.direction == "back":
                start, end = end, start
            if t.origin_city not in (None, start) or t.destination_city not in (None, end):
                raise ValueError("transports 站点所在城市与查询方向不一致")
        if any(s.city not in (None, self.query.destination) for s in self.stays):
            raise ValueError("stays.city 与目的地不一致")
        ids = [x.quote.id for x in self.transports + self.stays + self.bundles]
        if len(ids) != len(set(ids)):
            raise ValueError("quote.id 必须唯一")
        dirs = {t.quote.id: t.direction for t in self.transports}
        rooms = {s.quote.id for s in self.stays}
        for b in self.bundles:
            if (
                dirs.get(b.out_id) != "out"
                or dirs.get(b.back_id) != "back"
                or b.stay_id is not None
                and b.stay_id not in rooms
            ):
                raise ValueError("bundles 引用不存在或方向不符")
        seen = set()
        for t in self.transfers:
            if (t.transport_id and dirs.get(t.transport_id) != t.slot.split("_")[0]) or (
                t.stay_id and t.stay_id not in rooms
            ):
                raise ValueError("transfers 引用不存在或方向不符")
            slot = (t.slot, t.transport_id, t.stay_id)
            if slot in seen:
                raise ValueError("transfers 存在重复覆盖")
            seen.add(slot)
        return self


class Charge(Record):
    label: str
    amount_fen: Fen
    estimated: bool = False
    detail: str = ""
    source: str = ""


class BudgetLine(Record):
    label: str
    source: str
    unit: str
    formula: str
    main_fen: Fen
    low_fen: Fen
    assumption: str = ""


class BudgetBill(Record):
    lines: tuple[BudgetLine, ...]
    subtotal_fen: Fen | None
    main_fen: Fen | None
    low_fen: Fen | None
    transport_minutes: int | None
    missing: tuple[str, ...]
    blocked: tuple[str, ...]
    expires_at: AwareDatetime | None
    assumptions: tuple[str, ...]


class Combination(Record):
    budget: BudgetBill | None = None
    id: str
    out_id: str | None = None
    back_id: str | None = None
    stay_id: str | None = None
    bundle_id: str | None = None
    charges: list[Charge] = []
    known_fen: Fen | None = 0
    estimated_fen: Fen | None = 0
    total_fen: Fen | None = None
    balance_fen: int | None = None
    price_display_state: PriceDisplayState = "unpriced"
    reference_subtotal_fen: Fen | None = None
    reference_covered_items: tuple[str, ...] = ()
    reference_missing_items: tuple[str, ...] = ()
    reference_assumptions: tuple[str, ...] = ()
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    excluded: list[str] = Field(default_factory=list)
    group: Literal["complete", "estimated", "pending", "excluded"] = "pending"
    out_minutes: int | None = None
    back_minutes: int | None = None
    hotel_at: AwareDatetime | None = None
    home_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    frontier: bool = False
    reasons: list[str] = Field(default_factory=list)


class TripReportPayload(Snapshot):
    requested_sources: list[str] | None = None
    require_key: bool = False
    budget_recommended_ids: list[str] = []
    has_local_offers: bool = False
    generated_at: AwareDatetime
    combinations: list[Combination] = []
    recommended_ids: list[str] = []
    issues: list[str] = []
    selected_id: str | None = None
