# -*- coding: utf-8 -*-
"""
===================================
Report Engine - Report renderer tests
===================================

Tests for Jinja2 report rendering and fallback behavior.
"""

import sys
import unittest
from unittest.mock import MagicMock, patch


from src.analyzer import AnalysisResult
from src.services.report_renderer import render


def _make_result(
    code: str = "600519",
    name: str = "贵州茅台",
    sentiment_score: int = 72,
    operation_advice: str = "持有",
    analysis_summary: str = "稳健",
    decision_type: str = "hold",
    dashboard: dict = None,
    report_language: str = "zh",
    model_used: str = None,
) -> AnalysisResult:
    if dashboard is None:
        dashboard = {
            "core_conclusion": {"one_sentence": "持有观望"},
            "intelligence": {"risk_alerts": []},
            "battle_plan": {"sniper_points": {"stop_loss": "110"}},
        }
    return AnalysisResult(
        code=code,
        name=name,
        trend_prediction="看多",
        sentiment_score=sentiment_score,
        operation_advice=operation_advice,
        analysis_summary=analysis_summary,
        decision_type=decision_type,
        dashboard=dashboard,
        report_language=report_language,
        model_used=model_used,
    )


def _make_renderer_config(show_llm_model: bool = True) -> MagicMock:
    config = MagicMock()
    config.report_templates_dir = "templates"
    config.report_language = "zh"
    config.report_show_llm_model = show_llm_model
    return config


def _with_decision_signal_summary(result: AnalysisResult) -> AnalysisResult:
    result.decision_signal_summary = {
        "action": "sell",
        "action_label": "卖出",
        "horizon": "1d",
        "reason": "技术面走弱",
    }
    return result


