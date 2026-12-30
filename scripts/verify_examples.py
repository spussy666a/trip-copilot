"""Generate synthetic reports for manual offline verification, without supplier calls."""

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from trip_copilot.engine.combine import build_report
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import CN, Bundle, ProviderStatus, Snapshot
from trip_copilot.report import render

ROOT = Path("outputs/review")
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=CN)


def baseline():
    return read_snapshot(Path("tests/fixtures/sha-ctu-weekend.json"), {}, True)


def save(label: str, s: Snapshot):
    s = Snapshot.model_validate(s.model_dump())
    p = build_report(s, NOW)
    html = render(p)
    (ROOT / (label + ".html")).write_text(html, encoding="utf8", newline="\n")
    print(
        label,
        len(p.combinations),
        dict(Counter(c.group for c in p.combinations)),
        p.recommended_ids[:3],
    )
    return p


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    old = save("legacy", read_snapshot(Path("docs/demo/workbench-preview.html"), {}))
    assert len(old.combinations) == 20 and not old.recommended_ids
    current = save("weekend", read_snapshot(Path("examples/weekend.json"), {}, True))
    assert len(current.combinations) >= 27
    through = next(c for c in current.combinations if c.id == "out1|back1|stay1|through")
    assert through.total_fen == 352000
    p = save("base", baseline())
    c = p.combinations[0]
    assert (c.known_fen, c.estimated_fen, c.total_fen, c.balance_fen) == (
        340000,
        12000,
        352000,
        48000,
    )
    s = baseline()
    s.transports[1].quote.amount_fen = None
    c = save("missing", s).combinations[0]
    assert c.known_fen == 220000 and c.balance_fen is None and c.total_fen is None
    s = baseline()
    s.transports[0].quote.amount_fen = 95000
    c = save("over", s).combinations[0]
    assert c.total_fen == 412000 and c.balance_fen == -12000
    s = baseline()
    s.transports[0].arrive_at = datetime(2027, 1, 9, 1, 15, tzinfo=CN)
    s.stays[0].hold_until = datetime(2027, 1, 8, 22, 30, tzinfo=CN)
    s.stays[0].desk_24h = False
    c = save("late", s).combinations[0]
    assert c.hotel_at.strftime("%H:%M") == "02:25" and c.excluded
    s.stays[0].hold_until = None
    s.stays[0].earliest = datetime(2027, 1, 8, 14, tzinfo=CN)
    assert save("late-unknown", s).combinations[0].group == "pending"
    s = baseline()
    for x in [*s.transports, *s.stays]:
        x.separate = False
    q = s.transports[1].quote.model_copy(
        update={"id": "package", "amount_fen": 310000, "unit": "group", "rooms": 1, "nights": 2}
    )
    s.bundles = [
        Bundle(quote=q, out_id="out1", back_id="back1", stay_id="stay1", stay_confirmed=True)
    ]
    assert save("package", s).combinations[0].total_fen == 322000
    s.bundles[0].differences = ["无早", "不可退"]
    p = save("package-diff", s)
    assert not any("节省" in r for c in p.combinations for r in c.reasons)
    s = baseline()
    first = s.transports[0].quote
    first.available = 1
    assert save("stock", s).combinations[0].excluded
    first.available = None
    assert save("unknown", s).combinations[0].group == "pending"
    s.transports.append(s.transports[0].model_copy(deep=True))
    other = s.transports[-1].quote
    other.id = "another"
    other.source = "另一家示例"
    other.amount_fen = None
    other.available = 3
    assert not save("different", s).recommended_ids
    s = baseline()
    s.transports[0].quote.expires_at = NOW - timedelta(minutes=30)
    assert not save("expired", s).recommended_ids
    s = baseline()
    s.transfers = []
    c = save("no-transfer", s).combinations[0]
    assert c.home_at is None and c.hotel_at is None and c.total_fen is None
    s = baseline()
    s.transports[1].arrive_at = datetime(2027, 1, 10, 23, 35, tzinfo=CN)
    assert save("monday", s).combinations[0].home_at.day == 11
    s.query.arrive_by = datetime(2027, 1, 10, 23, 59, tzinfo=CN)
    assert save("deadline", s).combinations[0].excluded
    s = baseline()
    s.query.modes = ["rail"]
    for t in s.transports:
        t.mode = "rail"
        t.seat = "二等座"
        t.code = "G示例"
        t.depart_at = t.depart_at.replace(hour=8)
    assert not save("no-train", s).recommended_ids
    s = baseline()
    s.provider_status["rail"] = ProviderStatus(status="timeout", reason="铁路查询超时")
    assert save("timeout", s).recommended_ids
    s = baseline()
    s.query.start_location = "PRIVATE_HOME_ADDRESS"
    s.stays[0].location = "PRIVATE_COORDINATES"
    s.stays[0].quote.notes = "PRIVATE_TOKEN"
    s.stays[0].room = "</script><script>alert(42)</script>"
    s.transports[0].quote.link = "https://www.12306.cn/order?token=PRIVATE_ORDER"
    save("safe", s)
    html = (ROOT / "safe.html").read_text(encoding="utf8")
    assert "PRIVATE_" not in html and "<script>alert(42)" not in html


if __name__ == "__main__":
    main()
