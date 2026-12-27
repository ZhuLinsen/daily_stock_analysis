# -*- coding: utf-8 -*-
"""Telegram HTML (``parse_mode="HTML"``) renderer for structured report ViewModels.

Designed for real mobile & desktop Telegram clients:
- Uses crisp ``<b>`` bold hierarchy (no blurry CJK ``<i>`` italics, no scattered
  muted-blue ``<code>`` price noise).
- Renders market indices as an aligned monospaced ``<pre>`` compact table.
- Uses ``🔴``/``🟢`` direction markers, ``🚨``/``🛑`` alert-first risks and
  stop-loss highlights, ``<blockquote>`` core thesis, ``<blockquote expandable>``
  secondary details, and strict 4096 UTF-16 code unit budgeting.
"""

from __future__ import annotations

import html as _html
import re
import unicodedata
from typing import Any, Dict, List, Sequence

from src.formatters import extract_market_review_summary_lines, utf16_len

TELEGRAM_HTML_MAX_UTF16 = 4096

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LINE_BREAK_RE = re.compile(r"[\r\n\u2028\u2029\x0b\x0c\x1c-\x1f\x85]+")

_SNIPER_ICON = {
    "buy": "🎯",
    "secondary": "📌",
    "stop": "🛑",
    "target": "🏁",
}


def _esc(val: object) -> str:
    return _html.escape(str(val or ""), quote=False)


def _inline_esc(val: object) -> str:
    """Escape HTML and flatten all Unicode line breaks so single-line tags never split."""
    return _esc(_LINE_BREAK_RE.sub(" ", str(val or "").strip()))


def strip_telegram_html_tags(text: str) -> str:
    """Convert rendered Telegram HTML into clean plain text for fallback sends."""
    return _html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


def _unicode_bar(pct: int, width: int = 8) -> str:
    clamped = max(0, min(100, int(pct)))
    filled = round(clamped * width / 100)
    return "█" * filled + "░" * (width - filled)


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_right(text: str, target_width: int) -> str:
    return text + " " * max(0, target_width - _display_width(text))


def _pad_left(text: str, target_width: int) -> str:
    return " " * max(0, target_width - _display_width(text)) + text


def _tone_dot(tone: str) -> str:
    if tone == "up":
        return "🔴"
    if tone == "down":
        return "🟢"
    return "⚪"


def _ui(lang: str) -> Dict[str, str]:
    if lang == "en":
        return {
            "leading": "Leading ",
            "lagging": "Lagging ",
            "score": "Score",
            "risk_alerts": "Risk Alerts",
            "battle_levels": "Execution Levels",
            "suggested_pos": "Position",
            "entry": "Entry",
            "risk_ctrl": "Risk Ctrl",
            "no_pos": "No Pos",
            "has_pos": "Holding",
            "checklist": "Checklist",
            "attribution": "Signal Attribution",
            "bull": "Bull",
            "bear": "Bear",
            "passed": "Passed Checks",
            "market_tech": "Market & Tech",
            "financials": "Financials & Dividends",
            "catalysts": "Catalysts",
            "boards": "Boards",
            "sources": "Sources",
            "buy": "Buy",
            "hold": "Watch",
            "sell": "Sell",
            "horizon": "Horizon",
            "col_index": "Index",
            "col_close": "Close",
            "col_chg": "Chg",
            "col_amt": "Vol",
        }
    if lang == "ko":
        return {
            "leading": "강세 ",
            "lagging": "약세 ",
            "score": "점수",
            "risk_alerts": "리스크 경보",
            "battle_levels": "매매 가격대",
            "suggested_pos": "권장 비중",
            "entry": "진입",
            "risk_ctrl": "리스크",
            "no_pos": "미보유",
            "has_pos": "보유중",
            "checklist": "체크리스트",
            "attribution": "신호 기여도",
            "bull": "강세",
            "bear": "약세",
            "passed": "통과 항목",
            "market_tech": "시세 및 기술",
            "financials": "재무 및 배당",
            "catalysts": "촉매",
            "boards": "관련 섹터",
            "sources": "출처",
            "buy": "매수",
            "hold": "관망",
            "sell": "매도",
            "horizon": "유효 기간",
            "col_index": "지수",
            "col_close": "종가",
            "col_chg": "등락",
            "col_amt": "거래대금",
        }
    return {
        "leading": "领涨",
        "lagging": "领跌",
        "score": "评分",
        "risk_alerts": "风险警报",
        "battle_levels": "作战点位",
        "suggested_pos": "建议仓位",
        "entry": "建仓",
        "risk_ctrl": "风控",
        "no_pos": "空仓",
        "has_pos": "持仓",
        "checklist": "检查清单",
        "attribution": "信号归因",
        "bull": "看多",
        "bear": "看空",
        "passed": "已通过检查",
        "market_tech": "行情与技术",
        "financials": "财务与股东回报",
        "catalysts": "利好催化",
        "boards": "关联板块",
        "sources": "数据来源",
        "buy": "买入",
        "hold": "观望",
        "sell": "卖出",
        "horizon": "时效",
        "col_index": "指数",
        "col_close": "点位",
        "col_chg": "涨跌",
        "col_amt": "成交",
    }


