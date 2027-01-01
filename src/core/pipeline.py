# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 核心分析流水线
===================================

职责：
1. 管理整个分析流程
2. 协调数据获取、存储、搜索、分析、通知等模块
3. 实现并发控制和异常处理
4. 提供股票分析的核心功能
"""

import logging
import inspect
import math
import re
import threading
import time
from pathlib import Path
import uuid
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import List, Dict, Any, Optional, Tuple, Callable, Iterator

import pandas as pd

from src.config import FUNDAMENTAL_STAGE_TIMEOUT_SECONDS_DEFAULT, get_config, Config
from src.analysis_memory_prompt import build_analysis_memory_section
from src.storage import get_db
from data_provider import DataFetcherManager
from data_provider.base import _is_etf_code, is_bse_code, normalize_stock_code
from data_provider.realtime_types import ChipDistribution, RealtimeSource, safe_float
from src.analyzer import (
    GeminiAnalyzer,
    AnalysisResult,
    fill_price_position_if_needed,
    normalize_chip_structure_availability,
    populate_decision_action_fields,
    stabilize_decision_with_structure,
    validate_sniper_price_sanity,
)
from src.notification import NotificationService, NotificationChannel
from src.schemas.decision_action import normalize_decision_action
from src.report_language import (
    get_placeholder_text,
    get_unknown_text,
    infer_decision_type_from_advice,
    localize_confidence_level,
    localize_operation_advice,
    localize_trend_prediction,
    normalize_report_language,
)
from src.search_service import SearchService
from src.analysis_context_pack_prompt import format_analysis_context_pack_prompt_section
from src.analysis_context_pack_overview import render_analysis_context_pack_overview
from src.market_phase_summary import MARKET_PHASE_SUMMARY_KEY, render_market_phase_summary
from src.daily_market_context_guardrail import apply_daily_market_context_guardrail
from src.agent.agents.base_agent import coerce_finite_float
from src.agent.final_explanation import (
    PipelineActionAdjustment,
    build_pipeline_final_explanation,
    capture_pipeline_action_adjustment,
)
from src.agent.data_evidence import (
    CapturedDataArtifact,
    activate_data_evidence_scope,
    get_current_data_evidence,
    reset_data_evidence_scope,
)
from src.agent.news_evidence import (
    CapturedNewsResponse,
    activate_news_evidence_scope,
    get_current_news_evidence,
    reset_news_evidence_scope,
)
from src.agent.stock_scope import sanitize_portfolio_context_for_llm
from src.services.stock_code_utils import resolve_daily_stock_identity
from src.services.empty_news import news_evidence_present
from src.formatters import strip_hidden_markdown_metadata
from src.phase_decision_guardrail import apply_phase_decision_guardrails
from src.services.daily_market_context import (
    DailyMarketContext,
    DailyMarketContextService,
    format_daily_market_context_prompt_section,
)
from src.services.cross_asset_context_service import get_default_cross_asset_context_service
from src.cross_asset_context_prompt import format_cross_asset_context_prompt_section
from src.schemas.cross_asset_context import CrossAssetContext
from src.services.social_sentiment_service import SocialSentimentService
from src.services.intelligence_service import IntelligenceService
from src.services.market_hotspot_service import MarketHotspotService
from src.services.analysis_context_builder import (
    AnalysisContextBuilder,
    PipelineAnalysisArtifacts,
    _has_independent_capital_flow_evidence,
    _has_stock_level_capital_flow,
    _has_timeout_error_marker,
)
from src.services.market_structure_service import MarketStructureService
from src.services.run_diagnostics import (
    activate_run_diagnostic_context,
    current_diagnostic_snapshot,
    get_current_diagnostic_context,
    record_chip_skip,
    record_history_run,
    record_llm_run,
    record_llm_run_started,
    record_notification_run,
    reset_run_diagnostic_context,
    sanitize_diagnostic_text,
)
from src.services.decision_signal_extractor import (
    extract_and_persist_from_analysis_result,
    resolve_decision_signal_action_fields,
)
from src.services.stock_list_parser import AnalysisTarget, ParseStatus, parse_analysis_target
from src.services.decision_signal_summary import summarize_decision_signal
from src.core.stock_execution_context import (
    StockCancellationToken,
    is_current_stock_cancelled as _is_current_stock_cancelled,
    set_current_stock_cancellation,
)
from src.enums import ReportType
from src.stock_analyzer import (
    StockTrendAnalyzer,
    TrendAnalysisResult,
    is_trend_result_populated,
)
from src.core.trading_calendar import (
    build_market_phase_context,
    get_effective_trading_date,
    get_market_for_stock,
    get_market_now,
    is_market_open,
)
from data_provider.us_index_mapping import is_us_stock_code
from bot.models import BotMessage


logger = logging.getLogger(__name__)

_CN_SHARES_PER_LOT = 100
_CN_DAILY_SHARE_SOURCES = frozenset({"TushareFetcher", "TencentFetcher", "YfinanceFetcher"})


def _cn_daily_volume_in_shares(bar: dict[str, Any]) -> float | None:
    """Resolve persisted daily volume units for a Tencent quote overlay."""
    volume = safe_float(bar.get("volume"))
    if volume is None or not math.isfinite(volume) or volume < 0:
        return None
    if volume == 0:
        return 0.0
    source = bar.get("data_source") or bar.get("dataSource")
    if source == "EfinanceFetcher":
        return volume * _CN_SHARES_PER_LOT
    if source in _CN_DAILY_SHARE_SOURCES:
        return volume

    # AkShare stores Eastmoney and Sina bars under the same source name.
    # Accept only the unit that makes turnover per share consistent with the bar.
    amount, low, high = (safe_float(bar.get(field)) for field in ("amount", "low", "high"))
    if (
        amount is None or not math.isfinite(amount) or amount <= 0
        or low is None or not math.isfinite(low) or low <= 0
        or high is None or not math.isfinite(high) or high < low
    ):
        return None
    price_per_raw_unit = amount / volume
    min_price, max_price = low * 0.99, high * 1.01
    fits_shares = min_price <= price_per_raw_unit <= max_price
    lot_price = price_per_raw_unit / _CN_SHARES_PER_LOT
    fits_lots = min_price <= lot_price <= max_price
    if fits_shares == fits_lots:
        return None
    return volume if fits_shares else volume * _CN_SHARES_PER_LOT


@contextmanager
def _worker_stage(code: str, stage: str) -> Iterator[None]:
    """Emit a breadcrumb before a potentially blocking call in a scheduled worker."""
    from src.services.runtime_scheduler import is_runtime_scheduler_child_process

    if not is_runtime_scheduler_child_process():
        yield
        return

    started = time.monotonic()
    logger.info("[%s] stage=%s event=start", code, stage)
    try:
        yield
    finally:
        # "end" measures elapsed time, including fallback and exception paths.
        logger.info(
            "[%s] stage=%s event=end elapsed_ms=%d",
            code, stage, int((time.monotonic() - started) * 1000),
        )


class _DaemonThreadStockExecutor:
    """Bound stock work across batches, including workers still draining."""

    _condition = threading.Condition()
    _occupied: set[Future] = set()
    _waiting: Dict["_DaemonThreadStockExecutor", None] = {}

    def __init__(self, timeout_seconds: float, max_workers: int = 1):
        self._timeout_seconds = max(0.0, float(timeout_seconds or 0.0))
        self._max_workers = max(1, int(max_workers or 1))
        self._queue = deque()
        self._active: Dict[Future, StockCancellationToken] = {}
        self._closed = False

    def submit_prefetch(self, function: Callable[[str], None]) -> Optional[Future]:
        """Skip optional prefetch when all execution slots are occupied."""
        with self._condition:
            if len(self._occupied) >= self._max_workers:
                return None
            return self.submit(function, "prefetch")

    @classmethod
    def _release_locked(cls, slot: Future) -> None:
        cls._occupied.remove(slot)
        for executor in tuple(cls._waiting):
            executor._dispatch_locked()
        cls._condition.notify_all()

    def submit(self, function: Callable[..., Any], code: str, **kwargs: Any) -> Future:
        future: Future = Future()
        with self._condition:
            if self._closed:
                raise RuntimeError("daemon stock executor has been shut down")
            self._queue.append((function, code, kwargs, future))
            self._waiting[self] = None
            self._dispatch_locked()
        return future

    def wait_for_results(self, pending: set[Future]) -> set[Future]:
        """Keep collecting running stocks while bounding any wait for a slot."""
        idle_deadline = None
        with self._condition:
            while True:
                done = {future for future in pending if future.done()}
                if done:
                    return done
                if pending.intersection(self._active):
                    idle_deadline = None
                    self._condition.wait()
                    continue
                now = time.monotonic()
                if idle_deadline is None:
                    idle_deadline = now + self._timeout_seconds
                remaining = idle_deadline - now
                if remaining <= 0:
                    logger.warning(
                        "Batch analysis timed out waiting for an idle slot; skipping %d unstarted targets",
                        len(pending),
                    )
                    for future in pending:
                        future.set_result(None)
                    return set()
                self._condition.wait(timeout=remaining)

    def _dispatch_locked(self) -> None:
        while self._queue and len(self._occupied) < self._max_workers:
            function, code, kwargs, future = self._queue.popleft()
            if future.done():
                continue
            deadline = time.monotonic() + self._timeout_seconds
            token = StockCancellationToken(deadline)
            work_done = threading.Event()
            self._active[future] = token
            self._occupied.add(future)
            try:
                threading.Thread(
                    target=self._watch,
                    args=(code, future, token, work_done),
                    name=f"stock-timeout-watch-{code}",
                    daemon=True,
                ).start()
                threading.Thread(
                    target=self._run,
                    args=(function, code, kwargs, future, token, work_done),
                    name=f"stock-analysis-{code}",
                    daemon=True,
                ).start()
            except RuntimeError:
                logger.exception("[%s] Failed to start stock analysis thread", code)
                work_done.set()
                self._active.pop(future)
                self._occupied.remove(future)
                future.set_result(None)
                self._condition.notify_all()
        if not self._queue:
            self._waiting.pop(self, None)

    def _run(self, function, code, kwargs, future, token, work_done) -> None:
        previous = set_current_stock_cancellation(token)
        result = None
        try:
            if not token.is_cancelled():
                result = function(code, **kwargs)
        except BaseException as exc:
            logger.warning("[%s] Stock analysis thread terminated abnormally (%s): %s", code, type(exc).__name__, exc)
        finally:
            set_current_stock_cancellation(previous)
            with self._condition:
                work_done.set()
                completed_in_time = not token.is_cancelled() and not future.done()
                if completed_in_time:
                    future.set_result(result)
                    self._condition.notify_all()
            # A stock that completes on time can leave abandoned calls to drain.
            # A stock that timed out keeps its slot until all its workers exit.
            token.join_workers(include_abandoned=not completed_in_time)
            with self._condition:
                if token.is_cancelled() and not future.done():
                    # Cancellation publishes the result after subprocess cleanup.
                    self._condition.wait_for(future.done)
                self._active.pop(future)
                self._release_locked(future)

    def _watch(self, code, future, token, work_done) -> None:
        work_done.wait(timeout=token.remaining_seconds())
        with self._condition:
            if future.done():
                return
            token.request_cancel()
        logger.warning(
            "[%s] Single-stock analysis timed out (%ss); "
            "marked cancelled and keeping execution slot until thread exits",
            code,
            self._timeout_seconds,
        )
        self._finish_cancellation(future, token)

    def _finish_cancellation(self, future: Future, token: StockCancellationToken) -> None:
        token.cancel()
        with self._condition:
            if not future.done():
                future.set_result(None)
            self._condition.notify_all()

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        cancellations = []
        with self._condition:
            self._closed = True
            if cancel_futures:
                cancellations = list(self._active.items())
                for _, token in cancellations:
                    token.request_cancel()
                for _, _, _, future in self._queue:
                    if not future.done():
                        future.set_result(None)
                self._queue.clear()
                self._waiting.pop(self, None)
                self._condition.notify_all()
        for future, token in cancellations:
            self._finish_cancellation(future, token)
        if wait:
            with self._condition:
                self._condition.wait_for(lambda: not self._active and not self._queue)


# ---------------------------------------------------------------------------
# Index capability matrix — the single authority for which analysis modules
# are skipped for index targets (Story 1.5). Skipping must happen before any
# composite service, snapshot persistence, or the traditional/Agent branch
# split, so the underlying provider calls are never reached.
# ---------------------------------------------------------------------------
INDEX_SKIP_MODULES = frozenset({
    "chip_distribution",
    "fundamental",
    "belong_boards",
    "capital_flow",
    "lhb",
    "corporate_events",
})


def _share_image_payload(result: Any) -> Optional[Dict[str, Any]]:
    """Return structured poster data when the result exposes the real contract."""

    to_dict = getattr(result, "to_dict", None)
    if not callable(to_dict):
        return None
    try:
        payload = to_dict()
    except Exception as exc:
        logger.debug("Failed to build structured payload for share image, falling back to Markdown: %s", exc)
        return None
    return payload if isinstance(payload, dict) and payload else None


def _supports_explicit_keyword(callable_obj: Any, keyword: str) -> bool:
    """Avoid breaking custom notifier overrides that predate an optional kwarg."""

    try:
        return keyword in inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return False


# 防御性 guard：当实例绕过 __init__（如测试中 __new__）构造时，
# double-check 初始化 _single_stock_notify_lock 仍然线程安全。
_SINGLE_STOCK_NOTIFY_LOCK_INIT_GUARD = threading.Lock()
_DAILY_MARKET_CONTEXT_SERVICE_LOCK_INIT_GUARD = threading.Lock()


def _symbol_scope_lookup_values(code: str, market: str) -> List[str]:
    """Return accepted persisted-intelligence symbol spellings for lookup."""
    raw = str(code or "").strip()
    normalized = normalize_stock_code(raw) if raw else ""
    values: List[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            values.append(text)

    def add_case_variants(value: str) -> None:
        text = str(value or "").strip()
        if not text:
            return
        add(text)
        add(text.upper())
        add(text.lower())

    add_case_variants(normalized)
    add_case_variants(raw)

    normalized_upper = normalized.upper()
    if normalized_upper.startswith("HK") and normalized_upper[2:].isdigit():
        digits = normalized_upper[2:]
        trimmed_digits = digits.lstrip("0") or digits
        add_case_variants(normalized_upper)
        add_case_variants(digits)
        add_case_variants(trimmed_digits)
        add_case_variants(f"HK{trimmed_digits}")
        add_case_variants(f"{trimmed_digits}.HK")
        add_case_variants(f"{digits}.HK")
        return values

    if (market or "").strip().lower() != "cn":
        return values
    if not (normalized.isdigit() and len(normalized) == 6):
        return values

    raw_upper = raw.upper()
    exchange = ""
    if raw_upper.startswith(("SH", "SS")) or raw_upper.endswith((".SH", ".SS")):
        exchange = "SH"
    elif raw_upper.startswith("SZ") or raw_upper.endswith(".SZ"):
        exchange = "SZ"
    elif raw_upper.startswith("BJ") or raw_upper.endswith(".BJ"):
        exchange = "BJ"
    elif is_bse_code(normalized):
        exchange = "BJ"
    elif normalized.startswith(("5", "6", "9")):
        exchange = "SH"
    else:
        exchange = "SZ"

    add_case_variants(f"{exchange}{normalized}")
    add_case_variants(f"{exchange}.{normalized}")
    add_case_variants(f"{normalized}.{exchange}")
    if exchange == "SH":
        add_case_variants(f"SS{normalized}")
        add_case_variants(f"SS.{normalized}")
        add_case_variants(f"{normalized}.SS")
    return values


class StockAnalysisPipeline:
    """
    股票分析主流程调度器
    
    职责：
    1. 管理整个分析流程
    2. 协调数据获取、存储、搜索、分析、通知等模块
    3. 实现并发控制和异常处理
    """
    
    def __init__(
        self,
        config: Optional[Config] = None,
        max_workers: Optional[int] = None,
        source_message: Optional[BotMessage] = None,
        query_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        query_source: Optional[str] = None,
        save_context_snapshot: Optional[bool] = None,
        progress_callback: Optional[Callable[[int, str], None]] = None,
        analysis_skills: Optional[List[str]] = None,
        analysis_phase: str = "auto",
        portfolio_context: Optional[Dict[str, Any]] = None,
        daily_market_context_enabled: Optional[bool] = None,
        daily_market_context_allow_generate: bool = True,
    ):
        """
        初始化调度器
        
        Args:
            config: 配置对象（可选，默认使用全局配置）
            max_workers: 最大并发线程数（可选，默认从配置读取）
        """
        self.config = config or get_config()
        self.max_workers = max_workers or self.config.max_workers
        self.source_message = source_message
        self.query_id = query_id
        self.trace_id = trace_id or query_id
        self.query_source = self._resolve_query_source(query_source)
        self.save_context_snapshot = (
            self.config.save_context_snapshot if save_context_snapshot is None else save_context_snapshot
        )
        self.progress_callback = progress_callback
        self.analysis_skills = list(analysis_skills) if analysis_skills is not None else None
        self.analysis_phase = analysis_phase or "auto"
        self.portfolio_context = dict(portfolio_context) if isinstance(portfolio_context, dict) else None
        self.daily_market_context_enabled = (
            bool(getattr(self.config, "daily_market_context_enabled", True))
            if daily_market_context_enabled is None
            else bool(daily_market_context_enabled)
        )
        self.daily_market_context_allow_generate = daily_market_context_allow_generate
        
        # 初始化各模块
        self.db = get_db()
        self.fetcher_manager = DataFetcherManager()
        # 不再单独创建 akshare_fetcher，统一使用 fetcher_manager 获取增强数据
        self.trend_analyzer = StockTrendAnalyzer()  # 技术分析器
        self.analyzer = GeminiAnalyzer(
            config=self.config,
            skills=self._resolve_effective_request_skills(),
        )
        self.notifier = NotificationService(source_message=source_message)
        self.market_structure_service = MarketStructureService(fetcher_manager=self.fetcher_manager)
        self.market_hotspot_service: Optional[MarketHotspotService] = None
        try:
            self.market_hotspot_service = MarketHotspotService(
                fetcher_manager=self.fetcher_manager,
            )
        except Exception as exc:
            logger.debug("market hotspot service init failed (fail-open): %s", exc)
        self._single_stock_notify_lock = threading.Lock()
        self._daily_market_context_service_lock = threading.Lock()
        self._concept_rankings_cache_lock = threading.Lock()
        self._concept_rankings_cache: Dict[str, Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]] = {}
        self._last_local_report_path: Optional[str] = None
        self._last_local_report_error: Optional[str] = None
        
        # 初始化搜索服务（可选，初始化失败不应阻断主分析流程）
        try:
            self.search_service = SearchService(
                bocha_keys=self.config.bocha_api_keys,
                tavily_keys=self.config.tavily_api_keys,
                anspire_keys=self.config.anspire_api_keys,
                brave_keys=self.config.brave_api_keys,
                serpapi_keys=self.config.serpapi_keys,
                minimax_keys=self.config.minimax_api_keys,
                searxng_base_urls=self.config.searxng_base_urls,
                searxng_public_instances_enabled=self.config.searxng_public_instances_enabled,
                searxng_timeout_seconds=getattr(self.config, "searxng_timeout_seconds", None),
                news_max_age_days=self.config.news_max_age_days,
                news_strategy_profile=getattr(self.config, "news_strategy_profile", "short"),
            )
        except Exception as exc:
            logger.warning("Search service initialization failed; running without search: %s", exc, exc_info=True)
            self.search_service = None
        
        logger.info(f"Pipeline initialized, max_workers: {self.max_workers}")
        logger.info("Technical analysis engine enabled (MA/trend/volume-price indicators)")
        # 打印实时行情/筹码配置状态
        if self.config.enable_realtime_quote:
            logger.info(f"Realtime quote enabled (priority: {self.config.realtime_source_priority})")
        else:
            logger.info("Realtime quote disabled; using historical closing prices")
        if self.config.enable_chip_distribution:
            logger.info("Chip distribution analysis enabled")
        else:
            logger.info("Chip distribution analysis disabled")
        if self.search_service is None:
            logger.warning("Search service disabled (initialization failed or missing dependencies)")
        elif self.search_service.is_available:
            logger.info("Search service enabled")
        else:
            logger.warning("Search service disabled (search not configured)")

        # 初始化社交舆情服务（仅美股，可选）
        try:
            self.social_sentiment_service = SocialSentimentService(
                api_key=self.config.social_sentiment_api_key,
                api_url=self.config.social_sentiment_api_url,
            )
            if self.social_sentiment_service.is_available:
                logger.info("Social sentiment service enabled (Reddit/X/Polymarket, US stocks only)")
        except Exception as exc:
            logger.warning(
                "Social sentiment service initialization failed; skipping sentiment analysis: %s",
                exc,
                exc_info=True,
            )
            self.social_sentiment_service = None

    def _emit_progress(self, progress: int, message: str) -> None:
        """Best-effort bridge from pipeline stages to task SSE progress."""
        callback = getattr(self, "progress_callback", None)
        if callback is None:
            return
        try:
            callback(progress, message)
        except Exception as exc:
            query_id = getattr(self, "query_id", None)
            logger.warning(
                "[pipeline] progress callback failed: %s (progress=%s, message=%r, query_id=%s)",
                exc,
                progress,
                message,
                query_id,
                extra={
                    "progress": progress,
                    "progress_message": message,
                    "query_id": query_id,
                },
            )

    def fetch_and_save_stock_data(
        self, 
        code: str,
        force_refresh: bool = False,
        current_time: Optional[datetime] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        获取并保存单只股票数据
        
        断点续传逻辑：
        1. 检查数据库是否已有最新可复用交易日数据
        2. 如果有且不强制刷新，则跳过网络请求
        3. 否则从数据源获取并保存
        
        Args:
            code: 股票代码
            force_refresh: 是否强制刷新（忽略本地缓存）
            current_time: 本轮运行冻结的参考时间，用于统一断点续传目标交易日判断
            analysis_target: 结构化分析目标（指数目标用于推导 market=cn 与日期语义）
            
        Returns:
            Tuple[是否成功, 错误信息]
        """
        stock_name = code
        try:
            if _is_current_stock_cancelled():
                return False, "股票分析已取消"
            # 首先获取股票名称
            stock_name = self.fetcher_manager.get_stock_name(code, allow_realtime=False)
            if _is_current_stock_cancelled():
                return False, "股票分析已取消"

            target_date = self._resolve_resume_target_date(
                code, current_time=current_time, analysis_target=analysis_target
            )
            _fetch_cfg = getattr(self, "config", None)
            enable_rt_tech = bool(
                getattr(_fetch_cfg, "enable_realtime_quote", True)
                and getattr(_fetch_cfg, "enable_realtime_technical_indicators", True)
            )
            if not enable_rt_tech:
                from src.core.trading_calendar import is_session_daily_bar_unclosed

                _fetch_mkt = self._resolve_stock_market(
                    code, analysis_target=analysis_target
                )
                _fetch_now = get_market_now(_fetch_mkt, current_time=current_time)
                if is_session_daily_bar_unclosed(_fetch_mkt, market_now=_fetch_now):
                    target_date = min(target_date, _fetch_now.date() - timedelta(days=1))

            # 断点续传检查：如果最新可复用交易日的数据已存在，则跳过
            if get_market_for_stock(code) == "au":
                # Never reuse legacy ASX bars fetched under a China/US identity.
                cached_rows = self.db.get_latest_data(code, days=60)
                if any(getattr(row, "data_source", None) != "YfinanceFetcher" for row in cached_rows):
                    force_refresh = True
            if not force_refresh and self.db.has_today_data(code, target_date):
                logger.info(
                    f"{stock_name}({code}) {target_date} data already exists, skipping fetch (resume)"
                )
                return True, None

            # 从数据源获取数据
            if _is_current_stock_cancelled():
                return False, "股票分析已取消"
            logger.info(f"{stock_name}({code}) fetching data from data sources...")
            df, source_name = self.fetcher_manager.get_daily_data(
                code,
                end_date=target_date.strftime("%Y-%m-%d"),
                days=30,
            )

            if df is None or df.empty:
                return False, "获取数据为空"

            df = self._filter_closed_daily_bars(df, target_date)
            if df is None or df.empty:
                return False, "获取数据为空"

            if _is_current_stock_cancelled():
                return False, "股票分析已取消"

            # 保存到数据库
            saved_count = self.db.save_daily_data(df, code, source_name)
            logger.info(f"{stock_name}({code}) data saved (source: {source_name}, added {saved_count} rows)")

            return True, None

        except Exception as e:
            error_msg = f"获取/保存数据失败: {str(e)}"
            logger.error(f"{stock_name}({code}) failed to fetch/save data: {e}")
            return False, error_msg
    
    def analyze_stock(
        self,
        code: str,
        report_type: ReportType,
        query_id: str,
        current_time: Optional[datetime] = None,
        analysis_target: Optional[AnalysisTarget] = None,
        *,
        portfolio_context: Optional[Dict[str, Any]] = None,
        cross_asset_cutoff_at: Optional[datetime] = None,
    ) -> Optional[AnalysisResult]:
        """
        分析单只股票（增强版：含量比、换手率、筹码分析、多维度情报）
        
        流程：
        1. 获取实时行情（量比、换手率）- 通过 DataFetcherManager 自动故障切换
        2. 获取筹码分布 - 通过 DataFetcherManager 带熔断保护
        3. 进行趋势分析（基于交易理念）
        4. 多维度情报搜索（最新消息+风险排查+业绩预期）
        5. 从数据库获取分析上下文
        6. 调用 AI 进行综合分析
        
        Args:
            query_id: 查询链路关联 id
            code: 股票代码
            report_type: 报告类型
            current_time: 本轮运行冻结的参考时间，用于统一市场阶段上下文
            analysis_target: 结构化分析目标（指数目标用于推导 market=cn 与能力矩阵）
            
        Returns:
            AnalysisResult 或 None（如果分析失败）
        """
        stock_name = code
        try:
            if _is_current_stock_cancelled():
                return None
            if not isinstance(portfolio_context, dict):
                portfolio_context = getattr(self, "portfolio_context", None)
            if not isinstance(portfolio_context, dict):
                portfolio_context = None
            is_index = (
                analysis_target is not None
                and analysis_target.asset_type == ParseStatus.INDEX
            )
            market = self._resolve_stock_market(
                code, analysis_target=analysis_target
            )
            market_phase_context = build_market_phase_context(
                market=market,
                current_time=current_time,
                trigger_source=self.query_source,
                analysis_phase=getattr(self, "analysis_phase", "auto"),
            )
            market_phase_context_dict = market_phase_context.to_dict()
            market_phase_summary = render_market_phase_summary(market_phase_context_dict)
            report_language = normalize_report_language(getattr(self.config, "report_language", "zh"))
            daily_market_target_date = self._coerce_daily_market_context_date(
                getattr(market_phase_context, "effective_daily_bar_date", None)
                or market_phase_context_dict.get("effective_daily_bar_date")
            )
            if daily_market_target_date is None:
                daily_market_target_date = get_effective_trading_date(
                    market,
                    current_time=current_time,
                )
            daily_market_context = self._load_daily_market_context(
                market,
                target_date=daily_market_target_date,
            )

            self._emit_progress(18, f"{code}：正在获取行情与筹码数据")
            # 获取股票名称（先走轻量名称路径，后续若 realtime_quote 有 name 再覆盖）
            # 指数目标使用注册表中文显示名（matched_index.display_name），避免把
            # raw alias / canonical code / 六码机器码带入搜索查询（Story 1.5 V7）。
            if is_index and analysis_target is not None:
                index_name = getattr(
                    getattr(analysis_target, "matched_index", None),
                    "display_name",
                    None,
                )
                stock_name = index_name or analysis_target.display_code or code
            else:
                with _worker_stage(code, "name"):
                    stock_name = self.fetcher_manager.get_stock_name(code, allow_realtime=False)

            if _is_current_stock_cancelled():
                return None
            # Step 1: 获取实时行情（量比、换手率等）- 使用统一入口，自动故障切换
            realtime_quote = None
            try:
                if self.config.enable_realtime_quote:
                    with _worker_stage(code, "realtime"):
                        realtime_quote = self.fetcher_manager.get_realtime_quote(code, log_final_failure=False)
                    if realtime_quote:
                        # 股票使用实时行情名称；指数保持注册表中文名为权威显示名。
                        if realtime_quote.name and not is_index:
                            stock_name = realtime_quote.name
                        # 兼容不同数据源的字段（有些数据源可能没有 volume_ratio）
                        volume_ratio = getattr(realtime_quote, 'volume_ratio', None)
                        turnover_rate = getattr(realtime_quote, 'turnover_rate', None)
                        source_name_rt = (
                            realtime_quote.source.value
                            if hasattr(realtime_quote, 'source')
                            else 'unknown'
                        )
                        logger.info(
                            f"{stock_name}({code}) realtime quote: price={realtime_quote.price}, "
                            f"volume_ratio={volume_ratio}, turnover_rate={turnover_rate}% "
                            f"(source: {source_name_rt})"
                        )
                    else:
                        logger.warning(
                            f"{stock_name}({code}) all realtime quote sources unavailable, "
                            "falling back to historical closing price"
                        )
                else:
                    logger.info(f"{stock_name}({code}) realtime quote disabled, using historical closing price")
            except Exception as e:
                logger.warning(
                    f"{stock_name}({code}) realtime quote pipeline error, "
                    f"falling back to historical closing price: {e}"
                )

            # 如果还是没有名称，使用代码作为名称
            log_stock_name = stock_name or code
            if not stock_name:
                stock_name = f'股票{code}'

            if _is_current_stock_cancelled():
                return None
            # Step 2: 获取筹码分布 - 使用统一入口，带熔断保护
            # 指数目标跳过筹码分布（INDEX_SKIP_MODULES 能力矩阵）
            chip_data = None
            chip_miss = None
            if is_index and "chip_distribution" in INDEX_SKIP_MODULES:
                record_chip_skip("pipeline", "Unsupported")
                logger.debug(f"{log_stock_name}({code}) skipping chip distribution for index target")
            else:
                try:
                    with _worker_stage(code, "chips"):
                        chip_data = self.fetcher_manager.get_chip_distribution(code)
                    if chip_data:
                        logger.info(
                            f"{log_stock_name}({code}) chip distribution: profit_ratio={chip_data.profit_ratio:.1%}, "
                            f"90%_concentration={chip_data.concentration_90:.2%}"
                        )
                    else:
                        from src.services.history_loader import get_frozen_target_date

                        chip_miss = (code, get_frozen_target_date() or date.today(), time.monotonic())
                        logger.debug(f"{log_stock_name}({code}) chip distribution fetch failed or disabled")
                except Exception as e:
                    logger.warning(f"{log_stock_name}({code}) failed to fetch chip distribution: {e}")

            # If agent mode is explicitly enabled, or specific agent skills are configured
            # AND an Agent-safe tool-calling route is available (not explicitly disabled via
            # AGENT_MODE=false and not generation-only / Hermes-only), use the Agent pipeline.
            # Otherwise stay on the standard GeminiAnalyzer path, which also injects the
            # validated skill prompt instructions without requiring tool-calling support.
            use_agent = getattr(self.config, 'agent_mode', False)
            if not use_agent:
                validated_request_skills = self._resolve_validated_request_skills(include_all=True)
                if validated_request_skills:
                    if self._can_auto_enable_agent():
                        use_agent = True
                        logger.info(
                            f"{log_stock_name}({code}) Auto-enabled agent mode due to request skills: {validated_request_skills}"
                        )
                    else:
                        logger.info(
                            f"{log_stock_name}({code}) Keeping standard generation path for request skills "
                            f"{validated_request_skills} because Agent mode is unavailable or explicitly disabled"
                        )
            if not use_agent:
                # Auto-enable agent mode when specific skills are configured (e.g., scheduled task with strategy)
                configured_skills = getattr(self.config, 'agent_skills', [])
                if configured_skills and configured_skills != ['all']:
                    if self._can_auto_enable_agent():
                        use_agent = True
                        logger.info(
                            f"{log_stock_name}({code}) Auto-enabled agent mode due to configured skills: {configured_skills}"
                        )
                    else:
                        logger.info(
                            f"{log_stock_name}({code}) Keeping standard generation path for configured skills "
                            f"{configured_skills} because Agent mode is unavailable or explicitly disabled"
                        )

            self._emit_progress(32, f"{stock_name}：正在聚合基本面与趋势数据")
            if _is_current_stock_cancelled():
                return None

            # Step 2.5: 基本面能力聚合（统一入口，异常降级）
            # - 失败时返回 partial/failed，不影响既有技术面/新闻链路
            # - 关闭开关时仍返回 not_supported 结构
            # - 指数目标跳过基本面/板块/资金流/龙虎榜/公司事件（INDEX_SKIP_MODULES）
            fundamental_context = None
            fundamental_modules = {
                "fundamental",
                "belong_boards",
                "capital_flow",
                "lhb",
                "corporate_events",
            }
            if is_index and INDEX_SKIP_MODULES.intersection(fundamental_modules):
                logger.debug(f"{log_stock_name}({code}) skipping fundamental aggregation for index target")
                fundamental_context = self.fetcher_manager.build_not_supported_fundamental_context(
                    code,
                    "index target: fundamental modules skipped",
                )
            else:
                try:
                    with _worker_stage(code, "fundamentals"):
                        fundamental_context = self.fetcher_manager.get_fundamental_context(
                            code,
                            realtime_quote=realtime_quote,
                            budget_seconds=getattr(
                                self.config,
                                'fundamental_stage_timeout_seconds',
                                FUNDAMENTAL_STAGE_TIMEOUT_SECONDS_DEFAULT,
                            ),
                        )
                except Exception as e:
                    logger.warning(f"{log_stock_name}({code}) fundamental aggregation failed: {e}")
                    fundamental_context = self.fetcher_manager.build_failed_fundamental_context(code, str(e))

            if _is_current_stock_cancelled():
                return None
            if is_index and "belong_boards" in INDEX_SKIP_MODULES:
                logger.debug(f"{log_stock_name}({code}) skipping belong boards for index target")
                if isinstance(fundamental_context, dict):
                    fundamental_context = dict(fundamental_context)
                    fundamental_context["belong_boards"] = []
            else:
                fundamental_context = self._attach_belong_boards_to_fundamental_context(
                    code,
                    fundamental_context,
                )
            market_structure_context = self._build_market_structure_context(
                code=code,
                stock_name=stock_name,
                market=market,
                fundamental_context=fundamental_context,
                trade_date=daily_market_target_date,
                market_phase_summary=market_phase_summary,
            )

            # P0: write-only snapshot, fail-open, no read dependency on this table.
            if _is_current_stock_cancelled():
                return None
            if not is_index:
                try:
                    self.db.save_fundamental_snapshot(
                        query_id=query_id,
                        code=code,
                        payload=fundamental_context,
                        source_chain=fundamental_context.get("source_chain", []),
                        coverage=fundamental_context.get("coverage", {}),
                    )
                except Exception as e:
                    logger.debug(f"{log_stock_name}({code}) failed to write fundamental snapshot: {e}")

            # Step 3: 趋势分析（基于交易理念）— 在 Agent 分支之前执行，供两条路径共用
            trend_result: Optional[TrendAnalysisResult] = None
            volume_unverified = False
            intraday_volume_context: Optional[Dict[str, Any]] = None
            try:
                from src.core.trading_calendar import (
                    get_exchange_sessions_in_range,
                    is_session_daily_bar_unclosed,
                    resolve_pattern_closed_through,
                )
                from src.services.history_loader import get_frozen_target_date
                _mkt = (
                    market
                    if market
                    else self._resolve_stock_market(
                        code, analysis_target=analysis_target, quote=realtime_quote
                    )
                )
                frozen = get_frozen_target_date()
                enable_realtime_tech = bool(
                    getattr(self.config, "enable_realtime_quote", True)
                    and getattr(self.config, "enable_realtime_technical_indicators", True)
                )
                if (
                    not enable_realtime_tech
                    and is_session_daily_bar_unclosed(_mkt, phase_context=market_phase_context_dict)
                ):
                    eff_date = self._coerce_daily_market_context_date(
                        market_phase_context_dict.get("effective_daily_bar_date")
                        if isinstance(market_phase_context_dict, dict)
                        else None
                    )
                    unclosed_sd = self._coerce_daily_market_context_date(
                        market_phase_context_dict.get("session_date")
                        if isinstance(market_phase_context_dict, dict)
                        else None
                    ) or get_market_now(_mkt).date()
                    candidate_end = frozen or eff_date or unclosed_sd
                    end_date = min(candidate_end, unclosed_sd - timedelta(days=1))
                else:
                    end_date = frozen if frozen else get_market_now(_mkt).date()
                start_date = end_date - timedelta(days=89)  # ~60 trading days for MA60
                historical_bars = self.db.get_data_range(code, start_date, end_date)
                if historical_bars:
                    from src.services.history_loader import cached_daily_frame
                    _active_sd = self._coerce_daily_market_context_date(
                        market_phase_context_dict.get("session_date")
                        if isinstance(market_phase_context_dict, dict)
                        else None
                    ) or get_market_now(_mkt).date()
                    historical_df = self._drop_stale_partial_cached_bars(
                        cached_daily_frame(historical_bars),
                        active_session_date=_active_sd,
                        allow_active_session_partial=bool(
                            enable_realtime_tech
                            and is_session_daily_bar_unclosed(_mkt, phase_context=market_phase_context_dict)
                        ),
                    )
                if historical_bars and historical_df is not None and not historical_df.empty:
                    closed_through = None
                    expected_sessions = None
                    try:
                        closed_through = resolve_pattern_closed_through(
                            market_phase_context_dict,
                            frozen_target=frozen,
                        )
                        if closed_through is not None:
                            expected_sessions = get_exchange_sessions_in_range(
                                _mkt, start_date, closed_through
                            )
                            if not expected_sessions:
                                # Fail closed when exchange session grid cannot be verified.
                                closed_through = None
                                expected_sessions = None
                    except Exception as cal_exc:
                        logger.warning(
                            "%s(%s) candlestick cutoff resolution failed: %s",
                            log_stock_name,
                            code,
                            cal_exc,
                        )
                        closed_through = None
                        expected_sessions = None
                    df = historical_df
                    # Issue #234: Augment with realtime for intraday MA calculation
                    if self.config.enable_realtime_quote and realtime_quote:
                        df = self._augment_historical_with_realtime(
                            df,
                            realtime_quote,
                            code,
                            market=market,
                            market_phase_context=market_phase_context_dict,
                        )
                    if enable_realtime_tech:
                        df = self._apply_us_intraday_volume_context(
                            df,
                            code,
                            market=_mkt,
                            market_phase_context=market_phase_context_dict,
                        )
                    volume_unverified = bool(df.attrs.get("volume_unverified"))
                    raw_intraday_ctx = df.attrs.get("intraday_volume_context")
                    if isinstance(raw_intraday_ctx, dict):
                        intraday_volume_context = dict(raw_intraday_ctx)
                    trend_result = self.trend_analyzer.analyze(
                        df,
                        code,
                        pattern_bars=historical_df,
                        closed_through=closed_through,
                        expected_sessions=expected_sessions,
                    )
                    logger.info(
                        f"{log_stock_name}({code}) trend analysis: {trend_result.trend_status.name}, "
                        f"buy_signal={trend_result.buy_signal.name}, score={trend_result.signal_score}"
                    )
            except Exception as e:
                logger.warning(f"{log_stock_name}({code}) trend analysis failed: {e}", exc_info=True)

            if use_agent:
                logger.info(f"{log_stock_name}({code}) enabling Agent mode for analysis")
                self._emit_progress(58, f"{stock_name}：正在切换 Agent 分析链路")
                return self._analyze_with_agent(
                    code,
                    report_type,
                    query_id,
                    stock_name,
                    realtime_quote,
                    chip_data,
                    fundamental_context,
                    trend_result,
                    chip_miss=chip_miss,
                    volume_unverified=volume_unverified,
                    intraday_volume_context=intraday_volume_context,
                    market_phase_context=market_phase_context_dict,
                    market_phase_summary=market_phase_summary,
                    daily_market_context=daily_market_context,
                    portfolio_context=portfolio_context,
                    market_structure_context=market_structure_context,
                    analysis_target=analysis_target,
                )

            # Step 4: 多维度情报搜索（最新消息+风险排查+业绩预期）
            news_context = None
            persisted_intelligence_context = self._load_persisted_intelligence_context(
                code=code,
                stock_name=stock_name,
                market=market or "cn",
            )
            news_result_count: Optional[int] = None
            self._emit_progress(46, f"{stock_name}：正在检索新闻与舆情")
            if self.search_service is not None and self.search_service.is_available:
                logger.info(f"{log_stock_name}({code}) starting multi-dimensional intelligence search...")

                # 检索已发起：此后即使一条都没拿到，也是「执行了但零命中」而非
                # 「未执行检索」。若停留在 None，搜索源全线失败这一最该提示的场景
                # 反而不会提示。
                news_result_count = 0

                # 使用多维度搜索（最多5次搜索）
                # 指数目标：查询 subject 仅用注册表中文名称，不把 canonical code /
                # 六码机器码带入查询（Story 1.5 V7）。
                if _is_current_stock_cancelled():
                    return None
                with _worker_stage(code, "news"):
                    intel_results = self.search_service.search_comprehensive_intel(
                        stock_code=("" if is_index else code),
                        stock_name=stock_name,
                        max_searches=5
                    )
                if _is_current_stock_cancelled():
                    return None

                # 格式化情报报告
                if intel_results:
                    news_context = self.search_service.format_intel_report(intel_results, stock_name)
                    total_results = sum(
                        len(r.results) for r in intel_results.values() if r.success
                    )
                    news_result_count = total_results
                    logger.info(f"{log_stock_name}({code}) intelligence search completed: {total_results} total results")
                    logger.debug(f"{log_stock_name}({code}) intelligence search results:\n{news_context}")

                    # 保存新闻情报到数据库（用于后续复盘与查询）
                    try:
                        query_context = self._build_query_context(query_id=query_id)
                        for dim_name, response in intel_results.items():
                            if _is_current_stock_cancelled():
                                return None
                            if response and response.success and response.results:
                                self.db.save_news_intel(
                                    code=code,
                                    name=stock_name,
                                    dimension=dim_name,
                                    query=response.query,
                                    response=response,
                                    query_context=query_context
                                )
                    except Exception as e:
                        logger.warning(f"{log_stock_name}({code}) failed to save news intelligence: {e}")
            else:
                logger.info(f"{log_stock_name}({code}) search service unavailable, skipping intelligence search")

            # Step 4.5: Social sentiment intelligence (US stocks only)
            social_evidence_context: Optional[str] = None
            if self.social_sentiment_service is not None and self.social_sentiment_service.is_available and is_us_stock_code(code):
                try:
                    if _is_current_stock_cancelled():
                        return None
                    social_context = self.social_sentiment_service.get_social_context(code)
                    if _is_current_stock_cancelled():
                        return None
                    if social_context:
                        logger.info(f"{log_stock_name}({code}) Social sentiment data retrieved")
                        social_evidence_context = social_context
                        if news_context:
                            news_context = news_context + "\n\n" + social_context
                        else:
                            news_context = social_context
                except Exception as e:
                    logger.warning(f"{log_stock_name}({code}) Social sentiment fetch failed: {e}")

            if persisted_intelligence_context:
                news_context = (
                    f"{news_context}\n\n{persisted_intelligence_context}"
                    if news_context
                    else persisted_intelligence_context
                )

            # Step 5: 获取分析上下文（技术面数据）
            self._emit_progress(58, f"{stock_name}：正在整理分析上下文")
            context = self._get_analysis_context_with_market_fallback(
                code, analysis_target=analysis_target
            )
            context = self._clamp_analysis_context_to_closed_bar(
                code, context, market_phase_context_dict
            )

            if context is None:
                logger.warning(
                    f"{log_stock_name}({code}) unable to get historical market data, "
                    "analyzing from news and realtime quote only"
                )
                _eff_missing_date = self._coerce_daily_market_context_date(
                    market_phase_context_dict.get("effective_daily_bar_date")
                    if isinstance(market_phase_context_dict, dict)
                    else None
                )
                _mkt_date = _eff_missing_date or get_market_now(
                    self._resolve_stock_market(
                        code, analysis_target=analysis_target, quote=realtime_quote
                    )
                ).date()
                context = {
                    'code': code,
                    'stock_name': stock_name,
                    'date': _mkt_date.isoformat(),
                    'data_missing': True,
                    'today': {},
                    'yesterday': {}
                }
            
            # Step 6: 增强上下文数据（添加实时行情、筹码、趋势分析结果、股票名称）
            enhanced_context = self._enhance_context(
                context, 
                realtime_quote, 
                chip_data,
                trend_result,
                stock_name,  # 传入股票名称
                fundamental_context,
                market_phase_context=market_phase_context_dict,
                portfolio_context=portfolio_context,
            )
            enhanced_context["market_phase_context"] = market_phase_context_dict
            self._attach_daily_market_context(
                enhanced_context,
                daily_market_context,
                report_language=report_language,
            )
            self._attach_cross_asset_context(
                enhanced_context,
                self._load_cross_asset_context(
                    market,
                    target_date=daily_market_target_date,
                    stock_code=code,
                    cutoff_at=cross_asset_cutoff_at
                    or self._extract_cross_asset_cutoff(
                        market_phase_context,
                        market_phase_context_dict,
                    ),
                ),
                report_language=report_language,
            )
            if portfolio_context is not None:
                enhanced_context["portfolio_context"] = dict(portfolio_context)
            if isinstance(market_structure_context, dict):
                enhanced_context["market_structure_context"] = market_structure_context
            
            # Step 7: 调用 AI 分析（传入增强的上下文和新闻）
            (
                analysis_context_pack_summary,
                analysis_context_pack_overview,
            ) = self._build_analysis_context_pack_outputs(
                self._build_legacy_analysis_artifacts(
                    code=code,
                    stock_name=stock_name,
                    market=market,
                    phase=market_phase_context_dict,
                    context=context,
                    enhanced_context=enhanced_context,
                    realtime_quote=realtime_quote,
                    trend_result=trend_result,
                    chip_data=chip_data,
                    fundamental_context=fundamental_context,
                    news_context=news_context,
                    news_result_count=news_result_count,
                    query_id=query_id,
                    portfolio_context=portfolio_context,
                    analysis_target=analysis_target,
                ),
                report_language=report_language,
                code=code,
                query_id=query_id,
            )
            llm_progress_state = {"last_progress": 64}

            def _on_llm_stream(chars_received: int) -> None:
                dynamic_progress = min(92, 64 + min(chars_received // 80, 28))
                if dynamic_progress <= llm_progress_state["last_progress"]:
                    return
                llm_progress_state["last_progress"] = dynamic_progress
                self._emit_progress(
                    dynamic_progress,
                    f"{stock_name}：LLM 正在生成分析结果（已接收 {chars_received} 字符）",
                )

            self._emit_progress(64, f"{stock_name}：正在请求 LLM 生成报告")
            if _is_current_stock_cancelled():
                return None
            llm_started_at = time.monotonic()
            try:
                record_llm_run_started(
                    model=getattr(self.config, "litellm_model", None),
                    call_type="analysis",
                )
                analysis_memory_section = build_analysis_memory_section(
                    code,
                    db=self.db,
                    report_language=report_language,
                    exclude_query_id=query_id,
                )
                with _worker_stage(code, "llm"):
                    result = self.analyzer.analyze(
                        enhanced_context,
                        news_context=news_context,
                        progress_callback=self._emit_progress,
                        stream_progress_callback=_on_llm_stream,
                        analysis_context_pack_summary=analysis_context_pack_summary,
                        analysis_memory_section=analysis_memory_section or None,
                    )
                if _is_current_stock_cancelled():
                    return None
                llm_duration_ms = int((time.monotonic() - llm_started_at) * 1000)
                if result is not None:
                    # 交给展示层区分「未配置渠道」「检索零命中」和「正常命中」。
                    # 该值此前只进了诊断快照，报告层拿不到。
                    result.news_result_count = news_result_count
                    # 三路来源逐个登记，不看拼好的 news_context 整段：
                    # format_intel_report() 零命中时仍输出占位文本，整段永远非空，
                    # 拿它判定会把「搜了但一条没拿到」误判成有证据。
                    result.news_evidence_present = news_evidence_present(
                        news_result_count,
                        social_evidence_context,
                        persisted_intelligence_context,
                    )
                record_llm_run(
                    success=bool(result and getattr(result, "success", True)),
                    model=getattr(result, "model_used", None) if result else None,
                    call_type="analysis",
                    duration_ms=llm_duration_ms,
                    error_type=(
                        None
                        if result and getattr(result, "success", True)
                        else "AnalysisResultError"
                    ),
                    error_message=(
                        getattr(result, "error_message", None)
                        if result and not getattr(result, "success", True)
                        else ("LLM returned empty result" if result is None else None)
                    ),
                )
            except Exception as exc:
                record_llm_run(
                    success=False,
                    model=getattr(self.config, "litellm_model", None),
                    call_type="analysis",
                    duration_ms=int((time.monotonic() - llm_started_at) * 1000),
                    error_type=type(exc).__name__,
                    error_message=exc,
                )
                raise

            # Step 7.5: 填充分析时的价格信息到 result
            quote_ineligible_for_session = False
            if result:
                if _is_current_stock_cancelled():
                    return None
                self._emit_progress(94, f"{stock_name}：正在校验并整理分析结果")
                result.query_id = query_id
                realtime_data = enhanced_context.get('realtime', {})
                quote_ineligible_for_session = bool(
                    realtime_data.get('is_stale_for_session')
                    or realtime_data.get('is_unverified_for_session')
                )
                if quote_ineligible_for_session:
                    from src.core.trading_calendar import is_session_daily_bar_unclosed

                    today_ctx = enhanced_context.get('today') if isinstance(enhanced_context.get('today'), dict) else {}
                    phase_unclosed = (
                        is_session_daily_bar_unclosed(market, phase_context=market_phase_context_dict)
                        if market
                        else True
                    )
                    active_sd = str(
                        (
                            (market_phase_context_dict or {}).get('session_date')
                            if phase_unclosed
                            else (
                                (market_phase_context_dict or {}).get('effective_daily_bar_date')
                                or (market_phase_context_dict or {}).get('session_date')
                            )
                        )
                        or ''
                    )[:10]
                    today_sd = str(today_ctx.get('date') or '')[:10]
                    if active_sd and today_sd == active_sd and today_ctx.get('close') is not None:
                        result.current_price = today_ctx.get('close')
                        result.change_pct = (
                            today_ctx.get('pct_chg')
                            if today_ctx.get('pct_chg') is not None
                            else enhanced_context.get('price_change_ratio')
                        )
                    else:
                        result.current_price = None
                        result.change_pct = None
                else:
                    result.current_price = realtime_data.get('price')
                    result.change_pct = realtime_data.get('change_pct')

            # Step 7.6: chip_structure fallback (Issue #589) and unavailable collapse
            if result:
                normalize_chip_structure_availability(result, chip_data)

            # Step 7.7: price_position fallback
            if result:
                self._attach_candlestick_patterns(result, trend_result)
                fill_price_position_if_needed(
                    result,
                    trend_result,
                    None if quote_ineligible_for_session else realtime_quote,
                )
                action_source_advice = getattr(result, "operation_advice", None)
                stabilize_decision_with_structure(result, trend_result, fundamental_context)
                adjustments = apply_phase_decision_guardrails(
                    result,
                    market_phase_summary=market_phase_summary,
                    analysis_context_pack_overview=analysis_context_pack_overview,
                    report_language=getattr(result, "report_language", None)
                    or getattr(self.config, "report_language", "zh"),
                )
                if adjustments:
                    logger.info("[phase_decision_guardrail] Applied adjustments for %s: %s", code, adjustments)
                market_context_adjustments = apply_daily_market_context_guardrail(
                    result,
                    daily_market_context=enhanced_context.get("daily_market_context"),
                    report_language=getattr(result, "report_language", None)
                    or getattr(self.config, "report_language", "zh"),
                )
                if market_context_adjustments:
                    logger.info(
                        "[daily_market_context_guardrail] Applied adjustments for %s: %s",
                        code,
                        market_context_adjustments,
                    )
                if isinstance(fundamental_context, dict):
                    result.fundamental_context = fundamental_context
                if isinstance(market_structure_context, dict):
                    result.market_structure_context = market_structure_context
                result.market_phase_summary = market_phase_summary
                result.analysis_context_pack_overview = analysis_context_pack_overview
                self._refresh_decision_action_for_final_result(
                    result,
                    report_type=report_type.value,
                    previous_operation_advice=action_source_advice,
                )
                sniper_context = enhanced_context
                if trend_result is not None:
                    sniper_context = {**enhanced_context, "trend_result": self._safe_to_dict(trend_result)}
                validate_sniper_price_sanity(result, sniper_context)

            if result:
                self._append_daily_data_source(result, context, analysis_target)

            # Step 8: 保存分析历史记录
            if result and result.success and _is_current_stock_cancelled():
                logger.warning(f"{log_stock_name}({code}) cancelled due to timeout, skipping analysis history save")
                return None
            if result and result.success:
                try:
                    if _is_current_stock_cancelled():
                        return None
                    self._emit_progress(97, f"{stock_name}：正在保存分析报告")
                    context_snapshot = self._build_context_snapshot(
                        enhanced_context=enhanced_context,
                        news_content=news_context,
                        news_result_count=news_result_count,
                        realtime_quote=realtime_quote,
                        chip_data=chip_data,
                        analysis_context_pack_overview=analysis_context_pack_overview,
                        market_phase_summary=market_phase_summary,
                    )
                    result.diagnostic_context_snapshot = context_snapshot
                    if _is_current_stock_cancelled():
                        return None
                    saved_history_id = self.db.save_analysis_history(
                        result=result,
                        query_id=query_id,
                        report_type=report_type.value,
                        news_content=news_context,
                        context_snapshot=context_snapshot,
                        save_snapshot=self.save_context_snapshot
                    )
                    valid_saved_history_id = (
                        isinstance(saved_history_id, int)
                        and not isinstance(saved_history_id, bool)
                        and saved_history_id > 0
                    )
                    record_history_run(
                        report_saved=bool(saved_history_id),
                        metadata_saved=bool(saved_history_id),
                        analysis_history_id=(
                            saved_history_id if valid_saved_history_id else None
                        ),
                    )
                    if valid_saved_history_id and not _is_current_stock_cancelled():
                        self._extract_decision_signal_after_history_save(
                            result=result,
                            query_id=query_id,
                            source_report_id=saved_history_id,
                            report_type=report_type.value,
                            context_snapshot=context_snapshot,
                            portfolio_context=portfolio_context,
                            analysis_target=analysis_target,
                        )
                except Exception as e:
                    record_history_run(
                        report_saved=False,
                        metadata_saved=False,
                        error_message=e,
                    )
                    logger.warning(f"{log_stock_name}({code}) failed to save analysis history: {e}")

            return result

        except Exception as e:
            logger.error(f"{log_stock_name}({code}) analysis failed: {e}")
            logger.exception(f"{log_stock_name}({code}) detailed error:")
            return None
    
    def _enhance_context(
        self,
        context: Dict[str, Any],
        realtime_quote,
        chip_data: Optional[ChipDistribution],
        trend_result: Optional[TrendAnalysisResult],
        stock_name: str = "",
        fundamental_context: Optional[Dict[str, Any]] = None,
        market_phase_context: Optional[Dict[str, Any]] = None,
        portfolio_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        增强分析上下文
        
        将实时行情、筹码分布、趋势分析结果、股票名称添加到上下文中
        
        Args:
            context: 原始上下文
            realtime_quote: 实时行情数据（UnifiedRealtimeQuote 或 None）
            chip_data: 筹码分布数据
            trend_result: 趋势分析结果
            stock_name: 股票名称
            market_phase_context: 已构建的市场阶段上下文，用于标记盘中 partial bar
            
        Returns:
            增强后的上下文
        """
        enhanced = context.copy()
        # The report can read a newer DB row than the frozen daily trend,
        # including when no live quote arrived to replace today's partial bar.
        if (isinstance(market_phase_context, dict)
                and market_phase_context.get("is_partial_bar") is True
                and self._resolve_stock_market(context.get("code", ""), quote=realtime_quote) == "us"):
            enhanced.pop("volume_change_ratio", None)
        enhanced["report_language"] = normalize_report_language(getattr(self.config, "report_language", "zh"))
        
        # 添加股票名称
        if stock_name:
            enhanced['stock_name'] = stock_name
        elif realtime_quote and getattr(realtime_quote, 'name', None):
            enhanced['stock_name'] = realtime_quote.name
        if isinstance(portfolio_context, dict):
            enhanced["portfolio_context"] = dict(portfolio_context)

        # 将运行时搜索窗口透传给 analyzer，避免与全局配置重新读取产生窗口不一致
        enhanced['news_window_days'] = getattr(self.search_service, "news_window_days", 3)
        
        # 添加实时行情（兼容不同数据源的字段差异）
        from src.core.intraday_volume import sanitize_intraday_analysis_context
        from src.core.trading_calendar import is_session_daily_bar_unclosed

        ctx_market_code = self._resolve_stock_market(
            enhanced.get('code', ''), quote=realtime_quote
        )
        ctx_market_now = get_market_now(ctx_market_code)
        ctx_phase_dict = market_phase_context if isinstance(market_phase_context, dict) else {}
        ctx_vr_basis = getattr(trend_result, 'volume_ratio_basis', 'daily_5d') if trend_result is not None else 'daily_5d'
        us_session_unclosed_ctx = ctx_market_code == 'us' and (
            ctx_vr_basis in ('intraday_rvol_5d', 'intraday_unavailable')
            or is_session_daily_bar_unclosed(
                'us',
                market_now=ctx_market_now,
                phase_context=market_phase_context,
            )
        )

        if realtime_quote:
            # 使用 getattr 安全获取字段，缺失字段返回 None 或默认值
            volume_ratio = getattr(realtime_quote, 'volume_ratio', None)
            orig_vr_desc = self._describe_volume_ratio(volume_ratio) if volume_ratio else '无数据'
            volume_ratio_desc = orig_vr_desc
            rt_target_session = str(
                ctx_phase_dict.get('session_date')
                or getattr(trend_result, 'volume_ratio_session_date', None)
                or ctx_market_now.date().isoformat()
            )[:10]
            rt_quote_date = self._extract_realtime_quote_session_date(
                realtime_quote,
                market_tz=ctx_market_now.tzinfo,
            )
            is_stale_for_session = False
            is_unverified_for_session = False
            volume_ratio_suppressed = False

            if trend_result is not None and ctx_vr_basis in ('intraday_rvol_5d', 'intraday_unavailable'):
                if rt_quote_date is not None and rt_quote_date == rt_target_session:
                    if ctx_vr_basis == 'intraday_rvol_5d' and trend_result.volume_ratio_5d is not None:
                        volume_ratio = round(float(trend_result.volume_ratio_5d), 2)
                        vr_window = getattr(trend_result, 'volume_ratio_window', None)
                        # The daily thresholds differ from those used for intraday scoring.
                        base_desc = trend_result.volume_status.value
                        volume_ratio_desc = (
                            f"盘中同期量比({vr_window})，{base_desc}"
                            if vr_window
                            else f"盘中同期量比，{base_desc}"
                        )
                    elif ctx_vr_basis == 'intraday_unavailable':
                        volume_ratio = None
                        volume_ratio_suppressed = True
                        volume_ratio_desc = '盘中量能无法判断'
                elif rt_quote_date is not None and rt_quote_date != rt_target_session:
                    is_stale_for_session = True
                    volume_ratio_desc = f"历史回退报价({rt_quote_date}，非当前交易日 {rt_target_session})，{orig_vr_desc}"
                else:
                    is_unverified_for_session = True
                    volume_ratio_desc = f"报价日期未核实（原始行情源口径），{orig_vr_desc}"
            elif us_session_unclosed_ctx:
                if rt_quote_date is not None and rt_quote_date == rt_target_session:
                    volume_ratio = None
                    volume_ratio_suppressed = True
                    volume_ratio_desc = '盘中量能无法判断'
                elif rt_quote_date is not None and rt_quote_date != rt_target_session:
                    is_stale_for_session = True
                    volume_ratio_desc = f"历史回退报价({rt_quote_date}，非当前交易日 {rt_target_session})，{orig_vr_desc}"
                else:
                    is_unverified_for_session = True
                    if volume_ratio is not None:
                        volume_ratio_desc = f"报价日期未核实（原始行情源口径），{orig_vr_desc}"
            elif ctx_market_code == 'us' and rt_quote_date is not None:
                raw_eff_us = ctx_phase_dict.get('effective_daily_bar_date')
                eff_us_sd = (
                    str(raw_eff_us)[:10]
                    if raw_eff_us is not None
                    else get_effective_trading_date('us', current_time=ctx_market_now).isoformat()
                )
                if len(eff_us_sd) == 10 and rt_quote_date < eff_us_sd:
                    is_stale_for_session = True
                    rt_target_session = eff_us_sd
                    volume_ratio_desc = f"历史回退报价({rt_quote_date}，非当前交易日 {eff_us_sd})，{orig_vr_desc}"

            quote_source = getattr(realtime_quote, 'source', None)
            quote_source_name = getattr(quote_source, 'value', quote_source)
            quote_source_name = str(quote_source_name) if quote_source_name is not None else None
            enhanced['realtime'] = {
                'name': getattr(realtime_quote, 'name', ''),
                'currency': getattr(realtime_quote, 'currency', None),
                'quote_type': getattr(realtime_quote, 'quote_type', None),
                'price': getattr(realtime_quote, 'price', None),
                'change_pct': getattr(realtime_quote, 'change_pct', None),
                'volume_ratio': volume_ratio,
                'volume_ratio_suppressed': True if volume_ratio_suppressed else None,
                'volume_ratio_session_date': rt_target_session if volume_ratio_suppressed else None,
                'target_session_date': (
                    rt_target_session
                    if (is_stale_for_session or is_unverified_for_session)
                    else None
                ),
                'volume_ratio_desc': volume_ratio_desc,
                'turnover_rate': getattr(realtime_quote, 'turnover_rate', None),
                'pe_ratio': getattr(realtime_quote, 'pe_ratio', None),
                'pb_ratio': getattr(realtime_quote, 'pb_ratio', None),
                'total_mv': getattr(realtime_quote, 'total_mv', None),
                'circ_mv': getattr(realtime_quote, 'circ_mv', None),
                'change_60d': getattr(realtime_quote, 'change_60d', None),
                'source': quote_source_name,
                'fetched_at': getattr(realtime_quote, 'fetched_at', None),
                'provider_timestamp': getattr(realtime_quote, 'provider_timestamp', None),
                'quote_date': getattr(realtime_quote, 'quote_date', None),
                'resolved_quote_date': rt_quote_date,
                'is_stale_for_session': True if is_stale_for_session else None,
                'is_unverified_for_session': True if is_unverified_for_session else None,
                'is_stale': getattr(realtime_quote, 'is_stale', None),
                'stale_seconds': getattr(realtime_quote, 'stale_seconds', None),
                'fallback_from': getattr(realtime_quote, 'fallback_from', None),
            }
            # 移除 None 值以减少上下文大小
            enhanced['realtime'] = {k: v for k, v in enhanced['realtime'].items() if v is not None}
        
        # 添加筹码分布
        if chip_data:
            current_price = getattr(realtime_quote, 'price', 0) if realtime_quote else 0
            enhanced['chip'] = {
                'date': chip_data.date,
                'source': chip_data.source,
                **(chip_data.estimate_metadata() if chip_data.source == "local_estimate_baostock" else {}),
                'profit_ratio': chip_data.profit_ratio,
                'avg_cost': chip_data.avg_cost,
                'concentration_90': chip_data.concentration_90,
                'concentration_70': chip_data.concentration_70,
                'chip_status': chip_data.get_chip_status(current_price or 0),
            }
        
        # 添加趋势分析结果
        if trend_result:
            enhanced['trend_analysis'] = {
                'trend_status': trend_result.trend_status.value,
                'ma_alignment': trend_result.ma_alignment,
                'trend_strength': trend_result.trend_strength,
                'bias_ma5': trend_result.bias_ma5,
                'bias_ma10': trend_result.bias_ma10,
                'ma60': trend_result.ma60,
                'volume_status': trend_result.volume_status.value,
                'volume_ratio_5d': trend_result.volume_ratio_5d,
                'volume_trend': trend_result.volume_trend,
                'rsi_6': trend_result.rsi_6,
                'rsi_12': trend_result.rsi_12,
                'rsi_24': trend_result.rsi_24,
                'rsi_status': trend_result.rsi_status.value,
                'buy_signal': trend_result.buy_signal.value,
                'signal_score': trend_result.signal_score,
                'signal_reasons': trend_result.signal_reasons,
                'risk_factors': trend_result.risk_factors,
            }
            if getattr(trend_result, 'volume_ratio_basis', 'daily_5d') != 'daily_5d':
                enhanced['trend_analysis']['volume_ratio_basis'] = trend_result.volume_ratio_basis
                if trend_result.volume_ratio_basis in ('intraday_rvol_5d', 'intraday_unavailable'):
                    enhanced.pop('volume_change_ratio', None)
            if getattr(trend_result, 'volume_ratio_window', None):
                enhanced['trend_analysis']['volume_ratio_window'] = trend_result.volume_ratio_window
            if getattr(trend_result, 'volume_ratio_session_date', None):
                enhanced['trend_analysis']['volume_ratio_session_date'] = trend_result.volume_ratio_session_date
            if getattr(trend_result, 'quant_factors', None):
                enhanced['trend_analysis']['quant_factors'] = trend_result.quant_factors
            from src.services.candlestick_evidence import normalize_candlestick_patterns

            normalized_patterns = normalize_candlestick_patterns(
                getattr(trend_result, 'candlestick_patterns', None)
            )
            if normalized_patterns:
                enhanced['trend_analysis']['candlestick_patterns'] = normalized_patterns

        # Issue #234：盘中分析使用实时 OHLC 与趋势 MA 覆盖 today。
        # 防护条件：trend_result.ma5 > 0 表示 MA 计算已成功且数据量充足，且实时技术指标未被关闭。
        enable_realtime_tech_ctx = bool(
            getattr(self.config, 'enable_realtime_quote', True)
            and getattr(self.config, 'enable_realtime_technical_indicators', True)
        )
        if enable_realtime_tech_ctx and realtime_quote and trend_result and trend_result.ma5 > 0:
            price = getattr(realtime_quote, 'price', None)
            if price is not None and price > 0:
                yesterday_close = None
                if enhanced.get('yesterday') and isinstance(enhanced['yesterday'], dict):
                    yesterday_close = enhanced['yesterday'].get('close')
                orig_today = enhanced.get('today') or {}
                market_code = ctx_market_code
                market_now = ctx_market_now
                market_today = market_now.date().isoformat()
                phase_ctx = ctx_phase_dict
                session_started = (
                    phase_ctx.get('is_trading_day') is True
                    and phase_ctx.get('phase') in (
                        'intraday', 'lunch_break', 'closing_auction', 'postmarket',
                    )
                )
                session_date = str(
                    getattr(trend_result, 'volume_ratio_session_date', None)
                    or phase_ctx.get('session_date')
                    or market_today
                )[:10]
                orig_today_date = str(orig_today.get('date') or '')[:10] if isinstance(orig_today, dict) else ''
                quote_session_date = self._extract_realtime_quote_session_date(
                    realtime_quote,
                    market_tz=market_now.tzinfo,
                )
                vr_basis = getattr(trend_result, 'volume_ratio_basis', 'daily_5d')
                rt_marked_ineligible = bool(
                    isinstance(enhanced.get('realtime'), dict)
                    and (
                        enhanced['realtime'].get('is_stale_for_session')
                        or enhanced['realtime'].get('is_unverified_for_session')
                    )
                )
                stale_for_existing_today = rt_marked_ineligible or (
                    (
                        vr_basis in ('intraday_rvol_5d', 'intraday_unavailable')
                        or (market_code == 'us' and us_session_unclosed_ctx)
                    )
                    and (quote_session_date is None or quote_session_date != session_date)
                )
                if not stale_for_existing_today:
                    quote_for_session = self._is_realtime_quote_for_session(
                        realtime_quote,
                        session_date=session_date if session_started else orig_today_date,
                        market_tz=market_now.tzinfo,
                    )
                    if session_started and orig_today_date and orig_today_date < session_date and quote_for_session:
                        enhanced['yesterday'] = dict(orig_today)
                        yesterday_close = orig_today.get('close')
                    raw_rt_pre_close = getattr(realtime_quote, 'pre_close', None)
                    verified_rt_pre_close = (
                        float(raw_rt_pre_close)
                        if isinstance(raw_rt_pre_close, (int, float))
                        and not isinstance(raw_rt_pre_close, bool)
                        and math.isfinite(float(raw_rt_pre_close))
                        and float(raw_rt_pre_close) > 0
                        else None
                    )
                    source = getattr(realtime_quote, 'source', None)
                    source_name = getattr(source, 'value', source)
                    source_name = str(source_name) if source_name is not None else 'unknown'
                    open_p = getattr(realtime_quote, 'open_price', None) or verified_rt_pre_close or yesterday_close or orig_today.get('open') or price
                    high_p = getattr(realtime_quote, 'high', None) or price
                    low_p = getattr(realtime_quote, 'low', None) or price
                    vol = getattr(realtime_quote, 'volume', None)
                    amt = getattr(realtime_quote, 'amount', None)
                    pct = getattr(realtime_quote, 'change_pct', None)
                    fetched_at = getattr(realtime_quote, 'fetched_at', None)
                    provider_timestamp = getattr(realtime_quote, 'provider_timestamp', None)
                    fallback_from = getattr(realtime_quote, 'fallback_from', None)
                    prior_dated_quote = (
                        session_started
                        and quote_session_date is not None
                        and quote_session_date != session_date
                    )
                    effective_today_date = quote_session_date if prior_dated_quote else market_today
                    skipped_prior_session = False
                    yest_candidate = enhanced.get('yesterday')
                    if quote_for_session and isinstance(yest_candidate, dict):
                        if yest_candidate.get('is_partial_bar') is True or yest_candidate.get('isPartialBar') is True:
                            skipped_prior_session = True
                        else:
                            yest_d_str = str(yest_candidate.get('date') or '')[:10]
                            curr_d_str = str(effective_today_date or '')[:10]
                            if len(yest_d_str) == 10 and len(curr_d_str) == 10:
                                try:
                                    from src.core.trading_calendar import (
                                        _XCALS_AVAILABLE,
                                        get_exchange_sessions_in_range,
                                    )

                                    d_prev = date.fromisoformat(yest_d_str)
                                    d_curr = date.fromisoformat(curr_d_str)
                                    if d_curr <= d_prev:
                                        skipped_prior_session = True
                                    elif _XCALS_AVAILABLE and market_code and (d_curr - d_prev).days > 1:
                                        between_sessions = get_exchange_sessions_in_range(
                                            market_code,
                                            d_prev + timedelta(days=1),
                                            d_curr - timedelta(days=1),
                                        )
                                        if between_sessions:
                                            skipped_prior_session = True
                                except Exception:
                                    pass
                    realtime_today = {
                        'close': price,
                        'open': open_p,
                        'high': high_p,
                        'low': low_p,
                        'ma5': trend_result.ma5,
                        'ma10': trend_result.ma10,
                        'ma20': trend_result.ma20,
                        'date': effective_today_date,
                        'data_source': f"realtime:{source_name}",
                        'realtime_source': source_name,
                        'is_estimated': True,
                    }
                    if verified_rt_pre_close is not None and not prior_dated_quote:
                        realtime_today['pre_close'] = verified_rt_pre_close
                    elif skipped_prior_session:
                        realtime_today['prev_close_unverified'] = True
                    estimated_fields = [
                        'close', 'open', 'high', 'low', 'ma5', 'ma10', 'ma20',
                    ]
                    if vol is not None:
                        realtime_today['volume'] = vol
                        estimated_fields.append('volume')
                    if amt is not None:
                        realtime_today['amount'] = amt
                        estimated_fields.append('amount')
                    effective_pct = pct
                    if effective_pct is None and verified_rt_pre_close is not None and not prior_dated_quote:
                        effective_pct = round((price - verified_rt_pre_close) / verified_rt_pre_close * 100, 2)
                    if effective_pct is not None:
                        realtime_today['pct_chg'] = effective_pct
                        estimated_fields.append('pct_chg')
                    realtime_today['estimated_fields'] = estimated_fields
                    if isinstance(market_phase_context, dict) and "is_partial_bar" in market_phase_context:
                        realtime_today['is_partial_bar'] = (
                            False if prior_dated_quote else market_phase_context.get("is_partial_bar")
                        )
                    if fetched_at is not None:
                        realtime_today['fetched_at'] = fetched_at
                    if provider_timestamp is not None:
                        realtime_today['provider_timestamp'] = provider_timestamp
                    if fallback_from is not None:
                        realtime_today['fallback_from'] = fallback_from
                    realtime_owned_fields = {
                        'open', 'high', 'low', 'close', 'pre_close', 'prev_close_unverified',
                        'volume', 'amount', 'pct_chg', 'pctChg',
                        'volume_ratio', 'volumeRatio',
                        'date', 'data_source', 'dataSource', 'source',
                        'realtime_source', 'realtimeSource',
                        'is_partial_bar', 'isPartialBar', 'is_estimated',
                        'isEstimated', 'estimated_fields', 'estimatedFields',
                        'fetched_at', 'fetchedAt', 'provider_timestamp',
                        'providerTimestamp', 'fallback_from', 'fallbackFrom',
                    }
                    for k, v in orig_today.items():
                        if k not in realtime_today and k not in realtime_owned_fields and v is not None:
                            realtime_today[k] = v
                    enhanced['today'] = realtime_today
                    enhanced['ma_status'] = self._compute_ma_status(
                        price, trend_result.ma5, trend_result.ma10, trend_result.ma20
                    )
                    enhanced['date'] = effective_today_date
                    ref_prev_close = (
                        verified_rt_pre_close
                        if (verified_rt_pre_close is not None and not prior_dated_quote)
                        else (None if skipped_prior_session else yesterday_close)
                    )
                    if ref_prev_close is not None:
                        try:
                            yc = float(ref_prev_close)
                            if yc > 0:
                                enhanced['price_change_ratio'] = round(
                                    (price - yc) / yc * 100, 2
                                )
                        except (TypeError, ValueError):
                            pass
                    elif effective_pct is not None:
                        enhanced['price_change_ratio'] = round(float(effective_pct), 2)
                    elif skipped_prior_session:
                        enhanced.pop('price_change_ratio', None)
                    yesterday = enhanced.get('yesterday')
                    tencent_cn = market_code == 'cn' and source_name == RealtimeSource.TENCENT.value
                    us_intraday_partial = market_code == 'us' and us_session_unclosed_ctx
                    if tencent_cn or us_intraday_partial:
                        enhanced.pop('volume_change_ratio', None)
                    if not us_intraday_partial and vol is not None and isinstance(yesterday, dict):
                        if tencent_cn:
                            quote_session = session_date if session_started else orig_today_date
                            yesterday_date = str(yesterday.get('date') or '')[:10]
                            yv = (
                                _cn_daily_volume_in_shares(yesterday)
                                if quote_for_session and yesterday_date and yesterday_date < quote_session
                                else None
                            )
                        else:
                            yv = safe_float(yesterday.get('volume'))
                        latest_volume = safe_float(vol)
                        if yv and yv > 0 and latest_volume is not None:
                            enhanced['volume_change_ratio'] = round(latest_volume / yv, 2)
        elif isinstance(enhanced.get('today'), dict):
            # Short-history (<20 bars, ma5 == 0) or non-overwriting path: propagate verified same-session
            # pre_close onto today (and guard skipped-session gaps) so price_change_ratio and snapshot match.
            short_today = dict(enhanced['today'])
            short_today_date = str(short_today.get('date') or '')[:10]
            short_session_date = str(
                ctx_phase_dict.get('session_date')
                or getattr(trend_result, 'volume_ratio_session_date', None)
                or ctx_market_now.date().isoformat()
            )[:10]
            short_yest = enhanced.get('yesterday') if isinstance(enhanced.get('yesterday'), dict) else {}
            short_skipped = False
            if short_yest:
                if short_yest.get('is_partial_bar') is True or short_yest.get('isPartialBar') is True:
                    short_skipped = True
                else:
                    yd_s = str(short_yest.get('date') or '')[:10]
                    if len(yd_s) == 10 and len(short_today_date) == 10:
                        try:
                            from src.core.trading_calendar import (
                                _XCALS_AVAILABLE,
                                get_exchange_sessions_in_range,
                            )

                            dp = date.fromisoformat(yd_s)
                            dc = date.fromisoformat(short_today_date)
                            if dc <= dp:
                                short_skipped = True
                            elif _XCALS_AVAILABLE and ctx_market_code and (dc - dp).days > 1:
                                if get_exchange_sessions_in_range(
                                    ctx_market_code,
                                    dp + timedelta(days=1),
                                    dc - timedelta(days=1),
                                ):
                                    short_skipped = True
                        except Exception:
                            pass
            short_live_price = None
            short_pre_close = None
            short_pct = None
            if enable_realtime_tech_ctx and realtime_quote and short_today_date == short_session_date:
                if self._is_realtime_quote_for_session(
                    realtime_quote,
                    session_date=short_session_date,
                    market_tz=ctx_market_now.tzinfo,
                ):
                    raw_lp = safe_float(getattr(realtime_quote, 'price', None))
                    if raw_lp is not None and raw_lp > 0:
                        short_live_price = raw_lp
                        short_today['close'] = short_live_price
                        rt_hi = safe_float(getattr(realtime_quote, 'high', None))
                        cur_hi = safe_float(short_today.get('high'))
                        hi_vals = [v for v in (short_live_price, rt_hi, cur_hi) if v is not None and v > 0]
                        if hi_vals:
                            short_today['high'] = max(hi_vals)
                        rt_lo = safe_float(getattr(realtime_quote, 'low', None))
                        cur_lo = safe_float(short_today.get('low'))
                        lo_vals = [v for v in (short_live_price, rt_lo, cur_lo) if v is not None and v > 0]
                        if lo_vals:
                            short_today['low'] = min(lo_vals)
                    raw_sp = getattr(realtime_quote, 'pre_close', None)
                    if (
                        isinstance(raw_sp, (int, float))
                        and not isinstance(raw_sp, bool)
                        and math.isfinite(float(raw_sp))
                        and float(raw_sp) > 0
                    ):
                        short_pre_close = float(raw_sp)
                    short_pct = getattr(realtime_quote, 'change_pct', None)
            if short_pre_close is not None:
                short_today['pre_close'] = short_pre_close
                t_close = short_live_price if short_live_price is not None else safe_float(short_today.get('close'))
                if t_close is not None and t_close > 0:
                    computed_ratio = round((t_close - short_pre_close) / short_pre_close * 100, 2)
                    short_today['pct_chg'] = short_pct if short_pct is not None else computed_ratio
                    enhanced['price_change_ratio'] = computed_ratio
                enhanced['today'] = short_today
            elif short_skipped and short_today.get('pre_close') is None:
                short_today['prev_close_unverified'] = True
                short_today.pop('pct_chg', None)
                if short_pct is not None:
                    short_today['pct_chg'] = short_pct
                    enhanced['price_change_ratio'] = round(float(short_pct), 2)
                else:
                    enhanced.pop('price_change_ratio', None)
                enhanced['today'] = short_today
            elif short_live_price is not None:
                yest_c = safe_float(short_yest.get('close'))
                if yest_c is not None and yest_c > 0:
                    computed_ratio = round((short_live_price - yest_c) / yest_c * 100, 2)
                    short_today['pct_chg'] = short_pct if short_pct is not None else computed_ratio
                    enhanced['price_change_ratio'] = computed_ratio
                enhanced['today'] = short_today

        if ctx_market_code == 'us' and us_session_unclosed_ctx:
            intraday_ctx_payload = None
            if trend_result is not None and ctx_vr_basis in ('intraday_rvol_5d', 'intraday_unavailable'):
                intraday_ctx_payload = {
                    'basis': ctx_vr_basis,
                    'ratio': getattr(trend_result, 'volume_ratio_5d', None),
                    'window_label': getattr(trend_result, 'volume_ratio_window', None),
                    'session_date': (
                        getattr(trend_result, 'volume_ratio_session_date', None)
                        or ctx_phase_dict.get('session_date')
                    ),
                }
            enhanced = sanitize_intraday_analysis_context(
                enhanced,
                intraday_ctx_payload,
                is_partial_bar=True,
            )

        # ETF/index flag for analyzer prompt (Fixes #274)
        if get_market_for_stock(context.get('code', '')) == 'au':
            # ASX identity comes from provider metadata, not name/ticker guesses.
            quote_type = str(getattr(realtime_quote, 'quote_type', '') or '').upper()
            enhanced['is_index_etf'] = quote_type in {'ETF', 'INDEX'}
        else:
            enhanced['is_index_etf'] = SearchService.is_index_or_etf(
                context.get('code', ''), enhanced.get('stock_name', stock_name)
            )

        # P0: append unified fundamental block; keep as additional context only
        enhanced["fundamental_context"] = (
            fundamental_context
            if isinstance(fundamental_context, dict)
            else self.fetcher_manager.build_failed_fundamental_context(
                context.get("code", ""),
                "invalid fundamental context",
            )
        )

        return enhanced

    def _attach_belong_boards_to_fundamental_context(
        self,
        code: str,
        fundamental_context: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Attach A-share board membership as a top-level supplemental field.

        Keep this as a shallow copy so cached fundamental contexts are not
        mutated in place after retrieval.
        """
        if isinstance(fundamental_context, dict):
            enriched_context = dict(fundamental_context)
        else:
            enriched_context = self.fetcher_manager.build_failed_fundamental_context(
                code,
                "invalid fundamental context",
            )

        market = enriched_context.get("market")
        if not isinstance(market, str) or not market.strip():
            market = get_market_for_stock(normalize_stock_code(code))

        existing_boards = enriched_context.get("belong_boards")
        existing_board_list = list(existing_boards) if isinstance(existing_boards, list) else None
        if existing_board_list:
            enriched_context["belong_boards"] = existing_board_list
            self._attach_concept_rankings_to_fundamental_context(code, enriched_context, market)
            return enriched_context

        boards_block = enriched_context.get("boards")
        boards_status = boards_block.get("status") if isinstance(boards_block, dict) else None
        coverage = enriched_context.get("coverage")
        boards_coverage = coverage.get("boards") if isinstance(coverage, dict) else None

        # For HK/US: the offshore adapter already populates belong_boards from
        # yfinance sector/industry. Don't overwrite it (and we have no AkShare
        # 板块 endpoint for those markets anyway). Default to [] when callers
        # pass a minimal context without the key.
        if market != "cn":
            enriched_context["belong_boards"] = existing_board_list or []
            return enriched_context

        if boards_status == "not_supported" or boards_coverage == "not_supported":
            enriched_context["belong_boards"] = existing_board_list or []
            return enriched_context

        boards: List[Dict[str, Any]] = []
        try:
            raw_boards = self.fetcher_manager.get_belong_boards(code)
            if isinstance(raw_boards, list):
                boards = raw_boards
        except Exception as e:
            logger.debug("%s attach belong_boards failed (fail-open): %s", code, e)

        enriched_context["belong_boards"] = boards or existing_board_list or []
        self._attach_concept_rankings_to_fundamental_context(code, enriched_context, market)
        return enriched_context

    def _attach_concept_rankings_to_fundamental_context(
        self,
        code: str,
        enriched_context: Dict[str, Any],
        market: str,
    ) -> None:
        """Attach concept/theme rankings for A-share related-board signals."""
        if market != "cn" or isinstance(enriched_context.get("concept_boards"), dict):
            return

        top_concepts, bottom_concepts = self._get_concept_rankings_for_market(market)

        concept_data: Dict[str, Any] = {
            "top": top_concepts,
            "bottom": bottom_concepts,
        }
        if not top_concepts and not bottom_concepts:
            # Empty lists are removed while fundamental contexts are merged.
            # Keep a non-empty internal marker so downstream consumers can
            # distinguish an attempted empty result from a missing preload.
            concept_data["fetch_attempted"] = True
        enriched_context["concept_boards"] = {
            "status": "ok" if top_concepts and bottom_concepts else "partial",
            "data": concept_data,
        }

    def _get_concept_rankings_for_market(
        self,
        market: str,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fetch market-wide concept rankings once per pipeline run."""
        if market != "cn":
            return [], []

        service = getattr(self, "market_hotspot_service", None)
        if service is None:
            try:
                service = MarketHotspotService(fetcher_manager=self.fetcher_manager)
            except Exception as exc:
                logger.debug(
                    "market hotspot service init failed in concept ranking path (fail-open): %s",
                    exc,
                )
                service = None
            else:
                self.market_hotspot_service = service

        cache = getattr(self, "_concept_rankings_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._concept_rankings_cache = cache

        lock = getattr(self, "_concept_rankings_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._concept_rankings_cache_lock = lock

        with lock:
            if market in cache:
                top_concepts, bottom_concepts = cache[market]
                return list(top_concepts), list(bottom_concepts)

            top_concepts: List[Dict[str, Any]] = []
            bottom_concepts: List[Dict[str, Any]] = []
            try:
                if service is None:
                    fetch_rankings = getattr(self.fetcher_manager, "get_concept_rankings", None)
                    if callable(fetch_rankings):
                        rankings = fetch_rankings(5)
                        if isinstance(rankings, tuple) and len(rankings) == 2:
                            raw_top, raw_bottom = rankings
                            if isinstance(raw_top, list):
                                top_concepts = list(raw_top)
                            if isinstance(raw_bottom, list):
                                bottom_concepts = list(raw_bottom)
                else:
                    top_concepts, bottom_concepts = service.get_concept_rankings(5)
            except Exception as e:
                logger.debug("attach concept_rankings failed (fail-open): %s", e)

            cache[market] = (top_concepts, bottom_concepts)
            return list(top_concepts), list(bottom_concepts)

    def _build_market_structure_context(
        self,
        *,
        code: str,
        stock_name: str,
        market: str,
        fundamental_context: Optional[Dict[str, Any]],
        trade_date: Any = None,
        market_phase_summary: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Build market structure context without blocking the main analysis."""
        service = getattr(self, "market_structure_service", None)
        if service is None:
            try:
                service = MarketStructureService(fetcher_manager=self.fetcher_manager)
                self.market_structure_service = service
            except Exception as exc:
                logger.debug("market structure service init failed (fail-open): %s", exc)
                return None
        try:
            return service.build_context(
                code=code,
                stock_name=stock_name,
                market=market,
                fundamental_context=fundamental_context,
                trade_date=trade_date,
                market_phase_summary=market_phase_summary,
            )
        except Exception as exc:
            logger.debug(
                "%s market structure context build failed (fail-open): %s",
                code,
                exc,
                exc_info=True,
            )
            return None

    def _ensure_agent_history(
        self,
        code: str,
        min_days: int = 240,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> bool:
        """Ensure at least *min_days* of K-line history is in DB for agent tools.

        Returns ``True`` when fresh history rows were fetched and persisted.
        """
        from src.services.history_loader import get_frozen_target_date

        target = get_frozen_target_date()
        if target is None:
            target = self._resolve_resume_target_date(
                code, analysis_target=analysis_target
            )
        start = target - timedelta(days=int(min_days * 1.8))
        bars = self.db.get_data_range(code, start, target)
        if bars and len(bars) >= min(min_days, 200):
            logger.debug("[%s] Agent history: %d bars in DB, sufficient", code, len(bars))
            return False
        try:
            if _is_current_stock_cancelled():
                return False
            df, source = self.fetcher_manager.get_daily_data(code, days=min_days)
            df = self._filter_closed_daily_bars(df, target)
            if not _is_current_stock_cancelled() and df is not None and not df.empty:
                self.db.save_daily_data(df, code, source)
                logger.info("[%s] Prefetched %d rows of history for agent (source: %s)", code, len(df), source)
                return True
        except Exception as e:
            logger.warning("[%s] Agent history prefetch failed: %s", code, e)
        return False

    def _filter_agent_tools_for_index(self, executor: Any) -> Any:
        """Return an executor whose tool registry excludes index-incompatible tools.

        Maps ``INDEX_SKIP_MODULES`` to the agent tool names that would otherwise
        invoke the skipped bottom-layer providers (chip distribution, fundamental
        aggregation, capital flow). The filtered registry carries the source
        category-timeout map so per-category ceilings survive the subset copy.
        """
        tool_modules = {
            "get_chip_distribution": {"chip_distribution"},
            "get_stock_info": {
                "fundamental",
                "belong_boards",
                "lhb",
                "corporate_events",
            },
            "get_capital_flow": {"capital_flow"},
        }
        index_skip_tool_names = {
            name
            for name, modules in tool_modules.items()
            if INDEX_SKIP_MODULES.intersection(modules)
        }
        registry = getattr(executor, "tool_registry", None)
        if registry is None:
            return executor
        from src.agent.tools.registry import ToolRegistry as _TR
        filtered = _TR(category_timeout_map=registry.category_timeout_map)
        for name in registry.list_names():
            if name in index_skip_tool_names:
                continue
            tool_def = registry.get(name)
            if tool_def is not None:
                filtered.register(tool_def)
        executor.tool_registry = filtered
        return executor

    def _can_auto_enable_agent(self) -> bool:
        """Return whether request/config skills may auto-enable Agent mode.

        Deployments that explicitly disabled Agent mode (``AGENT_MODE=false``)
        or only provide normal text generation without a usable Agent-safe
        tool-calling route (e.g. Hermes-only, local CLI generation-only, or
        stale removed-alias ``AGENT_LITELLM_MODEL`` setups) stay on the
        standard ``GeminiAnalyzer`` path, which still applies the validated
        skill prompt instructions.
        """
        config = self.config
        is_available_fn = getattr(config, "is_agent_available", None)
        if callable(is_available_fn) and not is_available_fn():
            return False

        agent_mode_explicit = getattr(config, "_agent_mode_explicit", False)
        if agent_mode_explicit is True and not getattr(config, "agent_mode", False):
            return False

        has_real_route_attrs = isinstance(config, Config) or isinstance(
            getattr(config, "litellm_model", None), str
        )
        if has_real_route_attrs:
            from src.agent.litellm_route_resolution import can_auto_enable_agent_for_config

            return can_auto_enable_agent_for_config(config)
        return True

    def _resolve_effective_request_skills(self) -> Optional[List[str]]:
        """Resolve validated request skills for analyzer and Agent prompt selection.

        - ``None`` stays ``None`` (defer to ``config.agent_skills``).
        - Explicit ``[]`` stays ``[]`` (explicitly clear to built-in default).
        - Non-empty lists are validated against installed skills; if every
          requested skill has been removed/uninstalled, return ``None`` so all
          analysis entrypoints consistently defer to ``config.agent_skills``
          (falling back to the built-in default only when ``AGENT_SKILLS`` is
          unset).
        """
        if self.analysis_skills is None:
            return None
        if len(self.analysis_skills) == 0:
            return []
        validated = self._resolve_validated_request_skills(include_all=True)
        return validated if validated else None

    def _resolve_validated_request_skills(self, *, include_all: bool = False) -> List[str]:
        """Return deduplicated, installed skill IDs from ``self.analysis_skills``."""
        if not self.analysis_skills:
            return []
        from src.agent.factory import normalize_requested_skill_ids

        validated = normalize_requested_skill_ids(self.config, self.analysis_skills)
        if include_all:
            return validated
        return [skill_id for skill_id in validated if skill_id != "all"]

    def _analyze_with_agent(
        self, 
        code: str, 
        report_type: ReportType, 
        query_id: str,
        stock_name: str,
        realtime_quote: Any,
        chip_data: Optional[ChipDistribution],
        fundamental_context: Optional[Dict[str, Any]] = None,
        trend_result: Optional[TrendAnalysisResult] = None,
        *,
        chip_miss: Optional[Tuple[str, date, float]] = None,
        volume_unverified: bool = False,
        intraday_volume_context: Optional[Dict[str, Any]] = None,
        market_phase_context: Optional[Dict[str, Any]] = None,
        market_phase_summary: Optional[Dict[str, Any]] = None,
        daily_market_context: Optional[DailyMarketContext] = None,
        portfolio_context: Optional[Dict[str, Any]] = None,
        market_structure_context: Optional[Dict[str, Any]] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> Optional[AnalysisResult]:
        """
        使用 Agent 模式分析单只股票。
        """
        try:
            from src.agent.factory import build_agent_executor
            from src.agent.tools.data_tools import agent_chip_scope
            from src.services.history_loader import agent_volume_scope
            if _is_current_stock_cancelled():
                return None
            report_language = normalize_report_language(getattr(self.config, "report_language", "zh"))

            is_index = (
                analysis_target is not None
                and analysis_target.asset_type == ParseStatus.INDEX
            )

            effective_request_skills = self._resolve_effective_request_skills()
            requested_skills = (
                effective_request_skills
                if effective_request_skills is not None
                else (getattr(self.config, 'agent_skills', None) or None)
            )
            # Build executor from shared factory (ToolRegistry and SkillManager prototype are cached)
            executor = build_agent_executor(self.config, requested_skills)

            # 指数目标：从 Agent 工具面剔除与 INDEX_SKIP_MODULES 对应的底层 provider
            # 工具（筹码/基本面/资金流），确保 Agent 分支同样零调用（Story 1.5 V6）。
            if is_index:
                executor = self._filter_agent_tools_for_index(executor)

            # Build initial context to avoid redundant tool calls
            initial_context = {
                "stock_code": code,
                "stock_name": stock_name,
                "report_type": report_type.value,
                "report_language": report_language,
                "fundamental_context": fundamental_context,
            }
            sanitized_portfolio_context = sanitize_portfolio_context_for_llm(portfolio_context)
            if sanitized_portfolio_context is not None:
                initial_context["portfolio_context"] = sanitized_portfolio_context
            if self.analysis_skills is not None:
                validated_specialist_skills = self._resolve_validated_request_skills(include_all=False)
                if validated_specialist_skills:
                    initial_context["skills"] = validated_specialist_skills
            if market_phase_context is not None:
                initial_context["market_phase_context"] = market_phase_context
            if isinstance(market_structure_context, dict):
                initial_context["market_structure_context"] = market_structure_context
            self._attach_daily_market_context(
                initial_context,
                daily_market_context,
                report_language=report_language,
            )
            
            if realtime_quote:
                initial_context["realtime_quote"] = self._safe_to_dict(realtime_quote)
            if chip_data:
                initial_context["chip_distribution"] = self._safe_to_dict(chip_data)
            if is_trend_result_populated(trend_result):
                initial_context["trend_result"] = self._safe_to_dict(trend_result)

            # Agent path: inject social sentiment as news_context so both
            # executor (_build_user_message) and orchestrator (ctx.set_data)
            # can consume it through the existing news_context channel
            social_evidence_context: Optional[str] = None
            if self.social_sentiment_service is not None and self.social_sentiment_service.is_available and is_us_stock_code(code):
                if _is_current_stock_cancelled():
                    return None
                try:
                    social_context = self.social_sentiment_service.get_social_context(code)
                    if social_context:
                        social_evidence_context = social_context
                        existing = initial_context.get("news_context")
                        if existing:
                            initial_context["news_context"] = existing + "\n\n" + social_context
                        else:
                            initial_context["news_context"] = social_context
                        logger.info(f"[{code}] Agent mode: social sentiment data injected into news_context")
                except Exception as e:
                    logger.warning(f"[{code}] Agent mode: social sentiment fetch failed: {e}")

            persisted_intelligence_context = self._load_persisted_intelligence_context(
                code=code,
                stock_name=stock_name,
                market=(
                    self._resolve_stock_market(
                        code, analysis_target=analysis_target, quote=realtime_quote
                    )
                    or "cn"
                ),
            )
            if persisted_intelligence_context:
                existing = initial_context.get("news_context")
                initial_context["news_context"] = (
                    f"{existing}\n\n{persisted_intelligence_context}"
                    if existing
                    else persisted_intelligence_context
                )
                logger.info(f"[{code}] Agent mode: local intelligence evidence injected into news_context")

            # Issue #1066: ensure deep history is in DB before agent tools run
            if analysis_target is None:
                history_backfilled = self._ensure_agent_history(code) is True
            else:
                history_backfilled = (
                    self._ensure_agent_history(code, analysis_target=analysis_target)
                    is True
                )

            market = self._resolve_stock_market(
                code, analysis_target=analysis_target, quote=realtime_quote
            )
            if history_backfilled:
                try:
                    from src.core.trading_calendar import (
                        get_exchange_sessions_in_range,
                        is_session_daily_bar_unclosed,
                        resolve_pattern_closed_through,
                    )
                    from src.services.history_loader import get_frozen_target_date

                    frozen = get_frozen_target_date()
                    enable_realtime_tech = bool(
                        getattr(self.config, "enable_realtime_quote", True)
                        and getattr(self.config, "enable_realtime_technical_indicators", True)
                    )
                    if (
                        not enable_realtime_tech
                        and is_session_daily_bar_unclosed(market, phase_context=market_phase_context)
                    ):
                        eff_date = self._coerce_daily_market_context_date(
                            market_phase_context.get("effective_daily_bar_date")
                            if isinstance(market_phase_context, dict)
                            else None
                        )
                        unclosed_sd = self._coerce_daily_market_context_date(
                            market_phase_context.get("session_date")
                            if isinstance(market_phase_context, dict)
                            else None
                        ) or get_market_now(market).date()
                        candidate_end = frozen or eff_date or unclosed_sd
                        end_date = min(candidate_end, unclosed_sd - timedelta(days=1))
                    else:
                        end_date = frozen if frozen else get_market_now(market).date()
                    start_date = end_date - timedelta(days=89)
                    historical_bars = self.db.get_data_range(code, start_date, end_date)
                    if historical_bars and len(historical_bars) >= 20:
                        from src.services.history_loader import cached_daily_frame
                        _agent_active_sd = self._coerce_daily_market_context_date(
                            market_phase_context.get("session_date")
                            if isinstance(market_phase_context, dict)
                            else None
                        ) or get_market_now(market).date()
                        historical_df = self._drop_stale_partial_cached_bars(
                            cached_daily_frame(historical_bars),
                            active_session_date=_agent_active_sd,
                            allow_active_session_partial=bool(
                                enable_realtime_tech
                                and is_session_daily_bar_unclosed(market, phase_context=market_phase_context)
                            ),
                        )
                    if historical_bars and len(historical_bars) >= 20 and historical_df is not None and len(historical_df) >= 20:
                        closed_through = None
                        expected_sessions = None
                        try:
                            closed_through = resolve_pattern_closed_through(
                                market_phase_context,
                                frozen_target=frozen,
                            )
                            if closed_through is not None:
                                expected_sessions = get_exchange_sessions_in_range(
                                    market, start_date, closed_through
                                )
                                if not expected_sessions:
                                    closed_through = None
                                    expected_sessions = None
                        except Exception as cal_exc:
                            logger.warning(
                                "%s post-backfill candlestick cutoff failed: %s",
                                code,
                                cal_exc,
                            )
                            closed_through = None
                            expected_sessions = None
                        if not is_trend_result_populated(trend_result):
                            df = historical_df
                            if self.config.enable_realtime_quote and realtime_quote:
                                df = self._augment_historical_with_realtime(
                                    df,
                                    realtime_quote,
                                    code,
                                    market=market,
                                    market_phase_context=market_phase_context,
                                )
                            if enable_realtime_tech:
                                df = self._apply_us_intraday_volume_context(
                                    df,
                                    code,
                                    market=market,
                                    market_phase_context=market_phase_context,
                                )
                            volume_unverified = volume_unverified or bool(df.attrs.get("volume_unverified"))
                            raw_intraday_ctx = df.attrs.get("intraday_volume_context")
                            if isinstance(raw_intraday_ctx, dict):
                                intraday_volume_context = dict(raw_intraday_ctx)
                            refreshed_trend = self.trend_analyzer.analyze(
                                df,
                                code,
                                pattern_bars=historical_df,
                                closed_through=closed_through,
                                expected_sessions=expected_sessions,
                            )
                            if is_trend_result_populated(refreshed_trend):
                                trend_result = refreshed_trend
                                initial_context["trend_result"] = self._safe_to_dict(
                                    refreshed_trend
                                )
                        else:
                            # Backfill widened historical window (e.g., 30 -> 60 bars):
                            # refresh deterministic candlestick evidence without altering score.
                            refreshed_patterns = self.trend_analyzer._detect_confirmed_patterns(
                                historical_df,
                                pattern_bars=historical_df,
                                closed_through=closed_through,
                                expected_sessions=expected_sessions,
                            )
                            trend_result.candlestick_patterns = refreshed_patterns
                            initial_context["trend_result"] = self._safe_to_dict(trend_result)
                except Exception as e:
                    logger.warning(
                        "%s post-backfill trend analysis failed: %s",
                        code,
                        e,
                        exc_info=True,
                    )

            from src.core.trading_calendar import is_session_daily_bar_unclosed

            agent_us_unclosed = bool(
                market == "us"
                and is_session_daily_bar_unclosed("us", phase_context=market_phase_context)
            )
            if isinstance(initial_context.get("realtime_quote"), dict) and (
                intraday_volume_context is not None or market == "us"
            ):
                from src.core.intraday_volume import (
                    _US_TZ,
                    aligned_quote_fields,
                    extract_quote_session_date,
                    isolate_ineligible_us_quote_dict,
                    parse_iso_datetime,
                )

                rt_dict = dict(initial_context["realtime_quote"])
                target_sd = str(
                    (market_phase_context or {}).get("session_date")
                    or (intraday_volume_context or {}).get("session_date")
                    or get_market_now("us").date().isoformat()
                )[:10]
                rt_q_date = extract_quote_session_date(rt_dict, market_tz=_US_TZ)
                if intraday_volume_context is not None:
                    aligned_rt = aligned_quote_fields(intraday_volume_context, quote=rt_dict)
                    if aligned_rt:
                        rt_dict.update(aligned_rt)
                        if aligned_rt.get("volume_ratio") is None:
                            rt_dict["volume_ratio_suppressed"] = True
                    elif rt_q_date is not None and rt_q_date != target_sd:
                        rt_dict = isolate_ineligible_us_quote_dict(
                            rt_dict,
                            target_session_date=target_sd,
                            resolved_quote_date=rt_q_date,
                            is_stale_for_session=True,
                            is_unverified_for_session=False,
                        )
                    elif rt_q_date is None:
                        rt_dict = isolate_ineligible_us_quote_dict(
                            rt_dict,
                            target_session_date=target_sd,
                            resolved_quote_date=None,
                            is_stale_for_session=False,
                            is_unverified_for_session=True,
                        )
                elif agent_us_unclosed:
                    if rt_q_date is not None and rt_q_date == target_sd:
                        rt_dict["volume_ratio"] = None
                        rt_dict["volume_ratio_basis"] = "intraday_unavailable"
                        rt_dict["volume_ratio_session_date"] = target_sd
                        rt_dict["volume_ratio_suppressed"] = True
                    elif rt_q_date is not None and rt_q_date != target_sd:
                        rt_dict = isolate_ineligible_us_quote_dict(
                            rt_dict,
                            target_session_date=target_sd,
                            resolved_quote_date=rt_q_date,
                            is_stale_for_session=True,
                            is_unverified_for_session=False,
                        )
                    else:
                        rt_dict = isolate_ineligible_us_quote_dict(
                            rt_dict,
                            target_session_date=target_sd,
                            resolved_quote_date=None,
                            is_stale_for_session=False,
                            is_unverified_for_session=True,
                        )
                elif market == "us":
                    raw_eff_sd = (
                        market_phase_context.get("effective_daily_bar_date")
                        if isinstance(market_phase_context, dict)
                        else None
                    )
                    eff_sd = (
                        extract_quote_session_date({"session_date": raw_eff_sd}, market_tz=_US_TZ)
                        if raw_eff_sd is not None
                        else None
                    )
                    if not eff_sd:
                        phase_local_dt = (
                            parse_iso_datetime(market_phase_context.get("market_local_time"))
                            if isinstance(market_phase_context, dict)
                            else None
                        )
                        eff_sd = get_effective_trading_date(
                            "us",
                            current_time=phase_local_dt or get_market_now("us"),
                        ).isoformat()
                    if rt_q_date is not None and rt_q_date < eff_sd:
                        rt_dict = isolate_ineligible_us_quote_dict(
                            rt_dict,
                            target_session_date=eff_sd,
                            resolved_quote_date=rt_q_date,
                            is_stale_for_session=True,
                            is_unverified_for_session=False,
                        )
                initial_context["realtime_quote"] = rt_dict

            analysis_context = self._load_agent_analysis_context(
                code, stock_name, analysis_target=analysis_target
            )
            analysis_context = self._clamp_analysis_context_to_closed_bar(
                code, analysis_context, market_phase_context
            )

            if (
                isinstance(analysis_context, dict)
                and analysis_context
                and not analysis_context.get("data_missing")
                and (intraday_volume_context is not None or agent_us_unclosed)
            ):
                from src.core.intraday_volume import sanitize_intraday_analysis_context

                analysis_context = sanitize_intraday_analysis_context(
                    analysis_context,
                    intraday_volume_context,
                    is_partial_bar=True,
                )
            if not isinstance(analysis_context, dict) or not analysis_context:
                analysis_context = {
                    "code": code,
                    "stock_name": stock_name,
                    "data_missing": True,
                    "today": {},
                    "yesterday": {},
                }
            (
                analysis_context_pack_summary,
                analysis_context_pack_overview,
            ) = self._build_analysis_context_pack_outputs(
                self._build_agent_analysis_artifacts(
                    code=code,
                    stock_name=stock_name,
                    market=market,
                    phase=market_phase_context,
                    initial_context=initial_context,
                    fundamental_context=fundamental_context,
                    query_id=query_id,
                    base_context=analysis_context,
                    portfolio_context=portfolio_context,
                    analysis_target=analysis_target,
                ),
                report_language=report_language,
                code=code,
                query_id=query_id,
            )
            if analysis_context_pack_summary:
                initial_context["analysis_context_pack_summary"] = analysis_context_pack_summary
            analysis_memory_section = build_analysis_memory_section(
                code,
                db=self.db,
                report_language=report_language,
                exclude_query_id=query_id,
                include_backtest_outcomes=bool(getattr(self.config, "agent_memory_enabled", False)),
            )
            if analysis_memory_section:
                initial_context["analysis_memory_section"] = analysis_memory_section

            # 运行 Agent
            if report_language in ("en", "ko"):
                message = f"Analyze stock {code} ({stock_name}) and return the full decision dashboard JSON."
            else:
                message = f"请分析股票 {code} ({stock_name})，并生成决策仪表盘报告。"
            llm_started_at = time.monotonic()
            # Agent 自己调用搜索工具取证，所以披露计数只能来自这些工具的真实返回；
            # 分析结束后补打的 search_stock_news() 与 Agent 消费的证据无关。
            # 累加器对象在这里持有引用，reset 之后仍可安全读取。
            news_evidence_token = activate_news_evidence_scope(
                matches=lambda item: self._captured_news_matches_subject(
                    item, code=code, analysis_target=analysis_target,
                ),
                window_days=getattr(self.config, "get_effective_news_window_days", lambda: 3)(),
            )
            news_evidence = get_current_news_evidence()
            data_evidence_token = activate_data_evidence_scope()
            data_evidence = get_current_data_evidence()
            try:
                if _is_current_stock_cancelled():
                    return None
                record_llm_run_started(
                    model=getattr(self.config, "agent_litellm_model", None),
                    call_type="agent_analysis",
                )
                with _worker_stage(code, "agent"), agent_volume_scope(
                    code,
                    unverified=volume_unverified,
                    intraday_volume_context=intraday_volume_context,
                ), agent_chip_scope(chip_data, miss=chip_miss):
                    agent_result = executor.run(message, context=initial_context)
            except Exception as exc:
                record_llm_run(
                    success=False,
                    model=getattr(self.config, "agent_litellm_model", None),
                    call_type="agent_analysis",
                    duration_ms=int((time.monotonic() - llm_started_at) * 1000),
                    error_type=type(exc).__name__,
                    error_message=exc,
                )
                raise
            finally:
                reset_data_evidence_scope(data_evidence_token)
                reset_news_evidence_scope(news_evidence_token)

            # 转换为 AnalysisResult
            if _is_current_stock_cancelled():
                return None
            result = self._agent_result_to_analysis_result(
                agent_result,
                code,
                stock_name,
                report_type,
                query_id,
                trend_result=trend_result,
            )
            if result is not None:
                self._attach_candlestick_patterns(result, trend_result)

            # 三态计数取自 Agent 实际消费的搜索工具结果：渠道不可用为 None（未执行
            # 检索），渠道可用则从 0 起步、拿到多少算多少。
            news_search_limitation = None
            if result is not None and news_evidence is not None:
                result.news_result_count = news_evidence.resolve(
                    search_available=bool(
                        self.search_service is not None
                        and self.search_service.is_available
                    ),
                )
                # 与普通路径同样按来源逐个登记：Agent 运行期自己搜到的条数、注入的
                # 社交情绪、注入的本地资讯池。这条路径不经过 format_intel_report()，
                # 但仍不传拼好的整段，避免以后有人往里加会造占位文本的来源。
                result.agent_news_status = None
                if result.news_result_count is not None:
                    result.agent_news_status = news_evidence.analysis_status(
                        getattr(agent_result, "tool_calls_log", None) or []
                    )
                result.news_evidence_present = news_evidence_present(
                    result.agent_news_status in ("tool_results", "opinion_in_prompt", "summaries_in_prompt"),
                    social_evidence_context,
                    persisted_intelligence_context,
                )
                if result.news_result_count == 0 and not result.news_evidence_present:
                    news_search_limitation = news_evidence.empty_search_limitation(
                        getattr(agent_result, "tool_calls_log", None) or []
                    )
            record_llm_run(
                success=bool(result and getattr(result, "success", True)),
                model=getattr(result, "model_used", None) if result else getattr(agent_result, "model", None),
                call_type="agent_analysis",
                duration_ms=int((time.monotonic() - llm_started_at) * 1000),
                error_type=(
                    None
                    if result and getattr(result, "success", True)
                    else "AgentResultError"
                ),
                error_message=(
                    getattr(result, "error_message", None)
                    if result and not getattr(result, "success", True)
                    else ("Agent returned empty result" if result is None else None)
                ),
            )
            if result:
                result.query_id = query_id
            # Agent weak integrity: placeholder fill only, no LLM retry
            if result and getattr(self.config, "report_integrity_enabled", False):
                from src.analyzer import check_content_integrity, apply_placeholder_fill

                pass_integrity, missing = check_content_integrity(
                    result,
                    require_phase_decision=isinstance(market_phase_summary, dict),
                )
                if not pass_integrity:
                    apply_placeholder_fill(result, missing)
                    logger.info(
                        "[LLM Integrity] integrity_mode=agent_weak missing required fields %s, "
                        "filled with placeholders",
                        missing,
                    )
            # chip_structure fallback (Issue #589), before save_analysis_history
            if result and chip_data is not None:
                normalize_chip_structure_availability(result, chip_data)

            # price_position fallback (same as non-agent path Step 7.7)
            display_analysis_context_pack_overview = analysis_context_pack_overview
            if result:
                pipeline_adjustments: list[PipelineActionAdjustment] = []
                runtime_facts = getattr(agent_result, "runtime_facts", None)
                pipeline_start_signal = getattr(result, "decision_type", "hold")
                risk_application = (
                    getattr(runtime_facts, "risk_override_application", None)
                    if runtime_facts is not None
                    else None
                )
                if risk_application is not None:
                    pipeline_start_signal = risk_application.post_risk_signal.value
                initial_action_advice = getattr(result, "operation_advice", None)
                self._refresh_decision_action_for_final_result(
                    result,
                    report_type=report_type.value,
                    previous_operation_advice=initial_action_advice,
                )
                pipeline_start_action = normalize_decision_action(
                    getattr(result, "action", None)
                )
                action_chain_valid = pipeline_start_action is not None
                realtime_data = initial_context.get("realtime_quote", {})
                agent_quote_ineligible = bool(
                    isinstance(realtime_data, dict)
                    and (
                        realtime_data.get("is_stale_for_session")
                        or realtime_data.get("is_unverified_for_session")
                    )
                )
                fill_price_position_if_needed(
                    result,
                    trend_result,
                    None if agent_quote_ineligible else realtime_quote,
                )
                if isinstance(realtime_data, dict):
                    if agent_quote_ineligible:
                        partial_bar = (
                            intraday_volume_context.get("partial_bar")
                            if isinstance(intraday_volume_context, dict)
                            else None
                        )
                        if isinstance(partial_bar, dict) and partial_bar.get("close") is not None:
                            result.current_price = partial_bar.get("close")
                            result.change_pct = partial_bar.get("pct_chg")
                        else:
                            result.current_price = None
                            result.change_pct = None
                    else:
                        result.current_price = realtime_data.get("price")
                        result.change_pct = realtime_data.get("change_pct")
                action_before_guardrail = getattr(result, "action", None)
                advice_before_guardrail = getattr(result, "operation_advice", None)
                stabilize_decision_with_structure(result, trend_result, fundamental_context)
                self._refresh_decision_action_for_final_result(
                    result,
                    report_type=report_type.value,
                    previous_operation_advice=advice_before_guardrail,
                )
                action_after_guardrail = normalize_decision_action(
                    getattr(result, "action", None)
                )
                if action_chain_valid and action_after_guardrail is not None:
                    capture_pipeline_action_adjustment(
                        pipeline_adjustments,
                        source="structure_and_fundamentals",
                        before=action_before_guardrail,
                        after=action_after_guardrail,
                    )
                else:
                    action_chain_valid = False
                action_before_guardrail = getattr(result, "action", None)
                advice_before_guardrail = getattr(result, "operation_advice", None)
                adjustments = apply_phase_decision_guardrails(
                    result,
                    market_phase_summary=market_phase_summary,
                    analysis_context_pack_overview=analysis_context_pack_overview,
                    news_search_limitations=[news_search_limitation] if news_search_limitation else [],
                    report_language=getattr(result, "report_language", None)
                    or getattr(self.config, "report_language", "zh"),
                )
                if adjustments:
                    logger.info("[phase_decision_guardrail] Applied agent adjustments for %s: %s", code, adjustments)
                self._refresh_decision_action_for_final_result(
                    result,
                    report_type=report_type.value,
                    previous_operation_advice=advice_before_guardrail,
                )
                action_after_guardrail = normalize_decision_action(
                    getattr(result, "action", None)
                )
                if action_chain_valid and action_after_guardrail is not None:
                    capture_pipeline_action_adjustment(
                        pipeline_adjustments,
                        source="market_phase",
                        before=action_before_guardrail,
                        after=action_after_guardrail,
                    )
                else:
                    action_chain_valid = False
                action_before_guardrail = getattr(result, "action", None)
                advice_before_guardrail = getattr(result, "operation_advice", None)
                market_context_adjustments = apply_daily_market_context_guardrail(
                    result,
                    daily_market_context=initial_context.get("daily_market_context"),
                    report_language=getattr(result, "report_language", None)
                    or getattr(self.config, "report_language", "zh"),
                )
                if market_context_adjustments:
                    logger.info(
                        "[daily_market_context_guardrail] Applied agent adjustments for %s: %s",
                        code,
                        market_context_adjustments,
                    )
                self._refresh_decision_action_for_final_result(
                    result,
                    report_type=report_type.value,
                    previous_operation_advice=advice_before_guardrail,
                )
                action_after_guardrail = normalize_decision_action(
                    getattr(result, "action", None)
                )
                if action_chain_valid and action_after_guardrail is not None:
                    capture_pipeline_action_adjustment(
                        pipeline_adjustments,
                        source="daily_market_context",
                        before=action_before_guardrail,
                        after=action_after_guardrail,
                    )
                else:
                    action_chain_valid = False
                display_analysis_context_pack_overview = self._build_post_agent_overview_overlay(
                    base_overview=analysis_context_pack_overview,
                    captured_artifacts=data_evidence.captured_artifacts if data_evidence is not None else [],
                    code=code,
                    stock_name=stock_name,
                    market=market,
                    phase=market_phase_context,
                    initial_context=initial_context,
                    analysis_context=analysis_context,
                    fundamental_context=fundamental_context,
                    portfolio_context=portfolio_context,
                    analysis_target=analysis_target,
                    report_language=report_language,
                    query_id=query_id,
                )
                if isinstance(fundamental_context, dict):
                    result.fundamental_context = fundamental_context
                if isinstance(market_structure_context, dict):
                    result.market_structure_context = market_structure_context
                result.market_phase_summary = market_phase_summary
                result.analysis_context_pack_overview = display_analysis_context_pack_overview
                final_action = normalize_decision_action(getattr(result, "action", None))
                if isinstance(result.dashboard, dict):
                    result.dashboard.pop("agent_disagreement_explanation", None)
                if (
                    runtime_facts is not None
                    and action_chain_valid
                    and pipeline_start_action is not None
                    and final_action is not None
                ):
                    if not isinstance(result.dashboard, dict):
                        result.dashboard = {}
                    result.dashboard["agent_disagreement_explanation"] = (
                        build_pipeline_final_explanation(
                            runtime_facts=runtime_facts,
                            pipeline_start_signal=pipeline_start_signal,
                            pipeline_start_action=pipeline_start_action,
                            final_action=final_action,
                            pipeline_adjustments=pipeline_adjustments,
                            data_quality=(
                                analysis_context_pack_overview.get("data_quality")
                                if isinstance(analysis_context_pack_overview, dict)
                                else None
                            ),
                        )
                    )
                validate_sniper_price_sanity(result, initial_context)

            if result:
                self._append_daily_data_source(
                    result,
                    analysis_context,
                    analysis_target,
                )

            resolved_stock_name = result.name if result and result.name else stock_name

            # 保存新闻情报到数据库（仅复用与当前分析标的匹配的 Agent 捕获响应，避免跨标的污染或重复检索）
            captured_news_responses = (
                news_evidence.captured_responses if news_evidence is not None else []
            )
            matching_news_responses = [
                captured
                for captured in captured_news_responses
                if self._captured_news_matches_subject(
                    captured,
                    code=code,
                    analysis_target=analysis_target,
                )
            ]
            reused_items = 0
            if matching_news_responses:
                try:
                    if _is_current_stock_cancelled():
                        return None
                    query_context = self._build_query_context(query_id=query_id)
                    for captured in matching_news_responses:
                        if _is_current_stock_cancelled():
                            return None
                        captured_response = captured.response
                        if (
                            captured_response
                            and getattr(captured_response, "success", False)
                            and getattr(captured_response, "results", None)
                        ):
                            self.db.save_news_intel(
                                code=code,
                                name=resolved_stock_name,
                                dimension=captured.dimension,
                                query=getattr(captured_response, "query", "") or "",
                                response=captured_response,
                                query_context=query_context,
                            )
                            reused_items += len(captured_response.results)
                    if reused_items:
                        logger.info(
                            "[%s] Agent mode: reused %d captured news intelligence items without duplicate search",
                            code,
                            reused_items,
                        )
                except Exception as e:
                    logger.warning(f"[{code}] Agent mode failed to persist captured news intelligence: {e}")
            elif (
                self.search_service is not None
                and self.search_service.is_available
            ):
                try:
                    if _is_current_stock_cancelled():
                        return None
                    with _worker_stage(code, "agent_news"):
                        news_response = self.search_service.search_stock_news(
                            stock_code=("" if is_index else code),
                            stock_name=resolved_stock_name,
                            max_results=5
                        )
                    if _is_current_stock_cancelled():
                        return None
                    # 这次补查只为持久化新闻情报（Fixes #396），刻意不写
                    # result.news_result_count：它发生在分析结束之后，与 Agent 实际
                    # 消费的证据无关，用它做披露判定会两个方向都失真。真正的计数在
                    # executor.run() 的证据作用域里收集（见上文）。
                    if (
                        news_response.success
                        and news_response.results
                        and not _is_current_stock_cancelled()
                    ):
                        query_context = self._build_query_context(query_id=query_id)
                        if _is_current_stock_cancelled():
                            return None
                        self.db.save_news_intel(
                            code=code,
                            name=resolved_stock_name,
                            dimension="latest_news",
                            query=news_response.query,
                            response=news_response,
                            query_context=query_context
                        )
                        logger.info(f"[{code}] Agent mode: saved {len(news_response.results)} news intelligence items")
                except Exception as e:
                    logger.warning(f"[{code}] Agent mode failed to save news intelligence: {e}")

            # 保存分析历史记录
            if result and result.success and _is_current_stock_cancelled():
                logger.warning(f"[{code}] Agent mode cancelled due to timeout, skipping analysis history save")
                return None
            if result and result.success:
                try:
                    if _is_current_stock_cancelled():
                        return None
                    agent_context_snapshot = self._build_context_snapshot(
                        enhanced_context={
                            **self._without_runtime_prompt_context(initial_context),
                            "stock_name": resolved_stock_name,
                        },
                        news_content=initial_context.get("news_context"),
                        realtime_quote=realtime_quote,
                        chip_data=chip_data,
                        analysis_context_pack_overview=display_analysis_context_pack_overview,
                        market_phase_summary=market_phase_summary,
                    )
                    result.diagnostic_context_snapshot = agent_context_snapshot
                    agent_context_snapshot["stock_name"] = resolved_stock_name
                    if _is_current_stock_cancelled():
                        return None
                    saved_history_id = self.db.save_analysis_history(
                        result=result,
                        query_id=query_id,
                        report_type=report_type.value,
                        news_content=None,
                        context_snapshot=agent_context_snapshot,
                        save_snapshot=self.save_context_snapshot,
                    )
                    valid_saved_history_id = (
                        isinstance(saved_history_id, int)
                        and not isinstance(saved_history_id, bool)
                        and saved_history_id > 0
                    )
                    record_history_run(
                        report_saved=bool(saved_history_id),
                        metadata_saved=bool(saved_history_id),
                        analysis_history_id=(
                            saved_history_id if valid_saved_history_id else None
                        ),
                    )
                    if valid_saved_history_id and not _is_current_stock_cancelled():
                        self._persist_skill_opinion_samples_after_history_save(
                            runtime_facts=getattr(agent_result, "runtime_facts", None),
                            analysis_history_id=saved_history_id,
                            stock_code=code,
                            analysis_context_pack_overview=analysis_context_pack_overview,
                        )
                        if _is_current_stock_cancelled():
                            return None
                        self._extract_decision_signal_after_history_save(
                            result=result,
                            query_id=query_id,
                            source_report_id=saved_history_id,
                            report_type=report_type.value,
                            context_snapshot=agent_context_snapshot,
                            portfolio_context=portfolio_context,
                            analysis_target=analysis_target,
                        )
                    latest_diagnostic_snapshot = current_diagnostic_snapshot()
                    if latest_diagnostic_snapshot is not None:
                        agent_context_snapshot["diagnostics"] = latest_diagnostic_snapshot
                        result.diagnostic_context_snapshot = agent_context_snapshot
                except Exception as e:
                    record_history_run(
                        report_saved=False,
                        metadata_saved=False,
                        error_message=e,
                    )
                    logger.warning(f"[{code}] Failed to save Agent analysis history: {e}")

            return result

        except Exception as e:
            logger.error(f"[{code}] Agent analysis failed: {e}")
            logger.exception(f"[{code}] Agent detailed error:")
            return None

    def _load_agent_analysis_context(
        self, code: str, stock_name: str, analysis_target: Optional[AnalysisTarget] = None
    ) -> Dict[str, Any]:
        """Load daily-bar context for Agent pack summaries without blocking analysis."""
        try:
            context = self._get_analysis_context_with_market_fallback(
                code, analysis_target=analysis_target
            )
        except Exception as exc:
            logger.warning(
                "[%s] Agent analysis context load failed; daily_bars will be marked missing: %s",
                code,
                exc,
            )
            context = None

        if isinstance(context, dict) and context:
            enriched = dict(context)
            enriched.setdefault("code", code)
            if stock_name:
                enriched.setdefault("stock_name", stock_name)
            return enriched

        return {
            "code": code,
            "stock_name": stock_name,
            "data_missing": True,
            "today": {},
            "yesterday": {},
        }

    def _clamp_analysis_context_to_closed_bar(
        self,
        code: str,
        context: Optional[Dict[str, Any]],
        market_phase_context: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Exclude unclosed/future cached bars from analysis context according to phase and realtime flags."""
        if not isinstance(context, dict) or not context or context.get("data_missing") is True:
            return context

        from src.core.intraday_volume import (
            clamp_db_analysis_context_to_cutoff,
            extract_quote_session_date,
            parse_iso_datetime,
        )
        from src.core.trading_calendar import is_session_daily_bar_unclosed
        from src.services.history_loader import get_frozen_target_date
        from src.storage import DatabaseManager

        phase_ctx = market_phase_context if isinstance(market_phase_context, dict) else {}
        mkt = (
            str(phase_ctx.get("market") or "").strip().lower()
            or self._resolve_stock_market(code)
        )
        eff_date = self._coerce_daily_market_context_date(phase_ctx.get("effective_daily_bar_date"))
        frozen = get_frozen_target_date()
        max_closed_date = frozen or eff_date
        if max_closed_date is None:
            return context

        cfg = getattr(self, "config", None)
        enable_rt_tech = bool(
            getattr(cfg, "enable_realtime_quote", True)
            and getattr(cfg, "enable_realtime_technical_indicators", True)
        )
        session_unclosed = is_session_daily_bar_unclosed(mkt, phase_context=phase_ctx)

        session_date: Optional[date] = None
        raw_sd = phase_ctx.get("session_date")
        if isinstance(raw_sd, date) and not isinstance(raw_sd, datetime):
            session_date = raw_sd
        elif isinstance(raw_sd, str) and len(raw_sd.strip()) >= 10:
            try:
                session_date = date.fromisoformat(raw_sd.strip()[:10])
            except ValueError:
                session_date = None

        market_local_dt = parse_iso_datetime(phase_ctx.get("market_local_time"))

        if not enable_rt_tech and session_unclosed:
            unclosed_bound = session_date or (
                market_local_dt.date() if market_local_dt is not None else get_market_now(mkt).date()
            )
            max_closed_date = min(max_closed_date, unclosed_bound - timedelta(days=1))

        allow_session_date = session_date if (enable_rt_tech and session_unclosed) else None

        today_obj = context.get("today")
        today_dict = today_obj if isinstance(today_obj, dict) else {}
        ctx_date_str = extract_quote_session_date(
            {"session_date": today_dict.get("date") if today_dict.get("date") is not None else context.get("date")}
        )
        # Enforce strict fail-closed DB clamping on real DatabaseManager instances, whenever a frozen
        # target date is active, whenever today is marked partial, or whenever context date matches
        # the current unclosed session date (preserving lightweight MagicMock test stubs with unrelated
        # synthetic dates when get_data_range is unconfigured).
        enforce_strict = bool(
            isinstance(getattr(self, "db", None), DatabaseManager)
            or frozen is not None
            or today_dict.get("is_partial_bar") is True
            or today_dict.get("isPartialBar") is True
            or (session_date is not None and ctx_date_str == session_date.isoformat())
        )
        return clamp_db_analysis_context_to_cutoff(
            getattr(self, "db", None),
            code,
            context,
            max_closed_date=max_closed_date,
            allow_session_date=allow_session_date,
            max_updated_at=market_local_dt,
            enforce_strict=enforce_strict,
        )

    def _get_analysis_context_with_market_fallback(
        self, code: str, analysis_target: Optional[AnalysisTarget] = None
    ) -> Optional[Dict[str, Any]]:
        """Load analysis context, fetching JP/KR/TW daily bars when DB has no context."""
        context = self.db.get_analysis_context(code)
        if _is_current_stock_cancelled() or (isinstance(context, dict) and context):
            return context

        if analysis_target is not None and analysis_target.asset_type == ParseStatus.INDEX:
            market = "cn"
        else:
            market = get_market_for_stock(normalize_stock_code(code))
        if market not in {"jp", "kr", "tw", "au"}:
            return context

        try:
            df, source_name = self.fetcher_manager.get_daily_data(code, days=60)
        except Exception as exc:
            logger.warning("[%s] JP/KR daily fallback fetch failed: %s", code, exc)
            return context

        if _is_current_stock_cancelled():
            return context
        if df is None or df.empty:
            logger.warning("[%s] JP/KR daily fallback returned empty data", code)
            return context

        try:
            self.db.save_daily_data(df, code, source_name)
            refreshed = self.db.get_analysis_context(code)
            if isinstance(refreshed, dict) and refreshed:
                return refreshed
        except Exception as exc:
            logger.warning("[%s] JP/KR daily fallback persistence failed: %s", code, exc)

        return self._build_analysis_context_from_daily_df(code, df)

    def _build_analysis_context_from_daily_df(self, code: str, df: pd.DataFrame) -> Optional[Dict[str, Any]]:
        if df is None or df.empty:
            return None

        from data_provider.base import (
            extract_volume_missing_dates,
            normalize_iso_date_set,
            normalize_iso_date_str,
        )

        attrs = dict(getattr(df, "attrs", {}))
        missing_vol_dates = extract_volume_missing_dates(df)
        amount_unavailable = bool(attrs.get("amount_unavailable"))
        missing_amt_dates = normalize_iso_date_set(attrs.get("amount_missing_dates"))

        frame = df.copy()
        frame.columns = [str(column).lower() for column in frame.columns]
        if "date" in frame.columns:
            frame = frame.sort_values("date")
        frame = frame.tail(2)
        rows = frame.to_dict(orient="records")
        if not rows:
            return None

        def normalize_row(row: Dict[str, Any]) -> Dict[str, Any]:
            normalized: Dict[str, Any] = {"code": row.get("code") or code}
            row_date = row.get("date")
            if hasattr(row_date, "date"):
                row_date = row_date.date()
            row_date_iso = normalize_iso_date_str(row_date)
            for key in ("open", "high", "low", "close", "volume", "amount", "pct_chg", "ma5", "ma10", "ma20", "volume_ratio"):
                if key == "volume" and row_date_iso and row_date_iso in missing_vol_dates:
                    normalized[key] = None
                    continue
                if key == "amount" and (amount_unavailable or (row_date_iso and row_date_iso in missing_amt_dates)):
                    normalized[key] = None
                    continue
                value = row.get(key)
                if pd.notna(value):
                    numeric = float(value)
                    if math.isfinite(numeric):
                        if key == "volume" and numeric < 0:
                            normalized[key] = None
                        else:
                            normalized[key] = numeric
            normalized["date"] = row_date.isoformat() if hasattr(row_date, "isoformat") else str(row_date)
            return normalized

        today = normalize_row(rows[-1])
        context: Dict[str, Any] = {
            "code": code,
            "date": today.get("date"),
            "today": today,
        }
        if len(rows) > 1:
            yesterday = normalize_row(rows[-2])
            context["yesterday"] = yesterday
            yesterday_volume = yesterday.get("volume")
            today_volume = today.get("volume")
            if (
                yesterday_volume is not None
                and today_volume is not None
                and yesterday_volume > 0
                and today_volume >= 0
            ):
                context["volume_change_ratio"] = round(float(today_volume) / float(yesterday_volume), 2)
            yesterday_close = yesterday.get("close")
            today_close = today.get("close")
            if yesterday_close is not None and today_close is not None and yesterday_close > 0:
                context["price_change_ratio"] = round(
                    (float(today_close) - float(yesterday_close)) / float(yesterday_close) * 100,
                    2,
                )
            context["ma_status"] = self.db._analyze_ma_status(SimpleNamespace(**today))

        return context

    def _load_daily_market_context(
        self,
        market: str,
        *,
        force_refresh: bool = False,
        target_date: Optional[date] = None,
    ) -> Optional[DailyMarketContext]:
        """Load/generate today's market context when market review is explicitly enabled."""
        if getattr(self, "daily_market_context_enabled", True) is not True:
            return None
        if getattr(self.config, "daily_market_context_enabled", True) is not True:
            return None
        if getattr(self.config, "market_review_enabled", None) is not True:
            return None

        try:
            service = getattr(self, "_daily_market_context_service", None)
            if service is None:
                service_lock = self._get_daily_market_context_service_lock()
                with service_lock:
                    service = getattr(self, "_daily_market_context_service", None)
                    if service is None:
                        service = DailyMarketContextService(db_manager=self.db)
                        self._daily_market_context_service = service
            get_context_kwargs = {
                "region": market,
                "config": self.config,
                "notifier": self.notifier,
                "analyzer": self.analyzer,
                "search_service": self.search_service,
                "force_refresh": force_refresh,
                "allow_generate": getattr(self, "daily_market_context_allow_generate", True),
                "target_date": target_date,
            }
            current_query_id = getattr(self, "query_id", None)
            if isinstance(current_query_id, str) and current_query_id.strip():
                get_context_kwargs["current_query_id"] = current_query_id
            return service.get_context(**get_context_kwargs)
        except Exception as exc:
            logger.warning("Failed to load daily market context, continuing stock analysis: %s", exc, exc_info=True)
            return None

    def _get_daily_market_context_service_lock(self) -> threading.Lock:
        service_lock = getattr(self, "_daily_market_context_service_lock", None)
        if service_lock is not None:
            return service_lock
        with _DAILY_MARKET_CONTEXT_SERVICE_LOCK_INIT_GUARD:
            service_lock = getattr(self, "_daily_market_context_service_lock", None)
            if service_lock is None:
                service_lock = threading.Lock()
                self._daily_market_context_service_lock = service_lock
            return service_lock

    @staticmethod
    def _coerce_daily_market_context_date(value: Any) -> Optional[date]:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                return None
        return None

    @staticmethod
    def _attach_daily_market_context(
        target_context: Dict[str, Any],
        daily_market_context: Optional[DailyMarketContext],
        *,
        report_language: str,
    ) -> None:
        """Attach only the safe daily market summary to runtime analysis context."""
        if daily_market_context is None:
            return
        safe_context = daily_market_context.to_safe_dict()
        prompt_section = format_daily_market_context_prompt_section(
            safe_context,
            report_language=report_language,
        )
        if not prompt_section:
            return
        target_context["daily_market_context"] = safe_context
        target_context["daily_market_context_summary"] = prompt_section

    @staticmethod
    def _extract_cross_asset_cutoff(
        market_phase_context: Any,
        market_phase_context_dict: Any,
    ) -> Optional[datetime]:
        """Extract the frozen aware analysis timestamp from the market phase context."""
        candidate = getattr(market_phase_context, "market_local_time", None)
        if isinstance(candidate, datetime) and candidate.tzinfo is not None and candidate.utcoffset() is not None:
            return candidate
        if isinstance(market_phase_context_dict, dict):
            raw_time = market_phase_context_dict.get("market_local_time")
            if isinstance(raw_time, str) and raw_time.strip():
                text = raw_time.strip()
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                try:
                    parsed = datetime.fromisoformat(text)
                except ValueError:
                    return None
                if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                    return parsed
        return None

    def _load_cross_asset_context(
        self,
        market: str,
        *,
        target_date: Optional[date] = None,
        stock_code: Optional[str] = None,
        cutoff_at: Optional[datetime] = None,
    ) -> Optional[CrossAssetContext]:
        """Load the low-sensitivity cross-asset context (Issue #1910 / #2823).

        Mirrors ``_load_daily_market_context``: strict switch short-circuit +
        all-swallowing ``try/except`` -> ``None``. When the switch is off the
        pipeline performs zero cross-asset work: no fetching, no prompt
        injection.
        """
        if getattr(self.config, "cross_asset_context_enabled", None) is not True:
            return None

        try:
            trade_date = target_date or date.today()
            service = get_default_cross_asset_context_service()
            kwargs: Dict[str, Any] = {"config": self.config}
            if cutoff_at is not None:
                kwargs["cutoff_at"] = cutoff_at
            return service.get_context(
                market,
                trade_date,
                stock_code,
                **kwargs,
            )
        except Exception as exc:
            logger.warning("Failed to load cross-asset context, continuing stock analysis: %s", exc, exc_info=True)
            return None

    @staticmethod
    def _attach_cross_asset_context(
        target_context: Dict[str, Any],
        cross_asset_context: Optional[CrossAssetContext],
        *,
        report_language: str,
    ) -> None:
        """Attach only the safe cross-asset summary to runtime analysis context.

        Writes ``cross_asset_context`` (safe dict) plus
        ``cross_asset_context_summary`` (rendered prompt section), only when
        the rendered section is non-empty — mirroring
        ``_attach_daily_market_context``. The raw payload never enters the
        runtime context.
        """
        if cross_asset_context is None:
            return
        safe_context = cross_asset_context.to_safe_dict()
        prompt_section = format_cross_asset_context_prompt_section(
            safe_context,
            report_language=report_language,
        )
        if not prompt_section:
            return
        target_context["cross_asset_context"] = safe_context
        target_context["cross_asset_context_summary"] = prompt_section

    def _agent_result_to_analysis_result(
        self,
        agent_result,
        code: str,
        stock_name: str,
        report_type: ReportType,
        query_id: str,
        trend_result: Optional[TrendAnalysisResult] = None,
    ) -> AnalysisResult:
        """
        将 AgentResult 转换为 AnalysisResult。
        """
        report_language = normalize_report_language(getattr(self.config, "report_language", "zh"))
        dash = None
        result = AnalysisResult(
            code=code,
            name=stock_name,
            sentiment_score=50,
            trend_prediction=get_unknown_text(report_language),
            operation_advice=localize_operation_advice("观望", report_language),
            confidence_level=localize_confidence_level("medium", report_language),
            report_language=report_language,
            success=agent_result.success,
            error_message=agent_result.error or None,
            data_sources=f"agent:{agent_result.provider}",
            model_used=agent_result.model or None,
        )

        if agent_result.success and agent_result.dashboard:
            dash = agent_result.dashboard
            ai_stock_name = str(dash.get("stock_name", "")).strip()
            if ai_stock_name and self._is_placeholder_stock_name(stock_name, code):
                result.name = ai_stock_name

            nested_dashboard = dash.get("dashboard") if isinstance(dash, dict) else None

            raw_score = self._agent_dashboard_value(
                dash,
                nested_dashboard,
                "sentiment_score",
                scalar=True,
            )
            parsed_score = (
                None
                if self._is_agent_field_missing(raw_score, scalar=True)
                else self._parse_sentiment_score(raw_score)
            )
            if parsed_score is None:
                fallback_score = self._trend_score_fallback(trend_result)
                if fallback_score is not None:
                    result.sentiment_score = fallback_score
                    self._mark_trend_fallback_source(result)
            else:
                result.sentiment_score = parsed_score

            raw_trend = self._agent_dashboard_value(
                dash,
                nested_dashboard,
                "trend_prediction",
                scalar=True,
                expect_text=True,
            )
            if self._is_agent_field_missing(raw_trend, scalar=True, expect_text=True):
                trend_label = self._trend_label_fallback(
                    trend_result,
                    report_language,
                )
                if trend_label:
                    result.trend_prediction = trend_label
                    self._mark_trend_fallback_source(result)
            else:
                result.trend_prediction = str(raw_trend)

            raw_advice = self._agent_dashboard_value(
                dash,
                nested_dashboard,
                "operation_advice",
                scalar=True,
                allow_dict=True,
                expect_text=True,
            )
            extracted_advice = ""
            if isinstance(raw_advice, dict):
                # LLM may return {"no_position": "...", "has_position": "..."}
                extracted_advice = self._extract_advice_text_from_dict(raw_advice)
                if extracted_advice:
                    result.operation_advice = localize_operation_advice(
                        extracted_advice,
                        report_language,
                    )
                else:
                    signal_label = self._trend_signal_fallback(
                        trend_result,
                        report_language,
                    )
                    if signal_label:
                        result.operation_advice = signal_label
                        self._mark_trend_fallback_source(result)
            elif not self._is_agent_field_missing(
                raw_advice,
                scalar=True,
                allow_dict=True,
                expect_text=True,
            ):
                result.operation_advice = str(raw_advice) if raw_advice else (localize_operation_advice("观望", report_language))
            else:
                signal_label = self._trend_signal_fallback(trend_result, report_language)
                if signal_label:
                    result.operation_advice = signal_label
                    self._mark_trend_fallback_source(result)
            from src.agent.protocols import normalize_decision_signal

            raw_decision = self._agent_dashboard_value(
                dash,
                nested_dashboard,
                "decision_type",
                scalar=True,
                expect_text=True,
            )
            if self._is_agent_field_missing(raw_decision, scalar=True, expect_text=True):
                trend_decision = self._trend_decision_fallback(trend_result)
                decision_from_advice = infer_decision_type_from_advice(
                    result.operation_advice,
                    default="",
                )
                if decision_from_advice:
                    result.decision_type = decision_from_advice
                    if (
                        self._is_agent_field_missing(
                            raw_advice,
                            scalar=True,
                            allow_dict=True,
                            expect_text=True,
                        )
                        and not extracted_advice
                        and trend_decision
                    ):
                        self._mark_trend_fallback_source(result)
                else:
                    result.decision_type = trend_decision or "hold"
                    if trend_decision:
                        self._mark_trend_fallback_source(result)
            else:
                result.decision_type = normalize_decision_signal(raw_decision)
            result.confidence_level = localize_confidence_level(
                self._agent_dashboard_value(dash, nested_dashboard, "confidence_level")
                or result.confidence_level,
                report_language,
            )
            raw_summary = self._agent_dashboard_value(
                dash,
                nested_dashboard,
                "analysis_summary",
                scalar=True,
                expect_text=True,
            )
            if not self._is_agent_field_missing(raw_summary, scalar=True, expect_text=True):
                result.analysis_summary = str(raw_summary)
            else:
                result.analysis_summary = self._summary_fallback_from_result(result, report_language)
            top_level_phase_decision = dash.get("phase_decision") if isinstance(dash, dict) else None
            if isinstance(nested_dashboard, dict) and isinstance(top_level_phase_decision, dict):
                nested_dashboard = dict(nested_dashboard)
                nested_dashboard.setdefault("phase_decision", top_level_phase_decision)

            # The AI returns a top-level dict that contains a nested 'dashboard' sub-key
            # with core_conclusion / battle_plan / intelligence.  AnalysisResult's helper
            # methods (get_sniper_points, get_core_conclusion, etc.) expect that inner
            # structure, so we unwrap it here.
            result.dashboard = nested_dashboard or dash
            self._backfill_agent_dashboard_fields(result, trend_result, report_language)
        else:
            self._apply_trend_fallback(result, trend_result, report_language)
            if trend_result is not None:
                result.analysis_summary = (
                    result.analysis_summary
                    or self._summary_fallback_from_result(result, report_language)
                )
                self._backfill_agent_dashboard_fields(result, trend_result, report_language)
            if not result.error_message:
                result.error_message = (
                    "Agent failed to generate a valid decision dashboard" if report_language == "en"
                    else "에이전트가 유효한 결정 대시보드를 생성하지 못했습니다" if report_language == "ko"
                    else "Agent 未能生成有效的决策仪表盘"
                )

        explicit_action = dash.get("action") if isinstance(dash, dict) else None
        if explicit_action is None and isinstance(getattr(result, "dashboard", None), dict):
            explicit_action = result.dashboard.get("action")
        return populate_decision_action_fields(result, explicit_action=explicit_action)

    @staticmethod
    def _refresh_decision_action_for_final_result(
        result: AnalysisResult,
        *,
        report_type: Any,
        previous_operation_advice: Any,
    ) -> AnalysisResult:
        # A guardrail may rewrite the advice after the Agent action was parsed;
        # discard that stale action before using the same resolver as the
        # downstream DecisionSignal builder.
        previous_advice = str(previous_operation_advice or "").strip()
        current_advice = str(getattr(result, "operation_advice", None) or "").strip()
        if previous_advice != current_advice:
            result.action = None
            result.action_label = None
        fields = resolve_decision_signal_action_fields(
            result,
            report_type=str(report_type or ""),
        )
        result.action = fields["action"]
        result.action_label = fields["action_label"]
        return result

    @staticmethod
    def _agent_dashboard_value(
        dash: Dict[str, Any],
        nested_dashboard: Any,
        key: str,
        *,
        scalar: bool = False,
        allow_dict: bool = False,
        expect_text: bool = False,
    ) -> Any:
        """Read a scalar from top-level agent payload, then nested dashboard fallback."""
        value = dash.get(key) if isinstance(dash, dict) else None
        if isinstance(nested_dashboard, dict) and StockAnalysisPipeline._is_agent_field_missing(
            value,
            scalar=scalar,
            allow_dict=allow_dict,
            expect_text=expect_text,
        ):
            nested_value = nested_dashboard.get(key)
            if not StockAnalysisPipeline._is_agent_field_missing(
                nested_value,
                scalar=scalar,
                allow_dict=allow_dict,
                expect_text=expect_text,
            ):
                value = nested_value
        return value

    @staticmethod
    def _extract_advice_text_from_dict(raw_advice: dict) -> str:
        for field in ("has_position", "no_position"):
            if isinstance(raw_advice.get(field), str):
                text = raw_advice[field].strip()
                if not StockAnalysisPipeline._is_agent_placeholder_text(text):
                    return text

        for value in raw_advice.values():
            if isinstance(value, str):
                text = value.strip()
                if not StockAnalysisPipeline._is_agent_placeholder_text(text):
                    return text

        return ""

    @staticmethod
    def _is_agent_placeholder_text(text: str) -> bool:
        if not text:
            return True
        return text.lower() in {
            "n/a",
            "na",
            "none",
            "null",
            "unknown",
            "tbd",
            "data unavailable",
        } or text in {
            "未知",
            "待补充",
            "数据缺失",
            "无",
            "미정",
            "알 수 없음",
            "데이터 없음",
            "없음",
        }

    @staticmethod
    def _is_agent_field_missing(
        value: Any,
        *,
        scalar: bool = False,
        allow_dict: bool = False,
        expect_text: bool = False,
    ) -> bool:
        if scalar and isinstance(value, dict):
            if not allow_dict or not value:
                return True
            return not StockAnalysisPipeline._extract_advice_text_from_dict(value)
        if value is None or (scalar and isinstance(value, bool)):
            return True
        if expect_text and scalar:
            if not isinstance(value, str):
                return True
        if isinstance(value, str):
            text = value.strip()
            return StockAnalysisPipeline._is_agent_placeholder_text(text)
        if isinstance(value, dict):
            if scalar:
                return not allow_dict
            return not value
        if scalar and isinstance(value, (list, tuple, set)):
            return True
        return False

    @staticmethod
    def _trend_score_fallback(trend_result: Optional[TrendAnalysisResult]) -> Optional[int]:
        if trend_result is None:
            return None
        try:
            score = int(getattr(trend_result, "signal_score", 0))
        except (TypeError, ValueError):
            return None
        return score if score > 0 else None

    @staticmethod
    def _trend_label_fallback(
        trend_result: Optional[TrendAnalysisResult],
        report_language: str = "zh",
    ) -> str:
        if trend_result is None:
            return ""
        trend_status = getattr(trend_result, "trend_status", None)
        value = getattr(trend_status, "value", None) or str(trend_status or "").strip()
        if report_language != "en":
            return value
        return localize_trend_prediction(value, report_language)

    @staticmethod
    def _trend_signal_fallback(
        trend_result: Optional[TrendAnalysisResult],
        report_language: str = "zh",
    ) -> str:
        if trend_result is None:
            return ""
        buy_signal = getattr(trend_result, "buy_signal", None)
        value = getattr(buy_signal, "value", None) or str(buy_signal or "").strip()
        return localize_operation_advice(value, report_language)

    @staticmethod
    def _trend_decision_fallback(trend_result: Optional[TrendAnalysisResult]) -> Optional[str]:
        if trend_result is None:
            return None
        signal_name = getattr(getattr(trend_result, "buy_signal", None), "name", "").lower()
        return {
            "strong_buy": "buy",
            "buy": "buy",
            "hold": "hold",
            "wait": "hold",
            "sell": "sell",
            "strong_sell": "sell",
        }.get(signal_name)

    @staticmethod
    def _append_daily_data_source(
        result: AnalysisResult,
        context: Any,
        analysis_target: Optional[AnalysisTarget],
    ) -> None:
        """Append an index's persisted daily provider without inferring sources."""
        if (
            analysis_target is None
            or analysis_target.asset_type != ParseStatus.INDEX
        ):
            return
        if not isinstance(context, dict):
            return
        today = context.get("today")
        if not isinstance(today, dict):
            return
        source = today.get("data_source")
        if not isinstance(source, str):
            return
        source = source.strip()
        if (
            not source
            or source.casefold() == "unknown"
            or source.casefold().startswith("realtime:")
        ):
            return

        existing = result.data_sources
        if existing is None:
            existing_tokens = []
        elif isinstance(existing, str):
            existing_tokens = [
                item.strip() for item in existing.split(",") if item.strip()
            ]
        else:
            return
        token = f"daily:{source}"
        if token in existing_tokens:
            return
        result.data_sources = ",".join([*existing_tokens, token])

    @staticmethod
    def _mark_trend_fallback_source(result: AnalysisResult) -> None:
        if "trend:fallback" in (result.data_sources or ""):
            return
        result.data_sources = (
            f"{result.data_sources},trend:fallback"
            if result.data_sources
            else "trend:fallback"
        )

    @staticmethod
    def _summary_fallback_from_result(result: AnalysisResult, report_language: str) -> str:
        trend = (result.trend_prediction or "").strip()
        advice = (result.operation_advice or "").strip()
        if trend and advice:
            if report_language == "en":
                return f"Trend view: {trend}; action advice: {advice}."
            if report_language == "ko":
                return f"추세 결론: {trend}; 대응 전략: {advice}."
            return f"趋势结论：{trend}；操作建议：{advice}。"
        return ""

    def _backfill_agent_dashboard_fields(
        self,
        result: AnalysisResult,
        trend_result: Optional[TrendAnalysisResult],
        report_language: str,
    ) -> None:
        if not isinstance(result.dashboard, dict):
            result.dashboard = {}
        dashboard = result.dashboard

        for key in (
            "sentiment_score",
            "trend_prediction",
            "operation_advice",
            "decision_type",
            "confidence_level",
            "analysis_summary",
        ):
            current = dashboard.get(key)
            if key == "sentiment_score":
                if self._is_agent_field_missing(current, scalar=True) or self._parse_sentiment_score(current) is None:
                    dashboard[key] = getattr(result, key)
            elif self._is_agent_field_missing(current, scalar=True, expect_text=True):
                dashboard[key] = getattr(result, key)

        core = dashboard.get("core_conclusion")
        if not isinstance(core, dict):
            core = {}
            dashboard["core_conclusion"] = core
        if "position_advice" in core and not isinstance(core.get("position_advice"), dict):
            core["position_advice"] = {}
        if self._is_agent_field_missing(core.get("one_sentence"), scalar=True):
            core["one_sentence"] = result.analysis_summary or self._summary_fallback_from_result(
                result,
                report_language,
            ) or (
                "Analysis pending" if report_language == "en"
                else "분석 보완 예정" if report_language == "ko"
                else "分析待补充"
            )

        intelligence = dashboard.get("intelligence")
        if not isinstance(intelligence, dict):
            intelligence = {}
            dashboard["intelligence"] = intelligence
        risk_alerts = intelligence.get("risk_alerts")
        if (
            "risk_alerts" not in intelligence
            or self._is_agent_field_missing(risk_alerts)
            or not isinstance(risk_alerts, list)
        ):
            risk_factors = getattr(trend_result, "risk_factors", None) or []
            intelligence["risk_alerts"] = list(risk_factors)

        # Unconditionally sanitize malformed battle_plan containers for all decision types
        # (including sell) so downstream history persistence and API response builders
        # never crash on non-dict battle_plan / sniper_points payloads.
        if "battle_plan" in dashboard and not isinstance(dashboard.get("battle_plan"), dict):
            dashboard["battle_plan"] = {}
        existing_battle = dashboard.get("battle_plan")
        if isinstance(existing_battle, dict):
            if "sniper_points" in existing_battle and not isinstance(existing_battle.get("sniper_points"), dict):
                existing_battle["sniper_points"] = {}
            if "position_strategy" in existing_battle and not isinstance(existing_battle.get("position_strategy"), dict):
                existing_battle["position_strategy"] = {}
            if "action_checklist" in existing_battle and not isinstance(existing_battle.get("action_checklist"), list):
                existing_battle["action_checklist"] = []

        if result.decision_type in ("buy", "hold"):
            battle = dashboard.get("battle_plan")
            if not isinstance(battle, dict):
                battle = {}
                dashboard["battle_plan"] = battle
            sniper_points = battle.get("sniper_points")
            if not isinstance(sniper_points, dict):
                sniper_points = {}
                battle["sniper_points"] = sniper_points
            if self._is_agent_field_missing(sniper_points.get("stop_loss"), scalar=True):
                fallback_stop_loss = self._stop_loss_fallback_from_trend(
                    trend_result,
                    report_language,
                )
                sniper_points["stop_loss"] = fallback_stop_loss
                if not self._is_agent_field_missing(fallback_stop_loss, scalar=True):
                    position_strategy = battle.get("position_strategy")
                    if isinstance(position_strategy, dict):
                        risk_ctrl = position_strategy.get("risk_control")
                        if isinstance(risk_ctrl, str):
                            updated_risk_ctrl = self._replace_placeholder_stop_loss_risk_control(
                                risk_ctrl,
                                fallback_stop_loss,
                            )
                            if updated_risk_ctrl is not None:
                                position_strategy["risk_control"] = updated_risk_ctrl

    @staticmethod
    def _replace_placeholder_stop_loss_risk_control(
        risk_ctrl: str,
        stop_loss: Any,
    ) -> Optional[str]:
        """Update orchestrator-generated placeholder risk_control text when stop_loss backfills."""
        stripped = risk_ctrl.strip()
        prefix_placeholder_pairs = (
            ("止损参考：", "待补充"),
            ("止损参考 ", "待补充"),
            ("Stop-loss reference: ", "TBD"),
            ("Stop-loss reference ", "TBD"),
            ("손절 참고: ", "미정"),
            ("손절 참고 ", "미정"),
        )
        for prefix, placeholder in prefix_placeholder_pairs:
            if stripped == f"{prefix}{placeholder}":
                return f"{prefix}{stop_loss}"
        return None

    @staticmethod
    def _stop_loss_fallback_from_trend(
        trend_result: Optional[TrendAnalysisResult],
        report_language: str,
    ) -> Any:
        levels = getattr(trend_result, "support_levels", None) if trend_result else None
        if levels:
            return levels[0]
        return get_placeholder_text(report_language)

    @staticmethod
    def _apply_trend_fallback(
        result: AnalysisResult,
        trend_result: Optional[TrendAnalysisResult],
        report_language: str,
    ) -> None:
        if trend_result is None:
            result.sentiment_score = 50
            result.operation_advice = localize_operation_advice("观望", report_language)
            return

        score = getattr(trend_result, "signal_score", None)
        try:
            numeric_score = int(score)
        except (TypeError, ValueError):
            numeric_score = 50
        result.sentiment_score = numeric_score if numeric_score > 0 else 50

        trend_label = StockAnalysisPipeline._trend_label_fallback(trend_result, report_language)
        if trend_label:
            result.trend_prediction = trend_label

        buy_signal = getattr(trend_result, "buy_signal", None)
        signal_label = StockAnalysisPipeline._trend_signal_fallback(
            trend_result,
            report_language,
        )
        if signal_label:
            result.operation_advice = signal_label
        else:
            result.operation_advice = localize_operation_advice("观望", report_language)

        from src.agent.protocols import normalize_decision_signal

        signal_name = getattr(buy_signal, "name", "").lower()
        signal_to_decision = {
            "strong_buy": "buy",
            "buy": "buy",
            "hold": "hold",
            "wait": "hold",
            "sell": "sell",
            "strong_sell": "sell",
        }
        result.decision_type = signal_to_decision.get(signal_name, result.decision_type or "hold")
        result.decision_type = normalize_decision_signal(result.decision_type)
        result.data_sources = f"{result.data_sources},trend:fallback" if result.data_sources else "trend:fallback"

    @staticmethod
    def _is_placeholder_stock_name(name: str, code: str) -> bool:
        """Return True when the stock name is missing or placeholder-like."""
        if not name:
            return True
        normalized = str(name).strip()
        if not normalized:
            return True
        if normalized == code:
            return True
        if normalized.startswith("股票"):
            return True
        if "Unknown" in normalized:
            return True
        return False

    _SQLITE_INT64_MIN = -(1 << 63)
    _SQLITE_INT64_MAX = (1 << 63) - 1
    _SAFE_INT_STR_RE = re.compile(
        r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:分|%|点|점|pts?|points?|/100)?\s*$",
        re.IGNORECASE,
    )

    @staticmethod
    def _parse_safe_int(value: Any) -> Optional[int]:
        """Parse finite int/numeric-with-unit values within SQLite int64 bounds."""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return (
                value
                if StockAnalysisPipeline._SQLITE_INT64_MIN <= value <= StockAnalysisPipeline._SQLITE_INT64_MAX
                else None
            )
        if isinstance(value, float):
            if not math.isfinite(value) or abs(value) > 1e19:
                return None
            parsed = int(value)
            return (
                parsed
                if StockAnalysisPipeline._SQLITE_INT64_MIN <= parsed <= StockAnalysisPipeline._SQLITE_INT64_MAX
                else None
            )
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                num = float(text)
            except OverflowError:
                return None
            except ValueError:
                match = StockAnalysisPipeline._SAFE_INT_STR_RE.match(text)
                if not match:
                    return None
                try:
                    num = float(match.group(1))
                except (OverflowError, ValueError):
                    return None
            if not math.isfinite(num) or abs(num) > 1e19:
                return None
            parsed = int(num)
            return (
                parsed
                if StockAnalysisPipeline._SQLITE_INT64_MIN <= parsed <= StockAnalysisPipeline._SQLITE_INT64_MAX
                else None
            )
        return None

    @staticmethod
    def _parse_sentiment_score(value: Any) -> Optional[int]:
        """Parse a valid report sentiment score within the 0-100 schema range."""
        parsed = StockAnalysisPipeline._parse_safe_int(value)
        if parsed is None or not (0 <= parsed <= 100):
            return None
        return parsed

    @staticmethod
    def _safe_int(value: Any, default: int = 50) -> int:
        """安全地将值转换为整数。"""
        parsed = StockAnalysisPipeline._parse_safe_int(value)
        return default if parsed is None else parsed
    
    def _describe_volume_ratio(self, volume_ratio: float) -> str:
        """
        量比描述
        
        量比 = 当前成交量 / 过去5日平均成交量
        """
        if volume_ratio < 0.5:
            return "极度萎缩"
        elif volume_ratio < 0.8:
            return "明显萎缩"
        elif volume_ratio < 1.2:
            return "正常"
        elif volume_ratio < 2.0:
            return "温和放量"
        elif volume_ratio < 3.0:
            return "明显放量"
        else:
            return "巨量"

    @staticmethod
    def _extract_realtime_quote_session_date(
        realtime_quote: Any,
        *,
        market_tz: Any = None,
    ) -> Optional[str]:
        """Extract explicit ``YYYY-MM-DD`` provider session date from a quote, or None if undated."""
        from src.core.intraday_volume import extract_quote_session_date

        return extract_quote_session_date(realtime_quote, market_tz=market_tz)

    @classmethod
    def _is_realtime_quote_for_session(
        cls,
        realtime_quote: Any,
        *,
        session_date: str,
        market_tz: Any = None,
    ) -> bool:
        """Require provider-side date evidence before shifting the daily-bar baseline."""
        quote_date = cls._extract_realtime_quote_session_date(
            realtime_quote,
            market_tz=market_tz,
        )
        if quote_date is not None:
            return quote_date == session_date

        # Cached providers may omit timestamps and OHLC/pre_close entirely.
        # Neither price comparisons nor fetched_at establish the quote's session.
        return False

    @staticmethod
    def _compute_ma_status(close: float, ma5: float, ma10: float, ma20: float) -> str:
        """
        Compute MA alignment status from price and MA values.
        Logic mirrors storage._analyze_ma_status (Issue #234).
        """
        close = close or 0
        ma5 = ma5 or 0
        ma10 = ma10 or 0
        ma20 = ma20 or 0
        if close > ma5 > ma10 > ma20 > 0:
            return "多头排列 📈"
        elif close < ma5 < ma10 < ma20 and ma20 > 0:
            return "空头排列 📉"
        elif close > ma5 and ma5 > ma10:
            return "短期向好 🔼"
        elif close < ma5 and ma5 < ma10:
            return "短期走弱 🔽"
        else:
            return "震荡整理 ↔️"

    @staticmethod
    def _extract_latest_df_date(df: pd.DataFrame) -> Optional[date]:
        """Extract maximum exchange-local calendar date from ``df['date']`` safely across mixed dtypes."""
        from src.core.intraday_volume import extract_latest_daily_bar_date

        return extract_latest_daily_bar_date(df)

    @staticmethod
    def _concat_aligned_daily_frames(base_df: pd.DataFrame, extra_df: pd.DataFrame) -> pd.DataFrame:
        """Concatenate ``extra_df`` onto ``base_df`` keeping ``date`` column dtype homogeneous."""
        from src.core.intraday_volume import concat_aligned_daily_frames

        return concat_aligned_daily_frames(base_df, extra_df)

    def _apply_us_intraday_volume_context(
        self,
        df: pd.DataFrame,
        code: str,
        *,
        market: Optional[str] = None,
        market_phase_context: Optional[Dict[str, Any]] = None,
    ) -> pd.DataFrame:
        """Attach US regular-session same-time RVOL (or fail-closed unavailable) when ``df`` ends on a partial bar."""
        if df is None or df.empty or "date" not in df.columns:
            return df
        cfg = getattr(self, "config", None)
        if not (
            getattr(cfg, "enable_realtime_quote", True)
            and getattr(cfg, "enable_realtime_technical_indicators", True)
        ):
            return df
        resolved_market = market if market else self._resolve_stock_market(code)
        if resolved_market != "us":
            return df
        if "intraday_volume_context" in df.attrs:
            return df

        from src.core.intraday_volume import compute_us_intraday_rvol, normalize_daily_bar_dates
        from src.core.trading_calendar import is_session_daily_bar_unclosed

        phase_ctx = market_phase_context if isinstance(market_phase_context, dict) else None
        market_now: Optional[datetime] = None
        session_date: Optional[date] = None

        if phase_ctx is not None:
            raw_local = phase_ctx.get("market_local_time")
            if isinstance(raw_local, datetime):
                market_now = raw_local
            elif isinstance(raw_local, str) and raw_local.strip():
                try:
                    market_now = datetime.fromisoformat(raw_local.strip().replace("Z", "+00:00"))
                except ValueError:
                    market_now = None
            raw_session_date = phase_ctx.get("session_date")
            if isinstance(raw_session_date, date) and not isinstance(raw_session_date, datetime):
                session_date = raw_session_date
            elif isinstance(raw_session_date, str) and len(raw_session_date.strip()) >= 10:
                try:
                    session_date = date.fromisoformat(raw_session_date.strip()[:10])
                except ValueError:
                    session_date = None
        if market_now is None:
            market_now = get_market_now("us")
        if session_date is None:
            session_date = market_now.date()

        is_partial_bar = is_session_daily_bar_unclosed(
            "us",
            market_now=market_now,
            phase_context=phase_ctx,
        )
        if not is_partial_bar:
            return df

        last_date = self._extract_latest_df_date(df)
        if last_date is None:
            return df
        if last_date < session_date and phase_ctx:
            # A frozen history query ends at the previous close. If live quotes
            # failed, look up just this session without widening pattern history.
            from src.services.history_loader import cached_daily_frame, get_frozen_target_date

            if (last_date != get_frozen_target_date()
                    or str(phase_ctx.get("effective_daily_bar_date")) != last_date.isoformat()
                    or market_now.date() != session_date):
                return df
            try:
                bars = self.db.get_data_range(code, session_date, session_date)
                if len(bars) != 1 or bars[0].date != session_date or bars[0].code != code:
                    return df
                # StockDaily.updated_at is local time. Never use a later close
                # when replaying an earlier point in time.
                stamp = bars[0].updated_at
                if not isinstance(stamp, datetime) or stamp.timestamp() > market_now.timestamp():
                    return df
                partial = cached_daily_frame(bars)
                partial["is_partial_bar"] = True
                partial["volume_ratio"] = None
                df = self._concat_aligned_daily_frames(df, partial)
            except Exception as exc:
                logger.debug("[US intraday RVOL] No usable partial session for %s: %s", code, exc)
                return df
        elif last_date != session_date:
            return df

        intraday_bars = None
        fetcher_manager = getattr(self, "fetcher_manager", None)
        getter = getattr(fetcher_manager, "get_intraday_bars", None)
        if callable(getter):
            try:
                intraday_bars = getter(code, interval="5m", period="1mo")
            except Exception as exc:
                logger.debug("[US intraday RVOL] Failed to load 5m bars for %s: %s", code, exc)

        rvol_result = compute_us_intraday_rvol(
            intraday_bars,
            market_now=market_now,
            session_date=session_date,
        )
        updated = df.copy()
        updated.attrs["intraday_volume_context"] = {
            **rvol_result.to_dict(),
            "cutoff_time": market_now.isoformat(),
        }
        # Agent tools load completed history only. Keep the actual session row
        # with its previous date so they can reuse this quote without refetching.
        if len(df) >= 2:
            prev_parsed = normalize_daily_bar_dates(pd.Series([df.iloc[-2]["date"]])).dropna()
            prev_date_iso = (
                prev_parsed.iloc[0].date().isoformat()
                if not prev_parsed.empty
                else str(df.iloc[-2]["date"])[:10]
            )
            updated.attrs["intraday_volume_context"].update({
                "previous_date": prev_date_iso,
                "partial_bar": df.iloc[-1].to_dict(),
            })
        if rvol_result.basis == "intraday_rvol_5d" and rvol_result.ratio is not None:
            logger.info(
                "[US intraday RVOL] %s aligned ratio=%.2f window=%s sessions=%d bars=%d",
                code,
                rvol_result.ratio,
                rvol_result.window_label,
                rvol_result.prior_sessions_used,
                rvol_result.bars_used,
            )
        else:
            logger.info(
                "[US intraday RVOL] %s marked unavailable (reason=%s); skipping partial/full volume comparison",
                code,
                rvol_result.reason,
            )
        return updated

    def _augment_historical_with_realtime(
        self,
        df: pd.DataFrame,
        realtime_quote: Any,
        code: str,
        market: Optional[str] = None,
        market_phase_context: Optional[Dict[str, Any]] = None,
    ) -> pd.DataFrame:
        """
        使用当日实时行情补齐历史 OHLCV，用于盘中 MA 计算。
        Issue #234：技术指标使用实时价格，而不是沿用昨日收盘价。
        """
        if df is None or df.empty or 'close' not in df.columns:
            return df
        if realtime_quote is None:
            return df
        price = getattr(realtime_quote, 'price', None)
        if price is None or not (isinstance(price, (int, float)) and price > 0):
            return df

        # 非交易日可跳过实时补齐；异常情况下保持失败开放。
        enable_realtime_tech = bool(
            getattr(self.config, 'enable_realtime_quote', True)
            and getattr(self.config, 'enable_realtime_technical_indicators', True)
        )
        if not enable_realtime_tech:
            return df
        if market is None:
            market = get_market_for_stock(code) or self._resolve_stock_market(code, quote=realtime_quote)
        market_now = get_market_now(market)
        market_today = market_now.date()
        if market and not is_market_open(market, market_today):
            return df

        target_session_date = market_today
        if isinstance(market_phase_context, dict):
            phase_session = self._extract_realtime_quote_session_date(
                {"session_date": market_phase_context.get("session_date")},
                market_tz=market_now.tzinfo,
            )
            if phase_session is not None:
                try:
                    target_session_date = date.fromisoformat(phase_session)
                except ValueError:
                    target_session_date = market_today
        from src.core.trading_calendar import is_session_daily_bar_unclosed

        quote_session_date = self._extract_realtime_quote_session_date(
            realtime_quote,
            market_tz=market_now.tzinfo,
        )
        us_session_unclosed = (
            market == "us"
            and is_session_daily_bar_unclosed(
                "us",
                market_now=market_now,
                phase_context=market_phase_context,
            )
        )
        if us_session_unclosed:
            if quote_session_date is None or quote_session_date != target_session_date.isoformat():
                return df
        elif quote_session_date is not None and quote_session_date != target_session_date.isoformat():
            return df

        last_date = self._extract_latest_df_date(df)
        if last_date is None:
            return df
        yesterday_close = float(df.iloc[-1]['close']) if len(df) > 0 else price
        raw_pre_close = getattr(realtime_quote, 'pre_close', None)
        verified_pre_close = (
            float(raw_pre_close)
            if isinstance(raw_pre_close, (int, float))
            and not isinstance(raw_pre_close, bool)
            and math.isfinite(float(raw_pre_close))
            and float(raw_pre_close) > 0
            else None
        )
        open_p = getattr(realtime_quote, 'open_price', None) or verified_pre_close or yesterday_close
        high_p = getattr(realtime_quote, 'high', None) or price
        low_p = getattr(realtime_quote, 'low', None) or price
        vol = getattr(realtime_quote, 'volume', None) or 0
        amt = getattr(realtime_quote, 'amount', None)
        pct = getattr(realtime_quote, 'change_pct', None)

        source = getattr(realtime_quote, 'source', None)
        volume_unverified = False
        if (
            market == 'cn'
            and vol
            and getattr(source, 'value', source) == RealtimeSource.TENCENT.value
            and {'data_source', 'volume'}.issubset(df.columns)
        ):
            # Today's bar will be replaced by the quote. Only normalize the retained history.
            retained = df.iloc[:-1] if last_date >= market_today else df
            shares = [_cn_daily_volume_in_shares(bar) for bar in retained.to_dict('records')]
            volume_unverified = any(volume is None for volume in shares) or not self._is_realtime_quote_for_session(
                realtime_quote, session_date=market_today.isoformat(), market_tz=market_now.tzinfo,
            )
            if volume_unverified:
                # Preserve price indicators but withhold volume-weighted results for unverified data.
                df = df.assign(volume=0.0)
                vol = 0
            else:
                if last_date >= market_today:
                    shares.append(vol)
                df = df.assign(volume=shares)

        if last_date >= market_today:
            # 使用实时收盘价更新最后一行；先复制，避免修改调用方传入的 df。
            df = df.copy()
            idx = df.index[-1]
            df.loc[idx, 'close'] = price
            if open_p is not None:
                df.loc[idx, 'open'] = open_p
            if high_p is not None:
                df.loc[idx, 'high'] = high_p
            if low_p is not None:
                df.loc[idx, 'low'] = low_p
            if vol:
                df.loc[idx, 'volume'] = vol
            if amt is not None:
                df.loc[idx, 'amount'] = amt
            if pct is not None:
                df.loc[idx, 'pct_chg'] = pct
            if verified_pre_close is not None:
                df.loc[idx, 'pre_close'] = verified_pre_close
        else:
            # 追加一行虚拟的当日实时 K 线。
            computed_pct = (
                pct
                if pct is not None
                else (
                    round((price - verified_pre_close) / verified_pre_close * 100, 2)
                    if verified_pre_close is not None
                    else 0
                )
            )
            new_row = {
                'code': code,
                'date': market_today,
                'open': open_p,
                'high': high_p,
                'low': low_p,
                'close': price,
                'volume': vol,
                'amount': amt if amt is not None else 0,
                'pct_chg': computed_pct,
            }
            if verified_pre_close is not None:
                new_row['pre_close'] = verified_pre_close
            new_df = pd.DataFrame([new_row])
            df = self._concat_aligned_daily_frames(df, new_df)
        if volume_unverified:
            df.attrs["volume_unverified"] = True
        if market == "us":
            df = self._apply_us_intraday_volume_context(
                df,
                code,
                market=market,
                market_phase_context=market_phase_context,
            )
        return df

    def _build_context_snapshot(
        self,
        enhanced_context: Dict[str, Any],
        news_content: Optional[str],
        realtime_quote: Any,
        chip_data: Optional[ChipDistribution],
        news_result_count: Optional[int] = None,
        analysis_context_pack_overview: Optional[Dict[str, Any]] = None,
        market_phase_summary: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        构建分析上下文快照
        """
        snapshot = {
            "enhanced_context": self._without_runtime_prompt_context(enhanced_context),
            "news_content": news_content,
            "realtime_quote_raw": self._safe_to_dict(realtime_quote),
            "chip_distribution_raw": self._safe_to_dict(chip_data),
        }
        market_structure_context = enhanced_context.get("market_structure_context")
        if isinstance(market_structure_context, dict):
            snapshot["market_structure_context"] = market_structure_context
        if news_content is not None:
            snapshot["news_retrieval_content"] = news_content
        if news_result_count is not None:
            snapshot["news_result_count"] = news_result_count
        if analysis_context_pack_overview is not None:
            snapshot["analysis_context_pack_overview"] = analysis_context_pack_overview
        if market_phase_summary is not None:
            snapshot[MARKET_PHASE_SUMMARY_KEY] = market_phase_summary
        diagnostic_snapshot = current_diagnostic_snapshot()
        if diagnostic_snapshot is not None:
            snapshot["diagnostics"] = diagnostic_snapshot
        if self.analysis_skills is not None:
            snapshot["skills"] = list(self.analysis_skills)
        return snapshot

    def _persist_skill_opinion_samples_after_history_save(
        self,
        *,
        runtime_facts: Any,
        analysis_history_id: int,
        stock_code: str,
        analysis_context_pack_overview: Optional[Dict[str, Any]],
    ) -> None:
        """Best-effort persistence for valid individual skill opinions."""
        opinions = getattr(runtime_facts, "skill_opinions", ()) if runtime_facts else ()
        if not opinions:
            return

        quality_level = None
        if isinstance(analysis_context_pack_overview, dict):
            quality = analysis_context_pack_overview.get("data_quality")
            if isinstance(quality, dict):
                quality_level = quality.get("level")

        try:
            from src.services.skill_opinion_sample_service import SkillOpinionSampleService

            SkillOpinionSampleService(db_manager=self.db).persist(
                analysis_history_id=analysis_history_id,
                stock_code=stock_code,
                opinions=opinions,
                data_quality_level=quality_level,
            )
        except Exception as exc:
            logger.warning(
                "Skill opinion sample persistence skipped after history save: "
                "stock_code=%s error_type=%s",
                stock_code,
                type(exc).__name__,
            )

    def _extract_decision_signal_after_history_save(
        self,
        *,
        result: AnalysisResult,
        query_id: str,
        source_report_id: int,
        report_type: str,
        context_snapshot: Dict[str, Any],
        portfolio_context: Optional[Dict[str, Any]] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> None:
        """Best-effort DecisionSignal extraction after analysis history is saved."""

        assert (
            isinstance(source_report_id, int)
            and not isinstance(source_report_id, bool)
            and source_report_id > 0
        )

        try:
            diagnostic_context = get_current_diagnostic_context()
            trace_id = (
                getattr(diagnostic_context, "trace_id", None)
                or getattr(self, "trace_id", None)
                or query_id
            )
            # 指数目标：信号以 market=cn 持久化（canonical code / 中文名由 result 携带）
            market_override = (
                "cn"
                if analysis_target is not None
                and analysis_target.asset_type == ParseStatus.INDEX
                else None
            )
            signal_result = extract_and_persist_from_analysis_result(
                result,
                context_snapshot=context_snapshot,
                source_report_id=source_report_id,
                trace_id=str(trace_id),
                query_source=getattr(self, "query_source", None) or "system",
                report_type=report_type,
                portfolio_context=portfolio_context,
                profile_source="auto_default",
                market_override=market_override,
            )
            if isinstance(signal_result, dict):
                summary = summarize_decision_signal(signal_result.get("item"))
                if summary:
                    setattr(result, "decision_signal_summary", summary)
        except Exception as exc:
            logger.warning(
                "Decision signal extraction skipped after history save: query_id=%s stock_code=%s error=%s",
                query_id,
                getattr(result, "code", None),
                exc,
                exc_info=True,
            )

    @staticmethod
    def _build_notification_run_snapshot(
        *,
        channel: str,
        status: str,
        success: bool,
        attempts: int = 1,
        error_message: Optional[Any] = None,
    ) -> Dict[str, Any]:
        payload = {
            "channel": channel,
            "status": status,
            "success": success,
            "attempts": attempts,
            "created_at": datetime.now().isoformat(),
        }
        sanitized_error = sanitize_diagnostic_text(error_message)
        if sanitized_error:
            payload["error_message_sanitized"] = sanitized_error
        return payload

    def _refresh_saved_diagnostic_snapshot(
        self,
        *,
        result: Optional[AnalysisResult] = None,
        results: Optional[List[AnalysisResult]] = None,
        fallback_code: Optional[str] = None,
        notification_run: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Patch persisted history diagnostics with notification outcomes."""
        if not getattr(self, "save_context_snapshot", True):
            return

        db = getattr(self, "db", None)
        updater = getattr(db, "update_analysis_history_diagnostics", None)
        if not callable(updater):
            return

        diagnostic_snapshot = current_diagnostic_snapshot()
        if diagnostic_snapshot is not None:
            query_id = (
                diagnostic_snapshot.get("query_id")
                or getattr(result, "query_id", None)
                or getattr(self, "query_id", None)
            )
            code = (
                getattr(result, "code", None)
                or fallback_code
                or diagnostic_snapshot.get("stock_code")
            )
            if not query_id:
                return
            try:
                updater(query_id=query_id, code=code, diagnostics=diagnostic_snapshot)
            except Exception as exc:
                logger.warning("Failed to write back run diagnostic snapshot (fail-open): %s", exc)
            return

        if notification_run is None:
            return

        target_results = list(results or ([] if result is None else [result]))
        for item in target_results:
            query_id = getattr(item, "query_id", None) or getattr(self, "query_id", None)
            if not query_id:
                continue
            code = getattr(item, "code", None) or fallback_code
            try:
                updater(
                    query_id=query_id,
                    code=code,
                    notification_runs=[notification_run],
                )
            except Exception as exc:
                logger.warning("Failed to write back notification diagnostic snapshot (fail-open): %s", exc)

    def _load_persisted_intelligence_context(
        self,
        *,
        code: str,
        stock_name: str,
        market: str,
        limit: int = 6,
    ) -> Optional[str]:
        """Load locally persisted intelligence as fail-open evidence context."""
        try:
            service = IntelligenceService(config=self.config)
            service.refresh_auto_sources()
            days = max(1, int(self.config.get_effective_news_window_days() or 1))
            collected: list[Dict[str, Any]] = []
            seen_urls: set[str] = set()
            symbol_filters = [
                {"scope_type": "symbol", "scope_value": scope_value, "market": market}
                for scope_value in _symbol_scope_lookup_values(code, market)
            ]
            for filters in symbol_filters + [{"scope_type": "market", "market": market}]:
                payload = service.list_items(published_days=days, page=1, page_size=limit, **filters)
                for item in payload.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "")
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    collected.append(item)
                    if len(collected) >= limit:
                        break
                if len(collected) >= limit:
                    break
            if not collected:
                return None
            lines = [f"## 本地资讯证据池（{stock_name}/{code}）"]
            for idx, item in enumerate(collected[:limit], 1):
                title = str(item.get("title") or "未命名资讯").strip()
                summary = str(item.get("summary") or "").strip()
                source = str(item.get("source") or item.get("source_name") or "local-intel").strip()
                published = str(item.get("published_at") or "").strip()
                url = str(item.get("url") or "").strip()
                meta = " / ".join(part for part in (source, published) if part)
                lines.append(f"{idx}. {title}" + (f"（{meta}）" if meta else ""))
                if summary:
                    lines.append(f"   摘要：{summary[:220]}")
                if url and not url.startswith("no-url:intel:"):
                    lines.append(f"   来源：{url}")
            return "\n".join(lines)
        except Exception as exc:
            logger.debug("Failed to read local intelligence evidence (fail-open): %s", exc)
            return None

    def _is_chip_structurally_not_supported(
        self,
        *,
        code: str,
        market: str,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> bool:
        if analysis_target is not None and analysis_target.asset_type == ParseStatus.INDEX:
            return True
        market_key = str(market or "").strip().lower()
        if market_key and market_key != "cn":
            return True
        if _is_etf_code(code):
            return True
        return False

    def _build_legacy_analysis_artifacts(
        self,
        *,
        code: str,
        stock_name: str,
        market: str,
        phase: Optional[Dict[str, Any]],
        context: Dict[str, Any],
        enhanced_context: Dict[str, Any],
        realtime_quote: Any,
        trend_result: Optional[TrendAnalysisResult],
        chip_data: Optional[ChipDistribution],
        fundamental_context: Optional[Dict[str, Any]],
        news_context: Optional[str],
        news_result_count: Optional[int],
        query_id: str,
        portfolio_context: Optional[Dict[str, Any]] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> PipelineAnalysisArtifacts:
        artifact_metadata: Dict[str, Any] = {
            "query_id": query_id,
            "trigger_source": getattr(self, "query_source", None),
        }
        if self._is_chip_structurally_not_supported(
            code=code,
            market=market,
            analysis_target=analysis_target,
        ):
            artifact_metadata["chip_not_supported"] = True
        return PipelineAnalysisArtifacts(
            code=code,
            stock_name=stock_name,
            market=market,
            phase=phase,
            base_context=context,
            enhanced_context=enhanced_context,
            realtime_quote=realtime_quote,
            trend_result=trend_result,
            chip_data=chip_data,
            fundamental_context=fundamental_context,
            news_context=news_context,
            news_result_count=news_result_count,
            metadata=artifact_metadata,
            portfolio_context=dict(portfolio_context) if isinstance(portfolio_context, dict) else None,
        )

    def _build_agent_analysis_artifacts(
        self,
        *,
        code: str,
        stock_name: str,
        market: str,
        phase: Optional[Dict[str, Any]],
        initial_context: Dict[str, Any],
        fundamental_context: Optional[Dict[str, Any]],
        query_id: str,
        base_context: Optional[Dict[str, Any]] = None,
        portfolio_context: Optional[Dict[str, Any]] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> PipelineAnalysisArtifacts:
        context_candidate = base_context
        if not isinstance(context_candidate, dict):
            context_candidate = initial_context.get("analysis_context")
        if isinstance(context_candidate, dict) and context_candidate:
            daily_context = dict(context_candidate)
            daily_context.setdefault("code", code)
            if stock_name:
                daily_context.setdefault("stock_name", stock_name)
        else:
            daily_context = {
                "code": code,
                "stock_name": stock_name,
                "data_missing": True,
                "today": {},
                "yesterday": {},
            }

        artifact_metadata: Dict[str, Any] = {
            "query_id": query_id,
            "trigger_source": getattr(self, "query_source", None),
        }
        if self._is_chip_structurally_not_supported(
            code=code,
            market=market,
            analysis_target=analysis_target,
        ):
            artifact_metadata["chip_not_supported"] = True

        return PipelineAnalysisArtifacts(
            code=code,
            stock_name=stock_name,
            market=market,
            phase=phase,
            base_context=daily_context,
            enhanced_context={},
            realtime_quote=initial_context.get("realtime_quote"),
            trend_result=initial_context.get("trend_result"),
            chip_data=initial_context.get("chip_distribution"),
            fundamental_context=fundamental_context,
            news_context=initial_context.get("news_context"),
            news_result_count=None,
            metadata=artifact_metadata,
            portfolio_context=dict(portfolio_context) if isinstance(portfolio_context, dict) else None,
        )

    def _build_analysis_context_pack_outputs(
        self,
        artifacts: PipelineAnalysisArtifacts,
        *,
        report_language: str,
        code: str,
        query_id: str,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        try:
            effective_artifacts = artifacts
            extra_meta: Dict[str, Any] = {}
            pipeline_cfg = getattr(self, "config", None)
            if not bool(getattr(pipeline_cfg, "enable_realtime_quote", True)):
                extra_meta["quote_disabled"] = True
            if not bool(getattr(pipeline_cfg, "enable_chip_distribution", True)):
                extra_meta["chip_disabled"] = True
            if extra_meta:
                merged_meta = dict(artifacts.metadata or {})
                for key, val in extra_meta.items():
                    merged_meta.setdefault(key, val)
                effective_artifacts = replace(artifacts, metadata=merged_meta)
            pack = AnalysisContextBuilder.build(effective_artifacts)
            summary = format_analysis_context_pack_prompt_section(
                pack,
                report_language=report_language,
            )
            overview = render_analysis_context_pack_overview(
                pack,
                report_language=report_language,
            )
            return summary, overview
        except Exception as exc:
            logger.warning(
                "AnalysisContextPack output generation failed for %s query_id=%s: %s",
                code,
                query_id,
                exc,
            )
            return "", None

    @staticmethod
    def _attach_candlestick_patterns(result: Any, trend_result: Any) -> None:
        """Attach validated deterministic candlestick patterns from a populated trend result."""
        from src.services.candlestick_evidence import normalize_candlestick_patterns

        if result is None:
            return
        if is_trend_result_populated(trend_result):
            patterns = normalize_candlestick_patterns(
                getattr(trend_result, "candlestick_patterns", None)
            )
        else:
            patterns = []
        result.candlestick_patterns = patterns

    @staticmethod
    def _without_runtime_prompt_context(context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Return a shallow copy without runtime-only prompt context.

        Market phase and AnalysisContextPack summaries are prompt inputs only.
        P4 stores only the separately rendered public overview at snapshot top level.
        """
        sanitized = dict(context)
        sanitized.pop("market_phase_context", None)
        sanitized.pop("portfolio_context", None)
        sanitized.pop("analysis_context_pack", None)
        sanitized.pop("analysis_context_pack_summary", None)
        sanitized.pop("analysis_memory_section", None)
        sanitized.pop("daily_market_context_summary", None)
        enhanced_context = sanitized.get("enhanced_context")
        if isinstance(enhanced_context, dict):
            enhanced_context = dict(enhanced_context)
            enhanced_context.pop("analysis_memory_section", None)
            enhanced_context.pop("daily_market_context_summary", None)
            sanitized["enhanced_context"] = enhanced_context
        return sanitized

    _without_market_phase_context = _without_runtime_prompt_context

    @staticmethod
    def _resolve_stock_market(
        code: str,
        *,
        analysis_target: Optional[AnalysisTarget] = None,
        quote: Any = None,
    ) -> Optional[str]:
        if analysis_target is not None and analysis_target.asset_type == ParseStatus.INDEX:
            exch = str(getattr(analysis_target, "exchange", "") or "").strip().upper()
            return "us" if exch == "US" else "cn"
        market = get_market_for_stock(normalize_stock_code(code))
        if market:
            return market
        from src.core.intraday_volume import resolve_agent_tool_market

        return resolve_agent_tool_market(code, analysis_target=analysis_target, quote=quote)

    @staticmethod
    def _resolve_resume_target_date(
        code: str, current_time: Optional[datetime] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> date:
        """
        Resolve the trading date used by checkpoint/resume checks.

        For index targets the market is derived from the structured target
        (``market=cn``) rather than from ``get_market_for_stock`` on the
        canonical code, which would return ``None`` for CSI indices.
        """
        market = StockAnalysisPipeline._resolve_stock_market(code, analysis_target=analysis_target)
        return get_effective_trading_date(market, current_time=current_time)

    @staticmethod
    def _drop_stale_partial_cached_bars(
        df: Optional[pd.DataFrame],
        *,
        active_session_date: Optional[date] = None,
        allow_active_session_partial: bool = False,
    ) -> Optional[pd.DataFrame]:
        """Drop leftover prior-session unclosed cached bars (and all partial bars when realtime indicators are disabled)."""
        if df is None or df.empty or "is_partial_bar" not in df.columns:
            return df
        partial_mask = df["is_partial_bar"].fillna(False).astype(bool)
        if not bool(partial_mask.any()):
            return df
        if allow_active_session_partial and active_session_date is not None and "date" in df.columns:
            from src.core.intraday_volume import normalize_daily_bar_dates

            norm_dates = normalize_daily_bar_dates(df["date"])
            same_day = norm_dates.notna() & (norm_dates.dt.date == active_session_date)
            drop_mask = partial_mask & ~same_day
        else:
            drop_mask = partial_mask
        if not bool(drop_mask.any()):
            return df
        cleaned = df.loc[~drop_mask].reset_index(drop=True)
        cleaned.attrs.update(df.attrs)
        return cleaned

    @staticmethod
    def _filter_closed_daily_bars(
        df: Optional[pd.DataFrame],
        target_date: date,
    ) -> Optional[pd.DataFrame]:
        """Keep only daily bars on or before the effective closed trading date."""
        if df is None or df.empty:
            return df
        if "date" in df.columns:
            raw_dates = df["date"]
        elif isinstance(df.index, pd.DatetimeIndex):
            raw_dates = pd.Series(df.index, index=df.index)
        else:
            return df
        try:
            parsed = pd.to_datetime(raw_dates, errors="coerce")
            if isinstance(parsed.dtype, pd.DatetimeTZDtype):
                parsed = parsed.dt.tz_localize(None)
            mask = parsed.notna() & (parsed.dt.date <= target_date)
        except (TypeError, ValueError):
            def _to_bar_date(val: Any) -> Optional[date]:
                if val is None or pd.isna(val):
                    return None
                ts = pd.to_datetime(val, errors="coerce")
                if pd.isna(ts):
                    return None
                if getattr(ts, "tzinfo", None) is not None:
                    ts = ts.tz_localize(None)
                return ts.date()

            bar_dates = [_to_bar_date(v) for v in raw_dates]
            mask = pd.Series([d is not None and d <= target_date for d in bar_dates], index=df.index)
        return df.loc[mask].copy()

    @staticmethod
    def _safe_to_dict(value: Any) -> Optional[Dict[str, Any]]:
        """
        安全转换为字典
        """
        if value is None:
            return None
        if hasattr(value, "to_dict"):
            try:
                return value.to_dict()
            except Exception:
                return None
        if hasattr(value, "__dict__"):
            try:
                return dict(value.__dict__)
            except Exception:
                return None
        return None

    def _resolve_query_source(self, query_source: Optional[str] = None) -> str:
        """
        解析请求来源。

        优先级（从高到低）：
        1. 显式传入的 query_source：调用方明确指定时优先使用，便于覆盖推断结果或兼容未来 source_message 来自非 bot 的场景
        2. 存在 source_message 时推断为 "bot"：当前约定为机器人会话上下文
        3. 存在 query_id 时推断为 "web"：Web 触发的请求会带上 query_id
        4. 默认 "system"：定时任务或 CLI 等无上述上下文时

        Args:
            query_source: 调用方显式指定的来源，如 "bot" / "web" / "cli" / "system"

        Returns:
            归一化后的来源标识字符串，如 "bot" / "web" / "cli" / "system"
        """
        if query_source:
            return query_source
        if getattr(self, "source_message", None):
            return "bot"
        if getattr(self, "query_id", None):
            return "web"
        return "system"

    def _build_query_context(self, query_id: Optional[str] = None) -> Dict[str, str]:
        """
        生成用户查询关联信息
        """
        effective_query_id = query_id or self.query_id or ""

        context: Dict[str, str] = {
            "query_id": effective_query_id,
            "query_source": self.query_source or "",
        }

        if self.source_message:
            context.update({
                "requester_platform": self.source_message.platform or "",
                "requester_user_id": self.source_message.user_id or "",
                "requester_user_name": self.source_message.user_name or "",
                "requester_chat_id": self.source_message.chat_id or "",
                "requester_message_id": self.source_message.message_id or "",
                "requester_query": self.source_message.content or "",
            })

        return context

    @staticmethod
    def _captured_subject_matches(
        *,
        stock_code: str,
        query_code: str,
        asset_type: str,
        code: str,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> bool:
        candidate_code = str(stock_code or "").strip() or str(query_code or "").strip()
        if not candidate_code:
            return False

        target_parsed = analysis_target if analysis_target is not None else parse_analysis_target(code)
        is_index = target_parsed.asset_type == ParseStatus.INDEX

        captured_asset_type = str(asset_type or "").strip().lower()
        if captured_asset_type in {ParseStatus.INDEX, ParseStatus.STOCK}:
            captured_is_index = captured_asset_type == ParseStatus.INDEX
        else:
            captured_is_index = parse_analysis_target(candidate_code).asset_type == ParseStatus.INDEX

        if is_index != captured_is_index:
            return False

        if is_index:
            expected_ids = {
                str(value).strip().upper()
                for value in (
                    getattr(target_parsed, "canonical_id", None),
                    code,
                )
                if str(value or "").strip()
            }
            return candidate_code.upper() in expected_ids

        target_identity = resolve_daily_stock_identity(code)
        captured_identity = resolve_daily_stock_identity(candidate_code)
        if target_identity is not None and captured_identity is not None:
            if (
                target_identity.market != captured_identity.market
                or target_identity.normalized_code != captured_identity.normalized_code
            ):
                return False
            explicit_target_ex = StockAnalysisPipeline._explicit_cn_exchange_prefix(code)
            explicit_captured_ex = StockAnalysisPipeline._explicit_cn_exchange_prefix(candidate_code)
            if (
                explicit_target_ex is not None
                and explicit_captured_ex is not None
                and explicit_target_ex != explicit_captured_ex
            ):
                return False
            return True

        if target_identity is not None or captured_identity is not None:
            return False

        return code.strip().upper() == candidate_code.strip().upper()

    @staticmethod
    def _captured_news_matches_subject(
        captured: Any,
        *,
        code: str,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> bool:
        """Verify a captured Agent SearchResponse belongs to the currently analyzed subject."""
        if not isinstance(captured, CapturedNewsResponse):
            return False
        return StockAnalysisPipeline._captured_subject_matches(
            stock_code=captured.stock_code,
            query_code=captured.query_code,
            asset_type=captured.asset_type,
            code=code,
            analysis_target=analysis_target,
        )

    @staticmethod
    def _cf_block_has_valid_stock_flow(cf_block: Any) -> bool:
        if not isinstance(cf_block, dict) or not cf_block:
            return False
        cf_status = str(cf_block.get("status") or "").strip().lower()
        if "data" in cf_block:
            if cf_status not in {"ok", "available", "partial"}:
                return False
            return _has_stock_level_capital_flow(cf_block.get("data"))
        return cf_status in {"ok", "available"}

    @staticmethod
    def _recompute_fundamental_status_from_coverage(
        fundamental_ctx: Dict[str, Any],
        *,
        code: str,
    ) -> str:
        cov = fundamental_ctx.get("coverage")
        if not isinstance(cov, dict) or not cov:
            return str(fundamental_ctx.get("status") or "partial")
        values = [str(v or "").strip().lower() for v in cov.values() if str(v or "").strip()]
        if not values or all(v == "not_supported" for v in values):
            return "not_supported"
        supported = [v for v in values if v != "not_supported"]
        if supported and all(v == "failed" for v in supported):
            return "failed"
        if _is_etf_code(code) or any(v in {"failed", "partial", "missing"} for v in values):
            return "partial"
        return "ok"

    _SUBBLOCK_METADATA_KEYS = frozenset({
        "currency",
        "report_date",
        "period",
        "as_of",
        "source",
        "coverage",
        "unit",
        "date",
        "code",
        "market",
    })

    @classmethod
    def _has_non_metadata_payload(cls, data: Any) -> bool:
        if isinstance(data, dict):
            return any(
                k not in cls._SUBBLOCK_METADATA_KEYS and cls._has_non_metadata_payload(v)
                for k, v in data.items()
            )
        return DataFetcherManager._has_meaningful_payload(data)

    @classmethod
    def _subblock_adds_meaningful_data(
        cls,
        prev_b: Optional[Dict[str, Any]],
        next_b: Optional[Dict[str, Any]],
    ) -> bool:
        if not isinstance(next_b, dict):
            return False
        next_data = next_b.get("data")
        if not cls._has_non_metadata_payload(next_data):
            return False
        prev_data = prev_b.get("data") if isinstance(prev_b, dict) else None
        if not cls._has_non_metadata_payload(prev_data):
            return True
        if isinstance(prev_data, dict) and isinstance(next_data, dict):
            for k, v in next_data.items():
                if k in cls._SUBBLOCK_METADATA_KEYS or not cls._has_non_metadata_payload(v):
                    continue
                pv = prev_data.get(k)
                if not cls._has_non_metadata_payload(pv):
                    return True
                if isinstance(pv, dict) and isinstance(v, dict):
                    for sub_k, sub_v in v.items():
                        if sub_k in cls._SUBBLOCK_METADATA_KEYS:
                            continue
                        if cls._has_non_metadata_payload(sub_v) and not cls._has_non_metadata_payload(
                            pv.get(sub_k)
                        ):
                            return True
            return False
        return False

    @classmethod
    def _merge_subblock_data(
        cls,
        b_key: str,
        prev_b: Optional[Dict[str, Any]],
        next_b: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], List[str]]:
        merged_b = dict(next_b)
        prev_data = prev_b.get("data") if isinstance(prev_b, dict) else None
        next_data = next_b.get("data")
        combined: Optional[Dict[str, Any]] = None
        if isinstance(prev_data, dict) and isinstance(next_data, dict):
            combined = dict(prev_data)
            for k, v in next_data.items():
                if isinstance(combined.get(k), dict) and isinstance(v, dict):
                    sub = dict(combined[k])
                    for sub_k, sub_v in v.items():
                        if DataFetcherManager._has_meaningful_payload(sub_v) or sub_k not in sub:
                            sub[sub_k] = sub_v
                    combined[k] = sub
                elif DataFetcherManager._has_meaningful_payload(v) or k not in combined:
                    combined[k] = v
            merged_b["data"] = combined

        unresolved_prev_errs: List[str] = []
        if isinstance(prev_b, dict) and isinstance(prev_b.get("errors"), list):
            next_st = str(next_b.get("status") or "").strip().lower()
            next_errs = list(merged_b.get("errors")) if isinstance(merged_b.get("errors"), list) else []
            data_view = combined if isinstance(combined, dict) else (next_data if isinstance(next_data, dict) else {})
            rep = data_view.get("financial_report") if isinstance(data_view.get("financial_report"), dict) else {}
            div = data_view.get("dividend")
            for err in prev_b["errors"]:
                if not isinstance(err, str):
                    continue
                low = err.strip().lower()
                if low.startswith(
                    (
                        "income_stmt:",
                        "quarterly_income_stmt:",
                        "futu_adapter:financials:",
                        "financials:",
                        "financials_income:",
                        "financials_balance:",
                    )
                ):
                    if b_key == "growth":
                        if all(
                            DataFetcherManager._has_meaningful_payload(data_view.get(f))
                            for f in ("revenue_yoy", "net_profit_yoy", "gross_margin")
                        ):
                            continue
                    elif (
                        DataFetcherManager._has_meaningful_payload(rep.get("revenue"))
                        and DataFetcherManager._has_meaningful_payload(rep.get("net_profit_parent"))
                    ):
                        continue
                elif low.startswith(("cashflow:", "quarterly_cashflow:", "financials_cash_flow:")):
                    if (
                        DataFetcherManager._has_meaningful_payload(rep.get("operating_cash_flow"))
                        or DataFetcherManager._has_meaningful_payload(rep.get("cashflow"))
                        or DataFetcherManager._has_meaningful_payload(rep.get("cash_flow"))
                    ):
                        continue
                elif low.startswith(("dividends:", "dividend_window:", "futu_adapter:dividends_and_splits:")):
                    if DataFetcherManager._dividend_contract_has_values(div):
                        continue
                elif next_st in {"ok", "available"}:
                    if b_key == "earnings":
                        if (
                            DataFetcherManager._has_meaningful_payload(rep.get("revenue"))
                            and DataFetcherManager._has_meaningful_payload(rep.get("net_profit_parent"))
                        ):
                            continue
                    elif b_key == "growth":
                        if (
                            DataFetcherManager._has_meaningful_payload(data_view.get("revenue_yoy"))
                            and DataFetcherManager._has_meaningful_payload(data_view.get("net_profit_yoy"))
                        ):
                            continue
                    elif cls._subblock_adds_meaningful_data(prev_b, next_b):
                        continue
                unresolved_prev_errs.append(err)
                if err not in next_errs:
                    next_errs.append(err)
            if unresolved_prev_errs:
                merged_b["errors"] = next_errs
        return merged_b, unresolved_prev_errs

    @staticmethod
    def _is_synthetic_failed_subblock(
        sub_b: Optional[Dict[str, Any]],
        sub_status: str,
        *,
        is_capital_flow: bool = False,
    ) -> bool:
        if sub_status != "failed":
            return False
        if not isinstance(sub_b, dict):
            return True
        if DataFetcherManager._has_meaningful_payload(sub_b.get("data")):
            return False
        if is_capital_flow and _has_independent_capital_flow_evidence(sub_b, sub_status):
            return False
        raw_chain = sub_b.get("source_chain")
        if isinstance(raw_chain, list) and any(
            isinstance(step, dict)
            and str(step.get("provider") or "").strip() not in {"", "fundamental_pipeline"}
            for step in raw_chain
        ):
            return False
        return True

    def _should_replace_capital_flow_overlay_block(
        self,
        *,
        prev_cf: Optional[Dict[str, Any]],
        prev_cf_status: str,
        next_cf: Optional[Dict[str, Any]],
        next_cf_status: str,
        is_synthetic_prev_cf: bool,
    ) -> Tuple[bool, str]:
        prev_has_sf = self._cf_block_has_valid_stock_flow(prev_cf)
        next_has_sf = self._cf_block_has_valid_stock_flow(next_cf)
        if prev_has_sf:
            return False, prev_cf_status
        if next_has_sf:
            return True, "ok"
        if not next_cf_status:
            return False, prev_cf_status
        if not prev_cf_status or is_synthetic_prev_cf:
            return True, next_cf_status
        if prev_cf_status == "not_supported":
            if next_cf_status == "failed" and _has_independent_capital_flow_evidence(next_cf, next_cf_status):
                return True, "failed"
            if next_cf_status in {"partial", "ok", "available"}:
                return True, next_cf_status
        return False, prev_cf_status

    def _merge_agent_fundamental_context_overlay(
        self,
        prev_ctx: Optional[Dict[str, Any]],
        next_ctx: Dict[str, Any],
        *,
        code: str,
    ) -> Tuple[Dict[str, Any], bool]:
        """Monotonically merge per-sub-block fundamental quality without clobbering acquired blocks."""
        if not isinstance(prev_ctx, dict) or not str(prev_ctx.get("status") or "").strip():
            return dict(next_ctx), True

        subblock_keys = (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        )
        non_cf_keys = ("valuation", "growth", "earnings", "institution", "dragon_tiger", "boards")
        prev_overall = str(prev_ctx.get("status") or "").strip().lower()
        prev_cov = dict(prev_ctx.get("coverage")) if isinstance(prev_ctx.get("coverage"), dict) else {}
        next_cov = next_ctx.get("coverage") if isinstance(next_ctx.get("coverage"), dict) else {}

        prev_cf = prev_ctx.get("capital_flow") if isinstance(prev_ctx.get("capital_flow"), dict) else None
        prev_cf_status = str((prev_cf or {}).get("status") or prev_cov.get("capital_flow") or "").strip().lower()
        is_synthetic_prev_cf = (
            self._is_synthetic_failed_subblock(prev_cf, prev_cf_status, is_capital_flow=True)
            if isinstance(prev_cf, dict)
            else (
                prev_overall == "failed"
                and all(str(prev_cov.get(k) or "").strip().lower() in {"", "failed"} for k in non_cf_keys)
            )
        )

        merged = dict(prev_ctx)
        merged_cov = dict(prev_cov)
        changed = False
        rank_map = {"ok": 3, "available": 3, "partial": 2, "not_supported": 1}

        for b_key in non_cf_keys:
            prev_b = prev_ctx.get(b_key) if isinstance(prev_ctx.get(b_key), dict) else None
            next_b = next_ctx.get(b_key) if isinstance(next_ctx.get(b_key), dict) else None
            prev_b_st = str(merged_cov.get(b_key) or (prev_b or {}).get("status") or "").strip().lower()
            next_b_st = str(next_cov.get(b_key) or (next_b or {}).get("status") or "").strip().lower()
            if not next_b_st:
                continue

            prev_rank = rank_map.get(prev_b_st, 0)
            next_rank = rank_map.get(next_b_st, 0)
            should_upgrade = False
            candidate_b: Optional[Dict[str, Any]] = dict(next_b) if isinstance(next_b, dict) else None
            effective_next_st = next_b_st
            is_synthetic_prev_b = (
                self._is_synthetic_failed_subblock(prev_b, prev_b_st)
                if isinstance(prev_b, dict)
                else (
                    prev_b_st == "failed"
                    and prev_overall == "failed"
                    and all(str(prev_cov.get(k) or "").strip().lower() in {"", "failed"} for k in non_cf_keys)
                )
            )
            if next_b_st == "not_supported":
                should_upgrade = not prev_b_st or is_synthetic_prev_b
            elif prev_b_st == "partial" and next_b_st in {"partial", "ok", "available"} and isinstance(prev_b, dict) and isinstance(next_b, dict):
                merged_cand, unresolved_errs = self._merge_subblock_data(b_key, prev_b, next_b)
                candidate_b = merged_cand
                if unresolved_errs:
                    effective_next_st = "partial"
                    candidate_b["status"] = "partial"
                    if not _has_timeout_error_marker(next_b.get("errors")) and self._subblock_adds_meaningful_data(
                        prev_b, next_b
                    ):
                        should_upgrade = True
                elif next_rank > prev_rank or (
                    not _has_timeout_error_marker(next_b.get("errors"))
                    and self._subblock_adds_meaningful_data(prev_b, next_b)
                ):
                    should_upgrade = True
            elif next_rank > prev_rank:
                if (
                    next_b_st == "partial"
                    and isinstance(prev_b, dict)
                    and self._has_non_metadata_payload(prev_b.get("data"))
                    and not (isinstance(next_b, dict) and self._has_non_metadata_payload(next_b.get("data")))
                ):
                    should_upgrade = False
                else:
                    should_upgrade = True

            if should_upgrade:
                if isinstance(candidate_b, dict):
                    merged[b_key] = candidate_b
                merged_cov[b_key] = effective_next_st
                changed = True

        next_cf = next_ctx.get("capital_flow") if isinstance(next_ctx.get("capital_flow"), dict) else None
        next_cf_status = str((next_cf or {}).get("status") or next_cov.get("capital_flow") or "").strip().lower()
        replace_cf, resolved_cf_cov = self._should_replace_capital_flow_overlay_block(
            prev_cf=prev_cf,
            prev_cf_status=prev_cf_status,
            next_cf=next_cf,
            next_cf_status=next_cf_status,
            is_synthetic_prev_cf=is_synthetic_prev_cf,
        )
        if replace_cf:
            if isinstance(next_cf, dict):
                merged["capital_flow"] = dict(next_cf)
            if resolved_cf_cov:
                merged_cov["capital_flow"] = resolved_cf_cov
            changed = True

        if not merged.get("belong_boards") and isinstance(next_ctx.get("belong_boards"), list) and next_ctx["belong_boards"]:
            merged["belong_boards"] = list(next_ctx["belong_boards"])

        if not changed:
            return prev_ctx, False

        merged["coverage"] = merged_cov
        merged["status"] = self._recompute_fundamental_status_from_coverage(merged, code=code)
        has_any_subblock = any(isinstance(merged.get(b_key), dict) for b_key in subblock_keys)
        if has_any_subblock:
            rebuilt_errors: List[Any] = []
            rebuilt_chain: List[Any] = []
            for b_key in subblock_keys:
                b_val = merged.get(b_key)
                if isinstance(b_val, dict):
                    if isinstance(b_val.get("errors"), list):
                        rebuilt_errors.extend(b_val["errors"])
                    if isinstance(b_val.get("source_chain"), list):
                        rebuilt_chain.extend(b_val["source_chain"])
            merged["errors"] = rebuilt_errors
            if rebuilt_chain:
                merged["source_chain"] = rebuilt_chain
        else:
            merged["errors"] = (
                list(next_ctx.get("errors") or [])
                if merged["status"] in {"failed", "partial"}
                else []
            )
        return merged, True

    def _build_post_agent_overview_overlay(
        self,
        *,
        base_overview: Optional[Dict[str, Any]],
        captured_artifacts: List[CapturedDataArtifact],
        code: str,
        stock_name: str,
        market: Optional[str],
        phase: Optional[Dict[str, Any]],
        initial_context: Dict[str, Any],
        analysis_context: Optional[Dict[str, Any]],
        fundamental_context: Optional[Dict[str, Any]],
        portfolio_context: Optional[Dict[str, Any]],
        analysis_target: Optional[AnalysisTarget],
        report_language: str,
        query_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Derive a pure post-run display overview without mutating live decision inputs or P5 score."""
        if not captured_artifacts:
            return base_overview

        overlay_initial = dict(initial_context)
        overlay_daily = dict(analysis_context) if isinstance(analysis_context, dict) else None
        overlay_fundamental = dict(fundamental_context) if isinstance(fundamental_context, dict) else None
        refreshed = False

        for captured in captured_artifacts:
            if not isinstance(captured, CapturedDataArtifact):
                continue
            if not self._captured_subject_matches(
                stock_code=captured.stock_code,
                query_code=captured.query_code,
                asset_type=captured.asset_type,
                code=code,
                analysis_target=analysis_target,
            ):
                continue

            kind = captured.kind
            payload = captured.payload
            if kind == "realtime_quote" and not overlay_initial.get("realtime_quote") and payload is not None:
                overlay_initial["realtime_quote"] = self._safe_to_dict(payload)
                refreshed = True
            elif kind == "chip_data" and not overlay_initial.get("chip_distribution") and payload is not None:
                overlay_initial["chip_distribution"] = self._safe_to_dict(payload)
                refreshed = True
            elif (
                kind == "trend_result"
                and not is_trend_result_populated(overlay_initial.get("trend_result"))
                and is_trend_result_populated(payload)
            ):
                overlay_initial["trend_result"] = self._safe_to_dict(payload)
                refreshed = True
            elif (
                kind == "daily_bars"
                and isinstance(payload, dict)
                and not payload.get("data_missing")
                and payload.get("today")
                and (
                    not isinstance(overlay_daily, dict)
                    or bool(overlay_daily.get("data_missing"))
                    or not overlay_daily.get("today")
                    or (not overlay_daily.get("yesterday") and bool(payload.get("yesterday")))
                )
            ):
                overlay_daily = dict(payload)
                refreshed = True
            elif kind == "fundamental_context" and isinstance(payload, dict):
                merged_fund, fund_changed = self._merge_agent_fundamental_context_overlay(
                    overlay_fundamental,
                    payload,
                    code=code,
                )
                if fund_changed:
                    overlay_fundamental = merged_fund
                    overlay_initial["fundamental_context"] = overlay_fundamental
                    refreshed = True
            elif kind == "capital_flow_block" and isinstance(payload, dict):
                new_cf_status = str(payload.get("status") or "").strip().lower()
                if not new_cf_status or new_cf_status == "not_supported":
                    continue
                new_has_stock_flow = self._cf_block_has_valid_stock_flow(payload)
                if isinstance(overlay_fundamental, dict):
                    existing_cov = (
                        dict(overlay_fundamental.get("coverage"))
                        if isinstance(overlay_fundamental.get("coverage"), dict)
                        else {}
                    )
                    existing_cf = (
                        overlay_fundamental.get("capital_flow")
                        if isinstance(overlay_fundamental.get("capital_flow"), dict)
                        else None
                    )
                    existing_cf_st = str(
                        (existing_cf or {}).get("status") or existing_cov.get("capital_flow") or ""
                    ).strip().lower()
                    is_synthetic_cf = self._is_synthetic_failed_subblock(
                        existing_cf, existing_cf_st, is_capital_flow=True
                    )
                    replace_cf, _ = self._should_replace_capital_flow_overlay_block(
                        prev_cf=existing_cf,
                        prev_cf_status=existing_cf_st,
                        next_cf=payload,
                        next_cf_status=new_cf_status,
                        is_synthetic_prev_cf=is_synthetic_cf,
                    )
                    if replace_cf:
                        updated_fund = dict(overlay_fundamental)
                        updated_fund["capital_flow"] = dict(payload)
                        effective_cf_cov = (
                            "ok"
                            if new_has_stock_flow
                            else ("failed" if new_cf_status == "failed" else new_cf_status)
                        )
                        existing_cov["capital_flow"] = effective_cf_cov
                        updated_fund["coverage"] = existing_cov
                        updated_fund["status"] = self._recompute_fundamental_status_from_coverage(
                            updated_fund,
                            code=code,
                        )
                        sub_keys = (
                            "valuation",
                            "growth",
                            "earnings",
                            "institution",
                            "capital_flow",
                            "dragon_tiger",
                            "boards",
                        )
                        if any(isinstance(updated_fund.get(sk), dict) for sk in sub_keys):
                            rebuilt_cf_errs: List[Any] = []
                            for sk in sub_keys:
                                sb = updated_fund.get(sk)
                                if isinstance(sb, dict) and isinstance(sb.get("errors"), list):
                                    rebuilt_cf_errs.extend(sb["errors"])
                            updated_fund["errors"] = rebuilt_cf_errs
                        overlay_fundamental = updated_fund
                        overlay_initial["fundamental_context"] = overlay_fundamental
                        refreshed = True
                else:
                    effective_cf_cov = (
                        "ok"
                        if new_has_stock_flow
                        else ("failed" if new_cf_status == "failed" else new_cf_status)
                    )
                    overlay_fundamental = {
                        "market": market or "cn",
                        "status": "partial",
                        "coverage": {"capital_flow": effective_cf_cov},
                        "capital_flow": dict(payload),
                    }
                    overlay_initial["fundamental_context"] = overlay_fundamental
                    refreshed = True

        if not refreshed:
            return base_overview

        _, rebuilt_overview = self._build_analysis_context_pack_outputs(
            self._build_agent_analysis_artifacts(
                code=code,
                stock_name=stock_name,
                market=market,
                phase=phase,
                initial_context=overlay_initial,
                fundamental_context=overlay_fundamental,
                query_id=query_id,
                base_context=overlay_daily,
                portfolio_context=portfolio_context,
                analysis_target=analysis_target,
            ),
            report_language=report_language,
            code=code,
            query_id=query_id,
        )
        if not isinstance(rebuilt_overview, dict):
            return base_overview
        if isinstance(base_overview, dict) and "data_quality" in base_overview:
            rebuilt_overview = dict(rebuilt_overview)
            rebuilt_overview["data_quality"] = base_overview["data_quality"]
            if "warnings" in base_overview:
                rebuilt_overview["warnings"] = base_overview["warnings"]
        return rebuilt_overview

    @staticmethod
    def _portfolio_market_symbol_candidates(code: str, target_market: str) -> List[str]:
        """Return same-market bare/suffix ledger aliases for international equity positions.

        Callers MUST still enforce ``position_market == target_market`` when matching
        replayed positions so same-number cross-market holdings remain strictly isolated.
        """
        raw_upper = str(code or "").strip().upper()
        norm_upper = str(normalize_stock_code(code) or "").strip().upper()
        market_norm = str(target_market or "").strip().lower()
        candidates: List[str] = []

        def _add(value: str) -> None:
            item = str(value or "").strip().upper()
            if item and item not in candidates:
                candidates.append(item)

        suffixes_by_market = {
            "jp": (".T",),
            "kr": (".KS", ".KQ"),
            "tw": (".TW", ".TWO"),
            "au": (".AX",),
            "us": (".US",),
        }
        market_suffixes = suffixes_by_market.get(market_norm, ())
        for value in (raw_upper, norm_upper):
            if not value:
                continue
            for suffix in market_suffixes:
                if value.endswith(suffix):
                    stem = value[: -len(suffix)].strip()
                    if stem:
                        _add(stem)
        if market_norm == "us" and norm_upper and "." not in norm_upper:
            _add(f"{norm_upper}.US")
        return candidates

    @staticmethod
    def _explicit_cn_exchange_prefix(symbol: str) -> Optional[str]:
        raw = str(symbol or "").strip().upper()
        if len(raw) >= 8 and raw[:2] in {"SH", "SZ", "BJ"} and raw[2:].isdigit():
            return raw[:2]
        if len(raw) >= 8 and raw[:2] == "SS" and raw[2:].isdigit():
            return "SH"
        if "." in raw:
            base, suffix = raw.rsplit(".", 1)
            if base.isdigit() and suffix in {"SH", "SS", "SZ", "BJ"}:
                return "SH" if suffix == "SS" else suffix
        return None

    def _resolve_local_portfolio_context(
        self,
        code: str,
        *,
        current_time: Optional[datetime] = None,
        analysis_target: Optional[AnalysisTarget] = None,
    ) -> Optional[Dict[str, Any]]:
        """Auto-hydrate local open portfolio position (> 0) without external network calls."""
        if analysis_target is not None and analysis_target.asset_type == ParseStatus.INDEX:
            return None

        db = getattr(self, "db", None)
        from src.storage import DatabaseManager

        if not isinstance(db, DatabaseManager):
            return None

        try:
            from src.repositories.portfolio_repo import PortfolioRepository
            from src.services.portfolio_service import PortfolioService, make_close_lookup

            normalized_code = normalize_stock_code(code)
            target_market = (
                get_market_for_stock(normalized_code)
                or get_market_for_stock(code)
                or ""
            ).strip().lower()
            market = target_market or "cn"
            repo = PortfolioRepository(db_manager=db)
            service = PortfolioService(repo=repo)

            lookup_candidates = {
                str(item).strip().upper()
                for item in (
                    *_symbol_scope_lookup_values(code, market),
                    *service._build_symbol_filter_values(code),
                    *self._portfolio_market_symbol_candidates(code, target_market),
                )
                if str(item or "").strip()
            }
            if not lookup_candidates:
                return None

            _rows, trade_count = repo.query_trades(
                account_id=None,
                date_from=None,
                date_to=None,
                symbols=sorted(lookup_candidates),
                side=None,
                page=1,
                page_size=1,
            )
            if trade_count <= 0:
                return None

            reference_time = current_time or datetime.now().astimezone()
            resume_date = self._resolve_resume_target_date(
                code,
                current_time=reference_time,
                analysis_target=analysis_target,
            )
            as_of_date = max(reference_time.date(), resume_date)
            lookup_close = make_close_lookup(repo, as_of_date, current_time=reference_time)
            snapshot = service.get_portfolio_snapshot(
                as_of=as_of_date,
                cost_method="fifo",
                include_realtime=False,
                read_only=True,
                lookup_close=lookup_close,
            )

            normalized_targets = {
                service._normalize_symbol_for_position(candidate)
                for candidate in lookup_candidates
            }
            normalized_targets.discard("")
            explicit_code_exchange = self._explicit_cn_exchange_prefix(code)

            matches: List[Tuple[Dict[str, Any], Dict[str, Any], str, float]] = []
            for account in snapshot.get("accounts") or []:
                if not isinstance(account, dict):
                    continue
                for position in account.get("positions") or []:
                    if not isinstance(position, dict):
                        continue
                    position_market = (
                        str(position.get("market") or account.get("market") or "").strip().lower()
                    )
                    if target_market and position_market != target_market:
                        continue
                    raw_pos_symbol = str(position.get("symbol") or "")
                    position_symbol = service._normalize_symbol_for_position(raw_pos_symbol)
                    if position_symbol not in normalized_targets:
                        continue
                    explicit_pos_exchange = self._explicit_cn_exchange_prefix(raw_pos_symbol)
                    if (
                        explicit_code_exchange is not None
                        and explicit_pos_exchange is not None
                        and explicit_code_exchange != explicit_pos_exchange
                    ):
                        continue
                    try:
                        quantity = float(position.get("quantity") or 0.0)
                    except (TypeError, ValueError):
                        quantity = 0.0
                    if not math.isfinite(quantity) or quantity <= 0:
                        continue
                    matches.append((account, position, position_symbol, quantity))

            if not matches:
                return None

            matches.sort(
                key=lambda item: (
                    -item[3],
                    int(item[0].get("account_id") or 0),
                )
            )
            account, position, position_symbol, qty = matches[0]
            price_available = bool(position.get("price_available", True))
            price_source = position.get("price_source")
            price_provider = position.get("price_provider")
            price_date = position.get("price_date")
            price_stale = bool(position.get("price_stale"))
            unrealized_pnl_base = position.get("unrealized_pnl_base")
            unrealized_pnl_pct = position.get("unrealized_pnl_pct")

            if not price_available:
                fallback_symbol = normalize_stock_code(code)
                holding_market = str(position.get("market") or account.get("market") or market).strip().lower()
                close_info = lookup_close(holding_market, fallback_symbol) if fallback_symbol else None
                if close_info is not None and close_info.is_available:
                    close_price, close_date = close_info.price, close_info.price_date
                    pos_currency = str(position.get("currency") or account.get("base_currency") or "CNY")
                    base_currency = str(account.get("base_currency") or pos_currency)
                    total_cost_val = float(position.get("total_cost") or 0.0)
                    market_base, _, _ = service.convert_amount(
                        amount=qty * float(close_price),
                        from_currency=pos_currency,
                        to_currency=base_currency,
                        as_of_date=as_of_date,
                    )
                    cost_base, _, _ = service.convert_amount(
                        amount=total_cost_val,
                        from_currency=pos_currency,
                        to_currency=base_currency,
                        as_of_date=as_of_date,
                    )
                    unrealized_pnl_base = round(market_base - cost_base, 8)
                    unrealized_pnl_pct = (
                        round((market_base - cost_base) / cost_base * 100.0, 8)
                        if abs(cost_base) > 1e-8
                        else None
                    )
                    price_source = "history_close"
                    price_provider = None
                    price_date = close_date.isoformat() if close_date else None
                    price_stale = close_info.is_stale
                    price_available = True

            return {
                "account_id": account.get("account_id"),
                "account_name": account.get("account_name"),
                "symbol": position_symbol or service._normalize_symbol_for_position(code),
                "market": position.get("market"),
                "currency": position.get("currency"),
                "quantity": position.get("quantity"),
                "avg_cost": position.get("avg_cost"),
                "total_cost": position.get("total_cost"),
                "unrealized_pnl_base": unrealized_pnl_base,
                "unrealized_pnl_pct": unrealized_pnl_pct,
                "price_source": price_source,
                "price_provider": price_provider,
                "price_date": price_date,
                "price_stale": price_stale,
                "price_available": price_available,
                "cost_method": snapshot.get("cost_method") or "fifo",
            }
        except Exception as exc:
            logger.debug("[%s] Auto-hydrate local portfolio context skipped: %s", code, exc)
            return None

    def process_single_stock(
        self,
        code: str,
        skip_analysis: bool = False,
        single_stock_notify: bool = False,
        report_type: ReportType = ReportType.SIMPLE,
        analysis_query_id: Optional[str] = None,
        current_time: Optional[datetime] = None,
        force_refresh: bool = False,
        analysis_target: Optional[AnalysisTarget] = None,
        *,
        cross_asset_cutoff_at: Optional[datetime] = None,
    ) -> Optional[AnalysisResult]:
        """
        处理单只股票的完整流程

        包括：
        1. 获取数据
        2. 保存数据
        3. AI 分析
        4. 单股推送（可选，#55）

        此方法会被线程池调用，需要处理好异常

        Args:
            analysis_query_id: 查询链路关联 id
            code: 股票代码
            skip_analysis: 是否跳过 AI 分析
            single_stock_notify: 是否启用单股推送模式（每分析完一只立即推送）
            report_type: 报告类型枚举（从配置读取，Issue #119）
            current_time: 本轮运行冻结的参考时间，用于统一断点续传目标交易日判断
            force_refresh: 是否忽略可复用的本地行情缓存并重新获取
            analysis_target: 结构化分析目标（指数目标用于推导 market=cn 与能力矩阵）

        Returns:
            AnalysisResult 或 None
        """
        logger.info(f"========== Processing {code} ==========")

        from src.services.history_loader import set_frozen_target_date, reset_frozen_target_date
        frozen_td = self._resolve_resume_target_date(
            code, current_time=current_time, analysis_target=analysis_target
        )
        _proc_cfg = getattr(self, "config", None)
        enable_rt_tech = bool(
            getattr(_proc_cfg, "enable_realtime_quote", True)
            and getattr(_proc_cfg, "enable_realtime_technical_indicators", True)
        )
        if not enable_rt_tech:
            from src.core.trading_calendar import is_session_daily_bar_unclosed

            _proc_mkt = self._resolve_stock_market(
                code, analysis_target=analysis_target
            )
            _proc_now = get_market_now(_proc_mkt, current_time=current_time)
            if is_session_daily_bar_unclosed(_proc_mkt, market_now=_proc_now):
                frozen_td = min(frozen_td, _proc_now.date() - timedelta(days=1))
        token = set_frozen_target_date(frozen_td)
        effective_query_id = analysis_query_id or getattr(self, "query_id", None) or uuid.uuid4().hex
        effective_trace_id = getattr(self, "trace_id", None) or effective_query_id
        diag_token = None
        if get_current_diagnostic_context() is None:
            diag_token = activate_run_diagnostic_context(
                trace_id=effective_trace_id,
                query_id=effective_query_id,
                stock_code=code,
                trigger_source=getattr(self, "query_source", None),
            )
        try:
            self._emit_progress(12, f"{code}：正在准备分析任务")
            # Step 1: 获取并保存数据
            with _worker_stage(code, "history"):
                success, error = self.fetch_and_save_stock_data(
                    code,
                    force_refresh=force_refresh,
                    current_time=current_time,
                    analysis_target=analysis_target,
                )
            if _is_current_stock_cancelled():
                logger.warning("[%s] Cancelled due to timeout, skipping remaining analysis", code)
                return None
            
            if not success:
                logger.warning(f"[{code}] Data fetch failed: {error}")
                # ASX is fail-closed: no invented neutral rating after data failure.
                if get_market_for_stock(code) == "au":
                    return None
                # 即使获取失败，也尝试用已有数据分析
            else:
                self._emit_progress(16, f"{code}：行情数据准备完成")
            
            if get_market_for_stock(code) == "au":
                cached_rows = self.db.get_latest_data(code, days=60)
                if not cached_rows or any(getattr(row, "data_source", None) != "YfinanceFetcher" for row in cached_rows):
                    logger.error("[%s] ASX history missing or contains untrusted legacy providers; refusing analysis", code)
                    return None

            # Step 2: AI 分析
            if skip_analysis:
                logger.info(f"[{code}] Skipping AI analysis (dry-run mode)")
                return None
            
            analyze_kwargs: Dict[str, Any] = {"query_id": effective_query_id}
            if current_time is not None:
                analyze_kwargs["current_time"] = current_time
            if analysis_target is not None:
                analyze_kwargs["analysis_target"] = analysis_target
            if cross_asset_cutoff_at is not None and _supports_explicit_keyword(
                self.analyze_stock,
                "cross_asset_cutoff_at",
            ):
                analyze_kwargs["cross_asset_cutoff_at"] = cross_asset_cutoff_at
            explicit_portfolio_context = getattr(self, "portfolio_context", None)
            if not isinstance(explicit_portfolio_context, dict):
                hydrated_portfolio_context = self._resolve_local_portfolio_context(
                    code,
                    current_time=current_time,
                    analysis_target=analysis_target,
                )
                if hydrated_portfolio_context is not None and _supports_explicit_keyword(
                    self.analyze_stock,
                    "portfolio_context",
                ):
                    analyze_kwargs["portfolio_context"] = hydrated_portfolio_context
            with _worker_stage(code, "analysis"):
                result = self.analyze_stock(code, report_type, **analyze_kwargs)
            if _is_current_stock_cancelled():
                logger.warning("[%s] Cancelled due to timeout, discarding analysis result", code)
                return None
            
            if result and result.success:
                logger.info(
                    f"[{code}] Analysis completed: {result.operation_advice}, "
                    f"score {result.sentiment_score}"
                )
                
                # 单股推送模式（#55）：每分析完一只股票立即推送
                if single_stock_notify and not _is_current_stock_cancelled():
                    self._send_single_stock_notification(
                        result,
                        report_type=report_type,
                        fallback_code=code,
                    )
            elif result:
                logger.warning(
                    f"[{code}] Analysis unsuccessful: {result.error_message or 'unknown error'}"
                )
            
            return result
            
        except Exception as e:
            # 捕获所有异常，确保单股失败不影响整体
            logger.exception(f"[{code}] Unexpected error during processing: {e}")
            return None
        finally:
            reset_run_diagnostic_context(diag_token)
            reset_frozen_target_date(token)
    
    def _prefetch_batch_data(
        self,
        stock_codes: List[str],
        dry_run: bool,
        *,
        reference_time: Optional[datetime] = None,
    ) -> None:
        # Small lists are cheaper to fetch individually.
        if len(stock_codes) >= 5:
            prefetch_kwargs: Dict[str, Any] = {"days": 30}
            if reference_time is not None:
                prefetch_kwargs["end_date"] = get_effective_trading_date(
                    "cn", current_time=reference_time
                ).strftime("%Y-%m-%d")
            with _worker_stage("batch", "prefetch_history"):
                daily_prefetch_count = self.fetcher_manager.prefetch_daily_klines(
                    stock_codes, **prefetch_kwargs
                )
            if daily_prefetch_count > 0:
                logger.info(
                    "[prefetch] component=daily_kline_prefetch action=complete "
                    "provider=TickFlowFetcher cached=%d stock_count=%d",
                    daily_prefetch_count,
                    len(stock_codes),
                )
            if _is_current_stock_cancelled():
                return
            with _worker_stage("batch", "prefetch_quotes"):
                prefetch_count = self.fetcher_manager.prefetch_realtime_quotes(stock_codes)
            if prefetch_count > 0:
                logger.info("Batch prefetch enabled: cached %d realtime quotes", prefetch_count)

        # Issue #455: Skip name lookup for data-only runs.
        if not dry_run and not _is_current_stock_cancelled():
            with _worker_stage("batch", "prefetch_names"):
                self.fetcher_manager.prefetch_stock_names(stock_codes, use_bulk=False)

    def run(
        self,
        stock_codes: Optional[List[str]] = None,
        dry_run: bool = False,
        send_notification: bool = True,
        merge_notification: bool = False,
        current_time: Optional[datetime] = None,
        analysis_targets: Optional[List[AnalysisTarget]] = None,
    ) -> List[AnalysisResult]:
        """
        运行完整的分析流程

        流程：
        1. 获取待分析的股票列表
        2. 使用线程池并发处理
        3. 收集分析结果
        4. 发送通知

        Args:
            stock_codes: 股票代码列表（可选，默认使用配置中的自选股）
            dry_run: 是否仅获取数据不分析
            send_notification: 是否发送推送通知
            merge_notification: 是否合并推送（跳过本次推送，由 main 层合并个股+大盘后统一发送，Issue #190）
            current_time: 本轮运行冻结的参考时间；为空时在 run 内生成
            analysis_targets: 与 stock_codes 对齐的结构化分析目标列表（可选，指数目标用于推导 market=cn 与能力矩阵）

        Returns:
            分析结果列表
        """
        start_time = time.time()
        
        # 使用配置中的股票列表
        if stock_codes is None:
            self.config.refresh_stock_list()
            stock_codes = self.config.stock_list
        
        if not stock_codes:
            logger.error("Watchlist not configured; please set STOCK_LIST in .env")
            return []
        
        # 过滤 unsupported 目标并按 canonical identity 去重，均发生在
        # prefetch/provider 调用前；无结构化 target 的旧入口保持原行为。
        if analysis_targets is not None:
            if len(analysis_targets) != len(stock_codes):
                raise ValueError("analysis_targets must align with stock_codes")
            supported_codes = []
            supported_targets = []
            seen_identities = set()
            for code, target in zip(stock_codes, analysis_targets):
                if target is not None and target.asset_type == ParseStatus.UNSUPPORTED:
                    logger.warning(
                        "Skipping unsupported target %r (%s), no network request triggered",
                        code,
                        target.unsupported_reason or "unsupported",
                    )
                    continue
                identity = (
                    target.canonical_id
                    if target is not None and target.asset_type == ParseStatus.INDEX
                    else code
                )
                if identity in seen_identities:
                    logger.info("Skipping duplicate analysis target %s (canonical_id=%s)", code, identity)
                    continue
                seen_identities.add(identity)
                supported_codes.append(code)
                supported_targets.append(target)
            stock_codes = supported_codes
            analysis_targets = supported_targets
            if not stock_codes:
                logger.warning("All targets in batch are unsupported; no tasks to execute")
                return []

        logger.info(f"===== Starting analysis for {len(stock_codes)} stocks =====")
        logger.info(f"Stock list: {', '.join(stock_codes)}")
        logger.info(f"Concurrency: {self.max_workers}, mode: {'fetch-only' if dry_run else 'full analysis'}")

        # 冻结本轮运行的统一参考时间，避免跨市场收盘边界时同批股票使用不同目标交易日。
        resume_reference_time = current_time or datetime.now(timezone.utc)
        
        per_stock_timeout = max(
            0,
            int(getattr(self.config, "per_stock_timeout_seconds", 300) or 0),
        )
        # 单股推送模式（#55）：从配置读取
        single_stock_notify = getattr(self.config, 'single_stock_notify', False)
        # Issue #119: 从配置读取报告类型
        report_type_str = getattr(self.config, 'report_type', 'simple').lower()
        if report_type_str == 'brief':
            report_type = ReportType.BRIEF
        elif report_type_str == 'full':
            report_type = ReportType.FULL
        else:
            report_type = ReportType.SIMPLE
        # Issue #128: 从配置读取分析间隔
        analysis_delay = getattr(self.config, 'analysis_delay', 0)

        if single_stock_notify:
            logger.info(
                "Single-stock notification mode enabled: analysis runs concurrently, "
                "notifications sent serially on collection (report_type: %s)",
                report_type_str,
            )
        
        results: List[AnalysisResult] = []

        # 使用线程池并发处理，并为单只股票卡死提供有界超时隔离
        # 注意：max_workers 设置较低（默认3）以避免触发反爬
        executor = (
            _DaemonThreadStockExecutor(per_stock_timeout, self.max_workers)
            if per_stock_timeout > 0
            else ThreadPoolExecutor(max_workers=self.max_workers)
        )
        try:
            # A timed-out prefetch retains its worker until the provider returns.
            # Reserve the only scheduled slot for real analyses in serial runs.
            from src.services.runtime_scheduler import is_runtime_scheduler_child_process

            serial_schedule = self.max_workers == 1 and is_runtime_scheduler_child_process()
            if not serial_schedule and (len(stock_codes) >= 5 or not dry_run):
                if isinstance(executor, _DaemonThreadStockExecutor):
                    prefetch = executor.submit_prefetch(
                        lambda _: self._prefetch_batch_data(
                            stock_codes,
                            dry_run,
                            reference_time=resume_reference_time,
                        )
                    )
                    if prefetch is not None:
                        prefetch.result()
                else:
                    self._prefetch_batch_data(
                        stock_codes,
                        dry_run,
                        reference_time=resume_reference_time,
                    )

            future_to_code = {}
            for idx, code in enumerate(stock_codes):
                target = (
                    analysis_targets[idx]
                    if analysis_targets is not None and idx < len(analysis_targets)
                    else None
                )
                submit_kwargs = {
                    "skip_analysis": dry_run,
                    "single_stock_notify": False,
                    "report_type": report_type,
                    "analysis_query_id": uuid.uuid4().hex,
                    "current_time": resume_reference_time,
                }
                if target is not None:
                    submit_kwargs["analysis_target"] = target
                future = executor.submit(
                    self.process_single_stock,
                    code,
                    **submit_kwargs,
                )
                future_to_code[future] = code

            pending = set(future_to_code.keys())
            completed_count = 0
            while pending:
                if isinstance(executor, _DaemonThreadStockExecutor):
                    done = executor.wait_for_results(pending)
                    if not done:
                        break
                    pending.difference_update(done)
                else:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)

                for future in done:
                    completed_count += 1
                    code = future_to_code[future]
                    try:
                        result = future.result()
                        if result and result.success:
                            results.append(result)
                            if single_stock_notify and send_notification and not dry_run:
                                self._send_single_stock_notification(
                                    result,
                                    report_type=report_type,
                                    fallback_code=code,
                                )
                        elif result and not result.success:
                            logger.warning(
                                f"[{code}] Analysis result marked as failed, excluded from summary: "
                                f"{result.error_message or 'unknown reason'}"
                            )

                        # Issue #128: 分析间隔 - 在个股分析和大盘分析之间添加延迟
                        if completed_count < len(stock_codes) and analysis_delay > 0:
                            logger.debug(f"Waiting {analysis_delay}s before next stock...")
                            time.sleep(analysis_delay)

                    except Exception as e:
                        logger.error(f"[{code}] Task execution failed: {e}")

        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        # 统计
        elapsed_time = time.time() - start_time
        
        # dry-run 模式下，数据获取成功即视为成功
        if dry_run:
            # 检查哪些股票的最新可复用交易日数据已存在
            success_count = 0
            for idx, code in enumerate(stock_codes):
                target = (
                    analysis_targets[idx]
                    if analysis_targets is not None and idx < len(analysis_targets)
                    else None
                )
                if self.db.has_today_data(
                    code,
                    self._resolve_resume_target_date(
                        code,
                        current_time=resume_reference_time,
                        analysis_target=target,
                    ),
                ):
                    success_count += 1
            fail_count = len(stock_codes) - success_count
        else:
            success_count = len(results)
            fail_count = len(stock_codes) - success_count
        
        logger.info("===== Analysis completed =====")
        logger.info(f"Succeeded: {success_count}, failed: {fail_count}, elapsed: {elapsed_time:.2f}s")
        
        # 保存报告到本地文件（无论是否推送通知都保存）
        if results and not dry_run:
            self._save_local_report(results, report_type)

        # 发送通知（单股推送模式下跳过汇总推送，避免重复）
        if results and send_notification and not dry_run:
            if single_stock_notify:
                # 单股推送模式：只保存汇总报告，不再重复推送
                logger.info("Single-stock notification mode: skipping summary push, saving report locally only")
                self._send_notifications(results, report_type, skip_push=True)
            elif merge_notification:
                # 合并模式（Issue #190）：仅保存，不推送，由 main 层合并个股+大盘后统一发送
                logger.info("Merge notification mode: skipping push here, will send combined with market review")
                self._send_notifications(results, report_type, skip_push=True)
            else:
                self._send_notifications(results, report_type)
        
        return results

    def _send_single_stock_notification(
        self,
        result: AnalysisResult,
        report_type: ReportType = ReportType.SIMPLE,
        fallback_code: Optional[str] = None,
    ) -> None:
        """发送单股通知，供直接单股入口和批量串行推送共用。"""
        stock_code = getattr(result, "code", None) or fallback_code or "unknown"
        notify_lock = getattr(self, "_single_stock_notify_lock", None)
        if notify_lock is None:
            with _SINGLE_STOCK_NOTIFY_LOCK_INIT_GUARD:
                notify_lock = getattr(self, "_single_stock_notify_lock", None)
                if notify_lock is None:
                    notify_lock = threading.Lock()
                    setattr(self, "_single_stock_notify_lock", notify_lock)

        with notify_lock:
            try:
                if report_type == ReportType.FULL:
                    report_content = self.notifier.generate_dashboard_report([result])
                    logger.info(f"[{stock_code}] Using full report format")
                elif report_type == ReportType.BRIEF:
                    report_content = self.notifier.generate_brief_report([result])
                    logger.info(f"[{stock_code}] Using brief report format")
                else:
                    report_content = self.notifier.generate_single_stock_report(result)
                    logger.info(f"[{stock_code}] Using simple report format")

                save_report = getattr(self.notifier, "save_report_to_file", None)
                if callable(save_report):
                    try:
                        date_str = datetime.now().strftime('%Y%m%d')
                        filename = f"report_{date_str}_{stock_code}.md"
                        filepath = save_report(report_content, filename=filename)
                        logger.info(f"[{stock_code}] Single-stock report saved locally: {filepath}")
                    except Exception as exc:
                        logger.warning(f"[{stock_code}] Failed to save single-stock report: {exc}")

                if not self.notifier.is_available():
                    notification_run = self._build_notification_run_snapshot(
                        channel="report",
                        status="not_configured",
                        success=False,
                        attempts=0,
                    )
                    record_notification_run(
                        channel="report",
                        status="not_configured",
                        success=False,
                        attempts=0,
                    )
                    self._refresh_saved_diagnostic_snapshot(
                        result=result,
                        fallback_code=fallback_code,
                        notification_run=notification_run,
                    )
                    return

                send_kwargs: Dict[str, Any] = {
                    "email_stock_codes": [stock_code],
                    "route_type": "report",
                    "severity": "info",
                    "dedup_key": f"report:single:{stock_code}:{report_type.value}",
                    "cooldown_key": f"report:single:{stock_code}:{report_type.value}",
                }
                if _supports_explicit_keyword(self.notifier.send, "structured_payload"):
                    send_kwargs["structured_payload"] = _share_image_payload(result)
                if _supports_explicit_keyword(self.notifier.send, "viewmodel"):
                    vm_builder = getattr(self.notifier, "build_report_viewmodel", None)
                    if callable(vm_builder):
                        try:
                            send_kwargs["viewmodel"] = vm_builder(
                                [result],
                                summary_only=bool(
                                    getattr(self.notifier, "_report_summary_only", False)
                                    or (report_type == ReportType.BRIEF)
                                ),
                                markdown_fallback=report_content,
                            )
                        except Exception as vm_exc:
                            logger.warning(
                                "[%s] Failed to build single-stock report ViewModel; falling back to Markdown: %s",
                                stock_code,
                                vm_exc,
                            )
                sent = self.notifier.send(report_content, **send_kwargs)
                notification_run = self._build_notification_run_snapshot(
                    channel="report",
                    status="success" if sent else "failed",
                    success=sent,
                )
                record_notification_run(
                    channel="report",
                    status="success" if sent else "failed",
                    success=sent,
                )
                self._refresh_saved_diagnostic_snapshot(
                    result=result,
                    fallback_code=fallback_code,
                    notification_run=notification_run,
                )
                if sent:
                    logger.info(f"[{stock_code}] Single-stock push succeeded")
                else:
                    logger.warning(f"[{stock_code}] Single-stock push failed")
            except Exception as e:
                notification_run = self._build_notification_run_snapshot(
                    channel="report",
                    status="failed",
                    success=False,
                    error_message=e,
                )
                record_notification_run(
                    channel="report",
                    status="failed",
                    success=False,
                    error_message=e,
                )
                self._refresh_saved_diagnostic_snapshot(
                    result=result,
                    fallback_code=fallback_code,
                    notification_run=notification_run,
                )
                logger.error(f"[{stock_code}] Single-stock push error: {e}")

    def _save_local_report(
        self,
        results: List[AnalysisResult],
        report_type: ReportType = ReportType.SIMPLE,
    ) -> Optional[str]:
        """保存分析报告到本地文件（与通知推送解耦）"""
        self._last_local_report_path = None
        self._last_local_report_error = None
        report: Optional[str] = None
        try:
            report = self._generate_aggregate_report(results, report_type)
        except Exception as e:
            self._last_local_report_error = str(e)
            logger.error("Failed to generate local report content: %s", e)
            return None

        try:
            filepath = self.notifier.save_report_to_file(report)
            if filepath:
                filepath = str(filepath)
                self._last_local_report_path = filepath
                logger.info(f"Decision dashboard daily report saved: {filepath}")
                return filepath
            self._last_local_report_error = "notifier returned empty report path"
            logger.error("Failed to save local report: notifier returned no report path")
        except Exception as e:
            self._last_local_report_error = str(e)
            logger.error(f"Failed to save local report: {e}")

        logger.warning("Attempting fallback save of aggregate report to local filesystem")
        fallback_path = self._fallback_save_report_to_file(report)
        if fallback_path:
            self._last_local_report_path = fallback_path
            self._last_local_report_error = None
            logger.warning("Fallback local report save succeeded: %s", fallback_path)
            return fallback_path
        if self._last_local_report_error is None:
            self._last_local_report_error = "fallback local report save failed"
            return None
        return None

    @staticmethod
    def _default_report_filename() -> str:
        """Build default local report filename (aligned with notifier defaults)."""
        date_str = datetime.now().strftime('%Y%m%d')
        return f"report_{date_str}.md"

    @staticmethod
    def _report_output_dir() -> Path:
        """Default report output directory (kept same as NotificationService behavior)."""
        return Path(__file__).resolve().parents[2] / 'reports'

    @classmethod
    def _fallback_save_report_to_file(
        cls,
        content: str,
        filename: Optional[str] = None,
    ) -> Optional[str]:
        """Persist report content via local filesystem as resilient fallback."""
        try:
            reports_dir = cls._report_output_dir()
            reports_dir.mkdir(parents=True, exist_ok=True)
            filename = filename or cls._default_report_filename()
            filepath = reports_dir / filename
            filepath.write_text(content, encoding='utf-8')
            logger.info("Decision dashboard daily report fallback written: %s", filepath)
            return str(filepath)
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.error("Fallback report write failed: %s", exc)
            return None

    def _send_notifications(
        self,
        results: List[AnalysisResult],
        report_type: ReportType = ReportType.SIMPLE,
        skip_push: bool = False,
    ) -> None:
        """
        发送分析结果通知
        
        生成决策仪表盘格式的报告
        
        Args:
            results: 分析结果列表
            skip_push: 是否跳过推送（仅保存到本地，用于单股推送模式）
        """
        noise_decision = None
        noise_finalized = False
        try:
            logger.info("Generating decision dashboard daily report...")
            report = self._generate_aggregate_report(results, report_type)
            
            # 跳过推送（单股推送模式 / 合并模式：报告已由 _save_local_report 保存）
            if skip_push:
                notification_run = self._build_notification_run_snapshot(
                    channel="report",
                    status="skipped",
                    success=False,
                    attempts=0,
                )
                record_notification_run(
                    channel="report",
                    status="skipped",
                    success=False,
                    attempts=0,
                )
                self._refresh_saved_diagnostic_snapshot(
                    results=results,
                    notification_run=notification_run,
                )
                return
            
            # 推送通知
            if self.notifier.is_available():
                channels = self.notifier.get_available_channels()
                channels = self.notifier.get_channels_for_route("report", channels=channels)

                def _send_channel_safely(
                    channel_label: str,
                    send_func: Callable[[], bool],
                ) -> tuple[bool, Optional[Exception]]:
                    try:
                        return bool(send_func()), None
                    except Exception as e:
                        logger.exception(
                            "Notification channel %s raised an error, continuing with remaining channels: %s",
                            channel_label,
                            e,
                        )
                        return False, e

                def _record_channel_result(
                    channel_label: str,
                    success: bool,
                    error_message: Optional[Exception] = None,
                    target_results: Optional[List[AnalysisResult]] = None,
                ) -> None:
                    notification_run = self._build_notification_run_snapshot(
                        channel=channel_label,
                        status="success" if success else "failed",
                        success=success,
                        error_message=error_message,
                    )
                    record_notification_run(
                        channel=channel_label,
                        status="success" if success else "failed",
                        success=success,
                        error_message=error_message,
                    )
                    self._refresh_saved_diagnostic_snapshot(
                        results=results if target_results is None else target_results,
                        notification_run=notification_run,
                    )

                send_context = self.notifier.send_to_context(report)
                if send_context:
                    _record_channel_result("__context__", True)

                should_broadcast_static = True
                should_broadcast_static_func = getattr(
                    self.notifier,
                    "should_broadcast_static_channels",
                    None,
                )
                if callable(should_broadcast_static_func):
                    should_broadcast_static = bool(should_broadcast_static_func())
                if not should_broadcast_static:
                    if not send_context:
                        _record_channel_result("__context__", False)
                    if send_context:
                        logger.info("Decision dashboard push succeeded")
                    else:
                        logger.warning("Decision dashboard push failed")
                    logger.info("Interactive context-reply mode: skipped static notification channels")
                    return

                if channels and hasattr(self.notifier, "evaluate_noise_control"):
                    report_type_key = report_type.value if isinstance(report_type, ReportType) else str(report_type)
                    codes_key = ",".join(
                        sorted(str(getattr(result, "code", "") or "") for result in results)
                    )
                    noise_key = f"report:aggregate:{report_type_key}:{codes_key}"
                    noise_decision = self.notifier.evaluate_noise_control(
                        report,
                        route_type="report",
                        severity="info",
                        dedup_key=noise_key,
                        cooldown_key=noise_key,
                    )
                    if not noise_decision.should_send:
                        notification_run = self._build_notification_run_snapshot(
                            channel="report",
                            status="skipped",
                            success=False,
                            attempts=0,
                        )
                        record_notification_run(
                            channel="report",
                            status="skipped",
                            success=False,
                            attempts=0,
                        )
                        self._refresh_saved_diagnostic_snapshot(
                            results=results,
                            notification_run=notification_run,
                        )
                        logger.info(noise_decision.message)
                        return

                # Issue #455: Markdown 转图片（与 notification.send 逻辑一致）
                from src.md2img import markdown_to_image

                channels_needing_image = {
                    ch for ch in channels
                    if ch.value in self.notifier._markdown_to_image_channels
                    and ch not in {NotificationChannel.NTFY, NotificationChannel.GOTIFY}
                }
                non_wechat_channels_needing_image = {
                    ch for ch in channels_needing_image if ch != NotificationChannel.WECHAT
                }
                single_share_payload = (
                    _share_image_payload(results[0]) if len(results) == 1 else None
                )

                def _get_md2img_hint() -> str:
                    try:
                        engine = getattr(get_config(), "md2img_engine", "wkhtmltoimage")
                    except Exception:
                        engine = "wkhtmltoimage"
                    return (
                        "npm i -g markdown-to-file" if engine == "markdown-to-file"
                        else "wkhtmltopdf (apt install wkhtmltopdf / brew install wkhtmltopdf)"
                    )

                image_bytes = None
                if non_wechat_channels_needing_image:
                    image_kwargs: Dict[str, Any] = {
                        "max_chars": self.notifier._markdown_to_image_max_chars,
                    }
                    if single_share_payload is not None:
                        image_kwargs["structured_payload"] = single_share_payload
                    image_bytes = markdown_to_image(report, **image_kwargs)
                    if image_bytes:
                        logger.info(
                            "Markdown converted to image; sending image to %s",
                            [ch.value for ch in non_wechat_channels_needing_image],
                        )
                    else:
                        logger.warning(
                            "Markdown-to-image conversion failed, falling back to text. "
                            "Check MARKDOWN_TO_IMAGE_CHANNELS and install %s",
                            _get_md2img_hint(),
                        )

                is_compact_report = bool(
                    getattr(self.notifier, "_report_summary_only", False)
                    or (report_type == ReportType.BRIEF)
                )
                vm_builder = getattr(self.notifier, "build_report_viewmodel", None)
                batch_viewmodel = None
                if callable(vm_builder):
                    try:
                        batch_viewmodel = vm_builder(
                            results,
                            summary_only=is_compact_report,
                            markdown_fallback=report,
                        )
                    except Exception as vm_exc:
                        logger.warning(
                            "Failed to build batch report ViewModel; falling back to Markdown: %s",
                            vm_exc,
                        )

                # 企业微信：只发精简版（平台限制）
                wechat_success = False
                if NotificationChannel.WECHAT in channels:
                    def _send_wechat_report() -> bool:
                        if report_type == ReportType.BRIEF:
                            dashboard_content = self.notifier.generate_brief_report(results)
                        else:
                            dashboard_content = self.notifier.generate_wechat_dashboard(results)
                        logger.info(f"WeChat Work dashboard length: {len(dashboard_content)} chars")
                        logger.debug(f"WeChat Work push content:\n{dashboard_content}")
                        wechat_image_bytes = None
                        if NotificationChannel.WECHAT in channels_needing_image:
                            wechat_image_kwargs: Dict[str, Any] = {
                                "max_chars": self.notifier._markdown_to_image_max_chars,
                            }
                            if single_share_payload is not None:
                                wechat_image_kwargs["structured_payload"] = single_share_payload
                            wechat_image_bytes = markdown_to_image(
                                dashboard_content,
                                **wechat_image_kwargs,
                            )
                            if wechat_image_bytes is None:
                                logger.warning(
                                    "WeChat Work Markdown-to-image conversion failed, falling back to text. "
                                    "Check MARKDOWN_TO_IMAGE_CHANNELS and install %s",
                                    _get_md2img_hint(),
                                )
                        use_image = self.notifier._should_use_image_for_channel(
                            NotificationChannel.WECHAT, wechat_image_bytes
                        )
                        if use_image:
                            return self.notifier._send_wechat_image(wechat_image_bytes)
                        if (
                            batch_viewmodel is not None
                            and _supports_explicit_keyword(self.notifier.send_to_wechat, "viewmodel")
                        ):
                            return self.notifier.send_to_wechat(
                                dashboard_content,
                                viewmodel=batch_viewmodel,
                            )
                        return self.notifier.send_to_wechat(dashboard_content)

                    wechat_success, wechat_error = _send_channel_safely(
                        NotificationChannel.WECHAT.value,
                        _send_wechat_report,
                    )
                    _record_channel_result(
                        NotificationChannel.WECHAT.value,
                        wechat_success,
                        wechat_error,
                    )

                # 其他渠道：发完整报告（避免自定义 Webhook 被 wechat 截断逻辑污染）
                non_wechat_success = False
                stock_email_groups = getattr(self.config, 'stock_email_groups', []) or []
                for channel in channels:
                    if channel == NotificationChannel.WECHAT:
                        continue
                    if channel == NotificationChannel.FEISHU:
                        def _send_feishu_report() -> bool:
                            if getattr(self.notifier, "_feishu_send_as_file", False):
                                date_str = datetime.now().strftime('%Y%m%d')
                                filepath = self.notifier.save_report_to_file(
                                    strip_hidden_markdown_metadata(report).strip(),
                                    filename=f"dashboard_{date_str}.md",
                                )
                                return self.notifier.send_feishu_file(filepath)
                            if (
                                batch_viewmodel is not None
                                and _supports_explicit_keyword(self.notifier.send_to_feishu, "viewmodel")
                            ):
                                return self.notifier.send_to_feishu(report, viewmodel=batch_viewmodel)
                            return self.notifier.send_to_feishu(report)

                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            _send_feishu_report,
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.TELEGRAM:
                        def _send_telegram_report() -> bool:
                            use_image = self.notifier._should_use_image_for_channel(
                                channel, image_bytes
                            )
                            if use_image:
                                return self.notifier._send_telegram_photo(image_bytes)
                            if (
                                batch_viewmodel is not None
                                and _supports_explicit_keyword(self.notifier.send_to_telegram, "viewmodel")
                            ):
                                return self.notifier.send_to_telegram(report, viewmodel=batch_viewmodel)
                            return self.notifier.send_to_telegram(report)

                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            _send_telegram_report,
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.EMAIL:
                        if stock_email_groups:
                            code_to_emails: Dict[str, Optional[List[str]]] = {}
                            for r in results:
                                if r.code not in code_to_emails:
                                    canonical = normalize_stock_code(r.code)
                                    emails = []
                                    for stocks, emails_list in stock_email_groups:
                                        if canonical in stocks:
                                            emails.extend(emails_list)
                                    code_to_emails[r.code] = list(dict.fromkeys(emails)) if emails else None
                            emails_to_results: Dict[Optional[Tuple], List] = defaultdict(list)
                            for r in results:
                                recs = code_to_emails.get(r.code)
                                key = tuple(recs) if recs else None
                                emails_to_results[key].append(r)
                            for key, group_results in emails_to_results.items():
                                receivers = list(key) if key is not None else None

                                def _send_email_group(
                                    group_results=group_results,
                                    receivers=receivers,
                                ) -> bool:
                                    grp_report = self._generate_aggregate_report(group_results, report_type)
                                    grp_image_bytes = None
                                    if channel.value in self.notifier._markdown_to_image_channels:
                                        group_payload = (
                                            _share_image_payload(group_results[0])
                                            if len(group_results) == 1
                                            else None
                                        )
                                        group_image_kwargs: Dict[str, Any] = {
                                            "max_chars": self.notifier._markdown_to_image_max_chars,
                                        }
                                        if group_payload is not None:
                                            group_image_kwargs["structured_payload"] = group_payload
                                        grp_image_bytes = markdown_to_image(
                                            grp_report,
                                            **group_image_kwargs,
                                        )
                                    use_image = self.notifier._should_use_image_for_channel(
                                        channel, grp_image_bytes
                                    )
                                    if use_image:
                                        return self.notifier._send_email_with_inline_image(
                                            grp_image_bytes, receivers=receivers
                                        )
                                    grp_viewmodel = None
                                    if callable(vm_builder) and _supports_explicit_keyword(
                                        self.notifier.send_to_email, "viewmodel"
                                    ):
                                        try:
                                            grp_viewmodel = vm_builder(
                                                group_results,
                                                summary_only=is_compact_report,
                                                markdown_fallback=grp_report,
                                            )
                                        except Exception as vm_exc:
                                            logger.warning(
                                                "Failed to build email-group report ViewModel; falling back to Markdown: %s",
                                                vm_exc,
                                            )
                                    if grp_viewmodel is not None:
                                        return self.notifier.send_to_email(
                                            strip_hidden_markdown_metadata(grp_report).strip(),
                                            receivers=receivers,
                                            viewmodel=grp_viewmodel,
                                        )
                                    return self.notifier.send_to_email(
                                        strip_hidden_markdown_metadata(grp_report).strip(),
                                        receivers=receivers,
                                    )

                                email_label = (
                                    f"{channel.value}:{','.join(receivers)}"
                                    if receivers else f"{channel.value}:default"
                                )
                                channel_success, channel_error = _send_channel_safely(
                                    email_label,
                                    _send_email_group,
                                )
                                non_wechat_success = channel_success or non_wechat_success
                                _record_channel_result(
                                    email_label,
                                    channel_success,
                                    channel_error,
                                    target_results=group_results,
                                )
                        else:
                            def _send_email_report() -> bool:
                                use_image = self.notifier._should_use_image_for_channel(
                                    channel, image_bytes
                                )
                                if use_image:
                                    return self.notifier._send_email_with_inline_image(image_bytes)
                                if (
                                    batch_viewmodel is not None
                                    and _supports_explicit_keyword(self.notifier.send_to_email, "viewmodel")
                                ):
                                    return self.notifier.send_to_email(
                                        strip_hidden_markdown_metadata(report).strip(),
                                        viewmodel=batch_viewmodel,
                                    )
                                return self.notifier.send_to_email(
                                    strip_hidden_markdown_metadata(report).strip()
                                )

                            channel_success, channel_error = _send_channel_safely(
                                channel.value,
                                _send_email_report,
                            )
                            non_wechat_success = channel_success or non_wechat_success
                            _record_channel_result(
                                channel.value,
                                channel_success,
                                channel_error,
                            )
                    elif channel == NotificationChannel.CUSTOM:
                        def _send_custom_report() -> bool:
                            use_image = self.notifier._should_use_image_for_channel(
                                channel, image_bytes
                            )
                            if use_image:
                                return self.notifier._send_custom_webhook_image(
                                    image_bytes, fallback_content=report
                                )
                            return self.notifier.send_to_custom(report)

                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            _send_custom_report,
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.PUSHPLUS:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_pushplus(
                                report,
                                viewmodel=batch_viewmodel,
                            ) if batch_viewmodel is not None and _supports_explicit_keyword(
                                self.notifier.send_to_pushplus, "viewmodel"
                            ) else self.notifier.send_to_pushplus(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.SERVERCHAN3:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_serverchan3(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.DISCORD:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_discord(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.PUSHOVER:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_pushover(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.NTFY:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_ntfy(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.GOTIFY:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_gotify(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.ASTRBOT:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_astrbot(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.WECOM_AIBOT:
                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            lambda: self.notifier.send_to_wecom_aibot_chat(
                                report,
                                viewmodel=batch_viewmodel,
                            ) if batch_viewmodel is not None and _supports_explicit_keyword(
                                self.notifier.send_to_wecom_aibot_chat, "viewmodel"
                            ) else self.notifier.send_to_wecom_aibot_chat(report),
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    elif channel == NotificationChannel.SLACK:
                        def _send_slack_report() -> bool:
                            use_image = self.notifier._should_use_image_for_channel(
                                channel, image_bytes
                            )
                            if use_image and self.notifier._slack_bot_token and self.notifier._slack_channel_id:
                                return self.notifier._send_slack_image(
                                    image_bytes, fallback_content=report
                                )
                            return self.notifier.send_to_slack(report)

                        channel_success, channel_error = _send_channel_safely(
                            channel.value,
                            _send_slack_report,
                        )
                        non_wechat_success = channel_success or non_wechat_success
                        _record_channel_result(
                            channel.value,
                            channel_success,
                            channel_error,
                        )
                    else:
                        logger.warning(f"Unknown notification channel: {channel}")

                has_targeted_channels = bool(channels)
                success = wechat_success or non_wechat_success or send_context
                if (
                    (wechat_success or non_wechat_success)
                    and noise_decision is not None
                    and hasattr(self.notifier, "record_noise_control")
                ):
                    self.notifier.record_noise_control(noise_decision)
                    noise_finalized = True
                elif (
                    noise_decision is not None
                    and hasattr(self.notifier, "release_noise_control")
                ):
                    self.notifier.release_noise_control(noise_decision)
                    noise_finalized = True
                if success:
                    logger.info("Decision dashboard push succeeded")
                else:
                    logger.warning("Decision dashboard push failed")
                if not has_targeted_channels and not send_context:
                    channel_label = ",".join(channel.value for channel in channels) or "report"
                    notification_run = self._build_notification_run_snapshot(
                        channel=channel_label,
                        status="success" if success else "failed",
                        success=success,
                    )
                    record_notification_run(
                        channel=channel_label,
                        status="success" if success else "failed",
                        success=success,
                    )
                    self._refresh_saved_diagnostic_snapshot(
                        results=results,
                        notification_run=notification_run,
                    )
            else:
                notification_run = self._build_notification_run_snapshot(
                    channel="report",
                    status="not_configured",
                    success=False,
                    attempts=0,
                )
                record_notification_run(
                    channel="report",
                    status="not_configured",
                    success=False,
                    attempts=0,
                )
                self._refresh_saved_diagnostic_snapshot(
                    results=results,
                    notification_run=notification_run,
                )
                logger.info("No notification channels configured, skipping push")
                
        except Exception as e:
            notification_run = self._build_notification_run_snapshot(
                channel="report",
                status="failed",
                success=False,
                error_message=e,
            )
            record_notification_run(
                channel="report",
                status="failed",
                success=False,
                error_message=e,
            )
            self._refresh_saved_diagnostic_snapshot(
                results=results,
                notification_run=notification_run,
            )
            if (
                noise_decision is not None
                and not noise_finalized
                and hasattr(self.notifier, "release_noise_control")
            ):
                self.notifier.release_noise_control(noise_decision)
            import traceback
            logger.error(f"Failed to send notification: {e}\n{traceback.format_exc()}")

    def _generate_aggregate_report(
        self,
        results: List[AnalysisResult],
        report_type: ReportType,
    ) -> str:
        """Generate aggregate report with backward-compatible notifier fallback."""
        generator = getattr(self.notifier, "generate_aggregate_report", None)
        if callable(generator):
            return generator(results, report_type)
        if report_type == ReportType.BRIEF and hasattr(self.notifier, "generate_brief_report"):
            return self.notifier.generate_brief_report(results)
        return self.notifier.generate_dashboard_report(results)
