# -*- coding: utf-8 -*-
"""
Tests for ToolRegistry, ToolDefinition, ToolParameter, and SkillManager.

Covers:
- Tool registration, lookup, listing, and removal
- Multi-provider schema generation (Gemini / OpenAI / Anthropic)
- Tool execution and error handling
- @tool decorator with type-hint inference
- SkillManager registration, activation, and prompt generation
"""

import unittest
import sys
import os
import json
from pathlib import Path
from unittest.mock import MagicMock, patch


sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.agent.tools.registry import (
    ToolRegistry,
    ToolDefinition,
    ToolParameter,
    ToolPolicy,
    _infer_parameters,
)
from src.agent.skills.base import Skill, SkillManager


def _builtin_strategy_names() -> set[str]:
    strategies_dir = Path(__file__).resolve().parent.parent / "strategies"
    return {path.stem for path in strategies_dir.glob("*.yaml")}


# ============================================================
# Helpers
# ============================================================

def _make_tool(name: str = "test_tool", category: str = "data") -> ToolDefinition:
    """Create a simple ToolDefinition for testing."""
    return ToolDefinition(
        name=name,
        description=f"Test tool: {name}",
        parameters=[
            ToolParameter(name="stock_code", type="string", description="Stock code", required=True),
            ToolParameter(name="days", type="integer", description="Number of days", required=False, default=30),
        ],
        handler=lambda stock_code, days=30: {"code": stock_code, "days": days},
        category=category,
    )


def _make_skill(name: str = "test_skill", enabled: bool = True) -> Skill:
    """Create a simple Skill for testing."""
    return Skill(
        name=name,
        display_name=f"Test Skill ({name})",
        description=f"Test description for {name}",
        instructions=f"Instructions for {name}",
        required_tools=["get_realtime_quote"],
        enabled=enabled,
    )


# ============================================================
# ToolRegistry Tests
# ============================================================

class TestToolRegistry(unittest.TestCase):
    """Test ToolRegistry core operations."""

    def setUp(self):
        self.registry = ToolRegistry()

    def test_register_and_get(self):
        tool = _make_tool("alpha")
        self.registry.register(tool)
        self.assertIn("alpha", self.registry)
        self.assertEqual(self.registry.get("alpha"), tool)

    def test_register_overwrite(self):
        tool1 = _make_tool("dup")
        tool2 = _make_tool("dup")
        tool2.description = "overwritten"
        self.registry.register(tool1)
        self.registry.register(tool2)
        self.assertEqual(self.registry.get("dup").description, "overwritten")

    def test_unregister(self):
        tool = _make_tool("removable")
        self.registry.register(tool)
        self.assertIn("removable", self.registry)
        self.registry.unregister("removable")
        self.assertNotIn("removable", self.registry)

    def test_unregister_nonexistent(self):
        # Should not raise
        self.registry.unregister("ghost")

    def test_get_nonexistent(self):
        self.assertIsNone(self.registry.get("nonexistent"))

    def test_list_tools(self):
        self.registry.register(_make_tool("a", category="data"))
        self.registry.register(_make_tool("b", category="search"))
        self.registry.register(_make_tool("c", category="data"))
        self.assertEqual(len(self.registry.list_tools()), 3)
        self.assertEqual(len(self.registry.list_tools(category="data")), 2)
        self.assertEqual(len(self.registry.list_tools(category="search")), 1)

    def test_list_names(self):
        self.registry.register(_make_tool("x"))
        self.registry.register(_make_tool("y"))
        names = self.registry.list_names()
        self.assertIn("x", names)
        self.assertIn("y", names)

    def test_len_and_contains(self):
        self.assertEqual(len(self.registry), 0)
        self.registry.register(_make_tool("t"))
        self.assertEqual(len(self.registry), 1)
        self.assertTrue("t" in self.registry)
        self.assertFalse("z" in self.registry)

    def test_execute_success(self):
        tool = _make_tool("exec_test")
        self.registry.register(tool)
        result = self.registry.execute("exec_test", stock_code="600519", days=10)
        self.assertEqual(result, {"code": "600519", "days": 10})

    def test_resolve_does_not_accept_default_colon_namespaced_tool_name(self):
        tool = _make_tool("exec_test")
        self.registry.register(tool)

        self.assertIsNone(self.registry.resolve("default_api:exec_test"))
        with self.assertRaises(KeyError):
            self.registry.execute("default_api:exec_test", stock_code="600519", days=10)

    def test_resolve_does_not_accept_dotted_suffix_tool_name(self):
        tool = _make_tool("exec_test")
        self.registry.register(tool)

        self.assertIsNone(self.registry.resolve("gemini_api.exec_test"))
        with self.assertRaises(KeyError):
            self.registry.execute("gemini_api.exec_test", stock_code="600519", days=10)

    def test_resolve_does_not_accept_non_default_colon_namespace(self):
        tool = _make_tool("exec_test")
        self.registry.register(tool)

        self.assertIsNone(self.registry.resolve("gemini_api:exec_test"))
        with self.assertRaises(KeyError):
            self.registry.execute("gemini_api:exec_test", stock_code="600519", days=10)

    def test_execute_default_param(self):
        tool = _make_tool("default_test")
        self.registry.register(tool)
        result = self.registry.execute("default_test", stock_code="600519")
        self.assertEqual(result["days"], 30)

    def test_execute_not_found(self):
        with self.assertRaises(KeyError):
            self.registry.execute("not_exist", stock_code="600519")

    def test_execute_handler_error(self):
        def bad_handler(**kwargs):
            raise ValueError("boom")

        tool = ToolDefinition(
            name="bad_tool",
            description="Fails",
            parameters=[],
            handler=bad_handler,
        )
        self.registry.register(tool)
        with self.assertRaises(ValueError):
            self.registry.execute("bad_tool")


