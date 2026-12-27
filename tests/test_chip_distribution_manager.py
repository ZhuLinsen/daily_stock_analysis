# -*- coding: utf-8 -*-
"""Regression tests for chip distribution provider fallback."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from data_provider.base import DataFetcherManager
from data_provider.realtime_types import ChipDistribution, CircuitBreaker, get_chip_circuit_breaker
from src.core.stock_execution_context import StockCancellationToken, set_current_stock_cancellation
from src.services.run_diagnostics import (
    activate_run_diagnostic_context,
    current_diagnostic_snapshot,
    reset_run_diagnostic_context,
)


class _ChipFetcher:
    def __init__(self, name: str, priority: int, result):
        self.name = name
        self.priority = priority
        self._result = result
        self.calls = 0

    def get_chip_distribution(self, stock_code: str):
        self.calls += 1
        return self._result


class _FailingChipFetcher(_ChipFetcher):
    def __init__(self, name: str, priority: int, error: Exception):
        super().__init__(name, priority, None)
        self._error = error

    def get_chip_distribution(self, stock_code: str):
        self.calls += 1
        raise self._error


def _run_with_chip_diagnostics(manager: DataFetcherManager, on_event=None):
    flow_events = []
    token = activate_run_diagnostic_context(
        trace_id="trace-chip",
        task_id="task-chip",
        query_id="query-chip",
        stock_code="600519",
        trigger_source="api",
        event_sink=on_event or flow_events.append,
    )
    try:
        with patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=True)):
            chip = manager.get_chip_distribution("600519")
        diagnostics = current_diagnostic_snapshot()
    finally:
        reset_run_diagnostic_context(token)
    return chip, diagnostics, flow_events


def test_manager_skips_placeholder_chip_distribution_and_tries_next_fetcher():
    get_chip_circuit_breaker().reset()
    empty_chip = ChipDistribution(code="600519")
    valid_chip = ChipDistribution(
        code="600519",
        profit_ratio=0.61,
        avg_cost=12.3,
        concentration_90=0.13,
    )
    manager = DataFetcherManager(
        fetchers=[
            _ChipFetcher("EmptyFetcher", 0, empty_chip),
            _ChipFetcher("ValidFetcher", 1, valid_chip),
        ]
    )

    chip, diagnostics, flow_events = _run_with_chip_diagnostics(manager)

    assert chip is valid_chip
    assert diagnostics is not None
    provider_runs = diagnostics["provider_runs"]
    assert [run["data_type"] for run in provider_runs] == ["chip", "chip"]
    assert [run["success"] for run in provider_runs] == [False, True]
    assert provider_runs[0]["fallback_to"] == "ValidFetcher"
    assert provider_runs[0]["record_count"] == 0
    assert provider_runs[1]["record_count"] == 1
    assert [event["type"] for event in flow_events] == [
        "provider_run_started",
        "provider_run",
        "provider_run_started",
        "provider_run",
    ]
    assert flow_events[0]["node_id"] == flow_events[1]["node_id"]
    assert flow_events[2]["node_id"] == flow_events[3]["node_id"]
    assert flow_events[0]["node_id"] == "provider_chip_emptyfetcher_1"
    assert flow_events[2]["node_id"] == "provider_chip_validfetcher_2"


def test_manager_accepts_zero_concentration_chip_distribution():
    get_chip_circuit_breaker().reset()
    zero_concentration_chip = ChipDistribution(
        code="600519",
        profit_ratio=0.61,
        avg_cost=12.3,
        concentration_90=0.0,
        concentration_70=0.0,
    )
    fallback_chip = ChipDistribution(
        code="600519",
        profit_ratio=0.62,
        avg_cost=12.5,
        concentration_90=0.13,
    )
    zero_fetcher = _ChipFetcher("ZeroConcentrationFetcher", 0, zero_concentration_chip)
    fallback_fetcher = _ChipFetcher("FallbackFetcher", 1, fallback_chip)
    manager = DataFetcherManager(fetchers=[zero_fetcher, fallback_fetcher])

    chip, diagnostics, flow_events = _run_with_chip_diagnostics(manager)

    assert chip is zero_concentration_chip
    assert zero_fetcher.calls == 1
    assert fallback_fetcher.calls == 0
    assert diagnostics is not None
    assert len(diagnostics["provider_runs"]) == 1
    assert diagnostics["provider_runs"][0]["data_type"] == "chip"
    assert diagnostics["provider_runs"][0]["success"] is True
    assert [event["type"] for event in flow_events] == ["provider_run_started", "provider_run"]
    assert flow_events[0]["node_id"] == flow_events[1]["node_id"]


def test_manager_records_failed_chip_attempt_and_falls_back_to_next_fetcher():
    get_chip_circuit_breaker().reset()
    valid_chip = ChipDistribution(
        code="600519",
        profit_ratio=0.61,
        avg_cost=12.3,
        concentration_90=0.13,
    )
    failing_fetcher = _FailingChipFetcher("FailingFetcher", 0, RuntimeError("temporary chip failure"))
    fallback_fetcher = _ChipFetcher("FallbackFetcher", 1, valid_chip)
    manager = DataFetcherManager(fetchers=[failing_fetcher, fallback_fetcher])

    chip, diagnostics, flow_events = _run_with_chip_diagnostics(manager)

    assert chip is valid_chip
    assert failing_fetcher.calls == 1
    assert fallback_fetcher.calls == 1
    assert diagnostics is not None
    provider_runs = diagnostics["provider_runs"]
    assert [run["provider"] for run in provider_runs] == ["FailingFetcher", "FallbackFetcher"]
    assert provider_runs[0]["success"] is False
    assert provider_runs[0]["error_type"] == "RuntimeError"
    assert provider_runs[0]["fallback_to"] == "FallbackFetcher"
    assert provider_runs[1]["success"] is True
    assert [event["type"] for event in flow_events] == [
        "provider_run_started",
        "provider_run",
        "provider_run_started",
        "provider_run",
    ]


def test_chip_primary_success_preserves_recovering_backup_probe():
    """An unused backup must still be able to serve the very next request."""
    first = ChipDistribution(code="600519", avg_cost=12.3, concentration_90=0.13)
    second = ChipDistribution(code="600519", avg_cost=12.4, concentration_90=0.12)
    primary = _ChipFetcher("PrimaryFetcher", 0, first)
    backup = _ChipFetcher("BackupFetcher", 1, second)
    manager = DataFetcherManager(fetchers=[primary, backup])
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)

    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
    ):
        clock.time.return_value = 1000
        for _ in range(breaker.failure_threshold):
            breaker.record_failure("backup_chip")
        clock.time.return_value += breaker.cooldown_seconds
        chip, diagnostics, _ = _run_with_chip_diagnostics(manager)
        assert chip is first
        assert backup.calls == 0
        assert [run["provider"] for run in diagnostics["provider_runs"]] == ["PrimaryFetcher"]

        primary._result = None
        clock.time.return_value += 1
        chip, diagnostics, _ = _run_with_chip_diagnostics(manager)
        assert chip is second
        assert backup.calls == 1
        assert breaker.get_status()["backup_chip"] == CircuitBreaker.CLOSED
        assert [run["provider"] for run in diagnostics["provider_runs"]] == ["PrimaryFetcher", "BackupFetcher"]
        assert diagnostics["provider_runs"][0]["fallback_to"] == "BackupFetcher"


def test_chip_diagnostics_skip_cooling_source_and_record_final_failure():
    """A skipped source is neither an attempt nor the previous attempt's fallback."""
    primary = _ChipFetcher("PrimaryFetcher", 0, None)
    cooling = _ChipFetcher("CoolingFetcher", 1, None)
    last = _FailingChipFetcher("LastFetcher", 2, RuntimeError("offline"))
    manager = DataFetcherManager(fetchers=[primary, cooling, last])
    breaker = CircuitBreaker(failure_threshold=1)
    breaker.record_failure("cooling_chip")

    with patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker):
        chip, diagnostics, events = _run_with_chip_diagnostics(manager)

    assert chip is None
    assert cooling.calls == 0
    runs = diagnostics["provider_runs"]
    assert [run["provider"] for run in runs] == ["PrimaryFetcher", "LastFetcher"]
    assert runs[0]["fallback_to"] == "LastFetcher"
    assert runs[1].get("fallback_to") is None
    assert runs[1]["error_type"] == "RuntimeError"
    assert [event["type"] for event in events] == ["provider_run_started", "provider_run"] * 2


