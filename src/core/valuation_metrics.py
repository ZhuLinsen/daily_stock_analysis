# -*- coding: utf-8 -*-
"""Deterministic valuation metrics computed from existing fundamental context.

The language model narrates these code-calculated reference values; it never
invents them. Assumptions are fixed constants so results stay reproducible,
and missing inputs degrade to ``None`` instead of raising or guessing.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Dict, Optional

# Fixed, conservative model assumptions (percent).
DDM_REQUIRED_RETURN_PCT = 8.0
DDM_MAX_GROWTH_PCT = 6.0
PE_BAND_MIN_PE = 8.0
PE_BAND_MAX_PE = 40.0
PE_BAND_LOW_FACTOR = 0.8
PE_BAND_HIGH_FACTOR = 1.2


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _positive(value: Any) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _block_data(context: Any, block_name: str) -> Dict[str, Any]:
    """Return the data payload of a ``{"status": ..., "data": {...}}`` block."""
    if not isinstance(context, Mapping):
        return {}
    block = context.get(block_name)
    if not isinstance(block, Mapping):
        return {}
    data = block.get("data")
    if isinstance(data, Mapping):
        return dict(data)
    return dict(block)


def align_fundamental_valuation(
    context: Dict[str, Any], quote: Mapping[str, Any],
) -> Dict[str, Any]:
    """Bind quote-derived fields to this request without changing cached fundamentals.

    The fundamental cache is shared across quotes. A missing field in the current
    snapshot must also replace its cached value, or we could combine two sessions.
    """
    if quote.get("is_stale_for_session") or quote.get("is_unverified_for_session"):
        quote = {}
    result = dict(context)
    block = context.get("valuation")
    data = block.get("data") if isinstance(block, dict) else None
    keys = ("pe_ratio", "pb_ratio", "total_mv", "circ_mv")
    if isinstance(data, dict) and any(key in data for key in keys):
        fields = {key: quote.get(key) for key in keys}
        status = "ok" if any(value is not None for value in fields.values()) else "partial"
        result["valuation"] = {
            **block, "data": {**data, **fields}, "status": status,
            "coverage": {"status": status},
        }
        result["coverage"] = {**(context.get("coverage") or {}), "valuation": status}
        if status == "partial" and context.get("status") in ("ok", "not_supported"):
            result["status"] = "partial"
        # Offshore contexts also expose a summary of unavailable blocks.
        if isinstance(context.get("missing_fields"), list):
            missing = [key for key in context["missing_fields"] if key != "valuation"]
            result["missing_fields"] = missing if status == "ok" else ["valuation", *missing]
            if status == "ok" and not {"partial", "failed"}.intersection(result["coverage"].values()):
                result["status"] = "ok"
            result["data_quality"] = result.get("status")

    # Cash per share is historical. Only its yield depends on today's quote.
    earnings = context.get("earnings")
    data = earnings.get("data") if isinstance(earnings, dict) else None
    dividend = data.get("dividend") if isinstance(data, dict) else None
    if isinstance(dividend, dict):
        cash = _finite(dividend.get("ttm_cash_dividend_per_share"))
        price = _positive(quote.get("price"))
        yield_pct = _round(cash / price * 100, 4) if cash is not None and price else None
        result["earnings"] = {
            **earnings,
            "data": {**data, "dividend": {**dividend, "ttm_dividend_yield_pct": yield_pct}},
        }
    return result


def compute_valuation_metrics(
    fundamental_context: Any,
    *,
    price: Any = None,
    pe_ratio: Any = None,
    pb_ratio: Any = None,
    quote_ineligible: bool = False,
) -> Dict[str, Any]:
    """Compute reference valuation metrics from fundamental context and price.

    Args:
        fundamental_context: Unified fundamental context (wrapped blocks or raw).
        price: Current price; required for per-share and upside metrics.
        pe_ratio: Optional quote-provided PE fallback.
        pb_ratio: Optional quote-provided PB fallback.
        quote_ineligible: True when the realtime quote was rejected for the
            current session; quote-derived valuation multiples must not be
            reused from the fundamental fallback block either.
    """
    valuation = _block_data(fundamental_context, "valuation")
    growth = _block_data(fundamental_context, "growth")
    earnings = _block_data(fundamental_context, "earnings")
    financial_report = earnings.get("financial_report")
    if not isinstance(financial_report, Mapping):
        financial_report = {}
    dividend = earnings.get("dividend")
    if not isinstance(dividend, Mapping):
        dividend = {}

    current_price = None if quote_ineligible else _positive(price)
    pe = None
    pb = None
    if not quote_ineligible:
        pe = _positive(pe_ratio) or _positive(valuation.get("pe_ratio"))
        pb = _positive(pb_ratio) or _positive(valuation.get("pb_ratio"))
    growth_yoy = _finite(growth.get("net_profit_yoy"))
    roe = _finite(growth.get("roe"))
    if roe is None:
        roe = _finite(financial_report.get("roe"))

    eps = current_price / pe if current_price and pe else None
    book_value_per_share = current_price / pb if current_price and pb else None

    ttm_dps = _positive(dividend.get("ttm_cash_dividend_per_share"))
    dividend_yield = None if quote_ineligible else _finite(dividend.get("ttm_dividend_yield_pct"))
    if dividend_yield is None and ttm_dps is not None and current_price is not None:
        dividend_yield = ttm_dps / current_price * 100
    if ttm_dps is None and dividend_yield is not None and dividend_yield > 0 and current_price is not None:
        ttm_dps = current_price * dividend_yield / 100

    peg = pe / growth_yoy if pe and growth_yoy and growth_yoy > 0 else None
    graham_number = (
        math.sqrt(22.5 * eps * book_value_per_share)
        if eps and book_value_per_share and eps > 0 and book_value_per_share > 0
        else None
    )

    ddm_growth = None
    ddm_growth_basis = None
    ddm_fair_value = None
    ddm_upside = None
    if ttm_dps is not None:
        if growth_yoy is not None:
            ddm_growth_basis = "net_profit_yoy_capped_0_6"
            ddm_growth = min(max(growth_yoy, 0.0), DDM_MAX_GROWTH_PCT)
        else:
            ddm_growth_basis = "zero_growth_assumption"
            ddm_growth = 0.0
        spread_pct = DDM_REQUIRED_RETURN_PCT - ddm_growth
        if spread_pct > 0:
            ddm_fair_value = ttm_dps / (spread_pct / 100.0)
            if current_price is not None:
                ddm_upside = (ddm_fair_value - current_price) / current_price * 100

    pe_band = None
    if eps and eps > 0 and growth_yoy is not None:
        raw_center_pe = growth_yoy
        anchor_pe = min(max(growth_yoy, PE_BAND_MIN_PE), PE_BAND_MAX_PE)
        center_clamped = anchor_pe != raw_center_pe
        low_pe = anchor_pe * PE_BAND_LOW_FACTOR
        high_pe = anchor_pe * PE_BAND_HIGH_FACTOR
        pe_band = {
            "low_pe": _round(low_pe),
            "mid_pe": _round(anchor_pe),
            "high_pe": _round(high_pe),
            "raw_center_pe": _round(raw_center_pe),
            "center_clamped": center_clamped,
            "low_price": _round(eps * low_pe),
            "mid_price": _round(eps * anchor_pe),
            "high_price": _round(eps * high_pe),
        }

    metrics = {
        "price": _round(current_price),
        "pe_ratio": _round(pe),
        "pb_ratio": _round(pb),
        "eps": _round(eps, 4),
        "book_value_per_share": _round(book_value_per_share, 4),
        "growth_yoy_pct": _round(growth_yoy),
        "roe_pct": _round(roe),
        "dividend_yield_pct": _round(dividend_yield),
        "ttm_cash_dividend_per_share": _round(ttm_dps, 4),
        "peg_ratio": _round(peg),
        "graham_number": _round(graham_number),
        "ddm_growth_assumption_pct": _round(ddm_growth),
        "ddm_growth_basis": ddm_growth_basis,
        "ddm_fair_value": _round(ddm_fair_value),
        "ddm_upside_pct": _round(ddm_upside),
        "pe_band": pe_band,
    }

    core_complete = bool(pe and pb and growth_yoy is not None and current_price is not None)
    value_keys = (
        "pe_ratio",
        "pb_ratio",
        "eps",
        "book_value_per_share",
        "growth_yoy_pct",
        "roe_pct",
        "dividend_yield_pct",
        "ttm_cash_dividend_per_share",
        "peg_ratio",
        "graham_number",
        "ddm_growth_assumption_pct",
        "ddm_fair_value",
        "ddm_upside_pct",
    )
    has_any_value = any(metrics.get(key) is not None for key in value_keys) or pe_band is not None
    if not has_any_value:
        status = "insufficient_data"
    elif core_complete:
        status = "ok"
    else:
        status = "partial"

    return {
        "status": status,
        "assumptions": {
            "ddm_required_return_pct": DDM_REQUIRED_RETURN_PCT,
            "ddm_growth_proxy": "net_profit_yoy_capped_0_6",
            "ddm_missing_growth_scenario": "zero_growth_assumption",
            "ddm_max_growth_pct": DDM_MAX_GROWTH_PCT,
            "pe_band_center_clamp_pe": [PE_BAND_MIN_PE, PE_BAND_MAX_PE],
            "pe_band_edge_factor": [PE_BAND_LOW_FACTOR, PE_BAND_HIGH_FACTOR],
        },
        **metrics,
    }
