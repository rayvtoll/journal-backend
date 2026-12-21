"""Unit and integration tests for FRVP indicators, Value Sweep backtester, and combined portfolio."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pytest

from trading_lab.engine.backtest import (
    BacktestParams,
    ValueSweepParams,
    combine_backtest_results,
    compute_value_sweep_tp_pct,
    run_algorithm_backtest,
    run_value_sweep_backtest,
)
from trading_lab.engine.indicators import compute_frvp_slice
from trading_lab.storage import MarketStore

ROOT = Path(__file__).resolve().parent.parent
DUCKDB_PATH = ROOT / "storage" / "market_data.duckdb"


def test_compute_frvp_slice_exact_poc_and_value_area():
    # Concentrated volume around 100.0, small tails at 95 and 105
    lows = np.array([95.0, 99.9, 99.9, 100.0, 104.9])
    highs = np.array([95.1, 100.0, 100.1, 100.1, 105.0])
    vols = np.array([1.0, 50.0, 50.0, 50.0, 1.0])
    res = compute_frvp_slice(lows, highs, vols, va_pct=0.90, bin_pct=0.001)
    assert res is not None
    poc, val, vah = res
    assert 99.8 <= poc <= 100.2
    assert val <= poc <= vah
    assert val > 95.0 and vah < 105.0


def test_compute_value_sweep_tp_pct_clamps_correctly():
    p_va = ValueSweepParams(tp_mode="va_width", tp_va_mult=0.75, tp_min_pct=2.0, tp_max_pct=7.0)
    assert compute_value_sweep_tp_pct(p_va, 1.5) == 2.0
    assert compute_value_sweep_tp_pct(p_va, 5.0) == 3.75
    assert compute_value_sweep_tp_pct(p_va, 12.0) == 7.0

    p_fix = ValueSweepParams(tp_mode="fixed", tp_fixed_pct=3.0)
    assert compute_value_sweep_tp_pct(p_fix, 12.0) == 3.0


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="DuckDB not migrated")
def test_value_sweep_backtest_and_combined_portfolio():
    with MarketStore(DUCKDB_PATH, read_only=True) as store:
        ohlcv = store.load_ohlcv_series("BTC/USDT:USDT", "5m")
        liq_df = store.load_liquidations_df("BTCUSD", "5min")
        pos_df = store.load_positions_df("BTCUSDT", "5m", "reversed")
        algo_df = store.load_algorithm_inputs_df("BTCUSDT", "reversed")

    assert ValueSweepParams().min_liquidation_amount == 10_000.0

    vs_va_2k = run_value_sweep_backtest(
        ohlcv,
        liq_df,
        ValueSweepParams(
            start_date=date(2025, 5, 1),
            min_liquidation_amount=2000.0,
            sl_pct=1.0,
            tp_mode="va_width",
        ),
    )
    vs_va = run_value_sweep_backtest(
        ohlcv,
        liq_df,
        ValueSweepParams(start_date=date(2025, 5, 1), sl_mode="fixed", sl_pct=1.0, tp_mode="va_width"),
    )
    assert vs_va.metrics.trades >= 50
    assert vs_va.metrics.trades < vs_va_2k.metrics.trades
    assert vs_va.metrics.total_return_pct > 0
    tps = vs_va.trades_df["tp"].to_list()
    assert all(2.0 <= t <= 7.0 for t in tps)

    vs_wf = run_value_sweep_backtest(
        ohlcv,
        liq_df,
        ValueSweepParams(start_date=date(2025, 5, 1), sl_mode="wf_6m", sl_pct=1.0, tp_mode="va_width"),
    )
    assert vs_wf.metrics.trades >= 50
    assert vs_wf.metrics.total_return_pct > 0
    assert set(vs_wf.trades_df["sl"].to_list()).issubset({0.8, 1.0, 1.2, 1.5, 2.0, 2.5})

    vs_fix = run_value_sweep_backtest(
        ohlcv,
        liq_df,
        ValueSweepParams(start_date=date(2025, 5, 1), sl_mode="fixed", sl_pct=1.0, tp_mode="fixed", tp_fixed_pct=3.0),
    )
    assert vs_fix.metrics.trades >= 50
    assert vs_fix.metrics.total_return_pct > 0

    rev_res = run_algorithm_backtest(
        ohlcv,
        pos_df,
        algo_df,
        BacktestParams(start_date=date(2025, 5, 1), smooth_out_setups=True),
    )
    comb_res, corr = combine_backtest_results(rev_res, vs_va)
    assert -0.25 <= corr <= 0.25
    assert comb_res.metrics.trades == rev_res.metrics.trades + vs_va.metrics.trades
    assert comb_res.metrics.final_capital > rev_res.metrics.final_capital
