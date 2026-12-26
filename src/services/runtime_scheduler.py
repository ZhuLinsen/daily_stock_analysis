# -*- coding: utf-8 -*-
"""Runtime scheduler service for long-lived API/Web/Desktop processes."""

from __future__ import annotations

import logging
import os
import threading
import _thread
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set

from src.config import Config, get_config
from src.scheduler import Scheduler, normalize_schedule_times
from src.services.scheduled_task_registry import task_failed, wrap_background_task

logger = logging.getLogger(__name__)
CLI_SCHEDULER_OWNER_ENV = "DSA_CLI_SCHEDULER_OWNS_SCHEDULE"
RUNTIME_SCHEDULER_FORCE_ENABLED_ENV = "DSA_RUNTIME_SCHEDULER_FORCE_ENABLED"
RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV = "DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY"
RUNTIME_SCHEDULER_SUPPRESS_START_ENV = "DSA_RUNTIME_SCHEDULER_SUPPRESS_START"
RUNTIME_SCHEDULER_ARGS_ENV = "DSA_RUNTIME_SCHEDULER_ARGS"
_RUNTIME_ANALYSIS_LOCK = threading.Lock()
SCHEDULE_ARGS_OVERRIDE_KEYS = {
    "no_notify",
    "no_market_review",
    "dry_run",
    "force_run",
    "single_notify",
    "no_context_snapshot",
    "workers",
    "portfolio",
}


def run_with_global_analysis_lock(
    task_runner: Callable[[Config, Any, Optional[List[str]]], Any],
    config: Config,
    args: Any,
    stock_codes: Optional[List[str]] = None,
    *,
    blocking: bool = True,
) -> bool:
    """Execute a task while holding the shared runtime analysis lock."""
    if not _RUNTIME_ANALYSIS_LOCK.acquire(blocking=blocking):
        return False
    try:
        task_runner(config, args, stock_codes)
    finally:
        _RUNTIME_ANALYSIS_LOCK.release()
    return True


def _agent_event_monitor_interval_seconds(config: Config) -> int:
    """Return the validated Event Monitor polling interval in seconds."""
    interval_minutes = getattr(config, "agent_event_monitor_interval_minutes", 5)
    try:
        interval_minutes = max(1, int(interval_minutes))
    except (TypeError, ValueError):  # pragma: no cover - defensive branch
        logger.warning(
            "Invalid AGENT_EVENT_MONITOR_INTERVAL_MINUTES=%r; use fallback 5",
            interval_minutes,
        )
        interval_minutes = 5
    return interval_minutes * 60


def _is_cn_trading_day(check_date: Any) -> bool:
    """Return whether ``check_date`` is an A-share (CN) trading day.

    Delegates to ``src.core.trading_calendar.is_market_open`` which fail-opens
    to True when exchange-calendars is unavailable or the date is out of range,
    so a missing calendar never silently disables scheduled tasks.
    """
    from src.core.trading_calendar import is_market_open

    return is_market_open("cn", check_date)


def build_agent_event_monitor_background_tasks(
    config: Config,
    *,
    config_provider: Callable[[], Config],
) -> List[Dict[str, Any]]:
    """Build scheduler background tasks used by the runtime scheduler."""
    if not getattr(config, "agent_event_monitor_enabled", False):
        return []

    from src.services.alert_worker import AlertWorker

    interval_seconds = _agent_event_monitor_interval_seconds(config)
    try:
        alert_worker = AlertWorker(config_provider=config_provider)
    except Exception as exc:  # pragma: no cover - defensive branch
        logger.warning("Failed to initialize AlertWorker for event monitor: %s", exc)
        return []

    def event_monitor_task() -> None:
        stats = alert_worker.run_once()
        triggered_count = stats.get("triggered", 0)
        if triggered_count:
            logger.info("[EventMonitor] triggered %d alert(s)", triggered_count)
        return stats

    return [{
        "task": event_monitor_task,
        "interval_seconds": interval_seconds,
        "run_immediately": True,
        "name": "agent_event_monitor",
    }]


