# -*- coding: utf-8 -*-
"""Minimal service tests for CrossAssetContextService (Issue #1910, r2).

Covers the deterministic voting rule, fail-open behaviour, cache reuse and
disabled switch, all against a stub fetcher (no network). Sector links
(``sector_links``) are deferred to a later PR: phase 1 builds the context
with an empty link list while the contract field itself stays in place.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Dict
from unittest.mock import MagicMock, patch

import pytest

from data_provider.cross_asset_fetcher import CrossAssetFetcher
from src.schemas.cross_asset_context import (
    CROSS_ASSET_GROUPS,
    CrossAssetChangeWindow,
    CrossAssetItem,
)


@pytest.fixture(autouse=True)
def _stub_commodity_history_offline(monkeypatch):
    monkeypatch.setattr(
        CrossAssetFetcher,
        "_fetch_yf_commodity_history",
        staticmethod(lambda symbol, *, start, end, timeout=None: None),
    )
from src.services.cross_asset_context_service import (
    MIN_EFFECTIVE_VOTES,
    CrossAssetContextService,
    build_cross_asset_context,
    build_minimal_unknown_context,
    compute_risk_appetite,
)

TRADE_DATE = date(2026, 10, 22)


def _item(*, change_pct=None, value=None, status="ok", stale=False, error=None):
    return CrossAssetItem(
        status=status,
        value=value,
        change_pct=change_pct,
        source="yfinance",
        as_of="2026-10-21",
        stale=stale,
        error=error,
    )


def _snapshot(indices=None, fx=None, volatility=None) -> Dict[str, Dict[str, CrossAssetItem]]:
    return {
        "indices": indices or {},
        "fx": fx or {},
        "rates": {},
        "commodities": {},
        "crypto": {},
        "volatility": volatility or {},
    }


class _StubFetcher:
    def __init__(self, snapshot=None, exc: Exception | None = None):
        self.snapshot = snapshot or _snapshot()
        self.exc = exc
        self.calls = 0
        self.seen_markets = []

    def fetch_market_snapshot(self, market, trade_date):
        self.calls += 1
        self.seen_markets.append((market, trade_date))
        if self.exc is not None:
            raise self.exc
        return self.snapshot


class TestVotingRule:
    def test_risk_off_scenario(self):
        snapshot = _snapshot(
            indices={
                "sh000001": _item(change_pct=-1.5),
                "sh000300": _item(change_pct=-1.8),
                "sz399006": _item(change_pct=-2.2),
            },
            fx={"USDCNH": _item(change_pct=0.5)},
            volatility={"VIX": _item(value=26.5, change_pct=12.0)},
        )
        appetite, net, effective = compute_risk_appetite(snapshot)
        assert appetite == "risk_off"
        assert net <= -2
        assert effective >= MIN_EFFECTIVE_VOTES

    def test_risk_on_scenario(self):
        snapshot = _snapshot(
            indices={
                "sh000001": _item(change_pct=1.1),
                "sh000300": _item(change_pct=0.8),
                "sz399006": _item(change_pct=1.4),
            },
            fx={"USDCNH": _item(change_pct=-0.3)},
            volatility={"VIX": _item(value=14.0)},
        )
        assert compute_risk_appetite(snapshot)[0] == "risk_on"

    def test_neutral_boundary(self):
        snapshot = _snapshot(
            indices={
                "sh000001": _item(change_pct=0.8),
                "sh000300": _item(change_pct=-0.4),
            },
            fx={"USDCNH": _item(change_pct=-0.1)},
            volatility={"VIX": _item(value=15.0)},
        )
        appetite, net, _effective = compute_risk_appetite(snapshot)
        assert appetite == "neutral"
        assert -2 < net < 2

    def test_vix_levels_vote_strong_and_weak(self):
        strong = _snapshot(volatility={"VIX": _item(value=25.0)}, indices={"a": _item(change_pct=1.0)})
        weak = _snapshot(volatility={"VIX": _item(value=20.5)}, indices={"a": _item(change_pct=1.0)})
        assert compute_risk_appetite(strong)[0] == "unknown"  # 2 effective votes not enough alone
        assert compute_risk_appetite(weak)[1] == 0  # weak VIX vote (-1) + index (+1) = 0

    def test_insufficient_votes_unknown(self):
        snapshot = _snapshot(
            indices={"sh000001": _item(change_pct=1.0)},
            fx={"USDCNH": _item(change_pct=0.2)},
        )
        assert compute_risk_appetite(snapshot)[0] == "unknown"

    def test_indices_and_volatility_both_missing_unknown(self):
        snapshot = _snapshot(fx={"USDCNH": _item(change_pct=0.2), "USDHKD": _item(change_pct=0.1)})
        assert compute_risk_appetite(snapshot)[0] == "unknown"


class TestBuildContext:
    def test_full_build_off_snapshot(self):
        snapshot = _snapshot(
            indices={"sh000001": _item(change_pct=-1.5), "sh000300": _item(change_pct=-1.2)},
            fx={"USDCNH": _item(change_pct=0.6)},
            volatility={"VIX": _item(value=27.0)},
        )
        context = build_cross_asset_context(
            market="cn", trade_date=TRADE_DATE, snapshot=snapshot
        )
        assert context.schema_version == "cross-asset-v1"
        assert context.risk_appetite == "risk_off"
        assert "risk-off" in context.impact_summary
        assert "VIX" in context.impact_summary
        assert "vix_high" in context.risk_tags
        assert "usd_strength" in context.risk_tags
        # sector links are deferred to a later PR: field stays, content empty
        assert context.sector_links == []
        assert context.data_quality.indices.ok_count == 2

    def test_stale_ok_items_still_vote(self):
        snapshot = _snapshot(
            indices={
                "sh000001": _item(change_pct=-1.0, stale=True),
                "sh000300": _item(change_pct=-1.0),
                "sz399006": _item(change_pct=-1.0),
            },
            fx={"USDCNH": _item(change_pct=0.4)},
            volatility={"VIX": _item(value=26.0, stale=True)},
        )
        context = build_cross_asset_context(market="cn", trade_date=TRADE_DATE, snapshot=snapshot)
        assert context.risk_appetite == "risk_off"  # stale ok items still vote
        assert any(limitation.endswith("stale_data") for limitation in context.data_quality.limitations)


class TestFailOpen:
    def test_fetcher_exception_never_raises(self):
        service = CrossAssetContextService(fetcher=_StubFetcher(exc=RuntimeError("boom")))
        context = service.get_context("cn", TRADE_DATE, "600519")
        assert context.risk_appetite == "unknown"
        assert context.data_quality.limitations
        assert "RuntimeError" in context.data_quality.limitations[0]

    def test_minimal_unknown_context(self):
        context = build_minimal_unknown_context(market="hk", trade_date=TRADE_DATE, reason="x")
        assert context.market == "hk"
        assert context.risk_appetite == "unknown"
        assert "暂不可用" in context.impact_summary

    def test_bad_inputs_still_fail_open(self):
        service = CrossAssetContextService(fetcher=_StubFetcher())
        context = service.get_context("mars", "not-a-date")
        assert context.risk_appetite == "unknown"
        assert context.market == "cn"  # normalized, never raises


class TestCacheAndSwitch:
    def test_same_market_day_hits_cache_once(self):
        fetcher = _StubFetcher()
        service = CrossAssetContextService(fetcher=fetcher)
        first = service.get_context("cn", TRADE_DATE, "600519")
        second = service.get_context("cn", TRADE_DATE, "000001")
        assert fetcher.calls == 1
        assert first is not second
        assert first.stock_linkage_evaluated is True
        assert second.stock_linkage_evaluated is True
        assert first.risk_appetite == second.risk_appetite
        assert first.indices == second.indices

    def test_different_market_or_date_refetches(self):
        fetcher = _StubFetcher()
        service = CrossAssetContextService(fetcher=fetcher)
        service.get_context("cn", TRADE_DATE)
        service.get_context("hk", TRADE_DATE)
        service.get_context("cn", date(2026, 10, 23))
        assert fetcher.calls == 3

    def test_disabled_switch_returns_unknown_context(self):
        fetcher = _StubFetcher()
        config = SimpleNamespace(cross_asset_context_enabled=False)
        service = CrossAssetContextService(fetcher=fetcher, config=config)
        context = service.get_context("cn", TRADE_DATE)
        assert fetcher.calls == 0
        assert context.risk_appetite == "unknown"
        assert "disabled" in context.data_quality.limitations[0]

    def test_enabled_switch_fetches(self):
        config = SimpleNamespace(cross_asset_context_enabled=True)
        fetcher = _StubFetcher()
        service = CrossAssetContextService(fetcher=fetcher, config=config)
        context = service.get_context("us", TRADE_DATE)
        assert fetcher.calls == 1
        assert context.market == "us"

    def test_unknown_market_normalized(self):
        fetcher = _StubFetcher()
        service = CrossAssetContextService(fetcher=fetcher)
        service.get_context("CN", TRADE_DATE)
        assert fetcher.seen_markets[0][0] == "cn"


class TestManagedFetcherConfigReload:
    """Runtime config reload must reach the service-managed fetcher.

    PR #2428 review blocker OR-COR-cross-asset-config-reload: the process-wide
    service kept the first CrossAssetFetcher forever, so editing
    CROSS_ASSET_CONTEXT_TIMEOUT_SECONDS / CROSS_ASSET_CONTEXT_STALE_DAYS via
    the Web settings page (or the schedule config reload) never took effect
    until a process restart.
    """

    @staticmethod
    def _config(timeout_seconds, stale_days):
        return SimpleNamespace(
            cross_asset_context_enabled=True,
            cross_asset_context_timeout_seconds=timeout_seconds,
            cross_asset_context_stale_days=stale_days,
        )

    @staticmethod
    def _patch_fetcher_factory(created):
        def _factory(**kwargs):
            fetcher = _StubFetcher()
            fetcher.params = (kwargs["timeout_seconds"], kwargs["stale_days"])
            created.append(fetcher)
            return fetcher

        return patch(
            "data_provider.cross_asset_fetcher.CrossAssetFetcher",
            side_effect=_factory,
        )

    def test_settings_change_rebuilds_managed_fetcher(self):
        created = []
        service = CrossAssetContextService()

        with self._patch_fetcher_factory(created):
            service.get_context("cn", TRADE_DATE, config=self._config(8, 2))
            # different trade_date bypasses the per-(market, day) context cache
            service.get_context("cn", date(2026, 10, 23), config=self._config(1, 30))

        assert [fetcher.params for fetcher in created] == [(8, 2), (1, 30)]

    def test_unchanged_settings_reuse_managed_fetcher(self):
        created = []
        service = CrossAssetContextService()

        with self._patch_fetcher_factory(created):
            service.get_context("cn", TRADE_DATE, config=self._config(8, 2))
            service.get_context("cn", date(2026, 10, 23), config=self._config(8, 2))

        assert len(created) == 1

    def test_injected_fetcher_is_never_replaced(self):
        fetcher = _StubFetcher()
        service = CrossAssetContextService(fetcher=fetcher)
        created = []

        with self._patch_fetcher_factory(created):
            service.get_context("cn", TRADE_DATE, config=self._config(8, 2))
            service.get_context("cn", date(2026, 10, 23), config=self._config(1, 30))

        assert created == []
        assert fetcher.calls == 2

    def test_real_config_env_change_reaches_managed_fetcher(self, monkeypatch):
        """Project convention (monkeypatch.setenv + Config reload): a real
        Config re-parsed from edited env vars must drive the next fetch."""
        from src.config import Config

        created = []
        service = CrossAssetContextService()

        with patch("src.config.setup_env"), \
             patch.object(Config, "_parse_litellm_yaml", return_value=[]), \
             patch.object(Config, "_parse_stock_email_groups", return_value=[]):
            # the opt-in default is False: a real Config must explicitly
            # enable the feature for the managed-fetcher path to run at all
            monkeypatch.setenv("CROSS_ASSET_CONTEXT_ENABLED", "true")
            monkeypatch.setenv("CROSS_ASSET_CONTEXT_TIMEOUT_SECONDS", "8")
            monkeypatch.setenv("CROSS_ASSET_CONTEXT_STALE_DAYS", "2")
            with self._patch_fetcher_factory(created):
                service.get_context("cn", TRADE_DATE, config=Config._load_from_env())

                monkeypatch.setenv("CROSS_ASSET_CONTEXT_TIMEOUT_SECONDS", "1")
                monkeypatch.setenv("CROSS_ASSET_CONTEXT_STALE_DAYS", "30")
                with patch.dict(os.environ, {}, clear=False):
                    fresh_config = Config._load_from_env()
                service.get_context(
                    "cn", date(2026, 10, 23), config=fresh_config
                )

        assert [fetcher.params for fetcher in created] == [(8, 2), (1, 30)]


class TestNonFiniteSnapshotSanitization:
    """OR-COR-be3a04e3 — non-finite values must be excluded BEFORE voting,
    summary, quality stats and caching, not merely at render time.

    Reported scenario: yfinance returns three US indices, two close 100->101
    and one 100->+inf. ``dropna()`` keeps +inf, so the item used to become
    ``status="ok"`` / ``value=inf`` / ``change_pct=inf``: a third valid vote
    that flipped ``unknown`` into ``risk_on`` while quality stats still
    reported three successes, the prompt showed an "inf" summary line and the
    poisoned result was cached per (market, date).
    """

    def _dirty_us_snapshot(self):
        return _snapshot(
            indices={
                "SPX": _item(value=101.0, change_pct=1.0),
                "IXIC": _item(value=101.0, change_pct=0.8),
                "DJI": _item(value=float("inf"), change_pct=float("inf")),
            },
            volatility={"VIX": _item(value=14.0, change_pct=1.0)},
        )

    def test_inf_index_item_cannot_vote_and_is_marked_invalid(self):
        snapshot = self._dirty_us_snapshot()
        context = build_cross_asset_context(
            market="us", trade_date=TRADE_DATE, snapshot=snapshot
        )

        # two finite votes only: below MIN_EFFECTIVE_VOTES -> unknown
        assert context.risk_appetite == "unknown"  # was "risk_on" before the fix
        bad = context.indices["DJI"]
        assert bad.status == "error"
        assert bad.error == "non_finite_value"
        assert bad.value is None
        assert bad.change_pct is None
        # the ok items survive untouched
        assert context.indices["SPX"].status == "ok"

    def test_quality_counts_invalid_item_as_error_not_ok(self):
        snapshot = self._dirty_us_snapshot()
        context = build_cross_asset_context(
            market="us", trade_date=TRADE_DATE, snapshot=snapshot
        )

        quality = context.data_quality.indices
        assert quality.ok_count == 2  # was 3 before the fix
        assert quality.item_count == 3
        assert quality.error is not None
        assert "non_finite_value" in quality.error

    def test_summary_and_tags_exclude_non_finite(self):
        snapshot = self._dirty_us_snapshot()
        context = build_cross_asset_context(
            market="us", trade_date=TRADE_DATE, snapshot=snapshot
        )

        assert "inf" not in context.impact_summary  # was "道琼斯指数 inf(+inf%)"
        assert "inf" not in ",".join(context.risk_tags)

    def test_inf_vix_does_not_vote_or_tag(self):
        snapshot = _snapshot(
            indices={
                "SPX": _item(change_pct=1.0),
                "IXIC": _item(change_pct=0.8),
            },
            volatility={
                "VIX": _item(value=float("inf"), change_pct=float("inf"))
            },
        )
        context = build_cross_asset_context(
            market="us", trade_date=TRADE_DATE, snapshot=snapshot
        )

        # inf used to read as a -2 VIX vote and a vix_high tag
        assert context.risk_appetite == "unknown"  # was "neutral" before the fix
        assert "vix_high" not in context.risk_tags
        assert "vix_elevated" not in context.risk_tags
        assert context.volatility["VIX"].status == "error"
        assert context.volatility["VIX"].error == "non_finite_value"

    def test_service_caches_sanitized_context(self):
        fetcher = _StubFetcher(snapshot=self._dirty_us_snapshot())
        config = SimpleNamespace(cross_asset_context_enabled=True)
        service = CrossAssetContextService(fetcher=fetcher, config=config)

        first = service.get_context("us", TRADE_DATE)
        second = service.get_context("us", TRADE_DATE)

        assert fetcher.calls == 1  # second read served from cache
        assert first is second
        assert first.risk_appetite == "unknown"
        # the CACHED context must be the sanitized one, not the poisoned one
        assert first.indices["DJI"].status == "error"
        assert first.data_quality.indices.ok_count == 2


class TestCalmVixRatesAndInverseFxVoting:
    """Issue #1910 vote-deadlock fix: calm/falling VIX, extreme 10Y yield moves,
    and XXXUSD FX pairs cast directionally consistent votes."""

    def test_calm_declining_vix_and_sharp_vix_drop_cast_positive_vote(self):
        calm_drop = _snapshot(
            indices={"a": _item(change_pct=0.8), "b": _item(change_pct=0.6)},
            volatility={"VIX": _item(value=14.2, change_pct=-2.5)},
        )
        appetite, net, effective = compute_risk_appetite(calm_drop)
        assert appetite == "risk_on"
        assert net == 3
        assert effective == 3

        vol_crush = _snapshot(
            indices={"a": _item(change_pct=0.9), "b": _item(change_pct=0.4)},
            volatility={"VIX": _item(value=18.4, change_pct=-6.0)},
        )
        appetite_crush, net_crush, effective_crush = compute_risk_appetite(vol_crush)
        assert appetite_crush == "risk_on"
        assert net_crush == 3
        assert effective_crush == 3

    def test_extreme_rates_moves_vote_and_respect_vix_stress(self):
        yield_surge = {
            "indices": {"a": _item(change_pct=-0.9), "b": _item(change_pct=-1.1)},
            "fx": {},
            "rates": {"US10Y": _item(value=4.45, change_pct=1.8)},
            "commodities": {},
            "crypto": {},
            "volatility": {"VIX": _item(value=17.5, change_pct=1.2)},
        }
        context = build_cross_asset_context(
            market="us", trade_date=TRADE_DATE, snapshot=yield_surge
        )
        assert context.risk_appetite == "risk_off"
        assert "rates_surge" in context.risk_tags

        # During VIX stress (>= 20), falling 10Y yields reflect flight-to-safety, not risk-on relief
        flight_to_safety = {
            "indices": {"a": _item(change_pct=-1.0), "b": _item(change_pct=-0.8)},
            "fx": {},
            "rates": {"US10Y": _item(value=3.95, change_pct=-2.2)},
            "commodities": {},
            "crypto": {},
            "volatility": {"VIX": _item(value=22.0, change_pct=8.0)},
        }
        appetite, net, effective = compute_risk_appetite(flight_to_safety)
        assert appetite == "risk_off"
        assert net == -3
        assert effective == 3

    def test_audusd_and_eurusd_normalize_usd_strength_direction(self):
        # AUDUSD falling (-1.1%) means USD stronger / AUD weaker -> risk-off (-1) + usd_strength tag
        aud_weak = _snapshot(
            indices={"AXJO": _item(change_pct=-0.8), "SPX": _item(change_pct=-0.9)},
            fx={"AUDUSD": _item(value=0.65, change_pct=-1.1)},
            volatility={"VIX": _item(value=18.0, change_pct=2.0)},
        )
        off_ctx = build_cross_asset_context(
            market="au", trade_date=TRADE_DATE, snapshot=aud_weak
        )
        assert off_ctx.risk_appetite == "risk_off"
        assert "usd_strength" in off_ctx.risk_tags

        # AUDUSD rising (+0.9%) means AUD stronger / USD weaker -> risk-on (+1), no usd_strength tag
        aud_strong = _snapshot(
            indices={"AXJO": _item(change_pct=0.8), "SPX": _item(change_pct=0.9)},
            fx={"AUDUSD": _item(value=0.67, change_pct=0.9)},
            volatility={"VIX": _item(value=17.0, change_pct=0.5)},
        )
        on_ctx = build_cross_asset_context(
            market="au", trade_date=TRADE_DATE, snapshot=aud_strong
        )
        assert on_ctx.risk_appetite == "risk_on"
        assert "usd_strength" not in on_ctx.risk_tags


class TestSevenMarketsVoteSufficiency:
    """Actual CrossAssetFetcher symbol maps for all 7 markets must break out of
    the former ``max_possible_votes <= 2 < MIN_EFFECTIVE_VOTES`` deadlock even
    when VIX (< 20, mildly up) and US10Y (mild move) cast zero votes."""

    @pytest.mark.parametrize("market", ["cn", "hk", "us", "jp", "kr", "tw", "au"])
    def test_configured_fetcher_reaches_risk_on_and_risk_off_under_calm_vix(self, market):
        from data_provider.cross_asset_fetcher import CrossAssetFetcher

        inverse_fx_symbols = {"AUDUSD=X", "EURUSD=X"}

        def _risk_on_yf(symbol: str, trade_date=None):
            # Simulate CHA50CFD missing on Yahoo so CN still proves sufficiency via live proxies
            if symbol == "CHA50CFD":
                return None
            if symbol == "^VIX":
                return (TRADE_DATE, 17.2, 17.0)  # calm VIX ticking up -> 0 votes
            if symbol == "^TNX":
                return (TRADE_DATE, 4.20, 4.19)  # mild +0.24% -> 0 votes
            if symbol in inverse_fx_symbols:
                return (TRADE_DATE, 1.05, 1.04)  # local currency stronger -> +1
            if symbol.endswith("=X") or symbol == "DX-Y.NYB":
                return (TRADE_DATE, 100.0, 101.0)  # USD weaker -> +1
            return (TRADE_DATE, 102.0, 100.0)  # equity index up -> +1

        def _risk_off_yf(symbol: str, trade_date=None):
            if symbol == "CHA50CFD":
                return None
            if symbol == "^VIX":
                return (TRADE_DATE, 18.5, 18.0)  # still < 20 -> 0 votes
            if symbol == "^TNX":
                return (TRADE_DATE, 4.20, 4.19)  # mild -> 0 votes
            if symbol in inverse_fx_symbols:
                return (TRADE_DATE, 1.03, 1.05)  # local currency weaker / USD stronger -> -1
            if symbol.endswith("=X") or symbol == "DX-Y.NYB":
                return (TRADE_DATE, 102.0, 100.0)  # USD stronger -> -1
            return (TRADE_DATE, 98.0, 100.0)  # equity index down -> -1

        fetcher = CrossAssetFetcher()
        with patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_risk_on_yf)):
            on_snapshot = fetcher.fetch_market_snapshot(market, TRADE_DATE)
        on_appetite, _on_net, on_effective = compute_risk_appetite(on_snapshot)
        assert on_effective >= MIN_EFFECTIVE_VOTES
        assert on_appetite == "risk_on"

        with patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_risk_off_yf)):
            off_snapshot = fetcher.fetch_market_snapshot(market, TRADE_DATE)
        off_appetite, _off_net, off_effective = compute_risk_appetite(off_snapshot)
        assert off_effective >= MIN_EFFECTIVE_VOTES
        assert off_appetite == "risk_off"


class TestOpenReviewCrossAssetRegressions:
    """Regressions for OpenReview blockers OR-COR-8ef86848 and OR-COR-aeb09096/db8fd5c9."""

    def test_falling_rates_does_not_vote_risk_on_when_vix_is_missing(self):
        """OR-COR-8ef86848: AU snapshot with ASX 200 + AORD up, VIX/FX/SPX missing,
        and US10Y falling from 4.20 -> 4.10 (-2.38%) must NOT cast a decisive
        rates risk-on vote without observed non-stressed VIX."""
        from data_provider.cross_asset_fetcher import CrossAssetFetcher

        def _make_seam(vix_series):
            def _seam(symbol: str, trade_date=None, *, timeout=None):
                if symbol == "^AXJO":
                    return (TRADE_DATE, 8200.0, 8100.0)
                if symbol == "^AORD":
                    return (TRADE_DATE, 8450.0, 8350.0)
                if symbol == "^TNX":
                    return (TRADE_DATE, 4.10, 4.20)  # -2.38% <= -1.5%
                if symbol == "^VIX":
                    return vix_series
                return None  # FX (AUDUSD=X) and ^GSPC missing

            return _seam

        cfg = SimpleNamespace(cross_asset_context_enabled=True)

        # Case 1: VIX missing -> rates drop cannot corroborate risk-on -> 2 votes -> unknown
        svc_missing = CrossAssetContextService(fetcher=CrossAssetFetcher(), config=cfg)
        with patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_make_seam(None))):
            ctx_missing = svc_missing.get_context("au", TRADE_DATE)
        assert ctx_missing.risk_appetite == "unknown"
        assert "volatility:no_ok_data" in ctx_missing.data_quality.limitations

        # Case 2: VIX stressed (26) -> VIX casts -2, rates drop casts 0 -> net 0 -> neutral
        svc_stressed = CrossAssetContextService(fetcher=CrossAssetFetcher(), config=cfg)
        with patch.object(
            CrossAssetFetcher,
            "_fetch_yf_series",
            new=staticmethod(_make_seam((TRADE_DATE, 26.0, 24.0))),
        ):
            ctx_stressed = svc_stressed.get_context("au", TRADE_DATE)
        assert ctx_stressed.risk_appetite == "neutral"

        # Case 3: VIX observed and calm (16.5, non-voting itself) -> rates drop corroborated -> risk_on
        svc_calm = CrossAssetContextService(fetcher=CrossAssetFetcher(), config=cfg)
        with patch.object(
            CrossAssetFetcher,
            "_fetch_yf_series",
            new=staticmethod(_make_seam((TRADE_DATE, 16.5, 16.4))),
        ):
            ctx_calm = svc_calm.get_context("au", TRADE_DATE)
        assert ctx_calm.risk_appetite == "risk_on"

    def test_service_caches_risk_on_not_timeout_unknown_when_fx_stalls(self):
        """OR-COR-aeb09096 / OR-COR-db8fd5c9 end-to-end through CrossAssetContextService."""
        from data_provider.cross_asset_fetcher import CrossAssetFetcher

        clock = [2000.0]

        def _fake_monotonic() -> float:
            return clock[0]

        def _seam(symbol: str, trade_date=None, *, timeout=None):
            if symbol == "DX-Y.NYB":
                clock[0] += 8.1
                return None
            clock[0] += 0.05
            if symbol == "^VIX":
                return (TRADE_DATE, 17.2, 17.0)
            if symbol == "^TNX":
                return (TRADE_DATE, 4.20, 4.19)
            return (TRADE_DATE, 102.0, 100.0)

        cfg = SimpleNamespace(
            cross_asset_context_enabled=True,
            cross_asset_context_timeout_seconds=8,
            cross_asset_context_stale_days=2,
        )
        service = CrossAssetContextService(config=cfg)
        with patch("data_provider.cross_asset_fetcher.time.monotonic", side_effect=_fake_monotonic), \
                patch.object(CrossAssetFetcher, "_fetch_yf_series", new=staticmethod(_seam)):
            first = service.get_context("us", TRADE_DATE)
            second = service.get_context("us", TRADE_DATE)

        assert first is second
        assert first.risk_appetite == "risk_on"
        assert first.data_quality.indices.ok_count == 3

    def test_impact_summary_retains_decisive_rates_signal_alongside_vix_and_two_indices(self):
        snapshot = {
            "indices": {
                "SPX": _item(value=5800.0, change_pct=-0.8),
                "IXIC": _item(value=18200.0, change_pct=-1.2),
            },
            "fx": {"DXY": _item(value=105.0, change_pct=0.2)},
            "rates": {"US10Y": _item(value=4.55, change_pct=2.4)},
            "commodities": {},
            "crypto": {},
            "volatility": {"VIX": _item(value=17.5, change_pct=0.5)},
        }
        ctx = build_cross_asset_context(market="us", trade_date=TRADE_DATE, snapshot=snapshot)
        assert ctx.risk_appetite == "risk_off"
        assert "VIX" in ctx.impact_summary
        assert "US10Y" in ctx.impact_summary or "4.55" in ctx.impact_summary


class TestIssue2823ServiceHardening:
    def test_commodities_never_affect_risk_appetite_votes_summary_or_tags(self):
        base_snapshot = {
            "indices": {
                "SPX": _item(value=5800.0, change_pct=0.5),
                "IXIC": _item(value=18500.0, change_pct=0.8),
            },
            "fx": {"DXY": _item(value=104.0, change_pct=-0.4)},
            "rates": {"US10Y": _item(value=4.20, change_pct=0.1)},
            "commodities": {},
            "crypto": {},
            "volatility": {"VIX": _item(value=15.0, change_pct=-1.0)},
        }
        extreme_commodities = {
            "COPPER": CrossAssetItem(
                status="ok",
                value=6.4,
                change_pct=-50.0,
                change_5d_pct=-60.0,
                source="yfinance",
                as_of="2026-10-22",
                window_1d=CrossAssetChangeWindow(start="2026-10-21", end="2026-10-22", state="comparable"),
                window_5d=CrossAssetChangeWindow(start="2026-10-15", end="2026-10-22", state="comparable"),
            ),
            "CRUDE_OIL": CrossAssetItem(
                status="ok",
                value=95.0,
                change_pct=50.0,
                change_5d_pct=80.0,
                source="yfinance",
                as_of="2026-10-22",
                window_1d=CrossAssetChangeWindow(start="2026-10-21", end="2026-10-22", state="comparable"),
                window_5d=CrossAssetChangeWindow(start="2026-10-15", end="2026-10-22", state="comparable"),
            ),
        }
        with_comm = {**base_snapshot, "commodities": extreme_commodities}

        assert compute_risk_appetite(base_snapshot) == compute_risk_appetite(with_comm)
        ctx_base = build_cross_asset_context(market="us", trade_date=TRADE_DATE, snapshot=base_snapshot)
        ctx_comm = build_cross_asset_context(market="us", trade_date=TRADE_DATE, snapshot=with_comm)
        assert ctx_base.risk_appetite == ctx_comm.risk_appetite
        assert ctx_base.impact_summary == ctx_comm.impact_summary
        assert ctx_base.risk_tags == ctx_comm.risk_tags

    def test_switch_toggle_both_directions_never_pollutes_cache(self):
        from datetime import datetime, timezone

        calls = []

        class _StubFetcher:
            def fetch_market_snapshot(self, market, trade_date, *, cutoff_at=None):
                calls.append((market, trade_date, cutoff_at))
                return {
                    "indices": {"SPX": _item(value=5800.0, change_pct=1.0), "IXIC": _item(value=18500.0, change_pct=1.0), "DJI": _item(value=43000.0, change_pct=1.0)},
                    "fx": {},
                    "rates": {},
                    "commodities": {},
                    "crypto": {},
                    "volatility": {"VIX": _item(value=14.0, change_pct=-2.0)},
                }

        cfg_on = SimpleNamespace(cross_asset_context_enabled=True, cross_asset_context_timeout_seconds=8, cross_asset_context_stale_days=2)
        cfg_off = SimpleNamespace(cross_asset_context_enabled=False, cross_asset_context_timeout_seconds=8, cross_asset_context_stale_days=2)
        cutoff = datetime(2026, 10, 22, 22, 0, tzinfo=timezone.utc)

        # Direction 1: enabled -> disabled must NOT return cached enabled data.
        svc1 = CrossAssetContextService(fetcher=_StubFetcher())
        enabled_ctx = svc1.get_context("us", TRADE_DATE, config=cfg_on, cutoff_at=cutoff)
        disabled_ctx = svc1.get_context("us", TRADE_DATE, config=cfg_off, cutoff_at=cutoff)
        assert enabled_ctx.risk_appetite == "risk_on"
        assert disabled_ctx.risk_appetite == "unknown"
        assert any("disabled" in lim for lim in disabled_ctx.data_quality.limitations)

        # Direction 2: disabled -> enabled must NOT return cached disabled context.
        svc2 = CrossAssetContextService(fetcher=_StubFetcher())
        off_first = svc2.get_context("us", TRADE_DATE, config=cfg_off, cutoff_at=cutoff)
        on_second = svc2.get_context("us", TRADE_DATE, config=cfg_on, cutoff_at=cutoff)
        assert off_first.risk_appetite == "unknown"
        assert on_second.risk_appetite == "risk_on"
        assert len(calls) == 2

    def test_cross_cutoff_cache_isolation_and_concurrent_inflight_dedup(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime, timezone

        fetch_events = []
        gate = threading.Event()
        started = threading.Event()

        class _CutoffFetcher:
            def fetch_market_snapshot(self, market, trade_date, *, cutoff_at=None):
                fetch_events.append(cutoff_at)
                if cutoff_at == datetime(2026, 10, 22, 22, 0, tzinfo=timezone.utc):
                    started.set()
                    gate.wait(timeout=5.0)
                    price = 6.40
                    as_of_ts = datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc)
                else:
                    price = 6.58
                    as_of_ts = datetime(2026, 10, 21, 21, 0, tzinfo=timezone.utc)
                return {
                    "indices": {},
                    "fx": {},
                    "rates": {},
                    "commodities": {
                        "COPPER": CrossAssetItem(
                            status="ok",
                            value=price,
                            source="yfinance",
                            as_of=as_of_ts.date().isoformat(),
                            as_of_timestamp=as_of_ts,
                        )
                    },
                    "crypto": {},
                    "volatility": {},
                }

        cfg = SimpleNamespace(cross_asset_context_enabled=True, cross_asset_context_timeout_seconds=8, cross_asset_context_stale_days=2)
        svc = CrossAssetContextService(fetcher=_CutoffFetcher(), config=cfg)
        late_cutoff = datetime(2026, 10, 22, 22, 0, tzinfo=timezone.utc)
        early_cutoff = datetime(2026, 10, 22, 7, 30, tzinfo=timezone.utc)

        # Concurrent identical frozen cutoff deduplicates to ONE fetch.
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(svc.get_context, "cn", TRADE_DATE, cutoff_at=late_cutoff) for _ in range(4)]
            assert started.wait(timeout=5.0)
            gate.set()
            results = [f.result(timeout=5.0) for f in futs]

        assert len(fetch_events) == 1
        assert all(r.commodities["COPPER"].value == pytest.approx(6.40) for r in results)

        # Earlier cutoff on the SAME day must NEVER read the later cached snapshot!
        early_ctx = svc.get_context("cn", TRADE_DATE, cutoff_at=early_cutoff)
        assert early_ctx.commodities["COPPER"].value == pytest.approx(6.58)
        assert early_ctx.commodities["COPPER"].as_of == "2026-10-21"
        assert len(fetch_events) == 2

        # Naive cutoff degrades fail-open without fetching.
        naive_ctx = svc.get_context("cn", TRADE_DATE, cutoff_at=datetime(2026, 10, 22, 15, 30))
        assert naive_ctx.risk_appetite == "unknown"
        assert any("naive_cutoff_at_rejected" in lim for lim in naive_ctx.data_quality.limitations)
        assert len(fetch_events) == 2

    def test_commodity_non_finite_5d_sanitization_and_quality_limitations(self):
        snapshot = {
            "indices": {},
            "fx": {},
            "rates": {},
            "commodities": {
                "COPPER": CrossAssetItem(
                    status="ok",
                    value=6.40,
                    change_pct=-2.74,
                    change_5d_pct=float("inf"),
                    source="yfinance",
                    as_of="2026-10-22",
                    window_1d=CrossAssetChangeWindow(start="2026-10-21", end="2026-10-22", state="comparable"),
                    window_5d=CrossAssetChangeWindow(start="2026-10-15", end="2026-10-22", state="comparable"),
                ),
                "GOLD": CrossAssetItem(
                    status="ok",
                    value=2650.0,
                    series_type="continuous",
                    is_proxy=True,
                    source="yfinance",
                    as_of="2026-10-22",
                    window_1d=CrossAssetChangeWindow(end="2026-10-22", state="continuous_roll_unknown"),
                    window_5d=CrossAssetChangeWindow(end="2026-10-22", state="continuous_roll_unknown"),
                ),
            },
            "crypto": {},
            "volatility": {},
        }
        ctx = build_cross_asset_context(market="cn", trade_date=TRADE_DATE, snapshot=snapshot)
        cu = ctx.commodities["COPPER"]
        assert cu.status == "ok"
        assert cu.value == pytest.approx(6.40)
        assert cu.change_pct == pytest.approx(-2.74)
        assert cu.change_5d_pct is None
        assert cu.window_5d.state == "non_finite_value"
        assert ctx.data_quality.commodities.ok_count == 2
        assert "commodities:COPPER:5d:non_finite_value" in ctx.data_quality.limitations
        assert "commodities:GOLD:continuous_roll_unknown" in ctx.data_quality.limitations

    def test_fresh_future_timestamp_rejected_before_caching_and_contradictory_metadata_suppressed(self):
        from datetime import datetime, timedelta, timezone

        cutoff = datetime(2026, 10, 22, 7, 30, tzinfo=timezone.utc)

        class _LeakyFetcher:
            def fetch_market_snapshot(self, market, trade_date, *, cutoff_at=None):
                return {
                    "indices": {},
                    "fx": {},
                    "rates": {},
                    "commodities": {
                        "COPPER": CrossAssetItem(
                            status="ok",
                            symbol="HGZ26.CMX",
                            value=6.99,
                            change_pct=5.0,
                            source="yfinance",
                            as_of="2026-10-22",
                            as_of_timestamp=datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc),  # AFTER cutoff!
                        ),
                        "GOLD": CrossAssetItem(
                            status="ok",
                            symbol="GC=F",
                            series_type="contract",
                            value=2650.0,
                            change_pct=50.0,
                            change_5d_pct=80.0,
                            source="yfinance",
                            as_of="2026-10-21",
                            as_of_timestamp=datetime(2026, 10, 21, 21, 0, tzinfo=timezone.utc),
                            limitations=["missing_latest_session"],
                            window_1d=CrossAssetChangeWindow(
                                start="2026-10-20",
                                end="2026-10-21",
                                state="comparable",
                                rollover_detected=True,  # contradictory!
                            ),
                            window_5d=CrossAssetChangeWindow(
                                start="2026-10-14",
                                end="2026-10-21",
                                state="comparable",
                                start_contract_month="2026-10",
                                end_contract_month="2026-12",  # mismatched months!
                            ),
                        ),
                    },
                    "crypto": {},
                    "volatility": {},
                }

        cfg = SimpleNamespace(cross_asset_context_enabled=True, cross_asset_context_timeout_seconds=8, cross_asset_context_stale_days=2)
        svc = CrossAssetContextService(fetcher=_LeakyFetcher(), config=cfg)
        ctx = svc.get_context("cn", TRADE_DATE, cutoff_at=cutoff)

        # Future Copper rejected before caching; healthy Gold sibling preserved but contradictory returns cleared!
        assert ctx.commodities["COPPER"].status == "error"
        assert ctx.commodities["COPPER"].error == "future_timestamp_rejected"
        assert ctx.commodities["COPPER"].value is None
        assert ctx.commodities["GOLD"].status == "ok"
        assert ctx.commodities["GOLD"].value == pytest.approx(2650.0)
        assert ctx.commodities["GOLD"].change_pct is None
        assert ctx.commodities["GOLD"].change_5d_pct is None
        assert "commodities:GOLD:missing_latest_session" in ctx.data_quality.limitations

        # Direct build_cross_asset_context rejects naive cutoff_at.
        with pytest.raises(ValueError, match="timezone"):
            build_cross_asset_context(
                market="cn",
                trade_date=TRADE_DATE,
                snapshot={"indices": {}, "fx": {}, "rates": {}, "commodities": {}, "crypto": {}, "volatility": {}},
                cutoff_at=datetime(2026, 10, 22, 15, 30),
            )

        # Out-of-range cutoff degrades fail-open without OverflowError.
        extreme = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=1)))
        extreme_ctx = svc.get_context("cn", TRADE_DATE, cutoff_at=extreme)
        assert extreme_ctx.risk_appetite == "unknown"

    def test_api_task_queue_batch_shares_one_frozen_reference_time(self):
        from concurrent.futures import Future
        from src.services.task_queue import AnalysisTaskQueue

        class _CapturingExecutor:
            def __init__(self) -> None:
                self.calls = []

            def submit(self, fn, *args, **kwargs):
                self.calls.append((fn, args, kwargs))
                fut = Future()
                fut.set_result(None)
                return fut

        queue = AnalysisTaskQueue.__new__(AnalysisTaskQueue)
        queue._initialized = False
        queue.__init__(max_workers=2)
        executor = _CapturingExecutor()
        queue._executor = executor

        accepted, duplicates = queue.submit_tasks_batch(["600519", "000858"], notify=False)
        assert len(accepted) == 2
        assert duplicates == []
        assert len(executor.calls) == 2

        ref_0 = accepted[0].cross_asset_reference_time
        ref_1 = accepted[1].cross_asset_reference_time
        assert ref_0 is ref_1
        assert ref_0 is not None
        assert ref_0.tzinfo is not None
        assert "cross_asset_reference_time" not in accepted[0].to_dict()
        assert "reference_time" not in accepted[0].to_dict()

        seen_refs = []
        seen_current = []
        service_stub = SimpleNamespace(
            analyze_stock=lambda **kwargs: (
                seen_refs.append(kwargs.get("cross_asset_reference_time")),
                seen_current.append(kwargs.get("current_time")),
                {"stock_name": "Test"},
            )[2],
            last_error=None,
        )
        with patch("src.services.analysis_service.AnalysisService", return_value=service_stub):
            for fn, args, kwargs in executor.calls:
                fn(*args, **kwargs)

        assert seen_refs == [ref_0, ref_0]
        assert seen_current == [None, None]

    @pytest.mark.parametrize("cross_asset_enabled", [False, True])
    def test_queue_delay_across_cn_close_preserves_execution_time_stock_analysis(
        self,
        cross_asset_enabled: bool,
    ):
        """OR-COR-4162131f: Submitting at 14:55 CST and executing at 15:05 CST must keep
        stock analysis (market phase, effective daily bar, resume target date) anchored
        to execution time (15:05 post-close -> 2026-10-22), even when cross_asset_reference_time
        is frozen to submission time (14:55).
        """
        from src.core.pipeline import StockAnalysisPipeline
        from src.core.trading_calendar import build_market_phase_context, get_effective_trading_date
        from src.services.analysis_service import AnalysisService

        submit_cst = datetime(2026, 10, 22, 14, 55, tzinfo=timezone(timedelta(hours=8)))
        exec_cst = datetime(2026, 10, 22, 15, 5, tzinfo=timezone(timedelta(hours=8)))

        captured: dict = {}

        # Construct a real StockAnalysisPipeline instance exercising real process_single_stock
        # and real _resolve_resume_target_date at the 15:05 CST execution clock.
        cfg = SimpleNamespace(
            cross_asset_context_enabled=cross_asset_enabled,
            report_language="zh",
            save_context_snapshot=False,
        )
        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.config = cfg
        pipeline.query_id = "q-1"
        pipeline.trace_id = "t-1"
        pipeline.query_source = "api"
        pipeline.analysis_phase = "auto"
        pipeline.portfolio_context = None
        pipeline.progress_callback = None
        pipeline.db = MagicMock()

        def _fake_fetch_and_save(code, *, force_refresh=False, current_time=None, analysis_target=None):
            captured["fetch_current_time"] = current_time
            captured["resume_target_date"] = pipeline._resolve_resume_target_date(
                code, current_time=current_time, analysis_target=analysis_target
            )
            return True, None

        def _fake_analyze_stock(
            code,
            report_type,
            query_id="",
            current_time=None,
            analysis_target=None,
            *,
            portfolio_context=None,
            cross_asset_cutoff_at=None,
        ):
            captured["analyze_current_time"] = current_time
            captured["analyze_cross_asset_cutoff_at"] = cross_asset_cutoff_at
            phase_ctx = build_market_phase_context(
                market="cn",
                current_time=current_time,
                trigger_source="api",
                analysis_phase="auto",
            )
            eff_date = get_effective_trading_date("cn", current_time=current_time)
            from src.analyzer import AnalysisResult

            phase_dict = phase_ctx.to_dict()
            captured["phase_effective_date"] = phase_ctx.effective_daily_bar_date
            captured["phase_name"] = phase_dict.get("phase")
            captured["is_partial_bar"] = phase_dict.get("is_partial_bar")
            captured["effective_trading_date"] = eff_date.isoformat()
            if cross_asset_enabled:
                captured["cross_asset_effective_cutoff"] = (
                    cross_asset_cutoff_at
                    or pipeline._extract_cross_asset_cutoff(phase_ctx, phase_dict)
                )
            return AnalysisResult(
                code=code,
                name="贵州茅台",
                sentiment_score=70,
                trend_prediction="震荡",
                operation_advice="持有",
                analysis_summary="ok",
                success=True,
            )

        pipeline.fetch_and_save_stock_data = _fake_fetch_and_save
        pipeline._resolve_local_portfolio_context = lambda *a, **kw: None
        pipeline.analyze_stock = _fake_analyze_stock

        svc = AnalysisService.__new__(AnalysisService)
        svc.config = cfg
        svc.last_error = None
        svc.repo = MagicMock()

        with patch("src.core.pipeline.StockAnalysisPipeline", return_value=pipeline), \
                patch("src.core.trading_calendar.get_market_now", return_value=exec_cst):
            svc.analyze_stock(
                stock_code="600519",
                report_type="simple",
                send_notification=False,
                cross_asset_reference_time=submit_cst.astimezone(timezone.utc),
            )

        assert captured["fetch_current_time"] is None
        assert captured["analyze_current_time"] is None
        assert captured["analyze_cross_asset_cutoff_at"] == submit_cst.astimezone(timezone.utc)
        # Stock analysis ran at 15:05 CST (postmarket) -> uses today's completed bar 2026-10-22!
        assert captured["resume_target_date"] == date(2026, 10, 22)
        assert captured["phase_effective_date"] == date(2026, 10, 22)
        assert captured["phase_name"] == "postmarket"
        assert captured["is_partial_bar"] is False
        assert captured["effective_trading_date"] == "2026-10-22"
        if cross_asset_enabled:
            assert captured["cross_asset_effective_cutoff"] == submit_cst.astimezone(timezone.utc)

    def test_transient_commodity_timeout_not_cached_allowing_batch_recovery(self):
        calls = {"n": 0}
        cutoff = datetime(2026, 10, 22, 22, 0, tzinfo=timezone.utc)

        class _FlakyCommodityFetcher:
            def fetch_market_snapshot(self, market, trade_date, *, cutoff_at=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {
                        "indices": {},
                        "fx": {},
                        "rates": {},
                        "volatility": {},
                        "crypto": {},
                        "commodities": {
                            "COPPER": CrossAssetItem(
                                status="error",
                                error="timeout",
                                source="yfinance",
                                symbol="HGZ26.CMX",
                                exchange="COMEX",
                                series_type="contract",
                                contract_month="2026-12",
                            )
                        },
                    }
                return {
                    "indices": {},
                    "fx": {},
                    "rates": {},
                    "volatility": {},
                    "crypto": {},
                    "commodities": {
                        "COPPER": CrossAssetItem(
                            status="ok",
                            value=6.40,
                            change_pct=-2.74,
                            as_of="2026-10-22",
                            as_of_timestamp=datetime(2026, 10, 22, 21, 0, tzinfo=timezone.utc),
                            source="yfinance",
                            symbol="HGZ26.CMX",
                            exchange="COMEX",
                            series_type="contract",
                            contract_month="2026-12",
                        )
                    },
                }

        cfg = SimpleNamespace(
            cross_asset_context_enabled=True,
            cross_asset_context_timeout_seconds=8.0,
            cross_asset_context_stale_days=2,
        )
        svc = CrossAssetContextService(fetcher=_FlakyCommodityFetcher(), config=cfg)
        first = svc.get_context("us", TRADE_DATE, cutoff_at=cutoff, config=cfg)
        assert first.commodities["COPPER"].error == "timeout"

        # Second stock in the same batch MUST NOT inherit the transient commodity timeout cache!
        second = svc.get_context("us", TRADE_DATE, cutoff_at=cutoff, config=cfg)
        assert second.commodities["COPPER"].status == "ok"
        assert second.commodities["COPPER"].value == pytest.approx(6.40)
        assert calls["n"] == 2

        # Third stock hits the recovered cached snapshot cleanly.
        third = svc.get_context("us", TRADE_DATE, cutoff_at=cutoff, config=cfg)
        assert third.commodities["COPPER"].status == "ok"
        assert calls["n"] == 2
