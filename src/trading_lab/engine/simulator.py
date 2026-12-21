"""Single-source-of-truth vectorized & detailed trade simulator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

import numpy as np

from trading_lab.engine.market_data import OHLCVSeries, sec_to_dt

# Exact 15 (TP * 10, SL * 10) pairs used by auto_journaling
TP_SL_PAIRS_X10: tuple[tuple[int, int], ...] = (
    # 5R pairs
    (30, 6),
    (40, 8),
    (50, 10),
    (60, 12),
    (70, 14),
    # 4R pairs
    (24, 6),
    (32, 8),
    (40, 10),
    (48, 12),
    (56, 14),
    # 3R pairs
    (18, 6),
    (24, 8),
    (30, 10),
    (36, 12),
    (42, 14),
)

BLOFIN_MARKET_ORDER_FEE = 0.06 / 100  # 0.06% taker
BLOFIN_LIMIT_ORDER_FEE = 0.02 / 100   # 0.02% maker
INT64_MAX = np.iinfo(np.int64).max
DAY_SEC = 86400


@dataclass(frozen=True)
class SimulatedTrade:
    """Result of simulating a single position."""

    entry_sec: int
    exit_sec: int
    entry_price: float
    exit_price: float
    amount: float
    side: str
    tp: float
    sl: float
    gross_pnl: float
    fees: float
    net_pnl: float
    exit_reason: str  # "TP" | "SL" | "TRAILING_SL" | "OPEN"

    @property
    def entry_dt(self) -> datetime:
        return sec_to_dt(self.entry_sec)

    @property
    def exit_dt(self) -> datetime:
        return sec_to_dt(self.exit_sec)


def calc_entry_price(raw_open: float, is_long: bool) -> float:
    """Apply legacy 0.01% maker offset and round to 1 decimal place."""
    return round(raw_open * (0.9999 if is_long else 1.0001), 1)


def precompute_lvl1_outcomes(
    ohlcv: OHLCVSeries,
    start_secs: np.ndarray,
    is_long: np.ndarray,
    tp_sl_pairs_x10: Sequence[tuple[int, int]] = TP_SL_PAIRS_X10,
    max_hold_days: int = 14,
    tp_on_wick: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Precompute (outcome, exit_sec) for every (position, TP/SL pair) in a single pass.

    Returns:
        outcomes: int8 array [N, K], where 1=WIN, -1=LOSS, 0=UNRESOLVED
        exit_secs: int64 array [N, K], timestamp of the candle closing the trade (INT64_MAX if none)
    """
    n_pos = int(start_secs.shape[0])
    n_pairs = len(tp_sl_pairs_x10)
    outcomes = np.zeros((n_pos, n_pairs), dtype=np.int8)
    exit_secs = np.full((n_pos, n_pairs), INT64_MAX, dtype=np.int64)

    if n_pos == 0 or ohlcv.empty:
        return outcomes, exit_secs

    tps = np.array([tp / 1000.0 for tp, _ in tp_sl_pairs_x10], dtype=np.float64)
    sls = np.array([sl / 1000.0 for _, sl in tp_sl_pairs_x10], dtype=np.float64)
    hold_sec = max_hold_days * DAY_SEC

    # Vectorized binary search for all start/end indices at once
    los = np.searchsorted(ohlcv.ts, start_secs, side="left")
    his = np.searchsorted(ohlcv.ts, start_secs + hold_sec, side="left")

    ts_arr = ohlcv.ts
    open_arr = ohlcv.open
    high_arr = ohlcv.high
    low_arr = ohlcv.low
    close_arr = ohlcv.close

    for i in range(n_pos):
        lo = int(los[i])
        hi = int(his[i])
        if hi <= lo:
            continue

        long_flag = bool(is_long[i])
        entry = calc_entry_price(float(open_arr[lo]), long_flag)
        window_ts = ts_arr[lo:hi]
        window_high = high_arr[lo:hi]
        window_low = low_arr[lo:hi]
        window_close = close_arr[lo:hi]
        window_len = hi - lo

        for k in range(n_pairs):
            tp_frac = float(tps[k])
            sl_frac = float(sls[k])
            if long_flag:
                sl_px = entry - entry * sl_frac
                tp_px = entry + entry * tp_frac
                sl_hits = np.flatnonzero(window_low <= sl_px)
                tp_hits = np.flatnonzero(
                    (window_high if tp_on_wick else window_close) >= tp_px
                )
            else:
                sl_px = entry + entry * sl_frac
                tp_px = entry - entry * tp_frac
                sl_hits = np.flatnonzero(window_high >= sl_px)
                tp_hits = np.flatnonzero(
                    (window_low if tp_on_wick else window_close) <= tp_px
                )

            i_sl = int(sl_hits[0]) if sl_hits.size else window_len
            i_tp = int(tp_hits[0]) if tp_hits.size else window_len

            if i_sl == window_len and i_tp == window_len:
                continue
            # SL checked before TP on the same candle (exact legacy precedence)
            if i_sl <= i_tp:
                outcomes[i, k] = -1
                exit_secs[i, k] = window_ts[i_sl]
            else:
                outcomes[i, k] = 1
                exit_secs[i, k] = window_ts[i_tp]

    return outcomes, exit_secs


