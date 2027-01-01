# -*- coding: utf-8 -*-
"""Integration regressions for the 20-day volume baseline on short display windows.

These run the real BaseFetcher normalization, SQLite write/read, cached frame and
get_volume_analysis tool paths. Only the external market source is a stub.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd

from data_provider.base import BaseFetcher, DataFetcherManager
from src.agent.tools.analysis_tools import _handle_get_volume_analysis
from src.config import Config
from src.services.history_loader import (
    reset_frozen_target_date,
    set_frozen_target_date,
)
from src.storage import DatabaseManager


def _trading_dates(count: int, start: date = date(2025, 1, 2)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _base_volumes(count: int) -> list[float]:
    """60-day fixture: first 40 at 1000, next 15 at 775, last 5 at 100."""
    assert count == 60
    return [1000.0] * 40 + [775.0] * 15 + [100.0] * 5


class _SourceFetcher(BaseFetcher):
    """External market source stub; normalization/cleaning run through BaseFetcher."""

    name = "AkshareFetcher"
    priority = 1

    def __init__(self, raw: pd.DataFrame, attrs: dict | None = None):
        self._raw = raw
        self._attrs = dict(attrs or {})

    def _fetch_raw_data(self, stock_code, start_date, end_date):
        return self._raw.copy()

    def _normalize_data(self, df, stock_code):
        out = df.copy()
        out["code"] = stock_code
        out.attrs = dict(self._attrs)
        return out


def _raw_frame(
    dates: list[date],
    volumes: list[float | None],
    *,
    partial_last: bool = False,
) -> pd.DataFrame:
    rows = []
    for idx, (day, volume) in enumerate(zip(dates, volumes)):
        close = 100.0 + idx * 0.1
        amount = float(volume) * close if volume is not None and not pd.isna(volume) else None
        rows.append(
            {
                "date": day.isoformat(),
                "open": close - 1.0,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": volume,
                "amount": amount,
                "pct_chg": 0.1,
            }
        )
    raw = pd.DataFrame(rows)
    if partial_last:
        raw.loc[raw.index[-1], "is_partial_bar"] = True
    return raw


class _TempDatabase:
    def __enter__(self):
        self._temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._temp.name, "volume-baseline.db")
        DatabaseManager.reset_instance()
        self.db = DatabaseManager(db_url=f"sqlite:///{self.path}")
        return self.db

    def __exit__(self, exc_type, exc, tb):
        engine = getattr(self.db, "_engine", None)
        if engine is not None:
            engine.dispose()
        DatabaseManager.reset_instance()
        Config.reset_instance()
        self._temp.cleanup()


def _run_fresh_and_db(
    *,
    days: int,
    volumes: list[float | None],
    partial_last: bool = False,
    attrs: dict | None = None,
    cache_min_records: int | None = None,
) -> tuple[dict, dict]:
    dates = _trading_dates(len(volumes))
    raw = _raw_frame(dates, volumes, partial_last=partial_last)
    fetcher = _SourceFetcher(raw, attrs=attrs)
    manager = DataFetcherManager([fetcher])
    token = set_frozen_target_date(dates[-1])
    try:
        with _TempDatabase() as db:
            with (
                patch("src.storage.get_db", return_value=db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=manager),
            ):
                fresh = _handle_get_volume_analysis("600519", days=days)

            fresh_df, source = manager.get_daily_data(
                "600519",
                end_date=dates[-1].isoformat(),
                days=max(days + 20, 60),
            )
            saved = db.save_daily_data(fresh_df, "600519", source)
            assert saved > 0

            cache_patch = patch("src.services.history_loader._CACHE_MIN_RECORDS", cache_min_records)
            with (
                patch("src.storage.get_db", return_value=db),
                patch(
                    "src.services.history_loader._get_fetcher_manager",
                    side_effect=AssertionError("cached path unexpectedly fell back to network"),
                ),
                cache_patch if cache_min_records is not None else _null_context(),
            ):
                cached = _handle_get_volume_analysis("600519", days=days)
        return fresh, cached
    finally:
        reset_frozen_target_date(token)


class _null_context:
    def __enter__(self):
        return None

    def __exit__(self, *args):
        return False


def _without_source(result: dict) -> dict:
    return {key: value for key, value in result.items() if key != "source"}


def test_display_window_lengths_use_full_twenty_day_baseline_fresh_and_db():
    volumes = _base_volumes(60)
    for days in (5, 10, 20, 30, 60):
        fresh, cached = _run_fresh_and_db(days=days, volumes=volumes)
        assert fresh["source"] == "AkshareFetcher", days
        assert cached["source"] == "db_cache", days
        # Independent oracle: (15 * 775 + 5 * 100) / 20 = 606.25 -> displayed 606.
        assert fresh["avg_volume_20d"] == 606.0, days
        assert fresh["volume_ratio_vs_20d"] == 0.16, days
        assert fresh["period_days"] == days, days
        assert _without_source(fresh) == _without_source(cached), days
        json.dumps(fresh, allow_nan=False)
        json.dumps(cached, allow_nan=False)


def test_full_pool_missing_volume_and_true_zero_contract_fresh_and_db():
    base = _base_volumes(60)

    # Known missing 15 sessions ago: outside days=5 display, inside the full 20-session baseline.
    missing = list(base)
    missing[45] = None
    fresh, cached = _run_fresh_and_db(days=5, volumes=missing)
    for result in (fresh, cached):
        assert result["avg_volume_5d"] == 100.0
        assert result["volume_ratio_vs_5d"] == 1.0
        assert result["avg_volume_20d"] is None
        assert result["volume_ratio_vs_20d"] is None
        assert result["high_volume_days"] is None
        json.dumps(result, allow_nan=False)
    assert _without_source(fresh) == _without_source(cached)

    # Multiple known missing observations inside the 20-session baseline.
    multiple = list(base)
    multiple[45] = None
    multiple[47] = None
    fresh, cached = _run_fresh_and_db(days=10, volumes=multiple)
    for result in (fresh, cached):
        assert result["avg_volume_20d"] is None
        assert result["volume_ratio_vs_20d"] is None
        assert result["high_volume_days"] is None
    assert _without_source(fresh) == _without_source(cached)

    # A reported zero carrying a known missing-provenance marker is still not a real observation.
    marked_zero = list(base)
    marked_zero[45] = 0.0
    gap_date = _trading_dates(60)[45].isoformat()
    fresh, cached = _run_fresh_and_db(
        days=5,
        volumes=marked_zero,
        attrs={"volume_missing_dates": frozenset({gap_date})},
    )
    for result in (fresh, cached):
        assert result["avg_volume_20d"] is None
        assert result["volume_ratio_vs_20d"] is None
        assert result["high_volume_days"] is None
    assert _without_source(fresh) == _without_source(cached)

    # Genuine zero 15 sessions ago is a valid observation and participates in the full baseline.
    zero = list(base)
    zero[45] = 0.0
    fresh, cached = _run_fresh_and_db(days=5, volumes=zero)
    for result in (fresh, cached):
        # Oracle: (14 * 775 + 0 + 5 * 100) / 20 = 567.5 -> displayed 568.
        assert result["avg_volume_20d"] == 568.0
        assert result["volume_ratio_vs_20d"] == 0.18
        assert result["high_volume_days"] == 0
    assert _without_source(fresh) == _without_source(cached)

    # All-zero last 20 sessions: averages exist, ratio denominators zero => unavailable ratios,
    # and the result remains strictly JSON-serializable (no NaN/Infinity).
    all_zero = [1000.0] * 40 + [0.0] * 20
    fresh, cached = _run_fresh_and_db(days=5, volumes=all_zero)
    for result in (fresh, cached):
        assert result["avg_volume_20d"] == 0.0
        assert result["avg_volume_5d"] == 0.0
        assert result["volume_ratio_vs_20d"] is None
        assert result["volume_ratio_vs_5d"] is None
        assert result["high_volume_days"] == 0
        json.dumps(result, allow_nan=False)
    assert _without_source(fresh) == _without_source(cached)

    # A missing value 30 sessions ago is outside the last 20 and must not invalidate the baseline.
    older_missing = list(base)
    older_missing[30] = None
    fresh, cached = _run_fresh_and_db(days=5, volumes=older_missing)
    for result in (fresh, cached):
        assert result["avg_volume_20d"] == 606.0
        assert result["volume_ratio_vs_20d"] == 0.16
    assert _without_source(fresh) == _without_source(cached)


def test_short_history_fallback_and_unclosed_current_bar():
    short_valid = [1000.0] * 12
    for days in (5, 10, 20, 30, 60):
        fresh, cached = _run_fresh_and_db(
            days=days,
            volumes=short_valid,
            cache_min_records=5,  # allow the real DB cache lookup for a <30-record fixture
        )
        assert fresh["avg_volume_20d"] == 1000.0, days
        assert fresh["volume_ratio_vs_20d"] == 1.0, days
        assert _without_source(fresh) == _without_source(cached), days

    # Missing inside the displayed completed sessions invalidates the short-history baseline.
    short_gap = list(short_valid)
    short_gap[7] = None
    fresh, cached = _run_fresh_and_db(
        days=5, volumes=short_gap, cache_min_records=5,
    )
    for result in (fresh, cached):
        assert result["avg_volume_20d"] is None
        assert result["volume_ratio_vs_20d"] is None
        assert result["high_volume_days"] is None
    assert _without_source(fresh) == _without_source(cached)

    # An explicitly unclosed current-session row is excluded from the completed-session baseline.
    completed = _base_volumes(60)
    raw_with_partial = _raw_frame(_trading_dates(61), completed + [999_999.0], partial_last=True)
    fetcher = _SourceFetcher(raw_with_partial)
    manager = DataFetcherManager([fetcher])
    token = set_frozen_target_date(_trading_dates(61)[-1])
    try:
        with (
            _TempDatabase() as db,
            patch("src.storage.get_db", return_value=db),
            patch("src.services.history_loader._get_fetcher_manager", return_value=manager),
        ):
            fresh = _handle_get_volume_analysis("600519", days=5)
    finally:
        reset_frozen_target_date(token)
    assert fresh["avg_volume_20d"] == 606.0
    assert fresh["latest_volume"] == 100.0
    assert fresh["avg_volume_5d"] == 100.0
    json.dumps(fresh, allow_nan=False)
