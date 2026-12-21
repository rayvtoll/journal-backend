"""Zero-lookahead Fixed-Range Volume Profile (FRVP) engine using fast diff-array accumulation."""

from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

from trading_lab.engine.market_data import OHLCVSeries

VOL_SCALE = 10_000


@dataclass(frozen=True)
class FRVPSnapshot:
    """Strictly causal FRVP result for a lookback window ending strictly before an evaluation bar."""

    poc: float
    val: float
    vah: float
    midpoint: float
    width_pct: float
    slope: float | None = None


def compute_frvp_slice(
    lows: np.ndarray,
    highs: np.ndarray,
    volumes: np.ndarray,
    va_pct: float = 0.90,
    bin_pct: float = 0.001,
) -> tuple[float, float, float] | None:
    """Compute exact (POC, VAL, VAH) on a contiguous slice of closed candles.

    Uses a history-length-invariant global log-price grid anchored at 0.0
    (bin = floor(log(price) / log(1 + bin_pct))) with uniform volume distribution
    across each candle's [lo_bin, hi_bin] and POC-outward Value Area expansion.
    """
    n = int(lows.shape[0])
    if n == 0:
        return None

    log_step = math.log(1.0 + bin_pct)
    lo_bins = np.floor(np.log(lows) / log_step).astype(np.int64)
    hi_bins = np.maximum(np.floor(np.log(highs) / log_step).astype(np.int64), lo_bins)
    spans = (hi_bins - lo_bins + 1).astype(np.int64)
    vpb = np.maximum(np.rint((volumes * VOL_SCALE) / spans).astype(np.int64), 0)

    return _frvp_from_bins(lo_bins, hi_bins, spans, vpb, log_step, va_pct)


def _frvp_from_bins(
    lo_bins: np.ndarray,
    hi_bins: np.ndarray,
    spans: np.ndarray,
    vpb: np.ndarray,
    log_step: float,
    va_pct: float,
) -> tuple[float, float, float] | None:
    min_b = int(lo_bins.min())
    max_b = int(hi_bins.max())
    nb = max_b - min_b + 1

    # O(N + B) diff-array accumulation — exact match to inner range loops
    diff = np.zeros(nb + 1, dtype=np.int64)
    np.add.at(diff, lo_bins - min_b, vpb)
    np.add.at(diff, hi_bins - min_b + 1, -vpb)
    hist = np.cumsum(diff[:-1])

    total_vol = int(np.sum(vpb * spans))
    if total_vol <= 0:
        return None

    best_b = int(np.argmax(hist))
    target = total_vol * va_pct
    va_v = int(hist[best_b])
    left = best_b
    right = best_b
    while va_v < target and (left > 0 or right < nb - 1):
        vl = int(hist[left - 1]) if left > 0 else -1
        vr = int(hist[right + 1]) if right < nb - 1 else -1
        if vr >= vl:
            right += 1
            va_v += vr
        else:
            left -= 1
            va_v += vl

    poc = 0.5 * (
        math.exp((min_b + best_b) * log_step)
        + math.exp((min_b + best_b + 1) * log_step)
    )
    val = math.exp((min_b + left) * log_step)
    vah = math.exp((min_b + right + 1) * log_step)
    return poc, val, vah


class FRVPCache:
    """Precomputed log-bin arrays over an OHLCVSeries for fast repeated causal FRVP queries."""

    def __init__(
        self,
        lo_bins: np.ndarray,
        hi_bins: np.ndarray,
        spans: np.ndarray,
        vpb: np.ndarray,
        log_step: float,
    ) -> None:
        self._lo_bins = lo_bins
        self._hi_bins = hi_bins
        self._spans = spans
        self._vpb = vpb
        self._log_step = log_step

    @classmethod
    def from_ohlcv(cls, ohlcv: OHLCVSeries, bin_pct: float = 0.001) -> "FRVPCache":
        log_step = math.log(1.0 + bin_pct)
        if ohlcv.empty:
            empty = np.empty(0, dtype=np.int64)
            return cls(empty, empty, empty, empty, log_step)
        lo_bins = np.floor(np.log(ohlcv.low) / log_step).astype(np.int64)
        hi_bins = np.maximum(np.floor(np.log(ohlcv.high) / log_step).astype(np.int64), lo_bins)
        spans = (hi_bins - lo_bins + 1).astype(np.int64)
        vpb = np.maximum(np.rint((ohlcv.volume * VOL_SCALE) / spans).astype(np.int64), 0)
        return cls(lo_bins, hi_bins, spans, vpb, log_step)

    def frvp_at(
        self,
        end_idx: int,
        bars: int = 2016,
        va_pct: float = 0.90,
    ) -> tuple[float, float, float] | None:
        """Compute (POC, VAL, VAH) strictly on [end_idx - bars, end_idx)."""
        start_idx = end_idx - bars
        if start_idx < 0 or end_idx > self._lo_bins.shape[0] or bars <= 0:
            return None
        return _frvp_from_bins(
            self._lo_bins[start_idx:end_idx],
            self._hi_bins[start_idx:end_idx],
            self._spans[start_idx:end_idx],
            self._vpb[start_idx:end_idx],
            self._log_step,
            va_pct,
        )

    def weekly_snapshot_at(
        self,
        end_idx: int,
        ref_price: float,
        va_bars: int = 2016,
        slope_bars: int = 864,
        va_pct: float = 0.90,
    ) -> FRVPSnapshot | None:
        """Compute strictly causal FRVP + midpoint slope ending strictly before `end_idx`."""
        cur = self.frvp_at(end_idx, bars=va_bars, va_pct=va_pct)
        if cur is None or ref_price <= 0.0:
            return None
        poc, val, vah = cur
        mid = 0.5 * (val + vah)
        width_pct = (vah - val) / ref_price * 100.0

        slope: float | None = None
        if slope_bars > 0:
            prev = self.frvp_at(end_idx - slope_bars, bars=va_bars, va_pct=va_pct)
            if prev is not None:
                prev_mid = 0.5 * (prev[1] + prev[2])
                if prev_mid > 0.0:
                    slope = (mid - prev_mid) / prev_mid

        return FRVPSnapshot(
            poc=poc,
            val=val,
            vah=vah,
            midpoint=mid,
            width_pct=width_pct,
            slope=slope,
        )