def simulate_single_trade_fast(
    ohlcv: OHLCVSeries,
    start_sec: int,
    end_sec: int,
    is_long: bool,
    tp: float,
    sl: float,
    capital_base: float,
    weight: float = 1.0,
    percentage_per_trade: float = 1.0,
    entry_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE,
    exit_sl_fee_rate: float = BLOFIN_MARKET_ORDER_FEE,
    exit_tp_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE,
    sl_slippage_pct: float = 0.0,
    legacy_long_tp_fee_on_entry: bool = False,
) -> SimulatedTrade | None:
    """Vectorized fast-path simulator for standard fixed TP/SL trades."""
    lo, hi = ohlcv.slice_bounds(start_sec, end_sec)
    if hi <= lo:
        return None

    entry_price = calc_entry_price(float(ohlcv.open[lo]), is_long)
    amount = round(capital_base / sl / entry_price * percentage_per_trade * weight, 4)
    open_fee = amount * entry_price * entry_fee_rate

    window_ts = ohlcv.ts[lo:hi]
    window_high = ohlcv.high[lo:hi]
    window_low = ohlcv.low[lo:hi]
    window_len = hi - lo

    if is_long:
        sl_trigger = entry_price - (entry_price * sl / 100.0)
        tp_trigger = entry_price + (entry_price * tp / 100.0)
        sl_hits = np.flatnonzero(window_low <= sl_trigger)
        tp_hits = np.flatnonzero(window_high >= tp_trigger)
    else:
        sl_trigger = entry_price + (entry_price * sl / 100.0)
        tp_trigger = entry_price - (entry_price * tp / 100.0)
        sl_hits = np.flatnonzero(window_high >= sl_trigger)
        tp_hits = np.flatnonzero(window_low <= tp_trigger)

    i_sl = int(sl_hits[0]) if sl_hits.size else window_len
    i_tp = int(tp_hits[0]) if tp_hits.size else window_len

    if i_sl == window_len and i_tp == window_len:
        # Unresolved inside window (matches legacy: opening fee only, no close)
        return SimulatedTrade(
            entry_sec=int(window_ts[0]),
            exit_sec=int(window_ts[-1]),
            entry_price=entry_price,
            exit_price=float(ohlcv.close[hi - 1]),
            amount=amount,
            side="LONG" if is_long else "SHORT",
            tp=tp,
            sl=sl,
            gross_pnl=0.0,
            fees=open_fee,
            net_pnl=-open_fee,
            exit_reason="OPEN",
        )

    if i_sl <= i_tp:
        closing_price = round(sl_trigger, 1)
        if sl_slippage_pct > 0.0:
            slip = closing_price * (sl_slippage_pct / 100.0)
            closing_price = round(closing_price - slip if is_long else closing_price + slip, 1)
            gross_pnl = (
                (closing_price - entry_price) * amount
                if is_long
                else (entry_price - closing_price) * amount
            )
        else:
            gross_pnl = -(entry_price * sl / 100.0) * amount
        close_fee = amount * closing_price * exit_sl_fee_rate
        total_fees = open_fee + close_fee
        return SimulatedTrade(
            entry_sec=int(window_ts[0]),
            exit_sec=int(window_ts[i_sl]),
            entry_price=entry_price,
            exit_price=closing_price,
            amount=amount,
            side="LONG" if is_long else "SHORT",
            tp=tp,
            sl=sl,
            gross_pnl=gross_pnl,
            fees=total_fees,
            net_pnl=gross_pnl - total_fees,
            exit_reason="SL",
        )

    closing_price = round(tp_trigger, 1)
    fee_base = entry_price if (is_long and legacy_long_tp_fee_on_entry) else closing_price
    close_fee = amount * fee_base * exit_tp_fee_rate
    gross_pnl = (entry_price * tp / 100.0) * amount
    total_fees = open_fee + close_fee
    return SimulatedTrade(
        entry_sec=int(window_ts[0]),
        exit_sec=int(window_ts[i_tp]),
        entry_price=entry_price,
        exit_price=closing_price,
        amount=amount,
        side="LONG" if is_long else "SHORT",
        tp=tp,
        sl=sl,
        gross_pnl=gross_pnl,
        fees=total_fees,
        net_pnl=gross_pnl - total_fees,
        exit_reason="TP",
    )


