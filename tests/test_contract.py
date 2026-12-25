from pathlib import Path

import pytest
from typer.testing import CliRunner

from trip_copilot.cli import app
from trip_copilot.inputs import read_snapshot
from trip_copilot.models import Snapshot, parse_fen

SAMPLE = Path("tests/fixtures/sha-ctu-weekend.json")


def test_contract():
    with pytest.raises(ValueError, match="origin"):
        read_snapshot(SAMPLE, {"origin": "北京"})
    with pytest.raises(ValueError, match="hotel_area"):
        read_snapshot(SAMPLE, {"hotel_area": "陆家嘴"})
    s = read_snapshot(SAMPLE, dict(budget_fen=420000), True)
    assert s.query.budget_fen == 420000 and s.query.nights == 2
    assert Snapshot.model_validate_json(s.model_dump_json()) == s
    assert parse_fen("￥1,004.10") == 100410
    assert parse_fen("免费") == 0 and parse_fen("") is None and parse_fen("50", None) is None


def test_legacy():
    s = read_snapshot(Path("docs/demo/workbench-preview.html"), {})
    assert s.legacy and s.demo and len(s.transports) * len(s.stays) == 20
    assert all(t.direction == "out" for t in s.transports) and len(s.provider_status) == 6


def test_cli_keeps_other_combinations_on_reference_overflow(tmp_path):
    sample = read_snapshot(SAMPLE, {})
    normal = sample.transports[0]
    normal.quote.basis = "lead"
    large = normal.model_copy(deep=True)
    large.quote.id = "large"
    large.quote.amount_fen = 10**12
    sample.transports.append(large)
    src = tmp_path / "offers.json"
    src.write_text(sample.model_dump_json(), encoding="utf8")
    dest = tmp_path / "report.html"
    result = CliRunner().invoke(
        app, ["plan", "--input", str(src), "--offline", "--output", str(dest)]
    )
    assert result.exit_code == 0 and "2 组" in result.stdout
    html = dest.read_text(encoding="utf8")
    assert "超过金额上限" in html
    assert '"reference_subtotal_fen":130000' in html
    assert '"reference_subtotal_fen":null' in html


@pytest.mark.parametrize(
    "args,field",
    [
        (["--adults", "3"], "occupancy"),
        (["--return", "2026-02-01"], "return_date"),
        (["--offline", "--mock"], "--offline"),
        (["--out-window", "25:20-25:30"], "out_window"),
        (["--arrive-by", "2027-01-10T20:00"], "arrive_by"),
        (["--hotel-by", "2027-01-08T17:59+08:00"], "hotel_by"),
        (["--hotel-by", "2027-01-09T01:00"], "hotel_by"),
    ],
)
def test_invalid(args, field):
    result = CliRunner().invoke(app, ["plan", "--input", str(SAMPLE), *args])
    assert result.exit_code == 2 and field in result.output


def test_hotel_deadline_cli(tmp_path):
    output = tmp_path / "arrival.html"
    result = CliRunner().invoke(
        app, ["plan", "--mock", "--hotel-by", "2027-01-08T22:45+08:00", "--output", str(output)]
    )
    assert result.exit_code == 0
    assert "超过最晚到店时间 01-08 22:45" in output.read_text(encoding="utf8")
