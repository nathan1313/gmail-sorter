"""List-Unsubscribe client: RFC 8058 one-click HTTPS POST, HTTPS/HTTP GET fallback, and mailto: SMTP.

RFC 8058: when a `List-Unsubscribe-Post: List-Unsubscribe=One-Click` header is
present alongside an `https://` URI in `List-Unsubscribe`, the client sends an
HTTP POST with `Content-Type: application/x-www-form-urlencoded` and body
`List-Unsubscribe=One-Click`. Plain `http://` endpoints are never upgraded to
RFC 8058 one-click POST (RFC 8058 Section 3.2 requires HTTPS).

For `mailto:` targets, this module relays through Gmail's SMTP server using the
same XOAUTH2 credentials (requiring `gmail.send` or `mail.google.com` scope; a
read-only token is detected and refused gracefully before attempting SMTP auth).

Default behavior in `sort.py apply` is *dry run*: planned actions are printed
without sending until `--apply` is explicitly supplied.
"""

from __future__ import annotations

import dataclasses
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from typing import Iterable

LIST_UNSUBSCRIBE_POST_HEADER = "List-Unsubscribe-Post"
ONE_CLICK_TOKEN = "list-unsubscribe=one-click"

# Gmail SMTP relay — authenticates with SASL XOAUTH2 (no app-password needed).
GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587


@dataclasses.dataclass
class Action:
    target: str      # the URL or mailto: URI
    method: str      # "POST" | "GET" | "MAILTO"
    reason: str      # human-readable explanation of why this method was chosen
    will_send: bool  # False in --dry-run


def _has_one_click_header(message_headers: dict[str, str]) -> bool:
    """True when `List-Unsubscribe-Post` explicitly advertises `List-Unsubscribe=One-Click`."""
    for key, value in message_headers.items():
        if key.lower() == LIST_UNSUBSCRIBE_POST_HEADER.lower():
            if isinstance(value, str) and ONE_CLICK_TOKEN in value.lower():
                return True
    return False


def plan_actions(message_headers: dict[str, str], list_unsubscribe: Iterable[str]) -> list[Action]:
    """Inspect `List-Unsubscribe` + `List-Unsubscribe-Post` and plan safe actions."""
    has_one_click = _has_one_click_header(message_headers)
    actions: list[Action] = []

    for raw in list_unsubscribe:
        # Strip angle brackets (RFC 2369 wraps URIs in <...>) before dispatching.
        token = raw.strip()
        if token.startswith("<") and token.endswith(">"):
            token = token[1:-1].strip()
        if not token:
            continue

        parsed = urllib.parse.urlparse(token)
        scheme = parsed.scheme.lower()

        if scheme == "mailto":
            # Require a non-empty recipient address in mailto:<addr>
            if not parsed.path or "@" not in parsed.path:
                continue
            actions.append(Action(
                target=token,
                method="MAILTO",
                reason="mailto: address present; will send unsubscribe email",
                will_send=False,
            ))
        elif scheme == "https":
            if not parsed.netloc:
                continue
            actions.append(Action(
                target=token,
                method="POST" if has_one_click else "GET",
                reason=(
                    "https + List-Unsubscribe-Post one-click; send RFC 8058 POST"
                    if has_one_click
                    else "https fallback (no one-click header); GET may not unsubscribe"
                ),
                will_send=False,
            ))
        elif scheme == "http":
            if not parsed.netloc:
                continue
            # RFC 8058 requires HTTPS for one-click POST; downgrade plain HTTP to GET fallback.
            actions.append(Action(
                target=token,
                method="GET",
                reason="http fallback (RFC 8058 one-click requires https); GET may not unsubscribe",
                will_send=False,
            ))
        else:
            # Ignore unsafe or unsupported schemes (javascript:, file:, tel:, sms:, ftp:, etc.)
            continue
    return actions


