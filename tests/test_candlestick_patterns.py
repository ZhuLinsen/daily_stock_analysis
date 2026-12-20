# -*- coding: utf-8 -*-
"""Comprehensive offline unit tests for pure deterministic candlestick pattern engine (Issue #2783)."""

from __future__ import annotations

from datetime import date, timedelta
import math
from typing import List, Tuple

import numpy as np
import pandas as pd
import pytest

from src.core.candlestick_patterns import (
    PATTERN_CATALOG,
    REPORT_PATTERN_IDS,
    detect_candlestick_patterns,
    select_report_patterns,
    to_agent_patterns,
)


def _make_df(
    rows: List[Tuple[float, float, float, float]],
    *,
    start: date = date(2026, 1, 5),
    include_dates: bool = True,
) -> pd.DataFrame:
    data = {
        "open": [r[0] for r in rows],
        "high": [r[1] for r in rows],
        "low": [r[2] for r in rows],
        "close": [r[3] for r in rows],
        "volume": [1000.0] * len(rows),
    }
    if include_dates:
        data["date"] = [(start + timedelta(days=i)).isoformat() for i in range(len(rows))]
    return pd.DataFrame(data)


def _declining_prefix(count: int = 12, start_close: float = 120.0, step: float = 1.0) -> List[Tuple[float, float, float, float]]:
    rows = []
    for i in range(count):
        c = start_close - i * step
        o = c + 0.6
        rows.append((o, o + 0.2, c - 0.2, c))
    return rows


def _rising_prefix(count: int = 12, start_close: float = 80.0, step: float = 1.0) -> List[Tuple[float, float, float, float]]:
    rows = []
    for i in range(count):
        c = start_close + i * step
        o = c - 0.6
        rows.append((o, c + 0.2, o - 0.2, c))
    return rows


def _flat_prefix(count: int = 12, price: float = 100.0, body: float = 0.6) -> List[Tuple[float, float, float, float]]:
    rows = []
    for _ in range(count):
        o = price - body
        c = price
        rows.append((o, c + 0.2, o - 0.2, c))
    return rows


class TestCatalogAndSingleCandlePatterns:
    def test_catalog_contains_14_engine_and_11_report_patterns(self) -> None:
        assert len(PATTERN_CATALOG) == 14
        assert len(REPORT_PATTERN_IDS) == 11
        assert "doji" not in REPORT_PATTERN_IDS
        assert "large_bullish" not in REPORT_PATTERN_IDS
        assert "large_bearish" not in REPORT_PATTERN_IDS

    def test_hammer_vs_hanging_man_and_inverted_hammer_vs_shooting_star(self) -> None:
        # Falling prefix -> Hammer & Inverted Hammer
        df_hammer = _make_df(_declining_prefix(12) + [(100.0, 101.2, 97.0, 101.0)])
        hits_h = detect_candlestick_patterns(df_hammer)
        assert [h.pattern_id for h in hits_h if h.confirmed_offset == 0] == ["hammer"]
        assert select_report_patterns(hits_h)[0]["pattern_id"] == "hammer"

        df_inv = _make_df(_declining_prefix(12) + [(100.0, 104.0, 99.8, 101.0)])
        hits_inv = detect_candlestick_patterns(df_inv)
        assert [h.pattern_id for h in hits_inv if h.confirmed_offset == 0] == ["inverted_hammer"]

        # Rising prefix -> Hanging Man & Shooting Star
        df_hang = _make_df(_rising_prefix(12) + [(100.0, 101.2, 97.0, 101.0)])
        hits_hm = detect_candlestick_patterns(df_hang)
        assert [h.pattern_id for h in hits_hm if h.confirmed_offset == 0] == ["hanging_man"]

        df_star = _make_df(_rising_prefix(12) + [(100.0, 104.0, 99.8, 101.0)])
        hits_ss = detect_candlestick_patterns(df_star)
        assert [h.pattern_id for h in hits_ss if h.confirmed_offset == 0] == ["shooting_star"]

        # Flat / tied MA prefix -> NO long-shadow name emitted
        df_flat = _make_df(_flat_prefix(12) + [(100.0, 101.2, 97.0, 101.0)])
        hits_flat = detect_candlestick_patterns(df_flat)
        assert not [h for h in hits_flat if h.pattern_id in {"hammer", "hanging_man"}]

    def test_doji_and_large_candles_stay_agent_only(self) -> None:
        df_doji = _make_df(_declining_prefix(12) + [(100.0, 102.0, 98.0, 100.01)])
        hits = detect_candlestick_patterns(df_doji)
        assert any(h.pattern_id == "doji" for h in hits)
        assert any(p["pattern"] == "十字星 (Doji)" for p in to_agent_patterns(hits))
        assert select_report_patterns(hits) == []

        df_big_bull = _make_df(_flat_prefix(12, body=0.5) + [(100.0, 105.5, 99.8, 105.0)])
        hits_bull = detect_candlestick_patterns(df_big_bull)
        assert any(h.pattern_id == "large_bullish" for h in hits_bull)
        assert any(p["pattern"] == "大阳线" for p in to_agent_patterns(hits_bull))
        assert select_report_patterns(hits_bull) == []

        df_big_bear = _make_df(_flat_prefix(12, body=0.5) + [(105.0, 105.2, 99.5, 100.0)])
        hits_bear = detect_candlestick_patterns(df_big_bear)
        assert any(h.pattern_id == "large_bearish" for h in hits_bear)
        assert any(p["pattern"] == "大阴线" for p in to_agent_patterns(hits_bear))
        assert select_report_patterns(hits_bear) == []


