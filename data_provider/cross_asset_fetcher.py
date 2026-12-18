# -*- coding: utf-8 -*-
"""Cross-asset market data reader for Issue #1910 & Issue #2823 (cross-asset-v1).

This is an INDEPENDENT reader: it is deliberately NOT registered into
``DataFetcherManager``'s daily-bar routing chain so it cannot pollute the
existing stock fetch routing / circuit-breaker semantics.

Provider scope:
- Core voting groups (indices/volatility/rates/fx): yfinance only across
  cn/hk/us/jp/kr/tw/au. ``_FETCH_ORDER`` runs these four groups FIRST so
  commodities can never starve core voting signals.
- Commodities (Issue #2823): international futures benchmarks (Copper, Gold,
  Silver, WTI Crude Oil) via yfinance explicitly dated COMEX/NYMEX contracts
  first, with continuous futures (``*=F``) strictly as a clearly labelled,
  price-only proxy fallback when a dated contract has no data. Commodities run
  in a residual-budget phase after core groups and NEVER participate in
  ``risk_appetite`` voting.
- Crypto remains deferred (empty dict, never fabricated).

Design rules:
- Every item carries ``source`` / ``as_of`` / ``stale`` / ``error``.
- Per-item ``try/except``: a single ticker failure never raises and never
  blocks sibling items; ``fetch_market_snapshot`` NEVER raises (except
  explicitly rejecting ambiguous naive ``cutoff_at`` inputs).
- An exhausted budget surfaces ``error="timeout"`` on pending items — it never
  silently drops a group.
"""

from __future__ import annotations

import inspect
import logging
import math
import re
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from data_provider.commodity_sessions import (
    DEFAULT_PUBLICATION_BUFFER,
    CommoditySession,
    exchange_timezone,
    resolve_visible_sessions,
    session_close_utc,
)
from src.schemas.cross_asset_context import (
    CROSS_ASSET_GROUPS,
    CrossAssetChangeWindow,
    CrossAssetItem,
    CrossAssetPriceBasis,
    CrossAssetSeriesType,
    now_utc,
)
from src.services.run_diagnostics import sanitize_diagnostic_text

logger = logging.getLogger(__name__)

SUPPORTED_MARKETS = frozenset({"cn", "hk", "us", "jp", "kr", "tw", "au"})

# Stale thresholds in natural days, per contract (W1-plan):
# - index/rates closing data: market trading day + 1 natural day
# - volatility(VIX) & commodities: ``CROSS_ASSET_CONTEXT_STALE_DAYS`` (48h default)
_INDEX_STALE_THRESHOLD_DAYS = 1

# Fetch priority order: core equity indices and volatility first, followed by
# rates and supplementary FX pairs so a slow or failing FX ticker or commodity
# request can never exhaust the snapshot budget before primary voting signals.
_FETCH_ORDER = ("indices", "volatility", "rates", "fx")

# CME/NYMEX futures delivery month codes (Jan..Dec).
_CME_MONTH_CODES = "FGHJKMNQUVXZ"
_CONTRACT_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_SHORT_CONTRACT_RE = re.compile(r"^([A-Z]{1,4})([FGHJKMNQUVXZ])(\d{2})(?:\.[A-Z]+)?$")

_COMMODITY_MIN_REQUEST_BUDGET_SECONDS = 0.1
_COMMODITY_MIN_FALLBACK_BUDGET_SECONDS = 0.2
_COMMODITY_EXECUTOR_MAX_WORKERS = 4
_COMMODITY_EXECUTOR_LOCK = threading.Lock()
_COMMODITY_EXECUTOR: Optional[ThreadPoolExecutor] = None
_COMMODITY_INFLIGHT_SLOTS = threading.BoundedSemaphore(_COMMODITY_EXECUTOR_MAX_WORKERS)

_RATE_LIMIT_MARKERS = ("429", "too many requests", "rate limit", "ratelimit")
_PERMISSION_MARKERS = (
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "permission",
    "entitlement",
    "access denied",
)
_SERVER_ERROR_MARKERS = (
    "status_code = 500",
    "status_code = 502",
    "status_code = 503",
    "http error 500",
    "http error 502",
    "http error 503",
    "internal server error",
    "bad gateway",
    "service unavailable",
)
_TIMEOUT_STATUS_MARKERS = ("status_code = 504", "http error 504", "gateway timeout")
_MISSING_DATA_CLASS_NAMES = frozenset(
    {"yftickermissingerror", "yfpricesmissingerror", "yftzmissingerror"}
)
_MISSING_DATA_MARKERS = (
    "no price data found",
    "possibly delisted",
    "no timezone found",
    "no data found",
    "symbol may be delisted",
)

_MARKET_TIMEZONES: Mapping[str, str] = {
    "cn": "Asia/Shanghai",
    "hk": "Asia/Hong_Kong",
    "us": "America/New_York",
    "jp": "Asia/Tokyo",
    "kr": "Asia/Seoul",
    "tw": "Asia/Taipei",
    "au": "Australia/Sydney",
}


@dataclass(frozen=True)
class CommoditySpec:
    """Static specification for one international commodity futures benchmark."""

    key: str
    name: str
    root: str
    exchange: str
    yahoo_suffix: str
    continuous_symbol: str
    delivery_months: Tuple[int, ...]
    currency: str
    quote_unit: str
    price_decimals: int


@dataclass(frozen=True)
class CommodityBar:
    """Normalized daily bar input for commodity window & comparability evaluation."""

    trade_date: date
    completed_at: datetime
    close: float
    contract_month: Optional[str] = None
    published_at: Optional[datetime] = None


# Copper first-class, extended under one identical contract to gold, silver, WTI.
_COMMODITY_SPECS: Tuple[CommoditySpec, ...] = (
    CommoditySpec(
        key="COPPER",
        name="COMEX铜期货",
        root="HG",
        exchange="COMEX",
        yahoo_suffix=".CMX",
        continuous_symbol="HG=F",
        delivery_months=(3, 5, 7, 9, 12),
        currency="USD",
        quote_unit="lb",
        price_decimals=4,
    ),
    CommoditySpec(
        key="GOLD",
        name="COMEX黄金期货",
        root="GC",
        exchange="COMEX",
        yahoo_suffix=".CMX",
        continuous_symbol="GC=F",
        delivery_months=(2, 4, 6, 8, 10, 12),
        currency="USD",
        quote_unit="troy_oz",
        price_decimals=2,
    ),
    CommoditySpec(
        key="SILVER",
        name="COMEX白银期货",
        root="SI",
        exchange="COMEX",
        yahoo_suffix=".CMX",
        continuous_symbol="SI=F",
        delivery_months=(3, 5, 7, 9, 12),
        currency="USD",
        quote_unit="troy_oz",
        price_decimals=3,
    ),
    CommoditySpec(
        key="CRUDE_OIL",
        name="NYMEX WTI原油期货",
        root="CL",
        exchange="NYMEX",
        yahoo_suffix=".NYM",
        continuous_symbol="CL=F",
        delivery_months=(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12),
        currency="USD",
        quote_unit="bbl",
        price_decimals=2,
    ),
)


def get_commodity_specs() -> Tuple[CommoditySpec, ...]:
    """Return the configured international commodity specs in stable priority order."""
    return _COMMODITY_SPECS


def resolve_dated_commodity_contract(
    spec: CommoditySpec,
    session_date: date,
) -> Tuple[str, str]:
    """Deterministically select ``(yahoo_symbol, contract_month)`` >= 2 months ahead.

    Uses standard CME month codes ``FGHJKMNQUVXZ``. This is a reproducible
    fixed-maturity benchmark policy (not a claim of front-month or highest
    open-interest dominance).
    """
    month_index = session_date.year * 12 + (session_date.month - 1) + 2
    while (month_index % 12) + 1 not in spec.delivery_months:
        month_index += 1
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    code = _CME_MONTH_CODES[month - 1]
    symbol = f"{spec.root}{code}{year % 100:02d}{spec.yahoo_suffix}"
    contract_month = f"{year:04d}-{month:02d}"
    return symbol, contract_month


