# trading-lab (`auto_journaling2`)

Lightweight, cross-platform **DuckDB + NumPy + Polars + Typer** pipeline for **`t-ray-dingbot`** signal generation and interactive backtesting — replacing the legacy Django/DRF stack with **zero web framework** on production and an optional **Streamlit + Plotly** dashboard for research.

## Layout

```text
├── pyproject.toml                   # Package metadata & entrypoints (`trading-lab`)
├── requirements.txt                 # Pinned core lockfile (Linux prod, no UI)
├── dev-requirements.txt             # Unpinned core direct deps (easy upgrades)
├── ui-requirements.txt              # Pinned UI + test lockfile (macOS backtesting)
├── dev-ui-requirements.txt          # Unpinned UI + test direct deps (easy upgrades)
├── create_daily_algorithm_input.sh  # Portable cron wrapper -> trading-lab weekly
├── storage/market_data.duckdb       # Internal DB (OHLCV, liquidations, positions, lvl1/lvl2, VS SL)
├── storage/binance_shadow_liqs.sqlite # Separate WAL DB for Binance WebSocket shadow logger
├── deploy/trading-lab-shadow.service  # Ready-to-copy Linux systemd service unit
├── data/                            # Clean bot export dir (*-reversed-lvl2.csv + *-value_sweep-sl.csv)
├── src/trading_lab/
│   ├── config.py                    # Typed .env settings (ignores legacy Django keys)
│   ├── storage.py                   # DuckDB schema, bulk Polars upserts, SQLite migrator
│   ├── ingest/                      # Async Binance (ccxt) & Coinalyze (httpx) fetchers
│   ├── engine/                      # Vectorized signals, simulator, optimizer, backtest
│   ├── notify.py                    # Pure httpx Discord notifier (Webhook or Bot REST API)
│   ├── cli.py                       # Unified `trading-lab` CLI
│   └── web/app.py                   # Optional Streamlit + Plotly dashboard (5 tabs incl. Value Sweep & Combined Portfolio)
└── tests/                           # Unit, parity, and offline mocked ingestion tests
```

## Quickstart (macOS Backtesting & Dev)

```bash
# Core + UI + tests (pinned lockfile)
python3 -m venv .venv
.venv/bin/pip install -r ui-requirements.txt

# Migrate legacy Django SQLite DB (one-time)
.venv/bin/trading-lab migrate-sqlite db.sqlite3

# Rebuild multi-year walk-forward history (~0.5s for 128 weeks)
.venv/bin/trading-lab walkforward --symbol BTC --from 2024-06-03

# Launch interactive backtesting dashboard
.venv/bin/trading-lab ui
```

## Linux Production Laptop Setup (No UI Needed)

Install only the lean core dependencies (no Streamlit, Plotly, Django, or Matplotlib):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

1. Copy `.env` (or start from `.env.example`) and set:
   - `COINALYZE_SECRET_API_KEY=...`
   - `ALGORITHM_EXPORT_PATH=data` *(default — matches the existing symlink to `t-ray-dingbot/algorithm_input` on your Linux laptop)*
   - `KEEP_EXPORT_FILES=1` (keeps only the latest `algorithm_input-BTCUSDT-*-reversed-lvl2.csv`)
   - `TIMEZONE=Europe/Amsterdam` (matches `t-ray-dingbot`'s wall-clock hour buckets even on UTC Linux servers)
   - Optional: `DISCORD_WEBHOOK_URL=...` (or keep existing `DISCORD_PRIVATE_KEY` + `DISCORD_CHANNEL_WAITING_ID`)
2. Migrate your laptop's latest `db.sqlite3` once:
   ```bash
   .venv/bin/trading-lab migrate-sqlite /path/to/db.sqlite3
   .venv/bin/trading-lab walkforward --symbol BTC --from 2024-06-03
   ```
3. Schedule `create_daily_algorithm_input.sh` weekly via cron (e.g., Monday 00:05 CET):
   ```cron
   5 0 * * 1 /path/to/auto_journaling2/create_daily_algorithm_input.sh >> /var/log/trading_lab.log 2>&1
   ```
   The script writes atomically via a dot-prefixed temp file + `os.replace`, so `t-ray-dingbot` never sees a partial file or intermediate clutter.

## CLI Reference

| Command | Purpose |
|---|---|
| `trading-lab status` | DuckDB table stats and export folder contents |
| `trading-lab weekly --symbol BTC --days 7` | Ingest latest data, compute lvl1+lvl2 + Value Sweep WF 6m SL, export both CSVs, optional Discord post |
| `trading-lab shadow-log --symbols BTC,ETH` | Standalone Binance USDT-M + COIN-M `forceOrder` shadow logger -> SQLite WAL (zero DuckDB lock) |
| `trading-lab ingest --symbol BTC --auto` | Fetch missing OHLCV & liquidations from latest stored timestamp |
| `trading-lab walkforward --from 2024-06-03` | Rebuild multi-year lvl1+lvl2 history into DuckDB |
| `trading-lab backtest --mode algorithm` | Run portfolio backtest (`algorithm` \| `value-sweep` \| `combined` \| `fixed` \| `per-hour`) |
| `trading-lab ui` | Launch Streamlit + Plotly backtesting UI (requires `.[ui]`) |

## Upgrading Dependencies

Direct unpinned packages live in `dev-*.txt`; pinned lockfiles live in `requirements.txt` and `ui-requirements.txt`:

```bash
# Upgrade & re-freeze UI + core lockfile
.venv/bin/pip install -U -r dev-ui-requirements.txt
(.venv/bin/pip freeze --exclude-editable && echo "-e .") > ui-requirements.txt

# Re-freeze core production lockfile (Linux, no UI) from a clean venv
python3 -m venv /tmp/tl_core
/tmp/tl_core/bin/pip install -U -r dev-requirements.txt
(/tmp/tl_core/bin/pip freeze --exclude-editable && echo "-e .") > requirements.txt
rm -rf /tmp/tl_core
```

## Testing

```bash
.venv/bin/pytest -v
```
