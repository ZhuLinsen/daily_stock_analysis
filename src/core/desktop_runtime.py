"""Immutable process-level desktop runtime auth state and safe dotenv helpers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import os
import re
import threading
from typing import Dict, Iterable, Mapping, Optional

DESKTOP_MODE_ENV_VAR = "DSA_DESKTOP_MODE"
DESKTOP_SESSION_ENV_VAR = "DSA_DESKTOP_SESSION_TOKEN"
DESKTOP_SESSION_COOKIE_NAME = "dsa_desktop_session"
DESKTOP_HEALTH_CHALLENGE_HEADER = "X-DSA-Desktop-Challenge"
DESKTOP_HEALTH_PROOF_HEADER = "X-DSA-Desktop-Health-Proof"
DESKTOP_HEALTH_PROOF_PREFIX = "dsa-desktop-health-v1:"

RESERVED_DESKTOP_SECRET_ENV_KEYS = frozenset({DESKTOP_SESSION_ENV_VAR})
RESERVED_RUNTIME_ENV_KEYS = frozenset({DESKTOP_MODE_ENV_VAR, DESKTOP_SESSION_ENV_VAR})

VALID_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALID_HEALTH_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


@dataclass(frozen=True)
class DesktopRuntimeState:
    """Immutable snapshot of Electron-injected desktop runtime auth state."""

    desktop_mode: bool = False
    session_token: str = ""


_state_lock = threading.RLock()
_captured_state: Optional[DesktopRuntimeState] = None


def capture_desktop_runtime_auth() -> DesktopRuntimeState:
    """Capture desktop auth env vars once and scrub secret tokens from ``os.environ``."""
    global _captured_state
    with _state_lock:
        if _captured_state is None:
            desktop_mode = os.environ.get(DESKTOP_MODE_ENV_VAR) == "true"
            session_token = (os.environ.pop(DESKTOP_SESSION_ENV_VAR, "") or "").strip()
            _captured_state = DesktopRuntimeState(
                desktop_mode=desktop_mode,
                session_token=session_token,
            )
        else:
            for secret_key in RESERVED_DESKTOP_SECRET_ENV_KEYS:
                os.environ.pop(secret_key, None)
        return _captured_state


def reset_desktop_runtime_auth() -> None:
    """Reset captured desktop auth state (for test isolation)."""
    global _captured_state
    with _state_lock:
        _captured_state = None


def get_desktop_runtime_state() -> DesktopRuntimeState:
    """Return immutable captured desktop auth state, falling back to env if uncaptured."""
    with _state_lock:
        if _captured_state is not None:
            return _captured_state
        return DesktopRuntimeState(
            desktop_mode=os.environ.get(DESKTOP_MODE_ENV_VAR) == "true",
            session_token=(os.environ.get(DESKTOP_SESSION_ENV_VAR) or "").strip(),
        )


def is_desktop_mode() -> bool:
    """Return whether the current process was launched in desktop runtime mode."""
    return get_desktop_runtime_state().desktop_mode


def verify_desktop_session_token(candidate: Optional[str]) -> bool:
    """Verify a presented desktop session token using constant-time comparison."""
    expected_token = get_desktop_runtime_state().session_token
    if not expected_token or not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected_token.encode("utf-8"))


def compute_desktop_health_proof(challenge: Optional[str]) -> Optional[str]:
    """Compute an HMAC-SHA256 health-check proof binding this process to Electron."""
    if not challenge or not _VALID_HEALTH_CHALLENGE_RE.fullmatch(challenge):
        return None
    state = get_desktop_runtime_state()
    if not state.desktop_mode or not state.session_token:
        return None
    message = f"{DESKTOP_HEALTH_PROOF_PREFIX}{challenge}".encode("utf-8")
    return hmac.new(state.session_token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def resolve_dotenv_variables(
    raw_values: Mapping[Optional[str], Optional[str]],
    *,
    override: bool = False,
    excluded_env_keys: Iterable[str] = RESERVED_DESKTOP_SECRET_ENV_KEYS,
    excluded_file_keys: Iterable[str] = (),
) -> Dict[str, Optional[str]]:
    """Resolve dotenv variable references without exposing reserved runtime secrets."""
    from dotenv.variables import parse_variables

    excluded_env_upper = {str(key).upper() for key in excluded_env_keys}
    excluded_file_upper = {str(key).upper() for key in excluded_file_keys}

    safe_os_env: Dict[str, Optional[str]] = {
        key: value
        for key, value in os.environ.items()
        if str(key).upper() not in excluded_env_upper
    }

    resolved: Dict[str, Optional[str]] = {}
    interpolation_resolved: Dict[str, Optional[str]] = {}
    for raw_key, raw_value in raw_values.items():
        if raw_key is None:
            continue
        key = str(raw_key)
        key_upper = key.upper()
        if key_upper in excluded_file_upper:
            continue
        if raw_value is None:
            result: Optional[str] = None
        else:
            atoms = parse_variables(raw_value)
            env: Dict[str, Optional[str]] = {}
            if override:
                env.update(safe_os_env)
                env.update(interpolation_resolved)
            else:
                env.update(interpolation_resolved)
                env.update(safe_os_env)
            result = "".join(atom.resolve(env) for atom in atoms)
        resolved[key] = result
        if key_upper not in excluded_env_upper:
            interpolation_resolved[key] = result

    return resolved
