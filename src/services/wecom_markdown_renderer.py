# -*- coding: utf-8 -*-
"""WeCom (Enterprise WeChat) semantic-color Markdown renderer for report ViewModels.

Uses WeCom ``markdown`` v1's 3 native semantic ``<font color="...">`` tokens:
- ``warning`` (orange-red): up moves, alerts, stop-loss, high-priority actions
- ``info`` (green): buy/positive signals, down moves (A-share convention)
- ``comment`` (muted grey): secondary metadata (amplitude, turnover, notes, sources)

Combines native ``>`` blockquotes for core thesis & risk alerts with semantic
module chunking (1 message for Market Review, 1 message per stock, strictly
``<= 4096`` UTF-8 bytes) so reports never slice mid-sentence with ``1/3`` splits.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterator, List

from src.formatters import extract_market_review_summary_lines, slice_at_max_bytes

WECOM_MARKDOWN_MAX_BYTES = 4096

_FONT_TAG_RE = re.compile(r"</?font\b[^>]*>", re.IGNORECASE)
_LINE_BREAK_RE = re.compile(r"[\r\n\u2028\u2029]+")

_SNIPER_ICON = {
    "buy": "🎯",
    "secondary": "📌",
    "stop": "🛑",
    "target": "🏁",
}


def _clean_text(val: object) -> str:
    text = _FONT_TAG_RE.sub("", str(val or ""))
    return _LINE_BREAK_RE.sub(" ", text).strip()


def _esc_disclosure_text(val: object) -> str:
    text = _clean_text(val)
    if not text:
        return ""
    text = text.replace("\\", "\\\\")
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    for ch in ("*", "_", "`", "[", "]"):
        text = text.replace(ch, f"\\{ch}")
    return text


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _unicode_bar(pct: int, width: int = 8) -> str:
    clamped = max(0, min(100, int(pct)))
    filled = round(clamped * width / 100)
    return "█" * filled + "░" * (width - filled)


def _ui(lang: str) -> Dict[str, str]:
    if lang == "en":
        return {
            "leading": "Leading ",
            "lagging": "Lagging ",
            "summary": "Session Takeaways",
            "score": "Score",
            "core_thesis": "Core Thesis",
            "horizon": "Horizon",
            "risk_alerts": "Risk Alerts",
            "battle_levels": "Execution Levels",
            "position": "Position & Discipline",
            "entry": "Entry",
            "risk_ctrl": "Risk Ctrl",
            "no_pos": "No Pos",
            "has_pos": "Holding",
            "checklist": "Checklist",
            "attribution": "Signal Attribution",
            "bull": "Bull",
            "bear": "Bear",
            "market_tech": "Market & Tech",
            "financials": "Financials",
            "catalysts": "Catalysts",
            "boards": "Boards",
            "sources": "Sources",
            "buy": "Buy",
            "hold": "Watch",
            "sell": "Sell",
        }
    if lang == "ko":
        return {
            "leading": "강세 ",
            "lagging": "약세 ",
            "summary": "시황 요약",
            "score": "점수",
            "core_thesis": "핵심 결론",
            "horizon": "유효 기간",
            "risk_alerts": "리스크 경보",
            "battle_levels": "매매 가격대",
            "position": "포지션 및 리스크",
            "entry": "진입",
            "risk_ctrl": "리스크",
            "no_pos": "미보유",
            "has_pos": "보유중",
            "checklist": "체크리스트",
            "attribution": "신호 기여도",
            "bull": "강세",
            "bear": "약세",
            "market_tech": "시세 및 기술",
            "financials": "재무",
            "catalysts": "촉매",
            "boards": "섹터",
            "sources": "출처",
            "buy": "매수",
            "hold": "관망",
            "sell": "매도",
        }
    return {
        "leading": "领涨",
        "lagging": "领跌",
        "summary": "复盘要点",
        "score": "评分",
        "core_thesis": "核心结论",
        "horizon": "时效",
        "risk_alerts": "风险警报",
        "battle_levels": "作战点位",
        "position": "仓位与执行",
        "entry": "建仓",
        "risk_ctrl": "风控",
        "no_pos": "空仓",
        "has_pos": "持仓",
        "checklist": "检查清单",
        "attribution": "信号归因",
        "bull": "看多",
        "bear": "看空",
        "market_tech": "行情与技术",
        "financials": "财务与分红",
        "catalysts": "利好催化",
        "boards": "关联板块",
        "sources": "数据来源",
        "buy": "买入",
        "hold": "观望",
        "sell": "卖出",
    }


def _color_for_move(tone: str) -> str:
    if tone == "up":
        return "warning"
    if tone == "down":
        return "info"
    return "comment"


def _color_for_action(tone: str) -> str:
    if tone == "buy":
        return "info"
    if tone in ("sell", "alert", "hold"):
        return "warning"
    return "comment"


def _section_lines(section: str, max_bytes: int) -> Iterator[str]:
    """Separate adjacent price and note spans before splitting oversized lines."""
    for line in section.splitlines():
        if _utf8_bytes(line) > max_bytes:
            yield from re.split(r'(?<=</font>) +(?=<font color=")', line)
        else:
            yield line


def _pack_sections_by_bytes(sections: List[str], max_bytes: int, *, sep: str = "\n\n") -> List[str]:
    """Pack semantic sections into WeCom messages strictly ``<= max_bytes`` UTF-8."""
    chunks: List[str] = []
    current: List[str] = []
    sep_bytes = _utf8_bytes(sep)
    cur_bytes = 0

    def _flush() -> None:
        nonlocal current, cur_bytes
        if current:
            chunks.append(sep.join(current))
            current = []
            cur_bytes = 0

    for sec in sections:
        sec = sec.strip()
        if not sec:
            continue
        sec_bytes = _utf8_bytes(sec)
        if sec_bytes > max_bytes:
            _flush()
            # Split oversized section cleanly by line
            line_buf: List[str] = []
            line_bytes = 0
            for ln in _section_lines(sec, max_bytes):
                ln_b = _utf8_bytes(ln)
                if ln_b > max_bytes:
                    # Losslessly split extreme single line on UTF-8 char boundaries
                    if line_buf:
                        chunks.append("\n".join(line_buf))
                        line_buf, line_bytes = [], 0
                    m_font = re.match(
                        r'^(?P<pfx>[^<]*)(?P<open><font color="[a-z]+">)(?P<body>.+)(?P<close></font>)$',
                        ln,
                    )
                    if (
                        m_font
                        and "<font" not in m_font.group("body")
                        and "</font>" not in m_font.group("body")
                        and _utf8_bytes(m_font.group("open") + m_font.group("close")) + 4 <= max_bytes
                    ):
                        pfx, op, body, cl = (
                            m_font.group("pfx"),
                            m_font.group("open"),
                            m_font.group("body"),
                            m_font.group("close"),
                        )
                        tag_bytes = _utf8_bytes(op + cl)
                        if pfx and _utf8_bytes(pfx) + tag_bytes + 4 > max_bytes:
                            rem_pfx = pfx
                            while rem_pfx:
                                part, rem_pfx = slice_at_max_bytes(rem_pfx, max_bytes)
                                if not part:
                                    break
                                chunks.append(part)
                            pfx = ""
                        first = True
                        while body:
                            cur_pfx = pfx if first else ""
                            avail = max_bytes - _utf8_bytes(cur_pfx) - tag_bytes
                            part, body = slice_at_max_bytes(body, avail)
                            if not part:
                                break
                            chunks.append(f"{cur_pfx}{op}{part}{cl}")
                            first = False
                    else:
                        rem = ln
                        while rem:
                            part, rem = slice_at_max_bytes(rem, max_bytes)
                            if not part:
                                break
                            chunks.append(part)
                    continue
                add = ln_b + (1 if line_buf else 0)
                if line_buf and line_bytes + add > max_bytes:
                    chunks.append("\n".join(line_buf))
                    line_buf = [ln]
                    line_bytes = ln_b
                else:
                    line_buf.append(ln)
                    line_bytes += add
            if line_buf:
                chunks.append("\n".join(line_buf))
            continue

        add_bytes = sec_bytes + (sep_bytes if current else 0)
        if current and cur_bytes + add_bytes > max_bytes:
            _flush()
            current = [sec]
            cur_bytes = sec_bytes
        else:
            current.append(sec)
            cur_bytes += add_bytes

    _flush()
    return chunks


def _build_market_review_sections(mv: Any, ui: Dict[str, str], *, footer: str = "") -> List[str]:
    title = _clean_text(getattr(mv, "title", "大盘复盘"))
    sections: List[str] = []

    head_lines = [f"## 📊 {title}"]
    breadth = list(getattr(mv, "breadth", ()) or ())
    if breadth:
        row1: List[str] = []
        row2: List[str] = []
        for idx, m in enumerate(breadth):
            if not m.value:
                continue
            lbl = _clean_text(m.label)
            val = _clean_text(m.value)
            tone = getattr(m, "tone", "neutral")
            if tone in ("up", "down"):
                item_s = f'<font color="{_color_for_move(tone)}">**{lbl} {val}**</font>'
            else:
                item_s = f'<font color="comment">{lbl}</font> **{val}**'
            (row1 if idx < 3 else row2).append(item_s)
        if row1:
            head_lines.append("> " + " · ".join(row1))
        if row2:
            head_lines.append("> " + " · ".join(row2))
    sections.append("\n".join(head_lines))

    indices = list(getattr(mv, "indices", ()) or ())
    if indices:
        idx_lines: List[str] = []
        for idx in indices:
            name = _clean_text(idx.name)
            close = _clean_text(idx.close)
            chg = _clean_text(idx.change_pct)
            tone = getattr(idx, "tone", "neutral")
            chg_s = (
                f'<font color="{_color_for_move(tone)}">**{chg}**</font>'
                if chg and tone in ("up", "down")
                else f"**{chg}**"
            )
            extras = " · ".join(
                f"{_clean_text(m.label)} {_clean_text(m.value)}"
                for m in (getattr(idx, "extras", ()) or ())
                if m.value
            )
            line = f"**{name}**  **{close}**  {chg_s}"
            if extras:
                line += f'\n<font color="comment">{extras}</font>'
            idx_lines.append(line)
        sections.append("\n".join(idx_lines))

    board_kind = _clean_text(getattr(mv, "board_kind_label", "") or "板块")
    leading = list(getattr(mv, "leading_boards", ()) or ())
    lagging = list(getattr(mv, "lagging_boards", ()) or ())
    board_lines: List[str] = []
    if leading:
        board_lines.append(
            f'**🔥 {ui["leading"]}{board_kind}**：'
            + " · ".join(
                f'{_clean_text(b.name)} <font color="warning">**{_clean_text(b.change_pct)}**</font>'
                for b in leading
            )
        )
    if lagging:
        board_lines.append(
            f'**❄️ {ui["lagging"]}{board_kind}**：'
            + " · ".join(
                f'{_clean_text(b.name)} <font color="info">**{_clean_text(b.change_pct)}**</font>'
                for b in lagging
            )
        )
    if board_lines:
        sections.append("\n".join(board_lines))

    summary_lines = [
        _clean_text(ln)
        for ln in extract_market_review_summary_lines(
            getattr(mv, "summary_markdown", "") or "",
            skip_title=title,
            has_structured_indices=bool(indices),
            has_structured_boards=bool(leading or lagging),
            structured_indices=indices,
            structured_boards=leading + lagging,
        )
        if _clean_text(ln)
    ]
    if summary_lines:
        s_lines = [f'**📝 {ui["summary"]}**'] + [f"> {ln}" for ln in summary_lines]
        sections.append("\n".join(s_lines))

    if footer:
        sections.append(f'<font color="comment">{footer}</font>')
    return sections


def _build_stock_sections(
    s: Any,
    ui: Dict[str, str],
    *,
    report_date: str = "",
    index_tag: str = "",
    footer: str = "",
) -> List[str]:
    sections: List[str] = []
    name = _clean_text(s.name)
    code = _clean_text(s.code)
    emoji = _clean_text(getattr(s, "signal_emoji", ""))
    signal = _clean_text(s.signal_text)
    tone = getattr(s, "tone", "hold")
    score = getattr(s, "sentiment_score", None)

    title_suffix = f" · {index_tag}" if index_tag else ""
    head = [f"## {emoji} {name} ({code}){title_suffix}".strip()]
    action_color = _color_for_action(tone)
    meta_parts = [f'<font color="{action_color}">**{signal}**</font>']
    if score is not None:
        meta_parts.append(f'{ui["score"]} **{score}**/100')
    px = _clean_text(getattr(s, "current_price", ""))
    chg = _clean_text(getattr(s, "change_pct", ""))
    chg_tone = getattr(s, "change_tone", "flat")
    if px or chg:
        chg_s = (
            f'<font color="{_color_for_move(chg_tone)}">**{chg}**</font>'
            if chg and chg_tone in ("up", "down")
            else f"**{chg}**" if chg else ""
        )
        px_part = " ".join(p for p in (f"**{px}**" if px else "", chg_s) if p)
        if px_part:
            meta_parts.append(px_part)
    trend = _clean_text(getattr(s, "trend_prediction", ""))
    if trend:
        meta_parts.append(f'<font color="comment">{trend}</font>')
    if report_date:
        meta_parts.append(f'<font color="comment">{report_date}</font>')
    head.append(" · ".join(meta_parts))

    one = _clean_text(getattr(s, "one_sentence", ""))
    time_s = _clean_text(getattr(s, "time_sensitivity", ""))
    if one:
        head.append(f'> **{ui["core_thesis"]}**：{one}')
        if time_s:
            head.append(f'> <font color="comment">{ui["horizon"]}：{time_s}</font>')
    sections.append("\n".join(head))

    # Alert-First Risks
    risks = [_clean_text(r) for r in (getattr(s, "risk_alerts", ()) or ()) if _clean_text(r)]
    if risks:
        r_lines = [f'> <font color="warning">**🚨 {ui["risk_alerts"]}**</font>']
        for r in risks:
            r_lines.append(f'> <font color="warning">• {r}</font>')
        sections.append("\n".join(r_lines))

    # Battle Plan Sniper Levels
    levels = list(getattr(s, "sniper_levels", ()) or ())
    if levels:
        lv_lines = [f'**▸ {ui["battle_levels"]}**']
        for lv in levels:
            lv_tone = getattr(lv, "tone", "")
            icon = _SNIPER_ICON.get(lv_tone, "•")
            lbl = _clean_text(lv.label)
            price = _clean_text(lv.price)
            note = _clean_text(getattr(lv, "note", ""))
            if note and not note.startswith(("（", "(")):
                note = f"（{note}）"
            note_s = f' <font color="comment">{note}</font>' if note else ""
            if lv_tone == "stop":
                lv_lines.append(f'{icon} <font color="warning">**{lbl}：{price}**</font>{note_s}')
            elif lv_tone == "buy":
                lv_lines.append(f'{icon} {lbl}：<font color="info">**{price}**</font>{note_s}')
            else:
                lv_lines.append(f"{icon} {lbl}：**{price}**{note_s}")
        sections.append("\n".join(lv_lines))

    # Position & Execution Discipline
    pos_size = _clean_text(getattr(s, "position_size", ""))
    entry = _clean_text(getattr(s, "entry_plan", ""))
    risk_ctrl = _clean_text(getattr(s, "risk_control", ""))
    pos_no = _clean_text(getattr(s, "position_no", ""))
    pos_has = _clean_text(getattr(s, "position_has", ""))
    pos_lines: List[str] = []
    if pos_size:
        pos_lines.append(f'**▸ {ui["position"]}**：**{pos_size}**')
    elif entry or risk_ctrl or pos_no or pos_has:
        pos_lines.append(f'**▸ {ui["position"]}**')
    if entry:
        pos_lines.append(f'• {ui["entry"]}：{entry}')
    if risk_ctrl:
        pos_lines.append(f'• <font color="warning">**{ui["risk_ctrl"]}**</font>：{risk_ctrl}')
    if pos_no:
        pos_lines.append(f'• {ui["no_pos"]}：{pos_no}')
    if pos_has:
        pos_lines.append(f'• {ui["has_pos"]}：{pos_has}')
    if pos_lines:
        sections.append("\n".join(pos_lines))

    # Risk-First Checklist
    checklist = getattr(s, "checklist", None)
    if checklist and getattr(checklist, "items", ()):
        summary_s = f' <font color="comment">· {_clean_text(checklist.summary)}</font>' if getattr(checklist, "summary", "") else ""
        c_lines = [f'**▸ {ui["checklist"]}**{summary_s}']
        for it in checklist.items:
            st = getattr(it, "status", "")
            row = f"{_clean_text(it.icon)} {_clean_text(it.text)}"
            if st in ("fail", "warn"):
                c_lines.append(f'• <font color="warning">{row}</font>')
            elif st == "pass":
                c_lines.append(f'• <font color="comment">{row}</font>')
            else:
                c_lines.append(f"• {row}")
        sections.append("\n".join(c_lines))

    # Signal Attribution
    attr = getattr(s, "attribution", None)
    if attr and (getattr(attr, "weights", ()) or getattr(attr, "bull_signal", "") or getattr(attr, "bear_signal", "")):
        a_lines = [f'**▸ {ui["attribution"]}**']
        for w in getattr(attr, "weights", ()) or ():
            a_lines.append(f'`{_unicode_bar(w.pct)}` **{w.pct}%** {_clean_text(w.label)}')
        if getattr(attr, "bull_signal", ""):
            a_lines.append(f'<font color="info">▲ {ui["bull"]}</font>：{_clean_text(attr.bull_signal)}')
        if getattr(attr, "bear_signal", ""):
            a_lines.append(f'<font color="warning">▼ {ui["bear"]}</font>：{_clean_text(attr.bear_signal)}')
        sections.append("\n".join(a_lines))

    # Structured optional context blocks (phase_decision, strategy_synthesis, history)
    for sec in list(getattr(s, "context_sections", ()) or ()):
        sec_lines = [
            _clean_text(sub)
            for ln in (getattr(sec, "lines", ()) or ())
            for sub in str(ln).splitlines()
            if _clean_text(sub)
        ]
        if sec_lines:
            block = [f"**▸ {_clean_text(sec.title)}**"] + [
                f'• <font color="comment">{ln}</font>' for ln in sec_lines
            ]
            sections.append("\n".join(block))

    # Compact Secondary Details (muted grey hierarchy, 100% full data preserved)
    sec_lines: List[str] = []
    kpis = list(getattr(s, "snapshot_items", ()) or ()) + list(getattr(s, "technicals", ()) or ())
    if kpis:
        sec_lines.append(
            f'**{ui["market_tech"]}**：'
            + '<font color="comment">'
            + " · ".join(f"{_clean_text(m.label)} {_clean_text(m.value)}" for m in kpis if m.value)
            + "</font>"
        )
    financials = list(getattr(s, "financials", ()) or ()) + list(getattr(s, "dividend", ()) or ())
    if financials:
        sec_lines.append(
            f'**{ui["financials"]}**：'
            + '<font color="comment">'
            + " · ".join(f"{_clean_text(m.label)} {_clean_text(m.value)}" for m in financials if m.value)
            + "</font>"
        )
    catalysts = [_clean_text(c) for c in (getattr(s, "catalysts", ()) or ()) if _clean_text(c)]
    if catalysts:
        sec_lines.append(f'**✨ {ui["catalysts"]}**：' + "；".join(catalysts))
    for n in list(getattr(s, "news_items", ()) or ()):
        sec_lines.append(f'**{_clean_text(n.label)}**：<font color="comment">{_clean_text(n.value)}</font>')
    if getattr(s, "empty_news_disclosure", ""):
        sec_lines.append(f'<font color="warning">{_clean_text(s.empty_news_disclosure)}</font>')
    if getattr(s, "degraded_dimensions_disclosure", ""):
        sec_lines.append(f'<font color="warning">{_esc_disclosure_text(s.degraded_dimensions_disclosure)}</font>')
    sectors = [_clean_text(sec) for sec in (getattr(s, "sectors", ()) or ()) if _clean_text(sec)]
    if sectors:
        sec_lines.append(f'<font color="comment">{ui["boards"]}：{" / ".join(sectors)}</font>')
    if getattr(s, "data_sources", ""):
        sec_lines.append(f'<font color="comment">{ui["sources"]}：{_clean_text(s.data_sources)}</font>')
    if sec_lines:
        sections.append("\n".join(sec_lines))

    if footer:
        sections.append(f'<font color="comment">{footer}</font>')
    return sections


def render_wecom_markdown_chunks(
    viewmodel: Any,
    *,
    max_bytes: int = 4000,
) -> List[str]:
    """Render a ViewModel into semantic WeCom ``markdown`` chunks ``<= max_bytes`` UTF-8.

    Emits 1 clean message for Market Review and 1 clean message per stock (splitting
    on section boundaries only when an individual stock exceeds ``max_bytes``).
    """
    if viewmodel is None:
        return []

    budget = max(512, min(int(max_bytes or 4000), WECOM_MARKDOWN_MAX_BYTES))
    lang = str(getattr(viewmodel, "report_language", "zh") or "zh").strip().lower()
    ui = _ui(lang)
    is_dashboard = hasattr(viewmodel, "stocks")
    footer_parts = [
        _clean_text(p) for p in (
            getattr(viewmodel, "generated_at", ""),
            ", ".join(getattr(viewmodel, "models_used", ()) or ()),
            getattr(viewmodel, "disclaimer", ""),
        )
        if _clean_text(p)
    ]
    footer = " · ".join(footer_parts)

    if not is_dashboard:
        return _pack_sections_by_bytes(_build_market_review_sections(viewmodel, ui, footer=footer), budget)

    chunks: List[str] = []
    stocks = list(getattr(viewmodel, "stocks", ()) or ())
    market_review = getattr(viewmodel, "market_review", None)

    if market_review is not None:
        chunks.extend(
            _pack_sections_by_bytes(
                _build_market_review_sections(market_review, ui, footer="" if stocks else footer),
                budget,
            )
        )

    if getattr(viewmodel, "summary_only", False) or not stocks:
        title = _clean_text(getattr(viewmodel, "title", "决策日报"))
        hdr = [f"## 📊 {title}"]
        counts: List[str] = []
        if getattr(viewmodel, "buy_count", 0):
            counts.append(f'<font color="info">**{ui["buy"]} {viewmodel.buy_count}**</font>')
        if getattr(viewmodel, "hold_count", 0):
            counts.append(f'<font color="warning">**{ui["hold"]} {viewmodel.hold_count}**</font>')
        if getattr(viewmodel, "sell_count", 0):
            counts.append(f'<font color="warning">**{ui["sell"]} {viewmodel.sell_count}**</font>')
        if counts:
            hdr.append("> " + " · ".join(counts))
        sections = ["\n".join(hdr)]
        for s in stocks:
            sc = f" · **{s.sentiment_score}**" if s.sentiment_score is not None else ""
            one = f'\n<font color="comment">{_clean_text(s.one_sentence)}</font>' if s.one_sentence else ""
            news = _esc_disclosure_text(getattr(s, "empty_news_disclosure", ""))
            sections.append(
                f'{_clean_text(s.signal_emoji)} **{_clean_text(s.name)}** ({_clean_text(s.code)})'
                f' · <font color="{_color_for_action(s.tone)}">**{_clean_text(s.signal_text)}**</font>{sc}{one}'
                + (f'\n<font color="warning">{news}</font>' if news else "")
            )
        if footer:
            sections.append(f'<font color="comment">{footer}</font>')
        chunks.extend(_pack_sections_by_bytes(sections, budget))
        return chunks

    # Full detail mode: dedicated semantic message per stock (no mid-sentence 1/3 splits!)
    report_date = _clean_text(getattr(viewmodel, "report_date", ""))
    total = len(stocks)
    for idx, s in enumerate(stocks, start=1):
        idx_tag = f"{idx}/{total}" if total > 1 else ""
        stock_footer = footer if idx == total else ""
        stock_sections = _build_stock_sections(
            s,
            ui,
            report_date=report_date,
            index_tag=idx_tag,
            footer=stock_footer,
        )
        chunks.extend(_pack_sections_by_bytes(stock_sections, budget))

    return chunks
