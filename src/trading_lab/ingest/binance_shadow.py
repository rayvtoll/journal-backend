"""Standalone Binance public WebSocket liquidation shadow logger (SQLite WAL)."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import signal
import sqlite3
import time
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import aiohttp
import polars as pl

logger = logging.getLogger(__name__)

FIVE_MIN_SEC = 300
USDT_M_WS_BASE = "wss://fstream.binance.com/stream?streams="
COIN_M_WS_BASE = "wss://dstream.binance.com/stream?streams="

SHADOW_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS binance_shadow_liqs (
    market_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    bucket_ts_utc INTEGER NOT NULL,
    dt_local TEXT NOT NULL,
    side TEXT NOT NULL,
    usd_amount REAL NOT NULL,
    raw_qty REAL NOT NULL,
    order_count INTEGER NOT NULL,
    max_order_usd REAL NOT NULL,
    avg_price REAL NOT NULL,
    updated_at_utc INTEGER NOT NULL,
    PRIMARY KEY (market_type, symbol, bucket_ts_utc, side)
);
"""


@dataclass(frozen=True)
class ShadowEvent:
    """Normalized single Binance forceOrder liquidation event."""

    market_type: str  # "coin_m" | "usdt_m"
    symbol: str
    bucket_ts_utc: int
    dt_local: str
    side: str  # "LONG" | "SHORT"
    usd_amount: float
    raw_qty: float
    price: float
    trade_ms: int


def build_stream_urls(base_symbols: Sequence[str] = ("BTC", "ETH")) -> dict[str, str]:
    """Build combined Binance USDT-M and COIN-M forceOrder WebSocket URLs."""
    usdt_streams: list[str] = []
    coin_streams: list[str] = []
    seen_usdt: set[str] = set()
    seen_coin: set[str] = set()

    for raw in base_symbols:
        base = raw.strip().lower().split("/", 1)[0]
        if base.endswith("usdt"):
            base = base[:-4]
        elif base.endswith("usd"):
            base = base[:-3]
        if not base:
            continue

        for quote in ("usdt", "usdc") if base in ("btc", "eth") else ("usdt",):
            s = f"{base}{quote}@forceOrder"
            if s not in seen_usdt:
                seen_usdt.add(s)
                usdt_streams.append(s)

        cs = f"{base}usd_perp@forceOrder"
        if cs not in seen_coin:
            seen_coin.add(cs)
            coin_streams.append(cs)

    urls: dict[str, str] = {}
    if usdt_streams:
        urls["usdt_m"] = USDT_M_WS_BASE + "/".join(usdt_streams)
    if coin_streams:
        urls["coin_m"] = COIN_M_WS_BASE + "/".join(coin_streams)
    return urls


