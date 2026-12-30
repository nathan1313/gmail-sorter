# gmail-sorter

A local, System 1 Gmail classifier and opt-in RFC 8058 unsubscriber.

Emails stay on your machine: `gmail-sorter` fetches unread messages with a read-only Gmail OAuth token, scores them locally in a single encoder pass using [`mys/laya-GGUF`](https://huggingface.co/mys/laya-GGUF) via [`ggmlc`](https://github.com/monatis/ggmlc) (`laya decide`), writes an append-only JSONL audit trail, and lets you dry-run or execute RFC 8058 one-click `List-Unsubscribe` actions.

## Architecture

```
Gmail API (gmail.readonly by default)
        │
        ▼
gmail_sorter/gmail.py        MIME tree walk, header + List-Unsubscribe extraction
        │
        ▼
gmail_sorter/classify.py     Local `laya decide --preset email --json` (1 encoder pass)
        │                      -> category, is_spam, is_phishing, urgency, needs_reply
        ▼
gmail_sorter/senders.py      Optional user allowlist / blocklist / subject-keyword overrides
        │
        ▼
logs/decisions.jsonl         Append-only audit trail (deduped by message_id)
        │
        ▼
gmail_sorter/unsubscribe.py  Dry-run by default; `--apply` executes RFC 8058 HTTPS POST
                             (with HTTPS/HTTP GET fallback and scope-checked mailto:)
```

### Why System 1 (`laya-GGUF` + `ggmlc`)?

Instead of prompting a generative LLM to emit prose or JSON tokens for every email, Laya runs a single forward pass and outputs calibrated probabilities (`noul`), categorical choices (`choice`), and ordinal scores (`score`) for the built-in `email` preset:

- `category` (`choice`): `billing | technical | sales | security | hr | other`
- `is_spam` (`noul`, 0..1): probability the message is unwanted/promotional
- `is_phishing` (`noul`, 0..1): surfaced separately from spam so marketing mail is not conflated with phishing
- `urgency` (`score`, 0..2), `needs_reply` (`noul`), `churn_risk` (`noul`), `refund_requested` (`noul`)

All inference runs locally via `ggmlc` (Apple Silicon Metal or CPU) with zero cloud LLM API calls.

## Layout

```
gmail-sorter/
├── sort.py                    # Main CLI: auth, selfcheck, classify, apply, bench, census, delete
├── bin/
│   └── gmail                  # Standalone read-only JSON CLI (list, search, fetch, download .eml)
├── gmail_sorter/
│   ├── auth.py                # Desktop App OAuth 2.0 (read-only by default, auto-refresh)
│   ├── gmail.py               # Gmail API wrapper, MIME extraction, sender census, batched trash
│   ├── classify.py            # `laya` subprocess client + threshold policy
│   ├── senders.py             # Per-sender allowlist / blocklist / subject-keyword overrides
│   └── unsubscribe.py         # RFC 8058 one-click POST, GET fallback, scope-checked mailto:
├── scripts/
│   └── download_model.sh      # Idempotent GGUF downloader with SHA-256 verification
└── tests/
    ├── fixtures/              # Synthetic mock email fixtures
    └── test_gmail_sorter.py   # Offline pytest suite (no network or tokens required)
```

## Quickstart

### 1. Python environment

```bash
git clone https://github.com/nathan1313/gmail-sorter.git
cd gmail-sorter

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Install the `laya` binary (`ggmlc`)

Compiled binaries are not shipped in git. Download the `laya` binary for your platform from the [`ggmlc` releases page](https://github.com/monatis/ggmlc/releases) (tested with `v0.9.5`), make it executable, and either:

- place it on your `$PATH` (e.g. `/usr/local/bin/laya`),
- place it at `bin/laya` inside this repo (gitignored), or
- point `GMAIL_SORTER_LAYA_BIN=/path/to/laya` at it.

### 3. Download the Laya GGUF model

```bash
# Default: F16 (~807 MB), SHA-256 verified against Hugging Face
bash scripts/download_model.sh

# Smaller quantization alternatives:
bash scripts/download_model.sh q8_0     # ~431 MB
bash scripts/download_model.sh q4_k_m   # ~401 MB
```

If you use a quantized weight file, point `GMAIL_SORTER_MODEL` at it (e.g. `export GMAIL_SORTER_MODEL="$PWD/models/laya_english_q8_0.gguf"`).

### 4. Configure Google Cloud Desktop App OAuth (read-only)

1. Create a project in [Google Cloud Console](https://console.cloud.google.com/).
2. Enable the **Gmail API**.
3. Under **OAuth consent screen**, choose **External** and add your Gmail address as a test user.
4. Under **Credentials**, create an **OAuth client ID** of type **Desktop app**.
5. Download the JSON file and save it as `tokens/client_secret.json` (gitignored).

Then authenticate and verify your setup:

```bash
python3 sort.py auth          # one-time browser consent (gmail.readonly scope)
python3 sort.py selfcheck     # verifies laya binary, model weights, and Python deps
```

## Usage

### Classify & Unsubscribe (`sort.py`)

```bash
# Classify up to 50 unread INBOX messages (read-only, appends to logs/decisions.jsonl)
python3 sort.py classify --limit 50

# Preview planned unsubscribe actions (dry-run — no network requests sent)
python3 sort.py apply

# Execute RFC 8058 one-click POST / GET / mailto: unsubscribe requests
python3 sort.py apply --apply

# Benchmark local inference latency on a synthetic message
python3 sort.py bench --runs 10

# Count messages per sender across the mailbox (optional CSV export)
python3 sort.py census --max 10000 --out senders.csv
```

### Bulk Trash by Sender (Opt-In `gmail.modify`)

`delete` moves messages to Gmail Trash (recoverable for 30 days) and requires both an explicit `gmail.modify` consent and an exact confirmation string:

```bash
# 1. Opt in to gmail.modify scope
python3 sort.py auth --modify

# 2. Dry-run to inspect match count and sample subjects
python3 sort.py delete --sender newsletter@example.com

# 3. Execute move-to-Trash with exact confirmation token
python3 sort.py delete --sender newsletter@example.com --confirm "DELETE newsletter@example.com"
```

### Read-Only JSON Gmail CLI (`bin/gmail`)

`bin/gmail` exposes read-only Gmail access as clean JSON documents on stdout for shell pipelines or local agents:

```bash
.venv/bin/python bin/gmail list --limit 10
.venv/bin/python bin/gmail search "from:github.com newer_than:7d" --limit 5
.venv/bin/python bin/gmail fetch <message_id> --max-body-chars 4000
.venv/bin/python bin/gmail download --query "from:notifications@example.com" --limit 5 --output ./export/
```

## Configuration & Per-Sender Overrides

### Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `GMAIL_SORTER_LAYA_BIN` | `bin/laya` or `laya` on `$PATH` | Path to `laya` binary |
| `GMAIL_SORTER_MODEL` | `models/laya_english_f16.gguf` | Path to GGUF model file |
| `GMAIL_SORTER_PRESET` | `email` | Built-in Laya decision preset |
| `GMAIL_SORTER_LOG` | `logs/decisions.jsonl` | Append-only decision log path |
| `GMAIL_SORTER_TOKEN_DIR` | `tokens/` | OAuth client secret and token directory |
| `GMAIL_SORTER_SENDERS` | `tokens/senders.json` | Per-sender override rules JSON |
| `GMAIL_SORTER_FROM_ADDR` | OAuth account email | `From` header for `mailto:` unsubscribes |

### Per-Sender Override Rules (`tokens/senders.json`)

Create `tokens/senders.json` (gitignored, recommended `chmod 600`) to override model decisions without changing `--threshold` (default `0.55`):

```json
{
  "allow": [
    "receipts@example.com",
    "alerts@example.org"
  ],
  "block": [
    "promo@spammer.example"
  ],
  "subject_keywords": [
    "limited time flash sale"
  ]
}
```

Precedence order: `allow` -> `block` -> `subject_keywords` -> Laya model score (`is_spam >= threshold`).

## Safety Guarantees

- **Read-only by default**: `sort.py auth` requests only `gmail.readonly`.
- **Dry-run by default**: `sort.py apply` and `sort.py delete` never mutate external state without `--apply` or `--confirm "DELETE <sender>"`.
- **RFC 8058 strictness**: One-click `POST` (`List-Unsubscribe=One-Click`) is only issued for `https://` targets when `List-Unsubscribe-Post` explicitly advertises `List-Unsubscribe=One-Click`; plain `http://` is downgraded to `GET`, and non-HTTP/mailto schemes (`javascript:`, `file:`, `tel:`, etc.) are rejected.
- **No secrets in git**: `tokens/`, `logs/`, `models/`, `bin/laya`, and `.env*` are gitignored.

## Running Tests

The unit test suite runs completely offline using synthetic fixtures and mocked Gmail API / `laya` subprocess calls:

```bash
pip install pytest
pytest -v
```

## License

MIT — see [LICENSE](LICENSE).
