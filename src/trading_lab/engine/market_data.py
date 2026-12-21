"""Contiguous NumPy representation for OHLCV candles with O(log N) slicing."""

from __future__ import annotations

from calendar import timegm
from dataclasses import dataclass
from datetime import date, datetime, timezone
import numpy as np


def dt_to_sec(dt: datetime) -> int:
    """Convert a naive wall-clock datetime directly to integer epoch seconds (no TZ shift)."""
    return int(timegm(dt.timetuple()))


def date_to_sec(d: date) -> int:
    """Convert a calendar date (at 00:00:00) directly to integer epoch seconds."""
    return int(timegm((d.year, d.month, d.day, 0, 0, 0, 0, 0, 0)))


def sec_to_dt(sec: int) -> datetime:
    """Convert wall-clock epoch seconds back to a naive datetime."""
    return datetime.fromtimestamp(int(sec), tz=timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class OHLCVSeries:
    """Sorted, contiguous 1D NumPy arrays for ultra-fast simulation and signal scanning."""

    symbol: str
    timeframe: str
    ts: np.ndarray      # int64 wall-clock epoch seconds, strictly ascending
    open: np.ndarray    # float64
    high: np.ndarray    # float64
    low: np.ndarray     # float64
    close: np.ndarray   # float64
    volume: np.ndarray  # float64

    def __len__(self) -> int:
        return int(self.ts.shape[0])

    @property
    def empty(self) -> bool:
        return self.ts.shape[0] == 0

    def slice_bounds(self, start_sec: int, end_sec: int) -> tuple[int, int]:
        """Return half-open index range [lo, hi) for start_sec <= ts < end_sec."""
        lo = int(np.searchsorted(self.ts, start_sec, side="left"))
        hi = int(np.searchsorted(self.ts, end_sec, side="left"))
        return lo, hi

    def find_index(self, target_sec: int) -> int:
        """Return exact index for target_sec, or -1 if absent."""
        idx = int(np.searchsorted(self.ts, target_sec, side="left"))
        if idx < self.ts.shape[0] and int(self.ts[idx]) == target_sec:
            return idx
        return -1

    def slice_arrays(
        self, start_sec: int, end_sec: int
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Return zero-copy views (ts, open, high, low, close) for [start_sec, end_sec)."""
        lo, hi = self.slice_bounds(start_sec, end_sec)
        return (
            self.ts[lo:hi],
            self.open[lo:hi],
            self.high[lo:hi],
            self.low[lo:hi],
            self.close[lo:hi],
        )
