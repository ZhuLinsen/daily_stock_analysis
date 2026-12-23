# -*- coding: utf-8 -*-
"""Regression tests for RuntimeSchedulerService scheduling ownership."""

from __future__ import annotations

import io
import json
import logging
import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.notification_capabilities import get_channel_profile
from src.services.runtime_scheduler import (
    CLI_SCHEDULER_OWNER_ENV,
    DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS,
    RUNTIME_SCHEDULER_ARGS_ENV,
    RUNTIME_SCHEDULER_CHILD_ENV,
    RUNTIME_SCHEDULER_FORCE_ENABLED_ENV,
    RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV,
    RUNTIME_SCHEDULER_SUPPRESS_START_ENV,
    RUNTIME_SCHEDULER_TIMEOUT_ENV,
    RuntimeSchedulerService,
    WORKER_EXIT_GRACE_SECONDS,
    _initialize_child_worker_logging,
    _run_scheduled_analysis_process,
)


def _run_scheduled_analysis_process_offline_stub(
    result_queue: Any,
    env_file_str: str,
    log_dir_str: str,
    rotate_small: bool = False,
    no_console: bool = False,
) -> None:
    """Top-level spawn target wrapping _run_scheduled_analysis_process with an offline runner."""
    os.environ["ENV_FILE"] = env_file_str
    os.environ["LOG_DIR"] = log_dir_str
    if no_console:
        sys.stdout = sys.stderr = None

    def _offline_runner(config: Any, args: Any, stock_codes: Any) -> bool:
        if rotate_small:
            for handler in logging.getLogger().handlers:
                if hasattr(handler, "maxBytes"):
                    handler.maxBytes = 512
            from src.core.pipeline import StockAnalysisPipeline

            pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
            pipeline.fetcher_manager = MagicMock()
            pipeline._prefetch_batch_data(stock_codes, dry_run=False)
        pipeline_logger = logging.getLogger("src.core.pipeline")
        for idx in range(3 if rotate_small else 1):
            pipeline_logger.info(
                "Offline scheduled stock analysis executed for %s (step=%d)",
                ",".join(stock_codes or []),
                idx,
            )
        return True

    with patch("main.run_scheduled_analysis", side_effect=_offline_runner):
        _run_scheduled_analysis_process(
            result_queue,
            ["600519"],
            {"no_notify": True, "no_market_review": True, "dry_run": True},
        )


class _FakeJob:
    def __init__(self, schedule_module):
        self._schedule_module = schedule_module
        self.next_run = datetime(2026, 1, 1, 18, 0, 0)
        self.at_time = None
        self.job_func = None

    @property
    def day(self):
        return self

    def at(self, value):
        self.at_time = value
        hour, minute = [int(part) for part in value.split(":")]
        self.next_run = datetime(2026, 1, 1, hour, minute, 0)
        return self

    def do(self, fn):
        self.job_func = fn
        self._schedule_module.jobs.append(self)
        return self


class _FakeScheduleModule:
    def __init__(self):
        self.jobs = []

    def every(self):
        return _FakeJob(self)

    def get_jobs(self):
        return list(self.jobs)

    def run_pending(self):
        for job in list(self.jobs):
            job.job_func()

    def cancel_job(self, job):
        if job in self.jobs:
            self.jobs.remove(job)


class _NoopThread:
    def __init__(self, target=None, **kwargs):
        self.target = target
        self.kwargs = kwargs

    def start(self):
        return None

    def is_alive(self):
        return False


class _SynchronousThread(_NoopThread):
    def start(self):
        if self.target is not None:
            self.target()


_BLOCKING_THREAD_RELEASE = threading.Event()


def _blocking_thread_runner(config, args, stock_codes):
    _BLOCKING_THREAD_RELEASE.wait(timeout=5)
    return True


def _blocking_spawn_runner(result_queue, stock_codes, schedule_args_overrides):
    time.sleep(10)


def _successful_spawn_runner(result_queue, stock_codes, schedule_args_overrides):
    result_queue.put({"success": True, "error": None})


def _large_failure_spawn_runner(result_queue, stock_codes, schedule_args_overrides):
    result_queue.put({"success": False, "error": "x" * (1024 * 1024)})


def _exit_with_live_descendant_spawn_runner(result_queue, stock_codes, schedule_args_overrides):
    os.setsid()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid_file = Path(os.environ["DSA_TEST_DESCENDANT_PID_FILE"])
    pid_file.write_text(f"{os.getpid()} {child.pid}", encoding="utf-8")


def _block_with_isolated_descendant_spawn_runner(result_queue, stock_codes, schedule_args_overrides):
    os.setsid()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid_file = Path(os.environ["DSA_TEST_DESCENDANT_PID_FILE"])
    pid_file.write_text(f"{os.getpid()} {child.pid}", encoding="utf-8")
    time.sleep(30)


