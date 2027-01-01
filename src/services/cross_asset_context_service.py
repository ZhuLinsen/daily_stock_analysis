# -*- coding: utf-8 -*-
"""Cross-asset context assembly service for Issue #1910 & Issue #2823 (cross-asset-v1).

Boundary rules (maintainer-confirmed):

- Cross-asset signals only calibrate risk appetite and confidence; they are
  never trading instructions.
- ``get_context`` NEVER raises: any assembly failure degrades to a minimal
  ``risk_appetite="unknown"`` context so the main analysis continues
  (fail-open, same semantics as daily_market_context).
- ``risk_appetite`` is a deterministic, threshold-constants-driven vote over
  ``status == "ok"`` items in indices/fx/volatility/rates — no LLM involved.
  Commodities (Issue #2823) provide market evidence only and NEVER vote or
  alter ``risk_appetite``, ``impact_summary``, or ``risk_tags``.
"""

from __future__ import annotations

import inspect
import logging
import math
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

from src.schemas.cross_asset_context import (
    CROSS_ASSET_GROUPS,
    CrossAssetChangeWindow,
    CrossAssetContext,
    CrossAssetDataQuality,
    CrossAssetGroupQuality,
    CrossAssetItem,
)
from src.services.stock_commodity_linkage import resolve_stock_commodity_links

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Deterministic voting thresholds (v1 contract; fixed by unit tests)
# ---------------------------------------------------------------------------
MIN_EFFECTIVE_VOTES = 3
NET_RISK_ON_THRESHOLD = 2
NET_RISK_OFF_THRESHOLD = -2
VIX_CALM_LEVEL = 16.0
VIX_ELEVATED_LEVEL = 20.0
VIX_HIGH_LEVEL = 25.0
VIX_CALM_VOTE = 1
VIX_ELEVATED_VOTE = -1
VIX_HIGH_VOTE = -2
VIX_RELIEF_CHANGE_PCT = -5.0
RATES_EXTREME_CHANGE_PCT = 1.5
RATES_SURGE_VOTE = -1
RATES_RELIEF_VOTE = 1

# In-process LRU cache: bounded cardinality with 24h TTL.
_CACHE_TTL_SECONDS = 24 * 3600.0
_CACHE_MAX_ENTRIES = 256

CacheKey = Tuple[str, str, str, float, int]

_MARKET_LABELS = {
    "cn": "A股",
    "hk": "港股",
    "us": "美股",
    "jp": "日股",
    "kr": "韩股",
    "tw": "台股",
    "au": "澳股",
}
_VALID_MARKETS = frozenset(_MARKET_LABELS)


def normalize_cross_asset_market(market: Any) -> str:
    normalized = str(market or "").strip().lower()
    return normalized if normalized in _VALID_MARKETS else "cn"


def _is_non_finite(number: Optional[float]) -> bool:
    return number is not None and not math.isfinite(number)


def _is_commodity_window_strictly_comparable(
    window: Optional[CrossAssetChangeWindow],
    item: CrossAssetItem,
) -> bool:
    if window is None or item.status != "ok" or item.stale:
        return False
    if item.is_proxy or item.series_type == "continuous":
        return False
    if item.symbol and str(item.symbol).strip().upper().endswith("=F"):
        return False
    if window.state != "comparable":
        return False
    if window.rollover_detected is True:
        return False
    if not window.start or not window.end or window.start >= window.end:
        return False
    if item.as_of and window.end != item.as_of:
        return False
    if (
        window.start_contract_month
        and window.end_contract_month
        and window.start_contract_month != window.end_contract_month
    ):
        return False
    return True


