"""Per-sender allow/block and optional subject-keyword overrides applied after Laya.

These rules let you hard-override the model's `is_likely_spam` call without
retuning the global threshold — useful for transactional senders the model
occasionally flags, or persistent senders it under-flags.

The match key is the bare lowercase email address (not the display name and
not the domain, so shared relays are not over-matched).

Rules are read from `tokens/senders.json` (gitignored, recommended mode 0600)
or the path in `GMAIL_SORTER_SENDERS`. Example JSON schema:

    {
      "allow": ["receipts@example.com", "alerts@example.org"],
      "block": ["promo@spammer.example"],
      "subject_keywords": ["exclusive offer"]
    }
"""

from __future__ import annotations

import json
import os
import pathlib
import re

DEFAULT_PATH = pathlib.Path(__file__).resolve().parent.parent / "tokens" / "senders.json"

DEFAULT_ALLOWLIST: list[str] = []
DEFAULT_BLOCKLIST: list[str] = []
DEFAULT_SUBJECT_KEYWORDS: list[str] = []


def _path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("GMAIL_SORTER_SENDERS", DEFAULT_PATH)).expanduser()


_ADDR_RE = re.compile(r"<([^>]+)>|([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})")


def extract_address(value: str) -> str:
    """Pull a bare lowercase email address from `<user@host>` or a free-form string."""
    if not value:
        return ""
    for m in _ADDR_RE.finditer(value):
        addr = m.group(1) or m.group(2)
        if addr:
            return addr.lower().strip()
    return ""


def load_rules() -> tuple[set[str], set[str], list[str]]:
    """Return `(allow, block, subject_keywords)` from config, or empty defaults."""
    p = _path()
    if not p.exists():
        return set(DEFAULT_ALLOWLIST), set(DEFAULT_BLOCKLIST), list(DEFAULT_SUBJECT_KEYWORDS)
    try:
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return set(DEFAULT_ALLOWLIST), set(DEFAULT_BLOCKLIST), list(DEFAULT_SUBJECT_KEYWORDS)
        allow = {extract_address(a) for a in data.get("allow", []) if isinstance(a, str)} | set(DEFAULT_ALLOWLIST)
        block = {extract_address(a) for a in data.get("block", []) if isinstance(a, str)} | set(DEFAULT_BLOCKLIST)
        allow.discard("")
        block.discard("")
        raw_kw = data.get("subject_keywords", [])
        keywords = list(DEFAULT_SUBJECT_KEYWORDS)
        if isinstance(raw_kw, list):
            keywords.extend(k.strip() for k in raw_kw if isinstance(k, str) and k.strip())
        return allow, block, keywords
    except (json.JSONDecodeError, OSError):
        return set(DEFAULT_ALLOWLIST), set(DEFAULT_BLOCKLIST), list(DEFAULT_SUBJECT_KEYWORDS)


def load() -> tuple[set[str], set[str]]:
    """Return `(allow, block)` sets. Falls back to defaults if config is missing."""
    allow, block, _ = load_rules()
    return allow, block


def _has_subject_keyword(subject: str, keywords: list[str]) -> bool:
    if not subject or not keywords:
        return False
    lowered = subject.lower()
    return any(kw.lower() in lowered for kw in keywords)


def apply(
    from_addr: str,
    model_decision: dict,
    *,
    spam_threshold: float = 0.55,
    phishing_threshold: float = 0.55,
    subject: str = "",
) -> dict:
    """Overlay allow/block/keyword rules on top of the model output.

    Returns a dict with:
        is_likely_spam: bool
        is_likely_phishing: bool
        override: "allow" | "block" | "subject_keyword" | None
        reason: str
    """
    addr = extract_address(from_addr)
    allow, block, subject_keywords = load_rules()

    answers = model_decision.get("answers", {})
    spam_noul = answers.get("is_spam", {}).get("noul")
    phish_noul = answers.get("is_phishing", {}).get("noul")

    base_spam = isinstance(spam_noul, (int, float)) and (spam_noul >= spam_threshold)
    base_phish = isinstance(phish_noul, (int, float)) and (phish_noul >= phishing_threshold)

    if addr and addr in allow:
        return {
            "is_likely_spam": False,
            "is_likely_phishing": False,
            "override": "allow",
            "reason": f"allowlist hit: {addr}",
        }
    if addr and addr in block:
        return {
            "is_likely_spam": True,
            "is_likely_phishing": base_phish,
            "override": "block",
            "reason": f"blocklist hit: {addr}",
        }
    if addr and subject and _has_subject_keyword(subject, subject_keywords):
        return {
            "is_likely_spam": True,
            "is_likely_phishing": base_phish,
            "override": "subject_keyword",
            "reason": f"subject keyword hit on {addr}: '{subject[:60]}'",
        }
    return {
        "is_likely_spam": base_spam,
        "is_likely_phishing": base_phish,
        "override": None,
        "reason": "model decision (no override)",
    }