# ============================================================
# Schema generation tests
# ============================================================

class TestToolDefinitionSchemas(unittest.TestCase):
    """Test schema generation (OpenAI format used by litellm for all providers)."""

    def setUp(self):
        self.tool = _make_tool("quote_tool")

    def test_openai_tool(self):
        oai = self.tool.to_openai_tool()
        self.assertEqual(oai["type"], "function")
        func = oai["function"]
        self.assertEqual(func["name"], "quote_tool")
        schema = func["parameters"]
        self.assertEqual(schema["type"], "object")
        self.assertIn("stock_code", schema["properties"])
        self.assertIn("stock_code", schema["required"])
        self.assertNotIn("days", schema["required"])

    def test_enum_parameter(self):
        tool = ToolDefinition(
            name="enum_tool",
            description="Test enum",
            parameters=[
                ToolParameter(
                    name="direction",
                    type="string",
                    description="Direction",
                    enum=["buy", "sell", "hold"],
                ),
            ],
            handler=lambda direction: direction,
        )
        oai = tool.to_openai_tool()
        self.assertEqual(oai["function"]["parameters"]["properties"]["direction"]["enum"], ["buy", "sell", "hold"])

    def test_registry_bulk_schemas(self):
        reg = ToolRegistry()
        reg.register(_make_tool("t1"))
        reg.register(_make_tool("t2"))
        self.assertEqual(len(reg.to_openai_tools()), 2)

    def test_policy_does_not_change_openai_tool_shape(self):
        plain = _make_tool("quote_tool")
        with_policy = ToolDefinition(
            name=plain.name,
            description=plain.description,
            parameters=plain.parameters,
            handler=plain.handler,
            category=plain.category,
            policy=ToolPolicy.declared(
                read_only=True,
                side_effects=["network_read"],
                permissions=["market_data:read"],
            ),
        )

        self.assertEqual(with_policy.to_openai_tool(), plain.to_openai_tool())
        encoded = json.dumps(with_policy.to_openai_tool())
        self.assertNotIn("policy", encoded)
        self.assertNotIn("permissions", encoded)


# ============================================================
# @tool decorator / _infer_parameters tests
# ============================================================

class TestInferParameters(unittest.TestCase):
    """Test _infer_parameters from type hints."""

    def test_basic_types(self):
        def my_func(code: str, count: int, ratio: float, flag: bool):
            pass

        params = _infer_parameters(my_func)
        self.assertEqual(len(params), 4)
        type_map = {p.name: p.type for p in params}
        self.assertEqual(type_map["code"], "string")
        self.assertEqual(type_map["count"], "integer")
        self.assertEqual(type_map["ratio"], "number")
        self.assertEqual(type_map["flag"], "boolean")

    def test_default_values(self):
        def my_func(code: str, days: int = 30):
            pass

        params = _infer_parameters(my_func)
        code_p = next(p for p in params if p.name == "code")
        days_p = next(p for p in params if p.name == "days")
        self.assertTrue(code_p.required)
        self.assertFalse(days_p.required)
        self.assertEqual(days_p.default, 30)

    def test_list_type(self):
        from typing import List

        def my_func(items: List[str]):
            pass

        params = _infer_parameters(my_func)
        self.assertEqual(params[0].type, "array")

    def test_dict_type(self):
        from typing import Dict

        def my_func(data: Dict[str, int]):
            pass

        params = _infer_parameters(my_func)
        self.assertEqual(params[0].type, "object")

    def test_skip_self(self):
        def my_func(self, code: str):
            pass

        params = _infer_parameters(my_func)
        self.assertEqual(len(params), 1)
        self.assertEqual(params[0].name, "code")


# ============================================================
# SkillManager Tests
# ============================================================

