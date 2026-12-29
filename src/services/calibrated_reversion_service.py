# -*- coding: utf-8 -*-
"""Calibrated mean-reversion, high-winrate gold/crypto scanner, and TW/US briefing engine.

Zero-API-key quantitative service combining DSA multi-market symbol resolution
with TradingMCP's OHLCV, indicators, backtesting, smart-money, and crypto pulse
primitives.
"""

from __future__ import annotations

import concurrent.futures
import logging
import math
import statistics
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from src.agent.tools.tradingmcp_tools import normalize_dsa_to_tradingmcp_symbol
except Exception:
    def normalize_dsa_to_tradingmcp_symbol(symbol: str, exchange: str = "") -> str:  # type: ignore[misc]
        raw = (symbol or "").strip().upper()
        if raw.startswith("HK") and raw[2:].isdigit():
            return f"{(raw[2:].lstrip('0') or '0').zfill(4)}.HK"
        if raw.isdigit() and len(raw) == 6:
            return f"{raw}.SS" if raw.startswith(("51", "52", "56", "58", "600", "601", "603", "605", "688", "689")) else f"{raw}.SZ"
        return raw

logger = logging.getLogger(__name__)

_COMM_PCT = 0.10
_SLIP_PCT = 0.05
_RISK_FREE = 0.04

DEFAULT_REVERSION_WATCHLIST = ("MUU", "MVLL", "SOXL")
DEFAULT_GOLD_CRYPTO_WATCHLIST = ("GC=F", "GLD", "SI=F", "BTC-USD", "ETH-USD", "SOL-USD")

US_MACRO_BENCHMARKS = [
    ("^GSPC", "S&P 500"),
    ("^IXIC", "Nasdaq Composite"),
    ("^DJI", "Dow Jones"),
    ("^SOX", "PHLX Semiconductor"),
    ("^VIX", "VIX Volatility"),
    ("^TNX", "US 10Y Treasury Yield"),
    ("USDTWD=X", "USD/TWD FX"),
]

US_SECTOR_ETFS = [
    ("SMH", "Semiconductors"),
    ("XLK", "Technology"),
    ("XLC", "Communication Services"),
    ("XLF", "Financials"),
    ("XLE", "Energy"),
    ("XLI", "Industrials"),
    ("XLV", "Health Care"),
    ("XLY", "Consumer Discretionary"),
    ("XLP", "Consumer Staples"),
    ("XLU", "Utilities"),
    ("XLB", "Materials"),
    ("XLRE", "Real Estate"),
]

TW_CORE_WATCHLIST = [
    ("^TWII", "TAIEX", "Index"),
    ("0050.TW", "Yuanta Taiwan Top 50", "Index ETF"),
    ("2330.TW", "TSMC", "Semiconductor"),
    ("2454.TW", "MediaTek", "Semiconductor"),
    ("2303.TW", "UMC", "Semiconductor"),
    ("3711.TW", "ASE Technology", "Semiconductor"),
    ("2317.TW", "Hon Hai (Foxconn)", "AI Server / EMS"),
    ("2382.TW", "Quanta Computer", "AI Server / EMS"),
    ("2308.TW", "Delta Electronics", "AI Power / Thermal"),
    ("3231.TW", "Wistron", "AI Server / EMS"),
    ("2881.TW", "Fubon Financial", "Financials"),
    ("2882.TW", "Cathay Financial", "Financials"),
    ("2603.TW", "Evergreen Marine", "Shipping"),
]


