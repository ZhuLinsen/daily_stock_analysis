# -*- coding: utf-8 -*-
"""
Data tools — wraps DataFetcherManager methods as agent-callable tools.

Tools:
- get_realtime_quote: real-time stock quote
- get_daily_history: historical OHLCV data
- get_chip_distribution: chip distribution analysis
- get_analysis_context: historical analysis context from DB
"""

import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from src.agent.data_evidence import record_data_artifact
from src.agent.tools.execution import check_tool_execution, get_tool_stock_identity, get_tool_analysis_target
from src.core.valuation_metrics import compute_valuation_metrics
from src.agent.tools.registry import ToolParameter, ToolDefinition, ToolPolicy

logger = logging.getLogger(__name__)

_MARKET_DATA_STOCK_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read"],
    permissions=["market_data:read"],
    scope_dimensions=["stock"],
    supported_asset_types=("stock",),
)
_MARKET_QUOTE_POLICY = replace(_MARKET_DATA_STOCK_POLICY, supported_asset_types=("stock", "index"))
_MARKET_DATA_CACHE_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read", "db_read", "db_write_cache"],
    permissions=["market_data:read"],
    scope_dimensions=["stock"],
    supported_asset_types=("stock", "index"),
)
_ANALYSIS_CONTEXT_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["db_read"],
    permissions=["analysis_context:read"],
    scope_dimensions=["stock"],
    cancellation_safe=True,
    supported_asset_types=("stock", "index"),
)
_PORTFOLIO_READ_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["db_read"],
    permissions=["portfolio:read"],
)

_fetcher_manager_singleton = None
_fetcher_manager_lock = Lock()
_DAILY_HISTORY_DEFAULT_DAYS = 60
_DAILY_HISTORY_MAX_DAYS = 365


def _get_fetcher_manager():
    """Return a module-level singleton DataFetcherManager.

    Re-creating the manager on every tool call causes Tushare re-init overhead
    (~2 s each) and prevents circuit-breaker cooldown from taking effect across
    consecutive tool calls within the same agent run.
    """
    from data_provider import DataFetcherManager
    global _fetcher_manager_singleton
    if _fetcher_manager_singleton is None:
        with _fetcher_manager_lock:
            if _fetcher_manager_singleton is None:
                _fetcher_manager_singleton = DataFetcherManager()
    return _fetcher_manager_singleton


def reset_fetcher_manager() -> None:
    """Clear the cached DataFetcherManager so runtime config reloads take effect."""
    global _fetcher_manager_singleton
    with _fetcher_manager_lock:
        _fetcher_manager_singleton = None


def _get_db():
    """Lazy import for DatabaseManager."""
    from src.storage import get_db
    return get_db()


def _normalize_history_days(days: Any) -> Tuple[int, Dict[str, Any]]:
    """Normalize LLM-provided history window and return response metadata."""
    requested_days = days
    warning = None
    try:
        if isinstance(days, bool):
            raise ValueError("bool is not a valid days value")
        effective_days = int(days)
    except (TypeError, ValueError):
        effective_days = _DAILY_HISTORY_DEFAULT_DAYS
        warning = (
            f"Invalid days value {requested_days!r}; "
            f"using default {_DAILY_HISTORY_DEFAULT_DAYS}."
        )

    if effective_days < 1:
        effective_days = 1
        warning = f"days must be >= 1; using {effective_days}."
    elif effective_days > _DAILY_HISTORY_MAX_DAYS:
        effective_days = _DAILY_HISTORY_MAX_DAYS
        warning = f"days exceeds max {_DAILY_HISTORY_MAX_DAYS}; truncated."

    metadata: Dict[str, Any] = {}
    if warning is not None:
        metadata.update(
            {
                "warning": warning,
                "requested_days": requested_days,
                "effective_days": effective_days,
            }
        )
    return effective_days, metadata


def _history_code_candidates(stock_code: str) -> Tuple[List[str], str]:
    """Return cache lookup candidates plus canonical write code."""
    identity = get_tool_stock_identity(stock_code)
    if identity is not None:
        return [identity.stock_code], identity.stock_code
    from data_provider.base import canonical_stock_code, normalize_stock_code
    from src.services.stock_list_parser import ParseStatus, parse_analysis_target

    raw_code = str(stock_code or "").strip()
    target = parse_analysis_target(raw_code)
    if target.asset_type == ParseStatus.INDEX:
        # Explicit index identities keep their canonical bucket (``sh000016``
        # / ``csi930955``) so index bars never land in the colliding stock
        # bucket (Story 1.5).
        return [target.canonical_id], target.canonical_id
    normalized_code = canonical_stock_code(normalize_stock_code(raw_code))
    candidates: List[str] = []
    for candidate in (canonical_stock_code(raw_code), normalized_code):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates, normalized_code