class TestSkillManager(unittest.TestCase):
    """Test SkillManager operations."""

    def setUp(self):
        self.manager = SkillManager()

    def test_register_and_get(self):
        skill = _make_skill("s1")
        self.manager.register(skill)
        self.assertEqual(self.manager.get("s1"), skill)

    def test_get_nonexistent(self):
        self.assertIsNone(self.manager.get("ghost"))

    def test_list_skills(self):
        self.manager.register(_make_skill("a"))
        self.manager.register(_make_skill("b"))
        self.assertEqual(len(self.manager.list_skills()), 2)

    def test_list_active_skills(self):
        self.manager.register(_make_skill("a", enabled=True))
        self.manager.register(_make_skill("b", enabled=False))
        active = self.manager.list_active_skills()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].name, "a")

    def test_activate_specific(self):
        self.manager.register(_make_skill("x", enabled=True))
        self.manager.register(_make_skill("y", enabled=True))
        self.manager.register(_make_skill("z", enabled=True))
        self.manager.activate(["y"])
        active_names = [s.name for s in self.manager.list_active_skills()]
        self.assertIn("y", active_names)
        self.assertNotIn("x", active_names)
        self.assertNotIn("z", active_names)

    def test_activate_all(self):
        self.manager.register(_make_skill("a", enabled=False))
        self.manager.register(_make_skill("b", enabled=False))
        self.manager.activate(["all"])
        self.assertEqual(len(self.manager.list_active_skills()), 2)

    def test_get_skill_instructions_empty(self):
        self.assertEqual(self.manager.get_skill_instructions(), "")

    def test_get_skill_instructions_content(self):
        self.manager.register(_make_skill("demo"))
        instructions = self.manager.get_skill_instructions()
        self.assertIn("Test Skill (demo)", instructions)
        self.assertIn("Instructions for demo", instructions)
        self.assertIn("技能 1:", instructions)

    def test_get_required_tools(self):
        s1 = _make_skill("s1")
        s1.required_tools = ["tool_a", "tool_b"]
        s2 = _make_skill("s2")
        s2.required_tools = ["tool_b", "tool_c"]
        self.manager.register(s1)
        self.manager.register(s2)
        required = set(self.manager.get_required_tools())
        self.assertEqual(required, {"tool_a", "tool_b", "tool_c"})

    def test_get_required_tools_respects_enabled(self):
        s1 = _make_skill("s1", enabled=True)
        s1.required_tools = ["tool_a"]
        s2 = _make_skill("s2", enabled=False)
        s2.required_tools = ["tool_b"]
        self.manager.register(s1)
        self.manager.register(s2)
        required = self.manager.get_required_tools()
        self.assertIn("tool_a", required)
        self.assertNotIn("tool_b", required)

    def test_get_required_tools_ignores_allowed_tools_metadata(self):
        s1 = _make_skill("s1", enabled=True)
        s1.required_tools = ["tool_a"]
        s1.allowed_tools = ["Read", "Grep"]
        self.manager.register(s1)

        required = self.manager.get_required_tools()
        self.assertEqual(required, ["tool_a"])


# ============================================================
# Built-in skills import test
# ============================================================

class TestBuiltinSkills(unittest.TestCase):
    """Verify all built-in strategies load from YAML and have correct structure."""

    def test_load_all_builtin_strategies(self):
        """Load strategies from YAML files in strategies/ directory."""
        from src.agent.skills.base import SkillManager

        manager = SkillManager()
        expected = _builtin_strategy_names()
        count = manager.load_builtin_strategies()
        self.assertEqual(count, len(expected), "Should load all built-in strategies from YAML")

        skills = manager.list_skills()
        names = set()
        for skill in skills:
            self.assertIsInstance(skill, Skill)
            self.assertTrue(len(skill.name) > 0)
            self.assertTrue(len(skill.display_name) > 0)
            self.assertTrue(len(skill.instructions) > 0)
            self.assertIsInstance(skill.required_tools, list)
            self.assertEqual(skill.source, "builtin")
            names.add(skill.name)

        # All names should be unique
        self.assertEqual(len(names), len(expected))

        # Verify all strategy names from YAML are loaded
        self.assertEqual(names, expected)


# ============================================================
# Built-in tools import test
# ============================================================