@pytest.mark.parametrize("cancel_at", ["placeholder", "primary_result", "backup_start"])
def test_cancelled_chip_request_preserves_unused_probe_for_next_stock(cancel_at):
    """B cools down during A's call. Cancelling before B runs must not renew its cooldown."""
    token = StockCancellationToken()
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)
    valid = ChipDistribution(code="000001", avg_cost=12.3, concentration_90=0.13)
    backup = _ChipFetcher("BackupFetcher", 1, valid)
    events = []

    def on_event(event):
        events.append(event["type"])
        provider = event["metadata"]["provider"]
        if cancel_at == "primary_result" and provider == "PrimaryFetcher" and event["type"] == "provider_run":
            token.request_cancel()
        if cancel_at == "backup_start" and provider == "BackupFetcher" and event["type"] == "provider_run_started":
            token.request_cancel()

    class Placeholder:
        @property
        def avg_cost(self):
            # Validation happens after the fetcher's post-call cancellation check.
            clock.time.return_value = 1600
            if cancel_at == "placeholder":
                token.request_cancel()
            return 0.0

    primary = _ChipFetcher("PrimaryFetcher", 0, Placeholder())
    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
        patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=True)),
    ):
        clock.time.return_value = 1000
        for _ in range(breaker.failure_threshold):
            breaker.record_failure("backup_chip")
        clock.time.return_value = 1599
        context = activate_run_diagnostic_context(stock_code="600519", event_sink=on_event)
        previous = set_current_stock_cancellation(token)
        try:
            with pytest.raises(CancelledError):
                DataFetcherManager([primary, backup]).get_chip_distribution("600519")
            runs = current_diagnostic_snapshot()["provider_runs"]
        finally:
            set_current_stock_cancellation(previous)
            reset_run_diagnostic_context(context)

        assert primary.calls == 1 and backup.calls == 0
        clock.time.return_value = 1601
        other = DataFetcherManager([_ChipFetcher("PrimaryFetcher", 0, None), backup])
        assert other.get_chip_distribution("000001") is valid
        assert backup.calls == 1
        assert breaker.get_status()["backup_chip"] == CircuitBreaker.CLOSED
        assert runs[0]["provider"] == "PrimaryFetcher" and runs[0]["error_type"] == "empty"
        assert events == ["provider_run_started", "provider_run"] * len(runs)
        if cancel_at == "placeholder":
            assert len(runs) == 1 and not runs[0].get("fallback_to")
        else:
            assert runs[0]["fallback_to"] == "BackupFetcher"
            assert runs[1]["provider"] == "BackupFetcher" and runs[1]["error_type"] == "CancelledError"


