#!/usr/bin/env python3
"""sort.py — Local System 1 Gmail sorter CLI.

Subcommands:
  auth       Run OAuth flow and persist the Gmail token (read-only by default).
  classify   Walk unread INBOX, score each via Laya, log to logs/decisions.jsonl.
  apply      Read logs/decisions.jsonl, send unsubscribe actions (dry-run by default).
  bench      Run a quick latency check on the local model.
  census     Walk the mailbox and aggregate message counts per sender.
  delete     Move messages from a sender to Gmail Trash (dry-run unless confirmed).
  selfcheck  Verify laya binary + model file + python deps are all in place.

Environment overrides:
  GMAIL_SORTER_LAYA_BIN    Path to the `laya` executable (default: bin/laya or PATH)
  GMAIL_SORTER_MODEL       Path to the GGUF model (default: models/laya_english_f16.gguf)
  GMAIL_SORTER_PRESET      Laya preset name (default: email)
  GMAIL_SORTER_LOG         Decision audit log path (default: logs/decisions.jsonl)
  GMAIL_SORTER_TOKEN_DIR   OAuth credentials & token directory (default: tokens/)
  GMAIL_SORTER_SENDERS     Allow/block/keyword rules JSON (default: tokens/senders.json)
  GMAIL_SORTER_FROM_ADDR   Optional From address for mailto: unsubscribes
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import pathlib
import sys
import time

from gmail_sorter import auth, classify, gmail, senders, unsubscribe

REPO_ROOT = pathlib.Path(__file__).resolve().parent
DEFAULT_LOG = pathlib.Path(
    os.environ.get("GMAIL_SORTER_LOG", REPO_ROOT / "logs" / "decisions.jsonl")
).expanduser()


def cmd_auth(args: argparse.Namespace) -> int:
    status = auth.authorize(allow_modify=args.modify)
    print(json.dumps(status, indent=2))
    return 0


def cmd_selfcheck(args: argparse.Namespace) -> int:
    problems: list[str] = []
    laya_bin = classify.resolve_laya_bin()
    model_path = classify.resolve_model_path()

    if not laya_bin.exists():
        problems.append(
            f"missing laya binary at {laya_bin} — install ggmlc/laya on PATH, "
            "place at bin/laya, or set GMAIL_SORTER_LAYA_BIN"
        )
    elif not os.access(laya_bin, os.X_OK):
        problems.append(f"laya binary at {laya_bin} is not executable")
    if not model_path.exists():
        problems.append(
            f"missing model at {model_path} — run `bash scripts/download_model.sh`"
        )
    try:
        import googleapiclient  # noqa: F401
    except ImportError:
        problems.append(
            "google-api-python-client not installed — run `pip install -r requirements.txt`"
        )
    if problems:
        print("SELFCHECK FAIL", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print(f"OK  laya: {laya_bin}")
    print(f"OK  model: {model_path} ({model_path.stat().st_size / 1e6:.1f} MB)")
    print("OK  python deps installed")
    return 0


def cmd_classify(args: argparse.Namespace) -> int:
    log_path = pathlib.Path(args.log).expanduser()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    spam_count = 0
    override_count = 0
    threshold = args.threshold

    # Dedupe against existing log entries: skip message_ids already scored.
    seen_ids: set[str] = set()
    if log_path.exists():
        for line in log_path.read_text().splitlines():
            try:
                seen_ids.add(json.loads(line)["message_id"])
            except Exception:
                pass

    started = time.time()
    with log_path.open("a") as fp:
        for msg in gmail.iter_unread(limit=args.limit, query=args.query):
            if msg.id in seen_ids:
                continue
            try:
                result = classify.classify(msg.to_state())
            except Exception as exc:
                print(f"WARN: classify {msg.id} failed: {exc}", file=sys.stderr)
                continue
            override = senders.apply(
                msg.from_addr,
                result,
                spam_threshold=threshold,
                subject=msg.subject,
            )
            decision = {
                "ts": time.time(),
                "message_id": msg.id,
                "thread_id": msg.thread_id,
                "subject": msg.subject,
                "from": f"{msg.from_name} <{msg.from_addr}>" if msg.from_name else msg.from_addr,
                "date": msg.date,
                "list_unsubscribe": msg.list_unsubscribe,
                "list_id": msg.list_id,
                "result": result,
                "summary": classify.summary_row(msg.to_state(), result),
                "is_likely_spam": override["is_likely_spam"],
                "is_likely_phishing": override["is_likely_phishing"],
                "spam_threshold": threshold,
                "override": override["override"],
                "override_reason": override["reason"],
            }
            fp.write(json.dumps(decision) + "\n")
            fp.flush()
            count += 1
            if decision["is_likely_spam"]:
                spam_count += 1
            if override["override"]:
                override_count += 1
            s = decision["summary"]
            tag = "SPAM" if decision["is_likely_spam"] else "ok  "
            ov = f"  [{override['override']}]" if override["override"] else ""
            phish = (
                "  PHISH?"
                if decision["is_likely_phishing"] and not decision["is_likely_spam"]
                else ""
            )
            spam_val = s["is_spam"] if s["is_spam"] is not None else 0.0
            phish_val = s["is_phishing"] if s["is_phishing"] is not None else 0.0
            urg_val = s["urgency"] if s["urgency"] is not None else 0.0
            print(
                f"[{tag}]{ov}{phish} {msg.subject[:45]:<45}  "
                f"cat={str(s['category'] or '-'):<8}  spam={spam_val:.2f}  "
                f"phish={phish_val:.2f}  urg={urg_val:.2f}"
            )
    elapsed = time.time() - started
    print(
        f"\nProcessed {count} message(s) in {elapsed:.1f}s — "
        f"flagged {spam_count} as spam ({override_count} via override)."
    )
    print(f"Log: {log_path}")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    log_path = pathlib.Path(args.log).expanduser()
    if not log_path.exists():
        print(f"no log at {log_path} — run `sort.py classify` first", file=sys.stderr)
        return 1
    sent = 0
    skipped = 0
    for line in log_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if not row.get("is_likely_spam"):
            continue
        # Safety net: re-check allowlist at apply time in case senders.json was
        # updated after the decision log was written.
        ovr = senders.apply(row.get("from", ""), {}, subject=row.get("subject", ""))
        if ovr["override"] == "allow":
            print(
                f"  [skip] {row['message_id']}  {row.get('subject', '')[:50]:<50}  "
                f"allow: {ovr['reason']}"
            )
            continue
        headers = (
            {"List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
            if any(u.startswith("https://") for u in row.get("list_unsubscribe", []))
            else {}
        )
        actions = unsubscribe.plan_actions(headers, row.get("list_unsubscribe", []))
        if not actions:
            print(f"  [skip] {row['message_id']}  no List-Unsubscribe header")
            skipped += 1
            continue
        for a in actions:
            label = f"[dry-run] {a.method:6s} {a.target}"
            if args.apply:
                result = unsubscribe.execute(a, from_addr=args.from_addr)
                label = f"[{'ok ' if result.get('ok') else 'FAIL'}] {a.method:6s} {a.target}  {result}"
                sent += 1
            print(f"  {row['message_id']}  {row.get('subject', '')[:50]:<50}  {label}")
    print(
        f"\nDone. Sent {sent} request(s). "
        f"Skipped {skipped} message(s) without unsubscribe header."
    )
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    sample = {
        "subject": "50% off — limited time offer just for you",
        "from": "Promotions <promo@example.com>",
        "body": "Don't miss our biggest sale of the year. Use code BIGSALE at checkout.",
    }
    runs = max(1, args.runs)
    latencies: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        classify.classify(sample)
        latencies.append((time.perf_counter() - t0) * 1000)
    avg = sum(latencies) / len(latencies)
    print(f"runs={runs}  avg={avg:.1f}ms  min={min(latencies):.1f}ms  max={max(latencies):.1f}ms")
    return 0


def cmd_census(args: argparse.Namespace) -> int:
    """Walk the mailbox and report per-sender message counts."""
    print(
        f"Walking mailbox (max {args.max} messages, "
        f"query={args.query or 'in:anywhere -in:trash -in:spam'})…"
    )
    started = time.time()
    counts = gmail.sender_census(query=args.query, max_total=args.max)
    elapsed = time.time() - started
    total_msgs = sum(counts.values())
    unique_senders = len(counts)
    print(f"\nDone in {elapsed:.1f}s. {total_msgs} messages from {unique_senders} unique senders.\n")

    rows = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)

    if args.out:
        with open(args.out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["sender", "count"])
            for addr, n in rows:
                w.writerow([addr, n])
        print(f"Wrote {args.out}")
    else:
        print(f"{'count':>6}  sender")
        print(f"{'-----':>6}  ------")
        for addr, n in rows[:50]:
            print(f"{n:>6}  {addr}")
        if len(rows) > 50:
            print(
                f"\n... {len(rows) - 50} more. Re-run with --out <file>.csv for the full list."
            )
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    """Move every message matching a sender address to Gmail Trash.

    Default: dry-run. Counts and shows a sample of matches, no side effects.
    Pass `--confirm "DELETE <sender>"` to actually move them.
    """
    if not gmail.has_modify_scope():
        print(
            "ERROR: gmail.modify scope not granted.\n"
            "  Re-consent with modify scope enabled:\n"
            "    python3 sort.py auth --modify\n"
            "  Ensure https://www.googleapis.com/auth/gmail.modify is allowed on\n"
            "  your OAuth consent screen in Google Cloud Console.",
            file=sys.stderr,
        )
        return 2

    sender = args.sender.strip()
    if not sender or "@" not in sender:
        print(f"ERROR: --sender '{sender}' is not a valid email address", file=sys.stderr)
        return 2

    if args.by_domain:
        _, domain = sender.split("@", 1)
        query = f"from:@{domain}"
        match_description = f"any address at @{domain}"
    else:
        query = f"from:{sender}"
        match_description = f"exact sender {sender}"

    print(f"Searching Gmail for messages matching {match_description}…")
    ids = gmail.search_message_ids(query=query, limit=args.max)
    if not ids:
        print(f"No messages matched {match_description}.")
        return 0

    print(f"  matched: {len(ids)} message(s) (cap was {args.max})")
    if len(ids) >= args.max:
        print(
            f"  WARNING: hit the --max cap of {args.max}. There may be more.\n"
            f"  Re-run with --max {args.max * 5} if you want them all.",
            file=sys.stderr,
        )

    print("\nSample of first 5 matches (subjects):")
    for mid in ids[:5]:
        try:
            msg = gmail.fetch(mid)
            print(f"  - {msg.date}  {msg.subject[:60]:<60}  from={msg.from_addr}")
        except Exception as e:
            print(f"  - {mid}  (fetch failed: {e})")

    expected_confirm = f"DELETE {sender}"
    if not args.confirm:
        print(
            f"\nDRY RUN. No messages moved. To actually trash these {len(ids)} message(s), re-run with:\n"
            f"  python3 sort.py delete --sender {sender}{' --by-domain' if args.by_domain else ''} "
            f"--confirm \"{expected_confirm}\""
        )
        return 0

    if args.confirm != expected_confirm:
        print(
            f"ERROR: --confirm must be the exact string {expected_confirm!r} "
            f"(you passed {args.confirm!r})",
            file=sys.stderr,
        )
        return 2

    print(f"\nMoving {len(ids)} message(s) to Gmail Trash…")
    result = gmail.trash(ids)
    print(f"  moved: {result['moved']}")
    if result["failures"]:
        print(f"  failures: {len(result['failures'])} batch(es)")
        for chunk, err in result["failures"]:
            print(f"    {chunk}: {err}")
    print("Done. Messages are now in Gmail Trash and will auto-purge in 30 days.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sort",
        description="Local System 1 Gmail sorter (Laya GGUF + ggmlc).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_auth = sub.add_parser("auth", help="Run OAuth flow and persist the Gmail token")
    p_auth.add_argument(
        "--modify",
        action="store_true",
        help="Also request gmail.modify scope (only required for `delete`)",
    )
    p_auth.set_defaults(func=cmd_auth)

    p_sc = sub.add_parser("selfcheck", help="Verify laya binary, model file, and Python deps")
    p_sc.set_defaults(func=cmd_selfcheck)

    p_cls = sub.add_parser("classify", help="Score unread INBOX messages and log decisions")
    p_cls.add_argument("--limit", type=int, default=50, help="Max messages to process (default 50)")
    p_cls.add_argument("--query", default=None, help="Gmail search query (default: is:unread in:inbox)")
    p_cls.add_argument(
        "--threshold",
        type=float,
        default=0.55,
        help="Spam probability threshold (default 0.55)",
    )
    p_cls.add_argument("--log", default=str(DEFAULT_LOG), help="JSONL decision log path")
    p_cls.set_defaults(func=cmd_classify)

    p_apply = sub.add_parser("apply", help="Send unsubscribe actions for logged decisions")
    p_apply.add_argument("--apply", action="store_true", help="Actually send (default: dry-run)")
    p_apply.add_argument(
        "--from-addr",
        default=None,
        help="From address for mailto: unsubscribes (defaults to OAuth account or GMAIL_SORTER_FROM_ADDR)",
    )
    p_apply.add_argument("--log", default=str(DEFAULT_LOG), help="JSONL decision log path")
    p_apply.set_defaults(func=cmd_apply)

    p_bench = sub.add_parser("bench", help="Measure end-to-end model latency on a synthetic sample")
    p_bench.add_argument("--runs", type=int, default=5)
    p_bench.set_defaults(func=cmd_bench)

    p_del = sub.add_parser(
        "delete",
        help="Move all messages from a sender to Gmail Trash (recoverable for 30 days)",
    )
    p_del.add_argument(
        "--sender",
        required=True,
        help="Bare email address to match on the From: header (exact match)",
    )
    p_del.add_argument(
        "--by-domain",
        action="store_true",
        help="Match any address at @<domain> instead of exact sender (broader, more risk)",
    )
    p_del.add_argument(
        "--max",
        type=int,
        default=10000,
        help="Safety cap on the number of messages to trash (default 10000)",
    )
    p_del.add_argument(
        "--confirm",
        default=None,
        help="Required to actually move messages. Pass the exact string 'DELETE <sender>' to proceed.",
    )
    p_del.set_defaults(func=cmd_delete)

    p_cen = sub.add_parser("census", help="Walk the mailbox and aggregate message counts per sender")
    p_cen.add_argument(
        "--max",
        type=int,
        default=50000,
        help="Safety cap on messages scanned (default 50000)",
    )
    p_cen.add_argument("--query", default=None, help="Gmail search query (default: all mail)")
    p_cen.add_argument("--out", default=None, help="Write the census to a CSV file instead of stdout")
    p_cen.set_defaults(func=cmd_census)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
