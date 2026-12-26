# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 分析历史存储单元测试
===================================

职责：
1. 验证分析历史保存逻辑
2. 验证上下文快照保存开关
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import event


try:
    from fastapi.testclient import TestClient
    from api.app import create_app
    from api.v1.endpoints.history import delete_history_by_code, get_history_detail, get_history_list, get_stock_bar
except ModuleNotFoundError:
    TestClient = None
    create_app = None
    delete_history_by_code = None
    get_history_detail = None
    get_history_list = None
    get_stock_bar = None

from src.config import Config
from src.storage import (
    DatabaseManager,
    AnalysisHistory,
    BacktestResult,
    DecisionSignalFeedbackRecord,
    DecisionSignalOutcomeRecord,
    DecisionSignalRecord,
)
from src.analyzer import AnalysisResult
from src.daily_market_context_guardrail import apply_daily_market_context_guardrail
from src.services.history_service import HistoryService
import src.auth as auth


def test_history_lookup_matches_both_class_share_spellings():
    for code in ("BRK-B", "BRK.B"):
        db = MagicMock()
        db.get_analysis_history_paginated.return_value = ([], 0)
        HistoryService(db).get_history_list(stock_code=code)
        assert set(db.get_analysis_history_paginated.call_args.kwargs["code"]) == {"BRK-B", "BRK.B"}


class TestHistoryCsiCandidateConvergence(unittest.TestCase):
    """PR #2267 review remediation: registered CSI explicit identities must
    converge in history filter candidates so a record saved under any
    equivalent form is reachable from every equivalent query input."""

    def test_registered_csi_forms_include_canonical_uppercase_and_aliases(self):
        """A registered CSI identity is a *persisted-read* filter path: the
        candidate set must include the parser canonical (``csi930955``), the
        old resolver's uppercase canonical (``CSI930955`` — how pre-fix records
        were saved) and the IndexEntry's explicit aliases (``930955.CSI``) so a
        record stored under any of them is hit by any equivalent input."""
        for code in ("csi930955", "930955.CSI", "CSI930955", "  csi930955  "):
            candidates = HistoryService._history_code_filter_candidates(code)
            self.assertEqual(
                set(candidates),
                {"csi930955", "CSI930955", "930955.CSI"},
            )
            self.assertEqual(len(candidates), len(set(candidates)))

    def test_bare_csi_base_remains_stock_candidates(self):
        candidates = HistoryService._history_code_filter_candidates("930955")
        self.assertIn("930955", candidates)
        self.assertNotIn("csi930955", candidates)

    def test_unregistered_csi_form_is_not_converged(self):
        candidates = HistoryService._history_code_filter_candidates("csi930956")
        self.assertNotIn("csi930956", candidates)

    def test_market_aware_offshore_lookup_keeps_same_market_bare_numeric_alias(self):
        db = MagicMock()
        db.get_analysis_history_paginated.return_value = ([], 0)

        HistoryService(db).get_history_list(
            stock_code="005930.KS",
            page=1,
            limit=5,
            include_ambiguous_numeric_aliases=False,
            market_hint="kr",
        )

        queried_codes = db.get_analysis_history_paginated.call_args.kwargs["code"]
        self.assertIn("005930.KS", queried_codes)
        self.assertIn("005930", queried_codes)

    def test_market_hint_blocks_indexed_cross_market_reexpansion(self):
        db = MagicMock()
        db.get_analysis_history_paginated.return_value = ([], 0)

        HistoryService(db).get_history_list(
            stock_code="000660",
            page=1,
            limit=5,
            market_hint="cn",
        )

        queried_codes = db.get_analysis_history_paginated.call_args.kwargs["code"]
        self.assertIn("SZ000660", queried_codes)
        self.assertIn("000660.SZ", queried_codes)
        self.assertNotIn("000660", queried_codes)
        self.assertNotIn("000660.KS", queried_codes)

    def test_market_hint_keeps_unambiguous_same_market_bare_numeric_alias(self):
        db = MagicMock()
        db.get_analysis_history_paginated.return_value = ([], 0)

        HistoryService(db).get_history_list(
            stock_code="600519",
            page=1,
            limit=5,
            market_hint="cn",
        )

        queried_codes = db.get_analysis_history_paginated.call_args.kwargs["code"]
        self.assertIn("600519", queried_codes)

    def test_empty_market_qualified_candidate_set_fails_closed(self):
        db = MagicMock()

        result = HistoryService(db).get_history_list(
            stock_code="AAPL",
            page=1,
            limit=5,
            market_hint="cn",
        )

        self.assertEqual(result, {"total": 0, "items": []})
        db.get_analysis_history_paginated.assert_not_called()


