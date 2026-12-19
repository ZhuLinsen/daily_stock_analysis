# -*- coding: utf-8 -*-
"""Regression tests for Issue #2875: single concise non-news degraded dimensions line."""

from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from data_provider.base import DataFetcherManager
from src.analysis_context_pack_overview import (
    format_non_news_degraded_dimensions_line,
    non_news_degraded_dimensions_disclosure,
    render_analysis_context_pack_overview,
)
from src.analyzer import AnalysisResult
from src.formatters import utf16_len
from src.notification import NotificationService
from src.report_language import SUPPORTED_REPORT_LANGUAGES
from src.services.analysis_context_builder import (
    AnalysisContextBuilder,
    PipelineAnalysisArtifacts,
)
from src.services.email_card_renderer import render_email_card_html
from src.services.empty_news import empty_news_disclosure
from src.services.feishu_card_builder import (
    build_feishu_cards_v2,
    extract_card_v2_fallback_markdown,
)
from src.services.history_service import HistoryService
from src.services.report_renderer import render
from src.services.report_viewmodel import build_dashboard_viewmodel
from src.services.stock_list_parser import parse_analysis_target
from src.services.telegram_html_renderer import (
    render_telegram_html_chunks,
    strip_telegram_html_tags,
)
from src.services.wecom_markdown_renderer import render_wecom_markdown_chunks


def _base_artifacts(**overrides) -> PipelineAnalysisArtifacts:
    payload = {
        "code": "600519",
        "stock_name": "贵州茅台",
        "market": "cn",
        "phase": {"market": "cn", "phase": "postmarket"},
        "base_context": {
            "code": "600519",
            "stock_name": "贵州茅台",
            "date": "2026-05-24",
            "today": {"date": "2026-05-24", "close": 1880.0},
            "yesterday": {"date": "2026-05-23", "close": 1860.0},
        },
        "enhanced_context": {
            "today": {"date": "2026-05-24", "close": 1880.0},
        },
        "realtime_quote": {"source": "akshare_em", "price": 1880.0},
        "trend_result": {"trend_status": "多头排列", "ma5": 1800.0},
        "chip_data": {
            "code": "600519",
            "date": "2026-05-24",
            "source": "akshare",
            "profit_ratio": 0.72,
            "avg_cost": 1700.0,
        },
        "fundamental_context": {
            "status": "ok",
            "coverage": {
                "valuation": "ok",
                "growth": "ok",
                "earnings": "ok",
                "capital_flow": "ok",
            },
            "capital_flow": {"status": "ok", "data": {"latest": 1}},
            "source_chain": [{"provider": "fundamental_pipeline", "result": "ok"}],
        },
        "news_context": "公司发布季度财报摘要",
        "news_result_count": 3,
        "metadata": {"query_id": "q-2875", "trigger_source": "api"},
    }
    payload.update(overrides)
    return PipelineAnalysisArtifacts(**payload)


def _make_result(
    *,
    code: str = "600519",
    name: str = "贵州茅台",
    report_language: str = "zh",
    overview: dict | None = None,
    news_result_count: int | None = 3,
    news_evidence_present: bool = True,
) -> AnalysisResult:
    result = AnalysisResult(
        code=code,
        name=name,
        sentiment_score=68,
        trend_prediction="看多",
        operation_advice="买入",
        decision_type="buy",
        analysis_summary="核心趋势稳健。",
        report_language=report_language,
        news_result_count=news_result_count,
        news_evidence_present=news_evidence_present,
        dashboard={
            "core_conclusion": {
                "one_sentence": "趋势稳健，分批观察。",
                "time_sensitivity": "本周内",
                "position_advice": {
                    "no_position": "回踩支撑关注",
                    "has_position": "继续持有",
                },
            },
            "intelligence": {
                "sentiment_summary": "整体偏正面",
                "earnings_outlook": "业绩平稳增长",
            },
            "battle_plan": {
                "sniper_points": {
                    "ideal_buy": "1820.00",
                    "stop_loss": "1760.00",
                    "take_profit": "1960.00",
                },
                "position_strategy": {
                    "suggested_position": "30%",
                    "entry_plan": "分两批介入",
                    "risk_control": "跌破止损离场",
                },
                "action_checklist": ["✅ 均线多头排列"],
            },
        },
    )
    result.analysis_context_pack_overview = overview
    return result


