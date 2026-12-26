# -*- coding: utf-8 -*-
"""Tests for deterministic valuation metrics computed from fundamental context."""

from unittest.mock import patch

from src.analyzer import GeminiAnalyzer
from src.core.valuation_metrics import compute_valuation_metrics


def _context(*, pe=10.0, pb=2.0, growth=20.0, roe=15.0, dps=0.6, yield_pct=4.0):
    return {
        "market": "cn",
        "status": "ok",
        "valuation": {
            "status": "ok",
            "data": {"pe_ratio": pe, "pb_ratio": pb, "total_mv": 1.0e11, "circ_mv": 8.0e10},
        },
        "growth": {
            "status": "ok",
            "data": {"revenue_yoy": 12.0, "net_profit_yoy": growth, "roe": roe, "gross_margin": 50.0},
        },
        "earnings": {
            "status": "ok",
            "data": {
                "financial_report": {"operating_cash_flow": 1.0e9, "net_profit_parent": 9.0e8, "roe": roe},
                "dividend": {"ttm_cash_dividend_per_share": dps, "ttm_dividend_yield_pct": yield_pct},
            },
        },
    }


class TestValuationMetrics:
    def test_computes_reference_metrics_from_available_inputs(self):
        metrics = compute_valuation_metrics(_context(), price=15.0)

        assert metrics["status"] == "ok"
        assert metrics["pe_ratio"] == 10.0
        assert metrics["pb_ratio"] == 2.0
        assert metrics["eps"] == 1.5
        assert metrics["book_value_per_share"] == 7.5
        assert metrics["peg_ratio"] == 0.5
        assert metrics["graham_number"] == 15.91
        assert metrics["ddm_growth_assumption_pct"] == 6.0
        assert metrics["ddm_fair_value"] == 30.0
        assert metrics["ddm_upside_pct"] == 100.0
        assert metrics["dividend_yield_pct"] == 4.0
        assert metrics["ddm_growth_basis"] == "net_profit_yoy_capped_0_6"
        assert metrics["pe_band"] == {
            "low_pe": 16.0,
            "mid_pe": 20.0,
            "high_pe": 24.0,
            "raw_center_pe": 20.0,
            "center_clamped": False,
            "low_price": 24.0,
            "mid_price": 30.0,
            "high_price": 36.0,
        }

    def test_missing_or_non_positive_inputs_degrade_without_division_errors(self):
        context = {
            "valuation": {"status": "failed", "data": {"pe_ratio": -3.0, "pb_ratio": None}},
            "growth": {"status": "failed", "data": {"net_profit_yoy": -12.0}},
            "earnings": {"status": "not_supported", "data": {}},
        }

        metrics = compute_valuation_metrics(context, price=0)

        assert metrics["status"] == "partial"
        assert metrics["pe_ratio"] is None
        assert metrics["peg_ratio"] is None
        assert metrics["graham_number"] is None
        assert metrics["ddm_fair_value"] is None
        assert metrics["pe_band"] is None

    def test_quote_fallbacks_supply_pe_pb_and_price_derived_dividend(self):
        context = {
            "valuation": {"status": "partial", "data": {}},
            "growth": {"status": "ok", "data": {"net_profit_yoy": 5.0}},
            "earnings": {
                "status": "ok",
                "data": {"dividend": {"ttm_dividend_yield_pct": 2.0}},
            },
        }

        metrics = compute_valuation_metrics(context, price=20.0, pe_ratio=12.0, pb_ratio=1.5)

        assert metrics["status"] == "ok"
        assert metrics["ttm_cash_dividend_per_share"] == 0.4
        assert metrics["ddm_growth_assumption_pct"] == 5.0
        assert metrics["ddm_fair_value"] == 13.33
        assert metrics["pe_band"]["mid_pe"] == 8.0


def test_analyzer_prompt_includes_deterministic_valuation_table():
    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    context = {
        "code": "600519",
        "stock_name": "测试",
        "date": "2026-03-16",
        "today": {"close": 15.0},
        "realtime": {"price": 15.0},
        "fundamental_context": _context(),
    }

    prompt = analyzer._format_prompt(context, "测试", news_context=None)

    assert "代码计算估值指标" in prompt
    assert "格雷厄姆数" in prompt
    assert "15.91" in prompt
    assert "不是目标价或投资建议" in prompt


