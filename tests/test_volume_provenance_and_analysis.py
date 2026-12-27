# -*- coding: utf-8 -*-
"""Offline tests for volume/OHLC provenance round-trip, refresh, legacy migration, and volume analysis."""
from __future__ import annotations

import math
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd
from sqlalchemy import inspect

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from data_provider.base import (
    BaseFetcher,
    OHLC_PROVENANCE_IMPUTED,
    OHLC_PROVENANCE_OBSERVED,
    VOLUME_PROVENANCE_MISSING,
    VOLUME_PROVENANCE_OBSERVED,
    effective_volume_series,
    extract_volume_missing_dates,
)
from data_provider.yfinance_fetcher import YfinanceFetcher
from src.agent.tools.analysis_tools import _handle_get_volume_analysis
from src.agent.tools.data_tools import _handle_get_daily_history
from src.services.history_loader import cached_daily_frame
from src.stock_analyzer import StockTrendAnalyzer
from src.storage import DatabaseManager, StockDaily


def _trading_dates(count: int, *, start: date = date(2025, 1, 2)) -> list[date]:
    """Generate deterministic weekday dates strictly in the past."""
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class _StubFetcher(BaseFetcher):
    """Minimal offline BaseFetcher for testing _clean_data and _calculate_indicators."""

    name = "StubFetcher"
    priority = 1

    def __init__(self, raw_df: pd.DataFrame, attrs: dict | None = None):
        self._raw_df = raw_df
        self._attrs = dict(attrs or {})

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        return self._raw_df.copy()

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        out = df.copy()
        out["code"] = stock_code
        out.attrs = dict(self._attrs)
        return out


def _make_standard_frame(
    n: int = 25,
    *,
    volumes: list[float | None] | None = None,
    base_volume: float = 1000.0,
    attrs: dict | None = None,
) -> pd.DataFrame:
    dates = _trading_dates(n)
    rows = []
    for idx, d in enumerate(dates):
        close = 100.0 + idx * 0.5
        vol = base_volume if volumes is None else volumes[idx]
        rows.append(
            {
                "date": d.isoformat(),
                "open": close - 0.3,
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
                "volume": vol,
                "amount": (vol * close) if (vol is not None and not pd.isna(vol)) else np.nan,
                "pct_chg": 0.5 if idx > 0 else 0.0,
            }
        )
    fetcher = _StubFetcher(pd.DataFrame(rows), attrs=attrs)
    return fetcher.get_daily_data("600519", start_date=dates[0].isoformat(), end_date=dates[-1].isoformat())


