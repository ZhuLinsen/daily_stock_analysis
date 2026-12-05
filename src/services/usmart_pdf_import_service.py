# -*- coding: utf-8 -*-
"""uSMART PDF statement import (issue #2536, phase 1 backend).

Extracts executed trades from uSMART (盈立证券) daily / monthly PDF
statements with a text layer, classifies non-trade sections so they are
never fabricated into trades, marks daily-vs-monthly statement overlap in
the preview, and flags uncertain fields instead of guessing values.

Opt-in only: the API endpoints are gated by ``USMART_PDF_IMPORT_ENABLED``
(default false). The commit path reuses the shared
``PortfolioImportService.commit_trade_records`` write path (dedup + ledger
write), so no parallel write logic is introduced here.

Phase-1 scope (explicitly NOT supported, reported instead of guessed):
- encrypted PDFs are rejected with ``encrypted_pdf_not_supported`` (no
  password handling);
- scanned/image-only statements need OCR and are out of scope;
- only executed trades are importable. Holdings (期初/期末持仓), cash flow
  (资金流水) and corporate actions (公司行为) sections are classified and
  reported per page, never converted into trades;
- unknown market tokens map to None (the account default applies at write
  time) and unparseable fee/currency cells are flagged in
  ``needs_confirmation`` instead of being silently zeroed;
- statements without a Deal No column dedup on trade content (date,
  symbol, side, quantity, price, fees, currency) instead of a row
  ordinal, so daily/monthly overlap is detected across statements;
  identical content rows without a deal number are therefore treated as
  the same trade (conservative);
- phase 1 imports no holdings baseline: a sell whose symbol has no
  recorded buy (ledger or same statement) is counted in
  ``sells_without_prior_buys`` at preview time and fails the oversell
  check at commit — there is deliberately no commit-side bypass.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.repositories.portfolio_repo import PortfolioRepository
from src.services.portfolio_import_service import PortfolioImportService

logger = logging.getLogger(__name__)

# Guard rails: statements are small text documents, not arbitrary uploads.
MAX_USMART_PDF_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_USMART_PDF_PAGES = 60

USMART_BROKER_ID = "usmart"
_IMPORT_NOTE = "pdf_import:usmart"

# Column header tokens -> canonical field. Bilingual because uSMART
# statements are bilingual; matching is on extracted text tokens (a token
# is a run of text separated by 2+ spaces, mirroring table cell layout).
_COLUMN_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "trade_date": ("Trade Date", "Trading Date", "Date", "成交日期", "交易日"),
    "code": ("Code", "Symbol", "Stock Code", "证券代码", "股票代码", "代码"),
    "name": ("Name", "Stock Name", "Security Name", "证券名称", "名称"),
    "market": ("Market", "市场"),
    "currency": ("Currency", "币种", "货币"),
    "side": ("Side", "Direction", "Buy/Sell", "买卖方向", "交易方向", "方向"),
    "quantity": ("Quantity", "Qty", "Filled Qty", "成交数量", "数量", "成交股数"),
    "price": ("Price", "Avg Price", "Average Price", "成交价", "成交均价", "价格", "均价"),
    "fee": ("Fee", "Fees", "Commission", "费用", "手续费", "佣金", "交易费用"),
    "tax": ("Tax", "Stamp Duty", "印花税", "税费"),
    "trade_uid": ("Deal No", "Deal Number", "Trade No", "Order No", "成交编号", "成交序号", "流水号"),
}

# A header line must hit at least this many distinct canonical columns.
_HEADER_MIN_COLUMNS = 4

# Section headers -> classification category. Checked in order; the first
# match wins. Trades sections reset the state back to "trades".
_SECTION_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (
        "trades",
        (
            "Trade Records", "Trades", "Transaction Records", "Executed Trades",
            "成交记录", "交易记录", "成交流水", "证券交易",
        ),
    ),
    (
        "holdings",
        (
            "Holdings", "Holdings Summary", "Period-end Holdings", "Position",
            "Positions", "期末持仓", "期初持仓", "持仓明细", "持仓总结", "持仓",
        ),
    ),
    (
        "cash_flow",
        (
            "Cash Flow", "Cash Movements", "Fund Flow", "Deposits & Withdrawals",
            "资金流水", "资金出入", "出入金", "存款", "提款",
        ),
    ),
    (
        "corporate_action",
        (
            "Corporate Actions", "Corporate Action", "Dividends", "Dividend",
            "公司行为", "股息", "分红", "拆股", "合股", "供股",
        ),
    ),
)

_STATEMENT_KIND_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "daily": ("Daily Statement", "每日结单", "日结单"),
    "monthly": ("Monthly Statement", "每月结单", "月结单"),
}

_MARKET_TOKENS: Dict[str, str] = {
    "HK": "hk", "HKEX": "hk", "HONG KONG": "hk", "香港": "hk", "港股": "hk",
    "US": "us", "NASDAQ": "us", "NYSE": "us", "美国": "us", "美股": "us",
    "SH": "cn", "SZ": "cn", "SHANGHAI": "cn", "SHENZHEN": "cn",
    "CN": "cn", "A SHARE": "cn", "沪": "cn", "深": "cn", "A股": "cn", "中国": "cn",
    "JP": "jp", "日本": "jp",
    "KR": "kr", "韩国": "kr",
    "TW": "tw", "台湾": "tw",
}

_CURRENCY_TOKENS: Dict[str, str] = {
    "HKD": "HKD", "USD": "USD", "CNY": "CNY", "CNH": "CNH", "RMB": "CNY",
    "JPY": "JPY", "KRW": "KRW", "TWD": "TWD",
    "港币": "HKD", "港元": "HKD", "美元": "USD", "人民币": "CNY",
    "日元": "JPY", "韩元": "KRW", "新台币": "TWD",
}

_COLUMN_SPLIT_RE = re.compile(r"\s{2,}|\t")
_DATE_RE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$")


class UsmartPdfImportError(Exception):
    """Raised with a stable machine-readable code for API error mapping."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class _TradeRow:
    record: Dict[str, Any]
    needs_confirmation: List[str] = field(default_factory=list)


