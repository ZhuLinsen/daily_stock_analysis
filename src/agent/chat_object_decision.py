"""Pure Chat object evidence and decisions; no storage, configuration or I/O.

All positions refer to one NFKC text view. Name casefold expansions are mapped
back into that view, so names and code tokens never use different offsets.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
import unicodedata
from typing import Any, Mapping, Optional

from src.agent.stock_scope import (
    StockIdentity, _has_ascii_token_boundaries, extract_stock_code_spans,
    _STRONG_COMPARE_PATTERN, _WEAK_COMPARE_HINT_PATTERN, _CHOICE_COMPARE_PATTERN,
    _has_strong_compare, _is_compare_message, _is_strong_compare_match,
)
from src.data.stock_mapping import (
    STOCK_ENGLISH_NAME_MAP,
    STOCK_NAME_MAP,
    lookup_static_stock_name,
)
from src.services.stock_list_parser import IndexRegistry


@dataclass(frozen=True)
class ObjectMention:
    start: int
    end: int
    raw: str
    kind: str
    identities: tuple[StockIdentity, ...]

    @property
    def identity(self) -> Optional[StockIdentity]:
        return self.identities[0] if len(self.identities) == 1 else None


@dataclass(frozen=True)
class ObjectDecision:
    kind: str  # maintain | confirm | compare | clarify
    target: Optional[ObjectMention] = None
    participants: tuple[StockIdentity, ...] = ()
    changes_target: bool = False  # affirmative but unconfirmed change, for legacy recovery


def validate_chat_identity(token: str, registry: IndexRegistry, lookup: dict) -> StockIdentity:
    identity = StockIdentity.from_code(token, registry)
    if not registry._entries and re.fullmatch(r"(?i)(?:(?:sh|sz|csi)\d{6}|\d{6}\.(?:sh|sz|csi))", token):
        rows = lookup["codes"].get(token.upper(), ())
        if not any(kind == "stock" and StockIdentity.from_code(code, registry) == identity
                   for code, _name, kind in rows):
            raise ValueError("Explicit index identity cannot be validated")
    return identity


def _catalog_identity(code: str, kind: str, registry: IndexRegistry, lookup: dict) -> Optional[StockIdentity]:
    """Resolve a catalogue row without treating part of its ticker as a market prefix."""
    try:
        identity = validate_chat_identity(code, registry, lookup)
    except ValueError:
        return None
    if identity.asset_type != kind:
        return None
    # USBPRH in the catalogue cannot serve as evidence for BPRH.
    if kind == "stock" and re.fullmatch(r"[A-Z]+", code) and identity.canonical_id != code:
        return None
    return identity


def _iter_literal_spans(haystack: str, needle: str):
    """Yield non-overlapping (start, end) spans matching re.finditer(re.escape(needle), haystack)."""
    if not needle:
        return
    start = 0
    step = len(needle)
    while True:
        pos = haystack.find(needle, start)
        if pos < 0:
            break
        end = pos + step
        yield pos, end
        start = end


def _iter_matching_names(lookup: Mapping[str, Any], folded: str):
    """Yield (name, rows) pairs present in folded, preserving lookup['names'] order."""
    names = lookup["names"]
    if not folded or not names:
        return
    buckets = lookup.get("names_by_first_char")
    if isinstance(names, MappingProxyType) and isinstance(buckets, Mapping):
        hits: list[tuple[int, str]] = []
        for ch in dict.fromkeys(folded):
            for idx, name in buckets.get(ch, ()):
                if name in folded:
                    hits.append((idx, name))
        if len(hits) > 1:
            hits.sort()
        for _idx, name in hits:
            rows = names.get(name)
            if rows is not None:
                yield name, rows
        return
    for name, rows in names.items():
        if name and name in folded:
            yield name, rows


def object_mentions(text: str, registry: IndexRegistry, lookup: dict) -> tuple[ObjectMention, ...]:
    """Retain failed/ambiguous evidence at its own location, not a global flag."""
    mentions = []
    full_name_spans = []
    for start, end, raw in extract_stock_code_spans(text):
        try:
            identities = (validate_chat_identity(raw, registry, lookup),)
        except ValueError:
            identities = ()
        mentions.append(ObjectMention(start, end, raw, "code", identities))
    codes = tuple(mentions)
    folded, positions = "", []
    for offset, char in enumerate(text):
        part = char.casefold()
        folded += part
        positions.extend([offset] * len(part))
    for name, rows in _iter_matching_names(lookup, folded):
        for occ_start, occ_end in _iter_literal_spans(folded, name):
            start, end = positions[occ_start], positions[occ_end - 1] + 1
            if (not _has_ascii_token_boundaries(text, start, end)
                    and not any(code.end == start or code.start == end for code in codes)):
                continue
            candidates = []
            for code, _label, kind in rows:
                identity = _catalog_identity(code, kind, registry, lookup)
                if identity is not None and identity not in candidates:
                    candidates.append(identity)
            adjacent = []
            for code in codes:
                gap = (text[code.end:start] if code.end <= start else
                       text[end:code.start] if code.start >= end else None)
                if (gap is not None and re.fullmatch(r"[\s():：（）]*", gap)
                        and code.identity in candidates and code.identity not in adjacent):
                    adjacent.append(code.identity)
            identities = tuple(adjacent if len(adjacent) == 1 else candidates)
            mentions.append(ObjectMention(start, end, text[start:end], "name", identities))
            # Check the original rows: an adjacent code can narrow a shared alias.
            if identities and (len(rows) == 1 or any(
                unicodedata.normalize("NFKC", label).strip().casefold() == name
                for _code, label, _kind in rows
            )):
                full_name_spans.append((start, end))
    # A full name or unique alias is one lexical object. Its embedded aliases or
    # ticker-like fragments must not manufacture another discussion target.
    # Separate mentions, equal spans and partial overlaps retain their evidence.
    mentions = [mention for mention in mentions if not any(
        start <= mention.start and mention.end <= end
        and (start, end) != (mention.start, mention.end)
        for start, end in full_name_spans
    )]
    # Overlapping different name facts remain locally ambiguous. Equal facts
    # may coexist (code + adjacent name); they never erase a repeat elsewhere.
    original = tuple(mentions)
    for index, mention in enumerate(original):
        if any(other.start < mention.end and mention.start < other.end
               and set(other.identities) != set(mention.identities) for other in original):
            mentions[index] = ObjectMention(mention.start, mention.end, mention.raw, mention.kind, ())
    return tuple(sorted(mentions, key=lambda item: (item.start, item.end)))


_OPERATIONS = re.compile(r"换成|改看|切换到|分析|看看|研究|诊断|看")
_COMPARE_OPS = re.compile(r"比较|对比|比一比|(?<![A-Za-z0-9_])compare(?![A-Za-z0-9_])", re.IGNORECASE)
_ENGLISH_DENIED_OPS = re.compile(
    r"(?<![A-Za-z0-9_])(?:analyze|check|look[ \t]+at|switch[ \t]+to|include|add|mention|touch|use)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_PRIOR_OP_BOUNDARY = re.compile(
    r"换成|改看|切换到|分析|看看|研究|诊断|看|比较|对比|比一比|"
    r"(?<![A-Za-z0-9_])(?:compare|analyze|check|look[ \t]+at|switch[ \t]+to|include|add|mention|touch|use)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_SWITCHES = {"换成", "改看", "切换到"}
_SENTENCE_BREAK = re.compile(r"[。！？!?；;\n]|\.(?=\s|$)")
_CLAUSE = re.compile(r"[，。！？!?；;,\n]|\.(?=\s|$)|而是|但是|但|不过")
_ABBREV_BEFORE_DOT = re.compile(r"(?<![A-Za-z0-9_])(?:vs|inc|corp|ltd|co|st|mr|mrs|ms|dr|jr|sr|no|approx|etc|e\.g|i\.e)$", re.IGNORECASE)
_ENGLISH_EXCLUSION_MARKER = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:but|and)[ \t]+not(?![ \t]+only\b)|except(?:[ \t]+for)?|"
    r"excluding|without|rather[ \t]+than|instead[ \t]+of|not(?![ \t]+only\b))(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_ASIDE = re.compile(_CLAUSE.pattern + r"|顺带|顺便|另外|然后|并(?:且)?(?:比较|对比)")
_CONDITIONAL_MARKER = re.compile(
    r"如果|假如|假设|倘若|若是|除非|(?:^|[\s，,；;])若"
    r"|(?<![A-Za-z0-9_])(?:if|unless|whether|assuming|suppose|supposing)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_UNCERTAIN_MODAL_MARKER = re.compile(r"是否|要不要|能否|可否|为什么")
_ATTRIBUTION_MARKER = re.compile(
    r"他说|她说|引用|(?<![A-Za-z0-9_])(?:he|she|they)[ \t]+said(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_DIRECT_DENIAL_PREFIX = re.compile(
    r"(?:不要|别|不想|不必|不用|无需|不需要|没必要|无须|禁止|不打算|不准备|不考虑|不可能|不应该|不该|暂不|不再)"
    r"[^，。！？!?；;,\n]*$"
    r"|(?<![A-Za-z0-9_])(?:do[ \t]+not|don't|dont|doesn't|didn't|didnt|won't|wont|"
    r"can't|cant|cannot|shouldn't|wouldn't|couldn't|never|stop|avoid|no[ \t]+longer|not[ \t]+to|not)"
    r"(?![A-Za-z0-9_])[^，。！？!?；;,\n]*$",
    re.IGNORECASE,
)
_COORD_CONJ_SUFFIX = re.compile(
    r"(?:(?:或者|或|及|以及|、|和|与|并|并且|还是)(?:\s*(?:再|还|也|去|继续|顺便|同时|随便|盲目))*"
    r"|(?<![A-Za-z0-9_])(?:or|and|nor)(?![A-Za-z0-9_])(?:[ \t]+(?:even|also|still|ever|further|again|just|simply))*)\s*$",
    re.IGNORECASE,
)
_TRAILING_EN_CONDITIONAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:only[ \t]+)?(?:if|unless|whether|assuming|suppose|supposing|provided[ \t]+that)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_DEGREE_ADVERB_BIJIAO_FOLLOW = re.compile(
    r"^(?:[\u4e00-\u9fff]{1,4}的|"
    r"(?:热门|火热|稳健|安全|危险|便宜|划算|合理|看好|关注|推荐|乐观|悲观|谨慎|"
    r"明显|常见|重要|偏高|偏低|适合|值得|容易|困难|突出|强劲|疲软|低迷|活跃|"
    r"温和|均衡|极端|保守|激进|贵|高|低|好|差|强|弱|大|小|多|少|稳))"
)
_CONTEXTUAL_MACRO_OR_TECH_TICKERS = frozenset({
    "AI", "API", "EV", "PMI", "ROIC", "WACC", "EMA", "SMA", "ATR", "MTD", "WOW", "CNH", "ETN",
})
_EN_NON_STOCK_NOUN_FOLLOW = re.compile(
    r"^[ \t]+(?:growth|inflation|rate|rates|data|numbers|report|policy|index|"
    r"yield|yields|demand|supply|spending|output|deficit|surplus|jobs|wages|"
    r"sales|margin|margins|cycle|cycles|risk|risks|trend|trends|level|levels|"
    r"target|targets|forecast|forecasts|surprise|print|prints|release|releases|"
    r"metrics|multiples?|ratios?|valuation|adoption|capex|infrastructure|"
    r"sector|industry|bubble|usage|calls|latency|traffic)\b"
)
_EN_COMPARE_SINGLE_PREPOSITION = re.compile(
    r"(?<![A-Za-z0-9_])(?:with|to|against|vs\.?|versus)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_DOUBLE_NEGATION_OR_SUGGESTION = re.compile(
    r"(?:不[得能可敢会愿是要]不|不可能不|不应该不|不该不|并非不|并不是不|未尝不|"
    r"无不|莫不|没有?理由不|要不|何不)(?:再|先|继续)?\s*$"
)
_ENGLISH_REQUEST = re.compile(
    r"\s*(?:please[ \t]+)?analyze[ \t]+"
    r"(?:(?P<label>\S[^\n]*?)\()?"
    r"(?P<code>[\w.^-]*[\w^-])(?(label)\))"
    r"(?:[ \t]+in[ \t]+depth)?[.!。]?\s*",
    re.IGNORECASE,
)
_CORPORATE_SUFFIX = re.compile(
    r"(?:[ \t]*,[ \t]*|[ \t]+)(?:"
    r"inc\.?|corp\.?|corporation|ltd\.?|limited|llc|l\.l\.c\.|plc|p\.l\.c\.|"
    r"co\.?|&\s*co\.?|company|holdings?|group|adr(?:\s+\d+:\d+)?|"
    r"spn\.?\s*adr(?:\s+\d+:\d+)?|class\s+[a-z]|"
    r"n\.v\.|nv|s\.a\.|sa|se|ag|l\.p\.|lp"
    r")\s*$",
    re.IGNORECASE,
)
_INDEX_NAME_TRAILER = re.compile(
    r"(?:[ \t]+(?:'[a-z]'|[a-z]|\((?:nas|nys|otc|ase|arca|bats)\)))\s*$",
    re.IGNORECASE,
)
_ENGLISH_LABEL_DISALLOWED_PUNCT = re.compile(r"[,，;；!?！？:：\"“”‘’「」()\r\n]")
_ENGLISH_LABEL_CLAUSE_WORDS = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:"
    r"if|only|unless|whether|when|while|whenever|assuming|suppose|supposing|"
    r"provided|once|approved|after|before|until|during|should|would|could|might|"
    r"may|can|not|no|never|don't|dont|without|instead|rather|except|but|however|"
    r"although|though|because|since|or|vs|versus|compare|analyze|switch|change|"
    r"keep|active|there|is|are|was|were|be|been|do|does|did|my|our|your|his|"
    r"her|their|me|us|him|them|he|she|they|someone|said|told|asked|ask|quote|"
    r"quoted|about|want|wants|need|needs|think|thinks|buy|sell|hold|check|why|"
    r"what|how|where"
    r")(?![A-Za-z0-9_]))"
    r"|(?:如果|假如|假设|除非|是否|要不要|能否|可否|不要|别|不想|不必|不用|无需|不需要|禁止|"
    r"不分析|暂不|不再|或者|还是|比较|对比|他说|她说|引用|仅在|空仓|主标的)",
    re.IGNORECASE,
)
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_CJK_CLAUSE_CHARS = re.compile(r"[仅只在时当若如否不没无别吗呢的了后前请先再才就也都还把被给和与或但而因为所，。：；？！]")
_ENGLISH_NAME_CONNECTORS = frozenset({"&", "of", "and", "for", "de", "la", "van", "von", "the"})
_OBJECT_QUESTION = re.compile(r"\s*(?:现在|目前|当前)?(?:还)?(?:(?:能|可以|适合|值得)(?:买|卖|持有|投资)|(?:有)?什么|怎么样|如何)")
_SUBJECT_QUESTION_PREFIX = re.compile(
    r"\s*(?:(?:另外|还有|并且|以及|顺便|顺带)\s*)?"
    r"(?:(?:请问|想问|再问|问|咨询|请教)(?:一下子|一下|下)?\s*)?"
)
_PREDICATE_WORTH_PATTERN = re.compile(
    r"(?:哪个|哪只|哪支|哪一只|哪一支|哪一个|哪家|哪股|谁)[\u4e00-\u9fff]{0,4}(?:还|更|最|不|值不|是否|到底|究竟)?\s*值得(?:买|卖|持有|投资)"
    r"|(?:现在|目前|当前|它|这只|这个|这支|该股)\s*(?:股票|标的)?\s*(?:还|更|最|不|值不|是否|到底|究竟)?\s*值得(?:买|卖|持有|投资)"
    r"|(?:还|更|最|最不|不|值不|是否|到底|究竟|还值不)\s*值得(?:买|卖|持有|投资)"
)
_WORTH_MA_PATTERN = re.compile(r"值得(?:买|卖|持有|投资)吗")
_EXPLICIT_TARGET_BEFORE_WORTH = re.compile(
    r"(?:(?:分析|看看|看|研究|诊断|改看|换成|切换到|比较|对比)(?:一下子|一下|下)?|[和与跟同、])\s*$"
)
_STATIC_NAME_TO_CODES: dict[str, tuple[str, ...]] = {}
for _static_code, _static_name in STOCK_NAME_MAP.items():
    _norm_static_name = unicodedata.normalize("NFKC", _static_name).strip().casefold()
    if _norm_static_name and _static_code not in _STATIC_NAME_TO_CODES.get(_norm_static_name, ()):
        _STATIC_NAME_TO_CODES[_norm_static_name] = _STATIC_NAME_TO_CODES.get(_norm_static_name, ()) + (_static_code,)
for _static_code, _en_aliases in STOCK_ENGLISH_NAME_MAP.items():
    for _en_alias in _en_aliases:
        _stripped_alias = _CORPORATE_SUFFIX.sub("", _en_alias.strip()).strip()
        for _variant in (_en_alias, _stripped_alias):
            _norm_en = unicodedata.normalize("NFKC", _variant).strip().casefold()
            if _norm_en and _static_code not in _STATIC_NAME_TO_CODES.get(_norm_en, ()):
                _STATIC_NAME_TO_CODES[_norm_en] = _STATIC_NAME_TO_CODES.get(_norm_en, ()) + (_static_code,)


def _is_sentence_dot(text: str, dot_pos: int) -> bool:
    """Return True when '.' at dot_pos ends an English sentence, not 'vs.'/'Inc.'."""
    before = text[:dot_pos]
    if _ABBREV_BEFORE_DOT.search(before):
        return False
    return True


def _clause_boundaries(text: str, end_pos: Optional[int] = None) -> list[re.Match]:
    limit = len(text) if end_pos is None else end_pos
    out: list[re.Match] = []
    for match in _CLAUSE.finditer(text, 0, limit):
        if match.group() == "." and not _is_sentence_dot(text, match.start()):
            continue
        out.append(match)
    return out


def _sentence_start(text: str, pos: int) -> int:
    for match in reversed(list(_SENTENCE_BREAK.finditer(text[:pos]))):
        if match.group() == "." and not _is_sentence_dot(text, match.start()):
            continue
        if match.group() == "\n":
            before = text[:match.start()].rstrip(" \t")
            if before.endswith(("，", ",", ":", "：")):
                continue
        return match.end()
    return 0


def _sentence_end(text: str, pos: int) -> int:
    for match in _SENTENCE_BREAK.finditer(text, pos):
        if match.group() == "." and not _is_sentence_dot(text, match.start()):
            continue
        if match.group() == "\n":
            before = text[:match.start()].rstrip(" \t")
            if before.endswith(("，", ",", ":", "：")):
                continue
        return match.start()
    return len(text)


def _is_degree_adverb_bijiao(text: str, match: re.Match, mentions: tuple[ObjectMention, ...]) -> bool:
    """Return True when '比较' is a degree adverb (e.g. '比较热门的'), not a compare verb."""
    if match.group() != "比较":
        return False
    end = match.end()
    if any(m.start == end for m in mentions):
        return False
    follow = _DEGREE_ADVERB_BIJIAO_FOLLOW.match(text[end:])
    if not follow:
        return False
    follow_end = end + follow.end()
    if any(end <= m.start < follow_end for m in mentions):
        return False
    return True


def _mask_spans(text: str, start: int, end: int, spans: tuple[tuple[int, int], ...]) -> str:
    segment = text[start:end]
    if not segment or not spans:
        return segment
    chars = list(segment)
    for span_start, span_end in spans:
        overlap_start = max(span_start, start)
        overlap_end = min(span_end, end)
        if overlap_start < overlap_end:
            for idx in range(overlap_start - start, overlap_end - start):
                chars[idx] = "_"
    return "".join(chars)


def _has_open_ascii_quote(text: str, pos: int) -> bool:
    if text[:pos].count('"') % 2:
        return True
    # Track single-quoted spans message-wide (including inner whitespace like
    # "' 分析600519 '") while ignoring contractions (Apple's, don't) and
    # plural possessives (investors').
    in_single = False
    for idx in range(pos):
        if text[idx] != "'":
            continue
        prev_ch = text[idx - 1] if idx > 0 else ""
        next_ch = text[idx + 1] if idx + 1 < len(text) else ""
        prev_alnum = prev_ch.isascii() and prev_ch.isalnum()
        next_alnum = next_ch.isascii() and next_ch.isalnum()
        if prev_alnum and next_alnum:
            continue
        if not in_single and prev_ch in ("s", "S") and not next_alnum:
            continue
        in_single = not in_single
    return in_single


def _qualification(text: str, operation, name_spans: tuple[tuple[int, int], ...] = ()) -> tuple[str, str]:
    pos = operation.start() if callable(getattr(operation, "start", None)) else operation.start
    sentence_start = _sentence_start(text, pos)
    sentence_end = _sentence_end(text, pos)
    masked_sentence_prefix = _mask_spans(text, sentence_start, pos, name_spans)
    masked_sentence_suffix = _mask_spans(text, pos, sentence_end, name_spans)

    boundaries = _clause_boundaries(text, pos)
    left = boundaries[-1].end() if boundaries else 0
    prefix = text[left:pos]
    clause_end = len(text)
    for next_match in _CLAUSE.finditer(text, pos):
        if next_match.group() == "." and not _is_sentence_dot(text, next_match.start()):
            continue
        clause_end = next_match.start()
        break
    masked_clause_suffix = _mask_spans(text, pos, clause_end, name_spans)

    # Quotation marks, conditionals (leading, same-clause trailing, or trailing
    # English conditional clauses), outer attribution, and outer modal/question
    # scope govern the whole sentence across commas, "而是", "但", and "不过".
    if (
        any(text.rfind(opening, 0, pos) > text.rfind(closing, 0, pos)
            for opening, closing in (("“", "”"), ("「", "」"), ("‘", "’")))
        or _has_open_ascii_quote(text, pos)
    ):
        return "uncertain", prefix
    if (
        _CONDITIONAL_MARKER.search(masked_sentence_prefix)
        or _CONDITIONAL_MARKER.search(masked_clause_suffix)
        or _TRAILING_EN_CONDITIONAL.search(masked_sentence_suffix)
        or _UNCERTAIN_MODAL_MARKER.search(masked_sentence_prefix)
        or _ATTRIBUTION_MARKER.search(masked_sentence_prefix)
    ):
        return "uncertain", prefix

    # Scope local denial prefixes to the slice after any earlier non-coordinated
    # operation verb in the same clause; coordinated verbs ("不看600519或分析000858",
    # "不要看600519或者再分析000858", "Don't analyze or even compare AAPL and TSLA")
    # inherit the preceding coordinated operation's denial directly.
    local_start = left
    coordinated_prior = None
    for prior in _PRIOR_OP_BOUNDARY.finditer(text, left, pos):
        if any(s <= prior.start() and prior.end() <= e for s, e in name_spans):
            continue
        if _COORD_CONJ_SUFFIX.search(text[prior.end():pos]):
            coordinated_prior = prior
            continue
        coordinated_prior = None
        local_start = prior.end()
    if coordinated_prior is not None and _qualification(text, coordinated_prior, name_spans)[0] == "denied":
        return "denied", prefix
    local_prefix = text[local_start:pos]

    if _DIRECT_DENIAL_PREFIX.search(local_prefix) and not _DOUBLE_NEGATION_OR_SUGGESTION.search(local_prefix):
        return "denied", prefix
    if re.search(r"不(?:再)?\s*$", local_prefix) and not _DOUBLE_NEGATION_OR_SUGGESTION.search(local_prefix):
        return "denied", prefix
    if _has_strong_compare(local_prefix):
        return "comparison", prefix
    return "affirmative", prefix


def _target(text: str, operation, mentions, end_limit: Optional[int] = None) -> tuple[Optional[ObjectMention], bool]:
    start = operation.end()
    limit = len(text) if end_limit is None else min(end_limit, len(text))
    end = limit
    for boundary in _ASIDE.finditer(text, start, limit):
        if boundary.group() == "." and not _is_sentence_dot(text, boundary.start()):
            continue
        end = boundary.start()
        break
    targets = [item for item in mentions if start <= item.start and item.end <= end]
    if not targets:
        return None, False
    first = targets[0].start
    if not re.fullmatch(r"\s*(?:一下子|一下|下)?\s*[:：（）]*(?:(?:股票|指数|标的)\s*)?", text[start:first]):
        return None, False
    identities = {item.identity for item in targets}
    if None in identities or len(identities) != 1 or re.search(r"或者|或|还是", text[start:end]):
        return None, True
    # Prefer code evidence only at the target, never a source-side equal code.
    return next((item for item in targets if item.kind == "code"), targets[0]), True


def _strip_corporate_suffixes(label: str, *, include_index_trailers: bool = False) -> str:
    value = label.strip()
    while value:
        updated = _CORPORATE_SUFFIX.sub("", value).strip()
        if include_index_trailers and updated == value:
            updated = _INDEX_NAME_TRAILER.sub("", value).strip()
        if updated == value:
            break
        value = updated
    return value


def _strip_leading_article(label: str) -> str:
    return re.sub(r"(?i)^the[ \t]+", "", label.strip()).strip()


def _lookup_name_matches_code(
    name_key: str,
    code_identity: StockIdentity,
    registry: IndexRegistry,
    lookup: dict,
) -> Optional[bool]:
    """Return True/False if name_key is in lookup['names'], or None if unindexed."""
    rows = lookup["names"].get(name_key.casefold(), ())
    if not rows:
        return None
    return any(
        _catalog_identity(raw, kind, registry, lookup) == code_identity
        for raw, _label, kind in rows
    )


def _registered_labels_for_code(code: ObjectMention, lookup: dict) -> list[str]:
    identity = code.identity
    if identity is None:
        return []
    seen: list[str] = []
    keys = [
        code.raw.upper(),
        identity.stock_code.upper(),
        identity.canonical_id.upper(),
    ]
    for key in dict.fromkeys(keys):
        for _raw, reg_label, kind in lookup["codes"].get(key, ()):
            if kind == identity.asset_type and reg_label and reg_label not in seen:
                seen.append(reg_label)
        static_name = lookup_static_stock_name(key)
        if static_name and static_name not in seen:
            seen.append(static_name)
        for en_alias in STOCK_ENGLISH_NAME_MAP.get(key, ()):
            if en_alias and en_alias not in seen:
                seen.append(en_alias)
    return seen


def _static_name_conflicts_code(
    label: str,
    code_identity: StockIdentity,
    registry: IndexRegistry,
    lookup: dict,
) -> bool:
    static_codes = _STATIC_NAME_TO_CODES.get(label.casefold(), ())
    if not static_codes:
        return False
    for static_code in static_codes:
        try:
            if validate_chat_identity(static_code, registry, lookup) == code_identity:
                return False
        except ValueError:
            continue
    return True


def _is_valid_ascii_display_name(core: str) -> bool:
    if not core or _ENGLISH_LABEL_DISALLOWED_PUNCT.search(core):
        return False
    # Reject sentence-breaking periods (". " or trailing ".") while allowing
    # domain-like names ("Amazon.com") or initials ("J.P.").
    if re.search(r"\.(?:\s|$)", core):
        return False
    if _ENGLISH_LABEL_CLAUSE_WORDS.search(core):
        return False
    tokens = core.split()
    if not tokens or len(tokens) > 6:
        return False
    for idx, token in enumerate(tokens):
        lower = token.casefold()
        if lower in _ENGLISH_NAME_CONNECTORS:
            if idx == 0 and lower != "the":
                return False
            if idx == len(tokens) - 1:
                return False
            continue
        # Proper-noun / brand token: starts with uppercase or digit, or CamelCase
        # brand like eBay / iPhone; reject plain lowercase prose words.
        if token[0].islower() and not any(ch.isupper() for ch in token[1:]):
            return False
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9&'.+/-]*", token):
            return False
    return True


def _english_request(text: str, mentions, registry: IndexRegistry, lookup: dict) -> Optional[ObjectDecision]:
    """Match a complete code request or the Web report's name(code) form."""
    request = _ENGLISH_REQUEST.fullmatch(text)
    if not request:
        return None
    code = next((m for m in mentions if m.kind == "code"
                 and (m.start, m.end) == request.span("code")), None)
    if not code or not code.identity:
        return None
    if request["label"]:
        label = request["label"].strip()
        if not label:
            return None
        # 1) Exact registered name hit (including bundled names with inner
        #    parentheses like "ADOBE (NAS)" or "香格里拉(亚洲)").
        exact_match = _lookup_name_matches_code(label, code.identity, registry, lookup)
        if exact_match is not None:
            return ObjectDecision("confirm", target=code, changes_target=True) if exact_match else ObjectDecision("clarify")

        # 2) Strip corporate suffixes first so uppercase display names like
        #    "APPLE, Inc.(AAPL)" or static aliases like "苹果(AAPL)" / "英伟达(NVDA)"
        #    match before partial code/name conflict checks.
        label_start, label_end = request.span("label")
        label_mentions = [
            m for m in mentions if label_start <= m.start and m.end <= label_end
        ]
        core = _strip_corporate_suffixes(label)
        core_no_article = _strip_leading_article(core)
        for candidate in dict.fromkeys((core, core_no_article)):
            if candidate and candidate.casefold() != label.casefold():
                stripped_match = _lookup_name_matches_code(candidate, code.identity, registry, lookup)
                if stripped_match is not None:
                    return (
                        ObjectDecision("confirm", target=code, changes_target=True)
                        if stripped_match
                        else ObjectDecision("clarify")
                    )

        registered_labels = _registered_labels_for_code(code, lookup)
        registered_cores = {
            _strip_leading_article(_strip_corporate_suffixes(reg_label, include_index_trailers=True)).casefold()
            for reg_label in registered_labels
        }
        registered_cores.discard("")
        compact_registered_cores = {re.sub(r"\s+", "", item) for item in registered_cores}
        if (
            core_no_article.casefold() in registered_cores
            or re.sub(r"\s+", "", core_no_article.casefold()) in compact_registered_cores
        ):
            return ObjectDecision("confirm", target=code, changes_target=True)

        # 3) Any conflicting code/name mention or conflicting STOCK_NAME_MAP
        #    alias inside an unindexed label is ambiguous.
        if (
            any(m.identity != code.identity for m in label_mentions)
            or _static_name_conflicts_code(label, code.identity, registry, lookup)
            or _static_name_conflicts_code(core_no_article, code.identity, registry, lookup)
        ):
            return ObjectDecision("clarify")

        # 4) Truly unindexed label: reject punctuation, sentence breaks, and
        #    conditional/prose keywords across BOTH CJK and ASCII labels.
        if (
            _ENGLISH_LABEL_DISALLOWED_PUNCT.search(core)
            or re.search(r"\.(?:\s|$)", core)
            or _ENGLISH_LABEL_CLAUSE_WORDS.search(label)
        ):
            return None

        same_mentions = [m for m in label_mentions if m.identity == code.identity]
        if same_mentions:
            before_match = text[label_start:same_mentions[0].start].strip()
            after_match = text[same_mentions[-1].end:label_end].strip()
            if before_match.lower() not in ("", "the"):
                return None
            if after_match and _strip_corporate_suffixes("X " + after_match) != "X":
                return None

        if _CJK_CHAR.search(label):
            # Unindexed CJK (or mixed EN+CJK) text before "(CODE)" must not
            # contain lowercase English prose words or CJK clause characters.
            ascii_words = re.findall(r"[A-Za-z]+", core)
            if any(word[0].islower() and not any(ch.isupper() for ch in word[1:]) for word in ascii_words):
                return None
            if registered_labels or _CJK_CLAUSE_CHARS.search(label) or len(label) > 12:
                return None
        else:
            if not _is_valid_ascii_display_name(core):
                return None
            # When the code already has Latin registered names in the index, an
            # unindexed ASCII label must share at least one meaningful word with
            # a registered name rather than arbitrary Title-Case prose.
            latin_reg_words = {
                word
                for reg_label in registered_labels
                if not _CJK_CHAR.search(reg_label)
                for word in re.findall(r"[a-z0-9]{2,}", reg_label.casefold())
                if word not in _ENGLISH_NAME_CONNECTORS
            }
            if latin_reg_words:
                core_words = {
                    word
                    for word in re.findall(r"[a-z0-9]{2,}", core_no_article.casefold())
                    if word not in _ENGLISH_NAME_CONNECTORS
                }
                if not (core_words & latin_reg_words):
                    return None
    return ObjectDecision("confirm", target=code, changes_target=True)


