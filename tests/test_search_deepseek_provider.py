# -*- coding: utf-8 -*-
"""
Tests for the DeepSeek Search provider: request shape, result mapping,
opt-in assembly behavior and key rotation. All HTTP traffic is mocked.
"""

import sys
import unittest
from datetime import datetime, timezone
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


class TestDeepSeekSearchProvider(unittest.TestCase):
    """Provider-level request and mapping behavior."""

    @patch("src.search_service._post_with_retry")
    def test_search_posts_query_and_maps_results(self, mock_post) -> None:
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
                        "date": "2026-12-04T08:00:00+00:00",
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
                    "2026-12-04T08:00:00+00:00",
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


if __name__ == "__main__":
    unittest.main()
