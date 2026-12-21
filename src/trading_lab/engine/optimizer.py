"""Vectorized Level 1 & Level 2 optimizer, walk-forward runner, and atomic CSV exporter."""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
import os
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import polars as pl

from trading_lab.config import symbol_formats
from trading_lab.engine.market_data import OHLCVSeries, date_to_sec, dt_to_sec
from trading_lab.engine.simulator import (
    BLOFIN_LIMIT_ORDER_FEE,
    BLOFIN_MARKET_ORDER_FEE,
    DAY_SEC,
    TP_SL_PAIRS_X10,
    precompute_lvl1_outcomes,
    simulate_single_trade_fast,
)
from trading_lab.storage import MarketStore

INITIAL_LVL2_CAPITAL = 100.0
MIN_LIQUIDATION_AMOUNT = 2000.0
MIN_LVL1_SCORE = 0.1


def _filter_positions_for_optimizer(
    positions_df: pl.DataFrame,
    pos_symbol: str,
    strategy_type: str = "reversed",
    min_liq_amount: float = MIN_LIQUIDATION_AMOUNT,
) -> pl.DataFrame:
    """Apply the exact shared optimizer position filter."""
    if positions_df.is_empty():
        return positions_df
    return (
        positions_df.filter(
            (pl.col("symbol") == pos_symbol)
            & (pl.col("strategy_type") == strategy_type)
            & (pl.col("timeframe") == "5m")
            & (pl.col("liquidation_amount") >= min_liq_amount)
            & (pl.col("confirmation_candles").is_in([1, 2]))
            & (
                pl.col("candles_before_entry").is_null()
                | (pl.col("candles_before_entry") != 1)
            )
            & (pl.col("liquidation_dt").dt.weekday().is_in([1, 2, 3, 4, 5]))  # Polars: 1=Mon..5=Fri
        )
        .unique(
            subset=["symbol", "timeframe", "strategy_type", "liquidation_dt", "start_dt", "side"],
            keep="first",
        )
        .sort("liquidation_dt")
    )


def _compute_lvl1_from_arrays(
    till_date: date,
    start_secs: np.ndarray,
    liq_secs: np.ndarray,
    liq_days_ordinal: np.ndarray,
    liq_hours: np.ndarray,
    outcomes: np.ndarray,
    exit_secs: np.ndarray,
    tp_sl_pairs_x10: Sequence[tuple[int, int]] = TP_SL_PAIRS_X10,
    min_score: float = MIN_LVL1_SCORE,
) -> tuple[list[dict[str, Any]], np.ndarray]:
    """Evaluate the 24x15 Level 1 matrix for `till_date` using precomputed outcomes.

    Returns:
        (rows_for_24_hours, score_matrix_24xK)
    """
    n_pairs = len(tp_sl_pairs_x10)
    score_matrix = np.zeros((24, n_pairs), dtype=np.float64)

    till_sec = date_to_sec(till_date)
    start_min_sec = till_sec - 180 * DAY_SEC
    till_ord = till_date.toordinal()

    # Exact legacy lvl1 filter: start >= till_date - 180d and start < till_date
    base_mask = (start_secs >= start_min_sec) & (start_secs < till_sec)
    # Outcome must have resolved strictly before `till_date` (matching datetime__lt=till_date)
    resolved_mask = exit_secs < till_sec

    in_6m = (till_ord - liq_days_ordinal) <= 180
    in_3m = (till_ord - liq_days_ordinal) <= 90

    rows: list[dict[str, Any]] = []
    for hour in range(24):
        h_mask = base_mask & (liq_hours == hour)
        if not np.any(h_mask):
            rows.append(
                {
                    "hour": hour,
                    "tp": None,
                    "sl": None,
                    "performance_lvl1": 0.0,
                    "trade_lvl1": False,
                    "trades": 0,
                }
            )
            continue

        h_out = outcomes[h_mask]           # [M, K]
        h_res = resolved_mask[h_mask]      # [M, K]
        h_6m = in_6m[h_mask][:, None]      # [M, 1]
        h_3m = in_3m[h_mask][:, None]      # [M, 1]

        wins_mat = (h_out == 1) & h_res
        loss_mat = (h_out == -1) & h_res

        w6 = np.sum(wins_mat & h_6m, axis=0)
        l6 = np.sum(loss_mat & h_6m, axis=0)
        w3 = np.sum(wins_mat & h_3m, axis=0)
        l3 = np.sum(loss_mat & h_3m, axis=0)
        trades_total = int(np.sum(wins_mat[:, -1]) + np.sum(loss_mat[:, -1]))

        best_score = -float("inf")
        best_tp: float | None = None
        best_sl: float | None = None

        for k, (tpx10, slx10) in enumerate(tp_sl_pairs_x10):
            tp = tpx10 / 10.0
            sl = slx10 / 10.0
            six_r = round(
                (tp / sl * int(w6[k]))
                - (int(w6[k]) * (0.04 / sl))
                - int(l6[k])
                - (int(l6[k]) * (0.1 / sl)),
                2,
            )
            three_r = round(
                (tp / sl * int(w3[k]))
                - (int(w3[k]) * (0.04 / sl))
                - int(l3[k])
                - (int(l3[k]) * (0.1 / sl)),
                2,
            )
            score = round(((six_r / 2.0) + three_r) / 2.0, 2)
            score_matrix[hour, k] = score
            if score > best_score:
                best_score = score
                best_tp = tp
                best_sl = sl

        perf = round(best_score, 2)
        trade = perf >= min_score
        rows.append(
            {
                "hour": hour,
                "tp": best_tp if trade else None,
                "sl": best_sl if trade else None,
                "performance_lvl1": perf,
                "trade_lvl1": bool(trade),
                "trades": trades_total,
            }
        )

    return rows, score_matrix


