#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-API-key automated TW/US/Gold/Crypto trading watcher & briefing generator.

Runs standalone (locally or via GitHub Actions cron at 08:30, 14:00, 21:00 Asia/Taipei),
generates a Traditional Chinese trading report covering:
  1. MUU / MVLL / SOXL Calibrated Mean-Reversion (Model A-VT) live trigger radar
  2. TW & US Market Open/Close + GICS & Taiwan Industry Rotation
  3. Gold / Silver / Crypto 2Y High-Winrate backtest & entry/TP/SL alerts

Optionally dispatches through DSA's built-in NotificationService when notification
secrets (Telegram, Discord, Email, Feishu, WeCom, etc.) are configured.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.services.calibrated_reversion_service import (
    DEFAULT_GOLD_CRYPTO_WATCHLIST,
    DEFAULT_REVERSION_WATCHLIST,
    evaluate_reversion_signal,
    generate_market_session_briefing,
    scan_high_winrate_assets,
)

logger = logging.getLogger(__name__)
_TAIPEI_TZ = timezone(timedelta(hours=8))

_STATUS_ZH = {
    "TRIGGERED_BUY": "🔴 觸發進場 (Z <= -2.0)",
    "NEAR_ENTRY_WATCH": "🟡 接近狙擊區（高度警戒）",
    "MEAN_REVERTED_EXIT": "🟢 達標回歸（建議止盈）",
    "WAIT_WATCH": "⚪ 空手待機",
}