class TestHistoryIndexCanonicalCandidates(unittest.TestCase):
    """PR #2312 review remediation: registered SH/SZ indices (not just CSI)
    must use parser-aware persisted-read candidates — lowercase canonical +
    uppercase legacy canonical + explicit aliases — and must never include the
    bare same-code stock, so an index record is never reachable through a
    stock query and vice versa."""

    def test_registered_sh_index_forms_include_canonical_uppercase_and_aliases(self):
        """``sh000016`` must map to canonical + uppercase legacy + dotted/``.SS``
        index aliases, and must NOT include the bare ``000016`` stock."""
        expected = {
            "sh000016",
            "SH000016",
            "000016.SH",
            "000016.sh",
            "SH.000016",
            "sh.000016",
            "SH000016.SH",
            "SH000016.sh",
            "sh000016.SH",
            "sh000016.sh",
            "SS.000016",
            "ss.000016",
            "000016.SS",
            "000016.ss",
            "SS000016.SS",
            "SS000016.ss",
            "ss000016.SS",
            "ss000016.ss",
        }
        for code in (
            "sh000016",
            "SH000016",
            "000016.SH",
            "SH.000016",
            "sh.000016",
            "SH000016.SH",
            "SS.000016",
            "000016.SS",
            "SS000016.SS",
            "  sh000016  ",
        ):
            candidates = HistoryService._history_code_filter_candidates(code)
            self.assertEqual(set(candidates), expected)
            self.assertEqual(len(candidates), len(set(candidates)))
            self.assertNotIn("000016", candidates)

    def test_registered_sz_index_forms_include_canonical_uppercase_and_aliases(self):
        expected = {
            "sz399001",
            "SZ399001",
            "399001.SZ",
            "399001.sz",
            "SZ.399001",
            "sz.399001",
            "SZ399001.SZ",
            "SZ399001.sz",
            "sz399001.SZ",
            "sz399001.sz",
        }
        for code in ("sz399001", "SZ399001", "399001.SZ", "SZ.399001", "sz.399001", "SZ399001.SZ", "sz399001.SZ"):
            candidates = HistoryService._history_code_filter_candidates(code)
            self.assertEqual(set(candidates), expected)
            self.assertEqual(len(candidates), len(set(candidates)))
            self.assertNotIn("399001", candidates)

    def test_multi_alias_sh300_index_candidates_include_uppercase_alias_forms(self):
        """sqlite `IN` 大小写敏感：`sz399300` 的旧 uppercase 与带点前缀持久化形态
        必须进入候选集，否则旧记录查不到。"""
        expected = {
            "sh000300",
            "SH000300",
            "sz399300",
            "SZ399300",
            "000300.SH",
            "000300.sh",
            "000300.CSI",
            "SH.000300",
            "sh.000300",
            "SH000300.SH",
            "SH000300.sh",
            "sh000300.SH",
            "sh000300.sh",
            "SS.000300",
            "ss.000300",
            "000300.SS",
            "000300.ss",
            "SS000300.SS",
            "SS000300.ss",
            "ss000300.SS",
            "ss000300.ss",
            "SZ.399300",
            "sz.399300",
            "399300.SZ",
            "399300.sz",
            "SZ399300.SZ",
            "SZ399300.sz",
            "sz399300.SZ",
            "sz399300.sz",
        }
        for code in (
            "sh000300",
            "sz399300",
            "SZ399300",
            "SZ.399300",
            "399300.SZ",
            "SZ399300.SZ",
            "000300.SH",
            "SH.000300",
            "SH000300.SH",
            "SS.000300",
            "000300.CSI",
        ):
            candidates = HistoryService._history_code_filter_candidates(code)
            self.assertEqual(set(candidates), expected)
            self.assertEqual(len(candidates), len(set(candidates)))
            self.assertNotIn("000300", candidates)
            self.assertNotIn("399300", candidates)

    def test_registered_csi_forms_keep_existing_converged_candidates(self):
        """The unified parser-aware branch must preserve the PR #2267 CSI
        candidate contract exactly."""
        for code in ("csi930955", "930955.CSI", "CSI930955", "  csi930955  "):
            candidates = HistoryService._history_code_filter_candidates(code)
            self.assertEqual(
                set(candidates),
                {"csi930955", "CSI930955", "930955.CSI"},
            )
            self.assertEqual(len(candidates), len(set(candidates)))
            self.assertNotIn("930955", candidates)

    def test_multi_alias_sh300_index_converges_all_explicit_forms(self):
        """``sh000300`` owns ``sz399300`` / ``000300.SH`` / ``000300.CSI``
        aliases; every explicit form must converge to the same candidate set,
        including uppercase and dotted-prefix forms (case-sensitive SQL)."""
        expected = set(HistoryService._history_code_filter_candidates("sh000300"))
        for code in ("sh000300", "sz399300", "SZ399300", "SZ.399300", "399300.SZ", "000300.SH", "SH.000300", "000300.CSI"):
            candidates = HistoryService._history_code_filter_candidates(code)
            self.assertEqual(set(candidates), expected)
            self.assertNotIn("000300", candidates)
            self.assertNotIn("399300", candidates)

    def test_bare_stock_does_not_include_index_identity(self):
        """Filtering the bare stock ``000016`` must not reach the ``sh000016``
        index or its ``000016.SH`` alias."""
        candidates = HistoryService._history_code_filter_candidates("000016")
        self.assertIn("000016", candidates)
        self.assertNotIn("sh000016", candidates)
        self.assertNotIn("000016.SH", candidates)

    def test_unregistered_prefixed_index_form_stays_stock(self):
        """An unregistered ``sh``-prefixed token parses as a stock and must
        keep the stock candidate path (including bare ``900999`` and safe
        lowercase stock prefix/suffix forms) without inventing ``.CSI``
        registry aliases."""
        candidates = HistoryService._history_code_filter_candidates("sh900999")
        self.assertEqual(
            set(candidates),
            {
                "SH900999",
                "sh900999",
                "SH.900999",
                "sh.900999",
                "900999",
                "900999.SH",
                "900999.sh",
                "900999.SS",
                "900999.ss",
                "SS900999",
                "ss900999",
                "SS.900999",
                "ss.900999",
            },
        )
        self.assertNotIn("900999.CSI", candidates)

    def test_dotted_legacy_shanghai_prefix_matches_canonical_code(self):
        """``SS.600519`` and ``SH.600519`` must converge with ``600519`` in
        history filter candidates so both drawer entry points see the same rows."""
        canonical_candidates = set(HistoryService._history_code_filter_candidates("600519"))
        self.assertIn("SS.600519", canonical_candidates)
        self.assertIn("SH.600519", canonical_candidates)
        self.assertEqual(
            set(HistoryService._history_code_filter_candidates("SS.600519")),
            canonical_candidates,
        )
        self.assertEqual(
            set(HistoryService._history_code_filter_candidates("SH.600519")),
            canonical_candidates,
        )

    def test_dotted_stock_alias_skips_index_codes_and_preserves_hk_symmetry(self):
        """Stock candidate expansion must not emit aliases that resolve to an
        index (e.g. ``SZ.399001``, ``399001.SZ``, ``SZ399001``), while canonical
        ``HK00700`` / ``HK00001`` include 4-digit and unpadded ``.HK`` / ``HK``
        aliases symmetrically across 1..5 digit HK codes."""
        sz399001_stock_candidates = set(HistoryService._history_code_filter_candidates("399001"))
        self.assertEqual(sz399001_stock_candidates, {"399001"})

        sh000001_stock_candidates = set(HistoryService._history_code_filter_candidates("000001"))
        self.assertNotIn("SH.000001", sh000001_stock_candidates)

        expected_hk700 = {
            "HK00700",
            "hk00700",
            "00700.HK",
            "00700.hk",
            "HK.00700",
            "hk.00700",
            "00700",
            "HK0700",
            "hk0700",
            "0700.HK",
            "0700.hk",
            "HK.0700",
            "hk.0700",
            "HK700",
            "hk700",
            "700.HK",
            "700.hk",
            "HK.700",
            "hk.700",
        }
        for hk_code in (
            "HK00700",
            "00700",
            "00700.HK",
            "0700.HK",
            "700.HK",
            "HK0700",
            "HK700",
            "HK.00700",
            "HK.0700",
            "HK.700",
            "hk00700",
            "0700.hk",
            "hk.0700",
        ):
            self.assertEqual(
                set(HistoryService._history_code_filter_candidates(hk_code)),
                expected_hk700,
                msg=f"HK candidate mismatch for {hk_code}",
            )

        expected_hk1 = {
            "HK00001",
            "hk00001",
            "00001.HK",
            "00001.hk",
            "HK.00001",
            "hk.00001",
            "00001",
            "HK0001",
            "hk0001",
            "0001.HK",
            "0001.hk",
            "HK.0001",
            "hk.0001",
            "HK001",
            "hk001",
            "001.HK",
            "001.hk",
            "HK.001",
            "hk.001",
            "HK01",
            "hk01",
            "01.HK",
            "01.hk",
            "HK.01",
            "hk.01",
            "HK1",
            "hk1",
            "1.HK",
            "1.hk",
            "HK.1",
            "hk.1",
        }
        for hk_code in (
            "HK00001",
            "00001",
            "00001.HK",
            "0001.HK",
            "001.HK",
            "01.HK",
            "1.HK",
            "HK0001",
            "HK1",
            "HK.00001",
            "HK.0001",
            "HK.1",
        ):
            self.assertEqual(
                set(HistoryService._history_code_filter_candidates(hk_code)),
                expected_hk1,
                msg=f"HK 1-digit candidate mismatch for {hk_code}",
            )
        self.assertNotIn("2330", HistoryService._history_code_filter_candidates("HK02330"))
        self.assertEqual(HistoryService._history_code_filter_candidates("2330"), ["2330"])

        # A 5-digit token that does not parse as HK must stay symmetrically isolated from HK-prefixed aliases.
        self.assertEqual(HistoryService._history_code_filter_candidates("99999"), ["99999"])
        self.assertEqual(
            set(HistoryService._history_code_filter_candidates("HK99999")),
            {"HK99999", "hk99999", "99999.HK", "99999.hk", "HK.99999", "hk.99999"},
        )
        self.assertEqual(HistoryService._history_code_filter_candidates("80700"), ["80700"])
        self.assertEqual(
            set(HistoryService._history_code_filter_candidates("HK80700")),
            {"HK80700", "hk80700", "80700.HK", "80700.hk", "HK.80700", "hk.80700"},
        )
        self.assertEqual(
            HistoryService._history_code_filter_candidates("80700", market_hint="hk"),
            [],
        )
        self.assertNotIn(
            "80700",
            HistoryService._history_code_filter_candidates("HK80700", market_hint="hk"),
        )

        # market_hint="cn" must also preserve stock/index isolation on 399001 and 000001.
        self.assertEqual(
            HistoryService._history_code_filter_candidates("399001", market_hint="cn"),
            ["399001"],
        )
        self.assertNotIn(
            "399001",
            HistoryService._history_code_filter_candidates("sz399001", market_hint="cn"),
        )
        self.assertNotIn(
            "000001",
            HistoryService._history_code_filter_candidates("SH000001", market_hint="cn"),
        )

        # market_hint="us" on US indices must converge without .US suffix expansion.
        for us_idx in ("DJI", "DJIA", "^DJI"):
            self.assertEqual(
                set(HistoryService._history_code_filter_candidates(us_idx, market_hint="us")),
                {"DJI", "DJIA", "^DJI"},
            )

        # US bare ticker and .US suffix symmetry without affecting MARKET or ASX.
        for us_code in ("AAPL", "aapl", "AAPL.US", "aapl.us", "usAAPL"):
            self.assertEqual(
                set(HistoryService._history_code_filter_candidates(us_code)),
                {"AAPL", "aapl", "AAPL.US", "aapl.us", "AAPL.us", "usAAPL"},
            )
        self.assertEqual(HistoryService._history_code_filter_candidates("MARKET"), ["MARKET"])
        self.assertEqual(
            set(HistoryService._history_code_filter_candidates("BHP.AX")),
            {"BHP.AX", "BHP.ax", "bhp.ax"},
        )

    def test_in_memory_sqlite_five_digit_bare_non_hk_delete_and_list_isolation(self):
        """Bare non-HK 5-digit codes (``80700``, ``99999``) must never match or
        delete ``HK80700`` / ``HK99999`` in either direction."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            for code, score, qid in (
                ("80700", 41, "q-bare-80700"),
                ("HK80700", 72, "q-hk-80700"),
                ("99999", 35, "q-bare-99999"),
                ("HK99999", 68, "q-hk-99999"),
            ):
                db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name=f"Name-{code}",
                        sentiment_score=score,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )

            service = HistoryService(db)
            self.assertEqual(
                [item["query_id"] for item in service.get_history_list(stock_code="80700")["items"]],
                ["q-bare-80700"],
            )
            self.assertEqual(
                [item["query_id"] for item in service.get_history_list(stock_code="HK80700")["items"]],
                ["q-hk-80700"],
            )
            if delete_history_by_code is not None:
                self.assertEqual(delete_history_by_code("80700", db_manager=db).deleted, 1)
                self.assertEqual(service.get_history_list(stock_code="HK80700")["total"], 1)
                self.assertEqual(delete_history_by_code("HK99999", db_manager=db).deleted, 1)
                self.assertEqual(service.get_history_list(stock_code="99999")["total"], 1)
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_kr_and_sz_bidirectional_delete_and_list_isolation(self):
        """Explicit SZ A-share codes (``000660.SZ`` / ``SZ.000660``, ``005930.SZ`` /
        ``SZ.005930``) and KR equities (``000660.KS`` / ``000660``, ``005930`` /
        ``005930.KS``) must never cross-match or cross-delete in either direction."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            for code, score, qid in (
                ("000660.SZ", 61, "q-sz-000660-1"),
                ("SZ.000660", 62, "q-sz-000660-2"),
                ("000660.KS", 81, "q-kr-000660-1"),
                ("000660", 82, "q-kr-000660-2"),
                ("005930.SZ", 51, "q-sz-005930-1"),
                ("SZ.005930", 52, "q-sz-005930-2"),
                ("005930.KS", 91, "q-kr-005930-1"),
                ("005930", 92, "q-kr-005930-2"),
            ):
                db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name=f"Name-{code}",
                        sentiment_score=score,
                        trend_prediction="Bullish",
                        operation_advice="Buy",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )

            service = HistoryService(db)
            self.assertEqual(
                {item["query_id"] for item in service.get_history_list(stock_code="000660.SZ")["items"]},
                {"q-sz-000660-1", "q-sz-000660-2"},
            )
            self.assertEqual(
                {item["query_id"] for item in service.get_history_list(stock_code="000660.KS")["items"]},
                {"q-kr-000660-1", "q-kr-000660-2"},
            )
            self.assertEqual(
                {item["query_id"] for item in service.get_history_list(stock_code="005930")["items"]},
                {"q-kr-005930-1", "q-kr-005930-2"},
            )
            self.assertEqual(
                {item["query_id"] for item in service.get_history_list(stock_code="005930.SZ")["items"]},
                {"q-sz-005930-1", "q-sz-005930-2"},
            )

            if delete_history_by_code is not None:
                # Deleting 000660.SZ must NOT touch 000660.KS or bare 000660.
                self.assertEqual(delete_history_by_code("000660.SZ", db_manager=db).deleted, 2)
                self.assertEqual(service.get_history_list(stock_code="000660.KS")["total"], 2)
                # Deleting bare 005930 (Samsung) must NOT touch 005930.SZ or SZ.005930.
                self.assertEqual(delete_history_by_code("005930", db_manager=db).deleted, 2)
                self.assertEqual(service.get_history_list(stock_code="005930.SZ")["total"], 2)
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_degraded_index_registry_preserves_delete_isolation(self):
        """When the index registry is unavailable, bare-code and prefixed-code
        deletes/queries must degrade to exact matches rather than deleting across
        stock/index boundaries (``399001`` vs ``SZ.399001``; ``SH000001`` vs ``000001``)."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            for code, score, qid in (
                ("399001", 45, "q-bare-399001"),
                ("sz399001", 60, "q-idx-sz399001"),
                ("SZ399001", 61, "q-idx-SZ399001"),
                ("399001.SZ", 62, "q-idx-399001-sz"),
                ("SZ.399001", 63, "q-idx-SZ-dot-399001"),
                ("000001", 75, "q-pingan-000001"),
                ("SH000001", 55, "q-sse-SH000001"),
            ):
                db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name=f"Name-{code}",
                        sentiment_score=score,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )

            service = HistoryService(db)
            with patch("src.data.stock_index_loader._load_active_index_rows", return_value=[]):
                # Degraded CN hint must still block KR-resolved bare 000660 / 005930.
                self.assertEqual(
                    HistoryService._history_code_filter_candidates("000660", market_hint="cn"),
                    [],
                )
                self.assertEqual(
                    HistoryService._history_code_filter_candidates("005930", market_hint="cn"),
                    [],
                )
                if get_stock_bar is not None:
                    bar = get_stock_bar(start_date=None, end_date=None, limit=20, db_manager=db)
                    bar_codes = {item.stock_code for item in bar.items}
                    self.assertIn("000001", bar_codes)
                    self.assertIn("SH000001", bar_codes)

                if delete_history_by_code is not None:
                    self.assertEqual(delete_history_by_code("399001", db_manager=db).deleted, 1)
                    self.assertEqual(delete_history_by_code("SH000001", db_manager=db).deleted, 1)

            # Once the registry recovers, all 4 sz399001 index records and Ping An 000001 remain intact.
            self.assertEqual(service.get_history_list(stock_code="sz399001")["total"], 4)
            self.assertEqual(service.get_history_list(stock_code="000001")["total"], 1)
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_lowercase_persisted_aliases_match_list_bar_and_delete(self):
        """Lowercase persisted aliases (``hk.01810``, ``0700.hk``, ``aapl.us``)
        must match case-insensitively across list, stock-bar counts, and delete."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            for idx, (code, score, ts, qid) in enumerate(
                (
                    ("HK01810", 40, datetime(2026, 5, 15, 8, 0, 0), "q-lc-hk-1"),
                    ("hk.01810", 62, datetime(2026, 5, 16, 8, 0, 0), "q-lc-hk-2"),
                    ("HK01810", 70, datetime(2026, 5, 17, 8, 0, 0), "q-lc-hk-3"),
                    ("AAPL", 40, datetime(2026, 5, 15, 9, 0, 0), "q-lc-us-1"),
                    ("aapl.us", 62, datetime(2026, 5, 16, 9, 0, 0), "q-lc-us-2"),
                    ("AAPL", 70, datetime(2026, 5, 17, 9, 0, 0), "q-lc-us-3"),
                )
            ):
                record_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name=f"Name-{idx}",
                        sentiment_score=score,
                        trend_prediction="Bullish",
                        operation_advice="Buy",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, record_id)
                    row.created_at = ts
                    session.commit()

            service = HistoryService(db)
            for entry_code in ("HK01810", "hk.01810", "01810.hk"):
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])
            for entry_code in ("AAPL", "aapl.us", "AAPL.US"):
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])

            if get_stock_bar is not None:
                bar = get_stock_bar(start_date=None, end_date=None, limit=10, db_manager=db)
                self.assertEqual(len(bar.items), 2)
                self.assertEqual(sorted(item.analysis_count for item in bar.items), [3, 3])

            if delete_history_by_code is not None:
                self.assertEqual(delete_history_by_code("HK01810", db_manager=db).deleted, 3)
                self.assertEqual(delete_history_by_code("AAPL", db_manager=db).deleted, 3)
                self.assertEqual(service.get_history_list(page=1, limit=20)["total"], 0)
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_us_index_aliases_and_same_timestamp_tie_breaker(self):
        """US index aliases (``DJI`` / ``DJIA`` / ``^DJI``) must converge without
        ``.US`` expansion, and >20 same-timestamp rows must deterministically
        return the highest IDs first on page 1."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            for code, score, ts, qid in (
                ("DJI", 40, datetime(2026, 5, 15, 8, 0, 0), "q-dji-1"),
                ("DJIA", 62, datetime(2026, 5, 16, 8, 0, 0), "q-dji-2"),
                ("^DJI", 70, datetime(2026, 5, 17, 8, 0, 0), "q-dji-3"),
            ):
                record_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name="Dow Jones",
                        sentiment_score=score,
                        trend_prediction="Bullish",
                        operation_advice="Buy",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, record_id)
                    row.created_at = ts
                    session.commit()

            service = HistoryService(db)
            for entry_code in ("DJI", "DJIA", "^DJI"):
                self.assertNotIn("DJI.US", HistoryService._history_code_filter_candidates(entry_code))
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])

            if get_stock_bar is not None:
                bar = get_stock_bar(start_date=None, end_date=None, limit=10, db_manager=db)
                self.assertEqual(len(bar.items), 1)
                self.assertEqual(bar.items[0].analysis_count, 3)

            same_ts = datetime(2026, 5, 20, 8, 0, 0)
            inserted_ids = []
            for idx in range(25):
                rec_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code="600519",
                        name="贵州茅台",
                        sentiment_score=40 + idx,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="tie-break",
                    ),
                    query_id=f"q-tie-{idx}",
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, rec_id)
                    row.created_at = same_ts
                    session.commit()
                inserted_ids.append(rec_id)

            page1 = service.get_history_list(stock_code="600519", page=1, limit=20)
            self.assertEqual(page1["total"], 25)
            self.assertEqual(
                [item["id"] for item in page1["items"]],
                list(reversed(inserted_ids[-20:])),
            )
            self.assertEqual([item["sentiment_score"] for item in page1["items"][:2]], [64, 63])
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_unregistered_offshore_suffix_and_us_case_prefix_delete_isolation(self):
        """Unregistered offshore suffixed codes (``00700.T``, ``000660.KQ``,
        ``399001.KS``) and ``HK02330`` must never cross-delete bare HK/KR/CN/TW
        records (``2330`` / ``2330.TW``); case-sensitive ``usO`` (``O``) vs
        ``USO``/``uso`` and ``usFD`` (``FD``) vs ``USFD`` must remain strictly
        isolated while using the SQLite ``ix_analysis_code_time`` index; and
        persisted lowercase ``aapl`` and ``sh600519`` remain queryable."""
        from sqlalchemy import text

        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            for code, score, ts, qid in (
                ("00700", 51, datetime(2026, 5, 10, 8, 0, 0), "q-hk-bare-00700"),
                ("00700.T", 52, datetime(2026, 5, 10, 9, 0, 0), "q-jp-00700-t"),
                ("000660", 61, datetime(2026, 5, 11, 8, 0, 0), "q-kr-bare-000660"),
                ("000660.KQ", 62, datetime(2026, 5, 11, 9, 0, 0), "q-kr-000660-kq"),
                ("399001", 71, datetime(2026, 5, 12, 8, 0, 0), "q-cn-bare-399001"),
                ("399001.KS", 72, datetime(2026, 5, 12, 9, 0, 0), "q-kr-399001-ks"),
                ("usO", 81, datetime(2026, 5, 13, 8, 0, 0), "q-us-realty-income"),
                ("USO", 82, datetime(2026, 5, 13, 9, 0, 0), "q-us-oil-fund"),
                ("uso", 85, datetime(2026, 5, 13, 10, 0, 0), "q-us-oil-fund-lower"),
                ("usFD", 83, datetime(2026, 5, 14, 8, 0, 0), "q-us-fd"),
                ("USFD", 84, datetime(2026, 5, 14, 9, 0, 0), "q-us-foods"),
                ("HK02330", 41, datetime(2026, 5, 15, 8, 0, 0), "q-hk-02330"),
                ("2330", 42, datetime(2026, 5, 15, 9, 0, 0), "q-tw-bare-2330"),
                ("2330.TW", 43, datetime(2026, 5, 15, 10, 0, 0), "q-tw-2330-tw"),
                ("aapl", 66, datetime(2026, 5, 16, 8, 0, 0), "q-us-lower-aapl"),
                ("sh600519", 77, datetime(2026, 5, 17, 8, 0, 0), "q-cn-lower-sh600519"),
            ):
                rec_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name=f"Name-{code}",
                        sentiment_score=score,
                        trend_prediction="Bullish",
                        operation_advice="Buy",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, rec_id)
                    row.created_at = ts
                    session.commit()

            # Verify empty-list fast-return guards and indexed SEARCH query plan.
            self.assertEqual(db.get_analysis_history(code=[]), [])
            self.assertEqual(db.get_analysis_history_paginated(code=[]), ([], 0))
            with db.get_session() as session:
                plan = session.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT id FROM analysis_history "
                        "WHERE code IN ('USO', 'uso', 'USO.US', 'uso.us') "
                        "ORDER BY created_at DESC, id DESC LIMIT 20"
                    )
                ).fetchall()
                self.assertTrue(
                    any("SEARCH" in str(r) and "ix_analysis_code_time" in str(r) for r in plan),
                    msg=f"Expected indexed SEARCH on ix_analysis_code_time, got {plan}",
                )

            service = HistoryService(db)
            for aapl_entry in ("aapl", "AAPL", "AAPL.US", "aapl.us"):
                self.assertEqual(
                    [item["query_id"] for item in service.get_history_list(stock_code=aapl_entry)["items"]],
                    ["q-us-lower-aapl"],
                )
            for mt_entry in ("sh600519", "600519", "SH600519", "600519.SH"):
                self.assertEqual(
                    [item["query_id"] for item in service.get_history_list(stock_code=mt_entry)["items"]],
                    ["q-cn-lower-sh600519"],
                )

            if delete_history_by_code is not None:
                self.assertEqual(delete_history_by_code("HK02330", db_manager=db).deleted, 1)
                self.assertEqual(service.get_history_list(stock_code="2330")["total"], 1)
                self.assertEqual(service.get_history_list(stock_code="2330.TW")["total"], 1)

                self.assertEqual(delete_history_by_code("00700.T", db_manager=db).deleted, 1)
                self.assertEqual(service.get_history_list(stock_code="00700")["total"], 1)

                self.assertEqual(delete_history_by_code("000660.KQ", db_manager=db).deleted, 1)
                self.assertEqual(service.get_history_list(stock_code="000660.KS")["total"], 1)

                self.assertEqual(delete_history_by_code("399001.KS", db_manager=db).deleted, 1)
                self.assertEqual(service.get_history_list(stock_code="399001")["total"], 1)

                self.assertEqual(delete_history_by_code("USO", db_manager=db).deleted, 2)
                self.assertEqual(
                    [item["query_id"] for item in service.get_history_list(stock_code="usO")["items"]],
                    ["q-us-realty-income"],
                )

                self.assertEqual(delete_history_by_code("usFD", db_manager=db).deleted, 1)
                self.assertEqual(
                    [item["query_id"] for item in service.get_history_list(stock_code="USFD")["items"]],
                    ["q-us-foods"],
                )
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_hk_dotted_prefix_neighbors_match_canonical(self):
        """Regression for OR-COM-08bf9e35: reports saved sequentially as
        ``HK01810`` (score 40), ``HK.01810`` (score 62), ``HK01810`` (score 70)
        must return ``[70, 62, 40]`` from both the May 17 (``HK01810``) and
        May 16 (``HK.01810``) report detail entry points, and group into a
        single stock-bar row with ``analysis_count == 3``."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            saved_ids = []
            for code, score, ts, qid in (
                ("HK01810", 40, datetime(2026, 5, 15, 8, 0, 0), "q-xm-may15"),
                ("HK.01810", 62, datetime(2026, 5, 16, 8, 0, 0), "q-xm-may16"),
                ("HK01810", 70, datetime(2026, 5, 17, 8, 0, 0), "q-xm-may17"),
            ):
                record_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name="小米集团",
                        sentiment_score=score,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, record_id)
                    row.created_at = ts
                    session.commit()
                saved_ids.append(record_id)

            service = HistoryService(db)
            for entry_code in ("HK01810", "HK.01810", "HK.1810", "01810.HK", "1810.HK", "01810"):
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])
                self.assertEqual(listing["total"], 3)

            if get_history_detail is not None:
                may17_detail = get_history_detail(str(saved_ids[2]), db_manager=db)
                may16_detail = get_history_detail(str(saved_ids[1]), db_manager=db)
                for detail in (may17_detail, may16_detail):
                    drawer_page1 = service.get_history_list(
                        stock_code=detail.meta.stock_code, page=1, limit=20
                    )
                    self.assertEqual(
                        [item["sentiment_score"] for item in drawer_page1["items"]],
                        [70, 62, 40],
                    )

            if get_stock_bar is not None:
                bar = get_stock_bar(start_date=None, end_date=None, limit=10, db_manager=db)
                self.assertEqual(len(bar.items), 1)
                self.assertEqual(bar.items[0].analysis_count, 3)
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_us_suffix_neighbors_match_bare_ticker(self):
        """Regression for OR-COM-3a2ce8fc: reports saved sequentially as
        ``AAPL`` (score 40), ``AAPL.US`` (score 62), ``AAPL`` (score 70)
        must return ``[70, 62, 40]`` from both the May 17 (``AAPL``) and
        May 16 (``AAPL.US``) report detail entry points, and group into a
        single stock-bar row with ``analysis_count == 3``."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            saved_ids = []
            for code, score, ts, qid in (
                ("AAPL", 40, datetime(2026, 5, 15, 8, 0, 0), "q-aapl-may15"),
                ("AAPL.US", 62, datetime(2026, 5, 16, 8, 0, 0), "q-aapl-may16"),
                ("AAPL", 70, datetime(2026, 5, 17, 8, 0, 0), "q-aapl-may17"),
            ):
                record_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name="Apple",
                        sentiment_score=score,
                        trend_prediction="Bullish",
                        operation_advice="Buy",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, record_id)
                    row.created_at = ts
                    session.commit()
                saved_ids.append(record_id)

            service = HistoryService(db)
            for entry_code in ("AAPL", "AAPL.US", "aapl", "aapl.us"):
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])
                self.assertEqual(listing["total"], 3)

            if get_history_detail is not None:
                may17_detail = get_history_detail(str(saved_ids[2]), db_manager=db)
                may16_detail = get_history_detail(str(saved_ids[1]), db_manager=db)
                for detail in (may17_detail, may16_detail):
                    drawer_page1 = service.get_history_list(
                        stock_code=detail.meta.stock_code, page=1, limit=20
                    )
                    self.assertEqual(
                        [item["sentiment_score"] for item in drawer_page1["items"]],
                        [70, 62, 40],
                    )

            if get_stock_bar is not None:
                bar = get_stock_bar(start_date=None, end_date=None, limit=10, db_manager=db)
                self.assertEqual(len(bar.items), 1)
                self.assertEqual(bar.items[0].analysis_count, 3)
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_hk_four_digit_suffix_history_neighbors_match_canonical(self):
        """Regression for OR-COM-fb9f957f: reports saved sequentially as
        ``HK00700`` (score 40), ``0700.HK`` (score 62), ``HK00700`` (score 70)
        must return ``[70, 62, 40]`` from both the May 17 (``HK00700``) and
        May 16 (``0700.HK``) entry points in real in-memory SQLite."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            saved_ids = []
            for code, score, ts, qid in (
                ("HK00700", 40, datetime(2026, 5, 15, 8, 0, 0), "q-hk-may15"),
                ("0700.HK", 62, datetime(2026, 5, 16, 8, 0, 0), "q-hk-may16"),
                ("HK00700", 70, datetime(2026, 5, 17, 8, 0, 0), "q-hk-may17"),
            ):
                record_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name="腾讯控股",
                        sentiment_score=score,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, record_id)
                    row.created_at = ts
                    session.commit()
                saved_ids.append(record_id)

            service = HistoryService(db)
            for entry_code in ("HK00700", "0700.HK", "00700.HK", "00700", "700.HK", "HK0700"):
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])
                self.assertEqual(listing["total"], 3)

            hinted_listing = service.get_history_list(
                stock_code="HK00700", page=1, limit=20, market_hint="hk"
            )
            self.assertEqual([item["sentiment_score"] for item in hinted_listing["items"]], [70, 62, 40])

            if get_history_detail is not None:
                may17_detail = get_history_detail(str(saved_ids[2]), db_manager=db)
                may16_detail = get_history_detail(str(saved_ids[1]), db_manager=db)
                for detail in (may17_detail, may16_detail):
                    drawer_page1 = service.get_history_list(
                        stock_code=detail.meta.stock_code, page=1, limit=20
                    )
                    self.assertEqual(
                        [item["sentiment_score"] for item in drawer_page1["items"]],
                        [70, 62, 40],
                    )
        finally:
            DatabaseManager.reset_instance()

    def test_in_memory_sqlite_dotted_index_neighbors_and_bare_399001_delete_isolation(self):
        """Regression for OR-COR-24e13a56: reports saved sequentially as
        ``sz399001`` (score 40), ``SZ.399001`` (score 62), ``sz399001`` (score 70)
        must return ``[70, 62, 40]`` from both the May 17 canonical and May 16
        dotted-prefix report detail entry points, while bare stock ``399001``
        remains strictly isolated on list, stock-bar count, and delete-by-code."""
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            saved_ids = {}
            for code, score, ts, qid in (
                ("sz399001", 40, datetime(2026, 5, 15, 8, 0, 0), "q-idx-may15"),
                ("SZ.399001", 62, datetime(2026, 5, 16, 8, 0, 0), "q-idx-may16"),
                ("399001", 99, datetime(2026, 5, 16, 12, 0, 0), "q-bare-stock"),
                ("sz399001", 70, datetime(2026, 5, 17, 8, 0, 0), "q-idx-may17"),
            ):
                record_id = db.save_analysis_history(
                    result=AnalysisResult(
                        code=code,
                        name=code,
                        sentiment_score=score,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="test",
                    ),
                    query_id=qid,
                    report_type="detailed",
                    news_content="",
                )
                with db.get_session() as session:
                    row = session.get(AnalysisHistory, record_id)
                    row.created_at = ts
                    session.commit()
                saved_ids[qid] = record_id

            service = HistoryService(db)
            for entry_code in ("sz399001", "SZ.399001", "sz.399001", "SZ399001", "399001.SZ"):
                listing = service.get_history_list(stock_code=entry_code, page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in listing["items"]], [70, 62, 40])
                self.assertTrue(all(item["stock_code"] == "sz399001" for item in listing["items"]))
                self.assertTrue(all(item["asset_type"] == "index" for item in listing["items"]))

            bare_listing = service.get_history_list(stock_code="399001", page=1, limit=20)
            self.assertEqual([item["sentiment_score"] for item in bare_listing["items"]], [99])

            if get_history_detail is not None:
                may17_detail = get_history_detail(str(saved_ids["q-idx-may17"]), db_manager=db)
                may16_detail = get_history_detail(str(saved_ids["q-idx-may16"]), db_manager=db)
                self.assertEqual(may17_detail.meta.stock_code, "sz399001")
                self.assertEqual(may16_detail.meta.stock_code, "sz399001")
                self.assertEqual(may16_detail.meta.asset_type, "index")
                for detail in (may17_detail, may16_detail):
                    drawer_page1 = service.get_history_list(
                        stock_code=detail.meta.stock_code, page=1, limit=20
                    )
                    self.assertEqual(
                        [item["sentiment_score"] for item in drawer_page1["items"]],
                        [70, 62, 40],
                    )

            if get_stock_bar is not None:
                bar = get_stock_bar(start_date=None, end_date=None, limit=10, db_manager=db)
                by_code = {(item.stock_code, item.asset_type): item for item in bar.items}
                self.assertEqual(by_code[("sz399001", "index")].analysis_count, 3)
                self.assertEqual(by_code[("399001", "stock")].analysis_count, 1)

            if delete_history_by_code is not None:
                res = delete_history_by_code("399001", db_manager=db)
                self.assertEqual(res.deleted, 1)
                after_delete = service.get_history_list(stock_code="sz399001", page=1, limit=20)
                self.assertEqual([item["sentiment_score"] for item in after_delete["items"]], [70, 62, 40])
        finally:
            DatabaseManager.reset_instance()

    def test_delete_by_code_399001_does_not_delete_dotted_index_history(self):
        """``DELETE /api/v1/history/by-code/399001`` must not delete ``SZ.399001``,
        ``399001.SZ``, ``SZ399001``, or canonical ``sz399001`` index records."""
        import tempfile
        from pathlib import Path
        from api.v1.endpoints.history import delete_history_by_code
        from src.analyzer import AnalysisResult

        orig_env = {k: os.environ.get(k) for k in ("ENV_FILE", "DATABASE_PATH")}
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text("STOCK_LIST=600519\n", encoding="utf-8")
            os.environ["ENV_FILE"] = str(env_path)
            os.environ["DATABASE_PATH"] = str(Path(tmpdir) / "history.db")
            Config._instance = None
            DatabaseManager.reset_instance()
            try:
                db = DatabaseManager.get_instance()
                for code, qid in (
                    ("399001", "q-stock"),
                    ("SZ.399001", "q-idx-dotted"),
                    ("399001.SZ", "q-idx-suffix"),
                    ("SZ399001", "q-idx-upper"),
                    ("sz399001", "q-idx-canon"),
                ):
                    db.save_analysis_history(
                        result=AnalysisResult(
                            code=code,
                            name=code,
                            sentiment_score=50,
                            trend_prediction="Neutral",
                            operation_advice="Hold",
                            analysis_summary="test",
                        ),
                        query_id=qid,
                        report_type="detailed",
                        news_content="",
                    )

                res = delete_history_by_code("399001", db_manager=db)
                self.assertEqual(res.deleted, 1)
                remaining, _ = db.get_analysis_history_paginated(limit=10)
                self.assertEqual(
                    {r.code for r in remaining},
                    {"SZ.399001", "399001.SZ", "SZ399001", "sz399001"},
                )
            finally:
                Config._instance = None
                DatabaseManager.reset_instance()
                for key, value in orig_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


