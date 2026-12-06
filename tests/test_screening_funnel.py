# -*- coding: utf-8 -*-
"""Regressions for screening watchlist promotion and batch analysis."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from multiprocessing import get_context
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.deps import get_config_dep, get_database_manager, get_system_config_service
from api.v1.endpoints.stocks import add_to_watchlist, remove_from_watchlist
from api.v1.schemas.history import WatchlistRequest
from data_provider.base import DataFetcherManager
from data_provider.yfinance_fetcher import YfinanceFetcher
from data_provider.yfinance_fundamental_adapter import YfinanceFundamentalAdapter
from src.config import Config
from src.core.config_manager import ConfigManager
from src.services.screening_funnel_service import (
    analyze_screening_candidates,
    extract_screening_candidates,
    promote_screening_to_watchlist,
)
from src.services.system_config_service import ConfigConflictError, SystemConfigService
from src.services.task_queue import AnalysisTaskQueue, DuplicateTaskError
from src.storage import DatabaseManager


def _seed_screening_run(db: DatabaseManager, run_id: str = "run-w6-1") -> None:
    db.save_screening_run({
        "run_id": run_id,
        "strategy": "dual_low",
        "market": "cn",
        "candidate_count": 3,
        "candidates": [
            {"code": "600519", "name": "贵州茅台", "score": 91.5, "close": 1520.0},
            {"code": "000858", "name": "五粮液", "score": 84.0, "close": 140.0},
            {"code": "AAPL", "name": "Apple", "score": 79.0, "close": 225.0},
        ],
    })


def test_screening_funnel_promote_analyze_and_api(tmp_path) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_funnel.db'}")
    _seed_screening_run(db)

    latest = extract_screening_candidates(None, top_n=2, db_manager=db)
    assert latest["run_id"] == "run-w6-1"
    assert [c["code"] for c in latest["candidates"]] == ["600519", "000858"]

    # Idempotent watchlist promotion skips existing 600519 and adds 000858 + AAPL
    mock_cfg_svc = MagicMock()
    mock_cfg_svc.get_watchlist_snapshot.return_value = (["600519"], "v-1")
    promoted = promote_screening_to_watchlist("run-w6-1", top_n=5, config_service=mock_cfg_svc, db_manager=db)
    assert promoted["added"] == ["000858", "AAPL"]
    assert promoted["already_present"] == ["600519"]
    assert promoted["total_watchlist"] == 3
    mock_cfg_svc.update.assert_called_once()

    # Batch analyze queues new items and isolates DuplicateTaskError cleanly
    mock_queue = MagicMock()
    mock_queue.submit_task.side_effect = [
        MagicMock(task_id="t-1", trace_id="tr-1"),
        DuplicateTaskError("000858", "existing-t-2"),
        MagicMock(task_id="t-3", trace_id="tr-3"),
    ]
    analyzed = analyze_screening_candidates("run-w6-1", top_n=5, task_queue=mock_queue, db_manager=db)
    assert [s["code"] for s in analyzed["submitted"]] == ["600519", "AAPL"]
    assert [d["code"] for d in analyzed["duplicates"]] == ["000858"]

    # FastAPI endpoints (requires SCREENING_ENABLED=true)
    app = create_app()
    app.dependency_overrides[get_database_manager] = lambda: db
    app.dependency_overrides[get_config_dep] = lambda: SimpleNamespace(screening_enabled=True)
    app.dependency_overrides[get_system_config_service] = lambda: mock_cfg_svc
    client = TestClient(app)
    resp_prom = client.post("/api/v1/screening/runs/run-w6-1/promote-watchlist", json={"top_n": 3})
    assert resp_prom.status_code == 200
    assert resp_prom.json()["ok"] is True

    mock_queue.submit_task.side_effect = None
    mock_queue.submit_task.return_value = MagicMock(task_id="t-api", trace_id="tr-api")
    with patch("src.services.task_queue.get_task_queue", return_value=mock_queue):
        resp_ana = client.post("/api/v1/screening/runs/run-w6-1/analyze-top", json={"top_n": 2})
    assert resp_ana.status_code == 200
    assert len(resp_ana.json()["submitted"]) == 2
    assert mock_queue.submit_task.call_args.kwargs["selection_source"] == "import"

    assert client.post("/api/v1/screening/runs/nonexistent-run/promote-watchlist").status_code == 404


def test_screening_funnel_enforces_feature_flag_403(tmp_path) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_disabled.db'}")
    _seed_screening_run(db)
    app = create_app()
    app.dependency_overrides[get_database_manager] = lambda: db
    app.dependency_overrides[get_config_dep] = lambda: SimpleNamespace(screening_enabled=False)
    client = TestClient(app)

    resp_prom = client.post("/api/v1/screening/runs/run-w6-1/promote-watchlist", json={"top_n": 2})
    assert resp_prom.status_code == 403
    assert resp_prom.json()["error"] == "screening_disabled"

    resp_ana = client.post("/api/v1/screening/runs/run-w6-1/analyze-top", json={"top_n": 2})
    assert resp_ana.status_code == 403
    assert resp_ana.json()["error"] == "screening_disabled"


def test_screening_funnel_accepts_real_task_queue_and_reports_submission_failures(tmp_path, monkeypatch) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_queue.db'}")
    _seed_screening_run(db)

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor") as executor:
        executor.submit.side_effect = [MagicMock(), RuntimeError("executor rejected task"), MagicMock()]
        result = analyze_screening_candidates("run-w6-1", top_n=3, task_queue=queue, db_manager=db)

    assert result["ok"] is False
    assert [task["code"] for task in result["submitted"]] == ["600519", "AAPL"]
    assert result["failed"] == [{"code": "000858", "error": "executor rejected task"}]
    for submitted in result["submitted"]:
        assert queue.get_task(submitted["task_id"]).selection_source == "import"


def test_screening_extraction_prefers_persisted_candidates_and_preserves_zero_values(tmp_path) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_candidates.db'}")
    db.save_screening_run({
        "run_id": "run-candidates",
        "strategy": "custom",
        "market": "us",
        "candidates": [
            {"code": "MSFT,AAPL", "score": 99},
            {"code": "not/a/code", "score": 98},
            {"code": "BRK-B", "score": 0, "rank_score": 78, "price": 0, "close": 100},
            {"code": "BRK.B", "score": 90},
        ],
        "results": [{"code": "MSFT", "score": 95}],
    })

    result = extract_screening_candidates("run-candidates", db_manager=db)

    assert [(row["code"], row["score"], row["price"]) for row in result["candidates"]] == [("BRK.B", 0, 0)]


@pytest.mark.parametrize(
    ("existing_code", "candidate_code", "removed_code"),
    [
        ("sh000001", "000001", "000001"),
        ("000001.SS", "000001", "000001"),
        ("000001", "sh000001", "000001.SH"),
        ("600000", "csi930955", "930955.CSI"),
    ],
)
def test_screening_funnel_preserves_index_vs_stock_normalizes_us_hyphen_and_env_fallback(
    tmp_path, monkeypatch, existing_code, candidate_code, removed_code,
) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_edge.db'}")
    db.save_screening_run({
        "run_id": "run-edge",
        "strategy": "custom",
        "market": "us",
        "candidate_count": 2,
        "results": [
            {"code": candidate_code, "score": 90.0},
            {"code": "BRK-B", "name": "Berkshire Hathaway", "score": 88.0},
        ],
    })

    # 1. The same-code index and stock can coexist; BRK-B promotes as BRK.B.
    # 2. Blank .env STOCK_LIST= falls back to process env STOCK_LIST
    env_file = tmp_path / ".env"
    env_file.write_text("STOCK_LIST=\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_file))
    monkeypatch.setenv("STOCK_LIST", f"{existing_code}，600519")
    monkeypatch.setattr(Config, "_instance", None)

    manager = ConfigManager(env_path=env_file)
    cfg_svc = SystemConfigService(manager=manager)
    promoted = promote_screening_to_watchlist("run-edge", top_n=5, config_service=cfg_svc, db_manager=db)
    assert promoted["added"] == [candidate_code, "BRK.B"]
    assert promoted["total_watchlist"] == 4

    saved_list = cfg_svc._manager.read_config_map()["STOCK_LIST"]
    assert saved_list == f"{existing_code},600519,{candidate_code},BRK.B"

    # Verify BRK.B promoted into STOCK_LIST can be deleted cleanly by existing watchlist/remove endpoint
    app = create_app()
    app.dependency_overrides[get_system_config_service] = lambda: cfg_svc
    client = TestClient(app)
    rem_resp = client.post("/api/v1/stocks/watchlist/remove", json={"stock_code": "BRK.B"})
    assert rem_resp.status_code == 200
    assert rem_resp.json()["stock_codes"] == [existing_code, "600519", candidate_code]

    rem_resp = client.post("/api/v1/stocks/watchlist/remove", json={"stock_code": removed_code})
    assert rem_resp.status_code == 200
    assert rem_resp.json()["stock_codes"] == [existing_code, "600519"]
    assert manager.read_config_map()["STOCK_LIST"] == f"{existing_code},600519"


def test_screening_analyze_top_submits_same_code_index_and_stock(tmp_path, monkeypatch) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_index.db'}")
    db.save_screening_run({
        "run_id": "run-index",
        "strategy": "custom",
        "market": "cn",
        "candidate_count": 2,
        "candidates": [{"code": "000001.SH", "score": 94}, {"code": "000001", "score": 90}],
    })
    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor") as executor:
        result = analyze_screening_candidates("run-index", task_queue=queue, db_manager=db)

    assert result["ok"] is True
    assert result["duplicates"] == []
    index, stock = result["submitted"]
    assert [index["code"], stock["code"]] == ["sh000001", "000001"]
    index_task = queue.get_task(index["task_id"])
    assert index_task.asset_type == "index"
    assert index_task.analysis_target.canonical_id == "sh000001"
    assert executor.submit.call_args_list[0].args[-1] == index_task.analysis_target


@pytest.mark.parametrize(
    ("yahoo_symbol", "canonical_code"),
    [("BRK-B", "BRK.B"), ("BAC-PL", "BAC-PL")],
)
def test_screening_us_symbol_can_be_promoted_removed_and_analyzed(
    tmp_path, monkeypatch, yahoo_symbol, canonical_code,
) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_us.db'}")
    db.save_screening_run({
        "run_id": "run-us",
        "strategy": "custom",
        "market": "us",
        "candidate_count": 1,
        "candidates": [{"code": yahoo_symbol, "score": 90.0}],
    })
    env_path = tmp_path / "watchlist.env"
    env_path.write_text("STOCK_LIST=AAPL\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_path))
    monkeypatch.setenv("STOCK_LIST", "AAPL")
    monkeypatch.setattr(Config, "_instance", None)
    service = SystemConfigService(manager=ConfigManager(env_path=env_path))
    app = create_app()
    app.dependency_overrides[get_database_manager] = lambda: db
    app.dependency_overrides[get_config_dep] = lambda: SimpleNamespace(screening_enabled=True)
    app.dependency_overrides[get_system_config_service] = lambda: service
    client = TestClient(app)

    promoted = client.post("/api/v1/screening/runs/run-us/promote-watchlist")
    assert promoted.status_code == 200
    assert promoted.json()["added"] == [canonical_code]
    assert client.get("/api/v1/stocks/watchlist").json()["stock_codes"] == ["AAPL", canonical_code]
    removed = client.post("/api/v1/stocks/watchlist/remove", json={"stock_code": canonical_code})
    assert removed.status_code == 200
    assert removed.json()["stock_codes"] == ["AAPL"]

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"), patch("src.services.task_queue.get_task_queue", return_value=queue):
        response = client.post("/api/v1/screening/runs/run-us/analyze-top")

    assert response.status_code == 200
    submitted, = response.json()["submitted"]
    assert submitted["code"] == canonical_code
    task = queue.get_task(submitted["task_id"])
    assert task is not None
    raw = pd.DataFrame(
        {"Open": [480.0], "High": [482.0], "Low": [477.0], "Close": [481.0], "Volume": [1200]},
        index=pd.DatetimeIndex(["2026-05-26"], name="Date"),
    )
    download_data = raw.copy()
    download_data.columns = pd.MultiIndex.from_product([raw.columns, [yahoo_symbol]])
    with patch("yfinance.download", return_value=download_data) as download:
        data, source = DataFetcherManager(fetchers=[YfinanceFetcher()]).get_daily_data(
            task.stock_code, start_date="2026-05-25", end_date="2026-05-27",
        )
    assert download.call_args.kwargs["tickers"] == yahoo_symbol
    assert source == "YfinanceFetcher"
    assert data["close"].tolist() == [481.0]

    ticker = MagicMock(fast_info=None, info={"shortName": canonical_code, "currency": "USD"})
    ticker.history.return_value = raw
    with patch("yfinance.Ticker", return_value=ticker) as get_ticker:
        quote = YfinanceFetcher().get_realtime_quote(task.stock_code)
        get_ticker.assert_called_once_with(yahoo_symbol)
        assert quote.code == canonical_code
        assert quote.market == "us"
        assert quote.price == 481.0

        get_ticker.reset_mock()
        YfinanceFundamentalAdapter().get_fundamental_bundle(task.stock_code)
        get_ticker.assert_called_once_with(yahoo_symbol)


def test_legacy_watchlist_entry_is_idempotent_and_can_be_analyzed_in_home_batch(tmp_path, monkeypatch) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_legacy.db'}")
    db.save_screening_run({
        "run_id": "run-legacy",
        "strategy": "custom",
        "market": "us",
        "candidate_count": 1,
        "candidates": [{"code": "BRK-B", "score": 90.0}],
    })
    env_path = tmp_path / "watchlist.env"
    env_path.write_text("STOCK_LIST=BRK-B,AAPL\n", encoding="utf-8")
    service = SystemConfigService(manager=ConfigManager(env_path=env_path))
    app = create_app()
    app.dependency_overrides[get_system_config_service] = lambda: service
    client = TestClient(app)

    promoted = promote_screening_to_watchlist("run-legacy", config_service=service, db_manager=db)
    assert promoted["added"] == []
    assert promoted["already_present"] == ["BRK.B"]
    watchlist = client.get("/api/v1/stocks/watchlist").json()["stock_codes"]
    assert watchlist == ["BRK-B", "AAPL"]

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"), patch("api.v1.endpoints.analysis.get_task_queue", return_value=queue):
        response = client.post("/api/v1/analysis/analyze", json={"stock_codes": watchlist, "async_mode": True})

    assert response.status_code == 202
    assert [task["stock_code"] for task in response.json()["accepted"]] == ["BRK.B", "AAPL"]


def _add_to_watchlist_in_worker(attempted, saved) -> None:
    manager = ConfigManager()
    apply_updates = manager.apply_updates

    def notify_write_attempt(*args, **kwargs):
        attempted.set()
        return apply_updates(*args, **kwargs)

    with patch.object(manager, "apply_updates", side_effect=notify_write_attempt):
        service = SystemConfigService(manager=manager)
        result = add_to_watchlist(WatchlistRequest(stock_code="000858"), service=service)
    saved.set()
    assert result.stock_codes == ["600519", "300750", "000858"]


def test_promotion_and_watchlist_add_serialize_across_processes(tmp_path, monkeypatch) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_multiprocess.db'}")
    db.save_screening_run({
        "run_id": "run-multiprocess",
        "strategy": "custom",
        "market": "cn",
        "candidate_count": 1,
        "candidates": [{"code": "300750", "score": 90.0}],
    })
    env_path = tmp_path / "watchlist.env"
    env_path.write_text("STOCK_LIST=600519\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_path))
    monkeypatch.setenv("STOCK_LIST", "600519")
    monkeypatch.setattr(Config, "_instance", None)
    manager = ConfigManager(env_path=env_path)
    service = SystemConfigService(manager=manager)

    context = get_context("spawn")
    attempted, saved = context.Event(), context.Event()
    worker = context.Process(target=_add_to_watchlist_in_worker, args=(attempted, saved))
    paused, resume = Event(), Event()
    atomic_upsert = manager._atomic_upsert

    def pause_before_write(updates):
        paused.set()
        assert resume.wait(20)
        atomic_upsert(updates)

    with patch.object(manager, "_atomic_upsert", side_effect=pause_before_write):
        with ThreadPoolExecutor(max_workers=1) as executor:
            promotion = executor.submit(
                promote_screening_to_watchlist, "run-multiprocess", config_service=service, db_manager=db,
            )
            try:
                assert paused.wait(10)
                worker.start()
                assert attempted.wait(15)
                assert not saved.wait(0.25)
            finally:
                resume.set()
                if worker.pid is not None:
                    worker.join(10)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(5)
            assert promotion.result(timeout=5)["added"] == ["300750"]

    assert worker.exitcode == 0
    assert saved.is_set()
    assert manager.read_config_map()["STOCK_LIST"] == "600519,300750,000858"


def _clear_watchlist_in_worker() -> None:
    response = remove_from_watchlist(WatchlistRequest(stock_code="600519"), service=SystemConfigService())
    assert response.stock_codes == []


def test_promotion_does_not_restore_code_cleared_by_another_process(tmp_path, monkeypatch) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_cleared.db'}")
    db.save_screening_run({
        "run_id": "run-cleared",
        "strategy": "custom",
        "market": "cn",
        "candidates": [{"code": "300750"}],
    })
    env_path = tmp_path / "watchlist.env"
    env_path.write_text("STOCK_LIST=\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_path))
    monkeypatch.setenv("STOCK_LIST", "600519")
    monkeypatch.setattr(Config, "_instance", None)

    worker = get_context("spawn").Process(target=_clear_watchlist_in_worker)
    worker.start()
    try:
        worker.join(20)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(5)

    assert os.environ["STOCK_LIST"] == "600519"
    service = SystemConfigService()
    assert service.get_watchlist_snapshot()[0] == []
    promoted = promote_screening_to_watchlist("run-cleared", config_service=service, db_manager=db)
    assert promoted["added"] == ["300750"]
    assert service.get_watchlist_snapshot()[0] == ["300750"]


@pytest.mark.parametrize(
    ("pause_at", "expected"),
    [
        ("promotion_write", ["600519", "300750", "000858"]),
        ("home_snapshot", ["600519", "300750", "000858"]),
        ("promotion_validation", ["300750"]),
    ],
)
def test_watchlist_concurrent_home_and_promotion(
    tmp_path, monkeypatch, pause_at, expected,
) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_concurrent.db'}")
    db.save_screening_run({
        "run_id": "run-concurrent",
        "strategy": "custom",
        "market": "cn",
        "candidate_count": 1,
        "candidates": [{"code": "300750", "name": "宁德时代", "score": 90.0}],
    })
    clear_env_fallback = pause_at == "promotion_validation"
    env_path = tmp_path / "watchlist.env"
    env_path.write_text("STOCK_LIST=\n" if clear_env_fallback else "STOCK_LIST=600519\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_path))
    monkeypatch.setenv("STOCK_LIST", "600519")
    monkeypatch.setattr(Config, "_instance", None)
    promotion = SystemConfigService(manager=ConfigManager(env_path=env_path))
    home = SystemConfigService(manager=ConfigManager(env_path=env_path))
    initial_version = home._manager.get_config_version()

    paused = Event()
    resume = Event()

    owner, method = {
        "promotion_write": (promotion._manager, "_atomic_upsert"),
        "home_snapshot": (home, "get_watchlist_snapshot"),
        "promotion_validation": (promotion, "_collect_issues"),
    }[pause_at]
    original = getattr(owner, method)

    def pause_once(*args, **kwargs):
        # Intercept persistence after the last version check, or pause after
        # returning the real snapshot/validation for the other interleavings.
        if pause_at != "promotion_write":
            result = original(*args, **kwargs)
        if not paused.is_set():
            paused.set()
            assert resume.wait(10)
        return original(*args, **kwargs) if pause_at == "promotion_write" else result

    monkeypatch.setattr(owner, method, pause_once)

    def promote():
        return promote_screening_to_watchlist("run-concurrent", config_service=promotion, db_manager=db)

    def edit_home():
        if clear_env_fallback:
            return remove_from_watchlist(WatchlistRequest(stock_code="600519"), service=home)
        return add_to_watchlist(WatchlistRequest(stock_code="000858"), service=home)

    promotion_first = pause_at != "home_snapshot"
    first, second = (promote, edit_home) if promotion_first else (edit_home, promote)
    with ThreadPoolExecutor(max_workers=2) as executor:
        future = executor.submit(first)
        try:
            assert paused.wait(10)
            if pause_at == "promotion_write":
                home_lock_requested = Event()
                original_lock = home._manager.locked

                def notify_home_lock():
                    home_lock_requested.set()
                    return original_lock()

                monkeypatch.setattr(home._manager, "locked", notify_home_lock)
                home_future = executor.submit(second)
                assert home_lock_requested.wait(10)
                with pytest.raises(FutureTimeoutError):
                    home_future.result(timeout=0.25)
            else:
                second_result = second()
                if clear_env_fallback:
                    assert home._manager.get_config_version() != initial_version
        finally:
            resume.set()
        first_result = future.result(timeout=10)
        if pause_at == "promotion_write":
            second_result = home_future.result(timeout=10)

    promoted, edited = (first_result, second_result) if promotion_first else (second_result, first_result)
    assert promoted["added"] == ["300750"]
    if clear_env_fallback:
        assert edited.stock_codes == []
    else:
        assert "000858" in edited.stock_codes
    assert home._manager.read_config_map()["STOCK_LIST"].split(",") == expected
    assert Config.get_instance().stock_list == expected


def test_screening_funnel_retries_on_config_conflict_to_preserve_concurrent_adds(tmp_path) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_conflict.db'}")
    _seed_screening_run(db)

    svc = MagicMock()
    svc.get_watchlist_snapshot.side_effect = [
        (["600519"], "v1"),
        (["600519", "300750"], "v2"),
    ]
    svc.update.side_effect = [ConfigConflictError("v2"), {"updated_keys": ["STOCK_LIST"]}]

    promoted = promote_screening_to_watchlist("run-w6-1", top_n=2, config_service=svc, db_manager=db)
    assert promoted["added"] == ["000858"]
    assert svc.update.call_count == 2
    final_items = svc.update.call_args.kwargs["items"]
    assert final_items == [{"key": "STOCK_LIST", "value": "600519,300750,000858"}]


def test_screening_promotion_retries_a_torn_file_read(tmp_path, monkeypatch) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_torn.db'}")
    _seed_screening_run(db)
    env_path = tmp_path / ".env"
    env_path.write_text("STOCK_LIST=600519\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_path))
    monkeypatch.setenv("STOCK_LIST", "600519")
    monkeypatch.setattr(Config, "_instance", None)
    manager = ConfigManager(env_path=env_path)
    service = SystemConfigService(manager=manager)
    original_read = manager.read_config_map

    def replace_during_first_read():
        monkeypatch.setattr(manager, "read_config_map", original_read)
        values = original_read()
        env_path.write_text("STOCK_LIST=600519,300750\n", encoding="utf-8")
        return values

    monkeypatch.setattr(manager, "read_config_map", replace_during_first_read)
    result = promote_screening_to_watchlist("run-w6-1", top_n=2, config_service=service, db_manager=db)

    assert result["added"] == ["000858"]
    assert manager.read_config_map()["STOCK_LIST"] == "600519,300750,000858"


def test_screening_promotion_returns_409_after_four_conflicts(tmp_path) -> None:
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_contended.db'}")
    _seed_screening_run(db)
    service = MagicMock()
    service.get_watchlist_snapshot.return_value = (["600519"], "v1")
    service.update.side_effect = ConfigConflictError("v2")
    app = create_app()
    app.dependency_overrides[get_database_manager] = lambda: db
    app.dependency_overrides[get_config_dep] = lambda: SimpleNamespace(screening_enabled=True)
    app.dependency_overrides[get_system_config_service] = lambda: service

    response = TestClient(app).post("/api/v1/screening/runs/run-w6-1/promote-watchlist")

    assert response.status_code == 409
    assert response.json()["error"] == "config_conflict"
    assert service.get_watchlist_snapshot.call_count == service.update.call_count == 4


def test_builtin_screening_strategies_declare_valid_analysis_skills() -> None:
    from src.agent.skills.base import _BUILTIN_SKILLS_DIR, load_skills_from_directory
    from src.services.screening.strategy import list_strategies

    builtin_skill_ids = {skill.name for skill in load_skills_from_directory(_BUILTIN_SKILLS_DIR)}
    screening_strategies = list_strategies()
    assert len(screening_strategies) >= 10

    for strat in screening_strategies:
        assert strat.analysis_skills, f"Screening strategy '{strat.name}' should declare analysis_skills"
        invalid = [sk for sk in strat.analysis_skills if sk not in builtin_skill_ids]
        assert invalid == [], f"Screening strategy '{strat.name}' references unknown skills: {invalid}"


def test_analyze_screening_candidates_forwards_strategy_analysis_skills(tmp_path, monkeypatch) -> None:
    from src.services.screening.dsa import call_dsa_analysis

    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_skills.db'}")
    db.save_screening_run({
        "run_id": "run-oversold",
        "strategy": "oversold_reversal",
        "market": "cn",
        "candidate_count": 2,
        "candidates": [
            {"code": "600519", "name": "贵州茅台", "score": 88.0},
            {"code": "000858", "name": "五粮液", "score": 83.0},
        ],
    })
    db.save_screening_run({
        "run_id": "run-custom-unmapped",
        "strategy": "custom_unmapped",
        "market": "cn",
        "candidate_count": 1,
        "candidates": [{"code": "300750", "name": "宁德时代", "score": 86.0}],
    })

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"):
        oversold_res = analyze_screening_candidates(
            "run-oversold",
            top_n=2,
            task_queue=queue,
            db_manager=db,
        )
        unmapped_res = analyze_screening_candidates(
            "run-custom-unmapped",
            top_n=1,
            task_queue=queue,
            db_manager=db,
        )

    assert oversold_res["ok"] is True
    assert oversold_res["strategy"] == "oversold_reversal"
    assert oversold_res["analysis_skills"] == ["bottom_volume", "rsi_mean_reversion"]
    for item in oversold_res["submitted"]:
        task = queue.get_task(item["task_id"])
        assert task is not None
        assert task.selection_source == "import"
        assert task.skills == ["bottom_volume", "rsi_mean_reversion"]

    assert unmapped_res["ok"] is True
    assert unmapped_res["analysis_skills"] == []
    unmapped_task = queue.get_task(unmapped_res["submitted"][0]["task_id"])
    assert unmapped_task is not None
    assert unmapped_task.skills is None

    # Sync L3 DSA post-analysis helper also forwards analysis_skills only when non-empty
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"summary": "ok"}
    with patch("src.services.screening.dsa.requests.post", return_value=mock_resp) as mock_post:
        call_dsa_analysis(
            "https://dsa.example/api/v1/analysis/analyze",
            stock_code="600519",
            analysis_skills=["rsi_mean_reversion", "expectation_repricing"],
        )
        assert mock_post.call_args.kwargs["json"]["skills"] == [
            "rsi_mean_reversion",
            "expectation_repricing",
        ]
        call_dsa_analysis(
            "https://dsa.example/api/v1/analysis/analyze",
            stock_code="600519",
            analysis_skills=[],
        )
        assert "skills" not in mock_post.call_args.kwargs["json"]


def test_screening_run_persists_analysis_skills_snapshot_without_yaml_drift(tmp_path, monkeypatch) -> None:
    """OR-COR-5a247ef9 / OR-COR-e8ad1f0a: persisted run analysis_skills must not drift when YAML changes."""
    from src.services.screening_service import ScreeningService

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir()
    strategy_file = strategies_dir / "custom_growth.yaml"
    strategy_file.write_text(
        """name: custom_growth
