"""Opt-in LLM narrative layer for A-share closing sentiment snapshots.

Issue #1939: the LLM only explains the rule metrics; it must never modify
them. Narratives live in a dedicated side table (``market_sentiment_narratives``)
so no code path in this module writes the immutable rule snapshot payload.
The LLM input is the read-only stored snapshot of one trading session,
normalized through the same read view the API serves.
"""

from datetime import date
import json
import logging
import re
import unicodedata

from sqlalchemy.exc import IntegrityError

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
# Membership must be tested against this set, never against a string: `"" in
# "{}[]"` is True in Python (empty substring), which would wrongly reject a
# trailing tail that strips down to nothing.
_BRACKET_CHARS = frozenset("{}[]")
# JSON decoding keeps unpaired UTF-16 surrogates; they cannot be encoded as
# UTF-8 and would fail the whole side-table write (see market_analyzer's
# identical guard for review payloads).
_LONE_SURROGATE_PATTERN = re.compile(r"[\ud800-\udfff]")
_DISCLAIMER = "AI生成，仅供参考，不构成投资建议"


class NarrativeGenerationError(RuntimeError):
    """Generation failed; nothing is written, so existing narrative rows are
    preserved and absent narrative fields stay null."""


def narrative_enabled() -> bool:
    return bool(getattr(get_config(), "market_sentiment_narrative_enabled", False))


def get_narrative(session, trade_date: date):
    return session.get(MarketSentimentNarrative, (rules.MARKET, trade_date))


def narrative_data(record: MarketSentimentNarrative | None) -> dict | None:
    if record is None:
        return None
    try:
        payload = json.loads(record.payload)
    except (TypeError, ValueError, RecursionError):
        logger.warning(
            "Corrupted market sentiment narrative row ignored: %s %s",
            record.market, record.trade_date,
        )
        return None
    if not isinstance(payload, dict):
        logger.warning(
            "Invalid market sentiment narrative payload ignored: %s %s",
            record.market, record.trade_date,
        )
        return None
    # Only this module's write path guarantees clean fields; a row written by
    # anything else (hand edit, foreign tool, older version) can carry
    # non-string values or lone surrogates. Reuse the write-side primitive so
    # read and write cannot drift: bad fields degrade to null per field and
    # never fail the whole snapshot detail with a 500.
    return {
        "analysis": _clean_field(payload.get("analysis")),
        "next_day_watch": _clean_field(payload.get("next_day_watch")),
        "risk_notes": _clean_field(payload.get("risk_notes")),
        "generated_at": record.created_at.isoformat(),
        "model": _clean_field(payload.get("model")),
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
        '- "risk_notes"：基于当前指标的风险提示，末尾附「' + _DISCLAIMER + '」\n'
        f"全文使用{_LANGUAGE_NAMES.get(language, '中文')}。"
    )


def _balanced_span(text: str, start: int) -> tuple[int, int] | None:
    """(start, end) span of the balanced ``{...}``/``[...]`` group opening at
    ``start`` (strings and escapes are skipped)."""
    opener = text[start]
    closer = "}" if opener == "{" else "]"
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
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return start, index + 1
    return None


def _has_later_json_container(text: str, end: int) -> bool:
    """True when any balanced brace/bracket group after ``end`` decodes as
    JSON: a second JSON value follows the object, prose in between
    notwithstanding.

    Spans start on openers (``{``/``[``) only: a stray ``}``/``]`` in prose
    would otherwise be taken as a group start and swallow a later valid group
    (a ``}`` pairs with ``]`` as its closer under an opener-agnostic scan).
    A group that fails to decode advances by one character -- never by its
    whole span -- so an inner valid group is rescanned and an outer non-JSON
    group cannot hide it.
    """
    index = end
    while index < len(text):
        if text[index] not in "{[":
            index += 1
            continue
        span = _balanced_span(text, index)
        if span is None:
            index += 1
            continue
        try:
            json.loads(text[span[0]:span[1]])
        except (TypeError, ValueError, RecursionError):
            pass
        else:
            return True
        index += 1
    return False