@pytest.mark.parametrize("replaced", [False, True])
def test_cancelled_chip_lock_wait_returns_only_its_own_probe(replaced):
    """A cancelled waiter releases its slot, never a newer probe after timeout."""
    token = StockCancellationToken()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=600)
    backup = _ChipFetcher("BackupFetcher", 0, None)
    manager = DataFetcherManager([backup])
    lock = manager._get_fetcher_call_lock(backup)
    waiting = Event()
    waiting_events = []

    class ObservedLock:
        def acquire(self, timeout):
            acquired = lock.acquire(timeout=timeout)
            if not acquired:
                waiting.set()
            return acquired

        def release(self):
            lock.release()

    def worker():
        previous = set_current_stock_cancellation(token)
        try:
            _run_with_chip_diagnostics(manager, waiting_events.append)
        finally:
            set_current_stock_cancellation(previous)

    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
        patch.object(manager, "_get_fetcher_call_lock", return_value=ObservedLock()),
        ThreadPoolExecutor(max_workers=1) as pool,
        lock,
    ):
        clock.time.return_value = 1000
        breaker.record_failure("backup_chip")
        clock.time.return_value = 1600
        future = pool.submit(worker)
        assert waiting.wait(timeout=3)
        assert not breaker.is_available("backup_chip")
        if replaced:
            clock.time.return_value = 2200
            assert breaker.is_available("backup_chip")
        token.request_cancel()
        with pytest.raises(CancelledError):
            future.result(timeout=3)
        assert backup.calls == 0 and waiting_events == []
        clock.time.return_value += 1
        assert breaker.is_available("backup_chip") is not replaced
        assert breaker.get_status()["backup_chip"] == CircuitBreaker.HALF_OPEN
        assert not breaker.is_available("backup_chip")


def test_cancelled_chip_after_provider_call_keeps_inconclusive_cooldown():
    """Returning an unused slot must not bypass the cooldown for a real request."""
    token = StockCancellationToken()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=600)

    class CancellingFetcher(_ChipFetcher):
        def get_chip_distribution(self, stock_code):
            token.request_cancel()
            return super().get_chip_distribution(stock_code)

    backup = CancellingFetcher("BackupFetcher", 0, None)
    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
    ):
        clock.time.return_value = 1000
        breaker.record_failure("backup_chip")
        clock.time.return_value = 1600
        previous = set_current_stock_cancellation(token)
        try:
            with pytest.raises(CancelledError):
                _run_with_chip_diagnostics(DataFetcherManager([backup]))
        finally:
            set_current_stock_cancellation(previous)
        assert backup.calls == 1
        assert breaker.get_status()["backup_chip"] == CircuitBreaker.OPEN
        clock.time.return_value = 1601
        assert not breaker.is_available("backup_chip")