def _append_history_metadata(response: dict, metadata: Dict[str, Any]) -> dict:
    if metadata:
        response.update(metadata)
    return response


def _compact_fundamental_context(fundamental_context: dict) -> dict:
    """Reduce token footprint for tool responses while keeping key semantics."""
    if not isinstance(fundamental_context, dict):
        return {}
    blocks = (
        "valuation",
        "growth",
        "earnings",
        "institution",
        "capital_flow",
        "dragon_tiger",
        "boards",
    )
    compact = {
        "market": fundamental_context.get("market"),
        "status": fundamental_context.get("status"),
        "coverage": fundamental_context.get("coverage", {}),
    }
    for block in blocks:
        payload = fundamental_context.get(block, {})
        if isinstance(payload, dict):
            compact[block] = {
                "status": payload.get("status"),
                "data": payload.get("data", {}),
            }
        else:
            compact[block] = {"status": "failed", "data": {}}
    return compact


def _compact_portfolio_snapshot(snapshot: dict, include_positions: bool = False, top_n: int = 5) -> dict:
    """Shrink portfolio snapshot payload for default tool responses."""
    if not isinstance(snapshot, dict):
        return {}
    compact_accounts = []
    for account in snapshot.get("accounts", []) or []:
        if not isinstance(account, dict):
            continue
        positions = list(account.get("positions") or [])
        positions = sorted(
            positions,
            key=lambda item: float((item or {}).get("market_value_base") or 0.0),
            reverse=True,
        )
        account_payload = {
            "account_id": account.get("account_id"),
            "account_name": account.get("account_name"),
            "market": account.get("market"),
            "base_currency": account.get("base_currency"),
            "total_equity": account.get("total_equity"),
            "total_market_value": account.get("total_market_value"),
            "total_cash": account.get("total_cash"),
            "realized_pnl": account.get("realized_pnl"),
            "unrealized_pnl": account.get("unrealized_pnl"),
            "fx_stale": account.get("fx_stale"),
        }
        if include_positions:
            account_payload["positions"] = positions
        else:
            account_payload["position_count"] = len(positions)
            account_payload["top_positions"] = positions[:top_n]
        compact_accounts.append(account_payload)

    return {
        "as_of": snapshot.get("as_of"),
        "cost_method": snapshot.get("cost_method"),
        "currency": snapshot.get("currency"),
        "account_count": snapshot.get("account_count"),
        "total_cash": snapshot.get("total_cash"),
        "total_market_value": snapshot.get("total_market_value"),
        "total_equity": snapshot.get("total_equity"),
        "realized_pnl": snapshot.get("realized_pnl"),
        "unrealized_pnl": snapshot.get("unrealized_pnl"),
        "fx_stale": snapshot.get("fx_stale"),
        "accounts": compact_accounts,
    }


def _compact_portfolio_risk(risk: dict, top_n: int = 10) -> dict:
    """Shrink portfolio risk payload for tool responses."""
    if not isinstance(risk, dict):
        return {}
    concentration = risk.get("concentration", {}) or {}
    top_positions = list(concentration.get("top_positions") or [])
    top_positions = sorted(
        top_positions,
        key=lambda item: float((item or {}).get("weight_pct") or 0.0),
        reverse=True,
    )[:top_n]
    stop_loss = risk.get("stop_loss", {}) or {}
    stop_items = list(stop_loss.get("items") or [])
    stop_items = sorted(
        stop_items,
        key=lambda item: float((item or {}).get("loss_pct") or 0.0),
        reverse=True,
    )[:top_n]
    drawdown = risk.get("drawdown", {}) or {}
    return {
        "as_of": risk.get("as_of"),
        "currency": risk.get("currency"),
        "cost_method": risk.get("cost_method"),
        "thresholds": risk.get("thresholds", {}),
        "concentration": {
            "alert": concentration.get("alert", False),
            "top_weight_pct": concentration.get("top_weight_pct"),
            "top_positions": top_positions,
        },
        "drawdown": {
            "alert": drawdown.get("alert", False),
            "max_drawdown_pct": drawdown.get("max_drawdown_pct"),
            "current_drawdown_pct": drawdown.get("current_drawdown_pct"),
            "fx_stale": drawdown.get("fx_stale", False),
        },
        "stop_loss": {
            "near_alert": stop_loss.get("near_alert", False),
            "triggered_count": stop_loss.get("triggered_count", 0),
            "near_count": stop_loss.get("near_count", 0),
            "items": stop_items,
        },
    }


