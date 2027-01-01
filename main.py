# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 主调度程序
===================================

职责：
1. 协调各模块完成股票分析流程
2. 实现低并发的线程池调度
3. 全局异常处理，确保单股失败不影响整体
4. 提供命令行入口

使用方式：
    python main.py              # 正常运行
    python main.py --debug      # 调试模式
    python main.py --dry-run    # 仅获取数据不分析

交易理念（已融入分析）：
- 严进策略：不追高，乖离率 > 5% 不买入
- 趋势交易：只做 MA5>MA10>MA20 多头排列
- 效率优先：关注筹码集中度好的股票
- 买点偏好：缩量回踩 MA5/MA10 支撑
"""
from __future__ import annotations

import os
from pathlib import Path

if os.getenv("DSA_SQLITE_BACKUP_HELPER") == "1":
    import sqlite3
    import sys

    _src_path = os.getenv("DSA_SQLITE_BACKUP_SRC", "")
    _dst_path = os.getenv("DSA_SQLITE_BACKUP_DST", "")
    _read_only = os.getenv("DSA_SQLITE_BACKUP_READONLY") == "1"
    if not _src_path or not _dst_path:
        print(
            "DSA_SQLITE_BACKUP_ERROR: missing DSA_SQLITE_BACKUP_SRC or DSA_SQLITE_BACKUP_DST",
            file=sys.stderr,
        )
        sys.exit(2)

    _src = None
    _dst = None
    try:
        if _read_only:
            _src_uri = f"{Path(os.path.abspath(_src_path)).as_uri()}?mode=ro"
            _src = sqlite3.connect(_src_uri, uri=True, timeout=5.0)
        else:
            _src = sqlite3.connect(_src_path, timeout=5.0)
        _dst = sqlite3.connect(_dst_path, timeout=5.0)
        _src.backup(_dst)
        _dst.commit()
        _row = _dst.execute("PRAGMA integrity_check").fetchone()
        if not _row or _row[0] != "ok":
            raise RuntimeError(f"integrity_check failed: {_row}")
    except Exception as _exc:
        print(f"DSA_SQLITE_BACKUP_ERROR: {_exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        if _dst is not None:
            _dst.close()
        if _src is not None:
            _src.close()
    sys.exit(0)

if os.getenv("DSA_SQLITE_EMPTY_CHECK_HELPER") == "1":
    import sqlite3
    import sys

    _check_path = os.getenv("DSA_SQLITE_CHECK_DB", "")
    if not _check_path:
        print("DSA_SQLITE_EMPTY_CHECK_ERROR: missing DSA_SQLITE_CHECK_DB", file=sys.stderr)
        sys.exit(2)

    _conn = None
    try:
        _check_uri = f"{Path(os.path.abspath(_check_path)).as_uri()}?mode=ro"
        _conn = sqlite3.connect(_check_uri, uri=True, timeout=5.0)
        _qc = _conn.execute("PRAGMA quick_check").fetchone()
        if not _qc or _qc[0] != "ok":
            raise RuntimeError(f"quick_check failed: {_qc}")
        _tables = [
            row[0]
            for row in _conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            if isinstance(row[0], str)
        ]
        _has_rows = False
        for _tbl in _tables:
            _escaped = _tbl.replace('"', '""')
            if _conn.execute(f'SELECT 1 FROM "{_escaped}" LIMIT 1').fetchone() is not None:
                _has_rows = True
                break
        if _has_rows:
            print("DSA_SQLITE_EMPTY_CHECK_OK:non_empty")
            sys.exit(10)
        print("DSA_SQLITE_EMPTY_CHECK_OK:empty")
    except Exception as _exc:
        print(f"DSA_SQLITE_EMPTY_CHECK_ERROR: {_exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        if _conn is not None:
            _conn.close()
    sys.exit(0)

import json
import multiprocessing
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from dotenv import dotenv_values
from src.config import setup_env
from src.core.desktop_runtime import capture_desktop_runtime_auth

capture_desktop_runtime_auth()
_INITIAL_PROCESS_ENV = dict(os.environ)
setup_env()

# 代理配置 - 通过 USE_PROXY 环境变量控制，默认关闭
# GitHub Actions 环境自动跳过代理配置
if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
    # 本地开发环境，启用代理（可在 .env 中配置 PROXY_HOST 和 PROXY_PORT）
    proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
    proxy_port = os.getenv("PROXY_PORT", "10809")
    proxy_url = f"http://{proxy_host}:{proxy_port}"
    os.environ["http_proxy"] = proxy_url
    os.environ["https_proxy"] = proxy_url

_packaged_import_probe = os.getenv("DSA_PACKAGED_IMPORT_PROBE")
if _packaged_import_probe:
    import importlib
    import sys

    try:
        probe_module = importlib.import_module(_packaged_import_probe)
        if _packaged_import_probe == "py_mini_racer":
            # Importing the Python wrapper does not load V8 or its data files.
            # Exercise the installed runtime to detect missing/mismatched assets.
            engine = probe_module.MiniRacer()
            try:
                if engine.eval("1 + 1") != 2:
                    raise RuntimeError("MiniRacer JavaScript evaluation failed")
            finally:
                close = getattr(engine, "close", None)
                if callable(close):
                    close()
        elif _packaged_import_probe == "src.agent.factory":
            # Build the agent tool registry so tool modules that read package
            # data at import time (e.g. the FXMacroData operation catalogue)
            # are exercised in the frozen artifact.
            registry = probe_module.get_tool_registry()
            if not any(name.startswith("fxmacrodata_") for name in registry.list_names()):
                raise RuntimeError("FXMacroData tools are missing from the agent tool registry")
    except Exception as exc:
        print(
            f"ERROR: packaged runtime probe failed for {_packaged_import_probe}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"OK: packaged import succeeded for {_packaged_import_probe}")
    sys.exit(0)

import argparse
import errno
import inspect
import logging
import socket
import sys
import time
import uuid
from datetime import date, datetime, timezone, timedelta

from src.webui_frontend import prepare_webui_frontend_assets
from src.config import get_config, Config
from src.logging_config import setup_logging
from src.brokers.errors import BrokerPortfolioError
from src.core.analysis_run_marker import (
    record_analysis_run_marker,
    should_skip_startup_immediate_run,
)
from data_provider.base import canonical_stock_code
from src.services.stock_list_parser import (
    AnalysisTarget,
    ParseStatus,
    parse_analysis_target,
    split_stock_list,
)
from src.services.stock_code_utils import (
    normalize_code,
    resolve_index_stock_code_for_analysis,
)


logger = logging.getLogger(__name__)
_RUNTIME_ENV_FILE_KEYS = set()
_PUBLIC_BIND_HOSTS = frozenset({"0.0.0.0", "::", "[::]", "*"})
_LAST_ANALYSIS_FAILURE_REASON: Optional[str] = None


def _get_active_env_path() -> Path:
    env_file = os.getenv("ENV_FILE")
    if env_file:
        return Path(env_file)
    return Path(__file__).resolve().parent / ".env"


def _is_public_bind_host(host: str) -> bool:
    return (host or "").strip().lower() in _PUBLIC_BIND_HOSTS


def _warn_if_public_webui_without_auth(host: str) -> None:
    if not _is_public_bind_host(host):
        return

    from src.auth import is_auth_enabled

    if is_auth_enabled():
        return
    logger.warning(
        "WEBUI_HOST=%s binds the Web UI to a public interface while "
        "ADMIN_AUTH_ENABLED=false. Keep this service behind a trusted network "
        "boundary or enable admin authentication before exposing it.",
        host,
    )


def _resolve_web_service_bind(args: argparse.Namespace, config: Config) -> Tuple[str, int]:
    """Resolve the effective Web/API bind address from CLI first, then config."""
    host = args.host if args.host is not None else (config.webui_host or "127.0.0.1")
    port = args.port if args.port is not None else config.webui_port
    return host, port


def _read_active_env_values() -> Optional[Dict[str, str]]:
    env_path = _get_active_env_path()
    if not env_path.exists():
        return {}

    try:
        values = dotenv_values(env_path)
    except Exception as exc:  # pragma: no cover - defensive branch
        logger.warning(
            "Failed to read config file %s, continuing with current environment variables: %s",
            env_path,
            exc,
        )
        return None

    return {
        str(key): "" if value is None else str(value)
        for key, value in values.items()
        if key is not None
    }


_ACTIVE_ENV_FILE_VALUES = _read_active_env_values() or {}
_RUNTIME_ENV_FILE_KEYS = {
    key for key in _ACTIVE_ENV_FILE_VALUES
    if key not in _INITIAL_PROCESS_ENV
}

# setup_env() already ran at import time above.
_env_bootstrapped = True


def _bootstrap_environment() -> None:
    """Load .env and apply optional local proxy settings.

    Guarded to be idempotent so it can safely be called from lazy-import
    paths used by API / bot consumers.
    """
    global _env_bootstrapped
    if _env_bootstrapped:
        return

    from src.config import setup_env

    setup_env()

    if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
        proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
        proxy_port = os.getenv("PROXY_PORT", "10809")
        proxy_url = f"http://{proxy_host}:{proxy_port}"
        os.environ["http_proxy"] = proxy_url
        os.environ["https_proxy"] = proxy_url

    _env_bootstrapped = True


def _setup_bootstrap_logging(debug: bool = False) -> None:
    """Initialize stderr-only logging before config is loaded.

    File handlers are deferred until ``config.log_dir`` is known (via the
    subsequent ``setup_logging()`` call) so that healthy runs never create
    log files in a hard-coded directory.
    """
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    if not any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
        for h in root.handlers
    ):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(level)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)


def _setup_runtime_logging(log_dir: str, debug: bool = False) -> bool:
    """Switch to configured logging, falling back to console on file I/O errors."""
    try:
        setup_logging(log_prefix="stock_analysis", debug=debug, log_dir=log_dir)
        return True
    except OSError as exc:
        logger.warning(
            "File logging initialization failed, degraded to console output; "
            "log directory %r is not writable or cannot be created: %s. "
            "The official Docker image entrypoint automatically fixes default mount permissions; "
            "if this persists, check for --user, read-only mounts, rootless Docker, or NFS write restrictions.",
            log_dir,
            exc,
        )
        return False


def _get_stock_analysis_pipeline():
    """Lazily import StockAnalysisPipeline for external consumers.

    Also ensures env/proxy bootstrap has run so that API / bot consumers
    that never call ``main()`` still get ``USE_PROXY`` applied.
    """
    _bootstrap_environment()
    from src.core.pipeline import StockAnalysisPipeline as _Pipeline

    return _Pipeline


class _LazyPipelineDescriptor:
    """Descriptor that resolves StockAnalysisPipeline on first attribute access."""

    _resolved = None

    def __set_name__(self, owner, name):
        self._name = name

    def __get__(self, obj, objtype=None):
        if self._resolved is None:
            self._resolved = _get_stock_analysis_pipeline()
        return self._resolved


class _ModuleExports:
    StockAnalysisPipeline = _LazyPipelineDescriptor()


_exports = _ModuleExports()


def __getattr__(name: str):
    if name == "StockAnalysisPipeline":
        return _exports.StockAnalysisPipeline
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _reload_env_file_values_preserving_overrides() -> None:
    """Refresh `.env`-managed env vars without clobbering process env overrides."""
    global _RUNTIME_ENV_FILE_KEYS

    latest_values = _read_active_env_values()
    if latest_values is None:
        return

    managed_keys = {
        key for key in latest_values
        if key not in _INITIAL_PROCESS_ENV
    }

    for key in _RUNTIME_ENV_FILE_KEYS - managed_keys:
        os.environ.pop(key, None)

    for key in managed_keys:
        os.environ[key] = latest_values[key]

    _RUNTIME_ENV_FILE_KEYS = managed_keys


def parse_arguments(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description='A股自选股智能分析系统',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
示例:
  python main.py                    # 正常运行
  python main.py --debug            # 调试模式
  python main.py --dry-run          # 仅获取数据，不进行 AI 分析
  python main.py --stocks 600519,000001  # 指定分析特定股票
  python main.py --stocks sh000016,000300.CSI,930955.CSI  # 指定分析已登记指数（sh/sz 前缀或 .CSI alias）
  python main.py --portfolio futu   # 使用 Futu 真实正股持仓（覆盖 --stocks）
  python main.py --portfolio ibkr   # 使用 IBKR Flex 查询中的真实正股持仓（覆盖 --stocks）
  python main.py --no-notify        # 不发送推送通知
  python main.py --check-notify     # 检查通知配置，不发送通知
  python main.py --single-notify    # 启用单股推送模式（每分析完一只立即推送）
  python main.py --schedule         # 启用定时任务模式
  python main.py --market-review    # 仅运行大盘复盘
  python main.py --etf-rotation     # ETF 轮动：最新信号 + 规则回测报告
        '''
    )

    parser.add_argument(
        '--debug',
        action='store_true',
        help='启用调试模式，输出详细日志'
    )

    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='仅获取数据，不进行 AI 分析'
    )

    parser.add_argument(
        '--stocks',
        type=str,
        help='指定要分析的股票代码，逗号分隔（覆盖配置文件）；支持已登记指数：sh/sz 前缀（如 sh000016）或 .CSI alias（如 000300.CSI、930955.CSI）'
    )

    parser.add_argument(
        '--portfolio',
        type=str.lower,
        choices=('futu', 'ibkr'),
        help='使用券商真实持仓作为股票列表；当前支持 futu、ibkr，并覆盖 --stocks/STOCK_LIST'
    )

    parser.add_argument(
        '--no-notify',
        action='store_true',
        help='不发送推送通知'
    )

    parser.add_argument(
        '--check-notify',
        action='store_true',
        help='只读检查通知渠道配置，不发送通知'
    )

    parser.add_argument(
        '--doctor',
        action='store_true',
        help='运行配置、模型、存储与通知全链路只读脱敏自检'
    )

    parser.add_argument(
        '--json',
        action='store_true',
        help='以 JSON 格式输出诊断结果（配合 --doctor 使用）'
    )

    parser.add_argument(
        '--single-notify',
        action='store_true',
        help='启用单股推送模式：每分析完一只股票立即推送，而不是汇总推送'
    )

    parser.add_argument(
        '--workers',
        type=int,
        default=None,
        help='并发线程数（默认使用配置值）'
    )

    parser.add_argument(
        '--schedule',
        action='store_true',
        help='启用定时任务模式，每日定时执行'
    )

    parser.add_argument(
        '--no-run-immediately',
        action='store_true',
        help='定时任务启动时不立即执行一次'
    )

    parser.add_argument(
        '--market-review',
        action='store_true',
        help='仅运行大盘复盘分析'
    )

    parser.add_argument(
        '--no-market-review',
        action='store_true',
        help='跳过大盘复盘分析'
    )

    parser.add_argument(
        '--force-run',
        action='store_true',
        help='跳过交易日检查，强制执行全量分析（Issue #373）'
    )

    parser.add_argument(
        '--webui',
        action='store_true',
        help='启动 Web 管理界面'
    )

    parser.add_argument(
        '--webui-only',
        action='store_true',
        help='仅启动 Web 服务，不执行自动分析'
    )

    parser.add_argument(
        '--serve',
        action='store_true',
        help='启动 FastAPI 后端服务（同时执行分析任务）'
    )

    parser.add_argument(
        '--serve-only',
        action='store_true',
        help='仅启动 FastAPI 后端服务，不自动执行分析'
    )

    parser.add_argument(
        '--port',
        type=int,
        default=None,
        help='FastAPI 服务端口（默认使用 WEBUI_PORT，未配置时为 8000）'
    )

    parser.add_argument(
        '--host',
        type=str,
        default=None,
        help='FastAPI 服务监听地址（默认使用 WEBUI_HOST，未配置时为 127.0.0.1）'
    )

    parser.add_argument(
        '--no-context-snapshot',
        action='store_true',
        help='不保存分析上下文快照'
    )

    # === Backtest ===
    parser.add_argument(
        '--backtest',
        action='store_true',
        help='运行回测（对历史分析结果进行评估）'
    )

    parser.add_argument(
        '--backtest-code',
        type=str,
        default=None,
        help='仅回测指定股票代码'
    )

    parser.add_argument(
        '--backtest-days',
        type=int,
        default=None,
        help='回测评估窗口（交易日数，默认使用配置）'
    )

    parser.add_argument(
        '--backtest-force',
        action='store_true',
        help='强制回测（即使已有回测结果也重新计算）'
    )

    # === ETF Rotation ===
    parser.add_argument(
        '--etf-rotation',
        action='store_true',
        help='运行 ETF 轮动：输出最新调仓信号与规则回测报告（不调用 LLM，配置见 ETF_ROTATION_*）'
    )

    return parser.parse_args(argv)


def _startup_config_warnings(config: Config, args: argparse.Namespace) -> List[str]:
    """Return startup config messages, minus those this invocation already resolves."""
    resolved_issues = set()
    if getattr(args, "stocks", None) or getattr(args, "portfolio", None):
        resolved_issues.add(
            ("STOCK_LIST", "未配置 STOCK_LIST。请设置至少一个股票代码，例如：600519,hk00700,AAPL。")
        )
    if getattr(args, "no_notify", False):
        # 该 field 是“未配置任何通知渠道”这一条告警的归属字段
        resolved_issues.add(("WECHAT_WEBHOOK_URL", "未配置通知渠道，将不发送推送通知"))
    return [
        issue.message
        for issue in config.validate_structured()
        if not any(
            issue.field == field and issue.message == message
            for field, message in resolved_issues
        )
    ]


def _compute_trading_day_filter(
    config: Config,
    args: argparse.Namespace,
    stock_codes: List[str],
) -> Tuple[List[str], Optional[str], bool]:
    """
    Compute filtered stock list and effective market review region (Issue #373).

    Returns:
        (filtered_codes, effective_region, should_skip_all)
        - effective_region None = use config default (check disabled)
        - effective_region '' = all relevant markets closed, skip market review
        - should_skip_all: skip entire run when no stocks and no market review to run
    """
    force_run = getattr(args, 'force_run', False)
    if force_run or not getattr(config, 'trading_day_check_enabled', True):
        return (stock_codes, None, False)

    from src.core.trading_calendar import (
        get_market_for_stock,
        get_open_markets_today,
        compute_effective_region,
    )

    open_markets = get_open_markets_today()
    filtered_codes = []
    for code in stock_codes:
        mkt = get_market_for_stock(code)
        if mkt is None:
            # 指数 code（如 sh000016/csi930955/930955.CSI）的 get_market_for_stock
            # 返回 None，若直接 fail-open 保留，A 股休市日指数不会被过滤，破坏
            # per-stock 交易日契约。对市场未知的 code 用 parse_analysis_target
            # 判型，已登记指数按 market=cn 参与 CN 交易日过滤；仍未知的非指数
            # code 继续 fail-open 保留。
            # STOCK_LIST keeps exchange-marked A-shares (600519.SH / SH600519 /
            # sz000001) as typed; only targets the strict parser accepts as
            # SH/SZ/BJ stocks map to market=cn. Invalid markers such as
            # 00700.SH or 600519.BJ parse as unsupported and stay fail-open,
            # so the daily-data validation still reports them. Dotless
            # invalid prefixes (SH00700 / BJ600519) still come back from the
            # parser's legacy STOCK fallback with an exchange, so the stock
            # branch also requires normalize_code's exchange validation.
            target = parse_analysis_target(code)
            if target.asset_type == ParseStatus.INDEX or (
                target.asset_type == ParseStatus.STOCK
                and target.exchange in ("SH", "SZ", "BJ")
                and normalize_code(code) is not None
            ):
                mkt = "cn"
        if mkt in open_markets or mkt is None:
            filtered_codes.append(code)

    if config.market_review_enabled and not getattr(args, 'no_market_review', False):
        effective_region = compute_effective_region(
            getattr(config, 'market_review_region', 'cn') or 'cn', open_markets
        )
    else:
        effective_region = None

    should_skip_all = (not filtered_codes) and (effective_region or '') == ''
    return (filtered_codes, effective_region, should_skip_all)


def _classify_stock_list_tokens(
    tokens: List[str],
    *,
    entry_label: str,
) -> Optional[Tuple[List[str], List[AnalysisTarget]]]:
    """Classify stock-list tokens into aligned ``(stock_codes, analysis_targets)``.

    Shared by the one-shot ``--stocks`` entry and the GitHub Actions
    ``STOCK_LIST`` entry: explicit index tokens resolve through
    ``parse_analysis_target`` and keep their index canonical, while every
    other token keeps the legacy ``resolve_index_stock_code_for_analysis``
    path. ``unsupported`` tokens (e.g. an unregistered ``.CSI``) reject the
    whole run up-front with an explicit error — provider calls are never
    reached for any token in the batch. Returns ``None`` after logging the
    rejection, so callers exit without running analysis.
    """
    targets = [parse_analysis_target(t) for t in tokens]
    unsupported = [
        (token, target.unsupported_reason or "unsupported target")
        for token, target in zip(tokens, targets)
        if target.asset_type == ParseStatus.UNSUPPORTED
    ]
    if unsupported:
        token, reason = unsupported[0]
        logger.error(
            "%s contains unsupported target %r: %s; skipping all analysis for this run.",
            entry_label,
            token,
            reason,
        )
        return None
    stock_codes = [
        t.canonical_id
        if t.asset_type == ParseStatus.INDEX
        else resolve_index_stock_code_for_analysis(raw)
        for t, raw in zip(targets, tokens)
    ]
    return stock_codes, targets


def _run_market_review_with_shared_lock(
    config: Config,
    run_market_review_func: Callable[..., Any],
    *,
    on_lock_busy: Optional[Callable[[], None]] = None,
    **kwargs: Any,
) -> Any:
    from src.core.market_review_lock import (
        release_market_review_lock,
        try_acquire_market_review_lock,
    )

    lock_token = try_acquire_market_review_lock(config)
    if lock_token is None:
        logger.warning("Market review is already running, skipping this market review")
        if on_lock_busy is not None:
            on_lock_busy()
        return None

    try:
        params = dict(kwargs)
        params.setdefault("config", config)
        return run_market_review_func(**params)
    finally:
        release_market_review_lock(lock_token)


def _is_multi_market_region(region: str) -> bool:
    normalized = str(region or "").strip().lower()
    if not normalized:
        return False
    if normalized == "both":
        return True
    parts = {item.strip() for item in normalized.split(",") if item.strip()}
    return len(parts) > 1


def _refresh_stock_index_cache_for_analysis(config: Config) -> None:
    """Best-effort stock-index refresh for CLI/scheduled analysis paths."""
    try:
        from src.services.stock_index_remote_service import (
            refresh_remote_stock_index_cache,
            settings_from_config,
        )

        result = refresh_remote_stock_index_cache(settings_from_config(config))
        if result.refreshed:
            logger.info("[stock-index] Refreshed stock index cache before analysis: %s", result.cache_path)
        elif result.error:
            logger.debug(
                "[stock-index] Pre-analysis stock index refresh incomplete, continuing with local index: %s",
                result.error,
            )
    except Exception as exc:  # noqa: BLE001 - stock index freshness must not block analysis.
        logger.warning(
            "[stock-index] Failed to refresh stock index before analysis, continuing with analysis: %s",
            exc,
        )


def _resolve_portfolio_stock_codes(args: argparse.Namespace) -> Optional[List[str]]:
    """Resolve an optional broker portfolio into the analysis stock list."""
    portfolio = str(getattr(args, "portfolio", "") or "").strip().lower()
    if not portfolio:
        return None
    if portfolio == "futu":
        from src.brokers.futu.portfolio import load_futu_stock_codes as load_stock_codes
    elif portfolio == "ibkr":
        from src.brokers.ibkr.portfolio import load_ibkr_stock_codes as load_stock_codes
    else:  # argparse prevents this for CLI callers; keep API callers safe.
        raise ValueError(f"不支持的 portfolio: {portfolio}")

    stock_codes = [
        canonical_stock_code(code)
        for code in load_stock_codes()
        if (code or "").strip()
    ]
    logger.info("portfolio=%s overrode stocks/STOCK_LIST, using %d real equity position(s)", portfolio, len(stock_codes))
    return stock_codes


_PORTFOLIO_DISPLAY_NAMES = {"futu": "Futu", "ibkr": "IBKR"}


def _portfolio_display_name(args: argparse.Namespace) -> str:
    portfolio = str(getattr(args, "portfolio", "") or "").strip().lower()
    return _PORTFOLIO_DISPLAY_NAMES.get(portfolio, portfolio or "券商")


def _resolve_gate_expected_stock_codes(
    config: Config,
    args: argparse.Namespace,
    *,
    stock_codes: Optional[List[str]] = None,
) -> Tuple[Optional[List[str]], Optional[str], Optional[str]]:
    """Resolve the startup dedup gate's expected list like the run entry.

    Mirrors ``run_full_analysis``' real target resolution (Futu portfolio
    first, then the ``STOCK_LIST`` .env hot-reload, then the trading-day
    filter) so the skip decision uses what THIS startup would actually
    analyze instead of a possibly stale ``config.stock_list`` snapshot
    (second-round review blockers OR-COR-e59aed48 / OR-COR-c4971c31).

    The result is a snapshot taken at gate time: if the portfolio or the
    .env watchlist changes strictly after this resolution but before the
    run re-resolves them, the gate may miss that and a new target waits
    for the next scheduled run. The drift direction still never skips a
    run that would cover more than recorded (fail-open), and the residual
    race window is a single task invocation.

    Returns ``(expected_codes, market_review_region, fail_open_reason)``.
    ``market_review_region`` is the region this startup's run would review
    (enabled, not ``--no-market-review``, and the trading-day filter left a
    review region open; resolved like ``run_full_analysis``), or None when
    no review is due, so the gate can tell whether the marker run covered it.

    - Portfolio mode: the trading-day-filtered live position codes. An
      empty filtered list (no positions / no open market) can never prove
      coverage, so it returns a fail-open reason instead — the run itself
      decides downstream, the gate never skips on it.
    - Non-portfolio mode: mirrors the run's refresh condition verbatim
      (``stock_codes is None`` on the schedule path; the refresh is
      idempotent on the same config object the run reuses) and keeps the
      existing semantics for an empty config watchlist (pure-review dedup).
    - Any resolution failure fails open too: ``None`` expected codes plus a
      reason string for the gate log. Never miss a run outranks never
      re-run.
    """
    def _due_review_region(effective_region: Optional[str]) -> Optional[str]:
        if not (
            getattr(config, "market_review_enabled", False)
            and not getattr(args, "no_market_review", False)
        ):
            return None
        region = (
            effective_region
            if effective_region is not None
            else (getattr(config, "market_review_region", "cn") or "cn")
        )
        return region or None

    try:
        portfolio_stock_codes = _resolve_portfolio_stock_codes(args)
        if portfolio_stock_codes is not None:
            filtered_codes, effective_region, _ = _compute_trading_day_filter(
                config, args, portfolio_stock_codes
            )
            if not filtered_codes:
                return (None, None, "portfolio mode resolved no tradable targets")
            return (filtered_codes, _due_review_region(effective_region), None)

        # Issue #529: keep this condition verbatim-identical to
        # run_full_analysis — hot-reload STOCK_LIST from .env before a
        # config-list run. The gate and the run share the same config
        # object, so this refresh converges to what the run would do anyway.
        if stock_codes is None:
            config.refresh_stock_list()
        effective_codes = (
            stock_codes
            if stock_codes is not None
            else getattr(config, "stock_list", None) or []
        )
        filtered_codes, effective_region, _ = _compute_trading_day_filter(
            config, args, effective_codes
        )
        return (filtered_codes, _due_review_region(effective_region), None)
    except Exception as exc:  # noqa: BLE001 - the gate must never block a run
        return (None, None, f"target resolution failed: {exc}")


def _prime_daily_market_context(
    config: Config,
    pipeline: Any,
    *,
    region: str,
    no_market_review: bool,
    allow_generate: bool,
    force_refresh: bool = False,
    target_date: Optional[date] = None,
    return_full_report: bool = False,
    require_current_query_match: bool = False,
) -> Union[str, Tuple[str, str]]:
    """Load/reuse the run's market context, avoiding unbounded background generation."""
    if no_market_review or not region:
        return ("", "") if return_full_report else ""

    from src.services.daily_market_context import DailyMarketContextService

    if not _is_multi_market_region(region):
        service = getattr(pipeline, "_daily_market_context_service", None)
        if service is None:
            service = DailyMarketContextService(db_manager=pipeline.db)
            pipeline._daily_market_context_service = service
    else:
        service = DailyMarketContextService(db_manager=pipeline.db)

    get_context_kwargs = {
        "region": region,
        "config": config,
        "notifier": pipeline.notifier,
        "analyzer": pipeline.analyzer,
        "search_service": pipeline.search_service,
        "force_refresh": force_refresh,
        "allow_generate": allow_generate,
        "persist_market_review_history": False,
        "target_date": target_date,
        "require_query_id_match": require_current_query_match,
    }
    current_query_id = getattr(pipeline, "query_id", None)
    if isinstance(current_query_id, str) and current_query_id.strip():
        get_context_kwargs["current_query_id"] = current_query_id

    context = service.get_context(**get_context_kwargs)
    if context is None:
        return ("", "") if return_full_report else ""

    # Runtime context generation is preload-only and must not replace the full
    # market review run, except the query-scoped fallback after that run fails.
    if context.source != "analysis_history" and not (
        require_current_query_match and context.source == "market_review_runtime"
    ):
        return ("", "") if return_full_report else ""

    try:
        setattr(pipeline, "_last_primed_market_context", context)
    except Exception:
        pass

    summary = str(getattr(context, "summary", ""))
    full_report = str(getattr(context, "full_report", "") or "")
    if return_full_report:
        return summary, full_report
    return summary


