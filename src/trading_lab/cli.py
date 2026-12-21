"""Unified Typer CLI for weekly production runs, ingestion, walk-forward, backtesting, and UI."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
import subprocess
import sys
import time
from typing import Optional
from zoneinfo import ZoneInfo

import typer
from rich.console import Console
from rich.table import Table

from trading_lab.config import load_settings, symbol_formats
from trading_lab.engine.backtest import (
    BacktestParams,
    ValueSweepParams,
    combine_backtest_results,
    run_algorithm_backtest,
    run_fixed_backtest,
    run_per_hour_analysis,
    run_value_sweep_backtest,
)
from trading_lab.engine.optimizer import (
    compute_weekly_input,
    export_lvl2_csv,
    format_lvl2_csv,
    run_walkforward,
)
from trading_lab.engine.signals import generate_positions
from trading_lab.engine.value_sweep_optimizer import (
    compute_value_sweep_sl_walkforward,
    compute_weekly_value_sweep_sl,
    export_value_sweep_sl_csv,
    format_value_sweep_sl_csv,
)
from trading_lab.ingest.binance_shadow import get_shadow_stats, run_shadow_logger
from trading_lab.ingest.liquidations import fetch_liquidations
from trading_lab.ingest.ohlcv import fetch_ohlcv
from trading_lab.notify import send_discord_messages
from trading_lab.storage import MarketStore

app = typer.Typer(
    name="trading-lab",
    help="Lightweight DuckDB + NumPy + Polars pipeline for t-ray-dingbot.",
    no_args_is_help=True,
)
console = Console()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def _now_local(tz_name: str) -> datetime:
    return datetime.now(ZoneInfo(tz_name)).replace(tzinfo=None)


def _run_ingest_and_signals(
    store: MarketStore,
    symbol: str,
    days: int,
    timeframe: str,
    tz_name: str,
    api_key: str,
    auto: bool = False,
) -> tuple[int, int, int]:
    fmt = symbol_formats(symbol)
    now_dt = _now_local(tz_name)
    end_dt = now_dt

    if auto:
        latest = store.get_latest_timestamps(fmt.ohlcv_symbol, fmt.liq_prefix)
        ohlcv_start = (
            latest["ohlcv"] - timedelta(hours=2)
            if latest["ohlcv"] is not None
            else now_dt - timedelta(days=days)
        )
        liq_start = (
            latest["liquidations"] - timedelta(hours=2)
            if latest["liquidations"] is not None
            else now_dt - timedelta(days=days)
        )
    else:
        ohlcv_start = (now_dt - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        liq_start = ohlcv_start

    async def _fetch_both():
        return await asyncio.gather(
            fetch_ohlcv(fmt.base, timeframe, ohlcv_start, end_dt, tz_name=tz_name),
            fetch_liquidations(fmt.base, "5min", liq_start, end_dt, api_key=api_key, tz_name=tz_name),
        )

    ohlcv_df, liq_df = asyncio.run(_fetch_both())
    n_ohlcv = store.upsert_ohlcv(ohlcv_df)
    n_liq = store.upsert_liquidations(liq_df)

    # Generate positions covering ingested window (buffer 2h for boundary liquidations)
    n_pos = 0
    if timeframe == "5m":
        ohlcv_series = store.load_ohlcv_series(fmt.ohlcv_symbol, "5m")
        sig_from = min(ohlcv_start, liq_start) - timedelta(hours=2)
        all_liq = store.load_liquidations_df(fmt.liq_prefix, "5min", from_dt=sig_from)
        pos_df = generate_positions(ohlcv_series, all_liq, base_symbol=fmt.base)
        n_pos = store.upsert_positions(pos_df)

    return n_ohlcv, n_liq, n_pos


@app.command("migrate-sqlite")
def migrate_sqlite(
    sqlite_path: Path = typer.Argument(Path("db.sqlite3"), help="Path to legacy Django db.sqlite3"),
) -> None:
    """Import OHLCV, liquidations, and positions from legacy SQLite into DuckDB."""
    settings = load_settings()
    t0 = time.perf_counter()
    with MarketStore(settings.duckdb_path) as store:
        counts = store.migrate_from_sqlite(sqlite_path)
    elapsed = time.perf_counter() - t0
    console.print(
        f"[green]Migrated {sqlite_path} -> {settings.duckdb_path} in {elapsed:.2f}s[/green]\n"
        f"  OHLCV: {counts['ohlcv']:,} | Liquidations: {counts['liquidations']:,} | Positions: {counts['positions']:,}"
    )


@app.command("ingest")
def ingest(
    symbol: str = typer.Option("BTC", help="Base trading symbol (e.g. BTC, ETH)"),
    days: int = typer.Option(7, help="Lookback days to fetch"),
    timeframe: str = typer.Option("5m", help="OHLCV timeframe"),
    auto: bool = typer.Option(False, help="Fetch from latest stored DB timestamp with 2h overlap"),
) -> None:
    """Concurrently fetch OHLCV (Binance) & liquidations (Coinalyze) and rebuild positions."""
    settings = load_settings()
    t0 = time.perf_counter()
    with MarketStore(settings.duckdb_path) as store:
        n_ohlcv, n_liq, n_pos = _run_ingest_and_signals(
            store=store,
            symbol=symbol,
            days=days,
            timeframe=timeframe,
            tz_name=settings.timezone,
            api_key=settings.coinalyze_secret_api_key,
            auto=auto,
        )
    elapsed = time.perf_counter() - t0
    console.print(
        f"[green]Ingest complete in {elapsed:.2f}s[/green] — "
        f"OHLCV: {n_ohlcv:,} | Liquidations: {n_liq:,} | Positions upserted: {n_pos:,}"
    )


@app.command("weekly")
def weekly(
    symbol: str = typer.Option("BTC", help="Base trading symbol"),
    days: int = typer.Option(7, help="Lookback days to ingest"),
    target_date: Optional[str] = typer.Option(None, "--date", help="Target date YYYY-MM-DD (default: today)"),
    skip_ingest: bool = typer.Option(False, help="Skip remote API ingestion"),
    keep_files: Optional[int] = typer.Option(None, help="Override KEEP_EXPORT_FILES (0 = keep all)"),
    no_discord: bool = typer.Option(False, help="Suppress Discord notification"),
    auto_catchup: bool = typer.Option(False, help="Ingest from latest DB timestamp instead of --days"),
    tp_on_wick: bool = typer.Option(False, help="Experimental: evaluate Lvl1 TP on high/low wick"),
) -> None:
    """Run the full weekly production pipeline and atomically export ONLY the bot's *-lvl2.csv."""
    settings = load_settings()
    fmt = symbol_formats(symbol)
    till_date = _parse_date(target_date) or _now_local(settings.timezone).date()
    effective_keep = settings.keep_export_files if keep_files is None else keep_files

    t0 = time.perf_counter()
    with MarketStore(settings.duckdb_path) as store:
        if not skip_ingest:
            n_ohlcv, n_liq, n_pos = _run_ingest_and_signals(
                store=store,
                symbol=fmt.base,
                days=days,
                timeframe="5m",
                tz_name=settings.timezone,
                api_key=settings.coinalyze_secret_api_key,
                auto=auto_catchup,
            )
            console.print(
                f"Ingested OHLCV={n_ohlcv:,}, Liquidations={n_liq:,}, Positions={n_pos:,}"
            )

        lvl2_df = compute_weekly_input(
            store=store,
            till_date=till_date,
            base_symbol=fmt.base,
            strategy_type="reversed",
            tp_on_wick=tp_on_wick,
        )
        vs_sl_df = compute_weekly_value_sweep_sl(
            store=store,
            till_date=till_date,
            base_symbol=fmt.base,
            min_liq=10_000.0,
            save_to_store=True,
        )

    out_path = export_lvl2_csv(
        df_lvl2=lvl2_df,
        export_dir=settings.algorithm_export_path,
        pos_symbol=fmt.pos_symbol,
        till_date=till_date,
        strategy_type="reversed",
        keep_files=effective_keep,
    )
    vs_out_path = export_value_sweep_sl_csv(
        df_row=vs_sl_df,
        export_dir=settings.algorithm_export_path,
        pos_symbol=fmt.pos_symbol,
        till_date=till_date,
        keep_files=effective_keep,
    )
    elapsed = time.perf_counter() - t0

    active_hours = lvl2_df.filter(lvl2_df["trade_lvl2"])["hour"].to_list()
    vs_row = vs_sl_df.row(0, named=True)
    console.print(
        f"[green]Exported {out_path} in {elapsed:.3f}s[/green] — "
        f"active hours ({len(active_hours)}): {active_hours}"
    )
    console.print(
        f"[green]Exported {vs_out_path}[/green] — "
        f"Value Sweep WF 6m SL: {vs_row['sl']}% "
        f"({vs_row['score_6m']:+.2f}R over {vs_row['trades_6m']} trades)"
    )

    if not no_discord and settings.use_discord:
        csv_text = format_lvl2_csv(lvl2_df)
        vs_csv_text = format_value_sweep_sl_csv(vs_sl_df)
        sent = send_discord_messages(
            settings,
            [
                f"Level 2 algorithm input for {fmt.pos_symbol} on {till_date} (reversed).",
                f"Saved as {out_path.name}",
                f"```\n{csv_text}```",
                f"Value Sweep WF 6m SL ({vs_out_path.name}): SL={vs_row['sl']}% "
                f"(score={vs_row['score_6m']:+.2f}R, trades={vs_row['trades_6m']})\n"
                f"```\n{vs_csv_text}```",
            ],
        )
        console.print("Discord notification sent." if sent else "Discord skipped (no webhook/token).")