# ============================================================
# get_realtime_quote
# ============================================================

def _handle_get_realtime_quote(stock_code: str) -> dict:
    """Get real-time stock quote."""
    manager = _get_fetcher_manager()
    target = get_tool_analysis_target(stock_code)
    quote = manager.get_realtime_quote(stock_code, **({"analysis_target": target} if target is not None else {}))
    if quote is None:
        return {
            "error": f"No realtime quote available for {stock_code}",
            "retriable": False,
            "note": "All data sources unavailable (network or circuit-breaker). Skip this tool and proceed with historical data only.",
        }
    return _evaluate_realtime_quote(stock_code, quote, target)


def _evaluate_realtime_quote(stock_code: str, quote: Any, target: Any) -> dict:
    """Return the session-validated realtime quote payload shared by tools."""
    from zoneinfo import ZoneInfo
    from src.core.intraday_volume import (
        _US_TZ,
        aligned_quote_fields,
        build_ineligible_us_quote_metadata,
        extract_quote_session_date,
        resolve_agent_tool_market,
    )
    from src.core.trading_calendar import (
        MARKET_TIMEZONE,
        get_effective_trading_date,
        get_market_now,
        is_session_daily_bar_unclosed,
    )
    from src.services.history_loader import agent_intraday_volume_context

    scoped_ctx = agent_intraday_volume_context(stock_code)
    scoped_has_intraday_basis = bool(
        isinstance(scoped_ctx, dict)
        and scoped_ctx.get("basis") in ("intraday_rvol_5d", "intraday_unavailable")
    )
    market = resolve_agent_tool_market(stock_code, analysis_target=target, quote=quote)
    tz_name = MARKET_TIMEZONE.get(market or "")
    quote_tz = _US_TZ if (scoped_has_intraday_basis or market == "us") else (ZoneInfo(tz_name) if tz_name else _US_TZ)
    q_date = extract_quote_session_date(quote, market_tz=quote_tz)

    aligned_fields: Dict[str, Any] = {}
    is_stale_for_session = False
    is_unverified_for_session = False
    target_session_date: Optional[str] = None

    if scoped_has_intraday_basis:
        target_session_date = extract_quote_session_date(
            {"session_date": scoped_ctx.get("session_date")},
            market_tz=_US_TZ,
        ) or get_market_now("us").date().isoformat()
        aligned_fields = aligned_quote_fields(scoped_ctx, quote=quote)
        if aligned_fields:
            if aligned_fields.get("volume_ratio") is None:
                aligned_fields["volume_ratio_suppressed"] = True
        elif q_date is not None and q_date != target_session_date:
            is_stale_for_session = True
        else:
            is_unverified_for_session = True
    elif market == "us":
        us_now = get_market_now("us")
        if is_session_daily_bar_unclosed("us", market_now=us_now):
            target_session_date = us_now.date().isoformat()
            if q_date == target_session_date:
                aligned_fields = {
                    "volume_ratio": None,
                    "volume_ratio_basis": "intraday_unavailable",
                    "volume_ratio_session_date": q_date,
                    "volume_ratio_suppressed": True,
                }
            elif q_date is not None and q_date != target_session_date:
                is_stale_for_session = True
            else:
                is_unverified_for_session = True
        else:
            effective_session_date = get_effective_trading_date("us", current_time=us_now).isoformat()
            if q_date is not None and q_date < effective_session_date:
                target_session_date = effective_session_date
                is_stale_for_session = True

    optional_meta: Dict[str, Any] = {}
    if q_date is not None:
        optional_meta["resolved_quote_date"] = q_date
    for meta_attr in ("fetched_at", "is_stale", "stale_seconds", "fallback_from"):
        meta_val = getattr(quote, meta_attr, None)
        if meta_val is not None:
            optional_meta[meta_attr] = meta_val

    source_name = quote.source.value if hasattr(quote.source, "value") else str(quote.source)
    if is_stale_for_session or is_unverified_for_session:
        eligibility_meta = build_ineligible_us_quote_metadata(
            target_session_date=target_session_date,
            resolved_quote_date=q_date,
            is_stale_for_session=is_stale_for_session,
            is_unverified_for_session=is_unverified_for_session,
        )
        return {
            "code": quote.code,
            "name": quote.name,
            "price": None,
            "change_pct": None,
            "change_amount": None,
            "volume": None,
            "amount": None,
            "volume_ratio": None,
            "turnover_rate": None,
            "amplitude": None,
            "open": None,
            "high": None,
            "low": None,
            "pre_close": None,
            "pe_ratio": None,
            "pb_ratio": None,
            "total_mv": None,
            "circ_mv": None,
            "change_60d": None,
            "quote_date": getattr(quote, "quote_date", None),
            "provider_timestamp": getattr(quote, "provider_timestamp", None),
            **optional_meta,
            **eligibility_meta,
            "source": source_name,
        }

    record_data_artifact("realtime_quote", quote, stock_code=stock_code)
    return {
        "code": quote.code,
        "name": quote.name,
        "price": quote.price,
        "change_pct": quote.change_pct,
        "change_amount": quote.change_amount,
        "volume": quote.volume,
        "amount": quote.amount,
        "volume_ratio": quote.volume_ratio,
        **aligned_fields,
        "turnover_rate": quote.turnover_rate,
        "amplitude": quote.amplitude,
        "open": quote.open_price,
        "high": quote.high,
        "low": quote.low,
        "pre_close": quote.pre_close,
        "pe_ratio": quote.pe_ratio,
        "pb_ratio": quote.pb_ratio,
        "total_mv": quote.total_mv,
        "circ_mv": quote.circ_mv,
        "change_60d": quote.change_60d,
        "quote_date": getattr(quote, "quote_date", None),
        "provider_timestamp": getattr(quote, "provider_timestamp", None),
        **optional_meta,
        "source": source_name,
    }


