# -*- coding: utf-8 -*-
"""
===================================
股票智能分析系统 - 大盘复盘模块（支持 A 股 / 港股 / 美股 / 日本 / 韩国 / 台股）
===================================

职责：
1. 根据 MARKET_REVIEW_REGION 配置选择市场区域（cn / hk / us / jp / kr / tw / both）
2. 执行大盘复盘分析并生成复盘报告
3. 保存和发送复盘报告
"""

import logging
import inspect
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional
import uuid

from src.config import get_config
from data_provider.board_rankings import (
    BOARD_MOVERS_SAMPLE_SOURCE,
    filter_concept_rankings,
    strip_invalid_saved_ranking_tables,
)
from src.notification import NotificationService
from src.market_analyzer import MarketAnalyzer, MarketIndex, MarketOverview
from src.report_language import normalize_report_language
from src.search_service import SearchService
from src.analyzer import AnalysisResult, GeminiAnalyzer
from src.llm.generation_backend import GenerationError
from src.services.run_diagnostics import (
    current_diagnostic_snapshot,
    record_history_run,
    record_notification_run,
)
from src.schemas.market_light import MARKET_LIGHT_REGIONS
from src.utils.market_review_region import (
    MARKET_REVIEW_REGION_ORDER,
    normalize_market_review_region_lenient,
)


logger = logging.getLogger(__name__)

MARKET_REVIEW_HISTORY_CODE = "MARKET"
MARKET_REVIEW_REPORT_TYPE = "market_review"
_MARKET_REVIEW_MARKETS = (
    ('cn', 'cn_title', 'A 股'),
    ('hk', 'hk_title', '港股'),
    ('us', 'us_title', '美股'),
    ('jp', 'jp_title', '日股'),
    ('kr', 'kr_title', '韩股'),
    ('tw', 'tw_title', '台股'),
    ('au', 'au_title', '澳股'),
)
_MARKET_REVIEW_REGION_ORDER = MARKET_REVIEW_REGION_ORDER


@dataclass
class MarketReviewRunResult:
    """Structured result for API/Web consumers while keeping Markdown compatibility."""

    report: str
    market_review_payload: Dict[str, Any] = field(default_factory=dict)
    viewmodel: Optional[Any] = None


_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return default if num != num else num


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def coerce_market_overview_from_payload(
    payload: Optional[Mapping[str, Any]],
    *,
    region_hint: str = "",
) -> Optional[MarketOverview]:
    """Reconstruct a ``MarketOverview`` from a persisted or runtime ``market_review_payload``."""
    if not isinstance(payload, Mapping) or not payload:
        return None

    markets_map = payload.get("markets")
    if isinstance(markets_map, Mapping) and markets_map:
        return _build_multi_market_overview({}, payloads=markets_map)

    region = str(payload.get("region") or region_hint or "").strip().lower()
    raw_indices = payload.get("indices")
    indices: List[MarketIndex] = []
    if isinstance(raw_indices, (list, tuple)):
        for row in raw_indices:
            if not isinstance(row, Mapping):
                continue
            code = str(row.get("code") or "").strip()
            name = str(row.get("name") or "").strip()
            if not (code or name):
                continue
            indices.append(
                MarketIndex(
                    code=code,
                    name=name,
                    current=_safe_float(row.get("current")),
                    change=_safe_float(row.get("change")),
                    change_pct=_safe_float(row.get("change_pct")),
                    open=_safe_float(row.get("open")),
                    high=_safe_float(row.get("high")),
                    low=_safe_float(row.get("low")),
                    volume=_safe_float(row.get("volume")),
                    amount=_safe_float(row.get("amount")) if region in ("", "cn") else 0.0,
                    amplitude=_safe_float(row.get("amplitude")),
                )
            )

    breadth = payload.get("breadth") if isinstance(payload.get("breadth"), Mapping) else {}
    sectors = payload.get("sectors") if isinstance(payload.get("sectors"), Mapping) else {}
    concepts = payload.get("concepts") if isinstance(payload.get("concepts"), Mapping) else {}
    top_sectors = [dict(r) for r in (sectors.get("top") or []) if isinstance(r, Mapping)]
    bottom_sectors = [dict(r) for r in (sectors.get("bottom") or []) if isinstance(r, Mapping)]
    top_concepts = [dict(r) for r in (concepts.get("top") or []) if isinstance(r, Mapping)]
    bottom_concepts = [dict(r) for r in (concepts.get("bottom") or []) if isinstance(r, Mapping)]
    date_text = str(payload.get("date") or payload.get("trade_date") or "").strip()

    has_structured_stats = bool(
        indices
        or top_sectors
        or bottom_sectors
        or top_concepts
        or bottom_concepts
        or any(
            breadth.get(k)
            for k in (
                "up_count",
                "down_count",
                "flat_count",
                "limit_up_count",
                "limit_down_count",
                "total_amount",
            )
        )
    )
    if not has_structured_stats and not date_text:
        return None

    is_cn = region in ("", "cn")
    return MarketOverview(
        date=date_text or datetime.now().strftime("%Y-%m-%d"),
        indices=indices,
        up_count=_safe_int(breadth.get("up_count")) if is_cn else 0,
        down_count=_safe_int(breadth.get("down_count")) if is_cn else 0,
        flat_count=_safe_int(breadth.get("flat_count")) if is_cn else 0,
        limit_up_count=_safe_int(breadth.get("limit_up_count")) if is_cn else 0,
        limit_down_count=_safe_int(breadth.get("limit_down_count")) if is_cn else 0,
        total_amount=_safe_float(breadth.get("total_amount")) if is_cn else 0.0,
        top_sectors=top_sectors,
        bottom_sectors=bottom_sectors,
        top_concepts=top_concepts,
        bottom_concepts=bottom_concepts,
    )


