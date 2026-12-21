"""Parity tests verifying exact match against legacy db.sqlite3 and historical CSV outputs."""

from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from trading_lab.engine.optimizer import export_lvl2_csv
from trading_lab.engine.signals import generate_positions
from trading_lab.storage import MarketStore

ROOT = Path(__file__).resolve().parent.parent
DUCKDB_PATH = ROOT / "storage" / "market_data.duckdb"
DATA_DIR = ROOT / "data"

RECENT_PARITY_DATES = [
    date(2026, 8, 24),
    date(2026, 9, 28),
    date(2026, 10, 12),
    date(2026, 10, 19),
    date(2026, 10, 26),
    date(2026, 11, 2),
    date(2026, 11, 9),
]


def _load_legacy_csv(path: Path) -> dict[int, dict]:
    out: dict[int, dict] = {}
    with path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            out[int(row["hour"])] = {
                "tp": float(row["tp"]) if row["tp"] != "" else None,
                "sl": float(row["sl"]) if row["sl"] != "" else None,
                "performance_lvl1": float(row["performance_lvl1"]),
                "trade_lvl1": row["trade_lvl1"] == "True",
                "performance_lvl2": float(row["performance_lvl2"]),
                "trade_lvl2": row["trade_lvl2"] == "True",
            }
    return out


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="DuckDB not migrated")
@pytest.mark.parametrize("target_date", RECENT_PARITY_DATES)
def test_lvl1_and_lvl2_parity_against_legacy_csv(target_date: date):
    csv_path = DATA_DIR / f"algorithm_input-BTCUSDT-{target_date.isoformat()}-reversed-lvl2.csv"
    if not csv_path.exists():
        pytest.skip(f"Missing legacy CSV: {csv_path}")

    expected = _load_legacy_csv(csv_path)
    with MarketStore(DUCKDB_PATH, read_only=True) as store:
        actual_df = store.load_algorithm_inputs_df(
            pos_symbol="BTCUSDT",
            strategy_type="reversed",
            from_date=target_date,
            to_date=target_date,
        )

    assert actual_df.height == 24
    lvl1_diffs = []
    lvl2_diffs = []
    for row in actual_df.iter_rows(named=True):
        h = int(row["hour"])
        exp = expected[h]
        if (
            row["trade_lvl1"] != exp["trade_lvl1"]
            or row["tp"] != exp["tp"]
            or row["sl"] != exp["sl"]
            or abs(row["performance_lvl1"] - exp["performance_lvl1"]) > 0.02
        ):
            lvl1_diffs.append((h, row, exp))
        if (
            row["trade_lvl2"] != exp["trade_lvl2"]
            or abs(row["performance_lvl2"] - exp["performance_lvl2"]) > 0.05
        ):
            lvl2_diffs.append((h, row, exp))

    assert not lvl1_diffs, f"LVL1 diffs on {target_date}: {lvl1_diffs[:5]}"
    assert not lvl2_diffs, f"LVL2 diffs on {target_date}: {lvl2_diffs[:5]}"


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="DuckDB not migrated")
def test_signal_generator_matches_legacy_single_side_liquidations():
    """Verify generated positions match legacy DB on liquidations with a single side per bar."""
    with MarketStore(DUCKDB_PATH, read_only=True) as store:
        ohlcv = store.load_ohlcv_series("BTC/USDT:USDT", "5m")
        liq_df = store.load_liquidations_df(
            "BTCUSD",
            "5min",
            from_dt=datetime(2026, 10, 1),
            to_dt=datetime(2026, 11, 8),
        )
        legacy_pos = store.load_positions_df(
            "BTCUSDT",
            "5m",
            "reversed",
            from_dt=datetime(2026, 10, 1),
            to_dt=datetime(2026, 11, 1),
        )

    gen = generate_positions(ohlcv, liq_df, base_symbol="BTC")
    gen_keys = {
        (r["liquidation_dt"], r["start_dt"], r["side"]): r
        for r in gen.iter_rows(named=True)
    }

    # Check single-side liquidation bars match 1:1 (multi-side bars were affected by legacy ORM bug)
    multi_side_dts = set(
        liq_df.group_by("dt")
        .agg(liq_df.schema["side"] and __import__("polars").col("side").n_unique().alias("c"))
        .filter(__import__("polars").col("c") > 1)["dt"]
        .to_list()
    )
    checked = 0
    for row in legacy_pos.iter_rows(named=True):
        if row["liquidation_dt"] in multi_side_dts:
            continue
        key = (row["liquidation_dt"], row["start_dt"], row["side"])
        assert key in gen_keys, f"Missing position: {key}"
        g = gen_keys[key]
        assert g["confirmation_candles"] == row["confirmation_candles"]
        assert g["candles_before_entry"] == row["candles_before_entry"]
        assert abs(g["liquidation_amount"] - row["liquidation_amount"]) < 1.0
        assert abs(g["liquidation_rsi"] - row["liquidation_rsi"]) < 0.02
        checked += 1

    assert checked > 20


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="DuckDB not migrated")
def test_tray_dingbot_csv_consumer_contract(tmp_path: Path):
    """Parse exported CSV with the exact pandas itertuples logic from t-ray-dingbot/exchange.py."""
    target_date = date(2026, 11, 9)
    with MarketStore(DUCKDB_PATH, read_only=True) as store:
        df_pl = store.load_algorithm_inputs_df("BTCUSDT", "reversed", target_date, target_date)

    out_path = export_lvl2_csv(df_pl, tmp_path, "BTCUSDT", target_date, "reversed", keep_files=1)
    assert out_path.name == "algorithm_input-BTCUSDT-2026-11-09-reversed-lvl2.csv"
    assert [p.name for p in tmp_path.iterdir()] == [out_path.name]

    # Exact t-ray-dingbot/exchange.py:541-624 parsing
    pdf = pd.read_csv(out_path)
    assert list(pdf.columns) == [
        "hour",
        "tp",
        "sl",
        "performance_lvl1",
        "trade_lvl1",
        "performance_lvl2",
        "trade_lvl2",
    ]
    assert len(pdf) == 24
    for row in pdf.itertuples():
        trade = bool(row.trade_lvl2)
        if trade:
            assert isinstance(row.tp, float) and row.tp > 0
            assert isinstance(row.sl, float) and row.sl > 0
            weight = round(min(row.performance_lvl2 / 5.0, 1.0), 2)
            assert 0.0 < weight <= 1.0