def _get_commodity_executor() -> ThreadPoolExecutor:
    """Lazily initialize the process-wide bounded commodity worker pool."""
    global _COMMODITY_EXECUTOR
    if _COMMODITY_EXECUTOR is None:
        with _COMMODITY_EXECUTOR_LOCK:
            if _COMMODITY_EXECUTOR is None:
                _COMMODITY_EXECUTOR = ThreadPoolExecutor(
                    max_workers=_COMMODITY_EXECUTOR_MAX_WORKERS,
                    thread_name_prefix="cross-asset-commodity",
                )
    return _COMMODITY_EXECUTOR


# --- yfinance symbol tables -------------------------------------------------
_YF_INDEX_SYMBOLS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "cn": {
        "CHA50CFD": ("CHA50CFD", "富时中国A50期货"),
        "HSI": ("^HSI", "恒生指数"),
        "HSTECH": ("HSTECH.HK", "恒生科技指数"),
        "SPX": ("^GSPC", "标普500"),
    },
    "hk": {
        "HSI": ("^HSI", "恒生指数"),
        "HSTECH": ("HSTECH.HK", "恒生科技指数"),
        "HSCEI": ("^HSCE", "国企指数"),
    },
    "us": {
        "SPX": ("^GSPC", "标普500"),
        "IXIC": ("^IXIC", "纳斯达克指数"),
        "DJI": ("^DJI", "道琼斯指数"),
    },
    "jp": {
        "N225": ("^N225", "日经225"),
        "TOPX": ("^TOPX", "东证指数"),
        "SPX": ("^GSPC", "标普500"),
        "IXIC": ("^IXIC", "纳斯达克指数"),
    },
    "kr": {
        "KS11": ("^KS11", "KOSPI"),
        "KQ11": ("^KQ11", "KOSDAQ"),
        "SOX": ("^SOX", "费城半导体指数"),
        "SPX": ("^GSPC", "标普500"),
    },
    "tw": {
        "TWII": ("^TWII", "台湾加权指数"),
        "TWOII": ("^TWOII", "台湾柜买指数"),
        "SOX": ("^SOX", "费城半导体指数"),
        "IXIC": ("^IXIC", "纳斯达克指数"),
    },
    "au": {
        "AXJO": ("^AXJO", "S&P/ASX 200"),
        "AORD": ("^AORD", "All Ordinaries"),
        "SPX": ("^GSPC", "标普500"),
    },
}

_CN_YF_BEST_EFFORT_INDICES: Dict[str, Tuple[str, str]] = _YF_INDEX_SYMBOLS["cn"]

_YF_FX_SYMBOLS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "cn": {
        "USDCNY": ("CNY=X", "美元兑人民币"),
        "USDCNH": ("USDCNH=X", "美元兑离岸人民币"),
    },
    "hk": {
        "USDHKD": ("HKD=X", "美元兑港元"),
        "USDCNH": ("USDCNH=X", "美元兑离岸人民币"),
    },
    "us": {
        "DXY": ("DX-Y.NYB", "美元指数"),
        "EURUSD": ("EURUSD=X", "欧元兑美元"),
    },
    "jp": {
        "USDJPY": ("JPY=X", "美元兑日元"),
    },
    "kr": {
        "USDKRW": ("KRW=X", "美元兑韩元"),
    },
    "tw": {
        "USDTWD": ("TWD=X", "美元兑新台币"),
    },
    "au": {
        "AUDUSD": ("AUDUSD=X", "澳元兑美元"),
    },
}

_GLOBAL_SYMBOLS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "volatility": {"VIX": ("^VIX", "VIX恐慌指数")},
    "rates": {"US10Y": ("^TNX", "美债10年期收益率")},
    "commodities": {spec.key: (spec.continuous_symbol, spec.name) for spec in _COMMODITY_SPECS},
}


def get_configured_symbol_table(market: str, group: str) -> Dict[str, Tuple[str, str]]:
    """Return the configured ``{key: (yf_symbol, label)}`` map for a market/group."""

    normalized = str(market or "").strip().lower()
    if normalized not in SUPPORTED_MARKETS:
        normalized = "cn"
    if group == "indices":
        return dict(_YF_INDEX_SYMBOLS.get(normalized, {}))
    if group == "fx":
        return dict(_YF_FX_SYMBOLS.get(normalized, {}))
    return dict(_GLOBAL_SYMBOLS.get(group, {}))


_YF_MAX_SYMBOLS_PER_GROUP = 8


