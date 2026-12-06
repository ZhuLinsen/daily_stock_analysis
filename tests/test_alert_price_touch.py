# -*- coding: utf-8 -*-
"""Unit tests for the price_cross intraday-touch evaluation helper."""

from __future__ import annotations

import unittest
from datetime import date, datetime

from src.services.alert_price_touch import IntradayTouch, evaluate_intraday_touch

TODAY = date(2026, 11, 24)


def _touch(**overrides):
    kwargs = dict(
        direction="above",
        threshold=7.1,
        current_price=7.06,
        high=7.14,
        low=6.91,
        today=TODAY,
    )
    kwargs.update(overrides)
    return evaluate_intraday_touch(**kwargs)


class EvaluateIntradayTouchTestCase(unittest.TestCase):
    def test_above_touches_on_intraday_high(self) -> None:
        touch = _touch()

        self.assertEqual(touch, IntradayTouch(side="high", price=7.14, session_date=TODAY))

    def test_below_touches_on_intraday_low(self) -> None:
        touch = _touch(direction="below", threshold=22.8, current_price=23.1, high=23.4, low=22.75)

        self.assertEqual(touch, IntradayTouch(side="low", price=22.75, session_date=TODAY))
        # 同一天的触及共用一条触发记录：交易日零点作为去重时间戳
        self.assertEqual(touch.trigger_data_timestamp, datetime(2026, 11, 24))

    def test_boundary_is_inclusive_like_level_trigger(self) -> None:
        self.assertEqual(_touch(high=7.1).side, "high")
        low_touch = _touch(direction="below", threshold=22.8, current_price=23.1, low=22.8)
        self.assertEqual(low_touch.side, "low")

    def test_no_touch_when_extreme_stays_on_the_safe_side(self) -> None:
        self.assertIsNone(_touch(high=7.09))
        self.assertIsNone(_touch(direction="below", threshold=22.8, current_price=23.1, low=22.81))

    def test_missing_or_zero_extreme_is_ignored(self) -> None:
        self.assertIsNone(_touch(high=None))
        self.assertIsNone(_touch(high=0))
        self.assertIsNone(_touch(high="n/a"))
        self.assertIsNone(_touch(direction="below", threshold=1, current_price=2, low=None))

    def test_extreme_inconsistent_with_current_price_is_ignored(self) -> None:
        # 最高价低于现价 / 最低价高于现价：不是同一时刻的数据，不判，避免误报
        self.assertIsNone(_touch(threshold=7.0, high=7.05))
        self.assertIsNone(_touch(direction="below", threshold=2.5, current_price=2.0, low=2.1))

    def test_numeric_strings_are_accepted(self) -> None:
        self.assertEqual(_touch(high="7.14").price, 7.14)

    def test_previous_session_snapshot_is_ignored(self) -> None:
        self.assertIsNone(_touch(provider_timestamp="2026-11-23T15:00:00"))
        self.assertIsNone(_touch(provider_timestamp=datetime(2026, 11, 23, 15, 0)))

    def test_same_day_or_unknown_provider_date_is_accepted(self) -> None:
        self.assertEqual(_touch(provider_timestamp="2026-11-24T10:10:00").side, "high")
        self.assertEqual(_touch(provider_timestamp="not-a-timestamp").side, "high")
        self.assertEqual(_touch(provider_timestamp=None).side, "high")

    def test_unknown_direction_is_ignored(self) -> None:
        self.assertIsNone(_touch(direction="sideways"))


if __name__ == "__main__":
    unittest.main()