def _notifier_send_supports_viewmodel(notifier: Any) -> bool:
    try:
        import inspect as _inspect

        param = _inspect.signature(notifier.send).parameters.get("viewmodel")
    except (AttributeError, TypeError, ValueError):
        return False
    return param is not None and param.kind in (
        _inspect.Parameter.POSITIONAL_OR_KEYWORD,
        _inspect.Parameter.KEYWORD_ONLY,
    )


def _resolve_market_review_viewmodel(
    config: Config,
    *,
    pipeline: Any,
    review_result: Any,
    market_report: str,
    region: str = "",
    target_date: Optional[date] = None,
) -> Optional[Any]:
    """Recover or build a structured ``MarketReviewViewModel`` for standalone/merged pushes."""
    if not str(market_report or "").strip():
        return None

    from dataclasses import replace as _replace
    from src.core.market_review import build_market_review_viewmodel_from_context
    from src.services.daily_market_context import DailyMarketContext, DailyMarketContextService
    from src.services.report_viewmodel import MarketReviewViewModel

    report_lang = getattr(config, "report_language", "zh")

    direct_vm = getattr(review_result, "viewmodel", None)
    if isinstance(direct_vm, MarketReviewViewModel):
        return direct_vm

    notifier = getattr(pipeline, "notifier", None)
    stashed_vm = getattr(notifier, "_last_market_review_viewmodel", None)
    if isinstance(stashed_vm, MarketReviewViewModel):
        if stashed_vm.summary_markdown != market_report:
            return _replace(stashed_vm, summary_markdown=market_report, markdown_fallback=market_report)
        return stashed_vm

    ctx = getattr(pipeline, "_last_primed_market_context", None)
    if not isinstance(ctx, DailyMarketContext):
        svc = getattr(pipeline, "_daily_market_context_service", None)
        if isinstance(svc, DailyMarketContextService):
            norm_region = str(region or "cn").strip().lower()
            for cached_ctx in reversed(list(getattr(svc, "_cache", {}).values())):
                if isinstance(cached_ctx, DailyMarketContext) and cached_ctx.region == norm_region:
                    ctx = cached_ctx
                    break
    if isinstance(ctx, DailyMarketContext):
        return ctx.resolve_viewmodel(
            report_markdown=market_report,
            report_language=report_lang,
        )

    return build_market_review_viewmodel_from_context(
        report_markdown=market_report,
        report_language=report_lang,
        report_date=target_date.isoformat() if isinstance(target_date, date) else None,
    )