def _extract_index_turnover(idx: Any) -> str:
    for m in getattr(idx, "extras", ()) or ():
        lbl = str(getattr(m, "label", "") or "")
        val = str(getattr(m, "value", "") or "")
        if val and any(k in lbl for k in ("成交", "Turnover", "거래")):
            return val
    return ""


def _render_indices_pre_table(indices: Sequence[Any], ui: Dict[str, str]) -> str:
    """Build a crisp monospaced ``<pre>`` table for market indices."""
    rows: List[tuple[str, str, str, str]] = []
    has_amt = False
    for idx in indices:
        name = _LINE_BREAK_RE.sub(" ", str(getattr(idx, "name", "") or "").strip())
        close = _LINE_BREAK_RE.sub(" ", str(getattr(idx, "close", "") or "").strip())
        chg = _LINE_BREAK_RE.sub(" ", str(getattr(idx, "change_pct", "") or "").strip())
        amt = _LINE_BREAK_RE.sub(" ", _extract_index_turnover(idx).strip())
        if amt:
            has_amt = True
        rows.append((name, close, chg, amt))

    w_name = max([_display_width(ui["col_index"])] + [_display_width(r[0]) for r in rows])
    w_close = max([_display_width(ui["col_close"])] + [_display_width(r[1]) for r in rows])
    w_chg = max([_display_width(ui["col_chg"])] + [_display_width(r[2]) for r in rows])
    w_amt = max([_display_width(ui["col_amt"])] + [_display_width(r[3]) for r in rows]) if has_amt else 0

    def _fmt(c1: str, c2: str, c3: str, c4: str) -> str:
        base = f"{_pad_right(c1, w_name)}  {_pad_left(c2, w_close)}  {_pad_left(c3, w_chg)}"
        if has_amt:
            base += f"  {_pad_left(c4, w_amt)}"
        return _esc(base.rstrip())

    table_lines = [_fmt(ui["col_index"], ui["col_close"], ui["col_chg"], ui["col_amt"])]
    for name, close, chg, amt in rows:
        table_lines.append(_fmt(name, close, chg, amt))
    return f"<pre>{chr(10).join(table_lines)}</pre>"


def _render_market_review_block(mv: Any, ui: Dict[str, str]) -> str:
    title = getattr(mv, "title", "大盘复盘")
    lines: List[str] = [f"<b>▍ {_inline_esc(title)}</b>"]

    breadth = list(getattr(mv, "breadth", ()) or ())
    if breadth:
        row1: List[str] = []
        row2: List[str] = []
        for idx, m in enumerate(breadth):
            if not m.value:
                continue
            tone = getattr(m, "tone", "neutral")
            dot = f"{_tone_dot(tone)} " if tone in ("up", "down") else ""
            item_s = f"{dot}{_inline_esc(m.label)} <b>{_inline_esc(m.value)}</b>"
            (row1 if idx < 3 else row2).append(item_s)
        if row1:
            lines.append(" · ".join(row1))
        if row2:
            lines.append(" · ".join(row2))

    indices = list(getattr(mv, "indices", ()) or ())
    if indices:
        lines.append("")
        lines.append(_render_indices_pre_table(indices, ui))

    board_kind = _inline_esc(getattr(mv, "board_kind_label", "") or "板块")
    leading = list(getattr(mv, "leading_boards", ()) or ())
    lagging = list(getattr(mv, "lagging_boards", ()) or ())
    if leading or lagging:
        lines.append("")
    if leading:
        lines.append(
            f"🔴 <b>{_inline_esc(ui['leading'])}{board_kind}</b>："
            + " · ".join(f"{_inline_esc(b.name)} <b>{_inline_esc(b.change_pct)}</b>" for b in leading)
        )
    if lagging:
        lines.append(
            f"🟢 <b>{_inline_esc(ui['lagging'])}{board_kind}</b>："
            + " · ".join(f"{_inline_esc(b.name)} <b>{_inline_esc(b.change_pct)}</b>" for b in lagging)
        )

    summary_lines = [
        _inline_esc(ln)
        for ln in extract_market_review_summary_lines(
            getattr(mv, "summary_markdown", "") or "",
            skip_title=title,
            has_structured_indices=bool(indices),
            has_structured_boards=bool(leading or lagging),
            structured_indices=indices,
            structured_boards=leading + lagging,
        )
    ]
    if summary_lines:
        lines.append("")
        lines.append(f"<blockquote expandable>{chr(10).join(summary_lines)}</blockquote>")
    return "\n".join(lines)


