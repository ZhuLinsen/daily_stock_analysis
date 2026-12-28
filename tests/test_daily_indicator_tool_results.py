"""Offline contracts for missing daily indicators at the Agent and MCP boundaries."""

import asyncio
import json
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest

from data_provider.longbridge_fetcher import LongbridgeFetcher
from src.agent.factory import get_tool_registry
from src.agent.llm_adapter import ToolCall
from src.agent.tools.data_tools import _handle_get_daily_history
from src.agent.tools.execution import execute_runner_tool_call
from src.config import Config
from src.mcp_server import McpReadOnlySurface, build_mcp_server
from src.services import history_loader
from src.storage import DatabaseManager


def _reject_constant(token):
    pytest.fail(f"Non-standard JSON number: {token}")


@pytest.fixture(params=["agent", "mcp"])
def call_tool(request):
    config = Config()
    def arguments(overrides):
        args = {"stock_code": "AAPL", "days": 6, **overrides}
        return {key: value for key, value in args.items() if value is not None}

    if request.param == "agent":
        registry = get_tool_registry(config)

        def call(name, **overrides):
            _, text, ok, *_ = execute_runner_tool_call(
                tool_call=ToolCall("test", name, arguments(overrides)), tool_registry=registry,
            )
            assert ok, text
            return json.loads(text, parse_constant=_reject_constant)
    else:
        types = pytest.importorskip("mcp.types")
        server, _ = build_mcp_server(McpReadOnlySurface(config))

        def call(name, **overrides):
            response = asyncio.run(server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments(overrides)),
                )
            )).root
            assert not response.isError, response.content
            envelope = json.loads(response.content[0].text, parse_constant=_reject_constant)
            assert envelope["ok"]
            result = json.loads(envelope["result_text"], parse_constant=_reject_constant)
            assert result == envelope["result"]
            return result
    return call


@pytest.fixture
def daily_bars(tmp_path, monkeypatch):
    DatabaseManager.reset_instance()
    db = DatabaseManager(f"sqlite:///{tmp_path / 'history.db'}")
    monkeypatch.setattr("src.storage.get_db", lambda: db)
    token = history_loader.set_frozen_target_date(date(2026, 11, 23))
    fetcher = LongbridgeFetcher()
    manager = Mock()
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)

    def supply(closes, volumes):
        raw = pd.DataFrame({
            "date": pd.bdate_range("2026-11-16", periods=6),
            "open": closes, "high": closes, "low": closes, "close": closes,
            "volume": volumes, "turnover": [p * v for p, v in zip(closes, volumes)],
        })
        monkeypatch.setattr(fetcher, "_fetch_raw_data", lambda *a, **kw: raw.copy())
        bars = fetcher.get_daily_data("AAPL", "2026-11-16", "2026-11-23")
        manager.get_daily_data.return_value = (bars, fetcher.name)
        return manager.get_daily_data

    try:
        yield supply
    finally:
        history_loader.reset_frozen_target_date(token)
        DatabaseManager.reset_instance()


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("prior_close", [10, 0])
def test_longbridge_history_keeps_first_bar(call_tool, daily_bars, cached, prior_close):
    closes = [prior_close, 11, 12, 13, 14, 15]
    fetch = daily_bars(closes, [10] * 6)
    if cached:
        # Prime the real SQLite cache independently of the transport under test.
        assert not _handle_get_daily_history("AAPL", days=6)["cache_hit"]

    result = call_tool("get_daily_history")
    assert result["cache_hit"] is cached
    rows = result["data"]
    assert [row["close"] for row in rows] == closes
    assert [row["volume"] for row in rows] == [10] * 6
    assert rows[0]["pct_chg"] is None
    if prior_close:
        assert rows[1]["pct_chg"] == pytest.approx(10)
    else:
        assert rows[1]["pct_chg"] is None
    assert rows[2]["pct_chg"] == pytest.approx(9.09, abs=0.01)
    assert rows[-1]["ma5"] == 13
    fetch.assert_called_once()


@pytest.mark.parametrize(("closes", "volumes", "correlation"), [
    ([10, 11, 12, 13, 14, 15], [0] * 6, None),
    ([10] * 6, [10, 20, 30, 40, 50, 60], None),
    ([10.2] * 6, [10, 20, 30, 40, 50, 60], None),
    ([10, 11, 12, 13, 14, 15], [10, 20, 30, 40, 50, 60], 1.0),
])
def test_volume_analysis_keeps_other_metrics(call_tool, daily_bars, closes, volumes, correlation):
    daily_bars(closes, volumes)
    result = call_tool("get_volume_analysis")
    assert result["volume_price_corr"] == correlation
    assert result["latest_volume"] == volumes[-1]
    assert result["avg_volume_5d"] == sum(volumes[-5:]) / 5
    assert result["high_volume_days"] == 0
    assert result["pattern"]


