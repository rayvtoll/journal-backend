"""Centralized typed configuration loaded from environment and `.env`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class SymbolFormats:
    """Normalized symbol representations across Binance, Coinalyze, and positions."""

    base: str          # e.g. "BTC"
    pos_symbol: str    # e.g. "BTCUSDT"
    ohlcv_symbol: str  # e.g. "BTC/USDT:USDT"
    liq_prefix: str    # e.g. "BTCUSD"


def symbol_formats(raw_symbol: str) -> SymbolFormats:
    """Normalize inputs like 'BTC', 'BTCUSDT', 'BTCUSD', or 'BTC/USDT:USDT'."""
    cleaned = raw_symbol.strip().upper()
    if "/" in cleaned:
        base = cleaned.split("/", 1)[0]
    elif cleaned.endswith("USDT"):
        base = cleaned[:-4]
    elif cleaned.endswith("USD"):
        base = cleaned[:-3]
    else:
        base = cleaned
    return SymbolFormats(
        base=base,
        pos_symbol=f"{base}USDT",
        ohlcv_symbol=f"{base}/USDT:USDT",
        liq_prefix=f"{base}USD",
    )


class Settings(BaseSettings):
    """Application settings loaded from `.env` (ignores legacy Django keys)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    duckdb_path: Path = Field(
        default=Path("storage/market_data.duckdb"),
        validation_alias=AliasChoices("DUCKDB_PATH", "duckdb_path"),
    )
    shadow_db_path: Path = Field(
        default=Path("storage/binance_shadow_liqs.sqlite"),
        validation_alias=AliasChoices("SHADOW_DB_PATH", "shadow_db_path"),
    )
    algorithm_export_path: Path = Field(
        default=Path("data"),
        validation_alias=AliasChoices("ALGORITHM_EXPORT_PATH", "algorithm_export_path"),
    )
    timezone: str = Field(
        default="Europe/Amsterdam",
        validation_alias=AliasChoices("TIMEZONE", "timezone"),
    )
    keep_export_files: int = Field(
        default=1,
        ge=0,
        validation_alias=AliasChoices("KEEP_EXPORT_FILES", "keep_export_files"),
    )

    coinalyze_secret_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("COINALYZE_SECRET_API_KEY", "coinalyze_secret_api_key"),
    )

    use_discord: bool = Field(
        default=False,
        validation_alias=AliasChoices("USE_DISCORD", "use_discord"),
    )
    use_at_everyone: bool = Field(
        default=False,
        validation_alias=AliasChoices("USE_AT_EVERYONE", "use_at_everyone"),
    )
    discord_webhook_url: str = Field(
        default="",
        validation_alias=AliasChoices("DISCORD_WEBHOOK_URL", "discord_webhook_url"),
    )
    discord_private_key: str = Field(
        default="",
        validation_alias=AliasChoices("DISCORD_PRIVATE_KEY", "discord_private_key"),
    )
    discord_channel_waiting_id: int = Field(
        default=0,
        validation_alias=AliasChoices(
            "DISCORD_CHANNEL_WAITING_ID", "discord_channel_waiting_id"
        ),
    )


def load_settings() -> Settings:
    """Load settings from environment and `.env`."""
    return Settings()
