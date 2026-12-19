# -*- coding: utf-8 -*-
"""Runtime accumulator for non-news data artifacts actually fetched by Agent tools.

In Agent mode, pre-execution ``analysis_context_pack_overview`` is assembled
before ``executor.run()``. If an optional or transiently missing dimension
(e.g., ``chip_distribution``, ``realtime_quote``, ``daily_bars``, ``technical``,
``fundamental_context``, or ``capital_flow``) is subsequently fetched during the
Agent tool loop, the post-run overview and saved history snapshot must reflect
the artifacts actually obtained during the run rather than a stale pre-run
``missing`` state.

Staged per tool future in ``src/agent/runner.py`` alongside
``NewsEvidenceAccumulator`` so late completions from timed-out background tool
workers never leak into the accepted run evidence.
"""

from __future__ import annotations

import logging
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, List, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CapturedDataArtifact:
    """One non-news artifact observed during an accepted Agent tool execution."""

    kind: str
    payload: Any
    stock_code: str = ""
    query_code: str = ""
    asset_type: str = ""


class AgentDataEvidenceAccumulator:
    """Thread-safe accumulator for non-news artifacts fetched by Agent tools."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._artifacts: List[CapturedDataArtifact] = []

    def record(
        self,
        kind: str,
        payload: Any,
        *,
        stock_code: str = "",
        query_code: str = "",
        asset_type: str = "",
    ) -> None:
        if payload is None:
            return
        norm_kind = str(kind or "").strip()
        if not norm_kind:
            return
        with self._lock:
            self._artifacts.append(
                CapturedDataArtifact(
                    kind=norm_kind,
                    payload=payload,
                    stock_code=str(stock_code or "").strip(),
                    query_code=str(query_code or "").strip(),
                    asset_type=str(asset_type or "").strip().lower(),
                )
            )

    def merge_from(self, other: "AgentDataEvidenceAccumulator") -> None:
        """Merge staged artifacts from a completed, non-timed-out tool worker."""
        with other._lock:
            other_items = list(other._artifacts)
        if not other_items:
            return
        with self._lock:
            self._artifacts.extend(other_items)

    @property
    def captured_artifacts(self) -> List[CapturedDataArtifact]:
        with self._lock:
            return list(self._artifacts)


_CURRENT_DATA_ACCUMULATOR: ContextVar[Optional[AgentDataEvidenceAccumulator]] = ContextVar(
    "agent_data_evidence_accumulator",
    default=None,
)


def activate_data_evidence_scope() -> Token:
    """Start an Agent non-news data evidence scope and return its reset token."""
    return _CURRENT_DATA_ACCUMULATOR.set(AgentDataEvidenceAccumulator())


def set_data_evidence_accumulator(
    accumulator: Optional[AgentDataEvidenceAccumulator],
) -> Token:
    """Bind a specific accumulator (e.g., per-tool staged accumulator)."""
    return _CURRENT_DATA_ACCUMULATOR.set(accumulator)


def get_current_data_evidence() -> Optional[AgentDataEvidenceAccumulator]:
    return _CURRENT_DATA_ACCUMULATOR.get()


def reset_data_evidence_scope(token: Optional[Token]) -> None:
    if token is None:
        return
    try:
        _CURRENT_DATA_ACCUMULATOR.reset(token)
    except Exception as exc:  # pragma: no cover - defensive fail-open
        logger.warning("data evidence scope reset failed: %s", exc)


def record_data_artifact(kind: str, payload: Any, *, stock_code: str = "") -> None:
    """Record a non-news artifact from an Agent tool handler if a scope is active."""
    accumulator = _CURRENT_DATA_ACCUMULATOR.get()
    if accumulator is None or payload is None:
        return
    raw_code = str(stock_code or "").strip()
    canonical_code = raw_code
    asset_type = ""
    try:
        from src.agent.tools.execution import get_tool_stock_identity

        identity = get_tool_stock_identity(raw_code)
        if identity is not None:
            canonical_code = str(identity.stock_code or raw_code).strip()
            asset_type = str(identity.asset_type or "").strip().lower()
    except Exception:
        pass
    if not asset_type and raw_code:
        try:
            from src.services.stock_list_parser import parse_analysis_target

            target = parse_analysis_target(raw_code)
            asset_type = str(target.asset_type or "").strip().lower()
            if not canonical_code and getattr(target, "canonical_id", None):
                canonical_code = str(target.canonical_id).strip()
        except Exception:
            pass
    accumulator.record(
        kind,
        payload,
        stock_code=canonical_code,
        query_code=raw_code,
        asset_type=asset_type,
    )