def _compute_indicators(candles: List[Dict[str, Any]]) -> Dict[str, List[Optional[float]]]:
    from tradingmcp.core.services.indicators_calc import calc_atr, calc_bollinger, calc_rsi, calc_sma

    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    n = len(candles)

    sma5 = calc_sma(closes, 5)
    sma10 = calc_sma(closes, 10)
    sma20 = calc_sma(closes, 20)
    sma50 = calc_sma(closes, 50)
    rsi2 = calc_rsi(closes, 2)
    rsi14 = calc_rsi(closes, 14)
    atr14 = calc_atr(highs, lows, closes, 14)
    bb20 = calc_bollinger(closes, 20, 2.0)

    z20: List[Optional[float]] = [None] * n
    sd20: List[Optional[float]] = [None] * n
    for i in range(19, n):
        win = closes[i - 19 : i + 1]
        mu = sum(win) / 20.0
        sd = math.sqrt(sum((x - mu) ** 2 for x in win) / 20.0)
        sd20[i] = sd
        z20[i] = (closes[i] - mu) / sd if sd > 1e-9 else 0.0

    dev20 = [
        ((closes[i] - sma20[i]) / sma20[i] * 100.0) if (sma20[i] and sma20[i] > 0) else None
        for i in range(n)
    ]
    return {
        "close": closes,
        "sma5": sma5,
        "sma10": sma10,
        "sma20": sma20,
        "sma50": sma50,
        "rsi2": rsi2,
        "rsi14": rsi14,
        "atr14": atr14,
        "bb_upper": bb20["upper"],
        "bb_mid": bb20["middle"],
        "bb_lower": bb20["lower"],
        "z20": z20,
        "sd20": sd20,
        "dev20": dev20,
    }


