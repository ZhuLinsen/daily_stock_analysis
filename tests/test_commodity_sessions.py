# -*- coding: utf-8 -*-
"""Offline unit tests for commodity exchange sessions, DST, holidays, and night-session attribution (Issue #2823)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from data_provider.commodity_sessions import (
    DEFAULT_PUBLICATION_BUFFER,
    CommoditySession,
    attribute_domestic_futures_trade_date,
    resolve_exchange_sessions,
    resolve_visible_sessions,
    session_close_utc,
)


class _StubCalendar:
    def __init__(self, dates: list[date]) -> None:
        self._dates = dates

    def sessions_in_range(self, start_date: date, end_date: date):
        return [
            SimpleNamespace(date=lambda d=d: d)
            for d in self._dates
            if start_date <= d <= end_date
        ]


class TestCmeSessionCloseAndDst:
    def test_comex_summer_cdt_close_is_21_00_utc(self) -> None:
        # October 2026 is CDT (UTC-5): 16:00 America/Chicago == 21:00 UTC.
        close_dt = session_close_utc("COMEX", date(2026, 10, 22))
        assert close_dt == datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc)

    def test_nymex_winter_cst_close_is_22_00_utc(self) -> None:
        # December 2026 is CST (UTC-6): 16:00 America/Chicago == 22:00 UTC.
        close_dt = session_close_utc("NYMEX", date(2026, 12, 10))
        assert close_dt == datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)

    def test_visibility_enforces_30min_post_close_buffer_and_ashare_cutoff(self) -> None:
        cal = _StubCalendar([date(2026, 10, 20), date(2026, 10, 21), date(2026, 10, 22)])

        # A-share close 2026-10-22 15:30 Asia/Shanghai == 07:30 UTC: Oct 22 COMEX has not closed.
        cn_post_close = datetime(2026, 10, 22, 15, 30, tzinfo=timezone(timedelta(hours=8)))
        visible, known = resolve_visible_sessions(
            "COMEX",
            trade_date=date(2026, 10, 22),
            cutoff_at=cn_post_close,
            calendar_loader=lambda _code: cal,
        )
        assert known is True
        assert visible is not None
        assert [s.trade_date for s in visible] == [date(2026, 10, 20), date(2026, 10, 21)]

        # 21:29 UTC (29 minutes after 21:00 UTC close): still inside 30-min conservative buffer.
        visible_29, _ = resolve_visible_sessions(
            "COMEX",
            trade_date=date(2026, 10, 22),
            cutoff_at=datetime(2026, 10, 22, 21, 29, tzinfo=timezone.utc),
            calendar_loader=lambda _code: cal,
        )
        assert visible_29 is not None
        assert [s.trade_date for s in visible_29] == [date(2026, 10, 20), date(2026, 10, 21)]

        # 21:30 UTC: Oct 22 becomes eligible.
        visible_30, _ = resolve_visible_sessions(
            "COMEX",
            trade_date=date(2026, 10, 22),
            cutoff_at=datetime(2026, 10, 22, 21, 30, tzinfo=timezone.utc),
            calendar_loader=lambda _code: cal,
        )
        assert visible_30 is not None
        assert [s.trade_date for s in visible_30] == [
            date(2026, 10, 20),
            date(2026, 10, 21),
            date(2026, 10, 22),
        ]

    def test_early_close_and_holiday_exclusion(self) -> None:
        # Nov 26 Thanksgiving closed; explicit confirmed Nov 27 early close at 13:45 CST (19:45 UTC).
        cal = _StubCalendar([date(2026, 11, 25), date(2026, 11, 27)])
        sessions, known = resolve_exchange_sessions(
            "COMEX",
            start_date=date(2026, 11, 25),
            end_date=date(2026, 11, 27),
            early_closes={date(2026, 11, 27): time(13, 45)},
            calendar_loader=lambda _code: cal,
        )
        assert known is True
        assert sessions is not None
        assert [s.trade_date for s in sessions] == [date(2026, 11, 25), date(2026, 11, 27)]
        assert sessions[-1].close_at == datetime(2026, 11, 27, 19, 45, tzinfo=timezone.utc)
        assert sessions[-1].eligible_at == datetime(2026, 11, 27, 20, 15, tzinfo=timezone.utc)

        # Without explicit early_closes override, even a calendar exposing equity early_closes
        # conservatively uses regular 16:00 CST close (22:00 UTC, eligible 22:30 UTC).
        cal.early_closes = [SimpleNamespace(date=lambda: date(2026, 11, 27))]
        conservative_sessions, conservative_known = resolve_exchange_sessions(
            "COMEX",
            start_date=date(2026, 11, 25),
            end_date=date(2026, 11, 27),
            calendar_loader=lambda _code: cal,
        )
        assert conservative_known is True
        assert conservative_sessions is not None
        assert conservative_sessions[-1].close_at == datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc)
        assert conservative_sessions[-1].eligible_at == datetime(2026, 11, 27, 22, 30, tzinfo=timezone.utc)

    def test_calendar_unavailable_returns_unknown_without_inventing_weekdays(self) -> None:
        visible, known = resolve_visible_sessions(
            "COMEX",
            trade_date=date(2026, 10, 22),
            cutoff_at=datetime(2026, 10, 22, 22, 0, tzinfo=timezone.utc),
            calendar_loader=lambda _code: None,
        )
        assert known is False
        assert visible is None

    def test_naive_cutoff_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            resolve_visible_sessions(
                "COMEX",
                trade_date=date(2026, 10, 22),
                cutoff_at=datetime(2026, 10, 22, 22, 0),
                schedule_override=[
                    CommoditySession(
                        trade_date=date(2026, 10, 22),
                        close_at=datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc),
                        eligible_at=datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc) + DEFAULT_PUBLICATION_BUFFER,
                    )
                ],
            )


class TestDomesticShfeNightSessionAttribution:
    """Offline coverage for SHFE/INE night-session attribution (Issue #2823)."""

    CST = timezone(timedelta(hours=8))

    def test_day_session_belongs_to_same_trading_day(self) -> None:
        trading_days = [date(2026, 10, 19), date(2026, 10, 20)]
        ts = datetime(2026, 10, 19, 14, 30, tzinfo=self.CST)
        assert attribute_domestic_futures_trade_date(ts, trading_dates=trading_days) == date(2026, 10, 19)

    def test_friday_night_and_saturday_post_midnight_belong_to_monday(self) -> None:
        # Fri 2026-10-16 night session + Sat 01:15 continuation both belong to Mon 2026-10-19.
        trading_days = [date(2026, 10, 16), date(2026, 10, 19), date(2026, 10, 20)]
        fri_night = datetime(2026, 10, 16, 22, 15, tzinfo=self.CST)
        sat_early = datetime(2026, 10, 17, 1, 15, tzinfo=self.CST)
        assert attribute_domestic_futures_trade_date(fri_night, trading_dates=trading_days) == date(2026, 10, 19)
        assert attribute_domestic_futures_trade_date(sat_early, trading_dates=trading_days) == date(2026, 10, 19)

    def test_night_session_skips_holiday_and_respects_pre_holiday_cancellation(self) -> None:
        # Wed 2026-09-30 is pre-National Day evening (night session cancelled); next trading day is 2026-10-08.
        trading_days = [date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 8)]
        # Regular Tue night belongs to Wed.
        tue_night = datetime(2026, 9, 29, 21, 30, tzinfo=self.CST)
        assert attribute_domestic_futures_trade_date(tue_night, trading_dates=trading_days) == date(2026, 9, 30)

        # Cancelled pre-holiday evening (Sep 30 21:30 & Oct 1 01:00) must return None (no invented bar).
        pre_holiday_night = datetime(2026, 9, 30, 21, 30, tzinfo=self.CST)
        holiday_early = datetime(2026, 10, 1, 1, 0, tzinfo=self.CST)
        assert (
            attribute_domestic_futures_trade_date(
                pre_holiday_night,
                trading_dates=trading_days,
                cancelled_night_session_dates=[date(2026, 9, 30)],
            )
            is None
        )
        assert (
            attribute_domestic_futures_trade_date(
                holiday_early,
                trading_dates=trading_days,
                cancelled_night_session_dates=[date(2026, 9, 30)],
            )
            is None
        )

    def test_naive_domestic_timestamp_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            attribute_domestic_futures_trade_date(
                datetime(2026, 10, 19, 22, 0),
                trading_dates=[date(2026, 10, 19), date(2026, 10, 20)],
            )

    def test_recess_lunch_and_same_evening_23_00_night_close_boundaries(self) -> None:
        trading_days = [date(2026, 10, 19), date(2026, 10, 20)]
        # Morning recess (10:15-10:30) and lunch (11:30-13:30) are non-trading intervals.
        assert attribute_domestic_futures_trade_date(
            datetime(2026, 10, 19, 10, 20, tzinfo=self.CST),
            trading_dates=trading_days,
        ) is None
        assert attribute_domestic_futures_trade_date(
            datetime(2026, 10, 19, 12, 0, tzinfo=self.CST),
            trading_dates=trading_days,
        ) is None
        # Same-evening 23:00 night-session products (e.g. rebar/rubber) accept 22:30
        # but reject 23:30 and post-midnight 00:30!
        assert (
            attribute_domestic_futures_trade_date(
                datetime(2026, 10, 19, 22, 30, tzinfo=self.CST),
                trading_dates=trading_days,
                night_close_local=time(23, 0),
            )
            == date(2026, 10, 20)
        )
        assert (
            attribute_domestic_futures_trade_date(
                datetime(2026, 10, 19, 23, 30, tzinfo=self.CST),
                trading_dates=trading_days,
                night_close_local=time(23, 0),
            )
            is None
        )
        assert (
            attribute_domestic_futures_trade_date(
                datetime(2026, 10, 20, 0, 30, tzinfo=self.CST),
                trading_dates=trading_days,
                night_close_local=time(23, 0),
            )
            is None
        )


