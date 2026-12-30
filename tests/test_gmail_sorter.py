"""Offline pytest suite for gmail-sorter using synthetic fixtures and mocks."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

import sort as sort_cli
from gmail_sorter import classify, gmail, senders, unsubscribe

FIXTURES_PATH = pathlib.Path(__file__).resolve().parent / "fixtures" / "sample_messages.json"
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def fixtures() -> dict:
    return json.loads(FIXTURES_PATH.read_text())


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


# ---------------------------------------------------------------------------
# unsubscribe.py — RFC 8058 parsing, safety checks, and mocked execution
# ---------------------------------------------------------------------------


class TestUnsubscribe:
    def test_rfc8058_one_click_https_post_and_mailto(self):
        headers = {"List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        targets = [
            "<https://promo.example.com/unsub?id=123>",
            "<mailto:unsub@promo.example.com?subject=unsubscribe>",
        ]
        actions = unsubscribe.plan_actions(headers, targets)
        assert len(actions) == 2
        assert actions[0].method == "POST"
        assert actions[0].target == "https://promo.example.com/unsub?id=123"
        assert actions[0].will_send is False
        assert actions[1].method == "MAILTO"
        assert actions[1].target == "mailto:unsub@promo.example.com?subject=unsubscribe"

    def test_plain_http_never_upgrades_to_rfc8058_post(self):
        headers = {"List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        actions = unsubscribe.plan_actions(headers, ["<http://legacy.example.com/unsub>"])
        assert len(actions) == 1
        assert actions[0].method == "GET"
        assert "requires https" in actions[0].reason.lower()

    def test_https_without_one_click_header_uses_get_fallback(self):
        actions = unsubscribe.plan_actions({}, ["https://promo.example.com/unsub"])
        assert len(actions) == 1
        assert actions[0].method == "GET"

    def test_case_insensitive_one_click_header_and_invalid_value(self):
        ok_actions = unsubscribe.plan_actions(
            {"list-unsubscribe-post": "list-unsubscribe=one-click"},
            ["https://promo.example.com/unsub"],
        )
        assert ok_actions[0].method == "POST"

        bad_val_actions = unsubscribe.plan_actions(
            {"List-Unsubscribe-Post": "something-else"},
            ["https://promo.example.com/unsub"],
        )
        assert bad_val_actions[0].method == "GET"

    def test_unsafe_and_unsupported_schemes_are_ignored(self):
        targets = [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://files.example.com/unsub",
            "tel:+15550100",
            "sms:+15550100",
            "mailto:not-an-email",
            "https://",
            "",
        ]
        actions = unsubscribe.plan_actions(
            {"List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
            targets,
        )
        assert actions == []

    def test_execute_post_and_get_mocked(self):
        post_action = unsubscribe.Action(
            target="https://promo.example.com/unsub",
            method="POST",
            reason="test",
            will_send=True,
        )
        with mock.patch.object(unsubscribe, "_post_one_click", return_value=(202, "Accepted")):
            res = unsubscribe.execute(post_action)
        assert res["ok"] is True
        assert res["code"] == 202
        assert res["method"] == "POST"

        get_action = unsubscribe.Action(
            target="https://promo.example.com/unsub",
            method="GET",
            reason="test",
            will_send=True,
        )
        with mock.patch.object(unsubscribe, "_get", return_value=(500, "Server Error")):
            res = unsubscribe.execute(get_action)
        assert res["ok"] is False
        assert res["code"] == 500

    def test_execute_mailto_refuses_readonly_scope(self):
        fake_creds = SimpleNamespace(
            scopes=["https://www.googleapis.com/auth/gmail.readonly"],
            token="fake-token",
            account="user@example.com",
        )
        action = unsubscribe.Action(
            target="mailto:unsub@promo.example.com?subject=bye",
            method="MAILTO",
            reason="test",
            will_send=True,
        )
        with mock.patch("gmail_sorter.auth.get_credentials", return_value=fake_creds):
            res = unsubscribe.execute(action, from_addr="user@example.com")
        assert res["ok"] is False
        assert "read-only token cannot relay SMTP" in res["note"]

    def test_execute_mailto_requires_from_address(self, monkeypatch, tmp_path):
        monkeypatch.delenv("GMAIL_SORTER_FROM_ADDR", raising=False)
        monkeypatch.setenv("GMAIL_SORTER_TOKEN_DIR", str(tmp_path))
        fake_creds = SimpleNamespace(
            scopes=["https://www.googleapis.com/auth/gmail.send"],
            token="fake-token",
            account=None,
            _id_token=None,
        )
        action = unsubscribe.Action(
            target="mailto:unsub@promo.example.com",
            method="MAILTO",
            reason="test",
            will_send=True,
        )
        with mock.patch("gmail_sorter.auth.get_credentials", return_value=fake_creds):
            res = unsubscribe.execute(action, from_addr=None)
        assert res["ok"] is False
        assert "could not determine From address" in res["note"]


# ---------------------------------------------------------------------------
# senders.py — address extraction, allow/block/keyword overrides
# ---------------------------------------------------------------------------


class TestSenders:
    def test_extract_address_variants(self):
        assert senders.extract_address("Acme Deals <Deals@Example.COM>") == "deals@example.com"
        assert senders.extract_address("billing@shop.example.org") == "billing@shop.example.org"
        assert senders.extract_address("  Plain <user+tag@sub.example.net>  ") == "user+tag@sub.example.net"
        assert senders.extract_address("not an address") == ""
        assert senders.extract_address("") == ""

    def test_load_missing_and_invalid_json_returns_empty_defaults(self, monkeypatch, tmp_path):
        missing = tmp_path / "does_not_exist.json"
        monkeypatch.setenv("GMAIL_SORTER_SENDERS", str(missing))
        assert senders.load() == (set(), set())

        broken = tmp_path / "broken.json"
        broken.write_text("{not valid json")
        monkeypatch.setenv("GMAIL_SORTER_SENDERS", str(broken))
        assert senders.load_rules() == (set(), set(), [])

    def test_allowlist_overrides_high_spam_score(self, monkeypatch, tmp_path, fixtures):
        cfg = tmp_path / "senders.json"
        cfg.write_text(json.dumps({"allow": ["Receipts <deals@promo.example.com>"]}))
        monkeypatch.setenv("GMAIL_SORTER_SENDERS", str(cfg))

        out = senders.apply(
            "Acme Deals <deals@promo.example.com>",
            fixtures["laya_spam_response"],
            subject="Flash Sale",
        )
        assert out["override"] == "allow"
        assert out["is_likely_spam"] is False
        assert out["is_likely_phishing"] is False

    def test_blocklist_and_subject_keywords_override_clean_model_score(
        self, monkeypatch, tmp_path, fixtures
    ):
        cfg = tmp_path / "senders.json"
        cfg.write_text(
            json.dumps({
                "block": ["noisy@example.com"],
                "subject_keywords": ["exclusive offer"],
            })
        )
        monkeypatch.setenv("GMAIL_SORTER_SENDERS", str(cfg))

        blocked = senders.apply(
            "Noisy <noisy@example.com>",
            fixtures["laya_clean_response"],
            subject="Weekly update",
        )
        assert blocked["override"] == "block"
        assert blocked["is_likely_spam"] is True
        assert blocked["is_likely_phishing"] is False

        kw_hit = senders.apply(
            "Mixed Sender <updates@mixed.example.com>",
            fixtures["laya_clean_response"],
            subject="An Exclusive Offer just for you",
        )
        assert kw_hit["override"] == "subject_keyword"
        assert kw_hit["is_likely_spam"] is True

    def test_model_passthrough_preserves_spam_and_phishing_separately(
        self, monkeypatch, tmp_path, fixtures
    ):
        monkeypatch.setenv("GMAIL_SORTER_SENDERS", str(tmp_path / "none.json"))
        phish = senders.apply("alerts@example.com", fixtures["laya_phish_response"])
        assert phish["override"] is None
        assert phish["is_likely_spam"] is False
        assert phish["is_likely_phishing"] is True


# ---------------------------------------------------------------------------
# classify.py — mocked laya subprocess, error handling, policy thresholds
# ---------------------------------------------------------------------------


class TestClassify:
    def test_classify_invokes_laya_and_parses_json(self, tmp_path, fixtures):
        fake_bin = tmp_path / "laya"
        fake_bin.write_text("#!/bin/sh\n")
        fake_model = tmp_path / "model.gguf"
        fake_model.write_bytes(b"GGUF")

        completed = subprocess.CompletedProcess(
            args=[str(fake_bin)],
            returncode=0,
            stdout=json.dumps(fixtures["laya_spam_response"]),
            stderr="metal compile info\n",
        )
        state = {"subject": "Big Sale", "from": "promo@example.com", "body": "50% off"}

        with mock.patch("subprocess.run", return_value=completed) as run_mock:
            result = classify.classify(state, model=fake_model, laya_bin=fake_bin, preset="email")

        assert result == fixtures["laya_spam_response"]
        cmd = run_mock.call_args.args[0]
        assert cmd[:4] == [str(fake_bin), "decide", str(fake_model), "--preset"]
        assert "--json" in cmd
        assert json.loads(cmd[cmd.index("--state") + 1]) == state

    def test_classify_raises_on_missing_binary_or_model(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="laya binary not found"):
            classify.classify({}, model=tmp_path / "m.gguf", laya_bin=tmp_path / "missing-laya")

        fake_bin = tmp_path / "laya"
        fake_bin.write_text("#!/bin/sh\n")
        with pytest.raises(FileNotFoundError, match="model not found"):
            classify.classify({}, model=tmp_path / "missing.gguf", laya_bin=fake_bin)

    def test_classify_raises_on_nonzero_exit_and_invalid_json(self, tmp_path):
        fake_bin = tmp_path / "laya"
        fake_bin.write_text("#!/bin/sh\n")
        fake_model = tmp_path / "model.gguf"
        fake_model.write_bytes(b"GGUF")

        failed = subprocess.CompletedProcess(args=[], returncode=2, stdout="", stderr="boom")
        with mock.patch("subprocess.run", return_value=failed):
            with pytest.raises(RuntimeError, match="rc=2"):
                classify.classify({}, model=fake_model, laya_bin=fake_bin)

        bad_json = subprocess.CompletedProcess(args=[], returncode=0, stdout="not-json", stderr="")
        with mock.patch("subprocess.run", return_value=bad_json):
            with pytest.raises(RuntimeError, match="invalid JSON"):
                classify.classify({}, model=fake_model, laya_bin=fake_bin)

    def test_thresholds_and_summary_row(self, fixtures):
        assert classify.is_likely_spam(fixtures["laya_spam_response"]) is True
        assert classify.is_likely_spam(fixtures["laya_clean_response"]) is False
        assert classify.is_likely_spam({}) is False

        assert classify.is_likely_phishing(fixtures["laya_phish_response"]) is True
        assert classify.is_likely_phishing(fixtures["laya_spam_response"]) is False
        assert classify.is_likely_phishing({}) is False

        row = classify.summary_row({}, fixtures["laya_spam_response"])
        assert row == {
            "category": "sales",
            "is_spam": 0.91,
            "is_phishing": 0.04,
            "urgency": 0,
            "needs_reply": 0.02,
            "churn_risk": 0.01,
            "refund_requested": 0.0,
            "latency_ms": 42.5,
        }

    def test_resolve_laya_bin_env_and_which(self, monkeypatch, tmp_path):
        custom = tmp_path / "custom-laya"
        monkeypatch.setenv("GMAIL_SORTER_LAYA_BIN", str(custom))
        assert classify.resolve_laya_bin() == custom

        monkeypatch.delenv("GMAIL_SORTER_LAYA_BIN", raising=False)
        with mock.patch.object(classify, "LAYA_BIN", tmp_path / "nonexistent-bin"):
            with mock.patch("shutil.which", return_value="/usr/local/bin/laya"):
                assert classify.resolve_laya_bin() == pathlib.Path("/usr/local/bin/laya")


# ---------------------------------------------------------------------------
# gmail.py — MIME/header parsing, mocked fetch, sender_census, trash
# ---------------------------------------------------------------------------


class TestGmail:
    def test_fetch_parses_multipart_headers_and_unsubscribe(self, fixtures):
        raw_msg = fixtures["promo_one_click"]
        fake_svc = mock.MagicMock()
        fake_svc.users.return_value.messages.return_value.get.return_value.execute.return_value = (
            raw_msg
        )

        with mock.patch.object(gmail, "_service", return_value=fake_svc):
            msg = gmail.fetch("msg_promo_001")

        assert msg.id == "msg_promo_001"
        assert msg.thread_id == "thr_promo_001"
        assert msg.subject == "Flash Sale: 60% Off Today Only!"
        assert msg.from_name == "Acme Deals"
        assert msg.from_addr == "deals@promo.example.com"
        assert msg.list_id == "<weekly-deals.promo.example.com>"
        assert msg.list_unsubscribe == [
            "https://promo.example.com/unsub?id=abc123",
            "mailto:unsub@promo.example.com?subject=unsubscribe",
        ]
        assert msg.body_plain == "Don't miss our biggest sale of the season."

        state = msg.to_state(max_body_chars=15)
        assert state["from"] == "Acme Deals <deals@promo.example.com>"
        assert state["body"] == "Don't miss our …"

    def test_fetch_falls_back_to_stripped_html(self, fixtures):
        raw_msg = fixtures["html_only_receipt"]
        fake_svc = mock.MagicMock()
        fake_svc.users.return_value.messages.return_value.get.return_value.execute.return_value = (
            raw_msg
        )

        with mock.patch.object(gmail, "_service", return_value=fake_svc):
            msg = gmail.fetch("msg_receipt_002")

        assert msg.from_addr == "billing@shop.example.org"
        assert msg.from_name == ""
        assert "Thank you for your order #4821." in msg.body_plain
        assert "$49.00" in msg.body_plain

    def test_extract_plain_prefers_text_plain_even_after_html(self):
        payload = {
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/html", "body": {"data": _b64url("<p>HTML version</p>")}},
                {"mimeType": "text/plain", "body": {"data": _b64url("Plain text version")}},
            ],
        }
        assert gmail._extract_plain(payload) == "Plain text version"

    def test_sender_census_paginates_and_aggregates(self):
        page1 = {"messages": [{"id": "m1"}, {"id": "m2"}], "nextPageToken": "tok2"}
        page2 = {"messages": [{"id": "m3"}, {"id": "m4"}]}
        meta_by_id = {
            "m1": {"payload": {"headers": [{"name": "From", "value": "News <news@example.com>"}]}},
            "m2": {"payload": {"headers": [{"name": "From", "value": "NEWS@EXAMPLE.COM"}]}},
            "m3": {"payload": {"headers": [{"name": "From", "value": "Alice <alice@example.org>"}]}},
        }

        def fake_get(**kwargs):
            req = mock.MagicMock()
            mid = kwargs["id"]
            if mid == "m4":
                req.execute.side_effect = RuntimeError("transient API error")
            else:
                req.execute.return_value = meta_by_id[mid]
            return req

        fake_svc = mock.MagicMock()
        list_mock = fake_svc.users.return_value.messages.return_value.list
        list_mock.return_value.execute.side_effect = [page1, page2]
        fake_svc.users.return_value.messages.return_value.get.side_effect = fake_get

        with mock.patch.object(gmail, "_service", return_value=fake_svc):
            counts = gmail.sender_census(max_total=10)

        assert counts == {"news@example.com": 2, "alice@example.org": 1}

    def test_trash_batches_and_reports_failures(self):
        fake_svc = mock.MagicMock()
        batch_mod = fake_svc.users.return_value.messages.return_value.batchModify
        batch_mod.return_value.execute.side_effect = [None, RuntimeError("rate limit")]

        with mock.patch.object(gmail, "_service", return_value=fake_svc):
            res = gmail.trash(["id1", "id2", "id3"], batch_size=2)

        assert res["moved"] == 2
        assert len(res["failures"]) == 1
        assert res["failures"][0][0] == "id3..id3"


# ---------------------------------------------------------------------------
# CLI smoke tests (sort.py and bin/gmail)
# ---------------------------------------------------------------------------


class TestCLI:
    def test_sort_parser_defaults(self):
        parser = sort_cli.build_parser()
        args = parser.parse_args(["apply"])
        assert args.apply is False
        assert args.from_addr is None

        auth_args = parser.parse_args(["auth"])
        assert auth_args.modify is False

        auth_mod_args = parser.parse_args(["auth", "--modify"])
        assert auth_mod_args.modify is True

    def test_bin_gmail_filename_and_slug(self):
        bin_gmail_path = REPO_ROOT / "bin" / "gmail"
        loader = importlib.machinery.SourceFileLoader("bin_gmail_mod", str(bin_gmail_path))
        spec = importlib.util.spec_from_loader("bin_gmail_mod", loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        raw_eml = (
            b"From: Billing Team <Billing@Example.COM>\r\n"
            b"Date: Mon, 12 Oct 2026 09:15:00 +0000\r\n"
            b"Subject: Invoice #1042 / Q4 Summary!\r\n"
            b"\r\n"
            b"Hello world.\r\n"
        )
        fname = mod._filename_for(raw_eml, "msg123456789")
        assert fname == "2026-10-12_billing@example.com_Invoice_1042_Q4_Summary.eml"