class TestBuiltinToolDefinitions(unittest.TestCase):
    """Verify all tool definitions can be imported and are valid."""

    def test_import_data_tools(self):
        from src.agent.tools.data_tools import ALL_DATA_TOOLS
        self.assertGreater(len(ALL_DATA_TOOLS), 0, "ALL_DATA_TOOLS must not be empty")
        for td in ALL_DATA_TOOLS:
            self.assertIsInstance(td, ToolDefinition)
            self.assertTrue(len(td.name) > 0)
            self.assertEqual(td.category, "data")

    def test_import_analysis_tools(self):
        from src.agent.tools.analysis_tools import ALL_ANALYSIS_TOOLS
        self.assertGreater(len(ALL_ANALYSIS_TOOLS), 0, "ALL_ANALYSIS_TOOLS must not be empty")
        for td in ALL_ANALYSIS_TOOLS:
            self.assertIsInstance(td, ToolDefinition)
            self.assertEqual(td.category, "analysis")

    def test_import_search_tools(self):
        from src.agent.tools.search_tools import ALL_SEARCH_TOOLS
        self.assertGreater(len(ALL_SEARCH_TOOLS), 0, "ALL_SEARCH_TOOLS must not be empty")
        for td in ALL_SEARCH_TOOLS:
            self.assertIsInstance(td, ToolDefinition)
            self.assertEqual(td.category, "search")

    def test_import_market_tools(self):
        from src.agent.tools.market_tools import ALL_MARKET_TOOLS
        self.assertGreater(len(ALL_MARKET_TOOLS), 0, "ALL_MARKET_TOOLS must not be empty")
        for td in ALL_MARKET_TOOLS:
            self.assertIsInstance(td, ToolDefinition)
            self.assertEqual(td.category, "market")

    def test_import_backtest_tools(self):
        from src.agent.tools.backtest_tools import ALL_BACKTEST_TOOLS

        self.assertGreater(len(ALL_BACKTEST_TOOLS), 0, "ALL_BACKTEST_TOOLS must not be empty")
        names = {td.name for td in ALL_BACKTEST_TOOLS}
        self.assertIn("get_skill_backtest_summary", names)
        self.assertIn("get_strategy_backtest_summary", names)
        self.assertIn("get_stock_backtest_summary", names)
        for td in ALL_BACKTEST_TOOLS:
            self.assertIsInstance(td, ToolDefinition)
            self.assertEqual(td.category, "data")

    def test_skill_backtest_tool_reports_specific_skill_as_unsupported_until_persisted(self):
        from src.agent.tools.backtest_tools import _handle_get_skill_backtest_summary

        svc = MagicMock()
        svc.get_skill_summary.return_value = None

        with patch("src.agent.tools.backtest_tools._get_backtest_service", return_value=svc):
            payload = _handle_get_skill_backtest_summary(skill_id="bull_trend", eval_window_days=20)

        svc.get_skill_summary.assert_called_once_with("bull_trend", eval_window_days=20)
        self.assertEqual(payload["skill_id"], "bull_trend")
        self.assertFalse(payload["supported"])
        self.assertIn("not available", payload["info"])

    def test_skill_backtest_tool_requires_skill_id(self):
        from src.agent.tools.backtest_tools import (
            _handle_get_skill_backtest_summary,
            get_skill_backtest_summary_tool,
        )

        payload = _handle_get_skill_backtest_summary(skill_id="")
        schema = get_skill_backtest_summary_tool.to_openai_tool()["function"]["parameters"]

        self.assertEqual(
            payload,
            {
                "supported": False,
                "error": "skill_id is required. Use get_strategy_backtest_summary for overall metrics.",
            },
        )
        self.assertIn("skill_id", schema["required"])

    def test_skill_backtest_tool_success_payload_keeps_normalized_metrics_and_pct_aliases(self):
        from src.agent.tools.backtest_tools import _handle_get_skill_backtest_summary

        svc = MagicMock()
        svc.get_skill_summary.return_value = {
            "scope": "skill",
            "eval_window_days": 20,
            "total_evaluations": 7,
            "completed_count": 6,
            "win_rate": 0.64,
            "direction_accuracy": 0.71,
            "avg_return": 0.083,
            "win_rate_pct": 64.0,
            "direction_accuracy_pct": 71.0,
            "avg_stock_return_pct": 6.8,
            "avg_simulated_return_pct": 8.3,
            "computed_at": "2026-03-20T07:00:00+00:00",
        }

        with patch("src.agent.tools.backtest_tools._get_backtest_service", return_value=svc):
            payload = _handle_get_skill_backtest_summary(skill_id="bull_trend", eval_window_days=20)

        self.assertEqual(
            payload,
            {
                "scope": "skill",
                "skill_id": "bull_trend",
                "supported": True,
                "eval_window_days": 20,
                "total_evaluations": 7,
                "completed_count": 6,
                "win_rate": 0.64,
                "direction_accuracy": 0.71,
                "avg_return": 0.083,
                "win_rate_pct": 64.0,
                "direction_accuracy_pct": 71.0,
                "avg_stock_return_pct": 6.8,
                "avg_simulated_return_pct": 8.3,
                "computed_at": "2026-03-20T07:00:00+00:00",
            },
        )

    def test_backtest_tool_errors_do_not_expose_raw_exception_text(self):
        from src.agent.tools.backtest_tools import _handle_get_skill_backtest_summary, _handle_get_stock_backtest_summary

        svc = MagicMock()
        svc.get_skill_summary.side_effect = RuntimeError("db path: /tmp/secret.db")
        svc.get_summary.side_effect = RuntimeError("db path: /tmp/secret.db")

        with patch("src.agent.tools.backtest_tools._get_backtest_service", return_value=svc):
            skill_payload = _handle_get_skill_backtest_summary(skill_id="bull_trend")
            stock_payload = _handle_get_stock_backtest_summary(stock_code="600519")

        self.assertEqual(skill_payload, {"error": "Failed to retrieve backtest summary."})
        self.assertEqual(stock_payload, {"error": "Failed to retrieve backtest data."})

    def test_all_tools_have_valid_schemas(self):
        """All tools should generate valid OpenAI-format schemas (used by litellm)."""
        from src.agent.tools.data_tools import ALL_DATA_TOOLS
        from src.agent.tools.analysis_tools import ALL_ANALYSIS_TOOLS
        from src.agent.tools.search_tools import ALL_SEARCH_TOOLS
        from src.agent.tools.market_tools import ALL_MARKET_TOOLS
        from src.agent.tools.backtest_tools import ALL_BACKTEST_TOOLS

        all_tools = ALL_DATA_TOOLS + ALL_ANALYSIS_TOOLS + ALL_SEARCH_TOOLS + ALL_MARKET_TOOLS + ALL_BACKTEST_TOOLS
        for td in all_tools:
            oai = td.to_openai_tool()
            self.assertEqual(oai["type"], "function")
            self.assertIn("parameters", oai["function"])


