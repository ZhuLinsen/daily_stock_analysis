# -*- coding: utf-8 -*-
"""Agent 运行期实际消费的新闻证据计数。

empty-news disclosure 必须反映「本次分析真正用到的新闻证据」。Agent 模式下情报
由 Agent 自己调用搜索工具取得，因此计数只能来自这些工具的真实返回，不能用分析
结束后补打的一次 `search_stock_news()` 代替：那次补查与 Agent 消费的证据无关，
两个方向都会失真——Agent 明明用了新闻却因补查失败而被标成「未纳入新闻面证据」，
或 Agent 没拿到新闻却因补查有结果而被错误地不提示。

用法：pipeline 在 `executor.run()` 前后开启并读取作用域；搜索工具在返回结果时
记录本次真正交给 Agent 的条数。工具在 ThreadPoolExecutor 中执行，
`src/agent/runner.py` 通过 `contextvars.copy_context()` 提交任务，因此 ContextVar
中的**可变**累加器在工作线程与父线程之间是同一个对象，工具线程里的累加对
pipeline 可见。请勿把它换成保存不可变值的 ContextVar，那样父线程读不到。
"""

from __future__ import annotations

import logging
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, List, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CapturedNewsResponse:
    """Captured Agent search response bound to its normalized stock identity."""

    dimension: str
    response: Any
    stock_code: str = ""
    query_code: str = ""
    asset_type: str = ""


