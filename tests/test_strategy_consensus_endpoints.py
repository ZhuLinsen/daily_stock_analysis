# -*- coding: utf-8 -*-
"""Endpoint-level tests for the lightweight consensus summary strip (issue #2071).

Covers the three report assembly entries against real persisted payloads:

- ``GET /api/v1/analysis/status/{task_id}`` DB fallback (task not in queue):
  the summary must NOT widen the response — when ``strategy_consensus`` is the
  only detail trigger, ``details`` carries the projection alone and never the
  full ``raw_result`` (review B1, SAVE_CONTEXT_SNAPSHOT=false scenario).
- ``GET /api/v1/history/{record_id}``: baseline full details keep ``raw_result``
  and gain ``strategy_consensus``.
- shared ``build_analysis_report_payload`` (sync analyze / read-only MCP):
  same summary-only minimality rule, plus projection consistency across all
  three entries.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from src.config import Config
from src.storage import DatabaseManager

try:
    from fastapi.testclient import TestClient
    from api.app import create_app
except ModuleNotFoundError:  # pragma: no cover - fastapi optional in some envs
    TestClient = None
    create_app = None

from src.analyzer import AnalysisResult
from src.services.report_builder_service import build_analysis_report_payload


def _opinion(skill_id: str, signal: str, *, invalid: bool = False) -> dict:
    return {
        "skill_id": skill_id,
        "agent_name": f"skill_{skill_id}",
        "signal": signal,
        "confidence": 0.7,
        "reasoning": "fixture reasoning",
        "score_adjustment": 0,
        "conditions_met": [],
        "invalid_signal": invalid,
    }


def _synthesis_payload(
    *,
    supporting: list,
    opposing: list,
    consensus_level: str = "medium",
    conflict_count: int = 1,
    conflict_severity: str = "medium",
    opinion_count: int | None = None,
) -> dict:
    valid = [item for item in [*supporting, *opposing] if not item["invalid_signal"]]
    if opinion_count is None:
        opinion_count = len(valid)
    return {
        "final_signal": "buy",
        "weighted_score": 3.8,
        "confidence": 0.66,
        "conflict_count": conflict_count,
        "conflict_severity": conflict_severity,
        "conflicts": [],
        "supporting_skills": supporting,
        "opposing_skills": opposing,
        "consensus_level": consensus_level,
        "summary_params": {
            "opinion_count": opinion_count,
            "total_opinion_count": opinion_count,
            "invalid_opinion_count": 0,
            "final_signal": "buy",
            "consensus_level": consensus_level,
            "conflict_severity": conflict_severity,
            "conflict_count": conflict_count,
        },
    }


DEFAULT_SYNTHESIS = dict(
    supporting=[_opinion("technical", "buy"), _opinion("momentum", "strong_buy")],
    opposing=[_opinion("capital_flow", "sell"), _opinion("sentiment", "hold")],
)

EXPECTED_PROJECTION = {
    "bull_count": 2,
    "bear_count": 1,
    "neutral_count": 1,
    "total_count": 4,
    "consensus_level": "medium",
    "conflict_count": 1,
    "conflict_severity": "medium",
}


class StrategyConsensusEndpointTestCase(unittest.TestCase):
    """Endpoint behavior for details.strategy_consensus across report entries."""

    def setUp(self) -> None:
        import src.auth as auth

        auth._auth_enabled = False
        self._temp_dir = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._temp_dir.name, "test_consensus_endpoints.db")
        self._original_env = {key: os.environ.get(key) for key in ("ENV_FILE", "DATABASE_PATH")}
        self._env_path = os.path.join(self._temp_dir.name, ".env")
        with open(self._env_path, "w", encoding="utf-8") as env_file:
            env_file.write("STOCK_LIST=600519\n")
        os.environ["ENV_FILE"] = self._env_path
        os.environ["DATABASE_PATH"] = self._db_path
        Config._instance = None
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()

    def tearDown(self) -> None:
        Config._instance = None
        DatabaseManager.reset_instance()
        for key, value in self._original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._temp_dir.cleanup()

    # --------------------------------------------------------------- helpers

    def _save_record(self, synthesis: dict | None, query_id: str) -> int:
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="fixture summary",
        )
        # Positive news count keeps the empty-news disclosure unset so the
        # baseline status response really has details=null (B1 premise).
        result.news_result_count = 3
        if synthesis is not None:
            result.dashboard = {"strategy_synthesis": synthesis}
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="full",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,  # SAVE_CONTEXT_SNAPSHOT=false scenario
        )
        self.assertGreater(saved, 0)
        return saved

    def _client(self) -> "TestClient":
        static_dir = Path(self._temp_dir.name) / "empty-static"
        static_dir.mkdir(exist_ok=True)
        return TestClient(create_app(static_dir=static_dir))

    # ------------------------------------------------- B1: status DB fallback

    def test_status_db_fallback_summary_only_details_never_widen_raw_result(self) -> None:
        """B1: summary-only details must not carry raw_result/context_snapshot.

        With SAVE_CONTEXT_SNAPSHOT=false and no fundamental/board/market-structure
        details, the baseline status response has ``details=null``; enabling the
        consensus strip must only add the compact projection, never the full
        raw_result (weighted_score / deliberation / revision_projection).
        """
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_record(_synthesis_payload(**DEFAULT_SYNTHESIS), "q_b1_status")
        client = self._client()
        response = client.get("/api/v1/analysis/status/q_b1_status")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "completed")
        details = body["result"]["report"]["details"]
        self.assertIsNotNone(details, "summary-only details should exist")
        self.assertEqual(details["strategy_consensus"], EXPECTED_PROJECTION)
        # The widening bug: baseline had details=null, so raw_result must NOT
        # ride along just because the strip triggered the details block.
        self.assertIsNone(details.get("raw_result"))
        self.assertIsNone(details.get("context_snapshot"))
        self.assertIsNone(details.get("news_content"))
        self.assertIsNone(details.get("financial_report"))
        self.assertIsNone(details.get("market_structure"))

    def test_status_db_fallback_without_synthesis_keeps_details_null(self) -> None:
        """Default deployments: no synthesis -> the status response is unchanged."""
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_record(None, "q_b1_status_nosynth")
        client = self._client()
        response = client.get("/api/v1/analysis/status/q_b1_status_nosynth")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["result"]["report"]["details"])

    # ------------------------------------------------------ M4: history entry

    def test_history_detail_keeps_full_details_and_adds_consensus(self) -> None:
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in this test environment")

        record_id = self._save_record(_synthesis_payload(**DEFAULT_SYNTHESIS), "q_hist_detail")
        client = self._client()
        response = client.get("/api/v1/history/{}".format(record_id))

        self.assertEqual(response.status_code, 200)
        details = response.json()["details"]
        # History baseline already returned raw_result inside details; it must
        # stay and the projection must ride along.
        self.assertIsNotNone(details.get("raw_result"))
        self.assertEqual(details["strategy_consensus"], EXPECTED_PROJECTION)

    # --------------------------------------------- M4: builder (sync / MCP)

    def test_builder_summary_only_details_are_minimal(self) -> None:
        """The shared builder obeys the same B1 rule via the fallback payload."""
        raw_result = {"dashboard": {"strategy_synthesis": _synthesis_payload(**DEFAULT_SYNTHESIS)}}
        payload = build_analysis_report_payload(
            report_data={
                "meta": {
                    "query_id": "q_builder_min",
                    "stock_code": "600519",
                    "report_type": "detailed",
                    "report_language": "zh",
                },
                "summary": {"analysis_summary": "s", "operation_advice": "持有"},
            },
            query_id="q_builder_min",
            stock_code="600519",
            fallback_raw_result_payload=raw_result,
        )

        self.assertIsNotNone(payload["details"])
        self.assertEqual(set(payload["details"].keys()), {"strategy_consensus"})
        self.assertEqual(payload["details"]["strategy_consensus"], EXPECTED_PROJECTION)

    def test_builder_full_details_still_carry_raw_result(self) -> None:
        raw_result = {"dashboard": {"strategy_synthesis": _synthesis_payload(**DEFAULT_SYNTHESIS)}}
        payload = build_analysis_report_payload(
            report_data={
                "meta": {
                    "query_id": "q_builder_full",
                    "stock_code": "600519",
                    "report_type": "detailed",
                    "report_language": "zh",
                },
                "summary": {"analysis_summary": "s", "operation_advice": "持有"},
                "details": {"news_content": "新闻摘要", "raw_result": raw_result},
            },
            query_id="q_builder_full",
            stock_code="600519",
        )

        self.assertIsNotNone(payload["details"])
        self.assertEqual(payload["details"]["strategy_consensus"], EXPECTED_PROJECTION)
        self.assertIsNotNone(payload["details"]["raw_result"])

    # ------------------------------------------- M4: cross-entry consistency

    def test_three_entries_project_identical_consensus(self) -> None:
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in this test environment")

        record_id = self._save_record(_synthesis_payload(**DEFAULT_SYNTHESIS), "q_consistency")
        client = self._client()

        status_details = client.get("/api/v1/analysis/status/q_consistency").json()["result"]["report"]["details"]
        history_details = client.get(f"/api/v1/history/{record_id}").json()["details"]

        raw_result = json.loads(
            self.db.get_analysis_history(query_id="q_consistency", limit=1)[0].raw_result or "{}"
        )
        builder_payload = build_analysis_report_payload(
            report_data={
                "meta": {
                    "query_id": "q_consistency",
                    "stock_code": "600519",
                    "report_type": "detailed",
                    "report_language": "zh",
                },
                "summary": {"analysis_summary": "s", "operation_advice": "持有"},
            },
            query_id="q_consistency",
            stock_code="600519",
            fallback_raw_result_payload=raw_result,
        )

        self.assertEqual(status_details["strategy_consensus"], EXPECTED_PROJECTION)
        self.assertEqual(history_details["strategy_consensus"], EXPECTED_PROJECTION)
        self.assertEqual(
            builder_payload["details"]["strategy_consensus"], EXPECTED_PROJECTION
        )

    # ------------------------------------------- M4: distribution edge cases

    def test_hold_final_with_mixed_direction_counts_all_three_buckets(self) -> None:
        from src.report_language import project_consensus_summary

        payload = _synthesis_payload(
            supporting=[_opinion("technical", "hold"), _opinion("chip", "hold")],
            opposing=[_opinion("capital_flow", "buy"), _opinion("sentiment", "sell")],
            consensus_level="low",
            conflict_count=2,
            conflict_severity="high",
            opinion_count=4,
        )

        projection = project_consensus_summary(payload)

        self.assertEqual(projection["bull_count"], 1)
        self.assertEqual(projection["bear_count"], 1)
        self.assertEqual(projection["neutral_count"], 2)
        self.assertEqual(projection["total_count"], 4)
        self.assertEqual(projection["consensus_level"], "low")
        self.assertEqual(projection["conflict_severity"], "high")

    def test_all_invalid_opinions_hide_the_strip(self) -> None:
        from src.report_language import project_consensus_summary

        payload = _synthesis_payload(
            supporting=[_opinion("technical", "buy", invalid=True)],
            opposing=[_opinion("sentiment", "sell", invalid=True)],
            consensus_level="insufficient",
            conflict_count=0,
            conflict_severity="none",
            opinion_count=0,
        )

        self.assertIsNone(project_consensus_summary(payload))


if __name__ == "__main__":
    unittest.main()
