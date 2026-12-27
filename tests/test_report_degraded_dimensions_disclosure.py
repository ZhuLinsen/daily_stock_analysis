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


@pytest.mark.parametrize("lang", SUPPORTED_REPORT_LANGUAGES)
@pytest.mark.parametrize("status,count", [("timeout", 0), ("no_opinion_in_prompt", 2), (None, 0), (None, None)])
def test_dashboard_and_summary_cards_keep_the_same_news_warning(lang, status, count):
    from src.config import Config

    overview = {"blocks": [{"key": "chip", "status": "missing", "missing_reasons": ["chip_distribution_missing"]}]}
    stock = _make_result(report_language=lang, overview=overview, news_result_count=count, news_evidence_present=False)
    stock.agent_news_status = status
    warning = empty_news_disclosure(stock, lang)
    degraded = non_news_degraded_dimensions_disclosure(stock, lang)
    assert warning and degraded
    cfg = Config(report_language=lang, report_renderer_enabled=False)
    with patch("src.notification.get_config", return_value=cfg):
        service = NotificationService()
        dashboard = service.generate_dashboard_report([stock])
        compact = service.build_report_viewmodel([stock], summary_only=True, history_by_code={})
    assert dashboard.count(warning) == dashboard.count(degraded) == 1
    assert dashboard.index(warning) < dashboard.index(stock.dashboard["intelligence"]["sentiment_summary"])
    assert compact is not None
    for text in (
        render_email_card_html(compact),
        "\n".join(extract_card_v2_fallback_markdown(c) for c in build_feishu_cards_v2(compact)),
        strip_telegram_html_tags("\n".join(render_telegram_html_chunks(compact))),
        "\n".join(render_wecom_markdown_chunks(compact)),
    ):
        assert text and text.count(warning) == 1
        assert degraded not in text


def test_multi_page_compact_cards_preserve_warning_owner_and_do_not_warn_on_evidence():
    results = [
        _make_result(code=f"6090{i:02d}", name=f"公司 🍀 {i}", report_language="en",
                     news_result_count=0, news_evidence_present=bool(i % 2))
        for i in range(18)
    ]
    vm = build_dashboard_viewmodel(results, report_language="en", summary_only=True, empty_news_fn=empty_news_disclosure)
    warning = empty_news_disclosure(results[0], "en")
    assert warning
    telegram = render_telegram_html_chunks(vm, max_utf16=512)
    wecom = render_wecom_markdown_chunks(vm, max_bytes=560)
    cards = build_feishu_cards_v2(vm, max_card_bytes=2600)
    assert all(utf16_len(chunk) <= 512 for chunk in telegram)
    assert all(len(chunk.encode("utf-8")) <= 560 for chunk in wecom)
    assert all(len(json.dumps(card, ensure_ascii=True).encode("utf-8")) <= 2600 for card in cards)
    for pages in (telegram, wecom, [extract_card_v2_fallback_markdown(c) for c in cards]):
        assert len(pages) > 1
        for page in pages:
            assert page.count(warning) == sum(s.code in page for s in results[::2])
        assert all(sum(page.count(s.code) for page in pages) == 1 for s in results)
    for compact in (True, False):
        html = render_email_card_html(replace(vm, summary_only=compact))
        assert html and html.count(warning) == len(results[::2])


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


def test_disabled_realtime_quote_or_chip_distribution_never_emits_false_missing_warning():
    from src.core.pipeline import StockAnalysisPipeline

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.query_source = "unit_test"
    pipeline.config = SimpleNamespace(
        enable_realtime_quote=False,
        enable_chip_distribution=False,
    )

    artifacts = _base_artifacts(realtime_quote=None, chip_data=None)
    _, disabled_overview = pipeline._build_analysis_context_pack_outputs(
        artifacts,
        report_language="zh",
        code="600519",
        query_id="q-disabled",
    )
    assert disabled_overview is not None
    # P5 input data quality scoring remains untouched (missing=35), while public degraded banner skips disabled switches
    assert disabled_overview["data_quality"]["block_scores"]["quote"] == 35
    assert disabled_overview["data_quality"]["block_scores"]["chip"] == 35
    for lang in SUPPORTED_REPORT_LANGUAGES:
        assert format_non_news_degraded_dimensions_line(disabled_overview, report_language=lang) == ""

    pipeline.config = SimpleNamespace(
        enable_realtime_quote=True,
        enable_chip_distribution=True,
    )
    _, enabled_overview = pipeline._build_analysis_context_pack_outputs(
        artifacts,
        report_language="zh",
        code="600519",
        query_id="q-enabled",
    )
    assert format_non_news_degraded_dimensions_line(enabled_overview, report_language="zh") == (
        "⚠️ 部分数据维度受限：行情（缺失）、筹码（缺失），以下结论仅基于已获取数据。"
    )


def test_cn_sector_only_capital_flow_without_per_stock_flow_surfaces_degraded_capital_flow():
    from unittest.mock import Mock

    manager = DataFetcherManager.__new__(DataFetcherManager)
    manager._fundamental_adapter = Mock()
    manager._get_fetchers_snapshot = lambda: []
    manager._run_with_retry = lambda task, timeout, name, **kw: (task(), None, 5)

    fake_cfg = SimpleNamespace(
        enable_capital_flow=True,
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )

    def _healthy_non_cf_context(cf_block):
        return {
            "market": "cn",
            "status": "partial" if cf_block.get("status") != "ok" else "ok",
            "coverage": {
                "valuation": "ok",
                "growth": "ok",
                "earnings": "ok",
                "institution": "ok",
                "capital_flow": cf_block.get("status", "ok"),
                "dragon_tiger": "ok",
                "boards": "ok",
            },
            "capital_flow": cf_block,
        }

    with patch("src.config.get_config", return_value=fake_cfg):
        # Case A: sector_rankings succeeded (so manager status="ok"), but stock_flow timed out
        manager._fundamental_adapter.get_capital_flow.return_value = {
            "status": "partial",
            "stock_flow": {},
            "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}], "bottom": []},
            "source_chain": ["sector_flow:akshare"],
            "errors": ["stock_individual_fund_flow:ReadTimeout"],
        }
        cf_timeout = manager.get_capital_flow_context("600519", budget_seconds=1.5)
        assert cf_timeout["status"] == "ok"
        overview_timeout = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(fundamental_context=_healthy_non_cf_context(cf_timeout))
            )
        )
        assert format_non_news_degraded_dimensions_line(overview_timeout, report_language="zh") == (
            "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
        )
        assert format_non_news_degraded_dimensions_line(overview_timeout, report_language="en") == (
            "⚠️ Degraded data dimensions: capital flow (timed out); conclusions below reflect available data only."
        )

        # Case B: sector_rankings succeeded, stock_flow failed with non-timeout error
        manager._fundamental_adapter.get_capital_flow.return_value = {
            "status": "partial",
            "stock_flow": {},
            "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}], "bottom": []},
            "source_chain": ["sector_flow:akshare"],
            "errors": ["stock_individual_fund_flow:ConnectionError"],
        }
        cf_failed = manager.get_capital_flow_context("600519", budget_seconds=1.5)
        overview_failed = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(fundamental_context=_healthy_non_cf_context(cf_failed))
            )
        )
        assert format_non_news_degraded_dimensions_line(overview_failed, report_language="zh") == (
            "⚠️ 部分数据维度受限：资金流（获取失败），以下结论仅基于已获取数据。"
        )

        # Case C: sector_rankings succeeded, stock_flow empty without explicit error
        manager._fundamental_adapter.get_capital_flow.return_value = {
            "status": "partial",
            "stock_flow": {},
            "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}], "bottom": []},
            "source_chain": ["sector_flow:akshare"],
            "errors": [],
        }
        cf_missing = manager.get_capital_flow_context("600519", budget_seconds=1.5)
        overview_missing = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(fundamental_context=_healthy_non_cf_context(cf_missing))
            )
        )
        assert format_non_news_degraded_dimensions_line(overview_missing, report_language="zh") == (
            "⚠️ 部分数据维度受限：资金流（缺失），以下结论仅基于已获取数据。"
        )


def test_hk_futu_opend_capital_flow_failure_surfaces_degraded_while_yfinance_only_hk_stays_silent():
    import threading
    from unittest.mock import Mock
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    def _make_hk_manager():
        mgr = DataFetcherManager.__new__(DataFetcherManager)
        mgr._fundamental_cache = {}
        mgr._fundamental_cache_lock = threading.Lock()
        mgr._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
        mgr._prune_fundamental_cache = lambda *args, **kwargs: None
        mgr._run_with_retry = lambda task, timeout, name, **kw: (task(), None, 5)
        mgr._yfinance_fundamental_adapter = Mock()
        mgr._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
            "status": "ok",
            "growth": {"revenue_yoy": 12.0, "net_profit_yoy": 15.0, "roe": 18.0, "gross_margin": 45.0},
            "earnings": {"financial_report": {"net_profit_parent": 3e10, "revenue": 1e11, "operating_cash_flow": 4e10}},
            "belong_boards": [{"name": "Internet"}],
            "source_chain": [{"provider": "yfinance.info", "result": "ok", "duration_ms": 5}],
            "errors": [],
        }
        return mgr

    hk_quote = UnifiedRealtimeQuote(
        code="HK00700",
        name="腾讯控股",
        price=380.0,
        source=RealtimeSource.TENCENT,
        pe_ratio=19.5,
        pb_ratio=3.6,
        total_mv=3.6e12,
        circ_mv=3.6e12,
    )
    fake_cfg = SimpleNamespace(
        fundamental_stage_timeout_seconds=3.0,
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )

    # 1. Futu OpenD NOT configured -> HK capital_flow is structural not_supported (silent)
    mgr_no_futu = _make_hk_manager()
    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch("data_provider.futu_fetcher.FutuFetcher.has_configured_endpoint", return_value=False),
    ):
        ctx_no_futu = mgr_no_futu._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
    assert ctx_no_futu["capital_flow"]["status"] == "not_supported"
    ov_no_futu = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_no_futu,
                metadata={"query_id": "q-hk-nofutu", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_no_futu, report_language="zh") == ""

    # 2. Futu OpenD configured, Futu get_capital_flow returns None (all Futu blocks empty -> falls back to yfinance for growth/earnings)
    mgr_futu_fail = _make_hk_manager()
    fake_futu_fetcher = Mock()
    fake_futu_fetcher.get_financials_statements.return_value = None
    fake_futu_fetcher.get_stock_basicinfo.return_value = None
    fake_futu_fetcher.get_company_profile.return_value = None
    fake_futu_fetcher.get_corporate_actions_dividends.return_value = None
    fake_futu_fetcher.get_corporate_actions_stock_splits.return_value = None
    fake_futu_fetcher.get_capital_flow.return_value = None
    fake_futu_fetcher.get_owner_plate.return_value = None
    mgr_futu_fail._futu_fundamental_fetcher = fake_futu_fetcher

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch("data_provider.futu_fetcher.FutuFetcher.has_configured_endpoint", return_value=True),
    ):
        ctx_futu_fail = mgr_futu_fail._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
    assert ctx_futu_fail["capital_flow"]["status"] == "failed"
    ov_futu_fail = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_futu_fail,
                metadata={"query_id": "q-hk-futufail", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_futu_fail, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（获取失败），以下结论仅基于已获取数据。"
    )

    # 3. Whole Futu bundle timeout caused by a non-capital-flow request blocking (OR-COR-b0d8e451):
    # exercises REAL DataFetcherManager._run_with_retry / _run_with_timeout while yfinance fallback succeeds.
    import pandas as pd
    from threading import Event

    release_futu = Event()
    mgr_bundle_timeout = DataFetcherManager.__new__(DataFetcherManager)
    mgr_bundle_timeout._fundamental_cache = {}
    mgr_bundle_timeout._fundamental_cache_lock = threading.Lock()
    mgr_bundle_timeout._fundamental_timeout_worker_limit = 4
    mgr_bundle_timeout._fundamental_timeout_slots = threading.BoundedSemaphore(4)
    mgr_bundle_timeout._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr_bundle_timeout._prune_fundamental_cache = lambda *args, **kwargs: None
    mgr_bundle_timeout._yfinance_fundamental_adapter = mgr_no_futu._yfinance_fundamental_adapter

    blocking_futu_fetcher = Mock()
    blocking_futu_fetcher.get_stock_basicinfo.side_effect = lambda _code: (release_futu.wait(5.0), None)[1]
    blocking_futu_fetcher.get_capital_flow.return_value = pd.DataFrame(
        [{"capital_flow_item_time": "2026-05-24", "main_in_flow": 50.0}]
    )
    mgr_bundle_timeout._futu_fundamental_fetcher = blocking_futu_fetcher

    short_timeout_cfg = SimpleNamespace(
        fundamental_stage_timeout_seconds=1.0,
        fundamental_fetch_timeout_seconds=0.05,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )
    try:
        with (
            patch("src.config.get_config", return_value=short_timeout_cfg),
            patch("data_provider.futu_fetcher.FutuFetcher.has_configured_endpoint", return_value=True),
        ):
            ctx_bundle_timeout = mgr_bundle_timeout._build_offshore_fundamental_context(
                "HK00700",
                market="hk",
                realtime_quote=hk_quote,
            )
        # Assert call_count == 0 BEFORE unblocking the timed-out worker to eliminate thread race
        assert blocking_futu_fetcher.get_capital_flow.call_count == 0
    finally:
        release_futu.set()

    # get_capital_flow was never even called because get_stock_basicinfo blocked the bundle;
    # yfinance succeeded for growth/earnings, so capital_flow must stay not_supported (zero false attribution!).
    assert ctx_bundle_timeout["growth"]["status"] == "ok"
    assert ctx_bundle_timeout["capital_flow"]["status"] == "not_supported"
    ov_bundle_timeout = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_bundle_timeout,
                metadata={"query_id": "q-hk-bundle-timeout", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_bundle_timeout, report_language="zh") == ""

    # 4. Non-capital-flow sub-step exception inside FutuFundamentalAdapter does NOT abort or poison capital_flow
    mgr_non_cf_exc = _make_hk_manager()
    exc_futu_fetcher = Mock()
    exc_futu_fetcher.get_stock_basicinfo.side_effect = RuntimeError("static_info parse error")
    exc_futu_fetcher.get_financials_statements.side_effect = RuntimeError("financials parse error")
    exc_futu_fetcher.get_corporate_actions_dividends.return_value = {"dividend_list": []}
    exc_futu_fetcher.get_corporate_actions_stock_splits.return_value = {"split_list": []}
    exc_futu_fetcher.get_capital_flow.return_value = pd.DataFrame()
    exc_futu_fetcher.get_owner_plate.return_value = pd.DataFrame()
    mgr_non_cf_exc._futu_fundamental_fetcher = exc_futu_fetcher

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch("data_provider.futu_fetcher.FutuFetcher.has_configured_endpoint", return_value=True),
    ):
        ctx_non_cf_exc = mgr_non_cf_exc._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
    assert exc_futu_fetcher.get_capital_flow.call_count == 1
    assert ctx_non_cf_exc["capital_flow"]["status"] == "not_supported"
    ov_non_cf_exc = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_non_cf_exc,
                metadata={"query_id": "q-hk-non-cf-exc", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_non_cf_exc, report_language="zh") == ""

    # 5. Explicit exception/timeout raised inside get_capital_flow itself IS surfaced accurately as capital_flow timed out
    mgr_cf_timeout = _make_hk_manager()
    cf_timeout_fetcher = Mock()
    cf_timeout_fetcher.get_stock_basicinfo.return_value = pd.DataFrame()
    cf_timeout_fetcher.get_company_profile.return_value = pd.DataFrame()
    cf_timeout_fetcher.get_financials_statements.return_value = {"report_list": []}
    cf_timeout_fetcher.get_corporate_actions_dividends.return_value = {"dividend_list": []}
    cf_timeout_fetcher.get_corporate_actions_stock_splits.return_value = {"split_list": []}
    cf_timeout_fetcher.get_capital_flow.side_effect = TimeoutError("OpenD get_capital_flow timed out")
    cf_timeout_fetcher.get_owner_plate.return_value = pd.DataFrame()
    mgr_cf_timeout._futu_fundamental_fetcher = cf_timeout_fetcher

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch("data_provider.futu_fetcher.FutuFetcher.has_configured_endpoint", return_value=True),
    ):
        ctx_cf_timeout = mgr_cf_timeout._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
    assert ctx_cf_timeout["capital_flow"]["status"] == "failed"
    ov_cf_timeout = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_cf_timeout,
                metadata={"query_id": "q-hk-cf-timeout", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_cf_timeout, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
    )


