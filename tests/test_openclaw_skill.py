"""Exercise the HTTP example shipped to OpenClaw against the DSA wire models."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.v1.schemas.analysis import (
    AnalysisResultResponse,
    AnalyzeRequest,
    MarketReviewAccepted,
    MarketReviewRequest,
    TaskAccepted,
    TaskStatus,
)

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://dsa.invalid/prefix/"
TASK = "task_abc123"


@pytest.fixture(scope="module")
def skill():
    source = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert source == (ROOT / "plugin/skills/stock_analyzer/SKILL.md").read_text(encoding="utf-8")
    example, = (block for block in re.findall(r"```python\n(.*?)\n```", source, re.S) if "def poll(" in block)
    namespace = {}
    exec(compile(example, "SKILL.md", "exec"), namespace)
    return namespace


@pytest.mark.parametrize("market", [False, True])
def test_submit_and_follow_task(skill, market):
    statuses = iter(["pending", "processing", "completed"])

    def respond(request):
        if request.method == "POST":
            if market:
                assert request.url == BASE + "api/v1/analysis/market-review"
                assert MarketReviewRequest.model_validate_json(request.content).send_notification is False
                reply = MarketReviewAccepted(task_id=TASK, message="ok", region="cn", send_notification=False)
            else:
                assert request.url == BASE + "api/v1/analysis/analyze"
                body = AnalyzeRequest.model_validate_json(request.content)
                assert body.stock_code == "600519" and body.async_mode and not body.notify
                reply = TaskAccepted(task_id=TASK, status="pending")
            return httpx.Response(202, json=reply.model_dump(mode="json"))
        assert request.method == "GET" and request.url == BASE + "api/v1/analysis/status/" + TASK
        reply = TaskStatus(task_id=TASK, status=next(statuses))
        if reply.status == "completed":
            if market:
                reply.market_review_report = "review"
            else:
                reply.result = AnalysisResultResponse(
                    query_id=TASK, stock_code="600519", created_at="2026-01-01T12:00:00",
                    report={"summary": {"sentiment_score": 0}},
                )
        return httpx.Response(200, json=reply.model_dump(mode="json"))

    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(respond)) as client, patch("time.sleep"):
        task_id, duplicate = skill["submit"](client, market=True) if market else skill["submit"](client, "600519")
        assert task_id == TASK and not duplicate
        result = skill["poll"](client, task_id)
        assert result["status"] == "completed"
        if market:
            assert result["market_review_report"] == "review"
        else:
            assert result["result"]["report"]["summary"]["sentiment_score"] == 0


def test_openclaw_address_mapping_remains_optional_for_local_python():
    source = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    frontmatter = yaml.safe_load(source.split("---", 2)[1])
    metadata = frontmatter["metadata"]["openclaw"]
    assert metadata["primaryEnv"] == "DSA_BASE_URL"
    assert "DSA_BASE_URL" not in metadata.get("requires", {}).get("env", [])
    guide = (ROOT / "docs/openclaw-skill-integration.md").read_text(encoding="utf-8")
    config = next(json.loads(b) for b in re.findall(r"```json\n(.*?)\n```", guide, re.S) if '"entries"' in b)
    entry = config["skills"]["entries"][frontmatter["name"]]
    assert entry["env"][metadata["primaryEnv"]]
    assert "skills.entries.daily-stock-analysis.apiKey" in guide


@pytest.mark.parametrize("path", [
    "SKILL.md", "plugin/skills/stock_analyzer/SKILL.md", "docs/openclaw-skill-integration.md",
])
def test_skill_and_guide_scope(path):
    source = (ROOT / path).read_text(encoding="utf-8")
    assert "/portfolio/" not in source
    assert "持仓" not in source
    assert "同一进程" in source and "404" in source


def test_duplicate_responses_through_dsa_router(skill, monkeypatch):
    from api.middlewares.error_handler import add_error_handlers
    from api.v1.endpoints import analysis
    from src.services.task_queue import DuplicateTaskError, TaskInfo

    app = FastAPI()
    app.include_router(analysis.router, prefix="/api/v1/analysis")
    add_error_handlers(app)
    app.dependency_overrides[analysis.get_config_dep] = lambda: SimpleNamespace(market_review_region="cn")
    queue = Mock()
    queue.submit_tasks_batch.return_value = ([], [DuplicateTaskError("600519", TASK)])
    queue.get_task.return_value = TaskInfo(task_id=TASK, stock_code="600519")
    monkeypatch.setattr(analysis, "get_task_queue", lambda: queue)
    monkeypatch.setattr(analysis, "_try_acquire_market_review_lock", lambda config: None)

    with TestClient(app) as client:
        assert skill["submit"](client, "600519") == (None, True)
        assert skill["submit"](client, "600519", known_task_id="other") == (None, True)
        queue.get_task.assert_not_called()
        assert skill["submit"](client, "600519", known_task_id=TASK) == (TASK, True)
        assert queue.submit_tasks_batch.call_args.kwargs["notify"] is False
        assert skill["poll"](client, TASK, attempts=1)["status"] == "pending"
        queue.get_task.assert_called_once_with(TASK)
        assert skill["submit"](client, market=True) == (None, True)
        queue.submit_background_task.assert_not_called()

        # Duplicate input codes can collapse to a single 202 rather than a batch envelope.
        queue.submit_tasks_batch.return_value = ([queue.get_task.return_value], [])
        response = client.post("/api/v1/analysis/analyze", json={
            "stock_codes": ["600519", "600519"], "async_mode": True, "notify": False,
        })
        assert response.status_code == 202 and response.json()["task_id"] == TASK


@pytest.mark.parametrize("status", [409, 202, 504])
def test_uncertain_market_submission_never_reposts(skill, status):
    requests = []

    def respond(request):
        requests.append(request.method)
        return httpx.Response(status, json={"error": "other_conflict"} if status == 409 else {})

    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError if status == 202 else httpx.HTTPStatusError):
            skill["submit"](client, market=True)
    assert requests == ["POST"]


@pytest.mark.parametrize("terminal", ["cancelled", "failed"])
def test_bounded_poll_and_resume_without_submission(skill, terminal):
    requests = []

    def respond(request):
        requests.append(request.method)
        status = "cancel_requested" if len(requests) <= 12 else terminal
        return httpx.Response(200, json={"task_id": TASK, "status": status})

    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(respond)) as client, patch("time.sleep") as sleep:
        assert skill["poll"](client, TASK)["status"] == "cancel_requested"
        assert sleep.call_count == 11
        assert skill["poll"](client, TASK)["status"] == terminal
    assert requests == ["GET"] * 13


def test_poll_recovers_after_worker_miss_then_shared_history(skill, monkeypatch):
    from api.middlewares.error_handler import add_error_handlers
    from api.v1.endpoints import analysis
    from src.storage import DatabaseManager

    app = FastAPI()
    app.include_router(analysis.router, prefix="/api/v1/analysis")
    add_error_handlers(app)
    # This worker never owned the task. The accepting worker saves the report between GETs.
    queue = Mock()
    queue.get_task.return_value = None
    monkeypatch.setattr(analysis, "get_task_queue", lambda: queue)
    report = SimpleNamespace(report_type="market_review", name="Review", raw_result=None, news_content="Done")
    db = Mock()
    db.get_analysis_history.side_effect = [[], [report]]
    monkeypatch.setattr(DatabaseManager, "get_instance", lambda: db)

    with TestClient(app) as client, patch("time.sleep") as sleep:
        result = skill["poll"](client, TASK, attempts=2)
    assert result["status"] == "completed" and result["market_review_report"] == "Done"
    assert result["task_id"] == TASK
    assert [c.args for c in queue.get_task.call_args_list] == [(TASK,), (TASK,)]
    assert [c.kwargs["query_id"] for c in db.get_analysis_history.call_args_list] == [TASK, TASK]
    sleep.assert_called_once_with(5)


def test_repeated_task_misses_keep_id_for_next_turn(skill):
    requests = []

    def respond(request):
        requests.append((request.method, str(request.url)))
        if len(requests) <= 3:
            return httpx.Response(404, json={"error": "not_found", "message": f"任务 {TASK} 不存在或已过期"})
        return httpx.Response(200, json={"task_id": TASK, "status": "processing", "progress": 42})

    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(respond)) as client, patch("time.sleep") as sleep:
        first = skill["poll"](client, TASK, attempts=3)
        assert first == {"task_id": TASK, "status": None}
        assert sleep.call_count == 2
        resumed = skill["poll"](client, first["task_id"], attempts=1)
        assert resumed["status"] == "processing" and resumed["progress"] == 42
    assert requests == [("GET", BASE + "api/v1/analysis/status/" + TASK)] * 4


@pytest.mark.parametrize("status,body", [
    (404, {}),
    (404, {"detail": "Not Found"}),
    (404, {"error": "not_found"}),
    (404, {"error": "not_found", "message": "任务 other 不存在或已过期"}),
    (401, {}),
    (200, {"task_id": TASK, "status": "unknown"}),
    (200, {"task_id": "other", "status": "completed"}),
])
def test_poll_stops_on_invalid_response(skill, status, body):
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json=body))
    with httpx.Client(base_url=BASE, transport=transport) as client, patch("time.sleep") as sleep:
        with pytest.raises(ValueError if status == 200 else httpx.HTTPStatusError):
            skill["poll"](client, TASK)
        sleep.assert_not_called()


def test_spa_route_miss_stops_after_one_get(skill, tmp_path):
    from api.app import create_app

    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    # A base URL that already includes the API prefix reaches DSA's SPA fallback.
    client = TestClient(create_app(static_dir=tmp_path), base_url="https://dsa.invalid/api/v1/")
    with patch.object(client, "get", wraps=client.get) as get, patch("time.sleep") as sleep:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            skill["poll"](client, TASK)
    response = exc.value.response
    assert response.status_code == 404
    assert response.json() == {
        "error": "not_found",
        "message": f"API endpoint /api/v1/api/v1/analysis/status/{TASK} not found",
    }
    get.assert_called_once()
    sleep.assert_not_called()


def test_proxy_html_404_is_not_a_task_miss(skill):
    transport = httpx.MockTransport(lambda _: httpx.Response(404, html="<h1>Not Found</h1>"))
    with httpx.Client(base_url=BASE, transport=transport) as client, pytest.raises(httpx.HTTPStatusError):
        skill["poll"](client, TASK)


def test_redirect_never_replays_submission(skill):
    requests = []

    def respond(request):
        requests.append(request.method)
        return httpx.Response(307, headers={"Location": "/other"})

    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        with pytest.raises(httpx.HTTPStatusError):
            skill["submit"](client, "600519")
    assert requests == ["POST"]


def test_timeout_does_not_repeat_submission(skill):
    requests = []

    def respond(request):
        requests.append(request.method)
        raise httpx.ReadTimeout("Submission may already have succeeded")

    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.ReadTimeout):
            skill["submit"](client, "600519")
    assert requests == ["POST"]


@pytest.mark.parametrize("task_id", [None, "", "../tasks", "abc?other=1"])
def test_invalid_resume_id_never_sends_request(skill, task_id):
    transport = httpx.MockTransport(lambda _: pytest.fail("Unexpected HTTP request"))
    with httpx.Client(base_url=BASE, transport=transport) as client, pytest.raises(ValueError):
        skill["poll"](client, task_id)


@pytest.mark.parametrize("attempts", [0, 13])
def test_invalid_poll_limit_does_not_query(skill, attempts):
    with pytest.raises(ValueError):
        skill["poll"](None, TASK, attempts=attempts)


def test_guide_request_examples_match_schema():
    guide = (ROOT / "docs/openclaw-skill-integration.md").read_text(encoding="utf-8")
    examples = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", guide, re.S)]
    stock = AnalyzeRequest.model_validate(next(x for x in examples if "async_mode" in x))
    review = MarketReviewRequest.model_validate(next(x for x in examples if "send_notification" in x))
    assert stock.async_mode and not stock.notify
    assert not review.send_notification
