"""Portfolio backtesting engine, quant metrics, per-hour matrix, and config comparisons."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import math
from typing import Any, Sequence

import numpy as np
import polars as pl

from trading_lab.config import symbol_formats
from trading_lab.engine.indicators import FRVPCache
from trading_lab.engine.market_data import OHLCVSeries, date_to_sec, dt_to_sec, sec_to_dt
from trading_lab.engine.simulator import (
    BLOFIN_LIMIT_ORDER_FEE,
    BLOFIN_MARKET_ORDER_FEE,
    DAY_SEC,
    SimulatedTrade,
    simulate_single_trade_detailed,
    simulate_single_trade_fast,
)


@dataclass
class BacktestParams:
    """Unified parameter set covering What-If Algorithm, Fixed TP/SL, and live bot presets."""

    base_symbol: str = "BTC"
    strategy_type: str = "reversed"
    initial_capital: float = 10_000.0
    percentage_per_trade: float = 1.0
    compound: bool = True
    no_overlap: bool = False

    start_date: date | None = None
    end_date: date | None = None
    sides: tuple[str, ...] = ("LONG", "SHORT")
    liquidation_weekdays: tuple[int, ...] = (1, 2, 3, 4, 5)  # Polars: 1=Mon..7=Sun
    confirmation_candles: tuple[int, ...] = (1, 2)
    candles_before_entry_not: tuple[int, ...] = (1,)
    min_liquidation_amount: float = 2000.0
    max_liquidation_amount: float | None = None
    min_liquidation_rsi: float | None = None
    max_liquidation_rsi: float | None = None
    liquidation_hours: tuple[int, ...] | None = None

    # Algorithm execution tweaks (matching t-ray-dingbot defaults)
    smooth_out_setups: bool = True
    smooth_amount: float = 0.10
    weight_divisor: float = 5.0
    max_hold_days: int = 28

    # Fee & slippage assumptions
    entry_fee_rate: float = BLOFIN_MARKET_ORDER_FEE
    exit_sl_fee_rate: float = BLOFIN_MARKET_ORDER_FEE
    exit_tp_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE
    sl_slippage_pct: float = 0.02

    # Optional trade management
    use_sl_to_entry: bool = False
    sl_to_entry_pct: float = 50.0
    use_trailing_sl: bool = False
    trailing_sl_pct: float = 1.0
    partial_tps: tuple[tuple[float, float], ...] = ()
    use_rsi_exit: bool = False
    rsi_lower: float = 30.0
    rsi_upper: float = 70.0
    rsi_sell_pct: float = 10.0

    # Fixed mode overrides
    fixed_tp: float = 4.0
    fixed_sl: float = 1.0


@dataclass
class BacktestMetrics:
    initial_capital: float
    final_capital: float
    total_return_pct: float
    cagr_pct: float
    max_drawdown_pct: float
    max_drawdown_usd: float
    sharpe_ratio: float
    profit_factor: float
    trades: int
    wins: int
    losses: int
    win_rate_pct: float
    reward_per_trade_pct: float
    avg_win: float
    avg_loss: float
    longest_win_streak: int
    longest_loss_streak: int
    total_fees: float


@dataclass
class BacktestResult:
    metrics: BacktestMetrics
    equity_curve: pl.DataFrame
    trades_df: pl.DataFrame
    monthly_returns: pl.DataFrame
    params: BacktestParams = field(repr=False)


def _filter_positions(positions_df: pl.DataFrame, params: BacktestParams) -> pl.DataFrame:
    fmt = symbol_formats(params.base_symbol)
    if positions_df.is_empty():
        return positions_df

    df = positions_df.filter(
        (pl.col("symbol") == fmt.pos_symbol)
        & (pl.col("timeframe") == "5m")
        & (pl.col("strategy_type") == params.strategy_type)
        & (pl.col("side").is_in(list(params.sides)))
        & (pl.col("confirmation_candles").is_in(list(params.confirmation_candles)))
        & (pl.col("liquidation_dt").dt.weekday().is_in(list(params.liquidation_weekdays)))
    )
    if params.candles_before_entry_not:
        df = df.filter(
            pl.col("candles_before_entry").is_null()
            | (~pl.col("candles_before_entry").is_in(list(params.candles_before_entry_not)))
        )
    if params.start_date is not None:
        df = df.filter(
            pl.col("liquidation_dt") >= datetime.combine(params.start_date, datetime.min.time())
        )
    if params.end_date is not None:
        df = df.filter(
            pl.col("liquidation_dt") < datetime.combine(params.end_date, datetime.min.time())
        )
    if params.min_liquidation_amount > 0:
        df = df.filter(pl.col("liquidation_amount") >= params.min_liquidation_amount)
    if params.max_liquidation_amount is not None:
        df = df.filter(pl.col("liquidation_amount") <= params.max_liquidation_amount)
    if params.min_liquidation_rsi is not None:
        df = df.filter(pl.col("liquidation_rsi") >= params.min_liquidation_rsi)
    if params.max_liquidation_rsi is not None:
        df = df.filter(pl.col("liquidation_rsi") <= params.max_liquidation_rsi)
    if params.liquidation_hours is not None:
        df = df.filter(pl.col("liquidation_dt").dt.hour().is_in(list(params.liquidation_hours)))

    return df.unique(
        subset=["symbol", "timeframe", "strategy_type", "liquidation_dt", "start_dt", "side"],
        keep="first",
    ).sort("liquidation_dt")


def _build_strict_prior_lookup(
    algo_inputs_df: pl.DataFrame,
) -> tuple[list[date], dict[date, dict[int, tuple[bool, float, float | None, float | None]]]]:
    if algo_inputs_df.is_empty():
        return [], {}
    table: dict[date, dict[int, tuple[bool, float, float | None, float | None]]] = {}
    for d, h, tp, sl, p2, t2 in zip(
        algo_inputs_df["input_date"].to_list(),
        algo_inputs_df["hour"].to_list(),
        algo_inputs_df["tp"].to_list(),
        algo_inputs_df["sl"].to_list(),
        algo_inputs_df["performance_lvl2"].to_list(),
        algo_inputs_df["trade_lvl2"].to_list(),
    ):
        table.setdefault(d, {})[int(h)] = (
            bool(t2),
            float(p2) if p2 is not None else 0.0,
            float(tp) if tp is not None else None,
            float(sl) if sl is not None else None,
        )
    return sorted(table.keys()), table


def _resolve_prior_lvl2(
    sorted_dates: list[date],
    table: dict[date, dict[int, tuple[bool, float, float | None, float | None]]],
    liq_date: date,
    hour: int,
) -> tuple[bool, float, float | None, float | None] | None:
    """Zero-lookahead lookup: exact date -> Monday of week -> latest strictly prior date <= liq_date."""
    if not sorted_dates:
        return None
    day_map = table.get(liq_date)
    if day_map is None:
        monday = liq_date - timedelta(days=liq_date.weekday())
        day_map = table.get(monday)
    if day_map is None:
        # Binary search for latest date <= liq_date (never uses future data!)
        import bisect

        idx = bisect.bisect_right(sorted_dates, liq_date) - 1
        if idx < 0:
            return None
        day_map = table[sorted_dates[idx]]
    return day_map.get(hour)


def _compute_equity_and_metrics(
    initial_capital: float,
    cashflows: list[tuple[int, float]],
    trades: list[SimulatedTrade],
    params: BacktestParams,
) -> BacktestResult:
    empty_eq = pl.DataFrame(
        schema={"date": pl.Date, "equity": pl.Float64, "drawdown_pct": pl.Float64, "drawdown_usd": pl.Float64}
    )
    empty_trades = pl.DataFrame(
        schema={
            "entry_dt": pl.Datetime("us"),
            "exit_dt": pl.Datetime("us"),
            "side": pl.String,
            "entry_price": pl.Float64,
            "exit_price": pl.Float64,
            "amount": pl.Float64,
            "tp": pl.Float64,
            "sl": pl.Float64,
            "gross_pnl": pl.Float64,
            "fees": pl.Float64,
            "net_pnl": pl.Float64,
            "exit_reason": pl.String,
        }
    )
    empty_monthly = pl.DataFrame(schema={"month": pl.String, "return_pct": pl.Float64, "pnl": pl.Float64})

    if not trades:
        return BacktestResult(
            metrics=BacktestMetrics(
                initial_capital=initial_capital,
                final_capital=initial_capital,
                total_return_pct=0.0,
                cagr_pct=0.0,
                max_drawdown_pct=0.0,
                max_drawdown_usd=0.0,
                sharpe_ratio=0.0,
                profit_factor=0.0,
                trades=0,
                wins=0,
                losses=0,
                win_rate_pct=0.0,
                reward_per_trade_pct=0.0,
                avg_win=0.0,
                avg_loss=0.0,
                longest_win_streak=0,
                longest_loss_streak=0,
                total_fees=0.0,
            ),
            equity_curve=empty_eq,
            trades_df=empty_trades,
            monthly_returns=empty_monthly,
            params=params,
        )

    # Daily equity curve
    cashflows_sorted = sorted(cashflows, key=lambda x: x[0])
    daily_last: dict[date, float] = {}
    running = initial_capital
    for ts_sec, delta in cashflows_sorted:
        running += delta
        daily_last[sec_to_dt(ts_sec).date()] = round(running, 2)

    start_d = min(daily_last.keys())
    end_d = max(daily_last.keys())
    dates_list: list[date] = []
    eq_list: list[float] = []
    cur_d = start_d
    last_eq = initial_capital
    while cur_d <= end_d:
        if cur_d in daily_last:
            last_eq = daily_last[cur_d]
        dates_list.append(cur_d)
        eq_list.append(last_eq)
        cur_d += timedelta(days=1)

    eq_arr = np.array(eq_list, dtype=np.float64)
    peaks = np.maximum.accumulate(eq_arr)
    dd_usd_arr = eq_arr - peaks
    dd_pct_arr = np.where(peaks > 0, (eq_arr - peaks) / peaks * 100.0, 0.0)
    max_dd_usd = float(np.min(dd_usd_arr))
    max_dd_pct = float(np.min(dd_pct_arr))

    # Annualized Sharpe from daily equity returns
    sharpe = 0.0
    if eq_arr.size >= 3:
        prev = eq_arr[:-1]
        daily_rets = np.where(prev > 0, np.diff(eq_arr) / prev, 0.0)
        std = float(np.std(daily_rets, ddof=1))
        if std > 0:
            sharpe = float(np.mean(daily_rets) / std * math.sqrt(365.0))

    final_capital = round(running, 2)
    total_return_pct = ((final_capital / initial_capital) - 1.0) * 100.0 if initial_capital > 0 else 0.0
    n_days = max(1, (end_d - start_d).days)
    cagr_pct = (
        (((final_capital / initial_capital) ** (365.0 / n_days)) - 1.0) * 100.0
        if final_capital > 0 and initial_capital > 0
        else -100.0
    )

    wins_pnl: list[float] = []
    loss_pnl: list[float] = []
    cur_w = cur_l = max_w = max_l = 0
    total_fees = 0.0
    for t in trades:
        total_fees += t.fees
        if t.net_pnl > 0:
            wins_pnl.append(t.net_pnl)
            cur_w += 1
            cur_l = 0
            max_w = max(max_w, cur_w)
        else:
            loss_pnl.append(t.net_pnl)
            cur_l += 1
            cur_w = 0
            max_l = max(max_l, cur_l)

    n_trades = len(trades)
    n_wins = len(wins_pnl)
    n_losses = len(loss_pnl)
    gross_wins = sum(wins_pnl)
    gross_losses = abs(sum(loss_pnl))
    profit_factor = (gross_wins / gross_losses) if gross_losses > 0 else (float("inf") if gross_wins > 0 else 0.0)
    reward_per_trade_pct = (
        (((final_capital / initial_capital) ** (1.0 / n_trades)) - 1.0) * 100.0
        if final_capital > 0 and initial_capital > 0
        else -100.0
    )

    eq_df = pl.DataFrame(
        {
            "date": dates_list,
            "equity": eq_list,
            "drawdown_pct": np.round(dd_pct_arr, 2).tolist(),
            "drawdown_usd": np.round(dd_usd_arr, 2).tolist(),
        }
    )

    trades_df = pl.DataFrame(
        {
            "entry_dt": [t.entry_dt for t in trades],
            "exit_dt": [t.exit_dt for t in trades],
            "side": [t.side for t in trades],
            "entry_price": [round(t.entry_price, 1) for t in trades],
            "exit_price": [round(t.exit_price, 1) for t in trades],
            "amount": [round(t.amount, 4) for t in trades],
            "tp": [round(t.tp, 2) for t in trades],
            "sl": [round(t.sl, 2) for t in trades],
            "gross_pnl": [round(t.gross_pnl, 2) for t in trades],
            "fees": [round(t.fees, 2) for t in trades],
            "net_pnl": [round(t.net_pnl, 2) for t in trades],
            "exit_reason": [t.exit_reason for t in trades],
        }
    ).sort("entry_dt", descending=True)

    # Monthly returns from equity curve
    monthly_df = (
        eq_df.with_columns(pl.col("date").dt.strftime("%Y-%m").alias("month"))
        .group_by("month", maintain_order=True)
        .agg(pl.col("equity").last().alias("end_equity"))
        .with_columns(
            pl.col("end_equity").shift(1).fill_null(initial_capital).alias("start_equity")
        )
        .with_columns(
            [
                (pl.col("end_equity") - pl.col("start_equity")).round(2).alias("pnl"),
                (
                    (pl.col("end_equity") / pl.col("start_equity") - 1.0) * 100.0
                )
                .round(2)
                .alias("return_pct"),
            ]
        )
        .select(["month", "return_pct", "pnl"])
    )

    metrics = BacktestMetrics(
        initial_capital=initial_capital,
        final_capital=final_capital,
        total_return_pct=round(total_return_pct, 2),
        cagr_pct=round(cagr_pct, 2),
        max_drawdown_pct=round(max_dd_pct, 2),
        max_drawdown_usd=round(max_dd_usd, 2),
        sharpe_ratio=round(sharpe, 2),
        profit_factor=round(profit_factor, 2) if math.isfinite(profit_factor) else 999.99,
        trades=n_trades,
        wins=n_wins,
        losses=n_losses,
        win_rate_pct=round(n_wins / n_trades * 100.0, 2) if n_trades else 0.0,
        reward_per_trade_pct=round(reward_per_trade_pct, 2),
        avg_win=round(sum(wins_pnl) / n_wins, 2) if n_wins else 0.0,
        avg_loss=round(sum(loss_pnl) / n_losses, 2) if n_losses else 0.0,
        longest_win_streak=max_w,
        longest_loss_streak=max_l,
        total_fees=round(total_fees, 2),
    )

    return BacktestResult(
        metrics=metrics,
        equity_curve=eq_df,
        trades_df=trades_df,
        monthly_returns=monthly_df,
        params=params,
    )


def _capital_at(cashflows: list[tuple[int, float]], initial_capital: float, ts_sec: int) -> float:
    return initial_capital + sum(delta for t, delta in cashflows if t <= ts_sec)


def run_algorithm_backtest(
    ohlcv: OHLCVSeries,
    positions_df: pl.DataFrame,
    algo_inputs_df: pl.DataFrame,
    params: BacktestParams,
) -> BacktestResult:
    """Walk-forward portfolio backtest driven strictly by prior Level 2 algorithm inputs."""
    filtered = _filter_positions(positions_df, params)
    sorted_dates, table = _build_strict_prior_lookup(algo_inputs_df)

    cashflows: list[tuple[int, float]] = []
    trades: list[SimulatedTrade] = []
    last_long_exit = -1
    last_short_exit = -1
    hold_sec = params.max_hold_days * DAY_SEC

    if not filtered.is_empty() and sorted_dates:
        for liq_dt, start_dt, side in zip(
            filtered["liquidation_dt"].to_list(),
            filtered["start_dt"].to_list(),
            filtered["side"].to_list(),
        ):
            ref = _resolve_prior_lvl2(sorted_dates, table, liq_dt.date(), liq_dt.hour)
            if ref is None:
                continue
            trade_lvl2, perf_lvl2, tp, sl = ref
            if not trade_lvl2 or tp is None or sl is None:
                continue

            if params.smooth_out_setups:
                sl = round(sl * (1.0 + params.smooth_amount), 2)
                tp = round(tp * (1.0 - params.smooth_amount), 2)

            weight = min(perf_lvl2 / params.weight_divisor, 1.0)
            if weight <= 0.0:
                continue

            is_long = side == "LONG"
            start_sec = dt_to_sec(start_dt.replace(second=0, microsecond=0))

            if params.no_overlap:
                if is_long and start_sec < last_long_exit:
                    continue
                if not is_long and start_sec < last_short_exit:
                    continue

            cap_base = (
                _capital_at(cashflows, params.initial_capital, start_sec)
                if params.compound
                else params.initial_capital
            )
            if cap_base <= 0:
                break

            trade, events = simulate_single_trade_detailed(
                ohlcv=ohlcv,
                start_sec=start_sec,
                end_sec=start_sec + hold_sec,
                is_long=is_long,
                tp=tp,
                sl=sl,
                capital_base=cap_base,
                weight=weight,
                percentage_per_trade=params.percentage_per_trade,
                entry_fee_rate=params.entry_fee_rate,
                exit_sl_fee_rate=params.exit_sl_fee_rate,
                exit_tp_fee_rate=params.exit_tp_fee_rate,
                sl_slippage_pct=params.sl_slippage_pct,
                use_sl_to_entry=params.use_sl_to_entry,
                sl_to_entry_pct=params.sl_to_entry_pct,
                use_trailing_sl=params.use_trailing_sl,
                trailing_sl_pct=params.trailing_sl_pct,
                partial_tps=params.partial_tps,
                use_rsi_exit=params.use_rsi_exit,
                rsi_lower=params.rsi_lower,
                rsi_upper=params.rsi_upper,
                rsi_sell_pct=params.rsi_sell_pct,
            )
            if trade is None:
                continue

            cashflows.extend(events)
            trades.append(trade)
            if is_long:
                last_long_exit = trade.exit_sec
            else:
                last_short_exit = trade.exit_sec

    return _compute_equity_and_metrics(params.initial_capital, cashflows, trades, params)


def run_fixed_backtest(
    ohlcv: OHLCVSeries,
    positions_df: pl.DataFrame,
    params: BacktestParams,
) -> BacktestResult:
    """Backtest fixed (TP, SL) parameters across filtered positions."""
    filtered = _filter_positions(positions_df, params)
    cashflows: list[tuple[int, float]] = []
    trades: list[SimulatedTrade] = []
    last_long_exit = -1
    last_short_exit = -1
    hold_sec = params.max_hold_days * DAY_SEC

    if not filtered.is_empty():
        for start_dt, side in zip(
            filtered["start_dt"].to_list(),
            filtered["side"].to_list(),
        ):
            is_long = side == "LONG"
            start_sec = dt_to_sec(start_dt.replace(second=0, microsecond=0))
            if params.no_overlap:
                if is_long and start_sec < last_long_exit:
                    continue
                if not is_long and start_sec < last_short_exit:
                    continue

            cap_base = (
                _capital_at(cashflows, params.initial_capital, start_sec)
                if params.compound
                else params.initial_capital
            )
            if cap_base <= 0:
                break

            trade, events = simulate_single_trade_detailed(
                ohlcv=ohlcv,
                start_sec=start_sec,
                end_sec=start_sec + hold_sec,
                is_long=is_long,
                tp=params.fixed_tp,
                sl=params.fixed_sl,
                capital_base=cap_base,
                weight=1.0,
                percentage_per_trade=params.percentage_per_trade,
                entry_fee_rate=params.entry_fee_rate,
                exit_sl_fee_rate=params.exit_sl_fee_rate,
                exit_tp_fee_rate=params.exit_tp_fee_rate,
                sl_slippage_pct=params.sl_slippage_pct,
                use_sl_to_entry=params.use_sl_to_entry,
                sl_to_entry_pct=params.sl_to_entry_pct,
                use_trailing_sl=params.use_trailing_sl,
                trailing_sl_pct=params.trailing_sl_pct,
                partial_tps=params.partial_tps,
                use_rsi_exit=params.use_rsi_exit,
                rsi_lower=params.rsi_lower,
                rsi_upper=params.rsi_upper,
                rsi_sell_pct=params.rsi_sell_pct,
            )
            if trade is None:
                continue

            cashflows.extend(events)
            trades.append(trade)
            if is_long:
                last_long_exit = trade.exit_sec
            else:
                last_short_exit = trade.exit_sec

    return _compute_equity_and_metrics(params.initial_capital, cashflows, trades, params)


def run_per_hour_analysis(
    ohlcv: OHLCVSeries,
    positions_df: pl.DataFrame,
    tp: float = 4.0,
    sl: float = 1.0,
    base_symbol: str = "BTC",
    strategy_type: str = "reversed",
    start_date: date | None = None,
    end_date: date | None = None,
    weekdays: Sequence[int] = (1, 2, 3, 4, 5, 6, 7),
    min_liq_amount: float = 2000.0,
    tp_on_wick: bool = False,
) -> pl.DataFrame:
    """24-row per-hour performance breakdown (total, 6m, 3m trades, win %, and R-multiples)."""
    from trading_lab.engine.simulator import precompute_lvl1_outcomes

    until_date = end_date if end_date is not None else date.today()
    params = BacktestParams(
        base_symbol=base_symbol,
        strategy_type=strategy_type,
        start_date=start_date,
        end_date=end_date,
        liquidation_weekdays=tuple(weekdays),
        min_liquidation_amount=min_liq_amount,
    )
    filtered = _filter_positions(positions_df, params)

    rows: list[dict[str, Any]] = []
    if filtered.is_empty():
        return pl.DataFrame(
            [
                {
                    "hour": h,
                    "total_trades": 0,
                    "total_win_pct": 0.0,
                    "total_r": 0.0,
                    "six_month_trades": 0,
                    "six_month_win_pct": 0.0,
                    "six_month_r": 0.0,
                    "three_month_trades": 0,
                    "three_month_win_pct": 0.0,
                    "three_month_r": 0.0,
                    "avg_r": 0.0,
                }
                for h in range(24)
            ]
        )

    start_dts = filtered["start_dt"].to_list()
    liq_dts = filtered["liquidation_dt"].to_list()
    sides = filtered["side"].to_list()

    start_secs = np.array([dt_to_sec(dt) for dt in start_dts], dtype=np.int64)
    liq_ords = np.array([dt.date().toordinal() for dt in liq_dts], dtype=np.int32)
    liq_hours = np.array([dt.hour for dt in liq_dts], dtype=np.int8)
    is_long = np.array([s == "LONG" for s in sides], dtype=bool)
    until_ord = until_date.toordinal()

    tpx10 = int(round(tp * 10))
    slx10 = int(round(sl * 10))
    outcomes, _ = precompute_lvl1_outcomes(
        ohlcv=ohlcv,
        start_secs=start_secs,
        is_long=is_long,
        tp_sl_pairs_x10=[(tpx10, slx10)],
        max_hold_days=28,
        tp_on_wick=tp_on_wick,
    )
    out_col = outcomes[:, 0]

    def _stats(mask: np.ndarray) -> tuple[int, float, float]:
        w = int(np.sum(out_col[mask] == 1))
        l = int(np.sum(out_col[mask] == -1))
        tot = w + l
        ratio = round(w / tot * 100.0, 1) if tot > 0 else 0.0
        r_val = round((tp / sl * w) - (w * 0.05) - l - (l * 0.1), 2)
        return tot, ratio, r_val

    for hour in range(24):
        h_mask = liq_hours == hour
        tot_n, tot_pct, tot_r = _stats(h_mask)
        m6_n, m6_pct, m6_r = _stats(h_mask & ((until_ord - liq_ords) <= 180))
        m3_n, m3_pct, m3_r = _stats(h_mask & ((until_ord - liq_ords) <= 90))
        avg_r = round((tot_r + (m6_r * 2.0) + (m3_r * 4.0)) / 3.0, 2)
        rows.append(
            {
                "hour": hour,
                "total_trades": tot_n,
                "total_win_pct": tot_pct,
                "total_r": tot_r,
                "six_month_trades": m6_n,
                "six_month_win_pct": m6_pct,
                "six_month_r": m6_r,
                "three_month_trades": m3_n,
                "three_month_win_pct": m3_pct,
                "three_month_r": m3_r,
                "avg_r": avg_r,
            }
        )
    return pl.DataFrame(rows)


def run_parameter_comparison(
    ohlcv: OHLCVSeries,
    positions_df: pl.DataFrame,
    algo_inputs_df: pl.DataFrame,
    named_params: dict[str, BacktestParams],
) -> dict[str, BacktestResult]:
    """Run multiple named BacktestParams configurations side-by-side."""
    return {
        name: run_algorithm_backtest(ohlcv, positions_df, algo_inputs_df, p)
        for name, p in named_params.items()
    }


# ----------------------------------------------------------------------
# Value Sweep Strategy (7D 90% FRVP Sweep + Weekly Slope + Fixed SL)
# ----------------------------------------------------------------------


@dataclass
class ValueSweepParams:
    """Parameters for the zero-lookahead 7D FRVP Value Sweep reversal strategy."""

    base_symbol: str = "BTC"
    initial_capital: float = 10_000.0
    percentage_per_trade: float = 1.0
    compound: bool = True
    no_overlap: bool = True

    start_date: date | None = date(2025, 5, 1)
    end_date: date | None = None
    min_liquidation_amount: float = 10_000.0
    sides: tuple[str, ...] = ("LONG", "SHORT")
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)  # Polars: 1=Mon..7=Sun
    confirmation_candles: tuple[int, ...] = (1, 2)
    breakout_dist_pct: float = 0.4
    max_wait_hours: int = 12

    va_days: int = 7
    va_pct: float = 0.90
    slope_days: int = 3

    sl_mode: str = "wf_6m"  # "wf_6m" | "fixed"
    sl_pct: float = 1.0
    tp_mode: str = "va_width"  # "va_width" | "fixed"
    tp_fixed_pct: float = 3.0
    tp_va_mult: float = 0.75
    tp_min_pct: float = 2.0
    tp_max_pct: float = 7.0

    entry_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE
    exit_sl_fee_rate: float = BLOFIN_MARKET_ORDER_FEE
    exit_tp_fee_rate: float = BLOFIN_LIMIT_ORDER_FEE
    sl_slippage_pct: float = 0.02
    max_hold_days: int = 14


def compute_value_sweep_tp_pct(
    params: ValueSweepParams,
    va_width_pct: float,
) -> float:
    """Compute TP% for Value Sweep from either 7D VA width (clamped) or fixed percentage."""
    if params.tp_mode == "va_width":
        raw = params.tp_va_mult * va_width_pct
        return round(max(params.tp_min_pct, min(params.tp_max_pct, raw)), 2)
    return round(params.tp_fixed_pct, 2)


def run_value_sweep_backtest(
    ohlcv: OHLCVSeries,
    liquidations_df: pl.DataFrame,
    params: ValueSweepParams,
    sl_schedule_df: pl.DataFrame | None = None,
) -> BacktestResult:
    """Zero-lookahead backtest of Value Sweep (liquidation + reaction + 7D FRVP sweep + slope)."""
    from bisect import bisect_right
    from trading_lab.engine.value_sweep_optimizer import (
        VALUE_SWEEP_SL_GRID,
        VALUE_SWEEP_SL_LOOKBACK_DAYS,
        VALUE_SWEEP_SL_MIN_TRADES,
        compute_value_sweep_sl_walkforward,
    )

    fmt = symbol_formats(params.base_symbol)
    compat_params = BacktestParams(
        base_symbol=params.base_symbol,
        initial_capital=params.initial_capital,
        percentage_per_trade=params.percentage_per_trade,
        compound=params.compound,
        no_overlap=params.no_overlap,
        start_date=params.start_date,
        end_date=params.end_date,
        sides=params.sides,
        liquidation_weekdays=params.weekdays,
        confirmation_candles=params.confirmation_candles,
        min_liquidation_amount=params.min_liquidation_amount,
        entry_fee_rate=params.entry_fee_rate,
        exit_sl_fee_rate=params.exit_sl_fee_rate,
        exit_tp_fee_rate=params.exit_tp_fee_rate,
        sl_slippage_pct=params.sl_slippage_pct,
        max_hold_days=params.max_hold_days,
        fixed_sl=params.sl_pct,
        fixed_tp=params.tp_fixed_pct,
    )
    if ohlcv.empty or liquidations_df.is_empty():
        return _compute_equity_and_metrics(params.initial_capital, [], [], compat_params)

    liq_filtered = liquidations_df.filter(
        pl.col("symbol").str.to_uppercase().str.starts_with(fmt.liq_prefix)
    )
    if params.start_date is not None:
        liq_filtered = liq_filtered.filter(
            pl.col("dt") >= datetime.combine(params.start_date, datetime.min.time())
        )
    if params.end_date is not None:
        liq_filtered = liq_filtered.filter(
            pl.col("dt") < datetime.combine(params.end_date, datetime.min.time())
        )
    if liq_filtered.is_empty():
        return _compute_equity_and_metrics(params.initial_capital, [], [], compat_params)

    agg = (
        liq_filtered.group_by(["dt", "side"])
        .agg(pl.col("amount").sum().alias("total_amount"))
        .filter(
            (pl.col("total_amount") >= params.min_liquidation_amount)
            & (pl.col("side").is_in(list(params.sides)))
            & (pl.col("dt").dt.weekday().is_in(list(params.weekdays)))
        )
        .sort(["dt", "side"])
    )
    if agg.is_empty():
        return _compute_equity_and_metrics(params.initial_capital, [], [], compat_params)

    sl_dates_sorted: list[date] = []
    sl_by_date: dict[date, float] = {}
    if params.sl_mode == "wf_6m":
        sched = sl_schedule_df
        if sched is None or sched.is_empty():
            min_agg_d = agg["dt"].min().date()
            max_agg_d = agg["dt"].max().date()
            sched = compute_value_sweep_sl_walkforward(
                ohlcv=ohlcv,
                liquidations_df=liquidations_df,
                base_symbol=params.base_symbol,
                start_date=min_agg_d,
                end_date=max_agg_d,
                min_liquidation_amount=params.min_liquidation_amount,
                sides=params.sides,
                weekdays=params.weekdays,
                confirmation_candles=params.confirmation_candles,
                breakout_dist_pct=params.breakout_dist_pct,
                max_wait_hours=params.max_wait_hours,
                va_days=params.va_days,
                va_pct=params.va_pct,
                slope_days=params.slope_days,
                tp_mode=params.tp_mode,
                tp_fixed_pct=params.tp_fixed_pct,
                tp_va_mult=params.tp_va_mult,
                tp_min_pct=params.tp_min_pct,
                tp_max_pct=params.tp_max_pct,
                entry_fee_rate=params.entry_fee_rate,
                exit_sl_fee_rate=params.exit_sl_fee_rate,
                exit_tp_fee_rate=params.exit_tp_fee_rate,
                sl_slippage_pct=params.sl_slippage_pct,
                max_hold_days=params.max_hold_days,
                no_overlap=params.no_overlap,
                sl_grid=VALUE_SWEEP_SL_GRID,
                lookback_days=VALUE_SWEEP_SL_LOOKBACK_DAYS,
                min_trades=VALUE_SWEEP_SL_MIN_TRADES,
                default_sl=params.sl_pct,
            )
        if sched is not None and not sched.is_empty():
            for row in sched.sort("input_date").iter_rows(named=True):
                d_key = row["input_date"]
                sl_by_date[d_key] = float(row["sl"])
            sl_dates_sorted = sorted(sl_by_date.keys())

    frvp_cache = FRVPCache.from_ohlcv(ohlcv, bin_pct=0.001)
    va_bars = params.va_days * 288
    slope_bars = params.slope_days * 288
    max_wait_sec = params.max_wait_hours * 3600
    hold_sec = params.max_hold_days * DAY_SEC
    up_mult = 1.0 + params.breakout_dist_pct / 100.0
    dn_mult = 1.0 - params.breakout_dist_pct / 100.0
    n_bars = len(ohlcv)
    allowed_conf = set(params.confirmation_candles)

    highs = ohlcv.high
    lows = ohlcv.low
    closes = ohlcv.close
    ts_arr = ohlcv.ts

    cashflows: list[tuple[int, float]] = []
    trades: list[SimulatedTrade] = []
    last_long_exit = -1
    last_short_exit = -1

    for liq_dt, liq_side in zip(agg["dt"].to_list(), agg["side"].to_list()):
        liq_sec = dt_to_sec(liq_dt)
        liq_idx = ohlcv.find_index(liq_sec)
        if liq_idx < va_bars + slope_bars or liq_idx + 2 >= n_bars:
            continue

        is_long = liq_side == "LONG"
        liq_high = float(highs[liq_idx])
        liq_low = float(lows[liq_idx])

        # Reaction confirmation within 1..2 candles after liquidation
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

        # Strictly causal 7D FRVP strictly BEFORE the liquidation candle
        snap = frvp_cache.weekly_snapshot_at(
            end_idx=liq_idx,
            ref_price=float(closes[liq_idx]),
            va_bars=va_bars,
            slope_bars=slope_bars,
            va_pct=params.va_pct,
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
        start_sec = int(ts_arr[entry_idx])

        if params.no_overlap:
            if is_long and start_sec < last_long_exit:
                continue
            if (not is_long) and start_sec < last_short_exit:
                continue

        # Fresh strictly causal 7D VA width at entry bar for va_width TP mode
        tp_pct = params.tp_fixed_pct
        if params.tp_mode == "va_width":
            entry_snap = frvp_cache.weekly_snapshot_at(
                end_idx=entry_idx,
                ref_price=float(ohlcv.open[entry_idx]),
                va_bars=va_bars,
                slope_bars=0,
                va_pct=params.va_pct,
            )
            if entry_snap is None:
                continue
            tp_pct = compute_value_sweep_tp_pct(params, entry_snap.width_pct)

        cap_base = (
            _capital_at(cashflows, params.initial_capital, start_sec)
            if params.compound
            else params.initial_capital
        )
        if cap_base <= 0:
            break

        sl_use = params.sl_pct
        if params.sl_mode == "wf_6m" and sl_dates_sorted:
            entry_d = sec_to_dt(start_sec).date()
            pos_idx = bisect_right(sl_dates_sorted, entry_d) - 1
            if pos_idx >= 0:
                sl_use = sl_by_date[sl_dates_sorted[pos_idx]]

        trade = simulate_single_trade_fast(
            ohlcv=ohlcv,
            start_sec=start_sec,
            end_sec=start_sec + hold_sec,
            is_long=is_long,
            tp=tp_pct,
            sl=sl_use,
            capital_base=cap_base,
            weight=1.0,
            percentage_per_trade=params.percentage_per_trade,
            entry_fee_rate=params.entry_fee_rate,
            exit_sl_fee_rate=params.exit_sl_fee_rate,
            exit_tp_fee_rate=params.exit_tp_fee_rate,
            sl_slippage_pct=params.sl_slippage_pct,
        )
        if trade is None:
            continue

        open_fee = trade.amount * trade.entry_price * params.entry_fee_rate
        if trade.exit_reason == "OPEN":
            cashflows.append((trade.entry_sec, -open_fee))
        else:
            cashflows.append((trade.entry_sec, -open_fee))
            cashflows.append((trade.exit_sec, trade.gross_pnl - (trade.fees - open_fee)))
        trades.append(trade)
        if is_long:
            last_long_exit = trade.exit_sec
        else:
            last_short_exit = trade.exit_sec

    return _compute_equity_and_metrics(params.initial_capital, cashflows, trades, compat_params)


def combine_backtest_results(
    rev_res: BacktestResult,
    vs_res: BacktestResult,
    initial_capital: float = 10_000.0,
) -> tuple[BacktestResult, float]:
    """Combine two BacktestResults into a compounded portfolio and daily return correlation."""
    def _daily_rets(res: BacktestResult) -> dict[date, float]:
        eq = res.equity_curve
        if eq.is_empty() or eq.height < 2:
            return {}
        ds = eq["date"].to_list()
        vals = eq["equity"].to_numpy()
        return {
            ds[i]: float((vals[i] - vals[i - 1]) / vals[i - 1])
            for i in range(1, len(ds))
            if vals[i - 1] > 0
        }

    r_map = _daily_rets(rev_res)
    v_map = _daily_rets(vs_res)
    all_days = sorted(set(r_map.keys()) | set(v_map.keys()))

    empty_eq = pl.DataFrame(
        schema={"date": pl.Date, "equity": pl.Float64, "drawdown_pct": pl.Float64, "drawdown_usd": pl.Float64}
    )
    empty_trades = pl.DataFrame()
    empty_monthly = pl.DataFrame(schema={"month": pl.String, "return_pct": pl.Float64, "pnl": pl.Float64})
    if not all_days:
        return (
            BacktestResult(
                metrics=BacktestMetrics(
                    initial_capital=initial_capital,
                    final_capital=initial_capital,
                    total_return_pct=0.0,
                    cagr_pct=0.0,
                    max_drawdown_pct=0.0,
                    max_drawdown_usd=0.0,
                    sharpe_ratio=0.0,
                    profit_factor=0.0,
                    trades=0,
                    wins=0,
                    losses=0,
                    win_rate_pct=0.0,
                    reward_per_trade_pct=0.0,
                    avg_win=0.0,
                    avg_loss=0.0,
                    longest_win_streak=0,
                    longest_loss_streak=0,
                    total_fees=0.0,
                ),
                equity_curve=empty_eq,
                trades_df=empty_trades,
                monthly_returns=empty_monthly,
                params=rev_res.params,
            ),
            0.0,
        )

    v_rev = np.array([r_map.get(d, 0.0) for d in all_days], dtype=np.float64)
    v_vs = np.array([v_map.get(d, 0.0) for d in all_days], dtype=np.float64)
    corr = (
        float(np.corrcoef(v_rev, v_vs)[0, 1])
        if (all_days and np.std(v_rev) > 0 and np.std(v_vs) > 0)
        else 0.0
    )

    eq_vals: list[float] = []
    running = initial_capital
    for dr, dv in zip(v_rev, v_vs):
        running = running * (1.0 + dr + dv)
        eq_vals.append(round(running, 2))

    eq_arr = np.array(eq_vals, dtype=np.float64)
    peaks = np.maximum.accumulate(eq_arr)
    dd_usd_arr = eq_arr - peaks
    dd_pct_arr = np.where(peaks > 0, (eq_arr - peaks) / peaks * 100.0, 0.0)
    max_dd_usd = float(np.min(dd_usd_arr))
    max_dd_pct = float(np.min(dd_pct_arr))

    sharpe = 0.0
    if eq_arr.size >= 3:
        prev = eq_arr[:-1]
        d_rets = np.where(prev > 0, np.diff(eq_arr) / prev, 0.0)
        std = float(np.std(d_rets, ddof=1))
        if std > 0:
            sharpe = float(np.mean(d_rets) / std * math.sqrt(365.0))

    final_capital = round(running, 2)
    total_return_pct = ((final_capital / initial_capital) - 1.0) * 100.0 if initial_capital > 0 else 0.0
    n_days = max(1, (all_days[-1] - all_days[0]).days)
    cagr_pct = (
        (((final_capital / initial_capital) ** (365.0 / n_days)) - 1.0) * 100.0
        if final_capital > 0 and initial_capital > 0
        else -100.0
    )

    eq_df = pl.DataFrame(
        {
            "date": all_days,
            "equity": eq_vals,
            "drawdown_pct": np.round(dd_pct_arr, 2).tolist(),
            "drawdown_usd": np.round(dd_usd_arr, 2).tolist(),
        }
    )

    monthly_df = (
        eq_df.with_columns(pl.col("date").dt.strftime("%Y-%m").alias("month"))
        .group_by("month", maintain_order=True)
        .agg(pl.col("equity").last().alias("end_equity"))
        .with_columns(
            pl.col("end_equity").shift(1).fill_null(initial_capital).alias("start_equity")
        )
        .with_columns(
            [
                (pl.col("end_equity") - pl.col("start_equity")).round(2).alias("pnl"),
                ((pl.col("end_equity") / pl.col("start_equity") - 1.0) * 100.0)
                .round(2)
                .alias("return_pct"),
            ]
        )
        .select(["month", "return_pct", "pnl"])
    )

    trade_frames: list[pl.DataFrame] = []
    if not rev_res.trades_df.is_empty():
        trade_frames.append(rev_res.trades_df.with_columns(pl.lit("reversed").alias("strategy")))
    if not vs_res.trades_df.is_empty():
        trade_frames.append(vs_res.trades_df.with_columns(pl.lit("value_sweep").alias("strategy")))
    trades_df = (
        pl.concat(trade_frames, how="vertical").sort("entry_dt", descending=True)
        if trade_frames
        else empty_trades
    )

    total_trades = rev_res.metrics.trades + vs_res.metrics.trades
    total_wins = rev_res.metrics.wins + vs_res.metrics.wins
    total_losses = rev_res.metrics.losses + vs_res.metrics.losses
    total_fees = round(rev_res.metrics.total_fees + vs_res.metrics.total_fees, 2)
    reward_per_trade_pct = (
        (((final_capital / initial_capital) ** (1.0 / total_trades)) - 1.0) * 100.0
        if total_trades > 0 and final_capital > 0 and initial_capital > 0
        else 0.0
    )

    metrics = BacktestMetrics(
        initial_capital=initial_capital,
        final_capital=final_capital,
        total_return_pct=round(total_return_pct, 2),
        cagr_pct=round(cagr_pct, 2),
        max_drawdown_pct=round(max_dd_pct, 2),
        max_drawdown_usd=round(max_dd_usd, 2),
        sharpe_ratio=round(sharpe, 2),
        profit_factor=round(
            (
                (rev_res.metrics.avg_win * rev_res.metrics.wins + vs_res.metrics.avg_win * vs_res.metrics.wins)
                / max(
                    1e-9,
                    abs(rev_res.metrics.avg_loss * rev_res.metrics.losses + vs_res.metrics.avg_loss * vs_res.metrics.losses),
                )
            ),
            2,
        )
        if total_losses > 0
        else 999.99,
        trades=total_trades,
        wins=total_wins,
        losses=total_losses,
        win_rate_pct=round(total_wins / total_trades * 100.0, 2) if total_trades else 0.0,
        reward_per_trade_pct=round(reward_per_trade_pct, 2),
        avg_win=round(
            (rev_res.metrics.avg_win * rev_res.metrics.wins + vs_res.metrics.avg_win * vs_res.metrics.wins)
            / max(1, total_wins),
            2,
        )
        if total_wins
        else 0.0,
        avg_loss=round(
            (rev_res.metrics.avg_loss * rev_res.metrics.losses + vs_res.metrics.avg_loss * vs_res.metrics.losses)
            / max(1, total_losses),
            2,
        )
        if total_losses
        else 0.0,
        longest_win_streak=max(rev_res.metrics.longest_win_streak, vs_res.metrics.longest_win_streak),
        longest_loss_streak=max(rev_res.metrics.longest_loss_streak, vs_res.metrics.longest_loss_streak),
        total_fees=total_fees,
    )
    return (
        BacktestResult(
            metrics=metrics,
            equity_curve=eq_df,
            trades_df=trades_df,
            monthly_returns=monthly_df,
            params=rev_res.params,
        ),
        round(corr, 4),
    )
