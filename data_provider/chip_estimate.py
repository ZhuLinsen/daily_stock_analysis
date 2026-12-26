"""Optional estimate of circulating cost distribution from raw BaoStock daily bars."""
from datetime import date
import math
import re

import numpy as np

from .realtime_types import ChipDistribution, chip_unavailable


FIELDS = "date,code,high,low,close,preclose,volume,amount,turn,tradestatus,adjustflag"
MIN_ACTIVE = 60
MAX_UNKNOWN = 0.10
# Equal-probability samples from each day's triangular price distribution.
_QUANTILES = (np.arange(41) + 0.5) / 41


def supports_estimate(code: str) -> bool:
    return bool(re.fullmatch(r"(?:60[0135]|68[89]|00[0123]|30[01])[0-9]{3}", code))


def _daily_prices(low, high, vwap):
    if low == high:
        return np.full_like(_QUANTILES, low)
    width = high - low
    mode = min(high, max(low, vwap))
    return np.where(
        _QUANTILES < (mode - low) / width,
        low + np.sqrt(_QUANTILES * width * (mode - low)),
        high - np.sqrt((1 - _QUANTILES) * width * (high - mode)),
    )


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
            prices.append(_daily_prices(low, high, vwap) * scale)
            weights.append(remaining * turnover)
            remaining *= 1 - turnover
    except (KeyError, TypeError, ValueError, OverflowError):
        return chip_unavailable("InvalidBars")

    if len(weights) < MIN_ACTIVE or remaining > MAX_UNKNOWN:
        return chip_unavailable("InsufficientHistory")
    costs = np.concatenate(prices)
    mass = np.repeat(weights, len(_QUANTILES))
    order = costs.argsort()
    costs, mass = costs[order], mass[order] / mass.sum()
    cdf = mass.cumsum()
    lo90, lo70, hi70, hi90 = costs[np.searchsorted(cdf, [0.05, 0.15, 0.85, 0.95])]

    return ChipDistribution(
        code=code, date=target.isoformat(), source="local_estimate_baostock",
        avg_cost=round(float(costs @ mass), 4),
        profit_ratio=round(float(mass[costs <= float(bars[-1]["close"]) + 1e-9].sum()), 6),
        cost_90_low=round(float(lo90), 4), cost_90_high=round(float(hi90), 4),
        cost_70_low=round(float(lo70), 4), cost_70_high=round(float(hi70), 4),
        concentration_90=round(float((hi90 - lo90) / (hi90 + lo90)), 6),
        concentration_70=round(float((hi70 - lo70) / (hi70 + lo70)), 6),
    )
