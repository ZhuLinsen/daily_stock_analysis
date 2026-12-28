"""Optional estimate of circulating cost distribution from raw BaoStock daily bars."""
from datetime import date
import math
import re

import numpy as np

from .realtime_types import ChipDistribution, chip_unavailable


FIELDS = "date,code,open,high,low,close,preclose,volume,amount,turn,tradestatus,adjustflag"
MIN_ACTIVE = 60
MAX_UNKNOWN = 0.10
RECENT_SESSIONS = 210


def supports_estimate(code: str) -> bool:
    return bool(re.fullmatch(r"(?:60[0135]|68[89]|00[0123]|30[01])[0-9]{3}", code))


def _recent_profit(lows, highs, peaks, weights, close):
    """AKShare-style 150 price levels on the same ex-rights basis as the long series."""
    start = lows.min()
    step = max(.01, (highs.max() - start) / 149)
    grid = start + np.arange(150) * step
    # Evaluate the triangular density at each tick. A flat day puts unit mass in one bin (density * step = 1).
    x = grid[:, None]
    width = highs - lows
    left = (x - lows) / np.where(peaks > lows, peaks - lows, 1)
    right = (highs - x) / np.where(highs > peaks, highs - peaks, 1)
    density = 2 * np.maximum(0, np.minimum(left, right)) / np.where(width > 0, width, 1)
    flat = width == 0
    density[:, flat] = 0
    density[np.floor((lows[flat] - start) / step).astype(int).clip(0, 149), flat] = 1.0 / step
    profile = density @ weights
    total = profile.sum()
    if total <= 0:
        return None
    return round(float(profile[grid <= close].sum() / total), 6)


def _price_cdf(low, high, mode):
    """Use the daily VWAP as the triangle peak, as described in Tushare cyq_perf."""
    width = high - low
    left = width * (mode - low)
    right = width * (high - mode)

    def cdf(price):
        x = np.clip(price, low, high)
        below = (x - low) ** 2 / np.where(left > 0, left, 1)
        above = 1 - (high - x) ** 2 / np.where(right > 0, right, 1)
        return np.where(width <= 1e-10, price >= mode - 1e-10, np.where(x < mode, below, above))

    return cdf


def _quantiles(cdf, weights, low, high):
    """Invert the mixture CDF without rounding daily prices to sample points."""
    targets = np.array([.05, .15, .50, .85, .95])
    low = np.full_like(targets, low)
    high = np.full_like(targets, high)
    for _ in range(42):
        mid = (low + high) / 2
        reached = cdf(mid[:, None]) @ weights >= targets
        low, high = np.where(reached, low, mid), np.where(reached, mid, high)
    return high


def estimate_chips(code: str, target: date, bars: list[dict], sessions) -> ChipDistribution | None:
    """Reject missing sessions and unobserved mass instead of inventing opening inventory."""
    if not bars or bars[-1].get("date") != target.isoformat():
        return chip_unavailable("ChipDateMismatch")
    if sessions is None or [row.get("date") for row in bars] != [d.isoformat() for d in sessions]:
        return chip_unavailable("IncompleteSessions")
    symbol = ("sh." if code.startswith("6") else "sz.") + code
    remaining = scale = 1.0
    next_preclose = None
    prices, weights, peaks = [], [], []
    try:
        for index, row in enumerate(reversed(bars)):
            if row["code"] != symbol or row["adjustflag"] != "3":
                return chip_unavailable("InvalidBars")
            high, low, close, volume, amount = (
                float(row[key]) for key in ("high", "low", "close", "volume", "amount")
            )
            if not (0 < low <= close <= high < math.inf):
                return chip_unavailable("InvalidBars")
            if next_preclose is not None:
                # Ex-rights day preclose is the previous close on the new basis.
                scale *= next_preclose / close
                if not (0 < scale < math.inf and 0 < low * scale <= high * scale < math.inf):
                    return chip_unavailable("InvalidBars")
            if index < len(bars) - 1:
                next_preclose = float(row["preclose"])
                if not 0 < next_preclose < math.inf:
                    return chip_unavailable("InvalidBars")
            if row["tradestatus"] == "0":
                if volume != 0 or amount != 0 or high != low or float(row["turn"] or 0) != 0:
                    return chip_unavailable("InvalidBars")
                if not index:
                    return chip_unavailable("Suspended")
                continue
            if row["tradestatus"] != "1" or not (0 < volume < math.inf and 0 < amount < math.inf):
                return chip_unavailable("InvalidBars")
            vwap = amount / volume
            if not low - 0.005 <= vwap <= high + 0.005:
                return chip_unavailable("InvalidBars")
            turnover = float(row["turn"] or 0) / 100
            if not 0 < turnover <= 1:
                return chip_unavailable("InvalidTurnover")
            # Work backwards: only shares surviving all later sessions remain.
            opening = float(row["open"])
            if not low <= opening <= high:
                return chip_unavailable("InvalidBars")
            peaks.append((opening + high + low + close) * scale / 4)
            prices.append((low * scale, high * scale, min(high, max(low, vwap)) * scale))
            weights.append(remaining * turnover)
            remaining *= 1 - turnover
    except (KeyError, TypeError, ValueError, OverflowError):
        return chip_unavailable("InvalidBars")

    if len(weights) < MIN_ACTIVE or remaining > MAX_UNKNOWN:
        return chip_unavailable("InsufficientHistory")
    # All primary metrics describe the same full window. The recent grid is a reference only.
    lows, highs, means = np.asarray(prices).T
    mass = np.asarray(weights)
    normalized = mass / mass.sum()
    close = float(bars[-1]["close"])
    cdf = _price_cdf(lows, highs, means)
    lo90, lo70, median, hi70, hi90 = _quantiles(cdf, normalized, lows.min(), highs.max())
    profit = round(float(normalized @ cdf(close)), 6)
    average = round(float(normalized @ means), 4)
    n = min(RECENT_SESSIONS, len(weights))
    recent = _recent_profit(lows[:n], highs[:n], np.asarray(peaks[:n]), mass[:n], close)
    return ChipDistribution(
        code=code, date=target.isoformat(), source="local_estimate_baostock",
        avg_cost=average, profit_ratio=profit, estimate_sessions=len(weights),
        recent_sessions=n, recent_weight=round(float(mass[:n].sum()), 6),
        recent_profit_ratio=recent, unresolved_weight=round(remaining, 6),
        median_cost=round(float(median), 4),
        history_profit_ratio=profit, history_avg_cost=average,
        cost_90_low=round(float(lo90), 4), cost_90_high=round(float(hi90), 4),
        cost_70_low=round(float(lo70), 4), cost_70_high=round(float(hi70), 4),
        concentration_90=round(float((hi90 - lo90) / (hi90 + lo90)), 6),
        concentration_70=round(float((hi70 - lo70) / (hi70 + lo70)), 6),
    )