def _can_reuse_market_context_for_review(summary: str, region: str) -> bool:
    if not summary:
        return False
    normalized = str(region or "").strip().lower()
    if normalized == "both":
        return False
    parts = {item.strip() for item in normalized.split(",") if item.strip()}
    return len(parts) <= 1


def _resolve_daily_market_context_market(market: str, normalized_region: str) -> str:
    if "," not in normalized_region:
        return market
    parts = [item.strip() for item in normalized_region.split(",") if item.strip()]
    if parts and all(item in {"jp", "kr", "tw", "au"} for item in parts):
        return parts[0]
    return market


def _resolve_daily_market_context_target_date(
    region: str,
    current_time: datetime,
) -> date:
    normalized_region = str(region or "cn").strip().lower()
    market = normalized_region if normalized_region in {"cn", "hk", "us", "jp", "kr", "tw", "au"} else "cn"

    from src.core.trading_calendar import get_effective_trading_date

    return get_effective_trading_date(
        _resolve_daily_market_context_market(market, normalized_region),
        current_time=current_time,
    )


def _market_review_report_text(review_result: Any) -> str:
    if review_result is None:
        return ""
    report = getattr(review_result, "report", None)
    if isinstance(report, str):
        return report
    return review_result if isinstance(review_result, str) else ""


def _save_reused_market_review_report(
    notifier: Any,
    market_report: str,
    *,
    config: Config,
    trigger_source: str,
    region: str,
) -> None:
    body = str(market_report or "").strip()
    if not body:
        return
    title = (
        "# 🎯 Market Review"
        if str(getattr(config, "report_language", "zh")).strip().lower() == "en"
        else "# 🎯 大盘复盘"
    )
    if not any(body.startswith(item) for item in ("# 🎯 大盘复盘", "# 🎯 Market Review")):
        body = f"{title}\n\n{body}"
    try:
        date_str = datetime.now().strftime('%Y%m%d')
        report_filename = f"market_review_{date_str}.md"
        filepath = notifier.save_report_to_file(body, report_filename)
        logger.info(
            "[MarketReview] component=market_review action=save_reused_report "
            "trigger_source=%s region=%s path=%s",
            trigger_source,
            region,
            filepath,
        )
    except Exception as exc:
        logger.warning("Failed to save market review report from reused market context: %s", exc)


def _run_auto_backtest(config: Config) -> None:
    """Run the independently configured auto-backtest without failing analysis."""

    try:
        if not getattr(config, 'backtest_enabled', False):
            return

        from src.services.backtest_service import BacktestService

        logger.info("Starting auto-backtest...")
        service = BacktestService()
        stats = service.run_backtest(
            force=False,
            eval_window_days=getattr(config, 'backtest_eval_window_days', 10),
            min_age_days=getattr(config, 'backtest_min_age_days', 14),
            limit=200,
        )
        logger.info(
            f"Auto-backtest completed: processed={stats.get('processed')} "
            f"saved={stats.get('saved')} completed={stats.get('completed')} "
            f"insufficient={stats.get('insufficient')} errors={stats.get('errors')}"
        )
    except Exception as exc:
        logger.warning(f"Auto-backtest failed (ignored): {exc}")


def _all_stock_targets_succeeded(
    stock_codes: Optional[List[str]],
    results: List[Any],
) -> bool:
    """Return True only when every requested stock target produced a result.

    ``StockAnalysisPipeline.run`` returns just the successful results, so
    run completeness is "every requested code shows up in the results".
    Both sides normalize to ``str(code)`` — exactly the normalization the
    run marker's ``stock_codes`` field uses — and order/duplicates are
    ignored. An empty target list is a vacuous success (pure-review
    deployments keep their same-day dedup). Market-review completeness is
    deliberately NOT part of this check: a failing review must never
    resurrect the restart loop the dedup gate fixes (the daily run
    backfills it).
    """
    try:
        requested = {str(code) for code in (stock_codes or [])}
        produced = {
            str(getattr(result, "code", "")) for result in (results or [])
        }
        return requested.issubset(produced)
    except Exception:  # pragma: no cover - defensive: a bookkeeping error
        # must never break the analysis run; not recording the marker just
        # makes the next startup re-run (fail-open).
        return False


