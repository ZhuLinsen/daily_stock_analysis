# -*- coding: utf-8 -*-
"""Minimal service tests for CrossAssetContextService (Issue #1910, r2).

Covers the deterministic voting rule, fail-open behaviour, cache reuse and
disabled switch, all against a stub fetcher (no network). Sector links
(``sector_links``) are deferred to a later PR: phase 1 builds the context
with an empty link list while the contract field itself stays in place.
"""

from __future__ import annotations

import os
from datetime import date
from types import SimpleNamespace
from typing import Dict
from unittest.mock import patch

import pytest

from src.schemas.cross_asset_context import CROSS_ASSET_GROUPS, CrossAssetItem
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
        assert first is second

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