get_realtime_quote_tool = ToolDefinition(
    name="get_realtime_quote",
    description="Get real-time stock quote including price, change%, volume ratio, "
                "turnover rate, PE, PB, market cap. Returns live market data.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519' (A-share), 'AAPL' (US), 'hk00700' (HK)",
        ),
    ],
    handler=_handle_get_realtime_quote,
    category="data",
    policy=_MARKET_QUOTE_POLICY,
)


# ============================================================
# get_daily_history
# ============================================================

def _handle_get_daily_history(stock_code: str, days: int = 60) -> dict:
    """Get daily OHLCV history data."""
    effective_days, metadata = _normalize_history_days(days)

    from src.services.history_loader import finite_volume_ratio, load_history_df
    df, source = load_history_df(stock_code, days=effective_days)

    if df is None or df.empty:
        return _append_history_metadata(
            {"error": f"No historical data available for {stock_code}"},
            metadata,
        )

    if source != "db_cache":
        _, normalized_code = _history_code_candidates(stock_code)
        try:
            from src.services.history_loader import closed_agent_bars
            closed = closed_agent_bars(stock_code, df)
            saved_count = 0 if closed.empty else _get_db().save_daily_data(closed, normalized_code, source)
            logger.info(
                "Agent daily history persisted for %s (source=%s, new_records=%s)",
                normalized_code,
                source,
                saved_count,
            )
        except Exception as exc:
            logger.warning(
                "Agent daily history persistence failed for %s: %s",
                normalized_code,
                exc,
            )

    # A float column cannot hold None: convert missing bar fields at export.
    from data_provider.base import (
        extract_volume_missing_dates,
        normalize_iso_date_set,
        normalize_iso_date_str,
    )
    attrs = getattr(df, "attrs", None) or {}
    missing_vol_dates = extract_volume_missing_dates(df)
    amount_unavailable = bool(attrs.get("amount_unavailable"))
    missing_amt_dates = normalize_iso_date_set(attrs.get("amount_missing_dates"))

    history = df.tail(effective_days)
    # Both providers and old cached bars may contain infinite returns after a zero close.
    valid = history.notna() & ~history.isin([float("inf"), float("-inf")])
    records = history.astype(object).where(valid, None).to_dict(orient="records")
    # Ensure date is string. Missing volume / volume ratios are null, matching
    # get_analysis_context() and DB cache behavior; do not fill them back to 0 or 1.0.
    for r in records:
        row_date_iso = normalize_iso_date_str(r.get("date"))
        if "date" in r:
            r["date"] = str(r["date"])
        if "volume" in r and row_date_iso and row_date_iso in missing_vol_dates:
            r["volume"] = None
        if "amount" in r and (amount_unavailable or (row_date_iso and row_date_iso in missing_amt_dates)):
            r["amount"] = None
        if "volume_ratio" in r:
            r["volume_ratio"] = finite_volume_ratio(r["volume_ratio"])

    response_code = stock_code
    if source == "db_cache" and records:
        response_code = records[-1].get("code") or response_code

    if source != "db_cache_stale":
        try:
            from src.services.history_loader import closed_agent_bars

            closed_df = closed_agent_bars(stock_code, df)
            closed_tail = closed_df.tail(effective_days) if closed_df is not None and not closed_df.empty else None
            if closed_tail is not None and not closed_tail.empty:
                closed_valid = closed_tail.notna() & ~closed_tail.isin([float("inf"), float("-inf")])
                closed_records = [
                    rec
                    for rec in closed_tail.astype(object).where(closed_valid, None).to_dict(orient="records")
                    if not rec.get("is_partial_bar") and not rec.get("is_estimated")
                ]
                if closed_records:
                    for rec in closed_records:
                        if "date" in rec:
                            rec["date"] = str(rec["date"])
                    latest_closed = closed_records[-1]
                    prev_closed = closed_records[-2] if len(closed_records) >= 2 else {}
                    record_data_artifact(
                        "daily_bars",
                        {
                            "today": dict(latest_closed),
                            "yesterday": dict(prev_closed) if isinstance(prev_closed, dict) else {},
                            "date": latest_closed.get("date"),
                            "data_missing": False,
                        },
                        stock_code=stock_code,
                    )
        except Exception:
            pass

    return _append_history_metadata({
        "code": response_code,
        "source": source,
        "cache_hit": source == "db_cache",
        "requested_days": effective_days,
        "effective_days": effective_days,
        "actual_records": len(records),
        "partial_cache": source == "db_cache" and len(records) < effective_days,
        "total_records": len(records),
        "data": records,
    }, metadata)