def run_full_analysis(
    config: Config,
    args: argparse.Namespace,
    stock_codes: Optional[List[str]] = None,
    *,
    raise_errors: bool = False,
    analysis_targets: Optional[List[AnalysisTarget]] = None,
    refresh_watchlist: bool = True,
) -> bool:
    """
    执行完整的分析流程（个股 + 大盘复盘）

    这是定时任务调用的主函数。券商（Futu / IBKR）持仓解析失败始终传播给调用方；
    ``raise_errors`` 只控制持仓解析成功后的分析流程异常语义。
    ``analysis_targets`` 与 ``stock_codes`` 对齐，携带结构化分析目标
    （指数目标用于推导 market=cn 与能力矩阵）。
    ``refresh_watchlist=False`` 仅用于已原子认领的定时快照，避免认领后再次热更新。
    """
    # Capture the entry-level stock list for the run-marker scope: the local
    # ``stock_codes`` variable is later replaced by the trading-day filter and
    # Futu positions, so it must never feed the dedup decision (the marker
    # fingerprint always comes from config.stock_list on both sides).
    entry_stock_codes = stock_codes
    # Portfolio resolution is its own CLI contract boundary. A broker import
    # failure must reach the one-shot caller, while all later work keeps the
    # existing run_full_analysis return-value semantics.
    portfolio_stock_codes = _resolve_portfolio_stock_codes(args)
    portfolio_is_empty = portfolio_stock_codes == []
    market_review_requested = (
        getattr(config, 'market_review_enabled', False)
        and not getattr(args, 'no_market_review', False)
    )
    broker_name = _portfolio_display_name(args)
    if portfolio_is_empty and not market_review_requested:
        logger.info(
            "No eligible %s positions in live account, "
            "skipping stock analysis and market review for this run.",
            broker_name,
        )
        _run_auto_backtest(config)
        return True

    # Import pipeline modules outside the broad try/except so that import-time
    # failures propagate to the caller instead of being silently swallowed.
    from src.core.market_review import run_market_review
    from src.core.pipeline import StockAnalysisPipeline

    global _LAST_ANALYSIS_FAILURE_REASON
    _LAST_ANALYSIS_FAILURE_REASON = None

    def _return_with_auto_backtest(result: bool) -> bool:
        _run_auto_backtest(config)
        return result

    try:
        _refresh_stock_index_cache_for_analysis(config)
        if portfolio_stock_codes is not None:
            stock_codes = portfolio_stock_codes
            analysis_targets = None

        # Issue #529: Hot-reload STOCK_LIST from .env on each scheduled run
        if stock_codes is None and portfolio_stock_codes is None and refresh_watchlist:
            config.refresh_stock_list()

        using_config_stock_list = stock_codes is None and portfolio_stock_codes is None
        effective_codes = stock_codes if stock_codes is not None else config.stock_list
        # Fail fast on an empty persisted watchlist before trading-day filtering.
        # Otherwise should_skip=True would mask the configuration error as success.
        if (
            not getattr(args, "dry_run", False)
            and using_config_stock_list
            and not effective_codes
            and not market_review_requested
        ):
            _LAST_ANALYSIS_FAILURE_REASON = "empty_stock_list"
            logger.error(
                "No report generated in this run: STOCK_LIST is empty and market review is disabled."
            )
            return _return_with_auto_backtest(False)

        # Issue #373: Trading day filter (per-stock, per-market)
        filtered_codes, effective_region, should_skip = _compute_trading_day_filter(
            config, args, effective_codes
        )
        if should_skip:
            if portfolio_is_empty:
                logger.info(
                    "No eligible %s positions in live account; "
                    "no stock analysis or market review needed, skipping run.",
                    broker_name,
                )
            else:
                logger.info(
                    "All relevant markets are closed today, skipping run. "
                    "Use --force-run to force execution."
                )
            return True
        if set(filtered_codes) != set(effective_codes):
            skipped = set(effective_codes) - set(filtered_codes)
            logger.info("Skipped closed-market stocks today: %s", skipped)
        if analysis_targets is not None:
            if len(analysis_targets) != len(effective_codes):
                raise ValueError("analysis_targets must align with stock_codes")
            remaining_pairs = list(zip(effective_codes, analysis_targets))
            filtered_targets = []
            for filtered_code in filtered_codes:
                for index, (code, target) in enumerate(remaining_pairs):
                    if code == filtered_code:
                        filtered_targets.append(target)
                        remaining_pairs.pop(index)
                        break
            analysis_targets = filtered_targets
        stock_codes = filtered_codes
        skip_futu_stock_analysis = (
            portfolio_stock_codes is not None and not stock_codes
        )

        # 命令行参数 --single-notify 覆盖配置（#55）
        if getattr(args, 'single_notify', False):
            config.single_stock_notify = True

        # Issue #190: 个股与大盘复盘合并推送
        merge_notification = (
            getattr(config, 'merge_email_notification', False)
            and config.market_review_enabled
            and not getattr(args, 'no_market_review', False)
            and not config.single_stock_notify
        )

        # 创建调度器
        save_context_snapshot = None
        if getattr(args, 'no_context_snapshot', False):
            save_context_snapshot = False
        query_id = uuid.uuid4().hex
        market_review_region = (
            effective_region
            if effective_region is not None
            else (getattr(config, 'market_review_region', 'cn') or 'cn')
        )
        should_run_market_review = (
            config.market_review_enabled
            and not args.no_market_review
            and (market_review_region or '') != ''
        )
        if (
            not getattr(args, "dry_run", False)
            and not stock_codes
            and using_config_stock_list
            and not should_run_market_review
        ):
            _LAST_ANALYSIS_FAILURE_REASON = "empty_stock_list"
            logger.error(
                "No report generated in this run: STOCK_LIST is empty and market review is disabled."
            )
            return _return_with_auto_backtest(False)
        should_use_daily_market_context = (
            should_run_market_review
            and getattr(config, 'daily_market_context_enabled', True)
        )
        analysis_reference_time = datetime.now(timezone.utc)
        daily_market_context_target_date = None
        if should_use_daily_market_context:
            daily_market_context_target_date = _resolve_daily_market_context_target_date(
                market_review_region,
                analysis_reference_time,
            )
        market_report = ""
        market_context_summary = ""
        market_context_full_report = ""
        market_context_generated_during_stock = False
        pipeline = StockAnalysisPipeline(
            config=config,
            max_workers=args.workers,
            query_id=query_id,
            query_source="cli",
            save_context_snapshot=save_context_snapshot,
            daily_market_context_enabled=should_use_daily_market_context,
            daily_market_context_allow_generate=should_use_daily_market_context,
        )
        if should_use_daily_market_context:
            # Prompt-side context can reuse historical summaries, while full-merge
            # content must avoid silently reusing unrelated historical reports.
            _prime_daily_market_context(
                config,
                pipeline=pipeline,
                region=market_review_region,
                no_market_review=args.no_market_review,
                allow_generate=False,
                target_date=daily_market_context_target_date,
                return_full_report=False,
            )
            (
                market_context_summary,
                market_context_full_report,
            ) = _prime_daily_market_context(
                config,
                pipeline=pipeline,
                region=market_review_region,
                no_market_review=args.no_market_review,
                allow_generate=False,
                target_date=daily_market_context_target_date,
                return_full_report=True,
                require_current_query_match=True,
            )

        # 1. 运行个股分析
        if skip_futu_stock_analysis:
            if portfolio_is_empty:
                logger.info("No eligible %s positions in live account, skipping stock analysis.", broker_name)
            else:
                logger.info("No %s positions left to analyze after trading-day filter, skipping stock analysis.", broker_name)
            results = []
        else:
            results = pipeline.run(
                stock_codes=stock_codes,
                dry_run=args.dry_run,
                send_notification=not args.no_notify,
                merge_notification=merge_notification,
                current_time=analysis_reference_time,
                analysis_targets=analysis_targets,
            )

        if should_use_daily_market_context and not market_context_summary:
            (
                market_context_summary,
                market_context_full_report,
            ) = _prime_daily_market_context(
                config,
                pipeline=pipeline,
                region=market_review_region,
                no_market_review=args.no_market_review,
                allow_generate=False,
                target_date=daily_market_context_target_date,
                return_full_report=True,
                require_current_query_match=True,
            )
            market_context_generated_during_stock = bool(market_context_summary)

        # Issue #128: 分析间隔 - 在个股分析和大盘分析之间添加延迟
        analysis_delay = getattr(config, 'analysis_delay', 0)

        # 2. 运行大盘复盘（如果启用且不是仅个股模式）
        review_result = None
        market_review_skipped_by_lock = False
        if should_run_market_review:
            schedule_mode = bool(
                getattr(args, 'schedule', False)
                or getattr(config, 'schedule_enabled', False)
            )
            review_trigger_source = "schedule" if schedule_mode else "cli"
            can_reuse_market_context = (
                _can_reuse_market_context_for_review(
                    market_context_summary,
                    market_review_region,
                )
                if should_use_daily_market_context
                else False
            )

            can_skip_market_review = (
                (merge_notification or market_context_generated_during_stock)
                and can_reuse_market_context
                and bool(market_context_full_report or market_context_summary)
            )
            if can_skip_market_review:
                market_report = market_context_full_report or market_context_summary
                logger.info(
                    "Market review context is reusable, "
                    "skipping duplicate market review and reusing context content."
                )
                _save_reused_market_review_report(
                    pipeline.notifier,
                    market_report,
                    config=config,
                    trigger_source=review_trigger_source,
                    region=market_review_region,
                )
                if (
                    market_context_generated_during_stock
                    and not merge_notification
                    and not args.no_notify
                    and pipeline.notifier.is_available()
                ):
                    reused_market_content = f"# 📈 大盘复盘\n\n{market_report}"
                    reused_send_kwargs: Dict[str, Any] = {
                        "email_send_to_all": True,
                        "route_type": "report",
                    }
                    if _notifier_send_supports_viewmodel(pipeline.notifier):
                        try:
                            reused_vm = _resolve_market_review_viewmodel(
                                config,
                                pipeline=pipeline,
                                review_result=None,
                                market_report=reused_market_content,
                                region=market_review_region,
                                target_date=daily_market_context_target_date,
                            )
                            if reused_vm is not None:
                                reused_send_kwargs["viewmodel"] = reused_vm
                        except Exception as vm_exc:
                            logger.warning(
                                "Failed to build reused market review ViewModel; falling back to Markdown: %s",
                                vm_exc,
                            )
                    if pipeline.notifier.send(
                        reused_market_content,
                        **reused_send_kwargs,
                    ):
                        logger.info("Sent market review notification using reused market context")
                    else:
                        logger.warning("Failed to send market review notification using reused market context")

            review_result = None
            market_review_skipped_by_lock = False
            if not can_skip_market_review:
                if analysis_delay > 0:
                    logger.info(
                        f"Waiting {analysis_delay}s before running market review (to avoid API rate limits)..."
                    )
                    time.sleep(analysis_delay)

                def _mark_market_review_lock_busy() -> None:
                    nonlocal market_review_skipped_by_lock
                    market_review_skipped_by_lock = True

                review_result = _run_market_review_with_shared_lock(
                    config,
                    run_market_review,
                    on_lock_busy=_mark_market_review_lock_busy,
                    notifier=pipeline.notifier,
                    analyzer=pipeline.analyzer,
                    search_service=pipeline.search_service,
                    send_notification=not args.no_notify,
                    merge_notification=merge_notification,
                    override_region=market_review_region,
                    query_id=query_id,
                    trigger_source=review_trigger_source,
                )
                # 如果复盘仍未执行成功，再做一次复用历史/缓存读取（防止与并发运行竞态）。
                if not review_result and should_use_daily_market_context:
                    (
                        market_context_summary,
                        market_context_full_report,
                    ) = _prime_daily_market_context(
                        config,
                        pipeline=pipeline,
                        region=market_review_region,
                        no_market_review=args.no_market_review,
                        allow_generate=False,
                        target_date=daily_market_context_target_date,
                        return_full_report=True,
                        require_current_query_match=True,
                    )
                    can_reuse_market_context = _can_reuse_market_context_for_review(
                        market_context_summary,
                        market_review_region,
                    )
                elif not review_result:
                    can_reuse_market_context = False

            # 如果有结果，赋值给 market_report 用于后续飞书文档生成
            if review_result:
                market_report = _market_review_report_text(review_result)
            elif can_reuse_market_context:
                market_report = market_context_full_report or market_context_summary

        expected_stock_report = (
            not getattr(args, "dry_run", False)
            and bool(stock_codes)
            and not skip_futu_stock_analysis
        )
        deferred_failure_result = None
        if expected_stock_report and results and not getattr(
            pipeline, "_last_local_report_path", None
        ):
            _LAST_ANALYSIS_FAILURE_REASON = "report_save_failed"
            save_error = getattr(pipeline, "_last_local_report_error", None) or "unknown error"
            logger.error(
                "Stock analysis results were generated, but failed to save summary report; "
                "no local report file created: %s",
                save_error,
            )
            deferred_failure_result = False
        expected_market_report = (
            not getattr(args, "dry_run", False)
            and should_run_market_review
        )
        if (expected_stock_report or expected_market_report) and not results and not market_report:
            _LAST_ANALYSIS_FAILURE_REASON = "no_report"
            logger.error(
                "No report generated in this run: "
                "neither expected stock analysis nor market review produced results. "
                "Check earlier data, LLM channel and timeout errors."
            )
            return _return_with_auto_backtest(False)

        # A successful (or reused) review must not mask a failed stock batch.
        # Defer failure so the review is still delivered and auto-backtest runs.
        if expected_stock_report and not results:
            _LAST_ANALYSIS_FAILURE_REASON = "stock_analysis_failed"
            logger.error(
                "Stock analysis produced no results for %d requested targets despite an available market review. "
                "Check earlier data, LLM channel and timeout errors.",
                len(stock_codes),
            )
            deferred_failure_result = False
        elif expected_stock_report and len(results) < len(stock_codes):
            logger.warning("Partial stock analysis: %d of %d targets succeeded.", len(results), len(stock_codes))

        # Issue #190: 合并推送（个股+大盘复盘）
        if merge_notification and (results or market_report) and not args.no_notify:
            parts = []
            if market_report:
                parts.append(f"# 📈 大盘复盘\n\n{market_report}")
            if results:
                dashboard_content = pipeline.notifier.generate_aggregate_report(
                    results,
                    getattr(config, 'report_type', 'simple'),
                )
                parts.append(f"# 🚀 个股决策仪表盘\n\n{dashboard_content}")
            if parts:
                combined_content = "\n\n---\n\n".join(parts)
                if pipeline.notifier.is_available():
                    merged_send_kwargs: Dict[str, Any] = {
                        "email_send_to_all": True,
                        "route_type": "report",
                    }
                    supports_vm = _notifier_send_supports_viewmodel(pipeline.notifier)
                    if supports_vm:
                        market_review_vm = None
                        if market_report:
                            try:
                                market_review_vm = _resolve_market_review_viewmodel(
                                    config,
                                    pipeline=pipeline,
                                    review_result=review_result,
                                    market_report=market_report,
                                    region=market_review_region,
                                    target_date=daily_market_context_target_date,
                                )
                            except Exception as mr_vm_exc:
                                logger.warning(
                                    "Failed to resolve market review ViewModel for merged push: %s",
                                    mr_vm_exc,
                                )
                        if results:
                            # Attach merged ViewModel when market_report is absent or backed by a MarketReviewViewModel.
                            vm_builder = getattr(pipeline.notifier, "build_report_viewmodel", None)
                            if callable(vm_builder) and (not market_report or market_review_vm is not None):
                                try:
                                    report_type_val = str(getattr(config, "report_type", "simple") or "simple").lower()
                                    merged_send_kwargs["viewmodel"] = vm_builder(
                                        results,
                                        summary_only=bool(
                                            getattr(pipeline.notifier, "_report_summary_only", False)
                                            or report_type_val == "brief"
                                        ),
                                        markdown_fallback=combined_content,
                                        market_review=market_review_vm,
                                    )
                                except Exception as vm_exc:
                                    logger.warning(
                                        "Failed to build merged report ViewModel; falling back to Markdown: %s",
                                        vm_exc,
                                    )
                        elif market_review_vm is not None:
                            merged_send_kwargs["viewmodel"] = market_review_vm
                    if pipeline.notifier.send(combined_content, **merged_send_kwargs):
                        logger.info("Sent merged notification (stocks + market review)")
                    else:
                        logger.warning("Failed to send merged notification")

        # 输出摘要
        if results:
            logger.info("\n===== Analysis Results Summary =====")
            for r in sorted(results, key=lambda x: x.sentiment_score, reverse=True):
                emoji = r.get_emoji()
                logger.info(
                    f"{emoji} {r.name}({r.code}): {r.operation_advice} | "
                    f"Score {r.sentiment_score} | {r.trend_prediction}"
                )

        logger.info("\nTask execution completed")

        # === 新增：生成飞书云文档 ===
        try:
            from src.feishu_doc import FeishuDocManager

            feishu_doc = FeishuDocManager()
            if feishu_doc.is_configured() and (results or market_report):
                logger.info("Creating Feishu cloud doc...")

                # 1. 准备标题 "01-01 13:01大盘复盘"
                tz_cn = timezone(timedelta(hours=8))
                now = datetime.now(tz_cn)
                doc_title = f"{now.strftime('%Y-%m-%d %H:%M')} 大盘复盘"

                # 2. 准备内容 (拼接个股分析和大盘复盘)
                full_content = ""

                # 添加大盘复盘内容（如果有）
                if market_report:
                    full_content += f"# 📈 大盘复盘\n\n{market_report}\n\n---\n\n"

                # 添加个股决策仪表盘（使用 NotificationService 生成，按 report_type 分支）
                if results:
                    dashboard_content = pipeline.notifier.generate_aggregate_report(
                        results,
                        getattr(config, 'report_type', 'simple'),
                    )
                    full_content += f"# 🚀 个股决策仪表盘\n\n{dashboard_content}"

                # 3. 创建文档
                doc_url = feishu_doc.create_daily_doc(doc_title, full_content)
                if doc_url:
                    logger.info(f"Feishu cloud doc created successfully: {doc_url}")
                    # 可选：将文档链接也推送到群里
                    if not args.no_notify:
                        pipeline.notifier.send(
                            f"[{now.strftime('%Y-%m-%d %H:%M')}] 复盘文档创建成功: {doc_url}",
                            route_type="report",
                        )

        except Exception as e:
            logger.error(f"Failed to generate Feishu doc: {e}")

        final_result = (
            deferred_failure_result
            if deferred_failure_result is not None
            else True
        )
        # Startup daily dedup bookkeeping: only a genuinely successful AND
        # complete run records the marker — every requested stock target
        # must have produced a result (pipeline.run returns just the
        # successes, so partial failures shrink ``results``). Skip paths,
        # failures and partial-failure rounds must not record, otherwise a
        # restart would wrongly dedup away the missing stocks. The scope
        # reflects the entry-level stock list; the covered ``stock_codes``
        # are written verbatim (str(code), same normalization as the
        # completeness check); the stock-list fingerprint stays an
        # observability field computed inside the marker module. The market
        # review fields record the post trading-day filter decision and its
        # effective region, so a review the filter dropped is not recorded
        # as requested.
        if (
            final_result is True
            and _all_stock_targets_succeeded(stock_codes, results)
            and not getattr(args, "dry_run", False)
        ):
            # If the shared market review lock was busy and no reused report
            # satisfied this region, do not mark this region as covered so a
            # later startup can still run the missed market review.
            marker_market_review_requested = should_run_market_review and not (
                market_review_skipped_by_lock and not market_report
            )
            record_analysis_run_marker(
                config,
                scope="subset" if entry_stock_codes is not None else "full",
                stock_codes=stock_codes,
                market_review_requested=marker_market_review_requested,
                market_review_completed=(
                    bool(market_report) if marker_market_review_requested else None
                ),
                market_review_region=(
                    market_review_region if marker_market_review_requested else None
                ),
                args=args,
            )
        return _return_with_auto_backtest(final_result)

    except Exception as e:
        if _LAST_ANALYSIS_FAILURE_REASON is None:
            _LAST_ANALYSIS_FAILURE_REASON = "runtime_error"
        logger.exception(f"Analysis pipeline execution failed: {e}")
        if raise_errors:
            raise
        return False


