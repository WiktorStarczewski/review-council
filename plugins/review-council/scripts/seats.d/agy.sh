#!/bin/bash
# agy adapter - run one read-only Gemini reviewer seat through Antigravity (`agy`).
#
# Google ToC gate: Gemini models via `agy` are permitted ONLY when orchestrating inside `agy`
# (`REVIEW_COUNCIL_HOST=agy`). Called by rev-seat.sh with:
#   SEAT MODEL EFFORT MODE ROOT PROMPT SCHEMA OUT LOG RAW BASE
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
SUMMARY="$HERE/../lib/stream-summary.py"
AUDIT="$HERE/../lib/review-read-audit.py"
if [ "${REVIEW_COUNCIL_HOST:-}" != agy ]; then
  printf 'agy adapter: requires REVIEW_COUNCIL_HOST=agy\n' >> "${LOG:-/dev/null}"
  printf 'agy adapter: requires REVIEW_COUNCIL_HOST=agy\n' >&2
  exit 1
fi
[ -n "${EFFORT:-}" ] || {
  printf 'agy adapter: missing receipted effort\n' >> "${LOG:-/dev/null}"
  printf 'agy adapter: missing receipted effort\n' >&2
  exit 1
}
[ -f "$PROMPT" ] && [ -r "$PROMPT" ] || {
  printf 'agy adapter: prompt missing: %s\n' "${PROMPT:-}" >> "${LOG:-/dev/null}"
  printf 'agy adapter: prompt missing: %s\n' "${PROMPT:-}" >&2
  exit 1
}
SESSION_DIR=$(dirname "$OUT")
ADD_DIRS=(--add-dir "$SESSION_DIR")
if [ -n "${REV_DEPS_DIR:-}" ]; then
  ADD_DIRS+=(--add-dir "$REV_DEPS_DIR")
fi
EVIDENCE_CACHE="${OUT%.json}.evidence-cache"
TMP_ROOT=""
if [ -n "${TMPDIR:-}" ] && [ -d "$TMPDIR" ] && [ -w "$TMPDIR" ]; then
  TMP_ROOT=$(cd -- "$TMPDIR" && pwd) || TMP_ROOT=""
fi
TMP_DIR=$(mktemp -d "${TMP_ROOT:-/tmp}/review-council-agy.XXXXXX") || exit 1
GAP_JSON="$TMP_DIR/gap.json"
TURN2_RAW="$TMP_DIR/turn2.raw"
TURN2_FILTERED="$TMP_DIR/turn2.filtered"
TURN2_OUT="$TMP_DIR/turn2.out"
rm -f "$EVIDENCE_CACHE" "$EVIDENCE_CACHE.lock"
WARM_PID=""
cleanup_agy() {
  local status=$?
  trap - EXIT HUP INT TERM
  if [ -n "$WARM_PID" ]; then
    kill "$WARM_PID" >/dev/null 2>&1 || true
    wait "$WARM_PID" >/dev/null 2>&1 || true
  fi
  rm -f "$EVIDENCE_CACHE" "$EVIDENCE_CACHE.lock"
  rm -rf "$TMP_DIR"
  return "$status"
}
trap cleanup_agy EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Pre-validate the manifest while Turn 1 reads so the post-turn gap check can reuse it.
python3 "$AUDIT" evidence-cache --prompt "$PROMPT" --root "$ROOT" \
  --session "$SESSION_DIR" --cache "$EVIDENCE_CACHE" </dev/null >/dev/null 2>>"${LOG:-/dev/null}" &
WARM_PID=$!

set -o pipefail
( cd "$ROOT" && python3 -c 'import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    print(json.dumps({"event": "user", "message": {"content": fh.read()}}))' "$PROMPT" \
  | agy --model "$MODEL" --input-format stream-json --output-format stream-json \
      --json-schema "$SCHEMA" "${ADD_DIRS[@]}" --disable-slash-commands --sandbox ) 2>>"$LOG" \
  | tee "$RAW" | python3 -u "$SUMMARY" agy "$OUT" >> "$LOG"
rc=${PIPESTATUS[0]}

if [ "$rc" -eq 0 ] && [ -s "$OUT" ]; then
  GAP_ARGS=(agy-gap-check --raw "$RAW" --prompt "$PROMPT" --root "$ROOT"
    --session "$SESSION_DIR" --result "$OUT" --evidence-cache "$EVIDENCE_CACHE")
  [ -z "${SEAT:-}" ] || GAP_ARGS+=(--seat "$SEAT")
  [ -z "${REV_DEPS_DIR:-}" ] || GAP_ARGS+=(--deps "$REV_DEPS_DIR")
  if python3 "$AUDIT" "${GAP_ARGS[@]}" > "$GAP_JSON" 2>>"$LOG" && [ -s "$GAP_JSON" ]; then
    GAP_META=$(python3 - "$GAP_JSON" <<'PY' 2>>"$LOG"
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
print(doc["conversation_id"])
print(doc["max_step_index"])
PY
    ) || GAP_META=""
    CONV_ID=$(printf '%s\n' "$GAP_META" | sed -n 1p)
    MAX_STEP_INDEX=$(printf '%s\n' "$GAP_META" | sed -n 2p)
    if [[ -n "$CONV_ID" && "$CONV_ID" != -* && "$MAX_STEP_INDEX" =~ ^-?[0-9]+$ ]]; then
      printf 'agy adapter: resuming conversation %s to close recoverable read-audit gap(s)\n' "$CONV_ID" >> "$LOG"
      rm -f "$OUT"
      ( cd "$ROOT" && python3 -c 'import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
print(json.dumps({"event": "user", "message": {"content": doc["prompt"]}}))' "$GAP_JSON" \
        | agy --resume "$CONV_ID" --model "$MODEL" --input-format stream-json --output-format stream-json \
            --json-schema "$SCHEMA" "${ADD_DIRS[@]}" --disable-slash-commands --sandbox ) > "$TURN2_RAW" 2>>"$LOG"
      rc=$?
      python3 - "$TURN2_RAW" "$MAX_STEP_INDEX" > "$TURN2_FILTERED" <<'PY' 2>>"$LOG"
import json, sys
raw_path, max_step = sys.argv[1], int(sys.argv[2])
with open(raw_path, encoding="utf-8") as fh:
    for line in fh:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            ev = json.loads(stripped)
        except ValueError:
            sys.stdout.write(line)
            continue
        if isinstance(ev, dict) and ev.get("event") == "step_update":
            su = ev.get("step_update")
            if isinstance(su, dict) and type(su.get("step_index")) is int and su["step_index"] <= max_step:
                continue
        sys.stdout.write(line)
PY
      if [ -s "$TURN2_FILTERED" ]; then
        [ ! -s "$RAW" ] || [ -z "$(tail -c 1 "$RAW" 2>/dev/null)" ] || printf '\n' >> "$RAW"
        cat "$TURN2_FILTERED" >> "$RAW"
        python3 -u "$SUMMARY" agy "$TURN2_OUT" < "$TURN2_FILTERED" >> "$LOG" || true
        if [ "$rc" -eq 0 ] && [ -s "$TURN2_OUT" ]; then
          mv -f "$TURN2_OUT" "$OUT"
        fi
      fi
    fi
  fi
fi
exit "$rc"