def test_fundamental_timeout_and_non_timeout_failure_localized_lines():
    manager = DataFetcherManager(fetchers=[])
    timed_out_ctx = manager.build_failed_fundamental_context(
        "600519",
        "TimeoutError: fundamental stage timed out after 5.0s",
    )
    pack_timeout = AnalysisContextBuilder.build(
        _base_artifacts(fundamental_context=timed_out_ctx, chip_data=None)
    )
    overview_timeout = render_analysis_context_pack_overview(pack_timeout, report_language="zh")

    expected_timeout = {
        "zh": "⚠️ 部分数据维度受限：基本面（超时）、筹码（缺失），以下结论仅基于已获取数据。",
        "en": "⚠️ Degraded data dimensions: fundamentals (timed out), chip (missing); conclusions below reflect available data only.",
        "ko": "⚠️ 일부 데이터 차원 제한: 펀더멘털(시간 초과), 매물대(누락) — 아래 결론은 확보된 데이터만 반영했습니다.",
    }
    assert set(expected_timeout) == set(SUPPORTED_REPORT_LANGUAGES)
    for lang, expected in expected_timeout.items():
        line = format_non_news_degraded_dimensions_line(overview_timeout, report_language=lang)
        assert line == expected
        assert "\n" not in line

    # Non-timeout fetch failure must say fetch failed, NOT timed out
    failed_ctx = manager.build_failed_fundamental_context(
        "600519",
        "ConnectionError: upstream 502 bad gateway",
    )
    overview_failed = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=failed_ctx))
    )
    assert (
        format_non_news_degraded_dimensions_line(overview_failed, report_language="zh")
        == "⚠️ 部分数据维度受限：基本面（获取失败），以下结论仅基于已获取数据。"
    )
    assert (
        format_non_news_degraded_dimensions_line(overview_failed, report_language="en")
        == "⚠️ Degraded data dimensions: fundamentals (fetch failed); conclusions below reflect available data only."
    )
    assert (
        format_non_news_degraded_dimensions_line(overview_failed, report_language="ko")
        == "⚠️ 일부 데이터 차원 제한: 펀더멘털(수집 실패) — 아래 결론은 확보된 데이터만 반영했습니다."
    )


def test_capital_flow_only_failure_surfaces_capital_flow_without_redundant_fundamentals_partial():
    partial_cf_failed_ctx = {
        "market": "cn",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "ok",
            "capital_flow": "failed",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "capital_flow": {
            "status": "failed",
            "data": {},
            "errors": ["capital_flow timeout after 1.5s"],
            "source_chain": [{"provider": "akshare", "result": "failed"}],
        },
        "source_chain": [{"provider": "akshare", "result": "partial"}],
        "errors": ["capital_flow timeout after 1.5s"],
    }
    overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=partial_cf_failed_ctx))
    )
    assert (
        format_non_news_degraded_dimensions_line(overview, report_language="zh")
        == "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
    )
    assert (
        format_non_news_degraded_dimensions_line(overview, report_language="en")
        == "⚠️ Degraded data dimensions: capital flow (timed out); conclusions below reflect available data only."
    )
    assert (
        format_non_news_degraded_dimensions_line(overview, report_language="ko")
        == "⚠️ 일부 데이터 차원 제한: 자금 흐름(시간 초과) — 아래 결론은 확보된 데이터만 반영했습니다."
    )


