# -*- coding: utf-8 -*-
"""Tests for benchmark comparison in backtest summaries."""

from dataclasses import dataclass
from datetime import date

from src.services.backtest_benchmark import build_benchmark_metrics, resolve_benchmark_for_code


@dataclass
class _Bar:
    close: float


class _FakeStockRepo:
    def __init__(self, bars):
        self.bars = bars
        self.daily_calls = 0

    def get_latest(self, code, days=1):
        return [bar for (symbol, target_date), bar in self.bars.items()
                if symbol == code and isinstance(target_date, date)]

    def get_daily_on_date(self, *, code, target_date):
        self.daily_calls += 1
        start = self.bars.get((code, target_date))
        return _Bar(start) if start is not None else None

    def get_forward_bars(self, *, code, analysis_date, eval_window_days):
        values = self.bars.get((code, "forward", analysis_date))
        if not values:
            return []
        return [_Bar(value) for value in values[:eval_window_days]]


class _Row:
    def __init__(
        self,
        code,
        *,
        analysis_date=date(2024, 1, 2),
        eval_start_date=date(2024, 1, 2),
        eval_end_date=date(2024, 1, 3),
        simulated=10.0,
        status="completed",
        eval_window_days=2,
    ):
        self.code = code
        self.analysis_date = analysis_date
        self.eval_start_date = eval_start_date
        self.eval_end_date = eval_end_date
        self.eval_window_days = eval_window_days
        self.simulated_return_pct = simulated
        self.eval_status = status
        self.engine_version = "v1.2"
        self.analysis_history_id = id(self)


class TestBacktestBenchmark:
    def test_cn_benchmark_and_excess_return_aggregate(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 2)): 100.0,
            ("sh000300", date(2024, 1, 4)): 105.0,
            ("sh000300", date(2024, 1, 3)): 105.0,
            ("sh000300", date(2024, 1, 5)): 105.0,
        })
        rows = [
            _Row("600519", simulated=10.0, eval_end_date=date(2024, 1, 4)),
            _Row("000001", analysis_date=date(2024, 1, 3), eval_start_date=date(2024, 1, 3),
                 eval_end_date=date(2024, 1, 5), simulated=-2.0),
        ]

        metrics = build_benchmark_metrics(rows, repo)

        assert metrics["status"] == "ok"
        assert metrics["symbols"] == ["sh000300"]
        assert metrics["completed_count"] == 2
        assert metrics["aligned_count"] == 2
        assert metrics["avg_benchmark_return_pct"] == 2.5
        assert metrics["avg_aligned_simulated_return_pct"] == 4.0
        assert metrics["avg_excess_return_pct"] == 1.5

    def test_missing_or_unsupported_benchmark_degrades(self):
        repo = _FakeStockRepo({})
        rows = [
            _Row("600519", simulated=5.0),
            _Row("7203.T", simulated=5.0),
        ]

        metrics = build_benchmark_metrics(rows, repo)

        assert metrics["status"] == "unavailable"
        assert metrics["symbols"] == []
        assert metrics["avg_benchmark_return_pct"] is None
        assert metrics["avg_excess_return_pct"] is None

    def test_partial_alignment_reports_comparable_simulated_return(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 2)): 100.0,
            ("sh000300", date(2024, 1, 4)): 102.0,
        })
        rows = [
            _Row("600519", simulated=5.0, eval_end_date=date(2024, 1, 4)),
            _Row("000001", analysis_date=date(2024, 1, 3), eval_start_date=date(2024, 1, 3),
                 eval_end_date=date(2024, 1, 5), simulated=-10.0),
        ]

        metrics = build_benchmark_metrics(rows, repo)

        assert metrics["status"] == "partial"
        assert metrics["aligned_count"] == 1
        assert metrics["completed_count"] == 2
        assert metrics["avg_benchmark_return_pct"] == 2.0
        assert metrics["avg_aligned_simulated_return_pct"] == 5.0
        assert metrics["avg_excess_return_pct"] == 3.0

    def test_invalid_zero_benchmark_close_is_excluded(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 2)): 100.0,
            ("sh000300", date(2024, 1, 4)): 0.0,
        })
        rows = [_Row("600519", simulated=4.0, eval_end_date=date(2024, 1, 4))]

        metrics = build_benchmark_metrics(rows, repo)

        assert metrics["status"] == "unavailable"
        assert metrics["aligned_count"] == 0
        assert metrics["avg_benchmark_return_pct"] is None
        assert metrics["avg_excess_return_pct"] is None

    def test_missing_stock_end_date_does_not_fallback_to_benchmark_nth_bar(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 4)): 100.0,
            ("sh000300", date(2024, 1, 5)): 95.0,
            ("sh000300", "forward", date(2024, 1, 4)): [95.0],
        })
        row = _Row(
            "600519",
            analysis_date=date(2024, 1, 4),
            eval_start_date=date(2024, 1, 4),
            eval_end_date=None,
            simulated=4.0,
            eval_window_days=1,
        )

        metrics = build_benchmark_metrics([row], repo)

        assert metrics["status"] == "unavailable"
        assert metrics["aligned_count"] == 0

    def test_benchmark_window_uses_stored_evaluation_dates(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 4)): 100.0,
            ("sh000300", date(2024, 1, 5)): 105.0,
            ("sh000300", date(2024, 1, 8)): 110.0,
        })
        row = _Row(
            "600519",
            analysis_date=date(2024, 1, 5),
            eval_start_date=date(2024, 1, 4),
            eval_end_date=date(2024, 1, 5),
            simulated=4.0,
            eval_window_days=1,
        )

        metrics = build_benchmark_metrics([row], repo)

        assert metrics["status"] == "ok"
        assert metrics["avg_benchmark_return_pct"] == 5.0
        assert metrics["avg_excess_return_pct"] == -1.0

    def test_repeated_rows_reuse_cached_queries(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 2)): 100.0,
            ("sh000300", date(2024, 1, 4)): 105.0,
        })
        rows = [
            _Row("600519", simulated=4.0, eval_end_date=date(2024, 1, 4))
            for _ in range(100)
        ]

        metrics = build_benchmark_metrics(rows, repo)

        assert metrics["status"] == "ok"
        assert metrics["aligned_count"] == 100
        assert repo.daily_calls <= 2

    def test_rows_without_simulated_return_are_excluded_from_paired_metrics(self):
        repo = _FakeStockRepo({
            ("sh000300", date(2024, 1, 2)): 100.0,
            ("sh000300", date(2024, 1, 4)): 102.0,
            ("sh000300", date(2024, 1, 5)): 110.0,
        })
        rows = [
            _Row("600519", simulated=10.0, eval_end_date=date(2024, 1, 4)),
            _Row("000001", simulated=None, eval_end_date=date(2024, 1, 5)),
        ]

        metrics = build_benchmark_metrics(rows, repo)

        assert metrics["status"] == "partial"
        assert metrics["completed_count"] == 2
        assert metrics["aligned_count"] == 1
        assert metrics["excess_count"] == 1
        assert metrics["avg_benchmark_return_pct"] == 2.0
        assert metrics["avg_aligned_simulated_return_pct"] == 10.0
        assert metrics["avg_excess_return_pct"] == 8.0

    def test_resolve_benchmark_market_mapping(self):
        assert resolve_benchmark_for_code("600519")["symbol"] == "sh000300"
        assert resolve_benchmark_for_code("AAPL")["symbol"] == "SPX"
        assert resolve_benchmark_for_code("7203.T") is None
        assert resolve_benchmark_for_code("") is None
