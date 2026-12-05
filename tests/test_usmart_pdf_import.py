# -*- coding: utf-8 -*-
"""Tests for uSMART PDF statement import (issue #2536 phase 1, backend only).

Covers:
- Trade row extraction from a text-layer PDF (fields + source page)
- Classification: period-end holdings / cash flow / corporate action
  sections are counted and classified, never imported as trades
- Daily vs monthly statement overlap marked as duplicate in preview
- Uncertain fee/currency marked needs_confirmation, never silently zeroed
- Encrypted / corrupt / oversized / too-many-pages degradation
- Opt-in API gate: disabled by default, preview dry-run writes nothing,
  confirm commits through the shared import write path
- Default-OFF chain: config default, registry default, .env.example
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# Keep this test runnable when optional LLM runtime deps are not installed.
try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()

import src.auth as auth
from api.app import create_app
from src.config import Config
from src.services.portfolio_service import PortfolioService
from src.storage import DatabaseManager

from src.services.usmart_pdf_import_service import (
    UsmartPdfImportError,
    UsmartPdfImportService,
)


# ---------------------------------------------------------------------------
# Synthetic text-layer PDF fixtures (hand-built, pypdf extracts the text)
# ---------------------------------------------------------------------------

def _pdf_escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def build_text_pdf(pages_text: list[list[str]]) -> bytes:
    """Build a minimal single-font text-layer PDF from lines of text."""
    import io as _io

    objs: dict[int, bytes] = {}
    n_pages = len(pages_text)
    page_obj_ids: list[int] = []
    content_obj_ids: list[int] = []
    next_id = 4
    for _ in range(n_pages):
        content_obj_ids.append(next_id)
        next_id += 1
        page_obj_ids.append(next_id)
        next_id += 1
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objs[2] = f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode()
    objs[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"
    for i, lines in enumerate(pages_text):
        parts = ["BT", "/F1 8 Tf", "10 TL"]
        y = 800
        for line in lines:
            parts.append(f"40 {y} Td")
            parts.append(f"({_pdf_escape(line)}) Tj")
            y -= 12
        parts.append("ET")
        stream = ("\n".join(parts)).encode("latin-1", "replace")
        objs[content_obj_ids[i]] = (
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
            + stream + b"\nendstream"
        )
        objs[page_obj_ids[i]] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_obj_ids[i]} 0 R >>"
        ).encode()
    buf = _io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for oid in sorted(objs):
        offsets[oid] = buf.tell()
        buf.write(f"{oid} 0 obj\n".encode() + objs[oid] + b"\nendobj\n")
    xref_pos = buf.tell()
    max_id = max(objs)
    buf.write(f"xref\n0 {max_id + 1}\n".encode())
    buf.write(b"0000000000 65535 f \n")
    for oid in range(1, max_id + 1):
        buf.write(f"{offsets[oid]:010d} 00000 n \n".encode())
    buf.write(
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF".encode()
    )
    return buf.getvalue()


TRADE_HEADER = (
    "Trade Date  Code  Name  Market  Currency  Side  Quantity  Price  "
    "Fee  Tax  Deal No"
)


def daily_statement_bytes() -> bytes:
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Daily Statement",
                "Account No: 12345678",
                "Statement Date: 2026-01-02",
                "Trade Records",
                TRADE_HEADER,
                "2026/01/02  00700  TENCENT  HK  HKD  BUY  100  300.50  15.00  0.00  D2601020001",
                "2026/01/02  600519  MOUTAI  CN  CNY  BUY  10  1500.00  3.00  21.09  D2601020002",
                "Period-end Holdings",
                "Code  Name  Quantity",
                "00700  TENCENT  100",
            ]
        ]
    )


def monthly_statement_overlapping_bytes() -> bytes:
    """Monthly statement that repeats the daily trade plus a new one."""
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Monthly Statement",
                "Account No: 12345678",
                "Statement Period: 2026-01-01 to 2026-01-31",
                "Trade Records",
                TRADE_HEADER,
                "2026/01/02  00700  TENCENT  HK  HKD  BUY  100  300.50  15.00  0.00  D2601020001",
                "2026/01/15  00700  TENCENT  HK  HKD  SELL  50  310.00  15.50  0.00  D2601150001",
                "Cash Flow",
                "Date  Amount  Currency",
                "2026/01/02  30050.00  HKD",
                "Corporate Actions",
                "Code  Action  Detail",
                "00700  Dividend  HKD 1.20 per share",
            ]
        ]
    )


def uncertain_fields_bytes() -> bytes:
    """Row with an unparseable fee and an unknown currency token."""
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Daily Statement",
                "Trade Records",
                TRADE_HEADER,
                "2026/01/02  09988  GOOD  HK  XYZ  BUY  200  12.34  N/A  0.00  D2601020003",
            ]
        ]
    )


NO_UID_TRADE_HEADER = (
    "Trade Date  Code  Name  Market  Currency  Side  Quantity  Price  Fee  Tax"
)


def no_uid_daily_bytes() -> bytes:
    """Daily statement WITHOUT a Deal No column (review B2-2536 M1)."""
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Daily Statement",
                "Trade Records",
                NO_UID_TRADE_HEADER,
                "2026/02/02  00700  TENCENT  HK  HKD  BUY  100  300.00  15.00  0.00",
                "2026/02/03  01810  XIAOMI  HK  HKD  BUY  1000  12.00  5.00  0.00",
            ]
        ]
    )


def no_uid_monthly_bytes() -> bytes:
    """Monthly overlap of the daily trade at a DIFFERENT row position.

    Without a Deal No column, only a row-position-independent hash can
    detect this overlap; the ordinal-laced CSV hash misses it (M1 repro).
    """
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Monthly Statement",
                "Trade Records",
                NO_UID_TRADE_HEADER,
                "2026/02/10  09988  ALIBABA  HK  HKD  BUY  200  88.00  9.00  0.00",
                "2026/02/02  00700  TENCENT  HK  HKD  BUY  100  300.00  15.00  0.00",
            ]
        ]
    )


def dividend_name_bytes() -> bytes:
    """Trade rows whose security name contains a section keyword (M3)."""
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Daily Statement",
                "Trade Records",
                TRADE_HEADER,
                "2026/03/02  02800  DIVIDEND ACE  HK  HKD  BUY  500  8.80  5.00  0.00  D2603020001",
                "2026/03/03  00700  TENCENT  HK  HKD  BUY  100  300.00  15.00  0.00  D2603030001",
                "2026/03/04  01810  XIAOMI  HK  HKD  BUY  1000  12.00  5.00  0.00  D2603040001",
            ]
        ]
    )


def malformed_date_bytes() -> bytes:
    """Trade row with a dd/mm/yyyy date cell (M2 silent-drop repro)."""
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Daily Statement",
                "Trade Records",
                TRADE_HEADER,
                "02/01/2026  00700  TENCENT  HK  HKD  BUY  100  300.50  15.00  0.00  D2601020099",
            ]
        ]
    )


def sell_only_bytes() -> bytes:
    """Statement with a single sell of a never-bought symbol (M4)."""
    return build_text_pdf(
        [
            [
                "uSMART Securities Limited",
                "Daily Statement",
                "Trade Records",
                TRADE_HEADER,
                "2026/04/02  00700  TENCENT  HK  HKD  SELL  100  310.00  15.00  0.00  D2604020001",
            ]
        ]
    )


def encrypted_pdf_bytes() -> bytes:
    from pypdf import PdfReader, PdfWriter

    src = io.BytesIO(daily_statement_bytes())
    writer = PdfWriter()
    writer.append(PdfReader(src))
    writer.encrypt(user_password="secret")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _find_record(records: list, trade_uid: str) -> dict:
    matches = [r for r in records if r["trade_uid"] == trade_uid]
    assert matches, f"record {trade_uid} not found in {records}"
    return matches[0]


# ---------------------------------------------------------------------------
# Parser service (no DB)
# ---------------------------------------------------------------------------

class TestUsmartPdfParseStatement:
    def test_parses_trade_rows_with_source_page(self) -> None:
        service = UsmartPdfImportService()
        parsed = service.parse_statement(content=daily_statement_bytes())

        assert parsed["broker"] == "usmart"
        assert parsed["statement_kind"] == "daily"
        assert parsed["page_count"] == 1
        assert parsed["record_count"] == 2
        assert parsed["error_count"] == 0

        first = _find_record(parsed["records"], "D2601020001")
        assert str(first["trade_date"]) == "2026-01-02"
        assert first["symbol"] == "00700"
        assert first["side"] == "buy"
        assert first["quantity"] == 100.0
        assert first["price"] == 300.50
        assert first["fee"] == 15.0
        assert first["tax"] == 0.0
        assert first["currency"] == "HKD"
        assert first["market"] == "hk"
        assert first["source_page"] == 1
        assert first["needs_confirmation"] == []
        assert first["dedup_hash"]

        second = _find_record(parsed["records"], "D2601020002")
        assert second["side"] == "buy"
        assert second["tax"] == 21.09
        assert second["market"] == "cn"

    def test_holdings_section_classified_and_never_imported(self) -> None:
        service = UsmartPdfImportService()
        parsed = service.parse_statement(content=daily_statement_bytes())

        # The period-end holdings row (00700 / 100) must not become a trade.
        symbols = [r["symbol"] for r in parsed["records"]]
        assert symbols == ["00700", "600519"]
        assert parsed["record_count"] == 2
        categories = {(s["page"], s["category"]) for s in parsed["classified_sections"]}
        assert (1, "holdings") in categories

    def test_monthly_statement_classifies_cash_and_corporate_actions(self) -> None:
        service = UsmartPdfImportService()
        parsed = service.parse_statement(content=monthly_statement_overlapping_bytes())

        assert parsed["statement_kind"] == "monthly"
        assert parsed["record_count"] == 2
        categories = {(s["page"], s["category"]) for s in parsed["classified_sections"]}
        assert (1, "cash_flow") in categories
        assert (1, "corporate_action") in categories

    def test_unknown_statement_kind_is_reported_not_guessed(self) -> None:
        content = build_text_pdf(
            [
                [
                    "uSMART Securities Limited",
                    "Trade Records",
                    TRADE_HEADER,
                    "2026/01/02  00700  TENCENT  HK  HKD  BUY  100  300.50  15.00  0.00  D2601020001",
                ]
            ]
        )
        parsed = UsmartPdfImportService().parse_statement(content=content)
        assert parsed["statement_kind"] == "unknown"
        assert parsed["record_count"] == 1

    def test_uncertain_fields_marked_not_zeroed_silently(self) -> None:
        service = UsmartPdfImportService()
        parsed = service.parse_statement(content=uncertain_fields_bytes())

        assert parsed["record_count"] == 1
        assert parsed["pending_confirmation_count"] == 1
        record = parsed["records"][0]
        assert "fee" in record["needs_confirmation"]
        assert "currency" in record["needs_confirmation"]
        # Values are not guessed: fee stays the neutral default but flagged,
        # unknown currency is None (never fabricated).
        assert record["fee"] == 0.0
        assert record["currency"] is None

    def test_encrypted_pdf_is_rejected_cleanly(self) -> None:
        service = UsmartPdfImportService()
        with pytest.raises(UsmartPdfImportError) as excinfo:
            service.parse_statement(content=encrypted_pdf_bytes())
        assert excinfo.value.code == "encrypted_pdf_not_supported"

    def test_corrupt_pdf_is_rejected_cleanly(self) -> None:
        service = UsmartPdfImportService()
        with pytest.raises(UsmartPdfImportError) as excinfo:
            service.parse_statement(content=b"this is not a pdf at all")
        assert excinfo.value.code == "invalid_pdf"

    def test_oversized_pdf_is_rejected(self) -> None:
        service = UsmartPdfImportService()
        with patch.object(UsmartPdfImportService, "_max_bytes", 10):
            with pytest.raises(UsmartPdfImportError) as excinfo:
                service.parse_statement(content=b"%PDF-1.4 way more than ten bytes")
        assert excinfo.value.code == "file_too_large"

    def test_too_many_pages_is_rejected(self) -> None:
        service = UsmartPdfImportService()
        with patch.object(UsmartPdfImportService, "_max_pages", 1):
            with pytest.raises(UsmartPdfImportError) as excinfo:
                service.parse_statement(
                    content=build_text_pdf([["a"], ["b"]])
                )
        assert excinfo.value.code == "too_many_pages"

    def test_no_trade_rows_yields_empty_preview_not_error(self) -> None:
        content = build_text_pdf([["uSMART Securities Limited", "Daily Statement"]])
        parsed = UsmartPdfImportService().parse_statement(content=content)
        assert parsed["record_count"] == 0
        assert parsed["records"] == []

    def test_security_name_with_section_keyword_does_not_flip_section(self) -> None:
        """A security named DIVIDEND ACE must not flip into corporate actions.

        Review B2-2536 M3: substring keyword matching on every data row
        flipped the section mid-table and silently dropped the remaining
        rows (3 trades lost 2).
        """
        parsed = UsmartPdfImportService().parse_statement(content=dividend_name_bytes())
        assert parsed["record_count"] == 3
        assert parsed["skipped_count"] == 0
        categories = {(s["page"], s["category"]) for s in parsed["classified_sections"]}
        assert (1, "trades") in categories
        assert (1, "corporate_action") not in categories
        assert all(r["symbol"] != "" for r in parsed["records"])

    def test_malformed_date_row_is_counted_as_skipped(self) -> None:
        """dd/mm/yyyy rows must land in skipped + errors, never vanish (M2)."""
        parsed = UsmartPdfImportService().parse_statement(content=malformed_date_bytes())
        assert parsed["record_count"] == 0
        assert parsed["skipped_count"] == 1
        assert parsed["skipped"][0]["reason"] == "row_not_parseable"
        assert parsed["skipped"][0]["page"] == 1
        assert parsed["skipped"][0]["line"] == 5
        assert parsed["errors"], "unrecognized rows must surface in errors"

    def test_no_deal_no_hash_is_row_position_independent(self) -> None:
        """Without a Deal No column the same trade must hash equal across
        statements even at different row positions (review B2-2536 M1)."""
        daily = UsmartPdfImportService().parse_statement(content=no_uid_daily_bytes())
        monthly = UsmartPdfImportService().parse_statement(content=no_uid_monthly_bytes())
        overlap_daily = next(r for r in daily["records"] if r["quantity"] == 100.0)
        overlap_monthly = next(r for r in monthly["records"] if r["quantity"] == 100.0)
        assert overlap_daily["trade_uid"] is None
        assert overlap_daily["dedup_hash"] == overlap_monthly["dedup_hash"]

    def test_no_deal_no_overlap_marked_duplicate_in_preview(self) -> None:
        daily = UsmartPdfImportService().parse_statement(content=no_uid_daily_bytes())
        overlap_hash = next(
            r["dedup_hash"] for r in daily["records"] if r["quantity"] == 100.0
        )
        service = UsmartPdfImportService(
            repo=SimpleNamespace(
                has_trade_uid=lambda account_id, trade_uid: False,
                has_trade_dedup_hash=lambda account_id, dedup_hash: dedup_hash == overlap_hash,
                list_buy_symbols=lambda account_id: set(),
            )
        )
        preview = service.build_preview(content=no_uid_monthly_bytes(), account_id=1)
        overlap = next(r for r in preview["records"] if r["quantity"] == 100.0)
        fresh = next(r for r in preview["records"] if r["quantity"] == 200.0)
        assert overlap["duplicate"] is True
        assert fresh["duplicate"] is False
        assert preview["duplicate_count"] == 1

    def test_preview_counts_sells_without_prior_buys(self) -> None:
        """Phase 1 has no holdings baseline; sells without any prior buy
        are counted as a preview warning (review B2-2536 M4)."""
        service = UsmartPdfImportService(
            repo=SimpleNamespace(
                has_trade_uid=lambda account_id, trade_uid: False,
                has_trade_dedup_hash=lambda account_id, dedup_hash: False,
                list_buy_symbols=lambda account_id: set(),
            )
        )
        preview = service.build_preview(content=sell_only_bytes(), account_id=1)
        assert preview["sells_without_prior_buys"] == 1

        covered = UsmartPdfImportService(
            repo=SimpleNamespace(
                has_trade_uid=lambda account_id, trade_uid: False,
                has_trade_dedup_hash=lambda account_id, dedup_hash: False,
                list_buy_symbols=lambda account_id: {"00700"},
            )
        )
        covered_preview = covered.build_preview(content=sell_only_bytes(), account_id=1)
        assert covered_preview["sells_without_prior_buys"] == 0


class TestUsmartPdfPreviewDedup:
    def test_cross_statement_overlap_marked_duplicate(self) -> None:
        """Monthly statement overlapping an already-imported daily statement."""
        service = UsmartPdfImportService(
            repo=SimpleNamespace(
                has_trade_uid=lambda account_id, trade_uid: trade_uid == "D2601020001",
                has_trade_dedup_hash=lambda account_id, dedup_hash: False,
                list_buy_symbols=lambda account_id: set(),
            )
        )
        preview = service.build_preview(
            content=monthly_statement_overlapping_bytes(), account_id=1
        )

        assert preview["duplicate_count"] == 1
        overlap = _find_record(preview["records"], "D2601020001")
        assert overlap["duplicate"] is True
        fresh = _find_record(preview["records"], "D2601150001")
        assert fresh["duplicate"] is False

    def test_identical_reimport_marked_duplicate_by_uid(self) -> None:
        service = UsmartPdfImportService(
            repo=SimpleNamespace(
                has_trade_uid=lambda account_id, trade_uid: True,
                has_trade_dedup_hash=lambda account_id, dedup_hash: True,
                list_buy_symbols=lambda account_id: {"00700", "600519"},
            )
        )
        preview = service.build_preview(content=daily_statement_bytes(), account_id=1)
        assert preview["duplicate_count"] == 2
        assert all(r["duplicate"] for r in preview["records"])

    def test_commit_excludes_pending_confirmation_by_default(self) -> None:
        importer = MagicMock()
        repo = SimpleNamespace(
            has_trade_uid=lambda account_id, trade_uid: False,
            has_trade_dedup_hash=lambda account_id, dedup_hash: False,
        )
        service = UsmartPdfImportService(importer=importer, repo=repo)
        service.commit(
            content=uncertain_fields_bytes(), account_id=7, include_uncertain=False
        )

        assert importer.commit_trade_records.call_count == 1
        kwargs = importer.commit_trade_records.call_args.kwargs
        assert kwargs["broker"] == "usmart"
        assert kwargs["records"] == []
        assert kwargs["dry_run"] is False

    def test_commit_with_include_uncertain_passes_all_records(self) -> None:
        importer = MagicMock()
        importer.commit_trade_records.return_value = {"inserted_count": 1}
        repo = SimpleNamespace(
            has_trade_uid=lambda account_id, trade_uid: False,
            has_trade_dedup_hash=lambda account_id, dedup_hash: False,
        )
        service = UsmartPdfImportService(importer=importer, repo=repo)
        result = service.commit(
            content=uncertain_fields_bytes(), account_id=7, include_uncertain=True
        )

        kwargs = importer.commit_trade_records.call_args.kwargs
        assert len(kwargs["records"]) == 1
        assert result["pending_confirmation_count"] == 1
        assert result["inserted_count"] == 1


# ---------------------------------------------------------------------------
# Default-OFF chain
# ---------------------------------------------------------------------------

class TestUsmartPdfDefaultOff:
    def test_config_defaults_to_false(self) -> None:
        from src.config import Config

        # Isolate from any USMART_PDF_IMPORT_ENABLED / ENV_FILE left behind
        # by other tests (Config caches its instance; review B2-2536 m1).
        with patch.dict(os.environ):
            os.environ.pop("USMART_PDF_IMPORT_ENABLED", None)
            os.environ.pop("ENV_FILE", None)
            Config.reset_instance()
            cfg = Config.get_instance()
            assert cfg.usmart_pdf_import_enabled is False
        Config.reset_instance()

    def test_registry_declares_default_false(self) -> None:
        from src.core.config_registry import get_field_definition

        field = get_field_definition("USMART_PDF_IMPORT_ENABLED")
        assert field is not None
        assert field["default_value"] == "false"

    def test_env_example_declares_disabled(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        text = (repo_root / ".env.example").read_text(encoding="utf-8")
        assert "USMART_PDF_IMPORT_ENABLED=false" in text


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

def _reset_auth_globals() -> None:
    auth._auth_enabled = None
    auth._session_secret = None
    auth._password_hash_salt = None
    auth._password_hash_stored = None
    auth._rate_limit = {}


class UsmartPdfApiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.db_path = self.data_dir / "usmart_pdf_test.db"
        self.env_path = self.data_dir / ".env"
        self._write_env(usmart_enabled=False)
        os.environ["ENV_FILE"] = str(self.env_path)
        os.environ["DATABASE_PATH"] = str(self.db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        app = create_app(static_dir=self.data_dir / "empty-static")
        self.client = TestClient(app)

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        os.environ.pop("USMART_PDF_IMPORT_ENABLED", None)
        self.temp_dir.cleanup()

    def _write_env(self, *, usmart_enabled: bool) -> None:
        lines = [
            "STOCK_LIST=600519",
            "GEMINI_API_KEY=test",
            "ADMIN_AUTH_ENABLED=false",
            f"DATABASE_PATH={self.db_path}",
        ]
        if usmart_enabled:
            lines.append("USMART_PDF_IMPORT_ENABLED=true")
        self.env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # .env loading does not unset values already present in os.environ,
        # so mirror the flag explicitly to keep tests order-independent.
        if usmart_enabled:
            os.environ["USMART_PDF_IMPORT_ENABLED"] = "true"
        else:
            os.environ.pop("USMART_PDF_IMPORT_ENABLED", None)

    def _enable_usmart(self) -> None:
        self._write_env(usmart_enabled=True)
        Config.reset_instance()
        DatabaseManager.reset_instance()

    def _create_account(self) -> int:
        resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "uSMART", "broker": "usmart", "market": "hk", "base_currency": "HKD"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    def test_endpoints_disabled_by_default(self) -> None:
        account_id = self._create_account()
        for path in (
            "/api/v1/portfolio/imports/usmart-pdf/preview",
            "/api/v1/portfolio/imports/usmart-pdf/commit",
        ):
            resp = self.client.post(
                path,
                data={"account_id": str(account_id)},
                files={"file": ("s.pdf", daily_statement_bytes(), "application/pdf")},
            )
            self.assertEqual(resp.status_code, 403, resp.text)
            self.assertEqual(resp.json()["error"], "feature_disabled")

    def test_preview_dry_run_writes_nothing(self) -> None:
        self._enable_usmart()
        account_id = self._create_account()

        resp = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/preview",
            data={"account_id": str(account_id)},
            files={"file": ("daily.pdf", daily_statement_bytes(), "application/pdf")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["broker"], "usmart")
        self.assertEqual(payload["statement_kind"], "daily")
        self.assertEqual(payload["record_count"], 2)
        self.assertEqual(payload["pending_confirmation_count"], 0)
        self.assertEqual(payload["records"][0]["trade_uid"], "D2601020001")
        self.assertEqual(payload["records"][0]["source_page"], 1)
        self.assertFalse(payload["records"][0]["duplicate"])

        trades = PortfolioService().list_trade_events(account_id=account_id, page_size=50)
        self.assertEqual(trades["total"], 0)

    def test_preview_rejects_invalid_pdf(self) -> None:
        self._enable_usmart()
        account_id = self._create_account()
        resp = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/preview",
            data={"account_id": str(account_id)},
            files={"file": ("bad.pdf", b"garbage", "application/pdf")},
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_pdf")

    def test_commit_writes_ledger_and_second_commit_dedups(self) -> None:
        self._enable_usmart()
        account_id = self._create_account()

        first = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id), "include_uncertain": "false"},
            files={"file": ("daily.pdf", daily_statement_bytes(), "application/pdf")},
        )
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(body["inserted_count"], 2)
        self.assertEqual(body["pending_confirmation_count"], 0)

        second = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("daily.pdf", daily_statement_bytes(), "application/pdf")},
        )
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["inserted_count"], 0)
        self.assertEqual(second.json()["duplicate_count"], 2)

    def test_commit_marks_overlap_with_monthly_statement(self) -> None:
        """Daily committed first; monthly overlap preview marks the duplicate."""
        self._enable_usmart()
        account_id = self._create_account()
        self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("daily.pdf", daily_statement_bytes(), "application/pdf")},
        )
        preview = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/preview",
            data={"account_id": str(account_id)},
            files={"file": ("monthly.pdf", monthly_statement_overlapping_bytes(), "application/pdf")},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        payload = preview.json()
        self.assertEqual(payload["duplicate_count"], 1)
        overlap = _find_record(payload["records"], "D2601020001")
        self.assertTrue(overlap["duplicate"])

        # Commit skips the duplicate and only inserts the fresh trade.
        commit = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("monthly.pdf", monthly_statement_overlapping_bytes(), "application/pdf")},
        )
        self.assertEqual(commit.status_code, 200, commit.text)
        self.assertEqual(commit.json()["inserted_count"], 1)
        self.assertEqual(commit.json()["duplicate_count"], 1)

    def test_commit_excludes_pending_confirmation_by_default(self) -> None:
        self._enable_usmart()
        account_id = self._create_account()
        resp = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("u.pdf", uncertain_fields_bytes(), "application/pdf")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["inserted_count"], 0)
        self.assertEqual(body["pending_confirmation_count"], 1)

        retry = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id), "include_uncertain": "true"},
            files={"file": ("u.pdf", uncertain_fields_bytes(), "application/pdf")},
        )
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["inserted_count"], 1)

    def test_commit_no_deal_no_cross_statement_dedup(self) -> None:
        """Statements without a Deal No column must dedup across statements
        even when the overlapping trade sits at a different row position
        (review B2-2536 M1 escape: ordinal-laced hashes double-counted it).
        """
        self._enable_usmart()
        account_id = self._create_account()

        first = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("daily.pdf", no_uid_daily_bytes(), "application/pdf")},
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["inserted_count"], 2)

        monthly = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("monthly.pdf", no_uid_monthly_bytes(), "application/pdf")},
        )
        self.assertEqual(monthly.status_code, 200, monthly.text)
        self.assertEqual(monthly.json()["inserted_count"], 1)
        self.assertEqual(monthly.json()["duplicate_count"], 1)

        trades = PortfolioService().list_trade_events(account_id=account_id, page_size=50)
        self.assertEqual(trades["total"], 3)

    def test_preview_flags_sells_without_prior_buys(self) -> None:
        """Sell-only statements warn in preview and fail oversell at commit
        without any bypass (review B2-2536 M4)."""
        self._enable_usmart()
        account_id = self._create_account()

        preview = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/preview",
            data={"account_id": str(account_id)},
            files={"file": ("sell.pdf", sell_only_bytes(), "application/pdf")},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["sells_without_prior_buys"], 1)

        commit = self.client.post(
            "/api/v1/portfolio/imports/usmart-pdf/commit",
            data={"account_id": str(account_id)},
            files={"file": ("sell.pdf", sell_only_bytes(), "application/pdf")},
        )
        self.assertEqual(commit.status_code, 200, commit.text)
        self.assertEqual(commit.json()["inserted_count"], 0)
        self.assertEqual(commit.json()["failed_count"], 1)

        trades = PortfolioService().list_trade_events(account_id=account_id, page_size=50)
        self.assertEqual(trades["total"], 0)
