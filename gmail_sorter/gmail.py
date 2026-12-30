"""Thin Gmail API wrapper: list unread, fetch metadata + body, parse unsubscribe."""

from __future__ import annotations

import base64
import dataclasses
import email.utils
import html as htmllib
import re
from typing import Iterable

from googleapiclient.discovery import build

from .auth import get_credentials

GMAIL_SERVICE_NAME = "gmail"
GMAIL_SERVICE_VERSION = "v1"


@dataclasses.dataclass
class Message:
    id: str
    thread_id: str
    subject: str
    from_addr: str
    from_name: str
    date: str
    list_id: str | None
    list_unsubscribe: list[str]  # List-Unsubscribe values (mailto: + https://)
    body_plain: str  # plain-text body extracted from MIME tree

    def to_state(self, max_body_chars: int = 1800) -> dict:
        """Build the observation the model will score."""
        truncated = self.body_plain.strip()
        if len(truncated) > max_body_chars:
            truncated = truncated[:max_body_chars] + "…"
        return {
            "subject": self.subject,
            "from": f"{self.from_name} <{self.from_addr}>" if self.from_name else self.from_addr,
            "date": self.date,
            "list_id": self.list_id,
            "body": truncated,
        }


def _service():
    creds = get_credentials()
    return build(GMAIL_SERVICE_NAME, GMAIL_SERVICE_VERSION, credentials=creds, cache_discovery=False)


def has_modify_scope() -> bool:
    """True when the current token grants gmail.modify (needed for delete + trash)."""
    try:
        creds = get_credentials()
        return "https://www.googleapis.com/auth/gmail.modify" in (creds.scopes or [])
    except Exception:
        return False


def search_message_ids(query: str, limit: int = 500) -> list[str]:
    """Paginated `users.messages.list` for any Gmail search query.

    Used by `sort.py delete` and `bin/gmail search` to find matching messages
    across the entire mailbox (not just INBOX, not just unread).
    """
    svc = _service()
    out: list[str] = []
    page_token: str | None = None
    while True:
        resp = svc.users().messages().list(
            userId="me", q=query, maxResults=min(limit - len(out), 500), pageToken=page_token
        ).execute()
        out.extend(m["id"] for m in resp.get("messages", []))
        if len(out) >= limit or not resp.get("nextPageToken"):
            break
        page_token = resp["nextPageToken"]
    return out[:limit]


def trash(message_ids: list[str], batch_size: int = 1000) -> dict:
    """Move messages to Gmail's Trash folder (recoverable for 30 days).

    Uses `users.messages.batchModify` with `addLabelIds=['TRASH']` and
    `removeLabelIds=['INBOX']`. Gmail auto-purges Trash after 30 days.

    Gmail's batch API caps at 1000 IDs per call, so large jobs are chunked.
    """
    svc = _service()
    moved = 0
    failures: list[tuple[str, str]] = []
    for i in range(0, len(message_ids), batch_size):
        chunk = message_ids[i : i + batch_size]
        try:
            svc.users().messages().batchModify(
                userId="me",
                body={
                    "ids": chunk,
                    "addLabelIds": ["TRASH"],
                    "removeLabelIds": ["INBOX"],
                },
            ).execute()
            moved += len(chunk)
        except Exception as exc:
            failures.append((f"{chunk[0]}..{chunk[-1]}", str(exc)))
    return {"moved": moved, "failures": failures}


def sender_census(query: str | None = None, max_total: int = 50000) -> dict[str, int]:
    """Walk the entire mailbox (or `query` subset) and return a frequency map
    of bare sender email addresses.

    Gmail does not expose a server-side `group by from:`, so this paginates
    `users.messages.list` and fetches each message's `From` header using
    `format=metadata` to keep payloads small.

    Default query when none given: `in:anywhere -in:trash -in:spam`.
    """
    svc = _service()
    if query is None:
        query = "in:anywhere -in:trash -in:spam"
    out: dict[str, int] = {}
    page_token: str | None = None
    fetched = 0
    while True:
        remaining = max_total - fetched
        if remaining <= 0:
            break
        kwargs = {
            "userId": "me",
            "maxResults": min(remaining, 500),
            "pageToken": page_token,
            "q": query,
        }
        resp = svc.users().messages().list(**kwargs).execute()
        msg_refs = resp.get("messages", [])
        if not msg_refs:
            break
        for ref in msg_refs:
            if fetched >= max_total:
                break
            mid = ref["id"]
            fetched += 1
            try:
                m = svc.users().messages().get(
                    userId="me",
                    id=mid,
                    format="metadata",
                    metadataHeaders=["From"],
                ).execute()
                hdrs = m.get("payload", {}).get("headers", [])
                from_hdr = next((h["value"] for h in hdrs if h["name"].lower() == "from"), "")
                if not from_hdr:
                    continue
                addr = _extract_bare_addr(from_hdr)
                if addr:
                    out[addr] = out.get(addr, 0) + 1
            except Exception as exc:
                # Skip individual failures; they shouldn't block the census.
                print(f"WARN: census fetch {mid} failed: {exc}", flush=True)
        if fetched >= max_total:
            break
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


_ANGLE_ADDR_RE = re.compile(r"<([^>]+)>")
_BARE_ADDR_RE = re.compile(r"([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})")