def test_fundamental_bundle_timeout_with_reused_realtime_quote_valuation_surfaces_timed_out():
    import threading
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    manager = DataFetcherManager.__new__(DataFetcherManager)
    manager._fundamental_cache = {}
    manager._fundamental_cache_lock = threading.Lock()
    manager._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    manager._prune_fundamental_cache = lambda *args, **kwargs: None

    cn_quote = UnifiedRealtimeQuote(
        code="600519",
        name="贵州茅台",
        price=1880.0,
        source=RealtimeSource.TENCENT,
        pe_ratio=26.5,
        pb_ratio=8.4,
        total_mv=2.36e12,
        circ_mv=2.36e12,
    )
    fake_cfg = SimpleNamespace(
        enable_fundamental_pipeline=True,
        fundamental_stage_timeout_seconds=2.0,
        fundamental_fetch_timeout_seconds=1.0,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )
    healthy_cf = {
        "status": "ok",
        "data": {"stock_flow": {"main_net_inflow": 1.2e8}, "sector_rankings": {}},
        "source_chain": [{"provider": "akshare", "result": "ok", "duration_ms": 10}],
        "errors": [],
    }
    healthy_block = {
        "status": "ok",
        "data": {"is_on_list": False},
        "source_chain": [{"provider": "akshare", "result": "ok", "duration_ms": 5}],
        "errors": [],
    }

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch.object(
            manager,
            "_run_with_retry",
            return_value=(None, "fundamental_bundle timeout (>1.0s)", 1000),
        ),
        patch.object(manager, "get_capital_flow_context", return_value=healthy_cf),
        patch.object(manager, "get_dragon_tiger_context", return_value=healthy_block),
        patch.object(manager, "get_board_context", return_value=healthy_block),
    ):
        ctx = manager.get_fundamental_context("600519", realtime_quote=cn_quote, budget_seconds=2.0)

    assert ctx["status"] == "partial"
    assert ctx["valuation"]["status"] == "ok"
    assert ctx["growth"]["status"] == "failed"

    overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=ctx))
    )
    assert format_non_news_degraded_dimensions_line(overview, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )
    assert format_non_news_degraded_dimensions_line(overview, report_language="en") == (
        "⚠️ Degraded data dimensions: fundamentals (timed out); conclusions below reflect available data only."
    )
    assert format_non_news_degraded_dimensions_line(overview, report_language="ko") == (
        "⚠️ 일부 데이터 차원 제한: 펀더멘털(시간 초과) — 아래 결론은 확보된 데이터만 반영했습니다."
    )


def test_agent_mode_tool_recovery_clears_false_pre_run_missing_in_report_and_saved_history():
    from threading import Event
    from unittest.mock import Mock
    from data_provider.realtime_types import ChipDistribution, RealtimeSource, UnifiedRealtimeQuote
    from src.agent.executor import AgentResult
    from src.agent.llm_adapter import ToolCall
    from src.agent.runner import _execute_tools
    from src.agent.runtime_facts import AgentRuntimeFacts
    from src.agent.tools import data_tools
    from src.agent.tools.registry import ToolRegistry
    from src.config import Config
    from src.core.pipeline import StockAnalysisPipeline
    from src.enums import ReportType
    from src.search_service import SearchResponse
    from src.stock_analyzer import TrendAnalysisResult

    recovered_chip = ChipDistribution(
        code="600519",
        date="2026-05-24",
        source="akshare",
        profit_ratio=0.72,
        avg_cost=1520.0,
        cost_90_low=1400.0,
        cost_90_high=1680.0,
        concentration_90=0.09,
        cost_70_low=1460.0,
        cost_70_high=1620.0,
        concentration_70=0.05,
    )
    quote = UnifiedRealtimeQuote(
        code="600519",
        name="贵州茅台",
        price=1880.0,
        source=RealtimeSource.TENCENT,
    )
    healthy_fund = {
        "market": "cn",
        "status": "ok",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "ok",
            "capital_flow": "ok",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "capital_flow": {
            "status": "ok",
            "data": {"stock_flow": {"main_net_inflow": 1e8}, "sector_rankings": {}},
        },
    }

    # 1. Accepted tool recovery during executor.run() clears pre-run chip=None
    def _run_with_recovered_chip(*args, **kwargs):
        registry = ToolRegistry()
        registry.register(data_tools.get_chip_distribution_tool)
        trace = []
        fake_mgr = Mock()
        fake_mgr.get_chip_distribution.return_value = recovered_chip
        with patch.object(data_tools, "_get_fetcher_manager", return_value=fake_mgr):
            _execute_tools(
                [ToolCall(id="tc-chip", name="get_chip_distribution", arguments={"stock_code": "600519"})],
                registry,
                1,
                None,
                trace,
                tool_call_timeout_seconds=10.0,
            )
        return AgentResult(
            success=True,
            content="{}",
            tool_calls_log=trace,
            runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 76,
                "trend_prediction": "看多",
                "operation_advice": "买入",
                "decision_type": "buy",
                "confidence_level": "中",
                "analysis_summary": "Agent 恢复筹码数据。",
            },
        )

    with (
        patch("src.core.pipeline.get_db") as mock_get_db,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as mock_search,
        patch("src.agent.factory.build_agent_executor") as mock_build_exec,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        mock_get_db.return_value.get_analysis_context.return_value = {
            "today": {"close": 1880.0},
            "yesterday": {"close": 1860.0},
            "date": "2026-05-24",
        }
        mock_get_db.return_value.save_analysis_history.return_value = 42
        mock_search.return_value.is_available = True
        mock_search.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        mock_build_exec.return_value.run.side_effect = _run_with_recovered_chip

        pipeline = StockAnalysisPipeline(
            config=Config(report_language="zh", enable_chip_distribution=True, enable_realtime_quote=True)
        )
        result = pipeline._analyze_with_agent(
            code="600519",
            stock_name="贵州茅台",
            report_type=ReportType.SIMPLE,
            query_id="q-agent-chip-recovered",
            realtime_quote=quote,
            chip_data=None,
            fundamental_context=healthy_fund,
            trend_result=TrendAnalysisResult(code="600519", current_price=1880.0, ma5=1860.0),
        )

    assert result is not None and result.success
    assert non_news_degraded_dimensions_disclosure(result, "zh") == ""

    saved_kwargs = mock_get_db.return_value.save_analysis_history.call_args.kwargs
    saved_snapshot = saved_kwargs["context_snapshot"]
    chip_block = next(
        b for b in saved_snapshot["analysis_context_pack_overview"]["blocks"] if b["key"] == "chip"
    )
    assert chip_block["status"] == "available"

    history_service = HistoryService.__new__(HistoryService)
    record = SimpleNamespace(
        id=42,
        code="600519",
        name="贵州茅台",
        sentiment_score=76,
        trend_prediction="看多",
        operation_advice="买入",
        analysis_summary="Agent 恢复筹码数据。",
        news_content="",
        created_at=None,
        raw_result=json.dumps(result.to_dict(), ensure_ascii=False),
        context_snapshot=json.dumps(saved_snapshot, ensure_ascii=False),
    )
    rebuilt = history_service._rebuild_analysis_result(result.to_dict(), record)
    hist_md = history_service._generate_single_stock_markdown(rebuilt, record)
    assert "筹码（缺失）" not in hist_md

    # 2. Timed-out background tool worker does NOT leak late completion into post-run overview
    release = Event()

    def _run_with_timed_out_chip(*args, **kwargs):
        registry = ToolRegistry()
        registry.register(data_tools.get_chip_distribution_tool)
        trace = []
        fake_mgr = Mock()

        def _slow_chip(_code):
            release.wait(5.0)
            return recovered_chip

        fake_mgr.get_chip_distribution.side_effect = _slow_chip
        with patch.object(data_tools, "_get_fetcher_manager", return_value=fake_mgr):
            try:
                _execute_tools(
                    [ToolCall(id="tc-chip-timeout", name="get_chip_distribution", arguments={"stock_code": "600519"})],
                    registry,
                    1,
                    None,
                    trace,
                    tool_call_timeout_seconds=0.05,
                )
            finally:
                release.set()
        return AgentResult(
            success=True,
            content="{}",
            tool_calls_log=trace,
            runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 60,
                "trend_prediction": "震荡",
                "operation_advice": "观望",
                "decision_type": "hold",
                "confidence_level": "低",
                "analysis_summary": "筹码工具超时。",
            },
        )

    with (
        patch("src.core.pipeline.get_db") as mock_get_db_to,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as mock_search_to,
        patch("src.agent.factory.build_agent_executor") as mock_build_exec_to,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        mock_get_db_to.return_value.get_analysis_context.return_value = {
            "today": {"close": 1880.0},
            "yesterday": {"close": 1860.0},
            "date": "2026-05-24",
        }
        mock_get_db_to.return_value.save_analysis_history.return_value = 43
        mock_search_to.return_value.is_available = True
        mock_search_to.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        mock_build_exec_to.return_value.run.side_effect = _run_with_timed_out_chip

        pipeline_to = StockAnalysisPipeline(
            config=Config(report_language="zh", enable_chip_distribution=True, enable_realtime_quote=True)
        )
        result_to = pipeline_to._analyze_with_agent(
            code="600519",
            stock_name="贵州茅台",
            report_type=ReportType.SIMPLE,
            query_id="q-agent-chip-timeout",
            realtime_quote=quote,
            chip_data=None,
            fundamental_context=healthy_fund,
            trend_result=TrendAnalysisResult(code="600519", current_price=1880.0, ma5=1860.0),
        )

    assert result_to is not None and result_to.success
    assert non_news_degraded_dimensions_disclosure(result_to, "zh") == (
        "⚠️ 部分数据维度受限：筹码（缺失），以下结论仅基于已获取数据。"
    )


def test_cn_etf_with_efinance_quote_lacking_pe_pb_never_emits_false_fundamental_partial():
    import threading
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    manager = DataFetcherManager.__new__(DataFetcherManager)
    manager._fundamental_cache = {}
    manager._fundamental_cache_lock = threading.Lock()
    manager._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    manager._prune_fundamental_cache = lambda *args, **kwargs: None

    # Real efinance ETF quote shape: price is present, corporate PE/PB/MV are None
    efinance_etf_quote = UnifiedRealtimeQuote(
        code="510300",
        name="沪深300ETF",
        price=3.95,
        source=RealtimeSource.EFINANCE,
        pe_ratio=None,
        pb_ratio=None,
        total_mv=None,
        circ_mv=None,
    )
    fake_cfg = SimpleNamespace(
        enable_fundamental_pipeline=True,
        fundamental_stage_timeout_seconds=2.0,
        fundamental_fetch_timeout_seconds=1.0,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch.object(
            manager,
            "_run_with_retry",
            return_value=(
                {
                    "status": "not_supported",
                    "growth": {},
                    "earnings": {},
                    "institution": {},
                    "source_chain": [],
                    "errors": ["stock_financial_abstract:empty"],
                },
                None,
                5,
            ),
        ),
    ):
        etf_ctx = manager.get_fundamental_context(
            "510300",
            realtime_quote=efinance_etf_quote,
            budget_seconds=2.0,
        )

    assert etf_ctx["status"] == "partial"
    assert etf_ctx["valuation"]["status"] == "partial"

    etf_overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="510300",
                stock_name="沪深300ETF",
                chip_data=None,
                fundamental_context=etf_ctx,
                metadata={"query_id": "q-etf-efinance", "chip_not_supported": True},
            )
        )
    )
    for lang in SUPPORTED_REPORT_LANGUAGES:
        assert format_non_news_degraded_dimensions_line(etf_overview, report_language=lang) == ""

    # Contrast: genuine stage timeout on ETF (budget_seconds=0 without pre-fetched quote) still surfaces timeout
    with patch("src.config.get_config", return_value=fake_cfg):
        etf_timeout_ctx = manager.get_fundamental_context("510300", budget_seconds=0.0)
    etf_timeout_overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="510300",
                stock_name="沪深300ETF",
                chip_data=None,
                fundamental_context=etf_timeout_ctx,
                metadata={"query_id": "q-etf-timeout", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(etf_timeout_overview, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )


def test_single_stock_report_respects_report_summary_only_parity_with_viewmodel():
    from src.config import Config

    overview = {
        "subject": {"code": "600519", "market": "cn"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "available"},
            {"key": "technical", "status": "available"},
            {
                "key": "fundamentals",
                "status": "fetch_failed",
                "warnings": ["fundamental_timeout"],
                "missing_reasons": ["fundamental_pipeline_failed"],
            },
            {"key": "chip", "status": "missing", "missing_reasons": ["chip_distribution_missing"]},
        ],
    }
    result = _make_result(report_language="zh", overview=overview)
    expected_line = format_non_news_degraded_dimensions_line(overview, report_language="zh")
    assert expected_line

    summary_cfg = Config(
        report_language="zh",
        report_summary_only=True,
        single_stock_notify=True,
        report_type="simple",
    )
    with patch("src.notification.get_config", return_value=summary_cfg):
        service = NotificationService()
        single_text = service.generate_single_stock_report(result)
        vm_summary = service.build_report_viewmodel([result], summary_only=True)
        tg_summary = "\n".join(render_telegram_html_chunks(vm_summary))

    assert expected_line not in single_text
    assert expected_line not in strip_telegram_html_tags(tg_summary)


