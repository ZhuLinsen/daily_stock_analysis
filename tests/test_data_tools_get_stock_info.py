# -*- coding: utf-8 -*-
"""
Contract tests for get_stock_info tool output semantics.
"""

import json
import os
import sys
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.agent.tools.data_tools import _handle_get_stock_info


class _DummyManager:
    def __init__(self):
        self._context = {
            "market": "cn",
            "status": "partial",
            "coverage": {
                "valuation": "ok",
                "growth": "not_supported",
                "earnings": "not_supported",
                "institution": "not_supported",
                "capital_flow": "not_supported",
                "dragon_tiger": "not_supported",
                "boards": "ok",
            },
            "valuation": {
                "status": "ok",
                "data": {
                    "pe_ratio": 12.3,
                    "pb_ratio": 2.1,
                    "total_mv": 1.0e11,
                    "circ_mv": 7.0e10,
                },
            },
            "growth": {"status": "not_supported", "data": {}},
            "earnings": {"status": "not_supported", "data": {}},
            "institution": {"status": "not_supported", "data": {}},
            "capital_flow": {"status": "not_supported", "data": {}},
            "dragon_tiger": {"status": "not_supported", "data": {}},
            "boards": {
                "status": "ok",
                "data": {
                    "top": [{"name": "白酒", "change_pct": 2.3}],
                    "bottom": [{"name": "煤炭", "change_pct": -1.7}],
                },
            },
        }
        self._belong_boards = [{"name": "白酒"}, {"name": "消费"}]

    def get_fundamental_context(self, _stock_code: str, *, realtime_quote=None):
        return self._context

    def build_failed_fundamental_context(self, _stock_code: str, _reason: str):
        return {}

    def get_belong_boards(self, _stock_code: str):
        return self._belong_boards

    def get_stock_name(self, _stock_code: str):
        return "贵州茅台"