def _sanitize_commodity_item(item: CrossAssetItem) -> Tuple[CrossAssetItem, bool]:
    """Sanitize a commodity item: invalid price fails item; invalid/contradictory pct fails only its window."""
    if item.status != "ok":
        return item, False

    if _is_non_finite(item.value):
        return (
            item.model_copy(
                update={
                    "status": "error",
                    "error": "non_finite_value",
                    "value": None,
                    "change_pct": None,
                    "change_5d_pct": None,
                    "window_1d": None,
                    "window_5d": None,
                }
            ),
            True,
        )

    updates: Dict[str, Any] = {}
    limitations = list(item.limitations) if item.limitations else []
    changed = False

    if _is_non_finite(item.change_pct):
        updates["change_pct"] = None
        if item.window_1d is not None:
            updates["window_1d"] = item.window_1d.model_copy(update={"state": "non_finite_value"})
        else:
            updates["window_1d"] = CrossAssetChangeWindow(end=item.as_of, state="non_finite_value")
        if "1d:non_finite_value" not in limitations:
            limitations.append("1d:non_finite_value")
        changed = True
    elif item.change_pct is not None and not _is_commodity_window_strictly_comparable(item.window_1d, item):
        updates["change_pct"] = None
        changed = True

    if _is_non_finite(item.change_5d_pct):
        updates["change_5d_pct"] = None
        if item.window_5d is not None:
            updates["window_5d"] = item.window_5d.model_copy(update={"state": "non_finite_value"})
        else:
            updates["window_5d"] = CrossAssetChangeWindow(end=item.as_of, state="non_finite_value")
        if "5d:non_finite_value" not in limitations:
            limitations.append("5d:non_finite_value")
        changed = True
    elif item.change_5d_pct is not None and not _is_commodity_window_strictly_comparable(item.window_5d, item):
        updates["change_5d_pct"] = None
        changed = True

    if not changed:
        return item, False

    if limitations:
        updates["limitations"] = limitations
    return item.model_copy(update=updates), True


def sanitize_non_finite_items(
    snapshot: Dict[str, Dict[str, CrossAssetItem]],
) -> Dict[str, Dict[str, CrossAssetItem]]:
    """OR-COR-be3a04e3: mark non-finite ok items invalid BEFORE any consumer.

    Single entry-point filter applied before voting / summary / quality
    stats / caching. For non-commodity groups, non-finite ``value`` or
    ``change_pct`` rebuilds the item as ``status="error"`` /
    ``error="non_finite_value"``. For commodities (Issue #2823), non-finite
    ``value`` invalidates the item while non-finite ``change_pct`` or
    ``change_5d_pct`` invalidates only the affected window and preserves a
    valid price level. The input snapshot is never mutated.
    """

    sanitized: Dict[str, Dict[str, CrossAssetItem]] = {}
    replaced = False
    for group in CROSS_ASSET_GROUPS:
        items = snapshot.get(group) or {}
        cleaned: Dict[str, CrossAssetItem] = {}
        for key, item in items.items():
            if group == "commodities":
                clean_item, item_changed = _sanitize_commodity_item(item)
                cleaned[key] = clean_item
                if item_changed:
                    replaced = True
            elif item.status == "ok" and (
                _is_non_finite(item.value) or _is_non_finite(item.change_pct)
            ):
                cleaned[key] = item.model_copy(
                    update={
                        "status": "error",
                        "error": "non_finite_value",
                        "value": None,
                        "change_pct": None,
                    }
                )
                replaced = True
            else:
                cleaned[key] = item
        sanitized[group] = cleaned
    return sanitized if replaced else snapshot


def _fx_usd_change_pct(key: str, change_pct: Optional[float]) -> Optional[float]:
    """Normalize FX change_pct so > 0 always means USD strength / local weakness.

    Pairs quoted as XXXUSD (e.g. AUDUSD, EURUSD, GBPUSD, NZDUSD) rise when the
    non-USD currency strengthens, so their sign is inverted relative to
    USDXXX / DXY tickers.
    """

    if change_pct is None:
        return None
    normalized_key = str(key or "").strip().upper().removesuffix("=X")
    if normalized_key.endswith("USD") and not normalized_key.startswith("USD"):
        return -change_pct
    return change_pct


