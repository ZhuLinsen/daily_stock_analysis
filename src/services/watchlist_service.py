"""Shared stock-list identity and optimistic edits for watchlist writers."""

from __future__ import annotations

import re
from typing import Callable, TypeVar

from data_provider.base import normalize_stock_code
from data_provider.us_index_mapping import normalize_us_hyphen_symbol
from src.services.market_symbol_utils import is_suffix_market_symbol
from src.services.stock_list_parser import ParseStatus, parse_analysis_target
from src.services.system_config_service import ConfigConflictError, SystemConfigService

_EditResult = TypeVar("_EditResult")

# Stock code validation patterns (aligned with frontend validateStockCode).
# Single source of truth for both write entries: the Web API
# (``api/v1/endpoints/stocks._validate_stock_code``) and the bot
# ``/watchlist add|remove`` command both validate through
# :func:`validate_watchlist_code` so they can never drift apart.
_STOCK_CODE_RE = re.compile(
    r"^(?:\d{6}"                              # A-share 6-digit
    r"|(?:SH|SZ|BJ)\d{6}"                     # exchange-prefixed A-share
    r"|\d{6}\.(?:SH|SZ|SS|BJ)"                # exchange-suffixed A-share
    r"|\d{1,5}\.HK"                           # HK suffix format
    r"|HK\d{1,5}"                             # HK prefix format
    r"|\d{5}"                                 # bare 5-digit HK code
    r"|\d{4,5}\.T"                            # Japan Yahoo suffix format
    r"|\d{6}\.(?:KS|KQ)"                      # Korea Yahoo suffix format
    r"|\d{4,6}\.(?:TW|TWO)"                   # Taiwan Yahoo suffix format
    r"|[A-Z]{1,5}(?:\.(?:US|[A-Z]))?"         # US ticker
    r")$",
    re.IGNORECASE,
)


def validate_watchlist_code(
    code: str,
    *,
    allow_watchlist_aliases: bool = False,
) -> str:
    """Validate one stock/index code token (HTTP-free, shared contract).

    The single validation entry for every watchlist writer (Web API and bot
    command). Returns the canonical token to store; raises ``ValueError``
    with a user-facing message when the token is not supported — e.g.
    ``"HELLO WORLD"`` (:func:`canonicalize_watchlist_code` only normalizes,
    it never validates, so callers must gate on this check first).
    """
    stripped = code.strip() if code else ""
    if not stripped:
        raise ValueError("股票代码不能为空")
    if _STOCK_CODE_RE.fullmatch(stripped):
        return stripped
    if is_suffix_market_symbol(stripped, "au"):
        return stripped.upper()
    us_symbol = normalize_us_hyphen_symbol(stripped)
    if us_symbol:
        return us_symbol
    if allow_watchlist_aliases:
        if parse_analysis_target(stripped).asset_type == ParseStatus.INDEX:
            return stripped
        try:
            normalized = canonicalize_watchlist_code(stripped)
        except ValueError:  # e.g. malformed .AX symbols; report as invalid, not crash
            normalized = ""
        if _STOCK_CODE_RE.fullmatch(normalized):
            return normalized
    raise ValueError(f"'{stripped}' 不是合法的股票代码格式")


def canonicalize_watchlist_code(code: str) -> str:
    """Preserve registered index identities and normalize stock-code aliases."""
    target = parse_analysis_target(code)
    if target.asset_type == ParseStatus.INDEX:
        return target.canonical_id
    return _normalize_watchlist_stock_code(code)


def _normalize_watchlist_stock_code(code: str) -> str:
    return normalize_us_hyphen_symbol(code) or normalize_stock_code(code).upper()


def watchlist_match_key(code: str) -> str:
    target = parse_analysis_target(code)
    if target.asset_type == ParseStatus.INDEX:
        return f"index:{target.canonical_id}"
    normalized = _normalize_watchlist_stock_code(code)
    if re.fullmatch(r"\d{5}", normalized):
        normalized = f"HK{normalized}"
    return f"stock:{normalized}"


def edit_watchlist(
    service: SystemConfigService,
    edit: Callable[[list[str]], _EditResult],
) -> tuple[list[str], _EditResult]:
    """Apply an in-place edit to the latest list, retrying conflicting writes."""
    max_attempts = 4
    for attempt in range(1, max_attempts + 1):
        try:
            codes, version = service.get_watchlist_snapshot()
            updated_codes = codes.copy()
            result = edit(updated_codes)
            if updated_codes != codes:
                # A blank value falls back to each worker's process environment.
                # A separator-only value represents an explicitly empty list.
                value = ",".join(updated_codes) if updated_codes else ","
                service.update(
                    config_version=version,
                    items=[{"key": "STOCK_LIST", "value": value}],
                    reload_now=True,
                    expected_watchlist=codes,
                )
        except ConfigConflictError:
            if attempt == max_attempts:
                raise
        else:
            return updated_codes, result
