# -*- coding: utf-8 -*-
"""
Tests for structured fundamental context (P0).
"""

import os
import sys
import time
import unittest
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from data_provider.base import DataFetcherManager
from src.analyzer import AnalysisResult, stabilize_decision_with_structure


class _DummyFetcher:
    def __init__(self, name: str, priority: int, rankings=None):
        self.name = name
        self.priority = priority
        self._rankings = rankings

    def get_sector_rankings(self, _n: int = 5):
        return self._rankings


class _DummyBoardFetcher:
    def __init__(self, name: str, priority: int, boards=None):
        self.name = name
        self.priority = priority
        self._boards = boards or []

    def get_belong_board(self, _stock_code: str):
        return self._boards


class TestFundamentalContext(unittest.TestCase):
    def test_supplied_quote_is_reused_across_markets(self) -> None:
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=0,
            fundamental_stage_timeout_seconds=1.0,
            fundamental_fetch_timeout_seconds=1.0,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(pe_ratio=12, pb_ratio=0, total_mv=100, circ_mv=80)
        bundle = {"status": "not_supported", "growth": {}, "earnings": {}}
        block = {"status": "not_supported", "data": {}, "source_chain": [], "errors": []}
        for code in ("600519", "AAPL", "HK00700"):
            for supplied in (quote, None):
                with self.subTest(code=code, quote=supplied):
                    manager = DataFetcherManager(fetchers=[])
                    with patch("src.config.get_config", return_value=cfg), \
                            patch.object(manager, "get_realtime_quote") as fetch_quote, \
                            patch.object(manager._fundamental_adapter, "get_fundamental_bundle", return_value=bundle), \
                            patch.object(manager, "_fetch_offshore_fundamental_bundle",
                                         return_value=(bundle, None, 0, "yfinance")), \
                            patch.object(manager, "get_capital_flow_context", return_value=block) as flow, \
                            patch.object(manager, "get_dragon_tiger_context", return_value=block), \
                            patch.object(manager, "get_board_context", return_value=block):
                        ctx = manager.get_fundamental_context(code, realtime_quote=supplied)
                    fetch_quote.assert_not_called()
                    self.assertEqual(ctx["valuation"]["data"]["pe_ratio"], 12 if supplied else None)
                    self.assertEqual(ctx["valuation"]["data"]["pb_ratio"], 0 if supplied else None)
                    if code == "600519":
                        self.assertGreater(flow.call_args.kwargs["budget_seconds"], 0)

    def test_slow_duplicate_quote_can_exhaust_budget_but_reuse_preserves_flow(self) -> None:
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True, fundamental_cache_ttl_seconds=0,
            fundamental_stage_timeout_seconds=1.0, fundamental_fetch_timeout_seconds=1.0,
            fundamental_retry_max=1,
        )
        budgets = []
        bundle = {"status": "not_supported", "growth": {}, "earnings": {}}
        block = {"status": "not_supported", "data": {}, "source_chain": [], "errors": []}
        for reuse in (False, True):
            manager = DataFetcherManager(fetchers=[])
            run = manager._run_with_retry

            def timed_run(fn, timeout, label, **kwargs):
                if label == "fundamental_valuation":
                    return None, "fundamental_valuation timeout", 1000
                return run(fn, timeout, label, **kwargs)

            with patch("src.config.get_config", return_value=cfg), \
                    patch.object(manager, "_run_with_retry", side_effect=timed_run), \
                    patch.object(manager._fundamental_adapter, "get_fundamental_bundle", return_value=bundle) as fetch_bundle, \
                    patch.object(manager, "get_capital_flow_context", return_value=block) as flow, \
                    patch.object(manager, "get_dragon_tiger_context", return_value=block), \
                    patch.object(manager, "get_board_context", return_value=block):
                manager.get_fundamental_context("600519", **({"realtime_quote": None} if reuse else {}))
            budgets.append(flow.call_args.kwargs["budget_seconds"])
            self.assertEqual(fetch_bundle.call_count, int(reuse))
        self.assertEqual(budgets[0], 0)
        self.assertGreater(budgets[1], 0)

    def test_not_supported_builder_uses_existing_fundamental_schema(self) -> None:
        manager = DataFetcherManager(fetchers=[])

        context = manager.build_not_supported_fundamental_context(
            "sh000016", "index target: fundamental modules skipped"
        )

        self.assertEqual(context["status"], "not_supported")
        self.assertTrue(context["coverage"])
        self.assertTrue(
            all(status == "not_supported" for status in context["coverage"].values())
        )
        self.assertEqual(
            context["errors"], ["index target: fundamental modules skipped"]
        )

    def test_offshore_market_returns_not_supported_when_adapter_empty(self) -> None:
        """When yfinance adapter has no data, offshore (US/HK) status is not_supported.

        capital_flow / dragon_tiger / boards stay not_supported regardless of
        adapter outcome since yfinance has no equivalent feed for those blocks.
        """
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=0,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        empty_bundle = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "belong_boards": [],
            "source_chain": [],
            "errors": [],
        }
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=None), \
                patch(
                    "data_provider.yfinance_fundamental_adapter.YfinanceFundamentalAdapter.get_fundamental_bundle",
                    return_value=empty_bundle,
                ):
            ctx = manager.get_fundamental_context("AAPL")
        self.assertEqual(ctx["market"], "us")
        self.assertEqual(ctx["status"], "not_supported")
        self.assertEqual(ctx["coverage"].get("growth"), "not_supported")
        self.assertEqual(ctx["coverage"].get("earnings"), "not_supported")
        self.assertEqual(ctx["coverage"].get("capital_flow"), "not_supported")
        self.assertEqual(ctx["coverage"].get("dragon_tiger"), "not_supported")
        self.assertEqual(ctx["coverage"].get("boards"), "not_supported")
        self.assertEqual(ctx.get("belong_boards"), [])

    def test_offshore_market_populates_blocks_when_adapter_has_data(self) -> None:
        """US/HK fundamental context surfaces yfinance bundle into growth/earnings/belong_boards."""
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=0,
            fundamental_stage_timeout_seconds=2.0,
            fundamental_fetch_timeout_seconds=1.5,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            pe_ratio=32.5,
            pb_ratio=58.2,
            total_mv=3.4e12,
            circ_mv=3.4e12,
            source=SimpleNamespace(value="longbridge"),
        )
        bundle = {
            "status": "partial",
            "growth": {
                "revenue_yoy": 16.5,
                "net_profit_yoy": 19.3,
                "roe": 141.4,
                "gross_margin": 47.8,
            },
            "earnings": {
                "financial_report": {
                    "report_date": "2026-03-31",
                    "revenue": 1.11e11,
                    "net_profit_parent": 2.95e10,
                    "operating_cash_flow": 2.87e10,
                    "roe": 141.4,
                    "currency": "USD",
                },
                "dividend": {
                    "events": [{
                        "event_date": "2026-05-11",
                        "ex_dividend_date": "2026-05-11",
                        "cash_dividend_per_share": 0.27,
                        "is_pre_tax": True,
                    }],
                    "ttm_event_count": 4,
                    "ttm_cash_dividend_per_share": 1.05,
                    "ttm_dividend_yield_pct": 0.36,
                },
            },
            "belong_boards": [
                {"name": "Technology", "type": "行业"},
                {"name": "Consumer Electronics", "type": "概念"},
            ],
            "source_chain": ["growth:yfinance.info"],
            "errors": [],
        }
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch(
                    "data_provider.yfinance_fundamental_adapter.YfinanceFundamentalAdapter.get_fundamental_bundle",
                    return_value=bundle,
                ):
            ctx = manager.get_fundamental_context("AAPL")
        self.assertEqual(ctx["market"], "us")
        # Offshore status considers valuation/growth/earnings plus any populated
        # capital_flow / boards blocks; "ok" when the populated blocks are ok.
        self.assertEqual(ctx["status"], "ok")
        self.assertEqual(ctx["coverage"].get("growth"), "ok")
        self.assertEqual(ctx["coverage"].get("earnings"), "ok")
        self.assertEqual(ctx["coverage"].get("capital_flow"), "not_supported")
        # belong_boards from the bundle surface the boards block (was hard-coded
        # not_supported before the Futu integration made it data-driven).
        self.assertEqual(ctx["coverage"].get("boards"), "ok")
        growth_data = ctx["growth"].get("data") or {}
        self.assertEqual(growth_data.get("revenue_yoy"), 16.5)
        self.assertEqual(growth_data.get("roe"), 141.4)
        financial_report = (ctx["earnings"].get("data") or {}).get("financial_report") or {}
        self.assertEqual(financial_report.get("currency"), "USD")
        self.assertEqual(financial_report.get("revenue"), 1.11e11)
        dividend = (ctx["earnings"].get("data") or {}).get("dividend") or {}
        self.assertEqual(dividend.get("ttm_cash_dividend_per_share"), 1.05)
        self.assertEqual(dividend.get("ttm_dividend_yield_pct"), 0.36)
        self.assertEqual(ctx.get("belong_boards"), [
            {"name": "Technology", "type": "行业"},
            {"name": "Consumer Electronics", "type": "概念"},
        ])

    def test_etf_market_downgrades_to_partial_or_not_supported(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            pe_ratio=None,
            pb_ratio=None,
            total_mv=5.0e10,
            circ_mv=4.0e10,
            source=SimpleNamespace(value="tencent"),
        )
        # Mock get_fundamental_bundle so growth/earnings/institution are not_supported (no network).
        bundle = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch(
                    "data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle",
                    return_value=bundle,
                ):
            ctx = manager.get_fundamental_context("159915")
        self.assertEqual(ctx["market"], "cn")
        self.assertIn(ctx["status"], ("partial", "not_supported"))
        self.assertEqual(ctx["coverage"].get("valuation"), "ok")
        self.assertEqual(ctx["coverage"].get("growth"), "not_supported")
        self.assertEqual(ctx["coverage"].get("earnings"), "not_supported")
        self.assertEqual(ctx["coverage"].get("institution"), "not_supported")
        self.assertEqual(ctx["coverage"].get("capital_flow"), "not_supported")
        self.assertEqual(ctx["coverage"].get("dragon_tiger"), "not_supported")
        self.assertEqual(ctx["coverage"].get("boards"), "not_supported")

        result = AnalysisResult(
            code="159915.SZ",
            name="创业板ETF",
            sentiment_score=85,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
        )
        stabilize_decision_with_structure(result, fundamental_context=ctx)
        self.assertEqual(result.decision_type, "buy")
        self.assertEqual(result.operation_advice, "买入")
        self.assertEqual(result.sentiment_score, 85)
        self.assertFalse(result.dashboard["decision_stability"]["applied"])
        self.assertNotIn("reason", result.dashboard["decision_stability"])

    def test_sector_rankings_use_ordered_fallback(self) -> None:
        akshare = _DummyFetcher("AkshareFetcher", priority=5, rankings=None)
        tushare = _DummyFetcher(
            "TushareFetcher",
            priority=1,
            rankings=([{"name": "半导体", "change_pct": 1.0}], [{"name": "消费", "change_pct": -1.0}]),
        )
        efinance = _DummyFetcher(
            "EfinanceFetcher",
            priority=0,
            rankings=([{"name": "地产", "change_pct": 2.0}], [{"name": "煤炭", "change_pct": -2.0}]),
        )
        manager = DataFetcherManager(fetchers=[efinance, tushare, akshare])
        top, bottom = manager.get_sector_rankings(1)
        self.assertEqual(top[0]["name"], "地产")
        self.assertEqual(bottom[0]["name"], "煤炭")

    def test_fundamental_context_aggregates_blocks(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            pe_ratio=12.3,
            pb_ratio=2.1,
            total_mv=1.0e11,
            circ_mv=7.0e10,
            source=SimpleNamespace(value="tencent"),
        )
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch("data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle", return_value={
                    "growth": {"revenue_yoy": 10.1, "net_profit_yoy": 8.5},
                    "earnings": {"forecast_summary": "预增"},
                    "institution": {"institution_holding_change": 1.2},
                    "source_chain": ["growth:akshare"],
                    "errors": [],
                }), \
                patch.object(manager, "get_capital_flow_context", return_value={"status": "partial", "source_chain": []}), \
                patch.object(manager, "get_dragon_tiger_context", return_value={"status": "partial", "source_chain": []}), \
                patch.object(manager, "get_board_context", return_value={"status": "partial", "source_chain": []}):
            ctx = manager.get_fundamental_context("600519", budget_seconds=1.5)
        self.assertEqual(ctx["market"], "cn")
        self.assertIn("valuation", ctx)
        self.assertIn("growth", ctx)
        self.assertIn("capital_flow", ctx)
        self.assertIn("dragon_tiger", ctx)

    def test_fundamental_context_derives_ttm_dividend_yield_from_quote_price(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            price=50.0,
            pe_ratio=12.3,
            pb_ratio=2.1,
            total_mv=1.0e11,
            circ_mv=7.0e10,
            source=SimpleNamespace(value="tencent"),
        )
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch("data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle", return_value={
                    "status": "partial",
                    "growth": {},
                    "earnings": {
                        "dividend": {
                            "ttm_cash_dividend_per_share": 2.5,
                            "ttm_event_count": 1,
                            "events": [{"event_date": "2026-01-01", "cash_dividend_per_share": 2.5}],
                        }
                    },
                    "institution": {},
                    "source_chain": [],
                    "errors": [],
                }), \
                patch.object(manager, "get_capital_flow_context", return_value={"status": "not_supported", "source_chain": []}), \
                patch.object(manager, "get_dragon_tiger_context", return_value={"status": "not_supported", "source_chain": []}), \
                patch.object(manager, "get_board_context", return_value={"status": "not_supported", "source_chain": []}):
            ctx = manager.get_fundamental_context("600519", budget_seconds=1.5)

        dividend_payload = ctx["earnings"]["data"]["dividend"]
        self.assertAlmostEqual(dividend_payload["ttm_dividend_yield_pct"], 5.0, places=6)
        self.assertIn("yield_formula", dividend_payload)

    def test_fundamental_context_dividend_yield_keeps_null_when_price_invalid(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            price=None,
            pe_ratio=12.3,
            pb_ratio=2.1,
            total_mv=1.0e11,
            circ_mv=7.0e10,
            source=SimpleNamespace(value="tencent"),
        )
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch("data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle", return_value={
                    "status": "partial",
                    "growth": {},
                    "earnings": {
                        "dividend": {
                            "ttm_cash_dividend_per_share": 1.2,
                            "events": [{"event_date": "2026-01-01", "cash_dividend_per_share": 1.2}],
                        }
                    },
                    "institution": {},
                    "source_chain": [],
                    "errors": [],
                }), \
                patch.object(manager, "get_capital_flow_context", return_value={"status": "not_supported", "source_chain": []}), \
                patch.object(manager, "get_dragon_tiger_context", return_value={"status": "not_supported", "source_chain": []}), \
                patch.object(manager, "get_board_context", return_value={"status": "not_supported", "source_chain": []}):
            ctx = manager.get_fundamental_context("600519", budget_seconds=1.5)

        dividend_payload = ctx["earnings"]["data"]["dividend"]
        self.assertIsNone(dividend_payload.get("ttm_dividend_yield_pct"))
        self.assertIn("invalid_price_for_ttm_dividend_yield", ctx["earnings"]["errors"])

    def test_non_etf_board_budget_not_forced_to_zero(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            pe_ratio=12.3,
            pb_ratio=2.1,
            total_mv=1.0e11,
            circ_mv=7.0e10,
            source=SimpleNamespace(value="tencent"),
        )
        bundle = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }
        budgets = {}

        def _capital_flow_side_effect(_stock_code: str, budget_seconds: float = 0.0):
            budgets["capital_flow"] = budget_seconds
            return {"status": "not_supported", "source_chain": [], "errors": [], "data": {}}

        def _dragon_tiger_side_effect(_stock_code: str, budget_seconds: float = 0.0):
            budgets["dragon_tiger"] = budget_seconds
            return {"status": "not_supported", "source_chain": [], "errors": [], "data": {}}

        def _boards_side_effect(_stock_code: str, budget_seconds: float = 0.0):
            budgets["boards"] = budget_seconds
            return {"status": "not_supported", "source_chain": [], "errors": [], "data": {}}

        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch(
                    "data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle",
                    return_value=bundle,
                ), \
                patch.object(manager, "get_capital_flow_context", side_effect=_capital_flow_side_effect), \
                patch.object(manager, "get_dragon_tiger_context", side_effect=_dragon_tiger_side_effect), \
                patch.object(manager, "get_board_context", side_effect=_boards_side_effect):
            manager.get_fundamental_context("600519")

        self.assertGreater(budgets.get("capital_flow", 0.0), 0.0)
        self.assertGreater(budgets.get("dragon_tiger", 0.0), 0.0)
        self.assertGreater(budgets.get("boards", 0.0), 0.0)

    def test_run_with_timeout_limits_hanging_workers(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        manager._fundamental_timeout_slots = BoundedSemaphore(1)

        unblock = Event()

        def _hanging_task():
            unblock.wait(timeout=0.5)
            return 1

        try:
            result, err, _ = manager._run_with_timeout(_hanging_task, 0.01, "hang")
            self.assertIsNone(result)
            self.assertIn("timeout", err or "")

            result2, err2, _ = manager._run_with_timeout(_hanging_task, 0.01, "hang")
            self.assertIsNone(result2)
            self.assertIn("worker pool exhausted", err2 or "")
        finally:
            unblock.set()
            time.sleep(0.02)

    def test_timeout_pool_rejection_records_elapsed_not_budget(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        manager._fundamental_timeout_slots = BoundedSemaphore(1)
        manager._fundamental_timeout_slots.acquire()
        with patch("data_provider.base.time.monotonic", side_effect=[10.0, 10.037]):
            result, error, duration = manager._run_with_timeout(lambda: 1, 20, "busy")
        self.assertIsNone(result)
        self.assertIn("worker pool exhausted", error)
        self.assertEqual(duration, 37)

    def test_timeout_records_measured_wait_and_releases_slot_after_completion(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        manager._fundamental_timeout_slots = BoundedSemaphore(1)
        unblock = Event()
        finished = Event()

        def task():
            unblock.wait(timeout=1)
            finished.set()

        try:
            with patch("data_provider.base.time.monotonic", side_effect=[10.0, 10.037]):
                result, error, duration = manager._run_with_timeout(task, 0.001, "blocked")
            self.assertIsNone(result)
            self.assertEqual(error, "blocked timeout")
            self.assertEqual(duration, 37)
        finally:
            unblock.set()
            self.assertTrue(finished.wait(timeout=1))

    def test_completed_tasks_use_monotonic_elapsed(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        for task, expected in ((lambda: 7, 7), (lambda: int("invalid"), None)):
            with patch("data_provider.base.time.monotonic", side_effect=[10.0, 10.037]):
                result, error, duration = manager._run_with_timeout(task, 20, "completed")
            self.assertEqual(result, expected)
            self.assertEqual(duration, 37)
            self.assertEqual(error is None, expected is not None)

    def test_infer_block_status_treats_all_null_payload_as_non_ok(self) -> None:
        self.assertEqual(
            DataFetcherManager._infer_block_status(
                {"revenue_yoy": None, "net_profit_yoy": None, "summary": ""},
                "partial",
            ),
            "partial",
        )
        self.assertEqual(
            DataFetcherManager._infer_block_status(
                {"revenue_yoy": None, "net_profit_yoy": None},
                "not_supported",
            ),
            "not_supported",
        )
        self.assertEqual(
            DataFetcherManager._infer_block_status(
                {"revenue_yoy": 0.0},
                "partial",
            ),
            "ok",
        )

    def test_valuation_all_none_fields_should_not_be_ok(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            pe_ratio=None,
            pb_ratio=None,
            total_mv=None,
            circ_mv=None,
            source=SimpleNamespace(value="tencent"),
        )
        bundle = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch.object(manager, "get_capital_flow_context", return_value={"status": "not_supported"}), \
                patch.object(manager, "get_dragon_tiger_context", return_value={"status": "not_supported"}), \
                patch.object(manager, "get_board_context", return_value={"status": "not_supported"}), \
                patch(
                    "data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle",
                    return_value=bundle,
                ):
            ctx = manager.get_fundamental_context("600519")

        self.assertEqual(ctx["coverage"].get("valuation"), "partial")

    def test_fundamental_cache_key_isolated_by_budget_bucket(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        key_default = manager._get_fundamental_cache_key("600519")
        key_low = manager._get_fundamental_cache_key("600519", 0.4)
        key_high = manager._get_fundamental_cache_key("600519", 1.5)

        self.assertNotEqual(key_default, key_low)
        self.assertNotEqual(key_low, key_high)
        self.assertIn("budget=", key_low)

    def test_board_context_empty_rankings_mark_failed(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "_get_sector_rankings_with_meta", return_value=([], [], [], "all failed")):
            ctx = manager.get_board_context("600519", budget_seconds=0.5)
        self.assertEqual(ctx["status"], "failed")
        self.assertEqual(ctx["data"], {})

    def test_capital_flow_not_supported_status(self) -> None:
        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=120,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        with patch("src.config.get_config", return_value=cfg), \
                patch(
                    "data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_capital_flow",
                    return_value={
                        "status": "not_supported",
                        "stock_flow": {},
                        "sector_rankings": {"top": [], "bottom": []},
                        "source_chain": [],
                        "errors": [],
                    },
                ):
            ctx = manager.get_capital_flow_context("600519", budget_seconds=0.5)
        self.assertEqual(ctx["status"], "not_supported")

    def test_get_belong_boards_from_capability_probe(self) -> None:
        fetcher = _DummyBoardFetcher(
            "EfinanceFetcher",
            priority=0,
            boards=[{"name": "白酒"}, {"board_name": "消费"}],
        )
        manager = DataFetcherManager(fetchers=[fetcher])
        boards = manager.get_belong_boards("600519")
        self.assertEqual(len(boards), 2)
        self.assertEqual(boards[0]["name"], "白酒")
        self.assertEqual(boards[1]["name"], "消费")

    def test_get_belong_boards_preserves_cn_code_and_type_fields(self) -> None:
        fetcher = _DummyBoardFetcher(
            "EfinanceFetcher",
            priority=0,
            boards=[
                {"板块名称": "白酒", "板块代码": "BK0815", "板块类型": "行业"},
                {"板块": "消费", "代码": "BK0475", "类别": "概念"},
            ],
        )
        manager = DataFetcherManager(fetchers=[fetcher])
        boards = manager.get_belong_boards("600519")
        self.assertEqual(len(boards), 2)
        self.assertEqual(
            boards[0],
            {"name": "白酒", "code": "BK0815", "type": "行业"},
        )
        self.assertEqual(
            boards[1],
            {"name": "消费", "code": "BK0475", "type": "概念"},
        )

    def test_get_belong_boards_supports_extended_name_aliases_in_dict_payload(self) -> None:
        fetcher = _DummyBoardFetcher(
            "EfinanceFetcher",
            priority=0,
            boards=[
                {"所属板块": "新能源"},
                {"板块名": "半导体"},
                {"industry": "医药"},
                {"行业": "算力"},
            ],
        )
        manager = DataFetcherManager(fetchers=[fetcher])
        boards = manager.get_belong_boards("600519")
        self.assertEqual(
            boards,
            [
                {"name": "新能源"},
                {"name": "半导体"},
                {"name": "医药"},
                {"name": "算力"},
            ],
        )

    def test_missing_value_helpers_keep_common_null_compatibility(self) -> None:
        for value in (None, np.nan, "", "  ", "null", "NaN", " n/a "):
            self.assertTrue(DataFetcherManager._is_missing_board_value(value))
        self.assertFalse(DataFetcherManager._is_missing_board_value("白酒"))
        self.assertFalse(DataFetcherManager._has_meaningful_payload(np.array([None, np.nan])))
        self.assertTrue(DataFetcherManager._has_meaningful_payload(np.array([None, "白酒"])))

    def test_missing_value_helpers_log_expected_pd_isna_fallback(self) -> None:
        sentinel = object()
        with patch("data_provider.base.pd.isna", side_effect=ValueError("ambiguous")):
            with self.assertLogs("data_provider.base", level="DEBUG") as logs:
                self.assertFalse(DataFetcherManager._is_missing_board_value(sentinel))
                self.assertTrue(DataFetcherManager._has_meaningful_payload(sentinel))

        joined_logs = "\n".join(logs.output)
        self.assertIn("[board_value] pd.isna fallback", joined_logs)
        self.assertIn("[fundamental_payload] pd.isna fallback", joined_logs)

    def test_missing_value_helpers_propagate_array_protocol_pd_isna_errors(self) -> None:
        class _ArrayProtocolErrorPayload:
            def __array__(self):
                raise ValueError("boom")

        payload = _ArrayProtocolErrorPayload()
        with self.assertRaises(ValueError):
            DataFetcherManager._is_missing_board_value(payload)
        with self.assertRaises(ValueError):
            DataFetcherManager._has_meaningful_payload(payload)

    def test_missing_value_helpers_propagate_unexpected_pd_isna_errors(self) -> None:
        sentinel = object()
        with patch("data_provider.base.pd.isna", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                DataFetcherManager._is_missing_board_value(sentinel)
            with self.assertRaises(RuntimeError):
                DataFetcherManager._has_meaningful_payload(sentinel)

    def test_upcoming_ex_dividend_preserved_in_context_without_inflating_ttm_yield(self) -> None:
        from datetime import datetime, timedelta
        import pandas as pd
        from data_provider.fundamental_adapter import _build_dividend_payload
        from src.analysis_context_pack_prompt import format_analysis_context_pack_prompt_section
        from src.services.analysis_context_builder import (
            AnalysisContextBuilder,
            PipelineAnalysisArtifacts,
        )

        now_date = datetime.now().date()
        past_ex = (now_date - timedelta(days=90)).isoformat()
        tomorrow_ex = (now_date + timedelta(days=1)).isoformat()
        dividend_df = pd.DataFrame(
            {
                "股票代码": ["600519", "600519"],
                "除息日": [past_ex, tomorrow_ex],
                "分配方案": ["10派10元(含税)", "10派30元(含税)"],
            }
        )
        div_payload = _build_dividend_payload(
            dividend_df, stock_code="600519", reference_date=now_date
        )

        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=0,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            price=100.0,
            pe_ratio=20.0,
            pb_ratio=5.0,
            total_mv=1.0e12,
            circ_mv=1.0e12,
            source=SimpleNamespace(value="tencent"),
        )
        empty_block = {"status": "not_supported", "source_chain": []}
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch(
                    "data_provider.fundamental_adapter.AkshareFundamentalAdapter.get_fundamental_bundle",
                    return_value={
                        "status": "partial",
                        "growth": {},
                        "earnings": {"dividend": div_payload},
                        "institution": {},
                        "source_chain": ["dividend:stock_fhps_detail_em"],
                        "errors": [],
                    },
                ), \
                patch.object(manager, "get_capital_flow_context", return_value=empty_block), \
                patch.object(manager, "get_dragon_tiger_context", return_value=empty_block), \
                patch.object(manager, "get_board_context", return_value=empty_block):
            ctx = manager.get_fundamental_context("600519", budget_seconds=1.5)

        enriched_div = ctx["earnings"]["data"]["dividend"]
        # Historical TTM counts ONLY the 1.0/share past dividend -> 1.0% yield at price=100
        # (NOT 4.0% from prematurely adding tomorrow's 3.0/share dividend).
        self.assertAlmostEqual(enriched_div["ttm_cash_dividend_per_share"], 1.0, places=6)
        self.assertAlmostEqual(enriched_div["ttm_dividend_yield_pct"], 1.0, places=6)
        self.assertEqual(enriched_div["next_ex_dividend_date"], tomorrow_ex)
        self.assertEqual(enriched_div["days_until_ex_dividend"], 1)
        self.assertEqual(len(enriched_div["upcoming_events"]), 1)

        pack = AnalysisContextBuilder.build(
            PipelineAnalysisArtifacts(
                code="600519",
                stock_name="贵州茅台",
                market="cn",
                phase={"market": "cn", "phase": "postmarket"},
                base_context={
                    "date": now_date.isoformat(),
                    "today": {"close": 100.0},
                    "yesterday": {"close": 99.0},
                },
                enhanced_context={"today": {"close": 100.0}},
                realtime_quote={"price": 100.0, "source": "tencent"},
                trend_result={"trend_status": "多头排列"},
                chip_data={"source": "akshare", "date": now_date.isoformat()},
                fundamental_context=ctx,
                news_context="分红实施公告",
                news_result_count=1,
                metadata={"trigger_source": "api"},
            )
        )
        fundamentals_block = pack.blocks["fundamentals"]
        self.assertIn("upcoming_dividends", fundamentals_block.items)
        self.assertEqual(
            fundamentals_block.items["upcoming_dividends"].value["next_ex_dividend_date"],
            tomorrow_ex,
        )
        self.assertEqual(
            fundamentals_block.items["upcoming_dividends"].value["days_until_ex_dividend"],
            1,
        )
        prompt_zh = format_analysis_context_pack_prompt_section(pack, report_language="zh")
        prompt_en = format_analysis_context_pack_prompt_section(pack, report_language="en")
        self.assertIn(f"upcoming_ex_dividend:{tomorrow_ex}(T+1d)", prompt_zh)
        self.assertIn(f"upcoming_ex_dividend:{tomorrow_ex}(T+1d)", prompt_en)

    def test_real_adapter_eastmoney_schema_and_market_date_cache_rollover(self) -> None:
        from datetime import date
        import pandas as pd
        from src.services.analysis_context_builder import (
            AnalysisContextBuilder,
            PipelineAnalysisArtifacts,
        )

        # Real Eastmoney stock_fhps_detail_em column schema — runs through the REAL
        # AkshareFundamentalAdapter.get_fundamental_bundle (no adapter mock!).
        em_df = pd.DataFrame(
            {
                "报告期": [date(2026, 6, 30), date(2026, 9, 30)],
                "现金分红-现金分红比例": [10.0, 30.0],
                "现金分红-现金分红比例描述": ["10派10元(含税)", "10派30元(含税)"],
                "股权登记日": [date(2026, 8, 31), date(2026, 12, 6)],
                "除权除息日": [date(2026, 9, 1), date(2026, 12, 7)],
                "方案进度": ["实施分配", "实施分配"],
                "最新公告日期": [date(2026, 8, 25), date(2026, 12, 1)],
            }
        )
        fake_ak = SimpleNamespace(stock_fhps_detail_em=lambda symbol: em_df)

        manager = DataFetcherManager(fetchers=[])
        cfg = SimpleNamespace(
            enable_fundamental_pipeline=True,
            fundamental_cache_ttl_seconds=600,
            fundamental_cache_max_entries=64,
            fundamental_stage_timeout_seconds=1.5,
            fundamental_fetch_timeout_seconds=0.8,
            fundamental_retry_max=1,
        )
        quote = SimpleNamespace(
            price=100.0,
            pe_ratio=20.0,
            pb_ratio=5.0,
            total_mv=1.0e12,
            circ_mv=1.0e12,
            source=SimpleNamespace(value="tencent"),
        )
        empty_block = {"status": "not_supported", "source_chain": []}

        # Day 1 (Asia/Shanghai = 2026-12-06, e.g. 23:55 CST): 2026-12-07 is T+1 upcoming
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "_get_market_today", return_value=date(2026, 12, 6)), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch.object(manager, "get_capital_flow_context", return_value=empty_block), \
                patch.object(manager, "get_dragon_tiger_context", return_value=empty_block), \
                patch.object(manager, "get_board_context", return_value=empty_block), \
                patch.dict(sys.modules, {"akshare": fake_ak}):
            ctx_day1 = manager.get_fundamental_context("600519", budget_seconds=1.5)

        div_day1 = ctx_day1["earnings"]["data"]["dividend"]
        self.assertEqual(div_day1["as_of"], "2026-12-06")
        self.assertEqual(div_day1["ttm_event_count"], 1)
        self.assertAlmostEqual(div_day1["ttm_cash_dividend_per_share"], 1.0, places=6)
        self.assertAlmostEqual(div_day1["ttm_dividend_yield_pct"], 1.0, places=6)
        self.assertEqual(div_day1["next_ex_dividend_date"], "2026-12-07")
        self.assertEqual(div_day1["days_until_ex_dividend"], 1)

        # Day 2 (Asia/Shanghai = 2026-12-07, e.g. 00:05 CST, STILL inside 600s cache TTL!):
        # Cache key includes market_date so stale T+1 cache entry is NOT reused.
        with patch("src.config.get_config", return_value=cfg), \
                patch.object(manager, "_get_market_today", return_value=date(2026, 12, 7)), \
                patch.object(manager, "get_realtime_quote", return_value=quote), \
                patch.object(manager, "get_capital_flow_context", return_value=empty_block), \
                patch.object(manager, "get_dragon_tiger_context", return_value=empty_block), \
                patch.object(manager, "get_board_context", return_value=empty_block), \
                patch.dict(sys.modules, {"akshare": fake_ak}):
            ctx_day2 = manager.get_fundamental_context("600519", budget_seconds=1.5)

        div_day2 = ctx_day2["earnings"]["data"]["dividend"]
        self.assertEqual(div_day2["as_of"], "2026-12-07")
        self.assertEqual(div_day2["upcoming_events"], [])
        self.assertIsNone(div_day2["next_ex_dividend_date"])
        self.assertIsNone(div_day2["days_until_ex_dividend"])
        self.assertEqual(div_day2["ttm_event_count"], 2)
        self.assertAlmostEqual(div_day2["ttm_cash_dividend_per_share"], 4.0, places=6)
        self.assertAlmostEqual(div_day2["ttm_dividend_yield_pct"], 4.0, places=6)

        pack_day2 = AnalysisContextBuilder.build(
            PipelineAnalysisArtifacts(
                code="600519",
                stock_name="贵州茅台",
                market="cn",
                phase={"market": "cn", "phase": "premarket", "session_date": "2026-12-07"},
                base_context={"date": "2026-12-07", "today": {"close": 100.0}},
                enhanced_context={"today": {"close": 100.0}},
                realtime_quote={"price": 100.0, "source": "tencent"},
                trend_result={"trend_status": "多头排列"},
                chip_data=None,
                fundamental_context=ctx_day2,
                news_context="",
                news_result_count=0,
                metadata={"trigger_source": "api"},
            )
        )
        self.assertNotIn("upcoming_dividends", pack_day2.blocks["fundamentals"].items)
        self.assertEqual(pack_day2.blocks["fundamentals"].warnings, [])

        # Defense-in-depth: even if a caller hands a stale Day-1 fundamental_context
        # into AnalysisContextBuilder for a Day-2 session, T+1 is suppressed.
        stale_pack = AnalysisContextBuilder.build(
            PipelineAnalysisArtifacts(
                code="600519",
                stock_name="贵州茅台",
                market="cn",
                phase={"market": "cn", "phase": "premarket", "session_date": "2026-12-07"},
                base_context={"date": "2026-12-07", "today": {"close": 100.0}},
                enhanced_context={"today": {"close": 100.0}},
                realtime_quote={"price": 100.0, "source": "tencent"},
                trend_result={"trend_status": "多头排列"},
                chip_data=None,
                fundamental_context=ctx_day1,
                news_context="",
                news_result_count=0,
                metadata={"trigger_source": "api"},
            )
        )
        self.assertNotIn("upcoming_dividends", stale_pack.blocks["fundamentals"].items)
        self.assertEqual(stale_pack.blocks["fundamentals"].warnings, [])


if __name__ == "__main__":
    unittest.main()