def _clone_index_for_market(index: Any, market: str) -> MarketIndex:
    return MarketIndex(
        code=str(getattr(index, "code", "") or ""),
        name=str(getattr(index, "name", "") or ""),
        current=_safe_float(getattr(index, "current", 0.0)),
        change=_safe_float(getattr(index, "change", 0.0)),
        change_pct=_safe_float(getattr(index, "change_pct", 0.0)),
        open=_safe_float(getattr(index, "open", 0.0)),
        high=_safe_float(getattr(index, "high", 0.0)),
        low=_safe_float(getattr(index, "low", 0.0)),
        prev_close=_safe_float(getattr(index, "prev_close", 0.0)),
        volume=_safe_float(getattr(index, "volume", 0.0)),
        # Index turnover unit in MarketReviewViewModel is CNY 亿元; avoid mislabeling foreign turnover.
        amount=_safe_float(getattr(index, "amount", 0.0)) if market == "cn" else 0.0,
        amplitude=_safe_float(getattr(index, "amplitude", 0.0)),
    )


def _build_multi_market_overview(
    overviews_by_market: Mapping[str, Any],
    *,
    payloads: Optional[Mapping[str, Any]] = None,
) -> Optional[MarketOverview]:
    """Aggregate indices and CN market breadth/boards across multiple regions."""
    ordered_markets: List[str] = []
    for mkt in _MARKET_REVIEW_REGION_ORDER:
        if mkt in overviews_by_market or (isinstance(payloads, Mapping) and mkt in payloads):
            ordered_markets.append(mkt)
    for mkt in list(overviews_by_market.keys()) + (list(payloads.keys()) if isinstance(payloads, Mapping) else []):
        if mkt not in ordered_markets:
            ordered_markets.append(mkt)

    resolved: Dict[str, MarketOverview] = {}
    for mkt in ordered_markets:
        ov = overviews_by_market.get(mkt)
        if ov is None and isinstance(payloads, Mapping):
            mkt_payload = payloads.get(mkt)
            if isinstance(mkt_payload, Mapping):
                ov = coerce_market_overview_from_payload(mkt_payload, region_hint=mkt)
        if ov is not None:
            resolved[mkt] = ov

    if not resolved:
        return None

    combined_indices: List[MarketIndex] = []
    seen_index_keys: set[tuple[str, str]] = set()
    date_text = ""
    for mkt in ordered_markets:
        ov = resolved.get(mkt)
        if ov is None:
            continue
        if not date_text and getattr(ov, "date", ""):
            date_text = str(ov.date).strip()
        raw_indices = getattr(ov, "indices", None)
        if isinstance(raw_indices, (list, tuple)):
            for idx in raw_indices:
                cloned = _clone_index_for_market(idx, mkt)
                dedup_key = (mkt, cloned.code or cloned.name)
                if dedup_key not in seen_index_keys and (cloned.code or cloned.name):
                    seen_index_keys.add(dedup_key)
                    combined_indices.append(cloned)

    cn_ov = resolved.get("cn")
    board_source = cn_ov
    if board_source is None:
        for mkt in ordered_markets:
            cand = resolved.get(mkt)
            if cand is not None and (
                getattr(cand, "top_concepts", None)
                or getattr(cand, "bottom_concepts", None)
                or getattr(cand, "top_sectors", None)
                or getattr(cand, "bottom_sectors", None)
            ):
                board_source = cand
                break

    return MarketOverview(
        date=date_text or datetime.now().strftime("%Y-%m-%d"),
        indices=combined_indices,
        up_count=_safe_int(getattr(cn_ov, "up_count", 0)) if cn_ov is not None else 0,
        down_count=_safe_int(getattr(cn_ov, "down_count", 0)) if cn_ov is not None else 0,
        flat_count=_safe_int(getattr(cn_ov, "flat_count", 0)) if cn_ov is not None else 0,
        limit_up_count=_safe_int(getattr(cn_ov, "limit_up_count", 0)) if cn_ov is not None else 0,
        limit_down_count=_safe_int(getattr(cn_ov, "limit_down_count", 0)) if cn_ov is not None else 0,
        total_amount=_safe_float(getattr(cn_ov, "total_amount", 0.0)) if cn_ov is not None else 0.0,
        top_sectors=list(getattr(board_source, "top_sectors", None) or []) if board_source is not None else [],
        bottom_sectors=list(getattr(board_source, "bottom_sectors", None) or []) if board_source is not None else [],
        top_concepts=list(getattr(board_source, "top_concepts", None) or []) if board_source is not None else [],
        bottom_concepts=list(getattr(board_source, "bottom_concepts", None) or []) if board_source is not None else [],
    )


def build_market_review_viewmodel_from_context(
    *,
    overview: Any = None,
    payload: Optional[Mapping[str, Any]] = None,
    report_markdown: str = "",
    report_language: Optional[str] = "zh",
    report_date: Optional[str] = None,
) -> Optional[Any]:
    """Build a ``MarketReviewViewModel`` from live overview, cached payload, or summary Markdown."""
    from src.services.report_viewmodel import build_market_review_viewmodel

    effective_overview = overview
    if effective_overview is None and isinstance(payload, Mapping) and payload:
        effective_overview = coerce_market_overview_from_payload(payload)

    clean_markdown = str(report_markdown or "").strip()
    if effective_overview is None:
        if not clean_markdown:
            return None
        inferred_date = str(report_date or "").strip()
        if not inferred_date:
            match = _ISO_DATE_RE.search(clean_markdown)
            inferred_date = match.group(1) if match else datetime.now().strftime("%Y-%m-%d")
        effective_overview = MarketOverview(date=inferred_date)

    return build_market_review_viewmodel(
        effective_overview,
        report_markdown=report_markdown or "",
        report_language=report_language,
    )


def _refresh_market_review_history_diagnostics(*, query_id: str) -> None:
    """Refresh persisted market-review diagnostics after late flow events are recorded."""
    diagnostic_snapshot = current_diagnostic_snapshot()
    if diagnostic_snapshot is None:
        return

    try:
        from src.storage import DatabaseManager

        db = DatabaseManager.get_instance()
        updater = getattr(db, "update_analysis_history_diagnostics", None)
        if callable(updater):
            updater(
                query_id=query_id,
                code=MARKET_REVIEW_HISTORY_CODE,
                diagnostics=diagnostic_snapshot,
            )
    except Exception as exc:
        logger.warning("Failed to write back market review run diagnostics (fail-open): %s", exc)