if __name__ == '__main__':
    unittest.main()


# ============================================================
# YAML strategy loading tests
# ============================================================

class TestYAMLStrategyLoading(unittest.TestCase):
    """Test loading strategies from YAML files."""

    def test_load_single_yaml(self):
        """Load a single strategy from a YAML file."""
        import tempfile, os
        from src.agent.skills.base import load_skill_from_yaml, Skill

        yaml_content = """
name: test_yaml_strategy
display_name: 测试YAML策略
description: 一个用于测试的策略
category: trend
core_rules: [1, 3]
required_tools:
  - analyze_trend
  - get_daily_history
instructions: |
  **测试策略**

  这是一个用自然语言编写的测试策略。
  判断标准：当 MA5 > MA10 时买入。
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False, encoding='utf-8') as f:
            f.write(yaml_content)
            tmp_path = f.name

        try:
            skill = load_skill_from_yaml(tmp_path)
            self.assertIsInstance(skill, Skill)
            self.assertEqual(skill.name, "test_yaml_strategy")
            self.assertEqual(skill.display_name, "测试YAML策略")
            self.assertEqual(skill.category, "trend")
            self.assertEqual(skill.core_rules, [1, 3])
            self.assertEqual(skill.required_tools, ["analyze_trend", "get_daily_history"])
            self.assertIn("自然语言", skill.instructions)
            self.assertFalse(skill.enabled)
        finally:
            os.unlink(tmp_path)

    def test_load_minimal_yaml(self):
        """Load a strategy with only required fields."""
        import tempfile, os
        from src.agent.skills.base import load_skill_from_yaml

        yaml_content = """
name: minimal
display_name: 最简策略
description: 最简描述
instructions: 用自然语言描述的策略内容
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False, encoding='utf-8') as f:
            f.write(yaml_content)
            tmp_path = f.name

        try:
            skill = load_skill_from_yaml(tmp_path)
            self.assertEqual(skill.name, "minimal")
            self.assertEqual(skill.category, "trend")  # default
            self.assertEqual(skill.core_rules, [])
            self.assertEqual(skill.required_tools, [])
        finally:
            os.unlink(tmp_path)

    def test_load_yaml_metadata_fields(self):
        """YAML metadata should populate aliases/default flags/router tags."""
        import tempfile, os
        from src.agent.skills.base import load_skill_from_yaml

        yaml_content = """
name: metadata_skill
display_name: 元数据技能
description: 带有默认元数据的技能
aliases: [别名一, 别名二]
default_active: true
default_router: true
default_priority: 15
market_regimes: [trending_up, volatile]
instructions: |
  这是一个测试技能。
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False, encoding='utf-8') as f:
            f.write(yaml_content)
            tmp_path = f.name

        try:
            skill = load_skill_from_yaml(tmp_path)
            self.assertEqual(skill.aliases, ["别名一", "别名二"])
            self.assertTrue(skill.default_active)
            self.assertTrue(skill.default_router)
            self.assertEqual(skill.default_priority, 15)
            self.assertEqual(skill.market_regimes, ["trending_up", "volatile"])
        finally:
            os.unlink(tmp_path)

    def test_load_yaml_missing_required_fields(self):
        """YAML missing required fields should raise ValueError."""
        import tempfile, os
        from src.agent.skills.base import load_skill_from_yaml

        yaml_content = """
