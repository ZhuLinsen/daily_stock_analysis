# -*- coding: utf-8 -*-
"""
===================================
数据源基类与管理器
===================================

设计模式：策略模式 (Strategy Pattern)
- BaseFetcher: 抽象基类，定义统一接口
- DataFetcherManager: 策略管理器，实现自动切换

防封禁策略：
1. 每个 Fetcher 内置流控逻辑
2. 失败自动切换到下一个数据源
3. 指数退避重试机制
"""

import inspect
import logging
import math
import random
import time
from threading import BoundedSemaphore, Event, RLock, Thread
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional, List, Tuple, Dict, Any

import pandas as pd
import numpy as np
from src.core.stock_execution_context import (
    get_current_stock_cancellation,
    is_current_stock_cancelled,
    raise_if_stock_cancelled,
    track_stock_worker_abandonment,
)
from src.data.stock_index_loader import get_index_stock_name
from src.data.stock_mapping import STOCK_NAME_MAP, is_meaningful_stock_name, lookup_static_stock_name
from src.services.market_symbol_utils import is_suffix_market_symbol
from src.services.run_diagnostics import record_provider_run, record_provider_run_started
from src.services.stock_list_parser import (
    AnalysisTarget,
    CN_ETF_PREFIXES,
    ParseStatus,
    parse_analysis_target,
)
from .fundamental_adapter import AkshareFundamentalAdapter
from .yfinance_fundamental_adapter import YfinanceFundamentalAdapter
from .realtime_types import CircuitBreaker

# 配置日志
logger = logging.getLogger(__name__)
_IN_STOCK_NAME_PREFETCH: ContextVar[bool] = ContextVar("_in_stock_name_prefetch", default=False)


def is_stock_name_prefetch_active() -> bool:
    """Return True while batch prefetch_stock_names is warming names."""
    return _IN_STOCK_NAME_PREFETCH.get()

# Omitted means standalone fetching; explicit None means already attempted.
_REALTIME_QUOTE_UNSET = object()


# === 标准化列名定义 ===
STANDARD_COLUMNS = ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg']


def unwrap_exception(exc: Exception) -> Exception:
    """
    Follow chained exceptions and return the deepest non-cyclic cause.
    """
    current = exc
    visited = set()

    while current is not None and id(current) not in visited:
        visited.add(id(current))
        next_exc = current.__cause__ or current.__context__
        if next_exc is None:
            break
        current = next_exc

    return current


def summarize_exception(exc: Exception) -> Tuple[str, str]:
    """
    Build a stable summary for logs while preserving the application-layer message.
    """
    root = unwrap_exception(exc)
    error_type = type(root).__name__
    message = str(exc).strip() or str(root).strip() or error_type
    return error_type, " ".join(message.split())


def normalize_stock_code(stock_code: str) -> str:
    """
    Normalize stock code by stripping exchange prefixes/suffixes.

    Accepted formats and their normalized results:
    - '600519'      -> '600519'   (already clean)
    - 'SH600519'    -> '600519'   (strip SH prefix)
    - 'SH.600519'   -> '600519'   (strip SH. prefix)
    - 'SZ000001'    -> '000001'   (strip SZ prefix)
    - 'SS600519'    -> '600519'   (strip legacy Yahoo Shanghai prefix)
    - 'SZ.000001'   -> '000001'   (strip SZ. prefix)
    - 'BJ920748'    -> '920748'   (strip BJ prefix, BSE)
    - 'BJ.920748'   -> '920748'   (strip BJ. prefix, BSE)
    - 'sh600519'    -> '600519'   (case-insensitive)
    - '600519.SH'   -> '600519'   (strip .SH suffix)
    - '000001.SZ'   -> '000001'   (strip .SZ suffix)
    - '920748.BJ'   -> '920748'   (strip .BJ suffix, BSE)
    - 'HK00700'     -> 'HK00700'  (keep HK prefix for HK stocks)
    - '1810.HK'     -> 'HK01810'  (normalize HK suffix to canonical prefix form)
    - '7203.T'      -> '7203.T'   (keep Japan Yahoo suffix form)
    - '005930.KS'   -> '005930.KS' (keep Korea Yahoo suffix form)
    - '2330.TW'     -> '2330.TW'  (keep Taiwan TWSE Yahoo suffix form)
    - '6505.TWO'    -> '6505.TWO' (keep Taiwan TPEx Yahoo suffix form)
    - 'AAPL'        -> 'AAPL'     (keep US stock ticker as-is)

    This function is applied at the DataProviderManager layer so that
    all individual fetchers receive a clean 6-digit code (for A-shares/ETFs).
    """
    code = stock_code.strip()
    upper = code.upper()

    # Normalize HK prefix to a canonical 5-digit form (e.g. hk1810 -> HK01810)
    if upper.startswith('HK') and not upper.startswith('HK.'):
        candidate = upper[2:]
        if candidate.isdigit() and 1 <= len(candidate) <= 5:
            return f"HK{candidate.zfill(5)}"

    # Strip SH/SZ/SS prefix (e.g. SH600519 -> 600519, SS600519 -> 600519)
    if upper.startswith(('SH', 'SZ', 'SS')) and not upper.startswith(('SH.', 'SZ.', 'SS.')):
        candidate = code[2:]
        # Only strip if the remainder looks like a valid numeric code
        if candidate.isdigit() and len(candidate) in (5, 6):
            return candidate

    # Strip dotted SH/SZ/SS prefix (e.g. SH.600519 -> 600519)
    if upper.startswith(('SH.', 'SZ.', 'SS.')):
        candidate = code[3:]
        if candidate.isdigit() and len(candidate) in (5, 6):
            return candidate

    # Strip BJ prefix (e.g. BJ920748 -> 920748)
    if upper.startswith('BJ') and not upper.startswith('BJ.'):
        candidate = code[2:]
        if candidate.isdigit() and len(candidate) == 6:
            return candidate

    # Strip dotted BJ prefix (e.g. BJ.920748 -> 920748)
    if upper.startswith('BJ.'):
        candidate = code[3:]
        if candidate.isdigit() and len(candidate) == 6:
            return candidate

    # Strip .SH/.SZ/.BJ suffix (e.g. 600519.SH -> 600519, 920748.BJ -> 920748)
    # while preserving explicit Yahoo suffix forms for JP/KR/TW.
    if '.' in code:
        base, suffix = code.rsplit('.', 1)
        if suffix.upper() == 'AX':
            if not is_suffix_market_symbol(code, "au"):
                raise ValueError(f"Invalid ASX Yahoo symbol: {code!r}")
            return code.upper()
        if suffix.upper() == 'T' and base.isdigit() and len(base) in (4, 5):
            return f"{base}.{suffix.upper()}"
        if suffix.upper() in ('KS', 'KQ') and base.isdigit() and len(base) == 6:
            return f"{base}.{suffix.upper()}"
        if suffix.upper() in ('TW', 'TWO') and base.isdigit() and 4 <= len(base) <= 6:
            return f"{base}.{suffix.upper()}"
        if suffix.upper() == 'HK' and base.isdigit() and 1 <= len(base) <= 5:
            return f"HK{base.zfill(5)}"
        if base.upper() in ('SH', 'SS', 'SZ', 'BJ') and suffix.isdigit():
            return suffix
        if suffix.upper() in ('SH', 'SZ', 'SS', 'BJ') and base.isdigit():
            return base

    return code


ETF_PREFIXES = CN_ETF_PREFIXES


def _is_us_market(code: str) -> bool:
    """判断是否为美股/美股指数代码（不含中文前后缀）。"""
    from .us_index_mapping import is_us_stock_code, is_us_index_code

    normalized = (code or "").strip().upper()
    return is_us_index_code(normalized) or is_us_stock_code(normalized)


def _is_hk_market(code: str) -> bool:
    """
    判定是否为港股代码。

    支持 ``.HK`` 后缀、``HK00700`` 前缀形式，以及 4-5 位纯数字裸码
    （A 股 ETF/股票为 6 位，与港股 4-5 位裸数字不冲突）。``YfinanceFetcher``
    与 ``AkshareFetcher`` / ``LongbridgeFetcher`` 的 ``_is_hk_code`` 与本
    函数对裸港股码的位数范围保持一致。
    """
    normalized = (code or "").strip().upper()
    if normalized.endswith(".HK"):
        base = normalized[:-3]
        return base.isdigit() and 1 <= len(base) <= 5
    if normalized.startswith("HK"):
        digits = normalized[2:]
        return digits.isdigit() and 1 <= len(digits) <= 5
    if normalized.isdigit() and 4 <= len(normalized) <= 5:
        return True
    return False


def _is_jp_market(code: str) -> bool:
    """判定是否为日本 Yahoo Finance suffix 代码（如 7203.T）。"""
    return is_suffix_market_symbol(code, "jp")


def _is_kr_market(code: str) -> bool:
    """判定是否为韩国 Yahoo Finance suffix 代码（如 005930.KS / 247540.KQ）。"""
    return is_suffix_market_symbol(code, "kr")


def _is_tw_market(code: str) -> bool:
    """判定是否为台湾 Yahoo Finance suffix 代码（TWSE 上市 2330.TW / TPEx 上柜 6505.TWO）。

    台股 base 为 4-6 位（普通股 4 位，ETF/其他至 6 位，如 00878 / 006208）。
    仅带 .TW/.TWO 后缀的代码才识别为台股，裸 6 位代码仍按 A 股语义处理。
    """
    return is_suffix_market_symbol(code, "tw")


def _is_etf_code(code: str) -> bool:
    """判定 A 股 ETF 基金代码（保守规则）。"""
    normalized = normalize_stock_code(code)
    return (
        normalized.isdigit()
        and len(normalized) == 6
        and normalized.startswith(ETF_PREFIXES)
    )