def _record_market_review_notification_run(
    *,
    query_id: str,
    channel: str,
    status: str,
    success: bool,
    attempts: int = 1,
    error_message: Optional[Any] = None,
) -> None:
    record_notification_run(
        channel=channel,
        status=status,
        success=success,
        attempts=attempts,
        error_message=error_message,
    )
    _refresh_market_review_history_diagnostics(query_id=query_id)


def _collect_market_light_snapshot(
    snapshots: Dict[str, Dict[str, Any]],
    *,
    region: str,
    review_result: Any,
) -> None:
    if region not in MARKET_LIGHT_REGIONS:
        return
    snapshot = getattr(review_result, "market_light_snapshot", None)
    if isinstance(snapshot, dict) and snapshot:
        snapshots[region] = snapshot


def _get_market_review_text(language: str) -> dict[str, str]:
    normalized = normalize_report_language(language)
    if normalized == "en":
        return {
            "root_title": "# 🎯 Market Review",
            "push_title": "🎯 Market Review",
            "cn_title": "# A-share Market Recap",
            "us_title": "# US Market Recap",
            "hk_title": "# HK Market Recap",
            "jp_title": "# Japan Market Recap",
            "kr_title": "# Korea Market Recap",
            "tw_title": "# Taiwan Market Recap",
            "au_title": "# Australian ASX Market Recap",
            "separator": "> Next market recap follows",
        }
    if normalized == "ko":
        return {
            "root_title": "# 🎯 시황 리뷰",
            "push_title": "🎯 시황 리뷰",
            "cn_title": "# 중국 A주 시황 리뷰",
            "us_title": "# 미국 시황 리뷰",
            "hk_title": "# 홍콩 시황 리뷰",
            "jp_title": "# 일본 시황 리뷰",
            "kr_title": "# 한국 시황 리뷰",
            "tw_title": "# 대만 시황 리뷰",
            "au_title": "# 호주 ASX 시황 리뷰",
            "separator": "> 다음 시장 시황 리뷰",
        }
    return {
        "root_title": "# 🎯 大盘复盘",
        "push_title": "🎯 大盘复盘",
        "cn_title": "# A股大盘复盘",
        "us_title": "# 美股大盘复盘",
        "hk_title": "# 港股大盘复盘",
        "jp_title": "# 日股大盘复盘",
        "kr_title": "# 韩股大盘复盘",
        "tw_title": "# 台股大盘复盘",
        "au_title": "# 澳股 ASX 大盘复盘",
        "separator": "> 以下为下一市场大盘复盘",
    }


def _get_market_review_market_heading(language: Any, market: str) -> str:
    review_text = _get_market_review_text(str(language or "zh"))
    title_key = next(
        (candidate_title_key for mkt, candidate_title_key, _ in _MARKET_REVIEW_MARKETS if mkt == market),
        "",
    )
    return str(review_text.get(title_key) or market.upper()).lstrip("#").strip()


def _market_review_region_metadata(region: Any) -> str:
    normalized = str(region or "").strip().lower()
    if normalized in {market for market, _, _ in _MARKET_REVIEW_MARKETS}:
        return f"[dsa-market-region]: # ({normalized})\n\n"
    return ""


def _resolve_market_review_regions(raw_region: Optional[str]) -> list[str]:
    """Normalize MARKET_REVIEW_REGION into an ordered, non-empty region list."""

    normalized = normalize_market_review_region_lenient(raw_region) or "cn"
    return normalized.split(",")


def _get_market_review_progress_text(language: str, stage: str) -> str:
    normalized = normalize_report_language(language)
    if normalized in ("en", "ko"):
        messages = {
            "prepare": "Preparing market review data...",
            "save": "Saving market review report and history...",
            "notify": "Sending market review notification...",
        }
    else:
        messages = {
            "prepare": "正在准备大盘复盘数据...",
            "save": "正在保存大盘复盘报告与历史记录...",
            "notify": "正在发送大盘复盘推送通知...",
        }
    return messages.get(stage, "")


def _get_market_review_progress_label(language: str, market: str, zh_label: str) -> str:
    normalized = normalize_report_language(language)
    if normalized in ("en", "ko"):
        labels = {
            "cn": "A-share",
            "hk": "HK",
            "us": "US",
            "jp": "Japan",
            "kr": "Korea",
            "tw": "Taiwan",
            "au": "ASX",
        }
        return labels.get(market, market.upper())
    return zh_label