def run_scheduled_analysis(
    config: Config,
    args: argparse.Namespace,
    stock_codes: Optional[List[str]] = None,
) -> bool:
    """Run scheduled analysis with failures propagated to the scheduler."""
    scheduled_for = getattr(args, "_scheduled_for", None)
    if scheduled_for is None:
        return run_full_analysis(config, args, stock_codes, raise_errors=True)

    from src.services.scheduled_analysis_claim import run_claimed_scheduled_analysis

    return run_claimed_scheduled_analysis(
        config, args, scheduled_for,
        lambda snapshot: run_full_analysis(
            snapshot, args, stock_codes, raise_errors=True, refresh_watchlist=False,
        ),
    )


def _run_analysis_with_runtime_scheduler_lock(
    config: Config,
    args: argparse.Namespace,
    stock_codes: Optional[List[str]] = None,
    analysis_targets: Optional[List[AnalysisTarget]] = None,
) -> bool:
    from src.services.runtime_scheduler import run_with_global_analysis_lock

    task_result: Dict[str, bool] = {"ok": True}

    def _locked_task_runner(
        locked_config: Config,
        locked_args: argparse.Namespace,
        locked_stock_codes: Optional[List[str]] = None,
    ) -> bool:
        if analysis_targets is None:
            result = run_full_analysis(locked_config, locked_args, locked_stock_codes)
        else:
            result = run_full_analysis(
                locked_config,
                locked_args,
                locked_stock_codes,
                analysis_targets=analysis_targets,
            )
        task_result["ok"] = bool(result)
        return task_result["ok"]

    # Keep startup/triggered analysis in sync with API runtime scheduler and
    # run-now entrypoint. Blocking is expected here because startup paths should
    # wait for an in-flight job before returning a response.
    lock_acquired = run_with_global_analysis_lock(
        task_runner=_locked_task_runner,
        config=config,
        args=args,
        stock_codes=stock_codes,
        blocking=True,
    )
    return bool(lock_acquired and task_result["ok"])


_ADDRESS_IN_USE_ERRNOS: frozenset[int] = frozenset(
    code
    for code in (
        getattr(errno, "EADDRINUSE", None),
        getattr(errno, "WSAEADDRINUSE", None),
        48,
        98,
        10048,
    )
    if isinstance(code, int)
)

_SKIPPABLE_MULTI_TARGET_BIND_ERRNOS: frozenset[int] = frozenset(
    code
    for code in (
        getattr(errno, "EADDRNOTAVAIL", None),
        getattr(errno, "WSAEADDRNOTAVAIL", None),
        getattr(errno, "EAFNOSUPPORT", None),
        getattr(errno, "WSAEAFNOSUPPORT", None),
        getattr(errno, "EPROTONOSUPPORT", None),
        getattr(errno, "WSAEPROTONOSUPPORT", None),
        47,
        49,
        93,
        97,
        99,
        10043,
        10047,
        10049,
    )
    if isinstance(code, int)
)


def _has_local_tcp_conflict(host: str, port: int, bind_target: tuple | None) -> bool:
    """Confirm a listener or an exclusive wildcard bind without contacting remote hosts."""
    import ipaddress

    if not port:
        return False
    if bind_target is not None:
        targets = [bind_target]
    else:
        try:
            infos = socket.getaddrinfo(host or None, port, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE)
        except OSError:
            return False
        targets = [(family, address) for family, _, _, _, address in infos]
    for family, address in targets:
        ip = ipaddress.ip_address(address[0])
        if ip.is_unspecified:
            address = ("::1" if ip.version == 6 else "127.0.0.1", port)
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if not (ip.is_loopback or ip.is_unspecified):
                    # Verify ownership of this exact address on an ephemeral port.
                    # Keep the IPv6 scope ID and connect without resolving again.
                    probe.bind((address[0], 0, *address[2:]))
                try:
                    probe.connect(address)
                    return True
                except OSError:
                    pass
        except OSError:
            continue
        # On Winsock an exclusive wildcard bind rejects a specific bind with
        # WSAEACCES even before listen(). A matching wildcard bind gives
        # WSAEADDRINUSE instead. Never listen or enable address reuse here.
        if sys.platform == "win32" and not ip.is_unspecified:
            wildcard = "::" if family == socket.AF_INET6 else "0.0.0.0"
            try:
                with socket.socket(family, socket.SOCK_STREAM) as check:
                    if family == socket.AF_INET6:
                        check.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    check.bind((wildcard, port))
            except OSError as exc:
                if (getattr(exc, "winerror", None) or exc.errno) in _ADDRESS_IN_USE_ERRNOS:
                    return True
    return False


def _is_address_in_use_error(
    exc: BaseException, host: str = "", port: int = 0, *, bind_target: tuple | None = None
) -> bool:
    """Return True only when ``exc`` represents an address/port-in-use bind conflict."""
    if not isinstance(exc, OSError) or isinstance(exc, (socket.gaierror, socket.herror)):
        return False
    winerror = getattr(exc, "winerror", None)
    code = winerror if isinstance(winerror, int) else exc.errno
    # Winsock may report an exclusive wildcard listener as WSAEACCES. asyncio
    # can rewrap this as errno 13. A policy denial alone must never cause retries.
    if code == 10013 or (sys.platform == "win32" and code == errno.EACCES):
        return _has_local_tcp_conflict(host, port, bind_target)
    if isinstance(code, int):
        return code in _ADDRESS_IN_USE_ERRNOS
    message = str(exc).lower()
    return (
        "address already in use" in message
        or "eaddrinuse" in message
        or "only one usage of each socket address" in message
    )