get_daily_history_tool = ToolDefinition(
    name="get_daily_history",
    description="Get daily OHLCV (open, high, low, close, volume) historical data "
                "with MA5/MA10/MA20 indicators. Returns the last N trading days.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519' (A-share), 'AAPL' (US)",
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Number of trading days to fetch (default: 60)",
            required=False,
            default=60,
        ),
    ],
    handler=_handle_get_daily_history,
    category="data",
    policy=_MARKET_DATA_CACHE_POLICY,
)


# ============================================================
# get_chip_distribution
# ============================================================

_prefetched_chip = ContextVar("prefetched_chip", default=(None, None))


@contextmanager
def agent_chip_scope(chip, *, miss: Optional[Tuple[str, date, float]] = None):
    """Scope both the prefetch and a short backoff after all providers returned no data."""
    token = _prefetched_chip.set((chip, miss))
    try:
        yield
    finally:
        _prefetched_chip.reset(token)


def _handle_get_chip_distribution(stock_code: str) -> dict:
    """Get chip distribution data."""
    from data_provider.base import normalize_stock_code
    from src.services.history_loader import get_frozen_target_date

    chip, miss = _prefetched_chip.get()
    target = get_frozen_target_date() or date.today()
    if chip is None and miss is not None:
        code, session, attempted_at = miss
        if (session == target and normalize_stock_code(code) == normalize_stock_code(stock_code)
                and 0 <= time.monotonic() - attempted_at < 60):
            return {"error": f"No chip distribution data available for {stock_code}"}
    if (
        chip is None
        or normalize_stock_code(chip.code) != normalize_stock_code(stock_code)
        or str(chip.date) != target.isoformat()
    ):
        chip = _get_fetcher_manager().get_chip_distribution(stock_code)

    if chip is None:
        return {"error": f"No chip distribution data available for {stock_code}"}

    record_data_artifact("chip_data", chip, stock_code=stock_code)
    return {
        "code": chip.code,
        "date": chip.date,
        "source": chip.source,
        **(chip.estimate_metadata() if chip.source == "local_estimate_baostock" else {}),
        "profit_ratio": chip.profit_ratio,
        "avg_cost": chip.avg_cost,
        "cost_90_low": chip.cost_90_low,
        "cost_90_high": chip.cost_90_high,
        "concentration_90": chip.concentration_90,
        "cost_70_low": chip.cost_70_low,
        "cost_70_high": chip.cost_70_high,
        "concentration_70": chip.concentration_70,
    }


