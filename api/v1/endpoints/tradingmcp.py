# -*- coding: utf-8 -*-
"""TradingMCP × DSA unified quantitative & fusion analysis endpoints."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from src.agent.tools.tradingmcp_tools import (
    ALL_TRADINGMCP_TOOLS,
    invoke_tradingmcp,
    is_tradingmcp_available,
    normalize_dsa_to_tradingmcp_symbol,
)
from src.mcp_server import resolve_stock_query

logger = logging.getLogger(__name__)

router = APIRouter()


class TradingMCPBacktestRequest(BaseModel):
    symbol: str = Field(..., description="DSA multi-market code or Yahoo ticker (e.g. AAPL, SPY, 2330.TW, hk00700, 600519)")
    mode: Literal["single", "compare", "walk_forward"] = Field(
        default="compare",
        description="Backtest mode: single strategy, 9-strategy comparison race, or walk-forward out-of-sample audit",
    )
    strategy: str = Field(
        default="bollinger",
        description="Strategy identifier (used when mode is 'single' or 'walk_forward')",
    )
    period: Literal["1mo", "3mo", "6mo", "1y", "2y"] = Field(default="1y")
    interval: Literal["1d", "1h"] = Field(default="1d")
    initial_capital: float = Field(default=10000.0, gt=0)
    n_splits: int = Field(default=3, ge=2, le=10)
    include_trade_log: bool = Field(default=False)


@router.get("/status", summary="TradingMCP integration status and registered tools")
def get_tradingmcp_status() -> Dict[str, Any]:
    server_url = (os.environ.get("TRADINGMCP_SERVER_URL") or "").strip()
    return {
        "ok": True,
        "available": is_tradingmcp_available(),
        "transport_mode": "mcp_http_with_inprocess_fallback" if server_url else "in_process",
        "configured_server_url": server_url or None,
        "tool_count": len(ALL_TRADINGMCP_TOOLS),
        "tools": [t.name for t in ALL_TRADINGMCP_TOOLS],
    }


@router.post("/backtest", summary="Run TradingMCP backtest, 9-strategy race, or walk-forward validation on any DSA symbol")
def run_tradingmcp_backtest(request: TradingMCPBacktestRequest) -> Dict[str, Any]:
    if not is_tradingmcp_available():
        raise HTTPException(
            status_code=503,
            detail={"error": "tradingmcp_unavailable", "message": "TradingMCP is not available"},
        )

    resolved = resolve_stock_query(request.symbol)
    canonical_code = resolved.get("stock_code") if resolved.get("ok") else request.symbol
    yahoo_symbol = normalize_dsa_to_tradingmcp_symbol(str(canonical_code))

    if request.mode == "single":
        data = invoke_tradingmcp(
            "backtest_strategy",
            {
                "symbol": yahoo_symbol,
                "strategy": request.strategy,
                "period": request.period,
                "interval": request.interval,
                "initial_capital": request.initial_capital,
                "include_trade_log": request.include_trade_log,
            },
            normalize_symbol=False,
        )
    elif request.mode == "walk_forward":
        data = invoke_tradingmcp(
            "walk_forward_backtest_strategy",
            {
                "symbol": yahoo_symbol,
                "strategy": request.strategy,
                "period": request.period if request.period in {"1y", "2y"} else "2y",
                "interval": request.interval,
                "initial_capital": request.initial_capital,
                "n_splits": request.n_splits,
            },
            normalize_symbol=False,
        )
    else:
        data = invoke_tradingmcp(
            "compare_strategies",
            {
                "symbol": yahoo_symbol,
                "period": request.period,
                "interval": request.interval,
                "initial_capital": request.initial_capital,
            },
            normalize_symbol=False,
        )

    return {
        "ok": True,
        "input_symbol": request.symbol,
        "dsa_target": resolved,
        "yahoo_symbol": yahoo_symbol,
        "mode": request.mode,
        "result": data,
    }


@router.get("/fusion/{symbol}", summary="Unified DSA × TradingMCP multi-market fusion snapshot")
def get_dsa_tradingmcp_fusion(
    symbol: str,
    period: Literal["3mo", "6mo", "1y", "2y"] = Query("1y", description="Strategy race lookback period"),
    include_options: bool = Query(True, description="Include US unusual options positioning when applicable"),
) -> Dict[str, Any]:
    """Combine DSA multi-market target & technicals with TradingMCP smart-money, 9-strategy race, walk-forward audit, and US options."""
    if not is_tradingmcp_available():
        raise HTTPException(
            status_code=503,
            detail={"error": "tradingmcp_unavailable", "message": "TradingMCP is not available"},
        )

    resolved = resolve_stock_query(symbol)
    canonical_code = str(resolved.get("stock_code") or symbol)
    yahoo_symbol = normalize_dsa_to_tradingmcp_symbol(canonical_code)

    # 1. DSA native trend/quote tools from ToolRegistry when available
    dsa_trend: Optional[Dict[str, Any]] = None
    try:
        from src.agent.factory import get_tool_registry

        reg = get_tool_registry()
        trend_tool = reg.get("analyze_trend")
        if trend_tool is not None:
            dsa_trend = trend_tool.handler(stock_code=canonical_code)
    except Exception:
        logger.debug("[tradingmcp_api] DSA analyze_trend skipped for %s", canonical_code)

    # 2. TradingMCP quote, smart-money accumulation, 9-strategy race, and walk-forward validation on winner
    quote = invoke_tradingmcp("yahoo_price", {"symbol": yahoo_symbol}, normalize_symbol=False)
    smart_money = invoke_tradingmcp(
        "smart_money_analysis",
        {"symbol": yahoo_symbol, "exchange": "US", "period": "6mo"},
        normalize_symbol=False,
    )
    if isinstance(smart_money, dict):
        if isinstance(smart_money.get("mcdx_style"), dict):
            smart_money["mcdx_style"].pop("series_tail", None)
        if isinstance(smart_money.get("banker_fund_oscillator"), dict):
            smart_money["banker_fund_oscillator"].pop("series_tail", None)

    strategy_race = invoke_tradingmcp(
        "compare_strategies",
        {"symbol": yahoo_symbol, "period": period, "interval": "1d"},
        normalize_symbol=False,
    )

    winner = strategy_race.get("winner") if isinstance(strategy_race, dict) else None
    wf_candidate = winner if winner not in {None, "rsi_pullback", "triple_ema"} else "bollinger"
    walk_forward = invoke_tradingmcp(
        "walk_forward_backtest_strategy",
        {"symbol": yahoo_symbol, "strategy": wf_candidate, "period": "2y", "n_splits": 4},
        normalize_symbol=False,
    )

    is_us_equity = bool(yahoo_symbol.isalpha() and len(yahoo_symbol) <= 5)
    extended_hours = (
        invoke_tradingmcp("stock_extended_hours", {"symbol": yahoo_symbol}, normalize_symbol=False)
        if is_us_equity
        else None
    )
    unusual_options = (
        invoke_tradingmcp(
            "stock_options_unusual_activity",
            {"symbol": yahoo_symbol, "top_n": 5, "expiries": 2},
            normalize_symbol=False,
        )
        if (is_us_equity and include_options)
        else None
    )

    return {
        "ok": True,
        "input_symbol": symbol,
        "dsa_resolved_target": resolved,
        "yahoo_symbol": yahoo_symbol,
        "dsa_technical_trend": dsa_trend,
        "tradingmcp": {
            "quote": quote,
            "extended_hours": extended_hours,
            "smart_money_6mo": smart_money,
            "strategy_race": {
                "period": period,
                "buy_and_hold_return_pct": strategy_race.get("buy_and_hold_return_pct") if isinstance(strategy_race, dict) else None,
                "winner": winner,
                "top_3": (strategy_race.get("ranking") or [])[:3] if isinstance(strategy_race, dict) else [],
            },
            "walk_forward_2y": {
                "strategy_tested": wf_candidate,
                "avg_train_return_pct": walk_forward.get("avg_train_return_pct") if isinstance(walk_forward, dict) else None,
                "avg_test_return_pct": walk_forward.get("avg_test_return_pct") if isinstance(walk_forward, dict) else None,
                "robustness_score": walk_forward.get("robustness_score") if isinstance(walk_forward, dict) else None,
                "verdict": walk_forward.get("verdict") if isinstance(walk_forward, dict) else None,
            },
            "unusual_options": unusual_options,
        },
    }


@router.get("/reversion-signal", summary="Calibrated mean-reversion (Model A-VT) live signal & action levels")
def get_reversion_signals(
    symbols: str = Query("MUU,MVLL,SOXL", description="Comma-separated symbols (default: MUU,MVLL,SOXL)"),
    z_entry: float = Query(-2.0, le=-0.5, ge=-4.0, description="Z-Score(20) oversold entry threshold"),
    z_exit: float = Query(0.5, ge=-0.5, le=3.0, description="Z-Score(20) mean-reversion exit threshold"),
    atr_stop_mult: float = Query(2.0, ge=0.5, le=5.0, description="ATR(14) hard stop multiplier"),
    max_hold: int = Query(18, ge=3, le=60, description="Maximum holding trading days (time stop)"),
    target_vol: float = Query(0.45, gt=0.05, le=1.5, description="Target annualized sleeve volatility for sizing"),
) -> Dict[str, Any]:
    from src.services.calibrated_reversion_service import (
        DEFAULT_REVERSION_WATCHLIST,
        evaluate_reversion_signal,
    )

    sym_list = [s.strip() for s in (symbols or "").split(",") if s.strip()] or list(DEFAULT_REVERSION_WATCHLIST)
    items = [
        evaluate_reversion_signal(
            sym,
            z_entry=z_entry,
            z_exit=z_exit,
            atr_stop_mult=atr_stop_mult,
            max_hold=max_hold,
            target_vol=target_vol,
        )
        for sym in sym_list[:12]
    ]
    return {
        "ok": True,
        "strategy": "calibrated_leveraged_reversion_model_a_vt",
        "params": {
            "z_entry": z_entry,
            "z_exit": z_exit,
            "atr_stop_mult": atr_stop_mult,
            "max_hold": max_hold,
            "target_vol": target_vol,
        },
        "count": len(items),
        "signals": items,
    }


@router.get("/gold-crypto-signals", summary="High-winrate gold, metals, and crypto backtest & live entry scanner")
def get_gold_crypto_signals(
    symbols: str = Query(
        "GC=F,GLD,SI=F,BTC-USD,ETH-USD,SOL-USD",
        description="Comma-separated gold/metal/crypto symbols",
    ),
    period: Literal["1y", "2y"] = Query("2y", description="Backtest lookback window"),
) -> Dict[str, Any]:
    from src.services.calibrated_reversion_service import (
        DEFAULT_GOLD_CRYPTO_WATCHLIST,
        scan_high_winrate_assets,
    )

    sym_list = [s.strip() for s in (symbols or "").split(",") if s.strip()] or list(DEFAULT_GOLD_CRYPTO_WATCHLIST)
    return scan_high_winrate_assets(sym_list[:10], period=period)


@router.get("/market-briefing", summary="Daily TW/US market open-close overview & industry rotation briefing")
def get_market_briefing(
    session: Literal["all", "us", "tw"] = Query("all", description="Market session scope: all, us, or tw"),
) -> Dict[str, Any]:
    from src.services.calibrated_reversion_service import generate_market_session_briefing

    return generate_market_session_briefing(session=session)

