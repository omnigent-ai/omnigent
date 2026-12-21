#!/usr/bin/env bash
# Smoke-test Fireworks Nexus Responses and Chat Completions locally.
set -euo pipefail

resolve_key() {
  if command -v nexus >/dev/null 2>&1; then
    nexus key export --stored-only 2>/dev/null && return 0
  fi
  if [[ -n "${FIREWORKS_API_KEY:-}" ]]; then
    printf '%s' "$FIREWORKS_API_KEY"
    return 0
  fi
  if [[ -n "${OMNIGENT_FIREWORKS_API_KEY:-}" ]]; then
    printf '%s' "$OMNIGENT_FIREWORKS_API_KEY"
    return 0
  fi
  if [[ -n "${FIREWORKS_AI_API_KEY:-}" ]]; then
    printf '%s' "$FIREWORKS_AI_API_KEY"
    return 0
  fi
  if [[ -n "${OMNIGENT_FIREWORKS_AI_API_KEY:-}" ]]; then
    printf '%s' "$OMNIGENT_FIREWORKS_AI_API_KEY"
    return 0
  fi
  return 1
}

MODEL="${SMOKE_MODEL:-auto}"
BASE_URL="${FIREWORKS_BASE_URL:-https://api.fireworks.ai/inference/v1}"

if ! KEY="$(resolve_key)"; then
  echo "Skip: run nexus login or set a Fireworks API key environment variable." >&2
  exit 2
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/omnigent-nexus-smoke.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

request() {
  local endpoint="$1"
  local payload="$2"
  local output="$3"
  curl -sS -o "$output" -w '%{http_code}' \
    -H "Authorization: Bearer ${KEY}" \
    -H "Content-Type: application/json" \
    -d "$payload" \
    "${BASE_URL}/${endpoint}"
}

chat_payload=$(printf '{"model":"%s","messages":[{"role":"user","content":"Reply with exactly: nexus-ok"}],"max_tokens":32}' "$MODEL")
responses_payload=$(printf '{"model":"%s","input":"Reply with exactly: nexus-ok","max_output_tokens":32}' "$MODEL")

chat_code=$(request "chat/completions" "$chat_payload" "$TMP_DIR/chat.json")
if [[ "$chat_code" != "200" ]]; then
  echo "FAIL: chat/completions returned HTTP ${chat_code}" >&2
  cat "$TMP_DIR/chat.json" >&2
  exit 1
fi

responses_code=$(request "responses" "$responses_payload" "$TMP_DIR/responses.json")
if [[ "$responses_code" != "200" ]]; then
  echo "FAIL: responses returned HTTP ${responses_code}" >&2
  cat "$TMP_DIR/responses.json" >&2
  exit 1
fi

python3 - "$TMP_DIR/chat.json" "$TMP_DIR/responses.json" <<'PY'
import json
import sys

with open(sys.argv[1]) as f:
    chat = json.load(f)
with open(sys.argv[2]) as f:
    responses = json.load(f)

chat_text = chat["choices"][0]["message"]["content"]
response_parts = []
for item in responses.get("output", []):
    if item.get("type") != "message":
        continue
    for content in item.get("content", []):
        if content.get("type") == "output_text":
            response_parts.append(content.get("text", ""))
responses_text = "".join(response_parts) or responses.get("output_text", "")
if not isinstance(chat_text, str) or not chat_text.strip():
    raise SystemExit("FAIL: chat/completions returned no text")
if not responses_text.strip():
    raise SystemExit("FAIL: responses returned no text")
print(f"chat/completions: {chat_text.strip()}")
print(f"responses: {responses_text.strip()}")
PY

echo "OK: both Nexus APIs succeeded for model ${MODEL}"
