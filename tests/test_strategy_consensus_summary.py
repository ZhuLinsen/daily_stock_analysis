# -*- coding: utf-8 -*-
"""Tests for the lightweight consensus-summary projection (issue #2071).

Covers:
- ``project_consensus_summary``: persisted strategy_synthesis payload -> compact
  bull/bear/neutral strip projection, with defensive degradation.
- ``extract_strategy_consensus``: raw_result -> projection (fail-open).
- ``build_analysis_report_payload``: details carry ``strategy_consensus`` only
  when synthesis data exists.
"""

from __future__ import annotations

import unittest

from src.agent.skills.synthesis import project_consensus_summary
from src.services.report_builder_service import (
    build_analysis_report_payload,
    extract_strategy_consensus,
)


def _synthesis_payload() -> dict:
    """A realistic persisted strategy_synthesis payload (shape per PR #2031)."""

    def item(skill_id: str, signal: str, confidence: float = 0.7) -> dict:
        return {
            "skill_id": skill_id,
            "agent_name": f"skill_{skill_id}",
            "signal": signal,
            "confidence": confidence,
            "reasoning": "sample reasoning",
            "score_adjustment": 0,
            "conditions_met": [],
            "invalid_signal": False,
        }

    return {
        "final_signal": "buy",
        "weighted_score": 3.8,
        "confidence": 0.66,
        "original_confidence": 0.7,
        "conflict_count": 1,
        "conflict_severity": "medium",
        "conflicts": [
            {
                "conflict_type": "directional_opposition",
                "severity": "medium",
                "participants": ["technical", "capital_flow"],
            }
        ],
        "supporting_skills": [
            item("technical", "buy", 0.8),
            item("momentum", "strong_buy", 0.6),
        ],
        "opposing_skills": [
            item("capital_flow", "sell", 0.75),
            item("sentiment", "hold", 0.5),
        ],
        "consensus_level": "medium",
        "summary_key": "strategy_synthesis.with_conflicts",
        "summary_params": {
            "opinion_count": 4,
            "total_opinion_count": 4,
            "invalid_opinion_count": 0,
            "final_signal": "buy",
            "consensus_level": "medium",
            "conflict_severity": "medium",
            "conflict_count": 1,
        },
    }


def _raw_result(synthesis: object) -> dict:
    return {
        "operation_advice": "buy",
        "sentiment_score": 72,
        "dashboard": {"strategy_synthesis": synthesis},
    }


class ProjectConsensusSummaryTestCase(unittest.TestCase):
    def test_projects_counts_and_consensus_from_payload(self) -> None:
        projection = project_consensus_summary(_synthesis_payload())

        self.assertEqual(
            projection,
            {
                "bull_count": 2,
                "bear_count": 1,
                "neutral_count": 1,
                "total_count": 4,
                "consensus_level": "medium",
                "conflict_count": 1,
                "conflict_severity": "medium",
            },
        )

    def test_returns_none_for_missing_or_malformed_payload(self) -> None:
        self.assertIsNone(project_consensus_summary(None))
        self.assertIsNone(project_consensus_summary("not-a-dict"))
        self.assertIsNone(project_consensus_summary({}))
        self.assertIsNone(project_consensus_summary({"supporting_skills": "oops"}))

    def test_returns_none_when_no_valid_opinions(self) -> None:
        payload = _synthesis_payload()
        payload["supporting_skills"] = []
        payload["opposing_skills"] = []
        self.assertIsNone(project_consensus_summary(payload))

    def test_skips_malformed_items_and_normalizes_aliases(self) -> None:
        payload = {
            "supporting_skills": [
                "garbage-entry",
                {"skill_id": "a", "signal": "STRONG_BUY"},
                {"skill_id": "b", "signal": "hold", "invalid_signal": True},
            ],
            "opposing_skills": [
                {"skill_id": "c", "signal": "unknown_signal"},
                {"skill_id": "d"},
            ],
            "consensus_level": "high",
            "conflict_count": 0,
            "conflict_severity": "none",
        }

        projection = project_consensus_summary(payload)

        # "STRONG_BUY" normalizes to strong_buy (bull); invalid_signal item is
        # skipped; unknown signal and missing-signal items are skipped.
        self.assertEqual(projection["bull_count"], 1)
        self.assertEqual(projection["bear_count"], 0)
        self.assertEqual(projection["neutral_count"], 0)
        self.assertEqual(projection["total_count"], 1)

    def test_unknown_enums_degrade_to_unknown(self) -> None:
        payload = {
            "supporting_skills": [{"skill_id": "a", "signal": "buy"}],
            "opposing_skills": [],
            "consensus_level": "pretty-high",
            "conflict_count": 3,
            "conflict_severity": "extreme",
        }

        projection = project_consensus_summary(payload)

        self.assertEqual(projection["consensus_level"], "unknown")
        self.assertEqual(projection["conflict_severity"], "unknown")
        self.assertEqual(projection["conflict_count"], 3)

    def test_conflict_fields_fall_back_to_payload_defaults(self) -> None:
        payload = {
            "supporting_skills": [{"skill_id": "a", "signal": "buy"}],
            "opposing_skills": [{"skill_id": "b", "signal": "sell"}],
            "consensus_level": "low",
        }

        projection = project_consensus_summary(payload)

        self.assertEqual(projection["conflict_count"], 0)
        self.assertEqual(projection["conflict_severity"], "none")


