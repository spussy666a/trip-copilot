"""Rank complete and estimated itineraries in separate comparable populations."""

from itertools import groupby

from ..models import Combination
from .pricing import yuan


def _duration(c: Combination) -> int:
    return c.out_minutes + c.back_minutes


def rank_combinations(candidates: list[Combination], weight: float) -> list[Combination]:
    """Order one feasible group without mutating the bill or original list."""
    if not 0 <= weight <= 1:
        raise ValueError("时间权重应为 0 到 1")
    if not candidates:
        return []
    prices = [c.total_fen for c in candidates]
    durations = [_duration(c) for c in candidates]
    low, fast = min(prices), min(durations)
    price_range = max(prices) - low or 1
    duration_range = max(durations) - fast or 1

    def score(c: Combination):
        duration = _duration(c)
        cost = (c.total_fen - low) / price_range
        elapsed = (duration - fast) / duration_range
        return (
            round((1 - weight) * cost + weight * elapsed, 12),
            len(c.warnings),
            c.total_fen,
            duration,
            c.id,
        )

    return sorted(candidates, key=score)


def _frontier(candidates: list[Combination]) -> None:
    # Scan equal points as a block: identical alternatives never dominate each other.
    def point(c: Combination):
        return c.total_fen, _duration(c)

    fastest = None
    for (price, minutes), tied in groupby(
        sorted(candidates, key=lambda c: (*point(c), c.id)), point
    ):
        if fastest is None or minutes < _duration(fastest):
            for c in tied:
                c.frontier = True
                fastest = c
        else:
            less, saved = price - fastest.total_fen, minutes - _duration(fastest)
            reason = f"同组 {fastest.id} 可少花 {yuan(less)} 元、少用 {saved} 分钟"
            for c in tied:
                c.reasons.append(reason)


def _strict_leaders(ranked: list[Combination]):
    cheapest = min(ranked, key=lambda c: (c.total_fen, len(c.warnings), _duration(c), c.id))
    fastest = min(ranked, key=lambda c: (_duration(c), len(c.warnings), c.total_fen, c.id))
    return (("综合推荐", ranked[0]), ("省钱", cheapest), ("省时", fastest))


def recommend(combinations: list[Combination], weight: float) -> list[str]:
    """Group and rank in place. Recommend only within the strongest available evidence."""
    groups = {key: [] for key in ("complete", "estimated", "pending", "excluded")}
    for c in combinations:
        # A narrowed selection can expose previously dominated alternatives.
        if c.frontier:
            c.frontier = False
        if c.reasons:
            c.reasons = [
                r
                for r in c.reasons
                if r not in ("综合推荐", "省钱", "省时") and not r.startswith("同组 ")
            ]
        groups[c.group].append(c)
    recommended = []
    combinations.clear()
    for key, group in groups.items():
        if not group:
            continue
        if key in ("pending", "excluded"):
            combinations.extend(sorted(group, key=lambda c: c.id))
            continue
        _frontier(group)
        ranked = rank_combinations(group, weight)
        combinations.extend(ranked)
        if recommended:
            continue
        for label, result in _strict_leaders(ranked):
            result.reasons.append(label)
            if result.id not in recommended:
                recommended.append(result.id)
    return recommended


def comparison_price(c: Combination, *, low=False) -> int | None:
    """Complete and estimated original bills are independent of reserve eligibility."""
    if c.excluded:
        return None
    if c.group in ("complete", "estimated") and c.total_fen is not None:
        return c.total_fen
    if c.budget is None or c.budget.main_fen is None:
        return None
    if c.total_fen is not None:
        return c.total_fen
    return c.budget.low_fen if low else c.budget.main_fen


def budget_picks(
    combinations: list[Combination],
    weight: float,
    limit: int | None,
    *,
    low=False,
    verified_only=False,
) -> list[str]:
    """Rank with the selected evidence and budget, using in-vehicle time by default."""
    if verified_only:
        combinations = [c for c in combinations if c.group == "complete"]
    return _budget_rank(combinations, weight, limit, low=low)


def _budget_rank(combinations, weight, limit, *, low=False, door=False, keep=None):
    """Capture the exact scoring population's anchors when preparing the display cap."""

    def price(c):
        return comparison_price(c, low=low)

    def duration(c):
        if not door and c.budget is not None:
            return c.budget.transport_minutes
        if c.out_minutes is None or c.back_minutes is None:
            return None
        return _duration(c)

    def tie(c):
        minutes = duration(c)
        return len(c.warnings), price(c), minutes if minutes is not None else float("inf"), c.id

    candidates = [c for c in combinations if price(c) is not None]
    if not candidates:
        return []
    if limit is not None:
        within = [c for c in candidates if price(c) <= limit]
        if not within:
            return [min(candidates, key=lambda c: (price(c), tie(c))).id]
        candidates = within
    candidates = (
        [c for c in candidates if c.group == "complete"]
        or [c for c in candidates if c.group == "estimated"]
        or candidates
    )
    cheap = min(candidates, key=lambda c: (price(c), tie(c)))
    high = min(candidates, key=lambda c: (-price(c), tie(c)))
    timed = [c for c in candidates if duration(c) is not None]
    fast = min(timed, key=lambda c: (duration(c), tie(c)), default=None)
    slow = min(timed, key=lambda c: (-duration(c), tie(c)), default=None)
    all_timed = len(timed) == len(candidates)
    if keep is not None:
        keep.update(c.id for c in (cheap, high, fast, slow) if c is not None)
        if not all_timed:
            # Like the browser, missing duration switches the whole pool to price only.
            keep.add(min((c for c in candidates if duration(c) is None), key=tie).id)
    spread = price(high) - price(cheap) or 1
    span = (duration(slow) - duration(fast) or 1) if all_timed else None

    def score(c):
        cost = (price(c) - price(cheap)) / spread
        value = cost
        if all_timed:
            time = (duration(c) - duration(fast)) / span
            value = (1 - weight) * cost + weight * time
        return int(value * 1e12 + 0.5), tie(c)

    best = min(candidates, key=score)
    return list(dict.fromkeys(c.id for c in (best, cheap, fast) if c is not None))


def protected_choices(
    combinations: list[Combination], weight: float, limit: int | None
) -> set[str]:
    """Preserve each evidence level, including the fallback when stronger offers are over."""
    keep = set()
    for group in ("complete", "estimated", "pending"):
        eligible = [c for c in combinations if c.group == group]
        if not eligible:
            continue
        # Existing complete/estimated totals do not change between scenarios.
        for low in (False, True) if group == "pending" else (False,):
            for door in (False, True):
                keep.update(_budget_rank(eligible, weight, limit, low=low, door=door, keep=keep))
        if group != "pending":
            # The original strict ranking is unfiltered and uses door-to-door time.
            ranked = rank_combinations(eligible, weight)
            keep.update(c.id for _, c in _strict_leaders(ranked))
            keep.add(max(eligible, key=lambda c: (c.total_fen, c.id)).id)
            keep.add(max(eligible, key=lambda c: (_duration(c), c.id)).id)
    return keep