def test_volume_analysis_uses_full_twenty_day_baseline_when_request_window_is_shorter(
    monkeypatch,
):
    from src.agent.tools.analysis_tools import _handle_get_volume_analysis

    volumes = [100.0] * 40 + [775.0] * 15 + [100.0] * 5
    frame = pd.DataFrame(
        {
            "date": [d.date() for d in pd.bdate_range("2024-01-01", periods=60)],
            "open": [10.0] * 60,
            "high": [11.0] * 60,
            "low": [9.0] * 60,
            "close": [10.0 + i * 0.01 for i in range(60)],
            "volume": volumes,
        }
    )
    monkeypatch.setattr(
        "src.services.history_loader.load_history_df",
        lambda *args, **kwargs: (frame.copy(), "test"),
    )

    result = _handle_get_volume_analysis("600519", days=5)

    baseline = sum(volumes[-20:]) / 20
    assert result["avg_volume_20d"] == round(baseline, 0)
    assert result["volume_ratio_vs_20d"] == round(volumes[-1] / baseline, 2)


@pytest.mark.parametrize(("prior", "current", "expected"), [
    (0, 20, None), (-1, 20, None), (0, 0, None), (10, 20, 2.0), (10, 0, 0.0),
])
def test_trend_volume_ratio_distinguishes_unavailable_from_zero(prior, current, expected):
    from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult

    result = TrendAnalysisResult(code="600519")
    frame = pd.DataFrame({"volume": [prior] * 5 + [current], "close": [11] * 5 + [10]})
    StockTrendAnalyzer()._analyze_volume(frame, result)
    assert result.volume_ratio_5d == expected
    if expected is None:
        assert "缩量" not in result.volume_trend
        assert "暂无数据" in result.volume_trend


@pytest.mark.parametrize("gap", [False, True])
def test_ma_default_window_uses_cached_long_history_and_rejects_gaps(call_tool, daily_bars, gap):
    from src.storage import get_db

    prices = [float(i) for i in range(1, 251)]
    frame = pd.DataFrame({
        "date": pd.bdate_range(end="2026-11-23", periods=250),
        "open": prices, "high": prices, "low": prices, "close": prices,
        "volume": 100, "turnover": 1000,
    })
    if gap:
        frame.loc[30, "close"] = float("nan")
    get_db().save_daily_data(frame, "AAPL", "fixture")
    result = call_tool("calculate_ma", days=None)
    assert result["source"] == "db_cache"
    assert result["data_points"] == 250
    assert result["total_ma_count"] == (6 if gap else 7)
    assert result["ma_alignment"] == "多头排列"
    if gap:
        assert result["ma"]["ma250"] is None
    else:
        assert result["ma"]["ma250"]["value"] == 125.5


@pytest.mark.parametrize(("periods", "count", "alignment"), [
    ("20,60", 0, "数据不足"),
    ("5,20", 1, "多头排列"),
])
def test_ma_alignment_requires_an_available_average(call_tool, daily_bars, periods, count, alignment):
    daily_bars([10, 11, 12, 13, 14, 15], [100] * 6)
    result = call_tool("calculate_ma", periods=periods)
    assert result["ma"]["ma20"] is None
    assert result["total_ma_count"] == result["above_ma_count"] == count
    assert result["ma_alignment"] == alignment


@pytest.mark.parametrize(("closes", "volumes", "up", "down", "pattern"), [
    ([10] * 6, [100] * 6, 0, 0, "量价关系中性"),
    ([10, 11, 11, 10, 11, 12], [900, 100, 500, 60, 100, 100], 100, 60, "量价配合良好"),
    ([10, 11, 12, 13, 14, 15], [100] * 6, 100, 0, "量价关系中性"),
    ([10, 9, 8, 7, 6, 5], [100] * 6, 0, 100, "量价关系中性"),
])
def test_volume_analysis_compares_only_observed_directions(
    call_tool, daily_bars, closes, volumes, up, down, pattern,
):
    daily_bars(closes, volumes)
    result = call_tool("get_volume_analysis")
    assert result["avg_up_day_volume"] == up
    assert result["avg_down_day_volume"] == down
    assert result["pattern"].startswith(pattern)