get_chip_distribution_tool = ToolDefinition(
    name="get_chip_distribution",
    description="Get chip distribution analysis for a stock. Returns profit ratio, "
                "average cost, chip concentration at 90% and 70% levels. "
                "For local estimates, the primary metrics cover the full history. "
                "Use recent_profit_ratio only for comparison and disclose the estimate.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="A-share stock code, e.g., '600519'",
        ),
    ],
    handler=_handle_get_chip_distribution,
    category="data",
    policy=_MARKET_DATA_STOCK_POLICY,
)


# ============================================================
# get_analysis_context
# ============================================================

def _handle_get_analysis_context(stock_code: str) -> dict:
    """Get stored analysis context from database."""
    check_tool_execution()
    db = _get_db()
    context = db.get_analysis_context(stock_code)
    check_tool_execution()

    if context is None:
        return {"error": f"No analysis context in DB for {stock_code}"}

    from datetime import date as _date
    from src.core.intraday_volume import (
        clamp_db_analysis_context_to_cutoff,
        parse_iso_datetime,
        sanitize_intraday_analysis_context,
    )
    from src.services.history_loader import agent_intraday_volume_context, get_frozen_target_date

    from src.storage import DatabaseManager

    scoped_intraday_ctx = agent_intraday_volume_context(stock_code)
    frozen = get_frozen_target_date()
    today_obj = context.get("today") if isinstance(context, dict) else None
    today_marked_unclosed = bool(
        isinstance(today_obj, dict)
        and (today_obj.get("is_partial_bar") is True or today_obj.get("isPartialBar") is True)
    )
    if scoped_intraday_ctx is None:
        unclosed_cutoff = None
        if frozen is None:
            from src.agent.tools.analysis_tools import _resolve_unclosed_cutoff_date

            unclosed_cutoff = _resolve_unclosed_cutoff_date(stock_code)
        max_closed = frozen if frozen is not None else (unclosed_cutoff if unclosed_cutoff is not None else _date.max)
        strict_clamp = bool(
            isinstance(db, DatabaseManager)
            or frozen is not None
            or unclosed_cutoff is not None
            or today_marked_unclosed
        )
        if strict_clamp:
            context = clamp_db_analysis_context_to_cutoff(
                db,
                stock_code,
                context,
                max_closed_date=max_closed,
                allow_session_date=None,
                enforce_strict=True,
            )
            if context is None:
                return {"error": f"No closed analysis context in DB for {stock_code}"}
    else:
        allowed_session: Optional[_date] = None
        raw_sd = scoped_intraday_ctx.get("session_date")
        if isinstance(raw_sd, str) and len(raw_sd.strip()) >= 10:
            try:
                allowed_session = _date.fromisoformat(raw_sd.strip()[:10])
            except ValueError:
                allowed_session = None
        scoped_cutoff = parse_iso_datetime(scoped_intraday_ctx.get("cutoff_time"))
        if frozen is not None:
            context = clamp_db_analysis_context_to_cutoff(
                db,
                stock_code,
                context,
                max_closed_date=frozen,
                allow_session_date=allowed_session,
                max_updated_at=scoped_cutoff,
                enforce_strict=True,
            )
            if context is None:
                return {"error": f"No analysis context in DB for {stock_code}"}
        context = sanitize_intraday_analysis_context(context, scoped_intraday_ctx)

    # Return safely serializable version (remove raw_data to save tokens)
    safe_context = {}
    for k, v in context.items():
        check_tool_execution()
        if k == "raw_data":
            safe_context["has_raw_data"] = True
            safe_context["raw_data_count"] = len(v) if isinstance(v, list) else 0
        else:
            safe_context[k] = v

    today_bar = safe_context.get("today") if isinstance(safe_context.get("today"), dict) else {}
    if (
        not safe_context.get("data_missing")
        and not today_bar.get("is_partial_bar")
        and not today_bar.get("is_estimated")
    ):
        record_data_artifact("daily_bars", dict(safe_context), stock_code=stock_code)
    return safe_context


get_analysis_context_tool = ToolDefinition(
    name="get_analysis_context",
    description="Get historical analysis context from the database for a stock. "
                "Returns today's and yesterday's OHLCV data, MA alignment status, "
                "volume and price changes. Provides the technical data foundation.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519'",
        ),
    ],
    handler=_handle_get_analysis_context,
    category="data",
    policy=_ANALYSIS_CONTEXT_POLICY,
)


# ============================================================
# get_stock_info
# ============================================================

