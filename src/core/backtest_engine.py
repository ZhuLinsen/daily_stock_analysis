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

    # Operation advice keywords (Chinese + English)
    _BULLISH_KEYWORDS = (
        "买入",
        "加仓",
        "强烈买入",
        "增持",
        "建仓",
        "strong buy",
        "buy",
        "add",
    )
    _BEARISH_KEYWORDS = (
        "卖出",
        "减仓",
        "强烈卖出",
        "清仓",
        "strong sell",
        "sell",
        "reduce",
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
    )
    _WAIT_KEYWORDS = (
        "观望",
        "等待",
        "wait",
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

        start_price_value = cls._finite_optional_float(start_price)
        if start_price_value is None or start_price_value <= 0:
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
            stock_return_pct = cls._finite_optional_float(
                (end_close - start_price_value) / start_price_value * 100
            )

        direction_expected = cls.infer_direction_expected(operation_advice)
        position = cls.infer_position_recommendation(operation_advice)

        if end_close is None or stock_return_pct is None:
            if raw_end_close is not None or position != "long":
                return {
                    "analysis_date": analysis_date,
                    "eval_window_days": eval_days,
                    "engine_version": config.engine_version,
                    "eval_status": "error",
                    "operation_advice": operation_advice,
                    "position_recommendation": position,
                    "direction_expected": direction_expected,
                    "start_price": start_price_value,
                    "end_close": None,
                    "max_high": max_high,
                    "min_low": min_low,
                }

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
            start_price=start_price_value,
            stop_loss=stop_loss,
            take_profit=take_profit,
            window_bars=window_bars,
            end_close=end_close,
            use_gap_open_stop_fill=cls.uses_v1_2_semantics(config.engine_version),
        )

        simulated_entry_price = start_price_value if position == "long" else None
        simulated_return_pct: Optional[float]
        if position != "long":
            simulated_return_pct = 0.0
        elif simulated_exit_price is None:
            simulated_return_pct = None
        else:
            simulated_return_pct = cls._finite_optional_float(
                (simulated_exit_price - start_price_value) / start_price_value * 100
            )

        if (end_close is None or stock_return_pct is None) and (
            simulated_exit_price is None or simulated_return_pct is None
        ):
            return {
                "analysis_date": analysis_date,
                "eval_window_days": eval_days,
                "engine_version": config.engine_version,
                "eval_status": "error",
                "operation_advice": operation_advice,
                "position_recommendation": position,
                "direction_expected": direction_expected,
                "start_price": start_price_value,
                "end_close": None,
                "max_high": max_high,
                "min_low": min_low,
            }

        return {
            "analysis_date": analysis_date,
            "eval_window_days": eval_days,
            "engine_version": config.engine_version,
            "eval_status": "completed",
            "operation_advice": operation_advice,
            "position_recommendation": position,
            "start_price": start_price_value,
            "end_close": end_close,
            "max_high": max_high,
            "min_low": min_low,
            "stock_return_pct": stock_return_pct,
            "direction_expected": direction_expected,
            "direction_correct": direction_correct,
            "outcome": outcome,
            "stop_loss": cls._finite_optional_float(stop_loss),
            "take_profit": cls._finite_optional_float(take_profit),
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
            stock_return_pct = cls._finite_optional_float(
                (end_close - start_price_value) / start_price_value * 100
            )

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
        completed = [
            r
            for r in results_list
            if (r.eval_status or "") == "completed" and not cls._is_corrupted_completed_row(r)
        ]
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
            if (r.position_recommendation or "") == "long"
            and r.hit_stop_loss is not None
            and not cls._has_non_finite_simulated_return(r)
        ]
        stop_loss_trigger_rate = (
            round(sum(1 for r in stop_applicable if r.hit_stop_loss is True) / len(stop_applicable) * 100, 2)
            if stop_applicable
            else None
        )

        take_profit_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long"
            and r.hit_take_profit is not None
            and not cls._has_non_finite_simulated_return(r)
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
            and not cls._has_non_finite_simulated_return(r)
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

            # For non-ASCII terms (Chinese), use substring matching to keep
            # natural language phrasings like "建议买入" effective.
            if re.search(r"[\u4e00-\u9fff]", keyword):
                start = 0
                while True:
                    match_idx = text.find(keyword, start)
                    if match_idx < 0:
                        break
                    if not cls._is_negated(text[:match_idx], keyword):
                        if best_pos is None or match_idx < best_pos:
                            best_pos = match_idx
                        break
                    start = match_idx + len(keyword)
                continue

        return best_pos

    @classmethod
    def _is_negated(cls, prefix: str, keyword: str) -> bool:
        """Check if the prefix text indicates negation for a candidate intent."""
        stripped = prefix.rstrip()
        target = (keyword or "").lower().strip()
        if not target:
            return False

        if any(stripped.endswith(neg) for neg in cls._NEGATION_PATTERNS):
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
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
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
        Optional[str],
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
        stop_loss_value = cls._finite_optional_float(stop_loss)
        take_profit_value = cls._finite_optional_float(take_profit)
        for raw_target, value, is_stop in (
            (stop_loss, stop_loss_value, True),
            (take_profit, take_profit_value, False),
        ):
            if raw_target is None:
                continue
            if (
                value is None
                or value <= 0
                or (is_stop and value >= start_price)
                or (not is_stop and value <= start_price)
            ):
                return (None, None, "not_applicable", None, None, None, "invalid_targets")

        has_any_target = stop_loss_value is not None or take_profit_value is not None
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

        hit_sl: Optional[bool] = None if stop_loss_value is None else False
        hit_tp: Optional[bool] = None if take_profit_value is None else False
        first_hit = "neither"
        first_hit_date: Optional[date] = None
        first_hit_days: Optional[int] = None
        exit_price: Optional[float] = end_close
        exit_reason = "window_end"

        for idx, bar in enumerate(window_bars, start=1):
            has_open_attr = hasattr(bar, "open")
            raw_low = bar.low
            raw_high = bar.high
            raw_close = getattr(bar, "close", None)
            raw_open = getattr(bar, "open", None) if use_gap_open_stop_fill else None
            low = cls._finite_optional_float(raw_low)
            high = cls._finite_optional_float(raw_high)
            close = cls._finite_optional_float(raw_close)
            raw_open_parsed = cls._finite_optional_float(raw_open) if use_gap_open_stop_fill else None
            open_price = raw_open_parsed if (raw_open_parsed is not None and raw_open_parsed > 0) else None
            bad_open = (
                use_gap_open_stop_fill
                and raw_open is not None
                and raw_open_parsed is None
            )
            effective_open = open_price
            if (
                use_gap_open_stop_fill
                and effective_open is None
                and low is not None
                and high is not None
                and low == high
                and low > 0
            ):
                effective_open = low

            open_stop_hit = (
                stop_loss_value is not None
                and effective_open is not None
                and effective_open <= stop_loss_value
            )
            open_tp_hit = (
                take_profit_value is not None
                and effective_open is not None
                and effective_open >= take_profit_value
            )
            stop_hit = open_stop_hit or (
                stop_loss_value is not None
                and (
                    (low is not None and low <= stop_loss_value)
                    or (
                        low is None
                        and not open_tp_hit
                        and (
                            (high is not None and high <= stop_loss_value)
                            or (close is not None and close <= stop_loss_value)
                        )
                    )
                )
            )
            tp_hit = open_tp_hit or (
                take_profit_value is not None
                and (
                    (high is not None and high >= take_profit_value)
                    or (
                        high is None
                        and not open_stop_hit
                        and (
                            (low is not None and low >= take_profit_value)
                            or (close is not None and close >= take_profit_value)
                        )
                    )
                )
            )
            stop_definitely_missed = (
                stop_loss_value is None
                or (not stop_hit and low is not None and low > stop_loss_value)
            )
            tp_definitely_missed = (
                take_profit_value is None
                or (not tp_hit and high is not None and high < take_profit_value)
            )

            # NaN written via save_daily_data becomes SQLite NULL.
            # 1. If neither target was already resolved at open, any active target that is
            #    neither confirmed hit nor ruled out by a finite bound makes hit ordering undecidable.
            # 2. If stop-loss triggers under v1.2 without a usable open price, and the bar has a
            #    non-finite open or carries an open field while low is missing or strictly below
            #    stop_loss, min(stop_loss, open) is undecidable. When low == stop_loss, open >= low
            #    guarantees fill price == stop_loss identically for NaN->NULL and non-finite open;
            #    when low == high, open is uniquely pinned to that single traded price.
            if not open_stop_hit and not open_tp_hit:
                if (not stop_hit and not stop_definitely_missed) or (
                    not tp_hit and not tp_definitely_missed
                ):
                    return (None, None, "not_applicable", None, None, None, None)

            if stop_hit and use_gap_open_stop_fill and effective_open is None:
                if (bad_open or has_open_attr) and (low is None or low < stop_loss_value):
                    return (None, None, "not_applicable", None, None, None, None)

            if stop_hit:
                hit_sl = True
            if tp_hit:
                hit_tp = True

            if not stop_hit and not tp_hit:
                continue

            first_hit_date = bar.date
            first_hit_days = idx
            stop_fill_price = (
                min(stop_loss_value, effective_open)
                if use_gap_open_stop_fill and stop_loss_value is not None and effective_open is not None
                else stop_loss_value
            )

            if stop_hit and tp_hit:
                if open_tp_hit:
                    first_hit = "take_profit"
                    exit_price = take_profit_value
                    exit_reason = "take_profit"
                    break
                if open_stop_hit:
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
            exit_price = take_profit_value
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

    @classmethod
    def _average(cls, values: Iterable[Optional[float]]) -> Optional[float]:
        items: List[float] = []
        for value in values:
            number = cls._finite_optional_float(value)
            if number is not None:
                items.append(number)
        if not items:
            return None
        mean = sum(items) / len(items)
        return round(mean, 4) if math.isfinite(mean) else None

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

    @classmethod
    def _is_corrupted_completed_row(cls, row: BacktestResultLike) -> bool:
        missing = object()
        start_price = getattr(row, "start_price", None)
        if start_price is not None:
            start_val = cls._finite_optional_float(start_price)
            if start_val is None or start_val <= 0:
                return True
        end_close = getattr(row, "end_close", missing)
        if end_close is not missing and end_close is not None and cls._finite_optional_float(end_close) is None:
            return True
        stock_return_pct = getattr(row, "stock_return_pct", None)
        if stock_return_pct is not None and cls._finite_optional_float(stock_return_pct) is None:
            return True
        if stock_return_pct is None:
            position = (getattr(row, "position_recommendation", None) or "").strip()
            if position != "long":
                return True
            sim_exit = getattr(row, "simulated_exit_price", missing)
            sim_ret = getattr(row, "simulated_return_pct", None)
            if (sim_exit is not missing and sim_exit is None) or sim_ret is None:
                return True
            if cls._finite_optional_float(sim_ret) is None:
                return True
            if sim_exit is not missing and cls._finite_optional_float(sim_exit) is None:
                return True
        return False

    @classmethod
    def _has_non_finite_simulated_return(cls, row: BacktestResultLike) -> bool:
        sim_ret = getattr(row, "simulated_return_pct", None)
        return sim_ret is not None and cls._finite_optional_float(sim_ret) is None

    @classmethod
    def _compute_diagnostics(cls, results: List[BacktestResultLike]) -> Dict[str, Any]:
        status_counts: Dict[str, int] = {}
        first_hit_counts: Dict[str, int] = {}
        for row in results:
            status = (row.eval_status or "").strip() or "(unknown)"
            if status == "completed" and cls._is_corrupted_completed_row(row):
                status = "error"
                first_hit = "(none)"
            else:
                first_hit = (row.first_hit or "").strip() or "(none)"
            status_counts[status] = status_counts.get(status, 0) + 1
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
