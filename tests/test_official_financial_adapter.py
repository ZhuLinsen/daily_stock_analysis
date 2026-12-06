from types import SimpleNamespace
from unittest.mock import patch

import pytest

from data_provider.official_financial_adapter import parse_li, OfficialFinancialAdapter

TEXT = ('Li Auto Inc. unaudited financial results for the quarter ended September 30, 2026. '
        'Total revenues were RMB28.8 billion. Net loss was RMB309.7 million. '
        'Net cash provided by operating activities was RMB3.2 billion. Vehicle margin was 15.3%.')
URL = 'https://ir.lixiang.com/news-releases/news-release-details/example'


def test_issuer_financials_preserve_period_currency_and_total_profit_basis():
    result = parse_li(TEXT, URL)
    report = result['earnings']['financial_report']
    assert report['report_date'] == '2026-09-30'
    assert report['period_start'] == '2026-07-01'
    assert report['period_basis'] == 'single_quarter'
    assert report['currency'] == 'CNY'
    assert report['revenue'] == 28_800_000_000
    assert report['net_profit'] == -309_700_000
    assert 'net_profit_parent' not in report
    assert report['operating_cash_flow'] == 3_200_000_000
    assert result['growth']['vehicle_margin'] == 15.3


def test_missing_financial_figures_never_become_success():
    with pytest.raises(ValueError):
        parse_li('Li Auto quarter ended September 30, 2026. Publication scheduled.', URL)


def test_cache_reuses_verified_report_and_preserves_failed_refresh(tmp_path):
    config = SimpleNamespace(database_path=str(tmp_path / 'stock.db'))
    bundle = parse_li(TEXT, URL)
    with patch('data_provider.official_financial_adapter.get_config', return_value=config), patch(
        'data_provider.official_financial_adapter._fetch_li', return_value=bundle
    ) as fetch, patch('data_provider.official_financial_adapter.time.time', return_value=100000):
        reader = OfficialFinancialAdapter()
        assert reader.get_fundamental_bundle('HK02015')['earnings']
        assert reader.get_fundamental_bundle('02015.HK')['earnings']
        assert fetch.call_count == 1
    with patch('data_provider.official_financial_adapter.get_config', return_value=config), patch(
        'data_provider.official_financial_adapter._fetch_li', side_effect=RuntimeError('offline')
    ) as fetch, patch('data_provider.official_financial_adapter.time.time', return_value=200000):
        result = reader.get_fundamental_bundle('02015.HK')
        assert result['cache_refresh_failed']
        assert result['earnings']['financial_report']['report_date'] == '2026-09-30'
        assert reader.get_fundamental_bundle('02015.HK')['cache_refresh_failed']
        assert fetch.call_count == 1


def test_vanke_quarter_ytd_and_cashflow_never_mix():
    from datetime import date
    from data_provider.official_financial_adapter import parse_vanke
    text = '''万科 000002 单位：元 本报告期 年初至报告期末
营业收入 34,829,889,903.13 -37.88% 104,998,998,452.20 -34.94%
归属于上市公司股东的净利润 (8,992,659,534.97) 44.04% (23,943,928,057.47) 14.53%
经营活动的现金流量净额 (2,222,350,971.84) 62.26%
基本每股收益 (0.7537) 44.04%
合并资产负债表 单位：元
货币资金 52,446,036,708.82 67,240,949,734.90'''
    report = parse_vanke(text, date(2026, 9, 30), URL, 'Q3')
    assert report['revenue'] == 34829889903.13
    assert report['net_profit_parent'] == -8992659534.97
    assert 'operating_cash_flow' not in report
    assert report['year_to_date']['operating_cash_flow'] == -2222350971.84
    assert report['balance_sheet']['cash'] == 52446036708.82
    with pytest.raises(ValueError):
        parse_vanke(text.replace('单位：元', '单位：万元'), date(2026, 9, 30), URL, 'Q3')
