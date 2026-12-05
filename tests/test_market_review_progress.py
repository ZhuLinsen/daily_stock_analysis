# -*- coding: utf-8 -*-
"""Issue #2731: market review staged progress, message passthrough, bounded concept waits.

Covers:
- MarketAnalyzer reports per-stage progress (indices/stats/sectors/concepts/news/model/validate)
- the model stage uses the explicit "正在生成复盘文字，请等待模型返回" wording
- progress callback exceptions are swallowed and never break report generation
- run_market_review reports the save stage (95) and forwards the callback to MarketAnalyzer
- multi-market runs prefix stage messages with the market label
- POST /market-review wires the callback into task_queue.update_task_progress
- GET /status/{task_id} exposes the optional ``message`` field (backward compatible)
- concept-ranking sources are bounded per-source (8s) and in total (20s); timeouts
  fall back / mark the data missing instead of fabricating rows
"""

import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch


def _build_optional_module_stubs() -> dict[str, ModuleType]:
    stubs: dict[str, ModuleType] = {}
    google_module: ModuleType | None = None

    for module_name in ("google.generativeai", "google.genai", "anthropic", "litellm"):
        try:
            importlib.import_module(module_name)
            continue
        except ImportError:
            stub = ModuleType(module_name)
            stubs[module_name] = stub
            if not module_name.startswith("google."):
                continue
            if google_module is None:
                try:
                    google_module = importlib.import_module("google")
                except ImportError:
                    google_module = ModuleType("google")
                    stubs["google"] = google_module
            setattr(google_module, module_name.split(".", 1)[1], stub)

    return stubs


sys.modules.update(_build_optional_module_stubs())

import data_provider.base as data_provider_base_module
from data_provider.base import DataFetcherManager
from src.market_analyzer import MarketAnalyzer, MarketOverview
import src.core.market_review as market_review_module

# Endpoint imports need a writable ENV_FILE like other API contract tests.
_ORIGINAL_ENVIRON = dict(os.environ)
_MODULE_TEMP_DIR = tempfile.TemporaryDirectory()
_MODULE_ENV_FILE = Path(_MODULE_TEMP_DIR.name) / ".env"
_MODULE_ENV_FILE.write_text("STOCK_LIST=600519\n", encoding="utf-8")
os.environ["ENV_FILE"] = str(_MODULE_ENV_FILE)

try:
    from api.v1.endpoints import analysis as analysis_endpoint_module
    from api.v1.endpoints.analysis import get_analysis_status, trigger_market_review
    from api.v1.schemas.analysis import TaskStatus as TaskStatusSchema
except Exception:  # pragma: no cover - optional dependency environments
    analysis_endpoint_module = None
    trigger_market_review = None
    get_analysis_status = None
    TaskStatusSchema = None


def tearDownModule() -> None:
    current_test = os.environ.get("PYTEST_CURRENT_TEST")
    for key in list(os.environ):
        if key == "PYTEST_CURRENT_TEST":
            continue
        if key not in _ORIGINAL_ENVIRON:
            os.environ.pop(key, None)
    os.environ.update(_ORIGINAL_ENVIRON)
    if current_test is not None:
        os.environ["PYTEST_CURRENT_TEST"] = current_test


MODEL_STAGE_MESSAGE = "正在生成复盘文字，请等待模型返回..."
SAVE_STAGE_MESSAGE = "正在保存复盘报告..."


class _RecordingCallback:
    def __init__(self) -> None:
        self.events: list[tuple[int, str]] = []

    def __call__(self, progress: int, message: str) -> None:
        self.events.append((int(progress), message))

    @property
    def progresses(self) -> list[int]:
        return [progress for progress, _ in self.events]


def _make_stage_test_analyzer(callback) -> MarketAnalyzer:
    analyzer = MarketAnalyzer.__new__(MarketAnalyzer)
    analyzer.region = "cn"
    analyzer.config = SimpleNamespace(report_language="zh")
    analyzer.profile = SimpleNamespace(
        has_market_stats=True,
        has_sector_rankings=True,
        prompt_index_hint="",
    )
    analyzer.strategy = MagicMock()
    analyzer.search_service = None
    analyzer.analyzer = None
    analyzer.data_manager = MagicMock()
    analyzer._progress_callback = callback
    return analyzer


