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
    _is_compare_message,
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
                try:
                    identity = validate_chat_identity(code, registry, lookup)
                except ValueError:
                    continue
                if identity.asset_type == kind and identity not in candidates:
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
            if identities and any(
                unicodedata.normalize("NFKC", label).strip().casefold() == name
                for _code, label, _kind in rows
            ):
                full_name_spans.append((start, end))
    # A registered full name is one lexical object. Its embedded aliases or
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
_SWITCHES = {"换成", "改看", "切换到"}
_SENTENCE = re.compile(r"[。！？!?；;]|(?<![，,:：])\n")
_CLAUSE = re.compile(r"[，。！？!?；;,\n]|而是|但是|但|不过")
_ASIDE = re.compile(_CLAUSE.pattern + r"|顺带|顺便|另外|然后|并(?:且)?(?:比较|对比)")
_CONDITIONAL_MARKER = re.compile(r"如果|假如|假设|倘若|若是|(?:^|[\s，,；;])若")
_UNCERTAIN_MODAL_MARKER = re.compile(r"是否|要不要|能否|可否")
_ATTRIBUTION_MARKER = re.compile(r"他说|她说|引用")
_DIRECT_DENIAL_PREFIX = re.compile(r"(?:不要|别|不想|不必|不用|无需|禁止|不打算|不准备|不考虑)[^，。！？!?；;,\n]*$")
_DOUBLE_NEGATION_OR_SUGGESTION = re.compile(
    r"(?:不[得能可敢会愿是要]不|并非不|并不是不|未尝不|无不|莫不|要不|何不)(?:再)?\s*$"
)
_ENGLISH_REQUEST = re.compile(
    r"\s*(?:please[ \t]+)?analyze[ \t]+(?:(?P<label>\S[^()\n]*?)\()?"
    r"(?P<code>[\w.^-]+?)(?(label)\))(?:[ \t]+in[ \t]+depth)?[.!。]?\s*",
    re.IGNORECASE,
)
_ENGLISH_LABEL_DISALLOWED_PUNCT = re.compile(r"[,，;；!?！？:：\"“”‘’「」\r\n]")
_ENGLISH_LABEL_CLAUSE_WORDS = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:"
    r"if|only|unless|whether|when|while|whenever|assuming|suppose|supposing|"
    r"provided|should|would|could|might|may|can|not|no|never|don't|dont|"
    r"without|instead|rather|except|but|however|although|though|because|"
    r"since|or|vs|versus|compare|switch|change|keep|active|there|is|are|"
    r"was|were|be|been|do|does|did|my|our|your|his|her|their|me|us|him|them|"
    r"he|she|they|someone|said|told|asked|ask|quote|quoted|about|want|wants|"
    r"need|needs|think|thinks|buy|sell|hold|check|why|what|how|where"
    r")(?![A-Za-z0-9_]))"
    r"|(?:如果|假如|假设|是否|要不要|能否|可否|不要|别|不想|不必|不用|无需|禁止|不分析|暂不|不再|或者|还是|比较|对比|他说|她说|引用)",
    re.IGNORECASE,
)
_OBJECT_QUESTION = re.compile(r"\s*(?:现在|目前|当前)?(?:还)?(?:(?:能|可以|适合|值得)(?:买|卖|持有|投资)|(?:有)?什么|怎么样|如何)")


def _has_open_ascii_quote(text: str, pos: int, sentence_start: int) -> bool:
    segment = text[sentence_start:pos]
    if segment.count('"') % 2:
        return True
    # Ignore contractions/possessives like Apple's or don't when counting single quotes.
    single_quotes = re.findall(r"(?<![A-Za-z])'|'(?![A-Za-z])", segment)
    return bool(len(single_quotes) % 2)


