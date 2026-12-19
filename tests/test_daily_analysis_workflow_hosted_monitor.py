"""The external monitor is an explicitly configured, non-blocking workflow step."""
from pathlib import Path

import yaml


def test_optional_hosted_monitor_preserves_daily_analysis():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/00-daily-analysis.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["analyze"]["steps"]
    monitor = next(step for step in steps if "fin-primitives/actions/monitor@" in step.get("uses", ""))
    assert "success()" in monitor["if"]
    assert "vars.FIN_MONITOR_DATA_URL != ''" in monitor["if"]
    assert "vars.FIN_MONITOR_STRATEGY != ''" in monitor["if"]
    assert monitor["continue-on-error"] is True
    assert monitor["with"]["webhook"] == "${{ secrets.FIN_MONITOR_WEBHOOK }}"
    assert monitor["with"]["key"] == "${{ secrets.FIN_PRIMITIVES_PRO_KEY }}"
    assert monitor["with"]["source"] == "sdk-downstream-dsa-actions"
    assert any(step.get("uses", "").startswith("actions/upload-artifact@") for step in steps)