class TestMultiCandlePatternsAndPreTrendGating:
    def test_morning_star_and_evening_star_agent_vs_report_pre_trend(self) -> None:
        # Morning Star after falling trend -> appears in BOTH Agent and Report
        ms_bars = [
            (108.0, 108.5, 103.5, 104.0),  # bearish body 4.0 (> 1.5*A)
            (103.8, 104.2, 103.4, 103.9),  # small body 0.1 (< 0.4*A)
            (104.0, 108.5, 103.8, 108.0),  # bullish body 4.0, close 108 > mid 106
        ]
        df_ms_fall = _make_df(_declining_prefix(12) + ms_bars)
        hits_ms = detect_candlestick_patterns(df_ms_fall)
        agent_ms = to_agent_patterns(hits_ms)
        report_ms = select_report_patterns(hits_ms)
        assert any(p["pattern"] == "早晨之星 (Morning Star)" and p["day_offset"] == -2 for p in agent_ms)
        assert any(r["pattern_id"] == "morning_star" and r["direction"] == "bullish" for r in report_ms)

        # Same Morning Star geometry on flat pre-trend -> Agent preserves compat, Report rejects!
        df_ms_flat = _make_df(_flat_prefix(12) + ms_bars)
        hits_ms_flat = detect_candlestick_patterns(df_ms_flat)
        assert any(p["pattern"] == "早晨之星 (Morning Star)" for p in to_agent_patterns(hits_ms_flat))
        assert not any(r["pattern_id"] == "morning_star" for r in select_report_patterns(hits_ms_flat))

        # Evening Star after rising trend -> appears in BOTH Agent and Report
        es_bars = [
            (92.0, 96.5, 91.5, 96.0),  # bullish body 4.0
            (96.1, 96.5, 95.8, 96.2),  # small body 0.1
            (96.0, 96.2, 91.5, 92.0),  # bearish body 4.0, close 92 < mid 94
        ]
        df_es_rise = _make_df(_rising_prefix(12) + es_bars)
        hits_es = detect_candlestick_patterns(df_es_rise)
        assert any(p["pattern"] == "黄昏之星 (Evening Star)" and p["day_offset"] == -2 for p in to_agent_patterns(hits_es))
        assert any(r["pattern_id"] == "evening_star" and r["direction"] == "bearish" for r in select_report_patterns(hits_es))

    def test_bullish_and_bearish_engulfing_and_offset_minus_one_report_window(self) -> None:
        # Engulfing confirmed at offset -1 (yesterday), followed by quiet neutral bar today
        eng_bull = [
            (106.0, 106.2, 104.8, 105.0),
            (104.5, 107.0, 104.2, 106.5),
            (106.5, 106.8, 106.2, 106.6),
        ]
        df = _make_df(_declining_prefix(12) + eng_bull)
        hits = detect_candlestick_patterns(df)
        report = select_report_patterns(hits)
        assert any(r["pattern_id"] == "bullish_engulfing" for r in report)
        # Confirmed date is the second-to-last bar (offset -1)
        expected_date = df.iloc[-2]["date"]
        assert report[0]["confirmed_date"] == expected_date

        # Bearish engulfing at offset 0 after rising trend
        eng_bear = [
            (92.0, 93.2, 91.8, 93.0),
            (93.5, 93.8, 91.2, 91.5),
        ]
        df_bear = _make_df(_rising_prefix(12) + eng_bear)
        hits_bear = detect_candlestick_patterns(df_bear)
        assert any(p["pattern"] == "看跌吞没 (Bearish Engulfing)" and p["day_offset"] == -1 for p in to_agent_patterns(hits_bear))
        assert any(r["pattern_id"] == "bearish_engulfing" for r in select_report_patterns(hits_bear))

    def test_three_white_soldiers_and_three_black_crows_boundaries(self) -> None:
        # Three White Soldiers after falling trend (bodies >= A, B/R >= 0.6, open inside prev body, U <= 0.5B)
        soldiers = [
            (105.0, 106.7, 104.9, 106.5),  # B=1.5, R=1.8, B/R=0.83, U=0.2
            (106.0, 108.2, 105.9, 108.0),  # open 106.0 inside [105.0, 106.5]
            (108.0, 110.2, 107.9, 110.0),  # inclusive boundary: open == prev close!
        ]
        df_s = _make_df(_declining_prefix(12) + soldiers)
        hits_s = detect_candlestick_patterns(df_s)
        assert any(h.pattern_id == "three_white_soldiers" for h in hits_s)
        assert any(p["pattern"] == "红三兵 (Three White Soldiers)" and p["day_offset"] == -2 for p in to_agent_patterns(hits_s))
        assert any(r["pattern_id"] == "three_white_soldiers" for r in select_report_patterns(hits_s))

        # Negative boundary: long upper shadow (U > 0.5B) breaks Three White Soldiers
        bad_soldiers = [
            (105.0, 106.7, 104.9, 106.5),
            (106.0, 108.2, 105.9, 108.0),
            (108.0, 111.5, 107.9, 110.0),  # U=1.5 > 0.5*2.0
        ]
        df_bad_s = _make_df(_declining_prefix(12) + bad_soldiers)
        assert not any(h.pattern_id == "three_white_soldiers" for h in detect_candlestick_patterns(df_bad_s))

        # Three Black Crows after rising trend
        crows = [
            (95.0, 95.1, 93.3, 93.5),
            (94.0, 94.1, 91.8, 92.0),
            (92.0, 92.1, 89.8, 90.0),  # inclusive boundary: open == prev close
        ]
        df_c = _make_df(_rising_prefix(12) + crows)
        hits_c = detect_candlestick_patterns(df_c)
        assert any(h.pattern_id == "three_black_crows" for h in hits_c)
        assert any(r["pattern_id"] == "three_black_crows" for r in select_report_patterns(hits_c))


