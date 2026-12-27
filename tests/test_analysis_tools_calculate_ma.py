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


def _price_bars(size=251, end="2026-01-09"):
    return pd.DataFrame({"date": pd.bdate_range(end=end, periods=size),
                         "open": 1, "high": 260, "low": 1, "volume": 1000,
                         "close": [float(i) for i in range(1, size + 1)]})


def _alpha_missing_close(monkeypatch, size, gap):
    from data_provider.alphavantage_fetcher import AlphaVantageFetcher

    alpha = AlphaVantageFetcher()
    alpha._api_key = "fixture"
    alpha.random_sleep = Mock()
    series = {row.date.strftime("%Y-%m-%d"): {"1. open": 1, "2. high": 260, "3. low": 1,
                                              "4. close": row.close, "5. volume": 1000}
              for row in _price_bars(size).itertuples()}
    del list(series.values())[gap]["4. close"]
    response = Mock()
    response.json.return_value = {"Time Series (Daily)": series}
    monkeypatch.setattr("data_provider.alphavantage_fetcher.requests.get", Mock(return_value=response))
    return alpha


def test_alpha_missing_latest_never_becomes_zero(monkeypatch, cold_history):
    manager = DataFetcherManager([_alpha_missing_close(monkeypatch, 251, -1)])
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    assert "valid latest close" in analysis_tools._handle_calculate_ma("AAPL")["error"]


@pytest.mark.parametrize("provider", ["tickplus", "tickflow"])
def test_tick_cleaners_preserve_ma_gap(monkeypatch, cold_history, provider):
    from data_provider.tickflow_fetcher import TickFlowFetcher
    from data_provider.tickplus_fetcher import TickPlusFetcher

    raw = _price_bars()
    raw.loc[30, "close"] = None
    if provider == "tickplus":
        fetcher = TickPlusFetcher("fixture")
        raw = raw.rename(columns=dict(date="t", open="o", high="h", low="l", close="c", volume="v"))
        raw = raw.assign(a=1, pc=1, code="600519")
    else:
        fetcher = TickFlowFetcher("fixture")
    fetcher._fetch_raw_data = Mock(return_value=raw)
    manager = DataFetcherManager([fetcher])
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    result = analysis_tools._handle_calculate_ma("600519")
    assert result["ma"]["ma250"] is None
    assert result["total_ma_count"] == 6


@pytest.mark.parametrize("quant", [True, False])
def test_provider_choice_counts_usable_closes(monkeypatch, cold_history, quant):
    alpha = _alpha_missing_close(monkeypatch, 20 if quant else 251, 5)
    frame = _price_bars(20, "2026-01-08") if quant else _price_bars(250)
    yahoo = SimpleNamespace(name="YfinanceFetcher", priority=0 if quant else 5,
                            get_daily_data=Mock(return_value=frame))
    manager = DataFetcherManager([alpha, yahoo])
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    if quant:
        result = analysis_tools._handle_calculate_quant_factors("AAPL")
        assert result["bars_analyzed"] == 20
    else:
        result = analysis_tools._handle_calculate_ma("AAPL")
        assert result["ma"]["ma250"]["value"] == 125.5
    assert result["source"] == "YfinanceFetcher"
    yahoo.get_daily_data.assert_called_once()


@pytest.mark.parametrize("gap", [30, -1])
def test_sqlite_roundtrip_preserves_cleaned_gaps(monkeypatch, cold_history, gap):
    from data_provider.yfinance_fetcher import YfinanceFetcher
    from src.agent.tools import data_tools
    from src.storage import DatabaseManager

    DatabaseManager.reset_instance()
    db = DatabaseManager("sqlite:///:memory:")
    try:
        monkeypatch.setattr("src.storage.get_db", lambda: db)
        monkeypatch.setattr(data_tools, "_get_db", lambda: db)
        frame = _price_bars()
        raw = frame.set_index("date").rename_axis("Date").rename(columns=str.title)
        raw.iloc[gap, raw.columns.get_loc("Close")] = float("nan")
        monkeypatch.setattr("yfinance.download", lambda **kw: raw.copy())
        manager = DataFetcherManager([YfinanceFetcher()])
        monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
        before = analysis_tools._handle_calculate_ma("AAPL")
        data_tools._handle_get_daily_history("AAPL", 250)
        assert len(db.get_data_range("AAPL", date(2024, 1, 1), date(2026, 1, 9))) == 250
        manager.get_daily_data = Mock(return_value=(None, "none"))
        after = analysis_tools._handle_calculate_ma("AAPL")
        if gap == -1:
            assert after["error"] == before["error"]
        else:
            assert after["ma"] == before["ma"]
            assert after["total_ma_count"] == 6
        manager.get_daily_data.assert_called_once()
        manager.get_daily_data = Mock(return_value=(frame.copy(), "Backup"))
        recovered = analysis_tools._handle_calculate_ma("AAPL")
        assert recovered["source"] == "Backup"
        db.save_daily_data(frame.iloc[[gap]], "AAPL", "Backup")
        manager.get_daily_data.reset_mock()
        assert analysis_tools._handle_calculate_ma("AAPL")["ma"]["ma250"]["value"] == 126.5
        manager.get_daily_data.assert_not_called()
    finally:
        DatabaseManager.reset_instance()


def test_quant_uses_actual_latest_valid_date(monkeypatch, cold_history):
    frame = _price_bars(21)
    frame.loc[20, "close"] = 0
    manager = Mock()
    manager.get_daily_data.return_value = (frame, "fixture")
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    result = analysis_tools._handle_calculate_quant_factors("AAPL")
    assert result["bars_analyzed"] == 20
    assert result["data_date"] == "2026-01-08"
    assert result["is_stale"]


def test_hithink_does_not_silently_reuse_previous_close(monkeypatch, cold_history):
    from data_provider.hithink_fetcher import HiThinkFetcher

    raw = _price_bars().rename(columns=dict(open="open_price", high="high_price",
                                            low="low_price", close="close_price")).assign(turnover=1)
    raw.loc[250, "close_price"] = None
    fetcher = HiThinkFetcher("fixture", retry_backoff=0)
    fetcher._fetch_raw_data = Mock(return_value=raw)
    manager = DataFetcherManager([fetcher])
    monkeypatch.setattr(history_loader, "_get_fetcher_manager", lambda: manager)
    assert "valid latest close" in analysis_tools._handle_calculate_ma("600519")["error"]
