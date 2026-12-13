# -*- coding: utf-8 -*-
"""Pure exchange session calendar and visibility rules for commodity futures (Issue #2823).

Design rules:
- Lazily loads ``exchange_calendars`` ONLY when invoked so disabled deployments
  incur zero calendar initialization overhead.
- Uses ``XNYS`` regular federal holiday membership for COMEX/NYMEX settlement
  trade dates (excluding US federal holidays without CME daily settlement such
  as Thanksgiving, MLK Day, Memorial Day, Labor Day) while restoring NYSE-only
  ad-hoc equity closures (e.g., National Days of Mourning such as 2018-12-05
  and 2025-01-09, verified open against ``us_futures``) where COMEX/NYMEX
  metals and energy futures traded normal full sessions and published official
  daily settlements, and applying COMEX/NYMEX regular close (16:00
  America/Chicago, DST-aware) and shortened early-close sessions (12:45
  America/Chicago on Black Friday / Christmas Eve).
- Enforces a conservative post-close publication buffer for daily Yahoo bars
  (default 30 minutes, internal policy) so unfinished or unsettled bars cannot
  leak across an analysis cutoff timestamp.
- Supports injectable schedules and domestic SHFE/INE day/night session
  attribution (including recess/lunch exclusion, same-evening vs post-midnight
  night closes, Friday night -> Monday, and pre-holiday night cancellation).
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Iterable, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_PUBLICATION_BUFFER = timedelta(minutes=30)

_CME_TZ = ZoneInfo("America/Chicago")
_SHFE_TZ = ZoneInfo("Asia/Shanghai")

_CME_REGULAR_CLOSE = time(16, 0)
_CME_EARLY_CLOSE = time(12, 45)
_SHFE_REGULAR_CLOSE = time(15, 0)

# XNYS aligns with COMEX/NYMEX daily settlement trade dates (excludes US federal
# holidays where Globex has no separate daily settlement) and identifies
# shortened US market sessions (Black Friday, Christmas Eve).
_EXCHANGE_CALENDAR_CODE: Mapping[str, str] = {
    "COMEX": "XNYS",
    "NYMEX": "XNYS",
    "SHFE": "XSHG",
    "INE": "XSHG",
}

_EXCHANGE_TIMEZONE: Mapping[str, ZoneInfo] = {
    "COMEX": _CME_TZ,
    "NYMEX": _CME_TZ,
    "SHFE": _SHFE_TZ,
    "INE": _SHFE_TZ,
}

_EXCHANGE_REGULAR_CLOSE: Mapping[str, time] = {
    "COMEX": _CME_REGULAR_CLOSE,
    "NYMEX": _CME_REGULAR_CLOSE,
    "SHFE": _SHFE_REGULAR_CLOSE,
    "INE": _SHFE_REGULAR_CLOSE,
}

_EXCHANGE_EARLY_CLOSE: Mapping[str, time] = {
    "COMEX": _CME_EARLY_CLOSE,
    "NYMEX": _CME_EARLY_CLOSE,
}

_CALENDAR_CACHE: dict[str, object] = {}
_CALENDAR_LOCK = threading.Lock()


@dataclass(frozen=True)
class CommoditySession:
    """One exchange trading session with UTC close and cutoff-eligibility instants."""

    trade_date: date
    close_at: datetime
    eligible_at: datetime


def exchange_timezone(exchange: str) -> ZoneInfo:
    """Return the IANA timezone for a supported commodity exchange."""
    normalized = str(exchange or "").strip().upper()
    tz = _EXCHANGE_TIMEZONE.get(normalized)
    if tz is None:
        raise ValueError(f"Unsupported commodity exchange: {exchange}")
    return tz


def _get_exchange_calendar(calendar_code: str) -> object | None:
    """Lazily fetch and cache an ``exchange_calendars`` calendar instance."""
    with _CALENDAR_LOCK:
        cached = _CALENDAR_CACHE.get(calendar_code)
        if cached is not None:
            return cached
    try:
        import exchange_calendars as xcals  # noqa: PLC0415 - intentional lazy import

        cal = xcals.get_calendar(calendar_code)
    except Exception as exc:  # noqa: BLE001 - degrade explicitly to calendar_unknown
        logger.warning(
            "Commodity session calendar %s unavailable: %s",
            calendar_code,
            exc,
        )
        return None
    with _CALENDAR_LOCK:
        _CALENDAR_CACHE[calendar_code] = cal
    return cal


def session_close_utc(
    exchange: str,
    trade_date: date,
    *,
    close_local_override: Optional[time] = None,
) -> datetime:
    """Return the UTC close timestamp for ``exchange`` on ``trade_date`` (DST-aware)."""
    normalized = str(exchange or "").strip().upper()
    tz = _EXCHANGE_TIMEZONE.get(normalized)
    close_local = close_local_override or _EXCHANGE_REGULAR_CLOSE.get(normalized)
    if tz is None or close_local is None:
        raise ValueError(f"Unsupported commodity exchange: {exchange}")
    return datetime.combine(trade_date, close_local, tzinfo=tz).astimezone(timezone.utc)


def _extract_calendar_adhoc_holiday_dates(
    cal: object,
    *,
    start_date: date,
    end_date: date,
) -> set[date]:
    """Return weekday dates closed ad-hoc on ``cal`` within ``[start_date, end_date]``."""
    raw_adhoc = getattr(cal, "adhoc_holidays", None)
    if raw_adhoc is None:
        return set()
    dates: set[date] = set()
    try:
        for ts in raw_adhoc:
            d = ts.date() if hasattr(ts, "date") else ts
            if isinstance(d, date) and start_date <= d <= end_date and d.weekday() < 5:
                dates.add(d)
    except Exception:  # noqa: BLE001 - stub calendars may omit adhoc_holidays
        return set()
    return dates


def _is_us_futures_session(
    candidate: date,
    *,
    us_futures_cal: object | None,
) -> bool:
    if us_futures_cal is None:
        return True
    try:
        return bool(us_futures_cal.is_session(candidate.isoformat()))
    except Exception:  # noqa: BLE001 - out-of-range fallback
        return True
def _extract_calendar_early_close_dates(cal: object) -> set[date]:
    raw_early = getattr(cal, "early_closes", None)
    if raw_early is None:
        return set()
    dates: set[date] = set()
    try:
        for ts in raw_early:
            d = ts.date() if hasattr(ts, "date") else ts
            if isinstance(d, date):
                dates.add(d)
    except Exception:  # noqa: BLE001 - stub calendars may omit early_closes
        return set()
    return dates


def resolve_exchange_sessions(
    exchange: str,
    *,
    start_date: date,
    end_date: date,
    publication_buffer: timedelta = DEFAULT_PUBLICATION_BUFFER,
    early_closes: Optional[Mapping[date, time]] = None,
    schedule_override: Optional[Sequence[CommoditySession]] = None,
    calendar_loader: Optional[Callable[[str], object | None]] = None,
) -> Tuple[Optional[Tuple[CommoditySession, ...]], bool]:
    """Return ``(sessions_ascending, calendar_known)`` for ``[start_date, end_date]``.

    Never fabricates weekday sessions when ``exchange_calendars`` is unavailable:
    returns ``(None, False)`` so callers degrade explicitly to ``calendar_unknown``.
    """
    if start_date > end_date:
        return (), True

    if schedule_override is not None:
        filtered = sorted(
            (
                s
                for s in schedule_override
                if start_date <= s.trade_date <= end_date
            ),
            key=lambda item: item.trade_date,
        )
        return tuple(filtered), True

    normalized = str(exchange or "").strip().upper()
    cal_code = _EXCHANGE_CALENDAR_CODE.get(normalized)
    if cal_code is None:
        return None, False

    loader = calendar_loader or _get_exchange_calendar
    cal = loader(cal_code)
    if cal is None:
        return None, False

    try:
        raw_sessions = cal.sessions_in_range(start_date, end_date)
    except Exception as exc:  # noqa: BLE001 - out-of-range or broken calendar
        logger.warning(
            "Failed to resolve %s sessions for %s..%s: %s",
            normalized,
            start_date.isoformat(),
            end_date.isoformat(),
            exc,
        )
        return None, False

    calendar_early_dates = _extract_calendar_early_close_dates(cal)
    default_early_time = _EXCHANGE_EARLY_CLOSE.get(normalized)
    early_map = early_closes or {}
    session_dates_set: set[date] = set()
    for ts in raw_sessions:
        session_date = ts.date() if hasattr(ts, "date") else ts
        if isinstance(session_date, date):
            session_dates_set.add(session_date)

    # Restore NYSE-only ad-hoc equity closures (e.g., National Days of Mourning
    # like 2018-12-05 and 2025-01-09) where COMEX/NYMEX metals & energy traded
    # full settlement sessions while NYSE closed.
    if normalized in {"COMEX", "NYMEX"}:
        adhoc_dates = _extract_calendar_adhoc_holiday_dates(
            cal,
            start_date=start_date,
            end_date=end_date,
        )
        if adhoc_dates:
            us_futures_cal = (
                _get_exchange_calendar("us_futures")
                if calendar_loader is None
                else None
            )
            for adhoc_date in adhoc_dates:
                if _is_us_futures_session(adhoc_date, us_futures_cal=us_futures_cal):
                    session_dates_set.add(adhoc_date)

    sessions: list[CommoditySession] = []
    for session_date in sorted(session_dates_set):
        close_override = early_map.get(session_date)
        if close_override is None and default_early_time is not None and session_date in calendar_early_dates:
            close_override = default_early_time
        close_utc = session_close_utc(
            normalized,
            session_date,
            close_local_override=close_override,
        )
        sessions.append(
            CommoditySession(
                trade_date=session_date,
                close_at=close_utc,
                eligible_at=close_utc + publication_buffer,
            )
        )
    return tuple(sessions), True


def resolve_visible_sessions(
    exchange: str,
    *,
    cutoff_at: datetime,
    trade_date: Optional[date] = None,
    lookback_days: int = 35,
    publication_buffer: timedelta = DEFAULT_PUBLICATION_BUFFER,
    early_closes: Optional[Mapping[date, time]] = None,
    schedule_override: Optional[Sequence[CommoditySession]] = None,
    calendar_loader: Optional[Callable[[str], object | None]] = None,
) -> Tuple[Optional[Tuple[CommoditySession, ...]], bool]:
    """Return all completed sessions eligible at ``cutoff_at``.

    When ``trade_date`` is omitted (the normal cross-market path), the session
    ceiling is derived from ``cutoff_at`` in the commodity exchange's own
    timezone so a domestic equity holiday (e.g., Chinese Golden Week) never
    freezes overseas commodity history. Requires an aware ``cutoff_at``.
    """
    if cutoff_at.tzinfo is None or cutoff_at.utcoffset() is None:
        raise ValueError("cutoff_at must be timezone-aware")
    try:
        cutoff_utc = cutoff_at.astimezone(timezone.utc)
        tz = exchange_timezone(exchange)
        cutoff_local_date = cutoff_utc.astimezone(tz).date()
    except OverflowError as exc:
        raise ValueError("cutoff_at timestamp out of representable range") from exc

    ceiling_date = min(trade_date, cutoff_local_date) if trade_date is not None else cutoff_local_date
    start_date = ceiling_date - timedelta(days=max(14, int(lookback_days)))

    sessions, calendar_known = resolve_exchange_sessions(
        exchange,
        start_date=start_date,
        end_date=ceiling_date,
        publication_buffer=publication_buffer,
        early_closes=early_closes,
        schedule_override=schedule_override,
        calendar_loader=calendar_loader,
    )
    if not calendar_known or sessions is None:
        return None, False

    visible = tuple(
        session
        for session in sessions
        if session.trade_date <= ceiling_date and session.eligible_at <= cutoff_utc
    )
    return visible, True


def attribute_domestic_futures_trade_date(
    timestamp: datetime,
    *,
    trading_dates: Iterable[date],
    cancelled_night_session_dates: Iterable[date] = (),
    night_close_local: time = time(2, 30),
) -> Optional[date]:
    """Attribute a domestic SHFE/INE timestamp to its official exchange trading date.

    Explicitly models SHFE/INE active trading intervals (Asia/Shanghai):
    - Daytime morning session 1: ``09:00..10:15`` (excludes ``10:15..10:30`` recess)
    - Daytime morning session 2: ``10:30..11:30`` (excludes ``11:30..13:30`` lunch)
    - Daytime afternoon session: ``13:30..15:00``
    - Evening night session starting ``21:00``:
      - If ``night_close_local >= time(21, 0)`` (same-evening close such as ``23:00``):
        active only during ``21:00..night_close_local`` on a non-cancelled trading day ``D``,
        attributed to the first trading day strictly after ``D``.
      - If ``night_close_local < time(9, 0)`` (post-midnight close such as ``01:00`` copper
        or ``02:30`` gold/silver/crude): active ``21:00..23:59:59`` on ``D`` AND
        ``00:00..night_close_local`` on ``D + 1``, both attributed to the first trading
        day strictly after ``D`` iff ``D`` is a non-cancelled trading day.
    - Outside active intervals (or cancelled pre-holiday nights): returns ``None``.
    """
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")

    local_dt = timestamp.astimezone(_SHFE_TZ)
    local_date = local_dt.date()
    local_time = local_dt.time()

    ordered_dates = sorted(set(trading_dates))
    trading_set = set(ordered_dates)
    cancelled_set = set(cancelled_night_session_dates)

    def _next_trading_date(after_date: date) -> Optional[date]:
        for candidate in ordered_dates:
            if candidate > after_date:
                return candidate
        return None

    # Regular daytime intervals (excluding 10:15-10:30 recess and 11:30-13:30 lunch)
    in_day_session = (
        (time(9, 0) <= local_time <= time(10, 15))
        or (time(10, 30) <= local_time <= time(11, 30))
        or (time(13, 30) <= local_time <= _SHFE_REGULAR_CLOSE)
    )
    if in_day_session:
        return local_date if local_date in trading_set else None

    same_evening_close = night_close_local >= time(21, 0)
    if same_evening_close:
        if time(21, 0) <= local_time <= night_close_local:
            if local_date not in trading_set or local_date in cancelled_set:
                return None
            return _next_trading_date(local_date)
        return None

    # Post-midnight night session (e.g., 21:00..01:00 or 21:00..02:30)
    if local_time >= time(21, 0):
        if local_date not in trading_set or local_date in cancelled_set:
            return None
        return _next_trading_date(local_date)

    if local_time <= night_close_local:
        prev_day = local_date - timedelta(days=1)
        if prev_day not in trading_set or prev_day in cancelled_set:
            return None
        return _next_trading_date(prev_day)

    return None
