# -*- coding: utf-8 -*-
"""Fetcher mock matrix for CrossAssetFetcher (Issue #1910, PR #2428 r2).

No network: the yfinance seam (``CrossAssetFetcher._fetch_yf_series``) is
patched. Phase-1 provider scope is yfinance-only — global indices
(hk/us/jp/kr/tw + cn FTSE-A50 best-effort), VIX (volatility) and US 10Y
(rates); FX / commodities / crypto providers, the akshare CN index batch and
the portfolio FX cache channel are deferred to a later PR and their groups
stay empty (never fabricated).

Covered acceptance paths:
- T2 success — hk/us snapshots carry every group; every item has the
  mandatory ``source`` / ``as_of`` / ``stale`` / ``error`` quadruple;
- T3 missing — provider returns no data -> ``status="not_supported"``, no raise;
- T4 stale — ``as_of`` older than the threshold -> ``stale=True`` for that item
  only, siblings unaffected;
- T5 provider exception — provider raises -> ``error`` records the exception
  type, ``fetch_market_snapshot`` still returns the normal structure.
Retained review-fix regressions: ^TNX percent passthrough (OR-COR-7bbac105),
pandas index-label ``as_of`` coercion (OR-COR-ce1b6a21), call-stack-local
budget deadline (concurrent-fetch isolation).
"""

from __future__ import annotations

import itertools
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Dict, Optional, Tuple
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data_provider.commodity_sessions import CommoditySession, DEFAULT_PUBLICATION_BUFFER
from data_provider.cross_asset_fetcher import (
    SUPPORTED_MARKETS,
    CommodityBar,
    CrossAssetFetcher,
    _change_pct,
    evaluate_commodity_bars,
    get_commodity_specs,
    get_configured_symbol_table,
    resolve_dated_commodity_contract,
)
from src.schemas.cross_asset_context import CROSS_ASSET_GROUPS

TRADE_DATE = date(2026, 10, 22)
FRESH_AS_OF = TRADE_DATE
OLD_AS_OF = TRADE_DATE - timedelta(days=5)

# Crypto remains deferred; commodities (Copper/Gold/Silver/WTI) are populated in Issue #2823.
_PHASE1_EMPTY_GROUPS = ("crypto",)


@pytest.fixture(autouse=True)
def _stub_commodity_history_offline(monkeypatch):
    """Prevent legacy core-group tests from making live Yahoo commodity calls."""
    monkeypatch.setattr(
        CrossAssetFetcher,
        "_fetch_yf_commodity_history",
        staticmethod(lambda symbol, *, start, end, timeout=None: None),
    )


def _fake_yf_series(
    table: Dict[str, Optional[Tuple[date, float, float]]],
    default: Optional[Tuple[date, float, float]] = None,
):
    """Build a ``_fetch_yf_series`` stand-in driven by a symbol->series table.

    OR-COR-d20b0d9f: the seam now receives ``(symbol, trade_date)``; the
    table-driven stand-in ignores the target date (the REAL seam's
    target-date alignment is covered by ``TestTargetDateAlignment`` via the
    pandas stub).
    """

    def _fetch(
        symbol: str, trade_date: Optional[date] = None
    ) -> Optional[Tuple[date, float, float]]:
        if symbol in table:
            return table[symbol]
        return default

    return _fetch


def _patch_yf(table, default=None):
    """Patch the static yfinance seam for the duration of a test."""

    return patch.object(
        CrossAssetFetcher,
        "_fetch_yf_series",
        new=staticmethod(_fake_yf_series(table, default)),
    )


def _assert_quadruple(item) -> None:
    """Every item must carry the data-quality quadruple (issue #1910)."""

    payload = item.model_dump()
    for key in ("source", "as_of", "stale", "error"):
        assert key in payload
    if item.status == "ok":
        assert item.source, "ok item must record its source"
        assert item.as_of, "ok item must record its as_of"
        assert isinstance(item.stale, bool)
        assert item.error is None
    else:
        assert item.error, f"{item.status} item must explain itself via error"


class TestSuccessMarkets:
    """T2 — success: structure + quality quadruple on every item."""

    def test_cn_snapshot_via_yfinance_best_effort_a50(self):
        # Phase 1 has no akshare CN batch: cn indices are the best-effort
        # FTSE A50 yfinance row; rates/VIX come from the same channel.
        table = {
            "CHA50CFD": (FRESH_AS_OF, 13250.0, 13310.0),
            "^VIX": (FRESH_AS_OF, 16.5, 15.8),
            # OR-COR-7bbac105: Yahoo Close is ALREADY a percent quantity
            # (4.21 = 4.21%); it must pass through unscaled.
            "^TNX": (FRESH_AS_OF, 4.21, 4.15),
        }
        fetcher = CrossAssetFetcher()
        with _patch_yf(table):
            snapshot = fetcher.fetch_market_snapshot("cn", TRADE_DATE)

        assert set(snapshot.keys()) == set(CROSS_ASSET_GROUPS)
        assert snapshot["indices"]["CHA50CFD"].status == "ok"
        assert snapshot["indices"]["CHA50CFD"].value == pytest.approx(13250.0)
        for group in _PHASE1_EMPTY_GROUPS:
            assert snapshot[group] == {}
        # US 10Y (^TNX) passes through as the percent yield Yahoo already quotes
        assert snapshot["rates"]["US10Y"].status == "ok"
        assert snapshot["rates"]["US10Y"].value == pytest.approx(4.21, abs=0.001)
        _assert_quadruple(snapshot["rates"]["US10Y"])
        # VIX ok item carries the quadruple too
        assert snapshot["volatility"]["VIX"].status == "ok"
        assert snapshot["volatility"]["VIX"].stale is False
        _assert_quadruple(snapshot["volatility"]["VIX"])

    def test_hk_snapshot_via_yfinance(self):
        table = {
            "^HSI": (FRESH_AS_OF, 24000.0, 24300.0),
            "HSTECH.HK": (FRESH_AS_OF, 5300.0, 5250.0),
            "^HSCE": (FRESH_AS_OF, 8600.0, 8550.0),
            "^VIX": (FRESH_AS_OF, 17.0, 16.0),
        }
        fetcher = CrossAssetFetcher()
        with _patch_yf(table):
            snapshot = fetcher.fetch_market_snapshot("hk", TRADE_DATE)

        assert snapshot["indices"]["HSI"].status == "ok"
        assert snapshot["indices"]["HSI"].value == pytest.approx(24000.0)
        assert snapshot["indices"]["HSI"].change_pct == pytest.approx(-1.23, abs=0.01)
        assert snapshot["indices"]["HSTECH"].change_pct == pytest.approx(0.95, abs=0.01)
        for group in CROSS_ASSET_GROUPS:
            if group in _PHASE1_EMPTY_GROUPS:
                assert snapshot[group] == {}
                continue
            for item in snapshot[group].values():
                _assert_quadruple(item)

    def test_us_snapshot_via_yfinance(self):
        table = {
            "^GSPC": (FRESH_AS_OF, 5800.0, 5760.0),
            "^IXIC": (FRESH_AS_OF, 18500.0, 18400.0),
            "^DJI": (FRESH_AS_OF, 43200.0, 43300.0),
            "^VIX": (FRESH_AS_OF, 17.0, 16.0),
            "^TNX": (FRESH_AS_OF, 4.21, 4.15),
        }
        fetcher = CrossAssetFetcher()
        with _patch_yf(table):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        assert {key for key in snapshot["indices"]} == {"SPX", "IXIC", "DJI"}
        assert snapshot["indices"]["IXIC"].change_pct == pytest.approx(0.54, abs=0.01)
        for group in CROSS_ASSET_GROUPS:
            if group in _PHASE1_EMPTY_GROUPS:
                assert snapshot[group] == {}
                continue
            for item in snapshot[group].values():
                _assert_quadruple(item)


class TestMissingData:
    """T3 — provider returns nothing -> not_supported, never raises."""

    def test_empty_provider_yields_not_supported_without_raise(self):
        fetcher = CrossAssetFetcher()
        with _patch_yf({}):  # every yfinance symbol: no data
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        assert set(snapshot.keys()) == set(CROSS_ASSET_GROUPS)
        for item in snapshot["indices"].values():
            assert item.status == "not_supported"
            assert item.error == "no_data"
            _assert_quadruple(item)
        # deferred groups stay empty (never fabricated)
        for group in _PHASE1_EMPTY_GROUPS:
            assert snapshot[group] == {}
        assert snapshot["rates"]["US10Y"].status == "not_supported"

    def test_unknown_market_falls_back_to_cn_without_raise(self):
        fetcher = CrossAssetFetcher(timeout_seconds=2, stale_days=2)
        with _patch_yf({}):
            snapshot = fetcher.fetch_market_snapshot("mars", TRADE_DATE)

        assert set(snapshot.keys()) == set(CROSS_ASSET_GROUPS)


