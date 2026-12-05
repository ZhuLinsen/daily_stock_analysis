# -*- coding: utf-8 -*-
"""Tests for the optional AssetFeed classifier filter (HTTP is mocked)."""

from unittest.mock import MagicMock, patch

import requests

from src.search_service import SearchResponse, SearchResult, SearchService
from src.services import assetfeed_classifier as mod


def _items():
    return [
        SearchResult(title="Earnings beat", snippet="Revenue up", url="https://a.example", source="a"),
        SearchResult(title="Join my VIP signals", snippet="100x guaranteed", url="https://b.example", source="b"),
    ]


def _resp(promo, direction="neutral"):
    r = MagicMock()
    r.json.return_value = {"data": {"labels": {"promo": {"label": promo}, "direction": direction}}}
    return r


def test_no_key_is_noop(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    with patch.object(mod.requests, "post") as post:
        items = _items()
        assert mod.filter_promo(items) == items
        post.assert_not_called()


def test_drops_pure_promo_and_tags_direction(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "k")
    with patch.object(mod.requests, "post", side_effect=[_resp("none", "long"), _resp("pure")]) as post:
        kept = mod.filter_promo(_items())
    assert [i.title for i in kept] == ["Earnings beat"]
    assert kept[0].relevance_reasons == ["AssetFeed direction: long"]
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer k"}
    assert post.call_args.args[0] == "https://api.assetfeed.com/api/v1/classifier/classify"


def test_embedded_promo_is_kept(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "k")
    with patch.object(mod.requests, "post", return_value=_resp("embedded")):
        assert len(mod.filter_promo(_items())) == 2


def test_http_error_keeps_all(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "k")
    with patch.object(mod.requests, "post", side_effect=requests.ConnectionError("down")):
        assert len(mod.filter_promo(_items())) == 2


def test_news_admission_uses_filter(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "k")
    response = SearchResponse(query="q", results=_items(), provider="p")
    with patch.object(mod.requests, "post", side_effect=[_resp("none"), _resp("pure")]):
        out = SearchService._filter_ranked_news_for_context(response, log_scope="t")
    assert [i.title for i in out.results] == ["Earnings beat"]
