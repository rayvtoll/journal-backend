"""Interactive Streamlit + Plotly backtesting dashboard for trading-lab."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import plotly.graph_objects as go
from plotly.subplots import make_subplots
import polars as pl
import streamlit as st

from trading_lab.config import load_settings, symbol_formats
from trading_lab.engine.backtest import (
    BacktestParams,
    BacktestResult,
    ValueSweepParams,
    combine_backtest_results,
    run_algorithm_backtest,
    run_parameter_comparison,
    run_per_hour_analysis,
    run_value_sweep_backtest,
)
from trading_lab.engine.optimizer import compute_lvl1_grid
from trading_lab.engine.simulator import (
    BLOFIN_LIMIT_ORDER_FEE,
    BLOFIN_MARKET_ORDER_FEE,
    TP_SL_PAIRS_X10,
)
from trading_lab.storage import MarketStore

WEEKDAY_LABELS = {1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun"}
PAIR_LABELS = [f"{tp / 10:.1f}/{sl / 10:.1f}" for tp, sl in TP_SL_PAIRS_X10]
DEFAULT_START_DATE = date(2025, 5, 1)


@st.cache_resource(show_spinner=False)
def load_market_bundle(db_path_str: str, base_symbol: str):
    fmt = symbol_formats(base_symbol)
    with MarketStore(Path(db_path_str), read_only=True) as store:
        ohlcv = store.load_ohlcv_series(fmt.ohlcv_symbol, "5m")
        positions_df = store.load_positions_df(fmt.pos_symbol, "5m", "reversed")
        algo_df = store.load_algorithm_inputs_df(fmt.pos_symbol, "reversed")
        liq_df = store.load_liquidations_df(fmt.liq_prefix, "5min")
        vs_sl_df = store.load_value_sweep_sl_inputs_df(fmt.pos_symbol)
        stats = store.get_stats()
    return ohlcv, positions_df, algo_df, liq_df, vs_sl_df, stats


def build_equity_drawdown_fig(result: BacktestResult, log_scale: bool = False) -> go.Figure:
    eq = result.equity_curve
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.06,
        row_heights=[0.72, 0.28],
    )
    if eq.is_empty():
        fig.update_layout(template="plotly_dark", height=420, title="No trades in selected range")
        return fig

    dates = eq["date"].to_list()
    equity = eq["equity"].to_list()
    dd_pct = eq["drawdown_pct"].to_list()

    fig.add_trace(
        go.Scatter(
            x=dates,
            y=equity,
            mode="lines",
            name="Equity ($)",
            line=dict(color="#47DBCD", width=2.2),
            fill="tozeroy",
            fillcolor="rgba(71, 219, 205, 0.14)",
            hovertemplate="%{x}<br>$%{y:,.2f}<extra></extra>",
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=dd_pct,
            mode="lines",
            name="Drawdown (%)",
            line=dict(color="#FF6B6B", width=1.6),
            fill="tozeroy",
            fillcolor="rgba(255, 107, 107, 0.22)",
            hovertemplate="%{x}<br>%{y:.2f}%<extra></extra>",
        ),
        row=2,
        col=1,
    )
    fig.update_yaxes(
        type="log" if log_scale else "linear",
        tickprefix="$",
        row=1,
        col=1,
    )
    fig.update_yaxes(ticksuffix="%", row=2, col=1)
    fig.update_layout(
        template="plotly_dark",
        height=490,
        margin=dict(l=12, r=12, t=24, b=12),
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
    )
    return fig


def build_monthly_fig(result: BacktestResult) -> go.Figure:
    monthly = result.monthly_returns
    fig = go.Figure()
    if monthly.is_empty():
        fig.update_layout(template="plotly_dark", height=260)
        return fig
    months = monthly["month"].to_list()
    rets = monthly["return_pct"].to_list()
    colors = ["#00D4A6" if r >= 0 else "#FF6B6B" for r in rets]
    fig.add_trace(
        go.Bar(
            x=months,
            y=rets,
            marker_color=colors,
            hovertemplate="%{x}: %{y:+.2f}%<extra></extra>",
        )
    )
    fig.update_layout(
        template="plotly_dark",
        height=270,
        margin=dict(l=12, r=12, t=28, b=12),
        title="Monthly Returns (%)",
        yaxis_ticksuffix="%",
    )
    return fig


def render_kpis(result: BacktestResult) -> None:
    m = result.metrics
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Final Capital", f"${m.final_capital:,.2f}", f"{m.total_return_pct:+.2f}%")
    c2.metric("CAGR", f"{m.cagr_pct:+.1f}%")
    c3.metric("Max Drawdown", f"{m.max_drawdown_pct:.2f}%", f"${m.max_drawdown_usd:,.0f}", delta_color="inverse")
    c4.metric("Sharpe / PF", f"{m.sharpe_ratio:.2f} / {m.profit_factor:.2f}")
    c5.metric("Trades (W/L)", f"{m.trades} ({m.wins}/{m.losses})", f"{m.win_rate_pct:.1f}% WR")
    c6.metric("Avg W / L", f"${m.avg_win:,.0f} / ${m.avg_loss:,.0f}", f"Fees ${m.total_fees:,.0f}")


def render_common_filters(
    prefix: str,
    min_date: date,
    max_date: date,
    default_start: date | None = None,
) -> dict:
    init_start = (
        max(min_date, min(default_start, max_date))
        if default_start is not None
        else min_date
    )
    col1, col2, col3 = st.columns(3)
    with col1:
        date_range = st.date_input(
            "Date range",
            value=(init_start, max_date),
            min_value=min_date,
            max_value=max_date,
            key=f"{prefix}_dates",
        )
        start_d = date_range[0] if isinstance(date_range, tuple) and len(date_range) >= 1 else init_start
        end_d = (
            date_range[1] + timedelta(days=1)
            if isinstance(date_range, tuple) and len(date_range) == 2
            else max_date + timedelta(days=1)
        )
        sides = st.multiselect("Sides", ["LONG", "SHORT"], default=["LONG", "SHORT"], key=f"{prefix}_sides")
    with col2:
        min_liq = st.number_input("Min Liquidation ($)", value=2000, step=500, key=f"{prefix}_min_liq")
        max_liq_raw = st.number_input("Max Liquidation (0 = none)", value=0, step=1000, key=f"{prefix}_max_liq")
        weekdays = st.multiselect(
            "Weekdays",
            options=list(WEEKDAY_LABELS.keys()),
            default=[1, 2, 3, 4, 5],
            format_func=lambda d: WEEKDAY_LABELS[d],
            key=f"{prefix}_wd",
        )
    with col3:
        conf = st.multiselect("Confirmation Candles", [1, 2, 3, 4], default=[1, 2], key=f"{prefix}_conf")
        excl_entry = st.multiselect("Exclude Candles Before Entry", [1, 2, 3], default=[1], key=f"{prefix}_excl")
        rsi_min, rsi_max = st.slider("Liquidation RSI Range", 0, 100, (0, 100), key=f"{prefix}_rsi")

    return {
        "start_date": start_d,
        "end_date": end_d,
        "sides": tuple(sides) if sides else ("LONG", "SHORT"),
        "min_liquidation_amount": float(min_liq),
        "max_liquidation_amount": float(max_liq_raw) if max_liq_raw > 0 else None,
        "liquidation_weekdays": tuple(weekdays) if weekdays else (1, 2, 3, 4, 5),
        "confirmation_candles": tuple(conf) if conf else (1, 2),
        "candles_before_entry_not": tuple(excl_entry),
        "min_liquidation_rsi": float(rsi_min) if rsi_min > 0 else None,
        "max_liquidation_rsi": float(rsi_max) if rsi_max < 100 else None,
    }


def render_execution_controls(prefix: str) -> dict:
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        initial_cap = st.number_input("Initial Capital ($)", value=10000, step=1000, key=f"{prefix}_cap")
        risk_pct = st.number_input("Risk / Trade (%)", value=1.0, step=0.25, format="%.2f", key=f"{prefix}_risk")
        compound = st.checkbox("Compound", value=True, key=f"{prefix}_comp")
    with c2:
        no_overlap = st.checkbox("No Overlap (per side)", value=False, key=f"{prefix}_noov")
        smooth = st.checkbox("Smooth Setups (-10% TP / +10% SL)", value=True, key=f"{prefix}_smooth")
        log_scale = st.checkbox("Log Scale", value=False, key=f"{prefix}_log")
    with c3:
        entry_preset = st.selectbox(
            "Entry Fee Preset",
            ["Maker (0.02%)", "Taker (0.06%)"],
            index=0,
            key=f"{prefix}_fee",
        )
        sl_slip = st.number_input("SL Slippage (%)", value=0.02, step=0.01, format="%.2f", key=f"{prefix}_slip")
        use_be = st.checkbox("SL to Entry", value=False, key=f"{prefix}_be")
        be_pct = st.number_input("BE Trigger (% of TP)", value=50.0, step=5.0, key=f"{prefix}_be_pct")
    with c4:
        use_trail = st.checkbox("Trailing SL", value=False, key=f"{prefix}_tr")
        trail_pct = st.number_input("Trailing SL (%)", value=1.0, step=0.1, key=f"{prefix}_tr_pct")
        use_rsi = st.checkbox("RSI Partial Exit", value=False, key=f"{prefix}_rsi_ex")
        rsi_sell = st.number_input("RSI Sell (%)", value=10.0, step=5.0, key=f"{prefix}_rsi_sell")

    partial_tps: list[tuple[float, float]] = []
    with st.expander("Partial Take Profits (TP1–TP4)"):
        pcols = st.columns(4)
        defaults = [(50.0, 20.0), (70.0, 50.0), (85.0, 20.0), (95.0, 5.0)]
        for i, col in enumerate(pcols, start=1):
            with col:
                en = st.checkbox(f"TP{i}", value=False, key=f"{prefix}_tp{i}_en")
                lvl = st.number_input(f"TP{i} (% of TP)", value=defaults[i - 1][0], step=5.0, key=f"{prefix}_tp{i}_lvl")
                amt = st.number_input(f"TP{i} Size (%)", value=defaults[i - 1][1], step=5.0, key=f"{prefix}_tp{i}_amt")
                if en:
                    partial_tps.append((lvl, amt))

    return {
        "params": {
            "initial_capital": float(initial_cap),
            "percentage_per_trade": float(risk_pct),
            "compound": compound,
            "no_overlap": no_overlap,
            "smooth_out_setups": smooth,
            "entry_fee_rate": BLOFIN_MARKET_ORDER_FEE if entry_preset.startswith("Taker") else BLOFIN_LIMIT_ORDER_FEE,
            "sl_slippage_pct": float(sl_slip),
            "use_sl_to_entry": use_be,
            "sl_to_entry_pct": float(be_pct),
            "use_trailing_sl": use_trail,
            "trailing_sl_pct": float(trail_pct),
            "partial_tps": tuple(partial_tps),
            "use_rsi_exit": use_rsi,
            "rsi_sell_pct": float(rsi_sell),
        },
        "log_scale": log_scale,
        "entry_fee_label": entry_preset,
    }


def main() -> None:
    st.set_page_config(page_title="Trading Lab — Backtesting", layout="wide")
    settings = load_settings()

    with st.sidebar:
        st.title("Trading Lab")
        base_symbol = st.selectbox("Symbol", ["BTC", "ETH"], index=0)
        if not settings.duckdb_path.exists():
            st.error(f"DuckDB not found at `{settings.duckdb_path}`. Run `trading-lab migrate-sqlite db.sqlite3` first.")
            st.stop()
        ohlcv, positions_df, algo_df, liq_df, vs_sl_df, stats = load_market_bundle(str(settings.duckdb_path), base_symbol)
        st.caption(
            f"DB: `{stats['db_size_mb']} MB` · OHLCV: `{stats['ohlcv_total']:,}`  \n"
            f"Positions: `{stats['positions_total']:,}` · Weeks: `{stats['algo_weeks']}`"
        )
        if st.button("Reload DuckDB Cache"):
            load_market_bundle.clear()
            st.rerun()

    if positions_df.is_empty():
        st.warning(f"No positions found for {base_symbol}.")
        st.stop()

    min_d = positions_df["liquidation_dt"].min().date()
    max_d = positions_df["liquidation_dt"].max().date()

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        [
            "Walk-Forward Algorithm",
            "Value Sweep (7D FRVP)",
            "Combined Portfolio",
            "Per-Hour & Optimizer Heatmap",
            "Strategy Comparison Lab",
        ]
    )

    res: BacktestResult | None = None
    algo_params: BacktestParams | None = None
    algo_fee_label = "Maker (0.02%)"

    # ------------------------------------------------------------------
    # Tab 1: Walk-Forward Algorithm Backtest
    # ------------------------------------------------------------------
    with tab1:
        if algo_df.is_empty():
            st.warning("No walk-forward algorithm inputs stored yet. Run `trading-lab walkforward` first.")
        else:
            with st.expander("Filters & Execution Settings", expanded=False):
                f_kw = render_common_filters("algo", min_d, max_d, default_start=DEFAULT_START_DATE)
                e_out = render_execution_controls("algo")
            params = BacktestParams(base_symbol=base_symbol, **f_kw, **e_out["params"])
            algo_params = params
            algo_fee_label = e_out["entry_fee_label"]
            res = run_algorithm_backtest(ohlcv, positions_df, algo_df, params)
            render_kpis(res)
            st.plotly_chart(build_equity_drawdown_fig(res, e_out["log_scale"]), width="stretch")
            col_m, col_t = st.columns([1, 1.35])
            with col_m:
                st.plotly_chart(build_monthly_fig(res), width="stretch")
            with col_t:
                st.subheader("Trade Log")
                st.dataframe(res.trades_df.to_pandas(), height=250, width="stretch")
                st.download_button(
                    "Download Trades CSV",
                    data=res.trades_df.write_csv(),
                    file_name=f"{base_symbol}_walkforward_trades.csv",
                    mime="text/csv",
                )

    # ------------------------------------------------------------------
    # Tab 2: Value Sweep (7D FRVP Sweep + Weekly Slope)
    # ------------------------------------------------------------------
    with tab2:
        st.caption(
            "Reversal strategy: liquidation + 1–2 candle reaction + sweep outside 7D 90% FRVP "
            "aligned with 3-day weekly VA midpoint slope + ±0.4% trigger. No weekly CSV needed."
        )
        with st.expander("Value Sweep Settings", expanded=True):
            vc1, vc2, vc3, vc4 = st.columns(4)
            with vc1:
                vs_init_start = max(min_d, min(DEFAULT_START_DATE, max_d))
                vs_dates = st.date_input(
                    "Date range",
                    value=(vs_init_start, max_d),
                    min_value=min_d,
                    max_value=max_d,
                    key="vs_dates",
                )
                vs_start = vs_dates[0] if isinstance(vs_dates, tuple) and len(vs_dates) >= 1 else vs_init_start
                vs_end = (
                    vs_dates[1] + timedelta(days=1)
                    if isinstance(vs_dates, tuple) and len(vs_dates) == 2
                    else max_d + timedelta(days=1)
                )
                vs_min_liq = st.number_input("Min Liquidation ($)", value=10000, step=500, key="vs_min_liq")
                vs_sides = st.multiselect("Sides", ["LONG", "SHORT"], default=["LONG", "SHORT"], key="vs_sides")
            with vc2:
                vs_sl_mode_label = st.selectbox(
                    "SL Mode",
                    ["wf_6m (Adaptive 6m)", "fixed"],
                    index=0,
                    key="vs_sl_mode",
                )
                vs_sl_mode = "wf_6m" if vs_sl_mode_label.startswith("wf_6m") else "fixed"
                vs_sl = st.number_input("Fixed / Fallback SL (%)", value=1.0, step=0.1, format="%.2f", key="vs_sl")
                vs_tp_mode = st.selectbox("TP Mode", ["va_width", "fixed"], index=0, key="vs_tp_mode")
                vs_tp_mult = st.number_input("VA Width TP Mult", value=0.75, step=0.05, format="%.2f", key="vs_tp_mult")
                vs_tp_fixed = st.number_input("Fixed TP (%)", value=3.0, step=0.2, format="%.2f", key="vs_tp_fixed")
            with vc3:
                vs_tp_min = st.number_input("TP Min (%)", value=2.0, step=0.2, format="%.1f", key="vs_tp_min")
                vs_tp_max = st.number_input("TP Max (%)", value=7.0, step=0.5, format="%.1f", key="vs_tp_max")
                vs_va_days = st.number_input("FRVP Window (days)", value=7, min_value=3, max_value=21, key="vs_va_days")
                vs_va_pct = st.number_input("FRVP Value Area (%)", value=90, min_value=50, max_value=95, step=5, key="vs_va_pct")
            with vc4:
                vs_slope_days = st.number_input("Slope Lookback (days)", value=3, min_value=1, max_value=10, key="vs_slope_days")
                vs_fee_preset = st.selectbox("Entry Fee", ["Maker (0.02%)", "Taker (0.06%)"], index=0, key="vs_fee")
                vs_risk = st.number_input("Risk / Trade (%)", value=1.0, step=0.25, format="%.2f", key="vs_risk")
                vs_no_overlap = st.checkbox("No Overlap (per side)", value=True, key="vs_noov")
                vs_log = st.checkbox("Log Scale", value=False, key="vs_log")

        if vs_sl_mode == "wf_6m" and not vs_sl_df.is_empty():
            latest_vs_sl = vs_sl_df.sort("input_date").row(-1, named=True)
            st.caption(
                f"Latest weekly WF 6m SL ({latest_vs_sl['input_date']}): "
                f"**{latest_vs_sl['sl']:.1f}%** "
                f"(`{latest_vs_sl['score_6m']:+.2f}R` over `{latest_vs_sl['trades_6m']}` closed trades, "
                f"`{latest_vs_sl['win_rate_6m']:.1f}%` WR)"
            )

        vs_params = ValueSweepParams(
            base_symbol=base_symbol,
            start_date=vs_start,
            end_date=vs_end,
            min_liquidation_amount=float(vs_min_liq),
            sides=tuple(vs_sides) if vs_sides else ("LONG", "SHORT"),
            sl_mode=vs_sl_mode,
            sl_pct=float(vs_sl),
            tp_mode=vs_tp_mode,
            tp_fixed_pct=float(vs_tp_fixed),
            tp_va_mult=float(vs_tp_mult),
            tp_min_pct=float(vs_tp_min),
            tp_max_pct=float(vs_tp_max),
            va_days=int(vs_va_days),
            va_pct=float(vs_va_pct) / 100.0,
            slope_days=int(vs_slope_days),
            percentage_per_trade=float(vs_risk),
            no_overlap=vs_no_overlap,
            entry_fee_rate=BLOFIN_LIMIT_ORDER_FEE if vs_fee_preset.startswith("Maker") else BLOFIN_MARKET_ORDER_FEE,
        )
        vs_use_cached_sl = (
            vs_sl_mode == "wf_6m"
            and vs_min_liq == 10000
            and vs_tp_mode == "va_width"
            and abs(vs_tp_mult - 0.75) < 1e-9
            and abs(vs_tp_min - 2.0) < 1e-9
            and abs(vs_tp_max - 7.0) < 1e-9
            and int(vs_va_days) == 7
            and int(vs_va_pct) == 90
            and int(vs_slope_days) == 3
            and set(vs_sides) == {"LONG", "SHORT"}
            and vs_fee_preset.startswith("Maker")
            and vs_no_overlap
        )
        vs_res = run_value_sweep_backtest(
            ohlcv,
            liq_df,
            vs_params,
            sl_schedule_df=vs_sl_df if vs_use_cached_sl else None,
        )
        render_kpis(vs_res)
        st.plotly_chart(build_equity_drawdown_fig(vs_res, vs_log), width="stretch")
        vcol_m, vcol_t = st.columns([1, 1.35])
        with vcol_m:
            st.plotly_chart(build_monthly_fig(vs_res), width="stretch")
        with vcol_t:
            st.subheader("Value Sweep Trade Log")
            st.dataframe(vs_res.trades_df.to_pandas(), height=250, width="stretch")
            st.download_button(
                "Download Value Sweep Trades CSV",
                data=vs_res.trades_df.write_csv(),
                file_name=f"{base_symbol}_value_sweep_trades.csv",
                mime="text/csv",
            )

    # ------------------------------------------------------------------
    # Tab 3: Combined Portfolio (Reversed + Value Sweep)
    # ------------------------------------------------------------------
    with tab3:
        if res is None or algo_params is None:
            st.warning("No walk-forward algorithm inputs stored yet. Run `trading-lab walkforward` first.")
        else:
            st.caption(
                f"Combines the active **Walk-Forward Algorithm** ({algo_fee_label}, "
                f"{algo_params.percentage_per_trade:.2f}% risk) and **Value Sweep (7D FRVP)** "
                f"({vs_fee_preset}, {vs_params.percentage_per_trade:.2f}% risk) results from the first two tabs."
            )
            if algo_params.start_date != vs_params.start_date or algo_params.end_date != vs_params.end_date:
                st.info(
                    f"The two tabs currently use different date ranges "
                    f"(Walk-Forward: {algo_params.start_date} to {algo_params.end_date - timedelta(days=1)}, "
                    f"Value Sweep: {vs_params.start_date} to {vs_params.end_date - timedelta(days=1)})."
                )
            comb_log = st.checkbox("Log Scale", value=False, key="comb_log")
            comb_res, corr = combine_backtest_results(res, vs_res, initial_capital=res.metrics.initial_capital)
            render_kpis(comb_res)
            sc1, sc2, sc3 = st.columns(3)
            sc1.metric("Reversed Return", f"{res.metrics.total_return_pct:+.2f}%", f"${res.metrics.final_capital:,.2f}")
            sc2.metric("Value Sweep Return", f"{vs_res.metrics.total_return_pct:+.2f}%", f"${vs_res.metrics.final_capital:,.2f}")
            sc3.metric("Daily Corr (Rev vs VS)", f"{corr:+.3f}")

            ov_fig = make_subplots(
                rows=2,
                cols=1,
                shared_xaxes=True,
                vertical_spacing=0.06,
                row_heights=[0.72, 0.28],
            )
            for lbl, r_obj, col in [
                ("Reversed (Walk-Forward)", res, "#F3A0F2"),
                ("Value Sweep (7D FRVP)", vs_res, "#F5B14C"),
                ("Combined Portfolio", comb_res, "#47DBCD"),
            ]:
                if not r_obj.equity_curve.is_empty():
                    ov_fig.add_trace(
                        go.Scatter(
                            x=r_obj.equity_curve["date"].to_list(),
                            y=r_obj.equity_curve["equity"].to_list(),
                            mode="lines",
                            name=lbl,
                            line=dict(color=col, width=2.4 if "Combined" in lbl else 1.8),
                        ),
                        row=1,
                        col=1,
                    )
            if not comb_res.equity_curve.is_empty():
                ov_fig.add_trace(
                    go.Scatter(
                        x=comb_res.equity_curve["date"].to_list(),
                        y=comb_res.equity_curve["drawdown_pct"].to_list(),
                        mode="lines",
                        name="Combined Drawdown (%)",
                        fill="tozeroy",
                        line=dict(color="#FF6B6B", width=1.4),
                    ),
                    row=2,
                    col=1,
                )
            ov_fig.update_yaxes(type="log" if comb_log else "linear", tickprefix="$", row=1, col=1)
            ov_fig.update_yaxes(ticksuffix="%", row=2, col=1)
            ov_fig.update_layout(
                template="plotly_dark",
                height=490,
                hovermode="x unified",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                margin=dict(l=12, r=12, t=24, b=12),
            )
            st.plotly_chart(ov_fig, width="stretch")

            ccol_m, ccol_t = st.columns([1, 1.35])
            with ccol_m:
                st.plotly_chart(build_monthly_fig(comb_res), width="stretch")
            with ccol_t:
                st.subheader("Combined Trade Log")
                st.dataframe(comb_res.trades_df.to_pandas(), height=250, width="stretch")
                st.download_button(
                    "Download Combined Trades CSV",
                    data=comb_res.trades_df.write_csv() if not comb_res.trades_df.is_empty() else "",
                    file_name=f"{base_symbol}_combined_trades.csv",
                    mime="text/csv",
                )

    # ------------------------------------------------------------------
    # Tab 4: Per-Hour Analysis & 24×15 Optimizer Score Heatmap
    # ------------------------------------------------------------------
    with tab4:
        ph1, ph2, ph3, ph4 = st.columns(4)
        ph_tp = ph1.number_input("TP (%)", value=4.0, step=0.2, key="ph_tp")
        ph_sl = ph2.number_input("SL (%)", value=1.0, step=0.1, key="ph_sl")
        ph_start = ph3.date_input("Start Date", value=min_d, min_value=min_d, max_value=max_d, key="ph_start")
        ph_wick = ph4.checkbox("TP on High/Low Wick", value=False, key="ph_wick")

        ph_df = run_per_hour_analysis(
            ohlcv=ohlcv,
            positions_df=positions_df,
            tp=float(ph_tp),
            sl=float(ph_sl),
            base_symbol=base_symbol,
            start_date=ph_start,
            end_date=max_d + timedelta(days=1),
            tp_on_wick=ph_wick,
        )
        st.subheader("Per-Hour R-Multiple Breakdown")
        st.dataframe(ph_df.to_pandas(), width="stretch", height=340)

        st.subheader("Level 1 Optimizer Score Heatmap (24 Hours × 15 TP/SL Pairs)")
        week_dates = sorted(algo_df["input_date"].unique().to_list()) if not algo_df.is_empty() else [max_d]
        sel_week = st.selectbox("Select Week Date", options=week_dates, index=len(week_dates) - 1)
        _, score_matrix = compute_lvl1_grid(
            ohlcv=ohlcv,
            positions_df=positions_df,
            till_date=sel_week,
            base_symbol=base_symbol,
            tp_on_wick=ph_wick,
        )
        hm_fig = go.Figure(
            data=go.Heatmap(
                z=score_matrix,
                x=PAIR_LABELS,
                y=[f"{h:02d}:00" for h in range(24)],
                colorscale="RdYlGn",
                zmid=0.0,
                hovertemplate="Hour %{y}<br>TP/SL %{x}<br>Score: %{z:.2f}<extra></extra>",
            )
        )
        hm_fig.update_layout(
            template="plotly_dark",
            height=560,
            xaxis_title="TP% / SL%",
            yaxis_title="Liquidation Hour (AMS)",
            margin=dict(l=12, r=12, t=20, b=12),
        )
        st.plotly_chart(hm_fig, width="stretch")

    # ------------------------------------------------------------------
    # Tab 5: Strategy Comparison Lab
    # ------------------------------------------------------------------
    with tab5:
        st.caption("Compare execution presets side-by-side over the same walk-forward history.")
        cmp_start = st.date_input("Comparison Start Date", value=min_d, min_value=min_d, max_value=max_d, key="cmp_s")
        if algo_df.is_empty():
            st.warning("Run `trading-lab walkforward` first.")
        else:
            base = dict(base_symbol=base_symbol, start_date=cmp_start, end_date=max_d + timedelta(days=1))
            configs = {
                "Smooth ON · Taker Entry": BacktestParams(**base, smooth_out_setups=True, entry_fee_rate=BLOFIN_MARKET_ORDER_FEE),
                "Smooth OFF · Taker Entry": BacktestParams(**base, smooth_out_setups=False, entry_fee_rate=BLOFIN_MARKET_ORDER_FEE),
                "Smooth ON · No Overlap": BacktestParams(**base, smooth_out_setups=True, no_overlap=True, entry_fee_rate=BLOFIN_MARKET_ORDER_FEE),
                "Smooth ON · Maker Entry": BacktestParams(**base, smooth_out_setups=True, entry_fee_rate=BLOFIN_LIMIT_ORDER_FEE, sl_slippage_pct=0.0),
            }
            results = run_parameter_comparison(ohlcv, positions_df, algo_df, configs)
            cmp_fig = go.Figure()
            palette = ["#47DBCD", "#F3A0F2", "#F5B14C", "#00D4A6"]
            rows = []
            for (name, r), color in zip(results.items(), palette):
                if not r.equity_curve.is_empty():
                    cmp_fig.add_trace(
                        go.Scatter(
                            x=r.equity_curve["date"].to_list(),
                            y=r.equity_curve["equity"].to_list(),
                            mode="lines",
                            name=name,
                            line=dict(color=color, width=2.2),
                        )
                    )
                m = r.metrics
                rows.append(
                    {
                        "Config": name,
                        "Final ($)": m.final_capital,
                        "Return %": m.total_return_pct,
                        "CAGR %": m.cagr_pct,
                        "Max DD %": m.max_drawdown_pct,
                        "Sharpe": m.sharpe_ratio,
                        "PF": m.profit_factor,
                        "Trades": m.trades,
                        "Win %": m.win_rate_pct,
                        "Fees ($)": m.total_fees,
                    }
                )
            cmp_fig.update_layout(
                template="plotly_dark",
                height=440,
                yaxis_tickprefix="$",
                hovermode="x unified",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                margin=dict(l=12, r=12, t=24, b=12),
            )
            st.plotly_chart(cmp_fig, width="stretch")
            st.dataframe(pl.DataFrame(rows).to_pandas(), width="stretch")


if __name__ == "__main__":
    main()