def _qualification(text: str, operation) -> tuple[str, str]:
    pos = operation.start() if callable(getattr(operation, "start", None)) else operation.start
    sent_boundaries = list(_SENTENCE.finditer(text[:pos]))
    sentence_start = sent_boundaries[-1].end() if sent_boundaries else 0
    sentence_prefix = text[sentence_start:pos]

    boundaries = list(_CLAUSE.finditer(text[:pos]))
    left = boundaries[-1].end() if boundaries else 0
    prefix = text[left:pos]

    # Quotation marks and sentence-level conditionals/hypotheticals govern the
    # entire sentence, including subclauses after commas, "而是", "但", or "不过".
    if (
        any(text.rfind(opening, 0, pos) > text.rfind(closing, 0, pos)
            for opening, closing in (("“", "”"), ("「", "」"), ("‘", "’")))
        or _has_open_ascii_quote(text, pos, sentence_start)
    ):
        return "uncertain", prefix
    if _CONDITIONAL_MARKER.search(sentence_prefix):
        return "uncertain", prefix

    # Contrastive "而是" links two halves of one predicate, and ", 还是" continues
    # an outer modal choice question; propagate outer uncertainty/attribution.
    if boundaries and (
        boundaries[-1].group() == "而是"
        or (boundaries[-1].group() in {",", "，"} and re.match(r"\s*还是", prefix))
        or (boundaries[-1].group() == "\n" and text[:boundaries[-1].start()].rstrip().endswith((":", "：")))
    ):
        prev_idx = len(boundaries) - 2
        if (
            boundaries[-1].group() == "而是"
            and prev_idx >= 0
            and boundaries[prev_idx].group() in {",", "，"}
            and not text[boundaries[prev_idx].end():boundaries[-1].start()].strip()
        ):
            prev_idx -= 1
        antecedent_start = boundaries[prev_idx].end() if prev_idx >= 0 else 0
        antecedent = text[antecedent_start:boundaries[-1].start()]
        if _UNCERTAIN_MODAL_MARKER.search(antecedent) or (
            boundaries[-1].group() in {"而是", "\n"} and _ATTRIBUTION_MARKER.search(antecedent)
        ):
            return "uncertain", prefix

    if _DIRECT_DENIAL_PREFIX.search(prefix) and not _DOUBLE_NEGATION_OR_SUGGESTION.search(prefix):
        return "denied", prefix
    if _UNCERTAIN_MODAL_MARKER.search(prefix) or _ATTRIBUTION_MARKER.search(prefix):
        return "uncertain", prefix
    if re.search(r"不(?:再)?\s*$", prefix) and not _DOUBLE_NEGATION_OR_SUGGESTION.search(prefix):
        return "denied", prefix
    if _STRONG_COMPARE_PATTERN.search(prefix):
        return "comparison", prefix
    return "affirmative", prefix


def _target(text: str, operation, mentions) -> tuple[Optional[ObjectMention], bool]:
    start = operation.end()
    boundary = _ASIDE.search(text, start)
    end = boundary.start() if boundary else len(text)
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
        label_raw = request["label"]
        label = label_raw.strip()
        if not label:
            return None
        # Uppercase display names (APPLE, TESLA) can look like tickers. Only
        # disregard the overlap when the index agrees with the explicit code.
        rows = lookup["names"].get(label.casefold(), ())
        if rows:
            try:
                matches = any(kind == code.identity.asset_type
                              and validate_chat_identity(raw, registry, lookup) == code.identity
                              for raw, _label, kind in rows)
            except ValueError:
                matches = False
            if not matches:
                return ObjectDecision("clarify")
        else:
            # Unindexed text before "(CODE)" must look like a plausible display
            # name, not a conditional, negation, or prose clause.
            if (
                _ENGLISH_LABEL_DISALLOWED_PUNCT.search(label)
                or _ENGLISH_LABEL_CLAUSE_WORDS.search(label)
                or len(label.split()) > 6
            ):
                return None
            label_start, label_end = request.span("label")
            label_mentions = [
                m for m in mentions if label_start <= m.start and m.end <= label_end
            ]
            if any(m.identity != code.identity for m in label_mentions):
                return ObjectDecision("clarify")
            same_mentions = [m for m in label_mentions if m.identity == code.identity]
            if same_mentions:
                before_match = text[label_start:same_mentions[0].start].strip()
                if before_match.lower() not in ("", "the"):
                    return None
    return ObjectDecision("confirm", target=code, changes_target=True)


