"""Embedded DuckDB storage layer with bulk Polars upserts and offline SQLite migration."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import sqlite3
from typing import Any

import duckdb
import numpy as np
import polars as pl

from trading_lab.engine.market_data import OHLCVSeries

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ohlcv (
    symbol VARCHAR NOT NULL,
    timeframe VARCHAR NOT NULL,
    dt TIMESTAMP NOT NULL,
    open DOUBLE NOT NULL,
    high DOUBLE NOT NULL,
    low DOUBLE NOT NULL,
    close DOUBLE NOT NULL,
    volume DOUBLE NOT NULL,
    PRIMARY KEY (symbol, timeframe, dt)
);

CREATE TABLE IF NOT EXISTS liquidations (
    symbol VARCHAR NOT NULL,
    timeframe VARCHAR NOT NULL,
    dt TIMESTAMP NOT NULL,
    side VARCHAR NOT NULL,
    amount DOUBLE NOT NULL,
    PRIMARY KEY (symbol, timeframe, dt, side)
);

CREATE TABLE IF NOT EXISTS positions (
    symbol VARCHAR NOT NULL,
    timeframe VARCHAR NOT NULL,
    strategy_type VARCHAR NOT NULL,
    liquidation_dt TIMESTAMP NOT NULL,
    start_dt TIMESTAMP NOT NULL,
    side VARCHAR NOT NULL,
    confirmation_candles INTEGER,
    candles_before_entry INTEGER,
    liquidation_amount DOUBLE,
    nr_of_liquidations INTEGER,
    liquidation_rsi DOUBLE,
    liquidation_atr DOUBLE,
    PRIMARY KEY (symbol, timeframe, strategy_type, liquidation_dt, start_dt, side)
);

CREATE TABLE IF NOT EXISTS algorithm_inputs (
    symbol VARCHAR NOT NULL,
    strategy_type VARCHAR NOT NULL,
    input_date DATE NOT NULL,
    hour TINYINT NOT NULL,
    tp DOUBLE,
    sl DOUBLE,
    performance_lvl1 DOUBLE NOT NULL,
    trade_lvl1 BOOLEAN NOT NULL,
    performance_lvl2 DOUBLE,
    trade_lvl2 BOOLEAN,
    trades INTEGER,
    PRIMARY KEY (symbol, strategy_type, input_date, hour)
);

CREATE TABLE IF NOT EXISTS value_sweep_sl_inputs (
    symbol VARCHAR NOT NULL,
    input_date DATE NOT NULL,
    sl DOUBLE NOT NULL,
    score_6m DOUBLE NOT NULL,
    trades_6m INTEGER NOT NULL,
    win_rate_6m DOUBLE NOT NULL,
    lookback_days INTEGER NOT NULL,
    min_liq DOUBLE NOT NULL,
    PRIMARY KEY (symbol, input_date)
);
"""


def _parse_sqlite_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1]
    if "+" in s[10:]:
        s = s[: s.find("+", 10)]
    return datetime.fromisoformat(s)


