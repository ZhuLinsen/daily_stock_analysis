"""DB-first K-line history loader for Agent tools.

Provides:
- ContextVar-based frozen target_date propagation across threads
- ``load_history_df``: read from DB first, DataFetcherManager fallback

Fixes #1066 – eliminates 45+ redundant HTTP requests per stock in Agent mode.
"""
from __future__ import annotations

from concurrent.futures import CancelledError
from contextlib import contextmanager
import contextvars
import logging
import math
from datetime import date, datetime, timedelta
from threading import Event, Lock
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pandas as pd

from src.core.stock_execution_context import (
    is_current_stock_cancelled,
    raise_if_stock_cancelled,
)

logger = logging.getLogger(__name__)
_CACHE_MIN_RECORDS = 30


class HistoryIdentityError(ValueError):
    """A strict tool identity cannot be preserved by the history read path."""


def finite_volume_ratio(value: Any) -> Optional[float]:
    """Keep genuine zero ratios and represent unavailable ratios as null."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _restore_unavailable_volume_ratios(frame: pd.DataFrame) -> None:
    """Keep missing volume ratios as None after rebuilding bars into a frame.

    SQLite stores an unavailable ratio as NULL and the first bar as 1.0.
    Building one DataFrame from that mix promotes the column to float64 and
    turns NULL into NaN. Writing None back into the float column does the
    same, so the column becomes object dtype only when a ratio is missing.
    """
    if frame is None or frame.empty or "volume_ratio" not in frame.columns:
        return
    restored = [finite_volume_ratio(value) for value in frame["volume_ratio"].tolist()]
    if any(value is None for value in restored):
        frame["volume_ratio"] = pd.Series(restored, index=frame.index, dtype=object)


# ---------------------------------------------------------------------------
# Frozen target date (ContextVar) – set once per stock in pipeline, read by
# all agent tool threads via copy_context().run().
# ---------------------------------------------------------------------------
_frozen_target_date: contextvars.ContextVar[Optional[date]] = contextvars.ContextVar(
    "_frozen_target_date", default=None,
)


def set_frozen_target_date(d: date) -> contextvars.Token:
    return _frozen_target_date.set(d)


def get_frozen_target_date() -> Optional[date]:
    return _frozen_target_date.get()


def reset_frozen_target_date(token: contextvars.Token) -> None:
    _frozen_target_date.reset(token)


# ---------------------------------------------------------------------------
# Internal DataFetcherManager singleton (fallback only)
# ---------------------------------------------------------------------------
_fetcher_singleton = None
_fetcher_lock = Lock()


class _InFlightHistoryFetch:
    """Single-flight state for an active network daily-history fetch."""

    __slots__ = ("days", "manager", "event", "df", "source", "cancelled")

    def __init__(self, days: int, manager: Any) -> None:
        self.days = days
        self.manager = manager
        self.event = Event()
        self.df: Optional[pd.DataFrame] = None
        self.source: str = "none"
        self.cancelled: bool = False


_inflight_lock = Lock()
_inflight_fetches: Dict[Tuple[str, date, Any, Optional[int], bool], List[_InFlightHistoryFetch]] = {}


def _get_fetcher_manager():
    global _fetcher_singleton
    if _fetcher_singleton is None:
        with _fetcher_lock:
            if _fetcher_singleton is None:
                from data_provider import DataFetcherManager
                _fetcher_singleton = DataFetcherManager()
    return _fetcher_singleton


# ---------------------------------------------------------------------------
# DB-first history loader
# ---------------------------------------------------------------------------
def _history_code_candidates(stock_code: str, stock_identity=None) -> Tuple[List[str], str]:
    from data_provider.base import canonical_stock_code, normalize_stock_code
    from src.services.stock_list_parser import ParseStatus, parse_analysis_target

    raw_code = str(stock_code or "").strip()
    if stock_identity is not None:
        if raw_code != stock_identity.stock_code:
            raise HistoryIdentityError("History identity does not match the bound tool code")
        return [stock_identity.stock_code], stock_identity.stock_code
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


# Agent tools reload bars independently of the realtime trend overlay. Keep this
# signal out of cached frames, which may be shared by concurrent analyses.
_unverified_volume_code: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_unverified_volume_code", default=None,
)
_intraday_volume_scope: contextvars.ContextVar[Optional[Tuple[str, Dict[str, Any]]]] = contextvars.ContextVar(
    "_intraday_volume_scope", default=None,
)


@contextmanager
def agent_volume_scope(
    stock_code: str,
    *,
    unverified: bool,
    intraday_volume_context: Optional[Dict[str, Any]] = None,
) -> Iterator[None]:
    """Limit an overlay's volume warning/intraday context to the current Agent execution."""
    token = _unverified_volume_code.set(stock_code if unverified else None)
    intraday_token = _intraday_volume_scope.set(
        (stock_code, dict(intraday_volume_context))
        if isinstance(intraday_volume_context, dict)
        else None
    )
    try:
        yield
    finally:
        _intraday_volume_scope.reset(intraday_token)
        _unverified_volume_code.reset(token)