display_name: Custom Growth
description: Test custom strategy
analysis_skills:
  - growth_quality
screening:
  enabled: true
  market_scope: [cn]
  max_output: 5
""",
        encoding="utf-8",
    )
    empty_strategy_file = strategies_dir / "custom_empty.yaml"
    empty_strategy_file.write_text(
        """name: custom_empty
display_name: Custom Empty
description: Test explicit empty skills
analysis_skills: []
screening:
  enabled: true
  market_scope: [cn]
  max_output: 5
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("STRATEGIES_DIR", str(strategies_dir))

    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_persist.db'}")
    cfg = SimpleNamespace(screening_enabled=True)
    service = ScreeningService(config=cfg, db_manager=db)

    def _fake_screen(strategy_name, market, max_results, config, **kwargs):
        from src.services.screening.config import Config as ScreeningRuntimeConfig
        from src.services.screening.models import Pick, ScreenResult
        from src.services.screening.normalize import normalize_analysis_skills
        from src.services.screening.strategy import load_all_strategies

        strat = load_all_strategies(ScreeningRuntimeConfig.from_env().strategies_dir)[strategy_name]
        pick_code = "600519" if strategy_name == "custom_growth" else "000858"
        pick_name = "贵州茅台" if strategy_name == "custom_growth" else "五粮液"
        return ScreenResult(
            strategy=strategy_name,
            market=market,
            strategy_version=strat.version,
            strategy_category=strat.category,
            analysis_skills=normalize_analysis_skills(strat.analysis_skills),
            snapshot_count=10,
            after_filter_count=2,
            picks=[Pick(rank=1, code=pick_code, name=pick_name, final_score=90.0, screen_score=90.0)],
            run_id=f"run-{strategy_name}",
        )

    with patch("src.services.screening_service._call_screening_screen", side_effect=_fake_screen), \
         patch("src.services.screening_service._enrich_candidates_with_dsa", side_effect=lambda cands, **kw: (cands, {"enabled": False})):
        growth_resp = service.screen(strategy="custom_growth", market="cn", max_results=5)
        empty_resp = service.screen(strategy="custom_empty", market="cn", max_results=5)

    assert growth_resp["analysis_skills"] == ["growth_quality"]
    assert empty_resp["analysis_skills"] == []

    # Mutate both YAML files AFTER the runs completed, then delete one YAML completely
    strategy_file.write_text(
        """name: custom_growth
display_name: Custom Growth
description: Mutated strategy
analysis_skills:
  - bull_trend
screening:
  enabled: true
  market_scope: [cn]
  max_output: 5
""",
        encoding="utf-8",
    )
    empty_strategy_file.write_text(
        """name: custom_empty
display_name: Custom Empty
description: Later added mapping
analysis_skills:
  - bull_trend
screening:
  enabled: true
  market_scope: [cn]
  max_output: 5
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"):
        # Mutated YAML must not affect persisted run-custom_growth
        extracted_growth = extract_screening_candidates("run-custom_growth", top_n=5, db_manager=db)
        assert extracted_growth["analysis_skills"] == ["growth_quality"]
        batch_growth = analyze_screening_candidates("run-custom_growth", top_n=1, task_queue=queue, db_manager=db)
        assert batch_growth["analysis_skills"] == ["growth_quality"]
        assert queue.get_task(batch_growth["submitted"][0]["task_id"]).skills == ["growth_quality"]

        # Deleting the YAML entirely must still preserve the run's persisted skills
        strategy_file.unlink()
        extracted_after_delete = extract_screening_candidates("run-custom_growth", top_n=5, db_manager=db)
        assert extracted_after_delete["analysis_skills"] == ["growth_quality"]

        # Explicitly persisted empty list [] must NOT pick up newly added YAML mappings
        extracted_empty = extract_screening_candidates("run-custom_empty", top_n=5, db_manager=db)
        assert extracted_empty["analysis_skills"] == []
        batch_empty = analyze_screening_candidates("run-custom_empty", top_n=1, task_queue=queue, db_manager=db)
        assert batch_empty["analysis_skills"] == []
        assert queue.get_task(batch_empty["submitted"][0]["task_id"]).skills is None


def test_screening_skills_deduplicated_and_unknown_excluded_from_specialist_consensus(tmp_path, monkeypatch) -> None:
    """OR-COR-85b803d5 & OR-COR-1291fc53 / OR-COR-b9e077b3: deduplicate and filter uninstalled skills."""
    from src.agent.factory import get_skill_manager
    from src.agent.orchestrator import AgentOrchestrator
    from src.agent.protocols import AgentContext, AgentOpinion
    from src.agent.skills.aggregator import SkillAggregator
    from src.agent.skills.router import SkillRouter
    from src.services.screening.dsa import call_dsa_analysis
    from src.services.screening.strategy import load_strategy

    # 1. Strategy YAML loader + post-analysis DSA + batch queue all deduplicate consistently
    custom_yaml = tmp_path / "dup_and_unknown.yaml"
    custom_yaml.write_text(
        """name: dup_and_unknown
display_name: Dup And Unknown
description: Test duplicate and uninstalled skills
analysis_skills:
  - growth_quality
  - " growth_quality "
  - value_repair
  - rsi_mean_reversion
screening:
  enabled: true
  market_scope: [cn]
""",
        encoding="utf-8",
    )
    loaded = load_strategy(custom_yaml)
    assert loaded.analysis_skills == ["growth_quality", "value_repair", "rsi_mean_reversion"]

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"summary": "ok"}
    with patch("src.services.screening.dsa.requests.post", return_value=mock_resp) as mock_post:
        call_dsa_analysis(
            "https://dsa.example/api/v1/analysis/analyze",
            stock_code="600519",
            analysis_skills=["growth_quality", "growth_quality", "rsi_mean_reversion"],
        )
        assert mock_post.call_args.kwargs["json"]["skills"] == [
            "growth_quality",
            "rsi_mean_reversion",
        ]

    # Batch queue filters out uninstalled value_repair and deduplicates
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_unknown.db'}")
    db.save_screening_run({
        "run_id": "run-mixed-unknown",
        "strategy": "dup_and_unknown",
        "market": "cn",
        "analysis_skills": ["growth_quality", "growth_quality", "value_repair", "rsi_mean_reversion"],
        "candidate_count": 1,
        "candidates": [{"code": "600519", "name": "贵州茅台", "score": 88.0}],
    })
    db.save_screening_run({
        "run_id": "run-all-unknown",
        "strategy": "all_unknown",
        "market": "cn",
        "analysis_skills": ["value_repair", "not_installed_skill"],
        "candidate_count": 1,
        "candidates": [{"code": "000858", "name": "五粮液", "score": 84.0}],
    })

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"):
        mixed_res = analyze_screening_candidates("run-mixed-unknown", top_n=1, task_queue=queue, db_manager=db)
        all_unknown_res = analyze_screening_candidates("run-all-unknown", top_n=1, task_queue=queue, db_manager=db)

    assert mixed_res["analysis_skills"] == ["growth_quality", "rsi_mean_reversion"]
    assert queue.get_task(mixed_res["submitted"][0]["task_id"]).skills == [
        "growth_quality",
        "rsi_mean_reversion",
    ]
    assert all_unknown_res["analysis_skills"] == []
    assert queue.get_task(all_unknown_res["submitted"][0]["task_id"]).skills is None

    # 2. Receiving side (SkillRouter + AgentOrchestrator specialist mode + SkillAggregator)
    skill_manager = get_skill_manager(SimpleNamespace(agent_skill_dir=None))
    router = SkillRouter(skill_manager=skill_manager)

    ctx = AgentContext(query="Analyze 600519", stock_code="600519")
    ctx.meta["skills_requested"] = [
        "growth_quality",
        "growth_quality",
        "value_repair",
        "rsi_mean_reversion",
    ]
    selected = router.select_skills(ctx, max_count=4)
    assert selected == ["growth_quality", "rsi_mean_reversion"]

    orch = AgentOrchestrator(
        tool_registry=MagicMock(),
        llm_adapter=MagicMock(),
        mode="specialist",
        skill_manager=skill_manager,
    )
    specialists = orch._build_specialist_agents(ctx)
    assert [agent.skill_id for agent in specialists] == ["growth_quality", "rsi_mean_reversion"]

    # Consensus receives exactly one vote per installed specialist (no duplicate weight, no unknown skill)
    for agent in specialists:
        ctx.add_opinion(
            AgentOpinion(
                agent_name=agent.agent_name,
                signal="buy",
                confidence=0.8,
                reasoning=f"{agent.skill_id} ok",
            )
        )
    consensus = SkillAggregator().aggregate(ctx)
    assert consensus is not None
    assert consensus.raw_data["skill_count"] == 2
    assert set(consensus.raw_data["individual_signals"].keys()) == {
        "skill_growth_quality",
        "skill_rsi_mean_reversion",
    }

    # All-unknown requested skills fall back cleanly to installed default skills (never phantom specialists)
    ctx_unknown_only = AgentContext(query="Analyze 600519", stock_code="600519")
    ctx_unknown_only.meta["skills_requested"] = ["value_repair"]
    fallback_selected = router.select_skills(ctx_unknown_only, max_count=3)
    assert fallback_selected
    assert "value_repair" not in fallback_selected
    assert all(skill_manager.get(sid) is not None for sid in fallback_selected)


def test_pipeline_does_not_inject_unknown_or_duplicate_skills_into_agent_context() -> None:
    """OR-COR-b9e077b3: StockAnalysisPipeline._analyze_with_agent validates initial_context['skills']."""
    from src.core.pipeline import StockAnalysisPipeline
    from src.enums import ReportType

    mock_cfg = MagicMock()
    mock_cfg.agent_mode = True
    mock_cfg.agent_skill_dir = None
    mock_cfg.agent_skills = []
    mock_cfg.report_language = "zh"
    mock_cfg.max_workers = 1
    mock_cfg.bocha_api_keys = []
    mock_cfg.tavily_api_keys = []
    mock_cfg.brave_api_keys = []
    mock_cfg.serpapi_keys = []
    mock_cfg.searxng_base_urls = []
    mock_cfg.searxng_public_instances_enabled = False
    mock_cfg.news_max_age_days = 7
    mock_cfg.enable_realtime_quote = False
    mock_cfg.enable_chip_distribution = False
    mock_cfg.realtime_source_priority = []
    mock_cfg.save_context_snapshot = False

    captured_contexts = []

    def _fake_executor_run(task, context=None, **kwargs):
        captured_contexts.append(dict(context or {}))
        return SimpleNamespace(success=False, error="stop_after_capture", content="", dashboard=None)

    fake_executor = MagicMock()
    fake_executor.run.side_effect = _fake_executor_run

    with patch("src.core.pipeline.get_db"), \
         patch("src.core.pipeline.DataFetcherManager"), \
         patch("src.core.pipeline.GeminiAnalyzer"), \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService"), \
         patch("src.agent.factory.build_agent_executor", return_value=fake_executor):
        pipeline = StockAnalysisPipeline(
            config=mock_cfg,
            analysis_skills=["growth_quality", "growth_quality", "value_repair"],
        )
        pipeline._analyze_with_agent("600519", ReportType.SIMPLE, "q-valid", "贵州茅台", None, None)

        pipeline_all_unknown = StockAnalysisPipeline(
            config=mock_cfg,
            analysis_skills=["value_repair"],
        )
        pipeline_all_unknown._analyze_with_agent("600519", ReportType.SIMPLE, "q-unknown", "贵州茅台", None, None)

    assert captured_contexts[0]["skills"] == ["growth_quality"]
    assert "skills" not in captured_contexts[1]


def test_hermes_only_and_agent_disabled_deployments_stay_on_standard_generation_with_skills(tmp_path, monkeypatch) -> None:
    """OR-COM-8467ad41 / OR-COM-70205745: screening skills must NOT break Hermes-only / AGENT_MODE=false deployments."""
    from src.analyzer import AnalysisResult, GeminiAnalyzer
    from src.core.pipeline import StockAnalysisPipeline
    from src.enums import ReportType
    from src.services.screening.dsa import analyze_picks_with_dsa, apply_dsa_overlay
    from src.services.screening.models import Pick

    hermes_config = Config()
    hermes_config.agent_mode = False
    hermes_config._agent_mode_explicit = True
    hermes_config.agent_skills = []
    hermes_config.agent_backend = "auto"
    hermes_config.agent_generation_backend = "auto"
    hermes_config.generation_backend = "litellm"
    hermes_config.agent_litellm_model = ""
    hermes_config.litellm_model = "openai/hermes-agent"
    hermes_config.litellm_fallback_models = []
    hermes_config.llm_model_list = [
        {
            "model_name": "openai/hermes-agent",
            "litellm_params": {
                "model": "openai/hermes-agent",
                "api_key": "sk-hermes",
                "api_base": "http://127.0.0.1:8642/v1",
            },
            "model_info": {"dsa_channel": "hermes"},
        }
    ]
    hermes_config.enable_realtime_quote = False
    hermes_config.enable_chip_distribution = False
    hermes_config.save_context_snapshot = False
    hermes_config.report_language = "zh"

    assert hermes_config.is_agent_available() is False

    # Also verify generation-only local CLI config (e.g. codex_cli with no LiteLLM model)
    cli_config = Config()
    cli_config.agent_mode = False
    cli_config._agent_mode_explicit = False
    cli_config.agent_skills = []
    cli_config.agent_backend = "auto"
    cli_config.agent_generation_backend = "auto"
    cli_config.generation_backend = "codex_cli"
    cli_config.agent_litellm_model = ""
    cli_config.litellm_model = ""
    cli_config.llm_model_list = []
    assert cli_config.is_agent_available() is False

    # 1. Pipeline routes to standard GeminiAnalyzer (NOT _analyze_with_agent) and injects skill prompts
    captured_system_prompts: list[str] = []

    def _fake_standard_analyze(self_analyzer, context, news_context=None, **kwargs):
        prompt = self_analyzer._get_analysis_system_prompt("zh", context.get("code", "600519"))
        captured_system_prompts.append(prompt)
        return AnalysisResult(
            code=str(context.get("code", "600519")),
            name=str(context.get("stock_name", "贵州茅台")),
            sentiment_score=78,
            trend_prediction="看多",
            operation_advice="买入",
            analysis_summary="Standard Hermes generation succeeded with dual_low skills",
            success=True,
        )

    for cfg in (hermes_config, cli_config):
        with patch("src.core.pipeline.get_db") as mock_get_db, \
             patch("src.core.pipeline.DataFetcherManager") as mock_fm_cls, \
             patch("src.core.pipeline.NotificationService"), \
             patch("src.core.pipeline.SearchService") as mock_search_cls, \
             patch.object(StockAnalysisPipeline, "_load_daily_market_context", return_value=None), \
             patch.object(GeminiAnalyzer, "_init_litellm", return_value=None), \
             patch.object(GeminiAnalyzer, "analyze", _fake_standard_analyze):
            mock_db = MagicMock()
            mock_db.get_analysis_context.return_value = {
                "code": "600519",
                "stock_name": "贵州茅台",
                "today": {"close": 1520.0},
            }
            mock_db.get_data_range.return_value = []
            mock_get_db.return_value = mock_db
            mock_fm_cls.return_value.get_stock_name.return_value = "贵州茅台"
            mock_fm_cls.return_value.get_realtime_quote.return_value = None
            mock_fm_cls.return_value.get_chip_distribution.return_value = None
            mock_fm_cls.return_value.get_fundamental_context.return_value = {"status": "not_supported"}
            mock_search_cls.return_value.is_available = False

            pipeline = StockAnalysisPipeline(
                config=cfg,
                analysis_skills=["rsi_mean_reversion", "expectation_repricing"],
            )
            with patch.object(
                pipeline,
                "_analyze_with_agent",
                side_effect=AssertionError("Agent mode must not be auto-enabled when unavailable/disabled"),
            ):
                res = pipeline.analyze_stock("600519", ReportType.SIMPLE, "q-hermes")

            assert res is not None
            assert res.success is True
            assert res.operation_advice == "买入"

    # Standard generation prompt actually received the dual_low screening skills
    assert len(captured_system_prompts) == 2
    assert any("RSI" in p or "超卖" in p or "rsi_mean_reversion" in p for p in captured_system_prompts)

    # 2. End-to-end sync DSA post-analysis against real FastAPI /api/v1/analysis/analyze on Hermes-only config
    app = create_app()
    client = TestClient(app)

    def _client_post(url, json=None, timeout=None):
        resp = client.post("/api/v1/analysis/analyze", json=json)
        wrapper = MagicMock()
        wrapper.status_code = resp.status_code
        wrapper.raise_for_status = lambda: (
            (_ for _ in ()).throw(RuntimeError(f"HTTP {resp.status_code}: {resp.text}"))
            if resp.status_code >= 400
            else None
        )
        wrapper.json.return_value = resp.json()
        return wrapper

    with patch("src.config.get_config", return_value=hermes_config), \
         patch("api.deps.get_config", return_value=hermes_config), \
         patch("src.core.pipeline.get_db") as mock_get_db, \
         patch("src.core.pipeline.DataFetcherManager") as mock_fm_cls, \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService") as mock_search_cls, \
         patch("api.v1.endpoints.analysis._load_sync_fundamental_sources", return_value=(None, None, None)), \
         patch.object(StockAnalysisPipeline, "_load_daily_market_context", return_value=None), \
         patch.object(GeminiAnalyzer, "_init_litellm", return_value=None), \
         patch.object(GeminiAnalyzer, "analyze", _fake_standard_analyze), \
         patch.object(
             StockAnalysisPipeline,
             "_analyze_with_agent",
             side_effect=AssertionError("Sync DSA on Hermes-only must not enter Agent mode"),
         ), \
         patch("src.services.screening.dsa.requests.post", side_effect=_client_post):
        mock_db = MagicMock()
        mock_db.get_analysis_context.return_value = {
            "code": "600519",
            "stock_name": "贵州茅台",
            "today": {"close": 1520.0},
        }
        mock_db.get_data_range.return_value = []
        mock_db.has_today_data.return_value = True
        mock_get_db.return_value = mock_db
        mock_fm_cls.return_value.get_stock_name.return_value = "贵州茅台"
        mock_fm_cls.return_value.get_realtime_quote.return_value = None
        mock_fm_cls.return_value.get_chip_distribution.return_value = None
        mock_fm_cls.return_value.get_fundamental_context.return_value = {"status": "not_supported"}
        mock_search_cls.return_value.is_available = False

        picks = [Pick(rank=1, code="600519", name="贵州茅台", final_score=80.0, screen_score=80.0)]
        analyzed, degradation = analyze_picks_with_dsa(
            picks,
            run_id="run-hermes-dsa",
            api_url="http://testserver",
            max_picks=1,
            analysis_skills=["rsi_mean_reversion", "expectation_repricing"],
        )
        rescored = apply_dsa_overlay(analyzed)

    assert degradation == []
    assert rescored[0].deep_analysis_status == "completed"
    assert rescored[0].final_score > 80.0

    # 3. End-to-end batch analyze_screening_candidates -> real TaskQueue worker on Hermes-only config
    from src.services.task_queue import TaskStatus

    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_hermes_batch.db'}")
    db.save_screening_run({
        "run_id": "run-hermes-dual-low",
        "strategy": "dual_low",
        "market": "cn",
        "analysis_skills": ["rsi_mean_reversion", "expectation_repricing"],
        "candidate_count": 1,
        "candidates": [{"code": "600519", "name": "贵州茅台", "score": 88.0}],
    })
    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"):
        batch_res = analyze_screening_candidates(
            "run-hermes-dual-low",
            top_n=1,
            task_queue=queue,
            db_manager=db,
        )
    assert batch_res["ok"] is True
    task_id = batch_res["submitted"][0]["task_id"]
    task = queue.get_task(task_id)
    assert task is not None
    assert task.skills == ["rsi_mean_reversion", "expectation_repricing"]

    with patch("src.config.get_config", return_value=hermes_config), \
         patch("src.core.pipeline.get_db") as mock_get_db, \
         patch("src.core.pipeline.DataFetcherManager") as mock_fm_cls, \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService") as mock_search_cls, \
         patch.object(StockAnalysisPipeline, "_load_daily_market_context", return_value=None), \
         patch.object(GeminiAnalyzer, "_init_litellm", return_value=None), \
         patch.object(GeminiAnalyzer, "analyze", _fake_standard_analyze), \
         patch.object(
             StockAnalysisPipeline,
             "_analyze_with_agent",
             side_effect=AssertionError("Batch worker on Hermes-only must not enter Agent mode"),
         ):
        mock_db = MagicMock()
        mock_db.get_analysis_context.return_value = {
            "code": "600519",
            "stock_name": "贵州茅台",
            "today": {"close": 1520.0},
        }
        mock_db.get_data_range.return_value = []
        mock_db.has_today_data.return_value = True
        mock_get_db.return_value = mock_db
        mock_fm_cls.return_value.get_stock_name.return_value = "贵州茅台"
        mock_fm_cls.return_value.get_realtime_quote.return_value = None
        mock_fm_cls.return_value.get_chip_distribution.return_value = None
        mock_fm_cls.return_value.get_fundamental_context.return_value = {"status": "not_supported"}
        mock_search_cls.return_value.is_available = False

        worker_result = queue._execute_task(
            task_id=task_id,
            stock_code="600519",
            report_type="detailed",
            force_refresh=False,
            skills=task.skills,
            notify=False,
        )

    assert worker_result is not None
    finished_task = queue.get_task(task_id)
    assert finished_task is not None
    assert finished_task.status == TaskStatus.COMPLETED


def test_all_three_screening_handoffs_share_removed_skill_and_all_wildcard_policy(tmp_path, monkeypatch) -> None:
    """Codex P2 #1: batch, post-analysis DSA, and Web single-stock agree on removed skills and 'all'."""
    from src.analyzer import GeminiAnalyzer
    from src.core.pipeline import StockAnalysisPipeline
    from src.enums import ReportType
    from src.services.screening.dsa import call_dsa_analysis
    from src.services.screening.normalize import normalize_analysis_skills

    # 1. 'all' wildcard is stripped consistently across screening normalization, batch, and DSA
    assert normalize_analysis_skills(["all", "ALL", " growth_quality "]) == ["growth_quality"]
    assert normalize_analysis_skills(["all"]) == []

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"summary": "ok"}
    with patch("src.services.screening.dsa.requests.post", return_value=mock_resp) as mock_post:
        call_dsa_analysis(
            "https://dsa.example/api/v1/analysis/analyze",
            stock_code="600519",
            analysis_skills=["all"],
        )
        assert "skills" not in mock_post.call_args.kwargs["json"]

    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_parity.db'}")
    db.save_screening_run({
        "run_id": "run-all-wildcard",
        "strategy": "custom_all",
        "market": "cn",
        "analysis_skills": ["all"],
        "candidate_count": 1,
        "candidates": [{"code": "600519", "name": "贵州茅台", "score": 88.0}],
    })
    db.save_screening_run({
        "run_id": "run-removed-only",
        "strategy": "custom_removed",
        "market": "cn",
        "analysis_skills": ["removed_custom_skill"],
        "candidate_count": 1,
        "candidates": [{"code": "000858", "name": "五粮液", "score": 85.0}],
    })

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    queue = AnalysisTaskQueue(max_workers=1)
    with patch.object(queue, "_executor"):
        all_res = analyze_screening_candidates("run-all-wildcard", top_n=1, task_queue=queue, db_manager=db)
        removed_res = analyze_screening_candidates("run-removed-only", top_n=1, task_queue=queue, db_manager=db)
    assert all_res["analysis_skills"] == []
    assert queue.get_task(all_res["submitted"][0]["task_id"]).skills is None
    assert removed_res["analysis_skills"] == []
    assert queue.get_task(removed_res["submitted"][0]["task_id"]).skills is None

    # 2. When post-analysis DSA or Web single-stock forwards a stale removed skill ID,
    #    StockAnalysisPipeline defers to configured AGENT_SKILLS (same as batch skills=None)
    #    on BOTH standard GeminiAnalyzer AND Agent build_agent_executor paths.
    cfg = Config()
    cfg.agent_mode = False
    cfg._agent_mode_explicit = True
    cfg.agent_skills = ["momentum_quality"]
    cfg.report_language = "zh"

    with patch("src.core.pipeline.get_db"), \
         patch("src.core.pipeline.DataFetcherManager"), \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService"), \
         patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        pipeline_removed = StockAnalysisPipeline(
            config=cfg,
            analysis_skills=["removed_custom_skill"],
        )
        pipeline_batch = StockAnalysisPipeline(
            config=cfg,
            analysis_skills=None,
        )
        prompt_removed = pipeline_removed.analyzer._get_analysis_system_prompt("zh", "600519")
        prompt_batch = pipeline_batch.analyzer._get_analysis_system_prompt("zh", "600519")

    from src.agent.factory import resolve_skill_prompt_state

    assert prompt_removed == prompt_batch
    expected_skill_prompt = resolve_skill_prompt_state(cfg, skills=["momentum_quality"]).skill_instructions
    assert expected_skill_prompt in prompt_removed

    # Verify Agent path also forwards configured AGENT_SKILLS when all request skills were removed
    cfg_agent = Config()
    cfg_agent.agent_mode = True
    cfg_agent._agent_mode_explicit = True
    cfg_agent.agent_skills = ["momentum_quality"]
    cfg_agent.report_language = "zh"
    captured_requested = []

    def _capture_build_executor(config, skills=None):
        captured_requested.append(skills)
        fake = MagicMock()
        fake.run.return_value = SimpleNamespace(success=False, error="stop", content="", dashboard=None)
        return fake

    with patch("src.core.pipeline.get_db"), \
         patch("src.core.pipeline.DataFetcherManager"), \
         patch("src.core.pipeline.GeminiAnalyzer"), \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService"), \
         patch("src.agent.factory.build_agent_executor", side_effect=_capture_build_executor):
        p_removed = StockAnalysisPipeline(config=cfg_agent, analysis_skills=["removed_custom_skill"])
        p_removed._analyze_with_agent("600519", ReportType.SIMPLE, "q-rem", "贵州茅台", None, None)
        p_explicit_empty = StockAnalysisPipeline(config=cfg_agent, analysis_skills=[])
        p_explicit_empty._analyze_with_agent("600519", ReportType.SIMPLE, "q-emp", "贵州茅台", None, None)

    assert captured_requested[0] == ["momentum_quality"]
    assert captured_requested[1] == []