class MarketAnalyzerStageProgressTestCase(unittest.TestCase):
    def test_get_market_overview_reports_fetch_stage_progress(self) -> None:
        recorder = _RecordingCallback()
        analyzer = _make_stage_test_analyzer(recorder)

        with patch.object(analyzer, "_get_main_indices", return_value=[]), \
                patch.object(analyzer, "_get_market_statistics") as stats, \
                patch.object(analyzer, "_get_sector_rankings") as sectors, \
                patch.object(analyzer, "_get_concept_rankings") as concepts:
            overview = analyzer.get_market_overview()

        self.assertIsInstance(overview, MarketOverview)
        self.assertEqual(recorder.progresses, [20, 30, 40, 50])
        self.assertTrue(all(message for _, message in recorder.events))
        stats.assert_called_once()
        sectors.assert_called_once()
        concepts.assert_called_once()

    def test_get_market_overview_skips_unsupported_market_stages(self) -> None:
        recorder = _RecordingCallback()
        analyzer = _make_stage_test_analyzer(recorder)
        analyzer.profile = SimpleNamespace(
            has_market_stats=False,
            has_sector_rankings=False,
            prompt_index_hint="",
        )

        with patch.object(analyzer, "_get_main_indices", return_value=[]):
            analyzer.get_market_overview()

        self.assertEqual(recorder.progresses, [20])

    def test_run_daily_review_parts_reports_news_model_and_validate_stages(self) -> None:
        recorder = _RecordingCallback()
        analyzer = _make_stage_test_analyzer(recorder)
        overview = MarketOverview(date="2026-12-04")

        with patch.object(MarketAnalyzer, "get_market_overview", return_value=overview), \
                patch.object(MarketAnalyzer, "search_market_news", return_value=[]), \
                patch.object(MarketAnalyzer, "_merge_persisted_market_intelligence", side_effect=lambda news: news), \
                patch.object(MarketAnalyzer, "generate_market_review", return_value="## 复盘\n\n正文"), \
                patch.object(MarketAnalyzer, "_extract_structured_market_review_appendix",
                             return_value=("## 复盘\n\n正文", None)), \
                patch.object(MarketAnalyzer, "_supports_market_light", return_value=False), \
                patch.object(MarketAnalyzer, "build_market_review_payload", return_value={"sections": []}):
            result = analyzer._run_daily_review_parts()

        self.assertEqual(result.report, "## 复盘\n\n正文")
        self.assertEqual(recorder.progresses, [60, 70, 85])
        self.assertIn((70, MODEL_STAGE_MESSAGE), recorder.events)

    def test_progress_callback_exception_does_not_break_review(self) -> None:
        def broken_callback(progress: int, message: str) -> None:
            raise RuntimeError("callback boom")

        analyzer = _make_stage_test_analyzer(broken_callback)
        overview = MarketOverview(date="2026-12-04")

        with patch.object(MarketAnalyzer, "get_market_overview", return_value=overview), \
                patch.object(MarketAnalyzer, "search_market_news", return_value=[]), \
                patch.object(MarketAnalyzer, "_merge_persisted_market_intelligence", side_effect=lambda news: news), \
                patch.object(MarketAnalyzer, "generate_market_review", return_value="## 复盘\n\n正文"), \
                patch.object(MarketAnalyzer, "_extract_structured_market_review_appendix",
                             return_value=("## 复盘\n\n正文", None)), \
                patch.object(MarketAnalyzer, "_supports_market_light", return_value=False), \
                patch.object(MarketAnalyzer, "build_market_review_payload", return_value={"sections": []}):
            result = analyzer._run_daily_review_parts()

        # Callback raised at every stage yet the review completed normally.
        self.assertEqual(result.report, "## 复盘\n\n正文")

    def test_default_callback_none_keeps_behavior(self) -> None:
        analyzer = _make_stage_test_analyzer(None)
        self.assertIsNone(getattr(analyzer, "_progress_callback", None))
        # No callback configured: reporting must be a silent no-op.
        analyzer._report_stage_progress(20, "正在获取主要指数行情...")


