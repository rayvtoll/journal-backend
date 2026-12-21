"""Async paginated Binance OHLCV fetcher using ccxt.async_support."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import ccxt.async_support as ccxt_async
import polars as pl

from trading_lab.config import symbol_formats

TIMEFRAME_MS: dict[str, int] = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}


def _naive_to_utc_ms(dt: datetime, tz_name: str) -> int:
    tz = ZoneInfo(tz_name)
    return int(dt.replace(tzinfo=tz).astimezone(timezone.utc).timestamp() * 1000)


def _utc_ms_to_naive_local(ms: int, tz_name: str) -> datetime:
    tz = ZoneInfo(tz_name)
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(tz).replace(tzinfo=None)


async def fetch_ohlcv(
    base_symbol: str,
    timeframe: str,
    start_dt: datetime,
    end_dt: datetime,
    tz_name: str = "Europe/Amsterdam",
    limit_per_call: int = 1000,
    exchange_client: object | None = None,
) -> pl.DataFrame:
    """Paginate OHLCV candles from Binance in 1000-bar chunks and return a Polars DataFrame."""
    fmt = symbol_formats(base_symbol)
    step_ms = TIMEFRAME_MS.get(timeframe)
    if step_ms is None:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")

    since_ms = _naive_to_utc_ms(start_dt, tz_name)
    end_ms = _naive_to_utc_ms(end_dt, tz_name)
    owns_client = exchange_client is None
    exchange = exchange_client or ccxt_async.binance({"enableRateLimit": True})

    raw_rows: list[list[float]] = []
    try:
        cursor = since_ms
        while cursor < end_ms:
            batch = await exchange.fetch_ohlcv(
                symbol=fmt.ohlcv_symbol,
                timeframe=timeframe,
                since=cursor,
                limit=limit_per_call,
            )
            if not batch:
                break
            in_range = [c for c in batch if c[0] < end_ms]
            raw_rows.extend(in_range)
            last_ts = int(batch[-1][0])
            if last_ts < cursor or len(batch) < limit_per_call or last_ts >= end_ms:
                break
            cursor = last_ts + step_ms
    finally:
        if owns_client:
            await exchange.close()

    schema = {
        "symbol": pl.String,
        "timeframe": pl.String,
        "dt": pl.Datetime("us"),
        "open": pl.Float64,
        "high": pl.Float64,
        "low": pl.Float64,
        "close": pl.Float64,
        "volume": pl.Float64,
    }
    if not raw_rows:
        return pl.DataFrame(schema=schema)

    return (
        pl.DataFrame(
            {
                "symbol": [fmt.ohlcv_symbol] * len(raw_rows),
                "timeframe": [timeframe] * len(raw_rows),
                "dt": [_utc_ms_to_naive_local(int(r[0]), tz_name) for r in raw_rows],
                "open": [float(r[1]) for r in raw_rows],
                "high": [float(r[2]) for r in raw_rows],
                "low": [float(r[3]) for r in raw_rows],
                "close": [float(r[4]) for r in raw_rows],
                "volume": [float(r[5]) for r in raw_rows],
            },
            schema_overrides={"dt": pl.Datetime("us")},
        )
        .unique(subset=["symbol", "timeframe", "dt"], keep="last")
        .sort("dt")
    )