def _filter_predicate_name_mentions(text: str, mentions: tuple[ObjectMention, ...]) -> tuple[ObjectMention, ...]:
    """Drop name mentions consumed inside Chinese buy/compare predicates (e.g. '值得买')."""
    if not mentions:
        return mentions
    predicate_spans: list[tuple[int, int]] = []
    for mention in mentions:
        question = _OBJECT_QUESTION.match(text, mention.end)
        if question is not None and question.end() > mention.end:
            predicate_spans.append((mention.end, question.end()))
    for match in _PREDICATE_WORTH_PATTERN.finditer(text):
        predicate_spans.append((match.start(), match.end()))
    for match in _WORTH_MA_PATTERN.finditer(text):
        if not _EXPLICIT_TARGET_BEFORE_WORTH.search(text[:match.start()]):
            predicate_spans.append((match.start(), match.end()))
    if not predicate_spans:
        return mentions
    return tuple(
        mention for mention in mentions
        if mention.kind != "name"
        or not any(span_start <= mention.start and mention.end <= span_end for span_start, span_end in predicate_spans)
    )


def _filter_english_compare_noise(
    text: str,
    compare_local: list[ObjectMention],
    lookup: dict,
) -> list[ObjectMention]:
    """Filter macro/tech prose acronyms followed by non-stock nouns (e.g. 'AI growth', 'PMI data')
    while preserving real unindexed ETFs ('SPY', 'QQQ') and stock comparisons ('AAPL growth')."""
    filtered = []
    for item in compare_local:
        if item.kind == "code" and item.raw.isascii() and item.raw.isalpha():
            upper = item.raw.upper()
            in_index = bool(
                item.identity and (
                    upper in lookup["codes"]
                    or item.identity.stock_code.upper() in lookup["codes"]
                )
            )
            follows_macro_noun = _EN_NON_STOCK_NOUN_FOLLOW.match(text[item.end:]) is not None
            if follows_macro_noun and (not in_index or upper in _CONTEXTUAL_MACRO_OR_TECH_TICKERS):
                continue
        filtered.append(item)
    return filtered


