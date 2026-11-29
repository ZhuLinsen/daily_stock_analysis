# -*- coding: utf-8 -*-
"""Regression test: importing analyzer & llm_adapter never loads LiteLLM.

Previously LiteLLM spawned per-chunk asyncio.run() logging tasks on Windows,
leaking Proactor socketpairs and hanging CLI exit. With the native HTTPX
transport, LiteLLM is completely removed from the runtime dependency graph.
"""

import subprocess
import sys
import unittest
from pathlib import Path


class NativeTransportNoLiteLLMImportTestCase(unittest.TestCase):
    def test_llm_adapter_and_analyzer_have_no_litellm_compat_proxy(self) -> None:
        from src.agent import llm_adapter
        import src.analyzer

        self.assertFalse(hasattr(llm_adapter, "litellm"))
        self.assertFalse(hasattr(src.analyzer, "litellm"))

    def test_fresh_process_import_never_loads_litellm(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, src.analyzer, src.agent.llm_adapter; "
                    "assert 'litellm' not in sys.modules, 'litellm must not be imported'; "
                    "assert 'openai' not in sys.modules, 'openai must not be imported'; "
                    "assert 'orjson' not in sys.modules, 'orjson must not be imported'"
                ),
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