class RuntimeSchedulerServiceTestCase(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX session-isolation regression")
    def test_worker_fails_before_analysis_when_posix_session_isolation_fails(self) -> None:
        # patch.dict restores the parent environment after the worker entry
        # sets (and never unsets) the child marker itself: an unwrapped call
        # leaks ``DSA_RUNTIME_SCHEDULER_CHILD`` into sibling tests of the same
        # pytest process (CI backend-tests regression at the spawn-mark test).
        with patch.dict(os.environ), patch(
            "src.services.runtime_scheduler.os.setsid",
            side_effect=OSError("not permitted"),
        ), patch(
            "src.services.runtime_scheduler.os.getsid",
            return_value=101,
        ), patch(
            "src.services.runtime_scheduler.os.getpid",
            return_value=202,
        ):
            with self.assertRaisesRegex(OSError, "not permitted"):
                _run_scheduled_analysis_process(MagicMock(), None, {})

    def test_child_restores_due_occurrence_and_returns_skip_status(self) -> None:
        due = datetime(2026, 10, 2, 18)
        queue = MagicMock()
        worker = MagicMock()
        worker._run_analysis_locked.return_value = True
        worker._last_error = None
        worker._last_skip_reason = "scheduled_occurrence_already_claimed"
        with patch(
            "src.services.runtime_scheduler.os.setsid",
            create=not hasattr(os, "setsid"),
        ), patch(
            "src.services.runtime_scheduler.RuntimeSchedulerService", return_value=worker,
        ) as service_type:
            _run_scheduled_analysis_process(queue, None, {"_scheduled_for": due.isoformat(), "no_notify": True})
        service_type.assert_called_once_with(schedule_args_overrides={"no_notify": True})
        worker._run_analysis_locked.assert_called_once_with(None, scheduled_for=due)
        self.assertEqual(queue.put.call_args.args[0]["skipped"], "scheduled_occurrence_already_claimed")

    def test_spawn_child_marks_runtime_scheduler_child_env(self) -> None:
        """OR-COR-84d93ecb: the spawn child entry self-marks the process.

        The Web/API scheduler runs each analysis in a fresh ``spawn`` child
        that cannot reuse the parent's WeCom long-connection singleton.
        Downstream lazy-connect paths (the push sender) need a reliable
        in-child marker to refuse starting a SECOND connection for the same
        bot id — which would authenticate successfully and kick the parent's
        conversation connection off the air.
        """
        queue = MagicMock()
        worker = MagicMock()
        worker._run_analysis_locked.return_value = True
        worker._last_error = None
        worker._last_skip_reason = None
        # Same-process leak defense: the marker is set inside the worker and
        # never unset, so any sibling test invoking the worker entry without
        # an env guard leaves ``DSA_RUNTIME_SCHEDULER_CHILD`` behind for the
        # rest of the pytest process (CI backend-tests regression). Pop the
        # leftover before snapshotting so this test measures its own
        # mark/restore behavior deterministically.
        os.environ.pop(RUNTIME_SCHEDULER_CHILD_ENV, None)
        # os.setsid only exists on posix (the child entry calls it there);
        # create=True keeps this regression runnable on Windows too.
        with patch.dict(os.environ, {}, clear=False), patch(
            "src.services.runtime_scheduler.os.setsid",
            create=not hasattr(os, "setsid"),
        ), patch(
            "src.services.runtime_scheduler.RuntimeSchedulerService",
            return_value=worker,
        ):
            _run_scheduled_analysis_process(queue, None, {})
            self.assertEqual(
                os.environ.get(RUNTIME_SCHEDULER_CHILD_ENV), "1",
                "spawn child process did not mark itself as a scheduler child",
            )
        # patch.dict restores the parent environment: the Web/API main
        # process itself must never carry the child marker.
        self.assertIsNone(os.environ.get(RUNTIME_SCHEDULER_CHILD_ENV))

    def test_analysis_timeout_reads_current_environment_with_safe_bounds(self) -> None:
        service = RuntimeSchedulerService()

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                service._analysis_timeout_seconds(),
                DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS,
            )

        for value, expected in (
            ("0", 60),
            ("59", 60),
            ("60", 60),
            ("600", 600),
            ("invalid", DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS),
        ):
            with self.subTest(value=value), patch.dict(
                os.environ,
                {RUNTIME_SCHEDULER_TIMEOUT_ENV: value},
                clear=True,
            ):
                self.assertEqual(service._analysis_timeout_seconds(), expected)

    def test_run_analysis_args_include_workers(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        seen_args = []

        def runner(config_arg, args, stock_codes):
            seen_args.append(args)

        service = RuntimeSchedulerService(
            config_provider=lambda: config,
            task_runner=runner,
        )
        service._reload_config = lambda: config

        service._run_analysis_once()

        self.assertEqual(len(seen_args), 1)
        self.assertTrue(hasattr(seen_args[0], "workers"))
        self.assertIsNone(seen_args[0].workers)

    def test_run_analysis_args_preserve_startup_schedule_flags(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        seen_args = []

        def runner(config_arg, args, stock_codes):
            seen_args.append(args)

        service = RuntimeSchedulerService(
            config_provider=lambda: config,
            task_runner=runner,
            schedule_args_overrides={
                "no_notify": True,
                "no_market_review": True,
                "dry_run": True,
                "force_run": True,
                "single_notify": True,
                "no_context_snapshot": True,
                "workers": 3,
                "serve": True,
            },
        )
        service._reload_config = lambda: config

        service._run_analysis_once()

        self.assertEqual(len(seen_args), 1)
        self.assertTrue(seen_args[0].no_notify)
        self.assertTrue(seen_args[0].no_market_review)
        self.assertTrue(seen_args[0].dry_run)
        self.assertTrue(seen_args[0].force_run)
        self.assertTrue(seen_args[0].single_notify)
        self.assertTrue(seen_args[0].no_context_snapshot)
        self.assertEqual(seen_args[0].workers, 3)
        self.assertFalse(seen_args[0].serve)
        self.assertTrue(seen_args[0].serve_only)

    def test_default_runner_does_not_mark_failed_analysis_return_success(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._reload_config = lambda: config

        with patch("main.run_full_analysis", return_value=False) as run_full_analysis:
            service._run_analysis_once()

        run_full_analysis.assert_called_once()
        self.assertTrue(run_full_analysis.call_args.kwargs["raise_errors"])
        status = service.status()
        self.assertIsNone(status["last_success_at"])
        self.assertIn("reported failure", status["last_error"])

    def test_run_now_rejects_when_analysis_is_already_running(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._run_lock.acquire()
        try:
            result = service.run_now()
        finally:
            service._run_lock.release()

        self.assertFalse(result["accepted"])
        self.assertTrue(result["running"])
        self.assertEqual(result["reason"], "analysis_already_running")
        status = service.status()
        self.assertEqual(status["last_skip_reason"], "analysis_already_running")
        self.assertIsNotNone(status["last_skipped_at"])

    def test_run_now_runs_analysis_with_default_stock_scope(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._analysis_process_target = _successful_spawn_runner
        result = service.run_now()

        self.assertTrue(result["accepted"])
        deadline = time.monotonic() + 4
        while service.status()["last_success_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        status = service.status()
        self.assertFalse(status["running"])
        self.assertIsNotNone(status["last_run_at"])
        self.assertIsNotNone(status["last_success_at"])
        self.assertIsNone(status["last_error"])

    def test_blocked_scheduled_analysis_times_out_and_allows_next_run(self) -> None:
        fake_schedule = _FakeScheduleModule()
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(
            config_provider=lambda: config,
            task_runner=_blocking_thread_runner,
        )
        service._reload_config = lambda: config
        service._analysis_process_target = _blocking_spawn_runner
        service._analysis_timeout_seconds = lambda: 1

        with patch.dict(sys.modules, {"schedule": fake_schedule}), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ):
            service.reconcile_from_config()

        callback_returned = threading.Event()
        trigger = threading.Thread(
            target=lambda: (fake_schedule.run_pending(), callback_returned.set()),
            daemon=True,
        )
        _BLOCKING_THREAD_RELEASE.clear()
        trigger.start()
        try:
            self.assertTrue(
                callback_returned.wait(timeout=0.5),
                "the scheduler callback remained blocked by analysis",
            )

            deadline = time.monotonic() + 10
            while service.status()["last_error"] is None and time.monotonic() < deadline:
                time.sleep(0.05)

            status = service.status()
            self.assertFalse(status["running"])
            self.assertIn("timed out after 1s", status["last_error"])

            service._analysis_process_target = _successful_spawn_runner
            # The recovery assertion is about releasing the run lock, not
            # whether a spawn interpreter can import dependencies within 1s.
            service._analysis_timeout_seconds = lambda: 5
            self.assertTrue(service.run_now()["accepted"])

            deadline = time.monotonic() + 10
            while service.status()["last_success_at"] is None and time.monotonic() < deadline:
                time.sleep(0.05)

            status = service.status()
            self.assertFalse(status["running"])
            self.assertIsNotNone(status["last_success_at"])
            self.assertIsNone(status["last_error"])
        finally:
            _BLOCKING_THREAD_RELEASE.set()
            trigger.join(timeout=5)

    def test_stop_terminates_active_analysis_worker(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._analysis_process_target = _blocking_spawn_runner

        self.assertTrue(service.run_now()["accepted"])
        deadline = time.monotonic() + 5
        while service.status()["last_run_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(service.status()["last_run_at"])

        service.stop()

        deadline = time.monotonic() + 5
        while service.status()["running"] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(service.status()["running"])

    def test_stop_does_not_record_expected_worker_termination_as_error(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._analysis_process_target = _blocking_spawn_runner

        self.assertTrue(service.run_now()["accepted"])
        deadline = time.monotonic() + 5
        while service.status()["last_run_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(service.status()["last_run_at"])

        service.stop()

        deadline = time.monotonic() + 5
        while service.status()["running"] and time.monotonic() < deadline:
            time.sleep(0.05)
        status = service.status()
        self.assertFalse(status["running"])
        self.assertIsNone(status["last_error"])

    def test_stale_scheduled_callback_cannot_start_after_stop(self) -> None:
        fake_schedule = _FakeScheduleModule()
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)

        with patch.dict(sys.modules, {"schedule": fake_schedule}), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ):
            service.start()

        callback = fake_schedule.get_jobs()[0].job_func
        service.stop()

        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context"
        ) as get_context:
            self.assertFalse(callback())

        get_context.assert_not_called()
        self.assertFalse(service.status()["running"])

    def test_watchdog_reads_large_worker_result_before_joining(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._analysis_process_target = _large_failure_spawn_runner
        service._analysis_timeout_seconds = lambda: 2

        self.assertTrue(service.run_now()["accepted"])
        deadline = time.monotonic() + 5
        while service.status()["last_error"] is None and time.monotonic() < deadline:
            time.sleep(0.05)

        self.assertTrue(service.status()["last_error"].startswith("x"))

    def test_keeps_success_result_when_worker_needs_cleanup(self) -> None:
        service = RuntimeSchedulerService(config_provider=lambda: SimpleNamespace())
        context = MagicMock()
        process = context.Process.return_value
        process.is_alive.return_value = True
        context.Queue.return_value.get.return_value = {"success": True}

        with patch("src.services.runtime_scheduler.multiprocessing.get_context", return_value=context), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ) as terminate:
            service._run_analysis_with_watchdog()

        terminate.assert_called_once_with(process)
        self.assertIsNotNone(service.status()["last_success_at"])
        self.assertIsNone(service.status()["last_error"])

    def test_worker_flushes_result_queue_after_put(self) -> None:
        queue = MagicMock()
        worker = MagicMock()
        worker._run_analysis_locked.return_value = True
        worker._last_error = None
        worker._last_skip_reason = None
        with patch.dict(os.environ), patch(
            "src.services.runtime_scheduler.os.setsid",
            create=not hasattr(os, "setsid"),
        ), patch(
            "src.services.runtime_scheduler.RuntimeSchedulerService", return_value=worker,
        ):
            _run_scheduled_analysis_process(queue, None, {})
        queue.put.assert_called_once()
        queue.close.assert_called_once()
        queue.join_thread.assert_called_once()

    def test_watchdog_preserves_result_and_terminates_slow_exiting_worker(self) -> None:
        for worker_result, expected_success_set, expected_error in (
            ({"success": True, "error": None, "skipped": None}, True, None),
            ({"success": False, "error": "upstream error", "skipped": None}, False, "upstream error"),
        ):
            config = SimpleNamespace(stock_list=["600519"])
            service = RuntimeSchedulerService(config_provider=lambda: config)
            join_timeouts = []

            class _SlowExitProcess:
                def __init__(self, *args, **kwargs):
                    self.pid = 515151
                    self.exitcode = None
                    self._alive = True

                def start(self) -> None:
                    return None

                def is_alive(self) -> bool:
                    return self._alive

                def join(self, timeout=None) -> None:
                    join_timeouts.append(timeout)

                def terminate(self) -> None:
                    self._alive = False

                def kill(self) -> None:
                    self._alive = False

            class _ResultQueue:
                def get(self, timeout=None):
                    return dict(worker_result)

                def cancel_join_thread(self) -> None:
                    return None

                def close(self) -> None:
                    return None

            fake_context = SimpleNamespace(
                Queue=lambda: _ResultQueue(),
                Process=_SlowExitProcess,
            )

            with patch(
                "src.services.runtime_scheduler.multiprocessing.get_context",
                return_value=fake_context,
            ), patch(
                "src.services.runtime_scheduler._terminate_analysis_process_tree",
            ) as terminate_tree:
                self.assertTrue(service._run_lock.acquire(blocking=False))
                service._run_analysis_with_watchdog(["600519"], lock_held=True)

            terminate_tree.assert_called_once()
            self.assertEqual(join_timeouts, [WORKER_EXIT_GRACE_SECONDS])
            status = service.status()
            self.assertEqual(status["last_error"], expected_error)
            if expected_success_set:
                self.assertIsNotNone(status["last_success_at"])
            else:
                self.assertIsNone(status["last_success_at"])

    @unittest.skipUnless(os.name == "posix", "POSIX process-group regression")
    def test_worker_exit_without_result_terminates_remaining_process_group(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._analysis_process_target = _exit_with_live_descendant_spawn_runner

        with tempfile.TemporaryDirectory() as temp_dir:
            pid_file = Path(temp_dir) / "descendant.pid"
            process_group_id = None
            child_pid = None
            try:
                with patch.dict(
                    os.environ,
                    {"DSA_TEST_DESCENDANT_PID_FILE": str(pid_file)},
                ):
                    self.assertTrue(service.run_now()["accepted"])
                    deadline = time.monotonic() + 5
                    while not pid_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(pid_file.exists())
                    process_group_id, child_pid = [
                        int(value) for value in pid_file.read_text(encoding="utf-8").split()
                    ]

                    while service.status()["running"] and time.monotonic() < deadline:
                        time.sleep(0.05)

                self.assertFalse(service.status()["running"])
                self.assertIn("exited without a result", service.status()["last_error"])
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                if process_group_id is not None:
                    try:
                        os.killpg(process_group_id, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    @unittest.skipUnless(os.name == "posix", "POSIX process-tree regression")
    def test_stop_terminates_descendant_in_a_nested_process_group(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._analysis_process_target = _block_with_isolated_descendant_spawn_runner

        with tempfile.TemporaryDirectory() as temp_dir:
            pid_file = Path(temp_dir) / "descendant.pid"
            process_group_id = None
            child_pid = None
            try:
                with patch.dict(
                    os.environ,
                    {"DSA_TEST_DESCENDANT_PID_FILE": str(pid_file)},
                ):
                    self.assertTrue(service.run_now()["accepted"])
                    deadline = time.monotonic() + 5
                    while not pid_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(pid_file.exists())
                    process_group_id, child_pid = [
                        int(value) for value in pid_file.read_text(encoding="utf-8").split()
                    ]

                    service.stop()
                    while service.status()["running"] and time.monotonic() < deadline:
                        time.sleep(0.05)

                self.assertFalse(service.status()["running"])
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                for group_id in (child_pid, process_group_id):
                    if group_id is None:
                        continue
                    try:
                        os.killpg(group_id, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_run_now_uses_shared_lock_across_service_instances(self) -> None:
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
        )
        primary_service = RuntimeSchedulerService(config_provider=lambda: config)
        secondary_service = RuntimeSchedulerService(config_provider=lambda: config)

        self.assertIs(primary_service._run_lock, secondary_service._run_lock)

        primary_service._run_lock.acquire()
        try:
            result = secondary_service.run_now()
        finally:
            primary_service._run_lock.release()

        self.assertFalse(result["accepted"])
        self.assertEqual(result["running"], True)
        self.assertEqual(result["reason"], "analysis_already_running")
        status = secondary_service.status()
        self.assertEqual(status["last_skip_reason"], "analysis_already_running")
        self.assertIsNotNone(status["last_skipped_at"])

    def test_run_now_endpoint_returns_conflict_when_scheduler_is_busy(self) -> None:
        from api.v1.endpoints.system_config import run_scheduler_now

        scheduler = MagicMock()
        scheduler.run_now.return_value = {
            "accepted": False,
            "running": True,
            "reason": "analysis_already_running",
        }

        with self.assertRaises(HTTPException) as captured:
            run_scheduler_now(scheduler=scheduler)

        self.assertEqual(captured.exception.status_code, 409)
        self.assertEqual(captured.exception.detail["error"], "scheduler_busy")
        self.assertEqual(captured.exception.detail["reason"], "analysis_already_running")

    def test_reconcile_replaces_daily_jobs_without_triggering_old_jobs(self) -> None:
        fake_schedule = _FakeScheduleModule()
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["09:20"],
        )
        calls = []

        def runner(config_arg, args, stock_codes):
            calls.append("run")

        service = RuntimeSchedulerService(
            config_provider=lambda: config,
            task_runner=runner,
        )
        service._reload_config = lambda: config

        with patch.object(
            service,
            "_start_analysis_watchdog",
            side_effect=lambda stock_codes=None, **kwargs: calls.append("run") or True,
        ), patch.dict(sys.modules, {"schedule": fake_schedule}), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ):
            service.reconcile_from_config()
            old_jobs = fake_schedule.get_jobs()
            self.assertEqual([job.at_time for job in old_jobs], ["09:20"])

            config.schedule_times = ["15:10"]
            service.reconcile_from_config()

            self.assertEqual([job.at_time for job in fake_schedule.get_jobs()], ["15:10"])
            self.assertNotIn(old_jobs[0], fake_schedule.get_jobs())

            fake_schedule.run_pending()

        self.assertEqual(calls, ["run"])

    def test_initial_reconcile_can_run_immediately_once(self) -> None:
        fake_schedule = _FakeScheduleModule()
        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["09:20"],
        )
        calls = []

        def runner(config_arg, args, stock_codes):
            calls.append("run")

        service = RuntimeSchedulerService(
            config_provider=lambda: config,
            task_runner=runner,
        )
        service._reload_config = lambda: config

        with patch.object(
            service,
            "_start_analysis_watchdog",
            side_effect=lambda stock_codes=None, **kwargs: calls.append("run") or True,
        ), patch.dict(sys.modules, {"schedule": fake_schedule}), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ):
            service.reconcile_from_config(run_immediately=True)
            config.schedule_times = ["15:10"]
            service.reconcile_from_config()

        self.assertEqual(calls, ["run"])

    def test_background_task_active_requires_live_registered_scheduler(self) -> None:
        service = RuntimeSchedulerService()
        service._enabled = True
        service._scheduler = SimpleNamespace(
            _background_tasks=[{"name": "agent_event_monitor"}],
        )
        service._thread = SimpleNamespace(is_alive=lambda: True)

        self.assertTrue(service.is_background_task_active("agent_event_monitor"))
        self.assertFalse(service.is_background_task_active("missing"))

        service._thread = SimpleNamespace(is_alive=lambda: False)
        self.assertFalse(service.is_background_task_active("agent_event_monitor"))

    def test_start_registers_event_monitor_background_task(self) -> None:
        class _FakeScheduler:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.background_tasks = []
                self.daily_task = None
                self.daily_task_run_immediately = None
                self._jobs = []

            def set_daily_task(self, task, run_immediately: bool) -> None:
                self.daily_task = task
                self.daily_task_run_immediately = run_immediately

            def add_background_task(
                self,
                task: callable,
                interval_seconds: int,
                run_immediately: bool,
                name: str | None = None,
            ) -> None:
                self.background_tasks.append({
                    "task": task,
                    "interval_seconds": interval_seconds,
                    "run_immediately": run_immediately,
                    "name": name,
                })

            def run(self) -> None:
                return None

            def stop(self) -> None:
                return None

            @property
            def schedule(self):
                class _Namespace:
                    @staticmethod
                    def get_jobs():
                        return []

                return _Namespace

            @property
            def schedule_time(self):
                return self.kwargs.get("schedule_time")

        fake_worker = MagicMock()
        fake_worker.run_once.return_value = {"triggered": 2}

        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
            agent_event_monitor_enabled=True,
            agent_event_monitor_interval_minutes=7,
        )

        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._reload_config = lambda: config

        with patch(
            "src.services.runtime_scheduler.Scheduler",
            _FakeScheduler,
        ), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ), patch("src.services.alert_worker.AlertWorker", return_value=fake_worker):
            service.start()

        scheduler = service._scheduler
        self.assertIsNotNone(scheduler)
        self.assertEqual(len(scheduler.background_tasks), 1)  # type: ignore[attr-defined]
        self.assertEqual(scheduler.background_tasks[0]["name"], "agent_event_monitor")  # type: ignore[index]
        self.assertEqual(scheduler.background_tasks[0]["interval_seconds"], 7 * 60)  # type: ignore[index]
        self.assertEqual(scheduler.background_tasks[0]["run_immediately"], True)  # type: ignore[index]
        scheduler.background_tasks[0]["task"]()  # type: ignore[index]
        fake_worker.run_once.assert_called_once()

    def test_rebuild_reuses_event_monitor_without_immediate_rerun(self) -> None:
        schedulers = []

        class _FakeScheduler:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.background_tasks = []
                self.daily_task = None
                self.daily_task_run_immediately = None
                self._jobs = []
                schedulers.append(self)

            def set_daily_task(self, task, run_immediately: bool) -> None:
                self.daily_task = task
                self.daily_task_run_immediately = run_immediately

            def add_background_task(
                self,
                task: callable,
                interval_seconds: int,
                run_immediately: bool,
                name: str | None = None,
            ) -> None:
                self.background_tasks.append({
                    "task": task,
                    "interval_seconds": interval_seconds,
                    "run_immediately": run_immediately,
                    "name": name,
                })

            def run(self) -> None:
                return None

            def stop(self) -> None:
                return None

            @property
            def schedule(self):
                class _Namespace:
                    @staticmethod
                    def get_jobs():
                        return []

                return _Namespace

            @property
            def schedule_time(self):
                return self.kwargs.get("schedule_time")

        fake_worker = MagicMock()
        fake_worker.run_once.return_value = {"triggered": 0}

        config = SimpleNamespace(
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
            agent_event_monitor_enabled=True,
            agent_event_monitor_interval_minutes=7,
        )

        service = RuntimeSchedulerService(config_provider=lambda: config)
        service._reload_config = lambda: config

        with patch(
            "src.services.runtime_scheduler.Scheduler",
            _FakeScheduler,
        ), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ), patch("src.services.alert_worker.AlertWorker", return_value=fake_worker) as worker_cls:
            service.reconcile_from_config()
            config.schedule_times = ["19:00"]
            config.agent_event_monitor_interval_minutes = 11
            service.reconcile_from_config()
            config.schedule_times = ["20:00"]
            service.reconcile_from_config()

        self.assertEqual(worker_cls.call_count, 1)
        self.assertEqual(len(schedulers), 3)
        first_task = schedulers[0].background_tasks[0]
        second_task = schedulers[1].background_tasks[0]
        third_task = schedulers[2].background_tasks[0]
        self.assertTrue(first_task["run_immediately"])
        self.assertFalse(second_task["run_immediately"])
        self.assertFalse(third_task["run_immediately"])
        self.assertIs(first_task["task"], second_task["task"])
        self.assertIs(first_task["task"], third_task["task"])
        self.assertEqual(second_task["interval_seconds"], 11 * 60)
        self.assertEqual(third_task["interval_seconds"], 11 * 60)

    def test_force_enabled_survives_time_reconcile_until_explicit_enabled_update(self) -> None:
        fake_schedule = _FakeScheduleModule()
        config = SimpleNamespace(
            schedule_enabled=False,
            schedule_time="18:00",
            schedule_times=["09:20"],
        )
        service = RuntimeSchedulerService(
            config_provider=lambda: config,
            force_enabled=True,
        )

        with patch.dict(sys.modules, {"schedule": fake_schedule}), patch(
            "src.services.runtime_scheduler.threading.Thread",
            _NoopThread,
        ):
            service.reconcile_from_config()
            self.assertTrue(service.status()["enabled"])

            config.schedule_times = ["15:10"]
            service.reconcile_from_config()
            self.assertTrue(service.status()["enabled"])
            self.assertEqual([job.at_time for job in fake_schedule.get_jobs()], ["15:10"])

            service.reconcile_from_config(clear_enabled_override=True)
            self.assertFalse(service.status()["enabled"])
            self.assertEqual(fake_schedule.get_jobs(), [])

    def test_lifespan_disables_runtime_scheduler_when_cli_owns_schedule(self) -> None:
        from api.app import create_app

        events = []

        class FakeRuntimeSchedulerService:
            def __init__(
                self,
                *,
                owns_schedule=True,
                force_enabled=False,
                run_immediately_in_background=False,
                schedule_args_overrides=None,
            ):
                self.owns_schedule = owns_schedule
                self.force_enabled = force_enabled
                events.append(("init", owns_schedule, force_enabled, run_immediately_in_background))

            def reconcile_from_config(self, *, run_immediately=False, clear_enabled_override=False):
                events.append((
                    "reconcile",
                    self.owns_schedule,
                    run_immediately,
                    clear_enabled_override,
                ))

            def stop(self):
                events.append(("stop", self.owns_schedule))

        class FakeSystemConfigService:
            def __init__(self, runtime_scheduler=None):
                self.runtime_scheduler = runtime_scheduler

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {CLI_SCHEDULER_OWNER_ENV: "true"},
            clear=False,
        ), patch(
            "src.config.get_config",
            return_value=SimpleNamespace(schedule_run_immediately=True),
        ), patch("api.app.RuntimeSchedulerService", FakeRuntimeSchedulerService), patch(
            "api.app.SystemConfigService",
            FakeSystemConfigService,
        ), patch("api.app._schedule_stock_index_background_refresh"):
            app = create_app(static_dir=Path(temp_dir))
            with TestClient(app):
                pass

        self.assertEqual(events, [
            ("init", False, False, True),
            ("reconcile", False, False, False),
            ("stop", False),
        ])

    def test_lifespan_passes_runtime_scheduler_start_flags(self) -> None:
        from api.app import create_app

        events = []

        class FakeRuntimeSchedulerService:
            def __init__(
                self,
                *,
                owns_schedule=True,
                force_enabled=False,
                run_immediately_in_background=False,
                schedule_args_overrides=None,
            ):
                events.append(("init", owns_schedule, force_enabled, run_immediately_in_background))

            def reconcile_from_config(self, *, run_immediately=False, clear_enabled_override=False):
                events.append(("reconcile", run_immediately, clear_enabled_override))

            def stop(self):
                events.append(("stop",))

        class FakeSystemConfigService:
            def __init__(self, runtime_scheduler=None):
                self.runtime_scheduler = runtime_scheduler

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                RUNTIME_SCHEDULER_FORCE_ENABLED_ENV: "true",
                RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV: "true",
            },
            clear=False,
        ), patch("api.app.RuntimeSchedulerService", FakeRuntimeSchedulerService), patch(
            "api.app.SystemConfigService",
            FakeSystemConfigService,
        ), patch("api.app._schedule_stock_index_background_refresh"):
            app = create_app(static_dir=Path(temp_dir))
            with TestClient(app):
                pass

        self.assertEqual(events, [
            ("init", True, True, True),
            ("reconcile", True, False),
            ("stop",),
        ])
        self.assertIsNone(os.getenv(RUNTIME_SCHEDULER_FORCE_ENABLED_ENV))
        self.assertIsNone(os.getenv(RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV))

    def test_lifespan_suppresses_initial_start_without_losing_runtime_ownership(self) -> None:
        from api.app import create_app

        events = []

        class FakeRuntimeSchedulerService:
            def __init__(
                self,
                *,
                owns_schedule=True,
                force_enabled=False,
                run_immediately_in_background=False,
                schedule_args_overrides=None,
            ):
                events.append(("init", owns_schedule, force_enabled, run_immediately_in_background))

            def reconcile_from_config(self, *, run_immediately=False, clear_enabled_override=False):
                events.append(("reconcile", run_immediately, clear_enabled_override))

            def stop(self):
                events.append(("stop",))

        class FakeSystemConfigService:
            def __init__(self, runtime_scheduler=None):
                self.runtime_scheduler = runtime_scheduler

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {RUNTIME_SCHEDULER_SUPPRESS_START_ENV: "true"},
            clear=False,
        ), patch(
            "src.config.get_config",
            return_value=SimpleNamespace(schedule_run_immediately=True),
        ), patch("api.app.RuntimeSchedulerService", FakeRuntimeSchedulerService), patch(
            "api.app.SystemConfigService",
            FakeSystemConfigService,
        ), patch("api.app._schedule_stock_index_background_refresh"):
            app = create_app(static_dir=Path(temp_dir))
            with TestClient(app):
                pass

        self.assertEqual(events, [
            ("init", True, False, True),
            ("stop",),
        ])
        self.assertIsNone(os.getenv(RUNTIME_SCHEDULER_SUPPRESS_START_ENV))

    def test_lifespan_passes_runtime_scheduler_args_overrides(self) -> None:
        from api.app import create_app

        events = []
        runtime_args = {
            "no_notify": True,
            "no_market_review": True,
            "dry_run": True,
            "force_run": True,
            "single_notify": True,
            "no_context_snapshot": True,
            "workers": 4,
        }

        class FakeRuntimeSchedulerService:
            def __init__(
                self,
                *,
                owns_schedule=True,
                force_enabled=False,
                run_immediately_in_background=False,
                schedule_args_overrides=None,
            ):
                events.append(("init_args", schedule_args_overrides))

            def reconcile_from_config(self, *, run_immediately=False, clear_enabled_override=False):
                events.append(("reconcile", run_immediately, clear_enabled_override))

            def stop(self):
                events.append(("stop",))

        class FakeSystemConfigService:
            def __init__(self, runtime_scheduler=None):
                self.runtime_scheduler = runtime_scheduler

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {RUNTIME_SCHEDULER_ARGS_ENV: json.dumps(runtime_args)},
            clear=False,
        ), patch(
            "src.config.get_config",
            return_value=SimpleNamespace(schedule_run_immediately=True),
        ), patch("api.app.RuntimeSchedulerService", FakeRuntimeSchedulerService), patch(
            "api.app.SystemConfigService",
            FakeSystemConfigService,
        ), patch("api.app._schedule_stock_index_background_refresh"):
            app = create_app(static_dir=Path(temp_dir))
            with TestClient(app):
                pass

        self.assertEqual(events[0], ("init_args", runtime_args))
        self.assertIsNone(os.getenv(RUNTIME_SCHEDULER_ARGS_ENV))

    def test_lifespan_uses_configured_run_immediately_without_override(self) -> None:
        from api.app import create_app

        events = []

        class FakeRuntimeSchedulerService:
            def __init__(
                self,
                *,
                owns_schedule=True,
                force_enabled=False,
                run_immediately_in_background=False,
                schedule_args_overrides=None,
            ):
                events.append(("init", owns_schedule, force_enabled, run_immediately_in_background))

            def reconcile_from_config(self, *, run_immediately=False, clear_enabled_override=False):
                events.append(("reconcile", run_immediately, clear_enabled_override))

            def stop(self):
                events.append(("stop",))

        class FakeSystemConfigService:
            def __init__(self, runtime_scheduler=None):
                self.runtime_scheduler = runtime_scheduler

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(os.environ, {}, clear=False), patch(
            "src.config.get_config",
            return_value=SimpleNamespace(schedule_run_immediately=True),
        ), patch("api.app.RuntimeSchedulerService", FakeRuntimeSchedulerService), patch(
            "api.app.SystemConfigService",
            FakeSystemConfigService,
        ), patch("api.app._schedule_stock_index_background_refresh"):
            os.environ.pop(CLI_SCHEDULER_OWNER_ENV, None)
            os.environ.pop(RUNTIME_SCHEDULER_FORCE_ENABLED_ENV, None)
            os.environ.pop(RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV, None)

            app = create_app(static_dir=Path(temp_dir))
            with TestClient(app):
                pass

        self.assertEqual(events, [
            ("init", True, False, True),
            ("reconcile", True, False),
            ("stop",),
        ])