def parse_force_order_event(
    payload: dict[str, Any],
    market_type: str,
    tz_name: str = "Europe/Amsterdam",
) -> ShadowEvent | None:
    """Parse a Binance combined or direct forceOrder payload into a normalized event."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if data.get("e") != "forceOrder":
        return None
    order = data.get("o")
    if not isinstance(order, dict):
        return None

    symbol = str(order.get("s") or "").strip().upper()
    raw_side = str(order.get("S") or "").strip().upper()
    if not symbol or raw_side not in ("SELL", "BUY"):
        return None

    # SELL forceOrder = liquidated LONG; BUY forceOrder = liquidated SHORT
    side = "LONG" if raw_side == "SELL" else "SHORT"

    try:
        qty = float(order.get("z") or order.get("l") or order.get("q") or 0.0)
        price = float(order.get("ap") or order.get("p") or 0.0)
        trade_ms = int(order.get("T") or data.get("E") or 0)
    except (TypeError, ValueError):
        return None

    if qty <= 0.0 or trade_ms <= 0:
        return None

    if market_type == "usdt_m":
        if price <= 0.0:
            return None
        usd_amount = qty * price
    elif market_type == "coin_m":
        contract_usd = 100.0 if symbol.startswith("BTC") else 10.0
        usd_amount = qty * contract_usd
    else:
        return None

    bucket_ts_utc = (trade_ms // (FIVE_MIN_SEC * 1000)) * FIVE_MIN_SEC
    tz = ZoneInfo(tz_name)
    dt_local = (
        datetime.fromtimestamp(bucket_ts_utc, tz=timezone.utc)
        .astimezone(tz)
        .replace(tzinfo=None)
        .isoformat(sep=" ")
    )

    return ShadowEvent(
        market_type=market_type,
        symbol=symbol,
        bucket_ts_utc=bucket_ts_utc,
        dt_local=dt_local,
        side=side,
        usd_amount=usd_amount,
        raw_qty=qty,
        price=price,
        trade_ms=trade_ms,
    )


class ShadowAggregator:
    """In-memory 5m bucket aggregator with bounded deduplication and atomic SQLite flush."""

    def __init__(self, dedup_maxlen: int = 2000) -> None:
        self._dedup_queue: deque[tuple[str, str, int, str, float]] = deque(maxlen=dedup_maxlen)
        self._dedup_set: set[tuple[str, str, int, str, float]] = set()
        self._buckets: dict[tuple[str, str, int, str], list[Any]] = {}
        self.events_accepted = 0
        self.events_deduped = 0

    def add(self, ev: ShadowEvent) -> bool:
        dedup_key = (ev.market_type, ev.symbol, ev.trade_ms, ev.side, round(ev.raw_qty, 8))
        if dedup_key in self._dedup_set:
            self.events_deduped += 1
            return False

        if len(self._dedup_queue) == self._dedup_queue.maxlen:
            oldest = self._dedup_queue.popleft()
            self._dedup_set.discard(oldest)
        self._dedup_queue.append(dedup_key)
        self._dedup_set.add(dedup_key)

        key = (ev.market_type, ev.symbol, ev.bucket_ts_utc, ev.side)
        cur = self._buckets.get(key)
        if cur is None:
            self._buckets[key] = [
                ev.dt_local,
                ev.usd_amount,
                ev.raw_qty,
                1,
                ev.usd_amount,
                ev.price,
            ]
        else:
            cnt = cur[3]
            cur[1] += ev.usd_amount
            cur[2] += ev.raw_qty
            cur[3] = cnt + 1
            if ev.usd_amount > cur[4]:
                cur[4] = ev.usd_amount
            cur[5] = (cur[5] * cnt + ev.price) / (cnt + 1)

        self.events_accepted += 1
        return True

    def pending_buckets(self) -> int:
        return len(self._buckets)

    def flush_to_sqlite(self, conn: sqlite3.Connection) -> int:
        if not self._buckets:
            return 0
        now_utc = int(time.time())
        rows = [
            (
                key[0],
                key[1],
                key[2],
                val[0],
                key[3],
                val[1],
                val[2],
                val[3],
                val[4],
                val[5],
                now_utc,
            )
            for key, val in self._buckets.items()
        ]
        conn.execute("BEGIN")
        try:
            conn.executemany(
                """
                INSERT INTO binance_shadow_liqs (
                    market_type, symbol, bucket_ts_utc, dt_local, side,
                    usd_amount, raw_qty, order_count, max_order_usd, avg_price,
                    updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(market_type, symbol, bucket_ts_utc, side) DO UPDATE SET
                    usd_amount = binance_shadow_liqs.usd_amount + excluded.usd_amount,
                    raw_qty = binance_shadow_liqs.raw_qty + excluded.raw_qty,
                    order_count = binance_shadow_liqs.order_count + excluded.order_count,
                    max_order_usd = MAX(binance_shadow_liqs.max_order_usd, excluded.max_order_usd),
                    avg_price = (
                        binance_shadow_liqs.avg_price * binance_shadow_liqs.order_count
                        + excluded.avg_price * excluded.order_count
                    ) / (binance_shadow_liqs.order_count + excluded.order_count),
                    updated_at_utc = excluded.updated_at_utc
                """,
                rows,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        self._buckets.clear()
        return len(rows)


def init_shadow_db(sqlite_path: Path) -> sqlite3.Connection:
    sqlite_path = Path(sqlite_path)
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(sqlite_path), timeout=5.0)
    conn.executescript(SHADOW_SCHEMA_SQL)
    return conn


async def _ws_consumer(
    market_type: str,
    url: str,
    aggregator: ShadowAggregator,
    tz_name: str,
    stop_event: asyncio.Event,
) -> None:
    backoff = 1.0
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15.0)
    while not stop_event.is_set():
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.ws_connect(url, heartbeat=20.0) as ws:
                    logger.info("Connected to Binance %s shadow stream: %s", market_type, url)
                    backoff = 1.0
                    while not stop_event.is_set():
                        try:
                            msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                payload = json.loads(msg.data)
                            except json.JSONDecodeError:
                                continue
                            ev = parse_force_order_event(payload, market_type, tz_name=tz_name)
                            if ev is not None:
                                aggregator.add(ev)
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            logger.warning("Binance %s stream closed (type=%s); reconnecting.", market_type, msg.type)
                            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Binance %s shadow stream error: %s — reconnecting in %.0fs",
                market_type,
                exc,
                backoff,
            )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(60.0, backoff * 2.0)


async def run_shadow_logger(
    sqlite_path: Path,
    symbols: Sequence[str] = ("BTC", "ETH"),
    tz_name: str = "Europe/Amsterdam",
    flush_interval_sec: float = 30.0,
    duration_sec: float = 0.0,
) -> dict[str, int]:
    """Run dual USDT-M + COIN-M Binance liquidation shadow loggers into SQLite WAL."""
    urls = build_stream_urls(symbols)
    if not urls:
        raise ValueError("No valid base symbols supplied for Binance shadow logger.")

    conn = init_shadow_db(sqlite_path)
    aggregator = ShadowAggregator()
    stop_event = asyncio.Event()
    flushed_rows = 0

    loop = asyncio.get_running_loop()
    installed_sigs: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed_sigs.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    async def _periodic_flusher() -> None:
        nonlocal flushed_rows
        interval = max(1.0, float(flush_interval_sec))
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            flushed_rows += aggregator.flush_to_sqlite(conn)

    async def _duration_timer() -> None:
        if duration_sec > 0.0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=duration_sec)
            except asyncio.TimeoutError:
                stop_event.set()

    tasks = [
        asyncio.create_task(_ws_consumer(mtype, url, aggregator, tz_name, stop_event))
        for mtype, url in urls.items()
    ]
    tasks.append(asyncio.create_task(_periodic_flusher()))
    if duration_sec > 0.0:
        tasks.append(asyncio.create_task(_duration_timer()))

    try:
        await stop_event.wait()
    finally:
        stop_event.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        flushed_rows += aggregator.flush_to_sqlite(conn)
        conn.close()
        for sig in installed_sigs:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                pass

    return {
        "events_accepted": aggregator.events_accepted,
        "events_deduped": aggregator.events_deduped,
        "buckets_flushed": flushed_rows,
        "streams": len(urls),
    }


def get_shadow_stats(sqlite_path: Path) -> dict[str, Any] | None:
    """Return read-only summary statistics for the Binance shadow SQLite DB."""
    sqlite_path = Path(sqlite_path)
    if not sqlite_path.exists():
        return None
    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT
                market_type,
                COUNT(*) AS buckets,
                COALESCE(SUM(order_count), 0) AS orders,
                COALESCE(SUM(usd_amount), 0.0) AS total_usd,
                MIN(dt_local) AS min_dt,
                MAX(dt_local) AS max_dt
            FROM binance_shadow_liqs
            GROUP BY market_type
            ORDER BY market_type
            """
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()

    size_mb = round(sqlite_path.stat().st_size / (1024 * 1024), 2)
    return {
        "db_path": str(sqlite_path),
        "db_size_mb": size_mb,
        "markets": [
            {
                "market_type": r[0],
                "buckets": int(r[1]),
                "orders": int(r[2]),
                "total_usd": float(r[3]),
                "min_dt": r[4],
                "max_dt": r[5],
            }
            for r in rows
        ],
    }


def load_shadow_as_polars(
    sqlite_path: Path,
    market_type: str | None = None,
) -> pl.DataFrame:
    """Load shadow liquidations matching the `liquidations` table Polars schema."""
    schema = {
        "symbol": pl.String,
        "timeframe": pl.String,
        "dt": pl.Datetime("us"),
        "side": pl.String,
        "amount": pl.Float64,
    }
    sqlite_path = Path(sqlite_path)
    if not sqlite_path.exists():
        return pl.DataFrame(schema=schema)

    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        if market_type:
            rows = conn.execute(
                """
                SELECT symbol, dt_local, side, usd_amount
                FROM binance_shadow_liqs
                WHERE market_type = ?
                ORDER BY bucket_ts_utc ASC, symbol ASC, side ASC
                """,
                [market_type],
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT symbol, dt_local, side, usd_amount
                FROM binance_shadow_liqs
                ORDER BY bucket_ts_utc ASC, symbol ASC, side ASC
                """
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        return pl.DataFrame(schema=schema)

    return pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "timeframe": ["5min"] * len(rows),
            "dt": [datetime.fromisoformat(r[1]) for r in rows],
            "side": [r[2] for r in rows],
            "amount": [float(r[3]) for r in rows],
        },
        schema_overrides={"dt": pl.Datetime("us")},
    )