def test_not_supported_fallback_intraday_overlay_healthy_and_legacy_emit_empty():
    # 1. US stock: capital_flow not_supported & chip not_supported (plus legacy chip missing on US market)
    us_ctx = {
        "market": "us",
        "status": "ok",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "not_supported",
            "capital_flow": "not_supported",
            "dragon_tiger": "not_supported",
            "boards": "not_supported",
        },
        "capital_flow": {"status": "not_supported", "data": {}, "errors": ["not supported"]},
        "source_chain": [{"provider": "yfinance", "result": "ok"}],
    }
    us_overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="AAPL",
                stock_name="Apple",
                market="us",
                chip_data=None,
                fundamental_context=us_ctx,
                metadata={"query_id": "q-us", "trigger_source": "api", "chip_not_supported": True},
            )
        )
    )
    for lang in SUPPORTED_REPORT_LANGUAGES:
        assert format_non_news_degraded_dimensions_line(us_overview, report_language=lang) == ""

    # Legacy US snapshot where chip was persisted as missing before chip_not_supported metadata existed
    legacy_us_overview = {
        "subject": {"code": "AAPL", "market": "us"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "available"},
            {"key": "technical", "status": "available"},
            {"key": "fundamentals", "status": "available"},
            {"key": "capital_flow", "status": "not_supported"},
            {"key": "chip", "status": "missing", "missing_reasons": ["chip_distribution_missing"]},
        ],
    }
    assert format_non_news_degraded_dimensions_line(legacy_us_overview, report_language="en") == ""

    # 2. Normal intraday run: quote fallback + technical partial (intraday_realtime_overlay)
    intraday_overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                realtime_quote={"source": "fallback", "price": 1880.0, "fallback_from": "efinance"},
                enhanced_context={"today": {"close": 1880.0, "is_partial_bar": True, "is_estimated": True}},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(intraday_overview, report_language="zh") == ""

    # 3. Healthy CN ETF where fundamentals status is partial purely due to structural not_supported blocks
    etf_ctx = {
        "market": "cn",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "not_supported",
            "earnings": "not_supported",
            "institution": "not_supported",
            "capital_flow": "not_supported",
            "dragon_tiger": "not_supported",
            "boards": "not_supported",
        },
        "capital_flow": {"status": "not_supported", "data": {}},
    }
    etf_overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="510300",
                stock_name="沪深300ETF",
                chip_data=None,
                fundamental_context=etf_ctx,
                metadata={"query_id": "q-etf", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(etf_overview, report_language="zh") == ""

    # 4. Healthy stock & legacy missing overview
    healthy_overview = render_analysis_context_pack_overview(AnalysisContextBuilder.build(_base_artifacts()))
    assert format_non_news_degraded_dimensions_line(healthy_overview, report_language="zh") == ""
    assert format_non_news_degraded_dimensions_line(None, report_language="zh") == ""
    assert format_non_news_degraded_dimensions_line({}, report_language="zh") == ""
    assert format_non_news_degraded_dimensions_line("not-json", report_language="zh") == ""


def test_news_dimension_never_duplicated_and_sensitive_strings_never_leak():
    poisoned_overview = {
        "subject": {"code": "600519", "market": "cn"},
        "blocks": [
            {
                "key": "news",
                "label": "https://hooks.example.test/webhook?token=secret123",
                "status": "missing",
                "warnings": ["Traceback: /home/ubuntu/.env"],
                "missing_reasons": ["news_context_missing"],
            },
            {
                "key": "fundamentals",
                "label": "Traceback (most recent call last): /srv/app/secret.py api_key=sk-live-999",
                "status": "partial",
                "source": "https://internal.vendor.local:8443/v1?password=p4ss",
                "warnings": ["Traceback: File /etc/passwd"],
                "missing_reasons": ["https://secret-url.example/path"],
            },
        ],
    }

    # News missing alone -> non-news helper returns empty string (no duplicate with empty_news_disclosure)
    news_only_overview = {
        "subject": {"code": "600519", "market": "cn"},
        "blocks": [{"key": "news", "status": "missing", "missing_reasons": ["news_context_missing"]}],
    }
    assert format_non_news_degraded_dimensions_line(news_only_overview, report_language="zh") == ""

    for lang in SUPPORTED_REPORT_LANGUAGES:
        line = format_non_news_degraded_dimensions_line(poisoned_overview, report_language=lang)
        assert line
        for forbidden in (
            "新闻",
            "news",
            "뉴스",
            "https://",
            "hooks.example",
            "secret",
            "sk-live",
            "Traceback",
            "/home/",
            "/srv/",
            "/etc/",
            "password",
            "8443",
        ):
            assert forbidden not in line


@pytest.mark.parametrize("lang", tuple(SUPPORTED_REPORT_LANGUAGES))
def test_consistent_single_line_across_all_full_reports_and_rich_cards_while_brief_stays_compact(lang: str):
    overview = {
        "subject": {"code": "600519", "market": "cn"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "available"},
            {"key": "technical", "status": "available"},
            {"key": "news", "status": "missing", "missing_reasons": ["news_context_missing"]},
            {
                "key": "fundamentals",
                "status": "fetch_failed",
                "warnings": ["fundamental_timeout"],
                "missing_reasons": ["fundamental_pipeline_failed"],
            },
            {"key": "capital_flow", "status": "not_supported"},
            {"key": "chip", "status": "missing", "missing_reasons": ["chip_distribution_missing"]},
        ],
    }
    result = _make_result(
        report_language=lang,
        overview=overview,
        news_result_count=0,
        news_evidence_present=False,
    )
    expected_line = format_non_news_degraded_dimensions_line(overview, report_language=lang)
    expected_news_line = empty_news_disclosure(result, lang)
    assert expected_line
    assert expected_news_line

    # 1. Jinja2 templates: report_markdown.j2 & report_wechat.j2 show once; report_brief.j2 & summary_only omit it
    md_full = render("markdown", [result], report_date="2026-05-24", summary_only=False)
    wechat_full = render("wechat", [result], report_date="2026-05-24", summary_only=False)
    brief_out = render("brief", [result], report_date="2026-05-24", summary_only=False)
    md_summary = render("markdown", [result], report_date="2026-05-24", summary_only=True)
    wechat_summary = render("wechat", [result], report_date="2026-05-24", summary_only=True)

    assert md_full is not None and md_full.count(expected_line) == 1
    assert md_full.count(expected_news_line) == 1
    assert wechat_full is not None and wechat_full.count(expected_line) == 1
    assert wechat_full.count(expected_news_line) == 1
    assert brief_out is not None and expected_line not in brief_out
    assert md_summary is not None and expected_line not in md_summary
    assert wechat_summary is not None and expected_line not in wechat_summary

    # 2. String fallback generators (REPORT_RENDERER_ENABLED=false) & HistoryService markdown rebuild
    service = NotificationService()
    fake_cfg = SimpleNamespace(
        report_renderer_enabled=False,
        report_language=lang,
        report_show_llm_model=False,
        report_summary_only=False,
    )
    with patch("src.notification.get_config", return_value=fake_cfg):
        dash_fallback = service.generate_dashboard_report([result], report_date="2026-05-24")
        wechat_fallback = service.generate_wechat_dashboard([result])
        daily_fallback = service.generate_daily_report([result], report_date="2026-05-24")
        single_fallback = service.generate_single_stock_report(result)
        brief_fallback = service.generate_brief_report([result], report_date="2026-05-24")

    assert dash_fallback.count(expected_line) == 1
    assert wechat_fallback.count(expected_line) == 1
    assert daily_fallback.count(expected_line) == 1
    assert single_fallback.count(expected_line) == 1
    assert expected_line not in brief_fallback

    # HistoryService rebuild from persisted context_snapshot
    history_service = HistoryService.__new__(HistoryService)
    raw_dict = result.to_dict()
    record = SimpleNamespace(
        id=1,
        code="600519",
        name="贵州茅台",
        sentiment_score=68,
        trend_prediction="看多",
        operation_advice="买入",
        analysis_summary="核心趋势稳健。",
        news_content="",
        created_at=None,
        raw_result=json.dumps(raw_dict, ensure_ascii=False),
        context_snapshot=json.dumps(
            {"analysis_context_pack_overview": overview},
            ensure_ascii=False,
        ),
    )
    rebuilt = history_service._rebuild_analysis_result(raw_dict, record)
    assert rebuilt is not None
    assert non_news_degraded_dimensions_disclosure(rebuilt, lang) == expected_line
    hist_md = history_service._generate_single_stock_markdown(rebuilt, record)
    assert hist_md.count(expected_line) == 1

    # 3. ViewModel + 4 rich card renderers (Email HTML, Feishu Card 2.0, Telegram HTML, WeCom Markdown)
    vm = build_dashboard_viewmodel(
        [result],
        report_language=lang,
        report_date="2026-05-24",
        empty_news_fn=empty_news_disclosure,
    )
    assert len(vm.stocks) == 1
    assert vm.stocks[0].degraded_dimensions_disclosure == expected_line
    assert vm.stocks[0].empty_news_disclosure == expected_news_line

    email_html = render_email_card_html(vm)
    assert email_html is not None
    assert email_html.count(expected_line) == 1
    assert email_html.count(expected_news_line) == 1
    # Verify dark-mode legibility uses .tint.amber CSS classes without inline color/background overrides
    assert ".tint.amber{background:#623712" in email_html
    assert ".amber{color:#fde68a" in email_html

    feishu_cards = build_feishu_cards_v2(vm)
    assert len(feishu_cards) == 1
    feishu_json = json.dumps(feishu_cards[0], ensure_ascii=False)
    assert feishu_json.count(expected_line) == 1
    feishu_fallback = extract_card_v2_fallback_markdown(feishu_cards[0])
    assert feishu_fallback.count(expected_line) == 1

    tg_chunks = render_telegram_html_chunks(vm)
    assert len(tg_chunks) >= 1
    tg_joined = "\n".join(tg_chunks)
    assert strip_telegram_html_tags(tg_joined).count(expected_line) == 1

    wecom_chunks = render_wecom_markdown_chunks(vm)
    assert len(wecom_chunks) >= 1
    wecom_joined = "\n".join(wecom_chunks)
    assert wecom_joined.count(expected_line) == 1
    for chunk in wecom_chunks:
        assert chunk.count("<font ") == chunk.count("</font>")


