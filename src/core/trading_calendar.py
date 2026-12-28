# -*- coding: utf-8 -*-
"""
===================================
交易日历模块 (Issue #373 / Issue #1386 P0)
===================================

职责：
1. 按市场（A股/港股/美股/日股/韩股/台股/澳股）判断当日是否为交易日
2. 按市场时区取“今日”日期，避免服务器 UTC 导致日期错误
3. 支持 per-stock 过滤：只分析当日开市市场的股票
4. 提供 regular-session 市场阶段推断基线，不改变现有分析入口行为

依赖：exchange-calendars（可选，交易日判断不可用时 fail-open，阶段推断不可用时 unknown）
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from src.services.market_symbol_utils import get_suffix_market

logger = logging.getLogger(__name__)

# Exchange-calendars availability
_XCALS_AVAILABLE = False
try:
    import exchange_calendars as xcals
    _XCALS_AVAILABLE = True
except ImportError:
    logger.warning(
        "exchange-calendars not installed; trading day check disabled. "
        "Run: pip install exchange-calendars"
    )

# Market -> exchange code (exchange-calendars)
MARKET_EXCHANGE = {
    "cn": "XSHG", "hk": "XHKG", "us": "XNYS", "jp": "XTKS",
    "kr": "XKRX", "tw": "XTAI", "au": "XASX",
}

# Market -> IANA timezone for "today"
MARKET_TIMEZONE = {
    "cn": "Asia/Shanghai",
    "hk": "Asia/Hong_Kong",
    "us": "America/New_York",
    "jp": "Asia/Tokyo",
    "kr": "Asia/Seoul",
    "tw": "Asia/Taipei",
    "au": "Australia/Sydney",
}

# P0 market phase baseline (Issue #1386). This is an intentionally small
# regular-session inference layer; it does not change existing fail-open
# trading-day filtering or effective-date behavior.
# tw: TWSE/TPEx run a 13:25-13:30 closing call auction (5 min). JP/KR use
# regular-session closing auction windows before the 15:30 close (JP 5 min,
# KR 10 min). Without an entry here .get(market, 0) yields a zero-width
# window, so the last regular-session minutes stay INTRADAY until POSTMARKET.
_CLOSING_AUCTION_WINDOW_MINUTES = {
    "cn": 3,
    "hk": 10,
    "us": 5,
    "jp": 5,
    "kr": 10,
    "tw": 5,
    # XASX describes regular trading, not the later ASX closing auction.
    # Do not invent a pre-close auction window from another market's rules.
    "au": 0,
}

# ASX's published cash-market CSPA ends at 16:11 Sydney time. XASX currently
# closes its normal session at 16:00, so that timestamp alone cannot establish
# an auction-inclusive daily bar. Use a conservative not-before floor, also on
# early-close days (whose auction details XASX does not expose). This is NOT a
# guarantee of provider bar finality: post-close trading/reporting can continue.
# Source: https://www.asx.com.au/markets/market-resources/trading-hours-calendar/cash-market-trading-hours
_AU_DAILY_BAR_NOT_BEFORE = (16, 11)
_SUPPORTED_ANALYSIS_PHASES = {
    "auto",
    "premarket",
    "intraday",
    "postmarket",
}


class MarketPhase(str, Enum):
    """Regular-session market phase labels for Issue #1386 P0."""

    PREMARKET = "premarket"
    INTRADAY = "intraday"
    LUNCH_BREAK = "lunch_break"
    CLOSING_AUCTION = "closing_auction"
    POSTMARKET = "postmarket"
    NON_TRADING = "non_trading"
    UNKNOWN = "unknown"


