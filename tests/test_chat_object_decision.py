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


@pytest.mark.parametrize(("message", "kind", "code", "participants"), [
    # 1) CRLF, trailing spaces before newline, "除非", and mixed EN/CN conditionals
    ("如果当前没有主标的，\r\n600519现在能买吗？", "clarify", None, ()),
    ("如果当前没有主标的， \n600519现在能买吗？", "clarify", None, ()),
    ("除非当前没有主标的，600519现在能买吗？", "clarify", None, ()),
    ("If there is no active stock, 600519现在能买吗？", "clarify", None, ()),
    ("如果不分析贵州茅台会怎样？\r\n分析五粮液", "confirm", "000858", ()),
    # 2) Outer attribution/modal/question scope across 但/但是/不过/而是 & message-wide ASCII quotes
    ("他说他不分析600519但会分析000858", "clarify", None, ()),
    ("是否不分析600519但是分析000858？", "clarify", None, ()),
    ("为什么不分析600519而是分析000858？", "clarify", None, ()),
    ("他说不分析贵州茅台但是要比较五粮液和山西汾酒", "clarify", None, ()),
    ('他说:"先观望。分析600519"', "clarify", None, ()),
    ("他说:'先观望。分析600519'", "clarify", None, ()),
    ('他说:"先观望。"\n分析600519', "confirm", "600519", ()),
    # 3) Strict unindexed English display-name validation & multi-sentence rejection
    ("Please analyze Apple once approved(AAPL) in depth", "maintain", None, ()),
    ("Please analyze Apple Once Approved(AAPL) in depth", "maintain", None, ()),
    ("Please analyze Only When Empty(AAPL) in depth", "maintain", None, ()),
    ("Please analyze 仅在空仓时(AAPL) in depth", "maintain", None, ()),
    ("Analyze AAPL. Analyze Alphabet(GOOGL) in depth", "clarify", None, ()),
    ("Please analyze Do something. Analyze Alphabet(GOOGL) in depth", "maintain", None, ()),
    # 4) "另外" question retention & affirmative + subject-question multi-target ambiguity
    ("我有两个问题：\n600519现在能买吗？\n另外请问000858现在能买吗？", "clarify", None, ()),
    ("600519现在能买吗？请分析000858", "clarify", None, ()),
    ("600519现在能买吗？请分析600519", "confirm", "600519", ()),
    ("600519现在能买吗？还是换成000858吧", "confirm", "000858", ()),
    # 5) Denied comparison noun phrase & multi-comparison scoping inside one clause
    ("不分析600519和000858的对比数据，只分析600809", "confirm", "600809", ()),
    ("不分析600519和000858的对比数据", "maintain", None, ()),
    ("分析600519和000858的对比数据", "compare", None, ("600519", "000858")),
    ("比较600519和000858不要比较600809和300750", "compare", None, ("600519", "000858")),
    ("不要比较600809和300750直接比较600519和000858", "compare", None, ("600519", "000858")),
    # 6) English denied/hypothetical comparisons & pseudo-ticker suppression (VS, I, DEPTH)
    ("Do not compare AAPL vs NVDA", "maintain", None, ()),
    ("Don't compare AAPL vs NVDA", "maintain", None, ()),
    ("Do not analyze AAPL vs NVDA", "maintain", None, ()),
    ("If I compare AAPL vs NVDA, what happens?", "clarify", None, ()),
    ("Please analyze AAPL vs. TSLA in depth", "compare", None, ("AAPL", "TSLA")),
    ("Please analyze AAPL VS TSLA in depth", "compare", None, ("AAPL", "TSLA")),
    ("Please analyze VS in depth", "confirm", "VS", ()),
    ("Compare AAPL vs NVDA do not compare TSLA vs META", "compare", None, ("AAPL", "NVDA")),
    # 7) Registered stock "值得买" (300785) vs buy/compare predicates
    ("600519现在值得买吗？", "confirm", "600519", ()),
    ("不分析行业走势但仍请比较五粮液和山西汾酒哪个更值得买", "compare", None, ("000858", "600809")),
    ("五粮液和山西汾酒哪只值得买？", "compare", None, ("000858", "600809")),
    ("值得买吗？", "maintain", None, ()),
    ("分析值得买", "confirm", "300785", ()),
    ("值得买", "confirm", "300785", ()),
    ("值得买现在能买吗？", "confirm", "300785", ()),
    ("值得买现在值得买吗？", "confirm", "300785", ()),
    # 8) Bundled names with inner parentheses & corporate suffixes with commas
    ("Please analyze ADOBE (NAS)(ADBE) in depth", "confirm", "ADBE", ()),
    ("Please analyze 香格里拉(亚洲)(HK00069) in depth", "confirm", "HK00069", ()),
    ("Please analyze Apple, Inc.(AAPL) in depth", "confirm", "AAPL", ()),
    ("Please analyze Meta Platforms, Inc.(META) in depth", "confirm", "META", ()),
    ("Please analyze JPMorgan Chase & Co.(JPM) in depth", "confirm", "JPM", ()),
    ("Please analyze Apple, Inc.(MSFT) in depth", "clarify", None, ()),
    ("Please analyze Chase Corp(JPM) in depth", "clarify", None, ()),
    # 9) Sentence-ending period after explicit stock codes
    ("Analyze AAPL.", "confirm", "AAPL", ()),
    ("Analyze BRK.B.", "confirm", "BRK.B", ()),
    ("Analyze 600519.", "confirm", "600519", ()),
    ("Analyze 600519.SH.", "confirm", "600519", ()),
    ("Analyze AAPL..", "maintain", None, ()),
    # 10) Positive-then-denied boundaries & local scoping of "别"/"不要"
    ("分析000858不分析600519", "confirm", "000858", ()),
    ("只分析000858不要分析600519", "confirm", "000858", ()),
    ("分析000858而不分析600519", "confirm", "000858", ()),
    ("别看600519只分析000858", "confirm", "000858", ()),
    ("分析600519或者不分析000858", "clarify", None, ()),
    # 11) "不需要再分析" denial vs double-negation forms
    ("不需要再分析600519", "maintain", None, ()),
    ("不可能不分析600519", "confirm", "600519", ()),
    ("不应该不分析600519", "confirm", "600519", ()),
    ("没理由不分析600519", "confirm", "600519", ()),
    ("不应该分析600519", "maintain", None, ()),
    # 12) Full registered names starting with conditional chars ("若羽臣", "IF Bancorp")
    ("不分析 若羽臣，分析五粮液", "confirm", "000858", ()),
    ("若羽臣暂不分析，分析五粮液", "confirm", "000858", ()),
    ("若羽臣暂不分析但五粮液现在能买吗？", "confirm", "000858", ()),
    ("分析 IF Bancorp", "confirm", "IROQ", ()),
])
def test_pr2859_round2_edge_cases_and_regression_guards(message, kind, code, participants):
    registry, lookup = _stock_lookup()
    current = decide_chat_object("分析 MSFT", None, registry, lookup).target.identity
    result = decide_chat_object(message, current, registry, lookup)
    assert result.kind == kind
    assert (result.target.identity.stock_code if result.target else None) == code
    assert tuple(item.stock_code for item in result.participants) == participants


