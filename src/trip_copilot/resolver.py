"""Merge identical observations only. A vendor quote is always indivisible."""

import unicodedata
from collections import defaultdict
from itertools import combinations

from pydantic import TypeAdapter, ValidationError

from .models import Point, Snapshot, StayOffer, TransportOffer, property_id

_POINT = TypeAdapter(Point)


def merge(snapshot: Snapshot, offers: list[StayOffer | TransportOffer]) -> None:
    by_id = {o.quote.id: o for o in [*snapshot.transports, *snapshot.stays, *snapshot.bundles]}
    for offer in offers:
        prev = by_id.get(offer.quote.id)
        if prev is None:
            target = snapshot.stays if isinstance(offer, StayOffer) else snapshot.transports
            target.append(offer)
            by_id[offer.quote.id] = offer
        elif (
            type(prev) is type(offer)
            and prev.quote.source == offer.quote.source
            and prev.quote.observed_at < offer.quote.observed_at
        ):
            target = snapshot.stays if isinstance(offer, StayOffer) else snapshot.transports
            target[target.index(prev)] = offer
            by_id[offer.quote.id] = offer


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def unknown_evidence(value):
    return value is None or (
        isinstance(value, str)
        and normalized(value)
        in {
            "",
            "未知",
            "待核实",
            "不详",
            "unknown",
            "n/a",
            "-",
            "待确认",
            "未提供",
            "null",
            "暂无",
        }
    )


def comparison_pairs(snapshot):
    groups = defaultdict(list)
    for t in snapshot.transports:
        if t.separate:
            key = (
                t.mode,
                t.direction,
                normalized(t.code).replace(" ", ""),
                normalized(t.origin),
                normalized(t.destination),
                t.depart_at,
                t.arrive_at,
            )
            groups[key].append(t)
    for group in groups.values():
        for a, b in combinations(group, 2):
            if normalized(a.quote.source) != normalized(b.quote.source):
                yield a, b

    stays = [s for s in snapshot.stays if s.separate and s.room]
    if len({normalized(s.quote.source) for s in stays}) < 2:
        return
    # A matching name can show a side-by-side warning, never prove a match.
    # Index by branch as well so aliases and different room types still meet.
    branches = defaultdict(list)
    for stay in stays:
        keys = [("name", normalized(stay.hotel))]
        if key := property_id(stay.property_key):
            keys.append(("registry", key))
        if stay.gcj02:
            keys.append(("coordinates", stay.gcj02))
        seen = set()
        for key in keys:
            for other in branches[key]:
                if other.quote.id in seen:
                    continue
                seen.add(other.quote.id)
                if normalized(other.quote.source) != normalized(stay.quote.source):
                    yield other, stay
            branches[key].append(stay)


def same_property(a: StayOffer, b: StayOffer) -> bool:
    # Vendor-local IDs and similar hotel names alone do not identify a branch.
    left, right = property_id(a.property_key), property_id(b.property_key)
    if left and right and left != right:
        return False
    if a.gcj02 and b.gcj02 and a.gcj02 != b.gcj02:
        return False
    if left and left == right:
        return True
    # Distinct hotels can share a building. Coordinates alone only find candidates.
    if not a.gcj02 or a.gcj02 != b.gcj02:
        return False
    try:
        _POINT.validate_python(a.gcj02)
    except ValidationError:
        return False
    return not unknown_evidence(a.hotel) and normalized(a.hotel) == normalized(b.hotel)
