# -*- coding: utf-8 -*-
"""Pure deterministic candlestick pattern detection engine (Issue #2783).

Single source of truth shared by:
- Agent / MCP ``analyze_pattern`` tool (compatibility projection via ``to_agent_patterns``)
- Stock analysis trend/report pipeline (compact projection via ``select_report_patterns``)

Design invariants:
- Pure computation only: zero config, wall-clock, network, database, or Agent state.
- Never mutates caller DataFrames.
- Preserves invalid OHLC rows and missing exchange sessions as barriers (never ``dropna``).
- Causal candidate-relative ``avg_body``: appending future bars never alters earlier hits.
- Strict Double Bottom neckline confirmation (confirmed local troughs, ``close > neckline``,
  lower-low invalidation, first breakout only, no lookahead before ``p2 + 2``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

PatternDirection = Literal["bullish", "bearish", "neutral"]
ReportPatternDirection = Literal["bullish", "bearish"]
PatternStrength = Literal["weak", "medium", "strong"]
ReportPatternStrength = Literal["medium", "strong"]
PreTrend = Literal["rising", "falling", "unknown"]

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_STRENGTH_RANK: Dict[str, int] = {"strong": 3, "medium": 2, "weak": 1}

REPORT_MAX_PATTERNS = 2


@dataclass(frozen=True)
class PatternCatalogEntry:
    """Static metadata for one deterministic candlestick pattern."""

    pattern_id: str
    direction: PatternDirection
    strength: PatternStrength
    formation_rank: int  # double_bottom=4, 3-candle=3, 2-candle=2, 1-candle=1
    report_eligible: bool
    report_pre_trend: Optional[Literal["rising", "falling"]]
    agent_name: str
    agent_type: str
    agent_strength: str
    agent_desc: str
    # Localized display strings for reports & LLM prompts (zh / en / ko)
    names: Dict[str, str]
    descriptions: Dict[str, str]


PATTERN_CATALOG: Dict[str, PatternCatalogEntry] = {
    "morning_star": PatternCatalogEntry(
        pattern_id="morning_star",
        direction="bullish",
        strength="strong",
        formation_rank=3,
        report_eligible=True,
        report_pre_trend="falling",
        agent_name="早晨之星 (Morning Star)",
        agent_type="bullish_reversal",
        agent_strength="强",
        agent_desc="三根K线底部反转形态",
        names={"zh": "早晨之星", "en": "Morning Star", "ko": "샛별형"},
        descriptions={
            "zh": "下跌后出现三根K线反转结构，末根阳线收盘收复首根阴线实体中点。",
            "en": "Three-candle bullish reversal after a decline with the final close recovering above the first bearish midpoint.",
            "ko": "하락 추세 이후 3개 캔들 반전 구조가 형성되며 마지막 양봉 종가가 첫 음봉 몸통 중간값을 상회했습니다.",
        },
    ),
    "evening_star": PatternCatalogEntry(
        pattern_id="evening_star",
        direction="bearish",
        strength="strong",
        formation_rank=3,
        report_eligible=True,
        report_pre_trend="rising",
        agent_name="黄昏之星 (Evening Star)",
        agent_type="bearish_reversal",
        agent_strength="强",
        agent_desc="三根K线顶部反转形态",
        names={"zh": "黄昏之星", "en": "Evening Star", "ko": "저녁별형"},
        descriptions={
            "zh": "上涨后出现三根K线顶部反转结构，末根阴线收盘跌破首根阳线实体中点。",
            "en": "Three-candle bearish reversal after an advance with the final close falling below the first bullish midpoint.",
            "ko": "상승 추세 이후 3개 캔들 고점 반전 구조가 형성되며 마지막 음봉 종가가 첫 양봉 몸통 중간값을 하회했습니다.",
        },
    ),
    "bullish_engulfing": PatternCatalogEntry(
        pattern_id="bullish_engulfing",
        direction="bullish",
        strength="strong",
        formation_rank=2,
        report_eligible=True,
        report_pre_trend="falling",
        agent_name="看涨吞没 (Bullish Engulfing)",
        agent_type="bullish_reversal",
        agent_strength="强",
        agent_desc="阳线完全覆盖前一阴线",
        names={"zh": "看涨吞没", "en": "Bullish Engulfing", "ko": "상승 장악형"},
        descriptions={
            "zh": "下跌后阳线实体完全包覆前一根阴线实体。",
            "en": "Bullish candle body completely engulfs the preceding bearish body after a decline.",
            "ko": "하락 추세 이후 양봉 몸통이 직전 음봉 몸통을 완전히 감쌌습니다.",
        },
    ),
    "bearish_engulfing": PatternCatalogEntry(
        pattern_id="bearish_engulfing",
        direction="bearish",
        strength="strong",
        formation_rank=2,
        report_eligible=True,
        report_pre_trend="rising",
        agent_name="看跌吞没 (Bearish Engulfing)",
        agent_type="bearish_reversal",
        agent_strength="强",
        agent_desc="阴线完全覆盖前一阳线",
        names={"zh": "看跌吞没", "en": "Bearish Engulfing", "ko": "하락 장악형"},
        descriptions={
            "zh": "上涨后阴线实体完全包覆前一根阳线实体。",
            "en": "Bearish candle body completely engulfs the preceding bullish body after an advance.",
            "ko": "상승 추세 이후 음봉 몸통이 직전 양봉 몸통을 완전히 감쌌습니다.",
        },
    ),
    "three_white_soldiers": PatternCatalogEntry(
        pattern_id="three_white_soldiers",
        direction="bullish",
        strength="strong",
        formation_rank=3,
        report_eligible=True,
        report_pre_trend="falling",
        agent_name="红三兵 (Three White Soldiers)",
        agent_type="bullish_reversal",
        agent_strength="强",
        agent_desc="下跌后连续三根实体阳线稳步走高",
        names={"zh": "红三兵", "en": "Three White Soldiers", "ko": "적삼병"},
        descriptions={
            "zh": "下跌后连续三根实体较饱满的阳线逐级收高，上影线受控。",
            "en": "Three consecutive strong bullish candles advancing steadily after a decline with limited upper shadows.",
            "ko": "하락 추세 이후 몸통이 충실한 양봉 3개가 연속 상승 마감하며 윗꼬리가 제한적입니다.",
        },
    ),
    "three_black_crows": PatternCatalogEntry(
        pattern_id="three_black_crows",
        direction="bearish",
        strength="strong",
        formation_rank=3,
        report_eligible=True,
        report_pre_trend="rising",
        agent_name="三只乌鸦 (Three Black Crows)",
        agent_type="bearish_reversal",
        agent_strength="强",
        agent_desc="上涨后连续三根实体阴线逐级走低",
        names={"zh": "三只乌鸦", "en": "Three Black Crows", "ko": "흑삼병"},
        descriptions={
            "zh": "上涨后连续三根实体较饱满的阴线逐级收低，下影线受控。",
            "en": "Three consecutive strong bearish candles declining steadily after an advance with limited lower shadows.",
            "ko": "상승 추세 이후 몸통이 충실한 음봉 3개가 연속 하락 마감하며 아랫꼬리가 제한적입니다.",
        },
    ),
    "hammer": PatternCatalogEntry(
        pattern_id="hammer",
        direction="bullish",
        strength="medium",
        formation_rank=1,
        report_eligible=True,
        report_pre_trend="falling",
        agent_name="锤子线 (Hammer)",
        agent_type="reversal_signal",
        agent_strength="中",
        agent_desc="下影线长，潜在支撑/反转",
        names={"zh": "锤子线", "en": "Hammer", "ko": "망치형"},
        descriptions={
            "zh": "下跌后出现长下影线与短上影线，提示下方存在承接。",
            "en": "Long lower shadow with a short upper shadow after a decline, suggesting lower-level support.",
            "ko": "하락 추세 이후 긴 아랫꼬리와 짧은 윗꼬리가 나타나 하방 지지 가능성을 시사합니다.",
        },
    ),
    "hanging_man": PatternCatalogEntry(
        pattern_id="hanging_man",
        direction="bearish",
        strength="medium",
        formation_rank=1,
        report_eligible=True,
        report_pre_trend="rising",
        agent_name="上吊线 (Hanging Man)",
        agent_type="reversal_signal",
        agent_strength="中",
        agent_desc="下影线长，上涨后的潜在见顶",
        names={"zh": "上吊线", "en": "Hanging Man", "ko": "교수형"},
        descriptions={
            "zh": "上涨后出现长下影线与短上影线，提示高位抛压试探。",
            "en": "Long lower shadow with a short upper shadow after an advance, signaling potential exhaustion.",
            "ko": "상승 추세 이후 긴 아랫꼬리와 짧은 윗꼬리가 나타나 고점 매도 압력을 시사합니다.",
        },
    ),
    "inverted_hammer": PatternCatalogEntry(
        pattern_id="inverted_hammer",
        direction="bullish",
        strength="medium",
        formation_rank=1,
        report_eligible=True,
        report_pre_trend="falling",
        agent_name="倒锤子",
        agent_type="reversal_signal",
        agent_strength="中",
        agent_desc="上影线长，下跌后的潜在反转",
        names={"zh": "倒锤子", "en": "Inverted Hammer", "ko": "역망치형"},
        descriptions={
            "zh": "下跌后出现长上影线与短下影线，提示盘中买盘试探反弹。",
            "en": "Long upper shadow with a short lower shadow after a decline, indicating an initial rebound attempt.",
            "ko": "하락 추세 이후 긴 윗꼬리와 짧은 아랫꼬리가 나타나 반등 시도 가능성을 시사합니다.",
        },
    ),
    "shooting_star": PatternCatalogEntry(
        pattern_id="shooting_star",
        direction="bearish",
        strength="medium",
        formation_rank=1,
        report_eligible=True,
        report_pre_trend="rising",
        agent_name="流星线 (Shooting Star)",
        agent_type="bearish_signal",
        agent_strength="中",
        agent_desc="上影线长，潜在压力/反转",
        names={"zh": "流星线", "en": "Shooting Star", "ko": "유성형"},
        descriptions={
            "zh": "上涨后出现长上影线与短下影线，提示上方遇阻回落。",
            "en": "Long upper shadow with a short lower shadow after an advance, pointing to overhead supply.",
            "ko": "상승 추세 이후 긴 윗꼬리와 짧은 아랫꼬리가 나타나 상방 저항을 시사합니다.",
        },
    ),
    "double_bottom": PatternCatalogEntry(
        pattern_id="double_bottom",
        direction="bullish",
        strength="strong",
        formation_rank=4,
        report_eligible=True,
        report_pre_trend=None,
        agent_name="双底 (Double Bottom)",
        agent_type="bullish_reversal",
        agent_strength="强",
        agent_desc="两个相近低点并在收盘突破颈线确认",
        names={"zh": "双底突破", "en": "Confirmed Double Bottom", "ko": "이중 바닥 돌파"},
        descriptions={
            "zh": "两个已确认相近低点构筑底部结构，并首次以收盘价有效站上颈线。",
            "en": "Two confirmed comparable troughs followed by a first closing breakout above the intervening neckline.",
            "ko": "확정된 두 개의 유사 저점 이후 종가 기준으로 넥라인을 최초 상향 돌파했습니다.",
        },
    ),
    "doji": PatternCatalogEntry(
        pattern_id="doji",
        direction="neutral",
        strength="weak",
        formation_rank=1,
        report_eligible=False,
        report_pre_trend=None,
        agent_name="十字星 (Doji)",
        agent_type="reversal_signal",
        agent_strength="弱",
        agent_desc="多空平衡，可能变盘信号",
        names={"zh": "十字星", "en": "Doji", "ko": "도지"},
        descriptions={
            "zh": "开盘价与收盘价接近，多空力量暂趋平衡。",
            "en": "Open and close nearly equal, indicating short-term indecision.",
            "ko": "시가와 종가가 거의 같아 단기 균형 상태를 보입니다.",
        },
    ),
    "large_bullish": PatternCatalogEntry(
        pattern_id="large_bullish",
        direction="bullish",
        strength="strong",
        formation_rank=1,
        report_eligible=False,
        report_pre_trend=None,
        agent_name="大阳线",
        agent_type="bullish",
        agent_strength="强",
        agent_desc="实体大，方向明确",
        names={"zh": "大阳线", "en": "Large Bullish Candle", "ko": "장대 양봉"},
        descriptions={
            "zh": "阳线实体显著高于近期均值。",
            "en": "Large bullish real body significantly above recent average.",
            "ko": "최근 평균 대비 큰 양봉 몸통이 형성되었습니다.",
        },
    ),
    "large_bearish": PatternCatalogEntry(
        pattern_id="large_bearish",
        direction="bearish",
        strength="strong",
        formation_rank=1,
        report_eligible=False,
        report_pre_trend=None,
        agent_name="大阴线",
        agent_type="bearish",
        agent_strength="强",
        agent_desc="实体大，方向明确",
        names={"zh": "大阴线", "en": "Large Bearish Candle", "ko": "장대 음봉"},
        descriptions={
            "zh": "阴线实体显著高于近期均值。",
            "en": "Large bearish real body significantly above recent average.",
            "ko": "최근 평균 대비 큰 음봉 몸통이 형성되었습니다.",
        },
    ),
}

REPORT_PATTERN_IDS: Tuple[str, ...] = tuple(
    pid for pid, entry in PATTERN_CATALOG.items() if entry.report_eligible
)
REPORT_PATTERN_ID_SET = frozenset(REPORT_PATTERN_IDS)

_SINGLE_PATTERN_IDS = frozenset(
    {"doji", "hammer", "hanging_man", "inverted_hammer", "shooting_star", "large_bullish", "large_bearish"}
)
_MULTI_PATTERN_IDS = frozenset(
    {"morning_star", "evening_star", "bullish_engulfing", "bearish_engulfing", "three_white_soldiers", "three_black_crows"}
)


@dataclass(frozen=True)
class PatternHit:
    """Immutable deterministic pattern hit emitted by ``detect_candlestick_patterns``."""

    pattern_id: str
    start_offset: int
    confirmed_offset: int
    confirmed_date: Optional[str]
    pre_trend: PreTrend


@dataclass(frozen=True)
class _Bar:
    iso_date: Optional[str]
    parsed_date: Optional[date]
    open: float
    high: float
    low: float
    close: float
    valid: bool
    body: float
    upper_shadow: float
    lower_shadow: float
    range: float


def _is_bool_like(value: Any) -> bool:
    return isinstance(value, (bool, np.bool_))


def _parse_positive_finite(value: Any) -> Optional[float]:
    if value is None or _is_bool_like(value):
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def parse_strict_iso_date(value: Any) -> Optional[date]:
    """Parse a strict calendar date (``date`` or exact ASCII ``YYYY-MM-DD``)."""
    if value is None or _is_bool_like(value):
        return None
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    if not _ISO_DATE_RE.match(value):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    if parsed.isoformat() != value:
        return None
    return parsed


def _coerce_bar_date(value: Any) -> Optional[date]:
    """Extract a calendar ``date`` from DataFrame date columns defensively."""
    if value is None or _is_bool_like(value):
        return None
    if value is pd.NaT:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, pd.Timestamp):
        try:
            return value.date()
        except Exception:
            return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        strict = parse_strict_iso_date(text)
        if strict is not None:
            return strict
        if len(text) > 10 and text[10] in ("T", "t", " ") and _ISO_DATE_RE.match(text[:10]):
            try:
                parsed_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                return parsed_dt.date()
            except ValueError:
                return None
    return None


def _is_truthy_flag(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, float, np.number)):
        fval = float(value)
        return math.isfinite(fval) and fval != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return False


def _is_explicitly_unclosed_row(row: Any, columns: Sequence[str]) -> bool:
    for flag_col in ("is_partial", "is_partial_bar", "is_estimated", "is_synthetic", "realtime_augmented"):
        if flag_col in columns and _is_truthy_flag(row.get(flag_col)):
            return True
    if "data_source" in columns:
        src = row.get("data_source")
        if isinstance(src, str) and src.strip().lower() in {"realtime", "realtime_quote", "realtime_augmented", "estimated", "synthetic"}:
            return True
    return False


def _invalid_bar(parsed_date: Optional[date] = None) -> _Bar:
    return _Bar(
        iso_date=parsed_date.isoformat() if parsed_date is not None else None,
        parsed_date=parsed_date,
        open=0.0,
        high=0.0,
        low=0.0,
        close=0.0,
        valid=False,
        body=0.0,
        upper_shadow=0.0,
        lower_shadow=0.0,
        range=0.0,
    )


def _normalize_bars(
    df: pd.DataFrame,
    *,
    closed_through: Optional[date] = None,
    expected_sessions: Optional[Sequence[date]] = None,
) -> List[_Bar]:
    """Normalize a DataFrame into chronologically ordered ``_Bar`` records without mutating input."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []
    required_cols = {"open", "high", "low", "close"}
    if not required_cols.issubset(df.columns):
        return []

    has_date = "date" in df.columns
    columns = tuple(df.columns)
    raw_entries: List[Tuple[int, Optional[date], _Bar]] = []

    for pos, (_, row) in enumerate(df.iterrows()):
        parsed_date = _coerce_bar_date(row.get("date")) if has_date else None
        if closed_through is not None:
            if parsed_date is None or parsed_date > closed_through:
                continue

        unclosed = _is_explicitly_unclosed_row(row, columns)
        o = _parse_positive_finite(row.get("open"))
        h = _parse_positive_finite(row.get("high"))
        l = _parse_positive_finite(row.get("low"))  # noqa: E741
        c = _parse_positive_finite(row.get("close"))

        if (
            unclosed
            or (has_date and parsed_date is None)
            or o is None
            or h is None
            or l is None
            or c is None
            or h < l
            or h < max(o, c)
            or l > min(o, c)
        ):
            bar = _invalid_bar(parsed_date)
        else:
            bd = abs(c - o)
            us = h - max(o, c)
            ls = min(o, c) - l
            rng = h - l
            bar = _Bar(
                iso_date=parsed_date.isoformat() if parsed_date is not None else None,
                parsed_date=parsed_date,
                open=o,
                high=h,
                low=l,
                close=c,
                valid=True,
                body=bd,
                upper_shadow=us,
                lower_shadow=ls,
                range=rng,
            )
        raw_entries.append((pos, parsed_date, bar))

    if not raw_entries:
        return []

    # Sort dated observations chronologically while keeping any corrupt-date invalid
    # barriers anchored at their original relative positions (never shifting them to the tail).
    if has_date and any(entry[1] is not None for entry in raw_entries):
        dated_positions = [idx for idx, entry in enumerate(raw_entries) if entry[1] is not None]
        sorted_dated = sorted(
            (raw_entries[idx] for idx in dated_positions),
            key=lambda entry: (entry[1], entry[0]),  # type: ignore[arg-type]
        )
        ordered_entries = list(raw_entries)
        for slot, entry in zip(dated_positions, sorted_dated):
            ordered_entries[slot] = entry
        raw_entries = ordered_entries

    # Mark duplicate calendar dates as ambiguous invalid barriers (never drop them, never pick one).
    date_counts: Dict[date, int] = {}
    for _, parsed_date, _ in raw_entries:
        if parsed_date is not None:
            date_counts[parsed_date] = date_counts.get(parsed_date, 0) + 1

    bars: List[_Bar] = []
    for _, parsed_date, bar in raw_entries:
        if parsed_date is not None and date_counts.get(parsed_date, 0) > 1:
            bars.append(_invalid_bar(parsed_date))
        else:
            bars.append(bar)

    # If caller supplies authoritative exchange sessions (live pipeline mode), align onto the
    # session grid so any missing trading session stays an explicit invalid gap barrier instead of
    # compressing non-adjacent trading days into fake consecutive candles.
    if expected_sessions:
        ordered_sessions = sorted(
            {
                d
                for d in expected_sessions
                if isinstance(d, date) and (closed_through is None or d <= closed_through)
            }
        )
        if ordered_sessions:
            dated_bars = {
                b.parsed_date: b for b in bars if b.parsed_date is not None
            }
            first_bar_date = next((b.parsed_date for b in bars if b.parsed_date is not None), None)
            if first_bar_date is not None:
                grid_bars: List[_Bar] = []
                for session_d in ordered_sessions:
                    if session_d < first_bar_date:
                        continue
                    grid_bars.append(dated_bars.get(session_d, _invalid_bar(session_d)))
                if grid_bars:
                    return grid_bars

    return bars