class TestStaleMarking:
    """T4 — stale threshold flags only the offending item."""

    def test_stale_item_marked_and_sibling_unaffected(self):
        table = {
            "^GSPC": (OLD_AS_OF, 5800.0, 5760.0),  # 5 natural days old -> stale
            "^IXIC": (FRESH_AS_OF, 18500.0, 18400.0),  # fresh sibling
        }
        fetcher = CrossAssetFetcher()
        with _patch_yf(table):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        assert snapshot["indices"]["SPX"].stale is True
        assert snapshot["indices"]["SPX"].as_of == OLD_AS_OF.isoformat()
        assert snapshot["indices"]["SPX"].status == "ok"  # stale data stays usable
        assert snapshot["indices"]["IXIC"].stale is False
        assert snapshot["indices"]["IXIC"].status == "ok"
        _assert_quadruple(snapshot["indices"]["SPX"])
        _assert_quadruple(snapshot["indices"]["IXIC"])

    def test_rates_use_stricter_threshold_than_default(self):
        two_days_old = TRADE_DATE - timedelta(days=2)
        table = {"^TNX": (two_days_old, 4.21, 4.15), "^VIX": (two_days_old, 17.0, 16.0)}
        fetcher = CrossAssetFetcher(stale_days=2)
        with _patch_yf(table):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        # rates: trading-day+1 threshold -> 2 days old is stale
        assert snapshot["rates"]["US10Y"].stale is True
        # volatility: default 2-day threshold -> exactly 2 days is not yet stale
        assert snapshot["volatility"]["VIX"].stale is False


class TestProviderException:
    """T5 — provider raise -> error recorded, normal structure returned."""

    def test_yfinance_raise_becomes_item_error(self):
        table = {"^IXIC": (FRESH_AS_OF, 18500.0, 18400.0)}

        def _boom(symbol: str):
            raise RuntimeError("yfinance exploded")

        fetcher = CrossAssetFetcher()
        with patch.object(
            CrossAssetFetcher,
            "_fetch_yf_series",
            new=staticmethod(
                lambda symbol, trade_date=None: (
                    table[symbol] if symbol in table else (_boom(symbol) or None)
                )
            ),
        ):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        # failing symbol recorded, function still returned the full structure
        assert snapshot["indices"]["SPX"].status == "error"
        assert "RuntimeError" in snapshot["indices"]["SPX"].error
        assert snapshot["indices"]["SPX"].source  # quadruple still filled
        # sibling keeps working — one provider failure never blocks the group
        assert snapshot["indices"]["IXIC"].status == "ok"
        assert snapshot["indices"]["IXIC"].change_pct == pytest.approx(0.54, abs=0.01)
        for group in CROSS_ASSET_GROUPS:
            assert isinstance(snapshot[group], dict)


class TestTnxNoDoubleScaling:
    """OR-COR-7bbac105 — ^TNX Close from Yahoo is already quoted in percent
    (4.21 = 4.21%); the former unconditional ``value / 10`` reported a yield
    ten times too small."""

    def test_tnx_close_passes_through_unscaled(self):
        fetcher = CrossAssetFetcher()
        with _patch_yf({"^TNX": (FRESH_AS_OF, 4.21, 4.15)}):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        item = snapshot["rates"]["US10Y"]
        assert item.status == "ok"
        assert item.value == pytest.approx(4.21, abs=0.0001)
        # change_pct is computed from the raw closes: (4.21-4.15)/4.15*100
        assert item.change_pct == pytest.approx(1.45, abs=0.01)

    def test_high_yield_regime_also_passes_through(self):
        fetcher = CrossAssetFetcher()
        with _patch_yf({"^TNX": (FRESH_AS_OF, 4.995, 4.98)}):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        assert snapshot["rates"]["US10Y"].value == pytest.approx(4.995, abs=0.0001)


class TestYfSeriesTimestampCoercion:
    """OR-COR-ce1b6a21 — the real pandas DatetimeIndex label must flow through
    the REAL ``_fetch_yf_series`` (only yfinance itself is stubbed) and come
    out as a date; the former ``getattr(last_index, "date", last_index)`` handed
    the bound method to the converter so every yfinance success was
    ``as_of=None`` / ``stale=True``."""

    @staticmethod
    def _yf_stub(frame):
        return SimpleNamespace(
            Ticker=lambda symbol: SimpleNamespace(
                history=lambda period=None, auto_adjust=None: frame
            )
        )

    def test_real_datetime_index_yields_as_of_date(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [41.9, 42.7]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            series = CrossAssetFetcher._fetch_yf_series("^GSPC", TRADE_DATE)

        assert series is not None
        as_of, last, prev = series
        assert as_of == date(2026, 10, 22)
        assert last == pytest.approx(42.7)
        assert prev == pytest.approx(41.9)

    def test_string_index_still_parses(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [5800.0, 5810.0]},
            index=["2026-10-21", "2026-10-22"],
        )
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            series = CrossAssetFetcher._fetch_yf_series("^GSPC", TRADE_DATE)

        assert series is not None
        as_of, last, _prev = series
        assert as_of == date(2026, 10, 22)
        assert last == pytest.approx(5810.0)

    def test_snapshot_ok_item_carries_as_of_and_is_not_falsely_stale(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [41.9, 42.7]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )
        fetcher = CrossAssetFetcher()
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        item = snapshot["rates"]["US10Y"]
        assert item.status == "ok"
        assert item.as_of == "2026-10-22"  # was None before the fix
        assert item.stale is False  # was True-by-None before the fix
        _assert_quadruple(item)


class TestBudgetDeadlineIsolation:
    """The budget deadline must be call-stack local, not instance state: the
    fetcher is a shared singleton and task_queue runs analyze_stock on a
    ThreadPoolExecutor, so an instance attribute would let concurrent fetches
    overwrite each other's deadline (issue #1910 review, minor)."""

    def test_deadline_is_not_instance_state_and_helpers_take_it_explicitly(self):
        fetcher = CrossAssetFetcher(timeout_seconds=8)
        assert not hasattr(fetcher, "_deadline")
        # helpers are dead-reckoned from an explicit deadline (old no-arg
        # signature raised TypeError here)
        assert fetcher._budget_exceeded(time.monotonic() - 1) is True
        assert fetcher._budget_exceeded(time.monotonic() + 60) is False
        assert fetcher._budget_remaining(time.monotonic() + 60) > 0

    def test_concurrent_fetches_on_shared_instance_complete_isolated(self):
        fetcher = CrossAssetFetcher(timeout_seconds=8)
        counter = itertools.count()
        counter_lock = threading.Lock()
        first_parked = threading.Event()
        release_first = threading.Event()

        def _seam(symbol: str, trade_date=None):
            with counter_lock:
                n = next(counter)
            if n == 0:
                # park the first fetch mid-group so the second overlaps it
                first_parked.set()
                release_first.wait(timeout=5)
            return (FRESH_AS_OF, 100.0, 99.0)

        with patch.object(
            CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_seam)
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(fetcher.fetch_market_snapshot, "us", TRADE_DATE)
                assert first_parked.wait(timeout=5)
                fut_b = pool.submit(fetcher.fetch_market_snapshot, "us", TRADE_DATE)
                snapshot_b = fut_b.result(timeout=15)  # must not block on A
                release_first.set()
                snapshot_a = fut_a.result(timeout=15)

        for snapshot in (snapshot_a, snapshot_b):
            assert set(snapshot.keys()) == set(CROSS_ASSET_GROUPS)
            assert snapshot["volatility"]["VIX"].status == "ok"
            for group in CROSS_ASSET_GROUPS:
                if group in _PHASE1_EMPTY_GROUPS:
                    assert snapshot[group] == {}
                    continue
                for item in snapshot[group].values():
                    _assert_quadruple(item)


