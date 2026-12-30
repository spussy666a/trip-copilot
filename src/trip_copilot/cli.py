import asyncio
import os
import webbrowser
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path

import typer
from pydantic import ValidationError

from .config import DEFAULT_CACHE, DEFAULT_OUTPUT, InvalidFlyAIKey, channels
from .inputs import read_snapshot, supplement
from .models import CN, parse_fen

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)


@app.callback()
def main():
    """国内自由行 · 独立选票和住宿，离线比较。"""


def _same_empty(created, current):
    return (
        created.st_ino != 0
        and os.path.samestat(created, current)
        and created.st_ctime_ns == current.st_ctime_ns
        and current.st_size == 0
    )


def _discard_empty(target: Path, created):
    """Leave the file alone if ownership, emptiness or exclusive access is uncertain."""
    if os.name != "nt":
        # A path can be replaced or written between a stat and an unlink.
        typer.echo(f"未写出报告，保留占位文件或该路径现有内容，请核对 · {target}", err=True)
        return
    if created is None:
        return

    with suppress(OSError):
        # Windows blocks unlink while Path.open holds the file. After closing it,
        # reacquire without sharing or following links, then delete by verified handle.
        import _winapi
        import ctypes
        import msvcrt

        delete, open_reparse_point = 0x10000, 0x200000
        handle = _winapi.CreateFile(
            str(target),
            _winapi.GENERIC_READ | delete,
            0,
            0,
            _winapi.OPEN_EXISTING,
            open_reparse_point,
            0,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except OSError:
            _winapi.CloseHandle(handle)
            return
        with os.fdopen(fd, "rb") as owned:
            if _same_empty(created, os.fstat(owned.fileno())):
                disposition = ctypes.c_int(1)
                ctypes.windll.kernel32.SetFileInformationByHandle(
                    ctypes.c_void_p(handle),
                    4,  # FileDispositionInfo
                    ctypes.byref(disposition),
                    ctypes.sizeof(disposition),
                )


@app.command()
def probe(
    provider: str = typer.Option(..., help="只选 fliggy 或 tuniu"),
    depart: str = typer.Option(..., help="未来出发日期 YYYY-MM-DD"),
    output: Path | None = None,
    require_key: bool = False,
    checkin: str | None = None,
    checkout: str | None = None,
):
    """单向实查上海至成都。飞猪可用 --checkin 和 --checkout 加查成都酒店一次。"""
    from .pipeline import probe as search
    from .report import render

    try:
        day = date.fromisoformat(depart)
        start = date.fromisoformat(checkin) if checkin is not None else None
        end = date.fromisoformat(checkout) if checkout is not None else None
        if (start is not None or end is not None) and not (start and end and day <= start < end):
            raise ValueError
        if provider != "fliggy" and (require_key or end):
            raise ValueError
        if provider not in ("fliggy", "tuniu") or not datetime.now(CN).date() < day < date.max:
            raise ValueError
        target = output or DEFAULT_OUTPUT / datetime.now(CN).strftime("probe-%Y%m%d-%H%M%S-%f.html")
        if target.suffix.lower() != ".html" or any(c in target.name for c in '<>:"|?*'):
            raise ValueError
        target.parent.mkdir(parents=True, exist_ok=True)
        file = target.open("x", encoding="utf-8", newline="\n")
    except (OSError, ValueError):
        typer.echo(
            "请指定 fliggy 或 tuniu、未来日期和新的 .html 文件。飞猪住宿需同时指定合法入住与离店日期。",
            err=True,
        )
        raise typer.Exit(2)
    created = None
    written = False
    try:
        with file:
            created = os.fstat(file.fileno())
            report = asyncio.run(
                search(provider, day, require_key=require_key, checkin=start, checkout=end)
            )
            if report is None:
                name = "FLYAI_API_KEY" if provider == "fliggy" else "TUNIU_API_KEY"
                typer.echo(f"本机未检测到 {name}，调用 0 次，配置后无需重启即可重试。")
                raise typer.Exit(3)
            if provider == "tuniu":
                typer.echo("已检测到 TUNIU_API_KEY")
            for label, status in report.provider_status.items():
                calls = status.calls if status.calls is not None else "未确认"
                count = status.upstream_count if status.upstream_count is not None else "未知"
                typer.echo(
                    f"{label} · {status.status} · 调用 {calls} · 返回 {count} · {status.reason}"
                )
            html = render(report)
            if not _same_empty(created, target.lstat()):
                raise OSError
            file.write(html)
        written = True
    except typer.Exit:
        raise
    except InvalidFlyAIKey as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1)
    except (OSError, ValueError, RuntimeError):
        typer.echo("单向查询或报告写入失败，未重试", err=True)
        raise typer.Exit(1)
    finally:
        if not written:
            _discard_empty(target, created)
    typer.echo(f"已写入离线工作台 · {len(report.transports) + len(report.stays)} 条单项候选")
    if output is None:
        typer.echo(str(target))
    if len(report.provider_status) != (3 if end else 2) or any(
        s.status not in ("ok", "partial", "empty") for s in report.provider_status.values()
    ):
        raise typer.Exit(1)
    if not (report.transports or report.stays):
        raise typer.Exit(3)