class MarketStore:
    """Thin DuckDB wrapper for OHLCV, liquidations, positions, and algorithm inputs."""

    def __init__(self, db_path: Path, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.read_only = read_only
        if not read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(self.db_path), read_only=read_only)
        if not read_only:
            self.init_schema()

    def init_schema(self) -> None:
        self.con.execute(SCHEMA_SQL)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> "MarketStore":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Bulk Upserts (single transaction via Polars zero-copy registration)
    # ------------------------------------------------------------------

    def upsert_ohlcv(self, df: pl.DataFrame) -> int:
        if df.is_empty():
            return 0
        ordered = df.select(
            [
                pl.col("symbol").cast(pl.String),
                pl.col("timeframe").cast(pl.String),
                pl.col("dt").cast(pl.Datetime("us")),
                pl.col("open").cast(pl.Float64),
                pl.col("high").cast(pl.Float64),
                pl.col("low").cast(pl.Float64),
                pl.col("close").cast(pl.Float64),
                pl.col("volume").cast(pl.Float64),
            ]
        ).unique(subset=["symbol", "timeframe", "dt"], keep="last")
        self.con.register("_ohlcv_batch", ordered)
        try:
            self.con.execute(
                """
                INSERT OR REPLACE INTO ohlcv
                    (symbol, timeframe, dt, open, high, low, close, volume)
                SELECT symbol, timeframe, dt, open, high, low, close, volume
                FROM _ohlcv_batch
                """
            )
        finally:
            self.con.unregister("_ohlcv_batch")
        return ordered.height

    def upsert_liquidations(self, df: pl.DataFrame) -> int:
        if df.is_empty():
            return 0
        ordered = df.select(
            [
                pl.col("symbol").cast(pl.String),
                pl.col("timeframe").cast(pl.String),
                pl.col("dt").cast(pl.Datetime("us")),
                pl.col("side").cast(pl.String),
                pl.col("amount").cast(pl.Float64),
            ]
        ).unique(subset=["symbol", "timeframe", "dt", "side"], keep="last")
        self.con.register("_liq_batch", ordered)
        try:
            self.con.execute(
                """
                INSERT OR REPLACE INTO liquidations
                    (symbol, timeframe, dt, side, amount)
                SELECT symbol, timeframe, dt, side, amount
                FROM _liq_batch
                """
            )
        finally:
            self.con.unregister("_liq_batch")
        return ordered.height

    def upsert_positions(self, df: pl.DataFrame) -> int:
        if df.is_empty():
            return 0
        ordered = df.select(
            [
                pl.col("symbol").cast(pl.String),
                pl.col("timeframe").cast(pl.String),
                pl.col("strategy_type").cast(pl.String),
                pl.col("liquidation_dt").cast(pl.Datetime("us")),
                pl.col("start_dt").cast(pl.Datetime("us")),
                pl.col("side").cast(pl.String),
                pl.col("confirmation_candles").cast(pl.Int32),
                pl.col("candles_before_entry").cast(pl.Int32),
                pl.col("liquidation_amount").cast(pl.Float64),
                pl.col("nr_of_liquidations").cast(pl.Int32),
                pl.col("liquidation_rsi").cast(pl.Float64),
                pl.col("liquidation_atr").cast(pl.Float64),
            ]
        ).unique(
            subset=[
                "symbol",
                "timeframe",
                "strategy_type",
                "liquidation_dt",
                "start_dt",
                "side",
            ],
            keep="last",
        )
        self.con.register("_pos_batch", ordered)
        try:
            self.con.execute(
                """
                INSERT OR REPLACE INTO positions
                    (symbol, timeframe, strategy_type, liquidation_dt, start_dt, side,
                     confirmation_candles, candles_before_entry, liquidation_amount,
                     nr_of_liquidations, liquidation_rsi, liquidation_atr)
                SELECT symbol, timeframe, strategy_type, liquidation_dt, start_dt, side,
                       confirmation_candles, candles_before_entry, liquidation_amount,
                       nr_of_liquidations, liquidation_rsi, liquidation_atr
                FROM _pos_batch
                """
            )
        finally:
            self.con.unregister("_pos_batch")
        return ordered.height

    def upsert_algorithm_inputs(self, df: pl.DataFrame) -> int:
        if df.is_empty():
            return 0
        ordered = df.select(
            [
                pl.col("symbol").cast(pl.String),
                pl.col("strategy_type").cast(pl.String),
                pl.col("input_date").cast(pl.Date),
                pl.col("hour").cast(pl.Int8),
                pl.col("tp").cast(pl.Float64),
                pl.col("sl").cast(pl.Float64),
                pl.col("performance_lvl1").cast(pl.Float64),
                pl.col("trade_lvl1").cast(pl.Boolean),
                pl.col("performance_lvl2").cast(pl.Float64),
                pl.col("trade_lvl2").cast(pl.Boolean),
                pl.col("trades").cast(pl.Int32),
            ]
        ).unique(
            subset=["symbol", "strategy_type", "input_date", "hour"],
            keep="last",
        )
        self.con.register("_algo_batch", ordered)
        try:
            self.con.execute(
                """
                INSERT OR REPLACE INTO algorithm_inputs
                    (symbol, strategy_type, input_date, hour, tp, sl,
                     performance_lvl1, trade_lvl1, performance_lvl2, trade_lvl2, trades)
                SELECT symbol, strategy_type, input_date, hour, tp, sl,
                       performance_lvl1, trade_lvl1, performance_lvl2, trade_lvl2, trades
                FROM _algo_batch
                """
            )
        finally:
            self.con.unregister("_algo_batch")
        return ordered.height

    def upsert_value_sweep_sl_inputs(self, df: pl.DataFrame) -> int:
        if df.is_empty():
            return 0
        ordered = df.select(
            [
                pl.col("symbol").cast(pl.String),
                pl.col("input_date").cast(pl.Date),
                pl.col("sl").cast(pl.Float64),
                pl.col("score_6m").cast(pl.Float64),
                pl.col("trades_6m").cast(pl.Int32),
                pl.col("win_rate_6m").cast(pl.Float64),
                pl.col("lookback_days").cast(pl.Int32),
                pl.col("min_liq").cast(pl.Float64),
            ]
        ).unique(subset=["symbol", "input_date"], keep="last")
        self.con.register("_vs_sl_batch", ordered)
        try:
            self.con.execute(
                """
                INSERT OR REPLACE INTO value_sweep_sl_inputs
                    (symbol, input_date, sl, score_6m, trades_6m, win_rate_6m, lookback_days, min_liq)
                SELECT symbol, input_date, sl, score_6m, trades_6m, win_rate_6m, lookback_days, min_liq
                FROM _vs_sl_batch
                """
            )
        finally:
            self.con.unregister("_vs_sl_batch")
        return ordered.height

    # ------------------------------------------------------------------
    # Offline SQLite Migration (zero network/extension dependency)
    # ------------------------------------------------------------------

    def migrate_from_sqlite(self, sqlite_path: Path, batch_size: int = 100_000) -> dict[str, int]:
        """Import core_ohlcv, core_liquidation, and core_position from legacy Django SQLite DB."""
        sqlite_path = Path(sqlite_path)
        if not sqlite_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {sqlite_path}")

        counts = {"ohlcv": 0, "liquidations": 0, "positions": 0}
        src = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
        try:
            # 1. OHLCV
            cur = src.execute(
                "SELECT symbol, timeframe, datetime, open, high, low, close, volume FROM core_ohlcv"
            )
            while rows := cur.fetchmany(batch_size):
                df = pl.DataFrame(
                    {
                        "symbol": [r[0] for r in rows],
                        "timeframe": [r[1] for r in rows],
                        "dt": [_parse_sqlite_dt(r[2]) for r in rows],
                        "open": [float(r[3]) for r in rows],
                        "high": [float(r[4]) for r in rows],
                        "low": [float(r[5]) for r in rows],
                        "close": [float(r[6]) for r in rows],
                        "volume": [float(r[7]) for r in rows],
                    },
                    schema_overrides={"dt": pl.Datetime("us")},
                )
                counts["ohlcv"] += self.upsert_ohlcv(df)

            # 2. Liquidations
            cur = src.execute(
                "SELECT symbol, timeframe, datetime, side, amount FROM core_liquidation"
            )
            while rows := cur.fetchmany(batch_size):
                df = pl.DataFrame(
                    {
                        "symbol": [r[0] for r in rows],
                        "timeframe": [r[1] for r in rows],
                        "dt": [_parse_sqlite_dt(r[2]) for r in rows],
                        "side": [r[3] for r in rows],
                        "amount": [float(r[4]) for r in rows],
                    },
                    schema_overrides={"dt": pl.Datetime("us")},
                )
                counts["liquidations"] += self.upsert_liquidations(df)

            # 3. Positions
            cur = src.execute(
                """
                SELECT symbol, timeframe, strategy_type, liquidation_datetime, start, side,
                       confirmation_candles, candles_before_entry, liquidation_amount,
                       nr_of_liquidations, liquidation_rsi, liquidation_atr
                FROM core_position
                """
            )
            while rows := cur.fetchmany(batch_size):
                df = pl.DataFrame(
                    {
                        "symbol": [r[0] for r in rows],
                        "timeframe": [r[1] for r in rows],
                        "strategy_type": [r[2] for r in rows],
                        "liquidation_dt": [_parse_sqlite_dt(r[3]) for r in rows],
                        "start_dt": [_parse_sqlite_dt(r[4]) for r in rows],
                        "side": [r[5] for r in rows],
                        "confirmation_candles": [r[6] for r in rows],
                        "candles_before_entry": [r[7] for r in rows],
                        "liquidation_amount": [
                            float(r[8]) if r[8] is not None else None for r in rows
                        ],
                        "nr_of_liquidations": [r[9] for r in rows],
                        "liquidation_rsi": [
                            float(r[10]) if r[10] is not None else None for r in rows
                        ],
                        "liquidation_atr": [
                            float(r[11]) if r[11] is not None else None for r in rows
                        ],
                    },
                    schema_overrides={
                        "liquidation_dt": pl.Datetime("us"),
                        "start_dt": pl.Datetime("us"),
                        "confirmation_candles": pl.Int32,
                        "candles_before_entry": pl.Int32,
                        "liquidation_amount": pl.Float64,
                        "nr_of_liquidations": pl.Int32,
                        "liquidation_rsi": pl.Float64,
                        "liquidation_atr": pl.Float64,
                    },
                )
                counts["positions"] += self.upsert_positions(df)
        finally:
            src.close()

        return counts

    # ------------------------------------------------------------------
    # Fast Loaders
    # ------------------------------------------------------------------

    def load_ohlcv_series(self, ohlcv_symbol: str, timeframe: str = "5m") -> OHLCVSeries:
        """Load OHLCV directly into contiguous sorted 1D NumPy arrays."""
        cols = self.con.execute(
            """
            SELECT
                CAST(epoch(dt) AS BIGINT) AS ts,
                open, high, low, close, volume
            FROM ohlcv
            WHERE symbol = ? AND timeframe = ?
            ORDER BY dt ASC
            """,
            [ohlcv_symbol, timeframe],
        ).fetchnumpy()
        if cols["ts"].size == 0:
            empty_f = np.empty(0, dtype=np.float64)
            return OHLCVSeries(
                symbol=ohlcv_symbol,
                timeframe=timeframe,
                ts=np.empty(0, dtype=np.int64),
                open=empty_f,
                high=empty_f,
                low=empty_f,
                close=empty_f,
                volume=empty_f,
            )
        return OHLCVSeries(
            symbol=ohlcv_symbol,
            timeframe=timeframe,
            ts=np.ascontiguousarray(cols["ts"], dtype=np.int64),
            open=np.ascontiguousarray(cols["open"], dtype=np.float64),
            high=np.ascontiguousarray(cols["high"], dtype=np.float64),
            low=np.ascontiguousarray(cols["low"], dtype=np.float64),
            close=np.ascontiguousarray(cols["close"], dtype=np.float64),
            volume=np.ascontiguousarray(cols["volume"], dtype=np.float64),
        )

    def load_liquidations_df(
        self,
        liq_prefix: str = "BTCUSD",
        timeframe: str = "5min",
        from_dt: datetime | None = None,
        to_dt: datetime | None = None,
    ) -> pl.DataFrame:
        clauses = ["starts_with(symbol, ?)", "timeframe = ?"]
        params: list[Any] = [liq_prefix, timeframe]
        if from_dt is not None:
            clauses.append("dt >= ?")
            params.append(from_dt)
        if to_dt is not None:
            clauses.append("dt <= ?")
            params.append(to_dt)
        where = " AND ".join(clauses)
        return pl.from_arrow(
            self.con.sql(
                f"""
                SELECT symbol, timeframe, dt, side, amount
                FROM liquidations
                WHERE {where}
                ORDER BY dt ASC, side ASC
                """,
                params=params,
            ).to_arrow_table()
        )

    def load_positions_df(
        self,
        pos_symbol: str = "BTCUSDT",
        timeframe: str = "5m",
        strategy_type: str | None = "reversed",
        from_dt: datetime | None = None,
        to_dt: datetime | None = None,
    ) -> pl.DataFrame:
        clauses = ["symbol = ?", "timeframe = ?"]
        params: list[Any] = [pos_symbol, timeframe]
        if strategy_type is not None:
            clauses.append("strategy_type = ?")
            params.append(strategy_type)
        if from_dt is not None:
            clauses.append("liquidation_dt >= ?")
            params.append(from_dt)
        if to_dt is not None:
            clauses.append("liquidation_dt < ?")
            params.append(to_dt)
        where = " AND ".join(clauses)
        return pl.from_arrow(
            self.con.sql(
                f"""
                SELECT symbol, timeframe, strategy_type, liquidation_dt, start_dt, side,
                       confirmation_candles, candles_before_entry, liquidation_amount,
                       nr_of_liquidations, liquidation_rsi, liquidation_atr
                FROM positions
                WHERE {where}
                ORDER BY liquidation_dt ASC, start_dt ASC
                """,
                params=params,
            ).to_arrow_table()
        )

    def load_algorithm_inputs_df(
        self,
        pos_symbol: str = "BTCUSDT",
        strategy_type: str = "reversed",
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> pl.DataFrame:
        clauses = ["symbol = ?", "strategy_type = ?"]
        params: list[Any] = [pos_symbol, strategy_type]
        if from_date is not None:
            clauses.append("input_date >= ?")
            params.append(from_date)
        if to_date is not None:
            clauses.append("input_date <= ?")
            params.append(to_date)
        where = " AND ".join(clauses)
        return pl.from_arrow(
            self.con.sql(
                f"""
                SELECT symbol, strategy_type, input_date, hour, tp, sl,
                       performance_lvl1, trade_lvl1, performance_lvl2, trade_lvl2, trades
                FROM algorithm_inputs
                WHERE {where}
                ORDER BY input_date ASC, hour ASC
                """,
                params=params,
            ).to_arrow_table()
        )

    def load_value_sweep_sl_inputs_df(
        self,
        pos_symbol: str = "BTCUSDT",
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> pl.DataFrame:
        clauses = ["symbol = ?"]
        params: list[Any] = [pos_symbol]
        if from_date is not None:
            clauses.append("input_date >= ?")
            params.append(from_date)
        if to_date is not None:
            clauses.append("input_date <= ?")
            params.append(to_date)
        where = " AND ".join(clauses)
        try:
            return pl.from_arrow(
                self.con.sql(
                    f"""
                    SELECT symbol, input_date, sl, score_6m, trades_6m, win_rate_6m, lookback_days, min_liq
                    FROM value_sweep_sl_inputs
                    WHERE {where}
                    ORDER BY input_date ASC
                    """,
                    params=params,
                ).to_arrow_table()
            )
        except duckdb.CatalogException:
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

    def get_latest_timestamps(self, ohlcv_symbol: str, liq_prefix: str) -> dict[str, datetime | None]:
        ohlcv_max = self.con.execute(
            "SELECT MAX(dt) FROM ohlcv WHERE symbol = ? AND timeframe = '5m'",
            [ohlcv_symbol],
        ).fetchone()[0]
        liq_max = self.con.execute(
            "SELECT MAX(dt) FROM liquidations WHERE starts_with(symbol, ?) AND timeframe = '5min'",
            [liq_prefix],
        ).fetchone()[0]
        pos_max = self.con.execute(
            "SELECT MAX(liquidation_dt) FROM positions WHERE symbol = ?",
            [f"{ohlcv_symbol.split('/', 1)[0]}USDT"],
        ).fetchone()[0]
        return {"ohlcv": ohlcv_max, "liquidations": liq_max, "positions": pos_max}

    def get_stats(self) -> dict[str, Any]:
        ohlcv_stats = self.con.execute(
            "SELECT COUNT(*), MIN(dt), MAX(dt) FROM ohlcv"
        ).fetchone()
        ohlcv_breakdown = self.con.execute(
            "SELECT symbol, timeframe, COUNT(*), MIN(dt), MAX(dt) FROM ohlcv GROUP BY symbol, timeframe ORDER BY symbol, timeframe"
        ).fetchall()
        liq_stats = self.con.execute(
            "SELECT COUNT(*), MIN(dt), MAX(dt) FROM liquidations"
        ).fetchone()
        pos_stats = self.con.execute(
            "SELECT COUNT(*), MIN(liquidation_dt), MAX(start_dt) FROM positions"
        ).fetchone()
        algo_stats = self.con.execute(
            "SELECT COUNT(DISTINCT input_date), COUNT(*), MIN(input_date), MAX(input_date) FROM algorithm_inputs"
        ).fetchone()
        try:
            vs_sl_stats = self.con.execute(
                "SELECT COUNT(*), MIN(input_date), MAX(input_date) FROM value_sweep_sl_inputs"
            ).fetchone()
        except duckdb.CatalogException:
            vs_sl_stats = (0, None, None)
        return {
            "db_path": str(self.db_path),
            "db_size_mb": round(self.db_path.stat().st_size / (1024 * 1024), 2)
            if self.db_path.exists()
            else 0.0,
            "ohlcv_total": ohlcv_stats[0],
            "ohlcv_min": ohlcv_stats[1],
            "ohlcv_max": ohlcv_stats[2],
            "ohlcv_breakdown": ohlcv_breakdown,
            "liquidations_total": liq_stats[0],
            "liquidations_min": liq_stats[1],
            "liquidations_max": liq_stats[2],
            "positions_total": pos_stats[0],
            "positions_min": pos_stats[1],
            "positions_max": pos_stats[2],
            "algo_weeks": algo_stats[0],
            "algo_rows": algo_stats[1],
            "algo_min": algo_stats[2],
            "algo_max": algo_stats[3],
            "vs_sl_weeks": vs_sl_stats[0],
            "vs_sl_min": vs_sl_stats[1],
            "vs_sl_max": vs_sl_stats[2],
        }
