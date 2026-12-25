"""Merge identical observations only. A vendor quote is always indivisible."""

import unicodedata
from collections import defaultdict
from itertools import combinations

from .models import Snapshot, StayOffer, TransportOffer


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
    for stay in snapshot.stays:
        if stay.separate and stay.room:
            groups[("stay", normalized(stay.hotel), normalized(stay.room))].append(stay)
    for group in groups.values():
        for a, b in combinations(group, 2):
            if normalized(a.quote.source) != normalized(b.quote.source):
                yield a, b


def same_property(a: StayOffer, b: StayOffer) -> bool:
    # Vendor-local IDs and similar hotel names alone do not identify a branch.
    if a.property_key and b.property_key and a.property_key != b.property_key:
        return False
    if a.gcj02 and b.gcj02:
        return a.gcj02 == b.gcj02
    return bool(a.property_key and a.property_key == b.property_key)
