from datetime import datetime
from types import SimpleNamespace

from src.services.quote_admission import select_analysis_quote, apply_quote_safety_guard
from data_provider.realtime_types import UnifiedRealtimeQuote, RealtimeSource

CONTEXT = {"date": "2026-11-27", "today": {
    "date": "2026-11-27", "close": 48.36, "open": 45.8,
    "high": 48.42, "low": 45.34, "volume": 18546877,
    "amount": 882808528, "pct_chg": 5.59, "data_source": "AkshareFetcher",
}}
PHASE = {"market": "hk", "phase": "non_trading", "session_date": "2026-11-29", "effective_daily_bar_date": "2026-11-27"}


def test_sunday_undated_quote_does_not_replace_friday_close():
    quote = UnifiedRealtimeQuote(code="02015.HK", price=47.04, fetched_at="2026-11-29T10:52:00+08:00")
    selected, audit = select_analysis_quote("02015.HK", quote, CONTEXT, PHASE)
    assert selected.price == 48.36
    assert selected.high == 48.42 and selected.low == 45.34
    assert selected.quote_date == "2026-11-27"
    assert selected.source == RealtimeSource.DAILY_BAR
    assert selected.provider_timestamp is None
    assert audit["rejected_quote"]["price"] == 47.04
    assert not audit["block_price_levels"]


def test_live_session_requires_provider_date_not_fetch_date():
    phase = {**PHASE, "phase": "intraday", "session_date": "2026-11-30"}
    raw = UnifiedRealtimeQuote(code="02015.HK", price=49, fetched_at="2026-11-30T10:00:00+08:00")
    selected, audit = select_analysis_quote("02015.HK", raw, CONTEXT, phase)
    assert selected.price == 48.36 and audit["block_price_levels"]
    raw.quote_date = "2026-11-30"
    selected, audit = select_analysis_quote("02015.HK", raw, CONTEXT, phase)
    assert selected is raw


def test_old_or_missing_daily_bar_blocks_levels():
    selected, audit = select_analysis_quote("02015.HK", None, {}, PHASE)
    assert selected is None and audit["block_price_levels"]
    selected, audit = select_analysis_quote("02015.HK", None, CONTEXT, {**PHASE, "effective_daily_bar_date": "2026-11-30"})
    assert selected.is_stale and audit["block_price_levels"]


def test_missing_ohlc_is_never_filled_from_close():
    context = {"date": "2026-11-27", "today": {"close": 48.36}}
    selected, _ = select_analysis_quote("02015.HK", None, context, PHASE)
    assert selected.high is None and selected.low is None and selected.open_price is None


def test_quote_guard_removes_nested_actionable_prices():
    result = SimpleNamespace(dashboard={"battle_plan": {"sniper_points": {"ideal_buy": "47", "stop_loss": "45"}}}, raw_response={"stop_loss": 45}, risk_warning="")
    apply_quote_safety_guard(result, {"quote_selection": {"block_price_levels": True}})
    assert result.dashboard["battle_plan"]["sniper_points"]["ideal_buy"] == "数据不足，暂不提供"
    assert result.current_price is None and result.action == "watch"


def test_valuation_requires_both_matching_provider_date_and_close():
    quote = UnifiedRealtimeQuote(code='02015.HK', price=48.36, quote_date='2026-11-27', pb_ratio=2.1, total_mv=1e10)
    selected, audit = select_analysis_quote('02015.HK', quote, CONTEXT, PHASE)
    assert selected.pb_ratio == 2.1
    assert audit['valuation_verified']['trade_date'] == '2026-11-27'
    quote.price = 47
    selected, _ = select_analysis_quote('02015.HK', quote, CONTEXT, PHASE)
    assert selected.pb_ratio is None
    quote.price = 48.36
    quote.quote_date = '2026-11-26'
    selected, _ = select_analysis_quote('02015.HK', quote, CONTEXT, PHASE)
    assert selected.total_mv is None
