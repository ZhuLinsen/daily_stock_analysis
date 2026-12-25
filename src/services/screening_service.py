# -*- coding: utf-8 -*-
"""DSA-native stock screening service.

The bundled screening implementation incorporates code derived from AlphaSift;
see ``THIRD_PARTY_NOTICES.md`` and per-file headers for attribution.
"""

from __future__ import annotations

import importlib
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from functools import partial
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from fastapi import HTTPException
from pydantic import BaseModel, Field

from data_provider.board_rankings import is_broad_hotspot_board
from src.config import Config, get_configured_llm_models, normalize_llm_channel_api_surface
from src.services.screening import REFERENCE_PROJECT, REFERENCE_REVISION, __version__ as SCREENING_VERSION
from src.services.screening import hotspot as screening_hotspot
from src.services.screening.config import (
    Config as ScreeningPipelineConfig,
    get_screening_env,
    resolve_screening_env,
    screening_runtime_env,
)
from src.services.screening.dsa_provider import (
    extract_dsa_board_industry,
    is_placeholder_stock_name,
)
from src.services.screening.normalize import canonical_ticker_match_key
from src.services.screening.pipeline import screen as run_screening_pipeline
from src.services.screening.source_guard import parse_source_timeout_seconds
from src.services.screening.strategy import list_strategies as load_screening_strategies
from src.storage import DatabaseManager
from src.utils.data_processing import (
    normalize_non_finite_json_values as _remove_non_finite_json_values,
)
from src.utils.sanitize import sanitize_diagnostic_text

logger = logging.getLogger(__name__)

SCREENING_MANAGED_LITELLM_PROVIDERS = frozenset({"gemini", "vertex_ai", "anthropic", "openai", "deepseek"})
SCREENING_CONTRACT_VERSION = "1"
DSA_ENRICHMENT_MAX_CANDIDATES = 3
DSA_PRE_RANK_CONTEXT_MAX_CANDIDATES = 3
DSA_SCREENING_LLM_CANDIDATE_MULTIPLIER = 2
DSA_SCREENING_LLM_MAX_CANDIDATES = 12
DSA_SCREENING_DAILY_FETCH_RETRIES = 3
DSA_SCREENING_SNAPSHOT_SOURCE_PRIORITY = "sina,efinance,akshare_em,em_datacenter"
DSA_SCREENING_SNAPSHOT_SOURCE_PRIORITY_WITH_TUSHARE = "tushare,sina,efinance,akshare_em,em_datacenter"
DSA_SCREENING_CANDIDATE_CONTEXT_PROVIDERS = "news,fund_flow,announcement,quote"
DSA_SCREENING_DATA_DIR = Path("data") / "screening"
DSA_SCREENING_HOTSPOT_CACHE_PATH = DSA_SCREENING_DATA_DIR / "hotspots.json"
DSA_SCREENING_HOTSPOT_HISTORY_PATH = DSA_SCREENING_DATA_DIR / "hotspot.history.jsonl"
DSA_SCREENING_MIN_HOTSPOT_CACHE_COUNT = 3
DSA_SCREENING_HOTSPOT_DETAIL_CACHE_TTL_SECONDS = 30 * 60
DSA_SCREENING_HOTSPOT_EVENT_SUMMARY_MAX_CHARS = 90
DSA_SCREENING_WHY_NOW_MAX_AGE_DAYS = 30
DSA_SCREENING_HOTSPOT_PREFETCH_DETAIL_COUNT = 8
DSA_SCREENING_HOTSPOT_CALL_TIMEOUT_SECONDS = 8
DSA_SCREENING_HOTSPOT_SEARCH_TIMEOUT_SECONDS = 12
DSA_SCREENING_HOTSPOT_UNAVAILABLE_CODE = "eastmoney_hotspot_unavailable"
DSA_SCREENING_HOTSPOT_UNAVAILABLE_MESSAGE = "热点源连接中断，暂无可用缓存。"
DSA_SCREENING_HOTSPOT_CONNECTIVITY_ERROR_MARKERS = (
    "remote disconnected",
    "remote end closed connection",
    "connection aborted",
    "connection reset",
    "connection refused",
    "connection timed out",
    "read timed out",
    "connecttimeout",
    "readtimeout",
    "max retries exceeded",
    "chunkedencodingerror",
    "protocolerror",
    "incompleteread",
)
_DSA_FETCHER_MANAGER_LOCK = threading.RLock()
_DSA_FETCHER_MANAGER: Any = None
_FUNDAMENTAL_BLOCKS = ("valuation", "growth", "earnings", "institution", "capital_flow", "boards")
_DSA_HOTSPOT_CALL_DEADLINE: ContextVar[Optional[float]] = ContextVar(
    "dsa_hotspot_call_deadline",
    default=None,
)


def _safe_float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _resolve_screening_data_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    configured = _env_text(get_screening_env(env).get("SCREENING_DATA_DIR"))
    if configured:
        return Path(configured)
    return DSA_SCREENING_DATA_DIR


def _screening_hotspot_cache_path() -> Path:
    if _env_text(get_screening_env().get("SCREENING_DATA_DIR")):
        return _resolve_screening_data_dir() / "hotspots.json"
    return DSA_SCREENING_HOTSPOT_CACHE_PATH


def _screening_hotspot_history_path() -> Path:
    if _env_text(get_screening_env().get("SCREENING_DATA_DIR")):
        return _resolve_screening_data_dir() / "hotspot.history.jsonl"
    return DSA_SCREENING_HOTSPOT_HISTORY_PATH


def _screening_hotspot_detail_cache_dir() -> Path:
    return _resolve_screening_data_dir() / "hotspot_details"


def _screening_hotspot_detail_cache_path(*, provider: str, topic: str) -> Path:
    provider_text = re.sub(r"[^A-Za-z0-9_.-]+", "_", _env_text(provider) or "akshare")
    digest = hashlib.sha1(f"{provider_text}\0{_env_text(topic)}".encode("utf-8")).hexdigest()
    return _screening_hotspot_detail_cache_dir() / f"{provider_text}.{digest}.json"