class RunMarketReviewProgressTestCase(unittest.TestCase):
    def _make_notifier(self) -> MagicMock:
        notifier = MagicMock()
        notifier.save_report_to_file.return_value = "/tmp/market_review.md"
        notifier.is_available.return_value = True
        notifier.send.return_value = True
        return notifier

    def _make_market_analyzer_mock(self) -> MagicMock:
        market_analyzer = MagicMock()
        market_analyzer.run_daily_review_with_snapshot.return_value = SimpleNamespace(
            report="## 2026-12-04 大盘复盘\n\nBody",
            market_light_snapshot={"region": "cn", "trade_date": "2026-12-04", "score": 60},
        )
        return market_analyzer

    def test_run_market_review_reports_save_stage_and_forwards_callback(self) -> None:
        notifier = self._make_notifier()
        market_analyzer = self._make_market_analyzer_mock()
        recorder = _RecordingCallback()

        with patch.object(
            market_review_module,
            "get_config",
            return_value=SimpleNamespace(report_language="zh", market_review_region="cn"),
        ), patch.object(
            market_review_module,
            "MarketAnalyzer",
            return_value=market_analyzer,
        ) as analyzer_cls, patch.object(
            market_review_module,
            "_persist_market_review_history",
        ) as persist_history:
            result = market_review_module.run_market_review(
                notifier,
                send_notification=False,
                progress_callback=recorder,
            )

        self.assertEqual(result, "## 2026-12-04 大盘复盘\n\nBody")
        # The callback reaches MarketAnalyzer so fetch/model stages can report too.
        self.assertIs(analyzer_cls.call_args.kwargs["progress_callback"], recorder)
        # run_market_review itself owns the save stage (95); completion (100)
        # stays with the task queue's terminal transition.
        self.assertEqual(recorder.events, [(95, SAVE_STAGE_MESSAGE)])
        persist_history.assert_called_once()
        notifier.save_report_to_file.assert_called_once()

    def test_run_market_review_multi_market_prefixes_stage_messages(self) -> None:
        notifier = self._make_notifier()
        market_analyzer = self._make_market_analyzer_mock()
        recorder = _RecordingCallback()

        with patch.object(
            market_review_module,
            "get_config",
            return_value=SimpleNamespace(report_language="zh", market_review_region="cn,hk"),
        ), patch.object(
            market_review_module,
            "MarketAnalyzer",
            return_value=market_analyzer,
        ) as analyzer_cls:
            market_review_module.run_market_review(
                notifier,
                send_notification=False,
                progress_callback=recorder,
            )

        self.assertEqual(analyzer_cls.call_count, 2)
        first_callback = analyzer_cls.call_args_list[0].kwargs["progress_callback"]
        second_callback = analyzer_cls.call_args_list[1].kwargs["progress_callback"]
        # Single-market labeled wrappers, distinct per market.
        first_callback(70, MODEL_STAGE_MESSAGE)
        second_callback(20, "正在获取主要指数行情...")
        self.assertEqual(
            recorder.events,
            [
                (95, SAVE_STAGE_MESSAGE),
                (70, f"A 股：{MODEL_STAGE_MESSAGE}"),
                (20, "港股：正在获取主要指数行情..."),
            ],
        )

    def test_run_market_review_callback_exception_is_swallowed(self) -> None:
        notifier = self._make_notifier()
        market_analyzer = self._make_market_analyzer_mock()

        def broken_callback(progress: int, message: str) -> None:
            raise ValueError("queue gone")

        with patch.object(
            market_review_module,
            "get_config",
            return_value=SimpleNamespace(report_language="zh", market_review_region="cn"),
        ), patch.object(
            market_review_module,
            "MarketAnalyzer",
            return_value=market_analyzer,
        ), patch.object(market_review_module, "_persist_market_review_history"):
            result = market_review_module.run_market_review(
                notifier,
                send_notification=False,
                progress_callback=broken_callback,
            )

        # The save-stage callback raised but the report was still produced and saved.
        self.assertEqual(result, "## 2026-12-04 大盘复盘\n\nBody")
        notifier.save_report_to_file.assert_called_once()

    def test_run_market_review_without_callback_passes_none(self) -> None:
        notifier = self._make_notifier()
        market_analyzer = self._make_market_analyzer_mock()

        with patch.object(
            market_review_module,
            "get_config",
            return_value=SimpleNamespace(report_language="zh", market_review_region="cn"),
        ), patch.object(
            market_review_module,
            "MarketAnalyzer",
            return_value=market_analyzer,
        ) as analyzer_cls, patch.object(market_review_module, "_persist_market_review_history"):
            market_review_module.run_market_review(notifier, send_notification=False)

        self.assertIsNone(analyzer_cls.call_args.kwargs["progress_callback"])