def _is_skippable_multi_target_bind_error(exc: BaseException) -> bool:
    """Return True when one resolved family/address is unavailable on a multi-address host."""
    if (
        not isinstance(exc, OSError)
        or isinstance(exc, (socket.gaierror, socket.herror))
        or _is_address_in_use_error(exc)
    ):
        return False
    winerror = getattr(exc, "winerror", None)
    if isinstance(winerror, int):
        return winerror in _SKIPPABLE_MULTI_TARGET_BIND_ERRNOS
    err_no = getattr(exc, "errno", None)
    if isinstance(err_no, int):
        return err_no in _SKIPPABLE_MULTI_TARGET_BIND_ERRNOS
    return False


def _probe_api_server_bind(host: str, port: int) -> list[socket.socket] | None:
    """Return owned sockets only if resolving the hostname again would retry unusable addresses."""
    try:
        addr_infos = socket.getaddrinfo(
            host or None,
            port,
            socket.AF_UNSPEC,
            socket.SOCK_STREAM,
            0,
            socket.AI_PASSIVE,
        )
    except OSError as exc:
        raise RuntimeError(f"FastAPI server failed to bind {host}:{port}: {exc}") from exc

    targets: list[tuple[int, int, object]] = []
    seen_targets: set[tuple[int, int, object]] = set()
    for af, socktype, _proto, _canonname, sockaddr in addr_infos:
        key = (af, socktype, sockaddr)
        if key not in seen_targets:
            seen_targets.add(key)
            targets.append(key)

    if not targets:
        raise RuntimeError(f"FastAPI server failed to bind {host}:{port}: no bindable address resolved")

    bound_probes: list[socket.socket] = []
    last_socket_error: OSError | None = None
    try:
        for af, socktype, sockaddr in targets:
            try:
                probe = socket.socket(af, socktype)
            except OSError as exc:
                if len(targets) > 1 and _is_skippable_multi_target_bind_error(exc):
                    last_socket_error = exc
                    continue
                raise RuntimeError(f"FastAPI server failed to bind {host}:{port}: {exc}") from exc
            if (
                af == socket.AF_INET6
                and hasattr(socket, "IPPROTO_IPV6")
                and hasattr(socket, "IPV6_V6ONLY")
                and hasattr(probe, "setsockopt")
            ):
                try:
                    probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                except OSError:
                    pass
            try:
                probe.bind(sockaddr)
            except OSError as exc:
                try:
                    probe.close()
                except OSError:
                    pass
                if _is_address_in_use_error(exc, host, port, bind_target=(af, sockaddr)):
                    raise RuntimeError(f"FastAPI port is not available: {host}:{port}") from exc
                if len(targets) > 1 and _is_skippable_multi_target_bind_error(exc):
                    last_socket_error = exc
                    continue
                raise RuntimeError(f"FastAPI server failed to bind {host}:{port}: {exc}") from exc
            bound_probes.append(probe)
        if not bound_probes:
            detail = (
                last_socket_error
                if last_socket_error is not None
                else "no bindable address resolved"
            )
            raise RuntimeError(
                f"FastAPI server failed to bind {host}:{port}: {detail}"
            ) from last_socket_error
        if last_socket_error is not None:
            # Hand every usable address to Uvicorn, including IPv6 scope IDs.
            usable, bound_probes = bound_probes, []
            return usable
        return None
    finally:
        for probe in bound_probes:
            try:
                probe.close()
            except OSError:
                pass


def _has_active_console_error_handler(target_logger: logging.Logger) -> bool:
    """Return True if ``target_logger`` will emit ERROR records to stdout/stderr."""
    if logging.root.manager.disable >= logging.ERROR or not target_logger.isEnabledFor(logging.ERROR):
        return False
    current: logging.Logger | None = target_logger
    saw_any_handler = False
    while current is not None:
        for handler in current.handlers:
            saw_any_handler = True
            if (
                isinstance(handler, logging.StreamHandler)
                and getattr(handler, "stream", None) in (sys.stdout, sys.stderr)
                and handler.level <= logging.ERROR
            ):
                return True
        if not current.propagate:
            break
        current = current.parent
    if not saw_any_handler and logging.lastResort is not None:
        return logging.lastResort.level <= logging.ERROR
    return False


def start_api_server(host: str, port: int, config: Config) -> None:
    """
    在后台线程启动 FastAPI 服务

    Args:
        host: 监听地址
        port: 监听端口
        config: 配置对象
    """
    import threading
    import uvicorn

    level_name = (config.log_level or "INFO").lower()
    use_config_signal_handlers = True
    uvicorn_kwargs = {
        "host": host,
        "port": port,
        "log_level": level_name,
        "log_config": None,
    }
    # Import the ASGI app object in the calling thread instead of handing uvicorn
    # the "api.app:app" import string. With the string, uvicorn imports the app
    # lazily inside the server thread, and that import (litellm + the full app
    # tree, ~10s+ on constrained hosts) runs inside the startup probe window
    # below, tripping the 3.0s timeout and causing a restart loop on slower
    # machines. Importing first keeps the heavy work out of the probe window;
    # genuine import failures still surface immediately to the caller.
    from api.app import app as fastapi_app
    from api.middlewares.security_guard import uvicorn_proxy_kwargs

    uvicorn_kwargs.update(uvicorn_proxy_kwargs())

    try:
        uvicorn_config = uvicorn.Config(
            fastapi_app,
            install_signal_handlers=False,
            **uvicorn_kwargs,
        )
    except TypeError:
        # Older uvicorn versions do not accept install_signal_handlers in
        # Config; fall back and only disable signal handling via Server attribute
        # when it's a boolean flag.
        use_config_signal_handlers = False
        uvicorn_config = uvicorn.Config(
            fastapi_app,
            **uvicorn_kwargs,
        )
    uvicorn_server = uvicorn.Server(config=uvicorn_config)
    if not use_config_signal_handlers:
        install_signal_handlers = getattr(uvicorn_server, "install_signal_handlers", None)
        if isinstance(install_signal_handlers, bool):
            uvicorn_server.install_signal_handlers = False

    startup_error: list[BaseException] = []
    startup_bind_errors: list[OSError] = []

    orig_startup = getattr(uvicorn_server, "startup", None)
    if inspect.iscoroutinefunction(orig_startup):
        async def _startup_with_bind_capture(*s_args, **s_kwargs):
            import asyncio

            loop = asyncio.get_running_loop()
            orig_create_server = getattr(loop, "create_server", None)
            patched_loop = False
            if callable(orig_create_server):
                expected_host = getattr(uvicorn_config, "host", host)
                expected_port = getattr(uvicorn_config, "port", port)

                async def _create_server_with_capture(*cs_args, **cs_kwargs):
                    try:
                        return await orig_create_server(*cs_args, **cs_kwargs)
                    except OSError as exc:
                        actual_host = (
                            cs_args[1]
                            if len(cs_args) > 1
                            else cs_kwargs.get("host", expected_host)
                        )
                        actual_port = (
                            cs_args[2]
                            if len(cs_args) > 2
                            else cs_kwargs.get("port", expected_port)
                        )
                        if (
                            "sock" not in cs_kwargs
                            and actual_host == expected_host
                            and actual_port == expected_port
                        ):
                            startup_bind_errors.append(exc)
                        raise

                try:
                    loop.create_server = _create_server_with_capture  # type: ignore[method-assign]
                    patched_loop = True
                except (AttributeError, TypeError):
                    patched_loop = False
            try:
                return await orig_startup(*s_args, **s_kwargs)
            finally:
                if patched_loop:
                    try:
                        loop.create_server = orig_create_server  # type: ignore[method-assign]
                    except (AttributeError, TypeError):
                        pass

        uvicorn_server.startup = _startup_with_bind_capture  # type: ignore[method-assign]

    def close_partial_sockets() -> None:
        for sock in partial_sockets or ():
            sock.close()

    def run_server():
        try:
            if partial_sockets:
                uvicorn_server.run(sockets=partial_sockets)
            else:
                uvicorn_server.run()
        except (Exception, SystemExit) as exc:
            startup_error.append(exc)
        finally:
            close_partial_sockets()

    def _raise_from_startup_failure() -> None:
        if startup_bind_errors:
            thread.join(timeout=1.0)
            bind_exc = startup_bind_errors[0]
            if _is_address_in_use_error(bind_exc, host, port):
                raise RuntimeError(f"FastAPI port is not available: {host}:{port}") from bind_exc
            raise RuntimeError(f"FastAPI server failed to bind {host}:{port}: {bind_exc}") from bind_exc
        if startup_error:
            err = startup_error[0]
            if isinstance(err, SystemExit):
                raise RuntimeError(
                    f"FastAPI server exited during startup: {host}:{port} (code={err.code})"
                ) from err
            raise RuntimeError(f"FastAPI server failed to start: {host}:{port}; {err}") from err

    partial_sockets = _probe_api_server_bind(host, port)
    try:
        thread = threading.Thread(target=run_server, daemon=True)
        thread.start()
    except BaseException:
        close_partial_sockets()
        raise

    timeout_seconds = 3.0
    wait_deadline = time.time() + timeout_seconds
    while time.time() < wait_deadline:
        _raise_from_startup_failure()
        if uvicorn_server.started:
            logger.info(f"FastAPI server started: http://{host}:{port}")
            return
        if not thread.is_alive():
            break
        time.sleep(0.05)

    _raise_from_startup_failure()
    if uvicorn_server.started:
        logger.info(f"FastAPI server started: http://{host}:{port}")
        return
    if not thread.is_alive():
        raise RuntimeError(f"FastAPI 服务器启动后立即退出: {host}:{port}")

    raise RuntimeError(f"FastAPI 服务在 {timeout_seconds:.1f}s 内未完成启动: {host}:{port}")


def _is_truthy_env(var_name: str, default: str = "true") -> bool:
    """Parse common truthy / falsy environment values."""
    value = os.getenv(var_name, default).strip().lower()
    return value not in {"0", "false", "no", "off"}


def start_bot_stream_clients(config: Config) -> None:
    """Start bot stream clients when enabled in config."""
    # 启动钉钉 Stream 客户端
    if config.dingtalk_stream_enabled:
        try:
            from bot.platforms import start_dingtalk_stream_background, DINGTALK_STREAM_AVAILABLE
            if DINGTALK_STREAM_AVAILABLE:
                if start_dingtalk_stream_background():
                    logger.info("[Main] Dingtalk Stream client started in background.")
                else:
                    logger.warning("[Main] Dingtalk Stream client failed to start.")
            else:
                logger.warning("[Main] Dingtalk Stream enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install dingtalk-stream")
        except Exception as exc:
            logger.error(f"[Main] Failed to start Dingtalk Stream client: {exc}")

    # 启动飞书 Stream 客户端
    if getattr(config, 'feishu_stream_enabled', False):
        try:
            from bot.platforms import start_feishu_stream_background, FEISHU_SDK_AVAILABLE
            if FEISHU_SDK_AVAILABLE:
                if start_feishu_stream_background():
                    logger.info("[Main] Feishu Stream client started in background.")
                else:
                    logger.warning("[Main] Feishu Stream client failed to start.")
            else:
                logger.warning("[Main] Feishu Stream enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install lark-oapi")
        except Exception as exc:
            logger.error(f"[Main] Failed to start Feishu Stream client: {exc}")

    # 启动企微智能机器人长连接客户端（Issue #755 Phase 1）
    if getattr(config, 'wecom_aibot_enabled', False):
        try:
            from bot.platforms import start_wecom_aibot_background, WECOM_AIBOT_SDK_AVAILABLE
            if WECOM_AIBOT_SDK_AVAILABLE:
                if start_wecom_aibot_background():
                    logger.info("[Main] WeCom AI Bot client started in background.")
                else:
                    logger.warning("[Main] WeCom AI Bot client failed to start.")
            else:
                logger.warning("[Main] WeCom AI Bot enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install wecom-aibot-python-sdk")
        except Exception as exc:
            logger.error(f"[Main] Failed to start WeCom AI Bot client: {exc}")