def compute_lvl1_grid(
    ohlcv: OHLCVSeries,
    positions_df: pl.DataFrame,
    till_date: date,
    base_symbol: str = "BTC",
    strategy_type: str = "reversed",
    tp_sl_pairs_x10: Sequence[tuple[int, int]] = TP_SL_PAIRS_X10,
    tp_on_wick: bool = False,
) -> tuple[pl.DataFrame, np.ndarray]:
    """Compute Level 1 optimal (TP, SL) per hour and return (24-row DataFrame, 24xK score matrix)."""
    fmt = symbol_formats(base_symbol)
    filtered = _filter_positions_for_optimizer(positions_df, fmt.pos_symbol, strategy_type)
    till_dt = datetime(till_date.year, till_date.month, till_date.day)
    min_start = till_dt - timedelta(days=180)
    filtered = filtered.filter(
        (pl.col("start_dt") >= min_start) & (pl.col("start_dt") < till_dt)
    )

    if filtered.is_empty():
        empty_rows = [
            {
                "hour": h,
                "tp": None,
                "sl": None,
                "performance_lvl1": 0.0,
                "trade_lvl1": False,
                "trades": 0,
            }
            for h in range(24)
        ]
        return pl.DataFrame(empty_rows), np.zeros((24, len(tp_sl_pairs_x10)), dtype=np.float64)

    start_dts = filtered["start_dt"].to_list()
    liq_dts = filtered["liquidation_dt"].to_list()
    sides = filtered["side"].to_list()

    start_secs = np.array([dt_to_sec(dt) for dt in start_dts], dtype=np.int64)
    liq_secs = np.array([dt_to_sec(dt) for dt in liq_dts], dtype=np.int64)
    liq_ords = np.array([dt.date().toordinal() for dt in liq_dts], dtype=np.int32)
    liq_hours = np.array([dt.hour for dt in liq_dts], dtype=np.int8)
    is_long = np.array([s == "LONG" for s in sides], dtype=bool)

    outcomes, exit_secs = precompute_lvl1_outcomes(
        ohlcv=ohlcv,
        start_secs=start_secs,
        is_long=is_long,
        tp_sl_pairs_x10=tp_sl_pairs_x10,
        max_hold_days=14,
        tp_on_wick=tp_on_wick,
    )
    rows, matrix = _compute_lvl1_from_arrays(
        till_date=till_date,
        start_secs=start_secs,
        liq_secs=liq_secs,
        liq_days_ordinal=liq_ords,
        liq_hours=liq_hours,
        outcomes=outcomes,
        exit_secs=exit_secs,
        tp_sl_pairs_x10=tp_sl_pairs_x10,
    )
    return pl.DataFrame(rows), matrix


def _lookup_lvl1_row(
    lvl1_lookup: dict[date, dict[int, tuple[bool, float, float | None, float | None]]],
    liq_date: date,
    hour: int,
) -> tuple[bool, float, float | None, float | None] | None:
    """Match legacy lookup: exact liquidation date first, then Monday of that week."""
    day_map = lvl1_lookup.get(liq_date)
    if day_map is None:
        monday = liq_date - timedelta(days=liq_date.weekday())
        day_map = lvl1_lookup.get(monday)
    if day_map is None:
        return None
    return day_map.get(hour)