class TestRealExchangeCalendarAndCrossMarketHolidays:
    @pytest.mark.parametrize("exchange", ["COMEX", "NYMEX"])
    def test_real_xnys_calendar_excludes_thanksgiving_and_uses_conservative_close_on_black_friday(
        self,
        exchange: str,
    ) -> None:
        """OR-COR-e7b6a9d3: do not inherit XNYS equity early close (12:45 CT) for COMEX/NYMEX.

        On 2026-11-27 (day after US Thanksgiving), CME metals & energy close at 13:45 CT
        (19:45 UTC), NOT 12:45 CT (18:45 UTC). Without an explicit exchange-specific
        early-close override, resolve_exchange_sessions conservatively applies regular
        16:00 CT (22:00 UTC) + 30 min buffer (22:30 UTC) so 19:15-20:15 UTC cutoffs
        never prematurely expose same-day bars.
        """
        pytest.importorskip("exchange_calendars")
        sessions, known = resolve_exchange_sessions(
            exchange,
            start_date=date(2026, 11, 25),
            end_date=date(2026, 11, 27),
        )
        assert known is True
        assert sessions is not None
        # Thanksgiving 2026-11-26 has no COMEX/NYMEX settlement; Black Friday uses conservative 16:00 CST (22:00 UTC).
        assert [s.trade_date for s in sessions] == [date(2026, 11, 25), date(2026, 11, 27)]
        assert sessions[0].close_at == datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)
        assert sessions[1].close_at == datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc)
        assert sessions[1].eligible_at == datetime(2026, 11, 27, 22, 30, tzinfo=timezone.utc)

        # Every cutoff in 19:15..20:15 UTC (and up to 22:29 UTC) MUST treat 2026-11-27 as ineligible.
        for cutoff in (
            datetime(2026, 11, 27, 19, 15, tzinfo=timezone.utc),
            datetime(2026, 11, 27, 19, 20, tzinfo=timezone.utc),
            datetime(2026, 11, 27, 19, 45, tzinfo=timezone.utc),
            datetime(2026, 11, 27, 20, 15, tzinfo=timezone.utc),
            datetime(2026, 11, 27, 22, 29, tzinfo=timezone.utc),
        ):
            visible, vis_known = resolve_visible_sessions(exchange, cutoff_at=cutoff)
            assert vis_known is True
            assert visible is not None
            assert visible[-1].trade_date == date(2026, 11, 25)
            assert date(2026, 11, 27) not in [s.trade_date for s in visible]

        # Post-close + 30 min publication buffer (22:30 UTC) makes 2026-11-27 eligible.
        visible_after, vis_after_known = resolve_visible_sessions(
            exchange,
            cutoff_at=datetime(2026, 11, 27, 22, 30, tzinfo=timezone.utc),
        )
        assert vis_after_known is True
        assert visible_after is not None
        assert visible_after[-1].trade_date == date(2026, 11, 27)

    @pytest.mark.parametrize(
        ("target_date", "expected_close_utc", "expected_eligible_utc"),
        [
            # 2025-07-03 (CDT, UTC-5): XNYS early close, CME metals/energy regular 16:00 CDT -> 21:00 UTC.
            (
                date(2025, 7, 3),
                datetime(2025, 7, 3, 21, 0, tzinfo=timezone.utc),
                datetime(2025, 7, 3, 21, 30, tzinfo=timezone.utc),
            ),
            # 2026-12-24 (CST, UTC-6): XNYS early close, conservatively 16:00 CST -> 22:00 UTC unless overridden.
            (
                date(2026, 12, 24),
                datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 24, 22, 30, tzinfo=timezone.utc),
            ),
        ],
    )
    def test_real_xnys_other_early_close_days_use_conservative_regular_close(
        self,
        target_date: date,
        expected_close_utc: datetime,
        expected_eligible_utc: datetime,
    ) -> None:
        pytest.importorskip("exchange_calendars")
        sessions, known = resolve_exchange_sessions(
            "COMEX",
            start_date=target_date,
            end_date=target_date,
        )
        assert known is True
        assert sessions is not None
        assert len(sessions) == 1
        assert sessions[0].close_at == expected_close_utc
        assert sessions[0].eligible_at == expected_eligible_utc

    @pytest.mark.parametrize("exchange", ["COMEX", "NYMEX"])
    def test_real_calendar_includes_settlement_on_nyse_national_day_of_mourning(self, exchange: str) -> None:
        pytest.importorskip("exchange_calendars")
        # 2025-01-09: NYSE closed for President Carter National Day of Mourning, while
        # COMEX/NYMEX metals & energy traded full regular sessions and published settlements.
        sessions, known = resolve_exchange_sessions(
            exchange,
            start_date=date(2025, 1, 8),
            end_date=date(2025, 1, 10),
        )
        assert known is True
        assert sessions is not None
        assert [s.trade_date for s in sessions] == [
            date(2025, 1, 8),
            date(2025, 1, 9),
            date(2025, 1, 10),
        ]
        # 16:00 America/Chicago (CST, UTC-6) == 22:00 UTC.
        assert sessions[1].close_at == datetime(2025, 1, 9, 22, 0, tzinfo=timezone.utc)
        assert sessions[1].eligible_at == datetime(2025, 1, 9, 22, 30, tzinfo=timezone.utc)

    def test_visible_sessions_decoupled_from_domestic_equity_holiday(self) -> None:
        # During Chinese Golden Week (2026-10-07 15:30 CST == 07:30 UTC), A-share trade_date is 2026-09-30,
        # yet COMEX traded Oct 1..6 and completed Oct 6 at 21:00 UTC!
        cal = _StubCalendar([
            date(2026, 9, 30),
            date(2026, 10, 1),
            date(2026, 10, 2),
            date(2026, 10, 5),
            date(2026, 10, 6),
            date(2026, 10, 7),
        ])
        golden_week_cutoff = datetime(2026, 10, 7, 15, 30, tzinfo=timezone(timedelta(hours=8)))
        visible, known = resolve_visible_sessions(
            "COMEX",
            cutoff_at=golden_week_cutoff,
            calendar_loader=lambda _code: cal,
        )
        assert known is True
        assert visible is not None
        assert visible[-1].trade_date == date(2026, 10, 6)
        assert date(2026, 10, 7) not in [s.trade_date for s in visible]
