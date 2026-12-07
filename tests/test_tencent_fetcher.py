# -*- coding: utf-8 -*-
"""Tests for Tencent direct daily K-line fetcher."""

from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from requests import ReadTimeout, Response

from data_provider import DataFetcherManager, tencent_fetcher
from data_provider.tencent_fetcher import (
    TencentFetcher,
    _is_star_market,
    _lots_to_shares,
    _to_tencent_symbol,
)
from src.services import market_sentiment


def _market_quote(
    symbol, *, price="10", previous="10", amount="100000000", amount_wan="10000",
    upper="11", lower="9", status="", timestamp="20261207150500",
):
    fields = [""] * 88
    fields[1:5] = ["样例", symbol[2:], price, previous]
    fields[30] = timestamp
    fields[35] = f"{price}/500/{amount}" if amount else ""
    fields[37] = amount_wan
    fields[40] = status
    fields[47:49] = [upper, lower]
    return f'v_{symbol}="{"~".join(fields)}";'


def _quote_response(body):
    response = Response()
    response.status_code = 200
    response._content = body.encode("gbk")
    return response


def _set_market_roster(monkeypatch, codes):
    monkeypatch.setattr(tencent_fetcher, "get_market_now", lambda _: datetime(2026, 12, 7, 16))
    monkeypatch.setattr(tencent_fetcher, "get_active_a_share_stock_codes", lambda: tuple(codes))


def test_tencent_market_stats_runs_last_and_aggregates_exchange_quotes(monkeypatch):
    _set_market_roster(monkeypatch, (
        "600000.SH", "600001.SH", "600002.SH", "000001.SZ", "000002.SZ", "920001.BJ",
    ))
    tencent = TencentFetcher()
    tencent.priority = -1
    primary = SimpleNamespace(name="EfinanceFetcher", priority=0, get_market_stats=MagicMock())
    manager = DataFetcherManager(fetchers=[tencent, primary])
    monkeypatch.setattr(manager, "_get_tickflow_fetcher", lambda: None)
    primary.get_market_stats.return_value = {"up_count": 99}

    rows = [
        _market_quote("sh600000", price="10.50", upper="10.50", amount="123000000"),
        _market_quote("sh600001", status="S", amount="0"),
        _market_quote("sh600002", status="D"),
        _market_quote("sz000001", price="9.00", amount=""),
        _market_quote("sz000002"),
        _market_quote("bj920001", price="13.00", upper="13.00"),
    ]
    with patch("data_provider.tencent_fetcher.requests.get") as request:
        assert manager.get_market_stats() == {"up_count": 99}
        request.assert_not_called()

        primary.get_market_stats.return_value = None
        request.side_effect = [ReadTimeout, _quote_response("\r\n".join(rows))]
        stats = manager.get_market_stats(include_provider=True, allow_cache=False)

    primary.get_market_stats.assert_called_with(allow_cache=False)
    assert request.call_count == 2
    assert all(call.kwargs["timeout"] == (3, 5) for call in request.call_args_list)
    assert stats == {
        "provider": "TencentFetcher",
        "up_count": 2, "down_count": 1, "flat_count": 1,
        "limit_up_count": 2, "limit_down_count": 1, "total_amount": 3.23,
        "coverage": {"received": 6, "expected": 6, "trade_date": "2026-12-07"},
    }


@pytest.mark.parametrize("active_timestamp", ["20261207100000", "20261207150000"])
def test_tencent_sentiment_uses_closing_quotes_only(monkeypatch, active_timestamp):
    _set_market_roster(monkeypatch, ("600000.SH", "600001.SH", "000001.SZ", "920001.BJ"))
    manager = DataFetcherManager(fetchers=[TencentFetcher()])
    monkeypatch.setattr(manager, "_get_tickflow_fetcher", lambda: None)
    now = datetime(2026, 12, 7, 16)
    monkeypatch.setattr(market_sentiment, "get_market_now", lambda _: now)
    monkeypatch.setattr(market_sentiment, "DataFetcherManager", lambda: manager)
    rows = [
        _market_quote("sh600000", price="11", timestamp=active_timestamp),
        _market_quote("sh600001", status="S", amount="0", timestamp="20261207100000"),
        _market_quote("sz000001"),
        _market_quote("bj920001"),
    ]
    with patch.object(tencent_fetcher.requests, "get", return_value=_quote_response("\n".join(rows))):
        assert manager.get_market_stats(purpose="market_review:cn")["up_count"] == 1
        metrics, trace = market_sentiment._market_breadth(now.date())

    if active_timestamp.endswith("100000"):
        assert trace["status"] == "source_unavailable"
        assert all(value is None for value in metrics.values())
    else:
        assert trace["status"] == "available"
        assert trace["coverage"]["closing_quotes_verified"]
        assert trace["coverage"]["received"] == 4
        assert metrics["advancing_count"] == 1
        assert metrics["turnover_yuan"] == 200_000_000


