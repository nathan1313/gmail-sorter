"""XOAUTH2 Gmail auth: Desktop App OAuth flow, token persistence, and auto-refresh.

Uses a Google Cloud OAuth 2.0 *Desktop App* client (no hosted redirect server
required). By default, only the read-only Gmail scope (`gmail.readonly`) is
requested. Pass `allow_modify=True` (or `sort.py auth --modify`) when you
explicitly want to enable `sort.py delete` (move-to-trash).

One-time setup:
  1. Create a project at https://console.cloud.google.com/
  2. Enable the Gmail API.
  3. OAuth consent screen -> External -> add your Google account as a test user.
  4. Credentials -> Create OAuth client ID -> Application type: Desktop app.
  5. Download the client JSON to `tokens/client_secret.json`
     (or set `GMAIL_SORTER_TOKEN_DIR` to store credentials elsewhere).
"""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

READONLY_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
]

MODIFY_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

# Backward-compatible default scope list (read-only by default).
SCOPES = list(READONLY_SCOPES)

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKEN_DIR = pathlib.Path(os.environ.get("GMAIL_SORTER_TOKEN_DIR", _REPO_ROOT / "tokens")).expanduser()
TOKEN_PATH = TOKEN_DIR / "gmail_token.json"
CLIENT_SECRET_PATH = TOKEN_DIR / "client_secret.json"


def _token_dir() -> pathlib.Path:
    env_dir = os.environ.get("GMAIL_SORTER_TOKEN_DIR")
    if env_dir:
        return pathlib.Path(env_dir).expanduser()
    return TOKEN_DIR


def _token_path() -> pathlib.Path:
    return _token_dir() / "gmail_token.json"


def _client_secret_path() -> pathlib.Path:
    return _token_dir() / "client_secret.json"


def _ensure_paths() -> None:
    token_dir = _token_dir()
    secret_path = _client_secret_path()
    token_dir.mkdir(parents=True, exist_ok=True)
    if not secret_path.exists():
        raise FileNotFoundError(
            f"Missing OAuth client secret at {secret_path}.\n"
            "Steps:\n"
            "  1. Google Cloud Console -> APIs & Services -> Credentials.\n"
            "  2. Create OAuth client ID, type = Desktop app.\n"
            f"  3. Download JSON and save as {secret_path}.\n"
            "  4. Re-run: python3 sort.py auth"
        )


def _load_existing() -> Credentials | None:
    token_path = _token_path()
    if not token_path.exists():
        return None
    try:
        return Credentials.from_authorized_user_file(str(token_path))
    except (ValueError, json.JSONDecodeError, OSError):
        return None


def get_credentials(*, allow_modify: bool = False) -> Credentials:
    """Return valid Gmail credentials, refreshing or re-prompting as needed."""
    _ensure_paths()
    requested_scopes = MODIFY_SCOPES if allow_modify else READONLY_SCOPES
    creds = _load_existing()

    has_required_scopes = bool(
        creds and set(requested_scopes).issubset(set(creds.scopes or []))
    )

    if creds and creds.valid and has_required_scopes:
        return creds

    if creds and creds.expired and creds.refresh_token and has_required_scopes:
        creds.refresh(Request())
        _save(creds)
        return creds

    flow = InstalledAppFlow.from_client_secrets_file(
        str(_client_secret_path()), requested_scopes
    )
    # Bind to a fixed loopback port so the redirect URL is deterministic.
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=54481,
        bind_addr="127.0.0.1",
        open_browser=True,
        prompt="consent",
    )
    _save(creds)
    print(
        "OAuth complete. Token written to:\n"
        f"  {_token_path()}\n"
        f"  scopes={list(creds.scopes or [])}"
    )
    return creds


def _save(creds: Credentials) -> None:
    token_path = _token_path()
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json())
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass  # best-effort; chmod fails on some filesystems


def authorize(*, allow_modify: bool = False) -> dict[str, Any]:
    """Interactive: prompts the user, persists the token, returns a status dict."""
    creds = get_credentials(allow_modify=allow_modify)
    return {
        "ok": True,
        "scopes": list(creds.scopes or []),
        "expiry": creds.expiry.isoformat() if creds.expiry else None,
        "token_path": str(_token_path()),
    }