def _classify_pre_trend(bars: Sequence[_Bar], start_idx: int) -> PreTrend:
    """Classify 10-session pre-trend strictly before ``start_idx``."""
    if start_idx < 10:
        return "unknown"
    window = bars[start_idx - 10 : start_idx]
    if any(not b.valid for b in window):
        return "unknown"
    closes = [b.close for b in window]
    ma5 = sum(closes[-5:]) / 5.0
    ma10 = sum(closes) / 10.0
    prev_close = closes[-1]
    if math.isclose(ma5, ma10) or math.isclose(prev_close, ma5):
        return "unknown"
    if ma5 < ma10 and prev_close < ma5:
        return "falling"
    if ma5 > ma10 and prev_close > ma5:
        return "rising"
    return "unknown"


def _causal_avg_body(bars: Sequence[_Bar], end_idx: int, days: int) -> Optional[float]:
    """Compute causal candidate-relative average valid body ending at ``end_idx``."""
    win_len = max(1, int(days))
    start = max(0, end_idx - win_len + 1)
    valid_bodies = [b.body for b in bars[start : end_idx + 1] if b.valid]
    if len(valid_bodies) < 10:
        return None
    avg = sum(valid_bodies) / len(valid_bodies)
    if not math.isfinite(avg) or avg <= 0.0:
        return None
    return avg