@app.command()
def plan(
    input_file: Path | None = typer.Option(None, "--input"),
    extra_files: list[Path] = typer.Option(
        [], "--supplement", help="追加相同行程的独立 v2 报价文件，可重复"
    ),
    origin: str | None = typer.Option(None, "--from"),
    destination: str | None = typer.Option(None, "--to"),
    depart: str | None = None,
    return_date: str | None = typer.Option(None, "--return"),
    adults: int | None = None,
    rooms: int | None = None,
    occupancy: list[int] = typer.Option([], "--occupancy", help="逐间填写入住人数，可重复"),
    bags_kg: list[int] = typer.Option([], "--bags-kg", help="逐位填写托运行李公斤数，可重复"),
    modes: list[str] = typer.Option([], "--mode", help="交通方式 flight 或 rail，可重复"),
    hard_budget: bool | None = typer.Option(None, "--hard-budget"),
    refundable_only: bool | None = typer.Option(None, "--refundable-only"),
    checkin: str | None = None,
    checkout: str | None = None,
    hotel_area: str | None = None,
    room_type: str | None = None,
    out_window: str | None = None,
    back_window: str | None = None,
    arrive_by: str | None = None,
    hotel_by: str | None = typer.Option(None, help="最晚到店时间，须含日期和时区"),
    budget: str | None = None,
    require_key: bool = typer.Option(False, "--require-key", help="飞猪查询必须使用本机个人凭据"),
    flight_km: int | None = typer.Option(None, help="单程直飞公里数，未填按长航段预留"),
    fund: str | None = typer.Option(None, help="每成人每航段民航发展基金，元"),
    short_fuel: str | None = typer.Option(None, help="不超过 800 公里燃油预留，元"),
    long_fuel: str | None = typer.Option(None, help="超过 800 公里燃油预留，元"),
    transfer_reserve: str | None = typer.Option(None, help="全团四段接驳预留总额，元"),
    mock: bool = False,
    offline: bool = False,
    no_llm: bool = typer.Option(False, "--no-llm"),
    open_report: bool = typer.Option(False, "--open"),
    output: Path | None = None,
    provider: list[str] = typer.Option(
        [],
        "--provider",
        help="按来源或单项启用，例如 fliggy、tuniu.flight、rollinggo.hotel、amap，可重复",
    ),
    cache_dir: Path = DEFAULT_CACHE,
    routes: Path | None = typer.Option(None, help="高德路线 JSON，仅显式启用高德后才发送坐标"),
):
    """生成离线决策报告。出发时窗使用当地 HH:MM-HH:MM，到达截止需带日期和时区。"""
    try:
        if mock and offline:
            raise ValueError("--mock 与 --offline 互斥")
        if budget is not None and parse_fen(budget) is None:
            raise ValueError("budget 应为非负人民币金额")
        enabled = set(provider)
        selected = channels(enabled)
        if require_key and ("fliggy" not in selected or offline or mock):
            raise ValueError("--require-key 仅适用于启用飞猪的在线查询")
        reserves = {}
        for name, value in (
            ("fund", fund),
            ("short_fuel", short_fuel),
            ("long_fuel", long_fuel),
            ("transfer_reserve", transfer_reserve),
        ):
            if value is not None:
                amount = parse_fen(value)
                if amount is None:
                    raise ValueError("预留应为非负人民币金额")
                reserves[name + "_fen"] = amount
        if output and output.suffix.lower() != ".html":
            raise ValueError("output 应为新的 .html 文件")
        if mock and input_file is None:
            input_file = Path(__file__).with_name("demo.json")
            if not input_file.exists():
                input_file = (
                    Path(__file__).resolve().parents[2] / "tests/fixtures/sha-ctu-weekend.json"
                )
        s = read_snapshot(
            input_file,
            dict(
                origin=origin,
                destination=destination,
                depart=depart,
                return_date=return_date,
                adults=adults,
                rooms=rooms,
                occupancy=occupancy or None,
                bags_kg=bags_kg or None,
                modes=modes or None,
                hard_budget=hard_budget,
                refundable_only=refundable_only,
                checkin=checkin,
                checkout=checkout,
                hotel_area=hotel_area,
                room_type=room_type,
                out_window=out_window,
                back_window=back_window,
                arrive_by=arrive_by,
                hotel_by=hotel_by,
                budget_fen=parse_fen(budget),
                flight_km=flight_km,
                **reserves,
            ),
            mock,
        )
        if "fliggy" in selected and not offline and s.query.depart <= datetime.now(CN).date():
            raise ValueError("飞猪在线查询需要未来去返日期")
        for path in extra_files:
            s = supplement(s, path)
        if s.demo and enabled:
            raise ValueError("演示样例不能与 provider 混用")
        if bool(routes) != ("amap" in enabled) or (offline and routes):
            raise ValueError("routes 和 --provider amap 必须同时指定且不能离线使用")
        if routes:
            from .providers.amap import validate_routes

            route_data = validate_routes(routes.read_bytes(), s)
    except ValidationError as exc:
        for err in exc.errors(include_input=False):
            typer.echo(f"{'.'.join(map(str, err['loc']))} · {err['msg']}", err=True)
        raise typer.Exit(2)
    except (KeyError, TypeError, OSError, AttributeError, UnicodeError):
        typer.echo("输入错误 · 请检查文件路径、编码和数据结构", err=True)
        raise typer.Exit(2)
    except ValueError as exc:
        typer.echo(f"输入错误 · {exc}", err=True)
        raise typer.Exit(2)
    typer.echo(
        f"v{s.schema_version} · {s.query.adults} 位成人 · {s.query.rooms} 间 · {s.query.nights} 晚 · 预算分 {s.query.budget_fen}"
    )
    from .pipeline import generate
    from .report import render

    try:
        target = output or DEFAULT_OUTPUT / datetime.now(CN).strftime("trip-%Y%m%d-%H%M%S-%f.html")
        if target.exists():
            raise FileExistsError
        payload = asyncio.run(
            generate(
                s,
                enabled=enabled,
                offline=offline,
                cache_dir=cache_dir,
                require_key=require_key,
                routes=route_data if routes else [],
            )
        )
        if payload is None:
            typer.echo("本机未检测到 FLYAI_API_KEY，调用 0 次，未使用体验模式。", err=True)
            raise typer.Exit(3)
        payload.has_local_offers = bool(s.transports or s.stays or s.bundles)
        html = render(payload)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="utf-8", newline="\n") as f:
            f.write(html)
    except typer.Exit:
        raise
    except FileExistsError:
        typer.echo("output 已存在，换一个文件名以保留旧报告", err=True)
        raise typer.Exit(1)
    except InvalidFlyAIKey as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1)
    except (OSError, ValueError, RuntimeError):
        typer.echo("报告生成失败，请检查输入与输出目录", err=True)
        raise typer.Exit(1)
    typer.echo(f"{len(payload.combinations)} 组 · {target}")
    for name, status in payload.provider_status.items():
        if name.startswith("fliggy."):
            count = status.calls if status.calls is not None else "未确认"
            typer.echo(f"{name} · {status.status} · 调用 {count}")
    if open_report:
        webbrowser.open(target.resolve().as_uri())
    if not (payload.transports or payload.stays or payload.bundles):
        typer.echo("无候选，已写出诊断报告", err=True)
        raise typer.Exit(3)