def build_etf_daily_sync_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """Sync ETF hfq daily bars (strategy_lab_etf_daily) once per trading day.

    标的自动收集自启用中的 notify 实例（ETF 信号通知）symbols 并集；
    无实例则跳过。缺省 20:30（可转债盘后链 20:00 与持仓快照 20:05 之后），
    etf_daily 同步按库内最新日期次日增量，保证次日信号评估的过期守卫可放行。
    """
    if os.getenv("ETF_DAILY_SYNC_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("ETF daily sync disabled")
        return []
    state = {"date": None}

    def etf_daily_sync_task() -> None:
        now = datetime.now()
        hhmm = str(getattr(config, "etf_daily_sync_time", "20:30") or "20:30")
        if now.strftime("%H:%M") != hhmm or state["date"] == now.date():
            return
        # 仅 A 股交易日运行（exchange-calendars 不可用时 fail-open 视为交易日）
        if not _is_cn_trading_day(now.date()):
            logger.info("Skip ETF daily sync on non-trading day %s", now.date())
            return
        from src.core.strategy_lab.engine import list_builtin_strategies
        from src.services.live_strategy_service import LiveStrategyService
        from src.services.strategy_lab.data_sync_service import StrategyLabDataSyncService

        try:
            live_modes = {s["strategy_id"]: s.get("live_mode") for s in list_builtin_strategies()}
            symbols: set = set()
            for live_config in LiveStrategyService().list_configs():
                if not live_config.get("enabled"):
                    continue
                if live_modes.get(live_config.get("strategy_id")) != "notify":
                    continue
                symbols.update(str(item).strip() for item in (live_config.get("symbols") or []) if str(item).strip())
            if not symbols:
                logger.info("[EtfDailySync] no enabled notify instances; skip")
                state["date"] = now.date()
                return
            result = StrategyLabDataSyncService().sync_etf_daily(market="cn", symbols=sorted(symbols))
            state["date"] = now.date()
            logger.info("[EtfDailySync] scheduled run ok: %s", result.get("status"))
            return result
        except Exception as exc:
            logger.exception("[EtfDailySync] scheduled run failed")
            return task_failed(exc)

    return [
        {"task": etf_daily_sync_task, "interval_seconds": 30, "run_immediately": False, "name": "etf_daily_sync"},
    ]


def build_qmt_subscription_sync_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """Keep the QMT quotes-bridge subscription list (qmt:cfg:symbols) in sync.

    每 ``QMT_SUBSCRIPTION_SYNC_MINUTES`` 分钟（默认 5）合并 持仓 ∪ 告警标的 ∪
    手动列表并整组写回 Redis；``QMT_QUOTES_ENABLED`` 关闭时不注册任务。
    启动即跑一次，尽快让订阅覆盖当前持仓与告警标的。
    """
    raw_minutes = getattr(config, "qmt_subscription_sync_minutes", 5)
    try:
        # 显式区分 None 与 0：0 会被钳到 1 分钟，而不是回落默认值
        interval_minutes = int(raw_minutes) if raw_minutes is not None else 5
    except (TypeError, ValueError):
        interval_minutes = 5
    interval_minutes = max(1, interval_minutes)

    def qmt_subscription_sync_task():
        from src.services.qmt_quotes_service import sync_subscription_safely

        return sync_subscription_safely()

    return [
        {
            "task": qmt_subscription_sync_task,
            "interval_seconds": interval_minutes * 60,
            "run_immediately": True,
            "name": "qmt_subscription_sync",
        },
    ]


def build_live_strategy_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """Run enabled live configs once per trading day at each configured schedule_time.

    按策略 live_mode 分派：order → 实盘交易（LiveStrategyService.run），
    notify → 信号通知（EtfSignalNotifyService.run，不下单）。
    """
    if os.getenv("LIVE_STRATEGY_SCHEDULE_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("Live strategy schedule disabled")
        return []
    from src.core.strategy_lab.engine import list_builtin_strategies
    from src.services.etf_signal_notify_service import EtfSignalNotifyService
    from src.services.live_strategy_service import LiveStrategyService
    live_modes = {s["strategy_id"]: s.get("live_mode") for s in list_builtin_strategies()}
    # 当日幂等按 (config_id, date) 记：多配置并行时互不挤占
    last_run_keys: dict = {"value": {}}

    def live_strategy_task() -> None:
        now = datetime.now()
        service = LiveStrategyService()
        ran_any = False
        failures: list = []
        for live_config in service.list_configs():
            if not live_config.get("enabled"):
                continue
            config_id = live_config.get("id")
            # 触发时刻由各行配置 schedule_time 决定（页面可改），缺省回落 14:35
            schedule_time = str(live_config.get("schedule_time") or "14:35")
            if now.strftime("%H:%M") != schedule_time:
                continue
            key = f"{config_id}:{now.date().isoformat()}"
            if last_run_keys["value"].get(key):
                continue
            strategy_id = live_config.get("strategy_id")
            live_mode = live_modes.get(strategy_id)
            if live_mode is None:
                # 仅回测实例不参与调度（模板无 live_mode），即使误开 enabled 也跳过
                logger.warning("[LiveStrategySchedule] skip backtest-only instance config=%s strategy=%s", config_id, strategy_id)
                continue
            # 仅 A 股交易日运行（exchange-calendars 不可用时 fail-open 视为交易日）
            if not _is_cn_trading_day(now.date()):
                logger.info("Skip live strategy on non-trading day %s", now.date())
                return
            try:
                if live_mode == "notify":
                    EtfSignalNotifyService().run(config_id=config_id, trade_date=now.date())
                else:
                    service.run(trade_date=now.date(), config_id=config_id)
                last_run_keys["value"][key] = True
                ran_any = True
            except Exception as exc:
                logger.exception("[LiveStrategySchedule] run failed for config=%s", config_id)
                failures.append(f"config={config_id}: {exc}")
        if failures:
            return task_failed("; ".join(failures))
        return True if ran_any else None

    return [{"task": live_strategy_task, "interval_seconds": 30, "run_immediately": False, "name": "live_strategy_schedule"}]

# 可转债数据同步任务
def build_convertible_bond_sync_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """Schedule intraday and after-close CB data sync without provider fallback."""
    from src.services.strategy_lab.data_sync_service import StrategyLabDataSyncService
    state = {"intraday": None, "after_close": None}
    def make_task(kind: str, hhmm: str):
        def task() -> None:
            now = datetime.now()
            if now.strftime("%H:%M") != hhmm or state[kind] == now.date(): return
            if not getattr(config, "cb_sync_enabled", True): return
            # 仅 A 股交易日运行（exchange-calendars 不可用时 fail-open 视为交易日）
            if not _is_cn_trading_day(now.date()):
                logger.info("Skip CB %s sync on non-trading day %s", kind, now.date())
                return
            try:
                StrategyLabDataSyncService().run_scheduled_sync(run_kind=kind, trade_date=now.date())
                state[kind] = now.date()
                return True
            except Exception as exc:
                logger.exception("CB %s sync failed", kind)
                return task_failed(exc)
        return task
    return [
        {"task": make_task("intraday", getattr(config, "cb_intraday_sync_time", "14:25")), "interval_seconds": 30, "run_immediately": False, "name": "cb_intraday_sync"},
        {"task": make_task("after_close", getattr(config, "cb_after_close_sync_time", "20:00")), "interval_seconds": 30, "run_immediately": False, "name": "cb_after_close_sync"},
    ]


# 持仓每日快照任务（趋势图数据源）
def build_portfolio_snapshot_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """Schedule the daily portfolio snapshot used by the trend view.

    默认 20:05（可转债盘后链路 20:00 之后，当日持仓行情已同步）每个 A 股
    交易日为全部活跃账户生成 fifo/avg 两种成本法的当日快照。
    """
    from src.services.portfolio_trend_service import PortfolioTrendService
    state = {"date": None, "fail_day": None, "failures": 0}

    def task() -> None:
        now = datetime.now()
        today = now.date()
        if state["date"] == today:
            return
        hhmm = str(getattr(config, "portfolio_snapshot_time", "20:05"))
        # 到点后首次轮询即执行：进程重启或漏跑可补跑，不再要求精确分钟匹配
        if now.strftime("%H:%M") < hhmm:
            return
        if state["fail_day"] != today:
            state["fail_day"] = today
            state["failures"] = 0
        if state["failures"] >= 3:
            return
        # 仅 A 股交易日运行（exchange-calendars 不可用时 fail-open 视为交易日）
        if not _is_cn_trading_day(today):
            state["date"] = today
            logger.info("Skip portfolio snapshot on non-trading day %s", today)
            return
        try:
            service = PortfolioTrendService()
            result = service.run_daily_snapshot(trade_date=today)
            healed = service.backfill_recent_gaps(end=today)
            state["date"] = today
            logger.info("[PortfolioSnapshot] scheduled run ok: %s healed=%s", result, healed)
            return True
        except Exception as exc:
            state["failures"] += 1
            logger.exception("Portfolio daily snapshot failed")
            return task_failed(exc)

    return [
        {"task": task, "interval_seconds": 30, "run_immediately": False, "name": "portfolio_daily_snapshot"},
    ]


# 盘后实盘成交汇总任务
def build_live_trade_summary_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """盘后汇总当日实盘成交（portfolio_trades）并直发飞书。

    默认 15:20（收盘后且晚于 QMT 当日成交回报的入库时刻，order 实例
    14:35 前后的成交已入账），无论有无成交都发送一条（无成交发「今日无
    成交」）。时刻/开关经 LIVE_TRADE_SUMMARY_TIME / LIVE_TRADE_SUMMARY_ENABLED 配置。
    """
    if not getattr(config, "live_trade_summary_enabled", True):
        return []
    from src.services.live_trade_summary_service import LiveTradeSummaryService
    state = {"date": None}

    def task() -> None:
        now = datetime.now()
        hhmm = str(getattr(config, "live_trade_summary_time", "15:20"))
        if now.strftime("%H:%M") != hhmm or state["date"] == now.date():
            return
        # 仅 A 股交易日运行（exchange-calendars 不可用时 fail-open 视为交易日）
        if not _is_cn_trading_day(now.date()):
            state["date"] = now.date()
            logger.info("Skip live trade summary on non-trading day %s", now.date())
            return
        try:
            result = LiveTradeSummaryService().run(trade_date=now.date())
            state["date"] = now.date()
            logger.info("[LiveTradeSummary] scheduled run ok: trades=%s sent=%s",
                        result.get("trade_count"), result.get("feishu_sent"))
            return True
        except Exception as exc:
            logger.exception("Live trade summary failed")
            return task_failed(exc)

    return [
        {"task": task, "interval_seconds": 30, "run_immediately": False, "name": "live_trade_summary"},
    ]


# 周度持仓复盘任务
def build_weekly_review_background_tasks(config: Config) -> List[Dict[str, Any]]:
    """每周六 WEEKLY_REVIEW_TIME 生成上一自然周的持仓复盘并推送飞书。

    时刻仅支持 HH:MM（默认 01:00），星期固定周六、不做配置；周六非交易日，
    因此不能复用 _is_cn_trading_day 门控。幂等由内存 state（ISO 周号）+
    落库表 (period_start, period_end) 唯一键双保险；周六该时刻进程未运行
    则本周跳过，可在 Web 周复盘页手动触发生成。
    """
    if not getattr(config, "weekly_review_enabled", True):
        return []
    from src.services.portfolio_weekly_review_service import PortfolioWeeklyReviewService
    state = {"week": None}

    def task() -> None:
        now = datetime.now()
        hhmm = str(getattr(config, "weekly_review_time", "01:00"))
        iso = now.isocalendar()
        week_key = f"{iso[0]}-W{iso[1]:02d}"
        if now.weekday() != 5 or now.strftime("%H:%M") != hhmm or state["week"] == week_key:
            return
        try:
            result = PortfolioWeeklyReviewService().run()
            state["week"] = week_key
            logger.info("[WeeklyReview] scheduled run ok: %s", {
                key: result.get(key) for key in ("period_start", "period_end", "review_id", "feishu_sent")
            })
            return True
        except Exception as exc:
            logger.exception("Weekly portfolio review failed")
            return task_failed(exc)

    return [
        {"task": task, "interval_seconds": 30, "run_immediately": False, "name": "weekly_portfolio_review"},
    ]


class RuntimeSchedulerService:
    """Manage scheduled analysis inside the current API/Web/Desktop process."""

    def __init__(
        self,
        *,
        config_provider: Callable[[], Config] = get_config,
        task_runner: Optional[Callable[[Config, Any, Optional[List[str]]], Any]] = None,
        owns_schedule: Optional[bool] = None,
        force_enabled: bool = False,
        run_immediately_in_background: bool = False,
        background_tasks_provider: Optional[Callable[[Config], List[Dict[str, Any]]]] = None,
        schedule_args_overrides: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._config_provider = config_provider
        self._task_runner = task_runner
        if owns_schedule is None:
            owns_schedule = os.getenv(CLI_SCHEDULER_OWNER_ENV, "").strip().lower() not in {
                "1",
                "true",
                "yes",
                "on",
            }
        self._owns_schedule = owns_schedule
        self._force_enabled = force_enabled
        self._run_immediately_in_background = run_immediately_in_background
        self._background_tasks_provider = background_tasks_provider
        self._schedule_args_overrides = {
            key: value
            for key, value in (schedule_args_overrides or {}).items()
            if key in SCHEDULE_ARGS_OVERRIDE_KEYS
        }
        self._background_task_cache: Dict[str, Dict[str, Any]] = {}
        self._background_task_registered_names: Set[str] = set()
        self._lock = threading.RLock()
        self._run_lock = _RUNTIME_ANALYSIS_LOCK
        self._scheduler: Optional[Scheduler] = None
        self._thread: Optional[threading.Thread] = None
        self._enabled = False
        self._last_run_at: Optional[str] = None
        self._last_success_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_skipped_at: Optional[str] = None
        self._last_skip_reason: Optional[str] = None

    def _make_schedule_args(self) -> SimpleNamespace:
        defaults = {
            "schedule": True,
            "no_run_immediately": True,
            "no_notify": False,
            "no_market_review": False,
            "dry_run": False,
            "force_run": False,
            "single_notify": False,
            "no_context_snapshot": False,
            "market_review": False,
            "serve": False,
            "serve_only": True,
            "stocks": None,
            "portfolio": None,
            "workers": None,
        }
        defaults.update(self._schedule_args_overrides)
        return SimpleNamespace(**defaults)

    def _reload_config(self) -> Config:
        from main import _reload_runtime_config

        return _reload_runtime_config()

    def _record_analysis_busy_skip(self) -> None:
        self._last_skipped_at = datetime.now().isoformat()
        self._last_skip_reason = "analysis_already_running"
        logger.warning("Runtime scheduler skipped run: analysis already running")

    def _run_analysis_locked(self, stock_codes: Optional[List[str]]) -> None:
        try:
            config = self._reload_config()
            runner = self._task_runner
            if runner is None:
                from main import run_scheduled_analysis

                runner = run_scheduled_analysis
            self._last_run_at = datetime.now().isoformat()
            result = runner(config, self._make_schedule_args(), stock_codes)
            if result is False:
                raise RuntimeError("runtime scheduled analysis reported failure")
            self._last_success_at = datetime.now().isoformat()
            self._last_error = None
        except Exception as exc:  # noqa: BLE001 - scheduled runs must not kill API process.
            self._last_error = str(exc)
            logger.exception("Runtime scheduled analysis failed: %s", exc)

    def _run_analysis_once(self, stock_codes: Optional[List[str]] = None) -> bool:
        if not self._run_lock.acquire(blocking=False):
            self._record_analysis_busy_skip()
            return False
        try:
            self._run_analysis_locked(stock_codes)
        finally:
            self._run_lock.release()
        return True

    def _current_times(self) -> List[str]:
        config = self._config_provider()
        return normalize_schedule_times(
            getattr(config, "schedule_times", None),
            fallback_time=getattr(config, "schedule_time", "18:00"),
        )

    def _is_schedule_enabled(self, config: Config) -> bool:
        return self._force_enabled or bool(getattr(config, "schedule_enabled", False))

    def _current_background_tasks(self, config: Config) -> List[Dict[str, Any]]:
        if self._background_tasks_provider is not None:
            return self._background_tasks_provider(config)
        tasks = self._current_agent_event_monitor_background_tasks(config)
        tasks.extend(build_live_strategy_background_tasks(config))
        tasks.extend(build_convertible_bond_sync_background_tasks(config))
        tasks.extend(build_etf_daily_sync_background_tasks(config))
        if getattr(config, "qmt_quotes_enabled", False):
            tasks.extend(build_qmt_subscription_sync_background_tasks(config))
        tasks.extend(build_portfolio_snapshot_background_tasks(config))
        tasks.extend(build_live_trade_summary_background_tasks(config))
        tasks.extend(build_weekly_review_background_tasks(config))
        return tasks

    def _current_agent_event_monitor_background_tasks(self, config: Config) -> List[Dict[str, Any]]:
        name = "agent_event_monitor"
        if not getattr(config, "agent_event_monitor_enabled", False):
            self._background_task_cache.pop(name, None)
            self._background_task_registered_names.discard(name)
            return []

        cached = self._background_task_cache.get(name)
        if cached is None:
            entries = build_agent_event_monitor_background_tasks(
                config,
                config_provider=self._reload_config,
            )
            if not entries:
                self._background_task_cache.pop(name, None)
                self._background_task_registered_names.discard(name)
                return []
            cached = dict(entries[0])
            cached["name"] = name
            self._background_task_cache[name] = cached
            interval_seconds = int(cached["interval_seconds"])
        else:
            interval_seconds = _agent_event_monitor_interval_seconds(config)

        run_immediately = (
            bool(cached.get("run_immediately", False))
            and name not in self._background_task_registered_names
        )
        self._background_task_registered_names.add(name)
        return [{
            "task": cached["task"],
            "interval_seconds": interval_seconds,
            "run_immediately": run_immediately,
            "name": name,
        }]

    @staticmethod
    def _run_in_background_thread(target: Callable[[], None]) -> None:
        """Run a callback in a background thread without blocking startup."""
        try:
            _thread.start_new_thread(target, ())
            return
        except Exception:
            # Best-effort fallback for environments where the low-level thread API
            # is unavailable or restricted.
            thread = threading.Thread(target=target, daemon=True)
            thread.start()

    def start(self, *, run_immediately: bool = False) -> None:
        with self._lock:
            if not self._owns_schedule:
                self.stop()
                return
            config = self._config_provider()
            if not self._is_schedule_enabled(config):
                self.stop()
                return
            background_tasks = self._current_background_tasks(config)
            self.stop()
            times = normalize_schedule_times(
                getattr(config, "schedule_times", None),
                fallback_time=getattr(config, "schedule_time", "18:00"),
            )
            scheduler = Scheduler(
                schedule_time=getattr(config, "schedule_time", "18:00"),
                schedule_times=times,
                schedule_times_provider=self._current_times,
                register_signals=False,
            )
            if run_immediately and self._run_immediately_in_background:
                scheduler.set_daily_task(self._run_analysis_once, run_immediately=False)
            else:
                scheduler.set_daily_task(self._run_analysis_once, run_immediately=run_immediately)
            for entry in background_tasks:
                scheduler.add_background_task(
                    wrap_background_task(entry["task"], entry.get("name")),
                    interval_seconds=entry["interval_seconds"],
                    run_immediately=entry.get("run_immediately", False),
                    name=entry.get("name"),
                )
            if run_immediately and self._run_immediately_in_background:
                self._run_in_background_thread(self._run_analysis_once)
            thread = threading.Thread(
                target=scheduler.run,
                daemon=True,
                name="runtime-scheduler",
            )
            self._scheduler = scheduler
            self._thread = thread
            self._enabled = True
            thread.start()

    def stop(self) -> None:
        scheduler = self._scheduler
        if scheduler is not None:
            scheduler.stop()
        self._scheduler = None
        self._thread = None
        self._enabled = False

    def reconcile_from_config(
        self,
        *,
        run_immediately: bool = False,
        clear_enabled_override: bool = False,
    ) -> None:
        if clear_enabled_override:
            self._force_enabled = False
        if not self._owns_schedule:
            self.stop()
            return
        config = self._config_provider()
        if self._is_schedule_enabled(config):
            self.start(run_immediately=run_immediately)
        else:
            self.stop()

    def run_now(self) -> Dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            self._record_analysis_busy_skip()
            return {
                "accepted": False,
                "running": True,
                "reason": "analysis_already_running",
            }

        def run_and_release() -> None:
            try:
                self._run_analysis_locked(None)
            finally:
                self._run_lock.release()

        worker = threading.Thread(
            target=run_and_release,
            daemon=True,
            name="runtime-scheduler-run-now",
        )
        try:
            worker.start()
        except Exception:
            self._run_lock.release()
            raise
        return {"accepted": True, "running": True}

    def status(self) -> Dict[str, Any]:
        scheduler = self._scheduler
        jobs = scheduler.schedule.get_jobs() if scheduler is not None else []
        next_run = None
        if jobs:
            next_run = min(job.next_run for job in jobs).isoformat()
        if scheduler is not None:
            schedule_times = list(getattr(scheduler, "schedule_times", []))
        else:
            try:
                schedule_times = self._current_times()
            except Exception:  # pragma: no cover - defensive status fallback
                schedule_times = []
        running = self._run_lock.locked()
        return {
            "enabled": self._enabled,
            "running": running,
            "schedule_times": schedule_times,
            "next_run_at": next_run,
            "last_run_at": self._last_run_at,
            "last_success_at": self._last_success_at,
            "last_error": self._last_error,
            "last_skipped_at": self._last_skipped_at,
            "last_skip_reason": self._last_skip_reason,
        }