def _parse_cache_datetime(value: Any) -> Optional[datetime]:
    text = _env_text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _strip_hotspot_search_augmentation(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return the cacheable hotspot detail without request-scoped search data."""
    base = dict(payload)
    for key in ("route", "timeline"):
        rows = base.get(key)
        if isinstance(rows, list):
            base[key] = [
                item
                for item in rows
                if not (isinstance(item, dict) and bool(item.get("search_result")))
            ]
    base.pop("news_search_requested", None)
    base.pop("news_search_status", None)
    return base


def _load_screening_hotspot_detail_cache(
    *,
    provider: str,
    topic: str,
    allow_stale: bool = False,
) -> Optional[Dict[str, Any]]:
    cache_path = _screening_hotspot_detail_cache_path(provider=provider, topic=topic)
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("Failed to read Screening hotspot detail cache from %s: %s", cache_path, exc)
        return None

    payload = raw.get("payload") if isinstance(raw, dict) else None
    if not isinstance(payload, dict):
        return None
    cached_at = raw.get("cached_at") or payload.get("cached_at")
    cached_dt = _parse_cache_datetime(cached_at)
    if cached_dt is None:
        return None
    age_seconds = max(0.0, (datetime.now(timezone.utc) - cached_dt).total_seconds())
    stale = age_seconds > DSA_SCREENING_HOTSPOT_DETAIL_CACHE_TTL_SECONDS
    if stale and not allow_stale:
        return None

    cached = _ensure_hotspot_detail_compat_fields(
        _strip_hotspot_search_augmentation(payload)
    )
    cached.update({
        "enabled": True,
        "provider": provider or cached.get("provider") or "akshare",
        "cache_used": True,
        "cached_at": cached_at,
        "stale": bool(cached.get("stale") or stale),
    })
    if stale:
        cached["fallback_used"] = True
        cached["stale_age_seconds"] = round(age_seconds, 1)
    return _remove_non_finite_json_values(cached)


def _write_screening_hotspot_detail_cache(*, provider: str, topic: str, payload: Dict[str, Any]) -> None:
    cache_path = _screening_hotspot_detail_cache_path(provider=provider, topic=topic)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cleaned = _remove_non_finite_json_values(
            _ensure_hotspot_detail_compat_fields(
                _strip_hotspot_search_augmentation(payload)
            )
        )
        cached_at = _utc_now_iso()
        cache_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": provider or cleaned.get("provider") or "akshare",
                    "topic": topic,
                    "cached_at": cached_at,
                    "payload": cleaned,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("Failed to write Screening hotspot detail cache for %s: %s", topic, exc)


def _ensure_hotspot_detail_compat_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Keep old and new Screening hotspot detail consumers on the same shape."""
    stocks = payload.get("stocks")
    leader_stocks = payload.get("leader_stocks")
    if not isinstance(stocks, list):
        stocks = []
    if not isinstance(leader_stocks, list) or not leader_stocks:
        nested_leader_stocks = _extract_nested_hotspot_leader_stocks(payload)
        leader_stocks = nested_leader_stocks or (leader_stocks if isinstance(leader_stocks, list) else [])
    if not stocks and leader_stocks:
        stocks = leader_stocks
    if not leader_stocks and stocks:
        leader_stocks = stocks
    payload["stocks"] = stocks
    payload["leader_stocks"] = leader_stocks
    payload["stock_count"] = len(stocks)
    return payload


def _extract_nested_hotspot_leader_stocks(payload: Dict[str, Any]) -> List[Any]:
    for key in ("summary_detail", "summary"):
        summary = payload.get(key)
        if not isinstance(summary, dict):
            continue
        leader_stocks = summary.get("leader_stocks")
        if isinstance(leader_stocks, list) and leader_stocks:
            return leader_stocks
    return []


def _load_screening_hotspot_cache(*, provider: str, top: int) -> Optional[Dict[str, Any]]:
    cache_path = _screening_hotspot_cache_path()
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("Failed to read Screening hotspot cache from %s: %s", cache_path, exc)
        return None

    payload = _normalize_screening_hotspot_cache_payload(raw)
    if not isinstance(payload, dict):
        return None
    hotspots = payload.get("hotspots")
    if not isinstance(hotspots, list) or not hotspots:
        return None

    top_count = max(1, min(int(top or 12), 50))
    if len(hotspots) < min(DSA_SCREENING_MIN_HOTSPOT_CACHE_COUNT, top_count):
        logger.info(
            "Ignoring Screening hotspot cache with too few rows: %s < %s",
            len(hotspots),
            min(DSA_SCREENING_MIN_HOTSPOT_CACHE_COUNT, top_count),
        )
        return None

    selected = hotspots[:top_count]
    cached = dict(payload)
    cached.update({
        "enabled": True,
        "provider": provider or payload.get("provider") or "akshare",
        "hotspots": selected,
        "hotspot_count": len(selected),
        "cache_used": True,
        "cached_at": raw.get("cached_at") or payload.get("cached_at"),
    })
    cached["source_errors"] = list(cached.get("source_errors") or [])
    return _remove_non_finite_json_values(cached)


def _normalize_screening_hotspot_cache_payload(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    payload = raw.get("payload")
    if isinstance(payload, dict):
        return payload
    hotspots = raw.get("hotspots")
    if not isinstance(hotspots, list):
        return None
    metadata_raw = raw.get("metadata")
    metadata: Dict[str, Any] = metadata_raw if isinstance(metadata_raw, dict) else {}
    cached_at = raw.get("cached_at") or raw.get("generated_at") or metadata.get("generated_at")
    return {
        "enabled": True,
        "provider": _env_text(metadata.get("provider")) or "akshare",
        "provider_used": _env_text(metadata.get("provider_used")),
        "fallback_used": False,
        "cache_used": False,
        "cached_at": cached_at,
        "schema_version": raw.get("schema_version") or metadata.get("schema_version"),
        "source_errors": _list_text_values(raw.get("source_errors") or metadata.get("source_errors")),
        "stale": bool(raw.get("stale") or metadata.get("stale") or False),
        "stale_age_hours": raw.get("stale_age_hours") or metadata.get("stale_age_hours"),
        "hotspots": hotspots,
        "hotspot_count": len(hotspots),
    }


@dataclass(frozen=True)
class _HotspotSearchAugmentation:
    routes: List[Dict[str, Any]]
    status: str


def _build_hotspot_event_routes_from_search(topic: str) -> _HotspotSearchAugmentation:
    topic_text = _env_text(topic)
    if not topic_text:
        return _HotspotSearchAugmentation(routes=[], status="unavailable")
    try:
        service = _get_dsa_search_service()
        if not getattr(service, "is_available", False):
            return _HotspotSearchAugmentation(routes=[], status="unavailable")
        configured_timeout = parse_source_timeout_seconds(
            "SCREENING_HOTSPOT_SEARCH_TIMEOUT_SEC",
            default=DSA_SCREENING_HOTSPOT_SEARCH_TIMEOUT_SECONDS,
        )
        response = service.search_topic_news_bounded(
            topic_text,
            max_results=3,
            focus_keywords=[f'"{topic_text}"', "A股", "最新消息", "催化"],
            # Bounded search owns a killable subprocess and therefore always
            # needs a concrete hard deadline. Disabling the caller-side
            # screening guard falls back to this safety ceiling.
            timeout_seconds=(
                configured_timeout
                if configured_timeout is not None
                else float(DSA_SCREENING_HOTSPOT_SEARCH_TIMEOUT_SECONDS)
            ),
        )
    except Exception as exc:
        logger.info("Screening hotspot event search skipped for %s: %s", topic_text, exc)
        return _HotspotSearchAugmentation(routes=[], status="unavailable")

    if not bool(getattr(response, "success", False)):
        return _HotspotSearchAugmentation(routes=[], status="unavailable")
    routes: List[Dict[str, Any]] = []
    for result in list(getattr(response, "results", []) or []):
        title = _env_text(getattr(result, "title", ""))
        snippet = _env_text(getattr(result, "snippet", ""))
        if not title and not snippet:
            continue
        url = _normalize_external_http_url(getattr(result, "url", ""))
        if not url:
            continue
        published = _env_text(getattr(result, "published_date", ""))
        source = _env_text(getattr(result, "source", "")) or _env_text(getattr(response, "provider", "")) or "news_search"
        description = _summarize_hotspot_news_event(
            topic=topic_text,
            title=title,
            snippet=snippet,
        )
        if not description:
            continue
        # Never fabricate a date for news without one. When neither the
        # provider date nor the description carries a parseable date, keep
        # the date fields empty and mark the route as date-unknown so the
        # UI/API can display "日期未知" instead of pretending the event
        # happened today.
        date = _extract_date_text(published) or _extract_date_text(description)
        date_unknown = not date
        routes.append({
            "title": _truncate_text(title, 48) or "消息催化",
            "description": description,
            "source": source,
            "date": date,
            "published_at": published or date,
            "date_unknown": date_unknown,
            "url": url,
            "search_result": True,
        })
        if len(routes) >= 2:
            break
    return _HotspotSearchAugmentation(
        routes=routes,
        status="available" if routes else "no_results",
    )


def _normalize_external_http_url(value: Any) -> str:
    """Accept only absolute HTTP(S) links for user-visible search events."""
    text = _env_text(value)
    if not text:
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return text


def _with_hotspot_search_augmentation(payload: Dict[str, Any], *, topic: str) -> Dict[str, Any]:
    """Attach opt-in search results to one response without changing its base detail."""
    augmented = _strip_hotspot_search_augmentation(payload)
    search_result = _build_hotspot_event_routes_from_search(topic)
    search_routes = search_result.routes
    if search_routes:
        route = augmented.get("route")
        existing_routes = route if isinstance(route, list) else []
        timeline = augmented.get("timeline")
        existing_timeline = timeline if isinstance(timeline, list) else []
        combined_routes = [*search_routes, *existing_routes]
        augmented["route"] = combined_routes
        # Search is an additive response-only augmentation. Keep raw timeline
        # records under their existing field instead of replacing them with the
        # display-oriented route summaries.
        augmented["timeline"] = [*search_routes, *existing_timeline]
    augmented["news_search_requested"] = True
    augmented["news_search_status"] = search_result.status
    return _remove_non_finite_json_values(augmented)


def _summarize_hotspot_news_event(*, topic: str, title: str, snippet: str) -> str:
    compact_text = _compact_hotspot_news_text(title=title, snippet=snippet)
    return _summarize_hotspot_news_event_locally(topic=topic, text=compact_text)


def _summarize_hotspot_news_event_locally(*, topic: str, text: str) -> str:
    cleaned = _strip_hotspot_news_noise(text)
    if not cleaned:
        return ""
    catalyst = _extract_hotspot_catalyst_phrase(cleaned)
    impacts = _extract_hotspot_impact_phrases(cleaned)
    if catalyst and impacts:
        summary = f"{catalyst}，带动{impacts}发酵。"
    elif catalyst:
        summary = f"{catalyst}，市场关注{topic}相关产业链机会。"
    else:
        summary = _first_meaningful_hotspot_sentence(cleaned)
    summary = _truncate_text(summary, DSA_SCREENING_HOTSPOT_EVENT_SUMMARY_MAX_CHARS).rstrip(".。…")
    return _truncate_text(f"{summary}。", DSA_SCREENING_HOTSPOT_EVENT_SUMMARY_MAX_CHARS)


def _strip_hotspot_news_noise(text: str) -> str:
    cleaned = _normalize_inline_text(text)
    cleaned = re.sub(r"【[^】]{1,24}】", " ", cleaned)
    cleaned = re.sub(r"\[[^\]]{1,24}\]", " ", cleaned)
    cleaned = re.sub(r"\b20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?\b", " ", cleaned)
    cleaned = re.sub(r"\b\d{1,2}:\d{2}\b", " ", cleaned)
    cleaned = re.sub(r"\([^)]{0,18}\d+\.\d+[^)]{0,18}\)", " ", cleaned)
    cleaned = re.sub(r"（[^）]{0,18}\d+\.\d+[^）]{0,18}）", " ", cleaned)
    cleaned = re.sub(r"截至[^。；;]*", " ", cleaned)
    cleaned = re.sub(r"(建议关注|后续建议|风险提示|投资建议)[^。；;]*", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" ，,；;。.")


def _extract_hotspot_catalyst_phrase(text: str) -> str:
    patterns = (
        r"以[^，。；;]{1,12}代[^，。；;]{1,12}",
        r"[^，。；;]{1,18}(涨价|价格上行|供需偏紧|供应紧张|资源增储|订单增长|政策催化|出口管制|减产|并购重组|技术突破)[^，。；;]{0,24}",
        r"[^，。；;]{1,18}(替代|国产替代|需求增长|景气上行)[^，。；;]{0,24}",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return _normalize_inline_text(match.group(0)).strip(" ，,；;。.")
    return ""


def _extract_hotspot_impact_phrases(text: str) -> str:
    impacts: List[str] = []
    keyword_groups = (
        ("小金属", ("小金属", "钼", "钨", "锑", "锗", "铟")),
        ("有色金属", ("有色", "铜", "铝", "锌", "铅")),
        ("相关个股", ("涨停", "异动", "走强", "大涨", "拉升")),
        ("产业链", ("产业链", "上游", "下游", "材料", "资源")),
    )
    for label, keywords in keyword_groups:
        if any(keyword in text for keyword in keywords) and label not in impacts:
            impacts.append(label)
    return "、".join(impacts[:3])


def _first_meaningful_hotspot_sentence(text: str) -> str:
    sentences = [
        _normalize_inline_text(item).strip(" ，,；;。.")
        for item in re.split(r"[。！？!?；;]", text)
        if _normalize_inline_text(item)
    ]
    for sentence in sentences:
        if len(sentence) >= 8 and not re.search(r"(现价|成交额|涨跌幅|换手率|建议关注|截至)", sentence):
            return sentence
    return sentences[0] if sentences else text


def _compact_hotspot_news_text(*, title: str, snippet: str) -> str:
    title_text = _normalize_inline_text(title)
    snippet_text = _normalize_inline_text(snippet)
    if title_text and snippet_text.startswith(title_text):
        snippet_text = snippet_text[len(title_text):].lstrip(" ：:，,。;；")
    if title_text and snippet_text == title_text:
        snippet_text = ""
    text = "。".join(part for part in (title_text, snippet_text) if part)
    text = re.sub(r"(\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?)\s+\d{1,2}:\d{2}", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_inline_text(value: Any) -> str:
    text = _env_text(value)
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _truncate_text(text: str, max_chars: int) -> str:
    text = _normalize_inline_text(text)
    if len(text) <= max_chars:
        return text
    sentence_parts = re.split(r"(?<=[。！？!?；;])", text)
    summary = ""
    for part in sentence_parts:
        if not part:
            continue
        if len(summary) + len(part) > max_chars:
            break
        summary += part
    if summary:
        return summary.rstrip("，,；;：: ")[:max_chars].rstrip("，,；;：: ") + "..."
    return text[: max(0, max_chars - 3)].rstrip("，,；;：: ") + "..."


def _extract_date_text(text: str) -> str:
    match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text or "")
    if not match:
        return ""
    year, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _hotspot_rows_are_thin(rows: List[Any], *, top: int) -> bool:
    if len(rows) < min(DSA_SCREENING_MIN_HOTSPOT_CACHE_COUNT, max(1, top)):
        return True
    rich_count = 0
    metric_count = 0
    for item in rows:
        if not isinstance(item, dict):
            continue
        if item.get("change_pct") is not None or item.get("changePct") is not None:
            rich_count += 1
        if (
            item.get("trend_score") is not None
            or item.get("trendScore") is not None
            or item.get("persistence_score") is not None
            or item.get("persistenceScore") is not None
        ):
            metric_count += 1
    return rich_count == 0 or metric_count == 0


def _snake_to_camel(value: str) -> str:
    parts = value.split("_")
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])


def _enrich_hotspot_rows_from_provider(rows: List[Any], provider: Any, *, top: int) -> List[Dict[str, Any]]:
    try:
        provider_rows = provider.hotspot_rows(top=max(top, len(rows), 30))
    except Exception as exc:
        logger.warning("Screening hotspot metric enrichment failed: %s", exc)
        return [dict(item) if isinstance(item, dict) else item for item in rows]
    by_topic: Dict[str, Dict[str, Any]] = {}
    for item in provider_rows or []:
        if not isinstance(item, dict):
            continue
        topic = _env_text(item.get("topic") or item.get("name"))
        if topic:
            by_topic[topic] = item
        name = _env_text(item.get("name"))
        if name and "·" in name:
            by_topic[name.split("·")[-1].strip()] = item
    enriched: List[Dict[str, Any]] = []
    for raw in rows:
        if not isinstance(raw, dict):
            enriched.append(raw)
            continue
        item = dict(raw)
        topic = _env_text(item.get("topic") or item.get("name"))
        provider_item = by_topic.get(topic)
        if not provider_item:
            enriched.append(item)
            continue
        for key in (
            "change_pct",
            "heat_score",
            "trend_score",
            "persistence_score",
            "observations",
            "stage",
            "state",
            "sample_stock_count",
            "leaders",
            "theme_group",
        ):
            camel_key = _snake_to_camel(key)
            if item.get(key) in (None, "", [], {}) and item.get(camel_key) in (None, "", [], {}):
                value = provider_item.get(key)
                if value not in (None, "", [], {}):
                    item[key] = value
        if item.get("name") in (None, "", topic):
            item["name"] = provider_item.get("name") or topic
        enriched.append(item)
    return enriched


def _write_screening_hotspot_cache(payload: Dict[str, Any]) -> None:
    cache_path = _screening_hotspot_cache_path()
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cached_at = _utc_now_iso()
        cache_payload = dict(payload)
        cache_payload["cache_used"] = False
        cache_payload["cached_at"] = cached_at
        current_hotspots = cache_payload.get("hotspots")
        if not isinstance(current_hotspots, list):
            current_hotspots = []
            cache_payload["hotspots"] = current_hotspots
        existing_payload = _load_screening_hotspot_cache_payload_for_write(cache_path)
        if isinstance(existing_payload, dict):
            existing_provider = _env_text(existing_payload.get("provider"))
            current_provider = _env_text(cache_payload.get("provider"))
            existing_hotspots = existing_payload.get("hotspots")
            if (
                isinstance(existing_hotspots, list)
                and existing_hotspots
                and (not current_provider or not existing_provider or existing_provider == current_provider)
            ):
                merged_hotspots = _merge_screening_hotspot_cache_rows(current_hotspots, existing_hotspots)
                if len(merged_hotspots) > len(current_hotspots):
                    cache_payload["hotspots"] = merged_hotspots
                    cache_payload["hotspot_count"] = len(merged_hotspots)
                    cache_payload["details"] = _merge_screening_hotspot_cache_details(
                        cache_payload.get("details"),
                        existing_payload.get("details"),
                    )
        cache_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "generated_at": cached_at,
                    "cached_at": cached_at,
                    "metadata": {
                        "schema_version": 2,
                        "asset_type": "hotspot_cache",
                        "provider": cache_payload.get("provider"),
                        "provider_used": cache_payload.get("provider_used"),
                        "row_count": len(cache_payload.get("hotspots") or []),
                        "source_errors": _list_text_values(cache_payload.get("source_errors")),
                    },
                    "hotspots": cache_payload.get("hotspots") or [],
                    "payload": cache_payload,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("Failed to write Screening hotspot cache to %s: %s", cache_path, exc)


def _merge_screening_hotspot_cache_rows(current_rows: List[Any], existing_rows: List[Any]) -> List[Any]:
    merged: List[Any] = []
    seen_topics: set[str] = set()
    target_count = max(len(current_rows), len(existing_rows))

    def append_rows(rows: List[Any]) -> None:
        for row in rows:
            if isinstance(row, dict):
                topic = _hotspot_topic_from_row(row)
                if topic:
                    if topic in seen_topics:
                        continue
                    seen_topics.add(topic)
                merged.append(dict(row))
                continue
            if row in merged:
                continue
            merged.append(row)

    append_rows(current_rows)
    append_rows(existing_rows)
    return merged[:target_count]


def _merge_screening_hotspot_cache_details(current_details: Any, existing_details: Any) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    if isinstance(existing_details, dict):
        merged.update(existing_details)
    if isinstance(current_details, dict):
        merged.update(current_details)
    return merged


def _load_screening_hotspot_cache_payload_for_write(cache_path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("Failed to read existing Screening hotspot cache from %s: %s", cache_path, exc)
        return None
    return _normalize_screening_hotspot_cache_payload(raw)


def _hotspot_topic_from_row(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    return _env_text(row.get("topic") or row.get("name") or row.get("canonical_topic"))


def _attach_cached_hotspot_details(
    payload: Dict[str, Any],
    *,
    provider: str,
    top: int,
) -> Dict[str, Any]:
    rows = payload.get("hotspots")
    if not isinstance(rows, list) or not rows:
        return payload
    details = dict(payload.get("details") if isinstance(payload.get("details"), dict) else {})
    for row in rows[:max(0, min(int(top or 0), DSA_SCREENING_HOTSPOT_PREFETCH_DETAIL_COUNT))]:
        topic = _hotspot_topic_from_row(row)
        if not topic or topic in details:
            continue
        cached = _load_screening_hotspot_detail_cache(provider=provider, topic=topic)
        if cached is not None:
            details[topic] = cached
    if details:
        attached = dict(payload)
        attached["details"] = _remove_non_finite_json_values(details)
        return attached
    return payload


def _empty_screening_hotspot_payload(
    *,
    provider: str,
    provider_used: str = "",
    source_errors: Optional[List[str]] = None,
    message: str = "",
) -> Dict[str, Any]:
    return {
        "enabled": True,
        "provider": provider,
        "provider_used": provider_used,
        "fallback_used": False,
        "cache_used": False,
        "cached_at": None,
        "source_errors": list(source_errors or []),
        "stale": False,
        "stale_age_hours": None,
        "hotspots": [],
        "hotspot_count": 0,
        "message": message,
    }


def _is_known_eastmoney_hotspot_connectivity_error(exc: BaseException) -> bool:
    retryable_types: List[Any] = [ConnectionError, TimeoutError]
    try:
        import requests

        retryable_types.extend(
            [
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
            ]
        )
    except Exception:
        pass
    try:
        import http.client

        retryable_types.extend([http.client.RemoteDisconnected, http.client.IncompleteRead])
    except Exception:
        pass
    try:
        import urllib3.exceptions

        retryable_types.extend(
            [
                urllib3.exceptions.ProtocolError,
                urllib3.exceptions.MaxRetryError,
                urllib3.exceptions.ReadTimeoutError,
                urllib3.exceptions.ConnectTimeoutError,
            ]
        )
    except Exception:
        pass

    retryable_tuple = tuple(retryable_types)
    pending: List[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)
        if isinstance(current, retryable_tuple):
            return True
        message = f"{current.__class__.__name__}: {current}".lower()
        if any(marker in message for marker in DSA_SCREENING_HOTSPOT_CONNECTIVITY_ERROR_MARKERS):
            return True
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if isinstance(cause, BaseException):
            pending.append(cause)
        if isinstance(context, BaseException):
            pending.append(context)
    return False


def _should_return_eastmoney_hotspot_unavailable(provider_arg: Any, exc: BaseException) -> bool:
    return isinstance(provider_arg, DsaEastMoneyHotspotProvider) and _is_known_eastmoney_hotspot_connectivity_error(exc)


def _has_degraded_eastmoney_hotspot_failure(provider_arg: Any, source_errors: List[str]) -> bool:
    if not isinstance(provider_arg, DsaEastMoneyHotspotProvider):
        return False
    for source_error in source_errors:
        if source_error == DSA_SCREENING_HOTSPOT_UNAVAILABLE_CODE:
            return True
        if _is_known_eastmoney_hotspot_connectivity_error(RuntimeError(source_error)):
            return True
    return False


class ScreeningStrategyResponse(BaseModel):
    id: str
    name: str = ""
    title: str = ""
    description: str = ""
    category: str = ""
    tag: str = ""
    tags: List[str] = Field(default_factory=list)
    market_scope: List[str] = Field(default_factory=list)
    market: str = ""
    analysis_skills: List[str] = Field(default_factory=list)
    requires_daily_features: bool = False
    active_filters: List[str] = Field(default_factory=list)
    factor_weights: Dict[str, float] = Field(default_factory=dict)
    style: Dict[str, Any] = Field(default_factory=dict)


class ScreeningService:
    """Coordinate stock screening with DSA-owned capabilities."""

    def __init__(self, config: Config, db_manager: Optional[DatabaseManager] = None):
        self.config = config
        self.db_manager = db_manager

    def status(self) -> Dict[str, Any]:
        engine_status, available, diagnostics = _get_screening_status_snapshot()
        payload = {
            "enabled": bool(self.config.screening_enabled),
            "available": available,
            "engine": engine_status.get("engine") or "builtin",
            "contract_version": engine_status.get("contract_version"),
            "version": engine_status.get("version"),
            "strategy_count": engine_status.get("strategy_count"),
            "reference_project": engine_status.get("reference_project"),
            "reference_revision": engine_status.get("reference_revision"),
        }
        supported_markets = engine_status.get("supported_markets")
        if isinstance(supported_markets, (list, tuple)) and supported_markets:
            payload["supported_markets"] = [str(m) for m in supported_markets if str(m).strip()]
        source_health = _get_screening_source_health_snapshot()
        if source_health:
            payload["source_health"] = source_health
        if diagnostics:
            payload["diagnostics"] = diagnostics
        return payload

    def strategies(self) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        _ensure_screening_available_for_use()
        strategies = _list_strategies()
        return {
            "enabled": True,
            "strategies": strategies,
            "strategy_count": len(strategies),
        }

    def history(
        self,
        *,
        limit: int = 20,
        strategy: str = "",
        market: str = "",
    ) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        db_manager = self._require_history_database()
        runs = db_manager.list_screening_runs(
            limit=limit,
            strategy=_env_text(strategy) or None,
            market=_env_text(market) or None,
        )
        return {
            "enabled": True,
            "runs": runs,
            "run_count": len(runs),
        }

    def history_detail(self, run_id: str) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        db_manager = self._require_history_database()
        run = db_manager.get_screening_run(run_id)
        if run is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "screening_run_not_found",
                    "message": f"选股运行 {run_id} 不存在。",
                },
            )
        return {"enabled": True, **run}

    def source_history(self, *, limit: int = 100) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        db_manager = self._require_history_database()
        runs = db_manager.list_screening_runs(limit=limit)
        return _summarize_screening_source_history(runs)

    def _require_history_database(self) -> DatabaseManager:
        if self.db_manager is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "screening_history_unavailable",
                    "message": "DSA 数据库未注入，无法读取选股运行历史。",
                },
            )
        return self.db_manager

    def hotspots(
        self,
        *,
        provider: str = "",
        top: int = 12,
        refresh: bool = False,
        include_details: bool = False,
    ) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        _ensure_screening_available_for_use()
        provider_name, provider_arg = _resolve_hotspot_provider(provider)
        top_count = max(1, min(int(top or 12), 50))
        cache_top_count = max(top_count, DSA_SCREENING_MIN_HOTSPOT_CACHE_COUNT)
        if not refresh:
            cached = _load_screening_hotspot_cache(provider=provider_name, top=top_count)
            if cached is not None:
                return _attach_cached_hotspot_details(cached, provider=provider_name, top=top_count) if include_details else cached
            return _empty_screening_hotspot_payload(
                provider=provider_name,
                message="No cached Screening hotspot snapshot. Click refresh to fetch live hotspots.",
            )

        try:
            # Hotspot providers receive their runtime inputs explicitly. Do not
            # hold the process-wide Screening environment lock during network
            # I/O, otherwise a hotspot refresh that starts first can delay a
            # concurrent stock-screening request for the full source timeout.
            raw = screening_hotspot.discover_hotspots(
                provider=provider_arg,
                top=cache_top_count,
                history_path=_screening_hotspot_history_path(),
                fallback_cache_path=_screening_hotspot_cache_path(),
            )
        except HTTPException:
            raise
        except Exception as exc:
            cached = _load_screening_hotspot_cache(provider=provider_name, top=top_count)
            if cached is not None:
                errors = list(cached.get("source_errors") or [])
                errors.append(f"live refresh failed: {exc}")
                cached["source_errors"] = errors
                cached["fallback_used"] = True
                cached["cache_used"] = True
                return _attach_cached_hotspot_details(cached, provider=provider_name, top=top_count) if include_details else cached
            if not _should_return_eastmoney_hotspot_unavailable(provider_arg, exc):
                diagnostics = _log_unexpected_screening_exception("hotspot_refresh", exc)
                raise HTTPException(
                    status_code=424,
                    detail={
                        "error": "screening_hotspot_refresh_failed",
                        "message": f"Screening hotspot refresh failed: {exc}",
                        "diagnostics": diagnostics,
                    },
                ) from exc
            logger.warning("Screening hotspot live refresh failed without cache: %s", exc)
            return _empty_screening_hotspot_payload(
                provider=provider_name,
                provider_used=type(provider_arg).__name__,
                source_errors=[DSA_SCREENING_HOTSPOT_UNAVAILABLE_CODE],
                message=DSA_SCREENING_HOTSPOT_UNAVAILABLE_MESSAGE,
            )

        items = _remove_non_finite_json_values(_to_plain(raw))
        if not isinstance(items, list):
            items = []
        cache_rows = items[:cache_top_count]
        source_errors = _list_text_values(getattr(raw, "source_errors", []))
        direct_hotspot_fallback_used = False
        if isinstance(provider_arg, DsaEastMoneyHotspotProvider) and _hotspot_rows_are_thin(cache_rows, top=cache_top_count):
            try:
                direct_hotspots = provider_arg.hotspot_rows(top=cache_top_count)
            except Exception as exc:
                logger.warning("Screening DSA direct hotspot fallback failed: %s", exc)
                direct_hotspots = []
                source_errors.append(f"dsa_direct_hotspots_failed: {exc}")
            if len(direct_hotspots) > len(cache_rows):
                cache_rows = direct_hotspots
                direct_hotspot_fallback_used = True
                source_errors.append("Screening hotspot rows were thin; used DSA EastMoney board-change rows.")
        if isinstance(provider_arg, DsaEastMoneyHotspotProvider) and cache_rows:
            cache_rows = _enrich_hotspot_rows_from_provider(cache_rows, provider_arg, top=cache_top_count)
        selected = cache_rows[:top_count]
        if not selected and source_errors:
            cached = _load_screening_hotspot_cache(provider=provider_name, top=top_count)
            if cached is not None:
                errors = list(cached.get("source_errors") or [])
                errors.extend(source_errors)
                cached["source_errors"] = errors
                cached["fallback_used"] = True
                cached["cache_used"] = True
                return _attach_cached_hotspot_details(cached, provider=provider_name, top=top_count) if include_details else cached
            if _has_degraded_eastmoney_hotspot_failure(provider_arg, source_errors):
                return _empty_screening_hotspot_payload(
                    provider=provider_name,
                    provider_used=str(getattr(raw, "provider_used", "") or type(provider_arg).__name__),
                    source_errors=[DSA_SCREENING_HOTSPOT_UNAVAILABLE_CODE],
                    message=DSA_SCREENING_HOTSPOT_UNAVAILABLE_MESSAGE,
                )

        payload = {
            "enabled": True,
            "provider": provider_name,
            "provider_used": "dsa_eastmoney_board_change" if direct_hotspot_fallback_used else str(getattr(raw, "provider_used", "")),
            "fallback_used": direct_hotspot_fallback_used or bool(getattr(raw, "fallback_used", False)),
            "cache_used": False,
            "cached_at": None,
            "source_errors": source_errors,
            "stale": bool(getattr(raw, "stale", False)),
            "stale_age_hours": getattr(raw, "stale_age_hours", None),
            "hotspots": selected,
            "hotspot_count": len(selected),
        }
        if selected and include_details:
            payload = self._prefetch_hotspot_details(payload, provider=provider_name, refresh=False)
        if selected:
            cache_payload = dict(payload)
            cache_payload["hotspots"] = cache_rows
            cache_payload["hotspot_count"] = len(cache_rows)
            _write_screening_hotspot_cache(cache_payload)
        return payload

    def _prefetch_hotspot_details(self, payload: Dict[str, Any], *, provider: str, refresh: bool) -> Dict[str, Any]:
        rows = payload.get("hotspots")
        if not isinstance(rows, list) or not rows:
            return payload
        details = dict(payload.get("details") if isinstance(payload.get("details"), dict) else {})
        source_errors = _list_text_values(payload.get("source_errors"))
        for row in rows[:DSA_SCREENING_HOTSPOT_PREFETCH_DETAIL_COUNT]:
            topic = _hotspot_topic_from_row(row)
            if not topic or (topic in details and not refresh):
                continue
            try:
                details[topic] = self.hotspot_detail(topic=topic, provider=provider, refresh=refresh)
            except HTTPException as exc:
                source_errors.append(f"hotspot_detail_prefetch_failed:{topic}:{exc.detail}")
            except Exception as exc:
                source_errors.append(f"hotspot_detail_prefetch_failed:{topic}:{exc}")
        attached = dict(payload)
        if details:
            attached["details"] = _remove_non_finite_json_values(details)
        if source_errors:
            attached["source_errors"] = source_errors
        return attached

    def hotspot_detail(
        self,
        *,
        topic: str,
        provider: str = "",
        refresh: bool = False,
        include_search: bool = False,
    ) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        _ensure_screening_available_for_use()
        topic_text = _env_text(topic)
        if not topic_text:
            raise HTTPException(
                status_code=400,
                detail={"error": "screening_hotspot_topic_required", "message": "热点题材名称不能为空。"},
            )
        provider_name, provider_arg = _resolve_hotspot_provider(provider)
        if not isinstance(provider_arg, DsaEastMoneyHotspotProvider):
            provider_arg = DsaEastMoneyHotspotProvider()
        cached = None if refresh else _load_screening_hotspot_detail_cache(provider=provider_name, topic=topic_text)
        if cached is not None:
            if not include_search:
                return cached
            return _with_hotspot_search_augmentation(cached, topic=topic_text)
        normalized: Dict[str, Any] = {}
        hotspot_helper_error: str = ""
        try:
            try:
                get_hotspot_detail = screening_hotspot.get_hotspot_detail
            except Exception:
                get_hotspot_detail = None
            if callable(get_hotspot_detail) and type(provider_arg) is DsaEastMoneyHotspotProvider:
                try:
                    detail = get_hotspot_detail(
                        topic_text,
                        provider=provider_arg,
                        top_stocks=30,
                        history_path=_screening_hotspot_history_path(),
                        fallback_cache_path=_screening_hotspot_cache_path(),
                    )
                    normalized = _normalize_screening_hotspot_detail(
                        detail,
                        provider=provider_name,
                        requested_topic=topic_text,
                    )
                    normalized = _merge_provider_hotspot_route_fallback(
                        normalized,
                        provider=provider_arg,
                        topic=topic_text,
                    )
                except Exception as exc:
                    hotspot_helper_error = f"{exc}"
                    logger.warning(
                        "Screening hotspot helper fallback to provider for topic=%s: %s",
                        topic_text,
                        hotspot_helper_error,
                    )
            else:
                normalized = provider_arg.hotspot_detail(topic_text)
            if not normalized:
                normalized = provider_arg.hotspot_detail(topic_text)
        except Exception as exc:
            stale_cached = _load_screening_hotspot_detail_cache(
                provider=provider_name,
                topic=topic_text,
                allow_stale=True,
            )
            if stale_cached is not None:
                source_errors = _list_text_values(stale_cached.get("source_errors"))
                source_errors.append(f"screening_hotspot_detail_stale_cache: {exc}")
                stale_cached["source_errors"] = source_errors
                stale_cached["fallback_used"] = True
                if include_search:
                    return _with_hotspot_search_augmentation(stale_cached, topic=topic_text)
                return stale_cached
            raise HTTPException(
                status_code=424,
                detail={"error": "screening_hotspot_detail_failed", "message": f"Screening hotspot detail failed: {exc}"},
            ) from exc
        if hotspot_helper_error:
            source_errors = _list_text_values(normalized.get("source_errors"))
            source_errors.append(f"screening_hotspot_detail_fallback: {hotspot_helper_error}")
            normalized["source_errors"] = source_errors
            normalized["fallback_used"] = True
            normalized["provider"] = provider_name
        normalized = _ensure_hotspot_detail_compat_fields(normalized)
        normalized["enabled"] = True
        normalized["provider"] = provider_name
        base_detail = _remove_non_finite_json_values(
            _strip_hotspot_search_augmentation(normalized)
        )
        _write_screening_hotspot_detail_cache(
            provider=provider_name,
            topic=topic_text,
            payload=base_detail,
        )
        if include_search:
            return _with_hotspot_search_augmentation(base_detail, topic=topic_text)
        return base_detail

    def screen(
        self,
        *,
        strategy: str,
        market: str,
        max_results: int,
        selection_seed: str = "",
        progress_callback: Callable[[int, str], None] | None = None,
    ) -> Dict[str, Any]:
        _ensure_screening_enabled(self.config)
        _ensure_screening_available_for_use()
        _ensure_supported_market(market)
        _ensure_supported_strategy(strategy)

        candidate_context_cache: Dict[str, Dict[str, Any]] = {}
        try:
            raw = _call_screening_screen(
                strategy,
                market,
                max_results,
                self.config,
                selection_seed=selection_seed,
                progress_callback=progress_callback,
                candidate_context_cache=candidate_context_cache,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"error": "screening_screen_rejected", "message": str(exc)},
            ) from exc
        except (TypeError, KeyError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"error": "screening_invalid_input", "message": f"Screening 参数非法：{exc}"},
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=424,
                detail={"error": "screening_screen_failed", "message": f"Screening 选股运行失败：{exc}"},
            ) from exc

        raw_data = _to_plain(raw)
        if not isinstance(raw_data, dict):
            raw_data = {"candidates": raw_data}
        raw_data = _remove_non_finite_json_values(raw_data)

        strategy_factor_weights = _strategy_factor_weights(
            strategy,
            effective_weights=raw_data.get("effective_factor_weights"),
        )
        strategy_analysis_skills = _strategy_analysis_skills(
            raw_data.get("strategy") or strategy,
            raw_data=raw_data,
        )
        candidates = _normalize_candidates(
            raw_data,
            factor_weights=strategy_factor_weights,
        )
        selected = candidates[:max_results]
        _emit_screening_progress(
            progress_callback,
            92,
            "正在补充入选股票的新闻与事件",
        )
        selected, dsa_enrichment = _enrich_candidates_with_dsa(selected, candidate_context_cache=candidate_context_cache)
        selected = [
            _attach_candidate_explanations(
                candidate,
                factor_weights=strategy_factor_weights,
            )
            for candidate in selected
        ]
        warnings = _collect_screening_warning_messages(raw_data)
        response = {
            "enabled": True,
            "candidates": selected,
            "candidate_count": len(selected),
            "run_id": raw_data.get("run_id") or uuid.uuid4().hex,
            "strategy": raw_data.get("strategy") or strategy,
            "strategy_version": raw_data.get("strategy_version") or "",
            "strategy_category": raw_data.get("strategy_category") or "",
            "analysis_skills": strategy_analysis_skills,
            "effective_factor_weights": _valid_nonnegative_factor_weights(raw_data.get("effective_factor_weights")),
            "market": raw_data.get("market") or market,
            "snapshot_count": raw_data.get("snapshot_count"),
            "snapshot_source": raw_data.get("snapshot_source") or "",
            "after_filter_count": raw_data.get("after_filter_count"),
            "llm_ranked": raw_data.get("llm_ranked"),
            "llm_market_view": raw_data.get("llm_market_view") or "",
            "llm_selection_logic": raw_data.get("llm_selection_logic") or "",
            "llm_portfolio_risk": raw_data.get("llm_portfolio_risk") or "",
            "llm_coverage": raw_data.get("llm_coverage"),
            "llm_parse_errors": _list_text_values(raw_data.get("llm_parse_errors")),
            "llm_model_used": raw_data.get("llm_model_used") or "",
            "llm_attempted_models": _list_text_values(raw_data.get("llm_attempted_models")),
            "llm_failure_reason": raw_data.get("llm_failure_reason") or "",
            "ranking_mode": raw_data.get("ranking_mode") or (
                "llm" if raw_data.get("llm_ranked") else "factor"
            ),
            "degradation": [
                sanitize_diagnostic_text(item)
                for item in _list_text_values(raw_data.get("degradation"))
                if sanitize_diagnostic_text(item)
            ],
            "warnings": warnings,
            "source_errors": [
                sanitize_diagnostic_text(item)
                for item in _list_text_values(raw_data.get("source_errors"))
                if sanitize_diagnostic_text(item)
            ],
            "dsa_enrichment": dsa_enrichment,
            "deep_analysis_requested": raw_data.get("deep_analysis_requested"),
            "post_analyzers": raw_data.get("post_analyzers") or [],
            "daily_enriched": raw_data.get("daily_enriched"),
            "daily_enrich_count": raw_data.get("daily_enrich_count"),
            "risk_enabled": raw_data.get("risk_enabled"),
            "portfolio_diversity_enabled": raw_data.get("portfolio_diversity_enabled"),
            "portfolio_concentration_notes": raw_data.get("portfolio_concentration_notes") or [],
            "result_variant_applied": bool(raw_data.get("result_variant_applied")),
            "result_variant_pool_size": raw_data.get("result_variant_pool_size") or 0,
            "result_variant_rotated_slots": raw_data.get("result_variant_rotated_slots") or 0,
        }
        snapshot_meta = raw_data.get("snapshot_meta")
        if isinstance(snapshot_meta, dict) and snapshot_meta:
            response["snapshot_meta"] = _remove_non_finite_json_values(dict(snapshot_meta))
        if self.db_manager is not None:
            self.db_manager.save_screening_run(response)
        return response


