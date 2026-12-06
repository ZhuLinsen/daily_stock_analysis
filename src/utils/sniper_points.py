# -*- coding: utf-8 -*-
"""Helpers for parsing report sniper-point price values."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Tuple


SNIPER_KEYS = ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")

_EMPTY_SNIPER_TOKENS = frozenset({"", "-", "—", "--", "N/A", "n/a", "none", "null", "暂无"})
_THOUSANDS_COMMA_RE = re.compile(r"(?<=\d)[,，](?=\d{3}(?!\d))")
_NUMBER_TOKEN_RE = re.compile(r"(?<![.\d])\d+(?:\.\d+)?")
_PAREN_GROUP_RE = re.compile(r"[（(][^（）()]*[）)]")

_INDICATOR_PREFIX_RE = re.compile(
    r"(?<![A-Za-z])(?:MA|EMA|SMA|WMA|BOLL|RSI|KDJ|MACD|WR|BIAS|CCI|ATR|T\+|M)"
    r"(?:\s*\d+\s*[/／]\s*)*\s*$",
    re.IGNORECASE,
)
_INDICATOR_THRESHOLD_PREFIX_RE = re.compile(
    r"(?<![A-Za-z])(?:RSI|CCI|WR|KDJ|BIAS)\d*\s*(?:[<>=≤≥]|低于|小于|高于|大于|below|above|under|over)\s*$",
    re.IGNORECASE,
)
_UNARY_MINUS_PREFIX_RE = re.compile(r"(?:^|[\s:：=<>≤≥(（,，;；])[-−]$")
_PERCENT_PREFIX_RE = re.compile(r"百分之\s*(?:约|約)?\s*$")
_ORDINAL_PREFIX_RE = re.compile(r"第\s*$")
_PERCENT_OR_NON_PRICE_SUFFIX_RE = re.compile(
    r"^\s*(?:[%％]|percent(?:age)?\b|pct\b|bps?\b|퍼센트|"
    r"倍|批|次|档|份|笔|步|个交易日|日均线|日线|根\s*K线|"
    r"(?:trading\s+)?days?\b|weeks?\b|months?\b|years?\b|times?\b|x\b|"
    r"tranches?\b|batches?\b|lots?\b|steps?\b|parts?\b)",
    re.IGNORECASE,
)
_CURRENT_PRICE_PREFIX_RE = re.compile(
    r"(?:(?:current|latest|last|market)\s+price|当前价(?:格)?|目前价(?:格)?|现价)"
    r"\s*(?:is|of|at|为|是|在|约|大约)?\s*[:：]?\s*(?:about|around|approx(?:imately)?|约|大约)?\s*"
    r"(?:(?:(?:HK|US|NT|AU|A)\$|[¥￥$₩€£]|(?<![A-Za-z])(?:AUD|USD|HKD|CNY|RMB|JPY|KRW|TWD|EUR|GBP)\b)\s*)?$",
    re.IGNORECASE,
)
_CURRENCY_PREFIX_RE = re.compile(
    r"(?:(?:HK|US|NT|AU|A)\$|[¥￥$₩€£]|(?<![A-Za-z])(?:AUD|USD|HKD|CNY|RMB|JPY|KRW|TWD|EUR|GBP)\b)\s*$",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"^\s*(?:(?:AUD|USD|HKD|CNY|RMB|JPY|KRW|TWD|EUR|GBP)\b|"
    r"港元|港币|港幣|美元|美金|澳元|澳币|日元|日圓|韩元|韓元|新台币|新臺幣|台币|臺幣|人民币|元|円|원|"
    r"dollars?\b)",
    re.IGNORECASE,
)
_RATIO_SPAN_RE = re.compile(r"(?<![A-Za-z.\d])\d+(?:\.\d+)?\s*[:：/／]\s*\d+(?:\.\d+)?")
_RATIO_CONTEXT_RE = re.compile(
    r"(?:R\s*/\s*R|risk\s*[-/]?\s*reward|reward\s*[-/]?\s*risk|ratio|回报比|收益比|盈亏比|比率|손익비)",
    re.IGNORECASE,
)


def _is_ratio_member(segment: str, start: int, end: int) -> bool:
    for match in _RATIO_SPAN_RE.finditer(segment):
        m_start, m_end = match.span()
        if start < m_start or end > m_end:
            continue
        if _INDICATOR_PREFIX_RE.search(segment[:m_start]):
            continue
        if _CURRENCY_PREFIX_RE.search(segment[:m_start]) or _CURRENCY_SUFFIX_RE.match(segment[m_end:]):
            continue
        sep = ":" if ":" in match.group() or "：" in match.group() else "/"
        window = segment[max(0, m_start - 24):min(len(segment), m_end + 24)]
        if sep == ":" or _RATIO_CONTEXT_RE.search(window):
            return True
    return False


def _extract_candidates(segment: str) -> Tuple[List[float], List[float]]:
    currency_tagged: List[float] = []
    plain: List[float] = []

    for match in _NUMBER_TOKEN_RE.finditer(segment):
        start, end = match.span()
        prefix = segment[:start]
        suffix = segment[end:]

        if _UNARY_MINUS_PREFIX_RE.search(prefix):
            continue
        if _INDICATOR_PREFIX_RE.search(prefix) or _INDICATOR_THRESHOLD_PREFIX_RE.search(prefix):
            continue
        if _PERCENT_PREFIX_RE.search(prefix) or _ORDINAL_PREFIX_RE.search(prefix) or _PERCENT_OR_NON_PRICE_SUFFIX_RE.match(suffix):
            continue
        if _CURRENT_PRICE_PREFIX_RE.search(prefix):
            continue
        if _is_ratio_member(segment, start, end):
            continue

        try:
            parsed = float(match.group())
        except ValueError:
            continue
        if not math.isfinite(parsed) or parsed <= 0:
            continue

        has_currency = bool(_CURRENCY_PREFIX_RE.search(prefix) or _CURRENCY_SUFFIX_RE.match(suffix))
        if not has_currency:
            # Propagate currency prefix/suffix across tight price ranges like "$170-172" or "102.10-103.00元"
            range_left = re.search(r"(\d+(?:\.\d+)?)\s*[-~～/]\s*$", prefix)
            if range_left and _CURRENCY_PREFIX_RE.search(prefix[:range_left.start()]):
                has_currency = True
            range_right = re.match(r"^\s*[-~～/]\s*(\d+(?:\.\d+)?)", suffix)
            if range_right and _CURRENCY_SUFFIX_RE.match(suffix[range_right.end():]):
                has_currency = True

        if has_currency:
            currency_tagged.append(parsed)
        else:
            plain.append(parsed)

    return currency_tagged, plain


def parse_sniper_value(value: Any) -> Optional[float]:
    """Parse a sniper point value from report text into a positive price."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) and parsed > 0 else None

    text = _THOUSANDS_COMMA_RE.sub("", str(value).strip())
    if text in _EMPTY_SNIPER_TOKENS:
        return None

    try:
        parsed = float(text)
        return parsed if math.isfinite(parsed) and parsed > 0 else None
    except ValueError:
        pass

    stripped_main = _PAREN_GROUP_RE.sub(" ", text)
    # Also strip trailing unclosed parenthesis note if present
    for paren_char in ("(", "（"):
        pos = stripped_main.find(paren_char)
        if pos != -1:
            stripped_main = stripped_main[:pos]
    stripped_main = stripped_main.strip()

    main_currency: List[float] = []
    main_plain: List[float] = []
    if stripped_main:
        main_currency, main_plain = _extract_candidates(stripped_main)
        if main_currency:
            return main_currency[-1]

    # Prefer explicit currency-tagged prices anywhere in the full text (including
    # parenthesized notes such as "跌破前低（48元），分2批退出") over plain numbers
    # outside parentheses.
    full_currency, full_plain = _extract_candidates(text)
    if full_currency:
        return full_currency[-1]
    if main_plain:
        return main_plain[-1]
    if full_plain:
        return full_plain[-1]
    return None


