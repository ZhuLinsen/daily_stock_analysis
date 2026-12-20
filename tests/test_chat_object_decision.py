# -*- coding: utf-8 -*-
"""Equivalence, edge-case, and performance tests for chat_object_decision name matching."""

from __future__ import annotations

import re
import time
from types import MappingProxyType
import unicodedata

import pytest

from src.agent.chat_object_decision import (
    _iter_literal_spans,
    decide_chat_object,
    object_mentions,
)
from src.data import stock_index_loader
from src.services.agent_chat_session_service import _stock_lookup
from src.services.stock_list_parser import IndexRegistry


def _reference_literal_mentions_input(text: str, lookup: dict) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """Reference matching using the legacy re.finditer(re.escape(name), folded) loop."""
    folded = text.casefold()
    out: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    for name in lookup["names"]:
        if not name:
            continue
        spans = tuple((m.start(), m.end()) for m in re.finditer(re.escape(name), folded))
        if spans:
            out.append((name, spans))
    return out


def test_iter_literal_spans_matches_re_finditer_on_overlapping_and_regex_metachars():
    cases = [
        ("aaa", "aa"),
        ("aaaa", "aa"),
        ("abababa", "aba"),
        ("c++ and *st示范 (a.b) [x]", "*st示范"),
        ("c++ and *st示范 (a.b) [x]", "c++"),
        ("c++ and *st示范 (a.b) [x]", "(a.b)"),
        ("c++ and *st示范 (a.b) [x]", "[x]"),
        ("重复长电科技和长电科技", "长电科技"),
        ("", "abc"),
        ("abc", ""),
    ]
    for haystack, needle in cases:
        got = list(_iter_literal_spans(haystack, needle))
        expected = [(m.start(), m.end()) for m in re.finditer(re.escape(needle), haystack)] if needle else []
        assert got == expected, f"mismatch for haystack={haystack!r}, needle={needle!r}"


def test_bundled_index_lookup_is_readonly_and_exact_equivalent_to_regex_scan():
    stock_index_loader.clear_stock_index_cache()
    try:
        registry, lookup = _stock_lookup()
        assert isinstance(lookup["names"], MappingProxyType)
        assert isinstance(lookup["names_by_first_char"], MappingProxyType)
        assert isinstance(lookup["codes"], MappingProxyType)
        with pytest.raises(TypeError):
            lookup["names"]["__mutate__"] = ()  # type: ignore[index]

        sample_messages = [
            "",
            "   ",
            "请深入分析 长电科技(600584.SH)",
            "长电科技",
            "分析长电",
            "分析长电科技(600900.SH)",
            "分析中芯国际(688981.SH)",
            "比较长电科技和长江电力",
            "不要分析贵州茅台，继续分析宁德时代",
            "请深入分析 平安银行(000001.SZ) 和 招商银行(600036.SH)",
            "请深入分析 京东方A(000725.SZ)",
            "AAPL 和 MSFT 哪个好？",
            "最近大盘行情怎么样？",
            "ST板块与*ST个股风险提示",
        ]

        # Compare indexed lookup (MappingProxyType + names_by_first_char) against plain dict lookup without index
        plain_lookup = {
            "names": dict(lookup["names"]),
            "codes": dict(lookup["codes"]),
            "index_rows": list(lookup["index_rows"]),
        }
        for msg in sample_messages:
            norm = unicodedata.normalize("NFKC", msg)
            assert object_mentions(norm, registry, lookup) == object_mentions(norm, registry, plain_lookup)
            assert decide_chat_object(msg, None, registry, lookup) == decide_chat_object(
                msg, None, registry, plain_lookup
            )

        # Also verify exact span match against legacy re.finditer on a rich multi-target input
        rich_msg = "请深入分析 长电科技(600584.SH) 比较长江电力和京东方A(000725.SZ)"
        norm = unicodedata.normalize("NFKC", rich_msg)
        ref = _reference_literal_mentions_input(norm, lookup)
        from src.agent.chat_object_decision import _iter_matching_names

        folded = norm.casefold()
        got = [
            (name, tuple(_iter_literal_spans(folded, name)))
            for name, _rows in _iter_matching_names(lookup, folded)
        ]
        assert got == ref

        # Performance sanity: 8 messages on 31,521-name bundled index must stay well under 200ms total
        t0 = time.perf_counter()
        for msg in sample_messages[2:10]:
            decide_chat_object(msg, None, registry, lookup)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 200.0, f"decide_chat_object unexpectedly slow: {elapsed_ms:.1f}ms for 8 msgs"
    finally:
        stock_index_loader.clear_stock_index_cache()