def compute_risk_appetite(snapshot: Dict[str, Dict[str, CrossAssetItem]]) -> Tuple[str, int, int]:
    """Deterministic risk_appetite vote.

    Returns ``(risk_appetite, net_votes, effective_votes)``.
    Voting universe: ``status == "ok"`` items in indices/fx/volatility/rates.
    Commodities NEVER participate in voting (Issue #2823).
    """

    net = 0
    effective = 0
    indices_has_ok = False
    volatility_has_ok = False
    vix_stressed = False

    for _key, item in (snapshot.get("indices") or {}).items():
        if item.status != "ok" or item.change_pct is None:
            continue
        indices_has_ok = True
        if item.change_pct > 0:
            net += 1
            effective += 1
        elif item.change_pct < 0:
            net -= 1
            effective += 1

    for key, item in (snapshot.get("fx") or {}).items():
        if item.status != "ok" or item.change_pct is None:
            continue
        usd_change = _fx_usd_change_pct(key, item.change_pct)
        if usd_change is None:
            continue
        if usd_change > 0:
            net -= 1
            effective += 1
        elif usd_change < 0:
            net += 1
            effective += 1

    for _key, item in (snapshot.get("volatility") or {}).items():
        if item.status != "ok" or item.value is None:
            continue
        volatility_has_ok = True
        if item.value >= VIX_HIGH_LEVEL:
            net += VIX_HIGH_VOTE
            effective += 1
            vix_stressed = True
        elif item.value >= VIX_ELEVATED_LEVEL:
            net += VIX_ELEVATED_VOTE
            effective += 1
            vix_stressed = True
        elif item.change_pct is not None and (
            (item.value < VIX_CALM_LEVEL and item.change_pct < 0)
            or item.change_pct <= VIX_RELIEF_CHANGE_PCT
        ):
            net += VIX_CALM_VOTE
            effective += 1

    for _key, item in (snapshot.get("rates") or {}).items():
        if item.status != "ok" or item.change_pct is None:
            continue
        if item.change_pct >= RATES_EXTREME_CHANGE_PCT:
            net += RATES_SURGE_VOTE
            effective += 1
        elif (
            item.change_pct <= -RATES_EXTREME_CHANGE_PCT
            and volatility_has_ok
            and not vix_stressed
        ):
            net += RATES_RELIEF_VOTE
            effective += 1

    if effective < MIN_EFFECTIVE_VOTES or (not indices_has_ok and not volatility_has_ok):
        return "unknown", net, effective
    if net <= NET_RISK_OFF_THRESHOLD:
        return "risk_off", net, effective
    if net >= NET_RISK_ON_THRESHOLD:
        return "risk_on", net, effective
    return "neutral", net, effective