def _create_legacy_stock_daily_db(db_path: str, rows: list[tuple]) -> None:
    """Create a pre-migration stock_daily table without volume_provenance / ohlc_provenance."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE stock_daily (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code VARCHAR(10) NOT NULL,
                date DATE NOT NULL,
                open FLOAT,
                high FLOAT,
                low FLOAT,
                close FLOAT,
                volume FLOAT,
                amount FLOAT,
                pct_chg FLOAT,
                ma5 FLOAT,
                ma10 FLOAT,
                ma20 FLOAT,
                volume_ratio FLOAT,
                data_source VARCHAR(50),
                canonical_id VARCHAR(32),
                created_at DATETIME,
                updated_at DATETIME,
                CONSTRAINT uix_code_date UNIQUE (code, date)
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO stock_daily (
                code, date, open, high, low, close, volume, amount, pct_chg,
                ma5, ma10, ma20, volume_ratio, data_source, canonical_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


class _TempDbMixin:
    """Manage isolated temp SQLite DatabaseManager instances safely on Windows."""

    def _open_temp_db(self, db_name: str = "test.db") -> tuple[tempfile.TemporaryDirectory, str, DatabaseManager]:
        DatabaseManager.reset_instance()
        temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(temp_dir.name, db_name)
        db = DatabaseManager(db_url=f"sqlite:///{db_path}")
        return temp_dir, db_path, db

    def _close_temp_db(self, temp_dir: tempfile.TemporaryDirectory, db: DatabaseManager | None) -> None:
        engine = getattr(db, "_engine", None)
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                pass
        DatabaseManager.reset_instance()
        temp_dir.cleanup()


class TestBaseFetcherMissingVolumeCleaning(unittest.TestCase):
    """Verify BaseFetcher keeps valid OHLC rows when volume is missing and propagates provenance."""

    def test_close_gaps_survive_volume_cleaning_and_session_cutoff(self) -> None:
        from src.services.history_loader import closed_agent_bars

        dates = _trading_dates(5)
        raw = pd.DataFrame({
            "date": dates,
            "close": [10.0, np.nan, 12.0, 13.0, 14.0],
            "volume": [100.0, 110.0, np.nan, 0.0, 140.0],
        })
        raw.attrs["missing_close_dates"] = frozenset({dates[-1] + timedelta(days=1)})
        cleaned = _StubFetcher(raw)._clean_data(raw)
        with patch("src.core.trading_calendar.resolve_pattern_closed_through", return_value=dates[3]):
            closed = closed_agent_bars("600519", cleaned)

        self.assertEqual(closed.attrs["missing_close_dates"], {dates[1]})
        self.assertEqual(len(cleaned.attrs["missing_close_dates"]), 2)
        self.assertEqual(closed["close"].tolist(), [10.0, 12.0, 13.0])
        self.assertEqual(closed.attrs["volume_missing_dates"], {dates[2].isoformat()})
        self.assertIn(dates[3].isoformat(), closed.attrs["volume_observed_dates"])
        volumes = effective_volume_series(closed)
        self.assertTrue(pd.isna(volumes.iloc[1]))
        self.assertEqual(volumes.iloc[2], 0.0)

    def test_clean_data_keeps_valid_ohlc_row_when_only_volume_missing(self) -> None:
        volumes: list[float | None] = [1000.0] * 25
        missing_idx = 25 - 8  # 8 sessions ago
        volumes[missing_idx] = None

        df = _make_standard_frame(25, volumes=volumes)
        missing_date = _trading_dates(25)[missing_idx].isoformat()

        # Price row must be preserved
        self.assertEqual(len(df), 25)
        self.assertAlmostEqual(float(df.iloc[missing_idx]["close"]), 100.0 + missing_idx * 0.5)
        self.assertTrue(pd.isna(df.iloc[missing_idx]["volume"]))
        self.assertTrue(math.isfinite(float(df.iloc[missing_idx]["ma5"])))
        self.assertTrue(math.isfinite(float(df.iloc[missing_idx]["ma20"])))

        # Provenance attrs populated accurately
        self.assertEqual(df.attrs.get("volume_missing_dates"), frozenset({missing_date}))
        self.assertNotIn(missing_date, df.attrs.get("volume_observed_dates", frozenset()))
        self.assertEqual(len(df.attrs.get("volume_observed_dates", frozenset())), 24)
        self.assertEqual(len(df.attrs.get("ohlc_observed_dates", frozenset())), 25)

        # volume_ratio must be NaN on missing day and the 5 subsequent days whose prior window includes it
        for idx in range(missing_idx, missing_idx + 6):
            self.assertTrue(pd.isna(df.iloc[idx]["volume_ratio"]), f"Expected NaN volume_ratio at idx={idx}")
        # Recovers once prior 5 bars are all observed
        self.assertAlmostEqual(float(df.iloc[missing_idx + 6]["volume_ratio"]), 1.0)

    def test_clean_data_preserves_genuine_observed_zero_volume(self) -> None:
        volumes: list[float | None] = [1000.0] * 10
        volumes[3] = 0.0
        zero_date = _trading_dates(10)[3].isoformat()

        df = _make_standard_frame(10, volumes=volumes)

        self.assertEqual(len(df), 10)
        self.assertEqual(float(df.iloc[3]["volume"]), 0.0)
        self.assertNotIn("volume_missing_dates", df.attrs)
        self.assertIn(zero_date, df.attrs.get("volume_observed_dates", frozenset()))
        self.assertAlmostEqual(float(df.iloc[3]["volume_ratio"]), 0.0)
        # Day 4 prior window is [1000, 1000, 1000, 0] -> avg=750 -> ratio=1000/750=1.33
        self.assertAlmostEqual(float(df.iloc[4]["volume_ratio"]), 1.33)

    def test_row_zero_missing_volume_does_not_default_volume_ratio_to_one(self) -> None:
        volumes: list[float | None] = [None, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0]
        df = _make_standard_frame(7, volumes=volumes)

        self.assertTrue(pd.isna(df.iloc[0]["volume_ratio"]))
        # Day 1 prior window is [row0=NaN] -> NaN
        self.assertTrue(pd.isna(df.iloc[1]["volume_ratio"]))
        # Day 6 prior window is rows 1..5 (all valid) -> 1.0
        self.assertAlmostEqual(float(df.iloc[6]["volume_ratio"]), 1.0)

    def test_yfinance_zero_ambiguity_marks_missing_and_keeps_ohlc(self) -> None:
        dates = _trading_dates(25)
        missing_zero_idx = 25 - 8
        missing_nan_idx = 25 - 12
        vols = [1000.0] * 25
        vols[missing_zero_idx] = 0.0
        vols[missing_nan_idx] = float("nan")

        raw = pd.DataFrame(
            {
                "Open": [100.0 + i for i in range(25)],
                "High": [101.0 + i for i in range(25)],
                "Low": [99.0 + i for i in range(25)],
                "Close": [100.5 + i for i in range(25)],
                "Volume": vols,
            },
            index=pd.to_datetime([d.isoformat() for d in dates]),
        )
        raw.index.name = "Date"

        fetcher = YfinanceFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw):
            df = fetcher.get_daily_data(
                "AAPL",
                start_date=dates[0].isoformat(),
                end_date=dates[-1].isoformat(),
            )

        d_zero = dates[missing_zero_idx].isoformat()
        d_nan = dates[missing_nan_idx].isoformat()
        self.assertEqual(len(df), 25)
        self.assertEqual(df.attrs.get("volume_missing_dates"), frozenset({d_zero, d_nan}))
        self.assertEqual(df.attrs.get("amount_missing_dates"), frozenset({d_zero, d_nan}))
        self.assertNotIn(d_zero, df.attrs.get("volume_observed_dates", frozenset()))
        self.assertNotIn(d_nan, df.attrs.get("volume_observed_dates", frozenset()))
        self.assertEqual(len(df.attrs.get("volume_observed_dates", frozenset())), 23)
        self.assertTrue(pd.isna(df.iloc[missing_zero_idx]["volume_ratio"]))
        self.assertTrue(pd.isna(df.iloc[missing_nan_idx]["volume_ratio"]))


class TestSqliteProvenanceRoundTripRefreshAndLegacy(unittest.TestCase, _TempDbMixin):
    """Verify SQLite persistence, cached_daily_frame restoration, refresh rules, and legacy migration."""

    def test_round_trip_missing_volume_genuine_zero_and_ohlc_provenance(self) -> None:
        temp_dir, _db_path, db = self._open_temp_db("roundtrip.db")
        try:
            dates = _trading_dates(5)
            d0, d1, d2, d3, d4 = [d.isoformat() for d in dates]
            raw = pd.DataFrame(
                [
                    {"date": d0, "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5, "volume": 1000.0, "amount": 10500.0, "pct_chg": 0.0},
                    {"date": d1, "open": 10.5, "high": 11.5, "low": 10.0, "close": 11.0, "volume": 0.0, "amount": 0.0, "pct_chg": 4.76},
                    {"date": d2, "open": 11.0, "high": 12.0, "low": 10.5, "close": 11.5, "volume": np.nan, "amount": np.nan, "pct_chg": 4.55},
                    {"date": d3, "open": 11.5, "high": 12.5, "low": 11.0, "close": 12.0, "volume": 0.0, "amount": 0.0, "pct_chg": 4.35},
                    {"date": d4, "open": 12.0, "high": 12.0, "low": 12.0, "close": 12.0, "volume": 1500.0, "amount": 18000.0, "pct_chg": 0.0},
                ]
            )
            fetcher = _StubFetcher(
                raw,
                attrs={
                    "volume_missing_dates": frozenset({d3}),
                    "amount_missing_dates": frozenset({d3}),
                    "ohlc_imputed_dates": frozenset({d4}),
                },
            )
            fresh_df = fetcher.get_daily_data("600519", start_date=d0, end_date=d4)
            db.save_daily_data(fresh_df, "600519", "StubFetcher")

            bars = db.get_data_range("600519", dates[0], dates[-1])
            by_date = {b.date.isoformat(): b for b in bars}

            # d0: observed positive volume, observed OHLC
            self.assertEqual(by_date[d0].volume, 1000.0)
            self.assertEqual(by_date[d0].volume_provenance, VOLUME_PROVENANCE_OBSERVED)
            self.assertEqual(by_date[d0].ohlc_provenance, OHLC_PROVENANCE_OBSERVED)
            # d1: genuine observed zero volume, observed OHLC
            self.assertEqual(by_date[d1].volume, 0.0)
            self.assertEqual(by_date[d1].volume_provenance, VOLUME_PROVENANCE_OBSERVED)
            self.assertEqual(by_date[d1].ohlc_provenance, OHLC_PROVENANCE_OBSERVED)
            # d2: NaN volume -> missing, price kept
            self.assertIsNone(by_date[d2].volume)
            self.assertEqual(by_date[d2].close, 11.5)
            self.assertEqual(by_date[d2].volume_provenance, VOLUME_PROVENANCE_MISSING)
            self.assertEqual(by_date[d2].ohlc_provenance, OHLC_PROVENANCE_OBSERVED)
            # d3: yfinance-style ambiguous 0 in volume_missing_dates -> stored as NULL + missing
            self.assertIsNone(by_date[d3].volume)
            self.assertIsNone(by_date[d3].amount)
            self.assertEqual(by_date[d3].volume_provenance, VOLUME_PROVENANCE_MISSING)
            self.assertEqual(by_date[d3].ohlc_provenance, OHLC_PROVENANCE_OBSERVED)
            # d4: imputed OHLC, observed volume
            self.assertEqual(by_date[d4].volume, 1500.0)
            self.assertEqual(by_date[d4].volume_provenance, VOLUME_PROVENANCE_OBSERVED)
            self.assertEqual(by_date[d4].ohlc_provenance, OHLC_PROVENANCE_IMPUTED)

            # Cached frame restores provenance onto attrs without adding extra columns
            frame = cached_daily_frame(bars)
            self.assertNotIn("volume_provenance", frame.columns)
            self.assertNotIn("ohlc_provenance", frame.columns)
            self.assertEqual(frame.attrs.get("volume_missing_dates"), frozenset({d2, d3}))
            self.assertEqual(frame.attrs.get("volume_observed_dates"), frozenset({d0, d1, d4}))
            self.assertEqual(frame.attrs.get("ohlc_imputed_dates"), frozenset({d4}))
            self.assertEqual(frame.attrs.get("ohlc_observed_dates"), frozenset({d0, d1, d2, d3}))
            self.assertNotIn("ohlc_synthesized", frame.attrs)

            eff = effective_volume_series(frame)
            self.assertEqual(eff.iloc[0], 1000.0)
            self.assertEqual(eff.iloc[1], 0.0)
            self.assertTrue(pd.isna(eff.iloc[2]))
            self.assertTrue(pd.isna(eff.iloc[3]))
            self.assertEqual(eff.iloc[4], 1500.0)

            # All-imputed frame restores ohlc_synthesized=True
            synth_df = _make_standard_frame(3, attrs={"ohlc_synthesized": True})
            db.save_daily_data(synth_df, "000001", "EfinanceFetcher")
            synth_bars = db.get_data_range("000001", dates[0], dates[2])
            synth_frame = cached_daily_frame(synth_bars)
            self.assertTrue(synth_frame.attrs.get("ohlc_synthesized"))
            self.assertEqual(
                synth_frame.attrs.get("ohlc_imputed_dates"),
                frozenset({d0, d1, d2}),
            )
        finally:
            self._close_temp_db(temp_dir, db)

    def test_refresh_transitions_and_unknown_provenance_stays_unknown(self) -> None:
        temp_dir, _db_path, db = self._open_temp_db("refresh.db")
        try:
            d0 = date(2025, 2, 3)
            d0_str = d0.isoformat()

            # 1) Initial write: missing volume + imputed OHLC
            df_missing_imputed = pd.DataFrame(
                [{"date": d0_str, "open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "volume": np.nan, "amount": np.nan, "pct_chg": 0.0}]
            )
            df_missing_imputed.attrs["ohlc_synthesized"] = True
            db.save_daily_data(df_missing_imputed, "600519", "EfinanceFetcher")
            row = db.get_data_range("600519", d0, d0)[0]
            self.assertIsNone(row.volume)
            self.assertEqual(row.volume_provenance, VOLUME_PROVENANCE_MISSING)
            self.assertEqual(row.ohlc_provenance, OHLC_PROVENANCE_IMPUTED)

            # 2) Refresh with genuine observed zero + observed OHLC
            df_observed_zero = pd.DataFrame(
                [{"date": d0_str, "open": 49.5, "high": 50.5, "low": 49.0, "close": 50.0, "volume": 0.0, "amount": 0.0, "pct_chg": 0.0}]
            )
            df_observed_zero.attrs["volume_observed_dates"] = frozenset({d0_str})
            df_observed_zero.attrs["ohlc_observed_dates"] = frozenset({d0_str})
            db.save_daily_data(df_observed_zero, "600519", "AlphaVantageFetcher")
            row = db.get_data_range("600519", d0, d0)[0]
            self.assertEqual(row.volume, 0.0)
            self.assertEqual(row.volume_provenance, VOLUME_PROVENANCE_OBSERVED)
            self.assertEqual(row.ohlc_provenance, OHLC_PROVENANCE_OBSERVED)

            # 3) Refresh with known missing (yfinance ambiguous zero) + imputed OHLC
            df_yf_missing = pd.DataFrame(
                [{"date": d0_str, "open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "volume": 0.0, "amount": 0.0, "pct_chg": 0.0}]
            )
            df_yf_missing.attrs["volume_missing_dates"] = frozenset({d0_str})
            df_yf_missing.attrs["ohlc_imputed_dates"] = frozenset({d0_str})
            db.save_daily_data(df_yf_missing, "600519", "YfinanceFetcher")
            row = db.get_data_range("600519", d0, d0)[0]
            self.assertIsNone(row.volume)
            self.assertEqual(row.volume_provenance, VOLUME_PROVENANCE_MISSING)
            self.assertEqual(row.ohlc_provenance, OHLC_PROVENANCE_IMPUTED)

            # 4) Refresh with UNKNOWN provenance (plain DataFrame, no attrs/cols) -> clears stale provenance to NULL
            df_unknown = pd.DataFrame(
                [{"date": d0_str, "open": 49.8, "high": 50.8, "low": 49.2, "close": 50.2, "volume": 1200.0, "amount": 60240.0, "pct_chg": 0.4}]
            )
            db.save_daily_data(df_unknown, "600519", "ExternalImport")
            row = db.get_data_range("600519", d0, d0)[0]
            self.assertEqual(row.volume, 1200.0)
            self.assertIsNone(row.volume_provenance)
            self.assertIsNone(row.ohlc_provenance)

            # 5) Refresh with UNKNOWN provenance and volume=0.0 -> keeps 0.0 with NULL provenance (neither missing nor observed)
            df_unknown_zero = pd.DataFrame(
                [{"date": d0_str, "open": 49.8, "high": 50.8, "low": 49.2, "close": 50.2, "volume": 0.0, "amount": 0.0, "pct_chg": 0.0}]
            )
            db.save_daily_data(df_unknown_zero, "600519", "ExternalImport")
            row = db.get_data_range("600519", d0, d0)[0]
            self.assertEqual(row.volume, 0.0)
            self.assertIsNone(row.volume_provenance)
            self.assertIsNone(row.ohlc_provenance)
        finally:
            self._close_temp_db(temp_dir, db)

    def test_legacy_migration_adds_nullable_columns_without_inferring_zero_or_rewriting_rows(self) -> None:
        DatabaseManager.reset_instance()
        temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(temp_dir.name, "legacy.db")
        db = None
        try:
            dates = _trading_dates(4)
            ts = "2025-01-10 16:00:00"
            legacy_rows = [
                ("AAPL", dates[0].isoformat(), 100.0, 101.0, 99.0, 100.5, 0.0, 0.0, 0.0, 100.5, 100.5, 100.5, 1.0, "YfinanceFetcher", "AAPL", ts, ts),
                ("AAPL", dates[1].isoformat(), 100.5, 101.5, 99.5, 101.0, 0.0, 0.0, 0.5, 100.75, 100.75, 100.75, None, "AkshareFetcher", "AAPL", ts, ts),
                ("AAPL", dates[2].isoformat(), 101.0, 102.0, 100.0, 101.5, 1000.0, 101500.0, 0.5, 101.0, 101.0, 101.0, None, "AkshareFetcher", "AAPL", ts, ts),
                ("AAPL", dates[3].isoformat(), 101.5, 102.5, 100.5, 102.0, None, None, 0.49, 101.25, 101.25, 101.25, None, "AkshareFetcher", "AAPL", ts, ts),
            ]
            _create_legacy_stock_daily_db(db_path, legacy_rows)

            db = DatabaseManager(db_url=f"sqlite:///{db_path}")

            # Migration added nullable columns
            cols = {c["name"]: c for c in inspect(db._engine).get_columns(StockDaily.__tablename__)}
            self.assertIn("volume_provenance", cols)
            self.assertIn("ohlc_provenance", cols)
            self.assertTrue(cols["volume_provenance"]["nullable"])
            self.assertTrue(cols["ohlc_provenance"]["nullable"])

            # Raw SQLite rows must NOT have been rewritten or backfilled
            with closing(sqlite3.connect(db_path)) as conn:
                raw_rows = conn.execute(
                    "SELECT date, volume, volume_provenance, ohlc_provenance, updated_at "
                    "FROM stock_daily WHERE code='AAPL' ORDER BY date"
                ).fetchall()
            self.assertEqual(
                raw_rows,
                [
                    (dates[0].isoformat(), 0.0, None, None, ts),
                    (dates[1].isoformat(), 0.0, None, None, ts),
                    (dates[2].isoformat(), 1000.0, None, None, ts),
                    (dates[3].isoformat(), None, None, None, ts),
                ],
            )

            # Cached read does NOT infer legacy zero (even from YfinanceFetcher) as missing,
            # while legacy NULL volume IS treated as missing.
            bars = db.get_data_range("AAPL", dates[0], dates[-1])
            frame = cached_daily_frame(bars)
            self.assertEqual(frame.attrs.get("volume_missing_dates"), frozenset({dates[3].isoformat()}))
            self.assertNotIn("volume_observed_dates", frame.attrs)
            self.assertNotIn("ohlc_imputed_dates", frame.attrs)
            self.assertNotIn("ohlc_observed_dates", frame.attrs)

            eff = effective_volume_series(frame)
            self.assertEqual(eff.iloc[0], 0.0)
            self.assertEqual(eff.iloc[1], 0.0)
            self.assertEqual(eff.iloc[2], 1000.0)
            self.assertTrue(pd.isna(eff.iloc[3]))
        finally:
            self._close_temp_db(temp_dir, db)

    def test_get_analysis_context_skips_volume_change_ratio_when_today_volume_missing(self) -> None:
        temp_dir, _db_path, db = self._open_temp_db("ctx.db")
        try:
            df = _make_standard_frame(2, volumes=[1000.0, None])
            db.save_daily_data(df, "600519", "StubFetcher")

            ctx = db.get_analysis_context("600519")
            self.assertIsNotNone(ctx)
            self.assertIsNone(ctx["today"]["volume"])
            self.assertEqual(ctx["yesterday"]["volume"], 1000.0)
            self.assertNotIn("volume_change_ratio", ctx)
            self.assertIn("price_change_ratio", ctx)
        finally:
            self._close_temp_db(temp_dir, db)


class TestVolumeAnalysisFreshAndDbPaths(unittest.TestCase, _TempDbMixin):
    """Verify get_volume_analysis and StockTrendAnalyzer across fresh and SQLite DB paths."""

    def _run_fresh_and_db_volume_analysis(
        self,
        fresh_df: pd.DataFrame,
        *,
        code: str = "600519",
        source: str = "StubFetcher",
        days: int = 30,
    ) -> tuple[dict, dict, pd.DataFrame]:
        with patch("src.services.history_loader.load_history_df", return_value=(fresh_df.copy(), source)):
            fresh_res = _handle_get_volume_analysis(code, days=days)

        temp_dir, _db_path, db = self._open_temp_db(f"va_{code}.db")
        try:
            db.save_daily_data(fresh_df, code, source)
            dates = _trading_dates(len(fresh_df))
            bars = db.get_data_range(code, dates[0] - timedelta(days=5), dates[-1] + timedelta(days=5))
            db_df = cached_daily_frame(bars)
            with patch("src.services.history_loader.load_history_df", return_value=(db_df, "db_cache")):
                db_res = _handle_get_volume_analysis(code, days=days)
            return fresh_res, db_res, db_df
        finally:
            self._close_temp_db(temp_dir, db)

    def test_only_volume_missing_8_sessions_ago_fresh_and_db_no_substitute_older_day(self) -> None:
        # Older sessions (indices 0..4, outside last 20) have huge volume 9_000_000 as canary
        # to guarantee no older day is substituted into the 20d window.
        volumes: list[float | None] = [9_000_000.0] * 5 + [1000.0] * 20
        volumes[25 - 8] = None  # Only volume missing 8 sessions ago

        fresh_df = _make_standard_frame(25, volumes=volumes)
        fresh_res, db_res, db_df = self._run_fresh_and_db_volume_analysis(fresh_df)

        for label, res in (("fresh", fresh_res), ("db", db_res)):
            self.assertNotIn("error", res, label)
            self.assertEqual(res["period_days"], 25, label)
            self.assertEqual(res["latest_volume"], 1000.0, label)
            # Last 5 completed sessions are complete -> 5d avg & ratio remain available
            self.assertEqual(res["avg_volume_5d"], 1000.0, label)
            self.assertEqual(res["volume_ratio_vs_5d"], 1.0, label)
            # Missing volume within last 20 completed sessions -> 20d avg & dependent ratios unavailable
            self.assertIsNone(res["avg_volume_20d"], label)
            self.assertIsNone(res["volume_ratio_vs_20d"], label)
            self.assertIsNone(res["high_volume_days"], label)
            # Prior 5d window [-10:-5] contains session -8 -> trend unavailable
            self.assertEqual(res["volume_trend"], "数据不足", label)
            self.assertIsNone(res["volume_trend_pct"], label)

        # Price kept in trend analyzer and prior-5d ratio still valid since gap was 8 sessions ago
        trend_fresh = StockTrendAnalyzer().analyze(fresh_df, "600519")
        trend_db = StockTrendAnalyzer().analyze(db_df, "600519")
        self.assertAlmostEqual(trend_fresh.volume_ratio_5d, 1.0)
        self.assertAlmostEqual(trend_db.volume_ratio_5d, 1.0)
        self.assertAlmostEqual(trend_fresh.ma20, trend_db.ma20)

    def test_missing_volume_21_sessions_ago_does_not_invalidate_20d_average(self) -> None:
        volumes: list[float | None] = [1000.0] * 25
        volumes[4] = None  # 21 sessions ago (outside last 20 completed sessions)

        fresh_df = _make_standard_frame(25, volumes=volumes)
        fresh_res, db_res, _ = self._run_fresh_and_db_volume_analysis(fresh_df)

        for label, res in (("fresh", fresh_res), ("db", db_res)):
            self.assertEqual(res["avg_volume_20d"], 1000.0, label)
            self.assertEqual(res["volume_ratio_vs_20d"], 1.0, label)
            self.assertEqual(res["high_volume_days"], 0, label)

    def test_genuine_observed_zero_counts_in_20d_and_5d_averages_fresh_and_db(self) -> None:
        # Case A: genuine observed zero 8 sessions ago -> 20d avg = (19*1000 + 0) / 20 = 950.0
        volumes_20: list[float | None] = [1000.0] * 25
        volumes_20[25 - 8] = 0.0
        fresh_df = _make_standard_frame(25, volumes=volumes_20)
        fresh_res, db_res, _ = self._run_fresh_and_db_volume_analysis(fresh_df)

        for label, res in (("fresh", fresh_res), ("db", db_res)):
            self.assertEqual(res["avg_volume_20d"], 950.0, label)
            self.assertEqual(res["volume_ratio_vs_20d"], round(1000.0 / 950.0, 2), label)
            self.assertEqual(res["high_volume_days"], 0, label)
            self.assertEqual(res["avg_volume_5d"], 1000.0, label)

        # Case B: genuine observed zero 2 sessions ago -> 5d avg = (4*1000 + 0) / 5 = 800.0
        volumes_5: list[float | None] = [1000.0] * 25
        volumes_5[25 - 2] = 0.0
        fresh_df_5 = _make_standard_frame(25, volumes=volumes_5)
        fresh_res_5, db_res_5, _ = self._run_fresh_and_db_volume_analysis(fresh_df_5)

        for label, res in (("fresh", fresh_res_5), ("db", db_res_5)):
            self.assertEqual(res["avg_volume_5d"], 800.0, label)
            self.assertEqual(res["volume_ratio_vs_5d"], 1.25, label)
            self.assertEqual(res["avg_volume_20d"], 950.0, label)

    def test_yfinance_sdk_zero_ambiguity_known_gap_fresh_and_db_and_history_export(self) -> None:
        dates = _trading_dates(25)
        gap_idx = 25 - 8
        gap_date = dates[gap_idx].isoformat()
        vols = [9_000_000.0] * 5 + [1000.0] * 20
        vols[gap_idx] = 0.0  # yfinance SDK zero-filled missing volume

        raw = pd.DataFrame(
            {
                "Open": [100.0 + i for i in range(25)],
                "High": [101.0 + i for i in range(25)],
                "Low": [99.0 + i for i in range(25)],
                "Close": [100.5 + i for i in range(25)],
                "Volume": vols,
            },
            index=pd.to_datetime([d.isoformat() for d in dates]),
        )
        raw.index.name = "Date"

        fetcher = YfinanceFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw):
            fresh_df = fetcher.get_daily_data(
                "AAPL",
                start_date=dates[0].isoformat(),
                end_date=dates[-1].isoformat(),
            )

        self.assertEqual(extract_volume_missing_dates(fresh_df), frozenset({gap_date}))

        fresh_res, db_res, db_df = self._run_fresh_and_db_volume_analysis(
            fresh_df,
            code="AAPL",
            source="YfinanceFetcher",
        )
        for label, res in (("fresh", fresh_res), ("db", db_res)):
            self.assertEqual(res["period_days"], 25, label)
            self.assertEqual(res["avg_volume_5d"], 1000.0, label)
            self.assertEqual(res["volume_ratio_vs_5d"], 1.0, label)
            self.assertIsNone(res["avg_volume_20d"], label)
            self.assertIsNone(res["volume_ratio_vs_20d"], label)
            self.assertIsNone(res["high_volume_days"], label)

        # get_daily_history exports volume=None for the yfinance ambiguous-zero row on both fresh and DB paths
        with patch("src.services.history_loader.load_history_df", return_value=(fresh_df.copy(), "YfinanceFetcher")), patch(
            "src.agent.tools.data_tools._get_db"
        ) as mock_get_db:
            mock_get_db.return_value.save_daily_data.return_value = 0
            fresh_hist = _handle_get_daily_history("AAPL", days=25)
        with patch("src.services.history_loader.load_history_df", return_value=(db_df, "db_cache")):
            db_hist = _handle_get_daily_history("AAPL", days=25)

        self.assertIsNone(fresh_hist["data"][gap_idx]["volume"])
        self.assertIsNone(db_hist["data"][gap_idx]["volume"])
        self.assertAlmostEqual(fresh_hist["data"][gap_idx]["close"], 100.5 + gap_idx)
        self.assertAlmostEqual(db_hist["data"][gap_idx]["close"], 100.5 + gap_idx)

    def test_legacy_zero_counts_and_legacy_null_is_missing_in_volume_analysis(self) -> None:
        DatabaseManager.reset_instance()
        temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(temp_dir.name, "legacy_va.db")
        db = None
        try:
            dates = _trading_dates(25)
            ts = "2025-02-20 16:00:00"
            rows_zero = []
            rows_null = []
            for idx, d in enumerate(dates):
                c = 100.0 + idx * 0.5
                v_zero = 0.0 if idx == 25 - 8 else 1000.0
                v_null = None if idx == 25 - 8 else 1000.0
                rows_zero.append(
                    ("AAPL", d.isoformat(), c - 0.3, c + 0.5, c - 0.5, c, v_zero, v_zero * c, 0.5, c, c, c, 1.0, "YfinanceFetcher", "AAPL", ts, ts)
                )
                rows_null.append(
                    ("MSFT", d.isoformat(), c - 0.3, c + 0.5, c - 0.5, c, v_null, None if v_null is None else v_null * c, 0.5, c, c, c, 1.0, "YfinanceFetcher", "MSFT", ts, ts)
                )
            _create_legacy_stock_daily_db(db_path, rows_zero + rows_null)
            db = DatabaseManager(db_url=f"sqlite:///{db_path}")

            aapl_df = cached_daily_frame(db.get_data_range("AAPL", dates[0], dates[-1]))
            msft_df = cached_daily_frame(db.get_data_range("MSFT", dates[0], dates[-1]))

            with patch("src.services.history_loader.load_history_df", return_value=(aapl_df, "db_cache")):
                aapl_res = _handle_get_volume_analysis("AAPL", days=30)
            with patch("src.services.history_loader.load_history_df", return_value=(msft_df, "db_cache")):
                msft_res = _handle_get_volume_analysis("MSFT", days=30)

            # Legacy 0.0 is NOT inferred as missing -> counts in 20d avg
            self.assertEqual(aapl_res["avg_volume_20d"], 950.0)
            self.assertEqual(aapl_res["volume_ratio_vs_20d"], round(1000.0 / 950.0, 2))
            self.assertEqual(aapl_res["high_volume_days"], 0)

            # Legacy NULL IS missing -> makes 20d avg & dependent ratios unavailable
            self.assertIsNone(msft_res["avg_volume_20d"])
            self.assertIsNone(msft_res["volume_ratio_vs_20d"])
            self.assertIsNone(msft_res["high_volume_days"])
        finally:
            self._close_temp_db(temp_dir, db)

    def test_short_window_under_20_preserves_existing_fallback_when_volumes_valid(self) -> None:
        # Keep existing short-window (< 20 sessions) fallback untouched (do not duplicate PR 2919)
        valid_short_df = _make_standard_frame(12, volumes=[1000.0] * 12)
        fresh_res, db_res, _ = self._run_fresh_and_db_volume_analysis(valid_short_df)
        for label, res in (("fresh", fresh_res), ("db", db_res)):
            self.assertEqual(res["period_days"], 12, label)
            self.assertEqual(res["avg_volume_20d"], 1000.0, label)
            self.assertEqual(res["volume_ratio_vs_20d"], 1.0, label)

        # Known missing volume within those 12 completed sessions still invalidates 20d avg & dependent ratios
        gap_short_vols: list[float | None] = [1000.0] * 12
        gap_short_vols[1] = None  # 11 sessions ago (within last 20 completed sessions)
        gap_short_df = _make_standard_frame(12, volumes=gap_short_vols)
        fresh_gap, db_gap, _ = self._run_fresh_and_db_volume_analysis(gap_short_df)
        for label, res in (("fresh", fresh_gap), ("db", db_gap)):
            self.assertEqual(res["avg_volume_5d"], 1000.0, label)
            self.assertIsNone(res["avg_volume_20d"], label)
            self.assertIsNone(res["volume_ratio_vs_20d"], label)
            self.assertIsNone(res["high_volume_days"], label)

    def test_trend_analyzer_missing_volume_in_prior_5d_returns_unavailable(self) -> None:
        volumes: list[float | None] = [1000.0] * 25
        volumes[25 - 3] = None  # within prior 5 completed bars
        df = _make_standard_frame(25, volumes=volumes)
        result = StockTrendAnalyzer().analyze(df, "600519")
        self.assertIsNone(result.volume_ratio_5d)
        self.assertEqual(result.volume_trend, "量比暂无数据")


if __name__ == "__main__":
    unittest.main()
