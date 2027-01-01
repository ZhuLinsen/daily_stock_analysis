# -*- coding: utf-8 -*-
"""Backtesting evaluation engine (pure logic).

This module is intentionally DB-agnostic: it operates on plain values or
objects that look like daily OHLC bars.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence


OVERALL_SENTINEL_CODE = "__overall__"
_LEGACY_PRE_V1_2_VERSIONS = frozenset({"v1", "1", "1.0", "v1.1", "1.1"})


class DailyBarLike(Protocol):
    """Protocol for objects representing a daily OHLC bar."""

    date: date
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]


class BacktestResultLike(Protocol):
    """Protocol for objects that behave like a stored BacktestResult."""

    eval_status: str
    position_recommendation: Optional[str]
    outcome: Optional[str]
    direction_correct: Optional[bool]
    stock_return_pct: Optional[float]
    simulated_return_pct: Optional[float]
    hit_stop_loss: Optional[bool]
    hit_take_profit: Optional[bool]
    first_hit: Optional[str]
    first_hit_trading_days: Optional[int]
    operation_advice: Optional[str]


@dataclass(frozen=True)
class EvaluationConfig:
    eval_window_days: int
    neutral_band_pct: float = 2.0
    engine_version: str = "v1.2"


class BacktestEngine:
    """Long-only daily-bar backtesting engine."""

    @staticmethod
    def uses_v1_2_semantics(engine_version: Optional[str]) -> bool:
        """Return False for explicit legacy v1/v1.1 engines to preserve version parity."""
        if engine_version is None:
            return True
        normalized = str(engine_version).strip().lower()
        if not normalized:
            return True
        return normalized not in _LEGACY_PRE_V1_2_VERSIONS

    # Operation advice keywords (Chinese + English + Korean)
    _BULLISH_KEYWORDS = (
        "买入",
        "加仓",
        "强烈买入",
        "增持",
        "建仓",
        "strong buy",
        "buy",
        "add",
        "매수",
    )
    _BEARISH_KEYWORDS = (
        "卖出",
        "减仓",
        "强烈卖出",
        "清仓",
        "strong sell",
        "sell",
        "reduce",
        "비중축소",
        "비중 축소",
        "매도",
    )
    _HOLD_KEYWORDS = (
        "持有",
        "震荡观望",
        "洗盘观察",
        "持有观察",
        "hold",
        "range-bound watch",
        "shakeout watch",
        "hold and watch",
        "보유",
        "박스권 관망",
        "흔들기 관찰",
    )
    _WAIT_KEYWORDS = (
        "观望",
        "等待",
        "wait",
        "관망",
    )

    # Korean market-state terms that contain an action keyword but are not recommendations.
    _KOREAN_NON_ACTION_TERMS = (
        "과매수",
        "과매도",
        "매수세",
        "매도세",
        "순매수",
        "순매도",
        "공매도",
    )

    # Cash-like objects of a Korean hold phrase; holding them is not a stock position.
    _KOREAN_CASH_OBJECTS = (
        "현금",
        "예수금",
    )

    # Korean action modifiers and explicit conditional endings before an action.
    _KOREAN_ACTION_MODIFIERS = (
        "적극",
        "추가",
        "분할",
        "전량",
        "손절",
        "무조건",
        "즉시",
        "반드시",
        "일부",
        "절반",
        "전부",
        "대부분",
    )
    # Lexical words ending in 시/면/때/경우 that are not conditional markers.
    _KOREAN_NON_CONDITIONAL_WORDS = (
        "수시",
        "일시",
        "동시",
        "상시",
        "잠시",
        "다시",
        "역시",
        "실시",
        "예시",
        "명시",
        "지시",
        "제시",
        "반면",
        "화면",
        "장면",
        "표면",
        "평면",
        "측면",
        "전면",
        "후면",
        "내면",
        "외면",
        "안면",
        "단면",
        "이면",
        "당시",
        "무시",
        "공시",
        "평상시",
        "평시",
        "전시",
        "임시",
        "정시",
        "원시",
        "도시",
        "그당시",
        "어쩌면",
        "그러면",
        "그렇다면",
        "아니면",
        "저러면",
        "이러면",
        "맞면",
        "뒷면",
        "윗면",
        "아랫면",
        "옆면",
        "겉면",
        "속면",
    )
    _KOREAN_CONDITIONAL_END = re.compile(
        r"(?:(?:^|\s)(?:시|때|경우)|[가-힣]+(?:면|시|때|경우))"
        r"(?:에는|에도|에만|엔|에|는|도|만)?$"
    )

    # Light verbs/nouns whose negation directly applies to the preceding action.
    _KOREAN_NEGATION_CARRIERS = (
        "추천",
        "권장",
        "고려",
        "검토",
        "주문",
    )

    # Negation prefixes (trailing spaces stripped for suffix-matching against prefix text).
    # English patterns include trailing space in their canonical form; rstrip is
    # applied during matching so "do not" matches prefix "do not " or "do not".
    _NEGATION_PATTERNS = (
        "not", "don't", "do not", "no", "never", "avoid",  # English
        "不要", "不", "别", "勿", "没有",  # Chinese
    )

    _NEGATION_CONNECTOR_WORDS = (
        "建议",
        "应",
        "应当",
        "宜",
        "先",
        "再",
        "暂",
        "不必",
        "必须",
        "无需",
    )

    @classmethod
    def infer_direction_expected(cls, operation_advice: Optional[str]) -> str:
        """Infer expected direction: up/down/not_down/flat."""
        text = cls._normalize_text(operation_advice)
        if cls._matches_intent(text, cls._BEARISH_KEYWORDS):
            return "down"
        if cls._first_intent_position(text, cls._WAIT_KEYWORDS) is not None:
            wait_pos = cls._first_intent_position(text, cls._WAIT_KEYWORDS)
            bullish_pos = cls._first_intent_position(text, cls._BULLISH_KEYWORDS)
            hold_pos = cls._first_intent_position(text, cls._HOLD_KEYWORDS)
            if (bullish_pos is None or wait_pos < bullish_pos) and (
                hold_pos is None or wait_pos < hold_pos
            ):
                return "flat"
        if cls._matches_intent(text, cls._BULLISH_KEYWORDS):
            return "up"
        if cls._matches_intent(text, cls._HOLD_KEYWORDS):
            return "not_down"
        if cls._matches_intent(text, cls._WAIT_KEYWORDS):
            return "flat"
        return "flat"

    @classmethod
    def infer_position_recommendation(cls, operation_advice: Optional[str]) -> str:
        """Infer recommended position: long/cash (long-only system).

        Priority: bearish/wait -> cash, bullish/hold -> long, unrecognized -> cash.
        """
        text = cls._normalize_text(operation_advice)
        if cls._matches_intent(text, cls._BEARISH_KEYWORDS):
            return "cash"
        wait_pos = cls._first_intent_position(text, cls._WAIT_KEYWORDS)
        if wait_pos is not None:
            bullish_pos = cls._first_intent_position(text, cls._BULLISH_KEYWORDS)
            hold_pos = cls._first_intent_position(text, cls._HOLD_KEYWORDS)
            if (bullish_pos is None or wait_pos < bullish_pos) and (
                hold_pos is None or wait_pos < hold_pos
            ):
                return "cash"
        if cls._matches_intent(text, cls._BULLISH_KEYWORDS) or cls._matches_intent(text, cls._HOLD_KEYWORDS):
            return "long"
        if cls._matches_intent(text, cls._WAIT_KEYWORDS):
            return "cash"
        return "cash"

    @classmethod
    def evaluate_single(
        cls,
        *,
        operation_advice: Optional[str],
        analysis_date: date,
        start_price: float,
        forward_bars: Sequence[DailyBarLike],
        stop_loss: Optional[float],
        take_profit: Optional[float],
        config: EvaluationConfig,
    ) -> Dict[str, Any]:
        """Evaluate one historical analysis against forward daily bars.

        Notes:
        - Daily bars cannot determine intraday ordering. If stop-loss and
          take-profit are both touched in the same bar, v1.2 semantics can
          still resolve the order from a usable open that gaps outside the
          target range. When the open is between both targets, unavailable,
          or the evaluation uses legacy v1 semantics, we record
          first_hit="ambiguous" and assume stop-loss first for simulated exit.
        - Targets invalid relative to start_price retain direction evaluation
          but have no simulated return or applicable target-hit flags.
        """

        if start_price is None or start_price <= 0:
            return {
                "analysis_date": analysis_date,
                "operation_advice": operation_advice,
                "position_recommendation": cls.infer_position_recommendation(operation_advice),
                "direction_expected": cls.infer_direction_expected(operation_advice),
                "eval_status": "error",
            }

        eval_days = int(config.eval_window_days)
        if eval_days <= 0:
            raise ValueError("eval_window_days must be positive")

        if len(forward_bars) < eval_days:
            return {
                "analysis_date": analysis_date,
                "operation_advice": operation_advice,
                "position_recommendation": cls.infer_position_recommendation(operation_advice),
                "direction_expected": cls.infer_direction_expected(operation_advice),
                "eval_status": "insufficient_data",
                "eval_window_days": eval_days,
            }

        window_bars = list(forward_bars[:eval_days])
        end_close = window_bars[-1].close
        highs = [b.high for b in window_bars if b.high is not None]
        lows = [b.low for b in window_bars if b.low is not None]
        max_high = max(highs) if highs else None
        min_low = min(lows) if lows else None

        stock_return_pct: Optional[float]
        if end_close is None:
            stock_return_pct = None
        else:
            stock_return_pct = (end_close - start_price) / start_price * 100

        direction_expected = cls.infer_direction_expected(operation_advice)
        position = cls.infer_position_recommendation(operation_advice)

        outcome, direction_correct = cls._classify_outcome(
            stock_return_pct=stock_return_pct,
            direction_expected=direction_expected,
            neutral_band_pct=config.neutral_band_pct,
        )

        (
            hit_stop_loss,
            hit_take_profit,
            first_hit,
            first_hit_date,
            first_hit_days,
            simulated_exit_price,
            simulated_exit_reason,
        ) = cls._evaluate_targets(
            position=position,
            start_price=start_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            window_bars=window_bars,
            end_close=end_close,
            use_gap_open_stop_fill=cls.uses_v1_2_semantics(config.engine_version),
        )

        simulated_entry_price = start_price if position == "long" else None
        simulated_return_pct: Optional[float]
        if position != "long":
            simulated_return_pct = 0.0
        elif simulated_exit_price is None:
            simulated_return_pct = None
        else:
            simulated_return_pct = (simulated_exit_price - start_price) / start_price * 100

        return {
            "analysis_date": analysis_date,
            "eval_window_days": eval_days,
            "engine_version": config.engine_version,
            "eval_status": "completed",
            "operation_advice": operation_advice,
            "position_recommendation": position,
            "start_price": start_price,
            "end_close": end_close,
            "max_high": max_high,
            "min_low": min_low,
            "stock_return_pct": stock_return_pct,
            "direction_expected": direction_expected,
            "direction_correct": direction_correct,
            "outcome": outcome,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "hit_stop_loss": hit_stop_loss,
            "hit_take_profit": hit_take_profit,
            "first_hit": first_hit,
            "first_hit_date": first_hit_date,
            "first_hit_trading_days": first_hit_days,
            "simulated_entry_price": simulated_entry_price,
            "simulated_exit_price": simulated_exit_price,
            "simulated_exit_reason": simulated_exit_reason,
            "simulated_return_pct": simulated_return_pct,
        }

    @classmethod
    def evaluate_decision_signal(
        cls,
        *,
        direction_expected: str,
        anchor_date: date,
        start_price: float,
        forward_bars: Sequence[DailyBarLike],
        config: EvaluationConfig,
    ) -> Dict[str, Any]:
        """Evaluate a structured DecisionSignal action without text inference."""

        start_price_value = cls._finite_optional_float(start_price)
        if start_price_value is None or start_price_value <= 0:
            return {
                "anchor_date": anchor_date,
                "direction_expected": direction_expected,
                "eval_status": "unable",
                "unable_reason": "invalid_anchor_price",
            }

        eval_days = int(config.eval_window_days)
        if eval_days <= 0:
            raise ValueError("eval_window_days must be positive")

        if len(forward_bars) < eval_days:
            return {
                "anchor_date": anchor_date,
                "eval_window_days": eval_days,
                "engine_version": config.engine_version,
                "direction_expected": direction_expected,
                "eval_status": "unable",
                "unable_reason": "insufficient_forward_bars",
            }

        window_bars = list(forward_bars[:eval_days])
        raw_end_close = window_bars[-1].close
        end_close = cls._finite_optional_float(raw_end_close)
        highs: List[float] = []
        lows: List[float] = []
        for bar in window_bars:
            high = cls._finite_optional_float(bar.high)
            low = cls._finite_optional_float(bar.low)
            if high is not None:
                highs.append(high)
            if low is not None:
                lows.append(low)
        max_high = max(highs) if highs else None
        min_low = min(lows) if lows else None

        stock_return_pct: Optional[float]
        if end_close is None:
            stock_return_pct = None
        else:
            stock_return_pct = (end_close - start_price_value) / start_price_value * 100

        outcome, direction_correct = cls._classify_signal_outcome(
            stock_return_pct=stock_return_pct,
            direction_expected=direction_expected,
            neutral_band_pct=config.neutral_band_pct,
        )

        if stock_return_pct is None:
            return {
                "anchor_date": anchor_date,
                "eval_window_days": eval_days,
                "engine_version": config.engine_version,
                "direction_expected": direction_expected,
                "eval_status": "unable",
                "unable_reason": "missing_end_close" if raw_end_close is None else "invalid_end_close",
                "start_price": start_price_value,
                "end_close": end_close,
                "max_high": max_high,
                "min_low": min_low,
            }

        return {
            "anchor_date": anchor_date,
            "eval_window_days": eval_days,
            "engine_version": config.engine_version,
            "eval_status": "completed",
            "direction_expected": direction_expected,
            "direction_correct": direction_correct,
            "outcome": outcome,
            "start_price": start_price_value,
            "end_close": end_close,
            "max_high": max_high,
            "min_low": min_low,
            "stock_return_pct": stock_return_pct,
        }

    @classmethod
    def compute_summary(
        cls,
        *,
        results: Iterable[BacktestResultLike],
        scope: str,
        code: Optional[str],
        eval_window_days: int,
        engine_version: str,
    ) -> Dict[str, Any]:
        """Aggregate BacktestResult rows into summary metrics."""
        results_list = list(results)

        total = len(results_list)
        completed = [r for r in results_list if (r.eval_status or "") == "completed"]
        insufficient_count = sum(1 for r in results_list if (r.eval_status or "") == "insufficient_data")

        long_count = sum(1 for r in completed if (r.position_recommendation or "") == "long")
        cash_count = sum(1 for r in completed if (r.position_recommendation or "") == "cash")

        win_count = sum(1 for r in completed if (r.outcome or "") == "win")
        loss_count = sum(1 for r in completed if (r.outcome or "") == "loss")
        neutral_count = sum(1 for r in completed if (r.outcome or "") == "neutral")

        direction_denominator = sum(1 for r in completed if r.direction_correct is not None)
        direction_numerator = sum(1 for r in completed if r.direction_correct is True)
        direction_accuracy_pct = (
            round(direction_numerator / direction_denominator * 100, 2) if direction_denominator else None
        )

        win_loss_denominator = win_count + loss_count
        win_rate_pct = round(win_count / win_loss_denominator * 100, 2) if win_loss_denominator else None
        neutral_rate_pct = round(neutral_count / len(completed) * 100, 2) if completed else None

        avg_stock_return_pct = cls._average([r.stock_return_pct for r in completed])
        avg_simulated_return_pct = cls._average([r.simulated_return_pct for r in completed])

        stop_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long" and r.hit_stop_loss is not None
        ]
        stop_loss_trigger_rate = (
            round(sum(1 for r in stop_applicable if r.hit_stop_loss is True) / len(stop_applicable) * 100, 2)
            if stop_applicable
            else None
        )

        take_profit_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long" and r.hit_take_profit is not None
        ]
        take_profit_trigger_rate = (
            round(
                sum(1 for r in take_profit_applicable if r.hit_take_profit is True) / len(take_profit_applicable) * 100,
                2,
            )
            if take_profit_applicable
            else None
        )

        any_target_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long"
            and (r.hit_stop_loss is not None or r.hit_take_profit is not None)
        ]
        ambiguous_rate = (
            round(
                sum(1 for r in any_target_applicable if (r.first_hit or "") == "ambiguous")
                / len(any_target_applicable)
                * 100,
                2,
            )
            if any_target_applicable
            else None
        )
        avg_days_to_first_hit = cls._average(
            [
                float(r.first_hit_trading_days)
                for r in any_target_applicable
                if r.first_hit_trading_days is not None and (r.first_hit or "") in ("stop_loss", "take_profit", "ambiguous")
            ]
        )

        advice_breakdown = cls._compute_advice_breakdown(completed)
        diagnostics = cls._compute_diagnostics(results_list)
        quant_metrics = cls._compute_quant_metrics(
            completed,
            eval_window_days=int(eval_window_days),
            engine_version=engine_version,
        )
        diagnostics["quant_metrics"] = quant_metrics

        return {
            "scope": scope,
            "code": code,
            "eval_window_days": int(eval_window_days),
            "engine_version": engine_version,
            "total_evaluations": total,
            "completed_count": len(completed),
            "insufficient_count": insufficient_count,
            "long_count": long_count,
            "cash_count": cash_count,
            "win_count": win_count,
            "loss_count": loss_count,
            "neutral_count": neutral_count,
            "direction_accuracy_pct": direction_accuracy_pct,
            "win_rate_pct": win_rate_pct,
            "neutral_rate_pct": neutral_rate_pct,
            "avg_stock_return_pct": avg_stock_return_pct,
            "avg_simulated_return_pct": avg_simulated_return_pct,
            "stop_loss_trigger_rate": stop_loss_trigger_rate,
            "take_profit_trigger_rate": take_profit_trigger_rate,
            "ambiguous_rate": ambiguous_rate,
            "avg_days_to_first_hit": avg_days_to_first_hit,
            "advice_breakdown": advice_breakdown,
            "diagnostics": diagnostics,
            "quant_metrics": quant_metrics,
        }

    @staticmethod
    def _normalize_text(value: Optional[str]) -> str:
        return str(value or "").strip().lower()

    @classmethod
    def _matches_intent(cls, text: str, keywords: Sequence[str]) -> bool:
        """Check if text expresses the intent of any keyword, accounting for negation.

        Tier 1: exact match (covers clean labels like "买入", "hold").
        Tier 2: substring match with negation guard.
        Keywords are assumed to be lowercase (matching _normalize_text output).
        """
        return cls._first_intent_position(text, keywords) is not None

    @classmethod
    def _first_intent_position(cls, text: str, keywords: Sequence[str]) -> Optional[int]:
        """Return the earliest match position for intent keywords, or None."""
        if not text:
            return None

        best_pos: Optional[int] = None

        for kw in keywords:
            if not kw:
                continue
            if text == kw:
                return 0

            keyword = kw.lower().strip()
            if not keyword:
                continue

            # Use word-boundary matching for ASCII keywords to avoid
            # false positives such as "watch" matching "wait".
            if bool(re.search(r"[a-z]", keyword)):
                for match in re.finditer(
                    rf"(?<![a-zA-Z0-9_]){re.escape(keyword)}(?![a-zA-Z0-9_])",
                    text,
                ):
                    if not cls._is_negated(text[: match.start()], keyword):
                        pos = match.start()
                        if best_pos is None or pos < best_pos:
                            best_pos = pos
                            break
                    continue

            # For non-ASCII terms (Chinese/Korean), use substring matching to keep
            # natural language phrases like "建议买入"/"분할 매수" effective.
            if re.search(r"[\u4e00-\u9fff\uac00-\ud7a3]", keyword):
                start = 0
                while True:
                    match_idx = text.find(keyword, start)
                    if match_idx < 0:
                        break
                    if cls._is_korean_non_action_term(text, match_idx, keyword):
                        start = match_idx + len(keyword)
                        continue
                    if cls._is_korean_cash_holding(text, match_idx, keyword) or cls._is_korean_price_noun(
                        text, match_idx, keyword
                    ):
                        start = match_idx + len(keyword)
                        continue
                    if (
                        not cls._is_korean_conditional_action(text, match_idx, keyword)
                        and not cls._is_negated(text[:match_idx], keyword)
                        and not cls._is_negated_after(text, match_idx, keyword)
                    ):
                        if best_pos is None or match_idx < best_pos:
                            best_pos = match_idx
                        break
                    start = match_idx + len(keyword)
                continue

        return best_pos

    @classmethod
    def _is_korean_non_action_term(cls, text: str, match_idx: int, keyword: str) -> bool:
        """Return whether a keyword occurrence is part of a Korean market-state term."""
        for term in cls._KOREAN_NON_ACTION_TERMS:
            offset = term.find(keyword)
            if offset >= 0 and match_idx >= offset and text.startswith(term, match_idx - offset):
                return True
        return False

    @classmethod
    def _is_korean_cash_holding(cls, text: str, match_idx: int, keyword: str) -> bool:
        """Holding cash is not the same stance as holding a stock position."""
        if keyword not in cls._HOLD_KEYWORDS:
            return False
        prefix = text[:match_idx]
        return any(
            re.search(
                rf"(?:^|[^\uac00-\ud7a3]){re.escape(term)}(?:은|는|을|를|이|가|도|만)?\s*$",
                prefix,
            )
            for term in cls._KOREAN_CASH_OBJECTS
        )

    @classmethod
    def _is_korean_price_noun(cls, text: str, match_idx: int, keyword: str) -> bool:
        """Treat price labels such as 매수가 95원 as nouns, not immediate actions."""
        if keyword not in ("매수", "매도"):
            return False
        suffix = text[match_idx + len(keyword):]
        match = re.match(r"\s*가(?:격)?", suffix)
        if match is None:
            return False
        if match.group(0).strip().endswith("격"):
            return True
        rest = suffix[match.end():].lstrip()
        if not rest:
            return True
        if rest[0].isdigit():
            return True
        return rest.startswith(("원", "달러", "엔", "이하", "이상", "미만", "초과", "이내"))

    @classmethod
    def _is_negated(cls, prefix: str, keyword: str) -> bool:
        """Check if the prefix text indicates negation for a candidate intent."""
        stripped = prefix.rstrip()
        target = (keyword or "").lower().strip()
        if not target:
            return False

        if any(stripped.endswith(neg) for neg in cls._NEGATION_PATTERNS):
            return True

        if re.search(r"[\uac00-\ud7a3]", target) and re.search(r"(?:^|[^\uac00-\ud7a3])미$", stripped):
            # Korean prefix negation: 미보유 / 미매수.
            return True

        # 限定“否定 + 动作动词”匹配，避免将“条件位否定”误伤核心建议意图。
        lookback = stripped[-12:]
        for neg in cls._NEGATION_PATTERNS:
            if not neg:
                continue
            neg_idx = lookback.rfind(neg)
            if neg_idx < 0:
                continue

            suffix_gap = lookback[neg_idx + len(neg):].strip()
            if not suffix_gap:
                return True
            if any(ch in suffix_gap for ch in "，,。；;:!?！？"):
                continue

            if cls._contains_keyword(suffix_gap, target):
                return True

            # Keep English short-gap behavior where negation words are followed by
            # connector words such as "to" (e.g. "not to sell").
            if not any(ch >= "\u4e00" and ch <= "\u9fff" for ch in suffix_gap):
                if len(suffix_gap) <= 6:
                    return True
                continue

            if cls._is_negation_connector_gap(suffix_gap):
                return True

        return False

    @classmethod
    def _is_korean_conditional_action(cls, text: str, match_idx: int, keyword: str) -> bool:
        """Return whether the action (or its slash action group) is conditional."""
        if not re.search(r"[\uac00-\ud7a3]", keyword):
            return False
        group_start = cls._korean_slash_group_start(text, match_idx, keyword)
        prefix = re.sub(r"[\s,，:：;；]+$", "", text[:group_start])
        while prefix:
            modifier = next(
                (item for item in cls._KOREAN_ACTION_MODIFIERS if prefix.endswith(item)),
                None,
            )
            if modifier is None:
                break
            boundary = prefix[-len(modifier) - 1] if len(prefix) > len(modifier) else ""
            if boundary and not (boundary.isspace() or boundary in ",，:：;；"):
                break
            prefix = prefix[:-len(modifier)].rstrip()
        prefix = re.sub(r"[\s,，:：;；]+$", "", prefix)
        if not prefix:
            return False
        last_word = prefix.rsplit(None, 1)[-1]
        if any(
            re.fullmatch(
                rf"{re.escape(word)}(?:에는|에도|에만|엔|에|는|도|만)?",
                last_word,
            )
            for word in cls._KOREAN_NON_CONDITIONAL_WORDS
        ):
            return False
        return bool(cls._KOREAN_CONDITIONAL_END.search(prefix))

    @classmethod
    def _korean_action_terms(cls) -> tuple[str, ...]:
        terms: list[str] = []
        for group in (
            cls._BULLISH_KEYWORDS,
            cls._BEARISH_KEYWORDS,
            cls._HOLD_KEYWORDS,
            cls._WAIT_KEYWORDS,
        ):
            for term in group:
                normalized = str(term).lower().strip()
                if normalized and re.search(r"[\uac00-\ud7a3]", normalized) and normalized not in terms:
                    terms.append(normalized)
        return tuple(terms)

    @classmethod
    def _is_korean_action_modifier_segment(cls, segment: str) -> bool:
        remaining = segment
        while remaining:
            remaining = remaining.lstrip()
            if not remaining:
                return True
            modifier = next(
                (item for item in cls._KOREAN_ACTION_MODIFIERS if remaining.startswith(item)),
                None,
            )
            if modifier is None:
                return False
            remaining = remaining[len(modifier):]
        return True

    @classmethod
    def _korean_slash_group_start(cls, text: str, match_idx: int, keyword: str) -> int:
        """Move a slash-linked action back to the first action in its group."""
        position = match_idx
        while True:
            slash = text.rfind("/", 0, position)
            if slash < 0:
                return position
            if not cls._is_korean_action_modifier_segment(text[slash + 1:position]):
                return position
            before = text[:slash].rstrip()
            previous = None
            for term in sorted(cls._korean_action_terms(), key=len, reverse=True):
                if not before.endswith(term):
                    continue
                candidate = len(before) - len(term)
                if not cls._is_korean_non_action_term(before, candidate, term):
                    previous = candidate
                    break
            if previous is None:
                return position
            position = previous

    @classmethod
    def _is_korean_replacement_excluded(cls, suffix: str) -> bool:
        """A ``대신`` construction excludes the action before it."""
        return bool(
            re.match(
                r"^\s*(?:은|는|을|를|이|가|도|만)?\s*(?:하는|하기|한|할)?\s*대신"
                r"(?:에|으로|한|하여|해서)?(?=\s|$|[,.;:!?])",
                suffix,
            )
        )

    @classmethod
    def _is_korean_shared_slash_negation(
        cls,
        text: str,
        keyword_start: int,
        keyword: str,
    ) -> bool:
        """Apply a trailing negation to a slash-separated Korean action group."""
        suffix_start = keyword_start + len(keyword)
        suffix = text[suffix_start:]
        boundary = re.search(r"[()\[\]{}.,，。;；:：!?！？\n\r]", suffix)
        if boundary is not None:
            suffix = suffix[:boundary.start()]
        if not re.match(r"\s*/", suffix):
            return False

        action_terms = list(cls._korean_action_terms())
        remaining = suffix
        offset = 0
        last: Optional[tuple[int, str]] = None
        while True:
            slash = re.match(r"\s*/", remaining)
            if slash is None:
                break
            cursor = slash.end()
            while True:
                whitespace = re.match(r"\s+", remaining[cursor:])
                if whitespace is not None:
                    cursor += whitespace.end()
                modifier = None
                for item in cls._KOREAN_ACTION_MODIFIERS:
                    if not remaining.startswith(item, cursor):
                        continue
                    next_idx = cursor + len(item)
                    if next_idx >= len(remaining):
                        continue
                    if remaining[next_idx].isspace() or any(
                        remaining.startswith(term, next_idx) for term in action_terms
                    ):
                        modifier = item
                        break
                if modifier is None:
                    break
                cursor += len(modifier)
            matches = [
                term
                for term in action_terms
                if remaining.startswith(term, cursor)
            ]
            if not matches:
                break
            term = max(matches, key=len)
            last = (offset + cursor, term)
            consumed = cursor + len(term)
            offset += consumed
            remaining = remaining[consumed:]

        if last is None:
            return False
        return cls._is_negated_after(text, suffix_start + last[0], last[1])

    @classmethod
    def _is_negated_after(cls, text: str, keyword_start: int, keyword: str) -> bool:
        """Guard direct Korean postfix negation (e.g. ``매수하지 마세요``).

        Only negation attached to the keyword applies, optionally after an
        object/topic particle, a light verb such as ``추천``, or ``할 수 없``.
        A marker in a later phrase, e.g. the ``금지`` in
        ``매수 추천 추격 금지``, must not cancel the earlier action.
        """
        if not re.search(r"[\uac00-\ud7a3]", keyword):
            return False
        if cls._is_korean_shared_slash_negation(text, keyword_start, keyword):
            return True
        suffix = text[keyword_start + len(keyword): keyword_start + len(keyword) + 16]
        boundary = re.search(r"[()\[\]{}.,，。;；:：!?！？\n\r]", suffix)
        if boundary is not None:
            suffix = suffix[:boundary.start()]
        if cls._is_korean_replacement_excluded(suffix):
            return True
        compact = re.sub(r"\s+", "", suffix)
        particles = {"을", "를", "은", "는", "가", "이", "도"}
        if compact[:1] in particles:
            compact = compact[1:]
        for carrier in cls._KOREAN_NEGATION_CARRIERS:
            if compact.startswith(carrier):
                compact = compact[len(carrier):]
                if compact[:1] in particles:
                    compact = compact[1:]
                break
        if re.match(r"피(?:하|해|한|할|했|함)", compact):
            return True
        return compact.startswith(
            (
                "말고",
                "하지마",
                "하지말",
                "하지않",
                "안해",
                "안하",
                "안함",
                "안됨",
                "안돼",
                "못해",
                "못하",
                "못함",
                "못됨",
                "할수없",
                "불가",
                "불필요",
                "금지",
                "자제",
                "보류",
                "중단",
                "중지",
                "지양",
                "철회",
            )
        )

    @classmethod
    def _contains_keyword(cls, text: str, keyword: str) -> bool:
        """Check whether *keyword* exists in text with intent-aware boundaries."""
        if not text or not keyword:
            return False
        if bool(re.search(r"[a-z]", keyword)):
            return bool(re.search(rf"(?<![a-zA-Z0-9_]){re.escape(keyword)}(?![a-zA-Z0-9_])", text))
        return keyword in text

    @classmethod
    def _is_negation_connector_gap(cls, gap: str) -> bool:
        """Whether a short Chinese negation gap is still a valid negation bridge."""
        compact = re.sub(r"[\s,，。；;:!?！？]", "", gap).strip()
        if not compact:
            return True
        return compact in cls._NEGATION_CONNECTOR_WORDS

    @classmethod
    def _classify_outcome(
        cls,
        *,
        stock_return_pct: Optional[float],
        direction_expected: str,
        neutral_band_pct: float,
    ) -> tuple[Optional[str], Optional[bool]]:
        if stock_return_pct is None:
            return None, None

        band = abs(float(neutral_band_pct))
        r = float(stock_return_pct)

        if direction_expected == "up":
            if r >= band:
                return "win", True
            if r <= -band:
                return "loss", False
            return "neutral", None

        if direction_expected == "down":
            if r <= -band:
                return "win", True
            if r >= band:
                return "loss", False
            return "neutral", None

        if direction_expected == "not_down":
            if r >= 0:
                return "win", True
            if r <= -band:
                return "loss", False
            return "neutral", None

        # flat
        if abs(r) <= band:
            return "win", True
        return "loss", False

    @classmethod
    def _classify_signal_outcome(
        cls,
        *,
        stock_return_pct: Optional[float],
        direction_expected: str,
        neutral_band_pct: float,
    ) -> tuple[Optional[str], Optional[bool]]:
        if stock_return_pct is None:
            return None, None

        band = abs(float(neutral_band_pct))
        r = float(stock_return_pct)

        if direction_expected == "up":
            if r >= band:
                return "hit", True
            if r <= -band:
                return "miss", False
            return "neutral", None

        if direction_expected == "not_down":
            if r >= 0:
                return "hit", True
            if r <= -band:
                return "miss", False
            return "neutral", None

        if direction_expected == "not_up":
            if r <= band:
                return "hit", True
            return "miss", False

        return None, None

    @staticmethod
    def _finite_optional_float(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @classmethod
    def _evaluate_targets(
        cls,
        *,
        position: str,
        start_price: float,
        stop_loss: Optional[float],
        take_profit: Optional[float],
        window_bars: List[DailyBarLike],
        end_close: Optional[float],
        use_gap_open_stop_fill: bool = True,
    ) -> tuple[
        Optional[bool],
        Optional[bool],
        str,
        Optional[date],
        Optional[int],
        Optional[float],
        str,
    ]:
        if position != "long":
            return (
                None,
                None,
                "not_applicable",
                None,
                None,
                None,
                "cash",
            )

        # Targets were authored at analysis time; a later entry anchor can make
        # the original plan invalid. Keep direction evaluation, but exclude this
        # plan from simulated returns and target-hit denominators.
        for target, is_stop in ((stop_loss, True), (take_profit, False)):
            if target is None:
                continue
            value = cls._finite_optional_float(target)
            if (
                value is None
                or value <= 0
                or (is_stop and value >= start_price)
                or (not is_stop and value <= start_price)
            ):
                return (None, None, "not_applicable", None, None, None, "invalid_targets")

        has_any_target = stop_loss is not None or take_profit is not None
        if not has_any_target:
            return (
                None,
                None,
                "neither",
                None,
                None,
                end_close,
                "window_end",
            )

        hit_sl: Optional[bool] = None if stop_loss is None else False
        hit_tp: Optional[bool] = None if take_profit is None else False
        first_hit = "neither"
        first_hit_date: Optional[date] = None
        first_hit_days: Optional[int] = None
        exit_price: Optional[float] = end_close
        exit_reason = "window_end"

        for idx, bar in enumerate(window_bars, start=1):
            low = bar.low
            high = bar.high
            open_price = (
                cls._finite_optional_float(getattr(bar, "open", None))
                if use_gap_open_stop_fill
                else None
            )
            if open_price is not None and open_price <= 0:
                open_price = None
            stop_hit = stop_loss is not None and (
                (low is not None and low <= stop_loss)
                or (open_price is not None and open_price <= stop_loss)
            )
            tp_hit = take_profit is not None and (
                (high is not None and high >= take_profit)
                or (open_price is not None and open_price >= take_profit)
            )

            if stop_hit:
                hit_sl = True
            if tp_hit:
                hit_tp = True

            if not stop_hit and not tp_hit:
                continue

            first_hit_date = bar.date
            first_hit_days = idx
            stop_fill_price = (
                min(stop_loss, open_price)
                if use_gap_open_stop_fill and stop_loss is not None and open_price is not None
                else stop_loss
            )

            if stop_hit and tp_hit:
                if open_price is not None and take_profit is not None and open_price >= take_profit:
                    first_hit = "take_profit"
                    exit_price = take_profit
                    exit_reason = "take_profit"
                    break
                if open_price is not None and stop_loss is not None and open_price <= stop_loss:
                    first_hit = "stop_loss"
                    exit_price = stop_fill_price
                    exit_reason = "stop_loss"
                    break
                first_hit = "ambiguous"
                exit_price = stop_fill_price
                exit_reason = "ambiguous_stop_loss"
                break

            if stop_hit:
                first_hit = "stop_loss"
                exit_price = stop_fill_price
                exit_reason = "stop_loss"
                break

            first_hit = "take_profit"
            exit_price = take_profit
            exit_reason = "take_profit"
            break

        return (
            hit_sl,
            hit_tp,
            first_hit,
            first_hit_date,
            first_hit_days,
            exit_price,
            exit_reason,
        )

    @staticmethod
    def _average(values: Iterable[Optional[float]]) -> Optional[float]:
        items = [float(v) for v in values if v is not None]
        if not items:
            return None
        return round(sum(items) / len(items), 4)

    @staticmethod
    def _compute_advice_breakdown(results: List[BacktestResultLike]) -> Dict[str, Any]:
        breakdown: Dict[str, Dict[str, int]] = {}
        for row in results:
            raw_advice = row.operation_advice
            advice = (raw_advice if isinstance(raw_advice, str) else str(raw_advice or "")).strip() or "(unknown)"
            bucket = breakdown.setdefault(advice, {"total": 0, "win": 0, "loss": 0, "neutral": 0})
            bucket["total"] += 1
            outcome = (row.outcome or "").strip()
            if outcome in ("win", "loss", "neutral"):
                bucket[outcome] += 1

        enriched: Dict[str, Any] = {}
        for advice, bucket in breakdown.items():
            win = bucket["win"]
            loss = bucket["loss"]
            denom = win + loss
            win_rate = round(win / denom * 100, 2) if denom else None
            enriched[advice] = {**bucket, "win_rate_pct": win_rate}
        return enriched

    @staticmethod
    def _compute_diagnostics(results: List[BacktestResultLike]) -> Dict[str, Any]:
        status_counts: Dict[str, int] = {}
        first_hit_counts: Dict[str, int] = {}
        for row in results:
            status = (row.eval_status or "").strip() or "(unknown)"
            status_counts[status] = status_counts.get(status, 0) + 1
            first_hit = (row.first_hit or "").strip() or "(none)"
            first_hit_counts[first_hit] = first_hit_counts.get(first_hit, 0) + 1
        return {
            "eval_status": status_counts,
            "first_hit": first_hit_counts,
        }

    @staticmethod
    def _parse_analysis_date(raw_date: Any) -> tuple[Optional[date], Optional[str]]:
        if isinstance(raw_date, datetime):
            parsed = raw_date.date()
            return parsed, parsed.isoformat()
        if isinstance(raw_date, date):
            return raw_date, raw_date.isoformat()
        if isinstance(raw_date, str) and raw_date.strip():
            label = raw_date.strip()[:10]
            try:
                return date.fromisoformat(label), label
            except ValueError:
                return None, label
        return None, None

    @classmethod
    def _quant_chronological_sort_key(cls, item: tuple[int, BacktestResultLike]) -> tuple[date, int, str, int]:
        idx, row = item
        parsed_date, _ = cls._parse_analysis_date(getattr(row, "analysis_date", None))
        sort_date = parsed_date if parsed_date is not None else date.min

        raw_hist_id = getattr(row, "analysis_history_id", None)
        sort_hist_id = int(raw_hist_id) if isinstance(raw_hist_id, int) else 0
        sort_code = str(getattr(row, "code", None) or "")
        return (sort_date, sort_hist_id, sort_code, idx)

    @staticmethod
    def _quant_streak_counts(returns: List[float]) -> tuple[int, int]:
        max_wins = 0
        max_losses = 0
        cur_wins = 0
        cur_losses = 0
        for ret in returns:
            if ret > 0:
                cur_wins += 1
                cur_losses = 0
                if cur_wins > max_wins:
                    max_wins = cur_wins
            elif ret < 0:
                cur_losses += 1
                cur_wins = 0
                if cur_losses > max_losses:
                    max_losses = cur_losses
            else:
                cur_wins = 0
                cur_losses = 0
        return max_wins, max_losses

    @classmethod
    def _compute_quant_metrics(
        cls,
        completed: List[BacktestResultLike],
        *,
        eval_window_days: int,
        engine_version: Optional[str] = "v1.2",
    ) -> Dict[str, Any]:
        """Compute quantitative risk-adjusted metrics and equity curve from completed rows.

        Under ``v1.2+``, trade-level expectancy, win/loss payoff, and consecutive
        win/loss streaks are computed strictly across active ``long`` trades so
        ``cash`` (wait/hold-off) rows do not dilute expectancy or reset active
        streaks, and portfolio compounding / Sharpe / Sortino group concurrent
        same-``analysis_date`` ``long`` signals into an equal-weight daily cohort.
        Explicit legacy ``v1`` / ``v1.1`` engine versions preserve per-sample
        sequential compounding so cached and date-filtered summaries remain consistent.
        """
        use_v1_2 = cls.uses_v1_2_semantics(engine_version)
        ordered_rows = [
            row
            for _, row in sorted(enumerate(completed), key=cls._quant_chronological_sort_key)
        ]

        exit_reason_counts: Dict[str, int] = {}
        sample_count = 0
        ordered_returns: List[float] = []
        active_returns: List[float] = []
        cohorts: List[Dict[str, Any]] = []

        for row in ordered_rows:
            reason = str(getattr(row, "simulated_exit_reason", None) or "").strip()
            if reason:
                exit_reason_counts[reason] = exit_reason_counts.get(reason, 0) + 1

            trade_ret = cls._finite_optional_float(getattr(row, "simulated_return_pct", None))
            if trade_ret is None:
                continue

            sample_count += 1
            ordered_returns.append(trade_ret)
            row_date, date_label = cls._parse_analysis_date(getattr(row, "analysis_date", None))
            is_active = (getattr(row, "position_recommendation", None) or "") == "long"
            if is_active:
                active_returns.append(trade_ret)

            if use_v1_2 and row_date is not None and cohorts and cohorts[-1]["row_date"] == row_date:
                cohorts[-1]["items"].append((row, trade_ret, is_active))
            else:
                cohorts.append(
                    {
                        "row_date": row_date,
                        "date_label": date_label,
                        "items": [(row, trade_ret, is_active)],
                    }
                )

        if sample_count == 0:
            return {
                "sample_count": 0,
                "active_trade_count": 0,
                "profit_factor": None,
                "expectancy_pct": None,
                "payoff_ratio": None,
                "avg_win_pct": None,
                "avg_loss_pct": None,
                "cumulative_return_pct": None,
                "max_drawdown_pct": None,
                "sharpe_ratio": None,
                "sortino_ratio": None,
                "calmar_ratio": None,
                "best_trade_pct": None,
                "worst_trade_pct": None,
                "max_consecutive_wins": 0,
                "max_consecutive_losses": 0,
                "exit_reason_breakdown": dict(sorted(exit_reason_counts.items())),
                "equity_curve": [],
            }

        log_equity = 0.0
        peak_log_equity = 0.0
        equity_zeroed = False
        max_drawdown_pct = 0.0
        first_valid_date: Optional[date] = None
        last_valid_date: Optional[date] = None
        active_cohort_returns: List[float] = []
        equity_curve: List[Dict[str, Any]] = []

        for cohort in cohorts:
            items = cohort["items"]
            if not use_v1_2:
                rep_row, cohort_ret, _ = items[0]
                cohort_code = getattr(rep_row, "code", None)
                cohort_outcome = getattr(rep_row, "outcome", None)
            else:
                long_items = [(r, ret) for r, ret, active in items if active]
                if long_items:
                    cohort_ret = sum(ret for _, ret in long_items) / len(long_items)
                    active_cohort_returns.append(cohort_ret)
                    if len(long_items) == 1:
                        rep_row = long_items[0][0]
                        cohort_code = getattr(rep_row, "code", None)
                        cohort_outcome = getattr(rep_row, "outcome", None)
                    else:
                        codes = [str(getattr(r, "code", None) or "") for r, _ in long_items if getattr(r, "code", None)]
                        unique_codes = list(dict.fromkeys(codes))
                        cohort_code = (
                            unique_codes[0]
                            if len(unique_codes) == 1
                            else (f"{unique_codes[0]}+{len(long_items) - 1}" if unique_codes else None)
                        )
                        cohort_outcome = "win" if cohort_ret > 0 else ("loss" if cohort_ret < 0 else "neutral")
                else:
                    cohort_ret = 0.0
                    rep_row = items[0][0]
                    cohort_code = getattr(rep_row, "code", None)
                    cohort_outcome = getattr(rep_row, "outcome", None)

            step_factor = max(0.0, 1.0 + cohort_ret / 100.0)
            if equity_zeroed or step_factor <= 0.0:
                equity_zeroed = True
                drawdown_pct = 100.0
                equity_pct_val: Optional[float] = -100.0
            else:
                log_equity += math.log(step_factor)
                if log_equity > peak_log_equity:
                    peak_log_equity = log_equity
                drawdown_pct = (1.0 - math.exp(log_equity - peak_log_equity)) * 100.0
                if log_equity <= 700.0:
                    raw_pct = math.expm1(log_equity) * 100.0
                    equity_pct_val = round(raw_pct, 2) if math.isfinite(raw_pct) else None
                else:
                    equity_pct_val = None
            if drawdown_pct > max_drawdown_pct:
                max_drawdown_pct = drawdown_pct

            row_date = cohort["row_date"]
            if row_date is not None:
                if first_valid_date is None or row_date < first_valid_date:
                    first_valid_date = row_date
                if last_valid_date is None or row_date > last_valid_date:
                    last_valid_date = row_date

            equity_curve.append(
                {
                    "index": len(equity_curve) + 1,
                    "date": cohort["date_label"],
                    "code": cohort_code,
                    "return_pct": round(cohort_ret, 2),
                    "equity_pct": equity_pct_val,
                    "outcome": cohort_outcome,
                }
            )

        active_trade_count = len(active_returns)
        metric_returns = active_returns if use_v1_2 else ordered_returns
        pos_wins = [r for r in metric_returns if r > 0]
        neg_losses = [r for r in metric_returns if r < 0]
        gross_profit = sum(pos_wins)
        gross_loss = abs(sum(neg_losses))
        profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 1e-9 else None
        avg_win_pct = round(gross_profit / len(pos_wins), 2) if pos_wins else None
        avg_loss_pct = round(sum(neg_losses) / len(neg_losses), 2) if neg_losses else None
        payoff_ratio = (
            round(avg_win_pct / abs(avg_loss_pct), 2)
            if avg_win_pct is not None and avg_loss_pct is not None and abs(avg_loss_pct) > 1e-9
            else None
        )

        expectancy_pct = round(sum(metric_returns) / len(metric_returns), 2) if metric_returns else None
        if equity_zeroed:
            cumulative_return_pct: Optional[float] = -100.0
        elif log_equity <= 700.0:
            raw_cum_pct = math.expm1(log_equity) * 100.0
            cumulative_return_pct = round(raw_cum_pct, 2) if math.isfinite(raw_cum_pct) else None
        else:
            cumulative_return_pct = None
        max_drawdown_rounded = round(max_drawdown_pct, 2)

        ann_factor = math.sqrt(252.0 / max(1, int(eval_window_days or 1)))
        sharpe_ratio: Optional[float] = None
        sortino_ratio: Optional[float] = None
        risk_returns = active_cohort_returns if use_v1_2 else ordered_returns
        risk_count = len(risk_returns)
        if risk_count >= 2:
            risk_mean = sum(risk_returns) / risk_count
            variance = sum((r - risk_mean) ** 2 for r in risk_returns) / (risk_count - 1)
            stdev = math.sqrt(variance) if variance > 0 else 0.0
            if stdev > 1e-9:
                sharpe_ratio = round((risk_mean / stdev) * ann_factor, 2)

            downside_sq = sum(min(0.0, r) ** 2 for r in risk_returns) / risk_count
            downside_rms = math.sqrt(downside_sq) if downside_sq > 0 else 0.0
            if downside_rms > 1e-9:
                sortino_ratio = round((risk_mean / downside_rms) * ann_factor, 2)

        calmar_ratio: Optional[float] = None
        if (
            not equity_zeroed
            and max_drawdown_pct >= 0.01
            and max_drawdown_rounded > 1e-6
            and first_valid_date is not None
            and last_valid_date is not None
        ):
            span_days = (last_valid_date - first_valid_date).days
            if span_days >= 30:
                years = span_days / 365.25
                ann_log = log_equity / years
                if math.isfinite(ann_log) and ann_log <= 700.0:
                    cagr_pct = math.expm1(ann_log) * 100.0
                    calmar_val = cagr_pct / max_drawdown_pct
                    if math.isfinite(calmar_val):
                        calmar_ratio = round(calmar_val, 2)
        max_wins, max_losses = cls._quant_streak_counts(metric_returns)

        return {
            "sample_count": sample_count,
            "active_trade_count": active_trade_count,
            "profit_factor": profit_factor,
            "expectancy_pct": expectancy_pct,
            "payoff_ratio": payoff_ratio,
            "avg_win_pct": avg_win_pct,
            "avg_loss_pct": avg_loss_pct,
            "cumulative_return_pct": cumulative_return_pct,
            "max_drawdown_pct": max_drawdown_rounded,
            "sharpe_ratio": sharpe_ratio,
            "sortino_ratio": sortino_ratio,
            "calmar_ratio": calmar_ratio,
            "best_trade_pct": round(max(metric_returns), 2) if metric_returns else None,
            "worst_trade_pct": round(min(metric_returns), 2) if metric_returns else None,
            "max_consecutive_wins": max_wins,
            "max_consecutive_losses": max_losses,
            "exit_reason_breakdown": dict(sorted(exit_reason_counts.items())),
            "equity_curve": equity_curve[-40:],
        }
