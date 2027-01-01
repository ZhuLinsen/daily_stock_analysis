# -*- coding: utf-8 -*-
"""Unit tests for BacktestEngine.compute_summary()."""

import math
import unittest
from dataclasses import dataclass

from src.core.backtest_engine import BacktestEngine


@dataclass
class FakeRow:
    eval_status: str = "completed"
    position_recommendation: str = "long"
    outcome: str = "win"
    direction_correct: bool | None = True
    stock_return_pct: float | None = 1.0
    simulated_return_pct: float | None = 1.0
    hit_stop_loss: bool | None = False
    hit_take_profit: bool | None = False
    first_hit: str | None = "neither"
    first_hit_trading_days: int | None = None
    operation_advice: str | None = "买入"


class BacktestSummaryTestCase(unittest.TestCase):
    def test_trigger_rates_use_applicable_denominators(self) -> None:
        # One row has stop-loss configured, one row doesn't.
        rows = [
            FakeRow(hit_stop_loss=True, hit_take_profit=None, first_hit="stop_loss"),
            FakeRow(hit_stop_loss=None, hit_take_profit=True, first_hit="take_profit"),
        ]

        summary = BacktestEngine.compute_summary(
            results=rows,
            scope="stock",
            code="600519",
            eval_window_days=3,
            engine_version="v1",
        )

        # stop_loss_trigger_rate denominator should be 1 (only applicable row)
        self.assertEqual(summary["stop_loss_trigger_rate"], 100.0)

        # take_profit_trigger_rate denominator should be 1 (only applicable row)
        self.assertEqual(summary["take_profit_trigger_rate"], 100.0)

        # ambiguous_rate denominator should be 2 (any target applicable)
        self.assertEqual(summary["ambiguous_rate"], 0.0)

    def test_average_ignores_non_finite_values_in_summary(self) -> None:
        mixed_rows = [
            FakeRow(
                stock_return_pct=10.0,
                simulated_return_pct=8.0,
                hit_stop_loss=False,
                hit_take_profit=True,
                first_hit="take_profit",
                first_hit_trading_days=2,
            ),
            FakeRow(
                stock_return_pct=math.nan,
                simulated_return_pct=math.inf,
                hit_stop_loss=False,
                hit_take_profit=True,
                first_hit="take_profit",
                first_hit_trading_days=-math.inf,
            ),
            FakeRow(
                stock_return_pct=-math.inf,
                simulated_return_pct=-4.0,
                hit_stop_loss=True,
                hit_take_profit=False,
                first_hit="stop_loss",
                first_hit_trading_days=4,
            ),
        ]
        summary = BacktestEngine.compute_summary(
            results=mixed_rows,
            scope="stock",
            code="600519",
            eval_window_days=5,
            engine_version="v1",
        )
        self.assertEqual(summary["completed_count"], 1)
        self.assertEqual(summary["win_count"], 1)
        self.assertEqual(summary["loss_count"], 0)
        self.assertEqual(summary["win_rate_pct"], 100.0)
        self.assertEqual(summary["avg_stock_return_pct"], 10.0)
        self.assertEqual(summary["avg_simulated_return_pct"], 8.0)
        self.assertEqual(summary["avg_days_to_first_hit"], 2.0)

        valid_loss_with_legacy_inf = [
            FakeRow(
                outcome="loss",
                direction_correct=False,
                stock_return_pct=-10.0,
                simulated_return_pct=-10.0,
                hit_stop_loss=False,
                hit_take_profit=False,
                first_hit="neither",
            ),
            FakeRow(
                outcome="win",
                direction_correct=True,
                stock_return_pct=math.inf,
                simulated_return_pct=math.inf,
                hit_stop_loss=False,
                hit_take_profit=False,
                first_hit="neither",
            ),
        ]
        legacy_summary = BacktestEngine.compute_summary(
            results=valid_loss_with_legacy_inf,
            scope="stock",
            code="600519",
            eval_window_days=5,
            engine_version="v1",
        )
        self.assertEqual(legacy_summary["completed_count"], 1)
        self.assertEqual(legacy_summary["win_count"], 0)
        self.assertEqual(legacy_summary["loss_count"], 1)
        self.assertEqual(legacy_summary["win_rate_pct"], 0.0)
        self.assertEqual(legacy_summary["avg_stock_return_pct"], -10.0)
        self.assertEqual(legacy_summary["avg_simulated_return_pct"], -10.0)
        self.assertEqual(legacy_summary["diagnostics"]["eval_status"].get("error"), 1)

        only_non_finite_rows = [
            FakeRow(
                stock_return_pct=math.nan,
                simulated_return_pct=math.inf,
                hit_stop_loss=False,
                hit_take_profit=True,
                first_hit="take_profit",
                first_hit_trading_days=math.nan,
            )
        ]
        only_bad = BacktestEngine.compute_summary(
            results=only_non_finite_rows,
            scope="stock",
            code="600519",
            eval_window_days=5,
            engine_version="v1",
        )
        self.assertEqual(only_bad["completed_count"], 0)
        self.assertIsNone(only_bad["win_rate_pct"])
        self.assertIsNone(only_bad["avg_stock_return_pct"])
        self.assertIsNone(only_bad["avg_simulated_return_pct"])
        self.assertIsNone(only_bad["avg_days_to_first_hit"])


if __name__ == "__main__":
    unittest.main()

