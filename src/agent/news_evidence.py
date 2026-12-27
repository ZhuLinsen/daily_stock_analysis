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

import json
import logging
from datetime import date
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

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

    def __init__(self, *, matches: Optional[Callable[[CapturedNewsResponse], bool]] = None,
                 window_days: int = 3) -> None:
        self._matches = matches
        self._window_days = window_days if type(window_days) is int and window_days > 0 else 3
        self._summaries_in_prompt = False
        self._lock = threading.Lock()
        self._total = 0
        self._stage_hits = 0
        self._news_opinions: List[tuple[Any, list[CapturedNewsResponse]]] = []
        self._covered: set[int] = set()
        self._in_decision = False
        self._search_failed = False
        self._searched = False
        self._captured_responses: List[CapturedNewsResponse] = []

    def record(self, count: int, *, failed: bool = False) -> None:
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
        with self._lock:
            self._searched |= other_searched
            self._search_failed |= other_failed
            self._total += other_total
            self._captured_responses.extend(other_responses)

    def finish_stage(self, stage: "NewsEvidenceAccumulator", opinion: Any) -> None:
        """Retain searches even if a stage failed, but only trace opinions it produced."""
        self.merge_from(stage)
        hits = stage.total
        if hits:
            captures = stage.captured_responses
            with self._lock:
                self._stage_hits += hits
                if opinion is not None:
                    self._news_opinions.append((opinion, captures))

    def observe_decision_inputs(self, opinions: List[Any]) -> None:
        # Match actual objects, never stage names, counts or model-authored strings.
        with self._lock:
            self._in_decision = False
            self._covered.clear()
            for candidate, captures in self._news_opinions:
                if not any(item is candidate for item in opinions):
                    continue
                intel = getattr(candidate, "agent_name", None) == "intel"
                if intel and not str(getattr(candidate, "reasoning", "") or "").strip():
                    continue
                self._in_decision = True
                # An empty/default opinion or unrelated technical judgment must
                # never suppress evidence from a failed news stage.
                raw = getattr(candidate, "raw_data", None)
                events = raw.get("key_news") if isinstance(raw, dict) else None
                if (intel and isinstance(events, list)
                        and any(isinstance(e, dict) and isinstance(e.get("title"), str)
                                and e["title"].strip() for e in events)):
                    self._covered.update(id(c) for c in captures)

    def decision_news(self) -> str:
        """Give the final model dated evidence even if no specialist opinion survived."""
        from src.search_service import SearchService

        if self._matches is None:
            return ""
        today = date.today()
        selected = {}
        with self._lock:
            covered = self._covered.copy()
        priority = {"risk_check": 0, "announcements": 1, "earnings": 2, "latest_news": 3}
        for captured in self.captured_responses:
            if not self._matches(captured):
                continue
            for rank, item in enumerate(captured.response.results):
                published = SearchService._normalize_news_publish_date(getattr(item, "published_date", None))
                if published is None or not 0 <= (today - published).days < self._window_days:
                    continue
                title = " ".join(str(getattr(item, "title", "") or "").split())[:140]
                snippet = " ".join(str(getattr(item, "snippet", "") or "").split())[:280]
                if not title or not snippet:
                    continue
                key = (published, SearchService._dedup_title_key(title))
                # Interleave dimensions so all first-ranked hits precede the next round.
                order = (id(captured) in covered, rank, priority.get(captured.dimension, 4), -len(snippet))
                if key in selected and selected[key][0] <= order:
                    continue
                selected[key] = (order, {
                    "date": published.isoformat(), "title": title, "summary": snippet,
                    "source": str(getattr(item, "source", "") or "")[:64],
                })

        # A surviving intel assessment already includes its key events. Keep only
        # a few dated references for it. Missing assessments get the budget first.
        rows = []
        remaining = 6000
        references = 0
        pending = sum(not order[0] for order, _ in selected.values())
        for order, entry in sorted(selected.values(), key=lambda pair: pair[0]):
            if order[0]:
                if references >= 3:
                    break
                entry.pop("summary")
                references += 1
            else:
                allowance = remaining // pending - len(json.dumps({**entry, "summary": ""}, ensure_ascii=False))
                limit = max(60, allowance - 1)
                if len(entry["summary"]) > limit:
                    entry["summary"] = entry["summary"][:limit - 1] + "…"
                pending -= 1
            row = json.dumps(entry, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
            if len(row) > remaining:
                continue
            rows.append(row)
            remaining -= len(row) + 1
        with self._lock:
            self._summaries_in_prompt = bool(rows)
        return "\n".join(rows)

    def analysis_status(self, tool_calls_log: List[dict]) -> str:
        """Return only bounded state, without persisting any opinion or article text."""
        with self._lock:
            if self._in_decision:
                return "opinion_in_prompt"
            if self._summaries_in_prompt:
                return "summaries_in_prompt"
            if self._total > self._stage_hits:
                return "tool_results"
            if self._stage_hits:
                return "no_opinion_in_prompt"
        reason = self.empty_search_limitation(tool_calls_log)
        return reason.removeprefix("news: ") if reason else "skipped"

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    @property
    def captured_responses(self) -> List[CapturedNewsResponse]:
        with self._lock:
            return list(self._captured_responses)

    def empty_search_limitation(self, tool_calls_log: List[dict]) -> Optional[str]:
        """Only label completed zero-hit searches as empty. Timed-out workers never merge."""
        with self._lock:
            if self._total:
                return None
            failed, searched = self._search_failed, self._searched
        for entry in tool_calls_log:
            if not isinstance(entry, dict) or entry.get("guarded") or entry.get("cached"):
                continue
            if entry.get("tool") not in ("search_stock_news", "search_comprehensive_intel"):
                continue
            if entry.get("timeout") is True:
                return "news: timeout"
        # Invalid arguments and policy blocks can fail before a search actually runs.
        if failed:
            return "news: fetch_failed"
        return "news: empty" if searched else None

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


def activate_news_evidence_scope(*, matches: Optional[Callable[[CapturedNewsResponse], bool]] = None,
                                 window_days: int = 3) -> Token:
    """开启一次 Agent 运行的证据作用域，返回重置令牌。"""
    return _CURRENT_ACCUMULATOR.set(NewsEvidenceAccumulator(matches=matches, window_days=window_days))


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


def record_news_evidence(count: int, *, failed: bool = False) -> None:
    """供 Agent 搜索工具调用。

    没有活动作用域时静默忽略：非 Agent 路径自己直接维护计数，工具也可能在
    Agent 分析之外被调用（例如报告页的后续资讯检索），那些都不应影响本次分析的
    披露判定。
    """
    accumulator = _CURRENT_ACCUMULATOR.get()
    if accumulator is None:
        return
    accumulator.record(count, failed=failed)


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