def _format_value(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    return f"{value:,.2f}"


def _format_signal(key: str, item: CrossAssetItem) -> Optional[str]:
    if item.status != "ok" or item.value is None:
        return None
    label = item.name or key
    change = ""
    if item.change_pct is not None:
        change = f"({item.change_pct:+.2f}%)"
    return f"{label} {_format_value(item.value)}{change}"


def build_impact_summary(
    market: str,
    risk_appetite: str,
    snapshot: Dict[str, Dict[str, CrossAssetItem]],
    effective_votes: int,
) -> str:
    """Deterministic zh template; no LLM involved."""

    market_label = _MARKET_LABELS.get(normalize_cross_asset_market(market), "A股")
    signals: List[str] = []
    vix_item = (snapshot.get("volatility") or {}).get("VIX")
    if vix_item is not None:
        text = _format_signal("VIX", vix_item)
        if text:
            signals.append(text)
    index_signals = []
    for key, item in (snapshot.get("indices") or {}).items():
        text = _format_signal(key, item)
        if text:
            index_signals.append((abs(item.change_pct or 0.0), text))
    index_signals.sort(reverse=True)
    signals.extend(text for _weight, text in index_signals[:2])
    fx_signals: List[Tuple[float, str]] = []
    for key, item in (snapshot.get("fx") or {}).items():
        if item.status == "ok" and item.value is not None:
            text = _format_signal(key, item)
            if text:
                fx_signals.append((abs(item.change_pct or 0.0), text))
    fx_signals.sort(reverse=True)

    rate_signals: List[Tuple[float, str]] = []
    for key, item in (snapshot.get("rates") or {}).items():
        if item.status == "ok" and item.value is not None:
            text = _format_signal(key, item)
            if text:
                rate_signals.append((abs(item.change_pct or 0.0), text))
    rate_signals.sort(reverse=True)

    # Keep decisive rates/FX signals visible even when VIX + two indices already exist.
    if rate_signals and rate_signals[0][0] >= RATES_EXTREME_CHANGE_PCT:
        signals.append(rate_signals[0][1])
        if fx_signals:
            signals.append(fx_signals[0][1])
    else:
        if fx_signals:
            signals.append(fx_signals[0][1])
        if rate_signals:
            signals.append(rate_signals[0][1])
    signals_text = "，".join(signals[:4]) if signals else "有效外部数据不足"

    if risk_appetite == "risk_off":
        return (
            f"外部环境偏 risk-off：{signals_text}；"
            f"对本次{market_label}分析构成拖累，宜控制激进度并降低仓位进攻性。"
        )
    if risk_appetite == "risk_on":
        return f"外部环境偏 risk-on：{signals_text}；外部环境总体支持本次{market_label}分析。"
    if risk_appetite == "neutral":
        return f"外部环境信号中性：{signals_text}；暂无明确方向性指引。"
    return f"外部环境信号不足（有效信号 {effective_votes} 项，阈值 {MIN_EFFECTIVE_VOTES} 项），跨资产方向暂不可判。"


def build_risk_tags(
    risk_appetite: str,
    snapshot: Dict[str, Dict[str, CrossAssetItem]],
) -> List[str]:
    tags: List[str] = []
    vix_item = (snapshot.get("volatility") or {}).get("VIX")
    if vix_item is not None and vix_item.status == "ok" and vix_item.value is not None:
        if vix_item.value >= VIX_HIGH_LEVEL:
            tags.append("vix_high")
        elif vix_item.value >= VIX_ELEVATED_LEVEL:
            tags.append("vix_elevated")
    if any(
        item.status == "ok" and (_fx_usd_change_pct(key, item.change_pct) or 0.0) > 0
        for key, item in (snapshot.get("fx") or {}).items()
    ):
        tags.append("usd_strength")
    if any(
        item.status == "ok" and (item.change_pct or 0.0) >= RATES_EXTREME_CHANGE_PCT
        for item in (snapshot.get("rates") or {}).values()
    ):
        tags.append("rates_surge")
    down_indices = sum(
        1
        for item in (snapshot.get("indices") or {}).values()
        if item.status == "ok" and (item.change_pct or 0.0) < 0
    )
    if down_indices >= 2:
        tags.append("equities_broad_down")
    if risk_appetite == "unknown":
        tags.append("data_limited")
    return tags


def _collect_commodity_limitations(items: Dict[str, CrossAssetItem]) -> List[str]:
    """Emit deduplicated controlled limitation codes for commodity comparability/status."""
    codes: List[str] = []
    seen: set[str] = set()

    def _add(code: str) -> None:
        if code not in seen:
            seen.add(code)
            codes.append(code)

    for key, item in items.items():
        if item.status != "ok":
            err_code = (
                item.error
                if item.error in ("timeout", "rate_limited", "permission_denied", "no_data", "calendar_unknown", "future_timestamp_rejected")
                else "provider_error"
            )
            _add(f"commodities:{key}:{err_code}")
            continue
        if item.stale:
            _add(f"commodities:{key}:stale_data")
        if item.limitations and "missing_latest_session" in item.limitations:
            _add(f"commodities:{key}:missing_latest_session")
        if item.series_type == "continuous":
            _add(f"commodities:{key}:continuous_roll_unknown")
            continue
        if item.window_1d is not None and item.window_1d.state not in ("comparable", "stale"):
            _add(f"commodities:{key}:1d:{item.window_1d.state}")
        if item.window_5d is not None and item.window_5d.state not in ("comparable", "stale"):
            _add(f"commodities:{key}:5d:{item.window_5d.state}")
    return codes


def build_data_quality(snapshot: Dict[str, Dict[str, CrossAssetItem]]) -> CrossAssetDataQuality:
    quality = CrossAssetDataQuality()
    limitations: List[str] = []
    for group in CROSS_ASSET_GROUPS:
        items = snapshot.get(group) or {}
        group_quality = CrossAssetGroupQuality(item_count=len(items))
        sources: List[str] = []
        as_of_values: List[str] = []
        errors: List[str] = []
        for item in items.values():
            if item.source:
                sources.append(item.source)
            if item.as_of:
                as_of_values.append(item.as_of)
            if item.stale:
                group_quality.stale = True
            if item.error:
                errors.append(item.error)
            if item.status == "ok":
                group_quality.ok_count += 1
        if sources:
            group_quality.source = max(set(sources), key=sources.count)
        if as_of_values:
            group_quality.as_of = max(as_of_values)
        if errors:
            group_quality.error = errors[0]
            if len(errors) > 1:
                group_quality.error = f"{group_quality.error} (+{len(errors) - 1} more)"
        if group_quality.item_count > 0 and group_quality.ok_count == 0:
            limitations.append(f"{group}:no_ok_data")
        if group_quality.stale:
            limitations.append(f"{group}:stale_data")
        if group == "commodities" and items:
            for code in _collect_commodity_limitations(items):
                if code not in limitations:
                    limitations.append(code)
        setattr(quality, group, group_quality)
    quality.limitations = limitations
    return quality


def build_cross_asset_context(
    *,
    market: str,
    trade_date: date,
    snapshot: Dict[str, Dict[str, CrossAssetItem]],
    cutoff_at: Optional[datetime] = None,
) -> CrossAssetContext:
    """Pure rule engine: snapshot -> CrossAssetContext (no I/O)."""

    snapshot = sanitize_non_finite_items(snapshot)
    normalized = normalize_cross_asset_market(market)
    risk_appetite, _net, effective_votes = compute_risk_appetite(snapshot)
    return CrossAssetContext(
        market=normalized,
        trade_date=trade_date.isoformat(),
        risk_appetite=risk_appetite,
        indices=dict(snapshot.get("indices") or {}),
        fx=dict(snapshot.get("fx") or {}),
        rates=dict(snapshot.get("rates") or {}),
        commodities=dict(snapshot.get("commodities") or {}),
        crypto=dict(snapshot.get("crypto") or {}),
        volatility=dict(snapshot.get("volatility") or {}),
        impact_summary=build_impact_summary(normalized, risk_appetite, snapshot, effective_votes),
        risk_tags=build_risk_tags(risk_appetite, snapshot),
        data_quality=build_data_quality(snapshot),
        cutoff_at=cutoff_at,
    )


def build_minimal_unknown_context(
    *,
    market: Any,
    trade_date: Any,
    reason: str,
    cutoff_at: Optional[datetime] = None,
) -> CrossAssetContext:
    """Fail-open minimal context; never raises on bad inputs."""

    try:
        normalized = normalize_cross_asset_market(market)
    except Exception:
        normalized = "cn"
    if isinstance(trade_date, datetime):
        trade_date = trade_date.date()
    elif not isinstance(trade_date, date):
        try:
            trade_date = date.fromisoformat(str(trade_date)[:10])
        except Exception:
            trade_date = date.today()
    safe_cutoff: Optional[datetime] = None
    if isinstance(cutoff_at, datetime) and cutoff_at.tzinfo is not None and cutoff_at.utcoffset() is not None:
        try:
            safe_cutoff = cutoff_at.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            safe_cutoff = None
    return CrossAssetContext(
        market=normalized,
        trade_date=trade_date.isoformat(),
        risk_appetite="unknown",
        impact_summary="跨资产外围数据暂不可用（数据源失败或超时），本次分析不引入跨资产方向参考。",
        risk_tags=["data_limited"],
        data_quality=CrossAssetDataQuality(limitations=[f"cross_asset_context_error:{str(reason)[:120]}"]),
        cutoff_at=safe_cutoff,
    )


def _enforce_snapshot_cutoff(
    snapshot: Dict[str, Dict[str, CrossAssetItem]],
    cutoff_at_utc: Optional[datetime],
) -> Dict[str, Dict[str, CrossAssetItem]]:
    """Reject any freshly fetched item whose as_of_timestamp exceeds cutoff_at_utc, preserving siblings."""
    if cutoff_at_utc is None:
        return snapshot
    replaced = False
    cleaned_snapshot: Dict[str, Dict[str, CrossAssetItem]] = {}
    for group in CROSS_ASSET_GROUPS:
        items = snapshot.get(group) or {}
        cleaned_group: Dict[str, CrossAssetItem] = {}
        for key, item in items.items():
            if item.as_of_timestamp is not None and item.as_of_timestamp > cutoff_at_utc:
                existing_lims = list(item.limitations) if item.limitations else []
                if "future_timestamp_rejected" not in existing_lims:
                    existing_lims.append("future_timestamp_rejected")
                cleaned_group[key] = item.model_copy(
                    update={
                        "status": "error",
                        "error": "future_timestamp_rejected",
                        "value": None,
                        "change_pct": None,
                        "change_5d_pct": None,
                        "as_of": None,
                        "as_of_timestamp": None,
                        "window_1d": None,
                        "window_5d": None,
                        "limitations": existing_lims if group == "commodities" else None,
                    }
                )
                replaced = True
            else:
                cleaned_group[key] = item
        cleaned_snapshot[group] = cleaned_group
    return cleaned_snapshot if replaced else snapshot


def _context_respects_cutoff(context: CrossAssetContext, cutoff_at_utc: datetime) -> bool:
    """Defense-in-depth anti-lookahead check: no cached item timestamp may exceed cutoff."""
    if context.cutoff_at is not None and context.cutoff_at > cutoff_at_utc:
        return False
    for group in CROSS_ASSET_GROUPS:
        items = getattr(context, group, None) or {}
        for item in items.values():
            if item.as_of_timestamp is not None and item.as_of_timestamp > cutoff_at_utc:
                return False
    return True


def _invoke_fetch_market_snapshot(
    fetcher: Any,
    market: str,
    trade_date: date,
    *,
    cutoff_at: Optional[datetime],
) -> Dict[str, Dict[str, CrossAssetItem]]:
    """Invoke ``fetcher.fetch_market_snapshot`` preserving 2-arg mock compatibility."""
    fn = fetcher.fetch_market_snapshot
    if cutoff_at is not None:
        try:
            params = inspect.signature(fn).parameters
            accepts_cutoff = "cutoff_at" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_cutoff = False
        if accepts_cutoff:
            return fn(market, trade_date, cutoff_at=cutoff_at)
    return fn(market, trade_date)


def _should_cache_context(context: CrossAssetContext) -> bool:
    """Avoid caching snapshots degraded only by transient commodity timeouts/rate-limits.

    When a core voting group (indices/volatility/rates/fx) already timed out and
    exhausted the snapshot budget (e.g., FX stalled), keep caching the snapshot so
    subsequent stocks do not repeatedly stall on the same slow core ticker.
    """
    core_timed_out = any(
        item.status == "error" and item.error == "timeout"
        for group in (context.indices, context.volatility, context.rates, context.fx)
        for item in (group or {}).values()
    )
    if core_timed_out:
        return True
    for item in (context.commodities or {}).values():
        if item.status == "error" and item.error in {"timeout", "rate_limited"}:
            return False
    return True


class CrossAssetContextService:
    """Assemble one CrossAssetContext per (market, trade_date, cutoff); fail-open."""

    def __init__(
        self,
        *,
        fetcher: Any = None,
        config: Any = None,
        cache_ttl_seconds: float = _CACHE_TTL_SECONDS,
        cache_max_entries: int = _CACHE_MAX_ENTRIES,
    ) -> None:
        self._fetcher = fetcher
        # Explicitly injected fetchers (tests / custom wiring) are sticky:
        # config-driven rebuild below only applies to fetchers this service
        # created itself.
        self._fetcher_injected = fetcher is not None
        # Normalized (timeout, stale) signature of the managed fetcher's
        # creation settings; ``None`` until the service builds one.
        self._fetcher_params: Optional[Tuple[float, int]] = None
        self._config = config
        self._cache_ttl_seconds = float(cache_ttl_seconds)
        self._cache_max_entries = max(1, int(cache_max_entries))
        self._cache: OrderedDict[CacheKey, Tuple[float, CrossAssetContext]] = OrderedDict()
        self._inflight: Dict[CacheKey, Future[CrossAssetContext]] = {}
        self._lock = threading.Lock()

    def get_context(
        self,
        market: str,
        trade_date: date,
        stock_code: Optional[str] = None,
        *,
        industry: Optional[str] = None,
        stock_name: Optional[str] = None,
        fundamental_context: Optional[Mapping[str, Any]] = None,
        business_profile: Any = None,
        prior_trend: Any = None,
        stock_as_of: Optional[str] = None,
        trend_as_of: Optional[str] = None,
        is_index_etf: bool = False,
        report_language: Optional[str] = None,
        config: Any = None,
        cutoff_at: Optional[datetime] = None,
    ) -> CrossAssetContext:
        """Return the cross-asset context; NEVER raises.

        Disabled switch / any failure -> minimal ``risk_appetite="unknown"``
        context (fail-open). Evaluates the enabled switch BEFORE touching the
        cache so toggling the switch never leaks enabled data when off or
        poisons the cache with disabled entries when turned back on.

        Market snapshots are cached strictly per ``(market, trade_date, cutoff)``
        with ``sector_links=[]`` and treated as READ-ONLY inputs when building
        per-stock commodity linkages (Issue #2824).
        """

        try:
            normalized = normalize_cross_asset_market(market)
            if isinstance(trade_date, datetime):
                trade_date = trade_date.date()
            elif not isinstance(trade_date, date):
                trade_date = date.fromisoformat(str(trade_date)[:10])

            # 1. Check enabled switch FIRST — never read or write cache when disabled.
            effective_config = config if config is not None else self._config
            if effective_config is not None and not getattr(
                effective_config, "cross_asset_context_enabled", True
            ):
                return build_minimal_unknown_context(
                    market=normalized,
                    trade_date=trade_date,
                    reason="cross_asset_context_disabled",
                    cutoff_at=cutoff_at,
                )

            # 2. Validate explicit cutoff_at (reject ambiguous naive or out-of-range datetimes).
            cutoff_utc: Optional[datetime] = None
            if cutoff_at is not None:
                if not isinstance(cutoff_at, datetime) or cutoff_at.tzinfo is None or cutoff_at.utcoffset() is None:
                    return build_minimal_unknown_context(
                        market=normalized,
                        trade_date=trade_date,
                        reason="naive_cutoff_at_rejected",
                    )
                try:
                    cutoff_utc = cutoff_at.astimezone(timezone.utc)
                except (ValueError, OverflowError):
                    return build_minimal_unknown_context(
                        market=normalized,
                        trade_date=trade_date,
                        reason="cutoff_at_out_of_range",
                    )

            timeout_seconds, stale_days = self._resolve_fetcher_params(effective_config)
            cutoff_token = cutoff_utc.isoformat() if cutoff_utc is not None else "date_only"
            cache_key: CacheKey = (
                normalized,
                trade_date.isoformat(),
                cutoff_token,
                timeout_seconds,
                stale_days,
            )

            effective_language = (
                report_language
                if report_language is not None
                else str(getattr(effective_config, "report_language", None) or "zh")
            )

            def _personalize(base_ctx: CrossAssetContext) -> CrossAssetContext:
                return self._apply_per_stock_linkage(
                    base_ctx,
                    stock_code=stock_code,
                    stock_name=stock_name,
                    industry=industry,
                    fundamental_context=fundamental_context,
                    business_profile=business_profile,
                    prior_trend=prior_trend,
                    stock_as_of=stock_as_of,
                    trend_as_of=trend_as_of,
                    is_index_etf=is_index_etf,
                    report_language=effective_language,
                )

            # 3. Check cache and coordinate concurrent in-flight callers on exact key.
            wait_future: Optional[Future[CrossAssetContext]] = None
            own_future: Optional[Future[CrossAssetContext]] = None
            with self._lock:
                cached = self._cache_get_locked(cache_key, cutoff_utc=cutoff_utc)
                if cached is not None:
                    return _personalize(cached)
                existing_inflight = self._inflight.get(cache_key)
                if existing_inflight is not None:
                    wait_future = existing_inflight
                else:
                    own_future = Future()
                    self._inflight[cache_key] = own_future

            if wait_future is not None:
                wait_timeout = max(2.0, timeout_seconds + 2.0)
                result = wait_future.result(timeout=wait_timeout)
                if cutoff_utc is None or _context_respects_cutoff(result, cutoff_utc):
                    return _personalize(result)
                return build_minimal_unknown_context(
                    market=normalized,
                    trade_date=trade_date,
                    reason="cutoff_visibility_mismatch",
                    cutoff_at=cutoff_utc,
                )

            # 4. First caller executes I/O outside lock and fulfills waiters with pure market snapshot.
            assert own_future is not None
            try:
                fetcher = self._get_fetcher(effective_config)
                snapshot = _invoke_fetch_market_snapshot(
                    fetcher,
                    normalized,
                    trade_date,
                    cutoff_at=cutoff_utc,
                )
                snapshot = _enforce_snapshot_cutoff(snapshot, cutoff_utc)
                context = build_cross_asset_context(
                    market=normalized,
                    trade_date=trade_date,
                    snapshot=snapshot,
                    cutoff_at=cutoff_utc,
                )
                if _should_cache_context(context):
                    with self._lock:
                        self._cache_set_locked(cache_key, context)
                own_future.set_result(context)
                return _personalize(context)
            except Exception as exc:
                logger.warning(
                    "Cross-asset context assembly failed, falling back to minimal unknown context: %s",
                    exc,
                    exc_info=True,
                )
                fallback = build_minimal_unknown_context(
                    market=normalized,
                    trade_date=trade_date,
                    reason=f"{type(exc).__name__}: {exc}",
                    cutoff_at=cutoff_utc,
                )
                if not own_future.done():
                    own_future.set_result(fallback)
                return fallback
            finally:
                if not own_future.done():
                    own_future.set_exception(RuntimeError("in-flight fetch aborted"))
                with self._lock:
                    if self._inflight.get(cache_key) is own_future:
                        self._inflight.pop(cache_key, None)
        except Exception as exc:
            logger.warning(
                "Cross-asset context assembly failed, falling back to minimal unknown context: %s",
                exc,
                exc_info=True,
            )
            return build_minimal_unknown_context(
                market=market,
                trade_date=trade_date if isinstance(trade_date, date) else None,
                reason=f"{type(exc).__name__}: {exc}",
                cutoff_at=cutoff_at,
            )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _get_fetcher(self, config: Any) -> Any:
        with self._lock:
            if self._fetcher is not None:
                if self._fetcher_injected:
                    return self._fetcher
                if self._fetcher_params == self._resolve_fetcher_params(config):
                    return self._fetcher
            from data_provider.cross_asset_fetcher import CrossAssetFetcher

            timeout_seconds = getattr(config, "cross_asset_context_timeout_seconds", 8)
            stale_days = getattr(config, "cross_asset_context_stale_days", 2)
            self._fetcher = CrossAssetFetcher(
                timeout_seconds=timeout_seconds,
                stale_days=stale_days,
            )
            self._fetcher_params = self._resolve_fetcher_params(config)
            return self._fetcher

    @staticmethod
    def _resolve_fetcher_params(config: Any) -> Tuple[float, int]:
        """Normalized (timeout, stale) signature for reload detection."""
        timeout_seconds = getattr(config, "cross_asset_context_timeout_seconds", 8)
        stale_days = getattr(config, "cross_asset_context_stale_days", 2)
        try:
            timeout_seconds = max(1.0, float(timeout_seconds))
        except (TypeError, ValueError):
            timeout_seconds = 8.0
        try:
            stale_days = max(0, int(stale_days))
        except (TypeError, ValueError):
            stale_days = 2
        return timeout_seconds, stale_days

    def _cache_get_locked(
        self,
        key: CacheKey,
        *,
        cutoff_utc: Optional[datetime] = None,
    ) -> Optional[CrossAssetContext]:
        entry = self._cache.get(key)
        if entry is None:
            return None
        stored_at, context = entry
        if (time.time() - stored_at) > self._cache_ttl_seconds:
            self._cache.pop(key, None)
            return None
        if cutoff_utc is not None and not _context_respects_cutoff(context, cutoff_utc):
            return None
        self._cache.move_to_end(key)
        return context

    @staticmethod
    def _apply_per_stock_linkage(
        market_context: CrossAssetContext,
        *,
        stock_code: Optional[str] = None,
        stock_name: Optional[str] = None,
        industry: Optional[str] = None,
        fundamental_context: Optional[Mapping[str, Any]] = None,
        business_profile: Any = None,
        prior_trend: Any = None,
        stock_as_of: Optional[str] = None,
        trend_as_of: Optional[str] = None,
        is_index_etf: bool = False,
        report_language: str = "zh",
    ) -> CrossAssetContext:
        """Build a fresh per-stock copy without mutating ``market_context``."""
        has_extra_stock_inputs = any(
            x is not None
            for x in (
                industry,
                stock_name,
                fundamental_context,
                business_profile,
                prior_trend,
                stock_as_of,
                trend_as_of,
            )
        ) or is_index_etf
        if stock_code is None and not has_extra_stock_inputs:
            return market_context

        links = resolve_stock_commodity_links(
            market_context,
            stock_code=stock_code,
            stock_name=stock_name,
            industry=industry,
            fundamental_context=fundamental_context,
            business_profile=business_profile,
            prior_trend=prior_trend,
            stock_as_of=stock_as_of,
            trend_as_of=trend_as_of,
            is_index_etf=is_index_etf,
            report_language=report_language,
        )
        return market_context.model_copy(
            update={
                "sector_links": list(links),
                "stock_linkage_evaluated": True,
            },
            deep=True,
        )

    def _cache_set_locked(self, key: CacheKey, context: CrossAssetContext) -> None:
        # Defense-in-depth: shared market cache NEVER stores stock-specific sector_links.
        if context.sector_links or context.stock_linkage_evaluated:
            context = context.model_copy(
                update={"sector_links": [], "stock_linkage_evaluated": False},
                deep=True,
            )
        now = time.time()
        expired = [
            cached_key
            for cached_key, (stored_at, _ctx) in self._cache.items()
            if (now - stored_at) > self._cache_ttl_seconds
        ]
        for cached_key in expired:
            self._cache.pop(cached_key, None)
        self._cache[key] = (now, context)
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)

    def _cache_get(self, key: CacheKey) -> Optional[CrossAssetContext]:
        with self._lock:
            return self._cache_get_locked(key)

    def _cache_set(self, key: CacheKey, context: CrossAssetContext) -> None:
        with self._lock:
            self._cache_set_locked(key, context)


_default_service: Optional[CrossAssetContextService] = None
_default_service_lock = threading.Lock()


def get_default_cross_asset_context_service() -> CrossAssetContextService:
    """Process-wide service singleton (one fetch per market-day-cutoff per process)."""

    global _default_service
    if _default_service is None:
        with _default_service_lock:
            if _default_service is None:
                _default_service = CrossAssetContextService()
    return _default_service