def test_legacy_persisted_cn_etf_and_index_snapshots_never_emit_false_degraded_warnings():
    history_service = HistoryService.__new__(HistoryService)

    # 1. Pre-upgrade persisted CN ETF (510300): chip was saved as missing without chip_not_supported,
    # and fundamentals was saved as partial without structural_partial_only
    legacy_etf_overview = {
        "subject": {"code": "510300", "stock_name": "沪深300ETF", "market": "cn"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "available"},
            {"key": "technical", "status": "available"},
            {"key": "fundamentals", "status": "partial", "warnings": [], "missing_reasons": []},
            {"key": "chip", "status": "missing", "warnings": [], "missing_reasons": ["chip_distribution_missing"]},
        ],
    }
    etf_raw = _make_result(code="510300", name="沪深300ETF", report_language="zh").to_dict()
    etf_record = SimpleNamespace(
        id=101,
        code="510300",
        name="沪深300ETF",
        sentiment_score=65,
        trend_prediction="震荡",
        operation_advice="持有",
        analysis_summary="ETF 趋势平稳。",
        news_content="",
        created_at=None,
        raw_result=json.dumps(etf_raw, ensure_ascii=False),
        context_snapshot=json.dumps({"analysis_context_pack_overview": legacy_etf_overview}, ensure_ascii=False),
    )
    rebuilt_etf = history_service._rebuild_analysis_result(etf_raw, etf_record)
    assert non_news_degraded_dimensions_disclosure(rebuilt_etf, "zh") == ""
    assert "部分数据维度受限" not in history_service._generate_single_stock_markdown(rebuilt_etf, etf_record)

    # 2. Pre-upgrade persisted CN Index (sh000001 and 000300.SH): chip and fundamentals saved as missing
    for idx_code in ("sh000001", "000300.SH"):
        legacy_idx_overview = {
            "subject": {"code": idx_code, "stock_name": "指数", "market": "cn"},
            "blocks": [
                {"key": "quote", "status": "available"},
                {"key": "daily_bars", "status": "available"},
                {"key": "technical", "status": "available"},
                {
                    "key": "fundamentals",
                    "status": "missing",
                    "warnings": [],
                    "missing_reasons": ["fundamental_context_missing"],
                },
                {
                    "key": "chip",
                    "status": "missing",
                    "warnings": [],
                    "missing_reasons": ["chip_distribution_missing"],
                },
            ],
        }
        assert format_non_news_degraded_dimensions_line(legacy_idx_overview, report_language="zh") == ""

    # Genuine core bar failure on an index still surfaces cleanly
    degraded_idx_overview = {
        "subject": {"code": "sh000001", "stock_name": "上证指数", "market": "cn"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "missing", "missing_reasons": ["daily_bars_missing"]},
            {"key": "technical", "status": "available"},
            {"key": "chip", "status": "missing", "missing_reasons": ["chip_distribution_missing"]},
        ],
    }
    assert format_non_news_degraded_dimensions_line(degraded_idx_overview, report_language="zh") == (
        "⚠️ 部分数据维度受限：日线（缺失），以下结论仅基于已获取数据。"
    )


def test_pushplus_html_webview_card_and_markdown_fallback_render_degraded_line_once():
    from src.config import Config
    from src.notification_sender.pushplus_sender import PushplusSender

    overview = {
        "subject": {"code": "600519", "market": "cn"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "available"},
            {"key": "technical", "status": "available"},
            {
                "key": "fundamentals",
                "status": "fetch_failed",
                "warnings": ["fundamental_timeout"],
                "missing_reasons": ["fundamental_pipeline_failed"],
            },
        ],
    }
    result = _make_result(report_language="zh", overview=overview)
    expected_line = format_non_news_degraded_dimensions_line(overview, report_language="zh")
    md_full = render("markdown", [result], report_date="2026-05-24", summary_only=False)
    assert md_full is not None
    vm = build_dashboard_viewmodel([result], report_language="zh", report_date="2026-05-24")

    # 1. Native HTML card path (webview=True, <= 19.5KB)
    sender_html = PushplusSender(SimpleNamespace(pushplus_token="tok-test", pushplus_max_bytes=20000))
    captured_html = []
    with patch.object(
        sender_html,
        "_send_pushplus_message",
        side_effect=lambda api_url, body, title, **kw: (captured_html.append((body, kw)), True)[1],
    ):
        assert sender_html.send_to_pushplus(md_full, title="测试报告", viewmodel=vm) is True
    assert len(captured_html) == 1
    html_body, html_kw = captured_html[0]
    assert html_kw.get("template") == "html"
    assert html_body.count(expected_line) == 1
    assert ".tint.amber{background:#623712" in html_body

    # 2. Markdown fallback path when HTML card exceeds byte cap
    sender_md = PushplusSender(SimpleNamespace(pushplus_token="tok-test", pushplus_max_bytes=2500))
    captured_md = []
    with patch.object(
        sender_md,
        "_send_pushplus_message",
        side_effect=lambda api_url, body, title, **kw: (captured_md.append((body, kw)), True)[1],
    ):
        assert sender_md.send_to_pushplus(md_full, title="测试报告", viewmodel=vm) is True
    assert len(captured_md) >= 1
    md_joined = "\n".join(body for body, _ in captured_md)
    assert all(kw.get("template") != "html" for _, kw in captured_md)
    assert md_joined.count(expected_line) == 1


def test_real_futu_fetcher_cooldown_vs_sdk_timeout_and_ret_error():
    import sys
    import threading
    import time
    from unittest.mock import Mock
    import pandas as pd
    from data_provider.futu_fetcher import FutuFetcher
    from data_provider.futu_fundamental_adapter import FutuFundamentalAdapter
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    fake_futu_mod = SimpleNamespace(RET_OK=0, PeriodType=SimpleNamespace(DAY="DAY"))
    hk_quote = UnifiedRealtimeQuote(
        code="HK00700",
        name="腾讯控股",
        price=380.0,
        source=RealtimeSource.TENCENT,
        pe_ratio=19.5,
        pb_ratio=3.6,
        total_mv=3.6e12,
        circ_mv=3.6e12,
    )
    fake_cfg = SimpleNamespace(
        futu_opend_host="127.0.0.1",
        futu_opend_port=11111,
        fundamental_stage_timeout_seconds=3.0,
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )

    def _make_mgr(real_futu: FutuFetcher):
        mgr = DataFetcherManager.__new__(DataFetcherManager)
        mgr._fundamental_cache = {}
        mgr._fundamental_cache_lock = threading.Lock()
        mgr._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
        mgr._prune_fundamental_cache = lambda *args, **kwargs: None
        mgr._run_with_retry = lambda task, timeout, name, **kw: (task(), None, 5)
        mgr._futu_fundamental_fetcher = real_futu
        mgr._yfinance_fundamental_adapter = Mock()
        mgr._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
            "status": "ok",
            "growth": {"revenue_yoy": 12.0, "net_profit_yoy": 15.0, "roe": 18.0, "gross_margin": 45.0},
            "earnings": {"financial_report": {"net_profit_parent": 3e10, "revenue": 1e11, "operating_cash_flow": 4e10}},
            "belong_boards": [{"name": "Internet"}],
            "source_chain": [{"provider": "yfinance.info", "result": "ok", "duration_ms": 5}],
            "errors": [],
        }
        return mgr

    with (
        patch.dict(sys.modules, {"futu": fake_futu_mod}),
        patch("src.config.get_config", return_value=fake_cfg),
    ):
        # 1. Real FutuFetcher in OpenD connect cooldown (_get_ctx returns None; no SDK call attempted)
        cooldown_fetcher = FutuFetcher()
        cooldown_fetcher._available = True
        cooldown_fetcher._retry_after = time.monotonic() + 60.0
        ctx_cooldown = _make_mgr(cooldown_fetcher)._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
        assert ctx_cooldown["capital_flow"]["status"] == "not_supported"
        ov_cooldown = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(
                    code="HK00700",
                    stock_name="腾讯控股",
                    market="hk",
                    chip_data=None,
                    fundamental_context=ctx_cooldown,
                    metadata={"query_id": "q-real-futu-cooldown", "chip_not_supported": True},
                )
            )
        )
        assert format_non_news_degraded_dimensions_line(ov_cooldown, report_language="zh") == ""

        # 2. Real FutuFetcher with uninstalled futu-api (_available = False)
        uninstalled_fetcher = FutuFetcher()
        uninstalled_fetcher._available = False
        ctx_uninstalled = _make_mgr(uninstalled_fetcher)._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
        assert ctx_uninstalled["capital_flow"]["status"] == "not_supported"

        # 3. Real FutuFetcher with active SDK ctx whose get_capital_flow raises TimeoutError
        timeout_sdk_ctx = Mock()
        timeout_sdk_ctx.get_stock_basicinfo.return_value = (0, pd.DataFrame())
        timeout_sdk_ctx.get_company_profile.return_value = (0, pd.DataFrame())
        timeout_sdk_ctx.get_financials_statements.return_value = (0, {"report_list": []})
        timeout_sdk_ctx.get_corporate_actions_dividends.return_value = (0, {"dividend_list": []})
        timeout_sdk_ctx.get_corporate_actions_stock_splits.return_value = (0, {"split_list": []})
        timeout_sdk_ctx.get_capital_flow.side_effect = TimeoutError("OpenD request timed out")
        timeout_sdk_ctx.get_owner_plate.return_value = (0, pd.DataFrame())

        real_timeout_fetcher = FutuFetcher()
        real_timeout_fetcher._available = True
        real_timeout_fetcher._ctx = timeout_sdk_ctx

        ctx_real_timeout = _make_mgr(real_timeout_fetcher)._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
        assert ctx_real_timeout["capital_flow"]["status"] == "failed"
        ov_real_timeout = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(
                    code="HK00700",
                    stock_name="腾讯控股",
                    market="hk",
                    chip_data=None,
                    fundamental_context=ctx_real_timeout,
                    metadata={"query_id": "q-real-futu-timeout", "chip_not_supported": True},
                )
            )
        )
        assert format_non_news_degraded_dimensions_line(ov_real_timeout, report_language="zh") == (
            "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
        )

        # 4. Real FutuFetcher with active SDK ctx returning non-RET_OK error on get_capital_flow
        ret_err_ctx = Mock()
        ret_err_ctx.get_stock_basicinfo.return_value = (0, pd.DataFrame())
        ret_err_ctx.get_company_profile.return_value = (0, pd.DataFrame())
        ret_err_ctx.get_financials_statements.return_value = (0, {"report_list": []})
        ret_err_ctx.get_corporate_actions_dividends.return_value = (0, {"dividend_list": []})
        ret_err_ctx.get_corporate_actions_stock_splits.return_value = (0, {"split_list": []})
        ret_err_ctx.get_capital_flow.return_value = (-1, "permission denied")
        ret_err_ctx.get_owner_plate.return_value = (0, pd.DataFrame())

        real_err_fetcher = FutuFetcher()
        real_err_fetcher._available = True
        real_err_fetcher._ctx = ret_err_ctx

        ctx_real_err = _make_mgr(real_err_fetcher)._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )
        assert ctx_real_err["capital_flow"]["status"] == "failed"
        ov_real_err = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(
                    code="HK00700",
                    stock_name="腾讯控股",
                    market="hk",
                    chip_data=None,
                    fundamental_context=ctx_real_err,
                    metadata={"query_id": "q-real-futu-err", "chip_not_supported": True},
                )
            )
        )
        assert format_non_news_degraded_dimensions_line(ov_real_err, report_language="zh") == (
            "⚠️ 部分数据维度受限：资金流（获取失败），以下结论仅基于已获取数据。"
        )


