# -*- coding: utf-8 -*-
# Derived from AlphaSift revision 9f522747caafd3c0b1ddb7e14d5cf44c8580b6cf.
# US screening additions adapted from AlphaSift revision 21814f836af34237818c58c559a002e29dec640d.
# Licensed under Apache-2.0 and modified for daily_stock_analysis.
"""US equity snapshot via yfinance.

US snapshot provider for the screening L1 pipeline. Fetches a bounded,
completed-session equity universe via request-isolated ``yf.Ticker.history``
OHLCV calls and returns the standard snapshot DataFrame schema without
per-ticker ``.info`` or ``fast_info`` storms.

HK is not supported yet: there is no HK universe source or ticker
configuration path, so ``market="hk"`` is rejected at the pipeline level
rather than silently screening the US pool.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import hashlib
import inspect
import io
import logging
import math
import threading
import time
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo
import warnings

import pandas as pd
import requests

from data_provider.us_index_mapping import (
    get_us_stock_yf_symbol,
    is_us_stock_code,
    normalize_us_hyphen_symbol,
)
from src.core.trading_calendar import (
    MARKET_TIMEZONE,
    build_market_phase_context,
    get_trading_dates,
)
from src.data.stock_mapping import lookup_static_stock_name
from src.services.screening.config import get_screening_env_value
from src.services.screening.source_guard import (
    get_current_source_call_cancel_event,
    get_current_source_call_deadline,
)
from src.utils.sanitize import sanitize_diagnostic_text

logger = logging.getLogger(__name__)

_SP500_WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
_SP500_HTTP_TIMEOUT = (3.0, 5.0)
_US_DOWNLOAD_BATCH_SIZE = 25
_US_BATCH_TIMEOUT_CAP_SEC = 10.0
_US_MIN_CACHEABLE_COVERAGE_RATIO = 0.5
_US_CALENDAR_FALLBACK_MAX_AGE_DAYS = 5
_US_CALENDAR_FALLBACK_MAX_PREV_GAP_DAYS = 4
_RATE_LIMIT_MARKERS = ("429", "too many requests", "rate limit", "ratelimit")
_TIMEOUT_MARKERS = ("timed out", "timeout")
_YF_DOWNLOAD_FALLBACK_LOCK = threading.RLock()

_DEFAULT_US_UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "BRK-B",
    "AVGO", "JPM", "LLY", "V", "MA", "UNH", "XOM", "COST", "HD", "PG",
    "JNJ", "ABBV", "WMT", "NFLX", "BAC", "KO", "CRM", "CVX", "MRK",
    "PEP", "AMD", "TMO", "LIN", "ACN", "CSCO", "MCD", "ABT", "ADBE",
    "WFC", "GE", "DHR", "TXN", "PM", "ISRG", "MS", "NEE", "INTU",
    "DIS", "QCOM", "CAT", "NOW",
]


def _canonicalize_us_ticker(raw: object) -> str | None:
    text = str(raw or "").strip().upper()
    if not text or not is_us_stock_code(text):
        return None
    return normalize_us_hyphen_symbol(text) or text


def normalize_us_universe_tickers(
    raw_tickers: Iterable[object],
    *,
    strict: bool = False,
) -> list[str]:
    """Validate, canonicalize, and deduplicate US stock tickers preserving order."""
    normalized: list[str] = []
    seen: set[str] = set()
    invalid_positions: list[int] = []
    position = 0
    for item in raw_tickers:
        text = str(item or "").strip()
        if not text:
            continue
        position += 1
        canonical = _canonicalize_us_ticker(text)
        if canonical is None:
            invalid_positions.append(position)
            continue
        if canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
    if strict and invalid_positions:
        pos_sample = ", ".join(str(idx) for idx in invalid_positions[:5])
        suffix = f" (+{len(invalid_positions) - 5} more)" if len(invalid_positions) > 5 else ""
        raise ValueError(
            f"SCREENING_US_TICKERS contains {len(invalid_positions)} invalid US ticker(s) "
            f"at position(s) {pos_sample}{suffix}"
        )
    return normalized


def us_universe_hash(tickers: Sequence[str]) -> str:
    """Return a deterministic short hash for a canonical US universe."""
    canonical = sorted({t for t in (_canonicalize_us_ticker(item) for item in tickers) if t})
    return hashlib.sha256(",".join(canonical).encode("utf-8")).hexdigest()[:16]


def resolve_us_universe(source: str = "auto") -> tuple[list[str], str]:
    """Resolve US equity tickers and report the actual source used.

    Sources:
        auto    — SCREENING_US_TICKERS if configured, otherwise bundled sample
        env     — read and strictly validate SCREENING_US_TICKERS
        default — bundled US large-cap sample (49 symbols)
        sp500   — explicit Wikipedia S&P 500 scrape (never called by auto)
    """
    src = str(source or "auto").strip().lower()
    if src == "auto":
        raw = get_screening_env_value("SCREENING_US_TICKERS").strip()
        if raw:
            tickers = fetch_us_universe("env")
            return tickers, "env"
        tickers = fetch_us_universe("default")
        return tickers, "default"

    tickers = fetch_us_universe(src)
    return tickers, src


def fetch_us_universe(source: str = "auto") -> list[str]:
    """Return a list of canonical US equity tickers.

    Sources:
        env     — read SCREENING_US_TICKERS (comma-separated, strict validation)
        default — hardcoded US large-cap sample (49 tickers)
        sp500   — explicit S&P 500 scrape from Wikipedia (bounded timeout)
        auto    — use env when SCREENING_US_TICKERS is set, otherwise default
    """
    src = str(source or "auto").strip().lower()
    if src == "auto":
        raw = get_screening_env_value("SCREENING_US_TICKERS").strip()
        return fetch_us_universe("env" if raw else "default")

    if src == "sp500":
        return _fetch_sp500_tickers()
    if src == "env":
        raw = get_screening_env_value("SCREENING_US_TICKERS").strip()
        if not raw:
            raise ValueError("SCREENING_US_TICKERS not set")
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        tickers = normalize_us_universe_tickers(parts, strict=True)
        if not tickers:
            raise ValueError("SCREENING_US_TICKERS has no valid US stock tickers")
        return tickers
    if src == "default":
        return normalize_us_universe_tickers(_DEFAULT_US_UNIVERSE)
    raise ValueError(f"Unknown US universe source: {source}")


def _fetch_sp500_tickers() -> list[str]:
    response = requests.get(
        _SP500_WIKI_URL,
        headers={"User-Agent": "Mozilla/5.0 (compatible; daily_stock_analysis/1.0)"},
        timeout=_SP500_HTTP_TIMEOUT,
    )
    response.raise_for_status()
    tables = pd.read_html(io.StringIO(response.text))
    for tbl in tables:
        if "Symbol" in tbl.columns:
            raw = tbl["Symbol"].dropna().astype(str).tolist()
            tickers = normalize_us_universe_tickers(raw)
            if tickers:
                return sorted(tickers)
    raise RuntimeError("Could not find valid Symbol column in S&P 500 Wikipedia table")


def resolve_us_completed_session(
    *,
    current_time: datetime | None = None,
) -> tuple[date, bool]:
    """Return ``(completed_session_date, calendar_fallback_used)`` for US equities.

    Uses the exchange calendar when available so pre-close / intraday runs read
    the previous completed trading session and post-close runs include today's
    completed session. If the calendar is unavailable, falls back conservatively
    to the latest weekday session completed after 16:30 America/New_York.
    """
    phase_ctx = build_market_phase_context(market="us", current_time=current_time)
    warnings_set = set(phase_ctx.warnings or ())
    if "calendar_unavailable" not in warnings_set and "calendar_error" not in warnings_set:
        return phase_ctx.effective_daily_bar_date, False

    local_now = phase_ctx.market_local_time
    candidate = local_now.date()
    if candidate.weekday() >= 5 or (local_now.hour, local_now.minute) < (16, 30):
        candidate -= timedelta(days=1)
        while candidate.weekday() >= 5:
            candidate -= timedelta(days=1)
    return candidate, True


def _is_rate_limit_error(exc: BaseException) -> bool:
    message = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in message for marker in _RATE_LIMIT_MARKERS)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, requests.Timeout)):
        return True
    message = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in message for marker in _TIMEOUT_MARKERS)


def _extract_ticker_frame(
    data: pd.DataFrame | None,
    yf_symbol: str,
    *,
    batch_size: int,
) -> pd.DataFrame | None:
    """Extract a single ticker OHLCV frame, rejecting mismatched MultiIndex symbols."""
    if data is None or getattr(data, "empty", True):
        return None
    if not isinstance(data.columns, pd.MultiIndex):
        return data.copy() if batch_size == 1 else None

    target_upper = str(yf_symbol or "").strip().upper()
    if not target_upper:
        return None

    level0 = data.columns.get_level_values(0)
    level0_matches = [label for label in dict.fromkeys(level0) if str(label).strip().upper() == target_upper]
    if level0_matches:
        sub = data[level0_matches[0]]
        return sub.copy() if isinstance(sub, pd.DataFrame) else None

    if data.columns.nlevels >= 2:
        level1 = data.columns.get_level_values(1)
        level1_matches = [label for label in dict.fromkeys(level1) if str(label).strip().upper() == target_upper]
        if level1_matches:
            sub = data.xs(level1_matches[0], axis=1, level=1)
            return sub.copy() if isinstance(sub, pd.DataFrame) else None

    return None


def _coerce_bar_date(index_label: object) -> date | None:
    if index_label is None or index_label is pd.NaT:
        return None
    if isinstance(index_label, datetime):
        if pd.isna(index_label):
            return None
        return index_label.date()
    if isinstance(index_label, date):
        return index_label
    text = str(index_label or "").strip()[:10]
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _finite_number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


_US_SECTORS = (
    "Basic Materials",
    "Communication Services",
    "Consumer Cyclical",
    "Consumer Defensive",
    "Energy",
    "Financial Services",
    "Healthcare",
    "Industrials",
    "Real Estate",
    "Technology",
    "Utilities",
)
_US_PAGE_SIZE = 250
_US_SECTOR_SCOPE = hashlib.sha256(("us-sector-v1:" + ",".join(_US_SECTORS)).encode()).hexdigest()[:16]


def _sector_quote_row(quote: dict, sector: str, as_of: date) -> dict | None:
    """Only regular-session equity quotes from the requested completed New York day."""
    code = _canonicalize_us_ticker(quote.get("symbol"))
    stamp = _finite_number(quote.get("regularMarketTime"))
    if not code or not stamp or quote.get("quoteType") != "EQUITY" or quote.get("currency") != "USD":
        return None
    try:
        day = datetime.fromtimestamp(stamp, ZoneInfo("America/New_York")).date()
    except (ValueError, OverflowError, OSError):
        return None
    if day != as_of or quote.get("marketState") == "REGULAR":
        return None
    price = _finite_number(quote.get("regularMarketPrice"))
    volume = _finite_number(quote.get("regularMarketVolume"))
    change = _finite_number(quote.get("regularMarketChangePercent"))
    cap = _finite_number(quote.get("marketCap"))
    if not price or price <= 0 or not volume or volume <= 0 or not cap or cap < 1e9 or change is None:
        return None
    amount = _finite_number(price * volume)
    if not amount:
        return None
    average = _finite_number(quote.get("averageDailyVolume10Day"))
    if not average or average <= 0:
        average = _finite_number(quote.get("averageDailyVolume3Month"))
    pb = _finite_number(quote.get("priceToBook"))
    return {
        "code": code, "name": str(quote.get("shortName") or quote.get("longName") or code),
        "industry": sector, "price": price, "change_pct": change, "amount": amount,
        "total_mv": cap, "circ_mv": None,
        "pe_ratio": _finite_number(quote.get("trailingPE")),
        "pb_ratio": pb if pb and pb >= 0.05 else None,
        "volume_ratio": _finite_number(volume / average) if average and average > 0 else None,
        "turnover_rate": _finite_number(100 * amount / cap),
    }


def fetch_us_sector_snapshot(as_of: date) -> pd.DataFrame:
    """Page sectors in rounds to avoid giving the first sector the entire time budget."""
    import yfinance as yf

    cancel = get_current_source_call_cancel_event()
    deadline = get_current_source_call_deadline()
    rows: dict[str, dict] = {}
    totals: dict[str, int] = {}
    pending = list(_US_SECTORS)
    offset = 0
    while pending and offset < 1000:
        next_page = []
        for sector in pending:
            if (cancel and cancel.is_set()) or (deadline and time.monotonic() >= deadline):
                raise TimeoutError("US sector scan timed out")
            query = yf.EquityQuery("and", [
                yf.EquityQuery("eq", ["region", "us"]),
                yf.EquityQuery("eq", ["sector", sector]),
                yf.EquityQuery("gt", ["intradaymarketcap", 1_000_000_000]),
                yf.EquityQuery("is-in", ["exchange", "NMS", "NYQ", "NGM", "NCM", "ASE"]),
            ])
            page = yf.screen(query, offset=offset, size=_US_PAGE_SIZE, sortField="intradaymarketcap", sortAsc=False)
            quotes = page.get("quotes") or []
            if not quotes:
                raise RuntimeError(f"Empty US sector response: {sector}")
            totals.setdefault(sector, max(len(quotes), int(page.get("total") or len(quotes))))
            valid = 0
            for quote in quotes:
                row = _sector_quote_row(quote, sector, as_of) if isinstance(quote, dict) else None
                if row:
                    rows.setdefault(row["code"], row)
                    valid += 1
            if not valid:
                raise RuntimeError(f"No completed-session quotes for {sector}")
            if offset + len(quotes) < totals[sector]:
                if len(quotes) < _US_PAGE_SIZE:
                    raise RuntimeError(f"Incomplete US sector page: {sector}")
                next_page.append(sector)
        pending = next_page
        offset += _US_PAGE_SIZE
    if pending:
        raise RuntimeError("US sector pagination limit reached")
    requested = sum(totals.values())
    if len(rows) < requested * _US_MIN_CACHEABLE_COVERAGE_RATIO:
        raise RuntimeError("Insufficient completed-session US sector coverage")
    df = pd.DataFrame(rows.values())
    df.attrs["snapshot_meta"] = {
        "market": "us", "currency": "USD", "as_of": as_of.isoformat(),
        "provider": "yahoo_screener", "universe_source": "yahoo_sectors",
        "universe_hash": _US_SECTOR_SCOPE, "requested_count": requested, "received_count": len(rows),
    }
    return df


def _resolve_valid_us_sessions(
    start_date: date,
    end_date: date,
    *,
    calendar_fallback: bool,
) -> list[date] | None:
    if calendar_fallback:
        return None
    sessions = get_trading_dates("us", start_date, end_date)
    if sessions is None or len(sessions) == 0:
        return None
    return sorted({ts.date() for ts in sessions})


def _build_us_snapshot_row(
    canonical_code: str,
    hist: pd.DataFrame | None,
    *,
    expected_as_of: date,
    valid_sessions: Sequence[date] | None = None,
) -> tuple[dict[str, object] | None, date | None]:
    """Validate OHLCV bars and build one full-precision US snapshot row."""
    if hist is None or hist.empty or "Close" not in hist.columns:
        return None, None

    session_list = list(valid_sessions) if valid_sessions else None
    session_set = set(session_list) if session_list is not None else None
    session_index = {d: idx for idx, d in enumerate(session_list)} if session_list is not None else None

    by_date: dict[date, tuple[float, float | None]] = {}
    has_volume = "Volume" in hist.columns
    for idx, row in hist.iterrows():
        bar_date = _coerce_bar_date(idx)
        if bar_date is None or bar_date > expected_as_of:
            continue
        if session_set is not None:
            if bar_date not in session_set:
                continue
        elif bar_date.weekday() >= 5:
            continue

        close_val = _finite_number(row.get("Close"))
        if close_val is None or close_val <= 0:
            by_date.pop(bar_date, None)
            continue
        vol_val = _finite_number(row.get("Volume")) if has_volume else None
        if vol_val is not None and vol_val < 0:
            vol_val = None
        by_date[bar_date] = (close_val, vol_val)

    ordered_dates = sorted(by_date)
    if len(ordered_dates) < 2:
        return None, None

    latest_date = ordered_dates[-1]
    if session_list is not None and session_index is not None:
        latest_pos = session_index.get(latest_date)
        if latest_pos is None or latest_pos < 1:
            return None, None
        expected_prev_date = session_list[latest_pos - 1]
        if expected_prev_date not in by_date:
            return None, None
        prev_date = expected_prev_date
    else:
        prev_date = ordered_dates[-2]
        if (latest_date - prev_date).days > _US_CALENDAR_FALLBACK_MAX_PREV_GAP_DAYS:
            return None, None

    price, latest_volume = by_date[latest_date]
    prev_close, _ = by_date[prev_date]
    if prev_close <= 0:
        return None, None

    change_pct = (price - prev_close) / prev_close * 100.0
    if not math.isfinite(change_pct):
        return None, None

    amount: float | None = None
    volume_ratio: float | None = None
    if latest_volume is not None:
        estimated_amount = price * latest_volume
        if math.isfinite(estimated_amount) and estimated_amount >= 0:
            amount = estimated_amount
        prior_volumes = [
            by_date[d][1]
            for d in ordered_dates[:-1][-20:]
            if by_date[d][1] is not None and by_date[d][1] > 0
        ]
        if prior_volumes:
            avg_prior_vol = sum(prior_volumes) / len(prior_volumes)
            if avg_prior_vol > 0:
                ratio = latest_volume / avg_prior_vol
                if math.isfinite(ratio):
                    volume_ratio = ratio

    static_name = lookup_static_stock_name(canonical_code)
    display_name = static_name or canonical_code

    return (
        {
            "code": canonical_code,
            "name": display_name,
            "price": price,
            "change_pct": change_pct,
            "amount": amount,
            "total_mv": None,
            "circ_mv": None,
            "pe_ratio": None,
            "pb_ratio": None,
            "volume_ratio": volume_ratio,
            "turnover_rate": None,
            "industry": "",
        },
        latest_date,
    )


def _supports_kwarg(callable_obj: object, kwarg: str) -> bool:
    try:
        params = inspect.signature(callable_obj).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _fetch_yf_ticker_history(
    yf_module: object,
    yf_symbol: str,
    *,
    start_date: str,
    end_date: str,
    auto_adjust: bool,
    timeout: float,
) -> pd.DataFrame | None:
    """Fetch one ticker's OHLCV via request-isolated ``yf.Ticker.history``."""
    ticker_cls = getattr(yf_module, "Ticker", None)
    if not callable(ticker_cls):
        return None
    ticker = ticker_cls(yf_symbol)
    history_fn = getattr(ticker, "history", None)
    if not callable(history_fn):
        return None

    kwargs: dict[str, object] = {
        "start": start_date,
        "end": end_date,
        "auto_adjust": auto_adjust,
    }
    if _supports_kwarg(history_fn, "actions"):
        kwargs["actions"] = False
    if _supports_kwarg(history_fn, "timeout"):
        kwargs["timeout"] = max(0.5, float(timeout))
    if _supports_kwarg(history_fn, "raise_errors"):
        kwargs["raise_errors"] = True

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r".*raise_errors.*deprecated.*",
            category=DeprecationWarning,
        )
        frame = history_fn(**kwargs)
    return _extract_ticker_frame(frame, yf_symbol, batch_size=1)