def _coerce_chip_metric(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        numeric = float(value)
        if not np.isfinite(numeric):
            return None
        return numeric
    except (TypeError, ValueError):
        return None


def _is_meaningful_chip_distribution(chip: Any) -> bool:
    """Validate that a provider returned usable core chip metrics."""
    if chip is None:
        return False
    avg_cost = _coerce_chip_metric(getattr(chip, "avg_cost", None))
    profit_ratio = _coerce_chip_metric(getattr(chip, "profit_ratio", None))
    concentration_90 = _coerce_chip_metric(getattr(chip, "concentration_90", None))
    concentration_70 = _coerce_chip_metric(getattr(chip, "concentration_70", None))
    return (
        avg_cost is not None
        and avg_cost > 0
        and profit_ratio is not None and 0 <= profit_ratio <= 1
        and concentration_90 is not None and concentration_90 >= 0
        and concentration_70 is not None and concentration_70 >= 0
    )


def _market_tag(code: str) -> str:
    """返回市场标签: cn/us/hk/jp/kr/tw."""
    if is_suffix_market_symbol(code, "au"):
        return "au"
    if _is_us_market(code):
        return "us"
    if _is_hk_market(code):
        return "hk"
    if _is_jp_market(code):
        return "jp"
    if _is_kr_market(code):
        return "kr"
    if _is_tw_market(code):
        return "tw"
    return "cn"


_US_EXCHANGE_SUFFIXES = (".NASDAQ", ".NYSE", ".AMEX", ".ARCA", ".US", ".N", ".O", ".A")  # _market_tag 目前不识别的美股交易所后缀


def _is_non_cn_request(stock_code: str) -> bool:
    """补充源预算/资格统一市场判定：_market_tag + 美股后缀兜底。

    外层预算探测与补充循环必须使用同一口径，避免"预算被切走但补充
    又被跳过"的不一致（_market_tag 不识别仓库支持的 .US 形态）。
    """
    normalized = (stock_code or "").strip().upper()
    if normalized.endswith(_US_EXCHANGE_SUFFIXES):
        return True
    return _market_tag(normalized) != "cn"


def is_bse_code(code: str) -> bool:
    """
    Check if the code is a Beijing Stock Exchange (BSE) A-share code.

    BSE rules (2026):
    - New format (2024+): 92xxxx main trading codes
    - Historical ranges: 43xxxx, 83xxxx, 87xxxx, 88xxxx
    - Special instruments: 81xxxx convertible bonds, 82xxxx preferred shares
    - Subscription codes: 889xxx
    Note: 900xxx are Shanghai B-shares and must return False.
    """
    c = (code or "").strip().split(".")[0]
    if len(c) != 6 or not c.isdigit():
        return False

    if c.startswith("900"):
        return False

    return c.startswith(("92", "43", "81", "82", "83", "87", "88"))

def is_st_stock(name: str) -> bool:
    """
    Check if the stock is an ST or *ST stock based on its name.

    ST stocks have special trading rules and typically a ±5% limit.
    """
    n = (name or "").upper()
    return 'ST' in n

def is_kc_cy_stock(code: str) -> bool:
    """
    Check if the stock is a STAR Market (科创板) or ChiNext (创业板) stock based on its code.

    - STAR Market: Codes starting with 688, and 689 for STAR Market CDRs
    - ChiNext: Codes starting with 30 (300, 301)
    Both have a ±20% limit.
    """
    c = (code or "").strip().split(".")[0]
    return c.startswith(("688", "689", "30"))


def canonical_stock_code(code: str) -> str:
    """
    Return the canonical (uppercase) form of a stock code.

    This is a display/storage layer concern, distinct from normalize_stock_code
    which strips exchange prefixes. Apply at system input boundaries to ensure
    consistent case across BOT, WEB UI, API, and CLI paths (Issue #355).

    Examples:
        'aapl'    -> 'AAPL'
        'AAPL'    -> 'AAPL'
        '600519'  -> '600519'  (digits are unchanged)
        'hk00700' -> 'HK00700'
    """
    return (code or "").strip().upper()


class DataFetchError(Exception):
    """数据获取异常基类"""
    pass


class UnsupportedTargetError(DataFetchError):
    """The source does not cover this target. This is not a provider outage."""


class RateLimitError(DataFetchError):
    """API 速率限制异常"""
    pass


class DataSourceUnavailableError(DataFetchError):
    """数据源不可用异常"""
    pass


def collect_missing_pct_chg_dates(
    dates: Any,
    raw_pct_chg: pd.Series,
    closes: Any = None,
) -> frozenset[str]:
    """Return ISO date strings where derived ``pct_chg`` lacked a valid prior close."""
    if dates is None or raw_pct_chg is None or len(raw_pct_chg) == 0:
        return frozenset()
    numeric_pct = pd.to_numeric(raw_pct_chg, errors="coerce")
    missing_mask = numeric_pct.isna() | numeric_pct.isin([float("inf"), float("-inf")])
    if closes is not None:
        numeric_close = pd.to_numeric(
            pd.Series(closes, index=numeric_pct.index),
            errors="coerce",
        )
        valid_close = (
            numeric_close.notna()
            & ~numeric_close.isin([float("inf"), float("-inf")])
            & (numeric_close > 0)
        )
        prev_valid_close = valid_close.shift(1, fill_value=False)
        missing_mask = missing_mask | ~valid_close | ~prev_valid_close
    if not bool(missing_mask.any()):
        return frozenset()
    date_series = pd.Series(dates, index=numeric_pct.index)
    parsed_dates = pd.to_datetime(date_series.loc[missing_mask], errors="coerce")
    return frozenset(parsed_dates.dt.strftime("%Y-%m-%d").dropna().tolist())


def derive_pct_chg_with_missing_dates(
    dates: Any,
    closes: Any,
) -> Tuple[pd.Series, frozenset[str]]:
    """Derive ``pct_chg`` (%) from chronological closes without forward-filling invalid bars."""
    close_series = pd.to_numeric(pd.Series(closes), errors="coerce")
    valid_close = (
        close_series.notna()
        & ~close_series.isin([float("inf"), float("-inf")])
        & (close_series > 0)
    )
    sanitized_close = close_series.where(valid_close)
    raw_pct_chg = sanitized_close.pct_change(fill_method=None) * 100.0
    missing_dates = collect_missing_pct_chg_dates(dates, raw_pct_chg, closes=close_series)
    return raw_pct_chg, missing_dates


VOLUME_PROVENANCE_OBSERVED = "observed"
VOLUME_PROVENANCE_MISSING = "missing"
OHLC_PROVENANCE_OBSERVED = "observed"
OHLC_PROVENANCE_IMPUTED = "imputed"
VALID_VOLUME_PROVENANCE = frozenset({
    VOLUME_PROVENANCE_OBSERVED,
    VOLUME_PROVENANCE_MISSING,
})
VALID_OHLC_PROVENANCE = frozenset({
    OHLC_PROVENANCE_OBSERVED,
    OHLC_PROVENANCE_IMPUTED,
})


def normalize_iso_date_str(value: Any) -> Optional[str]:
    """Normalize a date-like value to exchange-local ``YYYY-MM-DD`` without UTC shift."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            try:
                return date.fromisoformat(text[:10]).isoformat()
            except ValueError:
                pass
        parsed = pd.to_datetime(text, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.date().isoformat()
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date().isoformat()


def normalize_iso_date_set(values: Any) -> frozenset[str]:
    """Normalize an iterable of date-like values to a frozenset of ``YYYY-MM-DD`` strings."""
    if values is None or isinstance(values, (bytes, bytearray)):
        return frozenset()
    if isinstance(values, str):
        normalized = normalize_iso_date_str(values)
        return frozenset({normalized}) if normalized else frozenset()
    result = set()
    try:
        iterator = iter(values)
    except TypeError:
        normalized = normalize_iso_date_str(values)
        return frozenset({normalized}) if normalized else frozenset()
    for item in iterator:
        normalized = normalize_iso_date_str(item)
        if normalized is not None:
            result.add(normalized)
    return frozenset(result)


def _is_finite_number(value: Any, *, non_negative: bool = False) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(numeric):
        return False
    return numeric >= 0.0 if non_negative else True


def extract_volume_missing_dates(df: Optional[pd.DataFrame]) -> frozenset[str]:
    """Return ISO dates whose volume is known missing on ``df``.

    Genuine observed zero (``0.0``) is NOT treated as missing unless the date is
    explicitly marked via ``volume_missing_dates``, ``volume_unavailable``, or a
    ``volume_provenance == 'missing'`` column.
    """
    if df is None or getattr(df, "empty", True):
        return frozenset()
    attrs = getattr(df, "attrs", None) or {}
    missing = set(normalize_iso_date_set(attrs.get("volume_missing_dates")))
    if "date" not in df.columns:
        return frozenset(missing)

    iso_dates = df["date"].map(normalize_iso_date_str)
    if bool(attrs.get("volume_unavailable")) or "volume" not in df.columns:
        missing.update(d for d in iso_dates.tolist() if d is not None)
        return frozenset(missing)

    raw_vol = df["volume"]
    if raw_vol.dtype == object:
        raw_vol = raw_vol.mask(raw_vol.map(lambda v: isinstance(v, bool)), np.nan)
    vol = pd.to_numeric(raw_vol, errors="coerce")
    invalid_mask = vol.isna() | ~np.isfinite(vol) | (vol < 0)

    if "volume_provenance" in df.columns:
        prov_missing = df["volume_provenance"].map(
            lambda v: isinstance(v, str) and v.strip().lower() == VOLUME_PROVENANCE_MISSING
        )
        invalid_mask = invalid_mask | prov_missing

    if bool(invalid_mask.any()):
        missing.update(d for d in iso_dates.loc[invalid_mask].tolist() if d is not None)
    return frozenset(missing)


def effective_volume_series(df: Optional[pd.DataFrame]) -> pd.Series:
    """Return float volume series with known-missing entries masked to ``NaN``.

    Genuine observed ``0.0`` stays ``0.0``; missing/non-finite/negative values and
    dates marked via ``volume_missing_dates`` / ``volume_unavailable`` /
    ``volume_provenance == 'missing'`` become ``NaN``.
    """
    if df is None or getattr(df, "empty", True):
        return pd.Series(dtype=float)
    attrs = getattr(df, "attrs", None) or {}
    if bool(attrs.get("volume_unavailable")) or "volume" not in df.columns:
        return pd.Series(np.nan, index=df.index, dtype=float)

    raw_vol = df["volume"]
    if raw_vol.dtype == object:
        raw_vol = raw_vol.mask(raw_vol.map(lambda v: isinstance(v, bool)), np.nan)
    vol = pd.to_numeric(raw_vol, errors="coerce").astype(float)
    invalid_mask = vol.isna() | ~np.isfinite(vol) | (vol < 0)

    if "volume_provenance" in df.columns:
        prov_missing = df["volume_provenance"].map(
            lambda v: isinstance(v, str) and v.strip().lower() == VOLUME_PROVENANCE_MISSING
        )
        invalid_mask = invalid_mask | prov_missing

    missing_dates = normalize_iso_date_set(attrs.get("volume_missing_dates"))
    if missing_dates and "date" in df.columns:
        iso_dates = df["date"].map(normalize_iso_date_str)
        invalid_mask = invalid_mask | iso_dates.isin(missing_dates)

    return vol.mask(invalid_mask, np.nan)


def extract_daily_provenance_attrs(df: Optional[pd.DataFrame]) -> Dict[str, Any]:
    """Pre-extract normalized provenance metadata from ``df.attrs`` for batch row resolution."""
    attrs = getattr(df, "attrs", None) or {}
    raw_vp = attrs.get("volume_provenance")
    raw_op = attrs.get("ohlc_provenance")
    return {
        "volume_unavailable": bool(attrs.get("volume_unavailable")),
        "amount_unavailable": bool(attrs.get("amount_unavailable")),
        "volume_missing_dates": normalize_iso_date_set(attrs.get("volume_missing_dates")),
        "volume_observed_dates": normalize_iso_date_set(attrs.get("volume_observed_dates")),
        "amount_missing_dates": normalize_iso_date_set(attrs.get("amount_missing_dates")),
        "ohlc_synthesized": attrs.get("ohlc_synthesized"),
        "ohlc_imputed_dates": normalize_iso_date_set(attrs.get("ohlc_imputed_dates")),
        "ohlc_observed_dates": normalize_iso_date_set(attrs.get("ohlc_observed_dates")),
        "volume_provenance": raw_vp.strip().lower() if isinstance(raw_vp, str) else None,
        "ohlc_provenance": raw_op.strip().lower() if isinstance(raw_op, str) else None,
    }


def resolve_daily_row_provenance(
    df: Optional[pd.DataFrame],
    row: Dict[str, Any],
    row_date_iso: Optional[str],
    *,
    provenance_attrs: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve ``(volume_provenance, ohlc_provenance)`` for one daily bar row.

    Tri-state semantics for refresh:
    - Known missing / non-finite / negative volume always resolves to ``"missing"``.
    - Known observed volume (including genuine observed ``0.0``) resolves to ``"observed"``
      only when provenance metadata confirms it.
    - Known imputed vs observed OHLC resolves to ``"imputed"`` / ``"observed"`` only when
      provenance metadata confirms it.
    - When incoming provenance is unknown (e.g. plain DataFrame without provenance attrs
      or columns), returns ``None`` so refreshes do not retain stale provenance or
      fabricate ``"observed"``.
    """
    meta = provenance_attrs if provenance_attrs is not None else extract_daily_provenance_attrs(df)

    # --- Volume provenance ---
    raw_row_vp = row.get("volume_provenance")
    row_vp = raw_row_vp.strip().lower() if isinstance(raw_row_vp, str) else None
    has_valid_volume = _is_finite_number(row.get("volume"), non_negative=True)

    if not has_valid_volume:
        volume_prov: Optional[str] = VOLUME_PROVENANCE_MISSING
    elif meta["volume_unavailable"] or (row_date_iso and row_date_iso in meta["volume_missing_dates"]):
        volume_prov = VOLUME_PROVENANCE_MISSING
    elif row_vp in VALID_VOLUME_PROVENANCE:
        volume_prov = row_vp
    elif row_vp == "unknown":
        volume_prov = None
    elif row_date_iso and row_date_iso in meta["volume_observed_dates"]:
        volume_prov = VOLUME_PROVENANCE_OBSERVED
    elif meta["volume_provenance"] in VALID_VOLUME_PROVENANCE:
        volume_prov = meta["volume_provenance"]
    else:
        volume_prov = None

    # --- OHLC provenance ---
    raw_row_op = row.get("ohlc_provenance")
    row_op = raw_row_op.strip().lower() if isinstance(raw_row_op, str) else None

    if row_op in VALID_OHLC_PROVENANCE:
        ohlc_prov: Optional[str] = row_op
    elif row_op == "unknown":
        ohlc_prov = None
    elif meta["ohlc_synthesized"] is True:
        ohlc_prov = OHLC_PROVENANCE_IMPUTED
    elif row_date_iso and row_date_iso in meta["ohlc_imputed_dates"]:
        ohlc_prov = OHLC_PROVENANCE_IMPUTED
    elif row_date_iso and row_date_iso in meta["ohlc_observed_dates"]:
        ohlc_prov = OHLC_PROVENANCE_OBSERVED
    elif meta["ohlc_synthesized"] is False:
        all_ohlc_finite = all(
            _is_finite_number(row.get(col))
            for col in ("open", "high", "low", "close")
        )
        ohlc_prov = OHLC_PROVENANCE_OBSERVED if all_ohlc_finite else None
    elif meta["ohlc_provenance"] in VALID_OHLC_PROVENANCE:
        ohlc_prov = meta["ohlc_provenance"]
    else:
        ohlc_prov = None

    return volume_prov, ohlc_prov


class BaseFetcher(ABC):
    """
    数据源抽象基类
    
    职责：
    1. 定义统一的数据获取接口
    2. 提供数据标准化方法
    3. 实现通用的技术指标计算
    
    子类实现：
    - _fetch_raw_data(): 从具体数据源获取原始数据
    - _normalize_data(): 将原始数据转换为标准格式
    """
    
    name: str = "BaseFetcher"
    priority: int = 99  # 优先级数字越小越优先
    allow_empty_daily_data: bool = False
    
    @abstractmethod
    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        """
        从数据源获取原始数据（子类必须实现）
        
        Args:
            stock_code: 股票代码，如 '600519', '000001'
            start_date: 开始日期，格式 'YYYY-MM-DD'
            end_date: 结束日期，格式 'YYYY-MM-DD'
            
        Returns:
            原始数据 DataFrame（列名因数据源而异）
        """
        pass
    
    @abstractmethod
    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        """
        标准化数据列名（子类必须实现）

        将不同数据源的列名统一为：
        ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg']
        """
        pass

    def get_main_indices(self, region: str = "cn") -> Optional[List[Dict[str, Any]]]:
        """
        获取主要指数实时行情

        Args:
            region: 市场区域，cn=A股 us=美股

        Returns:
            List[Dict]: 指数列表，每个元素为字典，包含:
                - code: 指数代码
                - name: 指数名称
                - current: 当前点位
                - change: 涨跌点数
                - change_pct: 涨跌幅(%)
                - volume: 成交量
                - amount: 成交额
        """
        return None

    def get_market_stats(self, *, allow_cache: bool = True) -> Optional[Dict[str, Any]]:
        """
        获取市场涨跌统计

        allow_cache=False 时，数据源必须发起新的行情请求。

        Returns:
            Dict: 包含:
                - up_count: 上涨家数
                - down_count: 下跌家数
                - flat_count: 平盘家数
                - limit_up_count: 涨停家数
                - limit_down_count: 跌停家数
                - total_amount: 两市成交额
        """
        return None

    def get_sector_rankings(self, n: int = 5) -> Optional[Tuple[List[Dict], List[Dict]]]:
        """
        获取板块涨跌榜

        Args:
            n: 返回前n个

        Returns:
            Tuple: (领涨板块列表, 领跌板块列表)
        """
        return None

    def get_concept_rankings(self, n: int = 5, *, specific_themes: bool = False) -> Optional[Tuple[List[Dict], List[Dict]]]:
        """
        获取概念/题材涨跌榜。

        specific_themes 为 True 时，在截取榜单前排除宽泛分类和方向不符的条目。

        Returns:
            Tuple: (领涨概念列表, 领跌概念列表)
        """
        return None

    def get_hot_stocks(self, n: int = 10) -> Optional[List[Dict[str, Any]]]:
        """
        获取市场人气股榜。

        Returns:
            List[Dict]: 人气股列表
        """
        return None

    def get_limit_up_pool(
        self,
        date: Optional[str] = None,
        n: int = 20,
    ) -> Optional[List[Dict[str, Any]]]:
        """
        获取涨停池/连板梯队。

        Args:
            date: YYYYMMDD，默认由具体数据源决定
            n: 返回条数
        """
        return None

    def get_daily_data(
        self,
        stock_code: str, 
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: int = 30
    ) -> pd.DataFrame:
        """
        获取日线数据（统一入口）
        
        流程：
        1. 计算日期范围
        2. 调用子类获取原始数据
        3. 标准化列名
        4. 计算技术指标
        
        Args:
            stock_code: 股票代码
            start_date: 开始日期（可选）
            end_date: 结束日期（可选，默认今天）
            days: 获取天数（当 start_date 未指定时使用）
            
        Returns:
            标准化的 DataFrame，包含技术指标
        """
        # 计算日期范围
        if end_date is None:
            end_date = datetime.now().strftime('%Y-%m-%d')
        
        if start_date is None:
            # 默认获取最近 30 个交易日（按日历日估算，多取一些）
            from datetime import timedelta
            start_dt = datetime.strptime(end_date, '%Y-%m-%d') - timedelta(days=days * 2)
            start_date = start_dt.strftime('%Y-%m-%d')

        request_start = time.time()
        logger.info(f"[{self.name}] Fetching {stock_code} daily data: range={start_date} ~ {end_date}")
        
        try:
            # Step 1: 获取原始数据
            raw_df = self._fetch_raw_data(stock_code, start_date, end_date)
            
            if raw_df is None:
                raise DataFetchError(f"[{self.name}] 未获取到 {stock_code} 的数据")
            if raw_df.empty:
                elapsed = time.time() - request_start
                logger.info(
                    f"[{self.name}] {stock_code} returned empty daily result: range={start_date} ~ {end_date}, "
                    f"elapsed={elapsed:.2f}s"
                )
                if self.allow_empty_daily_data:
                    return pd.DataFrame(columns=STANDARD_COLUMNS)
                raise DataFetchError(f"[{self.name}] 未获取到 {stock_code} 的数据")
            
            # Step 2: 标准化列名
            df = self._normalize_data(raw_df, stock_code)
            preserved_attrs = dict(getattr(df, "attrs", {}))
            # Step 3: 数据清洗
            df = self._clean_data(df)
            preserved_attrs.update(df.attrs)
            
            # Step 4: 计算技术指标
            df = self._calculate_indicators(df)
            if preserved_attrs:
                for attr_key, attr_val in preserved_attrs.items():
                    df.attrs.setdefault(attr_key, attr_val)

            elapsed = time.time() - request_start
            logger.info(
                f"[{self.name}] {stock_code} fetch succeeded: range={start_date} ~ {end_date}, "
                f"rows={len(df)}, elapsed={elapsed:.2f}s"
            )
            return df
            
        except Exception as e:
            elapsed = time.time() - request_start
            error_type, error_reason = summarize_exception(e)
            # 单一数据源失败仍可能由下一数据源兜底；全部失败时由 manager 记录 [数据源终止] ERROR
            logger.warning(
                f"[{self.name}] {stock_code} fetch failed: range={start_date} ~ {end_date}, "
                f"error_type={error_type}, elapsed={elapsed:.2f}s, reason={error_reason}"
            )
            raise DataFetchError(f"[{self.name}] {stock_code}: {error_reason}") from e
    
    @staticmethod
    def _remember_close_gaps(df: pd.DataFrame) -> None:
        """Capture explicit gaps before an adapter drops rows, never infer them from the calendar."""
        if "date" not in df or "close" not in df:
            return
        close = pd.to_numeric(df["close"], errors="coerce")
        missing = df.loc[~(close.gt(0) & np.isfinite(close)).fillna(False), "date"]
        if not missing.empty:
            dates = pd.to_datetime(missing, errors="coerce").dropna().dt.date
            df.attrs["missing_close_dates"] = frozenset(dates).union(df.attrs.get("missing_close_dates", ()))

    def _clean_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        数据清洗
        
        处理：
        1. 确保日期列格式正确
        2. 数值类型转换
        3. 仅去除缺失有效收盘价/日期的行（保留有效 OHLC 但缺成交量的行）
        4. 按日期排序并维护成交量与 OHLC 来源元信息
        """
        attrs_backup = dict(getattr(df, "attrs", {}))
        df = df.copy()
        
        # 确保日期列为 datetime 类型
        if 'date' in df.columns:
            df['date'] = pd.to_datetime(df['date'], errors='coerce')
        
        # 数值列类型转换
        numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg']
        for col in numeric_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors='coerce')

        # 非有限收盘价视为缺失；负值或非有限成交量视为缺失（保留该行 OHLC 价格）
        if 'close' in df.columns:
            df['close'] = df['close'].replace([float('inf'), float('-inf')], float('nan'))
        if 'volume' in df.columns:
            vol_series = df['volume'].replace([float('inf'), float('-inf')], float('nan'))
            df['volume'] = vol_series.mask(vol_series < 0, float('nan'))
        
        self._remember_close_gaps(df)
        attrs_backup.update(df.attrs)
        # 仅去除关键价格/日期列为空的行；有效 OHLC 行即使缺 volume 也必须保留
        drop_subset = [col for col in ('date', 'close') if col in df.columns]
        if drop_subset:
            df = df.dropna(subset=drop_subset)
        
        # 按日期升序排序
        if 'date' in df.columns:
            df = df.sort_values('date', ascending=True).reset_index(drop=True)
        else:
            df = df.reset_index(drop=True)

        # 恢复并补齐成交量与 OHLC 溯源元信息
        df.attrs = dict(attrs_backup)
        if 'date' in df.columns and not df.empty:
            iso_dates = [normalize_iso_date_str(v) for v in df['date'].tolist()]
            valid_dates = {d for d in iso_dates if d is not None}

            existing_vol_missing = normalize_iso_date_set(attrs_backup.get("volume_missing_dates")) & valid_dates
            existing_ohlc_imputed = normalize_iso_date_set(attrs_backup.get("ohlc_imputed_dates")) & valid_dates
            vol_unavailable = bool(attrs_backup.get("volume_unavailable")) or ('volume' not in df.columns)
            ohlc_synthesized = bool(attrs_backup.get("ohlc_synthesized"))
            explicit_vol_prov = (
                attrs_backup.get("volume_provenance").strip().lower()
                if isinstance(attrs_backup.get("volume_provenance"), str)
                else None
            )
            explicit_ohlc_prov = (
                attrs_backup.get("ohlc_provenance").strip().lower()
                if isinstance(attrs_backup.get("ohlc_provenance"), str)
                else None
            )

            vol_missing = set(existing_vol_missing)
            vol_observed = set()
            ohlc_imputed = set(valid_dates) if ohlc_synthesized else set(existing_ohlc_imputed)
            ohlc_observed = set()

            has_ohlc_cols = all(col in df.columns for col in ('open', 'high', 'low', 'close'))
            for idx, d in enumerate(iso_dates):
                if d is None:
                    continue
                if vol_unavailable or d in existing_vol_missing:
                    vol_missing.add(d)
                else:
                    vol_val = df['volume'].iloc[idx]
                    if pd.isna(vol_val) or not _is_finite_number(vol_val, non_negative=True):
                        vol_missing.add(d)
                    elif explicit_vol_prov != "unknown":
                        vol_observed.add(d)

                if d not in ohlc_imputed and explicit_ohlc_prov != "unknown" and has_ohlc_cols:
                    if all(
                        _is_finite_number(df[col].iloc[idx])
                        for col in ('open', 'high', 'low', 'close')
                    ):
                        ohlc_observed.add(d)

            if vol_missing:
                df.attrs["volume_missing_dates"] = frozenset(vol_missing)
            else:
                df.attrs.pop("volume_missing_dates", None)

            if vol_observed:
                df.attrs["volume_observed_dates"] = frozenset(vol_observed)
            else:
                df.attrs.pop("volume_observed_dates", None)

            if ohlc_imputed:
                df.attrs["ohlc_imputed_dates"] = frozenset(ohlc_imputed)
            else:
                df.attrs.pop("ohlc_imputed_dates", None)

            if ohlc_observed:
                df.attrs["ohlc_observed_dates"] = frozenset(ohlc_observed)
            else:
                df.attrs.pop("ohlc_observed_dates", None)
        
        return df
    
    def _calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算技术指标
        
        计算指标：
        - MA5, MA10, MA20: 移动平均线
        - Volume_Ratio: 量比（今日成交量 / 5日平均成交量）
        """
        attrs_backup = dict(getattr(df, "attrs", {}))
        df = df.copy()
        df.attrs = dict(attrs_backup)
        
        # 移动平均线
        df['ma5'] = df['close'].rolling(window=5, min_periods=1).mean()
        df['ma10'] = df['close'].rolling(window=10, min_periods=1).mean()
        df['ma20'] = df['close'].rolling(window=20, min_periods=1).mean()
        
        # 量比：当日成交量 / 5日平均成交量
        # 注意：此处的 volume_ratio 是“日线成交量 / 前5日均量(shift 1)”的相对倍数，
        # 与部分交易软件口径的“分时量比（同一时刻对比）”不同，含义更接近“放量倍数”。
        # 使用有效成交量序列：已知缺失成交量（含 yfinance 零值歧义）置为 NaN，
        # 真实观测到的 0 保留为 0.0；前向 5 日窗口若含缺失成交量，不静默缩窗替代。
        eff_vol = effective_volume_series(df)
        prior_count = eff_vol.rolling(window=5, min_periods=1).count().shift(1)
        expected_prior_count = pd.Series(
            [min(idx, 5) for idx in range(len(df))],
            index=df.index,
            dtype=float,
        )
        prior_avg = eff_vol.rolling(window=5, min_periods=1).mean().shift(1)
        prior_avg = prior_avg.where(prior_count == expected_prior_count)
        ratio = eff_vol / prior_avg.where(prior_avg > 0)
        # 首根日线在成交量有效时沿用 1.0；已知缺失成交量或均量非正时保留缺失值。
        df['volume_ratio'] = ratio.replace([float('inf'), float('-inf')], float('nan'))
        if not df.empty:
            if pd.notna(eff_vol.iloc[0]):
                df.iloc[0, df.columns.get_loc('volume_ratio')] = 1.0
            else:
                df.iloc[0, df.columns.get_loc('volume_ratio')] = float('nan')
        
        # 保留2位小数
        for col in ['ma5', 'ma10', 'ma20', 'volume_ratio']:
            if col in df.columns:
                df[col] = df[col].round(2)

        df.attrs = dict(attrs_backup)
        return df
    
    @staticmethod
    def random_sleep(min_seconds: float = 1.0, max_seconds: float = 3.0) -> None:
        """
        智能随机休眠（Jitter）
        
        防封禁策略：模拟人类行为的随机延迟
        在请求之间加入不规则的等待时间
        """
        sleep_time = random.uniform(min_seconds, max_seconds)
        logger.debug(f"Random sleep {sleep_time:.2f}s...")
        time.sleep(sleep_time)


def daily_history_rank(latest: date, count: int, minimum: Optional[int]) -> tuple:
    """Prefer requested coverage, then freshness. Ordinary reads remain date-first."""
    return min(count, minimum or 0), latest, count


def restore_close_gaps(frame: pd.DataFrame, end: date) -> pd.DataFrame:
    """Reinsert reported missing closes only for tools requiring continuous windows."""
    gaps = frame.attrs.get("missing_close_dates")
    if not gaps or "date" not in frame:
        return frame
    dates = pd.to_datetime(frame["date"], errors="coerce")
    if getattr(dates.dt, "tz", None) is not None:
        dates = dates.dt.tz_localize(None)
    valid_rows = dates.notna()
    normalized_gaps = set()
    for day in gaps:
        if isinstance(day, datetime):
            normalized_gaps.add(day.date())
        elif isinstance(day, date):
            normalized_gaps.add(day)
        else:
            parsed = pd.to_datetime(day, errors="coerce")
            if pd.notna(parsed):
                normalized_gaps.add(parsed.date())
    existing_dates = set(dates.loc[valid_rows].dt.date)
    missing = sorted(day for day in normalized_gaps.difference(existing_dates) if day <= end)
    if not missing:
        return frame
    base_frame = frame.loc[valid_rows].assign(date=dates.loc[valid_rows].dt.date)
    restored = pd.concat([base_frame, pd.DataFrame({"date": missing})], ignore_index=True)
    return restored.sort_values("date", kind="stable").reset_index(drop=True)


def _valid_close_mask(frame: pd.DataFrame) -> pd.Series:
    if "close" not in frame:
        return pd.Series(False, index=frame.index, dtype=bool)
    close = pd.to_numeric(frame["close"], errors="coerce")
    return (close.gt(0) & np.isfinite(close)).fillna(False)


def _prepare_daily_window(
    frame: pd.DataFrame,
    days: Optional[int],
    end: date,
    contiguous: bool,
) -> Tuple[pd.DataFrame, Optional[pd.Series]]:
    """Filter to dates <= end in chronological order and slice to the trailing window."""
    work = restore_close_gaps(frame, end) if contiguous else frame
    parsed_dates: Optional[pd.Series] = None
    if "date" in work:
        parsed = pd.to_datetime(work["date"], errors="coerce")
        if getattr(parsed.dt, "tz", None) is not None:
            parsed = parsed.dt.tz_localize(None)
        mask = parsed.notna() & (parsed.dt.date <= end)
        work = work.loc[mask]
        parsed_dates = parsed.loc[mask]
        if not parsed_dates.is_monotonic_increasing:
            order = parsed_dates.argsort(kind="mergesort")
            work = work.iloc[order]
            parsed_dates = parsed_dates.iloc[order]
    if days is not None:
        work = work.tail(days)
        if parsed_dates is not None:
            parsed_dates = parsed_dates.tail(days)
    return work, parsed_dates


def latest_valid_daily_date(
    frame: pd.DataFrame,
    days: Optional[int],
    end: date,
    contiguous: bool = False,
) -> date:
    """Return the latest date <= end in the window with a finite positive close."""
    if frame is None or frame.empty or "date" not in frame:
        return date.min
    work, parsed_dates = _prepare_daily_window(frame, days, end, contiguous)
    if parsed_dates is None or parsed_dates.empty:
        return date.min
    if "close" in work:
        valid = _valid_close_mask(work)
        parsed_dates = parsed_dates.loc[valid]
    if parsed_dates.empty:
        return date.min
    return parsed_dates.iloc[-1].date()


def usable_daily_count(frame: pd.DataFrame, days: int, end: date, contiguous: bool) -> int:
    """Quant filters invalid prices. MA needs an unbroken suffix ending at the latest bar."""
    work, _ = _prepare_daily_window(frame, days, end, contiguous)
    if "close" not in work or work.empty:
        return 0
    valid = _valid_close_mask(work)
    return int(valid.iloc[::-1].cummin().sum() if contiguous else valid.sum())


class _DailyHistoryCandidates:
    """Keep one usable response while looking for enough bars, without mixing providers."""

    def __init__(self, min_records: Optional[int], end_date: Optional[str], days: int, contiguous: bool):
        self.minimum = min_records
        self.end = pd.Timestamp(end_date).date() if end_date else date.max
        self.days = days
        self.contiguous = contiguous
        self.best: Optional[Tuple[pd.DataFrame, str]] = None
        self._rank = daily_history_rank(date.min, 0, self.minimum)

    def consider(self, df: pd.DataFrame, source: str) -> bool:
        if not self.minimum:
            self.best = (df, source)
            return True
        latest = latest_valid_daily_date(df, self.days, self.end, self.contiguous)
        count = usable_daily_count(df, self.days, self.end, self.contiguous)
        rank = daily_history_rank(latest, count, self.minimum)
        if self.best is None or rank > self._rank:
            self.best = (df, source)
            self._rank = rank
        return count >= self.minimum


class DataFetcherManager:
    """
    数据源策略管理器
    
    职责：
    1. 管理多个数据源（按优先级排序）
    2. 自动故障切换（Failover）
    3. 提供统一的数据获取接口
    
    切换策略：
    - 优先使用高优先级数据源
    - 失败后自动切换到下一个
    - 所有数据源都失败时抛出异常
    """

    _DAILY_MARKET_FETCHER_SUPPORT = {
        "EfinanceFetcher": {"cn"},
        "TencentFetcher": {"cn"},
        "AkshareFetcher": {"cn", "hk"},
        "TushareFetcher": {"cn", "hk"},
        "TickPlusFetcher": {"cn"},
        "TickFlowFetcher": {"cn"},
        # 只补普通 A 股日 K；未配置 Key 时不会进入数据源列表
        "HiThinkFetcher": {"cn"},
        # 妙想为垂直补充数据源（资金流/筹码分布），不提供日线行情
        "MiaoxiangFetcher": set(),
        "PytdxFetcher": {"cn"},
        "BaostockFetcher": {"cn"},
        "YfinanceFetcher": {"cn", "hk", "us", "jp", "kr", "tw", "au"},
        "LongbridgeFetcher": {"hk", "us"},
        "FutuFetcher": {"hk", "cn", "us"},
        "FinnhubFetcher": {"us"},
        "AlphaVantageFetcher": {"us"},
    }
    _daily_source_health = CircuitBreaker(failure_threshold=3, cooldown_seconds=300.0)
    _CN_INDEX_DAILY_SOURCE_ORDER = (
        "TencentFetcher",
        "AkshareFetcher",
        "TickFlowFetcher",
        "YfinanceFetcher",
    )
    _CN_INDEX_REALTIME_SOURCE_ORDER = (
        ("AkshareFetcher", "tencent"),
        ("AkshareFetcher", "sina"),
        ("EfinanceFetcher", "index"),
        ("TickFlowFetcher", "tickflow"),
    )
    _CN_INDEX_NAME_SOURCE_ORDER = (
        "TencentFetcher",
        "AkshareFetcher",
        "TickFlowFetcher",
    )
    _CN_INDEX_BARE_CODE_CONFLICTS = frozenset({"000001", "000016", "000688"})
    _CONCEPT_RANKINGS_CACHE_TTL_SECONDS = 300.0
    _CONCEPT_RANKINGS_EMPTY_CACHE_TTL_SECONDS = 30.0
    _concept_rankings_cache_lock = RLock()
    _concept_rankings_cache: Dict[Tuple[int, bool], Tuple[float, List[Dict], List[Dict]]] = {}
    # Analysis pipelines can create fresh managers while an earlier request is
    # still running. Quarantine only explicitly keyed provider operations, and
    # only after timeout; healthy concurrent calls keep their existing behavior.
    _fundamental_timeout_lock = RLock()
    _fundamental_timed_out_workers: Dict[Tuple[str, str], int] = {}

    def __init__(self, fetchers: Optional[List[BaseFetcher]] = None):
        """
        初始化管理器
        
        Args:
            fetchers: 数据源列表（可选，默认按优先级自动创建）
        """
        self._fetchers: List[BaseFetcher] = []
        self._fetchers_lock = RLock()
        self._fetchers_by_name: Dict[str, BaseFetcher] = {}
        self._fetcher_call_locks: Dict[int, RLock] = {}
        self._fetcher_call_locks_lock = RLock()
        self._stock_name_cache: Dict[str, str] = {}
        self._stock_name_cache_lock = RLock()
        
        if fetchers:
            # 按优先级排序
            self._fetchers = sorted(fetchers, key=lambda f: f.priority)
            self._refresh_fetcher_indexes_locked()
        else:
            # 默认数据源将在首次使用时延迟加载
            self._init_default_fetchers()
        self._fundamental_adapter = AkshareFundamentalAdapter()
        self._yfinance_fundamental_adapter = YfinanceFundamentalAdapter()
        self._futu_fundamental_fetcher = None
        self._tickflow_fetcher = None
        self._tickflow_api_key: Optional[str] = None
        self._tickflow_lock = RLock()
        self._fundamental_cache: Dict[str, Dict[str, Any]] = {}
        self._fundamental_cache_lock = RLock()
        self._fundamental_timeout_worker_limit = 8
        self._fundamental_timeout_slots = BoundedSemaphore(self._fundamental_timeout_worker_limit)

    def _ensure_concurrency_guards(self) -> None:
        """Lazily initialize thread-safety primitives for test scaffolds using __new__."""
        if not hasattr(self, "_fetchers_lock") or self._fetchers_lock is None:
            self._fetchers_lock = RLock()
        if not hasattr(self, "_fetchers_by_name") or self._fetchers_by_name is None:
            self._fetchers_by_name = {}
        if not hasattr(self, "_fetcher_call_locks") or self._fetcher_call_locks is None:
            self._fetcher_call_locks = {}
        if not hasattr(self, "_fetcher_call_locks_lock") or self._fetcher_call_locks_lock is None:
            self._fetcher_call_locks_lock = RLock()
        if not hasattr(self, "_stock_name_cache") or self._stock_name_cache is None:
            self._stock_name_cache = {}
        if not hasattr(self, "_stock_name_cache_lock") or self._stock_name_cache_lock is None:
            self._stock_name_cache_lock = RLock()

    def _get_fetchers_snapshot(self) -> List[BaseFetcher]:
        self._ensure_concurrency_guards()
        with self._fetchers_lock:
            return list(getattr(self, "_fetchers", []))

    def _refresh_fetcher_indexes_locked(self) -> None:
        self._fetchers_by_name = {fetcher.name: fetcher for fetcher in self._fetchers}

    def _get_fetcher_by_name(self, fetcher_name: str, capability: str = "") -> Optional[BaseFetcher]:
        self._ensure_concurrency_guards()
        with self._fetchers_lock:
            fetcher = self._fetchers_by_name.get(fetcher_name)
            if fetcher is None and self._fetchers:
                self._refresh_fetcher_indexes_locked()
                fetcher = self._fetchers_by_name.get(fetcher_name)
        if fetcher is None:
            return None
        if not self._is_fetcher_available(fetcher, capability=capability):
            return None
        return fetcher

    @staticmethod
    def _call_availability_probe(fetcher: BaseFetcher, probe_name: str, capability: str) -> Optional[bool]:
        probe = getattr(fetcher, probe_name, None)
        if not callable(probe):
            return None
        raise_if_stock_cancelled()
        try:
            if probe_name == "is_available_for_request":
                return bool(probe(capability))
            return bool(probe())
        except TypeError:
            raise_if_stock_cancelled()
            return bool(probe())
        except Exception as exc:
            logger.debug(
                "[data source availability] %s.%s check failed (capability=%s): %s",
                fetcher.name,
                probe_name,
                capability or "default",
                exc,
            )
            return False

    @classmethod
    def _is_fetcher_available(cls, fetcher: BaseFetcher, capability: str = "") -> bool:
        for probe_name in ("is_available_for_request", "is_available", "_is_available"):
            result = cls._call_availability_probe(fetcher, probe_name, capability)
            if result is not None:
                return result
        return True

    def _get_fetcher_call_lock(self, fetcher: BaseFetcher) -> RLock:
        self._ensure_concurrency_guards()
        fetcher_id = id(fetcher)
        with self._fetcher_call_locks_lock:
            lock = self._fetcher_call_locks.get(fetcher_id)
            if lock is None:
                lock = RLock()
                self._fetcher_call_locks[fetcher_id] = lock
            return lock

    @contextmanager
    def _locked_fetcher_method(self, fetcher: BaseFetcher, method_name: str):
        """Yield the method only after the per-fetcher lock and cancellation checks."""
        method = getattr(fetcher, method_name)
        lock = self._get_fetcher_call_lock(fetcher)
        if get_current_stock_cancellation() is None:
            with lock:
                yield method
            return

        raise_if_stock_cancelled()
        while not lock.acquire(timeout=0.05):
            raise_if_stock_cancelled()
        try:
            raise_if_stock_cancelled()
            yield method
        finally:
            lock.release()

    def _call_fetcher_method(self, fetcher: BaseFetcher, method_name: str, *args, **kwargs):
        """Serialize shared fetcher state access through manager-owned per-instance locks."""
        with self._locked_fetcher_method(fetcher, method_name) as method:
            result = method(*args, **kwargs)
        raise_if_stock_cancelled()
        return result

    @classmethod
    def _filter_daily_fetchers_for_market(
        cls,
        fetchers: List[BaseFetcher],
        market: str,
    ) -> List[BaseFetcher]:
        """Skip built-in daily fetchers that are known not to support a market."""

        kept: List[BaseFetcher] = []
        skipped: List[str] = []
        for fetcher in fetchers:
            supported = cls._DAILY_MARKET_FETCHER_SUPPORT.get(fetcher.name)
            if (market == "au" and supported is None) or (supported is not None and market not in supported):
                skipped.append(fetcher.name)
            else:
                kept.append(fetcher)

        if skipped:
            logger.info(
                "[data source routing] %s daily skipped unsupported sources: %s",
                market,
                ", ".join(skipped),
            )
        return kept

    @classmethod
    def _filter_fetchers_by_capability(
        cls,
        fetchers: List[BaseFetcher],
        capability: str,
    ) -> List[BaseFetcher]:
        """Skip request-time unavailable fetchers before entering route-specific loops."""
        kept: List[BaseFetcher] = []
        skipped: List[str] = []

        for fetcher in fetchers:
            if cls._is_fetcher_available(fetcher, capability=capability):
                kept.append(fetcher)
            else:
                skipped.append(fetcher.name)

        if skipped:
            logger.info(
                "[data source routing] %s skipped unavailable sources: %s",
                capability or "request",
                ", ".join(skipped),
            )

        return kept

    @classmethod
    def _daily_health_key(cls, fetcher: BaseFetcher, market: str) -> str:
        return f"daily_data:{market}:{fetcher.name}"

    @classmethod
    def _is_daily_source_available(
        cls,
        fetcher: BaseFetcher,
        market: str,
    ) -> bool:
        key = cls._daily_health_key(fetcher, market)
        if cls._daily_source_health.is_available(key):
            return True
        logger.info(
            "[data source health] %s daily skipped circuit-open sources: %s",
            market,
            fetcher.name,
        )
        return False

    @staticmethod
    def _daily_source_unavailable_error(fetcher: BaseFetcher) -> str:
        return f"[{fetcher.name}] (CircuitOpen) 数据源短期熔断"

    @classmethod
    def _record_daily_source_success(cls, fetcher: BaseFetcher, market: str) -> None:
        cls._daily_source_health.record_success(cls._daily_health_key(fetcher, market))

    @classmethod
    def _record_daily_source_failure(cls, fetcher: BaseFetcher, market: str, error: str | Exception) -> None:
        key = cls._daily_health_key(fetcher, market)
        if is_current_stock_cancelled():
            cls._daily_source_health.record_inconclusive(key)
            raise_if_stock_cancelled()

        # Import lazily because TushareFetcher inherits BaseFetcher from this module.
        from .tushare_fetcher import TusharePermissionError

        current = error
        visited = set()
        while isinstance(current, BaseException) and id(current) not in visited:
            visited.add(id(current))
            if isinstance(current, (TusharePermissionError, UnsupportedTargetError)):
                # Permission and unsupported-target errors are not provider outages.
                # Preserve previous network failures and release any half-open probe.
                cls._daily_source_health.record_inconclusive(key)
                return
            current = current.__cause__ or current.__context__
        reason = summarize_exception(error)[1] if isinstance(error, Exception) else error
        cls._daily_source_health.record_failure(key, error=reason)

    @classmethod
    def reset_daily_source_health(cls) -> None:
        """Reset daily source health state for tests/admin diagnostics."""
        cls._daily_source_health.reset()

    def _get_cached_stock_name(self, stock_code: str) -> Optional[str]:
        self._ensure_concurrency_guards()
        with self._stock_name_cache_lock:
            return self._stock_name_cache.get(stock_code)

    def _cache_stock_name(self, stock_code: str, name: Optional[str]) -> Optional[str]:
        if name is None:
            return None
        self._ensure_concurrency_guards()
        with self._stock_name_cache_lock:
            self._stock_name_cache[stock_code] = name
        return name

    def _discard_cached_stock_name(self, stock_code: str) -> None:
        self._ensure_concurrency_guards()
        with self._stock_name_cache_lock:
            self._stock_name_cache.pop(stock_code, None)

    @classmethod
    def _warn_bare_index_conflict(cls, target: AnalysisTarget) -> None:
        if target.asset_type != ParseStatus.STOCK or target.normalized_prefix is not None:
            return
        bare_code = target.normalized_code or (target.raw_input or "").strip()
        if (
            target.matched_index is None
            and bare_code not in cls._CN_INDEX_BARE_CODE_CONFLICTS
        ):
            return
        logger.warning(
            "[index routing] bare code %s has stock/index ambiguity, routing as stock",
            bare_code,
        )

    @staticmethod
    def _cn_index_provider_symbol(target: AnalysisTarget, fetcher_name: str) -> str:
        entry = target.matched_index
        if entry is None:
            return ""
        exchange = entry.exchange.upper()
        if exchange == "CSI":
            # CSI indices are only supported by AkShare (``csi{code}``); the
            # other providers in the fixed daily chain return an empty symbol
            # so the caller records an ``unsupported`` provider-run and skips.
            if fetcher_name == "AkshareFetcher":
                return f"csi{entry.bare_code}"
            return ""
        if exchange not in {"SH", "SZ"}:
            return ""
        if fetcher_name in {"TencentFetcher", "AkshareFetcher"}:
            return f"{exchange.lower()}{entry.bare_code}"
        if fetcher_name == "TickFlowFetcher":
            return f"{entry.bare_code}.{exchange}"
        if fetcher_name == "YfinanceFetcher":
            suffix = "SS" if exchange == "SH" else "SZ"
            return f"{entry.bare_code}.{suffix}"
        return ""

    @classmethod
    def _is_meaningful_cn_index_name(
        cls, name: Optional[str], target: AnalysisTarget
    ) -> bool:
        if not is_meaningful_stock_name(name, target.canonical_id):
            return False

        aliases = {target.canonical_id}
        entry = target.matched_index
        if entry is not None:
            if normalize_stock_code(str(name).strip()) == entry.bare_code:
                return False
            aliases.add(entry.bare_code)
            aliases.update(entry.aliases)
            display_code = (target.display_code or "").strip()
            registry_name = (entry.display_name or "").strip()
            # The parser currently uses display_code for the human label too.
            if display_code and (
                display_code != registry_name
                or normalize_stock_code(display_code) == entry.bare_code
            ):
                aliases.add(display_code)
            for source_name in cls._CN_INDEX_DAILY_SOURCE_ORDER:
                aliases.add(cls._cn_index_provider_symbol(target, source_name))

        candidate = str(name).strip().upper()
        code_aliases = {
            str(alias).strip().upper()
            for alias in aliases
            if alias is not None and str(alias).strip()
        }
        return candidate not in code_aliases

    def _get_cn_index_daily_data(
        self,
        target: AnalysisTarget,
        start_date: Optional[str],
        end_date: Optional[str],
        days: int,
        min_records: Optional[int] = None,
        contiguous: bool = False,
    ) -> Tuple[pd.DataFrame, str]:
        candidates = _DailyHistoryCandidates(min_records, end_date, days, contiguous)
        source_order = self._CN_INDEX_DAILY_SOURCE_ORDER
        fetchers_by_name = {
            fetcher.name: fetcher for fetcher in self._get_fetchers_snapshot()
        }
        errors: List[str] = []
        request_start = time.time()

        for index, source_name in enumerate(source_order):
            fallback_to = source_order[index + 1] if index + 1 < len(source_order) else None
            fetcher = fetchers_by_name.get(source_name)
            provider_symbol = self._cn_index_provider_symbol(target, source_name)

            if not provider_symbol:
                reason = (
                    "unsupported index provider symbol: "
                    f"{target.canonical_id} -> {source_name}"
                )
                record_provider_run(
                    data_type="daily_data",
                    provider=source_name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=0,
                    error_type="unsupported",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index source unsupported %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    reason,
                )
                errors.append(f"[{source_name}] {reason}")
                continue

            if fetcher is None or not self._is_fetcher_available(
                fetcher, capability="daily_data"
            ):
                reason = "数据源未配置或暂不可用"
                log_reason = "data source not configured or temporarily unavailable"
                record_provider_run(
                    data_type="daily_data",
                    provider=source_name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=0,
                    error_type="unavailable",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index source failed %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    log_reason,
                )
                errors.append(f"[{source_name}] {log_reason}")
                continue

            if not self._is_daily_source_available(fetcher, "cn_index"):
                reason = self._daily_source_unavailable_error(fetcher)
                record_provider_run(
                    data_type="daily_data",
                    provider=source_name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=0,
                    error_type="CircuitOpen",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index source failed %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    "circuit breaker open",
                )
                errors.append(f"[{source_name}] (CircuitOpen) circuit breaker open")
                continue

            attempt_start = time.time()
            try:
                logger.info(
                    "[index source attempt %d/%d] [%s] %s -> %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    provider_symbol,
                )
                record_provider_run_started(
                    data_type="daily_data",
                    provider=source_name,
                    operation="get_daily_data",
                )
                df = self._call_fetcher_method(
                    fetcher,
                    "get_daily_data",
                    stock_code=provider_symbol,
                    start_date=start_date,
                    end_date=end_date,
                    days=days,
                )
                duration_ms = int((time.time() - attempt_start) * 1000)
                if df is not None and not df.empty:
                    record_provider_run(
                        data_type="daily_data",
                        provider=source_name,
                        operation="get_daily_data",
                        success=True,
                        latency_ms=duration_ms,
                        record_count=len(df),
                    )
                    self._record_daily_source_success(fetcher, "cn_index")
                    logger.info(
                        "[index source complete] %s fetched via [%s]: rows=%d, elapsed=%.2fs",
                        target.canonical_id,
                        source_name,
                        len(df),
                        time.time() - request_start,
                    )
                    if candidates.consider(df, source_name):
                        return df, source_name
                    continue

                reason = "empty result"
                record_provider_run(
                    data_type="daily_data",
                    provider=source_name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=duration_ms,
                    error_type="empty",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                if df is not None and df.empty:
                    self._record_daily_source_success(fetcher, "cn_index")
                else:
                    self._record_daily_source_failure(fetcher, "cn_index", reason)
                logger.warning(
                    "[index source failed %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    reason,
                )
                errors.append(f"[{source_name}] {reason}")
            except Exception as exc:
                error_type, error_reason = summarize_exception(exc)
                duration_ms = int((time.time() - attempt_start) * 1000)
                record_provider_run(
                    data_type="daily_data",
                    provider=source_name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=duration_ms,
                    error_type=error_type,
                    error_message=error_reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                self._record_daily_source_failure(
                    fetcher, "cn_index", exc
                )
                logger.warning(
                    "[index source failed %d/%d] [%s] %s: error_type=%s, reason=%s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    error_type,
                    error_reason,
                )
                errors.append(f"[{source_name}] ({error_type}) {error_reason}")

        if candidates.best is not None:
            return candidates.best
        logger.error(
            "[index source exhausted] %s all index daily sources failed: elapsed=%.2fs; %s",
            target.canonical_id,
            time.time() - request_start,
            "; ".join(errors) or "no available data source",
        )
        return pd.DataFrame(columns=STANDARD_COLUMNS), ""

    def _get_cn_index_realtime_quote(
        self,
        target: AnalysisTarget,
        *,
        log_final_failure: bool = True,
    ):
        """Fetch a realtime quote for a registered CN index via a fixed chain.

        Chain (Story 1.5):
        1. Tencent via AkshareFetcher (``sh000016``/``sz399001`` prefixed symbol)
        2. Sina via AkshareFetcher (same prefixed symbol)
        3. Eastmoney single-stock secid via EfinanceFetcher (SH/SZ/CSI)
        4. TickFlow (``000016.SH`` symbol; SH/SZ only)

        The explicit index identity is preserved end-to-end: provider symbols
        are derived from the registry entry, never from ``normalize_stock_code``,
        so ``sh000016`` can never degrade into the stock ``000016`` path.
        """
        fetchers_by_name = {
            fetcher.name: fetcher for fetcher in self._get_fetchers_snapshot()
        }
        errors: List[str] = []
        request_start = time.time()
        source_order = self._CN_INDEX_REALTIME_SOURCE_ORDER

        for index, (source_name, source_kind) in enumerate(source_order):
            fallback_to = (
                source_order[index + 1][0] if index + 1 < len(source_order) else None
            )
            fetcher = fetchers_by_name.get(source_name)
            provider_symbol = self._cn_index_realtime_provider_symbol(
                target, source_name, source_kind
            )

            if not provider_symbol:
                reason = (
                    "unsupported index provider symbol: "
                    f"{target.canonical_id} -> {source_name}"
                )
                record_provider_run(
                    data_type="realtime_quote",
                    provider=source_name,
                    operation="get_realtime_quote",
                    success=False,
                    latency_ms=0,
                    error_type="unsupported",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index realtime unsupported %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    reason,
                )
                errors.append(f"[{source_name}] {reason}")
                continue

            if fetcher is None or not self._is_fetcher_available(
                fetcher, capability="realtime_quote"
            ):
                reason = "数据源未配置或暂不可用"
                log_reason = "data source not configured or temporarily unavailable"
                record_provider_run(
                    data_type="realtime_quote",
                    provider=source_name,
                    operation="get_realtime_quote",
                    success=False,
                    latency_ms=0,
                    error_type="unavailable",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index realtime failed %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    log_reason,
                )
                errors.append(f"[{source_name}] {log_reason}")
                continue

            attempt_start = time.time()
            try:
                logger.info(
                    "[index realtime attempt %d/%d] [%s] %s -> %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    provider_symbol,
                )
                record_provider_run_started(
                    data_type="realtime_quote",
                    provider=source_name,
                    operation="get_realtime_quote",
                )
                if source_kind == "index":
                    quote = self._call_fetcher_method(
                        fetcher,
                        "get_index_realtime_quote",
                        target.canonical_id,
                    )
                elif source_kind == "tickflow":
                    quote = self._call_fetcher_method(
                        fetcher,
                        "get_realtime_quote",
                        provider_symbol,
                    )
                else:
                    quote = self._call_fetcher_method(
                        fetcher,
                        "get_realtime_quote",
                        provider_symbol,
                        source=source_kind,
                    )
                duration_ms = int((time.time() - attempt_start) * 1000)
                if quote is not None and not self._quote_matches_target(quote, target, provider_symbol):
                    raise ValueError("Index realtime provider returned another target")
                if quote is not None and quote.has_basic_data():
                    record_provider_run(
                        data_type="realtime_quote",
                        provider=source_name,
                        operation="get_realtime_quote",
                        success=True,
                        latency_ms=duration_ms,
                        record_count=1,
                    )
                    logger.info(
                        "[index realtime complete] %s fetched via [%s]: elapsed=%.2fs",
                        target.canonical_id,
                        source_name,
                        time.time() - request_start,
                    )
                    from src.config import get_config as _get_config_safe

                    return self._enrich_realtime_quote(
                        quote,
                        realtime_cache_ttl=getattr(
                            _get_config_safe(), "realtime_cache_ttl", None
                        ),
                    )

                reason = "empty or incomplete quote"
                record_provider_run(
                    data_type="realtime_quote",
                    provider=source_name,
                    operation="get_realtime_quote",
                    success=False,
                    latency_ms=duration_ms,
                    error_type="empty",
                    error_message=reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index realtime failed %d/%d] [%s] %s: %s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    reason,
                )
                errors.append(f"[{source_name}] {reason}")
            except Exception as exc:
                error_type, error_reason = summarize_exception(exc)
                duration_ms = int((time.time() - attempt_start) * 1000)
                record_provider_run(
                    data_type="realtime_quote",
                    provider=source_name,
                    operation="get_realtime_quote",
                    success=False,
                    latency_ms=duration_ms,
                    error_type=error_type,
                    error_message=error_reason,
                    fallback_to=fallback_to,
                    record_count=0,
                )
                logger.warning(
                    "[index realtime failed %d/%d] [%s] %s: error_type=%s, reason=%s",
                    index + 1,
                    len(source_order),
                    source_name,
                    target.canonical_id,
                    error_type,
                    error_reason,
                )
                errors.append(f"[{source_name}] ({error_type}) {error_reason}")

        if log_final_failure:
            logger.warning(
                "[index realtime exhausted] %s all index realtime sources failed: elapsed=%.2fs; %s",
                target.canonical_id,
                time.time() - request_start,
                "; ".join(errors) or "no available data source",
            )
        return None

    @classmethod
    def _cn_index_realtime_provider_symbol(
        cls,
        target: AnalysisTarget,
        fetcher_name: str,
        source_kind: str,
    ) -> str:
        """Derive the provider symbol for the CN index realtime chain."""
        entry = target.matched_index
        if entry is None:
            return ""
        exchange = entry.exchange.upper()
        if exchange == "CSI":
            # CSI indices are only supported by the Eastmoney single-stock
            # secid endpoint (EfinanceFetcher); other providers return an
            # empty symbol so the caller records ``unsupported`` and skips.
            if fetcher_name == "EfinanceFetcher" and source_kind == "index":
                return target.canonical_id
            return ""
        if exchange not in {"SH", "SZ"}:
            return ""
        if fetcher_name == "AkshareFetcher" and source_kind in ("tencent", "sina"):
            return f"{exchange.lower()}{entry.bare_code}"
        if fetcher_name == "EfinanceFetcher" and source_kind == "index":
            return target.canonical_id
        if fetcher_name == "TickFlowFetcher" and source_kind == "tickflow":
            return f"{entry.bare_code}.{exchange}"
        return ""

    def _get_cn_index_name(self, target: AnalysisTarget) -> str:
        cache_key = target.canonical_id
        entry = target.matched_index
        display_name = entry.display_name if entry is not None else ""
        if self._is_meaningful_cn_index_name(display_name, target):
            return self._cache_stock_name(cache_key, display_name) or display_name

        cached_name = self._get_cached_stock_name(cache_key)
        if cached_name is not None:
            if self._is_meaningful_cn_index_name(cached_name, target):
                return cached_name
            self._discard_cached_stock_name(cache_key)

        fetchers_by_name = {
            fetcher.name: fetcher for fetcher in self._get_fetchers_snapshot()
        }
        for source_name in self._CN_INDEX_NAME_SOURCE_ORDER:
            provider_symbol = self._cn_index_provider_symbol(target, source_name)
            if not provider_symbol:
                logger.warning(
                    "[index name] [%s] unsupported provider symbol: %s",
                    source_name,
                    cache_key,
                )
                continue
            fetcher = fetchers_by_name.get(source_name)
            if (
                fetcher is None
                or not hasattr(fetcher, "get_stock_name")
                or not self._is_fetcher_available(fetcher, capability="stock_name")
            ):
                logger.warning(
                    "[index name] [%s] not configured or unavailable: %s",
                    source_name,
                    cache_key,
                )
                continue
            try:
                name = self._call_fetcher_method(
                    fetcher, "get_stock_name", provider_symbol
                )
            except Exception as exc:
                logger.warning(
                    "[index name] [%s] failed to fetch %s: %s",
                    source_name,
                    cache_key,
                    exc,
                )
                continue
            if self._is_meaningful_cn_index_name(name, target):
                self._cache_stock_name(cache_key, name)
                logger.info(
                    "[index name] fetched from %s: %s -> %s",
                    source_name,
                    cache_key,
                    name,
                )
                return name
            logger.warning(
                "[index name] [%s] empty result for %s",
                source_name,
                cache_key,
            )

        static_name = STOCK_NAME_MAP.get(cache_key)
        if static_name and self._is_meaningful_cn_index_name(static_name, target):
            self._cache_stock_name(cache_key, static_name)
            logger.info(
                "[index name] resolved from static mapping: %s -> %s",
                cache_key,
                static_name,
            )
            return static_name

        logger.warning("[index name] failed to resolve name for %s from all sources", cache_key)
        return cache_key

    def _get_tickflow_fetcher(self):
        """Lazily create a TickFlow fetcher for market-review-only calls."""
        from src.config import get_config

        config = get_config()
        api_key = (getattr(config, "tickflow_api_key", None) or "").strip()

        if not hasattr(self, "_tickflow_lock") or self._tickflow_lock is None:
            self._tickflow_lock = RLock()

        with self._tickflow_lock:
            current_fetcher = getattr(self, "_tickflow_fetcher", None)
            current_key = getattr(self, "_tickflow_api_key", None)

            if not api_key:
                if current_fetcher is not None and hasattr(current_fetcher, "close"):
                    try:
                        current_fetcher.close()
                    except Exception as exc:
                        logger.debug("[TickFlowFetcher] failed to close previous instance: %s", exc)
                self._tickflow_fetcher = None
                self._tickflow_api_key = None
                return None

            configured_fetcher = self._get_fetcher_by_name("TickFlowFetcher")
            if configured_fetcher is not None:
                return configured_fetcher

            if current_fetcher is not None and current_key == api_key:
                return current_fetcher

            if current_fetcher is not None and hasattr(current_fetcher, "close"):
                try:
                    current_fetcher.close()
                except Exception as exc:
                    logger.debug("[TickFlowFetcher] failed to close instance during switch: %s", exc)

            try:
                from .tickflow_fetcher import TickFlowFetcher

                fetcher = TickFlowFetcher(
                    api_key=api_key,
                    kline_adjust=getattr(config, "tickflow_kline_adjust", "none"),
                    batch_daily_enabled=getattr(config, "tickflow_batch_daily_enabled", True),
                    batch_size=getattr(config, "tickflow_batch_size", 100),
                    priority=getattr(config, "tickflow_priority", 2),
                )
                self._tickflow_fetcher = fetcher
                self._tickflow_api_key = api_key
                return fetcher
            except Exception as exc:
                logger.warning("[TickFlowFetcher] initialization failed: %s", exc)
                self._tickflow_fetcher = None
                self._tickflow_api_key = None
                return None

    def close(self) -> None:
        """Best-effort release of manager-owned resources."""
        if not hasattr(self, "_tickflow_lock") or self._tickflow_lock is None:
            self._tickflow_lock = RLock()

        with self._tickflow_lock:
            current_fetcher = getattr(self, "_tickflow_fetcher", None)
            self._tickflow_fetcher = None
            self._tickflow_api_key = None

        if current_fetcher is not None and hasattr(current_fetcher, "close"):
            try:
                current_fetcher.close()
            except Exception as exc:
                logger.debug("[TickFlowFetcher] failed to close manager resource: %s", exc)

        # The HK Futu fundamental path lazily creates and caches its own
        # FutuFetcher (an OpenQuoteContext-backed connection) on
        # _futu_fundamental_fetcher; release it here so explicit close /
        # reload paths do not leak the OpenD connection.
        futu_fundamental_fetcher = getattr(self, "_futu_fundamental_fetcher", None)
        if futu_fundamental_fetcher is not None:
            self._futu_fundamental_fetcher = None
            close_futu = getattr(futu_fundamental_fetcher, "close", None)
            if callable(close_futu):
                try:
                    close_futu()
                except Exception as exc:
                    logger.debug("[FutuFetcher] failed to close manager resource: %s", exc)

        for fetcher in self._get_fetchers_snapshot():
            close = getattr(fetcher, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    logger.debug("[%s] close failed: %s", fetcher.name, exc)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            # Best-effort cleanup during interpreter shutdown.
            pass

    @staticmethod
    def _get_market_today(market: str) -> date:
        """Return the current calendar date in the target market's local timezone."""
        try:
            from src.core.trading_calendar import get_market_now

            return get_market_now(market).date()
        except Exception:
            if market == "cn":
                return datetime.now(timezone(timedelta(hours=8))).date()
            return datetime.now().date()

    def _call_fundamental_bundle(
        self,
        stock_code: str,
        *,
        reference_date: date,
    ) -> Any:
        fn = self._fundamental_adapter.get_fundamental_bundle
        try:
            params = inspect.signature(fn).parameters
            accepts_ref_date = "reference_date" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_ref_date = False
        if accepts_ref_date:
            return fn(stock_code, reference_date=reference_date)
        return fn(stock_code)

    def _get_fundamental_cache_key(
        self,
        stock_code: str,
        budget_seconds: Optional[float] = None,
        *,
        market_date: Optional[date] = None,
    ) -> str:
        """生成基本面缓存 key（包含市场日期与预算分桶，避免跨市场日倒计时陈旧与低预算污染高预算请求）。"""
        normalized_code = normalize_stock_code(stock_code)
        if isinstance(market_date, datetime):
            resolved_date = market_date.date()
        elif isinstance(market_date, date):
            resolved_date = market_date
        else:
            resolved_date = self._get_market_today(_market_tag(normalized_code))
        date_token = resolved_date.isoformat()
        if budget_seconds is None:
            return f"{normalized_code}|date={date_token}|budget=default"
        try:
            budget = max(0.0, float(budget_seconds))
        except (TypeError, ValueError):
            budget = 0.0
        # 100ms bucket to balance cache reuse and scenario isolation.
        budget_bucket = int(round(budget * 10))
        return f"{normalized_code}|date={date_token}|budget={budget_bucket}"

    def _prune_fundamental_cache(self, ttl_seconds: int, max_entries: int) -> None:
        """Prune expired and overflow fundamental cache items."""
        with self._fundamental_cache_lock:
            if not self._fundamental_cache:
                return

            now_ts = time.time()
            if ttl_seconds > 0:
                cache_items = list(self._fundamental_cache.items())
                expired_keys = [
                    key
                    for key, value in cache_items
                    if now_ts - float(value.get("ts", 0)) > ttl_seconds
                ]
                for key in expired_keys:
                    self._fundamental_cache.pop(key, None)

            if max_entries > 0 and len(self._fundamental_cache) > max_entries:
                overflow = len(self._fundamental_cache) - max_entries
                sorted_items = sorted(
                    list(self._fundamental_cache.items()),
                    key=lambda item: float(item[1].get("ts", 0)),
                )
                for key, _ in sorted_items[:overflow]:
                    self._fundamental_cache.pop(key, None)

    @staticmethod
    def _try_scalar_isna(value: Any, context: str) -> Optional[bool]:
        """Return scalar ``pd.isna`` result, or ``None`` when callers should use fallback logic."""
        if isinstance(value, (dict, list, tuple, set, pd.DataFrame, pd.Series, pd.Index)):
            return None

        if isinstance(value, np.ndarray):
            if value.ndim != 0:
                return None
            value = value.item()

        try:
            isna_result = pd.isna(value)
        except (TypeError, ValueError) as exc:
            if hasattr(value, "__array__"):
                logger.debug(
                    "[%s] pd.isna failed for array-like object; re-raise: value_type=%s error_type=%s",
                    context,
                    type(value).__name__,
                    type(exc).__name__,
                )
                raise
            logger.debug(
                "[%s] pd.isna fallback: value_type=%s error_type=%s",
                context,
                type(value).__name__,
                type(exc).__name__,
            )
            return None

        if isinstance(isna_result, (bool, np.bool_)):
            return bool(isna_result)

        if isinstance(isna_result, np.ndarray):
            if isna_result.ndim == 0:
                return bool(isna_result.item())
            logger.debug(
                "[%s] pd.isna returned non-scalar result: value_type=%s result_type=%s",
                context,
                type(value).__name__,
                type(isna_result).__name__,
            )
            return None

        logger.debug(
            "[%s] pd.isna returned unexpected result type: value_type=%s result_type=%s",
            context,
            type(value).__name__,
            type(isna_result).__name__,
        )
        return None

    @staticmethod
    def _is_missing_board_value(value: Any) -> bool:
        """Return True when a board field value should be treated as missing."""
        if value is None:
            return True
        is_missing = DataFetcherManager._try_scalar_isna(value, "board_value")
        if is_missing is True:
            return True
        text = str(value).strip()
        return text == "" or text.lower() in {"nan", "none", "null", "na", "n/a"}

    @staticmethod
    def _normalize_belong_boards(raw_data: Any) -> List[Dict[str, Any]]:
        """Normalize belong-board results from heterogeneous providers."""
        if DataFetcherManager._is_missing_board_value(raw_data):
            return []

        normalized: List[Dict[str, Any]] = []
        dedupe = set()

        if isinstance(raw_data, pd.DataFrame):
            if raw_data.empty:
                return []
            name_col = next(
                (
                    col
                    for col in raw_data.columns
                    if str(col) in {"板块名称", "板块", "所属板块", "板块名", "name", "industry"}
                ),
                None,
            )
            code_col = next(
                (
                    col
                    for col in raw_data.columns
                    if str(col) in {"板块代码", "代码", "code"}
                ),
                None,
            )
            type_col = next(
                (
                    col
                    for col in raw_data.columns
                    if str(col) in {"板块类型", "类别", "type"}
                ),
                None,
            )
            if name_col is None:
                return []
            for _, row in raw_data.iterrows():
                board_name_raw = row.get(name_col, "")
                if DataFetcherManager._is_missing_board_value(board_name_raw):
                    continue
                board_name = str(board_name_raw).strip()
                if board_name in dedupe:
                    continue
                dedupe.add(board_name)
                item = {"name": board_name}
                if code_col is not None:
                    board_code_raw = row.get(code_col, "")
                    if not DataFetcherManager._is_missing_board_value(board_code_raw):
                        item["code"] = str(board_code_raw).strip()
                if type_col is not None:
                    board_type_raw = row.get(type_col, "")
                    if not DataFetcherManager._is_missing_board_value(board_type_raw):
                        item["type"] = str(board_type_raw).strip()
                normalized.append(item)
            return normalized

        if isinstance(raw_data, dict):
            raw_data = [raw_data]

        if isinstance(raw_data, (list, tuple, set)):
            for item in raw_data:
                if isinstance(item, dict):
                    board_name_raw = (
                        item.get("name")
                        or item.get("board_name")
                        or item.get("板块名称")
                        or item.get("板块")
                        or item.get("所属板块")
                        or item.get("板块名")
                        or item.get("industry")
                        or item.get("行业")
                    )
                    if DataFetcherManager._is_missing_board_value(board_name_raw):
                        continue
                    board_name = str(board_name_raw).strip()
                    if board_name in dedupe:
                        continue
                    dedupe.add(board_name)
                    normalized_item: Dict[str, Any] = {"name": board_name}
                    code_raw = (
                        item.get("code")
                        or item.get("板块代码")
                        or item.get("代码")
                    )
                    if not DataFetcherManager._is_missing_board_value(code_raw):
                        normalized_item["code"] = str(code_raw).strip()
                    type_raw = (
                        item.get("type")
                        or item.get("板块类型")
                        or item.get("类别")
                    )
                    if not DataFetcherManager._is_missing_board_value(type_raw):
                        normalized_item["type"] = str(type_raw).strip()
                    normalized.append(normalized_item)
                    continue
                if DataFetcherManager._is_missing_board_value(item):
                    continue
                board_name = str(item).strip()
                if board_name in dedupe:
                    continue
                dedupe.add(board_name)
                normalized.append({"name": board_name})
            return normalized

        if not DataFetcherManager._is_missing_board_value(raw_data):
            board_name = str(raw_data).strip()
            return [{"name": board_name}]
        return []
    
    def _init_default_fetchers(self) -> None:
        """
        初始化默认数据源列表

        优先级动态调整逻辑：
        - 如果配置了 TUSHARE_TOKEN：实例化 TushareFetcher，并按其内部逻辑提升优先级
        - 如果配置了 Longbridge OAuth 或 Legacy 凭据：实例化 LongbridgeFetcher 作为美股/港股兜底
        - 未配置的可选数据源不实例化，避免在批量拉取时反复探测无效源
        - 默认优先级：
          0. EfinanceFetcher (Priority 0) - 最高优先级
          1. AkshareFetcher (Priority 1)
          2. PytdxFetcher (Priority 2) - 通达信
          3. BaostockFetcher (Priority 3)
          4. YfinanceFetcher (Priority 4)
          5. TencentFetcher (Priority 5) - 未配置 HiThink 时，内置 A 股日线源的最后一家
        - 配置 HITHINK_FINANCE_API_KEY 时，HiThinkFetcher 固定优先级 100，默认排在腾讯之后；其他源优先级大于 100 时排到它前面
        """
        from src.config import get_config
        from .efinance_fetcher import EfinanceFetcher
        from .tencent_fetcher import TencentFetcher
        from .akshare_fetcher import AkshareFetcher
        from .tushare_fetcher import TushareFetcher
        from .tickflow_fetcher import TickFlowFetcher
        from .tickplus_fetcher import TickPlusFetcher
        from .pytdx_fetcher import PytdxFetcher
        from .baostock_fetcher import BaostockFetcher
        from .yfinance_fetcher import YfinanceFetcher
        from .longbridge_fetcher import LongbridgeFetcher
        from .futu_fetcher import FutuFetcher
        config = get_config()
        # 创建所有数据源实例（优先级在各 Fetcher 的 __init__ 中确定）
        efinance = EfinanceFetcher()
        tencent = TencentFetcher()
        akshare = AkshareFetcher()
        pytdx = PytdxFetcher()      # 通达信数据源（可配 PYTDX_HOST/PYTDX_PORT）
        baostock = BaostockFetcher()
        yfinance = YfinanceFetcher()
        optional_fetchers: List[BaseFetcher] = []

        tushare_token = (getattr(config, "tushare_token", None) or "").strip()
        if tushare_token:
            optional_fetchers.append(TushareFetcher())  # 会根据 Token 配置自动调整优先级
        else:
            logger.debug("[data source init] skip unconfigured TushareFetcher")

        tickflow_api_key = (getattr(config, "tickflow_api_key", None) or "").strip()
        if tickflow_api_key:
            optional_fetchers.append(
                TickFlowFetcher(
                    api_key=tickflow_api_key,
                    kline_adjust=getattr(config, "tickflow_kline_adjust", "none"),
                    batch_daily_enabled=getattr(config, "tickflow_batch_daily_enabled", True),
                    batch_size=getattr(config, "tickflow_batch_size", 100),
                    priority=getattr(config, "tickflow_priority", 2),
                )
            )
        else:
            logger.debug("[data source init] skip TickFlowFetcher because TICKFLOW_API_KEY is not configured")

        mx_apikey = getattr(config, "mx_apikey", None)
        if not isinstance(mx_apikey, str):
            mx_apikey = ""
        mx_apikey = mx_apikey.strip()
        if mx_apikey:
            from .miaoxiang_fetcher import MiaoxiangFetcher

            optional_fetchers.append(
                MiaoxiangFetcher(
                    api_key=mx_apikey,
                    priority=getattr(config, "mx_priority", 6),
                )
            )
        else:
            logger.debug("[data source init] skip MiaoxiangFetcher because MX_APIKEY is not configured")

        if LongbridgeFetcher.has_configured_credentials(config):
            optional_fetchers.append(LongbridgeFetcher())  # 长桥（美股/港股兜底，懒加载）
        else:
            logger.debug("[data source init] skip unconfigured LongbridgeFetcher")

        if FutuFetcher.has_configured_endpoint():
            optional_fetchers.append(FutuFetcher())  # 富途（港股，依赖 OpenD）
        else:
            logger.debug("[data source init] skip unconfigured FutuFetcher")

        finnhub_api_key = (getattr(config, "finnhub_api_key", None) or "").strip()
        if finnhub_api_key:
            from .finnhub_fetcher import FinnhubFetcher
            optional_fetchers.append(FinnhubFetcher())
        else:
            logger.debug("[data source init] skip unconfigured FinnhubFetcher")

        alphavantage_api_key = (getattr(config, "alphavantage_api_key", None) or "").strip()
        if alphavantage_api_key:
            from .alphavantage_fetcher import AlphaVantageFetcher
            optional_fetchers.append(AlphaVantageFetcher())
        else:
            logger.debug("[data source init] skip unconfigured AlphaVantageFetcher")

        # 初始化数据源列表
        self._ensure_concurrency_guards()
        with self._fetchers_lock:
            tickplus_key = (getattr(config, "tickplus_api_key", None) or "").strip()
            hithink_key = (getattr(config, "hithink_finance_api_key", None) or "").strip()
            hithink_fetchers = []
            if hithink_key:
                from .hithink_fetcher import HiThinkFetcher
                hithink_fetchers.append(HiThinkFetcher(hithink_key))
            else:
                logger.debug("[data source init] skip unconfigured HiThinkFetcher")
            self._fetchers = [
                *([TickPlusFetcher(tickplus_key, getattr(config, "tickplus_priority", 0))] if tickplus_key else []),
                efinance,
                akshare,
                pytdx,
                baostock,
                yfinance,
                tencent,
                *optional_fetchers,
                *hithink_fetchers,
            ]

            # 按优先级排序（Tushare 如果配置了 Token 且初始化成功，优先级为 0）
            self._fetchers.sort(key=lambda f: f.priority)
            self._refresh_fetcher_indexes_locked()

        # 构建优先级说明
        priority_info = ", ".join([f"{f.name}(P{f.priority})" for f in self._get_fetchers_snapshot()])
        logger.info(f"Initialized {len(self._fetchers)} data source(s) (by priority): {priority_info}")
    
    def add_fetcher(self, fetcher: BaseFetcher) -> None:
        """添加数据源并重新排序"""
        self._ensure_concurrency_guards()
        with self._fetchers_lock:
            self._fetchers.append(fetcher)
            self._fetchers.sort(key=lambda f: f.priority)
            self._refresh_fetcher_indexes_locked()
    
    def get_daily_data(
        self, 
        stock_code: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: int = 30,
        *,
        analysis_target: Optional[AnalysisTarget] = None,
        daily_validator: Optional[Callable[[pd.DataFrame], None]] = None,
        min_records: Optional[int] = None,
        contiguous: bool = False,
    ) -> Tuple[pd.DataFrame, str]:
        """
        获取日线数据（自动切换数据源）
        
        故障切换策略：
        1. 美股指数/美股股票直接路由到 YfinanceFetcher
        2. 当前注册表已识别的 A 股指数使用固定指数数据源链
        3. 其他代码从最高优先级数据源开始尝试
        4. 捕获异常后自动切换到下一个并记录失败原因
        5. 指数全源失败返回标准空结果；非指数全源失败抛出详细异常
        
        Args:
            stock_code: 股票代码
            start_date: 开始日期
            end_date: 结束日期
            days: 获取天数
            min_records: 可选日线目标条数，不足时继续尝试其他源，优先保留覆盖更完整的短历史，同等覆盖时取最新。
            contiguous: 均线按连续有效收盘价计数，量化因子按窗口内有效收盘价总数计数。
            daily_validator: 可选校验回调。拿到非空结果后调用，抛异常视为该数据源
                不适合本次消费者，继续尝试下一个源（不计入数据源健康度）。
            
        Returns:
            Tuple[DataFrame, str]: (数据, 成功的数据源名称)
            
        Raises:
            DataFetchError: 非指数代码的所有数据源都失败时抛出
        """
        from .us_index_mapping import is_us_index_code, is_us_stock_code

        raw_stock_code = (stock_code or "").strip()
        # Strict Chat's history loader already validated this immutable target;
        # do not reclassify it through a registry that can change mid-call.
        if analysis_target is not None and analysis_target.raw_input != raw_stock_code:
            raise ValueError("Daily history identity does not match the requested code")
        target = analysis_target if analysis_target is not None else parse_analysis_target(raw_stock_code)
        self._warn_bare_index_conflict(target)
        if target.asset_type == ParseStatus.UNSUPPORTED:
            reason = target.unsupported_reason or "unsupported analysis target"
            raise DataFetchError(f"{raw_stock_code}: {reason}")
        if target.asset_type == ParseStatus.INDEX:
            return self._get_cn_index_daily_data(
                target,
                start_date=start_date,
                end_date=end_date,
                days=days,
                min_records=min_records,
                contiguous=contiguous,
            )

        candidates = _DailyHistoryCandidates(min_records, end_date, days, contiguous)
        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)

        fetchers = self._get_fetchers_snapshot()
        errors = []
        request_start = time.time()

        # 快速路径：美股使用专用数据源路由；港股先过滤不支持港股日线的数据源
        #   - 配置长桥凭据后: Longbridge 为首选, YFinance/AkShare 兜底
        #   - 未配置长桥:     YFinance 为首选（美股）, 通用 fetcher 循环（港股）
        #   - 美股指数:       始终 YFinance 为首选（Longbridge 不提供指数K线）
        is_us_index = is_us_index_code(stock_code)
        is_us = is_us_index or is_us_stock_code(stock_code)
        is_hk = (not is_us) and _is_hk_market(stock_code)
        is_jp = (not is_us) and (not is_hk) and _is_jp_market(stock_code)
        is_kr = (not is_us) and (not is_hk) and _is_kr_market(stock_code)
        is_tw = (not is_us) and (not is_hk) and _is_tw_market(stock_code)
        market = _market_tag(stock_code)
        if market != "cn":
            fetchers = self._filter_daily_fetchers_for_market(fetchers, market)
        fetchers = self._filter_fetchers_by_capability(fetchers, capability="daily_data")
        total_fetchers = len(fetchers)

        if total_fetchers == 0:
            market_label = "美股指数" if is_us_index else "美股" if is_us else "港股" if is_hk else "台股" if is_tw else "A股"
            error_summary = f"{market_label} {stock_code} 获取失败:\n暂无可用数据源"
            logger.error(
                "[data source exhausted] %s fetch failed: no available data source",
                stock_code,
            )
            raise DataFetchError(error_summary)

        # 美股（含美股指数）使用专用路由；港股走下方通用数据源循环
        # Failover chain: Finnhub(P2) -> AlphaVantage(P3) -> Yfinance(P4) -> Longbridge(P5)
        # When Longbridge preferred: Longbridge -> Finnhub -> AlphaVantage -> Yfinance
        if is_us:
            prefer_lb = self._longbridge_preferred(capability="daily_data") and not is_us_index
            if is_us_index:
                # 指数始终 YFinance 首选（Longbridge 不提供指数K线）
                source_order = ["YfinanceFetcher", "FinnhubFetcher"]
            elif prefer_lb:
                source_order = ["LongbridgeFetcher", "FinnhubFetcher", "AlphaVantageFetcher", "YfinanceFetcher"]
            else:
                source_order = ["FinnhubFetcher", "AlphaVantageFetcher", "YfinanceFetcher", "LongbridgeFetcher"]
            # Futu(OpenD) 只在已配置 endpoint 时进入美股日 K 链路，且不占用锚定首位：
            # 它的位置由 FUTU_PRIORITY(默认 2) 与其它源的数值优先级共同决定，
            # 未配置 OpenD 的存量用户(如仅 Longbridge+YFinance)链路完全不变。
            if not is_us_index and self._futu_realtime_enabled():
                source_order.append("FutuFetcher")
            # 消费各数据源当前优先级(含 *_PRIORITY 环境变量):默认优先级与内置链路一致,
            # 单项调整(如 YFINANCE_PRIORITY=0)即时生效;指数/Longbridge preferred 的锚定首选不被普通优先级覆盖
            pin_first = bool(is_us_index or prefer_lb)
            source_order = self._order_us_sources_by_priority(source_order, pin_first=pin_first)
            market_label = "美股指数" if is_us_index else "美股"
            log_market_label = "US index" if is_us_index else "US"

            for order_index, src_name in enumerate(source_order):
                fallback_to = (
                    source_order[order_index + 1]
                    if order_index + 1 < len(source_order)
                    else None
                )
                for attempt, fetcher in enumerate(fetchers, start=1):
                    if fetcher.name != src_name:
                        continue
                    if not self._is_daily_source_available(fetcher, market):
                        errors.append(self._daily_source_unavailable_error(fetcher))
                        break
                    attempt_start = time.time()
                    try:
                        role = "primary" if src_name == source_order[0] else "fallback"
                        logger.info(
                            f"[data source attempt {attempt}/{total_fetchers}] [{fetcher.name}] "
                            f"{log_market_label} {stock_code} {role} route..."
                        )
                        record_provider_run_started(
                            data_type="daily_data",
                            provider=fetcher.name,
                            operation="get_daily_data",
                        )
                        df = self._call_fetcher_method(
                            fetcher,
                            "get_daily_data",
                            stock_code=stock_code,
                            start_date=start_date,
                            end_date=end_date,
                            days=days,
                        )
                        if df is not None and not df.empty:
                            duration_ms = int((time.time() - attempt_start) * 1000)
                            record_provider_run(
                                data_type="daily_data",
                                provider=fetcher.name,
                                operation="get_daily_data",
                                success=True,
                                latency_ms=duration_ms,
                                record_count=len(df),
                            )
                            elapsed = time.time() - request_start
                            logger.info(
                                f"[data source complete] {stock_code} fetched via [{fetcher.name}]: "
                                f"rows={len(df)}, elapsed={elapsed:.2f}s"
                            )
                            self._record_daily_source_success(fetcher, market)
                            if candidates.consider(df, fetcher.name):
                                return df, fetcher.name
                            break
                        duration_ms = int((time.time() - attempt_start) * 1000)
                        record_provider_run(
                            data_type="daily_data",
                            provider=fetcher.name,
                            operation="get_daily_data",
                            success=False,
                            latency_ms=duration_ms,
                            error_type="empty",
                            error_message="empty result",
                            fallback_to=fallback_to,
                            record_count=0,
                        )
                        if df is not None and df.empty:
                            self._record_daily_source_success(fetcher, market)
                    except Exception as e:
                        error_type, error_reason = summarize_exception(e)
                        error_msg = f"[{fetcher.name}] ({error_type}) {error_reason}"
                        duration_ms = int((time.time() - attempt_start) * 1000)
                        record_provider_run(
                            data_type="daily_data",
                            provider=fetcher.name,
                            operation="get_daily_data",
                            success=False,
                            latency_ms=duration_ms,
                            error_type=error_type,
                            error_message=error_reason,
                            fallback_to=fallback_to,
                        )
                        logger.warning(
                            f"[data source failed {attempt}/{total_fetchers}] [{fetcher.name}] {stock_code}: "
                            f"error_type={error_type}, reason={error_reason}"
                        )
                        self._record_daily_source_failure(fetcher, market, e)
                        errors.append(error_msg)
                    break

            if candidates.best is not None:
                return candidates.best
            error_summary = f"{market_label} {stock_code} 获取失败:\n" + "\n".join(errors)
            elapsed = time.time() - request_start
            logger.error(
                "[data source exhausted] %s fetch failed: elapsed=%.2fs, error_count=%d",
                stock_code,
                elapsed,
                len(errors),
            )
            raise DataFetchError(error_summary)

        for attempt, fetcher in enumerate(fetchers, start=1):
            if not self._is_daily_source_available(fetcher, market):
                errors.append(self._daily_source_unavailable_error(fetcher))
                continue
            attempt_start = time.time()
            fallback_to = fetchers[attempt].name if attempt < total_fetchers else None
            try:
                logger.info(
                    f"[data source attempt {attempt}/{total_fetchers}] [{fetcher.name}] "
                    f"fetching {stock_code}..."
                )
                record_provider_run_started(
                    data_type="daily_data",
                    provider=fetcher.name,
                    operation="get_daily_data",
                )
                df = self._call_fetcher_method(
                    fetcher,
                    "get_daily_data",
                    stock_code=stock_code,
                    start_date=start_date,
                    end_date=end_date,
                    days=days
                )
                
                if df is not None and not df.empty:
                    if daily_validator is not None:
                        try:
                            daily_validator(df)
                        except Exception as exc:
                            # A consumer-specific rejection is not a provider
                            # outage: the provider answered fine, this consumer
                            # just cannot use the payload. Settle the run and the
                            # source health as a success, otherwise a rejected
                            # half-open probe stays half-open and later callers
                            # skip a source that is actually serving data.
                            _, error_reason = summarize_exception(exc)
                            duration_ms = int((time.time() - attempt_start) * 1000)
                            record_provider_run(
                                data_type="daily_data",
                                provider=fetcher.name,
                                operation="get_daily_data",
                                success=True,
                                latency_ms=duration_ms,
                                fallback_to=fallback_to,
                                record_count=len(df),
                            )
                            self._record_daily_source_success(fetcher, market)
                            logger.warning(
                                f"[data source rejected {attempt}/{total_fetchers}] [{fetcher.name}] "
                                f"{stock_code}: {error_reason}"
                            )
                            errors.append(f"[{fetcher.name}] (rejected) {error_reason}")
                            if attempt < total_fetchers:
                                next_fetcher = fetchers[attempt]
                                logger.info(
                                    f"[data source switch] {stock_code}: [{fetcher.name}] -> [{next_fetcher.name}]"
                                )
                            continue
                    duration_ms = int((time.time() - attempt_start) * 1000)
                    record_provider_run(
                        data_type="daily_data",
                        provider=fetcher.name,
                        operation="get_daily_data",
                        success=True,
                        latency_ms=duration_ms,
                        record_count=len(df),
                    )
                    elapsed = time.time() - request_start
                    logger.info(
                        f"[data source complete] {stock_code} fetched via [{fetcher.name}]: "
                        f"rows={len(df)}, elapsed={elapsed:.2f}s"
                    )
                    self._record_daily_source_success(fetcher, market)
                    if candidates.consider(df, fetcher.name):
                        return df, fetcher.name
                    continue
                duration_ms = int((time.time() - attempt_start) * 1000)
                record_provider_run(
                    data_type="daily_data",
                    provider=fetcher.name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=duration_ms,
                    error_type="empty",
                    error_message="empty result",
                    fallback_to=fallback_to,
                    record_count=0,
                )
                if df is not None and df.empty:
                    self._record_daily_source_success(fetcher, market)

            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                error_msg = f"[{fetcher.name}] ({error_type}) {error_reason}"
                duration_ms = int((time.time() - attempt_start) * 1000)
                record_provider_run(
                    data_type="daily_data",
                    provider=fetcher.name,
                    operation="get_daily_data",
                    success=False,
                    latency_ms=duration_ms,
                    error_type=error_type,
                    error_message=error_reason,
                    fallback_to=fallback_to,
                )
                logger.warning(
                    f"[data source failed {attempt}/{total_fetchers}] [{fetcher.name}] {stock_code}: "
                    f"error_type={error_type}, reason={error_reason}"
                )
                self._record_daily_source_failure(fetcher, market, e)
                errors.append(error_msg)
                if attempt < total_fetchers:
                    next_fetcher = fetchers[attempt]
                    logger.info(f"[data source switch] {stock_code}: [{fetcher.name}] -> [{next_fetcher.name}]")
                # 继续尝试下一个数据源
                continue
        
        if candidates.best is not None:
            return candidates.best
        # 所有数据源都失败
        error_summary = f"所有数据源获取 {stock_code} 失败:\n" + "\n".join(errors)
        elapsed = time.time() - request_start
        logger.error(
            "[data source exhausted] %s fetch failed: elapsed=%.2fs, error_count=%d",
            stock_code,
            elapsed,
            len(errors),
        )
        raise DataFetchError(error_summary)
    
    @property
    def available_fetchers(self) -> List[str]:
        """返回可用数据源名称列表"""
        return [f.name for f in self._get_fetchers_snapshot()]
    
    def prefetch_realtime_quotes(self, stock_codes: List[str]) -> int:
        """
        批量预取实时行情数据（在分析开始前调用）
        
        策略：
        1. 检查优先级中是否包含适合预取的数据源（efinance/akshare_em/tushare/tickplus/tickflow）
        2. 如果不包含，跳过预取（新浪/腾讯是单股票查询，无需预取）
        3. 如果自选股数量 >= 5 且使用可预取数据源，则预取填充缓存
        
        这样做的好处：
        - 使用新浪/腾讯时：每只股票独立查询，无全量拉取问题
        - 使用 efinance/东财/Tushare 时：预取一次，后续缓存命中
        - 使用 TickPlus / TickFlow 时：按当前自选股批量预取，避免逐股重复请求
        
        Args:
            stock_codes: 待分析的股票代码列表
            
        Returns:
            预取的股票数量（0 表示跳过预取）
        """
        # Normalize all codes, preserving explicit index identities
        # (``sh000016`` / ``csi930955``) so the prefetch never degrades an
        # index into the colliding stock bucket (Story 1.5).
        normalized_codes: List[str] = []
        for code in stock_codes:
            target = parse_analysis_target(code)
            if target.asset_type == ParseStatus.INDEX:
                normalized_codes.append(target.canonical_id)
            else:
                normalized_codes.append(normalize_stock_code(code))
        stock_codes = normalized_codes

        from src.config import get_config

        config = get_config()

        # Issue #455: PREFETCH_REALTIME_QUOTES=false 可禁用预取，避免全市场拉取
        if not getattr(config, "prefetch_realtime_quotes", True):
            logger.debug("[prefetch] component=realtime_prefetch action=skip reason=disabled")
            return 0

        # 如果实时行情被禁用，跳过预取
        if not config.enable_realtime_quote:
            logger.debug("[prefetch] component=realtime_prefetch action=skip reason=realtime_quote_disabled")
            return 0
        
        # 检查优先级中是否包含适合批量预取的数据源
        # efinance/akshare_em/tushare 通过一次调用填充全市场缓存；
        # tickplus / tickflow 只预取当前自选股，避免全市场请求。
        priority = config.realtime_source_priority.lower()
        prefetch_sources = ['efinance', 'akshare_em', 'tushare', 'tickplus', 'tickflow']
        
        # 如果优先级中前两个都不是可预取数据源，跳过预取
        # 因为新浪/腾讯是单股票查询，不需要预取
        priority_list = [s.strip() for s in priority.split(',')]
        first_prefetch_source_index = None
        for i, source in enumerate(priority_list):
            if source in prefetch_sources:
                first_prefetch_source_index = i
                break
        
        # 如果没有可预取数据源，或者它排在第 3 位之后，跳过预取
        if first_prefetch_source_index is None or first_prefetch_source_index >= 2:
            logger.info(
                "[prefetch] component=realtime_prefetch action=skip reason=no_early_prefetch_source priority=%s",
                priority,
            )
            return 0
        
        # 如果股票数量少于 5 个，不进行批量预取（逐个查询更高效）
        if len(stock_codes) < 5:
            logger.info(
                "[prefetch] component=realtime_prefetch action=skip reason=small_batch "
                "stock_count=%d threshold=5 prefetch_source=%s",
                len(stock_codes),
                priority_list[first_prefetch_source_index],
            )
            return 0
        
        prefetch_source = priority_list[first_prefetch_source_index]
        logger.info(
            "[prefetch] component=realtime_prefetch action=start stock_count=%d prefetch_source=%s first_code=%s",
            len(stock_codes),
            prefetch_source,
            stock_codes[0],
        )
        
        # TickPlus / TickFlow 使用当前标的的批量接口；其他源通过首次查询触发自身缓存。
        if prefetch_source in {"tickplus", "tickflow"}:
            fetcher_name = "TickPlusFetcher" if prefetch_source == "tickplus" else "TickFlowFetcher"
            fetcher = self._get_fetcher_by_name(fetcher_name, capability="realtime_quote")
            if fetcher is None or not hasattr(fetcher, "prefetch_realtime_quotes"):
                logger.info(
                    "[prefetch] component=realtime_prefetch action=skip reason=provider_unavailable"
                )
                return 0
            try:
                return int(
                    self._call_fetcher_method(
                        fetcher,
                        "prefetch_realtime_quotes",
                        stock_codes,
                        batch_size=100 if prefetch_source == "tickplus" else getattr(config, "tickflow_batch_size", 100),
                    )
                    or 0
                )
            except Exception as exc:
                logger.warning("[%s] realtime prefetch failed: %s", fetcher_name, exc)
                return 0

        try:
            # 用第一只股票触发全量拉取
            first_code = stock_codes[0]
            quote = self.get_realtime_quote(first_code)
            
            if quote:
                logger.info(
                    "[prefetch] component=realtime_prefetch action=complete status=success "
                    "stock_count=%d prefetch_source=%s",
                    len(stock_codes),
                    prefetch_source,
                )
                return len(stock_codes)
            else:
                logger.warning(
                    "[prefetch] component=realtime_prefetch action=complete status=failed "
                    "stock_count=%d prefetch_source=%s fallback=per_stock",
                    len(stock_codes),
                    prefetch_source,
                )
                return 0
                
        except Exception as e:
            logger.error(
                "[prefetch] component=realtime_prefetch action=complete status=error "
                "stock_count=%d prefetch_source=%s error=%s",
                len(stock_codes),
                prefetch_source,
                e,
            )
            return 0

    def prefetch_daily_klines(
        self,
        stock_codes: List[str],
        days: int = 30,
        *,
        end_date: Optional[str] = None,
    ) -> int:
        """Batch-prefetch TickFlow daily K-lines without changing per-stock callers."""
        fetcher = self._get_fetcher_by_name("TickFlowFetcher", capability="daily_data")
        if fetcher is None or not hasattr(fetcher, "prefetch_daily_klines"):
            return 0

        try:
            kwargs: Dict[str, Any] = {"days": days}
            if end_date is not None:
                kwargs["end_date"] = end_date
            return int(
                self._call_fetcher_method(
                    fetcher,
                    "prefetch_daily_klines",
                    stock_codes,
                    **kwargs,
                )
                or 0
            )
        except Exception as exc:
            logger.warning("[TickFlowFetcher] daily K-line prefetch failed: %s", exc)
            return 0

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _parse_realtime_timestamp(value: Any) -> Optional[datetime]:
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _realtime_fetcher_token(fetcher_name: str, **kw) -> str:
        if fetcher_name == "AkshareFetcher" and kw.get("source") == "hk":
            return "akshare_hk"
        mapping = {
            "LongbridgeFetcher": "longbridge",
            "FutuFetcher": "futu",
            "YfinanceFetcher": "yfinance",
            "AkshareFetcher": "akshare",
            "FinnhubFetcher": "finnhub",
            "AlphaVantageFetcher": "alphavantage",
            "EfinanceFetcher": "efinance",
            "TushareFetcher": "tushare",
        }
        return mapping.get(fetcher_name, fetcher_name.replace("Fetcher", "").lower())

    @staticmethod
    def _futu_realtime_enabled() -> bool:
        """True when Futu OpenD is configured (and importable)."""
        try:
            from data_provider.futu_fetcher import FutuFetcher

            return bool(FutuFetcher.has_configured_endpoint())
        except Exception:  # noqa: BLE001 - fail closed: treat futu as disabled
            return False

    def _enrich_realtime_quote(
        self,
        quote,
        *,
        fallback_from: Optional[str] = None,
        realtime_cache_ttl: Optional[int] = None,
    ):
        """Attach runtime metadata without inventing provider-side timestamps."""
        if quote is None:
            return None

        fetched_at = self._utc_now_iso()
        setattr(quote, "fetched_at", fetched_at)
        if fallback_from:
            setattr(quote, "fallback_from", str(fallback_from))

        provider_dt = self._parse_realtime_timestamp(
            getattr(quote, "provider_timestamp", None)
        )
        if provider_dt is None:
            setattr(quote, "provider_timestamp", None)
            setattr(quote, "stale_seconds", None)
            setattr(quote, "is_stale", None)
            return quote

        setattr(quote, "provider_timestamp", provider_dt.isoformat())
        fetched_dt = self._parse_realtime_timestamp(fetched_at) or datetime.now(timezone.utc)
        stale_seconds = max(0, int((fetched_dt - provider_dt).total_seconds()))
        ttl = realtime_cache_ttl if realtime_cache_ttl is not None else 600
        setattr(quote, "stale_seconds", stale_seconds)
        setattr(quote, "is_stale", stale_seconds > int(ttl))
        return quote

    def get_intraday_bars(
        self,
        stock_code: str,
        *,
        interval: str = "5m",
        period: str = "1mo",
    ) -> Optional[pd.DataFrame]:
        """Fetch best-effort US intraday minute bars from configured fetchers."""
        normalized = normalize_stock_code(stock_code)
        for fetcher in self._fetchers:
            getter = getattr(fetcher, "get_us_intraday_bars", None)
            if not callable(getter):
                continue
            try:
                bars = getter(normalized, period=period, interval=interval)
                if isinstance(bars, pd.DataFrame) and not bars.empty:
                    return bars
            except Exception as e:
                logger.debug(
                    "[%s] Intraday bars fetch failed for %s: %s",
                    getattr(fetcher, "name", type(fetcher).__name__),
                    normalized,
                    e,
                )
        return None
    
    def get_realtime_quote(self, stock_code: str, *, log_final_failure: bool = True,
                           analysis_target: Optional[AnalysisTarget] = None):
        """
        获取实时行情数据（自动故障切换）
        
        故障切换策略（按配置的优先级）：
        1. 美股：使用 YfinanceFetcher.get_realtime_quote()
        2. EfinanceFetcher.get_realtime_quote()
        3. AkshareFetcher.get_realtime_quote(source="em")  - 东财
        4. AkshareFetcher.get_realtime_quote(source="sina") - 新浪
        5. AkshareFetcher.get_realtime_quote(source="tencent") - 腾讯
        6. 返回 None（降级兜底）
        
        Args:
            stock_code: 股票代码
            log_final_failure: Whether to emit the final "all sources failed"
                summary log when no realtime quote is available.
            
        Returns:
            UnifiedRealtimeQuote 对象，所有数据源都失败则返回 None
        """
        raw_stock_code = (stock_code or "").strip()
        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)

        from .akshare_fetcher import _is_us_code
        from .us_index_mapping import is_us_index_code
        from src.config import get_config

        config = get_config()

        # 如果实时行情功能被禁用，直接返回 None
        if not config.enable_realtime_quote:
            logger.debug(f"[realtime quote] disabled, skipping {stock_code}")
            return None

        # ----------------------------------------------------------
        # 已登记 A 股指数 — 固定实时行情链（Story 1.5）
        #   显式指数身份在 normalize 前解析，避免 sh000016 被剥成
        #   股票 000016 后误取同名股票行情。
        # ----------------------------------------------------------
        index_target = analysis_target if analysis_target is not None else parse_analysis_target(raw_stock_code)
        target_kwargs = {"analysis_target": analysis_target} if analysis_target is not None else {}
        if index_target.asset_type == ParseStatus.INDEX:
            return self._get_cn_index_realtime_quote(
                index_target, log_final_failure=log_final_failure
            )

        # ----------------------------------------------------------
        # 美股 (指数 + 个股) / 港股 — 专用双源路由
        #   配置长桥后: Longbridge 首选, YFinance/AkShare 补充
        #   未配置长桥: YFinance/AkShare 首选, Longbridge 补充
        #   美股指数:   始终 YFinance 首选（Longbridge 不提供指数行情）
        # ----------------------------------------------------------
        is_us_index = is_us_index_code(stock_code)
        is_us = is_us_index or _is_us_code(stock_code)
        is_hk = (not is_us) and _is_hk_market(stock_code)
        is_jp = (not is_us) and (not is_hk) and _is_jp_market(stock_code)
        is_kr = (not is_us) and (not is_hk) and _is_kr_market(stock_code)
        is_tw = (not is_us) and (not is_hk) and _is_tw_market(stock_code)

        is_au = is_suffix_market_symbol(stock_code, "au")
        if is_jp or is_kr or is_tw or is_au:
            market_label = "AU" if is_au else "JP" if is_jp else "KR" if is_kr else "TW"
            quote = self._try_fetcher_quote(stock_code, "YfinanceFetcher", **target_kwargs)
            if quote is not None:
                logger.info(f"[realtime quote] {market_label} {stock_code} fetched (source: YfinanceFetcher)")
                return self._enrich_realtime_quote(
                    quote,
                    realtime_cache_ttl=getattr(config, "realtime_cache_ttl", None),
                )
            if log_final_failure:
                logger.info(f"[realtime quote] {market_label} {stock_code} no available data source")
            return None

        if is_us or is_hk:
            prefer_lb = self._longbridge_preferred() and not is_us_index
            if is_us:
                # 美股实时候选链同样由“数值优先级”决定，规则与日 K 一致：
                #   - Longbridge preferred 时 Longbridge 锚定首位(pin_first)
                #   - 其余成员(另一条 YFinance/Longbridge 主链源，以及仅在已配置
                #     OpenD 时参与的 Futu)按各源当前 priority 排序
                # 因此 FUTU_PRIORITY 对日 K 与实时行情同样生效：把它调大后 Futu
                # 不会抢在 YFinance/Longbridge 之前成为美股实时主源。
                anchor_src = "LongbridgeFetcher" if prefer_lb else "YfinanceFetcher"
                us_candidates = self._us_realtime_source_order(
                    prefer_lb=prefer_lb, is_us_index=is_us_index
                )
                secondary_src = "YfinanceFetcher" if prefer_lb else "LongbridgeFetcher"
                secondary_kw: dict = {}
                market_label = "US index" if is_us_index else "US"

                primary_quote = None
                fallback_from = None
                for src_name in us_candidates:
                    candidate = self._try_fetcher_quote(
                        stock_code, src_name, **target_kwargs
                    )
                    if candidate is not None and src_name == "FutuFetcher":
                        # Futu 快照可能过期：过期即丢弃并继续下一源，
                        # 避免过期快照压住更新的报价。
                        probe = self._enrich_realtime_quote(
                            candidate,
                            realtime_cache_ttl=getattr(config, "realtime_cache_ttl", None),
                        )
                        if getattr(probe, "is_stale", False):
                            logger.info(
                                "[realtime quote] US %s futu snapshot stale (%ss), falling back",
                                stock_code,
                                getattr(probe, "stale_seconds", None),
                            )
                            candidate = None
                    if candidate is None:
                        if fallback_from is None:
                            fallback_from = self._realtime_fetcher_token(src_name)
                        logger.info(
                            "[realtime quote] %s %s source %s unusable, falling back",
                            market_label,
                            stock_code,
                            src_name,
                        )
                        continue
                    primary_quote = candidate
                    logger.info(
                        "[realtime quote] %s %s fetched (source: %s)",
                        market_label,
                        stock_code,
                        src_name,
                    )
                    break
                if primary_quote is None and fallback_from is None:
                    fallback_from = self._realtime_fetcher_token(anchor_src)
            else:
                hk_priority = [
                    source.strip().lower()
                    for source in getattr(
                        config,
                        "futu_hk_realtime_source_priority",
                        "futu,longbridge,akshare,yfinance",
                    ).split(",")
                    if source.strip()
                ]
                source_map = {
                    "futu": ("FutuFetcher", {}),
                    "longbridge": ("LongbridgeFetcher", {}),
                    "akshare": ("AkshareFetcher", {"source": "hk"}),
                    "yfinance": ("YfinanceFetcher", {}),
                }
                primary_quote = None
                primary_token = None
                primary_src_index = -1
                fallback_from = None
                # Futu only participates when an OpenD endpoint is configured.
                # Skipping an unconfigured source here (instead of letting
                # _try_fetcher_quote fail on it) avoids recording a never-enabled
                # source as the failed primary, which would wrongly mark a
                # successful quote from the next enabled source as fallback.
                futu_enabled = False
                try:
                    from data_provider.futu_fetcher import FutuFetcher
                    futu_enabled = FutuFetcher.has_configured_endpoint()
                except Exception:  # noqa: BLE001 - fail closed: treat futu as disabled
                    futu_enabled = False
                for index, source in enumerate(hk_priority):
                    mapped = source_map.get(source)
                    if mapped is None:
                        logger.warning("[realtime quote] ignoring unknown HK data source: %s", source)
                        continue
                    fetcher_name, fetcher_kw = mapped
                    if fetcher_name == "FutuFetcher" and not futu_enabled:
                        logger.info(
                            "[realtime quote] HK %s skipped futu source (FUTU_OPEND_HOST not configured)",
                            stock_code,
                        )
                        continue
                    quote = self._try_fetcher_quote(stock_code, fetcher_name, **fetcher_kw, **target_kwargs)
                    if quote is not None:
                        primary_quote = quote
                        primary_token = self._realtime_fetcher_token(fetcher_name, **fetcher_kw)
                        primary_src_index = index
                        logger.info("[realtime quote] HK %s fetched (source: %s)", stock_code, fetcher_name)
                        break
                    # 该源失败：记住它的 token，供后续成功源作为 fallback_from 使用。
                    if fallback_from is None:
                        fallback_from = self._realtime_fetcher_token(fetcher_name, **fetcher_kw)
                if primary_quote is not None:
                    # 用后续数据源补充缺失字段（volume_ratio / turnover_rate / 估值 / 市值），
                    # 保持与美股路径一致的 _supplement_quote 补字段能力。
                    for source in hk_priority[primary_src_index + 1:]:
                        mapped = source_map.get(source)
                        if mapped is None:
                            continue
                        if not self._quote_needs_supplement(primary_quote):
                            break
                        fetcher_name, fetcher_kw = mapped
                        self._supplement_quote(stock_code, primary_quote, fetcher_name, **fetcher_kw, **target_kwargs)
                    return self._enrich_realtime_quote(
                        primary_quote,
                        fallback_from=fallback_from,
                        realtime_cache_ttl=getattr(config, "realtime_cache_ttl", None),
                    )
                if log_final_failure:
                    logger.info("[realtime quote] HK %s no available data source", stock_code)
                return None
            # US index quotes are YFinance-only. Longbridge accepts index-like
            # symbols syntactically, but does not provide the index quote
            # contract used by this manager, so it must not be used as either
            # fallback or field supplement here.
            if not is_us_index:
                primary_quote = self._supplement_quote(
                    stock_code, primary_quote, secondary_src, **secondary_kw, **target_kwargs,
                )
            if is_us and not is_us_index and primary_quote is not None:
                for extra_src in ["FinnhubFetcher", "AlphaVantageFetcher"]:
                    primary_quote = self._supplement_quote(
                        stock_code, primary_quote, extra_src, **target_kwargs,
                    )
            if primary_quote is not None:
                return self._enrich_realtime_quote(
                    primary_quote,
                    fallback_from=fallback_from,
                    realtime_cache_ttl=getattr(config, "realtime_cache_ttl", None),
                )
            if log_final_failure:
                logger.info(f"[realtime quote] {market_label} {stock_code} no available data source")
            return None
        
        # 获取配置的数据源优先级
        source_priority = [
            source.strip().lower()
            for source in config.realtime_source_priority.split(',')
            if source.strip()
        ]
        
        errors = []
        failed_sources: List[str] = []
        # primary_quote holds the first successful result; we may supplement
        # missing fields (volume_ratio, turnover_rate, etc.) from later sources.
        primary_quote = None
        primary_fallback_from: Optional[str] = None
        
        for source_index, source in enumerate(source_priority):
            attempt_start = time.time()
            fallback_to = source_priority[source_index + 1] if source_index + 1 < len(source_priority) else None
            fetcher = None
            try:
                quote = None
                
                if source == "efinance":
                    fetcher = self._get_fetcher_by_name("EfinanceFetcher", capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', stock_code)
                
                elif source == "akshare_em":
                    fetcher = self._get_fetcher_by_name("AkshareFetcher", capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', stock_code, source="em")
                
                elif source == "akshare_sina":
                    fetcher = self._get_fetcher_by_name("AkshareFetcher", capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', stock_code, source="sina")
                
                elif source in ("tencent", "akshare_qq"):
                    fetcher = self._get_fetcher_by_name("AkshareFetcher", capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', stock_code, source="tencent")
                
                elif source == "tushare":
                    fetcher = self._get_fetcher_by_name("TushareFetcher", capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', raw_stock_code or stock_code)

                elif source in {"tickplus", "tickflow"}:
                    fetcher_name = "TickPlusFetcher" if source == "tickplus" else "TickFlowFetcher"
                    fetcher = self._get_fetcher_by_name(fetcher_name, capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', raw_stock_code or stock_code)

                elif source == "futu":
                    fetcher = self._get_fetcher_by_name("FutuFetcher", capability="realtime_quote")
                    if fetcher is not None and hasattr(fetcher, 'get_realtime_quote'):
                        record_provider_run_started(
                            data_type="realtime_quote",
                            provider=fetcher.name,
                            operation="get_realtime_quote",
                        )
                        # Pass the normalized code (bare 6 digits) so a request for
                        # SH600519 / 600519.SS hits the same Futu symbol as 600519,
                        # matching the daily-K path.
                        quote = self._call_fetcher_method(fetcher, 'get_realtime_quote', stock_code)

                provider_name = fetcher.name if fetcher is not None else source
                if analysis_target is not None and quote is not None and not self._quote_matches_target(quote, analysis_target):
                    raise ValueError("Realtime provider returned another target")
                
                if quote is not None and quote.has_basic_data():
                    record_provider_run(
                        data_type="realtime_quote",
                        provider=provider_name,
                        operation="get_realtime_quote",
                        success=True,
                        latency_ms=int((time.time() - attempt_start) * 1000),
                        fallback_to=fallback_to if primary_quote is None and self._quote_needs_supplement(quote) else None,
                        record_count=1,
                    )
                    if primary_quote is None:
                        # First successful source becomes primary
                        primary_quote = quote
                        primary_fallback_from = failed_sources[0] if failed_sources else None
                        logger.info(f"[realtime quote] {stock_code} fetched (source: {source})")
                        # If all key supplementary fields are present, return early
                        if not self._quote_needs_supplement(primary_quote):
                            return self._enrich_realtime_quote(
                                primary_quote,
                                fallback_from=primary_fallback_from,
                                realtime_cache_ttl=getattr(config, "realtime_cache_ttl", None),
                            )
                        # Otherwise, continue to try later sources for missing fields
                        logger.debug(
                            f"[realtime quote] {stock_code} missing some fields, "
                            "supplementing from later sources"
                        )
                        supplement_attempts = 0
                    else:
                        # Supplement missing fields from this source (limit attempts)
                        supplement_attempts += 1
                        if supplement_attempts > 1:
                            logger.debug(
                                f"[realtime quote] {stock_code} supplement attempt limit reached, stopping"
                            )
                            break
                        merged = self._merge_quote_fields(primary_quote, quote)
                        if merged:
                            logger.info(
                                f"[realtime quote] {stock_code} supplemented missing fields from {source}: {merged}"
                            )
                        # Stop supplementing once all key fields are filled
                        if not self._quote_needs_supplement(primary_quote):
                            break
                else:
                    record_provider_run(
                        data_type="realtime_quote",
                        provider=provider_name,
                        operation="get_realtime_quote",
                        success=False,
                        latency_ms=int((time.time() - attempt_start) * 1000),
                        error_type="empty",
                        error_message="empty or incomplete quote",
                        fallback_to=fallback_to,
                        record_count=0,
                    )
                    if primary_quote is None:
                        failed_sources.append(source)
                    
            except Exception as e:
                error_msg = f"[{source}] failed: {str(e)}"
                error_type, error_reason = summarize_exception(e)
                record_provider_run(
                    data_type="realtime_quote",
                    provider=getattr(fetcher, "name", source),
                    operation="get_realtime_quote",
                    success=False,
                    latency_ms=int((time.time() - attempt_start) * 1000),
                    error_type=error_type,
                    error_message=error_reason,
                    fallback_to=fallback_to,
                )
                logger.info(f"[realtime quote] {stock_code} {error_msg}, trying next source")
                errors.append(error_msg)
                if primary_quote is None:
                    failed_sources.append(source)
                continue
        
        # Return primary even if some fields are still missing
        if primary_quote is not None:
            return self._enrich_realtime_quote(
                primary_quote,
                fallback_from=primary_fallback_from,
                realtime_cache_ttl=getattr(config, "realtime_cache_ttl", None),
            )

        # 所有数据源都失败，返回 None（降级兜底）
        if log_final_failure:
            if errors:
                logger.info(f"[realtime quote] {stock_code} all sources failed: {'; '.join(errors)}")
            else:
                logger.info(f"[realtime quote] {stock_code} no available data source")

        return None

    # Fields worth supplementing from secondary sources when the primary
    # source returns None for them. Ordered by importance.
    _SUPPLEMENT_FIELDS = [
        'volume_ratio', 'turnover_rate',
        'pe_ratio', 'pb_ratio', 'total_mv', 'circ_mv',
        'amplitude',
    ]

    @classmethod
    def _quote_needs_supplement(cls, quote) -> bool:
        """Check if any key supplementary field is still None."""
        for f in cls._SUPPLEMENT_FIELDS:
            if getattr(quote, f, None) is None:
                return True
        return False

    @classmethod
    def _merge_quote_fields(cls, primary, secondary) -> list:
        """
        Copy non-None fields from *secondary* into *primary* where
        *primary* has None. Returns list of field names that were filled.
        """
        filled = []
        for f in cls._SUPPLEMENT_FIELDS:
            if getattr(primary, f, None) is None:
                val = getattr(secondary, f, None)
                if val is not None:
                    setattr(primary, f, val)
                    filled.append(f)
        return filled

    def _order_us_sources_by_priority(self, source_order: List[str], *, pin_first: bool) -> List[str]:
        """按各数据源当前优先级重排美股日线路由(消费既有 *_PRIORITY 配置)。

        稳定排序:各源默认优先级(Finnhub=2/AlphaVantage=3/Yfinance=4/Longbridge=5)
        与内置链路一致,默认行为不变;单项 *_PRIORITY 调整即时生效。
        pin_first=True 时保持链路首位(指数固定 Yfinance、Longbridge preferred),
        其余成员按优先级排序。
        """
        self._ensure_concurrency_guards()
        if not source_order:
            return source_order
        priority_by_name = {f.name: f.priority for f in self._get_fetchers_snapshot()}
        if pin_first:
            pinned, rest = source_order[0], source_order[1:]
            return [pinned] + sorted(rest, key=lambda name: priority_by_name.get(name, 10 ** 9))
        return sorted(source_order, key=lambda name: priority_by_name.get(name, 10 ** 9))

    def _us_realtime_source_order(self, *, prefer_lb: bool, is_us_index: bool) -> List[str]:
        """美股实时行情候选顺序，与日 K 共用同一套数值优先级规则。

        - Longbridge preferred（且非指数）时 Longbridge 锚定首位；
        - 其余成员（另一条 YFinance/Longbridge 主链源，以及仅在已配置 OpenD
          时参与的 Futu）按各 fetcher.priority 稳定排序；
        - 美股指数只走 YFinance，不引入其它源。
        """
        anchor_src = "LongbridgeFetcher" if prefer_lb else "YfinanceFetcher"
        order = [anchor_src]
        if not is_us_index:
            order.append("YfinanceFetcher" if prefer_lb else "LongbridgeFetcher")
            if self._futu_realtime_enabled():
                order.append("FutuFetcher")
        # 与美股日 K 相同：只有 Longbridge preferred 的锚定首位不受普通
        # priority 覆盖；其余情况全部按当前数值优先级排序，FUTU_PRIORITY
        # 因此对实时行情同样生效。
        return self._order_us_sources_by_priority(order, pin_first=bool(prefer_lb))

    def _longbridge_preferred(self, capability: str = "realtime_quote") -> bool:
        """Return True when Longbridge keys are configured and available.

        When True, non-A-share routing (US & HK) uses Longbridge as the
        primary data source with Yfinance/AkShare as fallback.
        """
        return self._get_fetcher_by_name(
            "LongbridgeFetcher",
            capability=capability,
        ) is not None

    @staticmethod
    def _quote_matches_target(quote, target: AnalysisTarget, provider_symbol: Optional[str] = None) -> bool:
        """Check explicit response IDs against the already validated route."""
        from src.services.stock_list_parser import _normalize_index_key

        code = getattr(quote, "code", None)
        if code is None:
            return True  # Some provider interfaces establish identity only by route.
        aliases = {target.canonical_id, target.normalized_code}
        if target.asset_type == ParseStatus.INDEX and provider_symbol:
            aliases.add(provider_symbol)
        if target.exchange == "HK":
            aliases.add(f"HK{target.normalized_code}")
            aliases.add(f"{target.normalized_code}.HK")
        return _normalize_index_key(code) in {_normalize_index_key(alias) for alias in aliases if alias}

    def _try_fetcher_quote(self, stock_code: str, fetcher_name: str,
                           *, analysis_target: Optional[AnalysisTarget] = None, **kw):
        """Try to get a realtime quote from a named fetcher; returns quote or None."""
        fetcher = self._get_fetcher_by_name(fetcher_name, capability="realtime_quote")
        if fetcher is None or not hasattr(fetcher, 'get_realtime_quote'):
            record_provider_run(
                data_type="realtime_quote",
                provider=fetcher_name,
                operation="get_realtime_quote",
                success=False,
                error_type="unavailable",
                error_message="fetcher unavailable",
            )
            return None
        attempt_start = time.time()
        try:
            record_provider_run_started(
                data_type="realtime_quote",
                provider=fetcher.name,
                operation="get_realtime_quote",
            )
            q = self._call_fetcher_method(fetcher, 'get_realtime_quote', stock_code, **kw)
            if analysis_target is not None and q is not None and not self._quote_matches_target(q, analysis_target):
                raise ValueError("Realtime provider returned another target")
            if q is not None and q.has_basic_data():
                record_provider_run(
                    data_type="realtime_quote",
                    provider=fetcher.name,
                    operation="get_realtime_quote",
                    success=True,
                    latency_ms=int((time.time() - attempt_start) * 1000),
                    record_count=1,
                )
                return q
            record_provider_run(
                data_type="realtime_quote",
                provider=fetcher.name,
                operation="get_realtime_quote",
                success=False,
                latency_ms=int((time.time() - attempt_start) * 1000),
                error_type="empty",
                error_message="empty or incomplete quote",
                record_count=0,
            )
        except Exception as e:
            error_type, error_reason = summarize_exception(e)
            record_provider_run(
                data_type="realtime_quote",
                provider=fetcher.name,
                operation="get_realtime_quote",
                success=False,
                latency_ms=int((time.time() - attempt_start) * 1000),
                error_type=error_type,
                error_message=error_reason,
            )
            logger.debug(f"[realtime quote] {stock_code} {fetcher_name} fetch failed: {e}")
        return None

    def _supplement_quote(self, stock_code: str, primary_quote, fetcher_name: str, **kw):
        """Supplement *primary_quote* with data from *fetcher_name*.

        If *primary_quote* is None, try *fetcher_name* as the sole source.
        Returns the (potentially enriched) quote, or None.
        """
        if primary_quote is not None:
            if not self._quote_needs_supplement(primary_quote):
                return primary_quote
            try:
                secondary = self._try_fetcher_quote(stock_code, fetcher_name, **kw)
                if secondary is not None:
                    filled = self._merge_quote_fields(primary_quote, secondary)
                    if filled:
                        logger.info(f"[realtime quote] {stock_code} supplemented from {fetcher_name}: {filled}")
            except Exception as e:
                logger.debug(f"[realtime quote] {stock_code} {fetcher_name} supplement failed: {e}")
            return primary_quote

        q = self._try_fetcher_quote(stock_code, fetcher_name, **kw)
        if q is not None:
            logger.info(
                f"[realtime quote] {stock_code} fetched from {fetcher_name} (standalone source)"
            )
        return q

    def _supplement_from_longbridge(self, stock_code: str, primary_quote):
        """Shortcut kept for backward-compat with A-share general loop."""
        return self._supplement_quote(stock_code, primary_quote, "LongbridgeFetcher")

    def get_chip_distribution(self, stock_code: str):
        """
        获取筹码分布数据（带熔断和多数据源降级）

        策略：
        1. 检查配置开关
        2. 检查熔断器状态
        3. 依次尝试多个数据源：数据源优先级与获取daily的数据优先级一致
        4. 所有数据源失败则返回 None（降级兜底）

        Args:
            stock_code: 股票代码

        Returns:
            ChipDistribution 对象，失败则返回 None
        """
        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)

        # Current chip-distribution providers are CN-only. Never submit an
        # Australian symbol to a provider that may strip or misread its suffix.
        if is_suffix_market_symbol(stock_code, "au"):
            return None

        from .realtime_types import chip_error_code, chip_session_date, fetch_chip_with_reason, get_chip_circuit_breaker
        from src.services.history_loader import get_frozen_target_date
        from src.services.run_diagnostics import record_chip_skip
        from src.config import get_config

        config = get_config()

        # 如果筹码分布功能被禁用，直接返回 None
        if not config.enable_chip_distribution:
            record_chip_skip("pipeline", "Disabled")
            logger.debug(f"[chip distribution] disabled, skipping {stock_code}")
            return None

        circuit_breaker = get_chip_circuit_breaker()
        target_date = get_frozen_target_date()

        pending_failure: Optional[Dict[str, Any]] = None
        # Preserve direct source priority. Estimating from daily bars is always opt-in and last.
        providers = sorted(self._get_fetchers_snapshot(), key=lambda f: f.name == "BaostockFetcher")
        mx_key = getattr(config, "mx_apikey", None)
        mx_missing = (
            (not isinstance(mx_key, str) or not mx_key.strip())
            and not any(provider.name == "MiaoxiangFetcher" for provider in providers)
            and _market_tag(stock_code) == "cn"
        )
        for fetcher in providers:
            if fetcher.name == "BaostockFetcher":
                if getattr(config, "enable_chip_estimate", False) is not True:
                    continue
                from .chip_estimate import supports_estimate

                if not supports_estimate(stock_code):
                    continue
                if mx_missing:
                    record_chip_skip("MiaoxiangFetcher", "NotConfigured")
            # 只处理实现了筹码分布逻辑的数据源
            if not hasattr(fetcher, 'get_chip_distribution'):
                continue

            fetcher_name = fetcher.name
            # 动态生成熔断器的 key，例如 "TushareFetcher" -> "tushare_chip"
            source_key = f"{fetcher_name.replace('Fetcher', '').lower()}_chip"

            # 取消时先在循环外结算上一源，不能为尚未尝试的备用源占用探测名额。
            if is_current_stock_cancelled():
                break
            reservation_token = object()
            if not circuit_breaker.is_available(source_key, probe_token=reservation_token):
                record_chip_skip(fetcher_name, "CircuitOpen")
                logger.debug(f"[circuit breaker] {fetcher_name} chip endpoint is open, trying next")
                continue
            if is_current_stock_cancelled():
                circuit_breaker.release_unused_probe(source_key, reservation_token)
                break

            probe_token = reservation_token
            started = False
            attempt_start = 0.0
            try:
                with self._locked_fetcher_method(fetcher, 'get_chip_distribution') as fetch_chip:
                    # 排队时的准入不能授权实际调用；等待期间来源可能已换轮次。
                    probe_token = circuit_breaker.acquire_for_call(source_key, probe_token)
                    raise_if_stock_cancelled()
                    if probe_token is None:
                        # 还没开始调用，不记录这个源，也不改写上一笔的 fallback_to。
                        continue

                    # 只有真正轮到这个源、并且拿到当前轮次的准入后才开始诊断。
                    if pending_failure is not None:
                        record_provider_run(**pending_failure, fallback_to=fetcher_name)
                        pending_failure = None
                    attempt_start = time.time()
                    record_provider_run_started(
                        data_type="chip",
                        provider=fetcher_name,
                        operation="get_chip_distribution",
                    )
                    started = True

                    # 同步事件回调也可能取消请求或改变熔断状态；调用前再原子复核一次。
                    raise_if_stock_cancelled()
                    probe_token = circuit_breaker.acquire_for_call(source_key, probe_token)
                    if probe_token is None:
                        pending_failure = dict(
                            data_type="chip", provider=fetcher_name, operation="get_chip_distribution",
                            success=False, latency_ms=int((time.time() - attempt_start) * 1000),
                            error_type="CircuitOpen", error_message="Chip source unavailable before dispatch",
                            record_count=0,
                        )
                        continue
                    raise_if_stock_cancelled()

                    # 在释放实例锁前更新熔断状态，让下一个排队者看到本次结果。
                    # 熔断器的全局锁不覆盖数据源调用。
                    try:
                        chip, reason = fetch_chip_with_reason(fetch_chip, stock_code)
                        raise_if_stock_cancelled()
                        usable = _is_meaningful_chip_distribution(chip)
                        # Validate before recording success so an out-of-session
                        # result cannot stop fallback or leak through a tool retry.
                        if usable and target_date is not None:
                            if chip_session_date(chip.date) != target_date:
                                usable, reason = False, "ChipDateMismatch"
                            elif chip.date != target_date.isoformat():
                                chip = replace(chip, date=target_date.isoformat())
                    except Exception as exc:
                        if is_current_stock_cancelled():
                            circuit_breaker.record_inconclusive(source_key, probe_token=probe_token)
                        else:
                            code = chip_error_code(exc)
                            circuit_breaker.record_failure(
                                source_key, code, probe_token=probe_token,
                                cooldown_seconds=60 if code == "ConnectionFailure" else None,
                            )
                        raise
                    if usable:
                        circuit_breaker.record_success(source_key, probe_token=probe_token)
                    elif reason == "ConnectionFailure":
                        circuit_breaker.record_failure(source_key, reason, probe_token=probe_token, cooldown_seconds=60)
                    else:
                        circuit_breaker.record_inconclusive(source_key, probe_token=probe_token)

                latency_ms = int((time.time() - attempt_start) * 1000)
                if usable:
                    record_provider_run(
                        data_type="chip",
                        provider=fetcher_name,
                        operation="get_chip_distribution",
                        success=True,
                        latency_ms=latency_ms,
                        record_count=1,
                    )
                    logger.info(f"[chip distribution] {stock_code} fetched (source: {fetcher_name})")
                    return chip
                else:
                    pending_failure = dict(
                        data_type="chip",
                        provider=fetcher_name,
                        operation="get_chip_distribution",
                        success=False,
                        latency_ms=latency_ms,
                        error_type=reason,
                        error_message="empty or incomplete chip distribution" if reason == "empty" else reason,
                        record_count=0,
                    )
                    if chip is not None:
                        logger.warning(
                            "[chip distribution] %s returned unusable data (%s), trying next source",
                            fetcher_name, reason,
                        )
            except Exception as e:
                # 已发出调用的标识在锁内已结算；这里仅归还尚未使用的名额。
                if probe_token is not None:
                    circuit_breaker.release_unused_probe(source_key, probe_token)
                if is_current_stock_cancelled():
                    if not started:
                        # 等锁时取消：没有开始这个源，只结算上一笔待回退的诊断。
                        break
                    record_provider_run(
                        data_type="chip", provider=fetcher_name, operation="get_chip_distribution",
                        success=False, latency_ms=int((time.time() - attempt_start) * 1000),
                        error_type="CancelledError", error_message="Stock analysis cancelled",
                    )
                    raise_if_stock_cancelled()
                if not started:
                    raise
                error_type = type(e).__name__
                error_reason = chip_error_code(e)
                if error_reason == "ConnectionFailure":
                    error_type = error_reason
                pending_failure = dict(
                    data_type="chip",
                    provider=fetcher_name,
                    operation="get_chip_distribution",
                    success=False,
                    latency_ms=int((time.time() - attempt_start) * 1000),
                    error_type=error_type,
                    error_message=error_reason,
                )
                logger.warning("Chip provider %s failed for %s (%s)", fetcher_name, stock_code, error_type)

        if pending_failure is not None:
            record_provider_run(**pending_failure)
        raise_if_stock_cancelled()
        if mx_missing:
            record_chip_skip("MiaoxiangFetcher", "NotConfigured")
        logger.warning(f"[chip distribution] {stock_code} all sources failed")
        return None

    def get_stock_name(self, stock_code: str, allow_realtime: bool = True,
                       *, analysis_target: Optional[AnalysisTarget] = None) -> Optional[str]:
        """
        获取股票中文名称（自动切换数据源）
        
        尝试从多个数据源获取股票名称：
        1. 先从内存缓存中获取（如果有）
        2. 再尝试本地维护映射与 stocks.index.json 索引
        3. 然后按需查询实时行情
        4. 依次尝试各个数据源的 get_stock_name 方法
        
        Args:
            stock_code: 股票代码
            allow_realtime: Whether to query realtime quote first. Set False when
                caller only wants lightweight prefetch without triggering heavy
                realtime source calls.
            
        Returns:
            股票中文名称，所有数据源都失败则返回 None
        """
        raw_stock_code = (stock_code or "").strip()
        target = analysis_target if analysis_target is not None else parse_analysis_target(raw_stock_code)
        self._warn_bare_index_conflict(target)
        if target.asset_type == ParseStatus.UNSUPPORTED:
            logger.warning(
                "[stock name] skipping unsupported input %s: %s",
                raw_stock_code,
                target.unsupported_reason or "unsupported analysis target",
            )
            return ""
        if target.asset_type == ParseStatus.INDEX:
            return self._get_cn_index_name(target)

        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)
        static_name = lookup_static_stock_name(stock_code, STOCK_NAME_MAP)

        # 1. 先检查缓存
        cached_name = self._get_cached_stock_name(stock_code)
        if cached_name is not None:
            return cached_name
        
        if is_meaningful_stock_name(static_name, stock_code):
            return self._cache_stock_name(stock_code, static_name) or static_name

        index_name = get_index_stock_name(stock_code)
        if is_meaningful_stock_name(index_name, stock_code):
            return self._cache_stock_name(stock_code, index_name) or index_name

        # 2. 尝试从实时行情中获取（最快，可按需禁用）
        if allow_realtime:
            quote = self.get_realtime_quote(raw_stock_code or stock_code, log_final_failure=False,
                                           **({"analysis_target": analysis_target} if analysis_target is not None else {}))
            if quote and hasattr(quote, 'name') and is_meaningful_stock_name(getattr(quote, 'name', ''), stock_code):
                name = quote.name
                self._cache_stock_name(stock_code, name)
                logger.info(f"[stock name] fetched from realtime quote: {stock_code} -> {name}")
                return name

        # 3. 依次尝试各个数据源
        upper_code = stock_code.strip().upper()
        market = "us" if upper_code.endswith(_US_EXCHANGE_SUFFIXES) else _market_tag(upper_code)
        _US_CAPABLE_FETCHERS = {"YfinanceFetcher", "LongbridgeFetcher", "FutuFetcher", "FinnhubFetcher", "AlphaVantageFetcher"}
        for fetcher in self._get_fetchers_snapshot():
            if not hasattr(fetcher, 'get_stock_name'):
                continue
            if market == "us":
                if fetcher.name not in _US_CAPABLE_FETCHERS:
                    continue
            elif market != "cn":
                supported_markets = self._DAILY_MARKET_FETCHER_SUPPORT.get(fetcher.name)
                # ASX names come only from fetchers that declare AU support.
                if (market == "au" and supported_markets is None) or (
                    supported_markets is not None and market not in supported_markets
                ):
                    continue
            if not self._is_fetcher_available(fetcher, capability="stock_name"):
                continue
            try:
                name = self._call_fetcher_method(fetcher, 'get_stock_name', stock_code)
                if is_meaningful_stock_name(name, stock_code):
                    self._cache_stock_name(stock_code, name)
                    logger.info(f"[stock name] fetched from {fetcher.name}: {stock_code} -> {name}")
                    return name
            except Exception as e:
                logger.debug(f"[stock name] {fetcher.name} fetch failed: {e}")
                continue

        # 4. 所有数据源都失败
        logger.warning(f"[stock name] failed to resolve name for {stock_code} from all sources")
        return ""

    def get_belong_boards(self, stock_code: str) -> List[Dict[str, Any]]:
        """
        Get stock membership boards through capability probing.

        Keep this at manager layer to avoid changing BaseFetcher abstraction.
        """
        stock_code = normalize_stock_code(stock_code)
        if _market_tag(stock_code) != "cn":
            return []
        candidate_fetchers = [
            fetcher
            for fetcher in self._fetchers
            if hasattr(fetcher, "get_belong_board")
        ]
        for index, fetcher in enumerate(candidate_fetchers):
            raise_if_stock_cancelled()
            fallback_to = (
                candidate_fetchers[index + 1].name
                if index + 1 < len(candidate_fetchers)
                else None
            )
            start = time.time()
            try:
                record_provider_run_started(
                    data_type="belong_boards",
                    provider=fetcher.name,
                    operation="get_belong_board",
                )
                raw_data = fetcher.get_belong_board(stock_code)
                raise_if_stock_cancelled()
                boards = self._normalize_belong_boards(raw_data)
                if boards:
                    record_provider_run(
                        data_type="belong_boards",
                        provider=fetcher.name,
                        operation="get_belong_board",
                        success=True,
                        latency_ms=int((time.time() - start) * 1000),
                        record_count=len(boards),
                    )
                    logger.info(f"[{fetcher.name}] fetched belong boards: {stock_code}, count={len(boards)}")
                    return boards
                record_provider_run(
                    data_type="belong_boards",
                    provider=fetcher.name,
                    operation="get_belong_board",
                    success=False,
                    latency_ms=int((time.time() - start) * 1000),
                    error_type="empty",
                    error_message="empty belong boards",
                    fallback_to=fallback_to,
                    record_count=0,
                )
            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                record_provider_run(
                    data_type="belong_boards",
                    provider=fetcher.name,
                    operation="get_belong_board",
                    success=False,
                    latency_ms=int((time.time() - start) * 1000),
                    error_type=error_type,
                    error_message=error_reason,
                    fallback_to=fallback_to,
                )
                logger.debug(f"[{fetcher.name}] failed to fetch belong boards: {e}")
                continue
        return []

    def prefetch_stock_names(self, stock_codes: List[str], use_bulk: bool = False) -> None:
        """
        Pre-fetch stock names into cache before parallel analysis (Issue #455).

        When use_bulk=False, only calls get_stock_name per code (no get_stock_list),
        avoiding full-market fetch. Sequential execution to avoid rate limits.

        Args:
            stock_codes: Stock codes to prefetch.
            use_bulk: If True, may use get_stock_list (full fetch). Default False.
        """
        if not stock_codes:
            return
        normalized_codes: List[str] = []
        for code in stock_codes:
            target = parse_analysis_target(code)
            if target.asset_type == ParseStatus.UNSUPPORTED:
                logger.warning(
                    "[stock name] prefetch skipping unsupported input %s: %s",
                    code,
                    target.unsupported_reason or "unsupported analysis target",
                )
                continue
            normalized_codes.append(
                target.canonical_id
                if target.asset_type == ParseStatus.INDEX
                else normalize_stock_code(code)
            )
        stock_codes = normalized_codes
        if use_bulk:
            self.batch_get_stock_names(stock_codes)
            return
        token = _IN_STOCK_NAME_PREFETCH.set(True)
        try:
            for code in stock_codes:
                if is_current_stock_cancelled():
                    return
                # Skip realtime lookup to avoid triggering expensive full-market quote
                # requests during the prefetch phase.
                self.get_stock_name(code, allow_realtime=False)
        finally:
            _IN_STOCK_NAME_PREFETCH.reset(token)

    def batch_get_stock_names(self, stock_codes: List[str]) -> Dict[str, str]:
        """
        批量获取股票中文名称
        
        先尝试从支持批量查询的数据源获取股票列表，
        然后再逐个查询缺失的股票名称。
        
        Args:
            stock_codes: 股票代码列表
            
        Returns:
            {股票代码: 股票名称} 字典
        """
        result = {}
        missing_codes = set(stock_codes)
        
        # 1. 先检查缓存
        self._ensure_concurrency_guards()
        with self._stock_name_cache_lock:
            for code in stock_codes:
                cached_name = self._stock_name_cache.get(code)
                if cached_name is not None:
                    result[code] = cached_name
                    missing_codes.discard(code)
        
        if not missing_codes:
            return result
        
        # 2. 尝试批量获取股票列表
        for fetcher in self._get_fetchers_snapshot():
            if not hasattr(fetcher, 'get_stock_list') or not missing_codes:
                continue
            if not self._is_fetcher_available(fetcher, capability="stock_list"):
                continue
            try:
                stock_list = self._call_fetcher_method(fetcher, 'get_stock_list')
                if stock_list is not None and not stock_list.empty:
                    cache_updates: Dict[str, str] = {}
                    for _, row in stock_list.iterrows():
                        code = row.get('code')
                        name = row.get('name')
                        if code and name:
                            cache_updates[code] = name
                            if code in missing_codes:
                                result[code] = name
                                missing_codes.discard(code)

                    if cache_updates:
                        with self._stock_name_cache_lock:
                            self._stock_name_cache.update(cache_updates)
                    
                    if not missing_codes:
                        break
                    
                    logger.info(
                        f"[stock name] batch fetch from {fetcher.name} completed, "
                        f"{len(missing_codes)} remaining"
                    )
            except Exception as e:
                logger.debug(f"[stock name] {fetcher.name} batch fetch failed: {e}")
                continue
        
        # 3. 逐个获取剩余的
        for code in list(missing_codes):
            name = self.get_stock_name(code)
            if name:
                result[code] = name
                missing_codes.discard(code)
        
        logger.info(f"[stock name] batch fetch completed, succeeded {len(result)}/{len(stock_codes)}")
        return result

    def get_main_indices(self, region: str = "cn") -> List[Dict[str, Any]]:
        """获取主要指数实时行情（自动切换数据源）"""
        if region == "cn":
            tickflow_fetcher = self._get_tickflow_fetcher()
            if tickflow_fetcher is not None:
                try:
                    data = tickflow_fetcher.get_main_indices(region=region)
                    if data:
                        logger.info("[TickFlowFetcher] fetched index quotes")
                        return data
                except Exception as e:
                    logger.warning(f"[TickFlowFetcher] failed to fetch index quotes: {e}")

        for fetcher in self._fetchers:
            if region == "au" and fetcher.name != "YfinanceFetcher":
                continue
            if region == "cn" and fetcher.name == "TickFlowFetcher":
                continue
            try:
                data = fetcher.get_main_indices(region=region)
                if data:
                    logger.info(f"[{fetcher.name}] fetched index quotes")
                    return data
            except Exception as e:
                logger.warning(f"[{fetcher.name}] failed to fetch index quotes: {e}")
                continue
        return []

    def get_market_stats(
        self, *, purpose: str = "unspecified", include_provider: bool = False, allow_cache: bool = True,
    ) -> Dict[str, Any]:
        """获取市场涨跌统计（自动切换数据源）"""
        logger.info("[MarketStats] component=market_stats action=start purpose=%s", purpose)
        stats_kwargs = {} if allow_cache else {"allow_cache": False}
        tickflow_fetcher = self._get_tickflow_fetcher()
        if tickflow_fetcher is not None:
            started_at = time.monotonic()
            try:
                data = tickflow_fetcher.get_market_stats(**stats_kwargs)
                elapsed = time.monotonic() - started_at
                if data:
                    logger.info(
                        "[MarketStats] component=market_stats action=provider_success "
                        "purpose=%s provider=TickFlowFetcher elapsed=%.2fs",
                        purpose,
                        elapsed,
                    )
                    return {**data, "provider": tickflow_fetcher.name} if include_provider else data
                logger.info(
                    "[MarketStats] component=market_stats action=provider_empty "
                    "purpose=%s provider=TickFlowFetcher elapsed=%.2fs",
                    purpose,
                    elapsed,
                )
            except Exception as e:
                elapsed = time.monotonic() - started_at
                logger.warning(
                    "[MarketStats] component=market_stats action=provider_failed "
                    "purpose=%s provider=TickFlowFetcher elapsed=%.2fs error=%s",
                    purpose,
                    elapsed,
                    e,
                )

        # Tencent needs a full-market fan-out. Always try the existing stats
        # providers first, even if TENCENT_PRIORITY promotes its daily K-lines.
        for fetcher in sorted(self._fetchers, key=lambda source: source.name == "TencentFetcher"):
            if fetcher.name == "TickFlowFetcher":
                continue
            started_at = time.monotonic()
            try:
                if purpose == "market_sentiment" and fetcher.name == "TencentFetcher":
                    data = fetcher.get_market_stats(**stats_kwargs, require_close=True)
                else:
                    data = fetcher.get_market_stats(**stats_kwargs)
                elapsed = time.monotonic() - started_at
                if data:
                    logger.info(
                        "[MarketStats] component=market_stats action=provider_success "
                        "purpose=%s provider=%s elapsed=%.2fs",
                        purpose,
                        fetcher.name,
                        elapsed,
                    )
                    return {**data, "provider": fetcher.name} if include_provider else data
                logger.info(
                    "[MarketStats] component=market_stats action=provider_empty "
                    "purpose=%s provider=%s elapsed=%.2fs",
                    purpose,
                    fetcher.name,
                    elapsed,
                )
            except Exception as e:
                elapsed = time.monotonic() - started_at
                logger.warning(
                    "[MarketStats] component=market_stats action=provider_failed "
                    "purpose=%s provider=%s elapsed=%.2fs error=%s",
                    purpose,
                    fetcher.name,
                    elapsed,
                    e,
                )
                continue
        logger.warning("[MarketStats] component=market_stats action=complete status=empty purpose=%s", purpose)
        return {}

    def _run_with_timeout(
        self,
        task: Callable[[], Any],
        timeout_seconds: float,
        task_name: str,
        *,
        quarantine_key: Optional[Tuple[str, str]] = None,
        on_timeout: Optional[Callable[[], None]] = None,
        stage_sink: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Any], Optional[str], int]:
        """
        Bound caller waiting without pretending to cancel the background task.

        A provider-operation key prevents later calls from starting while an
        earlier timed-out call is still running, even across manager instances.
        Do not key a multi-provider fallback chain: a hung primary must not
        quarantine its healthy alternatives.

        Returns:
            (result, error, duration_ms)
        """
        start = time.monotonic()
        timeout_value = max(0.0, timeout_seconds)
        if timeout_value <= 0:
            if stage_sink is not None:
                with self._fundamental_timeout_lock:
                    stage_sink["closed"] = True
            return None, f"{task_name} timeout", 0
        result_holder: Dict[str, Any] = {}
        error_holder: Dict[str, Exception] = {}

        slots = self._fundamental_timeout_slots
        state = {"completed": False, "timed_out": False}
        with self._fundamental_timeout_lock:
            if quarantine_key is not None and self._fundamental_timed_out_workers.get(quarantine_key, 0):
                if stage_sink is not None:
                    stage_sink["closed"] = True
                return None, f"{task_name} timeout: previous request still running", int((time.monotonic() - start) * 1000)
            if not slots.acquire(blocking=False):
                if stage_sink is not None:
                    stage_sink["closed"] = True
                return None, f"{task_name} timeout worker pool exhausted", int((time.monotonic() - start) * 1000)

        def runner() -> None:
            try:
                if not is_current_stock_cancelled():
                    result_holder["value"] = task()
            except Exception as exc:
                error_holder["value"] = exc
            finally:
                # Completion and timeout registration share a lock, so a
                # worker finishing exactly at the deadline cannot leave a
                # stale quarantine. Keep slots occupied until actual completion.
                with self._fundamental_timeout_lock:
                    state["completed"] = True
                    if state["timed_out"] and quarantine_key is not None:
                        pending = self._fundamental_timed_out_workers[quarantine_key] - 1
                        if pending:
                            self._fundamental_timed_out_workers[quarantine_key] = pending
                        else:
                            del self._fundamental_timed_out_workers[quarantine_key]
                    slots.release()

        stock_token = get_current_stock_cancellation()
        abandoned = Event()
        target = runner
        if stock_token is not None:
            context = copy_context()
            context.run(track_stock_worker_abandonment, abandoned)
            target = lambda: context.run(runner)
        worker = Thread(target=target, daemon=True, name=f"fundamental-{task_name}")
        try:
            if stock_token is None:
                worker.start()
            else:
                stock_token.start_worker(worker, abandon_when=abandoned)
        except Exception as exc:
            slots.release()
            return None, str(exc), int((time.monotonic() - start) * 1000)
        worker.join(timeout=timeout_value)
        with self._fundamental_timeout_lock:
            if not state["completed"]:
                abandoned.set()
                if stage_sink is not None:
                    stage_sink["closed"] = True
                if on_timeout is not None:
                    on_timeout()
                if quarantine_key is not None:
                    state["timed_out"] = True
                    self._fundamental_timed_out_workers[quarantine_key] = (
                        self._fundamental_timed_out_workers.get(quarantine_key, 0) + 1
                    )
                return None, f"{task_name} timeout", int((time.monotonic() - start) * 1000)
        if "value" in error_holder:
            exc = error_holder["value"]
            raw_msg = str(exc).strip()
            exc_name = type(exc).__name__

            def _has_to_word(text: str) -> bool:
                lower = text.lower()
                return "timeout" in lower or "timed out" in lower

            if isinstance(exc, TimeoutError) or _has_to_word(exc_name):
                if not raw_msg:
                    err_text = exc_name if _has_to_word(exc_name) else f"TimeoutError({exc_name})"
                elif _has_to_word(raw_msg):
                    err_text = raw_msg
                elif _has_to_word(exc_name):
                    err_text = f"{exc_name}: {raw_msg}"
                else:
                    err_text = f"TimeoutError({exc_name}): {raw_msg}"
            else:
                err_text = raw_msg or exc_name
            return None, err_text, int((time.monotonic() - start) * 1000)
        return result_holder.get("value"), None, int((time.monotonic() - start) * 1000)

    def _run_with_retry(
        self,
        task: Callable[..., Any],
        timeout_seconds: float,
        task_name: str,
        *,
        quarantine_key: Optional[Tuple[str, str]] = None,
        on_timeout: Optional[Callable[[], None]] = None,
        stage_sinks: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[Optional[Any], Optional[str], int]:
        """
        Execute a task with bounded budget and best-effort retries.

        Returns:
            (result, error, total_duration_ms)
        """
        config = self._get_fundamental_config()
        attempts = max(1, int(config.fundamental_retry_max))
        remaining_seconds = max(0.0, float(timeout_seconds))
        total_cost_ms = 0
        last_error: Optional[str] = None

        for _ in range(attempts):
            if remaining_seconds <= 0 or is_current_stock_cancelled():
                break
            attempt_sink: Optional[Dict[str, Any]] = None
            attempt_task: Callable[[], Any] = task
            if stage_sinks is not None:
                with self._fundamental_timeout_lock:
                    attempt_sink = {
                        "lock": self._fundamental_timeout_lock,
                        "closed": False,
                        "snapshot": None,
                        "cf_snapshot": None,
                    }
                    stage_sinks.append(attempt_sink)
                attempt_task = lambda s=attempt_sink: task(s)
            result, err, cost_ms = self._run_with_timeout(
                attempt_task,
                remaining_seconds,
                task_name,
                quarantine_key=quarantine_key,
                on_timeout=on_timeout,
                stage_sink=attempt_sink,
            )
            total_cost_ms += cost_ms
            remaining_seconds = max(0.0, remaining_seconds - cost_ms / 1000)
            if err is None:
                return result, None, total_cost_ms
            last_error = err
            if remaining_seconds <= 0:
                break

        return None, last_error, total_cost_ms

    def _get_fundamental_config(self):
        from src.config import get_config
        return get_config()

    @staticmethod
    def _normalize_source_chain(
        entries: Any,
        provider: str,
        result: str,
        duration_ms: int,
    ) -> List[Dict[str, Any]]:
        """Normalize free-form source chain entries to structured dict list."""
        if entries is None:
            return [{"provider": provider, "result": result, "duration_ms": duration_ms}]

        normalized: List[Dict[str, Any]] = []
        if not isinstance(entries, (list, tuple)):
            entries = [entries]

        for item in entries:
            if isinstance(item, dict):
                normalized.append({
                    "provider": str(item.get("provider") or provider),
                    "result": str(item.get("result") or result),
                    "duration_ms": int(item.get("duration_ms", duration_ms)),
                })
                continue

            if item is None:
                continue

            provider_name = str(item)
            normalized.append({
                "provider": provider_name,
                "result": result,
                "duration_ms": duration_ms,
            })

        if not normalized:
            return [{"provider": provider, "result": result, "duration_ms": duration_ms}]

        return normalized

    @staticmethod
    def _block_status(payload: Dict[str, Any], available: bool = True) -> str:
        if not available:
            return "not_supported"
        if not payload:
            return "partial"
        return "ok"

    @staticmethod
    def _build_fundamental_block(
        status: str,
        payload: Optional[Dict[str, Any]] = None,
        source_chain: Optional[List[Dict[str, Any]]] = None,
        errors: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "coverage": {"status": status},
            "source_chain": source_chain or [],
            "errors": errors or [],
            "data": payload or {},
        }

    @staticmethod
    def _has_meaningful_payload(payload: Any) -> bool:
        if payload is None:
            return False
        if isinstance(payload, str):
            normalized = payload.strip().lower()
            return normalized not in ("", "-", "nan", "none", "null", "n/a", "na")
        if isinstance(payload, dict):
            return any(DataFetcherManager._has_meaningful_payload(v) for v in payload.values())
        if isinstance(payload, pd.DataFrame):
            if payload.empty:
                return False
            return any(
                DataFetcherManager._has_meaningful_payload(v)
                for v in payload.to_numpy().flat
            )
        if isinstance(payload, (pd.Series, pd.Index)):
            return any(DataFetcherManager._has_meaningful_payload(v) for v in payload.tolist())
        if isinstance(payload, np.ndarray):
            if payload.ndim == 0:
                payload = payload.item()
            else:
                return any(
                    DataFetcherManager._has_meaningful_payload(v)
                    for v in payload.flat
                )
        if isinstance(payload, (list, tuple, set)):
            return any(DataFetcherManager._has_meaningful_payload(v) for v in payload)
        if DataFetcherManager._try_scalar_isna(payload, "fundamental_payload") is True:
            return False
        return True

    @staticmethod
    def _dividend_contract_has_values(payload: Any) -> bool:
        """Check whether the dividend block satisfies the repo contract.

        Downstream consumers read ttm_cash_dividend_per_share /
        ttm_dividend_yield_pct and events[].cash_dividend_per_share /
        ex_dividend_date / event_date. Raw provider events that only carry
        provider-native keys (statement/ex_date/record_date) do not satisfy
        the contract, so they must be treated as missing.
        """
        if not isinstance(payload, dict):
            return DataFetcherManager._has_meaningful_payload(payload)
        # The repo contract consumes ttm_cash_dividend_per_share and
        # ttm_dividend_yield_pct as a pair. A block with TTM cash but no
        # yield (e.g. the extra realtime price snapshot failed or returned
        # no price) is still missing a consumed field, so it must count as
        # a gap and be supplemented instead of being treated as complete.
        if DataFetcherManager._has_meaningful_payload(payload.get("ttm_cash_dividend_per_share")):
            return DataFetcherManager._has_meaningful_payload(payload.get("ttm_dividend_yield_pct"))
        for key in ("ttm_cash_dividend_per_share", "ttm_dividend_yield_pct"):
            if DataFetcherManager._has_meaningful_payload(payload.get(key)):
                return True
        events = payload.get("events")
        if isinstance(events, list):
            for event in events:
                if not isinstance(event, dict):
                    continue
                if DataFetcherManager._has_meaningful_payload(
                    event.get("cash_dividend_per_share")
                ) or DataFetcherManager._has_meaningful_payload(
                    event.get("ex_dividend_date") or event.get("event_date")
                ):
                    return True
        return False

    @staticmethod
    def _earnings_block_has_values(payload: Any) -> bool:
        """Field-level check for the earnings block.

        A truthy dict with only metadata (report_date/period/currency) is a
        shell, not usable earnings. Require a core numeric field (revenue /
        net_profit_parent / basic_eps / gross_profit) or a populated dividend
        section before treating the block as usable.
        """
        if not isinstance(payload, dict):
            return DataFetcherManager._has_meaningful_payload(payload)
        report = payload.get("financial_report")
        if isinstance(report, dict):
            for key in ("revenue", "net_profit_parent", "basic_eps", "gross_profit", "operating_cash_flow"):
                if DataFetcherManager._has_meaningful_payload(report.get(key)):
                    return True
            for sub_key in ("cashflow", "cash_flow"):
                if DataFetcherManager._has_meaningful_payload(report.get(sub_key)):
                    return True
        dividend = payload.get("dividend")
        if DataFetcherManager._dividend_contract_has_values(dividend):
            return True
        # Fall back to the generic check for other earnings sub-blocks.
        for key in ("financial_reports", "indicators"):
            if key in payload and DataFetcherManager._has_meaningful_payload(payload.get(key)):
                return True
        return False

    @staticmethod
    def _infer_block_status(payload: Any, fallback_status: str) -> str:
        if DataFetcherManager._has_meaningful_payload(payload):
            return "ok"
        if fallback_status in ("failed", "partial", "not_supported"):
            return fallback_status
        return "partial"

    @staticmethod
    def _should_cache_fundamental_context(context: Any) -> bool:
        if not isinstance(context, dict):
            return False
        status = str(context.get("status", "")).strip().lower()
        if status == "ok":
            return True
        if status == "failed":
            return False
        for block in (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        ):
            payload = context.get(block, {})
            if isinstance(payload, dict) and DataFetcherManager._has_meaningful_payload(payload.get("data")):
                return True
        return False

    def _build_market_not_supported(self, market: str, reason: str) -> Dict[str, Any]:
        blocks = {
            "valuation": self._build_fundamental_block(
                "partial" if market == "etf" else "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "growth": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "earnings": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "institution": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "capital_flow": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "dragon_tiger": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "boards": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
        }
        return {
            "market": market,
            "status": "partial" if market == "etf" else "not_supported",
            "coverage": {
                block: blocks[block]["status"] for block in blocks
            },
            "source_chain": [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
            "errors": [reason],
            **blocks,
        }

    def _fetch_offshore_fundamental_bundle(
        self,
        stock_code: str,
        market: str,
        bundle_timeout: float,
    ) -> Tuple[Dict[str, Any], Optional[str], int, str]:
        """Fetch the fundamental bundle for offshore markets.

        For HK with a configured Futu OpenD endpoint, try the Futu fundamental
        adapter first (company profile, statements, dividends/splits, capital
        flow, boards). When Futu succeeds only partially (e.g. statements
        failed but static info worked), fetch the yfinance bundle as well and
        merge the missing blocks so existing HK growth/earnings capability is
        never silently downgraded. Returns (payload, error, duration_ms,
        provider_name).
        """
        from src.config import get_config

        config = get_config()

        def _use_yfinance() -> Tuple[Dict[str, Any], Optional[str], int, str]:
            payload, err, ms = self._run_with_retry(
                lambda: (
                    getattr(self, "_yfinance_fundamental_adapter", None) or YfinanceFundamentalAdapter()
                ).get_fundamental_bundle(stock_code),
                bundle_timeout,
                "fundamental_bundle_yfinance",
            )
            return payload or {}, err, ms, "fundamental_bundle_yfinance"

        def _field_gaps(payload: Dict[str, Any]) -> List[str]:
            """List core growth/earnings fields that are missing or value-less.

            A field is a gap when it has no usable value, so the yfinance
            bundle should be consulted to fill it regardless of block-level
            truthiness.
            """
            gaps: List[str] = []
            growth = payload.get("growth")
            if isinstance(growth, dict):
                for field in ("revenue_yoy", "net_profit_yoy", "gross_margin"):
                    if not self._has_meaningful_payload(growth.get(field)):
                        gaps.append(f"growth.{field}")
            else:
                for field in ("revenue_yoy", "net_profit_yoy", "gross_margin"):
                    gaps.append(f"growth.{field}")
            earnings = payload.get("earnings")
            report = earnings.get("financial_report") if isinstance(earnings, dict) else None
            if isinstance(report, dict):
                for field in ("revenue", "net_profit_parent", "basic_eps", "gross_profit"):
                    if not self._has_meaningful_payload(report.get(field)):
                        gaps.append(f"earnings.financial_report.{field}")
            else:
                for field in ("revenue", "net_profit_parent", "basic_eps", "gross_profit"):
                    gaps.append(f"earnings.financial_report.{field}")
            # Dividend: the repo contract consumes ttm_* fields and/or
            # events[].cash_dividend_per_share / ex_dividend_date. Raw OpenD
            # events (statement/ex_date/record_date) without normalization do
            # not satisfy it, so treat the block as a gap unless the contract
            # fields carry usable values.
            dividend = earnings.get("dividend") if isinstance(earnings, dict) else None
            if not DataFetcherManager._dividend_contract_has_values(dividend):
                gaps.append("earnings.dividend")
            return gaps

        def _merge_bundles(
            futu_payload: Dict[str, Any],
            yfinance_payload: Dict[str, Any],
            futu_ms: int,
            yfinance_ms: int,
        ) -> Tuple[Dict[str, Any], Optional[str], int, str]:
            """Field-level merge: keep Futu values, fill gaps from yfinance."""
            merged: Dict[str, Any] = dict(futu_payload)

            # growth: field-level fill.
            futu_growth = futu_payload.get("growth")
            yf_growth = yfinance_payload.get("growth")
            if isinstance(yf_growth, dict):
                growth = dict(futu_growth) if isinstance(futu_growth, dict) else {}
                for field, value in yf_growth.items():
                    if not self._has_meaningful_payload(growth.get(field)):
                        growth[field] = value
                if any(self._has_meaningful_payload(v) for v in growth.values()):
                    merged["growth"] = growth

            # earnings: financial_report field-level fill, dividend block-level.
            futu_earnings = futu_payload.get("earnings")
            yf_earnings = yfinance_payload.get("earnings")
            if isinstance(yf_earnings, dict):
                earnings = dict(futu_earnings) if isinstance(futu_earnings, dict) else {}
                futu_report = earnings.get("financial_report")
                yf_report = yf_earnings.get("financial_report")
                if isinstance(yf_report, dict):
                    report = dict(futu_report) if isinstance(futu_report, dict) else {}
                    for field, value in yf_report.items():
                        if not self._has_meaningful_payload(report.get(field)):
                            report[field] = value
                    if any(self._has_meaningful_payload(v) for v in report.values()):
                        earnings["financial_report"] = report
                if not DataFetcherManager._dividend_contract_has_values(
                    earnings.get("dividend")
                ) and DataFetcherManager._dividend_contract_has_values(
                    yf_earnings.get("dividend")
                ):
                    earnings["dividend"] = yf_earnings.get("dividend")
                if any(
                    DataFetcherManager._earnings_block_has_values(earnings.get(key))
                    or self._has_meaningful_payload(earnings.get(key))
                    for key in ("financial_report", "financial_reports", "dividend", "indicators")
                ):
                    merged["earnings"] = earnings

            # Other blocks stay block-level (Futu wins, yfinance fills absent blocks).
            for key in ("institution", "capital_flow", "belong_boards"):
                if not self._has_meaningful_payload(merged.get(key)) and self._has_meaningful_payload(
                    yfinance_payload.get(key)
                ):
                    merged[key] = yfinance_payload.get(key)

            merged["source_chain"] = list(
                futu_payload.get("source_chain", [])
            ) + list(yfinance_payload.get("source_chain", []))
            merged["errors"] = list(futu_payload.get("errors", [])) + list(
                yfinance_payload.get("errors", [])
            )
            yf_errors = [
                err
                for err in (yfinance_payload.get("errors") or [])
                if isinstance(err, str) and not err.startswith("import_yfinance:")
            ]
            remaining_gaps = _field_gaps(merged)
            if yf_errors and remaining_gaps:
                merged["_supplement_gaps"] = remaining_gaps
            has_content = any(
                merged.get(key)
                for key in ("growth", "earnings", "institution", "capital_flow", "belong_boards")
            )
            merged["status"] = "partial" if has_content else "not_supported"
            return merged, None, futu_ms + yfinance_ms, "fundamental_bundle_futu"

        try:
            from data_provider.futu_fetcher import FutuFetcher
            from data_provider.futu_fundamental_adapter import FutuFundamentalAdapter
        except Exception as exc:  # noqa: BLE001 - fail open to yfinance
            logger.warning("[futu-fundamental] import failed, using yfinance: %s", exc)
            return _use_yfinance()

        if market != "hk" or not FutuFetcher.has_configured_endpoint():
            return _use_yfinance()

        def _use_yfinance_with_futu_cf(
            cf_errors: List[str],
            cf_data: Optional[Dict[str, Any]] = None,
            cf_duration_ms: int = 0,
        ):
            yf_payload, yf_err, yf_ms, yf_provider = _use_yfinance()
            if (cf_errors or cf_data) and isinstance(yf_payload, dict):
                yf_copy = dict(yf_payload)
                if cf_data:
                    yf_copy["capital_flow"] = dict(cf_data)
                    yf_copy["_futu_capital_flow_chain"] = [
                        {"provider": "futu.capital_flow", "result": "ok", "duration_ms": cf_duration_ms}
                    ]
                if cf_errors:
                    yf_copy["_futu_capital_flow_errors"] = list(cf_errors)
                return yf_copy, yf_err, yf_ms, yf_provider
            return yf_payload, yf_err, yf_ms, yf_provider

        futu_fetcher = getattr(self, "_futu_fundamental_fetcher", None)
        if futu_fetcher is None:
            try:
                futu_fetcher = FutuFetcher()
                self._futu_fundamental_fetcher = futu_fetcher
            except Exception as exc:  # noqa: BLE001 - fail open to yfinance
                logger.warning("[futu-fundamental] fetcher init failed, using yfinance: %s", exc)
                return _use_yfinance()

        adapter = FutuFundamentalAdapter(futu_fetcher)
        futu_get_bundle = adapter.get_fundamental_bundle
        supports_futu_sink = False
        try:
            supports_futu_sink = "_stage_sink" in inspect.signature(futu_get_bundle).parameters
        except (TypeError, ValueError):
            supports_futu_sink = False
        futu_attempt_sinks: List[Dict[str, Any]] = []

        def _invoke_futu_bundle(sink: Optional[Dict[str, Any]] = None):
            if supports_futu_sink:
                active_sink = sink
                if active_sink is None:
                    active_sink = {
                        "lock": self._fundamental_timeout_lock,
                        "closed": False,
                        "cf_snapshot": None,
                    }
                    with self._fundamental_timeout_lock:
                        futu_attempt_sinks.append(active_sink)
                return futu_get_bundle(stock_code, _stage_sink=active_sink)
            return futu_get_bundle(stock_code)

        futu_retry_kwargs: Dict[str, Any] = {}
        try:
            if supports_futu_sink and "stage_sinks" in inspect.signature(self._run_with_retry).parameters:
                futu_retry_kwargs["stage_sinks"] = futu_attempt_sinks
        except (TypeError, ValueError):
            pass

        futu_payload, futu_err, futu_ms = self._run_with_retry(
            _invoke_futu_bundle,
            bundle_timeout,
            "fundamental_bundle_futu",
            **futu_retry_kwargs,
        )
        if futu_err is None and isinstance(futu_payload, dict):
            has_content = any(
                futu_payload.get(key)
                for key in ("growth", "earnings", "institution", "capital_flow", "belong_boards")
            )
            if has_content:
                # Futu partial success: keep the blocks it returned but do not
                # silently drop any core growth/earnings field that yfinance
                # could still provide. Decide by field gaps (not block-level
                # truthiness) so partial Futu results are supplemented.
                gaps = _field_gaps(futu_payload)
                remaining_timeout = max(bundle_timeout - futu_ms / 1000.0, 0.0)
                if gaps and remaining_timeout > 0:
                    yfinance_payload, yfinance_err, yfinance_ms = self._run_with_retry(
                        lambda: (
                            getattr(self, "_yfinance_fundamental_adapter", None) or YfinanceFundamentalAdapter()
                        ).get_fundamental_bundle(stock_code),
                        remaining_timeout,
                        "fundamental_bundle_yfinance",
                    )
                    if yfinance_err is None and isinstance(yfinance_payload, dict):
                        return _merge_bundles(futu_payload, yfinance_payload, futu_ms, yfinance_ms)
                    logger.warning(
                        "[futu-fundamental] %s yfinance supplement failed (%s); keeping partial Futu bundle",
                        stock_code,
                        yfinance_err,
                    )
                    futu_copy = dict(futu_payload)
                    futu_copy["_supplement_gaps"] = list(gaps)
                    return futu_copy, yfinance_err, futu_ms + yfinance_ms, "fundamental_bundle_futu"
                if gaps and bundle_timeout > 0:
                    futu_copy = dict(futu_payload)
                    futu_copy["_supplement_gaps"] = list(gaps)
                    return (
                        futu_copy,
                        "fundamental_bundle_yfinance supplement timeout: budget exhausted",
                        futu_ms,
                        "fundamental_bundle_futu",
                    )
                return futu_payload, None, futu_ms, "fundamental_bundle_futu"
            logger.info(
                "[futu-fundamental] %s bundle empty (status=%s), falling back to yfinance",
                stock_code,
                futu_payload.get("status"),
            )
            futu_cf_errors = [
                str(err)
                for err in (futu_payload.get("errors") or [])
                if isinstance(err, str) and err.startswith("capital_flow:")
            ]
            return _use_yfinance_with_futu_cf(futu_cf_errors)
        # Whole-bundle timeout/failure (`futu_err`): preserve `capital_flow`
        # ONLY if the `_capital_flow` step actually completed before a later
        # step (e.g. `owner_plate`) hung; if an earlier step blocked before
        # `_capital_flow` ran, `cf_snapshot` is None so unverified bundle errors
        # are never misattributed to `capital_flow`.
        with self._fundamental_timeout_lock:
            for s in futu_attempt_sinks:
                s["closed"] = True
            cf_snapshots = [s.get("cf_snapshot") for s in futu_attempt_sinks if isinstance(s.get("cf_snapshot"), tuple)]
        if cf_snapshots:
            valid_cf_data = next((snap[0] for snap in reversed(cf_snapshots) if snap[0]), None)
            last_cf_errors = cf_snapshots[-1][1] if not valid_cf_data else []
            if valid_cf_data or last_cf_errors:
                return _use_yfinance_with_futu_cf(last_cf_errors, valid_cf_data, futu_ms)
        return _use_yfinance()

    def _build_offshore_fundamental_context(
        self,
        stock_code: str,
        market: str,
        budget_seconds: Optional[float] = None,
        analysis_target: Optional[AnalysisTarget] = None,
        *, realtime_quote: Any = _REALTIME_QUOTE_UNSET,
    ) -> Dict[str, Any]:
        """HK/US fundamental aggregation via yfinance.

        Mirrors :meth:`get_fundamental_context` but skips A-share-specific
        blocks (capital_flow, dragon_tiger, sector rankings). belong_boards is
        sourced from yfinance ``info.sector`` / ``info.industry``.

        Cache, retry and fail-open semantics intentionally match the CN path so
        upstream callers see the same shape regardless of market.
        """
        from src.config import get_config

        config = get_config()
        stage_timeout = float(
            budget_seconds if budget_seconds is not None else config.fundamental_stage_timeout_seconds
        )
        stage_timeout = max(0.0, stage_timeout)
        fetch_timeout = float(config.fundamental_fetch_timeout_seconds)
        fetch_timeout = max(0.0, fetch_timeout)

        cache_ttl = int(config.fundamental_cache_ttl_seconds)
        cache_max_entries = max(0, int(getattr(config, "fundamental_cache_max_entries", 256)))
        market_today = self._get_market_today(market)
        cache_key = self._get_fundamental_cache_key(
            stock_code, stage_timeout, market_date=market_today
        )
        if cache_ttl > 0:
            self._prune_fundamental_cache(cache_ttl, cache_max_entries)
            with self._fundamental_cache_lock:
                cache_item = self._fundamental_cache.get(cache_key)
                if cache_item:
                    age = time.time() - float(cache_item.get("ts", 0))
                    if age <= cache_ttl:
                        return cache_item.get("context", {})

        result_ctx: Dict[str, Any] = {
            "market": market,
            "provider": "yfinance",
            "as_of": datetime.now(timezone.utc).isoformat(),
            "data_quality": "unavailable",
            "missing_fields": [],
            "valuation": {},
            "growth": {},
            "earnings": {},
            "institution": {},
            "capital_flow": {},
            "dragon_tiger": {},
            "boards": {},
            "belong_boards": [],
            "coverage": {},
            "source_chain": [],
            "errors": [],
        }
        start_ts = time.time()

        # Valuation: reuse realtime quote payload — yfinance returns pe/pb in the
        # same shape as AkShare, so the existing block formatter still works.
        valuation_timeout = min(fetch_timeout, stage_timeout) if stage_timeout > 0 else 0
        if realtime_quote is not _REALTIME_QUOTE_UNSET:
            quote_payload, valuation_err, valuation_ms = realtime_quote, None, 0
        elif valuation_timeout > 0:
            quote_payload, valuation_err, valuation_ms = self._run_with_retry(
                lambda: self.get_realtime_quote(stock_code, **({"analysis_target": analysis_target} if analysis_target is not None else {})),
                valuation_timeout,
                "fundamental_valuation",
            )
        else:
            quote_payload, valuation_err, valuation_ms = None, "fundamental stage timeout", 0
        valuation_payload = {
            "pe_ratio": getattr(quote_payload, "pe_ratio", None) if quote_payload else None,
            "pb_ratio": getattr(quote_payload, "pb_ratio", None) if quote_payload else None,
            "total_mv": getattr(quote_payload, "total_mv", None) if quote_payload else None,
            "circ_mv": getattr(quote_payload, "circ_mv", None) if quote_payload else None,
        }
        valuation_status = self._infer_block_status(
            valuation_payload,
            "partial" if quote_payload is not None else "not_supported",
        )
        if valuation_status == "partial" and valuation_err and not self._has_meaningful_payload(valuation_payload):
            valuation_status = "failed"
        result_ctx["valuation"] = self._build_fundamental_block(
            valuation_status,
            valuation_payload,
            self._normalize_source_chain(
                [{"provider": "realtime_quote", "result": valuation_status, "duration_ms": valuation_ms}],
                "realtime_quote",
                valuation_status,
                valuation_ms,
            ),
            [valuation_err] if valuation_err else [],
        )

        # Fundamental bundle via Futu (HK only, when OpenD is configured), then
        # fall back to yfinance for the same payload shape.
        bundle_timeout = min(fetch_timeout, max(stage_timeout - (time.time() - start_ts), 0.0))
        if bundle_timeout <= 0:
            bundle_payload, bundle_err, bundle_ms = {}, "fundamental stage timeout", 0
            bundle_provider = "fundamental_bundle_yfinance"
        else:
            bundle_payload, bundle_err, bundle_ms, bundle_provider = (
                self._fetch_offshore_fundamental_bundle(
                    stock_code,
                    market,
                    bundle_timeout,
                )
            )
        if not isinstance(bundle_payload, dict):
            bundle_payload = {}

        bundle_chain = self._normalize_source_chain(
            bundle_payload.get("source_chain", []),
            bundle_provider,
            str(bundle_payload.get("status", "not_supported")),
            bundle_ms,
        )
        adapter_errors = list(bundle_payload.get("errors", []))
        if bundle_err:
            adapter_errors.append(bundle_err)

        growth_payload = bundle_payload.get("growth", {}) if isinstance(bundle_payload.get("growth"), dict) else {}
        earnings_payload = bundle_payload.get("earnings", {}) if isinstance(bundle_payload.get("earnings"), dict) else {}
        belong_boards = bundle_payload.get("belong_boards") if isinstance(bundle_payload.get("belong_boards"), list) else []

        _non_financial_futu_prefixes = (
            "capital_flow:",
            "owner_plate:",
            "futu_adapter:owner_plate:",
            "static_info:",
            "company_profile:",
            "futu_adapter:profile:",
        )
        non_cf_adapter_errors = [
            err
            for err in adapter_errors
            if not (isinstance(err, str) and err.startswith(_non_financial_futu_prefixes))
        ]
        raw_bundle_status = str(bundle_payload.get("status", "not_supported"))
        has_financial_bundle_failure = bool(bundle_err) or (
            raw_bundle_status == "not_supported"
            and any(
                isinstance(err, str) and not err.startswith("import_yfinance:")
                for err in non_cf_adapter_errors
            )
        )
        effective_bundle_status = "failed" if has_financial_bundle_failure else raw_bundle_status
        growth_status = self._infer_block_status(growth_payload, effective_bundle_status)
        earnings_status = (
            "ok"
            if self._earnings_block_has_values(earnings_payload)
            else (
                effective_bundle_status
                if effective_bundle_status in ("failed", "partial", "not_supported")
                else "partial"
            )
        )
        unrecovered_errors = [
            str(err)
            for err in non_cf_adapter_errors
            if isinstance(err, str) and not err.startswith("import_yfinance:")
        ]

        def _err_category(err_text: str) -> str:
            low = err_text.strip().lower()
            if low.startswith(
                (
                    "income_stmt:",
                    "quarterly_income_stmt:",
                    "futu_adapter:financials:",
                    "financials:",
                    "financials_income:",
                    "financials_balance:",
                )
            ):
                return "income"
            if low.startswith(("cashflow:", "quarterly_cashflow:", "financials_cash_flow:")):
                return "cashflow"
            if low.startswith(("dividends:", "dividend_window:", "futu_adapter:dividends_and_splits:")):
                return "dividend"
            if low.startswith("splits:"):
                return "none"
            return "all"

        growth_matched_errors: List[str] = []
        earnings_matched_errors: List[str] = []
        if unrecovered_errors:
            rep_dict = earnings_payload.get("financial_report") if isinstance(earnings_payload, dict) else None
            div_dict = earnings_payload.get("dividend") if isinstance(earnings_payload, dict) else None
            has_growth_gap = not isinstance(growth_payload, dict) or any(
                not self._has_meaningful_payload(growth_payload.get(f))
                for f in ("revenue_yoy", "net_profit_yoy", "gross_margin")
            )
            has_income_gap = (
                not isinstance(rep_dict, dict)
                or not self._has_meaningful_payload(rep_dict.get("revenue"))
                or not self._has_meaningful_payload(rep_dict.get("net_profit_parent"))
            )
            has_dividend_gap = not self._dividend_contract_has_values(div_dict)
            has_cashflow_gap = not isinstance(rep_dict, dict) or (
                not self._has_meaningful_payload(rep_dict.get("operating_cash_flow"))
                and not self._has_meaningful_payload(rep_dict.get("cashflow"))
                and not self._has_meaningful_payload(rep_dict.get("cash_flow"))
            )

            g_errs = [
                e for e in unrecovered_errors if has_growth_gap and _err_category(e) in {"all", "income"}
            ]
            e_errs = [
                e
                for e in unrecovered_errors
                if (has_income_gap and _err_category(e) in {"all", "income"})
                or (has_cashflow_gap and _err_category(e) in {"all", "cashflow"})
                or (has_dividend_gap and _err_category(e) in {"all", "dividend"})
            ]
            growth_matched_errors = g_errs
            earnings_matched_errors = e_errs
            if g_errs:
                growth_status = "partial" if self._has_meaningful_payload(growth_payload) else "failed"
            if e_errs:
                earnings_status = "partial" if self._earnings_block_has_values(earnings_payload) else "failed"

        result_ctx["growth"] = self._build_fundamental_block(
            growth_status,
            growth_payload,
            bundle_chain,
            [] if growth_status == "ok" else growth_matched_errors,
        )
        result_ctx["earnings"] = self._build_fundamental_block(
            earnings_status,
            earnings_payload,
            bundle_chain,
            [] if earnings_status == "ok" else earnings_matched_errors,
        )

        # capital_flow / dragon_tiger / boards: Futu fills capital_flow and
        # belong_boards for HK; everything else keeps not_supported (fail-open).
        futu_capital_flow = (
            bundle_payload.get("capital_flow")
            if isinstance(bundle_payload.get("capital_flow"), dict) and bundle_payload.get("capital_flow")
            else {}
        )
        futu_cf_errors = [
            str(err)
            for err in (
                *adapter_errors,
                *(
                    bundle_payload.get("_futu_capital_flow_errors")
                    if isinstance(bundle_payload.get("_futu_capital_flow_errors"), list)
                    else ()
                ),
            )
            if isinstance(err, str) and err.startswith("capital_flow:")
        ]
        if futu_capital_flow:
            cf_chain = (
                list(bundle_payload.get("_futu_capital_flow_chain"))
                if isinstance(bundle_payload.get("_futu_capital_flow_chain"), list)
                and bundle_payload.get("_futu_capital_flow_chain")
                else bundle_chain
            )
            result_ctx["capital_flow"] = self._build_fundamental_block(
                "ok" if futu_capital_flow.get("latest") or futu_capital_flow.get("rows") else "partial",
                futu_capital_flow,
                cf_chain,
                [],
            )
        elif futu_cf_errors:
            result_ctx["capital_flow"] = self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "futu.capital_flow", "result": "failed", "duration_ms": bundle_ms}],
                futu_cf_errors,
            )
        else:
            result_ctx["capital_flow"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported for this source"],
            )
        result_ctx["dragon_tiger"] = self._build_fundamental_block(
            "not_supported",
            {},
            [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
            ["not supported for offshore market"],
        )
        futu_boards = (
            bundle_payload.get("belong_boards")
            if isinstance(bundle_payload.get("belong_boards"), list) and bundle_payload.get("belong_boards")
            else []
        )
        if futu_boards:
            result_ctx["boards"] = self._build_fundamental_block(
                "ok",
                {"boards": futu_boards},
                bundle_chain,
                [],
            )
        else:
            result_ctx["boards"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported for offshore market"],
            )

        # institution: tw (台股) has a free official 三大法人 (institutional net buy/sell)
        # feed (TWSE T86 / TPEx OpenAPI); every other offshore market keeps not_supported.
        # tw-only + strictly additive + fail-open: any error or no-data -> not_supported,
        # which never interrupts the main analysis. Raw net figures only — no derived
        # signal / score / schema (per the v2 scope confirmed on issue #1777).
        tw_record = None
        if market == "tw":
            fetcher = getattr(self, "_tw_institutional_fetcher", None)
            if fetcher is None:
                # Wiring (import + construct) is a one-time op; a failure here is a
                # programming / deploy bug, so log it LOUD (error). Still fail-open
                # (never interrupt the main analysis — a hard requirement of #1777).
                try:
                    from data_provider.tw_institutional_fetcher import TwInstitutionalFetcher

                    fetcher = TwInstitutionalFetcher()
                    self._tw_institutional_fetcher = fetcher
                except Exception as exc:  # noqa: BLE001 - wiring failure: loud but fail-open
                    logger.error("[tw-inst] fetcher init failed (wiring bug?) code=%s: %s", stock_code, exc)
                    fetcher = None
            # fetch_timeout == 0 disables per-fetch fundamental fetches (same as valuation /
            # bundle above, which gate on fetch_timeout); honour that for institution too so
            # the FUNDAMENTAL_FETCH_TIMEOUT_SECONDS=0 config semantic is not bypassed.
            if fetcher is not None and fetch_timeout > 0:
                # The tw institution block is a WHOLE-MARKET download (~4-5s), far slower
                # than the per-symbol quote/bundle fetches, and it is the LAST offshore
                # block. When enabled, give it the full REMAINING stage budget rather than
                # the ~3s per-fetch cap that starves it and makes the first/only stock of a
                # run coin-flip between ok and not_supported. Bounded by the stage deadline
                # via _run_with_retry, so it fails open (never blocks).
                inst_timeout = max(stage_timeout - (time.time() - start_ts), 0.0)
                if inst_timeout > 0:
                    tw_record, inst_err, _inst_ms = self._run_with_retry(
                        lambda: fetcher.get_institutional_net(stock_code),
                        inst_timeout,
                        "fundamental_tw_institution",
                    )
                    if inst_err:
                        logger.warning("[tw-inst] fetch failed/timeout code=%s: %s", stock_code, inst_err)
                else:
                    tw_record = None
        # status 'ok' only when the record carries all core net figures (a genuine 0 is
        # kept — 0 is not None); None / missing core field / fetch failure -> not_supported.
        _tw_core = ("foreign_net", "trust_net", "dealer_net", "total_net")
        if tw_record is not None and all(tw_record.get(key) is not None for key in _tw_core):
            institution_status = "ok"
            result_ctx["institution"] = self._build_fundamental_block(
                "ok",
                {
                    "foreign_net": tw_record.get("foreign_net"),
                    "trust_net": tw_record.get("trust_net"),
                    "dealer_net": tw_record.get("dealer_net"),
                    "total_net": tw_record.get("total_net"),
                    "unit": tw_record.get("unit"),
                    "date": tw_record.get("date"),
                    "source": tw_record.get("source"),
                },
                [{"provider": tw_record.get("source", "tw-institutional"), "result": "ok", "duration_ms": 0}],
                [],
            )
        else:
            institution_status = "not_supported"
            result_ctx["institution"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported for offshore market"],
            )

        result_ctx["belong_boards"] = belong_boards or futu_boards

        capital_flow_status = result_ctx["capital_flow"].get("status", "not_supported")
        boards_status = result_ctx["boards"].get("status", "not_supported")
        block_statuses = {
            "valuation": result_ctx["valuation"].get("status", "not_supported"),
            "growth": growth_status,
            "earnings": earnings_status,
            "institution": institution_status,
            "capital_flow": capital_flow_status,
            "dragon_tiger": "not_supported",
            "boards": boards_status,
        }
        result_ctx["coverage"] = block_statuses
        for block in ("valuation", "growth", "earnings", "institution", "capital_flow", "dragon_tiger", "boards"):
            result_ctx["errors"].extend(result_ctx[block].get("errors", []))
            result_ctx["source_chain"].extend(result_ctx[block].get("source_chain", []))

        active_statuses = {
            "valuation": valuation_status,
            "growth": growth_status,
            "earnings": earnings_status,
            "capital_flow": capital_flow_status,
            "boards": boards_status,
        }
        # tw institution (when present) counts toward the OVERALL status so a report that
        # only has 三大法人 data still surfaces fundamentals (consumers key off the top-level
        # status). Futu capital_flow / boards count the same way when they are available.
        status_values = list(active_statuses.values())
        if institution_status == "ok":
            status_values.append("ok")
        non_cf_supported_statuses = [
            status
            for block_key, status in active_statuses.items()
            if block_key != "capital_flow" and status != "not_supported"
        ]
        if institution_status == "ok":
            non_cf_supported_statuses.append("ok")
        supported_statuses = [value for value in status_values if value != "not_supported"]
        if not supported_statuses:
            result_ctx["status"] = "not_supported"
            result_ctx["data_quality"] = "unavailable"
        elif (
            non_cf_supported_statuses
            and all(value == "failed" for value in non_cf_supported_statuses)
            and capital_flow_status in {"failed", "not_supported"}
        ):
            result_ctx["status"] = "failed"
            result_ctx["data_quality"] = "unavailable"
        elif "failed" in status_values or "partial" in status_values:
            result_ctx["status"] = "partial"
            result_ctx["data_quality"] = "partial"
        else:
            result_ctx["status"] = "ok"
            result_ctx["data_quality"] = "ok"
        result_ctx["missing_fields"] = [
            block for block, status in active_statuses.items() if status != "ok"
        ]

        result_ctx["elapsed_ms"] = int((time.time() - start_ts) * 1000)
        if cache_ttl > 0 and self._should_cache_fundamental_context(result_ctx):
            with self._fundamental_cache_lock:
                self._fundamental_cache[cache_key] = {
                    "ts": time.time(),
                    "context": result_ctx,
                }
            self._prune_fundamental_cache(cache_ttl, cache_max_entries)
        return result_ctx

    def build_failed_fundamental_context(self, stock_code: str, reason: str) -> Dict[str, Any]:
        """Build a consistent failed-context payload for caller-side fallback."""
        market = _market_tag(stock_code)
        block_names = (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        )
        blocks = {
            block: self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                [reason],
            )
            for block in block_names
        }
        return {
            "market": market,
            "status": "failed",
            "coverage": {block: "failed" for block in block_names},
            "source_chain": [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
            "errors": [reason],
            **blocks,
        }

    def build_not_supported_fundamental_context(
        self, stock_code: str, reason: str
    ) -> Dict[str, Any]:
        """Build a consistent not-supported payload without calling providers."""
        return self._build_market_not_supported(_market_tag(stock_code), reason)

    def get_fundamental_context(
        self,
        stock_code: str,
        budget_seconds: Optional[float] = None,
        *, analysis_target: Optional[AnalysisTarget] = None,
        realtime_quote: Any = _REALTIME_QUOTE_UNSET,
    ) -> Dict[str, Any]:
        """
        Aggregate fundamental blocks with fail-open semantics.

        Reuse a supplied quote (including None after a failed/disabled fetch).
        Omit realtime_quote to fetch valuation for standalone callers.
        """
        from src.config import get_config

        config = get_config()
        if not config.enable_fundamental_pipeline:
            return self._build_market_not_supported(
                market=_market_tag(stock_code),
                reason="fundamental pipeline disabled",
            )

        stock_code = normalize_stock_code(stock_code)
        market = _market_tag(stock_code)
        is_etf = _is_etf_code(stock_code)
        if market in {"us", "hk", "jp", "kr", "tw", "au"}:
            return self._build_offshore_fundamental_context(
                stock_code,
                market=market,
                budget_seconds=budget_seconds,
                realtime_quote=realtime_quote,
                **({"analysis_target": analysis_target} if analysis_target is not None else {}),
            )

        stage_timeout = float(
            budget_seconds if budget_seconds is not None else config.fundamental_stage_timeout_seconds
        )
        stage_timeout = max(0.0, stage_timeout)
        fetch_timeout = float(config.fundamental_fetch_timeout_seconds)
        fetch_timeout = max(0.0, fetch_timeout)

        cache_ttl = int(config.fundamental_cache_ttl_seconds)
        cache_max_entries = max(0, int(getattr(config, "fundamental_cache_max_entries", 256)))
        market_today = self._get_market_today(market)
        cache_key = self._get_fundamental_cache_key(
            stock_code, stage_timeout, market_date=market_today
        )
        if cache_ttl > 0:
            self._prune_fundamental_cache(cache_ttl, cache_max_entries)
            with self._fundamental_cache_lock:
                cache_item = self._fundamental_cache.get(cache_key)
                if cache_item:
                    age = time.time() - float(cache_item.get("ts", 0))
                    if age <= cache_ttl:
                        return cache_item.get("context", {})

        remaining_seconds = stage_timeout
        result_ctx: Dict[str, Any] = {
            "market": market,
            "valuation": {},
            "growth": {},
            "earnings": {},
            "institution": {},
            "capital_flow": {},
            "dragon_tiger": {},
            "boards": {},
            "coverage": {},
            "source_chain": [],
            "errors": [],
        }

        start_ts = time.time()

        def _consume_budget(consumed_ms: int) -> None:
            nonlocal remaining_seconds
            remaining_seconds = max(0.0, remaining_seconds - consumed_ms / 1000.0)

        valuation_timeout = min(fetch_timeout, remaining_seconds)
        if realtime_quote is not _REALTIME_QUOTE_UNSET:
            quote_payload, valuation_err, valuation_ms = realtime_quote, None, 0
        elif valuation_timeout > 0:
            quote_payload, valuation_err, valuation_ms = self._run_with_retry(
                lambda: self.get_realtime_quote(stock_code, **({"analysis_target": analysis_target} if analysis_target is not None else {})),
                valuation_timeout,
                "fundamental_valuation",
            )
            _consume_budget(valuation_ms)
        else:
            quote_payload, valuation_err, valuation_ms = None, "fundamental stage timeout", 0

        valuation_payload = {
            "pe_ratio": getattr(quote_payload, "pe_ratio", None) if quote_payload else None,
            "pb_ratio": getattr(quote_payload, "pb_ratio", None) if quote_payload else None,
            "total_mv": getattr(quote_payload, "total_mv", None) if quote_payload else None,
            "circ_mv": getattr(quote_payload, "circ_mv", None) if quote_payload else None,
        }
        valuation_status = self._infer_block_status(
            valuation_payload,
            "partial" if quote_payload is not None else "not_supported",
        )
        if valuation_status == "partial" and valuation_err and not self._has_meaningful_payload(valuation_payload):
            valuation_status = "failed"
        result_ctx["valuation"] = self._build_fundamental_block(
            valuation_status,
            valuation_payload,
            self._normalize_source_chain(
                [{"provider": "realtime_quote", "result": valuation_status, "duration_ms": valuation_ms}],
                "realtime_quote",
                valuation_status,
                valuation_ms,
            ),
            [valuation_err] if valuation_err else [],
        )

        # growth / earnings / institution (one AkShare call)
        if remaining_seconds <= 0:
            bundle_status = "failed"
            bundle_payload: Dict[str, Any] = {}
            bundle_errors = ["fundamental stage timeout"]
            bundle_ms = 0
        else:
            bundle_timeout = min(fetch_timeout, remaining_seconds)
            bundle_payload, bundle_err_msg, bundle_ms = self._run_with_retry(
                lambda: self._call_fundamental_bundle(stock_code, reference_date=market_today),
                bundle_timeout,
                "fundamental_bundle",
                quarantine_key=("akshare", "fundamental_bundle"),
            )
            _consume_budget(bundle_ms)
            if not isinstance(bundle_payload, dict):
                bundle_status = "failed"
                bundle_payload = {}
                bundle_errors = ["fundamental_bundle failed"]
                if bundle_err_msg:
                    bundle_errors.append(bundle_err_msg)
            else:
                bundle_status = str(bundle_payload.get("status", "not_supported"))
                bundle_errors = [bundle_err_msg] if bundle_err_msg else []

        bundle_chain = self._normalize_source_chain(
            bundle_payload.get("source_chain", []),
            "fundamental_bundle",
            bundle_status,
            bundle_ms,
        ) if isinstance(bundle_payload, dict) else self._normalize_source_chain(
            None,
            "fundamental_bundle",
            bundle_status,
            bundle_ms,
        )
        growth_payload = bundle_payload.get("growth", {}) if isinstance(bundle_payload, dict) else {}
        earnings_payload = bundle_payload.get("earnings", {}) if isinstance(bundle_payload, dict) else {}
        institution_payload = bundle_payload.get("institution", {}) if isinstance(bundle_payload, dict) else {}
        if not isinstance(growth_payload, dict):
            growth_payload = {}
        else:
            growth_payload = dict(growth_payload)
        if not isinstance(earnings_payload, dict):
            earnings_payload = {}
        else:
            earnings_payload = dict(earnings_payload)
        if not isinstance(institution_payload, dict):
            institution_payload = {}
        else:
            institution_payload = dict(institution_payload)

        # Derive TTM dividend yield from already-fetched quote price; avoid extra quote calls.
        earnings_extra_errors: List[str] = []
        dividend_payload = earnings_payload.get("dividend")
        if isinstance(dividend_payload, dict):
            dividend_payload = dict(dividend_payload)
            ttm_cash_raw = dividend_payload.get("ttm_cash_dividend_per_share")
            ttm_cash = None
            if ttm_cash_raw is not None:
                try:
                    ttm_cash = float(ttm_cash_raw)
                except (TypeError, ValueError):
                    earnings_extra_errors.append("invalid_ttm_cash_dividend_per_share")
            if isinstance(quote_payload, dict):
                latest_price_raw = quote_payload.get("price")
            else:
                latest_price_raw = getattr(quote_payload, "price", None) if quote_payload else None
            latest_price = None
            if latest_price_raw is not None:
                try:
                    latest_price = float(latest_price_raw)
                except (TypeError, ValueError):
                    latest_price = None
            ttm_yield = None
            if ttm_cash is not None:
                if latest_price is not None and latest_price > 0:
                    ttm_yield = round(ttm_cash / latest_price * 100.0, 4)
                else:
                    earnings_extra_errors.append("invalid_price_for_ttm_dividend_yield")

            dividend_payload["ttm_dividend_yield_pct"] = ttm_yield
            if ttm_yield is not None:
                dividend_payload["yield_formula"] = "ttm_cash_dividend_per_share / latest_price * 100"
            earnings_payload["dividend"] = dividend_payload

        adapter_errors = list(bundle_payload.get("errors", [])) if isinstance(bundle_payload, dict) else []
        adapter_errors.extend(bundle_errors)
        growth_errors = list(adapter_errors)
        earnings_errors = list(adapter_errors)
        earnings_errors.extend(earnings_extra_errors)
        institution_errors = list(adapter_errors)

        growth_status = self._infer_block_status(growth_payload, bundle_status)
        earnings_status = self._infer_block_status(earnings_payload, bundle_status)
        institution_status = self._infer_block_status(institution_payload, bundle_status)

        result_ctx["growth"] = self._build_fundamental_block(
            growth_status,
            growth_payload,
            bundle_chain,
            growth_errors,
        )
        result_ctx["earnings"] = self._build_fundamental_block(
            earnings_status,
            earnings_payload,
            bundle_chain,
            earnings_errors,
        )
        result_ctx["institution"] = self._build_fundamental_block(
            institution_status,
            institution_payload,
            bundle_chain,
            institution_errors,
        )

        # capital flow
        if is_etf:
            result_ctx["capital_flow"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["etf not fully supported"],
            )
            result_ctx["dragon_tiger"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["etf not fully supported"],
            )
            result_ctx["boards"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["etf not fully supported"],
            )
            result_ctx["status"] = "partial"
        else:
            capital_flow_budget = min(fetch_timeout, remaining_seconds)
            capital_flow_start = time.time()
            result_ctx["capital_flow"] = self.get_capital_flow_context(
                stock_code,
                budget_seconds=capital_flow_budget,
            )
            _consume_budget(int((time.time() - capital_flow_start) * 1000))

            dragon_tiger_budget = min(fetch_timeout, remaining_seconds)
            dragon_tiger_start = time.time()
            result_ctx["dragon_tiger"] = self.get_dragon_tiger_context(
                stock_code,
                budget_seconds=dragon_tiger_budget,
            )
            _consume_budget(int((time.time() - dragon_tiger_start) * 1000))

            result_ctx["boards"] = self.get_board_context(
                stock_code,
                budget_seconds=min(fetch_timeout, remaining_seconds),
            )

        block_statuses = {
            "valuation": result_ctx["valuation"].get("status", "not_supported"),
            "growth": result_ctx["growth"].get("status", "not_supported"),
            "earnings": result_ctx["earnings"].get("status", "not_supported"),
            "institution": result_ctx["institution"].get("status", "not_supported"),
            "capital_flow": result_ctx["capital_flow"].get("status", "not_supported"),
            "dragon_tiger": result_ctx["dragon_tiger"].get("status", "not_supported"),
            "boards": result_ctx["boards"].get("status", "not_supported"),
        }
        result_ctx["coverage"] = block_statuses
        for block in (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        ):
            result_ctx["errors"].extend(result_ctx[block].get("errors", []))
            result_ctx["source_chain"].extend(result_ctx[block].get("source_chain", []))

        if is_etf:
            # Keep ETF downgrade semantics for overall status even when valuation is available.
            result_ctx["status"] = (
                "not_supported" if all(value == "not_supported" for value in block_statuses.values()) else "partial"
            )
        elif all(value == "not_supported" for value in block_statuses.values()):
            result_ctx["status"] = "not_supported"
        elif "failed" in block_statuses.values() or "partial" in block_statuses.values():
            result_ctx["status"] = "partial"
        else:
            result_ctx["status"] = "ok"

        result_ctx["elapsed_ms"] = int((time.time() - start_ts) * 1000)
        if cache_ttl > 0 and self._should_cache_fundamental_context(result_ctx):
            with self._fundamental_cache_lock:
                self._fundamental_cache[cache_key] = {
                    "ts": time.time(),
                    "context": result_ctx,
                }
            self._prune_fundamental_cache(cache_ttl, cache_max_entries)
        return result_ctx

    def _supplement_capital_flow_from_fetchers(
        self,
        stock_code: str,
        payload: Dict[str, Any],
        budget_seconds: float,
    ) -> None:
        """主链路未取到个股资金流时，尝试实现了 get_capital_flow 的补充数据源（如妙想）。

        每次补充调用都通过 _run_with_timeout 受剩余阶段预算硬约束，
        不突破 FUNDAMENTAL_*_TIMEOUT_SECONDS 的 fail-open 语义；
        就地更新 payload 的 stock_flow / source_chain / errors。
        """
        stock_flow = payload.get("stock_flow") or {}
        if isinstance(stock_flow, dict) and any(v is not None for v in stock_flow.values()):
            return
        # 仅尝试声明了本市场资金流能力的补充源;与外层预算探测共用同一市场口径
        eligible_fetchers = [] if _is_non_cn_request(stock_code) else [
            f for f in self._get_fetchers_snapshot()
            if callable(getattr(f, "get_capital_flow", None))
            and "cn" in (getattr(f, "capital_flow_markets", None) or set())
        ]
        remaining = max(0.0, float(budget_seconds))
        for fetcher in eligible_fetchers:
            if remaining <= 0:
                if isinstance(payload.get("errors"), list):
                    exhausted_msg = (
                        "stock_sector_fund_flow_rank:capital_flow supplement budget exhausted"
                        if payload.get("_sector_rank_exhausted_budget")
                        else "capital_flow supplement budget exhausted"
                    )
                    payload["errors"].append(exhausted_msg)
                break
            getter = fetcher.get_capital_flow
            supplemental, sup_err, sup_cost_ms = self._run_with_timeout(
                lambda f=getter: f(stock_code),
                remaining,
                "capital_flow_supplement",
                quarantine_key=(fetcher.name, "capital_flow"),
            )
            remaining = max(0.0, remaining - sup_cost_ms / 1000.0)
            if isinstance(supplemental, dict) and supplemental.get("errors"):
                payload.setdefault("errors", []).extend(supplemental["errors"])
            if isinstance(supplemental, dict) and supplemental.get("stock_flow"):
                payload["stock_flow"] = supplemental["stock_flow"]
                if supplemental.get("source_chain"):
                    payload.setdefault("source_chain", []).extend(supplemental["source_chain"])
                logger.info(
                    "[capital flow] %s supplemented stock capital flow via %s (%dms)",
                    stock_code,
                    fetcher.name,
                    sup_cost_ms,
                )
                break
            if sup_err:
                if isinstance(payload.get("errors"), list):
                    payload["errors"].append(f"{fetcher.name}: {sup_err}")
                logger.warning("[capital flow] %s failed to fetch %s: %s", fetcher.name, stock_code, sup_err)

    def get_capital_flow_context(self, stock_code: str, budget_seconds: Optional[float] = None) -> Dict[str, Any]:
        """资金流向块（fail-open）。"""
        from src.config import get_config

        config = get_config()
        stock_code = normalize_stock_code(stock_code)
        timeout = float(budget_seconds if budget_seconds is not None else config.fundamental_fetch_timeout_seconds)
        # 与预算探测/补充循环同口径(_market_tag 不识别 .US/.N/.O 后缀)
        if _is_non_cn_request(stock_code) or _is_etf_code(stock_code):
            return self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported"],
            )

        if timeout <= 0:
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                ["fundamental stage timeout"],
            )
        # 主适配器（akshare/东财）在存在补充数据源时只分配部分预算；东财被限流时重试会耗尽
        # 全部预算，预留余量给实现了 get_capital_flow 的补充数据源（如妙想）。
        # 无补充数据源时保持原有全额预算，不影响未配置 MX_APIKEY 的部署。
        non_cn_request = _is_non_cn_request(stock_code)
        cn_capital_flow_supplement_fetchers = [] if non_cn_request else [
            f for f in self._get_fetchers_snapshot()
            if callable(getattr(f, "get_capital_flow", None))
            and "cn" in (getattr(f, "capital_flow_markets", None) or set())
        ]
        has_capital_flow_supplement = bool(cn_capital_flow_supplement_fetchers)
        adapter_budget = timeout * 0.6 if (timeout > 0 and has_capital_flow_supplement) else timeout
        fundamental_adapter = getattr(self, "_fundamental_adapter", None)
        adapter_get_cf = getattr(fundamental_adapter, "get_capital_flow", None)
        supports_stage_sink = False
        if callable(adapter_get_cf):
            try:
                supports_stage_sink = "_stage_sink" in inspect.signature(adapter_get_cf).parameters
            except (TypeError, ValueError):
                supports_stage_sink = False
        attempt_sinks: List[Dict[str, Any]] = []

        def _invoke_capital_flow(sink: Optional[Dict[str, Any]] = None):
            getter = adapter_get_cf
            use_sink = supports_stage_sink
            if not callable(getter):
                lazy_adapter = getattr(self, "_fundamental_adapter", None) or AkshareFundamentalAdapter()
                getter = lazy_adapter.get_capital_flow
                try:
                    use_sink = "_stage_sink" in inspect.signature(getter).parameters
                except (TypeError, ValueError):
                    use_sink = False
            if use_sink:
                active_sink = sink
                if active_sink is None:
                    active_sink = {
                        "lock": self._fundamental_timeout_lock,
                        "closed": False,
                        "snapshot": None,
                    }
                    with self._fundamental_timeout_lock:
                        attempt_sinks.append(active_sink)
                return getter(stock_code, _stage_sink=active_sink)
            return getter(stock_code)

        cf_retry_kwargs: Dict[str, Any] = {"quarantine_key": ("akshare", "capital_flow")}
        try:
            if supports_stage_sink and "stage_sinks" in inspect.signature(self._run_with_retry).parameters:
                cf_retry_kwargs["stage_sinks"] = attempt_sinks
        except (TypeError, ValueError):
            pass

        payload, err, cost_ms = self._run_with_retry(
            _invoke_capital_flow,
            adapter_budget,
            "capital_flow",
            **cf_retry_kwargs,
        )
        if not isinstance(payload, dict):
            with self._fundamental_timeout_lock:
                for s in attempt_sinks:
                    s["closed"] = True
                attempt_snapshots = [s.get("snapshot") for s in attempt_sinks]
            prior_valid_snapshot = next(
                (snap for snap in reversed(attempt_snapshots) if isinstance(snap, tuple) and snap[0]),
                None,
            )
            last_attempt_snapshot = (
                attempt_snapshots[-1]
                if attempt_snapshots and isinstance(attempt_snapshots[-1], tuple)
                else None
            )
            chosen_snapshot = prior_valid_snapshot or last_attempt_snapshot
            if chosen_snapshot is not None:
                recovered_stock_flow, recovered_stock_errors, recovered_chain = chosen_snapshot
                sector_err = f"stock_sector_fund_flow_rank:{err or 'capital_flow failed'}"
                payload = {
                    "status": (
                        "partial"
                        if recovered_stock_flow or not recovered_stock_errors
                        else "failed"
                    ),
                    "stock_flow": dict(recovered_stock_flow),
                    "sector_rankings": {"top": [], "bottom": []},
                    "source_chain": list(recovered_chain),
                    "errors": [*recovered_stock_errors, sector_err],
                    "_sector_rank_exhausted_budget": True,
                }
                err = None
            else:
                payload = {
                    "status": "failed",
                    "stock_flow": {},
                    "sector_rankings": {"top": [], "bottom": []},
                    "source_chain": [],
                    "errors": [err or "capital_flow failed"],
                }

        # 主链路（akshare/东财）未取到个股资金流时，用剩余预算尝试补充数据源（如妙想）
        remaining_budget = max(0.0, timeout - cost_ms / 1000.0)
        self._supplement_capital_flow_from_fetchers(stock_code, payload, remaining_budget)

        stock_flow = payload.get("stock_flow") or {}
        sector_rankings = payload.get("sector_rankings") or {}
        has_stock_flow = False
        if isinstance(stock_flow, dict):
            has_stock_flow = any(v is not None for v in stock_flow.values())
        has_sector_rankings = bool(sector_rankings.get("top")) or bool(sector_rankings.get("bottom"))
        adapter_status = str(payload.get("status", "not_supported"))
        merged_errors = list(payload.get("errors", []))
        if err and err not in merged_errors:
            merged_errors.append(err)
        if adapter_status == "failed" and not has_stock_flow and not has_sector_rankings:
            # 主适配器失败且无补充数据源可用：保持原 failed 语义
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": cost_ms}],
                merged_errors,
            )
        if has_stock_flow or has_sector_rankings:
            capital_flow_status = "ok"
        elif adapter_status == "not_supported":
            capital_flow_status = "not_supported"
        else:
            capital_flow_status = "partial"

        return self._build_fundamental_block(
            capital_flow_status,
            {
                "stock_flow": payload.get("stock_flow", {}),
                "sector_rankings": payload.get("sector_rankings", {}),
            },
            self._normalize_source_chain(
                payload.get("source_chain", []),
                "capital_flow",
                capital_flow_status,
                cost_ms,
            ),
            merged_errors,
        )

    def get_dragon_tiger_context(self, stock_code: str, budget_seconds: Optional[float] = None) -> Dict[str, Any]:
        """龙虎榜块（fail-open）。"""
        from src.config import get_config

        config = get_config()
        stock_code = normalize_stock_code(stock_code)
        timeout = float(budget_seconds if budget_seconds is not None else config.fundamental_fetch_timeout_seconds)
        if _market_tag(stock_code) != "cn" or _is_etf_code(stock_code):
            return self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported"],
            )

        if timeout <= 0:
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                ["fundamental stage timeout"],
            )
        payload, err, cost_ms = self._run_with_retry(
            lambda: self._fundamental_adapter.get_dragon_tiger_flag(stock_code),
            timeout,
            "dragon_tiger",
            quarantine_key=("akshare", "dragon_tiger"),
        )
        if not isinstance(payload, dict):
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": cost_ms}],
                [err or "dragon_tiger failed"],
            )
        return self._build_fundamental_block(
            (payload.get("status") if isinstance(payload.get("status"), str) else "partial"),
            {
                "is_on_list": bool(payload.get("is_on_list", False)),
                "recent_count": int(payload.get("recent_count", 0)),
                "latest_date": payload.get("latest_date"),
            },
            self._normalize_source_chain(
                payload.get("source_chain", []),
                "dragon_tiger",
                str(payload.get("status", "ok")),
                cost_ms,
            ),
            list(payload.get("errors", [])) + ([err] if err else []),
        )

    def get_board_context(self, stock_code: str, budget_seconds: Optional[float] = None) -> Dict[str, Any]:
        """板块榜单块（fail-open）。"""
        from src.config import get_config

        config = get_config()
        stock_code = normalize_stock_code(stock_code)
        timeout = float(budget_seconds if budget_seconds is not None else config.fundamental_fetch_timeout_seconds)
        if _market_tag(stock_code) != "cn" or _is_etf_code(stock_code):
            return self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported"],
            )

        if timeout <= 0:
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                ["fundamental stage timeout"],
            )

        def task() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], str]:
            return self._get_sector_rankings_with_meta(5)

        rankings, err, cost_ms = self._run_with_retry(task, timeout, "boards")
        if isinstance(rankings, tuple) and len(rankings) == 4:
            top, bottom, chain, chain_error = rankings
            if chain_error and not err:
                err = chain_error
            if not top and not bottom:
                return self._build_fundamental_block(
                    "failed",
                    {},
                    chain if chain else [{"provider": "sector_rankings", "result": "failed", "duration_ms": cost_ms}],
                    [err or "boards empty from all sources"],
                )
            board_status = "ok" if top and bottom else "partial"
            return self._build_fundamental_block(
                board_status,
                {"top": top or [], "bottom": bottom or []},
                chain if chain else self._normalize_source_chain(
                    ["sector_rankings"],
                    "boards",
                    board_status,
                    cost_ms,
                ),
                [err] if err else [],
            )

        return self._build_fundamental_block(
            "failed",
            {},
            [{"provider": "sector_rankings", "result": "failed", "duration_ms": cost_ms}],
            [err or "boards failed"],
        )

    def _get_sector_rankings_with_meta(
            self,
            n: int = 5,
        ) -> Tuple[List[Dict], List[Dict], List[Dict[str, Any]], str]:
            """Get sector rankings with ordered fallback chain metadata."""
            source_chain: List[Dict[str, Any]] = []
            last_error = ""

            # 直接遍历管理器已经按 priority 排好序的数据源列表
            for fetcher in self._fetchers:
                if not hasattr(fetcher, 'get_sector_rankings'):
                    continue

                start = time.time()
                try:
                    data = fetcher.get_sector_rankings(n)
                    duration_ms = int((time.time() - start) * 1000)
                    if data and data[0] is not None and data[1] is not None:
                        source_chain.append(
                            {
                                "provider": fetcher.name,
                                "result": "ok",
                                "duration_ms": duration_ms,
                            }
                        )
                        logger.info(f"[{fetcher.name}] fetched sector rankings")
                        return data[0], data[1], source_chain, ""

                    last_error = f"{fetcher.name}返回空结果"
                    source_chain.append(
                        {
                            "provider": fetcher.name,
                            "result": "empty",
                            "duration_ms": duration_ms,
                            "error": last_error,
                        }
                    )
                except Exception as e:
                    error_type, error_reason = summarize_exception(e)
                    last_error = f"{fetcher.name} ({error_type}) {error_reason}"
                    duration_ms = int((time.time() - start) * 1000)
                    source_chain.append(
                        {
                            "provider": fetcher.name,
                            "result": "failed",
                            "duration_ms": duration_ms,
                            "error": error_reason,
                        }
                    )
                    logger.warning(f"[{fetcher.name}] failed to fetch sector rankings: {error_reason}")

            return [], [], source_chain, last_error

    def get_sector_rankings(self, n: int = 5) -> Tuple[List[Dict], List[Dict]]:
        """获取板块涨跌榜（自动切换数据源）"""
        # 按需求固定回退顺序：Akshare(EM) -> Akshare(Sina) -> Tushare -> Efinance
        top, bottom, source_chain, last_error = self._get_sector_rankings_with_meta(n)
        if top or bottom:
            return top, bottom
        log_error = last_error
        if source_chain:
            last_attempt = source_chain[-1]
            if last_attempt.get("result") == "empty":
                provider = last_attempt.get("provider") or "unknown"
                log_error = f"{provider} returned empty result"
        if not log_error:
            log_error = "no available data source"
        logger.warning(f"[sector rankings] all sources failed, last error: {log_error}")
        return [], []

    @staticmethod
    def _copy_ranking_rows(rows: List[Dict]) -> List[Dict]:
        return [dict(row) if isinstance(row, dict) else row for row in rows or []]

    @classmethod
    def clear_concept_rankings_cache_for_tests(cls) -> None:
        with cls._concept_rankings_cache_lock:
            cls._concept_rankings_cache.clear()

    def get_concept_rankings(self, n: int = 5, *, specific_themes: bool = False) -> Tuple[List[Dict], List[Dict]]:
        """获取概念/题材涨跌榜（自动切换数据源）。"""
        try:
            normalized_n = int(n)
        except (TypeError, ValueError):
            normalized_n = 5
        if normalized_n <= 0:
            normalized_n = 5

        last_error = ""
        now = time.monotonic()
        cache_key = (normalized_n, specific_themes)
        ranking_options = {"specific_themes": True} if specific_themes else {}

        with self.__class__._concept_rankings_cache_lock:
            cached = self.__class__._concept_rankings_cache.get(cache_key)
            if cached and cached[0] > now:
                logger.debug("[concept rankings] shared cache hit n=%s", normalized_n)
                return self._copy_ranking_rows(cached[1]), self._copy_ranking_rows(cached[2])

            top: List[Dict] = []
            bottom: List[Dict] = []
            for fetcher in self._get_fetchers_snapshot():
                try:
                    data = fetcher.get_concept_rankings(normalized_n, **ranking_options)
                    if data and (data[0] or data[1]):
                        top = data[0] or []
                        bottom = data[1] or []
                        logger.info(f"[{fetcher.name}] fetched concept rankings")
                        break
                    last_error = f"{fetcher.name} returned empty result"
                except Exception as e:
                    error_type, error_reason = summarize_exception(e)
                    last_error = f"{fetcher.name} ({error_type}) {error_reason}"
                    logger.warning(f"[{fetcher.name}] failed to fetch concept rankings: {error_reason}")

            if not top and not bottom and last_error:
                logger.warning(f"[concept rankings] all sources failed, last error: {last_error}")

            ttl = (
                self.__class__._CONCEPT_RANKINGS_CACHE_TTL_SECONDS
                if top or bottom
                else self.__class__._CONCEPT_RANKINGS_EMPTY_CACHE_TTL_SECONDS
            )
            cached_top = self._copy_ranking_rows(top)
            cached_bottom = self._copy_ranking_rows(bottom)
            self.__class__._concept_rankings_cache[cache_key] = (
                time.monotonic() + ttl,
                cached_top,
                cached_bottom,
            )
            return self._copy_ranking_rows(cached_top), self._copy_ranking_rows(cached_bottom)

    def get_board_movers_sample_rankings(self, n: int = 5) -> Tuple[List[Dict], List[Dict]]:
        """Load the board-movers sample separately from official concept rankings."""
        for fetcher in self._get_fetchers_snapshot():
            fetch = getattr(fetcher, "get_board_movers_sample_rankings", None)
            if fetch is not None:
                data = fetch(n)
                if data:
                    return data
        return [], []

    def get_hot_stocks(self, n: int = 10) -> List[Dict[str, Any]]:
        """获取市场人气股榜（自动切换数据源）。"""
        last_error = ""
        for fetcher in self._fetchers:
            try:
                data = fetcher.get_hot_stocks(n)
                if data:
                    logger.info(f"[{fetcher.name}] fetched hot stocks")
                    return data[:n]
                last_error = f"{fetcher.name} returned empty result"
            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                last_error = f"{fetcher.name} ({error_type}) {error_reason}"
                logger.warning(f"[{fetcher.name}] failed to fetch hot stocks: {error_reason}")
        if last_error:
            logger.warning(f"[hot stocks] all sources failed, last error: {last_error}")
        return []

    def get_limit_up_pool(
        self,
        date: Optional[str] = None,
        n: int = 20,
    ) -> List[Dict[str, Any]]:
        """获取涨停池与连板梯队（自动切换数据源）。"""
        last_error = ""
        for fetcher in self._fetchers:
            try:
                data = fetcher.get_limit_up_pool(date=date, n=n)
                if data:
                    logger.info(f"[{fetcher.name}] fetched limit-up pool")
                    return data[:n]
                last_error = f"{fetcher.name} returned empty result"
            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                last_error = f"{fetcher.name} ({error_type}) {error_reason}"
                logger.warning(f"[{fetcher.name}] failed to fetch limit-up pool: {error_reason}")
        if last_error:
            logger.warning(f"[limit-up pool] all sources failed, last error: {last_error}")
        return []