def _handle_get_stock_info(stock_code: str) -> dict:
    """Get stock fundamental information through unified fundamental context."""
    manager = _get_fetcher_manager()
    target = get_tool_analysis_target(stock_code)
    try:
        fundamental_context = manager.get_fundamental_context(stock_code, **({"analysis_target": target} if target is not None else {}))
    except Exception as e:
        logger.warning(f"get_stock_info via fundamental pipeline failed for {stock_code}: {e}")
        fundamental_context = manager.build_failed_fundamental_context(stock_code, str(e))

    compact_context = _compact_fundamental_context(fundamental_context)
    valuation = compact_context.get("valuation", {}).get("data", {})
    sector_rankings = compact_context.get("boards", {}).get("data", {})
    belong_boards = manager.get_belong_boards(stock_code)

    quote = None
    quote_getter = getattr(manager, "get_realtime_quote", None)
    if callable(quote_getter):
        try:
            quote = quote_getter(stock_code, **({"analysis_target": target} if target is not None else {}))
        except Exception as exc:
            logger.warning("get_stock_info realtime quote failed for %s: %s", stock_code, exc)
    quote_payload: Dict[str, Any] = {}
    if quote is not None:
        try:
            quote_payload = _evaluate_realtime_quote(stock_code, quote, target)
        except Exception as exc:
            logger.warning("get_stock_info quote session check failed for %s: %s", stock_code, exc)
    quote_ineligible = bool(
        quote_payload.get("is_stale_for_session")
        or quote_payload.get("is_unverified_for_session")
    )
    valuation_metrics = compute_valuation_metrics(
        compact_context,
        price=quote_payload.get("price"),
        pe_ratio=quote_payload.get("pe_ratio"),
        pb_ratio=quote_payload.get("pb_ratio"),
        quote_ineligible=quote_ineligible,
    )

    stock_name = stock_code.upper()
    try:
        stock_name = manager.get_stock_name(stock_code, **({"analysis_target": target} if target is not None else {})) or stock_name
    except Exception:
        pass

    if isinstance(fundamental_context, dict):
        record_data_artifact("fundamental_context", dict(fundamental_context), stock_code=stock_code)

    return {
        "code": stock_code.upper(),
        "name": stock_name,
        "pe_ratio": valuation.get("pe_ratio"),
        "pb_ratio": valuation.get("pb_ratio"),
        "total_mv": valuation.get("total_mv"),
        "circ_mv": valuation.get("circ_mv"),
        "valuation_metrics": valuation_metrics,
        "fundamental_context": compact_context,
        "belong_boards": belong_boards,
        # Compatibility alias for existing callers; prefer belong_boards.
        # Planned for future deprecation in a major version.
        "boards": belong_boards,
        "sector_rankings": sector_rankings,
    }


get_stock_info_tool = ToolDefinition(
    name="get_stock_info",
    description="Get stock fundamental information: valuation, growth, earnings, institution flow, "
                "code-calculated valuation metrics (PEG, Graham number, DDM reference value, PE band), "
                "stock sector membership (belong_boards; boards is compatibility alias) and "
                "sector rankings. Returns a compact fundamental_context to reduce token usage.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code: A-share '600519', US 'AAPL', HK '00700'",
        ),
    ],
    handler=_handle_get_stock_info,
    category="data",
    policy=_MARKET_DATA_STOCK_POLICY,
)


# ============================================================
# get_portfolio_snapshot
# ============================================================

def _handle_get_portfolio_snapshot(
    account_id: Optional[int] = None,
    cost_method: str = "fifo",
    include_positions: bool = False,
    include_risk: bool = True,
    as_of: Optional[str] = None,
) -> dict:
    """Get compact portfolio snapshot for account-aware suggestions."""
    method = (cost_method or "fifo").strip().lower()
    if method not in {"fifo", "avg"}:
        return {"error": "cost_method must be fifo or avg"}

    as_of_date = None
    if as_of:
        try:
            as_of_date = date.fromisoformat(str(as_of).strip())
        except ValueError:
            return {"error": "as_of must be YYYY-MM-DD"}

    try:
        from src.services.portfolio_service import PortfolioService
        from src.services.portfolio_risk_service import PortfolioRiskService
    except Exception as exc:
        logger.warning("get_portfolio_snapshot unavailable: %s", exc)
        return {"status": "not_supported", "error": f"portfolio module unavailable: {exc}"}

    try:
        portfolio_service = PortfolioService()
        snapshot = portfolio_service.get_portfolio_snapshot(
            account_id=account_id,
            as_of=as_of_date,
            cost_method=method,
        )
        result = {
            "status": "ok",
            "snapshot": _compact_portfolio_snapshot(snapshot, include_positions=bool(include_positions)),
        }
        if include_risk:
            try:
                risk_service = PortfolioRiskService(portfolio_service=portfolio_service)
                risk = risk_service.get_risk_report(
                    account_id=account_id,
                    as_of=as_of_date,
                    cost_method=method,
                )
                result["risk"] = {"status": "ok", **_compact_portfolio_risk(risk)}
            except Exception as risk_exc:
                logger.warning("get_portfolio_snapshot risk block failed: %s", risk_exc)
                result["risk"] = {"status": "failed", "error": str(risk_exc)}
        return result
    except Exception as exc:
        logger.warning("get_portfolio_snapshot failed: %s", exc)
        return {"status": "failed", "error": f"failed to fetch portfolio snapshot: {exc}"}