@pytest.mark.parametrize("stale_extra_quote", [False, True])
def test_tencent_market_stats_handles_lost_batch_without_publishing_low_coverage(
    monkeypatch, stale_extra_quote,
):
    codes = ["600000.SH", "000001.SZ", "920001.BJ"]
    codes.extend(f"{600001 + index:06d}.SH" for index in range(97))
    _set_market_roster(monkeypatch, codes)
    monkeypatch.setattr(tencent_fetcher, "_QUOTE_BATCH_SIZE", 2)
    requests_by_symbol = Counter()

    def get_quotes(url, **kwargs):
        symbols = url.split("=")[1].split(",")
        requests_by_symbol.update(symbols)
        if "sh600000" in symbols:
            raise ReadTimeout
        rows = []
        for symbol in symbols:
            timestamp = "20261204150500" if symbol == "sz000001" and stale_extra_quote else "20261207150500"
            rows.append(_market_quote(symbol, timestamp=timestamp))
        return _quote_response("\n".join(rows))

    monkeypatch.setattr(tencent_fetcher.requests, "get", get_quotes)
    stats = TencentFetcher().get_market_stats()
    assert requests_by_symbol["sh600000"] == 2
    if stale_extra_quote:
        assert requests_by_symbol["sz000001"] == 2
        assert stats is None
    else:
        assert stats["coverage"]["received"] == stats["flat_count"] == 98
        assert stats["coverage"]["expected"] == 100


def _read_priority_from_fresh_process(value: str | None) -> int:
    env = os.environ.copy()
    if value is None:
        env.pop("TENCENT_PRIORITY", None)
    else:
        env["TENCENT_PRIORITY"] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from data_provider.tencent_fetcher import TencentFetcher; "
                "print(TencentFetcher().priority)"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return int(result.stdout.strip().splitlines()[-1])


def test_tencent_priority_defaults_to_last_resort_and_allows_override() -> None:
    assert _read_priority_from_fresh_process(None) == 5
    assert _read_priority_from_fresh_process("2") == 2


def test_tencent_priority_honors_env_set_after_package_import() -> None:
    env = os.environ.copy()
    env.pop("TENCENT_PRIORITY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import data_provider; "
                "import os; "
                "os.environ['TENCENT_PRIORITY'] = '0'; "
                "from data_provider import DataFetcherManager; "
                "manager = DataFetcherManager(); "
                "print([(f.name, f.priority) for f in manager._get_fetchers_snapshot() if f.name == 'TencentFetcher'][0][1])"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert int(result.stdout.strip().splitlines()[-1]) == 0


def test_tencent_priority_honors_dotenv_when_manager_loads_config_after_package_import(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("TENCENT_PRIORITY=0\n", encoding="utf-8")

    env = os.environ.copy()
    env.pop("TENCENT_PRIORITY", None)
    env["ENV_FILE"] = str(env_file)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import data_provider; "
                "from data_provider import DataFetcherManager; "
                "manager = DataFetcherManager(); "
                "print([(f.name, f.priority) for f in manager._get_fetchers_snapshot() if f.name == 'TencentFetcher'][0][1])"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert int(result.stdout.strip().splitlines()[-1]) == 0


def test_tencent_symbol_conversion_supports_a_share_markets() -> None:
    assert _to_tencent_symbol("600519") == "sh600519"
    assert _to_tencent_symbol("000001") == "sz000001"
    assert _to_tencent_symbol("920748") == "bj920748"
    assert _to_tencent_symbol("sh000016") == "sh000016"
    assert _to_tencent_symbol("000016.SH") == "sh000016"
    assert _to_tencent_symbol("sz399001") == "sz399001"


def test_tencent_fetcher_preserves_explicit_index_market_for_daily_request() -> None:
    payload = {
        "data": {
            "sh000016": {
                "qfqday": [
                    ["2026-08-21", "100", "101", "102", "99", "1000", "101000"]
                ]
            }
        }
    }
    response = MagicMock()
    response.json.return_value = payload

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response) as request:
        df = TencentFetcher().get_daily_data(
            "sh000016", start_date="2026-08-01", end_date="2026-08-21"
        )

    assert not df.empty
    assert request.call_args.kwargs["params"]["param"].startswith("sh000016,day,")


def test_tencent_fetcher_get_stock_name_uses_lightweight_quote_request() -> None:
    response = MagicMock()
    response.text = 'v_sh000016="1~上证50~000016~0";'

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response) as request:
        name = TencentFetcher().get_stock_name("sh000016")

    assert name == "上证50"
    assert request.call_args.args[0] == "https://qt.gtimg.cn/q=sh000016"
    response.raise_for_status.assert_called_once_with()


