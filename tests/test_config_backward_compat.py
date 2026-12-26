# -*- coding: utf-8 -*-
"""Backward-compatibility regression tests for configuration simplification (Phase 0+1)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import yaml

from src.config import Config
from src.core.config_manager import ConfigManager
from src.core.config_registry import DESKTOP_SETTINGS_HIDDEN_FROM_UI
from src.services.system_config_service import SystemConfigService

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_slim_env_example_and_full_reference_exist() -> None:
    """Quick-start .env.example stays concise while docs/env-reference.md preserves full docs."""
    env_example = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    env_reference = (ROOT_DIR / "docs" / "env-reference.md").read_text(encoding="utf-8")

    assert len(env_example.splitlines()) <= 150
    assert "STOCK_LIST=" in env_example
    assert "docs/env-reference.md" in env_example
    assert "gpt-6.2-sol" in env_example
    assert "gemini/gemini-4-hydrogen" in env_example
    for deprecated_model in ("gpt-4o-mini", "gemini-2.5-flash", "deepseek-chat"):
        assert deprecated_model not in env_example
    assert "\n```dotenv\n" in env_reference
    assert env_reference.rstrip().endswith("\n```")
    assert "LLM_CHANNELS=" in env_reference
    assert "SEARXNG_BASE_URLS" in env_reference
    assert "HITHINK_FINANCE_API_KEY=" in env_reference
    assert "MARKET_SENTIMENT_NARRATIVE_ENABLED=false" in env_reference
    assert "ENABLE_CHIP_ESTIMATE=false" in env_reference


def test_dead_config_fields_removed_from_dataclass() -> None:
    """Verified zero-caller dead fields should not linger on Config."""
    cfg = Config()
    removed_fields = (
        "akshare_sleep_min",
        "akshare_sleep_max",
        "tushare_rate_limit_per_minute",
        "retry_base_delay",
        "retry_max_delay",
        "circuit_breaker_cooldown",
        "gemini_max_retries",
        "gemini_retry_delay",
        "telegram_webhook_secret",
        "discord_bot_status",
    )
    for field_name in removed_fields:
        assert not hasattr(cfg, field_name), f"Dead field still present on Config: {field_name}"


def test_legacy_env_vars_still_load_cleanly() -> None:
    """Existing user .env keys (legacy LLM keys, schedule aliases, etc.) keep working."""
    legacy_env = {
        "STOCK_LIST": "600519,AAPL",
        "GEMINI_API_KEY": "test-gemini-legacy-key",
        "SCHEDULE_ENABLED": "true",
        "SCHEDULE_TIME": "17:30",
        "RUN_IMMEDIATELY": "false",
        "DEBUG": "true",
    }
    with patch("src.config.setup_env"), patch.dict(os.environ, legacy_env, clear=True):
        cfg = Config._load_from_env()

    assert cfg.stock_list == ["600519", "AAPL"]
    assert cfg.gemini_api_key == "test-gemini-legacy-key"
    assert cfg.schedule_enabled is True
    assert cfg.schedule_time == "17:30"
    assert cfg.schedule_run_immediately is False
    assert cfg.debug is True


def test_desktop_mode_hides_electron_overridden_keys(tmp_path: Path) -> None:
    """Desktop runtime should not expose server/stream keys hard-overridden by Electron."""
    env_file = tmp_path / ".env"
    env_file.write_text("STOCK_LIST=600519\nWEBUI_PORT=8000\nLOG_DIR=./logs\n", encoding="utf-8")

    service = SystemConfigService(manager=ConfigManager(env_path=env_file))
    with patch.dict(os.environ, {"DSA_DESKTOP_MODE": "true"}, clear=False):
        desktop_payload = service.get_config(include_schema=True)
    desktop_keys = {item["key"] for item in desktop_payload["items"]}
    assert desktop_keys.isdisjoint(DESKTOP_SETTINGS_HIDDEN_FROM_UI)
    assert "STOCK_LIST" in desktop_keys
    assert "WEBUI_HOST" in desktop_keys

    with patch.dict(os.environ, {"DSA_DESKTOP_MODE": "false"}, clear=False):
        web_payload = service.get_config(include_schema=True)
    web_keys = {item["key"] for item in web_payload["items"]}
    assert "WEBUI_PORT" in web_keys


def test_docker_port_backward_compatibility() -> None:
    """Legacy API_PORT beats WEBUI_PORT in existing templates."""
    compose_text = (ROOT_DIR / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile_text = (ROOT_DIR / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "${API_PORT:-${WEBUI_PORT:-8000}}" in compose_text
    server = yaml.safe_load(compose_text)["services"]["server"]
    port = "${API_PORT:-${WEBUI_PORT:-8000}}"
    assert server["command"][-1] == port
    assert server["ports"] == [f"{port}:{port}"]
    healthcheck_cmd = server["healthcheck"]["test"][1]
    assert f"PORT=\"$${{PORT:-{port}}}\"" in healthcheck_cmd
    assert 'http://localhost:$${PORT}/api/health' in healthcheck_cmd
    assert "exit(0)" not in healthcheck_cmd
    assert "ENV WEBUI_PORT=" not in dockerfile_text
    assert "ENV API_PORT=" not in dockerfile_text
    assert "${API_PORT:-${WEBUI_PORT:-8000}}" in dockerfile_text

    # Standalone container execution inheriting Dockerfile ENV defaults must honor
    # both -e API_PORT=9321 and -e WEBUI_PORT=9456 without image ENV shadowing.
    import re
    import runpy
    import sys
    from types import SimpleNamespace

    import webui

    dockerfile_envs = dict(
        re.findall(r"^ENV\s+([A-Z_][A-Z0-9_]*)=([^\s#]+)", dockerfile_text, flags=re.MULTILINE)
    )
    assert dockerfile_envs.get("WEBUI_HOST") == "0.0.0.0"

    assert 'PORT="${PORT:-${API_PORT:-${WEBUI_PORT:-8000}}}"' in dockerfile_text
    for runtime_overrides, expected_port in (
        ({}, 8000),
        ({"API_PORT": "9321"}, 9321),
        ({"WEBUI_PORT": "9456"}, 9456),
        # Same precedence as Compose/HEALTHCHECK: API_PORT wins when both are set.
        ({"API_PORT": "9321", "WEBUI_PORT": "8000"}, 9321),
    ):
        with patch.dict(os.environ, {**dockerfile_envs, **runtime_overrides}, clear=True), \
                patch("src.config.setup_env"), \
                patch("src.config.get_config", return_value=SimpleNamespace(log_level="INFO")), \
                patch("src.logging_config.setup_logging"), patch("uvicorn.run") as serve:
            webui.main()
            assert serve.call_args.kwargs["host"] == "0.0.0.0"
            assert serve.call_args.kwargs["port"] == expected_port

        with patch.dict(os.environ, {**dockerfile_envs, **runtime_overrides}, clear=True), \
                patch("src.config.setup_env"), \
                patch("src.config.get_config", return_value=SimpleNamespace(log_level="INFO")), \
                patch("src.logging_config.setup_logging"), patch("uvicorn.run") as serve, \
                patch.dict(sys.modules, {"api.app": SimpleNamespace(app=object())}):
            runpy.run_path(str(ROOT_DIR / "server.py"), run_name="__main__")
            assert serve.call_args.kwargs["host"] == "0.0.0.0"
            assert serve.call_args.kwargs["port"] == expected_port

        from src.config import Config

        with patch.dict(os.environ, {**dockerfile_envs, **runtime_overrides}, clear=True), \
                patch("src.config.setup_env"):
            assert Config._load_from_env().webui_port == expected_port


def test_daily_analysis_workflow_supports_dsa_env_file() -> None:
    """GitHub Actions workflow supports unified DSA_ENV_FILE alongside legacy secret mappings."""
    workflow = yaml.safe_load((ROOT_DIR / ".github" / "workflows" / "00-daily-analysis.yml").read_text(encoding="utf-8"))
    analyze_step = next(
        step for step in workflow["jobs"]["analyze"]["steps"] if step.get("name") == "执行股票分析"
    )
    env = analyze_step["env"]
    assert env["DSA_ENV_FILE"] == "${{ secrets.DSA_ENV_FILE || vars.DSA_ENV_FILE }}"
    assert env["GEMINI_REQUEST_DELAY"] == "${{ vars.GEMINI_REQUEST_DELAY || secrets.GEMINI_REQUEST_DELAY }}"
    assert env["ENABLE_CHIP_ESTIMATE"] == "${{ vars.ENABLE_CHIP_ESTIMATE || secrets.ENABLE_CHIP_ESTIMATE }}"
    assert "vars.LOG_LEVEL" in env["LOG_LEVEL"]
    assert "DSA_ENV_FILE" in analyze_step["run"]


def _prepare_actions_bash_and_env(tmp_path: Path, step_env: dict[str, str]):
    import shutil
    import sys

    import pytest

    bash = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        git_bash = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
        bash = str(git_bash) if git_bash and git_bash.is_file() else None
    if not bash:
        pytest.skip("Bash is required to exercise the Actions step")

    step_env_defaults = {
        k: ("" if "${{" in str(v) else str(v))
        for k, v in step_env.items()
    }
    env = {**os.environ, **step_env_defaults, "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT_DIR)}
    env.pop("STOCK_LIST", None)
    if not shutil.which("python", path=env.get("PATH")):
        shim_dir = tmp_path / ".python_shim"
        shim_dir.mkdir(parents=True, exist_ok=True)
        shim_path = shim_dir / "python"
        if not shim_path.exists():
            try:
                shim_path.symlink_to(sys.executable)
            except OSError:
                shim_path.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
                shim_path.chmod(0o755)
        env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"
    work_dir = tmp_path / "workspace"
    work_dir.mkdir(parents=True, exist_ok=True)
    return bash, env, work_dir


def test_actions_env_file_precedes_defaults_without_executing_dotenv(tmp_path):
    import json
    import subprocess

    workflow = yaml.safe_load((ROOT_DIR / ".github/workflows/00-daily-analysis.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["analyze"]["steps"] if s["name"] == "执行股票分析")
    bash, env, work_dir = _prepare_actions_bash_and_env(tmp_path, step["env"])
    setup = step["run"].split("# 判断运行模式", 1)[0]
    assert "python main.py" not in setup
    script = setup + """
