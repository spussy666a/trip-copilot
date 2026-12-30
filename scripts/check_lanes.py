"""Record local, synthetic terminal evidence. Never send a query to a real supplier."""

import html
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from trip_copilot.cli import app
from trip_copilot.models import parse_fen

ROOT = Path("outputs/review")
SAMPLE = Path("tests/fixtures/sha-ctu-weekend.json")
TESTS = {
    "C-01": ("全部来源停用，保留手填", ["test_unconfigured", "test_reference_roundtrip"]),
    "C-02": ("飞猪成人候选不承诺同价双人", ["test_three_sources_and_source_locality"]),
    "C-04": (
        "同舱票税按人计价，已含不重复收取",
        ["test_group_order_and_per_person_tax", "test_three_sources_and_source_locality"],
    ),
    "C-05": (
        "首晚只作线索，含税间夜均价只计预计",
        ["test_rollinggo", "test_room_night_totals_averages_and_itemized_tax"],
    ),
    "C-06": (
        "途牛共享限额和并发预占",
        ["test_quota_concurrency", "test_quota_independent_of_cache_and_key"],
    ),
    "C-07": (
        "限流或缺字段，隔离渠道",
        ["test_rate_limit_across_instances", "test_unexpected", "test_timeout_isolated"],
    ),
    "C-08": (
        "查询条件隔离，命中缓存不续期",
        ["test_cache_scope_and_replay", "test_expiry_preserves_original_observation"],
    ),
    "C-09": ("只读工具与分享链接", ["test_open_result_and_share_only", "test_protocol.py"]),
}


def save(code, title, lines):
    content = "\n".join(
        [f"TRIP COPILOT     /     {code}     ·     本地合成回放", "", title, "", *lines]
    )
    print(content)
    (ROOT / (code + ".txt")).write_text(content, encoding="utf8")
    (ROOT / (code + ".html")).write_text(
        '<!doctype html><meta charset="utf-8"><style>body{padding:6%;background:#102f31;color:#c8f5e4}pre{font:19px/1.75 monospace;white-space:pre-wrap;overflow-wrap:anywhere}</style><pre>'
        + html.escape(content)
        + "</pre>",
        encoding="utf8",
    )


def terminal(folder):
    sample = json.loads(SAMPLE.read_text(encoding="utf8"))
    for code, title, edit, flags, exit_code, count in [
        ("A-03", "分房人数不足", {"occupancy": [1]}, [], 2, 0),
        ("A-04", "返程早于去程", {"return_date": "2027-01-07"}, [], 2, 0),
        ("A-07", "互斥运行模式", {}, ["--mock", "--offline"], 2, 0),
        ("A-08", "禁用模型后，仍可执行已启用的查询", {}, ["--no-llm"], 3, 1),
        ("A-09", "不支持未来版本，输入保持不变", {}, [], 2, 0),
    ]:
        path = folder / "trip.json"
        data = {"schema_version": 99 if code == "A-09" else 2, "query": sample["query"] | edit}
        path.write_text(json.dumps(data), encoding="utf8")
        before = path.read_bytes()

        async def query(snapshot, **kwargs):
            return snapshot

        with patch("trip_copilot.providers.collect", new=AsyncMock(side_effect=query)) as fake:
            args = [
                "plan",
                "--input",
                str(path),
                "--provider",
                "fliggy",
                *flags,
                "--output",
                str(folder / "test.html"),
            ]
            result = CliRunner().invoke(app, args)
        assert (result.exit_code, fake.await_count) == (exit_code, count), result.output
        assert path.read_bytes() == before
        save(
            code,
            title,
            [
                "$ trip-copilot " + " ".join(args).replace(str(folder), "."),
                str(edit),
                result.output.replace(str(folder), ".").strip(),
                f"退出码 {exit_code} · 查询入口 {count} 次 · 外部请求 0 次 · 输入未变",
            ],
        )
    values = [parse_fen("免费"), parse_fen(""), parse_fen("100", None)]
    assert values == [0, None, None]
    save(
        "A-10",
        "零元须有依据",
        [f"免费、空串、缺失币种 → {values} 分", "另见 test_no_starting_price_or_unknown_currency"],
    )


class Cases:
    def __init__(self):
        self.passed = []

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and report.passed:
            self.passed.append(report.nodeid)


if __name__ == "__main__":
    ROOT.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=ROOT) as folder:
        terminal(Path(folder))
    cases = Cases()
    if pytest.main(["-q"], plugins=[cases]):
        raise SystemExit(1)
    for key, (title, names) in TESTS.items():
        lines = []
        for name in names:
            rows = [case for case in cases.passed if name in case]
            assert rows, name
            lines.extend("PASS  " + row for row in rows)
        save(key, title, ["$ uv run pytest -q", "仅回放与故障注入 · 未查实价", *lines])