def run_market_review(
    notifier: NotificationService,
    analyzer: Optional[GeminiAnalyzer] = None,
    search_service: Optional[SearchService] = None,
    config: Optional[object] = None,
    send_notification: bool = True,
    merge_notification: bool = False,
    override_region: Optional[str] = None,
    query_id: Optional[str] = None,
    return_structured: bool = False,
    save_report_file: bool = True,
    persist_history: bool = True,
    trigger_source: str = "cli",
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> Optional[str] | Optional[MarketReviewRunResult]:
    """
    执行大盘复盘分析

    Args:
        notifier: 通知服务
        analyzer: AI分析器（可选）
        search_service: 搜索服务（可选）
        config: 本次复盘使用的配置（可选，未传时读取全局配置）
        send_notification: 是否发送通知
        merge_notification: 是否合并推送（跳过本次推送，由 main 层合并个股+大盘后统一发送，Issue #190）
        override_region: 覆盖 config 的 market_review_region（Issue #373 交易日过滤后有效子集）
        query_id: 历史记录关联 ID；API 后台任务会传入 task_id，CLI/Bot 为空时自动生成
        save_report_file: 是否保存 Markdown 文件；上下文生成路径可关闭以避免多区域临时复盘互相覆盖
        persist_history: 是否写入 analysis_history；预热路径可关闭以避免覆盖用户可见的同日大盘复盘记录
        trigger_source: 触发来源，用于日志排障（cli/schedule/api/bot/service 等）

    Returns:
        复盘报告文本
    """
    runtime_config = config or get_config()
    history_query_id = query_id or f"market_review_{uuid.uuid4().hex}"
    report_language = getattr(runtime_config, "report_language", "zh")
    review_text = _get_market_review_text(report_language)
    raw_region = (
        override_region
        if override_region is not None
        else (getattr(runtime_config, 'market_review_region', 'cn') or 'cn')
    )
    run_markets = _resolve_market_review_regions(raw_region)
    persist_region = ','.join(run_markets) if len(run_markets) > 1 else run_markets[0]
    logger.info(
        "[MarketReview] component=market_review action=start trigger_source=%s query_id=%s region=%s",
        trigger_source,
        history_query_id,
        persist_region,
    )

    last_progress = 0

    def _emit_progress(progress: int, message: str) -> None:
        nonlocal last_progress
        if progress_callback is None:
            return
        clamped = max(1, min(99, int(progress)))
        if clamped < last_progress:
            clamped = last_progress
        last_progress = clamped
        try:
            progress_callback(clamped, str(message))
        except Exception as exc:
            logger.debug(
                "[MarketReview] component=market_review action=progress_callback "
                "status=failed query_id=%s error=%s",
                history_query_id,
                exc,
            )

    primary_overview: Optional[Any] = None
    review_viewmodel: Optional[Any] = None

    try:
        if len(run_markets) > 1:
            # 多市场顺序执行，合并报告
            parts = []
            market_light_snapshots: Dict[str, Dict[str, Any]] = {}
            market_review_payloads: Dict[str, Dict[str, Any]] = {}
            market_overviews: Dict[str, Any] = {}
            selected_markets = [
                (mkt, title_key, label)
                for mkt, title_key, label in _MARKET_REVIEW_MARKETS
                if mkt in run_markets
            ]
            total_markets = len(selected_markets)
            for market_idx, (mkt, title_key, label) in enumerate(selected_markets):
                logger.info(
                    "[MarketReview] component=market_review action=build_report "
                    "trigger_source=%s query_id=%s region=%s label=%s",
                    trigger_source,
                    history_query_id,
                    mkt,
                    label,
                )
                mkt_analyzer = MarketAnalyzer(
                    search_service=search_service,
                    analyzer=analyzer,
                    region=mkt,
                    config=runtime_config,
                )
                if progress_callback is not None and total_markets > 0:
                    slice_start = 15.0 + (73.0 * market_idx) / total_markets
                    slice_end = 15.0 + (73.0 * (market_idx + 1)) / total_markets
                    market_prefix = _get_market_review_progress_label(report_language, mkt, label)
                    _emit_progress(
                        max(15, min(88, int(round(slice_start)))),
                        f"[{market_prefix}] {_get_market_review_progress_text(report_language, 'prepare')}",
                    )

                    def _market_progress(
                        stage_progress: int,
                        stage_message: str,
                        start: float = slice_start,
                        end: float = slice_end,
                        prefix: str = market_prefix,
                    ) -> None:
                        ratio = max(0, min(100, int(stage_progress))) / 100.0
                        mapped = max(15, min(88, int(round(start + ratio * (end - start)))))
                        _emit_progress(mapped, f"[{prefix}] {stage_message}")

                    review_result = mkt_analyzer.run_daily_review_with_snapshot(
                        progress_callback=_market_progress
                    )
                else:
                    review_result = mkt_analyzer.run_daily_review_with_snapshot()
                mkt_overview = getattr(review_result, "overview", None)
                if mkt_overview is not None:
                    market_overviews[mkt] = mkt_overview
                mkt_report = review_result.report
                _collect_market_light_snapshot(
                    market_light_snapshots,
                    region=mkt,
                    review_result=review_result,
                )
                market_review_payloads[mkt] = _coerce_market_review_payload(
                    review_result,
                    region=mkt,
                    report=mkt_report,
                )
                if mkt_report:
                    parts.append(f"{review_text[title_key]}\n\n{mkt_report}")
            if parts:
                review_report = f"\n\n---\n\n{review_text['separator']}\n\n".join(parts)
                primary_overview = _build_multi_market_overview(
                    market_overviews,
                    payloads=market_review_payloads,
                )
            else:
                review_report = None
        else:
            run_region = run_markets[0]
            label = next(
                (market_label for mkt, _, market_label in _MARKET_REVIEW_MARKETS if mkt == run_region),
                run_region,
            )
            logger.info(
                "[MarketReview] component=market_review action=build_report "
                "trigger_source=%s query_id=%s region=%s label=%s",
                trigger_source,
                history_query_id,
                run_region,
                label,
            )
            market_analyzer = MarketAnalyzer(
                search_service=search_service,
                analyzer=analyzer,
                region=run_region,
                config=runtime_config,
            )
            if progress_callback is not None:
                _emit_progress(15, _get_market_review_progress_text(report_language, "prepare"))

                def _single_market_progress(stage_progress: int, stage_message: str) -> None:
                    mapped = max(15, min(88, int(stage_progress)))
                    _emit_progress(mapped, stage_message)

                review_result = market_analyzer.run_daily_review_with_snapshot(
                    progress_callback=_single_market_progress
                )
            else:
                review_result = market_analyzer.run_daily_review_with_snapshot()
            primary_overview = getattr(review_result, "overview", None)
            review_report = review_result.report
            market_light_snapshots = {}
            _collect_market_light_snapshot(
                market_light_snapshots,
                region=run_region,
                review_result=review_result,
            )
            market_review_payloads = {
                run_region: _coerce_market_review_payload(
                    review_result,
                    region=run_region,
                    report=review_report,
                )
            }
        
        if review_report:
            market_review_payload = _build_combined_market_review_payload(
                review_report=review_report,
                payloads=market_review_payloads,
                region=persist_region,
                language=report_language,
                root_title=review_text["root_title"],
            )
            markdown_report = _render_market_review_payload_markdown(
                market_review_payload,
                wrapper_title=review_text["root_title"],
            )
            merge_markdown_report = _render_market_review_merge_markdown(
                market_review_payload,
                review_report=review_report,
            )
            if save_report_file or persist_history:
                _emit_progress(92, _get_market_review_progress_text(report_language, "save"))
            if save_report_file:
                # 保存报告到文件
                date_str = datetime.now().strftime('%Y%m%d')
                report_filename = f"market_review_{date_str}.md"
                filepath = notifier.save_report_to_file(
                    markdown_report,
                    report_filename
                )
                logger.info(
                    "[MarketReview] component=market_review action=save_report "
                    "trigger_source=%s query_id=%s region=%s path=%s",
                    trigger_source,
                    history_query_id,
                    persist_region,
                    filepath,
                )

            if persist_history:
                _persist_market_review_history(
                    review_report=review_report,
                    markdown_report=markdown_report,
                    region=persist_region,
                    config=runtime_config,
                    query_id=history_query_id,
                    market_light_snapshots=market_light_snapshots,
                    market_review_payload=market_review_payload,
                )
            
            # 推送通知（合并模式下跳过，由 main 层统一发送）
            if merge_notification and send_notification:
                try:
                    review_viewmodel = build_market_review_viewmodel_from_context(
                        overview=primary_overview,
                        payload=market_review_payload,
                        report_markdown=merge_markdown_report,
                        report_language=getattr(runtime_config, "report_language", "zh"),
                    )
                    if notifier is not None and review_viewmodel is not None:
                        setattr(notifier, "_last_market_review_viewmodel", review_viewmodel)
                except Exception as vm_exc:
                    logger.warning(
                        "[MarketReview] Failed to build merged market review ViewModel: %s",
                        vm_exc,
                    )
                logger.info(
                    "[MarketReview] component=market_review action=skip_standalone_notification "
                    "trigger_source=%s query_id=%s region=%s",
                    trigger_source,
                    history_query_id,
                    persist_region,
                )
                _record_market_review_notification_run(
                    query_id=history_query_id,
                    channel="report",
                    status="skipped",
                    success=False,
                    attempts=0,
                )
            elif send_notification and notifier.is_available():
                _emit_progress(96, _get_market_review_progress_text(report_language, "notify"))
                # 添加标题
                report_content = _render_market_review_payload_markdown(
                    market_review_payload,
                    wrapper_title=review_text["push_title"],
                )

                send_kwargs: Dict[str, Any] = {
                    "email_send_to_all": True,
                    "route_type": "report",
                }
                try:
                    send_params = inspect.signature(notifier.send).parameters
                except (TypeError, ValueError):
                    send_params = {}
                if "structured_payload" in send_params:
                    send_kwargs["structured_payload"] = market_review_payload
                if "report_language" in send_params:
                    send_kwargs["report_language"] = normalize_report_language(
                        getattr(runtime_config, "report_language", "zh")
                    )
                if "viewmodel" in send_params:
                    try:
                        review_viewmodel = build_market_review_viewmodel_from_context(
                            overview=primary_overview,
                            payload=market_review_payload,
                            report_markdown=report_content,
                            report_language=getattr(runtime_config, "report_language", "zh"),
                        )
                        if review_viewmodel is not None:
                            send_kwargs["viewmodel"] = review_viewmodel
                    except Exception as vm_exc:
                        logger.warning(
                            "[MarketReview] Failed to build market review ViewModel; falling back to Markdown: %s",
                            vm_exc,
                        )
                success = notifier.send(report_content, **send_kwargs)
                _record_market_review_notification_run(
                    query_id=history_query_id,
                    channel="report",
                    status="success" if success else "failed",
                    success=success,
                )
                if success:
                    logger.info(
                        "[MarketReview] component=market_review action=send_notification "
                        "status=success trigger_source=%s query_id=%s region=%s",
                        trigger_source,
                        history_query_id,
                        persist_region,
                    )
                else:
                    logger.warning(
                        "[MarketReview] component=market_review action=send_notification "
                        "status=failed trigger_source=%s query_id=%s region=%s",
                        trigger_source,
                        history_query_id,
                        persist_region,
                    )
            elif not send_notification:
                logger.info(
                    "[MarketReview] component=market_review action=skip_notification "
                    "reason=no_notify trigger_source=%s query_id=%s region=%s",
                    trigger_source,
                    history_query_id,
                    persist_region,
                )
                _record_market_review_notification_run(
                    query_id=history_query_id,
                    channel="report",
                    status="skipped",
                    success=False,
                    attempts=0,
                )
            else:
                logger.info(
                    "[MarketReview] component=market_review action=skip_notification "
                    "reason=not_configured trigger_source=%s query_id=%s region=%s",
                    trigger_source,
                    history_query_id,
                    persist_region,
                )
                _record_market_review_notification_run(
                    query_id=history_query_id,
                    channel="report",
                    status="not_configured",
                    success=False,
                    attempts=0,
                )
            
            if return_structured:
                if review_viewmodel is None:
                    try:
                        review_viewmodel = build_market_review_viewmodel_from_context(
                            overview=primary_overview,
                            payload=market_review_payload,
                            report_markdown=markdown_report,
                            report_language=getattr(runtime_config, "report_language", "zh"),
                        )
                    except Exception as vm_exc:
                        logger.warning(
                            "[MarketReview] Failed to build structured return ViewModel: %s",
                            vm_exc,
                        )
                return MarketReviewRunResult(
                    report=review_report,
                    market_review_payload=market_review_payload,
                    viewmodel=review_viewmodel,
                )
            if merge_notification:
                return merge_markdown_report
            return review_report
        
    except GenerationError:
        logger.exception(
            "[MarketReview] component=market_review action=failed "
            "reason=generation_backend_config trigger_source=%s query_id=%s region=%s",
            trigger_source,
            history_query_id,
            persist_region,
        )
        raise
    except Exception:
        logger.exception(
            "[MarketReview] component=market_review action=failed "
            "trigger_source=%s query_id=%s region=%s",
            trigger_source,
            history_query_id,
            persist_region,
        )
    
    return None


def _coerce_market_review_payload(
    review_result: Any,
    *,
    region: str,
    report: Optional[str],
) -> Dict[str, Any]:
    payload = getattr(review_result, "structured_payload", None)
    if isinstance(payload, dict) and payload:
        return payload
    return {
        "version": 1,
        "kind": MARKET_REVIEW_REPORT_TYPE,
        "region": region,
        "title": "",
        "sections": [{"key": "full_review", "title": "Review", "markdown": report or ""}],
        "markdown_report": report or "",
    }


def _build_combined_market_review_payload(
    *,
    review_report: str,
    payloads: Dict[str, Dict[str, Any]],
    region: str,
    language: str,
    root_title: str,
) -> Dict[str, Any]:
    normalized_language = normalize_report_language(language)
    title = root_title.lstrip("#").strip()
    if len(payloads) == 1:
        payload = dict(next(iter(payloads.values())))
        payload["version"] = payload.get("version") or 1
        payload["kind"] = MARKET_REVIEW_REPORT_TYPE
        payload["region"] = region
        payload["language"] = payload.get("language") or normalized_language
        payload["root_title"] = title
        payload["markdown_report"] = review_report
        return payload
    return {
        "version": 1,
        "kind": MARKET_REVIEW_REPORT_TYPE,
        "region": region,
        "language": normalized_language,
        "title": title,
        "root_title": title,
        "markets": payloads,
        "markdown_report": review_report,
    }


def _render_market_review_payload_markdown(
    payload: Dict[str, Any],
    *,
    wrapper_title: Optional[str] = None,
) -> str:
    """Render Markdown from the structured market-review payload for file/push compatibility."""
    metadata = _market_review_region_metadata(payload.get("region"))
    body = _render_market_review_payload_body(payload)
    if wrapper_title:
        return f"{metadata}{wrapper_title}\n\n{body}".strip()
    return f"{metadata}{body}".strip()


def _render_market_review_merge_markdown(
    payload: Dict[str, Any],
    *,
    review_report: str,
) -> str:
    """Render market-review body for the outer combined notification wrapper."""
    markets = payload.get("markets")
    if isinstance(markets, dict) and markets:
        return _render_market_review_payload_markdown(payload)
    return _append_missing_sector_payload_block(review_report, payload)


def _render_market_review_payload_body(payload: Dict[str, Any]) -> str:
    markets = payload.get("markets")
    if isinstance(markets, dict) and markets:
        markdown_report = payload.get("markdown_report")
        if isinstance(markdown_report, str) and markdown_report.strip():
            original_markdown = markdown_report.strip()
            rendered = original_markdown
            for market in _MARKET_REVIEW_REGION_ORDER:
                market_payload = markets.get(market)
                if not isinstance(market_payload, dict):
                    continue
                title_prefix = str(market_payload.get("title") or market.upper()).strip()
                wrapper_title = _get_market_review_market_heading(payload.get("language"), market)
                segment_title_prefix = title_prefix
                if wrapper_title and _extract_market_markdown_segment(original_markdown, wrapper_title):
                    segment_title_prefix = wrapper_title
                rendered = _append_missing_sector_payload_block_to_market_segment(
                    rendered,
                    market_payload,
                    title_prefix=title_prefix,
                    segment_title_prefix=segment_title_prefix,
                )
            return rendered
        parts = []
        for market in _MARKET_REVIEW_REGION_ORDER:
            market_payload = markets.get(market)
            if isinstance(market_payload, dict):
                parts.append(_render_single_market_review_payload(market_payload))
        return "\n\n---\n\n".join(part for part in parts if part).strip()
    return _render_single_market_review_payload(payload)


def _render_single_market_review_payload(payload: Dict[str, Any]) -> str:
    sections = payload.get("sections")
    if not isinstance(sections, list) or not sections:
        markdown = payload.get("markdown_report")
        rendered = markdown if isinstance(markdown, str) else ""
        return _append_missing_sector_payload_block(rendered, payload)

    title = payload.get("title")
    normalized_title = _normalize_market_review_heading(title)
    lines = []
    if isinstance(title, str) and title.strip():
        lines.extend([f"## {title.strip()}", ""])
    for section in sections:
        if not isinstance(section, dict):
            continue
        section_title = str(section.get("title") or "").strip()
        markdown = str(section.get("markdown") or "").strip()
        if not markdown:
            continue
        should_render_section_title = (
            section_title
            and section.get("key") != "overview"
            and _normalize_market_review_heading(section_title) != normalized_title
        )
        if should_render_section_title:
            lines.extend([f"### {section_title}", ""])
        lines.extend([markdown, ""])
    return _append_missing_sector_payload_block("\n".join(lines).strip(), payload)


def _append_missing_sector_payload_block(
    markdown: str,
    payload: Dict[str, Any],
    *,
    title_prefix: str = "",
    segment_title_prefix: str = "",
) -> str:
    markdown = strip_invalid_saved_ranking_tables(markdown, payload.get("concepts"))
    check_title_prefix = segment_title_prefix or title_prefix
    # OR-COR-e7c6a2d1：行业与概念分别判定缺失、分别补齐，避免全局判定连坐。
    has_industry = _markdown_has_sector_table(
        markdown, title_prefix=check_title_prefix, part="industry"
    )
    has_concept = _markdown_has_sector_table(
        markdown, title_prefix=check_title_prefix, part="concept"
    )
    sector_block = _render_sector_payload_markdown_block(
        payload,
        title_prefix=title_prefix,
        include_industry=not has_industry,
        include_concept=not has_concept,
    )
    if not sector_block:
        return markdown.strip()

    base = markdown.strip()
    if not base:
        return sector_block
    return f"{base}\n\n{sector_block}".strip()


def _append_missing_sector_payload_block_to_market_segment(
    markdown: str,
    payload: Dict[str, Any],
    *,
    title_prefix: str = "",
    segment_title_prefix: str = "",
) -> str:
    base = markdown.strip()
    check_title_prefix = segment_title_prefix or title_prefix
    segment_span = _find_market_markdown_segment_span(base, check_title_prefix)
    if segment_span is not None:
        start, end = segment_span
        segment = strip_invalid_saved_ranking_tables(base[start:end], payload.get("concepts"))
        base = f"{base[:start]}{segment}{base[end:]}"
        segment_span = start, start + len(segment)
    # OR-COR-e7c6a2d1：行业与概念分别判定缺失、分别补齐。
    has_industry = _markdown_has_sector_table(base, title_prefix=check_title_prefix, part="industry")
    has_concept = _markdown_has_sector_table(base, title_prefix=check_title_prefix, part="concept")
    sector_block = _render_sector_payload_markdown_block(
        payload,
        title_prefix=title_prefix,
        include_industry=not has_industry,
        include_concept=not has_concept,
    )
    if not sector_block:
        return base

    if segment_span is None:
        return _append_missing_sector_payload_block(
            base,
            payload,
            title_prefix=title_prefix,
            segment_title_prefix=check_title_prefix,
        )

    start, end = segment_span
    segment = base[start:end].strip()
    rendered_segment = f"{segment}\n\n{sector_block}".strip() if segment else sector_block
    suffix = base[end:]
    if suffix and not suffix.startswith(("\n", "\r")):
        rendered_segment = f"{rendered_segment}\n\n"
    return f"{base[:start]}{rendered_segment}{suffix}".strip()


def _render_sector_payload_markdown_block(
    payload: Dict[str, Any],
    *,
    title_prefix: str = "",
    include_industry: bool = True,
    include_concept: bool = True,
) -> str:
    sector_block = _render_sector_payload_block(
        payload,
        include_industry=include_industry,
        include_concept=include_concept,
    )
    if not sector_block:
        return ""
    language = normalize_report_language(payload.get("language"))
    title = "Sector Highlights" if language == "en" else "板块主线"
    heading = f"{title_prefix} / {title}" if title_prefix else title
    return f"### {heading}\n\n{sector_block}".strip()


def _markdown_has_sector_table(markdown: Any, *, title_prefix: str = "", part: str = "all") -> bool:
    text = str(markdown or "")
    if title_prefix:
        title = title_prefix.strip()
        prefixed_markers = (
            f"### {title} / 板块主线",
            f"### {title} / Sector Highlights",
        )
        if any(marker in text for marker in prefixed_markers):
            return True
        segment = _extract_market_markdown_segment(text, title)
        if segment is None:
            return False
        text = segment

    if part == "industry":
        return _markdown_contains_industry_sector_markers(text)
    if part == "concept":
        return _markdown_contains_concept_sector_markers(text)
    return _markdown_contains_sector_markers(text)


def _extract_market_markdown_segment(markdown: str, title: str) -> Optional[str]:
    segment_span = _find_market_markdown_segment_span(markdown, title)
    if segment_span is None:
        return None
    start, end = segment_span
    return markdown[start:end]


def _find_market_markdown_segment_span(markdown: str, title: str) -> Optional[tuple[int, int]]:
    if not title:
        return None
    heading_pattern = re.compile(rf"(?m)^(#{{1,2}})\s+{re.escape(title)}\s*$")
    match = heading_pattern.search(markdown)
    if not match:
        return None
    heading_level = len(match.group(1))
    next_heading = re.search(
        rf"(?m)^(?:#{{1,{heading_level}}}\s+|---\s*$)",
        markdown[match.end():],
    )
    end = match.end() + next_heading.start() if next_heading else len(markdown)
    return match.start(), end


_INDUSTRY_SECTOR_MARKERS = (
    "#### 领涨板块",
    "#### 领跌板块",
    "#### 行业板块领涨",
    "#### 行业板块领跌",
    "#### Leading Sectors",
    "#### Lagging Sectors",
    "#### Leading Industry Sectors",
    "#### Lagging Industry Sectors",
    "| 排名 | 板块 |",
    "| 排名 | 行业板块 |",
    "| Rank | Sector |",
)

# OR-COR-9bf864ce：两条生成路径（正文 _build_sector_block 与兜底 _render_sector_payload_block）
# 的概念标题与表头。
_CONCEPT_SECTOR_MARKERS = (
    "#### 领涨题材",
    "#### 领跌题材",
    "#### 概念板块领涨",
    "#### 概念板块领跌",
    "#### 领涨概念",
    "#### 领跌概念",
    "#### Leading Themes",
    "#### Lagging Themes",
    "#### Leading Concept Themes",
    "#### Lagging Concept Themes",
    "#### Leading Concepts",
    "#### Lagging Concepts",
    "| 排名 | 题材 |",
    "| 排名 | 概念板块 |",
    "| 排名 | 概念 |",
    "| Rank | Theme |",
    "| Rank | Concept |",
)


def _markdown_contains_industry_sector_markers(text: str) -> bool:
    return any(marker in text for marker in _INDUSTRY_SECTOR_MARKERS)


def _markdown_contains_concept_sector_markers(text: str) -> bool:
    return any(marker in text for marker in _CONCEPT_SECTOR_MARKERS)


def _markdown_contains_sector_markers(text: str) -> bool:
    return _markdown_contains_industry_sector_markers(
        text
    ) or _markdown_contains_concept_sector_markers(text)


def _render_sector_payload_block(
    payload: Dict[str, Any],
    *,
    include_industry: bool = True,
    include_concept: bool = True,
) -> str:
    sectors = payload.get("sectors")
    if not isinstance(sectors, dict):
        sectors = {}
    top = sectors.get("top") if isinstance(sectors.get("top"), list) else []
    bottom = sectors.get("bottom") if isinstance(sectors.get("bottom"), list) else []
    concept_top, concept_bottom = filter_concept_rankings(payload.get("concepts"))
    has_concepts = bool(concept_top or concept_bottom)
    if not include_industry or has_concepts:
        top, bottom = [], []
    if not include_concept:
        concept_top, concept_bottom = [], []
    if not top and not bottom and not concept_top and not concept_bottom:
        return ""

    language = normalize_report_language(payload.get("language"))
    lines = []
    if any(
        row.get("source") == BOARD_MOVERS_SAMPLE_SOURCE
        for row in concept_top + concept_bottom
    ):
        lines.append(
            "Source: Eastmoney board-movers sample, ranked by price change."
            if language == "en" else "口径：东方财富板块异动样本，按涨跌幅排序。"
        )

    def append_ranking_table(
        rows: List[Dict[str, Any]],
        heading_zh: str,
        heading_en: str,
        name_label: str,
    ) -> None:
        if not rows:
            return
        if lines:
            lines.append("")
        if language == "en":
            label = "Theme" if name_label == "题材" else "Sector"
            lines.extend([f"#### {heading_en}", f"| Rank | {label} | Change |", "|------|--------|--------|"])
        else:
            lines.extend([f"#### {heading_zh}", f"| 排名 | {name_label} | 涨跌幅 |", "|------|------|--------|"])
        for rank, item in enumerate(rows[:5], 1):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "-").strip() or "-"
            lines.append(f"| {rank} | {name} | {_format_sector_change_pct(item)} |")

    if include_industry:
        append_ranking_table(top, "领涨板块 Top 5", "Leading Sectors", "板块")
        append_ranking_table(bottom, "领跌板块 Top 5", "Lagging Sectors", "板块")
    if include_concept:
        append_ranking_table(concept_top, "领涨题材 Top 5", "Leading Themes", "题材")
        append_ranking_table(concept_bottom, "领跌题材 Top 5", "Lagging Themes", "题材")
    return "\n".join(lines).strip()


