# -*- coding: utf-8 -*-
"""End-to-end contract tests across persistence, API, Markdown, rich cards, and share images (Issue #2783)."""

from __future__ import annotations

from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.v1.schemas.history import CandlestickPatternEvidence, ReportDetails
from src.analyzer import AnalysisResult
from src.notification import NotificationService
from src.services.candlestick_evidence import (
    extract_candlestick_patterns,
    format_candlestick_evidence,
    normalize_candlestick_patterns,
    sanitize_candlestick_payload,
)
from src.services.history_service import HistoryService
from src.services.report_builder_service import build_analysis_report_payload
from src.services.report_renderer import render as render_jinja_report
from src.services.report_viewmodel import build_stock_viewmodel
from src.share_image import build_share_image_html
from src.storage import DatabaseManager

SAMPLE_PATTERNS = [
    {
        "pattern_id": "morning_star",
        "direction": "bullish",
        "strength": "strong",
        "confirmed_date": "2026-06-12",
    },
    {
        "pattern_id": "double_bottom",
        "direction": "bullish",
        "strength": "strong",
        "confirmed_date": "2026-06-11",
    },
]


def _make_result(*, patterns=None, report_language: str = "zh", with_dashboard: bool = True) -> AnalysisResult:
    dashboard = (
        {
            "core_conclusion": {
                "one_sentence": "短线企稳观察。",
                "time_sensitivity": "本周内",
                "position_advice": {"no_position": "分批观察", "has_position": "继续持有"},
            },
            "data_perspective": {
                "trend_status": {"ma_alignment": "多头排列", "is_bullish": True, "trend_score": 78},
                "price_position": {"current_price": 1520.0, "ma5": 1500.0, "ma10": 1490.0, "ma20": 1470.0, "bias_ma5": 1.33},
            },
        }
        if with_dashboard
        else None
    )
    return AnalysisResult(
        code="600519",
        name="贵州茅台",
        sentiment_score=72,
        trend_prediction="看多",
        operation_advice="买入",
        decision_type="buy",
        report_language=report_language,
        dashboard=dashboard,
        analysis_summary="短线企稳观察。",
        candlestick_patterns=list(patterns) if patterns is not None else [],
    )


class TestValidationExtractionAndSanitization:
    def test_extract_precedence_explicit_empty_overrides_snapshot(self) -> None:
        snapshot = {
            "enhanced_context": {
                "trend_analysis": {"candlestick_patterns": SAMPLE_PATTERNS},
            }
        }
        # Raw absent -> falls back to snapshot
        assert len(extract_candlestick_patterns({}, snapshot)) == 2
        # Raw explicitly empty [] -> authoritative absence, never resurrects snapshot!
        assert extract_candlestick_patterns({"candlestick_patterns": []}, snapshot) == []
        # Agent snapshot trend_result fallback works too
        agent_snap = {
            "enhanced_context": {
                "trend_result": {"candlestick_patterns": [SAMPLE_PATTERNS[0]]},
            }
        }
        assert extract_candlestick_patterns({}, agent_snap) == [SAMPLE_PATTERNS[0]]

    def test_sanitize_payload_strips_malicious_text_without_mutating_input(self) -> None:
        raw = {
            "code": "600519",
            "candlestick_patterns": [
                SAMPLE_PATTERNS[0],
                {
                    "pattern_id": "morning_star",
                    "direction": "bullish",
                    "strength": "strong",
                    "confirmed_date": "2026-06-12",
                    "name": "<script>alert(1)</script>",
                },
            ],
            "dashboard": {
                "data_perspective": {
                    "candlestick_patterns": [{"name": "INJECTED"}],
                }
            },
        }
        original = json.dumps(raw, sort_keys=True)
        cleaned = sanitize_candlestick_payload(raw)
        assert json.dumps(raw, sort_keys=True) == original  # never mutated
        assert cleaned["candlestick_patterns"] == [SAMPLE_PATTERNS[0]]
        assert "candlestick_patterns" not in cleaned["dashboard"]["data_perspective"]

    def test_pydantic_schema_strictly_validates_catalog_and_iso_date(self) -> None:
        valid = CandlestickPatternEvidence(**SAMPLE_PATTERNS[0])
        assert valid.pattern_id == "morning_star"
        details = ReportDetails(candlestick_patterns=SAMPLE_PATTERNS)
        assert len(details.candlestick_patterns) == 2

        with pytest.raises(Exception):
            CandlestickPatternEvidence(
                pattern_id="morning_star",
                direction="bearish",  # wrong direction for morning_star!
                strength="strong",
                confirmed_date="2026-06-12",
            )
        with pytest.raises(Exception):
            CandlestickPatternEvidence(
                pattern_id="morning_star",
                direction="bullish",
                strength="strong",
                confirmed_date="2026-02-30",  # invalid calendar date!
            )