def _resolve_scheduled_stock_codes(stock_codes: Optional[List[str]]) -> Optional[List[str]]:
    """Scheduled runs should always read the latest persisted watchlist."""
    if stock_codes is not None:
        logger.warning(
            "--stocks flag detected in schedule mode; scheduled runs will ignore the startup stock snapshot "
            "and reload the latest STOCK_LIST before each run."
        )
    return None


def _skips_stock_entry(args: argparse.Namespace, config: Config) -> bool:
    """Whether the active mode consumes a stock list at all.

    Modes that do not analyze the watchlist must not parse/classify
    ``--stocks``/``STOCK_LIST`` tokens nor refresh the stock-index registry
    before the mode dispatch, otherwise an unsupported index token would
    wrongly block a run that never consumes it. Covered modes:
    ``--backtest``, ``--market-review``, ``--etf-rotation``, ``--serve-only``/``--webui-only``,
    ``--portfolio`` (any value) and ``--schedule``/``config.schedule_enabled``.
    ``--serve`` (not serve-only) and plain one-shot runs still consume the
    stock list and stay outside the guard. The webui-only flag is read
    directly here because the webui -> serve mapping happens only later in
    ``main()``.
    """
    return bool(
        getattr(args, "backtest", False)
        or getattr(args, "etf_rotation", False)
        or getattr(args, "market_review", False)
        or getattr(args, "serve_only", False)
        or getattr(args, "webui_only", False)
        or bool(getattr(args, "portfolio", None))
        or getattr(args, "schedule", False)
        or getattr(config, "schedule_enabled", False)
    )


def _reload_runtime_config() -> Config:
    """Reload config from the latest persisted `.env` values for scheduled runs."""
    Config.capture_bootstrap_process_env()
    _reload_env_file_values_preserving_overrides()
    Config.reset_instance(preserve_bootstrap_process_env=True)
    new_config = get_config()

    # Drop the module-level ToolRegistry so the next
    # ``build_agent_executor`` / ``build_agent_chat_executor`` call rebuilds
    # it against the freshly-loaded Config and picks up new
    # ``AGENT_*_TOOL_TIMEOUT_S`` overrides (Issue #1890). Wrap in try/except
    # so a future runtime reset helper cannot crash scheduled-job bootstrap.
    try:
        from src.agent.factory import reset_tool_registry

        reset_tool_registry()
    except Exception as exc:  # pragma: no cover - defensive guard
        logger.warning("Failed to reset tool registry during config reload: %s", exc)

    return new_config


def _build_schedule_time_provider(default_schedule_time: str):
    """Read the latest schedule time directly from the active config file.

    Fallback order:
    1. Process-level env override (set before launch) → honour it.
    2. Persisted config file value (written by WebUI) → use it.
    3. Documented system default ``"18:00"`` → always fall back here so
       that clearing SCHEDULE_TIME in WebUI correctly resets the schedule.
    """
    from src.core.config_manager import ConfigManager

    _SYSTEM_DEFAULT_SCHEDULE_TIME = "18:00"
    manager = ConfigManager()

    def _provider() -> str:
        if "SCHEDULE_TIME" in _INITIAL_PROCESS_ENV:
            return os.getenv("SCHEDULE_TIME", default_schedule_time)

        config_map = manager.read_config_map()
        schedule_time = (config_map.get("SCHEDULE_TIME", "") or "").strip()
        if schedule_time:
            return schedule_time
        return _SYSTEM_DEFAULT_SCHEDULE_TIME

    return _provider


def _build_schedule_times_provider(default_schedule_time: str):
    """Read the latest SCHEDULE_TIMES with SCHEDULE_TIME fallback."""
    from src.core.config_manager import ConfigManager
    from src.scheduler import normalize_schedule_times

    _SYSTEM_DEFAULT_SCHEDULE_TIME = "18:00"
    manager = ConfigManager()

    def _provider():
        if "SCHEDULE_TIMES" in _INITIAL_PROCESS_ENV:
            return normalize_schedule_times(
                os.getenv("SCHEDULE_TIMES", ""),
                fallback_time=os.getenv("SCHEDULE_TIME", default_schedule_time),
            )
        if "SCHEDULE_TIME" in _INITIAL_PROCESS_ENV:
            return normalize_schedule_times(
                os.getenv("SCHEDULE_TIMES", ""),
                fallback_time=os.getenv("SCHEDULE_TIME", default_schedule_time),
            )

        config_map = manager.read_config_map()
        schedule_time = (config_map.get("SCHEDULE_TIME", "") or "").strip() or _SYSTEM_DEFAULT_SCHEDULE_TIME
        return normalize_schedule_times(
            config_map.get("SCHEDULE_TIMES", ""),
            fallback_time=schedule_time,
        )

    return _provider