@dataclass
class MarketPhaseContext:
    """Runtime market-phase context for stock analysis plumbing."""

    market: Optional[str]
    phase: MarketPhase
    market_local_time: datetime
    session_date: date
    effective_daily_bar_date: date
    is_trading_day: Optional[bool]
    is_market_open_now: Optional[bool]
    is_partial_bar: Optional[bool]
    minutes_to_open: Optional[int] = None
    minutes_to_close: Optional[int] = None
    trigger_source: str = "system"
    analysis_intent: str = "auto"
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe representation for runtime context passing."""
        return {
            "market": self.market,
            "phase": self.phase.value,
            "market_local_time": self.market_local_time.isoformat(),
            "session_date": self.session_date.isoformat(),
            "effective_daily_bar_date": self.effective_daily_bar_date.isoformat(),
            "is_trading_day": self.is_trading_day,
            "is_market_open_now": self.is_market_open_now,
            "is_partial_bar": self.is_partial_bar,
            "minutes_to_open": self.minutes_to_open,
            "minutes_to_close": self.minutes_to_close,
            "trigger_source": self.trigger_source,
            "analysis_intent": self.analysis_intent,
            "warnings": list(self.warnings),
        }


def get_market_for_stock(code: str) -> Optional[str]:
    """
    Infer market region for a stock code.

    Returns:
        'cn' | 'hk' | 'us' | 'jp' | 'kr' | 'tw' | 'au' | None (unrecognized, fail-open)
    """
    if not code or not isinstance(code, str):
        return None
    code = (code or "").strip().upper()

    # Explicit suffix identity precedes broad US/HK symbol heuristics.
    suffix_market = get_suffix_market(code)
    if suffix_market:
        return suffix_market

    from data_provider import is_us_stock_code, is_us_index_code, is_hk_stock_code

    if is_us_stock_code(code) or is_us_index_code(code):
        return "us"
    if is_hk_stock_code(code):
        return "hk"
    # A-share: 6-digit numeric
    if code.isdigit() and len(code) == 6:
        return "cn"
    return None


def is_market_open(market: str, check_date: date) -> bool:
    """
    Check if the given market is open on the given date.

    Fail-open: returns True if exchange-calendars unavailable or date out of range.

    Args:
        market: 'cn' | 'hk' | 'us' | 'jp' | 'kr' | 'tw' | 'au'
        check_date: Date to check

    Returns:
        True if trading day (or fail-open), False otherwise
    """
    if not _XCALS_AVAILABLE:
        return True
    ex = MARKET_EXCHANGE.get(market)
    if not ex:
        return True
    try:
        cal = xcals.get_calendar(ex)
        session = datetime(check_date.year, check_date.month, check_date.day)
        return cal.is_session(session)
    except Exception as e:
        logger.warning("trading_calendar.is_market_open fail-open: %s", e)
        return True


def get_trading_dates(market: str, start_date: date, end_date: date) -> Optional[pd.DatetimeIndex]:
    """Return inclusive session date labels, or None if the calendar is unavailable.

    Missing calendars must not turn weekdays or observed quote dates into sessions.
    """
    if not _XCALS_AVAILABLE or market not in MARKET_EXCHANGE:
        return None
    try:
        sessions = xcals.get_calendar(MARKET_EXCHANGE[market]).sessions_in_range(start_date, end_date)
        return sessions.tz_localize(None).normalize()
    except Exception as exc:
        logger.warning("trading_calendar.get_trading_dates unavailable: %s", exc)
        return None


def get_next_trading_date(market: str, check_date: date) -> Optional[date]:
    """
    Return the first trading session strictly after ``check_date``.

    Unlike ``is_market_open`` this does not fail open: returns None when
    exchange-calendars is unavailable, the market is unknown, or the date is
    outside the calendar range, so callers can report "unknown" explicitly.
    """
    if not _XCALS_AVAILABLE:
        return None
    ex = MARKET_EXCHANGE.get(market)
    if not ex:
        return None
    try:
        cal = xcals.get_calendar(ex)
        return cal.date_to_session(check_date + timedelta(days=1), direction="next").date()
    except Exception as e:
        logger.warning("trading_calendar.get_next_trading_date unavailable: %s", e)
        return None


def get_market_now(
    market: Optional[str], current_time: Optional[datetime] = None
) -> datetime:
    """
    Return current time in the market's local timezone.

    If current_time is naive, treat it as already expressed in the market timezone.
    Unknown markets fall back to the given datetime (or local system time).
    """
    tz_name = MARKET_TIMEZONE.get(market or "")

    if current_time is None:
        if tz_name:
            return datetime.now(ZoneInfo(tz_name))
        return datetime.now()

    if not tz_name:
        return current_time

    tz = ZoneInfo(tz_name)
    if current_time.tzinfo is None:
        return current_time.replace(tzinfo=tz)
    return current_time.astimezone(tz)


def _daily_session_end(market: Optional[str], close: datetime) -> datetime:
    # XHKG publishes the continuous-trading end. Hong Kong's random closing
    # auction ends up to ten minutes later, including on half days.
    if market == "hk":
        return close + timedelta(minutes=_CLOSING_AUCTION_WINDOW_MINUTES["hk"])
    return close


def get_effective_trading_date(
    market: Optional[str], current_time: Optional[datetime] = None
) -> date:
    """
    Resolve the latest reusable daily-bar date for checkpoint/resume logic.

    Rules:
    - Non-trading day / holiday: previous trading session
    - Trading day before market close: previous completed trading session
    - Trading day after market close: current trading session
    - AU: not before 16:11 Sydney, including early-close days; this is a
      conservative reuse threshold, not proof of provider daily-bar finality
    - Calendar lookup failure: fail-open to market-local natural date
    """
    market_now = get_market_now(market, current_time=current_time)
    return get_completed_trading_date(market, current_time=market_now) or market_now.date()


def get_completed_trading_date(
    market: Optional[str], *, current_time: datetime, as_of: Optional[date] = None,
) -> Optional[date]:
    """Resolve a live instant or an explicit historical market day at local day end."""
    ex = MARKET_EXCHANGE.get(market or "")
    tz_name = MARKET_TIMEZONE.get(market or "")
    if not _XCALS_AVAILABLE or not ex or not tz_name:
        return None

    try:
        cal = xcals.get_calendar(ex)
        if as_of is not None:
            # The caller identifies historical queries using the server day.
            # The exchange may still be trading on that historical date.
            return cal.date_to_session(as_of, direction="previous").date()

        market_now = get_market_now(market, current_time=current_time)
        local_date = market_now.date()
        if not cal.is_session(local_date):
            return cal.date_to_session(local_date, direction="previous").date()

        session = cal.date_to_session(local_date, direction="previous")
        session_close = cal.session_close(session)
        if hasattr(session_close, "tz_convert"):
            close_local = session_close.tz_convert(tz_name).to_pydatetime()
        elif session_close.tzinfo is not None:
            close_local = session_close.astimezone(ZoneInfo(tz_name))
        else:
            close_local = session_close.replace(tzinfo=ZoneInfo(tz_name))

        if market == "au":
            hour, minute = _AU_DAILY_BAR_NOT_BEFORE
            auction_floor = market_now.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            close_local = max(close_local, auction_floor)

        if market_now >= _daily_session_end(market, close_local):
            return session.date()

        return cal.previous_session(session).date()
    except Exception as e:
        logger.warning("Cannot resolve completed trading date for %s: %s", market, e)
        return None


def was_cached_before_close(
    code: str, bar_date: date, updated_at: Optional[datetime], *, market: Optional[str] = None,
) -> bool:
    """Detect legacy daily rows written before the exchange closed (DB uses local datetime.now)."""
    if not isinstance(updated_at, datetime) or not isinstance(bar_date, date):
        return False
    # Multi-day backfills are already safely beyond the latest possible UTC offset.
    if (updated_at.date() - bar_date).days > 2:
        return False
    market = market or get_market_for_stock(code)
    if not market:
        return False
    local = get_market_now(market, current_time=updated_at.astimezone())
    if local.date() != bar_date:
        return local.date() < bar_date
    return (
        is_session_daily_bar_unclosed(market, market_now=local)
        or get_effective_trading_date(market, current_time=local) < bar_date
    )


def resolve_historical_daily_bar_date(
    market: Optional[str],
    target_date: date,
    phase: Optional[str],
) -> Optional[date]:
    """Resolve the completed daily bar that a historical phase could consume.

    A persisted ``effective_daily_bar_date`` remains the primary authority.
    This fallback is only for older snapshots that still contain a trustworthy
    phase. It fails closed for missing, unknown, or calendar-inconsistent phases.
    """
    if market not in MARKET_EXCHANGE or not _XCALS_AVAILABLE:
        return None

    normalized_phase = str(phase or "").strip().lower()
    if normalized_phase not in {
        "premarket",
        "intraday",
        "lunch_break",
        "closing_auction",
        "postmarket",
        "non_trading",
    }:
        return None

    try:
        cal = xcals.get_calendar(MARKET_EXCHANGE[market])
        is_session = bool(cal.is_session(target_date))

        if normalized_phase in {
            "premarket",
            "intraday",
            "lunch_break",
            "closing_auction",
        }:
            if not is_session:
                return None
            session = cal.date_to_session(target_date, direction="previous")
            return cal.previous_session(session).date()

        if normalized_phase == "postmarket":
            # ASX regular-session postmarket can precede its closing auction.
            # Without a timestamp or persisted effective date, finality cannot
            # be established from this phase label alone.
            if market == "au":
                return None
            return target_date if is_session else None

        if is_session:
            return None
        return cal.date_to_session(target_date, direction="previous").date()
    except Exception as e:
        logger.warning(
            "trading_calendar.resolve_historical_daily_bar_date fail-closed: %s",
            e,
        )
        return None


def _as_market_datetime(value: Any, tz_name: str) -> Optional[datetime]:
    """
    Convert exchange-calendar timestamps into market-local datetimes.

    Returns None for missing or pandas NaT-like values. Naive datetimes are
    interpreted as already expressed in the target market timezone, matching
    get_market_now()'s current_time contract.
    """
    if value is None:
        return None
    if pd.isna(value):
        return None

    try:
        if isinstance(value, pd.Timestamp):
            if value.tzinfo is None:
                dt = value.to_pydatetime()
            else:
                dt = value.tz_convert(tz_name).to_pydatetime()
        elif isinstance(value, datetime):
            dt = value
        elif hasattr(value, "to_pydatetime"):
            dt = value.to_pydatetime()
        else:
            return None
    except (AttributeError, TypeError, ValueError):
        return None

    tz = ZoneInfo(tz_name)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def infer_market_phase(
    market: Optional[str], current_time: Optional[datetime] = None
) -> MarketPhase:
    """
    Infer the regular-session market phase for a market.

    This P0 helper is intentionally fail-closed: unknown markets, unavailable
    exchange calendars, and calendar errors return ``MarketPhase.UNKNOWN``.
    That differs from ``is_market_open()`` and ``get_effective_trading_date()``,
    which keep their existing fail-open behavior for backwards compatibility.

    ``premarket`` and ``postmarket`` mean before/after the regular trading
    session only; they do not imply that extended-hours quote data is available.
    ``closing_auction`` uses a small per-market near-close heuristic window and
    does not model full exchange auction microstructure.
    AU uses XASX's regular-session boundaries without an auction heuristic:
    its approximate 10:00 open and 16:00 close do not model the randomized
    opening or the later closing auction. POSTMARKET is not bar finality.
    """
    if market not in MARKET_EXCHANGE or market not in MARKET_TIMEZONE:
        return MarketPhase.UNKNOWN
    if not _XCALS_AVAILABLE:
        return MarketPhase.UNKNOWN

    ex = MARKET_EXCHANGE[market]
    tz_name = MARKET_TIMEZONE[market]
    market_now = get_market_now(market, current_time=current_time)
    local_date = market_now.date()

    try:
        cal = xcals.get_calendar(ex)
        if not cal.is_session(local_date):
            return MarketPhase.NON_TRADING

        session = cal.date_to_session(local_date, direction="previous")
        session_open = _as_market_datetime(cal.session_open(session), tz_name)
        session_close = _as_market_datetime(cal.session_close(session), tz_name)
        if session_open is None or session_close is None:
            return MarketPhase.UNKNOWN

        session_close = _daily_session_end(market, session_close)
        if market_now < session_open:
            return MarketPhase.PREMARKET
        if market_now >= session_close:
            return MarketPhase.POSTMARKET

        # Calendars without session_has_break may still expose break timestamps.
        has_break = True
        if hasattr(cal, "session_has_break"):
            has_break = bool(cal.session_has_break(session))

        break_start = None
        break_end = None
        if has_break:
            break_start = _as_market_datetime(cal.session_break_start(session), tz_name)
            break_end = _as_market_datetime(cal.session_break_end(session), tz_name)

        window_minutes = _CLOSING_AUCTION_WINDOW_MINUTES.get(market, 0)
        closing_window_start = session_close - timedelta(minutes=window_minutes)

        if break_start is not None and break_end is not None:
            if market_now < break_start:
                return MarketPhase.INTRADAY
            if market_now < break_end:
                return MarketPhase.LUNCH_BREAK
            if market_now < closing_window_start:
                return MarketPhase.INTRADAY
            return MarketPhase.CLOSING_AUCTION

        if market_now < closing_window_start:
            return MarketPhase.INTRADAY
        return MarketPhase.CLOSING_AUCTION
    except Exception as e:
        logger.warning("trading_calendar.infer_market_phase fail-closed: %s", e)
        return MarketPhase.UNKNOWN


def _add_warning_code(warnings: List[str], code: str) -> None:
    if code not in warnings:
        warnings.append(code)


def _phase_booleans(
    phase: MarketPhase,
) -> Tuple[Optional[bool], Optional[bool], Optional[bool]]:
    if phase == MarketPhase.UNKNOWN:
        return None, None, None

    is_trading_day = phase != MarketPhase.NON_TRADING
    is_market_open_now = phase in {
        MarketPhase.INTRADAY,
        MarketPhase.CLOSING_AUCTION,
    }
    is_partial_bar = phase in {
        MarketPhase.INTRADAY,
        MarketPhase.LUNCH_BREAK,
        MarketPhase.CLOSING_AUCTION,
    }
    return is_trading_day, is_market_open_now, is_partial_bar


def get_session_open_close(
    market: Optional[str],
    session_date: date,
) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Return regular-session ``(open, close)`` in market local timezone, or ``(None, None)``."""
    ex = MARKET_EXCHANGE.get(market or "")
    tz_name = MARKET_TIMEZONE.get(market or "")
    if not ex or not tz_name or not _XCALS_AVAILABLE:
        return None, None

    try:
        cal = xcals.get_calendar(ex)
        if not cal.is_session(session_date):
            return None, None
        session = cal.date_to_session(session_date, direction="previous")
        close = _as_market_datetime(cal.session_close(session), tz_name)
        return (
            _as_market_datetime(cal.session_open(session), tz_name),
            _daily_session_end(market, close) if close else None,
        )
    except Exception as e:
        logger.warning("trading_calendar.get_session_open_close unavailable: %s", e)
        return None, None