def simulate_calibrated_reversion_trades(
    candles: List[Dict[str, Any]],
    ind: Dict[str, List[Optional[float]]],
    *,
    start_idx: int = 21,
    end_idx: Optional[int] = None,
    z_entry: float = -2.0,
    z_exit: float = 0.5,
    atr_stop_mult: float = 2.0,
    max_hold: int = 18,
    cooldown_after_stop: int = 2,
    target_vol: Optional[float] = 0.45,
    initial_capital: float = 10000.0,
) -> Dict[str, Any]:
    """Run Model A / Model A-VT calibrated Z-Score reversion backtest on OHLCV bars."""
    end_i = len(candles) if end_idx is None else min(end_idx, len(candles))
    s_i = max(start_idx, 21)
    if end_i - s_i < 5:
        return {"error": "insufficient_bars"}

    capital = initial_capital
    pos: Optional[Dict[str, Any]] = None
    cooldown_until = -1
    peak = initial_capital
    max_dd = 0.0
    closed_returns: List[float] = []
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []

    for i in range(s_i, end_i):
        c = candles[i]
        px = c["close"]
        z = ind["z20"][i]
        atr = ind["atr14"][i]

        if pos is not None:
            exit_px: Optional[float] = None
            reason = ""
            if c["low"] <= pos["stop_price"]:
                exit_px = min(c["open"], pos["stop_price"])
                reason = "atr_stop"
                cooldown_until = i + cooldown_after_stop
            elif z is not None and z >= z_exit:
                exit_px = px
                reason = "mean_reverted"
            elif (i - pos["entry_idx"]) >= max_hold:
                exit_px = px
                reason = "time_stop"

            if exit_px is not None:
                proceeds = pos["shares"] * exit_px * (1.0 - (_COMM_PCT + _SLIP_PCT) / 100.0)
                trade_ret = (proceeds / pos["allocated"] - 1.0) * 100.0 if pos["allocated"] > 0 else 0.0
                capital = pos["cash_reserve"] + proceeds
                closed_returns.append(trade_ret)
                trades.append(
                    {
                        "entry_date": pos["entry_date"],
                        "entry_price": round(pos["entry_price"], 4),
                        "exit_date": c["date"],
                        "exit_price": round(exit_px, 4),
                        "holding_days": i - pos["entry_idx"],
                        "position_weight_pct": round(pos["weight"] * 100.0, 1),
                        "return_pct": round(trade_ret, 2),
                        "exit_reason": reason,
                        "capital_after": round(capital, 2),
                    }
                )
                pos = None
                cur_eq = capital
            else:
                cur_eq = pos["cash_reserve"] + pos["shares"] * px
        else:
            if i > cooldown_until and z is not None and atr is not None and atr > 0 and z <= z_entry:
                # 20-day realized annualized volatility for position sizing
                if target_vol is not None and i >= 20:
                    rets = [
                        candles[k]["close"] / candles[k - 1]["close"] - 1.0
                        for k in range(i - 19, i + 1)
                        if candles[k - 1]["close"] > 0
                    ]
                    rvol = statistics.stdev(rets) * math.sqrt(252) if len(rets) > 1 else 1.0
                    weight = min(1.0, target_vol / max(rvol, 0.20))
                else:
                    weight = 1.0
                allocated = capital * weight
                cash_reserve = capital - allocated
                shares = allocated * (1.0 - (_COMM_PCT + _SLIP_PCT) / 100.0) / px
                stop_price = max(px - atr_stop_mult * atr, 0.01)
                pos = {
                    "entry_idx": i,
                    "entry_date": c["date"],
                    "entry_price": px,
                    "stop_price": stop_price,
                    "allocated": allocated,
                    "cash_reserve": cash_reserve,
                    "shares": shares,
                    "weight": weight,
                }
            cur_eq = capital if pos is None else (pos["cash_reserve"] + pos["shares"] * px)

        peak = max(peak, cur_eq)
        if peak > 0:
            max_dd = min(max_dd, (cur_eq / peak - 1.0) * 100.0)
        equity_curve.append({"date": c["date"], "equity": round(cur_eq, 2)})

    # Force mark-to-market exit if still open at final bar
    if pos is not None:
        last_c = candles[end_i - 1]
        proceeds = pos["shares"] * last_c["close"] * (1.0 - (_COMM_PCT + _SLIP_PCT) / 100.0)
        trade_ret = (proceeds / pos["allocated"] - 1.0) * 100.0 if pos["allocated"] > 0 else 0.0
        capital = pos["cash_reserve"] + proceeds
        closed_returns.append(trade_ret)
        trades.append(
            {
                "entry_date": pos["entry_date"],
                "entry_price": round(pos["entry_price"], 4),
                "exit_date": last_c["date"],
                "exit_price": round(last_c["close"], 4),
                "holding_days": (end_i - 1) - pos["entry_idx"],
                "position_weight_pct": round(pos["weight"] * 100.0, 1),
                "return_pct": round(trade_ret, 2),
                "exit_reason": "open_mark_to_market",
                "capital_after": round(capital, 2),
            }
        )
        equity_curve[-1]["equity"] = round(capital, 2)

    bh_ret = (candles[end_i - 1]["close"] / candles[s_i]["close"] - 1.0) * 100.0
    total_ret = (equity_curve[-1]["equity"] / initial_capital - 1.0) * 100.0
    drets = [
        equity_curve[k]["equity"] / equity_curve[k - 1]["equity"] - 1.0
        for k in range(1, len(equity_curve))
        if equity_curve[k - 1]["equity"] > 0
    ]
    ann_vol = statistics.stdev(drets) * math.sqrt(252) * 100.0 if len(drets) > 1 else 0.0
    sharpe = (statistics.mean(drets) * 252 - _RISK_FREE) / (ann_vol / 100.0) if ann_vol > 1e-6 else 0.0
    n_trades = len(closed_returns)
    wins = [r for r in closed_returns if r > 0]
    losses = [r for r in closed_returns if r <= 0]
    win_rate = (len(wins) / n_trades * 100.0) if n_trades else 0.0
    gross_loss = abs(sum(losses))
    pf = (sum(wins) / gross_loss) if gross_loss > 1e-9 else (99.0 if wins else 0.0)

    return {
        "date_from": candles[s_i]["date"],
        "date_to": candles[end_i - 1]["date"],
        "bars": end_i - s_i,
        "buy_and_hold_pct": round(bh_ret, 2),
        "total_return_pct": round(total_ret, 2),
        "alpha_vs_bh_pct": round(total_ret - bh_ret, 2),
        "annualized_vol_pct": round(ann_vol, 1),
        "sharpe_ratio": round(sharpe, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "total_trades": n_trades,
        "win_rate_pct": round(win_rate, 1),
        "profit_factor": round(pf, 2),
        "final_capital": equity_curve[-1]["equity"],
        "recent_trades": trades[-5:],
    }


def evaluate_reversion_signal(
    symbol: str,
    *,
    z_entry: float = -2.0,
    z_exit: float = 0.5,
    atr_stop_mult: float = 2.0,
    max_hold: int = 18,
    target_vol: float = 0.45,
    period: str = "2y",
) -> Dict[str, Any]:
    """Compute live calibrated mean-reversion signal, action levels, and backtest metrics."""
    from tradingmcp.core.services.backtest_service import _fetch_ohlcv
    from tradingmcp.core.services.smart_money_service import analyze_smart_money

    yahoo_sym = normalize_dsa_to_tradingmcp_symbol(symbol)
    try:
        candles = _fetch_ohlcv(yahoo_sym, period, "1d")
    except Exception as exc:
        logger.warning("[calibrated_reversion] failed to fetch OHLCV for %s", yahoo_sym)
        return {"ok": False, "symbol": symbol, "yahoo_symbol": yahoo_sym, "error": str(exc)}

    if len(candles) < 30:
        return {"ok": False, "symbol": symbol, "yahoo_symbol": yahoo_sym, "error": "Insufficient history"}

    ind = _compute_indicators(candles)
    last_i = len(candles) - 1
    last_c = candles[last_i]
    prev_c = candles[last_i - 1]
    px = last_c["close"]
    chg_1d = (px / prev_c["close"] - 1.0) * 100.0 if prev_c["close"] > 0 else 0.0
    chg_5d = (px / candles[max(0, last_i - 5)]["close"] - 1.0) * 100.0 if last_i >= 5 else 0.0

    sma5 = ind["sma5"][last_i] or px
    sma10 = ind["sma10"][last_i] or px
    sma20 = ind["sma20"][last_i] or px
    sma50 = ind["sma50"][last_i]
    sd20 = ind["sd20"][last_i] or 0.0
    z20 = ind["z20"][last_i] if ind["z20"][last_i] is not None else 0.0
    rsi2 = ind["rsi2"][last_i] if ind["rsi2"][last_i] is not None else 50.0
    rsi14 = ind["rsi14"][last_i] if ind["rsi14"][last_i] is not None else 50.0
    atr14 = ind["atr14"][last_i] or (px * 0.05)

    rets20 = [
        candles[k]["close"] / candles[k - 1]["close"] - 1.0
        for k in range(max(1, last_i - 19), last_i + 1)
        if candles[k - 1]["close"] > 0
    ]
    rvol20 = statistics.stdev(rets20) * math.sqrt(252) if len(rets20) > 1 else 0.5
    pos_weight_pct = round(min(100.0, target_vol / max(rvol20, 0.20) * 100.0), 1)

    entry_trigger_px = max(sma20 + z_entry * sd20, 0.01)
    exit_target_px = sma20 + z_exit * sd20
    hard_stop_at_entry = max(entry_trigger_px - atr_stop_mult * atr14, 0.01)
    hard_stop_now = max(px - atr_stop_mult * atr14, 0.01)

    if z20 <= z_entry:
        signal_status = "TRIGGERED_BUY"
    elif z20 <= (z_entry + 0.5) or rsi2 <= 10.0:
        signal_status = "NEAR_ENTRY_WATCH"
    elif z20 >= z_exit:
        signal_status = "MEAN_REVERTED_EXIT"
    else:
        signal_status = "WAIT_WATCH"

    full_vt = simulate_calibrated_reversion_trades(
        candles, ind, z_entry=z_entry, z_exit=z_exit, atr_stop_mult=atr_stop_mult,
        max_hold=max_hold, target_vol=target_vol,
    )
    idx_6m = max(21, len(candles) - 127)
    recent_6m_full = simulate_calibrated_reversion_trades(
        candles, ind, start_idx=idx_6m, z_entry=z_entry, z_exit=z_exit,
        atr_stop_mult=atr_stop_mult, max_hold=max_hold, target_vol=None,
    )
    recent_6m_vt = simulate_calibrated_reversion_trades(
        candles, ind, start_idx=idx_6m, z_entry=z_entry, z_exit=z_exit,
        atr_stop_mult=atr_stop_mult, max_hold=max_hold, target_vol=target_vol,
    )

    smart_money: Dict[str, Any] = {}
    try:
        sm = analyze_smart_money(yahoo_sym, "US", "6mo", "1d")
        if isinstance(sm, dict) and not sm.get("error"):
            smart_money = {
                "consensus": sm.get("consensus"),
                "volume_flow_score": (sm.get("volume_flow_composite") or {}).get("score"),
                "bfo_state": (sm.get("banker_fund_oscillator") or {}).get("state"),
                "bfo_value": (sm.get("banker_fund_oscillator") or {}).get("oscillator"),
            }
    except Exception:
        logger.debug("[calibrated_reversion] smart_money unavailable for %s", yahoo_sym)

    return {
        "ok": True,
        "symbol": symbol,
        "yahoo_symbol": yahoo_sym,
        "as_of": last_c["date"],
        "price": round(px, 4),
        "change_1d_pct": round(chg_1d, 2),
        "change_5d_pct": round(chg_5d, 2),
        "signal_status": signal_status,
        "indicators": {
            "sma5": round(sma5, 3),
            "sma10": round(sma10, 3),
            "sma20": round(sma20, 3),
            "sma50": round(sma50, 3) if sma50 is not None else None,
            "z20": round(z20, 2),
            "dev20_pct": round(ind["dev20"][last_i], 2) if ind["dev20"][last_i] is not None else None,
            "rsi2": round(rsi2, 1),
            "rsi14": round(rsi14, 1),
            "atr14": round(atr14, 3),
            "atr14_pct": round(atr14 / px * 100.0, 2),
            "realized_vol20_ann_pct": round(rvol20 * 100.0, 1),
            "regime": "BULL" if (sma50 is not None and px > sma50) else "BEAR",
        },
        "action_levels": {
            "entry_trigger_z_price": round(entry_trigger_px, 2),
            "distance_to_entry_pct": round((entry_trigger_px / px - 1.0) * 100.0, 2),
            "mean_target_sma20": round(sma20, 2),
            "mean_target_z_exit": round(exit_target_px, 2),
            "hard_stop_from_entry": round(hard_stop_at_entry, 2),
            "hard_stop_if_entered_now": round(hard_stop_now, 2),
            "max_hold_days": max_hold,
            "vol_target_position_pct": pos_weight_pct,
        },
        "smart_money": smart_money,
        "backtest_2y_vol_targeted": full_vt,
        "backtest_6m_full_size": recent_6m_full,
        "backtest_6m_vol_targeted": recent_6m_vt,
    }


def _compute_strategy_entry_level(strategy: str, candles: List[Dict[str, Any]], ind: Dict[str, List[Optional[float]]]) -> Dict[str, Any]:
    """Derive concrete next entry trigger, target, stop, and live signal for a selected strategy."""
    last_i = len(candles) - 1
    px = candles[last_i]["close"]
    atr = ind["atr14"][last_i] or (px * 0.03)
    sma20 = ind["sma20"][last_i] or px
    sma50 = ind["sma50"][last_i] or px
    bb_lo = ind["bb_lower"][last_i] or (px * 0.94)
    bb_up = ind["bb_upper"][last_i] or (px * 1.06)
    rsi14 = ind["rsi14"][last_i] if ind["rsi14"][last_i] is not None else 50.0
    z20 = ind["z20"][last_i] if ind["z20"][last_i] is not None else 0.0
    high20 = max(c["high"] for c in candles[max(0, last_i - 19) : last_i + 1])
    low10 = min(c["low"] for c in candles[max(0, last_i - 9) : last_i + 1])

    if strategy in ("calibrated_reversion", "bollinger"):
        entry = bb_lo
        target = sma20 if strategy == "calibrated_reversion" else bb_up
        stop = max(entry - 2.0 * atr, 0.01)
        state = "TRIGGERED_BUY" if px <= entry else ("NEAR_ENTRY" if z20 <= -1.3 else "WAIT_PULLBACK")
        rule = "Close <= BB Lower (Z20 <= -2.0)"
    elif strategy in ("rsi", "rsi_pullback"):
        # Approximate price drop needed for RSI(14) < 40 using 1.0-1.5x ATR pullback from close
        entry = px if rsi14 < 40 else max(px - 1.2 * atr, bb_lo)
        target = max(sma20, px + 2.0 * atr)
        stop = max(entry - 2.0 * atr, 0.01)
        state = "TRIGGERED_BUY" if rsi14 < 40 else ("NEAR_ENTRY" if rsi14 <= 46 else "WAIT_PULLBACK")
        rule = "RSI(14) < 40 oversold entry; exit RSI(14) > 60"
    elif strategy in ("donchian", "keltner_breakout"):
        entry = high20
        target = high20 + 3.0 * atr
        stop = max(low10, entry - 2.0 * atr)
        state = "TRIGGERED_BREAKOUT" if px >= high20 * 0.995 else ("NEAR_BREAKOUT" if px >= high20 * 0.97 else "WAIT_BREAKOUT")
        rule = "20-day breakout above channel high; trail 10-day low / 2x ATR"
    else:
        # Trend-following: supertrend / macd / ema_cross / triple_ema
        entry = sma20 if px >= sma20 else sma20 * 1.005
        target = entry + 3.0 * atr
        stop = max(entry - 2.0 * atr, 0.01)
        state = "UPTREND_PULLBACK_ZONE" if (px >= sma50 and abs(px / sma20 - 1.0) <= 0.03) else ("IN_UPTREND" if px > sma20 else "WAIT_RECLAIM_MA20")
        rule = f"Trend alignment ({strategy}) reclaiming/holding SMA20 support"

    return {
        "signal_state": state,
        "entry_trigger_price": round(entry, 2),
        "take_profit_target": round(target, 2),
        "hard_stop_price": round(stop, 2),
        "distance_to_entry_pct": round((entry / px - 1.0) * 100.0, 2),
        "rule_summary": rule,
    }


def scan_high_winrate_assets(
    symbols: Optional[Sequence[str]] = None,
    *,
    period: str = "2y",
) -> Dict[str, Any]:
    """Scan gold, metals, and crypto for high-winrate backtested strategies & live entry levels."""
    from tradingmcp.core.services.backtest_service import (
        _fetch_ohlcv,
        compare_strategies,
        walk_forward_backtest,
    )
    from tradingmcp.core.services.bitcoin_market_service import get_bitcoin_market_pulse
    from tradingmcp.core.services.smart_money_service import analyze_smart_money

    targets = list(symbols) if symbols else list(DEFAULT_GOLD_CRYPTO_WATCHLIST)

    def _analyze_one(raw_sym: str) -> Dict[str, Any]:
        yahoo_sym = normalize_dsa_to_tradingmcp_symbol(raw_sym)
        try:
            candles = _fetch_ohlcv(yahoo_sym, period, "1d")
            ind = _compute_indicators(candles)
            race_1y = compare_strategies(yahoo_sym, "1y", 10000.0, interval="1d")
            race_2y = compare_strategies(yahoo_sym, "2y", 10000.0, interval="1d")
            cal_2y = simulate_calibrated_reversion_trades(candles, ind, target_vol=None)

            candidates: List[Dict[str, Any]] = []
            for row in (race_2y.get("ranking") or []):
                if row.get("total_trades", 0) >= 2:
                    candidates.append(
                        {
                            "strategy": row["strategy"],
                            "label": row.get("strategy_label", row["strategy"]),
                            "win_rate_pct": float(row.get("win_rate_pct", 0.0)),
                            "total_return_pct": float(row.get("total_return_pct", 0.0)),
                            "sharpe_ratio": float(row.get("sharpe_ratio", 0.0)),
                            "max_drawdown_pct": float(row.get("max_drawdown_pct", 0.0)),
                            "total_trades": int(row.get("total_trades", 0)),
                            "profit_factor": float(row.get("profit_factor", 0.0)),
                        }
                    )
            if not cal_2y.get("error") and cal_2y.get("total_trades", 0) >= 2:
                candidates.append(
                    {
                        "strategy": "calibrated_reversion",
                        "label": "Calibrated Z-Score Reversion (Model A)",
                        "win_rate_pct": float(cal_2y["win_rate_pct"]),
                        "total_return_pct": float(cal_2y["total_return_pct"]),
                        "sharpe_ratio": float(cal_2y["sharpe_ratio"]),
                        "max_drawdown_pct": float(cal_2y["max_drawdown_pct"]),
                        "total_trades": int(cal_2y["total_trades"]),
                        "profit_factor": float(cal_2y["profit_factor"]),
                    }
                )

            # Rank by high win-rate AND positive return / Sharpe (avoid losing high-WR traps)
            def _score_high_wr(c: Dict[str, Any]) -> Tuple[int, float, float]:
                positive_edge = 1 if c["total_return_pct"] > 0 else 0
                return (
                    positive_edge,
                    c["win_rate_pct"] + min(c["sharpe_ratio"] * 10.0, 20.0),
                    c["total_return_pct"],
                )

            candidates.sort(key=_score_high_wr, reverse=True)
            best = candidates[0] if candidates else {}

            wf_info: Dict[str, Any] = {}
            best_name = best.get("strategy", "bollinger")
            wf_strat = "bollinger" if best_name in ("calibrated_reversion", "rsi_pullback", "triple_ema") else best_name
            try:
                wf = walk_forward_backtest(yahoo_sym, wf_strat, "2y", 10000.0, 0.1, 0.05, 4, 0.7, "1d")
                wf_info = {
                    "strategy_audited": wf_strat,
                    "avg_test_return_pct": wf.get("avg_test_return_pct"),
                    "robustness_score": wf.get("robustness_score"),
                    "verdict": wf.get("verdict"),
                }
            except Exception:
                pass

            levels = _compute_strategy_entry_level(best_name, candles, ind)
            last_i = len(candles) - 1
            px = candles[last_i]["close"]
            chg_1d = (px / candles[last_i - 1]["close"] - 1.0) * 100.0 if last_i > 0 else 0.0

            sm_summary: Dict[str, Any] = {}
            try:
                sm = analyze_smart_money(yahoo_sym, "US", "6mo", "1d")
                if isinstance(sm, dict) and not sm.get("error"):
                    sm_summary = {
                        "consensus": (sm.get("consensus") or {}).get("read"),
                        "vfc_score": (sm.get("volume_flow_composite") or {}).get("score"),
                        "bfo_state": (sm.get("banker_fund_oscillator") or {}).get("state"),
                    }
            except Exception:
                pass

            return {
                "ok": True,
                "symbol": raw_sym,
                "yahoo_symbol": yahoo_sym,
                "as_of": candles[last_i]["date"],
                "price": round(px, 2),
                "change_1d_pct": round(chg_1d, 2),
                "rsi14": round(ind["rsi14"][last_i], 1) if ind["rsi14"][last_i] is not None else None,
                "z20": round(ind["z20"][last_i], 2) if ind["z20"][last_i] is not None else None,
                "atr14": round(ind["atr14"][last_i], 2) if ind["atr14"][last_i] is not None else None,
                "buy_and_hold_1y_pct": race_1y.get("buy_and_hold_return_pct"),
                "buy_and_hold_2y_pct": race_2y.get("buy_and_hold_return_pct"),
                "best_high_winrate_strategy": best,
                "top_3_candidates": candidates[:3],
                "walk_forward_audit": wf_info,
                "entry_plan": levels,
                "smart_money": sm_summary,
            }
        except Exception as exc:
            logger.warning("[calibrated_reversion] high-winrate scan failed for %s", yahoo_sym)
            return {"ok": False, "symbol": raw_sym, "yahoo_symbol": yahoo_sym, "error": str(exc)}

    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_analyze_one, targets))

    btc_pulse: Dict[str, Any] = {}
    try:
        btc_pulse = get_bitcoin_market_pulse()
    except Exception:
        logger.debug("[calibrated_reversion] bitcoin_market_pulse unavailable")

    return {
        "ok": True,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "period": period,
        "bitcoin_macro_pulse": btc_pulse,
        "assets": results,
    }