def test_analyzer_prompt_ignores_stale_or_unverified_realtime_quote():
    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    context = {
        "code": "AAPL",
        "stock_name": "苹果",
        "date": "2026-03-16",
        "today": {"close": 50.0},
        "realtime": {
            "price": 50.0,
            "pe_ratio": 10.0,
            "pb_ratio": 2.0,
            "is_stale_for_session": True,
        },
        "fundamental_context": _context(),
    }

    prompt = analyzer._format_prompt(context, "苹果", news_context=None)

    assert "| 当前价格 | N/A |" in prompt
    assert "| 当前价格 | 50.00 |" not in prompt
    assert "| 市盈率 / 市净率 | N/A / N/A |" in prompt
    assert "| PEG | N/A |" in prompt
    assert "| 格雷厄姆数 | N/A |" in prompt
    assert "| DDM 参考价值（空间） | 30.00（N/A） |" in prompt


def test_rejected_quote_is_suppressed_in_every_prompt_section():
    analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
    for flag in ("is_stale_for_session", "is_unverified_for_session"):
        context = {
            "code": "MU", "date": "2026-12-16", "today": {"close": 130.0},
            "realtime": {"price": 107.89, "pe_ratio": 24.75, "pb_ratio": 3.61, flag: True},
            "fundamental_context": _context(yield_pct=2.78),
        }
        for lang in ("en", "ko", "zh"):
            prompt = analyzer._format_prompt(context, "Example", report_language=lang)
            for stale_value in ("107.89", "24.75", "3.61", "2.78"):
                assert stale_value not in prompt
            assert "130.0" in prompt
            assert "30.00" in prompt  # DDM still uses cash and growth, independent of quote price.
            assert ("报价日期" if lang == "zh" else "Quote Date") in prompt
        assert context["realtime"]["price"] == 107.89


def test_missing_growth_marks_zero_growth_scenario_and_clamped_pe_band():
    context = _context(growth=None)
    context["growth"]["data"].pop("net_profit_yoy")

    metrics = compute_valuation_metrics(context, price=15.0)

    assert metrics["ddm_growth_basis"] == "zero_growth_assumption"
    assert metrics["ddm_growth_assumption_pct"] == 0.0
    assert metrics["ddm_fair_value"] == 7.5
    assert metrics["ddm_upside_pct"] == -50.0
    assert metrics["pe_band"] is None


def test_pe_band_marks_center_clamp_and_actual_edge_range():
    context = _context(growth=60.0)

    metrics = compute_valuation_metrics(context, price=15.0)

    band = metrics["pe_band"]
    assert band["raw_center_pe"] == 60.0
    assert band["center_clamped"] is True
    assert band["mid_pe"] == 40.0
    assert band["low_pe"] == 32.0
    assert band["high_pe"] == 48.0
    assert band["low_price"] == 48.0
    assert band["mid_price"] == 60.0
    assert band["high_price"] == 72.0


def test_no_dividend_prompt_does_not_claim_zero_growth_scenario():
    context = _context()
    context["earnings"]["data"].pop("dividend", None)

    metrics = compute_valuation_metrics(context, price=15.0)
    assert metrics["ddm_growth_basis"] is None
    assert metrics["ddm_fair_value"] is None

    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    prompt_context = {
        "code": "600519",
        "stock_name": "测试",
        "date": "2026-03-16",
        "today": {"close": 15.0},
        "realtime": {"price": 15.0},
        "fundamental_context": context,
    }
    zh_prompt = analyzer._format_prompt(prompt_context, "测试", news_context=None)
    en_prompt = analyzer._format_prompt(prompt_context, "测试", news_context=None, report_language="en")

    assert "无可用现金分红，DDM 不可用" in zh_prompt
    assert "零增长情景" not in zh_prompt
    assert "no TTM cash dividend, DDM unavailable" in en_prompt
    assert "zero-growth scenario" not in en_prompt


def test_price_only_input_returns_insufficient_data_and_skips_prompt_table():
    context = {
        "valuation": {"status": "not_supported", "data": {}},
        "growth": {"status": "not_supported", "data": {}},
        "earnings": {"status": "not_supported", "data": {}},
    }

    metrics = compute_valuation_metrics(context, price=15.0)
    assert metrics["status"] == "insufficient_data"
    assert metrics["price"] == 15.0

    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    prompt = analyzer._format_prompt(
        {
            "code": "000001",
            "stock_name": "指数",
            "date": "2026-03-16",
            "today": {"close": 15.0},
            "fundamental_context": context,
        },
        "指数",
        news_context=None,
    )
    assert "代码计算估值指标" not in prompt