class UsmartPdfImportService:
    """Parse uSMART PDF statements into the shared trade import pipeline."""

    # Class attributes so tests can tighten the guard rails with patch.object.
    _max_bytes = MAX_USMART_PDF_BYTES
    _max_pages = MAX_USMART_PDF_PAGES

    def __init__(
        self,
        *,
        importer: Optional[PortfolioImportService] = None,
        repo: Optional[PortfolioRepository] = None,
    ):
        self._importer = importer or PortfolioImportService()
        self._repo = repo or PortfolioRepository()

    # ------------------------------------------------------------------
    # Public API: parse -> preview -> commit (two-phase contract)
    # ------------------------------------------------------------------

    def parse_statement(self, *, content: bytes) -> Dict[str, Any]:
        """Extract, classify and normalize one statement. No DB access."""
        self._check_size(content)
        reader = self._open_reader(content)
        page_texts = self._extract_page_texts(reader)

        statement_kind = self._detect_statement_kind(page_texts)
        rows: List[_TradeRow] = []
        skipped: List[Dict[str, Any]] = []
        classified_sections: List[Dict[str, Any]] = []
        errors: List[str] = []
        trade_row_ordinal = 0

        for page_no, text in enumerate(page_texts, start=1):
            section = "other"
            column_map: Optional[Dict[str, int]] = None
            for line_no, line in enumerate(text.splitlines(), start=1):
                tokens = _split_line(line)
                if not tokens:
                    continue
                category = _match_section_header(line, tokens)
                if category is not None:
                    section = category
                    column_map = None
                    seen = {(s["page"], s["category"]) for s in classified_sections}
                    if (page_no, category) not in seen:
                        classified_sections.append(
                            {"page": page_no, "category": category}
                        )
                    continue
                if section != "trades":
                    continue
                header = _match_column_header(tokens)
                if header is not None:
                    column_map = header
                    continue
                if column_map is None:
                    # No header yet: without column indices the line cannot
                    # be normalized. Only lines that look like a row attempt
                    # are accounted; prose/footer noise stays unclassified.
                    if _looks_like_trade_row(tokens):
                        skipped.append(
                            {
                                "page": page_no,
                                "line": line_no,
                                "reason": "missing_table_header",
                            }
                        )
                    continue
                if not _row_date_cell_matches(tokens, column_map):
                    # Decide by the mapped trade_date column, not by
                    # tokens[0]: deal-no-first layouts put the date
                    # elsewhere, and an unparseable cell (e.g. dd/mm/yyyy)
                    # must be accounted for, never dropped silently
                    # (review B2-2536 M2).
                    skipped.append(
                        {
                            "page": page_no,
                            "line": line_no,
                            "reason": "row_not_parseable",
                        }
                    )
                    errors.append(
                        f"page={page_no} line={line_no}: row_not_parseable "
                        f"(trade date cell did not match YYYY-MM-DD)"
                    )
                    continue
                trade_row_ordinal += 1
                try:
                    row = self._normalize_trade_row(
                        tokens=tokens,
                        column_map=column_map,
                        page_no=page_no,
                        line_no=line_no,
                        ordinal=trade_row_ordinal,
                    )
                except ValueError:
                    # e.g. non-finite quantity/price cells from _parse_float
                    row = None
                if row is None:
                    skipped.append(
                        {"page": page_no, "line": line_no, "reason": "row_not_parseable"}
                    )
                    continue
                if row.needs_confirmation:
                    errors.append(
                        f"page={page_no} line={line_no}: needs_confirmation="
                        f"{','.join(row.needs_confirmation)}"
                    )
                rows.append(row)

        records: List[Dict[str, Any]] = []
        for row in rows:
            row.record["needs_confirmation"] = list(row.needs_confirmation)
            records.append(row.record)
        pending = sum(1 for row in rows if row.needs_confirmation)
        return {
            "broker": USMART_BROKER_ID,
            "statement_kind": statement_kind,
            "page_count": len(page_texts),
            "record_count": len(records),
            "skipped_count": len(skipped),
            "error_count": pending,
            "pending_confirmation_count": pending,
            "records": records,
            "skipped": skipped[:50],
            "errors": errors[:20],
            "classified_sections": classified_sections,
        }

    def build_preview(self, *, content: bytes, account_id: int) -> Dict[str, Any]:
        """Parse + mark duplicates against the ledger (dry-run, no write)."""
        parsed = self.parse_statement(content=content)
        duplicate_count = 0
        seen_uids: set = set()
        seen_hashes: set = set()
        seen_content_hashes: set = set()
        buy_symbols = {
            str(symbol or "").strip()
            for symbol in self._repo.list_buy_symbols(account_id)
        }

        for record in parsed["records"]:
            duplicate = False
            trade_uid = record.get("trade_uid")
            dedup_hash = record.get("dedup_hash")
            if trade_uid:
                if trade_uid in seen_uids or self._repo.has_trade_uid(account_id, trade_uid):
                    duplicate = True
            if not duplicate and dedup_hash and (
                dedup_hash in seen_hashes
                or self._repo.has_trade_dedup_hash(account_id, dedup_hash)
            ):
                duplicate = True
            # Same content without a deal number: identical split fills are
            # legitimate distinct trades, so this is informational only.
            record["possible_duplicate"] = False
            if not duplicate and not trade_uid:
                content_hash = _content_hash(record)
                if content_hash in seen_content_hashes:
                    record["possible_duplicate"] = True
                else:
                    seen_content_hashes.add(content_hash)
            record["duplicate"] = duplicate
            if duplicate:
                duplicate_count += 1
            else:
                symbol = str(record.get("symbol") or "").strip()
                if record.get("side") == "buy" and symbol:
                    buy_symbols.add(symbol)
            if trade_uid:
                seen_uids.add(trade_uid)
            if dedup_hash:
                seen_hashes.add(dedup_hash)

        # Phase 1 imports no holdings baseline, so a sell of a position
        # bought before the feature has no matching buy in the ledger and
        # would fail the oversell check at commit. Surface it as a preview
        # warning instead of adding a commit-side bypass (review B2-2536 M4).
        sells_without_prior_buys = [
            record
            for record in parsed["records"]
            if record.get("side") == "sell"
            and str(record.get("symbol") or "").strip() not in buy_symbols
        ]
        parsed["duplicate_count"] = duplicate_count
        parsed["sells_without_prior_buys"] = len(sells_without_prior_buys)
        return parsed

    def commit(
        self,
        *,
        content: bytes,
        account_id: int,
        include_uncertain: bool = False,
    ) -> Dict[str, Any]:
        """Confirm phase: parse and write through the shared import path.

        Records with ``needs_confirmation`` fields are excluded unless the
        caller explicitly passes ``include_uncertain=True`` after manually
        verifying them.
        """
        parsed = self.parse_statement(content=content)
        all_records = list(parsed["records"])
        pending = [r for r in all_records if r.get("needs_confirmation")]
        selected = all_records if include_uncertain else [
            r for r in all_records if not r.get("needs_confirmation")
        ]
        for record in selected:
            record.setdefault("note", _IMPORT_NOTE)

        result = self._importer.commit_trade_records(
            account_id=account_id,
            broker=USMART_BROKER_ID,
            records=selected,
            dry_run=False,
        )
        result["pending_confirmation_count"] = len(pending)
        result["statement_kind"] = parsed["statement_kind"]
        result["classified_sections"] = parsed["classified_sections"]
        return result

    # ------------------------------------------------------------------
    # PDF reading
    # ------------------------------------------------------------------

    @classmethod
    def _check_size(cls, content: bytes) -> None:
        if len(content) > cls._max_bytes:
            raise UsmartPdfImportError(
                "file_too_large",
                f"PDF statement exceeds the {cls._max_bytes // (1024 * 1024)}MB limit",
            )
        if not content.lstrip().startswith(b"%PDF"):
            raise UsmartPdfImportError("invalid_pdf", "File is not a PDF document")

    @staticmethod
    def _open_reader(content: bytes):
        try:
            from pypdf import PdfReader
        except ModuleNotFoundError as exc:  # pragma: no cover - env dependent
            raise UsmartPdfImportError(
                "pdf_dependency_missing",
                "pypdf is required for PDF statement import; install requirements.txt",
            ) from exc
        try:
            reader = PdfReader(io.BytesIO(content))
        except Exception as exc:
            raise UsmartPdfImportError(
                "invalid_pdf", f"PDF document could not be read: {exc}"
            ) from exc
        if reader.is_encrypted:
            raise UsmartPdfImportError(
                "encrypted_pdf_not_supported",
                "Encrypted PDF statements are not supported in phase 1",
            )
        if len(reader.pages) > UsmartPdfImportService._max_pages:
            raise UsmartPdfImportError(
                "too_many_pages",
                f"PDF has more than {UsmartPdfImportService._max_pages} pages",
            )
        return reader

    @staticmethod
    def _extract_page_texts(reader) -> List[str]:
        texts: List[str] = []
        for page in reader.pages:
            try:
                texts.append(page.extract_text() or "")
            except Exception as exc:
                raise UsmartPdfImportError(
                    "invalid_pdf", f"PDF text layer could not be read: {exc}"
                ) from exc
        return texts

    # ------------------------------------------------------------------
    # Normalization
    # ------------------------------------------------------------------

    def _normalize_trade_row(
        self,
        *,
        tokens: List[str],
        column_map: Dict[str, int],
        page_no: int,
        line_no: int,
        ordinal: int,
    ) -> Optional[_TradeRow]:

        def cell(field_name: str) -> str:
            idx = column_map.get(field_name)
            if idx is None or idx >= len(tokens):
                return ""
            return tokens[idx].strip()

        trade_date = PortfolioImportService._parse_date(cell("trade_date"))
        symbol = (cell("code") or "").strip()
        side = PortfolioImportService._normalize_side(cell("side"))
        quantity = PortfolioImportService._parse_float(cell("quantity"), field="quantity")
        price = PortfolioImportService._parse_float(cell("price"), field="price")
        if trade_date is None or not symbol or side is None:
            return None
        if quantity is None or quantity <= 0 or price is None or price <= 0:
            return None

        needs_confirmation: List[str] = []

        fee_text = cell("fee")
        fee_value = PortfolioImportService._parse_float(fee_text, field="fee") if fee_text else None
        fee = 0.0
        if fee_text and fee_value is None:
            # A fee amount exists in the statement but cannot be parsed:
            # flag it instead of silently writing 0.
            needs_confirmation.append("fee")
        elif fee_value is not None:
            fee = fee_value

        tax_text = cell("tax")
        tax_value = PortfolioImportService._parse_float(tax_text, field="tax") if tax_text else None
        tax = 0.0
        if tax_text and tax_value is None:
            needs_confirmation.append("tax")
        elif tax_value is not None:
            tax = tax_value

        market: Optional[str] = None
        market_text = cell("market")
        if market_text:
            market = _MARKET_TOKENS.get(_norm_key(market_text))
            if market is None:
                needs_confirmation.append("market")

        currency: Optional[str] = None
        currency_text = cell("currency")
        if currency_text:
            currency = _CURRENCY_TOKENS.get(_norm_key(currency_text))
            if currency is None:
                needs_confirmation.append("currency")

        trade_uid = (cell("trade_uid") or "").strip() or None
        # PDF records deliberately do NOT reuse the shared ordinal-laced
        # dedup hash: a row ordinal is only stable within one statement,
        # while the same trade sits at different line numbers in the daily
        # and the monthly statement (_pdf_dedup_hash docstring).
        record: Dict[str, Any] = {
            "trade_date": trade_date,
            "symbol": symbol,
            "side": side,
            "quantity": float(quantity),
            "price": float(price),
            "fee": float(fee),
            "tax": float(tax),
            "trade_uid": trade_uid,
            "currency": currency,
            "market": market,
            "source_page": page_no,
            "_source_line_number": ordinal,
        }
        record["dedup_hash"] = _pdf_dedup_hash(record)
        return _TradeRow(record=record, needs_confirmation=needs_confirmation)

    # ------------------------------------------------------------------
    # Statement-level detection
    # ------------------------------------------------------------------

    @staticmethod
    def _detect_statement_kind(page_texts: List[str]) -> str:
        head = "\n".join(page_texts[:1]).lower()
        for kind, keywords in _STATEMENT_KIND_KEYWORDS.items():
            for keyword in keywords:
                if keyword.lower() in head:
                    return kind
        return "unknown"