def agent_intraday_volume_context(stock_code: str) -> Optional[Dict[str, Any]]:
    """Return scoped intraday volume context when ``stock_code`` matches the active Agent scope."""
    scoped = _intraday_volume_scope.get()
    if scoped is None:
        return None
    scoped_code, ctx = scoped
    if scoped_code == stock_code:
        return dict(ctx)
    from src.agent.tools.execution import get_tool_stock_identity

    _, current = _history_code_candidates(stock_code, get_tool_stock_identity(stock_code))
    if current == _history_code_candidates(scoped_code)[1]:
        return dict(ctx)
    return None


def agent_volume_unverified(stock_code: str) -> bool:
    """Compare history identities so aliases match without mixing stocks and indices."""
    code = _unverified_volume_code.get()
    if code is None:
        return False
    if code == stock_code:
        return True
    from src.agent.tools.execution import get_tool_stock_identity

    _, current = _history_code_candidates(stock_code, get_tool_stock_identity(stock_code))
    return current == _history_code_candidates(code)[1]


def _coerce_bar_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d").date()
        except ValueError:
            return date.min
    if hasattr(value, "date"):
        try:
            coerced = value.date()
            return coerced if isinstance(coerced, date) else date.min
        except Exception:
            return date.min
    return date.min


def _bar_date(bar: Any) -> date:
    row_date = _coerce_bar_date(getattr(bar, "date", None))
    if row_date != date.min:
        return row_date
    if hasattr(bar, "to_dict"):
        try:
            return _coerce_bar_date((bar.to_dict() or {}).get("date"))
        except Exception:
            return date.min
    return date.min


def closed_agent_bars(stock_code: str, df: pd.DataFrame) -> pd.DataFrame:
    """Verify the exchange cutoff even when a provider ignores the requested end date."""
    from src.core.candlestick_patterns import _coerce_bar_date as parse_date, _is_explicitly_unclosed_row
    from src.core.intraday_volume import resolve_agent_tool_market
    from src.core.trading_calendar import (
        build_market_phase_context, resolve_pattern_closed_through,
    )

    attrs_backup = dict(getattr(df, "attrs", {}))
    market = resolve_agent_tool_market(stock_code)
    if not market or "date" not in df.columns:
        empty = df.iloc[:0].copy()
        empty.attrs = dict(attrs_backup)
        return empty
    cutoff = resolve_pattern_closed_through(
        build_market_phase_context(market=market), frozen_target=get_frozen_target_date(),
    )
    if cutoff is None:
        empty = df.iloc[:0].copy()
        empty.attrs = dict(attrs_backup)
        return empty
    keep = [
        (day := parse_date(row.get("date"))) is not None
        and day <= cutoff and not _is_explicitly_unclosed_row(row, df.columns)
        for row in df.to_dict(orient="records")
    ]
    keep_all = all(keep)
    if keep_all and "missing_close_dates" not in attrs_backup:
        return df
    closed = df.copy() if keep_all else df.loc[keep].copy()
    closed.attrs = attrs_backup
    if "missing_close_dates" in attrs_backup:
        closed.attrs["missing_close_dates"] = frozenset(
            day for day in attrs_backup["missing_close_dates"] if day <= cutoff
        )
    return closed