def _download_us_batch_fallback(
    yf_module: object,
    yf_symbols: list[str],
    *,
    start_date: str,
    end_date: str,
    max_workers: int,
    timeout: float,
) -> pd.DataFrame | None:
    """Serialized fallback for minimal test stubs that expose only ``yf.download``."""
    download_fn = getattr(yf_module, "download", None)
    if not callable(download_fn):
        raise RuntimeError("yfinance module provides neither Ticker nor download")
    kwargs: dict[str, object] = {
        "start": start_date,
        "end": end_date,
        "group_by": "ticker",
        "auto_adjust": False,
        "progress": False,
        "threads": min(4, max(1, int(max_workers)), max(1, len(yf_symbols))),
    }
    if _supports_kwarg(download_fn, "timeout"):
        kwargs["timeout"] = max(0.5, float(timeout))
    with _YF_DOWNLOAD_FALLBACK_LOCK:
        return download_fn(yf_symbols, **kwargs)


def fetch_us_snapshot(
    tickers: list[str] | None = None,
    *,
    universe_source: str = "auto",
    max_workers: int = 4,
    batch_size: int = _US_DOWNLOAD_BATCH_SIZE,
    expected_as_of: date | None = None,
    calendar_fallback: bool | None = None,
    current_time: datetime | None = None,
) -> pd.DataFrame:
    """Fetch a completed-session US equity snapshot via request-isolated yfinance OHLCV.

    Returns a DataFrame matching the standard screening snapshot schema:
    ``code, name, price, change_pct, amount, total_mv, circ_mv, pe_ratio,
    pb_ratio, volume_ratio, turnover_rate, industry``. Fundamental fields remain
    ``None`` during universe screening to avoid per-ticker Yahoo rate limits.
    """
    import yfinance as yf

    if tickers is None:
        canonical_tickers, resolved_source = resolve_us_universe(universe_source)
    else:
        canonical_tickers = normalize_us_universe_tickers(tickers, strict=True)
        if not canonical_tickers:
            raise ValueError("US ticker universe is empty")
        resolved_source = (
            universe_source
            if str(universe_source or "").strip().lower() in {"env", "default", "sp500"}
            else "explicit"
        )

    if expected_as_of is None:
        expected_as_of, resolved_calendar_fallback = resolve_us_completed_session(
            current_time=current_time
        )
        effective_calendar_fallback = (
            resolved_calendar_fallback if calendar_fallback is None else bool(calendar_fallback)
        )
    else:
        effective_calendar_fallback = bool(calendar_fallback)

    requested_count = len(canonical_tickers)
    universe_sig = us_universe_hash(canonical_tickers)
    start_bound = expected_as_of - timedelta(days=45)
    start_date = start_bound.isoformat()
    # yfinance excludes end; +1 day includes expected_as_of regardless of host TZ.
    end_date = (expected_as_of + timedelta(days=1)).isoformat()

    valid_sessions = _resolve_valid_us_sessions(
        start_bound,
        expected_as_of,
        calendar_fallback=effective_calendar_fallback,
    )
    if valid_sessions is None and not effective_calendar_fallback:
        effective_calendar_fallback = True

    logger.info(
        "Fetching US snapshot for %d tickers (source=%s, as_of=%s, calendar_fallback=%s)",
        requested_count,
        resolved_source,
        expected_as_of.isoformat(),
        effective_calendar_fallback,
    )

    cancel_event = get_current_source_call_cancel_event()
    deadline = get_current_source_call_deadline()
    chunk_size = max(1, int(batch_size or _US_DOWNLOAD_BATCH_SIZE))
    use_ticker_history = callable(getattr(yf, "Ticker", None))

    extracted: list[tuple[int, dict[str, object], date]] = []
    batch_errors: list[str] = []
    rate_limited = False
    timed_out = False
    stop_event = threading.Event()

    for batch_start in range(0, requested_count, chunk_size):
        if stop_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            if cancel_event is not None and cancel_event.is_set():
                timed_out = True
            break
        batch_timeout = _US_BATCH_TIMEOUT_CAP_SEC
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                timed_out = True
                break
            batch_timeout = min(_US_BATCH_TIMEOUT_CAP_SEC, remaining)

        chunk_codes = canonical_tickers[batch_start : batch_start + chunk_size]
        yf_pairs = [
            (batch_start + offset, code, get_us_stock_yf_symbol(code) or code)
            for offset, code in enumerate(chunk_codes)
        ]

        if use_ticker_history:
            worker_count = min(4, max(1, int(max_workers)), len(yf_pairs))

            def _fetch_one(pair: tuple[int, str, str]) -> tuple[int, str, pd.DataFrame | None, BaseException | None]:
                order_idx, canonical_code, yf_sym = pair
                if stop_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                    return order_idx, canonical_code, None, None
                per_call_timeout = batch_timeout
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0.15:
                        return order_idx, canonical_code, None, TimeoutError("US snapshot deadline exceeded")
                    per_call_timeout = min(batch_timeout, rem)
                try:
                    frame = _fetch_yf_ticker_history(
                        yf,
                        yf_sym,
                        start_date=start_date,
                        end_date=end_date,
                        auto_adjust=False,
                        timeout=per_call_timeout,
                    )
                    return order_idx, canonical_code, frame, None
                except Exception as exc:  # noqa: BLE001 - inspect rate limit/timeout and isolate symbol errors.
                    if _is_rate_limit_error(exc) or _is_timeout_error(exc):
                        stop_event.set()
                    return order_idx, canonical_code, None, exc

            if worker_count <= 1:
                results = [_fetch_one(pair) for pair in yf_pairs]
            else:
                with ThreadPoolExecutor(max_workers=worker_count) as executor:
                    futures = [executor.submit(_fetch_one, pair) for pair in yf_pairs]
                    results = [fut.result() for fut in futures]

            for order_idx, canonical_code, frame, exc in results:
                if exc is not None:
                    safe_err = sanitize_diagnostic_text(f"{type(exc).__name__}: {exc}")
                    batch_errors.append(f"{canonical_code}: {safe_err}")
                    if _is_rate_limit_error(exc):
                        rate_limited = True
                        stop_event.set()
                    elif _is_timeout_error(exc):
                        timed_out = True
                        stop_event.set()
                    logger.warning(
                        "US snapshot symbol %s failed: %s",
                        canonical_code,
                        safe_err,
                    )
                    continue
                row, bar_date = _build_us_snapshot_row(
                    canonical_code,
                    frame,
                    expected_as_of=expected_as_of,
                    valid_sessions=valid_sessions,
                )
                if row is not None and bar_date is not None:
                    extracted.append((order_idx, row, bar_date))

            if rate_limited or timed_out:
                break
        else:
            yf_symbols = [pair[2] for pair in yf_pairs]
            try:
                batch_data = _download_us_batch_fallback(
                    yf,
                    yf_symbols,
                    start_date=start_date,
                    end_date=end_date,
                    max_workers=max_workers,
                    timeout=batch_timeout,
                )
            except Exception as exc:  # noqa: BLE001 - preserve usable batches on partial failure.
                safe_err = sanitize_diagnostic_text(f"{type(exc).__name__}: {exc}")
                batch_errors.append(f"batch {batch_start // chunk_size + 1}: {safe_err}")
                logger.warning(
                    "US snapshot batch %d failed (%d symbols): %s",
                    batch_start // chunk_size + 1,
                    len(yf_symbols),
                    safe_err,
                )
                if _is_rate_limit_error(exc):
                    rate_limited = True
                    break
                if _is_timeout_error(exc):
                    timed_out = True
                    break
                continue

            for order_idx, canonical_code, yf_sym in yf_pairs:
                frame = _extract_ticker_frame(
                    batch_data,
                    yf_sym,
                    batch_size=len(yf_symbols),
                )
                row, bar_date = _build_us_snapshot_row(
                    canonical_code,
                    frame,
                    expected_as_of=expected_as_of,
                    valid_sessions=valid_sessions,
                )
                if row is not None and bar_date is not None:
                    extracted.append((order_idx, row, bar_date))

    if not extracted:
        detail = f" ({'; '.join(batch_errors[:2])})" if batch_errors else ""
        raise RuntimeError(sanitize_diagnostic_text(f"yfinance returned no valid US snapshot data{detail}"))

    # Enforce completed-session alignment: require exact expected_as_of when the
    # exchange calendar confirmed the session, or align to the freshest recent
    # session <= expected_as_of when calendar fallback was used.
    if not effective_calendar_fallback:
        aligned = [item for item in extracted if item[2] == expected_as_of]
        effective_as_of = expected_as_of
    else:
        max_observed = max(item[2] for item in extracted)
        if (expected_as_of - max_observed).days > _US_CALENDAR_FALLBACK_MAX_AGE_DAYS:
            raise RuntimeError(
                f"yfinance US snapshot latest bar {max_observed.isoformat()} is too old "
                f"for calendar-fallback target {expected_as_of.isoformat()}"
            )
        aligned = [item for item in extracted if item[2] == max_observed]
        effective_as_of = max_observed

    dropped_stale_count = len(extracted) - len(aligned)
    if not aligned:
        latest_seen = max(item[2] for item in extracted).isoformat()
        raise RuntimeError(
            f"yfinance US snapshot has no rows for completed session {expected_as_of.isoformat()} "
            f"(latest available bar: {latest_seen})"
        )

    aligned.sort(key=lambda item: item[0])
    rows = [item[1] for item in aligned]
    df = pd.DataFrame(rows)

    numeric_cols = [
        "price", "change_pct", "amount", "total_mv", "circ_mv",
        "pe_ratio", "pb_ratio", "volume_ratio", "turnover_rate",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["price"])
    df = df[df["price"] > 0].reset_index(drop=True)
    if df.empty:
        raise RuntimeError("yfinance US snapshot has no valid positive-price rows")

    received_count = len(df)
    coverage_warnings: list[str] = []
    if effective_calendar_fallback:
        coverage_warnings.append(
            f"US exchange calendar unavailable; using completed-session fallback {effective_as_of.isoformat()}"
        )
    if rate_limited:
        coverage_warnings.append(
            f"yfinance US snapshot rate-limited; retained {received_count} of {requested_count} symbols"
        )
    elif timed_out:
        coverage_warnings.append(
            f"yfinance US snapshot stopped early on timeout; retained {received_count} of {requested_count} symbols"
        )
    elif received_count < requested_count:
        stale_note = f" ({dropped_stale_count} stale-session symbols dropped)" if dropped_stale_count else ""
        coverage_warnings.append(
            f"US snapshot partial coverage: {received_count}/{requested_count} symbols available for {effective_as_of.isoformat()}{stale_note}"
        )

    provider_degraded = bool(rate_limited or timed_out)
    degraded_reason = ""
    if rate_limited:
        degraded_reason = f"rate_limited ({received_count}/{requested_count} symbols)"
    elif timed_out:
        degraded_reason = f"timeout ({received_count}/{requested_count} symbols)"

    cacheable = (
        not provider_degraded
        and not effective_calendar_fallback
        and not batch_errors
        and (received_count / max(requested_count, 1)) >= _US_MIN_CACHEABLE_COVERAGE_RATIO
    )

    snapshot_meta = {
        "market": "us",
        "provider": "yfinance",
        "as_of": effective_as_of.isoformat(),
        "currency": "USD",
        "universe_source": resolved_source,
        "universe_hash": universe_sig,
        "requested_count": requested_count,
        "received_count": received_count,
        "calendar_fallback": effective_calendar_fallback,
        "cache_used": False,
        "stale": False,
        "stale_age_hours": None,
    }
    df.attrs["snapshot_source"] = "yfinance"
    df.attrs["snapshot_meta"] = snapshot_meta
    df.attrs["us_coverage_warnings"] = coverage_warnings
    df.attrs["us_cacheable"] = cacheable
    df.attrs["us_provider_degraded"] = provider_degraded
    df.attrs["us_degraded_reason"] = degraded_reason
    logger.info(
        "US snapshot ready: %d/%d rows from yfinance (as_of=%s, cacheable=%s, degraded=%s)",
        received_count,
        requested_count,
        effective_as_of.isoformat(),
        cacheable,
        provider_degraded,
    )
    return df


