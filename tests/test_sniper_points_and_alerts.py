# -*- coding: utf-8 -*-
"""Unit tests for sniper_points parser and ASX alert market close handling."""

from __future__ import annotations

from datetime import datetime, time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

from src.services.alert_indicators import _MARKET_CLOSE_TIMES, _drop_partial_today
from src.utils.sniper_points import parse_sniper_value


class SniperPointsAndAuAlertTestCase(unittest.TestCase):
    def test_parse_sniper_value_ignores_trailing_percentages_indicators_and_ratios(self) -> None:
        cases = [
            ("Stop-loss: $172.00, max 5% risk", 172.0),
            ("172.00元，最大回撤5%", 172.0),
            ("172.00元，风控提示：最大回撤5%", 172.0),
            ("AUD 40.00", 40.0),
            ("A$40.00, max 5% risk", 40.0),
            ("HK$380.50, stop 4%", 380.5),
            ("USD 172.00, R/R 1:2", 172.0),
            ("¥1,480.00, 乖离率<3%", 1480.0),
            ("Stop-loss: $172.00 if RSI14 < 30", 172.0),
            ("Stop-loss: $172.00, current price $180.00", 172.0),
            ("Stop-loss: 48 (Current price: A$ 50)", 48.0),
            ("Stop-loss: 48 (Current price: $ 50)", 48.0),
            ("止损位：48（现价：¥ 50）", 48.0),
            ("跌破前低（48元）", 48.0),
            ("止损位：跌破前低（48元），分2批退出", 48.0),
            ("止损位：跌破前低（48元），回调3后执行", 48.0),
            ("止损位：跌破前低（48），分2批退出", 48.0),
            ("Stop-loss: below prior low ($48.50), exit in 2 tranches", 48.5),
            ("172.00元（参考前低165元）", 172.0),
            ("172.00（当前价180.00元）", 172.0),
            ("Stop-loss: ($48)", 48.0),
            ("Pullback to MA20, 185.50", 185.5),
            ("Support near EMA20, 185.50 USD", 185.5),
            ("Near MA10, 380 HKD", 380.0),
            ("回踩MA20, 12.50元", 12.5),
            ("跌破MA20、12.50元", 12.5),
            ("回踩MA20 - 12.50元", 12.5),
            ("T+1, 25.50元", 25.5),
            ("T+1: 25.50", 25.5),
            ("MA20: 185.50", 185.5),
            ("MA5: 12.50", 12.5),
            ("MA5：12.50", 12.5),
            ("盈亏比 1:3", None),
            ("Risk/Reward 1:2.5", None),
            ("2:1", None),
            ("-2.5", None),
            ("max 5% risk", None),
            ("最大回撤5%", None),
            ("MA5 / MA10 / MA20 / MA60 / RSI14", None),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_sniper_value(raw), expected)

    def test_asx_market_close_time_drops_partial_intraday_bar_before_1611_sydney(self) -> None:
        self.assertEqual(_MARKET_CLOSE_TIMES.get("au"), time(16, 11))

        sydney_tz = ZoneInfo("Australia/Sydney")
        df = pd.DataFrame(
            [
                {"date": "2026-03-09", "open": 40.0, "high": 41.0, "low": 39.5, "close": 40.5},
                {"date": "2026-03-10", "open": 40.5, "high": 41.2, "low": 40.1, "close": 41.0},
            ]
        )

        with patch("src.services.alert_indicators._XCALS_AVAILABLE", False):
            before_close = datetime(2026, 3, 10, 16, 5, tzinfo=sydney_tz)
            dropped = _drop_partial_today(df, stock_code="BHP.AX", now=before_close)
            self.assertEqual(list(dropped["date"]), ["2026-03-09"])

            after_close = datetime(2026, 3, 10, 16, 12, tzinfo=sydney_tz)
            kept = _drop_partial_today(df, stock_code="BHP.AX", now=after_close)
            self.assertEqual(list(kept["date"]), ["2026-03-09", "2026-03-10"])

        # Calendar-enabled branch: when exchange_calendars is enabled, _drop_partial_today
        # delegates to get_effective_trading_date and still honors the ASX 16:11 close boundary.
        with patch("src.services.alert_indicators._XCALS_AVAILABLE", True):
            before_close = datetime(2026, 3, 10, 16, 10, tzinfo=sydney_tz)
            dropped = _drop_partial_today(df, stock_code="BHP.AX", now=before_close)
            self.assertEqual(list(dropped["date"]), ["2026-03-09"])

            at_close = datetime(2026, 3, 10, 16, 11, tzinfo=sydney_tz)
            kept = _drop_partial_today(df, stock_code="BHP.AX", now=at_close)
            self.assertEqual(list(kept["date"]), ["2026-03-09", "2026-03-10"])


if __name__ == "__main__":
    unittest.main()