@pytest.mark.parametrize("outcome", ["empty", "failure", "success", "cancelled"])
@pytest.mark.parametrize("reissued", [False, True], ids=["idle", "reissued"])
def test_late_chip_result_cannot_settle_returned_probe(outcome, reissued):
    """OR-COR-0318d28a: a pre-trip request finishes after a cancelled fallback."""
    entered, resume = Event(), Event()
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)
    cancellation = StockCancellationToken()
    old_cancellation = StockCancellationToken()

    class SlowBackup(_ChipFetcher):
        def get_chip_distribution(self, stock_code):
            entered.set()
            if not resume.wait(timeout=5):
                raise TimeoutError("Old chip request was not released")
            result = super().get_chip_distribution(stock_code)
            if outcome == "failure":
                raise RuntimeError("Late provider failure")
            if outcome == "cancelled":
                old_cancellation.request_cancel()
            return result

    def old_request():
        previous = set_current_stock_cancellation(old_cancellation)
        try:
            return DataFetcherManager([slow]).get_chip_distribution("000333")
        finally:
            set_current_stock_cancellation(previous)

    def on_event(event):
        if event["type"] != "provider_run_started":
            return
        if event["metadata"]["provider"] == "PrimaryFetcher":
            clock.time.return_value = 1600  # B cools down while A is running.
        else:
            cancellation.request_cancel()  # B admitted, but not invoked.

    old_result = ChipDistribution(code="000333", avg_cost=11.0) if outcome == "success" else None
    slow = SlowBackup("BackupFetcher", 1, old_result)
    valid = ChipDistribution(code="000001", avg_cost=12.3, concentration_90=0.13)
    backup = _ChipFetcher("BackupFetcher", 1, valid)
    manager = DataFetcherManager([_ChipFetcher("PrimaryFetcher", 0, None), backup])
    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
        patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=True)),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        clock.time.return_value = 1000
        old = pool.submit(old_request)
        try:
            assert entered.wait(timeout=3)
            for _ in range(breaker.failure_threshold):
                breaker.record_failure("backup_chip")
            clock.time.return_value = 1599
            context = activate_run_diagnostic_context(stock_code="600519", event_sink=on_event)
            previous = set_current_stock_cancellation(cancellation)
            try:
                with pytest.raises(CancelledError):
                    manager.get_chip_distribution("600519")
            finally:
                set_current_stock_cancellation(previous)
                reset_run_diagnostic_context(context)
            assert backup.calls == 0 and not old.done()
            assert breaker.get_status()["backup_chip"] == CircuitBreaker.HALF_OPEN
            if reissued:
                # A different request can acquire the returned slot before the old result arrives.
                replacement = object()
                assert breaker.is_available("backup_chip", probe_token=replacement)
        finally:
            resume.set()
        if outcome == "cancelled":
            with pytest.raises(CancelledError):
                old.result(timeout=3)
        else:
            assert old.result(timeout=3) is old_result
        assert slow.calls == 1
        assert breaker.get_status()["backup_chip"] == CircuitBreaker.HALF_OPEN
        if reissued:
            assert not breaker.is_available("backup_chip")
            breaker.release_unused_probe("backup_chip", replacement)
        clock.time.return_value = 1601
        assert manager.get_chip_distribution("000001") is valid
        assert backup.calls == 1
        assert breaker.get_status()["backup_chip"] == CircuitBreaker.CLOSED


def test_chip_breaker_keeps_concurrent_attempts_until_trip_and_rejects_stale_results():
    """A normal success must not invalidate peers, but a trip or probe timeout must."""
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)
    key = "backup_chip"
    success, first, second, late = object(), object(), object(), object()
    with patch("data_provider.realtime_types.time") as clock:
        clock.time.return_value = 1000
        for token in (success, first, second, late):
            assert breaker.is_available(key, probe_token=token)
        breaker.record_success(key, probe_token=success)
        breaker.record_failure(key, probe_token=first)
        breaker.record_failure(key, probe_token=first)  # A duplicate result must not count twice.
        assert breaker.get_status()[key] == CircuitBreaker.CLOSED
        breaker.record_failure(key, probe_token=second)
        assert breaker.get_status()[key] == CircuitBreaker.OPEN

        expired, current = object(), object()
        clock.time.return_value = 1600
        assert breaker.is_available(key, probe_token=expired)
        clock.time.return_value = 2200
        assert breaker.is_available(key, probe_token=current)
        breaker.record_inconclusive(key, probe_token=expired)
        assert breaker.get_status()[key] == CircuitBreaker.HALF_OPEN
        assert not breaker.is_available(key)
        breaker.record_success(key, probe_token=current)
        breaker.record_failure(key, probe_token=late)
        breaker.record_failure(key)  # Only one failure since recovery.
        assert breaker.get_status()[key] == CircuitBreaker.CLOSED