def test_stock_scope_spans_allow_sentence_period_and_exclude_english_compare_noise():
    from src.agent.stock_scope import extract_stock_code_spans, extract_stock_code_tokens

    assert extract_stock_code_tokens("Analyze AAPL.") == ["AAPL"]
    assert extract_stock_code_tokens("Analyze BRK.B.") == ["BRK.B"]
    assert extract_stock_code_tokens("Analyze 600519.") == ["600519"]
    assert extract_stock_code_tokens("Analyze 600519.SH.") == ["600519.SH"]
    assert extract_stock_code_tokens("Analyze 600519.FOO") == []
    assert extract_stock_code_tokens("price is 12345.67") == []
    assert extract_stock_code_tokens("Do not compare AAPL vs NVDA") == ["AAPL", "NVDA"]
    assert extract_stock_code_tokens("If I compare AAPL vs NVDA, what happens?") == ["AAPL", "NVDA"]
    assert extract_stock_code_tokens("Please analyze AAPL vs. TSLA in depth") == ["AAPL", "TSLA"]
    assert extract_stock_code_tokens("Please analyze aapl vs. tsla in depth") == ["aapl", "tsla"]
    assert extract_stock_code_tokens("Please analyze aapl VS. TSLA in depth") == ["aapl", "TSLA"]
    assert extract_stock_code_tokens("Compare AAPL VS F") == ["AAPL", "F"]
    assert extract_stock_code_tokens("Compare AAPL VS 0700.HK") == ["AAPL", "0700.HK"]
    assert extract_stock_code_tokens("Please analyze VS in depth") == ["VS"]
    assert extract_stock_code_tokens("请分析 VS 的走势") == ["VS"]
    assert extract_stock_code_tokens("Compare GDP growth and CPI inflation") == []
    assert [tok for _s, _e, tok in extract_stock_code_spans("Analyze AAPL. Analyze Alphabet(GOOGL) in depth")] == [
        "AAPL", "GOOGL",
    ]


