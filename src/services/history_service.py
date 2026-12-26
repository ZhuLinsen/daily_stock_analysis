# -*- coding: utf-8 -*-
"""
===================================
History Query Service Layer
===================================

Responsibilities:
1. Encapsulate history record query logic
2. Provide pagination and filtering functionality
3. Generate detailed reports in Markdown format
"""
from __future__ import annotations
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Optional, Dict, Any, List, Tuple, TYPE_CHECKING

from zoneinfo import ZoneInfo

from data_provider.us_index_mapping import (
    US_INDEX_MAPPING,
    get_us_stock_yf_symbol,
    is_us_index_code,
    normalize_us_hyphen_symbol,
)
from src.config import get_config, resolve_news_window_days
from src.formatters import markdown_to_plain_text
from src.data.stock_index_loader import (
    resolve_index_stock_code,
    resolve_index_stock_code_candidates,
)
from src.services.market_symbol_utils import (
    get_suffix_market,
    suffix_base_lookup_allowed,
)
from src.services.stock_code_utils import resolve_daily_stock_identity
from src.report_language import (
    get_bias_status_emoji,
    get_localized_stock_name,
    get_report_labels,
    get_sentiment_label,
    get_signal_level,
    get_chip_unavailable_reason,
    is_chip_structure_unavailable,
    localize_bias_status,
    localize_chip_health,
    localize_conflict_severity,
    localize_consensus_level,
    localize_strategy_signal,
    localize_strategy_skill,
    localize_strategy_synthesis_summary,
    localize_trend_prediction,
    normalize_report_language,
    normalize_strategy_synthesis_payload,
    strategy_invalid_opinion_count,
)
from src.storage import DatabaseManager
from src.services.run_diagnostics import build_run_diagnostic_summary
from src.services.empty_news import (
    empty_news_disclosure,
    empty_news_disclosure_from_stored,
    persisted_news_evidence_present,
    persisted_news_result_state,
)
from src.market_phase_summary import (
    extract_market_phase_summary,
    rebuild_market_phase_summary_for_stock_code,
)
from src.schemas.decision_action import (
    display_action_fields,
    display_action_fields_for_result,
    display_operation_advice_for_result,
)
from src.schemas.decision_scale import extract_decision_guardrail_reason
from src.utils.sniper_points import find_sniper_points
from src.utils.data_processing import (
    extract_realtime_detail_fields,
    normalize_model_used,
    parse_json_field,
    signal_attribution_has_content,
    signal_attribution_weight_items,
)
from src.services.report_renderer import (
    build_checklist_markdown_lines,
    clean_position_value,
    clean_sniper_value,
    format_attribution_weights_line,
)

if TYPE_CHECKING:
    from src.analyzer import AnalysisResult

logger = logging.getLogger(__name__)


class MarkdownReportGenerationError(Exception):
    """Exception raised when Markdown report generation fails due to internal errors."""

    def __init__(self, message: str, record_id: str = None):
        self.message = message
        self.record_id = record_id
        super().__init__(self.message)