def _format_sector_change_pct(sector: Dict[str, Any]) -> str:
    raw = sector.get("change_pct", sector.get("changePct"))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return "--"
    return f"{value:+.2f}%"


def _normalize_market_review_heading(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.lstrip("#").strip().lower().split())


def _persist_market_review_history(
    *,
    review_report: str,
    markdown_report: str,
    region: str,
    config: object,
    query_id: Optional[str] = None,
    market_light_snapshots: Optional[Dict[str, Dict[str, Any]]] = None,
    market_review_payload: Optional[Dict[str, Any]] = None,
) -> int:
    """Persist market review output into the existing analysis history table."""
    try:
        from src.storage import DatabaseManager

        report_language = normalize_report_language(getattr(config, "report_language", "zh"))
        summary = _summarize_market_review(review_report, report_language)
        if report_language == "en":
            stock_name = "Market Review"
            operation_advice = "View review"
            trend_prediction = "Market review"
        elif report_language == "ko":
            stock_name = "시황 리뷰"
            operation_advice = "리뷰 보기"
            trend_prediction = "시황 리뷰"
        else:
            stock_name = "大盘复盘"
            operation_advice = "查看复盘"
            trend_prediction = "大盘复盘"

        result = AnalysisResult(
            code=MARKET_REVIEW_HISTORY_CODE,
            name=stock_name,
            sentiment_score=50,
            trend_prediction=trend_prediction,
            operation_advice=operation_advice,
            analysis_summary=summary,
            report_language=report_language,
            news_summary=review_report,
            raw_response=markdown_report,
            data_sources="market_review",
        )

        history_query_id = query_id or f"market_review_{uuid.uuid4().hex}"
        context_snapshot = {
            "report_kind": MARKET_REVIEW_REPORT_TYPE,
            "market_review_region": region,
            "report_language": report_language,
        }
        if market_light_snapshots:
            context_snapshot["market_light_snapshots"] = market_light_snapshots
        if market_review_payload:
            context_snapshot["market_review_payload"] = market_review_payload
        diagnostic_snapshot = current_diagnostic_snapshot()
        if diagnostic_snapshot is not None:
            context_snapshot["diagnostics"] = diagnostic_snapshot
        context_snapshot["analysis_context_pack_overview"] = _build_market_review_context_overview(
            region=region,
            report_language=report_language,
            diagnostic_snapshot=diagnostic_snapshot,
        )

        db = DatabaseManager.get_instance()
        saved_history_id = db.save_analysis_history(
            result=result,
            query_id=history_query_id,
            report_type=MARKET_REVIEW_REPORT_TYPE,
            news_content=review_report,
            context_snapshot=context_snapshot,
            save_snapshot=True,
        )
        valid_saved_history_id = (
            saved_history_id
            if (
                isinstance(saved_history_id, int)
                and not isinstance(saved_history_id, bool)
                and saved_history_id > 0
            )
            else None
        )
        record_history_run(
            report_saved=bool(saved_history_id),
            metadata_saved=bool(saved_history_id),
            analysis_history_id=valid_saved_history_id,
        )
        _refresh_market_review_history_diagnostics(query_id=history_query_id)
        if saved_history_id:
            logger.info("Market review history record saved: query_id=%s", history_query_id)
        else:
            logger.warning("Failed to save market review history record: query_id=%s", history_query_id)
        return saved_history_id
    except Exception as exc:
        record_history_run(
            report_saved=False,
            metadata_saved=False,
            error_message=exc,
        )
        logger.warning(
            "Exception saving market review history record, report file and notification continue: %s",
            exc,
            exc_info=True,
        )
        return 0


