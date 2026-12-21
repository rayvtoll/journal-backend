"""Unit tests for the unified simulator and atomic CSV export/pruning."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl

from trading_lab.engine.market_data import OHLCVSeries, dt_to_sec
from trading_lab.engine.optimizer import export_lvl2_csv, format_lvl2_csv
from trading_lab.engine.simulator import (
    BLOFIN_LIMIT_ORDER_FEE,
    BLOFIN_MARKET_ORDER_FEE,
    simulate_single_trade_detailed,
    simulate_single_trade_fast,
)


def _make_series(candles: list[tuple[float, float, float, float]]) -> OHLCVSeries:
    base = dt_to_sec(datetime(2026, 1, 5, 12, 0))
    n = len(candles)
    return OHLCVSeries(
        symbol="BTC/USDT:USDT",
        timeframe="5m",
        ts=np.array([base + i * 300 for i in range(n)], dtype=np.int64),
        open=np.array([c[0] for c in candles], dtype=np.float64),
        high=np.array([c[1] for c in candles], dtype=np.float64),
        low=np.array([c[2] for c in candles], dtype=np.float64),
        close=np.array([c[3] for c in candles], dtype=np.float64),
        volume=np.ones(n, dtype=np.float64),
    )


def test_sl_precedes_tp_on_same_candle():
    # Entry long at open=100 -> 100.0 (round(99.99, 1)), SL=1%, TP=2%
    # Candle hits both low=98 and high=105 -> must resolve as SL
    series = _make_series([(100.0, 105.0, 98.0, 102.0)])
    t = simulate_single_trade_fast(
        series,
        int(series.ts[0]),
        int(series.ts[0]) + 3600,
        is_long=True,
        tp=2.0,
        sl=1.0,
        capital_base=100.0,
    )
    assert t is not None
    assert t.exit_reason == "SL"
    assert t.net_pnl < 0


def test_short_partial_tp_works_correctly():
    # Verify legacy what_if.py direction='long' bug inside SHORT branch is fixed.
    # Entry short at open=10000 -> 10001.0, TP=4%, SL=1%, partial TP1 at 50% of TP (9800.98) for 50% size
    series = _make_series(
        [
            (10000.0, 10020.0, 9950.0, 9970.0),
            (9970.0, 9980.0, 9790.0, 9800.0),  # hits TP1
            (9800.0, 9820.0, 9580.0, 9600.0),  # hits final TP
        ]
    )
    trade, events = simulate_single_trade_detailed(
        series,
        int(series.ts[0]),
        int(series.ts[0]) + 3600,
        is_long=False,
        tp=4.0,
        sl=1.0,
        capital_base=1000.0,
        entry_fee_rate=BLOFIN_LIMIT_ORDER_FEE,
        exit_sl_fee_rate=BLOFIN_MARKET_ORDER_FEE,
        exit_tp_fee_rate=BLOFIN_LIMIT_ORDER_FEE,
        sl_slippage_pct=0.0,
        partial_tps=((50.0, 50.0),),
    )
    assert trade is not None
    assert trade.exit_reason == "TP"
    assert trade.gross_pnl > 0
    # open fee + partial TP1 + final TP
    assert len(events) == 3
    # Average exit should be ~3% gain on initial_amount (50% @ 2%, 50% @ 4%)
    expected_gross = trade.entry_price * (0.02 * 0.5 + 0.04 * 0.5) * trade.amount
    assert abs(trade.gross_pnl - expected_gross) < 0.05


def test_sl_to_entry_prevents_full_loss():
    series = _make_series(
        [
            (10000.0, 10010.0, 9990.0, 10000.0),
            (10000.0, 10250.0, 9995.0, 10200.0),  # hits 50% of 4% TP -> moves SL to 0%
            (10200.0, 10210.0, 9990.0, 9995.0),   # stops out at entry
        ]
    )
    trade, _ = simulate_single_trade_detailed(
        series,
        int(series.ts[0]),
        int(series.ts[0]) + 3600,
        is_long=True,
        tp=4.0,
        sl=1.0,
        capital_base=1000.0,
        sl_slippage_pct=0.0,
        use_sl_to_entry=True,
        sl_to_entry_pct=50.0,
    )
    assert trade is not None
    assert trade.exit_reason == "SL"
    assert trade.exit_price == trade.entry_price
    assert trade.gross_pnl == 0.0


def test_atomic_export_format_and_pruning(tmp_path: Path):
    rows = [
        {
            "hour": h,
            "tp": 7.0 if h % 2 == 0 else None,
            "sl": 1.4 if h % 2 == 0 else None,
            "performance_lvl1": 1.25 if h % 2 == 0 else -0.5,
            "trade_lvl1": h % 2 == 0,
            "performance_lvl2": 0.5 if h == 0 else -1.0,
            "trade_lvl2": h == 0,
        }
        for h in range(24)
    ]
    df = pl.DataFrame(rows)

    csv_text = format_lvl2_csv(df)
    lines = csv_text.strip().splitlines()
    assert lines[0] == "hour,tp,sl,performance_lvl1,trade_lvl1,performance_lvl2,trade_lvl2"
    assert lines[1] == "0,7.0,1.4,1.25,True,0.5,True"
    assert lines[2] == "1,,,-0.5,False,-1.0,False"
    assert len(lines) == 25

    export_lvl2_csv(df, tmp_path, "BTCUSDT", date(2026, 12, 7), keep_files=1)
    p2 = export_lvl2_csv(df, tmp_path, "BTCUSDT", date(2026, 12, 14), keep_files=1)

    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["algorithm_input-BTCUSDT-2026-12-14-reversed-lvl2.csv"]
    assert p2.exists()