@unittest.skipIf(analysis_endpoint_module is None, "analysis endpoint unavailable in this environment")
class MarketReviewEndpointProgressTestCase(unittest.TestCase):
    def _submit_background_task(self, config) -> tuple[MagicMock, MagicMock, str]:
        task_payload: dict[str, object] = {}
        task_queue = MagicMock()

        def _capture_background_task(task_fn, **kwargs):
            task_payload["background_task"] = task_fn
            return SimpleNamespace(task_id=kwargs.get("task_id") or "market-task-progress")

        task_queue.submit_background_task.side_effect = _capture_background_task
        request = analysis_endpoint_module.MarketReviewRequest(send_notification=False)

        with patch.object(
            analysis_endpoint_module,
            "_try_acquire_market_review_lock",
            return_value=object(),
        ), patch.object(
            analysis_endpoint_module,
            "_build_market_review_runtime",
            return_value=(MagicMock(), MagicMock(), MagicMock()),
        ), patch(
            "src.core.market_review.run_market_review",
            return_value=SimpleNamespace(report="report"),
        ) as run_market_review, patch(
            "api.v1.endpoints.analysis.get_task_queue",
            return_value=task_queue,
        ), patch.object(
            analysis_endpoint_module,
            "_release_market_review_lock",
            return_value=None,
        ):
            response = trigger_market_review(request=request, config=config)
            self.assertEqual(response.status, "accepted")
            task_payload["background_task"]()

        return task_queue, run_market_review, response.task_id

    def test_trigger_market_review_wires_progress_callback_to_task_queue(self) -> None:
        config = SimpleNamespace(
            trading_day_check_enabled=False,
            report_language="zh",
            market_review_region="cn",
        )
        task_queue, run_market_review, task_id = self._submit_background_task(config)

        callback = run_market_review.call_args.kwargs.get("progress_callback")
        self.assertTrue(callable(callback))

        callback(70, MODEL_STAGE_MESSAGE)
        task_queue.update_task_progress.assert_called_once_with(
            task_id,
            70,
            MODEL_STAGE_MESSAGE,
        )

    def test_task_status_schema_has_optional_message_field(self) -> None:
        # Old payloads without ``message`` still validate (backward compatibility).
        legacy = TaskStatusSchema(task_id="t1", status="processing", progress=70)
        self.assertIsNone(legacy.message)

        enriched = TaskStatusSchema(
            task_id="t1",
            status="processing",
            progress=70,
            message=MODEL_STAGE_MESSAGE,
        )
        self.assertEqual(enriched.message, MODEL_STAGE_MESSAGE)

    def test_get_analysis_status_returns_task_message(self) -> None:
        task = MagicMock()
        task.task_id = "market-task-progress"
        task.trace_id = "trace-1"
        task.status = analysis_endpoint_module.TaskStatusEnum("processing")
        task.progress = 70
        task.message = MODEL_STAGE_MESSAGE
        task.result = None
        task.region = "cn"
        task.error = None
        task.stock_name = "大盘复盘"
        task.original_query = None
        task.selection_source = None
        task.analysis_phase = "auto"
        task.skills = None
        task.stock_code = "market_review"
        task.asset_type = None

        task_queue = MagicMock()
        task_queue.get_task.return_value = task

        with patch("api.v1.endpoints.analysis.get_task_queue", return_value=task_queue):
            response = get_analysis_status("market-task-progress")

        self.assertEqual(response.status.value, "processing")
        self.assertEqual(response.progress, 70)
        self.assertEqual(response.message, MODEL_STAGE_MESSAGE)