@pytest.mark.parametrize(
    "state_at_dispatch",
    ["open", "busy", "probe", "recovered_success", "recovered_failure"],
)
def test_chip_waiter_uses_breaker_state_at_dispatch(state_at_dispatch):
    """OR-COR-7ace988c: a queued request is not an already-issued provider call."""
    key = "backup_chip"
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)
    valid = ChipDistribution(code="600519", avg_cost=12.3, concentration_90=0.13)
    backup = (
        _FailingChipFetcher("BackupFetcher", 1, RuntimeError("after recovery"))
        if state_at_dispatch == "recovered_failure" else _ChipFetcher("BackupFetcher", 1, valid)
    )
    last = _ChipFetcher("LastFetcher", 2, ChipDistribution(code="600519", avg_cost=10.0))
    manager = DataFetcherManager([_ChipFetcher("PrimaryFetcher", 0, None), backup, last])
    real_get_lock = manager._get_fetcher_call_lock
    lock = real_get_lock(backup)
    waiting = Event()
    events = []

    class ObservedLock:
        def acquire(self, timeout=-1):
            acquired = lock.acquire(timeout=timeout)
            if not acquired:
                waiting.set()
            return acquired

        def release(self):
            lock.release()

        def __enter__(self):
            waiting.set()
            lock.acquire()
            return self

        def __exit__(self, *exc_info):
            lock.release()

    observed_lock = ObservedLock()
    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
        patch.object(
            manager, "_get_fetcher_call_lock",
            side_effect=lambda fetcher: observed_lock if fetcher is backup else real_get_lock(fetcher),
        ),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        clock.time.return_value = 1000
        with lock:
            queued = pool.submit(_run_with_chip_diagnostics, manager, events.append)
            assert waiting.wait(timeout=3)
            assert backup.calls == 0 and not queued.done()
            for _ in range(breaker.failure_threshold):
                breaker.record_failure(key)
            if state_at_dispatch != "open":
                clock.time.return_value += breaker.cooldown_seconds
            if state_at_dispatch in ("busy", "recovered_success", "recovered_failure"):
                owner = object()
                assert breaker.is_available(key, probe_token=owner)
                if state_at_dispatch.startswith("recovered"):
                    breaker.record_success(key, probe_token=owner)

        chip, diagnostics, _ = queued.result(timeout=3)
        runs = diagnostics["provider_runs"]
        assert [e["type"] for e in events] == ["provider_run_started", "provider_run"] * len(runs)
        assert [e["node_id"] for e in events[::2]] == [e["node_id"] for e in events[1::2]]
        if state_at_dispatch in ("probe", "recovered_success"):
            assert [run["provider"] for run in runs] == ["PrimaryFetcher", backup.name]
            assert runs[0]["fallback_to"] == backup.name and runs[0]["error_type"] == "empty"
            assert runs[1]["success"] is True and runs[1].get("error_type") is None
            assert chip is valid and backup.calls == 1 and last.calls == 0
            assert breaker.get_status()[key] == CircuitBreaker.CLOSED
            if state_at_dispatch == "recovered_success":
                next_chip, _, _ = _run_with_chip_diagnostics(manager)
                assert next_chip is valid and backup.calls == 2 and last.calls == 0
            return

        if state_at_dispatch == "recovered_failure":
            assert [run["provider"] for run in runs] == ["PrimaryFetcher", backup.name, last.name]
            assert runs[0]["fallback_to"] == backup.name
            assert runs[1]["fallback_to"] == last.name and runs[1]["error_type"] == "RuntimeError"
            assert chip is last._result and last.calls == 1
            assert backup.calls == 1
            assert breaker.get_status()[key] == CircuitBreaker.CLOSED
            second_chip, _, _ = _run_with_chip_diagnostics(manager)
            assert second_chip is last._result
            assert backup.calls == 2 and breaker.get_status()[key] == CircuitBreaker.OPEN
            _run_with_chip_diagnostics(manager)
            assert backup.calls == 2
            return

        assert [run["provider"] for run in runs] == ["PrimaryFetcher", last.name]
        assert runs[0]["fallback_to"] == last.name
        assert chip is last._result and last.calls == 1 and backup.calls == 0
        if state_at_dispatch == "busy":
            assert breaker.get_status()[key] == CircuitBreaker.HALF_OPEN
            assert not breaker.is_available(key)
            breaker.record_success(key, probe_token=owner)
            assert breaker.get_status()[key] == CircuitBreaker.CLOSED
        else:
            assert breaker.get_status()[key] == CircuitBreaker.OPEN
            assert not breaker.is_available(key)


def test_chip_waiter_gets_full_probe_window_from_actual_dispatch():
    """A full probe window starts when the queued request actually invokes the source."""
    key = "backup_chip"
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=600)
    entered, resume, waiting = Event(), Event(), Event()
    valid = ChipDistribution(code="600519", avg_cost=12.3, concentration_90=0.13)

    class BlockingBackup(_ChipFetcher):
        def get_chip_distribution(self, stock_code):
            entered.set()
            if not resume.wait(timeout=3):
                raise TimeoutError("Blocking chip request was not released")
            return super().get_chip_distribution(stock_code)

    backup = BlockingBackup("BackupFetcher", 0, valid)
    manager = DataFetcherManager([backup])
    lock = manager._get_fetcher_call_lock(backup)

    class ObservedLock:
        def acquire(self, timeout=-1):
            acquired = lock.acquire(timeout=timeout)
            if not acquired:
                waiting.set()
            return acquired

        def release(self):
            lock.release()

        def __enter__(self):
            waiting.set()
            lock.acquire()
            return self

        def __exit__(self, *exc_info):
            lock.release()

    events = []
    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
        patch.object(manager, "_get_fetcher_call_lock", return_value=ObservedLock()),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        clock.time.return_value = 1000
        breaker.record_failure(key)
        clock.time.return_value = 1600
        with lock:
            queued = pool.submit(_run_with_chip_diagnostics, manager, events.append)
            assert waiting.wait(timeout=3)
            assert breaker.get_status()[key] == CircuitBreaker.HALF_OPEN
            clock.time.return_value = 2200  # The waiter's original half-open window has expired.

        assert entered.wait(timeout=3)
        assert breaker.get_status()[key] == CircuitBreaker.HALF_OPEN
        other = object()
        assert not breaker.is_available(key, probe_token=other)
        clock.time.return_value = 2799
        assert not breaker.is_available(key, probe_token=other)
        resume.set()
        chip, diagnostics, _ = queued.result(timeout=3)

    assert chip is valid and backup.calls == 1
    assert breaker.get_status()[key] == CircuitBreaker.CLOSED
    assert [event["type"] for event in events] == ["provider_run_started", "provider_run"]
    assert events[0]["node_id"] == events[1]["node_id"]
    assert diagnostics["provider_runs"][0]["success"] is True


