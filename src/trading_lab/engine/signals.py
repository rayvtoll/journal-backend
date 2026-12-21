"""Vectorized liquidation-to-position signal generator (RSI, ATR, confirmation, breakout)."""

from __future__ import annotations

from datetime import datetime
import numpy as np
import polars as pl

from trading_lab.config import symbol_formats
from trading_lab.engine.market_data import OHLCVSeries, dt_to_sec, sec_to_dt

FIVE_MIN_SEC = 300
SEVEN_DAYS_SEC = 7 * 86400
RSI_PERIOD = 14


def _compute_rsi_and_atr_at(
    ohlcv: OHLCVSeries,
    liq_idx: int,
    liq_sec: int,
    period: int = RSI_PERIOD,
) -> tuple[float, float]:
    """Match legacy create_positions.py RSI(14) and ATR(14 % of close) on [liq - 70m, liq]."""
    lo, _ = ohlcv.slice_bounds(liq_sec - 5 * 60 * period, liq_sec + 1)
    hi = liq_idx + 1
    n = hi - lo
    if n <= 0:
        return 50.0, 0.0

    closes = ohlcv.close[lo:hi]
    highs = ohlcv.high[lo:hi]
    lows = ohlcv.low[lo:hi]

    # Legacy RSI checks len(candles) > period (needs at least 15 candles for 14 diffs)
    if n <= period:
        rsi = 50.0
    else:
        diffs = closes[-period:] - closes[-period - 1 : -1]
        gains = float(np.sum(diffs[diffs > 0.0]))
        losses = float(-np.sum(diffs[diffs <= 0.0]))
        if losses == 0.0:
            rsi = 100.0
        else:
            rs = gains / losses
            rsi = round(100.0 - (100.0 / (1.0 + rs)), 2)

    if n < 2:
        atr = 0.0
    else:
        prev_c = closes[:-1]
        tr = np.maximum(
            highs[1:] - lows[1:],
            np.maximum(np.abs(highs[1:] - prev_c), np.abs(lows[1:] - prev_c)),
        )
        atr = float(np.mean(tr) / closes[-1] * 100.0)

    return rsi, atr


def generate_positions(
    ohlcv: OHLCVSeries,
    liquidations_df: pl.DataFrame,
    base_symbol: str = "BTC",
    confirmation_distance_pct: float = 0.4,
    min_liq_amount: float = 100.0,
    timeframe: str = "5m",
    from_dt: datetime | None = None,
    to_dt: datetime | None = None,
) -> pl.DataFrame:
    """Build reversed-strategy positions from aggregated Coinalyze liquidations and 5m OHLCV."""
    fmt = symbol_formats(base_symbol)
    schema = {
        "symbol": pl.String,
        "timeframe": pl.String,
        "strategy_type": pl.String,
        "liquidation_dt": pl.Datetime("us"),
        "start_dt": pl.Datetime("us"),
        "side": pl.String,
        "confirmation_candles": pl.Int32,
        "candles_before_entry": pl.Int32,
        "liquidation_amount": pl.Float64,
        "nr_of_liquidations": pl.Int32,
        "liquidation_rsi": pl.Float64,
        "liquidation_atr": pl.Float64,
    }
    if ohlcv.empty or liquidations_df.is_empty():
        return pl.DataFrame(schema=schema)

    filtered = liquidations_df.filter(
        pl.col("symbol").str.to_uppercase().str.starts_with(fmt.liq_prefix)
    )
    if from_dt is not None:
        filtered = filtered.filter(pl.col("dt") >= from_dt)
    if to_dt is not None:
        filtered = filtered.filter(pl.col("dt") <= to_dt)

    if filtered.is_empty():
        return pl.DataFrame(schema=schema)

    # Aggregate by (dt, side) — matches corrected per-side intent cleanly
    agg = (
        filtered.group_by(["dt", "side"])
        .agg(
            [
                pl.col("amount").sum().alias("total_amount"),
                pl.len().alias("total_nr"),
            ]
        )
        .filter(pl.col("total_amount") >= min_liq_amount)
        .sort(["dt", "side"])
    )
    if agg.is_empty():
        return pl.DataFrame(schema=schema)

    rows: list[tuple] = []
    up_mult = 1.0 + confirmation_distance_pct / 100.0
    dn_mult = 1.0 - confirmation_distance_pct / 100.0

    dts = agg["dt"].to_list()
    sides = agg["side"].to_list()
    amounts = agg["total_amount"].to_list()
    counts = agg["total_nr"].to_list()

    for liq_dt, liq_side, total_amt, total_nr in zip(dts, sides, amounts, counts):
        liq_sec = dt_to_sec(liq_dt)
        liq_idx = ohlcv.find_index(liq_sec)
        if liq_idx < 0:
            continue

        liq_high = float(ohlcv.high[liq_idx])
        liq_low = float(ohlcv.low[liq_idx])

        # Confirmation candles: the 2 candles after liquidation within [liq_ts + 5m, liq_ts + 10m]
        c_lo, c_hi = ohlcv.slice_bounds(liq_sec + FIVE_MIN_SEC, liq_sec + 2 * FIVE_MIN_SEC + 1)
        if c_hi <= c_lo:
            continue

        conf_idx = -1
        conf_candles = 0
        for offset, idx in enumerate(range(c_lo, c_hi), start=1):
            c_close = float(ohlcv.close[idx])
            if liq_side == "LONG" and c_close > liq_high:
                conf_idx = idx
                conf_candles = offset
                break
            if liq_side == "SHORT" and c_close < liq_low:
                conf_idx = idx
                conf_candles = offset
                break

        if conf_idx < 0:
            continue

        conf_sec = int(ohlcv.ts[conf_idx])
        conf_close = float(ohlcv.close[conf_idx])

        # Vectorized breakout scan on (conf_sec, conf_sec + 7 days]
        b_lo = conf_idx + 1
        _, b_hi = ohlcv.slice_bounds(conf_sec + 1, conf_sec + SEVEN_DAYS_SEC + 1)
        if b_hi <= b_lo:
            continue

        future_closes = ohlcv.close[b_lo:b_hi]
        up_thresh = conf_close * up_mult
        dn_thresh = conf_close * dn_mult
        hits = np.flatnonzero((future_closes > up_thresh) | (future_closes < dn_thresh))
        if hits.size == 0:
            continue

        rel = int(hits[0])
        trig_close = float(future_closes[rel])
        candles_before_entry = rel + 1
        trig_sec = int(ohlcv.ts[b_lo + rel])

        pos_side: str | None = None
        if trig_close > up_thresh and liq_side == "SHORT":
            pos_side = "LONG"
        elif trig_close < dn_thresh and liq_side == "LONG":
            pos_side = "SHORT"
        else:
            continue

        rsi, atr = _compute_rsi_and_atr_at(ohlcv, liq_idx, liq_sec)
        start_dt = sec_to_dt(trig_sec + FIVE_MIN_SEC)
        rows.append(
            (
                fmt.pos_symbol,
                timeframe,
                "reversed",
                liq_dt,
                start_dt,
                pos_side,
                conf_candles,
                candles_before_entry,
                float(total_amt),
                int(total_nr),
                rsi,
                atr,
            )
        )

    if not rows:
        return pl.DataFrame(schema=schema)

    return pl.DataFrame(
        rows,
        schema=schema,
        orient="row",
    )