get_portfolio_snapshot_tool = ToolDefinition(
    name="get_portfolio_snapshot",
    description="Get portfolio snapshot summary and optional risk blocks. "
                "Default returns compact summary for lower token usage; "
                "set include_positions=true to include full position details.",
    parameters=[
        ToolParameter(
            name="account_id",
            type="integer",
            description="Optional account id; omit to use all active accounts.",
            required=False,
            default=None,
        ),
        ToolParameter(
            name="cost_method",
            type="string",
            description="Cost method: fifo or avg (default: fifo).",
            required=False,
            default="fifo",
            enum=["fifo", "avg"],
        ),
        ToolParameter(
            name="include_positions",
            type="boolean",
            description="Whether to include full positions in snapshot output (default: false).",
            required=False,
            default=False,
        ),
        ToolParameter(
            name="include_risk",
            type="boolean",
            description="Whether to include risk summary block (default: true).",
            required=False,
            default=True,
        ),
        ToolParameter(
            name="as_of",
            type="string",
            description="Optional snapshot date in YYYY-MM-DD format (default: today).",
            required=False,
            default=None,
        ),
    ],
    handler=_handle_get_portfolio_snapshot,
    category="data",
    policy=_PORTFOLIO_READ_POLICY,
)


# ============================================================
# Export all data tools
# ============================================================

ALL_DATA_TOOLS = [
    get_realtime_quote_tool,
    get_daily_history_tool,
    get_chip_distribution_tool,
    get_analysis_context_tool,
    get_stock_info_tool,
    get_portfolio_snapshot_tool,
]


# ============================================================
# get_capital_flow
# ============================================================

def _handle_get_capital_flow(stock_code: str) -> dict:
    """Get main-force capital flow data for a stock."""
    manager = _get_fetcher_manager()
    try:
        ctx = manager.get_capital_flow_context(stock_code)
    except Exception as exc:
        logger.warning("get_capital_flow failed for %s: %s", stock_code, exc)
        return {
            "stock_code": stock_code,
            "status": "error",
            "error": f"capital flow fetch failed: {exc}",
        }

    status = ctx.get("status", "not_supported")
    if isinstance(ctx, dict) and str(status).strip().lower() != "not_supported":
        record_data_artifact("capital_flow_block", dict(ctx), stock_code=stock_code)
    if status == "not_supported":
        return {
            "stock_code": stock_code,
            "status": "not_supported",
            "note": "Capital flow data is only available for A-share stocks (not ETFs/indices).",
        }

    data = ctx.get("data", {})
    stock_flow = data.get("stock_flow") or {}
    sector_rankings = data.get("sector_rankings") or {}
    errors = ctx.get("errors") or []

    return {
        "stock_code": stock_code,
        "status": status,
        "main_net_inflow": stock_flow.get("main_net_inflow"),
        "inflow_5d": stock_flow.get("inflow_5d"),
        "inflow_10d": stock_flow.get("inflow_10d"),
        "sector_rankings": {
            "top_inflow_sectors": sector_rankings.get("top", [])[:3],
            "top_outflow_sectors": sector_rankings.get("bottom", [])[:3],
        },
        "errors": errors,
    }


get_capital_flow_tool = ToolDefinition(
    name="get_capital_flow",
    description=(
        "Get main-force (主力) capital flow data for an A-share stock. "
        "Returns today's net inflow, 5-day and 10-day cumulative inflows, "
        "and top sector-level capital flow rankings. "
        "Only supported for A-share individual stocks (not ETFs, indices, HK, or US stocks)."
    ),
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="A-share stock code, e.g., '600519'",
        ),
    ],
    handler=_handle_get_capital_flow,
    category="data",
    policy=_MARKET_DATA_STOCK_POLICY,
)


ALL_DATA_TOOLS.append(get_capital_flow_tool)