class TestConfirmedDoubleBottomBoundaries:
    @staticmethod
    def _build_double_bottom_rows(
        *,
        low1: float = 100.0,
        low2: float = 101.0,
        mid_high: float = 106.0,
        gap: int = 6,
        post_trough2: List[Tuple[float, float, float, float]],
    ) -> List[Tuple[float, float, float, float]]:
        # 2 lead-in bars before p1 (strict local low), mid peak, p2 (strict local low), then post_trough2
        rows: List[Tuple[float, float, float, float]] = [
            (108.0, 109.0, 106.0, 107.0),
            (106.5, 107.0, 104.0, 104.5),
            (103.5, 104.0, 102.0, 102.5),
            # p1 at index 3
            (102.0, 102.5, low1, 101.8),
            (102.0, 103.5, low1 + 1.5, 103.2),
            (103.2, 104.5, low1 + 2.5, 104.0),
        ]
        # Fill intervening bars up to p2 = 3 + gap
        mid_bars_needed = gap - 3  # bars between index 5 and p2
        for k in range(max(0, mid_bars_needed)):
            hi = mid_high if k == 0 else mid_high - 1.0
            rows.append((103.5, hi, 102.5, 103.0))
        if mid_bars_needed <= 0:
            # Put mid_high on index 4 or 5 when gap == 5 (still strictly between p1 and p2)
            rows[-1] = (103.5, mid_high, low1 + 2.5, 104.0)
        # Ensure index just before p2 is > low2
        rows[-1] = (rows[-1][0], max(rows[-1][1], mid_high if len(rows) - 1 == 5 else rows[-1][1]), max(rows[-1][2], low2 + 1.2), rows[-1][3])
        # p2
        rows.append((102.5, 103.0, low2, 102.0))
        rows.extend(post_trough2)
        return rows

    def test_confirmed_double_bottom_breakout_at_p2_plus_2_and_yesterday_retention(self) -> None:
        # Breakout happens at p2 + 2 (index -1) -> accepted at offset 0!
        rows = self._build_double_bottom_rows(
            low1=100.0,
            low2=101.0,
            mid_high=106.0,
            gap=6,
            post_trough2=[
                (102.5, 104.5, 102.0, 104.0),  # p2+1: closes below neckline
                (104.2, 107.0, 104.0, 106.5),  # p2+2: first close > 106.0!
            ],
        )
        df = _make_df(rows)
        hits = detect_candlestick_patterns(df)
        db_hits = [h for h in hits if h.pattern_id == "double_bottom"]
        assert len(db_hits) == 1
        assert db_hits[0].confirmed_offset == 0
        assert db_hits[0].confirmed_date == df.iloc[-1]["date"]

        # Append one more higher bar -> confirmation retains YESTERDAY's date (offset -1), no duplicate today!
        df_next = _make_df(rows + [(106.5, 108.0, 106.0, 107.5)])
        hits_next = detect_candlestick_patterns(df_next)
        db_next = [h for h in hits_next if h.pattern_id == "double_bottom"]
        assert len(db_next) == 1
        assert db_next[0].confirmed_offset == -1
        assert db_next[0].confirmed_date == df_next.iloc[-2]["date"]

        # Append two more bars (breakout now at -3) and recross neckline today -> REJECTED!
        df_expired = _make_df(
            rows
            + [
                (106.5, 107.5, 105.0, 105.2),
                (105.0, 105.8, 104.5, 105.5),
                (105.5, 107.5, 105.2, 107.0),
            ]
        )
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(df_expired))

    def test_double_bottom_rejections_for_every_boundary_rule(self) -> None:
        base_post = [
            (102.5, 104.5, 102.0, 104.0),
            (104.2, 107.0, 104.0, 106.5),
        ]
        # 1. Gap == 4 (< 5) rejected
        df_gap4 = _make_df(self._build_double_bottom_rows(gap=4, post_trough2=base_post))
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(df_gap4))

        # 2. Exact 3.00% trough difference rejected (100 vs 97 -> 3/100 == 0.03)
        df_exact_low = _make_df(self._build_double_bottom_rows(low1=100.0, low2=97.0, mid_high=106.0, post_trough2=base_post))
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(df_exact_low))

        # 3. Exact 3.00% neckline separation (all OHLC valid!): 102.99 and 103.00 reject, 103.01 accepts!
        def _valid_neckline_rows(neck_high: float) -> List[Tuple[float, float, float, float]]:
            return [
                (102.0, 102.5, 101.5, 101.8),
                (101.8, 102.0, 101.0, 101.2),
                (101.2, 101.5, 100.8, 101.0),
                # p1 at index 3, low=100.0
                (100.8, 101.0, 100.0, 100.5),
                (100.6, 101.8, 100.4, 101.5),
                (101.5, neck_high, 101.2, 102.0),  # peak strictly between p1 and p2
                (102.0, 102.2, 101.4, 101.6),
                (101.6, 101.8, 101.0, 101.2),
                (101.2, 101.5, 100.6, 100.8),
                # p2 at index 9, low=100.0 (gap=6)
                (100.8, 101.0, 100.0, 100.6),
                (100.6, 102.0, 100.5, 101.8),
                (102.0, neck_high + 2.0, 101.8, neck_high + 1.0),  # breakout at p2+2
            ]

        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(_make_df(_valid_neckline_rows(102.99))))
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(_make_df(_valid_neckline_rows(103.00))))
        assert any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(_make_df(_valid_neckline_rows(103.01))))

        # 3b. Flat 2-bar crash below bottom between p1 and p2 MUST invalidate!
        crash_between = [
            (103.0, 103.5, 102.0, 102.5),
            (102.5, 103.0, 101.5, 102.0),
            (102.0, 102.5, 100.0, 101.5),  # p1 low=100
            (101.5, 106.0, 101.0, 104.0),  # high=106
            (104.0, 104.5, 101.0, 102.0),
            (101.0, 101.5, 90.0, 95.0),    # flat crash bar 1 (low=90)
            (95.0, 102.0, 90.0, 101.5),    # flat crash bar 2 (low=90 -> not strict trough!)
            (101.5, 103.0, 101.2, 102.5),
            (102.5, 103.0, 101.5, 102.0),
            (102.0, 102.5, 100.5, 101.5),  # p2 low=100.5
            (101.5, 104.0, 101.2, 103.5),
            (103.5, 108.0, 103.2, 107.0),  # closes above 106
        ]
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(_make_df(crash_between)))

        # 3c. Higher minor intermediate trough between p1 and p2 still allows valid (p1, p2) pair!
        inter_trough = [
            (105.0, 105.5, 104.0, 104.5),
            (104.5, 105.0, 103.0, 103.5),
            (103.0, 103.5, 100.0, 102.0),  # p1 at idx 2 (low=100)
            (102.0, 105.0, 101.5, 104.5),
            (104.5, 106.0, 104.0, 105.0),  # neckline=106
            (105.0, 105.5, 103.0, 103.5),
            (103.5, 104.0, 102.0, 103.0),  # higher minor trough at idx 6 (low=102)
            (103.0, 105.5, 102.5, 105.0),
            (105.0, 105.5, 103.5, 104.0),
            (104.0, 104.5, 102.0, 102.5),
            (102.5, 103.0, 100.2, 102.0),  # p2 at idx 10 (low=100.2)
            (102.0, 104.5, 101.8, 104.0),
            (104.0, 108.0, 103.8, 107.0),  # breakout at p2+2
        ]
        assert any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(_make_df(inter_trough)))

        # 3d. Breakout on p2 itself (close[p2] > neckline) rejected even if p2+2 closes above neckline!
        p2_breakout = [
            (105.0, 105.5, 104.0, 104.5),
            (104.5, 105.0, 103.0, 103.5),
            (103.0, 103.5, 100.0, 102.0),  # p1 low=100
            (102.0, 105.0, 101.5, 104.5),
            (104.5, 106.0, 104.0, 105.0),  # neckline=106
            (105.0, 105.5, 103.0, 103.5),
            (103.5, 104.0, 102.5, 103.0),
            (103.0, 103.5, 102.0, 102.5),
            (102.0, 107.5, 101.0, 107.0),  # p2 low=101 BUT close=107 > 106!
            (106.0, 106.5, 102.0, 104.0),
            (104.0, 107.5, 103.8, 106.5),
        ]
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(_make_df(p2_breakout)))

        # 4. Wick-only breakout and close == neckline rejected
        df_wick = _make_df(
            self._build_double_bottom_rows(
                post_trough2=[(102.5, 104.5, 102.0, 104.0), (104.2, 108.0, 104.0, 106.0)]
            )
        )
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(df_wick))

        # 5. Breakout at p2 + 1 (before trough confirmation) permanently rejected even after p2 + 2 closes high
        df_early = _make_df(
            self._build_double_bottom_rows(
                post_trough2=[(102.5, 107.0, 102.0, 106.5), (106.5, 108.0, 106.0, 107.5)]
            )
        )
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(df_early))

        # 6. Lower low on breakout bar invalidates even if close > neckline!
        df_lower_low = _make_df(
            self._build_double_bottom_rows(
                low1=100.0,
                low2=101.0,
                mid_high=106.0,
                post_trough2=[(102.5, 104.5, 102.0, 104.0), (104.0, 107.0, 99.5, 106.5)],
            )
        )
        assert not any(h.pattern_id == "double_bottom" for h in detect_candlestick_patterns(df_lower_low))