class NewsEvidenceAccumulator:
    """线程安全地累计 Agent 本次分析实际消费的新闻条数与搜索结果。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total = 0
        self._search_failed = False
        self._search_succeeded = False
        self._searched = False
        self._captured_responses: List[CapturedNewsResponse] = []

    def record(self, count: int, *, failed: bool = False, succeeded: bool = False) -> None:
        """记录一次搜索工具真实返回的条数；零命中也必须记录（记 0）。"""
        try:
            value = int(count)
        except (TypeError, ValueError):
            value = 0
        if value < 0:
            value = 0
        with self._lock:
            self._total += value
            self._searched = True
            self._search_failed |= failed
            self._search_succeeded |= succeeded

    def record_response(
        self,
        dimension: str,
        response: Any,
        *,
        stock_code: str = "",
        query_code: str = "",
        asset_type: str = "",
    ) -> None:
        """记录一次搜索工具真实返回的 SearchResponse（绑定规范化标的身份），供分析后落库复用。"""
        if not response or not getattr(response, "success", False):
            return
        results = getattr(response, "results", None)
        if not results:
            return
        dim = str(dimension or "latest_news").strip() or "latest_news"
        norm_stock = str(stock_code or "").strip()
        norm_query = str(query_code or "").strip()
        norm_asset_type = str(asset_type or "").strip().lower()
        with self._lock:
            self._captured_responses.append(
                CapturedNewsResponse(
                    dimension=dim,
                    response=response,
                    stock_code=norm_stock,
                    query_code=norm_query,
                    asset_type=norm_asset_type,
                )
            )

    def merge_from(self, other: "NewsEvidenceAccumulator") -> None:
        """Merge staged evidence from a completed, non-timed-out tool call."""
        with other._lock:
            other_total = other._total
            other_responses = list(other._captured_responses)
            other_searched = other._searched
            other_failed = other._search_failed
            other_succeeded = other._search_succeeded
        with self._lock:
            self._searched |= other_searched
            self._search_failed |= other_failed
            self._search_succeeded |= other_succeeded
            self._total += other_total
            self._captured_responses.extend(other_responses)

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    @property
    def captured_responses(self) -> List[CapturedNewsResponse]:
        with self._lock:
            return list(self._captured_responses)

    @staticmethod
    def _has_timed_out_search(tool_calls_log: List[dict]) -> bool:
        for entry in tool_calls_log:
            if not isinstance(entry, dict) or entry.get("guarded") or entry.get("cached"):
                continue
            if entry.get("tool") not in ("search_stock_news", "search_comprehensive_intel"):
                continue
            if entry.get("timeout") is True:
                return True
        return False

    def empty_search_limitation(self, tool_calls_log: List[dict]) -> Optional[str]:
        """Only label completed zero-hit searches as empty. Timed-out workers never merge."""
        with self._lock:
            if self._total:
                return None
            failed = self._search_failed
            succeeded = self._search_succeeded
            searched = self._searched
        # 任一维度/工具成功返回但零命中，按 Legacy 语义归为零命中；只有
        # 全部尝试失败（且无成功维度）才标记 fetch_failed/timeout。
        if succeeded:
            return "news: empty"
        if self._has_timed_out_search(tool_calls_log):
            return "news: timeout"
        # Invalid arguments and policy blocks can fail before a search actually runs.
        if failed:
            return "news: fetch_failed"
        return "news: empty" if searched else None

    def search_state(self, tool_calls_log: List[dict], *, search_available: bool) -> Optional[str]:
        """Summarize news search execution evidence for diagnostics.

        States: ``not_configured`` / ``retrieved`` / ``timeout`` / ``failed`` /
        ``empty`` / ``skipped``. ``None`` means no execution record is available,
        so diagnostics must not claim a search ran or was skipped.
        """
        if not search_available:
            return "not_configured"
        with self._lock:
            total = self._total
            failed = self._search_failed
            succeeded = self._search_succeeded
            searched = self._searched
        if total > 0:
            return "retrieved"
        # 任一维度/工具成功返回但零命中，按 Legacy 语义记为零命中而非失败；
        # 只有全部尝试都失败时才返回 failed。
        if succeeded:
            return "empty"
        if self._has_timed_out_search(tool_calls_log):
            return "timeout"
        if failed:
            return "failed"
        if searched:
            return "empty"
        if not tool_calls_log:
            return None
        return "skipped"

    def resolve(self, *, search_available: bool) -> Optional[int]:
        """收敛成 `news_result_count` 的三态语义。

        - 搜索渠道不可用：`None`，即未执行检索，披露「未配置搜索渠道」。
        - 渠道可用：从 `0` 起步，Agent 调用工具拿到多少算多少。

        渠道可用但 Agent 一次都没搜的情况刻意归入 `0` 而不是 `None`：此时报告
        确实没有新闻证据，但「未配置搜索渠道」是与事实相反的解释，而「未获取到
        可用的新闻面数据」在这两种子情形下都成立。
        """
        if not search_available:
            return None
        return self.total


_CURRENT_ACCUMULATOR: ContextVar[Optional[NewsEvidenceAccumulator]] = ContextVar(
    "news_evidence_accumulator",
    default=None,
)


def activate_news_evidence_scope() -> Token:
    """开启一次 Agent 运行的证据作用域，返回重置令牌。"""
    return _CURRENT_ACCUMULATOR.set(NewsEvidenceAccumulator())


def set_news_evidence_accumulator(accumulator: Optional[NewsEvidenceAccumulator]) -> Token:
    """Bind a specific NewsEvidenceAccumulator (e.g., per-tool staged accumulator)."""
    return _CURRENT_ACCUMULATOR.set(accumulator)


def get_current_news_evidence() -> Optional[NewsEvidenceAccumulator]:
    return _CURRENT_ACCUMULATOR.get()


def reset_news_evidence_scope(token: Optional[Token]) -> None:
    if token is None:
        return
    try:
        _CURRENT_ACCUMULATOR.reset(token)
    except Exception as exc:  # pragma: no cover - 防御性 fail-open
        logger.warning("news evidence scope reset failed: %s", exc)


def record_news_evidence(
    count: int,
    *,
    failed: bool = False,
    succeeded: bool = False,
) -> None:
    """供 Agent 搜索工具调用。

    没有活动作用域时静默忽略：非 Agent 路径自己直接维护计数，工具也可能在
    Agent 分析之外被调用（例如报告页的后续资讯检索），那些都不应影响本次分析的
    披露判定。
    """
    accumulator = _CURRENT_ACCUMULATOR.get()
    if accumulator is None:
        return
    accumulator.record(count, failed=failed, succeeded=succeeded)


def record_news_response(
    dimension: str,
    response: Any,
    *,
    stock_code: str = "",
    query_code: str = "",
    asset_type: str = "",
) -> None:
    """记录 Agent 搜索工具拿到的有效 SearchResponse（含标的归属），供分析结束后持久化复用。"""
    accumulator = _CURRENT_ACCUMULATOR.get()
    if accumulator is None:
        return
    accumulator.record_response(
        dimension,
        response,
        stock_code=stock_code,
        query_code=query_code,
        asset_type=asset_type,
    )