def compute_lvl2_for_date(
    ohlcv: OHLCVSeries,
    filtered_positions_df: pl.DataFrame,
    lvl1_rows: list[dict[str, Any]],
    lvl1_lookup: dict[date, dict[int, tuple[bool, float, float | None, float | None]]],
    till_date: date,
    base_symbol: str = "BTC",
    strategy_type: str = "reversed",
    initial_capital: float = INITIAL_LVL2_CAPITAL,
    legacy_long_tp_fee_on_entry: bool = True,
) -> pl.DataFrame:
    """Compute the exact 24-row Level 2 output for `till_date` using in-memory lvl1 lookup."""
    fmt = symbol_formats(base_symbol)
    till_dt = datetime(till_date.year, till_date.month, till_date.day)
    till_sec = date_to_sec(till_date)
    min_liq_dt = till_dt - timedelta(days=90)

    # Exact legacy lvl2 filter:
    # liquidation_datetime__date__lt=till_date, liquidation_datetime__gte=till_date - 90d
    window_df = filtered_positions_df.filter(
        (pl.col("liquidation_dt") < till_dt) & (pl.col("liquidation_dt") >= min_liq_dt)
    ).sort("liquidation_dt")

    # Bucket positions by hour in one pass
    buckets: list[list[tuple[datetime, datetime, bool]]] = [[] for _ in range(24)]
    if not window_df.is_empty():
        for liq_dt, start_dt, side in zip(
            window_df["liquidation_dt"].to_list(),
            window_df["start_dt"].to_list(),
            window_df["side"].to_list(),
        ):
            buckets[liq_dt.hour].append((liq_dt, start_dt, side == "LONG"))

    output_rows: list[dict[str, Any]] = []
    for row in lvl1_rows:
        hour = int(row["hour"])
        total_returns = initial_capital

        for liq_dt, start_dt, is_long in buckets[hour]:
            ref = _lookup_lvl1_row(lvl1_lookup, liq_dt.date(), hour)
            if ref is None:
                continue
            trade_flag, perf_lvl1, tp, sl = ref
            if not trade_flag or tp is None or sl is None:
                continue

            # Legacy: start.replace(second=0, microsecond=0), end = min(start.date() + 28d, till_date)
            clean_start = start_dt.replace(second=0, microsecond=0)
            start_sec = dt_to_sec(clean_start)
            end_sec = min(date_to_sec(clean_start.date() + timedelta(days=28)), till_sec)
            weight = min(perf_lvl1 / 10.0, 1.0)

            trade = simulate_single_trade_fast(
                ohlcv=ohlcv,
                start_sec=start_sec,
                end_sec=end_sec,
                is_long=is_long,
                tp=tp,
                sl=sl,
                capital_base=total_returns,
                weight=weight,
                percentage_per_trade=1.0,
                entry_fee_rate=BLOFIN_LIMIT_ORDER_FEE,
                exit_sl_fee_rate=BLOFIN_MARKET_ORDER_FEE,
                exit_tp_fee_rate=BLOFIN_LIMIT_ORDER_FEE,
                sl_slippage_pct=0.0,
                legacy_long_tp_fee_on_entry=legacy_long_tp_fee_on_entry,
            )
            if trade is None:
                continue
            if trade.exit_reason in ("SL", "TP"):
                total_returns += trade.net_pnl

        perf_lvl2 = round(total_returns - initial_capital, 2)
        trade_lvl2 = bool(row["trade_lvl1"] and perf_lvl2 > 0)
        output_rows.append(
            {
                "symbol": fmt.pos_symbol,
                "strategy_type": strategy_type,
                "input_date": till_date,
                "hour": hour,
                "tp": row["tp"],
                "sl": row["sl"],
                "performance_lvl1": row["performance_lvl1"],
                "trade_lvl1": bool(row["trade_lvl1"]),
                "performance_lvl2": perf_lvl2,
                "trade_lvl2": trade_lvl2,
                "trades": int(row["trades"]),
            }
        )

    return pl.DataFrame(
        output_rows,
        schema_overrides={
            "input_date": pl.Date,
            "hour": pl.Int8,
            "tp": pl.Float64,
            "sl": pl.Float64,
            "performance_lvl1": pl.Float64,
            "trade_lvl1": pl.Boolean,
            "performance_lvl2": pl.Float64,
            "trade_lvl2": pl.Boolean,
            "trades": pl.Int32,
        },
    )


def mondays_between(start_date: date, end_date: date) -> list[date]:
    """Return every Monday date with start_date <= monday <= end_date."""
    days_ahead = (0 - start_date.weekday()) % 7
    current = start_date + timedelta(days=days_ahead)
    out: list[date] = []
    while current <= end_date:
        out.append(current)
        current += timedelta(days=7)
    return out