def test_special_characters_escaped_and_tight_chunk_budgets_respected():
    result = _make_result(report_language="en")
    vm = build_dashboard_viewmodel([result], report_language="en", report_date="2026-05-24")
    adversarial = (
        '⚠️ *ST* _italic_ `tick` [x](https://bad.example) '
        '<script>alert(1)</script> <font color="red">inj</font> <at id=all>all</at>\nline2'
    )
    stock_adv = replace(vm.stocks[0], degraded_dimensions_disclosure=adversarial)
    vm_adv = replace(vm, stocks=(stock_adv,))

    # Email HTML: escapes <script> and tags via Jinja autoescape
    email_html = render_email_card_html(vm_adv)
    assert email_html is not None
    assert "<script>" not in email_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in email_html

    # Feishu Card 2.0: strips <at>/<font>, escapes * and `, flattens line break
    feishu_cards = build_feishu_cards_v2(vm_adv)
    feishu_raw = json.dumps(feishu_cards, ensure_ascii=False)
    feishu_fb = extract_card_v2_fallback_markdown(feishu_cards[0])
    assert "<at id=all>" not in feishu_raw
    assert '<font color="red">' not in feishu_raw
    assert r"\*ST\*" in feishu_fb
    assert r"\`tick\`" in feishu_fb

    # Telegram HTML: escapes HTML tags, flattens newline, stays tag-balanced under tight UTF-16 budget
    tg_chunks = render_telegram_html_chunks(vm_adv, max_utf16=520)
    assert len(tg_chunks) >= 1
    tg_all = "\n".join(tg_chunks)
    assert "<script>" not in tg_all
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in tg_all
    for ch in tg_chunks:
        assert utf16_len(ch) <= 520
        assert ch.count("<blockquote") == ch.count("</blockquote>")

    # WeCom Markdown: strips injected <font>, escapes < > and Markdown syntax, balances <font> under tight budget
    wecom_chunks = render_wecom_markdown_chunks(vm_adv, max_bytes=560)
    assert len(wecom_chunks) >= 1
    wecom_all = "\n".join(wecom_chunks)
    assert "<script>" not in wecom_all
    assert '<font color="red">' not in wecom_all
    assert "&lt;script&gt;" in wecom_all
    assert r"\*ST\*" in wecom_all
    assert r"\`tick\`" in wecom_all
    for ch in wecom_chunks:
        assert len(ch.encode("utf-8")) <= 560
        assert ch.count("<font ") == ch.count("</font>")