@app.command("walkforward")
def walkforward(
    symbol: str = typer.Option("BTC", help="Base trading symbol"),
    from_date: str = typer.Option("2024-06-03", "--from", help="Start Monday YYYY-MM-DD"),
    to_date: Optional[str] = typer.Option(None, "--to", help="End date YYYY-MM-DD"),
    export_latest: bool = typer.Option(False, help="Export the latest generated week to ALGORITHM_EXPORT_PATH"),
    tp_on_wick: bool = typer.Option(False, help="Experimental: evaluate Lvl1 TP on high/low wick"),
) -> None:
    """Rebuild multi-year weekly Level 1 + Level 2 history into DuckDB in seconds."""
    settings = load_settings()
    fmt = symbol_formats(symbol)
    start_d = date.fromisoformat(from_date)
    end_d = _parse_date(to_date) or _now_local(settings.timezone).date()

    t0 = time.perf_counter()
    with MarketStore(settings.duckdb_path) as store:
        result = run_walkforward(
            store=store,
            start_date=start_d,
            end_date=end_d,
            base_symbol=fmt.base,
            strategy_type="reversed",
            tp_on_wick=tp_on_wick,
            save_to_store=True,
            seed_from_store=False,
        )
        ohlcv = store.load_ohlcv_series(fmt.ohlcv_symbol, "5m")
        liq_df = store.load_liquidations_df(fmt.liq_prefix, "5min")
        vs_start = max(start_d, date(2025, 5, 1)) if start_d < date(2025, 5, 1) and end_d >= date(2025, 5, 1) else start_d
        vs_sl_hist = compute_value_sweep_sl_walkforward(
            ohlcv=ohlcv,
            liquidations_df=liq_df,
            base_symbol=fmt.base,
            start_date=vs_start,
            end_date=end_d,
            min_liquidation_amount=10_000.0,
        )
        if not vs_sl_hist.is_empty():
            store.upsert_value_sweep_sl_inputs(vs_sl_hist)
    elapsed = time.perf_counter() - t0
    n_weeks = result["input_date"].n_unique() if not result.is_empty() else 0
    console.print(
        f"[green]Walk-forward complete in {elapsed:.3f}s[/green] — "
        f"{n_weeks} reversed weeks ({len(result):,} rows) + {len(vs_sl_hist)} Value Sweep SL weeks saved to {settings.duckdb_path}"
    )
    if export_latest and not result.is_empty():
        latest_d = result["input_date"].max()
        latest_df = result.filter(result["input_date"] == latest_d)
        out = export_lvl2_csv(
            df_lvl2=latest_df,
            export_dir=settings.algorithm_export_path,
            pos_symbol=fmt.pos_symbol,
            till_date=latest_d,
            strategy_type="reversed",
            keep_files=settings.keep_export_files,
        )
        console.print(f"Exported latest week: {out}")
    if export_latest and not vs_sl_hist.is_empty():
        latest_vs_d = vs_sl_hist["input_date"].max()
        latest_vs_df = vs_sl_hist.filter(vs_sl_hist["input_date"] == latest_vs_d)
        vs_out = export_value_sweep_sl_csv(
            df_row=latest_vs_df,
            export_dir=settings.algorithm_export_path,
            pos_symbol=fmt.pos_symbol,
            till_date=latest_vs_d,
            keep_files=settings.keep_export_files,
        )
        vs_r = latest_vs_df.row(0, named=True)
        console.print(
            f"Exported latest Value Sweep SL: {vs_out} "
            f"(SL={vs_r['sl']}%, score_6m={vs_r['score_6m']:+.2f}R, trades_6m={vs_r['trades_6m']})"
        )


