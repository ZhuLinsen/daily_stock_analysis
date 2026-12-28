# -*- coding: utf-8 -*-
"""Regression tests for SQLite repository write-transaction serialization."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from sqlalchemy import func, inspect as sa_inspect, select
from sqlalchemy.exc import OperationalError

from src.config import Config
from src.repositories.alert_repo import AlertRepository
from src.repositories.backtest_repo import BacktestRepository
from src.repositories.decision_signal_outcome_repo import DecisionSignalOutcomeRepository
from src.repositories.decision_signal_repo import DecisionSignalRepository
from src.repositories.intelligence_repo import IntelligenceRepository
from src.repositories.portfolio_repo import PortfolioBusyError, PortfolioRepository
from src.storage import (
    AlertTriggerRecord,
    AnalysisHistory,
    BacktestResult,
    DatabaseManager,
    DecisionSignalRecord,
    IntelligenceItem,
    PortfolioFxRate,
    utc_naive_now,
)


@pytest.fixture()
def wal_db(tmp_path):
    """Create an isolated file-backed WAL SQLite DatabaseManager with fast retry tuning."""
    old_env = {
        key: os.environ.get(key)
        for key in (
            "DATABASE_PATH",
            "SQLITE_WAL_ENABLED",
            "SQLITE_BUSY_TIMEOUT_MS",
            "SQLITE_WRITE_RETRY_MAX",
            "SQLITE_WRITE_RETRY_BASE_DELAY",
        )
    }
    db_path = tmp_path / "repo_write_serialization.db"
    os.environ["DATABASE_PATH"] = str(db_path)
    os.environ["SQLITE_WAL_ENABLED"] = "true"
    os.environ["SQLITE_BUSY_TIMEOUT_MS"] = "50"
    os.environ["SQLITE_WRITE_RETRY_MAX"] = "4"
    os.environ["SQLITE_WRITE_RETRY_BASE_DELAY"] = "0.02"

    Config.reset_instance()
    DatabaseManager.reset_instance()
    db = DatabaseManager.get_instance()
    try:
        with db.get_session() as session:
            mode = session.connection().exec_driver_sql("PRAGMA journal_mode").scalar()
            assert str(mode).lower() == "wal"
        yield db, db_path
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _make_locked_exc(stage: str = "COMMIT") -> OperationalError:
    return OperationalError(stage, None, sqlite3.OperationalError("database is locked"))


def _fail_commit_once(db: DatabaseManager):
    """Patch db.get_session so the first actual session.commit() call raises 'database is locked'."""
    real_get_session = db.get_session
    attempts = {"count": 0}

    def wrapped_get_session():
        session = real_get_session()
        real_commit = session.commit

        def flaky_commit():
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _make_locked_exc("COMMIT")
            return real_commit()

        session.commit = flaky_commit  # type: ignore[method-assign]
        return session

    return patch.object(db, "get_session", side_effect=wrapped_get_session), attempts


def _decision_signal_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "stock_code": "600519",
        "stock_name": "Kweichow Moutai",
        "market": "cn",
        "source_type": "analysis",
        "source_agent": "test-agent",
        "source_report_id": 5001,
        "trace_id": "trace-5001",
        "market_phase": "intraday",
        "trigger_source": "api",
        "action": "buy",
        "action_label": "Buy",
        "confidence": 0.85,
        "score": 90,
        "horizon": "3d",
        "entry_low": 1680.0,
        "entry_high": 1700.0,
        "stop_loss": 1600.0,
        "target_price": 1850.0,
        "reason": "uptrend confirmed",
        "status": "active",
    }
    fields.update(overrides)
    return fields


def test_concurrent_alert_create_trigger_if_absent_deduplicates_under_wal(wal_db) -> None:
    db, _db_path = wal_db
    repo = AlertRepository(db)
    rule = repo.create_rule(
        {
            "name": "Moutai breakout",
            "alert_type": "price_cross",
            "target_scope": "single_symbol",
            "target": "600519",
            "parameters": '{"direction":"above","price":1800}',
            "enabled": True,
            "source": "api",
        }
    )
    assert sa_inspect(rule).detached
    assert rule.id > 0
    assert rule.name == "Moutai breakout"

    trigger_time = datetime(2026, 12, 26, 10, 0, 0)
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    outcomes: list[tuple[AlertTriggerRecord, bool]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            row, created = repo.create_trigger_if_absent(
                {
                    "rule_id": rule.id,
                    "target": "600519",
                    "status": "triggered",
                    "data_timestamp": trigger_time,
                    "data_source": "TencentFetcher",
                    "reason": "crossed 1800",
                }
            )
            with lock:
                outcomes.append((row, created))
        except BaseException as exc:  # pragma: no cover - collected for assertion
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert errors == []
    assert len(outcomes) == worker_count
    created_flags = [created for _row, created in outcomes]
    assert created_flags.count(True) == 1
    assert created_flags.count(False) == worker_count - 1

    # Verify post-close detached ORM attribute access on both created and duplicate rows
    first_id = outcomes[0][0].id
    for row, _created in outcomes:
        assert sa_inspect(row).detached
        assert row.id == first_id
        assert row.target == "600519"
        assert row.data_timestamp == trigger_time
        assert row.reason == "crossed 1800"

    with db.get_session() as session:
        total = session.execute(select(func.count(AlertTriggerRecord.id))).scalar()
        assert total == 1


def test_alert_and_outcome_repos_return_detached_orm_objects_across_all_branches(wal_db) -> None:
    db, _db_path = wal_db
    alert_repo = AlertRepository(db)
    signal_repo = DecisionSignalRepository(db)
    outcome_repo = DecisionSignalOutcomeRepository(db)

    rule = alert_repo.create_rule(
        {
            "name": "Initial rule",
            "alert_type": "price_cross",
            "target_scope": "single_symbol",
            "target": "000001",
            "parameters": '{"price":12}',
            "enabled": True,
            "source": "api",
        }
    )
    updated_rule = alert_repo.update_rule(rule.id, {"name": "Updated rule"})
    assert updated_rule is not None
    assert sa_inspect(updated_rule).detached
    assert updated_rule.name == "Updated rule"
    assert updated_rule.updated_at is not None

    trigger = alert_repo.create_trigger(
        {
            "rule_id": rule.id,
            "target": "000001",
            "status": "evaluated",
            "reason": "checked",
        }
    )
    assert sa_inspect(trigger).detached
    assert trigger.id > 0
    assert trigger.reason == "checked"

    notif = alert_repo.record_notification_attempt(
        {
            "trigger_id": trigger.id,
            "channel": "telegram",
            "success": True,
        }
    )
    assert sa_inspect(notif).detached
    assert notif.channel == "telegram"
    assert notif.success is True

    now = datetime(2026, 12, 26, 10, 30, 0)
    cooldown_created = alert_repo.upsert_cooldown(
        rule_id=rule.id,
        rule_key="rk-1",
        target="000001",
        severity="warning",
        last_triggered_at=now,
        cooldown_until=now + timedelta(minutes=30),
        reason="initial",
    )
    cooldown_updated = alert_repo.upsert_cooldown(
        rule_id=rule.id,
        rule_key="rk-1",
        target="000001",
        severity="warning",
        last_triggered_at=now,
        cooldown_until=now + timedelta(minutes=60),
        reason="extended",
    )
    assert sa_inspect(cooldown_created).detached
    assert sa_inspect(cooldown_updated).detached
    assert cooldown_updated.id == cooldown_created.id
    assert cooldown_updated.reason == "extended"

    signal = signal_repo.create(_decision_signal_fields(source_report_id=6001))
    assert sa_inspect(signal).detached
    assert signal.id > 0
    assert signal.stock_code == "600519"

    outcome1, created1 = outcome_repo.upsert_outcome(
        {
            "signal_id": signal.id,
            "horizon": "5d",
            "engine_version": "v1.2",
            "eval_status": "completed",
            "outcome": "win",
            "stock_return_pct": 4.2,
        }
    )
    outcome2, created2 = outcome_repo.upsert_outcome(
        {
            "signal_id": signal.id,
            "horizon": "5d",
            "engine_version": "v1.2",
            "eval_status": "completed",
            "outcome": "win",
            "stock_return_pct": 5.5,
        }
    )
    assert created1 is True
    assert created2 is False
    assert sa_inspect(outcome1).detached
    assert sa_inspect(outcome2).detached
    assert outcome2.id == outcome1.id
    assert outcome2.stock_return_pct == pytest.approx(5.5)

    fb1 = outcome_repo.upsert_feedback(
        {
            "signal_id": signal.id,
            "feedback_value": "useful",
            "reason_code": "clear_plan",
        }
    )
    fb2 = outcome_repo.upsert_feedback(
        {
            "signal_id": signal.id,
            "feedback_value": "not_useful",
            "reason_code": "stop_too_tight",
        }
    )
    assert sa_inspect(fb1).detached
    assert sa_inspect(fb2).detached
    assert fb2.id == fb1.id
    assert fb2.feedback_value == "not_useful"
    assert fb2.reason_code == "stop_too_tight"
    assert alert_repo.delete_rule(rule.id) is True


def test_alert_cooldown_missing_severity_matches_default_on_reads_and_writes(wal_db) -> None:
    repo = AlertRepository(wal_db[0])
    now = datetime(2026, 12, 25, 10, 0)
    key = dict(rule_id=91, target="000001", severity=None)
    fields = dict(**key, rule_key="alert-91", last_triggered_at=now, cooldown_until=now + timedelta(minutes=10))
    first = repo.upsert_cooldown(**fields)
    assert first.severity == "warning"
    second = repo.upsert_cooldown(**fields, reason="confirmed")
    assert second.id == first.id
    assert repo.get_active_cooldown(**key, now=now).id == first.id
    assert repo.get_rule_cooldown_summary(**key).reason == "confirmed"
    assert repo.get_active_cooldown(**{**key, "severity": "critical"}, now=now) is None


def test_alert_cooldown_retry_does_not_shorten_a_newer_trigger(wal_db) -> None:
    db, _ = wal_db
    repo = AlertRepository(db)
    earlier = datetime(2026, 12, 25, 10, 0)
    later = earlier + timedelta(minutes=5)
    key = dict(rule_id=92, target="000001", severity="warning")
    duration = timedelta(minutes=10)

    def write_at(triggered_at, reason):
        return repo.upsert_cooldown(
            **key, rule_key="alert-92", last_triggered_at=triggered_at,
            cooldown_until=triggered_at + duration, reason=reason, preserve_newer=True,
        )

    # The other worker commits between the failed transaction and its retry.
    fail_once, attempts = _fail_commit_once(db)
    with fail_once, patch("src.storage.time.sleep", side_effect=lambda _: write_at(later, "new")):
        result = write_at(earlier, "old")
    assert attempts["count"] == 3
    assert sa_inspect(result).detached
    assert result.last_triggered_at == later
    assert result.reason == "new"
    assert repo.get_active_cooldown(**key, now=earlier + duration).cooldown_until == later + duration


def test_decision_signal_create_if_absent_concurrency_single_tx_expiry_and_detachment(wal_db) -> None:
    db, _db_path = wal_db
    repo = DecisionSignalRepository(db)

    # 1. Verify due signal is atomically expired & refreshed inside a single write transaction
    due_signal = repo.create(
        _decision_signal_fields(
            source_report_id=7001,
            trace_id="trace-7001",
            expires_at=utc_naive_now() - timedelta(minutes=5),
            reason="stale signal",
        )
    )
    write_tx_calls: list[str] = []
    real_runner = db._run_write_transaction

    def tracking_runner(name: str, fn):
        write_tx_calls.append(name)
        return real_runner(name, fn)

    with patch.object(db, "_run_write_transaction", side_effect=tracking_runner):
        refreshed = repo.create_if_absent(
            _decision_signal_fields(
                source_report_id=7001,
                trace_id="trace-7001-new",
                expires_at=utc_naive_now() + timedelta(days=2),
                reason="refreshed signal",
            )
        )
    assert write_tx_calls == ["create_decision_signal_if_absent"]
    assert refreshed.created is False
    assert refreshed.refreshed is True
    assert sa_inspect(refreshed.row).detached
    assert refreshed.row.id == due_signal.id
    assert refreshed.row.status == "active"
    assert refreshed.row.reason == "refreshed signal"

    # 1b. If due active signal expires in-session and incoming candidate is also expired,
    # duplicate branch still commits the flushed 'expired' status and returns detached row
    due_not_refreshed = repo.create(
        _decision_signal_fields(
            source_report_id=7009,
            trace_id="trace-7009",
            status="active",
            expires_at=utc_naive_now() - timedelta(minutes=5),
            reason="expired in-session without refresh",
        )
    )
    dup_expired = repo.create_if_absent(
        _decision_signal_fields(
            source_report_id=7009,
            trace_id="trace-7009-dup",
            status="active",
            expires_at=utc_naive_now() - timedelta(minutes=1),
            reason="ignored past refresh",
        )
    )
    assert dup_expired.created is False
    assert dup_expired.duplicate is True
    assert sa_inspect(dup_expired.row).detached
    assert dup_expired.row.id == due_not_refreshed.id
    assert dup_expired.row.status == "expired"
    persisted_7009 = repo.get(due_not_refreshed.id)
    assert persisted_7009 is not None and persisted_7009.status == "expired"

    # 2. Verify concurrent create_if_absent deduplication & duplicate detachment
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    results = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            res = repo.create_if_absent(
                _decision_signal_fields(
                    source_report_id=7002,
                    trace_id=f"trace-7002-{idx}",
                    reason="concurrent test",
                )
            )
            with lock:
                results.append(res)
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert errors == []
    assert sum(1 for r in results if r.created) == 1
    assert sum(1 for r in results if r.duplicate) == worker_count - 1
    for res in results:
        assert sa_inspect(res.row).detached
        assert res.row.source_report_id == 7002
        assert res.row.reason == "concurrent test"
        assert res.invalidation_reference_at is not None

    with db.get_session() as session:
        count = session.execute(
            select(func.count(DecisionSignalRecord.id)).where(
                DecisionSignalRecord.source_report_id == 7002
            )
        ).scalar()
        assert count == 1


def test_intelligence_upsert_items_replays_generator_and_preserves_savepoints(wal_db) -> None:
    db, _db_path = wal_db
    repo = IntelligenceRepository(db)
    source = repo.create_source(
        {
            "name": "CLS Hot",
            "source_type": "rss",
            "url": "https://example.com/rss.xml",
            "scope_type": "market",
            "market": "cn",
            "enabled": True,
        }
    )
    assert sa_inspect(source).detached
    assert source.id > 0

    def one_shot_items() -> Iterator[dict[str, Any]]:
        yield {
            "source_id": source.id,
            "source_name": source.name,
            "source_type": "rss",
            "scope_type": "market",
            "market": "cn",
            "title": "Headline 1",
            "url": "https://example.com/news/1",
            "summary": "First item",
        }
        yield {
            "source_id": source.id,
            "source_name": source.name,
            "source_type": "rss",
            "scope_type": "market",
            "market": "cn",
            "title": "Headline 2",
            "url": "https://example.com/news/2",
            "summary": "Second item",
        }

    patcher, attempts = _fail_commit_once(db)
    with patcher:
        saved = repo.upsert_items(one_shot_items())

    assert attempts["count"] == 2
    assert saved == 2
    items, total = repo.list_items(market="cn")
    assert total == 2
    assert {item.url for item in items} == {
        "https://example.com/news/1",
        "https://example.com/news/2",
    }

    # Verify IntegrityError inside savepoint does not abort surrounding batch under BEGIN IMMEDIATE:
    # force the existence pre-check to return None once so the unique index triggers IntegrityError
    # inside session.begin_nested(), while the second new URL in the same batch still commits.
    real_get_session = db.get_session

    def session_forcing_savepoint_integrity_error():
        session = real_get_session()
        real_execute = session.execute
        select_calls = {"n": 0}

        def wrapped_execute(statement, *args, **kwargs):
            sql_text = str(statement)
            if "FROM intelligence_items" in sql_text and "SELECT" in sql_text:
                select_calls["n"] += 1
                if select_calls["n"] == 1:
                    class _NoneResult:
                        @staticmethod
                        def scalar_one_or_none():
                            return None

                    return _NoneResult()
            return real_execute(statement, *args, **kwargs)

        session.execute = wrapped_execute  # type: ignore[method-assign]
        return session

    with patch.object(db, "get_session", side_effect=session_forcing_savepoint_integrity_error):
        saved_after_conflict = repo.upsert_items(
            [
                {
                    "source_id": source.id,
                    "source_name": source.name,
                    "source_type": "rss",
                    "scope_type": "market",
                    "market": "cn",
                    "title": "Duplicate URL hitting UNIQUE constraint",
                    "url": "https://example.com/news/1",
                    "summary": "Triggers savepoint rollback",
                },
                {
                    "source_id": source.id,
                    "source_name": source.name,
                    "source_type": "rss",
                    "scope_type": "market",
                    "market": "cn",
                    "title": "Headline 3",
                    "url": "https://example.com/news/3",
                    "summary": "Survives savepoint rollback",
                },
            ]
        )

    assert saved_after_conflict == 1
    with db.get_session() as session:
        existing_count = session.execute(select(func.count(IntelligenceItem.id))).scalar()
        assert existing_count == 3

    repo.update_source_enabled(source.id, False)
    repo.update_source_status(source.id, status="ok", error=None, fetched_at=datetime(2026, 12, 26, 11, 0, 0))
    reloaded_source = repo.get_source(source.id)
    assert reloaded_source is not None
    assert reloaded_source.enabled is False
    assert reloaded_source.last_status == "ok"
    assert repo.apply_retention(retention_days=30) == 0


def test_portfolio_save_fx_rate_retries_under_wal_lock_and_preserves_busy_error_on_ledger(wal_db) -> None:
    db, db_path = wal_db
    repo = PortfolioRepository(db)

    # External writer briefly holds BEGIN IMMEDIATE across connections -> save_fx_rate retries and succeeds
    lock_ready = threading.Event()

    def hold_lock_briefly() -> None:
        conn = sqlite3.connect(str(db_path), timeout=1.0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            lock_ready.set()
            time.sleep(0.09)
            conn.rollback()
        finally:
            conn.close()

    releaser = threading.Thread(target=hold_lock_briefly)
    releaser.start()
    assert lock_ready.wait(timeout=2.0)
    repo.save_fx_rate(
        from_currency="USD",
        to_currency="CNY",
        rate_date=date(2026, 12, 26),
        rate=7.21,
        source="test",
    )
    releaser.join(timeout=2.0)

    # Subsequent update of the same FX key retries cleanly across commit lock contention
    patcher_upd, attempts_upd = _fail_commit_once(db)
    with patcher_upd:
        repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 12, 26),
            rate=7.24,
            source="updated",
            is_stale=True,
        )
    assert attempts_upd["count"] == 2

    with db.get_session() as session:
        fx = session.execute(select(PortfolioFxRate)).scalar_one()
        assert fx.rate == pytest.approx(7.24)
        assert fx.source == "updated"
        assert fx.is_stale is True

    # Ledger write session contract (PortfolioBusyError) remains unchanged when locked
    blocker2 = sqlite3.connect(str(db_path), timeout=1.0)
    try:
        blocker2.execute("BEGIN IMMEDIATE")
        with pytest.raises(PortfolioBusyError):
            with repo.portfolio_write_session():
                pass
        blocker2.rollback()
    finally:
        blocker2.close()


def test_backtest_align_existing_result_dates_retries_and_defers_aligned_codes_until_commit(
    wal_db,
) -> None:
    db, _db_path = wal_db
    repo = BacktestRepository(db)

    with db.get_session() as session:
        history = AnalysisHistory(
            query_id="q-bt-1",
            code="600519",
            name="Moutai",
            report_type="detailed",
            sentiment_score=85,
            operation_advice="Buy",
            trend_prediction="Bullish",
            context_snapshot='{"enhanced_context":{"date":"2026-11-03"}}',
            created_at=datetime(2026, 11, 3, 15, 30, 0),
        )
        session.add(history)
        session.commit()
        history_id = history.id

    repo.save_result(
        BacktestResult(
            analysis_history_id=history_id,
            code="600519",
            analysis_date=date(2026, 11, 4),  # deliberately misaligned by 1 day
            eval_window_days=10,
            engine_version="v1.2",
            eval_status="completed",
            evaluated_at=datetime(2026, 11, 20, 16, 0, 0),
            operation_advice="Buy",
        )
    )

    # If all retries fail, aligned_codes_out must NOT be mutated by rolled-back attempts
    aligned_failed: set[str] = set()
    real_get_session = db.get_session

    def always_locked_get_session():
        session = real_get_session()
        session.commit = lambda: (_ for _ in ()).throw(_make_locked_exc("COMMIT"))  # type: ignore[method-assign]
        return session

    with patch.object(db, "get_session", side_effect=always_locked_get_session):
        with pytest.raises(OperationalError):
            repo.align_existing_result_dates(
                code="600519",
                min_age_days=1,
                eval_window_days=10,
                engine_version="v1.2",
                analysis_date_from=None,
                analysis_date_to=None,
                aligned_codes_out=aligned_failed,
            )
    assert aligned_failed == set()

    # When retry succeeds, aligned_codes_out is populated strictly after commit
    aligned_ok: set[str] = set()
    patcher2, attempts2 = _fail_commit_once(db)
    with patcher2:
        updated = repo.align_existing_result_dates(
            code="600519",
            min_age_days=1,
            eval_window_days=10,
            engine_version="v1.2",
            analysis_date_from=None,
            analysis_date_to=None,
            aligned_codes_out=aligned_ok,
        )
    assert attempts2["count"] == 2
    assert updated == 1
    assert aligned_ok == {"600519"}


def test_backtest_align_existing_result_dates_zero_diff_skips_write_lock(wal_db) -> None:
    db, db_path = wal_db
    repo = BacktestRepository(db)

    with db.get_session() as session:
        history = AnalysisHistory(
            query_id="q-already-aligned",
            code="600519",
            name="Moutai",
            report_type="detailed",
            context_snapshot='{"enhanced_context":{"date":"2026-11-10"}}',
            created_at=datetime(2026, 11, 10, 15, 0, 0),
        )
        session.add(history)
        session.commit()
        history_id = history.id

    repo.save_result(
        BacktestResult(
            analysis_history_id=history_id,
            code="600519",
            analysis_date=date(2026, 11, 10),  # already aligned
            eval_window_days=10,
            engine_version="v1.2",
            eval_status="completed",
            operation_advice="Buy",
        )
    )

    # Hold an external BEGIN IMMEDIATE write lock across the entire 0-diff alignment scan
    blocker = sqlite3.connect(str(db_path), timeout=1.0)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        aligned_codes: set[str] = set()
        with patch.object(db, "_run_write_transaction", wraps=db._run_write_transaction) as spy_write:
            updated = repo.align_existing_result_dates(
                code="600519",
                min_age_days=1,
                eval_window_days=10,
                engine_version="v1.2",
                analysis_date_from=date(2026, 11, 1),
                analysis_date_to=date(2026, 11, 30),
                aligned_codes_out=aligned_codes,
            )
        assert updated == 0
        assert aligned_codes == set()
        assert spy_write.call_count == 0
        blocker.rollback()
    finally:
        blocker.close()


def test_repository_fallback_when_db_double_lacks_run_write_transaction(wal_db) -> None:
    db, _db_path = wal_db

    class SessionOnlyDbStub:
        @contextmanager
        def get_session(self):
            with db.get_session() as session:
                yield session

    stub_repo = AlertRepository(SessionOnlyDbStub())  # type: ignore[arg-type]
    rule = stub_repo.create_rule(
        {
            "name": "Stub fallback rule",
            "alert_type": "price_cross",
            "target_scope": "single_symbol",
            "target": "002594",
            "parameters": '{"price":250}',
            "enabled": True,
            "source": "api",
        }
    )
    assert sa_inspect(rule).detached
    assert rule.id > 0
    assert rule.target == "002594"
