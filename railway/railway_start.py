import os
import sys
from pathlib import Path

from src.auth import is_auth_enabled, is_password_set, set_initial_password


INITIAL_SETTINGS = """\
ADMIN_AUTH_ENABLED=true
TRUST_X_FORWARDED_FOR=true
STOCK_LIST=AAPL,MSFT,NVDA
MARKET_REVIEW_ENABLED=true
MARKET_REVIEW_REGION=us
SCHEDULE_ENABLED=false
WEBUI_AUTO_BUILD=false
MAX_WORKERS=1
GENERATION_BACKEND=codex_cli
GENERATION_FALLBACK_BACKEND=
AGENT_MODE=false
"""


CODEX_SETTINGS = """\
cli_auth_credentials_store = "file"
web_search = "disabled"

[features]
apps = false
shell_tool = false
shell_snapshot = false
"""


def main():
    os.umask(0o077)
    settings_path = Path(os.environ["ENV_FILE"])
    if not settings_path.exists():
        with settings_path.open("x", encoding="utf-8") as settings:
            settings.write(INITIAL_SETTINGS)

    codex_path = Path("/app/data/codex")
    codex_path.mkdir(mode=0o700, exist_ok=True)
    codex_config = codex_path / "config.toml"
    if not codex_config.exists():
        with codex_config.open("x", encoding="utf-8") as settings:
            settings.write(CODEX_SETTINGS)

    initial_password = os.environ.pop("DSA_BOOTSTRAP_PASSWORD", "")
    if not is_auth_enabled():
        sys.exit("Enable administrator authentication in the persistent settings file before startup.")
    if not is_password_set():
        if not initial_password:
            sys.exit("Set DSA_BOOTSTRAP_PASSWORD to initialize the administrator login.")
        if set_initial_password(initial_password) is not None or not is_password_set():
            sys.exit("Could not initialize the administrator login.")

    port = os.getenv("PORT", "8000")
    args = ["--serve-only", "--host", "0.0.0.0", "--port", port]
    os.execv(sys.executable, [sys.executable, "main.py", *args])


if __name__ == "__main__":
    main()
