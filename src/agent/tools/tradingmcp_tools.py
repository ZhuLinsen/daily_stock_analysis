# -*- coding: utf-8 -*-
"""TradingMCP quantitative market, options, smart-money, and backtesting tools for DSA.

Integrates ``tradingmcp`` (https://github.com/atilaahmettaner/tradingmcp) into
Daily Stock Analysis (DSA) via a dual-transport bridge:
1. Remote MCP Streamable-HTTP transport when ``TRADINGMCP_SERVER_URL`` is set
   (e.g. ``http://127.0.0.1:8001/mcp``), with automatic fallback to in-process
   execution if the remote server is unreachable.
2. Zero-config in-process Python execution using the installed ``tradingmcp``
   package when ``TRADINGMCP_SERVER_URL`` is not configured.

Also normalizes multi-market DSA stock codes (e.g. ``600519`` -> ``600519.SS``,
``hk00700`` -> ``0700.HK``, ``2330.TW`` -> ``2330.TW``, ``AAPL`` -> ``AAPL``)
into Yahoo Finance symbols accepted by TradingMCP.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional

from src.agent.tools.execution import (
    ToolExecutionCancelled,
    ToolExecutionDeadlineExceeded,
    check_tool_execution,
)
from src.agent.tools.registry import ToolDefinition, ToolParameter, ToolPolicy

logger = logging.getLogger(__name__)

_CONTROL_ERRORS = (ToolExecutionCancelled, ToolExecutionDeadlineExceeded)

_STRATEGIES_ALL = [
    "rsi",
    "bollinger",
    "macd",
    "ema_cross",
    "supertrend",
    "donchian",
    "rsi_pullback",
    "keltner_breakout",
    "triple_ema",
]

_STRATEGIES_WALK_FORWARD = [
    "rsi",
    "bollinger",
    "macd",
    "ema_cross",
    "supertrend",
    "donchian",
    "keltner_breakout",
]

_PERIODS = ["1mo", "3mo", "6mo", "1y", "2y"]
_INTERVALS = ["1d", "1h"]

_PASSTHROUGH_EXCHANGES = frozenset({"EGX", "BIST", "TADAWUL"})
_SPECIAL_SYMBOL_RE = re.compile(
    r"(^\^|=[XF]$|-(USD|USDT|EUR|GBP|BTC)$|^OANDA:|^XAU|^XAG|^XPT|^XPD)",
    re.IGNORECASE,
)


def is_tradingmcp_available() -> bool:
    """Return True when the tradingmcp package or a remote URL is available."""
    if (os.environ.get("TRADINGMCP_SERVER_URL") or "").strip():
        return True
    try:
        return importlib.util.find_spec("tradingmcp") is not None
    except Exception:
        return False


def normalize_dsa_to_tradingmcp_symbol(symbol: str, exchange: str = "") -> str:
    """Convert a DSA multi-market stock code into a Yahoo Finance / TradingMCP symbol."""
    raw = (symbol or "").strip()
    if not raw:
        return ""

    exch_upper = (exchange or "").strip().upper()
    if exch_upper in _PASSTHROUGH_EXCHANGES:
        return raw.upper()

    upper = raw.upper()
    if _SPECIAL_SYMBOL_RE.search(upper):
        return upper

    # Bare US ticker (1-5 ASCII letters, optional class share like BRK.B)
    if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", upper):
        try:
            from data_provider.us_index_mapping import get_us_index_yf_symbol, get_us_stock_yf_symbol

            idx_sym, _ = get_us_index_yf_symbol(upper)
            if idx_sym:
                return idx_sym
            us_sym = get_us_stock_yf_symbol(upper)
            if us_sym:
                return us_sym
        except Exception:
            pass
        return upper.replace(".", "-")

    # Delegate A-share / HK / TW / JP / KR / AU conversion to DSA's YfinanceFetcher
    try:
        from data_provider.yfinance_fetcher import YfinanceFetcher

        return YfinanceFetcher()._convert_stock_code(raw)
    except Exception:
        return upper


def _call_remote_mcp_http(url: str, remote_tool_name: str, arguments: Dict[str, Any], timeout_s: float = 35.0) -> Dict[str, Any]:
    """Invoke a remote TradingMCP server over MCP Streamable HTTP in an isolated worker thread."""

    async def _async_call() -> Dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with streamablehttp_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await asyncio.wait_for(
                    session.call_tool(remote_tool_name, arguments),
                    timeout=timeout_s,
                )
                text = "\n".join(getattr(c, "text", str(c)) for c in (res.content or []))
                try:
                    payload = json.loads(text)
                except Exception:
                    payload = {"raw": text, "is_error": bool(res.isError)}
                if isinstance(payload, dict):
                    payload.setdefault("_bridge", {"transport": "mcp_http", "endpoint": url})
                return payload

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, _async_call())
        return future.result(timeout=timeout_s + 5.0)


def _call_inprocess_tradingmcp(remote_tool_name: str, arguments: Dict[str, Any], *, fallback_from_http: bool = False) -> Dict[str, Any]:
    """Invoke tradingmcp service functions directly in-process."""
    from tradingmcp.core.errors import exception_to_envelope
    from tradingmcp.core.services.backtest_service import (
        compare_strategies,
        run_backtest,
        walk_forward_backtest,
    )
    from tradingmcp.core.services.bitcoin_market_service import get_bitcoin_market_pulse
    from tradingmcp.core.services.extended_hours_service import get_extended_hours_price
    from tradingmcp.core.services.marketaux_service import analyze_sentiment, fetch_news_summary
    from tradingmcp.core.services.options_service import (
        get_options_chain,
        get_unusual_options_activity,
    )
    from tradingmcp.core.services.smart_money_service import (
        analyze_smart_money,
        scan_egx_smart_money,
    )
    from tradingmcp.core.services.yahoo_finance_service import get_market_snapshot, get_price
    from tradingmcp.core.utils.validators import normalize_yahoo_symbol, yahoo_metal_futures

    try:
        if remote_tool_name == "yahoo_price":
            sym = arguments["symbol"]
            payload = get_price(normalize_yahoo_symbol(sym))
            metal = yahoo_metal_futures(sym)
            if metal and isinstance(payload, dict):
                payload["requested_symbol"] = (sym or "").strip().upper()
                payload["note"] = metal[1]
        elif remote_tool_name == "market_snapshot":
            payload = get_market_snapshot()
        elif remote_tool_name == "bitcoin_market_pulse":
            payload = get_bitcoin_market_pulse()
        elif remote_tool_name == "stock_extended_hours":
            payload = get_extended_hours_price(arguments["symbol"])
        elif remote_tool_name == "stock_options_chain":
            payload = get_options_chain(arguments["symbol"], arguments.get("expiry"))
        elif remote_tool_name == "stock_options_unusual_activity":
            payload = get_unusual_options_activity(
                arguments["symbol"],
                int(arguments.get("top_n", 10)),
                int(arguments.get("min_volume", 100)),
                int(arguments.get("expiries", 4)),
            )
        elif remote_tool_name == "smart_money_analysis":
            payload = analyze_smart_money(
                arguments["symbol"],
                str(arguments.get("exchange", "US")),
                str(arguments.get("period", "6mo")),
                str(arguments.get("interval", "1d")),
            )
        elif remote_tool_name == "egx_smart_money_scanner":
            payload = scan_egx_smart_money(
                str(arguments.get("index", "EGX30")),
                int(arguments.get("limit", 10)),
                str(arguments.get("period", "6mo")),
                float(arguments.get("min_score", 0.0)),
            )
        elif remote_tool_name == "backtest_strategy":
            payload = run_backtest(
                arguments["symbol"],
                arguments["strategy"],
                str(arguments.get("period", "1y")),
                float(arguments.get("initial_capital", 10000.0)),
                float(arguments.get("commission_pct", 0.1)),
                float(arguments.get("slippage_pct", 0.05)),
                str(arguments.get("interval", "1d")),
                bool(arguments.get("include_trade_log", False)),
                bool(arguments.get("include_equity_curve", False)),
            )
        elif remote_tool_name == "compare_strategies":
            payload = compare_strategies(
                arguments["symbol"],
                str(arguments.get("period", "1y")),
                float(arguments.get("initial_capital", 10000.0)),
                interval=str(arguments.get("interval", "1d")),
            )
        elif remote_tool_name == "walk_forward_backtest_strategy":
            payload = walk_forward_backtest(
                arguments["symbol"],
                arguments["strategy"],
                str(arguments.get("period", "2y")),
                float(arguments.get("initial_capital", 10000.0)),
                float(arguments.get("commission_pct", 0.1)),
                float(arguments.get("slippage_pct", 0.05)),
                int(arguments.get("n_splits", 3)),
                float(arguments.get("train_ratio", 0.7)),
                str(arguments.get("interval", "1d")),
            )
        elif remote_tool_name == "market_sentiment":
            payload = analyze_sentiment(
                arguments["symbol"],
                str(arguments.get("category", "all")),
                int(arguments.get("limit", 20)),
            )
        elif remote_tool_name == "financial_news":
            sym = arguments.get("symbol") or None
            payload = fetch_news_summary(
                sym,
                str(arguments.get("category", "stocks")),
                int(arguments.get("limit", 10)),
            )
        else:
            return {"error": f"Unsupported TradingMCP operation: {remote_tool_name}"}
    except Exception as exc:
        payload = exception_to_envelope(exc, context=remote_tool_name)

    if isinstance(payload, dict):
        payload.setdefault(
            "_bridge",
            {"transport": "in_process_fallback" if fallback_from_http else "in_process"},
        )
    return payload


def invoke_tradingmcp(
    remote_tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    normalize_symbol: bool = True,
    timeout_s: float = 35.0,
) -> Dict[str, Any]:
    """Execute a TradingMCP tool via configured HTTP MCP endpoint or in-process fallback."""
    check_tool_execution()
    args = dict(arguments or {})
    original_symbol = args.get("symbol")
    if normalize_symbol and isinstance(original_symbol, str) and original_symbol.strip():
        normalized = normalize_dsa_to_tradingmcp_symbol(
            original_symbol,
            exchange=str(args.get("exchange", "")),
        )
        args["symbol"] = normalized

    server_url = (os.environ.get("TRADINGMCP_SERVER_URL") or "").strip()
    try:
        if server_url:
            try:
                result = _call_remote_mcp_http(server_url, remote_tool_name, args, timeout_s=timeout_s)
                check_tool_execution()
                if isinstance(result, dict) and original_symbol and args.get("symbol") != original_symbol:
                    result.setdefault("dsa_input_symbol", original_symbol)
                return result
            except _CONTROL_ERRORS:
                raise
            except Exception:
                logger.warning(
                    "[tradingmcp_tools] remote MCP endpoint unavailable for %s; falling back to in-process execution",
                    remote_tool_name,
                )
                result = _call_inprocess_tradingmcp(remote_tool_name, args, fallback_from_http=True)
                check_tool_execution()
                if isinstance(result, dict) and original_symbol and args.get("symbol") != original_symbol:
                    result.setdefault("dsa_input_symbol", original_symbol)
                return result

        result = _call_inprocess_tradingmcp(remote_tool_name, args, fallback_from_http=False)
        check_tool_execution()
        if isinstance(result, dict) and original_symbol and args.get("symbol") != original_symbol:
            result.setdefault("dsa_input_symbol", original_symbol)
        return result
    except _CONTROL_ERRORS:
        raise
    except Exception:
        logger.warning("[tradingmcp_tools] %s execution failed", remote_tool_name, exc_info=True)
        return {
            "operation": remote_tool_name,
            "status": "unavailable",
            "error": f"TradingMCP could not complete '{remote_tool_name}'.",
        }


_NETWORK_READ_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read"],
    permissions=["network"],
    cancellation_safe=True,
    timeout_seconds=35,
)


def _build_tool_catalogue() -> List[Dict[str, Any]]:
    return [
        {
            "op": "yahoo_price",
            "remote": "yahoo_price",
            "category": "market",
            "description": (
                "TradingMCP: Real-time Yahoo Finance price quote, 52-week range, and change % "
                "for stocks (A/HK/TW/US/JP/KR), ETFs, indices, FX, crypto, and metals."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="DSA stock code or Yahoo symbol (e.g. 'AAPL', '2330.TW', 'hk00700', '600519', 'BTC-USD', '^GSPC').",
                ),
            ],
            "handler": lambda symbol: invoke_tradingmcp("yahoo_price", {"symbol": symbol}),
        },
        {
            "op": "market_snapshot",
            "remote": "market_snapshot",
            "category": "market",
            "description": (
                "TradingMCP: Global cross-asset market overview covering major US indices "
                "(S&P 500, Dow, Nasdaq, VIX), top crypto (BTC, ETH), FX pairs, and benchmark ETFs."
            ),
            "parameters": [],
            "handler": lambda: invoke_tradingmcp("market_snapshot", {}, normalize_symbol=False),
        },
        {
            "op": "bitcoin_market_pulse",
            "remote": "bitcoin_market_pulse",
            "category": "market",
            "description": (
                "TradingMCP: Single-call Bitcoin & crypto macro context (BTC price, BTC/ETH dominance, "
                "total crypto market cap, and risk regime label)."
            ),
            "parameters": [],
            "handler": lambda: invoke_tradingmcp("bitcoin_market_pulse", {}, normalize_symbol=False),
        },
        {
            "op": "stock_extended_hours",
            "remote": "stock_extended_hours",
            "category": "market",
            "description": (
                "TradingMCP: Real-time US stock pre-market and after-hours (post-market) session "
                "prices and percentage changes vs regular/previous close."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="US stock or ETF ticker (e.g. 'NVDA', 'AAPL', 'TSLA', 'SPY').",
                ),
            ],
            "handler": lambda symbol: invoke_tradingmcp("stock_extended_hours", {"symbol": symbol}),
        },
        {
            "op": "options_chain",
            "remote": "stock_options_chain",
            "category": "market",
            "description": (
                "TradingMCP: Full US stock/ETF options chain (calls + puts with strike, bid/ask, "
                "volume, open interest, and implied volatility) for nearest or specified expiry."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="US stock or ETF ticker (e.g. 'AAPL', 'NVDA', 'SPY').",
                ),
                ToolParameter(
                    name="expiry",
                    type="string",
                    description="Optional expiration date in YYYY-MM-DD format; omit for nearest expiry.",
                    required=False,
                ),
            ],
            "handler": lambda symbol, expiry=None: invoke_tradingmcp(
                "stock_options_chain",
                {"symbol": symbol, **({"expiry": expiry} if expiry else {})},
            ),
        },
        {
            "op": "unusual_options_activity",
            "remote": "stock_options_unusual_activity",
            "category": "market",
            "description": (
                "TradingMCP: Institutional US options positioning screener ranking top strikes by "
                "Volume / Open-Interest (V/OI) ratio plus aggregate put/call volume ratio."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="US stock or ETF ticker (e.g. 'NVDA', 'TSLA', 'AAPL', 'SPY').",
                ),
                ToolParameter(
                    name="top_n",
                    type="integer",
                    description="Number of top unusual contracts to return (default: 10).",
                    required=False,
                    default=10,
                ),
                ToolParameter(
                    name="min_volume",
                    type="integer",
                    description="Minimum contract volume floor to filter noise (default: 100).",
                    required=False,
                    default=100,
                ),
                ToolParameter(
                    name="expiries",
                    type="integer",
                    description="Number of nearest expirations to scan (default: 4).",
                    required=False,
                    default=4,
                ),
            ],
            "handler": lambda symbol, top_n=10, min_volume=100, expiries=4: invoke_tradingmcp(
                "stock_options_unusual_activity",
                {"symbol": symbol, "top_n": top_n, "min_volume": min_volume, "expiries": expiries},
            ),
        },
        {
            "op": "smart_money_analysis",
            "remote": "smart_money_analysis",
            "category": "analysis",
            "description": (
                "TradingMCP: Institutional accumulation / distribution proxy from OHLCV history "
                "(MCDX banker/hot-money/retail RSI decomposition, Banker Fund Oscillator, "
                "CMF20+MFI14+OBV Volume-Flow composite score 0-100, and consensus vote)."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="DSA stock code or Yahoo ticker (e.g. 'AAPL', '2330.TW', 'hk00700', '600519', 'SPY').",
                ),
                ToolParameter(
                    name="exchange",
                    type="string",
                    description="Market hint ('US' default; use 'EGX', 'BIST', or 'TADAWUL' for bare regional tickers).",
                    required=False,
                    default="US",
                ),
                ToolParameter(
                    name="period",
                    type="string",
                    description="History lookback window.",
                    required=False,
                    default="6mo",
                    enum=_PERIODS,
                ),
                ToolParameter(
                    name="interval",
                    type="string",
                    description="Bar interval ('1d' or '1h').",
                    required=False,
                    default="1d",
                    enum=_INTERVALS,
                ),
            ],
            "handler": lambda symbol, exchange="US", period="6mo", interval="1d": invoke_tradingmcp(
                "smart_money_analysis",
                {"symbol": symbol, "exchange": exchange, "period": period, "interval": interval},
            ),
        },
        {
            "op": "egx_smart_money_scanner",
            "remote": "egx_smart_money_scanner",
            "category": "analysis",
            "description": "TradingMCP: Rank Egyptian Exchange (EGX) index constituents by smart-money accumulation score.",
            "parameters": [
                ToolParameter(
                    name="index",
                    type="string",
                    description="EGX index name.",
                    required=False,
                    default="EGX30",
                    enum=["EGX30", "EGX70", "EGX100", "SHARIAH33", "EGX35LV", "TAMAYUZ"],
                ),
                ToolParameter(
                    name="limit",
                    type="integer",
                    description="Max ranked constituents to return (default: 10).",
                    required=False,
                    default=10,
                ),
                ToolParameter(
                    name="period",
                    type="string",
                    description="History lookback window.",
                    required=False,
                    default="6mo",
                    enum=_PERIODS,
                ),
                ToolParameter(
                    name="min_score",
                    type="number",
                    description="Minimum volume-flow composite score filter (0-100).",
                    required=False,
                    default=0.0,
                ),
            ],
            "handler": lambda index="EGX30", limit=10, period="6mo", min_score=0.0: invoke_tradingmcp(
                "egx_smart_money_scanner",
                {"index": index, "limit": limit, "period": period, "min_score": min_score},
                normalize_symbol=False,
            ),
        },
        {
            "op": "backtest_strategy",
            "remote": "backtest_strategy",
            "category": "analysis",
            "description": (
                "TradingMCP: Backtest one of 9 quantitative trading strategies on historical OHLCV "
                "with commission/slippage simulation, Sharpe, Calmar, Max Drawdown, Win Rate, "
                "Profit Factor, Expectancy, and optional trade log."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="DSA stock code or Yahoo ticker (e.g. 'AAPL', 'SPY', '2330.TW', 'hk00700', '600519', 'BTC-USD').",
                ),
                ToolParameter(
                    name="strategy",
                    type="string",
                    description="Quantitative strategy to backtest (rsi_pullback & triple_ema require period >= '1y').",
                    enum=_STRATEGIES_ALL,
                ),
                ToolParameter(
                    name="period",
                    type="string",
                    description="Backtest lookback period.",
                    required=False,
                    default="1y",
                    enum=_PERIODS,
                ),
                ToolParameter(
                    name="initial_capital",
                    type="number",
                    description="Starting capital (default: 10000.0).",
                    required=False,
                    default=10000.0,
                ),
                ToolParameter(
                    name="commission_pct",
                    type="number",
                    description="Per-side commission percentage (default: 0.1).",
                    required=False,
                    default=0.1,
                ),
                ToolParameter(
                    name="slippage_pct",
                    type="number",
                    description="Per-side slippage percentage (default: 0.05).",
                    required=False,
                    default=0.05,
                ),
                ToolParameter(
                    name="interval",
                    type="string",
                    description="Candle interval ('1d' or '1h').",
                    required=False,
                    default="1d",
                    enum=_INTERVALS,
                ),
                ToolParameter(
                    name="include_trade_log",
                    type="boolean",
                    description="Include per-trade entry/exit log (default: False).",
                    required=False,
                    default=False,
                ),
                ToolParameter(
                    name="include_equity_curve",
                    type="boolean",
                    description="Include bar-by-bar equity curve points (default: False).",
                    required=False,
                    default=False,
                ),
            ],
            "handler": lambda symbol, strategy, period="1y", initial_capital=10000.0, commission_pct=0.1, slippage_pct=0.05, interval="1d", include_trade_log=False, include_equity_curve=False: invoke_tradingmcp(
                "backtest_strategy",
                {
                    "symbol": symbol,
                    "strategy": strategy,
                    "period": period,
                    "initial_capital": initial_capital,
                    "commission_pct": commission_pct,
                    "slippage_pct": slippage_pct,
                    "interval": interval,
                    "include_trade_log": include_trade_log,
                    "include_equity_curve": include_equity_curve,
                },
            ),
        },
        {
            "op": "compare_strategies",
            "remote": "compare_strategies",
            "category": "analysis",
            "description": (
                "TradingMCP: Run all 9 quantitative strategies (RSI, Bollinger, MACD, EMA Cross, "
                "Supertrend, Donchian, RSI Pullback, Keltner Breakout, Triple EMA) on the same "
                "symbol and return a ranked performance leaderboard vs Buy-and-Hold."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="DSA stock code or Yahoo ticker (e.g. 'SPY', 'QQQ', 'AAPL', '2330.TW', 'hk00700', '600519').",
                ),
                ToolParameter(
                    name="period",
                    type="string",
                    description="Backtest window ('1y' or '2y' recommended for SMA200 warmup).",
                    required=False,
                    default="1y",
                    enum=_PERIODS,
                ),
                ToolParameter(
                    name="initial_capital",
                    type="number",
                    description="Starting capital (default: 10000.0).",
                    required=False,
                    default=10000.0,
                ),
                ToolParameter(
                    name="interval",
                    type="string",
                    description="Candle interval ('1d' or '1h').",
                    required=False,
                    default="1d",
                    enum=_INTERVALS,
                ),
            ],
            "handler": lambda symbol, period="1y", initial_capital=10000.0, interval="1d": invoke_tradingmcp(
                "compare_strategies",
                {
                    "symbol": symbol,
                    "period": period,
                    "initial_capital": initial_capital,
                    "interval": interval,
                },
            ),
        },
        {
            "op": "walk_forward_backtest",
            "remote": "walk_forward_backtest_strategy",
            "category": "analysis",
            "description": (
                "TradingMCP: Rolling multi-fold Walk-Forward out-of-sample validation to detect "
                "strategy overfitting (returns ROBUST / MODERATE / WEAK / OVERFITTED verdict)."
            ),
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="DSA stock code or Yahoo ticker (e.g. 'SPY', 'QQQ', 'AAPL', '2330.TW', '600519').",
                ),
                ToolParameter(
                    name="strategy",
                    type="string",
                    description="Strategy to validate out-of-sample.",
                    enum=_STRATEGIES_WALK_FORWARD,
                ),
                ToolParameter(
                    name="period",
                    type="string",
                    description="Total history period (default '2y' recommended).",
                    required=False,
                    default="2y",
                    enum=_PERIODS,
                ),
                ToolParameter(
                    name="initial_capital",
                    type="number",
                    description="Starting capital per fold (default: 10000.0).",
                    required=False,
                    default=10000.0,
                ),
                ToolParameter(
                    name="commission_pct",
                    type="number",
                    description="Per-side commission % (default: 0.1).",
                    required=False,
                    default=0.1,
                ),
                ToolParameter(
                    name="slippage_pct",
                    type="number",
                    description="Per-side slippage % (default: 0.05).",
                    required=False,
                    default=0.05,
                ),
                ToolParameter(
                    name="n_splits",
                    type="integer",
                    description="Number of walk-forward folds (default: 3, max: 10).",
                    required=False,
                    default=3,
                ),
                ToolParameter(
                    name="train_ratio",
                    type="number",
                    description="In-sample training fraction per fold (default: 0.7).",
                    required=False,
                    default=0.7,
                ),
                ToolParameter(
                    name="interval",
                    type="string",
                    description="Candle interval ('1d' or '1h').",
                    required=False,
                    default="1d",
                    enum=_INTERVALS,
                ),
            ],
            "handler": lambda symbol, strategy, period="2y", initial_capital=10000.0, commission_pct=0.1, slippage_pct=0.05, n_splits=3, train_ratio=0.7, interval="1d": invoke_tradingmcp(
                "walk_forward_backtest_strategy",
                {
                    "symbol": symbol,
                    "strategy": strategy,
                    "period": period,
                    "initial_capital": initial_capital,
                    "commission_pct": commission_pct,
                    "slippage_pct": slippage_pct,
                    "n_splits": n_splits,
                    "train_ratio": train_ratio,
                    "interval": interval,
                },
            ),
        },
        {
            "op": "market_sentiment",
            "remote": "market_sentiment",
            "category": "market",
            "description": "TradingMCP: Entity-level financial news sentiment via Marketaux (requires MARKETAUX_API_TOKEN).",
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="Asset symbol (e.g. 'AAPL', 'NVDA', 'BTC').",
                ),
                ToolParameter(
                    name="category",
                    type="string",
                    description="Asset news category.",
                    required=False,
                    default="all",
                    enum=["all", "stocks", "crypto"],
                ),
                ToolParameter(
                    name="limit",
                    type="integer",
                    description="Maximum articles to score (default: 20).",
                    required=False,
                    default=20,
                ),
            ],
            "handler": lambda symbol, category="all", limit=20: invoke_tradingmcp(
                "market_sentiment",
                {"symbol": symbol, "category": category, "limit": limit},
                normalize_symbol=False,
            ),
        },
        {
            "op": "financial_news",
            "remote": "financial_news",
            "category": "market",
            "description": "TradingMCP: Real-time licensed financial news feed via Marketaux (requires MARKETAUX_API_TOKEN).",
            "parameters": [
                ToolParameter(
                    name="symbol",
                    type="string",
                    description="Optional symbol filter (e.g. 'AAPL', 'BTC'); omit for general market news.",
                    required=False,
                    default="",
                ),
                ToolParameter(
                    name="category",
                    type="string",
                    description="News category.",
                    required=False,
                    default="stocks",
                    enum=["stocks", "crypto", "all"],
                ),
                ToolParameter(
                    name="limit",
                    type="integer",
                    description="Max headlines to return (default: 10).",
                    required=False,
                    default=10,
                ),
            ],
            "handler": lambda symbol="", category="stocks", limit=10: invoke_tradingmcp(
                "financial_news",
                {"symbol": symbol or None, "category": category, "limit": limit},
                normalize_symbol=False,
            ),
        },
    ]


def tradingmcp_tool_names(*operations: str) -> List[str]:
    """Return ``tradingmcp_<op>`` tool names for specialist allowlists when available."""
    if not is_tradingmcp_available():
        return []
    catalogue = _build_tool_catalogue()
    available = {entry["op"] for entry in catalogue}
    selected = list(operations) if operations else [entry["op"] for entry in catalogue]
    unknown = [op for op in selected if op not in available]
    if unknown:
        raise ValueError(f"Unknown TradingMCP operation in specialist tool selection: {unknown}")
    return [f"tradingmcp_{op}" for op in selected]


def build_tradingmcp_tools() -> List[ToolDefinition]:
    """Build read-only DSA ToolDefinitions backed by TradingMCP."""
    if not is_tradingmcp_available():
        logger.info("[tradingmcp_tools] tradingmcp package not installed and TRADINGMCP_SERVER_URL unset; tools disabled")
        return []

    definitions: List[ToolDefinition] = []
    for entry in _build_tool_catalogue():
        definitions.append(
            ToolDefinition(
                name=f"tradingmcp_{entry['op']}",
                description=entry["description"],
                parameters=entry["parameters"],
                handler=entry["handler"],
                category=entry["category"],
                policy=_NETWORK_READ_POLICY,
                timeout_seconds=35,
            )
        )
    return definitions


ALL_TRADINGMCP_TOOLS: List[ToolDefinition] = build_tradingmcp_tools()
TRADINGMCP_MARKET_TOOLS: List[ToolDefinition] = [t for t in ALL_TRADINGMCP_TOOLS if t.category == "market"]
TRADINGMCP_ANALYSIS_TOOLS: List[ToolDefinition] = [t for t in ALL_TRADINGMCP_TOOLS if t.category == "analysis"]