def _analysis_context_pack_overview() -> dict:
    return {
        "pack_version": "1.0",
        "created_at": "2026-04-10T08:30:00+00:00",
        "subject": {
            "code": "600519",
            "stock_name": "贵州茅台",
            "market": "cn",
        },
        "blocks": [
            {
                "key": "quote",
                "label": "行情",
                "status": "available",
                "source": "mock",
                "warnings": [],
                "missing_reasons": [],
            }
        ],
        "counts": {
            "available": 1,
            "missing": 0,
            "not_supported": 0,
            "fallback": 0,
            "stale": 0,
            "estimated": 0,
            "partial": 0,
            "fetch_failed": 0,
        },
        "data_quality": {
            "overall_score": 100,
            "level": "good",
            "block_scores": {
                "quote": 100,
                "daily_bars": 100,
                "technical": 100,
                "news": 100,
                "fundamentals": 100,
                "chip": 100,
            },
            "limitations": [],
        },
        "warnings": [],
        "metadata": {
            "trigger_source": "api",
            "news_result_count": 2,
        },
    }


def _market_phase_summary() -> dict:
    return {
        "market": "cn",
        "phase": "intraday",
        "market_local_time": "2026-03-27T10:00:00+08:00",
        "session_date": "2026-03-27",
        "effective_daily_bar_date": "2026-03-26",
        "is_trading_day": True,
        "is_market_open_now": True,
        "is_partial_bar": True,
        "minutes_to_open": None,
        "minutes_to_close": 300,
        "trigger_source": "api",
        "analysis_intent": "auto",
        "warnings": ["partial_bar"],
    }