@app.command("backtest")
def backtest(
    symbol: str = typer.Option("BTC", help="Base trading symbol"),
    mode: str = typer.Option("algorithm", help="Mode: algorithm | value-sweep | combined | fixed | per-hour"),
    from_date: Optional[str] = typer.Option(None, "--from", help="Start date YYYY-MM-DD"),
    to_date: Optional[str] = typer.Option(None, "--to", help="End date YYYY-MM-DD"),
    smooth: bool = typer.Option(True, "--smooth/--no-smooth", help="Apply 10% TP/SL smoothing"),
    compound: bool = typer.Option(True, "--compound/--no-compound", help="Compound capital"),
    no_overlap: bool = typer.Option(False, help="Skip overlapping trades on the same side"),
    risk_pct: float = typer.Option(1.0, help="Risk percentage per trade"),
    tp: float = typer.Option(4.0, help="TP % (fixed & per-hour modes)"),
    sl: float = typer.Option(1.0, help="SL % (fixed, value-sweep & per-hour modes)"),
    tp_mode: str = typer.Option("va_width", help="Value Sweep TP mode: va_width | fixed"),
    min_liq: float = typer.Option(2000.0, help="Minimum liquidation amount for reversed/algorithm ($)"),
    vs_min_liq: float = typer.Option(10000.0, help="Value Sweep minimum liquidation amount ($)"),
    vs_sl_mode: str = typer.Option("wf_6m", help="Value Sweep SL mode: wf_6m | fixed"),
) -> None:
    """Run a portfolio backtest or per-hour breakdown straight from DuckDB."""
    settings = load_settings()
    fmt = symbol_formats(symbol)
    start_d = _parse_date(from_date)
    if start_d is None and mode in ("value-sweep", "combined"):
        start_d = date(2025, 5, 1)
    end_d = _parse_date(to_date)

    t0 = time.perf_counter()
    with MarketStore(settings.duckdb_path, read_only=True) as store:
        ohlcv = store.load_ohlcv_series(fmt.ohlcv_symbol, "5m")
        positions_df = store.load_positions_df(fmt.pos_symbol, "5m", "reversed")
        algo_df = store.load_algorithm_inputs_df(fmt.pos_symbol, "reversed")
        liq_df = (
            store.load_liquidations_df(fmt.liq_prefix, "5min")
            if mode in ("value-sweep", "combined")
            else None
        )
        vs_sl_df = (
            store.load_value_sweep_sl_inputs_df(fmt.pos_symbol)
            if mode in ("value-sweep", "combined")
            else None
        )

    if mode == "per-hour":
        df = run_per_hour_analysis(
            ohlcv=ohlcv,
            positions_df=positions_df,
            tp=tp,
            sl=sl,
            base_symbol=fmt.base,
            start_date=start_d,
            end_date=end_d,
        )
        tbl = Table(title=f"Per-Hour Analysis ({fmt.pos_symbol}, TP={tp}%, SL={sl}%)")
        for col in df.columns:
            tbl.add_column(col, justify="right")
        for row in df.iter_rows():
            tbl.add_row(*[str(v) for v in row])
        console.print(tbl)
        return

    extra_note = ""
    use_cached_sl = (
        vs_sl_mode == "wf_6m"
        and vs_min_liq == 10000.0
        and tp_mode == "va_width"
    )
    if mode == "value-sweep":
        vs_params = ValueSweepParams(
            base_symbol=fmt.base,
            start_date=start_d,
            end_date=end_d,
            compound=compound,
            no_overlap=True,
            percentage_per_trade=risk_pct,
            min_liquidation_amount=vs_min_liq,
            sl_mode=vs_sl_mode,
            sl_pct=sl,
            tp_mode=tp_mode,
            tp_fixed_pct=tp if tp != 4.0 else 3.0,
        )
        result = run_value_sweep_backtest(
            ohlcv,
            liq_df,
            vs_params,
            sl_schedule_df=vs_sl_df if use_cached_sl else None,
        )
        extra_note = f" | sl_mode={vs_sl_mode} | tp_mode={tp_mode}"
    elif mode == "combined":
        rev_params = BacktestParams(
            base_symbol=fmt.base,
            start_date=start_d,
            end_date=end_d,
            smooth_out_setups=smooth,
            compound=compound,
            no_overlap=no_overlap,
            percentage_per_trade=risk_pct,
            min_liquidation_amount=min_liq,
        )
        vs_params = ValueSweepParams(
            base_symbol=fmt.base,
            start_date=start_d,
            end_date=end_d,
            compound=compound,
            no_overlap=True,
            percentage_per_trade=risk_pct,
            min_liquidation_amount=vs_min_liq,
            sl_mode=vs_sl_mode,
            sl_pct=sl,
            tp_mode=tp_mode,
            tp_fixed_pct=tp if tp != 4.0 else 3.0,
        )
        rev_res = run_algorithm_backtest(ohlcv, positions_df, algo_df, rev_params)
        vs_res = run_value_sweep_backtest(
            ohlcv,
            liq_df,
            vs_params,
            sl_schedule_df=vs_sl_df if use_cached_sl else None,
        )
        result, corr = combine_backtest_results(rev_res, vs_res)
        extra_note = f" | sl_mode={vs_sl_mode} | corr={corr:+.3f}"
    else:
        params = BacktestParams(
            base_symbol=fmt.base,
            start_date=start_d,
            end_date=end_d,
            smooth_out_setups=smooth,
            compound=compound,
            no_overlap=no_overlap,
            percentage_per_trade=risk_pct,
            fixed_tp=tp,
            fixed_sl=sl,
        )
        result = (
            run_algorithm_backtest(ohlcv, positions_df, algo_df, params)
            if mode == "algorithm"
            else run_fixed_backtest(ohlcv, positions_df, params)
        )
    elapsed = time.perf_counter() - t0
    m = result.metrics
    tbl = Table(title=f"Backtest ({mode} | {fmt.pos_symbol}{extra_note} | {elapsed * 1000:.0f}ms)")
    tbl.add_column("Metric", style="cyan")
    tbl.add_column("Value", justify="right")
    tbl.add_row("Initial Capital", f"${m.initial_capital:,.2f}")
    tbl.add_row("Final Capital", f"${m.final_capital:,.2f}")
    tbl.add_row("Total Return", f"{m.total_return_pct:+.2f}%")
    tbl.add_row("CAGR", f"{m.cagr_pct:+.2f}%")
    tbl.add_row("Max Drawdown", f"{m.max_drawdown_pct:.2f}% (${m.max_drawdown_usd:,.2f})")
    tbl.add_row("Sharpe Ratio", f"{m.sharpe_ratio:.2f}")
    tbl.add_row("Profit Factor", f"{m.profit_factor:.2f}")
    tbl.add_row("Trades (W / L)", f"{m.trades} ({m.wins} / {m.losses})")
    tbl.add_row("Win Rate", f"{m.win_rate_pct:.2f}%")
    tbl.add_row("Reward / Trade", f"{m.reward_per_trade_pct:+.2f}%")
    tbl.add_row("Avg Win / Loss", f"${m.avg_win:,.2f} / ${m.avg_loss:,.2f}")
    tbl.add_row("Streaks (W / L)", f"{m.longest_win_streak} / {m.longest_loss_streak}")
    tbl.add_row("Total Fees", f"${m.total_fees:,.2f}")
    console.print(tbl)


