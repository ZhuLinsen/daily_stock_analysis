# -*- coding: utf-8 -*-
"""
SkillRouter — rule-based skill selection.

Selects which trading skills to apply based on:
1. User-explicit request (highest priority)
2. Market regime detection from technical data in ``AgentContext``
3. Centralised default fallback
"""

from __future__ import annotations

import logging
from typing import List, Optional

from src.agent.agents.base_agent import coerce_finite_float
from src.agent.protocols import AgentContext
from src.agent.skills.defaults import (
    get_default_router_skill_ids,
    get_regime_skill_ids,
)

logger = logging.getLogger(__name__)


class SkillRouter:
    """Select applicable skills for a given analysis context."""

    def __init__(self, skill_manager=None) -> None:
        self._skill_manager = skill_manager

    def select_skills(
        self,
        ctx: AgentContext,
        max_count: int = 3,
    ) -> List[str]:
        available_skills = self._resolve_available_skills()
        skill_catalog = available_skills or None
        available_ids = {
            str(getattr(skill, "name", "")).strip()
            for skill in available_skills
            if str(getattr(skill, "name", "")).strip()
        }

        requested_skills = ctx.meta.get("skills_requested") or ctx.meta.get("strategies_requested", [])
        if requested_skills:
            normalized_requested: List[str] = []
            unknown_requested: List[str] = []
            for raw_skill in requested_skills:
                if not isinstance(raw_skill, str):
                    continue
                cleaned = raw_skill.strip()
                if not cleaned or cleaned == "all":
                    continue
                if cleaned not in available_ids:
                    if cleaned not in unknown_requested:
                        unknown_requested.append(cleaned)
                    continue
                if cleaned not in normalized_requested:
                    normalized_requested.append(cleaned)

            if unknown_requested:
                logger.warning(
                    "[SkillRouter] Ignoring unknown requested skills: %s",
                    unknown_requested,
                )
            if normalized_requested:
                logger.info("[SkillRouter] user-requested skills: %s", normalized_requested)
                return normalized_requested[:max_count]
            logger.warning(
                "[SkillRouter] No valid installed skills remain from request %s; falling back to router selection",
                requested_skills,
            )

        routing_mode = self._get_routing_mode()
        if routing_mode == "manual":
            selected = self._get_manual_skills(
                max_count=max_count,
                available_skills=available_skills,
            )
            logger.info("[SkillRouter] manual mode — using skills: %s", selected)
            return selected

        regime = self._detect_regime(ctx)
        if regime:
            selected = get_regime_skill_ids(
                regime,
                skill_catalog,
                max_count=max_count,
                available_skill_ids=available_ids or None,
            )
            if selected:
                logger.info("[SkillRouter] regime=%s -> skills: %s", regime, selected)
                return selected

        default_skills = get_default_router_skill_ids(
            skill_catalog,
            max_count=max_count,
            available_skill_ids=available_ids or None,
        )
        logger.info("[SkillRouter] using default skills: %s", default_skills)
        return default_skills

    def select_strategies(
        self,
        ctx: AgentContext,
        max_count: int = 3,
    ) -> List[str]:
        """Compatibility wrapper for legacy strategy-based callers."""
        return self.select_skills(ctx, max_count=max_count)

    def _detect_regime(self, ctx: AgentContext) -> Optional[str]:
        for op in ctx.opinions:
            if op.agent_name != "technical":
                continue
            raw = op.raw_data or {}

            ma_alignment = str(raw.get("ma_alignment", "")).lower()
            parsed_score = coerce_finite_float(raw.get("trend_score"))
            trend_score = parsed_score if (parsed_score is not None and 0.0 <= parsed_score <= 100.0) else 50.0
            volume_status = str(raw.get("volume_status", "")).lower()

            if ma_alignment == "bullish" and trend_score >= 70:
                return "trending_up"
            if ma_alignment == "bearish" and trend_score <= 30:
                return "trending_down"
            if ma_alignment == "neutral" or 35 <= trend_score <= 65:
                return "sideways"
            if volume_status == "heavy" and 30 < trend_score < 70:
                return "volatile"

        if ctx.meta.get("sector_hot"):
            return "sector_hot"
        return None

    @staticmethod
    def _get_routing_mode() -> str:
        try:
            from src.config import get_config

            config = get_config()
            return getattr(config, "agent_skill_routing", "auto")
        except Exception:
            logger.warning("Failed to get routing mode, falling back to auto", exc_info=True)
            return "auto"

    @staticmethod
    def _get_available_ids() -> set:
        return {skill.name for skill in SkillRouter._get_available_skills()}

    @staticmethod
    def _get_available_skills() -> list:
        try:
            from src.agent.factory import _SKILL_MANAGER_PROTOTYPE

            if _SKILL_MANAGER_PROTOTYPE is not None:
                return list(_SKILL_MANAGER_PROTOTYPE.list_skills())

            from src.agent.factory import get_skill_manager

            sm = get_skill_manager()
            return list(sm.list_skills())
        except Exception:
            logger.warning("Failed to get available skills", exc_info=True)
            return []

    def _resolve_available_skills(self) -> list:
        if self._skill_manager is not None:
            try:
                return list(self._skill_manager.list_skills())
            except Exception:
                logger.warning("Failed to get available skills from skill manager", exc_info=True)
                return []
        return self._get_available_skills()

    @classmethod
    def _get_manual_skills(cls, max_count: int, available_skills: Optional[list] = None) -> List[str]:
        configured: List[str] = []
        try:
            from src.config import get_config

            config = get_config()
            configured = [
                skill_id
                for skill_id in getattr(config, "agent_skills", []) or []
                if isinstance(skill_id, str) and skill_id
            ]
        except Exception:
            logger.warning("Failed to get manual skills config", exc_info=True)
            configured = []

        resolved_skills = (
            list(available_skills)
            if available_skills is not None
            else cls._get_available_skills()
        )
        skill_catalog = resolved_skills or None
        available = {
            str(getattr(skill, "name", "")).strip()
            for skill in resolved_skills
            if str(getattr(skill, "name", "")).strip()
        }
        selected: List[str] = []
        for skill_id in configured:
            cleaned = skill_id.strip()
            if cleaned and cleaned in available and cleaned not in selected:
                selected.append(cleaned)
        selected = selected[:max_count]
        if selected:
            return selected

        return get_default_router_skill_ids(
            skill_catalog,
            max_count=max_count,
            available_skill_ids=available or None,
        )


StrategyRouter = SkillRouter
_DEFAULT_STRATEGIES = tuple(get_default_router_skill_ids())
_DEFAULT_SKILLS = _DEFAULT_STRATEGIES