def _lvl1_rows_to_map(
    rows: list[dict[str, Any]],
) -> dict[int, tuple[bool, float, float | None, float | None]]:
    return {
        int(r["hour"]): (
            bool(r["trade_lvl1"]),
            float(r["performance_lvl1"]),
            float(r["tp"]) if r["tp"] is not None else None,
            float(r["sl"]) if r["sl"] is not None else None,
        )
        for r in rows
    }


def _load_lvl1_lookup_from_store(
    store: MarketStore,
    pos_symbol: str,
    strategy_type: str,
    from_date: date,
    to_date: date,
) -> dict[date, dict[int, tuple[bool, float, float | None, float | None]]]:
    existing = store.load_algorithm_inputs_df(
        pos_symbol=pos_symbol,
        strategy_type=strategy_type,
        from_date=from_date,
        to_date=to_date,
    )
    lookup: dict[date, dict[int, tuple[bool, float, float | None, float | None]]] = {}
    if existing.is_empty():
        return lookup
    for d, h, t1, p1, tp, sl in zip(
        existing["input_date"].to_list(),
        existing["hour"].to_list(),
        existing["trade_lvl1"].to_list(),
        existing["performance_lvl1"].to_list(),
        existing["tp"].to_list(),
        existing["sl"].to_list(),
    ):
        lookup.setdefault(d, {})[int(h)] = (bool(t1), float(p1), tp, sl)
    return lookup


def run_walkforward(
    store: MarketStore,
    start_date: date,
    end_date: date,
    base_symbol: str = "BTC",
    strategy_type: str = "reversed",
    tp_on_wick: bool = False,
    save_to_store: bool = True,
    target_dates: Sequence[date] | None = None,
    seed_from_store: bool = True,
) -> pl.DataFrame:
    """Compute Level 1 + Level 2 across all Mondays in [start_date, end_date] in one fast pass."""
    fmt = symbol_formats(base_symbol)
    ohlcv = store.load_ohlcv_series(fmt.ohlcv_symbol, "5m")
    raw_positions = store.load_positions_df(
        pos_symbol=fmt.pos_symbol,
        timeframe="5m",
        strategy_type=strategy_type,
    )
    filtered = _filter_positions_for_optimizer(raw_positions, fmt.pos_symbol, strategy_type)

    dates = sorted(target_dates) if target_dates is not None else mondays_between(start_date, end_date)
    if not dates:
        return pl.DataFrame()

    # Load prior lvl1 lookback if only running a subset (e.g. single weekly run)
    lvl1_lookup: dict[date, dict[int, tuple[bool, float, float | None, float | None]]] = {}
    if seed_from_store:
        lvl1_lookup = _load_lvl1_lookup_from_store(
            store,
            pos_symbol=fmt.pos_symbol,
            strategy_type=strategy_type,
            from_date=dates[0] - timedelta(days=105),
            to_date=dates[-1],
        )

    # Precompute lvl1 outcomes ONCE for all positions needed in [min_date - 180d, max_date]
    min_start_dt = datetime.combine(dates[0] - timedelta(days=180), datetime.min.time())
    max_start_dt = datetime.combine(dates[-1], datetime.min.time())
    pre_df = filtered.filter(
        (pl.col("start_dt") >= min_start_dt) & (pl.col("start_dt") < max_start_dt)
    )

    if pre_df.is_empty():
        start_secs = np.empty(0, dtype=np.int64)
        liq_secs = np.empty(0, dtype=np.int64)
        liq_ords = np.empty(0, dtype=np.int32)
        liq_hours = np.empty(0, dtype=np.int8)
        outcomes = np.empty((0, len(TP_SL_PAIRS_X10)), dtype=np.int8)
        exit_secs = np.empty((0, len(TP_SL_PAIRS_X10)), dtype=np.int64)
    else:
        start_dts = pre_df["start_dt"].to_list()
        liq_dts = pre_df["liquidation_dt"].to_list()
        sides = pre_df["side"].to_list()

        start_secs = np.array([dt_to_sec(dt) for dt in start_dts], dtype=np.int64)
        liq_secs = np.array([dt_to_sec(dt) for dt in liq_dts], dtype=np.int64)
        liq_ords = np.array([dt.date().toordinal() for dt in liq_dts], dtype=np.int32)
        liq_hours = np.array([dt.hour for dt in liq_dts], dtype=np.int8)
        is_long = np.array([s == "LONG" for s in sides], dtype=bool)

        outcomes, exit_secs = precompute_lvl1_outcomes(
            ohlcv=ohlcv,
            start_secs=start_secs,
            is_long=is_long,
            tp_sl_pairs_x10=TP_SL_PAIRS_X10,
            max_hold_days=14,
            tp_on_wick=tp_on_wick,
        )

    frames: list[pl.DataFrame] = []
    for d in dates:
        lvl1_rows, _ = _compute_lvl1_from_arrays(
            till_date=d,
            start_secs=start_secs,
            liq_secs=liq_secs,
            liq_days_ordinal=liq_ords,
            liq_hours=liq_hours,
            outcomes=outcomes,
            exit_secs=exit_secs,
            tp_sl_pairs_x10=TP_SL_PAIRS_X10,
        )
        lvl1_lookup[d] = _lvl1_rows_to_map(lvl1_rows)
        lvl2_df = compute_lvl2_for_date(
            ohlcv=ohlcv,
            filtered_positions_df=filtered,
            lvl1_rows=lvl1_rows,
            lvl1_lookup=lvl1_lookup,
            till_date=d,
            base_symbol=base_symbol,
            strategy_type=strategy_type,
        )
        frames.append(lvl2_df)

    result = pl.concat(frames, how="vertical")
    if save_to_store and not result.is_empty():
        store.upsert_algorithm_inputs(result)
    return result