class TestOhlcHygieneCausalityAndRanking:
    def test_invalid_ohlc_booleans_and_corrupted_middle_bar_never_stitch(self) -> None:
        # Corrupted middle bar between bearish and bullish engulfing bars -> must NOT stitch!
        rows = _declining_prefix(12) + [
            (106.0, 106.2, 104.8, 105.0),
            (float("nan"), 106.0, 104.0, 105.0),  # corrupted barrier
            (104.5, 107.0, 104.2, 106.5),
        ]
        df = _make_df(rows)
        original = df.copy(deep=True)
        hits = detect_candlestick_patterns(df)
        assert not any(h.pattern_id == "bullish_engulfing" for h in hits)
        # Non-mutating check
        pd.testing.assert_frame_equal(df, original)

        # Boolean prices rejected even on ~1.0 priced stocks (NumPy 2.x np.bool_!)
        near_one = [(2.0 - i * 0.05, 2.02 - i * 0.05, 1.94 - i * 0.05, 1.96 - i * 0.05) for i in range(12)]
        df_bool = _make_df(near_one + [(0.9, 1.02, 0.5, 1.0)])
        df_bool["close"] = df_bool["close"].astype(object)
        df_bool.loc[len(df_bool) - 1, "close"] = np.bool_(True)
        assert not any(h.confirmed_offset == 0 for h in detect_candlestick_patterns(df_bool))

        # Object-column np.bool_(True) is_partial_bar rejected
        df_partial = _make_df(_declining_prefix(12) + [(100.0, 101.2, 97.0, 101.0)])
        df_partial["is_partial_bar"] = pd.Series([False] * (len(df_partial) - 1) + [np.bool_(True)], dtype=object)
        assert not any(h.confirmed_offset == 0 for h in detect_candlestick_patterns(df_partial))

        # Decimal-exact boundary precision (IEEE-754 safety)
        # 10.05, 10.15, 9.85, 10.15 -> body=0.10, lower_shadow=0.20 == exactly 2*body -> NOT Hammer!
        df_exact_2x = _make_df(_declining_prefix(12, start_close=15.0, step=0.2) + [(10.05, 10.15, 9.85, 10.15)])
        assert not any(h.pattern_id == "hammer" for h in detect_candlestick_patterns(df_exact_2x))

        # 10.05, 10.45, 9.95, 10.35 -> body=0.30, range=0.50 -> exact 0.60 -> IS Three White Soldiers!
        small_dec = [(12.0 - i * 0.15 + 0.08, 12.0 - i * 0.15 + 0.10, 12.0 - i * 0.15 - 0.02, 12.0 - i * 0.15) for i in range(12)]
        exact_soldiers = [
            (10.05, 10.45, 9.95, 10.35),
            (10.25, 10.65, 10.15, 10.55),
            (10.45, 10.85, 10.35, 10.75),
        ]
        assert any(h.pattern_id == "three_white_soldiers" for h in detect_candlestick_patterns(_make_df(small_dec + exact_soldiers)))

        # Corrupt date strings ("2026-01-26Tbad" and "bad") are rejected and never shifted onto bars[-1]!
        df_bad_date = _make_df(_declining_prefix(12) + [(106.0, 106.2, 104.8, 105.0), (104.5, 107.0, 104.2, 106.5)])
        df_bad_date.loc[0, "date"] = "bad"
        hits_bd = detect_candlestick_patterns(df_bad_date)
        assert any(h.pattern_id == "bullish_engulfing" and h.confirmed_offset == 0 for h in hits_bd)
        df_bad_iso = _make_df(_declining_prefix(12) + [(106.0, 106.2, 104.8, 105.0), (104.5, 107.0, 104.2, 106.5)])
        df_bad_iso.loc[len(df_bad_iso) - 1, "date"] = "2026-01-26Tbad"
        assert not any(h.pattern_id == "bullish_engulfing" for h in detect_candlestick_patterns(df_bad_iso))

        # 19 valid bars + 1 missing-session gap barrier must fail min_bars=20!
        sessions_20 = [date(2026, 1, 5) + timedelta(days=i) for i in range(20)]
        rows_20 = _declining_prefix(18) + [(106.0, 106.2, 104.8, 105.0), (104.5, 107.0, 104.2, 106.5)]
        df_19_with_gap = _make_df(rows_20).drop(index=5).reset_index(drop=True)
        assert detect_candlestick_patterns(df_19_with_gap, expected_sessions=sessions_20, min_bars=20) == ()

    def test_causal_avg_body_is_immune_to_future_appended_bars(self) -> None:
        # Yesterday is a Doji relative to prior 12 bars; appending a huge bar tomorrow MUST NOT change yesterday's hit!
        rows_base = _declining_prefix(12) + [(100.0, 102.0, 98.0, 100.02)]
        hits_base = detect_candlestick_patterns(_make_df(rows_base))
        assert any(h.pattern_id == "doji" and h.confirmed_offset == 0 for h in hits_base)

        rows_future = rows_base + [(100.0, 200.0, 99.0, 195.0)]
        hits_future = detect_candlestick_patterns(_make_df(rows_future))
        assert any(h.pattern_id == "doji" and h.confirmed_offset == -1 for h in hits_future)

    def test_report_ranking_caps_at_two_and_preserves_conflicting_directions(self) -> None:
        from src.core.candlestick_patterns import PatternHit

        hits = [
            PatternHit("hammer", 0, 0, "2026-06-12", "falling"),
            PatternHit("shooting_star", 0, 0, "2026-06-12", "rising"),
            PatternHit("morning_star", -2, 0, "2026-06-12", "falling"),
            PatternHit("evening_star", -2, 0, "2026-06-12", "rising"),
            PatternHit("double_bottom", -10, -1, "2026-06-11", "unknown"),
        ]
        selected = select_report_patterns(hits)
        # Offset 0 strong 3-candle patterns win over medium singles and offset -1; stable alpha tie-break!
        assert len(selected) == 2
        assert [item["pattern_id"] for item in selected] == ["evening_star", "morning_star"]
        assert {item["direction"] for item in selected} == {"bearish", "bullish"}
