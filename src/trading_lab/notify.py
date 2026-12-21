"""Lightweight Discord notifications via pure httpx (Webhook URL or Bot REST API)."""

from __future__ import annotations

import httpx

from trading_lab.config import Settings

DISCORD_API_BASE = "https://discord.com/api/v10"


def send_discord_messages(
    settings: Settings,
    messages: list[str],
    client: httpx.Client | None = None,
) -> bool:
    """Send messages to Discord if enabled. Returns True on success, False if skipped/disabled."""
    if not settings.use_discord or not messages:
        return False

    payload_messages = list(messages)
    if settings.use_at_everyone:
        payload_messages.insert(0, "@everyone")

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        if settings.discord_webhook_url:
            for msg in payload_messages:
                resp = http.post(settings.discord_webhook_url, json={"content": msg})
                resp.raise_for_status()
            return True

        if settings.discord_private_key and settings.discord_channel_waiting_id:
            url = f"{DISCORD_API_BASE}/channels/{settings.discord_channel_waiting_id}/messages"
            headers = {"Authorization": f"Bot {settings.discord_private_key}"}
            for msg in payload_messages:
                resp = http.post(url, headers=headers, json={"content": msg})
                resp.raise_for_status()
            return True

        return False
    finally:
        if owns_client:
            http.close()