def _emit_screening_progress(
    callback: Callable[[int, str], None] | None,
    progress: int,
    message: str,
) -> None:
    if callback is None:
        return
    try:
        callback(progress, message)
    except Exception as exc:  # noqa: BLE001 - progress reporting must not fail screening.
        logger.debug("Screening service progress callback failed: %s", exc)


def _normalize_screening_hotspot_detail(detail: Any, *, provider: str, requested_topic: str) -> Dict[str, Any]:
    raw_value = _remove_non_finite_json_values(_to_plain(detail))
    raw: Dict[str, Any] = raw_value if isinstance(raw_value, dict) else {}
    summary_value = raw.get("summary")
    summary: Dict[str, Any] = summary_value if isinstance(summary_value, dict) else {}
    stocks_value = raw.get("stocks")
    leader_stocks_value = raw.get("leader_stocks")
    stocks: List[Any] = stocks_value if isinstance(stocks_value, list) else []
    leader_stocks: List[Any] = leader_stocks_value if isinstance(leader_stocks_value, list) else []
    timeline_value = raw.get("timeline")
    timeline: List[Any] = timeline_value if isinstance(timeline_value, list) else []
    route_value = raw.get("route")
    route: List[Any] = route_value if isinstance(route_value, list) and route_value else _hotspot_timeline_to_route(timeline)
    source_errors = _list_text_values(raw.get("source_errors") or summary.get("source_errors"))
    topic = _env_text(summary.get("topic") or raw.get("topic") or requested_topic)
    canonical_topic = _env_text(summary.get("canonical_topic") or raw.get("canonical_topic"))
    name = _env_text(summary.get("name") or raw.get("name") or canonical_topic or topic)
    quality_status = _env_text(summary.get("quality_status") or raw.get("quality_status"))
    missing_fields = _list_text_values(summary.get("missing_fields") or raw.get("missing_fields"))
    summary_text_value = raw.get("summary")
    summary_text = (
        summary_text_value
        if isinstance(summary_text_value, str)
        else _build_screening_hotspot_summary_text(summary, topic=topic, canonical_topic=canonical_topic)
    )
    return _ensure_hotspot_detail_compat_fields({
        "enabled": True,
        "provider": provider,
        "topic": topic,
        "name": name,
        "canonical_topic": canonical_topic,
        "aliases": _list_text_values(summary.get("aliases") or raw.get("aliases")),
        "summary": summary_text,
        "summary_detail": summary,
        "route": route,
        "timeline": timeline,
        "stocks": stocks,
        "leader_stocks": leader_stocks,
        "source_errors": source_errors,
        "quality_status": quality_status,
        "missing_fields": missing_fields,
        "fallback_used": bool(summary.get("fallback_used") or raw.get("fallback_used") or False),
        "stale": bool(summary.get("stale") or raw.get("stale") or False),
        "stale_age_hours": summary.get("stale_age_hours") or raw.get("stale_age_hours"),
        "resolver_candidates": _list_dict_values(summary.get("resolver_candidates") or raw.get("resolver_candidates")),
    })