def extract_sniper_points(result: Any) -> Dict[str, Optional[float]]:
    """Extract normalized sniper-point prices from a completed analysis result."""

    raw_points: Mapping[str, Any] = {}

    if hasattr(result, "get_sniper_points"):
        candidate = result.get_sniper_points() or {}
        if isinstance(candidate, Mapping):
            raw_points = candidate

    if not _has_any_sniper_value(raw_points):
        dashboard = getattr(result, "dashboard", None)
        if isinstance(dashboard, Mapping):
            raw_points = find_sniper_points(dashboard) or raw_points

    if not _has_any_sniper_value(raw_points):
        raw_response = getattr(result, "raw_response", None)
        if isinstance(raw_response, Mapping):
            raw_points = find_sniper_points(raw_response) or raw_points

    return {key: parse_sniper_value(raw_points.get(key)) for key in SNIPER_KEYS}


def _has_any_sniper_value(points: Mapping[str, Any]) -> bool:
    return any(points.get(key) not in (None, "") for key in SNIPER_KEYS)


def find_sniper_points(data: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    if not isinstance(data, Mapping):
        return None

    if any(key in data for key in SNIPER_KEYS):
        return data

    sniper_points = data.get("sniper_points")
    if isinstance(sniper_points, Mapping) and sniper_points:
        return sniper_points

    battle_plan = data.get("battle_plan")
    if isinstance(battle_plan, Mapping):
        sniper_points = battle_plan.get("sniper_points")
        if isinstance(sniper_points, Mapping) and sniper_points:
            return sniper_points

    inner_dashboard = data.get("dashboard")
    if isinstance(inner_dashboard, Mapping):
        found = find_sniper_points(inner_dashboard)
        if found:
            return found

    return None