def decide_chat_object(message: str, current: Optional[StockIdentity], registry: IndexRegistry,
                       lookup: dict) -> ObjectDecision:
    """One mutually exclusive decision; callers apply live/history fact eligibility."""
    text = unicodedata.normalize("NFKC", message)
    mentions = object_mentions(text, registry, lookup)
    english = _english_request(text, mentions, registry, lookup)
    if english:
        return english
    affirmative, uncertain = [], False
    op_records = []
    for operation in _OPERATIONS.finditer(text):
        qualification, prefix = _qualification(text, operation)
        op_records.append((operation, qualification, prefix))
        if qualification == "denied":
            continue
        if qualification == "uncertain":
            uncertain = True
            continue
        if qualification == "comparison":
            continue
        target, has_evidence = _target(text, operation, mentions)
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
    boundaries = list(_CLAUSE.finditer(text))
    starts = [0] + [m.end() for m in boundaries]
    ends = [m.start() for m in boundaries] + [len(text)]
    for offset, end in zip(starts, ends):
        clause = text[offset:end]
        comparison = min((match for pattern in (
            _STRONG_COMPARE_PATTERN, _WEAK_COMPARE_HINT_PATTERN, _CHOICE_COMPARE_PATTERN,
        ) if (match := pattern.search(text, offset, end))), key=lambda match: match.start(), default=None)
        comparison_qualification = None
        if comparison is not None:
            comparison_qualification, _prefix = _qualification(text, comparison)

        clause_denied_ops = [op for op in denied_ops if offset <= op.start() < end]
        denied_spans: list[tuple[int, int]] = []
        for op in clause_denied_ops:
            next_stops = [pos for pos in non_denied_op_starts if op.end() <= pos < end]
            if (
                comparison is not None
                and comparison.start() >= op.end()
                and comparison_qualification != "denied"
            ):
                next_stops.append(comparison.start())
            denied_spans.append((op.start(), min(next_stops) if next_stops else end))

        local = [
            item for item in mentions
            if offset <= item.start and item.end <= end
            and not any(span_start <= item.start and item.end <= span_end for span_start, span_end in denied_spans)
        ]

        if comparison is None:
            if clause_denied_ops:
                # Retain only mentions that form an independent subject question
                # before a denied action (e.g. "五粮液现在能买吗暂不分析行业走势");
                # drop bare objects of a denied clause (e.g. "贵州茅台暂不分析").
                local = [
                    item for item in local
                    if item.end <= clause_denied_ops[0].start()
                    and re.fullmatch(r"\s*(?:请问\s*)?", text[offset:item.start])
                    and _OBJECT_QUESTION.match(text, item.end) is not None
                ]
            if not re.match(r"\s*(?:顺带|顺便|另外)", clause):
                relevant.extend(local)
            continue
        if comparison_qualification == "denied":
            continue
        if comparison_qualification == "uncertain":
            uncertain = True
            continue
        compare_start = offset
        for _span_start, span_end in denied_spans:
            if span_end <= comparison.start() and span_end > compare_start:
                compare_start = span_end
        compare_clause = text[compare_start:end]
        compare_local = [item for item in local if compare_start <= item.start]
        relevant.extend(compare_local)
        codes = [item.identity.stock_code for item in compare_local if item.identity]
        if _is_compare_message(compare_clause, codes, current.stock_code if current else "", registry):
            if any(item.identity is None for item in compare_local):
                return ObjectDecision("clarify")
            participants.extend(item.identity for item in compare_local)
    if participants:
        return ObjectDecision("compare", participants=tuple(dict.fromkeys(participants)))
    if uncertain and not affirmative:
        return ObjectDecision("clarify")
    if affirmative:
        identities = {item[0].identity if item[0] else None for item in affirmative}
        if len(identities) != 1 or None in identities:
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
    question_targets = []
    question_uncertain = False
    for subject in relevant:
        start = max(offset for offset in starts if offset <= subject.start)
        if not re.fullmatch(r"\s*(?:请问\s*)?", text[start:subject.start]):
            continue
        question = _OBJECT_QUESTION.match(text, subject.end)
        if question is None:
            continue
        qualification, _prefix = _qualification(text, subject)
        if qualification == "denied":
            continue
        if qualification != "affirmative" or subject.identity is None:
            question_uncertain = True
            continue
        question_targets.append(subject)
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
