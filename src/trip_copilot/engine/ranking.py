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
        cheapest = min(group, key=lambda c: (c.total_fen, len(c.warnings), _duration(c), c.id))
        fastest = min(group, key=lambda c: (_duration(c), len(c.warnings), c.total_fen, c.id))
        for label, result in (("综合推荐", ranked[0]), ("省钱", cheapest), ("省时", fastest)):
            result.reasons.append(label)
            if result.id not in recommended:
                recommended.append(result.id)
    return recommended
