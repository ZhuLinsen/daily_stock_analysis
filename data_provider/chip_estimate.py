"""Optional estimate of circulating cost distribution from raw BaoStock daily bars."""
from datetime import date
import math
import re

import numpy as np

from .realtime_types import ChipDistribution, chip_unavailable


FIELDS = "date,code,high,low,close,preclose,volume,amount,turn,tradestatus,adjustflag"
MIN_ACTIVE = 60
MAX_UNKNOWN = 0.10
RECENT_SESSIONS = 210


def supports_estimate(code: str) -> bool:
    return bool(re.fullmatch(r"(?:60[0135]|68[89]|00[0123]|30[01])[0-9]{3}", code))


def _price_cdf(lows, highs, means):
    """Triangular day distributions with the observed VWAP as their mean.

    A triangular law has mean (low + mode + high) / 3. For a skewed day,
    contract the far tail just enough to keep the mode inside the support.
    A flat bar is a point mass, including shares exactly at the closing price.
    """
    low = np.maximum(lows, 3 * means - 2 * highs)
    high = np.minimum(highs, 3 * means - 2 * lows)
    mode = np.clip(3 * means - low - high, low, high)
    width = high - low
    left = width * (mode - low)
    right = width * (high - mode)

    def cdf(price):
        x = np.clip(price, low, high)
        below = (x - low) ** 2 / np.where(left > 0, left, 1)
        above = 1 - (high - x) ** 2 / np.where(right > 0, right, 1)
        return np.where(width <= 1e-10, price >= means - 1e-10, np.where(x < mode, below, above))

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
    prices, weights = [], []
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
            prices.append((low * scale, high * scale, min(high, max(low, vwap)) * scale))
            weights.append(remaining * turnover)
            remaining *= 1 - turnover
    except (KeyError, TypeError, ValueError, OverflowError):
        return chip_unavailable("InvalidBars")

    if len(weights) < MIN_ACTIVE or remaining > MAX_UNKNOWN:
        return chip_unavailable("InsufficientHistory")
    # Keep the long history as a coverage check and a longer comparison window.
    # The headline metrics describe only the most recent active sessions.
    lows, highs, means = np.asarray(prices).T
    mass = np.asarray(weights)
    close = float(bars[-1]["close"])
    profitable = _price_cdf(lows, highs, means)(close)
    n = min(RECENT_SESSIONS, len(weights))
    coverage = mass[:n].sum()
    recent = mass[:n] / coverage
    cdf = _price_cdf(lows[:n], highs[:n], means[:n])
    lo90, lo70, median, hi70, hi90 = _quantiles(cdf, recent, lows[:n].min(), highs[:n].max())

    return ChipDistribution(
        code=code, date=target.isoformat(), source="local_estimate_baostock",
        avg_cost=round(float(recent @ means[:n]), 4),
        profit_ratio=round(float(recent @ profitable[:n]), 6),
        estimate_sessions=n,
        recent_weight=round(float(coverage), 6),
        median_cost=round(float(median), 4),
        history_profit_ratio=round(float(np.average(profitable, weights=mass)), 6),
        history_avg_cost=round(float(np.average(means, weights=mass)), 4),
        cost_90_low=round(float(lo90), 4), cost_90_high=round(float(hi90), 4),
        cost_70_low=round(float(lo70), 4), cost_70_high=round(float(hi70), 4),
        concentration_90=round(float((hi90 - lo90) / (hi90 + lo90)), 6),
        concentration_70=round(float((hi70 - lo70) / (hi70 + lo70)), 6),
    )