@app.command("status")
def status() -> None:
    """Show DuckDB database stats and current export directory contents."""
    settings = load_settings()
    if not settings.duckdb_path.exists():
        console.print(f"[yellow]No DuckDB file at {settings.duckdb_path}[/yellow]")
        raise typer.Exit(1)

    with MarketStore(settings.duckdb_path, read_only=True) as store:
        stats = store.get_stats()

    tbl = Table(title=f"DuckDB Status ({stats['db_path']} — {stats['db_size_mb']} MB)")
    tbl.add_column("Table", style="cyan")
    tbl.add_column("Rows", justify="right")
    tbl.add_column("Min")
    tbl.add_column("Max")
    tbl.add_row("ohlcv", f"{stats['ohlcv_total']:,}", str(stats["ohlcv_min"]), str(stats["ohlcv_max"]))
    tbl.add_row(
        "liquidations",
        f"{stats['liquidations_total']:,}",
        str(stats["liquidations_min"]),
        str(stats["liquidations_max"]),
    )
    tbl.add_row(
        "positions",
        f"{stats['positions_total']:,}",
        str(stats["positions_min"]),
        str(stats["positions_max"]),
    )
    tbl.add_row(
        "algorithm_inputs",
        f"{stats['algo_rows']:,} ({stats['algo_weeks']} wks)",
        str(stats["algo_min"]),
        str(stats["algo_max"]),
    )
    tbl.add_row(
        "value_sweep_sl_inputs",
        f"{stats['vs_sl_weeks']:,} wks",
        str(stats["vs_sl_min"]),
        str(stats["vs_sl_max"]),
    )
    console.print(tbl)

    shadow_stats = get_shadow_stats(settings.shadow_db_path)
    if shadow_stats is not None:
        stbl = Table(
            title=f"Binance Shadow Log ({shadow_stats['db_path']} — {shadow_stats['db_size_mb']} MB)"
        )
        stbl.add_column("Market", style="cyan")
        stbl.add_column("5m Buckets", justify="right")
        stbl.add_column("Orders", justify="right")
        stbl.add_column("Total USD", justify="right")
        stbl.add_column("Min")
        stbl.add_column("Max")
        for m in shadow_stats["markets"]:
            stbl.add_row(
                m["market_type"],
                f"{m['buckets']:,}",
                f"{m['orders']:,}",
                f"${m['total_usd']:,.0f}",
                str(m["min_dt"]),
                str(m["max_dt"]),
            )
        if not shadow_stats["markets"]:
            stbl.add_row("(empty)", "0", "0", "$0", "-", "-")
        console.print(stbl)

    exp_dir = settings.algorithm_export_path
    if exp_dir.exists():
        files = sorted(p.name for p in exp_dir.iterdir() if p.is_file())
        console.print(f"Export dir ({exp_dir}): {files}")
    else:
        console.print(f"Export dir ({exp_dir}): (not created yet)")