class TestAllReportSurfacesAndEmptyOmission:
    def test_viewmodel_jinja_default_markdown_history_and_share_image(self) -> None:
        for lang, expected_label, expected_name in (
            ("zh", "近期 K 线形态", "早晨之星"),
            ("en", "Recent candlestick patterns", "Morning Star"),
            ("ko", "최근 캔들 패턴", "샛별형"),
        ):
            res = _make_result(patterns=SAMPLE_PATTERNS, report_language=lang)
            empty_res = _make_result(patterns=[], report_language=lang)

            # 1. Rich card ViewModel (feeds Email, Feishu, Telegram, WeCom)
            vm = build_stock_viewmodel(res, report_language=lang)
            assert any(m.label == expected_label and expected_name in m.value for m in vm.technicals)
            vm_empty = build_stock_viewmodel(empty_res, report_language=lang)
            assert not any(m.label == expected_label for m in vm_empty.technicals)

            # 2. Jinja Markdown & WeChat templates
            md_j2 = render_jinja_report("markdown", [res], report_date="2026-06-12")
            assert expected_label in md_j2 and expected_name in md_j2 and "2026-06-12" in md_j2
            md_j2_empty = render_jinja_report("markdown", [empty_res], report_date="2026-06-12")
            assert expected_label not in md_j2_empty

            wc_j2 = render_jinja_report("wechat", [res], report_date="2026-06-12")
            assert expected_label in wc_j2 and expected_name in wc_j2
            wc_j2_empty = render_jinja_report("wechat", [empty_res], report_date="2026-06-12")
            assert expected_label not in wc_j2_empty

            # 3. Default Python NotificationService formatting methods
            notifier = NotificationService.__new__(NotificationService)
            notifier._report_summary_only = False
            notifier._report_show_llm_model = False
            notifier._stock_name_cache = {}
            notifier._config = SimpleNamespace(
                report_language=lang,
                report_show_llm_model=False,
                report_renderer_enabled=False,
                report_summary_only=False,
            )
            with patch("src.notification.get_config", return_value=notifier._config):
                dash_md = notifier.generate_dashboard_report([res], report_date="2026-06-12")
                single_md = notifier.generate_single_stock_report(res)
                wc_md = notifier.generate_wechat_dashboard([res])
                dash_empty = notifier.generate_dashboard_report([empty_res], report_date="2026-06-12")

            assert expected_label in dash_md and expected_name in dash_md
            assert expected_label in single_md and expected_name in single_md
            assert expected_label in wc_md and expected_name in wc_md
            assert expected_label not in dash_empty

            # 4. Structured share image poster HTML
            poster_html = build_share_image_html(single_md, structured_payload=res.to_dict())
            assert expected_name in poster_html and "2026-06-12" in poster_html
            poster_empty = build_share_image_html(dash_empty, structured_payload=empty_res.to_dict())
            assert expected_name not in poster_empty
            assert poster_html.count('class="pattern-row"') == 2
            assert 'class="pattern-panel"' not in poster_empty
            assert expected_name not in poster_html.split('class="pattern-panel"')[0].split('technical-grid">')[-1]

    def test_structured_card_renders_each_confirmed_pattern_once(self) -> None:
        from src.services.email_card_renderer import render_email_card_html
        from tests.test_structured_cards import _sample_dashboard

        for lang, label, name in (
            ("zh", "近期 K 线形态", "早晨之星"),
            ("en", "Recent candlestick patterns", "Morning Star"),
            ("ko", "최근 캔들 패턴", "샛별형"),
        ):
            for data in (SAMPLE_PATTERNS, []):
                stock = build_stock_viewmodel(_make_result(patterns=data, report_language=lang), report_language=lang)
                dashboard = _sample_dashboard(include_market=False, stocks=(stock,), lang=lang)
                for webview in (False, True):
                    html = render_email_card_html(dashboard, webview=webview)
                    assert html.count(label) == html.count(name) == int(bool(data))
                    if data:
                        assert html.index(name) < html.index("2026-06-12", html.index(name))
                        assert "2026-06-11" in html
                        assert "morning_star" not in html

    def test_missing_dashboard_still_surfaces_deterministic_evidence(self) -> None:
        res_no_dash = _make_result(patterns=[SAMPLE_PATTERNS[0]], report_language="en", with_dashboard=False)
        vm = build_stock_viewmodel(res_no_dash, report_language="en")
        assert any(m.label == "Recent candlestick patterns" and "Morning Star" in m.value for m in vm.technicals)
        md_j2 = render_jinja_report("markdown", [res_no_dash], report_date="2026-06-12")
        assert "Recent candlestick patterns" in md_j2 and "Morning Star" in md_j2

    def test_sqlite_roundtrip_without_context_snapshot_and_compact_details_privacy(self, tmp_path) -> None:
        db = DatabaseManager(f"sqlite:///{tmp_path / 'candlestick_test.db'}")
        res = _make_result(patterns=SAMPLE_PATTERNS, report_language="zh")

        # Save with SAVE_CONTEXT_SNAPSHOT=False (context_snapshot=None!)
        saved = db.save_analysis_history(
            result=res,
            query_id="q-no-snap-1",
            report_type="detailed",
            news_content=None,
            context_snapshot=None,
            save_snapshot=False,
        )
        assert saved >= 1

        history_service = HistoryService(db_manager=db)
        records = db.get_analysis_history(query_id="q-no-snap-1", limit=1)
        assert len(records) == 1
        detail = history_service.get_history_detail_by_id(records[0].id)
        assert detail is not None
        assert detail["raw_result"]["candlestick_patterns"] == SAMPLE_PATTERNS

        md_report = history_service.get_markdown_report("q-no-snap-1")
        assert md_report is not None
        assert "近期 K 线形态" in md_report and "早晨之星" in md_report and "2026-06-12" in md_report

        # Compact details (summary-only, no baseline details) MUST NOT leak raw_result or context_snapshot!
        compact_payload = build_analysis_report_payload(
            report_data={
                "meta": {"query_id": "q-compact", "stock_code": "600519"},
                "summary": {"analysis_summary": "ok"},
                "strategy": {},
                "details": {},
            },
            query_id="q-compact",
            stock_code="600519",
            stock_name="贵州茅台",
            fallback_raw_result_payload={"candlestick_patterns": SAMPLE_PATTERNS},
        )
        assert compact_payload["details"] == {"candlestick_patterns": SAMPLE_PATTERNS}
        assert "raw_result" not in compact_payload["details"]
        assert "context_snapshot" not in compact_payload["details"]

        # Re-projecting compact details containing only candlestick_patterns stays compact,
        # INCLUDING after Pydantic ReportDetails.model_dump() fills optional None keys!
        dumped_compact = ReportDetails(candlestick_patterns=SAMPLE_PATTERNS).model_dump()
        reprojected = build_analysis_report_payload(
            report_data={
                "meta": {"query_id": "q-compact", "stock_code": "600519"},
                "summary": {"analysis_summary": "ok"},
                "strategy": {},
                "details": dumped_compact,
            },
            query_id="q-compact",
            stock_code="600519",
            stock_name="贵州茅台",
            fallback_raw_result_payload={"raw_response": "PRIVATE", "candlestick_patterns": SAMPLE_PATTERNS},
        )
        assert reprojected["details"] == {"candlestick_patterns": SAMPLE_PATTERNS}
        assert "raw_result" not in reprojected["details"]

        # Explicit empty [] in raw_result survives sanitize_candlestick_payload and NEVER resurrects snapshot!
        snap_with_old = {"enhanced_context": {"trend_analysis": {"candlestick_patterns": SAMPLE_PATTERNS}}}
        sanitized_empty_raw = sanitize_candlestick_payload({"candlestick_patterns": []})
        assert sanitized_empty_raw["candlestick_patterns"] == []
        assert extract_candlestick_patterns(sanitized_empty_raw, snap_with_old) == []

        # Deeply nested malformed JSON (550 levels) never triggers RecursionError!
        deep: list = []
        cur = deep
        for _ in range(550):
            nxt: list = []
            cur.append(nxt)
            cur = nxt
        deep_cleaned = sanitize_candlestick_payload({"code": "600519", "candlestick_patterns": deep})
        assert deep_cleaned["candlestick_patterns"] == []