def decide_chat_object(message: str, current: Optional[StockIdentity], registry: IndexRegistry,
                       lookup: dict) -> ObjectDecision:
    """One mutually exclusive decision; callers apply live/history fact eligibility."""
    text = unicodedata.normalize("NFKC", message).replace("\r\n", "\n").replace("\r", "\n")
    # Normalize typographic apostrophes inside ASCII contractions/possessives
    # (e.g. "Don’t", "Apple’s") without altering standalone curly quotes (‘...’).
    text = re.sub(r"(?<=[A-Za-z])[\u2018\u2019\u02bc](?=[A-Za-z])", "'", text)
    mentions = _filter_predicate_name_mentions(text, object_mentions(text, registry, lookup))
    english = _english_request(text, mentions, registry, lookup)
    if english:
        return english

    name_spans = tuple((m.start, m.end) for m in mentions if m.kind == "name" and m.identities)

    # Pre-scan all operations (CN operations, standalone comparison verbs, and
    # denied English verbs) so each operation's target span stops at the next op.
    op_matches = [
        op for op in _OPERATIONS.finditer(text)
        if not any(s <= op.start() and op.end() <= e for s, e in name_spans)
    ]
    compare_op_matches = [
        op for op in _COMPARE_OPS.finditer(text)
        if not (op.start() > 0 and text[op.start() - 1] in ("的", "之"))
        and not _is_degree_adverb_bijiao(text, op, mentions)
        and not any(s <= op.start() and op.end() <= e for s, e in name_spans)
    ]
    english_denied_ops = []
    for op in _ENGLISH_DENIED_OPS.finditer(text):
        if any(s <= op.start() and op.end() <= e for s, e in name_spans):
            continue
        qual, _prefix = _qualification(text, op, name_spans)
        if qual == "denied":
            english_denied_ops.append(op)

    all_op_starts = sorted(
        [op.start() for op in op_matches]
        + [op.start() for op in compare_op_matches]
        + [op.start() for op in english_denied_ops]
    )

    affirmative, uncertain = [], False
    op_records = []
    for operation in op_matches:
        qualification, prefix = _qualification(text, operation, name_spans)
        op_records.append((operation, qualification, prefix))
        if qualification == "denied":
            continue
        if qualification == "uncertain":
            uncertain = True
            continue
        if qualification == "comparison":
            continue
        end_limit = next((pos for pos in all_op_starts if pos >= operation.end()), len(text))
        target, has_evidence = _target(text, operation, mentions, end_limit=end_limit)
        switch = operation.group() in _SWITCHES
        if switch or has_evidence:
            affirmative.append((target, switch, "继续" in prefix))
    switches = [item for item in affirmative if item[1]]
    if switches:
        if len(switches) != 1 or switches[0][0] is None:
            return ObjectDecision("clarify", changes_target=True)
        return ObjectDecision("confirm", target=switches[0][0], changes_target=True)

    denied_ops = [op for op, qualification, _ in op_records if qualification == "denied"]
    non_denied_op_starts = [op.start() for op, qualification, _ in op_records if qualification != "denied"]

    # Comparison participants and relevant mentions come only from non-denied
    # spans, without letting a denied action in one part of a clause erase an
    # independent affirmative comparison or subject question.
    participants = []
    relevant = []
    boundaries = _clause_boundaries(text)
    starts = [0] + [m.end() for m in boundaries]
    ends = [m.start() for m in boundaries] + [len(text)]
    for offset, end in zip(starts, ends):
        clause = text[offset:end]
        clause_compare_records = [
            (op, _qualification(text, op, name_spans)[0])
            for op in compare_op_matches
            if offset <= op.start() < end
        ]
        clause_denied_ops = sorted(
            [op for op in denied_ops if offset <= op.start() < end]
            + [op for op in english_denied_ops if offset <= op.start() < end]
            + [op for op, qual in clause_compare_records if qual == "denied"],
            key=lambda item: item.start(),
        )
        clause_non_denied_starts = sorted(
            [pos for pos in non_denied_op_starts if offset <= pos < end]
            + [op.start() for op, qual in clause_compare_records if qual != "denied"]
        )
        denied_spans: list[tuple[int, int]] = []
        for op in clause_denied_ops:
            next_stop = next((pos for pos in clause_non_denied_starts if op.end() <= pos < end), end)
            denied_spans.append((op.start(), next_stop))
        # Exclude trailing English exclusion clauses ("but not NVDA", "except NVDA",
        # "excluding NVDA", ", not NVDA") from authorizing excluded stocks, while
        # keeping "not only ... but also" and non-stock modifiers ("without dividends to TSLA").
        for excl in _ENGLISH_EXCLUSION_MARKER.finditer(text, offset, end):
            if any(span_start <= excl.start() < span_end for span_start, span_end in denied_spans):
                continue
            # Do not treat leading "not" before a verb ("Do not compare...") as a
            # standalone exclusion marker here; that verb's own denial handles it.
            next_stop = next((pos for pos in clause_non_denied_starts if excl.end() <= pos < end), end)
            if any(op.start() >= excl.end() and op.start() < next_stop for op in clause_denied_ops):
                continue
            if excl.group().casefold() == "without":
                prep = _EN_COMPARE_SINGLE_PREPOSITION.search(text, excl.end(), next_stop)
                if prep is not None:
                    next_stop = prep.start()
                excl_mentions = [m for m in mentions if excl.end() <= m.start and m.end <= next_stop]
                if not excl_mentions or not re.fullmatch(r"[ \t]*(?:the[ \t]+)?", text[excl.end():excl_mentions[0].start], re.IGNORECASE):
                    continue
            denied_spans.append((excl.start(), next_stop))

        local = [
            item for item in mentions
            if offset <= item.start and item.end <= end
            and not any(span_start <= item.start and item.end <= span_end for span_start, span_end in denied_spans)
        ]

        if clause_compare_records:
            for idx, (comp_op, comp_qual) in enumerate(clause_compare_records):
                if comp_qual == "denied":
                    continue
                if comp_qual == "uncertain":
                    uncertain = True
                    continue
                if (
                    comp_op.group().casefold() == "compare"
                    and re.search(r"(?<![A-Za-z0-9_])and[ \t]+$", text[offset:comp_op.start()], re.IGNORECASE)
                ):
                    seg_start = comp_op.start()
                else:
                    seg_start = offset
                for _span_start, span_end in denied_spans:
                    if span_end <= comp_op.start() and span_end > seg_start:
                        seg_start = span_end
                if idx > 0 and clause_compare_records[idx - 1][0].end() > seg_start:
                    seg_start = max(seg_start, clause_compare_records[idx - 1][0].end())
                seg_end = end
                for span_start, _span_end in denied_spans:
                    if comp_op.end() <= span_start < seg_end:
                        seg_end = span_start
                if idx + 1 < len(clause_compare_records):
                    next_comp_start = clause_compare_records[idx + 1][0].start()
                    if comp_op.end() <= next_comp_start < seg_end:
                        seg_end = next_comp_start
                compare_clause = text[seg_start:seg_end]
                compare_local = [item for item in local if seg_start <= item.start and item.end <= seg_end]
                if comp_op.group().casefold() == "compare":
                    compare_local = _filter_english_compare_noise(text, compare_local, lookup)
                relevant.extend(compare_local)
                codes = [item.identity.stock_code for item in compare_local if item.identity]
                if comp_op.group().casefold() == "compare":
                    distinct_identities = {item.identity for item in compare_local if item.identity}
                    is_explicit_compare = bool(compare_local) and (
                        len(distinct_identities) >= 2
                        or any(item.identity is None for item in compare_local)
                        or (
                            current is not None
                            and len(distinct_identities) == 1
                            and _EN_COMPARE_SINGLE_PREPOSITION.search(compare_clause) is not None
                            and re.search(r"(?<![A-Za-z0-9_])(?:it|current|active|this|that)(?![A-Za-z0-9_])", compare_clause, re.IGNORECASE) is not None
                        )
                    )
                else:
                    is_explicit_compare = bool(compare_local) and _is_compare_message(
                        compare_clause, codes, current.stock_code if current else "", registry
                    )
                if is_explicit_compare:
                    if any(item.identity is None for item in compare_local):
                        return ObjectDecision("clarify")
                    participants.extend(item.identity for item in compare_local)
            continue

        # Implicit / connector-based comparison ("AAPL vs. TSLA", "X和Y哪个好", "X与Y的差异")
        # only applies outside denied spans and excludes degree-adverb "比较".
        comparison = min(
            (
                match
                for pattern in (_STRONG_COMPARE_PATTERN, _WEAK_COMPARE_HINT_PATTERN, _CHOICE_COMPARE_PATTERN)
                for match in pattern.finditer(text, offset, end)
                if not _is_degree_adverb_bijiao(text, match, mentions)
                and (pattern is not _STRONG_COMPARE_PATTERN or _is_strong_compare_match(text, match))
                and not any(span_start <= match.start() and match.end() <= span_end for span_start, span_end in denied_spans)
            ),
            key=lambda match: match.start(),
            default=None,
        )
        if comparison is None:
            if clause_denied_ops:
                # Retain only mentions that form an independent subject question
                # before a denied action (e.g. "五粮液现在能买吗暂不分析行业走势");
                # drop bare objects of a denied clause (e.g. "贵州茅台暂不分析").
                local = [
                    item for item in local
                    if item.end <= clause_denied_ops[0].start()
                    and _SUBJECT_QUESTION_PREFIX.fullmatch(text[offset:item.start]) is not None
                    and _OBJECT_QUESTION.match(text, item.end) is not None
                ]
            if re.match(r"\s*(?:顺带|顺便)", clause):
                # Keep explicit subject questions ("顺便请问000858现在能买吗？")
                # while still discarding passive background asides ("顺带提到宁德时代").
                local = [
                    item for item in local
                    if _SUBJECT_QUESTION_PREFIX.fullmatch(text[offset:item.start]) is not None
                    and _OBJECT_QUESTION.match(text, item.end) is not None
                ]
            relevant.extend(local)
            continue

        comparison_qualification, _prefix = _qualification(text, comparison, name_spans)
        if comparison_qualification == "denied":
            continue
        if comparison_qualification == "uncertain":
            uncertain = True
            continue
        compare_start = offset
        for _span_start, span_end in denied_spans:
            if span_end <= comparison.start() and span_end > compare_start:
                compare_start = span_end
        compare_end = end
        for span_start, _span_end in denied_spans:
            if comparison.end() <= span_start < compare_end:
                compare_end = span_start
        compare_clause = text[compare_start:compare_end]
        compare_local = [item for item in local if compare_start <= item.start and item.end <= compare_end]
        if comparison.group().upper() == "VS":
            compare_local = _filter_english_compare_noise(text, compare_local, lookup)
        relevant.extend(compare_local)
        codes = [item.identity.stock_code for item in compare_local if item.identity]
        if compare_local and _is_compare_message(compare_clause, codes, current.stock_code if current else "", registry):
            if any(item.identity is None for item in compare_local):
                return ObjectDecision("clarify")
            participants.extend(item.identity for item in compare_local)

    if participants:
        return ObjectDecision("compare", participants=tuple(dict.fromkeys(participants)))

    # Collect explicit subject questions before returning an ordinary affirmative
    # action so "600519现在能买吗？请分析000858" clarifies instead of dropping 600519.
    question_targets = []
    question_uncertain = False
    for subject in relevant:
        start = max(offset for offset in starts if offset <= subject.start)
        if _SUBJECT_QUESTION_PREFIX.fullmatch(text[start:subject.start]) is None:
            continue
        question = _OBJECT_QUESTION.match(text, subject.end)
        if question is None:
            continue
        qualification, _prefix = _qualification(text, subject, name_spans)
        if qualification == "denied":
            continue
        if qualification != "affirmative" or subject.identity is None:
            question_uncertain = True
            continue
        question_targets.append(subject)

    if uncertain and not affirmative:
        return ObjectDecision("clarify")
    if affirmative:
        aff_identities = {item[0].identity if item[0] else None for item in affirmative}
        q_identities = {item.identity for item in question_targets}
        combined_identities = aff_identities | q_identities
        if question_uncertain or len(combined_identities) != 1 or None in combined_identities:
            return ObjectDecision("clarify", changes_target=True)
        target, _switch, continuing = affirmative[0]
        if continuing and target.identity == current:
            return ObjectDecision("maintain")
        return ObjectDecision("confirm", target=target, changes_target=True)
    # Existing standalone code/name entry remains supported, but there is no
    # unique-candidate-in-arbitrary-prose confirmation bypass.
    standalone = [item for item in mentions if not text[:item.start].strip()
                  and not text[item.end:].strip(" \t\r\n。！？!?，,")]
    if standalone:
        if standalone[0].identity is None:
            return ObjectDecision("clarify", changes_target=True)
        return ObjectDecision("confirm", target=standalone[0], changes_target=True)
    # Existing Web asks name/code-subject questions as well as verb-first
    # requests. Collect all subject questions and verify no multi-target
    # ambiguity exists across relevant clauses before confirming.
    relevant_identities = {item.identity for item in relevant if item.identity is not None}
    if question_targets:
        target_identities = {item.identity for item in question_targets}
        if (
            question_uncertain
            or len(target_identities) != 1
            or len(relevant_identities) > 1
            or any(item.identity is None for item in relevant)
        ):
            return ObjectDecision("clarify")
        return ObjectDecision("confirm", target=question_targets[0], changes_target=True)
    if question_uncertain:
        return ObjectDecision("clarify")
    # Multiple objects requested without an established operation are not an
    # implicit comparison. Explicit background asides cannot affect this turn.
    if len(relevant_identities) > 1:
        return ObjectDecision("clarify")
    if current is None and re.fullmatch(
        r"\s*(?:(?:分析|看看|研究|诊断)(?:一下子|一下|下)?\s*)?"
        r"(?:近期|最近|当前)?(?:风险|走势|估值|基本面|技术面|财务状况|盈利能力|它|还能买吗|怎么样)"
        r"(?:呢|如何|怎样)?[？?！!。\s]*", text,
    ):
        return ObjectDecision("clarify")
    return ObjectDecision("maintain")
