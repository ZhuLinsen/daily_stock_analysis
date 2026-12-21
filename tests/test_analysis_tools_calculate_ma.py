# -*- coding: utf-8 -*-
import pandas as pd

from src.agent.tools import analysis_tools
from src.services import history_loader


def _serve_history(monkeypatch, closes):
    frame = pd.DataFrame({"close": closes})
    monkeypatch.setattr(history_loader, "load_history_df", lambda stock_code, days=120, **kwargs: (frame, "fixture"))


def test_zero_period_does_not_create_nan_ma_entry(monkeypatch):
    _serve_history(monkeypatch, [10, 11, 12, 13, 14, 15])

    result = analysis_tools._handle_calculate_ma("AAPL", periods="0,5", days=6)

    assert set(result["ma"]) == {"ma5"}
    assert result["ma"]["ma5"]["value"] == 13.0
    assert result["total_ma_count"] == 1
    assert result["ma_alignment"] == "多头排列"


def test_default_lookback_covers_longest_default_ma_period(monkeypatch):
    closes = [100 + i * 0.1 for i in range(300)]
    frame = pd.DataFrame({"close": closes})
    seen = {}

    def _load(stock_code, days=250, **kwargs):
        seen["days"] = days
        return frame.tail(days).reset_index(drop=True), "fixture"

    monkeypatch.setattr(history_loader, "load_history_df", _load)

    result = analysis_tools._handle_calculate_ma("AAPL")

    assert seen["days"] == 250
    assert result["data_points"] == 250
    assert result["ma"]["ma250"] is not None
    assert result["total_ma_count"] == 7
