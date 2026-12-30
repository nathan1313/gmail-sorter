#!/usr/bin/env bash
# Pull a Laya English GGUF weight file from Hugging Face and verify its SHA256.
# Idempotent: skips download if the file is already present and verified.
#
# Usage:
#   bash scripts/download_model.sh          # defaults to f16 (~807 MB)
#   bash scripts/download_model.sh q8_0     # ~431 MB
#   bash scripts/download_model.sh q4_k_m   # ~401 MB
set -euo pipefail

QUANT="${1:-f16}"
case "${QUANT}" in
  f16)
    FILE="laya_english_f16.gguf"
    ;;
  q8_0)
    FILE="laya_english_q8_0.gguf"
    ;;
  q4_k_m|ud_q4_k_m)
    FILE="laya_english_ud_q4_k_m.gguf"
    ;;
  *)
    echo "ERROR: unsupported quantization '${QUANT}' (expected: f16, q8_0, q4_k_m)" >&2
    exit 2
    ;;
esac

REPO="mys/laya-GGUF"
DEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/models"
DEST="${DEST_DIR}/${FILE}"

sha256_file() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    sha256sum "$1" | awk '{print $1}'
  fi
}

mkdir -p "${DEST_DIR}"

# Fetch the published SHA256SUMS (most HF repos ship one)
SUMS_FILE="$(mktemp)"
HDR=""
trap 'rm -f "${SUMS_FILE}" "${HDR}"' EXIT
curl -fsSLo "${SUMS_FILE}" "https://huggingface.co/${REPO}/raw/main/SHA256SUMS" 2>/dev/null || {
  echo "WARN: no SHA256SUMS at repo root; will check X-Linked-ETag" >&2
  : > "${SUMS_FILE}"
}

EXPECTED_SHA=""
if [[ -s "${SUMS_FILE}" ]]; then
  EXPECTED_SHA="$(awk -v f="${FILE}" '$2 == f {print $1}' "${SUMS_FILE}" | head -1)"
fi

# Fallback: HF exposes the LFS OID (sha256) as X-Linked-ETag on the resolve URL
# when the repo does not publish a SHA256SUMS file.
if [[ -z "${EXPECTED_SHA}" ]]; then
  HDR="$(mktemp)"
  if curl -fsSL -I "https://huggingface.co/${REPO}/resolve/main/${FILE}" -o "${HDR}"; then
    EXPECTED_SHA="$(awk -F'"' 'tolower($0) ~ /x-linked-etag/ {print $2}' "${HDR}" | head -1)"
  fi
fi

if [[ -f "${DEST}" && -n "${EXPECTED_SHA}" ]]; then
  ACTUAL="$(sha256_file "${DEST}")"
  if [[ "${ACTUAL}" == "${EXPECTED_SHA}" ]]; then
    echo "OK: ${FILE} already verified (sha256=${ACTUAL:0:12}…)"
    exit 0
  fi
  echo "Stale ${FILE} (sha256=${ACTUAL:0:12}…); re-downloading"
  rm -f "${DEST}"
fi

echo "Downloading ${FILE} from ${REPO}…"
curl -fSL --retry 5 --retry-delay 2 -C - -o "${DEST}" \
  "https://huggingface.co/${REPO}/resolve/main/${FILE}"

if [[ -n "${EXPECTED_SHA}" ]]; then
  ACTUAL="$(sha256_file "${DEST}")"
  if [[ "${ACTUAL}" != "${EXPECTED_SHA}" ]]; then
    echo "FAIL: sha256 mismatch (expected=${EXPECTED_SHA} actual=${ACTUAL})" >&2
    exit 1
  fi
  echo "OK: sha256=${ACTUAL}"
else
  echo "Downloaded $(du -h "${DEST}" | awk '{print $1}') — verify manually if you need bit-exact fidelity"
fi
