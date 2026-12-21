"""Async Coinalyze futures liquidation history fetcher using httpx."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import polars as pl

from trading_lab.config import symbol_formats

COINALYZE_LIQUIDATION_URL = "https://api.coinalyze.net/v1/liquidation-history"
FUTURE_MARKETS_URL = "https://api.coinalyze.net/v1/future-markets"
SYMBOL_CHUNK_SIZE = 20
MIN_PER_MARKET_LIQ = 100.0


def _naive_to_utc_sec(dt: datetime, tz_name: str) -> int:
    tz = ZoneInfo(tz_name)
    return int(dt.replace(tzinfo=tz).astimezone(timezone.utc).timestamp())


def _utc_sec_to_naive_local(sec: int, tz_name: str) -> datetime:
    tz = ZoneInfo(tz_name)
    return datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(tz).replace(tzinfo=None)


async def _get_json_with_retry(
    client: httpx.AsyncClient,
    url: str,
    params: dict | None = None,
    max_retries: int = 4,
) -> list | dict:
    for attempt in range(max_retries):
        resp = await client.get(url, params=params)
        if resp.status_code == 429 and attempt < max_retries - 1:
            retry_after = float(resp.headers.get("Retry-After", 1.5 * (attempt + 1)))
            await asyncio.sleep(retry_after)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError(f"Exceeded retries for {url}")


async def fetch_liquidations(
    base_symbol: str,
    interval: str,
    start_dt: datetime,
    end_dt: datetime,
    api_key: str,
    tz_name: str = "Europe/Amsterdam",
    min_amount: float = MIN_PER_MARKET_LIQ,
    http_client: httpx.AsyncClient | None = None,
) -> pl.DataFrame:
    """Fetch Coinalyze liquidation histories across all matching futures markets."""
    if not api_key:
        raise ValueError("COINALYZE_SECRET_API_KEY is required for liquidation ingestion.")

    fmt = symbol_formats(base_symbol)
    from_sec = _naive_to_utc_sec(start_dt, tz_name)
    to_sec = _naive_to_utc_sec(end_dt, tz_name)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        headers={"api_key": api_key},
        timeout=25.0,
    )

    records: list[tuple[str, str, datetime, str, float]] = []
    try:
        markets = await _get_json_with_retry(client, FUTURE_MARKETS_URL)
        symbols = sorted(
            {
                sym
                for market in markets or []
                if (sym := str(market.get("symbol", "")).upper()).startswith(fmt.liq_prefix)
            }
        )
        chunks = [
            symbols[i : i + SYMBOL_CHUNK_SIZE]
            for i in range(0, len(symbols), SYMBOL_CHUNK_SIZE)
        ]

        for chunk in chunks:
            payload = await _get_json_with_retry(
                client,
                COINALYZE_LIQUIDATION_URL,
                params={
                    "symbols": ",".join(chunk),
                    "from": from_sec,
                    "to": to_sec,
                    "interval": interval,
                },
            )
            for item in payload or []:
                sym = str(item.get("symbol", ""))
                for hist in item.get("history") or []:
                    ts_sec = int(hist.get("t", 0))
                    dt_local = _utc_sec_to_naive_local(ts_sec, tz_name)
                    long_val = float(hist.get("l") or 0.0)
                    short_val = float(hist.get("s") or 0.0)
                    if long_val > min_amount:
                        records.append((sym, interval, dt_local, "LONG", long_val))
                    if short_val > min_amount:
                        records.append((sym, interval, dt_local, "SHORT", short_val))
    finally:
        if owns_client:
            await client.aclose()

    schema = {
        "symbol": pl.String,
        "timeframe": pl.String,
        "dt": pl.Datetime("us"),
        "side": pl.String,
        "amount": pl.Float64,
    }
    if not records:
        return pl.DataFrame(schema=schema)

    return (
        pl.DataFrame(records, schema=schema, orient="row")
        .unique(subset=["symbol", "timeframe", "dt", "side"], keep="last")
        .sort(["dt", "symbol", "side"])
    )