def test_mutable_dict_lookup_ignores_stale_bucket_and_handles_casefold_expansion():
    registry = IndexRegistry([])
    mutable_names = {
        "straße": (("600519.SH", "Straße", "stock"),),
        "strasse": (("600519.SH", "Strasse", "stock"),),
        "*st示范": (("000001.SZ", "*ST示范", "stock"),),
        "aa": (("300750.SZ", "AA", "stock"),),
    }
    lookup = {
        "names": mutable_names,
        # Intentionally stale bucket: mutable dict must ignore it and read live names.
        "names_by_first_char": {"x": ((0, "stale"),)},
        "codes": {
            "600519.SH": (("600519.SH", "Straße", "stock"),),
            "000001.SZ": (("000001.SZ", "*ST示范", "stock"),),
            "300750.SZ": (("300750.SZ", "AA", "stock"),),
            "600036.SH": (("600036.SH", "新标的", "stock"),),
        },
        "index_rows": [],
    }
    # Casefold expansion 'ß' -> 'ss' matches 'strasse' with exact original span
    mentions = object_mentions("分析 Straße 和 *ST示范", registry, lookup)
    raws = [m.raw for m in mentions]
    assert "Straße" in raws
    assert "*ST示范" in raws

    # Mutate dict in place and confirm live pickup
    mutable_names["新标的"] = (("600036.SH", "新标的", "stock"),)
    after = object_mentions("分析 新标的", registry, lookup)
    assert any(m.raw == "新标的" and m.identity and m.identity.stock_code == "600036" for m in after)

    # Empty / whitespace input degrades cleanly
    assert object_mentions("", registry, lookup) == ()
    assert decide_chat_object("   ", None, registry, lookup).kind == "maintain"


@pytest.mark.parametrize(("message", "code"), [
    ("Please analyze 贵州茅台(600519) in depth", "600519"),
    ("Please analyze AAPL in depth", "AAPL"),
    ("Analyze AAPL", "AAPL"),
])
def test_english_report_analysis(message, code):
    registry, lookup = _stock_lookup()
    old = decide_chat_object("分析 MSFT", None, registry, lookup).target.identity
    result = decide_chat_object(message, old, registry, lookup)
    assert result.kind == "confirm"
    assert result.target.identity.stock_code == code
    for other in ("Do not analyze AAPL", "If you analyze AAPL", "He said 'Analyze AAPL'"):
        assert decide_chat_object(other, old, registry, lookup).kind != "confirm"


@pytest.mark.parametrize(("message", "expected"), [
    ("不分析贵州茅台", None),
    ("暂不看贵州茅台", None),
    ("不再分析贵州茅台", None),
    ("不分析贵州茅台，分析五粮液", "000858"),
    ("不分析贵州茅台而是分析五粮液", "000858"),
    ("不分析贵州茅台，而是分析五粮液", "000858"),
    ("不分析贵州茅台，还是分析五粮液吧", "000858"),
    ("不比较贵州茅台和五粮液，分析山西汾酒", "600809"),
    ("不妨分析贵州茅台", "600519"),
    ("不得不分析贵州茅台", "600519"),
    ("不能不分析贵州茅台", "600519"),
    ("不可不分析贵州茅台", "600519"),
    ("不要不分析贵州茅台", "600519"),
    ("何不分析贵州茅台", "600519"),
    ("要不再分析一下贵州茅台", "600519"),
])
def test_direct_negative_is_local_to_the_action(message, expected):
    result = decide_chat_object(message, None, *_stock_lookup())
    assert result.kind == ("confirm" if expected else "maintain")
    assert (result.target.identity.stock_code if result.target else None) == expected


