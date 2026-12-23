"""Run from the repository root with uv run python scripts/benchmark.py.

Only synthetic input is loaded. No installed CLI or remote endpoint is invoked.
"""

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from trip_copilot.engine.combine import build_report
from trip_copilot.models import CN, Snapshot
from trip_copilot.pipeline import generate
from trip_copilot.report import render

SAMPLE = Path("tests/fixtures/sha-ctu-weekend.json")
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=CN)


def expand(s: Snapshot) -> Snapshot:
    def spread(offer, n):
        for i in range(n):
            x = offer.model_copy(deep=True)
            x.quote.id += f"-{i:02}"
            x.quote.amount_fen += i * 500
            yield x

    from datetime import timedelta

    ts = [x for t in s.transports for x in spread(t, 20)]
    for i, t in enumerate(ts):
        t.arrive_at -= timedelta(minutes=2 * (i % 20))
        t.code = f"TC{i:03}"
    rooms = list(spread(s.stays[0], 10))
    for i, h in enumerate(rooms):
        h.hotel = f"示例旅店 {i + 1}"
    return s.model_copy(update={"transports": ts, "stays": rooms})


def probe(name, operation):
    from math import ceil

    times = []
    for _ in range(20):
        t = time.perf_counter()
        operation()
        times.append(round((time.perf_counter() - t) * 1000, 3))
    result = {"ms": times, "p95_ms": sorted(times)[ceil(0.95 * len(times)) - 1]}
    print(name, json.dumps(result), flush=True)
    return result


def main():
    def read():
        return Snapshot.model_validate_json(SAMPLE.read_bytes())

    print(f"sample bytes={SAMPLE.stat().st_size}")
    probe("validate", lambda: read().model_dump_json())
    probe("baseline", lambda: render(build_report(read(), NOW)))
    data = expand(read())

    def large():
        report = build_report(data, NOW)
        assert len(report.combinations) == 4000
        return render(report)

    dest = Path("outputs/perf")
    dest.mkdir(exist_ok=True, parents=True)
    (dest / "4000.html").write_text(large(), encoding="utf8", newline="\n")
    print("4000 bytes=", (dest / "4000.html").stat().st_size)
    probe("large", large)
    with TemporaryDirectory(dir=dest) as folder:

        def end_to_end():
            report = asyncio.run(
                generate(read(), enabled=set(), offline=True, cache_dir=Path(folder))
            )
            (Path(folder) / "demo.html").write_text(render(report), encoding="utf8")

        probe("read-through-write", end_to_end)

        async def delayed(*args):
            await asyncio.sleep(30)

        s = read()
        s.demo = False
        start = time.perf_counter()
        with patch("trip_copilot.providers.fliggy.installed", return_value=delayed):
            result = asyncio.run(
                generate(s, enabled={"fliggy"}, offline=False, cache_dir=Path(folder))
            )
            assert any(p.status == "timeout" for p in result.provider_status.values())
            assert result.combinations[0].known_fen == 340000
        elapsed = time.perf_counter() - start
        print("injected delay 30s, cold fallback seconds", round(elapsed, 3))
        assert elapsed < 15


if __name__ == "__main__":
    main()