def _build_market_review_context_overview(
    *,
    region: str,
    report_language: str,
    diagnostic_snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Build a low-sensitivity overview block for market-review run-flow rendering."""
    warnings: list[str] = []
    counts = {
        "available": 1,
        "missing": 0,
        "not_supported": 0,
        "fallback": 0,
        "stale": 0,
        "estimated": 0,
        "partial": 0,
        "fetch_failed": 0,
    }
    metadata: Dict[str, Any] = {
        "trigger_source": "market_review",
        "scope": "market_review",
        "report_type": MARKET_REVIEW_REPORT_TYPE,
    }
    if isinstance(diagnostic_snapshot, dict):
        metadata["trigger_source"] = diagnostic_snapshot.get("trigger_source") or metadata["trigger_source"]
        metadata["scope"] = diagnostic_snapshot.get("scope") or metadata["scope"]

    label = (
        "Market review" if report_language == "en"
        else "시황 리뷰" if report_language == "ko"
        else "大盘复盘"
    )
    return {
        "pack_version": "market_review/1.0",
        "created_at": datetime.now().isoformat(),
        "subject": {
            "code": MARKET_REVIEW_HISTORY_CODE,
            "stock_name": label,
            "market": region,
        },
        "blocks": [
            {
                "key": MARKET_REVIEW_REPORT_TYPE,
                "label": label,
                "status": "available",
                "source": MARKET_REVIEW_REPORT_TYPE,
                "warnings": warnings,
                "missing_reasons": [],
            }
        ],
        "counts": counts,
        "warnings": warnings,
        "metadata": metadata,
        "data_quality": {
            "level": "good",
            "overall_score": 100,
            "available": 1,
            "total": 1,
            "missing": 0,
        },
    }


def _summarize_market_review(review_report: str, report_language: str) -> str:
    for line in (review_report or "").splitlines():
        text = line.strip().lstrip("#").strip()
        if text and not text.startswith("---") and not text.startswith(">"):
            return text[:200]
    if report_language == "en":
        return "Market review report generated."
    if report_language == "ko":
        return "시황 리뷰 리포트가 생성되었습니다."
    return "大盘复盘报告已生成。"
