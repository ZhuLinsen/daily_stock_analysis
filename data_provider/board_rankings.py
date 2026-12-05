"""Shared A-share board filters and source labels."""

import math
import re
from typing import Any, Mapping

BOARD_MOVERS_SAMPLE_SOURCE = "eastmoney_board_movers_sample"

_BROAD_BOARD_KEYWORDS = (
    "融资融券",
    "深股通",
    "沪股通",
    "创业板",
    "昨日",
    "机构重仓",
    "富时罗素",
    "MSCI",
    "标普",
    "上证",
    "深证",
    "中证",
    "HS300",
    "证金",
    "QFII",
    "基金",
    "转融券",
    "预增",
    "预盈",
    "亏损",
    "低价",
    "小盘股",
    "中盘股",
    "百元股",
    "破发",
    "破增发",
    "趋势股",
    "广东板块",
    "江苏板块",
    "浙江板块",
    "上海板块",
    "深圳特区",
    "央国企",
    "国企改革",
    "专精特新",
    "其他",
    "Ⅱ",
    "Ⅲ",
)


def is_broad_hotspot_board(name: str) -> bool:
    return any(keyword in name for keyword in _BROAD_BOARD_KEYWORDS)


def filter_concept_rankings(concepts: Any) -> tuple[list[Mapping], list[Mapping]]:
    """Keep only specific, directionally valid rows from a saved concept ranking."""
    if not isinstance(concepts, Mapping):
        return [], []

    def filter_side(side: str, direction: int) -> list[Mapping]:
        rows = concepts.get(side)
        if not isinstance(rows, list):
            return []
        valid_rows = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            name = row.get("name")
            if not isinstance(name, str) or not name.strip() or is_broad_hotspot_board(name):
                continue
            raw_change = row.get("change_pct", row.get("changePct"))
            if isinstance(raw_change, bool):
                continue
            try:
                change = float(raw_change)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(change) and direction * change > 0:
                valid_rows.append(row)
        return valid_rows

    return filter_side("top", 1), filter_side("bottom", -1)


def strip_invalid_saved_ranking_tables(markdown: str, concepts: Any) -> str:
    """Remove stale generated tables while preserving the surrounding report prose."""
    if not isinstance(concepts, Mapping):
        return markdown
    filtered = filter_concept_rankings(concepts)
    if not any(
        isinstance(rows, list) and len(rows) != len(valid)
        for rows, valid in zip((concepts.get("top"), concepts.get("bottom")), filtered)
    ):
        return markdown

    concept_heading = r"(?:概念板块领[涨跌]|领[涨跌](?:概念|题材)|(?:Leading|Lagging) (?:Concept|Theme))"
    headings = concept_heading
    labels = "概念板块|概念|题材|Concept|Theme"
    if any(filtered):
        headings += r"|领[涨跌]板块|行业板块领[涨跌]|(?:Leading|Lagging) (?:Industry )?Sectors"
        labels += "|行业板块|板块|Sector"
    heading_suffix = r"[^\r\n]*\r?\n(?:[ \t]*\r?\n)*"
    table_header = r"\|[ \t]*(?:排名|Rank)[ \t]*\|[ \t]*"
    return re.sub(
        rf"(?im)^(?:(?:####[ \t]+(?:{headings}){heading_suffix})?{table_header}(?:{labels})"
        rf"|####[ \t]+{concept_heading}{heading_suffix}{table_header}Sector)"
        r"[ \t]*\|[ \t]*(?:涨跌幅|Change)[ \t]*\|[ \t]*\r?\n"
        r"\|[ \t:|\-]+\|[ \t]*(?:\r?\n|$)(?:\|[^\r\n]+(?:\r?\n|$))*",
        "",
        markdown,
    )