class _HangingSource:
    def __init__(self, name: str, delay_seconds: float) -> None:
        self.name = name
        self.delay_seconds = delay_seconds
        self.calls = 0

    def get_concept_rankings(self, n: int = 5, **kwargs):
        self.calls += 1
        time.sleep(self.delay_seconds)
        return ([{"name": f"{self.name}-top", "change_pct": 1.0}], [])

    def get_board_movers_sample_rankings(self, n: int = 5):
        self.calls += 1
        time.sleep(self.delay_seconds)
        return [{"name": f"{self.name}-mover", "change_pct": 2.0}], []


class _FastSource:
    name = "fast"

    def __init__(self) -> None:
        self.concept_calls = 0
        self.mover_calls = 0

    def get_concept_rankings(self, n: int = 5, **kwargs):
        self.concept_calls += 1
        return ([{"name": "fast-top", "change_pct": 3.0}], [{"name": "fast-bottom", "change_pct": -2.0}])

    def get_board_movers_sample_rankings(self, n: int = 5):
        self.mover_calls += 1
        return [{"name": "fast-mover", "change_pct": 4.0}], []


class BoundedConceptWaitTestCase(unittest.TestCase):
    def tearDown(self) -> None:
        DataFetcherManager.clear_concept_rankings_cache_for_tests()

    def _make_manager(self, fetchers) -> DataFetcherManager:
        manager = DataFetcherManager.__new__(DataFetcherManager)
        manager._fetchers = list(fetchers)
        return manager

    def test_slow_concept_source_times_out_and_falls_back(self) -> None:
        hanging = _HangingSource("hanging", delay_seconds=1.0)
        fast = _FastSource()
        manager = self._make_manager([hanging, fast])

        with patch.object(
            data_provider_base_module,
            "_CONCEPT_RANKINGS_PER_SOURCE_TIMEOUT_SECONDS",
            0.2,
        ), patch.object(
            data_provider_base_module,
            "_CONCEPT_RANKINGS_TOTAL_BUDGET_SECONDS",
            5.0,
        ):
            start = time.perf_counter()
            top, bottom = manager.get_concept_rankings(5)
            duration = time.perf_counter() - start

        # The hanging source gave up after ~0.2s and the fast source answered.
        self.assertLess(duration, 0.9)
        self.assertEqual([row["name"] for row in top], ["fast-top"])
        self.assertEqual([row["name"] for row in bottom], ["fast-bottom"])

    def test_concept_total_budget_exhaustion_marks_missing_without_fabricating(self) -> None:
        first = _HangingSource("first", delay_seconds=1.0)
        second = _FastSource()
        manager = self._make_manager([first, second])

        # Budget == per-source cap: after the first timeout nothing is left for
        # the second source, so the ranking is reported missing (empty) instead
        # of blocking or inventing rows.
        with patch.object(
            data_provider_base_module,
            "_CONCEPT_RANKINGS_PER_SOURCE_TIMEOUT_SECONDS",
            0.2,
        ), patch.object(
            data_provider_base_module,
            "_CONCEPT_RANKINGS_TOTAL_BUDGET_SECONDS",
            0.2,
        ):
            start = time.perf_counter()
            top, bottom = manager.get_concept_rankings(5)
            duration = time.perf_counter() - start

        self.assertLess(duration, 0.9)
        self.assertEqual((top, bottom), ([], []))
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.concept_calls, 0)

    def test_board_movers_sample_timeout_skips_source(self) -> None:
        hanging = _HangingSource("hanging", delay_seconds=1.0)
        fast = _FastSource()
        manager = self._make_manager([hanging, fast])

        with patch.object(
            data_provider_base_module,
            "_CONCEPT_RANKINGS_PER_SOURCE_TIMEOUT_SECONDS",
            0.2,
        ):
            start = time.perf_counter()
            top, bottom = manager.get_board_movers_sample_rankings(5)
            duration = time.perf_counter() - start

        self.assertLess(duration, 0.9)
        self.assertEqual([row["name"] for row in top], ["fast-mover"])
        self.assertEqual(hanging.calls, 1)


if __name__ == "__main__":
    unittest.main()
