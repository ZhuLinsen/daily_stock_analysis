# -*- coding: utf-8 -*-
"""Offline unit and integration tests for US stock screening (Refs #1733)."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd
import pytest

from api.v1.endpoints import screening as screening_endpoint
from api.v1.endpoints.screening import router as screening_router
from src.config import Config
from src.services.screening import (
    context as screening_context,
    pipeline as screening_pipeline,
    post_analysis as screening_post_analysis,
    ranker as screening_ranker,
    snapshot as screening_snapshot,
    snapshot_us as screening_snapshot_us,
)
from src.services.screening.config import Config as ScreeningRuntimeConfig, screening_runtime_env
from src.services.screening.dsa_provider import (
    apply_dsa_provider_context,
    extract_dsa_board_industry,
    is_placeholder_stock_name,
)
from src.services.screening.filter import apply_hard_filters, filters_for_market
from src.services.screening.models import HardFilterConfig, Pick
from src.services.screening.strategy import list_strategies, load_all_strategies
from src.services.screening_funnel_service import (
    analyze_screening_candidates,
    promote_screening_to_watchlist,
)
from src.services.screening_service import (
    ScreeningService,
    _enrich_candidates_with_dsa,
    get_dsa_daily_history,
)
from src.storage import DatabaseManager


def _make_ohlcv(
    dates: list[str],
    closes: list[float],
    volumes: list[float],
) -> pd.DataFrame:
    idx = pd.to_datetime(dates)
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c * 1.01 for c in closes],
            "Low": [c * 0.99 for c in closes],
            "Close": closes,
            "Volume": volumes,
        },
        index=idx,
    )


def _make_multiindex_download(
    ticker_frames: dict[str, pd.DataFrame],
    *,
    field_first: bool = False,
) -> pd.DataFrame:
    if field_first:
        cols: dict[tuple[str, str], pd.Series] = {}
        for symbol, frame in ticker_frames.items():
            for col in frame.columns:
                cols[(col, symbol)] = frame[col]
        df = pd.DataFrame(cols)
        df.columns = pd.MultiIndex.from_tuples(df.columns, names=["Price", "Ticker"])
        return df
    return pd.concat(ticker_frames, axis=1, names=["Ticker", "Price"])


def test_us_liquid_momentum_strategy_metadata_and_weights() -> None:
    strategies_dir = Path(__file__).resolve().parents[1] / "src" / "services" / "screening" / "strategies"
    catalog = load_all_strategies(strategies_dir)
    assert "us_liquid_momentum" in catalog
    strat = catalog["us_liquid_momentum"]
    assert strat.screening.market_scope == ["us"]
    assert strat.screening.hard_filters.exclude_st is False
    assert strat.screening.hard_filters.price_min == 5.0
    assert strat.screening.hard_filters.amount_min == 25_000_000
    assert strat.screening.hard_filters.change_pct_min == -5.0
    assert strat.screening.hard_filters.change_pct_max == 12.0
    assert strat.screening.hard_filters.volume_ratio_min == 0.5
    assert strat.screening.portfolio_profile.get("concentration_penalty") == 0

    infos = {item.name: item for item in list_strategies(strategies_dir)}
    info = infos["us_liquid_momentum"]
    assert info.market_scope == ["us"]
    assert info.requires_daily_features is False
    assert "exclude_st" not in info.active_filters
    assert info.factor_weights == pytest.approx(
        {"momentum": 0.5, "liquidity": 0.3, "stability": 0.2}
    )


def test_fetch_us_universe_auto_prefers_env_and_never_scrapes_wikipedia() -> None:
    with patch.object(
        screening_snapshot_us,
        "_fetch_sp500_tickers",
        side_effect=AssertionError("auto must never invoke Wikipedia"),
    ):
        with screening_runtime_env({"SCREENING_US_TICKERS": "aapl, brk-b, BRK.B, BAC-PL"}):
            tickers, source = screening_snapshot_us.resolve_us_universe("auto")
            assert source == "env"
            assert tickers == ["AAPL", "BRK.B", "BAC-PL"]

        with screening_runtime_env({"SCREENING_US_TICKERS": ""}):
            tickers, source = screening_snapshot_us.resolve_us_universe("auto")
            assert source == "default"
            assert "COST" in tickers
            assert "BRK.B" in tickers
            assert len(tickers) == 49

        with screening_runtime_env({"SCREENING_US_TICKERS": "600519, SECRET_BAD_TOKEN"}):
            with pytest.raises(ValueError, match="2 invalid US ticker") as exc_info:
                screening_snapshot_us.resolve_us_universe("auto")
            # Raw invalid environment values must never be echoed into diagnostics.
            assert "SECRET_BAD_TOKEN" not in str(exc_info.value)
            assert "600519" not in str(exc_info.value)


def test_fetch_sp500_tickers_uses_bounded_http_timeout() -> None:
    html = "<table><tr><th>Symbol</th><th>Security</th></tr><tr><td>BRK.B</td><td>Berkshire</td></tr><tr><td>AAPL</td><td>Apple</td></tr></table>"
    fake_resp = SimpleNamespace(text=html, raise_for_status=lambda: None)
    with patch.object(screening_snapshot_us.requests, "get", return_value=fake_resp) as mock_get:
        symbols = screening_snapshot_us.fetch_us_universe("sp500")
    assert symbols == ["AAPL", "BRK.B"]
    assert mock_get.call_args.kwargs["timeout"] == screening_snapshot_us._SP500_HTTP_TIMEOUT


def test_fetch_us_snapshot_ticker_history_cutoff_precision_and_zero_info_calls() -> None:
    dates = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    # Include an unfinished bar dated AFTER expected_as_of (2026-12-10) that must be excluded.
    aapl = _make_ohlcv(dates, [200.0, 205.0, 210.0, 225.0], [1_000_000, 1_000_000, 1_500_000, 300_000])
    brk = _make_ohlcv(dates[:3], [450.0, 455.0, 459.55], [500_000, 500_000, 750_000])
    cost = _make_ohlcv(dates[:3], [900.0, 900.0, 855.0], [200_000, 200_000, 240_000])
    # Stale symbol whose latest bar is 2026-12-09 (must be dropped from 2026-12-10 session).
    stale = _make_ohlcv(dates[:2], [50.0, 51.0], [100_000, 100_000])
    # Symbol with zero prior volume -> volume_ratio must be None (never fabricated 1.0).
    zero_vol = _make_ohlcv(dates[:3], [30.0, 31.0, 32.0], [0.0, 0.0, 100_000.0])

    frames = {"AAPL": aapl, "BRK-B": brk, "COST": cost, "MSFT": stale, "NVDA": zero_vol}
    requested_symbols: list[str] = []

    class _FakeTicker:
        def __init__(self, sym: str) -> None:
            self._sym = sym

        @property
        def info(self):
            raise AssertionError("Ticker.info must not be called")

        @property
        def fast_info(self):
            raise AssertionError("Ticker.fast_info must not be called")

        def history(self, *, start=None, end=None, auto_adjust=True, actions=True, timeout=10, raise_errors=False):
            requested_symbols.append(self._sym)
            assert end == "2026-12-11"
            assert auto_adjust is False
            assert actions is False
            assert raise_errors is True
            return frames[self._sym]

    fake_yf = SimpleNamespace(
        Ticker=_FakeTicker,
        download=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("yf.download should not be used when Ticker exists")),
    )
    with patch.dict("sys.modules", {"yfinance": fake_yf}):
        df = screening_snapshot_us.fetch_us_snapshot(
            ["AAPL", "BRK-B", "COST", "MSFT", "NVDA"],
            batch_size=2,
            max_workers=1,
            expected_as_of=date(2026, 12, 10),
        )

    assert requested_symbols == ["AAPL", "BRK-B", "COST", "MSFT", "NVDA"]
    assert list(df["code"]) == ["AAPL", "BRK.B", "COST", "NVDA"]
    by_code = df.set_index("code")
    # AAPL uses 2026-12-10 close (210.0), NOT unfinished 2026-12-11 (225.0), and keeps full precision.
    assert by_code.loc["AAPL", "price"] == pytest.approx(210.0)
    assert by_code.loc["AAPL", "change_pct"] == pytest.approx((210.0 - 205.0) / 205.0 * 100.0)
    assert by_code.loc["AAPL", "volume_ratio"] == pytest.approx(1.5)
    assert by_code.loc["COST", "change_pct"] == pytest.approx(-5.0)
    assert pd.isna(by_code.loc["NVDA", "volume_ratio"])
    assert pd.isna(by_code.loc["AAPL", "pe_ratio"])
    assert pd.isna(by_code.loc["AAPL", "total_mv"])
    assert df.attrs["snapshot_source"] == "yfinance"
    assert df.attrs["snapshot_meta"]["as_of"] == "2026-12-10"
    assert df.attrs["snapshot_meta"]["requested_count"] == 5
    assert df.attrs["snapshot_meta"]["received_count"] == 4

    # Mismatched MultiIndex frames must be rejected rather than silently stripped.
    msft_multi = _make_multiindex_download({"MSFT": frames["AAPL"]}, field_first=False)
    assert screening_snapshot_us._extract_ticker_frame(msft_multi, "AAPL", batch_size=1) is None
    assert screening_snapshot_us._extract_ticker_frame(msft_multi, "MSFT", batch_size=1) is not None


def test_fetch_us_snapshot_concurrent_calls_do_not_swap_symbols() -> None:
    import threading

    barrier = threading.Barrier(2)
    aapl_hist = _make_ohlcv(["2026-12-09", "2026-12-10"], [100.0, 101.0], [1_000_000, 1_100_000])
    msft_hist = _make_ohlcv(["2026-12-08", "2026-12-09"], [200.0, 202.0], [1_000_000, 1_200_000])

    class _SyncTicker:
        def __init__(self, sym: str) -> None:
            self._sym = sym

        def history(self, **_kwargs):
            barrier.wait(timeout=5.0)
            return aapl_hist if self._sym == "AAPL" else msft_hist

    fake_yf = SimpleNamespace(Ticker=_SyncTicker)
    results: dict[str, pd.DataFrame] = {}

    def _run(sym: str, target_date: date) -> None:
        results[sym] = screening_snapshot_us.fetch_us_snapshot(
            [sym],
            max_workers=1,
            expected_as_of=target_date,
        )

    with patch.dict("sys.modules", {"yfinance": fake_yf}):
        t1 = threading.Thread(target=_run, args=("AAPL", date(2026, 12, 10)))
        t2 = threading.Thread(target=_run, args=("MSFT", date(2026, 12, 9)))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert results["AAPL"].iloc[0]["code"] == "AAPL"
    assert results["AAPL"].iloc[0]["price"] == pytest.approx(101.0)
    assert results["MSFT"].iloc[0]["code"] == "MSFT"
    assert results["MSFT"].iloc[0]["price"] == pytest.approx(202.0)


def test_fetch_us_snapshot_stops_on_rate_limit_or_timeout_and_preserves_healthy_cache(tmp_path: Path) -> None:
    aapl = _make_ohlcv(["2026-12-09", "2026-12-10"], [200.0, 204.0], [1_000_000, 1_200_000])
    calls: list[str] = []

    class _RateLimitedTicker:
        def __init__(self, sym: str) -> None:
            self._sym = sym

        def history(self, **_kwargs):
            calls.append(self._sym)
            if self._sym == "AAPL":
                return aapl
            raise RuntimeError("YFRateLimitError: Too Many Requests (token=SECRET_429)")

    fake_yf = SimpleNamespace(Ticker=_RateLimitedTicker)
    with patch.dict("sys.modules", {"yfinance": fake_yf}):
        df = screening_snapshot_us.fetch_us_snapshot(
            ["AAPL", "MSFT", "NVDA"],
            batch_size=1,
            max_workers=1,
            expected_as_of=date(2026, 12, 10),
        )

    assert calls == ["AAPL", "MSFT"]  # Stopped after MSFT rate limit; never requested NVDA.
    assert list(df["code"]) == ["AAPL"]
    assert df.attrs["us_cacheable"] is False
    assert df.attrs["us_provider_degraded"] is True
    assert any("rate-limited" in msg for msg in df.attrs["us_coverage_warnings"])

    # Timeout also aborts subsequent batches cleanly.
    timeout_calls: list[str] = []

    class _TimedOutTicker:
        def __init__(self, sym: str) -> None:
            self._sym = sym

        def history(self, **_kwargs):
            timeout_calls.append(self._sym)
            if self._sym == "AAPL":
                return aapl
            raise TimeoutError("request timed out")

    with patch.dict("sys.modules", {"yfinance": SimpleNamespace(Ticker=_TimedOutTicker)}):
        timed_df = screening_snapshot_us.fetch_us_snapshot(
            ["AAPL", "MSFT", "NVDA"],
            batch_size=1,
            max_workers=1,
            expected_as_of=date(2026, 12, 10),
        )
    assert timeout_calls == ["AAPL", "MSFT"]
    assert timed_df.attrs["us_cacheable"] is False
    assert timed_df.attrs["us_provider_degraded"] is True

    # Healthy same-session cache is preserved and preferred when live run is degraded with lower coverage.
    screening_snapshot._SOURCE_HEALTH.clear()
    us_cache_base = tmp_path / "snapshot.last_good.json"
    us_cache_file = tmp_path / "snapshot.last_good.us.json"
    healthy_df = pd.DataFrame(
        [
            {"code": "AAPL", "name": "AAPL", "price": 204.0, "change_pct": 2.0, "amount": 2.4e8},
            {"code": "MSFT", "name": "MSFT", "price": 410.0, "change_pct": 1.0, "amount": 4.1e8},
            {"code": "NVDA", "name": "NVDA", "price": 140.0, "change_pct": 3.0, "amount": 6.0e8},
        ]
    )
    healthy_df.attrs["snapshot_source"] = "yfinance"
    healthy_df.attrs["snapshot_meta"] = {
        "market": "us",
        "provider": "yfinance",
        "as_of": "2026-12-10",
        "currency": "USD",
        "universe_source": "env",
        "universe_hash": screening_snapshot_us.us_universe_hash(["AAPL", "MSFT", "NVDA"]),
        "requested_count": 3,
        "received_count": 3,
    }
    screening_snapshot._write_last_good_snapshot(us_cache_file, healthy_df, source_priority=["yfinance"], market="us")
    screening_snapshot._SOURCE_HEALTH.clear()

    with screening_runtime_env({"SCREENING_US_TICKERS": "AAPL,MSFT,NVDA"}):
        with patch.object(
            screening_snapshot_us,
            "resolve_us_completed_session",
            return_value=(date(2026, 12, 10), False),
        ):
            with patch.dict("sys.modules", {"yfinance": fake_yf}):
                recovered = screening_snapshot.fetch_snapshot_with_fallback(
                    ["sina"],
                    required_columns=["code", "price"],
                    fallback_snapshot_path=us_cache_base,
                    fallback_max_age_hours=24.0,
                    cache_ttl_seconds=0.0,
                    market="us",
                )

    assert len(recovered) == 3
    assert recovered.attrs["snapshot_source"] == "last_good_cache"
    health = screening_snapshot.snapshot_source_health_snapshot(["yfinance"])["yfinance"]
    assert health["failures"] >= 1.0
    assert health["successes"] == 0.0
    assert "SECRET_429" not in str(health["last_error"])


def test_us_snapshot_cache_isolation_session_and_universe_validation(tmp_path: Path) -> None:
    cn_cache = tmp_path / "snapshot.last_good.json"
    us_cache = tmp_path / "snapshot.last_good.us.json"

    # Seed a CN cache that must remain untouched and never be returned for US.
    cn_df = pd.DataFrame([{"code": "600519", "name": "贵州茅台", "price": 1500.0, "amount": 5e9, "change_pct": 1.0}])
    cn_df.attrs["snapshot_source"] = "sina"
    screening_snapshot._write_last_good_snapshot(cn_cache, cn_df, source_priority=["sina"], market="cn")

    us_live = pd.DataFrame(
        [
            {
                "code": "AAPL",
                "name": "苹果",
                "price": 210.0,
                "change_pct": 1.5,
                "amount": 3e8,
                "volume_ratio": 1.2,
                "total_mv": None,
                "pe_ratio": None,
                "pb_ratio": None,
                "turnover_rate": None,
                "industry": "",
            }
        ]
    )
    us_live.attrs["snapshot_source"] = "yfinance"
    us_live.attrs["us_cacheable"] = True
    us_live.attrs["snapshot_meta"] = {
        "market": "us",
        "provider": "yfinance",
        "as_of": "2026-12-10",
        "currency": "USD",
        "universe_source": "env",
        "universe_hash": screening_snapshot_us.us_universe_hash(["AAPL"]),
        "requested_count": 1,
        "received_count": 1,
        "cache_used": False,
        "stale": False,
        "stale_age_hours": None,
    }

    screening_snapshot._SOURCE_HEALTH.clear()
    with screening_runtime_env({"SCREENING_US_TICKERS": "AAPL"}):
        with patch.object(
            screening_snapshot_us,
            "resolve_us_completed_session",
            return_value=(date(2026, 12, 10), False),
        ):
            with patch.object(screening_snapshot_us, "fetch_us_snapshot", return_value=us_live) as mock_live:
                first = screening_snapshot.fetch_snapshot_with_fallback(
                    ["sina"],
                    required_columns=["price", "amount", "change_pct", "volume_ratio"],
                    fallback_snapshot_path=cn_cache,
                    cache_ttl_seconds=300,
                    market="us",
                )
                assert first.attrs["snapshot_source"] == "yfinance"
                assert us_cache.is_file()
                assert mock_live.call_count == 1

                # Fresh TTL hit avoids live call.
                second = screening_snapshot.fetch_snapshot_with_fallback(
                    ["sina"],
                    required_columns=["price", "amount", "change_pct", "volume_ratio"],
                    fallback_snapshot_path=cn_cache,
                    cache_ttl_seconds=300,
                    market="us",
                )
                assert mock_live.call_count == 1
                assert second.attrs["snapshot_source"] == "last_good_cache"
                assert second.attrs["stale"] is False
                assert second.attrs["snapshot_meta"]["cache_used"] is True

            # Live failure falls back to same-session stale US cache.
            with patch.object(
                screening_snapshot_us,
                "fetch_us_snapshot",
                side_effect=RuntimeError("yahoo 503"),
            ):
                fallback = screening_snapshot.fetch_snapshot_with_fallback(
                    ["sina"],
                    required_columns=["price", "amount", "change_pct", "volume_ratio"],
                    fallback_snapshot_path=cn_cache,
                    fallback_max_age_hours=24,
                    cache_ttl_seconds=0,
                    market="us",
                )
                assert fallback.attrs["snapshot_source"] == "last_good_cache"
                assert fallback.attrs["stale"] is True
                assert fallback.attrs["fallback_used"] is True

        # Cross-session (next trading day) must reject stale US cache instead of mixing sessions.
        with patch.object(
            screening_snapshot_us,
            "resolve_us_completed_session",
            return_value=(date(2026, 12, 11), False),
        ):
            with patch.object(
                screening_snapshot_us,
                "fetch_us_snapshot",
                side_effect=RuntimeError("yahoo down"),
            ):
                with pytest.raises(RuntimeError, match="All US snapshot sources failed"):
                    screening_snapshot.fetch_snapshot_with_fallback(
                        ["sina"],
                        required_columns=["price"],
                        fallback_snapshot_path=cn_cache,
                        fallback_max_age_hours=24,
                        cache_ttl_seconds=300,
                        market="us",
                    )

    # Different universe invalidates both fresh and stale cache.
    with screening_runtime_env({"SCREENING_US_TICKERS": "AAPL,MSFT"}):
        with patch.object(
            screening_snapshot_us,
            "resolve_us_completed_session",
            return_value=(date(2026, 12, 10), False),
        ):
            with patch.object(
                screening_snapshot_us,
                "fetch_us_snapshot",
                side_effect=RuntimeError("yahoo down"),
            ):
                with pytest.raises(RuntimeError, match="All US snapshot sources failed"):
                    screening_snapshot.fetch_snapshot_with_fallback(
                        ["sina"],
                        required_columns=["price"],
                        fallback_snapshot_path=cn_cache,
                        fallback_max_age_hours=24,
                        cache_ttl_seconds=300,
                        market="us",
                    )

    # CN cache was never overwritten by US runs.
    cn_payload = json.loads(cn_cache.read_text(encoding="utf-8"))
    assert cn_payload["metadata"]["market"] == "cn"
    assert cn_payload["frame"]["data"][0][0] == "600519"


def test_filters_for_market_preserves_cost_and_screen_check_endpoint() -> None:
    raw = HardFilterConfig(exclude_st=True, price_min=5.0)
    us_filters = filters_for_market(raw, "us")
    assert raw.exclude_st is True  # Never mutates original.
    assert us_filters.exclude_st is False

    df = pd.DataFrame([{"code": "COST", "name": "COST", "price": 855.0}])
    assert apply_hard_filters(df, raw).empty
    assert list(apply_hard_filters(df, us_filters)["code"]) == ["COST"]

    app = FastAPI()
    app.include_router(screening_router, prefix="/api/v1/screening")
    app.dependency_overrides = {}
    client = TestClient(app)

    with patch("api.v1.endpoints.screening.get_config_dep", return_value=Config(screening_enabled=True)):
        from api.deps import get_config_dep

        app.dependency_overrides[get_config_dep] = lambda: Config(screening_enabled=True)
        resp = client.post(
            "/api/v1/screening/screen/check",
            json={
                "market": "us",
                "strategy": "us_liquid_momentum",
                "snapshot": {
                    "code": "COST",
                    "name": "COST",
                    "price": 855.0,
                    "amount": 180_000_000,
                    "change_pct": -5.0,
                    "volume_ratio": 1.2,
                },
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["market"] == "us"
        assert body["passed"] is True
        assert all(item["filter"] != "exclude_st" for item in body["checks"])


def test_us_pipeline_isolates_cn_providers_and_preserves_class_share_aliases() -> None:
    snapshot_df = pd.DataFrame(
        [
            {"code": "COST", "name": "COST", "price": 855.0, "change_pct": -5.0, "amount": 180_000_000.0, "volume_ratio": 1.2, "total_mv": None, "pe_ratio": None, "pb_ratio": None, "turnover_rate": None, "industry": ""},
            {"code": "AAPL", "name": "苹果", "price": 210.0, "change_pct": 1.8, "amount": 600_000_000.0, "volume_ratio": 1.4, "total_mv": None, "pe_ratio": None, "pb_ratio": None, "turnover_rate": None, "industry": ""},
            {"code": "BRK.B", "name": "BRK.B", "price": 460.0, "change_pct": 0.6, "amount": 220_000_000.0, "volume_ratio": 0.9, "total_mv": None, "pe_ratio": None, "pb_ratio": None, "turnover_rate": None, "industry": ""},
        ]
    )
    snapshot_df.attrs["snapshot_source"] = "yfinance"
    snapshot_df.attrs["snapshot_meta"] = {
        "market": "us",
        "provider": "yfinance",
        "as_of": "2026-12-10",
        "currency": "USD",
        "universe_source": "default",
        "requested_count": 49,
        "received_count": 3,
        "cache_used": False,
        "stale": False,
    }
    cfg = ScreeningRuntimeConfig(
        industry_provider="akshare",
        llm_candidate_context_enabled=True,
        portfolio_diversity_enabled=True,
        risk_enabled=True,
        post_analyzers=["scorecard"],
    )

    with (
        patch.object(screening_pipeline, "fetch_snapshot_with_fallback", return_value=snapshot_df),
        patch.object(
            screening_pipeline,
            "enrich_industry_concepts",
            side_effect=AssertionError("CN industry enrichment must not run for US"),
        ),
        patch.object(
            screening_pipeline,
            "collect_candidate_context",
            side_effect=AssertionError("CN candidate context must not run for US"),
        ),
        patch.object(
            screening_pipeline,
            "apply_portfolio_overlay",
            side_effect=AssertionError("CN portfolio overlay must not run for US"),
        ),
    ):
        result = screening_pipeline.screen(
            "us_liquid_momentum",
            market="us",
            use_llm=False,
            config=cfg,
        )

    assert result.market == "us"
    assert result.portfolio_diversity_enabled is False
    assert result.snapshot_meta["as_of"] == "2026-12-10"
    codes = [p.code for p in result.picks]
    assert set(codes) == {"COST", "AAPL", "BRK.B"}
    # Missing fundamentals must not inject synthetic value/size/theme_heat scores.
    for pick in result.picks:
        assert "value" not in pick.factor_scores
        assert "size" not in pick.factor_scores
        assert "theme_heat" not in pick.factor_scores
        assert {"momentum", "liquidity", "stability"}.issubset(pick.factor_scores.keys())

    # LLM context retains US identities and USD framing.
    ctx_text = screening_context.build_llm_context(
        candidate_context_rows=[
            {"code": "BRK-B", "summary": "Insurance underwriting strong"},
            {"code": "AAPL", "summary": "Services margin resilient"},
        ],
        snapshot_df=snapshot_df,
        candidate_df=snapshot_df,
        market="us",
        factor_weights={"momentum": 0.5, "liquidity": 0.3, "stability": 0.2},
    )
    assert "美股样本快照" in ctx_text
    assert "估算成交额中位数(USD)" in ctx_text
    assert "AAPL" in ctx_text
    assert "BRK-B" in ctx_text

    # Ranker and post-analysis match BRK-B <-> BRK.B aliases with 100% coverage.
    llm_payload = json.dumps(
        {
            "market_view": "US large caps steady",
            "ranked": [
                {"code": "BRK-B", "llm_score": 84, "confidence": 0.8, "reason": "Steady cash flow"},
                {"code": "AAPL", "llm_score": 82, "confidence": 0.8, "reason": "Liquid leader"},
                {"code": "COST", "llm_score": 76, "confidence": 0.7, "reason": "Pullback watch"},
            ],
        }
    )
    parsed = screening_ranker._parse_ranking_response_detail(llm_payload, result.picks)
    assert parsed.coverage == pytest.approx(1.0)
    assert not parsed.errors
    assert parsed.picks[0].code == "BRK.B"

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {"ranked": [{"code": "BRK-B", "score_delta": 1.5, "summary": "OK"}]}

    post_picks = [Pick(rank=1, code="BRK.B", name="BRK.B", screen_score=70.0, final_score=70.0)]
    with patch("src.services.screening.post_analysis.requests.post", return_value=_FakeResp()):
        updated, post_notes = screening_post_analysis._run_external_http_analyzer(
            post_picks,
            run_id="r1",
            config=ScreeningRuntimeConfig(post_analyzer_url="http://example.invalid/analyze"),
            max_picks=1,
        )
    assert not post_notes
    assert updated[0].post_analysis_status["external_http"] == "completed"
    assert updated[0].final_score == pytest.approx(71.5)


def test_screening_service_status_daily_history_and_us_metadata_promotion(tmp_path: Path) -> None:
    cfg = Config(screening_enabled=True)
    status = ScreeningService(config=cfg).status()
    assert status["supported_markets"] == ["cn", "us"]
    assert status["strategy_count"] >= 11

    # Numeric codes still zero-pad; US tickers must not be zero-padded.
    with patch("src.services.history_loader.load_history_df", return_value=(pd.DataFrame(), "stub")) as mock_hist:
        get_dsa_daily_history("AAPL")
        get_dsa_daily_history("BRK-B")
        get_dsa_daily_history("1")
    assert [call.args[0] for call in mock_hist.call_args_list] == ["AAPL", "BRK-B", "000001"]

    # Board industry extraction prefers industry over sector.
    fundamentals = {
        "boards": {
            "data": {
                "boards": [
                    {"name": "Consumer Defensive", "type": "sector"},
                    {"name": "Discount Stores", "type": "industry"},
                ]
            }
        }
    }
    assert extract_dsa_board_industry(fundamentals) == "Discount Stores"
    assert is_placeholder_stock_name("COST", "COST") is True
    assert is_placeholder_stock_name("BRK-B", "BRK.B") is True
    assert is_placeholder_stock_name("Resolved 000002", "000002") is False

    # Pre-rank dsa_provider promotes quote name and board industry.
    pick = Pick(rank=1, code="COST", name="COST", screen_score=75.0, final_score=75.0, price=855.0)
    apply_dsa_provider_context(
        [pick],
        {
            "dsa": {
                "get_candidate_context": lambda _c, _n: {
                    "enriched": True,
                    "quote": {"name": "Costco Wholesale Corporation", "price": 860.0},
                    "fundamentals": fundamentals,
                    "news": {"success": True, "results": []},
                }
            }
        },
    )
    assert pick.name == "Costco Wholesale Corporation"
    assert pick.industry == "Discount Stores"
    assert pick.price == pytest.approx(855.0)  # Completed-session price preserved.

    # Post-rank cached enrichment promotes metadata cleanly too.
    cand = {"rank": 1, "code": "COST", "name": "COST", "industry": "", "price": 855.0}
    cache = {
        "COST": {
            "name": "Costco Wholesale Corporation",
            "dsa_context": {
                "enriched": True,
                "news_included": True,
                "events_included": True,
                "quote": {"name": "Costco Wholesale Corporation"},
                "fundamentals": fundamentals,
                "news": {"success": True, "results": [{"title": "Earnings beat", "published_date": "2026-12-10"}]},
                "events": {"success": True, "results": [{"title": "Monthly sales", "published_date": "2026-12-10"}]},
            },
            "dsa_news": [{"title": "Earnings beat", "published_date": "2026-12-10"}],
            "dsa_events": [{"title": "Monthly sales", "published_date": "2026-12-10"}],
        }
    }
    enriched, _ = _enrich_candidates_with_dsa([cand], candidate_context_cache=cache)
    assert enriched[0]["name"] == "Costco Wholesale Corporation"
    assert enriched[0]["industry"] == "Discount Stores"

    # End-to-end persisted US run -> promote watchlist -> analyze handoff.
    db = DatabaseManager(f"sqlite:///{tmp_path / 'us_funnel.db'}")
    db.save_screening_run(
        {
            "run_id": "us-run-1",
            "strategy": "us_liquid_momentum",
            "market": "us",
            "analysis_skills": ["bull_trend"],
            "snapshot_source": "yfinance",
            "snapshot_meta": {"as_of": "2026-12-10", "currency": "USD"},
            "candidates": [
                {"rank": 1, "code": "BRK-B", "name": "Berkshire Hathaway"},
                {"rank": 2, "code": "BAC-PL", "name": "Bank of America Preferred"},
            ],
            "candidate_count": 2,
        }
    )

    env_path = tmp_path / ".env"
    env_path.write_text("STOCK_LIST=BRK.B\n", encoding="utf-8")
    from src.core.config_manager import ConfigManager
    from src.services.system_config_service import SystemConfigService

    sys_svc = SystemConfigService(manager=ConfigManager(env_path))
    promoted = promote_screening_to_watchlist("us-run-1", top_n=2, db_manager=db, config_service=sys_svc)
    assert promoted["already_present"] == ["BRK.B"]
    assert promoted["added"] == ["BAC-PL"]

    submitted_calls: list[tuple[str, list[str] | None]] = []

    class _FakeQueue:
        def submit_task(self, stock_code: str, **kwargs):
            submitted_calls.append((stock_code, kwargs.get("skills")))
            return SimpleNamespace(task_id=f"t-{stock_code}", status=SimpleNamespace(value="pending")), False

    analyzed = analyze_screening_candidates(
        "us-run-1",
        top_n=2,
        db_manager=db,
        task_queue=_FakeQueue(),
    )
    assert len(analyzed["submitted"]) == 2
    assert submitted_calls == [("BRK.B", ["bull_trend"]), ("BAC-PL", ["bull_trend"])]

    # Real Yahoo fundamental adapter payload ("行业" for sector, "概念" for industry) vs CN concept exclusion.
    yahoo_boards = {
        "source_chain": ["belong_boards:yfinance.info"],
        "boards": {
            "data": {
                "boards": [
                    {"name": "Consumer Defensive", "type": "行业"},
                    {"name": "Discount Stores", "type": "概念"},
                ]
            }
        },
    }
    assert extract_dsa_board_industry(yahoo_boards) == "Discount Stores"
    cn_concept_only = {
        "source_chain": ["boards:eastmoney"],
        "boards": {"data": {"boards": [{"name": "AI算力概念", "type": "概念"}]}},
    }
    assert extract_dsa_board_industry(cn_concept_only) == ""


def test_us_snapshot_rejects_missing_prev_session_non_trading_bars_and_unrounded_boundaries() -> None:
    # Dec 9 missing (only Dec 8 and Dec 10): must NOT emit a 2-session return as 1d change_pct.
    missing_prev = _make_ohlcv(["2026-12-08", "2026-12-10"], [100.0, 105.0], [1_000_000, 1_000_000])
    # Valid contiguous Dec 9 -> Dec 10 plus a bogus weekend Dec 5 bar (must be excluded from avg volume).
    with_weekend = _make_ohlcv(
        ["2026-12-05", "2026-12-09", "2026-12-10"],
        [90.0, 100.0, 105.0],
        [9_000_000, 1_000_000, 1_500_000],
    )
    # Boundary candidate: +12.004% change_pct and 0.496 volume_ratio must NOT round into acceptance.
    boundary = _make_ohlcv(
        ["2026-12-09", "2026-12-10"],
        [100.0, 112.004],
        [1_000_000, 496_000],
    )
    frames = {"GAP": missing_prev, "CLEAN": with_weekend, "EDGE": boundary}

    class _Ticker:
        def __init__(self, sym: str) -> None:
            self._sym = sym

        def history(self, **_kwargs):
            return frames[self._sym]

    with patch.dict("sys.modules", {"yfinance": SimpleNamespace(Ticker=_Ticker)}):
        df = screening_snapshot_us.fetch_us_snapshot(
            ["GAP", "CLEAN", "EDGE"],
            max_workers=1,
            expected_as_of=date(2026, 12, 10),
        )

    assert "GAP" not in set(df["code"])
    by_code = df.set_index("code")
    # Weekend volume (9M) was dropped, so CLEAN volume_ratio = 1.5M / 1.0M = 1.5.
    assert by_code.loc["CLEAN", "volume_ratio"] == pytest.approx(1.5)
    # EDGE keeps full precision (> 12.0% and < 0.50) and fails hard filters just like /screen/check.
    assert by_code.loc["EDGE", "change_pct"] > 12.0
    assert by_code.loc["EDGE", "volume_ratio"] < 0.5
    strategies = load_all_strategies(ScreeningRuntimeConfig.from_env().strategies_dir)
    us_filters = filters_for_market(strategies["us_liquid_momentum"].screening.hard_filters, "us")
    filtered = apply_hard_filters(df, us_filters)
    assert "CLEAN" in set(filtered["code"])
    assert "EDGE" not in set(filtered["code"])


def test_us_calendar_fallback_propagates_and_recovers_holiday_cache(tmp_path: Path) -> None:
    # Simulate Thanksgiving Thursday (2026-11-26) when calendar is unavailable:
    # guessed weekday is 2026-11-26, latest actual bar is Wednesday 2026-11-25.
    wed_bars = _make_ohlcv(["2026-11-24", "2026-11-25"], [200.0, 204.0], [1_000_000, 1_200_000])
    old_bars = _make_ohlcv(["2026-11-10", "2026-11-11"], [200.0, 204.0], [1_000_000, 1_200_000])

    class _HolidayTicker:
        def __init__(self, sym: str) -> None:
            self._sym = sym

        def history(self, **_kwargs):
            return wed_bars if self._sym == "AAPL" else old_bars

    screening_snapshot._SOURCE_HEALTH.clear()
    us_cache_base = tmp_path / "snapshot.last_good.json"
    with screening_runtime_env({"SCREENING_US_TICKERS": "AAPL"}):
        with patch.object(
            screening_snapshot_us,
            "resolve_us_completed_session",
            return_value=(date(2026, 11, 26), True),
        ):
            with patch.dict("sys.modules", {"yfinance": SimpleNamespace(Ticker=_HolidayTicker)}):
                df = screening_snapshot.fetch_snapshot_with_fallback(
                    ["sina"],
                    required_columns=["code", "price"],
                    fallback_snapshot_path=us_cache_base,
                    cache_ttl_seconds=0.0,
                    market="us",
                )
    assert df.attrs["snapshot_meta"]["as_of"] == "2026-11-25"
    assert df.attrs["snapshot_meta"]["calendar_fallback"] is True
    assert df.attrs["us_cacheable"] is False
    assert any("calendar unavailable" in msg for msg in df.attrs["us_coverage_warnings"])

    # Arbitrarily old bars (>5 days) must NOT be accepted under calendar fallback.
    with patch.dict("sys.modules", {"yfinance": SimpleNamespace(Ticker=_HolidayTicker)}):
        with pytest.raises(RuntimeError, match="too old"):
            screening_snapshot_us.fetch_us_snapshot(
                ["MSFT"],
                max_workers=1,
                expected_as_of=date(2026, 11, 26),
                calendar_fallback=True,
            )


def test_us_daily_enrichment_truncates_unfinished_intraday_bar_and_preserves_na_ticker(tmp_path: Path) -> None:
    snap = pd.DataFrame(
        [
            {
                "code": "NA",
                "name": "NA",
                "price": 100.0,
                "change_pct": 2.0,
                "amount": 50_000_000.0,
                "volume_ratio": 1.2,
                "total_mv": None,
                "circ_mv": None,
                "pe_ratio": None,
                "pb_ratio": None,
                "turnover_rate": None,
                "industry": "",
            },
            {
                "code": "AAPL",
                "name": "Apple",
                "price": 200.0,
                "change_pct": 1.5,
                "amount": 150_000_000.0,
                "volume_ratio": 1.1,
                "total_mv": None,
                "circ_mv": None,
                "pe_ratio": None,
                "pb_ratio": None,
                "turnover_rate": None,
                "industry": "",
            },
        ]
    )
    snap.attrs["snapshot_source"] = "yfinance"
    snap.attrs["snapshot_meta"] = {
        "market": "us",
        "provider": "yfinance",
        "as_of": "2026-12-09",
        "currency": "USD",
        "requested_count": 2,
        "received_count": 2,
    }

    base_dates = pd.bdate_range("2026-10-01", "2026-12-09")

    def _make_daily(intraday_close: float) -> pd.DataFrame:
        rows = [
            {"date": d.strftime("%Y-%m-%d"), "open": 98.0, "high": 102.0, "low": 97.0, "close": 100.0, "volume": 1_000_000}
            for d in base_dates
        ]
        # Unfinished Dec 10 intraday bar after snapshot as_of (2026-12-09).
        rows.append(
            {"date": "2026-12-10", "open": 100.0, "high": intraday_close, "low": 99.0, "close": intraday_close, "volume": 2_000_000}
        )
        return pd.DataFrame(rows)

    cfg = ScreeningRuntimeConfig.from_env()
    cfg.llm_enabled = False
    cfg.daily_enrich_enabled = True
    cfg.daily_history_cache_dir = None

    with patch("src.services.screening.pipeline.fetch_snapshot_with_fallback", return_value=snap.copy()):
        res_100 = screening_pipeline.screen(
            "us_liquid_momentum",
            market="us",
            max_output=2,
            use_llm=False,
            config=cfg,
            daily_history_fetcher=lambda code, **_kw: _make_daily(100.0),
        )
        res_120 = screening_pipeline.screen(
            "us_liquid_momentum",
            market="us",
            max_output=2,
            use_llm=False,
            config=cfg,
            daily_history_fetcher=lambda code, **_kw: _make_daily(120.0),
        )

    # Real US ticker "NA" must retain its code (never normalized to "") and scores must be identical
    # regardless of unfinished Dec 10 intraday close.
    by_code_100 = {p.code: p.screen_score for p in res_100.picks}
    by_code_120 = {p.code: p.screen_score for p in res_120.picks}
    assert "NA" in by_code_100 and "" not in by_code_100
    assert by_code_100 == pytest.approx(by_code_120)

    # Empty match keys in external_http analyzer must never match empty-coded picks.
    from src.services.screening.post_analysis import _run_external_http_analyzer

    fake_resp = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: [{"code": "", "score_delta": 9.0, "summary": "bad"}],
    )
    blank_pick = Pick(rank=1, code="", name="broken", screen_score=50.0, final_score=50.0, price=10.0)
    with patch("src.services.screening.post_analysis.requests.post", return_value=fake_resp):
        _run_external_http_analyzer(
            [blank_pick],
            run_id="r-blank",
            config=SimpleNamespace(post_analyzer_url="http://127.0.0.1:9999", post_analyzer_timeout_sec=2.0),
            max_picks=1,
        )
    assert blank_pick.final_score == 50.0


def test_screening_api_market_defaults_validation_and_diagnostic_redaction() -> None:
    # Omitting strategy resolves market-aware default (CN -> dual_low, US -> us_momentum_quality).
    us_req = screening_endpoint.ScreeningScreenRequest(market="us")
    cn_req = screening_endpoint.ScreeningScreenRequest(market="cn")
    assert us_req.strategy == "us_momentum_quality"
    assert cn_req.strategy == "dual_low"

    us_check = screening_endpoint.ScreeningCheckRequest(
        market="us",
        snapshot={"code": "COST", "name": "Costco", "price": 850.0, "amount": 1e8, "change_pct": 1.0, "volume_ratio": 1.2},
    )
    assert us_check.strategy == "us_momentum_quality"

    # Incompatible market/strategy fails synchronously with 422 before hitting the task queue.
    cfg = Config(screening_enabled=True)
    fake_queue = SimpleNamespace(
        submit_background_task=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not enqueue invalid task"))
    )
    with patch("api.v1.endpoints.screening.get_task_queue", return_value=fake_queue):
        with pytest.raises(Exception) as exc_info:
            screening_endpoint.screening_start_screen_task(
                screening_endpoint.ScreeningScreenRequest(market="us", strategy="dual_low"),
                http_request=SimpleNamespace(),
                config=cfg,
                db_manager=None,
            )
    assert getattr(exc_info.value, "status_code", None) == 422

    # Provider exception secrets/URLs are redacted across source health and screening diagnostics.
    screening_snapshot._SOURCE_HEALTH.clear()
    screening_snapshot._record_source_failure(
        "yfinance",
        RuntimeError("auth failed token=FAKE_SECRET_123 at https://api.example.com/secret?k=1"),
    )
    health = screening_snapshot.snapshot_source_health_snapshot(["yfinance"])["yfinance"]
    assert "FAKE_SECRET_123" not in str(health["last_error"])
    assert "api.example.com" not in str(health["last_error"])
    assert "[REDACTED]" in str(health["last_error"])


def _sector_quote(symbol: str, **updates) -> dict:
    return {
        "symbol": symbol, "quoteType": "EQUITY", "currency": "USD",
        "regularMarketTime": datetime(2026, 12, 11, 21, tzinfo=timezone.utc).timestamp(),
        "regularMarketPrice": 100.0, "regularMarketVolume": 1_000_000,
        "regularMarketChangePercent": 2.0, "marketCap": 3_000_000_000,
        "averageDailyVolume10Day": 800_000, "priceToBook": 2.4, "trailingPE": 16,
        **updates,
    }


@pytest.mark.parametrize("update", [
    {"currency": "CAD"}, {"quoteType": "ETF"}, {"marketState": "REGULAR"},
    {"regularMarketTime": 0}, {"regularMarketTime": 1796900000},
    {"marketCap": float("inf")}, {"regularMarketPrice": True}, {"regularMarketVolume": -1},
])
def test_sector_scan_rejects_invalid_or_unfinished_quotes(update):
    quote = _sector_quote("AAPL", **update)
    assert screening_snapshot_us._sector_quote_row(quote, "Technology", date(2026, 12, 11)) is None


def test_sector_scan_pages_and_isolates_completed_session_cache(tmp_path):
    snapshot = screening_snapshot_us
    day = date(2026, 12, 11)
    responses = [
        {"total": 3, "quotes": [_sector_quote("AAPL"), _sector_quote("NVDA")]},
        {"total": 1, "quotes": [_sector_quote("XOM")]},
        {"total": 3, "quotes": [_sector_quote("MSFT")]},
    ]
    options = dict(
        market="us", us_sector_scan=True, fallback_snapshot_path=tmp_path / "pool.json",
        required_columns=["total_mv", "industry"], fallback_max_age_hours=1,
    )
    with (
        patch.object(snapshot, "resolve_us_completed_session", return_value=(day, False)) as session,
        patch.object(snapshot, "resolve_us_universe", return_value=(["COST"], "default")),
        patch.object(snapshot, "_US_SECTORS", ("Technology", "Energy")),
        patch.object(snapshot, "_US_PAGE_SIZE", 2),
        patch.dict(screening_snapshot._SOURCE_HEALTH, {}, clear=True),
        patch("yfinance.screen", side_effect=responses) as screener,
    ):
        live = screening_snapshot.fetch_snapshot_with_fallback([], **options)
        assert [call.kwargs["offset"] for call in screener.call_args_list] == [0, 0, 2]
        assert list(live.industry) == ["Technology", "Technology", "Energy", "Technology"]
        assert live.attrs["snapshot_meta"]["requested_count"] == 4
        assert live.iloc[0].volume_ratio == 1.25
        assert live.iloc[0].pe_ratio == 16 and live.iloc[0].pb_ratio == 2.4
        assert (tmp_path / "pool.us.sectors.json").is_file()
        assert not (tmp_path / "pool.us.json").exists()
        screener.side_effect = TimeoutError("timeout")
        cached = screening_snapshot.fetch_snapshot_with_fallback([], **options)
        assert cached.attrs["snapshot_meta"]["stale"]
        session.return_value = (date(2026, 12, 14), False)
        with pytest.raises(RuntimeError):
            screening_snapshot.fetch_snapshot_with_fallback([], **options)


def test_quality_filters_and_hard_cap_without_llm():
    day = date(2026, 12, 11)
    rows = [
        screening_snapshot_us._sector_quote_row(
            _sector_quote(code, marketCap=cap), sector, day,
        )
        for code, sector, cap in [
            ("NVDA", "Technology", 3e9), ("MSFT", "Technology", 3e9),
            ("AAPL", "Technology", 3e9), ("XOM", "Energy", 3e9), ("CVX", "Energy", 1.5e9),
        ]
    ]
    with patch.object(screening_pipeline, "fetch_snapshot_with_fallback", return_value=pd.DataFrame(rows)):
        result = screening_pipeline.screen(
            "us_momentum_quality", market="us", use_llm=False, daily_enrich=False,
            post_analyzers=[], config=ScreeningRuntimeConfig(portfolio_diversity_enabled=False),
        )
    assert result.after_filter_count == 4
    assert len(result.effective_factor_weights) == 6
    assert len(result.picks) == 3
    assert sum(p.industry == "Technology" for p in result.picks) == 2
    assert all(p.total_mv >= 2e9 for p in result.picks)


def test_quality_custom_pool_respects_tickers_and_reports_effective_strategy():
    frame = pd.DataFrame([{
        "code": "COST", "name": "Costco", "price": 400, "change_pct": 2,
        "volume_ratio": 1.2, "amount": 1e8, "total_mv": None, "industry": "",
    }])
    with (
        patch.object(screening_snapshot_us, "resolve_us_universe", return_value=(["COST"], "env")),
        patch.object(screening_snapshot_us, "fetch_us_sector_snapshot") as sector,
        patch.object(screening_snapshot_us, "fetch_us_snapshot", return_value=frame) as history,
        patch.object(screening_snapshot_us, "resolve_us_completed_session", return_value=(date(2026, 12, 11), False)),
    ):
        result = screening_pipeline.screen(
            "us_momentum_quality", market="us", use_llm=False, daily_enrich=False,
            post_analyzers=[], config=ScreeningRuntimeConfig(fallback_snapshot_path=None),
        )
    sector.assert_not_called()
    assert history.call_args.args[0] == ["COST"]
    assert result.snapshot_meta["strategy_fallback"] == result.strategy == "us_liquid_momentum"
    assert [p.code for p in result.picks] == ["COST"]
