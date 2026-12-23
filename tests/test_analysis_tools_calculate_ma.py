# -*- coding: utf-8 -*-
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from data_provider.base import DataFetcherManager
from src.agent.tools import analysis_tools
from src.services import history_loader


def _serve_history(monkeypatch, closes):
    frame = pd.DataFrame({"close": closes})
    monkeypatch.setattr(history_loader, "load_history_df", lambda stock_code, days=120, **kwargs: (frame, "fixture"))


def test_zero_period_does_not_create_nan_ma_entry(monkeypatch):
    _serve_history(monkeypatch, [10, 11, 12, 13, 14, 15])

    result = analysis_tools._handle_calculate_ma("AAPL", periods="0,5", days=6)

    assert set(result["ma"]) == {"ma5"}
    assert result["ma"]["ma5"]["value"] == 13.0
    assert result["total_ma_count"] == 1
    assert result["ma_alignment"] == "多头排列"


@pytest.mark.parametrize("periods,days,expected", [
    (None, None, 250), ("5,300", None, 300), ("5,10", None, 120), ("5,250", 60, 60),
])
def test_ma_lookback(monkeypatch, periods, days, expected):
    frame = pd.DataFrame({"close": range(1, 301)})

    def load(code, days, **kwargs):
        assert days == expected
        return frame.tail(days), "fixture"

    monkeypatch.setattr(history_loader, "load_history_df", load)
    args = {} if days is None else {"days": days}
    result = analysis_tools._handle_calculate_ma("AAPL", periods, **args)
    if periods is None:
        assert result["ma"]["ma250"]["value"] == 175.5
    elif expected == 300:
        assert result["ma"]["ma300"]["value"] == 150.5
    elif days == 60:
        assert result["ma"]["ma250"] is None


@pytest.mark.parametrize("missing", [None, float("inf"), float("-inf")])
def test_gap_invalidates_only_affected_windows(monkeypatch, missing):
    prices = list(range(1, 251))
    prices[30] = missing
    _serve_history(monkeypatch, prices)
    result = analysis_tools._handle_calculate_ma("AAPL")
    json.dumps(result, allow_nan=False)
    assert result["ma"]["ma250"] is None
    assert result["total_ma_count"] == result["above_ma_count"] == 6
    assert result["ma_alignment"] == "多头排列"


def test_invalid_latest_close_does_not_form_a_signal(monkeypatch):
    _serve_history(monkeypatch, [1, 2, 3, 4, 5, None])
    result = analysis_tools._handle_calculate_ma("AAPL")
    assert "error" in result
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("code", ["sz399001", "600519"])
def test_short_daily_source_fallback_for_cn_indices_and_stocks(code):
    frame = pd.DataFrame({"date": pd.bdate_range(end="2026-01-09", periods=250), "close": range(250)})
    first = SimpleNamespace(name="TencentFetcher", priority=0, get_daily_data=Mock(return_value=frame.tail(100)))
    second = SimpleNamespace(name="AkshareFetcher", priority=1, get_daily_data=Mock(return_value=frame))
    manager = DataFetcherManager([first, second])
    result, source = manager.get_daily_data(code, days=250, min_records=250)
    first.get_daily_data.assert_called_once()
    assert source == "AkshareFetcher"
    assert len(result) == 250


@pytest.mark.parametrize("cached,available,expected", [(200, 300, 250), (0, 300, 250), (200, 50, 200), (0, 50, 100)])
def test_ma_uses_full_history_or_preserves_best_short_result(monkeypatch, cached, available, expected):
    end = date(2026, 1, 9)

    def frame(size):
        return pd.DataFrame({"date": pd.bdate_range(end=end, periods=size), "close": range(1, size + 1)})

    rows = [SimpleNamespace(date=row["date"].date(), to_dict=row.copy)
            for row in frame(cached).to_dict("records")]
    db = Mock()
    db.get_data_range.return_value = rows
    monkeypatch.setattr("src.storage.get_db", lambda: db)
    first = SimpleNamespace(name="AlphaVantageFetcher", priority=3, get_daily_data=Mock(return_value=frame(100)))
    second = SimpleNamespace(name="YfinanceFetcher", priority=4, get_daily_data=Mock(
        side_effect=lambda **kw: frame(available).tail(kw["days"])))
    manager = DataFetcherManager([first, second])
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    frozen = history_loader.set_frozen_target_date(end)
    try:
        result = analysis_tools._handle_calculate_ma("AAPL")
    finally:
        history_loader.reset_frozen_target_date(frozen)
    first.get_daily_data.assert_called_once()
    second.get_daily_data.assert_called_once()
    assert result["data_points"] == expected
    assert (result["ma"]["ma250"] is not None) == (expected == 250)
    assert result["ma"]["ma60"] is not None


@pytest.fixture
def cold_history(monkeypatch):
    db = Mock()
    db.get_data_range.return_value = []
    monkeypatch.setattr("src.storage.get_db", lambda: db)
    token = history_loader.set_frozen_target_date(date(2026, 1, 9))
    try:
        yield db
    finally:
        history_loader.reset_frozen_target_date(token)


@pytest.mark.parametrize("gap", [30, -1])
def test_real_yfinance_cleaning_preserves_missing_closes_for_ma(monkeypatch, cold_history, gap):
    from data_provider.yfinance_fetcher import YfinanceFetcher

    raw = pd.DataFrame({"Close": range(1, 252), "Volume": 100.0, "Open": 1, "High": 260, "Low": 1},
                       index=pd.bdate_range(end="2026-01-09", periods=251, name="Date"))
    raw.loc[raw.index[gap], "Close"] = float("nan")
    monkeypatch.setattr("yfinance.download", lambda **kwargs: raw.copy())
    manager = DataFetcherManager([YfinanceFetcher()])
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    result = analysis_tools._handle_calculate_ma("AAPL")
    if gap == -1:
        assert "valid latest close" in result["error"]
    else:
        assert result["ma"]["ma250"] is None
        assert result["total_ma_count"] == result["above_ma_count"] == 6


@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.parametrize("quant", [True, False])
def test_shorter_newer_series_cannot_displace_usable_bars(monkeypatch, cold_history, cached, quant):
    def frame(size, end):
        return pd.DataFrame({"date": pd.bdate_range(end=end, periods=size), "close": range(1, size + 1),
                             "open": range(1, size + 1), "high": range(2, size + 2),
                             "low": range(size), "volume": 1000.0})

    short = frame(10 if quant else 100, "2026-01-09")
    longer = frame(50 if quant else 250, "2026-01-08")
    if cached:
        cold_history.get_data_range.return_value = [
            SimpleNamespace(date=row["date"].date(), to_dict=row.copy) for row in short.to_dict("records")
        ]
    first, second = (longer, short) if quant and not cached else (short, longer)
    providers = [SimpleNamespace(name="YfinanceFetcher", priority=4, get_daily_data=Mock(return_value=second))]
    if not cached:
        providers.insert(0, SimpleNamespace(name="AlphaVantageFetcher", priority=3,
                                           get_daily_data=Mock(return_value=first)))
    manager = DataFetcherManager(providers)
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    if quant:
        result = analysis_tools._handle_calculate_quant_factors("AAPL")
        assert result["bars_analyzed"] == 50
    else:
        result = analysis_tools._handle_calculate_ma("AAPL")
        assert result["ma"]["ma250"]["value"] == 125.5
        assert result["data_date"] == "2026-01-08"