def simulate_single_trade_detailed(
    ohlcv: OHLCVSeries,
    start_sec: int,
    end_sec: int,
    is_long: bool,
    tp: float,
    sl: float,
    capital_base: float,
    weight: float = 1.0,
    percentage_per_trade: float = 1.0,
    entry_fee_rate: float = BLOFIN_MARKET_ORDER_FEE,
    exit_sl_fee_rate: float = BLOFIN_MARKET_ORDER_FEE,
    exit_tp_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE,
    sl_slippage_pct: float = 0.02,
    use_sl_to_entry: bool = False,
    sl_to_entry_pct: float = 50.0,
    use_trailing_sl: bool = False,
    trailing_sl_pct: float = 1.0,
    partial_tps: Sequence[tuple[float, float]] = (),
    use_rsi_exit: bool = False,
    rsi_lower: float = 30.0,
    rsi_upper: float = 70.0,
    rsi_sell_pct: float = 10.0,
) -> tuple[SimulatedTrade | None, list[tuple[int, float]]]:
    """Full-feature candle loop over raw NumPy arrays (partials, BE, trailing SL, RSI exits).

    Returns:
        (trade, cashflow_events) where cashflow_events is [(ts_sec, delta_usd), ...]
    """
    has_advanced = (
        use_sl_to_entry
        or use_trailing_sl
        or bool(partial_tps)
        or use_rsi_exit
    )
    if not has_advanced:
        trade = simulate_single_trade_fast(
            ohlcv=ohlcv,
            start_sec=start_sec,
            end_sec=end_sec,
            is_long=is_long,
            tp=tp,
            sl=sl,
            capital_base=capital_base,
            weight=weight,
            percentage_per_trade=percentage_per_trade,
            entry_fee_rate=entry_fee_rate,
            exit_sl_fee_rate=exit_sl_fee_rate,
            exit_tp_fee_rate=exit_tp_fee_rate,
            sl_slippage_pct=sl_slippage_pct,
        )
        if trade is None:
            return None, []
        events: list[tuple[int, float]] = []
        if trade.exit_reason == "OPEN":
            events.append((trade.entry_sec, -trade.fees))
        else:
            open_fee = trade.amount * trade.entry_price * entry_fee_rate
            events.append((trade.entry_sec, -open_fee))
            events.append((trade.exit_sec, trade.gross_pnl - (trade.fees - open_fee)))
        return trade, events

    lo, hi = ohlcv.slice_bounds(start_sec, end_sec)
    if hi <= lo:
        return None, []

    entry_price = calc_entry_price(float(ohlcv.open[lo]), is_long)
    initial_amount = round(capital_base / sl / entry_price * percentage_per_trade * weight, 4)
    remaining = initial_amount
    open_fee = initial_amount * entry_price * entry_fee_rate
    total_fees = open_fee
    gross_pnl = 0.0
    events = [(int(ohlcv.ts[lo]), -open_fee)]

    active_sl = sl
    sl_moved = False
    trailing_px = (
        entry_price * (1.0 - trailing_sl_pct / 100.0)
        if is_long
        else entry_price * (1.0 + trailing_sl_pct / 100.0)
    )
    tp_done = [False] * len(partial_tps)

    ts_arr = ohlcv.ts
    open_arr = ohlcv.open
    high_arr = ohlcv.high
    low_arr = ohlcv.low
    close_arr = ohlcv.close

    for idx in range(lo, hi):
        c_ts = int(ts_arr[idx])
        c_high = float(high_arr[idx])
        c_low = float(low_arr[idx])
        c_close = float(close_arr[idx])

        # 1. Trailing stop
        if use_trailing_sl:
            if is_long:
                trailing_px = max(
                    trailing_px,
                    entry_price * (1.0 - active_sl / 100.0),
                    c_high * (1.0 - trailing_sl_pct / 100.0),
                )
                hit = c_low <= trailing_px
            else:
                trailing_px = min(
                    trailing_px,
                    entry_price * (1.0 + active_sl / 100.0),
                    c_low * (1.0 + trailing_sl_pct / 100.0),
                )
                hit = c_high >= trailing_px

            if hit:
                closing_price = round(trailing_px, 1)
                close_fee = remaining * closing_price * exit_sl_fee_rate
                pnl = (
                    (closing_price - entry_price) * remaining
                    if is_long
                    else (entry_price - closing_price) * remaining
                )
                total_fees += close_fee
                gross_pnl += pnl
                events.append((c_ts, pnl - close_fee))
                return (
                    SimulatedTrade(
                        entry_sec=int(ts_arr[lo]),
                        exit_sec=c_ts,
                        entry_price=entry_price,
                        exit_price=closing_price,
                        amount=initial_amount,
                        side="LONG" if is_long else "SHORT",
                        tp=tp,
                        sl=sl,
                        gross_pnl=gross_pnl,
                        fees=total_fees,
                        net_pnl=gross_pnl - total_fees,
                        exit_reason="TRAILING_SL",
                    ),
                    events,
                )

        # 2. Fixed SL
        sl_price = (
            entry_price * (1.0 - active_sl / 100.0)
            if is_long
            else entry_price * (1.0 + active_sl / 100.0)
        )
        if (is_long and c_low <= sl_price) or (not is_long and c_high >= sl_price):
            closing_price = round(sl_price, 1)
            if sl_slippage_pct > 0.0:
                slip = closing_price * (sl_slippage_pct / 100.0)
                closing_price = round(closing_price - slip if is_long else closing_price + slip, 1)
            close_fee = remaining * closing_price * exit_sl_fee_rate
            pnl = (
                (closing_price - entry_price) * remaining
                if is_long
                else (entry_price - closing_price) * remaining
            )
            total_fees += close_fee
            gross_pnl += pnl
            events.append((c_ts, pnl - close_fee))
            return (
                SimulatedTrade(
                    entry_sec=int(ts_arr[lo]),
                    exit_sec=c_ts,
                    entry_price=entry_price,
                    exit_price=closing_price,
                    amount=initial_amount,
                    side="LONG" if is_long else "SHORT",
                    tp=tp,
                    sl=sl,
                    gross_pnl=gross_pnl,
                    fees=total_fees,
                    net_pnl=gross_pnl - total_fees,
                    exit_reason="SL",
                ),
                events,
            )

        # 3. Move SL to entry
        if use_sl_to_entry and not sl_moved:
            be_dist = entry_price * (sl_to_entry_pct / 100.0 * tp / 100.0)
            if (is_long and c_high > entry_price + be_dist) or (
                not is_long and c_low < entry_price - be_dist
            ):
                active_sl = 0.0
                sl_moved = True

        # 4. Partial TPs (bug-free for both LONG and SHORT)
        for p_i, (tp_frac_pct, tp_amt_pct) in enumerate(partial_tps):
            if tp_done[p_i] or remaining <= 0.0:
                continue
            abs_dist = entry_price * (tp_frac_pct / 100.0 * tp / 100.0)
            hit_tp = (is_long and c_high >= entry_price + abs_dist) or (
                not is_long and c_low <= entry_price - abs_dist
            )
            if hit_tp:
                qty = min(remaining, initial_amount * tp_amt_pct / 100.0)
                px = entry_price + abs_dist if is_long else entry_price - abs_dist
                fee = qty * px * exit_tp_fee_rate
                pnl = abs_dist * qty
                total_fees += fee
                gross_pnl += pnl
                remaining = max(0.0, remaining - qty)
                events.append((c_ts, pnl - fee))
                tp_done[p_i] = True

        # 5. Final TP
        tp_dist = entry_price * tp / 100.0
        tp_price = entry_price + tp_dist if is_long else entry_price - tp_dist
        if (is_long and c_high >= tp_price) or (not is_long and c_low <= tp_price):
            closing_price = round(tp_price, 1)
            close_fee = remaining * closing_price * exit_tp_fee_rate
            pnl = tp_dist * remaining
            total_fees += close_fee
            gross_pnl += pnl
            events.append((c_ts, pnl - close_fee))
            return (
                SimulatedTrade(
                    entry_sec=int(ts_arr[lo]),
                    exit_sec=c_ts,
                    entry_price=entry_price,
                    exit_price=closing_price,
                    amount=initial_amount,
                    side="LONG" if is_long else "SHORT",
                    tp=tp,
                    sl=sl,
                    gross_pnl=gross_pnl,
                    fees=total_fees,
                    net_pnl=gross_pnl - total_fees,
                    exit_reason="TP",
                ),
                events,
            )

        # 6. Optional RSI partial exit (when >= 50% of TP distance reached)
        if use_rsi_exit and remaining > 0.0 and (idx - lo + 1) >= 14:
            half_tp = entry_price * (0.5 * tp / 100.0)
            if c_low <= entry_price - half_tp or c_high >= entry_price + half_tp:
                diffs = close_arr[idx - 13 : idx + 1] - open_arr[idx - 13 : idx + 1]
                avg_gain = float(np.sum(diffs[diffs > 0.0])) / 14.0
                avg_loss = float(-np.sum(diffs[diffs <= 0.0])) / 14.0
                rsi = 100.0 if avg_loss == 0.0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
                if (is_long and rsi >= rsi_upper) or (not is_long and rsi <= rsi_lower):
                    sell_qty = remaining * (rsi_sell_pct / 100.0)
                    fee = sell_qty * c_close * BLOFIN_MARKET_ORDER_FEE
                    pnl = (c_close - entry_price) * sell_qty if is_long else (entry_price - c_close) * sell_qty
                    total_fees += fee
                    gross_pnl += pnl
                    remaining -= sell_qty
                    events.append((c_ts, pnl - fee))

    return (
        SimulatedTrade(
            entry_sec=int(ts_arr[lo]),
            exit_sec=int(ts_arr[hi - 1]),
            entry_price=entry_price,
            exit_price=float(close_arr[hi - 1]),
            amount=initial_amount,
            side="LONG" if is_long else "SHORT",
            tp=tp,
            sl=sl,
            gross_pnl=gross_pnl,
            fees=total_fees,
            net_pnl=gross_pnl - total_fees,
            exit_reason="OPEN",
        ),
        events,
    )
