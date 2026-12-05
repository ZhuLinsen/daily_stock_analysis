"""Optional AssetFeed classifier: tag news items with a direction and drop pure promo.

Enabled only when ASSETFEED_API_KEY is set. Fail-open: any error keeps the items as they are.
"""

import logging
import os
from typing import List

import requests

logger = logging.getLogger(__name__)

CLASSIFY_URL = "https://api.assetfeed.com/api/v1/classifier/classify"
_TIMEOUT_SECONDS = 10
_MAX_ITEMS = 20  # the API allows 20 requests per minute


def _classify(text: str, api_key: str) -> dict:
    resp = requests.post(
        CLASSIFY_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        files={"text": (None, text[:6000])},
        timeout=_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    return (resp.json().get("data") or {}).get("labels") or {}


def filter_promo(items: List) -> List:
    """Drop items labelled promo=pure; add the direction label to relevance_reasons."""
    api_key = os.getenv("ASSETFEED_API_KEY", "").strip()
    if not api_key or not items:
        return items

    kept = []
    for index, item in enumerate(items):
        if index >= _MAX_ITEMS:
            kept.append(item)
            continue
        try:
            labels = _classify(f"{item.title}\n{item.snippet}", api_key)
        except Exception as exc:  # fail-open so news search never depends on this service
            logger.warning("AssetFeed classifier unavailable, keeping remaining items: %s", exc)
            kept.extend(items[index:])
            break
        if (labels.get("promo") or {}).get("label") == "pure":
            logger.info("AssetFeed classifier dropped promo item: %s", item.url)
            continue
        direction = labels.get("direction")
        if direction in ("long", "short", "neutral"):
            item.relevance_reasons = [*(item.relevance_reasons or []), f"AssetFeed direction: {direction}"]
        kept.append(item)
    return kept
