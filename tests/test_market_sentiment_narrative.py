"""Offline guard tests for the opt-in LLM narrative layer (issue #1939)."""

from datetime import date, datetime
import json
import time

from fastapi.testclient import TestClient as ApiTestClient
import pytest

from api.app import create_app
from src.llm.generation_backend import GenerationError, GenerationErrorCode
from src.services import market_sentiment as sentiment
from src.services import market_sentiment_narrative as narrative
from src.services.task_queue import AnalysisTaskQueue
from src.storage import DatabaseManager, MarketSentimentNarrative, MarketSentimentSnapshot


TARGET = date(2026, 11, 13)
BASE = "/api/v1/market-sentiment"

SNAPSHOT_PAYLOAD = {
    "definition_version": sentiment.DEFINITION_VERSION,
    "quality_status": "partial",
    "metrics": {
        "limit_up_count": 2, "limit_down_count": None, "break_rate": 0.0,
        "broken_count": 0, "touched_count": 2, "max_consecutive": 2,
        "limit_up_ladder": {"2": 1, "1": 1}, "promotions": None,
        "advancing_count": None, "declining_count": None,
        "unchanged_count": None, "advancing_ratio": None, "turnover_yuan": None,
    },
    "provider_trace": {"limit_pools": {"provider": "eastmoney"}},
    "completeness": {"board_verified": True, "previous_closed_date_verified": False, "broken_pool_verified": True},
}

NARRATIVE_OBJECT = {
    "analysis": "连板梯队保持完整，市场短线情绪偏暖。",
    "next_day_watch": "关注 1 进 2 晋级率能否继续修复。",
    "risk_notes": "炸板率若抬升需警惕情绪退潮。",
}


class _FakeAnalyzer:
    def __init__(self, text=None, error=None):
        self.text = text
        self.error = error
        self.prompts = []

    def is_available(self):
        return True

    def generate_text_with_metadata(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        from src.llm.generation_backend import GenerationResult
        return GenerationResult(
            text=self.text, model="fake-model", provider="fake", backend="fake", usage={},
        )


def _seed_snapshot(payload=None):
    raw = json.dumps(payload if payload is not None else SNAPSHOT_PAYLOAD, ensure_ascii=False)
    with DatabaseManager.get_instance().session_scope() as session:
        session.add(MarketSentimentSnapshot(market="cn", trade_date=TARGET, payload=raw))
    return raw


def _stored_snapshot_payload():
    with DatabaseManager.get_instance().session_scope() as session:
        return sentiment.get_snapshot(session, TARGET).payload


def _stored_narrative_payload():
    with DatabaseManager.get_instance().session_scope() as session:
        record = narrative.get_narrative(session, TARGET)
        return None if record is None else json.loads(record.payload)


def _wait_for_task(client, task_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        task = client.get(f"{BASE}/tasks/{task_id}").json()
        if task["status"] in ("completed", "failed"):
            return task
        time.sleep(0.025)
    pytest.fail("Narrative task did not finish")


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "narrative.sqlite"))
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "false")
    monkeypatch.setenv("STOCK_INDEX_REMOTE_UPDATE_ENABLED", "false")
    monkeypatch.setenv("DSA_RUNTIME_SCHEDULER_SUPPRESS_START", "true")
    monkeypatch.setenv("MARKET_SENTIMENT_NARRATIVE_ENABLED", "true")
    DatabaseManager.reset_instance()
    from src.config import Config
    Config.reset_instance()
    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    monkeypatch.setattr("api.v1.endpoints.market_sentiment.get_task_queue", lambda: queue)
    monkeypatch.setattr(sentiment, "get_market_now", lambda _: datetime(2026, 11, 14, 18))
    try:
        with ApiTestClient(create_app()) as client:
            yield client
    finally:
        queue.shutdown()
        DatabaseManager.reset_instance()
        Config.reset_instance()


def test_flag_defaults_to_disabled_and_endpoint_rejects(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "flag.sqlite"))
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "false")
    monkeypatch.setenv("STOCK_INDEX_REMOTE_UPDATE_ENABLED", "false")
    monkeypatch.setenv("DSA_RUNTIME_SCHEDULER_SUPPRESS_START", "true")
    monkeypatch.delenv("MARKET_SENTIMENT_NARRATIVE_ENABLED", raising=False)
    DatabaseManager.reset_instance()
    from src.config import Config
    Config.reset_instance()
    try:
        assert narrative.narrative_enabled() is False
        with ApiTestClient(create_app()) as client:
            response = client.post(f"{BASE}/narratives")
            assert response.status_code == 403, response.text
            assert response.json()["error"] == "market_sentiment_narrative_disabled"
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()


