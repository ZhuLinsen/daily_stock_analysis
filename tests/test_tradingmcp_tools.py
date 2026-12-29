# -*- coding: utf-8 -*-
"""Deterministic offline tests for DSA × TradingMCP integration."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.agent.factory import get_tool_registry, reset_tool_registry
from src.agent.tools import tradingmcp_tools
from src.agent.tools.tradingmcp_tools import (
    ALL_TRADINGMCP_TOOLS,
    build_tradingmcp_tools,
    invoke_tradingmcp,
    normalize_dsa_to_tradingmcp_symbol,
    tradingmcp_tool_names,
)
from src.mcp_server import McpReadOnlySurface
from src.config import Config


def test_symbol_normalization_across_dsa_markets() -> None:
    assert normalize_dsa_to_tradingmcp_symbol("AAPL") == "AAPL"
    assert normalize_dsa_to_tradingmcp_symbol("2330.TW") == "2330.TW"
    assert normalize_dsa_to_tradingmcp_symbol("7203.T") == "7203.T"
    assert normalize_dsa_to_tradingmcp_symbol("hk00700") == "0700.HK"
    assert normalize_dsa_to_tradingmcp_symbol("600519") == "600519.SS"
    assert normalize_dsa_to_tradingmcp_symbol("000001") == "000001.SZ"
    assert normalize_dsa_to_tradingmcp_symbol("BTC-USD") == "BTC-USD"
    assert normalize_dsa_to_tradingmcp_symbol("^GSPC") == "^GSPC"
    assert normalize_dsa_to_tradingmcp_symbol("COMI", exchange="EGX") == "COMI"


def test_all_13_tradingmcp_tools_registered_with_declared_readonly_policy() -> None:
    reset_tool_registry()
    registry = get_tool_registry()
    names = set(tradingmcp_tool_names())
    assert len(names) == 13
    assert len(ALL_TRADINGMCP_TOOLS) == 13

    for name in names:
        tool_def = registry.get(name)
        assert tool_def is not None, f"Missing tool {name}"
        assert tool_def.policy.read_only is True
        assert tool_def.policy.cancellation_safe is True
        oai = tool_def.to_openai_tool()
        assert oai["type"] == "function"
        assert oai["function"]["name"] == name


def test_tradingmcp_tool_names_rejects_unknown_operation() -> None:
    with pytest.raises(ValueError, match="Unknown TradingMCP operation"):
        tradingmcp_tool_names("non_existent_op")


def test_invoke_tradingmcp_http_fallback_to_inprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADINGMCP_SERVER_URL", "http://127.0.0.1:9/mcp")

    def fake_remote(url, tool_name, args, timeout_s=35.0):
        raise ConnectionError("remote unreachable")

    def fake_inproc(tool_name, args, *, fallback_from_http=False):
        return {
            "symbol": args["symbol"],
            "price": 123.45,
            "_bridge": {"transport": "in_process_fallback" if fallback_from_http else "in_process"},
        }

    monkeypatch.setattr(tradingmcp_tools, "_call_remote_mcp_http", fake_remote)
    monkeypatch.setattr(tradingmcp_tools, "_call_inprocess_tradingmcp", fake_inproc)

    res = invoke_tradingmcp("yahoo_price", {"symbol": "600519"})
    assert res["symbol"] == "600519.SS"
    assert res["dsa_input_symbol"] == "600519"
    assert res["_bridge"]["transport"] == "in_process_fallback"


def test_mcp_surface_gates_tradingmcp_tools_with_include_tradingmcp() -> None:
    cfg = Config(stock_list=["600519"])
    default_surface = McpReadOnlySurface(config=cfg)
    default_names = {t["name"] for t in default_surface.list_tools()}
    assert not any(n.startswith("tradingmcp_") for n in default_names)

    unified_surface = McpReadOnlySurface(config=cfg, include_tradingmcp=True)
    unified_names = {t["name"] for t in unified_surface.list_tools()}
    assert "tradingmcp_compare_strategies" in unified_names
    assert "tradingmcp_walk_forward_backtest" in unified_names
    assert "tradingmcp_smart_money_analysis" in unified_names


def test_specialist_agents_expose_tradingmcp_tools() -> None:
    from src.agent.agents.intel_agent import IntelAgent
    from src.agent.agents.portfolio_agent import PortfolioAgent
    from src.agent.agents.risk_agent import RiskAgent
    from src.agent.agents.technical_agent import TechnicalAgent

    assert "tradingmcp_compare_strategies" in TechnicalAgent.tool_names
    assert "tradingmcp_walk_forward_backtest" in TechnicalAgent.tool_names
    assert "tradingmcp_smart_money_analysis" in IntelAgent.tool_names
    assert "tradingmcp_unusual_options_activity" in RiskAgent.tool_names
    assert "tradingmcp_market_snapshot" in PortfolioAgent.tool_names


def test_calibrated_reversion_simulation_and_entry_levels() -> None:
    from src.services.calibrated_reversion_service import (
        _compute_indicators,
        _compute_strategy_entry_level,
        simulate_calibrated_reversion_trades,
    )

    # Realistic oscillating baseline (~100 +/- 2) followed by a panic dip and mean reversion
    base = [100.0 + (2.0 if i % 2 == 0 else -2.0) for i in range(26)]
    prices = base + [92.0, 95.0, 98.0, 102.0, 103.0, 101.0, 100.0]
    candles = [
        {
            "date": f"2026-01-{idx + 1:02d}" if idx < 31 else f"2026-02-{idx - 30:02d}",
            "open": px,
            "high": px * 1.015,
            "low": px * 0.985,
            "close": px,
            "volume": 1000000,
        }
        for idx, px in enumerate(prices)
    ]
    ind = _compute_indicators(candles)
    res = simulate_calibrated_reversion_trades(candles, ind, target_vol=0.45)
    assert "error" not in res
    assert res["total_trades"] >= 1
    assert res["total_return_pct"] > 0.0
    assert res["recent_trades"][0]["exit_reason"] == "mean_reverted"

    levels = _compute_strategy_entry_level("calibrated_reversion", candles, ind)
    assert levels["entry_trigger_price"] > 0
    assert levels["take_profit_target"] > levels["entry_trigger_price"]
    assert levels["hard_stop_price"] < levels["entry_trigger_price"]