# ----------------------------------------------------------------------
# Module-level helpers (pure functions over tokens/lines)
# ----------------------------------------------------------------------

def _norm_key(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).upper()


def _split_line(line: str) -> List[str]:
    return [t.strip() for t in _COLUMN_SPLIT_RE.split(line.strip()) if t.strip()]


def _match_column_header(tokens: List[str]) -> Optional[Dict[str, int]]:
    """Return {canonical_field: token_index} if tokens form a table header."""
    matched: Dict[str, int] = {}
    for idx, token in enumerate(tokens):
        for field_name, keywords in _COLUMN_KEYWORDS.items():
            if field_name in matched:
                continue
            if _norm_key(token) in {_norm_key(k) for k in keywords}:
                matched[field_name] = idx
                break
    required = ("trade_date", "quantity", "price")
    if all(name in matched for name in required) and len(matched) >= _HEADER_MIN_COLUMNS:
        return matched
    return None


def _match_section_header(line: str, tokens: Optional[List[str]] = None) -> Optional[str]:
    """Classify a line as a section header; never on a data-row substring.

    Section keywords are only trusted on short lines (at most three
    whitespace-run tokens) whose normalized text equals or starts with the
    keyword. Trade rows legitimately contain section words (a security
    named ``DIVIDEND ACE``, cash-flow rows quoted inside a trade note); a
    bare substring match flipped the section mid-table and silently
    dropped the remaining rows (review B2-2536 M3).
    """
    if tokens is None:
        tokens = _split_line(line)
    if len(tokens) > 3:
        return None
    normalized = _norm_key(line)
    for category, keywords in _SECTION_KEYWORDS:
        for keyword in keywords:
            keyword_norm = _norm_key(keyword)
            if normalized == keyword_norm or normalized.startswith(keyword_norm):
                return category
    return None