def test_breaker_reacquire_rejects_reservation_cleared_by_timeout_reprobe():
    """A timed-out waiter cannot call with its old token or release the new owner."""
    key = "backup_chip"
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=600)
    with patch("data_provider.realtime_types.time") as clock:
        clock.time.return_value = 1000
        breaker.record_failure(key)
        clock.time.return_value = 1600
        stale = object()
        assert breaker.is_available(key, probe_token=stale)
        clock.time.return_value = 2200
        owner = object()
        assert breaker.is_available(key, probe_token=owner)

        assert breaker.acquire_for_call(key, stale) is None
        breaker.release_unused_probe(key, stale)
        assert breaker.get_status()[key] == CircuitBreaker.HALF_OPEN
        assert not breaker.is_available(key)
        breaker.record_success(key, probe_token=owner)
        assert breaker.get_status()[key] == CircuitBreaker.CLOSED


def test_chip_started_callback_cannot_authorize_revoked_dispatch():
    """A synchronous start callback may trip the breaker, so admission is refreshed again."""
    key = "backup_chip"
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)
    valid = ChipDistribution(code="600519", avg_cost=12.3, concentration_90=0.13)
    backup = _ChipFetcher("BackupFetcher", 1, valid)
    last = _ChipFetcher("LastFetcher", 2, ChipDistribution(code="600519", avg_cost=10.0))
    manager = DataFetcherManager([_ChipFetcher("PrimaryFetcher", 0, None), backup, last])
    events = []

    def on_event(event):
        events.append(event)
        if event["type"] == "provider_run_started" and event["metadata"]["provider"] == backup.name:
            for _ in range(breaker.failure_threshold):
                breaker.record_failure(key)

    with (
        patch("data_provider.realtime_types.get_chip_circuit_breaker", return_value=breaker),
        patch("data_provider.realtime_types.time") as clock,
    ):
        clock.time.return_value = 1000
        chip, diagnostics, _ = _run_with_chip_diagnostics(manager, on_event)

    runs = diagnostics["provider_runs"]
    assert chip is last._result and last.calls == 1 and backup.calls == 0
    assert [run["provider"] for run in runs] == ["PrimaryFetcher", backup.name, last.name]
    assert runs[0]["fallback_to"] == backup.name
    assert runs[1]["fallback_to"] == last.name and runs[1]["error_type"] == "CircuitOpen"
    assert breaker.get_status()[key] == CircuitBreaker.OPEN
    assert [event["type"] for event in events] == ["provider_run_started", "provider_run"] * len(runs)
    assert [event["node_id"] for event in events[::2]] == [event["node_id"] for event in events[1::2]]


def test_chip_provider_diagnostics_and_short_disconnect_backoff(monkeypatch):
    import sys
    from http.client import RemoteDisconnected
    from unittest.mock import Mock

    from data_provider.akshare_fetcher import AkshareFetcher
    from data_provider.tushare_fetcher import TushareFetcher, TusharePermissionError
    from src.services.run_diagnostics import build_run_diagnostic_summary, format_copyable_diagnostics

    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=600)
    monkeypatch.setattr("data_provider.realtime_types.get_chip_circuit_breaker", lambda: breaker)
    tushare = object.__new__(TushareFetcher)
    tushare._api = Mock()
    tushare.is_api_denied = Mock(side_effect=[False, True, True, True])
    tushare.get_trade_time = Mock(return_value="20261221")
    tushare._call_api_with_rate_limit = Mock(side_effect=TusharePermissionError("cyq_chips", "private-marker"))
    akshare = object.__new__(AkshareFetcher)
    akshare._set_random_user_agent = Mock()
    akshare._enforce_rate_limit = Mock()
    request = Mock(side_effect=RemoteDisconnected("private-marker"))
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_cyq_em=request))
    manager = DataFetcherManager([tushare, akshare])
    _, first, _ = _run_with_chip_diagnostics(manager)
    assert "private-marker" not in str(first)
    assert {run["error_type"] for run in first["provider_runs"]} == {"PermissionDenied", "ConnectionFailure"}
    assert first["chip_skips"] == {"MiaoxiangFetcher": "NotConfigured"}
    summary = build_run_diagnostic_summary(context_snapshot={"diagnostics": first})
    assert summary["components"]["chip"]["status"] == "degraded"
    text = format_copyable_diagnostics(summary)
    for expected in ("Tushare", "权限不足", "AkShare", "连接中断", "未配置 MX_APIKEY"):
        assert expected in text
    _, second, _ = _run_with_chip_diagnostics(manager)
    assert "PermissionCooldown" in {run["error_type"] for run in second["provider_runs"]}
    _, third, _ = _run_with_chip_diagnostics(manager)
    assert third["chip_skips"]["AkshareFetcher"] == "CircuitOpen"
    assert request.call_count == 2
    fallback_chip = ChipDistribution(code="600519", date="2026-12-21", source="miaoxiang", avg_cost=11)
    fallback = _ChipFetcher("MiaoxiangFetcher", 99, fallback_chip)
    recovered, diagnostics, _ = _run_with_chip_diagnostics(DataFetcherManager([akshare, fallback]))
    assert recovered is fallback_chip
    assert request.call_count == 2
    assert [run["provider"] for run in diagnostics["provider_runs"]] == ["MiaoxiangFetcher"]
    assert tushare._call_api_with_rate_limit.call_count == 1
    breaker._states["akshare_chip"]["last_failure_time"] -= 61
    _run_with_chip_diagnostics(manager)
    assert request.call_count == 3