def test_generation_success_keeps_rule_snapshot_payload_byte_identical(api, monkeypatch):
    raw = _seed_snapshot()
    fake = _FakeAnalyzer(text=f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```")
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)

    submitted = api.post(f"{BASE}/narratives")
    assert submitted.status_code == 202, submitted.text
    task = _wait_for_task(api, submitted.json()["task_id"])
    assert task["status"] == "completed", task
    assert task["result"] == {"trade_date": str(TARGET), "action": "inserted"}

    stored = _stored_narrative_payload()
    assert stored["analysis"] == NARRATIVE_OBJECT["analysis"]
    assert stored["next_day_watch"] == NARRATIVE_OBJECT["next_day_watch"]
    assert stored["risk_notes"] == NARRATIVE_OBJECT["risk_notes"]

    detail = api.get(f"{BASE}/snapshots/{TARGET}").json()
    assert detail["narrative"]["analysis"] == NARRATIVE_OBJECT["analysis"]
    assert detail["narrative"]["generated_at"]
    assert detail["metrics"] == SNAPSHOT_PAYLOAD["metrics"]
    assert _stored_snapshot_payload() == raw


def test_prompt_reads_rule_metrics_and_stays_read_only(api, monkeypatch):
    _seed_snapshot()
    fake = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
    submitted = api.post(f"{BASE}/narratives")
    _wait_for_task(api, submitted.json()["task_id"])
    assert len(fake.prompts) == 1
    body = fake.prompts[0]
    assert "limit_up_count" in body
    assert '"limit_up_count": 2' in body or '"limit_up_count":2' in body
    assert SNAPSHOT_PAYLOAD["metrics"]["limit_up_ladder"] is None or "limit_up_ladder" in body


def test_llm_failure_keeps_narrative_null_and_task_failed(api, monkeypatch):
    raw = _seed_snapshot()
    fake = _FakeAnalyzer(error=GenerationError(
        error_code=GenerationErrorCode.UNKNOWN_BACKEND_ERROR, stage="generation",
        retryable=False, fallbackable=False, backend="fake", provider="fake",
    ))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)

    submitted = api.post(f"{BASE}/narratives")
    assert submitted.status_code == 202, submitted.text
    task = _wait_for_task(api, submitted.json()["task_id"])
    assert task["status"] == "failed", task
    assert task["error"]
    assert task["result"] is None
    assert _stored_narrative_payload() is None
    detail = api.get(f"{BASE}/snapshots/{TARGET}").json()
    assert detail["narrative"] is None
    assert _stored_snapshot_payload() == raw


def test_unparseable_output_fails_task_and_partial_json_degrades_per_field(api, monkeypatch):
    raw = _seed_snapshot()
    noise = _FakeAnalyzer(text="市场情绪不错，但没有 JSON。")
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: noise)
    submitted = api.post(f"{BASE}/narratives")
    task = _wait_for_task(api, submitted.json()["task_id"])
    assert task["status"] == "failed", task

    # Smuggled metric keys in the model output must be dropped, never stored.
    smuggled = {"analysis": "只有解读。", "limit_up_count": 999, "metrics": {"limit_up_count": 999}}
    partial = _FakeAnalyzer(text=json.dumps(smuggled, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: partial)
    task = _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])
    assert task["status"] == "completed", task
    stored = _stored_narrative_payload()
    assert stored["analysis"] == "只有解读。"
    assert stored["next_day_watch"] is None and stored["risk_notes"] is None
    assert "limit_up_count" not in stored and "metrics" not in stored
    assert stored["definition_version"] == sentiment.DEFINITION_VERSION
    assert _stored_snapshot_payload() == raw


def test_regeneration_overwrites_narrative_and_never_touches_rules(api, monkeypatch):
    raw = _seed_snapshot()
    first = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: first)
    _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])

    rewritten = dict(NARRATIVE_OBJECT, analysis="更新后的解读。")
    second = _FakeAnalyzer(text=json.dumps(rewritten, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: second)
    task = _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])
    assert task["result"] == {"trade_date": str(TARGET), "action": "overwritten"}

    stored = _stored_narrative_payload()
    assert stored["analysis"] == "更新后的解读。"
    assert stored["risk_notes"] == NARRATIVE_OBJECT["risk_notes"]
    with DatabaseManager.get_instance().session_scope() as session:
        assert session.query(MarketSentimentNarrative).count() == 1
    assert _stored_snapshot_payload() == raw


def test_missing_snapshot_is_rejected_before_task_submission(api):
    submitted = api.post(f"{BASE}/narratives")
    assert submitted.status_code == 404, submitted.text
    assert submitted.json()["error"] == "market_sentiment_snapshot_not_found"


def test_future_trade_date_rejected_and_default_targets_latest_session(api, monkeypatch):
    _seed_snapshot()
    future = api.post(f"{BASE}/narratives", params={"trade_date": "2026-11-16"})
    assert future.status_code == 422
    assert future.json()["error"] == "invalid_trade_date"

    fake = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
    accepted = api.post(f"{BASE}/narratives").json()
    assert accepted["trade_date"] == str(TARGET)
    assert accepted["status"] == "accepted"
    shared = api.get("/api/v1/analysis/tasks").json()["tasks"]
    assert any(item["report_type"] == "market_sentiment_narrative" for item in shared)


def test_service_guard_direct_snapshot_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.sqlite"))
    DatabaseManager.reset_instance()
    try:
        raw = _seed_snapshot()
        fake = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
        monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
        result = narrative.generate_narrative(DatabaseManager.get_instance(), TARGET)
        assert result == {"trade_date": str(TARGET), "action": "inserted"}
        assert _stored_snapshot_payload() == raw
        assert '"limit_up_count"' in fake.prompts[0]
    finally:
        DatabaseManager.reset_instance()