def _quick_ticker_metrics(symbol: str, label: str, sector: str = "") -> Dict[str, Any]:
    from tradingmcp.core.services.backtest_service import _fetch_ohlcv

    try:
        candles = _fetch_ohlcv(symbol, "3mo", "1d")
        if len(candles) < 6:
            return {"symbol": symbol, "label": label, "sector": sector, "error": "insufficient_data"}
        ind = _compute_indicators(candles)
        last_i = len(candles) - 1
        px = candles[last_i]["close"]
        c1 = (px / candles[last_i - 1]["close"] - 1.0) * 100.0
        c5 = (px / candles[last_i - 5]["close"] - 1.0) * 100.0
        c20 = (px / candles[max(0, last_i - 20)]["close"] - 1.0) * 100.0
        sma20 = ind["sma20"][last_i]
        above_ma20 = bool(sma20 and px >= sma20)
        return {
            "symbol": symbol,
            "label": label,
            "sector": sector,
            "as_of": candles[last_i]["date"],
            "price": round(px, 2),
            "change_1d_pct": round(c1, 2),
            "change_5d_pct": round(c5, 2),
            "change_20d_pct": round(c20, 2),
            "rsi14": round(ind["rsi14"][last_i], 1) if ind["rsi14"][last_i] is not None else None,
            "z20": round(ind["z20"][last_i], 2) if ind["z20"][last_i] is not None else None,
            "above_sma20": above_ma20,
        }
    except Exception as exc:
        return {"symbol": symbol, "label": label, "sector": sector, "error": str(exc)}


