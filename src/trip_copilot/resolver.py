"""Merge identical observations only. A vendor quote is always indivisible."""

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