name: incomplete
display_name: 不完整
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False, encoding='utf-8') as f:
            f.write(yaml_content)
            tmp_path = f.name

        try:
            with self.assertRaises(ValueError):
                load_skill_from_yaml(tmp_path)
        finally:
            os.unlink(tmp_path)

    def test_load_nonexistent_file(self):
        """Loading a nonexistent file should raise FileNotFoundError."""
        from src.agent.skills.base import load_skill_from_yaml
        with self.assertRaises(FileNotFoundError):
            load_skill_from_yaml("/nonexistent/path.yaml")

    def test_load_directory(self):
        """Load all strategies from a directory."""
        import tempfile, os
        from src.agent.skills.base import load_skills_from_directory

        tmpdir = tempfile.mkdtemp()
        try:
            # Create two valid YAML files
            for i, name in enumerate(["strategy_a", "strategy_b"]):
                with open(os.path.join(tmpdir, f"{name}.yaml"), 'w', encoding='utf-8') as f:
                    f.write(f"""
name: {name}
display_name: 策略{chr(65 + i)}
description: 描述{chr(65 + i)}
instructions: 自然语言策略描述 {name}
""")

            # Create an invalid YAML file (should be skipped)
            with open(os.path.join(tmpdir, "bad.yaml"), 'w', encoding='utf-8') as f:
                f.write("name: bad\n")  # missing required fields

            # A non-YAML file should be ignored
            with open(os.path.join(tmpdir, "ignore.txt"), 'w') as f:
                f.write("not a strategy")

            skills = load_skills_from_directory(tmpdir)
            # Only 2 valid strategies (bad.yaml skipped, ignore.txt ignored)
            self.assertEqual(len(skills), 2)
            names = {s.name for s in skills}
            self.assertEqual(names, {"strategy_a", "strategy_b"})
        finally:
            import shutil
            shutil.rmtree(tmpdir)

    def test_load_skill_bundle_markdown(self):
        """Load a Claude/Codex-style SKILL.md bundle."""
        import shutil
        import tempfile

        from src.agent.skills.base import load_skill_from_markdown

        tmpdir = Path(tempfile.mkdtemp())
        try:
            skill_dir = tmpdir / "explain-code"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                """---
name: explain-code
description: Explain code with diagrams
allowed-tools: Read, Grep
required-tools: analyze_trend, get_daily_history
context: fork
agent: explorer
---
When explaining code, always include an ASCII diagram.
""",
                encoding="utf-8",
            )
            skill = load_skill_from_markdown(skill_dir / "SKILL.md")
            self.assertEqual(skill.name, "explain-code")
            self.assertEqual(skill.description, "Explain code with diagrams")
            self.assertEqual(skill.allowed_tools, ["Read", "Grep"])
            self.assertEqual(skill.required_tools, ["analyze_trend", "get_daily_history"])
            self.assertEqual(skill.execution_context, "fork")
            self.assertEqual(skill.subagent_type, "explorer")
            self.assertEqual(skill.bundle_dir, str(skill_dir))
        finally:
            shutil.rmtree(tmpdir)

    def test_load_skill_bundle_metadata_defaults(self):
        """SKILL.md frontmatter should populate metadata-driven default fields."""
        import shutil
        import tempfile

        from src.agent.skills.base import load_skill_from_markdown

        tmpdir = Path(tempfile.mkdtemp())
        try:
            skill_dir = tmpdir / "rotation-scout"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                """---
name: rotation-scout
description: Track sector rotation leaders
aliases: [轮动, 龙头侦察]
default-active: true
default-router: true
default-priority: 12
market-regimes: [sector_hot]
---
Track hot sectors and leading stocks.
""",
                encoding="utf-8",
            )
            skill = load_skill_from_markdown(skill_dir / "SKILL.md")
            self.assertEqual(skill.aliases, ["轮动", "龙头侦察"])
            self.assertTrue(skill.default_active)
            self.assertTrue(skill.default_router)
            self.assertEqual(skill.default_priority, 12)
            self.assertEqual(skill.market_regimes, ["sector_hot"])
        finally:
            shutil.rmtree(tmpdir)

    def test_load_skill_bundle_defaults_name_and_description(self):
        """SKILL.md should default name to directory and description to first paragraph."""
        import shutil
        import tempfile

        from src.agent.skills.base import load_skill_from_markdown

        tmpdir = Path(tempfile.mkdtemp())
        try:
            skill_dir = tmpdir / "api-conventions"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                """---
allowed-tools: Read
---
API design patterns for this codebase.

Use RESTful naming and consistent validation.
""",
                encoding="utf-8",
            )
            skill = load_skill_from_markdown(skill_dir / "SKILL.md")
            self.assertEqual(skill.name, "api-conventions")
            self.assertEqual(skill.description, "API design patterns for this codebase.")
            self.assertEqual(skill.display_name, "api-conventions")
        finally:
            shutil.rmtree(tmpdir)

    def test_custom_overrides_builtin(self):
        """Custom strategy with same name should override built-in."""
        import tempfile, os
        from src.agent.skills.base import SkillManager

        manager = SkillManager()
        manager.load_builtin_strategies()

        # Verify dragon_head exists as builtin
        original = manager.get("dragon_head")
        self.assertIsNotNone(original)
        self.assertEqual(original.source, "builtin")

        # Create a custom directory with an overriding strategy
        tmpdir = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmpdir, "dragon_head.yaml"), 'w', encoding='utf-8') as f:
                f.write("""
name: dragon_head
display_name: 自定义龙头策略
description: 我自己的龙头策略
instructions: 按照我的规则分析龙头股
""")
            manager.load_custom_strategies(tmpdir)

            overridden = manager.get("dragon_head")
            self.assertEqual(overridden.display_name, "自定义龙头策略")
            self.assertIn(tmpdir, overridden.source)
        finally:
            import shutil
            shutil.rmtree(tmpdir)

    def test_builtin_strategies_have_source_field(self):
        """All built-in strategies should have source='builtin'."""
        from src.agent.skills.base import SkillManager

        manager = SkillManager()
        manager.load_builtin_strategies()
        for skill in manager.list_skills():
            self.assertEqual(skill.source, "builtin",
                             f"Strategy {skill.name} should have source='builtin'")