def test_pipeline_marks_chip_not_supported_for_non_cn_etf_and_index():
    from src.core.pipeline import StockAnalysisPipeline

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.query_source = "unit_test"
    pipeline.config = SimpleNamespace(enable_chip_distribution=True)

    cn_stock = pipeline._build_legacy_analysis_artifacts(
        code="600519",
        stock_name="贵州茅台",
        market="cn",
        phase=None,
        context={},
        enhanced_context={},
        realtime_quote=None,
        trend_result=None,
        chip_data=None,
        fundamental_context=None,
        news_context=None,
        news_result_count=None,
        query_id="q-cn",
    )
    assert "chip_not_supported" not in cn_stock.metadata

    us_stock = pipeline._build_legacy_analysis_artifacts(
        code="AAPL",
        stock_name="Apple",
        market="us",
        phase=None,
        context={},
        enhanced_context={},
        realtime_quote=None,
        trend_result=None,
        chip_data=None,
        fundamental_context=None,
        news_context=None,
        news_result_count=None,
        query_id="q-us",
    )
    assert us_stock.metadata.get("chip_not_supported") is True

    cn_etf = pipeline._build_agent_analysis_artifacts(
        code="510300",
        stock_name="沪深300ETF",
        market="cn",
        phase=None,
        initial_context={},
        fundamental_context=None,
        query_id="q-etf",
    )
    assert cn_etf.metadata.get("chip_not_supported") is True

    index_target = parse_analysis_target("sh000001")
    cn_index = pipeline._build_legacy_analysis_artifacts(
        code="sh000001",
        stock_name="上证指数",
        market="cn",
        phase=None,
        context={},
        enhanced_context={},
        realtime_quote=None,
        trend_result=None,
        chip_data=None,
        fundamental_context=None,
        news_context=None,
        news_result_count=None,
        query_id="q-idx",
        analysis_target=index_target,
    )
    assert cn_index.metadata.get("chip_not_supported") is True
