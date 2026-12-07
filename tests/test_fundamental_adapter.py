# -*- coding: utf-8 -*-
"""
Tests for fundamental adapter helpers.
"""

import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from data_provider.fundamental_adapter import (
    AkshareFundamentalAdapter,
    _build_dividend_payload,
    _cn_market_today,
    _extract_latest_row,
    _parse_dividend_plan_to_per_share,
)


class TestFundamentalAdapter(unittest.TestCase):
    def test_parse_dividend_plan_to_per_share_supports_cn_patterns(self) -> None:
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("10派3元(含税)"), 0.3, places=6)
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("每10股派发2.5元"), 0.25, places=6)
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("每股派0.8元"), 0.8, places=6)
        self.assertIsNone(_parse_dividend_plan_to_per_share("仅送股，不现金分红"))

    def test_extract_latest_row_returns_none_when_code_mismatch(self) -> None:
        df = pd.DataFrame(
            {
                "股票代码": ["600000", "000001"],
                "值": [1, 2],
            }
        )
        row = _extract_latest_row(df, "600519")
        self.assertIsNone(row)

    def test_extract_latest_row_fallback_when_no_code_column(self) -> None:
        df = pd.DataFrame({"值": [1, 2]})
        row = _extract_latest_row(df, "600519")
        self.assertIsNotNone(row)
        self.assertEqual(row["值"], 1)

    def test_dragon_tiger_no_match_with_code_column_is_ok(self) -> None:
        adapter = AkshareFundamentalAdapter()
        df = pd.DataFrame(
            {
                "股票代码": ["600000"],
                "日期": ["2026-01-01"],
            }
        )
        with patch.object(adapter, "_call_df_candidates", return_value=(df, "stock_lhb_stock_statistic_em", [])):
            result = adapter.get_dragon_tiger_flag("600519")
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["is_on_list"])
        self.assertEqual(result["recent_count"], 0)

    def test_dragon_tiger_match_is_ok(self) -> None:
        adapter = AkshareFundamentalAdapter()
        today = pd.Timestamp.now().strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["600519"],
                "日期": [today],
            }
        )
        with patch.object(adapter, "_call_df_candidates", return_value=(df, "stock_lhb_stock_statistic_em", [])):
            result = adapter.get_dragon_tiger_flag("600519")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["is_on_list"])
        self.assertGreaterEqual(result["recent_count"], 1)

    def test_fundamental_bundle_includes_financial_report_and_dividend_payload(self) -> None:
        adapter = AkshareFundamentalAdapter()
        today = _cn_market_today()
        within_ttm = (today - timedelta(days=30)).isoformat()
        future_day = (today + timedelta(days=10)).isoformat()
        old_day = (today - timedelta(days=500)).isoformat()
        fin_df = pd.DataFrame(
            {
                "股票代码": ["600519"],
                "报告期": [within_ttm],
                "营业总收入": [1000.0],
                "归母净利润": [300.0],
                "经营活动产生的现金流量净额": [500.0],
                "净资产收益率": [18.2],
                "营业收入同比": [12.0],
                "净利润同比": [9.5],
            }
        )
        forecast_df = pd.DataFrame({"股票代码": ["600519"], "业绩变动": ["预增"]})
        quick_df = pd.DataFrame({"股票代码": ["600519"], "净利润-净利润": [300.0]})
        dividend_df = pd.DataFrame(
            {
                "股票代码": ["600519", "600519", "600519", "600519"],
                "除息日": [within_ttm, within_ttm, future_day, old_day],
                "分配方案": ["10派3元(含税)", "10派3元(含税)", "10派5元", "10派1元"],
            }
        )

        with patch.object(
            adapter,
            "_call_df_candidates",
            side_effect=[
                (fin_df, "stock_financial_abstract", []),
                (forecast_df, "stock_yjyg_em", []),
                (quick_df, "stock_yjkb_em", []),
                (dividend_df, "stock_fhps_detail_em", []),
                (None, None, []),
                (None, None, []),
            ],
        ):
            result = adapter.get_fundamental_bundle("600519")

        financial_report = result["earnings"].get("financial_report", {})
        self.assertEqual(financial_report.get("report_date"), within_ttm)
        self.assertEqual(financial_report.get("revenue"), 1000.0)
        self.assertEqual(financial_report.get("net_profit_parent"), 300.0)
        self.assertEqual(financial_report.get("operating_cash_flow"), 500.0)
        self.assertEqual(financial_report.get("roe"), 18.2)

        dividend_payload = result["earnings"].get("dividend", {})
        events = dividend_payload.get("events", [])
        self.assertEqual(len(events), 2)  # duplicate deduped; future day isolated from historical events
        self.assertEqual(dividend_payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(dividend_payload.get("ttm_cash_dividend_per_share"), 0.3, places=6)
        upcoming = dividend_payload.get("upcoming_events", [])
        self.assertEqual(len(upcoming), 1)
        self.assertEqual(upcoming[0].get("ex_dividend_date"), future_day)
        self.assertAlmostEqual(upcoming[0].get("cash_dividend_per_share"), 0.5, places=6)
        self.assertEqual(dividend_payload.get("next_ex_dividend_date"), future_day)
        self.assertEqual(dividend_payload.get("days_until_ex_dividend"), 10)
        self.assertAlmostEqual(dividend_payload.get("next_cash_dividend_per_share"), 0.5, places=6)

    def test_build_dividend_payload_returns_empty_when_code_not_matched(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["000001"],
                "除息日": [now],
                "分配方案": ["10派3元(含税)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519")
        self.assertEqual(payload, {})

    def test_build_dividend_payload_skips_after_tax_plan(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d")
        df = pd.DataFrame(
            {
                "股票代码": ["600519"],
                "除息日": [now],
                "分配方案": ["10派3元(税后)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519")
        self.assertEqual(payload, {})

    def test_build_dividend_payload_ttm_window_boundary(self) -> None:
        today = _cn_market_today()
        day_365 = (today - timedelta(days=365)).isoformat()
        day_366 = (today - timedelta(days=366)).isoformat()
        df = pd.DataFrame(
            {
                "股票代码": ["600519", "600519"],
                "除息日": [day_365, day_366],
                "分配方案": ["10派3元(含税)", "10派5元(含税)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519")
        self.assertEqual(payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(payload.get("ttm_cash_dividend_per_share"), 0.3, places=6)

    def test_build_dividend_payload_preserves_future_only_ex_dividend_without_ttm_leakage(self) -> None:
        ref_date = datetime(2026, 12, 6).date()
        tomorrow = (ref_date + timedelta(days=1)).isoformat()
        next_month = (ref_date + timedelta(days=20)).isoformat()
        df = pd.DataFrame(
            {
                "股票代码": ["600519", "600519", "600519", "600519"],
                "除权除息日": [next_month, tomorrow, tomorrow, tomorrow],
                "股权登记日": [
                    (ref_date + timedelta(days=19)).isoformat(),
                    ref_date.isoformat(),
                    ref_date.isoformat(),
                    ref_date.isoformat(),
                ],
                "分配方案": ["10派8元(含税)", "10派15元(含税)", "10派15元(含税)", "10派9元(税后)"],
            }
        )

        payload = _build_dividend_payload(df, stock_code="600519", reference_date=ref_date)
        self.assertEqual(payload.get("events"), [])
        self.assertEqual(payload.get("ttm_event_count"), 0)
        self.assertIsNone(payload.get("ttm_cash_dividend_per_share"))
        upcoming = payload.get("upcoming_events", [])
        self.assertEqual([item["ex_dividend_date"] for item in upcoming], [tomorrow, next_month])
        self.assertEqual(payload.get("next_ex_dividend_date"), tomorrow)
        self.assertEqual(payload.get("days_until_ex_dividend"), 1)
        self.assertAlmostEqual(payload.get("next_cash_dividend_per_share"), 1.5, places=6)

    def test_parse_dividend_plan_supports_compound_bonus_and_cash_text(self) -> None:
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("10送2转3派2.5元(含税)"), 0.25, places=6)
        self.assertAlmostEqual(
            _parse_dividend_plan_to_per_share("每10股送3股转增2股派发现金红利5.0元(含税)"),
            0.5,
            places=6,
        )
        self.assertAlmostEqual(_parse_dividend_plan_to_per_share("10派3.5(含税)"), 0.35, places=6)
        self.assertIsNone(_parse_dividend_plan_to_per_share("10送5转3"))

    def test_real_eastmoney_sina_and_cninfo_dividend_schemas_parse_upcoming_ex_dividend(self) -> None:
        ref_date = date(2026, 12, 6)
        tomorrow = date(2026, 12, 7)
        past = date(2026, 9, 1)

        # 1) Real Eastmoney stock_fhps_detail_em columns (AkShare 1.18.64 / 1.19.5)
        em_df = pd.DataFrame(
            {
                "报告期": [date(2026, 6, 30), date(2026, 9, 30), date(2026, 9, 30)],
                "业绩披露日期": [date(2026, 8, 20), date(2026, 10, 28), date(2026, 10, 28)],
                "送转股份-送转总比例": [0.0, 0.0, 0.0],
                "送转股份-送股比例": [0.0, 0.0, 0.0],
                "送转股份-转股比例": [0.0, 0.0, 0.0],
                "现金分红-现金分红比例": [10.0, 30.0, 50.0],
                "现金分红-现金分红比例描述": ["10派10元(含税)", "10派30元(含税)", "10派50元(含税)"],
                "现金分红-股息率": [0.01, 0.03, 0.05],
                "每股收益": [5.0, 6.0, 6.0],
                "每股净资产": [20.0, 22.0, 22.0],
                "每股公积金": [1.0, 1.0, 1.0],
                "每股未分配利润": [10.0, 12.0, 12.0],
                "净利润同比增长": [12.0, 15.0, 15.0],
                "总股本": [1e9, 1e9, 1e9],
                "预案公告日": [date(2026, 8, 20), date(2026, 11, 1), date(2026, 11, 2)],
                "股权登记日": [date(2026, 8, 31), ref_date, ref_date],
                "除权除息日": [past, tomorrow, tomorrow],
                "方案进度": ["实施分配", "实施分配", "未通过"],
                "最新公告日期": [date(2026, 8, 25), date(2026, 12, 1), date(2026, 12, 2)],
            }
        )
        em_payload = _build_dividend_payload(em_df, stock_code="600519", reference_date=ref_date)
        self.assertEqual(em_payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(em_payload.get("ttm_cash_dividend_per_share"), 1.0, places=6)
        self.assertEqual(em_payload.get("next_ex_dividend_date"), "2026-12-07")
        self.assertEqual(em_payload.get("days_until_ex_dividend"), 1)
        self.assertAlmostEqual(em_payload.get("next_cash_dividend_per_share"), 3.0, places=6)
        self.assertEqual(len(em_payload.get("upcoming_events", [])), 1)  # cancelled row excluded

        # 2) Real Sina stock_history_dividend_detail columns (indicator="分红")
        sina_df = pd.DataFrame(
            {
                "公告日期": [date(2026, 8, 25), date(2026, 12, 1)],
                "送股": [0.0, 0.0],
                "转增": [0.0, 0.0],
                "派息": [10.0, 30.0],
                "进度": ["实施", "实施"],
                "除权除息日": [past, tomorrow],
                "股权登记日": [date(2026, 8, 31), ref_date],
                "红股上市日": [pd.NaT, pd.NaT],
            }
        )
        sina_payload = _build_dividend_payload(sina_df, stock_code="600519", reference_date=ref_date)
        self.assertEqual(sina_payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(sina_payload.get("ttm_cash_dividend_per_share"), 1.0, places=6)
        self.assertEqual(sina_payload.get("next_ex_dividend_date"), "2026-12-07")
        self.assertEqual(sina_payload.get("days_until_ex_dividend"), 1)
        self.assertAlmostEqual(sina_payload.get("next_cash_dividend_per_share"), 3.0, places=6)

        # 3) Real CNINFO stock_dividend_cninfo columns ("实施方案公告日期" appears BEFORE "实施方案分红说明")
        cninfo_df = pd.DataFrame(
            {
                "实施方案公告日期": [date(2026, 8, 25), date(2026, 12, 1)],
                "分红类型": ["中期分红", "特别分红"],
                "送股比例": [0.0, 0.0],
                "转增比例": [0.0, 2.0],
                "派息比例": [float("nan"), float("nan")],
                "股权登记日": [date(2026, 8, 31), ref_date],
                "除权日": [past, tomorrow],
                "派息日": [past, tomorrow],
                "股份到账日": [None, None],
                "实施方案分红说明": ["10派10元(含税)", "10转2派30元(含税)"],
                "报告时间": ["2026年中报", "2026年三季报"],
            }
        )
        cninfo_payload = _build_dividend_payload(cninfo_df, stock_code="600519", reference_date=ref_date)
        self.assertEqual(cninfo_payload.get("ttm_event_count"), 1)
        self.assertAlmostEqual(cninfo_payload.get("ttm_cash_dividend_per_share"), 1.0, places=6)
        self.assertEqual(cninfo_payload.get("next_ex_dividend_date"), "2026-12-07")
        self.assertEqual(cninfo_payload.get("days_until_ex_dividend"), 1)
        self.assertAlmostEqual(cninfo_payload.get("next_cash_dividend_per_share"), 3.0, places=6)

    def test_dividend_candidate_falls_back_when_primary_table_is_nonempty_but_unparseable(self) -> None:
        ref_date = date(2026, 12, 6)
        tomorrow = date(2026, 12, 7)

        # Primary Eastmoney table is non-empty (only bonus shares, no cash dividend)
        unparseable_em_df = pd.DataFrame(
            {
                "报告期": [date(2026, 9, 30)],
                "现金分红-现金分红比例": [float("nan")],
                "现金分红-现金分红比例描述": ["10转5股"],
                "除权除息日": [tomorrow],
                "方案进度": ["实施分配"],
            }
        )
        # Secondary Sina table carries the valid upcoming cash dividend
        sina_df = pd.DataFrame(
            {
                "公告日期": [date(2026, 12, 1)],
                "送股": [0.0],
                "转增": [0.0],
                "派息": [25.0],
                "进度": ["实施"],
                "除权除息日": [tomorrow],
                "股权登记日": [ref_date],
                "红股上市日": [pd.NaT],
            }
        )
        fake_ak = SimpleNamespace(
            stock_fhps_detail_em=lambda symbol: unparseable_em_df,
            stock_history_dividend_detail=lambda symbol, indicator="分红", date="": sina_df,
            stock_dividend_cninfo=lambda symbol: pd.DataFrame(),
        )
        adapter = AkshareFundamentalAdapter()
        with patch.dict(sys.modules, {"akshare": fake_ak}):
            result = adapter.get_fundamental_bundle("600519", reference_date=ref_date)

        dividend = result["earnings"].get("dividend", {})
        self.assertEqual(dividend.get("next_ex_dividend_date"), "2026-12-07")
        self.assertEqual(dividend.get("days_until_ex_dividend"), 1)
        self.assertAlmostEqual(dividend.get("next_cash_dividend_per_share"), 2.5, places=6)
        self.assertIn("dividend:stock_history_dividend_detail", result["source_chain"])

    def test_dividend_uses_shanghai_market_date_when_host_clock_is_utc_previous_day(self) -> None:
        # 2026-12-06 23:30 UTC == 2026-12-07 07:30 Asia/Shanghai
        utc_instant = datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc)

        class _UtcHostDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    # Naive host local clock still on 2026-12-06
                    return utc_instant.replace(tzinfo=None)
                return utc_instant.astimezone(tz)

        em_df = pd.DataFrame(
            {
                "除权除息日": [date(2026, 9, 1), date(2026, 12, 7)],
                "现金分红-现金分红比例": [10.0, 30.0],
                "现金分红-现金分红比例描述": ["10派10元(含税)", "10派30元(含税)"],
                "方案进度": ["实施分配", "实施分配"],
            }
        )
        fake_ak = SimpleNamespace(stock_fhps_detail_em=lambda symbol: em_df)
        adapter = AkshareFundamentalAdapter()
        with patch("data_provider.fundamental_adapter.datetime", _UtcHostDatetime), \
                patch.dict(sys.modules, {"akshare": fake_ak}):
            result = adapter.get_fundamental_bundle("600519")

        dividend = result["earnings"].get("dividend", {})
        # Under Asia/Shanghai market date 2026-12-07, today's ex-dividend is historical, not T+1.
        self.assertEqual(dividend.get("as_of"), "2026-12-07")
        self.assertEqual(dividend.get("upcoming_events"), [])
        self.assertIsNone(dividend.get("next_ex_dividend_date"))
        self.assertIsNone(dividend.get("days_until_ex_dividend"))
        self.assertEqual(dividend.get("ttm_event_count"), 2)
        self.assertAlmostEqual(dividend.get("ttm_cash_dividend_per_share"), 4.0, places=6)


if __name__ == "__main__":
    unittest.main()