def cached_daily_frame(bars: list) -> pd.DataFrame:
    """Preserve gaps in legacy history instead of treating early writes as final closes."""
    from data_provider.base import (
        OHLC_PROVENANCE_IMPUTED,
        OHLC_PROVENANCE_OBSERVED,
        VOLUME_PROVENANCE_MISSING,
        VOLUME_PROVENANCE_OBSERVED,
        normalize_iso_date_str,
    )
    from src.core.trading_calendar import was_cached_before_close

    rows = []
    vol_missing: set[str] = set()
    vol_observed: set[str] = set()
    ohlc_imputed: set[str] = set()
    ohlc_observed: set[str] = set()
    all_rows_ohlc_imputed = bool(bars)

    for bar in bars:
        row = bar.to_dict()
        row_date_iso = normalize_iso_date_str(row.get("date"))

        raw_vp = getattr(bar, "volume_provenance", None)
        vp = raw_vp.strip().lower() if isinstance(raw_vp, str) else None
        if vp == VOLUME_PROVENANCE_MISSING:
            row = {**row, "volume": None}
            if row_date_iso:
                vol_missing.add(row_date_iso)
        elif vp == VOLUME_PROVENANCE_OBSERVED:
            if row_date_iso:
                vol_observed.add(row_date_iso)
        elif "volume" in row:
            # Legacy/unknown provenance: NEVER infer 0.0 as missing,
            # but NULL/non-finite/negative volume is genuinely missing.
            raw_vol = row.get("volume")
            vol_is_missing = False
            if raw_vol is None or isinstance(raw_vol, bool):
                vol_is_missing = True
            else:
                try:
                    num_vol = float(raw_vol)
                    if not math.isfinite(num_vol) or num_vol < 0:
                        vol_is_missing = True
                except (TypeError, ValueError, OverflowError):
                    vol_is_missing = True
            if vol_is_missing:
                row = {**row, "volume": None}
                if row_date_iso:
                    vol_missing.add(row_date_iso)

        raw_op = getattr(bar, "ohlc_provenance", None)
        op = raw_op.strip().lower() if isinstance(raw_op, str) else None
        if op == OHLC_PROVENANCE_IMPUTED:
            if row_date_iso:
                ohlc_imputed.add(row_date_iso)
        else:
            all_rows_ohlc_imputed = False
            if op == OHLC_PROVENANCE_OBSERVED and row_date_iso:
                ohlc_observed.add(row_date_iso)

        if isinstance(row.get("code"), str) and was_cached_before_close(
            row["code"], row.get("date"), getattr(bar, "updated_at", None)
        ):
            row = {**row, "is_partial_bar": True}
        rows.append(row)
    if any("is_partial_bar" in row for row in rows):
        rows = [{"is_partial_bar": False, **row} for row in rows]
    frame = pd.DataFrame(rows)
    _restore_unavailable_volume_ratios(frame)
    if vol_missing:
        frame.attrs["volume_missing_dates"] = frozenset(vol_missing)
    if vol_observed:
        frame.attrs["volume_observed_dates"] = frozenset(vol_observed)
    if ohlc_imputed:
        frame.attrs["ohlc_imputed_dates"] = frozenset(ohlc_imputed)
    if ohlc_observed:
        frame.attrs["ohlc_observed_dates"] = frozenset(ohlc_observed)
    if all_rows_ohlc_imputed:
        frame.attrs["ohlc_synthesized"] = True
    return frame


def _select_best_bars(db, stock_code: str, start: date, end: date, stock_identity=None,
                      minimum=None, *, days=60, contiguous=False):
    from data_provider.base import (
        daily_history_rank,
        latest_valid_daily_date,
        usable_daily_count,
    )

    candidates, normalized_code = _history_code_candidates(stock_code, stock_identity)
    best_frame = None
    best_key = None
    best_count = 0
    best_date = date.min

    for candidate in candidates:
        if contiguous and hasattr(type(db), "get_data_range_with_close_gaps"):
            bars, gaps = db.get_data_range_with_close_gaps(candidate, start, end)
            bars = list(bars or [])
        else:
            bars = list(db.get_data_range(candidate, start, end) or [])
            gaps = None
        if not bars:
            continue
        frame = cached_daily_frame(bars)
        if contiguous:
            if gaps is not None:
                frame.attrs["missing_close_dates"] = frozenset(gaps)
            elif hasattr(type(db), "get_daily_close_gaps"):
                frame.attrs["missing_close_dates"] = db.get_daily_close_gaps(candidate, start, end)
        latest_date = (
            latest_valid_daily_date(frame, days, end, contiguous)
            if minimum
            else max(_bar_date(bar) for bar in bars)
        )
        count = usable_daily_count(frame, days, end, contiguous) if minimum else len(bars)
        key = (daily_history_rank(latest_date, count, minimum), candidate == normalized_code)
        if best_key is None or key > best_key:
            best_key = key
            best_frame, best_count, best_date = frame, count, latest_date

    return best_frame, best_count, best_date