@pytest.mark.parametrize("bad_date", ["2026-12-18", "2026-12-22", "", "bad-date"])
def test_frozen_chip_date_skips_mismatched_sources_and_reuses_fallback(bad_date, monkeypatch):
    from datetime import date

    from src.agent.tools import data_tools
    from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date
    from src.services.run_diagnostics import build_run_diagnostic_summary

    get_chip_circuit_breaker().reset()
    old = ChipDistribution(code="600519", date=bad_date, source="akshare", avg_cost=13)
    valid = ChipDistribution(code="600519", date="2026-12-21 00:00:00", source="miaoxiang", avg_cost=11)
    first = _ChipFetcher("AkshareFetcher", 0, old)
    fallback = _ChipFetcher("MiaoxiangFetcher", 1, valid)
    manager = DataFetcherManager([first, fallback])
    token = set_frozen_target_date(date(2026, 12, 21))
    try:
        chip, diagnostics, _ = _run_with_chip_diagnostics(manager)
        assert chip.source == "miaoxiang" and chip.date == "2026-12-21"
        summary = build_run_diagnostic_summary(context_snapshot={"diagnostics": diagnostics})
        assert "交易日" in summary["components"]["chip"]["message"]
        monkeypatch.setattr(data_tools, "_get_fetcher_manager", lambda: manager)
        with data_tools.agent_chip_scope(chip):
            result = data_tools._handle_get_chip_distribution("SH600519")
        assert result["source"] == "miaoxiang" and result["avg_cost"] == 11
        assert first.calls == fallback.calls == 1
    finally:
        reset_frozen_target_date(token)


def test_chip_series_selects_target_session_and_skips_invalid_profit_ratio(monkeypatch):
    import sys
    from datetime import date
    from unittest.mock import Mock

    import pandas as pd

    from data_provider.akshare_fetcher import AkshareFetcher
    from data_provider.miaoxiang_fetcher import MiaoxiangFetcher
    from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

    get_chip_circuit_breaker().reset()
    frame = pd.DataFrame({
        "日期": ["2026-12-21", "2026-12-22"], "平均成本": [12, 18],
        "获利比例": [0.9, 0.2], "90集中度": [0.3, 0.4], "70集中度": [0.1, 0.2],
    })
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_cyq_em=lambda symbol: frame))
    ak = object.__new__(AkshareFetcher)
    ak._set_random_user_agent = Mock()
    ak._enforce_rate_limit = Mock()
    mx = object.__new__(MiaoxiangFetcher)
    mx._query_tables = Mock(return_value=[{
        "table": {
            "headName": ["2026-12-22(日)", "2026-12-21(日)"],
            "平均成本": [13, 11], "获利比例": ["12%", "0.5％"],
            "90%筹码集中度": ["20%", "15%"], "70%筹码集中度": ["12%", "10%"],
        },
    }])
    manager = DataFetcherManager([ak, mx])
    token = set_frozen_target_date(date(2026, 12, 21))
    try:
        chip, _, _ = _run_with_chip_diagnostics(manager)
        assert chip.source == "akshare" and chip.avg_cost == 12
        frame.loc[0, "获利比例"] = 1.2
        chip, _, _ = _run_with_chip_diagnostics(manager)
        assert chip.source == "miaoxiang" and chip.avg_cost == 11
        assert chip.date == "2026-12-21"
        assert chip.profit_ratio == pytest.approx(0.005)
    finally:
        reset_frozen_target_date(token)


def test_frozen_chip_date_rejects_stale_tool_refetch(monkeypatch):
    from datetime import date

    from src.agent.tools import data_tools
    from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

    get_chip_circuit_breaker().reset()
    stale = ChipDistribution(code="600519", date="2026-12-18", source="akshare", avg_cost=13)
    provider = _ChipFetcher("AkshareFetcher", 0, stale)
    manager = DataFetcherManager([provider])
    monkeypatch.setattr(data_tools, "_get_fetcher_manager", lambda: manager)
    token = set_frozen_target_date(date(2026, 12, 21))
    try:
        with patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=True)):
            with data_tools.agent_chip_scope(stale):
                assert "error" in data_tools._handle_get_chip_distribution("600519")
        assert provider.calls == 1
    finally:
        reset_frozen_target_date(token)