class TestTargetDateAlignment:
    """OR-COR-d20b0d9f — the reader must align bar selection to the analysis
    target date (``effective_daily_bar_date`` handed in as ``trade_date``).

    The yfinance seam used to request ``period="5d"`` and take the LAST row
    while ignoring the target date: during a US Monday session (target =
    last Friday) a Monday bar was returned and stamped as fresh Friday
    context, and a frozen run targeting a past date picked execution-time
    bars. Newer-than-target data must never masquerade as target-day data,
    and a negative (trade_date - as_of) day-diff must never read as fresh.
    """

    @staticmethod
    def _yf_stub(frame):
        return SimpleNamespace(
            Ticker=lambda symbol: SimpleNamespace(
                history=lambda period=None, auto_adjust=None: frame
            )
        )

    def test_real_fetch_series_prefers_bar_on_or_before_target(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [100.0, 110.0, 90.0]},
            index=pd.DatetimeIndex(
                ["2026-11-12", "2026-11-13", "2026-11-16"]
            ),  # Thu, target Fri, Monday
        )
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            series = CrossAssetFetcher._fetch_yf_series(
                "^GSPC", date(2026, 11, 13)
            )

        assert series is not None
        as_of, last, prev = series
        assert as_of == date(2026, 11, 13)  # Monday bar excluded
        assert last == pytest.approx(110.0)
        assert prev == pytest.approx(100.0)

    def test_snapshot_marks_target_day_bar_not_latest_bar(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [100.0, 110.0, 90.0]},
            index=pd.DatetimeIndex(
                ["2026-11-12", "2026-11-13", "2026-11-16"]
            ),
        )
        fetcher = CrossAssetFetcher()
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            snapshot = fetcher.fetch_market_snapshot("us", date(2026, 11, 13))

        item = snapshot["indices"]["SPX"]
        assert item.status == "ok"
        assert item.as_of == "2026-11-13"  # not the Monday bar
        assert item.value == pytest.approx(110.0)
        assert item.change_pct == pytest.approx(10.0, abs=0.01)
        assert item.stale is False
        _assert_quadruple(item)

    def test_all_bars_after_target_date_degrade_to_not_supported(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [90.0, 91.0]},
            index=pd.DatetimeIndex(["2026-11-16", "2026-11-17"]),
        )
        fetcher = CrossAssetFetcher()
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            snapshot = fetcher.fetch_market_snapshot("us", date(2026, 11, 13))

        # Every bar is newer than the target: it must NOT be presented as
        # target-day context (fail-open -> not_supported / no_data).
        for item in snapshot["indices"].values():
            assert item.status == "not_supported"
            assert item.error == "no_data"
            _assert_quadruple(item)

    def test_undatable_labels_still_degrade_via_stale(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [100.0, 110.0]}, index=["not-a-date", "also-not"]
        )
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            series = CrossAssetFetcher._fetch_yf_series(
                "^GSPC", date(2026, 11, 13)
            )

        # Nothing datable -> original selection is kept and quality degrades
        # through as_of=None / stale=True instead of fabricating a date.
        assert series is not None
        as_of, last, _prev = series
        assert as_of is None
        assert last == pytest.approx(110.0)

    def test_future_as_of_is_stale(self):
        fetcher = CrossAssetFetcher()
        # as_of one day AFTER the target: negative age must read as stale.
        assert fetcher._is_stale(date(2026, 10, 23), date(2026, 10, 22), 1) is True
        assert fetcher._is_stale(FRESH_AS_OF, TRADE_DATE, 1) is False


class TestNonFiniteCloseRejection:
    """OR-COR-be3a04e3 — non-finite closes (NaN keeps only NaN out via
    dropna; +/-inf SURVIVES dropna) must be rejected at the data-entry seam,
    not merely skipped at render time. An inf close used to become a
    ``status="ok"`` item with ``value=inf`` / ``change_pct=inf`` that voted,
    entered the summary and quality stats, and was cached."""

    @staticmethod
    def _yf_stub(frame):
        return SimpleNamespace(
            Ticker=lambda symbol: SimpleNamespace(
                history=lambda period=None, auto_adjust=None: frame
            )
        )

    def test_inf_close_is_rejected_at_entry(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [100.0, 101.0, float("inf")]},  # dropna keeps inf
            index=pd.DatetimeIndex(["2026-10-20", "2026-10-21", "2026-10-22"]),
        )
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            series = CrossAssetFetcher._fetch_yf_series("^GSPC", TRADE_DATE)

        assert series is None  # before the fix: (TRADE_DATE, inf, 101.0)

    def test_snapshot_surfaces_no_data_not_ok_inf_item(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [100.0, 101.0, float("inf")]},
            index=pd.DatetimeIndex(["2026-10-20", "2026-10-21", "2026-10-22"]),
        )
        fetcher = CrossAssetFetcher()
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        item = snapshot["indices"]["SPX"]
        assert item.status == "not_supported"
        assert item.error == "no_data"
        assert item.value is None
        _assert_quadruple(item)

    def test_non_finite_prev_close_is_rejected(self):
        import pandas as pd

        frame = pd.DataFrame(
            {"Close": [float("inf"), 101.0]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )
        with patch.dict(sys.modules, {"yfinance": self._yf_stub(frame)}):
            series = CrossAssetFetcher._fetch_yf_series("^GSPC", TRADE_DATE)

        # prev=inf would poison change_pct into inf/nan -> reject the bar pair
        assert series is None

    def test_change_pct_non_finite_returns_none(self):
        # overflow: (1e308 / 1e-308) * 100 overflows to inf
        assert _change_pct(1e308, 1e-308) is None
        assert _change_pct(float("nan"), 1.0) is None
        # finite baseline stays intact
        assert _change_pct(110.0, 100.0) == pytest.approx(10.0)


class TestBudgetExceededSurfacesTimeout:
    """An exhausted budget must surface ``error="timeout"`` on the affected
    group's items — never silently drop the group (contract rule)."""

    def test_expired_budget_marks_pending_items_as_timeout(self):
        fetcher = CrossAssetFetcher()
        timeout_group = fetcher._timeout_group_items("us", "indices", TRADE_DATE)
        assert set(timeout_group.keys()) == {"SPX", "IXIC", "DJI"}
        for item in timeout_group.values():
            assert item.status == "error"
            assert item.error == "timeout"
            _assert_quadruple(item)

    @pytest.mark.parametrize("market", sorted(SUPPORTED_MARKETS))
    def test_expired_budget_marks_fx_items_as_timeout(self, market):
        fetcher = CrossAssetFetcher()
        timeout_group = fetcher._timeout_group_items(market, "fx", TRADE_DATE)
        assert timeout_group
        for item in timeout_group.values():
            assert item.status == "error"
            assert item.error == "timeout"
            _assert_quadruple(item)


class TestMultiMarketFxAndBenchmarks:
    """Every supported market configures >= 3 equity benchmarks and real Yahoo FX pairs."""

    @pytest.mark.parametrize("market", sorted(SUPPORTED_MARKETS))
    def test_all_seven_markets_populate_fx_and_multi_index_benchmarks(self, market):
        index_table = get_configured_symbol_table(market, "indices")
        fx_table = get_configured_symbol_table(market, "fx")
        assert len(index_table) >= 3
        assert len(fx_table) >= 1

        fetcher = CrossAssetFetcher()
        with _patch_yf({}, default=(FRESH_AS_OF, 102.0, 100.0)):
            snapshot = fetcher.fetch_market_snapshot(market, TRADE_DATE)

        assert set(snapshot["indices"].keys()) == set(index_table.keys())
        assert set(snapshot["fx"].keys()) == set(fx_table.keys())
        for group in ("indices", "fx", "volatility", "rates"):
            for item in snapshot[group].values():
                assert item.status == "ok"
                _assert_quadruple(item)

    def test_regional_and_fx_tickers_match_yahoo_conventions(self):
        assert get_configured_symbol_table("cn", "fx")["USDCNY"][0] == "CNY=X"
        assert get_configured_symbol_table("cn", "fx")["USDCNH"][0] == "USDCNH=X"
        assert get_configured_symbol_table("jp", "fx")["USDJPY"][0] == "JPY=X"
        assert get_configured_symbol_table("kr", "fx")["USDKRW"][0] == "KRW=X"
        assert get_configured_symbol_table("tw", "fx")["USDTWD"][0] == "TWD=X"
        assert get_configured_symbol_table("au", "fx")["AUDUSD"][0] == "AUDUSD=X"
        assert "SOX" in get_configured_symbol_table("kr", "indices")
        assert "SOX" in get_configured_symbol_table("tw", "indices")
        assert "SPX" in get_configured_symbol_table("au", "indices")


class TestFxBudgetIsolationAndPerItemTimeout:
    """OR-COR-aeb09096 / OR-COR-db8fd5c9 — a slow or failing FX ticker must NOT
    starve primary equity indices under the default 8s snapshot budget, and
    every yfinance ``Ticker.history`` call must receive a bounded ``timeout``."""

    def test_slow_fx_does_not_starve_us_equity_indices_under_default_budget(self):
        from src.services.cross_asset_context_service import compute_risk_appetite

        clock = [1000.0]
        seen_order = []

        def _fake_monotonic() -> float:
            return clock[0]

        def _slow_dxy_seam(symbol: str, trade_date=None, *, timeout=None):
            seen_order.append((symbol, timeout))
            if symbol == "DX-Y.NYB":
                # Simulate an 8.1s stall returning no data (> 8s default budget)
                clock[0] += 8.1
                return None
            clock[0] += 0.05
            if symbol == "^VIX":
                return (FRESH_AS_OF, 17.2, 17.0)  # calm, non-voting
            if symbol == "^TNX":
                return (FRESH_AS_OF, 4.20, 4.19)  # mild, non-voting
            return (FRESH_AS_OF, 102.0, 100.0)  # rising equity index (+2%)

        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with patch("data_provider.cross_asset_fetcher.time.monotonic", side_effect=_fake_monotonic), \
                patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_slow_dxy_seam)):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        # All 3 equity indices ran BEFORE fx and succeeded cleanly
        assert all(item.status == "ok" for item in snapshot["indices"].values())
        assert len(snapshot["indices"]) == 3
        assert snapshot["volatility"]["VIX"].status == "ok"
        assert snapshot["rates"]["US10Y"].status == "ok"
        assert snapshot["fx"]["DXY"].status == "not_supported"
        # Remaining sibling FX after budget exhaustion surfaces explicit timeout
        assert snapshot["fx"]["EURUSD"].status == "error"
        assert snapshot["fx"]["EURUSD"].error == "timeout"
        # Primary equity voting still resolves to risk_on (not unknown!)
        appetite, net, effective = compute_risk_appetite(snapshot)
        assert appetite == "risk_on"
        assert net == 3
        assert effective == 3
        # Every invoked call received a bounded per-item timeout <= 8s budget
        assert all(t is not None and 0 < t <= 2.8 for _sym, t in seen_order)

    def test_real_fetch_yf_series_forwards_bounded_timeout_to_ticker_history(self):
        import pandas as pd

        recorded_timeouts = []
        frame = pd.DataFrame(
            {"Close": [100.0, 101.0]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )

        def _history(period=None, auto_adjust=None, timeout=None):
            recorded_timeouts.append(timeout)
            return frame

        yf_stub = SimpleNamespace(
            Ticker=lambda symbol: SimpleNamespace(history=_history)
        )
        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with patch.dict(sys.modules, {"yfinance": yf_stub}):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        assert recorded_timeouts
        assert all(t is not None and 0.1 <= t <= 2.8 for t in recorded_timeouts)
        assert snapshot["indices"]["SPX"].status == "ok"

    def test_timeout_exception_surfaces_timeout_and_preserves_siblings(self):
        def _seam(symbol: str, trade_date=None, *, timeout=None):
            if symbol == "^GSPC":
                raise TimeoutError("read timed out")
            return (FRESH_AS_OF, 102.0, 100.0)

        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_seam)):
            snapshot = fetcher.fetch_market_snapshot("us", TRADE_DATE)

        assert snapshot["indices"]["SPX"].status == "error"
        assert snapshot["indices"]["SPX"].error == "timeout"
        assert snapshot["indices"]["IXIC"].status == "ok"
        assert snapshot["indices"]["DJI"].status == "ok"