python - <<'PY'
import json, os
from src.config import Config
cfg = Config._load_from_env()
keys = (
    "STOCK_LIST", "MAX_WORKERS", "REPORT_TYPE", "LOG_LEVEL", "GEMINI_MODEL",
    "CUSTOM_WEBHOOK_BODY_TEMPLATE", "REALTIME_SOURCE_PRIORITY", "NOTIFICATION_COOLDOWN_SECONDS",
    "GEMINI_REQUEST_DELAY", "ENABLE_CHIP_ESTIMATE", "SCHEDULE_ENABLED",
)
print(json.dumps([os.environ.get(k, "") for k in keys] + [cfg.schedule_enabled]))
PY
"""
    file_config = (
        'STOCK_LIST=AAPL\nMAX_WORKERS=4\nREPORT_TYPE=full\nLOG_LEVEL=DEBUG\n'
        'GEMINI_MODEL="sample model"\nGEMINI_REQUEST_DELAY=5\nENABLE_CHIP_ESTIMATE=true\nSCHEDULE_ENABLED=true\n'
        'REALTIME_SOURCE_PRIORITY=tushare,tencent\nNOTIFICATION_COOLDOWN_SECONDS=45\n'
        'OPENAI_API_KEY=$(touch unexpected)\n'
    )

    def resolve(**overrides):
        completed = subprocess.run(
            [bash, "-e", "-c", script], check=True, cwd=work_dir, env={**env, **overrides},
            capture_output=True, encoding="utf-8", timeout=20,
        )
        assert not (work_dir / "unexpected").exists()
        return json.loads(completed.stdout.splitlines()[-1]), completed.stdout.splitlines()

    defaults, default_lines = resolve()
    assert not any(line.startswith("::add-mask::") for line in default_lines)
    assert defaults[:4] == ["600519", "1", "simple", "INFO"]
    assert defaults[6:] == ["", "0", "3.0", "false", "false", False]
    from_file, _ = resolve(DSA_ENV_FILE=file_config)
    assert from_file[:5] == ["AAPL", "4", "full", "DEBUG", "sample model"]
    assert from_file[6:] == ["tushare,tencent", "45", "5", "true", "false", False]
    references = (
        'REPORT_TYPE=full\nGEMINI_MODEL=${REPORT_TYPE}-sample\n'
        'CUSTOM_WEBHOOK_BODY_TEMPLATE={"content":$${content_json}}\n'
    )
    ref_values, _ = resolve(DSA_ENV_FILE=references)
    assert ref_values[4:6] == ["full-sample", '{"content":${content_json}}']
    ref_override, _ = resolve(DSA_ENV_FILE=references, REPORT_TYPE="simple")
    assert ref_override[4] == "simple-sample"
    stock_override, _ = resolve(DSA_ENV_FILE=file_config, STOCK_LIST="MSFT")
    assert stock_override[0] == "MSFT"
    explicit, _ = resolve(
        DSA_ENV_FILE=file_config, STOCK_LIST="MSFT", STOCK_LIST_CONFIG="TSLA",
        MAX_WORKERS="2", LOG_LEVEL="ERROR",
        REALTIME_SOURCE_PRIORITY="tencent", NOTIFICATION_COOLDOWN_SECONDS="0",
        GEMINI_REQUEST_DELAY="1.5", ENABLE_CHIP_ESTIMATE="false",
    )
    assert explicit[:4] == ["TSLA", "2", "full", "ERROR"]
    assert explicit[6:] == ["tencent", "0", "1.5", "false", "false", False]


def test_actions_forces_one_shot_run_and_keeps_litellm_yaml_out_of_artifacts(tmp_path):
    import json
    import subprocess

    workflow = yaml.safe_load((ROOT_DIR / ".github/workflows/00-daily-analysis.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["analyze"]["steps"] if s["name"] == "执行股票分析")
    bash, env, work_dir = _prepare_actions_bash_and_env(tmp_path, step["env"])
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    env["RUNNER_TEMP"] = str(runner_temp)
    setup = step["run"].split("# 判断运行模式", 1)[0]
    probe = (
        "python - <<'PROBE'\n"
        "import json, os\n"
        "from pathlib import Path\n"
        "from src.config import Config\n"
        "cfg = Config._load_from_env()\n"
        "path = os.environ.get('LITELLM_CONFIG', '')\n"
        "print(json.dumps({\n"
        "    'schedule_enabled': cfg.schedule_enabled,\n"
        "    'run_immediately': cfg.schedule_run_immediately,\n"
        "    'llm_models': len(cfg.llm_model_list or []),\n"
        "    'litellm_path': path,\n"
        "    'litellm_text': Path(path).read_text(encoding='utf-8') if path and Path(path).exists() else None,\n"
        "}))\n"
        "PROBE\n"
    )
    script = setup + "\n" + probe
    for configured_path in ("logs/litellm.yaml", "reports/litellm.yaml", "conf/routes.yaml", None):
        dsa_env = (
            "SCHEDULE_ENABLED=true\nRUN_IMMEDIATELY=false\nSCHEDULE_RUN_IMMEDIATELY=false\n"
            + (f"LITELLM_CONFIG={configured_path}\n" if configured_path else "")
            +
            "LITELLM_CONFIG_YAML='model_list:\n  - model_name: example\n    litellm_params:\n"
            "      model: openai/x\n      api_key: yaml-artifact-secret-123'\n"
        )
        completed = subprocess.run(
            [bash, "-e", "-c", script], check=True, cwd=work_dir,
            env={**env, "DSA_ENV_FILE": dsa_env},
            capture_output=True, encoding="utf-8", timeout=20,
        )
        result = json.loads(completed.stdout.splitlines()[-1])
        assert result["schedule_enabled"] is False
        assert result["run_immediately"] is True
        assert result["litellm_path"].startswith(str(runner_temp))
        assert result["llm_models"] == 1  # YAML-only DSA_ENV_FILE still loads its deployment
        assert "yaml-artifact-secret-123" in result["litellm_text"]
        # Plaintext YAML is cleaned on exit and never lands in uploaded artifact dirs.
        assert not Path(result["litellm_path"]).exists()
        assert list(runner_temp.iterdir()) == []
        for artifact_dir in ("logs", "reports", "conf"):
            target = work_dir / artifact_dir
            assert not target.exists() or not any(target.rglob("*.yaml"))


def test_actions_env_file_masks_migrated_webhooks_and_credentials(tmp_path):
    import subprocess

    workflow = yaml.safe_load((ROOT_DIR / ".github/workflows/00-daily-analysis.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["analyze"]["steps"] if s["name"] == "执行股票分析")
    bash, env, work_dir = _prepare_actions_bash_and_env(tmp_path, step["env"])
    setup = step["run"].split("# 判断运行模式", 1)[0]

    feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/feishu_secret_hook_token_12345"
    wechat_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom_secret_key_67890"
    dsa_env = "\n".join([
        "STOCK_LIST=600519,AAPL",
        "GEMINI_REQUEST_DELAY=5",
        "REPORT_TYPE=full",
        "GEMINI_API_KEY=AIzaSyMigratedGeminiKey98765",
        "OPENAI_API_KEYS=sk-proj-firstKey1234567890,sk-proj-secondKey0987654321",
        f"FEISHU_WEBHOOK_URL={feishu_url}",
        f"WECHAT_WEBHOOK_URL={wechat_url}",
        "LLM_MYRELAY_API_KEY=custom_relay_unmapped_secret_54321",
        "ENCODED_WEBHOOK_URL=https://hooks.example.com/services/T11111111/B22222222/tok%2Bencoded999",
        "FEISHU_TILDE_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/abc%7Esecret123",
        "SLASH_SPACE_WEBHOOK_URL='https://hooks.example.com/hook/part%2flower secret'",
        'LLM_CUSTOM_EXTRA_HEADERS=\'{"X-API-Key":"relay-credential-abcdef"}\'',
        'LLM_MY_EXTRA_HEADERS=\'{"Authorization":"Basic abcdefghijkl"}\'',
        'LITELLM_CONFIG_YAML=\'{"model_list":[{"model_name":"demo","litellm_params":{"api_key":"yaml-json-key-999"}}]}\'',
        "EMAIL_PASSWORD=123456789",
        "LLM_MY_API_KEY=ab123",
        "BRACKET_PASSWORD=[abc]pass",
        "BRACE_API_KEY={foo}123",
        "LLM_MAX_TOKENS=2048",
        "AGENT_CONTEXT_COMPRESSION_TRIGGER_TOKENS=32000",
    ])
    completed = subprocess.run(
        [bash, "-e", "-c", setup],
        check=True,
        cwd=work_dir,
        env={**env, "DSA_ENV_FILE": dsa_env},
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    mask_commands = {
        line[len("::add-mask::"):]
        for line in completed.stdout.splitlines()
        if line.startswith("::add-mask::")
    }

    for expected_mask in (
        feishu_url,
        "/open-apis/bot/v2/hook/feishu_secret_hook_token_12345",
        "feishu_secret_hook_token_12345",
        wechat_url,
        "/cgi-bin/webhook/send?key=wecom_secret_key_67890",
        "wecom_secret_key_67890",
        "AIzaSyMigratedGeminiKey98765",
        "sk-proj-firstKey1234567890",
        "sk-proj-secondKey0987654321",
        "custom_relay_unmapped_secret_54321",
        "tok%252Bencoded999",
        "abc%257Esecret123",
        "abc~secret123",
        "/open-apis/bot/v2/hook/abc~secret123",
        "/hook/part%252Flower%2520secret",
        "relay-credential-abcdef",
        "Basic abcdefghijkl",
        "abcdefghijkl",
        "yaml-json-key-999",
        "123456789",
        "ab123",
        "[abc]pass",
        "{foo}123",
    ):
        assert expected_mask in mask_commands

    for non_secret in (
        "600519", "AAPL", "600519,AAPL", "5", "full", "simple", "INFO", "true", "false",
        "2048", "32000",
    ):
        assert non_secret not in mask_commands

    # YAML alias cycles and shared DAG bombs must complete in bounded time without RecursionError.
    import time as _time
    from src.utils.sanitize import collect_actions_env_mask_values

    cycle_yaml = "api_key: &a [*a]\n"
    dag_lines = ["l0: &l0 [yaml-dag-secret-777, yaml-dag-secret-777]"]
    for idx in range(1, 25):
        dag_lines.append(f"l{idx}: &l{idx} [*l{idx - 1}, *l{idx - 1}]")
    dag_lines.append("api_key: *l24")
    t0 = _time.monotonic()
    dag_masks = collect_actions_env_mask_values({"LITELLM_CONFIG_YAML": cycle_yaml})
    dag_masks2 = collect_actions_env_mask_values({"LITELLM_CONFIG_YAML": "\n".join(dag_lines)})
    assert (_time.monotonic() - t0) < 0.2
    assert isinstance(dag_masks, list)
    assert "yaml-dag-secret-777" in dag_masks2


def test_notification_senders_redact_webhook_credentials_in_console_and_file_logs(tmp_path):
    import logging
    from types import SimpleNamespace

    import requests

    from src.notification_sender.custom_webhook_sender import CustomWebhookSender
    from src.notification_sender.dingtalk_sender import DingtalkSender
    from src.notification_sender.discord_sender import DiscordSender
    from src.notification_sender.feishu_sender import FeishuSender
    from src.notification_sender.gotify_sender import GotifySender
    from src.notification_sender.ntfy_sender import NtfySender
    from src.notification_sender.pushover_sender import PushoverSender
    from src.notification_sender.pushplus_sender import PushplusSender
    from src.notification_sender.slack_sender import SlackSender
    from src.notification_sender.telegram_sender import TelegramSender
    from src.notification_sender.wechat_sender import WechatSender

    log_file = tmp_path / "uploaded_artifact.log"
    handler = logging.FileHandler(log_file, encoding="utf-8")
    notif_logger = logging.getLogger("src.notification_sender")
    old_level = notif_logger.level
    notif_logger.setLevel(logging.DEBUG)
    notif_logger.addHandler(handler)
    try:
        feishu_token = "feishu_hook_secret_token_abc987"
        feishu_path = f"/open-apis/bot/v2/hook/{feishu_token}"
        feishu_url = f"https://open.feishu.cn{feishu_path}"
        feishu_sender = FeishuSender(SimpleNamespace(
            feishu_webhook_url=feishu_url,
            feishu_webhook_secret="feishu_sign_secret_xyz",
            feishu_webhook_keyword="",
            feishu_max_bytes=20000,
            webhook_verify_ssl=True,
        ))
        urllib3_like_err = requests.exceptions.ConnectionError(
            f"HTTPSConnectionPool(host='open.feishu.cn', port=443): "
            f"Max retries exceeded with url: {feishu_path} (Caused by NewConnectionError('failed'))"
        )
        with patch("src.notification_sender.feishu_sender.requests.post", side_effect=urllib3_like_err):
            assert feishu_sender._post_webhook_payload_status({"msg_type": "text"}, 5) == "ambiguous"

        # Requests URL-normalized (%7E -> ~) and url= prefix exception
        tilde_sender = FeishuSender(SimpleNamespace(
            feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc%7Esecret123",
            feishu_webhook_secret="",
            feishu_webhook_keyword="",
            feishu_max_bytes=20000,
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.feishu_sender.requests.post",
            side_effect=requests.exceptions.RequestException("Failed request url=/open-apis/bot/v2/hook/abc~secret123"),
        ):
            assert tilde_sender._post_webhook_payload_status({"msg_type": "text"}, 5) == "ambiguous"

        # Feishu JSON rejection & boundary-straddling non-JSON error body
        feishu_rejected_resp = SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"code": 1, "msg": f"Invalid {feishu_path}"},
        )
        with patch("src.notification_sender.feishu_sender.requests.post", return_value=feishu_rejected_resp):
            assert feishu_sender._post_webhook_payload_status({"msg_type": "text"}, 5) == "rejected"

        non_json_resp = SimpleNamespace(
            status_code=200,
            text=("x" * 185) + f"<html>Proxy error for {feishu_url}</html>",
            json=lambda: (_ for _ in ()).throw(ValueError("not json")),
        )
        with patch("src.notification_sender.feishu_sender.requests.post", return_value=non_json_resp):
            assert feishu_sender._post_webhook_payload_status({"msg_type": "text"}, 5) == "ambiguous"

        wecom_key = "wecom_hook_secret_key_456789"
        wecom_sender = WechatSender(SimpleNamespace(
            wechat_webhook_url=f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={wecom_key}",
            wechat_max_bytes=4000,
            wechat_msg_type="markdown",
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.wechat_sender.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                f"Max retries exceeded with url: /cgi-bin/webhook/send?key={wecom_key}"
            ),
        ):
            assert wecom_sender.send_to_wechat("hello") is False
        with patch(
            "src.notification_sender.wechat_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=200,
                json=lambda: {"errcode": 93000, "errmsg": f"invalid key={wecom_key}"},
            ),
        ):
            assert wecom_sender.send_to_wechat("hello") is False

        ding_token = "dingtalk_secret_token_333444"
        ding_sender = DingtalkSender(SimpleNamespace(
            dingtalk_webhook_url=f"https://oapi.dingtalk.com/robot/send?access_token={ding_token}",
            dingtalk_secret="dingtalk_sign_secret_555666",
        ))
        with patch(
            "src.notification_sender.dingtalk_sender.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                f"Max retries exceeded with url: /robot/send?access_token={ding_token}&sign= leaked_sig_999"
            ),
        ):
            assert ding_sender.send_to_dingtalk("hello") is False
        with patch(
            "src.notification_sender.dingtalk_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {"errcode": 310000, "errmsg": f"bad token {ding_token} sign=dingtalk_sign_secret_555666"},
            ),
        ):
            assert ding_sender.send_to_dingtalk("hello") is False

        discord_tok = "discord_webhook_secret_777888"
        discord_sender = DiscordSender(SimpleNamespace(
            discord_webhook_url=f"https://discord.com/api/webhooks/123456789/{discord_tok}",
            discord_bot_token=None,
            discord_main_channel_id=None,
            discord_max_words=2000,
            webhook_verify_ssl=True,
        ))
        with patch("src.notification_sender.discord_sender.time.sleep"), patch(
            "src.notification_sender.discord_sender.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                f"Max retries exceeded with url: /api/webhooks/123456789/{discord_tok}"
            ),
        ):
            assert discord_sender.send_to_discord("hello") is False
        with patch(
            "src.notification_sender.discord_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=404,
                text=("p" * 190) + f"Unknown Webhook /api/webhooks/123456789/{discord_tok}",
            ),
        ):
            assert discord_sender.send_to_discord("hello") is False

        slack_tok = "slack_secret_hook_tail_999000"
        slack_sender = SlackSender(SimpleNamespace(
            slack_webhook_url=f"https://hooks.slack.com/services/T11111111/B22222222/{slack_tok}",
            slack_bot_token=None,
            slack_channel_id=None,
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.slack_sender.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                f"Max retries exceeded with url: /services/T11111111/B22222222/{slack_tok}"
            ),
        ):
            assert slack_sender.send_to_slack("hello") is False
        with patch(
            "src.notification_sender.slack_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=404,
                text=("s" * 190) + f"no_service /services/T11111111/B22222222/{slack_tok}",
            ),
        ):
            assert slack_sender.send_to_slack("hello") is False

        tg_tok = "123456789:ABCDEF_secret_telegram_bot_token"
        tg_sender = TelegramSender(SimpleNamespace(
            telegram_bot_token=tg_tok,
            telegram_chat_id="987654",
            telegram_message_thread_id=None,
        ))
        with patch("src.notification_sender.telegram_sender.time.sleep"), patch(
            "src.notification_sender.telegram_sender.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                f"Max retries exceeded with url: /bot{tg_tok}/sendMessage"
            ),
        ):
            assert tg_sender.send_to_telegram("hello") is False
        with patch(
            "src.notification_sender.telegram_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=404,
                text=("t" * 185) + f"Cannot POST /bot{tg_tok}/sendMessage",
                json=lambda: {"ok": False, "description": f"Unauthorized /bot{tg_tok}/sendMessage"},
            ),
        ):
            assert tg_sender.send_to_telegram("hello") is False
        with patch(
            "src.notification_sender.telegram_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {"ok": False, "description": f"Rejected token {tg_tok}"},
            ),
        ):
            assert tg_sender.send_to_telegram("hello") is False

        bark_key = "bark_device_secret_key_54321"
        custom_sender = CustomWebhookSender(SimpleNamespace(
            custom_webhook_urls=[f"https://api.day.app/{bark_key}/"],
            custom_webhook_bearer_token="custom_bearer_secret_112233",
            custom_webhook_body_template="",
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.custom_webhook_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=500,
                text=("b" * 185) + f"upstream failed for /{bark_key}/push",
            ),
        ):
            assert custom_sender.send_to_custom("hello") is False

        custom_ding_tok = "ding123secret"
        custom_ding_bearer = "custom_ding_bearer_998877"
        custom_ding_sender = CustomWebhookSender(SimpleNamespace(
            custom_webhook_urls=[f"https://oapi.dingtalk.com/robot/send?access_token={custom_ding_tok}"],
            custom_webhook_bearer_token=custom_ding_bearer,
            custom_webhook_body_template="",
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.custom_webhook_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {
                    "errcode": 310000,
                    "errmsg": f"invalid credential {custom_ding_tok} {custom_ding_bearer}",
                },
            ),
        ):
            assert custom_ding_sender.send_to_custom("hello") is False
            attempts = custom_ding_sender.test_custom_webhooks("hello")
            assert len(attempts) == 1 and attempts[0]["success"] is False
            assert custom_ding_tok not in attempts[0]["message"]
            assert custom_ding_bearer not in attempts[0]["message"]

        pushplus_tok = "pushplus_secret_token_889900"
        pushplus_sender = PushplusSender(SimpleNamespace(
            pushplus_token=pushplus_tok,
            pushplus_topic="",
            pushplus_max_bytes=19500,
        ))
        with patch(
            "src.notification_sender.pushplus_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=200,
                json=lambda: {"code": 500, "msg": f"invalid token {pushplus_tok}"},
            ),
        ):
            assert pushplus_sender.send_to_pushplus("hello") is False
        with patch(
            "src.notification_sender.pushplus_sender.requests.post",
            side_effect=requests.exceptions.ProxyError(
                'HTTPSConnectionPool(host="proxy.internal", port=8080): '
                "Max retries exceeded with url: "
                "https://proxy_user:proxy_pass_999@proxy.internal:8080/api/push?id=1"
            ),
        ):
            assert pushplus_sender.send_to_pushplus("hello") is False

        pushover_tok = "pushover_secret_api_tok_6677"
        pushover_user = "pushover_secret_usr_key_4455"
        pushover_sender = PushoverSender(SimpleNamespace(
            pushover_user_key=pushover_user,
            pushover_api_token=pushover_tok,
        ))
        with patch(
            "src.notification_sender.pushover_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=400,
                text=f"bad request token={pushover_tok} user={pushover_user}",
                json=lambda: {"status": 0, "errors": [f"invalid {pushover_tok}"]},
            ),
        ):
            assert pushover_sender.send_to_pushover("hello") is False

        ntfy_topic = "ntfy_secret_topic_segment_7788"
        ntfy_tok = "tk_ntfy_secret_token_3344"
        ntfy_sender = NtfySender(SimpleNamespace(
            ntfy_url=f"https://ntfy.sh/{ntfy_topic}",
            ntfy_token=ntfy_tok,
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.ntfy_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=403,
                text=f"forbidden topic /{ntfy_topic} token {ntfy_tok}",
            ),
        ):
            assert ntfy_sender.send_to_ntfy("hello") is False

        gotify_tok = "gotify_app_secret_tok_2211"
        gotify_sender = GotifySender(SimpleNamespace(
            gotify_url="https://gotify.example.com/subpath_secret_99",
            gotify_token=gotify_tok,
            webhook_verify_ssl=True,
        ))
        with patch(
            "src.notification_sender.gotify_sender.requests.post",
            return_value=SimpleNamespace(
                status_code=401,
                text=f"unauthorized /subpath_secret_99/message?token={gotify_tok}",
            ),
        ):
            assert gotify_sender.send_to_gotify("hello") is False
    finally:
        handler.flush()
        notif_logger.removeHandler(handler)
        handler.close()
        notif_logger.setLevel(old_level)

    archived_log = log_file.read_text(encoding="utf-8")
    assert "Feishu Webhook network request exception" in archived_log
    for secret in (
        feishu_token,
        feishu_path,
        feishu_url,
        "abc~secret123",
        "abc%7Esecret123",
        wecom_key,
        ding_token,
        "dingtalk_sign_secret_555666",
        "leaked_sig_999",
        discord_tok,
        slack_tok,
        tg_tok,
        "ABCDEF_secret",
        bark_key,
        "custom_bearer_secret_112233",
        custom_ding_tok,
        custom_ding_bearer,
        pushplus_tok,
        "proxy_user",
        "proxy_pass_999",
        "https://proxy_user:proxy_pass_999@proxy.internal:8080/api/push?id=1",
        pushover_tok,
        pushover_user,
        ntfy_topic,
        ntfy_tok,
        gotify_tok,
        "subpath_secret_99",
    ):
        assert secret not in archived_log

    from src.utils.sanitize import sanitize_decision_signal_text, sanitize_notification_error

    assert sanitize_decision_signal_text("basic Authorization: Basic dXNlcjpwYXNz next") == (
        "basic Authorization: [REDACTED] next"
    )
    assert sanitize_notification_error("basic Authorization: Basic dXNlcjpwYXNz next") == (
        "basic Authorization: [REDACTED] next"
    )
    for raw, expected in (
        ('api_key="exampleKey123456789"', "api_key=[REDACTED]"),
        ("token='exampleKey123456789'", "token=[REDACTED]"),
        ('secret="two words" next', "secret=[REDACTED] next"),
        ('Cookie: session="sessionABC123456789"', "Cookie: [REDACTED]"),
        ("password=)MyPass123!", "password=[REDACTED]"),
        ('api_key="exampleKey123456789', "api_key=[REDACTED]"),
        ("basic Authorization: Basic dXNlcjpwYXNz next", "basic Authorization: [REDACTED] next"),
    ):
        assert sanitize_decision_signal_text(raw) == expected
        assert sanitize_notification_error(raw) == expected
    assert sanitize_notification_error("upstream rejected Basic dXNlcjpwYXNz header") == (
        "upstream rejected Basic [REDACTED] header"
    )
    assert sanitize_notification_error(
        'HTTPSConnectionPool(host="proxy.internal", port=8080): '
        "Max retries exceeded with url: https://user:secretpass@proxy.internal/api/push?id=1",
        "mytoken123",
    ) == (
        'HTTPSConnectionPool(host="proxy.internal", port=8080): '
        "Max retries exceeded with url: [REDACTED_URL]"
    )
    assert sanitize_notification_error(
        'redirected to "https://redirect.internal/private/path?id=1" '
        "and 'http://internal.corp/secret'"
    ) == 'redirected to "[REDACTED_URL]" and \'[REDACTED_URL]\''
    assert sanitize_notification_error(
        "upstream HTTPS://user:mytoken123@proxy.internal/private/path?token=abc&id=1",
        "mytoken123",
    ) == "upstream [REDACTED_URL]"
    assert sanitize_notification_error(
        "proxy https://user:secret@[2001:db8::1]:8080/api/push failed for https://example.com/status"
    ) == "proxy [REDACTED_URL] failed for [REDACTED_URL]"


def test_cli_debug_overrides_configured_console_level():
    import logging

    from main import _setup_runtime_logging

    with patch("main.setup_logging") as setup:
        for debug, level, expected in (
            (False, "warning", logging.WARNING), (True, "ERROR", logging.DEBUG),
            (False, "bad", logging.INFO),
        ):
            assert _setup_runtime_logging("logs", debug=debug, log_level=level)
            assert setup.call_args.kwargs["console_level"] == expected


def test_entrypoints_keep_process_aliases_ahead_of_template_defaults():
    import runpy
    import sys
    from types import SimpleNamespace

    import webui

    def load_template():
        os.environ.update(WEBUI_HOST="127.0.0.1", WEBUI_PORT="8000")

    with patch.dict(os.environ, {"API_HOST": "localhost", "API_PORT": "9321"}, clear=True), \
            patch("src.config.setup_env", side_effect=load_template), \
            patch("src.config.get_config", return_value=SimpleNamespace(log_level="INFO")), \
            patch("src.logging_config.setup_logging"), patch("uvicorn.run") as serve:
        webui.main()
        assert serve.call_args.kwargs["host"] == "localhost"
        assert serve.call_args.kwargs["port"] == 9321
        for key in ("WEBUI_HOST", "WEBUI_PORT"):
            os.environ.pop(key)
        with patch.dict(sys.modules, {"api.app": SimpleNamespace(app=object())}):
            runpy.run_path(str(ROOT_DIR / "server.py"), run_name="__main__")
        assert serve.call_args.kwargs["host"] == "localhost"
        assert serve.call_args.kwargs["port"] == 9321


def test_process_webui_port_overrides_file_api_port_consistently(tmp_path: Path) -> None:
    """Explicit process WEBUI_PORT must beat legacy API_PORT from .env across main.py and webui.py."""
    from types import SimpleNamespace

    import main as main_module
    import webui
    from src.config import Config, setup_env

    env_file = tmp_path / ".env"
    env_file.write_text("API_PORT=9321\nWEBUI_PORT=8000\n", encoding="utf-8")

    # 1. Process WEBUI_PORT=9456 + file API_PORT=9321 (including import-time setup_env() first)
    Config.reset_instance()
    try:
        with patch.dict(
            os.environ,
            {"ENV_FILE": str(env_file), "WEBUI_PORT": "9456"},
            clear=True,
        ):
            setup_env()
            assert "API_PORT" not in os.environ
            cfg = Config._load_from_env()
            assert cfg.webui_port == 9456
            _, resolved_port = main_module._resolve_web_service_bind(
                SimpleNamespace(host=None, port=None), cfg
            )
            assert resolved_port == 9456

        with patch.dict(
            os.environ,
            {"ENV_FILE": str(env_file), "WEBUI_PORT": "9456"},
            clear=True,
        ), patch("src.logging_config.setup_logging"), patch("uvicorn.run") as serve:
            webui.main()
            assert serve.call_args.kwargs["port"] == 9456

        # 2. Even if setup_env is mocked to populate API_PORT, Config._load_from_env keeps process WEBUI_PORT
        with patch.dict(os.environ, {"WEBUI_PORT": "9456"}, clear=True), patch(
            "src.config.setup_env",
            side_effect=lambda: os.environ.setdefault("API_PORT", "9321"),
        ):
            assert Config._load_from_env().webui_port == 9456

        # 3. Without process ports, .env API_PORT still takes precedence over .env WEBUI_PORT
        with patch.dict(os.environ, {"ENV_FILE": str(env_file)}, clear=True):
            setup_env()
            assert Config._load_from_env().webui_port == 9321

        # 4. Reload with override=True still loads updated file API_PORT
        with patch.dict(
            os.environ,
            {"ENV_FILE": str(env_file), "WEBUI_PORT": "9456"},
            clear=True,
        ):
            setup_env(override=True)
            assert Config._load_from_env().webui_port == 9321
    finally:
        Config.reset_instance()


def test_compose_and_dockerfile_healthcheck_follow_custom_cli_port(tmp_path: Path) -> None:
    """Compose server healthcheck and Dockerfile HEALTHCHECK must probe an overridden --port."""
    import http.server
    import re
    import shutil
    import socket
    import subprocess
    import sys
    import threading

    import pytest

    sh_bin = shutil.which("sh")
    curl_bin = shutil.which("curl")
    if os.name == "nt" or not sh_bin or not curl_bin:
        pytest.skip("POSIX sh and curl are required to exercise Docker healthcheck commands")

    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/api/health", "/health"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    listen_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # Reserve an unused port so we can verify unhealthy status is NOT masked.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    try:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        python_link = bin_dir / "python"
        python_link.symlink_to(sys.executable)

        compose = yaml.safe_load((ROOT_DIR / "docker" / "docker-compose.yml").read_text(encoding="utf-8"))
        raw_cmd = compose["services"]["server"]["healthcheck"]["test"][1]
        # Simulate Docker Compose interpolation with default host env (API_PORT/WEBUI_PORT unset -> 8000)
        rendered_cmd = raw_cmd.replace("${API_PORT:-${WEBUI_PORT:-8000}}", "8000").replace("$$", "$")

        def run_healthcheck(proc_dir: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess:
            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "DSA_HEALTHCHECK_PROC": str(proc_dir),
                "NO_PROXY": "localhost,127.0.0.1",
                "no_proxy": "localhost,127.0.0.1",
                **extra_env,
            }
            return subprocess.run(
                [sh_bin, "-c", rendered_cmd],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )

        def write_proc(name: str, pid1_args: list[str], children: dict[str, list[str]] | None = None) -> Path:
            proc_dir = tmp_path / name
            (proc_dir / "1").mkdir(parents=True)
            (proc_dir / "1" / "cmdline").write_bytes(b"\0".join(a.encode() for a in pid1_args) + b"\0")
            for pid, child_args in (children or {}).items():
                (proc_dir / pid).mkdir(parents=True)
                (proc_dir / pid / "status").write_text("Name:\tpython\nPPid:\t1\n", encoding="utf-8")
                (proc_dir / pid / "cmdline").write_bytes(b"\0".join(a.encode() for a in child_args) + b"\0")
            return proc_dir

        # Case 1: Host-mode FAQ override with `--port <custom_port>` while env keeps default 8000
        proc_split = write_proc(
            "proc_split",
            ["python", "main.py", "--serve-only", "--host", "0.0.0.0", "--port", str(listen_port)],
        )
        res = run_healthcheck(proc_split, {"API_PORT": "8000", "WEBUI_PORT": "8000"})
        assert res.returncode == 0, res.stderr

        # Case 2: `--port=<custom_port>` syntax
        proc_eq = write_proc(
            "proc_eq",
            ["python", "main.py", "--serve-only", f"--port={listen_port}"],
        )
        res = run_healthcheck(proc_eq, {"API_PORT": "8000"})
        assert res.returncode == 0, res.stderr

        # Case 3: Shell wrapper as PID 1 spawning python child with `--port <custom_port>`
        proc_child = write_proc(
            "proc_child",
            ["sh", "-c", f"python main.py --serve-only --port {listen_port}"],
            children={"42": ["python", "main.py", "--serve-only", "--port", str(listen_port)]},
        )
        res = run_healthcheck(proc_child, {"API_PORT": "8000"})
        assert res.returncode == 0, res.stderr

        # Case 4: No `--port` flag in command falls back to container API_PORT over WEBUI_PORT
        proc_env = write_proc("proc_env", ["python", "main.py", "--serve-only"])
        res = run_healthcheck(proc_env, {"API_PORT": str(listen_port), "WEBUI_PORT": "8000"})
        assert res.returncode == 0, res.stderr

        # Case 5: Custom `--port` pointing to a dead port must fail (no exit(0) masking)
        proc_dead = write_proc(
            "proc_dead",
            ["python", "main.py", "--serve-only", "--port", str(closed_port)],
        )
        res = run_healthcheck(proc_dead, {"API_PORT": str(listen_port)})
        assert res.returncode != 0

        # Case 6: Dockerfile HEALTHCHECK also resolves PID 1 `--port` ahead of API_PORT/WEBUI_PORT
        dockerfile_text = (ROOT_DIR / "docker" / "Dockerfile").read_text(encoding="utf-8")
        hc_match = re.search(r"CMD sh -c '(.+)'\s*$", dockerfile_text, flags=re.MULTILINE)
        assert hc_match is not None
        hc_script = hc_match.group(1).replace("'\\''", "'")
        port_only_cmd = hc_script.split("; curl -f ")[0] + '; printf "%s" "$PORT"'
        df_res = subprocess.run(
            [sh_bin, "-c", port_only_cmd],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "DSA_HEALTHCHECK_PROC": str(proc_split),
                "API_PORT": "8000",
                "WEBUI_PORT": "8000",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert df_res.returncode == 0, df_res.stderr
        assert df_res.stdout == str(listen_port)
    finally:
        server.shutdown()
        server.server_close()