def _render_stock_block(s: Any, ui: Dict[str, str]) -> str:
    score = getattr(s, "sentiment_score", None)
    score_s = f" · {_inline_esc(ui['score'])} <b>{score}</b>" if score is not None else ""
    px = getattr(s, "current_price", "")
    chg = getattr(s, "change_pct", "")
    chg_tone = getattr(s, "change_tone", "flat")
    trend = getattr(s, "trend_prediction", "")

    meta_bits: List[str] = [f"<b>{_inline_esc(s.signal_text)}</b>{score_s}"]
    if px or chg:
        dot = f"{_tone_dot(chg_tone)} " if chg and chg_tone in ("up", "down") else ""
        px_part = " ".join(
            p for p in (
                f"<b>{_inline_esc(px)}</b>" if px else "",
                f"{dot}<b>{_inline_esc(chg)}</b>" if chg else "",
            )
            if p
        )
        if px_part:
            meta_bits.append(px_part)
    if trend:
        meta_bits.append(_inline_esc(trend))

    lines: List[str] = [
        f"<b>▍ {_inline_esc(getattr(s, 'signal_emoji', ''))} {_inline_esc(s.name)} ({_inline_esc(s.code)})</b>",
        " · ".join(meta_bits),
    ]

    if getattr(s, "one_sentence", ""):
        one = _inline_esc(s.one_sentence)
        time_s = _inline_esc(getattr(s, "time_sensitivity", ""))
        quote = f"{one}（{_inline_esc(ui['horizon'])}：{time_s}）" if time_s else one
        lines.append(f"<blockquote>{quote}</blockquote>")

    risks = list(getattr(s, "risk_alerts", ()) or ())
    if risks:
        lines.append(f"🚨 <b>{_inline_esc(ui['risk_alerts'])}</b>")
        for r in risks:
            lines.append(f"• {_inline_esc(r)}")

    levels = list(getattr(s, "sniper_levels", ()) or ())
    if levels:
        lines.append("")
        lines.append(f"<b>▸ {_inline_esc(ui['battle_levels'])}</b>")
        for lv in levels:
            lv_tone = getattr(lv, "tone", "")
            icon = _SNIPER_ICON.get(lv_tone, "•")
            note_s = _inline_esc(getattr(lv, "note", ""))
            if note_s and not note_s.startswith(("（", "(")):
                note_s = f"（{note_s}）"
            if lv_tone == "stop":
                lines.append(f"{icon} <b>{_inline_esc(lv.label)}：{_inline_esc(lv.price)}</b>{note_s}")
            else:
                lines.append(f"{icon} {_inline_esc(lv.label)}：<b>{_inline_esc(lv.price)}</b>{note_s}")

    pos_bits: List[str] = []
    if getattr(s, "position_size", ""):
        pos_bits.append(f"<b>{_inline_esc(ui['suggested_pos'])}</b>：<b>{_inline_esc(s.position_size)}</b>")
    if getattr(s, "entry_plan", ""):
        pos_bits.append(f"• {_inline_esc(ui['entry'])}：{_inline_esc(s.entry_plan)}")
    if getattr(s, "risk_control", ""):
        pos_bits.append(f"• {_inline_esc(ui['risk_ctrl'])}：{_inline_esc(s.risk_control)}")
    if getattr(s, "position_no", ""):
        pos_bits.append(f"• {_inline_esc(ui['no_pos'])}：{_inline_esc(s.position_no)}")
    if getattr(s, "position_has", ""):
        pos_bits.append(f"• {_inline_esc(ui['has_pos'])}：{_inline_esc(s.position_has)}")
    if pos_bits:
        lines.append("")
        lines.extend(pos_bits)

    checklist = getattr(s, "checklist", None)
    passed_lines: List[str] = []
    if checklist and getattr(checklist, "items", ()):
        warn_lines = []
        for it in checklist.items:
            row = f"{_inline_esc(it.icon)} {_inline_esc(it.text)}"
            if getattr(it, "status", "") == "pass":
                passed_lines.append(row)
            else:
                warn_lines.append(f"• {row}")
        summary_s = f" · {_inline_esc(checklist.summary)}" if getattr(checklist, "summary", "") else ""
        if warn_lines:
            lines.append("")
            lines.append(f"<b>▸ {_inline_esc(ui['checklist'])}</b>{summary_s}")
            lines.extend(warn_lines)

    attr = getattr(s, "attribution", None)
    if attr and (getattr(attr, "weights", ()) or getattr(attr, "bull_signal", "") or getattr(attr, "bear_signal", "")):
        lines.append("")
        lines.append(f"<b>▸ {_inline_esc(ui['attribution'])}</b>")
        for w in getattr(attr, "weights", ()) or ():
            lines.append(f"<code>{_unicode_bar(w.pct)}</code> <b>{w.pct:2d}%</b> {_inline_esc(w.label)}")
        if getattr(attr, "bull_signal", ""):
            lines.append(f"▲ {_inline_esc(ui['bull'])}：{_inline_esc(attr.bull_signal)}")
        if getattr(attr, "bear_signal", ""):
            lines.append(f"▼ {_inline_esc(ui['bear'])}：{_inline_esc(attr.bear_signal)}")

    # Expandable secondary details (100% data preserved!)
    detail_lines: List[str] = []
    if passed_lines:
        detail_lines.append(f"{_inline_esc(ui['passed'])}：")
        detail_lines.extend(f"• {p}" for p in passed_lines)
    kpis = list(getattr(s, "snapshot_items", ()) or ()) + list(getattr(s, "technicals", ()) or ())
    if kpis:
        detail_lines.append(
            f"{_inline_esc(ui['market_tech'])}："
            + " · ".join(f"{_inline_esc(m.label)} {_inline_esc(m.value)}" for m in kpis if m.value)
        )
    financials = list(getattr(s, "financials", ()) or ()) + list(getattr(s, "dividend", ()) or ())
    if financials:
        detail_lines.append(
            f"{_inline_esc(ui['financials'])}："
            + " · ".join(f"{_inline_esc(m.label)} {_inline_esc(m.value)}" for m in financials if m.value)
        )
    catalysts = list(getattr(s, "catalysts", ()) or ())
    if catalysts:
        detail_lines.append(f"{_inline_esc(ui['catalysts'])}：" + "；".join(_inline_esc(c) for c in catalysts))
    news_items = list(getattr(s, "news_items", ()) or ())
    for n in news_items:
        detail_lines.append(f"{_inline_esc(n.label)}：{_inline_esc(n.value)}")
    if getattr(s, "empty_news_disclosure", ""):
        detail_lines.append(_inline_esc(s.empty_news_disclosure))
    if getattr(s, "degraded_dimensions_disclosure", ""):
        detail_lines.append(_inline_esc(s.degraded_dimensions_disclosure))
    for sec in list(getattr(s, "context_sections", ()) or ()):
        sec_lines = [
            _inline_esc(sub)
            for ln in (getattr(sec, "lines", ()) or ())
            for sub in str(ln).splitlines()
            if _inline_esc(sub)
        ]
        if sec_lines:
            detail_lines.append(f"<b>▸ {_inline_esc(sec.title)}</b>")
            detail_lines.extend(f"• {ln}" for ln in sec_lines)
    if getattr(s, "sectors", ()):
        detail_lines.append(f"{_inline_esc(ui['boards'])}：" + " / ".join(_inline_esc(sec) for sec in s.sectors))
    if getattr(s, "data_sources", ""):
        detail_lines.append(f"{_inline_esc(ui['sources'])}：{_inline_esc(s.data_sources)}")

    if detail_lines:
        lines.append("")
        lines.append(f"<blockquote expandable>{chr(10).join(detail_lines)}</blockquote>")

    return "\n".join(lines)


