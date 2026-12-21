"""1-row weekly walk-forward (6m) adaptive SL optimizer & exporter for Value Sweep."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import io
import os
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

import numpy as np
import polars as pl

from trading_lab.config import symbol_formats
from trading_lab.engine.indicators import FRVPCache
from trading_lab.engine.market_data import OHLCVSeries, dt_to_sec, sec_to_dt
from trading_lab.engine.optimizer import mondays_between
from trading_lab.engine.simulator import (
    BLOFIN_LIMIT_ORDER_FEE,
    BLOFIN_MARKET_ORDER_FEE,
    DAY_SEC,
    simulate_single_trade_fast,
)

if TYPE_CHECKING:
    from trading_lab.storage import MarketStore

VALUE_SWEEP_SL_GRID: tuple[float, ...] = (0.8, 1.0, 1.2, 1.5, 2.0, 2.5)
VALUE_SWEEP_SL_LOOKBACK_DAYS: int = 180
VALUE_SWEEP_SL_MIN_TRADES: int = 5
VALUE_SWEEP_DEFAULT_SL: float = 1.0


@dataclass(frozen=True)
class ValueSweepCandidate:
    """Strictly causal Value Sweep entry candidate."""

    entry_sec: int
    entry_dt: datetime
    side: str  # "LONG" | "SHORT"
    tp_pct: float
    va_width_pct: float


def compute_tp_pct_value(
    tp_mode: str,
    tp_fixed_pct: float,
    tp_va_mult: float,
    tp_min_pct: float,
    tp_max_pct: float,
    va_width_pct: float,
) -> float:
    """Compute TP% for Value Sweep from either 7D VA width (clamped) or fixed percentage."""
    if tp_mode == "va_width":
        raw = tp_va_mult * va_width_pct
        return round(max(tp_min_pct, min(tp_max_pct, raw)), 2)
    return round(tp_fixed_pct, 2)


def extract_value_sweep_candidates(
    ohlcv: OHLCVSeries,
    liquidations_df: pl.DataFrame,
    base_symbol: str = "BTC",
    min_liquidation_amount: float = 10_000.0,
    sides: tuple[str, ...] = ("LONG", "SHORT"),
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7),
    confirmation_candles: tuple[int, ...] = (1, 2),
    breakout_dist_pct: float = 0.4,
    max_wait_hours: int = 12,
    va_days: int = 7,
    va_pct: float = 0.90,
    slope_days: int = 3,
    tp_mode: str = "va_width",
    tp_fixed_pct: float = 3.0,
    tp_va_mult: float = 0.75,
    tp_min_pct: float = 2.0,
    tp_max_pct: float = 7.0,
    from_date: date | None = None,
    to_date: date | None = None,
) -> list[ValueSweepCandidate]:
    """Extract strictly causal Value Sweep trigger candidates without overlap filtering."""
    if ohlcv.empty or liquidations_df.is_empty():
        return []

    fmt = symbol_formats(base_symbol)
    liq_filtered = liquidations_df.filter(
        pl.col("symbol").str.to_uppercase().str.starts_with(fmt.liq_prefix)
    )
    if from_date is not None:
        liq_filtered = liq_filtered.filter(
            pl.col("dt") >= datetime.combine(from_date, datetime.min.time())
        )
    if to_date is not None:
        liq_filtered = liq_filtered.filter(
            pl.col("dt") < datetime.combine(to_date, datetime.min.time())
        )
    if liq_filtered.is_empty():
        return []

    agg = (
        liq_filtered.group_by(["dt", "side"])
        .agg(pl.col("amount").sum().alias("total_amount"))
        .filter(
            (pl.col("total_amount") >= min_liquidation_amount)
            & (pl.col("side").is_in(list(sides)))
            & (pl.col("dt").dt.weekday().is_in(list(weekdays)))
        )
        .sort(["dt", "side"])
    )
    if agg.is_empty():
        return []

    frvp_cache = FRVPCache.from_ohlcv(ohlcv, bin_pct=0.001)
    va_bars = va_days * 288
    slope_bars = slope_days * 288
    max_wait_sec = max_wait_hours * 3600
    up_mult = 1.0 + breakout_dist_pct / 100.0
    dn_mult = 1.0 - breakout_dist_pct / 100.0
    n_bars = len(ohlcv)
    allowed_conf = set(confirmation_candles)

    highs = ohlcv.high
    lows = ohlcv.low
    closes = ohlcv.close
    opens = ohlcv.open
    ts_arr = ohlcv.ts

    candidates: list[ValueSweepCandidate] = []
    for liq_dt, liq_side in zip(agg["dt"].to_list(), agg["side"].to_list()):
        liq_sec = dt_to_sec(liq_dt)
        liq_idx = ohlcv.find_index(liq_sec)
        if liq_idx < va_bars + slope_bars or liq_idx + 2 >= n_bars:
            continue

        is_long = liq_side == "LONG"
        liq_high = float(highs[liq_idx])
        liq_low = float(lows[liq_idx])

        c_lo, c_hi = ohlcv.slice_bounds(liq_sec + 300, liq_sec + 601)
        conf_idx = -1
        for offset, idx in enumerate(range(c_lo, c_hi), start=1):
            if offset not in allowed_conf:
                continue
            c_close = float(closes[idx])
            if is_long and c_close > liq_high:
                conf_idx = idx
                break
            if (not is_long) and c_close < liq_low:
                conf_idx = idx
                break
        if conf_idx < 0 or conf_idx + 2 >= n_bars:
            continue

        snap = frvp_cache.weekly_snapshot_at(
            end_idx=liq_idx,
            ref_price=float(closes[liq_idx]),
            va_bars=va_bars,
            slope_bars=slope_bars,
            va_pct=va_pct,
        )
        if snap is None or snap.slope is None:
            continue

        sw_low = float(np.min(lows[liq_idx : conf_idx + 1]))
        sw_high = float(np.max(highs[liq_idx : conf_idx + 1]))
        if is_long:
            if not (sw_low < snap.val and snap.slope > 0.0):
                continue
        else:
            if not (sw_high > snap.vah and snap.slope < 0.0):
                continue

        conf_c = float(closes[conf_idx])
        conf_sec = int(ts_arr[conf_idx])
        b_lo = conf_idx + 1
        _, b_hi = ohlcv.slice_bounds(conf_sec + 1, conf_sec + max_wait_sec + 1)
        if b_hi <= b_lo:
            continue

        fc = closes[b_lo:b_hi]
        up_t = conf_c * up_mult
        dn_t = conf_c * dn_mult
        hits = np.flatnonzero((fc > up_t) | (fc < dn_t))
        if hits.size == 0:
            continue

        rel = int(hits[0])
        trig_close = float(fc[rel])
        if not ((is_long and trig_close > up_t) or ((not is_long) and trig_close < dn_t)):
            continue

        entry_idx = b_lo + rel + 1
        if entry_idx >= n_bars:
            continue
        entry_sec = int(ts_arr[entry_idx])

        va_width_pct = snap.width_pct
        tp_pct = tp_fixed_pct
        if tp_mode == "va_width":
            entry_snap = frvp_cache.weekly_snapshot_at(
                end_idx=entry_idx,
                ref_price=float(opens[entry_idx]),
                va_bars=va_bars,
                slope_bars=0,
                va_pct=va_pct,
            )
            if entry_snap is None:
                continue
            va_width_pct = entry_snap.width_pct
            tp_pct = compute_tp_pct_value(
                tp_mode=tp_mode,
                tp_fixed_pct=tp_fixed_pct,
                tp_va_mult=tp_va_mult,
                tp_min_pct=tp_min_pct,
                tp_max_pct=tp_max_pct,
                va_width_pct=va_width_pct,
            )

        candidates.append(
            ValueSweepCandidate(
                entry_sec=entry_sec,
                entry_dt=sec_to_dt(entry_sec),
                side="LONG" if is_long else "SHORT",
                tp_pct=tp_pct,
                va_width_pct=va_width_pct,
            )
        )
    return candidates


def _empty_vs_sl_df() -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            "symbol": pl.String,
            "input_date": pl.Date,
            "sl": pl.Float64,
            "score_6m": pl.Float64,
            "trades_6m": pl.Int32,
            "win_rate_6m": pl.Float64,
            "lookback_days": pl.Int32,
            "min_liq": pl.Float64,
        }
    )


def compute_value_sweep_sl_walkforward(
    ohlcv: OHLCVSeries,
    liquidations_df: pl.DataFrame,
    base_symbol: str = "BTC",
    start_date: date | None = None,
    end_date: date | None = None,
    target_dates: Sequence[date] | None = None,
    min_liquidation_amount: float = 10_000.0,
    sides: tuple[str, ...] = ("LONG", "SHORT"),
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7),
    confirmation_candles: tuple[int, ...] = (1, 2),
    breakout_dist_pct: float = 0.4,
    max_wait_hours: int = 12,
    va_days: int = 7,
    va_pct: float = 0.90,
    slope_days: int = 3,
    tp_mode: str = "va_width",
    tp_fixed_pct: float = 3.0,
    tp_va_mult: float = 0.75,
    tp_min_pct: float = 2.0,
    tp_max_pct: float = 7.0,
    entry_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE,
    exit_sl_fee_rate: float = BLOFIN_MARKET_ORDER_FEE,
    exit_tp_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE,
    sl_slippage_pct: float = 0.02,
    max_hold_days: int = 14,
    no_overlap: bool = True,
    sl_grid: Sequence[float] = VALUE_SWEEP_SL_GRID,
    lookback_days: int = VALUE_SWEEP_SL_LOOKBACK_DAYS,
    min_trades: int = VALUE_SWEEP_SL_MIN_TRADES,
    default_sl: float = VALUE_SWEEP_DEFAULT_SL,
) -> pl.DataFrame:
    """Compute strictly causal 1-row-per-week Value Sweep SL schedule using 6m closed trades."""
    if target_dates is not None:
        dates = sorted(set(target_dates))
    else:
        if start_date is None or end_date is None:
            return _empty_vs_sl_df()
        dates = mondays_between(start_date, end_date)
    if not dates:
        return _empty_vs_sl_df()

    fmt = symbol_formats(base_symbol)
    cand_from = dates[0] - timedelta(days=lookback_days + 14)
    cand_to = dates[-1]
    candidates = extract_value_sweep_candidates(
        ohlcv=ohlcv,
        liquidations_df=liquidations_df,
        base_symbol=fmt.base,
        min_liquidation_amount=min_liquidation_amount,
        sides=sides,
        weekdays=weekdays,
        confirmation_candles=confirmation_candles,
        breakout_dist_pct=breakout_dist_pct,
        max_wait_hours=max_wait_hours,
        va_days=va_days,
        va_pct=va_pct,
        slope_days=slope_days,
        tp_mode=tp_mode,
        tp_fixed_pct=tp_fixed_pct,
        tp_va_mult=tp_va_mult,
        tp_min_pct=tp_min_pct,
        tp_max_pct=tp_max_pct,
        from_date=cand_from,
        to_date=cand_to,
    )

    hold_sec = max_hold_days * DAY_SEC
    per_sl_seq: dict[float, list[tuple[int, int, float]]] = {}
    for sl in sl_grid:
        seq: list[tuple[int, int, float]] = []
        last_long_exit = -1
        last_short_exit = -1
        for c in candidates:
            is_long = c.side == "LONG"
            if no_overlap:
                if is_long and c.entry_sec <= last_long_exit:
                    continue
                if (not is_long) and c.entry_sec <= last_short_exit:
                    continue
            tr = simulate_single_trade_fast(
                ohlcv=ohlcv,
                start_sec=c.entry_sec,
                end_sec=c.entry_sec + hold_sec,
                is_long=is_long,
                tp=c.tp_pct,
                sl=float(sl),
                capital_base=10_000.0,
                weight=1.0,
                percentage_per_trade=1.0,
                entry_fee_rate=entry_fee_rate,
                exit_sl_fee_rate=exit_sl_fee_rate,
                exit_tp_fee_rate=exit_tp_fee_rate,
                sl_slippage_pct=sl_slippage_pct,
            )
            if tr is None:
                continue
            seq.append((c.entry_sec, tr.exit_sec, tr.net_pnl / 100.0))
            if is_long:
                last_long_exit = tr.exit_sec
            else:
                last_short_exit = tr.exit_sec
        per_sl_seq[float(sl)] = seq

    rows: list[dict] = []
    for d in dates:
        till_sec = dt_to_sec(datetime(d.year, d.month, d.day))
        start_lb_sec = till_sec - lookback_days * DAY_SEC

        best_sl: float | None = None
        best_score = -1e18
        best_trades = 0
        best_wr = 0.0
        max_avail_trades = 0

        for sl_raw in sl_grid:
            sl = float(sl_raw)
            closed = [
                r
                for es, ex, r in per_sl_seq[sl]
                if start_lb_sec <= es < till_sec and ex < till_sec
            ]
            n_closed = len(closed)
            if n_closed > max_avail_trades:
                max_avail_trades = n_closed
            if n_closed < min_trades:
                continue
            sc = round(sum(closed), 2)
            wins = sum(1 for r in closed if r > 0.0)
            wr = round(wins / n_closed * 100.0, 2)
            if (
                best_sl is None
                or sc > best_score
                or (sc == best_score and abs(sl - default_sl) < abs(best_sl - default_sl))
            ):
                best_sl = sl
                best_score = sc
                best_trades = n_closed
                best_wr = wr

        if best_sl is None:
            rows.append(
                {
                    "symbol": fmt.pos_symbol,
                    "input_date": d,
                    "sl": float(default_sl),
                    "score_6m": 0.0,
                    "trades_6m": int(max_avail_trades),
                    "win_rate_6m": 0.0,
                    "lookback_days": int(lookback_days),
                    "min_liq": float(min_liquidation_amount),
                }
            )
        else:
            rows.append(
                {
                    "symbol": fmt.pos_symbol,
                    "input_date": d,
                    "sl": float(best_sl),
                    "score_6m": float(best_score),
                    "trades_6m": int(best_trades),
                    "win_rate_6m": float(best_wr),
                    "lookback_days": int(lookback_days),
                    "min_liq": float(min_liquidation_amount),
                }
            )

    return pl.DataFrame(
        rows,
        schema_overrides={
            "symbol": pl.String,
            "input_date": pl.Date,
            "sl": pl.Float64,
            "score_6m": pl.Float64,
            "trades_6m": pl.Int32,
            "win_rate_6m": pl.Float64,
            "lookback_days": pl.Int32,
            "min_liq": pl.Float64,
        },
    )


def compute_weekly_value_sweep_sl(
    store: MarketStore,
    till_date: date,
    base_symbol: str = "BTC",
    min_liq: float = 10_000.0,
    save_to_store: bool = True,
) -> pl.DataFrame:
    """Compute and optionally persist the 1-row weekly Value Sweep WF 6m SL."""
    fmt = symbol_formats(base_symbol)
    ohlcv = store.load_ohlcv_series(fmt.ohlcv_symbol, "5m")
    liq_df = store.load_liquidations_df(fmt.liq_prefix, "5min")
    df_row = compute_value_sweep_sl_walkforward(
        ohlcv=ohlcv,
        liquidations_df=liq_df,
        base_symbol=fmt.base,
        target_dates=[till_date],
        min_liquidation_amount=min_liq,
    )
    if save_to_store and not df_row.is_empty():
        store.upsert_value_sweep_sl_inputs(df_row)
    return df_row


def format_value_sweep_sl_csv(df_row: pl.DataFrame) -> str:
    """Format exact 1-row CSV string consumed by t-ray-dingbot for Value Sweep adaptive SL."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        ["input_date", "sl", "score_6m", "trades_6m", "win_rate_6m", "lookback_days", "min_liq"]
    )
    for row in df_row.sort("input_date").iter_rows(named=True):
        writer.writerow(
            [
                str(row["input_date"]),
                row["sl"],
                row["score_6m"],
                int(row["trades_6m"]),
                row["win_rate_6m"],
                int(row["lookback_days"]),
                row["min_liq"],
            ]
        )
    return buf.getvalue()


def export_value_sweep_sl_csv(
    df_row: pl.DataFrame,
    export_dir: Path,
    pos_symbol: str,
    till_date: date,
    keep_files: int = 1,
) -> Path:
    """Atomically write *-value_sweep-sl.csv and prune only older matching SL files."""
    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)

    filename = f"algorithm_input-{pos_symbol}-{till_date.isoformat()}-value_sweep-sl.csv"
    final_path = export_dir / filename
    tmp_path = export_dir / f".{filename}.tmp"

    content = format_value_sweep_sl_csv(df_row)
    with tmp_path.open("w", encoding="utf-8", newline="") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, final_path)

    if keep_files > 0:
        prefix = f"algorithm_input-{pos_symbol}-"
        suffix = "-value_sweep-sl.csv"
        matching = sorted(
            p
            for p in export_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix) and p.name.endswith(suffix)
        )
        if len(matching) > keep_files:
            for stale in matching[:-keep_files]:
                stale.unlink(missing_ok=True)

    return final_path