def _row_date_cell_matches(tokens: List[str], column_map: Dict[str, int]) -> bool:
    """Whether the mapped trade_date cell parses as an ISO-like date."""
    idx = column_map.get("trade_date")
    if idx is None or idx >= len(tokens):
        return False
    return bool(_DATE_RE.match(tokens[idx].strip()))


def _pdf_dedup_hash(record: Dict[str, Any]) -> str:
    """Row-position-independent dedup key for PDF statement records.

    The shared CSV hash mixes in the per-statement row ordinal so identical
    split fills stay distinct. A PDF row ordinal is NOT stable across
    statements: the same trade sits at different line numbers in the daily
    and the monthly statement, so an ordinal-laced hash defeated
    daily/monthly overlap detection for statements without a Deal No
    column (review B2-2536 M1). Here the deal number leads the payload
    when present (split fills with distinct deal numbers stay distinct);
    without one, identical content rows hash equal and the overlapping
    copy is flagged duplicate instead of being double-counted into the
    ledger (conservative by design for phase 1).
    """
    payload = "|".join(
        [
            str(record.get("trade_uid") or ""),
            str(record.get("trade_date") or ""),
            str(record.get("symbol") or ""),
            str(record.get("side") or ""),
            f"{float(record.get('quantity', 0.0)):.8f}",
            f"{float(record.get('price', 0.0)):.8f}",
            f"{float(record.get('fee', 0.0)):.8f}",
            f"{float(record.get('tax', 0.0)):.8f}",
            str(record.get("currency") or ""),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _looks_like_trade_row(tokens: List[str]) -> bool:
    """Cheap pre-filter: first token is a date (or a code) plus a numeric cell."""
    if not tokens:
        return False
    has_date = bool(_DATE_RE.match(tokens[0]))
    has_number = any(
        re.fullmatch(r"-?[\d,]+(\.\d+)?", t) for t in tokens[1:]
    )
    return has_date and has_number


def _content_hash(record: Dict[str, Any]) -> str:
    """Content-only hash (no row ordinal) used for informational overlap."""
    clone = dict(record)
    clone["_source_line_number"] = ""
    payload = "|".join(
        [
            str(clone.get("trade_date") or ""),
            str(clone.get("symbol") or ""),
            str(clone.get("side") or ""),
            f"{float(clone.get('quantity', 0.0)):.8f}",
            f"{float(clone.get('price', 0.0)):.8f}",
            f"{float(clone.get('fee', 0.0)):.8f}",
            f"{float(clone.get('tax', 0.0)):.8f}",
            str(clone.get("currency") or ""),
            str(clone.get("_source_line_number") or ""),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