def _split_plain_line_by_utf16(line: str, max_utf16: int) -> List[str]:
    """Losslessly split an oversized single line into HTML-escaped UTF-16 chunks."""
    plain = strip_telegram_html_tags(line)
    parts: List[str] = []
    buf: List[str] = []
    used = 0
    for ch in plain:
        esc_ch = _esc(ch)
        w = utf16_len(esc_ch)
        if buf and used + w > max_utf16:
            parts.append("".join(buf))
            buf = [esc_ch]
            used = w
        else:
            buf.append(esc_ch)
            used += w
    if buf:
        parts.append("".join(buf))
    return parts or [""]


def _split_lines_to_utf16_chunks(
    lines: List[str],
    max_utf16: int,
    *,
    wrap_open: str = "",
    wrap_close: str = "",
) -> List[str]:
    """Losslessly pack self-contained HTML lines into chunks within ``max_utf16``."""
    wrapper_cost = utf16_len(wrap_open) + utf16_len(wrap_close)
    inner_budget = max(16, max_utf16 - wrapper_cost)
    chunks: List[str] = []
    cur: List[str] = []
    used = 0

    def _flush() -> None:
        nonlocal cur, used
        if cur:
            chunks.append(f"{wrap_open}{chr(10).join(cur)}{wrap_close}")
            cur = []
            used = 0

    for ln in lines:
        ln_len = utf16_len(ln)
        if ln_len > inner_budget:
            _flush()
            for piece in _split_plain_line_by_utf16(ln, inner_budget):
                chunks.append(f"{wrap_open}{piece}{wrap_close}")
            continue
        add = ln_len + (1 if cur else 0)
        if cur and used + add > inner_budget:
            _flush()
            cur = [ln]
            used = ln_len
        else:
            cur.append(ln)
            used += add
    _flush()
    return chunks