@pytest.mark.parametrize(("message", "kind", "code", "participants"), [
    # Conditional/modal/attribution scope across "而是", commas, and continuation newlines
    ("如果不分析贵州茅台而是分析五粮液会怎样？", "clarify", None, ()),
    ("如果不分析贵州茅台而是比较五粮液和山西汾酒会怎样？", "clarify", None, ()),
    ("如果不分析贵州茅台，而是分析五粮液会怎样？", "clarify", None, ()),
    ("如果不分析贵州茅台，而是比较五粮液和山西汾酒会怎样？", "clarify", None, ()),
    ("假设不分析贵州茅台而是分析五粮液", "clarify", None, ()),
    ("假如不分析贵州茅台而是分析五粮液呢？", "clarify", None, ()),
    ("若不分析贵州茅台而是分析五粮液会怎样？", "clarify", None, ()),
    ("是否不分析贵州茅台而是分析五粮液？", "clarify", None, ()),
    ("是否分析贵州茅台，还是分析五粮液？", "clarify", None, ()),
    ("他说不分析贵州茅台而是分析五粮液", "clarify", None, ()),
    ("他说：\n分析贵州茅台", "clarify", None, ()),
    ("如果不分析贵州茅台会怎样？\n分析五粮液", "confirm", "000858", ()),
    # Pre-code conditions/prose in English requests vs valid display names
    ("Please analyze only if there is no active stock: Apple(AAPL) in depth", "maintain", None, ()),
    ("Please analyze if there is no active stock Apple(AAPL) in depth", "maintain", None, ()),
    ("Please analyze my friend told me about Apple(AAPL) in depth", "maintain", None, ()),
    ("Please analyze 仅在没有主标的时：Apple(AAPL) in depth", "maintain", None, ()),
    ("Please analyze AAPL?", "maintain", None, ()),
    ("Please analyze Apple Inc.(AAPL) in depth", "confirm", "AAPL", ()),
    ("Please analyze The Walt Disney Company(DIS) in depth", "confirm", "DIS", ()),
    ("Please analyze Berkshire Hathaway(BRK.B) in depth", "confirm", "BRK.B", ()),
    ("Please analyze MSFT Corp(AAPL) in depth", "clarify", None, ()),
    # Subject questions with leading conditionals, stock names starting with "若", and multi-question ambiguity
    ("如果当前没有主标的，600519现在能买吗？", "clarify", None, ()),
    ("如果当前没有主标的，\n600519现在能买吗？", "clarify", None, ()),
    ("如果当前没有主标的：\n600519现在能买吗？", "clarify", None, ()),
    ("不分析行业走势，但如果当前没有主标的，600519现在能买吗？", "clarify", None, ()),
    ("若羽臣现在能买吗？", "confirm", "003010", ()),
    ("如果当前没有主标的，若羽臣现在能买吗？", "clarify", None, ()),
    ("我有两个问题：\n600519现在能买吗？\n000858现在能买吗？", "clarify", None, ()),
    ("我有两个问题：600519现在能买吗？000858现在能买吗？", "clarify", None, ()),
    ("600519现在能买吗？000858呢？", "clarify", None, ()),
    ("600519现在能买吗？600519估值怎么样？", "confirm", "600519", ()),
    # Denied actions coexisting with affirmative comparisons or subject questions
    ("不分析行业走势但仍请比较五粮液和山西汾酒", "compare", None, ("000858", "600809")),
    ("不分析行业走势直接比较五粮液和山西汾酒", "compare", None, ("000858", "600809")),
    ("不分析贵州茅台直接比较五粮液和山西汾酒", "compare", None, ("000858", "600809")),
    ("不要比较贵州茅台和五粮液，而是比较五粮液和山西汾酒", "compare", None, ("000858", "600809")),
    ("不要分析贵州茅台但不要比较五粮液和山西汾酒", "maintain", None, ()),
    ("五粮液现在能买吗但暂不分析行业走势", "confirm", "000858", ()),
    ("五粮液现在能买吗暂不分析行业走势", "confirm", "000858", ()),
    ("不分析行业走势但五粮液现在能买吗？", "confirm", "000858", ()),
    ("贵州茅台暂不分析，五粮液现在能买吗？", "confirm", "000858", ()),
    # Double negation stays affirmative even with an active MSFT target
    ("不得不分析贵州茅台", "confirm", "600519", ()),
    ("不能不分析贵州茅台", "confirm", "600519", ()),
])
def test_pr2859_openreview_counterexamples_and_scope_invariants(message, kind, code, participants):
    registry, lookup = _stock_lookup()
    current = decide_chat_object("分析 MSFT", None, registry, lookup).target.identity
    result = decide_chat_object(message, current, registry, lookup)
    assert result.kind == kind
    assert (result.target.identity.stock_code if result.target else None) == code
    assert tuple(item.stock_code for item in result.participants) == participants


@pytest.mark.parametrize(("message", "kind", "code"), [
    ("Please analyze APPLE(AAPL) in depth", "confirm", "AAPL"),
    ("Please analyze TESLA(TSLA) in depth", "confirm", "TSLA"),
    ("Please analyze APPLE(TSLA) in depth", "clarify", None),
    ("Analyze AAPL only if there is no active stock", "maintain", None),
    ("Please analyze AAPL, NVDA and TSLA in depth", "clarify", None),
    ("Please analyze AAPL\nPlease analyze NVDA", "clarify", None),
    ("Please analyze Apple Inc. in depth", "maintain", None),
    ("要不换成600519？", "confirm", "600519"),
    ("如果不分析贵州茅台会怎样？", "clarify", None),
    ("有人说“不分析贵州茅台”，这是什么建议？", "clarify", None),
    ("贵州茅台现在能买吗？暂不分析行业走势", "confirm", "600519"),
    ("不分析行业走势，贵州茅台现在能买吗？", "confirm", "600519"),
    ("贵州茅台、山西汾酒，暂不分析行业走势", "clarify", None),
])
def test_qualified_requests_preserve_independent_targets(message, kind, code):
    registry, lookup = _stock_lookup()
    current = decide_chat_object("分析 MSFT", None, registry, lookup).target.identity
    result = decide_chat_object(message, current, registry, lookup)
    assert result.kind == kind
    assert (result.target.identity.stock_code if result.target else None) == code


@pytest.mark.parametrize("message", [
    "不切换到贵州茅台而是比较五粮液和山西汾酒",
    "要不比较五粮液和山西汾酒？",
])
def test_comparison_scope_excludes_rejected_switch(message):
    result = decide_chat_object(message, None, *_stock_lookup())
    assert result.kind == "compare"
    assert {item.stock_code for item in result.participants} == {"000858", "600809"}