def test_can_auto_enable_agent_checks_stock_analysis_generation_backend_not_chat_backend() -> None:
    """Codex P2 #2: retained chat AGENT_BACKEND=codex_app_server must not block LiteLLM stock analysis,
    while invalid AGENT_GENERATION_BACKEND must block auto-enablement."""
    from src.core.pipeline import StockAnalysisPipeline

    def _make_cfg(*, agent_backend: str, agent_generation_backend: str) -> Config:
        cfg = Config()
        cfg.agent_mode = False
        cfg._agent_mode_explicit = False
        cfg.agent_backend = agent_backend
        cfg.agent_generation_backend = agent_generation_backend
        cfg.generation_backend = "litellm"
        cfg.litellm_model = "openai/gpt-4o-mini"
        cfg.agent_litellm_model = ""
        cfg.litellm_fallback_models = []
        cfg.llm_model_list = [
            {
                "model_name": "openai/gpt-4o-mini",
                "litellm_params": {"model": "openai/gpt-4o-mini", "api_key": "sk-test"},
            }
        ]
        return cfg

    with patch("src.core.pipeline.get_db"), \
         patch("src.core.pipeline.DataFetcherManager"), \
         patch("src.core.pipeline.GeminiAnalyzer"), \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService"):
        # Retained retired chat backend + valid LiteLLM stock-analysis route -> Agent auto-enable allowed
        p_retained_chat = StockAnalysisPipeline(
            config=_make_cfg(agent_backend="codex_app_server", agent_generation_backend="auto"),
            analysis_skills=["growth_quality"],
        )
        assert p_retained_chat._can_auto_enable_agent() is True

        # Invalid stock-analysis AGENT_GENERATION_BACKEND -> blocked before entering LLMToolAdapter
        p_invalid_gen = StockAnalysisPipeline(
            config=_make_cfg(agent_backend="auto", agent_generation_backend="bogus_backend"),
            analysis_skills=["growth_quality"],
        )
        assert p_invalid_gen._can_auto_enable_agent() is False

        # Explicit generation-only local CLI AGENT_GENERATION_BACKEND -> blocked
        p_cli_gen = StockAnalysisPipeline(
            config=_make_cfg(agent_backend="auto", agent_generation_backend="codex_cli"),
            analysis_skills=["growth_quality"],
        )
        assert p_cli_gen._can_auto_enable_agent() is False

        # Removed channel alias in AGENT_LITELLM_MODEL with no direct credentials or usable fallback -> blocked
        cfg_removed_alias = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_removed_alias.agent_litellm_model = "openai/removed-channel-alias"
        cfg_removed_alias.openai_api_keys = []
        p_removed_alias = StockAnalysisPipeline(
            config=cfg_removed_alias,
            analysis_skills=["growth_quality"],
        )
        assert p_removed_alias._can_auto_enable_agent() is False

        # Same removed alias WITH a usable fallback deployment -> allowed
        cfg_with_fallback = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_with_fallback.agent_litellm_model = "openai/removed-channel-alias"
        cfg_with_fallback.litellm_fallback_models = ["openai/gpt-4o-mini"]
        cfg_with_fallback.openai_api_keys = []
        p_with_fallback = StockAnalysisPipeline(
            config=cfg_with_fallback,
            analysis_skills=["growth_quality"],
        )
        assert p_with_fallback._can_auto_enable_agent() is True

        # Direct provider credentials (e.g. legacy Anthropic key without channels) -> preserved
        cfg_direct = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_direct.llm_model_list = []
        cfg_direct.agent_litellm_model = "anthropic/claude-sonnet-4-6"
        cfg_direct.anthropic_api_keys = ["sk-ant-valid-direct-key"]
        p_direct = StockAnalysisPipeline(
            config=cfg_direct,
            analysis_skills=["growth_quality"],
        )
        assert p_direct._can_auto_enable_agent() is True

        # Direct-env provider (e.g. Ollama) alongside configured channels -> preserved
        cfg_direct_env = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_direct_env.agent_litellm_model = "ollama/llama3.2"
        p_direct_env = StockAnalysisPipeline(
            config=cfg_direct_env,
            analysis_skills=["growth_quality"],
        )
        assert p_direct_env._can_auto_enable_agent() is True

        # CLI-only deployment with empty llm_model_list, no API keys, and stale AGENT_LITELLM_MODEL -> blocked
        cfg_cli_stale = Config()
        cfg_cli_stale.agent_mode = False
        cfg_cli_stale._agent_mode_explicit = False
        cfg_cli_stale.agent_backend = "auto"
        cfg_cli_stale.agent_generation_backend = "auto"
        cfg_cli_stale.generation_backend = "codex_cli"
        cfg_cli_stale.litellm_model = ""
        cfg_cli_stale.agent_litellm_model = "openai/old-model"
        cfg_cli_stale.litellm_fallback_models = []
        cfg_cli_stale.llm_model_list = []
        cfg_cli_stale.openai_api_keys = []
        with patch.dict(os.environ, {}, clear=True):
            p_cli_stale = StockAnalysisPipeline(
                config=cfg_cli_stale,
                analysis_skills=["growth_quality"],
            )
            assert p_cli_stale._can_auto_enable_agent() is False

        # Alias containing both a ready deployment AND an unsupported deployment is rejected
        # as a whole by NativeUnifiedRouter -> must not auto-enable Agent
        cfg_mixed_alias = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_mixed_alias.litellm_model = "shared-alias"
        cfg_mixed_alias.agent_litellm_model = ""
        cfg_mixed_alias.llm_model_list = [
            {
                "model_name": "shared-alias",
                "litellm_params": {"model": "openai/gpt-4o-mini", "api_key": "sk-test"},
            },
            {
                "model_name": "shared-alias",
                "litellm_params": {"model": "bedrock/anthropic.claude-3-sonnet", "api_key": "sk-bad"},
            },
        ]
        p_mixed_alias = StockAnalysisPipeline(
            config=cfg_mixed_alias,
            analysis_skills=["growth_quality"],
        )
        assert p_mixed_alias._can_auto_enable_agent() is False

        # Malformed deployment (e.g. model_info.priority: inf -> OverflowError in resolve_deployment)
        # must be isolated per alias instead of aborting stock analysis, allowing healthy fallback
        cfg_malformed = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_malformed.litellm_model = "broken-alias"
        cfg_malformed.agent_litellm_model = ""
        cfg_malformed.litellm_fallback_models = ["healthy-alias"]
        cfg_malformed.llm_model_list = [
            {
                "model_name": "broken-alias",
                "litellm_params": {"model": "openai/gpt-4o-mini", "api_key": "sk-test"},
                "model_info": {"priority": float("inf")},
            },
            {
                "model_name": "healthy-alias",
                "litellm_params": {"model": "openai/gpt-4o-mini", "api_key": "sk-healthy"},
            },
        ]
        p_malformed_with_fallback = StockAnalysisPipeline(
            config=cfg_malformed,
            analysis_skills=["growth_quality"],
        )
        assert p_malformed_with_fallback._can_auto_enable_agent() is True

        cfg_malformed_only = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_malformed_only.litellm_model = "broken-alias"
        cfg_malformed_only.agent_litellm_model = ""
        cfg_malformed_only.litellm_fallback_models = []
        cfg_malformed_only.llm_model_list = [cfg_malformed.llm_model_list[0]]
        p_malformed_only = StockAnalysisPipeline(
            config=cfg_malformed_only,
            analysis_skills=["growth_quality"],
        )
        assert p_malformed_only._can_auto_enable_agent() is False

        # Header-authenticated OpenAI-compatible route (extra_headers.api-key, no api_key) -> ready
        cfg_header_auth = _make_cfg(agent_backend="auto", agent_generation_backend="auto")
        cfg_header_auth.litellm_model = "gateway-alias"
        cfg_header_auth.agent_litellm_model = ""
        cfg_header_auth.llm_model_list = [
            {
                "model_name": "gateway-alias",
                "litellm_params": {
                    "model": "openai/gpt-4o-mini",
                    "api_base": "https://gateway.example.com/v1",
                    "extra_headers": {"api-key": "sk-header-only"},
                },
            }
        ]
        p_header_auth = StockAnalysisPipeline(
            config=cfg_header_auth,
            analysis_skills=["growth_quality"],
        )
        assert p_header_auth._can_auto_enable_agent() is True


