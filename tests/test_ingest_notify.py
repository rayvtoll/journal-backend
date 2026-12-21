"""Offline mocked tests for async ingestion (Binance/Coinalyze) and Discord notifier."""

from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest

from trading_lab.config import Settings
from trading_lab.ingest.liquidations import fetch_liquidations
from trading_lab.ingest.ohlcv import fetch_ohlcv
from trading_lab.notify import send_discord_messages


class _FakeExchange:
    def __init__(self, pages: list[list[list[float]]]) -> None:
        self._pages = pages
        self.calls: list[dict] = []

    async def fetch_ohlcv(self, symbol: str, timeframe: str, since: int, limit: int):
        self.calls.append({"symbol": symbol, "timeframe": timeframe, "since": since, "limit": limit})
        if self._pages:
            return self._pages.pop(0)
        return []

    async def close(self) -> None:
        pass


def test_fetch_ohlcv_paginates_and_converts_tz():
    # 2026-01-05 00:00 CET = 2026-01-04 23:00 UTC
    base_ms = int(datetime(2026, 1, 4, 23, 0, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000)
    page1 = [[base_ms + i * 300_000, 100.0, 101.0, 99.0, 100.5, 10.0] for i in range(2)]
    page2 = [[base_ms + (i + 2) * 300_000, 101.0, 102.0, 100.0, 101.5, 12.0] for i in range(1)]
    fake = _FakeExchange([page1, page2])

    df = asyncio.run(
        fetch_ohlcv(
            "BTC",
            "5m",
            datetime(2026, 1, 5, 0, 0),
            datetime(2026, 1, 5, 1, 0),
            tz_name="Europe/Amsterdam",
            limit_per_call=2,
            exchange_client=fake,
        )
    )
    assert len(fake.calls) == 2
    assert df.height == 3
    assert df["dt"][0] == datetime(2026, 1, 5, 0, 0)
    assert df["symbol"][0] == "BTC/USDT:USDT"


def test_fetch_liquidations_chunks_and_retries_429():
    symbols = [{"symbol": f"BTCUSD_M{i:02d}"} for i in range(25)] + [{"symbol": "ETHUSD_PERP"}]
    liq_calls = []
    rate_limited_once = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/future-markets"):
            return httpx.Response(200, json=symbols)
        if request.url.path.endswith("/liquidation-history"):
            if not rate_limited_once["done"]:
                rate_limited_once["done"] = True
                return httpx.Response(429, headers={"Retry-After": "0"})
            batch = request.url.params["symbols"].split(",")
            liq_calls.append(batch)
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": batch[0],
                        "history": [
                            {"t": 1767567600, "l": 5000, "s": 50},  # s <= 100 filtered out
                        ],
                    }
                ],
            )
        return httpx.Response(404)

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, headers={"api_key": "test"}) as client:
            return await fetch_liquidations(
                "BTC",
                "5min",
                datetime(2026, 1, 5, 0, 0),
                datetime(2026, 1, 5, 1, 0),
                api_key="test",
                tz_name="Europe/Amsterdam",
                http_client=client,
            )

    df = asyncio.run(_run())
    # 25 BTCUSD markets -> 2 chunks (20 + 5)
    assert [len(c) for c in liq_calls] == [20, 5]
    assert df.height == 2
    assert set(df["side"].to_list()) == {"LONG"}


def test_discord_notifier_webhook_and_bot_rest():
    sent: list[tuple[str, dict, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((str(request.url), __import__("json").loads(request.content), request.headers.get("Authorization")))
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        # Webhook mode
        s_hook = Settings(
            _env_file=None,
            use_discord=True,
            use_at_everyone=True,
            discord_webhook_url="https://discord.com/api/webhooks/123/abc",
        )
        assert send_discord_messages(s_hook, ["hello"], client=client) is True
        assert sent[0][0] == "https://discord.com/api/webhooks/123/abc"
        assert sent[0][1] == {"content": "@everyone"}
        assert sent[1][1] == {"content": "hello"}

        # Bot REST fallback mode
        sent.clear()
        s_bot = Settings(
            _env_file=None,
            use_discord=True,
            discord_private_key="bot-secret",
            discord_channel_waiting_id=999,
        )
        assert send_discord_messages(s_bot, ["hi"], client=client) is True
        assert sent[0][0] == "https://discord.com/api/v10/channels/999/messages"
        assert sent[0][2] == "Bot bot-secret"
