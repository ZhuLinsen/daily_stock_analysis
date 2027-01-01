# -*- coding: utf-8 -*-
"""Unit tests for backtest engine."""

import math
import unittest
from dataclasses import dataclass
from datetime import date, timedelta

from src.core.backtest_engine import BacktestEngine, EvaluationConfig


@dataclass
class Bar:
    date: date
    high: float
    low: float
    close: float


class BacktestEngineTestCase(unittest.TestCase):
    def test_invalid_targets_do_not_simulate_a_trade_from_new_entry(self):
        for stop_loss, take_profit in ((95, 105), (95, 110), (110, 120), (115, None)):
            with self.subTest(stop_loss=stop_loss, take_profit=take_profit):
                res = BacktestEngine.evaluate_single(
                    operation_advice="买入",
                    analysis_date=date(2024, 1, 5),
                    start_price=110,
                    forward_bars=[Bar(date(2024, 1, 8), high=112, low=109, close=111)],
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    config=EvaluationConfig(eval_window_days=1),
                )
                self.assertEqual(res["eval_status"], "completed")
                self.assertAlmostEqual(res["stock_return_pct"], 100 / 110)
                self.assertIsNone(res["hit_stop_loss"])
                self.assertIsNone(res["hit_take_profit"])
                self.assertIsNone(res["simulated_exit_price"])
                self.assertIsNone(res["simulated_return_pct"])
                self.assertEqual(res["simulated_exit_reason"], "invalid_targets")
                self.assertEqual(res["first_hit"], "not_applicable")

    def _bars(self, start: date, closes, highs=None, lows=None):
        highs = highs or closes
        lows = lows or closes
        bars = []
        for i, c in enumerate(closes):
            bars.append(Bar(date=start + timedelta(days=i + 1), high=highs[i], low=lows[i], close=c))
        return bars

    def test_buy_win_when_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 104, 105], highs=[103, 105, 106], lows=[101, 103, 104])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "completed")
        self.assertEqual(res["outcome"], "win")
        self.assertTrue(res["direction_correct"])  # up

    def test_sell_win_when_down_cash(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 97, 96], highs=[99, 98, 97], lows=[97, 96, 95])
        res = BacktestEngine.evaluate_single(
            operation_advice="卖出",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["outcome"], "win")
        self.assertEqual(res["simulated_return_pct"], 0.0)
        self.assertEqual(res["first_hit"], "not_applicable")

    def test_wait_maps_to_cash_and_flat_direction(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        # Stock drops ~5%: AI said wait (neutral), stock moved significantly → loss
        bars = self._bars(date(2024, 1, 1), [98, 96, 95], highs=[99, 97, 96], lows=[97, 95, 94])
        res = BacktestEngine.evaluate_single(
            operation_advice="观望",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["direction_expected"], "flat")
        self.assertEqual(res["outcome"], "loss")

    def test_bearish_like_phrases_match_keyword_substring(self):
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("建议买入"),
            "long",
        )
        self.assertEqual(
            BacktestEngine.infer_direction_expected("继续持有"),
            "not_down",
        )
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("建议持有"),
            "long",
        )
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("建议洗盘观察"),
            "long",
        )

    def test_range_bound_watch_is_treated_as_hold_long_path(self):
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("震荡观望"),
            "long",
        )
        self.assertEqual(
            BacktestEngine.infer_direction_expected("Range-bound watch"),
            "not_down",
        )
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("Range-bound watch"),
            "long",
        )

    def test_shakeout_watch_is_treated_as_hold_long_path(self):
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("洗盘观察"),
            "long",
        )
        self.assertEqual(
            BacktestEngine.infer_direction_expected("Shakeout watch"),
            "not_down",
        )
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("Hold and watch"),
            "long",
        )

    def test_hold_win_when_flat(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100.5, 100.2, 101], highs=[101, 101, 101], lows=[99.8, 99.9, 100])
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["outcome"], "win")

    def test_hold_win_when_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 103, 104], highs=[103, 104, 105], lows=[101, 102, 103])
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["outcome"], "win")

    def test_decision_signal_helper_classifies_structured_up_not_down_and_not_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0, engine_version="decision-signal-v1")

        up = BacktestEngine.evaluate_decision_signal(
            direction_expected="up",
            anchor_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=self._bars(date(2024, 1, 1), [101, 102, 103]),
            config=cfg,
        )
        not_down = BacktestEngine.evaluate_decision_signal(
            direction_expected="not_down",
            anchor_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=self._bars(date(2024, 1, 1), [99.5, 99, 99]),
            config=cfg,
        )
        not_up = BacktestEngine.evaluate_decision_signal(
            direction_expected="not_up",
            anchor_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=self._bars(date(2024, 1, 1), [100.5, 101, 101.5]),
            config=cfg,
        )
        not_up_miss = BacktestEngine.evaluate_decision_signal(
            direction_expected="not_up",
            anchor_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=self._bars(date(2024, 1, 1), [101, 102, 103]),
            config=cfg,
        )

        self.assertEqual(up["outcome"], "hit")
        self.assertEqual(not_down["outcome"], "neutral")
        self.assertEqual(not_up["outcome"], "hit")
        self.assertEqual(not_up_miss["outcome"], "miss")

    def test_decision_signal_helper_rejects_non_finite_prices(self):
        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="decision-signal-v1")

        bad_start = BacktestEngine.evaluate_decision_signal(
            direction_expected="up",
            anchor_date=date(2024, 1, 1),
            start_price=math.nan,
            forward_bars=self._bars(date(2024, 1, 1), [103]),
            config=cfg,
        )
        bad_end = BacktestEngine.evaluate_decision_signal(
            direction_expected="up",
            anchor_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=[Bar(date=date(2024, 1, 2), high=101, low=99, close=math.nan)],
            config=cfg,
        )
        bad_bounds = BacktestEngine.evaluate_decision_signal(
            direction_expected="up",
            anchor_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=[Bar(date=date(2024, 1, 2), high=math.inf, low=-math.inf, close=103)],
            config=cfg,
        )

        self.assertEqual(bad_start["eval_status"], "unable")
        self.assertEqual(bad_start["unable_reason"], "invalid_anchor_price")
        self.assertEqual(bad_end["eval_status"], "unable")
        self.assertEqual(bad_end["unable_reason"], "invalid_end_close")
        self.assertEqual(bad_bounds["eval_status"], "completed")
        self.assertEqual(bad_bounds["stock_return_pct"], 3.0)
        self.assertIsNone(bad_bounds["max_high"])
        self.assertIsNone(bad_bounds["min_low"])

    def test_decision_signal_helper_does_not_change_evaluate_single_hold_behavior(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=self._bars(date(2024, 1, 1), [100.2, 100.4, 100.6]),
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )

        self.assertEqual(res["direction_expected"], "not_down")
        self.assertEqual(res["outcome"], "win")

    def test_stop_loss_hit_first(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [99, 98, 97], highs=[101, 100, 99], lows=[94, 97, 96])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertTrue(res["hit_stop_loss"])
        self.assertEqual(res["first_hit"], "stop_loss")
        self.assertEqual(res["simulated_exit_reason"], "stop_loss")

    def test_take_profit_hit_first(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [105, 106, 107], highs=[111, 107, 108], lows=[103, 105, 106])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertTrue(res["hit_take_profit"])
        self.assertEqual(res["first_hit"], "take_profit")
        self.assertEqual(res["simulated_exit_reason"], "take_profit")

    def test_ambiguous_same_day(self):
        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100, 100], highs=[111, 100], lows=[94, 99])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["first_hit"], "ambiguous")
        self.assertEqual(res["simulated_exit_reason"], "ambiguous_stop_loss")

    def test_buy_loss_when_down(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 96, 95], highs=[99, 97, 96], lows=[97, 95, 94])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=93,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "completed")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_hold_loss_when_down(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 96, 95], highs=[99, 97, 96], lows=[97, 95, 94])
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "not_down")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_sell_loss_when_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 104, 106], highs=[103, 105, 107], lows=[101, 103, 105])
        res = BacktestEngine.evaluate_single(
            operation_advice="卖出",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["direction_expected"], "down")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_neutral_outcome(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100.5, 100.2, 100.8], highs=[101, 101, 101], lows=[100, 100, 100])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "up")
        self.assertEqual(res["outcome"], "neutral")
        self.assertIsNone(res["direction_correct"])

    def test_direction_correct_false_buy_down(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [97, 95, 94], highs=[98, 96, 95], lows=[96, 94, 93])
        res = BacktestEngine.evaluate_single(
            operation_advice="buy",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "up")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_insufficient_data(self):
        cfg = EvaluationConfig(eval_window_days=5, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100, 101])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "insufficient_data")

    def test_unrecognized_advice_defaults_to_cash(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 104, 105], highs=[103, 105, 106], lows=[101, 103, 104])
        res = BacktestEngine.evaluate_single(
            operation_advice="some gibberish text",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["direction_expected"], "flat")

    def test_none_empty_advice_defaults_to_cash(self):
        for advice in [None, "", "   "]:
            pos = BacktestEngine.infer_position_recommendation(advice)
            direction = BacktestEngine.infer_direction_expected(advice)
            self.assertEqual(pos, "cash", f"Expected cash for advice={advice!r}")
            self.assertEqual(direction, "flat", f"Expected flat for advice={advice!r}")

    def test_negated_sell_not_classified_bearish(self):
        # "do not sell" negates "sell" — should NOT be direction=down
        self.assertNotEqual(BacktestEngine.infer_direction_expected("do not sell"), "down")

    def test_chinese_negated_sell_not_bearish(self):
        # "不要卖出" = "don't sell" — should NOT be direction=down
        self.assertNotEqual(BacktestEngine.infer_direction_expected("不要卖出"), "down")

    def test_conditional_support_phrase_not_negating_hold(self):
        # "不跌破支撑继续持有" means conditional support hold, not explicit negation of hold.
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("不跌破支撑继续持有"),
            "long",
        )
        self.assertEqual(
            BacktestEngine.infer_direction_expected("不跌破支撑继续持有"),
            "not_down",
        )

    def test_korean_operation_advice_uses_supported_action_semantics(self):
        cases = (
            ("적극 매수", "long", "up"),
            ("매수", "long", "up"),
            ("추가 매수", "long", "up"),
            ("분할 매수", "long", "up"),
            ("매수 추천", "long", "up"),
            ("보유", "long", "not_down"),
            ("보유 관찰", "long", "not_down"),
            ("박스권 관망", "long", "not_down"),
            ("흔들기 관찰", "long", "not_down"),
            ("관망", "cash", "flat"),
            ("비중축소", "cash", "down"),
            ("비중 축소", "cash", "down"),
            ("매도", "cash", "down"),
            ("적극 매도", "cash", "down"),
            ("비중축소/매도", "cash", "down"),
            ("매도 고려", "cash", "down"),
            # Localized risk-control suffixes must not hide the underlying label.
            ("매수 (리스크 통제로 하향)", "long", "up"),
            ("관망 (리스크 통제로 하향)", "cash", "flat"),
            ("비중축소/매도 (리스크 통제로 하향)", "cash", "down"),
            # Postfix Korean negation must not create a false signal.
            ("매수하지 마세요", "cash", "flat"),
            ("매도하지 마세요", "cash", "flat"),
            ("매수 금지", "cash", "flat"),
            ("매수 보류", "cash", "flat"),
            ("매수 중지", "cash", "flat"),
            ("매수 지양", "cash", "flat"),
            ("보유하지 마세요", "cash", "flat"),
            ("비중축소하지 마세요", "cash", "flat"),
            ("매수할 수 없어요", "cash", "flat"),
            ("매수하지 말고 관망", "cash", "flat"),
            ("관망하지 말고 매수", "long", "up"),
            ("매도하지 말고 보유", "long", "not_down"),
            ("관망 후 매수", "cash", "flat"),
            ("매수 후 관망", "long", "up"),
            ("매수 말고 관망", "cash", "flat"),
            ("관망 말고 매수", "long", "up"),
            ("매수 불가", "cash", "flat"),
            ("매수 안 함", "cash", "flat"),
            ("미보유", "cash", "flat"),
            ("미보유 관망", "cash", "flat"),
            # A negation in a later parenthesis/clause must not cancel a valid signal.
            ("매수 (추격 금지)", "long", "up"),
            ("매수 추천, 추격 자제", "long", "up"),
            ("보유 중, 매도 금지", "long", "not_down"),
        )
        for advice, expected_position, expected_direction in cases:
            with self.subTest(advice=advice):
                self.assertEqual(
                    BacktestEngine.infer_position_recommendation(advice),
                    expected_position,
                )
                self.assertEqual(
                    BacktestEngine.infer_direction_expected(advice),
                    expected_direction,
                )

    def test_korean_buy_advice_simulates_long_trade(self):
        bars = self._bars(date(2024, 1, 1), [105], highs=[111], lows=[100])
        result = BacktestEngine.evaluate_single(
            operation_advice="매수",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0),
        )
        self.assertEqual(result["position_recommendation"], "long")
        self.assertEqual(result["direction_expected"], "up")
        self.assertEqual(result["simulated_entry_price"], 100.0)
        self.assertAlmostEqual(result["simulated_return_pct"], 5.0)

    def test_korean_negation_scope_is_direct(self):
        cases = (
            ("매수 추천 추격 금지", "long", "up"),
            ("매수 추천 추격 자제", "long", "up"),
            ("보유 유지 추가 매수 금지", "long", "not_down"),
            ("매수 추천 손절 철회", "long", "up"),
        )
        for advice, expected_position, expected_direction in cases:
            with self.subTest(advice=advice):
                self.assertEqual(
                    BacktestEngine.infer_position_recommendation(advice),
                    expected_position,
                )
                self.assertEqual(
                    BacktestEngine.infer_direction_expected(advice),
                    expected_direction,
                )

        negative_cases = (
            ("매수 추천하지 않음", "cash", "flat"),
            ("매수는 추천하지 않음", "cash", "flat"),
            ("매수 추천 철회", "cash", "flat"),
        )
        for advice, expected_position, expected_direction in negative_cases:
            with self.subTest(advice=advice):
                self.assertEqual(
                    BacktestEngine.infer_position_recommendation(advice),
                    expected_position,
                )
                self.assertEqual(
                    BacktestEngine.infer_direction_expected(advice),
                    expected_direction,
                )

    def test_korean_market_terms_are_not_action_signals(self):
        for advice in ("과매수", "과매도", "매수세", "매도세"):
            with self.subTest(advice=advice):
                self.assertEqual(
                    BacktestEngine.infer_position_recommendation(advice),
                    "cash",
                )
                self.assertEqual(
                    BacktestEngine.infer_direction_expected(advice),
                    "flat",
                )

        cases = (
            ("과매수 구간, 관망", "cash", "flat"),
            ("과매도 구간, 매수 고려", "long", "up"),
            ("매수세 약화, 관망", "cash", "flat"),
            ("매도세 둔화, 매수 기회", "long", "up"),
        )
        for advice, expected_position, expected_direction in cases:
            with self.subTest(advice=advice):
                self.assertEqual(
                    BacktestEngine.infer_position_recommendation(advice),
                    expected_position,
                )
                self.assertEqual(
                    BacktestEngine.infer_direction_expected(advice),
                    expected_direction,
                )

    def _assert_korean_advice_cases(self, cases):
        for advice, expected_position, expected_direction in cases:
            with self.subTest(advice=advice):
                self.assertEqual(
                    BacktestEngine.infer_position_recommendation(advice),
                    expected_position,
                )
                self.assertEqual(
                    BacktestEngine.infer_direction_expected(advice),
                    expected_direction,
                )

    def test_korean_avoidance_negation(self):
        cases = (
            ("추격 매수는 피하고 관망", "cash", "flat"),
            ("추격 매수는 피하세요", "cash", "flat"),
            ("추격 매수는 피하고 보유", "long", "not_down"),
            ("분할 매수를 피하고 관망", "cash", "flat"),
            ("매수는 피해야 한다", "cash", "flat"),
            ("추격 매수는 피해주세요", "cash", "flat"),
            ("추격 매수는 피해 주세요", "cash", "flat"),
            ("추격 매수는 피해", "cash", "flat"),
        )
        self._assert_korean_advice_cases(cases)

    def test_korean_fund_flow_terms_are_not_action_signals(self):
        cases = (
            ("순매수", "cash", "flat"),
            ("순매도", "cash", "flat"),
            ("외국인 순매수 증가, 관망", "cash", "flat"),
            ("외국인 순매도 감소, 매수 고려", "long", "up"),
            ("기관 순매수 감소, 매도 고려", "cash", "down"),
        )
        self._assert_korean_advice_cases(cases)

    def test_korean_slash_action_group_negation(self):
        cases = (
            ("비중축소/매도", "cash", "down"),
            ("비중축소/매도 추천", "cash", "down"),
            ("비중축소/매도 금지", "cash", "flat"),
            ("비중축소/매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소 / 매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소/매도 하지 마세요, 보유 유지", "long", "not_down"),
            ("비중축소/분할 매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소/분할매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소/전량 매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소/손절 매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소/일부 매도 금지, 보유 유지", "long", "not_down"),
            ("비중축소/절반 매도 금지, 보유 유지", "long", "not_down"),
            ("매수 / 매도 금지, 보유 유지", "long", "not_down"),
            ("매수/추가 매수", "long", "up"),
            ("매수/추가 매수 금지", "cash", "flat"),
            ("매수/추가매수 금지", "cash", "flat"),
            ("보유/관망", "long", "not_down"),
            ("매수/매도 금지", "cash", "flat"),
        )
        self._assert_korean_advice_cases(cases)

    def test_korean_conditional_clause_does_not_override_stance(self):
        cases = (
            ("보유 유지, 이탈 시 매도", "long", "not_down"),
            ("보유 유지, 이탈 시, 매도", "long", "not_down"),
            ("보유 이탈 시 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 분할 매도", "long", "not_down"),
            ("보유 유지, 이탈할 때 매도", "long", "not_down"),
            ("보유 유지, 이탈할 경우 매도", "long", "not_down"),
            ("보유 유지, 이탈하면 매도", "long", "not_down"),
            ("보유 유지, 이탈 시엔 매도", "long", "not_down"),
            ("보유 유지, 이탈할 때엔 매도", "long", "not_down"),
            ("보유 유지, 이탈 시에만 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 전량 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 손절 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 무조건 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 즉시 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 일부 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 절반 매도", "long", "not_down"),
            ("보유 유지, 오르면 매도", "long", "not_down"),
            ("보유 유지, 깨면 매도", "long", "not_down"),
            ("보유 유지, 지지선 깨면 매도", "long", "not_down"),
            ("보유 유지, 반등이 나면 매도", "long", "not_down"),
            ("보유 유지, 오면 매도", "long", "not_down"),
            ("보유 유지, 이탈한다면 매도", "long", "not_down"),
            ("보유 유지, 이탈할 거면 매도", "long", "not_down"),
            ("보유 유지, 이탈시 매도", "long", "not_down"),
            ("보유 유지, 이탈 시에는 매도", "long", "not_down"),
            ("이탈 시 매도", "cash", "flat"),
            ("이탈 시, 매도", "cash", "flat"),
            ("관망, 돌파 시 매수", "cash", "flat"),
            ("돌파 시 매수", "cash", "flat"),
            ("단기 조정 시 매수하고 장기 보유", "long", "not_down"),
            ("이탈 시 매도하고 현 수준 매수", "long", "up"),
            ("위험 시 매도하지 말고 매수", "long", "up"),
        )
        self._assert_korean_advice_cases(cases)

    def test_korean_lexical_si_myeon_words_are_not_conditional(self):
        cases = (
            ("즉시 매수", "long", "up"),
            ("즉시 매도", "cash", "down"),
            ("즉시 비중축소", "cash", "down"),
            ("수시 매수", "long", "up"),
            ("일시 매수", "long", "up"),
            ("동시 매수", "long", "up"),
            ("즉시 분할 매수", "long", "up"),
            ("반면 매수", "long", "up"),
            ("반드시 매수", "long", "up"),
            ("화면 매수", "long", "up"),
            ("당시 매수", "long", "up"),
            ("무시 매수", "long", "up"),
            ("공시 매수", "long", "up"),
            ("평상시 매수", "long", "up"),
            ("평상시 보유", "long", "not_down"),
        )
        self._assert_korean_advice_cases(cases)

    def test_korean_role_scope_and_composition_boundaries(self):
        cases = (
            ("보유 유지, 이탈 시 비중축소/매도", "long", "not_down"),
            ("보유 유지, 이탈 시 비중축소 / 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 비중축소/분할 매도", "long", "not_down"),
            ("보유 유지, 지지선 이탈 시: 분할 매도", "long", "not_down"),
            ("보유 유지, 이탈 시 비중축소/매도 금지", "long", "not_down"),
            ("이탈 시 비중축소/매도", "cash", "flat"),
            ("현금 보유, 관망", "cash", "flat"),
            ("현금 보유", "cash", "flat"),
            ("현금을 보유, 관망", "cash", "flat"),
            ("예수금 보유, 관망", "cash", "flat"),
            ("비현금 보유, 관망", "long", "not_down"),
            ("비예수금 보유, 관망", "long", "not_down"),
            ("현금 보유, 매수 고려", "long", "up"),
            ("매수가 95원 이하라면 매수, 그 전엔 관망", "cash", "flat"),
            ("매수가 95원 이하라면 매수", "cash", "flat"),
            ("매도가 95원 이상이면 매도", "cash", "flat"),
            ("매수가 95원 이하라면 매수하고 장기 보유", "long", "not_down"),
            ("매도 대신 보유", "long", "not_down"),
            ("관망 대신 매수", "long", "up"),
            ("매도하는 대신 보유", "long", "not_down"),
            ("매도 대신에 보유", "long", "not_down"),
            ("매수/매도 대신 보유", "long", "not_down"),
            ("매도 대신 매수", "long", "up"),
            ("공매도 증가, 보유 유지", "long", "not_down"),
            ("공매도 증가, 관망", "cash", "flat"),
            ("공매도 증가, 매수 고려", "long", "up"),
            ("현금 보유, 이탈 시 비중축소/매도", "cash", "flat"),
            ("현금 보유, 관망 대신 매수", "long", "up"),
            ("공매도 증가, 관망 대신 매수", "long", "up"),
            ("현금 보유, 매수가 95원 이하라면 매수", "cash", "flat"),
            ("비중축소/매도", "cash", "down"),
            ("비중축소/매도 금지, 보유 유지", "long", "not_down"),
            ("보유 유지, 이탈 시 매도", "long", "not_down"),
            ("현금 보유, 매수", "long", "up"),
        )
        self._assert_korean_advice_cases(cases)

    def test_wait_then_buy_classified_as_cash(self):
        # "wait" matches first in priority order → cash
        pos = BacktestEngine.infer_position_recommendation("wait for a dip then buy")
        self.assertEqual(pos, "cash")

    def test_wait_phrase_before_bullish_phrases_stays_wait(self):
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("先观望再买入"),
            "cash",
        )
        self.assertEqual(
            BacktestEngine.infer_direction_expected("先观望再买入"),
            "flat",
        )
        self.assertEqual(
            BacktestEngine.infer_position_recommendation("观望后买入"),
            "cash",
        )
        self.assertEqual(
            BacktestEngine.infer_direction_expected("观望后买入"),
            "flat",
        )

    def test_gap_down_below_stop_loss_fills_at_open_price(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float
            high: float
            low: float
            close: float

        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        gap_bars = [
            OhlcBar(date=date(2024, 1, 2), open=88.0, high=91.0, low=87.0, close=89.0),
            OhlcBar(date=date(2024, 1, 3), open=89.0, high=92.0, low=88.0, close=90.0),
        ]
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=gap_bars,
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertTrue(res["hit_stop_loss"])
        self.assertEqual(res["first_hit"], "stop_loss")
        self.assertEqual(res["simulated_exit_price"], 88.0)
        self.assertAlmostEqual(res["simulated_return_pct"], -12.0)

        # Normal intraday breakdown from open >= stop_loss still fills at stop_loss
        intraday_bars = [
            OhlcBar(date=date(2024, 1, 2), open=97.5, high=98.0, low=93.0, close=94.0),
            OhlcBar(date=date(2024, 1, 3), open=94.0, high=95.0, low=92.0, close=93.0),
        ]
        res_intraday = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=intraday_bars,
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_intraday["simulated_exit_price"], 95.0)
        self.assertAlmostEqual(res_intraday["simulated_return_pct"], -5.0)

    def test_gap_up_above_take_profit_wins_when_stop_is_also_touched(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float
            high: float
            low: float
            close: float

        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = [
            OhlcBar(date=date(2024, 1, 2), open=115.0, high=116.0, low=90.0, close=92.0),
            OhlcBar(date=date(2024, 1, 3), open=92.0, high=93.0, low=91.0, close=92.0),
        ]
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=bars,
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )

        self.assertEqual(res["first_hit"], "take_profit")
        self.assertEqual(res["simulated_exit_reason"], "take_profit")
        self.assertEqual(res["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res["simulated_return_pct"], 10.0)

    def test_gap_down_below_stop_loss_wins_when_take_profit_is_also_touched(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float
            high: float
            low: float
            close: float

        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = [
            OhlcBar(date=date(2024, 1, 2), open=90.0, high=115.0, low=89.0, close=92.0),
            OhlcBar(date=date(2024, 1, 3), open=92.0, high=93.0, low=91.0, close=92.0),
        ]
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=bars,
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )

        self.assertEqual(res["first_hit"], "stop_loss")
        self.assertEqual(res["simulated_exit_reason"], "stop_loss")
        self.assertEqual(res["simulated_exit_price"], 90.0)
        self.assertAlmostEqual(res["simulated_return_pct"], -10.0)

    def test_same_bar_hits_with_open_inside_targets_stay_ambiguous(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float
            high: float
            low: float
            close: float

        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = [
            OhlcBar(date=date(2024, 1, 2), open=105.0, high=116.0, low=90.0, close=92.0),
            OhlcBar(date=date(2024, 1, 3), open=92.0, high=93.0, low=91.0, close=92.0),
        ]
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=bars,
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )

        self.assertEqual(res["first_hit"], "ambiguous")
        self.assertEqual(res["simulated_exit_reason"], "ambiguous_stop_loss")
        self.assertEqual(res["simulated_exit_price"], 95.0)
        self.assertAlmostEqual(res["simulated_return_pct"], -5.0)


if __name__ == "__main__":
    unittest.main()