def _session_open_close_for_today(
    market: str,
    market_now: datetime,
) -> Tuple[Optional[datetime], Optional[datetime]]:
    return get_session_open_close(market, market_now.date())


def _phase_minutes(
    market: Optional[str],
    market_now: datetime,
    phase: MarketPhase,
) -> Tuple[Optional[int], Optional[int], bool]:
    if (
        market not in MARKET_EXCHANGE
        or phase in {MarketPhase.UNKNOWN, MarketPhase.NON_TRADING, MarketPhase.POSTMARKET}
    ):
        return None, None, False
    if not _XCALS_AVAILABLE:
        return None, None, False

    try:
        session_open, session_close = _session_open_close_for_today(market, market_now)
    except Exception as e:
        logger.warning("trading_calendar.market_phase_context calendar_error: %s", e)
        return None, None, True

    if session_open is None or session_close is None:
        return None, None, False

    if phase == MarketPhase.PREMARKET and market_now < session_open:
        seconds = (session_open - market_now).total_seconds()
        return max(0, int(seconds // 60)), None, False

    if phase in {
        MarketPhase.INTRADAY,
        MarketPhase.LUNCH_BREAK,
        MarketPhase.CLOSING_AUCTION,
    } and market_now < session_close:
        seconds = (session_close - market_now).total_seconds()
        return None, max(0, int(seconds // 60)), False

    return None, None, False


def _normalize_analysis_phase(
    analysis_phase: Optional[str],
    analysis_intent: Optional[str],
) -> str:
    def _coerce(value: Optional[str]) -> str:
        if isinstance(value, MarketPhase):
            return value.value
        return str(value or "").strip().lower()

    requested = _coerce(analysis_phase) or "auto"
    legacy_intent = _coerce(analysis_intent)
    if requested == "auto" and legacy_intent and legacy_intent != "auto":
        requested = legacy_intent
    if requested not in _SUPPORTED_ANALYSIS_PHASES:
        raise ValueError(
            f"invalid analysis_phase: {requested}. "
            f"Must be one of {sorted(_SUPPORTED_ANALYSIS_PHASES)}"
        )
    return requested


def build_market_phase_context(
    *,
    market: Optional[str],
    current_time: Optional[datetime] = None,
    trigger_source: str = "system",
    analysis_intent: str = "auto",
    analysis_phase: str = "auto",
) -> MarketPhaseContext:
    """
    Build a JSON-safe runtime market-phase context for analysis plumbing.

    ``analysis_phase="auto"`` keeps calendar inference. Explicit supported
    phases override only the phase and derived flags/minute fields; they do
    not rewrite market-local time or the effective daily-bar date. The legacy
    ``analysis_intent`` argument remains a compatibility alias when
    ``analysis_phase`` is left as ``auto``.
    """
    requested_phase = _normalize_analysis_phase(analysis_phase, analysis_intent)
    market_now = get_market_now(market, current_time=current_time)
    warnings: List[str] = []

    if market == "au":
        _add_warning_code(warnings, "au_regular_session_approximation")
        _add_warning_code(warnings, "au_daily_bar_finality_unverified")

    if market not in MARKET_EXCHANGE or market not in MARKET_TIMEZONE:
        phase = MarketPhase.UNKNOWN
        _add_warning_code(warnings, "unknown_market")
    else:
        if not _XCALS_AVAILABLE:
            _add_warning_code(warnings, "calendar_unavailable")
        if requested_phase == "auto":
            phase = infer_market_phase(market, current_time=current_time)
            if phase == MarketPhase.UNKNOWN and _XCALS_AVAILABLE:
                _add_warning_code(warnings, "calendar_error")
        else:
            phase = MarketPhase(requested_phase)

    if requested_phase != "auto" and phase == MarketPhase.UNKNOWN:
        phase = MarketPhase(requested_phase)

    effective_daily_bar_date = get_effective_trading_date(
        market,
        current_time=current_time,
    )
    is_trading_day, is_market_open_now, is_partial_bar = _phase_booleans(phase)
    if market == "au" and phase == MarketPhase.POSTMARKET:
        # The regular-session close does not include ASX's later auction.
        # Even after the conservative reuse threshold, provider finality is
        # unverified rather than inferred from the calendar alone.
        is_partial_bar = (
            True if effective_daily_bar_date < market_now.date() else None
        )
    minutes_to_open, minutes_to_close, minutes_calendar_error = _phase_minutes(
        market,
        market_now,
        phase,
    )
    if minutes_calendar_error:
        _add_warning_code(warnings, "calendar_error")

    return MarketPhaseContext(
        market=market,
        phase=phase,
        market_local_time=market_now,
        session_date=market_now.date(),
        effective_daily_bar_date=effective_daily_bar_date,
        is_trading_day=is_trading_day,
        is_market_open_now=is_market_open_now,
        is_partial_bar=is_partial_bar,
        minutes_to_open=minutes_to_open,
        minutes_to_close=minutes_to_close,
        trigger_source=trigger_source or "system",
        analysis_intent=requested_phase,
        warnings=warnings,
    )


def get_exchange_sessions_in_range(
    market: Optional[str],
    start_date: date,
    end_date: date,
) -> Optional[List[date]]:
    """Return ascending exchange session dates in ``[start_date, end_date]``, or ``None`` if unavailable."""
    if market not in MARKET_EXCHANGE or not _XCALS_AVAILABLE or start_date > end_date:
        return None
    try:
        cal = xcals.get_calendar(MARKET_EXCHANGE[market])
        sessions = cal.sessions_in_range(start_date, end_date)
        return [s.date() for s in sessions]
    except Exception as e:
        logger.warning("trading_calendar.get_exchange_sessions_in_range fail-closed: %s", e)
        return None


def _coerce_calendar_date(value: Any) -> Optional[date]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 10:
            try:
                parsed = date.fromisoformat(text)
                return parsed if parsed.isoformat() == text else None
            except ValueError:
                return None
    return None


def _coerce_market_local_datetime(value: Any, tz_name: str) -> Optional[datetime]:
    if value is None or isinstance(value, bool):
        return None
    tz = ZoneInfo(tz_name)
    if isinstance(value, datetime):
        return value.astimezone(tz) if value.tzinfo is not None else value.replace(tzinfo=tz)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.astimezone(tz) if dt.tzinfo is not None else dt.replace(tzinfo=tz)
    return None


def resolve_pattern_closed_through(
    phase_context: Any,
    frozen_target: Optional[date] = None,
) -> Optional[date]:
    """Resolve the verified completed daily-bar cutoff for confirmed candlestick evidence.

    Uses only the supplied ``MarketPhaseContext`` (or its ``to_dict()`` mapping) and its
    recorded ``market_local_time`` — never samples a live clock. Fails closed (returns ``None``)
    when the exchange calendar is unavailable, warnings indicate calendar errors, or dates/phases
    are inconsistent.
    """
    if phase_context is None or not _XCALS_AVAILABLE:
        return None

    if isinstance(phase_context, MarketPhaseContext):
        ctx_map: Dict[str, Any] = phase_context.to_dict()
        raw_local_time: Any = phase_context.market_local_time
    elif isinstance(phase_context, dict):
        ctx_map = phase_context
        raw_local_time = ctx_map.get("market_local_time")
    else:
        return None

    market = ctx_map.get("market")
    if not isinstance(market, str) or market not in MARKET_EXCHANGE or market not in MARKET_TIMEZONE:
        return None

    raw_warnings = ctx_map.get("warnings")
    if raw_warnings is None:
        warnings_set: Set[str] = set()
    elif isinstance(raw_warnings, (list, tuple, set)):
        if not all(isinstance(item, str) for item in raw_warnings):
            return None
        warnings_set = set(raw_warnings)
    else:
        return None
    if warnings_set & {"unknown_market", "calendar_unavailable", "calendar_error"}:
        return None

    is_partial_bar = ctx_map.get("is_partial_bar")
    if is_partial_bar is not None and not isinstance(is_partial_bar, bool):
        return None

    raw_phase = ctx_map.get("phase")
    phase_str = raw_phase.value if isinstance(raw_phase, MarketPhase) else str(raw_phase or "").strip().lower()
    if phase_str not in {
        "premarket",
        "intraday",
        "lunch_break",
        "closing_auction",
        "postmarket",
        "non_trading",
    }:
        return None

    session_date = _coerce_calendar_date(ctx_map.get("session_date"))
    effective_date = _coerce_calendar_date(ctx_map.get("effective_daily_bar_date"))
    if session_date is None or effective_date is None or effective_date > session_date:
        return None

    tz_name = MARKET_TIMEZONE[market]
    market_local_time = _coerce_market_local_datetime(raw_local_time, tz_name)
    if market_local_time is None or market_local_time.date() != session_date:
        return None

    actual_phase = infer_market_phase(market, current_time=market_local_time)
    if actual_phase == MarketPhase.UNKNOWN:
        return None

    cal_effective = get_effective_trading_date(market, current_time=market_local_time)
    if effective_date != cal_effective:
        return None

    try:
        cal = xcals.get_calendar(MARKET_EXCHANGE[market])
        is_session_today = bool(cal.is_session(session_date))
        if is_session_today:
            today_session = cal.date_to_session(session_date, direction="previous")
            prev_session = cal.previous_session(today_session).date()
        else:
            prev_session = cal.date_to_session(session_date, direction="previous").date()
    except Exception as e:
        logger.warning("trading_calendar.resolve_pattern_closed_through fail-closed: %s", e)
        return None

    # Verify phase_str is compatible with actual trading-day status: a corrupt
    # "non_trading" phase on an actual trading day must fail closed.
    if phase_str == "non_trading" and is_session_today:
        return None

    # Actual session state establishes the ceiling: an explicit postmarket override
    # can NEVER authorize an actually open/premarket session.
    if actual_phase in {
        MarketPhase.PREMARKET,
        MarketPhase.INTRADAY,
        MarketPhase.LUNCH_BREAK,
        MarketPhase.CLOSING_AUCTION,
        MarketPhase.NON_TRADING,
    }:
        cutoff: Optional[date] = prev_session
    elif actual_phase == MarketPhase.POSTMARKET:
        if market == "au" and (
            "au_daily_bar_finality_unverified" in warnings_set
            or is_partial_bar is None
            or is_partial_bar is True
            or effective_date < session_date
        ):
            cutoff = prev_session
        else:
            cutoff = min(session_date, effective_date) if is_session_today else prev_session
    else:
        return None

    if cutoff is None:
        return None

    # Explicit premarket/intraday override or partial-bar flag caps cutoff strictly before session_date.
    if (
        phase_str in {"premarket", "intraday", "lunch_break", "closing_auction"}
        or is_partial_bar is True
    ):
        if cutoff >= session_date:
            cutoff = prev_session

    # Apply optional frozen historical replay target as an upper bound (snapped to an exchange session).
    if frozen_target is not None:
        frozen_date = _coerce_calendar_date(frozen_target)
        if frozen_date is None:
            return None
        try:
            frozen_session = (
                frozen_date
                if bool(cal.is_session(frozen_date))
                else cal.date_to_session(frozen_date, direction="previous").date()
            )
        except Exception as e:
            logger.warning("trading_calendar.resolve_pattern_closed_through frozen target fail-closed: %s", e)
            return None
        if frozen_session < cutoff:
            cutoff = frozen_session

    return cutoff


def get_open_markets_today() -> Set[str]:
    """
    Get markets that are open today (by each market's local timezone).

    Returns:
        Set of market keys that are trading today
    """
    if not _XCALS_AVAILABLE:
        return set(MARKET_TIMEZONE)
    result: Set[str] = set()
    for mkt, tz_name in MARKET_TIMEZONE.items():
        try:
            tz = ZoneInfo(tz_name)
            today = datetime.now(tz).date()
            if is_market_open(mkt, today):
                result.add(mkt)
        except Exception as e:
            logger.warning("get_open_markets_today fail-open for %s: %s", mkt, e)
            result.add(mkt)
    return result


def compute_effective_region(
    config_region: str, open_markets: Set[str]
) -> Optional[str]:
    """
    Compute effective market review region given config and open markets.

    Args:
        config_region: From MARKET_REVIEW_REGION (supported market key, 'both', or comma subset)
        open_markets: Markets open today

    Returns:
        None: caller uses config default (check disabled)
        '': all relevant markets closed, skip market review
        'cn' | 'hk' | 'us' | 'jp' | 'kr' | 'tw' | 'au': effective subset for today
    """
    markets = tuple(MARKET_EXCHANGE)
    normalized = (config_region or "cn").strip().lower()
    if not normalized:
        normalized = "cn"

    requested = {
        item.strip() for item in normalized.split(",") if item.strip()
    }
    if not requested:
        requested = {"cn"}

    if "both" in requested:
        requested = set(markets)
    else:
        # Ignore invalid tokens and only keep known markets.
        requested = {item for item in requested if item in markets}

    if not requested:
        # No valid market token left after filtering; follow parser fallback behavior.
        requested = {"cn"}

    # single explicit region: keep single-region return semantics (empty when closed)
    if len(requested) == 1:
        region = next(iter(requested))
        return region if region in open_markets else ""

    # multi-region subset: keep only markets open today, in canonical order
    open_selected = [m for m in markets if m in requested and m in open_markets]
    if not open_selected:
        return ""
    if len(open_selected) == 1:
        return open_selected[0]
    return ",".join(open_selected)


def is_session_daily_bar_unclosed(
    market: Optional[str],
    *,
    market_now: Optional[datetime] = None,
    phase_context: Any = None,
) -> bool:
    """Return True unless the current session's daily bar is positively proven closed.

    Decouples physical daily-bar completion from user-selected ``analysis_phase``
    overrides (e.g. ``analysis_phase="postmarket"`` or ``"premarket"`` requested
    during live US intraday trading) and fails closed to ``True`` whenever the
    exchange calendar is unavailable or returns ``MarketPhase.UNKNOWN``.
    """
    ctx_map: Optional[Dict[str, Any]] = None
    raw_local_time: Any = None
    if isinstance(phase_context, MarketPhaseContext):
        ctx_map = phase_context.to_dict()
        raw_local_time = phase_context.market_local_time
    elif isinstance(phase_context, dict):
        ctx_map = phase_context
        raw_local_time = ctx_map.get("market_local_time")

    if ctx_map is not None:
        if not market:
            raw_mkt = ctx_map.get("market")
            if isinstance(raw_mkt, str) and raw_mkt.strip():
                market = raw_mkt.strip().lower()

    if not market or market not in MARKET_EXCHANGE or market not in MARKET_TIMEZONE:
        return True

    tz_name = MARKET_TIMEZONE[market]
    effective_dt: Optional[datetime] = None
    has_explicit_time = False
    if raw_local_time is not None:
        effective_dt = _coerce_market_local_datetime(raw_local_time, tz_name)
        has_explicit_time = effective_dt is not None
    if effective_dt is None and market_now is not None:
        effective_dt = _coerce_market_local_datetime(market_now, tz_name)
        has_explicit_time = effective_dt is not None
    if effective_dt is None:
        effective_dt = get_market_now(market)

    if ctx_map is not None:
        warnings_raw = ctx_map.get("warnings")
        if isinstance(warnings_raw, (list, tuple, set)) and (
            set(warnings_raw) & {"unknown_market", "calendar_unavailable", "calendar_error"}
        ):
            return True
        session_d = _coerce_calendar_date(ctx_map.get("session_date")) or effective_dt.date()
        eff_bar_d = _coerce_calendar_date(ctx_map.get("effective_daily_bar_date"))
        if eff_bar_d is not None and eff_bar_d < session_d and is_market_open(market, session_d):
            return True
        if ctx_map.get("is_partial_bar") is None and "is_partial_bar" in ctx_map:
            return True

    if not _XCALS_AVAILABLE:
        return True

    actual_phase = infer_market_phase(market, current_time=effective_dt)
    if actual_phase == MarketPhase.UNKNOWN:
        return True
    if actual_phase in {
        MarketPhase.PREMARKET,
        MarketPhase.INTRADAY,
        MarketPhase.LUNCH_BREAK,
        MarketPhase.CLOSING_AUCTION,
    }:
        return True
    if not has_explicit_time and ctx_map is not None and ctx_map.get("is_partial_bar") is True:
        return True
    return False