def test_tencent_fetcher_get_stock_name_rejects_mismatched_response_code() -> None:
    response = MagicMock()
    response.text = 'v_sh000016="1~沪深300~000300~0";'

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response):
        name = TencentFetcher().get_stock_name("sh000016")

    assert name is None


def test_tencent_fetcher_get_stock_name_decodes_real_gbk_response() -> None:
    response = Response()
    response.status_code = 200
    response.url = "https://qt.gtimg.cn/q=sh000016"
    response.encoding = "ISO-8859-1"
    response._content = 'v_sh000016="1~上证50~000016~0";'.encode("gbk")

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response):
        name = TencentFetcher().get_stock_name("sh000016")

    assert name == "上证50"


def test_tencent_fetcher_parses_qfq_daily_response() -> None:
    payload = {
        "data": {
            "sz000001": {
                "qfqday": [
                    ["2026-05-06", "10.00", "10.50", "10.80", "9.90", "12345", "67890"],
                    ["2026-05-07", "10.50", "10.70", "10.90", "10.30", "22345", "77890"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    fetcher = TencentFetcher()
    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = fetcher.get_daily_data("000001", start_date="2026-05-01", end_date="2026-05-10")

    assert captured["url"] == "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    assert captured["params"]["param"].startswith("sz000001,day,2026-05-01,2026-05-10,")
    assert captured["params"]["param"].endswith(",qfq")
    assert list(df.columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "pct_chg",
        "ma5",
        "ma10",
        "ma20",
        "volume_ratio",
    ]
    assert len(df) == 2
    assert float(df.iloc[0]["close"]) == 10.5
    assert float(df.iloc[0]["volume"]) == 1234500.0
    assert float(df.iloc[1]["amount"]) == 77890.0


def test_tencent_fetcher_requests_explicit_historical_date_window() -> None:
    payload = {
        "data": {
            "sz000001": {
                "qfqday": [
                    ["2020-05-04", "8.00", "8.20", "8.40", "7.80", "5000", "20000"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    fetcher = TencentFetcher()
    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = fetcher.get_daily_data("000001", start_date="2020-05-01", end_date="2020-05-31")

    assert captured["url"] == "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    assert ",day,2020-05-01,2020-05-31," in captured["params"]["param"]
    assert captured["params"]["param"].endswith(",qfq")
    assert len(df) == 1
    assert float(df.iloc[0]["close"]) == 8.2
    assert float(df.iloc[0]["volume"]) == 500000.0


def test_tencent_fetcher_preserves_amount_column_when_missing() -> None:
    payload = {
        "data": {
            "sh600519": {
                "qfqday": [
                    ["2026-05-06", "100.00", "101.00", "102.00", "99.00", "1000"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    with patch("data_provider.tencent_fetcher.requests.get", return_value=FakeResponse()):
        df = TencentFetcher().get_daily_data("600519", start_date="2026-05-01", end_date="2026-05-10")

    assert "amount" in df.columns
    assert pd.isna(df.iloc[0]["amount"])
    assert float(df.iloc[0]["volume"]) == 100000.0


def test_tencent_fetcher_returns_empty_frame_for_empty_history() -> None:
    payload = {"data": {"sz000001": {"qfqday": []}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    with patch("data_provider.tencent_fetcher.requests.get", return_value=FakeResponse()):
        df = TencentFetcher().get_daily_data("000001", start_date="2026-05-01", end_date="2026-05-10")

    assert df.empty


def test_tencent_fetcher_keeps_short_history_when_cap_not_hit() -> None:
    payload = {
        "data": {
            "sz000001": {
                "qfqday": [
                    ["2023-01-03", "10.00", "10.50", "10.80", "9.90", "12345", "67890"],
                    ["2023-01-04", "10.50", "10.70", "10.90", "10.30", "22345", "77890"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2020-01-01", end_date="2026-05-10")

    assert ",day,2020-01-01,2026-05-10,800,qfq" in captured["params"]["param"]
    assert len(df) == 2
    assert float(df.iloc[0]["close"]) == 10.5


def test_tencent_fetcher_keeps_near_cap_short_history_for_new_listing() -> None:
    rows = [
        [
            day.strftime("%Y-%m-%d"),
            "10.00",
            "10.50",
            "10.80",
            "9.90",
            str(10000 + index),
            str(20000 + index),
        ]
        for index, day in enumerate(pd.date_range("2024-01-03", periods=799, freq="D"))
    ]
    payload = {"data": {"sz000001": {"qfqday": rows}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2020-01-01", end_date="2026-05-10")

    assert ",day,2020-01-01,2026-05-10,800,qfq" in captured["params"]["param"]
    assert len(df) == 799
    assert float(df.iloc[0]["close"]) == 10.5


def test_tencent_fetcher_keeps_capped_history_when_start_is_weekend() -> None:
    rows = [
        [
            day.strftime("%Y-%m-%d"),
            "10.00",
            "10.50",
            "10.80",
            "9.90",
            str(10000 + index),
            str(20000 + index),
        ]
        for index, day in enumerate(pd.bdate_range("2024-03-04", periods=800))
    ]
    payload = {"data": {"sz000001": {"qfqday": rows}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2024-03-02", end_date="2027-05-10")

    assert ",day,2024-03-02,2027-05-10,800,qfq" in captured["params"]["param"]
    assert len(df) == 800
    assert pd.Timestamp(df.iloc[0]["date"]).strftime("%Y-%m-%d") == "2024-03-04"


def test_tencent_fetcher_rejects_capped_incomplete_history() -> None:
    rows = [
        [
            day.strftime("%Y-%m-%d"),
            "10.00",
            "10.50",
            "10.80",
            "9.90",
            str(10000 + index),
            str(20000 + index),
        ]
        for index, day in enumerate(pd.date_range("2023-01-03", periods=800, freq="D"))
    ]
    payload = {"data": {"sz000001": {"qfqday": rows}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2020-01-01", end_date="2026-05-10")

    assert ",day,2020-01-01,2026-05-10,800,qfq" in captured["params"]["param"]
    assert df.empty


def test_star_market_detection_accepts_prefixed_bare_and_suffixed_codes() -> None:
    for code in ("sh688111", "SH688111", "688111", "688111.SH", "sh689009", "689009.SH"):
        assert _is_star_market(code), code
    for code in ("sh600000", "600000", "sz000001", "sz300750", "bj920199", "000688", ""):
        assert not _is_star_market(code), code


def test_lots_to_shares_keeps_star_market_volume_in_shares() -> None:
    # Tencent reports STAR Market (688/689) volume in shares already.
    assert _lots_to_shares("4421640", "sh688111") == 4421640.0
    assert _lots_to_shares("1000", "689009.SH") == 1000.0
    # Other A-shares are reported in lots (100 shares).
    assert _lots_to_shares("107450", "sh603501") == 10745000.0
    assert _lots_to_shares("147895", "sz002230") == 14789500.0
    assert _lots_to_shares("15073", "bj920199") == 1507300.0
    # Legacy call without symbol keeps the lot conversion.
    assert _lots_to_shares("12345") == 1234500.0


def test_lots_to_shares_passes_through_invalid_volume() -> None:
    assert _lots_to_shares(None, "sh688111") is None
    assert _lots_to_shares("n/a", "sh600000") == "n/a"


def test_tencent_fetcher_does_not_multiply_star_market_volume() -> None:
    payload = {
        "data": {
            "sh688111": {
                "qfqday": [
                    ["2026-09-18", "220.00", "223.61", "225.00", "219.00", "5100511", "1139410078"],
                    ["2026-09-21", "223.00", "223.59", "226.00", "221.00", "4421640", "989524266"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    fetcher = TencentFetcher()
    with patch("data_provider.tencent_fetcher.requests.get", lambda url, **kw: FakeResponse()):
        df = fetcher.get_daily_data("688111", start_date="2026-09-15", end_date="2026-09-22")

    assert float(df.iloc[0]["volume"]) == 5100511.0
    assert float(df.iloc[1]["volume"]) == 4421640.0
    # volume * close / amount should be ~1 when units are consistent.
    ratio = float(df.iloc[1]["volume"]) * float(df.iloc[1]["close"]) / float(df.iloc[1]["amount"])
    assert 0.99 < ratio < 1.01
