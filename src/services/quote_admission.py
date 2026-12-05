"""Select a dated market-data baseline before any analysis consumes a quote."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from src.core.trading_calendar import MARKET_TIMEZONE
from typing import Any

from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

_CLOSED_PHASES = {"non_trading", "premarket", "postmarket"}


def _day(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except (ValueError, TypeError):
        return ""


def select_analysis_quote(code: str, quote: Any, context: Any, phase: dict) -> tuple[Any, dict]:
    """A retrieval timestamp never proves the quote's trading session.

    Closed sessions use a completed stored bar. Live sessions require provider
    date evidence. Rejected prices are audit metadata, not model input.
    """
    phase_name = phase.get("phase")
    if phase_name not in _CLOSED_PHASES | {"intraday", "lunch_break", "closing_auction"}:
        return quote, {}
    target = _day(phase.get("effective_daily_bar_date"))
    session = _day(phase.get("session_date"))
    raw_timestamp = getattr(quote, "provider_timestamp", None)
    timestamp_day = ""
    if raw_timestamp:
        try:
            dt = raw_timestamp if isinstance(raw_timestamp, datetime) else datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
            tz = MARKET_TIMEZONE.get(phase.get("market"))
            if dt.tzinfo is not None and tz:
                dt = dt.astimezone(ZoneInfo(tz))
            timestamp_day = dt.date().isoformat()
        except (ValueError, TypeError):
            pass
    explicit_day = _day(getattr(quote, "quote_date", None))
    provider_day = explicit_day or timestamp_day
    if explicit_day and timestamp_day and explicit_day != timestamp_day:
        provider_day = ""
    closed = phase_name in _CLOSED_PHASES
    if not closed and quote is not None and provider_day == session and not getattr(quote, "is_stale", False):
        return quote, {"policy": "provider_dated_live_quote", "trade_date": provider_day}
    info = {
        "policy": "completed_daily_bar",
        "reason": "closed_session" if closed else "live_quote_date_unverified_or_stale",
        "block_price_levels": not closed,
    }
    if quote is not None:
        info["rejected_quote"] = {
            "price": getattr(quote, "price", None),
            "provider_date": provider_day or None,
            "source": getattr(getattr(quote, "source", None), "value", None),
        }
    candidates = []
    if isinstance(context, dict):
        for key in ("today", "yesterday"):
            bar = context.get(key)
            if not isinstance(bar, dict):
                continue
            day = _day(bar.get("date") or (context.get("date") if key == "today" else None))
            close = bar.get("close")
            if day and target and day <= target and isinstance(close, (int, float)) and close > 0:
                candidates.append((day, bar))
    if not candidates:
        return None, {**info, "reason": "completed_daily_bar_unavailable", "block_price_levels": True}
    day, bar = max(candidates, key=lambda x: x[0])
    info.update({"trade_date": day, "daily_source": bar.get("data_source")})
    stale = day != target
    info["block_price_levels"] = info["block_price_levels"] or stale
    selected = UnifiedRealtimeQuote(
        code=code, source=RealtimeSource.DAILY_BAR,
        price=bar["close"], change_pct=bar.get("pct_chg"),
        open_price=bar.get("open"), high=bar.get("high"), low=bar.get("low"),
        volume=bar.get("volume"), amount=bar.get("amount"),
        # Historical full-day volume ratios are not intraday quote ratios.
        quote_date=day, is_stale=stale, data_quality="completed_daily_bar",
        market=phase.get("market"), currency="HKD" if phase.get("market") == "hk" else None,
    )
    if (quote is not None and provider_day == day and not stale
            and isinstance(getattr(quote, "price", None), (int, float))
            and abs(quote.price - bar["close"]) <= max(0.005, bar["close"] * 0.0001)):
        for field in ("pe_ratio", "pb_ratio", "total_mv", "circ_mv"):
            setattr(selected, field, getattr(quote, field, None))
        info["valuation_verified"] = {"trade_date": day, "provider": getattr(quote.source, "value", str(quote.source)),
                                      "method": "provider_date_and_daily_close_match"}
    return selected, info


def apply_quote_safety_guard(result: Any, phase: Any) -> None:
    """Prevent actionable price levels when a live quote cannot be dated."""
    selection = (phase or {}).get("quote_selection", {})
    if result is None or not selection.get("block_price_levels"):
        return
    warning = "行情交易时间未核实或完整日线过期，暂停提供交易点位。"
    keys = {"ideal_buy", "secondary_buy", "stop_loss", "take_profit"}

    def scrub(value):
        if isinstance(value, dict):
            for key in list(value):
                if key in keys:
                    value[key] = "数据不足，暂不提供"
                else:
                    scrub(value[key])
        elif isinstance(value, list):
            for item in value:
                scrub(item)

    for attr in ("dashboard", "raw_response"):
        scrub(getattr(result, attr, None))
    result.current_price = None
    result.operation_advice = "观望"
    result.decision_type = "hold"
    result.action = "watch"
    result.action_label = "等待数据核实"
    result.analysis_summary = warning + "本次不形成交易建议，请在行情核实后重新分析。"
    result.risk_warning = warning + " " + (getattr(result, "risk_warning", "") or "")
