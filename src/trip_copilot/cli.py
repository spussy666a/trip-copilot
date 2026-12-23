from pathlib import Path

import typer
from pydantic import ValidationError

from .inputs import read_snapshot
from .models import parse_fen

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)


@app.callback()
def main():
    """国内自由行 · 独立选票和住宿，离线比较。"""


@app.command()
def plan(
    input_file: Path | None = typer.Option(None, "--input"),
    origin: str | None = typer.Option(None, "--from"),
    destination: str | None = typer.Option(None, "--to"),
    depart: str | None = None,
    return_date: str | None = typer.Option(None, "--return"),
    adults: int | None = None,
    rooms: int | None = None,
    checkin: str | None = None,
    checkout: str | None = None,
    hotel_area: str | None = None,
    out_window: str | None = None,
    back_window: str | None = None,
    arrive_by: str | None = None,
    budget: str | None = None,
    mock: bool = False,
    offline: bool = False,
    no_llm: bool = typer.Option(False, "--no-llm"),
    open_report: bool = typer.Option(False, "--open"),
    output: Path | None = None,
):
    """校验查询。出发时窗使用当地 HH:MM-HH:MM，到达截止需带日期和时区。"""
    try:
        if mock and offline:
            raise ValueError("--mock 与 --offline 互斥")
        if budget is not None and parse_fen(budget) is None:
            raise ValueError("budget 应为非负人民币金额")
        s = read_snapshot(
            input_file,
            dict(
                origin=origin,
                destination=destination,
                depart=depart,
                return_date=return_date,
                adults=adults,
                rooms=rooms,
                checkin=checkin,
                checkout=checkout,
                hotel_area=hotel_area,
                out_window=out_window,
                back_window=back_window,
                arrive_by=arrive_by,
                budget_fen=parse_fen(budget),
            ),
            mock,
        )
    except ValidationError as exc:
        for err in exc.errors(include_input=False):
            typer.echo(f"{'.'.join(map(str, err['loc']))} · {err['msg']}", err=True)
        raise typer.Exit(2)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        typer.echo(f"输入错误 · {exc}", err=True)
        raise typer.Exit(2)
    typer.echo(
        f"v{s.schema_version} · {s.query.adults} 位成人 · {s.query.rooms} 间 · {s.query.nights} 晚 · 预算分 {s.query.budget_fen}"
    )
