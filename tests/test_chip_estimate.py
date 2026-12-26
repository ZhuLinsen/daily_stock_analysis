"""Offline fixtures for the optional BaoStock chip fallback. No live provider calls."""
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from data_provider.baostock_fetcher import BaostockFetcher
from data_provider.base import DataFetcherManager
from data_provider.chip_estimate import FIELDS, estimate_chips
from data_provider.realtime_types import ChipDistribution, fetch_chip_with_reason, get_chip_circuit_breaker
from src.services.history_loader import set_frozen_target_date, reset_frozen_target_date
from src.services.run_diagnostics import (
    activate_run_diagnostic_context, build_run_diagnostic_summary, current_diagnostic_snapshot,
    reset_run_diagnostic_context,
)


SESSIONS = pd.bdate_range("2025-02-05", periods=80)
TARGET = SESSIONS[-1].date()


def bars():
    return [dict(date=d.date().isoformat(), code="sh.600519", high="10", low="10", close="10",
                 preclose="10", volume="1000", amount="10000", turn="5", tradestatus="1",
                 adjustflag="3") for d in SESSIONS]


def estimate(rows):
    return estimate_chips("600519", TARGET, rows, SESSIONS.date)


def test_split_and_suspension_do_not_invent_profit_or_new_shares():
    rows = bars()
    rows[4].update(tradestatus="0", volume="0", amount="0", turn="")
    rows[-1].update(high="5", low="5", close="5", preclose="5", amount="5000")
    chip = estimate(rows)
    assert chip.avg_cost == chip.cost_90_high == chip.cost_70_low == 5
    assert chip.profit_ratio == 1 and chip.concentration_90 == 0


def test_turnover_is_a_percent_and_prices_are_weighted_by_survival():
    rows = bars()
    rows[-2]["turn"] = "100"
    rows[-1].update(high="8", low="8", close="8", amount="8000", turn="20")
    chip = estimate(rows)
    assert chip.avg_cost == 9.6 and chip.profit_ratio == 0.2
    assert chip.cost_70_low == 8 and chip.cost_90_high == 10
    assert chip.concentration_90 == pytest.approx(2 / 18, abs=1e-6)
    rows[-1].update(high="12", low="8", close="10", amount="10000", turn="100")
    chip = estimate(rows)
    assert 8 < chip.cost_90_low < chip.cost_70_low < 10 < chip.cost_70_high < chip.cost_90_high < 12
    assert chip.avg_cost == 10


@pytest.mark.parametrize("change,reason", [
    (dict(turn=""), "InvalidTurnover"), (dict(turn="NaN"), "InvalidTurnover"),
    (dict(turn="120"), "InvalidTurnover"), (dict(preclose="0"), "InvalidBars"),
    (dict(adjustflag="2"), "InvalidBars"), (dict(code="sz.000001"), "InvalidBars"),
    (dict(amount="12000"), "InvalidBars"), (dict(close="inf"), "InvalidBars"),
    (dict(tradestatus="0", amount="0", volume="0", turn=""), "Suspended"),
    (dict(date="2099-01-01"), "ChipDateMismatch"),
])
def test_bad_last_bar_is_not_silently_dropped(change, reason):
    rows = bars()
    rows[-1].update(change)
    assert fetch_chip_with_reason(estimate, rows) == (None, reason)


def test_missing_history_unknown_inventory_or_incomplete_calendar():
    rows = bars()
    assert estimate(rows[:-1]) is None
    assert estimate(rows[:12] + rows[13:]) is None
    assert estimate(rows[:12] + rows[11:]) is None
    assert estimate_chips("600519", TARGET, rows, None) is None
    assert estimate_chips("600519", TARGET, rows[-59:], SESSIONS.date[-59:]) is None
    assert estimate([dict(row, turn="0.2") for row in rows]) is None


def test_fallback_uses_fixed_day_only_after_direct_sources_and_when_enabled():
    get_chip_circuit_breaker().reset()
    config = SimpleNamespace(enable_chip_distribution=True, enable_chip_estimate=False)
    fetcher = BaostockFetcher()
    direct = SimpleNamespace(priority=99, name="MiaoxiangFetcher", get_chip_distribution=Mock(return_value=None))
    manager = DataFetcherManager(fetchers=[fetcher, direct])
    cursor = Mock(fields=FIELDS.split(","), error_code="0")
    cursor.next.side_effect = [True] * len(SESSIONS) + [False]
    cursor.get_row_data.side_effect = [[row[k] for k in cursor.fields] for row in bars()]
    service = Mock()
    service.query_history_k_data_plus.return_value = cursor
    token = set_frozen_target_date(TARGET)
    diag = activate_run_diagnostic_context(trace_id="chip-optional")
    try:
        with patch("src.config.get_config", return_value=config), \
                patch("src.core.trading_calendar.get_trading_dates", return_value=SESSIONS), \
                patch.object(fetcher, "_baostock_session", return_value=nullcontext(service)) as session:
            assert manager.get_chip_distribution("600519") is None
            config.enable_chip_estimate = True
            for code in ["AAPL", "510300", "920001", "00700"]:
                assert manager.get_chip_distribution(code) is None
            direct.get_chip_distribution.return_value = ChipDistribution(
                code="600519", source="miaoxiang", avg_cost=20, date=TARGET.isoformat())
            assert manager.get_chip_distribution("600519").source == "miaoxiang"
            session.assert_not_called()
            direct.get_chip_distribution.return_value = None
            chip = manager.get_chip_distribution("600519")
            assert chip.source == "local_estimate_baostock" and chip.to_dict()["estimated"]
            params = service.query_history_k_data_plus.call_args.kwargs
            assert params["adjustflag"] == "3" and params["end_date"] == TARGET.isoformat()
            assert params["start_date"] == (TARGET - timedelta(days=1459)).isoformat()
            assert params["code"] == "sh.600519" and "turn" in params["fields"]
            session.assert_called_once()
            snapshot = {"diagnostics": current_diagnostic_snapshot(), "chip_distribution_raw": chip.to_dict()}
            component = build_run_diagnostic_summary(context_snapshot=snapshot)["components"]["chip"]
            assert component["status"] == "degraded" and "本地估算" in component["message"]
            assert TARGET.isoformat() in component["message"]
            assert component["details"]["analysis_input_status"] == "estimated"
    finally:
        reset_run_diagnostic_context(diag)
        reset_frozen_target_date(token)
        get_chip_circuit_breaker().reset()


def test_estimate_keeps_provenance_in_prompt_context_and_report():
    from src.analyzer import GeminiAnalyzer, normalize_chip_structure_availability
    from src.services.analysis_context_builder import _build_chip_block

    chip = estimate(bars())
    block = _build_chip_block(SimpleNamespace(chip_data=chip))
    assert block.status.value == "estimated" and block.items["avg_cost"].status.value == "estimated"
    context = dict(code=chip.code, date=chip.date, today={"close": 10}, chip=chip.to_dict())
    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        prompt = GeminiAnalyzer()._format_prompt(context, "贵州茅台", news_context=None)
    assert "BaoStock" in prompt and chip.date in prompt
    for lang, label in [("zh", "本地估算"), ("en", "Local estimate"), ("ko", "로컬 추정치")]:
        dp = {"chip_structure": {"avg_cost": 999, "chip_health": "unverified"}}
        result = SimpleNamespace(report_language=lang, dashboard={"data_perspective": dp})
        normalize_chip_structure_availability(result, chip)
        data = dp["chip_structure"]
        assert data["avg_cost"] == 10
        assert all(part in data["chip_health"] for part in [label, "BaoStock", chip.date])