def test_offshore_bundle_timeout_with_valid_realtime_quote_surfaces_fundamental_timeout():
    import threading
    from unittest.mock import Mock
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    us_quote = UnifiedRealtimeQuote(
        code="AAPL",
        name="Apple",
        price=215.0,
        source=RealtimeSource.TENCENT,
        pe_ratio=32.0,
        pb_ratio=45.0,
        total_mv=3.3e12,
        circ_mv=3.3e12,
    )
    fake_cfg = SimpleNamespace(
        fundamental_stage_timeout_seconds=2.0,
        fundamental_fetch_timeout_seconds=1.0,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )

    mgr = DataFetcherManager.__new__(DataFetcherManager)
    mgr._fundamental_cache = {}
    mgr._fundamental_cache_lock = threading.Lock()
    mgr._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr._prune_fundamental_cache = lambda *args, **kwargs: None
    mgr._yfinance_fundamental_adapter = Mock()
    mgr._run_with_retry = lambda task, timeout, name, **kw: (None, "fundamental_bundle_yfinance timeout (>1.0s)", 1000)

    with patch("src.config.get_config", return_value=fake_cfg):
        ctx = mgr._build_offshore_fundamental_context(
            "AAPL",
            market="us",
            realtime_quote=us_quote,
        )

    assert ctx["valuation"]["status"] == "ok"
    assert ctx["growth"]["status"] == "failed"
    assert ctx["earnings"]["status"] == "failed"
    assert ctx["status"] == "partial"

    overview = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="AAPL",
                stock_name="Apple",
                market="us",
                chip_data=None,
                fundamental_context=ctx,
                metadata={"query_id": "q-us-yf-timeout", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(overview, report_language="en") == (
        "⚠️ Degraded data dimensions: fundamentals (timed out); conclusions below reflect available data only."
    )


def test_agent_overlay_preserves_live_decisions_p5_score_and_rejects_degraded_or_stale_overwrites():
    from datetime import date
    from unittest.mock import Mock
    import pandas as pd
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
    from src.agent.executor import AgentResult
    from src.agent.llm_adapter import ToolCall
    from src.agent.runner import _execute_tools
    from src.agent.runtime_facts import AgentRuntimeFacts
    from src.agent.tools import analysis_tools, data_tools
    from src.agent.tools.registry import ToolRegistry
    from src.config import Config
    from src.core.pipeline import StockAnalysisPipeline
    from src.enums import ReportType
    from src.search_service import SearchResponse
    from src.stock_analyzer import TrendAnalysisResult

    quote = UnifiedRealtimeQuote(
        code="600519",
        name="贵州茅台",
        price=1880.0,
        source=RealtimeSource.TENCENT,
    )

    # 1. Valid pre-run stock-level capital_flow must NOT be overwritten by sector-only get_capital_flow
    # and live decision_type="buy" must NOT be mutated by tool evidence overlay
    valid_stock_cf_fund = {
        "market": "cn",
        "status": "ok",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "ok",
            "capital_flow": "ok",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "capital_flow": {
            "status": "ok",
            "data": {"stock_flow": {"main_net_inflow": 2.5e8}, "sector_rankings": {}},
        },
    }

    def _run_sector_only_cf(*args, **kwargs):
        registry = ToolRegistry()
        registry.register(data_tools.get_capital_flow_tool)
        trace = []
        fake_mgr = Mock()
        fake_mgr.get_capital_flow_context.return_value = {
            "status": "ok",
            "data": {"stock_flow": {}, "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}]}},
            "errors": [],
        }
        with patch.object(data_tools, "_get_fetcher_manager", return_value=fake_mgr):
            _execute_tools(
                [ToolCall(id="tc-cf", name="get_capital_flow", arguments={"stock_code": "600519"})],
                registry,
                1,
                None,
                trace,
            )
        return AgentResult(
            success=True,
            content="{}",
            tool_calls_log=trace,
            runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 82,
                "trend_prediction": "看多",
                "operation_advice": "买入",
                "decision_type": "buy",
                "confidence_level": "高",
                "analysis_summary": "主升趋势。",
            },
        )

    with (
        patch("src.core.pipeline.get_db") as mock_db1,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as mock_s1,
        patch("src.agent.factory.build_agent_executor") as mock_exec1,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        mock_db1.return_value.get_analysis_context.return_value = {
            "today": {"close": 1880.0},
            "yesterday": {"close": 1860.0},
            "date": "2026-05-24",
        }
        mock_db1.return_value.save_analysis_history.return_value = 51
        mock_s1.return_value.is_available = True
        mock_s1.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        mock_exec1.return_value.run.side_effect = _run_sector_only_cf

        pipeline1 = StockAnalysisPipeline(
            config=Config(report_language="zh", enable_chip_distribution=False, enable_realtime_quote=True)
        )
        res1 = pipeline1._analyze_with_agent(
            code="600519",
            stock_name="贵州茅台",
            report_type=ReportType.SIMPLE,
            query_id="q-agent-no-cf-downgrade",
            realtime_quote=quote,
            chip_data=None,
            fundamental_context=valid_stock_cf_fund,
            trend_result=TrendAnalysisResult(code="600519", current_price=1880.0, ma5=1860.0),
        )

    assert res1 is not None and res1.decision_type == "buy"
    assert non_news_degraded_dimensions_disclosure(res1, "zh") == ""

    # 2. HK proven Futu capital_flow failure must NOT be erased by A-share get_capital_flow returning not_supported
    hk_failed_cf_fund = {
        "market": "hk",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "not_supported",
            "capital_flow": "failed",
            "dragon_tiger": "not_supported",
            "boards": "ok",
        },
        "capital_flow": {
            "status": "failed",
            "data": {},
            "errors": ["capital_flow:TimeoutError:OpenD request timed out"],
        },
    }

    def _run_hk_not_supported_cf(*args, **kwargs):
        registry = ToolRegistry()
        registry.register(data_tools.get_capital_flow_tool)
        trace = []
        fake_mgr = Mock()
        fake_mgr.get_capital_flow_context.return_value = {"status": "not_supported", "data": {}, "errors": []}
        with patch.object(data_tools, "_get_fetcher_manager", return_value=fake_mgr):
            _execute_tools(
                [ToolCall(id="tc-hk-cf", name="get_capital_flow", arguments={"stock_code": "HK00700"})],
                registry,
                1,
                None,
                trace,
            )
        return AgentResult(
            success=True,
            content="{}",
            tool_calls_log=trace,
            runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 70,
                "trend_prediction": "看多",
                "operation_advice": "持有",
                "decision_type": "hold",
                "confidence_level": "中",
                "analysis_summary": "港股分析。",
            },
        )

    with (
        patch("src.core.pipeline.get_db") as mock_db2,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as mock_s2,
        patch("src.agent.factory.build_agent_executor") as mock_exec2,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        mock_db2.return_value.get_analysis_context.return_value = {
            "today": {"close": 380.0},
            "yesterday": {"close": 376.0},
            "date": "2026-05-24",
        }
        mock_db2.return_value.save_analysis_history.return_value = 52
        mock_s2.return_value.is_available = True
        mock_s2.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        mock_exec2.return_value.run.side_effect = _run_hk_not_supported_cf

        pipeline2 = StockAnalysisPipeline(config=Config(report_language="zh", enable_realtime_quote=True))
        res2 = pipeline2._analyze_with_agent(
            code="HK00700",
            stock_name="腾讯控股",
            report_type=ReportType.SIMPLE,
            query_id="q-agent-hk-cf-preserved",
            realtime_quote=UnifiedRealtimeQuote(code="HK00700", name="腾讯控股", price=380.0, source=RealtimeSource.TENCENT),
            chip_data=None,
            fundamental_context=hk_failed_cf_fund,
            trend_result=TrendAnalysisResult(code="HK00700", current_price=380.0, ma5=375.0),
        )

    assert non_news_degraded_dimensions_disclosure(res2, "zh") == (
        "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
    )

    # 3. Stale analyze_trend bars and failing get_stock_info (throwing in get_belong_boards) must NOT commit recovery
    stale_bars = pd.DataFrame(
        [
            {
                "date": f"2025-01-{day:02d}",
                "open": 1500.0 + day,
                "high": 1510.0 + day,
                "low": 1490.0 + day,
                "close": 1505.0 + day,
                "volume": 100000.0,
            }
            for day in range(1, 26)
        ]
    )
    stale_bars.attrs["_history_source"] = "db_cache_stale"

    def _run_stale_trend_and_failing_stock_info(*args, **kwargs):
        registry = ToolRegistry()
        registry.register(analysis_tools.analyze_trend_tool)
        registry.register(data_tools.get_stock_info_tool)
        trace = []
        fake_mgr = Mock()
        fake_mgr.get_fundamental_context.return_value = valid_stock_cf_fund
        fake_mgr.get_belong_boards.side_effect = RuntimeError("belong_boards crashed")
        with (
            patch.object(analysis_tools, "_fetch_trend_data", return_value=stale_bars),
            patch("src.services.history_loader.get_frozen_target_date", return_value=date(2026, 5, 24)),
            patch.object(data_tools, "_get_fetcher_manager", return_value=fake_mgr),
        ):
            # Test inline single-tool fast path (no timeout) for failing get_stock_info
            _execute_tools(
                [ToolCall(id="tc-info-fail", name="get_stock_info", arguments={"stock_code": "600519"})],
                registry,
                1,
                None,
                trace,
            )
            # Test stale analyze_trend
            _execute_tools(
                [ToolCall(id="tc-stale-trend", name="analyze_trend", arguments={"stock_code": "600519"})],
                registry,
                2,
                None,
                trace,
            )
        return AgentResult(
            success=True,
            content="{}",
            tool_calls_log=trace,
            runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 78,
                "trend_prediction": "看多",
                "operation_advice": "买入",
                "decision_type": "buy",
                "confidence_level": "高",
                "analysis_summary": "测试过期技术面与失败基本面工具。",
            },
        )

    phase = {
        "phase": "intraday",
        "market": "cn",
        "market_local_time": "2026-05-24T10:30:00+08:00",
        "is_trading_day": True,
        "is_market_open_now": True,
        "is_partial_bar": True,
        "warnings": [],
    }
    with (
        patch("src.core.pipeline.get_db") as mock_db3,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as mock_s3,
        patch("src.agent.factory.build_agent_executor") as mock_exec3,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        mock_db3.return_value.get_analysis_context.return_value = {
            "today": {"close": 1880.0},
            "yesterday": {"close": 1860.0},
            "date": "2026-05-24",
        }
        mock_db3.return_value.save_analysis_history.return_value = 53
        mock_s3.return_value.is_available = True
        mock_s3.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        mock_exec3.return_value.run.side_effect = _run_stale_trend_and_failing_stock_info

        pipeline3 = StockAnalysisPipeline(
            config=Config(report_language="zh", enable_chip_distribution=False, enable_realtime_quote=True)
        )
        res3 = pipeline3._analyze_with_agent(
            code="600519",
            stock_name="贵州茅台",
            report_type=ReportType.SIMPLE,
            query_id="q-agent-stale-and-failed-tool",
            realtime_quote=quote,
            chip_data=None,
            fundamental_context=None,
            trend_result=None,
            market_phase_context=phase,
            market_phase_summary=phase,
        )

    # Core technical remained missing -> confidence guardrail still capped "高" -> "中",
    # and both technical (missing) + fundamentals (missing) remain disclosed!
    assert res3.confidence_level == "中"
    assert non_news_degraded_dimensions_disclosure(res3, "zh") == (
        "⚠️ 部分数据维度受限：技术（缺失）、基本面（缺失），以下结论仅基于已获取数据。"
    )


def test_sector_ranking_timeout_and_cn_etf_real_subblock_failure_isolation():
    # 1. Sector-ranking timeout with empty stock_flow (no stock-level error) must report missing, NOT timed out
    cf_sector_timeout_ctx = {
        "market": "cn",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "ok",
            "capital_flow": "partial",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "capital_flow": {
            "status": "partial",
            "data": {"stock_flow": {}, "sector_rankings": {"top": [], "bottom": []}},
            "errors": ["stock_sector_fund_flow_rank:ReadTimeout"],
        },
    }
    ov_sector_to = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=cf_sector_timeout_ctx))
    )
    assert format_non_news_degraded_dimensions_line(ov_sector_to, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（缺失），以下结论仅基于已获取数据。"
    )

    # 2. CN ETF with a real non-timeout failed sub-block (e.g. valuation failed on runtime error) still surfaces partial
    etf_real_fail_ctx = {
        "market": "cn",
        "status": "partial",
        "coverage": {
            "valuation": "failed",
            "growth": "not_supported",
            "earnings": "not_supported",
            "institution": "not_supported",
            "capital_flow": "not_supported",
            "dragon_tiger": "not_supported",
            "boards": "not_supported",
        },
        "valuation": {"status": "failed", "data": {}, "errors": ["ConnectionResetError"]},
        "capital_flow": {"status": "not_supported", "data": {}},
    }
    ov_etf_fail = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="510300",
                stock_name="沪深300ETF",
                chip_data=None,
                fundamental_context=etf_real_fail_ctx,
                metadata={"query_id": "q-etf-real-fail", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_etf_fail, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（部分缺失），以下结论仅基于已获取数据。"
    )


def test_round2_us_blanket_fail_recovery_sector_cf_preservation_hk_cf_only_and_akshare_sector_failed():
    import sys
    import threading
    from unittest.mock import Mock
    import pandas as pd
    from data_provider.futu_fetcher import FutuFetcher
    from src.agent.data_evidence import CapturedDataArtifact
    from src.core.pipeline import StockAnalysisPipeline

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.query_source = "unit_test"
    pipeline.config = SimpleNamespace(
        enable_realtime_quote=True,
        enable_chip_distribution=False,
    )

    # 1. US blanket failed context (`build_failed_fundamental_context("AAPL", "TimeoutError")`)
    # recovered by Agent `get_stock_info("AAPL")` (`status="ok"`, `capital_flow="not_supported"`)
    # must NOT invent `capital flow (timed out)` on a US stock!
    mgr_helper = DataFetcherManager.__new__(DataFetcherManager)
    us_blanket_failed = mgr_helper.build_failed_fundamental_context("AAPL", "TimeoutError:stage budget exceeded")
    us_recovered_ok = {
        "market": "us",
        "status": "ok",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "not_supported",
            "capital_flow": "not_supported",
            "dragon_tiger": "not_supported",
            "boards": "ok",
        },
        "capital_flow": {"status": "not_supported", "data": {}, "errors": ["not supported"]},
    }
    us_initial = {
        "realtime_quote": {"source": "yfinance", "price": 215.0},
        "trend_result": {"trend_status": "多头排列", "ma5": 210.0},
    }
    us_daily = {"today": {"close": 215.0}, "yesterday": {"close": 212.0}, "date": "2026-05-24"}
    _, us_base_ov = pipeline._build_analysis_context_pack_outputs(
        pipeline._build_agent_analysis_artifacts(
            code="AAPL",
            stock_name="Apple",
            market="us",
            phase=None,
            initial_context=us_initial,
            fundamental_context=us_blanket_failed,
            query_id="q-us-blanket",
            base_context=us_daily,
        ),
        report_language="en",
        code="AAPL",
        query_id="q-us-blanket",
    )
    us_overlaid_ov = pipeline._build_post_agent_overview_overlay(
        base_overview=us_base_ov,
        captured_artifacts=[
            CapturedDataArtifact(
                kind="fundamental_context",
                payload=us_recovered_ok,
                stock_code="AAPL",
                query_code="AAPL",
                asset_type="stock",
            )
        ],
        code="AAPL",
        stock_name="Apple",
        market="us",
        phase=None,
        initial_context=us_initial,
        analysis_context=us_daily,
        fundamental_context=us_blanket_failed,
        portfolio_context=None,
        analysis_target=None,
        report_language="en",
        query_id="q-us-blanket",
    )
    assert format_non_news_degraded_dimensions_line(us_overlaid_ov, report_language="en") == ""

    # 2. CN `partial` context with independently proven `capital_flow` timeout followed by `get_stock_info`
    # returning `status="ok"` with sector-only `capital_flow` (`stock_flow={}`) MUST preserve `资金流（超时）`!
    cn_partial_cf_timeout = {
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
            "errors": ["stock_individual_fund_flow:ReadTimeout"],
        },
    }
    cn_sector_only_ok = {
        "market": "cn",
        "status": "ok",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "ok",
            "capital_flow": "ok",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "capital_flow": {
            "status": "ok",
            "data": {"stock_flow": {}, "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}]}},
            "errors": [],
        },
    }
    cn_initial = {
        "realtime_quote": {"source": "tencent", "price": 1880.0},
        "trend_result": {"trend_status": "多头排列", "ma5": 1860.0},
    }
    cn_daily_1bar = {"today": {"close": 1880.0}, "yesterday": {}, "date": "2026-05-24"}
    cn_daily_2bar = {"today": {"close": 1880.0}, "yesterday": {"close": 1860.0}, "date": "2026-05-24"}
    _, cn_base_ov = pipeline._build_analysis_context_pack_outputs(
        pipeline._build_agent_analysis_artifacts(
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase=None,
            initial_context=cn_initial,
            fundamental_context=cn_partial_cf_timeout,
            query_id="q-cn-cf-preserve",
            base_context=cn_daily_1bar,
        ),
        report_language="zh",
        code="600519",
        query_id="q-cn-cf-preserve",
    )
    cn_overlaid_ov = pipeline._build_post_agent_overview_overlay(
        base_overview=cn_base_ov,
        captured_artifacts=[
            CapturedDataArtifact(
                kind="fundamental_context",
                payload=cn_sector_only_ok,
                stock_code="600519",
                query_code="600519",
                asset_type="stock",
            ),
            CapturedDataArtifact(
                kind="daily_bars",
                payload=cn_daily_2bar,
                stock_code="600519",
                query_code="600519",
                asset_type="stock",
            ),
        ],
        code="600519",
        stock_name="贵州茅台",
        market="cn",
        phase=None,
        initial_context=cn_initial,
        analysis_context=cn_daily_1bar,
        fundamental_context=cn_partial_cf_timeout,
        portfolio_context=None,
        analysis_target=None,
        report_language="zh",
        query_id="q-cn-cf-preserve",
    )
    # 1-bar partial daily_bars upgraded to 2-bar available, while proven capital_flow timeout is preserved!
    assert format_non_news_degraded_dimensions_line(cn_overlaid_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
    )

    # Partial-to-partial `get_stock_info` upgrade where stock-level capital_flow WAS genuinely recovered
    cn_partial_cf_recovered = {
        **cn_partial_cf_timeout,
        "status": "partial",
        "coverage": {**cn_partial_cf_timeout["coverage"], "capital_flow": "ok", "dragon_tiger": "not_supported"},
        "capital_flow": {
            "status": "ok",
            "data": {"stock_flow": {"main_net_inflow": 1.8e8}, "sector_rankings": {}},
            "errors": [],
        },
    }
    cn_recovered_ov = pipeline._build_post_agent_overview_overlay(
        base_overview=cn_base_ov,
        captured_artifacts=[
            CapturedDataArtifact(
                kind="fundamental_context",
                payload=cn_partial_cf_recovered,
                stock_code="600519",
                query_code="600519",
                asset_type="stock",
            ),
            CapturedDataArtifact(
                kind="daily_bars",
                payload=cn_daily_2bar,
                stock_code="600519",
                query_code="600519",
                asset_type="stock",
            ),
        ],
        code="600519",
        stock_name="贵州茅台",
        market="cn",
        phase=None,
        initial_context=cn_initial,
        analysis_context=cn_daily_1bar,
        fundamental_context=cn_partial_cf_timeout,
        portfolio_context=None,
        analysis_target=None,
        report_language="zh",
        query_id="q-cn-cf-recovered",
    )
    assert format_non_news_degraded_dimensions_line(cn_recovered_ov, report_language="zh") == ""

    # 3. HK with quote=None, yfinance empty/no-error (`not_supported`), and ONLY Futu `capital_flow` timed out:
    # must surface `资金流（超时）` (NOT `基本面（超时）`)!
    fake_futu_mod = SimpleNamespace(
        RET_OK=0,
        PeriodType=SimpleNamespace(DAY="DAY"),
        Market=SimpleNamespace(HK="HK"),
        SecurityType=SimpleNamespace(STOCK="STOCK"),
    )
    fake_hk_cfg = SimpleNamespace(
        futu_opend_host="127.0.0.1",
        futu_opend_port=11111,
        fundamental_stage_timeout_seconds=3.0,
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=0,
    )
    hk_mgr = DataFetcherManager.__new__(DataFetcherManager)
    hk_mgr._fundamental_cache = {}
    hk_mgr._fundamental_cache_lock = threading.Lock()
    hk_mgr._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    hk_mgr._prune_fundamental_cache = lambda *args, **kwargs: None
    hk_mgr._run_with_retry = lambda task, timeout, name, **kw: (task(), None, 5)
    hk_mgr._yfinance_fundamental_adapter = Mock()
    hk_mgr._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "not_supported",
        "growth": {},
        "earnings": {},
        "belong_boards": [],
        "source_chain": [],
        "errors": [],
    }
    with (
        patch.dict(sys.modules, {"futu": fake_futu_mod}),
        patch("src.config.get_config", return_value=fake_hk_cfg),
    ):
        sdk_ctx = Mock()
        sdk_ctx.get_stock_basicinfo.return_value = (0, pd.DataFrame())
        sdk_ctx.get_company_profile.return_value = (0, pd.DataFrame())
        sdk_ctx.get_financials_statements.return_value = (0, {"report_list": []})
        sdk_ctx.get_corporate_actions_dividends.return_value = (0, pd.DataFrame())
        sdk_ctx.get_corporate_actions_stock_splits.return_value = (0, pd.DataFrame())
        sdk_ctx.get_capital_flow.side_effect = TimeoutError("OpenD get_capital_flow timed out")
        sdk_ctx.get_owner_plate.return_value = (0, pd.DataFrame())

        real_hk_futu = FutuFetcher()
        real_hk_futu._available = True
        real_hk_futu._ctx = sdk_ctx
        hk_mgr._futu_fundamental_fetcher = real_hk_futu

        hk_only_cf_ctx = hk_mgr._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=None,
        )

    assert hk_only_cf_ctx["status"] == "partial"
    assert hk_only_cf_ctx["capital_flow"]["status"] == "failed"
    hk_only_cf_ov = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=hk_only_cf_ctx,
                metadata={"query_id": "q-hk-only-cf", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(hk_only_cf_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
    )

    # 4. Real AkShare `status="failed"` when `stock_individual_fund_flow` returned empty DataFrame (0 errors)
    # and ONLY `stock_sector_fund_flow_rank` timed out -> must surface `资金流（缺失）` (NOT `获取失败`/`超时`)!
    ak_sector_only_failed_ctx = {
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
            "data": {"stock_flow": {}, "sector_rankings": {"top": [], "bottom": []}},
            "errors": ["stock_sector_fund_flow_rank:ReadTimeout"],
        },
    }
    ak_sector_only_ov = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=ak_sector_only_failed_ctx))
    )
    assert format_non_news_degraded_dimensions_line(ak_sector_only_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（缺失），以下结论仅基于已获取数据。"
    )