def compute_weekly_input(
    store: MarketStore,
    till_date: date,
    base_symbol: str = "BTC",
    strategy_type: str = "reversed",
    tp_on_wick: bool = False,
) -> pl.DataFrame:
    """Compute Level 2 input for `till_date`, self-healing any missing Mondays in the past 98 days."""
    fmt = symbol_formats(base_symbol)
    lookback_start = till_date - timedelta(days=98)
    lookback_mondays = mondays_between(lookback_start, till_date)

    existing = _load_lvl1_lookup_from_store(
        store,
        pos_symbol=fmt.pos_symbol,
        strategy_type=strategy_type,
        from_date=lookback_start,
        to_date=till_date,
    )
    missing = [m for m in lookback_mondays if m not in existing or len(existing[m]) < 24]
    dates_to_run = sorted(set(missing + [till_date]))

    result = run_walkforward(
        store=store,
        start_date=dates_to_run[0],
        end_date=dates_to_run[-1],
        base_symbol=base_symbol,
        strategy_type=strategy_type,
        tp_on_wick=tp_on_wick,
        save_to_store=True,
        target_dates=dates_to_run,
        seed_from_store=True,
    )
    return result.filter(pl.col("input_date") == till_date).sort("hour")


def format_lvl2_csv(df_lvl2: pl.DataFrame) -> str:
    """Format exact CSV string matching t-ray-dingbot's required schema."""
    import io

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        ["hour", "tp", "sl", "performance_lvl1", "trade_lvl1", "performance_lvl2", "trade_lvl2"]
    )
    sorted_df = df_lvl2.sort("hour")
    for row in sorted_df.iter_rows(named=True):
        trade_lvl1 = bool(row["trade_lvl1"])
        tp = "" if (not trade_lvl1 or row["tp"] is None) else row["tp"]
        sl = "" if (not trade_lvl1 or row["sl"] is None) else row["sl"]
        writer.writerow(
            [
                int(row["hour"]),
                tp,
                sl,
                row["performance_lvl1"],
                "True" if trade_lvl1 else "False",
                row["performance_lvl2"],
                "True" if bool(row["trade_lvl2"]) else "False",
            ]
        )
    return buf.getvalue()


def export_lvl2_csv(
    df_lvl2: pl.DataFrame,
    export_dir: Path,
    pos_symbol: str,
    till_date: date,
    strategy_type: str = "reversed",
    keep_files: int = 1,
) -> Path:
    """Atomically write ONLY the bot-required *-lvl2.csv and optionally prune older matching files."""
    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)

    filename = f"algorithm_input-{pos_symbol}-{till_date.isoformat()}-{strategy_type}-lvl2.csv"
    final_path = export_dir / filename
    tmp_path = export_dir / f".{filename}.tmp"

    content = format_lvl2_csv(df_lvl2)
    with tmp_path.open("w", encoding="utf-8", newline="") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, final_path)

    if keep_files > 0:
        prefix = f"algorithm_input-{pos_symbol}-"
        suffix = f"-{strategy_type}-lvl2.csv"
        matching = sorted(
            p
            for p in export_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix) and p.name.endswith(suffix)
        )
        if len(matching) > keep_files:
            for stale in matching[:-keep_files]:
                stale.unlink(missing_ok=True)

    return final_path
