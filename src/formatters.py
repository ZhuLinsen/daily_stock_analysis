# -*- coding: utf-8 -*-
"""
===================================
格式化工具模块
===================================

提供各种内容格式化工具函数，用于将通用格式转换为平台特定格式。
"""

from dataclasses import dataclass
import html as _html
from html.parser import HTMLParser
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import markdown2

TRUNCATION_SUFFIX = "\n\n...(本段内容过长已截断)"
PAGE_MARKER_PREFIX = f"\n\n📄"
PAGE_MARKER_SAFE_BYTES = 16 # "\n\n📄 9999/9999"
PAGE_MARKER_SAFE_LEN = 13   # "\n\n📄 9999/9999"
MIN_MAX_WORDS = 10
MIN_MAX_BYTES = 40
FENCED_CODE_BLOCK_RE = re.compile(r"(^```[^\n]*\n.*?^```[ \t]*$)", re.MULTILINE | re.DOTALL)
FENCED_CODE_BLOCK_PLACEHOLDER = "@@DSA_FENCED_CODE_BLOCK_{}@@"
HIDDEN_MARKDOWN_METADATA_RE = re.compile(
    r"^\[dsa-[^\]]+\]:\s+#\s+\([^)\n]*\)\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# Unicode code point ranges for special characters.
_SPECIAL_CHAR_RANGE = (0x10000, 0xFFFFF)
_SPECIAL_CHAR_REGEX = re.compile(r'[\U00010000-\U000FFFFF]')


def _page_marker(i: int, total: int) -> str:
    return f"{PAGE_MARKER_PREFIX} {i+1}/{total}"


def _is_special_char(c: str) -> bool:
    """判断字符是否为特殊字符
    
    Args:
        c: 字符
        
    Returns:
        True 如果字符为特殊字符，False 否则
    """
    if len(c) != 1:
        return False
    cp = ord(c)
    return _SPECIAL_CHAR_RANGE[0] <= cp <= _SPECIAL_CHAR_RANGE[1]


def _count_special_chars(s: str) -> int:
    """
    计算字符串中的特殊字符数量
    
    Args:
        s: 字符串
    """
    # reg find all (0x10000, 0xFFFFF)
    match = _SPECIAL_CHAR_REGEX.findall(s)
    return len(match)


def _effective_len(s: str, special_char_len: int = 2) -> int:
    """
    计算字符串的有效长度
    
    Args:
        s: 字符串
        special_char_len: 每个特殊字符的长度，默认为 2
        
    Returns:
        s 的有效长度
    """
    n = len(s)
    n += _count_special_chars(s) * (special_char_len - 1)
    return n


def _slice_at_effective_len(s: str, effective_len: int, special_char_len: int = 2) -> tuple[str, str]:
    """
    按有效长度分割字符串
    
    Args:
        s: 字符串
        effective_len: 有效长度
        special_char_len: 每个特殊字符的长度，默认为 2
        
    Returns:
        分割后的前、后部分字符串
    """
    if _effective_len(s, special_char_len) <= effective_len:
        return s, ""
    
    s_ = s[:effective_len]
    n_special_chars = _count_special_chars(s_)
    residual_lens = n_special_chars * (special_char_len - 1) + len(s_) - effective_len
    while residual_lens > 0:
        residual_lens -= special_char_len if _is_special_char(s_[-1]) else 1
        s_ = s_[:-1]
    return s_, s[len(s_):]


_EMAIL_FONT_STACK = (
    "-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB',"
    "'Microsoft YaHei','Segoe UI',Helvetica,Arial,sans-serif"
)
_EMAIL_MONO_STACK = "SFMono-Regular,Consolas,'Liberation Mono',Menlo,monospace"
_HTML_VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_NUMERIC_TOKEN_RE = re.compile(
    r"^[+\-~$¥€£₩]?\d[\d,]*(?:\.\d+)?"
    r"(?:\s*(?:%|‰|元|港元|美元|新台币|万亿|万|亿|万股|亿股|手|股|倍|成|日|天|次|家))?"
    r"(?:\s*[（(][+\-]?\d[\d,]*(?:\.\d+)?%?[)）])?$"
)
_DATE_OR_NA_RE = re.compile(
    r"^(?:\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?(?:\s+\d{1,2}:\d{2})?|N/A|--?)$",
    re.IGNORECASE,
)
_LEADING_DECOR_RE = re.compile(r"^[\s🔴🟢🟡⚪🟠🔵🟣⚫️⬆️⬇️↗️↘️📈📉🎯🛑🎊✅⚠️❌💡📌📊📰🧩🛡️💰💼🆕•·\-]+")
_PROSE_PUNCT_RE = re.compile(r"[。；;，,（(]")


def _strip_cell_decor(text: str) -> str:
    return _LEADING_DECOR_RE.sub("", (text or "").strip()).strip()


def _is_numeric_like_cell(text: str) -> bool:
    cleaned = _strip_cell_decor(text)
    if not cleaned:
        return False
    return bool(_NUMERIC_TOKEN_RE.match(cleaned) or _DATE_OR_NA_RE.match(cleaned))


def _is_compact_metric_cell(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return True
    cleaned = _strip_cell_decor(raw)
    if _is_numeric_like_cell(cleaned):
        return True
    if _PROSE_PUNCT_RE.search(cleaned):
        return False
    if len(cleaned) <= 12:
        return True
    return False


def _merge_inline_style(attrs: List[Tuple[str, Optional[str]]], extra_style: str) -> List[Tuple[str, Optional[str]]]:
    merged: List[Tuple[str, Optional[str]]] = []
    found_style = False
    for k, v in attrs:
        if k.lower() == "style":
            existing = (v or "").strip().rstrip(";")
            combined = f"{extra_style};{existing}" if existing else extra_style
            merged.append((k, combined))
            found_style = True
        else:
            merged.append((k, v))
    if not found_style:
        merged.append(("style", extra_style))
    return merged


def _format_html_attrs(attrs: List[Tuple[str, Optional[str]]]) -> str:
    parts: List[str] = []
    for k, v in attrs:
        if v is None:
            parts.append(k)
        else:
            parts.append(f'{k}="{_html.escape(v, quote=True)}"')
    return (" " + " ".join(parts)) if parts else ""


def _extract_cell_alignment(attrs: List[Tuple[str, Optional[str]]], default: str = "left") -> str:
    for k, v in attrs:
        key = k.lower()
        val = (v or "").lower()
        if key == "align" and val in {"left", "right", "center"}:
            return val
        if key == "style":
            m = re.search(r"text-align\s*:\s*(left|right|center)", val)
            if m:
                return m.group(1)
    return default


class _EmailHtmlEnhancer(HTMLParser):
    """Inject compact mobile-safe inline styles and scroll wrappers into markdown2 HTML.

    Bulk typography/borders live in the document ``<style>`` block to keep HTML
    well under Gmail's ~102 KB clipping ceiling, while critical anti-wrapping
    rules (``overflow-x:auto``, ``width:max-content``, ``white-space:nowrap;
    word-break:keep-all``) are duplicated inline so stripped-CSS mail clients
    never wrap financial numbers vertically.
    """

    _TAG_INLINE_STYLES: Dict[str, str] = {
        "h1": "font-size:20px;border-bottom:2px solid #2563eb;padding-bottom:6px;margin:0 0 12px",
        "h2": "font-size:17px;border-bottom:1px solid #e2e8f0;padding-bottom:5px;margin:20px 0 10px",
        "h3": "font-size:15px;border-left:3px solid #2563eb;padding-left:8px;margin:16px 0 8px",
        "blockquote": "margin:10px 0;padding:8px 12px;border-left:3px solid #2563eb",
        "hr": "border:none;border-top:1px solid #e2e8f0;margin:16px 0",
        "pre": "margin:10px 0;padding:10px 12px;border:1px solid #e2e8f0;overflow-x:auto",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: List[str] = []
        self._table_stack: List[Dict[str, Any]] = []

    def get_html(self) -> str:
        return "".join(self._out)

    @staticmethod
    def _render_table_frame(frame: Dict[str, Any]) -> str:
        # Finalize any unclosed cell/row gracefully so malformed HTML never drops content.
        if frame["cell"] is not None:
            if frame["row"] is None:
                frame["row"] = {"section": frame["section"], "cells": []}
            frame["row"]["cells"].append(frame["cell"])
            frame["cell"] = None
        if frame["row"] is not None:
            if frame["row"]["cells"]:
                frame["rows"].append(frame["row"])
            frame["row"] = None

        rows = frame["rows"]
        orphan_html = "".join(frame["orphan_html"])
        if not rows:
            return f"<table>{orphan_html}</table>" if orphan_html else ""

        col_count = max((len(r["cells"]) for r in rows), default=0)
        is_wide = col_count >= 4

        # Precompute numeric columns for consistent wide-table header/body alignment.
        numeric_cols: set[int] = set()
        if is_wide:
            body_rows = [r for r in rows if r["section"] != "thead"]
            for col_idx in range(1, col_count):
                samples = [
                    "".join(r["cells"][col_idx]["plain"]).strip()
                    for r in body_rows
                    if col_idx < len(r["cells"]) and "".join(r["cells"][col_idx]["plain"]).strip()
                ]
                if samples and sum(1 for s in samples if _is_numeric_like_cell(s)) * 2 >= len(samples):
                    numeric_cols.add(col_idx)

        wrap_style = "width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;margin:12px 0"
        if is_wide:
            table_cls = "dsa-table dsa-table-wide"
            table_style = "border-collapse:collapse;width:max-content;min-width:100%"
        else:
            table_cls = "dsa-table dsa-table-narrow"
            table_style = "border-collapse:collapse;width:100%"

        parts = [
            f'<div class="dsa-table-wrap" style="{wrap_style}">',
            f'<table class="{table_cls}" cellpadding="6" cellspacing="0" style="{table_style}">',
        ]
        open_section: Optional[str] = None
        for row in rows:
            sec = row["section"]
            if sec != open_section:
                if open_section is not None:
                    parts.append(f"</{open_section}>")
                parts.append(f"<{sec}>")
                open_section = sec
            parts.append("<tr>")

            for col_idx, cell in enumerate(row["cells"]):
                tag = cell["tag"]
                plain = "".join(cell["plain"]).strip()
                inner = "".join(cell["html"]).strip()
                default_align = "right" if (
                    col_idx in numeric_cols
                    or (is_wide and col_idx > 0 and _is_numeric_like_cell(plain))
                ) else "left"
                align = _extract_cell_alignment(cell["attrs"], default=default_align)
                align_css = f";text-align:{align}" if align != "left" else ""
                if tag == "th":
                    style = f"white-space:nowrap;word-break:keep-all{align_css}"
                else:
                    is_nowrap = (len(plain) <= 28) if is_wide else _is_compact_metric_cell(plain)
                    if is_nowrap:
                        style = f"white-space:nowrap;word-break:keep-all{align_css}"
                    elif is_wide:
                        style = f"white-space:normal;overflow-wrap:break-word;min-width:140px;max-width:260px{align_css}"
                    else:
                        style = f"white-space:normal;overflow-wrap:break-word;min-width:140px{align_css}"
                clean_attrs = [
                    (k, v) for k, v in cell["attrs"] if k.lower() not in {"style", "align"}
                ]
                clean_attrs.append(("style", style))
                parts.append(f"<{tag}{_format_html_attrs(clean_attrs)}>{inner}</{tag}>")
            parts.append("</tr>")

        if open_section is not None:
            parts.append(f"</{open_section}>")
        parts.append("</table></div>")
        if orphan_html:
            parts.append(orphan_html)
        return "".join(parts)

    def _emit_popped_table(self, frame: Dict[str, Any]) -> None:
        rendered = self._render_table_frame(frame)
        if not rendered:
            return
        if self._table_stack:
            parent = self._table_stack[-1]
            if parent["cell"] is not None:
                parent["cell"]["html"].append(rendered)
            else:
                parent["orphan_html"].append(rendered)
        else:
            self._out.append(rendered)

    def close(self) -> None:
        super().close()
        while self._table_stack:
            self._emit_popped_table(self._table_stack.pop())

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        if tag_l == "table":
            self._table_stack.append({
                "rows": [],
                "section": "tbody",
                "row": None,
                "cell": None,
                "orphan_html": [],
            })
            return

        if self._table_stack:
            frame = self._table_stack[-1]
            if tag_l in {"thead", "tbody", "tfoot"}:
                frame["section"] = tag_l
            elif tag_l == "tr":
                frame["row"] = {"section": frame["section"], "cells": []}
            elif tag_l in {"th", "td"}:
                frame["cell"] = {"tag": tag_l, "attrs": list(attrs), "html": [], "plain": []}
            elif frame["cell"] is not None:
                frame["cell"]["html"].append(f"<{tag_l}{_format_html_attrs(attrs)}>")
            else:
                frame["orphan_html"].append(f"<{tag_l}{_format_html_attrs(attrs)}>")
            return

        styled_attrs = list(attrs)
        if tag_l in self._TAG_INLINE_STYLES:
            styled_attrs = _merge_inline_style(styled_attrs, self._TAG_INLINE_STYLES[tag_l])

        self._out.append(f"<{tag_l}{_format_html_attrs(styled_attrs)}>")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "table" and self._table_stack:
            self._emit_popped_table(self._table_stack.pop())
            return

        if self._table_stack:
            frame = self._table_stack[-1]
            if tag_l in {"th", "td"} and frame["cell"] is not None:
                if frame["row"] is None:
                    frame["row"] = {"section": frame["section"], "cells": []}
                frame["row"]["cells"].append(frame["cell"])
                frame["cell"] = None
            elif tag_l == "tr" and frame["row"] is not None:
                if frame["row"]["cells"]:
                    frame["rows"].append(frame["row"])
                frame["row"] = None
            elif tag_l not in _HTML_VOID_ELEMENTS and tag_l not in {"thead", "tbody", "tfoot"}:
                if frame["cell"] is not None:
                    frame["cell"]["html"].append(f"</{tag_l}>")
                else:
                    frame["orphan_html"].append(f"</{tag_l}>")
            return

        if tag_l not in _HTML_VOID_ELEMENTS:
            self._out.append(f"</{tag_l}>")

    def handle_data(self, data: str) -> None:
        escaped = _html.escape(data, quote=False)
        if self._table_stack:
            frame = self._table_stack[-1]
            if frame["cell"] is not None:
                frame["cell"]["html"].append(escaped)
                frame["cell"]["plain"].append(data)
            elif data.strip():
                frame["orphan_html"].append(escaped)
            return
        self._out.append(escaped)


def _enhance_email_html(raw_html: str) -> str:
    parser = _EmailHtmlEnhancer()
    parser.feed(raw_html)
    parser.close()
    return parser.get_html()


def email_dark_mode_css(rules: Dict[str, str], *, include_outlook: bool = True) -> str:
    """Apply the same palette to dark-mode media queries and Outlook's message wrapper."""
    media = []
    outlook = []
    for selectors, style in rules.items():
        media.append(f"{selectors}{{{style}}}")
        if not include_outlook:
            continue
        scoped = ",".join(
            f"[{attr}] {selector}"
            for attr in ("data-ogsc", "data-ogsb")
            for selector in selectors.split(",")
        )
        outlook.append(f"{scoped}{{{style}}}")
    return "@media (prefers-color-scheme: dark){" + "".join(media) + "}" + "".join(outlook)


def markdown_to_html_document(markdown_text: str) -> str:
    """
    Convert Markdown to a complete HTML document (for email, AstrBot, etc.).

    Uses markdown2 with table and code block support, wraps with responsive CSS
    AND email-client-safe inline styles + horizontal-scroll table wrappers so
    wide financial tables (e.g. 3000.62 / 1688.50) never wrap digits vertically
    on mobile mail clients (QQ Mail, NetEase, Apple Mail, Gmail, Outlook).

    Args:
        markdown_text: Raw Markdown content.

    Returns:
        Full HTML document string with DOCTYPE, viewport meta, head, and body.
    """
    raw_html = markdown2.markdown(
        markdown_text,
        extras=["tables", "fenced-code-blocks", "break-on-newline", "cuddled-lists"],
    )
    html_content = _enhance_email_html(raw_html)

    css_style = (
        f"body{{margin:0;padding:16px 10px;background:#f1f5f9;color:#1e293b;font-family:{_EMAIL_FONT_STACK};font-size:14px;line-height:1.6;-webkit-text-size-adjust:100%}}"
        ".dsa-report-card{max-width:740px;margin:0 auto;background:#fff;color:#1e293b;border:1px solid #e2e8f0;border-radius:10px;padding:20px 22px;box-sizing:border-box}"
        "h1{font-size:20px;line-height:1.35;font-weight:700;border-bottom:2px solid #2563eb;padding-bottom:6px;margin:0 0 12px}"
        "h2{font-size:17px;line-height:1.4;font-weight:700;border-bottom:1px solid #e2e8f0;padding-bottom:5px;margin:20px 0 10px}"
        "h3{font-size:15px;line-height:1.4;font-weight:600;border-left:3px solid #2563eb;padding-left:8px;margin:16px 0 8px}"
        "h4{font-size:14px;font-weight:600;margin:12px 0 6px}"
        "p{margin:0 0 10px;line-height:1.65}ul,ol{margin:4px 0 10px;padding-left:20px}li{margin:3px 0;line-height:1.6}"
        "strong{font-weight:600}a{color:#1d4ed8;text-decoration:none}"
        "blockquote{margin:10px 0;padding:8px 12px;background:#f8fafc;border-left:3px solid #2563eb;border-radius:0 6px 6px 0;font-size:13.5px}"
        f"code{{padding:2px 5px;font-size:88%;background:#f1f5f9;border-radius:4px;font-family:{_EMAIL_MONO_STACK}}}"
        f"pre{{margin:10px 0;padding:10px 12px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;overflow-x:auto;font-family:{_EMAIL_MONO_STACK};font-size:12.5px;line-height:1.45}}"
        "pre code{padding:0;background:none}hr{border:none;border-top:1px solid #e2e8f0;margin:16px 0}"
        ".dsa-table-wrap{width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;margin:12px 0;border:1px solid #e2e8f0;border-radius:8px;background:#fff}"
        ".dsa-table{border-collapse:collapse;table-layout:auto;font-size:13px;line-height:1.45;margin:0}"
        ".dsa-table-wide{width:max-content;min-width:100%}.dsa-table-narrow{width:100%}"
        ".dsa-table th{background:#f8fafc;font-weight:600;padding:7px 10px;border-bottom:1px solid #cbd5e1;text-align:left;white-space:nowrap;word-break:keep-all;overflow-wrap:normal}"
        ".dsa-table td{padding:7px 10px;border-bottom:1px solid #e2e8f0;text-align:left;font-variant-numeric:tabular-nums}"
        ".dsa-table tbody tr:nth-child(even) td{background:#f8fafc}.dsa-table tr:hover td{background:#f1f5f9}"
        "@media only screen and (max-width:600px){"
        "body{padding:8px 6px!important;font-size:14px!important}"
        ".dsa-report-card{padding:14px 12px!important;border-radius:6px!important}"
        "h1{font-size:18px!important}h2{font-size:16px!important}h3{font-size:15px!important}"
        ".dsa-table{font-size:12px!important}.dsa-table th,.dsa-table td{padding:6px 8px!important}}"
    )

    css_style += email_dark_mode_css({
        "body": "background:#0f172a;color:#f1f5f9",
        ".dsa-report-card,.dsa-table-wrap": "background:#1e293b;color:#f1f5f9;border-color:#475569",
        "blockquote,pre,code,.dsa-table th,.dsa-table tbody tr:nth-child(even) td,.dsa-table tr:hover td":
            "background:#334155;color:#f1f5f9",
        "a": "color:#93c5fd",
    })

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>{css_style}</style>
</head>
<body style="margin:0;padding:16px 10px;font-family:{_EMAIL_FONT_STACK};font-size:14px;line-height:1.6;-webkit-text-size-adjust:100%;">
<div class="dsa-report-card" style="max-width:740px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;padding:20px 22px;box-sizing:border-box;">
{html_content}
</div>
</body>
</html>"""


def markdown_to_plain_text(markdown_text: str) -> str:
    """
    将 Markdown 转换为纯文本
    
    移除 Markdown 格式标记，保留可读性
    """
    text = markdown_text

    # 移除 Markdown reference definitions（例如隐藏元数据标记）
    text = strip_markdown_reference_definitions(text)

    # 先将 Markdown 管道表格压平为可读键值条目，避免残余竖线杂乱
    text = markdown_tables_to_key_value_rows(text, bullet="•")

    # 展开 Markdown 链接与图片，避免纯文本端裸露 [文本](url)
    text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)

    # 移除行内反引号 `code` -> code
    text = re.sub(r'`([^`]+)`', r'\1', text)

    # 移除标题标记 # ## ###
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
    
    # 移除加粗 **text** -> text
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    
    # 移除斜体 *text* -> text
    text = re.sub(r'\*(.+?)\*', r'\1', text)
    
    # 移除引用 > text -> text
    text = re.sub(r'^>\s+', '', text, flags=re.MULTILINE)
    
    # 移除列表标记 - item -> item
    text = re.sub(r'^[-*]\s+', '• ', text, flags=re.MULTILINE)
    
    # 移除分隔线 ---
    text = re.sub(r'^---+$', '────────', text, flags=re.MULTILINE)
    
    # 移除表格语法 |---|---|
    text = re.sub(r'\|[-:]+\|[-:|\s]+\|', '', text)
    text = re.sub(r'^\|(.+)\|$', r'\1', text, flags=re.MULTILINE)
    
    # 清理多余空行
    text = re.sub(r'\n{3,}', '\n\n', text)
    
    return text.strip()


def strip_hidden_markdown_metadata(markdown_text: str) -> str:
    """Strip hidden internal Markdown metadata lines while preserving normal refs."""

    return HIDDEN_MARKDOWN_METADATA_RE.sub("", markdown_text)


def strip_markdown_reference_definitions(markdown_text: str) -> str:
    """Strip Markdown reference-definition lines while preserving the rest."""

    return re.sub(r'^\[[^\]]+\]:\s+.*$', '', markdown_text, flags=re.MULTILINE)


def _bytes(s: str) -> int:
    return len(s.encode('utf-8'))


def utf8_len(s: str) -> int:
    """Return the number of UTF-8 bytes used by ``s``."""

    return len(s.encode("utf-8"))


def utf16_len(s: str) -> int:
    """Return the number of UTF-16 code units used by ``s``.

    Telegram's 4096-character message limit is effectively counted in UTF-16
    units, so astral-plane characters such as emoji consume two units.
    """

    return len(s.encode("utf-16-le")) // 2


def _custom_unit_to_index(text: str, budget: int, len_fn: Callable[[str], int]) -> int:
    """Map a custom-unit budget to the largest safe Python string index."""

    if len_fn(text) <= budget:
        return len(text)
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len_fn(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _has_unclosed_inline_code(text: str) -> bool:
    """Return whether ``text`` ends inside a single-backtick inline code span."""

    escaped = False
    count = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and not escaped:
            escaped = True
            i += 1
            continue
        if ch == "`" and not escaped:
            # Triple backticks are handled as fenced code by the caller; skip
            # them here so fence delimiters do not look like inline spans.
            if text[i:i + 3] == "```":
                i += 3
                escaped = False
                continue
            count += 1
        escaped = False
        i += 1
    return count % 2 == 1


def _last_unclosed_markdown_link_start(text: str) -> int:
    """Return the start index of an inline Markdown link split in progress."""

    last_open_paren = text.rfind("](")
    last_close_paren = text.rfind(")")
    if last_open_paren > last_close_paren:
        label_start = text.rfind("[", 0, last_open_paren)
        return label_start if label_start >= 0 else last_open_paren

    last_open_bracket = text.rfind("[")
    last_close_bracket = text.rfind("]")
    if last_open_bracket > last_close_bracket:
        return last_open_bracket

    return -1


def chunk_markdown_preserving_blocks(
    content: str,
    max_units: int,
    *,
    len_fn: Optional[Callable[[str], int]] = None,
    add_page_marker: bool = False,
) -> List[str]:
    """Split Markdown while preserving common formatting boundaries.

    The splitter is intentionally conservative and does not alter report
    semantics.  If a split lands inside a fenced code block, the current chunk is
    closed and the next chunk reopens the same fence language.  It also avoids
    splitting inside inline code spans and Markdown links, and supports custom
    length functions such as :func:`utf16_len`.
    """

    measure = len_fn or len
    if max_units < MIN_MAX_WORDS:
        raise ValueError(f"max_units={max_units} < {MIN_MAX_WORDS}, 可能陷入无限递归。")
    if measure(content) <= max_units:
        return [content]

    marker_reserve = measure(_page_marker(9998, 9998)) if add_page_marker else 0
    indicator_reserve = measure("\n\n(9999/9999)")
    fence_close = "\n```"
    chunks: List[str] = []
    remaining = content
    carry_lang: Optional[str] = None

    while remaining:
        prefix = f"```{carry_lang}\n" if carry_lang is not None else ""
        headroom = max_units - marker_reserve - indicator_reserve - measure(prefix) - measure(fence_close)
        if headroom < MIN_MAX_WORDS:
            headroom = max(MIN_MAX_WORDS, max_units - marker_reserve - indicator_reserve - measure(prefix))
        if headroom <= 0:
            raise ValueError("max_units is too small for markdown-preserving chunking")

        if measure(prefix) + measure(remaining) <= max_units - marker_reserve - indicator_reserve:
            chunks.append(prefix + remaining)
            break

        cp_limit = (
            _custom_unit_to_index(remaining, headroom, measure)
            if measure is not len else min(headroom, len(remaining))
        )
        region = remaining[:cp_limit]
        split_at = region.rfind("\n\n")
        if split_at < cp_limit // 2:
            split_at = region.rfind("\n")
        if split_at < cp_limit // 2:
            split_at = region.rfind(" ")
        if split_at < 1:
            split_at = cp_limit

        candidate = remaining[:split_at]
        unsafe_start = len(candidate)
        if _has_unclosed_inline_code(candidate):
            last_tick = candidate.rfind("`")
            if last_tick >= 0:
                unsafe_start = min(unsafe_start, last_tick)

        link_start = _last_unclosed_markdown_link_start(candidate)
        if link_start >= 0:
            unsafe_start = min(unsafe_start, link_start)

        if unsafe_start < len(candidate):
            safe_split = max(candidate.rfind(" ", 0, unsafe_start), candidate.rfind("\n", 0, unsafe_start))
            if safe_split > 0:
                split_at = safe_split

        chunk_body = remaining[:split_at].rstrip()
        in_code = carry_lang is not None
        lang = carry_lang or ""
        for line in chunk_body.split("\n"):
            stripped = line.strip()
            if stripped.startswith("```"):
                if in_code:
                    in_code = False
                    lang = ""
                else:
                    in_code = True
                    tag = stripped[3:].strip()
                    lang = tag.split()[0] if tag else ""

        next_remaining = remaining[split_at:]
        if next_remaining.startswith("\n"):
            next_remaining = next_remaining[1:]
        elif not in_code and next_remaining.startswith(" "):
            line_start = remaining.rfind("\n", 0, split_at) + 1
            if remaining[line_start:split_at].strip(" \t"):
                next_remaining = next_remaining[1:]
        remaining = next_remaining
        full_chunk = prefix + chunk_body

        if in_code:
            full_chunk += fence_close
            carry_lang = lang
        else:
            carry_lang = None

        chunks.append(full_chunk)

    if len(chunks) > 1:
        total = len(chunks)
        for i, chunk in enumerate(chunks):
            suffix = f"\n\n({i + 1}/{total})"
            if add_page_marker:
                suffix += _page_marker(i, total)
            chunks[i] = chunk + suffix
    elif add_page_marker:
        chunks[0] = chunks[0] + _page_marker(0, 1)
    return chunks


def _is_markdown_table_separator(row: str) -> bool:
    return bool(re.match(r'^\s*\|?\s*[:-]+\s*(\|\s*[:-]+\s*)+\|?\s*$', row))


def _split_unescaped_pipes(text: str) -> List[str]:
    """Split a stripped GFM table row on unescaped pipes and unescape \\| within cells."""
    cells: List[str] = []
    current: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == '\\':
            run = 1
            while i + run < n and text[i + run] == '\\':
                run += 1
            if i + run < n and text[i + run] == '|':
                if run % 2 == 1:
                    current.append('\\' * (run // 2) + '|')
                    i += run + 1
                    continue
                current.append('\\' * (run // 2))
                cells.append(''.join(current))
                current = []
                i += run + 1
                continue
            current.append(text[i:i + run])
            i += run
            continue
        if text[i] == '|':
            cells.append(''.join(current))
            current = []
            i += 1
            continue
        current.append(text[i])
        i += 1
    cells.append(''.join(current))
    return cells


def _parse_markdown_table_row(row: str) -> List[str]:
    stripped = row.strip()
    if stripped.startswith('|'):
        stripped = stripped[1:]
    if stripped.endswith('|'):
        backslashes = 0
        idx = len(stripped) - 2
        while idx >= 0 and stripped[idx] == '\\':
            backslashes += 1
            idx -= 1
        if backslashes % 2 == 0:
            stripped = stripped[:-1]
    return [c.strip() for c in _split_unescaped_pipes(stripped)]


def _strip_inline_markdown(text: str) -> str:
    text = text.strip()
    text = re.sub(r'^\*\*(.+)\*\*$', r'\1', text)
    text = re.sub(r'^\*(.+)\*$', r'\1', text)
    text = text.replace("**", "")
    return text.strip()


def _format_two_column_table_row(header: List[str], row: List[str]) -> str:
    key = _strip_inline_markdown(row[0]) if row else ""
    value = _strip_inline_markdown(row[1]) if len(row) > 1 else ""
    value_header = _strip_inline_markdown(header[1]) if len(header) > 1 else ""

    if not value:
        return key
    if value.upper() == "N/A" and value_header in {"类型", "Type"}:
        return key
    return f"{key}：{value}"


def _flush_table_as_key_value_rows(
    buffer: List[str],
    output: List[str],
    *,
    bullet: str,
    group_wide_rows: bool = False,
) -> None:
    if not buffer:
        return

    # Only treat buffered pipe-prefixed lines as a Markdown table when an explicit
    # separator row (e.g. | --- | --- |) is present; otherwise preserve verbatim.
    if len(buffer) < 2 or not any(_is_markdown_table_separator(raw) for raw in buffer):
        output.extend(buffer)
        return

    rows = []
    for raw in buffer:
        if _is_markdown_table_separator(raw):
            continue
        parsed = _parse_markdown_table_row(raw)
        if parsed:
            rows.append(parsed)

    if len(rows) < 2:
        output.extend(buffer)
        return

    header = rows[0]
    data_rows = rows[1:] if len(rows) > 1 else []
    clean_headers = [_strip_inline_markdown(h) or f"列{i + 1}" for i, h in enumerate(header)]

    for row in data_rows:
        if len(row) < len(header):
            row = row + [""] * (len(header) - len(row))
        if len(header) == 2 and len(row) >= 2:
            output.append(f"{bullet} {_format_two_column_table_row(header, row)}")
            continue

        if len(header) >= 4:
            # Render wide tables (4+ cols, e.g. 8-col indices / 10-col OHLCV) as
            # compact tmuxbot-style micro-cards instead of a 250-char pipe wall.
            first_cell = _strip_inline_markdown(row[0]) if row else ""
            use_title_header = (
                len(data_rows) >= 2
                and bool(first_cell)
                and not _is_numeric_like_cell(first_cell)
            )
            start_idx = 1 if use_title_header else 0
            metric_items: List[str] = []
            for idx in range(start_idx, len(row)):
                val = _strip_inline_markdown(row[idx])
                if not val:
                    continue
                key = clean_headers[idx] if idx < len(clean_headers) else f"列{idx + 1}"
                metric_items.append(f"{key} {val}")

            groups = [metric_items[i:i + 4] for i in range(0, len(metric_items), 4)]
            record_lines: List[str] = []
            if use_title_header:
                record_lines.append(f"{bullet} **{first_cell}**")
                for grp in groups:
                    record_lines.append("  " + " · ".join(grp))
            elif groups:
                record_lines.append(f"{bullet} " + " · ".join(groups[0]))
                for grp in groups[1:]:
                    record_lines.append("  " + " · ".join(grp))
            if record_lines:
                if group_wide_rows:
                    output.append("\n".join(record_lines))
                else:
                    output.extend(record_lines)
            continue

        pairs = []
        for idx, cell in enumerate(row):
            key = clean_headers[idx] if idx < len(clean_headers) else f"列{idx + 1}"
            pairs.append(f"{key}：{_strip_inline_markdown(cell)}")
        output.append(f"{bullet} {' | '.join(pairs)}")


def _protect_fenced_code_blocks(content: str) -> tuple[str, List[str]]:
    blocks: List[str] = []

    def _replace(match: re.Match) -> str:
        blocks.append(match.group(0))
        return FENCED_CODE_BLOCK_PLACEHOLDER.format(len(blocks) - 1)

    return FENCED_CODE_BLOCK_RE.sub(_replace, content), blocks


def _restore_fenced_code_blocks(content: str, blocks: List[str]) -> str:
    restored = content
    for idx, block in enumerate(blocks):
        restored = restored.replace(FENCED_CODE_BLOCK_PLACEHOLDER.format(idx), block)
    return restored


def _transform_outside_fenced_code_blocks(content: str, transform: Callable[[str], str]) -> str:
    protected, blocks = _protect_fenced_code_blocks(content)
    return _restore_fenced_code_blocks(transform(protected), blocks)


def _markdown_tables_to_key_value_rows_unprotected(content: str, *, bullet: str) -> str:
    """Convert pipe tables to compact key-value rows for chat clients."""
    if "|" not in content:
        return content

    lines: List[str] = []
    table_buffer: List[str] = []

    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        if line.strip().startswith('|'):
            table_buffer.append(line)
            continue

        if table_buffer:
            _flush_table_as_key_value_rows(table_buffer, lines, bullet=bullet)
            table_buffer = []

        lines.append(line)

    if table_buffer:
        _flush_table_as_key_value_rows(table_buffer, lines, bullet=bullet)

    return "\n".join(lines).strip()


def markdown_tables_to_key_value_rows(content: str, *, bullet: str = "•") -> str:
    """Convert pipe tables to compact key-value rows outside fenced code blocks."""

    return _transform_outside_fenced_code_blocks(
        content,
        lambda text: _markdown_tables_to_key_value_rows_unprotected(text, bullet=bullet),
    ).strip()


_REDUNDANT_INDEX_TABLE_RE = re.compile(r"^(?:指数|主要指数|index|지수)$", re.IGNORECASE)
_REDUNDANT_BOARD_RANK_RE = re.compile(r"^(?:排名|rank|순위)$", re.IGNORECASE)
_REDUNDANT_BOARD_COL_RE = re.compile(
    r"(?:题材|板块|行业|概念|sector|concept|theme|테마|업종)", re.IGNORECASE
)
_INDEX_CLOSE_COL_RE = re.compile(
    r"^(?:最新|收盘|收盘点位|当前|点位|last|close|price|종가|현재가)$", re.IGNORECASE
)
_INDEX_CHANGE_COL_RE = re.compile(
    r"^(?:涨跌幅|涨跌|change(?:\s*%)?|pct|등락률)$", re.IGNORECASE
)
_INDEX_AMPLITUDE_COL_RE = re.compile(r"^(?:振幅|amplitude|진폭)$", re.IGNORECASE)
_INDEX_TURNOVER_COL_RE = re.compile(
    r"^(?:成交额|turnover|거래대금)(?:\s*[\(（].*[\)）])?$", re.IGNORECASE
)
_PCT_TOKEN_RE = re.compile(r"([+-]?\d+(?:\.\d+)?%)")
_PLACEHOLDER_CELL_VALUES = frozenset(
    {"", "-", "--", "—", "–", "n/a", "na", "none", "null", "暂无"}
)
_AMPLITUDE_METRIC_LABELS = frozenset({"振幅", "amplitude", "진폭"})
_TURNOVER_METRIC_LABELS = frozenset({"成交额", "turnover", "거래대금"})


def _norm_market_label(text: str) -> str:
    return re.sub(r"\s+", " ", _strip_inline_markdown(text or "")).strip().lower()


def _is_placeholder_cell(text: str) -> bool:
    return _strip_inline_markdown(text or "").strip().lower() in _PLACEHOLDER_CELL_VALUES


def _extract_pct_token(text: str) -> str:
    match = _PCT_TOKEN_RE.search(_strip_inline_markdown(text or ""))
    return match.group(1) if match else ""


def _parse_table_data_rows(table_lines: List[str], num_cols: int) -> List[List[str]]:
    rows: List[List[str]] = []
    for raw in table_lines[2:]:
        if _is_markdown_table_separator(raw):
            continue
        cells = _parse_markdown_table_row(raw)
        if not cells:
            continue
        if len(cells) < num_cols:
            cells = cells + [""] * (num_cols - len(cells))
        rows.append(cells)
    return rows


def _index_coverage_map(structured_indices: Any) -> Dict[str, tuple[bool, bool]]:
    coverage: Dict[str, tuple[bool, bool]] = {}
    for idx in structured_indices or ():
        name = _norm_market_label(
            idx.get("name", "") if isinstance(idx, dict) else getattr(idx, "name", "")
        )
        if not name:
            continue
        extras = idx.get("extras", ()) if isinstance(idx, dict) else (getattr(idx, "extras", ()) or ())
        has_amp = False
        has_turn = False
        for metric in extras:
            label = (
                metric.get("label", "") if isinstance(metric, dict) else getattr(metric, "label", "")
            )
            value = (
                metric.get("value", "") if isinstance(metric, dict) else getattr(metric, "value", "")
            )
            if not str(value or "").strip():
                continue
            norm_lbl = str(label or "").strip().lower()
            if norm_lbl in _AMPLITUDE_METRIC_LABELS:
                has_amp = True
            elif norm_lbl in _TURNOVER_METRIC_LABELS:
                has_turn = True
        prev_amp, prev_turn = coverage.get(name, (False, False))
        coverage[name] = (prev_amp or has_amp, prev_turn or has_turn)
    return coverage


def _board_coverage_sets(structured_boards: Any) -> tuple[set[str], set[tuple[str, str]]]:
    names: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for board in structured_boards or ():
        name = _norm_market_label(
            board.get("name", "") if isinstance(board, dict) else getattr(board, "name", "")
        )
        if not name:
            continue
        names.add(name)
        pct = _extract_pct_token(
            board.get("change_pct", "") if isinstance(board, dict) else getattr(board, "change_pct", "")
        )
        if pct:
            pairs.add((name, pct))
    return names, pairs


def _is_redundant_market_table(
    table_lines: List[str],
    *,
    has_structured_indices: bool,
    has_structured_boards: bool,
    structured_indices: Optional[Any] = None,
    structured_boards: Optional[Any] = None,
) -> bool:
    if len(table_lines) < 2 or not _is_markdown_table_separator(table_lines[1]):
        return False
    headers = [_strip_inline_markdown(c).strip() for c in _parse_markdown_table_row(table_lines[0])]
    if not headers:
        return False
    first = headers[0]

    if has_structured_indices and _REDUNDANT_INDEX_TABLE_RE.match(first):
        data_rows = _parse_table_data_rows(table_lines, len(headers))
        if not data_rows:
            return False
        amp_cols: List[int] = []
        turn_cols: List[int] = []
        extra_cols: List[int] = []
        for col_idx, header in enumerate(headers[1:], start=1):
            if _INDEX_CLOSE_COL_RE.match(header) or _INDEX_CHANGE_COL_RE.match(header):
                continue
            if _INDEX_AMPLITUDE_COL_RE.match(header):
                amp_cols.append(col_idx)
            elif _INDEX_TURNOVER_COL_RE.match(header):
                turn_cols.append(col_idx)
            else:
                extra_cols.append(col_idx)

        # Never drop an index table containing non-empty extra columns (e.g. Open/High/Low).
        for row in data_rows:
            if any(not _is_placeholder_cell(row[c]) for c in extra_cols):
                return False

        if structured_indices is not None:
            coverage = _index_coverage_map(structured_indices)
            for row in data_rows:
                row_name = _norm_market_label(row[0])
                if not row_name or row_name not in coverage:
                    return False
                has_amp, has_turn = coverage[row_name]
                if not has_amp and any(not _is_placeholder_cell(row[c]) for c in amp_cols):
                    return False
                if not has_turn and any(not _is_placeholder_cell(row[c]) for c in turn_cols):
                    return False
        return True

    if has_structured_boards and _REDUNDANT_BOARD_RANK_RE.match(first):
        board_col_idx = next(
            (idx for idx, h in enumerate(headers[1:], start=1) if _REDUNDANT_BOARD_COL_RE.search(h)),
            None,
        )
        if board_col_idx is None:
            return False
        data_rows = _parse_table_data_rows(table_lines, len(headers))
        if not data_rows:
            return False
        change_cols: List[int] = []
        extra_cols = []
        for col_idx, header in enumerate(headers[1:], start=1):
            if col_idx == board_col_idx:
                continue
            if _INDEX_CHANGE_COL_RE.match(header):
                change_cols.append(col_idx)
            else:
                extra_cols.append(col_idx)

        for row in data_rows:
            if any(not _is_placeholder_cell(row[c]) for c in extra_cols):
                return False

        if structured_boards is not None:
            covered_names, covered_pairs = _board_coverage_sets(structured_boards)
            for row in data_rows:
                board_name = _norm_market_label(row[board_col_idx])
                if not board_name or board_name not in covered_names:
                    return False
                for chg_idx in change_cols:
                    pct = _extract_pct_token(row[chg_idx])
                    if pct and (board_name, pct) not in covered_pairs:
                        return False
        return True

    return False


def extract_market_review_summary_lines(
    markdown_text: str,
    *,
    skip_title: str = "",
    has_structured_indices: bool = False,
    has_structured_boards: bool = False,
    structured_indices: Optional[Any] = None,
    structured_boards: Optional[Any] = None,
    unwrap_links: bool = True,
    strip_bold: bool = True,
) -> List[str]:
    """Extract 100% of market-review commentary and non-redundant tables losslessly.

    Tables already rendered structurally with full field coverage (major indices
    / top-5 theme rankings) and their immediately preceding empty headings are
    omitted to avoid duplication; tables containing additional non-empty columns
    (such as Open/High/Low or foreign-currency turnover) or unrendered boards
    are preserved and flattened via ``markdown_tables_to_key_value_rows`` with
    zero line-count truncation.
    """
    raw_lines = [ln.strip() for ln in (markdown_text or "").splitlines()]
    norm_skip = re.sub(r"\s+", "", skip_title or "")
    out: List[str] = []
    i = 0
    n = len(raw_lines)
    pending_heading: Optional[str] = None

    def _clean_line(raw: str) -> str:
        s = re.sub(r"^#{1,6}\s+", "", raw)
        s = re.sub(r"^>\s*", "", s)
        s = re.sub(r"^[-*]\s+", "• ", s)
        if unwrap_links:
            s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        if strip_bold:
            s = s.replace("**", "").replace("__", "")
        return s.strip()

    def _emit(text: str) -> None:
        if not text:
            return
        if norm_skip and norm_skip in re.sub(r"\s+", "", text):
            return
        out.append(text)

    while i < n:
        s = raw_lines[i]
        if not s or re.match(r"^-{3,}$", s):
            i += 1
            continue

        # Collect contiguous pipe-table block
        if s.startswith("|"):
            tbl: List[str] = []
            while i < n and raw_lines[i].startswith("|"):
                tbl.append(raw_lines[i])
                i += 1
            if _is_redundant_market_table(
                tbl,
                has_structured_indices=has_structured_indices,
                has_structured_boards=has_structured_boards,
                structured_indices=structured_indices,
                structured_boards=structured_boards,
            ):
                # Drop orphaned heading that only introduced this redundant table
                pending_heading = None
                continue
            if pending_heading:
                _emit(pending_heading)
                pending_heading = None
            flattened = markdown_tables_to_key_value_rows("\n".join(tbl), bullet="•")
            for fl in flattened.splitlines():
                cleaned = _clean_line(fl)
                if cleaned:
                    _emit(cleaned)
            continue

        if re.match(r"^#{1,6}\s+", s):
            cleaned_h = _clean_line(s)
            if cleaned_h and not (norm_skip and norm_skip in re.sub(r"\s+", "", cleaned_h)):
                pending_heading = cleaned_h
            else:
                pending_heading = None
            i += 1
            continue

        if pending_heading:
            _emit(pending_heading)
            pending_heading = None
        _emit(_clean_line(s))
        i += 1

    return out


def _chunk_by_max_bytes(content: str, max_bytes: int) -> List[str]:
    if _bytes(content) <= max_bytes:
        return [content]
    if max_bytes < MIN_MAX_BYTES:
        raise ValueError(f"max_bytes={max_bytes} < {MIN_MAX_BYTES}, 可能陷入无限递归。")
    
    sections: List[str] = []
    suffix = TRUNCATION_SUFFIX
    effective_max_bytes = max_bytes - _bytes(suffix)
    if effective_max_bytes <= 0:
        effective_max_bytes = max_bytes
        suffix = ""
        
    while True:
        chunk, content = slice_at_max_bytes(content, effective_max_bytes)
        if content.strip() != "":
            sections.append(chunk + suffix)
        else:
            # 最后一段了，直接添加并离开循环
            sections.append(chunk)
            break
    return sections


def chunk_content_by_max_bytes(content: str, max_bytes: int, add_page_marker: bool = False) -> List[str]:
    """
    按字节数智能分割消息内容
    
    Args:
        content: 完整消息内容
        max_bytes: 单条消息最大字节数
        add_page_marker: 是否添加分页标记
        
    Returns:
        分割后的区块列表
    """
    def _chunk(content: str, max_bytes: int) -> List[str]:
        # 优先按分隔线/标题分割，保证分页自然
        if max_bytes < MIN_MAX_BYTES:
            raise ValueError(f"max_bytes={max_bytes} < {MIN_MAX_BYTES}, 可能陷入无限递归。")
        
        if _bytes(content) <= max_bytes:
            return [content]
        
        sections, separator = _chunk_by_separators(content)
        if separator == "" and len(sections) == 1:
            # 无法智能分割，则强制按字数分割
            return _chunk_by_max_bytes(content, max_bytes)
        
        chunks: List[str] = []
        current_chunk: List[str] = []
        current_bytes = 0
        separator_bytes = _bytes(separator) if separator else 0
        effective_max_bytes = max_bytes - separator_bytes

        for section in sections:
            section += separator
            section_bytes = _bytes(section)
            
            # 如果单个 section 就超长，需要强制截断
            if section_bytes > effective_max_bytes:
                # 先保存当前积累的内容
                if current_chunk:
                    chunks.append("".join(current_chunk))
                    current_chunk = []
                    current_bytes = 0

                # 强制按字节截断，避免整段被截断丢失
                section_chunks = _chunk(
                    section[:-separator_bytes], effective_max_bytes
                )
                section_chunks[-1] = section_chunks[-1] + separator
                chunks.extend(section_chunks)
                continue

            # 检查加入后是否超长
            if current_bytes + section_bytes > effective_max_bytes:
                # 保存当前块，开始新块
                if current_chunk:
                    chunks.append("".join(current_chunk))
                current_chunk = [section]
                current_bytes = section_bytes
            else:
                current_chunk.append(section)
                current_bytes += section_bytes
                
        # 添加最后一块
        if current_chunk:
            chunks.append("".join(current_chunk))
            
        # 移除最后一个块的分割符
        if (chunks and 
            len(chunks[-1]) > separator_bytes and 
            chunks[-1][-separator_bytes:] == separator
        ):
            chunks[-1] = chunks[-1][:-separator_bytes]
        
        return chunks
    
    if add_page_marker:
        max_bytes = max_bytes - PAGE_MARKER_SAFE_BYTES
    
    chunks = _chunk(content, max_bytes)
    if add_page_marker:
        total_chunks = len(chunks)
        for i, chunk in enumerate(chunks):
            chunks[i] = chunk + _page_marker(i, total_chunks)
    return chunks


def slice_at_max_bytes(text: str, max_bytes: int) -> tuple[str, str]:
    """
    按字节数截断字符串，确保不会在多字节字符中间截断

    Args:
        text: 要截断的字符串
        max_bytes: 最大字节数

    Returns:
        (截断后的字符串, 剩余未截断内容)
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, ""

    # 从最大字节数开始向前查找，找到完整的 UTF-8 字符边界
    truncated = encoded[:max_bytes]
    while truncated and (truncated[-1] & 0xC0) == 0x80:
        truncated = truncated[:-1]

    truncated = truncated.decode('utf-8', errors='ignore')
    return truncated, text[len(truncated):]


def _parse_commonmark_fence_line(line: str) -> Tuple[str, int, bool]:
    """Return ``(fence_char, fence_len, is_closing)`` for a CommonMark fence line.

    Matches 0-3 leading ASCII spaces followed by 3+ backticks or 3+ tildes.
    Backtick opening fences cannot contain backticks in their info string.
    Closing fences allow only optional spaces/tabs after the fence run.
    Returns ``("", 0, False)`` when ``line`` is not a fence line.
    """
    lead = len(line) - len(line.lstrip(" "))
    if lead > 3 or lead >= len(line):
        return "", 0, False
    ch = line[lead]
    if ch not in ("`", "~"):
        return "", 0, False
    rest = line[lead:]
    fence_len = len(rest) - len(rest.lstrip(ch))
    if fence_len < 3:
        return "", 0, False
    info = rest[fence_len:]
    if ch == "`" and "`" in info:
        return "", 0, False
    is_closing = not info.strip(" \t")
    return ch, fence_len, is_closing


@dataclass(frozen=True)
class FeishuMarkdownNode:
    """Hierarchical section/block node over formatted Feishu Markdown."""

    sep: str
    text: str
    children: Tuple["FeishuMarkdownNode", ...] = ()


def _format_feishu_markdown_tagged_entries_unprotected(
    raw_lines: List[str],
    *,
    group_wide_rows: bool = False,
) -> List[Tuple[str, str, int]]:
    tagged: List[Tuple[str, str, int]] = []
    table_buffer: List[str] = []
    para_line_count = 0
    first_para_tag_idx: Optional[int] = None

    def _reset_para() -> None:
        nonlocal para_line_count, first_para_tag_idx
        para_line_count = 0
        first_para_tag_idx = None

    def _flush_table() -> None:
        nonlocal table_buffer
        if not table_buffer:
            return
        table_entries: List[str] = []
        _flush_table_as_key_value_rows(
            table_buffer, table_entries, bullet="•", group_wide_rows=group_wide_rows,
        )
        for item in table_entries:
            tagged.append((item, "leaf", 0))
        table_buffer = []
        _reset_para()

    for raw_line in raw_lines:
        line = raw_line.rstrip()
        stripped = line.strip()

        # 处理表格行
        if stripped.startswith('|'):
            table_buffer.append(line)
            _reset_para()
            continue

        # 刷新表格缓冲区
        _flush_table()

        if not stripped:
            tagged.append(("", "leaf", 0))
            _reset_para()
            continue

        # Setext H1 ('===') and Setext H2 ('---' directly underlining a single-line title)
        # bind the title + underline as a heading node in format_feishu_markdown_tree()
        # while keeping format_feishu_markdown() text output byte-for-byte unchanged.
        if (
            first_para_tag_idx is not None
            and para_line_count >= 1
            and re.match(r"^ {0,3}={2,}\s*$", line)
            and len(tagged[first_para_tag_idx][0]) <= 200
        ):
            tagged[first_para_tag_idx] = (tagged[first_para_tag_idx][0], "heading", 2)
            tagged.append((line, "setext_underline", 2))
            _reset_para()
            continue
        if (
            first_para_tag_idx is not None
            and para_line_count == 1
            and re.match(r"^ {0,3}-{3,}\s*$", line)
            and len(tagged[first_para_tag_idx][0]) <= 120
        ):
            tagged[first_para_tag_idx] = (tagged[first_para_tag_idx][0], "heading", 4)
            underline_text = "────────" if stripped == "---" else line
            tagged.append((underline_text, "setext_underline", 4))
            _reset_para()
            continue

        heading_match = re.match(r'^(#{1,6})\s+', line)
        # 转换标题（# -> 1, ## -> 3, ### -> 5, #### -> 6, ##### -> 7, ###### -> 8;
        # Setext === -> 2 and Setext --- -> 4 sit immediately below same-level ATX)
        if heading_match:
            title = line[heading_match.end():].strip()
            if title:
                raw_lvl = len(heading_match.group(1))
                atx_rank = 1 if raw_lvl == 1 else (3 if raw_lvl == 2 else raw_lvl + 2)
                tagged.append((f"**{title}**", "heading", atx_rank))
            else:
                tagged.append(("", "leaf", 0))
            _reset_para()
        # 转换引用块
        elif line.startswith('> '):
            quote = line[2:].strip()
            tagged.append((f"💬 {quote}" if quote else "", "leaf", 0))
            _reset_para()
        elif stripped.startswith('>'):
            tagged.append((line, "leaf", 0))
            _reset_para()
        # 转换分隔线
        elif stripped in ('---', '────────'):
            tagged.append(('────────', "divider", 0))
            _reset_para()
        # 转换列表项
        elif line.startswith('- '):
            tagged.append((f"• {line[2:].strip()}", "leaf", 0))
            _reset_para()
        elif (
            re.match(r"^ {0,3}(?:[*+•]\s|\d+[.)]\s)", line)
            or (len(line) - len(line.lstrip(" ")) >= 4)
            or line.startswith("\t")
            or re.match(r"^\*[^*].*\*$", stripped)
        ):
            tagged.append((line, "leaf", 0))
            _reset_para()
        else:
            para_line_count += 1
            if para_line_count == 1:
                first_para_tag_idx = len(tagged)
            tagged.append((line, "leaf", 0))

    # 处理末尾的表格
    _flush_table()

    return tagged


def _format_feishu_markdown_entries_unprotected(
    raw_lines: List[str],
    *,
    group_wide_rows: bool = False,
) -> List[str]:
    return [
        entry
        for entry, _kind, _lvl in _format_feishu_markdown_tagged_entries_unprotected(
            raw_lines, group_wide_rows=group_wide_rows,
        )
    ]


def _format_feishu_markdown_unprotected(content: str) -> str:
    return "\n".join(_format_feishu_markdown_entries_unprotected(content.splitlines())).strip()


def _format_feishu_markdown_tagged_blocks(content: str) -> List[Tuple[str, str, str, int]]:
    """Format Feishu Markdown into ``(sep, block, kind, heading_level)`` items."""
    raw_lines = content.splitlines()
    n = len(raw_lines)
    if n == 0:
        return []

    parsed = [_parse_commonmark_fence_line(line) for line in raw_lines]
    # Suffix maxima of closing-fence lengths let us test in O(1) whether an
    # opening fence has a matching closer ahead, avoiding quadratic scans on
    # repeated unclosed fences.
    max_close_bt = [0] * (n + 1)
    max_close_tilde = [0] * (n + 1)
    for idx in range(n - 1, -1, -1):
        ch, fence_len, is_closing = parsed[idx]
        max_close_bt[idx] = max(max_close_bt[idx + 1], fence_len if is_closing and ch == "`" else 0)
        max_close_tilde[idx] = max(
            max_close_tilde[idx + 1], fence_len if is_closing and ch == "~" else 0
        )

    entries: List[Tuple[str, str, int]] = []
    plain_lines: List[str] = []
    idx = 0
    while idx < n:
        ch, fence_len, _ = parsed[idx]
        if ch:
            max_ahead = max_close_bt[idx + 1] if ch == "`" else max_close_tilde[idx + 1]
            if max_ahead >= fence_len:
                close_idx = idx + 1
                while close_idx < n:
                    c_ch, c_len, c_closing = parsed[close_idx]
                    if c_closing and c_ch == ch and c_len >= fence_len:
                        break
                    close_idx += 1
                if plain_lines:
                    entries.extend(
                        _format_feishu_markdown_tagged_entries_unprotected(
                            plain_lines, group_wide_rows=True,
                        )
                    )
                    plain_lines = []
                entries.append(("\n".join(raw_lines[idx : close_idx + 1]), "leaf", 0))
                idx = close_idx + 1
                continue
        plain_lines.append(raw_lines[idx])
        idx += 1

    if plain_lines:
        entries.extend(
            _format_feishu_markdown_tagged_entries_unprotected(plain_lines, group_wide_rows=True)
        )

    # Trim outer whitespace identically to format_feishu_markdown().strip().
    start = 0
    end = len(entries)
    while start < end and not entries[start][0].strip():
        start += 1
    while end > start and not entries[end - 1][0].strip():
        end -= 1
    if start >= end:
        return []

    trimmed = list(entries[start:end])
    trimmed[0] = (trimmed[0][0].lstrip(), trimmed[0][1], trimmed[0][2])
    trimmed[-1] = (trimmed[-1][0].rstrip(), trimmed[-1][1], trimmed[-1][2])

    items: List[Tuple[str, str, str, int]] = []
    pending_sep = ""
    for entry, kind, lvl in trimmed:
        if not entry:
            if items:
                pending_sep += "\n"
            continue
        sep = (pending_sep + "\n") if items else ""
        items.append((sep, entry, kind, lvl))
        pending_sep = ""
    return items


def format_feishu_markdown_blocks(content: str) -> List[Tuple[str, str]]:
    """Format Feishu Markdown and return atomic ``(separator, block)`` units.

    Uses a single-pass O(n) CommonMark fence scanner (no regex backtracking or
    placeholder substitution) and formatter-native wide-table grouping so each
    wide-table micro-card record and each closed fenced code block is emitted
    as one atomic block. Joining ``sep + block`` matches
    ``format_feishu_markdown(content)`` verbatim.
    """
    return [
        (sep, block)
        for sep, block, _kind, _lvl in _format_feishu_markdown_tagged_blocks(content)
    ]


def _build_divider_hoisted_ranges(
    items: List[Tuple[str, str, str, int]],
    lo: int,
    hi: int,
    cuts: List[int],
    *,
    peel_last_trailing_divider: bool = False,
) -> List[Tuple[int, int, Optional[str], bool]]:
    """Build sub-ranges for ``cuts``, hoisting inter-section dividers into the next range's ``sep``."""
    ranges: List[Tuple[int, int, Optional[str], bool]] = []
    seg_start = lo
    seg_sep: Optional[str] = None

    for cut in cuts:
        div_start = cut
        while div_start > seg_start and items[div_start - 1][2] == "divider":
            div_start -= 1
        if seg_start < div_start < cut:
            ranges.append((seg_start, div_start, seg_sep, False))
            seg_sep = (
                "".join(f"{items[j][0]}{items[j][1]}" for j in range(div_start, cut))
                + items[cut][0]
            )
        else:
            ranges.append((seg_start, cut, seg_sep, False))
            seg_sep = None
        seg_start = cut

    ranges.append((seg_start, hi, seg_sep, peel_last_trailing_divider))
    return ranges


def _partition_feishu_range(
    items: List[Tuple[str, str, str, int]],
    lo: int,
    hi: int,
    *,
    peel_trailing_divider: bool = False,
) -> List[Tuple[int, int, Optional[str], bool]]:
    """Partition ``items[lo:hi]`` at the highest available structural boundary."""
    # 0. Divider-delimited heading sections: when a horizontal divider ('---' -> '────────')
    #    immediately precedes a heading, treat those divider-bounded headings as primary
    #    section boundaries (highest heading rank first) and hoist the inter-section divider
    #    into the next node's ``sep``. This prevents embedded ATX/Setext headings inside
    #    untrusted section bodies (e.g., '## 公告摘要' or '标题\n===' in latest_news) from
    #    splitting a stock section, and stops a trailing section divider from pushing an
    #    otherwise fitting stock section over the single-card budget.
    for target_level in range(1, 9):
        delimited_cuts = [
            k
            for k in range(lo + 1, hi)
            if items[k][2] == "heading"
            and 0 < items[k][3] <= target_level
            and items[k - 1][2] == "divider"
        ]
        if delimited_cuts:
            return _build_divider_hoisted_ranges(
                items,
                lo,
                hi,
                delimited_cuts,
                peel_last_trailing_divider=True,
            )

    # 0b. Separate a trailing divider (or, on the final divider-delimited section, a trailing
    #     divider followed only by non-heading footer lines such as timestamp/model metadata)
    #     before subdividing the section's internal headings.
    if peel_trailing_divider:
        trailing_div: Optional[int] = None
        for idx in range(hi - 1, lo, -1):
            if items[idx][2] == "heading":
                break
            if items[idx][2] == "divider":
                trailing_div = idx
                break
        if trailing_div is not None and trailing_div < hi - 1:
            return _build_divider_hoisted_ranges(items, lo, hi, [trailing_div + 1])

    if items[hi - 1][2] == "divider":
        div_start = hi - 1
        while div_start > lo and items[div_start - 1][2] == "divider":
            div_start -= 1
        if div_start > lo:
            return [(lo, div_start, None, False), (div_start, hi, None, False)]

    # 1. Markdown headings (# -> 1, Setext === -> 2, ## -> 3, Setext --- -> 4, ###..###### -> 5..8)
    #    preserve CommonMark H1 > H2 > H3..H6 hierarchy while letting ATX break same-level ties over
    #    Setext (so ## 600016 outranks embedded 'text\n---', while '600016\n---' still owns '### 作战计划').
    for target_level in range(1, 9):
        heading_cuts = [
            k
            for k in range(lo + 1, hi)
            if items[k][2] == "heading" and 0 < items[k][3] <= target_level
        ]
        if heading_cuts:
            bounds = [lo, *heading_cuts, hi]
            return [(bounds[i], bounds[i + 1], None, False) for i in range(len(bounds) - 1)]

    # 2. Horizontal dividers ('---' -> '────────') separate heading-less sections or split
    #    an oversized single heading section at internal thematic breaks before paragraph splits.
    divider_cuts = [k + 1 for k in range(lo, hi - 1) if items[k][2] == "divider"]
    if divider_cuts:
        bounds = [lo, *divider_cuts, hi]
        return [(bounds[i], bounds[i + 1], None, False) for i in range(len(bounds) - 1)]

    # 3. Blank-line paragraph boundaries ("\n\n"), keeping any trailing divider or Setext underline attached.
    para_cuts = [
        k
        for k in range(lo + 1, hi)
        if "\n\n" in items[k][0]
        and items[k][2] != "setext_underline"
        and not (k == hi - 1 and items[k][2] == "divider")
    ]
    if para_cuts:
        bounds = [lo, *para_cuts, hi]
        return [(bounds[i], bounds[i + 1], None, False) for i in range(len(bounds) - 1)]

    # 4. Individual atomic leaf blocks (wide-table micro-card, closed fenced code block, or line).
    return [(k, k + 1, None, False) for k in range(lo, hi)]


def format_feishu_markdown_tree(content: str) -> List[FeishuMarkdownNode]:
    """Format Feishu Markdown as a section-aware tree of ``FeishuMarkdownNode`` units.

    Formats all tables and CommonMark fenced code blocks across the full document
    first, then groups atomic blocks by horizontal divider (``---``), heading level
    (``#``..``######``), paragraph, and leaf block so pagination keeps each stock
    section or wide-table micro-card record intact whenever it fits on one card.
    """
    items = _format_feishu_markdown_tagged_blocks(content)
    if not items:
        return []

    def _build_node(
        lo: int,
        hi: int,
        *,
        sep_override: Optional[str] = None,
        peel_trailing_divider: bool = False,
    ) -> FeishuMarkdownNode:
        if hi - lo == 1:
            sep, block, _kind, _lvl = items[lo]
            return FeishuMarkdownNode(
                sep=sep if sep_override is None else sep_override,
                text=block,
                children=(),
            )
        sub_ranges = _partition_feishu_range(
            items, lo, hi, peel_trailing_divider=peel_trailing_divider,
        )
        children = tuple(
            _build_node(
                a,
                b,
                sep_override=(sep_override if idx == 0 and child_sep is None else child_sep),
                peel_trailing_divider=child_peel,
            )
            for idx, (a, b, child_sep, child_peel) in enumerate(sub_ranges)
        )
        text = children[0].text + "".join(f"{c.sep}{c.text}" for c in children[1:])
        return FeishuMarkdownNode(sep=children[0].sep, text=text, children=children)

    if len(items) == 1:
        return [_build_node(0, 1)]
    top_ranges = _partition_feishu_range(items, 0, len(items))
    return [
        _build_node(a, b, sep_override=child_sep, peel_trailing_divider=child_peel)
        for a, b, child_sep, child_peel in top_ranges
    ]


def format_feishu_markdown(content: str) -> str:
    """
    将通用 Markdown 转换为飞书 lark_md 更友好的格式

    转换规则：
    - 飞书不支持 Markdown 标题（# / ## / ###），用加粗代替
    - 引用块使用前缀替代
    - 分隔线统一为细线
    - 2 列表格转为紧凑条目，4+ 列宽表转为分组微卡片，代码块内保持原样

    Args:
        content: 原始 Markdown 内容

    Returns:
        转换后的飞书 Markdown 格式内容

    Example:
        >>> markdown = "# 标题\\n> 引用\\n| 列1 | 列2 |\\n| --- | --- |\\n| 键 | 值 |"
        >>> formatted = format_feishu_markdown(markdown)
        >>> print(formatted)
        **标题**
        💬 引用
        • 键：值
    """
    return "".join(f"{sep}{block}" for sep, block in format_feishu_markdown_blocks(content))


def _format_telegram_markdown_unprotected(content: str) -> str:
    """Convert common report Markdown to Telegram legacy Markdown."""

    result = _markdown_tables_to_key_value_rows_unprotected(content, bullet="-")
    result = re.sub(r'^#{1,6}\s+(.+)$', r'*\1*', result, flags=re.MULTILINE)
    result = re.sub(r'\*\*(.+?)\*\*', r'*\1*', result)
    result = re.sub(r'^\s*---+\s*$', '────────', result, flags=re.MULTILINE)
    result = escape_telegram_non_link_markdown_chars(result)
    return result.strip()


def escape_telegram_non_link_markdown_chars(content: str) -> str:
    """Escape Telegram Markdown link metacharacters outside valid links."""
    return re.sub(
        r'(?P<link>\[[^\]]+\]\([^)]+\))|[\[\]()]',
        lambda match: match.group("link") or "\\" + match.group(),
        content,
    )


def format_telegram_markdown(content: str) -> str:
    """Convert common report Markdown to Telegram legacy Markdown."""

    return _transform_outside_fenced_code_blocks(
        content,
        _format_telegram_markdown_unprotected,
    ).strip()


def format_wechat_markdown(content: str) -> str:
    """Keep WeChat Markdown style while making pipe tables mobile-readable."""

    result = markdown_tables_to_key_value_rows(content, bullet="•")
    result = re.sub(r'^\s*---+\s*$', '────────', result, flags=re.MULTILINE)
    return result.strip()


def _format_slack_mrkdwn_unprotected(content: str) -> str:
    """Convert common report Markdown to Slack mrkdwn with control-char escaping."""

    result = _markdown_tables_to_key_value_rows_unprotected(content, bullet="•")
    placeholders: list[str] = []

    def _stash_link(match: re.Match[str]) -> str:
        label = match.group(1) or match.group(2)
        url = match.group(2)
        safe_url = url.replace("&", "&amp;")
        safe_label = (
            label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        token = f"\x00SLACKLINK{len(placeholders)}\x00"
        placeholders.append(f"<{safe_url}|{safe_label}>")
        return token

    # Protect markdown image/link tokens before escaping raw &, <, >
    result = re.sub(r'!\[([^\]]*)\]\(([^)]+)\)', _stash_link, result)
    result = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', _stash_link, result)

    # Escape Slack control characters outside links while keeping line-leading '>' blockquotes
    escaped_lines: list[str] = []
    for line in result.splitlines():
        bq_match = re.match(r'^(\s*>\s?)(.*)$', line)
        if bq_match:
            prefix, rest = bq_match.group(1), bq_match.group(2)
            rest = rest.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            escaped_lines.append(prefix + rest)
        else:
            escaped_lines.append(
                line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            )
    result = "\n".join(escaped_lines)

    for idx, token_val in enumerate(placeholders):
        result = result.replace(f"\x00SLACKLINK{idx}\x00", token_val)

    result = re.sub(r'^#{1,6}\s+(.+)$', r'*\1*', result, flags=re.MULTILINE)
    result = re.sub(r'\*\*(.+?)\*\*', r'*\1*', result)
    result = re.sub(r'^\s*---+\s*$', '────────', result, flags=re.MULTILINE)
    return result.strip()


def format_slack_mrkdwn(content: str) -> str:
    """Convert common report Markdown to Slack mrkdwn."""

    return _transform_outside_fenced_code_blocks(
        content,
        _format_slack_mrkdwn_unprotected,
    ).strip()


def _chunk_by_separators(content: str) -> tuple[list[str], str]:
    """
    通过分割线等特殊字符将消息内容分割为多个区块
    
    Args:
        content: 完整消息内容
        
    Returns:
        sections: 分割后的区块列表
        separator: 区块之间的分隔符，None 表示无法分割
    """
    # 智能分割：优先按 "---" 分隔（股票之间的分隔线）
    # 其次尝试各级标题分割
    if "\n---\n" in content:
        sections = content.split("\n---\n")
        separator = "\n---\n"
    elif "\n# " in content:
        # 按 # 分割 (兼容一级标题)
        parts = content.split("\n# ")
        sections = [parts[0]] + [f"# {p}" for p in parts[1:]]
        separator = "\n"
    elif "\n## " in content:
        # 按 ## 分割 (兼容二级标题)
        parts = content.split("\n## ")
        sections = [parts[0]] + [f"## {p}" for p in parts[1:]]
        separator = "\n"
    elif "\n### " in content:
        # 按 ### 分割
        parts = content.split("\n### ")
        sections = [parts[0]] + [f"### {p}" for p in parts[1:]]
        separator = "\n"
    elif "\n**" in content:
        # 按 ** 加粗标题分割 (兼容 AI 未输出标准 Markdown 标题的情况)
        parts = content.split("\n**")
        sections = [parts[0]] + [f"**{p}" for p in parts[1:]]
        separator = "\n"
    elif "\n" in content:
        # 按 \n 分割
        sections = content.split("\n")
        separator = "\n"
    else:
        return [content], ""
    return sections, separator


def _chunk_by_max_words(content: str, max_words: int, special_char_len: int = 2) -> list[str]:
    """
    按字数分割消息内容
    
    Args:
        content: 完整消息内容
        max_words: 单条消息最大字数
        special_char_len: 每个特殊字符的长度，默认为 2
        
    Returns:
        分割后的区块列表
    """
    if _effective_len(content, special_char_len) <= max_words:
        return [content]
    if max_words < MIN_MAX_WORDS:
        raise ValueError(
            f"max_words={max_words} < {MIN_MAX_WORDS}, 可能陷入无限递归。"
        )

    sections = []
    suffix = TRUNCATION_SUFFIX
    effective_max_words = max_words - len(suffix)  # 预留后缀，避免边界超限
    if effective_max_words <= 0:
        effective_max_words = max_words
        suffix = ""

    while True:
        chunk, content = _slice_at_effective_len(content, effective_max_words, special_char_len)
        if content.strip() != "":
            sections.append(chunk + suffix)
        else:
            # 最后一段了，直接添加并离开循环
            sections.append(chunk)
            break
    return sections


def chunk_content_by_max_words(
    content: str, 
    max_words: int, 
    special_char_len: int = 2,
    add_page_marker: bool = False
    ) -> list[str]:
    """
    按字数智能分割消息内容
    
    Args:
        content: 完整消息内容
        max_words: 单条消息最大字数
        special_char_len: 每个特殊字符的长度，默认为 2
        add_page_marker: 是否添加分页标记
        
    Returns:
        分割后的区块列表
    """
    def _chunk(content: str, max_words: int, special_char_len: int = 2) -> list[str]:
        if max_words < MIN_MAX_WORDS:
            # Safe guard，避免无限递归
            # 理论上，max_words在每次递归中可以减小到无限小，但实际中不太可能发生，
            # 除非每次_chunk_by_separators都能成功返回分隔符，且max_words初始值太小。
            raise ValueError(f"max_words={max_words} < {MIN_MAX_WORDS}, 可能陷入无限递归。")
        
        if _effective_len(content, special_char_len) <= max_words:
            return [content]

        sections, separator = _chunk_by_separators(content)
        if separator == "" and len(sections) == 1:
            # 无法智能分割，则强制按字数分割
            return _chunk_by_max_words(content, max_words, special_char_len)

        chunks = []
        current_chunk = []
        current_word_len = 0
        separator_len = len(separator) if separator else 0
        effective_max_words = max_words - separator_len # 预留分割符长度，避免边界超限

        for section in sections:
            section += separator
            section_word_len = _effective_len(section, special_char_len)

            # 如果单个 section 就超长，需要强制截断
            if section_word_len > max_words:
                # 先保存当前积累的内容
                if current_chunk:
                    chunks.append("".join(current_chunk))
                    current_chunk = []
                    current_word_len = 0

                # 强制截断这个超长 section
                section_chunks = _chunk(
                    section[:-separator_len], effective_max_words, special_char_len
                    )
                section_chunks[-1] = section_chunks[-1] + separator
                chunks.extend(section_chunks)
                continue

            # 检查加入后是否超长
            if current_word_len + section_word_len > max_words:
                # 保存当前块，开始新块
                if current_chunk:
                    chunks.append("".join(current_chunk))
                current_chunk = [section]
                current_word_len = section_word_len
            else:
                current_chunk.append(section)
                current_word_len += section_word_len

        # 添加最后一块
        if current_chunk:
            chunks.append("".join(current_chunk))

        # 移除最后一个块的分割符
        if (chunks and
            len(chunks[-1]) > separator_len and
            chunks[-1][-separator_len:] == separator
        ):
            chunks[-1] = chunks[-1][:-separator_len]
        return chunks
    
    
    if add_page_marker:
        max_words = max_words - PAGE_MARKER_SAFE_LEN
    
    chunks = _chunk(content, max_words, special_char_len)
    if add_page_marker:
        total_chunks = len(chunks)
        for i, chunk in enumerate(chunks):
            chunks[i] = chunk + _page_marker(i, total_chunks)
    return chunks