def load_history_df(
    stock_code: str,
    days: int = 60,
    target_date: Optional[date] = None,
    *,
    min_records: Optional[int] = None,
    contiguous: bool = False,
) -> Tuple[Optional[pd.DataFrame], str]:
    """Load K-line history, DB first with DataFetcherManager fallback.

    Returns ``(df, source)`` where *source* is ``"db_cache"`` on DB hit or the
    actual provider name on network fallback.  Returns ``(None, "none")`` when
    both paths fail.
    """
    from src.storage import get_db
    from src.agent.tools.execution import get_tool_stock_identity, get_tool_analysis_target

    # Resolve before the cache/provider exception boundaries. A lost strict
    # binding is not a cache miss and must never enter untyped fallback.
    identity = get_tool_stock_identity(stock_code)
    analysis_target = get_tool_analysis_target(stock_code)

    # Resolve effective end date
    if target_date is not None:
        end = target_date
    else:
        frozen = get_frozen_target_date()
        end = frozen if frozen else date.today()

    # Calendar-day buffer: ~1.8x trading days + margin for long holidays
    try:
        start = end - timedelta(days=int(days * 1.8) + 10)
    except OverflowError:
        return None, "none"
    db_df: Optional[pd.DataFrame] = None
    db_latest_date = date.min
    db_count = 0
    from data_provider.base import (
        daily_history_rank,
        latest_valid_daily_date,
        usable_daily_count,
    )

    minimum = min(days, min_records) if min_records is not None else None

    # --- 1. DB lookup (canonical code, then prefix-stripped fallback) ------
    try:
        db = get_db()
        db_df, db_count, db_latest_date = _select_best_bars(
            db, stock_code, start, end, identity, minimum, days=days, contiguous=contiguous,
        )
        min_threshold = min_records if min_records is not None else _CACHE_MIN_RECORDS
        required_records = max(min(days, min_threshold), 1)
        if db_df is not None and db_latest_date >= end and db_count >= required_records:
            logger.debug(
                "load_history_df(%s): %d bars from DB (requested %d)",
                stock_code, len(db_df), days,
            )
            return db_df, "db_cache"
    except (HistoryIdentityError, CancelledError):
        raise
    except Exception as e:
        logger.debug("load_history_df(%s): DB read failed: %s", stock_code, e)

    # --- 2. Network fallback via singleton DataFetcherManager -------------
    # Deduplicate concurrent cold-cache fetches (e.g. parallel get_daily_history
    # + analyze_trend) so the serialized fetcher lock is hit once instead of
    # queuing a duplicate network round-trip that risks per-tool timeouts.
    from src.agent.tools.execution import is_tool_cancellation_requested

    _, normalized_code = _history_code_candidates(stock_code, identity)
    target_scope = (
        (
            getattr(analysis_target, "asset_type", None),
            getattr(analysis_target, "canonical_id", None),
        )
        if identity is not None
        else None
    )
    # Ranked requests (min_records) evaluate providers over df.tail(days), so a
    # larger in-flight window can accept a source that fails a shorter window.
    # Reuse larger windows only for unranked reads; keep same-window sharing for all.
    flight_key = (normalized_code, end, target_scope, minimum, contiguous)

    fallback_kwargs = {}
    if contiguous:
        fallback_kwargs["contiguous"] = True
    if min_records is not None:
        fallback_kwargs["min_records"] = min(days, min_records)
    if identity is not None:
        fallback_kwargs["analysis_target"] = analysis_target

    def _run_network_fetch(manager_obj: Any) -> Tuple[Optional[pd.DataFrame], str]:
        fetched_df, fetched_source = manager_obj.get_daily_data(
            stock_code,
            end_date=end.isoformat(),
            days=days,
            **fallback_kwargs,
        )
        if fetched_df is not None and not fetched_df.empty and "date" in fetched_df.columns:
            parsed_dates = pd.to_datetime(fetched_df["date"], errors="coerce").dt.date
            if bool((parsed_dates.notna() & (parsed_dates > end)).any()):
                attrs_backup = dict(getattr(fetched_df, "attrs", {}))
                fetched_df = fetched_df[
                    parsed_dates.isna() | (parsed_dates <= end)
                ].reset_index(drop=True)
                fetched_df.attrs = attrs_backup
        return fetched_df, fetched_source

    df: Optional[pd.DataFrame] = None
    source: str = "none"
    try:
        raise_if_stock_cancelled()
        manager = _get_fetcher_manager()
        while True:
            raise_if_stock_cancelled()
            if is_tool_cancellation_requested():
                break

            leader = False
            with _inflight_lock:
                entries = _inflight_fetches.get(flight_key, [])
                flight = next(
                    (
                        item
                        for item in entries
                        if item.manager is manager
                        and (item.days == days if minimum else item.days >= days)
                    ),
                    None,
                )
                if flight is None:
                    flight = _InFlightHistoryFetch(days=days, manager=manager)
                    _inflight_fetches.setdefault(flight_key, []).append(flight)
                    leader = True

            if leader:
                try:
                    raise_if_stock_cancelled()
                    fetched_df, fetched_source = _run_network_fetch(manager)
                    if is_current_stock_cancelled():
                        flight.cancelled = True
                        raise_if_stock_cancelled()
                    if (
                        (fetched_df is None or fetched_df.empty)
                        and is_tool_cancellation_requested()
                    ):
                        flight.cancelled = True
                    else:
                        flight.df = (
                            fetched_df.copy(deep=True)
                            if fetched_df is not None
                            else None
                        )
                        flight.source = fetched_source
                        df = fetched_df
                        source = fetched_source
                except CancelledError:
                    flight.cancelled = True
                    raise
                except Exception as e:
                    logger.warning(
                        "load_history_df(%s): DataFetcherManager failed: %s",
                        stock_code,
                        e,
                    )
                    flight.df = None
                    flight.source = "none"
                except BaseException:
                    flight.cancelled = True
                    raise
                finally:
                    with _inflight_lock:
                        bucket = _inflight_fetches.get(flight_key)
                        if bucket is not None:
                            try:
                                bucket.remove(flight)
                            except ValueError:
                                pass
                            if not bucket:
                                _inflight_fetches.pop(flight_key, None)
                    flight.event.set()
                break

            # Follower: wait cooperatively for the in-flight leader fetch.
            while not flight.event.wait(timeout=0.05):
                raise_if_stock_cancelled()
                if is_tool_cancellation_requested():
                    break
            raise_if_stock_cancelled()
            if not flight.event.is_set():
                break
            if flight.cancelled:
                continue
            df = flight.df.copy(deep=True) if flight.df is not None else None
            source = flight.source
            break

        if df is not None and not df.empty:
            fetched_latest_date = date.min
            if "date" in df.columns:
                from src.core.intraday_volume import normalize_daily_bar_dates, resolve_agent_tool_market
                from src.core.trading_calendar import (
                    build_market_phase_context,
                    get_market_now,
                    is_session_daily_bar_unclosed,
                    resolve_pattern_closed_through,
                )

                norm_dates = normalize_daily_bar_dates(df["date"])
                valid_dates = norm_dates.dropna()
                if not valid_dates.empty:
                    fetched_latest_date = valid_dates.iloc[-1].date() if len(valid_dates) == 1 else max(ts.date() for ts in valid_dates)
                mkt = resolve_agent_tool_market(stock_code, analysis_target=analysis_target)
                if mkt:
                    mkt_now = get_market_now(mkt)
                    if is_session_daily_bar_unclosed(mkt, market_now=mkt_now):
                        cal_cutoff = resolve_pattern_closed_through(
                            build_market_phase_context(market=mkt, current_time=mkt_now),
                            frozen_target=get_frozen_target_date(),
                        )
                        max_closed = mkt_now.date() - timedelta(days=1)
                        if cal_cutoff is not None and cal_cutoff < max_closed:
                            max_closed = cal_cutoff
                        unclosed_mask = norm_dates.notna() & (norm_dates.dt.date > max_closed)
                        if bool(unclosed_mask.any()):
                            attrs_backup = dict(getattr(df, "attrs", {}))
                            df = df.copy()
                            df.attrs = attrs_backup
                            existing_partial = (
                                df["is_partial_bar"].fillna(False).astype(bool)
                                if "is_partial_bar" in df.columns
                                else pd.Series(False, index=df.index)
                            )
                            df["is_partial_bar"] = existing_partial | unclosed_mask
                            if "volume_ratio" in df.columns:
                                vr_list = [
                                    None if is_unc else finite_volume_ratio(val)
                                    for val, is_unc in zip(df["volume_ratio"].tolist(), unclosed_mask.tolist())
                                ]
                                df["volume_ratio"] = pd.Series(vr_list, index=df.index, dtype=object)
            if minimum:
                fetched_latest_date = latest_valid_daily_date(df, days, end, contiguous)
            count = usable_daily_count(df, days, end, contiguous) if minimum else len(df)
            if not df.empty and (
                db_df is None
                or daily_history_rank(fetched_latest_date, count, minimum)
                >= daily_history_rank(db_latest_date, db_count, minimum)
            ):
                return df, source
    except CancelledError:
        raise
    except Exception as e:
        logger.warning("load_history_df(%s): DataFetcherManager failed: %s", stock_code, e)

    if db_df is not None and not db_df.empty:
        return db_df, ("db_cache" if db_latest_date >= end else "db_cache_stale")

    return None, "none"