def test_blank_agent_mode_treated_as_unset_and_unreadable_custom_skill_dir_keeps_builtins(tmp_path, monkeypatch) -> None:
    """Codex Round-2 P2s: blank AGENT_MODE= behaves like unset; PermissionError scanning AGENT_SKILL_DIR keeps builtins."""
    from pathlib import Path
    from src.agent.factory import get_skill_manager

    # 1. Blank AGENT_MODE= is normalized as unset (_agent_mode_explicit=False), while AGENT_MODE=false is explicit
    monkeypatch.setattr(Config, "_instance", None)
    with patch.dict(
        os.environ,
        {
            "AGENT_MODE": "",
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-test-valid-key",
            "LLM_PRIMARY_MODELS": "gpt-test",
            "LITELLM_MODEL": "openai/gpt-test",
        },
        clear=True,
    ), patch("src.config.setup_env"):
        cfg_blank = Config._load_from_env()
        assert cfg_blank.agent_mode is False
        assert cfg_blank._agent_mode_explicit is False
        assert cfg_blank.is_agent_available() is True

    with patch.dict(
        os.environ,
        {
            "AGENT_MODE": "false",
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-test-valid-key",
            "LLM_PRIMARY_MODELS": "gpt-test",
            "LITELLM_MODEL": "openai/gpt-test",
        },
        clear=True,
    ), patch("src.config.setup_env"):
        cfg_false = Config._load_from_env()
        assert cfg_false.agent_mode is False
        assert cfg_false._agent_mode_explicit is True
        assert cfg_false.is_agent_available() is False

    # 2. Unreadable custom skill directory (PermissionError on Path.is_dir) still returns built-in skills
    unreadable_dir = tmp_path / "restricted_skills"
    original_is_dir = Path.is_dir

    def _raising_is_dir(self):
        if str(self) == str(unreadable_dir):
            raise PermissionError("Permission denied")
        return original_is_dir(self)

    with patch.object(Path, "is_dir", _raising_is_dir):
        sm = get_skill_manager(SimpleNamespace(agent_skill_dir=str(unreadable_dir)))
    assert sm.get("bull_trend") is not None
    assert sm.get("growth_quality") is not None


