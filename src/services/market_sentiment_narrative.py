"""Opt-in LLM narrative layer for A-share closing sentiment snapshots.

Issue #1939: the LLM only explains the rule metrics; it must never modify
them. Narratives live in a dedicated side table (``market_sentiment_narratives``)
so no code path in this module writes the immutable rule snapshot payload.
The LLM input is the read-only stored snapshot of one trading session.
"""

from datetime import date
import json
import logging
import re

from src.analyzer import GeminiAnalyzer
from src.config import get_config
from src.llm.generation_backend import GenerationError
from src.services import market_sentiment as rules
from src.storage import DatabaseManager, MarketSentimentNarrative


logger = logging.getLogger(__name__)

NARRATIVE_FIELDS = ("analysis", "next_day_watch", "risk_notes")
_FIELD_LIMIT = 4000
_LANGUAGE_NAMES = {"zh": "中文", "en": "English", "ko": "한국어"}
_FENCE_PATTERN = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


class NarrativeGenerationError(RuntimeError):
    """The narrative could not be generated; existing fields stay null."""


def narrative_enabled() -> bool:
    return bool(getattr(get_config(), "market_sentiment_narrative_enabled", False))


def get_narrative(session, trade_date: date):
    return session.get(MarketSentimentNarrative, (rules.MARKET, trade_date))


def narrative_data(record: MarketSentimentNarrative | None) -> dict | None:
    if record is None:
        return None
    payload = json.loads(record.payload)
    return {
        "analysis": payload.get("analysis"),
        "next_day_watch": payload.get("next_day_watch"),
        "risk_notes": payload.get("risk_notes"),
        "generated_at": record.created_at.isoformat(),
        "model": payload.get("model"),
    }


def build_prompt(trade_date: date, snapshot_payload: dict) -> str:
    """Read-only prompt: the stored rule snapshot is the only data source."""
    language = getattr(get_config(), "report_language", "zh") or "zh"
    snapshot_json = json.dumps(
        {
            "trade_date": trade_date.isoformat(),
            "quality_status": snapshot_payload.get("quality_status"),
            "metrics": snapshot_payload.get("metrics"),
            "completeness": snapshot_payload.get("completeness"),
        },
        ensure_ascii=False,
    )
    return (
        "你是一名严谨的 A 股市场情绪分析师。下面是一个交易日的收盘情绪快照"
        "（规则指标由确定性公式计算并已落库）。\n"
        "你的任务是只依据这份快照生成叙述性解读，解释指标含义与相互印证关系，"
        "不得改写、补造或外推任何数值；快照中为 null 的指标视为数据缺失，不要猜测，"
        "并在解读中明确说明相关指标缺失。\n"
        f"\n{snapshot_json}\n"
        "\n请输出一个 JSON 对象（用 ```json 围栏包裹），且只包含以下三个字符串键：\n"
        '- "analysis"：当日市场短线情绪状态的综合解读（涨停生态、炸板、宽度等）\n'
        '- "next_day_watch"：下一个交易日值得跟踪的观察要点\n'
        '- "risk_notes"：基于当前指标的风险提示\n'
        f"全文使用{_LANGUAGE_NAMES.get(language, '中文')}。"
    )


def _extract_json_object(text: str) -> str | None:
    """First balanced JSON object, honoring fenced output and string braces."""
    for match in _FENCE_PATTERN.finditer(text):
        candidate = _balanced_object(match.group(1))
        if candidate is not None:
            return candidate
    return _balanced_object(text)


def _balanced_object(text: str) -> str | None:
    start = text.find("{")
    if start < 0:
        return None
    depth, in_string, escaped = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if escaped:
            escaped = False
        elif in_string:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def _clean_field(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:_FIELD_LIMIT] if text else None


def extract_narrative_fields(text: str | None) -> dict:
    """Per-field degradation: valid keys survive, everything else stays null."""
    try:
        data = json.loads(_extract_json_object(text or ""))
    except (TypeError, ValueError, RecursionError):
        return dict.fromkeys(NARRATIVE_FIELDS)
    if not isinstance(data, dict):
        return dict.fromkeys(NARRATIVE_FIELDS)
    return {field: _clean_field(data.get(field)) for field in NARRATIVE_FIELDS}


def generate_narrative(database: DatabaseManager, trade_date: date, *, analyzer=None) -> dict:
    """Generate (or regenerate) the narrative for one stored snapshot.

    Reads the rule snapshot, asks the LLM to explain it, and upserts the
    narrative side table. The rule snapshot row itself is never written.
    """
    with database.session_scope() as session:
        record = rules.get_snapshot(session, trade_date)
        if record is None:
            raise NarrativeGenerationError(f"No sentiment snapshot stored for {trade_date.isoformat()}")
        snapshot_payload = json.loads(record.payload)

    engine = analyzer if analyzer is not None else GeminiAnalyzer()
    if not engine.is_available():
        raise NarrativeGenerationError("LLM analyzer is not available")
    try:
        result = engine.generate_text_with_metadata(
            build_prompt(trade_date, snapshot_payload), max_tokens=2048, temperature=0.3,
        )
    except GenerationError as exc:
        raise NarrativeGenerationError(f"LLM generation failed: {exc}") from exc
    fields = extract_narrative_fields(getattr(result, "text", None))
    if not any(fields[field] for field in NARRATIVE_FIELDS):
        raise NarrativeGenerationError("LLM response did not contain any valid narrative field")

    payload = json.dumps(
        {
            **fields,
            "model": getattr(result, "model", None),
            # Provenance: snapshot version the narrative was generated from.
            # Snapshots are immutable once written, so a mismatch is impossible
            # today; the value keeps future stages honest if that ever changes.
            "definition_version": snapshot_payload.get("definition_version"),
        },
        ensure_ascii=False,
    )
    with database.session_scope() as session:
        existing = get_narrative(session, trade_date)
        action = "overwritten" if existing is not None else "inserted"
        if existing is None:
            session.add(MarketSentimentNarrative(market=rules.MARKET, trade_date=trade_date, payload=payload))
        else:
            existing.payload = payload
    return {"trade_date": trade_date.isoformat(), "action": action}
