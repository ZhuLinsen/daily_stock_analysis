# -*- coding: utf-8 -*-
"""AlpacaFetcher offline tests: no network, no real keys."""
from unittest.mock import patch

import pytest

from data_provider.alpaca_fetcher import AlpacaFetcher
from data_provider.base import DataFetcherManager, DataFetchError
from data_provider.realtime_types import RealtimeSource

BARS = {"bars": [{"t": "2026-12-02T05:00:00Z", "o": 10, "h": 11, "l": 9, "c": 10, "v": 100, "vw": 10},
                 {"t": "2026-12-03T05:00:00Z", "o": 10, "h": 12, "l": 10, "c": 11, "v": 200, "vw": 11}]}


def snapshot(daily_date="2026-12-04"):
    return {"latestTrade": {"p": 12.1, "t": "2026-12-04T15:30:00.123456789Z"},
            "dailyBar": {"t": f"{daily_date}T05:00:00Z", "o": 11.5, "h": 12.5, "l": 11.2, "c": 12.1, "v": 5},
            "prevDailyBar": {"t": "2026-12-02T05:00:00Z", "c": 11.0}}


@pytest.fixture
def fetcher(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    return AlpacaFetcher()


def test_needs_both_keys(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    assert not AlpacaFetcher.has_keys()
    with pytest.raises(DataFetchError):
        AlpacaFetcher()._fetch_raw_data("AAPL", "2026-12-01", "2026-12-03")


def test_daily_bars_use_the_full_market_feed(fetcher):
    with patch.object(fetcher, "_get", return_value=BARS) as get:
        df = fetcher._normalize_data(fetcher._fetch_raw_data("AAPL", "2026-12-01", "2026-12-03"), "AAPL")
    assert get.call_args[0][1]["feed"] == "sip"
    assert list(df["close"]) == [10, 11] and df["pct_chg"].iloc[-1] == 10.0
    assert str(df["date"].iloc[-1]) == "2026-12-03"


def test_live_quote_leaves_partial_volume_empty(fetcher):
    with patch.object(fetcher, "_get", return_value=snapshot()):
        q = fetcher.get_realtime_quote("AAPL")
    assert q.source == RealtimeSource.ALPACA and q.price == 12.1 and q.volume is None
    assert q.pre_close == 11.0 and q.change_pct == 10.0 and q.open_price == 11.5


def test_premarket_compares_with_the_last_session(fetcher):
    with patch.object(fetcher, "_get", return_value=snapshot(daily_date="2026-12-03")):
        q = fetcher.get_realtime_quote("AAPL")
    assert q.pre_close == 12.1 and q.open_price is None


def test_failure_returns_nothing(fetcher):
    with patch.object(fetcher, "_get", side_effect=RuntimeError("403")):
        assert fetcher.get_realtime_quote("AAPL") is None


@pytest.mark.parametrize("keys", [True, False])
def test_manager_uses_it_only_with_keys(monkeypatch, keys):
    for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        if keys:
            monkeypatch.setenv(name, "test")
        else:
            monkeypatch.delenv(name, raising=False)
    manager = DataFetcherManager()
    order = manager._us_realtime_source_order(prefer_lb=False, is_us_index=False)
    assert (order[0] == "AlpacaFetcher") is keys
    assert "AlpacaFetcher" not in manager._us_realtime_source_order(prefer_lb=False, is_us_index=True)
