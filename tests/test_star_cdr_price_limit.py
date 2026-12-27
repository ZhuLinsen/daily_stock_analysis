# -*- coding: utf-8 -*-
"""STAR Market CDRs (689xxx) trade with the same ±20% price limit as 688xxx shares."""

import pandas as pd
import pytest

from data_provider.akshare_fetcher import AkshareFetcher
from data_provider.base import is_kc_cy_stock
from data_provider.efinance_fetcher import EfinanceFetcher
from data_provider.tickflow_fetcher import TickFlowFetcher


@pytest.mark.parametrize(
    "code",
    ["688981", "689009", "689009.SH", "300750", "301012"],
)
def test_star_and_chinext_codes_have_20pct_limit(code):
    assert is_kc_cy_stock(code)


@pytest.mark.parametrize(
    "code",
    ["600519", "605499", "601888", "000001", "002594", "003816", ""],
)
def test_main_board_codes_are_not_star_or_chinext(code):
    assert not is_kc_cy_stock(code)


def test_tickflow_limit_ratio_for_star_cdr():
    assert TickFlowFetcher._get_limit_ratio("689009", "九号公司") == 0.20
    assert TickFlowFetcher._get_limit_ratio("688981", "中芯国际") == 0.20
    assert TickFlowFetcher._get_limit_ratio("600519", "贵州茅台") == 0.10


def _quotes(rows):
    return pd.DataFrame(
        rows,
        columns=["股票代码", "股票名称", "最新价", "昨收", "成交额"],
    )


@pytest.mark.parametrize(
    "make_fetcher",
    [
        lambda: AkshareFetcher(sleep_min=0, sleep_max=0),
        lambda: EfinanceFetcher(sleep_min=0, sleep_max=0),
    ],
    ids=["akshare", "efinance"],
)
def test_market_stats_use_20pct_limit_for_star_cdr(make_fetcher):
    fetcher = make_fetcher()

    # +20% on 689009 is a limit-up close; +10% is not.
    stats = fetcher._calc_market_stats(
        _quotes(
            [
                ["689009", "九号公司", 60.0, 50.0, 100_000_000.0],
                ["688981", "中芯国际", 60.0, 50.0, 100_000_000.0],
                ["600000", "浦发银行", 11.0, 10.0, 100_000_000.0],
            ]
        )
    )
    assert stats["limit_up_count"] == 3

    stats = fetcher._calc_market_stats(
        _quotes(
            [
                ["689009", "九号公司", 55.0, 50.0, 100_000_000.0],
                ["689009", "九号公司", 45.0, 50.0, 100_000_000.0],
            ]
        )
    )
    assert stats["limit_up_count"] == 0
    assert stats["limit_down_count"] == 0

    stats = fetcher._calc_market_stats(
        _quotes([["689009", "九号公司", 40.0, 50.0, 100_000_000.0]])
    )
    assert stats["limit_down_count"] == 1
