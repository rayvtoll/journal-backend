"""Unit tests for Binance liquidation shadow logger and Value Sweep WF 6m SL optimizer."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import polars as pl

from trading_lab.engine.market_data import OHLCVSeries, dt_to_sec
from trading_lab.engine.value_sweep_optimizer import (
    compute_value_sweep_sl_walkforward,
    export_value_sweep_sl_csv,
    format_value_sweep_sl_csv,
)
from trading_lab.ingest.binance_shadow import (
    ShadowAggregator,
    build_stream_urls,
    get_shadow_stats,
    init_shadow_db,
    load_shadow_as_polars,
    parse_force_order_event,
)


def test_build_stream_urls():
    urls = build_stream_urls(["BTC", "ETH"])
    assert urls["usdt_m"] == (
        "wss://fstream.binance.com/stream?streams="
        "btcusdt@forceOrder/btcusdc@forceOrder/ethusdt@forceOrder/ethusdc@forceOrder"
    )
    assert urls["coin_m"] == (
        "wss://dstream.binance.com/stream?streams="
        "btcusd_perp@forceOrder/ethusd_perp@forceOrder"
    )


def test_parse_force_order_usdt_and_coin_m():
    trade_ms = int(datetime(2026, 12, 21, 12, 7, 45, tzinfo=timezone.utc).timestamp() * 1000)

    # USDT-M SELL = LONG liq, usd = qty * avg_price
    usdt_payload = {
        "stream": "btcusdt@forceOrder",
        "data": {
            "e": "forceOrder",
            "E": trade_ms + 50,
            "o": {
                "s": "BTCUSDT",
                "S": "SELL",
                "q": "0.5",
                "z": "0.5",
                "p": "45000.0",
                "ap": "45100.0",
                "T": trade_ms,
            },
        },
    }
    ev_u = parse_force_order_event(usdt_payload, "usdt_m", tz_name="Europe/Amsterdam")
    assert ev_u is not None
    assert ev_u.side == "LONG"
    assert ev_u.usd_amount == 0.5 * 45100.0
    assert ev_u.bucket_ts_utc % 300 == 0
    assert ev_u.dt_local == "2026-12-21 13:05:00"

    # COIN-M BTC BUY = SHORT liq, usd = qty * 100
    coin_btc_payload = {
        "e": "forceOrder",
        "o": {"s": "BTCUSD_PERP", "S": "BUY", "z": "25", "ap": "45000", "T": trade_ms},
    }
    ev_cb = parse_force_order_event(coin_btc_payload, "coin_m", tz_name="UTC")
    assert ev_cb is not None
    assert ev_cb.side == "SHORT"
    assert ev_cb.usd_amount == 2500.0
    assert ev_cb.dt_local == "2026-12-21 12:05:00"

    # COIN-M ETH SELL = LONG liq, usd = qty * 10
    coin_eth_payload = {
        "e": "forceOrder",
        "o": {"s": "ETHUSD_PERP", "S": "SELL", "z": "12", "ap": "3000", "T": trade_ms},
    }
    ev_ce = parse_force_order_event(coin_eth_payload, "coin_m", tz_name="UTC")
    assert ev_ce is not None
    assert ev_ce.side == "LONG"
    assert ev_ce.usd_amount == 120.0


def test_shadow_aggregator_dedup_and_sqlite_accumulation(tmp_path: Path):
    db = tmp_path / "shadow.sqlite"
    conn = init_shadow_db(db)
    agg = ShadowAggregator()
    trade_ms = int(datetime(2026, 12, 21, 12, 6, 0, tzinfo=timezone.utc).timestamp() * 1000)

    ev1 = parse_force_order_event(
        {"e": "forceOrder", "o": {"s": "BTCUSDT", "S": "SELL", "z": "0.2", "ap": "50000", "T": trade_ms}},
        "usdt_m",
        tz_name="UTC",
    )
    ev2 = parse_force_order_event(
        {"e": "forceOrder", "o": {"s": "BTCUSDT", "S": "SELL", "z": "0.3", "ap": "50000", "T": trade_ms + 2000}},
        "usdt_m",
        tz_name="UTC",
    )
    assert ev1 is not None and ev2 is not None
    assert agg.add(ev1) is True
    assert agg.add(ev1) is False  # deduped
    assert agg.flush_to_sqlite(conn) == 1

    # Second flush into the same 5m bucket must accumulate cleanly
    assert agg.add(ev2) is True
    assert agg.flush_to_sqlite(conn) == 1
    conn.close()

    stats = get_shadow_stats(db)
    assert stats is not None
    assert len(stats["markets"]) == 1
    m = stats["markets"][0]
    assert m["buckets"] == 1
    assert m["orders"] == 2
    assert m["total_usd"] == 25_000.0

    df = load_shadow_as_polars(db, market_type="usdt_m")
    assert df.height == 1
    assert df["amount"][0] == 25_000.0
    assert df["side"][0] == "LONG"


def test_vs_sl_cold_start_and_atomic_export(tmp_path: Path):
    # Minimal flat OHLCV + empty liquidations -> must fall back cleanly to 1.0%
    base_sec = dt_to_sec(datetime(2026, 6, 1, 0, 0))
    ts = np.array([base_sec + 300 * i for i in range(100)], dtype=np.int64)
    ones = np.full(100, 50_000.0, dtype=np.float64)
    ohlcv = OHLCVSeries(
        symbol="BTC/USDT:USDT",
        timeframe="5m",
        ts=ts,
        open=ones,
        high=ones + 10.0,
        low=ones - 10.0,
        close=ones,
        volume=np.full(100, 10.0, dtype=np.float64),
    )
    empty_liq = pl.DataFrame(
        schema={
            "symbol": pl.String,
            "timeframe": pl.String,
            "dt": pl.Datetime("us"),
            "side": pl.String,
            "amount": pl.Float64,
        }
    )
    df = compute_value_sweep_sl_walkforward(
        ohlcv=ohlcv,
        liquidations_df=empty_liq,
        target_dates=[date(2026, 12, 14), date(2026, 12, 21)],
    )
    assert df.height == 2
    assert df["sl"].to_list() == [1.0, 1.0]
    assert df["trades_6m"].to_list() == [0, 0]

    # Put a reversed lvl2 CSV alongside to verify pruning never touches it
    rev_file = tmp_path / "algorithm_input-BTCUSDT-2026-12-21-reversed-lvl2.csv"
    rev_file.write_text("hour,tp,sl\n", encoding="utf-8")

    p1 = export_value_sweep_sl_csv(df.filter(pl.col("input_date") == date(2026, 12, 14)), tmp_path, "BTCUSDT", date(2026, 12, 14), keep_files=1)
    p2 = export_value_sweep_sl_csv(df.filter(pl.col("input_date") == date(2026, 12, 21)), tmp_path, "BTCUSDT", date(2026, 12, 21), keep_files=1)
    assert not p1.exists()
    assert p2.exists()
    assert rev_file.exists()

    lines = format_value_sweep_sl_csv(df.filter(pl.col("input_date") == date(2026, 12, 21))).strip().splitlines()
    assert lines[0] == "input_date,sl,score_6m,trades_6m,win_rate_6m,lookback_days,min_liq"
    assert len(lines) == 2
    assert lines[1].startswith("2026-12-21,1.0,")
