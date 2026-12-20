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
    def __init__(self, text=None, error=None, diagnostics=None):
        self.text = text
        self.error = error
        self.diagnostics = diagnostics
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
            diagnostics=self.diagnostics or {},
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
    _isolate_env_file(tmp_path, monkeypatch)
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


def _isolate_env_file(tmp_path, monkeypatch):
    """Point ENV_FILE at an empty file so a developer's real .env cannot
    read back MARKET_SENTIMENT_NARRATIVE_ENABLED during flag assertions."""
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(empty))


def test_flag_defaults_to_disabled_and_endpoint_rejects(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "flag.sqlite"))
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "false")
    monkeypatch.setenv("STOCK_INDEX_REMOTE_UPDATE_ENABLED", "false")
    monkeypatch.setenv("DSA_RUNTIME_SCHEDULER_SUPPRESS_START", "true")
    monkeypatch.delenv("MARKET_SENTIMENT_NARRATIVE_ENABLED", raising=False)
    _isolate_env_file(tmp_path, monkeypatch)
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
    # Null-metric instruction and the actual null values must both travel in.
    assert "视为数据缺失" in body and "不要猜测" in body
    assert '"turnover_yuan": null' in body
    # Non-investment-advice disclaimer instruction (nb4).
    assert "不构成投资建议" in body


def test_legacy_snapshot_prompt_uses_normalized_api_view(api, monkeypatch):
    """M1: the prompt must see the same normalized view the API returns."""
    legacy = {
        "definition_version": "legacy-shape-v0",
        "quality_status": "complete",
        "metrics": {"limit_up_count": 2, "advancing_count": 10, "turnover_yuan": 400_000_000},
        "provider_trace": {"market_stats": {"provider": "EfinanceFetcher", "status": "available"}},
        "completeness": {"board_verified": True},
    }
    raw = _seed_snapshot(legacy)
    fake = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
    task = _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])
    assert task["status"] == "completed", task

    body = fake.prompts[0]
    assert '"quality_status": "partial"' in body
    assert '"advancing_count": null' in body and '"turnover_yuan": null' in body
    assert '"advancing_count": 10' not in body and '"quality_status": "complete"' not in body
    detail = api.get(f"{BASE}/snapshots/{TARGET}").json()
    assert detail["quality_status"] == "partial" and detail["metrics"]["advancing_count"] is None
    # Provenance comes from the stored payload (M1 companion for min8).
    assert _stored_narrative_payload()["definition_version"] == "legacy-shape-v0"
    assert _stored_snapshot_payload() == raw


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
    monkeypatch.setenv("MARKET_SENTIMENT_NARRATIVE_ENABLED", "true")
    _isolate_env_file(tmp_path, monkeypatch)
    DatabaseManager.reset_instance()
    from src.config import Config
    Config.reset_instance()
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
        Config.reset_instance()