def _split_html_block_to_utf16(block: str, max_utf16: int) -> List[str]:
    """Losslessly split an oversized Telegram HTML block into 1+ tag-balanced chunks."""
    if utf16_len(block) <= max_utf16:
        return [block]

    # Separate <blockquote expandable>...</...> so both main body and ALL expandable lines survive
    m = re.search(r"(<blockquote expandable>)([\s\S]*?)(</blockquote>)", block)
    if m:
        prefix = block[:m.start()].strip()
        suffix = block[m.end():].strip()
        inner_lines = [ln for ln in m.group(2).splitlines() if ln != ""]
        open_tag, close_tag = m.group(1), m.group(3)
        head_parts = _split_html_block_to_utf16(prefix, max_utf16) if prefix else []
        tail_parts = _split_html_block_to_utf16(suffix, max_utf16) if suffix else []

        # Try fitting leading expandable lines into the last head chunk to minimize message count
        remaining_inner = list(inner_lines)
        if head_parts and remaining_inner:
            last_head = head_parts[-1]
            overhead = utf16_len(last_head) + 2 + utf16_len(open_tag) + utf16_len(close_tag)
            avail = max_utf16 - overhead
            if avail >= 32:
                fit_lines: List[str] = []
                used = 0
                for ln in remaining_inner:
                    add = utf16_len(ln) + (1 if fit_lines else 0)
                    if used + add > avail:
                        break
                    fit_lines.append(ln)
                    used += add
                if fit_lines:
                    head_parts[-1] = f"{last_head}\n\n{open_tag}{chr(10).join(fit_lines)}{close_tag}"
                    remaining_inner = remaining_inner[len(fit_lines):]

        expand_parts = (
            _split_lines_to_utf16_chunks(
                remaining_inner, max_utf16, wrap_open=open_tag, wrap_close=close_tag
            )
            if remaining_inner
            else []
        )
        return head_parts + expand_parts + tail_parts

    # Preserve <pre>...</pre> intact if it fits on its own chunk, otherwise split its rows safely
    pre_m = re.search(r"(<pre>)([\s\S]*?)(</pre>)", block)
    if pre_m:
        pre_full = pre_m.group(0)
        before = block[:pre_m.start()].strip()
        after = block[pre_m.end():].strip()
        parts: List[str] = []
        if before:
            parts.extend(_split_html_block_to_utf16(before, max_utf16))
        if utf16_len(pre_full) <= max_utf16:
            parts.append(pre_full)
        else:
            parts.extend(
                _split_lines_to_utf16_chunks(
                    pre_m.group(2).splitlines(), max_utf16, wrap_open="<pre>", wrap_close="</pre>"
                )
            )
        if after:
            parts.extend(_split_html_block_to_utf16(after, max_utf16))
        return parts

    return _split_lines_to_utf16_chunks(block.splitlines(), max_utf16)