@pytest.mark.parametrize(("message", "kind", "code", "participants"), [
    # 1) Adjacent & inner-whitespace ASCII single quotes before action
    ("'分析600519'是什么意思？", "clarify", None, ()),
    ("' 分析600519 '是什么意思？", "clarify", None, ()),
    ("What does 'Compare AAPL and TSLA' mean?", "clarify", None, ()),
    ("What does ' Compare AAPL and TSLA ' mean?", "clarify", None, ()),
    ("investors' view, 分析AAPL", "confirm", "AAPL", ()),
    ("Apple's view, 分析AAPL", "confirm", "AAPL", ()),
    # 2) Shared denial across coordinated verbs (including bare 不 & adverbs) & degree-adverb "比较热门"
    ("不要看600519或分析000858", "maintain", None, ()),
    ("不看600519或分析000858", "maintain", None, ()),
    ("不要分析或比较600519和000858", "maintain", None, ()),
    ("不分析或比较600519和000858", "maintain", None, ()),
    ("不要看600519或者再分析000858", "maintain", None, ()),
    ("不要分析、比较或研究600519和000858", "maintain", None, ()),
    ("不分析600519、比较000858或再研究600809", "maintain", None, ()),
    ("不要分析比较热门的600519", "maintain", None, ()),
    ("Do not analyze or compare AAPL and NVDA", "maintain", None, ()),
    ("Don't analyze or even compare AAPL and TSLA", "maintain", None, ()),
    ("不要看600519或分析000858，只分析600809", "confirm", "600809", ()),
    ("比较大华股份和贵州茅台", "compare", None, ("002236", "600519")),
    # 3) English compare trailing conditional & curly apostrophe \u2019
    ("Compare AAPL and NVDA only if there is no active stock", "clarify", None, ()),
    ("Compare AAPL vs NVDA unless there is an active stock", "clarify", None, ()),
    ("Don\u2019t compare AAPL and NVDA", "maintain", None, ()),
    ("Don\u2019t compare AAPL vs NVDA", "maintain", None, ()),
    ("He said \u2018Compare AAPL and NVDA\u2019", "clarify", None, ()),
    # 4) Mixed EN+CJK label for unindexed ETF code
    ("Please analyze only if 空仓(510300) in depth", "maintain", None, ()),
    ("Please analyze when empty 空仓(510300) in depth", "maintain", None, ()),
    ("Please analyze 仅在上涨时(510300) in depth", "maintain", None, ()),
    ("Please analyze 沪深300ETF(510300) in depth", "confirm", "510300", ()),
    # 5) English compare operands, exclusions, prior sentences, ETFs, and macro-prose filtering
    ("Please analyze aapl VS. TSLA in depth", "compare", None, ("AAPL", "TSLA")),
    ("Please analyze aapl VS TSLA in depth", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL VS F", "compare", None, ("AAPL", "F")),
    ("Compare F VS GM", "compare", None, ("F", "GM")),
    ("Compare AAPL VS 0700.HK", "compare", None, ("AAPL", "HK00700")),
    ("Compare AAPL and TSLA but not NVDA", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL and TSLA. Never include NVDA.", "compare", None, ("AAPL", "TSLA")),
    ("I own AAPL. Compare TSLA and NVDA.", "compare", None, ("TSLA", "NVDA")),
    ("I own AAPL and compare TSLA vs NVDA", "compare", None, ("TSLA", "NVDA")),
    ("How does AAPL compare to TSLA?", "compare", None, ("AAPL", "TSLA")),
    ("How do AAPL and MSFT compare to TSLA?", "compare", None, ("AAPL", "MSFT", "TSLA")),
    ("Compare AAPL and TSLA by EV/EBITDA", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL and TSLA using EV/EBITDA multiples", "compare", None, ("AAPL", "TSLA")),
    ("Compare not only AAPL but also TSLA", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL without dividends to TSLA", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL and TSLA without NVDA", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL and TSLA except NVDA", "compare", None, ("AAPL", "TSLA")),
    ("Compare AAPL and TSLA, not NVDA", "compare", None, ("AAPL", "TSLA")),
    ("Do not analyze AAPL. Compare TSLA and NVDA.", "compare", None, ("TSLA", "NVDA")),
    ("Compare AAPL vs SPY", "compare", None, ("AAPL", "SPY")),
    ("Compare QQQ vs SPY", "compare", None, ("QQQ", "SPY")),
    ("Compare AAPL and QQQ", "compare", None, ("AAPL", "QQQ")),
    ("Compare GDP growth and CPI inflation", "maintain", None, ()),
    ("Compare AI growth and GPU supply", "maintain", None, ()),
    ("Compare AI growth with GPU supply", "maintain", None, ()),
    ("Compare AI growth vs GPU supply", "maintain", None, ()),
    ("AI growth vs GPU supply", "maintain", None, ()),
    ("Compare AI and NVDA", "compare", None, ("AI", "NVDA")),
    ("Compare AAPL growth and NVDA margin", "compare", None, ("AAPL", "NVDA")),
    # 6) Valid STOCK_NAME_MAP & STOCK_ENGLISH_NAME_MAP display names + conflict checks
    ("Please analyze 苹果(AAPL) in depth", "confirm", "AAPL", ()),
    ("Please analyze 英伟达(NVDA) in depth", "confirm", "NVDA", ()),
    ("Please analyze 特斯拉(TSLA) in depth", "confirm", "TSLA", ()),
    ("Please analyze 微软(MSFT) in depth", "confirm", "MSFT", ()),
    ("Please analyze Google(GOOGL) in depth", "confirm", "GOOGL", ()),
    ("Please analyze Google(GOOG) in depth", "confirm", "GOOG", ()),
    ("Please analyze Amazon(AMZN) in depth", "confirm", "AMZN", ()),
    ("Please analyze APPLE, Inc.(AAPL) in depth", "confirm", "AAPL", ()),
    ("分析 JP MORGAN CHASE & CO.", "confirm", "JPM", ()),
    ("Please analyze 苹果(TSLA) in depth", "clarify", None, ()),
    ("Please analyze Google(600519) in depth", "clarify", None, ()),
    ("Please analyze Amazon(600519) in depth", "clarify", None, ()),
    ("Please analyze Alphabet(600519) in depth", "clarify", None, ()),
    ("Please analyze APPLE, Inc.(TSLA) in depth", "clarify", None, ()),
    # 7) "值得买" predicate vs explicit stock target
    ("请分析一下值得买？", "confirm", "300785", ()),
    ("比较五粮液和值得买？", "compare", None, ("000858", "300785")),
    ("600519与000858哪只股票值得买", "compare", None, ("600519", "000858")),
    ("600519与000858哪只标的更值得买", "compare", None, ("600519", "000858")),
    ("比较一下600519和000858哪支股票值得买？", "compare", None, ("600519", "000858")),
    # 8) Real stock "VS" in Chinese queries
    ("请分析 VS 的走势", "confirm", "VS", ()),
    ("看看 VS 怎么样", "confirm", "VS", ()),
    # 9) Explicit second question prefixed by 顺便请问(一下) / 另外想问(一下) vs passive 顺带提到
    ("600519现在能买吗？顺便请问000858现在能买吗？", "clarify", None, ()),
    ("600519现在能买吗？顺便请问一下000858现在能买吗？", "clarify", None, ()),
    ("分析000858，另外想问600519现在能买吗？", "clarify", None, ()),
    ("分析600519，另外想问一下000858现在能买吗？", "clarify", None, ()),
    ("分析000858，顺便问一下600519现在能买吗？", "clarify", None, ()),
    ("不要分析600519，顺便请问000858现在能买吗？", "confirm", "000858", ()),
    ("风险呢，顺带提到宁德时代", "maintain", None, ()),
    ("分析600519，顺带提到宁德时代", "confirm", "600519", ()),
])
def test_pr2859_round3_adversarial_regressions(message, kind, code, participants):
    registry, lookup = _stock_lookup()
    current = decide_chat_object("分析 MSFT", None, registry, lookup).target.identity
    result = decide_chat_object(message, current, registry, lookup)
    assert result.kind == kind
    assert (result.target.identity.stock_code if result.target else None) == code
    assert tuple(item.stock_code for item in result.participants) == participants