class HistoryService:
    """
    History Query Service
    
    Encapsulates query logic for historical analysis records.
    """
    
    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        """
        Initialize the history query service.
        
        Args:
            db_manager: Database manager (optional, defaults to singleton instance)
        """
        self.db = db_manager or DatabaseManager.get_instance()

    @staticmethod
    def _serialize_created_at(value: Optional[datetime]) -> Optional[str]:
        """Serialize stored server-local timestamps with an explicit offset."""
        if value is None:
            return None
        return value.astimezone().isoformat()

    @staticmethod
    def _history_code_filter_candidates(
        stock_code: str,
        *,
        market_hint: Optional[str] = None,
    ) -> List[str]:
        raw_code = str(stock_code or "").strip()
        if not raw_code:
            return []

        candidates: List[str] = []

        def add_exact(candidate: str) -> None:
            candidate = str(candidate or "").strip()
            if candidate and candidate not in candidates:
                candidates.append(candidate)

        def add(candidate: str) -> None:
            add_exact(str(candidate or "").strip().upper())

        try:
            from data_provider.base import (
                canonical_stock_code,
                is_bse_code,
                normalize_stock_code,
            )
            from src.services.stock_list_parser import (
                ParseStatus,
                default_index_registry,
                parse_analysis_target,
            )

            registry = default_index_registry()
            registry_available = len(registry) > 0
        except Exception:
            canonical_stock_code = None  # type: ignore[assignment]
            is_bse_code = None  # type: ignore[assignment]
            normalize_stock_code = None  # type: ignore[assignment]
            ParseStatus = None  # type: ignore[assignment]
            parse_analysis_target = None  # type: ignore[assignment]
            registry = None
            registry_available = False

        def is_index_candidate(candidate_text: str) -> bool:
            if parse_analysis_target is None or ParseStatus is None or not registry_available:
                return False
            return parse_analysis_target(candidate_text, registry=registry).asset_type == ParseStatus.INDEX

        def has_non_market_index_collision(bare_digits: str, expected_market: str) -> bool:
            if not bare_digits or not bare_digits.isdigit():
                return False
            indexed_codes = set(resolve_index_stock_code_candidates(bare_digits))
            direct_resolved = resolve_index_stock_code(bare_digits)
            if direct_resolved:
                indexed_codes.add(direct_resolved)
            for idx_code in indexed_codes:
                idx_upper = str(idx_code or "").strip().upper()
                idx_market = get_suffix_market(idx_upper)
                if idx_market is None:
                    if idx_upper.endswith(".HK") or idx_upper.startswith("HK"):
                        idx_market = "hk"
                    elif idx_upper.endswith((".SH", ".SS", ".SZ", ".BJ")):
                        idx_market = "cn"
                if idx_market and idx_market != expected_market:
                    return True
            return False

        def is_bare_hk_stock_digits(digits_str: str) -> bool:
            # Only 5-digit bare HK codes (0xxxx / 2xxxx) are unambiguous without
            # market_hint; 4-digit bare codes collide with unindexed TW (e.g. 2330 TSMC,
            # 0050 ETF) and JP tickers and must not cross-expand or cross-delete.
            if (
                len(digits_str) != 5
                or not digits_str.isdigit()
                or parse_analysis_target is None
                or ParseStatus is None
            ):
                return False
            bare_target = parse_analysis_target(digits_str, registry=registry)
            return (
                bare_target.asset_type != ParseStatus.INDEX
                and bare_target.exchange == "HK"
                and not has_non_market_index_collision(digits_str, "hk")
            )

        def add_hk_explicit_forms(padded_digits: str) -> None:
            add_exact(f"HK{padded_digits}")
            add_exact(f"hk{padded_digits}")
            add_exact(f"{padded_digits}.HK")
            add_exact(f"{padded_digits}.hk")
            add_exact(f"HK.{padded_digits}")
            add_exact(f"hk.{padded_digits}")

        def add_us_stock_aliases(us_bare: str) -> None:
            us_upper = str(us_bare or "").strip().upper()
            if not re.fullmatch(r"[A-Z]{1,5}", us_upper) or is_us_index_code(us_upper):
                return
            add_exact(us_upper)
            add_exact(us_upper.lower())
            add_exact(f"{us_upper}.US")
            add_exact(f"{us_upper.lower()}.us")
            add_exact(f"{us_upper}.us")
            add_exact(f"us{us_upper}")

        def add_offshore_suffix_forms(canonical_suffixed: str) -> None:
            token = str(canonical_suffixed or "").strip().upper()
            if not token or "." not in token:
                add_exact(token)
                return
            base_part, sfx_part = token.rsplit(".", 1)
            add_exact(f"{base_part}.{sfx_part}")
            add_exact(f"{base_part}.{sfx_part.lower()}")
            if not base_part.isdigit():
                add_exact(f"{base_part.lower()}.{sfx_part.lower()}")

        def split_explicit_cn_or_hk(token: str) -> Tuple[Optional[str], str]:
            for pfx in ("SH", "SS", "SZ", "BJ", "HK"):
                if token.startswith(f"{pfx}.") and token[len(pfx) + 1:].isdigit():
                    return pfx, token[len(pfx) + 1:]
                if token.endswith(f".{pfx}") and token[: -len(pfx) - 1].isdigit():
                    return pfx, token[: -len(pfx) - 1]
                if token.startswith(pfx) and token[len(pfx):].isdigit():
                    return pfx, token[len(pfx):]
            return None, ""

        def build_registered_index_candidates(target: Any) -> List[str]:
            index_keys: List[str] = []

            def add_index_key(candidate: str) -> None:
                candidate = str(candidate or "").strip()
                if not candidate or candidate.isdigit() or candidate in index_keys:
                    return
                parsed = parse_analysis_target(candidate, registry=registry)
                if (
                    parsed.asset_type == ParseStatus.INDEX
                    and parsed.canonical_id == target.canonical_id
                ):
                    index_keys.append(candidate)

            add_index_key(target.canonical_id)
            add_index_key(
                (canonical_stock_code(target.canonical_id) if canonical_stock_code else "")
                or target.canonical_id.upper()
            )
            entry = target.matched_index
            if entry is not None:
                sh_sz_pairs: List[Tuple[str, str]] = []
                if (
                    entry.exchange in {"SH", "SZ"}
                    and entry.bare_code.isdigit()
                    and len(entry.bare_code) == 6
                ):
                    sh_sz_pairs.append((entry.exchange, entry.bare_code))
                for alias in entry.aliases:
                    alias = str(alias or "").strip()
                    if not alias:
                        continue
                    add_index_key(alias)
                    add_index_key(alias.upper())
                    alias_lower = alias.lower()
                    if (
                        alias_lower.startswith(("sh", "sz"))
                        and alias_lower[2:].isdigit()
                        and len(alias_lower[2:]) == 6
                    ):
                        pair = (alias_lower[:2].upper(), alias_lower[2:])
                        if pair not in sh_sz_pairs:
                            sh_sz_pairs.append(pair)
                    elif "." in alias_lower:
                        base_part, suffix_part = alias_lower.split(".", 1)
                        if (
                            base_part.isdigit()
                            and len(base_part) == 6
                            and suffix_part in {"sh", "sz"}
                        ):
                            pair = (suffix_part.upper(), base_part)
                            if pair not in sh_sz_pairs:
                                sh_sz_pairs.append(pair)

                for exch, bare in sh_sz_pairs:
                    prefixes = [exch, "SS"] if exch == "SH" else [exch]
                    for pfx in prefixes:
                        pfx_lower = pfx.lower()
                        add_index_key(f"{pfx_lower}{bare}")
                        add_index_key(f"{pfx}{bare}")
                        add_index_key(f"{pfx}.{bare}")
                        add_index_key(f"{pfx_lower}.{bare}")
                        add_index_key(f"{bare}.{pfx}")
                        add_index_key(f"{bare}.{pfx_lower}")
                        add_index_key(f"{pfx}{bare}.{pfx}")
                        add_index_key(f"{pfx}{bare}.{pfx_lower}")
                        add_index_key(f"{pfx_lower}{bare}.{pfx}")
                        add_index_key(f"{pfx_lower}{bare}.{pfx_lower}")

            return index_keys

        raw_upper = raw_code.upper()
        is_mixed_us_prefix = (
            len(raw_code) > 2
            and raw_code[:2].lower() == "us"
            and (not raw_code[:2].isupper() or (raw_code.isalpha() and len(raw_code) > 5))
        )
        trusted_market = str(market_hint or "").strip().lower()
        if trusted_market:
            if trusted_market == "cn":
                if registry_available and parse_analysis_target is not None and is_index_candidate(raw_code):
                    target = parse_analysis_target(raw_code, registry=registry)
                    for key in build_registered_index_candidates(target):
                        if key and key not in candidates:
                            candidates.append(key)
                    return candidates
                if not registry_available:
                    if raw_upper.isdigit() and len(raw_upper) == 6:
                        if has_non_market_index_collision(raw_upper, "cn"):
                            return []
                        add_exact(raw_upper)
                        return candidates
                    is_cn_token = (
                        bool(
                            re.fullmatch(
                                r"(?:CSI\d+|\d+\.CSI|(?:SH|SS|SZ|BJ)\d{6}\.(?:SH|SS|SZ|BJ))",
                                raw_upper,
                            )
                        )
                        or split_explicit_cn_or_hk(raw_upper)[0] in {"SH", "SS", "SZ", "BJ"}
                    )
                    if is_cn_token:
                        add_exact(raw_code)
                        add_exact(raw_upper)
                        add_exact(raw_upper.lower())
                        return candidates
                    return []
            if trusted_market == "us" and is_us_index_code(raw_upper):
                yf_idx = US_INDEX_MAPPING[raw_upper][0]
                add_exact(raw_upper)
                for alias_key, (mapped_yf, _) in US_INDEX_MAPPING.items():
                    if mapped_yf == yf_idx:
                        add_exact(alias_key)
                return candidates
            if (
                trusted_market == "hk"
                and raw_upper.isdigit()
                and len(raw_upper) == 5
                and not is_bare_hk_stock_digits(raw_upper)
            ):
                return []

            hint_input = raw_code
            if trusted_market == "us" and is_mixed_us_prefix and parse_analysis_target is not None:
                parsed_us = parse_analysis_target(raw_code, registry=registry)
                if parsed_us.asset_type == ParseStatus.STOCK and parsed_us.exchange == "US":
                    hint_input = parsed_us.canonical_id
                    add_exact(raw_code)

            identity = resolve_daily_stock_identity(hint_input, market_hint=trusted_market)
            if identity is None or identity.market != trusted_market:
                return []
            raw_is_index = is_index_candidate(hint_input)
            for candidate in identity.code_candidates:
                candidate_text = str(candidate or "").strip()
                if not raw_is_index and is_index_candidate(candidate_text):
                    continue
                if (
                    trusted_market == "hk"
                    and candidate_text.isdigit()
                    and len(candidate_text) == 5
                    and not is_bare_hk_stock_digits(candidate_text)
                ):
                    continue
                if candidate_text.isdigit():
                    unhinted_identity = resolve_daily_stock_identity(candidate_text)
                    if unhinted_identity is None or unhinted_identity.market != trusted_market:
                        continue
                add(candidate)
                if trusted_market == "cn" and not candidate_text.isdigit():
                    exch_cn, cn_digits = split_explicit_cn_or_hk(candidate_text.upper())
                    if exch_cn in {"SH", "SS", "SZ", "BJ"} and len(cn_digits) == 6:
                        for pfx_cn in (("SH", "SS") if exch_cn in {"SH", "SS"} else (exch_cn,)):
                            for low_alias in (
                                f"{cn_digits}.{pfx_cn.lower()}",
                                f"{pfx_cn.lower()}{cn_digits}",
                                f"{pfx_cn.lower()}.{cn_digits}",
                            ):
                                if not raw_is_index and is_index_candidate(low_alias):
                                    continue
                                add_exact(low_alias)
                elif trusted_market == "hk" and not candidate_text.isdigit():
                    exch_hk, hk_digits = split_explicit_cn_or_hk(candidate_text.upper())
                    if exch_hk == "HK" and hk_digits:
                        add_hk_explicit_forms(hk_digits)
                elif trusted_market == "us":
                    cand_upper = candidate_text.upper()
                    if re.fullmatch(r"[A-Z]{1,5}", cand_upper) and not is_us_index_code(cand_upper):
                        add_us_stock_aliases(cand_upper)
                elif trusted_market in {"jp", "kr", "tw", "au"} and "." in candidate_text:
                    add_offshore_suffix_forms(candidate_text)
            return candidates

        try:
            if (
                parse_analysis_target is None
                or ParseStatus is None
                or canonical_stock_code is None
                or normalize_stock_code is None
                or is_bse_code is None
            ):
                raise RuntimeError("stock_list_parser unavailable")

            # PR #2312: parser-aware index branch. ``parse_analysis_target``
            # (with the index registry) is the single asset-type authority.
            target = parse_analysis_target(raw_code, registry=registry)
            if registry_available and target.asset_type == ParseStatus.INDEX:
                for key in build_registered_index_candidates(target):
                    if key and key not in candidates:
                        candidates.append(key)
                return candidates

            effective_raw = raw_code
            if (
                is_mixed_us_prefix
                and target.asset_type == ParseStatus.STOCK
                and target.exchange == "US"
                and target.canonical_id
            ):
                effective_raw = target.canonical_id
                add_exact(raw_code)

            raw_canonical = canonical_stock_code(effective_raw)
            normalized = canonical_stock_code(normalize_stock_code(raw_canonical))
        except Exception:
            add_exact(raw_code)
            return candidates

        def add_hk_variants(digits: str) -> None:
            if not digits or not digits.isdigit() or len(digits) > 5:
                return

            normalized_digits = digits.zfill(5)
            add_hk_explicit_forms(normalized_digits)
            # Keep 5-digit bare legacy HK codes symmetric only when the bare
            # token itself unambiguously parses as an HK stock (0xxxx / 2xxxx).
            if is_bare_hk_stock_digits(normalized_digits):
                add_exact(normalized_digits)

            unpadded_digits = normalized_digits.lstrip("0")
            if unpadded_digits:
                for width in range(len(unpadded_digits), 5):
                    padded_digits = unpadded_digits.zfill(width)
                    add_hk_explicit_forms(padded_digits)

        def add_stock_alias(candidate: str) -> None:
            # Never leak an index-classified alias (e.g. SZ.399001, 399001.SZ, SZ399001)
            # into stock history reads or DELETE /by-code candidate sets.
            if is_index_candidate(candidate):
                return
            add_exact(candidate)

        def add_cn_stock_exchange_aliases(digits_6: str, exch_code: str) -> None:
            prefixes = ("SH", "SS") if exch_code == "SH" else (exch_code,)
            for pfx in prefixes:
                pfx_lower = pfx.lower()
                add_stock_alias(f"{digits_6}.{pfx}")
                add_stock_alias(f"{digits_6}.{pfx_lower}")
                add_stock_alias(f"{pfx}{digits_6}")
                add_stock_alias(f"{pfx_lower}{digits_6}")
                add_stock_alias(f"{pfx}.{digits_6}")
                add_stock_alias(f"{pfx_lower}.{digits_6}")

        if re.fullmatch(r"(?:CSI\d+|\d+\.CSI)", raw_canonical):
            add(raw_canonical)
            return candidates

        explicit_exch, explicit_digits = split_explicit_cn_or_hk(raw_canonical)
        if explicit_exch == "HK":
            if 1 <= len(explicit_digits) <= 5:
                add_hk_variants(explicit_digits)
            else:
                add(raw_canonical)
            return candidates

        if explicit_exch in {"SH", "SS", "SZ", "BJ"}:
            exch = "SH" if explicit_exch in {"SH", "SS"} else explicit_exch
            valid_cn_stock = False
            if registry_available and len(explicit_digits) == 6:
                if exch == "BJ":
                    valid_cn_stock = bool(is_bse_code(explicit_digits))
                elif exch == "SH":
                    valid_cn_stock = not is_bse_code(explicit_digits) and explicit_digits.startswith(("5", "6", "9"))
                elif exch == "SZ":
                    valid_cn_stock = (
                        not is_bse_code(explicit_digits)
                        and explicit_digits.startswith(("0", "1", "2", "3"))
                        and not explicit_digits.startswith(("399", "980"))
                    )
            if not valid_cn_stock:
                add_exact(raw_code)
                add(raw_canonical)
                add_exact(raw_canonical.lower())
                return candidates

            add(raw_canonical)
            if not has_non_market_index_collision(explicit_digits, "cn"):
                add_exact(explicit_digits)
            add_cn_stock_exchange_aliases(explicit_digits, exch)
            return candidates

        if is_us_index_code(raw_canonical):
            yf_idx = US_INDEX_MAPPING[raw_canonical][0]
            add_exact(raw_canonical)
            for alias_key, (mapped_yf, _) in US_INDEX_MAPPING.items():
                if mapped_yf == yf_idx:
                    add_exact(alias_key)
            return candidates

        explicit_offshore_market = get_suffix_market(raw_canonical)
        resolved = resolve_index_stock_code(raw_canonical) or resolve_index_stock_code(normalized)
        if resolved:
            try:
                resolved_normalized = canonical_stock_code(normalize_stock_code(resolved))
            except Exception:
                resolved_normalized = resolved
            resolved_target = resolved_normalized or resolved
            resolved_market = get_suffix_market(resolved_target) or get_suffix_market(resolved)
            add_offshore_suffix_forms(resolved)
            add_offshore_suffix_forms(resolved_normalized)
            if resolved_market in {"jp", "kr", "tw", "au"}:
                if raw_canonical.isdigit():
                    if (
                        suffix_base_lookup_allowed(resolved_target)
                        and resolve_index_stock_code(raw_canonical) == resolved_target
                        and not has_non_market_index_collision(raw_canonical, resolved_market)
                    ):
                        add_exact(raw_canonical)
                else:
                    add_offshore_suffix_forms(raw_canonical)
                    resolved_base = str(resolved_target).split(".", 1)[0]
                    if (
                        resolved_base.isdigit()
                        and resolved_target == raw_canonical
                        and suffix_base_lookup_allowed(resolved_target)
                        and resolve_index_stock_code(resolved_base) == resolved_target
                        and not has_non_market_index_collision(resolved_base, resolved_market)
                    ):
                        add_exact(resolved_base)
                return candidates
            resolved_base = str(resolved_target).split(".", 1)[0]
            if resolved_base and resolved_base.isdigit():
                add_exact(resolved_base)
        elif explicit_offshore_market in {"jp", "kr", "tw", "au"}:
            add_offshore_suffix_forms(raw_canonical)
            base_part = raw_canonical.split(".", 1)[0]
            if (
                base_part.isdigit()
                and suffix_base_lookup_allowed(raw_canonical)
                and resolve_index_stock_code(base_part) == raw_canonical
                and not has_non_market_index_collision(base_part, explicit_offshore_market)
            ):
                add_exact(base_part)
            return candidates

        add(raw_canonical)
        add(normalized)

        yahoo_symbol = get_us_stock_yf_symbol(normalized)
        if yahoo_symbol:
            add(yahoo_symbol)
            add(normalize_us_hyphen_symbol(yahoo_symbol) or yahoo_symbol)

        if re.fullmatch(r"[A-Z]{1,5}\.US", normalized):
            us_bare = normalized[:-3]
            if not is_us_index_code(us_bare):
                add_us_stock_aliases(us_bare)
        elif re.fullmatch(r"[A-Z]{1,5}", normalized):
            add_us_stock_aliases(normalized)

        if normalized.isdigit() and len(normalized) == 5:
            if is_bare_hk_stock_digits(normalized):
                add_hk_variants(normalized)
        elif normalized.isdigit() and len(normalized) == 6:
            if (
                not registry_available
                or normalized.startswith(("399", "980"))
                or has_non_market_index_collision(normalized, "cn")
            ):
                return candidates
            exchange = None
            if is_bse_code(normalized):
                exchange = "BJ"
            elif normalized.startswith(("5", "6", "9")):
                exchange = "SH"
            elif normalized.startswith(("0", "1", "2", "3")):
                exchange = "SZ"

            if exchange:
                add_cn_stock_exchange_aliases(normalized, exchange)

        return candidates
    
    def get_latest_for_watchlist(self, stock_codes: List[str]) -> List[Optional[Dict[str, Any]]]:
        """Resolve the same aliases as get_history_list, retaining input order and missing slots."""
        groups = [self._history_code_filter_candidates(code) for code in stock_codes]
        codes = list(dict.fromkeys(code for group in groups for code in group))
        records = self.db.get_latest_history_by_code(codes)
        items = []
        for group in groups:
            latest = max(
                (records[code] for code in group if code in records),
                key=lambda record: (record.created_at or datetime.min, record.id),
                default=None,
            )
            items.append(self._record_to_list_item_dict(latest) if latest is not None else None)
        return items

    def get_history_list(
        self,
        stock_code: Optional[str] = None,
        report_type: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
        include_ambiguous_numeric_aliases: bool = True,
        market_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Get history analysis list.
        
        Args:
            stock_code: Stock code filter
            report_type: Report type filter
            start_date: Start date (YYYY-MM-DD)
            end_date: End date (YYYY-MM-DD)
            page: Page number
            limit: Items per page
            include_ambiguous_numeric_aliases: Whether to include bare numeric
                aliases that may collide across offshore markets.
            market_hint: Trusted market identity for candidate expansion. When
                present, candidates from other indexed markets are excluded.
            
        Returns:
            Dictionary containing total count and items
        """
        try:
            if stock_code:
                stock_code = self._history_code_filter_candidates(
                    stock_code,
                    market_hint=market_hint,
                )
                if not include_ambiguous_numeric_aliases and not market_hint:
                    stock_code = [candidate for candidate in stock_code if not candidate.isdigit()]
                if not stock_code:
                    return {"total": 0, "items": []}

            # Parse date parameters
            start_dt = None
            end_dt = None
            
            if start_date:
                try:
                    start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
                except ValueError:
                    logger.warning(f"Invalid start_date format: {start_date}")
            
            if end_date:
                try:
                    end_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
                except ValueError:
                    logger.warning(f"Invalid end_date format: {end_date}")
            
            # Calculate offset
            offset = (page - 1) * limit
            
            # Use new paginated query method
            records, total = self.db.get_analysis_history_paginated(
                code=stock_code,
                report_type=report_type,
                start_date=start_dt,
                end_date=end_dt,
                offset=offset,
                limit=limit
            )
            
            # Convert to response format
            items = []
            for record in records:
                items.append(self._record_to_list_item_dict(record))
            
            return {
                "total": total,
                "items": items,
            }
            
        except Exception as e:
            logger.error(f"Failed to query history list: {e}", exc_info=True)
            raise

    @staticmethod
    def _safe_float(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            if isinstance(value, str):
                value = value.strip().replace("%", "")
                if not value:
                    return None
            parsed = float(value)
            return parsed if parsed == parsed else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _first_present(*values: Any) -> Any:
        for value in values:
            if value is not None and value != "":
                return value
        return None

    def _extract_history_market_fields(self, context_snapshot: Any) -> Dict[str, Optional[float]]:
        snapshot_obj = parse_json_field(context_snapshot)
        realtime_fields = extract_realtime_detail_fields(snapshot_obj)

        volume_ratio = None
        turnover_rate = None
        if isinstance(snapshot_obj, dict):
            enhanced = snapshot_obj.get("enhanced_context")
            realtime = enhanced.get("realtime") if isinstance(enhanced, dict) else None
            quote_raw = snapshot_obj.get("realtime_quote_raw")
            quote = snapshot_obj.get("realtime_quote")
            enhanced_rt_quote = enhanced.get("realtime_quote") if isinstance(enhanced, dict) else None
            quote_ineligible = any(
                isinstance(src, dict)
                and bool(src.get("is_stale_for_session") or src.get("is_unverified_for_session"))
                for src in (realtime, quote, enhanced_rt_quote)
            )
            vr_explicitly_suppressed = any(
                isinstance(src, dict) and bool(src.get("volume_ratio_suppressed"))
                for src in (realtime, quote, enhanced_rt_quote)
            )
            if not quote_ineligible:
                for source in (realtime, quote_raw, quote):
                    if not isinstance(source, dict):
                        continue
                    if volume_ratio is None and not vr_explicitly_suppressed:
                        volume_ratio = self._first_present(
                            source.get("volume_ratio"),
                            source.get("volumeRatio"),
                        )
                    if turnover_rate is None:
                        turnover_rate = self._first_present(
                            source.get("turnover_rate"),
                            source.get("turnoverRate"),
                            source.get("turnover"),
                        )
            # A missing aligned ratio is intentional. Never fall back to a
            # full-day provider value for the same unfinished US session, and
            # never pair today's intraday RVOL with a dated prior-session quote.
            if isinstance(enhanced, dict):
                from src.core.intraday_volume import _US_TZ, extract_quote_session_date

                phase_ctx = enhanced.get("market_phase_context")
                phase_summary = snapshot_obj.get("market_phase_summary")
                tz_name = (
                    (phase_ctx.get("timezone") if isinstance(phase_ctx, dict) else None)
                    or (phase_summary.get("timezone") if isinstance(phase_summary, dict) else None)
                )
                market_tz = _US_TZ
                if isinstance(tz_name, str) and tz_name.strip():
                    try:
                        market_tz = ZoneInfo(tz_name.strip())
                    except Exception:
                        market_tz = _US_TZ

                quote_present = realtime_fields.get("current_price") is not None or any(
                    isinstance(src, dict) and bool(src)
                    for src in (quote_raw, quote, realtime, enhanced.get("realtime_quote"))
                )
                quote_session_date = None
                # Prefer the raw persisted quote object first so enhanced mirrors cannot
                # impute a session date when the provider quote itself was dateless.
                if isinstance(quote_raw, dict) and quote_raw:
                    quote_session_date = extract_quote_session_date(quote_raw, market_tz=market_tz)
                else:
                    for q_src in (quote, realtime, enhanced.get("realtime_quote")):
                        if isinstance(q_src, dict) and q_src:
                            quote_session_date = extract_quote_session_date(q_src, market_tz=market_tz)
                            if quote_session_date is not None:
                                break
                expected_session_date = None
                if isinstance(phase_ctx, dict):
                    expected_session_date = extract_quote_session_date(
                        {"session_date": phase_ctx.get("session_date")},
                        market_tz=market_tz,
                    )
                if expected_session_date is None and isinstance(phase_summary, dict):
                    expected_session_date = extract_quote_session_date(
                        {"session_date": phase_summary.get("session_date")},
                        market_tz=market_tz,
                    )
                if expected_session_date is None and isinstance(enhanced.get("today"), dict):
                    expected_session_date = extract_quote_session_date(
                        {"session_date": enhanced["today"].get("date")},
                        market_tz=market_tz,
                    )
                if expected_session_date is None:
                    expected_session_date = extract_quote_session_date(
                        {"session_date": enhanced.get("date")},
                        market_tz=market_tz,
                    )
                if expected_session_date is None:
                    for sup_src in (realtime, quote, enhanced_rt_quote):
                        if isinstance(sup_src, dict) and sup_src.get("volume_ratio_session_date"):
                            expected_session_date = extract_quote_session_date(
                                {"session_date": sup_src.get("volume_ratio_session_date")},
                                market_tz=market_tz,
                            )
                            if expected_session_date is not None:
                                break

                if quote_ineligible:
                    # Stale/dateless quotes flagged for the active session never resurrect raw quote ratios;
                    # pair volume_ratio strictly when today's session price itself was preserved.
                    if realtime_fields.get("current_price") is not None:
                        for key in ("trend_analysis", "trend_result"):
                            ev = enhanced.get(key)
                            if not isinstance(ev, dict):
                                continue
                            ev_basis = ev.get("volume_ratio_basis")
                            if ev_basis == "intraday_unavailable":
                                volume_ratio = None
                                break
                            if ev_basis == "intraday_rvol_5d":
                                ev_vr = self._safe_float(ev.get("volume_ratio_5d"))
                                volume_ratio = round(ev_vr, 2) if ev_vr is not None else None
                                break
                else:
                    matched_intraday = False
                    has_intraday_evidence = False
                    for key in ("realtime_quote", "trend_analysis", "trend_result"):
                        evidence = enhanced.get(key)
                        if not isinstance(evidence, dict):
                            continue
                        basis = evidence.get("volume_ratio_basis")
                        if basis not in ("intraday_rvol_5d", "intraday_unavailable"):
                            continue
                        has_intraday_evidence = True
                        evidence_session_date = (
                            extract_quote_session_date(
                                {
                                    "session_date": evidence.get("volume_ratio_session_date")
                                    or (evidence.get("session_date") if key != "realtime_quote" else None)
                                },
                                market_tz=market_tz,
                            )
                            or expected_session_date
                        )
                        if key == "realtime_quote":
                            eq_date = extract_quote_session_date(evidence, market_tz=market_tz)
                            if quote_session_date is None and not (isinstance(quote_raw, dict) and quote_raw):
                                quote_session_date = eq_date
                            if evidence_session_date is None:
                                evidence_session_date = eq_date
                        if quote_present and (
                            quote_session_date is None
                            or evidence_session_date is None
                            or quote_session_date != evidence_session_date
                        ):
                            continue
                        matched_intraday = True
                        if basis == "intraday_unavailable":
                            volume_ratio = None
                            break
                        if basis == "intraday_rvol_5d":
                            field = "volume_ratio" if key == "realtime_quote" else "volume_ratio_5d"
                            volume_ratio = self._safe_float(evidence.get(field))
                            if volume_ratio is not None:
                                volume_ratio = round(volume_ratio, 2)
                            break

                    raw_quote_lacks_same_session = bool(
                        isinstance(quote_raw, dict)
                        and quote_raw
                        and (
                            quote_session_date is None
                            or expected_session_date is None
                            or quote_session_date != expected_session_date
                        )
                    )
                    if (
                        not matched_intraday
                        and isinstance(quote_raw, dict)
                        and quote_raw
                        and (
                            (has_intraday_evidence and not vr_explicitly_suppressed)
                            or (vr_explicitly_suppressed and raw_quote_lacks_same_session)
                        )
                    ):
                        # Do not keep an enhanced.realtime intraday override/suppression when the raw quote lacks matching date proof.
                        volume_ratio = self._first_present(
                            quote_raw.get("volume_ratio"),
                            quote_raw.get("volumeRatio"),
                        )

        return {
            "current_price": self._safe_float(realtime_fields.get("current_price")),
            "change_pct": self._safe_float(realtime_fields.get("change_pct")),
            "volume_ratio": self._safe_float(volume_ratio),
            "turnover_rate": self._safe_float(turnover_rate),
        }

    @staticmethod
    def _display_stock_code(raw_code: Any) -> str:
        code = str(raw_code or "").strip()
        if not code:
            return code
        from src.services.stock_list_parser import ParseStatus, parse_analysis_target

        try:
            target = parse_analysis_target(code)
        except Exception:
            return resolve_index_stock_code(code) or code
        if target.asset_type == ParseStatus.INDEX:
            # PR #2312: registered index records always surface the parser
            # canonical (lowercase ``sh000300`` / ``csi930955``), even when the
            # persisted row was saved under a legacy uppercase canonical or an
            # explicit alias (``SH000016`` / ``000016.SH`` / ``sz399300`` /
            # ``000300.CSI``). Web identity keys therefore only need a simple
            # case fold for API/task/report codes — they must never guess a
            # canonical from prefixes/suffixes.
            return target.canonical_id
        return resolve_index_stock_code(code) or code

    def _display_market_phase_summary(self, stock_code: str, context_snapshot: Any) -> Any:
        return rebuild_market_phase_summary_for_stock_code(
            self._display_stock_code(stock_code),
            context_snapshot,
        )

    _SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

    # parser 的港股股票 canonical（``hk00700``，OR-COR-22ed4583）
    _HK_STOCK_CANONICAL_RE = re.compile(r"^hk\d{5}$")

    # 美股类别股拼写：字母-分隔符-字母（``BRK-B``/``BRK.B``/``BAC-PL``，
    # OR-COR-e330eb05）。两侧都必须是字母——带数字的 A 股市场标记（``002460.SZ``）
    # 不属于类别股，仍走展示码归一化。
    _US_CLASS_SHARE_CODE_RE = re.compile(r"^[A-Z]{1,5}[-.][A-Z]{1,5}$")

    @staticmethod
    def shanghai_day_bounds_local(query_date: date) -> Tuple[datetime, datetime]:
        """北京日历日 ``[00:00, +1d)`` 折算为服务器本地 naive 半开区间。

        issue #1661 spec 3：归组/筛选口径 = 北京时间（Asia/Shanghai）的分析
        生成日期。存储层 created_at 为服务器本地 naive 时间，边界需显式换算。
        """
        start_bj = datetime.combine(query_date, time.min, tzinfo=HistoryService._SHANGHAI_TZ)
        end_bj = start_bj + timedelta(days=1)
        start_local = start_bj.astimezone().replace(tzinfo=None)
        end_local = end_bj.astimezone().replace(tzinfo=None)
        return start_local, end_local

    @staticmethod
    def _daily_group_key(raw_code: Any, display_code: str) -> str:
        """按日回看归组 key（与个股栏 ``_stock_bar_group_key`` 同口径）。

        仅注册指数按 parser canonical 收敛显式变体（``SH000016``/``000016.CSI`` →
        ``sh000016``），且绝不与同号裸码股票折叠（``sz399001`` 指数 ≠ ``399001``
        股票，OR-COR-a911f1cb）；股票沿用展示代码归一化——旧日韩裸码 ``005930``
        经股票索引解析为 ``005930.KS`` 后与现行写法合并、``002460``/``002460.SZ``
        合并（OR-COR-c9984f4e）。parser 失败时回退既有展示归一化。

        例外（OR-COR-22ed4583）：港股股票同样取 parser canonical。展示码归一化
        只会给带市场标记的写法补 ``HK`` 前缀，裸码 ``00700`` 原样保留，于是同一只
        腾讯被拆成 ``00700`` 与 ``HK00700`` 两行、各自判「最新分析」。parser 对
        ``00700`` / ``HK00700`` / ``00700.HK`` 一律给出 ``hk00700``。

        例外（OR-COR-e330eb05）：美股类别股同样取 parser canonical——``BRK-B``/
        ``BRK.B`` 是同一只伯克希尔的两种写法，既有历史查询对两类拼写都生成双候选
        （``normalize_us_hyphen_symbol``），parser 对两者给出同一 canonical；
        展示码归一化保留连字符/点号差异，同日两份分析被拆成两行、各自份数 1，
        且 ``BRK.B`` 行误判 is_latest。收敛仅限「字母-分隔符-字母」的类别股拼写
        （``BRK-B``/``BAC-PL``）：带数字的 A 股写法（``002460.SZ``）与纯字母普通
        代码不适用——parser 对其余股票的 canonical 不能直接当归组键（裸 ``005930``
        会被判成深市 ``sz005930``、``USAPPL`` 被截成 ``APPL``），这些仍走展示码
        归一化。
        """
        from data_provider.base import normalize_stock_code
        from src.services.stock_list_parser import (
            ParseStatus,
            default_index_registry,
            parse_analysis_target,
        )

        code = str(raw_code or "").strip()
        upper_code = code.upper()
        if upper_code and is_us_index_code(upper_code):
            return US_INDEX_MAPPING[upper_code][0]
        try:
            registry = default_index_registry()
            registry_available = len(registry) > 0
        except Exception:
            registry = None
            registry_available = False
        if not registry_available and re.fullmatch(
            r"(?:CSI\d+|\d+\.CSI|(?:SH|SS|SZ|BJ)\.?\d{6}|\d{6}\.(?:SH|SS|SZ|BJ)|(?:SH|SS|SZ|BJ)\d{6}\.(?:SH|SS|SZ|BJ))",
            upper_code,
        ):
            return upper_code
        is_us_class_share = bool(
            code
            and not upper_code.endswith(".US")
            and HistoryService._US_CLASS_SHARE_CODE_RE.match(upper_code)
        )
        if code:
            try:
                target = (
                    parse_analysis_target(code, registry=registry)
                    if registry is not None
                    else parse_analysis_target(code)
                )
            except Exception:
                target = None
            if target is not None and target.canonical_id:
                if registry_available and target.asset_type == ParseStatus.INDEX:
                    return target.canonical_id
                canonical = str(target.canonical_id).lower()
                if (
                    target.asset_type == ParseStatus.STOCK
                    and HistoryService._HK_STOCK_CANONICAL_RE.match(canonical)
                ):
                    return canonical
                if (
                    target.asset_type == ParseStatus.STOCK
                    and target.exchange == "US"
                    and len(code) > 2
                    and code[:2].lower() == "us"
                    and (not code[:2].isupper() or (code.isalpha() and len(code) > 5))
                ):
                    canon_us = str(target.canonical_id).upper()
                    return canon_us[:-3] if re.fullmatch(r"[A-Z]{1,5}\.US", canon_us) else canon_us
                if target.asset_type == ParseStatus.STOCK and is_us_class_share:
                    return str(target.canonical_id)
            elif is_us_class_share:
                # parser 未能解析该拼写时仍按类别股契约折叠（BRK-B → BRK.B），
                # 与解析成功的兄弟拼写保持同组（OR-COR-e330eb05）
                from data_provider.us_index_mapping import normalize_us_hyphen_symbol

                folded = normalize_us_hyphen_symbol(code)
                if folded:
                    return folded
        normalized_display = normalize_stock_code(display_code or "")
        if re.fullmatch(r"[A-Za-z]{1,5}\.[Uu][Ss]", normalized_display):
            us_bare = normalized_display[:-3].upper()
            if not is_us_index_code(us_bare):
                return us_bare
            return normalized_display.upper()
        if re.fullmatch(r"[A-Za-z]{1,5}", normalized_display):
            return normalized_display.upper()
        return normalized_display

    def get_daily_history(
        self,
        query_date: Optional[date],
        language: str = "zh",
        page: int = 1,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """按北京时间分析生成日期获取每股当日最新分析（issue #1661）。

        query_date 缺省时（issue #2789）返回全部历史记录按分析时间倒序的分页
        结果（不做按日归组，每条记录一行，analysis_count=1），供首页历史区
        「默认全量」视图使用；is_latest 仍按全局 per-code 最新 id 标注。

        存储层单次快照（``get_daily_history_snapshot``）按上海时区边界取当日
        per-raw-code 最新全集 + 当日份数 + 全局 per-code 最新 id → 按
        ``_daily_group_key`` 合并代码变体（取 id 最大，份数求和）→ 排序分页 →
        is_latest 按规范化 code 与全局 MAX(id) 比对（被任一写法的更新分析取代
        即过期）。轻量行不含价位字段（spec 1：价位放报告详情）。
        """
        page = max(int(page or 1), 1)
        limit = max(int(limit or 20), 1)

        if query_date is None:
            # issue #2789：无日期 = 全量视图，存储层直接按分析时间倒序切页
            records, total, global_latest_by_raw_code = self.db.get_daily_history_all_snapshot(
                offset=(page - 1) * limit, limit=limit,
            )
            page_entries: List[Dict[str, Any]] = [
                {"record": record, "day_count": 1} for record in records
            ]
        else:
            day_start, day_end = self.shanghai_day_bounds_local(query_date)
            records, global_latest_by_raw_code = self.db.get_daily_history_snapshot(
                day_start=day_start, day_end=day_end,
            )

            # 规范化合并：同一 group key 只保留 id 最大的一条，当日份数求和
            merged: Dict[str, Any] = {}
            for record, day_count in records:
                raw_code = str(getattr(record, "code", "") or "")
                display_code = self._display_stock_code(raw_code)
                group_key = self._daily_group_key(raw_code, display_code)
                current = merged.get(group_key)
                if current is None:
                    merged[group_key] = {"record": record, "day_count": day_count}
                else:
                    current["day_count"] += day_count
                    if int(getattr(record, "id", 0) or 0) > int(getattr(current["record"], "id", 0) or 0):
                        current["record"] = record

            ordered = sorted(
                merged.values(),
                key=lambda entry: (
                    getattr(entry["record"], "created_at", None) or datetime.min,
                    int(getattr(entry["record"], "id", 0) or 0),
                ),
                reverse=True,
            )

            total = len(ordered)
            start = (page - 1) * limit
            page_entries = ordered[start:start + limit]

        # is_latest：与当日列表同一次读取快照的全局聚合（OR-COR-afa444c6），
        # 按规范化 code 归组取全局最大 id
        global_latest_by_group: Dict[str, int] = {}
        if page_entries:
            for raw_code, max_id in (global_latest_by_raw_code or {}).items():
                display = self._display_stock_code(str(raw_code or ""))
                group_key = self._daily_group_key(str(raw_code or ""), display)
                if group_key not in global_latest_by_group or int(max_id) > global_latest_by_group[group_key]:
                    global_latest_by_group[group_key] = int(max_id)

        items: List[Dict[str, Any]] = []
        for entry in page_entries:
            record = entry["record"]
            raw_code = str(getattr(record, "code", "") or "")
            display_code = self._display_stock_code(raw_code)
            group_key = self._daily_group_key(raw_code, display_code)
            record_id = int(getattr(record, "id", 0) or 0)
            raw_result = parse_json_field(getattr(record, "raw_result", None))
            # 摘要列缺失时回退 raw_result（与 /history/stocks 个股栏同语义，
            # OR-COM-cb90db57），动作计算使用补齐后的评分/建议。
            score = self._coalesce_int(
                getattr(record, "sentiment_score", None),
                self._raw_result_fallback_value(raw_result, "sentiment_score"),
            )
            operation_advice = self._coalesce_text(
                getattr(record, "operation_advice", None),
                self._raw_result_fallback_value(raw_result, "operation_advice"),
            )
            # 明确动作与语言同个股栏一样从 raw_result 顶层 + summary/dashboard 容器
            # 提取（OR-COM-cb90db57）：旧记录的 action=avoid 可能只存于嵌套字段，
            # 只读顶层会退化成按评分推断的「买入」。
            action_fields = self._decision_action_fields_for_record(
                record,
                raw_result,
                sentiment_score=score,
                operation_advice=operation_advice,
                explicit_action=self._raw_result_fallback_value(raw_result, "action"),
                report_language=normalize_report_language(
                    self._raw_result_fallback_value(raw_result, "report_language")
                ),
            )
            items.append(
                {
                    "id": record_id,
                    "code": display_code,
                    "name": str(getattr(record, "name", None) or ""),
                    "report_type": str(getattr(record, "report_type", None) or ""),
                    "sentiment_score": score,
                    # score 补齐后仍缺失（NULL）保持 label 缺失，不落回 0 分的"极度悲观"。
                    "sentiment_label": (
                        get_sentiment_label(int(score), language)
                        if score is not None
                        else None
                    ),
                    "operation_advice": operation_advice,
                    "action": action_fields["action"],
                    "action_label": action_fields["action_label"],
                    "trend_prediction": getattr(record, "trend_prediction", None),
                    "is_latest": global_latest_by_group.get(group_key) == record_id,
                    "analysis_count": int(entry["day_count"]),
                    # 列表按北京日归组，行内钟点同样以北京时区呈现（OR-COR-71b5736f）
                    "created_at": self._serialize_created_at_shanghai(
                        getattr(record, "created_at", None)
                    ) or "",
                }
            )

        return {"total": total, "page": page, "limit": limit, "items": items}

    @staticmethod
    def _serialize_created_at_shanghai(value: Optional[datetime]) -> Optional[str]:
        """Serialize stored timestamps in Beijing time with an explicit offset.

        存储为服务器本地 naive 时间（tz-aware 值按原时区折算）。列表按北京日
        归组，行内钟点必须同口径（OR-COR-71b5736f），不得暴露服务器本地钟点。
        """
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.astimezone()
        return value.astimezone(HistoryService._SHANGHAI_TZ).isoformat()

    @staticmethod
    def _raw_result_fallback_value(raw_result: Any, key: str) -> Any:
        """Mirror ``/history/stocks`` 的 ``_raw_result_value``：顶层 + summary/dashboard 容器。"""
        if not isinstance(raw_result, dict):
            return None
        value = raw_result.get(key)
        if value is not None and value != "":
            return value
        for container_key in ("summary", "dashboard"):
            container = raw_result.get(container_key)
            if isinstance(container, dict):
                nested_value = container.get(key)
                if nested_value is not None and nested_value != "":
                    return nested_value
        return None

    @staticmethod
    def _coalesce_int(*values: Any) -> Optional[int]:
        for value in values:
            if value is None or isinstance(value, bool):
                continue
            if isinstance(value, str) and not value.strip():
                continue
            try:
                return int(float(value))
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _coalesce_text(*values: Any) -> Optional[str]:
        for value in values:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return None

    @staticmethod
    def _extract_market_review_region(context_snapshot: Any) -> Optional[str]:
        snapshot = parse_json_field(context_snapshot)
        if not isinstance(snapshot, dict):
            return None

        region = snapshot.get("market_review_region")
        if not isinstance(region, str):
            payload = snapshot.get("market_review_payload")
            region = payload.get("region") if isinstance(payload, dict) else None

        normalized = region.strip() if isinstance(region, str) else ""
        return normalized or None

    def _record_to_list_item_dict(self, record) -> Dict[str, Any]:
        raw_result = parse_json_field(getattr(record, "raw_result", None))
        model_used = raw_result.get("model_used") if isinstance(raw_result, dict) else None
        display_code = self._display_stock_code(record.code)
        market_fields = self._extract_history_market_fields(
            getattr(record, "context_snapshot", None)
        )
        market_phase_summary = self._display_market_phase_summary(
            record.code,
            getattr(record, "context_snapshot", None),
        )
        action_fields = self._decision_action_fields_for_record(record, raw_result)
        analysis_summary = record.analysis_summary
        if getattr(record, "report_type", None) == "market_review":
            market_review_content = self._extract_market_review_content(record, raw_result)
            analysis_summary = self._market_review_summary(
                record.analysis_summary,
                market_review_content,
            )

        return {
            "id": record.id,
            "query_id": record.query_id,
            "stock_code": display_code,
            "stock_name": record.name,
            "report_type": record.report_type,
            "region": self._extract_market_review_region(
                getattr(record, "context_snapshot", None)
            ),
            "trend_prediction": record.trend_prediction,
            "analysis_summary": analysis_summary,
            "sentiment_score": record.sentiment_score,
            "operation_advice": record.operation_advice,
            "action": action_fields["action"],
            "action_label": action_fields["action_label"],
            "model_used": normalize_model_used(model_used),
            "created_at": self._serialize_created_at(record.created_at),
            "market_phase_summary": market_phase_summary,
            "asset_type": self._asset_type_for_record(record),
            **market_fields,
        }

    @staticmethod
    def _asset_type_for_record(record) -> Optional[str]:
        """Return the parser-derived optional ``asset_type`` for a history row.

        Uses the *persisted* ``record.code`` (never the display code) via
        :func:`asset_type_from_canonical_code`, so ``sh000016`` is ``index``,
        bare ``000016`` is ``stock`` and market review rows (``MARKET``) omit
        the field. Optional by contract: legacy clients simply ignore it.
        """
        from src.services.analysis_service import asset_type_from_canonical_code

        return asset_type_from_canonical_code(getattr(record, "code", None))

    def _resolve_record(
        self,
        record_id: str,
        *,
        code: Optional[str] = None,
        report_type: Optional[str] = None,
    ):
        """
        Resolve a record_id parameter to an AnalysisHistory object.

        Tries integer primary key first; falls back to query_id string lookup
        when the value is not a valid integer.

        Args:
            record_id: integer PK (as string) or query_id string

        Returns:
            AnalysisHistory object or None
        """
        try:
            int_id = int(record_id)
            record = self.db.get_analysis_history_by_id(int_id)
            if record:
                return record
        except (ValueError, TypeError):
            pass
        # Fall back to query_id lookup. Keep the old no-kwargs call for
        # unfiltered paths so existing test doubles and integrations remain compatible.
        if code is None and report_type is None:
            return self.db.get_latest_analysis_by_query_id(record_id)
        return self.db.get_latest_analysis_by_query_id(
            record_id,
            code=code,
            report_type=report_type,
        )

    def resolve_and_get_detail(self, record_id: str) -> Optional[Dict[str, Any]]:
        """
        Resolve record_id (int PK or query_id string) and return history detail.

        Args:
            record_id: integer PK (as string) or query_id string

        Returns:
            Complete analysis report dict, or None
        """
        try:
            record = self._resolve_record(record_id)
            if not record:
                return None
            return self._record_to_detail_dict(record)
        except Exception as e:
            logger.error(f"resolve_and_get_detail failed for {record_id}: {e}", exc_info=True)
            return None

    def resolve_and_get_news(self, record_id: str, limit: int = 20) -> List[Dict[str, str]]:
        """
        Resolve record_id (int PK or query_id string) and return associated news.

        Args:
            record_id: integer PK (as string) or query_id string
            limit: max items to return

        Returns:
            List of news intel dicts
        """
        try:
            record = self._resolve_record(record_id)
            if not record:
                logger.warning(f"resolve_and_get_news: record not found for {record_id}")
                return []
            return self.get_news_intel(query_id=record.query_id, limit=limit)
        except Exception as e:
            logger.error(f"resolve_and_get_news failed for {record_id}: {e}", exc_info=True)
            return []

    def resolve_and_get_diagnostics(self, record_id: str) -> Optional[Dict[str, Any]]:
        """
        Resolve record_id and return a user-facing run diagnostic summary.

        Legacy records without diagnostic snapshots return an ``unknown``
        summary instead of failing. Storage and JSON parsing errors are
        propagated so callers can surface backend failures accurately.
        """
        record = self._resolve_record(record_id)
        if not record:
            return None

        return build_run_diagnostic_summary(
            context_snapshot=self._parse_diagnostic_json_field(
                getattr(record, "context_snapshot", None),
                "context_snapshot",
            ),
            raw_result=self._parse_diagnostic_json_field(
                getattr(record, "raw_result", None),
                "raw_result",
            ),
            report_saved=True,
            query_id=getattr(record, "query_id", None),
            stock_code=getattr(record, "code", None),
        )

    def resolve_and_get_run_flow(
        self,
        record_id: str,
        *,
        code: Optional[str] = None,
        report_type: Optional[str] = None,
    ):
        """
        Resolve record_id and return a sanitized run-flow snapshot.

        Uses the same strict JSON parsing behavior as diagnostics so malformed
        persisted payloads surface as backend errors instead of partial graphs.
        """
        record = self._resolve_record(record_id, code=code, report_type=report_type)
        if not record:
            return None

        from src.services.run_flow import build_history_run_flow_snapshot

        return build_history_run_flow_snapshot(
            record,
            context_snapshot=self._parse_diagnostic_json_field(
                getattr(record, "context_snapshot", None),
                "context_snapshot",
            ),
            raw_result=self._parse_diagnostic_json_field(
                getattr(record, "raw_result", None),
                "raw_result",
            ),
        )

    @staticmethod
    def _parse_diagnostic_json_field(value: Any, field_name: str) -> Any:
        """Strict JSON parser for persisted diagnostic inputs."""
        if value is None:
            return None
        if isinstance(value, str):
            if not value.strip():
                return None
            try:
                return json.loads(value)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError(f"invalid {field_name} JSON") from exc
        return value

    def get_history_detail_by_id(self, record_id: int) -> Optional[Dict[str, Any]]:
        """
        Get history report detail.

        Uses database primary key for precise query, avoiding returning incorrect records 
        due to duplicate query_id in batch analysis.

        Args:
            record_id: Analysis history record primary key ID

        Returns:
            Complete analysis report dictionary, or None if not exists
        """
        try:
            record = self.db.get_analysis_history_by_id(record_id)
            if not record:
                return None
            return self._record_to_detail_dict(record)
        except Exception as e:
            logger.error(f"Failed to query history details by ID: {e}", exc_info=True)
            return None

    def get_latest_fundamental_snapshot(
        self,
        *,
        query_id: str,
        stock_code: str,
    ) -> Optional[Dict[str, Any]]:
        """Read the same persisted fundamental fallback used by history detail APIs."""
        return self.db.get_latest_fundamental_snapshot(
            query_id=query_id,
            code=stock_code,
        )

    @staticmethod
    def _normalize_display_sniper_value(value: Any) -> Optional[str]:
        """Normalize sniper point values for history display."""
        if value is None:
            return None
        text = str(value).strip()
        if not text or text in {"-", "—", "N/A"}:
            return None
        return text

    def _get_display_sniper_points(self, record, raw_result: Any) -> Dict[str, Optional[str]]:
        """Prefer raw dashboard sniper strings for history display, then fall back to numeric DB columns."""
        raw_points: Dict[str, Any] = {}
        if isinstance(raw_result, dict):
            for candidate in (raw_result.get("dashboard"), raw_result):
                if not isinstance(candidate, dict):
                    continue
                raw_points = find_sniper_points(candidate) or raw_points
                if any(raw_points.get(k) is not None for k in ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")):
                    break

        display_points: Dict[str, Optional[str]] = {}
        for field in ("ideal_buy", "secondary_buy", "stop_loss", "take_profit"):
            raw_value = self._normalize_display_sniper_value(raw_points.get(field))
            if raw_value is not None:
                display_points[field] = raw_value
                continue
            db_value = getattr(record, field, None)
            display_points[field] = str(db_value) if db_value is not None else None
        return display_points

    @staticmethod
    def _extract_market_review_content(record, raw_result: Any) -> Optional[str]:
        """Return persisted market review content from raw_result or news_content."""
        if isinstance(raw_result, dict):
            for field in ("raw_response", "market_review_report"):
                content = raw_result.get(field)
                if isinstance(content, str) and content.strip():
                    return content

        news_content = getattr(record, "news_content", None)
        if isinstance(news_content, str) and news_content.strip():
            return news_content
        return None

    @staticmethod
    def _market_review_summary(
        persisted_summary: Any,
        markdown: Any,
        *,
        limit: int = 120,
    ) -> Optional[str]:
        """Return a stable short summary without leaking report Markdown or metadata."""
        persisted = str(persisted_summary or "").strip()
        if persisted:
            return persisted

        source = str(markdown or "").strip()
        if not source:
            return None

        # Full reports can contain internal reference metadata, tables, links and
        # fenced diagnostic payloads. Keep readable prose only for summary fields.
        source = re.sub(r"```[^\n]*\n.*?```", " ", source, flags=re.DOTALL)
        source = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", source)
        source = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", source)
        source = re.sub(r"<[^>]+>", " ", source)
        # Strip table pipes before markdown_to_plain_text so prose excerpts stay flat
        # without injecting bullet markers from notification table flattening.
        source = re.sub(r"[`~|]", " ", source)
        text = markdown_to_plain_text(source)
        text = re.sub(r"[`~|]", " ", text)
        text = re.sub(r"^\s*:?-{3,}:?(?:\s+:?-{3,}:?)+\s*$", " ", text, flags=re.MULTILINE)
        text = re.sub(r"^[+\d]+[.)]\s+", "", text, flags=re.MULTILINE)
        text = re.sub(r"\s+", " ", text).strip(" •-—")
        if not text:
            return None
        if len(text) > limit:
            return text[:limit].rstrip() + "…"
        return text

    def _record_to_detail_dict(self, record) -> Dict[str, Any]:
        """
        Convert an AnalysisHistory ORM record to a detail response dict.
        """
        raw_result = parse_json_field(record.raw_result)

        model_used = (raw_result or {}).get("model_used") if isinstance(raw_result, dict) else None
        model_used = normalize_model_used(model_used)
        sniper_points = self._get_display_sniper_points(record, raw_result)

        context_snapshot = None
        if record.context_snapshot:
            try:
                context_snapshot = json.loads(record.context_snapshot)
            except json.JSONDecodeError:
                context_snapshot = record.context_snapshot

        report_language = normalize_report_language(
            raw_result.get("report_language") if isinstance(raw_result, dict) else None
        )
        news_disclosure = empty_news_disclosure_from_stored(
            raw_result,
            context_snapshot,
            report_language,
        )

        market_review_content = None
        analysis_summary = record.analysis_summary
        if getattr(record, "report_type", None) == "market_review":
            market_review_content = self._extract_market_review_content(record, raw_result)
            analysis_summary = self._market_review_summary(
                record.analysis_summary,
                market_review_content,
            )

        action_fields = self._decision_action_fields_for_record(record, raw_result)
        display_code = self._display_stock_code(record.code)
        market_phase_summary = self._display_market_phase_summary(record.code, context_snapshot)
        return {
            "id": record.id,
            "query_id": record.query_id,
            "stock_code": display_code,
            "storage_stock_code": str(record.code or "").strip(),
            "stock_name": record.name,
            "report_type": record.report_type,
            "created_at": self._serialize_created_at(record.created_at),
            "model_used": model_used,
            "analysis_summary": analysis_summary,
            "operation_advice": record.operation_advice,
            "action": action_fields["action"],
            "action_label": action_fields["action_label"],
            "trend_prediction": record.trend_prediction,
            "sentiment_score": record.sentiment_score,
            "sentiment_label": self._get_sentiment_label(record.sentiment_score or 50),
            "ideal_buy": sniper_points.get("ideal_buy"),
            "secondary_buy": sniper_points.get("secondary_buy"),
            "stop_loss": sniper_points.get("stop_loss"),
            "take_profit": sniper_points.get("take_profit"),
            "news_content": market_review_content or record.news_content,
            "empty_news_disclosure": news_disclosure,
            "raw_result": raw_result,
            "context_snapshot": context_snapshot,
            "market_phase_summary": market_phase_summary,
        }

    def _decision_action_fields_for_record(
        self,
        record,
        raw_result: Any,
        *,
        sentiment_score: Any = None,
        operation_advice: Any = None,
        explicit_action: Any = None,
        report_language: Any = None,
    ) -> Dict[str, Any]:
        """Compute display action fields; overrides take precedence when not None.

        ``sentiment_score``/``operation_advice`` 由调用方显式补齐（如列表服务把
        raw_result 回退值并入，OR-COM-cb90db57）后传入，保证动作与展示口径一致；
        缺省时保持既有行为（raw_result → record 列）。

        ``explicit_action``/``report_language`` 同理（OR-COM-cb90db57）：按日列表像
        /history/stocks 个股栏一样，从 raw_result 顶层与 summary/dashboard 容器提取
        这两个字段后传入；缺省时只读顶层，其余调用方行为不变。
        """
        raw = raw_result if isinstance(raw_result, dict) else {}
        advice = operation_advice or raw.get("operation_advice") or getattr(record, "operation_advice", None)
        score = sentiment_score if sentiment_score is not None else getattr(record, "sentiment_score", None)
        return display_action_fields(
            operation_advice=advice,
            explicit_action=explicit_action if explicit_action is not None else raw.get("action"),
            action_label=raw.get("action_label"),
            report_type=getattr(record, "report_type", None),
            report_language=(
                report_language
                if report_language is not None
                else normalize_report_language(raw.get("report_language"))
            ),
            sentiment_score=score,
            guardrail_reason=extract_decision_guardrail_reason(raw),
        )

    def delete_history_records(self, record_ids: List[int]) -> int:
        """
        Delete specified analysis history records.

        Args:
            record_ids: List of history record primary key IDs

        Returns:
            Number of records actually deleted

        Raises:
            Exception: Re-raises any storage-layer exception so the API caller
                       receives a proper 500 error instead of a silent success.
        """
        return self.db.delete_analysis_history_records(record_ids)

    def get_news_intel(self, query_id: str, limit: int = 20) -> List[Dict[str, str]]:
        """
        Get news intelligence associated with a specified query_id.

        Args:
            query_id: Unique analysis identifier
            limit: Result limit

        Returns:
            List of news intelligence (containing title, snippet, and url)
        """
        try:
            records = self.db.get_news_intel_by_query_id(query_id=query_id, limit=limit)

            if not records:
                records = self._fallback_news_by_analysis_context(query_id=query_id, limit=limit)

            items: List[Dict[str, str]] = []
            for record in records:
                snippet = (record.snippet or "").strip()
                if len(snippet) > 200:
                    snippet = f"{snippet[:197]}..."
                items.append({
                    "title": record.title,
                    "snippet": snippet,
                    "url": record.url,
                })

            return items

        except Exception as e:
            logger.error(f"Failed to query news intelligence: {e}", exc_info=True)
            return []

    def get_news_intel_by_record_id(self, record_id: int, limit: int = 20) -> List[Dict[str, str]]:
        """
        Get associated news intelligence based on analysis history record ID.

        Parses record_id to query_id, then calls get_news_intel.

        Args:
            record_id: Analysis history primary key ID
            limit: Result limit

        Returns:
            List of news intelligence (containing title, snippet, and url)
        """
        try:
            # Look up the corresponding AnalysisHistory record by record_id
            record = self.db.get_analysis_history_by_id(record_id)
            if not record:
                logger.warning(f"No analysis record found for record_id={record_id}")
                return []

            # Get query_id from record, then call original method
            return self.get_news_intel(query_id=record.query_id, limit=limit)

        except Exception as e:
            logger.error(f"Failed to query news intelligence by record_id: {e}", exc_info=True)
            return []

    def _fallback_news_by_analysis_context(self, query_id: str, limit: int) -> List[Any]:
        """
        Fallback by analysis context when direct query_id lookup returns no news.

        Typical scenarios:
        - URL-level dedup keeps one canonical news row across repeated analyses.
        - Legacy records may have different historical query_id strategies.
        """
        records = self.db.get_analysis_history(query_id=query_id, limit=1)
        if not records:
            return []

        analysis = records[0]
        if not analysis.code or not analysis.created_at:
            return []

        # Narrow down to same-stock recent news, then filter by analysis time window.
        days = max(1, (datetime.now() - analysis.created_at).days + 1)
        candidates = self.db.get_recent_news(code=analysis.code, days=days, limit=max(limit * 5, 50))

        start_time = analysis.created_at - timedelta(hours=6)
        end_time = analysis.created_at + timedelta(hours=6)
        matched = [
            item for item in candidates
            if item.fetched_at and start_time <= item.fetched_at <= end_time
        ]

        # 历史兜底链路也做发布时间硬过滤，避免旧库脏数据重新冒出。
        cfg = get_config()
        window_days = resolve_news_window_days(
            news_max_age_days=getattr(cfg, "news_max_age_days", 3),
            news_strategy_profile=getattr(cfg, "news_strategy_profile", "short"),
        )
        # Anchor to analysis date instead of "today" to preserve historical context.
        anchor_date = analysis.created_at.date()
        latest_allowed = anchor_date + timedelta(days=1)
        earliest_allowed = anchor_date - timedelta(days=max(0, window_days - 1))

        filtered = []
        for item in matched:
            if not item.published_date:
                continue
            if isinstance(item.published_date, datetime):
                published = item.published_date.date()
            elif isinstance(item.published_date, date):
                published = item.published_date
            else:
                continue
            if earliest_allowed <= published <= latest_allowed:
                filtered.append(item)

        return filtered[:limit]
    
    def _get_sentiment_label(self, score: int) -> str:
        """
        Get sentiment label based on score.

        Args:
            score: Sentiment score (0-100)

        Returns:
            Sentiment label
        """
        if score >= 80:
            return "极度乐观"
        elif score >= 60:
            return "乐观"
        elif score >= 40:
            return "中性"
        elif score >= 20:
            return "悲观"
        else:
            return "极度悲观"

    def get_markdown_report(self, record_id: str) -> Optional[str]:
        """
        Generate a Markdown report for a single analysis history record.

        This method reconstructs an AnalysisResult from the stored raw_result
        and generates a detailed Markdown report similar to the push notifications.

        Args:
            record_id: integer PK (as string) or query_id string

        Returns:
            Markdown formatted report string, or None if record not found

        Raises:
            MarkdownReportGenerationError: If report generation fails due to internal errors
        """
        record = self._resolve_record(record_id)
        if not record:
            logger.warning(f"get_markdown_report: record not found for {record_id}")
            return None

        # Rebuild AnalysisResult from raw_result
        raw_result = parse_json_field(record.raw_result)
        if not raw_result:
            logger.error(f"get_markdown_report: raw_result is empty for {record_id}")
            raise MarkdownReportGenerationError(
                f"raw_result is empty or invalid for record {record_id}",
                record_id=record_id
            )

        if getattr(record, "report_type", None) == "market_review":
            markdown_report = self._extract_market_review_content(record, raw_result)
            if markdown_report:
                return markdown_report
            logger.error(f"get_markdown_report: market review report is empty for {record_id}")
            raise MarkdownReportGenerationError(
                f"market review report is empty for record {record_id}",
                record_id=record_id,
            )

        try:
            result = self._rebuild_analysis_result(raw_result, record)
        except Exception as e:
            logger.error(f"get_markdown_report: failed to rebuild AnalysisResult for {record_id}: {e}", exc_info=True)
            raise MarkdownReportGenerationError(
                f"Failed to rebuild AnalysisResult: {str(e)}",
                record_id=record_id
            ) from e

        if not result:
            logger.error(f"get_markdown_report: _rebuild_analysis_result returned None for {record_id}")
            raise MarkdownReportGenerationError(
                "Failed to rebuild AnalysisResult from raw_result",
                record_id=record_id
            )

        # Generate Markdown report
        try:
            return self._generate_single_stock_markdown(result, record)
        except Exception as e:
            logger.error(f"get_markdown_report: failed to generate markdown for {record_id}: {e}", exc_info=True)
            raise MarkdownReportGenerationError(
                f"Failed to generate markdown report: {str(e)}",
                record_id=record_id
            ) from e

    def _rebuild_analysis_result(
        self,
        raw_result: Dict[str, Any],
        record
    ) -> Optional[AnalysisResult]:
        """
        Rebuild an AnalysisResult object from stored raw_result dict.

        Args:
            raw_result: The parsed raw_result JSON dict
            record: The AnalysisHistory ORM record

        Returns:
            AnalysisResult object or None
        """
        try:
            from src.analyzer import AnalysisResult
            from src.services.candlestick_evidence import extract_candlestick_patterns
            # Extract dashboard data if available
            dashboard = raw_result.get("dashboard", {})
            context_snapshot = parse_json_field(getattr(record, "context_snapshot", None))
            news_result_count, news_result_count_known = persisted_news_result_state(
                raw_result,
                context_snapshot,
            )
            candlestick_patterns = extract_candlestick_patterns(raw_result, context_snapshot)

            # Build AnalysisResult with available data
            result = AnalysisResult(
                code=raw_result.get("code", record.code),
                name=raw_result.get("name", record.name),
                sentiment_score=raw_result.get("sentiment_score", record.sentiment_score or 50),
                trend_prediction=raw_result.get("trend_prediction", record.trend_prediction or ""),
                operation_advice=raw_result.get("operation_advice", record.operation_advice or ""),
                decision_type=raw_result.get("decision_type", "hold"),
                confidence_level=raw_result.get("confidence_level", "中"),
                report_language=normalize_report_language(raw_result.get("report_language")),
                action=raw_result.get("action"),
                action_label=raw_result.get("action_label"),
                dashboard=dashboard,
                trend_analysis=raw_result.get("trend_analysis", ""),
                short_term_outlook=raw_result.get("short_term_outlook", ""),
                medium_term_outlook=raw_result.get("medium_term_outlook", ""),
                technical_analysis=raw_result.get("technical_analysis", ""),
                ma_analysis=raw_result.get("ma_analysis", ""),
                volume_analysis=raw_result.get("volume_analysis", ""),
                pattern_analysis=raw_result.get("pattern_analysis", ""),
                fundamental_analysis=raw_result.get("fundamental_analysis", ""),
                sector_position=raw_result.get("sector_position", ""),
                company_highlights=raw_result.get("company_highlights", ""),
                news_summary=raw_result.get("news_summary", record.news_content or ""),
                market_sentiment=raw_result.get("market_sentiment", ""),
                hot_topics=raw_result.get("hot_topics", ""),
                analysis_summary=raw_result.get("analysis_summary", record.analysis_summary or ""),
                key_points=raw_result.get("key_points", ""),
                risk_warning=raw_result.get("risk_warning", ""),
                buy_reason=raw_result.get("buy_reason", ""),
                market_snapshot=raw_result.get("market_snapshot"),
                search_performed=raw_result.get("search_performed", False),
                news_result_count=news_result_count,
                news_result_count_known=news_result_count_known,
                news_evidence_present=persisted_news_evidence_present(
                    raw_result, news_result_count
                ),
                data_sources=raw_result.get("data_sources", ""),
                success=raw_result.get("success", True),
                error_message=raw_result.get("error_message"),
                current_price=raw_result.get("current_price"),
                change_pct=raw_result.get("change_pct"),
                model_used=raw_result.get("model_used"),
                candlestick_patterns=candlestick_patterns,
            )
            # These optional runtime markers are excluded from AnalysisResult.__init__.
            # Preserve unknown for historical reports that never recorded them.
            stage = raw_result.get("agent_news_status")
            if isinstance(stage, str) and stage in {
                "tool_results", "opinion_in_prompt", "no_opinion_in_prompt", "summaries_in_prompt",
                "skipped", "timeout", "fetch_failed", "empty",
            }:
                result.agent_news_status = stage
            included = raw_result.get("news_context_in_prompt")
            if isinstance(included, bool):
                result.news_context_in_prompt = included
            guardrail_reason = extract_decision_guardrail_reason(raw_result)
            if guardrail_reason:
                setattr(result, "guardrail_reason", guardrail_reason)
            return result
        except Exception as e:
            logger.error(f"Failed to rebuild AnalysisResult: {e}", exc_info=True)
            return None

    def _generate_single_stock_markdown(
        self,
        result: AnalysisResult,
        record
    ) -> str:
        """
        Generate a Markdown report for a single stock analysis.

        This follows the same format as NotificationService.generate_dashboard_report()
        using dashboard structured data for detailed report.

        Args:
            result: The AnalysisResult object
            record: The AnalysisHistory ORM record

        Returns:
            Markdown formatted report string
        """
        report_date = record.created_at.strftime("%Y-%m-%d") if record.created_at else datetime.now().strftime("%Y-%m-%d")
        report_time = record.created_at.strftime("%H:%M:%S") if record.created_at else datetime.now().strftime("%H:%M:%S")
        report_language = normalize_report_language(getattr(result, "report_language", "zh"))
        labels = get_report_labels(report_language)

        def _label(en: str, zh: str, ko: str) -> str:
            if report_language == "en":
                return en
            if report_language == "ko":
                return ko
            return zh

        analysis_date_label = _label("Analysis Date", "分析日期", "분석일")
        report_time_label = _label("Report Time", "报告生成时间", "생성 시각")
        reason_label = _label("Rationale", "操作理由", "판단 근거")
        risk_warning_label = _label("Risk Warning", "风险提示", "리스크 경고")
        technical_heading = _label("Technicals", "技术面", "기술적 분석")
        ma_label = _label("Moving Averages", "均线", "이동평균")
        volume_analysis_label = _label("Volume", "量能", "거래량")
        news_heading = _label("News Flow", "消息面", "뉴스 흐름")

        # Escape markdown special characters in stock name
        name_escaped = self._escape_md(
            get_localized_stock_name(result.name, result.code, report_language)
        ) or result.code

        # Get signal level
        signal_text, signal_emoji, signal_tag = self._get_signal_level(result)
        raw_dashboard = getattr(result, 'dashboard', None)
        dashboard = raw_dashboard if isinstance(raw_dashboard, dict) else {}

        report_lines = [
            f"# 📊 {name_escaped} ({result.code}) {labels['report_title']}",
            "",
            f"> {analysis_date_label}: **{report_date}** | {report_time_label}: {report_time}",
            "",
            "---",
            "",
        ]

        news_disclosure = empty_news_disclosure(result, report_language)
        if news_disclosure:
            report_lines.extend([news_disclosure, ""])

        # ========== 舆情与基本面概览（放在最前面）==========
        intel = dashboard.get('intelligence') if isinstance(dashboard, dict) else None
        intel = intel if isinstance(intel, dict) else {}
        if intel:
            report_lines.extend([
                f"### 📰 {labels['info_heading']}",
                "",
            ])
            # 舆情情绪总结
            if intel.get('sentiment_summary'):
                report_lines.append(f"**💭 {labels['sentiment_summary_label']}**: {intel['sentiment_summary']}")
            # 业绩预期
            if intel.get('earnings_outlook'):
                report_lines.append(f"**📊 {labels['earnings_outlook_label']}**: {intel['earnings_outlook']}")
            # 风险警报（醒目显示）
            risk_alerts = intel.get('risk_alerts')
            if isinstance(risk_alerts, list) and risk_alerts:
                report_lines.append("")
                report_lines.append(f"**🚨 {labels['risk_alerts_label']}**:")
                for alert in risk_alerts:
                    report_lines.append(f"- {alert}")
            # 利好催化
            catalysts = intel.get('positive_catalysts')
            if isinstance(catalysts, list) and catalysts:
                report_lines.append("")
                report_lines.append(f"**✨ {labels['positive_catalysts_label']}**:")
                for cat in catalysts:
                    report_lines.append(f"- {cat}")
            # 最新消息
            if intel.get('latest_news'):
                report_lines.append("")
                report_lines.append(f"**📢 {labels['latest_news_label']}**: {intel['latest_news']}")
            report_lines.append("")

        # ========== 核心结论 ==========
        core = dashboard.get('core_conclusion') if isinstance(dashboard, dict) else None
        core = core if isinstance(core, dict) else {}
        one_sentence = core.get('one_sentence', result.analysis_summary)
        time_sense = core.get('time_sensitivity', labels['default_time_sensitivity'])
        pos_advice = core.get('position_advice')
        pos_advice = pos_advice if isinstance(pos_advice, dict) else {}

        report_lines.extend([
            f"### 📌 {labels['core_conclusion_heading']}",
            "",
            f"**{signal_emoji} {signal_text}** | {localize_trend_prediction(result.trend_prediction, report_language)}",
            "",
            f"> **{labels['one_sentence_label']}**: {one_sentence}",
            "",
            f"⏰ **{labels['time_sensitivity_label']}**: {time_sense}",
            "",
        ])
        # 持仓分类建议
        if pos_advice:
            report_lines.extend([
                f"| {labels['position_status_label']} | {labels['action_advice_label']} |",
                "|---------|---------|",
                f"| 🆕 **{labels['no_position_label']}** | {pos_advice.get('no_position', self._get_display_operation_advice(result, report_language))} |",
                f"| 💼 **{labels['has_position_label']}** | {pos_advice.get('has_position', labels['continue_holding'])} |",
                "",
            ])

        # ========== 行情快照 ==========
        self._append_market_snapshot_to_report(report_lines, result, labels)

        # ========== 近期已确认 K 线形态 ==========
        from src.services.candlestick_evidence import format_candlestick_evidence

        candlestick_text = format_candlestick_evidence(
            getattr(result, "candlestick_patterns", None),
            report_language,
        )
        if candlestick_text:
            report_lines.extend([
                f"**{labels['candlestick_patterns_label']}**: {candlestick_text}",
                "",
            ])

        # ========== 数据透视 ==========
        data_persp = dashboard.get('data_perspective') if isinstance(dashboard, dict) else None
        data_persp = data_persp if isinstance(data_persp, dict) else {}
        if data_persp:
            trend_data = data_persp.get('trend_status')
            trend_data = trend_data if isinstance(trend_data, dict) else {}
            price_data = data_persp.get('price_position')
            price_data = price_data if isinstance(price_data, dict) else {}
            vol_data = data_persp.get('volume_analysis')
            vol_data = vol_data if isinstance(vol_data, dict) else {}
            chip_data = data_persp.get('chip_structure')
            chip_data = chip_data if isinstance(chip_data, dict) else {}

            report_lines.extend([
                f"### 📊 {labels['data_perspective_heading']}",
                "",
            ])
            # 趋势状态
            if trend_data:
                is_bullish = (
                    f"✅ {labels['yes_label']}"
                    if trend_data.get('is_bullish', False)
                    else f"❌ {labels['no_label']}"
                )
                report_lines.extend([
                    f"**{labels['ma_alignment_label']}**: {trend_data.get('ma_alignment', 'N/A')} | "
                    f"{labels['bullish_alignment_label']}: {is_bullish} | "
                    f"{labels['trend_strength_label']}: {trend_data.get('trend_score', 'N/A')}/100",
                    "",
                ])
            # 价格位置
            if price_data:
                raw_bias_status = price_data.get('bias_status', 'N/A')
                bias_status = localize_bias_status(raw_bias_status, report_language)
                bias_emoji = get_bias_status_emoji(raw_bias_status)
                report_lines.extend([
                    f"| {labels['price_metrics_label']} | {labels['metric_value_label']} |",
                    "|---------|------|",
                    f"| {labels['current_price_label']} | {price_data.get('current_price', 'N/A')} |",
                    f"| {labels['ma5_label']} | {price_data.get('ma5', 'N/A')} |",
                    f"| {labels['ma10_label']} | {price_data.get('ma10', 'N/A')} |",
                    f"| {labels['ma20_label']} | {price_data.get('ma20', 'N/A')} |",
                    f"| {labels['bias_ma5_label']} | {price_data.get('bias_ma5', 'N/A')}% {bias_emoji}{bias_status} |",
                    f"| {labels['support_level_label']} | {price_data.get('support_level', 'N/A')} |",
                    f"| {labels['resistance_level_label']} | {price_data.get('resistance_level', 'N/A')} |",
                    "",
                ])
            # 量能分析
            if vol_data:
                report_lines.extend([
                    f"**{labels['volume_label']}**: {labels['volume_ratio_label']} {vol_data.get('volume_ratio', 'N/A')} "
                    f"({vol_data.get('volume_status', '')}) | {labels['turnover_rate_label']} {vol_data.get('turnover_rate', 'N/A')}%",
                    f"💡 *{vol_data.get('volume_meaning', '')}*",
                    "",
                ])
            # 筹码结构
            if chip_data:
                if is_chip_structure_unavailable(chip_data):
                    report_lines.extend([
                        f"**{labels['chip_label']}**: {get_chip_unavailable_reason(chip_data, report_language)}",
                        "",
                    ])
                else:
                    raw_chip_health = chip_data.get('chip_health', 'N/A')
                    chip_health = localize_chip_health(raw_chip_health, report_language)
                    normalized_chip_health = str(raw_chip_health or "").strip().lower()
                    if normalized_chip_health in {"健康", "healthy"}:
                        chip_emoji = "✅"
                    elif normalized_chip_health in {"一般", "average"}:
                        chip_emoji = "⚠️"
                    else:
                        chip_emoji = "🚨"
                    report_lines.extend([
                        f"**{labels['chip_label']}**: {chip_data.get('profit_ratio', 'N/A')} | {chip_data.get('avg_cost', 'N/A')} | "
                        f"{chip_data.get('concentration', 'N/A')} {chip_emoji}{chip_health}",
                        "",
                    ])
            else:
                chip_unavailable_reason = get_chip_unavailable_reason(data_persp, report_language)
                if chip_unavailable_reason:
                    report_lines.extend([
                        f"**{labels['chip_label']}**: {chip_unavailable_reason}",
                        "",
                    ])

        # ========== 作战计划 ==========
        battle = dashboard.get('battle_plan') if isinstance(dashboard, dict) else None
        battle = battle if isinstance(battle, dict) else {}
        if battle:
            report_lines.extend([
                f"### 🎯 {labels['battle_plan_heading']}",
                "",
            ])
            # 狙击点位
            sniper = battle.get('sniper_points')
            sniper = sniper if isinstance(sniper, dict) else {}
            if sniper:
                report_lines.extend([
                    f"**📍 {labels['action_points_heading']}**",
                    "",
                    f"| {labels['level_label']} | {labels['level_price_label']} |",
                    "|---------|------|",
                    f"| {labels['ideal_buy_label']} | {self._clean_sniper_value(sniper.get('ideal_buy', 'N/A'))} |",
                    f"| {labels['secondary_buy_label']} | {self._clean_sniper_value(sniper.get('secondary_buy', 'N/A'))} |",
                    f"| {labels['stop_loss_label']} | {self._clean_sniper_value(sniper.get('stop_loss', 'N/A'))} |",
                    f"| {labels['take_profit_label']} | {self._clean_sniper_value(sniper.get('take_profit', 'N/A'))} |",
                    "",
                ])
            # 仓位策略
            position = battle.get('position_strategy')
            position = position if isinstance(position, dict) else {}
            if position:
                report_lines.extend([
                    f"**💰 {labels['suggested_position_label']}**: {clean_position_value(position.get('suggested_position'))}",
                    f"- {labels['entry_plan_label']}: {position.get('entry_plan', 'N/A')}",
                    f"- {labels['risk_control_label']}: {position.get('risk_control', 'N/A')}",
                    "",
                ])
            # 检查清单（风险 / 缺失 / 通过 分组，风险置顶）
            checklist = battle.get('action_checklist') if battle else None
            if isinstance(checklist, list) and checklist:
                report_lines.extend(build_checklist_markdown_lines(checklist, labels))

        # ========== 信号归因分析 ==========
        signal_attr = dashboard.get('signal_attribution', {}) if dashboard else {}
        if signal_attribution_has_content(signal_attr):
            report_lines.extend([
                f"### 🧭 {labels.get('signal_attribution_heading', '信号归因分析')}",
                "",
            ])
            weights_line = format_attribution_weights_line(
                signal_attribution_weight_items(signal_attr), labels
            )
            if weights_line:
                report_lines.extend([
                    f"**{labels.get('attribution_weights_label', '归因权重')}**: {weights_line}",
                    "",
                ])
            bullish = signal_attr.get('strongest_bullish_signal')
            bearish = signal_attr.get('strongest_bearish_signal')
            if bullish:
                report_lines.append(f"**🐂 {labels.get('strongest_bullish_signal_label', '最强看多信号')}**: {bullish}")
            if bearish:
                report_lines.append(f"**🐻 {labels.get('strongest_bearish_signal_label', '最强看空信号')}**: {bearish}")
            report_lines.append("")

        # ========== 多策略综合 ==========
        strategy_synthesis = normalize_strategy_synthesis_payload(
            dashboard.get('strategy_synthesis') if dashboard else None
        )
        if strategy_synthesis:
            confidence = strategy_synthesis.get('confidence')
            confidence_text = f"{confidence:.0%}" if isinstance(confidence, (int, float)) else "N/A"
            report_lines.extend([
                f"### 🧩 {labels.get('strategy_synthesis_heading', '多策略综合')}",
                "",
                (
                    f"- {labels.get('strategy_final_signal_label', '综合信号')}: "
                    f"{localize_strategy_signal(strategy_synthesis.get('final_signal', 'N/A'), report_language)} | "
                    f"{labels.get('strategy_consensus_level_label', '共识度')}: "
                    f"{localize_consensus_level(strategy_synthesis.get('consensus_level', 'N/A'), report_language)} | "
                    f"{labels.get('strategy_conflict_label', '冲突')}: "
                    f"{localize_conflict_severity(strategy_synthesis.get('conflict_severity', 'none'), report_language)} "
                    f"({strategy_synthesis.get('conflict_count', 0)}) | "
                    f"{labels.get('strategy_confidence_label', '置信度')}: {confidence_text}"
                ),
            ])
            summary = localize_strategy_synthesis_summary(strategy_synthesis, report_language)
            if summary:
                report_lines.append(f"- {labels.get('strategy_summary_label', '综合说明')}: {summary}")
            report_lines.append(
                f"- {labels.get('strategy_supporting_skills_label', '支持策略')}: "
                f"{self._format_strategy_skill_items(strategy_synthesis.get('supporting_skills'), report_language)}"
            )
            report_lines.append(
                f"- {labels.get('strategy_opposing_skills_label', '反方策略')}: "
                f"{self._format_strategy_skill_items(strategy_synthesis.get('opposing_skills'), report_language)}"
            )
            invalid_count = strategy_invalid_opinion_count(strategy_synthesis)
            if invalid_count:
                invalid_label_template = labels.get(
                    "strategy_invalid_opinions_label",
                    "另有 {count} 个策略解析失败",
                )
                try:
                    invalid_text = invalid_label_template.format(count=invalid_count)
                except (KeyError, IndexError):
                    invalid_text = f"{invalid_label_template}: {invalid_count}"
                report_lines.append(f"- {invalid_text}")
            report_lines.append("")

        # ========== 如果没有 dashboard，显示传统格式 ==========
        if not dashboard:
            # 操作理由
            if result.buy_reason:
                report_lines.extend([
                    f"**💡 {reason_label}**: {result.buy_reason}",
                    "",
                ])
            # 风险提示
            if result.risk_warning:
                report_lines.extend([
                    f"**⚠️ {risk_warning_label}**: {result.risk_warning}",
                    "",
                ])
            # 技术面分析
            if result.ma_analysis or result.volume_analysis:
                report_lines.extend([
                    f"### 📊 {technical_heading}",
                    "",
                ])
                if result.ma_analysis:
                    report_lines.append(f"**{ma_label}**: {result.ma_analysis}")
                if result.volume_analysis:
                    report_lines.append(f"**{volume_analysis_label}**: {result.volume_analysis}")
                report_lines.append("")
            # 消息面
            if result.news_summary:
                report_lines.extend([
                    f"### 📰 {news_heading}",
                    f"{result.news_summary}",
                    "",
                ])

        # ========== 底部 ==========
        report_lines.extend([
            "---",
            "",
            f"*{labels['generated_at_label']}: {report_time}*",
        ])

        return "\n".join(report_lines)

    @staticmethod
    def _format_strategy_skill_items(items: Any, report_language: str = "zh") -> str:
        none_text = get_report_labels(report_language).get("none_label", "None")
        if not isinstance(items, list):
            return none_text
        formatted: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            skill_id = str(item.get("skill_id") or "").strip()
            signal = str(item.get("signal") or "").strip()
            confidence = item.get("confidence")
            if not skill_id:
                continue
            suffix = f"/{localize_strategy_signal(signal, report_language)}" if signal else ""
            if isinstance(confidence, (int, float)):
                suffix += f"/{confidence:.0%}"
            formatted.append(f"{localize_strategy_skill(skill_id, report_language)}{suffix}")
        return "、".join(formatted) if formatted else none_text

    @staticmethod
    def _escape_md(text: Optional[str]) -> str:
        """Escape markdown special characters."""
        if not text:
            return ""
        return text.replace('*', r'\*')

    @staticmethod
    def _clean_sniper_value(value: Any) -> str:
        """Clean sniper point value for display (shared with notification/template paths)."""
        return clean_sniper_value(value)

    def _get_display_operation_advice(
        self,
        result: AnalysisResult,
        report_language: Optional[str] = None,
    ) -> str:
        return display_operation_advice_for_result(
            result,
            report_language=report_language or getattr(result, "report_language", "zh"),
        )

    def _get_signal_level(self, result: AnalysisResult) -> Tuple[str, str, str]:
        """Get display text and signal metadata from the resolved action."""
        report_language = getattr(result, "report_language", "zh")
        display_fields = display_action_fields_for_result(
            result,
            report_language=report_language,
        )
        signal_advice = {
            "buy": "buy",
            "add": "buy",
            "hold": "hold",
            "reduce": "reduce",
            "sell": "sell",
            "watch": "watch",
            "avoid": "hold",
            "alert": "sell",
        }.get(display_fields["action"])
        _, emoji, signal_tag = get_signal_level(
            signal_advice or self._get_display_operation_advice(result, report_language),
            result.sentiment_score,
            report_language,
        )
        return (
            self._get_display_operation_advice(result, report_language),
            emoji,
            signal_tag,
        )

    @staticmethod
    def _safe_format_number(value: Any, fmt: str = ".2f") -> str:
        """
        Safely format a numeric value that may be a string.

        Args:
            value: The value to format (may be int, float, or string like "12.34" or "N/A")
            fmt: Format string (default: ".2f")

        Returns:
            Formatted string or original string if not a valid number
        """
        if value is None:
            return "N/A"
        if isinstance(value, (int, float)):
            return f"{value:{fmt}}"
        if isinstance(value, str):
            value = value.strip()
            if not value or value in ("N/A", "-", "—", "None"):
                return "N/A"
            try:
                return f"{float(value):{fmt}}"
            except (ValueError, TypeError):
                return value
        return str(value)

    @staticmethod
    def _append_market_snapshot_to_report(
        lines: List[str],
        result: AnalysisResult,
        labels: Dict[str, str],
    ) -> None:
        """Append market snapshot data to report lines."""
        snapshot = getattr(result, 'market_snapshot', None)
        if not snapshot:
            return

        lines.extend([
            f"### 📈 {labels['market_snapshot_heading']}",
            "",
            f"| {labels['price_metrics_label']} | {labels['metric_value_label']} |",
            "|------|------|",
        ])

        # Price info
        current_price = snapshot.get('price') or snapshot.get('current_price') or result.current_price
        change_pct = snapshot.get('change_pct') or snapshot.get('pct_chg') or result.change_pct
        if current_price is not None:
            current_str = HistoryService._safe_format_number(current_price, ".2f")
            if change_pct is not None:
                if isinstance(change_pct, str) and change_pct.strip().endswith("%"):
                    change_str = change_pct.strip()
                else:
                    change_str = f"{HistoryService._safe_format_number(change_pct, '+.2f')}%"
            else:
                change_str = "--"
            lines.append(f"| {labels['current_price_label']} | **{current_str}** ({change_str}) |")

        # Other metrics
        metrics = [
            (labels['open_label'], "open", ".2f"),
            (labels['high_label'], "high", ".2f"),
            (labels['low_label'], "low", ".2f"),
            (labels['volume_label'], "volume", ",.0f"),
            (labels['amount_label'], "amount", ",.0f"),
        ]
        for label, key, fmt in metrics:
            value = snapshot.get(key)
            if value is not None:
                formatted = HistoryService._safe_format_number(value, fmt)
                lines.append(f"| {label} | {formatted} |")

        lines.extend(["", "---", ""])