def main(argv: Optional[List[str]] = None) -> int:
    """
    主入口函数

    Returns:
        退出码（0 表示成功）
    """
    # 解析命令行参数（兼容零参测试 mock `main.parse_arguments`）
    args = parse_arguments() if argv is None else parse_arguments(argv)
    if getattr(args, "json", False) and not getattr(args, "doctor", False):
        print("ERROR: --json 必须与 --doctor 配合使用", file=sys.stderr)
        return 2
    doctor_mode = bool(getattr(args, "doctor", False))
    doctor_json_mode = bool(doctor_mode and getattr(args, "json", False))
    if doctor_mode:
        ignored_flags = [
            flag for attr, flag in (
                ("serve", "--serve"),
                ("serve_only", "--serve-only"),
                ("webui_only", "--webui-only"),
                ("stocks", "--stocks"),
                ("schedule", "--schedule"),
                ("market_review", "--market-review"),
                ("etf_rotation", "--etf-rotation"),
            )
            if getattr(args, attr, False)
        ]
        if ignored_flags:
            print(
                f"NOTICE: --doctor runs standalone diagnostics and ignores {', '.join(ignored_flags)}.",
                file=sys.stderr,
            )

    # 在配置加载前先初始化 bootstrap 日志，确保早期失败也能落盘
    if not doctor_mode:
        try:
            _setup_bootstrap_logging(debug=args.debug)
        except Exception as exc:
            logging.basicConfig(
                level=logging.DEBUG if getattr(args, "debug", False) else logging.INFO,
                format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                stream=sys.stderr,
            )
            logger.warning("Bootstrap logging initialization failed, falling back to stderr: %s", exc)

    # 加载配置（在 bootstrap logging 之后执行，确保异常有日志）
    try:
        if doctor_mode:
            # Config construction and validation contain useful operational
            # warnings, but doctor output must be the only observable output
            # and must never create a log file or leak a raw URL/token.
            previous_logging_disable = logging.root.manager.disable
            logging.disable(logging.CRITICAL)
            try:
                config = get_config()
            finally:
                logging.disable(previous_logging_disable)
        else:
            config = get_config()
    except Exception as exc:
        if doctor_mode:
            from src.llm.local_cli_backend import redact_diagnostic_text

            redacted_err = redact_diagnostic_text(str(exc))
            if doctor_json_mode:
                print(
                    json.dumps(
                        {"status": "error", "error": redacted_err},
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"DSA Doctor Diagnostic Status: ERROR\n加载配置失败: {redacted_err}")
            return 1
        logger.exception("Failed to load config: %s", exc)
        return 1

    if doctor_mode:
        from src.services.doctor_service import (
            format_doctor_report,
            run_doctor_diagnostics,
        )

        try:
            previous_logging_disable = logging.root.manager.disable
            logging.disable(logging.CRITICAL)
            try:
                report = run_doctor_diagnostics(config)
            finally:
                logging.disable(previous_logging_disable)
        except Exception as exc:
            from src.llm.local_cli_backend import redact_diagnostic_text

            redacted_err = redact_diagnostic_text(str(exc))
            if doctor_json_mode:
                print(
                    json.dumps(
                        {"status": "error", "error": redacted_err},
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"DSA Doctor Diagnostic Status: ERROR\n诊断执行失败: {redacted_err}")
            return 1

        if doctor_json_mode:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_doctor_report(report))
        return 0 if report.get("status") != "error" else 1

    # 配置日志（输出到控制台和文件）
    try:
        _setup_runtime_logging(config.log_dir, debug=args.debug)
    except Exception as exc:
        logger.exception("Failed to switch to configured log directory: %s", exc)
        return 1

    logger.info("=" * 60)
    logger.info("Daily Stock Analysis System starting")
    logger.info(f"Run time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # 验证配置
    for warning in _startup_config_warnings(config, args):
        logger.warning(warning)

    if getattr(args, "check_notify", False):
        from src.services.notification_diagnostics import (
            format_notification_diagnostics,
            run_notification_diagnostics,
        )

        result = run_notification_diagnostics(config)
        print(format_notification_diagnostics(result))
        return 0 if result.ok else 1

    # 解析股票列表（统一为大写 Issue #355）
    # Story 1.5: 一次性 --stocks 入口使用 parse_analysis_target 构造结构化
    # AnalysisTarget 列表，指数目标（sh/sz/csi 前缀与 .CSI alias）在入口即保留
    # 身份语义；unsupported 目标（如未登记 .CSI）在入口明确拒绝，不进入 provider。
    # 不消费个股列表的模式（回测/大盘复盘/仅服务/portfolio/定时）整体跳过
    # 分类与索引刷新（_skips_stock_entry），避免无关坏 token 拦截模式主体。
    _skip_stock_entry = _skips_stock_entry(args, config)
    if args.stocks and getattr(args, "portfolio", None):
        logger.info("--portfolio also specified; portfolio will override --stocks during analysis")
    stock_codes = None
    analysis_targets = None
    if args.stocks and not _skip_stock_entry:
        # 在解析 --stocks 前先 best-effort 刷新股票索引注册表，保证首次运行能吃到
        # 刷新后的 alias/身份；失败/超时/禁用不阻断分析。仅 --stocks 入口需要，
        # 其他模式由 run_full_analysis 内的既有刷新覆盖。
        _refresh_stock_index_cache_for_analysis(config)
        tokens = [c for c in split_stock_list(args.stocks) if (c or "").strip()]
        resolved = _classify_stock_list_tokens(tokens, entry_label="--stocks")
        if resolved is None:
            return 1
        stock_codes, analysis_targets = resolved
        logger.info(f"Using CLI-specified stock list: {stock_codes}")
    elif (
        os.getenv("GITHUB_ACTIONS") == "true"
        and not _skip_stock_entry
    ):
        # 每日工作流（GITHUB_ACTIONS=true）无参数运行 `python main.py`（full 或
        # stocks-only 模式）：把 STOCK_LIST token 分类为与一次性 --stocks 等价的
        # 结构化 target，显式指数 token 进入指数路径、个股 token 保持既有路径。
        # 不消费个股列表的模式由 _skips_stock_entry 整体跳过（不刷新不分类），
        # 本地默认路径不在本入口构造 target。
        raw_value = config.stock_list or []
        raw_tokens = (
            split_stock_list(raw_value)
            if isinstance(raw_value, str)
            else [str(c).strip() for c in raw_value if str(c or "").strip()]
        )
        raw_tokens = [c for c in raw_tokens if (c or "").strip()]
        if raw_tokens:
            _refresh_stock_index_cache_for_analysis(config)
            resolved = _classify_stock_list_tokens(
                raw_tokens, entry_label="GitHub Actions STOCK_LIST"
            )
            if resolved is None:
                return 1
            stock_codes, analysis_targets = resolved
            logger.info(f"GitHub Actions default STOCK_LIST: {stock_codes}")

    # === 处理 --webui / --webui-only 参数，映射到 --serve / --serve-only ===
    if args.webui:
        args.serve = True
    if args.webui_only:
        args.serve_only = True

    # 兼容旧版 WEBUI_ENABLED 环境变量
    if config.webui_enabled and not (args.serve or args.serve_only):
        args.serve = True

    # === 启动 Web 服务 (如果启用) ===
    start_serve = (args.serve or args.serve_only) and os.getenv("GITHUB_ACTIONS") != "true"

    if start_serve:
        args.host, args.port = _resolve_web_service_bind(args, config)
        _warn_if_public_webui_without_auth(args.host)

    bot_clients_started = False
    if start_serve:
        from src.services.runtime_scheduler import (
            CLI_SCHEDULER_OWNER_ENV,
            RUNTIME_SCHEDULER_ARGS_ENV,
            RUNTIME_SCHEDULER_FORCE_ENABLED_ENV,
            RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV,
            RUNTIME_SCHEDULER_SUPPRESS_START_ENV,
        )

        # The API runtime scheduler owns schedules once the Web/API service starts.
        # This keeps Web settings, status, and run-now actions attached to the real
        # scheduler instead of a separate CLI loop.
        os.environ.pop(CLI_SCHEDULER_OWNER_ENV, None)
        os.environ.pop(RUNTIME_SCHEDULER_SUPPRESS_START_ENV, None)
        runtime_schedule_requested = args.schedule or config.schedule_enabled
        if args.schedule:
            os.environ[RUNTIME_SCHEDULER_FORCE_ENABLED_ENV] = "true"
        else:
            os.environ.pop(RUNTIME_SCHEDULER_FORCE_ENABLED_ENV, None)
        if runtime_schedule_requested:
            # ``--serve-only`` must restore persisted schedules, but it must not
            # turn service/Desktop startup into an immediate analysis run.
            runtime_run_immediately = (
                False if args.serve_only else config.schedule_run_immediately
            )
            if getattr(args, 'no_run_immediately', False):
                runtime_run_immediately = False
            os.environ[RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV] = (
                "true" if runtime_run_immediately else "false"
            )
        else:
            os.environ.pop(RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV, None)
        runtime_scheduler_args = {
            "no_notify": bool(getattr(args, "no_notify", False)),
            "no_market_review": bool(getattr(args, "no_market_review", False)),
            "dry_run": bool(getattr(args, "dry_run", False)),
            "force_run": bool(getattr(args, "force_run", False)),
            "single_notify": bool(getattr(args, "single_notify", False)),
            "no_context_snapshot": bool(getattr(args, "no_context_snapshot", False)),
            "workers": getattr(args, "workers", None),
        }
        if getattr(args, "portfolio", None):
            runtime_scheduler_args["portfolio"] = args.portfolio
        os.environ[RUNTIME_SCHEDULER_ARGS_ENV] = json.dumps(runtime_scheduler_args)
        if not prepare_webui_frontend_assets():
            logger.warning(
                "Frontend static assets not ready, continuing to start FastAPI server "
                "(Web UI may be unavailable)"
            )
        try:
            start_api_server(host=args.host, port=args.port, config=config)
            bot_clients_started = True
        except Exception as e:
            failure_message = f"Failed to start FastAPI server: {e}"
            logger.error(failure_message)
            if args.serve_only:
                if not _has_active_console_error_handler(logger):
                    sys.stderr.write(f"ERROR: {failure_message}\n")
                    sys.stderr.flush()
                return 1
            start_serve = False

    if bot_clients_started:
        start_bot_stream_clients(config)

    # === 仅 Web 服务模式：不自动执行分析 ===
    if args.serve_only:
        logger.info("Mode: Web server only")
        logger.info(f"Web server running: http://{args.host}:{args.port}")
        logger.info("Trigger analysis via /api/v1/analysis/analyze")
        logger.info(f"API docs: http://{args.host}:{args.port}/docs")
        logger.info("Press Ctrl+C to exit...")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("\nInterrupted by user, exiting")
        return 0

    try:
        # 模式0: 回测
        if getattr(args, 'backtest', False):
            logger.info("Mode: Backtest")
            from src.services.backtest_service import BacktestService

            service = BacktestService()
            stats = service.run_backtest(
                code=getattr(args, 'backtest_code', None),
                force=getattr(args, 'backtest_force', False),
                eval_window_days=getattr(args, 'backtest_days', None),
            )
            logger.info(
                f"Backtest completed: processed={stats.get('processed')} saved={stats.get('saved')} "
                f"completed={stats.get('completed')} insufficient={stats.get('insufficient')} "
                f"errors={stats.get('errors')}"
            )
            return 0

        # 模式0.5: ETF 轮动（规则化，不调用 LLM）
        if getattr(args, 'etf_rotation', False):
            logger.info("Mode: ETF rotation")
            from src.services.etf_rotation_service import run_etf_rotation

            report = run_etf_rotation(config, send_notification=not args.no_notify)
            logger.info(
                "ETF rotation completed: as_of=%s target=%s failed=%s",
                f"{report.as_of:%Y-%m-%d}", report.target_weights, list(report.failed_codes),
            )
            return 0

        # 模式1: 仅大盘复盘
        if args.market_review:
            from src.core.market_review import run_market_review
            from src.core.market_review_runtime import build_market_review_runtime

            # Issue #373: Trading day check for market-review-only mode.
            # Do NOT use _compute_trading_day_filter here: that helper checks
            # config.market_review_enabled, which would wrongly block an
            # explicit --market-review invocation when the flag is disabled.
            effective_region = None
            if not getattr(args, 'force_run', False) and getattr(config, 'trading_day_check_enabled', True):
                from src.core.trading_calendar import get_open_markets_today, compute_effective_region as _compute_region
                open_markets = get_open_markets_today()
                effective_region = _compute_region(
                    getattr(config, 'market_review_region', 'cn') or 'cn', open_markets
                )
                if effective_region == '':
                    logger.info(
                        "All markets relevant to market review are closed today, skipping run. "
                        "Use --force-run to force execution."
                    )
                    return 0

            logger.info("Mode: Market review only")
            notifier, analyzer, search_service = build_market_review_runtime(config)

            market_review_result = _run_market_review_with_shared_lock(
                config,
                run_market_review,
                notifier=notifier,
                analyzer=analyzer,
                search_service=search_service,
                send_notification=not args.no_notify,
                override_region=effective_region,
                trigger_source="cli",
            )
            return 0 if market_review_result else 1

        # 模式2: 定时任务模式
        if args.schedule or config.schedule_enabled:
            if start_serve:
                # 模式2 + Web 服务：此路径来自 --schedule/--webui/--serve 与
                # config.schedule_enabled 的组合（均已入 guard），由 API runtime
                # scheduler 接管；--serve-only 已在上面 serve_only 分支返回。
                logger.info("Mode: Web/API runtime scheduler")
                logger.info(f"Web server running: http://{args.host}:{args.port}")
                logger.info(
                    "Web/API runtime scheduler has taken over scheduled tasks; "
                    "saved settings apply to the current process"
                )
                logger.info("Press Ctrl+C to exit...")
                try:
                    while True:
                        time.sleep(1)
                except KeyboardInterrupt:
                    logger.info("\nInterrupted by user, exiting")
                return 0

            logger.info("Mode: Scheduled")
            logger.info(f"Daily run time: {config.schedule_time}")

            # Determine whether to run immediately:
            # Command line arg --no-run-immediately overrides config if present.
            # Otherwise use config (defaults to True).
            should_run_immediately = config.schedule_run_immediately
            if getattr(args, 'no_run_immediately', False):
                should_run_immediately = False

            logger.info(f"Run immediately on startup: {should_run_immediately}")

            from src.scheduler import run_with_schedule
            scheduled_stock_codes = _resolve_scheduled_stock_codes(args.stocks or None)
            schedule_time_provider = _build_schedule_time_provider(config.schedule_time)
            schedule_times_provider = _build_schedule_times_provider(config.schedule_time)

            # Startup daily dedup gate (src/core/analysis_run_marker.py):
            # only the startup-immediate invocation consults the gate; the
            # daily scheduled invocations never do. --force-run bypasses the
            # gate entirely (explicit request for an immediate full run,
            # mirroring the trading-day skip override). The flag is consumed
            # by the first task call whatever its outcome. Fail-open by design.
            startup_gate_active = should_run_immediately

            def scheduled_task(scheduled_for=None):
                nonlocal startup_gate_active
                gated, startup_gate_active = startup_gate_active, False
                runtime_config = _reload_runtime_config()
                force_run = getattr(args, "force_run", False)
                if (
                    gated
                    and not force_run
                    and getattr(runtime_config, "schedule_startup_dedup", True)
                ):
                    # Expected list = what THIS startup would actually
                    # analyze, resolved through the same real target chain
                    # as run_full_analysis (Futu portfolio first, .env
                    # hot-reload second, trading-day filter last; schema 2
                    # coverage gate). Only used for the skip decision; the
                    # run below still applies its own filter. A resolution
                    # failure or an empty portfolio resolution comes back
                    # as a fail-open reason instead of an expected list —
                    # the gate then never skips.
                    expected_codes, due_review_region, fail_open_reason = (
                        _resolve_gate_expected_stock_codes(
                            runtime_config,
                            args,
                            stock_codes=scheduled_stock_codes,
                        )
                    )
                    if fail_open_reason is not None:
                        logger.info(
                            "Startup immediate-run dedup check fail-open (%s), running analysis as normal",
                            fail_open_reason,
                        )
                    else:
                        decision = should_skip_startup_immediate_run(
                            runtime_config,
                            expected_stock_codes=expected_codes,
                            market_review_due=due_review_region is not None,
                            market_review_region=due_review_region,
                        )
                        if decision.skip:
                            logger.info(
                                "Startup immediate run skipped: today's full analysis already completed (%s)",
                                decision.reason,
                            )
                            return
                        logger.info(
                            "Startup immediate-run dedup check passed: %s", decision.reason
                        )
                elif gated and force_run:
                    logger.info("--force-run specified, skipping startup dedup check")
                if scheduled_for is None:
                    result = run_full_analysis(runtime_config, args, scheduled_stock_codes)
                else:
                    from src.services.scheduled_analysis_claim import ScheduledAnalysisSkipped

                    scheduled_args = argparse.Namespace(**vars(args))
                    scheduled_args._scheduled_for = scheduled_for
                    try:
                        result = run_scheduled_analysis(runtime_config, scheduled_args, scheduled_stock_codes)
                    except ScheduledAnalysisSkipped:
                        logger.info("Scheduled analysis already claimed; skipping occurrence %s", scheduled_for)
                        return

                if result is False:
                    reason = _LAST_ANALYSIS_FAILURE_REASON or "unknown"
                    raise RuntimeError(
                        f"scheduled analysis reported failure: {reason}"
                    )

            background_tasks = []
            if getattr(config, 'agent_event_monitor_enabled', False):
                from src.services.alert_worker import AlertWorker

                interval_minutes = max(1, getattr(config, 'agent_event_monitor_interval_minutes', 5))
                alert_worker = AlertWorker(config_provider=_reload_runtime_config)

                def event_monitor_task():
                    stats = alert_worker.run_once()
                    triggered_count = stats.get("triggered", 0)
                    if triggered_count:
                        logger.info("[EventMonitor] Triggered %d alert(s) in this cycle", triggered_count)

                background_tasks.append({
                    "task": event_monitor_task,
                    "interval_seconds": interval_minutes * 60,
                    "run_immediately": True,
                    "name": "agent_event_monitor",
                })

            schedule_kwargs = {
                "task": scheduled_task,
                "schedule_time": config.schedule_time,
                "run_immediately": should_run_immediately,
                "background_tasks": background_tasks,
                "schedule_time_provider": schedule_time_provider,
                "pass_scheduled_for": True,
            }
            if hasattr(config, "schedule_times"):
                schedule_kwargs["schedule_times"] = config.schedule_times
                schedule_kwargs["schedule_times_provider"] = schedule_times_provider
            run_with_schedule(**schedule_kwargs)
            return 0

        # 模式3: 正常单次运行
        if config.run_immediately:
            try:
                analysis_ok = _run_analysis_with_runtime_scheduler_lock(
                    config, args, stock_codes, analysis_targets
                )
            except BrokerPortfolioError as exc:
                if not start_serve:
                    raise
                broker_label = _portfolio_display_name(args)
                logger.exception(
                    "%s portfolio import failed, Web/API server continues running: %s",
                    broker_label,
                    exc,
                )
            else:
                if analysis_ok is False:
                    if start_serve:
                        logger.error("Startup analysis execution failed, Web/API server continues running.")
                    elif _LAST_ANALYSIS_FAILURE_REASON in {
                        "no_report",
                        "empty_stock_list",
                        "report_save_failed",
                        "stock_analysis_failed",
                    }:
                        return 1
        else:
            logger.info("Configured not to run analysis immediately (RUN_IMMEDIATELY=false)")

        logger.info("\nProgram execution completed")

        # 如果启用了服务且是非定时任务模式，保持程序运行
        keep_running = start_serve and not (args.schedule or config.schedule_enabled)
        if keep_running:
            logger.info("API server running (Press Ctrl+C to exit)...")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass

        return 0

    except KeyboardInterrupt:
        logger.info("\nInterrupted by user, exiting")
        return 130

    except Exception as e:
        logger.exception(f"Program execution failed: {e}")
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