def _post_one_click(url: str) -> tuple[int, str]:
    """RFC 8058 one-click unsubscribe: form-encoded `List-Unsubscribe=One-Click` POST.

    Some ESP endpoints reply with HTTP 307 redirects to a confirmation page
    that completes the unsubscribe. Using an opener with `HTTPRedirectHandler`
    follows redirects transparently.
    """
    req = urllib.request.Request(
        url,
        data=b"List-Unsubscribe=One-Click",
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "List-Unsubscribe": "One-Click",
        },
    )
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        opener = urllib.request.build_opener(
            urllib.request.HTTPRedirectHandler(),
            urllib.request.HTTPSHandler(context=ctx),
        )
        with opener.open(req, timeout=15) as resp:
            return resp.status, resp.read(500).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, str(e)
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def _get(url: str) -> tuple[int, str]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            return resp.status, resp.read(500).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, str(e)
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def _resolve_from_addr(from_addr: str | None, creds: object) -> str | None:
    """Resolve the sender address from explicit arg, env var, or OAuth credentials."""
    if from_addr:
        return from_addr
    env_from = os.environ.get("GMAIL_SORTER_FROM_ADDR")
    if env_from:
        return env_from
    id_token = getattr(creds, "_id_token", None)
    if isinstance(id_token, dict) and id_token.get("email"):
        return str(id_token["email"])
    account = getattr(creds, "account", None)
    if account:
        return str(account)
    try:
        from .auth import _token_path
        token_path = _token_path()
        if token_path.exists():
            tok = json.loads(token_path.read_text())
            if tok.get("account"):
                return str(tok["account"])
    except Exception:
        pass
    return None


def _send_mailto(raw_mailto: str, from_addr: str | None = None) -> tuple[bool, str]:
    """Send an unsubscribe email via Gmail's SMTP relay using XOAUTH2."""
    from .auth import get_credentials

    creds = get_credentials()
    scopes = set(creds.scopes or [])
    if (
        "https://mail.google.com/" not in scopes
        and "https://www.googleapis.com/auth/gmail.send" not in scopes
    ):
        return False, (
            "skipped: read-only token cannot relay SMTP. "
            "Re-consent with gmail.send or mail.google.com scope to enable mailto: sends."
        )

    from_addr_real = _resolve_from_addr(from_addr, creds)
    if not from_addr_real:
        return False, (
            "skipped: could not determine From address; "
            "pass --from-addr or set GMAIL_SORTER_FROM_ADDR."
        )

    parsed = urllib.parse.urlparse(raw_mailto)
    to_addr = parsed.path
    if not to_addr or "@" not in to_addr:
        return False, f"skipped: invalid mailto target {raw_mailto!r}"

    subject_qs = urllib.parse.parse_qs(parsed.query).get("subject", ["Unsubscribe"])
    subject = subject_qs[0] if subject_qs else "Unsubscribe"

    msg = EmailMessage()
    msg["From"] = from_addr_real
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content("Please unsubscribe this address.\n")

    def make_xoauth2_string() -> str:
        return f"user={from_addr_real}\x01auth=Bearer {creds.token}\x01\x01"

    ctx = ssl.create_default_context()
    try:
        with smtplib.SMTP(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=15) as s:
            s.starttls(context=ctx)
            s.ehlo()
            s.auth("XOAUTH2", make_xoauth2_string, initial_response_ok=True)
            s.send_message(msg)
        return True, "sent via Gmail SMTP"
    except smtplib.SMTPAuthenticationError as e:
        err = e.smtp_error
        err_str = err.decode(errors="replace") if isinstance(err, bytes) else str(err)
        return False, f"SMTPAuthenticationError: {e.smtp_code} {err_str}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def execute(action: Action, *, from_addr: str | None = None) -> dict:
    """Run a single planned action. Returns a structured result dict."""
    if action.method == "POST":
        code, body = _post_one_click(action.target)
        ok = 200 <= code < 400  # 2xx + 3xx (redirects followed) count as ok
        return {"target": action.target, "method": "POST", "ok": ok, "code": code, "body": body[:200]}
    if action.method == "GET":
        code, body = _get(action.target)
        ok = 200 <= code < 300
        return {"target": action.target, "method": "GET", "ok": ok, "code": code, "body": body[:200]}
    if action.method == "MAILTO":
        ok, note = _send_mailto(action.target, from_addr=from_addr)
        return {"target": action.target, "method": "MAILTO", "ok": ok, "note": note}
    return {"target": action.target, "method": action.method, "ok": False, "note": "unknown method"}