@contextmanager
def _worker_log_directory():
    """Close test log files before TemporaryDirectory removes them on Windows."""
    root = logging.getLogger()
    original = list(root.handlers)
    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            yield tmp_dir
        finally:
            for handler in list(root.handlers):
                if handler not in original and isinstance(handler, logging.FileHandler):
                    root.removeHandler(handler)
                    handler.close()


class RuntimeSchedulerWecomRelayTestCase(unittest.TestCase):
    """OR-COR-a35bdd10: the parent relays deferred wecom reports.

    The spawn child cannot hold the parent's long-connection singleton, so
    it defers pushes into the module collector and hands them to the parent
    under ``pending_wecom_reports`` in the worker result dict. The parent —
    which owns the connection — must deliver each pair after consuming the
    result, without failing the analysis when delivery is impossible.
    """

    def _service_with_watchdog_result(self, queue_result, *, config):
        service = RuntimeSchedulerService(config_provider=lambda: config)
        context = MagicMock()
        process = context.Process.return_value
        process.is_alive.return_value = True
        context.Queue.return_value.get.return_value = queue_result
        return service, context

    def test_parent_relays_pending_wecom_reports_to_running_client(self) -> None:
        client = MagicMock()
        client.is_running = True
        client.send_to_chat.return_value = True
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", "report body")],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            service._run_analysis_with_watchdog()

        client.send_to_chat.assert_called_once_with("chat-push-1", "report body")
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_parent_relay_lazily_starts_stopped_client(self) -> None:
        """uvicorn 直启形态（OR-COR-a35bdd10 深化）：父进程客户端未运行时
        relay 必须带锁代启连接并投递。

        ``uvicorn server:app``（server.py 文档化的启动方式）不经过
        main.start_bot_stream_clients，父进程长连接从未被启动——父进程
        此时是唯一能安全建连的进程（子进程已被守卫禁止建连），relay 的
        正确职责从"不代启"变为"父进程负责确保连接"。
        """
        client = MagicMock()
        client.is_running = False
        client.start_background.return_value = True
        client.wait_for_auth_ready.return_value = True
        client.send_to_chat.return_value = True
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", "report body")],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            service._run_analysis_with_watchdog()

        client.start_background.assert_called_once()
        client.wait_for_auth_ready.assert_called_once()
        client.send_to_chat.assert_called_once_with("chat-push-1", "report body")
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_parent_relay_gives_up_when_lazy_start_fails(self) -> None:
        """代启失败（SDK 缺失/认证放弃）：log warning 放弃，不标失败调度。"""
        client = MagicMock()
        client.is_running = False
        client.start_background.return_value = False
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", "report body")],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            service._run_analysis_with_watchdog()

        client.start_background.assert_called_once()
        client.send_to_chat.assert_not_called()
        self.assertIsNone(service.status()["last_error"])
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_parent_relay_does_not_start_a_stopped_client(self) -> None:
        """子进程纵深防御：runtime-scheduler spawn 子进程内 relay 绝不代启
        （同 Bot ID 第二条连接会踢掉父进程会话）。

        语义修订（OR-COR-a35bdd10 深化）：本用例原断言"父进程未运行时
        永不代启"；uvicorn 直启形态下父进程是唯一能安全建连的进程，
        该分支已改为父进程带锁代启（见
        ``test_parent_relay_lazily_starts_stopped_client``）——"绝不代启"
        保留在子进程守卫这层纵深防御上。
        """
        client = MagicMock()
        client.is_running = False
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", "report body")],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ), patch.dict(
            os.environ, {RUNTIME_SCHEDULER_CHILD_ENV: "1"}
        ):
            service._run_analysis_with_watchdog()

        client.send_to_chat.assert_not_called()
        client.start_background.assert_not_called()
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_parent_relay_skipped_when_wecom_aibot_disabled(self) -> None:
        client = MagicMock()
        factory = MagicMock(return_value=client)
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", "report body")],
            },
            config=SimpleNamespace(),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            factory,
        ):
            service._run_analysis_with_watchdog()

        factory.assert_not_called()
        client.send_to_chat.assert_not_called()

    def test_parent_relay_swallows_per_item_send_failures(self) -> None:
        """投递失败只记日志：不得把成功完成的调度分析标成失败。"""
        client = MagicMock()
        client.is_running = True
        client.send_to_chat.side_effect = Exception("connection lost")
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", "report body")],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            service._run_analysis_with_watchdog()

        self.assertIsNone(service.status()["last_error"])
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_parent_relay_chunks_oversized_wecom_report_within_declared_limit(self) -> None:
        """OR-COR-1f63b4e7: the relay must chunk oversized deferred reports.

        The sender chunks at the capability table's ``max_text_bytes``
        (4096), but the parent relay handed the full sanitized report to a
        single ``send_to_chat`` markdown body — the server rejects oversized
        bodies, so a Web/API scheduled report over the limit was lost even
        though the analysis succeeded. 2000 CJK chars ≈ 6000 UTF-8 bytes:
        the relay must send multiple bodies, each within the declared
        limit, preserving the full payload across chunks.
        """
        declared_limit = get_channel_profile("wecom_aibot").max_text_bytes
        content = "涨" * 2000
        self.assertGreater(len(content.encode("utf-8")), declared_limit)
        client = MagicMock()
        client.is_running = True
        client.send_to_chat.return_value = True
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", content)],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            service._run_analysis_with_watchdog()

        self.assertGreaterEqual(
            client.send_to_chat.call_count,
            2,
            "content over the declared max_text_bytes must be relayed as "
            "multiple markdown bodies, not one oversized body",
        )
        total = ""
        for call in client.send_to_chat.call_args_list:
            chat_id, text = call.args
            self.assertEqual(chat_id, "chat-push-1")
            self.assertLessEqual(
                len(text.encode("utf-8")),
                declared_limit,
                "every relayed chunk must stay within the declared "
                "max_text_bytes",
            )
            total += text
        self.assertEqual(
            total.count("涨"),
            2000,
            "chunked relay must not drop or duplicate report payload",
        )
        self.assertIsNone(service.status()["last_error"])
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_parent_relay_stops_on_failed_chunk_without_failing_schedule(self) -> None:
        """块失败与既有约定一致（WecomAibotSender._send_chunked）：任一块
        失败即停止剩余块、只记日志，不把成功完成的调度分析翻成失败。"""
        content = "涨" * 3000  # 9000 UTF-8 bytes -> at least 3 chunks
        client = MagicMock()
        client.is_running = True
        attempts = {"n": 0}

        def fail_on_second(chatid, text, timeout_seconds=15.0):
            attempts["n"] += 1
            if attempts["n"] == 2:
                return False
            return True

        client.send_to_chat.side_effect = fail_on_second
        service, context = self._service_with_watchdog_result(
            {
                "success": True,
                "error": None,
                "pending_wecom_reports": [("chat-push-1", content)],
            },
            config=SimpleNamespace(wecom_aibot_enabled=True),
        )
        with patch(
            "src.services.runtime_scheduler.multiprocessing.get_context",
            return_value=context,
        ), patch(
            "src.services.runtime_scheduler._terminate_analysis_process_tree"
        ), patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ), patch(
            "src.services.runtime_scheduler.logger"
        ) as relay_logger:
            service._run_analysis_with_watchdog()

        self.assertEqual(
            client.send_to_chat.call_count,
            2,
            "chunked relay must stop at the first failed chunk and not "
            "attempt the remaining ones",
        )
        self.assertTrue(
            relay_logger.error.called,
            "a midway chunk failure must be logged, not silently swallowed",
        )
        self.assertIsNone(service.status()["last_error"])
        self.assertIsNotNone(service.status()["last_success_at"])

    def test_worker_logs_use_stable_independent_rotation_paths(self) -> None:
        first = RuntimeSchedulerService()
        second = RuntimeSchedulerService()
        with patch("src.logging_config.setup_logging") as setup, patch("logging.getLogger") as root:
            root.return_value.handlers = []
            for owner in (first, second, first):
                self.assertTrue(_initialize_child_worker_logging(SimpleNamespace(), owner._worker_log_id))
        prefixes = [call.kwargs["log_prefix"] for call in setup.call_args_list]
        self.assertEqual(prefixes[0], prefixes[2])
        self.assertNotEqual(prefixes[0], prefixes[1])

    def test_worker_masks_query_keys_and_reports_disk_full_only_once(self) -> None:
        root = logging.getLogger()
        previous_handlers = list(root.handlers)
        previous_level = root.level
        queue = MagicMock()
        output = io.StringIO()
        try:
            with tempfile.TemporaryDirectory() as tmp_dir, patch("sys.stdout", output):
                try:
                    cfg = SimpleNamespace(log_dir=tmp_dir, debug=True)
                    self.assertTrue(_initialize_child_worker_logging(cfg, "offline", queue))
                    try:
                        raise OSError("failed /quote?symbol=AAPL&token=fixture-only-key")
                    except OSError:
                        root.exception("request failed: %s", "https://example.invalid/?api_key=fixture-only-key")
                    files = list(Path(tmp_dir).glob("*.log"))
                    self.assertEqual(len(files), 2)
                    for text in [output.getvalue(), *(p.read_text(encoding="utf-8") for p in files)]:
                        self.assertIn("symbol=AAPL", text)
                        self.assertNotIn("fixture-only-key", text)
                    with patch("logging.handlers.RotatingFileHandler.shouldRollover", side_effect=OSError("disk full")):
                        root.warning("first failure")
                        root.warning("still running")
                    self.assertIn("still running", output.getvalue())
                    queue.put_nowait.assert_called_once_with({"event": "worker_log_unavailable"})
                finally:
                    for handler in list(root.handlers):
                        if handler not in previous_handlers:
                            handler.close()
        finally:
            root.handlers[:] = previous_handlers
            root.setLevel(previous_level)

    def test_parent_logs_worker_file_failure_without_consuming_result(self) -> None:
        service = RuntimeSchedulerService(config_provider=lambda: SimpleNamespace())
        context = MagicMock()
        context.Process.return_value.is_alive.return_value = False
        context.Queue.return_value.get.side_effect = [
            {"event": "worker_log_unavailable"}, {"success": True},
        ]
        with patch("src.services.runtime_scheduler.multiprocessing.get_context", return_value=context), \
                self.assertLogs("src.services.runtime_scheduler", level="WARNING") as captured:
            service._run_analysis_with_watchdog()
        overrides = context.Process.call_args.kwargs["args"][2]
        self.assertEqual(overrides["_worker_log_id"], service._worker_log_id)
        self.assertIn(service._worker_log_id, captured.output[0])
        self.assertIn("LOG_DIR", captured.output[0])
        self.assertIsNotNone(service.status()["last_success_at"])
        self.assertIsNone(service.status()["last_error"])

    def test_windowed_spawn_reports_logging_failure_to_parent_before_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocked = Path(tmp_dir) / "file"
            blocked.write_text("not a directory", encoding="utf-8")
            env = Path(tmp_dir) / ".env"
            env.write_text(f"LOG_DIR={blocked.as_posix()}\nSTOCK_LIST=600519\n", encoding="utf-8")
            ctx = multiprocessing.get_context("spawn")
            queue = ctx.Queue()
            process = ctx.Process(
                target=_run_scheduled_analysis_process_offline_stub,
                args=(queue, str(env), str(blocked), False, True),
            )
            process.start()
            try:
                self.assertEqual(queue.get(timeout=20), {"event": "worker_log_unavailable"})
                self.assertTrue(queue.get(timeout=20)["success"])
            finally:
                process.join(timeout=10)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
                queue.close()
                queue.join_thread()
            self.assertEqual(process.exitcode, 0)

    def test_initialize_child_worker_logging_degrades_to_stdout_on_oserror(self) -> None:
        root_logger = logging.getLogger()
        saved_handlers = list(root_logger.handlers)
        saved_level = root_logger.level
        try:
            for level_name in ("INFO", "ERROR", "CRITICAL"):
                for fail_stage in ("mkdir", "file_open"):
                    with self.subTest(level=level_name, fail_stage=fail_stage):
                        root_logger.handlers.clear()
                        captured_stdout = io.StringIO()
                        if fail_stage == "mkdir":
                            patcher = patch(
                                "src.logging_config.Path.mkdir",
                                side_effect=PermissionError("read-only directory"),
                            )
                        else:
                            patcher = patch(
                                "src.logging_config.RotatingFileHandler",
                                side_effect=PermissionError("cannot open log file"),
                            )
                        with patch("sys.stdout", captured_stdout), patcher:
                            ok = _initialize_child_worker_logging(
                                SimpleNamespace(
                                    log_dir="/readonly/logs",
                                    log_level=level_name,
                                    debug=False,
                                ),
                                "fallback",
                            )
                        self.assertFalse(ok)
                        self.assertFalse(
                            any(isinstance(h, logging.FileHandler) for h in root_logger.handlers)
                        )
                        self.assertTrue(
                            any(
                                isinstance(h, logging.StreamHandler)
                                and not isinstance(h, logging.FileHandler)
                                for h in root_logger.handlers
                            )
                        )
                        self.assertIn(
                            "File logging initialization failed in scheduler worker, degraded to stdout",
                            captured_stdout.getvalue(),
                        )
        finally:
            for handler in list(root_logger.handlers):
                if handler not in saved_handlers:
                    try:
                        handler.close()
                    except Exception:
                        pass
            root_logger.handlers.clear()
            for handler in saved_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(saved_level)

    def test_spawned_worker_writes_stock_analysis_log_file(self) -> None:
        """Issue #2803: parent serve-only and real spawn worker rotate disjoint log files safely."""
        from src.logging_config import setup_logging

        root_logger = logging.getLogger()
        saved_handlers = list(root_logger.handlers)
        saved_level = root_logger.level
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                tmp_path = Path(tmp_dir)
                log_dir = tmp_path / "logs"
                env_file = tmp_path / ".env"
                env_file.write_text(
                    f"LOG_DIR={log_dir.as_posix()}\nSTOCK_LIST=600519\n",
                    encoding="utf-8",
                )

                setup_logging(log_prefix="stock_analysis", log_dir=str(log_dir))
                for handler in root_logger.handlers:
                    if hasattr(handler, "maxBytes"):
                        handler.maxBytes = 256
                parent_logger = logging.getLogger("src.parent.serve")
                parent_logger.info("Parent serve-only log record before rotation")

                ctx = multiprocessing.get_context("spawn")
                result_queue = ctx.Queue()
                proc = ctx.Process(
                    target=_run_scheduled_analysis_process_offline_stub,
                    args=(result_queue, str(env_file), str(log_dir), True),
                    name="runtime-scheduled-analysis",
                )
                proc.start()
                for idx in range(3):
                    parent_logger.info("Parent serve-only concurrent rotation record %d", idx)
                try:
                    payload = result_queue.get(timeout=20)
                finally:
                    proc.join(timeout=10)
                    if proc.is_alive():
                        proc.terminate()
                        proc.join(timeout=5)
                    result_queue.close()
                    result_queue.join_thread()

                parent_logger.info("Parent serve-only log record after rotation")
                for handler in list(root_logger.handlers):
                    handler.flush()
                    if isinstance(handler, logging.FileHandler):
                        root_logger.removeHandler(handler)
                        handler.close()

                self.assertEqual(proc.exitcode, 0)
                self.assertTrue(payload["success"], f"Unexpected worker error: {payload}")

                parent_files = [
                    p
                    for p in log_dir.glob("stock_analysis_2*.log*")
                    if "stock_analysis_worker_" not in p.name and "_debug_" not in p.name
                ]
                worker_files = [
                    p
                    for p in log_dir.glob("stock_analysis_worker_*_2*.log*")
                    if "_debug_" not in p.name
                ]
                self.assertTrue(parent_files, f"Expected parent stock_analysis_*.log in {log_dir}")
                self.assertTrue(
                    worker_files,
                    f"Expected isolated stock_analysis_worker_*.log in {log_dir}",
                )
                parent_combined = "\n".join(
                    p.read_text(encoding="utf-8") for p in sorted(parent_files)
                )
                worker_combined = "\n".join(
                    p.read_text(encoding="utf-8") for p in sorted(worker_files)
                )
                self.assertIn("Parent serve-only log record before rotation", parent_combined)
                self.assertIn("Parent serve-only log record after rotation", parent_combined)
                self.assertGreaterEqual(len(worker_files), 2, "worker log should rotate")
                self.assertIn("Runtime scheduled analysis worker started", worker_combined)
                self.assertIn("[batch] stage=prefetch_names event=start", worker_combined)
                self.assertRegex(worker_combined, r"stage=prefetch_names event=end elapsed_ms=\d+")
                self.assertNotIn("stage=prefetch_names", parent_combined)
                self.assertIn(
                    "Offline scheduled stock analysis executed for 600519 (step=0)",
                    worker_combined,
                )
                self.assertIn(
                    "Offline scheduled stock analysis executed for 600519 (step=2)",
                    worker_combined,
                )
                self.assertIn("Runtime scheduled analysis worker completed", worker_combined)
            finally:
                for handler in list(root_logger.handlers):
                    if handler not in saved_handlers:
                        try:
                            handler.close()
                        except Exception:
                            pass
                root_logger.handlers.clear()
                for handler in saved_handlers:
                    root_logger.addHandler(handler)
                root_logger.setLevel(saved_level)

    def test_spawned_worker_emits_degradation_notice_on_unwritable_log_dir_with_error_level(
        self,
    ) -> None:
        """Real spawn worker with unwritable LOG_DIR and LOG_LEVEL=ERROR prints degradation notice and succeeds."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            blocked_log_target = tmp_path / "unwritable_log_file_blocking_mkdir"
            blocked_log_target.write_text("not a directory", encoding="utf-8")
            env_file = tmp_path / ".env"
            env_file.write_text(
                f"LOG_DIR={blocked_log_target.as_posix()}\n"
                "LOG_LEVEL=ERROR\n"
                "DEBUG=false\n"
                "STOCK_LIST=600519\n",
                encoding="utf-8",
            )
            driver_code = (
                "import json, multiprocessing, sys\n"
                "from tests.test_runtime_scheduler_service import "
                "_run_scheduled_analysis_process_offline_stub\n"
                "if __name__ == '__main__':\n"
                "    ctx = multiprocessing.get_context('spawn')\n"
                "    q = ctx.Queue()\n"
                "    p = ctx.Process(\n"
                "        target=_run_scheduled_analysis_process_offline_stub,\n"
                "        args=(q, sys.argv[1], sys.argv[2]),\n"
                "        name='runtime-scheduled-analysis',\n"
                "    )\n"
                "    p.start()\n"
                "    event = q.get(timeout=20)\n"
                "    assert event == {'event': 'worker_log_unavailable'}\n"
                "    payload = q.get(timeout=20)\n"
                "    p.join(timeout=10)\n"
                "    print('WORKER_RESULT_JSON=' + json.dumps({"
                "'exitcode': p.exitcode, 'success': payload.get('success'), 'error': payload.get('error')"
                "}))\n"
            )
            completed = subprocess.run(
                [sys.executable, "-c", driver_code, str(env_file), str(blocked_log_target)],
                cwd=str(Path(__file__).resolve().parents[1]),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                f"Driver failed: stdout={completed.stdout}\nstderr={completed.stderr}",
            )
            self.assertIn(
                "File logging initialization failed in scheduler worker, degraded to stdout",
                completed.stdout,
            )
            marker_lines = [
                line
                for line in completed.stdout.splitlines()
                if line.startswith("WORKER_RESULT_JSON=")
            ]
            self.assertEqual(len(marker_lines), 1, f"Missing marker in stdout: {completed.stdout}")
            worker_summary = json.loads(marker_lines[0].split("=", 1)[1])
            self.assertEqual(worker_summary["exitcode"], 0)
            self.assertTrue(worker_summary["success"], f"Worker reported error: {worker_summary}")

    def test_worker_sanitizer_masks_telegram_bot_token_in_url_path_and_query(self) -> None:
        from src.services.runtime_scheduler import _WorkerFormatter, _sanitize_worker_text

        token = "987654321:AAFakeTelegramSecretToken_xyz"
        err_msg = (
            "HTTPSConnectionPool(host='api.telegram.org', port=443): "
            f"Max retries exceeded with url: /bot{token}/sendMessage "
            f"(Caused by NewConnectionError) and https://api.telegram.org/bot{token}/sendDocument?token=extra_secret"
        )
        sanitized = _sanitize_worker_text(err_msg)
        self.assertNotIn(token, sanitized)
        self.assertNotIn("extra_secret", sanitized)
        self.assertIn("/bot***/sendMessage", sanitized)
        self.assertIn("/bot***/sendDocument?token=***", sanitized)
        # Non-credential repository paths containing /bot/ must stay untouched.
        self.assertEqual(_sanitize_worker_text("/app/bot/dispatcher.py:12"), "/app/bot/dispatcher.py:12")

        formatter = _WorkerFormatter(logging.Formatter("%(levelname)s %(message)s"))
        record = logging.LogRecord(
            name="src.notification_sender.telegram_sender",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Telegram send failed: %s",
            args=(err_msg,),
            exc_info=None,
        )
        formatted = formatter.format(record)
        self.assertNotIn(token, formatted)
        self.assertIn("/bot***/sendMessage", formatted)

    def test_worker_log_unavailable_persists_last_warning_in_scheduler_status(self) -> None:
        from queue import Queue

        class _FakeQueue(Queue):
            def cancel_join_thread(self):
                return None

            def close(self):
                return None

        class _FakeProcess:
            def __init__(self, target, args, name):
                self._queue = args[0]
                self.pid = 4242
                self.exitcode = 0
                self._alive = False

            def start(self):
                self._queue.put({"event": "worker_log_unavailable"})
                self._queue.put({"success": True, "error": None, "skipped": None, "pending_wecom_reports": []})

            def is_alive(self):
                return self._alive

            def join(self, timeout=None):
                return None

        class _FakeContext:
            def Queue(self):
                return _FakeQueue()

            def Process(self, target, args, name):
                return _FakeProcess(target, args, name)

        config = SimpleNamespace(
            stock_list=["600519"],
            schedule_enabled=True,
            schedule_time="18:00",
            schedule_times=["18:00"],
            wecom_aibot_enabled=False,
        )
        service = RuntimeSchedulerService(config_provider=lambda: config, owns_schedule=True)
        service._run_lock.acquire()
        with patch("multiprocessing.get_context", return_value=_FakeContext()):
            service._run_analysis_with_watchdog(lock_held=True, generation=0)

        status = service.status()
        self.assertIsNone(status["last_error"])
        self.assertIsNotNone(status["last_warning"])
        self.assertIn("could not open or write log files", status["last_warning"])
        self.assertIn("LOG_DIR", status["last_warning"])

        # A subsequent healthy worker start clears the in-memory last_warning.
        class _HealthyProcess(_FakeProcess):
            def start(self):
                self._queue.put({"success": True, "error": None, "skipped": None, "pending_wecom_reports": []})

        class _HealthyContext(_FakeContext):
            def Process(self, target, args, name):
                return _HealthyProcess(target, args, name)

        service._run_lock.acquire()
        with patch("multiprocessing.get_context", return_value=_HealthyContext()):
            service._run_analysis_with_watchdog(lock_held=True, generation=0)

        next_status = service.status()
        self.assertIsNone(next_status["last_error"])
        self.assertIsNone(next_status["last_warning"])

    def test_console_handler_broken_pipe_never_leaks_telegram_token_to_stderr(self) -> None:
        import io
        from queue import Queue
        import urllib3

        from src.notification_sender.telegram_sender import TelegramSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
        )

        class _BrokenStdout:
            def writable(self) -> bool:
                return True

            def write(self, _data: str) -> int:
                raise BrokenPipeError("broken stdout pipe")

            def flush(self) -> None:
                return None

        token = "987654321:AAFakeTelegramBrokenPipeSecret_999"
        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        stderr_buf = io.StringIO()
        result_queue: Queue = Queue()

        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(log_dir=tmp_dir, log_level="INFO", debug=False)
                with patch.object(sys, "stdout", _BrokenStdout()), patch.object(sys, "stderr", stderr_buf):
                    ok = _initialize_child_worker_logging(cfg, "broken_pipe_test", result_queue=result_queue)
                    self.assertTrue(ok)
                    sender = TelegramSender(
                        SimpleNamespace(
                            telegram_bot_token=token,
                            telegram_chat_id="123456",
                            telegram_message_thread_id=None,
                        )
                    )

                    def _fail_urlopen(pool, method, url, *args, **kwargs):
                        raise urllib3.exceptions.MaxRetryError(
                            pool,
                            url,
                            reason=urllib3.exceptions.NewConnectionError(pool, "connection refused"),
                        )

                    with patch("urllib3.connectionpool.HTTPConnectionPool.urlopen", new=_fail_urlopen):
                        sent = sender._send_telegram_photo(b"\x89PNG\r\n\x1a\nfake")
                    self.assertFalse(sent)

                stderr_text = stderr_buf.getvalue()
                self.assertNotIn(token, stderr_text)
                self.assertNotIn("Arguments:", stderr_text)
                self.assertTrue(result_queue.empty())

                log_files = list(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_broken_pipe_test*.log"))
                self.assertGreaterEqual(len(log_files), 2)
                for log_file in log_files:
                    content = log_file.read_text(encoding="utf-8")
                    self.assertNotIn(token, content)
                    self.assertIn("Telegram image send exception: ConnectionError", content)
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_worker_logging_redacts_feishu_discord_slack_and_serverchan_credentials(self) -> None:
        import io
        import urllib3

        from src.notification_sender.discord_sender import DiscordSender
        from src.notification_sender.feishu_sender import FeishuSender
        from src.notification_sender.slack_sender import SlackSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
            _sanitize_worker_text,
        )

        feishu_secret = "feishu-hook-secret-uuid-9876543210"
        discord_id = "123456789012345678"
        discord_token = "DiscordWebhookSecretToken_AbCdEf123456"
        slack_team = "T00AA11BB"
        slack_bot = "B22CC33DD"
        slack_secret = "SlackIncomingWebhookSecret_XyZ789"
        serverchan_key = "sctp12345tSecretSendKey999"

        # Verify structural sanitizer preserves normal repository paths.
        self.assertEqual(_sanitize_worker_text("/app/bot/dispatcher.py:12"), "/app/bot/dispatcher.py:12")
        self.assertEqual(
            _sanitize_worker_text("/app/src/services/screening/ranker.py:9"),
            "/app/src/services/screening/ranker.py:9",
        )
        sc_redacted = _sanitize_worker_text(
            f"HTTPSConnectionPool(host='12345.push.ft07.com', port=443): "
            f"Max retries exceeded with url: /send/{serverchan_key}.send"
        )
        self.assertNotIn(serverchan_key, sc_redacted)
        self.assertIn("/send/***.send", sc_redacted)

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()

        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(log_dir=tmp_dir, log_level="INFO", debug=False)
                with patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "webhook_redact_test")
                    self.assertTrue(ok)

                    feishu_sender = FeishuSender(
                        SimpleNamespace(
                            feishu_webhook_url=f"https://open.feishu.cn/open-apis/bot/v2/hook/{feishu_secret}",
                            feishu_app_id=None,
                            feishu_app_secret=None,
                            feishu_folder_token=None,
                            feishu_max_bytes=20000,
                            webhook_verify_ssl=True,
                        )
                    )
                    discord_sender = DiscordSender(
                        SimpleNamespace(
                            discord_bot_token=None,
                            discord_main_channel_id=None,
                            discord_webhook_url=f"https://discord.com/api/webhooks/{discord_id}/{discord_token}",
                            discord_max_words=2000,
                            discord_bot_status=None,
                            webhook_verify_ssl=True,
                        )
                    )
                    slack_sender = SlackSender(
                        SimpleNamespace(
                            slack_bot_token=None,
                            slack_channel_id=None,
                            slack_webhook_url=(
                                f"https://hooks.slack.com/services/{slack_team}/{slack_bot}/{slack_secret}"
                            ),
                            webhook_verify_ssl=True,
                        )
                    )

                    def _fail_urlopen(pool, method, url, *args, **kwargs):
                        raise urllib3.exceptions.MaxRetryError(
                            pool,
                            url,
                            reason=urllib3.exceptions.NewConnectionError(pool, "dns failed"),
                        )

                    with patch("urllib3.connectionpool.HTTPConnectionPool.urlopen", new=_fail_urlopen), patch(
                        "src.notification_sender.discord_sender.time.sleep"
                    ):
                        self.assertFalse(
                            feishu_sender._post_webhook_payload(
                                {"msg_type": "text", "content": {"text": "hi"}},
                                None,
                            )
                        )
                        self.assertFalse(discord_sender._send_discord_webhook("hi"))
                        self.assertFalse(slack_sender._send_slack_webhook("hi"))

                outputs = [console_buf.getvalue()]
                log_files = list(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_webhook_redact_test*.log"))
                self.assertGreaterEqual(len(log_files), 2)
                for log_file in log_files:
                    outputs.append(log_file.read_text(encoding="utf-8"))

                for text in outputs:
                    for secret in (feishu_secret, discord_id, discord_token, slack_team, slack_bot, slack_secret):
                        self.assertNotIn(secret, text)
                    self.assertIn("Feishu Webhook network request exception: ConnectionError", text)
                    self.assertIn("Discord Webhook request failed after retries: ConnectionError", text)
                    self.assertIn("Slack Webhook send error: ConnectionError", text)
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_worker_logging_redacts_bark_and_custom_webhook_path_credentials(self) -> None:
        import io
        import socket
        from urllib.parse import quote

        from src.notification_sender.custom_webhook_sender import CustomWebhookSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
            _sanitize_worker_text,
        )

        bark_key = "BarkDeviceSecretKey_987654321"
        short_bark_key = "ShortBark99"
        query_bark_key = "QueryBarkSecret_777"
        utf8_self_key = "密钥SelfKey_AbCd123"
        encoded_utf8_self_key = quote(utf8_self_key, safe="")
        encoded_unreserved_raw = "Norm%41%62%63Key999"
        encoded_unreserved_norm = "NormAbcKey999"
        encoded_mixed_raw = "Norm%41%62%63%2FKey888"
        encoded_mixed_norm = "NormAbc%2FKey888"
        encoded_mixed_decoded = "NormAbc/Key888"
        self_hosted_key = "SelfHostedBarkKey_AbCdEf123"
        userinfo_pass = "BasicPass_999"
        bearer_secret = "CustomBearerSecret_XyZ456"

        # Verify direct sanitizer masks Bark pool/URL/query/userinfo errors even outside CustomWebhookSender.
        bark_err = (
            "HTTPSConnectionPool(host='api.day.app', port=443): "
            f"Max retries exceeded with url: /{bark_key} (Caused by NewConnectionError)"
        )
        self.assertNotIn(bark_key, _sanitize_worker_text(bark_err))
        self.assertIn("url: /***", _sanitize_worker_text(bark_err))
        self.assertNotIn(
            short_bark_key,
            _sanitize_worker_text(f"POST https://api.day.app:443/{short_bark_key}?group=stock failed"),
        )
        self.assertNotIn(
            query_bark_key,
            _sanitize_worker_text(f"GET https://api.day.app/push?device_key={query_bark_key} failed"),
        )
        self.assertNotIn(
            userinfo_pass,
            _sanitize_worker_text(f"POST https://user:{userinfo_pass}@bark.private.example/push failed"),
        )

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()

        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(log_dir=tmp_dir, log_level="INFO", debug=False)
                with patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "bark_redact_test")
                    self.assertTrue(ok)

                    sender = CustomWebhookSender(
                        SimpleNamespace(
                            custom_webhook_urls=[
                                f"https://api.day.app/{bark_key}",
                                f"https://api.day.app:443/{short_bark_key}?group=stock",
                                f"https://api.day.app/push?device_key={query_bark_key}",
                                f"https://bark.private.example/{utf8_self_key}/push",
                                f"https://user:{userinfo_pass}@bark.private.example/{self_hosted_key}/push",
                                f"https://bark.private.example/{encoded_unreserved_raw}/push",
                                f"https://bark.private.example/{encoded_mixed_raw}/push",
                            ],
                            custom_webhook_bearer_token=bearer_secret,
                            custom_webhook_body_template=None,
                            webhook_verify_ssl=True,
                        )
                    )

                    # Inject real socket DNS failure at urllib3's connection layer so requests +
                    # urllib3 construct genuine PreparedRequest / MaxRetryError / NewConnectionError text.
                    with patch(
                        "urllib3.util.connection.create_connection",
                        side_effect=socket.gaierror(-2, "Name or service not known"),
                    ):
                        self.assertFalse(sender.send_to_custom("Daily report"))

                    # Also verify HTTP error response bodies echoing a short (<16 char) Bark key
                    # are redacted before hitting the worker debug log file.
                    http_400 = SimpleNamespace(
                        status_code=400,
                        text=f'{{"code":400,"message":"invalid url https://api.day.app/{short_bark_key} ({short_bark_key})"}}',
                    )
                    with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=http_400):
                        short_sender = CustomWebhookSender(
                            SimpleNamespace(
                                custom_webhook_urls=[f"https://api.day.app/{short_bark_key}"],
                                custom_webhook_bearer_token=None,
                                custom_webhook_body_template=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(short_sender.send_to_custom("Daily report"))

                for handler in list(root.handlers):
                    handler.flush()

                log_files = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_bark_redact_test*.log"))
                regular_logs = [p for p in log_files if "_debug_" not in p.name]
                debug_logs = [p for p in log_files if "_debug_" in p.name]
                self.assertEqual(len(regular_logs), 1)
                self.assertEqual(len(debug_logs), 1)

                outputs = [
                    ("console", console_buf.getvalue()),
                    ("regular_log", regular_logs[0].read_text(encoding="utf-8")),
                    ("debug_log", debug_logs[0].read_text(encoding="utf-8")),
                ]

                all_secrets = (
                    bark_key,
                    short_bark_key,
                    query_bark_key,
                    utf8_self_key,
                    encoded_utf8_self_key,
                    encoded_unreserved_raw,
                    encoded_unreserved_norm,
                    encoded_mixed_raw,
                    encoded_mixed_norm,
                    encoded_mixed_decoded,
                    self_hosted_key,
                    userinfo_pass,
                    bearer_secret,
                )
                for label, text in outputs:
                    for secret in all_secrets:
                        self.assertNotIn(secret, text, msg=f"{label} leaked {secret}")
                    for idx in range(1, 8):
                        self.assertIn(f"Custom Webhook {idx} send exception", text, msg=label)
                self.assertIn("Response body:", outputs[2][1])
                self.assertIn("[REDACTED]", outputs[2][1])
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_unwritable_log_dir_debug_level_suppresses_urllib3_and_redacts_bark_200(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import io
        import urllib3

        from src.notification_sender.custom_webhook_sender import CustomWebhookSender
        from src.services.runtime_scheduler import (
            _initialize_child_worker_logging,
            _sanitize_worker_text,
        )

        day_key = "CANARYday"
        self_key = "CANARYself"
        root = logging.getLogger()
        urllib3_logger = logging.getLogger("urllib3")
        saved_handlers = list(root.handlers)
        saved_level = root.level
        saved_urllib3_level = urllib3_logger.level
        console_buf = io.StringIO()

        class _OkHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format: str, *args: object) -> None:
                return None

        server = HTTPServer(("127.0.0.1", 0), _OkHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        local_bark_url = f"http://127.0.0.1:{server.server_port}/{self_key}"

        try:
            urllib3_logger.setLevel(logging.NOTSET)
            requests_logger = logging.getLogger("requests")
            saved_requests_level = requests_logger.level
            requests_logger.setLevel(logging.NOTSET)
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Point log_dir at an existing file so setup_logging raises OSError on mkdir.
                blocked_path = Path(tmp_dir) / "not_a_dir"
                blocked_path.write_text("x", encoding="utf-8")
                cfg = SimpleNamespace(
                    log_dir=str(blocked_path),
                    log_level="DEBUG",
                    debug=True,
                    custom_webhook_urls=[
                        local_bark_url,
                        f"http://api.day.app/{day_key}",
                    ],
                )
                no_proxy_env = {
                    "HTTP_PROXY": "",
                    "HTTPS_PROXY": "",
                    "ALL_PROXY": "",
                    "http_proxy": "",
                    "https_proxy": "",
                    "all_proxy": "",
                    "NO_PROXY": "*",
                    "no_proxy": "*",
                }
                with patch.dict(os.environ, no_proxy_env), patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "unwritable_debug_test")
                    self.assertFalse(ok)
                    self.assertEqual(urllib3_logger.level, logging.WARNING)
                    self.assertEqual(requests_logger.level, logging.WARNING)

                    # 1. Real localhost HTTP 200 through real requests + real urllib3.connectionpool.
                    local_sender = CustomWebhookSender(
                        SimpleNamespace(
                            custom_webhook_urls=[local_bark_url],
                            custom_webhook_bearer_token=None,
                            custom_webhook_body_template=None,
                            webhook_verify_ssl=True,
                        )
                    )
                    self.assertTrue(local_sender.send_to_custom("Daily report"))

                    # 2. Official api.day.app HTTP 200 routed over real urllib3 to our local server
                    #    so real urllib3.connectionpool._make_request executes its DEBUG log path.
                    day_sender = CustomWebhookSender(
                        SimpleNamespace(
                            custom_webhook_urls=[f"http://api.day.app/{day_key}"],
                            custom_webhook_bearer_token=None,
                            custom_webhook_body_template=None,
                            webhook_verify_ssl=True,
                        )
                    )
                    real_create_connection = urllib3.util.connection.create_connection

                    def _route_api_day_to_local(address, *args, **kwargs):
                        host, _port = address
                        if host == "api.day.app":
                            return real_create_connection(("127.0.0.1", server.server_port), *args, **kwargs)
                        return real_create_connection(address, *args, **kwargs)

                    with patch("urllib3.util.connection.create_connection", side_effect=_route_api_day_to_local):
                        self.assertTrue(day_sender.send_to_custom("Daily report"))

                console_out = console_buf.getvalue()
                self.assertNotIn(day_key, console_out)
                self.assertNotIn(self_key, console_out)

                # Even if a caller directly passes a urllib3 DEBUG HTTP line to _sanitize_worker_text,
                # api.day.app's path token is still redacted.
                debug_line = f'http://api.day.app:80 "POST /{day_key} HTTP/1.1" 200 2'
                self.assertNotIn(day_key, _sanitize_worker_text(debug_line))
                self.assertIn('"POST /*** HTTP/1.1"', _sanitize_worker_text(debug_line))
        finally:
            server.shutdown()
            server.server_close()
            urllib3_logger.setLevel(saved_urllib3_level)
            logging.getLogger("requests").setLevel(saved_requests_level)
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_worker_logging_redacts_semicolon_params_short_bark_keys_query_echoes_and_dingtalk_errmsg(self) -> None:
        import io
        import socket

        from src.notification_sender.custom_webhook_sender import CustomWebhookSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
        )

        semi_canary = "CANARYdevice999"
        short_bark_canary = "Ab12Z"
        query_key_canary = "CANARYq"
        auth_query_canary = "CANARYauth"
        ding_canary = "CANARYding"

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()

        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(log_dir=tmp_dir, log_level="INFO", debug=False)
                with patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "edge_redact_test")
                    self.assertTrue(ok)

                    # 1. Semicolon URL params via real urllib3 DNS error.
                    semi_sender = CustomWebhookSender(
                        SimpleNamespace(
                            custom_webhook_urls=[f"https://example.org/push;key={semi_canary}"],
                            custom_webhook_bearer_token=None,
                            custom_webhook_body_template=None,
                            webhook_verify_ssl=True,
                        )
                    )
                    with patch(
                        "urllib3.util.connection.create_connection",
                        side_effect=socket.gaierror(-2, "Name or service not known"),
                    ):
                        self.assertFalse(semi_sender.send_to_custom("Daily report"))

                    # 2. <6-char Bark key, standalone ?device_key=, and ?auth= echoed in HTTP 400 body.
                    echo_cases = [
                        (f"https://api.day.app/{short_bark_canary}", f'{{"message":"invalid {short_bark_canary}"}}'),
                        (f"https://api.day.app/push?device_key={query_key_canary}", f'{{"message":"invalid {query_key_canary}"}}'),
                        (f"https://hooks.example.org/notify?auth={auth_query_canary}", f'{{"message":"invalid {auth_query_canary}"}}'),
                    ]
                    for target_url, body in echo_cases:
                        resp = SimpleNamespace(status_code=400, text=body)
                        with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=resp):
                            echo_sender = CustomWebhookSender(
                                SimpleNamespace(
                                    custom_webhook_urls=[target_url],
                                    custom_webhook_bearer_token=None,
                                    custom_webhook_body_template=None,
                                    webhook_verify_ssl=True,
                                )
                            )
                            self.assertFalse(echo_sender.send_to_custom("Daily report"))

                    # 3. DingTalk HTTP 200 API error echoing ?access_token= in errmsg.
                    ding_resp = MagicMock(status_code=200)
                    ding_resp.json.return_value = {"errcode": 400, "errmsg": f"invalid {ding_canary}"}
                    with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=ding_resp):
                        ding_sender = CustomWebhookSender(
                            SimpleNamespace(
                                custom_webhook_urls=[
                                    f"https://oapi.dingtalk.com/robot/send?access_token={ding_canary}"
                                ],
                                custom_webhook_bearer_token=None,
                                custom_webhook_body_template=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(ding_sender.send_to_custom("Daily report"))

                for handler in list(root.handlers):
                    handler.flush()

                log_files = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_edge_redact_test*.log"))
                regular_logs = [p for p in log_files if "_debug_" not in p.name]
                debug_logs = [p for p in log_files if "_debug_" in p.name]
                self.assertEqual(len(regular_logs), 1)
                self.assertEqual(len(debug_logs), 1)

                outputs = [
                    ("console", console_buf.getvalue()),
                    ("regular_log", regular_logs[0].read_text(encoding="utf-8")),
                    ("debug_log", debug_logs[0].read_text(encoding="utf-8")),
                ]
                for label, text in outputs:
                    for secret in (semi_canary, short_bark_canary, query_key_canary, auth_query_canary, ding_canary):
                        self.assertNotIn(secret, text, msg=f"{label} leaked {secret}")
                    self.assertIn("Custom Webhook 1 send exception", text, msg=label)
                    self.assertIn("Custom Webhook DingTalk API error", text, msg=label)
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_worker_logging_redacts_gotify_ntfy_and_pushplus_echoed_credentials(self) -> None:
        import io

        from src.notification_sender.gotify_sender import GotifySender
        from src.notification_sender.ntfy_sender import NtfySender
        from src.notification_sender.pushplus_sender import PushplusSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
        )

        gotify_canary = "CANARYgotify"
        gotify_bare = "CANARYgotifyBare"
        ntfy_canary = "CANARYntfy"
        ntfy_bare = "CANARYntfyBare"
        pushplus_canary = "CANARYpush"
        pushplus_bare = "CANARYpushBare"

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()

        try:
            with _worker_log_directory() as tmp_dir:
                # Seed only the "bare" secrets in config so the labeled canaries prove structural
                # redaction works even without config seeding, while bare secrets prove config-seeded redaction.
                cfg = SimpleNamespace(
                    log_dir=tmp_dir,
                    log_level="INFO",
                    debug=False,
                    gotify_token=gotify_bare,
                    ntfy_token=ntfy_bare,
                    pushplus_token=pushplus_bare,
                )
                with patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "other_senders_redact_test")
                    self.assertTrue(ok)

                    gotify_sender = GotifySender(
                        SimpleNamespace(
                            gotify_url="https://gotify.example",
                            gotify_token=gotify_canary,
                            webhook_verify_ssl=True,
                        )
                    )
                    gotify_resp = SimpleNamespace(
                        status_code=401,
                        text=f"unauthorized X-Gotify-Key: {gotify_canary} ({gotify_bare})",
                    )
                    with patch("src.notification_sender.gotify_sender.requests.post", return_value=gotify_resp):
                        self.assertFalse(gotify_sender.send_to_gotify("Daily report"))

                    ntfy_sender = NtfySender(
                        SimpleNamespace(
                            ntfy_url="https://ntfy.example/topic1",
                            ntfy_token=ntfy_canary,
                            webhook_verify_ssl=True,
                        )
                    )
                    ntfy_resp = SimpleNamespace(
                        status_code=403,
                        text=f'{{"token":"{ntfy_canary}","detail":"rejected {ntfy_bare}"}}',
                    )
                    with patch("src.notification_sender.ntfy_sender.requests.post", return_value=ntfy_resp):
                        self.assertFalse(ntfy_sender.send_to_ntfy("Daily report"))

                    pushplus_sender = PushplusSender(
                        SimpleNamespace(
                            pushplus_token=pushplus_canary,
                            pushplus_topic=None,
                            webhook_verify_ssl=True,
                        )
                    )
                    pushplus_resp = MagicMock(status_code=200)
                    pushplus_resp.json.return_value = {
                        "code": 999,
                        "msg": f"invalid token: {pushplus_canary} ({pushplus_bare})",
                    }
                    with patch("src.notification_sender.pushplus_sender.requests.post", return_value=pushplus_resp):
                        self.assertFalse(pushplus_sender.send_to_pushplus("Daily report"))

                for handler in list(root.handlers):
                    handler.flush()

                log_files = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_other_senders_redact_test*.log"))
                regular_logs = [p for p in log_files if "_debug_" not in p.name]
                debug_logs = [p for p in log_files if "_debug_" in p.name]
                self.assertEqual(len(regular_logs), 1)
                self.assertEqual(len(debug_logs), 1)

                outputs = [
                    ("console", console_buf.getvalue()),
                    ("regular_log", regular_logs[0].read_text(encoding="utf-8")),
                    ("debug_log", debug_logs[0].read_text(encoding="utf-8")),
                ]
                for label, text in outputs:
                    for secret in (
                        gotify_canary,
                        gotify_bare,
                        ntfy_canary,
                        ntfy_bare,
                        pushplus_canary,
                        pushplus_bare,
                    ):
                        self.assertNotIn(secret, text, msg=f"{label} leaked {secret}")
                self.assertIn("Gotify response body:", outputs[2][1])
                self.assertIn("ntfy response body:", outputs[2][1])
                self.assertIn("PushPlus returned error:", outputs[1][1])
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_worker_logging_redacts_camelcase_plus_short_self_hosted_dedicated_webhooks_and_preserves_normal_logs(self) -> None:
        import io
        import json

        from src.notification_sender.custom_webhook_sender import CustomWebhookSender
        from src.notification_sender.discord_sender import DiscordSender
        from src.notification_sender.ntfy_sender import NtfySender
        from src.notification_sender.pushplus_sender import PushplusSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
            _sanitize_worker_text,
        )

        # 1. camelCase credential masking must remain intact across both sanitizers.
        camel_payload = '{"accessToken":"CANARYaccess","clientSecret":"CANARYclient"} refreshToken=CANARYabc'
        for redacted in (
            CustomWebhookSender._sanitize_error_text(camel_payload),
            _sanitize_worker_text(camel_payload),
        ):
            for secret in ("CANARYaccess", "CANARYclient", "CANARYabc"):
                self.assertNotIn(secret, redacted)

        # Direct standalone checks for JSON-escaped \n short tokens and Azure ?code= query secrets.
        bark_direct = CustomWebhookSender._sanitize_error_text_for_url(
            "https://bark.private.example/Ab7c91",
            '{"message":"invalid\\nAb7c91"}',
        )
        self.assertNotIn("Ab7c91", bark_direct)
        self.assertIn("invalid\\n[REDACTED]", bark_direct)
        auth_direct = CustomWebhookSender._sanitize_error_text_for_url(
            "https://hooks.example.org/notify?auth=st&group=analysis",
            '{"message":"invalid\\nst","stage":"history","group":"analysis"}',
        )
        self.assertNotIn("\\nst\"", auth_direct)
        self.assertIn("invalid\\n[REDACTED]", auth_direct)
        self.assertIn('"stage":"history"', auth_direct)
        self.assertIn('"group":"analysis"', auth_direct)
        azure_direct = CustomWebhookSender._sanitize_error_text_for_url(
            "https://func.example.org/api/notify?code=CANARYfunc123&group=analysis",
            '{"error":"bad CANARYfunc123","group":"analysis"}',
        )
        self.assertNotIn("CANARYfunc123", azure_direct)
        self.assertIn('"group":"analysis"', azure_direct)

        plus_ding = "CANARY+ding"
        short_self_bark = "Ac78X"
        escaped_self_bark = "Ab7c91"
        azure_func_code = "CANARYfunc123"
        opaque_query_secret = "Opaque99Tok"
        discord_token = "CANARYdiscord_xyz_123456"
        short_pushplus = "xyZ"
        escaped_ntfy = 'ntfy"esc\\tok'
        escaped_ntfy_json = json.dumps(escaped_ntfy)[1:-1]

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()

        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(
                    log_dir=tmp_dir,
                    log_level="INFO",
                    debug=False,
                    discord_webhook_url=f"https://discord.com/api/webhooks/123456789012345678/{discord_token}",
                    pushplus_token=short_pushplus,
                    ntfy_token=escaped_ntfy,
                    custom_webhook_urls=[
                        "https://hooks.example.org/notify?auth=st&group=analysis",
                        f"https://bark.private.example/{short_self_bark}",
                        f"https://bark.private.example/{escaped_self_bark}",
                        f"https://oapi.dingtalk.com/robot/send?access_token={plus_ding}",
                        f"https://func.example.org/api/notify?code={azure_func_code}&x={opaque_query_secret}&group=analysis",
                    ],
                )
                with patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "round2_redact_test")
                    self.assertTrue(ok)

                    # Emit normal troubleshooting logs: ?auth=st and ?group=analysis must NOT corrupt them.
                    logging.getLogger("src.core.pipeline").info("[600519] stage=history event=start")
                    logging.getLogger("src.services.runtime_scheduler").info(
                        "Custom Webhook stock_analysis_worker analysis ok"
                    )

                    # 2. DingTalk HTTP 200 echoing literal '+' token.
                    ding_resp = MagicMock(status_code=200)
                    ding_resp.json.return_value = {"errcode": 400, "errmsg": f"invalid {plus_ding}"}
                    with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=ding_resp):
                        ding_sender = CustomWebhookSender(
                            SimpleNamespace(
                                custom_webhook_urls=[f"https://oapi.dingtalk.com/robot/send?access_token={plus_ding}"],
                                custom_webhook_bearer_token=None,
                                custom_webhook_body_template=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(ding_sender.send_to_custom("Daily report"))

                    # 3. 5-char self-hosted Bark key and JSON-escaped \n short key in HTTP 400 debug body.
                    bark_resp = SimpleNamespace(
                        status_code=400,
                        text=f'{{"message":"invalid {short_self_bark}\\n{escaped_self_bark}"}}',
                    )
                    with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=bark_resp):
                        bark_sender = CustomWebhookSender(
                            SimpleNamespace(
                                custom_webhook_urls=[
                                    f"https://bark.private.example/{short_self_bark}",
                                    f"https://bark.private.example/{escaped_self_bark}",
                                ],
                                custom_webhook_bearer_token=None,
                                custom_webhook_body_template=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(bark_sender.send_to_custom("Daily report"))

                    # 4. Short ?auth=st echoed after JSON-escaped \n must redact without corrupting 'stage'/'Custom'.
                    auth_resp = SimpleNamespace(status_code=401, text='{"message":"invalid\\nst"}')
                    with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=auth_resp):
                        auth_sender = CustomWebhookSender(
                            SimpleNamespace(
                                custom_webhook_urls=["https://hooks.example.org/notify?auth=st&group=analysis"],
                                custom_webhook_bearer_token=None,
                                custom_webhook_body_template=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(auth_sender.send_to_custom("Daily report"))

                    # 4b. Azure Functions ?code=... and opaque query secrets redact while group=analysis stays intact.
                    azure_resp = SimpleNamespace(
                        status_code=403,
                        text=f'{{"error":"bad {azure_func_code} {opaque_query_secret}","group":"analysis"}}',
                    )
                    with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=azure_resp):
                        azure_sender = CustomWebhookSender(
                            SimpleNamespace(
                                custom_webhook_urls=[
                                    f"https://func.example.org/api/notify?code={azure_func_code}&x={opaque_query_secret}&group=analysis",
                                ],
                                custom_webhook_bearer_token=None,
                                custom_webhook_body_template=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(azure_sender.send_to_custom("Daily report"))

                    # 5. Dedicated DiscordSender HTTP 401 echoing webhook token.
                    discord_resp = SimpleNamespace(
                        status_code=401,
                        text=f'{{"message":"invalid {discord_token}"}}',
                        headers={},
                    )
                    with patch("src.notification_sender.discord_sender.requests.post", return_value=discord_resp):
                        discord_sender = DiscordSender(
                            SimpleNamespace(
                                discord_bot_token=None,
                                discord_main_channel_id=None,
                                discord_webhook_url=cfg.discord_webhook_url,
                                discord_max_words=2000,
                                discord_bot_status=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(discord_sender._send_discord_webhook("hi"))

                    # 6. 3-char PushPlus token echoed without 'token:' label.
                    pp_resp = MagicMock(status_code=200)
                    pp_resp.json.return_value = {"code": 999, "msg": f"rejected {short_pushplus}"}
                    with patch("src.notification_sender.pushplus_sender.requests.post", return_value=pp_resp):
                        pp_sender = PushplusSender(
                            SimpleNamespace(
                                pushplus_token=short_pushplus,
                                pushplus_topic=None,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(pp_sender.send_to_pushplus("hi"))

                    # 7. JSON-escaped ntfy token echoed in detail field.
                    ntfy_resp = SimpleNamespace(
                        status_code=403,
                        text=json.dumps({"detail": f"bad cred {escaped_ntfy}"}),
                    )
                    with patch("src.notification_sender.ntfy_sender.requests.post", return_value=ntfy_resp):
                        ntfy_sender = NtfySender(
                            SimpleNamespace(
                                ntfy_url="https://ntfy.example/topic1",
                                ntfy_token=escaped_ntfy,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(ntfy_sender.send_to_ntfy("hi"))

                for handler in list(root.handlers):
                    handler.flush()

                log_files = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_round2_redact_test*.log"))
                regular_logs = [p for p in log_files if "_debug_" not in p.name]
                debug_logs = [p for p in log_files if "_debug_" in p.name]
                self.assertEqual(len(regular_logs), 1)
                self.assertEqual(len(debug_logs), 1)

                outputs = [
                    ("console", console_buf.getvalue()),
                    ("regular_log", regular_logs[0].read_text(encoding="utf-8")),
                    ("debug_log", debug_logs[0].read_text(encoding="utf-8")),
                ]
                for label, text in outputs:
                    for secret in (
                        plus_ding,
                        short_self_bark,
                        escaped_self_bark,
                        azure_func_code,
                        opaque_query_secret,
                        discord_token,
                        short_pushplus,
                        escaped_ntfy,
                        escaped_ntfy_json,
                    ):
                        self.assertNotIn(secret, text, msg=f"{label} leaked {secret}")
                    self.assertIn("[600519] stage=history event=start", text, msg=label)
                    self.assertIn("Custom Webhook stock_analysis_worker analysis ok", text, msg=label)
                self.assertNotIn('"invalid\\nst"', outputs[2][1])
                self.assertIn('invalid\\n[REDACTED]', outputs[2][1])
                self.assertIn('"group":"analysis"', outputs[2][1])
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_worker_masks_http_request_target_even_when_child_logger_enables_debug(self) -> None:
        from src.services.runtime_scheduler import _sanitize_worker_text

        for target in ("/azure-fn/NormAbc%2FKey888?code=secret", "https://gateway.invalid/private/token"):
            line = f'http://localhost:9000 "POST {target} HTTP/1.1" 403 91'
            self.assertEqual(_sanitize_worker_text(line), 'http://localhost:9000 "POST /*** HTTP/1.1" 403 91')

    def test_redirected_custom_webhook_secrets_never_leak_into_worker_logs(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import requests
        import socket
        import urllib3

        from src.notification_sender.custom_webhook_sender import CustomWebhookSender
        from src.notification_sender.feishu_sender import FeishuSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _extract_worker_secret_literals,
            _initialize_child_worker_logging,
            _sanitize_worker_text,
        )

        azure_dns_key = "AZURE_REDIR_KEY_98765"
        azure_letters_key = "AbCdEfGhIjKlMnOpQrStUvWx"
        redir_bark_key = "RedirBarkSecret777"
        azure_403_key = "AZURE_403_KEY_54321"
        azure_escaped_key_raw = "CANARYqXYZ%3D%3D"
        azure_escaped_path_raw = "NormAbc%2FKey888"
        azure_loop_key = "AZURE_LOOP_KEY_11111"
        dedicated_redir_secret = "CANARYbark123"
        socks_pwd = "CANARYpwd"
        ding_redir_tok = "DING_REDIR_SECRET_42"

        # 1. Strict stock-symbol allowlist for ?code=: redact all non-stock values, preserve stock/index codes.
        for bad_code in (
            azure_dns_key,
            azure_letters_key,
            "abc123",
            "abc-123",
            "Ab_23",
            "abcdef==",
            "Ab_Cdef-GHi",
            "longlowercasekey",
        ):
            redacted_code_url = _sanitize_worker_text(
                f"GET https://func.example.org/api/notify?code={bad_code} failed"
            )
            self.assertNotIn(bad_code, redacted_code_url, msg=f"leaked ?code={bad_code}")
            self.assertIn("?code=***", redacted_code_url)
        for stock_url in (
            "https://quote.example.org/api?code=600519",
            "https://quote.example.org/api?code=sh600519",
            "https://quote.example.org/api?code=AAPL",
            "https://quote.example.org/api?code=BRK.B",
            "https://quote.example.org/api?code=00700.HK",
            "https://quote.example.org/api?code=2330.TW",
            "https://quote.example.org/api?code=^GSPC",
            "https://quote.example.org/api?code=%5EGSPC",
        ):
            self.assertEqual(_sanitize_worker_text(stock_url), stock_url)

        # 2. urllib3 WARNING (url=...) and socks5:// userinfo must be redacted in worker text & custom sanitizer.
        urllib3_warn = (
            f"Failed to parse headers (url=http://gateway.invalid:80/{dedicated_redir_secret}/push?code=abc123): "
            "[StartBoundaryNotFoundDefect()]"
        )
        redacted_warn = _sanitize_worker_text(urllib3_warn)
        self.assertNotIn(dedicated_redir_secret, redacted_warn)
        self.assertNotIn("abc123", redacted_warn)
        self.assertIn("url=http://gateway.invalid:80/[REDACTED]", redacted_warn)
        semi_warn = _sanitize_worker_text(
            f"Failed to parse headers (url=http://gateway.invalid:80/push;key={dedicated_redir_secret})"
        )
        self.assertNotIn(dedicated_redir_secret, semi_warn)
        self.assertIn("url=http://gateway.invalid:80/[REDACTED])", semi_warn)

        socks_err = requests.exceptions.ProxyError(
            OSError(5, f"proxy connect socks5://user:{socks_pwd}@proxy.invalid:1080")
        )
        dummy_sender = CustomWebhookSender(
            SimpleNamespace(
                custom_webhook_urls=[],
                custom_webhook_bearer_token=None,
                custom_webhook_body_template=None,
                webhook_verify_ssl=True,
            )
        )
        sanitized_proxy_exc = dummy_sender._sanitize_exception_for_log("https://gateway.example/notify", socks_err)
        self.assertNotIn(socks_pwd, sanitized_proxy_exc)
        self.assertEqual(sanitized_proxy_exc, "ProxyError (cause=OSError, errno=5)")
        self.assertNotIn(
            socks_pwd,
            CustomWebhookSender._sanitize_error_text(
                f'{{"error":"socks5h://user:abc;{socks_pwd}@proxy.invalid:1080"}}'
            ),
        )
        semi_multi_url = CustomWebhookSender._sanitize_error_text(
            f"https://gateway.invalid/push;https://api.day.app/{dedicated_redir_secret}"
        )
        self.assertNotIn(dedicated_redir_secret, semi_multi_url)
        self.assertIn("https://api.day.app/[REDACTED]", semi_multi_url)
        semi_multi_warn = _sanitize_worker_text(
            f"Failed to parse headers (url=http://gateway.invalid:80/push;https://api.day.app/{dedicated_redir_secret})"
        )
        self.assertNotIn(dedicated_redir_secret, semi_multi_warn)
        self.assertNotIn(
            socks_pwd,
            _sanitize_worker_text(f"proxy connect socks5://user:abc;{socks_pwd}@proxy.invalid:1080"),
        )

        # 3. Redirected DingTalk HTTP 200 API error (int errcode=42 and string errcode echoing secret).
        redir_ding_resp = MagicMock(status_code=200)
        redir_ding_resp.url = f"https://oapi.dingtalk.com/robot/send?access_token={ding_redir_tok}"
        redir_ding_resp.history = []
        redir_ding_resp.headers = {}
        redir_ding_resp.json.return_value = {"errcode": 42, "errmsg": f"invalid {ding_redir_tok}"}
        with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=redir_ding_resp):
            ding_gw_sender = CustomWebhookSender(
                SimpleNamespace(
                    custom_webhook_urls=["https://gateway.example/notify"],
                    custom_webhook_bearer_token=None,
                    custom_webhook_body_template=None,
                    webhook_verify_ssl=True,
                )
            )
            self.assertFalse(ding_gw_sender.send_to_custom("Daily report"))
        str_errcode_resp = MagicMock(status_code=200)
        str_errcode_resp.url = f"https://oapi.dingtalk.com/robot/send?access_token={ding_redir_tok}"
        str_errcode_resp.history = []
        str_errcode_resp.headers = {}
        str_errcode_resp.json.return_value = {"errcode": f"ERR_{ding_redir_tok}", "errmsg": "bad"}
        ding_info = CustomWebhookSender._inspect_dingtalk_response("https://gateway.example/notify", str_errcode_resp)
        self.assertIsNotNone(ding_info)
        self.assertNotIn(ding_redir_tok, ding_info["summary"])
        num_secret_tok = "1234567890123456"
        num_errcode_resp = MagicMock(status_code=200)
        num_errcode_resp.url = f"https://oapi.dingtalk.com/robot/send?access_token={num_secret_tok}"
        num_errcode_resp.history = []
        num_errcode_resp.headers = {}
        num_errcode_resp.json.return_value = {"errcode": num_secret_tok, "errmsg": "bad"}
        num_ding_info = CustomWebhookSender._inspect_dingtalk_response("https://gateway.example/notify", num_errcode_resp)
        self.assertIsNotNone(num_ding_info)
        self.assertNotIn(num_secret_tok, num_ding_info["summary"])

        # 4. Requests-normalized segments, dingtalk_webhook_url, and unpaired surrogates in malformed config URLs.
        norm_literals = _extract_worker_secret_literals(
            SimpleNamespace(
                dingtalk_webhook_url=f"https://oapi.dingtalk.com/robot/send?access_token={ding_redir_tok}",
                custom_webhook_urls=[
                    "https://bark.private.example/Norm%41%62%63Key999/push",
                    "https://bark.private.example/Norm%41%62%63%2FKey888/push",
                    "https://bark.private.example/bad\udcffsurrogate/push",
                ],
            )
        )
        self.assertIn("NormAbcKey999", norm_literals)
        self.assertIn("NormAbc%2FKey888", norm_literals)
        self.assertIn(ding_redir_tok, norm_literals)

        server_port_holder: list[int] = []

        class _RedirectGatewayHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                port = server_port_holder[0]
                if self.path == "/gateway-dns-fail":
                    self.send_response(307)
                    self.send_header(
                        "Location",
                        f"https://func.example.org/api/notify?code={azure_dns_key}",
                    )
                    self.end_headers()
                    return
                if self.path == "/gateway-bark-dns-fail":
                    self.send_response(307)
                    self.send_header(
                        "Location",
                        f"https://bark.private.example/{redir_bark_key}/push",
                    )
                    self.end_headers()
                    return
                if self.path == "/gateway-http-403":
                    self.send_response(307)
                    self.send_header(
                        "Location",
                        f"http://127.0.0.1:{port}/azure-fn/{azure_escaped_path_raw}?code={azure_403_key}&sig={azure_escaped_key_raw}",
                    )
                    self.end_headers()
                    return
                if self.path.startswith("/azure-fn"):
                    payload = (
                        f'{{"error":"invalid function key {azure_403_key} '
                        r'CANARYqXYZ\u003d\u003d NormAbc\/Key888"}'
                    ).encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/gateway-dedicated-redir":
                    self.send_response(307)
                    self.send_header(
                        "Location",
                        f"https://bark.private.example/{dedicated_redir_secret}/push?code=abc123",
                    )
                    self.end_headers()
                    return
                if self.path.startswith("/gateway-loop"):
                    self.send_response(307)
                    self.send_header(
                        "Location",
                        f"http://127.0.0.1:{port}/gateway-loop?code={azure_loop_key}",
                    )
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, _format: str, *_args: Any) -> None:
                return None

        server = HTTPServer(("127.0.0.1", 0), _RedirectGatewayHandler)
        server_port_holder.append(server.server_port)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        orig_create_connection = urllib3.util.connection.create_connection

        def _guarded_create_connection(address: tuple[str, int], *args: Any, **kwargs: Any):
            host = address[0]
            if host in ("127.0.0.1", "localhost"):
                return orig_create_connection(address, *args, **kwargs)
            raise socket.gaierror(-2, "Name or service not known")

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()
        proxy_env = {
            key: ""
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        }
        proxy_env["NO_PROXY"] = "127.0.0.1,localhost"
        proxy_env["no_proxy"] = "127.0.0.1,localhost"

        try:
            port = server.server_port
            gateway_urls = [
                f"http://127.0.0.1:{port}/gateway-dns-fail",
                f"http://127.0.0.1:{port}/gateway-bark-dns-fail",
                f"http://127.0.0.1:{port}/gateway-http-403",
                f"http://127.0.0.1:{port}/gateway-loop",
            ]
            with _worker_log_directory() as tmp_dir, patch.dict(os.environ, proxy_env, clear=False):
                # Note: configured gateway URLs hold ZERO secrets; every secret is injected only on HTTP 307 redirect.
                cfg = SimpleNamespace(
                    log_dir=tmp_dir,
                    log_level="INFO",
                    debug=False,
                    custom_webhook_urls=gateway_urls,
                )
                with patch.object(sys, "stdout", console_buf):
                    ok = _initialize_child_worker_logging(cfg, "redirect_redact_test")
                    self.assertTrue(ok)

                    sender = CustomWebhookSender(
                        SimpleNamespace(
                            custom_webhook_urls=gateway_urls,
                            custom_webhook_bearer_token=None,
                            custom_webhook_body_template=None,
                            webhook_verify_ssl=True,
                        )
                    )
                    with patch(
                        "urllib3.util.connection.create_connection",
                        side_effect=_guarded_create_connection,
                    ):
                        self.assertFalse(sender.send_to_custom("Daily report"))

                        # Also verify dedicated sender (FeishuSender) redirect + DNS failure redacts `with url:`.
                        feishu_redir_sender = FeishuSender(
                            SimpleNamespace(
                                feishu_webhook_url=f"http://127.0.0.1:{port}/gateway-dedicated-redir",
                                feishu_app_id=None,
                                feishu_app_secret=None,
                                feishu_folder_token=None,
                                feishu_max_bytes=20000,
                                webhook_verify_ssl=True,
                            )
                        )
                        self.assertFalse(feishu_redir_sender.send_to_feishu("Daily report"))

                    # Emit urllib3 WARNING-format log line through worker logging handlers.
                    logging.getLogger("urllib3.connectionpool").warning("%s", urllib3_warn)

                for handler in list(root.handlers):
                    handler.flush()

                log_files = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_redirect_redact_test*.log"))
                regular_logs = [p for p in log_files if "_debug_" not in p.name]
                debug_logs = [p for p in log_files if "_debug_" in p.name]
                self.assertEqual(len(regular_logs), 1)
                self.assertEqual(len(debug_logs), 1)

                outputs = [
                    ("console", console_buf.getvalue()),
                    ("regular_log", regular_logs[0].read_text(encoding="utf-8")),
                    ("debug_log", debug_logs[0].read_text(encoding="utf-8")),
                ]
                for label, text in outputs:
                    for leaked in (
                        azure_dns_key,
                        redir_bark_key,
                        azure_403_key,
                        "CANARYqXYZ",
                        "NormAbc",
                        azure_loop_key,
                        dedicated_redir_secret,
                        "abc123",
                        "/api/notify",
                        "/azure-fn",
                    ):
                        self.assertNotIn(leaked, text, msg=f"{label} leaked {leaked}")
                    self.assertIn("Custom Webhook 1 send exception: ConnectionError", text, msg=label)
                    self.assertIn("cause=gaierror", text, msg=label)
                    self.assertIn("Custom Webhook 2 send exception: ConnectionError", text, msg=label)
                    self.assertIn("Custom Webhook 3 send failed", text, msg=label)
                    self.assertIn("Custom Webhook 4 send exception: TooManyRedirects", text, msg=label)
                    self.assertIn("url=http://gateway.invalid:80/[REDACTED]", text, msg=label)
                self.assertIn("Response body:", outputs[2][1])
                self.assertIn("[REDACTED]", outputs[2][1])
        finally:
            server.shutdown()
            server.server_close()
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

    def test_dingtalk_protocol_detection_and_raw_errcode_classification_compatibility(self) -> None:
        import requests

        from src.notification_sender.custom_webhook_sender import CustomWebhookSender

        def _make_response(
            *,
            status_code: int,
            url: str,
            body: dict[str, Any],
            headers: dict[str, str] | None = None,
            history: list[requests.Response] | None = None,
        ) -> requests.Response:
            resp = requests.Response()
            resp.status_code = status_code
            resp.url = url
            resp._content = json.dumps(body).encode("utf-8")
            resp.headers["Content-Type"] = "application/json"
            for key, val in (headers or {}).items():
                resp.headers[key] = val
            if history:
                resp.history = history
            return resp

        # 1. OR-COR-d06ef9c4: errcode=0.0 succeeds in both send_to_custom and test_custom_webhooks.
        ding_url = "https://oapi.dingtalk.com/robot/send?access_token=CANARY_DT_TOKEN"
        ok_float_resp = _make_response(
            status_code=200,
            url=ding_url,
            body={"errcode": 0.0, "errmsg": "ok"},
        )
        with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=ok_float_resp):
            sender = CustomWebhookSender(
                SimpleNamespace(
                    custom_webhook_urls=[ding_url],
                    custom_webhook_bearer_token=None,
                    custom_webhook_body_template=None,
                    webhook_verify_ssl=True,
                )
            )
            self.assertTrue(sender.send_to_custom("Daily report"))
            attempts = sender.test_custom_webhooks("Daily report")
            self.assertEqual(len(attempts), 1)
            self.assertTrue(attempts[0]["success"])
            self.assertIsNone(attempts[0]["error_code"])

        # 2. OR-COR-d06ef9c4: errcode=400002.0 preserves allow_chunk_fallback=True and triggers chunked fallback.
        oversize_float_resp = _make_response(
            status_code=200,
            url=ding_url,
            body={"errcode": 400002.0, "errmsg": "payload limit"},
        )
        oversize_info = CustomWebhookSender._inspect_dingtalk_response(ding_url, oversize_float_resp)
        self.assertIsNotNone(oversize_info)
        self.assertTrue(oversize_info["allow_chunk_fallback"])
        self.assertFalse(oversize_info["rate_limited"])
        self.assertFalse(oversize_info["retryable"])

        chunk_ok_resp = _make_response(status_code=200, url=ding_url, body={"errcode": 0, "errmsg": "ok"})
        with patch(
            "src.notification_sender.custom_webhook_sender.requests.post",
            side_effect=[oversize_float_resp, chunk_ok_resp],
        ):
            templated_sender = CustomWebhookSender(
                SimpleNamespace(
                    custom_webhook_urls=[ding_url],
                    custom_webhook_bearer_token=None,
                    custom_webhook_body_template='{"msgtype":"text","text":{"content":${content_json}}}',
                    webhook_verify_ssl=True,
                )
            )
            self.assertTrue(templated_sender.send_to_custom("Short report"))

        # 3. OR-COR-d06ef9c4: numeric URL param (?device=88) colliding with rate-limit errcode=88 keeps
        # rate_limited=True and retryable=True while still redacting 88 from logs/summary.
        rate_limit_url = "https://oapi.dingtalk.com/robot/send?access_token=CANARY_DT_TOKEN&device=88"
        rate_limit_resp = _make_response(
            status_code=200,
            url=rate_limit_url,
            body={"errcode": 88, "errmsg": "busy"},
        )
        rl_info = CustomWebhookSender._inspect_dingtalk_response(rate_limit_url, rate_limit_resp)
        self.assertIsNotNone(rl_info)
        self.assertTrue(rl_info["rate_limited"])
        self.assertTrue(rl_info["retryable"])
        self.assertFalse(rl_info["allow_chunk_fallback"])
        self.assertNotIn("88", rl_info["summary"])
        self.assertEqual(rl_info["errcode"], "[REDACTED]")
        with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=rate_limit_resp):
            rl_sender = CustomWebhookSender(
                SimpleNamespace(
                    custom_webhook_urls=[rate_limit_url],
                    custom_webhook_bearer_token=None,
                    custom_webhook_body_template=None,
                    webhook_verify_ssl=True,
                )
            )
            attempts = rl_sender.test_custom_webhooks("Daily report")
            self.assertFalse(attempts[0]["success"])
            self.assertEqual(attempts[0]["error_code"], "api_error")
            self.assertTrue(attempts[0]["retryable"])
            self.assertNotIn("88", attempts[0]["message"])

        # 4. OR-COR-2eaf781b: generic 201 Created with unfollowed DingTalk Location header and non-zero
        # gateway errcode MUST succeed (NOT trigger DingTalk protocol error inspection).
        gateway_url = "https://gateway.example.org/notify"
        created_201_resp = _make_response(
            status_code=201,
            url=gateway_url,
            headers={"Location": "https://oapi.dingtalk.com/receipt/12345"},
            body={"errcode": 1, "errmsg": "queued"},
        )
        self.assertFalse(created_201_resp.is_redirect)
        self.assertIsNone(CustomWebhookSender._inspect_dingtalk_response(gateway_url, created_201_resp))
        with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=created_201_resp):
            gw_sender = CustomWebhookSender(
                SimpleNamespace(
                    custom_webhook_urls=[gateway_url],
                    custom_webhook_bearer_token=None,
                    custom_webhook_body_template=None,
                    webhook_verify_ssl=True,
                )
            )
            self.assertTrue(gw_sender.send_to_custom("Daily report"))
            attempts = gw_sender.test_custom_webhooks("Daily report")
            self.assertEqual(len(attempts), 1)
            self.assertTrue(attempts[0]["success"])
            self.assertEqual(attempts[0]["http_status"], 201)
            self.assertIsNone(attempts[0]["error_code"])

        # 5. Actual redirect whose final response URL IS DingTalk still fails closed and redacts all hops.
        hop_secret = "HOP_TOKEN_999"
        final_secret = "FINAL_DT_SECRET_888"
        hist_307 = _make_response(
            status_code=307,
            url=f"{gateway_url}?token={hop_secret}",
            headers={"Location": f"https://oapi.dingtalk.com/robot/send?access_token={final_secret}"},
            body={},
        )
        followed_dt_resp = _make_response(
            status_code=200,
            url=f"https://oapi.dingtalk.com/robot/send?access_token={final_secret}",
            history=[hist_307],
            body={"errcode": 42, "errmsg": f"denied {hop_secret} {final_secret}"},
        )
        followed_info = CustomWebhookSender._inspect_dingtalk_response(gateway_url, followed_dt_resp)
        self.assertIsNotNone(followed_info)
        self.assertEqual(followed_info["errcode"], 42)
        self.assertNotIn(hop_secret, followed_info["summary"])
        self.assertNotIn(final_secret, followed_info["summary"])

        # 6. CUSTOM_WEBHOOK_BEARER_TOKEN echoed in DingTalk errcode/errmsg is redacted in both
        # send_to_custom logs and test_custom_webhooks API responses.
        bearer_num_tok = "1234567890123456"
        bearer_echo_resp = _make_response(
            status_code=200,
            url=ding_url,
            body={"errcode": int(bearer_num_tok), "errmsg": f"rejected {bearer_num_tok}"},
        )
        with patch("src.notification_sender.custom_webhook_sender.requests.post", return_value=bearer_echo_resp):
            bearer_sender = CustomWebhookSender(
                SimpleNamespace(
                    custom_webhook_urls=[ding_url],
                    custom_webhook_bearer_token=bearer_num_tok,
                    custom_webhook_body_template=None,
                    webhook_verify_ssl=True,
                )
            )
            with self.assertLogs("src.notification_sender.custom_webhook_sender", level="ERROR") as log_ctx:
                self.assertFalse(bearer_sender.send_to_custom("Daily report"))
            joined_logs = "\n".join(log_ctx.output)
            self.assertNotIn(bearer_num_tok, joined_logs)
            self.assertIn("errcode=[REDACTED]", joined_logs)

            attempts = bearer_sender.test_custom_webhooks("Daily report")
            self.assertEqual(len(attempts), 1)
            self.assertFalse(attempts[0]["success"])
            self.assertEqual(attempts[0]["error_code"], "api_error")
            self.assertNotIn(bearer_num_tok, attempts[0]["message"])
            self.assertIn("errcode=[REDACTED]", attempts[0]["message"])


    def test_feishu_redirected_rejection_and_yfinance_crumb_are_redacted_in_worker_logs(self) -> None:
        import io

        import requests

        from src.notification_sender.feishu_sender import FeishuSender
        from src.services.runtime_scheduler import (
            SCHEDULED_WORKER_LOG_PREFIX,
            _initialize_child_worker_logging,
            _sanitize_worker_text,
        )

        configured_secret = "configuredfeishuhook0001"
        redirected_secret = "redirectedfeishuhook9999"
        crumb_value = "CRUMBvalue123XYZ"

        def _response(status_code, body, history_url):
            resp = requests.Response()
            resp.status_code = status_code
            resp.url = f"https://open.feishu.cn/open-apis/bot/v2/hook/{redirected_secret}"
            resp._content = json.dumps(body).encode("utf-8")
            hop = requests.Response()
            hop.status_code = 307
            hop.url = history_url
            hop.headers["Location"] = resp.url
            resp.history = [hop]
            return resp

        configured_url = f"https://gateway.example.org/open-apis/bot/v2/hook/{configured_secret}"
        responses = [
            _response(200, {"code": 19001, "msg": f"invalid /open-apis/bot/v2/hook/{redirected_secret}"}, configured_url),
            _response(200, {"code": 19001, "msg": f"bad {redirected_secret}"}, configured_url),
        ]
        non_json = _response(200, {}, configured_url)
        non_json._content = f"oops {redirected_secret}".encode("utf-8")
        responses.append(non_json)

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()
        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(log_dir=tmp_dir, log_level="INFO", debug=False)
                with patch.object(sys, "stdout", console_buf):
                    self.assertTrue(_initialize_child_worker_logging(cfg, "feishu_redirect_test"))
                    self.assertEqual(logging.getLogger("yfinance").level, logging.WARNING)
                    sender = FeishuSender(
                        SimpleNamespace(
                            feishu_webhook_url=configured_url,
                            feishu_app_id=None,
                            feishu_app_secret=None,
                            feishu_folder_token=None,
                            feishu_max_bytes=20000,
                            webhook_verify_ssl=True,
                        )
                    )
                    for resp in responses:
                        with patch("src.notification_sender.feishu_sender.requests.post", return_value=resp):
                            self.assertEqual(sender._post_webhook_payload_status({"msg_type": "text"}, 5), "ambiguous" if resp is non_json else "rejected")
                    logging.getLogger("yfinance").debug("Loaded crumb: %s", crumb_value)
                    logging.getLogger("src.core.pipeline").warning("session crumb=%s", crumb_value)
                for handler in list(root.handlers):
                    handler.flush()
                logs = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_feishu_redirect_test*.log"))
                texts = [console_buf.getvalue()] + [p.read_text(encoding="utf-8") for p in logs]
                for text in texts:
                    self.assertNotIn(redirected_secret, text)
                    self.assertNotIn(crumb_value, text)
                self.assertIn("Feishu Webhook returned error", texts[0])
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)

        for line in (f"Loaded crumb: {crumb_value}", f"crumb={crumb_value}", f'{{"crumb": "{crumb_value}"}}'):
            self.assertNotIn(crumb_value, _sanitize_worker_text(line))


    def test_dedicated_senders_redact_redirected_rejections_and_gateway_dingtalk_errors(self) -> None:
        import requests

        from src.notification_sender.dingtalk_sender import DingtalkSender
        from src.notification_sender.discord_sender import DiscordSender
        from src.notification_sender.feishu_sender import FeishuSender
        from src.notification_sender.slack_sender import SlackSender
        from src.notification_sender.wechat_sender import WechatSender
        from src.services.runtime_scheduler import _extract_worker_secret_literals, _sanitize_worker_text

        secret = "REDIRECTEDsecret8842xyz"
        gateway_secret = "CANARYdingAbcDE123456"

        def _redirected(status_code, body_text, final_url):
            resp = requests.Response()
            resp.status_code = status_code
            resp.url = final_url
            resp._content = body_text.encode("utf-8")
            hop = requests.Response()
            hop.status_code = 307
            hop.url = "https://gateway.example.org/start"
            hop.headers["Location"] = final_url
            resp.history = [hop]
            return resp

        def _logs(logger_name, func):
            with self.assertLogs(logger_name, level="DEBUG") as ctx:
                func()
            return "\n".join(ctx.output)

        # Feishu: HTTP 200 where code itself echoes the redirected secret.
        feishu_url = "https://gateway.example.org/start"
        feishu = FeishuSender(SimpleNamespace(
            feishu_webhook_url=feishu_url, feishu_app_id=None, feishu_app_secret=None,
            feishu_folder_token=None, feishu_max_bytes=20000, webhook_verify_ssl=True,
        ))
        feishu_resp = _redirected(
            200,
            json.dumps({"code": secret, "msg": f"invalid {secret}"}),
            f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret}",
        )
        with patch("src.notification_sender.feishu_sender.requests.post", return_value=feishu_resp):
            out = _logs(
                "src.notification_sender.feishu_sender",
                lambda: self.assertEqual(feishu._post_webhook_payload_status({"a": 1}, 5), "rejected"),
            )
        self.assertNotIn(secret, out)

        # Discord / Slack / WeChat / DingTalk rejection bodies echoing the redirected credential.
        discord = DiscordSender(SimpleNamespace(
            discord_bot_token=None, discord_main_channel_id=None,
            discord_webhook_url="https://gateway.example.org/start", discord_max_words=2000,
            discord_bot_status=None, webhook_verify_ssl=True,
        ))
        discord_resp = _redirected(401, f'{{"message":"bad {secret}"}}', f"https://discord.com/api/webhooks/1/{secret}")
        discord_resp.headers["Content-Type"] = "application/json"
        with patch("src.notification_sender.discord_sender.requests.post", return_value=discord_resp):
            out = _logs("src.notification_sender.discord_sender", lambda: discord._send_discord_webhook("hi"))
        self.assertNotIn(secret, out)

        slack = SlackSender(SimpleNamespace(
            slack_webhook_url="https://gateway.example.org/start", slack_bot_token=None,
            slack_channel_id=None, webhook_verify_ssl=True,
        ))
        slack_resp = _redirected(403, f"denied {secret}", f"https://hooks.slack.com/services/T1/B1/{secret}")
        with patch("src.notification_sender.slack_sender.requests.post", return_value=slack_resp):
            out = _logs("src.notification_sender.slack_sender", lambda: slack._send_slack_webhook("hi"))
        self.assertNotIn(secret, out)

        wechat = WechatSender(SimpleNamespace(
            wechat_webhook_url="https://gateway.example.org/start", wechat_msg_type="markdown",
            wechat_max_bytes=4000, webhook_verify_ssl=True,
        ))
        wechat_resp = _redirected(
            200,
            json.dumps({"errcode": 93000, "errmsg": f"invalid webhook url {secret}"}),
            f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={secret}",
        )
        with patch("src.notification_sender.wechat_sender.requests.post", return_value=wechat_resp):
            out = _logs("src.notification_sender.wechat_sender", lambda: wechat._send_wechat_message("hi"))
        self.assertNotIn(secret, out)

        # DingTalk: plain HTTP 403 on a gateway-path URL (no redirect, no echo).
        ding_url = f"https://gateway.example/hooks/notify/{gateway_secret}"
        ding = DingtalkSender(SimpleNamespace(dingtalk_webhook_url=ding_url, dingtalk_secret=None, webhook_verify_ssl=True))
        forbidden = requests.Response()
        forbidden.status_code = 403
        forbidden.reason = "Forbidden"
        forbidden.url = ding_url
        forbidden._content = b"{}"
        with patch("src.notification_sender.dingtalk_sender.requests.post", return_value=forbidden):
            out = _logs("src.notification_sender.dingtalk_sender", lambda: ding.send_to_dingtalk("hi"))
        self.assertNotIn(gateway_secret, out)
        self.assertIn(gateway_secret, "".join(_extract_worker_secret_literals(SimpleNamespace(dingtalk_webhook_url=ding_url))))
        self.assertNotIn(
            gateway_secret,
            _sanitize_worker_text(
                f"403 Client Error: Forbidden for url: {ding_url}",
                _extract_worker_secret_literals(SimpleNamespace(dingtalk_webhook_url=ding_url)),
            ),
        )


    def test_wechat_image_and_discord_connection_errors_redact_redirected_secrets(self) -> None:
        import requests

        from src.notification_sender.discord_sender import DiscordSender
        from src.notification_sender.wechat_sender import WechatSender

        secret = "REDIRECTEDimgsecret5521abc"
        final_url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={secret}"
        resp = requests.Response()
        resp.status_code = 200
        resp.url = final_url
        resp._content = json.dumps({"errcode": 93000, "errmsg": f"invalid key {secret}"}).encode("utf-8")
        hop = requests.Response()
        hop.status_code = 307
        hop.url = "https://gateway.example.org/start"
        hop.headers["Location"] = final_url
        resp.history = [hop]
        wechat = WechatSender(SimpleNamespace(
            wechat_webhook_url="https://gateway.example.org/start", wechat_msg_type="markdown",
            wechat_max_bytes=4000, webhook_verify_ssl=True,
        ))
        with patch("src.notification_sender.wechat_sender.requests.post", return_value=resp):
            with self.assertLogs("src.notification_sender.wechat_sender", level="DEBUG") as ctx:
                self.assertFalse(wechat._send_wechat_image(b"\x89PNG fake"))
        self.assertNotIn(secret, "\n".join(ctx.output))

        discord = DiscordSender(SimpleNamespace(
            discord_bot_token=None, discord_main_channel_id=None,
            discord_webhook_url="https://gateway.example.org/start", discord_max_words=2000,
            discord_bot_status=None, webhook_verify_ssl=True,
        ))
        req = requests.Request("POST", f"https://discord.com/api/webhooks/1/{secret}").prepare()
        conn_err = requests.exceptions.ConnectionError(
            f"HTTPSConnectionPool(host='discord.com'): Max retries exceeded with url: /api/webhooks/1/{secret}",
            request=req,
        )
        with patch("src.notification_sender.discord_sender.requests.post", side_effect=conn_err), \
                patch("src.notification_sender.discord_sender.time.sleep"):
            with self.assertLogs("src.notification_sender.discord_sender", level="DEBUG") as ctx:
                self.assertFalse(discord._send_discord_webhook("hi"))
        self.assertNotIn(secret, "\n".join(ctx.output))


    def test_ntfy_error_body_echoing_secret_topic_is_redacted_in_all_worker_outputs(self) -> None:
        import io

        import requests

        from src.notification_sender.gotify_sender import GotifySender
        from src.notification_sender.ntfy_sender import NtfySender
        from src.services.runtime_scheduler import SCHEDULED_WORKER_LOG_PREFIX, _initialize_child_worker_logging

        topic = "private-topic-8f3a9c21"
        gotify_token = "GotifyAppTokenX9"
        ntfy_url = f"https://ntfy.example.org/{topic}"

        def _resp(status, text, url):
            resp = requests.Response()
            resp.status_code = status
            resp.url = url
            resp._content = text.encode("utf-8")
            return resp

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        console_buf = io.StringIO()
        try:
            with _worker_log_directory() as tmp_dir:
                cfg = SimpleNamespace(
                    log_dir=tmp_dir, log_level="INFO", debug=False,
                    ntfy_url=ntfy_url, gotify_token=gotify_token,
                )
                with patch.object(sys, "stdout", console_buf):
                    self.assertTrue(_initialize_child_worker_logging(cfg, "ntfy_redact_test"))
                    ntfy = NtfySender(SimpleNamespace(ntfy_url=ntfy_url, ntfy_token=None, webhook_verify_ssl=True))
                    bad = _resp(403, json.dumps({"error": f"forbidden topic {topic}", "topic": topic}), "https://ntfy.example.org/")
                    with patch("src.notification_sender.ntfy_sender.requests.post", return_value=bad):
                        self.assertFalse(ntfy.send_to_ntfy("hi"))
                    gotify = GotifySender(SimpleNamespace(
                        gotify_url="https://gotify.example.org", gotify_token=gotify_token, webhook_verify_ssl=True,
                    ))
                    bad_g = _resp(401, f"bad token {gotify_token}", "https://gotify.example.org/message")
                    with patch("src.notification_sender.gotify_sender.requests.post", return_value=bad_g):
                        self.assertFalse(gotify.send_to_gotify("hi"))
                for handler in list(root.handlers):
                    handler.flush()
                logs = sorted(Path(tmp_dir).glob(f"{SCHEDULED_WORKER_LOG_PREFIX}_ntfy_redact_test*.log"))
                self.assertEqual(len(logs), 2)
                texts = [console_buf.getvalue()] + [p.read_text(encoding="utf-8") for p in logs]
                for text in texts:
                    self.assertNotIn(topic, text)
                    self.assertNotIn(gotify_token, text)
                debug_text = [t for p, t in zip(logs, texts[1:]) if "_debug_" in p.name][0]
                self.assertIn("ntfy response body:", debug_text)
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                if isinstance(handler, logging.FileHandler):
                    handler.close()
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)


if __name__ == "__main__":
    unittest.main()
