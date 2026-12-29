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
    """Verified amounts, including documented zero, do not need a reserve estimate."""
    if c.excluded:
        return None
    if c.group == "complete" and c.total_fen is not None:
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
    """Keep the strict ranking untouched. Compare only within the selected scenario."""
    candidates = [
        c
        for c in combinations
        if (not verified_only or c.group == "complete") and comparison_price(c, low=low) is not None
    ]
    if not candidates:
        return []

    def price(c):
        return comparison_price(c, low=low)

    def duration(c):
        return c.budget.transport_minutes if c.budget else _duration(c)

    def tie(c):
        return len(c.warnings), price(c), duration(c), c.id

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
    fast = min(candidates, key=lambda c: (duration(c), tie(c)))
    spread = max(map(price, candidates)) - price(cheap) or 1
    span = max(map(duration, candidates)) - duration(fast) or 1

    def score(c):
        cost = (price(c) - price(cheap)) / spread
        time = (duration(c) - duration(fast)) / span
        return int(((1 - weight) * cost + weight * time) * 1e12 + 0.5), tie(c)

    best = min(candidates, key=score)
    return list(dict.fromkeys([best.id, cheap.id, fast.id]))


def protected_choices(
    combinations: list[Combination], weight: float, limit: int | None
) -> set[str]:
    """Keep the winning choices before truncation, including each scenario's closest fare."""
    keep = set()
    for group in ("complete", "estimated", "pending"):
        eligible = [c for c in combinations if c.group == group]
        if not eligible:
            continue
        # Compare within each evidence level. An in-budget strict offer must not
        # erase the only reserve option, or vice versa when every fare is over.
        keep.update(budget_picks(eligible, weight, limit))
        if group == "pending":
            keep.update(budget_picks(eligible, weight, limit, low=True))
        else:
            ranked = rank_combinations(eligible, weight)
            keep.update(c.id for _, c in _strict_leaders(ranked))
            # Preserve the range used to normalize strict scores after truncation.
            keep.add(max(eligible, key=lambda c: (c.total_fen, c.id)).id)
            keep.add(max(eligible, key=lambda c: (_duration(c), c.id)).id)
    return keep
