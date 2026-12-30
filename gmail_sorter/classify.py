"""Thin wrapper around the `laya` CLI binary (ggmlc).

Laya is a System 1 typed-decision model: it returns calibrated probabilities
for typed questions in one encoder pass — no autoregressive token generation.
We use it for spam/promo classification via the built-in `email` preset,
which returns these answers per message:

    category         choice: billing | technical | sales | security | hr | other
    is_spam          noul:   0..1 probability this is unwanted / promotional
    is_phishing      noul:   0..1 probability this is phishing
    urgency          score:  0 (no pressure) | 1 (needs reply soon) | 2 (blocking)
    needs_reply      noul:   0..1
    churn_risk       noul:   0..1
    refund_requested noul:   0..1

Why shell out instead of linking ggmlc directly: shelling out to the standalone
`laya` binary keeps the Python package pure-Python, avoids GIL contention with
the Gmail API client, and uses the CLI's structured `--json` contract directly.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LAYA_BIN = _REPO_ROOT / "bin" / "laya"
DEFAULT_MODEL = _REPO_ROOT / "models" / "laya_english_f16.gguf"
DEFAULT_PRESET = "email"


def resolve_laya_bin() -> pathlib.Path:
    """Locate the `laya` binary: env override -> repo `bin/laya` -> `$PATH`."""
    env_bin = os.environ.get("GMAIL_SORTER_LAYA_BIN")
    if env_bin:
        return pathlib.Path(env_bin).expanduser()
    if LAYA_BIN.exists():
        return LAYA_BIN
    on_path = shutil.which("laya")
    if on_path:
        return pathlib.Path(on_path)
    return LAYA_BIN


def resolve_model_path() -> pathlib.Path:
    """Locate the GGUF model: `GMAIL_SORTER_MODEL` env var -> repo `models/`."""
    env_model = os.environ.get("GMAIL_SORTER_MODEL")
    if env_model:
        return pathlib.Path(env_model).expanduser()
    return DEFAULT_MODEL


def classify(
    state: dict,
    *,
    model: pathlib.Path | None = None,
    preset: str | None = None,
    device: str = "auto",
    timeout: float = 60.0,
    laya_bin: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Run `laya decide --json` and return the parsed result dict.

    We rely on the *built-in* preset (no `--questions`). Overriding the
    question map with a custom one disables the preset's options/labels.

    Stderr from laya (Metal/GPU pipeline compile noise, etc.) is discarded
    unless the process exits non-zero, in which case both are surfaced.
    """
    binary = laya_bin or resolve_laya_bin()
    model_path = model or resolve_model_path()
    preset_name = preset or os.environ.get("GMAIL_SORTER_PRESET", DEFAULT_PRESET)

    if not binary.exists():
        raise FileNotFoundError(
            f"laya binary not found at {binary}. "
            "Install `laya` from ggmlc releases onto PATH, place it at bin/laya, "
            "or set GMAIL_SORTER_LAYA_BIN."
        )
    if not model_path.exists():
        raise FileNotFoundError(
            f"model not found at {model_path}. "
            "Run `bash scripts/download_model.sh` or set GMAIL_SORTER_MODEL."
        )

    cmd = [
        str(binary),
        "decide",
        str(model_path),
        "--preset",
        preset_name,
        "--device",
        device,
        "--json",
        "--state",
        json.dumps(state),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"laya decide failed (rc={proc.returncode}):\n"
            f"  stdout: {proc.stdout[:500]}\n  stderr: {proc.stderr[:500]}"
        )
    out = proc.stdout.strip()
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"laya decide returned invalid JSON: {exc}\n  stdout: {out[:500]}"
        ) from exc


def is_likely_spam(result: dict, *, spam_threshold: float = 0.55) -> bool:
    """Decision policy based on the email preset's `is_spam` noul.

    Reads `answers.is_spam.noul` (calibrated 0..1 probability). Threshold-only;
    phishing is surfaced separately via `is_likely_phishing` so promotional
    mail doesn't collapse into a phishing flag.
    """
    answers = result.get("answers", {})
    spam = answers.get("is_spam", {}).get("noul")
    return isinstance(spam, (int, float)) and spam >= spam_threshold


def is_likely_phishing(result: dict, *, threshold: float = 0.55) -> bool:
    """Separate signal for `is_phishing.noul` — surfaced for manual review
    rather than auto-unsubscribe."""
    answers = result.get("answers", {})
    phish = answers.get("is_phishing", {}).get("noul")
    return isinstance(phish, (int, float)) and phish >= threshold


def summary_row(state: dict, result: dict) -> dict:
    """Flatten the rich result into the columns we log + display."""
    answers = result.get("answers", {})
    return {
        "category": answers.get("category", {}).get("choice"),
        "is_spam": answers.get("is_spam", {}).get("noul"),
        "is_phishing": answers.get("is_phishing", {}).get("noul"),
        "urgency": answers.get("urgency", {}).get("score"),
        "needs_reply": answers.get("needs_reply", {}).get("noul"),
        "churn_risk": answers.get("churn_risk", {}).get("noul"),
        "refund_requested": answers.get("refund_requested", {}).get("noul"),
        "latency_ms": result.get("usage", {}).get("latency_ms"),
    }