def build_markdown_briefing(session: str = "all") -> str:
    now_tw = datetime.now(_TAIPEI_TZ).strftime("%Y-%m-%d %H:%M (UTC+8)")
    session_titles = {
        "all": "全方位開收盤與即時交易盯盤報告",
        "us": "美股開盤前／收盤產業與槓桿半導體盯盤報告",
        "tw": "台股開收盤產業輪動與黃金／加密高勝率巡檢",
    }
    title = session_titles.get(session, session_titles["all"])

    rev_signals = [evaluate_reversion_signal(sym) for sym in DEFAULT_REVERSION_WATCHLIST]
    gc_scan = scan_high_winrate_assets(DEFAULT_GOLD_CRYPTO_WATCHLIST, period="2y")
    brief = generate_market_session_briefing(session="all" if session == "all" else session)

    alerts = []
    for s in rev_signals:
        if not s.get("ok"):
            continue
        st = s["signal_status"]
        if st in ("TRIGGERED_BUY", "NEAR_ENTRY_WATCH", "MEAN_REVERTED_EXIT"):
            act = s["action_levels"]
            alerts.append(
                f"- **{s['symbol']}**（現價 `${s['price']}`）→ {_STATUS_ZH.get(st, st)} ｜ "
                f"進場 `<= ${act['entry_trigger_z_price']}` ｜ 目標 `${act['mean_target_sma20']}` / `${act['mean_target_z_exit']}` ｜ "
                f"硬止損 `${act['hard_stop_from_entry']}` ｜ 建議倉位 `{act['vol_target_position_pct']}%`"
            )

    for a in gc_scan.get("assets", []):
        if not a.get("ok"):
            continue
        ep = a["entry_plan"]
        dist = abs(float(ep.get("distance_to_entry_pct", 99.0)))
        if "TRIGGERED" in ep["signal_state"] or dist <= 2.5:
            best = a["best_high_winrate_strategy"]
            alerts.append(
                f"- **{a['symbol']}**（現價 `${a['price']}`，距進場 `{ep['distance_to_entry_pct']:+.2f}%`）→ "
                f"`{best.get('strategy')}`（勝率 `{best.get('win_rate_pct')}%`）｜ 進場 `${ep['entry_trigger_price']}` ｜ "
                f"止盈 `${ep['take_profit_target']}` ｜ 止損 `${ep['hard_stop_price']}`"
            )

    lines = [
        f"# DSA × TradingMCP {title}",
        f"> 生成時間：{now_tw} ｜ 模式：零 API 金鑰全自動量化引擎",
        "",
        "## 一、即時交易警報摘要",
    ]
    if alerts:
        lines.extend(alerts)
    else:
        lines.append("- 目前所有追蹤標的均處於常態區間，尚未觸發深度極端進場或止損訊號，維持紀律空手待機。")

    lines.extend([
        "",
        "## 二、槓桿半導體校正回歸雷達（MUU / MVLL / SOXL — Model A-VT）",
        "| 標的 | 收盤價 (1D) | 訊號狀態 | Z20 / RSI(2) | 狙擊進場價 | 目標 (MA20 / Z+0.5) | 2×ATR 硬止損 | 波動率建議倉位 |",
        "|---|---:|---|---:|---:|---:|---:|---:|",
    ])
    for s in rev_signals:
        if not s.get("ok"):
            continue
        ind = s["indicators"]
        act = s["action_levels"]
        lines.append(
            f"| **{s['symbol']}** | `${s['price']:.2f}` ({s['change_1d_pct']:+.2f}%) | "
            f"{_STATUS_ZH.get(s['signal_status'], s['signal_status'])} | "
            f"`{ind['z20']:+.2f}` / `{ind['rsi2']:.1f}` | `<= ${act['entry_trigger_z_price']:.2f}` | "
            f"`${act['mean_target_sma20']:.2f}` / `${act['mean_target_z_exit']:.2f}` | "
            f"`${act['hard_stop_from_entry']:.2f}` | `{act['vol_target_position_pct']}%` |"
        )

    lines.extend([
        "",
        "## 三、黃金／白銀／加密貨幣 2 年高勝率進場點位",
    ])
    pulse = gc_scan.get("bitcoin_macro_pulse") or {}
    if pulse.get("bitcoin"):
        btc = pulse["bitcoin"]
        dom = pulse.get("dominance", {})
        ass = pulse.get("assessment", {})
        lines.append(
            f"- **BTC 宏觀脈搏**：`${btc.get('price_usd', 0):,.0f}`（24h `{btc.get('change_24h_pct', 0):+.2f}%`）｜ "
            f"BTC 市占 `{dom.get('btc_pct', 0):.2f}%` ｜ ETH 市占 `{dom.get('eth_pct', 0):.2f}%` ｜ 體制 `{ass.get('label', 'N/A')}`"
        )
    lines.extend([
        "",
        "| 標的 | 現價 (1D) | RSI14 | 2Y 高勝率策略 | 勝率 (筆數) / 2Y 報酬 | 進場觸發價 | 目標止盈 | 硬止損 | 當前狀態 |",
        "|---|---:|---:|---|---:|---:|---:|---:|---|",
    ])
    for a in gc_scan.get("assets", []):
        if not a.get("ok"):
            continue
        b = a["best_high_winrate_strategy"]
        ep = a["entry_plan"]
        lines.append(
            f"| **{a['symbol']}** | `${a['price']:,.2f}` ({a['change_1d_pct']:+.2f}%) | `{a['rsi14']}` | "
            f"`{b.get('strategy')}` | `{b.get('win_rate_pct')}%` ({b.get('total_trades')}) / `{b.get('total_return_pct'):+.1f}%` | "
            f"`${ep['entry_trigger_price']:,.2f}` | `${ep['take_profit_target']:,.2f}` | `${ep['hard_stop_price']:,.2f}` | `{ep['signal_state']}` |"
        )

    lines.extend([
        "",
        "## 四、宏觀基準與台／美股產業面輪動",
        "| 指標／指數 | 最新價 | 1D | 5D | 20D | RSI14 | 均線位置 |",
        "|---|---:|---:|---:|---:|---:|---|",
    ])
    for m in (brief.get("macro_benchmarks") or []) + ([brief["tsm_adr"]] if brief.get("tsm_adr") else []):
        if "error" in m:
            continue
        lines.append(
            f"| **{m['symbol']}** ({m['label']}) | `{m['price']:,.2f}` | `{m['change_1d_pct']:+.2f}%` | "
            f"`{m['change_5d_pct']:+.2f}%` | `{m['change_20d_pct']:+.2f}%` | `{m['rsi14']}` | "
            f"{'站上 MA20' if m.get('above_sma20') else '跌破 MA20'} |"
        )

    us_ranked = (brief.get("us_sector_rotation") or {}).get("ranked_by_5d") or []
    if us_ranked:
        lines.extend([
            "",
            "### 美股 12 大產業 ETF 5 日強弱排行",
            "| 板塊 ETF | 產業 | 1D | 5D | 20D | RSI14 |",
            "|---|---|---:|---:|---:|---:|",
        ])
        for row in us_ranked:
            lines.append(
                f"| **{row['symbol']}** | {row['label']} | `{row['change_1d_pct']:+.2f}%` | "
                f"`{row['change_5d_pct']:+.2f}%` | `{row['change_20d_pct']:+.2f}%` | `{row['rsi14']}` |"
            )

    tw_ind = (brief.get("tw_market") or {}).get("industry_rotation") or []
    tw_stocks = (brief.get("tw_market") or {}).get("stocks") or []
    if tw_ind:
        lines.extend([
            "",
            "### 台股核心產業輪動與權值焦點",
            "| 台股產業 | 成分數 | 平均 1D | 平均 5D | 平均 20D | 領漲股 |",
            "|---|---:|---:|---:|---:|---|",
        ])
        for row in tw_ind:
            lines.append(
                f"| **{row['industry']}** | {row['constituent_count']} | `{row['avg_1d_pct']:+.2f}%` | "
                f"`{row['avg_5d_pct']:+.2f}%` | `{row['avg_20d_pct']:+.2f}%` | `{row['leader']}` |"
            )
    if tw_stocks:
        lines.extend([
            "",
            "| 台股標的 | 名稱 / 產業 | 收盤價 | 1D | 5D | 20D | RSI14 |",
            "|---|---|---:|---:|---:|---:|---:|",
        ])
        for s in tw_stocks:
            if "error" in s:
                continue
            lines.append(
                f"| **{s['symbol']}** | {s['label']} ({s['sector']}) | `{s['price']:,.2f}` | "
                f"`{s['change_1d_pct']:+.2f}%` | `{s['change_5d_pct']:+.2f}%` | `{s['change_20d_pct']:+.2f}%` | `{s['rsi14']}` |"
            )

    lines.extend([
        "",
        "---",
        "*免責聲明：本報告由量化程式自動生成，僅供研究與盯盤參考，不構成任何投資建議。*",
    ])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="DSA x TradingMCP automated trading watcher")
    parser.add_argument("--session", choices=["all", "us", "tw"], default="all")
    parser.add_argument("--output", default="", help="Optional path to write Markdown report")
    parser.add_argument("--notify", action="store_true", help="Send via DSA NotificationService if configured")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    report_md = build_markdown_briefing(session=args.session)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report_md, encoding="utf-8")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fp:
            fp.write(report_md)

    if args.notify:
        try:
            from src.notification import NotificationService

            notifier = NotificationService()
            if notifier.is_available():
                notifier.send(report_md)
            else:
                logger.info("[auto_trading_watcher] no notification channels configured; skipping push")
        except Exception:
            logger.warning("[auto_trading_watcher] notification dispatch failed", exc_info=True)

    print(report_md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