def fetch_daily_history_yfinance(
    ticker: str,
    *,
    lookback_days: int = 120,
    end_date: date | None = None,
) -> pd.DataFrame:
    """Fetch completed-session daily OHLCV history for a US ticker via yfinance.

    Returns a DataFrame with columns: 日期, 开盘, 最高, 最低, 收盘, 成交量
    matching the schema expected by the daily enrichment logic.
    """
    import yfinance as yf

    yf_ticker = get_us_stock_yf_symbol(ticker) or str(ticker).strip().upper()
    now_ny = pd.Timestamp.now(tz=MARKET_TIMEZONE["us"])
    if end_date is not None:
        cutoff_date = end_date
    else:
        current_dt = now_ny.to_pydatetime() if hasattr(now_ny, "to_pydatetime") else None
        cutoff_date, _ = resolve_us_completed_session(current_time=current_dt)

    # yfinance excludes end; +1 day includes cutoff_date regardless of host TZ.
    end_exclusive = (cutoff_date + timedelta(days=1)).isoformat()
    start_str = (cutoff_date - timedelta(days=max(lookback_days * 2, 180))).isoformat()

    deadline = get_current_source_call_deadline()
    timeout = _US_BATCH_TIMEOUT_CAP_SEC
    if deadline is not None:
        timeout = max(0.5, min(_US_BATCH_TIMEOUT_CAP_SEC, deadline - time.monotonic()))

    if callable(getattr(yf, "Ticker", None)):
        hist = _fetch_yf_ticker_history(
            yf,
            yf_ticker,
            start_date=start_str,
            end_date=end_exclusive,
            auto_adjust=True,
            timeout=timeout,
        )
    else:
        download_fn = getattr(yf, "download", None)
        if not callable(download_fn):
            raise RuntimeError("yfinance module provides neither Ticker nor download")
        kwargs: dict[str, object] = {
            "start": start_str,
            "end": end_exclusive,
            "auto_adjust": True,
            "progress": False,
        }
        if _supports_kwarg(download_fn, "timeout"):
            kwargs["timeout"] = timeout
        with _YF_DOWNLOAD_FALLBACK_LOCK:
            raw_hist = download_fn(yf_ticker, **kwargs)
        hist = _extract_ticker_frame(raw_hist, yf_ticker, batch_size=1)

    if hist is None or hist.empty:
        raise RuntimeError(f"yfinance daily history empty for {ticker}")

    keep_mask = [
        (bar_d := _coerce_bar_date(idx)) is not None and bar_d <= cutoff_date
        for idx in hist.index
    ]
    hist = hist.loc[keep_mask].copy()
    if hist.empty:
        raise RuntimeError(f"yfinance daily history has no bars on/before {cutoff_date.isoformat()} for {ticker}")

    hist = hist.tail(max(lookback_days, 30)).copy()
    hist = hist.rename(columns={
        "Open": "开盘", "High": "最高", "Low": "最低",
        "Close": "收盘", "Volume": "成交量",
    })
    hist.index.name = "日期"
    hist = hist.reset_index()
    return hist