class TestGetStockInfoContract(unittest.TestCase):
    def test_failed_quote_validation_does_not_trigger_another_fetch(self):
        from data_provider.base import DataFetcherManager
        from src.config import Config

        manager = DataFetcherManager(fetchers=[])
        cfg = Config(stock_list=["MU"], enable_fundamental_pipeline=True, fundamental_cache_ttl_seconds=0)
        with (
            patch("src.config.get_config", return_value=cfg),
            patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=manager),
            patch("src.agent.tools.data_tools._evaluate_realtime_quote", side_effect=ValueError("unverified")),
            patch.object(manager, "_fetch_offshore_fundamental_bundle", return_value=({}, None, 0, "fixture")),
            patch.object(manager, "get_realtime_quote") as get_quote,
            patch.object(manager, "get_belong_boards", return_value=[]),
            patch.object(manager, "get_stock_name", return_value="Example") as get_name,
        ):
            get_quote.return_value.pe_ratio = 24.75
            info = _handle_get_stock_info("MU")
            get_quote.assert_called_once_with("MU")
            get_name.assert_called_once_with("MU", allow_realtime=False)
            self.assertIsNone(info["pe_ratio"])
            self.assertIsNone(info["valuation_metrics"]["pe_ratio"])

    def test_session_validation_survives_fundamental_cache_hits_and_mcp(self):
        from data_provider.base import DataFetcherManager
        from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
        from src.config import Config
        from src.mcp_server import McpReadOnlySurface

        now = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        cfg = Config(stock_list=["MU"], enable_fundamental_pipeline=True, fundamental_cache_ttl_seconds=120)
        bundle = {
            "status": "ok",
            "growth": {"net_profit_yoy": 10.0, "roe": 12.0},
            "earnings": {"dividend": {"ttm_cash_dividend_per_share": 2.0, "ttm_dividend_yield_pct": 2.0}},
        }
        manager = DataFetcherManager(fetchers=[])

        def quote(day, price, pe=None, pb=None):
            return UnifiedRealtimeQuote(
                code="MU", name="Example", source=RealtimeSource.FALLBACK, price=price,
                pe_ratio=pe, pb_ratio=pb, quote_date=day, total_mv=1e9 if pe else None,
            )

        with (
            patch("src.config.get_config", return_value=cfg),
            patch("src.core.trading_calendar.get_market_now", return_value=now),
            patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=manager),
            patch.object(manager, "_fetch_offshore_fundamental_bundle", return_value=(bundle, None, 0, "fixture")) as fetch,
            patch.object(manager, "get_realtime_quote") as get_quote,
            patch.object(manager, "get_belong_boards", return_value=[]),
            patch.object(manager, "get_stock_name", return_value=""),
        ):
            get_quote.return_value = quote("2026-12-15", 100, 24.75, 3.6)
            # A previous caller may have cached a complete quote before the session changed.
            cached = manager.get_fundamental_context("MU", realtime_quote=get_quote.return_value)
            rejected = _handle_get_stock_info("MU")
            self.assertEqual(rejected["name"], "Example")
            self.assertIsNone(rejected["pe_ratio"])
            self.assertIsNone(rejected["fundamental_context"]["valuation"]["data"]["total_mv"])
            self.assertEqual(rejected["fundamental_context"]["coverage"]["valuation"], "partial")
            dividend = rejected["fundamental_context"]["earnings"]["data"]["dividend"]
            self.assertIsNone(dividend["ttm_dividend_yield_pct"])
            self.assertEqual(rejected["valuation_metrics"]["ttm_cash_dividend_per_share"], 2.0)
            self.assertEqual(get_quote.call_count, 1)

            get_quote.return_value = quote("2026-12-16", 130, 42.0, 7.1)
            valid = _handle_get_stock_info("MU")
            self.assertEqual(valid["pe_ratio"], 42.0)
            self.assertEqual(valid["valuation_metrics"]["pe_ratio"], 42.0)
            self.assertEqual(valid["valuation_metrics"]["dividend_yield_pct"], 1.54)
            self.assertEqual(valid["fundamental_context"]["coverage"]["valuation"], "ok")

            get_quote.return_value = quote("2026-12-16", 130)
            response = McpReadOnlySurface(config=cfg).call_tool("get_stock_info", {"stock_code": "MU"})
            self.assertTrue(response["ok"])
            for info in (response["result"], json.loads(response["result_text"])):
                self.assertIsNone(info["pe_ratio"])
                self.assertIsNone(info["fundamental_context"]["valuation"]["data"]["pb_ratio"])
                metrics = info["valuation_metrics"]
                self.assertEqual((metrics["price"], metrics["status"]), (130.0, "partial"))
                for key in ("pe_ratio", "pb_ratio", "eps", "book_value_per_share", "peg_ratio", "graham_number", "pe_band"):
                    self.assertIsNone(metrics[key])

            get_quote.return_value = quote(None, 100, 24.75, 3.6)
            self.assertIsNone(_handle_get_stock_info("MU")["pb_ratio"])
            get_quote.return_value = None
            self.assertIsNone(_handle_get_stock_info("MU")["pe_ratio"])
            self.assertEqual(get_quote.call_count, 5)
            fetch.assert_called_once()
            self.assertEqual(valid["fundamental_context"]["valuation"]["data"]["pe_ratio"], 42.0)
            self.assertEqual(cached["valuation"]["data"]["pe_ratio"], 24.75)
            self.assertEqual(cached["earnings"]["data"]["dividend"]["ttm_dividend_yield_pct"], 2.0)
            self.assertEqual(bundle["earnings"]["dividend"]["ttm_dividend_yield_pct"], 2.0)

    def test_get_stock_info_preserves_board_semantics(self) -> None:
        manager = _DummyManager()
        with patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=manager):
            result = _handle_get_stock_info("600519")

        self.assertEqual(result["name"], "贵州茅台")
        self.assertEqual(result["code"], "600519")
        self.assertEqual(result["pe_ratio"], 12.3)
        self.assertEqual(result["pb_ratio"], 2.1)

        # Contract: boards is compatibility alias of belong_boards.
        self.assertEqual(result["belong_boards"], manager._belong_boards)
        self.assertEqual(result["boards"], result["belong_boards"])

        # Contract: sector_rankings comes from fundamental_context.boards.data.
        self.assertEqual(result["sector_rankings"], manager._context["boards"]["data"])
        self.assertEqual(
            result["fundamental_context"]["boards"]["data"],
            result["sector_rankings"],
        )
        # No quote method on this legacy dummy: metrics still return without crashing.
        self.assertEqual(result["valuation_metrics"]["status"], "partial")

    def test_get_stock_info_includes_deterministic_valuation_metrics(self) -> None:
        from types import SimpleNamespace

        class _Manager(_DummyManager):
            def __init__(self):
                super().__init__()
                self._context["growth"] = {
                    "status": "ok",
                    "data": {"net_profit_yoy": 20.0, "roe": 15.0},
                }
                self._context["earnings"] = {
                    "status": "ok",
                    "data": {
                        "financial_report": {"roe": 15.0},
                        "dividend": {"ttm_cash_dividend_per_share": 0.6, "ttm_dividend_yield_pct": 4.0},
                    },
                }

            def get_realtime_quote(self, _stock_code: str, **_kwargs):
                return SimpleNamespace(
                    code="600519",
                    name="贵州茅台",
                    price=15.0,
                    change_pct=1.0,
                    change_amount=0.1,
                    volume=1000,
                    amount=10000,
                    volume_ratio=1.2,
                    turnover_rate=0.5,
                    amplitude=2.0,
                    open_price=14.8,
                    high=15.2,
                    low=14.7,
                    pre_close=14.9,
                    pe_ratio=10.0,
                    pb_ratio=2.0,
                    total_mv=1.0e11,
                    circ_mv=7.0e10,
                    change_60d=5.0,
                    source="fixture",
                )

        manager = _Manager()
        with patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=manager):
            result = _handle_get_stock_info("600519")

        metrics = result["valuation_metrics"]
        self.assertEqual(metrics["status"], "ok")
        self.assertEqual(result["pe_ratio"], 10.0)
        self.assertEqual(result["fundamental_context"]["valuation"]["data"]["pb_ratio"], 2.0)
        self.assertEqual(metrics["pe_ratio"], 10.0)
        self.assertEqual(metrics["peg_ratio"], 0.5)
        self.assertEqual(metrics["ddm_fair_value"], 30.0)
        self.assertEqual(metrics["pe_band"]["mid_price"], 30.0)

    def test_get_stock_info_drops_price_metrics_when_quote_ineligible(self) -> None:
        from types import SimpleNamespace

        class _Manager(_DummyManager):
            def get_realtime_quote(self, _stock_code: str, **_kwargs):
                return SimpleNamespace(price=50.0, pe_ratio=10.0, pb_ratio=2.0, source="fixture")

        manager = _Manager()
        with patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=manager):
            with patch(
                "src.agent.tools.data_tools._evaluate_realtime_quote",
                return_value={
                    "price": None,
                    "pe_ratio": None,
                    "pb_ratio": None,
                    "is_stale_for_session": True,
                },
            ):
                result = _handle_get_stock_info("600519")

        metrics = result["valuation_metrics"]
        self.assertIsNone(result["pe_ratio"])
        self.assertIsNone(result["fundamental_context"]["valuation"]["data"]["pb_ratio"])
        self.assertIsNone(metrics["price"])
        self.assertIsNone(metrics["pe_ratio"])
        self.assertIsNone(metrics["pb_ratio"])
        self.assertIsNone(metrics["peg_ratio"])
        self.assertIsNone(metrics["graham_number"])
        self.assertIsNone(metrics["ddm_upside_pct"])


if __name__ == "__main__":
    unittest.main()