def _decimal_from_float(value: float) -> Optional[Decimal]:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _detect_double_bottom_at(
    bars: Sequence[_Bar],
    *,
    confirm_idx: int,
    window_len: int,
) -> Optional[Tuple[int, int]]:
    """Evaluate normative confirmed Double Bottom ending at ``confirm_idx``.

    Returns ``(p1, p2)`` for the winning confirmed pair whose FIRST closing breakout
    strictly above the intervening neckline happens at ``confirm_idx`` (with ``confirm_idx >= p2 + 2``),
    or ``None`` if no pair qualifies.
    """
    n_avail = confirm_idx + 1
    if n_avail < 10 or not bars[confirm_idx].valid:
        return None

    win_start = max(0, confirm_idx - min(max(10, int(window_len)), 60) + 1)
    troughs: List[int] = []
    # Confirmed local trough p requires p-2 >= win_start and p+2 <= confirm_idx.
    for p in range(win_start + 2, confirm_idx - 1):
        if not all(bars[k].valid for k in range(p - 2, p + 3)):
            continue
        low_p = bars[p].low
        if low_p < min(bars[p - 2].low, bars[p - 1].low, bars[p + 1].low, bars[p + 2].low):
            troughs.append(p)

    if len(troughs) < 2:
        return None

    best_pair: Optional[Tuple[int, int]] = None
    pct_three = Decimal("0.03")
    neck_mult = Decimal("1.03")

    for idx1 in range(len(troughs)):
        p1 = troughs[idx1]
        for idx2 in range(idx1 + 1, len(troughs)):
            p2 = troughs[idx2]
            if p2 - p1 < 5:
                continue
            if confirm_idx < p2 + 2:
                continue
            if not all(bars[k].valid for k in range(p1 - 2, confirm_idx + 1)):
                continue

            low1 = bars[p1].low
            low2 = bars[p2].low
            bottom = min(low1, low2)
            higher_low = max(low1, low2)
            # Reject if any intervening bar (including flat 2-bar crashes) broke below both troughs.
            if any(bars[k].low < bottom for k in range(p1 + 1, p2)):
                continue

            neckline = max(bars[k].high for k in range(p1 + 1, p2))

            d_low1 = _decimal_from_float(low1)
            d_low2 = _decimal_from_float(low2)
            d_higher = _decimal_from_float(higher_low)
            d_neck = _decimal_from_float(neckline)
            if d_low1 is None or d_low2 is None or d_higher is None or d_neck is None:
                continue

            if abs(d_low1 - d_low2) >= pct_three * d_higher:
                continue
            if d_neck <= neck_mult * d_higher:
                continue

            first_breakout: Optional[int] = None
            invalidated = False
            # Scan starting at p2 itself so a same-day close above neckline on p2 fails p2 + 2 finality.
            for j in range(p2, confirm_idx + 1):
                if j > p2 and bars[j].low < bottom:
                    invalidated = True
                    break
                if bars[j].close > neckline:
                    first_breakout = j
                    break

            if invalidated or first_breakout != confirm_idx:
                continue
            if best_pair is None or (p2, p1) > (best_pair[1], best_pair[0]):
                best_pair = (p1, p2)

    return best_pair


