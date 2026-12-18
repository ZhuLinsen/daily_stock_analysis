# -*- coding: utf-8 -*-
"""Tests for prior-analysis memory prompt injection."""

from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from src.analysis_memory_prompt import build_analysis_memory_section
from src.analyzer import GeminiAnalyzer


class _FakeDb:
    def __init__(self, records):
        self.records = records
        self.kwargs = None

    def get_analysis_history(self, **kwargs):
        self.kwargs = kwargs
        return list(self.records[: kwargs.get("limit", len(self.records))])


def _record(**overrides):
    values = {
        "query_id": "q-old",
        "created_at": datetime(2026, 12, 16, 9, 30),
        "sentiment_score": 57,
        "operation_advice": "观望",
        "ideal_buy": 7.65,
        "stop_loss": 7.45,
        "take_profit": 7.95,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class AnalysisMemoryPromptTestCase(unittest.TestCase):
    def test_empty_history_returns_empty_text(self):
        self.assertEqual(build_analysis_memory_section("600519", db=_FakeDb([])), "")

    def test_zh_section_contains_structured_fields_only(self):
        db = _FakeDb([_record()])
        section = build_analysis_memory_section("000829", db=db, report_language="zh")

        self.assertIn("## 🧠 历史分析参考", section)
        self.assertIn("2026-12-16 | score=57 | advice=观望 | buy=7.65 | stop=7.45 | target=7.95", section)
        self.assertIn("不构成买卖依据", section)
        self.assertEqual(db.kwargs["days"], 30)
        self.assertEqual(db.kwargs["limit"], 3)

    def test_en_section_uses_english_header_and_rules(self):
        section = build_analysis_memory_section("AAPL", db=_FakeDb([_record(operation_advice="hold")]), report_language="en")

        self.assertIn("## 🧠 Prior Analysis Memory", section)
        self.assertIn("continuity context only", section)

    def test_excludes_current_query_and_caps_limit(self):
        records = [
            _record(query_id="q-current", created_at=datetime(2026, 12, 17)),
            _record(query_id="q-1", created_at=datetime(2026, 12, 16)),
            _record(query_id="q-2", created_at=datetime(2026, 12, 15)),
            _record(query_id="q-3", created_at=datetime(2026, 12, 14)),
            _record(query_id="q-4", created_at=datetime(2026, 12, 13)),
        ]
        db = _FakeDb(records)
        section = build_analysis_memory_section("000829", db=db, exclude_query_id="q-current")

        self.assertEqual(db.kwargs["limit"], 4)
        self.assertNotIn("2026-12-17", section)
        self.assertIn("2026-12-16", section)
        self.assertIn("2026-12-14", section)
        self.assertNotIn("2026-12-13", section)

    def test_lookup_error_is_non_blocking_for_analysis(self):
        class BrokenDb:
            def get_analysis_history(self, **kwargs):
                raise RuntimeError("db down")

        self.assertEqual(build_analysis_memory_section("600519", db=BrokenDb()), "")

    def test_analyzer_prompt_injects_memory_section(self):
        with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
            analyzer = GeminiAnalyzer(use_legacy_default_prompt=True)
        context = {
            "code": "000829",
            "stock_name": "天音控股",
            "date": "2026-12-17",
            "today": {"close": 7.5},
            "yesterday": {"close": 7.6},
        }
        section = build_analysis_memory_section("000829", db=_FakeDb([_record()]))
        prompt = analyzer._format_prompt(
            context,
            "天音控股",
            report_language="zh",
            analysis_memory_section=section,
        )

        self.assertIn("## 🧠 历史分析参考", prompt)
        self.assertLess(prompt.index("历史分析参考"), prompt.index("## 📈 技术面数据"))


if __name__ == "__main__":
    unittest.main()