def test_or_cor_3f20e760_real_cn_capital_flow_outer_budget_timeout_distinguishes_stock_vs_sector_stage():
    import threading
    import time
    import pandas as pd

    fake_cfg = SimpleNamespace(
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_retry_max=1,
    )

    def _drain_akshare_cf_workers(mgr: DataFetcherManager) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with mgr._fundamental_timeout_lock:
                if not mgr._fundamental_timed_out_workers.get(("akshare", "capital_flow"), 0):
                    break
            time.sleep(0.005)
        assert not mgr._fundamental_timed_out_workers.get(("akshare", "capital_flow"), 0)

    def _overview_for_cf_block(cf_block):
        ctx = {
            "market": "cn",
            "status": "ok" if cf_block.get("status") == "ok" else "partial",
            "coverage": {
                "valuation": "ok",
                "growth": "ok",
                "earnings": "ok",
                "institution": "ok",
                "capital_flow": cf_block.get("status", "failed"),
                "dragon_tiger": "ok",
                "boards": "ok",
            },
            "capital_flow": cf_block,
        }
        return render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(_base_artifacts(fundamental_context=ctx))
        )

    # 1. Empty stock_individual_fund_flow (0 errors) + hanging stock_sector_fund_flow_rank -> 资金流（缺失）
    mgr1 = DataFetcherManager(fetchers=[])
    release_sector1 = threading.Event()

    def _fake_candidates_empty_stock_slow_sector(candidates):
        fn_name = candidates[0][0]
        if fn_name == "stock_individual_fund_flow":
            return pd.DataFrame(), "akshare", []
        release_sector1.wait(5.0)
        return pd.DataFrame(), "akshare", []

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch.object(
            mgr1._fundamental_adapter,
            "_call_df_candidates",
            side_effect=_fake_candidates_empty_stock_slow_sector,
        ),
    ):
        try:
            cf_block1 = mgr1.get_capital_flow_context("600519", budget_seconds=0.06)
            assert cf_block1["status"] == "partial"
            assert all(
                str(e).startswith("stock_sector_fund_flow_rank:")
                for e in cf_block1.get("errors", [])
            )
            assert format_non_news_degraded_dimensions_line(
                _overview_for_cf_block(cf_block1), report_language="zh"
            ) == "⚠️ 部分数据维度受限：资金流（缺失），以下结论仅基于已获取数据。"
        finally:
            release_sector1.set()
            _drain_akshare_cf_workers(mgr1)

    # 2. Valid stock_individual_fund_flow + hanging stock_sector_fund_flow_rank -> preserved stock flow ("")
    mgr2 = DataFetcherManager(fetchers=[])
    release_sector2 = threading.Event()

    def _fake_candidates_valid_stock_slow_sector(candidates):
        fn_name = candidates[0][0]
        if fn_name == "stock_individual_fund_flow":
            return (
                pd.DataFrame(
                    [{"日期": "2026-05-24", "主力净流入-净额": 1.8e8, "主力净流入-净占比": 5.2}]
                ),
                "akshare",
                [],
            )
        release_sector2.wait(5.0)
        return pd.DataFrame(), "akshare", []

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch.object(
            mgr2._fundamental_adapter,
            "_call_df_candidates",
            side_effect=_fake_candidates_valid_stock_slow_sector,
        ),
    ):
        try:
            cf_block2 = mgr2.get_capital_flow_context("600519", budget_seconds=0.06)
            assert cf_block2["status"] == "ok"
            assert cf_block2["data"]["stock_flow"]["main_net_inflow"] == 1.8e8
            assert format_non_news_degraded_dimensions_line(
                _overview_for_cf_block(cf_block2), report_language="zh"
            ) == ""
        finally:
            release_sector2.set()
            _drain_akshare_cf_workers(mgr2)

    # 3. Non-timeout stock_individual_fund_flow error + hanging stock_sector_fund_flow_rank -> 资金流（获取失败）
    mgr3 = DataFetcherManager(fetchers=[])
    release_sector3 = threading.Event()

    def _fake_candidates_err_stock_slow_sector(candidates):
        fn_name = candidates[0][0]
        if fn_name == "stock_individual_fund_flow":
            return None, "", ["stock_individual_fund_flow:ValueError:malformed payload"]
        release_sector3.wait(5.0)
        return pd.DataFrame(), "akshare", []

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch.object(
            mgr3._fundamental_adapter,
            "_call_df_candidates",
            side_effect=_fake_candidates_err_stock_slow_sector,
        ),
    ):
        try:
            cf_block3 = mgr3.get_capital_flow_context("600519", budget_seconds=0.06)
            assert cf_block3["status"] == "failed"
            assert format_non_news_degraded_dimensions_line(
                _overview_for_cf_block(cf_block3), report_language="zh"
            ) == "⚠️ 部分数据维度受限：资金流（获取失败），以下结论仅基于已获取数据。"
        finally:
            release_sector3.set()
            _drain_akshare_cf_workers(mgr3)

    # 4. Hanging stock_individual_fund_flow itself -> 资金流（超时）
    mgr4 = DataFetcherManager(fetchers=[])
    release_stock4 = threading.Event()

    def _fake_candidates_slow_stock(candidates):
        release_stock4.wait(5.0)
        return pd.DataFrame(), "akshare", []

    with (
        patch("src.config.get_config", return_value=fake_cfg),
        patch.object(
            mgr4._fundamental_adapter,
            "_call_df_candidates",
            side_effect=_fake_candidates_slow_stock,
        ),
    ):
        try:
            cf_block4 = mgr4.get_capital_flow_context("600519", budget_seconds=0.06)
            assert cf_block4["status"] == "failed"
            assert format_non_news_degraded_dimensions_line(
                _overview_for_cf_block(cf_block4), report_language="zh"
            ) == "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
        finally:
            release_stock4.set()
            _drain_akshare_cf_workers(mgr4)


def test_or_cor_e47c06fc_hk_yfinance_failure_preserves_proven_futu_cf_timeout_without_mislabeling_fundamentals():
    import sys
    from unittest.mock import Mock
    import pandas as pd
    from data_provider.futu_fetcher import FutuFetcher

    fake_futu_mod = SimpleNamespace(RET_OK=0, PeriodType=SimpleNamespace(DAY="DAY"))
    fake_hk_cfg = SimpleNamespace(
        futu_opend_host="127.0.0.1",
        futu_opend_port=11111,
        fundamental_stage_timeout_seconds=3.0,
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=1,
    )
    mgr = DataFetcherManager(fetchers=[])
    mgr._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr._yfinance_fundamental_adapter = Mock()
    mgr._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "not_supported",
        "growth": {},
        "earnings": {},
        "belong_boards": [],
        "source_chain": [],
        "errors": ["info:ConnectionError:upstream reset"],
    }

    with (
        patch.dict(sys.modules, {"futu": fake_futu_mod}),
        patch("src.config.get_config", return_value=fake_hk_cfg),
    ):
        sdk_ctx = Mock()
        sdk_ctx.get_stock_basicinfo.return_value = (0, pd.DataFrame())
        sdk_ctx.get_company_profile.return_value = (0, pd.DataFrame())
        sdk_ctx.get_financials_statements.return_value = (0, {"report_list": []})
        sdk_ctx.get_corporate_actions_dividends.return_value = (0, pd.DataFrame())
        sdk_ctx.get_corporate_actions_stock_splits.return_value = (0, pd.DataFrame())
        sdk_ctx.get_capital_flow.side_effect = TimeoutError("OpenD get_capital_flow timed out")
        sdk_ctx.get_owner_plate.return_value = (0, pd.DataFrame())

        real_futu = FutuFetcher()
        real_futu._available = True
        real_futu._ctx = sdk_ctx
        mgr._futu_fundamental_fetcher = real_futu

        hk_ctx = mgr._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=None,
        )

    assert hk_ctx["status"] == "failed"
    assert hk_ctx["capital_flow"]["status"] == "failed"
    hk_ov = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                realtime_quote=None,
                chip_data=None,
                fundamental_context=hk_ctx,
                metadata={
                    "query_id": "q-hk-yf-fail-futu-cf-timeout",
                    "chip_not_supported": True,
                    "quote_disabled": True,
                },
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(hk_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（获取失败）、资金流（超时），以下结论仅基于已获取数据。"
    )

    # Synthetic blanket failed context must still suppress duplicate unverified capital_flow block
    blanket_failed = mgr.build_failed_fundamental_context("600519", "fundamental stage timeout")
    blanket_ov = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=blanket_failed))
    )
    assert format_non_news_degraded_dimensions_line(blanket_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )


def test_or_cor_7fc38dfb_hk_partial_futu_with_yfinance_supplement_timeout_surfaces_fundamentals_timed_out():
    import sys
    import threading
    from unittest.mock import Mock
    import pandas as pd
    from data_provider.futu_fetcher import FutuFetcher
    from data_provider.futu_fundamental_adapter import FutuFundamentalAdapter
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote

    fake_futu_mod = SimpleNamespace(RET_OK=0, PeriodType=SimpleNamespace(DAY="DAY"))
    hk_quote = UnifiedRealtimeQuote(
        code="HK00700",
        name="腾讯控股",
        price=380.0,
        source=RealtimeSource.TENCENT,
        pe_ratio=19.5,
        pb_ratio=3.6,
        total_mv=3.6e12,
        circ_mv=3.6e12,
    )
    fake_hk_cfg = SimpleNamespace(
        futu_opend_host="127.0.0.1",
        futu_opend_port=11111,
        fundamental_stage_timeout_seconds=0.12,
        fundamental_fetch_timeout_seconds=0.12,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=1,
    )

    # 1. Outer _run_with_retry timeout on yfinance supplement while Futu returned capital_flow + empty statements
    mgr1 = DataFetcherManager(fetchers=[])
    mgr1._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    release_yf = threading.Event()
    yf_workers = []
    try:
        def _slow_yf_bundle(_code):
            yf_workers.append(threading.current_thread())
            release_yf.wait(5.0)
            return {"status": "not_supported", "growth": {}, "earnings": {}, "errors": []}

        mgr1._yfinance_fundamental_adapter = Mock()
        mgr1._yfinance_fundamental_adapter.get_fundamental_bundle.side_effect = _slow_yf_bundle

        with (
            patch.dict(sys.modules, {"futu": fake_futu_mod}),
            patch("src.config.get_config", return_value=fake_hk_cfg),
        ):
            sdk_ctx1 = Mock()
            sdk_ctx1.get_stock_basicinfo.return_value = (0, pd.DataFrame())
            sdk_ctx1.get_company_profile.return_value = (0, pd.DataFrame())
            sdk_ctx1.get_financials_statements.return_value = (0, {"report_list": []})
            sdk_ctx1.get_corporate_actions_dividends.return_value = (0, pd.DataFrame())
            sdk_ctx1.get_corporate_actions_stock_splits.return_value = (0, pd.DataFrame())
            sdk_ctx1.get_capital_flow.return_value = (
                0,
                pd.DataFrame([{"capital_flow_item_time": "2026-05-24", "main_in_flow": 50.0, "in_flow": 80.0}]),
            )
            sdk_ctx1.get_owner_plate.return_value = (0, pd.DataFrame())

            real_futu1 = FutuFetcher()
            real_futu1._available = True
            real_futu1._ctx = sdk_ctx1
            mgr1._futu_fundamental_fetcher = real_futu1

            ctx1 = mgr1._build_offshore_fundamental_context(
                "HK00700",
                market="hk",
                realtime_quote=hk_quote,
            )

        assert ctx1["capital_flow"]["status"] == "ok"
        assert ctx1["growth"]["status"] == "failed"
        assert ctx1["earnings"]["status"] == "failed"
        ov1 = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(
                    code="HK00700",
                    stock_name="腾讯控股",
                    market="hk",
                    chip_data=None,
                    fundamental_context=ctx1,
                    metadata={"query_id": "q-hk-supplement-outer-to", "chip_not_supported": True},
                )
            )
        )
        assert format_non_news_degraded_dimensions_line(ov1, report_language="zh") == (
            "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
        )
    finally:
        release_yf.set()
        for worker in yf_workers:
            worker.join(timeout=2.0)

    # 2. Partial Futu growth (revenue_yoy present, net_profit_yoy missing) + internal yfinance ReadTimeout
    mgr2 = DataFetcherManager(fetchers=[])
    mgr2._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr2._yfinance_fundamental_adapter = Mock()
    mgr2._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "not_supported",
        "growth": {},
        "earnings": {},
        "belong_boards": [],
        "source_chain": [],
        "errors": ["info:ReadTimeout", "income_stmt:ReadTimeout"],
    }
    with (
        patch.dict(sys.modules, {"futu": fake_futu_mod}),
        patch("src.config.get_config", return_value=fake_hk_cfg),
        patch.object(
            FutuFundamentalAdapter,
            "get_fundamental_bundle",
            return_value={
                "status": "partial",
                "growth": {"revenue_yoy": 10.0, "net_profit_yoy": None, "gross_margin": None},
                "earnings": {"financial_report": {"revenue": 1.0e11}, "dividend": {}},
                "institution": {},
                "capital_flow": {"latest": {"main_in_flow": 50.0}},
                "belong_boards": [],
                "source_chain": [{"provider": "futu.financials", "result": "ok", "duration_ms": 2}],
                "errors": [],
            },
        ),
        patch.object(FutuFetcher, "has_configured_endpoint", return_value=True),
    ):
        mgr2._futu_fundamental_fetcher = Mock()
        ctx2 = mgr2._build_offshore_fundamental_context(
            "HK00700",
            market="hk",
            realtime_quote=hk_quote,
        )

    assert ctx2["growth"]["status"] == "partial"
    assert ctx2["earnings"]["status"] == "partial"
    ov2 = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx2,
                metadata={"query_id": "q-hk-supplement-inner-to", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov2, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )


def test_or_cor_93df3d69_agent_partial_to_partial_capital_flow_recovery_preserves_prefetched_fundamentals_and_shared_classifier():
    import json
    from unittest.mock import Mock
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
    from src.agent.executor import AgentResult
    from src.agent.llm_adapter import ToolCall
    from src.agent.runner import _execute_tools
    from src.agent.runtime_facts import AgentRuntimeFacts
    from src.agent.tools import data_tools
    from src.agent.tools.registry import ToolRegistry
    from src.config import Config
    from src.core.pipeline import StockAnalysisPipeline
    from src.enums import ReportType
    from src.search_service import SearchResponse
    from src.services.stock_list_parser import IndexRegistry, classify_cn_index_or_etf_target
    from src.stock_analyzer import TrendAnalysisResult

    # Shared structural classifier contract across CN ETF / CN Index / offshore codes
    assert classify_cn_index_or_etf_target("510300", "cn") == (False, True)
    assert classify_cn_index_or_etf_target("SH510300", None) == (False, True)
    assert classify_cn_index_or_etf_target("SH.510300", None) == (False, True)
    assert classify_cn_index_or_etf_target("510300.SS", None) == (False, True)
    assert classify_cn_index_or_etf_target("510300.TW", None) == (False, False)
    assert classify_cn_index_or_etf_target("sh000001", "cn") == (True, False)
    assert classify_cn_index_or_etf_target("000300.SH", None) == (True, False)
    assert classify_cn_index_or_etf_target("000300.SS", None) == (True, False)
    assert classify_cn_index_or_etf_target("399001.SZ", None) == (True, False)
    # Contract #3: unregistered sh000999 degrades to stock when registry is loaded
    assert classify_cn_index_or_etf_target("sh000999", "cn") == (False, False)
    # Degraded empty registry falls back safely for sh000001 / 399001.SZ
    assert classify_cn_index_or_etf_target("sh000001", "cn", registry=IndexRegistry(())) == (True, False)
    assert classify_cn_index_or_etf_target("399001.SZ", "cn", registry=IndexRegistry(())) == (True, False)
    assert classify_cn_index_or_etf_target("HK00700", "hk") == (False, False)
    assert classify_cn_index_or_etf_target("AAPL", "us") == (False, False)

    quote = UnifiedRealtimeQuote(
        code="600519",
        name="贵州茅台",
        price=1880.0,
        source=RealtimeSource.EFINANCE,
        pe_ratio=28.5,
        pb_ratio=8.2,
    )
    prefetched_fund = {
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
        "valuation": {"status": "ok", "data": {"pe_ratio": 28.5, "pb_ratio": 8.2}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 15.2, "net_profit_yoy": 16.8}, "errors": []},
        "earnings": {"status": "ok", "data": {"financial_report": {"net_profit_parent": 7.4e10}}, "errors": []},
        "institution": {"status": "ok", "data": {"top10_holders": [{"name": "贵州茅台集团"}]}, "errors": []},
        "capital_flow": {
            "status": "failed",
            "data": {},
            "errors": ["stock_individual_fund_flow:ReadTimeout"],
        },
        "dragon_tiger": {"status": "ok", "data": {}, "errors": []},
        "boards": {"status": "ok", "data": {"boards": [{"name": "白酒"}]}, "errors": []},
        "errors": ["stock_individual_fund_flow:ReadTimeout"],
    }
    agent_partial_cf_recovered_fund = {
        "market": "cn",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "failed",
            "earnings": "failed",
            "institution": "failed",
            "capital_flow": "ok",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "valuation": {"status": "ok", "data": {"pe_ratio": 28.5, "pb_ratio": 8.2}, "errors": []},
        "growth": {"status": "failed", "data": {}, "errors": ["fundamental_bundle timeout (>1.0s)"]},
        "earnings": {"status": "failed", "data": {}, "errors": ["fundamental_bundle timeout (>1.0s)"]},
        "institution": {"status": "failed", "data": {}, "errors": ["fundamental_bundle timeout (>1.0s)"]},
        "capital_flow": {
            "status": "ok",
            "data": {"stock_flow": {"main_net_inflow": 1.8e8}, "sector_rankings": {"top": [], "bottom": []}},
            "errors": [],
        },
        "dragon_tiger": {"status": "ok", "data": {}, "errors": []},
        "boards": {"status": "ok", "data": {"boards": [{"name": "白酒"}]}, "errors": []},
        "errors": ["fundamental_bundle timeout (>1.0s)"],
    }

    def _run_agent_recovering_cf_with_bundle_timeout(*args, **kwargs):
        registry = ToolRegistry()
        registry.register(data_tools.get_stock_info_tool)
        trace = []
        fake_mgr = Mock()
        fake_mgr.get_fundamental_context.return_value = agent_partial_cf_recovered_fund
        fake_mgr.get_belong_boards.return_value = [{"name": "白酒"}]
        with patch.object(data_tools, "_get_fetcher_manager", return_value=fake_mgr):
            _execute_tools(
                [ToolCall(id="tc-recover-cf", name="get_stock_info", arguments={"stock_code": "600519"})],
                registry,
                1,
                None,
                trace,
            )
        return AgentResult(
            success=True,
            content="{}",
            tool_calls_log=trace,
            runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 82,
                "trend_prediction": "看多",
                "operation_advice": "买入",
                "decision_type": "buy",
                "confidence_level": "高",
                "analysis_summary": "资金流恢复且保留预取基本面。",
            },
        )

    with (
        patch("src.core.pipeline.get_db") as mock_db,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as mock_search,
        patch("src.agent.factory.build_agent_executor") as mock_exec,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        mock_db.return_value.get_analysis_context.return_value = {
            "today": {"close": 1880.0},
            "yesterday": {"close": 1860.0},
            "date": "2026-05-24",
        }
        mock_db.return_value.save_analysis_history.return_value = 99
        mock_search.return_value.is_available = True
        mock_search.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        mock_exec.return_value.run.side_effect = _run_agent_recovering_cf_with_bundle_timeout

        pipeline = StockAnalysisPipeline(
            config=Config(report_language="zh", enable_chip_distribution=False, enable_realtime_quote=True)
        )
        res = pipeline._analyze_with_agent(
            code="600519",
            stock_name="贵州茅台",
            report_type=ReportType.SIMPLE,
            query_id="q-or-cor-93df3d69",
            realtime_quote=quote,
            chip_data=None,
            fundamental_context=prefetched_fund,
            trend_result=TrendAnalysisResult(code="600519", current_price=1880.0, ma5=1860.0),
        )

    # First-round P5 data_quality guardrail stays untouched ("hold"), while post-run display overview
    # monotonically merges recovered capital_flow without clobbering pre-fetched ok growth/earnings.
    assert res is not None and res.decision_type == "hold"
    assert non_news_degraded_dimensions_disclosure(res, "zh") == ""
    saved_kwargs = mock_db.return_value.save_analysis_history.call_args.kwargs
    raw_saved_snapshot = saved_kwargs["context_snapshot"]
    saved_snapshot = (
        raw_saved_snapshot
        if isinstance(raw_saved_snapshot, dict)
        else json.loads(raw_saved_snapshot)
    )
    saved_overview = saved_snapshot["analysis_context_pack_overview"]
    assert format_non_news_degraded_dimensions_line(saved_overview, report_language="zh") == ""


def test_codex_round3_surgical_edge_cases():
    import sys
    import threading
    import time
    from unittest.mock import Mock, PropertyMock
    import pandas as pd
    from data_provider.futu_fetcher import FutuFetcher
    from data_provider.futu_fundamental_adapter import FutuFundamentalAdapter
    from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
    from data_provider.yfinance_fundamental_adapter import YfinanceFundamentalAdapter
    from src.agent.data_evidence import CapturedDataArtifact
    from src.core.pipeline import StockAnalysisPipeline

    # 1. Multi-retry & post-timeout freeze isolation (fundamental_retry_max=2):
    # Attempt 1 completes empty stock_individual_fund_flow and crashes in stock_sector_fund_flow_rank;
    # Attempt 2 blocks & times out inside stock_individual_fund_flow -> MUST report 资金流（超时）, NOT 资金流（缺失）!
    retry_cfg = SimpleNamespace(
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_retry_max=2,
    )
    mgr_retry = DataFetcherManager(fetchers=[])
    release_attempt2 = threading.Event()
    call_seq = {"individual": 0}

    def _retry_candidates(candidates):
        fn_name = candidates[0][0]
        if fn_name == "stock_individual_fund_flow":
            call_seq["individual"] += 1
            if call_seq["individual"] == 1:
                return pd.DataFrame(), "akshare", []
            release_attempt2.wait(5.0)
            return (
                pd.DataFrame([{"日期": "2026-05-24", "主力净流入-净额": 9.9e8}]),
                "akshare",
                [],
            )
        raise RuntimeError("sector rank upstream failure")

    with (
        patch("src.config.get_config", return_value=retry_cfg),
        patch.object(mgr_retry._fundamental_adapter, "_call_df_candidates", side_effect=_retry_candidates),
    ):
        try:
            cf_retry_block = mgr_retry.get_capital_flow_context("600519", budget_seconds=0.06)
            assert cf_retry_block["status"] == "failed"
            retry_ov = render_analysis_context_pack_overview(
                AnalysisContextBuilder.build(
                    _base_artifacts(
                        fundamental_context={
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
                            "capital_flow": cf_retry_block,
                        }
                    )
                )
            )
            assert format_non_news_degraded_dimensions_line(retry_ov, report_language="zh") == (
                "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
            )
        finally:
            release_attempt2.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with mgr_retry._fundamental_timeout_lock:
                    if not mgr_retry._fundamental_timed_out_workers.get(("akshare", "capital_flow"), 0):
                        break
                time.sleep(0.005)

    # 1b. Conversely, if Attempt 1 retrieved valid stock_flow (1.23e8) before crashing in sector rank
    # and Attempt 2 timed out in individual flow, valid stock_flow from Attempt 1 IS preserved!
    mgr_retry_keep = DataFetcherManager(fetchers=[])
    release_keep2 = threading.Event()
    keep_seq = {"individual": 0}

    def _retry_keep_candidates(candidates):
        fn_name = candidates[0][0]
        if fn_name == "stock_individual_fund_flow":
            keep_seq["individual"] += 1
            if keep_seq["individual"] == 1:
                return (
                    pd.DataFrame([{"日期": "2026-05-24", "主力净流入-净额": 1.23e8}]),
                    "akshare",
                    [],
                )
            release_keep2.wait(5.0)
            return pd.DataFrame(), "akshare", []
        raise RuntimeError("sector rank upstream failure")

    with (
        patch("src.config.get_config", return_value=retry_cfg),
        patch.object(mgr_retry_keep._fundamental_adapter, "_call_df_candidates", side_effect=_retry_keep_candidates),
    ):
        try:
            cf_keep_block = mgr_retry_keep.get_capital_flow_context("600519", budget_seconds=0.06)
            assert cf_keep_block["status"] == "ok"
            assert cf_keep_block["data"]["stock_flow"]["main_net_inflow"] == 1.23e8
        finally:
            release_keep2.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with mgr_retry_keep._fundamental_timeout_lock:
                    if not mgr_retry_keep._fundamental_timed_out_workers.get(("akshare", "capital_flow"), 0):
                        break
                time.sleep(0.005)

    # 2a. Real YfinanceFundamentalAdapter: growth + dividend succeed while quarterly_income_stmt raises TimeoutError
    # (genuinely NO financial_report dict!) -> surfaces 基本面（超时） on both primary yfinance and HK Futu supplement!
    class _FakeTicker:
        def __init__(self, _sym):
            self.info = {
                "revenueGrowth": 0.15,
                "earningsGrowth": 0.20,
                "grossMargins": 0.42,
                "trailingAnnualDividendRate": 1.2,
                "currentPrice": 100.0,
            }
            self.dividends = pd.Series(
                [0.6, 0.6],
                index=pd.to_datetime(["2026-01-15", "2026-04-15"]),
            )

        @property
        def quarterly_income_stmt(self):
            raise TimeoutError("quarterly_income_stmt timed out")

        @property
        def quarterly_cashflow(self):
            return pd.DataFrame()

    fake_yf_mod = SimpleNamespace(Ticker=_FakeTicker)
    with patch.dict(sys.modules, {"yfinance": fake_yf_mod}):
        raw_yf_bundle = YfinanceFundamentalAdapter().get_fundamental_bundle("AAPL")
    assert "financial_report" not in raw_yf_bundle["earnings"]

    offshore_cfg = SimpleNamespace(
        futu_opend_host="127.0.0.1",
        futu_opend_port=11111,
        fundamental_stage_timeout_seconds=1.5,
        fundamental_fetch_timeout_seconds=1.5,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=1,
    )
    hk_quote = UnifiedRealtimeQuote(
        code="HK00700",
        name="腾讯控股",
        price=380.0,
        source=RealtimeSource.TENCENT,
        pe_ratio=19.5,
        pb_ratio=3.6,
        total_mv=3.6e12,
        circ_mv=3.6e12,
    )
    with (
        patch.dict(sys.modules, {"yfinance": fake_yf_mod}),
        patch("src.config.get_config", return_value=offshore_cfg),
        patch.object(
            FutuFundamentalAdapter,
            "get_fundamental_bundle",
            return_value={
                "status": "partial",
                "growth": {},
                "earnings": {},
                "institution": {},
                "capital_flow": {"latest": {"main_in_flow": 50.0}},
                "belong_boards": [],
                "source_chain": [{"provider": "futu.capital_flow", "result": "ok", "duration_ms": 2}],
                "errors": [],
            },
        ),
        patch.object(FutuFetcher, "has_configured_endpoint", return_value=True),
    ):
        mgr_yf = DataFetcherManager(fetchers=[])
        mgr_yf._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
        mgr_yf._yfinance_fundamental_adapter = YfinanceFundamentalAdapter()
        mgr_yf._futu_fundamental_fetcher = Mock()
        ctx_hk_stmt_to = mgr_yf._build_offshore_fundamental_context(
            "HK00700", market="hk", realtime_quote=hk_quote
        )
        ctx_us_stmt_to = mgr_yf._build_offshore_fundamental_context(
            "AAPL", market="us", realtime_quote=hk_quote
        )

    for code_val, mkt_val, ctx_val in (
        ("HK00700", "hk", ctx_hk_stmt_to),
        ("AAPL", "us", ctx_us_stmt_to),
    ):
        assert ctx_val["earnings"]["status"] == "partial"
        ov_stmt = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(
                    code=code_val,
                    stock_name="Test",
                    market=mkt_val,
                    chip_data=None,
                    fundamental_context=ctx_val,
                    metadata={"query_id": f"q-stmt-to-{mkt_val}", "chip_not_supported": True},
                )
            )
        )
        assert format_non_news_degraded_dimensions_line(ov_stmt, report_language="zh") == (
            "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
        )

    # 2b. Empty-message TimeoutError() raised directly inside _run_with_timeout preserves "TimeoutError"
    mgr_empty_to = DataFetcherManager(fetchers=[])
    res_to, err_to, _ = mgr_empty_to._run_with_timeout(lambda: (_ for _ in ()).throw(TimeoutError()), 0.5, "bundle")
    assert res_to is None and err_to == "TimeoutError"

    # 3a. Populated partial block with timeout error must NOT be clobbered by empty {} partial block
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    prev_populated_partial = {
        "market": "hk",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "partial",
            "earnings": "partial",
            "institution": "not_supported",
            "capital_flow": "ok",
            "dragon_tiger": "not_supported",
            "boards": "not_supported",
        },
        "valuation": {"status": "ok", "data": {"pe_ratio": 19.5}, "errors": []},
        "growth": {"status": "partial", "data": {"revenue_yoy": 12.0}, "errors": ["info:ReadTimeout"]},
        "earnings": {
            "status": "partial",
            "data": {"financial_report": {"revenue": 777.0}},
            "errors": ["income_stmt:ReadTimeout"],
        },
        "capital_flow": {"status": "ok", "data": {"latest": {"main_in_flow": 50.0}}, "errors": []},
        "errors": ["info:ReadTimeout", "income_stmt:ReadTimeout"],
    }
    next_empty_partial = {
        "market": "hk",
        "status": "partial",
        "coverage": {
            "valuation": "ok",
            "growth": "partial",
            "earnings": "partial",
            "institution": "not_supported",
            "capital_flow": "ok",
            "dragon_tiger": "not_supported",
            "boards": "not_supported",
        },
        "valuation": {"status": "ok", "data": {"pe_ratio": 19.5}, "errors": []},
        "growth": {"status": "partial", "data": {}, "errors": []},
        "earnings": {"status": "partial", "data": {}, "errors": []},
        "capital_flow": {"status": "ok", "data": {"latest": {"main_in_flow": 50.0}}, "errors": []},
        "errors": [],
    }
    merged_p, changed_p = pipeline._merge_agent_fundamental_context_overlay(
        prev_populated_partial,
        next_empty_partial,
        code="HK00700",
    )
    assert changed_p is False
    assert merged_p["growth"]["data"]["revenue_yoy"] == 12.0
    assert merged_p["earnings"]["data"]["financial_report"]["revenue"] == 777.0
    ov_pop = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=merged_p,
                metadata={"query_id": "q-pop-partial", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_pop, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )

    # 3b. Synthetic build_failed_fundamental_context -> sector-only ok capital_flow emits 资金流（缺失） (not 超时!)
    synthetic_prev = DataFetcherManager(fetchers=[]).build_failed_fundamental_context(
        "600519", "fundamental stage timeout"
    )
    sector_only_recovered = {
        "market": "cn",
        "status": "ok",
        "coverage": {
            "valuation": "ok",
            "growth": "ok",
            "earnings": "ok",
            "institution": "ok",
            "capital_flow": "ok",
            "dragon_tiger": "ok",
            "boards": "ok",
        },
        "valuation": {"status": "ok", "data": {"pe_ratio": 28.5}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 15.0}, "errors": []},
        "earnings": {"status": "ok", "data": {"financial_report": {"revenue": 1e11}}, "errors": []},
        "institution": {"status": "ok", "data": {"top10_holders": [{"name": "茅台"}]}, "errors": []},
        "capital_flow": {
            "status": "ok",
            "data": {"stock_flow": {}, "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}]}},
            "errors": [],
        },
        "dragon_tiger": {"status": "ok", "data": {}, "errors": []},
        "boards": {"status": "ok", "data": {"boards": [{"name": "白酒"}]}, "errors": []},
        "errors": [],
    }
    merged_syn, changed_syn = pipeline._merge_agent_fundamental_context_overlay(
        synthetic_prev,
        sector_only_recovered,
        code="600519",
    )
    assert changed_syn is True
    ov_syn = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(_base_artifacts(fundamental_context=merged_syn))
    )
    assert format_non_news_degraded_dimensions_line(ov_syn, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（缺失），以下结论仅基于已获取数据。"
    )

    # 4. Unregistered sh000999 (Contract #3 stock) must NOT be suppressed as an index on legacy snapshots
    legacy_sh000999_ov = {
        "subject": {"code": "sh000999", "stock_name": "测试标的", "market": "cn"},
        "blocks": [
            {"key": "quote", "status": "available"},
            {"key": "daily_bars", "status": "available"},
            {"key": "technical", "status": "available"},
            {"key": "fundamentals", "status": "missing", "missing_reasons": ["fundamental_context_missing"]},
            {"key": "chip", "status": "missing", "missing_reasons": ["chip_distribution_missing"]},
        ],
    }
    assert format_non_news_degraded_dimensions_line(legacy_sh000999_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（缺失）、筹码（缺失），以下结论仅基于已获取数据。"
    )

    # 5. Explicit P5 data_quality.overall_score invariance check (88 == 88 in pre-agent no-news context, 96 == 96 with news)
    p5_degraded_cf = AnalysisContextBuilder.build(
        _base_artifacts(
            fundamental_context={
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
                    "errors": ["stock_individual_fund_flow:ReadTimeout"],
                },
            },
            chip_data=None,
            news_context="",
            news_result_count=0,
            metadata={"query_id": "q-p5-88-a", "chip_disabled": True},
        )
    )
    p5_baseline_partial = AnalysisContextBuilder.build(
        _base_artifacts(
            fundamental_context={"market": "cn", "status": "partial"},
            chip_data=None,
            news_context="",
            news_result_count=0,
            metadata={"query_id": "q-p5-88-b", "chip_disabled": True},
        )
    )
    assert p5_degraded_cf.data_quality.overall_score == 88
    assert p5_degraded_cf.data_quality.overall_score == p5_baseline_partial.data_quality.overall_score

    # 6. TimeoutError subclass without "timeout" in name or message preserves "TimeoutError(...)" marker
    class DeadlineExceeded(TimeoutError):
        pass

    _, err_sub_msg, _ = mgr_empty_to._run_with_timeout(
        lambda: (_ for _ in ()).throw(DeadlineExceeded("budget exceeded")), 0.5, "bundle"
    )
    _, err_sub_empty, _ = mgr_empty_to._run_with_timeout(
        lambda: (_ for _ in ()).throw(DeadlineExceeded()), 0.5, "bundle"
    )
    assert err_sub_msg == "TimeoutError(DeadlineExceeded): budget exceeded"
    assert err_sub_empty == "TimeoutError(DeadlineExceeded)"

    # 7. on_timeout freezes attempt sink atomically inside _run_with_timeout BEFORE returning to caller
    freeze_state = {"frozen_at_timeout": False}
    freeze_release = threading.Event()
    freeze_workers = []

    def _on_to():
        freeze_state["frozen_at_timeout"] = True

    def _slow_freeze_task():
        freeze_workers.append(threading.current_thread())
        freeze_release.wait(5.0)
        return "done"

    try:
        res_fr, err_fr, _ = mgr_empty_to._run_with_timeout(
            _slow_freeze_task, 0.03, "freeze_probe", on_timeout=_on_to
        )
        assert res_fr is None and "timeout" in str(err_fr)
        assert freeze_state["frozen_at_timeout"] is True
    finally:
        freeze_release.set()
        for w in freeze_workers:
            w.join(timeout=2.0)

    # 8. Futu confirmed capital_flow TimeoutError() preserved when owner_plate hangs & yfinance fills financials
    fake_futu_mod = SimpleNamespace(RET_OK=0, PeriodType=SimpleNamespace(DAY="DAY"))
    release_plate = threading.Event()
    plate_workers = []
    fast_hk_cfg = SimpleNamespace(
        futu_opend_host="127.0.0.1",
        futu_opend_port=11111,
        fundamental_stage_timeout_seconds=0.5,
        fundamental_fetch_timeout_seconds=0.06,
        fundamental_cache_ttl_seconds=0,
        fundamental_cache_max_entries=16,
        fundamental_retry_max=1,
    )

    def _hang_owner_plate(_codes):
        plate_workers.append(threading.current_thread())
        release_plate.wait(5.0)
        return (0, pd.DataFrame())

    mgr_plate_hang = DataFetcherManager(fetchers=[])
    mgr_plate_hang._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr_plate_hang._yfinance_fundamental_adapter = Mock()
    mgr_plate_hang._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "partial",
        "growth": {"revenue_yoy": 12.0, "net_profit_yoy": 15.0, "gross_margin": 45.0},
        "earnings": {
            "financial_report": {"revenue": 1e11, "net_profit_parent": 3e10, "operating_cash_flow": 4e10},
            "dividend": {"ttm_cash_dividend_per_share": 1.0, "ttm_dividend_yield_pct": 2.0},
        },
        "belong_boards": [],
        "source_chain": [{"provider": "yfinance.info", "result": "ok", "duration_ms": 2}],
        "errors": [],
    }
    try:
        with (
            patch.dict(sys.modules, {"futu": fake_futu_mod}),
            patch("src.config.get_config", return_value=fast_hk_cfg),
            patch.object(FutuFetcher, "has_configured_endpoint", return_value=True),
        ):
            sdk_hang = Mock()
            sdk_hang.get_stock_basicinfo.return_value = (0, pd.DataFrame())
            sdk_hang.get_company_profile.return_value = (0, pd.DataFrame())
            sdk_hang.get_financials_statements.return_value = (0, {"report_list": []})
            sdk_hang.get_corporate_actions_dividends.return_value = (0, pd.DataFrame())
            sdk_hang.get_corporate_actions_stock_splits.return_value = (0, pd.DataFrame())
            sdk_hang.get_capital_flow.side_effect = DeadlineExceeded()
            sdk_hang.get_owner_plate.side_effect = _hang_owner_plate

            futu_hang = FutuFetcher()
            futu_hang._available = True
            futu_hang._ctx = sdk_hang
            mgr_plate_hang._futu_fundamental_fetcher = futu_hang

            ctx_plate_hang = mgr_plate_hang._build_offshore_fundamental_context(
                "HK00700", market="hk", realtime_quote=hk_quote
            )

        assert ctx_plate_hang["capital_flow"]["status"] == "failed"
        ov_plate_hang = render_analysis_context_pack_overview(
            AnalysisContextBuilder.build(
                _base_artifacts(
                    code="HK00700",
                    stock_name="腾讯控股",
                    market="hk",
                    chip_data=None,
                    fundamental_context=ctx_plate_hang,
                    metadata={"query_id": "q-plate-hang", "chip_not_supported": True},
                )
            )
        )
        assert format_non_news_degraded_dimensions_line(ov_plate_hang, report_language="zh") == (
            "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
        )
    finally:
        release_plate.set()
        for w in plate_workers:
            w.join(timeout=2.0)

    # 9a. HK false-positive prevention: Futu has full growth + financial_report + capital_flow, non-dividend stock,
    # yfinance dividends empty cleanly, ONLY quarterly_income_stmt times out -> "" (no false 基本面（超时）)
    mgr_hk_fp = DataFetcherManager(fetchers=[])
    mgr_hk_fp._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr_hk_fp._yfinance_fundamental_adapter = Mock()
    mgr_hk_fp._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "not_supported",
        "growth": {},
        "earnings": {},
        "belong_boards": [],
        "source_chain": [],
        "errors": ["quarterly_income_stmt:TimeoutError"],
    }
    with (
        patch("src.config.get_config", return_value=offshore_cfg),
        patch.object(FutuFetcher, "has_configured_endpoint", return_value=True),
        patch.object(
            FutuFundamentalAdapter,
            "get_fundamental_bundle",
            return_value={
                "status": "partial",
                "growth": {"revenue_yoy": 10.0, "net_profit_yoy": 12.0, "gross_margin": 40.0},
                "earnings": {
                    "financial_report": {
                        "revenue": 1e11,
                        "net_profit_parent": 3e10,
                        "basic_eps": 3.2,
                        "gross_profit": 4e10,
                    },
                    "dividend": {},
                },
                "institution": {},
                "capital_flow": {"latest": {"main_in_flow": 50.0}},
                "belong_boards": [],
                "source_chain": [{"provider": "futu.financials", "result": "ok", "duration_ms": 2}],
                "errors": [],
            },
        ),
    ):
        mgr_hk_fp._futu_fundamental_fetcher = Mock()
        ctx_hk_fp = mgr_hk_fp._build_offshore_fundamental_context(
            "HK00700", market="hk", realtime_quote=hk_quote
        )
    ov_hk_fp = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_hk_fp,
                metadata={"query_id": "q-hk-no-fp", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_hk_fp, report_language="zh") == ""

    # 9b. US false-negative prevention: revenue/net_profit_parent/growth/dividend succeed, quarterly_cashflow
    # raises TimeoutError() with no info.operatingCashflow -> surfaces 基本面（超时）
    class _CashflowTimeoutTicker:
        def __init__(self, _sym):
            self.info = {
                "revenueGrowth": 0.15,
                "earningsGrowth": 0.20,
                "grossMargins": 0.42,
                "totalRevenue": 1.0e11,
                "profitMargins": 0.25,
                "trailingAnnualDividendRate": 1.0,
                "currentPrice": 100.0,
            }
            self.dividends = pd.Series([0.5, 0.5], index=pd.to_datetime(["2026-01-15", "2026-04-15"]))

        @property
        def quarterly_income_stmt(self):
            return pd.DataFrame()

        @property
        def quarterly_cashflow(self):
            raise TimeoutError()

    with (
        patch.dict(sys.modules, {"yfinance": SimpleNamespace(Ticker=_CashflowTimeoutTicker)}),
        patch("src.config.get_config", return_value=offshore_cfg),
    ):
        mgr_us_cf_to = DataFetcherManager(fetchers=[])
        mgr_us_cf_to._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
        mgr_us_cf_to._yfinance_fundamental_adapter = YfinanceFundamentalAdapter()
        ctx_us_cf_to = mgr_us_cf_to._build_offshore_fundamental_context(
            "AAPL", market="us", realtime_quote=hk_quote
        )
    assert ctx_us_cf_to["earnings"]["status"] == "partial"
    ov_us_cf_to = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="AAPL",
                stock_name="Apple",
                market="us",
                chip_data=None,
                fundamental_context=ctx_us_cf_to,
                metadata={"query_id": "q-us-cashflow-to", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_us_cf_to, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )

    # 10. Metadata-only addition (currency="USD") on partial block must NOT clear income_stmt:TimeoutError
    prev_div_only = {
        "market": "us",
        "status": "partial",
        "coverage": {"valuation": "ok", "growth": "ok", "earnings": "partial"},
        "valuation": {"status": "ok", "data": {"pe_ratio": 25.0}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 10.0}, "errors": []},
        "earnings": {
            "status": "partial",
            "data": {"dividend": {"ttm_cash_dividend_per_share": 1.0, "ttm_dividend_yield_pct": 1.0}},
            "errors": ["income_stmt:TimeoutError"],
        },
        "errors": ["income_stmt:TimeoutError"],
    }
    next_metadata_only = {
        "market": "us",
        "status": "partial",
        "coverage": {"valuation": "ok", "growth": "ok", "earnings": "partial"},
        "valuation": {"status": "ok", "data": {"pe_ratio": 25.0}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 10.0}, "errors": []},
        "earnings": {
            "status": "partial",
            "data": {
                "financial_report": {"currency": "USD"},
                "dividend": {"ttm_cash_dividend_per_share": 1.0, "ttm_dividend_yield_pct": 1.0},
            },
            "errors": [],
        },
        "errors": [],
    }
    merged_meta, changed_meta = pipeline._merge_agent_fundamental_context_overlay(
        prev_div_only, next_metadata_only, code="AAPL"
    )
    assert changed_meta is False
    assert "income_stmt:TimeoutError" in merged_meta["earnings"]["errors"]

    # 11a. Standalone capital_flow_block tool path replaces synthetic build_failed_fundamental_context
    pipeline.query_source = "unit_test"
    pipeline.config = SimpleNamespace(enable_realtime_quote=True, enable_chip_distribution=False)
    base_syn_ov = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                fundamental_context=synthetic_prev,
                chip_data=None,
                metadata={"query_id": "q-syn-cf-tool", "chip_disabled": True},
            )
        )
    )
    post_syn_cf_ov = pipeline._build_post_agent_overview_overlay(
        base_overview=base_syn_ov,
        captured_artifacts=[
            CapturedDataArtifact(
                kind="capital_flow_block",
                stock_code="600519",
                query_code="600519",
                asset_type="stock",
                payload={
                    "status": "ok",
                    "data": {"stock_flow": {}, "sector_rankings": {"top": [{"name": "白酒", "net_inflow": 1e8}]}},
                    "errors": [],
                },
            )
        ],
        code="600519",
        stock_name="贵州茅台",
        market="cn",
        phase=None,
        initial_context={
            "realtime_quote": {"price": 1880.0},
            "trend_result": {"trend_status": "多头", "ma5": 1850.0},
            "fundamental_context": synthetic_prev,
        },
        analysis_context={"today": {"close": 1880.0}, "yesterday": {"close": 1860.0}},
        fundamental_context=synthetic_prev,
        portfolio_context=None,
        analysis_target=None,
        report_language="zh",
        query_id="q-syn-cf-tool",
    )
    assert format_non_news_degraded_dimensions_line(post_syn_cf_ov, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时）、资金流（缺失），以下结论仅基于已获取数据。"
    )

    # 11b. Prefetch HK Futu cooldown (not_supported) upgraded to real capital_flow TimeoutError during Agent run
    hk_prev_not_sup = {
        "market": "hk",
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
        "valuation": {"status": "ok", "data": {"pe_ratio": 19.5}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 12.0}, "errors": []},
        "earnings": {"status": "ok", "data": {"financial_report": {"revenue": 1e11}}, "errors": []},
        "capital_flow": {"status": "not_supported", "data": {}, "errors": ["not supported"]},
        "errors": [],
    }
    hk_next_cf_timeout = {
        **hk_prev_not_sup,
        "status": "partial",
        "coverage": {**hk_prev_not_sup["coverage"], "capital_flow": "failed"},
        "capital_flow": {
            "status": "failed",
            "data": {},
            "source_chain": [{"provider": "futu.capital_flow", "result": "failed", "duration_ms": 10}],
            "errors": ["capital_flow:TimeoutError:OpenD request timed out"],
        },
    }
    merged_hk_cf, changed_hk_cf = pipeline._merge_agent_fundamental_context_overlay(
        hk_prev_not_sup, hk_next_cf_timeout, code="HK00700"
    )
    assert changed_hk_cf is True
    ov_hk_cf_up = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=merged_hk_cf,
                metadata={"query_id": "q-hk-ns-to-fail", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_hk_cf_up, report_language="zh") == (
        "⚠️ 部分数据维度受限：资金流（超时），以下结论仅基于已获取数据。"
    )

    # 12. Third-party non-TimeoutError timeout exceptions (requests.exceptions.ReadTimeout / ConnectTimeout)
    import requests

    _, err_req_read, _ = mgr_empty_to._run_with_timeout(
        lambda: (_ for _ in ()).throw(requests.exceptions.ReadTimeout("budget exceeded")),
        0.5,
        "bundle",
    )
    _, err_req_conn, _ = mgr_empty_to._run_with_timeout(
        lambda: (_ for _ in ()).throw(requests.exceptions.ConnectTimeout()),
        0.5,
        "bundle",
    )
    assert err_req_read == "ReadTimeout: budget exceeded"
    assert err_req_conn == "ConnectTimeout"

    # 13. Single-lock stage_sink created on calling thread BEFORE worker start & closed under _fundamental_timeout_lock
    precreated_sinks = []
    slow_sink_rel = threading.Event()
    slow_sink_workers = []

    def _sink_task(s):
        assert s["lock"] is mgr_empty_to._fundamental_timeout_lock
        slow_sink_workers.append(threading.current_thread())
        slow_sink_rel.wait(5.0)
        return {}

    try:
        with patch("src.config.get_config", return_value=SimpleNamespace(fundamental_retry_max=1)):
            mgr_empty_to._run_with_retry(_sink_task, 0.03, "single_lock_probe", stage_sinks=precreated_sinks)
        assert len(precreated_sinks) == 1 and precreated_sinks[0]["closed"] is True
    finally:
        slow_sink_rel.set()
        for w in slow_sink_workers:
            w.join(timeout=2.0)

    # 14. Recovered quarterly_cashflow:TimeoutError via info.operatingCashflow must NOT bleed into partial growth
    class _RecoveredCashflowNoGrowthTicker:
        def __init__(self, _sym):
            self.info = {
                "totalRevenue": 100.0,
                "profitMargins": 0.1,
                "operatingCashflow": 10.0,
                "trailingAnnualDividendRate": 1.0,
                "currentPrice": 50.0,
            }
            self.dividends = pd.Series([0.5, 0.5], index=pd.to_datetime(["2026-01-15", "2026-04-15"]))

        @property
        def quarterly_income_stmt(self):
            return pd.DataFrame()

        @property
        def quarterly_cashflow(self):
            raise TimeoutError()

    with (
        patch.dict(sys.modules, {"yfinance": SimpleNamespace(Ticker=_RecoveredCashflowNoGrowthTicker)}),
        patch("src.config.get_config", return_value=offshore_cfg),
    ):
        mgr_rec_cf = DataFetcherManager(fetchers=[])
        mgr_rec_cf._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
        mgr_rec_cf._yfinance_fundamental_adapter = YfinanceFundamentalAdapter()
        ctx_rec_cf = mgr_rec_cf._build_offshore_fundamental_context(
            "AAPL", market="us", realtime_quote=hk_quote
        )
    assert ctx_rec_cf["earnings"]["status"] == "ok"
    assert ctx_rec_cf["growth"]["status"] == "partial"
    assert ctx_rec_cf["growth"]["errors"] == []
    ov_rec_cf = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="AAPL",
                stock_name="Apple",
                market="us",
                chip_data=None,
                fundamental_context=ctx_rec_cf,
                metadata={"query_id": "q-no-cf-bleed", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_rec_cf, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（部分缺失），以下结论仅基于已获取数据。"
    )

    # 15. HK supplement contract: Futu financial_report.cash_flow & non-yfinance basic_eps must NOT false-trigger timeout,
    # and Futu valid capital_flow preserved across owner_plate hang keeps futu.capital_flow in source_chain
    mgr_hk_contract = DataFetcherManager(fetchers=[])
    mgr_hk_contract._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr_hk_contract._yfinance_fundamental_adapter = Mock()
    mgr_hk_contract._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "not_supported",
        "growth": {},
        "earnings": {},
        "belong_boards": [],
        "source_chain": [],
        "errors": ["quarterly_income_stmt:TimeoutError", "quarterly_cashflow:TimeoutError"],
    }
    with (
        patch("src.config.get_config", return_value=offshore_cfg),
        patch.object(FutuFetcher, "has_configured_endpoint", return_value=True),
        patch.object(
            FutuFundamentalAdapter,
            "get_fundamental_bundle",
            return_value={
                "status": "partial",
                "growth": {"revenue_yoy": 10.0, "net_profit_yoy": 12.0, "gross_margin": 40.0},
                "earnings": {
                    "financial_report": {
                        "revenue": 1e11,
                        "net_profit_parent": 3e10,
                        "basic_eps": None,
                        "gross_profit": 4e10,
                        "cash_flow": {"经营活动产生的现金流量净额": 45.0},
                    },
                    "dividend": {},
                },
                "institution": {},
                "capital_flow": {"latest": {"main_in_flow": 50.0}},
                "belong_boards": [],
                "source_chain": [{"provider": "futu.financials", "result": "ok", "duration_ms": 2}],
                "errors": [],
            },
        ),
    ):
        mgr_hk_contract._futu_fundamental_fetcher = Mock()
        ctx_hk_contract = mgr_hk_contract._build_offshore_fundamental_context(
            "HK00700", market="hk", realtime_quote=hk_quote
        )
    ov_hk_contract = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_hk_contract,
                metadata={"query_id": "q-hk-cash-flow-eps", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_hk_contract, report_language="zh") == ""

    # 16. Metadata-only currency="USD" with dividend (earnings="ok" from manager) must NOT wipe prefetch partial timeout
    next_ok_metadata_only = {
        "market": "us",
        "status": "ok",
        "coverage": {"valuation": "ok", "growth": "ok", "earnings": "ok"},
        "valuation": {"status": "ok", "data": {"pe_ratio": 25.0}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 10.0}, "errors": []},
        "earnings": {
            "status": "ok",
            "data": {
                "financial_report": {"currency": "USD", "revenue": None, "net_profit_parent": None},
                "dividend": {"ttm_cash_dividend_per_share": 1.0, "ttm_dividend_yield_pct": 1.0},
            },
            "errors": [],
        },
        "errors": [],
    }
    merged_ok_meta, changed_ok_meta = pipeline._merge_agent_fundamental_context_overlay(
        prev_div_only, next_ok_metadata_only, code="AAPL"
    )
    assert changed_ok_meta is False
    assert "income_stmt:TimeoutError" in merged_ok_meta["earnings"]["errors"]

    # 17. Arrival-order independence between capital_flow_block and fundamental_context over synthetic failed context
    art_cf_valid = CapturedDataArtifact(
        kind="capital_flow_block",
        stock_code="600519",
        query_code="600519",
        asset_type="stock",
        payload={
            "status": "ok",
            "data": {"stock_flow": {"main_net_inflow": 2.0e8}, "sector_rankings": {}},
            "errors": [],
        },
    )
    art_fund_val_ns = CapturedDataArtifact(
        kind="fundamental_context",
        stock_code="600519",
        query_code="600519",
        asset_type="stock",
        payload={
            "market": "cn",
            "status": "partial",
            "coverage": {
                "valuation": "not_supported",
                "growth": "ok",
                "earnings": "ok",
                "institution": "ok",
                "capital_flow": "failed",
                "dragon_tiger": "ok",
                "boards": "ok",
            },
            "valuation": {"status": "not_supported", "data": {}, "errors": ["not supported"]},
            "growth": {"status": "ok", "data": {"revenue_yoy": 15.0}, "errors": []},
            "earnings": {"status": "ok", "data": {"financial_report": {"revenue": 1e11}}, "errors": []},
            "institution": {"status": "ok", "data": {"top10_holders": [{"name": "茅台"}]}, "errors": []},
            "capital_flow": {"status": "failed", "data": {}, "errors": ["stock_individual_fund_flow:ReadTimeout"]},
            "dragon_tiger": {"status": "ok", "data": {}, "errors": []},
            "boards": {"status": "ok", "data": {"boards": [{"name": "白酒"}]}, "errors": []},
            "errors": ["stock_individual_fund_flow:ReadTimeout"],
        },
    )
    for order_idx, artifacts_seq in enumerate(([art_cf_valid, art_fund_val_ns], [art_fund_val_ns, art_cf_valid])):
        ov_ord = pipeline._build_post_agent_overview_overlay(
            base_overview=base_syn_ov,
            captured_artifacts=artifacts_seq,
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase=None,
            initial_context={
                "realtime_quote": {"price": 1880.0},
                "trend_result": {"trend_status": "多头", "ma5": 1850.0},
                "fundamental_context": synthetic_prev,
            },
            analysis_context={"today": {"close": 1880.0}, "yesterday": {"close": 1860.0}},
            fundamental_context=synthetic_prev,
            portfolio_context=None,
            analysis_target=None,
            report_language="zh",
            query_id=f"q-order-{order_idx}",
        )
        assert format_non_news_degraded_dimensions_line(ov_ord, report_language="zh") == ""

    # 18. Futu financials ReadTimeout preserved when yfinance supplement returns empty not_supported (errors=[])
    mgr_futu_fin_to = DataFetcherManager(fetchers=[])
    mgr_futu_fin_to._get_market_today = lambda market: __import__("datetime").date(2026, 5, 24)
    mgr_futu_fin_to._yfinance_fundamental_adapter = Mock()
    mgr_futu_fin_to._yfinance_fundamental_adapter.get_fundamental_bundle.return_value = {
        "status": "not_supported",
        "growth": {},
        "earnings": {},
        "belong_boards": [],
        "source_chain": [],
        "errors": [],
    }
    with (
        patch("src.config.get_config", return_value=offshore_cfg),
        patch.object(FutuFetcher, "has_configured_endpoint", return_value=True),
        patch.object(
            FutuFundamentalAdapter,
            "get_fundamental_bundle",
            return_value={
                "status": "partial",
                "growth": {},
                "earnings": {},
                "institution": {},
                "capital_flow": {"latest": {"main_in_flow": 5.0}},
                "belong_boards": [],
                "source_chain": [{"provider": "futu.capital_flow", "result": "ok", "duration_ms": 2}],
                "errors": ["futu_adapter:financials:ReadTimeout:budget exceeded"],
            },
        ),
    ):
        mgr_futu_fin_to._futu_fundamental_fetcher = Mock()
        ctx_futu_fin_to = mgr_futu_fin_to._build_offshore_fundamental_context(
            "HK00700", market="hk", realtime_quote=hk_quote
        )
    assert ctx_futu_fin_to["growth"]["status"] == "failed"
    assert ctx_futu_fin_to["earnings"]["status"] == "failed"
    ov_futu_fin_to = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="HK00700",
                stock_name="腾讯控股",
                market="hk",
                chip_data=None,
                fundamental_context=ctx_futu_fin_to,
                metadata={"query_id": "q-futu-fin-to", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_futu_fin_to, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )

    # 19. partial -> ok with only operating_cash_flow=100 (no revenue/net_profit_parent, no dividend)
    # preserves prior dividend AND keeps partial + unresolved income_stmt:TimeoutError
    next_ok_ocf_only = {
        "market": "us",
        "status": "ok",
        "coverage": {"valuation": "ok", "growth": "ok", "earnings": "ok"},
        "valuation": {"status": "ok", "data": {"pe_ratio": 25.0}, "errors": []},
        "growth": {"status": "ok", "data": {"revenue_yoy": 10.0}, "errors": []},
        "earnings": {
            "status": "ok",
            "data": {"financial_report": {"currency": "USD", "operating_cash_flow": 100.0}},
            "errors": [],
        },
        "errors": [],
    }
    merged_ocf, changed_ocf = pipeline._merge_agent_fundamental_context_overlay(
        prev_div_only, next_ok_ocf_only, code="AAPL"
    )
    assert changed_ocf is True
    assert merged_ocf["coverage"]["earnings"] == "partial"
    assert merged_ocf["earnings"]["status"] == "partial"
    assert merged_ocf["earnings"]["data"]["dividend"]["ttm_cash_dividend_per_share"] == 1.0
    assert merged_ocf["earnings"]["data"]["financial_report"]["operating_cash_flow"] == 100.0
    assert "income_stmt:TimeoutError" in merged_ocf["earnings"]["errors"]
    ov_ocf = render_analysis_context_pack_overview(
        AnalysisContextBuilder.build(
            _base_artifacts(
                code="AAPL",
                stock_name="Apple",
                market="us",
                chip_data=None,
                fundamental_context=merged_ocf,
                metadata={"query_id": "q-ocf-only", "chip_not_supported": True},
            )
        )
    )
    assert format_non_news_degraded_dimensions_line(ov_ocf, report_language="zh") == (
        "⚠️ 部分数据维度受限：基本面（超时），以下结论仅基于已获取数据。"
    )

    # 20. Bare DataFetcherManager.__new__ stub lacking _fundamental_adapter does not raise AttributeError
    bare_mgr = DataFetcherManager.__new__(DataFetcherManager)
    bare_mgr._fetchers = []
    bare_mgr._fetchers_lock = threading.RLock()
    bare_mgr._run_with_retry = lambda task, timeout_seconds, task_name, **kw: (
        {
            "stock_flow": {},
            "sector_rankings": {"top": [], "bottom": []},
            "source_chain": [],
            "errors": [],
            "status": "not_supported",
        },
        None,
        5,
    )
    assert bare_mgr.get_capital_flow_context("001205", budget_seconds=10.0)["status"] == "not_supported"