def _list_text_values(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = _env_text(value)
        return [text] if text else []
    if not isinstance(value, list):
        text = _env_text(value)
        return [text] if text else []
    return [text for item in value if (text := _env_text(item))]


def _list_dict_values(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _hotspot_timeline_to_route(timeline: List[Any]) -> List[Dict[str, Any]]:
    route: List[Dict[str, Any]] = []
    for item in timeline:
        if not isinstance(item, dict):
            continue
        title = _env_text(item.get("title"))
        if not title:
            continue
        date = _env_text(item.get("date") or item.get("published_at"))
        source = _env_text(item.get("source")) or "screening_timeline"
        route.append({
            "title": title,
            "description": f"{date}：{title}" if date else title,
            "source": source,
            "url": _env_text(item.get("url")),
            "published_at": date,
        })
    if route:
        return route
    return [{
        "title": "等待发酵",
        "description": "暂未获取到明确催化事件，可继续观察涨跌幅、成交额和核心个股联动。",
        "source": "fallback",
    }]


def _merge_provider_hotspot_route_fallback(
    normalized: Dict[str, Any],
    *,
    provider: "DsaEastMoneyHotspotProvider",
    topic: str,
) -> Dict[str, Any]:
    if _has_meaningful_hotspot_route(normalized.get("route")):
        return normalized
    try:
        provider_detail = provider.hotspot_detail(topic)
    except Exception as exc:
        logger.warning(
            "Screening provider route fallback failed for %s; keeping engine detail route: %s",
            topic,
            exc,
        )
        return normalized

    raw_value = _remove_non_finite_json_values(_to_plain(provider_detail))
    raw: Dict[str, Any] = raw_value if isinstance(raw_value, dict) else {}
    provider_route = raw.get("route")
    if _has_meaningful_hotspot_route(provider_route):
        normalized["route"] = provider_route
        provider_timeline = raw.get("timeline")
        if not normalized.get("timeline") and isinstance(provider_timeline, list):
            normalized["timeline"] = provider_timeline
        return normalized

    provider_timeline = raw.get("timeline")
    if isinstance(provider_timeline, list) and provider_timeline:
        provider_timeline_route = _hotspot_timeline_to_route(provider_timeline)
        if _has_meaningful_hotspot_route(provider_timeline_route):
            normalized["route"] = provider_timeline_route
            normalized["timeline"] = provider_timeline
    return normalized


def _has_meaningful_hotspot_route(route: Any) -> bool:
    if not isinstance(route, list):
        return False
    for item in route:
        if not isinstance(item, dict):
            continue
        title = _env_text(item.get("title"))
        description = _env_text(item.get("description"))
        source = _env_text(item.get("source"))
        if not title and not description:
            continue
        if source == "fallback" and title == "等待发酵":
            continue
        return True
    return False


def _build_screening_hotspot_summary_text(summary: Dict[str, Any], *, topic: str, canonical_topic: str) -> str:
    display_topic = canonical_topic or topic
    heat = _safe_float(summary.get("heat_score"))
    stage = _env_text(summary.get("stage"))
    leaders = summary.get("leaders") if isinstance(summary.get("leaders"), list) else []
    parts = [display_topic]
    if heat is not None:
        parts.append(f"热度 {heat:.1f}")
    if stage:
        parts.append(f"阶段 {stage}")
    if leaders:
        parts.append("核心股 " + "、".join(_env_text(item) for item in leaders[:3] if _env_text(item)))
    return "，".join(part for part in parts if part) + "。"


def _ensure_screening_enabled(config: Config) -> None:
    if not config.screening_enabled:
        raise HTTPException(
            status_code=403,
            detail={"error": "screening_disabled", "message": "SCREENING_ENABLED is false."},
        )


def _ensure_screening_available_for_use() -> None:
    _, available, diagnostics = _get_screening_status_snapshot()
    if available:
        return
    normalized_diagnostics = _include_screening_diagnostic_suffix(diagnostics)
    raise _screening_unavailable_exception(
        "选股功能初始化失败，请检查策略文件、依赖和服务端日志。",
        diagnostics=normalized_diagnostics,
    )


def _include_screening_diagnostic_suffix(
    diagnostics: Optional[Dict[str, str]],
) -> Optional[Dict[str, str]]:
    if diagnostics is None:
        return None
    normalized = dict(diagnostics)
    normalized.setdefault("resolution", "builtin_engine")
    normalized.setdefault(
        "message",
        "请检查后端日志、策略资源和基础数据依赖。",
    )
    return normalized


def _get_screening_status_snapshot() -> Tuple[Dict[str, Any], bool, Optional[Dict[str, str]]]:
    try:
        engine_status = _call_screening_status()
    except HTTPException as exc:
        return {}, False, _extract_screening_diagnostics(exc)
    except Exception as exc:
        diagnostics = _log_unexpected_screening_exception("status_probe", exc)
        return {}, False, diagnostics

    return engine_status, _is_engine_available(engine_status), None


def _get_screening_source_health_snapshot() -> Dict[str, Any]:
    health: Dict[str, Any] = {}
    with screening_runtime_env(resolve_screening_env()):
        for module_name, key, function_name in (
            ("src.services.screening.snapshot", "snapshot", "snapshot_source_health_snapshot"),
            ("src.services.screening.daily", "daily", "daily_source_health_snapshot"),
        ):
            try:
                module = importlib.import_module(module_name)
                snapshot_func = getattr(module, function_name, None)
                if callable(snapshot_func):
                    snapshot = _remove_non_finite_json_values(_to_plain(snapshot_func()))
                    if snapshot:
                        health[key] = snapshot
            except Exception as exc:
                logger.debug("Screening %s source health snapshot unavailable: %s", key, exc)
    return health


def _is_engine_available(engine_status: Any) -> bool:
    if isinstance(engine_status, dict):
        return bool(engine_status.get("available", True))
    return True


_ENGINE_SUPPORTED_MARKETS = ("cn", "us")


def _call_screening_status() -> Dict[str, Any]:
    try:
        strategies = load_screening_strategies()
        strategy_count = len(strategies)
    except Exception as exc:
        diagnostics = _log_unexpected_screening_exception("strategy_load", exc)
        raise _screening_unavailable_exception(
            f"选股功能状态检查失败：{exc}",
            diagnostics=diagnostics,
        ) from exc
    discovered_scopes: set[str] = set()
    for item in strategies:
        scopes = getattr(item, "market_scope", None)
        if isinstance(scopes, (list, tuple, set)):
            for scope in scopes:
                cleaned = str(scope or "").strip().lower()
                if cleaned:
                    discovered_scopes.add(cleaned)
    supported_markets = [
        market for market in _ENGINE_SUPPORTED_MARKETS if market in discovered_scopes
    ] or ["cn"]
    return {
        "available": True,
        "engine": "builtin",
        "version": SCREENING_VERSION,
        "contract_version": SCREENING_CONTRACT_VERSION,
        "strategy_count": strategy_count,
        "supported_markets": supported_markets,
        "reference_project": REFERENCE_PROJECT,
        "reference_revision": REFERENCE_REVISION,
    }


def _screening_unavailable_exception(
    message: str,
    *,
    diagnostics: Optional[Dict[str, str]] = None,
) -> HTTPException:
    detail: Dict[str, Any] = {"error": "screening_unavailable", "message": message}
    if diagnostics:
        detail["diagnostics"] = diagnostics
    return HTTPException(status_code=424, detail=detail)


def _log_unexpected_screening_exception(stage: str, exc: BaseException) -> Dict[str, str]:
    logger.warning("Unexpected Screening %s failure: %s", stage, exc, exc_info=exc.__traceback__ is not None)
    return {
        "reason": "unexpected_exception",
        "stage": stage,
        "error_type": exc.__class__.__name__,
    }


def _extract_screening_diagnostics(exc: HTTPException) -> Optional[Dict[str, str]]:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    diagnostics = detail.get("diagnostics")
    if not isinstance(diagnostics, dict):
        return None
    return {str(key): str(value) for key, value in diagnostics.items()}


def _list_strategies() -> List[Dict[str, Any]]:
    raw = _to_plain(load_screening_strategies())
    if not isinstance(raw, list):
        raise HTTPException(
            status_code=424,
            detail={"error": "screening_invalid_result", "message": "选股策略列表结构非法。"},
        )

    normalized: List[Dict[str, Any]] = []
    for item in raw:
        strategy = _normalize_strategy(item)
        if not strategy.get("id"):
            continue
        normalized.append(strategy)
    return normalized


def _normalize_strategy(raw: Any) -> Dict[str, Any]:
    item = _to_plain(raw)
    if isinstance(item, str):
        return _strategy_model(id=item, name=item, title=item)
    if not isinstance(item, dict):
        value = str(item)
        return _strategy_model(id=value, name=value, title=value)

    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    market_scope = item.get("market_scope") or item.get("marketScope") or []
    if not isinstance(market_scope, list):
        market_scope = [str(market_scope)] if market_scope else []

    strategy_id = str(
        item.get("id")
        or item.get("strategy")
        or item.get("strategy_id")
        or item.get("name")
        or "",
    )
    name = str(item.get("display_name") or item.get("name") or item.get("title") or strategy_id)
    category = str(item.get("category") or item.get("tag") or "")
    raw_weights = item.get("factor_weights") or item.get("factorWeights") or {}
    parsed_weights: Dict[str, float] = {}
    if isinstance(raw_weights, dict):
        for k, v in raw_weights.items():
            if isinstance(v, bool):
                continue
            key_str = str(k or "").strip()
            num = _safe_float(v)
            if key_str and num is not None and num >= 0:
                parsed_weights[key_str] = num
    total_weight = sum(parsed_weights.values())
    factor_weights: Dict[str, float] = (
        {k: v / total_weight for k, v in parsed_weights.items() if v > 0}
        if total_weight > 0
        else {}
    )

    raw_style = _to_plain(item.get("style"))
    style: Dict[str, Any] = {}
    if isinstance(raw_style, dict):
        style = dict(raw_style)
        if "market_regime" in style:
            style["market_regime"] = _list_text_values(style.get("market_regime"))
        elif "marketRegime" in style:
            style["market_regime"] = _list_text_values(style.pop("marketRegime"))

    return _strategy_model(
        id=strategy_id,
        name=name,
        title=str(item.get("title") or name),
        description=str(item.get("description") or ""),
        category=category,
        tag=str(item.get("tag") or category),
        tags=[str(tag) for tag in tags],
        market_scope=[str(market) for market in market_scope],
        market=str(item.get("market") or item.get("market_id") or ""),
        analysis_skills=_list_text_values(
            item.get("analysis_skills") or item.get("analysisSkills")
        ),
        requires_daily_features=bool(
            item.get("requires_daily_features") or item.get("requiresDailyFeatures")
        ),
        active_filters=_list_text_values(
            item.get("active_filters") or item.get("activeFilters")
        ),
        factor_weights=factor_weights,
        style=style,
    )


def _strategy_model(**kwargs: Any) -> Dict[str, Any]:
    normalized = ScreeningStrategyResponse(**kwargs)
    try:
        return normalized.model_dump()
    except AttributeError:
        return normalized.dict()


def _summarize_screening_source_history(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    source_stats: Dict[str, Dict[str, Any]] = {}
    fallback_runs = 0

    def source_entry(source: str) -> Dict[str, Any]:
        return source_stats.setdefault(
            source,
            {
                "selected_runs": 0,
                "error_count": 0,
                "last_seen_at": None,
                "error_samples": [],
            },
        )

    for run in runs:
        created_at = run.get("created_at")
        selected_source = _env_text(run.get("snapshot_source")) or "unknown"
        selected = source_entry(selected_source)
        selected["selected_runs"] += 1
        if not selected["last_seen_at"]:
            selected["last_seen_at"] = created_at

        errors = _list_text_values(run.get("source_errors"))
        warnings = _collect_screening_warning_messages(run)
        if errors or any("fallback" in warning.lower() or "降级" in warning for warning in warnings):
            fallback_runs += 1
        for error in errors:
            source = _screening_source_from_error(error)
            entry = source_entry(source)
            entry["error_count"] += 1
            if not entry["last_seen_at"]:
                entry["last_seen_at"] = created_at
            samples = entry["error_samples"]
            if error not in samples and len(samples) < 5:
                samples.append(error)

    return {
        "enabled": True,
        "runs_analyzed": len(runs),
        "fallback_runs": fallback_runs,
        "sources": dict(sorted(source_stats.items())),
    }


def _screening_source_from_error(error: str) -> str:
    text = _env_text(error)
    match = re.search(
        r"(?:snapshot source fallback:\s*)?([a-zA-Z][a-zA-Z0-9_-]{1,31})\s*(?:after\s+\d+\s+attempts)?\s*:",
        text,
        flags=re.IGNORECASE,
    )
    return match.group(1).lower() if match else "unknown"


def _ensure_supported_strategy(strategy: str) -> None:
    strategies = _list_strategies()
    if not strategies:
        return

    ids = {item.get("id") for item in strategies if item.get("id")}
    if strategy in ids:
        return

    # 策略参数由选股引擎执行最终校验，这里保持透传以支持自定义策略。


def _call_screening_screen(
    strategy: str,
    market: str,
    max_results: int,
    config: Config,
    *,
    selection_seed: str = "",
    progress_callback: Callable[[int, str], None] | None = None,
    candidate_context_cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Any:
    pipeline_config = ScreeningPipelineConfig.from_env(
        overrides=_build_screening_runtime_env(config, max_results=max_results),
    )
    with screening_runtime_env(pipeline_config.runtime_env):
        pipeline_context = _build_screening_context(
            config,
            max_results=max_results,
            include_news=pipeline_config.has_llm_config(),
            candidate_context_cache=candidate_context_cache,
        )

        daily_history_fetcher = _build_screening_dsa_daily_history_fetcher()
        with _screening_litellm_headers(config):
            return run_screening_pipeline(
                strategy,
                market=market,
                max_output=max_results,
                use_llm=True,
                selection_seed=selection_seed,
                context=pipeline_context,
                config=pipeline_config,
                progress_callback=progress_callback,
                daily_history_fetcher=daily_history_fetcher,
            )


def _build_screening_dsa_daily_history_fetcher() -> Optional[Callable[..., Any]]:
    """Build one request-local DSA-first daily-history fetcher.

    The returned closure captures the bundled Screening fetcher as its
    fallback. It never replaces ``daily.fetch_daily_history``, so overlapping
    screening requests cannot restore stale wrappers or build wrapper chains.
    """
    try:
        daily_module = importlib.import_module("src.services.screening.daily")
        from pandas import isna
    except Exception:
        return None

    original_fetch = getattr(daily_module, "fetch_daily_history", None)
    if not callable(original_fetch):
        return None

    def fetch_daily_history_with_dsa(
        code: str,
        *,
        lookback_days: int = 120,
        source: str = "akshare",
        retries: int = 2,
        cache_dir: str | Path | None = None,
        cache_ttl_seconds: float | None = None,
    ) -> Any:
        stale_dsa_history = None
        try:
            dsa_df, dsa_source = get_dsa_daily_history(code, lookback_days=lookback_days)
            normalized = _normalize_dsa_daily_history(dsa_df)
            if normalized is not None and not normalized.empty:
                resolved_source = f"dsa:{dsa_source}"
                normalized_code = code
                normalize_code = getattr(daily_module, "_normalize_daily_code", None)
                if callable(normalize_code):
                    normalized_code = normalize_code(code)
                normalized.attrs["source"] = resolved_source
                normalized.attrs["daily_source"] = resolved_source
                normalized.attrs["daily_requested_source"] = source
                normalized.attrs["daily_source_order"] = [resolved_source]
                normalized.attrs["daily_source_order_notes"] = []
                normalized.attrs["source_errors"] = []
                normalized.attrs["daily_source_health"] = {}
                if daily_module.daily_history_is_stale(normalized, code=normalized_code):
                    normalized.attrs["daily_stale"] = True
                    if not isna(daily_module._latest_daily_bar_date(normalized, code=normalized_code)):
                        stale_dsa_history = normalized
                    else:
                        raise ValueError("invalid daily session")
                elif cache_dir is not None:
                    cache_path_builder = getattr(daily_module, "_daily_history_cache_path", None)
                    cache_writer = getattr(daily_module, "_write_daily_history_cache", None)
                    if callable(cache_path_builder) and callable(cache_writer):
                        cache_path = cache_path_builder(
                            cache_dir,
                            code=normalized_code,
                            source=source,
                            lookback_days=int(lookback_days),
                        )
                        cache_writer(
                            cache_path,
                            normalized,
                            code=normalized_code,
                            source=source,
                            lookback_days=int(lookback_days),
                        )
                if stale_dsa_history is None:
                    return normalized
        except Exception as exc:
            logger.warning(
                "Screening DSA daily history fetch failed for %s; falling back to Screening source %s: %s",
                code,
                source,
                exc,
            )
        try:
            native_history = original_fetch(
                code,
                lookback_days=lookback_days,
                source=source,
                retries=retries,
                cache_dir=cache_dir,
                cache_ttl_seconds=cache_ttl_seconds,
            )
            if (
                stale_dsa_history is not None
                and daily_module.daily_history_is_stale(native_history, code=code)
                and not (
                    isna(daily_module._latest_daily_bar_date(stale_dsa_history, code=code))
                    or daily_module._latest_daily_bar_date(native_history, code=code)
                    > daily_module._latest_daily_bar_date(stale_dsa_history, code=code)
                )
            ):
                for key in ("source_errors", "daily_source_order", "daily_source_order_notes", "daily_source_health"):
                    if key in native_history.attrs:
                        stale_dsa_history.attrs[key] = native_history.attrs[key]
                return stale_dsa_history
            return native_history
        except RuntimeError as exc:
            if stale_dsa_history is None:
                raise
            metadata = getattr(exc, "daily_metadata", {})
            stale_dsa_history.attrs.update(metadata)
            if "source_errors" not in metadata:
                stale_dsa_history.attrs["source_errors"] = [str(exc)]
            logger.warning("Screening uses stale DSA daily history for %s: %s", code, exc)
            return stale_dsa_history

    return fetch_daily_history_with_dsa


def _resolve_screening_snapshot_source_priority(
    config: Config,
    *,
    base_env: Optional[Mapping[str, str]] = None,
) -> str:
    resolved_env = base_env if base_env is not None else resolve_screening_env()
    token = _env_text(
        getattr(config, "tushare_token", None)
        or resolved_env.get("TUSHARE_TOKEN")
        or resolved_env.get("TUSHARE_API_TOKEN")
    )
    if token:
        return DSA_SCREENING_SNAPSHOT_SOURCE_PRIORITY_WITH_TUSHARE
    return DSA_SCREENING_SNAPSHOT_SOURCE_PRIORITY


def _build_screening_runtime_env(config: Config, *, max_results: Optional[int] = None) -> Dict[str, str]:
    # Resolve DSA overrides for the request-local configuration snapshot.
    # 与 LiteLLM provider/model、openai-compatible `api_base` 与 headers 注入语义保持一致，
    # 参见 https://docs.litellm.ai/docs/providers 与
    # https://docs.litellm.ai/docs/proxy/configs#the-model_list-key
    base_env = resolve_screening_env()
    env: Dict[str, str] = {}

    def put(key: str, value: Any) -> None:
        text = _env_text(value)
        if text:
            env[key] = text

    def put_default(key: str, value: Any) -> None:
        if base_env.get(key) not in (None, ""):
            return
        put(key, value)

    litellm_model, fallback_models = _resolve_screening_llm_models(config)
    put("LITELLM_MODEL", litellm_model)
    if fallback_models:
        put("LITELLM_FALLBACK_MODELS", ",".join(fallback_models))
    put("LITELLM_CONFIG", config.litellm_config_path)
    if os.getenv("LLM_TEMPERATURE") not in (None, ""):
        put("LLM_TEMPERATURE", config.llm_temperature)

    channels = _normalize_dsa_llm_channels(config)
    if channels:
        put("LLM_CHANNELS", ",".join(channel["name"] for channel in channels))
        for channel in channels:
            prefix = channel["name"].upper()
            put(f"LLM_{prefix}_ENABLED", "true")
            put(f"LLM_{prefix}_PROTOCOL", channel.get("protocol"))
            put(f"LLM_{prefix}_API_SURFACE", channel.get("api_surface"))
            put(f"LLM_{prefix}_BASE_URL", channel.get("base_url"))
            put(f"LLM_{prefix}_API_KEYS", ",".join(channel.get("api_keys") or []))
            put(f"LLM_{prefix}_MODELS", ",".join(channel.get("models") or []))
            if channel.get("extra_headers"):
                put(
                    f"LLM_{prefix}_EXTRA_HEADERS",
                    json.dumps(channel.get("extra_headers"), ensure_ascii=False),
                )

    gemini_keys = _dedupe_strings([
        *(config.gemini_api_keys or []),
        *_channel_keys_for_provider(channels, {"gemini", "vertex_ai"}),
    ])
    anthropic_keys = _dedupe_strings([
        *(config.anthropic_api_keys or []),
        *_channel_keys_for_provider(channels, {"anthropic"}),
    ])
    openai_keys = _dedupe_strings([
        *(config.openai_api_keys or []),
        *_channel_keys_for_provider(channels, {"openai"}),
    ])
    deepseek_keys = _dedupe_strings([
        *(config.deepseek_api_keys or []),
        *_channel_keys_for_provider(channels, {"deepseek"}),
    ])

    _put_provider_keys(env, "GEMINI", gemini_keys)
    _put_provider_keys(env, "ANTHROPIC", anthropic_keys)
    _put_provider_keys(env, "OPENAI", openai_keys)
    _put_provider_keys(env, "DEEPSEEK", deepseek_keys)

    put("OPENAI_BASE_URL", config.openai_base_url or _first_channel_base_url(channels, {"openai"}))
    put_default("DAILY_SOURCE", "auto")
    put_default("DAILY_FETCH_RETRIES", str(DSA_SCREENING_DAILY_FETCH_RETRIES))
    put_default("DAILY_FETCH_MAX_WORKERS", "1")
    put("LLM_CANDIDATE_CONTEXT_ENABLED", "false")
    put_default("LLM_CANDIDATE_CONTEXT_PROVIDERS", DSA_SCREENING_CANDIDATE_CONTEXT_PROVIDERS)
    put_default("LLM_CANDIDATE_MULTIPLIER", str(DSA_SCREENING_LLM_CANDIDATE_MULTIPLIER))
    put_default("LLM_MAX_CANDIDATES", str(_resolve_dsa_llm_max_candidates(max_results)))
    put_default("SNAPSHOT_SOURCE_PRIORITY", _resolve_screening_snapshot_source_priority(config, base_env=base_env))
    screening_data_dir = _resolve_screening_data_dir(base_env)
    put_default("SCREENING_DATA_DIR", str(screening_data_dir))
    put_default("SCREENING_FALLBACK_SNAPSHOT_PATH", str(screening_data_dir / "snapshot.last_good.json"))
    put_default("SCREENING_DAILY_HISTORY_CACHE_DIR", str(screening_data_dir / "daily_history"))
    put_default("SCREENING_INDUSTRY_PROVIDER_CACHE_DIR", str(screening_data_dir / "industry_provider_cache"))
    return env


def _resolve_hotspot_provider(provider: str) -> Tuple[str, Any]:
    requested = (provider or "").strip()
    if requested.lower() == "akshare":
        return requested, DsaEastMoneyHotspotProvider()
    if requested:
        return requested, requested
    configured = (get_screening_env().get("INDUSTRY_PROVIDER") or "").strip()
    if configured.lower() == "akshare":
        return configured, DsaEastMoneyHotspotProvider()
    if configured:
        return configured, configured
    return "akshare", DsaEastMoneyHotspotProvider()


class DsaEastMoneyHotspotProvider:
    """Minimal EastMoney board provider for Screening hotspot scoring."""

    _screening_source_calls_bounded = True
    _BASE_URL = "https://push2.eastmoney.com/api/qt/clist/get"
    _AKSHARE_CALL_TIMEOUT_SECONDS = 4.0
    _CONSTITUENT_HTTP_TIMEOUT = (1.0, 2.0)
    _CONSTITUENT_WORKER_SLOTS = threading.BoundedSemaphore(4)
    _COMMON_PARAMS = {
        "pn": "1",
        "po": "1",
        "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2",
        "invt": "2",
        "fid": "f12",
        "fields": "f2,f3,f4,f12,f13,f14,f104,f105,f128,f136,f140,f141,f207",
    }
    _CHANGE_EVENT_LABELS = {
        4: "快速拉升",
        8: "快速回落",
        16: "大幅上涨",
        32: "大幅下跌",
        64: "有大笔买入",
        128: "有大笔卖出",
        8193: "火箭发射",
        8194: "高台跳水",
        8201: "大笔买入",
        8202: "大笔卖出",
        8203: "封涨停板",
        8204: "打开涨停板",
        8207: "有打开跌停板",
        8208: "封跌停板",
        8209: "向上缺口",
        8210: "向下缺口",
        8211: "60日新高",
        8212: "60日新低",
        8213: "60日大幅上涨",
        8214: "60日大幅下跌",
        8215: "竞价上涨",
        8216: "竞价下跌",
        8217: "高开",
        8218: "低开",
        8219: "放量",
        8220: "缩量",
        8221: "向上突破",
        8222: "向下破位",
    }
    _METAL_TOPIC_GROUPS = {
        "钼": "小金属",
        "钨": "小金属",
        "钴": "小金属",
        "镍": "小金属",
        "锑": "小金属",
        "铟": "小金属",
        "锗": "小金属",
        "铅锌": "工业金属",
        "铜": "工业金属",
        "铝": "工业金属",
        "锡": "工业金属",
        "黄金": "贵金属",
        "白银": "贵金属",
        "贵金属": "贵金属",
    }
    _THS_TOPIC_ALIASES = {
        "文字媒体": ("文化传媒概念", "文化传媒"),
    }

    def __init__(self) -> None:
        import requests

        self._board_changes_raw_cache: Any = None
        self._board_changes_frame_cache: Any = None
        self._constituent_cache: Dict[Tuple[str, str], Any] = {}
        self._session = requests.Session()
        self._request_lock = threading.RLock()
        self._last_request_ts = 0.0
        self._min_request_interval = 0.25

    @contextmanager
    def _source_call_budget(self) -> Iterator[None]:
        """Apply one configured budget to a board, constituent, or detail call.

        The provider uses killable subprocesses for AkShare and socket
        timeouts for direct HTTP, so it must not be wrapped in the generic
        daemon-thread timeout. Nested public calls reuse the same deadline to
        prevent fallback steps from each receiving a fresh full budget.
        """
        if _DSA_HOTSPOT_CALL_DEADLINE.get() is not None:
            yield
            return
        timeout = parse_source_timeout_seconds(
            "SCREENING_HOTSPOT_CALL_TIMEOUT_SEC",
            default=DSA_SCREENING_HOTSPOT_CALL_TIMEOUT_SECONDS,
        )
        if timeout is None:
            yield
            return
        token = _DSA_HOTSPOT_CALL_DEADLINE.set(time.monotonic() + timeout)
        try:
            yield
        finally:
            _DSA_HOTSPOT_CALL_DEADLINE.reset(token)

    def _remaining_source_timeout(self, fallback: float) -> float:
        deadline = _DSA_HOTSPOT_CALL_DEADLINE.get()
        if deadline is None:
            return float(fallback)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("screening hotspot provider call exceeded its configured timeout")
        return remaining

    def _akshare_timeout_seconds(self) -> float:
        return self._remaining_source_timeout(self._AKSHARE_CALL_TIMEOUT_SECONDS)

    def _http_timeout(self) -> Tuple[float, float]:
        deadline = _DSA_HOTSPOT_CALL_DEADLINE.get()
        if deadline is None:
            return self._CONSTITUENT_HTTP_TIMEOUT
        remaining = self._remaining_source_timeout(sum(self._CONSTITUENT_HTTP_TIMEOUT))
        connect = min(self._CONSTITUENT_HTTP_TIMEOUT[0], max(remaining / 2.0, 0.001))
        read = max(remaining - connect, 0.001)
        return connect, read

    def _sleep_within_source_budget(self, seconds: float) -> None:
        deadline = _DSA_HOTSPOT_CALL_DEADLINE.get()
        if deadline is not None and self._remaining_source_timeout(seconds) <= seconds:
            raise TimeoutError("screening hotspot provider call exceeded its configured timeout")
        time.sleep(seconds)

    def _eastmoney_get_once(self, url: str, **kwargs: Any) -> Any:
        with self._request_lock:
            elapsed = time.monotonic() - self._last_request_ts
            if elapsed < self._min_request_interval:
                self._sleep_within_source_budget(self._min_request_interval - elapsed)
            kwargs["timeout"] = self._http_timeout()
            try:
                return self._session.get(url, **kwargs)
            finally:
                self._last_request_ts = time.monotonic()

    def _eastmoney_get(self, url: str, **kwargs: Any) -> Any:
        """Retry short-lived EastMoney failures without extending each socket wait."""
        import requests

        retryable_errors = (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        )
        delays = (0.3, 0.8)
        last_error: Optional[BaseException] = None
        for attempt in range(len(delays) + 1):
            try:
                return self._eastmoney_get_once(url, **kwargs)
            except retryable_errors as exc:
                last_error = exc
                if attempt >= len(delays):
                    break
                logger.warning(
                    "Screening EastMoney hotspot request failed; retrying attempt=%s: %s",
                    attempt + 1,
                    exc,
                )
                self._sleep_within_source_budget(delays[attempt])
        assert last_error is not None
        raise last_error

    def stock_board_concept_name_em(self) -> Any:
        with self._source_call_budget():
            frame = self._fetch_board_changes_with_fallback()
            if frame is not None and not frame.empty:
                return frame
            frame = self._fetch_rankings_with_fallback("concept")
            if frame is not None and not frame.empty:
                return frame
            return self._fetch_board_names(source_fs="m:90 t:3 f:!50")

    def stock_board_industry_name_em(self) -> Any:
        with self._source_call_budget():
            concept_frame = self._fetch_board_changes_with_fallback()
            if concept_frame is not None and not concept_frame.empty:
                import pandas as pd

                return pd.DataFrame()
            frame = self._fetch_rankings_with_fallback("industry")
            if frame is not None and not frame.empty:
                return frame
            return self._fetch_board_names(source_fs="m:90 t:2 f:!50")

    def hotspot_rows(self, *, top: int = 12) -> List[Dict[str, Any]]:
        import pandas as pd

        with self._source_call_budget():
            frame = self.stock_board_concept_name_em()
        df = pd.DataFrame(frame)
        if df.empty:
            return []
        rows: List[Dict[str, Any]] = []
        for index, row in df.head(max(1, min(top, 50))).iterrows():
            name = _env_text(row.get("name") or row.get("板块名称") or row.get("行业名称") or row.get("名称"))
            if not name:
                continue
            change_pct = _safe_float(row.get("change_pct") or row.get("涨跌幅"))
            event_count = int(_safe_float(row.get("event_count") or row.get("observations")) or 0)
            leader = _env_text(row.get("leader"))
            leaders_raw = row.get("leaders")
            leaders = _list_text_values(leaders_raw) or ([leader] if leader else [])
            heat_score = _safe_float(row.get("heat_score"))
            if heat_score is None:
                heat_score = min(99.0, max(1.0, max(change_pct or 0.0, 0.0) * 9.0 + event_count / 120.0))
            trend_score = _safe_float(row.get("trend_score"))
            if trend_score is None:
                trend_score = self._derive_trend_score(change_pct=change_pct, event_count=event_count)
            persistence_score = _safe_float(row.get("persistence_score"))
            if persistence_score is None:
                persistence_score = self._derive_persistence_score(event_count=event_count)
            stage = _env_text(row.get("stage") or row.get("state")) or self._derive_hotspot_stage(
                change_pct=change_pct,
                event_count=event_count,
            )
            display_name = self._display_hotspot_name(name)
            rows.append({
                "topic": name,
                "name": display_name,
                "theme_group": self._hotspot_group(name),
                "source": "dsa_eastmoney_board_change",
                "rank": len(rows) + 1,
                "change_pct": change_pct,
                "heat_score": round(float(heat_score), 2),
                "trend_score": trend_score,
                "persistence_score": persistence_score,
                "observations": event_count,
                "state": stage,
                "stage": stage,
                "sample_stock_count": int(_safe_float(row.get("sample_stock_count")) or len(leaders)),
                "leaders": leaders,
            })
        return rows

    def stock_board_concept_cons_em(self, symbol: str = "") -> Any:
        with self._source_call_budget():
            cached = self._get_constituent_cache("concept", symbol)
            if cached is not None:
                return cached
            frames = self._fetch_constituent_sources(symbol, source="concept")
            frames.append(self._fallback_constituents(symbol))
            frames.append(self._related_hotspot_constituents(symbol))
            frame = self._merge_constituent_frames(frames)
            self._set_constituent_cache("concept", symbol, frame)
            return frame

    def stock_board_industry_cons_em(self, symbol: str = "") -> Any:
        with self._source_call_budget():
            cached = self._get_constituent_cache("industry", symbol)
            if cached is not None:
                return cached
            frames = self._fetch_constituent_sources(symbol, source="industry")
            frames.append(self._fallback_constituents(symbol))
            frame = self._merge_constituent_frames(frames)
            self._set_constituent_cache("industry", symbol, frame)
            return frame

    def _fetch_constituent_sources(self, topic: str, *, source: str) -> List[Any]:
        """Fetch independent sources in parallel without orphan workers.

        AkShare calls run in DSA's killable timeout subprocess; direct HTTP
        calls have connect/read timeouts. A process-wide semaphore prevents
        repeated upstream failures from creating unbounded active tasks, and
        the executor joins every admitted worker before this method returns.
        """
        fetchers: List[Tuple[str, Callable[[], Any]]] = [
            ("eastmoney", lambda: self._fetch_eastmoney_constituents(topic, source=source)),
        ]
        if source == "concept":
            fetchers.append(("ths", lambda: self._fetch_ths_constituents(topic)))

        source_deadline = _DSA_HOTSPOT_CALL_DEADLINE.get()

        def run(fetch: Callable[[], Any]) -> Any:
            token = (
                _DSA_HOTSPOT_CALL_DEADLINE.set(source_deadline)
                if source_deadline is not None
                else None
            )
            try:
                return fetch()
            finally:
                if token is not None:
                    _DSA_HOTSPOT_CALL_DEADLINE.reset(token)
                self._CONSTITUENT_WORKER_SLOTS.release()

        frames_by_source: Dict[str, Any] = {}
        with ThreadPoolExecutor(
            max_workers=len(fetchers),
            thread_name_prefix="screening-constituents",
        ) as executor:
            futures = {}
            for label, fetch in fetchers:
                if not self._CONSTITUENT_WORKER_SLOTS.acquire(blocking=False):
                    logger.info(
                        "Screening %s constituent source skipped for %s: worker capacity exhausted",
                        label,
                        topic,
                    )
                    continue
                try:
                    futures[executor.submit(run, fetch)] = label
                except BaseException:  # noqa: BLE001 - release capacity if submission fails.
                    self._CONSTITUENT_WORKER_SLOTS.release()
                    raise
            for future in as_completed(futures):
                label = futures[future]
                try:
                    payload = future.result()
                except BaseException as exc:  # noqa: BLE001 - external source failures are isolated.
                    logger.info("Screening %s constituent source failed for %s: %s", label, topic, exc)
                    continue
                if payload is None or bool(getattr(payload, "empty", False)):
                    continue
                frames_by_source[label] = payload
        return [
            frames_by_source[label]
            for label, _fetch in fetchers
            if label in frames_by_source
        ]

    def hotspot_detail(self, topic: str) -> Dict[str, Any]:
        with self._source_call_budget():
            return self._hotspot_detail(topic)

    def _hotspot_detail(self, topic: str) -> Dict[str, Any]:
        try:
            summary = self._find_board_change(topic)
        except Exception as exc:
            logger.warning(
                "Screening board-change summary fetch failed for %s; continuing without summary: %s",
                topic,
                exc,
            )
            summary = {}
        if self._is_industry_hotspot(topic):
            stocks = self._normalize_constituent_records(self.stock_board_industry_cons_em(topic))
        else:
            stocks = self._normalize_constituent_records(self.stock_board_concept_cons_em(topic))
        route = self._build_hotspot_route(topic, summary)
        info = self._fetch_ths_info(topic)
        if info:
            route.append({
                "title": "同花顺板块概况",
                "description": "；".join(f"{key} {value}" for key, value in list(info.items())[:4]),
                "source": "ths_info",
            })
        if not stocks and summary:
            stock_code = _env_text(summary.get("板块异动最频繁个股及所属类型-股票代码"))
            stock_name = _env_text(summary.get("板块异动最频繁个股及所属类型-股票名称"))
            if stock_code or stock_name:
                stocks.append({
                    "code": stock_code,
                    "name": stock_name,
                    "role": "异动核心",
                    "change_pct": None,
                    "hot_stock_score": 60.0,
                })
        return _ensure_hotspot_detail_compat_fields({
            "topic": topic,
            "name": self._display_hotspot_name(topic),
            "canonical_topic": topic,
            "summary": self._build_hotspot_summary(topic, summary),
            "route": route,
            "stocks": stocks[:30],
            "leader_stocks": stocks[:30],
            "stock_count": len(stocks),
            "source_errors": [],
        })

    def _fetch_board_changes(self) -> Any:
        import pandas as pd

        if self._board_changes_frame_cache is not None:
            return self._board_changes_frame_cache.copy()

        df = self._fetch_board_changes_raw()
        if df is None or df.empty:
            return pd.DataFrame()
        rows = []
        for index, row in df.iterrows():
            topic = _env_text(row.get("板块名称"))
            if not topic or is_broad_hotspot_board(topic):
                continue
            change_pct = _safe_float(row.get("涨跌幅"))
            event_count = int(_safe_float(row.get("板块异动总次数")) or 0)
            leader = _env_text(row.get("板块异动最频繁个股及所属类型-股票名称"))
            heat_score = min(99.0, max(1.0, event_count / 120.0 + max(change_pct or 0.0, 0.0) * 9.0))
            trend_score = self._derive_trend_score(change_pct=change_pct, event_count=event_count)
            persistence_score = self._derive_persistence_score(event_count=event_count)
            leaders = [leader] if leader else []
            stage = self._derive_hotspot_stage(change_pct=change_pct, event_count=event_count)
            rows.append({
                "name": topic,
                "change_pct": change_pct,
                "rank": index + 1,
                "heat_score": heat_score,
                "trend_score": trend_score,
                "persistence_score": persistence_score,
                "observations": event_count,
                "state": stage,
                "stage": stage,
                "sample_stock_count": len(leaders),
                "leaders": leaders,
                "leader": leader,
                "event_count": event_count,
            })
        rows.sort(key=lambda item: (item.get("heat_score") or 0, item.get("event_count") or 0), reverse=True)
        frame = pd.DataFrame(rows)
        self._board_changes_frame_cache = frame
        return frame.copy()

    def _fetch_board_changes_raw(self) -> Any:
        import akshare as ak
        from data_provider.akshare_fetcher import _akshare_call_with_timeout

        if self._board_changes_raw_cache is not None:
            return self._board_changes_raw_cache.copy()
        df = _akshare_call_with_timeout(
            ak.stock_board_change_em,
            timeout=self._akshare_timeout_seconds(),
            call_name="screening.stock_board_change_em",
        )
        self._board_changes_raw_cache = df
        return df.copy() if df is not None else df

    def _fetch_board_changes_with_fallback(self) -> Any:
        import pandas as pd

        try:
            return self._fetch_board_changes()
        except Exception as exc:
            logger.warning("Screening hotspot board-change fetch failed; falling back to ranking/board names: %s", exc)
            return pd.DataFrame()

    def _fetch_rankings(self, source: str) -> Any:
        import pandas as pd
        from data_provider.akshare_fetcher import _akshare_call_with_timeout

        top, _bottom = _akshare_call_with_timeout(
            _fetch_dsa_hotspot_rankings,
            source,
            100,
            timeout=self._akshare_timeout_seconds(),
            call_name=f"screening.dsa_{source}_rankings",
        )
        rows = []
        for index, item in enumerate(top or []):
            name = _env_text((item or {}).get("name"))
            if not name:
                continue
            rows.append({
                "name": name,
                "change_pct": (item or {}).get("change_pct"),
                "rank": index + 1,
            })
        return pd.DataFrame(rows)

    def _fetch_rankings_with_fallback(self, source: str) -> Any:
        import pandas as pd

        try:
            return self._fetch_rankings(source)
        except Exception as exc:
            logger.warning("Screening hotspot %s ranking fetch failed; falling back to board names: %s", source, exc)
            return pd.DataFrame()

    def _fetch_board_names(self, *, source_fs: str) -> Any:
        import pandas as pd

        params = dict(self._COMMON_PARAMS)
        params.update({"pz": "100", "fs": source_fs})
        response = self._eastmoney_get(
            self._BASE_URL,
            params=params,
            timeout=self._http_timeout(),
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json,text/plain,*/*"},
        )
        response.raise_for_status()
        payload = response.json()
        rows = ((payload.get("data") or {}).get("diff") or []) if isinstance(payload, dict) else []
        normalized = [
            {
                "板块名称": str(row.get("f14") or "").strip(),
                "涨跌幅": row.get("f3"),
                "序号": index + 1,
                "name": str(row.get("f14") or "").strip(),
                "change_pct": row.get("f3"),
                "rank": index + 1,
                "leader": str(row.get("f140") or row.get("f128") or "").strip(),
                "up_count": row.get("f104"),
                "down_count": row.get("f105"),
                "source": "eastmoney_push2_board_spot",
            }
            for index, row in enumerate(rows)
            if str(row.get("f14") or "").strip()
        ]
        return pd.DataFrame(normalized)

    def _find_board_change(self, topic: str) -> Dict[str, Any]:
        df = self._fetch_board_changes_raw()
        if df is None or df.empty:
            return {}
        rows = df[df["板块名称"].astype(str) == topic]
        if rows.empty:
            rows = df[df["板块名称"].astype(str).str.contains(re.escape(topic), case=False, na=False)]
        if rows.empty:
            return {}
        return rows.iloc[0].to_dict()

    def _is_industry_hotspot(self, topic: str) -> bool:
        # EastMoney board-change rows are concept-like hot boards; if the topic is
        # already in that live change set, avoid an extra industry request.
        try:
            concept_frame = self._fetch_board_changes_with_fallback()
            if self._board_frame_contains_topic(concept_frame, topic):
                return False
        except Exception:
            pass
        try:
            frame = self.stock_board_industry_name_em()
        except Exception as exc:
            logger.warning(
                "Screening industry hotspot source check failed for %s; using concept constituents: %s",
                topic,
                exc,
            )
            return False
        return self._board_frame_contains_topic(frame, topic)

    def _derive_trend_score(self, *, change_pct: Optional[float], event_count: int) -> float:
        change_component = max(change_pct or 0.0, 0.0) * 12.0
        event_component = min(event_count / 8.0, 45.0)
        return round(min(99.0, max(1.0, change_component + event_component)), 1)

    def _derive_persistence_score(self, *, event_count: int) -> float:
        return round(min(99.0, max(1.0, event_count / 3.0)), 1)

    def _derive_hotspot_stage(self, *, change_pct: Optional[float], event_count: int) -> str:
        positive_change = max(change_pct or 0.0, 0.0)
        if event_count >= 180 and positive_change >= 3.0:
            return "加速发酵"
        if event_count >= 90:
            return "持续发酵"
        if positive_change >= 5.0:
            return "快速拉升"
        return "初次异动"

    def _hotspot_group(self, topic: str) -> str:
        topic_text = _env_text(topic)
        for keyword, group in self._METAL_TOPIC_GROUPS.items():
            if keyword and keyword in topic_text:
                return group
        return ""

    def _display_hotspot_name(self, topic: str) -> str:
        topic_text = _env_text(topic)
        group = self._hotspot_group(topic_text)
        if group and topic_text != group:
            return f"{group} · {topic_text}"
        return topic_text

    def _board_frame_contains_topic(self, frame: Any, topic: str) -> bool:
        import pandas as pd

        topic_text = _env_text(topic)
        if not topic_text:
            return False
        df = pd.DataFrame(frame)
        if df.empty:
            return False
        for column in ("name", "板块名称", "行业名称", "名称"):
            if column not in df.columns:
                continue
            values = df[column].map(_env_text)
            if bool((values == topic_text).any()):
                return True
        return False

    def _build_hotspot_summary(self, topic: str, summary: Dict[str, Any]) -> str:
        if not summary:
            return f"{topic} 当前暂无可用的板块异动摘要。"
        change_pct = _safe_float(summary.get("涨跌幅"))
        event_count = int(_safe_float(summary.get("板块异动总次数")) or 0)
        leader = _env_text(summary.get("板块异动最频繁个股及所属类型-股票名称"))
        action = _env_text(summary.get("板块异动最频繁个股及所属类型-买卖方向"))
        parts = [f"{topic} 当前涨跌幅 {change_pct:.2f}%" if change_pct is not None else f"{topic} 当前有异动记录"]
        if event_count:
            parts.append(f"盘中异动 {event_count} 次")
        if leader:
            parts.append(f"高频异动个股为 {leader}{f'（{action}）' if action else ''}")
        return "，".join(parts) + "。"

    def _build_hotspot_route(self, topic: str, summary: Dict[str, Any]) -> List[Dict[str, Any]]:
        route_by_date: Dict[str, Dict[str, Any]] = {}
        today = datetime.now().date().isoformat()

        def put_daily_item(*, date: str, title: str, description: str, source: str) -> None:
            day = date or today
            existing = route_by_date.get(day)
            if existing:
                existing["description"] = f"{existing['description']}；{description}"
                if source and source not in str(existing.get("source") or ""):
                    existing["source"] = f"{existing.get('source')},{source}"
                return
            route_by_date[day] = {
                "title": title,
                "description": description,
                "source": source,
                "date": day,
                "published_at": day,
            }

        ths_event = self._fetch_ths_summary_event(topic)
        if ths_event:
            event_date = self._extract_route_date(ths_event) or today
            put_daily_item(
                date=event_date,
                title="题材驱动",
                description=ths_event,
                source="ths_summary",
            )
        if summary:
            change_events = self._parse_change_events(summary.get("板块具体异动类型列表及出现次数"))[:5]
            event_text = "；".join(f"{item['label']}出现 {item['count']} 次" for item in change_events)
            description = self._build_hotspot_summary(topic, summary)
            if event_text:
                description = f"{description} 当日结构：{event_text}。"
            put_daily_item(
                date=today,
                title="当日发酵",
                description=description,
                source="eastmoney_board_change",
            )
        route = [
            route_by_date[date]
            for date in sorted(route_by_date.keys(), reverse=True)
        ]
        if not route:
            route.append({
                "title": "等待发酵",
                "description": "暂未获取到明确催化事件，可继续观察涨跌幅、成交额和核心个股联动。",
                "source": "fallback",
                "date": today,
                "published_at": today,
            })
        return route

    def _extract_route_date(self, text: str) -> str:
        match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text or "")
        if not match:
            return ""
        year, month, day = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"

    def _parse_change_events(self, raw: Any) -> List[Dict[str, Any]]:
        if isinstance(raw, str):
            try:
                import ast

                raw = ast.literal_eval(raw)
            except Exception:
                raw = []
        events = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            event_type = int(_safe_float(item.get("t")) or 0)
            count = int(_safe_float(item.get("ct")) or 0)
            if not count:
                continue
            events.append({
                "type": event_type,
                "label": self._CHANGE_EVENT_LABELS.get(event_type, f"异动类型 {event_type}"),
                "count": count,
            })
        return sorted(events, key=lambda item: item["count"], reverse=True)

    def _fetch_ths_summary_event(self, topic: str) -> str:
        import akshare as ak
        from data_provider.akshare_fetcher import _akshare_call_with_timeout

        try:
            df = _akshare_call_with_timeout(
                ak.stock_board_concept_summary_ths,
                timeout=self._akshare_timeout_seconds(),
                call_name="screening.stock_board_concept_summary_ths",
            )
        except Exception:
            return ""
        if df is None or df.empty or "概念名称" not in df.columns:
            return ""
        rows = df[df["概念名称"].astype(str) == topic]
        if rows.empty:
            rows = df[df["概念名称"].astype(str).str.contains(re.escape(topic), case=False, na=False)]
        if rows.empty:
            return ""
        row = rows.iloc[0]
        date = _env_text(row.get("日期"))
        event = _env_text(row.get("驱动事件"))
        return f"{date}：{event}" if date and event else event

    def _fetch_ths_info(self, topic: str) -> Dict[str, str]:
        import akshare as ak
        from data_provider.akshare_fetcher import _akshare_call_with_timeout

        try:
            df = _akshare_call_with_timeout(
                ak.stock_board_concept_info_ths,
                symbol=topic,
                timeout=self._akshare_timeout_seconds(),
                call_name="screening.stock_board_concept_info_ths",
            )
        except Exception:
            return {}
        if df is None or df.empty or "项目" not in df.columns or "值" not in df.columns:
            return {}
        return {
            _env_text(row.get("项目")): _env_text(row.get("值"))
            for _, row in df.iterrows()
            if _env_text(row.get("项目"))
        }

    def _fetch_eastmoney_constituents(self, topic: str, *, source: str) -> Any:
        import akshare as ak
        from data_provider.akshare_fetcher import _akshare_call_with_timeout

        fetch = (
            ak.stock_board_industry_cons_em
            if source == "industry"
            else ak.stock_board_concept_cons_em
        )
        return _akshare_call_with_timeout(
            fetch,
            symbol=topic,
            timeout=self._akshare_timeout_seconds(),
            call_name=f"screening.{fetch.__name__}",
        )

    def _fetch_ths_constituents(self, topic: str) -> Any:
        import pandas as pd
        import requests

        code = self._resolve_ths_concept_code(topic)
        if not code:
            return pd.DataFrame()
        response = requests.get(
            f"https://q.10jqka.com.cn/gn/detail/code/{code}/",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://q.10jqka.com.cn/gn/"},
            timeout=self._http_timeout(),
        )
        response.raise_for_status()
        html = response.content.decode("gbk", "ignore")
        rows = []
        seen = set()
        for match in re.finditer(r">(\d{6})<.*?>([^<>\n]{2,12})<", html, re.S):
            code_text = match.group(1)
            name_text = re.sub(r"\s+", "", match.group(2))
            if code_text in seen or not name_text or re.search(r"\d", name_text):
                continue
            seen.add(code_text)
            rows.append({"code": code_text, "name": name_text})
            if len(rows) >= 80:
                break
        return pd.DataFrame(rows)

    def _resolve_ths_concept_code(self, topic: str) -> str:
        df = self._fetch_ths_concept_names()
        if df is None or df.empty:
            return ""
        names = df["name"].map(_env_text)
        candidates = _dedupe_strings([topic, *self._THS_TOPIC_ALIASES.get(topic, ())])
        for candidate in candidates:
            rows = df[names == candidate]
            if not rows.empty:
                return _env_text(rows.iloc[0].get("code"))
        for candidate in candidates:
            rows = df[names.str.contains(re.escape(candidate), case=False, na=False)]
            if not rows.empty:
                return _env_text(rows.iloc[0].get("code"))
        if topic.endswith("概念"):
            rows = df[names.str.contains(re.escape(topic[:-2]), case=False, na=False)]
            if not rows.empty:
                return _env_text(rows.iloc[0].get("code"))
        return ""

    def _fetch_ths_concept_names(self) -> Any:
        import akshare as ak
        from data_provider.akshare_fetcher import _akshare_call_with_timeout

        return _akshare_call_with_timeout(
            ak.stock_board_concept_name_ths,
            timeout=self._akshare_timeout_seconds(),
            call_name="screening.stock_board_concept_name_ths",
        )

    def _fallback_constituents(self, topic: str) -> Any:
        import pandas as pd

        try:
            summary = self._find_board_change(topic)
        except Exception as exc:
            logger.warning(
                "Screening board-change constituent fallback failed for %s; trying other sources: %s",
                topic,
                exc,
            )
            return pd.DataFrame()
        code = _env_text(summary.get("板块异动最频繁个股及所属类型-股票代码"))
        name = _env_text(summary.get("板块异动最频繁个股及所属类型-股票名称"))
        if not code and not name:
            return pd.DataFrame()
        return pd.DataFrame([{
            "code": code,
            "name": name,
            "change_pct": None,
            "hot_stock_score": 60.0,
        }])

    def _related_hotspot_constituents(self, topic: str) -> Any:
        import pandas as pd

        group = self._hotspot_group(topic)
        if not group:
            return pd.DataFrame()
        try:
            raw = self._fetch_board_changes_raw()
        except Exception:
            return pd.DataFrame()
        df = pd.DataFrame(raw)
        if df.empty:
            return pd.DataFrame()
        rows: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for _, row in df.iterrows():
            board_name = _env_text(row.get("板块名称"))
            if not board_name or self._hotspot_group(board_name) != group:
                continue
            code = _env_text(row.get("板块异动最频繁个股及所属类型-股票代码"))
            name = _env_text(row.get("板块异动最频繁个股及所属类型-股票名称"))
            if not code and not name:
                continue
            key = code or name
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "code": code,
                "name": name,
                "change_pct": _safe_float(row.get("涨跌幅")),
                "role": f"{group}活跃股",
                "hot_stock_score": 35.0,
                "source": "eastmoney_board_change.related_group",
            })
            if len(rows) >= 12:
                break
        return pd.DataFrame(rows)

    def _get_constituent_cache(self, source: str, topic: str) -> Any:
        import pandas as pd

        if not hasattr(self, "_constituent_cache"):
            self._constituent_cache = {}
        frame = self._constituent_cache.get((source, _env_text(topic)))
        if frame is None:
            return None
        return pd.DataFrame(frame).copy()

    def _set_constituent_cache(self, source: str, topic: str, frame: Any) -> None:
        import pandas as pd

        if not hasattr(self, "_constituent_cache"):
            self._constituent_cache = {}
        self._constituent_cache[(source, _env_text(topic))] = pd.DataFrame(frame).copy()

    def _merge_constituent_frames(self, frames: List[Any]) -> Any:
        import pandas as pd

        merged: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for frame in frames:
            df = pd.DataFrame(frame)
            if df.empty:
                continue
            for _, row in df.iterrows():
                code = _env_text(row.get("code") or row.get("代码") or row.get("证券代码"))
                name = _env_text(row.get("name") or row.get("名称") or row.get("股票名称"))
                if not code and not name:
                    continue
                key = code or name
                if key in seen:
                    continue
                seen.add(key)
                record = row.to_dict()
                record.setdefault("code", code)
                record.setdefault("name", name)
                merged.append(record)
        return pd.DataFrame(merged)

    def _normalize_constituent_records(self, frame: Any) -> List[Dict[str, Any]]:
        import pandas as pd

        df = pd.DataFrame(frame)
        if df.empty:
            return []
        records = []
        for _, row in df.iterrows():
            code = _env_text(row.get("code") or row.get("代码") or row.get("证券代码"))
            name = _env_text(row.get("name") or row.get("名称") or row.get("股票名称"))
            if not code and not name:
                continue
            records.append({
                "code": code,
                "name": name,
                "change_pct": _safe_float(row.get("change_pct") or row.get("涨跌幅") or row.get("涨幅")),
                "amount": _safe_float(row.get("amount") or row.get("成交额") or row.get("成交金额")),
                "turnover_rate": _safe_float(row.get("turnover_rate") or row.get("换手率")),
                "volume_ratio": _safe_float(row.get("volume_ratio") or row.get("量比")),
                "role": _env_text(row.get("role")) or "概念股",
                "hot_stock_score": _safe_float(row.get("hot_stock_score")) or 0.0,
            })
        return records


def _build_screening_context(
    config: Config,
    *,
    max_results: Optional[int] = None,
    include_news: bool = False,
    candidate_context_cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    # context.llm.model/fallback/model_list 与 LiteLLM 路由语义保持一致，
    # 参见 https://docs.litellm.ai/docs/proxy/configs#the-model_list-key
    channels = _normalize_dsa_llm_channels(config)
    litellm_model, fallback_models = _resolve_screening_llm_models(config)
    candidate_getter = (
        partial(
            get_dsa_candidate_context,
            include_news=True,
            mode="pre_rank_research",
            candidate_context_cache=candidate_context_cache,
        )
        if include_news else get_dsa_candidate_context
    )
    return {
        "llm": {
            "model": litellm_model,
            "fallback_models": fallback_models,
            "temperature": config.llm_temperature,
            "channels": channels,
            "model_list": _build_screening_litellm_model_list(config, channels),
            "litellm_config_path": config.litellm_config_path or "",
            "candidate_context_enabled": False,
            "candidate_multiplier": DSA_SCREENING_LLM_CANDIDATE_MULTIPLIER,
            "max_candidates": _resolve_dsa_llm_max_candidates(max_results),
        },
        "dsa": {
            "contract_version": "1",
            "mode": "pre_rank_research" if include_news else "pre_rank_light",
            "max_candidates": DSA_PRE_RANK_CONTEXT_MAX_CANDIDATES,
            "include_news": include_news,
            "news_max_results": 3 if include_news else 0,
            "capabilities": [
                "candidate_context",
                "daily_history",
                "realtime_quote",
                "fundamental_context",
                "stock_events",
            ],
            "get_candidate_context": candidate_getter,
            "get_daily_history": get_dsa_daily_history,
            "get_realtime_quote": get_dsa_realtime_quote,
            "get_fundamental_context": get_dsa_fundamental_context,
        },
    }


def _normalize_screening_api_base(value: Any) -> str:
    """Normalize an endpoint base URL via ``urlsplit`` for strict same-host screening header matching."""
    from src.llm.native_resolve import normalize_endpoint_url

    raw = _env_text(value)
    if not raw:
        return ""
    return normalize_endpoint_url(raw)


def _resolve_canonical_screening_api_base(
    params: Dict[str, Any],
    *,
    model_info: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, bool]:
    """Resolve one canonical base URL, flagging conflict or unresolved env refs."""
    from src.llm.transport import find_unresolved_env_var, resolve_env_reference

    if isinstance(model_info, Mapping) and str(model_info.get("_dsa_unresolved_endpoint_env") or "").strip():
        return "", True

    raw_api_base = params.get("api_base")
    raw_base_url = params.get("base_url")
    if find_unresolved_env_var(raw_base_url) is not None or find_unresolved_env_var(raw_api_base) is not None:
        return "", True

    resolved_api_base = resolve_env_reference(raw_api_base)
    resolved_base_url = resolve_env_reference(raw_base_url)
    has_explicit_base_url = "base_url" in params and raw_base_url is not None

    norm_api_base = _normalize_screening_api_base(resolved_api_base)
    norm_base_url = _normalize_screening_api_base(resolved_base_url) if has_explicit_base_url else ""

    if has_explicit_base_url:
        # Match LiteLLM 1.98.1 precedence: any non-None base_url overrides
        # api_base (including explicit base_url=""); decline header injection
        # whenever api_base and explicit base_url disagree.
        if norm_api_base and norm_base_url != norm_api_base:
            return "", True
        return norm_base_url, False
    return norm_api_base, False


def _merge_screening_headers_case_insensitive(
    injected_headers: Dict[str, Any],
    existing_headers: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge injected headers with explicit caller headers without case-variant duplicates."""
    merged: Dict[str, Any] = {}
    lower_to_key: Dict[str, Any] = {}
    for source in (injected_headers, existing_headers):
        for key, value in source.items():
            lowered = str(key).strip().lower()
            prior_key = lower_to_key.get(lowered)
            if prior_key is not None and prior_key != key:
                merged.pop(prior_key, None)
            merged[key] = value
            lower_to_key[lowered] = key
    return merged


class _ScreeningHeaderTransportProxy:
    """Context-scoped transport wrapper injecting DSA channel headers without global monkey-patching."""

    def __init__(self, delegate: Any, header_routes: List[Dict[str, Any]]) -> None:
        self._delegate = delegate
        self._header_routes = [route.copy() for route in header_routes]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

    def completion(self, *args: Any, **kwargs: Any) -> Any:
        headers = _match_screening_litellm_headers(args, kwargs, self._header_routes)
        if headers:
            existing_headers = kwargs.get("extra_headers")
            if isinstance(existing_headers, dict):
                kwargs = dict(kwargs)
                kwargs["extra_headers"] = _merge_screening_headers_case_insensitive(
                    headers,
                    existing_headers,
                )
            elif existing_headers in (None, ""):
                kwargs = dict(kwargs)
                kwargs["extra_headers"] = dict(headers)
        return self._delegate.completion(*args, **kwargs)

    def create_router(self, model_list: List[Dict[str, Any]], **kwargs: Any) -> Any:
        patched_list: List[Dict[str, Any]] = []
        for entry in model_list or []:
            if not isinstance(entry, dict):
                patched_list.append(entry)
                continue
            raw_params = entry.get("litellm_params")
            match_params = raw_params if isinstance(raw_params, dict) else {}
            params = dict(raw_params) if isinstance(raw_params, dict) else {}
            raw_info = entry.get("model_info")
            headers = _match_screening_litellm_headers(
                (),
                match_params,
                self._header_routes,
                model_alias=entry.get("model_name"),
                model_info=raw_info if isinstance(raw_info, Mapping) else None,
            )
            if headers:
                existing_headers = params.get("extra_headers")
                if isinstance(existing_headers, dict):
                    params["extra_headers"] = _merge_screening_headers_case_insensitive(
                        headers,
                        existing_headers,
                    )
                elif existing_headers in (None, ""):
                    params["extra_headers"] = dict(headers)
            copied = dict(entry)
            copied["litellm_params"] = params
            patched_list.append(copied)
        return self._delegate.create_router(patched_list, **kwargs)


@contextmanager
def _screening_litellm_headers(config: Config) -> Iterator[None]:
    from src.llm.transport import get_transport_for_config, use_transport

    header_routes = _build_screening_litellm_header_routes(config)
    active = get_transport_for_config(config)
    base_transport = active._delegate if isinstance(active, _ScreeningHeaderTransportProxy) else active
    if not header_routes:
        with use_transport(base_transport):
            yield
        return

    proxy = _ScreeningHeaderTransportProxy(base_transport, header_routes)
    with use_transport(proxy):
        yield


def _build_screening_litellm_model_list(config: Config, channels: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    explicit_model_list = _to_plain(config.llm_model_list or [])
    if isinstance(explicit_model_list, list) and explicit_model_list:
        return explicit_model_list
    return _channel_litellm_model_list(channels)


def _channel_litellm_model_list(channels: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    model_list_builder = getattr(Config, "_channels_to_model_list", None)
    if callable(model_list_builder):
        return _to_plain(model_list_builder(channels))

    model_list: List[Dict[str, Any]] = []
    for channel in channels:
        headers = dict(channel.get("extra_headers") or {})
        base_url = _env_text(channel.get("base_url"))
        for model_name in channel.get("models") or []:
            for api_key in channel.get("api_keys") or []:
                litellm_params: Dict[str, Any] = {"model": model_name}
                if api_key:
                    litellm_params["api_key"] = api_key
                if base_url:
                    litellm_params["api_base"] = base_url
                if headers:
                    litellm_params["extra_headers"] = dict(headers)
                model_list.append({"model_name": model_name, "litellm_params": litellm_params})
    return model_list


def _build_screening_litellm_header_routes(config: Config) -> List[Dict[str, Any]]:
    from src.llm.transport import resolve_litellm_params_env

    channels = _normalize_dsa_llm_channels(config)
    model_list = _build_screening_litellm_model_list(config, channels)
    routes: List[Dict[str, Any]] = []
    has_any_headers = False
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        raw_params = entry.get("litellm_params") or {}
        if not isinstance(raw_params, dict):
            continue
        raw_info = entry.get("model_info")
        model_info = raw_info if isinstance(raw_info, Mapping) else None
        canonical_base, has_conflict = _resolve_canonical_screening_api_base(
            raw_params,
            model_info=model_info,
        )
        if has_conflict:
            continue
        params = resolve_litellm_params_env(raw_params)
        raw_headers = params.get("extra_headers")
        headers = dict(raw_headers) if isinstance(raw_headers, dict) and raw_headers else {}
        if headers:
            has_any_headers = True
        model_names = _dedupe_strings([
            entry.get("model_name"),
            params.get("model"),
        ])
        if not model_names:
            continue
        routes.append(
            {
                "models": model_names,
                "api_key": _env_text(params.get("api_key")),
                "api_base": canonical_base,
                "extra_headers": headers,
            }
        )
    if not has_any_headers:
        return []
    return routes


def _match_screening_litellm_headers(
    args: Tuple[Any, ...],
    kwargs: Dict[str, Any],
    routes: List[Dict[str, Any]],
    *,
    model_alias: Any = None,
    model_info: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    from src.llm.transport import resolve_env_reference

    model = _env_text(kwargs.get("model"))
    if not model and args:
        model = _env_text(args[0])
    alias = _env_text(model_alias)
    candidate_models = {item for item in (model, alias) if item}
    if not candidate_models:
        return {}

    api_key = _env_text(resolve_env_reference(kwargs.get("api_key")))
    api_base, has_conflict = _resolve_canonical_screening_api_base(kwargs, model_info=model_info)
    if has_conflict:
        return {}

    matched_headers: List[Dict[str, Any]] = []
    matched_signatures: set[Tuple[Tuple[str, str], ...]] = set()
    for route in routes:
        route_models = set(route.get("models") or [])
        if not candidate_models.intersection(route_models):
            continue
        route_api_key = _env_text(route.get("api_key"))
        if route_api_key != api_key:
            continue
        route_api_base = _normalize_screening_api_base(route.get("api_base"))
        if route_api_base != api_base:
            continue
        headers = route.get("extra_headers")
        if isinstance(headers, dict) and headers:
            deduped = _merge_screening_headers_case_insensitive(headers, {})
            signature = tuple(sorted((str(k).strip().lower(), str(v)) for k, v in deduped.items()))
            matched_signatures.add(signature)
            matched_headers.append(deduped)
        else:
            # Record headerless siblings so a header-bearing route sharing
            # (model, api_key, api_base) with a headerless deployment is treated
            # as ambiguous and declines header injection.
            matched_signatures.add(())
            matched_headers.append({})

    if len(matched_signatures) != 1:
        # Decline ambiguous injection if multiple routes match with conflicting headers.
        return {}
    return matched_headers[0]


def _resolve_dsa_llm_max_candidates(max_results: Optional[int]) -> int:
    requested = max_results if isinstance(max_results, int) and max_results > 0 else DSA_ENRICHMENT_MAX_CANDIDATES
    return min(
        DSA_SCREENING_LLM_MAX_CANDIDATES,
        max(requested, requested * DSA_SCREENING_LLM_CANDIDATE_MULTIPLIER),
    )


def _resolve_screening_llm_models(config: Config) -> Tuple[str, List[str]]:
    primary = _env_text(config.litellm_model)
    configured_models = get_configured_llm_models(config.llm_model_list or [])
    configured_model_set = set(configured_models)

    if configured_models and (
        not primary or (primary not in configured_model_set and _is_managed_litellm_model(primary))
    ):
        primary = configured_models[0]

    raw_fallbacks = _dedupe_strings(config.litellm_fallback_models or [])
    if not configured_models:
        return primary, [model for model in raw_fallbacks if model != primary]

    fallback_models: List[str] = []
    seen = {primary} if primary else set()

    for model in raw_fallbacks:
        if model in seen:
            continue
        if model in configured_model_set or not _is_managed_litellm_model(model):
            fallback_models.append(model)
            seen.add(model)

    for model in configured_models:
        if model and model not in seen:
            fallback_models.append(model)
            seen.add(model)

    return primary, fallback_models


def _is_managed_litellm_model(model: str) -> bool:
    text = _env_text(model)
    if not text:
        return False
    provider = text.split("/", 1)[0].lower() if "/" in text else "openai"
    return provider in SCREENING_MANAGED_LITELLM_PROVIDERS


def _normalize_dsa_llm_channels(config: Config) -> List[Dict[str, Any]]:
    channels: List[Dict[str, Any]] = []
    for index, raw in enumerate(config.llm_channels or []):
        if not isinstance(raw, dict):
            continue
        name = _env_text(raw.get("name")) or f"channel{index + 1}"
        raw_api_keys = raw.get("api_keys") if isinstance(raw.get("api_keys"), list) else []
        non_empty_api_keys = _dedupe_strings(raw_api_keys)
        # Preserve the keyless local/Ollama channel sentinel ``api_keys=[""]``
        # produced by Config so ranker does not substitute an outer API key.
        api_keys = [""] if raw_api_keys and not non_empty_api_keys else non_empty_api_keys
        models = _dedupe_strings(raw.get("models") if isinstance(raw.get("models"), list) else [])
        channel = {
            "name": name,
            "protocol": _env_text(raw.get("protocol")),
            "api_surface": normalize_llm_channel_api_surface(raw.get("api_surface")),
            "base_url": _env_text(raw.get("base_url")),
            "api_keys": api_keys,
            "models": models,
            "extra_headers": raw.get("extra_headers") if isinstance(raw.get("extra_headers"), dict) else {},
            "enabled": bool(raw.get("enabled", True)),
        }
        if channel["enabled"] and (non_empty_api_keys or models or channel["base_url"] or channel["extra_headers"]):
            channels.append(channel)
    return channels


def _channel_keys_for_provider(channels: List[Dict[str, Any]], providers: set[str]) -> List[str]:
    keys: List[str] = []
    for channel in channels:
        protocol = _env_text(channel.get("protocol")).lower()
        models = channel.get("models") or []
        model_providers = {
            str(model).split("/", 1)[0].lower()
            for model in models
            if isinstance(model, str) and "/" in model
        }
        if protocol in providers or model_providers.intersection(providers):
            keys.extend(key for key in (channel.get("api_keys") or []) if _env_text(key))
    return keys


def _first_channel_base_url(channels: List[Dict[str, Any]], providers: set[str]) -> str:
    for channel in channels:
        protocol = _env_text(channel.get("protocol")).lower()
        base_url = _env_text(channel.get("base_url"))
        if base_url and protocol in providers:
            return base_url
    return ""


def _put_provider_keys(env: Dict[str, str], provider: str, keys: List[str]) -> None:
    if not keys:
        return
    env[f"{provider}_API_KEYS"] = ",".join(keys)
    env[f"{provider}_API_KEY"] = keys[0]


def _dedupe_strings(values: Any) -> List[str]:
    result: List[str] = []
    seen: set[str] = set()
    if not isinstance(values, list):
        return result
    for value in values:
        text = _env_text(value)
        if not text or text in seen:
            continue
        result.append(text)
        seen.add(text)
    return result


def _collect_screening_warning_messages(payload: Dict[str, Any]) -> List[str]:
    warnings: List[str] = []
    seen: set[str] = set()
    for key in ("warnings", "degradation"):
        for value in _list_text_values(payload.get(key)):
            if value in seen:
                continue
            seen.add(value)
            warnings.append(value)
    return warnings


def _env_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and not math.isfinite(value):
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def _get_dsa_fetcher_manager() -> Any:
    global _DSA_FETCHER_MANAGER
    if _DSA_FETCHER_MANAGER is None:
        with _DSA_FETCHER_MANAGER_LOCK:
            if _DSA_FETCHER_MANAGER is None:
                from data_provider import DataFetcherManager

                _DSA_FETCHER_MANAGER = DataFetcherManager()
    return _DSA_FETCHER_MANAGER


def _fetch_dsa_hotspot_rankings(source: str, limit: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load DSA's ranking fallback inside the caller's killable subprocess."""
    manager = _get_dsa_fetcher_manager()
    fetch = manager.get_concept_rankings if source == "concept" else manager.get_sector_rankings
    return fetch(limit)


def _get_dsa_search_service() -> Any:
    from src.search_service import get_search_service

    return get_search_service()


def get_dsa_daily_history(stock_code: str, *, lookback_days: int = 120) -> Tuple[Any, str]:
    from src.services.history_loader import load_history_df

    raw = _env_text(stock_code)
    normalized_code = raw.zfill(6) if raw.isdigit() else raw.upper()
    days = max(int(lookback_days or 0), 30)
    return load_history_df(normalized_code, days=days, preserve_missing=True)


def _normalize_dsa_daily_history(raw_df: Any) -> Any:
    if raw_df is None:
        return None

    import pandas as pd
    from src.services.screening.daily import _finite_daily_values

    df = raw_df.copy() if isinstance(raw_df, pd.DataFrame) else pd.DataFrame(raw_df)
    if df.empty:
        return df

    aliases = {
        "date": ("date", "trade_date", "datetime", "日期"),
        "open": ("open", "开盘"),
        "high": ("high", "最高"),
        "low": ("low", "最低"),
        "close": ("close", "收盘", "price"),
        "volume": ("volume", "vol", "成交量"),
        "amount": ("amount", "成交额"),
    }
    normalized = pd.DataFrame(index=df.index)
    normalized.attrs.update(df.attrs)
    synthesized = df.attrs.get("synthesized_ohlc_columns", ())
    for target, candidates in aliases.items():
        if target in synthesized or (target == "volume" and df.attrs.get("volume_unavailable")):
            continue
        source_column = next((column for column in candidates if column in df.columns), None)
        if source_column is not None:
            normalized[target] = df[source_column]

    if "close" not in normalized.columns:
        return pd.DataFrame()

    if "date" in normalized.columns:
        normalized["date"] = normalized["date"].map(_normalize_daily_date_value)

    for column in ("open", "high", "low", "close", "volume", "amount"):
        if column in normalized.columns:
            normalized[column] = _finite_daily_values(normalized[column])
    missing_dates = df.attrs.get("volume_missing_dates")
    if missing_dates and "volume" in normalized and "date" in normalized:
        normalized.loc[normalized["date"].str[:10].isin(missing_dates), "volume"] = float("nan")
    # Keep missing values for screening's quality audit, including cache reads.
    if normalized["close"].isna().all():
        return normalized.iloc[:0]
    return normalized.reset_index(drop=True)


def _normalize_daily_date_value(value: Any) -> str:
    text = _env_text(value)
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def get_dsa_realtime_quote(stock_code: str) -> Dict[str, Any]:
    manager = _get_dsa_fetcher_manager()
    quote = manager.get_realtime_quote(stock_code, log_final_failure=False)
    if quote is None:
        return {}
    if hasattr(quote, "to_dict") and callable(quote.to_dict):
        return _remove_non_finite_json_values(quote.to_dict())
    payload = _to_plain(quote)
    return _remove_non_finite_json_values(payload if isinstance(payload, dict) else {})


def get_dsa_fundamental_context(stock_code: str) -> Dict[str, Any]:
    manager = _get_dsa_fetcher_manager()
    context = manager.get_fundamental_context(stock_code, budget_seconds=4.0)
    return _compact_fundamental_context(_remove_non_finite_json_values(_to_plain(context)))


def search_dsa_stock_news(stock_code: str, stock_name: str = "", max_results: int = 3) -> Dict[str, Any]:
    service = _get_dsa_search_service()
    if not getattr(service, "is_available", False):
        return {
            "success": False,
            "error": "DSA search service unavailable",
            "results": [],
        }

    response = service.search_stock_news(stock_code, stock_name or stock_code, max_results=max_results)
    return _normalize_dsa_search_response(response, max_results=max_results)


def search_dsa_stock_events(stock_code: str, stock_name: str = "", max_results: int = 3) -> Dict[str, Any]:
    """Reuse DSA event search for earnings, reduction and announcement context."""
    service = _get_dsa_search_service()
    if not getattr(service, "is_available", False):
        return {
            "success": False,
            "error": "DSA search service unavailable",
            "results": [],
        }

    response = service.search_stock_events(stock_code, stock_name or stock_code)
    return _normalize_dsa_search_response(response, max_results=max_results)


def _normalize_dsa_search_response(response: Any, *, max_results: int) -> Dict[str, Any]:
    results = []
    for item in (getattr(response, "results", []) or [])[:max(0, int(max_results))]:
        results.append(
            {
                "title": getattr(item, "title", ""),
                "snippet": getattr(item, "snippet", ""),
                "url": getattr(item, "url", ""),
                "source": getattr(item, "source", ""),
                "published_date": getattr(item, "published_date", None),
                # Preserve upstream fetch time; normalization may read cached
                # results and must not mark them as retrieved just now.
                "retrieved_at": getattr(item, "retrieved_at", None),
            }
        )
    return _remove_non_finite_json_values(
        {
            "query": getattr(response, "query", ""),
            "provider": getattr(response, "provider", ""),
            "success": bool(getattr(response, "success", False)),
            "error": getattr(response, "error_message", None),
            "results": results,
        }
    )


def get_dsa_candidate_context(
    stock_code: str,
    stock_name: str = "",
    *,
    include_news: bool = False,
    include_fundamentals: bool = True,
    mode: str = "pre_rank_light",
    candidate_context_cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    candidate = {"code": stock_code, "name": stock_name, "raw": {}}
    context = _build_dsa_candidate_context(
        candidate,
        include_news=include_news,
        include_events=include_news,
        include_fundamentals=include_fundamentals,
        profile=mode or "pre_rank_light",
    )
    if candidate_context_cache is not None:
        cache_key = canonical_ticker_match_key(stock_code) or _env_text(stock_code)
        candidate_context_cache[cache_key] = {**context, "name": candidate.get("name") or stock_name}
    return context.get("dsa_context", {})


def _promote_candidate_metadata_from_dsa(candidate: Dict[str, Any], context: Any) -> None:
    if not isinstance(context, dict):
        return
    code = _env_text(candidate.get("code"))
    quote = context.get("quote") if isinstance(context.get("quote"), dict) else {}
    quote_name = _env_text(quote.get("name"))
    if (
        quote_name
        and is_placeholder_stock_name(candidate.get("name"), code)
        and not is_placeholder_stock_name(quote_name, code)
    ):
        candidate["name"] = quote_name
    if not _env_text(candidate.get("industry")):
        industry = extract_dsa_board_industry(context.get("fundamentals"))
        if industry:
            candidate["industry"] = industry


def _enrich_candidates_with_dsa(
    candidates: List[Dict[str, Any]],
    *,
    candidate_context_cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    enriched_count = 0
    warnings: List[str] = []
    limit = min(len(candidates), DSA_ENRICHMENT_MAX_CANDIDATES)

    for index, candidate in enumerate(candidates):
        if index >= limit:
            continue
        code = _env_text(candidate.get("code"))
        cache_key = canonical_ticker_match_key(code) or code
        cached = (candidate_context_cache or {}).get(cache_key) or (candidate_context_cache or {}).get(code)
        cached_context = cached.get("dsa_context") if isinstance(cached, dict) else None
        reuse_current_run = (
            isinstance(cached_context, dict)
            and cached_context.get("news_included") is True
            and cached_context.get("events_included") is True
        )
        if reuse_current_run:
            cached_payload = dict(cached)
            cached_name = cached_payload.pop("name", None)
            candidate.update(cached_payload)
            if (
                cached_name
                and is_placeholder_stock_name(candidate.get("name"), code)
                and not is_placeholder_stock_name(cached_name, code)
            ):
                candidate["name"] = cached_name
            _promote_candidate_metadata_from_dsa(candidate, candidate.get("dsa_context"))
        elif isinstance(cached_context, dict) and not isinstance(candidate.get("dsa_context"), dict):
            candidate["dsa_context"] = dict(cached_context)
            _promote_candidate_metadata_from_dsa(candidate, candidate.get("dsa_context"))
        existing_context = candidate.get("dsa_context")
        has_recent_context = (
            isinstance(existing_context, dict)
            and existing_context.get("enriched")
            and _candidate_has_dsa_news(candidate)
            and _has_recent_dsa_evidence(candidate.get("dsa_events") or _extract_dsa_events_from_context(existing_context))
        )
        if reuse_current_run or has_recent_context:
            _promote_candidate_metadata_from_dsa(candidate, existing_context)
            enriched_count += int(bool(existing_context.get("enriched")))
            existing_warnings = existing_context.get("warnings") or []
            if isinstance(existing_warnings, list):
                warnings.extend(str(item) for item in existing_warnings if item)
            elif existing_warnings:
                warnings.append(str(existing_warnings))
            continue
        try:
            enriched = _build_dsa_candidate_context(
                candidate,
                include_news=True,
                include_fundamentals=True,
                profile="post_rank_full",
            )
            candidate.update(enriched)
            if enriched.get("dsa_context", {}).get("enriched"):
                enriched_count += 1
            warnings.extend(enriched.get("dsa_context", {}).get("warnings") or [])
        except Exception as exc:  # noqa: BLE001 - DSA enrichment must not block screening.
            code = candidate.get("code") or f"rank-{candidate.get('rank', index + 1)}"
            message = f"{code}: {exc}"
            warnings.append(message)
            logger.warning("DSA enrichment failed for Screening candidate %s: %s", code, exc)
            candidate["dsa_context"] = {
                "enriched": False,
                "warnings": [message],
            }

    return candidates, {
        "enabled": True,
        "max_candidates": DSA_ENRICHMENT_MAX_CANDIDATES,
        "requested_count": limit,
        "enriched_count": enriched_count,
        "warnings": _dedupe_strings(warnings),
    }


def _candidate_has_dsa_news(candidate: Dict[str, Any]) -> bool:
    return _has_recent_dsa_evidence(
        candidate.get("dsa_news") or _extract_dsa_news_from_context(candidate.get("dsa_context"))
    )


def _has_recent_dsa_evidence(payload: Any) -> bool:
    items = payload.get("results") if isinstance(payload, dict) else payload
    return isinstance(items, list) and any(_is_usable_timing_evidence(item) for item in items)


def _is_usable_timing_evidence(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and bool(str(item.get("source") or "").strip())
        and bool(_timing_evidence_text(item))
        and _is_recent_explanation_item(item)
    )


def _timing_evidence_text(item: Dict[str, Any]) -> str:
    return str(item.get("title") or "").strip() or str(item.get("snippet") or "").strip()


def _news_has_results(news: Any) -> bool:
    if isinstance(news, dict):
        results = news.get("results")
        return isinstance(results, list) and any(isinstance(item, dict) for item in results)
    if isinstance(news, list):
        return any(isinstance(item, dict) for item in news)
    return False


def _build_dsa_candidate_context(
    candidate: Dict[str, Any],
    *,
    include_news: bool = True,
    include_events: bool = True,
    include_fundamentals: bool = True,
    profile: str = "post_rank_full",
) -> Dict[str, Any]:
    code = _env_text(candidate.get("code"))
    name = _env_text(candidate.get("name"))
    warnings: List[str] = []
    if not code:
        return {
            "dsa_context": {
                "enriched": False,
                "warnings": ["missing candidate code"],
            }
        }

    existing_context = candidate.get("dsa_context")
    if not isinstance(existing_context, dict):
        existing_context = {}

    quote = existing_context.get("quote") if isinstance(existing_context.get("quote"), dict) else {}
    fundamentals = (
        existing_context.get("fundamentals")
        if isinstance(existing_context.get("fundamentals"), dict)
        else {}
    )
    existing_news = existing_context.get("news") if isinstance(existing_context.get("news"), dict) else {}
    news: Dict[str, Any] = dict(existing_news) if existing_news else {"success": False, "results": []}
    if candidate.get("dsa_news"):
        news["results"] = candidate["dsa_news"]
    existing_events = existing_context.get("events") if isinstance(existing_context.get("events"), dict) else {}
    events: Dict[str, Any] = dict(existing_events) if existing_events else {"success": False, "results": []}
    if candidate.get("dsa_events"):
        events["results"] = candidate["dsa_events"]
    existing_warnings = existing_context.get("warnings") or []
    if isinstance(existing_warnings, list):
        warnings.extend(str(item) for item in existing_warnings if item)
    elif existing_warnings:
        warnings.append(str(existing_warnings))

    try:
        manager = _get_dsa_fetcher_manager()
        resolved_name = manager.get_stock_name(code, allow_realtime=False)
        if (
            resolved_name
            and is_placeholder_stock_name(name, code)
            and not is_placeholder_stock_name(resolved_name, code)
        ):
            name = resolved_name
            candidate["name"] = resolved_name
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"stock_name_failed: {exc}")

    if not quote:
        try:
            quote = get_dsa_realtime_quote(code)
            if not quote:
                warnings.append("realtime_quote_missing")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"realtime_quote_failed: {exc}")
            quote = {}

    if quote:
        candidate["price"] = _first_non_empty(candidate.get("price"), quote.get("price"))
        candidate["change_pct"] = _first_non_empty(candidate.get("change_pct"), quote.get("change_pct"))
        candidate["amount"] = _first_non_empty(candidate.get("amount"), quote.get("amount"))
        quote_name = _env_text(quote.get("name"))
        if (
            quote_name
            and is_placeholder_stock_name(candidate.get("name"), code)
            and not is_placeholder_stock_name(quote_name, code)
        ):
            candidate["name"] = quote_name

    if include_fundamentals and not fundamentals:
        try:
            fundamentals = get_dsa_fundamental_context(code)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"fundamental_context_failed: {exc}")
            fundamentals = {}

    if fundamentals and not _env_text(candidate.get("industry")):
        board_industry = extract_dsa_board_industry(fundamentals)
        if board_industry:
            candidate["industry"] = board_industry

    if include_news:
        if not _has_recent_dsa_evidence(news):
            try:
                news = search_dsa_stock_news(code, _env_text(candidate.get("name")) or name or code, max_results=3)
                if not news.get("success"):
                    warnings.append(news.get("error") or "stock_news_unavailable")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"stock_news_failed: {exc}")
                news = {"success": False, "error": str(exc), "results": []}
    elif not _news_has_results(news):
        news = {
            "success": False,
            "skipped": True,
            "reason": "pre_rank_light_context",
            "results": [],
        }

    if include_events:
        if not _has_recent_dsa_evidence(events):
            try:
                events = search_dsa_stock_events(
                    code,
                    _env_text(candidate.get("name")) or name or code,
                    max_results=3,
                )
                if not events.get("success"):
                    warnings.append(events.get("error") or "stock_events_unavailable")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"stock_events_failed: {exc}")
                events = {"success": False, "error": str(exc), "results": []}
    elif not _news_has_results(events):
        events = {
            "success": False,
            "skipped": True,
            "reason": "pre_rank_light_context",
            "results": [],
        }

    summary = _build_dsa_analysis_summary(candidate, quote, fundamentals, news, events)
    context = {
        "enriched": bool(quote or fundamentals or news.get("results") or events.get("results")),
        "profile": profile,
        "news_included": bool(include_news),
        "events_included": bool(include_events),
        "quote": quote,
        "fundamentals": fundamentals,
        "news": news,
        "events": events,
        "warnings": _dedupe_strings(warnings),
    }
    return {
        "dsa_context": context,
        "dsa_news": news.get("results") or [],
        "dsa_events": events.get("results") or [],
        "dsa_analysis_summary": summary,
    }


def _first_non_empty(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _compact_fundamental_context(context: Any) -> Dict[str, Any]:
    if not isinstance(context, dict):
        return {}
    compact: Dict[str, Any] = {
        "market": context.get("market"),
        "status": context.get("status"),
        "coverage": context.get("coverage") if isinstance(context.get("coverage"), dict) else {},
    }
    for block in _FUNDAMENTAL_BLOCKS:
        payload = context.get(block)
        if isinstance(payload, dict):
            compact[block] = {
                "status": payload.get("status"),
                "data": payload.get("data") if isinstance(payload.get("data"), dict) else {},
            }
    errors = context.get("errors")
    if isinstance(errors, list) and errors:
        compact["errors"] = [str(item) for item in errors[:3]]
    return compact


def _build_dsa_analysis_summary(
    candidate: Dict[str, Any],
    quote: Dict[str, Any],
    fundamentals: Dict[str, Any],
    news: Dict[str, Any],
    events: Optional[Dict[str, Any]] = None,
) -> str:
    parts: List[str] = []
    price = _first_non_empty(quote.get("price"), candidate.get("price"))
    change_pct = _first_non_empty(quote.get("change_pct"), candidate.get("change_pct"))
    if price is not None:
        text = f"DSA行情：现价 {price}"
        if change_pct is not None:
            text += f"，涨跌幅 {change_pct}%"
        parts.append(text)

    coverage = fundamentals.get("coverage") if isinstance(fundamentals, dict) else {}
    if isinstance(coverage, dict) and coverage:
        from src.services.screening.dsa_provider import is_fundamental_block_covered

        available_blocks = [
            key
            for key, value in coverage.items()
            if is_fundamental_block_covered(fundamentals, str(key), value)
        ]
        if available_blocks:
            parts.append(f"DSA基本面覆盖：{', '.join(available_blocks[:4])}")

    news_results = news.get("results") if isinstance(news, dict) else []
    if isinstance(news_results, list) and news_results:
        titles = [str(item.get("title") or "").strip() for item in news_results if isinstance(item, dict)]
        titles = [title for title in titles if title]
        if titles:
            parts.append(f"DSA新闻：{'；'.join(titles[:2])}")

    event_results = events.get("results") if isinstance(events, dict) else []
    if isinstance(event_results, list) and event_results:
        titles = [str(item.get("title") or "").strip() for item in event_results if isinstance(item, dict)]
        titles = [title for title in titles if title]
        if titles:
            parts.append(f"DSA事件：{'；'.join(titles[:2])}")

    if not parts:
        return ""
    return "；".join(parts)


def _ensure_supported_market(market: str) -> None:
    status = _call_screening_status()
    supported_markets = status.get("supported_markets") or status.get("markets") or status.get("market")
    if not supported_markets:
        return

    normalized: List[Any]
    if isinstance(supported_markets, str):
        normalized = [supported_markets]
    elif isinstance(supported_markets, (list, tuple, set)):
        normalized = list(supported_markets)
    else:
        normalized = []

    if market not in normalized:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "screening_invalid_market",
                "message": (
                    f"市场 {market} 不在选股功能支持范围内"
                    f"（支持市场：{', '.join(map(str, normalized)) or '未知'}）。"
                ),
            },
        )


def _normalize_candidates(
    raw: Any,
    *,
    factor_weights: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    data = _to_plain(raw)
    items = data
    if isinstance(data, dict):
        for key in ("candidates", "picks", "items", "results", "stocks"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
    if not isinstance(items, list):
        return []
    return [
        _normalize_candidate(item, index + 1, factor_weights=factor_weights)
        for index, item in enumerate(items)
    ]


def _normalize_candidate(
    raw: Any,
    rank: int,
    *,
    factor_weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    item = _remove_non_finite_json_values(_to_plain(raw))
    if not isinstance(item, dict):
        item = {"code": str(item)}
    source = item.get("raw") if isinstance(item.get("raw"), dict) else item
    dsa_context = item.get("dsa_context") or source.get("dsa_context") or {}
    dsa_news = item.get("dsa_news") or source.get("dsa_news") or _extract_dsa_news_from_context(dsa_context)
    dsa_events = item.get("dsa_events") or source.get("dsa_events") or _extract_dsa_events_from_context(dsa_context)
    dsa_analysis_summary = (
        item.get("dsa_analysis_summary")
        or source.get("dsa_analysis_summary")
        or _extract_dsa_analysis_summary_from_context(dsa_context)
    )
    explicit_reason = (
        item.get("reason")
        or source.get("reason")
        or item.get("ranking_reason")
        or source.get("ranking_reason")
        or item.get("summary")
        or source.get("summary")
    )
    reason_origin = item if item.get("reason") else source
    if reason_origin.get("reason") != explicit_reason:
        reason_origin = {}
    normalized = {
        "rank": item.get("rank") or source.get("rank") or rank,
        "code": item.get("code") or source.get("code") or item.get("symbol") or source.get("symbol") or item.get("stock_code") or source.get("stock_code") or "",
        "name": item.get("name") or source.get("name") or item.get("stock_name") or source.get("stock_name") or "",
        "score": _first_present(item, source, "score", "final_score"),
        "screen_score": _first_present(item, source, "screen_score"),
        "reason": explicit_reason or "",
        "reason_source": reason_origin.get("reason_source") or "",
        "reason_quality": reason_origin.get("reason_quality") or "",
        "ranking_reason": item.get("ranking_reason") or source.get("ranking_reason") or "",
        "risk_summary": item.get("risk_summary") or source.get("risk_summary") or "",
        "risk_level": item.get("risk_level") or source.get("risk_level") or "",
        "risk_flags": item.get("risk_flags") or source.get("risk_flags") or [],
        "llm_score": _first_present(item, source, "llm_score"),
        "llm_confidence": _first_present(item, source, "llm_confidence"),
        "llm_sector": item.get("llm_sector") or source.get("llm_sector") or "",
        "llm_theme": item.get("llm_theme") or source.get("llm_theme") or "",
        "llm_tags": item.get("llm_tags") or source.get("llm_tags") or [],
        "llm_thesis": item.get("llm_thesis") or source.get("llm_thesis") or "",
        "llm_catalysts": item.get("llm_catalysts") or source.get("llm_catalysts") or [],
        "llm_risks": item.get("llm_risks") or source.get("llm_risks") or [],
        "llm_watch_items": item.get("llm_watch_items") or source.get("llm_watch_items") or [],
        "llm_invalidators": item.get("llm_invalidators") or source.get("llm_invalidators") or [],
        "llm_style_fit": item.get("llm_style_fit") or source.get("llm_style_fit") or "",
        "price": _first_present(item, source, "price"),
        "change_pct": _first_present(item, source, "change_pct"),
        "amount": _first_present(item, source, "amount"),
        "industry": item.get("industry") or source.get("industry") or "",
        "factor_scores": item.get("factor_scores") or source.get("factor_scores") or {},
        "dsa_context": dsa_context,
        "dsa_news": dsa_news,
        "dsa_events": dsa_events,
        "dsa_analysis_summary": dsa_analysis_summary,
        "post_analysis_status": item.get("post_analysis_status") or source.get("post_analysis_status") or {},
        "post_analysis_summaries": item.get("post_analysis_summaries") or source.get("post_analysis_summaries") or {},
        "post_analysis_score_deltas": item.get("post_analysis_score_deltas") or source.get("post_analysis_score_deltas") or {},
        "post_analysis_tags": item.get("post_analysis_tags") or source.get("post_analysis_tags") or [],
        "raw": source,
    }
    if not explicit_reason:
        # Provenance must use the same merged fields that the response exposes.
        # In raw-wrapper payloads LLM inputs may live outside the raw snapshot.
        reason, reason_source, reason_quality = _build_candidate_reason(
            normalized,
            factor_weights=factor_weights,
        )
        normalized.update(reason=reason, reason_source=reason_source, reason_quality=reason_quality)
    return normalized


def _strategy_factor_weights(
    strategy_name: str,
    *,
    effective_weights: Any = None,
) -> Dict[str, float]:
    effective = _valid_positive_factor_weights(effective_weights)
    if effective:
        return effective
    strategies = _to_plain(load_screening_strategies())
    if not isinstance(strategies, list):
        return {}
    for strategy in strategies:
        if not isinstance(strategy, dict):
            continue
        name = str(
            strategy.get("id")
            or strategy.get("strategy")
            or strategy.get("strategy_id")
            or strategy.get("name")
            or ""
        )
        if name == strategy_name:
            return _valid_positive_factor_weights(
                strategy.get("factor_weights") or strategy.get("factorWeights")
            )
    return {}


def _strategy_analysis_skills(
    strategy_name: str,
    *,
    raw_data: Optional[Dict[str, Any]] = None,
) -> List[str]:
    from src.services.screening.normalize import normalize_analysis_skills

    if isinstance(raw_data, dict):
        for key in ("analysis_skills", "analysisSkills"):
            if key in raw_data and isinstance(raw_data.get(key), list):
                return normalize_analysis_skills(raw_data.get(key))

    strategies = _to_plain(load_screening_strategies())
    if not isinstance(strategies, list):
        return []
    for strategy in strategies:
        if not isinstance(strategy, dict):
            continue
        name = str(
            strategy.get("id")
            or strategy.get("strategy")
            or strategy.get("strategy_id")
            or strategy.get("name")
            or ""
        )
        if name == strategy_name:
            return normalize_analysis_skills(
                strategy.get("analysis_skills") or strategy.get("analysisSkills")
            )
    return []


def _valid_positive_factor_weights(value: Any) -> Dict[str, float]:
    return {factor: weight for factor, weight in _valid_nonnegative_factor_weights(value).items() if weight > 0}


def _valid_nonnegative_factor_weights(value: Any) -> Dict[str, float]:
    if not isinstance(value, dict):
        return {}
    return {
        str(factor): float(weight)
        for factor, weight in value.items()
        if isinstance(weight, (int, float))
        and math.isfinite(float(weight))
        and float(weight) >= 0
    }


def _attach_candidate_explanations(
    candidate: Dict[str, Any],
    *,
    factor_weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Attach deterministic, provenance-aware candidate explanations."""
    normalized = dict(candidate)
    why_selected: List[Dict[str, Any]] = []
    why_now: List[Dict[str, Any]] = []

    selection_identities: set[Tuple[str, str, str]] = set()

    def add_selection(
        code: str, text: str, source: str, quality: str, *, value: Optional[float] = None,
    ) -> None:
        text = text.strip()
        identity = (text, source, quality)
        if text and identity not in selection_identities:
            why_selected.append(_explanation_item(code, text, source=source, quality=quality, value=value))
            selection_identities.add(identity)

    reason = str(candidate.get("reason") or "").strip()
    ranking_reason = str(candidate.get("ranking_reason") or "").strip()
    llm_thesis = str(candidate.get("llm_thesis") or "").strip()
    summaries = candidate.get("post_analysis_summaries")
    summary_texts = {
        str(value or "").strip() for value in summaries.values()
    } if isinstance(summaries, dict) else set()
    if reason:
        provenance_source = str(candidate.get("reason_source") or "").strip()
        provenance_quality = str(candidate.get("reason_quality") or "").strip()
        if provenance_source and provenance_quality:
            add_selection("selection_reason", reason, provenance_source, provenance_quality)
        elif reason in {ranking_reason, llm_thesis, str(candidate.get("risk_summary") or "").strip()}:
            add_selection("selection_reason", reason, "llm", "inferred")
        elif reason not in summary_texts:
            add_selection("selection_reason", reason, "screening", "observed")
        # A reason aliasing a post-summary has no independent local provenance;
        # the analyzer entries below retain each actual source and its quality.

    add_selection("ranking_reason", ranking_reason, "llm", "inferred")
    add_selection("llm_thesis", llm_thesis, "llm", "inferred")

    llm_score = candidate.get("llm_score")
    if (
        not ranking_reason and not llm_thesis
        and isinstance(llm_score, (int, float)) and not isinstance(llm_score, bool)
        and math.isfinite(float(llm_score))
    ):
        add_selection(
            "llm_ranking", "模型已参与排序（未提供入选理由）", "llm", "inferred",
        )

    factors = candidate.get("factor_scores")
    if isinstance(factors, dict):
        top_factors = sorted(
            (
                (str(key), float(value), float((factor_weights or {}).get(str(key), 0)))
                for key, value in factors.items()
                if isinstance(value, (int, float)) and math.isfinite(float(value))
                and isinstance((factor_weights or {}).get(str(key)), (int, float))
                and math.isfinite(float((factor_weights or {}).get(str(key), 0)))
                and float((factor_weights or {}).get(str(key), 0)) > 0
            ),
            key=lambda factor: factor[1] * factor[2],
            reverse=True,
        )[:3]
        if top_factors:
            text = "、".join(f"{key} {value:.1f}" for key, value, _weight in top_factors)
            add_selection("top_factors", f"核心因子：{text}", "screening", "observed")

    if isinstance(summaries, dict):
        for analyzer, value in summaries.items():
            summary = str(value or "").strip()
            analyzer_name = str(analyzer).strip() or "unknown"
            add_selection(
                "post_analysis_summary",
                summary,
                f"post_analyzer:{analyzer_name}",
                _post_analysis_summary_quality(candidate, analyzer_name),
            )

    statuses = candidate.get("post_analysis_status")
    deltas = candidate.get("post_analysis_score_deltas")
    if isinstance(statuses, dict) and isinstance(deltas, dict):
        for analyzer, delta in deltas.items():
            summary = str(summaries.get(analyzer) or "").strip() if isinstance(summaries, dict) else ""
            if (
                summary or statuses.get(analyzer) != "completed"
                or isinstance(delta, bool) or not isinstance(delta, (int, float))
                or not math.isfinite(float(delta)) or delta == 0
            ):
                continue
            analyzer_name = str(analyzer).strip() or "unknown"
            add_selection(
                "post_analysis_score_delta",
                f"{analyzer_name} 后分析已完成，评分调整 {delta:+g}（未提供摘要）",
                f"post_analyzer:{analyzer_name}",
                _post_analysis_summary_quality(candidate, analyzer_name),
                value=float(delta),
            )

    if not any(item.get("quality") == "observed" for item in why_selected):
        why_selected.append(
            _explanation_item(
                "selection_outcome",
                "已进入当前选股候选结果",
                source="screening",
                quality="observed",
            )
        )

    news_items = candidate.get("dsa_news")
    if isinstance(news_items, list):
        news = next(
            (
                item
                for item in news_items
                if _is_usable_timing_evidence(item)
            ),
            None,
        )
        if news:
            why_now.append(
                _explanation_item(
                    "news",
                    f"消息：{_timing_evidence_text(news)}",
                    source=str(news.get("source")).strip(),
                    quality="observed",
                )
            )

    event_items = candidate.get("dsa_events")
    if isinstance(event_items, list):
        event = next(
            (
                item
                for item in event_items
                if _is_usable_timing_evidence(item)
            ),
            None,
        )
        if event:
            why_now.append(
                _explanation_item(
                    "event",
                    f"事件：{_timing_evidence_text(event)}",
                    source=str(event.get("source")).strip(),
                    quality="observed",
                )
            )

    context = candidate.get("dsa_context")
    quote = context.get("quote") if isinstance(context, dict) and isinstance(context.get("quote"), dict) else {}
    quote_is_current = _quote_is_current_explanation_evidence(quote)
    if quote_is_current and "change_pct" in quote and quote.get("change_pct") is not None:
        change_pct = _safe_float(quote.get("change_pct"))
        if change_pct is not None:
            why_now.append(
                _explanation_item(
                    "quote_change_pct",
                    f"涨跌幅：{change_pct:+.2f}%",
                    source="realtime_quote",
                    quality="observed",
                    value=change_pct,
                )
            )
    if quote_is_current and "amount" in quote and quote.get("amount") is not None:
        amount = _safe_float(quote.get("amount"))
        if amount is not None:
            why_now.append(
                _explanation_item(
                    "quote_amount",
                    f"成交额：{amount:.2f}",
                    source="realtime_quote",
                    quality="observed",
                    value=amount,
                )
            )

    catalysts = candidate.get("llm_catalysts")
    if isinstance(catalysts, list):
        catalyst_text = [str(value).strip() for value in catalysts[:2] if str(value).strip()]
        if catalyst_text:
            why_now.append(
                _explanation_item(
                    "llm_catalyst",
                    f"模型催化判断：{'、'.join(catalyst_text)}",
                    source="llm",
                    quality="inferred",
                )
            )

    if not why_now:
        why_now.append(
            _explanation_item(
                "awaiting_evidence",
                "暂无带来源的价格、消息或事件证据",
                source="screening",
                quality="unknown",
            )
        )

    normalized["why_selected"] = why_selected
    normalized["why_now"] = why_now
    normalized["explanation_quality"] = {
        "why_selected": _explanation_quality(why_selected),
        "why_now": _explanation_quality(why_now),
    }
    return normalized


def _is_recent_explanation_item(item: Dict[str, Any]) -> bool:
    from src.search_service import SearchService

    published = SearchService._normalize_news_publish_date(item.get("published_date"))
    if published is None:
        return False
    age_days = (datetime.now().astimezone().date() - published).days
    return -1 <= age_days <= DSA_SCREENING_WHY_NOW_MAX_AGE_DAYS


def _quote_is_current_explanation_evidence(quote: Dict[str, Any]) -> bool:
    if not quote:
        return False
    if any(quote.get(key) is True for key in ("is_stale", "price_stale", "quote_stale")):
        return False
    if quote.get("available") is False:
        return False
    quality = str(
        quote.get("data_quality")
        or quote.get("quality_status")
        or quote.get("quality")
        or ""
    ).strip().lower()
    return quality not in {"unavailable", "partial", "stale", "missing", "fetch_failed"}


def _explanation_item(
    code: str,
    text: str,
    *,
    source: str,
    quality: str,
    value: Optional[float] = None,
) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "code": code,
        "text": text,
        "source": source,
        "quality": quality,
    }
    if value is not None:
        item["value"] = value
    return item


def _explanation_quality(items: List[Dict[str, Any]]) -> str:
    qualities = {str(item.get("quality") or "unknown") for item in items}
    if qualities == {"observed"}:
        return "ok"
    if "observed" in qualities or "inferred" in qualities:
        return "partial"
    return "unknown"


def _extract_dsa_news_from_context(context: Any) -> List[Dict[str, Any]]:
    if not isinstance(context, dict):
        return []
    news = context.get("news")
    if isinstance(news, dict):
        results = news.get("results")
    elif isinstance(news, list):
        results = news
    else:
        results = None
    if not isinstance(results, list):
        return []
    return [item for item in results if isinstance(item, dict)]


def _extract_dsa_events_from_context(context: Any) -> List[Dict[str, Any]]:
    if not isinstance(context, dict):
        return []
    events = context.get("events")
    if isinstance(events, dict):
        results = events.get("results")
    elif isinstance(events, list):
        results = events
    else:
        results = None
    if not isinstance(results, list):
        return []
    return [item for item in results if isinstance(item, dict)]


def _extract_dsa_analysis_summary_from_context(context: Any) -> str:
    if not isinstance(context, dict):
        return ""
    for key in ("dsa_analysis_summary", "analysis_summary", "summary"):
        value = context.get(key)
        if isinstance(value, str) and value.strip():
            return value
    news = context.get("news")
    if isinstance(news, dict):
        for key in ("analysis_summary", "summary"):
            value = news.get(key)
            if isinstance(value, str) and value.strip():
                return value
    news_items = _extract_dsa_news_from_context(context)
    if not news_items:
        return ""
    quote = context.get("quote") if isinstance(context.get("quote"), dict) else {}
    fundamentals = context.get("fundamentals") if isinstance(context.get("fundamentals"), dict) else {}
    return _build_dsa_analysis_summary({}, quote, fundamentals, {"results": news_items})


def _first_present(primary: Dict[str, Any], source: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if primary.get(key) is not None:
            return primary.get(key)
        if source.get(key) is not None:
            return source.get(key)
    return None


def _build_candidate_reason(
    item: Dict[str, Any],
    *,
    factor_weights: Optional[Dict[str, float]] = None,
) -> Tuple[str, str, str]:
    summaries = item.get("post_analysis_summaries")
    if isinstance(summaries, dict):
        for analyzer, value in summaries.items():
            if value:
                analyzer_name = str(analyzer).strip() or "unknown"
                return (
                    str(value),
                    f"post_analyzer:{analyzer_name}",
                    _post_analysis_summary_quality(item, analyzer_name),
                )

    factors = item.get("factor_scores")
    parts: List[str] = []
    if isinstance(factors, dict) and factors and factor_weights:
        top_factors = sorted(
            (
                (str(key), float(value), float(factor_weights.get(str(key), 0)))
                for key, value in factors.items()
                if isinstance(value, (int, float))
                and math.isfinite(float(value))
                and isinstance(factor_weights.get(str(key)), (int, float))
                and math.isfinite(float(factor_weights.get(str(key), 0)))
                and float(factor_weights.get(str(key), 0)) > 0
            ),
            key=lambda factor: factor[1] * factor[2],
            reverse=True,
        )[:3]
        if top_factors:
            factor_text = "、".join(
                f"{key} {value:.1f}" for key, value, _weight in top_factors
            )
            parts.append(f"主要因子：{factor_text}")
    reason = "；".join(parts)
    return (reason, "screening", "observed") if reason else ("", "", "")


def _post_analysis_summary_quality(item: Dict[str, Any], analyzer: str) -> str:
    analyzer_name = analyzer.strip().lower()
    scorecard_uses_llm = analyzer_name == "scorecard" and (
        item.get("llm_confidence") is not None
        or bool(item.get("llm_catalysts"))
        or bool(item.get("llm_risks"))
    )
    if analyzer_name == "scorecard" and not scorecard_uses_llm:
        return "observed"
    return "inferred"


def _to_plain(value: Any) -> Any:
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict") and callable(value.dict):
        return value.dict()
    if isinstance(value, list):
        return [_to_plain(item) for item in value]
    return value
