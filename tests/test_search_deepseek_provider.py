# -*- coding: utf-8 -*-
"""
Tests for the DeepSeek Search provider: request shape, result mapping,
opt-in assembly behavior and key rotation. All HTTP traffic is mocked.
"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from typing import Optional
from unittest.mock import MagicMock, patch

# Mock newspaper before search_service import (optional dependency)
if "newspaper" not in sys.modules:
    mock_np = MagicMock()
    mock_np.Article = MagicMock()
    mock_np.Config = MagicMock()
    sys.modules["newspaper"] = mock_np

from src.search_service import DeepSeekSearchProvider, SearchService


def _response(status_code=200, payload=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    response.text = str(payload)
    return response


def _rfc3339_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _rfc3339_days_ago(days: int, *, origin: Optional[datetime] = None) -> str:
    """RFC 3339 timestamp relative to a clock so samples never expire."""
    base = origin or datetime.now(timezone.utc)
    return (base - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


class _FrozenDatetime(datetime):
    """datetime subclass with a pinned now() for clock-drift regressions."""

    _frozen: datetime = None  # type: ignore[assignment]

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        if tz is not None:
            return cls._frozen.astimezone(tz)
        return cls._frozen.replace(tzinfo=None)


class TestDeepSeekSearchProvider(unittest.TestCase):
    """Provider-level request and mapping behavior."""

    @patch("src.search_service._post_with_retry")
    def test_search_posts_query_and_maps_results(self, mock_post) -> None:
        # Freeze the provider clock 20 days ahead: sample dates must be
        # generated relative to the effective clock, never pinned to a
        # calendar date that drifts out of the freshness window.
        frozen_now = datetime.now(timezone.utc) + timedelta(days=20)
        _FrozenDatetime._frozen = frozen_now
        sample_date = _rfc3339_days_ago(1, origin=frozen_now)
        mock_post.return_value = _response(
            payload={
                "results": [
                    {
                        "rerank_score": 2.1,
                        "title": "Nvidia earnings preview",
                        "url": "https://www.example.com/nvda-earnings",
                        "snippet": "Nvidia faces two competing forces.",
                        "summary": "A much longer summary for models.",
                        "content": "",
                        "site_name": "Example News",
                        "site_icon": None,
                        "date": sample_date,
                        "authority": 3,
                    },
                    {
                        "title": "Nvidia guidance",
                        "url": "https://news.example.org/nvda",
                        "snippet": "",
                        "summary": "Guidance raised for the quarter.",
                        "content": "",
                        "site_name": None,
                        "date": None,
                        "authority": 2,
                    },
                    {
                        "title": "Empty URL dropped",
                        "url": "",
                        "snippet": "no url",
                        "date": None,
                    },
                ]
            }
        )

        with patch("src.search_service.datetime", _FrozenDatetime):
            resp = DeepSeekSearchProvider(["sk-test"]).search("NVDA latest news", max_results=5, days=7)

        self.assertTrue(resp.success)
        self.assertEqual(resp.provider, "DeepSeek")
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk-test")
        self.assertEqual(kwargs["json"], {"query": "NVDA latest news", "count": 6})

        self.assertEqual(
            [(r.title, r.url, r.source, r.snippet, r.published_date) for r in resp.results],
            [
                (
                    "Nvidia earnings preview",
                    "https://www.example.com/nvda-earnings",
                    "Example News",
                    "Nvidia faces two competing forces.",
                    sample_date,
                ),
                (
                    "Nvidia guidance",
                    "https://news.example.org/nvda",
                    "news.example.org",
                    "Guidance raised for the quarter.",
                    None,
                ),
            ],
        )

    @patch("src.search_service._post_with_retry")
    def test_stale_results_are_filtered_client_side(self, mock_post) -> None:
        mock_post.return_value = _response(
            payload={
                "results": [
                    {
                        "title": "Fresh item",
                        "url": "https://example.com/fresh",
                        "snippet": "fresh snippet",
                        "date": _rfc3339_now(),
                    },
                    {
                        "title": "Stale item",
                        "url": "https://example.com/stale",
                        "snippet": "stale snippet",
                        "date": "2020-01-01T00:00:00+00:00",
                    },
                    {
                        "title": "Undated item kept",
                        "url": "https://example.com/undated",
                        "snippet": "undated snippet",
                        "date": None,
                    },
                ]
            }
        )

        resp = DeepSeekSearchProvider(["sk-test"]).search("AAPL news", max_results=5, days=3)

        self.assertTrue(resp.success)
        self.assertEqual([r.url for r in resp.results], [
            "https://example.com/fresh",
            "https://example.com/undated",
        ])

    @patch("src.search_service._post_with_retry")
    def test_http_error_returns_failed_response(self, mock_post) -> None:
        mock_post.return_value = _response(
            status_code=401,
            payload={
                "error": {
                    "message": "Authentication Fails, Your api key is invalid",
                    "type": "authentication_error",
                    "param": None,
                    "code": "invalid_request_error",
                }
            },
        )

        resp = DeepSeekSearchProvider(["sk-test"]).search("query", max_results=5)

        self.assertFalse(resp.success)
        self.assertEqual(resp.results, [])
        self.assertEqual(resp.error_message, "Authentication Fails, Your api key is invalid")

    @patch("src.search_service._post_with_retry")
    def test_network_error_returns_failed_response(self, mock_post) -> None:
        import requests as requests_lib

        mock_post.side_effect = requests_lib.exceptions.RequestException("connection reset")

        resp = DeepSeekSearchProvider(["sk-test"]).search("query", max_results=5)

        self.assertFalse(resp.success)
        self.assertIn("connection reset", resp.error_message)

    def test_key_rotation_follows_base_class_cycle(self) -> None:
        provider = DeepSeekSearchProvider(["sk-one", "sk-two"])

        self.assertTrue(provider.is_available)
        self.assertEqual([provider._get_next_key(), provider._get_next_key()], ["sk-one", "sk-two"])

        provider._record_error("sk-one")
        self.assertTrue(provider.is_available)

    def test_missing_keys_marks_provider_unavailable(self) -> None:
        provider = DeepSeekSearchProvider([])
        self.assertFalse(provider.is_available)


class TestDeepSeekAssembly(unittest.TestCase):
    """Opt-in assembly: the provider must stay out of the chain unless explicitly enabled."""

    def test_disabled_by_default_even_with_keys(self) -> None:
        service = SearchService(deepseek_keys=["sk-test"])

        self.assertEqual([p.name for p in service._providers], [])

    def test_enabled_registers_provider(self) -> None:
        service = SearchService(deepseek_keys=["sk-test"], deepseek_search_enabled=True)

        self.assertEqual([p.name for p in service._providers], ["DeepSeek"])

    def test_enabled_without_keys_is_inert(self) -> None:
        service = SearchService(deepseek_keys=[], deepseek_search_enabled=True)

        self.assertEqual([p.name for p in service._providers], [])

    def test_positioned_before_searxng_when_enabled(self) -> None:
        service = SearchService(
            minimax_keys=["mm-test"],
            deepseek_keys=["sk-test"],
            deepseek_search_enabled=True,
            searxng_base_urls=["https://searx.example.org"],
        )

        self.assertEqual(
            [p.name for p in service._providers],
            ["MiniMax", "DeepSeek", "SearXNG"],
        )

    def test_deepseek_keys_not_leaked_into_chain_without_opt_in(self) -> None:
        """Existing DeepSeek LLM users must not be silently switched to paid search."""
        service = SearchService(
            minimax_keys=["mm-test"],
            deepseek_keys=["sk-llm-only"],
            deepseek_search_enabled=False,
            searxng_base_urls=["https://searx.example.org"],
        )

        self.assertEqual([p.name for p in service._providers], ["MiniMax", "SearXNG"])


class TestDeepSeekThroughSearchService(unittest.TestCase):
    """The real provider through search_stock_news."""

    @patch("src.search_service._post_with_retry")
    def test_search_stock_news_uses_deepseek_when_enabled(self, mock_post) -> None:
        mock_post.return_value = _response(
            payload={
                "results": [
                    {
                        "title": "Apple AAPL earnings preview",
                        "url": "https://finance.example.com/apple-aapl-earnings",
                        "snippet": "Apple (AAPL) reports quarterly results this week.",
                        "site_name": "Example Finance",
                        "date": _rfc3339_now(),
                    }
                ]
            }
        )
        service = SearchService(
            deepseek_keys=["sk-test"],
            deepseek_search_enabled=True,
            news_max_age_days=3,
            news_strategy_profile="short",
        )

        resp = service.search_stock_news("AAPL", "Apple", max_results=3)

        self.assertTrue(resp.success)
        self.assertEqual(resp.provider, "DeepSeek")
        self.assertEqual(
            [r.url for r in resp.results],
            ["https://finance.example.com/apple-aapl-earnings"],
        )


class TestDeepSeekQueryContract(unittest.TestCase):
    """Official API contract: query length cap and bounded-chain timeout budget."""

    @patch("src.search_service._post_with_retry")
    def test_overlong_query_truncated_to_api_limit(self, mock_post) -> None:
        """DeepSeek rejects queries over 128 chars with HTTP 400, which the base
        class then records as an API-key error and poisons key rotation."""
        mock_post.return_value = _response(payload={"results": []})

        original_query = (
            "AI artificial intelligence semiconductor chip shortage supply chain "
            "outlook latest developments market analysis worldwide global economy"
        )
        self.assertGreater(len(original_query), 128)

        resp = DeepSeekSearchProvider(["sk-test"]).search(original_query, max_results=5)

        self.assertTrue(resp.success)
        self.assertEqual(resp.query, original_query)
        _, kwargs = mock_post.call_args
        sent_query = kwargs["json"]["query"]
        self.assertLessEqual(len(sent_query), 128)
        self.assertEqual(sent_query, original_query[:128])

    @patch("src.search_service._post_with_retry")
    def test_request_timeout_fits_bounded_chain_budget(self, mock_post) -> None:
        """Screening hot-topic search gives the whole provider chain a 12s hard
        deadline (DSA_SCREENING_HOTSPOT_SEARCH_TIMEOUT_SECONDS). A provider that
        alone waits longer than that budget can never yield to SearXNG."""
        mock_post.return_value = _response(payload={"results": []})

        DeepSeekSearchProvider(["sk-test"]).search("budget check", max_results=5)

        _, kwargs = mock_post.call_args
        self.assertLessEqual(kwargs["timeout"], 10)


class TestDeepSeekClockDrift(unittest.TestCase):
    """Mapping samples must be generated relative to the effective clock."""

    @patch("src.search_service._post_with_retry")
    def test_mapping_survives_future_clock(self, mock_post) -> None:
        frozen_now = datetime.now(timezone.utc) + timedelta(days=20)
        _FrozenDatetime._frozen = frozen_now
        sample_date = _rfc3339_days_ago(1, origin=frozen_now)

        mock_post.return_value = _response(
            payload={
                "results": [
                    {
                        "title": "Fresh under frozen clock",
                        "url": "https://example.com/fresh",
                        "snippet": "fresh snippet",
                        "date": sample_date,
                    },
                    {
                        "title": "Undated item kept",
                        "url": "https://example.com/undated",
                        "snippet": "undated snippet",
                        "date": None,
                    },
                ]
            }
        )

        with patch("src.search_service.datetime", _FrozenDatetime):
            resp = DeepSeekSearchProvider(["sk-test"]).search("AAPL news", max_results=5, days=7)

        self.assertTrue(resp.success)
        self.assertEqual([r.url for r in resp.results], [
            "https://example.com/fresh",
            "https://example.com/undated",
        ])


class TestDeepSeekEventFallback(unittest.TestCase):
    """A successful-but-empty DeepSeek response must not shadow SearXNG."""

    def test_stock_events_falls_through_empty_success_to_searxng(self) -> None:
        service = SearchService(
            deepseek_keys=["sk-test"],
            deepseek_search_enabled=True,
            searxng_base_urls=["https://searx.example.org"],
        )
        searxng_payload = {
            "results": [
                {
                    "title": "Moutai annual report forecast",
                    "url": "https://searx.example.org/moutai-annual",
                    "content": "Company preannounces results.",
                    "publishedDate": None,
                }
            ]
        }

        with patch(
            "src.search_service._post_with_retry",
            return_value=_response(payload={"results": []}),
        ) as mock_post, patch(
            "src.search_service._get_with_retry",
            return_value=_response(payload=searxng_payload),
        ) as mock_get:
            resp = service.search_stock_events("600519", "Moutai")

        self.assertTrue(resp.success)
        self.assertEqual(resp.provider, "SearXNG")
        self.assertEqual([r.url for r in resp.results], ["https://searx.example.org/moutai-annual"])
        mock_post.assert_called_once()
        mock_get.assert_called_once()


class TestDeepSeekSearchEnabledParsing(unittest.TestCase):
    """DEEPSEEK_SEARCH_ENABLED is a paid opt-in: unknown values must fail closed."""

    def _load(self, enabled_value: Optional[str]) -> bool:
        from src.config import Config

        env = {"DEEPSEEK_API_KEYS": "sk-test"}
        if enabled_value is not None:
            env["DEEPSEEK_SEARCH_ENABLED"] = enabled_value
        with patch.object(Config, "_parse_litellm_yaml", return_value=[]), patch.object(
            Config, "_parse_stock_email_groups", return_value=[]
        ), patch("src.config.setup_env"), patch.dict(
            "os.environ", env, clear=True
        ):
            configured = Config._load_from_env()
        return bool(configured.deepseek_search_enabled)

    def test_typo_values_fail_closed(self) -> None:
        for typo in ("flase", "disabled", "ture", "enabled maybe"):
            with self.subTest(typo=typo):
                self.assertFalse(self._load(typo))

    def test_recognized_truthy_values_enable(self) -> None:
        for truthy in ("1", "true", "TRUE", "Yes", "on"):
            with self.subTest(truthy=truthy):
                self.assertTrue(self._load(truthy))

    def test_recognized_falsey_and_missing_values_disable(self) -> None:
        for falsey in ("0", "false", "no", "off", "  "):
            with self.subTest(falsey=falsey):
                self.assertFalse(self._load(falsey))
        self.assertFalse(self._load(None))


if __name__ == "__main__":
    unittest.main()