@app.command("shadow-log")
def shadow_log(
    symbols: str = typer.Option("BTC,ETH", help="Comma-separated base symbols (e.g. BTC,ETH)"),
    db: Optional[Path] = typer.Option(None, help="Override SHADOW_DB_PATH SQLite file"),
    flush_sec: float = typer.Option(30.0, help="SQLite batch flush interval in seconds"),
    duration_sec: float = typer.Option(0.0, help="Auto-stop after N seconds (0 = run forever)"),
) -> None:
    """Shadow-log live Binance USDT-M + COIN-M forceOrder liquidations to a separate SQLite DB."""
    settings = load_settings()
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    db_path = db or settings.shadow_db_path
    console.print(
        f"[cyan]Starting Binance shadow logger[/cyan] — symbols={sym_list}, "
        f"db={db_path}, flush={flush_sec:g}s"
    )
    summary = asyncio.run(
        run_shadow_logger(
            sqlite_path=db_path,
            symbols=sym_list,
            tz_name=settings.timezone,
            flush_interval_sec=flush_sec,
            duration_sec=duration_sec,
        )
    )
    console.print(
        f"[green]Shadow logger stopped cleanly[/green] — "
        f"events={summary['events_accepted']:,}, deduped={summary['events_deduped']:,}, "
        f"buckets_flushed={summary['buckets_flushed']:,}"
    )


@app.command("ui")
def ui(
    port: int = typer.Option(8501, help="Port for Streamlit backtesting dashboard"),
) -> None:
    """Launch the interactive Streamlit + Plotly backtesting UI."""
    try:
        import streamlit  # noqa: F401
    except ImportError:
        console.print(
            "[red]Streamlit UI dependencies are not installed.[/red] "
            "Install with: [bold]pip install -e '.[ui]'[/bold]"
        )
        raise typer.Exit(1)

    app_path = Path(__file__).resolve().parent / "web" / "app.py"
    subprocess.run(
        [sys.executable, "-m", "streamlit", "run", str(app_path), "--server.port", str(port)],
        check=True,
    )