def _clean_field(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if _LONE_SURROGATE_PATTERN.search(text):
        # Strip unpaired surrogates only; paired ones already decoded to
        # normal non-BMP characters (e.g. emoji) survive json decoding.
        text = _LONE_SURROGATE_PATTERN.sub("", text).strip()
        if not text:
            return None
    return text[:_FIELD_LIMIT]


def _narrative_fields(data: dict) -> dict | None:
    fields = {field: _clean_field(data.get(field)) for field in NARRATIVE_FIELDS}
    return fields if any(fields.values()) else None


def _stripped_tail(tail: str) -> str:
    """Drop leading whitespace and punctuation (any script) from a tail, but
    never strip the bracket characters {}[] -- a bracket there means another
    JSON container follows the object."""
    index = 0
    while index < len(tail):
        char = tail[index]
        if char in _BRACKET_CHARS:
            break
        if char.isspace() or unicodedata.category(char)[0] in ("P", "Z"):
            index += 1
            continue
        break
    return tail[index:]


def _ends_inside_string(text: str, end: int) -> bool:
    """True when the string-aware scan of ``text[:end]`` ends inside a JSON
    string literal (``"`` toggles, ``\\`` escapes inside one)."""
    in_string = escaped = False
    for char in text[:end]:
        if escaped:
            escaped = False
        elif in_string:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
    return in_string


def _fields_from_candidate(raw: str | None) -> dict | None:
    """Narrative fields from one candidate, or None when unusable.

    Strict single-object contract: the whole candidate must decode to a JSON
    object with at least one cleaned non-empty narrative field. A dict
    without narrative keys is not accepted either, so an earlier candidate
    may still win; any other valid JSON value (list, string, number, bool,
    null) rejects the candidate outright -- never by slicing into it. Slicing
    the first balanced object is only a fallback for text that is not valid
    JSON as a whole, and even then (a) no array opener may precede the
    object anywhere in the text before it (inside a prose string literal
    too) and the '{' must not sit inside a JSON string literal, (b) no
    ']' may follow it anywhere and no JSON container may directly follow
    it (whitespace and punctuation in between are tolerated), (c) the slice
    itself must decode to an object, and (d) no second JSON object or array
    may appear later in the candidate, even behind prose (trailing JSON
    scalars are not containers): a candidate holds exactly one JSON value.
    """
    if raw is None:
        return None
    text = raw.strip()
    try:
        data = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        pass
    else:
        return _narrative_fields(data) if isinstance(data, dict) else None
    start = text.find("{")
    if start < 0:
        return None
    if "[" in text[:start] or _ends_inside_string(text, start):
        # (a) An array opener anywhere before the object -- one inside a
        # prose string literal included, since a ']' in such a literal must
        # not cancel a real '[' -- or an unclosed double quote, which puts
        # the '{' inside a JSON string literal instead of at the top level.
        return None
    span = _balanced_span(text, start)
    if span is None:
        return None
    tail = text[span[1]:]
    if "]" in tail:
        # (b) Any ']' after the object, prose included: the remnant of an
        # array whose opener was dropped or mangled.
        return None
    if _stripped_tail(tail)[:1] in _BRACKET_CHARS:
        # (b) Another JSON container directly follows the object.
        return None
    if _has_later_json_container(text, span[1]):
        # (d) A second JSON value follows the object, even behind prose: a
        # candidate must hold exactly one JSON value.
        return None
    try:
        data = json.loads(text[span[0]:span[1]])
    except (TypeError, ValueError, RecursionError):
        return None
    # (c) The slice itself must be an object.
    return _narrative_fields(data) if isinstance(data, dict) else None


def extract_narrative_fields(text: str | None) -> dict:
    """Per-field degradation: valid keys survive, everything else stays null.

    Fenced candidates are validated last-to-first (the #1584 market-review
    appendix pattern), so a leading example fence cannot shadow the real
    JSON fence; a fenceless response falls back to the whole text. Every
    candidate must be a single JSON object with at least one non-empty
    narrative field (see ``_fields_from_candidate``); when every candidate
    is rejected the all-null return makes ``generate_narrative`` fail before
    any write, so an existing narrative is preserved byte-for-byte.
    """
    if text:
        for fenced in reversed(_FENCE_PATTERN.findall(text)):
            fields = _fields_from_candidate(fenced)
            if fields is not None:
                return fields
        fields = _fields_from_candidate(text)
        if fields is not None:
            return fields
    return dict.fromkeys(NARRATIVE_FIELDS)


def _store_narrative(database: DatabaseManager, trade_date: date, payload: str) -> str:
    """Upsert the side-table row; a lost insert race degrades to overwrite.

    Same recovery shape as the snapshot writer: the in-process lock cannot
    serialize a second OS process, so an IntegrityError means another process
    inserted first and this regeneration simply overwrites it.
    """
    try:
        with database.session_scope() as session:
            existing = get_narrative(session, trade_date)
            if existing is None:
                session.add(MarketSentimentNarrative(
                    market=rules.MARKET, trade_date=trade_date, payload=payload,
                ))
                return "inserted"
            existing.payload = payload
            return "overwritten"
    except IntegrityError:
        with database.session_scope() as session:
            existing = get_narrative(session, trade_date)
            if existing is None:
                raise
            existing.payload = payload
        return "overwritten"


def generate_narrative(database: DatabaseManager, trade_date: date, *, analyzer=None) -> dict:
    """Generate (or regenerate) the narrative for one stored snapshot.

    Reads the rule snapshot through the API's normalized view, asks the LLM
    to explain it, and upserts the narrative side table. The rule snapshot
    row itself is never written. A failure raises before any write, so an
    existing narrative is preserved.
    """
    if not narrative_enabled():
        raise NarrativeGenerationError(
            "Market sentiment narrative generation is disabled "
            "(set MARKET_SENTIMENT_NARRATIVE_ENABLED=true to enable it)"
        )
    with database.session_scope() as session:
        record = rules.get_snapshot(session, trade_date)
        if record is None:
            raise NarrativeGenerationError(f"No sentiment snapshot stored for {trade_date.isoformat()}")
        # M1: serve the LLM the same normalized read view as the API, so
        # legacy snapshots (breadth without collection time) reach the prompt
        # as partial/null instead of their raw stored shape.
        view = rules.snapshot_data(record)

    engine = analyzer if analyzer is not None else GeminiAnalyzer()
    if not engine.is_available():
        raise NarrativeGenerationError("LLM analyzer is not available")
    try:
        result = engine.generate_text_with_metadata(
            build_prompt(trade_date, view), max_tokens=2048, temperature=0.3,
        )
    except GenerationError as exc:
        raise NarrativeGenerationError(f"LLM generation failed: {exc}") from exc
    # The default LiteLLM backend returns an empty GenerationResult (text="",
    # diagnostics.reason="all_models_failed") when every configured model
    # failed, so callers can implement their own fallback. That is an upstream
    # outage, not a malformed model output: surface the backend reason instead
    # of the misleading "no valid narrative field" format error.
    diagnostics = getattr(result, "diagnostics", None) or {}
    failure_reason = diagnostics.get("reason")
    if failure_reason and not getattr(result, "text", None):
        details = [f"reason={failure_reason}"]
        if diagnostics.get("last_model"):
            details.append(f"last_model={diagnostics['last_model']}")
        raise NarrativeGenerationError(
            "LLM generation backend failed before returning any text (" + ", ".join(details) + ")"
        )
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
            "definition_version": view.get("definition_version"),
        },
        ensure_ascii=False,
    )
    action = _store_narrative(database, trade_date, payload)
    return {"trade_date": trade_date.isoformat(), "action": action}