def generate_market_session_briefing(session: str = "all") -> Dict[str, Any]:
    """Generate TW/US market open-close overview, GICS/TW industry rotation, and watchlist alerts."""
    norm_session = (session or "all").strip().lower()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        macro_futs = [pool.submit(_quick_ticker_metrics, sym, lbl, "Macro") for sym, lbl in US_MACRO_BENCHMARKS]
        us_sec_futs = (
            [pool.submit(_quick_ticker_metrics, sym, lbl, "US Sector") for sym, lbl in US_SECTOR_ETFS]
            if norm_session in ("all", "us")
            else []
        )
        tw_futs = (
            [pool.submit(_quick_ticker_metrics, sym, lbl, sec) for sym, lbl, sec in TW_CORE_WATCHLIST]
            if norm_session in ("all", "tw")
            else []
        )
        tsm_adr_fut = pool.submit(_quick_ticker_metrics, "TSM", "TSMC ADR", "US ADR")

        macro = [f.result() for f in macro_futs]
        us_sectors = [f.result() for f in us_sec_futs]
        tw_stocks = [f.result() for f in tw_futs]
        tsm_adr = tsm_adr_fut.result()

    us_sectors_valid = [s for s in us_sectors if "error" not in s]
    us_sectors_ranked = sorted(us_sectors_valid, key=lambda x: x["change_5d_pct"], reverse=True)

    # Aggregate Taiwan industry groups by 5d momentum
    tw_industry_buckets: Dict[str, List[Dict[str, Any]]] = {}
    for row in tw_stocks:
        if "error" in row or row["sector"] in ("Index", "Index ETF"):
            continue
        tw_industry_buckets.setdefault(row["sector"], []).append(row)

    tw_industry_summary = []
    for sec, rows in tw_industry_buckets.items():
        avg_1d = statistics.mean(r["change_1d_pct"] for r in rows)
        avg_5d = statistics.mean(r["change_5d_pct"] for r in rows)
        avg_20d = statistics.mean(r["change_20d_pct"] for r in rows)
        tw_industry_summary.append(
            {
                "industry": sec,
                "constituent_count": len(rows),
                "avg_1d_pct": round(avg_1d, 2),
                "avg_5d_pct": round(avg_5d, 2),
                "avg_20d_pct": round(avg_20d, 2),
                "leader": max(rows, key=lambda x: x["change_5d_pct"])["symbol"],
            }
        )
    tw_industry_summary.sort(key=lambda x: x["avg_5d_pct"], reverse=True)

    return {
        "ok": True,
        "session": norm_session,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "macro_benchmarks": macro,
        "tsm_adr": tsm_adr,
        "us_sector_rotation": {
            "ranked_by_5d": us_sectors_ranked,
            "top_3_strongest": us_sectors_ranked[:3],
            "bottom_3_weakest": us_sectors_ranked[-3:] if len(us_sectors_ranked) >= 3 else us_sectors_ranked,
        },
        "tw_market": {
            "stocks": tw_stocks,
            "industry_rotation": tw_industry_summary,
        },
    }