def _cme_sessions(dates: list[date]) -> tuple[CommoditySession, ...]:
    items = []
    for d in dates:
        close_utc = datetime(d.year, d.month, d.day, 21, 0, tzinfo=timezone.utc)
        items.append(
            CommoditySession(
                trade_date=d,
                close_at=close_utc,
                eligible_at=close_utc + DEFAULT_PUBLICATION_BUFFER,
            )
        )
    return tuple(items)


class TestCommoditiesIssue2823:
    """Comprehensive offline matrix for Issue #2823 commodities (Copper, Gold, Silver, WTI)."""

    COPPER_DATES = [
        date(2026, 10, 15),
        date(2026, 10, 16),
        date(2026, 10, 19),
        date(2026, 10, 20),
        date(2026, 10, 21),
        date(2026, 10, 22),
    ]
    POST_CLOSE_CUTOFF = datetime(2026, 10, 22, 22, 0, tzinfo=timezone.utc)

    def test_deterministic_dated_contract_selection_across_year_boundaries(self):
        specs = {s.key: s for s in get_commodity_specs()}
        # 2026-10 -> Dec 2026 across all 4 benchmarks.
        assert resolve_dated_commodity_contract(specs["COPPER"], date(2026, 10, 22)) == ("HGZ26.CMX", "2026-12")
        assert resolve_dated_commodity_contract(specs["GOLD"], date(2026, 10, 22)) == ("GCZ26.CMX", "2026-12")
        assert resolve_dated_commodity_contract(specs["SILVER"], date(2026, 10, 22)) == ("SIZ26.CMX", "2026-12")
        assert resolve_dated_commodity_contract(specs["CRUDE_OIL"], date(2026, 10, 22)) == ("CLZ26.NYM", "2026-12")

        # 2026-11 -> rolls cleanly into 2027.
        assert resolve_dated_commodity_contract(specs["COPPER"], date(2026, 11, 15)) == ("HGH27.CMX", "2027-03")
        assert resolve_dated_commodity_contract(specs["GOLD"], date(2026, 11, 15)) == ("GCG27.CMX", "2027-02")
        assert resolve_dated_commodity_contract(specs["SILVER"], date(2026, 11, 15)) == ("SIH27.CMX", "2027-03")
        assert resolve_dated_commodity_contract(specs["CRUDE_OIL"], date(2026, 11, 15)) == ("CLF27.NYM", "2027-01")

        # 2026-12 -> WTI moves to Feb 2027 while metals keep Feb/Mar 2027.
        assert resolve_dated_commodity_contract(specs["CRUDE_OIL"], date(2026, 12, 10)) == ("CLG27.NYM", "2027-02")

        # Sanity sweep 1999..2100 never fails or produces invalid months.
        for year in (1999, 2000, 2026, 2099, 2100):
            for month in range(1, 13):
                for spec in specs.values():
                    sym, cm = resolve_dated_commodity_contract(spec, date(year, month, 1))
                    assert sym.endswith(spec.yahoo_suffix)
                    assert len(cm) == 7

    def test_auditable_copper_and_four_commodities_end_to_end(self):
        # Auditable copper fixture (HGZ26.CMX): 6.56, 6.57, 6.58, 6.60, 6.58, 6.40.
        frames = {
            "HGZ26.CMX": pd.DataFrame(
                {"Close": [6.56, 6.57, 6.58, 6.60, 6.58, 6.40, 6.99]},  # extra future bar Oct 23 must drop
                index=pd.DatetimeIndex([*(d.isoformat() for d in self.COPPER_DATES), "2026-10-23"]),
            ),
            "GCZ26.CMX": pd.DataFrame(
                {"Close": [2600.0, 2610.0, 2620.0, 2630.0, 2650.0, 2650.0]},  # genuine 0.00% 1d
                index=pd.DatetimeIndex([d.isoformat() for d in self.COPPER_DATES]),
            ),
            "SIZ26.CMX": pd.DataFrame(
                {"Close": [30.0, 31.0]},  # thin 2-bar dated history: keep 1d, suspend 5d, NO *=F fallback
                index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
            ),
            "CLZ26.NYM": None,  # dated missing -> triggers CL=F continuous fallback
            "CL=F": pd.DataFrame(
                {"Close": [70.0, 71.0, 72.0, 73.0, 74.0, 75.0]},
                index=pd.DatetimeIndex([d.isoformat() for d in self.COPPER_DATES]),
            ),
        }
        requested: list[str] = []

        def _fake_comm(symbol: str, *, start: date, end: date, timeout=None):
            requested.append(symbol)
            return frames.get(symbol)

        sessions = _cme_sessions(self.COPPER_DATES)
        fetcher = CrossAssetFetcher(timeout_seconds=8.0, stale_days=2)
        with _patch_yf({}), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(sessions, True)), \
                patch.object(CrossAssetFetcher, "_fetch_yf_commodity_history", new=staticmethod(_fake_comm)):
            snapshot = fetcher.fetch_market_snapshot(
                "cn",
                TRADE_DATE,
                cutoff_at=self.POST_CLOSE_CUTOFF,
            )

        commodities = snapshot["commodities"]
        assert list(commodities.keys()) == ["COPPER", "GOLD", "SILVER", "CRUDE_OIL"]
        assert "SI=F" not in requested  # Thin dated silver history must NOT trigger continuous fallback
        assert "CL=F" in requested

        # Copper: exact auditable 1d (-2.74%) and 5d (-2.44%), future Oct 23 bar excluded.
        cu = commodities["COPPER"]
        assert cu.status == "ok"
        assert cu.symbol == "HGZ26.CMX"
        assert cu.exchange == "COMEX"
        assert cu.series_type == "contract"
        assert cu.contract_month == "2026-12"
        assert cu.currency == "USD"
        assert cu.quote_unit == "lb"
        assert cu.price_basis == "close"
        assert cu.is_proxy is False
        assert cu.value == pytest.approx(6.40)
        assert cu.as_of == "2026-10-22"
        assert cu.as_of_timestamp == datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc)
        assert cu.timestamp_basis == "scheduled_close"
        assert cu.change_pct == pytest.approx((6.40 - 6.58) / 6.58 * 100.0, abs=1e-5)
        assert cu.change_5d_pct == pytest.approx((6.40 - 6.56) / 6.56 * 100.0, abs=1e-5)
        assert cu.window_1d.start == "2026-10-21"
        assert cu.window_1d.end == "2026-10-22"
        assert cu.window_1d.state == "comparable"
        assert cu.window_1d.rollover_detected is False
        assert cu.window_5d.start == "2026-10-15"
        assert cu.window_5d.end == "2026-10-22"
        assert cu.window_5d.state == "comparable"

        # Gold: true 0.00% 1d change preserved explicitly.
        au = commodities["GOLD"]
        assert au.change_pct == 0.0
        assert au.window_1d.state == "comparable"
        assert au.change_5d_pct == pytest.approx((2650.0 - 2600.0) / 2600.0 * 100.0, abs=1e-5)

        # Silver: thin dated contract keeps valid 1d, suspends 5d with insufficient_history.
        ag = commodities["SILVER"]
        assert ag.symbol == "SIZ26.CMX"
        assert ag.is_proxy is False
        assert ag.change_pct == pytest.approx((31.0 - 30.0) / 30.0 * 100.0, abs=1e-5)
        assert ag.window_1d.state == "comparable"
        assert ag.change_5d_pct is None
        assert ag.window_5d.state == "insufficient_history"

        # Crude Oil: continuous fallback preserves price, marks proxy, suspends BOTH windows.
        cl = commodities["CRUDE_OIL"]
        assert cl.status == "ok"
        assert cl.symbol == "CL=F"
        assert cl.series_type == "continuous"
        assert cl.contract_month is None
        assert cl.is_proxy is True
        assert cl.proxy_reason == "dated_contract_unavailable"
        assert cl.value == pytest.approx(75.0)
        assert cl.change_pct is None
        assert cl.change_5d_pct is None
        assert cl.window_1d.state == "continuous_roll_unknown"
        assert cl.window_5d.state == "continuous_roll_unknown"

    def test_rollover_mid_window_aba_single_bar_missing_session_wti_negative_and_stale(self):
        copper = get_commodity_specs()[0]
        oil = get_commodity_specs()[3]
        sessions = _cme_sessions(self.COPPER_DATES)

        def _make_bars(closes: list[float], contracts: list[Optional[str]]) -> dict[date, CommodityBar]:
            return {
                s.trade_date: CommodityBar(
                    trade_date=s.trade_date,
                    completed_at=s.close_at,
                    close=c,
                    contract_month=cm,
                )
                for s, c, cm in zip(sessions, closes, contracts)
            }

        # 1. Rollover 3 sessions ago (Sep -> Dec): 1d stays comparable, 5d suspended with rollover!
        bars_roll = _make_bars(
            [4.40, 4.42, 4.45, 4.60, 4.62, 4.65],
            ["2026-09", "2026-09", "2026-09", "2026-12", "2026-12", "2026-12"],
        )
        item_roll = evaluate_commodity_bars(
            copper,
            symbol="HGZ26.CMX",
            series_type="dominant",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=bars_roll,
        )
        assert item_roll.window_1d.state == "comparable"
        assert item_roll.window_1d.rollover_detected is False
        assert item_roll.change_pct is not None
        assert item_roll.window_5d.state == "rollover"
        assert item_roll.window_5d.rollover_detected is True
        assert item_roll.window_5d.start_contract_month == "2026-09"
        assert item_roll.window_5d.end_contract_month == "2026-12"
        assert item_roll.change_5d_pct is None

        # 2. A -> B -> A mid-window switch MUST be caught even though start == end!
        bars_aba = _make_bars(
            [4.40, 4.42, 4.55, 4.46, 4.48, 4.50],
            ["2026-12", "2026-12", "2027-03", "2026-12", "2026-12", "2026-12"],
        )
        item_aba = evaluate_commodity_bars(
            copper,
            symbol="HGZ26.CMX",
            series_type="dominant",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=bars_aba,
        )
        assert item_aba.window_5d.state == "rollover"
        assert item_aba.window_5d.rollover_detected is True
        assert item_aba.change_5d_pct is None

        # 3. Single bar: NEVER fabricates 0.0% change!
        bars_one = {sessions[-1].trade_date: CommodityBar(sessions[-1].trade_date, sessions[-1].close_at, 4.55, "2026-12")}
        item_one = evaluate_commodity_bars(
            copper,
            symbol="HGZ26.CMX",
            series_type="contract",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=bars_one,
        )
        assert item_one.value == pytest.approx(4.55)
        assert item_one.change_pct is None
        assert item_one.change_5d_pct is None
        assert item_one.window_1d.state == "insufficient_history"

        # 4. Missing intermediate session (Oct 20 dropped) suspends 5d with missing_session while 1d stays ok.
        bars_gap = _make_bars([4.40, 4.42, 4.45, 4.48, 4.50, 4.55], ["2026-12"] * 6)
        bars_gap.pop(date(2026, 10, 20))
        item_gap = evaluate_commodity_bars(
            copper,
            symbol="HGZ26.CMX",
            series_type="contract",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=bars_gap,
        )
        assert item_gap.window_1d.state == "comparable"
        assert item_gap.window_5d.state == "missing_session"
        assert item_gap.change_5d_pct is None

        # 5. Negative WTI price (-37.63): level preserved, directional return suspended (invalid_baseline).
        bars_neg = _make_bars([20.0, 19.0, 18.0, 15.0, 10.0, -37.63], ["2026-12"] * 6)
        item_neg = evaluate_commodity_bars(
            oil,
            symbol="CLZ26.NYM",
            series_type="contract",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=bars_neg,
        )
        assert item_neg.status == "ok"
        assert item_neg.value == pytest.approx(-37.63)
        assert item_neg.change_pct is None
        assert item_neg.window_1d.state == "invalid_baseline"

        # 6. Stale observation (> stale_days): level preserved, stale=True, returns suspended.
        stale_bars = {
            sessions[0].trade_date: CommodityBar(sessions[0].trade_date, sessions[0].close_at, 4.40, "2026-12"),
            sessions[1].trade_date: CommodityBar(sessions[1].trade_date, sessions[1].close_at, 4.42, "2026-12"),
        }
        item_stale = evaluate_commodity_bars(
            copper,
            symbol="HGZ26.CMX",
            series_type="contract",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=stale_bars,
        )
        assert item_stale.stale is True
        assert item_stale.value == pytest.approx(4.42)
        assert item_stale.change_pct is None
        assert item_stale.window_1d.state == "stale"

    def test_cutoff_excludes_unfinished_same_day_bar_and_conflicting_duplicates(self):
        # A-share close 15:30 CST (07:30 UTC): Oct 22 COMEX bar is NOT eligible yet!
        cn_cutoff = datetime(2026, 10, 22, 15, 30, tzinfo=timezone(timedelta(hours=8)))
        visible_sessions = _cme_sessions(self.COPPER_DATES[:-1])  # ends Oct 21
        frame_with_unfinished_and_dup = pd.DataFrame(
            {"Close": [6.56, 6.57, 6.58, 6.60, 6.58, 6.99]},
            index=pd.DatetimeIndex([d.isoformat() for d in self.COPPER_DATES]),
        )
        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with _patch_yf({}), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(visible_sessions, True)), \
                patch.object(
                    CrossAssetFetcher,
                    "_fetch_yf_commodity_history",
                    new=staticmethod(lambda sym, *, start, end, timeout=None: frame_with_unfinished_and_dup if sym.startswith("HG") else None),
                ):
            snap = fetcher.fetch_market_snapshot("cn", TRADE_DATE, cutoff_at=cn_cutoff)

        cu = snap["commodities"]["COPPER"]
        assert cu.as_of == "2026-10-21"
        assert cu.value == pytest.approx(6.58)

    def test_timeout_permission_and_budget_isolation_never_starve_core_groups(self):
        # Case 1: copper times out, gold hits 403 permission error (no *=F fallback!), silver succeeds.
        called: list[str] = []
        silver_df = pd.DataFrame(
            {"Close": [30.0, 30.5]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )

        def _err_comm(symbol: str, *, start: date, end: date, timeout=None):
            called.append(symbol)
            if symbol.startswith("HG"):
                raise TimeoutError("socket timed out")
            if symbol.startswith("GC"):
                raise RuntimeError("HTTP 403 Forbidden permission denied")
            if symbol.startswith("SI"):
                return silver_df
            return None

        sessions = _cme_sessions(self.COPPER_DATES)
        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with _patch_yf({"^GSPC": (FRESH_AS_OF, 5800.0, 5750.0)}), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(sessions, True)), \
                patch.object(CrossAssetFetcher, "_fetch_yf_commodity_history", new=staticmethod(_err_comm)):
            snap = fetcher.fetch_market_snapshot("us", TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)

        assert snap["indices"]["SPX"].status == "ok"
        assert snap["commodities"]["COPPER"].status == "error"
        assert snap["commodities"]["COPPER"].error == "timeout"
        assert snap["commodities"]["COPPER"].as_of is None
        assert snap["commodities"]["GOLD"].status == "error"
        assert snap["commodities"]["GOLD"].error == "permission_denied"
        assert snap["commodities"]["SILVER"].status == "ok"
        assert "HG=F" not in called
        assert "GC=F" not in called

        # Case 2: core groups consume entire budget -> 4 commodity timeout items with ZERO commodity calls.
        clock = [1000.0]

        def _slow_core(symbol: str, trade_date=None, *, timeout=None):
            clock[0] += 3.0
            return (FRESH_AS_OF, 100.0, 99.0)

        commodity_called = []
        with patch("data_provider.cross_asset_fetcher.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_slow_core)), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(sessions, True)), \
                patch.object(
                    CrossAssetFetcher,
                    "_fetch_yf_commodity_history",
                    new=staticmethod(lambda *a, **kw: commodity_called.append(a)),
                ):
            exhausted = fetcher.fetch_market_snapshot("us", TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)

        assert commodity_called == []
        assert set(exhausted["commodities"].keys()) == {"COPPER", "GOLD", "SILVER", "CRUDE_OIL"}
        assert all(item.status == "error" and item.error == "timeout" for item in exhausted["commodities"].values())

    def test_calendar_unknown_rejects_unverified_bars_but_accepts_verified_published_at(self):
        # P0 future-price leak guard: at 2026-10-22 07:30 UTC (A-share close), if exchange calendar
        # fails to load, raw Yahoo bars MUST NOT expose Oct 22 future close!
        cn_cutoff = datetime(2026, 10, 22, 15, 30, tzinfo=timezone(timedelta(hours=8)))
        raw_unverified = pd.DataFrame(
            {"Close": [6.58, 6.99]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )
        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with _patch_yf({}), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(None, False)), \
                patch.object(
                    CrossAssetFetcher,
                    "_fetch_yf_commodity_history",
                    new=staticmethod(lambda sym, *, start, end, timeout=None: raw_unverified if sym.startswith("HG") else None),
                ):
            snap = fetcher.fetch_market_snapshot("cn", TRADE_DATE, cutoff_at=cn_cutoff)

        cu = snap["commodities"]["COPPER"]
        assert cu.status == "error"
        assert cu.error == "calendar_unknown"
        assert cu.value is None
        assert "calendar_unknown" in (cu.limitations or [])

        # Conversely, bars with explicit verified published_at <= cutoff survive (level only, calendar_unknown windows).
        verified_df = pd.DataFrame(
            {
                "Close": [6.58, 6.99],
                "published_at": ["2026-10-21T21:30:00Z", "2026-10-22T21:30:00Z"],
            },
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )
        with _patch_yf({}), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(None, False)), \
                patch.object(
                    CrossAssetFetcher,
                    "_fetch_yf_commodity_history",
                    new=staticmethod(lambda sym, *, start, end, timeout=None: verified_df if sym.startswith("HG") else None),
                ):
            snap_verified = fetcher.fetch_market_snapshot("cn", TRADE_DATE, cutoff_at=cn_cutoff)

        cu_ok = snap_verified["commodities"]["COPPER"]
        assert cu_ok.status == "ok"
        assert cu_ok.as_of == "2026-10-21"
        assert cu_ok.value == pytest.approx(6.58)
        assert cu_ok.change_pct is None
        assert cu_ok.window_1d.state == "calendar_unknown"

    def test_yf_prices_missing_error_triggers_continuous_fallback_and_slow_sibling_isolated(self):
        import threading

        class YFPricesMissingError(Exception):
            pass

        release_copper = threading.Event()
        gold_fallback_df = pd.DataFrame(
            {"Close": [2640.0, 2650.0]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )
        called: list[str] = []

        def _comm(symbol: str, *, start: date, end: date, timeout=None):
            called.append(symbol)
            if symbol == "HGZ26.CMX":
                release_copper.wait(timeout=0.35)
                raise TimeoutError("copper stalled")
            if symbol == "GCZ26.CMX":
                raise YFPricesMissingError("possibly delisted; no price data found")
            if symbol == "GC=F":
                return gold_fallback_df
            return None

        sessions = _cme_sessions(self.COPPER_DATES)
        fetcher = CrossAssetFetcher(timeout_seconds=4.0)
        try:
            with _patch_yf({}), \
                    patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(sessions, True)), \
                    patch.object(CrossAssetFetcher, "_fetch_yf_commodity_history", new=staticmethod(_comm)):
                snap = fetcher.fetch_market_snapshot("us", TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)
        finally:
            release_copper.set()

        assert "GC=F" in called
        assert snap["commodities"]["GOLD"].status == "ok"
        assert snap["commodities"]["GOLD"].symbol == "GC=F"
        assert snap["commodities"]["GOLD"].is_proxy is True
        assert snap["commodities"]["GOLD"].value == pytest.approx(2650.0)
        assert snap["commodities"]["GOLD"].change_pct is None
        assert snap["commodities"]["COPPER"].status == "error"
        assert snap["commodities"]["COPPER"].error == "timeout"

    def test_budget_exhausted_skips_calendar_resolution_and_isolates_malformed_item_and_secrets(self):
        from src.analysis_context_pack_overview import sanitize_context_snapshot_for_api

        # 1. Exhausted budget BEFORE commodities must not even invoke _resolve_commodity_sessions.
        clock = [1000.0]
        cal_calls = []

        def _slow_core(symbol: str, trade_date=None, *, timeout=None):
            clock[0] += 3.0
            return (FRESH_AS_OF, 100.0, 99.0)

        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with patch("data_provider.cross_asset_fetcher.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_slow_core)), \
                patch.object(
                    CrossAssetFetcher,
                    "_resolve_commodity_sessions",
                    side_effect=lambda *a, **kw: cal_calls.append(a) or (_cme_sessions(self.COPPER_DATES), True),
                ):
            exhausted = fetcher.fetch_market_snapshot("us", TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)

        assert cal_calls == []
        assert all(item.error == "timeout" for item in exhausted["commodities"].values())

        # 2. Malformed Copper DataFrame (pd.NaT index) & secret-bearing Gold exception stay isolated and sanitized.
        bad_copper = pd.DataFrame(
            {"Close": [6.40]},
            index=pd.DatetimeIndex([pd.NaT]),
        )
        good_silver = pd.DataFrame(
            {"Close": [30.0, 31.0]},
            index=pd.DatetimeIndex(["2026-10-21", "2026-10-22"]),
        )

        def _mixed_comm(symbol: str, *, start: date, end: date, timeout=None):
            if symbol == "HGZ26.CMX":
                return bad_copper
            if symbol == "GCZ26.CMX":
                raise RuntimeError("upstream failed api_key=SECRET_123 token=ABC")
            if symbol == "SIZ26.CMX":
                return good_silver
            return None

        sessions = _cme_sessions(self.COPPER_DATES)
        with _patch_yf({}), \
                patch.object(CrossAssetFetcher, "_resolve_commodity_sessions", return_value=(sessions, True)), \
                patch.object(CrossAssetFetcher, "_fetch_yf_commodity_history", new=staticmethod(_mixed_comm)):
            snap = fetcher.fetch_market_snapshot("us", TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)

        assert snap["commodities"]["SILVER"].status == "ok"
        assert snap["commodities"]["SILVER"].value == pytest.approx(31.0)
        assert snap["commodities"]["GOLD"].status == "error"
        assert snap["commodities"]["GOLD"].error == "provider_error"
        assert "SECRET_123" not in str(snap["commodities"]["GOLD"].model_dump())
        sanitized = sanitize_context_snapshot_for_api({"commodities": {"GOLD": snap["commodities"]["GOLD"].model_dump()}})
        assert "SECRET_123" not in str(sanitized)

    def test_missing_latest_session_wrong_root_duplicate_conflict_bad_published_at_and_naive_cutoff(self):
        from data_provider.cross_asset_fetcher import _extract_commodity_bars

        copper = get_commodity_specs()[0]
        sessions = _cme_sessions(self.COPPER_DATES)
        sessions_by_date = {s.trade_date: s for s in sessions}

        # 1. Missing latest eligible session (Oct 22 eligible, bars end Oct 21 within stale_days=2):
        # preserves Oct 21 level, marks missing_latest_session, suspends 1d/5d returns!
        bars_missing_latest = {
            s.trade_date: CommodityBar(s.trade_date, s.close_at, 6.50 + idx * 0.02, "2026-12")
            for idx, s in enumerate(sessions[:-1])
        }
        item_ml = evaluate_commodity_bars(
            copper,
            symbol="HGZ26.CMX",
            series_type="contract",
            contract_month="2026-12",
            is_proxy=False,
            proxy_reason=None,
            source="test",
            trade_date=TRADE_DATE,
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=sessions,
            calendar_known=True,
            bars_by_date=bars_missing_latest,
        )
        assert item_ml.status == "ok"
        assert item_ml.stale is False
        assert item_ml.as_of == "2026-10-21"
        assert "missing_latest_session" in (item_ml.limitations or [])
        assert item_ml.change_pct is None
        assert item_ml.change_5d_pct is None
        assert item_ml.window_1d.state == "missing_session"
        assert item_ml.window_5d.state == "missing_session"

        # 2. Wrong-root contract (GCZ26.CMX inside Copper HG feed) yields None contract_month -> contract_unknown;
        # identical duplicate collapses; conflicting duplicate drops; malformed/naive published_at rejected!
        tricky_df = pd.DataFrame(
            {
                "Close": [6.50, 6.50, 6.55, 6.99, 6.60, 6.62],
                "Contract": ["GCZ26.CMX", "GCZ26.CMX", "HGZ26.CMX", "HGZ26.CMX", "HGZ26.CMX", "HGZ26.CMX"],
                "published_at": [
                    "2026-10-19T21:30:00Z",
                    "2026-10-19T21:30:00Z",
                    "2026-10-20T21:30:00Z",
                    "2026-10-20T21:30:00Z",
                    "2026-10-21 21:30:00",  # naive -> must be rejected!
                    "not-a-timestamp",      # malformed -> must be rejected!
                ],
            },
            index=pd.DatetimeIndex([
                "2026-10-19",
                "2026-10-19",
                "2026-10-20",
                "2026-10-20",
                "2026-10-21",
                "2026-10-22",
            ]),
        )
        bars, lims = _extract_commodity_bars(
            tricky_df,
            sessions_by_date=sessions_by_date,
            exchange="COMEX",
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            default_contract_month="2026-12",
            expected_root="HG",
        )
        assert date(2026, 10, 19) in bars
        assert bars[date(2026, 10, 19)].contract_month is None  # GCZ26.CMX rejected for HG root!
        assert date(2026, 10, 20) not in bars  # conflicting duplicate dropped
        assert "conflicting_duplicate_bar" in lims
        assert date(2026, 10, 21) not in bars  # naive published_at rejected
        assert date(2026, 10, 22) not in bars  # malformed published_at rejected

        # 3. Explicit naive cutoff_at raises ValueError rather than silently attaching UTC.
        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with pytest.raises(ValueError, match="timezone-aware"):
            fetcher.fetch_market_snapshot("cn", TRADE_DATE, cutoff_at=datetime(2026, 10, 22, 15, 30))

        # 4. Chinese Golden Week end-to-end: A-share trade_date=2026-09-30 at cutoff 2026-10-07 15:30 CST
        # still resolves COMEX 2026-10-06 via cutoff_at (not frozen to Sep 30!).
        gw_dates = [
            date(2026, 9, 29),
            date(2026, 9, 30),
            date(2026, 10, 1),
            date(2026, 10, 2),
            date(2026, 10, 5),
            date(2026, 10, 6),
        ]
        gw_cal = SimpleNamespace(
            sessions_in_range=lambda start, end: [
                SimpleNamespace(date=lambda d=d: d) for d in gw_dates if start <= d <= end
            ]
        )
        gw_df = pd.DataFrame(
            {"Close": [6.10, 6.12, 6.15, 6.18, 6.20, 6.25]},
            index=pd.DatetimeIndex([d.isoformat() for d in gw_dates]),
        )
        gw_cutoff = datetime(2026, 10, 7, 15, 30, tzinfo=timezone(timedelta(hours=8)))
        with _patch_yf({}), \
                patch("data_provider.commodity_sessions._get_exchange_calendar", return_value=gw_cal), \
                patch.object(
                    CrossAssetFetcher,
                    "_fetch_yf_commodity_history",
                    new=staticmethod(lambda sym, *, start, end, timeout=None: gw_df if sym == "HGZ26.CMX" else None),
                ):
            gw_snap = fetcher.fetch_market_snapshot("cn", date(2026, 9, 30), cutoff_at=gw_cutoff)
        assert gw_snap["commodities"]["COPPER"].status == "ok"
        assert gw_snap["commodities"]["COPPER"].as_of == "2026-10-06"
        assert gw_snap["commodities"]["COPPER"].value == pytest.approx(6.25)

    def test_nymex_national_day_of_mourning_bar_preserved_and_unscheduled_weekday_guard(self):
        import pandas as pd
        from data_provider.cross_asset_fetcher import _extract_commodity_bars

        pytest.importorskip("exchange_calendars")
        # Real exchange_calendars: 2025-01-09 NYSE closed for National Day of Mourning,
        # while NYMEX WTI (CLH25.NYM) settled normally on Jan 8, 9, and 10.
        cl_df = pd.DataFrame(
            {"Close": [73.0, 74.0, 76.0]},
            index=pd.DatetimeIndex(["2025-01-08", "2025-01-09", "2025-01-10"]),
        )
        fetcher = CrossAssetFetcher(timeout_seconds=8.0)

        with _patch_yf({}), patch.object(
            CrossAssetFetcher,
            "_fetch_yf_commodity_history",
            new=staticmethod(lambda sym, *, start, end, timeout=None: cl_df if sym == "CLH25.NYM" else None),
        ):
            snap_jan9 = fetcher.fetch_market_snapshot(
                "us",
                date(2025, 1, 9),
                cutoff_at=datetime(2025, 1, 9, 23, 0, tzinfo=timezone.utc),
            )
            snap_jan10 = fetcher.fetch_market_snapshot(
                "us",
                date(2025, 1, 10),
                cutoff_at=datetime(2025, 1, 10, 23, 0, tzinfo=timezone.utc),
            )

        wti_9 = snap_jan9["commodities"]["CRUDE_OIL"]
        assert wti_9.status == "ok"
        assert wti_9.as_of == "2025-01-09"
        assert wti_9.value == pytest.approx(74.0)
        assert wti_9.window_1d is not None and wti_9.window_1d.state == "comparable"
        assert wti_9.window_1d.start == "2025-01-08"
        assert wti_9.window_1d.end == "2025-01-09"
        assert wti_9.change_pct == pytest.approx((74.0 - 73.0) / 73.0 * 100.0, abs=0.01)

        wti_10 = snap_jan10["commodities"]["CRUDE_OIL"]
        assert wti_10.status == "ok"
        assert wti_10.as_of == "2025-01-10"
        assert wti_10.value == pytest.approx(76.0)
        assert wti_10.window_1d is not None and wti_10.window_1d.state == "comparable"
        # Must measure Jan 9 -> Jan 10 (+2.70%), NOT silently drop Jan 9 and claim Jan 8 -> Jan 10!
        assert wti_10.window_1d.start == "2025-01-09"
        assert wti_10.window_1d.end == "2025-01-10"
        assert wti_10.change_pct == pytest.approx((76.0 - 74.0) / 74.0 * 100.0, abs=0.01)

        # Defense-in-depth: if an unknown future calendar omits a real completed weekday bar
        # between two scheduled sessions, never silently drop it and fabricate a 1d jump.
        wti_spec = [s for s in get_commodity_specs() if s.key == "CRUDE_OIL"][0]
        omitted_sessions = _cme_sessions([date(2026, 10, 20), date(2026, 10, 22)])
        mismatch_df = pd.DataFrame(
            {"Close": [70.0, 72.0, 75.0]},
            index=pd.DatetimeIndex(["2026-10-20", "2026-10-21", "2026-10-22"]),
        )
        bars, lims = _extract_commodity_bars(
            mismatch_df,
            sessions_by_date={s.trade_date: s for s in omitted_sessions},
            exchange="NYMEX",
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            default_contract_month="2027-01",
            expected_root="CL",
        )
        assert date(2026, 10, 21) in bars
        assert "calendar_session_mismatch" in lims
        item_mm = evaluate_commodity_bars(
            wti_spec,
            symbol="CLF27.NYM",
            series_type="contract",
            contract_month="2027-01",
            is_proxy=False,
            proxy_reason=None,
            source="yfinance",
            trade_date=date(2026, 10, 22),
            cutoff_at_utc=self.POST_CLOSE_CUTOFF,
            stale_days=2,
            visible_sessions=omitted_sessions,
            calendar_known=True,
            bars_by_date=bars,
            extra_limitations=lims,
        )
        assert item_mm.window_1d is not None
        assert item_mm.window_1d.state == "calendar_unknown"
        assert item_mm.change_pct is None

    def test_cross_market_global_semaphore_contention_waits_within_budget(self):
        import pandas as pd
        import threading

        # Market A (cn) holds all 4 global commodity slots for 0.25s while Market B (us)
        # enters concurrently with an 8s budget. Market B must wait cleanly for slots rather
        # than timing out after 50ms.
        df = pd.DataFrame(
            {"Close": [6.56, 6.57, 6.58, 6.60, 6.58, 6.40]},
            index=pd.DatetimeIndex([d.isoformat() for d in self.COPPER_DATES]),
        )
        cal = SimpleNamespace(
            sessions_in_range=lambda start, end: [
                SimpleNamespace(date=lambda d=d: d) for d in self.COPPER_DATES if start <= d <= end
            ]
        )
        four_occupied = threading.Barrier(4, timeout=2.0)
        release_first = threading.Event()
        first_wave_count = {"n": 0}
        lock = threading.Lock()

        def _slow_first_wave(symbol, *, start, end, timeout=None):
            with lock:
                idx = first_wave_count["n"]
                first_wave_count["n"] += 1
            if idx < 4:
                four_occupied.wait()
                release_first.wait(timeout=1.0)
            return df

        results = {}

        def _run_market(mkt: str):
            f = CrossAssetFetcher(timeout_seconds=8.0)
            results[mkt] = f.fetch_market_snapshot(mkt, TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)

        with _patch_yf({}), \
                patch("data_provider.commodity_sessions._get_exchange_calendar", return_value=cal), \
                patch.object(CrossAssetFetcher, "_fetch_yf_commodity_history", new=staticmethod(_slow_first_wave)):
            t_cn = threading.Thread(target=_run_market, args=("cn",))
            t_cn.start()
            # Give cn a brief moment to occupy all 4 slots, then launch us and release cn after 0.25s.
            threading.Timer(0.25, release_first.set).start()
            t_us = threading.Thread(target=_run_market, args=("us",))
            t_us.start()
            t_cn.join(timeout=5.0)
            t_us.join(timeout=5.0)

        for mkt in ("cn", "us"):
            assert mkt in results
            for key in ("COPPER", "GOLD", "SILVER", "CRUDE_OIL"):
                assert results[mkt]["commodities"][key].status == "ok"
                assert results[mkt]["commodities"][key].error is None

    def test_real_yfinance_403_wrapped_in_yfpricesmissingerror_never_falls_back(self):
        import yfinance as yf
        from yfinance.exceptions import YFPricesMissingError

        requested_symbols = []
        cal = SimpleNamespace(
            sessions_in_range=lambda start, end: [
                SimpleNamespace(date=lambda d=d: d) for d in self.COPPER_DATES if start <= d <= end
            ]
        )

        # (1) Real yfinance PriceHistory parsing a Yahoo 403 Forbidden payload wraps it in
        #     YFPricesMissingError('... (Yahoo error = "Forbidden")'). Verify directly against
        #     real yfinance.Ticker.history (plus status_code=403 wrapper)!
        forbidden_payload = {
            "chart": {
                "result": None,
                "error": {"code": "Unauthorized", "description": "Forbidden"},
            }
        }
        fake_resp = SimpleNamespace(
            status_code=403,
            text='{"chart":{"result":null,"error":{"code":"Unauthorized","description":"Forbidden"}}}',
            json=lambda: forbidden_payload,
            raise_for_status=lambda: None,
        )
        ticker = yf.Ticker("HGZ26.CMX")
        # Lazy history construction also looks up the timezone on a cold cache.
        # Let history() construct it inside the offline boundary.
        with patch.object(ticker._data, "get", return_value=fake_resp), \
                patch.object(ticker._data, "cache_get", return_value=fake_resp), \
                patch.object(ticker, "_get_ticker_tz", return_value="America/New_York"):
            with pytest.raises(YFPricesMissingError) as exc_info:
                ticker.history(start="2026-10-01", end="2026-10-23", interval="1d", raise_errors=True)
        real_exc = exc_info.value

        # Also verify the status_code=403 YFPricesMissingError shape produced by yfinance 1.1.0.
        status_403_exc = YFPricesMissingError("GCZ26.CMX", " (1d 2026-10-01 -> 2026-10-23)(Yahoo status_code = 403)")

        def _raise_real_403(symbol, *, start, end, timeout=None):
            requested_symbols.append(symbol)
            if symbol == "HGZ26.CMX":
                raise real_exc
            if symbol == "GCZ26.CMX":
                raise status_403_exc
            if symbol in {"HG=F", "GC=F"}:
                raise AssertionError(f"Permission-denied YFPricesMissingError must NEVER trigger {symbol} fallback")
            return None

        fetcher = CrossAssetFetcher(timeout_seconds=8.0)
        with _patch_yf({}), \
                patch("data_provider.commodity_sessions._get_exchange_calendar", return_value=cal), \
                patch.object(CrossAssetFetcher, "_fetch_yf_commodity_history", new=staticmethod(_raise_real_403)):
            snap = fetcher.fetch_market_snapshot("cn", TRADE_DATE, cutoff_at=self.POST_CLOSE_CUTOFF)

        copper = snap["commodities"]["COPPER"]
        assert copper.status == "error"
        assert copper.error == "permission_denied"
        assert copper.symbol == "HGZ26.CMX"
        assert copper.series_type == "contract"
        assert copper.is_proxy is False
        assert "HG=F" not in requested_symbols

        gold = snap["commodities"]["GOLD"]
        assert gold.status == "error"
        assert gold.error == "permission_denied"
        assert gold.symbol == "GCZ26.CMX"
        assert gold.is_proxy is False
        assert "GC=F" not in requested_symbols

    def test_black_friday_2026_11_27_prevents_premature_same_day_leak_until_conservative_close(self):
        """OR-COR-e7b6a9d3 end-to-end cutoff guard on 2026-11-27 across COMEX and NYMEX."""
        pytest.importorskip("exchange_calendars")
        idx = pd.DatetimeIndex(["2026-11-24", "2026-11-25", "2026-11-27"])
        frames = {
            "HGH27.CMX": pd.DataFrame({"Close": [6.30, 6.40, 6.99]}, index=idx),
            "GCG27.CMX": pd.DataFrame({"Close": [2600.0, 2620.0, 2750.0]}, index=idx),
            "SIH27.CMX": pd.DataFrame({"Close": [30.0, 30.5, 33.0]}, index=idx),
            "CLF27.NYM": pd.DataFrame({"Close": [70.0, 71.0, 78.0]}, index=idx),
        }
        expected_nov25 = {"COPPER": 6.40, "GOLD": 2620.0, "SILVER": 30.5, "CRUDE_OIL": 71.0}
        expected_nov27 = {"COPPER": 6.99, "GOLD": 2750.0, "SILVER": 33.0, "CRUDE_OIL": 78.0}

        fetcher = CrossAssetFetcher(timeout_seconds=8.0, stale_days=2)
        with _patch_yf({}), patch.object(
            CrossAssetFetcher,
            "_fetch_yf_commodity_history",
            new=staticmethod(lambda sym, *, start, end, timeout=None: frames.get(sym)),
        ):
            for cutoff in (
                datetime(2026, 11, 27, 19, 15, tzinfo=timezone.utc),
                datetime(2026, 11, 27, 19, 20, tzinfo=timezone.utc),
                datetime(2026, 11, 27, 20, 15, tzinfo=timezone.utc),
            ):
                snap = fetcher.fetch_market_snapshot("us", date(2026, 11, 27), cutoff_at=cutoff)
                for key, nov25_val in expected_nov25.items():
                    item = snap["commodities"][key]
                    assert item.status == "ok"
                    assert item.as_of == "2026-11-25"
                    assert item.value == pytest.approx(nov25_val)
                    assert item.stale is False
                    assert item.window_1d is not None
                    assert item.window_1d.start == "2026-11-24"
                    assert item.window_1d.end == "2026-11-25"
                    assert item.window_1d.state == "comparable"
                    assert "calendar_session_mismatch" not in (item.limitations or [])

            snap_after = fetcher.fetch_market_snapshot(
                "us",
                date(2026, 11, 27),
                cutoff_at=datetime(2026, 11, 27, 22, 30, tzinfo=timezone.utc),
            )
            for key, nov27_val in expected_nov27.items():
                item = snap_after["commodities"][key]
                assert item.status == "ok"
                assert item.as_of == "2026-11-27"
                assert item.as_of_timestamp == datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc)
                assert item.value == pytest.approx(nov27_val)
                assert item.stale is False
                assert item.window_1d is not None
                assert item.window_1d.start == "2026-11-25"
                assert item.window_1d.end == "2026-11-27"
                assert item.window_1d.state == "comparable"