def detect_candlestick_patterns(
    df: pd.DataFrame,
    *,
    days: int = 60,
    closed_through: Optional[date] = None,
    expected_sessions: Optional[Sequence[date]] = None,
    require_exact_closed_through: bool = False,
    min_bars: int = 10,
) -> Tuple[PatternHit, ...]:
    """Detect deterministic candlestick patterns over a daily OHLCV DataFrame.

    Args:
        df: Full available daily OHLCV DataFrame (never mutated).
        days: Rolling lookback window for average-body and Double Bottom scanning.
        closed_through: Optional inclusive maximum completed session date.
        expected_sessions: Optional authoritative exchange trading sessions for gap barriers.
        require_exact_closed_through: When True and ``closed_through`` is set, returns ``()``
            if the latest bar date does not match ``closed_through`` (stale-cache guard).
        min_bars: Minimum total bars required (10 for Agent compatibility, 20 for reports).
    """
    bars = _normalize_bars(
        df,
        closed_through=closed_through,
        expected_sessions=expected_sessions,
    )
    n = len(bars)
    valid_count = sum(1 for b in bars if b.valid)
    min_required = max(1, int(min_bars))
    if n < min_required or valid_count < min_required:
        return ()

    if require_exact_closed_through and closed_through is not None:
        latest_bar = bars[-1]
        if latest_bar.parsed_date != closed_through or not latest_bar.valid:
            return ()

    scan_days = max(1, int(days))
    scan_start = max(0, n - scan_days)
    hits: List[PatternHit] = []

    # --- 1. Single-candle patterns: last 3 scan positions (offsets -2, -1, 0) ---
    single_start = max(scan_start, n - 3)
    for i in range(single_start, n):
        bar = bars[i]
        if not bar.valid:
            continue
        offset = -(n - 1 - i)
        pre_trend = _classify_pre_trend(bars, i)
        avg_body = _causal_avg_body(bars, i, scan_days)

        # Doji (requires avg_body)
        if avg_body is not None and bar.body < avg_body * 0.1 and (bar.upper_shadow + bar.lower_shadow) > bar.body * 3.0:
            hits.append(
                PatternHit(
                    pattern_id="doji",
                    start_offset=offset,
                    confirmed_offset=offset,
                    confirmed_date=bar.iso_date,
                    pre_trend=pre_trend,
                )
            )

        # Decimal-exact OHLC geometry for strict/inclusive boundary ratios
        d_o = _decimal_from_float(bar.open)
        d_h = _decimal_from_float(bar.high)
        d_l = _decimal_from_float(bar.low)
        d_c = _decimal_from_float(bar.close)
        if d_o is None or d_h is None or d_l is None or d_c is None:
            continue
        d_body = abs(d_c - d_o)
        d_upper = d_h - max(d_o, d_c)
        d_lower = min(d_o, d_c) - d_l

        # Hammer (falling) / Hanging Man (rising): strict L > 2B and U < 0.5B
        if d_body > 0 and d_lower > d_body * Decimal("2") and d_upper * Decimal("2") < d_body:
            if pre_trend == "falling":
                hits.append(
                    PatternHit(
                        pattern_id="hammer",
                        start_offset=offset,
                        confirmed_offset=offset,
                        confirmed_date=bar.iso_date,
                        pre_trend=pre_trend,
                    )
                )
            elif pre_trend == "rising":
                hits.append(
                    PatternHit(
                        pattern_id="hanging_man",
                        start_offset=offset,
                        confirmed_offset=offset,
                        confirmed_date=bar.iso_date,
                        pre_trend=pre_trend,
                    )
                )

        # Inverted Hammer (falling) / Shooting Star (rising): strict U > 2B and L < 0.5B
        if d_body > 0 and d_upper > d_body * Decimal("2") and d_lower * Decimal("2") < d_body:
            if pre_trend == "falling":
                hits.append(
                    PatternHit(
                        pattern_id="inverted_hammer",
                        start_offset=offset,
                        confirmed_offset=offset,
                        confirmed_date=bar.iso_date,
                        pre_trend=pre_trend,
                    )
                )
            elif pre_trend == "rising":
                hits.append(
                    PatternHit(
                        pattern_id="shooting_star",
                        start_offset=offset,
                        confirmed_offset=offset,
                        confirmed_date=bar.iso_date,
                        pre_trend=pre_trend,
                    )
                )

        # Large bullish / bearish (requires avg_body)
        if avg_body is not None and bar.body > avg_body * 2.5:
            if bar.close > bar.open:
                hits.append(
                    PatternHit(
                        pattern_id="large_bullish",
                        start_offset=offset,
                        confirmed_offset=offset,
                        confirmed_date=bar.iso_date,
                        pre_trend=pre_trend,
                    )
                )
            elif bar.close < bar.open:
                hits.append(
                    PatternHit(
                        pattern_id="large_bearish",
                        start_offset=offset,
                        confirmed_offset=offset,
                        confirmed_date=bar.iso_date,
                        pre_trend=pre_trend,
                    )
                )

    # --- 2. Multi-candle patterns: terminal offsets -1 and 0 ---
    # Agent projection filters multi-candle hits to confirmed_offset == 0 (legacy parity),
    # while report projection accepts both -1 and 0 (two completed sessions).
    multi_start = max(scan_start, n - 2)
    for i in range(multi_start, n):
        confirm_offset = -(n - 1 - i)
        bar_c = bars[i]
        if not bar_c.valid:
            continue

        avg_body = _causal_avg_body(bars, i, scan_days)

        # 3-candle formations: Morning Star, Evening Star, Three White Soldiers, Three Black Crows
        if i - 2 >= scan_start and bars[i - 2].valid and bars[i - 1].valid:
            bar_a = bars[i - 2]
            bar_b = bars[i - 1]
            pre_3 = _classify_pre_trend(bars, i - 2)
            start_offset_3 = -(n - 1 - (i - 2))

            if avg_body is not None:
                # Morning Star
                if (
                    bar_a.close < bar_a.open
                    and bar_a.body > avg_body * 1.5
                    and bar_b.body < avg_body * 0.4
                    and bar_c.close > bar_c.open
                    and bar_c.body > avg_body * 1.5
                    and bar_c.close > (bar_a.open + bar_a.close) / 2.0
                ):
                    hits.append(
                        PatternHit(
                            pattern_id="morning_star",
                            start_offset=start_offset_3,
                            confirmed_offset=confirm_offset,
                            confirmed_date=bar_c.iso_date,
                            pre_trend=pre_3,
                        )
                    )

                # Evening Star
                if (
                    bar_a.close > bar_a.open
                    and bar_a.body > avg_body * 1.5
                    and bar_b.body < avg_body * 0.4
                    and bar_c.close < bar_c.open
                    and bar_c.body > avg_body * 1.5
                    and bar_c.close < (bar_a.open + bar_a.close) / 2.0
                ):
                    hits.append(
                        PatternHit(
                            pattern_id="evening_star",
                            start_offset=start_offset_3,
                            confirmed_offset=confirm_offset,
                            confirmed_date=bar_c.iso_date,
                            pre_trend=pre_3,
                        )
                    )

                def _soldier_crow_bar_ok(b: _Bar, *, bullish: bool) -> bool:
                    bo = _decimal_from_float(b.open)
                    bh = _decimal_from_float(b.high)
                    bl = _decimal_from_float(b.low)
                    bc = _decimal_from_float(b.close)
                    if bo is None or bh is None or bl is None or bc is None:
                        return False
                    if bullish and not (bc > bo):
                        return False
                    if not bullish and not (bc < bo):
                        return False
                    b_body = abs(bc - bo)
                    b_range = bh - bl
                    if b_range <= 0:
                        return False
                    if float(b_body) < avg_body and not math.isclose(float(b_body), avg_body, rel_tol=1e-9, abs_tol=1e-12):
                        return False
                    if b_body * Decimal("10") < b_range * Decimal("6"):
                        return False
                    if bullish:
                        b_upper = bh - bc
                        return b_upper * Decimal("2") <= b_body
                    b_lower = bc - bl
                    return b_lower * Decimal("2") <= b_body

                # Three White Soldiers
                if (
                    pre_3 == "falling"
                    and all(_soldier_crow_bar_ok(b, bullish=True) for b in (bar_a, bar_b, bar_c))
                    and bar_a.close < bar_b.close < bar_c.close
                    and bar_a.open <= bar_b.open <= bar_a.close
                    and bar_b.open <= bar_c.open <= bar_b.close
                ):
                    hits.append(
                        PatternHit(
                            pattern_id="three_white_soldiers",
                            start_offset=start_offset_3,
                            confirmed_offset=confirm_offset,
                            confirmed_date=bar_c.iso_date,
                            pre_trend=pre_3,
                        )
                    )

                # Three Black Crows
                if (
                    pre_3 == "rising"
                    and all(_soldier_crow_bar_ok(b, bullish=False) for b in (bar_a, bar_b, bar_c))
                    and bar_a.close > bar_b.close > bar_c.close
                    and bar_a.close <= bar_b.open <= bar_a.open
                    and bar_b.close <= bar_c.open <= bar_b.open
                ):
                    hits.append(
                        PatternHit(
                            pattern_id="three_black_crows",
                            start_offset=start_offset_3,
                            confirmed_offset=confirm_offset,
                            confirmed_date=bar_c.iso_date,
                            pre_trend=pre_3,
                        )
                    )

        # 2-candle formations: Bullish / Bearish Engulfing
        if i - 1 >= scan_start and bars[i - 1].valid:
            bar_prev = bars[i - 1]
            pre_2 = _classify_pre_trend(bars, i - 1)
            start_offset_2 = -(n - 1 - (i - 1))

            if (
                bar_c.close > bar_c.open
                and bar_prev.close < bar_prev.open
                and bar_c.open < bar_prev.close
                and bar_c.close > bar_prev.open
            ):
                hits.append(
                    PatternHit(
                        pattern_id="bullish_engulfing",
                        start_offset=start_offset_2,
                        confirmed_offset=confirm_offset,
                        confirmed_date=bar_c.iso_date,
                        pre_trend=pre_2,
                    )
                )
            elif (
                bar_c.close < bar_c.open
                and bar_prev.close > bar_prev.open
                and bar_c.open > bar_prev.close
                and bar_c.close < bar_prev.open
            ):
                hits.append(
                    PatternHit(
                        pattern_id="bearish_engulfing",
                        start_offset=start_offset_2,
                        confirmed_offset=confirm_offset,
                        confirmed_date=bar_c.iso_date,
                        pre_trend=pre_2,
                    )
                )

    # --- 3. Confirmed Double Bottom: confirmation offsets -1 and 0 ---
    db_candidates = [idx for idx in (n - 2, n - 1) if idx >= scan_start]
    for confirm_idx in db_candidates:
        pair = _detect_double_bottom_at(bars, confirm_idx=confirm_idx, window_len=scan_days)
        if pair is not None:
            confirm_offset = -(n - 1 - confirm_idx)
            hits.append(
                PatternHit(
                    pattern_id="double_bottom",
                    start_offset=-(n - 1 - pair[0]),
                    confirmed_offset=confirm_offset,
                    confirmed_date=bars[confirm_idx].iso_date,
                    pre_trend="unknown",
                )
            )

    return tuple(hits)