def test_chip_scope_reuses_only_matching_success_and_resets(monkeypatch):
    from datetime import date
    from unittest.mock import Mock

    from src.agent.tools import data_tools
    from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

    chip = ChipDistribution(code="600519", date="2026-12-21", source="tushare", avg_cost=15, profit_ratio=0.4)
    manager = Mock()
    manager.get_chip_distribution.return_value = None
    monkeypatch.setattr(data_tools, "_get_fetcher_manager", lambda: manager)
    token = set_frozen_target_date(date(2026, 12, 21))
    try:
        with data_tools.agent_chip_scope(chip):
            result = data_tools._handle_get_chip_distribution("SH600519")
            assert result["source"] == "tushare" and result["date"] == chip.date
            manager.get_chip_distribution.assert_not_called()
            assert "error" in data_tools._handle_get_chip_distribution("000001")
            chip.date = "2026-12-18"
            assert "error" in data_tools._handle_get_chip_distribution("600519")
        chip.date = "2026-12-21"
        assert "error" in data_tools._handle_get_chip_distribution("600519")
        assert manager.get_chip_distribution.call_count == 3
    finally:
        reset_frozen_target_date(token)


def test_chip_diagnostic_summary_distinguishes_empty_unsupported_and_success():
    from src.services.run_diagnostics import build_run_diagnostic_summary

    runs = []
    snapshot = {"diagnostics": {"provider_runs": runs}}

    def components():
        return build_run_diagnostic_summary(context_snapshot=snapshot)["components"]

    assert "chip" not in components()
    runs.append(dict(data_type="chip", provider="AkshareFetcher", success=False, error_type="Unsupported"))
    assert components()["chip"]["status"] == "skipped"
    runs[0]["error_type"] = "empty"
    assert "无数据" in components()["chip"]["message"]
    runs.append(dict(data_type="chip", provider="MiaoxiangFetcher", success=True))
    assert "东方财富妙想 获取成功" in components()["chip"]["message"]


def test_agent_backs_off_only_after_a_completed_miss_for_the_same_stock_and_session(monkeypatch):
    from datetime import date
    from src.agent.tools import data_tools
    from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

    get_chip_circuit_breaker().reset()
    fetcher = _ChipFetcher("AkshareFetcher", 0, None)
    manager = DataFetcherManager(fetchers=[fetcher])
    monkeypatch.setattr(data_tools, "_get_fetcher_manager", lambda: manager)
    day = date(2026, 12, 21)
    token = set_frozen_target_date(day)
    try:
        with patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=True)):
            assert manager.get_chip_distribution("600519") is None
            fetcher._result = ChipDistribution(code="600519", date=day.isoformat(), avg_cost=12)
            with patch.object(data_tools, "time") as clock:
                clock.monotonic.return_value = 159.9
                with data_tools.agent_chip_scope(None, miss=("600519", day, 100)):
                    assert "error" in data_tools._handle_get_chip_distribution("SH600519")
                    assert fetcher.calls == 1
                    data_tools._handle_get_chip_distribution("000001")
                    assert fetcher.calls == 2
                    clock.monotonic.return_value = 160
                    assert data_tools._handle_get_chip_distribution("600519")["avg_cost"] == 12
                with data_tools.agent_chip_scope(None, miss=("600519", date(2026, 12, 18), 159)):
                    assert data_tools._handle_get_chip_distribution("600519")["avg_cost"] == 12
                assert data_tools._handle_get_chip_distribution("600519")["avg_cost"] == 12
                assert fetcher.calls == 5
    finally:
        reset_frozen_target_date(token)
        get_chip_circuit_breaker().reset()


def test_chip_diagnostics_show_only_the_matching_input_date_and_distinguish_skips():
    from src.services.run_diagnostics import build_run_diagnostic_summary

    fetcher = _ChipFetcher("AkshareFetcher", 0, None)
    manager = DataFetcherManager(fetchers=[fetcher])
    token = activate_run_diagnostic_context(trace_id="disabled")
    try:
        with patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=False)):
            assert manager.get_chip_distribution("600519") is None
        diagnostics = current_diagnostic_snapshot()
    finally:
        reset_run_diagnostic_context(token)
    assert fetcher.calls == 0 and not diagnostics["provider_runs"]
    snapshot = {"diagnostics": diagnostics}

    def component():
        return build_run_diagnostic_summary(context_snapshot=snapshot)["components"]["chip"]

    assert component()["status"] == "skipped" and "已关闭" in component()["message"]
    diagnostics["chip_skips"] = {"pipeline": "Unsupported"}
    assert "指数" in component()["message"]
    diagnostics["chip_skips"] = {}
    diagnostics["provider_runs"] = [
        dict(data_type="chip", provider="TushareFetcher", success=False, error_type="PermissionDenied"),
        dict(data_type="chip", provider="AkshareFetcher", success=True),
    ]
    snapshot["chip_distribution_raw"] = {"source": "akshare", "date": "20261221"}
    assert "Tushare cyq_chips 接口权限不足" in component()["message"]
    assert "AkShare 获取成功（交易日 2026-12-21）" in component()["message"]
    assert component()["details"]["trade_date"] == "2026-12-21"
    snapshot["chip_distribution_raw"]["source"] = "tushare"
    assert "trade_date" not in component()["details"]
    snapshot["chip_distribution_raw"] = {"source": "akshare", "date": "private-invalid-value"}
    assert "private-invalid-value" not in str(component())