class AnalysisHistoryTestCase(unittest.TestCase):
    """分析历史存储测试"""

    def setUp(self) -> None:
        """为每个用例初始化独立数据库"""
        auth._auth_enabled = False
        self._temp_dir = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._temp_dir.name, "test_analysis_history.db")
        self._original_env = {
            key: os.environ.get(key)
            for key in (
                "ENV_FILE",
                "DATABASE_PATH",
            )
        }
        self._env_path = os.path.join(self._temp_dir.name, ".env")
        with open(self._env_path, "w", encoding="utf-8") as env_file:
            env_file.write("STOCK_LIST=600519,000001\n")

        os.environ["ENV_FILE"] = self._env_path
        os.environ["DATABASE_PATH"] = self._db_path

        Config._instance = None
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()

    def tearDown(self) -> None:
        """清理资源"""
        Config._instance = None
        DatabaseManager.reset_instance()
        for key, value in self._original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._temp_dir.cleanup()

    def test_history_timestamps_include_server_timezone_offset(self) -> None:
        serialized = HistoryService._serialize_created_at(datetime(2026, 7, 11, 0, 30))

        self.assertIsNotNone(serialized)
        self.assertRegex(serialized or "", r"[+-]\d{2}:\d{2}$")

    def test_history_query_failure_is_not_returned_as_an_empty_success(self) -> None:
        db = MagicMock()
        db.get_analysis_history_paginated.side_effect = RuntimeError("database unavailable")

        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            HistoryService(db).get_history_list(page=1, limit=20)

        if get_history_list is None:
            self.skipTest("fastapi is not installed in this test environment")

        with self.assertRaises(Exception) as raised:
            get_history_list(
                stock_code=None,
                report_type=None,
                start_date=None,
                end_date=None,
                page=1,
                limit=20,
                db_manager=db,
            )

        self.assertEqual(getattr(raised.exception, "status_code", None), 500)

    def test_delete_history_by_code_deletes_more_than_one_lookup_batch(self) -> None:
        if delete_history_by_code is None:
            self.skipTest("fastapi is not installed in this test environment")

        remaining = {record_id: SimpleNamespace(id=record_id) for record_id in range(1, 10_002)}
        db = MagicMock()

        def get_records(*, code, limit=20, offset=0, **_kwargs):
            records = list(remaining.values())[offset:offset + limit]
            return records, len(remaining)

        def delete_records(record_ids):
            deleted = 0
            for record_id in record_ids:
                if remaining.pop(record_id, None) is not None:
                    deleted += 1
            return deleted

        db.get_analysis_history_paginated.side_effect = get_records
        db.delete_analysis_history_records.side_effect = delete_records

        response = delete_history_by_code("600519", db_manager=db)

        self.assertEqual(response.deleted, 10_001)
        self.assertEqual(remaining, {})
        self.assertEqual(db.get_analysis_history_paginated.call_count, 2)

    def test_delete_history_by_code_rejects_blank_code_before_query(self) -> None:
        if delete_history_by_code is None:
            self.skipTest("fastapi is not installed in this test environment")

        record_id = self._save_history("query_delete_blank_code")
        with (
            patch.object(
                self.db,
                "get_analysis_history_paginated",
                wraps=self.db.get_analysis_history_paginated,
            ) as query,
            patch.object(
                self.db,
                "delete_analysis_history_records",
                wraps=self.db.delete_analysis_history_records,
            ) as delete,
        ):
            with self.assertRaises(Exception) as raised:
                delete_history_by_code(" ", db_manager=self.db)

        self.assertEqual(getattr(raised.exception, "status_code", None), 400)
        query.assert_not_called()
        delete.assert_not_called()
        with self.db.get_session() as session:
            self.assertIsNotNone(session.query(AnalysisHistory).filter(AnalysisHistory.id == record_id).first())

    def _build_result(self) -> AnalysisResult:
        """构造分析结果"""
        return AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=78,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="基本面稳健，短期震荡",
        )

    def _save_history(self, query_id: str) -> int:
        """保存一条测试历史记录并返回主键 ID。"""
        result = self._build_result()
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            return row.id

    def test_save_analysis_history_with_snapshot(self) -> None:
        """保存历史记录并写入上下文快照"""
        result = self._build_result()
        result.dashboard = {
            "battle_plan": {
                "sniper_points": {
                    "ideal_buy": "理想买入点：125.5元",
                    "secondary_buy": "120",
                    "stop_loss": "止损位：110元",
                    "take_profit": "目标位：150.0元",
                }
            }
        }
        context_snapshot = {"enhanced_context": {"code": "600519"}}

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_001",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=context_snapshot,
            save_snapshot=True
        )

        self.assertGreater(saved, 0)

        history = self.db.get_analysis_history(code="600519", days=7, limit=10)
        self.assertEqual(len(history), 1)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            self.assertEqual(row.query_id, "query_001")
            self.assertIsNotNone(row.context_snapshot)
            self.assertEqual(row.ideal_buy, 125.5)
            self.assertEqual(row.secondary_buy, 120.0)
            self.assertEqual(row.stop_loss, 110.0)
            self.assertEqual(row.take_profit, 150.0)

    def test_history_display_resolves_bare_jp_kr_code_from_stock_pool(self) -> None:
        result = self._build_result()
        result.code = "005930"
        result.name = "Samsung Electronics"
        persisted_phase_summary = {
            **_market_phase_summary(),
            "phase": "postmarket",
            "market_local_time": "2025-01-02T16:10:00+09:00",
            "session_date": "2025-01-02",
            "effective_daily_bar_date": "2025-01-02",
            "is_market_open_now": False,
            "is_partial_bar": False,
            "minutes_to_open": 900,
            "minutes_to_close": None,
            "trigger_source": "scheduled_job",
            "analysis_intent": "postmarket",
            "warnings": ["legacy_snapshot"],
        }
        expected_phase_summary = {**persisted_phase_summary, "market": "kr"}
        expected_phase_summary["minutes_to_open"] = None

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_kr_bare",
            report_type="simple",
            news_content="news",
            context_snapshot={"market_phase_summary": persisted_phase_summary},
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        service = HistoryService(self.db)
        with patch("src.services.history_service.resolve_index_stock_code", return_value="005930.KS"):
            listing = service.get_history_list(page=1, limit=5)
            detail = service.resolve_and_get_detail("query_kr_bare")

        self.assertEqual(listing["items"][0]["stock_code"], "005930.KS")
        self.assertEqual(listing["items"][0]["market_phase_summary"], expected_phase_summary)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["stock_code"], "005930.KS")
        self.assertEqual(detail["market_phase_summary"], expected_phase_summary)

    def test_history_display_rebuilds_market_phase_summary_for_legacy_cn_snapshot(self) -> None:
        result = self._build_result()
        result.code = "005930"
        result.name = "Samsung Electronics"
        persisted_phase_summary = {
            **_market_phase_summary(),
            "phase": "postmarket",
            "market_local_time": "2026-01-01T10:00:00+08:00",
            "session_date": "2026-01-01",
            "effective_daily_bar_date": "2025-12-31",
            "is_market_open_now": False,
            "is_partial_bar": False,
            "minutes_to_open": 900,
            "minutes_to_close": None,
            "trigger_source": "scheduled_job",
            "analysis_intent": "postmarket",
            "warnings": ["legacy_snapshot"],
        }

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_kr_legacy_snapshot",
            report_type="simple",
            news_content="news",
            context_snapshot={"market_phase_summary": persisted_phase_summary},
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        service = HistoryService(self.db)
        with patch("src.services.history_service.resolve_index_stock_code", return_value="005930.KS"):
            items = service.get_history_list(page=1, limit=5)["items"]

        self.assertEqual(items[0]["stock_code"], "005930.KS")
        rebuilt = items[0]["market_phase_summary"]
        self.assertIsNotNone(rebuilt)
        self.assertEqual(rebuilt["market"], "kr")
        self.assertEqual(rebuilt["market_local_time"], "2026-01-01T11:00:00+09:00")
        self.assertEqual(rebuilt["effective_daily_bar_date"], "2025-12-30")
        self.assertIsNone(rebuilt["minutes_to_open"])

    def test_history_filter_and_stock_bar_merge_bare_and_resolved_jp_kr_codes(self) -> None:
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        legacy = self._build_result()
        legacy.code = "005930"
        legacy.name = "Samsung Electronics"
        current = self._build_result()
        current.code = "005930.KS"
        current.name = "Samsung Electronics"

        self.assertGreater(
            self.db.save_analysis_history(
                result=legacy,
                query_id="query_kr_legacy",
                report_type="simple",
                news_content="news",
                context_snapshot={"market_phase_summary": _market_phase_summary()},
                save_snapshot=True,
            ),
            0,
        )
        self.assertGreater(
            self.db.save_analysis_history(
                result=current,
                query_id="query_kr_current",
                report_type="simple",
                news_content="news",
                context_snapshot={"market_phase_summary": _market_phase_summary()},
                save_snapshot=True,
            ),
            0,
        )

        with patch("src.services.history_service.resolve_index_stock_code", side_effect=lambda code: "005930.KS" if str(code).split(".", 1)[0] == "005930" else None):
            listing = HistoryService(self.db).get_history_list(stock_code="005930.KS", page=1, limit=10)
            stock_bar = get_stock_bar(
                start_date=None,
                end_date=None,
                limit=10,
                db_manager=self.db,
            )

        self.assertEqual(listing["total"], 2)
        self.assertEqual({item["query_id"] for item in listing["items"]}, {"query_kr_legacy", "query_kr_current"})
        self.assertEqual(len(stock_bar.items), 1)
        self.assertEqual(stock_bar.items[0].stock_code, "005930.KS")
        self.assertEqual(stock_bar.items[0].analysis_count, 2)

    def test_save_analysis_history_persists_sniper_columns_via_shared_parser(self) -> None:
        """迁出 sniper parser 后历史狙击点位列仍按原规则保存。"""
        result = self._build_result()
        result.dashboard = {
            "battle_plan": {
                "sniper_points": {
                    "ideal_buy": "理想买入点：125.5元",
                    "secondary_buy": "1.52-1.53 (回踩MA5/10附近)",
                    "stop_loss": "—",
                    "take_profit": "目标位：150.0元",
                }
            }
        }

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_shared_sniper_parser",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )

        self.assertGreater(saved, 0)
        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_shared_sniper_parser"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            self.assertEqual(row.ideal_buy, 125.5)
            self.assertEqual(row.secondary_buy, 1.53)
            self.assertIsNone(row.stop_loss)
            self.assertEqual(row.take_profit, 150.0)

    def test_get_latest_analysis_history_id_filters_by_report_type_and_latest_record(self) -> None:
        """按 query/code/report_type 返回最新真实历史主键。"""
        for report_type in ("simple", "full", "simple"):
            saved = self.db.save_analysis_history(
                result=self._build_result(),
                query_id="query_latest_id",
                report_type=report_type,
                news_content="新闻摘要",
                context_snapshot=None,
                save_snapshot=False,
            )
            self.assertGreater(saved, 0)

        simple_id = self.db.get_latest_analysis_history_id(
            query_id="query_latest_id",
            code="600519",
            report_type="simple",
        )
        full_id = self.db.get_latest_analysis_history_id(
            query_id="query_latest_id",
            code="600519",
            report_type="full",
        )

        self.assertIsNotNone(simple_id)
        self.assertIsNotNone(full_id)
        self.assertGreater(simple_id, full_id)

    def test_get_latest_analysis_history_id_requires_report_type(self) -> None:
        """report_type 是必传参数，避免误取同 query/code 的其他报告。"""
        with self.assertRaises(TypeError):
            self.db.get_latest_analysis_history_id(query_id="query", code="600519")

    def test_save_analysis_history_without_snapshot(self) -> None:
        """关闭快照保存时不写入 context_snapshot"""
        result = self._build_result()

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_002",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot={"foo": "bar"},
            save_snapshot=False
        )

        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            self.assertIsNone(row.context_snapshot)

    def test_save_analysis_history_persists_model_used(self) -> None:
        """model_used should be persisted in raw_result for history detail."""
        result = self._build_result()
        result.model_used = "gemini/gemini-2.0-flash"

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_003",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == "query_003").first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            payload = json.loads(row.raw_result or "{}")
            self.assertEqual(payload.get("model_used"), "gemini/gemini-2.0-flash")

    def test_update_analysis_history_diagnostics_preserves_snapshot_fields(self) -> None:
        """通知发送后补写 diagnostics 时，不应覆盖已有上下文字段。"""
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id="query_diag_patch",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot={
                "enhanced_context": {"code": "600519"},
                "diagnostics": {
                    "trace_id": "trace-1",
                    "query_id": "query_diag_patch",
                    "stock_code": "600519",
                    "notification_runs": [],
                },
            },
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        updated = self.db.update_analysis_history_diagnostics(
            query_id="query_diag_patch",
            code="600519",
            notification_runs=[
                {
                    "channel": "report",
                    "status": "success",
                    "success": True,
                }
            ],
        )

        self.assertEqual(updated, 1)
        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_diag_patch"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            snapshot = json.loads(row.context_snapshot or "{}")
            self.assertEqual(snapshot["enhanced_context"]["code"], "600519")
            notification_run = snapshot["diagnostics"]["notification_runs"][-1]
            self.assertEqual(notification_run["status"], "success")
            self.assertEqual(notification_run["trace_id"], "trace-1")

    def test_history_detail_hides_placeholder_model_used(self) -> None:
        """Placeholder model values should be normalized to None in detail response."""
        result = self._build_result()
        result.model_used = "unknown"

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_004",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == "query_004").first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        service = HistoryService(self.db)
        detail = service.get_history_detail_by_id(record_id)
        self.assertIsNotNone(detail)
        self.assertIsNone(detail.get("model_used"))

    def test_history_list_includes_timeline_summary_fields(self) -> None:
        """History list items expose the fields needed by the same-stock timeline drawer."""
        result = self._build_result()
        result.model_used = "gemini/gemini-2.5-pro"
        context_snapshot = {
            "enhanced_context": {
                "realtime": {
                    "price": "51.5",
                    "change_pct": "-4.61%",
                    "volume_ratio": "1.17",
                    "turnover_rate": "11.46",
                },
            },
            "market_phase_summary": _market_phase_summary(),
        }

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_timeline_summary",
            report_type="detailed",
            news_content="新闻摘要",
            context_snapshot=context_snapshot,
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        service = HistoryService(self.db)
        payload = service.get_history_list(stock_code="600519.SH", page=1, limit=5)

        self.assertEqual(payload["total"], 1)
        item = payload["items"][0]
        self.assertEqual(item["stock_code"], "600519")
        self.assertEqual(item["trend_prediction"], "看多")
        self.assertEqual(item["analysis_summary"], "基本面稳健，短期震荡")
        self.assertEqual(item["operation_advice"], "持有")
        self.assertEqual(item["action"], "buy")
        self.assertEqual(item["action_label"], "买入")
        self.assertEqual(item["model_used"], "gemini/gemini-2.5-pro")
        self.assertEqual(item["current_price"], 51.5)
        self.assertEqual(item["change_pct"], -4.61)
        self.assertEqual(item["volume_ratio"], 1.17)
        self.assertEqual(item["turnover_rate"], 11.46)
        self.assertEqual(item["market_phase_summary"]["phase"], "intraday")
        self.assertEqual(item["market_phase_summary"]["minutes_to_close"], 300)

    def test_history_persistence_keeps_softened_operation_advice_from_guardrail(self) -> None:
        """Conservative-market guardrail short operation_advice is persisted and exposed to history list."""
        result = self._build_result()
        result.decision_type = "buy"
        result.operation_advice = "立即买入并积极加仓"

        apply_daily_market_context_guardrail(
            result,
            daily_market_context={
                "region": "cn",
                "trade_date": "2026-06-06",
                "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
                "risk_tags": ["high_risk", "low_position_cap"],
            },
            report_language="zh",
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_softened_operation_advice",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        service = HistoryService(self.db)
        payload = service.get_history_list(stock_code="600519", page=1, limit=10)

        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["operation_advice"], "观望")
        self.assertLessEqual(len(payload["items"][0]["operation_advice"]), 20)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_softened_operation_advice"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            self.assertEqual(row.operation_advice, "观望")

    def test_market_review_history_can_be_filtered_without_stock_records(self) -> None:
        """Market review records should be queryable as a dedicated history collection."""
        stock_result = self._build_result()
        market_result = AnalysisResult(
            code="MARKET",
            name="大盘复盘",
            sentiment_score=50,
            trend_prediction="大盘复盘",
            operation_advice="查看复盘",
            analysis_summary="大盘复盘摘要",
        )

        self.assertGreater(
            self.db.save_analysis_history(
                result=stock_result,
                query_id="query_stock_history",
                report_type="detailed",
                news_content="个股正文",
                context_snapshot=None,
                save_snapshot=False,
            ),
            0,
        )
        self.assertGreater(
            self.db.save_analysis_history(
                result=market_result,
                query_id="query_market_review_history",
                report_type="market_review",
                news_content="大盘复盘正文",
                context_snapshot={
                    "report_kind": "market_review",
                    "market_review_region": "jp,kr",
                    "market_review_payload": {
                        "kind": "market_review",
                        "region": "jp,kr",
                        "sections": [{"title": "复盘", "markdown": "结构化正文"}],
                    },
                },
                save_snapshot=True,
            ),
            0,
        )

        service = HistoryService(self.db)
        payload = service.get_history_list(
            stock_code="MARKET",
            report_type="market_review",
            page=1,
            limit=10,
        )

        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["stock_code"], "MARKET")
        self.assertEqual(payload["items"][0]["report_type"], "market_review")
        self.assertEqual(payload["items"][0]["region"], "jp,kr")
        self.assertIsNone(payload["items"][0]["action"])
        self.assertIsNone(payload["items"][0]["action_label"])

        if get_history_list is not None:
            response = get_history_list(
                stock_code="MARKET",
                report_type="market_review",
                start_date=None,
                end_date=None,
                page=1,
                limit=10,
                db_manager=self.db,
            )
            self.assertEqual(response.items[0].region, "jp,kr")

    def test_distinct_stock_bar_excludes_market_review_records_by_default(self) -> None:
        """The stock bar aggregation should not mix MARKET into ordinary stock entries."""
        stock_result = self._build_result()
        market_result = AnalysisResult(
            code="MARKET",
            name="大盘复盘",
            sentiment_score=50,
            trend_prediction="大盘复盘",
            operation_advice="查看复盘",
            analysis_summary="大盘复盘摘要",
        )

        self.assertGreater(
            self.db.save_analysis_history(
                result=stock_result,
                query_id="query_stock_bar_stock",
                report_type="detailed",
                news_content="个股正文",
                context_snapshot=None,
                save_snapshot=False,
            ),
            0,
        )
        self.assertGreater(
            self.db.save_analysis_history(
                result=market_result,
                query_id="query_stock_bar_market",
                report_type="market_review",
                news_content="大盘复盘正文",
                context_snapshot=None,
                save_snapshot=False,
            ),
            0,
        )

        records = self.db.get_distinct_stocks_from_history(limit=10)

        self.assertEqual([record.code for record in records], ["600519"])

    def test_stock_bar_batches_lifetime_counts_for_visible_stocks(self) -> None:
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")
        with self.db.get_session() as session:
            for code, day in (("MSFT", 1), ("AAPL", 2), ("IBM", 3), ("MSFT", 4)):
                session.add(AnalysisHistory(code=code, created_at=datetime(2026, 1, day)))
            session.commit()

        queries = []

        def track_history_reads(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT") and "analysis_history" in statement:
                queries.append(statement)

        event.listen(self.db._engine, "before_cursor_execute", track_history_reads)
        try:
            result = get_stock_bar(start_date="2026-01-02", end_date=None, limit=2, db_manager=self.db)
        finally:
            event.remove(self.db._engine, "before_cursor_execute", track_history_reads)

        self.assertEqual([(r.stock_code, r.analysis_count) for r in result.items], [("MSFT", 2), ("IBM", 1)])
        self.assertLessEqual(len(queries), 2, "expected one stock list read and one count batch")

    def test_grouped_history_counts_handle_large_and_unfiltered_alias_sets(self) -> None:
        with self.db.get_session() as session:
            session.add_all([AnalysisHistory(code=code) for code in ("AAPL", "MSFT", "MSFT", "")])
            session.commit()
        # More than one batch, with overlapping filters and a repeated alias.
        aliases = [f"CODE{i:04}" for i in range(1000)] + ["AAPL", "MSFT", "MSFT"]
        groups = {"combined": aliases, "microsoft": ["MSFT"], "missing": ["IBM"]}
        expected = {"combined": 3, "microsoft": 2, "missing": 0}
        self.assertEqual(self.db.get_analysis_history_counts(groups), expected)
        # A legacy blank code supplies an empty (unfiltered) history lookup.
        self.assertEqual(self.db.get_analysis_history_counts({**groups, "": []}), {**expected, "": 4})

    def test_stock_bar_item_derives_action_fields_from_legacy_advice(self) -> None:
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = self._build_result()
        result.operation_advice = "不建议买入"

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_stock_bar_action",
            report_type="detailed",
            news_content="个股正文",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        response = get_stock_bar(
            start_date=None,
            end_date=None,
            limit=10,
            db_manager=self.db,
        )

        self.assertEqual(len(response.items), 1)
        self.assertEqual(response.items[0].operation_advice, "不建议买入")
        self.assertEqual(response.items[0].action, "avoid")
        self.assertEqual(response.items[0].action_label, "回避")

    def test_stock_bar_item_aligns_score_and_legacy_advice(self) -> None:
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = self._build_result()
        result.operation_advice = "持有"
        result.sentiment_score = 78

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_stock_bar_score_align",
            report_type="detailed",
            news_content="个股正文",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        response = get_stock_bar(
            start_date=None,
            end_date=None,
            limit=10,
            db_manager=self.db,
        )

        self.assertEqual(len(response.items), 1)
        self.assertEqual(response.items[0].operation_advice, "持有")
        self.assertEqual(response.items[0].sentiment_score, 78)
        self.assertEqual(response.items[0].action, "buy")
        self.assertEqual(response.items[0].action_label, "买入")

    def test_stock_bar_item_falls_back_to_raw_result_summary_fields(self) -> None:
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = self._build_result()
        result.operation_advice = "Hold"
        result.report_language = "en"

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_stock_bar_raw_fallback",
            report_type="detailed",
            news_content="stock report",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.session_scope() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_stock_bar_raw_fallback"
            ).first()
            self.assertIsNotNone(row)
            row.sentiment_score = None
            row.operation_advice = None

        response = get_stock_bar(
            start_date=None,
            end_date=None,
            limit=10,
            db_manager=self.db,
        )

        self.assertEqual(len(response.items), 1)
        self.assertEqual(response.items[0].sentiment_score, 78)
        self.assertEqual(response.items[0].operation_advice, "Hold")
        self.assertEqual(response.items[0].action, "buy")
        self.assertEqual(response.items[0].action_label, "Buy")

    def test_history_detail_uses_service_resolved_action_fields(self) -> None:
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        service = MagicMock()
        service.resolve_and_get_detail.return_value = {
            "id": 1,
            "query_id": "query_action_conflict",
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "report_type": "detailed",
            "report_language": "zh",
            "created_at": "2026-05-21T17:40:00",
            "sentiment_score": 45,
            "operation_advice": "持有观察",
            "action": "watch",
            "action_label": "观望",
            "trend_prediction": "震荡",
            "analysis_summary": "等待确认",
            "raw_result": {
                "operation_advice": "持有观察",
                "action": "watch",
                "report_language": "zh",
            },
        }

        with patch("api.v1.endpoints.history.HistoryService", return_value=service):
            response = get_history_detail("query_action_conflict", db_manager=self.db)

        self.assertEqual(response.summary.operation_advice, "持有观察")
        self.assertEqual(response.summary.action, "watch")
        self.assertEqual(response.summary.action_label, "观望")

    def test_history_list_matches_equivalent_suffixed_stock_codes(self) -> None:
        """Same-stock history should include rows saved with supported suffixed codes."""

        def save_record(code: str, query_id: str) -> None:
            result = self._build_result()
            result.code = code
            if "HK" in code:
                result.name = "腾讯控股"
            saved = self.db.save_analysis_history(
                result=result,
                query_id=query_id,
                report_type="simple",
                news_content="新闻摘要",
                context_snapshot=None,
                save_snapshot=False,
            )
            self.assertGreater(saved, 0)

        save_record("600519.SH", "query_cn_suffix")
        save_record("600519", "query_cn_plain")
        save_record("00700.HK", "query_hk_suffix")
        save_record("HK00700", "query_hk_prefix")

        service = HistoryService(self.db)

        cn_from_suffix = service.get_history_list(stock_code="600519.SH", page=1, limit=10)
        self.assertEqual(cn_from_suffix["total"], 2)
        self.assertEqual(
            {item["stock_code"] for item in cn_from_suffix["items"]},
            {"600519.SH", "600519"},
        )

        cn_from_plain = service.get_history_list(stock_code="600519", page=1, limit=10)
        self.assertEqual(cn_from_plain["total"], 2)
        self.assertEqual(
            {item["stock_code"] for item in cn_from_plain["items"]},
            {"600519.SH", "600519"},
        )

        hk_from_suffix = service.get_history_list(stock_code="00700.HK", page=1, limit=10)
        self.assertEqual(hk_from_suffix["total"], 2)
        self.assertEqual(
            {item["stock_code"] for item in hk_from_suffix["items"]},
            {"00700.HK", "HK00700"},
        )

        hk_from_prefix = service.get_history_list(stock_code="HK00700", page=1, limit=10)
        self.assertEqual(hk_from_prefix["total"], 2)
        self.assertEqual(
            {item["stock_code"] for item in hk_from_prefix["items"]},
            {"00700.HK", "HK00700"},
        )

    def test_history_list_matches_unpadded_hk_suffix_variants(self) -> None:
        """HK short suffix forms (e.g. 1810.HK) should match 5-digit canonical suffix/prefix forms."""

        def save_record(code: str, query_id: str) -> None:
            result = self._build_result()
            result.code = code
            if "HK" in code:
                result.name = "腾讯控股"
            saved = self.db.save_analysis_history(
                result=result,
                query_id=query_id,
                report_type="simple",
                news_content="新闻摘要",
                context_snapshot=None,
                save_snapshot=False,
            )
            self.assertGreater(saved, 0)

        save_record("1810.HK", "query_hk_unpadded")
        save_record("01810.HK", "query_hk_padded")
        save_record("HK01810", "query_hk_prefix")

        service = HistoryService(self.db)

        hk_from_suffix = service.get_history_list(stock_code="01810.HK", page=1, limit=10)
        self.assertEqual(hk_from_suffix["total"], 3)
        self.assertEqual(
            {item["stock_code"] for item in hk_from_suffix["items"]},
            {"1810.HK", "01810.HK", "HK01810"},
        )

        hk_from_prefix = service.get_history_list(stock_code="HK01810", page=1, limit=10)
        self.assertEqual(hk_from_prefix["total"], 3)
        self.assertEqual(
            {item["stock_code"] for item in hk_from_prefix["items"]},
            {"1810.HK", "01810.HK", "HK01810"},
        )

    def test_history_list_matches_sh_and_ss_suffixed_variants(self) -> None:
        """SH suffix and legacy `.SS` variants should be treated as the same A-share stock."""

        def save_record(code: str, query_id: str) -> None:
            result = self._build_result()
            result.code = code
            saved = self.db.save_analysis_history(
                result=result,
                query_id=query_id,
                report_type="simple",
                news_content="新闻摘要",
                context_snapshot=None,
                save_snapshot=False,
            )
            self.assertGreater(saved, 0)

        save_record("600519.SH", "query_cn_sh")
        save_record("600519.SS", "query_cn_ss")
        save_record("600519", "query_cn_plain")

        service = HistoryService(self.db)
        expected = {"600519.SH", "600519.SS", "600519"}

        from_sh = service.get_history_list(stock_code="600519.SH", page=1, limit=10)
        self.assertEqual(from_sh["total"], 3)
        self.assertEqual({item["stock_code"] for item in from_sh["items"]}, expected)

        from_ss = service.get_history_list(stock_code="600519.SS", page=1, limit=10)
        self.assertEqual(from_ss["total"], 3)
        self.assertEqual({item["stock_code"] for item in from_ss["items"]}, expected)

        from_plain = service.get_history_list(stock_code="600519", page=1, limit=10)
        self.assertEqual(from_plain["total"], 3)
        self.assertEqual({item["stock_code"] for item in from_plain["items"]}, expected)

    def test_history_detail_preserves_zero_change_pct(self) -> None:
        """change_pct=0.0（平盘）应原样返回，而不是被当成缺失值丢失。

        Regression for issue #1084: history endpoint used `or` chains that
        treated 0.0 as falsy and silently dropped the daily change.
        """
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        context_snapshot = {
            "enhanced_context": {
                "realtime": {"price": 100.0, "change_pct": 0.0},
            }
        }
        query_id = "query_change_pct_zero"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=context_snapshot,
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(report.meta.current_price, 100.0)
        self.assertEqual(report.meta.change_pct, 0.0)

    def test_history_detail_falls_back_to_realtime_quote_raw_change_pct(self) -> None:
        """缺少 enhanced_context.realtime.change_pct 时，应回退到 realtime_quote_raw。

        Regression for issue #1084: previously the realtime_quote_raw fallback
        was only consulted when current_price was missing, so reports with
        price-only enhanced_context lost their change_pct entirely.
        """
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        context_snapshot = {
            "enhanced_context": {
                "realtime": {"price": 200.0},
            },
            "realtime_quote_raw": {"change_pct": 1.23},
        }
        query_id = "query_change_pct_fallback"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=context_snapshot,
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(report.meta.current_price, 200.0)
        self.assertEqual(report.meta.change_pct, 1.23)

    def test_history_detail_reports_index_asset_type_from_canonical_code(self) -> None:
        """Index reports must expose meta.asset_type='index' so the Web can hide
        the stock-only watchlist action, and bare same-digit stock codes must
        remain 'stock' (never index via display normalization)."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        def save_record(code: str, query_id: str) -> int:
            result = self._build_result()
            result.code = code
            saved = self.db.save_analysis_history(
                result=result,
                query_id=query_id,
                report_type="simple",
                news_content="新闻摘要",
                context_snapshot=None,
                save_snapshot=False,
            )
            self.assertGreater(saved, 0)
            with self.db.get_session() as session:
                row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
                self.assertIsNotNone(row)
                return row.id

        index_id = save_record("sh000016", "query_asset_type_index")
        stock_id = save_record("000016", "query_asset_type_stock")
        stock_id2 = save_record("600519", "query_asset_type_stock2")

        index_report = get_history_detail(str(index_id), db_manager=self.db)
        self.assertEqual(index_report.meta.asset_type, "index")

        stock_report = get_history_detail(str(stock_id), db_manager=self.db)
        self.assertEqual(stock_report.meta.asset_type, "stock")

        stock_report2 = get_history_detail(str(stock_id2), db_manager=self.db)
        self.assertEqual(stock_report2.meta.asset_type, "stock")

    def test_history_detail_omits_asset_type_for_market_review(self) -> None:
        """Market review records must omit the optional asset_type field."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = self._build_result()
        result.code = "MARKET"
        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_asset_type_market_review",
            report_type="market_review",
            news_content="大盘复盘",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)
        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == "query_asset_type_market_review").first()
            self.assertIsNotNone(row)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertIsNone(report.meta.asset_type)

    @patch("src.auth.is_auth_enabled", return_value=False)
    def test_history_detail_ignores_non_dict_realtime_quote_raw(self, mock_auth) -> None:
        """GET /api/v1/history/{id} should tolerate truthy non-dict realtime_quote_raw."""
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in this test environment")

        context_snapshot = {
            "enhanced_context": {
                "realtime": {"price": 300.0},
            },
            "realtime_quote_raw": "not-a-dict",
        }
        query_id = "query_change_pct_non_dict_raw"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=context_snapshot,
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        static_dir = Path(self._temp_dir.name) / "empty-static"
        static_dir.mkdir(exist_ok=True)
        client = TestClient(create_app(static_dir=static_dir))

        response = client.get(f"/api/v1/history/{record_id}")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["meta"]["current_price"], 300.0)
        self.assertIsNone(payload["meta"]["change_pct"])

    def test_history_detail_accepts_dict_raw_result(self) -> None:
        """_record_to_detail_dict should handle dict raw_result without json.loads errors."""
        result = self._build_result()
        result.model_used = "gemini/gemini-2.0-flash"
        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_005",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == "query_005").first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            row.raw_result = {"model_used": "unknown", "extra": "v"}

            service = HistoryService(self.db)
            detail = service._record_to_detail_dict(row)

        self.assertIsNotNone(detail)
        self.assertIsInstance(detail.get("raw_result"), dict)
        self.assertIsNone(detail.get("model_used"))

    def test_history_detail_prefers_raw_sniper_strings(self) -> None:
        """History detail should display the original sniper point strings from raw_result."""
        result = self._build_result()
        result.dashboard = {
            "battle_plan": {
                "sniper_points": {
                    "ideal_buy": "理想买入点：125.5元",
                    "secondary_buy": "120-121 元分批",
                    "stop_loss": "跌破 110 元止损",
                    "take_profit": "目标位：150.0元",
                }
            }
        }

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_006",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == "query_006").first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        service = HistoryService(self.db)
        detail = service.get_history_detail_by_id(record_id)
        self.assertIsNotNone(detail)
        self.assertEqual(detail.get("ideal_buy"), "理想买入点：125.5元")
        self.assertEqual(detail.get("secondary_buy"), "120-121 元分批")
        self.assertEqual(detail.get("stop_loss"), "跌破 110 元止损")
        self.assertEqual(detail.get("take_profit"), "目标位：150.0元")

    def test_history_detail_falls_back_to_numeric_sniper_columns(self) -> None:
        """History detail should still fall back to stored numeric sniper columns when raw strings are unavailable."""
        result = self._build_result()
        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_007",
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == "query_007").first()
            if row is None:
                self.fail("未找到保存的历史记录")
            row.ideal_buy = 125.5
            row.secondary_buy = 120.0
            row.stop_loss = 110.0
            row.take_profit = 150.0
            row.raw_result = json.dumps({"model_used": "gemini/gemini-2.0-flash"})
            session.commit()
            self.assertEqual(row.id, saved)
            record_id = row.id

        service = HistoryService(self.db)
        detail = service.get_history_detail_by_id(record_id)
        self.assertIsNotNone(detail)
        self.assertEqual(detail.get("ideal_buy"), "125.5")
        self.assertEqual(detail.get("secondary_buy"), "120.0")
        self.assertEqual(detail.get("stop_loss"), "110.0")
        self.assertEqual(detail.get("take_profit"), "150.0")

    def test_history_detail_uses_fundamental_snapshot_fallback_when_context_missing(self) -> None:
        """When context_snapshot is disabled, detail API should fallback to fundamental_snapshot."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = self._build_result()
        query_id = "query_fundamental_fallback_001"
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        self.db.save_fundamental_snapshot(
            query_id=query_id,
            code="600519",
            payload={
                "belong_boards": [{"name": "白酒", "type": "行业"}],
                "boards": {
                    "data": {
                        "top": [{"name": "白酒", "change_pct": 2.6}],
                        "bottom": [],
                    }
                },
                "concept_boards": {
                    "data": {
                        "top": [{"name": "机器人概念", "change_pct": 4.2}],
                        "bottom": [],
                    }
                },
                "earnings": {
                    "data": {
                        "financial_report": {"report_date": "2025-12-31", "revenue": 1000},
                        "dividend": {"ttm_dividend_yield_pct": 2.6, "ttm_cash_dividend_per_share": 1.3},
                    }
                }
            },
        )

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(report.details.financial_report["report_date"], "2025-12-31")
        self.assertEqual(report.details.dividend_metrics["ttm_dividend_yield_pct"], 2.6)
        self.assertEqual(report.details.belong_boards, [{"name": "白酒", "type": "行业"}])
        self.assertEqual(report.details.sector_rankings["top"][0]["name"], "白酒")
        self.assertEqual(report.details.concept_rankings["top"][0]["name"], "机器人概念")

    def test_history_detail_uses_raw_code_for_legacy_jp_kr_fundamental_snapshot(self) -> None:
        """Legacy bare JP/KR history rows should display suffixes but read snapshots by stored code."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = self._build_result()
        result.code = "005930"
        result.name = "Samsung Electronics"
        query_id = "query_kr_raw_fundamental_fallback"
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="simple",
            news_content="news",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        self.db.save_fundamental_snapshot(
            query_id=query_id,
            code="005930",
            payload={
                "earnings": {
                    "data": {
                        "financial_report": {"report_date": "2025-12-31", "revenue": 1000},
                        "dividend": {"ttm_dividend_yield_pct": 2.6},
                    }
                }
            },
        )

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        with patch("src.services.history_service.resolve_index_stock_code", return_value="005930.KS"):
            report = get_history_detail(str(record_id), db_manager=self.db)

        self.assertEqual(report.meta.stock_code, "005930.KS")
        self.assertEqual(report.details.financial_report["report_date"], "2025-12-31")
        self.assertEqual(report.details.dividend_metrics["ttm_dividend_yield_pct"], 2.6)

    def test_history_detail_preserves_unavailable_board_rankings_state(self) -> None:
        """Failed board ranking blocks should remain unavailable in detail response."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        query_id = "query_fundamental_failed_boards_001"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        fallback_fundamental = {
            "belong_boards": [{"name": "白酒", "type": "行业"}],
            "boards": {
                "status": "failed",
                "data": {},
            },
        }
        saved_snapshot = self.db.save_fundamental_snapshot(
            query_id=query_id,
            code="600519",
            payload=fallback_fundamental,
        )
        self.assertGreater(saved_snapshot, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(report.details.belong_boards, [{"name": "白酒", "type": "行业"}])
        self.assertIsNone(report.details.sector_rankings)

    def test_history_detail_returns_null_fundamental_fields_when_snapshot_absent(self) -> None:
        """Detail API should keep new fields nullable when no context/fundamental snapshot exists."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        query_id = "query_fundamental_fallback_002"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertIsNone(report.details.financial_report)
        self.assertIsNone(report.details.dividend_metrics)
        self.assertEqual(report.details.belong_boards, [])
        self.assertIsNone(report.details.sector_rankings)

    def test_history_detail_returns_empty_related_boards_for_non_cn(self) -> None:
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = AnalysisResult(
            code="AAPL",
            name="Apple",
            sentiment_score=65,
            trend_prediction="Bullish",
            operation_advice="Hold",
            analysis_summary="US stock test",
        )
        query_id = "query_non_cn_board_001"
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="simple",
            news_content="news",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(report.details.belong_boards, [])
        self.assertIsNone(report.details.sector_rankings)

    def test_history_detail_reads_agent_snapshot_related_boards_shape(self) -> None:
        """Agent-mode snapshots store fundamental_context/realtime_quote at the top level."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        context_snapshot = {
            "fundamental_context": {
                "belong_boards": [{"name": "白酒", "type": "行业"}],
                "boards": {
                    "data": {
                        "top": [{"name": "白酒", "change_pct": 2.8}],
                        "bottom": [],
                    }
                },
            },
            "realtime_quote": {
                "price": 1888.0,
                "change_pct": 1.56,
            },
        }
        query_id = "query_agent_snapshot_boards_001"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=context_snapshot,
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(report.meta.current_price, 1888.0)
        self.assertEqual(report.meta.change_pct, 1.56)
        self.assertEqual(report.details.belong_boards, [{"name": "白酒", "type": "行业"}])
        self.assertEqual(report.details.sector_rankings["top"][0]["name"], "白酒")

    def test_history_detail_returns_overview_and_sanitizes_snapshot(self) -> None:
        """History detail exposes the public overview separately from raw snapshot JSON."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        overview = _analysis_context_pack_overview()
        phase_summary = _market_phase_summary()
        query_id = "query_context_pack_overview_001"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot={
                "enhanced_context": {"code": "600519"},
                "analysis_context_pack_overview": overview,
                "market_phase_summary": {
                    **phase_summary,
                    "market_phase_context": {"raw": True},
                },
            },
            save_snapshot=True,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertEqual(
            report.details.analysis_context_pack_overview.metadata.trigger_source,
            "api",
        )
        self.assertEqual(
            report.details.analysis_context_pack_overview.data_quality.overall_score,
            100,
        )
        self.assertIsNotNone(report.meta.market_phase_summary)
        self.assertEqual(report.meta.market_phase_summary.phase, "intraday")
        self.assertEqual(report.meta.market_phase_summary.minutes_to_close, 300)
        self.assertEqual(report.details.analysis_context_pack_overview.metadata.news_result_count, 2)
        self.assertNotIn(
            "analysis_context_pack_overview",
            report.details.context_snapshot,
        )
        self.assertNotIn(
            "market_phase_summary",
            report.details.context_snapshot,
        )

    def test_history_detail_handles_missing_overview_when_snapshot_disabled(self) -> None:
        """SAVE_CONTEXT_SNAPSHOT=false style records should not require an overview."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        query_id = "query_context_pack_snapshot_disabled_001"
        saved = self.db.save_analysis_history(
            result=self._build_result(),
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot={
                "enhanced_context": {"code": "600519"},
                "analysis_context_pack_overview": _analysis_context_pack_overview(),
            },
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id
            self.assertIsNone(row.context_snapshot)

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertIsNone(report.meta.market_phase_summary)
        self.assertIsNone(report.details.analysis_context_pack_overview)
        self.assertIsNone(report.details.context_snapshot)

    def test_history_detail_restores_market_structure_from_raw_result_without_snapshot(self) -> None:
        """SAVE_CONTEXT_SNAPSHOT=false should still expose market_structure saved in raw_result."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        market_structure = {
            "schema_version": "market-structure-v1",
            "status": "partial",
            "market": "cn",
            "market_theme_context": {
                "schema_version": "market-theme-v1",
                "status": "partial",
                "market": "cn",
                "active_themes": [{"name": "机器人概念"}],
            },
            "stock_market_position": {
                "schema_version": "stock-market-position-v1",
                "status": "partial",
                "stock_code": "300024",
                "market": "cn",
                "primary_theme": {"name": "机器人概念"},
            },
        }
        result = self._build_result()
        result.market_structure_context = market_structure
        query_id = "query_market_structure_snapshot_disabled_001"
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot={"market_structure_context": {"ignored": True}},
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.query_id == query_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            self.assertIsNone(row.context_snapshot)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)
        self.assertIsNone(report.details.context_snapshot)
        self.assertEqual(
            report.details.market_structure["market_theme_context"]["active_themes"][0]["name"],
            "机器人概念",
        )
        self.assertEqual(
            report.details.raw_result["market_structure_context"]["market_theme_context"]["active_themes"][0]["name"],
            "机器人概念",
        )
        self.assertNotIn(
            "raw_result",
            report.details.raw_result,
        )

    def test_history_markdown_localizes_english_report_and_placeholder_name(self) -> None:
        """History markdown should preserve report_language for English reports."""
        result = AnalysisResult(
            code="AAPL",
            name="股票AAPL",
            sentiment_score=78,
            trend_prediction="Bullish",
            operation_advice="Buy",
            analysis_summary="Momentum remains constructive.",
            report_language="en",
            dashboard={
                "core_conclusion": {
                    "one_sentence": "Favor buying on pullbacks.",
                    "position_advice": {
                        "no_position": "Open a starter position.",
                        "has_position": "Hold and trail the stop.",
                    },
                },
                "intelligence": {
                    "risk_alerts": [],
                },
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "180-182",
                        "stop_loss": "172",
                        "take_profit": "195",
                    }
                },
            },
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_english_markdown_001",
            report_type="full",
            news_content="news",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_english_markdown_001"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        markdown = HistoryService(self.db).get_markdown_report(str(record_id))

        self.assertIsNotNone(markdown)
        self.assertIn("Stock Analysis Report", markdown)
        self.assertIn("Core Conclusion", markdown)
        self.assertIn("Unnamed Stock (AAPL)", markdown)
        self.assertNotIn("核心结论", markdown)

    def test_history_markdown_signal_metadata_uses_explicit_avoid_action(self) -> None:
        result = AnalysisResult(
            code="AAPL",
            name="Apple",
            sentiment_score=90,
            trend_prediction="Bullish",
            operation_advice="Hold",
            analysis_summary="Risk remains elevated.",
            report_language="en",
            action="avoid",
            action_label="Avoid",
        )

        markdown = HistoryService(self.db)._generate_single_stock_markdown(
            result,
            MagicMock(created_at=None),
        )

        self.assertIn("**🟡 Avoid** | Bullish", markdown)
        self.assertNotIn("Strong Buy", markdown)

    def test_history_markdown_handles_legacy_strategy_synthesis_shapes(self) -> None:
        service = HistoryService(self.db)
        record = MagicMock(created_at=None)

        for malformed in ("bad-shape", ["bad-shape"], 42, True):
            result = AnalysisResult(
                code="600519",
                name="贵州茅台",
                sentiment_score=50,
                trend_prediction="震荡",
                operation_advice="观望",
                report_language="zh",
                dashboard={
                    "core_conclusion": {"one_sentence": "测试"},
                    "intelligence": {},
                    "battle_plan": {},
                    "strategy_synthesis": malformed,
                },
            )

            markdown = service._generate_single_stock_markdown(result, record)

            self.assertNotIn("多策略综合", markdown)

        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=50,
            trend_prediction="震荡",
            operation_advice="观望",
            report_language="zh",
            dashboard={
                "core_conclusion": {"one_sentence": "测试"},
                "intelligence": {},
                "battle_plan": {},
                "strategy_synthesis": {
                    "final_signal": "hold",
                    "consensus_level": "insufficient",
                    "conflict_severity": "none",
                    "conflict_count": 0,
                    "supporting_skills": "bad-shape",
                    "opposing_skills": ["bad-shape"],
                    "conflicts": "bad-shape",
                    "summary_params": {"invalid_opinion_count": "3"},
                },
            },
        )

        markdown = service._generate_single_stock_markdown(result, record)

        self.assertIn("多策略综合", markdown)
        self.assertIn("另有 3 个策略解析失败", markdown)

    def test_history_markdown_returns_persisted_market_review_report(self) -> None:
        """Market review history should return the saved Markdown without rebuilding a stock report."""
        result = AnalysisResult(
            code="MARKET",
            name="大盘复盘",
            sentiment_score=50,
            trend_prediction="大盘复盘",
            operation_advice="查看复盘",
            analysis_summary="今日大盘复盘",
            raw_response="# 🎯 大盘复盘\n\n## 今日大盘\n\n复盘正文",
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="market_review_query_001",
            report_type="market_review",
            news_content="## 今日大盘\n\n复盘正文",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "market_review_query_001"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        markdown = HistoryService(self.db).get_markdown_report(str(record_id))

        self.assertEqual(markdown, "# 🎯 大盘复盘\n\n## 今日大盘\n\n复盘正文")

    def test_history_markdown_collapses_unavailable_chip_structure(self) -> None:
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            dashboard={
                "data_perspective": {
                    "chip_structure": {
                        "profit_ratio": "数据缺失，无法判断",
                        "avg_cost": "数据缺失，无法判断",
                        "concentration": "数据缺失，无法判断",
                        "chip_health": "数据缺失，无法判断",
                    }
                }
            },
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_chip_unavailable_001",
            report_type="full",
            news_content="news",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_chip_unavailable_001"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        markdown = HistoryService(self.db).get_markdown_report(str(record_id))

        self.assertIsNotNone(markdown)
        self.assertIn("**筹码**: 筹码分布未启用或数据源暂不可用，未纳入筹码判断。", markdown)
        self.assertEqual(markdown.count("数据缺失，无法判断"), 0)

    def test_history_detail_returns_persisted_market_review_report(self) -> None:
        """Market review detail should surface the saved recap content for Web history clicks."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        report_content = "# 🎯 大盘复盘\n\n## 今日大盘\n\n复盘正文"
        result = AnalysisResult(
            code="MARKET",
            name="大盘复盘",
            sentiment_score=50,
            trend_prediction="大盘复盘",
            operation_advice="查看复盘",
            analysis_summary="今日大盘复盘",
            raw_response=report_content,
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="market_review_query_detail_001",
            report_type="market_review",
            news_content="## 今日大盘\n\n复盘正文",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "market_review_query_detail_001"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)

        self.assertEqual(report.meta.report_type, "market_review")
        self.assertEqual(report.summary.analysis_summary, "今日大盘复盘")
        self.assertIsNone(report.summary.action)
        self.assertIsNone(report.summary.action_label)
        self.assertEqual(report.details.news_content, report_content)

    def test_market_review_summary_falls_back_to_sanitized_excerpt(self) -> None:
        service = HistoryService(self.db)
        markdown = (
            "[dsa-market-region]: # (cn)\n\n"
            "# 🎯 大盘复盘\n\n"
            "## 今日观点\n\n"
            "**成交活跃**，关注 [科技板块](https://example.com)。\n\n"
            "| 指标 | 数值 |\n| --- | --- |\n| 涨跌 | +1% |\n\n"
            "```json\n{\"internal\": true}\n```"
        )

        summary = service._market_review_summary("  ", markdown)

        self.assertEqual(summary, "🎯 大盘复盘 今日观点 成交活跃，关注 科技板块。 指标 数值 涨跌 +1%")
        self.assertNotIn("dsa-market-region", summary)
        self.assertNotIn("internal", summary)

    def test_market_review_summary_prefers_persisted_summary_and_truncates_fallback(self) -> None:
        service = HistoryService(self.db)

        self.assertEqual(
            service._market_review_summary(" 已保存的短摘要 ", "# 不应使用"),
            "已保存的短摘要",
        )
        self.assertEqual(
            service._market_review_summary(None, "# " + "复" * 130),
            "复" * 120 + "…",
        )
        self.assertIsNone(service._market_review_summary(None, "[dsa-market-region]: # (cn)"))

    def test_history_detail_localizes_english_summary_fields(self) -> None:
        """History detail should localize summary enums for English reports."""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        result = AnalysisResult(
            code="AAPL",
            name="股票AAPL",
            sentiment_score=78,
            trend_prediction="看多",
            operation_advice="买入",
            analysis_summary="Momentum remains constructive.",
            report_language="en",
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_english_detail_001",
            report_type="full",
            news_content="news",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_english_detail_001"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        report = get_history_detail(str(record_id), db_manager=self.db)

        self.assertEqual(report.meta.report_language, "en")
        self.assertEqual(report.meta.stock_name, "Unnamed Stock")
        self.assertEqual(report.summary.operation_advice, "Buy")
        self.assertEqual(report.summary.action, "buy")
        self.assertEqual(report.summary.action_label, "Buy")
        self.assertEqual(report.summary.trend_prediction, "Bullish")
        self.assertEqual(report.summary.sentiment_label, "Bullish")

    def test_history_markdown_uses_safe_bias_emoji_for_english_status(self) -> None:
        """English bias status should keep the correct non-risk emoji in markdown."""
        result = AnalysisResult(
            code="AAPL",
            name="股票AAPL",
            sentiment_score=80,
            trend_prediction="Bullish",
            operation_advice="Buy",
            analysis_summary="Momentum remains constructive.",
            report_language="en",
            dashboard={
                "data_perspective": {
                    "price_position": {
                        "current_price": 190.5,
                        "ma5": 188.0,
                        "ma10": 184.5,
                        "ma20": 179.2,
                        "bias_ma5": 1.33,
                        "bias_status": "Safe",
                        "support_level": 184.5,
                        "resistance_level": 195.0,
                    }
                }
            },
        )

        saved = self.db.save_analysis_history(
            result=result,
            query_id="query_english_markdown_bias_001",
            report_type="full",
            news_content="news",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)

        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_english_markdown_bias_001"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            self.assertEqual(row.id, saved)
            record_id = row.id

        markdown = HistoryService(self.db).get_markdown_report(str(record_id))

        self.assertIsNotNone(markdown)
        self.assertIn("✅Safe", markdown)
        self.assertNotIn("🚨Safe", markdown)

    def test_delete_analysis_history_records_also_cleans_backtests_and_decision_signals(self) -> None:
        """删除历史记录时应一并清理关联回测结果和决策信号。"""
        record_id = self._save_history("query_delete_001")
        linked_signal_id = None

        with self.db.session_scope() as session:
            session.add(BacktestResult(
                analysis_history_id=record_id,
                code="600519",
                analysis_date=None,
                eval_window_days=10,
                engine_version="v1",
                eval_status="pending",
            ))
            linked_signal = DecisionSignalRecord(
                stock_code="600519",
                stock_name="贵州茅台",
                market="cn",
                source_type="analysis",
                source_report_id=record_id,
                trace_id="trace-delete-linked",
                market_phase="intraday",
                trigger_source="api",
                action="buy",
                action_label="买入",
                reason="linked",
                plan_quality="minimal",
                status="active",
            )
            session.add(linked_signal)
            session.flush()
            linked_signal_id = linked_signal.id
            session.add(DecisionSignalOutcomeRecord(
                signal_id=linked_signal_id,
                horizon="3d",
                engine_version="decision-signal-v1",
                eval_status="completed",
                outcome="hit",
                action="buy",
                market="cn",
                source_type="analysis",
                plan_quality="minimal",
                holding_state="holding",
            ))
            session.add(DecisionSignalFeedbackRecord(
                signal_id=linked_signal_id,
                feedback_value="useful",
                source="api",
            ))
            session.add(DecisionSignalRecord(
                stock_code="000001",
                stock_name="平安银行",
                market="cn",
                source_type="analysis",
                source_report_id=record_id + 999,
                trace_id="trace-delete-unrelated",
                market_phase="intraday",
                trigger_source="api",
                action="watch",
                action_label="观望",
                reason="unrelated",
                plan_quality="minimal",
                status="active",
            ))

        deleted = self.db.delete_analysis_history_records([record_id])
        self.assertEqual(deleted, 1)

        with self.db.get_session() as session:
            self.assertIsNone(session.query(AnalysisHistory).filter(AnalysisHistory.id == record_id).first())
            self.assertEqual(
                session.query(BacktestResult).filter(BacktestResult.analysis_history_id == record_id).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(DecisionSignalRecord.source_report_id == record_id).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalOutcomeRecord).filter(
                    DecisionSignalOutcomeRecord.signal_id == linked_signal_id
                ).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalFeedbackRecord).filter(
                    DecisionSignalFeedbackRecord.signal_id == linked_signal_id
                ).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(DecisionSignalRecord.trace_id == "trace-delete-unrelated").count(),
                1,
            )

    def test_delete_analysis_history_records_keeps_signals_for_nonexistent_history_id(self) -> None:
        """不存在的历史 ID 不应触发弱关联 DecisionSignal 清理。"""
        missing_id = 987654321

        with self.db.session_scope() as session:
            session.add(DecisionSignalRecord(
                stock_code="600519",
                stock_name="贵州茅台",
                market="cn",
                source_type="manual",
                source_report_id=missing_id,
                trace_id="trace-delete-missing-history",
                market_phase="intraday",
                trigger_source="api",
                action="watch",
                action_label="观望",
                reason="manual signal with unverified report id",
                plan_quality="minimal",
                status="active",
            ))

        deleted = self.db.delete_analysis_history_records([missing_id])
        self.assertEqual(deleted, 0)

        with self.db.get_session() as session:
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(
                    DecisionSignalRecord.trace_id == "trace-delete-missing-history"
                ).count(),
                1,
            )

    def test_delete_analysis_history_records_keeps_manual_signal_with_same_report_id(self) -> None:
        """source_report_id 是弱引用，真实 history 删除不应误删 manual/pre-report 信号。"""
        record_id = self._save_history("query_delete_manual_collision")

        with self.db.session_scope() as session:
            session.add(DecisionSignalRecord(
                stock_code="600519",
                stock_name="贵州茅台",
                market="cn",
                source_type="analysis",
                source_report_id=record_id,
                trace_id="trace-delete-analysis-bound",
                market_phase="intraday",
                trigger_source="api",
                action="buy",
                action_label="买入",
                reason="history-bound signal",
                plan_quality="minimal",
                status="active",
            ))
            session.add(DecisionSignalRecord(
                stock_code="600519",
                stock_name="贵州茅台",
                market="cn",
                source_type="manual",
                source_report_id=record_id,
                trace_id="trace-delete-manual-weak-ref",
                market_phase="intraday",
                trigger_source="api",
                action="watch",
                action_label="观望",
                reason="manual signal with caller-supplied report id",
                plan_quality="minimal",
                status="active",
            ))

        deleted = self.db.delete_analysis_history_records([record_id])
        self.assertEqual(deleted, 1)

        with self.db.get_session() as session:
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(
                    DecisionSignalRecord.trace_id == "trace-delete-analysis-bound"
                ).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(
                    DecisionSignalRecord.trace_id == "trace-delete-manual-weak-ref"
                ).count(),
                1,
            )

    def test_delete_analysis_history_records_cleans_only_existing_ids_in_mixed_batch(self) -> None:
        """混合存在/不存在 ID 时，只清理实际存在历史记录的关联数据。"""
        record_id = self._save_history("query_delete_mixed")
        missing_id = record_id + 987654

        with self.db.session_scope() as session:
            session.add(BacktestResult(
                analysis_history_id=record_id,
                code="600519",
                analysis_date=None,
                eval_window_days=10,
                engine_version="v1",
                eval_status="pending",
            ))
            session.add(DecisionSignalRecord(
                stock_code="600519",
                stock_name="贵州茅台",
                market="cn",
                source_type="analysis",
                source_report_id=record_id,
                trace_id="trace-delete-mixed-linked",
                market_phase="intraday",
                trigger_source="api",
                action="buy",
                action_label="买入",
                reason="linked",
                plan_quality="minimal",
                status="active",
            ))
            session.add(DecisionSignalRecord(
                stock_code="000001",
                stock_name="平安银行",
                market="cn",
                source_type="manual",
                source_report_id=missing_id,
                trace_id="trace-delete-mixed-missing",
                market_phase="intraday",
                trigger_source="api",
                action="watch",
                action_label="观望",
                reason="weak report id collision",
                plan_quality="minimal",
                status="active",
            ))

        deleted = self.db.delete_analysis_history_records([record_id, missing_id])
        self.assertEqual(deleted, 1)

        with self.db.get_session() as session:
            self.assertIsNone(session.query(AnalysisHistory).filter(AnalysisHistory.id == record_id).first())
            self.assertEqual(
                session.query(BacktestResult).filter(BacktestResult.analysis_history_id == record_id).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(
                    DecisionSignalRecord.trace_id == "trace-delete-mixed-linked"
                ).count(),
                0,
            )
            self.assertEqual(
                session.query(DecisionSignalRecord).filter(
                    DecisionSignalRecord.trace_id == "trace-delete-mixed-missing"
                ).count(),
                1,
            )

    @patch("src.auth.is_auth_enabled", return_value=False)
    def test_delete_history_api_deletes_selected_records(self, mock_auth) -> None:
        """DELETE /api/v1/history should remove only the requested records."""
        if TestClient is None or create_app is None:
            self.skipTest("fastapi is not installed in this test environment")

        record_id_1 = self._save_history("query_delete_api_001")
        record_id_2 = self._save_history("query_delete_api_002")

        static_dir = Path(self._temp_dir.name) / "empty-static"
        static_dir.mkdir(exist_ok=True)
        client = TestClient(create_app(static_dir=static_dir))

        response = client.request(
            "DELETE",
            "/api/v1/history",
            json={"record_ids": [record_id_1]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("deleted"), 1)

        with self.db.get_session() as session:
            self.assertIsNone(session.query(AnalysisHistory).filter(AnalysisHistory.id == record_id_1).first())
            self.assertIsNotNone(session.query(AnalysisHistory).filter(AnalysisHistory.id == record_id_2).first())

    def test_empty_news_state_round_trips_through_history_markdown(self) -> None:
        """持久化、重建和历史 Markdown 必须保留三态披露。"""
        no_channel = "⚠️ 未配置搜索渠道，本次分析未纳入新闻面证据。"
        zero_hit = "⚠️ 本次未获取到可用的新闻面数据，以下结论未纳入新闻维度证据。"
        service = HistoryService(self.db)

        missing_opinion = "⚠️ 找到了新闻，但生成最终结论的 AI 没有收到相关分析结果。"
        for suffix, count, expected, stage in (
            ("none", None, no_channel, None),
            ("zero", 0, zero_hit, None),
            ("hits", 3, None, None),
            ("omitted", 3, missing_opinion, "no_opinion_in_prompt"),
            ("skipped", 0, "本次 Agent 未执行新闻检索。", "skipped"),
            ("timeout", 0, "新闻检索超时。", "timeout"),
            ("failed", 0, "新闻检索失败。", "fetch_failed"),
        ):
            with self.subTest(state=suffix):
                result = self._build_result()
                result.news_result_count = count
                result.agent_news_status = stage
                result.news_context_in_prompt = count == 3 if stage is None else None
                result.news_evidence_present = count == 3 and stage is None
                result.news_summary = ""
                query_id = f"query_empty_news_round_trip_{suffix}"
                record_id = self.db.save_analysis_history(
                    result=result,
                    query_id=query_id,
                    report_type="full",
                    news_content=None,
                    context_snapshot=None,
                    save_snapshot=False,
                )
                self.assertGreater(record_id, 0)

                with self.db.get_session() as session:
                    row = session.query(AnalysisHistory).filter(
                        AnalysisHistory.id == record_id
                    ).first()
                    if row is None:
                        self.fail("未找到保存的历史记录")
                    raw_result = json.loads(row.raw_result or "{}")
                    self.assertIn("news_result_count", raw_result)
                    self.assertEqual(raw_result["news_result_count"], count)
                    self.assertIs(raw_result["news_result_count_known"], True)
                    rebuilt = service._rebuild_analysis_result(raw_result, row)

                self.assertIsNotNone(rebuilt)
                self.assertEqual(rebuilt.news_result_count, count)
                self.assertTrue(rebuilt.news_result_count_known)
                self.assertEqual(rebuilt.agent_news_status, stage)
                self.assertIs(rebuilt.news_context_in_prompt, result.news_context_in_prompt)
                markdown = service.get_markdown_report(str(record_id))
                self.assertIsNotNone(markdown)
                if expected is None:
                    self.assertNotIn(no_channel, markdown)
                    self.assertNotIn(zero_hit, markdown)
                else:
                    self.assertIn(expected, markdown)

                if get_history_detail is not None:
                    report = get_history_detail(str(record_id), db_manager=self.db)
                    self.assertEqual(report.details.empty_news_disclosure, expected)

    def test_legacy_history_without_news_count_stays_silent(self) -> None:
        """旧记录缺少计数字段时状态未知，不能倒推为未配置渠道。"""
        no_channel = "⚠️ 未配置搜索渠道，本次分析未纳入新闻面证据。"
        zero_hit = "⚠️ 本次未获取到可用的新闻面数据，以下结论未纳入新闻维度证据。"
        record_id = self.db.save_analysis_history(
            result=self._build_result(),
            query_id="query_legacy_empty_news_unknown",
            report_type="full",
            news_content=None,
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(record_id, 0)

        with self.db.session_scope() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.id == record_id).first()
            if row is None:
                self.fail("未找到保存的历史记录")
            raw_result = json.loads(row.raw_result or "{}")
            raw_result.pop("news_result_count", None)
            raw_result.pop("news_result_count_known", None)
            row.raw_result = json.dumps(raw_result, ensure_ascii=False)

        record = self.db.get_analysis_history_by_id(record_id)
        self.assertIsNotNone(record)
        rebuilt = HistoryService(self.db)._rebuild_analysis_result(raw_result, record)
        self.assertIsNotNone(rebuilt)
        self.assertFalse(rebuilt.news_result_count_known)

        markdown = HistoryService(self.db).get_markdown_report(str(record_id))
        self.assertNotIn(no_channel, markdown or "")
        self.assertNotIn(zero_hit, markdown or "")
        if get_history_detail is not None:
            report = get_history_detail(str(record_id), db_manager=self.db)
            self.assertIsNone(report.details.empty_news_disclosure)

    # ------------------------------------------------------------------
    # PR #2312: 指数 canonical 历史隔离（并入本类，避免子类重复继承放大测试）
    # ------------------------------------------------------------------
    def _save_result_with_code(self, code: str, query_id: str) -> int:
        result = self._build_result()
        result.code = code
        saved = self.db.save_analysis_history(
            result=result,
            query_id=query_id,
            report_type="simple",
            news_content="新闻摘要",
            context_snapshot=None,
            save_snapshot=False,
        )
        self.assertGreater(saved, 0)
        return saved

    def test_history_filter_isolates_index_from_same_code_stock(self):
        self._save_result_with_code("sh000016", "query_index")
        self._save_result_with_code("000016", "query_stock")

        index_listing = HistoryService(self.db).get_history_list(
            stock_code="sh000016", page=1, limit=10
        )
        stock_listing = HistoryService(self.db).get_history_list(
            stock_code="000016", page=1, limit=10
        )

        self.assertEqual(index_listing["total"], 1)
        self.assertEqual(
            {item["query_id"] for item in index_listing["items"]},
            {"query_index"},
        )
        self.assertEqual(stock_listing["total"], 1)
        self.assertEqual(
            {item["query_id"] for item in stock_listing["items"]},
            {"query_stock"},
        )

    def test_history_filter_reaches_legacy_uppercase_and_alias_index_records(self):
        self._save_result_with_code("sh000016", "query_canonical")
        self._save_result_with_code("SH000016", "query_upper")
        self._save_result_with_code("000016.SH", "query_alias")

        for code in ("sh000016", "SH000016", "000016.SH"):
            listing = HistoryService(self.db).get_history_list(
                stock_code=code, page=1, limit=10
            )
            self.assertEqual(listing["total"], 3)
            self.assertEqual(
                {item["query_id"] for item in listing["items"]},
                {"query_canonical", "query_upper", "query_alias"},
            )

        stock_listing = HistoryService(self.db).get_history_list(
            stock_code="000016", page=1, limit=10
        )
        self.assertEqual(stock_listing["total"], 0)

    def test_sz_index_history_filter_and_delete_isolate_from_same_code_stock(self):
        """I/O matrix INDEX_HISTORY 的 SZ 侧真实 SQL 路径：``sz399001``
        lowercase canonical 筛选、删除与计数均命中自身记录，不并入裸
        ``399001`` 股票。"""
        self._save_result_with_code("sz399001", "query_sz_index")
        self._save_result_with_code("399001", "query_sz_stock")

        sz_listing = HistoryService(self.db).get_history_list(
            stock_code="sz399001", page=1, limit=10
        )
        stock_listing = HistoryService(self.db).get_history_list(
            stock_code="399001", page=1, limit=10
        )
        self.assertEqual(sz_listing["total"], 1)
        self.assertEqual(
            {item["query_id"] for item in sz_listing["items"]},
            {"query_sz_index"},
        )
        self.assertEqual(stock_listing["total"], 1)
        self.assertEqual(
            {item["query_id"] for item in stock_listing["items"]},
            {"query_sz_stock"},
        )

        if delete_history_by_code is not None:
            response = delete_history_by_code("sz399001", db_manager=self.db)
            self.assertEqual(response.deleted, 1)
            remaining = HistoryService(self.db).get_history_list(
                stock_code="399001", page=1, limit=10
            )
            self.assertEqual(remaining["total"], 1)
            self.assertEqual(
                {item["query_id"] for item in remaining["items"]},
                {"query_sz_stock"},
            )

    def test_history_detail_displays_parser_canonical_for_legacy_index_record(self):
        """报告详情 meta 对旧 uppercase/alias 指数记录输出 parser canonical。"""
        if get_history_detail is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_result_with_code("SZ399300", "query_sz399300_upper")
        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(
                AnalysisHistory.query_id == "query_sz399300_upper"
            ).first()
            if row is None:
                self.fail("未找到保存的历史记录")

        report = get_history_detail(str(row.id), db_manager=self.db)
        self.assertEqual(report.meta.stock_code, "sh000300")
        self.assertEqual(report.meta.asset_type, "index")

    def test_history_list_displays_parser_canonical_for_legacy_index_records(self):
        """已登记指数旧记录（uppercase legacy / 显式 alias）的 API
        ``stock_code`` 输出 parser canonical（``sz399300``/``000300.CSI`` ->
        ``sh000300``），前端只做大小写折叠即可，无需前缀/后缀正则猜 canonical。"""
        self._save_result_with_code("SZ399300", "query_sz399300_upper")
        self._save_result_with_code("000300.CSI", "query_000300_csi")

        listing = HistoryService(self.db).get_history_list(page=1, limit=10)
        by_query = {item["query_id"]: item for item in listing["items"]}
        self.assertEqual(by_query["query_sz399300_upper"]["stock_code"], "sh000300")
        self.assertEqual(by_query["query_000300_csi"]["stock_code"], "sh000300")

    def test_sh300_uppercase_alias_filter_delete_and_stock_bar_count_real_sql(self):
        """sqlite ``IN`` 大小写敏感回归：``SZ399300``/``sz399300``/
        ``000300.CSI``/``sh000300`` 任一查询都命中全部显式形态旧记录（含
        uppercase alias 持久化记录），并与裸 ``000300`` 股票隔离。"""
        self._save_result_with_code("sh000300", "query_canonical")
        self._save_result_with_code("SZ399300", "query_uppercase_alias")
        self._save_result_with_code("000300.CSI", "query_dotted_alias")
        self._save_result_with_code("000300", "query_bare_stock")

        for code in ("sh000300", "sz399300", "SZ399300", "000300.CSI"):
            listing = HistoryService(self.db).get_history_list(
                stock_code=code, page=1, limit=10
            )
            self.assertEqual(listing["total"], 3)
            self.assertEqual(
                {item["query_id"] for item in listing["items"]},
                {"query_canonical", "query_uppercase_alias", "query_dotted_alias"},
            )

        stock_listing = HistoryService(self.db).get_history_list(
            stock_code="000300", page=1, limit=10
        )
        self.assertEqual(stock_listing["total"], 1)
        self.assertEqual(
            {item["query_id"] for item in stock_listing["items"]},
            {"query_bare_stock"},
        )

        if get_stock_bar is not None:
            stock_bar = get_stock_bar(
                start_date=None,
                end_date=None,
                limit=10,
                db_manager=self.db,
            )
            self.assertEqual(len(stock_bar.items), 2)
            index_item = next(
                item for item in stock_bar.items if item.asset_type == "index"
            )
            stock_item = next(
                item for item in stock_bar.items if item.asset_type == "stock"
            )
            self.assertEqual(index_item.stock_code, "sh000300")
            self.assertEqual(index_item.analysis_count, 3)
            self.assertEqual(stock_item.stock_code, "000300")
            self.assertEqual(stock_item.analysis_count, 1)

        if delete_history_by_code is not None:
            response = delete_history_by_code("SZ399300", db_manager=self.db)
            self.assertEqual(response.deleted, 3)
            remaining = HistoryService(self.db).get_history_list(
                stock_code="000300", page=1, limit=10
            )
            self.assertEqual(remaining["total"], 1)
            self.assertEqual(
                {item["query_id"] for item in remaining["items"]},
                {"query_bare_stock"},
            )

    def test_stock_bar_isolates_index_and_same_code_stock(self):
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_result_with_code("sh000016", "query_index")
        self._save_result_with_code("000016", "query_stock")

        stock_bar = get_stock_bar(
            start_date=None,
            end_date=None,
            limit=10,
            db_manager=self.db,
        )

        self.assertEqual(len(stock_bar.items), 2)
        by_code = {item.stock_code: item for item in stock_bar.items}
        self.assertIn("sh000016", by_code)
        self.assertIn("000016", by_code)
        self.assertEqual(by_code["sh000016"].analysis_count, 1)
        self.assertEqual(by_code["000016"].analysis_count, 1)
        self.assertEqual(by_code["sh000016"].asset_type, "index")
        self.assertEqual(by_code["000016"].asset_type, "stock")

    def test_stock_bar_merges_index_explicit_forms_and_counts_them(self):
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_result_with_code("sh000016", "query_canonical")
        self._save_result_with_code("SH000016", "query_upper")
        self._save_result_with_code("000016.SH", "query_alias")
        self._save_result_with_code("000016", "query_stock")

        stock_bar = get_stock_bar(
            start_date=None,
            end_date=None,
            limit=10,
            db_manager=self.db,
        )

        self.assertEqual(len(stock_bar.items), 2)
        index_item = next(
            item for item in stock_bar.items if item.asset_type == "index"
        )
        stock_item = next(
            item for item in stock_bar.items if item.asset_type == "stock"
        )
        self.assertEqual(index_item.analysis_count, 3)
        self.assertEqual(index_item.stock_code, "sh000016")
        self.assertEqual(stock_item.stock_code, "000016")
        self.assertEqual(stock_item.analysis_count, 1)

    def test_stock_bar_exposes_sz_index_canonical_row_with_independent_count(self):
        """``sz399001`` 在 stock-bar 以 canonical 单行展示，``analysis_count``
        只计自身记录，不与裸 ``399001`` 股票合并。"""
        if get_stock_bar is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_result_with_code("sz399001", "query_sz_index")
        self._save_result_with_code("399001", "query_sz_stock")

        stock_bar = get_stock_bar(
            start_date=None,
            end_date=None,
            limit=10,
            db_manager=self.db,
        )

        self.assertEqual(len(stock_bar.items), 2)
        by_code = {item.stock_code: item for item in stock_bar.items}
        self.assertIn("sz399001", by_code)
        self.assertIn("399001", by_code)
        self.assertEqual(by_code["sz399001"].analysis_count, 1)
        self.assertEqual(by_code["sz399001"].asset_type, "index")
        self.assertEqual(by_code["399001"].analysis_count, 1)
        self.assertEqual(by_code["399001"].asset_type, "stock")

    def test_delete_index_by_code_deletes_all_explicit_forms_only(self):
        if delete_history_by_code is None:
            self.skipTest("fastapi is not installed in this test environment")

        self._save_result_with_code("sh000016", "query_canonical")
        self._save_result_with_code("SH000016", "query_upper")
        self._save_result_with_code("000016.SH", "query_alias")
        self._save_result_with_code("000016", "query_stock")

        response = delete_history_by_code("sh000016", db_manager=self.db)
        self.assertEqual(response.deleted, 3)

        remaining = HistoryService(self.db).get_history_list(
            stock_code="000016", page=1, limit=10
        )
        self.assertEqual(remaining["total"], 1)
        self.assertEqual(
            {item["query_id"] for item in remaining["items"]},
            {"query_stock"},
        )

    def test_delete_index_with_no_records_returns_zero(self):
        if delete_history_by_code is None:
            self.skipTest("fastapi is not installed in this test environment")

        response = delete_history_by_code("sh000016", db_manager=self.db)
        self.assertEqual(response.deleted, 0)

    def test_history_list_exposes_parser_asset_type(self):
        self._save_result_with_code("sh000016", "query_index")
        self._save_result_with_code("000016", "query_stock")
        self._save_result_with_code("600519", "query_stock2")

        listing = HistoryService(self.db).get_history_list(page=1, limit=10)
        by_query = {item["query_id"]: item for item in listing["items"]}
        self.assertEqual(by_query["query_index"]["asset_type"], "index")
        self.assertEqual(by_query["query_stock"]["asset_type"], "stock")
        self.assertEqual(by_query["query_stock2"]["asset_type"], "stock")

    def test_history_list_omits_asset_type_for_market_review(self):
        self._save_result_with_code("MARKET", "query_market_review")

        listing = HistoryService(self.db).get_history_list(page=1, limit=10)
        by_query = {item["query_id"]: item for item in listing["items"]}
        self.assertTrue(by_query["query_market_review"]["asset_type"] is None)


class HistoryItemSchemaNegativeSentimentTest(unittest.TestCase):
    """Regression: HistoryItem / ReportSummary must accept out-of-range sentiment_score from DB rows."""

    @classmethod
    def setUpClass(cls) -> None:
        """Import schema classes once for all tests, skipping gracefully when deps are missing."""
        try:
            from api.v1.schemas.history import HistoryItem, ReportSummary  # type: ignore
        except ModuleNotFoundError:
            cls.HistoryItem = None
            cls.ReportSummary = None
        else:
            cls.HistoryItem = HistoryItem
            cls.ReportSummary = ReportSummary

    def test_negative_sentiment_score_does_not_raise(self) -> None:
        """Bug #942: sentiment_score=-22 in DB should not cause Pydantic ValidationError."""
        if self.HistoryItem is None:
            self.skipTest("fastapi / pydantic not installed in this test environment")

        item = self.HistoryItem(query_id="q1", stock_code="600519", sentiment_score=-22)
        self.assertEqual(item.sentiment_score, -22)

    def test_out_of_range_high_sentiment_score_does_not_raise(self) -> None:
        """HistoryItem should also accept scores above 100 from legacy data."""
        if self.HistoryItem is None:
            self.skipTest("fastapi / pydantic not installed in this test environment")

        item = self.HistoryItem(query_id="q2", stock_code="600519", sentiment_score=150)
        self.assertEqual(item.sentiment_score, 150)

    def test_none_sentiment_score_is_allowed(self) -> None:
        """HistoryItem.sentiment_score=None should still be valid (optional field)."""
        if self.HistoryItem is None:
            self.skipTest("fastapi / pydantic not installed in this test environment")

        item = self.HistoryItem(query_id="q3", stock_code="600519", sentiment_score=None)
        self.assertIsNone(item.sentiment_score)

    def test_report_summary_negative_sentiment_score_does_not_raise(self) -> None:
        """ReportSummary.sentiment_score should also accept negative values from legacy DB rows."""
        if self.ReportSummary is None:
            self.skipTest("fastapi / pydantic not installed in this test environment")

        summary = self.ReportSummary(sentiment_score=-22)
        self.assertEqual(summary.sentiment_score, -22)

    def test_report_summary_out_of_range_high_sentiment_score_does_not_raise(self) -> None:
        """ReportSummary.sentiment_score should also accept scores above 100 from legacy data."""
        if self.ReportSummary is None:
            self.skipTest("fastapi / pydantic not installed in this test environment")

        summary = self.ReportSummary(sentiment_score=150)
        self.assertEqual(summary.sentiment_score, 150)

    def test_report_summary_none_sentiment_score_is_allowed(self) -> None:
        """ReportSummary.sentiment_score=None should still be valid (optional field)."""
        if self.ReportSummary is None:
            self.skipTest("fastapi / pydantic not installed in this test environment")

        summary = self.ReportSummary(sentiment_score=None)
        self.assertIsNone(summary.sentiment_score)


if __name__ == "__main__":
    unittest.main()