def test_service_level_flag_guard_blocks_direct_call(tmp_path, monkeypatch):
    """min6: the flag must hold at the service layer, not only the endpoint."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "guard.sqlite"))
    monkeypatch.delenv("MARKET_SENTIMENT_NARRATIVE_ENABLED", raising=False)
    _isolate_env_file(tmp_path, monkeypatch)
    DatabaseManager.reset_instance()
    from src.config import Config
    Config.reset_instance()
    try:
        _seed_snapshot()
        fake = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
        monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
        with pytest.raises(narrative.NarrativeGenerationError, match="disabled"):
            narrative.generate_narrative(DatabaseManager.get_instance(), TARGET)
        assert _stored_narrative_payload() is None
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()


def test_failed_regeneration_preserves_existing_narrative(api, monkeypatch):
    """min5: a failed regeneration must not clear the previously stored row."""
    raw = _seed_snapshot()
    good = _FakeAnalyzer(text=json.dumps(NARRATIVE_OBJECT, ensure_ascii=False))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: good)
    _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])

    broken = _FakeAnalyzer(error=GenerationError(
        error_code=GenerationErrorCode.UNKNOWN_BACKEND_ERROR, stage="generation",
        retryable=False, fallbackable=False, backend="fake", provider="fake",
    ))
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: broken)
    task = _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])
    assert task["status"] == "failed", task

    stored = _stored_narrative_payload()
    assert stored["analysis"] == NARRATIVE_OBJECT["analysis"]
    detail = api.get(f"{BASE}/snapshots/{TARGET}").json()
    assert detail["narrative"]["analysis"] == NARRATIVE_OBJECT["analysis"]
    assert _stored_snapshot_payload() == raw


def test_lone_surrogate_stripped_per_field_without_failing_task(api, monkeypatch):
    """M2: lone surrogates must be scrubbed per field, never fail the task."""
    raw = _seed_snapshot()
    poisoned = json.dumps({
        "analysis": "情绪\ud800偏暖。",
        "next_day_watch": "关注晋级率。",
    }, ensure_ascii=False)
    fake = _FakeAnalyzer(text=poisoned)
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)

    task = _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])
    assert task["status"] == "completed", task
    stored = _stored_narrative_payload()
    assert stored["analysis"] == "情绪偏暖。"
    assert stored["next_day_watch"] == "关注晋级率。"
    assert _stored_snapshot_payload() == raw


def test_double_fence_prefers_valid_narrative_over_earlier_decoy(api, monkeypatch):
    """min4: a leading example fence must not shadow the real JSON fence."""
    _seed_snapshot()
    decoy = (
        '```json\n{"example": {"note": "格式示例"}}\n```\n'
        "以上仅为输出格式示例。\n"
        f'```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```'
    )
    fake = _FakeAnalyzer(text=decoy)
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
    task = _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])
    assert task["status"] == "completed", task
    stored = _stored_narrative_payload()
    assert stored["analysis"] == NARRATIVE_OBJECT["analysis"]
    assert stored["risk_notes"] == NARRATIVE_OBJECT["risk_notes"]


def test_corrupted_narrative_row_degrades_to_null_not_500(api):
    """min7: a damaged side-table row must never break the snapshot detail."""
    _seed_snapshot()
    with DatabaseManager.get_instance().session_scope() as session:
        session.add(MarketSentimentNarrative(market="cn", trade_date=TARGET, payload="not-json{{"))

    response = api.get(f"{BASE}/snapshots/{TARGET}")
    assert response.status_code == 200, response.text
    record = response.json()
    assert record["narrative"] is None
    assert record["metrics"]["limit_up_count"] == 2


def test_parseable_narrative_row_with_invalid_field_types_degrades_per_field(api):
    """OR-COR-731b65b5 / a57687ae: a payload that parses to a JSON object but
    carries non-string narrative fields must degrade per field to null, not
    fail the whole snapshot detail with a 500 (valid sibling fields survive)."""
    _seed_snapshot()
    with DatabaseManager.get_instance().session_scope() as session:
        session.add(MarketSentimentNarrative(
            market="cn", trade_date=TARGET,
            payload=json.dumps({"analysis": {}, "next_day_watch": 12, "risk_notes": "注意退潮风险。", "model": 42}),
        ))

    response = api.get(f"{BASE}/snapshots/{TARGET}")
    assert response.status_code == 200, response.text
    record = response.json()
    assert record["narrative"] is not None
    assert record["narrative"]["analysis"] is None
    assert record["narrative"]["next_day_watch"] is None
    assert record["narrative"]["risk_notes"] == "注意退潮风险。"
    assert record["narrative"]["model"] is None
    assert record["metrics"]["limit_up_count"] == 2


def test_parseable_narrative_row_with_lone_surrogate_scrubbed_on_read(api):
    """OR-COR-731b65b5: an analysis stored as an escaped lone surrogate is a
    valid JSON string that cannot UTF-8 encode; the read path must scrub it
    (same hygiene as the write path) instead of 500ing the detail."""
    _seed_snapshot()
    poisoned = json.dumps({"analysis": "情绪\ud800偏暖。"}, ensure_ascii=True)
    assert poisoned.isascii()  # stored bytes are pure ASCII; only json.loads re-creates the surrogate
    with DatabaseManager.get_instance().session_scope() as session:
        session.add(MarketSentimentNarrative(market="cn", trade_date=TARGET, payload=poisoned))

    response = api.get(f"{BASE}/snapshots/{TARGET}")
    assert response.status_code == 200, response.text
    assert response.json()["narrative"]["analysis"] == "情绪偏暖。"


def test_backend_model_exhaustion_reported_as_backend_failure(api, monkeypatch):
    """OR-COR-9f6f7480 / 65d31db8: the real backend returns an empty
    GenerationResult with all_models_failed diagnostics when every configured
    model fails; the task error must name that upstream failure instead of the
    misleading output-format message."""
    _seed_snapshot()
    fake = _FakeAnalyzer(text="", diagnostics={
        "reason": "all_models_failed",
        "configured_primary_backend": "litellm",
        "configured_fallback_backend": "",
        "last_model": "gpt-test",
        "template_fallback": True,
    })
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)

    submitted = api.post(f"{BASE}/narratives")
    assert submitted.status_code == 202, submitted.text
    task = _wait_for_task(api, submitted.json()["task_id"])
    assert task["status"] == "failed", task
    assert "all_models_failed" in task["error"]
    assert "gpt-test" in task["error"]
    assert "did not contain any valid narrative field" not in task["error"]
    assert _stored_narrative_payload() is None


# --- OR-COR-3b548a0c: strict single-object parsing contract (P1-P4) ---
# Adversarial matrix with the same case names as the plan/W0 dry run (59
# asserted cases: the 49 of the v4.1 contract, with the balanced-brackets
# prose row turned from accept to reject, plus 10 added in r4; the single
# KNOWN_ case there documents the pre-existing last-fence-wins convention
# and stays untested).
# Tuple: (name, text, accept, analysis_prefix, (next_day_watch, risk_notes));
# the last pair asserts the non-analysis fields of accepted candidates
# (None = the field stays null).
_EXAMPLE_OBJECT_TEXT = '{"analysis": "EXAMPLE (format sample)", "note": "template"}'
_FINAL_OBJECT_TEXT = '{"analysis": "FINAL analysis", "next_day_watch": "FINAL watch", "risk_notes": "FINAL risk"}'
_FENCE = "```json\n{}\n```"
_DECOY_NO_KEYS_FENCE = _FENCE.format('{"example": 1}')


def _final_rows():
    return ("FINAL watch", "FINAL risk")


ADVERSARIAL_MATRIX = [
    # -- reject: array roots, sibling containers, non-object JSON --
    ("fenced_array_two_objects", _FENCE.format(f"[{_EXAMPLE_OBJECT_TEXT}, {_FINAL_OBJECT_TEXT}]"), False, None, None),
    ("fenced_array_single_object", _FENCE.format(f"[{_FINAL_OBJECT_TEXT}]"), False, None, None),
    ("fenced_two_objects_newline", _FENCE.format(f"{_EXAMPLE_OBJECT_TEXT}\n{_FINAL_OBJECT_TEXT}"), False, None, None),
    ("fenced_two_objects_comma", _FENCE.format(f"{_EXAMPLE_OBJECT_TEXT},{_FINAL_OBJECT_TEXT}"), False, None, None),
    ("bare_two_objects", f"{_EXAMPLE_OBJECT_TEXT}\n{_FINAL_OBJECT_TEXT}", False, None, None),
    ("fenced_array_of_string_then_object", _FENCE.format(f'["{_EXAMPLE_OBJECT_TEXT}", {_FINAL_OBJECT_TEXT}]'), False, None, None),
    ("bare_array_wrapper", f"[{_EXAMPLE_OBJECT_TEXT}, {_FINAL_OBJECT_TEXT}]", False, None, None),
    ("two_objects_semicolon_separated", f"{_EXAMPLE_OBJECT_TEXT}; {_FINAL_OBJECT_TEXT}", False, None, None),
    ("two_objects_fullwidth_comma", f"{_EXAMPLE_OBJECT_TEXT}，{_FINAL_OBJECT_TEXT}", False, None, None),
    ("two_objects_fullwidth_semicolon", f"{_EXAMPLE_OBJECT_TEXT}；{_FINAL_OBJECT_TEXT}", False, None, None),
    ("two_objects_fullwidth_enumeration", f"{_EXAMPLE_OBJECT_TEXT}、{_FINAL_OBJECT_TEXT}", False, None, None),
    ("two_objects_fullwidth_colon", f"{_EXAMPLE_OBJECT_TEXT}：{_FINAL_OBJECT_TEXT}", False, None, None),
    ("two_objects_fullwidth_paren", f"{_EXAMPLE_OBJECT_TEXT}）{_FINAL_OBJECT_TEXT}", False, None, None),
    ("fenced_object_then_stray_closing_bracket", _FENCE.format(f"{_FINAL_OBJECT_TEXT}]"), False, None, None),
    ("object_then_array_sibling", f"{_FINAL_OBJECT_TEXT} [1, 2]", False, None, None),
    ("top_level_string_containing_object", json.dumps(_FINAL_OBJECT_TEXT), False, None, None),
    ("double_encoded_string_in_fence", _FENCE.format(json.dumps(_FINAL_OBJECT_TEXT)), False, None, None),
    # A scalar cannot carry a non-empty narrative field, so the plan's
    # "bad payload must still carry one" requirement is exempt here.
    ("top_level_number_NO_FIELDS_EXEMPT", "42", False, None, None),
    # Deliberately conservative: the prose holds an unclosed '['.
    ("prose_with_quoted_bracket_conservative_reject", 'See "[" below.\n' + _FINAL_OBJECT_TEXT, False, None, None),
    ("empty_string", "", False, None, None),
    ("none_input", None, False, None, None),
    # -- v4: a candidate must hold exactly ONE JSON value, even when prose
    # separates the two (the former KNOWN_ prose-separated case is now a
    # rejected case) --
    ("two_objects_separated_by_prose", f"{_EXAMPLE_OBJECT_TEXT} and {_FINAL_OBJECT_TEXT}", False, None, None),
    ("two_objects_separated_by_chinese_label", f"{_EXAMPLE_OBJECT_TEXT}\n最终答案：\n{_FINAL_OBJECT_TEXT}", False, None, None),
    ("fenced_two_objects_with_label", _FENCE.format(f"{_EXAMPLE_OBJECT_TEXT}\n最终答案：\n{_FINAL_OBJECT_TEXT}"), False, None, None),
    ("object_then_json_example_in_prose", f'{_FINAL_OBJECT_TEXT}\n格式示例：{{"analysis": "x"}}', False, None, None),
    ("object_then_unbalanced_bracket_prose", f"{_FINAL_OBJECT_TEXT}\nSee [note", True, "FINAL", _final_rows()),
    # -- W2 review round 1: (d) spans must start on openers only and a group
    # that fails to decode must be rescanned, so prose cannot hide a later
    # valid JSON value (payloads use plain concatenation, not f-string brace
    # escaping) --
    ("object_then_prose_stray_brace_then_json_array", _EXAMPLE_OBJECT_TEXT + '\nsee } ["FINAL analysis"]', False, None, None),
    ("object_then_non_json_group_hiding_json", _EXAMPLE_OBJECT_TEXT + '\nformat: {example {"analysis": "FINAL analysis"}}', False, None, None),
    ("nested_failing_groups_hiding_json", _EXAMPLE_OBJECT_TEXT + "\n" + "{" * 7 + '"analysis": "FINAL analysis"' + "}" * 7, False, None, None),
    ("stray_closer_then_json_array", _EXAMPLE_OBJECT_TEXT + '\n] ["x"]', False, None, None),
    ("prose_brace_before_object_conservative_reject", '"Output must start with {\n' + _FINAL_OBJECT_TEXT, False, None, None),
    ("object_then_trailing_json_scalar", _FINAL_OBJECT_TEXT + " 42", True, "FINAL", _final_rows()),
    ("object_then_trailing_json_bool_and_string", _FINAL_OBJECT_TEXT + ' true "x"', True, "FINAL", _final_rows()),
    ("decoy_fence_last_without_narrative_keys", _FENCE.format(_FINAL_OBJECT_TEXT) + "\n" + _DECOY_NO_KEYS_FENCE, True, "FINAL", _final_rows()),
    # -- accept --
    ("bare_object_then_prose_braces", f"{_FINAL_OBJECT_TEXT}\nNote: use {{curly}} braces.", True, "FINAL", _final_rows()),
    ("fenced_object_then_prose_braces", _FENCE.format(f"{_FINAL_OBJECT_TEXT}\nNote: {{curly}}"), True, "FINAL", _final_rows()),
    ("object_in_fullwidth_parens", f"（{_FINAL_OBJECT_TEXT}）", True, "FINAL", _final_rows()),
    ("nested_object_field", _FENCE.format('{"analysis": "FINAL analysis", "meta": {"x": 1}}'), True, "FINAL", (None, None)),
    ("braces_inside_string_values", _FENCE.format('{"analysis": "use {x} and } here", "risk_notes": "r"}'), True, "use {x", (None, "r")),
    ("unclosed_fence", f"```json\n{_FINAL_OBJECT_TEXT}\n", True, "FINAL", _final_rows()),
    ("leading_example_fence_then_real_fence", f"{_FENCE.format(_EXAMPLE_OBJECT_TEXT)}\n---\n{_FENCE.format(_FINAL_OBJECT_TEXT)}", True, "FINAL", _final_rows()),
    ("decoy_fence_without_narrative_keys", f"{_DECOY_NO_KEYS_FENCE}\n{_FENCE.format(_FINAL_OBJECT_TEXT)}", True, "FINAL", _final_rows()),
    ("partial_fields_object", _FENCE.format('{"analysis": "only analysis"}'), True, "only", (None, None)),
    ("valid_fenced_single_object", _FENCE.format(_FINAL_OBJECT_TEXT), True, "FINAL", _final_rows()),
    ("good_fence_then_array_fence", f"{_FENCE.format(_FINAL_OBJECT_TEXT)}\n{_FENCE.format('[' + _EXAMPLE_OBJECT_TEXT + ']')}", True, "FINAL", _final_rows()),
    ("prose_then_bare_object", f"Here is the narrative:\n{_FINAL_OBJECT_TEXT}", True, "FINAL", _final_rows()),
    ("object_then_trailing_comma_prose", f"{_FINAL_OBJECT_TEXT}, done.", True, "FINAL", _final_rows()),
    ("object_then_fullwidth_stop", f"{_FINAL_OBJECT_TEXT}。", True, "FINAL", _final_rows()),
    # -- r4 (OpenReview review 6385300097): the object must not sit in an
    # array whose opener is cancelled by a ']' inside an element string,
    # must not leave an array closer behind, and must not sit inside a JSON
    # string literal; plain bracket counting accepted all of these --
    ("bot_prose_then_array_with_closing_bracket_in_string", '输出如下：\n["区间上界 100%]", {"analysis":"EXAMPLE"}, "仅为格式示例"]', False, None, None),
    ("fenced_prose_then_array_with_closing_bracket_in_string", _FENCE.format('输出如下：\n["区间上界 100%]", {"analysis":"EXAMPLE"}, "仅为格式示例"]'), False, None, None),
    ("dropped_array_opener_stray_closer_after_object", '"a", ' + _EXAMPLE_OBJECT_TEXT + ', "x"]', False, None, None),
    ("prose_closing_bracket_after_object", _FINAL_OBJECT_TEXT + "\nSee note]", False, None, None),
    ("object_inside_json_string_unescaped_inner_quotes", '输出："{"analysis": "EXAMPLE"}"', False, None, None),
    ("prose_odd_ascii_quote_before_object_conservative_reject", 'He said 5" screen:\n' + _FINAL_OBJECT_TEXT, False, None, None),
    ("prose_brackets_before_object_conservative_reject", "See [Note] below.\n" + _FINAL_OBJECT_TEXT, False, None, None),
    ("prose_quotes_before_object", '字段 "analysis" 如下：\n' + _FINAL_OBJECT_TEXT, True, "FINAL", _final_rows()),
    ("prose_stray_closer_before_object", "参考 ] 记号：\n" + _FINAL_OBJECT_TEXT, True, "FINAL", _final_rows()),
    ("prose_json_string_with_escaped_quote_before_object", '"a \\" b" then:\n' + _FINAL_OBJECT_TEXT, True, "FINAL", _final_rows()),
    ("single_quoted_wrapper", "输出：'{\"analysis\": \"FINAL analysis\"}'", True, "FINAL", (None, None)),
]


@pytest.mark.parametrize(
    ("text", "accept", "analysis_prefix", "other_fields"),
    [(case[1], case[2], case[3], case[4]) for case in ADVERSARIAL_MATRIX],
    ids=[case[0] for case in ADVERSARIAL_MATRIX],
)
def test_extract_narrative_fields_adversarial_matrix(text, accept, analysis_prefix, other_fields):
    fields = narrative.extract_narrative_fields(text)
    if not accept:
        assert fields["analysis"] is None, fields
        assert fields["next_day_watch"] is None, fields
        assert fields["risk_notes"] is None, fields
        return
    assert fields["analysis"].startswith(analysis_prefix), fields
    assert fields["next_day_watch"] == other_fields[0], fields
    assert fields["risk_notes"] == other_fields[1], fields


def _stored_narrative_raw_payload():
    """Raw payload string for byte-identical assertions; the dict-returning
    _stored_narrative_payload() cannot prove byte identity."""
    with DatabaseManager.get_instance().session_scope() as session:
        record = narrative.get_narrative(session, TARGET)
        return None if record is None else record.payload


def _generate_and_wait(api, monkeypatch, text):
    fake = _FakeAnalyzer(text=text)
    monkeypatch.setattr(narrative, "GeminiAnalyzer", lambda: fake)
    return _wait_for_task(api, api.post(f"{BASE}/narratives").json()["task_id"])


def _bad_payload_regeneration_fails_and_preserves(api, monkeypatch, raw, bad_text):
    """A malformed payload must fail the task with the single-object error and
    leave the stored narrative payload byte-identical."""
    before = _stored_narrative_raw_payload()
    assert before is not None
    task = _generate_and_wait(api, monkeypatch, bad_text)
    assert task["status"] == "failed", task
    assert "did not contain any valid narrative field" in task["error"], task
    assert _stored_narrative_raw_payload() == before
    assert _stored_snapshot_payload() == raw


def test_api_fenced_array_two_objects_fails_and_keeps_stored_narrative(api, monkeypatch):
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        "```json\n[" + _EXAMPLE_OBJECT_TEXT + ", " + json.dumps(NARRATIVE_OBJECT, ensure_ascii=False) + "]\n```",
    )


def test_api_fenced_two_objects_fails_and_keeps_stored_narrative(api, monkeypatch):
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        "```json\n" + _EXAMPLE_OBJECT_TEXT + "\n" + json.dumps(NARRATIVE_OBJECT, ensure_ascii=False) + "\n```",
    )


def test_api_bare_two_objects_fails_and_keeps_stored_narrative(api, monkeypatch):
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        _EXAMPLE_OBJECT_TEXT + "\n" + json.dumps(NARRATIVE_OBJECT, ensure_ascii=False),
    )


def test_api_good_fence_then_array_fence_accepts_final_content(api, monkeypatch):
    """A real fence followed by a garbage array fence must still yield the
    real content, never the example object sliced out of the array."""
    raw = _seed_snapshot()
    regenerated = dict(NARRATIVE_OBJECT, analysis="FINAL 重生成解读。")
    poisoned = (
        "```json\n" + json.dumps(regenerated, ensure_ascii=False) + "\n```\n"
        "```json\n[" + _EXAMPLE_OBJECT_TEXT + "]\n```"
    )
    task = _generate_and_wait(api, monkeypatch, poisoned)
    assert task["status"] == "completed", task
    stored = _stored_narrative_payload()
    assert stored["analysis"] == "FINAL 重生成解读。", stored
    assert stored["risk_notes"] == NARRATIVE_OBJECT["risk_notes"]
    assert _stored_snapshot_payload() == raw


def test_api_fenced_two_objects_with_label_fails_and_keeps_stored_narrative(api, monkeypatch):
    """Two objects in one fence separated by a label line must fail the task
    instead of storing the leading example object."""
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        "```json\n" + _EXAMPLE_OBJECT_TEXT + "\n最终答案：\n" + _FINAL_OBJECT_TEXT + "\n```",
    )


def test_api_prose_stray_brace_then_json_array_fails_and_keeps_stored_narrative(api, monkeypatch):
    """A stray '}' in prose followed by a valid JSON array must fail the task
    instead of storing the leading example object (W2 round-1 blocker repro
    A: the scan must start on openers only)."""
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        "```json\n" + _EXAMPLE_OBJECT_TEXT + '\nsee } ["FINAL analysis"]' + "\n```",
    )


def test_api_fenced_prose_array_with_closing_bracket_in_string_fails_and_keeps_stored_narrative(api, monkeypatch):
    """OpenReview review 6385300097: an array whose ']' inside an element
    string cancels its '[' must not yield the embedded example object."""
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        '```json\n输出如下：\n["区间上界 100%]", {"analysis":"EXAMPLE"}, "仅为格式示例"]\n```',
    )


def test_api_object_inside_json_string_fails_and_keeps_stored_narrative(api, monkeypatch):
    """A '{' that sits inside a JSON string literal is not an object start."""
    raw = _seed_snapshot()
    task = _generate_and_wait(
        api, monkeypatch, f"```json\n{json.dumps(NARRATIVE_OBJECT, ensure_ascii=False)}\n```"
    )
    assert task["status"] == "completed", task
    _bad_payload_regeneration_fails_and_preserves(
        api, monkeypatch, raw,
        '```json\n输出："{"analysis": "EXAMPLE"}"\n```',
    )