def _extract_bare_addr(from_header: str) -> str:
    """`Display Name <addr@host>` -> `addr@host` (lowercased)."""
    m = _ANGLE_ADDR_RE.search(from_header)
    if m:
        return m.group(1).strip().lower()
    m = _BARE_ADDR_RE.search(from_header)
    return m.group(1).strip().lower() if m else ""


def list_unread(limit: int = 50, query: str | None = None) -> list[str]:
    """Return up to `limit` unread message IDs in INBOX."""
    svc = _service()
    q = query or "is:unread in:inbox"
    out: list[str] = []
    page_token: str | None = None
    while True:
        resp = svc.users().messages().list(
            userId="me", q=q, maxResults=min(limit - len(out), 100), pageToken=page_token
        ).execute()
        out.extend(m["id"] for m in resp.get("messages", []))
        if len(out) >= limit or not resp.get("nextPageToken"):
            break
        page_token = resp["nextPageToken"]
    return out[:limit]


def list_recent(limit: int = 20, query: str | None = None) -> list[dict]:
    """Return up to `limit` recent messages as lightweight metadata dicts.

    Each entry has keys: id, threadId, subject, from, date, snippet.
    """
    svc = _service()
    q = query or "in:inbox"
    out: list[dict] = []
    page_token: str | None = None
    while True:
        resp = svc.users().messages().list(
            userId="me", q=q, maxResults=min(limit - len(out), 100), pageToken=page_token
        ).execute()
        for ref in resp.get("messages", []):
            mid = ref["id"]
            meta = svc.users().messages().get(
                userId="me",
                id=mid,
                format="metadata",
                metadataHeaders=["Subject", "From", "Date"],
            ).execute()
            hdrs = {h["name"].lower(): h["value"] for h in meta.get("payload", {}).get("headers", [])}
            out.append({
                "id": mid,
                "threadId": meta.get("threadId", ""),
                "subject": hdrs.get("subject", ""),
                "from": hdrs.get("from", ""),
                "date": hdrs.get("date", ""),
                "snippet": meta.get("snippet", ""),
            })
        if len(out) >= limit or not resp.get("nextPageToken"):
            break
        page_token = resp["nextPageToken"]
    return out[:limit]


def _decode_part(data: str | None) -> str:
    if not data:
        return ""
    # Pad base64url strings if Gmail omits trailing '=' padding.
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("utf-8"))
    return raw.decode("utf-8", errors="replace")


def _extract_plain(payload: dict) -> str:
    """Walk the MIME tree and prefer `text/plain`, falling back to stripped `text/html`."""
    plain = _find_mime_part(payload, "text/plain")
    if plain:
        return plain
    html = _find_mime_part(payload, "text/html")
    if html:
        return _html_to_text(html)
    return ""


def _find_mime_part(payload: dict, prefix: str) -> str:
    if payload.get("mimeType", "").lower().startswith(prefix) and payload.get("body", {}).get("data"):
        return _decode_part(payload["body"]["data"])
    for part in payload.get("parts", []) or []:
        text = _find_mime_part(part, prefix)
        if text:
            return text
    return ""


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _html_to_text(html: str) -> str:
    txt = _TAG_RE.sub(" ", html)
    txt = htmllib.unescape(txt)
    return _WS_RE.sub(" ", txt).strip()


def _split_unsubscribe(value: str) -> list[str]:
    """Parse a comma-separated `List-Unsubscribe` header, stripping `<...>`."""
    out: list[str] = []
    for token in value.split(","):
        token = token.strip()
        if token.startswith("<") and token.endswith(">"):
            token = token[1:-1].strip()
        if token:
            out.append(token)
    return out


def fetch(message_id: str) -> Message:
    svc = _service()
    raw = svc.users().messages().get(userId="me", id=message_id, format="full").execute()
    payload = raw.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}

    from_header = headers.get("from", "")
    from_name, from_addr = email.utils.parseaddr(from_header)

    list_unsub_raw = headers.get("list-unsubscribe", "")
    list_unsubscribe = _split_unsubscribe(list_unsub_raw) if list_unsub_raw else []

    return Message(
        id=raw["id"],
        thread_id=raw.get("threadId", ""),
        subject=headers.get("subject", ""),
        from_addr=from_addr,
        from_name=from_name,
        date=headers.get("date", ""),
        list_id=headers.get("list-id"),
        list_unsubscribe=list_unsubscribe,
        body_plain=_extract_plain(payload),
    )


def fetch_raw(message_id: str) -> bytes:
    """Return the RFC822 source bytes for a message (the raw `.eml` content)."""
    svc = _service()
    resp = svc.users().messages().get(userId="me", id=message_id, format="raw").execute()
    data = resp["raw"]
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8"))


def iter_unread(limit: int = 50, query: str | None = None) -> Iterable[Message]:
    for mid in list_unread(limit=limit, query=query):
        try:
            yield fetch(mid)
        except Exception as exc:
            # Don't let one bad message kill the run; surface on stdout/stderr.
            print(f"WARN: fetch {mid} failed: {exc}", flush=True)


def list_unread_after(limit: int = 50, after_date: str | None = None) -> list[str]:
    """`after_date` is Gmail's `YYYY/MM/DD` format."""
    q = "is:unread in:inbox"
    if after_date:
        q += f" after:{after_date}"
    return list_unread(limit=limit, query=q)
