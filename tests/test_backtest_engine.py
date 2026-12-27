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

    def test_evaluate_single_rejects_non_finite_start_price(self):
        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0)
        bars = [Bar(date(2024, 1, 2), high=105, low=99, close=103)]
        for bad_start in (math.nan, math.inf, -math.inf):
            with self.subTest(start_price=bad_start):
                res = BacktestEngine.evaluate_single(
                    operation_advice="买入",
                    analysis_date=date(2024, 1, 1),
                    start_price=bad_start,
                    forward_bars=bars,
                    stop_loss=95,
                    take_profit=110,
                    config=cfg,
                )
                self.assertEqual(res["eval_status"], "error")

    def test_evaluate_single_rejects_non_finite_end_close_and_preserves_missing_close_exit(self):
        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0)
        for bad_close in (math.nan, math.inf, -math.inf):
            with self.subTest(end_close=bad_close):
                res = BacktestEngine.evaluate_single(
                    operation_advice="买入",
                    analysis_date=date(2024, 1, 1),
                    start_price=100.0,
                    forward_bars=[Bar(date(2024, 1, 2), high=105, low=95, close=bad_close)],
                    stop_loss=90.0,
                    take_profit=110.0,
                    config=cfg,
                )
                self.assertEqual(res["eval_status"], "error")
                self.assertIsNone(res["end_close"])
                self.assertEqual(res["start_price"], 100.0)

        two_day_cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        missing_close_with_tp_hit = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                Bar(date(2024, 1, 2), high=112.0, low=99.0, close=108.0),
                Bar(date(2024, 1, 3), high=109.0, low=105.0, close=None),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=two_day_cfg,
        )
        self.assertEqual(missing_close_with_tp_hit["eval_status"], "completed")
        self.assertIsNone(missing_close_with_tp_hit["end_close"])
        self.assertIsNone(missing_close_with_tp_hit["stock_return_pct"])
        self.assertIsNone(missing_close_with_tp_hit["outcome"])
        self.assertIsNone(missing_close_with_tp_hit["direction_correct"])
        self.assertTrue(missing_close_with_tp_hit["hit_take_profit"])
        self.assertFalse(missing_close_with_tp_hit["hit_stop_loss"])
        self.assertEqual(missing_close_with_tp_hit["first_hit"], "take_profit")
        self.assertEqual(missing_close_with_tp_hit["simulated_exit_price"], 110.0)
        self.assertEqual(missing_close_with_tp_hit["simulated_return_pct"], 10.0)

    def test_evaluate_single_ignores_non_finite_bounds_and_targets(self):
        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0)
        bar_with_bad_bounds = Bar(date(2024, 1, 2), high=math.inf, low=-math.inf, close=103.0)

        res_valid_targets = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[bar_with_bad_bounds],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_valid_targets["eval_status"], "completed")
        self.assertEqual(res_valid_targets["stock_return_pct"], 3.0)
        self.assertIsNone(res_valid_targets["max_high"])
        self.assertIsNone(res_valid_targets["min_low"])
        self.assertIsNone(res_valid_targets["hit_stop_loss"])
        self.assertIsNone(res_valid_targets["hit_take_profit"])
        self.assertEqual(res_valid_targets["first_hit"], "not_applicable")
        self.assertIsNone(res_valid_targets["simulated_exit_price"])
        self.assertIsNone(res_valid_targets["simulated_return_pct"])
        self.assertIsNone(res_valid_targets["simulated_exit_reason"])

        two_day_cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        res_day1_inf_day2_sl = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                Bar(date(2024, 1, 2), high=math.inf, low=99.0, close=102.0),
                Bar(date(2024, 1, 3), high=105.0, low=94.0, close=96.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=two_day_cfg,
        )
        self.assertEqual(res_day1_inf_day2_sl["eval_status"], "completed")
        self.assertIsNone(res_day1_inf_day2_sl["hit_stop_loss"])
        self.assertIsNone(res_day1_inf_day2_sl["hit_take_profit"])
        self.assertEqual(res_day1_inf_day2_sl["first_hit"], "not_applicable")
        self.assertIsNone(res_day1_inf_day2_sl["simulated_return_pct"])

        res_day1_tp_day2_inf = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                Bar(date(2024, 1, 2), high=112.0, low=99.0, close=109.0),
                Bar(date(2024, 1, 3), high=math.inf, low=105.0, close=107.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=two_day_cfg,
        )
        self.assertTrue(res_day1_tp_day2_inf["hit_take_profit"])
        self.assertEqual(res_day1_tp_day2_inf["first_hit"], "take_profit")
        self.assertEqual(res_day1_tp_day2_inf["simulated_return_pct"], 10.0)

        for bad_target in (math.nan, math.inf):
            with self.subTest(stop_loss=bad_target):
                res_bad_target = BacktestEngine.evaluate_single(
                    operation_advice="买入",
                    analysis_date=date(2024, 1, 1),
                    start_price=100.0,
                    forward_bars=[Bar(date(2024, 1, 2), high=104.0, low=99.0, close=103.0)],
                    stop_loss=bad_target,
                    take_profit=110.0,
                    config=cfg,
                )
                self.assertEqual(res_bad_target["eval_status"], "completed")
                self.assertEqual(res_bad_target["simulated_exit_reason"], "invalid_targets")
                self.assertIsNone(res_bad_target["stop_loss"])
                self.assertIsNone(res_bad_target["simulated_return_pct"])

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

    def test_gap_down_open_stop_loss_succeeds_without_intraday_low_and_rejects_nonfinite_open(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float | None
            high: float | None
            low: float | None
            close: float

        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="v1.2")
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=90.0, high=92.0, low=None, close=91.0),
            ],
            stop_loss=95.0,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "completed")
        self.assertTrue(res["hit_stop_loss"])
        self.assertEqual(res["first_hit"], "stop_loss")
        self.assertEqual(res["simulated_exit_price"], 90.0)
        self.assertAlmostEqual(res["simulated_return_pct"], -10.0)

        res_bad_open = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=math.nan, high=92.0, low=89.0, close=91.0),
            ],
            stop_loss=95.0,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res_bad_open["first_hit"], "not_applicable")
        self.assertIsNone(res_bad_open["simulated_return_pct"])

    def test_gap_open_stop_loss_ignores_missing_high_and_tp_ignores_nonfinite_open_when_high_hits(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float | None
            high: float | None
            low: float | None
            close: float | None

        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="v1.2")

        # OR-COR-67fe42c2: dual SL+TP with open <= stop_loss and missing high still stops out at open
        res_dual_missing_high = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=90.0, high=None, low=88.0, close=91.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_dual_missing_high["eval_status"], "completed")
        self.assertTrue(res_dual_missing_high["hit_stop_loss"])
        self.assertFalse(res_dual_missing_high["hit_take_profit"])
        self.assertEqual(res_dual_missing_high["first_hit"], "stop_loss")
        self.assertEqual(res_dual_missing_high["simulated_exit_price"], 90.0)
        self.assertAlmostEqual(res_dual_missing_high["simulated_return_pct"], -10.0)

        # OR-COR-3e1bcf72: dual SL+TP with open >= take_profit and missing low still takes profit at TP
        res_dual_missing_low_open_tp = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=112.0, high=113.0, low=None, close=111.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_dual_missing_low_open_tp["eval_status"], "completed")
        self.assertFalse(res_dual_missing_low_open_tp["hit_stop_loss"])
        self.assertTrue(res_dual_missing_low_open_tp["hit_take_profit"])
        self.assertEqual(res_dual_missing_low_open_tp["first_hit"], "take_profit")
        self.assertEqual(res_dual_missing_low_open_tp["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_dual_missing_low_open_tp["simulated_return_pct"], 10.0)

        # OR-COR-a1a4366f: TP-only with non-finite open (+inf) still triggers TP when finite high >= TP
        res_tp_inf_open_hit = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=math.inf, high=112.0, low=99.0, close=108.0),
            ],
            stop_loss=None,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_tp_inf_open_hit["eval_status"], "completed")
        self.assertTrue(res_tp_inf_open_hit["hit_take_profit"])
        self.assertEqual(res_tp_inf_open_hit["first_hit"], "take_profit")
        self.assertEqual(res_tp_inf_open_hit["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_tp_inf_open_hit["simulated_return_pct"], 10.0)

        # Finite high < TP with non-finite open (+inf) does not falsely trigger TP and exits at window_end;
        # missing high with non-finite open stays undecidable (not_applicable).
        res_tp_inf_open_miss = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=math.inf, high=105.0, low=99.0, close=103.0),
            ],
            stop_loss=None,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_tp_inf_open_miss["first_hit"], "neither")
        self.assertEqual(res_tp_inf_open_miss["simulated_exit_price"], 103.0)
        self.assertAlmostEqual(res_tp_inf_open_miss["simulated_return_pct"], 3.0)

        res_tp_inf_open_missing_high = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=math.inf, high=None, low=99.0, close=103.0),
            ],
            stop_loss=None,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_tp_inf_open_missing_high["first_hit"], "not_applicable")
        self.assertIsNone(res_tp_inf_open_missing_high["simulated_exit_price"])

        # OR-COR-be81a3fd: open >= TP with missing low still resolves to take_profit even if close <= SL
        res_open_tp_close_sl = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=112.0, high=113.0, low=None, close=92.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_open_tp_close_sl["first_hit"], "take_profit")
        self.assertFalse(res_open_tp_close_sl["hit_stop_loss"])
        self.assertTrue(res_open_tp_close_sl["hit_take_profit"])
        self.assertEqual(res_open_tp_close_sl["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_open_tp_close_sl["simulated_return_pct"], 10.0)

        # OR-COR-284e8f35: day1 open=+inf with finite low > SL and high < TP continues to day2 TP hit
        two_day_cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0, engine_version="v1.2")
        res_day1_inf_open_day2_tp = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=math.inf, high=106.0, low=98.0, close=103.0),
                OhlcBar(date=date(2024, 1, 3), open=103.0, high=112.0, low=98.0, close=108.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=two_day_cfg,
        )
        self.assertEqual(res_day1_inf_open_day2_tp["first_hit"], "take_profit")
        self.assertEqual(res_day1_inf_open_day2_tp["first_hit_trading_days"], 2)
        self.assertEqual(res_day1_inf_open_day2_tp["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_day1_inf_open_day2_tp["simulated_return_pct"], 10.0)

        # OR-COR-0385bf0b (case 1): dual SL+TP with open=+inf, finite low > SL, high >= TP -> take_profit
        res_dual_inf_open_tp = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=math.inf, high=112.0, low=99.0, close=108.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_dual_inf_open_tp["first_hit"], "take_profit")
        self.assertEqual(res_dual_inf_open_tp["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_dual_inf_open_tp["simulated_return_pct"], 10.0)

        # OR-COR-0385bf0b (case 2): dual SL+TP with high=None, low > SL, close >= TP -> take_profit
        res_dual_missing_high_close_tp = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=100.0, high=None, low=99.0, close=112.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_dual_missing_high_close_tp["first_hit"], "take_profit")
        self.assertEqual(res_dual_missing_high_close_tp["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_dual_missing_high_close_tp["simulated_return_pct"], 10.0)

        # OR-COR-a53803a9 (engine): SL-only with open=None (e.g. NaN persisted as NULL) and low < SL
        # (even when high > SL) cannot determine gap-open fill price min(stop_loss, open) -> not_applicable
        for bar in (
            OhlcBar(date=date(2024, 1, 2), open=None, high=92.0, low=89.0, close=91.0),
            OhlcBar(date=date(2024, 1, 2), open=None, high=105.0, low=89.0, close=101.0),
        ):
            res_null_open_gap_down_sl = BacktestEngine.evaluate_single(
                operation_advice="买入",
                analysis_date=date(2024, 1, 1),
                start_price=100.0,
                forward_bars=[bar],
                stop_loss=95.0,
                take_profit=None,
                config=cfg,
            )
            self.assertEqual(res_null_open_gap_down_sl["first_hit"], "not_applicable")
            self.assertIsNone(res_null_open_gap_down_sl["simulated_exit_price"])
            self.assertIsNone(res_null_open_gap_down_sl["simulated_return_pct"])

        # OR-COM-24b74f4f aligned with upstream #2920:
        # open inside (SL, TP) remains ambiguous; gap-up open >= TP resolves to take_profit on v1.2
        # while legacy v1.1 stays ambiguous.
        res_full_ohlc_ambiguous = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[
                OhlcBar(date=date(2024, 1, 2), open=105.0, high=114.0, low=93.0, close=100.0),
            ],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_full_ohlc_ambiguous["first_hit"], "ambiguous")
        self.assertEqual(res_full_ohlc_ambiguous["simulated_exit_reason"], "ambiguous_stop_loss")
        self.assertEqual(res_full_ohlc_ambiguous["simulated_exit_price"], 95.0)
        self.assertAlmostEqual(res_full_ohlc_ambiguous["simulated_return_pct"], -5.0)

        gap_up_both_bar = OhlcBar(date=date(2024, 1, 2), open=112.0, high=114.0, low=93.0, close=100.0)
        res_full_ohlc_gap_up_v12 = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[gap_up_both_bar],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_full_ohlc_gap_up_v12["first_hit"], "take_profit")
        self.assertEqual(res_full_ohlc_gap_up_v12["simulated_exit_reason"], "take_profit")
        self.assertEqual(res_full_ohlc_gap_up_v12["simulated_exit_price"], 110.0)
        self.assertAlmostEqual(res_full_ohlc_gap_up_v12["simulated_return_pct"], 10.0)

        res_full_ohlc_gap_up_v11 = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[gap_up_both_bar],
            stop_loss=95.0,
            take_profit=110.0,
            config=EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="v1.1"),
        )
        self.assertEqual(res_full_ohlc_gap_up_v11["first_hit"], "ambiguous")
        self.assertEqual(res_full_ohlc_gap_up_v11["simulated_exit_price"], 95.0)

        # OR-COR-e419d223: exact-touch low == SL proves open >= SL so NaN->NULL and +inf open both fill at SL
        for exact_open in (None, math.inf):
            res_exact_touch_sl = BacktestEngine.evaluate_single(
                operation_advice="买入",
                analysis_date=date(2024, 1, 1),
                start_price=100.0,
                forward_bars=[
                    OhlcBar(date=date(2024, 1, 2), open=exact_open, high=104.0, low=95.0, close=100.0),
                ],
                stop_loss=95.0,
                take_profit=None,
                config=cfg,
            )
            self.assertEqual(res_exact_touch_sl["first_hit"], "stop_loss")
            self.assertEqual(res_exact_touch_sl["simulated_exit_price"], 95.0)
            self.assertAlmostEqual(res_exact_touch_sl["simulated_return_pct"], -5.0)

        # OR-COR-e419d223 (flat bar): high == low pins open to the single traded price
        for flat_open in (90.0, None, math.inf):
            res_flat_bar_sl = BacktestEngine.evaluate_single(
                operation_advice="买入",
                analysis_date=date(2024, 1, 1),
                start_price=100.0,
                forward_bars=[
                    OhlcBar(date=date(2024, 1, 2), open=flat_open, high=90.0, low=90.0, close=90.0),
                ],
                stop_loss=95.0,
                take_profit=None,
                config=cfg,
            )
            self.assertEqual(res_flat_bar_sl["first_hit"], "stop_loss")
            self.assertEqual(res_flat_bar_sl["simulated_exit_price"], 90.0)
            self.assertAlmostEqual(res_flat_bar_sl["simulated_return_pct"], -10.0)

    def test_low_only_take_profit_and_high_only_stop_loss_under_v1_and_v1_2(self):
        @dataclass
        class OhlcBar:
            date: date
            open: float | None
            high: float | None
            low: float | None
            close: float | None

        cfg_v1 = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="v1")
        cfg_v12 = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="v1.2")

        # OR-COR-bf1c8a27: low >= TP proves TP hit (and low > SL rules out SL) under both v1 and v1.2
        low_only_tp_bar = OhlcBar(date=date(2024, 1, 2), open=None, high=None, low=112.0, close=None)
        for cfg in (cfg_v1, cfg_v12):
            res_tp = BacktestEngine.evaluate_single(
                operation_advice="买入",
                analysis_date=date(2024, 1, 1),
                start_price=100.0,
                forward_bars=[low_only_tp_bar],
                stop_loss=95.0,
                take_profit=110.0,
                config=cfg,
            )
            self.assertEqual(res_tp["first_hit"], "take_profit")
            self.assertFalse(res_tp["hit_stop_loss"])
            self.assertTrue(res_tp["hit_take_profit"])
            self.assertEqual(res_tp["simulated_exit_price"], 110.0)
            self.assertAlmostEqual(res_tp["simulated_return_pct"], 10.0)

        # Symmetric high <= SL: v1 fills at SL; v1.2 with open=None cannot determine min(SL, open);
        # v1.2 with finite open=90.0 fills at open=90.0.
        high_only_sl_null_open = OhlcBar(date=date(2024, 1, 2), open=None, high=90.0, low=None, close=None)
        res_sl_v1 = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[high_only_sl_null_open],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg_v1,
        )
        self.assertEqual(res_sl_v1["first_hit"], "stop_loss")
        self.assertEqual(res_sl_v1["simulated_exit_price"], 95.0)
        self.assertAlmostEqual(res_sl_v1["simulated_return_pct"], -5.0)

        res_sl_v12_null_open = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[high_only_sl_null_open],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg_v12,
        )
        self.assertEqual(res_sl_v12_null_open["eval_status"], "error")
        self.assertIsNone(res_sl_v12_null_open["end_close"])

        res_sl_v12_null_open_with_close = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[OhlcBar(date=date(2024, 1, 2), open=None, high=90.0, low=None, close=88.0)],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg_v12,
        )
        self.assertEqual(res_sl_v12_null_open_with_close["eval_status"], "completed")
        self.assertEqual(res_sl_v12_null_open_with_close["first_hit"], "not_applicable")
        self.assertIsNone(res_sl_v12_null_open_with_close["simulated_exit_price"])

        res_sl_v12_open = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[OhlcBar(date=date(2024, 1, 2), open=90.0, high=90.0, low=None, close=None)],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg_v12,
        )
        self.assertEqual(res_sl_v12_open["first_hit"], "stop_loss")
        self.assertEqual(res_sl_v12_open["simulated_exit_price"], 90.0)
        self.assertAlmostEqual(res_sl_v12_open["simulated_return_pct"], -10.0)

    def test_long_with_missing_end_close_and_no_early_exit_returns_error(self):
        cfg = EvaluationConfig(eval_window_days=1, neutral_band_pct=2.0, engine_version="v1.2")

        res_no_targets = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[Bar(date(2024, 1, 2), high=105.0, low=98.0, close=None)],
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res_no_targets["eval_status"], "error")
        self.assertIsNone(res_no_targets["end_close"])
        self.assertEqual(res_no_targets["position_recommendation"], "long")

        res_targets_not_hit = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100.0,
            forward_bars=[Bar(date(2024, 1, 2), high=105.0, low=98.0, close=None)],
            stop_loss=95.0,
            take_profit=110.0,
            config=cfg,
        )
        self.assertEqual(res_targets_not_hit["eval_status"], "error")
        self.assertIsNone(res_targets_not_hit["end_close"])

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