def test_deleted_custom_skill_invalidates_catalog_cache_for_screening_funnel(tmp_path, monkeypatch) -> None:
    """Codex Round-2 P2: deleting a previously loaded custom skill from the same AGENT_SKILL_DIR
    must invalidate the cached SkillManager so analyze-top stops forwarding it and defers to AGENT_SKILLS."""
    custom_dir = tmp_path / "custom_skills"
    custom_dir.mkdir()
    custom_skill_file = custom_dir / "ephemeral_alpha.yaml"
    custom_skill_file.write_text(
        """name: ephemeral_alpha
display_name: Ephemeral Alpha
description: Temporary custom strategy skill
instructions: |
  Evaluate ephemeral alpha conditions.
""",
        encoding="utf-8",
    )

    cfg = Config()
    cfg.agent_skill_dir = str(custom_dir)
    cfg.agent_skills = ["momentum_quality"]

    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'screen_deleted_skill.db'}")
    db.save_screening_run({
        "run_id": "run-ephemeral",
        "strategy": "custom_ephemeral",
        "market": "cn",
        "analysis_skills": ["ephemeral_alpha"],
        "candidate_count": 1,
        "candidates": [{"code": "600519", "name": "贵州茅台", "score": 90.0}],
    })

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    with patch("src.config.get_config", return_value=cfg):
        # First pass loads and caches custom_dir containing ephemeral_alpha
        queue_before = AnalysisTaskQueue(max_workers=1)
        with patch.object(queue_before, "_executor"):
            res_before = analyze_screening_candidates(
                "run-ephemeral",
                top_n=1,
                task_queue=queue_before,
                db_manager=db,
            )
        assert res_before["analysis_skills"] == ["ephemeral_alpha"]
        assert queue_before.get_task(res_before["submitted"][0]["task_id"]).skills == ["ephemeral_alpha"]

        # Delete the custom skill file from the SAME AGENT_SKILL_DIR without changing the path
        custom_skill_file.unlink()

        monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
        queue_after = AnalysisTaskQueue(max_workers=1)
        with patch.object(queue_after, "_executor"):
            res_after = analyze_screening_candidates(
                "run-ephemeral",
                top_n=1,
                task_queue=queue_after,
                db_manager=db,
            )
        assert res_after["analysis_skills"] == []
        assert queue_after.get_task(res_after["submitted"][0]["task_id"]).skills is None