def _is_missing_scalar(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    # Guard pandas NaT / NA without importing pandas eagerly on default-off path.
    type_name = type(value).__name__
    if type_name in ("NaTType", "NAType"):
        return True
    return False


def _coerce_date_value(value) -> Optional[date]:
    if _is_missing_scalar(value):
        return None
    if isinstance(value, datetime):
        try:
            d = value.date()
        except Exception:
            return None
        return None if _is_missing_scalar(d) or type(d) is not date else d
    if type(value) is date:
        return value
    if isinstance(value, date):
        try:
            return date(value.year, value.month, value.day)
        except Exception:
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip()[:10]
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _coerce_utc_datetime(value: Any) -> Optional[datetime]:
    if _is_missing_scalar(value):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        try:
            return value.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        try:
            return parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return None
    return None


def _coerce_contract_month(
    value: Any,
    *,
    reference_year: Optional[int] = None,
    expected_root: Optional[str] = None,
) -> Optional[str]:
    if _is_missing_scalar(value):
        return None
    text = str(value).strip().upper()
    if not text:
        return None
    if _CONTRACT_MONTH_RE.match(text):
        return text
    match = _SHORT_CONTRACT_RE.match(text)
    if match:
        root, month_code, yy_str = match.groups()
        if expected_root and root != expected_root.strip().upper():
            return None
        month = _CME_MONTH_CODES.index(month_code) + 1
        yy = int(yy_str)
        century = ((reference_year or 2000) // 100) * 100
        year = century + yy
        if reference_year is not None and year < reference_year - 50:
            year += 100
        return f"{year:04d}-{month:02d}"
    return None


def _index_label_date(value) -> Any:
    """Unwrap a series index label to its ``.date()`` when it has one."""
    if _is_missing_scalar(value):
        return None
    date_attr = getattr(value, "date", None)
    if callable(date_attr):
        try:
            extracted = date_attr()
        except Exception:
            return None
        if _is_missing_scalar(extracted):
            return None
        if isinstance(extracted, (datetime, date)):
            return extracted
    return value


def _change_pct(last: float, prev: Optional[float]) -> Optional[float]:
    if prev is None or prev == 0:
        return None
    change = (last - prev) / prev * 100.0
    if not math.isfinite(change):
        return None
    return round(change, 2)


def _commodity_change_pct(last: float, prev: float) -> Optional[float]:
    """Compute a high-precision commodity return (6 decimals, preserving tiny moves & true 0.0)."""
    if prev <= 0 or last <= 0:
        return None
    change = (last - prev) / prev * 100.0
    if not math.isfinite(change):
        return None
    return round(change, 6)


def _filter_close_to_target(close, trade_date: date):
    """OR-COR-d20b0d9f: drop bars dated AFTER the analysis target date."""

    keep: list = []
    undated: list = []
    total = 0
    for pos, label in enumerate(close.index):
        total += 1
        row_date = _coerce_date_value(_index_label_date(label))
        if row_date is None:
            undated.append(pos)
        elif row_date <= trade_date:
            keep.append(pos)
    if keep:
        return close.iloc[keep]
    if undated and len(undated) == total:
        return close
    return None


def _default_cutoff_for_market(market: str, trade_date: date) -> datetime:
    """Conservative implicit cutoff: earlier of current UTC and end of ``trade_date`` in market TZ."""
    tz_name = _MARKET_TIMEZONES.get(market, "Asia/Shanghai")
    market_end = datetime.combine(
        trade_date, dt_time(23, 59, 59), tzinfo=ZoneInfo(tz_name)
    ).astimezone(timezone.utc)
    current = now_utc()
    return current if current <= market_end else market_end


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _collect_exception_diagnostics(exc: BaseException) -> Tuple[str, set[int]]:
    """Collect lower-cased message text and HTTP status codes across an exception chain."""
    parts: List[str] = []
    status_codes: set[int] = set()
    visited: set[int] = set()
    current: Optional[BaseException] = exc
    depth = 0
    while current is not None and id(current) not in visited and depth < 5:
        visited.add(id(current))
        parts.append(f"{type(current).__name__}: {current}".lower())
        for candidate in (
            getattr(current, "status_code", None),
            getattr(getattr(current, "response", None), "status_code", None),
        ):
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                status_codes.add(candidate)
        current = current.__cause__ or current.__context__
        depth += 1
    return " | ".join(parts), status_codes


def _is_missing_data_error(exc: BaseException) -> bool:
    """Detect confirmed yfinance missing-ticker / missing-price errors (never timeout/429/401/403/5xx).

    yfinance>=1.1 wraps HTTP 401/403/429/5xx chart responses inside
    ``YFPricesMissingError(..., '(Yahoo status_code = 403)')``, so non-missing
    failure classes MUST be excluded BEFORE matching exception class names.
    """
    msg, status_codes = _collect_exception_diagnostics(exc)
    if (
        CrossAssetFetcher._is_timeout_error(exc)
        or "timeout" in msg
        or "timed out" in msg
        or 504 in status_codes
        or any(m in msg for m in _TIMEOUT_STATUS_MARKERS)
    ):
        return False
    if 429 in status_codes or any(m in msg for m in _RATE_LIMIT_MARKERS):
        return False
    if (
        401 in status_codes
        or 403 in status_codes
        or any(m in msg for m in _PERMISSION_MARKERS)
    ):
        return False
    if (
        any(code in status_codes for code in (500, 502, 503))
        or any(m in msg for m in _SERVER_ERROR_MARKERS)
    ):
        return False
    cls_name = type(exc).__name__.lower()
    if cls_name in _MISSING_DATA_CLASS_NAMES:
        return True
    return any(marker in msg for marker in _MISSING_DATA_MARKERS)


def _extract_commodity_bars(
    history: Any,
    *,
    sessions_by_date: Optional[Mapping[date, CommoditySession]],
    exchange: str,
    cutoff_at_utc: datetime,
    default_contract_month: Optional[str],
    expected_root: Optional[str] = None,
) -> Tuple[Dict[date, CommodityBar], List[str]]:
    """Normalize a provider DataFrame into visible, deduplicated completed daily bars.

    Filtering runs BEFORE window evaluation:
    - When exchange sessions are known, only bars on sessions whose
      ``eligible_at <= cutoff_at_utc`` survive (excluding future, holiday, and
      unfinished intraday bars).
    - When exchange calendar is unavailable (``sessions_by_date is None``),
      ONLY bars carrying an independently valid ``published_at <= cutoff_at_utc``
      and ``bar_date <= cutoff_local_date`` survive — never unverified daily bars
      that could expose future prices!
    - Any row supplying a non-empty but malformed/naive ``published_at`` is
      rejected explicitly rather than treated as absent.
    - Conflicting duplicate bars for the same ``trade_date`` are dropped and
      flagged via ``conflicting_duplicate_bar`` limitation.
    """
    if history is None or getattr(history, "empty", True) or "Close" not in history:
        return {}, []

    columns = getattr(history, "columns", ())
    contract_col = (
        "contract_month"
        if "contract_month" in columns
        else ("Contract" if "Contract" in columns else None)
    )
    published_col = (
        "published_at"
        if "published_at" in columns
        else ("PublishedAt" if "PublishedAt" in columns else None)
    )

    try:
        cutoff_local_date = cutoff_at_utc.astimezone(exchange_timezone(exchange)).date()
    except Exception:
        cutoff_local_date = cutoff_at_utc.date()

    bars_by_date: Dict[date, CommodityBar] = {}
    conflicting_dates: set[date] = set()
    limitations: List[str] = []

    for idx_label, row in history.iterrows():
        bar_date = _coerce_date_value(_index_label_date(idx_label))
        if bar_date is None or bar_date > cutoff_local_date:
            continue

        # Validate publication timestamp if supplied (never ignore malformed/naive metadata).
        published_at: Optional[datetime] = None
        if published_col is not None:
            raw_pub = row.get(published_col)
            if not _is_missing_scalar(raw_pub) and str(raw_pub).strip():
                published_at = _coerce_utc_datetime(raw_pub)
                if published_at is None or published_at > cutoff_at_utc:
                    continue

        if sessions_by_date is not None:
            session = sessions_by_date.get(bar_date)
            if session is not None:
                if session.eligible_at > cutoff_at_utc:
                    continue
                completed_at = session.close_at
            else:
                # Defense-in-depth: never silently drop a completed weekday bar from
                # an exchange-calendar divergence and fabricate a multi-session jump
                # as a 1d return. Retain it only after regular close+buffer passes
                # cutoff_at_utc, and flag calendar_session_mismatch so spanning
                # windows degrade explicitly to calendar_unknown.
                if bar_date.weekday() >= 5:
                    continue
                try:
                    fallback_close = session_close_utc(exchange, bar_date)
                except Exception:
                    continue
                if fallback_close + DEFAULT_PUBLICATION_BUFFER > cutoff_at_utc:
                    continue
                completed_at = published_at or fallback_close
                if "calendar_session_mismatch" not in limitations:
                    limitations.append("calendar_session_mismatch")
        else:
            # Calendar unavailable: require verified published_at <= cutoff_at_utc.
            if published_at is None:
                continue
            completed_at = published_at

        close_val = _finite_float(row.get("Close"))
        if close_val is None:
            continue

        row_contract = (
            _coerce_contract_month(
                row.get(contract_col),
                reference_year=bar_date.year,
                expected_root=expected_root,
            )
            if contract_col is not None
            else default_contract_month
        )

        candidate = CommodityBar(
            trade_date=bar_date,
            completed_at=completed_at,
            close=close_val,
            contract_month=row_contract,
            published_at=published_at,
        )

        if bar_date in conflicting_dates:
            continue
        existing = bars_by_date.get(bar_date)
        if existing is not None:
            if existing.close == candidate.close and existing.contract_month == candidate.contract_month:
                continue
            bars_by_date.pop(bar_date, None)
            conflicting_dates.add(bar_date)
            if "conflicting_duplicate_bar" not in limitations:
                limitations.append("conflicting_duplicate_bar")
            continue

        bars_by_date[bar_date] = candidate

    return bars_by_date, limitations


def evaluate_commodity_bars(
    spec: CommoditySpec,
    *,
    symbol: str,
    series_type: CrossAssetSeriesType,
    contract_month: Optional[str],
    is_proxy: bool,
    proxy_reason: Optional[str],
    source: str,
    trade_date: date,
    cutoff_at_utc: datetime,
    stale_days: int,
    visible_sessions: Optional[Sequence[CommoditySession]],
    calendar_known: bool,
    bars_by_date: Mapping[date, CommodityBar],
    extra_limitations: Sequence[str] = (),
    price_basis: CrossAssetPriceBasis = "close",
) -> CrossAssetItem:
    """Pure commodity comparability and 1d/5d window evaluation engine.

    - Never exposes unverified future prices when the calendar is unavailable.
    - Anchors 1d/5d windows to the latest eligible exchange session: if the
      latest eligible session is missing, preserves the older price with
      ``missing_latest_session`` and suspends returns rather than presenting
      yesterday's return as the latest window.
    - Evaluates 1d (2 consecutive sessions) and 5d (6 consecutive sessions)
      independently so a rollover 3 sessions ago keeps 1d comparable while
      suspending 5d.
    """
    base_meta: Dict[str, Any] = {
        "name": spec.name,
        "source": source,
        "symbol": symbol,
        "exchange": spec.exchange,
        "series_type": series_type,
        "contract_month": contract_month if series_type != "continuous" else None,
        "currency": spec.currency,
        "quote_unit": spec.quote_unit,
        "price_basis": price_basis,
        "is_proxy": is_proxy,
        "proxy_reason": proxy_reason,
    }

    limitations: List[str] = list(dict.fromkeys(extra_limitations))

    # Calendar unknown without verified-publication bars -> unavailable error (zero lookahead!).
    if not calendar_known or visible_sessions is None:
        verified_bars = {
            d: bar
            for d, bar in bars_by_date.items()
            if bar.published_at is not None and bar.published_at <= cutoff_at_utc
        }
        if not verified_bars:
            if "calendar_unknown" not in limitations:
                limitations.append("calendar_unknown")
            return CrossAssetItem(
                status="error",
                error="calendar_unknown",
                as_of=None,
                as_of_timestamp=None,
                stale=False,
                limitations=limitations,
                **base_meta,
            )

        ordered_verified = sorted(verified_bars)
        latest_date = ordered_verified[-1]
        latest_bar = verified_bars[latest_date]
        latest_iso = latest_date.isoformat()
        try:
            ref_date = cutoff_at_utc.astimezone(exchange_timezone(spec.exchange)).date()
        except Exception:
            ref_date = trade_date
        age_days = (ref_date - latest_date).days
        is_stale = age_days < 0 or age_days > max(0, int(stale_days))
        if "calendar_unknown" not in limitations:
            limitations.append("calendar_unknown")
        if is_stale and "stale_data" not in limitations:
            limitations.append("stale_data")
        unknown_win = CrossAssetChangeWindow(end=latest_iso, state="calendar_unknown")
        return CrossAssetItem(
            status="ok",
            value=latest_bar.close,
            change_pct=None,
            change_5d_pct=None,
            as_of=latest_iso,
            as_of_timestamp=latest_bar.published_at,
            timestamp_basis="provider",
            stale=is_stale,
            window_1d=unknown_win,
            window_5d=unknown_win,
            limitations=limitations,
            **base_meta,
        )

    if not bars_by_date:
        return CrossAssetItem(
            status="not_supported",
            error="no_data",
            limitations=limitations,
            **base_meta,
        )

    ordered_bar_dates = sorted(bars_by_date)
    latest_date = ordered_bar_dates[-1]
    latest_bar = bars_by_date[latest_date]
    latest_iso = latest_date.isoformat()

    if latest_bar.published_at is None:
        if "provider_publication_time_unverified" not in limitations:
            limitations.append("provider_publication_time_unverified")

    ordered_sessions = sorted(visible_sessions, key=lambda s: s.trade_date)
    session_dates = [s.trade_date for s in ordered_sessions]
    session_by_date = {s.trade_date: s for s in ordered_sessions}
    latest_expected_date = session_dates[-1] if session_dates else trade_date

    missing_latest_session = bool(session_dates and latest_date < latest_expected_date)
    if missing_latest_session and "missing_latest_session" not in limitations:
        limitations.append("missing_latest_session")

    age_days = (latest_expected_date - latest_date).days
    is_stale = age_days < 0 or age_days > max(0, int(stale_days))

    timestamp_basis = "provider" if latest_bar.published_at is not None else "scheduled_close"
    as_of_ts = (
        latest_bar.published_at
        if latest_bar.published_at is not None
        else (session_by_date[latest_date].close_at if latest_date in session_by_date else latest_bar.completed_at)
    )

    effective_contract_month = (
        None
        if series_type == "continuous"
        else (latest_bar.contract_month or contract_month)
    )
    base_meta["contract_month"] = effective_contract_month

    if series_type == "continuous":
        if "continuous_roll_unknown" not in limitations:
            limitations.append("continuous_roll_unknown")
        if is_stale and "stale_data" not in limitations:
            limitations.append("stale_data")
        cont_win = CrossAssetChangeWindow(
            end=latest_iso,
            state="stale" if is_stale else "continuous_roll_unknown",
            rollover_detected=None,
        )
        return CrossAssetItem(
            status="ok",
            value=latest_bar.close,
            change_pct=None,
            change_5d_pct=None,
            as_of=latest_iso,
            as_of_timestamp=as_of_ts,
            timestamp_basis=timestamp_basis,
            stale=is_stale,
            window_1d=cont_win,
            window_5d=cont_win,
            limitations=limitations,
            **base_meta,
        )

    if is_stale:
        if "stale_data" not in limitations:
            limitations.append("stale_data")
        stale_win = CrossAssetChangeWindow(
            end=latest_iso,
            state="stale",
            end_contract_month=latest_bar.contract_month,
        )
        return CrossAssetItem(
            status="ok",
            value=latest_bar.close,
            change_pct=None,
            change_5d_pct=None,
            as_of=latest_iso,
            as_of_timestamp=as_of_ts,
            timestamp_basis=timestamp_basis,
            stale=True,
            window_1d=stale_win,
            window_5d=stale_win,
            limitations=limitations,
            **base_meta,
        )

    # Anchor windows strictly to the latest eligible exchange session: when that
    # session is missing, preserve the older price and suspend directional returns.
    if missing_latest_session:
        missing_win = CrossAssetChangeWindow(
            end=latest_iso,
            state="missing_session",
            end_contract_month=latest_bar.contract_month,
        )
        return CrossAssetItem(
            status="ok",
            value=latest_bar.close,
            change_pct=None,
            change_5d_pct=None,
            as_of=latest_iso,
            as_of_timestamp=as_of_ts,
            timestamp_basis=timestamp_basis,
            stale=False,
            window_1d=missing_win,
            window_5d=missing_win,
            limitations=limitations,
            **base_meta,
        )

    def _evaluate_window(steps: int) -> Tuple[CrossAssetChangeWindow, Optional[float]]:
        if latest_date not in session_by_date:
            return (
                CrossAssetChangeWindow(
                    end=latest_iso,
                    state="calendar_unknown",
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )
        end_idx = session_dates.index(latest_date)
        start_idx = end_idx - steps
        if start_idx < 0:
            return (
                CrossAssetChangeWindow(
                    end=latest_iso,
                    state="insufficient_history",
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        required_dates = session_dates[start_idx : end_idx + 1]
        expected_start_date = required_dates[0]
        earliest_bar_date = ordered_bar_dates[0]

        if earliest_bar_date > expected_start_date:
            return (
                CrossAssetChangeWindow(
                    end=latest_iso,
                    state="insufficient_history",
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        required_set = set(required_dates)
        if any(
            expected_start_date < bar_d < latest_date and bar_d not in required_set
            for bar_d in ordered_bar_dates
        ):
            return (
                CrossAssetChangeWindow(
                    end=latest_iso,
                    state="calendar_unknown",
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        missing = [d for d in required_dates if d not in bars_by_date]
        if missing:
            present_start = expected_start_date.isoformat() if expected_start_date in bars_by_date else None
            return (
                CrossAssetChangeWindow(
                    start=present_start,
                    end=latest_iso,
                    state="missing_session",
                    start_contract_month=(
                        bars_by_date[expected_start_date].contract_month
                        if expected_start_date in bars_by_date
                        else None
                    ),
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        window_bars = [bars_by_date[d] for d in required_dates]
        start_bar = window_bars[0]
        start_iso = start_bar.trade_date.isoformat()
        contracts = [bar.contract_month for bar in window_bars]

        if any(c is None for c in contracts):
            return (
                CrossAssetChangeWindow(
                    start=start_iso,
                    end=latest_iso,
                    state="contract_unknown",
                    rollover_detected=None,
                    start_contract_month=start_bar.contract_month,
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        # Inspect EVERY adjacent pair to detect A -> B -> A mid-window switches.
        if any(contracts[i] != contracts[i + 1] for i in range(len(contracts) - 1)):
            return (
                CrossAssetChangeWindow(
                    start=start_iso,
                    end=latest_iso,
                    state="rollover",
                    rollover_detected=True,
                    start_contract_month=start_bar.contract_month,
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        if start_bar.close <= 0 or latest_bar.close <= 0:
            return (
                CrossAssetChangeWindow(
                    start=start_iso,
                    end=latest_iso,
                    state="invalid_baseline",
                    rollover_detected=False,
                    start_contract_month=start_bar.contract_month,
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        pct = _commodity_change_pct(latest_bar.close, start_bar.close)
        if pct is None:
            return (
                CrossAssetChangeWindow(
                    start=start_iso,
                    end=latest_iso,
                    state="non_finite_value",
                    rollover_detected=False,
                    start_contract_month=start_bar.contract_month,
                    end_contract_month=latest_bar.contract_month,
                ),
                None,
            )

        return (
            CrossAssetChangeWindow(
                start=start_iso,
                end=latest_iso,
                state="comparable",
                rollover_detected=False,
                start_contract_month=start_bar.contract_month,
                end_contract_month=latest_bar.contract_month,
            ),
            pct,
        )

    win_1d, pct_1d = _evaluate_window(1)
    win_5d, pct_5d = _evaluate_window(5)

    for label, win in (("1d", win_1d), ("5d", win_5d)):
        if win.state != "comparable":
            code = f"{label}:{win.state}"
            if code not in limitations:
                limitations.append(code)

    return CrossAssetItem(
        status="ok",
        value=latest_bar.close,
        change_pct=pct_1d,
        change_5d_pct=pct_5d,
        as_of=latest_iso,
        as_of_timestamp=as_of_ts,
        timestamp_basis=timestamp_basis,
        stale=False,
        window_1d=win_1d,
        window_5d=win_5d,
        limitations=limitations,
        **base_meta,
    )


class CrossAssetFetcher:
    """Never-raising cross-asset snapshot reader with a cooperative budget."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 8.0,
        stale_days: int = 2,
    ) -> None:
        try:
            self._timeout_seconds = max(1.0, float(timeout_seconds))
        except (TypeError, ValueError):
            self._timeout_seconds = 8.0
        try:
            self._stale_days = max(0, int(stale_days))
        except (TypeError, ValueError):
            self._stale_days = 2

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def fetch_market_snapshot(
        self,
        market: str,
        trade_date: date,
        *,
        cutoff_at: Optional[datetime] = None,
    ) -> Dict[str, Dict[str, CrossAssetItem]]:
        """Return {group: {key: CrossAssetItem}} for one market/day.

        Core voting groups (``indices``, ``volatility``, ``rates``, ``fx``) run
        first; ``commodities`` executes strictly within remaining budget using
        ``cutoff_at`` (raising ``ValueError`` if an explicit naive ``cutoff_at``
        is supplied). ``crypto`` stays deferred as an empty dict.
        """

        normalized = str(market or "").strip().lower()
        if normalized not in SUPPORTED_MARKETS:
            normalized = "cn"
        if isinstance(trade_date, datetime):
            trade_date = trade_date.date()
        elif not isinstance(trade_date, date):
            trade_date = date.today()

        if cutoff_at is not None:
            if not isinstance(cutoff_at, datetime) or cutoff_at.tzinfo is None or cutoff_at.utcoffset() is None:
                raise ValueError("cutoff_at must be timezone-aware")
            try:
                effective_cutoff = cutoff_at.astimezone(timezone.utc)
            except (ValueError, OverflowError) as exc:
                raise ValueError("cutoff_at timestamp out of representable range") from exc
        else:
            effective_cutoff = _default_cutoff_for_market(normalized, trade_date)

        deadline = time.monotonic() + self._timeout_seconds

        snapshot: Dict[str, Dict[str, CrossAssetItem]] = {
            group: {} for group in CROSS_ASSET_GROUPS
        }
        for group in _FETCH_ORDER:
            if self._budget_exceeded(deadline):
                snapshot[group] = self._timeout_group_items(normalized, group, trade_date)
                continue
            try:
                snapshot[group] = self._fetch_group(normalized, group, trade_date, deadline)
            except Exception as exc:  # defensive: group-level backstop
                logger.warning("[CrossAssetFetcher] %s group fetch error: %s", group, exc)
                snapshot[group] = {
                    "_group": self._error_item(
                        name=group,
                        error=f"{type(exc).__name__}: {exc}",
                        trade_date=trade_date,
                    )
                }

        # Residual-budget commodity phase: NEVER steals budget from core groups.
        try:
            snapshot["commodities"] = self._fetch_commodities(
                trade_date,
                cutoff_at_utc=effective_cutoff,
                deadline=deadline,
            )
        except Exception as exc:  # defensive: commodity phase backstop
            logger.warning(
                "[CrossAssetFetcher] commodities phase error: %s",
                sanitize_diagnostic_text(f"{type(exc).__name__}: {exc}"),
            )
            snapshot["commodities"] = {
                spec.key: self._commodity_error_item(
                    spec,
                    symbol=spec.continuous_symbol,
                    series_type="continuous",
                    contract_month=None,
                    is_proxy=True,
                    error="provider_error",
                )
                for spec in _COMMODITY_SPECS
            }
        return snapshot

    # ------------------------------------------------------------------
    # Group dispatch
    # ------------------------------------------------------------------
    def _fetch_group(
        self,
        market: str,
        group: str,
        trade_date: date,
        deadline: float,
    ) -> Dict[str, CrossAssetItem]:
        if group == "indices":
            return self._fetch_indices(market, trade_date, deadline)
        if group == "fx":
            return self._fetch_fx(market, trade_date, deadline)
        if group in ("volatility", "rates"):
            return self._fetch_symbol_group(market, group, trade_date, deadline)
        return {}

    def _fetch_indices(
        self, market: str, trade_date: date, deadline: float
    ) -> Dict[str, CrossAssetItem]:
        table = get_configured_symbol_table(market, "indices")
        return self._fetch_symbol_table(
            table,
            trade_date,
            stale_days=_INDEX_STALE_THRESHOLD_DAYS,
            source="yfinance",
            deadline=deadline,
        )

    def _fetch_fx(
        self, market: str, trade_date: date, deadline: float
    ) -> Dict[str, CrossAssetItem]:
        table = get_configured_symbol_table(market, "fx")
        return self._fetch_symbol_table(
            table,
            trade_date,
            stale_days=self._stale_days,
            source="yfinance",
            deadline=deadline,
        )

    def _fetch_symbol_group(
        self,
        market: str,
        group: str,
        trade_date: date,
        deadline: float,
    ) -> Dict[str, CrossAssetItem]:
        table = _GLOBAL_SYMBOLS.get(group, {})
        stale_days = _INDEX_STALE_THRESHOLD_DAYS if group == "rates" else self._stale_days
        return self._fetch_symbol_table(
            table,
            trade_date,
            stale_days=stale_days,
            source="yfinance",
            deadline=deadline,
        )

    def _fetch_symbol_table(
        self,
        table: Dict[str, Tuple[str, str]],
        trade_date: date,
        *,
        stale_days: int,
        source: str,
        deadline: float,
    ) -> Dict[str, CrossAssetItem]:
        items: Dict[str, CrossAssetItem] = {}
        for key, (symbol, name) in list(table.items())[:_YF_MAX_SYMBOLS_PER_GROUP]:
            items[key] = self._safe_yf_item(
                key=key,
                name=name,
                symbol=symbol,
                trade_date=trade_date,
                stale_days=stale_days,
                source=source,
                deadline=deadline,
            )
        return items

    # ------------------------------------------------------------------
    # Commodity residual-budget phase (Issue #2823)
    # ------------------------------------------------------------------
    def _resolve_commodity_sessions(
        self,
        exchange: str,
        *,
        trade_date: date,
        cutoff_at_utc: datetime,
    ) -> Tuple[Optional[Tuple[CommoditySession, ...]], bool]:
        # Resolve commodity sessions from cutoff_at_utc in the commodity
        # exchange's own timezone so domestic stock holidays never freeze
        # international commodity history.
        return resolve_visible_sessions(
            exchange,
            cutoff_at=cutoff_at_utc,
            publication_buffer=DEFAULT_PUBLICATION_BUFFER,
        )

    def _submit_commodity_fetch(
        self,
        executor: ThreadPoolExecutor,
        symbol: str,
        start_date: date,
        end_date: date,
        deadline: float,
        *,
        slot_timeout: float = 0.05,
        min_request_budget: float = _COMMODITY_MIN_REQUEST_BUDGET_SECONDS,
    ) -> Optional[Future[Tuple[Any, Optional[BaseException]]]]:
        """Submit one commodity fetch only when a bounded worker slot is free within deadline."""
        rem = self._budget_remaining(deadline)
        if rem < min_request_budget:
            return None
        wait_cap = max(0.0, min(slot_timeout, rem - min_request_budget))
        if wait_cap <= 0.0:
            acquired = _COMMODITY_INFLIGHT_SLOTS.acquire(blocking=False)
        else:
            acquired = _COMMODITY_INFLIGHT_SLOTS.acquire(timeout=wait_cap)
        if not acquired:
            return None

        def _guarded_call() -> Tuple[Any, Optional[BaseException]]:
            try:
                now_rem = self._budget_remaining(deadline)
                if now_rem < _COMMODITY_MIN_REQUEST_BUDGET_SECONDS:
                    return None, TimeoutError("commodity deadline exceeded before fetch")
                item_timeout = self._per_item_timeout(now_rem)
                return self._call_commodity_history(symbol, start_date, end_date, item_timeout)
            finally:
                _COMMODITY_INFLIGHT_SLOTS.release()

        try:
            return executor.submit(_guarded_call)
        except Exception:
            _COMMODITY_INFLIGHT_SLOTS.release()
            raise

    def _fetch_commodities(
        self,
        trade_date: date,
        *,
        cutoff_at_utc: datetime,
        deadline: float,
    ) -> Dict[str, CrossAssetItem]:
        """Fetch Copper, Gold, Silver, WTI strictly within remaining snapshot budget.

        Uses one unified deadline-aware loop with a submission queue so cross-market
        contention on the global 4-slot semaphore waits cleanly up to the remaining
        snapshot budget instead of prematurely timing out after 50ms, and an empty
        dated contract schedules its continuous fallback immediately.
        """
        # Budget check FIRST — exhausted budgets pay zero exchange-calendar load cost!
        if self._budget_remaining(deadline) < _COMMODITY_MIN_REQUEST_BUDGET_SECONDS:
            fallback_ref = cutoff_at_utc.date()
            return {
                spec.key: self._commodity_timeout_item(
                    spec,
                    symbol=resolve_dated_commodity_contract(spec, fallback_ref)[0],
                    series_type="contract",
                    contract_month=resolve_dated_commodity_contract(spec, fallback_ref)[1],
                    is_proxy=False,
                )
                for spec in _COMMODITY_SPECS
            }

        exchange_sessions: Dict[str, Tuple[Optional[Tuple[CommoditySession, ...]], bool]] = {}
        for spec in _COMMODITY_SPECS:
            if spec.exchange not in exchange_sessions:
                exchange_sessions[spec.exchange] = self._resolve_commodity_sessions(
                    spec.exchange,
                    trade_date=trade_date,
                    cutoff_at_utc=cutoff_at_utc,
                )

        planned: Dict[str, Tuple[CommoditySpec, str, str, date, date, Optional[Tuple[CommoditySession, ...]], bool]] = {}
        for spec in _COMMODITY_SPECS:
            sessions, calendar_known = exchange_sessions[spec.exchange]
            try:
                exchange_cutoff_date = cutoff_at_utc.astimezone(exchange_timezone(spec.exchange)).date()
            except Exception:
                exchange_cutoff_date = cutoff_at_utc.date()
            ref_date = sessions[-1].trade_date if (calendar_known and sessions) else exchange_cutoff_date
            dated_symbol, contract_month = resolve_dated_commodity_contract(spec, ref_date)
            planned[spec.key] = (
                spec,
                dated_symbol,
                contract_month,
                ref_date,
                exchange_cutoff_date,
                sessions,
                calendar_known,
            )

        executor = _get_commodity_executor()
        results: Dict[str, CrossAssetItem] = {}
        # future -> (key, phase: "primary" | "fallback")
        inflight: Dict[Future[Tuple[Any, Optional[BaseException]]], Tuple[str, str]] = {}
        pending: set[Future[Tuple[Any, Optional[BaseException]]]] = set()
        # Queue of (key, phase, symbol, start_date, end_date) awaiting a global slot.
        pending_to_submit: deque[Tuple[str, str, str, date, date]] = deque(
            (key, "primary", dated_symbol, ref_date - timedelta(days=30), exchange_cutoff_date)
            for key, (_spec, dated_symbol, _cm, ref_date, exchange_cutoff_date, _sess, _known) in planned.items()
        )

        # Unified deadline-aware submission + completion loop.
        while pending or pending_to_submit:
            # Drain as many queued fetches as free slots and remaining budget allow.
            budget_exhausted_for_queue = False
            while pending_to_submit:
                key, phase, symbol, start_d, end_d = pending_to_submit[0]
                min_req = (
                    _COMMODITY_MIN_FALLBACK_BUDGET_SECONDS
                    if phase == "fallback"
                    else _COMMODITY_MIN_REQUEST_BUDGET_SECONDS
                )
                rem = self._budget_remaining(deadline)
                if rem < min_req:
                    budget_exhausted_for_queue = True
                    break
                # When nothing is inflight locally, wait up to 50ms per poll on the
                # global semaphore (wakes immediately on release) across the full budget.
                slot_wait = 0.0 if pending else min(0.05, max(0.0, rem - min_req))
                fut = self._submit_commodity_fetch(
                    executor,
                    symbol,
                    start_d,
                    end_d,
                    deadline,
                    slot_timeout=slot_wait,
                    min_request_budget=min_req,
                )
                if fut is None:
                    break
                pending_to_submit.popleft()
                inflight[fut] = (key, phase)
                pending.add(fut)

            if not pending:
                if budget_exhausted_for_queue or self._budget_remaining(deadline) < _COMMODITY_MIN_REQUEST_BUDGET_SECONDS:
                    break
                continue

            rem = self._budget_remaining(deadline)
            if rem <= 0:
                break
            wait_timeout = min(rem, 0.05) if (pending_to_submit and not budget_exhausted_for_queue) else rem
            done, pending = wait(pending, timeout=wait_timeout, return_when=FIRST_COMPLETED)
            if not done:
                if self._budget_remaining(deadline) <= 0:
                    break
                continue
            for fut in done:
                key, phase = inflight.pop(fut)
                spec, dated_symbol, contract_month, ref_date, exchange_cutoff_date, sessions, calendar_known = planned[key]
                is_fallback = phase == "fallback"
                active_symbol = spec.continuous_symbol if is_fallback else dated_symbol
                active_series: CrossAssetSeriesType = "continuous" if is_fallback else "contract"
                active_cm = None if is_fallback else contract_month
                active_proxy = is_fallback
                active_proxy_reason = "dated_contract_unavailable" if is_fallback else None

                try:
                    history, exc = fut.result()
                except Exception as inner_exc:
                    history, exc = None, inner_exc

                if exc is not None:
                    if _is_missing_data_error(exc):
                        if not is_fallback:
                            self._schedule_or_finalize_fallback(
                                key=key,
                                spec=spec,
                                dated_symbol=dated_symbol,
                                contract_month=contract_month,
                                ref_date=ref_date,
                                exchange_cutoff_date=exchange_cutoff_date,
                                deadline=deadline,
                                pending_to_submit=pending_to_submit,
                                results=results,
                            )
                        else:
                            results[key] = self._commodity_no_data_item(
                                spec,
                                symbol=active_symbol,
                                series_type=active_series,
                                contract_month=active_cm,
                                is_proxy=active_proxy,
                                proxy_reason=active_proxy_reason,
                            )
                        continue

                    err_code = self._classify_commodity_error(exc, deadline, symbol=active_symbol)
                    results[key] = self._commodity_error_item(
                        spec,
                        symbol=active_symbol,
                        series_type=active_series,
                        contract_month=active_cm,
                        is_proxy=active_proxy,
                        proxy_reason=active_proxy_reason,
                        error=err_code,
                    )
                    continue

                # Per-item exception isolation across normalization + evaluation.
                try:
                    sessions_by_date = (
                        {s.trade_date: s for s in sessions}
                        if (calendar_known and sessions is not None)
                        else None
                    )
                    bars_by_date, bar_limitations = _extract_commodity_bars(
                        history,
                        sessions_by_date=sessions_by_date,
                        exchange=spec.exchange,
                        cutoff_at_utc=cutoff_at_utc,
                        default_contract_month=active_cm,
                        expected_root=None if is_fallback else spec.root,
                    )
                    if not bars_by_date:
                        if not calendar_known:
                            results[key] = evaluate_commodity_bars(
                                spec,
                                symbol=active_symbol,
                                series_type=active_series,
                                contract_month=active_cm,
                                is_proxy=active_proxy,
                                proxy_reason=active_proxy_reason,
                                source="yfinance",
                                trade_date=exchange_cutoff_date,
                                cutoff_at_utc=cutoff_at_utc,
                                stale_days=self._stale_days,
                                visible_sessions=sessions,
                                calendar_known=False,
                                bars_by_date={},
                                extra_limitations=bar_limitations,
                            )
                        elif not is_fallback:
                            self._schedule_or_finalize_fallback(
                                key=key,
                                spec=spec,
                                dated_symbol=dated_symbol,
                                contract_month=contract_month,
                                ref_date=ref_date,
                                exchange_cutoff_date=exchange_cutoff_date,
                                deadline=deadline,
                                pending_to_submit=pending_to_submit,
                                results=results,
                            )
                        else:
                            results[key] = self._commodity_no_data_item(
                                spec,
                                symbol=active_symbol,
                                series_type=active_series,
                                contract_month=active_cm,
                                is_proxy=active_proxy,
                                proxy_reason=active_proxy_reason,
                            )
                        continue

                    results[key] = evaluate_commodity_bars(
                        spec,
                        symbol=active_symbol,
                        series_type=active_series,
                        contract_month=active_cm,
                        is_proxy=active_proxy,
                        proxy_reason=active_proxy_reason,
                        source="yfinance",
                        trade_date=exchange_cutoff_date,
                        cutoff_at_utc=cutoff_at_utc,
                        stale_days=self._stale_days,
                        visible_sessions=sessions,
                        calendar_known=calendar_known,
                        bars_by_date=bars_by_date,
                        extra_limitations=bar_limitations,
                    )
                except Exception as eval_exc:  # isolate malformed DataFrame to single commodity
                    logger.warning(
                        "[CrossAssetFetcher] commodity %s (%s) evaluation error: %s",
                        key,
                        active_symbol,
                        sanitize_diagnostic_text(f"{type(eval_exc).__name__}: {eval_exc}"),
                    )
                    results[key] = self._commodity_error_item(
                        spec,
                        symbol=active_symbol,
                        series_type=active_series,
                        contract_month=active_cm,
                        is_proxy=active_proxy,
                        proxy_reason=active_proxy_reason,
                        error="provider_error",
                    )

        # Any future still running past deadline -> timeout (discard late completions).
        for fut in pending:
            key, phase = inflight.pop(fut)
            spec, dated_symbol, contract_month, _ref, _ex_d, _sess, _known = planned[key]
            fut.cancel()
            is_fb = phase == "fallback"
            results[key] = self._commodity_timeout_item(
                spec,
                symbol=spec.continuous_symbol if is_fb else dated_symbol,
                series_type="continuous" if is_fb else "contract",
                contract_month=None if is_fb else contract_month,
                is_proxy=is_fb,
                proxy_reason="dated_contract_unavailable" if is_fb else None,
            )

        # Any queued item unsubmitted when budget ran out.
        while pending_to_submit:
            key, phase, _symbol, _start_d, _end_d = pending_to_submit.popleft()
            if key in results:
                continue
            spec, dated_symbol, contract_month, _ref, _ex_d, _sess, _known = planned[key]
            if phase == "fallback":
                results[key] = self._commodity_no_data_item(
                    spec,
                    symbol=dated_symbol,
                    series_type="contract",
                    contract_month=contract_month,
                    is_proxy=False,
                )
            else:
                results[key] = self._commodity_timeout_item(
                    spec,
                    symbol=dated_symbol,
                    series_type="contract",
                    contract_month=contract_month,
                    is_proxy=False,
                )

        ordered: Dict[str, CrossAssetItem] = {}
        for spec in _COMMODITY_SPECS:
            if spec.key in results:
                ordered[spec.key] = results[spec.key]
        return ordered

    def _schedule_or_finalize_fallback(
        self,
        *,
        key: str,
        spec: CommoditySpec,
        dated_symbol: str,
        contract_month: str,
        ref_date: date,
        exchange_cutoff_date: date,
        deadline: float,
        pending_to_submit: deque[Tuple[str, str, str, date, date]],
        results: Dict[str, CrossAssetItem],
    ) -> None:
        rem = self._budget_remaining(deadline)
        if rem >= _COMMODITY_MIN_FALLBACK_BUDGET_SECONDS:
            pending_to_submit.append(
                (
                    key,
                    "fallback",
                    spec.continuous_symbol,
                    ref_date - timedelta(days=30),
                    exchange_cutoff_date,
                )
            )
            return
        # Unattempted fallback stays attributed to the dated contract (never claims continuous proxy).
        results[key] = self._commodity_no_data_item(
            spec,
            symbol=dated_symbol,
            series_type="contract",
            contract_month=contract_month,
            is_proxy=False,
        )

    def _call_commodity_history(
        self,
        symbol: str,
        start_date: date,
        end_date: date,
        timeout: float,
    ) -> Tuple[Any, Optional[BaseException]]:
        try:
            fn = self._fetch_yf_commodity_history
            if _supports_kwarg(fn, "timeout"):
                data = fn(symbol, start=start_date, end=end_date, timeout=timeout)
            else:
                data = fn(symbol, start=start_date, end=end_date)
            return data, None
        except Exception as exc:  # noqa: BLE001 - classified by caller
            return None, exc

    @staticmethod
    def _fetch_yf_commodity_history(
        symbol: str,
        *,
        start: date,
        end: date,
        timeout: Optional[float] = None,
    ) -> Any:
        """Fetch raw unadjusted daily OHLCV history for one futures symbol via yfinance."""
        import yfinance as yf  # noqa: PLC0415 - lazy import keeps default-off clean

        ticker = yf.Ticker(symbol)
        history_fn = ticker.history
        kwargs: Dict[str, Any] = {
            "start": start.isoformat(),
            "end": (end + timedelta(days=1)).isoformat(),
            "interval": "1d",
            "auto_adjust": False,
        }
        if _supports_kwarg(history_fn, "back_adjust"):
            kwargs["back_adjust"] = False
        if _supports_kwarg(history_fn, "actions"):
            kwargs["actions"] = False
        if timeout is not None and _supports_kwarg(history_fn, "timeout"):
            kwargs["timeout"] = max(0.1, float(timeout))
        if _supports_kwarg(history_fn, "raise_errors"):
            kwargs["raise_errors"] = True

        return history_fn(**kwargs)

    def _classify_commodity_error(
        self,
        exc: BaseException,
        deadline: float,
        *,
        symbol: str = "",
    ) -> str:
        """Map provider exceptions to controlled error codes; log details separately."""
        msg, status_codes = _collect_exception_diagnostics(exc)
        if (
            self._is_timeout_error(exc)
            or self._budget_exceeded(deadline)
            or 504 in status_codes
            or any(m in msg for m in _TIMEOUT_STATUS_MARKERS)
        ):
            return "timeout"
        if 429 in status_codes or any(marker in msg for marker in _RATE_LIMIT_MARKERS):
            return "rate_limited"
        if 401 in status_codes or 403 in status_codes or any(marker in msg for marker in _PERMISSION_MARKERS):
            return "permission_denied"
        logger.warning(
            "[CrossAssetFetcher] commodity %s provider error: %s",
            symbol or "unknown",
            sanitize_diagnostic_text(f"{type(exc).__name__}: {exc}"),
        )
        return "provider_error"

    @staticmethod
    def _commodity_timeout_item(
        spec: CommoditySpec,
        *,
        symbol: str,
        series_type: CrossAssetSeriesType,
        contract_month: Optional[str],
        is_proxy: bool,
        proxy_reason: Optional[str] = None,
    ) -> CrossAssetItem:
        return CrossAssetItem(
            status="error",
            name=spec.name,
            error="timeout",
            source="yfinance",
            as_of=None,
            stale=False,
            symbol=symbol,
            exchange=spec.exchange,
            series_type=series_type,
            contract_month=contract_month,
            currency=spec.currency,
            quote_unit=spec.quote_unit,
            price_basis="close",
            is_proxy=is_proxy,
            proxy_reason=proxy_reason,
            limitations=["timeout"],
        )

    @staticmethod
    def _commodity_error_item(
        spec: CommoditySpec,
        *,
        symbol: str,
        series_type: CrossAssetSeriesType,
        contract_month: Optional[str],
        is_proxy: bool,
        error: str,
        proxy_reason: Optional[str] = None,
    ) -> CrossAssetItem:
        controlled = (
            error
            if error in ("timeout", "rate_limited", "permission_denied", "calendar_unknown", "future_timestamp_rejected")
            else "provider_error"
        )
        return CrossAssetItem(
            status="error",
            name=spec.name,
            error=controlled,
            source="yfinance",
            as_of=None,
            stale=False,
            symbol=symbol,
            exchange=spec.exchange,
            series_type=series_type,
            contract_month=contract_month,
            currency=spec.currency,
            quote_unit=spec.quote_unit,
            price_basis="close",
            is_proxy=is_proxy,
            proxy_reason=proxy_reason,
            limitations=[controlled],
        )

    @staticmethod
    def _commodity_no_data_item(
        spec: CommoditySpec,
        *,
        symbol: str,
        series_type: CrossAssetSeriesType,
        contract_month: Optional[str],
        is_proxy: bool,
        proxy_reason: Optional[str] = None,
    ) -> CrossAssetItem:
        return CrossAssetItem(
            status="not_supported",
            name=spec.name,
            error="no_data",
            source="yfinance",
            as_of=None,
            stale=False,
            symbol=symbol,
            exchange=spec.exchange,
            series_type=series_type,
            contract_month=contract_month,
            currency=spec.currency,
            quote_unit=spec.quote_unit,
            price_basis="close",
            is_proxy=is_proxy,
            proxy_reason=proxy_reason,
            limitations=["no_data"],
        )

    # ------------------------------------------------------------------
    # yfinance item plumbing (core voting groups — unchanged semantics)
    # ------------------------------------------------------------------
    def _per_item_timeout(self, remaining: float) -> float:
        """Bound each individual Yahoo request to both remaining budget and a per-item cap."""
        cap = max(1.0, self._timeout_seconds * 0.35)
        return max(0.1, min(remaining, cap))

    @staticmethod
    def _is_timeout_error(exc: BaseException) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        name = type(exc).__name__.lower()
        return "timeout" in name or "timed out" in str(exc).lower()

    def _invoke_yf_series(
        self,
        symbol: str,
        trade_date: date,
        *,
        timeout: Optional[float] = None,
    ) -> Optional[Tuple[date, float, float]]:
        fn = self._fetch_yf_series
        try:
            params = inspect.signature(fn).parameters
            accepts_timeout = "timeout" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_timeout = False
        if accepts_timeout:
            return fn(symbol, trade_date, timeout=timeout)
        return fn(symbol, trade_date)

    def _safe_yf_item(
        self,
        *,
        key: str,
        name: str,
        symbol: str,
        trade_date: date,
        stale_days: int,
        source: str,
        deadline: float,
    ) -> CrossAssetItem:
        remaining = self._budget_remaining(deadline)
        if remaining <= 0:
            return self._timeout_item(name=name, trade_date=trade_date)
        per_item_timeout = self._per_item_timeout(remaining)
        try:
            series = self._invoke_yf_series(symbol, trade_date, timeout=per_item_timeout)
        except Exception as exc:
            if self._is_timeout_error(exc) or self._budget_exceeded(deadline):
                return self._timeout_item(name=name, trade_date=trade_date)
            return self._error_item(name=name, error=f"{type(exc).__name__}: {exc}", trade_date=trade_date)
        if series is None:
            return CrossAssetItem(
                status="not_supported",
                name=name,
                source=source,
                error="no_data",
            )
        as_of, last, prev = series
        value = last
        return CrossAssetItem(
            status="ok",
            value=value,
            change_pct=_change_pct(last, prev),
            name=name,
            source=source,
            as_of=as_of.isoformat() if isinstance(as_of, date) else None,
            stale=self._is_stale(as_of, trade_date, stale_days),
        )

    @staticmethod
    def _fetch_yf_series(
        symbol: str,
        trade_date: date,
        *,
        timeout: Optional[float] = None,
    ) -> Optional[Tuple[date, float, float]]:
        """Return (as_of, last_close, prev_close) or None; may raise."""

        import yfinance as yf

        if isinstance(trade_date, datetime):
            trade_date = trade_date.date()
        elif not isinstance(trade_date, date):
            trade_date = date.today()

        ticker = yf.Ticker(symbol)
        history_kwargs: Dict[str, Any] = {"period": "5d", "auto_adjust": False}
        if timeout is not None:
            history_kwargs["timeout"] = max(0.1, float(timeout))
        try:
            history = ticker.history(**history_kwargs)
        except TypeError:
            if "timeout" not in history_kwargs:
                raise
            history_kwargs.pop("timeout", None)
            history = ticker.history(**history_kwargs)
        if history is None or getattr(history, "empty", True) or "Close" not in history:
            return None
        close = history["Close"].dropna()
        if close.empty:
            return None
        close = _filter_close_to_target(close, trade_date)
        if close is None or close.empty:
            return None
        last_index = close.index[-1]
        as_of = _coerce_date_value(_index_label_date(last_index))
        last = float(close.iloc[-1])
        prev = float(close.iloc[-2]) if len(close) > 1 else last
        if not math.isfinite(last) or not math.isfinite(prev):
            return None
        if last <= 0:
            return None
        return as_of, last, prev

    # ------------------------------------------------------------------
    # Budget / quality helpers
    # ------------------------------------------------------------------
    def _budget_remaining(self, deadline: float) -> float:
        return deadline - time.monotonic()

    def _budget_exceeded(self, deadline: float) -> bool:
        return self._budget_remaining(deadline) <= 0

    def _is_stale(self, as_of: Optional[date], trade_date: date, threshold_days: int) -> bool:
        if as_of is None:
            return True
        age_days = (trade_date - as_of).days
        if age_days < 0:
            return True
        return age_days > max(0, int(threshold_days))

    def _timeout_item(self, *, name: str, trade_date: date) -> CrossAssetItem:
        return CrossAssetItem(
            status="error",
            name=name,
            error="timeout",
            source="cross_asset_fetcher",
            as_of=trade_date.isoformat(),
        )

    def _error_item(self, *, name: str, error: str, trade_date: date) -> CrossAssetItem:
        return CrossAssetItem(
            status="error",
            name=name,
            error=(sanitize_diagnostic_text(error) or "provider_error")[:200],
            source="cross_asset_fetcher",
            as_of=trade_date.isoformat(),
        )

    def _timeout_group_items(
        self,
        market: str,
        group: str,
        trade_date: date,
    ) -> Dict[str, CrossAssetItem]:
        """Pre-built timeout items for a group the budget can no longer cover."""

        table = get_configured_symbol_table(market, group)
        return {
            key: self._timeout_item(name=name, trade_date=trade_date)
            for key, (_symbol, name) in table.items()
        }