class ExtractStrategyConsensusTestCase(unittest.TestCase):
    def test_extracts_from_raw_result_dashboard(self) -> None:
        projection = extract_strategy_consensus(_raw_result(_synthesis_payload()))

        self.assertIsNotNone(projection)
        self.assertEqual(projection["total_count"], 4)

    def test_fail_open_when_dashboard_missing(self) -> None:
        self.assertIsNone(extract_strategy_consensus(None))
        self.assertIsNone(extract_strategy_consensus("bad"))
        self.assertIsNone(extract_strategy_consensus({"dashboard": None}))
        self.assertIsNone(extract_strategy_consensus({"dashboard": {"strategy_synthesis": None}}))

    def test_fail_open_on_extraction_error(self) -> None:
        class ExplodingMapping(dict):
            def get(self, key, default=None):  # type: ignore[override]
                raise RuntimeError("boom")

        self.assertIsNone(extract_strategy_consensus(ExplodingMapping()))


class ReportPayloadStrategyConsensusTestCase(unittest.TestCase):
    def _report_data(self, raw_result: dict) -> dict:
        return {
            "meta": {
                "query_id": "q-consensus-1",
                "stock_code": "600519",
                "stock_name": "贵州茅台",
                "report_type": "detailed",
                "report_language": "zh",
                "created_at": "2026-12-05T10:00:00",
            },
            "summary": {
                "analysis_summary": "稳健",
                "operation_advice": "买入",
                "trend_prediction": "看多",
                "sentiment_score": 72,
            },
            "strategy": {},
            "details": {"raw_result": raw_result},
        }

    def test_details_include_strategy_consensus_when_synthesis_present(self) -> None:
        payload = build_analysis_report_payload(
            report_data=self._report_data(_raw_result(_synthesis_payload())),
            query_id="q-consensus-1",
            stock_code="600519",
        )

        self.assertIsNotNone(payload["details"])
        projection = payload["details"]["strategy_consensus"]
        self.assertEqual(projection["bull_count"], 2)
        self.assertEqual(projection["total_count"], 4)

    def test_details_strategy_consensus_none_without_synthesis(self) -> None:
        payload = build_analysis_report_payload(
            report_data=self._report_data({"operation_advice": "buy"}),
            query_id="q-consensus-2",
            stock_code="600519",
        )

        self.assertIsNotNone(payload["details"])
        self.assertIsNone(payload["details"]["strategy_consensus"])

    def test_rest_schema_accepts_projection(self) -> None:
        from api.v1.schemas.history import ReportDetails

        details = ReportDetails(
            strategy_consensus={
                "bull_count": 2,
                "bear_count": 1,
                "neutral_count": 1,
                "total_count": 4,
                "consensus_level": "medium",
                "conflict_count": 1,
                "conflict_severity": "medium",
            }
        )

        dumped = details.model_dump(mode="json")
        self.assertEqual(dumped["strategy_consensus"]["total_count"], 4)
        self.assertEqual(dumped["strategy_consensus"]["consensus_level"], "medium")


if __name__ == "__main__":
    unittest.main()