def to_agent_patterns(hits: Sequence[PatternHit]) -> List[Dict[str, Any]]:
    """Project pure hits into legacy Agent/MCP ``analyze_pattern`` dictionaries."""
    projected: List[Dict[str, Any]] = []
    for hit in hits:
        spec = PATTERN_CATALOG.get(hit.pattern_id)
        if spec is None:
            continue
        if hit.pattern_id in _MULTI_PATTERN_IDS:
            # Preserve existing Agent multi-candle behavior (terminal bar only, start offset).
            if hit.confirmed_offset != 0:
                continue
            day_offset = hit.start_offset
        elif hit.pattern_id == "double_bottom":
            if hit.confirmed_offset not in (-1, 0):
                continue
            day_offset = hit.confirmed_offset
        else:
            if hit.confirmed_offset not in (-2, -1, 0):
                continue
            day_offset = hit.confirmed_offset

        projected.append(
            {
                "pattern": spec.agent_name,
                "type": spec.agent_type,
                "day_offset": day_offset,
                "strength": spec.agent_strength,
                "desc": spec.agent_desc,
            }
        )
    return projected


def select_report_patterns(
    hits: Sequence[PatternHit],
    *,
    max_patterns: int = REPORT_MAX_PATTERNS,
) -> List[Dict[str, str]]:
    """Select up to ``max_patterns`` compact canonical report records from pure hits.

    Canonical stored schema (4 machine fields only — localized text is derived from catalog):
    ``{"pattern_id", "direction", "strength", "confirmed_date"}``.
    """
    best_by_id: Dict[str, PatternHit] = {}
    for hit in hits:
        spec = PATTERN_CATALOG.get(hit.pattern_id)
        if spec is None or not spec.report_eligible:
            continue
        if hit.confirmed_offset not in (-1, 0):
            continue
        if parse_strict_iso_date(hit.confirmed_date) is None:
            continue
        if spec.report_pre_trend is not None and hit.pre_trend != spec.report_pre_trend:
            continue

        existing = best_by_id.get(hit.pattern_id)
        if existing is None or hit.confirmed_offset > existing.confirmed_offset:
            best_by_id[hit.pattern_id] = hit

    ranked = sorted(
        best_by_id.values(),
        key=lambda h: (
            -h.confirmed_offset,
            -_STRENGTH_RANK.get(PATTERN_CATALOG[h.pattern_id].strength, 0),
            -PATTERN_CATALOG[h.pattern_id].formation_rank,
            h.pattern_id,
        ),
    )

    limit = max(0, int(max_patterns))
    output: List[Dict[str, str]] = []
    for hit in ranked[:limit]:
        spec = PATTERN_CATALOG[hit.pattern_id]
        output.append(
            {
                "pattern_id": spec.pattern_id,
                "direction": spec.direction,
                "strength": spec.strength,
                "confirmed_date": str(hit.confirmed_date),
            }
        )
    return output