def render_telegram_html_chunks(
    viewmodel: Any,
    *,
    max_utf16: int = TELEGRAM_HTML_MAX_UTF16,
) -> List[str]:
    """Render a ViewModel into 1+ Telegram HTML messages each within ``max_utf16``."""
    if viewmodel is None:
        return []

    lang = str(getattr(viewmodel, "report_language", "zh") or "zh").strip().lower()
    ui = _ui(lang)
    is_dashboard = hasattr(viewmodel, "stocks")
    blocks: List[str] = []

    if not is_dashboard:
        blocks.append(_render_market_review_block(viewmodel, ui))
    else:
        header_lines = [f"<b>▍ {_inline_esc(getattr(viewmodel, 'title', '决策日报'))}</b>"]
        counts = []
        if getattr(viewmodel, "buy_count", 0):
            counts.append(f"🟢 {_inline_esc(ui['buy'])} <b>{viewmodel.buy_count}</b>")
        if getattr(viewmodel, "hold_count", 0):
            counts.append(f"🟡 {_inline_esc(ui['hold'])} <b>{viewmodel.hold_count}</b>")
        if getattr(viewmodel, "sell_count", 0):
            counts.append(f"🔴 {_inline_esc(ui['sell'])} <b>{viewmodel.sell_count}</b>")
        if counts:
            header_lines.append(" · ".join(counts))
        if getattr(viewmodel, "market_status_line", ""):
            header_lines.append(_inline_esc(viewmodel.market_status_line))
        blocks.append("\n".join(header_lines))

        if getattr(viewmodel, "market_review", None) is not None:
            blocks.append(_render_market_review_block(viewmodel.market_review, ui))

        stocks = list(getattr(viewmodel, "stocks", ()) or ())
        if getattr(viewmodel, "summary_only", False):
            cur_summary: List[str] = []
            cur_summary_len = 0
            summary_budget = max(1, min(max_utf16, max(120, max_utf16 - 128)))
            for s in stocks:
                news = _inline_esc(getattr(s, "empty_news_disclosure", ""))
                line = (
                    f"{_inline_esc(s.signal_emoji)} <b>{_inline_esc(s.name)}</b> ({_inline_esc(s.code)}) · <b>{_inline_esc(s.signal_text)}</b>"
                    + (f" · <b>{s.sentiment_score}</b>" if s.sentiment_score is not None else "")
                    + (f"\n{news}" if news else "")
                )
                ln_len = utf16_len(line)
                add_len = ln_len + (1 if cur_summary else 0)
                if cur_summary and cur_summary_len + add_len > summary_budget:
                    blocks.append("\n".join(cur_summary))
                    cur_summary = [line]
                    cur_summary_len = ln_len
                else:
                    cur_summary.append(line)
                    cur_summary_len += add_len
            if cur_summary:
                blocks.append("\n".join(cur_summary))
        else:
            for s in stocks:
                blocks.append(_render_stock_block(s, ui))

        footer_parts = [
            _inline_esc(p) for p in (
                getattr(viewmodel, "generated_at", ""),
                ", ".join(getattr(viewmodel, "models_used", ()) or ()),
                getattr(viewmodel, "disclaimer", ""),
            )
            if p
        ]
        if footer_parts:
            blocks.append(" · ".join(footer_parts))

    # Pack blocks into chunks strictly <= max_utf16 with generous breathing dividers
    divider = "\n\n┄┄┄┄┄┄┄┄┄┄┄┄\n\n"
    div_len = utf16_len(divider)
    chunks: List[str] = []
    current: List[str] = []
    cur_len = 0

    for block in blocks:
        for safe_block in _split_html_block_to_utf16(block, max_utf16):
            b_len = utf16_len(safe_block)
            add_len = b_len + (div_len if current else 0)
            if current and cur_len + add_len > max_utf16:
                chunks.append(divider.join(current))
                current = [safe_block]
                cur_len = b_len
            else:
                current.append(safe_block)
                cur_len += add_len

    if current:
        chunks.append(divider.join(current))

    return chunks