class TestReportRenderer(unittest.TestCase):
    """Report renderer tests."""

    def test_render_markdown_summary_only(self) -> None:
        """Markdown platform renders with summary_only."""
        r = _make_result()
        out = render("markdown", [r], summary_only=True)
        self.assertIsNotNone(out)
        self.assertIn("决策仪表盘", out)
        self.assertIn("贵州茅台", out)
        self.assertIn("买入", out)
        self.assertIn("🟢买入:1", out)

    def test_render_markdown_preserves_guardrailed_neutral_action(self) -> None:
        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "等待确认"},
                "decision_stability": {"applied": True, "reason": "等待回踩确认"},
            }
        )

        out = render("markdown", [r], summary_only=True)

        self.assertIsNotNone(out)
        self.assertIn("持有", out)
        self.assertIn("🟡观望:1", out)

    def test_render_markdown_uses_explicit_avoid_and_alert_text(self) -> None:
        avoid = _make_result(
            code="AVOID",
            name="Avoid Corp",
            sentiment_score=90,
            operation_advice="Buy",
            report_language="en",
        )
        avoid.action = "avoid"
        avoid.action_label = "Avoid"
        alert = _make_result(
            code="ALERT",
            name="Alert Corp",
            sentiment_score=85,
            operation_advice="Buy",
            report_language="en",
        )
        alert.action = "alert"
        alert.action_label = "Alert"

        out = render("markdown", [avoid, alert], summary_only=True)

        self.assertIsNotNone(out)
        self.assertIn("🟡 **Avoid Corp(AVOID)**: Avoid | Score 90", out)
        self.assertIn("🔴 **Alert Corp(ALERT)**: Alert | Score 85", out)
        self.assertIn("**Avoid Corp(AVOID)**: Avoid | Score 90", out)
        self.assertIn("**Alert Corp(ALERT)**: Alert | Score 85", out)
        self.assertNotIn("**Avoid Corp(AVOID)**: Buy", out)
        self.assertNotIn("**Alert Corp(ALERT)**: Buy", out)

    def test_render_markdown_full(self) -> None:
        """Markdown platform renders full report."""
        r = _make_result()
        out = render("markdown", [r], summary_only=False)
        self.assertIsNotNone(out)
        self.assertIn("核心结论", out)
        self.assertIn("作战计划", out)
        self.assertNotIn("盘中决策护栏", out)

    def test_render_markdown_omits_decision_signal_excerpt(self) -> None:
        """Markdown reports omit the duplicated DecisionSignal excerpt."""
        r = _with_decision_signal_summary(_make_result())

        summary_out = render("markdown", [r], summary_only=True)
        self.assertIsNotNone(summary_out)
        self.assertNotIn("AI 决策信号", summary_out)

        full_out = render("markdown", [r], summary_only=False)
        self.assertIsNotNone(full_out)
        self.assertNotIn("AI 决策信号", full_out)
        self.assertNotIn("理由: 技术面走弱", full_out)

    def test_render_markdown_phase_decision_section(self) -> None:
        """Markdown renders phase_decision when present."""
        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "等待确认"},
                "intelligence": {"risk_alerts": []},
                "phase_decision": {
                    "action_window": "盘中跟踪",
                    "immediate_action": "等待确认",
                    "watch_conditions": ["放量突破"],
                    "next_check_time": "14:30",
                    "confidence_reason": "数据质量可用",
                    "data_limitations": ["quote: stale"],
                },
                "battle_plan": {"sniper_points": {"stop_loss": "110"}},
            }
        )

        out = render("markdown", [r], summary_only=False)

        self.assertIsNotNone(out)
        self.assertIn("盘中决策护栏", out)
        self.assertIn("盘中跟踪", out)
        self.assertIn("放量突破", out)
        self.assertIn("quote: stale", out)

    def test_render_markdown_skips_context_only_phase_decision_shape(self) -> None:
        """Markdown skips mechanically shaped phase_decision without actionable content."""
        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "持有观望"},
                "intelligence": {"risk_alerts": []},
                "phase_decision": {
                    "phase_context": {"phase": "intraday", "market": "cn"},
                    "action_window": None,
                    "immediate_action": None,
                    "watch_conditions": [],
                    "next_check_time": None,
                    "confidence_reason": None,
                    "data_limitations": [],
                },
                "battle_plan": {"sniper_points": {"stop_loss": "110"}},
            }
        )

        out = render("markdown", [r], summary_only=False)

        self.assertIsNotNone(out)
        self.assertNotIn("盘中决策护栏", out)

    def test_render_wechat(self) -> None:
        """Wechat platform renders."""
        r = _make_result()
        out = render("wechat", [r])
        self.assertIsNotNone(out)
        self.assertIn("贵州茅台", out)

    def test_render_wechat_omits_decision_signal_excerpt(self) -> None:
        """Wechat reports omit the duplicated DecisionSignal excerpt."""
        r = _with_decision_signal_summary(_make_result())

        summary_out = render("wechat", [r], summary_only=True)
        self.assertIsNotNone(summary_out)
        self.assertNotIn("AI 决策信号", summary_out)

        full_out = render("wechat", [r], summary_only=False)
        self.assertIsNotNone(full_out)
        self.assertNotIn("AI 决策信号", full_out)
        self.assertNotIn("理由: 技术面走弱", full_out)

    def test_render_brief(self) -> None:
        """Brief platform renders 3-5 sentence summary."""
        r = _make_result()
        out = render("brief", [r])
        self.assertIsNotNone(out)
        self.assertIn("决策简报", out)
        self.assertIn("贵州茅台", out)

    def test_render_brief_omits_decision_signal_excerpt(self) -> None:
        r = _with_decision_signal_summary(_make_result())

        out = render("brief", [r])

        self.assertIsNotNone(out)
        self.assertNotIn("AI 决策信号", out)

    def test_render_brief_respects_model_visibility_toggle(self) -> None:
        r = _make_result(model_used="gemini/gemini-2.5-flash")

        with patch("src.services.report_renderer.get_config", return_value=_make_renderer_config(True)):
            visible = render("brief", [r])
        with patch("src.services.report_renderer.get_config", return_value=_make_renderer_config(False)):
            hidden = render("brief", [r])

        self.assertIsNotNone(visible)
        self.assertIsNotNone(hidden)
        self.assertIn("分析模型: gemini/gemini-2.5-flash", visible)
        self.assertNotIn("分析模型", hidden)
        self.assertNotIn("gemini/gemini-2.5-flash", hidden)

    def test_render_templates_show_compact_market_status_only(self) -> None:
        r = _make_result()
        r.market_phase_summary = {
            "phase": "intraday",
            "market": "cn",
            "trigger_source": "api",
            "is_partial_bar": True,
        }
        r.analysis_context_pack_overview = {
            "data_quality": {
                "level": "limited",
                "limitations": ["quote: stale", "news: missing", "technical: fallback"],
            }
        }
        r.raw_response = "raw context pack should not appear"

        out = render("brief", [r])

        self.assertIsNotNone(out)
        self.assertIn("市场状态：A股 · 盘中", out)
        self.assertNotIn("阶段：intraday", out)
        self.assertNotIn("盘中数据提示", out)
        self.assertNotIn("数据质量: limited", out)
        self.assertNotIn("限制: quote: stale", out)
        self.assertNotIn("限制: news: missing", out)
        self.assertNotIn("technical: fallback", out)
        self.assertNotIn("raw context pack", out)

    def test_render_templates_skip_phase_pack_excerpt_when_summary_missing(self) -> None:
        r = _make_result()

        out = render("brief", [r])

        self.assertIsNotNone(out)
        self.assertNotIn("摘要来源", out)
        self.assertNotIn("evaluator snapshot", out)

    def test_render_market_status_preserves_input_order(self) -> None:
        cn = _make_result(
            code="600519",
            name="贵州茅台",
            sentiment_score=60,
        )
        cn.market_phase_summary = {"market": "cn", "phase": "postmarket"}
        us = _make_result(
            code="AAPL",
            name="Apple",
            sentiment_score=90,
        )
        us.market_phase_summary = {"market": "us", "phase": "premarket"}

        out = render("markdown", [cn, us], summary_only=True)

        self.assertIsNotNone(out)
        self.assertIn("市场状态：A股 · 盘后", out)
        self.assertNotIn("市场状态：美股 · 盘前", out)

    def test_render_markdown_footer_uses_consistent_separator(self) -> None:
        r = _make_result(model_used="gemini/gemini-2.5-flash")

        with patch("src.services.report_renderer.get_config", return_value=_make_renderer_config(True)):
            out = render("markdown", [r], summary_only=True)

        self.assertIsNotNone(out)
        self.assertIn("报告生成时间：", out)
        self.assertIn("分析模型：gemini/gemini-2.5-flash", out)
        self.assertNotIn("分析模型: gemini/gemini-2.5-flash", out)

    def test_render_markdown_in_english(self) -> None:
        """Markdown renderer switches headings and summary labels for English reports."""
        r = _make_result(
            name="Kweichow Moutai",
            operation_advice="Buy",
            analysis_summary="Momentum remains constructive.",
            report_language="en",
        )
        out = render("markdown", [r], summary_only=True)
        self.assertIsNotNone(out)
        self.assertIn("Decision Dashboard", out)
        self.assertIn("Summary", out)
        self.assertIn("Buy", out)

    def test_render_markdown_market_snapshot_uses_template_context(self) -> None:
        """Market snapshot macro should render localized labels with template context."""
        r = _make_result(
            code="AAPL",
            name="Apple",
            operation_advice="Buy",
            report_language="en",
        )
        r.market_snapshot = {
            "close": "180.10",
            "prev_close": "178.25",
            "open": "179.00",
            "high": "181.20",
            "low": "177.80",
            "pct_chg": "+1.04%",
            "change_amount": "1.85",
            "amplitude": "1.91%",
            "volume": "1200000",
            "amount": "215000000",
            "price": "180.35",
            "volume_ratio": "1.2",
            "turnover_rate": "0.8%",
            "source": "polygon",
        }

        out = render("markdown", [r], summary_only=False)

        self.assertIsNotNone(out)
        self.assertIn("Market Snapshot", out)
        self.assertIn("Volume Ratio", out)

    def test_render_markdown_collapses_unavailable_chip_structure(self) -> None:
        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "持有观望"},
                "data_perspective": {
                    "chip_structure": {
                        "profit_ratio": "数据缺失，无法判断",
                        "avg_cost": "数据缺失，无法判断",
                        "concentration": "数据缺失，无法判断",
                        "chip_health": "数据缺失，无法判断",
                    }
                },
            }
        )

        out = render("markdown", [r], summary_only=False)

        self.assertIsNotNone(out)
        self.assertIn("**筹码**: 筹码分布未启用或数据源暂不可用，未纳入筹码判断。", out)
        self.assertEqual(out.count("数据缺失，无法判断"), 0)

    def test_render_markdown_renders_strategy_synthesis_with_localized_labels(self) -> None:
        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "持有观望"},
                "strategy_synthesis": {
                    "final_signal": "buy",
                    "confidence": 0.8,
                    "conflict_count": 1,
                    "conflict_severity": "medium",
                    "consensus_level": "medium",
                    "summary_key": "strategy_synthesis.with_conflicts",
                    "summary_params": {
                        "opinion_count": 2,
                        "final_signal": "buy",
                        "consensus_level": "medium",
                        "conflict_severity": "medium",
                        "conflict_count": 1,
                    },
                    "supporting_skills": [{"skill_id": "bull_trend", "signal": "buy", "confidence": 0.8}],
                    "opposing_skills": [{"skill_id": "hot_theme", "signal": "sell", "confidence": 0.75}],
                    "conflicts": [
                        {
                            "conflict_type": "directional_opposition",
                            "severity": "medium",
                            "description_key": "strategy_conflict.directional_opposition",
                            "participants": ["bull_trend", "hot_theme"],
                        }
                    ],
                },
            }
        )

        out = render("markdown", [r], summary_only=False)

        self.assertIsNotNone(out)
        self.assertIn("多策略综合", out)
        self.assertIn("综合信号: 买入", out)
        self.assertIn("默认多头趋势/买入/80%", out)
        self.assertIn("热点题材/卖出/75%", out)
        self.assertNotIn("bull_trend/买入", out)

    def test_render_templates_handle_legacy_strategy_synthesis_shapes(self) -> None:
        for platform in ("markdown", "wechat"):
            for malformed in ("bad-shape", ["bad-shape"], 42, True):
                result = _make_result(
                    dashboard={
                        "core_conclusion": {"one_sentence": "持有观望"},
                        "intelligence": {},
                        "battle_plan": {},
                        "strategy_synthesis": malformed,
                    }
                )

                out = render(platform, [result], summary_only=False)

                self.assertIsNotNone(out)
                self.assertNotIn("多策略综合", out)

            result = _make_result(
                dashboard={
                    "core_conclusion": {"one_sentence": "持有观望"},
                    "intelligence": {},
                    "battle_plan": {},
                    "strategy_synthesis": {
                        "final_signal": "hold",
                        "consensus_level": "insufficient",
                        "conflict_severity": "none",
                        "conflict_count": 0,
                        "supporting_skills": "bad-shape",
                        "opposing_skills": ["bad-shape"],
                        "conflicts": "bad-shape",
                        "summary_params": {"invalid_opinion_count": "3"},
                    },
                }
            )

            out = render(platform, [result], summary_only=False)

            self.assertIsNotNone(out)
            self.assertIn("多策略综合", out)
            self.assertIn("另有 3 个策略解析失败", out)

    def test_render_unknown_platform_returns_none(self) -> None:
        """Unknown platform returns None (caller fallback)."""
        r = _make_result()
        out = render("unknown_platform", [r])
        self.assertIsNone(out)

    def test_render_empty_results_returns_content(self) -> None:
        """Empty results still produces header."""
        out = render("markdown", [], summary_only=True)
        self.assertIsNotNone(out)
        self.assertIn("0", out)

    def test_render_rejects_path_traversal_platform(self) -> None:
        """Platform names containing path separators or dots return None."""
        r = _make_result()
        self.assertIsNone(render("../README", [r]))
        self.assertIsNone(render("markdown/../../etc", [r]))
        self.assertIsNone(render("", [r]))

    def test_render_markdown_preserves_zero_history_score_and_escapes_table_cells(self) -> None:
        """Numeric 0 is preserved and pipes/newlines inside table cells stay single-line."""
        r = _make_result(
            dashboard={
                "core_conclusion": {
                    "one_sentence": "等待确认",
                    "position_advice": {
                        "no_position": "分批低吸 | 等待放量\n不宜追高",
                        "has_position": "持有观察",
                    },
                },
                "intelligence": {"risk_alerts": []},
                "phase_decision": {
                    "action_window": "盘中 | 尾盘",
                    "immediate_action": "观望\n等待突破",
                    "next_check_time": "14:30",
                },
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "理想买入点：10.5 | 10.8\n分批吸纳",
                        "stop_loss": "10.0",
                    }
                },
            }
        )
        r.market_snapshot = {
            "close": "10.90",
            "prev_close": "10.90",
            "open": "10.80",
            "high": "11.00",
            "low": "10.75",
            "pct_chg": 0,
            "change_amount": 0,
            "amplitude": "2.29%",
            "volume": 0,
            "amount": 0,
            "price": "10.90",
            "volume_ratio": 0,
            "turnover_rate": 0,
            "source": "ak | em\nv2",
        }
        history_rows = [
            {
                "created_at": "2026-03-20 09:30:00",
                "sentiment_score": 0,
                "action": None,
                "action_label": "止损 | 减仓\n立即执行",
                "operation_advice": "卖出",
                "trend_prediction": "弱势 | 破位",
            }
        ]

        out = render(
            "markdown",
            [r],
            summary_only=False,
            extra_context={"history_by_code": {"600519": history_rows}},
        )

        self.assertIsNotNone(out)
        self.assertIn("| 2026-03-20 09:30 | 0 | 止损 \\| 减仓 立即执行 | 弱势 \\| 破位 |", out)
        self.assertIn("| 🆕 **空仓者** | 分批低吸 \\| 等待放量 不宜追高 |", out)
        self.assertIn("| 盘中 \\| 尾盘 | 观望 等待突破 | 14:30 |", out)
        self.assertIn("| 理想买入点 | 10.5 \\| 10.8 分批吸纳 |", out)
        self.assertIn("| 10.90 | 0 | 0 | ak \\| em v2 |", out)

        table_lines = [line for line in out.splitlines() if line.startswith("|")]
        self.assertGreaterEqual(len(table_lines), 10)
        for line in table_lines:
            self.assertTrue(line.rstrip().endswith("|"), f"Malformed table row: {line!r}")

    def test_render_brief_collapses_multiline_summary(self) -> None:
        """Brief template keeps each stock entry on one clean line when summary has newlines."""
        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "第一句判断\n第二句补充"},
            }
        )

        out = render("brief", [r])

        self.assertIsNotNone(out)
        self.assertIn("第一句判断 第二句补充", out)
        self.assertNotIn("第一句判断\n第二句补充", out)

    def test_explicit_blank_position_advice_does_not_default_to_continue_holding(self) -> None:
        """Explicit null/blank has_position must render N/A instead of contradicting a Sell signal."""
        for blank_val in (None, "", "   "):
            with self.subTest(blank_val=blank_val):
                r = _make_result(
                    operation_advice="卖出",
                    dashboard={
                        "core_conclusion": {
                            "one_sentence": "趋势破位建议离场",
                            "position_advice": {
                                "no_position": "不追高",
                                "has_position": blank_val,
                            },
                        }
                    },
                )
                out = render("markdown", [r], summary_only=False)
                self.assertIsNotNone(out)
                self.assertIn("| 💼 **持仓者** | N/A |", out)
                self.assertNotIn("继续持有", out)

    def test_preserves_already_escaped_pipes_without_double_escaping(self) -> None:
        """Existing escaped \\| in cells and sniper values must not become \\\\|."""
        r = _make_result(
            dashboard={
                "core_conclusion": {
                    "one_sentence": "严格止损",
                    "position_advice": {
                        "no_position": "分批 \\| 轻仓",
                        "has_position": "持仓 \\| 设止损",
                    },
                },
                "battle_plan": {
                    "sniper_points": {
                        "stop_loss": "止损位：100 \\| 跌破即退出",
                    }
                },
            }
        )
        out = render("markdown", [r], summary_only=False)
        self.assertIsNotNone(out)
        self.assertIn("| 止损位 | 100 \\| 跌破即退出 |", out)
        self.assertNotIn("100 \\\\| 跌破即退出", out)
        self.assertIn("| 🆕 **空仓者** | 分批 \\| 轻仓 |", out)
        self.assertNotIn("分批 \\\\| 轻仓", out)

    def test_rendered_phase_decision_pipe_preserves_feishu_column_mapping(self) -> None:
        """Escaped pipes in collapsed table cells must not shift Feishu columns or spill into 列4."""
        from src.formatters import format_feishu_markdown

        r = _make_result(
            dashboard={
                "core_conclusion": {"one_sentence": "控制节奏"},
                "phase_decision": {
                    "action_window": "盘中\n仅在放量 | 跌破撤单",
                    "immediate_action": "保持观望",
                    "next_check_time": "14:30",
                },
            }
        )
        md = render("markdown", [r], summary_only=False)
        self.assertIsNotNone(md)
        feishu = format_feishu_markdown(md)
        self.assertIn("• 行动窗口：盘中 仅在放量 | 跌破撤单 | 当前动作：保持观望 | 下次检查：14:30", feishu)
        self.assertNotIn("列4", feishu)

    def test_resolve_templates_dir_prefers_pyinstaller_meipass_bundle(self) -> None:
        """Frozen PyInstaller runtime (_MEIPASS) resolves bundled templates before repo fallback."""
        import tempfile
        from pathlib import Path
        from src.services.report_renderer import _resolve_templates_dir

        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_templates = Path(tmpdir) / "templates"
            bundled_templates.mkdir(parents=True, exist_ok=True)
            (bundled_templates / "report_markdown.j2").write_text(
                "FROZEN_BUNDLE:{{ results[0].code }}",
                encoding="utf-8",
            )
            with patch("src.services.report_renderer.get_config", return_value=_make_renderer_config()), \
                 patch.object(sys, "_MEIPASS", tmpdir, create=True):
                self.assertEqual(_resolve_templates_dir(), bundled_templates)
                rendered = render("markdown", [_make_result(code="600519")], summary_only=True)
                self.assertEqual(rendered, "FROZEN_BUNDLE:600519")

            # Falls back cleanly to repo templates when _MEIPASS lacks templates/
            with tempfile.TemporaryDirectory() as empty_meipass:
                with patch("src.services.report_renderer.get_config", return_value=_make_renderer_config()), \
                     patch.object(sys, "_MEIPASS", empty_meipass, create=True):
                    resolved = _resolve_templates_dir()
                    self.assertTrue((resolved / "report_markdown.j2").is_file())