class TestSkillDefaultResolution(unittest.TestCase):
    """Test metadata-driven default skill resolution helpers."""

    def test_default_helpers_follow_metadata(self):
        from src.agent.skills.defaults import (
            get_default_active_skill_ids,
            get_default_router_skill_ids,
            get_primary_default_skill_id,
            get_regime_skill_ids,
        )

        skills = [
            Skill(name="gamma", display_name="Gamma", description="g", instructions="i", default_priority=30),
            Skill(name="alpha", display_name="Alpha", description="a", instructions="i", default_active=True, default_router=True, default_priority=10, market_regimes=["trending_up"]),
            Skill(name="beta", display_name="Beta", description="b", instructions="i", default_active=True, default_priority=20, market_regimes=["volatile"]),
        ]

        self.assertEqual(get_default_active_skill_ids(skills), ["alpha"])
        self.assertEqual(get_default_router_skill_ids(skills), ["alpha"])
        self.assertEqual(get_primary_default_skill_id(skills), "alpha")
        self.assertEqual(get_regime_skill_ids("volatile", skills), ["beta"])

    def test_default_helpers_fall_back_to_sorted_user_invocable_skills(self):
        from src.agent.skills.defaults import (
            get_default_active_skill_ids,
            get_default_router_skill_ids,
            get_primary_default_skill_id,
        )

        skills = [
            Skill(name="zeta", display_name="Zeta", description="z", instructions="i", default_priority=80),
            Skill(name="eta", display_name="Eta", description="e", instructions="i", default_priority=20),
        ]

        self.assertEqual(get_default_active_skill_ids(skills), ["eta"])
        self.assertEqual(get_default_router_skill_ids(skills), ["eta"])
        self.assertEqual(get_primary_default_skill_id(skills), "eta")


