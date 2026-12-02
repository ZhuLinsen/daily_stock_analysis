"""Shared A-share board filters and source labels."""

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
