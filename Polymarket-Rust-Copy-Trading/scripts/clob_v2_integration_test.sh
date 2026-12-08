#!/usr/bin/env bash
# Integration smoke tests for Polymarket CLOB V2 book + Gamma (migration reference markets).
# Usage:
#   CLOB_HOST=https://clob.polymarket.com ./scripts/clob_v2_integration_test.sh
#   CLOB_HOST=https://clob-v2.polymarket.com ./scripts/clob_v2_integration_test.sh

set -euo pipefail

CLOB_HOST="${CLOB_HOST:-https://clob.polymarket.com}"
BASE="${CLOB_HOST%/}"

# Unique token IDs from docs / user migration checklist (sample book endpoints)
TOKEN_IDS=(
  "51020513216536535954567404775362000484668846352577848437115610667663875702516"
  "102936224134271070189104847090829839924697394514566827387181305960175107677216"
  "81662326158871781857247725348568394697379926716334270967994039975048021832777"
  "17546146554206665273662853938002443411871542020107489725107067382874986311707"
  "28161183422242370392388296744035422249088647252796713903067039294971789722479"
  "89576274136595202327975910079635847102293810595609428633134997662847357374694"
  "21556669163785052148858748369786715040594704429426952390307023288865165566607"
)

EVENT_IDS=(73106 79831)

echo "== CLOB host: ${BASE}"
fail=0

for tid in "${TOKEN_IDS[@]}"; do
  url="${BASE}/book?token_id=${tid}"
  code=$(curl -fsSL -o /tmp/poly_book.json -w "%{http_code}" "$url" || echo "000")
  if [[ "$code" != "200" ]]; then
    echo "FAIL book token_id=${tid} HTTP ${code}"
    fail=1
  else
    bids=$(jq -r '.bids | length // 0' /tmp/poly_book.json)
    asks=$(jq -r '.asks | length // 0' /tmp/poly_book.json)
    echo "OK  book token_id=${tid} bids=${bids} asks=${asks}"
  fi
done

for eid in "${EVENT_IDS[@]}"; do
  url="https://gamma-api.polymarket.com/events/${eid}"
  code=$(curl -fsSL -o /tmp/poly_event.json -w "%{http_code}" "$url" || echo "000")
  if [[ "$code" != "200" ]]; then
    echo "FAIL gamma event/${eid} HTTP ${code}"
    fail=1
  else
    title=$(jq -r '.title // .slug // empty' /tmp/poly_event.json | head -c 80)
    echo "OK  gamma events/${eid}: ${title}"
  fi
done

if [[ "$fail" -ne 0 ]]; then
  echo "Some checks failed."
  exit 1
fi
echo "All checks passed."