class TestSkillAgent(unittest.TestCase):
    def test_skill_agent_uses_required_tools_only(self):
        from src.agent.skills.skill_agent import SkillAgent

        skill = Skill(
            name="bundle_skill",
            display_name="Bundle Skill",
            description="desc",
            instructions="do work",
            required_tools=["analyze_trend"],
            allowed_tools=["Read", "Grep"],
        )

        with patch("src.agent.factory.get_skill_manager") as mock_get_skill_manager:
            mock_get_skill_manager.return_value.get.return_value = skill
            agent = SkillAgent(skill_id="bundle_skill", tool_registry=MagicMock(), llm_adapter=MagicMock())

        self.assertEqual(agent.tool_names, ["analyze_trend"])

    def test_skill_agent_empty_required_tools_uses_safe_readonly_defaults(self):
        from src.agent.factory import get_tool_registry
        from src.agent.skills.skill_agent import DEFAULT_SKILL_TOOL_NAMES, SkillAgent

        registry = get_tool_registry()
        empty_skill = Skill(
            name="minimal_custom",
            display_name="Minimal Custom",
            description="desc",
            instructions="evaluate stock",
            required_tools=[],
        )

        with patch("src.agent.factory.get_skill_manager") as mock_get_skill_manager:
            mock_get_skill_manager.return_value.get.return_value = empty_skill
            agent_empty = SkillAgent(
                skill_id="minimal_custom",
                tool_registry=registry,
                llm_adapter=MagicMock(),
            )
            mock_get_skill_manager.return_value.get.return_value = None
            agent_missing = SkillAgent(
                skill_id="missing_skill",
                tool_registry=registry,
                llm_adapter=MagicMock(),
            )

        self.assertIsNotNone(agent_empty.tool_names)
        self.assertEqual(agent_empty.tool_names, list(DEFAULT_SKILL_TOOL_NAMES))
        self.assertEqual(agent_missing.tool_names, list(DEFAULT_SKILL_TOOL_NAMES))

        filtered = agent_empty._filtered_registry()
        filtered_names = set(filtered.list_names())
        self.assertEqual(filtered_names, set(DEFAULT_SKILL_TOOL_NAMES))
        for tool_name in filtered_names:
            tool_def = registry.get(tool_name)
            self.assertIsNotNone(tool_def, f"Default skill tool '{tool_name}' missing in registry")
            self.assertTrue(tool_def.policy.read_only, f"Default skill tool '{tool_name}' must be read-only")
            self.assertFalse(tool_name.startswith("fxmacrodata_"))

    def test_builtin_strategies_declare_all_mentioned_tools_and_valid_regimes(self):
        import re

        from src.agent.factory import get_tool_registry
        from src.agent.skills.base import _BUILTIN_SKILLS_DIR, load_skills_from_directory

        registry = get_tool_registry()
        registered_tools = set(registry.list_names())
        valid_regimes = {"trending_up", "trending_down", "sideways", "volatile", "sector_hot"}

        skills = load_skills_from_directory(_BUILTIN_SKILLS_DIR)
        self.assertGreaterEqual(len(skills), 20)

        for skill in skills:
            with self.subTest(skill=skill.name):
                unknown_tools = [t for t in skill.required_tools if t not in registered_tools]
                self.assertEqual(
                    unknown_tools,
                    [],
                    f"Skill '{skill.name}' declares unregistered required_tools: {unknown_tools}",
                )
                mentioned_tools = sorted(
                    t
                    for t in registered_tools
                    if re.search(rf"\b{re.escape(t)}\b", skill.instructions)
                )
                missing_tools = [t for t in mentioned_tools if t not in skill.required_tools]
                self.assertEqual(
                    missing_tools,
                    [],
                    f"Skill '{skill.name}' mentions tools in instructions missing from required_tools: {missing_tools}",
                )
                self.assertTrue(
                    skill.market_regimes,
                    f"Built-in skill '{skill.name}' should declare market_regimes",
                )
                invalid_regimes = [r for r in skill.market_regimes if r not in valid_regimes]
                self.assertEqual(
                    invalid_regimes,
                    [],
                    f"Skill '{skill.name}' has unsupported market_regimes: {invalid_regimes}",
                )

    def test_skill_router_selects_shrink_pullback_in_trending_up_not_trending_down(self):
        from src.agent.protocols import AgentContext, AgentOpinion
        from src.agent.skills.base import _BUILTIN_SKILLS_DIR, load_skills_from_directory
        from src.agent.skills.router import SkillRouter

        builtin_skills = load_skills_from_directory(_BUILTIN_SKILLS_DIR)
        router = SkillRouter()

        with (
            patch.object(SkillRouter, "_get_routing_mode", return_value="auto"),
            patch.object(SkillRouter, "_get_available_skills", return_value=builtin_skills),
        ):
            up_ctx = AgentContext(stock_code="600519")
            up_ctx.add_opinion(
                AgentOpinion(
                    agent_name="technical",
                    signal="buy",
                    confidence=0.85,
                    raw_data={"ma_alignment": "bullish", "trend_score": 80, "volume_status": "light"},
                )
            )
            up_selected = router.select_skills(up_ctx)
            self.assertIn("shrink_pullback", up_selected)

            sideways_ctx = AgentContext(stock_code="600519")
            sideways_ctx.add_opinion(
                AgentOpinion(
                    agent_name="technical",
                    signal="hold",
                    confidence=0.65,
                    raw_data={"ma_alignment": "neutral", "trend_score": 50, "volume_status": "light"},
                )
            )
            sideways_selected = router.select_skills(sideways_ctx)
            self.assertIn("shrink_pullback", sideways_selected)

            down_ctx = AgentContext(stock_code="600519")
            down_ctx.add_opinion(
                AgentOpinion(
                    agent_name="technical",
                    signal="sell",
                    confidence=0.8,
                    raw_data={"ma_alignment": "bearish", "trend_score": 20, "volume_status": "light"},
                )
            )
            down_selected = router.select_skills(down_ctx)
            self.assertNotIn("shrink_pullback", down_selected)
            self.assertIn("bottom_volume", down_selected)
