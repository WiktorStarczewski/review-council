# tests for Task 3 - sourced by run-tests.sh
# NB: the bodies run in the RUNNER's shell, not a subshell, so ok()/fail()'s PASS/FAIL increments
# survive; seat_env's exports are undone at the end so later tests see a clean environment.
seat_timeout() {  # seat_timeout <secs> <cmd...> - hard cap, so a runaway seat cannot hang the suite
  local lim=$(( $1 * 10 )); shift
  "$@" >/dev/null 2>&1 &
  local pid=$! i=0
  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt "$lim" ]; do sleep 0.1; i=$((i+1)); done
  if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" 2>/dev/null; wait "$pid" 2>/dev/null; return 124; fi
  wait "$pid"; return $?
}
seat_env_reset() { PATH="$1"; unset SHIM_FIXTURE_DIR SHIM_ARGS_FILE SHIM_ARGS_DIR SHIM_CALLS_FILE SHIM_CHILD_PID_FILE SHIM_STAGE_DIR SHIM_EVIDENCE_INDEX SHIM_UNPREPARED_TARGET REV_REPO SHIM_MODE; }
seat_codex_prompt() {
  printf '%s\n' \
    'use at most 4 repository tool calls before stopping this assignment.' \
    'review the diff' > "$1"
}
seat_write_signal_gate() {
  local bin=$1
  mkdir -p "$bin"
  cat > "$bin/python3" <<'SH'
#!/bin/bash
if [ "$1" = "$SIGNAL_ATTEMPT_HELPER" ] && [ "$2" = "$SIGNAL_GATE_OPERATION" ]; then
  "$REAL_PYTHON" "$@"
  gate_rc=$?
  if [ "$gate_rc" -eq 0 ] && { [ "$2" = reserve ] || [ "$7" = 0 ]; }; then
    : > "$SIGNAL_GATE_READY"
    while [ ! -e "$SIGNAL_GATE_RELEASE" ]; do sleep 0.02; done
  fi
  exit "$gate_rc"
fi
exec "$REAL_PYTHON" "$@"
SH
  chmod +x "$bin/python3"
}
seat_roster() {  # seat_roster <session-dir> - the roster.json rev-preflight.sh leaves in the session dir.
  # Written by hand on purpose: these tests exercise rev-seat.sh's dispatch, not roster.sh's detection.
  mkdir -p "$1"
  cat > "$1/roster.json" <<'JSON'
{ "generated_at": "2026-09-02T00:00:00Z",
  "seats": [
    { "seat": "codex-sol",        "lab": "openai",    "adapter": "codex",  "model": "gpt-5.6-sol",    "effort": "max",   "extra": false },
    { "seat": "codex-terra",      "lab": "openai",    "adapter": "codex",  "model": "gpt-5.6-terra",  "effort": "xhigh", "extra": false },
    { "seat": "gemini",           "lab": "google",    "adapter": "gemini", "model": "gemini-2.5-pro", "effort": null,    "extra": false },
    { "seat": "opus",             "lab": "anthropic", "adapter": "agent",  "model": "opus",           "effort": "max",   "extra": false },
    { "seat": "codex-review",     "lab": "openai",    "adapter": "codex",  "model": "gpt-5.6-sol",    "effort": "max",   "mode": "review",      "extra": true, "round": 2 }
  ],
  "excluded": [] }
JSON
}
test_seat_rejects_retired_grok_adapter() {
  local _path="$PATH"; seat_env
  local S="$T/seat-retired-grok"; mkdir -p "$S"; echo "review the diff" > "$S/p.md"
  cat > "$S/roster.json" <<'JSON'
{"seats":[{"seat":"grok","lab":"xai","adapter":"grok","model":"grok-4.6","effort":"xhigh","extra":false}]}
JSON
  assert_exit "a forged retired Grok seat cannot launch" 1 \
    env SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" grok "$S" 1 "$S/p.md"
  assert_exit "the live Grok adapter script is absent" 1 test -e "$SCRIPTS/seats.d/grok.sh"
  seat_env_reset "$_path"
}
test_seat_codex_instructions_required() {
  ( seat_env
    local COPY="$T/instruction-plugin" S="$T/instruction-seat" variant
    assert_grep "reviewer instructions use narrow search paths and terms" \
      "$SK/scripts/lib/reviewer-instructions.md" 'narrowest known path and specific symbols or literals'
    assert_grep "reviewer instructions split sibling-file searches" \
      "$SK/scripts/lib/reviewer-instructions.md" \
      'Search sibling files or identifiers in separate bounded calls; do not combine multi-file `rg` calls with `head`\.'
    copy_writable_tree "$SK" "$COPY"
    mkdir -p "$S"
    printf 'review\n' > "$S/p.md"
    for variant in empty missing; do
      : > "$COPY/scripts/lib/reviewer-instructions.md"
      [ "$variant" != missing ] || rm "$COPY/scripts/lib/reviewer-instructions.md"
      : > "$T/instruction-calls"
      SEAT=codex-sol MODEL=fixture EFFORT=xhigh MODE=prompt ROOT="$T" \
        PROMPT="$S/p.md" SCHEMA="$COPY/schema/findings.schema.json" OUT="$S/result.json" \
        LOG="$S/adapter.log" RAW="$S/raw.jsonl" BASE=abc \
        SHIM_CALLS_FILE="$T/instruction-calls" bash "$COPY/scripts/seats.d/codex.sh" \
        > "$S/out" 2> "$S/err"
      assert_eq "$variant reviewer instructions refuse launch" "$?" 1
      assert_eq "$variant instructions spend zero CLI calls" "$(wc -l < "$T/instruction-calls" | tr -d ' ')" 0
      assert_grep "$variant instructions name the local failure" "$S/err" 'missing reviewer instructions'
    done
  )
}

test_seat_codex_prepared_proof_batches_respect_per_read_and_turn_limits() {
  python3 - "$SCRIPTS/lib/codex-proof-stages.py" <<'PY'
import importlib.util
import sys

spec = importlib.util.spec_from_file_location('codex_proof_stages', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert module.PROOF_TURN_BYTES == module.read_audit_module().PATCH_TURN_OUTPUT_BYTES
chunks = ['patch chunk 1', 'patch chunk 2']
visible_bytes = {chunk: 24_500 for chunk in chunks}
stages = module.grouped(chunks, 2, lambda chunk: visible_bytes[chunk])
assert stages == [chunks], stages
assert all(visible_bytes[chunk] <= module.OUTPUT_BYTES for chunk in chunks)
assert all(sum(visible_bytes[chunk] for chunk in stage) <= module.PROOF_TURN_BYTES
           for stage in stages), stages
over_limit = ['large patch chunk 1', 'large patch chunk 2']
over_limit_bytes = {chunk: 31 * 1024 for chunk in over_limit}
over_limit_stages = module.grouped(
    over_limit, 2, lambda chunk: over_limit_bytes[chunk])
assert over_limit_stages == [[over_limit[0]], [over_limit[1]]], over_limit_stages
PY
  assert_eq "prepared proof reads keep per-call and paired-turn byte limits" "$?" 0
}

test_seat_codex_prepares_window_mode_patch_reads() {
  python3 - "$SCRIPTS/lib/codex-proof-stages.py" "$T" <<'PY'
import hashlib
import importlib.util
import json
import re
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location('codex_proof_stages', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
session = (Path(sys.argv[2]) / 'codex-window-mode').resolve()
session.mkdir()
patch = session / 'r1-full.patch'
raw = ''.join(f'patch line {line}\n' for line in range(1, 186)).encode()
patch.write_bytes(raw)
index = session / 'r1-evidence.md'
index.write_text('evidence index\n', encoding='utf-8')
artifacts = {
    path.name: {'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    for path in (patch, index)
}
manifest = {
    'label': '1', 'session': str(session), 'artifacts': artifacts,
    'assignments': {'codex-luna': {
        'adapter': 'codex', 'model': 'gpt-6.1-luna',
        'patch': str(patch), 'patch_sha256': artifacts[patch.name]['sha256'],
        'patch_bytes': len(raw), 'patch_lines': 185, 'patch_read_mode': 'windows',
    }},
    'source_context': {'seats': {'codex-luna': {'shards': [], 'required_source_ranges': []}}},
}
manifest_raw = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode() + b'\n'
(session / 'r1-evidence.manifest.json').write_bytes(manifest_raw)
prompt = session / 'r1-codex-luna.prompt.md'
prompt.write_text('\n'.join([
    'Evidence manifest SHA-256: ' + hashlib.sha256(manifest_raw).hexdigest(),
    'Assigned patch read mode: windows',
    f'Read the entire assigned patch in bounded windows of at most 160 lines, ending at line 185: {patch}',
    f'Evidence navigation index: {index}',
]) + '\n', encoding='utf-8')
stages = module.prepared_stages(prompt, 'codex-luna', 'gpt-6.1-luna', session / 'stages')
windows = [stage for stage in stages if stage['kind'] == 'patch window']
ranges = []
for stage in windows:
    match = re.search(r'sed -n (\d+),(\d+)p', stage['files'][0]['command'])
    assert match, stage
    ranges.append(tuple(map(int, match.groups())))
assert ranges == [(1, 160), (161, 185)], ranges
assert stages[-1]['kind'] == 'evidence navigation index', stages
PY
  assert_eq "window-mode assigned patches are staged as bounded ordered reads" "$?" 0
}

test_seat_codex_stages_prepared_evidence() {
  local _path="$PATH"; seat_env
  local S="$T/seat-codex-stages" calls
  mkdir -p "$S/calls"
  : > "$S/calls.log"
  python3 - "$S" <<'PY'
import hashlib
import json
import shlex
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve(strict=True)
repository_root = root.parent
target_source = b'line\n'
(repository_root / 'src').mkdir(exist_ok=True)
(repository_root / 'src/three.ts').write_bytes(target_source)
target_sha256 = hashlib.sha256(target_source).hexdigest()
contents = {
    'r1-full.patch': b'patch one\npatch two\n',
    'r1-patch-p01-001.txt': b'patch one\n',
    'r1-patch-p01-002.txt': b'patch two\n',
    'r1-codex-luna-source-context-1.json': b'{"packet":1}\n',
    'r1-codex-luna-source-context-2.json': b'{"packet":2}\n',
    'r1-codex-luna-source-segment-001-001.txt': b'segment one\n',
    'r1-codex-luna-source-segment-001-002.txt': b'x' * (16 * 1024),
    'r1-codex-luna-source-segment-002-001.txt': b'segment three\n',
    'r1-evidence.md': b'evidence index\n',
}
for name, content in contents.items():
    (root / name).write_bytes(content)

def digest(name):
    return hashlib.sha256(contents[name]).hexdigest()

def segment(label, name):
    size = len(contents[name])
    path = root / name
    command = shlex.join(['cat', '--', str(path)])
    visible = size + 8
    return (f'Required source segment {label}: run {command} raw bytes {size} '
            f'visible bytes {visible} content SHA-256 {digest(name)}')

lines = [
    'Review this prepared assignment after all listed evidence is read.',
    'use at most 4 repository tool calls before stopping this assignment.',
    'Required post-index original-source target: src/three.ts:1-1 tree '
    + 'a' * 40 + ' blob ' + 'b' * 40 + ' content SHA-256 '
    + target_sha256 + ' reasons []',
    f'Canonical assigned patch: {root}/r1-full.patch SHA-256 {digest("r1-full.patch")} bytes {len(contents["r1-full.patch"])}',
    'Patch chunk batch limit: 2',
]
for index, name in enumerate(('r1-patch-p01-001.txt', 'r1-patch-p01-002.txt'), 1):
    size = len(contents[name])
    start = 0 if index == 1 else len(contents['r1-patch-p01-001.txt'])
    lines.append(f'Assigned patch chunk {index}/2: {root}/{name} bytes {start}-{start + size} SHA-256 {digest(name)}')
lines.extend([
    'Source context packet batch limit: 1',
    f'Source context packet: {root}/r1-codex-luna-source-context-1.json',
    f'Source context packet: {root}/r1-codex-luna-source-context-2.json',
    segment('1/2', 'r1-codex-luna-source-segment-001-001.txt'),
    segment('2/2', 'r1-codex-luna-source-segment-001-002.txt'),
    'Required source segment batch limit: 2',
    segment('1/1', 'r1-codex-luna-source-segment-002-001.txt'),
    'Required source segment batch limit: 2',
    f'Evidence navigation index: {root}/r1-evidence.md',
])
artifacts = {
    name: {'sha256': digest(name), 'words': len(contents[name].split())}
    for name in contents
}
manifest = {
    'schema_version': 2,
    'label': '1',
    'session': str(root.resolve()),
    'artifacts': artifacts,
    'assignments': {
        'codex-luna': {
            'adapter': 'codex', 'model': 'gpt-6.1-luna',
            'patch': str(root / 'r1-full.patch'),
            'patch_sha256': digest('r1-full.patch'),
            'patch_bytes': len(contents['r1-full.patch']), 'patch_lines': 2,
            'patch_read_mode': 'chunks', 'patch_set': 'p01',
        },
    },
    'patch_sets': {
        'p01': {
            'read_mode': 'chunks', 'patch_sha256': digest('r1-full.patch'),
            'patch_bytes': len(contents['r1-full.patch']), 'patch_lines': 2,
            'chunks': [
                {'artifact': 'r1-patch-p01-001.txt', 'index': 1,
                 'byte_start': 0, 'byte_end': len(contents['r1-patch-p01-001.txt']),
                 'bytes': len(contents['r1-patch-p01-001.txt']),
                 'sha256': digest('r1-patch-p01-001.txt'),
                 'predicted_visible_bytes': len(contents['r1-patch-p01-001.txt'])},
                {'artifact': 'r1-patch-p01-002.txt', 'index': 2,
                 'byte_start': len(contents['r1-patch-p01-001.txt']),
                 'byte_end': len(contents['r1-full.patch']),
                 'bytes': len(contents['r1-patch-p01-002.txt']),
                 'sha256': digest('r1-patch-p01-002.txt'),
                 'predicted_visible_bytes': len(contents['r1-patch-p01-002.txt'])},
            ],
        },
    },
    'source_context': {
        'packet_batch_limit': 1,
        'seats': {
            'codex-luna': {
                'shards': [
                    {'artifact': 'r1-codex-luna-source-context-1.json',
                     'bytes': len(contents['r1-codex-luna-source-context-1.json'])},
                    {'artifact': 'r1-codex-luna-source-context-2.json',
                     'bytes': len(contents['r1-codex-luna-source-context-2.json'])},
                ],
                'required_source_ranges': [
                    {'segments': [
                        {'artifact': 'r1-codex-luna-source-segment-001-001.txt',
                         'index': 1, 'line_start': 1, 'line_end': 1,
                         'raw_bytes': len(contents['r1-codex-luna-source-segment-001-001.txt']),
                         'predicted_visible_bytes': len(contents['r1-codex-luna-source-segment-001-001.txt']) + 8,
                         'content_sha256': digest('r1-codex-luna-source-segment-001-001.txt')},
                        {'artifact': 'r1-codex-luna-source-segment-001-002.txt',
                         'index': 2, 'line_start': 2, 'line_end': 2,
                         'raw_bytes': len(contents['r1-codex-luna-source-segment-001-002.txt']),
                         'predicted_visible_bytes': len(contents['r1-codex-luna-source-segment-001-002.txt']) + 8,
                         'content_sha256': digest('r1-codex-luna-source-segment-001-002.txt')},
                    ]},
                    {'segments': [
                        {'artifact': 'r1-codex-luna-source-segment-002-001.txt',
                         'index': 1, 'line_start': 1, 'line_end': 1,
                         'raw_bytes': len(contents['r1-codex-luna-source-segment-002-001.txt']),
                         'predicted_visible_bytes': len(contents['r1-codex-luna-source-segment-002-001.txt']) + 8,
                         'content_sha256': digest('r1-codex-luna-source-segment-002-001.txt')},
                    ]},
                ],
            },
        },
    },
}
manifest_raw = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode() + b'\n'
(root / 'r1-evidence.manifest.json').write_bytes(manifest_raw)
lines[0:0] = [f'Evidence manifest SHA-256: {hashlib.sha256(manifest_raw).hexdigest()}']
(root / 'r1-codex-luna.prompt.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
PY
  SHIM_MODE=staged SHIM_ARGS_FILE="$S/last-args" SHIM_STAGE_DIR="$S/calls" \
    SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6.1-luna EFFORT=xhigh \
    MODE=prompt ROOT="$T" PROMPT="$S/r1-codex-luna.prompt.md" SCHEMA="$SHIM_FIXTURE_DIR/findings.schema.json" \
    OUT="$S/result.json" LOG="$S/adapter.log" RAW="$S/raw.ndjson" BASE=abc \
    bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
  local adapter_rc=$?
  if [ "$adapter_rc" -ne 0 ]; then
    printf 'staged Codex adapter stderr:\n' >&2
    sed -n '1,40p' "$S/err" >&2
    printf 'staged Codex adapter stdout:\n' >&2
    sed -n '1,40p' "$S/out" >&2
    printf 'staged Codex adapter log:\n' >&2
    sed -n '1,40p' "$S/adapter.log" >&2
  fi
  assert_eq "staged Codex proof exits successfully" "$adapter_rc" 0
  calls=$(wc -l < "$S/calls.log" | tr -d ' ')
  assert_eq "Codex uses separate resumable turns for prepared proof, source review, and findings" "$calls" 13
  if [ "$calls" = 13 ]; then
    python3 - "$S" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve(strict=True)
expected = [
    ['r1-patch-p01-001.txt', 'r1-patch-p01-002.txt'],
    ['r1-codex-luna-source-context-1.json'],
    ['r1-codex-luna-source-context-2.json'],
    ['r1-codex-luna-source-segment-001-001.txt'],
    ['r1-codex-luna-source-segment-001-002.txt'],
    ['r1-codex-luna-source-segment-002-001.txt'],
    ['r1-evidence.md'],
]
for index, names in enumerate(expected, 1):
    prompt = (root / 'calls' / f'call-{index}.stdin').read_text(encoding='utf-8')
    actual = [line.removeprefix('Read exactly: cat -- ')
              for line in prompt.splitlines() if line.startswith('Read exactly: cat -- ')]
    wanted = [str(root / name) for name in names]
    assert actual == wanted, (index, actual, wanted)
    args = (root / 'calls' / f'call-{index}.args').read_text(encoding='utf-8').splitlines()
    assert '--ephemeral' not in args, (index, args)
    assert '--output-schema' not in args, (index, args)
    assert 'default_permissions="council-proof"' in args, (index, 'unrestricted prepared proof turn')
    profile = next(arg for arg in args if arg.startswith('permissions.council-proof.filesystem='))
    expected_entries = {':minimal': 'read', **dict.fromkeys(wanted, 'read')}
    if sys.platform == 'darwin':
        expected_entries.update({':slash_tmp': 'deny', '/private/var/tmp': 'deny'})
    fields = '{' + ','.join(json.dumps(key) + '=' + json.dumps(access)
                            for key, access in expected_entries.items()) + '}'
    assert profile.split('=', 1)[1] == fields, (index, 'proof turn can read other artifacts')
    assert 'permissions.council-proof.network.enabled=false' in args, args
    assert 'approval_policy="never"' in args, args
    assert 'sandbox_mode="read-only"' not in args and '-s' not in args, args
    if index == 1:
        assert args[0] == 'exec', args
        root_arg = args[args.index('-C') + 1]
        assert Path(root_arg).resolve(strict=True) == root.parent, args
    else:
        assert args[0] == 'exec' and args[1] == 'resume', args
        assert 'fixture-thread' in args, args

first_review_args = (root / 'calls' / 'call-8.args').read_text(encoding='utf-8').splitlines()
first_review_prompt = (root / 'calls' / 'call-8.stdin').read_text(encoding='utf-8')
next_review_args = (root / 'calls' / 'call-9.args').read_text(encoding='utf-8').splitlines()
next_review_prompt = (root / 'calls' / 'call-9.stdin').read_text(encoding='utf-8')
required_review_args = (root / 'calls' / 'call-10.args').read_text(encoding='utf-8').splitlines()
ready_review_args = (root / 'calls' / 'call-12.args').read_text(encoding='utf-8').splitlines()
final_args = (root / 'calls' / 'call-13.args').read_text(encoding='utf-8').splitlines()
final_prompt = (root / 'calls' / 'call-13.stdin').read_text(encoding='utf-8')
for args in (first_review_args, next_review_args, required_review_args, ready_review_args, final_args):
    assert args[0:2] == ['exec', 'resume'], args
    assert 'fixture-thread' in args, args
    assert 'sandbox_mode="read-only"' in args, args
    assert not any('council-proof' in arg for arg in args), args
assert 'Review this prepared assignment' in first_review_prompt, first_review_prompt
assert 'already been read in earlier explicit turns' in first_review_prompt, first_review_prompt
assert 'at most 6 command_execution calls total' in first_review_prompt, first_review_prompt
assert 'Aim for at most two source reads per investigation turn' in first_review_prompt, first_review_prompt
assert 'Next evidence question:' in next_review_prompt and 'src/two.ts' in next_review_prompt, next_review_prompt
assert 'searches as well as reads: plan at most 5 and return continue' in next_review_prompt, next_review_prompt
for prompt in (first_review_prompt, next_review_prompt):
    assert 'Do not execute tests, builds, linters, or type checks' in prompt, prompt
    assert 'use existing CI evidence' in prompt, prompt
    assert '`npx` runs only' not in prompt, prompt
assert 'Of that allowance, 0 of 4 repository tool calls are used and 4 remain.' in first_review_prompt, first_review_prompt
assert ('The previous turn ran 1 of its 6 allowed command_execution calls and returned 0.1 KiB of its 32 KiB.'
        in next_review_prompt), next_review_prompt
assert 'Of that allowance, 1 of 4 repository tool calls are used and 3 remain.' in next_review_prompt, next_review_prompt
exhausted_prompt = (root / 'calls' / 'call-12.stdin').read_text(encoding='utf-8')
assert 'allowance is exhausted' in exhausted_prompt, exhausted_prompt
assert ('The previous turn ran 1 of its 6 allowed command_execution calls and returned 0.1 KiB of its 32 KiB.'
        in exhausted_prompt), exhausted_prompt
assert 'All 4 repository tool calls are used.' in exhausted_prompt, exhausted_prompt
required_review_prompt = (root / 'calls' / 'call-10.stdin').read_text(encoding='utf-8')
assert 'Next evidence question:' in required_review_prompt and 'src/three.ts' in required_review_prompt, required_review_prompt
completion = ('The runner verified that all scheduled prepared artifacts have already been read '
              'in earlier explicit turns.')
for prompt in (next_review_prompt, required_review_prompt, exhausted_prompt, first_review_prompt):
    assert prompt.count(completion) == 1, prompt
    assert 'Do not reread prepared artifacts.' in prompt, prompt
assert 'Return the final findings JSON' in final_prompt, final_prompt
for args, expected_schema in (
        (first_review_args, 'review-turn.schema.json'),
        (next_review_args, 'review-turn.schema.json'),
        (required_review_args, 'review-turn.schema.json'),
        (ready_review_args, 'review-turn.schema.json'),
        (final_args, 'findings.schema.json')):
    schema_index = args.index('--output-schema')
    assert Path(args[schema_index + 1]).name == expected_schema, args

events = [json.loads(line) for line in (root / 'raw.ndjson').read_text().splitlines()]
assert sum(event.get('type') == 'turn.started' for event in events) == 13
assert sum(event.get('type') == 'turn.completed' for event in events) == 13
threads = [event.get('thread_id') for event in events if event.get('type') == 'thread.started']
assert threads and set(threads) == {'fixture-thread'}, threads
assert sum(event.get('type') == 'item.started'
           and event.get('item', {}).get('type') == 'command_execution' for event in events) == 12
PY
    assert_eq "proof artifacts are staged in order with the final schema only on resume" "$?" 0
    assert_grep "staging keeps the exact findings output" "$S/result.json" '"findings": ?\['
  fi
  seat_env_reset "$_path"
}

test_seat_codex_resumes_unprepared_reviews() {
  local _path="$PATH"; seat_env
  local S="$T/seat-codex-unprepared" W="$T/seat-codex-unprepared-wrong" calls
  mkdir -p "$S" "$W" "$T/src"
  : > "$S/calls.log"
  printf 'first source\n' > "$T/src/first.ts"
  printf 'required source\n' > "$T/src/required.ts"
  printf 'evidence index\n' > "$S/r1-evidence.md"
  python3 - "$S" <<'PY'
import hashlib
import sys
from pathlib import Path

session = Path(sys.argv[1]).resolve()
target = b'required source\n'
prompt = (session / 'review.prompt.md')
prompt.write_text(
    'Review this unprepared assignment.\n'
    'use at most 4 repository tool calls before stopping this assignment.\n'
    f'Evidence navigation index: {session / "r1-evidence.md"}\n'
    'Required post-index original-source target: src/required.ts:1-1 tree '
    + 'a' * 40 + ' blob ' + 'b' * 40 + ' content SHA-256 '
    + hashlib.sha256(target).hexdigest() + ' reasons []\n', encoding='utf-8')
PY
  assert_eq "no-manifest target fixture is constructed" "$?" 0
  SHIM_MODE=resumable-no-manifest SHIM_EVIDENCE_INDEX="$S/r1-evidence.md" \
    SHIM_CALLS_FILE="$S/calls.log" SHIM_STAGE_DIR="$S/calls" \
    SEAT=codex-luna MODEL=gpt-6.1-luna EFFORT=xhigh MODE=prompt ROOT="$T" \
    PROMPT="$S/review.prompt.md" SCHEMA="$SHIM_FIXTURE_DIR/findings.schema.json" \
    OUT="$S/result.json" LOG="$S/adapter.log" RAW="$S/raw.ndjson" BASE=abc \
    bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
  local adapter_rc=$?
  if [ "$adapter_rc" -ne 0 ]; then
    printf 'no-manifest Codex adapter stderr:\n' >&2
    sed -n '1,40p' "$S/err" >&2
    printf 'no-manifest Codex adapter log:\n' >&2
    tail -n 40 "$S/adapter.log" >&2
    printf 'no-manifest Codex adapter stream:\n' >&2
    tail -n 60 "$S/raw.ndjson" >&2
  fi
  assert_eq "no-manifest Codex review exits successfully" "$adapter_rc" 0
  calls=$(wc -l < "$S/calls.log" | tr -d ' ')
  assert_eq "no-manifest Codex review uses bounded resumable turns" "$calls" 3
  assert_grep "no-manifest review starts with the review-turn schema" \
    "$S/calls/call-1.args" 'review-turn\.schema\.json'
  assert_nogrep "no-manifest review avoids one-shot ephemeral execution" \
    "$S/calls/call-1.args" '^--ephemeral$'
  if [ "$calls" = 3 ]; then
    python3 - "$S" "$SHIM_FIXTURE_DIR/findings.schema.json" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
expected_findings_schema = Path(sys.argv[2]).resolve()
first_args = (root / 'calls' / 'call-1.args').read_text().splitlines()
first_prompt = (root / 'calls' / 'call-1.stdin').read_text()
next_args = (root / 'calls' / 'call-2.args').read_text().splitlines()
next_prompt = (root / 'calls' / 'call-2.stdin').read_text()
final_args = (root / 'calls' / 'call-3.args').read_text().splitlines()
final_prompt = (root / 'calls' / 'call-3.stdin').read_text()

def schema_path(args):
    assert '--output-schema' in args, args
    path = Path(args[args.index('--output-schema') + 1])
    assert path.is_absolute(), args
    return path

assert first_args[0] == 'exec' and 'resume' not in first_args, first_args
first_schema = schema_path(first_args)
next_schema = schema_path(next_args)
final_schema = schema_path(final_args)
assert first_schema.name == 'review-turn.schema.json', first_args
assert next_schema.name == 'review-turn.schema.json', next_args
assert first_schema.parent == next_schema.parent, (first_args, next_args)
assert first_schema.parent.name.startswith('review-council-codex-stages.'), first_args
assert first_args[first_args.index('-s') + 1] == 'read-only', first_args
assert first_args[first_args.index('-C') + 1] == str(root.parent), first_args
assert next_args[:2] == ['exec', 'resume'] and 'fixture-thread' in next_args, next_args
assert final_args[:2] == ['exec', 'resume'] and 'fixture-thread' in final_args, final_args
assert final_schema.resolve() == expected_findings_schema, final_args
for args in (first_args, next_args, final_args):
    assert '--ephemeral' not in args, args
assert 'sandbox_mode="read-only"' in next_args, next_args
assert 'sandbox_mode="read-only"' in final_args, final_args
assert 'Review this unprepared assignment.' in first_prompt, first_prompt
assert 'Evidence navigation index:' in first_prompt, first_prompt
assert 'no prepared evidence was read in an earlier turn' in first_prompt, first_prompt
assert 'already been read in earlier explicit turns' not in first_prompt, first_prompt
assert 'already been read in earlier explicit turns' not in next_prompt, next_prompt
assert 'Next evidence question:' in next_prompt and 'src/required.ts:1-1' in next_prompt, next_prompt
assert 'Return the final findings JSON' in final_prompt, final_prompt
events = [json.loads(line) for line in (root / 'raw.ndjson').read_text().splitlines()]
assert sum(event.get('type') == 'turn.started' for event in events) == 3
assert sum(event.get('type') == 'turn.completed' for event in events) == 3
assert sum(event.get('type') == 'item.started'
           and event.get('item', {}).get('type') == 'command_execution' for event in events) == 2
PY
    assert_eq "no-manifest review preserves source checks and finalizes tool-free" "$?" 0
  fi
  assert_grep "no-manifest review keeps findings schema" "$S/result.json" '"findings": ?\['

  : > "$W/calls.log"
  cp "$S/r1-evidence.md" "$W/r1-evidence.md"
  sed "s|$S/r1-evidence.md|$W/r1-evidence.md|" "$S/review.prompt.md" > "$W/review.prompt.md"
  SHIM_MODE=resumable-no-manifest SHIM_UNPREPARED_TARGET=wrong \
    SHIM_EVIDENCE_INDEX="$W/r1-evidence.md" SHIM_CALLS_FILE="$W/calls.log" \
    SHIM_STAGE_DIR="$W/calls" SEAT=codex-luna MODEL=gpt-6.1-luna EFFORT=xhigh \
    MODE=prompt ROOT="$T" PROMPT="$W/review.prompt.md" \
    SCHEMA="$SHIM_FIXTURE_DIR/findings.schema.json" OUT="$W/result.json" \
    LOG="$W/adapter.log" RAW="$W/raw.ndjson" BASE=abc \
    bash "$SCRIPTS/seats.d/codex.sh" > "$W/out" 2> "$W/err"
  local wrong_rc=$?
  if [ "$wrong_rc" -ne 0 ]; then
    printf 'wrong-target Codex adapter stderr:\n' >&2
    sed -n '1,40p' "$W/err" >&2
    printf 'wrong-target Codex adapter log:\n' >&2
    tail -n 40 "$W/adapter.log" >&2
    printf 'wrong-target Codex adapter stream:\n' >&2
    tail -n 60 "$W/raw.ndjson" >&2
  fi
  assert_eq "unrelated repository reads do not satisfy the required target" "$wrong_rc" 0
  calls=$(wc -l < "$W/calls.log" | tr -d ' ')
  assert_eq "wrong target triggers one more bounded review turn" "$calls" 4
  if [ "$calls" = 4 ]; then
    python3 - "$W" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
required_turn = (root / 'calls' / 'call-3.stdin').read_text(encoding='utf-8')
assert 'Next evidence question:' in required_turn, required_turn
assert 'exact required original-source target' in required_turn, required_turn
assert 'src/required.ts:1-1' in required_turn, required_turn
PY
    assert_eq "adapter names the exact unmet target after an unrelated read" "$?" 0
  fi
  seat_env_reset "$_path"
}

test_seat_codex_luna_allows_five_commands_per_review_turn() {
  local _path="$PATH"; seat_env
  local L="$T/seat-codex-luna-five-calls" S="$T/seat-codex-sol-three-calls"
  mkdir -p "$L" "$S"
  printf '%s\n' 'use at most 120 repository tool calls before stopping this assignment.' > "$L/p.md"
  printf '%s\n' 'use at most 16 repository tool calls before stopping this assignment.' > "$S/p.md"
  : > "$L/calls.log"; : > "$S/calls.log"

  SHIM_MODE=multi-call SHIM_REVIEW_CALLS=5 SHIM_CALLS_FILE="$L/calls.log" \
    SHIM_STAGE_DIR="$L/calls" SEAT=codex-luna MODEL=gpt-6.1-luna EFFORT=xhigh \
    MODE=prompt ROOT="$T" PROMPT="$L/p.md" SCHEMA="$SHIM_FIXTURE_DIR/findings.schema.json" \
    OUT="$L/result.json" LOG="$L/adapter.log" RAW="$L/raw.ndjson" BASE=abc \
    bash "$SCRIPTS/seats.d/codex.sh" > "$L/out" 2> "$L/err"
  assert_eq "Luna accepts five bounded command calls in one review turn" "$?" 0
  assert_eq "Luna finalizes after the five-call review turn" \
    "$(wc -l < "$L/calls.log" | tr -d ' ')" 2
  assert_grep "Luna review prompt states the six-call turn cap" \
    "$L/calls/call-1.stdin" 'at most 6 command_execution calls total'
  assert_grep "Luna still returns the findings schema" "$L/result.json" '"findings": ?\['
  assert_eq "the bounded-turn rules open the first review prompt, before the assignment" \
    "$(head -n 1 "$L/calls/call-1.stdin" | grep -c '^This review runs in bounded explicit turns\. The turn rules after the assignment below ')" 1
  assert_grep "Luna plans one call under its cap, searches included" "$L/calls/call-1.stdin" \
    'Every command counts toward that limit, searches as well as reads: plan at most 5 and return continue'
  assert_grep "the review prompt uses existing CI evidence instead of local runtime checks" "$L/calls/call-1.stdin" \
    'Do not execute tests, builds, linters, or type checks; use existing CI evidence'
  assert_nogrep "the review prompt omits optional local runner instructions" "$L/calls/call-1.stdin" \
    'A permitted test|`npx` runs only|`yarn`, `npm` or `pnpm` script runs only'
  python3 - "$SCRIPTS/lib/readonly-bash-guard.py" <<'PY'
import importlib.util
import re
import sys

spec = importlib.util.spec_from_file_location('guard', sys.argv[1])
guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
def refused(command):
    try:
        guard.validate(command)
    except guard.Blocked:
        return True
    return False
names = re.fullmatch(r'\^\(([a-z|-]+)\)\(:\|\$\)', guard.SCRIPT_READ_NAMES.pattern).group(1).split('|')
assert not any(refused(f'{runner} {name}') or refused(f'npm run {name}:unit')
               for runner in ('yarn', 'pnpm') for name in names), 'an allowed script name is refused'
assert all(refused(command) for command in (
    'node --test src/lib.py', 'python3 -c 1', 'make test', 'tsc --noEmit', 'yarn ts',
    'yarn jest', 'npm run build', 'npx tsx src/a.ts', 'npx vitest src',
    'npx playwright test', 'npx eslint --fix src', 'npx prettier --check --write src',
    'yarn test -u')), 'a forbidden program runs'
assert not any(refused(command) for command in (
    'npx jest src', 'npx vitest run src', 'npx tsc --noEmit', 'npx eslint src', 'npx mocha',
    'npx prettier --check src', 'pytest -q')), 'an allowed runner is refused'
PY
  assert_eq "the read-only guard retains its command policy" "$?" 0
  assert_grep "the review prompt spells the search limiter with its space" "$L/calls/call-1.stdin" \
    'Keep the space in every result limiter, as in `\| head -80`\.'

  SHIM_MODE=multi-call SHIM_REVIEW_CALLS=3 SHIM_CALLS_FILE="$S/calls.log" \
    SHIM_STAGE_DIR="$S/calls" SEAT=codex-sol MODEL=gpt-5.6-sol EFFORT=max \
    MODE=prompt ROOT="$T" PROMPT="$S/p.md" SCHEMA="$SHIM_FIXTURE_DIR/findings.schema.json" \
    OUT="$S/result.json" LOG="$S/adapter.log" RAW="$S/raw.ndjson" BASE=abc \
    bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
  assert_eq "Sol continues a review turn over its two-call pacing limit" "$?" 0
  assert_eq "Sol finalizes after the three-call review turn" \
    "$(wc -l < "$S/calls.log" | tr -d ' ')" 2
  assert_grep "Sol review prompt states the two-call turn cap" \
    "$S/calls/call-1.stdin" 'at most 2 command_execution calls total'
  assert_grep "Sol plans its whole two-call cap" "$S/calls/call-1.stdin" \
    'plan at most 2 and return continue'
  assert_grep "the seat log records the pacing overrun" "$S/adapter.log" \
    '^codex adapter: review turn 1 ran 3 command calls, over its pacing limit of 2; the read audit has no per-turn call rule, so the review continues$'

  printf '%s\n' 'use at most 1 repository tool calls before stopping this assignment.' > "$S/p.md"
  : > "$S/calls.log"
  SHIM_MODE=multi-call SHIM_REVIEW_CALLS=3 SHIM_CALLS_FILE="$S/calls.log" \
    SHIM_STAGE_DIR="$S/calls" SEAT=codex-sol MODEL=gpt-5.6-sol EFFORT=max \
    MODE=prompt ROOT="$T" PROMPT="$S/p.md" SCHEMA="$SHIM_FIXTURE_DIR/findings.schema.json" \
    OUT="$S/result.json" LOG="$S/adapter.log" RAW="$S/raw.ndjson" BASE=abc \
    bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
  assert_eq "a review turn past the assignment's repository-call allowance still fails" "$?" 1
  assert_eq "and no findings turn follows it" "$(wc -l < "$S/calls.log" | tr -d ' ')" 1
  assert_grep "the refusal names the exceeded allowance" "$S/err" \
    "^codex adapter: review turn exceeded the assignment's repository-call allowance$"
  seat_env_reset "$_path"
}

# A real prepared Codex assignment: about 20 KiB patch chunks, packets and 8 KiB source segments.
seat_codex_prepared_session() {
  local R=$1 S=$2
  mkrepo "$R"; mkdir -p "$R/src" "$S"
  python3 - "$R" <<'PY' || return
from pathlib import Path
import sys
root = Path(sys.argv[1])
sources = []
for index in range(6):
    sources.append(f'def fn{index:02d}(value=None):\n    return "{"x" * 10000}"\n')
    (root / 'src' / f'use{index:02d}.py').write_text(
        f'from src.lib import fn{index:02d}\n\ndef use{index:02d}():\n'
        f'    return fn{index:02d}("{"y" * 8000}")\n')
(root / 'src/lib.py').write_text('\n'.join(sources))
PY
  git -C "$R" add . && git -C "$R" commit -qm base || return
  local base; base=$(git -C "$R" rev-parse HEAD)
  python3 - "$R/src/lib.py" <<'PY' || return
from pathlib import Path
import sys
path = Path(sys.argv[1])
path.write_text(path.read_text().replace('return "x', 'return "y', 6))
PY
  printf "REV_BASE='%s'\nREV_BRANCH='feature'\nREV_DEFAULT='main'\nREV_ROOT='%s'\nREV_SCOPE='branch'\n" \
    "$base" "$R" > "$S/scope.env"
  printf 'src/lib.py\n' > "$S/files.txt"; : > "$S/untracked.txt"
  printf '%s\n' '{"seats":[{"seat":"codex-luna","adapter":"codex","model":"gpt-6-luna","effort":"xhigh"},{"seat":"codex-luna-2","adapter":"codex","model":"gpt-6-luna","effort":"xhigh"},{"seat":"codex-luna-3","adapter":"codex","model":"gpt-6-luna","effort":"xhigh"},{"seat":"codex-luna-4","adapter":"codex","model":"gpt-6-luna","effort":"xhigh"}]}' > "$S/roster.json"
  local manifest bundle
  manifest=$(REV_PATCH_CHUNKS=1 REV_SOURCE_CONTEXT=1 \
    python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 1 --phase discovery 2>/dev/null) || return
  bundle=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["assignments"]["codex-luna"]["bundle"])' "$manifest") || return
  "$SCRIPTS/rev-prompt.sh" "$S" 1 codex-luna "$bundle" stage-repair --evidence "$manifest" \
    >/dev/null 2>&1
}

seat_exact_repair_retry_case() {
  (
    local variant=$1
    seat_env
    export REVIEW_COUNCIL_HOST=codex CODEX_HOME="$T/$variant-codex-home" SHIM_MODE=exitcode
    export SHIM_CALLS_FILE="$T/$variant-calls" SHIM_ARGS_FILE="$T/$variant-args"
    unset REV_CODEX_EFFORT
    local R="$T/$variant-root" S="$T/$variant-session" bundle manifest prompt
    local launcher="$SCRIPTS/rev-seat.sh" first_calls=1 first_receipt="1 [2] None"
    local -a first_env=(env)
    mkdir -p "$CODEX_HOME"; : > "$SHIM_CALLS_FILE"
    seat_codex_prepared_session "$R" "$S" || { fail "prepared parent session"; return; }
    bundle=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["assignments"]["codex-luna"]["bundle"])' \
      "$S/r1-evidence.manifest.json") || return
    printf '{}\n' > "$S/r1-codex-luna.audit-invalid.json"
    cat > "$S/escalation.json" <<'JSON'
{"version":1,"seat":"escalate-sol","family":"sol","adapter":"codex","model":"gpt-6.2-sol","effort":"high","lab":"openai","extra":false,"substitutes_for":"codex-luna"}
JSON
    manifest=$(python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 1x --phase repair \
      --assignment "escalate-sol=$bundle" --parent-assignment 1:codex-luna) \
      || { fail "prepared repair session"; return; }
    "$SCRIPTS/rev-prompt.sh" "$S" 1x escalate-sol "$bundle" retry-fixture \
      --phase verification --evidence "$manifest" >/dev/null || { fail "rendered repair prompt"; return; }
    prompt="$S/r1x-escalate-sol.prompt.md"
    if [ "$variant" = terminal-intent ]; then
      local shim="$T/$variant-bin"
      mkdir "$shim"
      cat > "$shim/python3" <<'BASH'
#!/bin/bash
if [ "$1" = "$ATTEMPT_HELPER" ] && [ "$2" = record ]; then exit 1; fi
exec "$REAL_PYTHON" "$@"
BASH
      chmod +x "$shim/python3"
      first_env+=("REAL_PYTHON=$(command -v python3)" "PATH=$shim:$PATH"
        "ATTEMPT_HELPER=$SCRIPTS/lib/rev-attempt.py")
      first_receipt="1 [] 2"
    elif [ "$variant" = zero-tool ]; then
      local copy="$T/$variant-plugin"
      copy_writable_tree "$SK" "$copy"
      launcher="$copy/scripts/rev-seat.sh"
      cat > "$copy/scripts/seats.d/codex.sh" <<'BASH'
#!/bin/bash
printf 'adapter\n' >> "$SHIM_CALLS_FILE"
[ "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" = 1 ]
BASH
      first_calls=2
      first_receipt="2 [2] None"
    fi
    assert_exit "$variant: first wrapper reaches the adapter and records exit 2" 2 \
      "${first_env[@]}" "$launcher" escalate-sol "$S" 1x "$prompt"
    assert_eq "$variant: initial adapter calls" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" "$first_calls"
    assert_eq "$variant: first wrapper leaves the expected lifecycle" "$(seat_repair_attempt_state "$S")" "$first_receipt"
    mv "$S/r1x-escalate-sol.exit" "$S/first.exit" || { fail "first repair exit was published"; return; }
    cat > "$S/escalation.json" <<'JSON'
{"version":1,"seat":"escalate-opus","family":"opus","adapter":"claude","model":"opus","effort":"high","lab":"anthropic","extra":false,"substitutes_for":"escalate-sol"}
JSON
    if [ "$variant" = ordinary ]; then
      cp "$prompt" "$S/original-prompt"
      printf '\nEvidence manifest SHA-256: %064d\n' 0 >> "$prompt"
      "$SCRIPTS/rev-seat.sh" escalate-sol "$S" 1x "$prompt" > "$S/bad.out" 2> "$S/bad.err"
      assert_eq "wrong proof spends no additional provider call" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" 1
      mv "$S/original-prompt" "$prompt" || return
      cp "$manifest" "$S/original-manifest"
      printf '\n' >> "$manifest"
      "$SCRIPTS/rev-seat.sh" escalate-sol "$S" 1x "$prompt" > "$S/bad.out" 2> "$S/bad.err"
      assert_grep "changed manifest refuses the original prompt" "$S/bad.err" 'does not match its prepared proof'
      assert_eq "changed manifest spends no additional provider call" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" 1
      mv "$S/original-manifest" "$manifest" || return
    fi
    if [ "$variant" = stale-reservation ]; then
      local shim="$T/$variant-bin" real_python
      real_python=$(command -v python3)
      mkdir "$shim"
      cat > "$shim/python3" <<'BASH'
#!/bin/bash
if [ "$1" = "$ATTEMPT_HELPER" ] && [ "$2" = reserve-repair-retry ]; then
  PATH="$REAL_PATH" "$LAUNCHER" "$5" "$3" "$4" "$6" >/dev/null 2>&1
  printf '%s\n' "$?" > "$COMPETING_EXIT"
fi
exec "$REAL_PYTHON" "$@"
BASH
      chmod +x "$shim/python3"
      assert_exit "a stale launcher stops when locked reservation refuses" 1 env \
        REAL_PYTHON="$real_python" REAL_PATH="$PATH" PATH="$shim:$PATH" \
        ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" LAUNCHER="$launcher" \
        COMPETING_EXIT="$S/competing.exit" "$launcher" escalate-sol "$S" 1x "$prompt"
      assert_eq "competing wrapper spent the one outstanding retry" "$(cat "$S/competing.exit")" 2
      assert_eq "stale launcher spends no third call" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" 2
      assert_eq "stale launcher leaves completed history intact" "$(seat_repair_attempt_state "$S")" '2 [2, 2] None'
      assert_eq "stale launcher preserves the competing wrapper's exit" "$(cat "$S/r1x-escalate-sol.exit")" 2
      return
    fi
    assert_exit "$variant: exact retry reaches the original adapter after successor selection changes" 2 \
      "$launcher" escalate-sol "$S" 1x "$prompt"
    assert_eq "$variant: exact retry calls the adapter once more" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" "$((first_calls + 1))"
    assert_eq "$variant: the lifecycle records both completed wrappers" "$(seat_repair_attempt_state "$S")" "$((first_calls + 1)) [2, 2] None"
    if [ "$variant" = ordinary ]; then
      assert_grep "exact retry keeps the prepared model" "$SHIM_ARGS_FILE" '^gpt-6\.2-sol$'
      assert_grep "exact retry keeps the prepared effort" "$SHIM_ARGS_FILE" '^model_reasoning_effort=high$'
      assert_exit "a terminal pair of wrapper failures cannot retry a third time" 1 \
        "$launcher" escalate-sol "$S" 1x "$prompt"
      assert_eq "a terminal pair spends no third call" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" 2
      assert_eq "a terminal pair leaves the same record" "$(seat_repair_attempt_state "$S")" '2 [2, 2] None'
      cat > "$S/escalation.json" <<'JSON'
{"version":1,"seat":"escalate-sol","family":"sol","adapter":"codex","model":"gpt-6.2-sol","effort":"high","lab":"openai","extra":false,"substitutes_for":"codex-luna-s2"}
JSON
      assert_exit "the same model on another assignment cannot reopen the terminal repair" 1 \
        "$launcher" escalate-sol "$S" 1x "$prompt"
      assert_eq "reselecting the model spends no third call" "$(wc -l < "$SHIM_CALLS_FILE" | tr -d ' ')" 2
      assert_eq "reselecting the model preserves proof history" "$(seat_repair_attempt_state "$S")" '2 [2, 2] None'
    fi
  )
}

seat_repair_attempt_state() {
  python3 - "$1/attempts" <<'PYTHON'
import json
import sys
from pathlib import Path

for path in sorted(Path(sys.argv[1]).glob('*.json')):
    record = json.loads(path.read_text())
    if record.get('seat') == 'escalate-sol':
        print(record['calls'], record.get('launches', []),
              record.get('terminal_intent', {}).get('exit'))
PYTHON
}

test_seat_exact_repair_retry_uses_the_prepared_executor() {
  local variant
  for variant in ordinary terminal-intent zero-tool stale-reservation; do
    seat_exact_repair_retry_case "$variant"
  done
}

# Prints the first segment stage's number, its last read, and the post-index target read.
seat_codex_segment_stage() {
  python3 - "$SCRIPTS/lib/codex-proof-stages.py" "$1" "$2" <<'PY'
import re
import subprocess
import sys
from pathlib import Path

helper, prompt, stages = sys.argv[1:]
subprocess.run([sys.executable, helper, '--prompt', prompt, '--seat', 'codex-luna',
                '--model', 'gpt-6-luna', '--stage-dir', stages], check=True,
               capture_output=True)
for path in sorted(Path(stages).glob('stage-*.prompt')):
    reads = [line[len('Read exactly: '):] for line in path.read_text().splitlines()
             if line.startswith('Read exactly: ')]
    if '(required source segments)' in path.read_text().splitlines()[0]:
        print(int(re.search(r'stage-(\d+)', path.name).group(1)))
        print(reads[-1])
        break
target = re.search(r'^Required post-index original-source target: (\S+):(\d+)-(\d+) ',
                   Path(prompt).read_text(), re.M)
print(f'sed -n {target.group(2)},{target.group(3)}p {target.group(1)}')
PY
}

test_seat_codex_repairs_a_prepared_evidence_under_read() {
  ( local _path="$PATH"; seat_env
    local R="$T/stage-repair-root" S="$T/stage-repair-session" D="$T/stage-repair-dup" plan stage missing target calls
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    plan=$(seat_codex_segment_stage "$S/r1-codex-luna.prompt.md" "$T/stage-repair-plan") \
      || { fail "prepared Codex stage plan"; return; }
    stage=$(printf '%s\n' "$plan" | sed -n 1p)
    missing=$(printf '%s\n' "$plan" | sed -n 2p)
    target=$(printf '%s\n' "$plan" | sed -n 3p)
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_STAGE_SLIP="$stage:under" SHIM_POST_INDEX_COMMAND="$target" \
      SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6-luna \
      EFFORT=xhigh MODE=prompt ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" \
      SCHEMA="$SK/schema/findings.schema.json" OUT="$S/r1-codex-luna.json" \
      LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" BASE=abc \
      bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "an in-order under-read stage does not fail the seat" "$?" 0
    assert_eq "the repair turn reads exactly the missing artifact" \
      "$(grep '^Read exactly: ' "$S/calls/call-$((stage + 1)).stdin")" "Read exactly: $missing"
    assert_grep "the seat log names the repair" "$S/r1-codex-luna.log" \
      "^codex adapter: .*repair.*$(basename "$missing")"
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit accepts the repaired stream" "$?" 0

    calls=$(wc -l < "$S/calls.log" | tr -d ' ')
    rm -rf "$S/calls"; mkdir -p "$S/calls"; : > "$S/calls.log"
    rm -f "$S/r1-codex-luna.stream.ndjson" "$S/r1-codex-luna.json" "$S/r1-codex-luna.log"
    SHIM_MODE=staged-audit SHIM_STAGE_SLIP="$stage:dup" SHIM_POST_INDEX_COMMAND="$target" \
      SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6-luna \
      EFFORT=xhigh MODE=prompt ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" \
      SCHEMA="$SK/schema/findings.schema.json" OUT="$S/r1-codex-luna.json" \
      LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" BASE=abc \
      bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a repeated required source segment does not fail the seat" "$?" 0
    assert_eq "the repeat needs no repair turn" "$(wc -l < "$S/calls.log" | tr -d ' ')" \
      "$((calls - 1))"
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit accepts the repeated read" "$?" 0
    assert_eq "the repeat is only an audit advisory" "$(python3 -c '
import json, sys
audit = json.load(open(sys.argv[1]))
print(sorted({row["code"] for row in audit["violations"]}),
      "duplicate-required-source-segment" in {row["code"] for row in audit["advisories"]})
' "$S/r1-codex-luna.read-audit.json")" "[] True"
    assert_exit "the repaired run used one more turn than the plan" 0 test "$calls" -gt "$stage"
    seat_env_reset "$_path"
  )
}

test_seat_codex_refuses_evidence_over_its_context_window() {
  ( local _path="$PATH"; seat_env
    local R="$T/capacity-root" S="$T/capacity-session" target
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    printf '%s\n' '{"client_version":"0.0.0-test","models":[{"slug":"gpt-6-luna","visibility":"list","context_window":20000,"effective_context_window_percent":95}]}' \
      > "$T/capacity-small.json"
    mkdir -p "$S/calls"; : > "$S/calls.log"
    REVIEW_COUNCIL_CODEX_MODELS_CACHE="$T/capacity-small.json" SHIM_MODE=staged-audit \
      SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "evidence over the model's context window makes an unusable seat" "$?" 2
    assert_eq "the refusal comes before any codex call" "$(wc -l < "$S/calls.log" | tr -d ' ')" 0
    assert_grep "the seat log names the projection and the limit" "$S/r1-codex-luna.log" \
      "^codex adapter: .*needs ~[0-9]+ tokens .*over 10450 \(55% of gpt-6-luna's 19000 usable\)$"

    printf '%s\n' '{"client_version":"0.0.0-test","models":[{"slug":"gpt-6-sol","visibility":"list","context_window":20000,"effective_context_window_percent":95}]}' \
      > "$T/capacity-unlisted.json"
    mkdir -p "$S/calls-unknown"; : > "$S/calls-unknown.log"
    REVIEW_COUNCIL_CODEX_MODELS_CACHE="$T/capacity-unlisted.json" SHIM_MODE=staged-audit \
      SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls-unknown" \
      SHIM_CALLS_FILE="$S/calls-unknown.log" SEAT=codex-luna MODEL=gpt-6-luna EFFORT=xhigh \
      MODE=prompt ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" \
      SCHEMA="$SK/schema/findings.schema.json" OUT="$S/unknown.json" LOG="$S/unknown.log" \
      RAW="$S/unknown.stream.ndjson" BASE=abc bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a model the cache does not list launches as before" "$?" 0
    assert_grep "the seat log says the capacity is unknown" "$S/unknown.log" \
      '^codex adapter: context capacity unknown \(.*gpt-6-luna.*\)$'
    seat_env_reset "$_path"
  )
}

test_seat_codex_manifest_bound_is_the_writers_bound() {
  ( local _path="$PATH"; seat_env
    local R="$T/manifest-bound-root" S="$T/manifest-bound-session"
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    python3 - "$SCRIPTS" "$S" <<'PY'
import importlib.util
import hashlib
import re
import sys
from pathlib import Path

scripts, session = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(scripts / 'lib'))
import review_limits
spec = importlib.util.spec_from_file_location('stages', scripts / 'lib' / 'codex-proof-stages.py')
stages = importlib.util.module_from_spec(spec); spec.loader.exec_module(stages)
bound = getattr(review_limits, 'MANIFEST_MAX_BYTES', None)
assert bound == 16 * 1024 * 1024, bound
assert getattr(stages, 'MANIFEST_MAX_BYTES', None) is bound
assert '48 * 1024 * 1024' not in (scripts / 'lib' / 'codex-proof-stages.py').read_text()

prompt = session / 'r1-codex-luna.prompt.md'
manifest = session / 'r1-evidence.manifest.json'
original_prompt, original_manifest = prompt.read_text(), manifest.read_bytes()

def bind(size):
    raw = original_manifest + b' ' * (size - len(original_manifest))
    manifest.write_bytes(raw)
    prompt.write_text(re.sub(r'(?m)^Evidence manifest SHA-256: [0-9a-f]{64}$',
                             'Evidence manifest SHA-256: ' + hashlib.sha256(raw).hexdigest(),
                             original_prompt))

bind(bound + 1)
try:
    stages.prepared_stages(prompt, 'codex-luna', 'gpt-6-luna', session / 'stages-over')
except stages.StageError as error:
    assert 'exceeds its bounded size' in str(error), error
else:
    raise AssertionError('a manifest over the bound reached the stage plan')
bind(bound)
planned = stages.prepared_stages(prompt, 'codex-luna', 'gpt-6-luna', session / 'stages-at')
assert planned, 'a manifest at the bound must reach its identity checks and plan stages'
PY
    assert_eq "a Codex seat refuses exactly the manifests the writer refuses" "$?" 0
    seat_env_reset "$_path"
  )
}

test_seat_codex_capacity_refusal_is_terminal() {
  ( local _path="$PATH"; seat_env
    local R="$T/capacity-terminal-root" S="$T/capacity-terminal-session" target prompt token
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    prompt="$S/r1-codex-luna.prompt.md"
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' "$prompt")
    printf '%s\n' '{"client_version":"0.0.0-test","models":[{"slug":"gpt-6-luna","visibility":"list","context_window":20000,"effective_context_window_percent":95}]}' \
      > "$T/capacity-terminal-small.json"
    mkdir -p "$S/calls"; : > "$S/calls.log"
    REVIEW_COUNCIL_CODEX_MODELS_CACHE="$T/capacity-terminal-small.json" SHIM_MODE=staged-audit \
      SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$prompt" > "$S/out" 2> "$S/err"
    assert_eq "the over-capacity seat fails once" "$?" 2
    assert_exit "the refusal leaves a capacity-refusal record" 0 test -s "$S/r1-codex-luna.capacity-refusal"
    assert_grep "the record names the projection and the budget" "$S/r1-codex-luna.capacity-refusal" \
      '"projected_tokens": [0-9]+'
    python3 - "$SCRIPTS/lib/rev-attempt.py" "$S" "$prompt" <<'PY'
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('attempt', sys.argv[1])
attempt = importlib.util.module_from_spec(spec); spec.loader.exec_module(attempt)
session = Path(sys.argv[2])
assert attempt.terminal_failure(session, '1', 'codex-luna', Path(sys.argv[3])), \
    'one deterministic capacity refusal is already a terminal failure'
assert not attempt.terminal_failure(session, '1', 'codex-luna-2', Path(sys.argv[3]))
PY
    assert_eq "a single capacity refusal is a recorded terminal failure" "$?" 0
    token=0123456789abcdef0123456789abcdef
    python3 "$SCRIPTS/lib/rev-attempt.py" reserve "$S" 1 codex-luna "$prompt" "$token" > "$S/reserve.out" 2> "$S/reserve.err"
    assert_eq "reserve refuses to relaunch a capacity refusal" "$?" 2
    assert_grep "the refusal tells the orchestrator to replace the assignment" "$S/reserve.err" \
      'capacity refusal; replace the assignment'
    seat_env_reset "$_path"
  )
}

test_workhorse_escalation_skips_a_family_that_cannot_hold_the_assignment() {
  ( local S="$T/chain-capacity"; mkdir -p "$S"
    printf '%s\n' '{"client_version":"0.0.0-test","models":[{"slug":"gpt-6-sol","visibility":"list","context_window":872000,"effective_context_window_percent":95}]}' \
      > "$T/chain-capacity-models.json"
    REVIEW_COUNCIL_HOST=claude REVIEW_COUNCIL_CODEX_MODELS_CACHE="$T/chain-capacity-models.json" \
      python3 - "$SCRIPTS/lib" "$S" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import workhorse
session = Path(sys.argv[2])
specs = {
    'cursor-grok': None,
    'luna': None,
    'sol': {'adapter': 'codex', 'model': 'gpt-6-sol', 'effort': 'high', 'lab': 'openai'},
    'sonnet': {'adapter': 'claude', 'model': 'sonnet', 'effort': 'high', 'lab': 'anthropic'},
    'opus': {'adapter': 'claude', 'model': 'opus', 'effort': 'high', 'lab': 'anthropic'},
}
available = dict(specs)
workhorse._candidates = lambda host, include_cursor=True: (None, available)
(session / 'roster.json').write_text(json.dumps({'seats': [
    {'seat': 'codex-luna', 'adapter': 'codex', 'model': 'gpt-6-luna', 'effort': 'high',
     'lab': 'openai', 'extra': False}]}))

def record(tokens, reads):
    for stale in session.glob('r*-codex-luna.capacity-refusal'):
        stale.unlink()
    (session / 'r2-evidence.manifest.json').write_text(json.dumps({
        'task_capacity': {'seats': {'codex-luna': {
            'mandatory_repository_reads': reads, 'repository_source_target': None}}}}))
    if tokens is not None:
        (session / 'r2-codex-luna.capacity-refusal').write_text(json.dumps({
            'schema_version': 1, 'projected_tokens': tokens}))

def chosen(**gone):
    available.clear()
    available.update({family: None if family in gone else spec for family, spec in specs.items()})
    return workhorse.escalate(session, 'codex-luna')['seat']

def refused(**gone):
    try:
        chosen(**gone)
    except ValueError as error:
        assert 'no eligible family can hold this assignment' in str(error), str(error)
    else:
        raise AssertionError('no family should hold this assignment')

record(500_000, 2)
assert chosen(sonnet=1) == 'escalate-opus', 'Sol holds 455620 tokens and cannot take 500000'
refused(sonnet=1, opus=1)
assert chosen() == 'escalate-sonnet', 'a Claude seat holds 550000 tokens'
record(847_423, 2)
refused()  # a Claude seat compacts above 550000 tokens

record(None, 25)
refused()

record(None, 4)
assert chosen() == 'escalate-sonnet', 'a small assignment still takes the next family'
assert chosen(sonnet=1) == 'escalate-sol', 'and Sol when it fits'
PY
    assert_eq "escalation skips a family that cannot hold the failed assignment" "$?" 0
  )
}

test_seat_codex_review_turn_reads_a_hashless_prompt_copy() {
  ( local _path="$PATH"; seat_env
    local R="$T/hashless-root" S="$T/hashless-session" target before review
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    before=$(shasum -a 256 "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls" \
      SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6-luna EFFORT=xhigh MODE=prompt \
      ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" SCHEMA="$SK/schema/findings.schema.json" \
      OUT="$S/r1-codex-luna.json" LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" \
      BASE=abc bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a seat reading the hashless copy completes" "$?" 0
    review=$(grep -lx '# Reviewer contract' "$S"/calls/call-*.stdin)
    assert_eq "one review turn carries the assignment prompt" "$(printf '%s\n' "$review" | grep -c .)" 1
    assert_nogrep "the review turn sees no content hash" "$review" 'SHA-256 [0-9a-f]{64}'
    assert_nogrep "the review turn sees no tree or blob identity" "$review" ' (tree|blob) [0-9a-f]{40}'
    assert_grep "the review turn keeps every evidence read" "$review" \
      '^Required source segment 1/1: run cat -- .* visible bytes [0-9]+$'
    assert_grep "the receipted prompt keeps its hashes" "$S/r1-codex-luna.prompt.md" \
      '^Required source segment 1/1: .* content SHA-256 [0-9a-f]{64}$'
    assert_eq "the receipted prompt is unchanged" "$(shasum -a 256 "$S/r1-codex-luna.prompt.md")" "$before"
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit validates against the receipted prompt" "$?" 0
    seat_env_reset "$_path"
  )
}

test_seat_codex_refuses_a_review_command_the_read_audit_rejects() {
  ( local _path="$PATH"; seat_env
    local R="$T/refused-command-root" S="$T/refused-command-session" target
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" \
      SHIM_REVIEW_EXTRA_COMMAND='rg -n fn03 src | head-80' SHIM_STAGE_DIR="$S/calls" \
      SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6-luna EFFORT=xhigh MODE=prompt \
      ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" SCHEMA="$SK/schema/findings.schema.json" \
      OUT="$S/r1-codex-luna.json" LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" \
      BASE=abc bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a review turn running a command the read audit rejects ends the seat with the refusal code" "$?" 8
    assert_grep "the seat log names the audit's code" "$S/r1-codex-luna.log" \
      '^codex adapter: review turn ran a command the read audit rejects \(unsupported-shell-command\)$'
    assert_eq "no findings turn runs after the refused turn" \
      "$(grep -l 'findings.schema.json' "$S"/calls/call-*.args | wc -l | tr -d ' ')" 0
    printf '%s\n' '{"summary":"checked","findings":[]}' > "$S/r1-codex-luna.json"
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit rejects the same stream" "$?" 2
    assert_grep "for the same code" "$S/r1-codex-luna.read-audit.json" \
      '"code":"unsupported-shell-command"'
    seat_env_reset "$_path"
  )
}

test_seat_codex_continues_a_review_turn_over_its_call_limit() {
  ( local _path="$PATH"; seat_env
    local R="$T/paced-turn-root" S="$T/paced-turn-session" target
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_REVIEW_FIRST_STATUS=continue \
      SHIM_REVIEW_EXTRA_READS=$'sed -n 1,1p src/lib.py\nsed -n 4,4p src/lib.py\nsed -n 7,7p src/lib.py\nsed -n 13,13p src/lib.py\nsed -n 1,1p src/use00.py\nsed -n 1,1p src/use01.py' \
      SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6-luna \
      EFFORT=xhigh MODE=prompt ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" \
      SCHEMA="$SK/schema/findings.schema.json" OUT="$S/r1-codex-luna.json" \
      LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" BASE=abc \
      bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a Luna review turn of seven small calls continues and finalizes" "$?" 0
    assert_eq "opening and resumed prompts treat the two-read target as pacing" "$(grep -lF \
      'Aim for at most two source reads per investigation turn' "$S"/calls/call-*.stdin | wc -l | tr -d ' ')" 2
    assert_eq "opening and resumed prompts remind reviewers to avoid unmatched shell quotes" "$(grep -lF \
      'Use a fixed string without embedded quotes and close each quoted path.' "$S"/calls/call-*.stdin | wc -l | tr -d ' ')" 2
    assert_eq "the findings prompt does not self-reject a valid proof for pacing" "$(grep -lF \
      'A pacing overrun alone does not make proof incomplete.' "$S"/calls/call-*.stdin | wc -l | tr -d ' ')" 1
    assert_grep "the seat log records the pacing overrun" "$S/r1-codex-luna.log" \
      '^codex adapter: review turn 1 ran 7 command calls, over its pacing limit of 6; the read audit has no per-turn call rule, so the review continues$'
    assert_eq "the next review turn shows the measured overrun" "$(grep -l \
      'The previous turn ran 7 of its 6 allowed command_execution calls and returned [0-9.]* KiB of its 32 KiB\. That is over the per-turn limit: keep this turn within 6\.' \
      "$S"/calls/call-*.stdin | wc -l | tr -d ' ')" 1
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit accepts the same stream" "$?" 0
    assert_eq "with no violation or advisory" "$(python3 -c '
import json, sys
audit = json.load(open(sys.argv[1]))
print(audit["status"], len(audit["violations"]), len(audit["advisories"]))
' "$S/r1-codex-luna.read-audit.json" 2>&1)" "valid 0 0"
    seat_env_reset "$_path"
  )
}

test_seat_codex_repairs_provisional_citations_once() {
  ( local _path="$PATH"; seat_env
    local R="$T/citation-repair-root" S="$T/citation-repair-session" target
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    printf '%s\n' '{"summary":"checked","findings":[{"severity":"P2","file":"a.txt","line_start":1,"line_end":1,"claim":"Recorded fixture value is ambiguous.","evidence":"The file contains a single letter.","suggested_fix":"Use the same accepted value with a clearer description.","confidence":0.8}]}' \
      > "$S/provisional.json"
    run_citation_fixture() {
      local calls="$S/calls-$1"
      mkdir -p "$calls"; : > "$calls.log"; : > "$S/r1-codex-luna.stream.ndjson"
      SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" \
        SHIM_PROVISIONAL_FINDINGS="$S/provisional.json" SHIM_STAGE_DIR="$calls" \
        SHIM_CALLS_FILE="$calls.log" SEAT=codex-luna MODEL=gpt-6-luna EFFORT=xhigh MODE=prompt \
        ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" SCHEMA="$SK/schema/findings.schema.json" \
        OUT="$S/r1-codex-luna.json" LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" \
        BASE=abc bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    }
    run_citation_fixture clean
    assert_eq "a repairable citation gap completes the seat" "$?" 0
    assert_eq "exactly one extra schema turn repairs the citation" \
      "$(grep -l 'findings.schema.json' "$S"/calls-clean/call-*.args | wc -l | tr -d ' ')" 2
    local repair="$S/calls-clean/call-$(wc -l < "$S/calls-clean.log" | tr -d ' ')"
    assert_grep "the repair uses the same Codex thread" "$repair.args" '^fixture-thread$'
    assert_grep "the repair asks only for the missing citation" "$repair.stdin" '^Read exactly: sed -n 1,1p a\.txt$'
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the normal post-run audit credits the repaired citation" "$?" 0
    assert_grep "the repaired result keeps the source-bound finding" "$S/r1-codex-luna.json" '"file":"a\.txt"'
    SHIM_REVIEW_EXTRA_COMMAND='sed -n 1,1p src/use00.py' SHIM_REVIEW_EXTRA_EXIT=0 \
      SHIM_REVIEW_EXTRA_BYTES=64 run_citation_fixture contaminated
    assert_eq "a contaminated transcript gets no citation repair turn" \
      "$(grep -l 'findings.schema.json' "$S"/calls-contaminated/call-*.args | wc -l | tr -d ' ')" 1
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_grep "the contaminated transcript has mismatched source bytes" "$S/r1-codex-luna.read-audit.json" \
      '"code":"source-output-mismatch"'
    SHIM_CITATION_EXTRA_READ=1 run_citation_fixture extra
    assert_eq "even a normally allowed extra read is refused during repair" "$?" 8
    assert_grep "the refusal identifies a repair outside the exact read set" "$S/err" \
      'citation repair did not run the exact bounded reads'
    assert_eq "there is no second citation repair turn" \
      "$(grep -l 'findings.schema.json' "$S"/calls-extra/call-*.args | wc -l | tr -d ' ')" 2
    seat_env_reset "$_path"
  )
}

test_seat_codex_voids_a_review_turn_over_32_kib_and_continues() {
  ( local _path="$PATH"; seat_env
    local R="$T/void-turn-root" S="$T/void-turn-session" target reread final
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_REVIEW_REREAD=1 \
      SHIM_REVIEW_EXTRA_READS=$'sed -n 1,5p src/lib.py\nsed -n 13,17p src/lib.py' \
      SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" SEAT=codex-luna MODEL=gpt-6-luna \
      EFFORT=xhigh MODE=prompt ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" \
      SCHEMA="$SK/schema/findings.schema.json" OUT="$S/r1-codex-luna.json" \
      LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" BASE=abc \
      bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a review turn over 32 KiB continues and the seat finalizes" "$?" 0
    assert_grep "the seat log names the voided turn and its ranges" "$S/r1-codex-luna.log" \
      '^codex adapter: review turn 1 returned [0-9]+ bytes, over 32 KiB, so the read audit credits none of its reads \(src/lib\.py:10-11, src/lib\.py:1-5, src/lib\.py:13-17\); the review continues$'
    reread=$(grep -l '^Next evidence question:' "$S"/calls/call-*.stdin)
    assert_eq "the voided target read is asked for again in one more turn" \
      "$(printf '%s\n' "$reread" | grep -c .)" 1
    assert_grep "that turn names the voided reads" "$reread" \
      "The read audit credits no read or search from that turn, because it returned over 32 KiB: no finding may cite a range only that turn read \(src/lib\.py:10-11, src/lib\.py:1-5, src/lib\.py:13-17\) unless a later turn of at most 32 KiB reads it again\."
    assert_grep "and asks for the exact required target the read audit has not credited" "$reread" \
      'Before finalizing, read what the read audit has not credited yet, in explicit turns of at most 32 KiB: the exact required original-source target src/lib\.py:10-11\.'
    assert_grep "the seat log says why the review continues" "$S/r1-codex-luna.log" \
      '^codex adapter: review turn 1 returned ready before the read audit credited every required read; the review continues$'
    final=$(grep -l 'findings.schema.json' "$S"/calls/call-*.args)
    final=${final%.args}.stdin
    assert_grep "the findings turn lists the ranges no credited read covers" "$final" \
      '^The read audit credits none of these ranges, which this review read only in a turn over 32 KiB or by a command it flags: src/lib\.py:1-5, src/lib\.py:13-17\. Cite them only where the prepared evidence covers them\.$'
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit accepts the same stream" "$?" 0
    assert_eq "voiding the oversized turn only by its advisory" "$(python3 -c '
import json, sys
audit = json.load(open(sys.argv[1]))
print(audit["status"], len(audit["violations"]), sorted({row["code"] for row in audit["advisories"]}))
' "$S/r1-codex-luna.read-audit.json" 2>&1)" "valid 0 ['tool-turn-output-too-large']"
    seat_env_reset "$_path"
  )
}

test_seat_codex_keeps_the_reads_beside_a_failed_command_over_32_kib() {
  ( local _path="$PATH"; seat_env
    local R="$T/failed-command-root" S="$T/failed-command-session" target next final
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_REVIEW_FIRST_STATUS=continue \
      SHIM_REVIEW_EXTRA_COMMAND='yarn test src/lib.test.ts' SHIM_REVIEW_EXTRA_EXIT=1 \
      SHIM_REVIEW_EXTRA_BYTES=49152 SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" \
      SEAT=codex-luna MODEL=gpt-6-luna EFFORT=xhigh MODE=prompt ROOT="$R" \
      PROMPT="$S/r1-codex-luna.prompt.md" SCHEMA="$SK/schema/findings.schema.json" \
      OUT="$S/r1-codex-luna.json" LOG="$S/r1-codex-luna.log" RAW="$S/r1-codex-luna.stream.ndjson" \
      BASE=abc bash "$SCRIPTS/seats.d/codex.sh" > "$S/out" 2> "$S/err"
    assert_eq "a failing test run over 32 KiB beside the target read does not fail the seat" "$?" 0
    assert_nogrep "the seat log voids no turn" "$S/r1-codex-luna.log" 'over 32 KiB'
    next=$(grep -l '^Next evidence question:' "$S"/calls/call-*.stdin)
    assert_eq "one review turn follows the seat's continue" "$(printf '%s\n' "$next" | grep -c .)" 1
    assert_grep "it measures only the successful output against the 32 KiB" "$next" \
      'The previous turn ran 2 of its 6 allowed command_execution calls and returned [0-9]\.[0-9] KiB of its 32 KiB\.'
    assert_nogrep "and credits that turn's reads" "$next" 'credits no read or search from that turn'
    final=$(grep -l 'findings.schema.json' "$S"/calls/call-*.args)
    final=${final%.args}.stdin
    assert_nogrep "the findings turn lists no uncredited range" "$final" 'The read audit credits none'
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit accepts the same stream" "$?" 0
    assert_eq "advising only on the failed run's own size" "$(python3 -c '
import json, sys
audit = json.load(open(sys.argv[1]))
print(audit["status"], len(audit["violations"]), sorted({row["code"] for row in audit["advisories"]}))
' "$S/r1-codex-luna.read-audit.json" 2>&1)" "valid 0 ['tool-output-too-large', 'tool-turn-output-too-large']"
    seat_env_reset "$_path"
  )
}

test_seat_codex_prepared_stage_refusal_is_a_hard_audit_failure() {
  ( local _path="$PATH"; seat_env
    local R="$T/refused-stage-root" S="$T/refused-stage-session" calls
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_CODEX_VERSION=0.137.0 SHIM_MODE=staged-audit SHIM_STAGE_SLIP='1:unassigned' SHIM_STAGE_DIR="$S/calls" \
      SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "a refused prepared stage is an unusable seat" "$?" 2
    assert_grep "an older CLI keeps the read-only sandbox" "$S/calls/call-1.args" '^read-only$'
    assert_nogrep "an older CLI does not receive a named profile" "$S/calls/call-1.args" '^default_permissions='
    assert_grep "a rejected prepared stage leaves a durable audit" "$S/r1-codex-luna.read-audit.json" \
      '"code":"unnamed-session-artifact"'
    calls=$(wc -l < "$S/calls.log" | tr -d ' ')
    SHIM_MODE=staged-audit SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "a same-label prepared-stage retry is refused" "$?" 2
    assert_grep "the durable audit makes the assignment replaceable" "$S/err" 'failed a hard evidence audit'
    assert_eq "a rejected prepared-stage retry does not reach the provider" \
      "$(wc -l < "$S/calls.log" | tr -d ' ')" "$calls"
    seat_env_reset "$_path"
  )
}

test_seat_codex_review_turn_refusal_is_a_hard_audit_failure() {
  ( local _path="$PATH"; seat_env
    local R="$T/refused-turn-root" S="$T/refused-turn-session" target calls
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    local diagnostic
    for diagnostic in 'codex adapter: prepared evidence read audit rejected the stream: diagnostic' \
      'codex adapter: review turn ran a command the read audit rejects (unsupported-shell-command)'; do
      SHIM_MODE=exitcode SHIM_EXIT_CODE=8 SHIM_EXIT_STDERR="$diagnostic" SHIM_CALLS_FILE="$S/calls.log" \
        "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
      assert_eq "a CLI exit 8 is an unusable seat" "$?" 2
      assert_exit "provider diagnostics do not create a hard read-audit failure" 1 \
        test -e "$S/r1-codex-luna.read-audit.json"
    done
    assert_eq "the exact retry reaches the provider despite its diagnostic text" \
      "$(wc -l < "$S/calls.log" | tr -d ' ')" 2
    : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" \
      SHIM_REVIEW_EXTRA_COMMAND='node --test src/lib.py' SHIM_STAGE_DIR="$S/calls" \
      SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "a refused review turn is an unusable seat" "$?" 2
    assert_eq "rev-seat audits the refused stream as a hard evidence failure" "$(python3 -c '
import json, sys
audit = json.load(open(sys.argv[1]))
print(audit["status"], audit["evidence_scoped"],
      "unsupported-shell-command" in {row["code"] for row in audit["violations"]})
' "$S/r1-codex-luna.read-audit.json" 2>&1)" "invalid True True"
    assert_grep "the seat log names the replacement rule" "$S/r1-codex-luna.log" \
      '^bounded-read audit rejected full-scope evidence review; replace this assignment on another eligible seat; never relaunch this seat under this label$'
    assert_eq "the seat log lists the audit's violation codes, sorted and unique" \
      "$(grep '^bounded-read audit violations: ' "$S/r1-codex-luna.log")" "$(python3 -c '
import json, sys
audit = json.load(open(sys.argv[1]))
print("bounded-read audit violations: " + ",".join(sorted({row["code"] for row in audit["violations"]})))
' "$S/r1-codex-luna.read-audit.json" 2>&1)"
    assert_grep "and names the refused command's code" "$S/r1-codex-luna.log" \
      '^bounded-read audit violations: .*unsupported-shell-command'
    calls=$(wc -l < "$S/calls.log" | tr -d ' ')
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls" \
      SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "the exact relaunch is refused" "$?" 2
    assert_grep "as a hard evidence audit failure" "$S/err" 'failed a hard evidence audit'
    assert_eq "before any provider call" "$(wc -l < "$S/calls.log" | tr -d ' ')" "$calls"
    seat_env_reset "$_path"
  )
}

test_seat_codex_findings_turn_refusal_is_a_hard_audit_failure() {
  ( local _path="$PATH"; seat_env
    local R="$T/refused-findings-root" S="$T/refused-findings-session" target calls
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_FINDINGS_UNASSIGNED_READ=1 \
      SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "a hard violation in the findings turn rejects the seat" "$?" 2
    assert_grep "a rejected findings turn leaves a durable audit" "$S/r1-codex-luna.read-audit.json" \
      '"code":"unnamed-session-artifact"'
    calls=$(wc -l < "$S/calls.log" | tr -d ' ')
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls" \
      SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "a rejected findings turn cannot retry the same assignment" "$?" 2
    assert_eq "the blocked findings retry spends no provider call" \
      "$(wc -l < "$S/calls.log" | tr -d ' ')" "$calls"
    seat_env_reset "$_path"
  )
}

test_seat_codex_audits_the_final_turn_even_when_its_read_is_allowed() {
  ( local _path="$PATH"; seat_env
    local R="$T/allowed-final-read-root" S="$T/allowed-final-read-session" target
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    mkdir -p "$S/calls"; : > "$S/calls.log"
    SHIM_MODE=staged-audit SHIM_POST_INDEX_COMMAND="$target" SHIM_FINDINGS_ALLOWED_READ="$target" \
      SHIM_STAGE_DIR="$S/calls" SHIM_CALLS_FILE="$S/calls.log" \
      "$SCRIPTS/rev-seat.sh" codex-luna "$S" 1 "$S/r1-codex-luna.prompt.md" > "$S/out" 2> "$S/err"
    assert_eq "even an allowed command cannot be used in the findings turn" "$?" 1
    assert_grep "a final turn with an allowed command still receives a full replay" \
      "$S/r1-codex-luna.read-audit.json" '"status":"valid"'
    seat_env_reset "$_path"
  )
}

test_seat_codex_runs_at_the_maximum_window_unless_switched_off() {
  ( local _path="$PATH"; seat_env
    local R="$T/raised-root" S="$T/raised-session" target run switch
    seat_codex_prepared_session "$R" "$S" || { fail "prepared Codex session fixture"; return; }
    target=$(sed -n 's/^Required post-index original-source target: \([^:]*\):\([0-9]*\)-\([0-9]*\) .*/sed -n \2,\3p \1/p' \
      "$S/r1-codex-luna.prompt.md")
    for run in off short on; do
      printf '{"models":[{"slug":"gpt-6-luna","visibility":"list","context_window":20000,"effective_context_window_percent":95,"max_context_window":%s}]}\n' \
        "$([ "$run" = short ] && echo 30000 || echo 1000000)" > "$T/raised-$run.json"
      mkdir -p "$S/calls-$run"; : > "$S/calls-$run.log"
      rm -f "$S/r1-codex-luna.stream.ndjson" "$S/r1-codex-luna.json"
      switch=(); [ "$run" != off ] || switch=(REVIEW_COUNCIL_CODEX_MAX_CONTEXT_WINDOW=0)
      env -u REVIEW_COUNCIL_CODEX_MAX_CONTEXT_WINDOW ${switch[@]+"${switch[@]}"} \
        REVIEW_COUNCIL_CODEX_MODELS_CACHE="$T/raised-$run.json" SHIM_MODE=staged-audit \
        SHIM_POST_INDEX_COMMAND="$target" SHIM_STAGE_DIR="$S/calls-$run" \
        SHIM_CALLS_FILE="$S/calls-$run.log" SEAT=codex-luna MODEL=gpt-6-luna EFFORT=xhigh \
        MODE=prompt ROOT="$R" PROMPT="$S/r1-codex-luna.prompt.md" \
        SCHEMA="$SK/schema/findings.schema.json" OUT="$S/r1-codex-luna.json" LOG="$S/$run.log" \
        RAW="$S/r1-codex-luna.stream.ndjson" BASE=abc bash "$SCRIPTS/seats.d/codex.sh" \
        > "$S/out" 2> "$S/err"
      printf '%s\n' "$?" > "$S/$run.exit"
    done
    assert_eq "with the switch off an oversized seat still refuses" "$(cat "$S/off.exit")" 1
    assert_eq "the refusal comes before any codex call" "$(wc -l < "$S/calls-off.log" | tr -d ' ')" 0
    assert_nogrep "the switched-off refusal does not mention the maximum" "$S/off.log" 'maximum'
    assert_eq "by default the seat runs at the larger window" "$(cat "$S/on.exit")" 0
    assert_eq "every codex call passes the larger window" \
      "$(grep -lx 'model_context_window=1000000' "$S"/calls-on/call-*.args | wc -l | tr -d ' ')" \
      "$(wc -l < "$S/calls-on.log" | tr -d ' ')"
    assert_exit "the run made codex calls" 0 test "$(wc -l < "$S/calls-on.log" | tr -d ' ')" -gt 3
    assert_grep "the seat log names the raised window" "$S/on.log" \
      "^codex adapter: running gpt-6-luna at its 1000000-token maximum context window: the assignment needs ~[0-9]+ tokens before review, within 522500$"
    python3 "$SCRIPTS/lib/review-read-audit.py" audit --adapter codex \
      --raw "$S/r1-codex-luna.stream.ndjson" --prompt "$S/r1-codex-luna.prompt.md" --root "$R" \
      --session "$S" --seat codex-luna --out "$S/r1-codex-luna.read-audit.json" >/dev/null 2>&1
    assert_eq "the post-run audit accepts the raised-window run" "$?" 0
    assert_eq "a maximum too small for the evidence still refuses" "$(cat "$S/short.exit")" 1
    assert_grep "the refusal names the maximum window" "$S/short.log" \
      'over 15675 at its 30000-token maximum window$'
    assert_eq "no codex call ran at a short maximum" "$(wc -l < "$S/calls-short.log" | tr -d ' ')" 0
    seat_env_reset "$_path"
  )
}

test_seat_codex_failure_reason_reaches_the_seat_log() {
  local _path="$PATH"; seat_env
  local S="$T/seat-codex-failure-reason"; seat_roster "$S"
  printf '%s\n' 'use at most 1 repository tool calls before stopping this assignment.' > "$S/p.md"
  SHIM_MODE=multi-call SHIM_REVIEW_CALLS=3 \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" > "$S/out" 2> "$S/err"
  assert_eq "an adapter refusal is an unusable seat" "$?" 2
  assert_grep "the seat log names the adapter's refusal" "$S/r1-codex-sol.log" \
    "^codex adapter: review turn exceeded the assignment's repository-call allowance$"
  assert_grep "the orchestrator still sees the refusal on stderr" "$S/err" \
    "codex adapter: review turn exceeded the assignment's repository-call allowance"
  seat_env_reset "$_path"
}

test_seat_codex() {
  local _path="$PATH"; seat_env
  local S="$T/seat-codex"; seat_roster "$S"; seat_codex_prompt "$S/p.md"; : > "$T/args.env"
  printf 'stale marker\n' > "$S/r1-codex-sol.started"
  mkdir -p "$S/calls"; : > "$S/calls.log"
  SHIM_MODE=ok SHIM_CALLS_FILE="$S/calls.log" SHIM_STAGE_DIR="$S/calls" \
    CMUX_CODEX_HOOKS_DISABLED=0 CMUX_COMPUTER_USE_MCP_DISABLED=0 \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" > "$T/out.txt"; local rc=$?
  assert_eq "codex ok exit" "$rc" 0
  assert_exit "codex launch records a start marker" 0 test -f "$S/r1-codex-sol.started"
  assert_eq "launch marker records pid and process start identity" \
    "$(wc -l < "$S/r1-codex-sol.started" | tr -d ' ')" 3
  assert_grep "launch marker identifies a CLI launch" "$S/r1-codex-sol.started" '^cli$'
  assert_grep "launch marker stores the wrapper pid" "$S/r1-codex-sol.started" '^[0-9]+$'
  assert_grep "launch marker stores the process start time" "$S/r1-codex-sol.started" \
    '^[A-Z][a-z]{2} [A-Z][a-z]{2} [ 0-9][0-9] [0-9:]{8} [0-9]{4}$'
  assert_grep "prints summary line" "$T/out.txt" '^seat=codex-sol round=1 exit=0 findings=1$'
  assert_grep "writes .exit" "$S/r1-codex-sol.exit" '^0$'
  assert_grep "json copied" "$S/r1-codex-sol.json" '"severity": ?"P1"'
  assert_grep "log has exec line" "$S/r1-codex-sol.log" '^exec: .*git diff abc123'
  assert_grep "log has done line" "$S/r1-codex-sol.log" '^done: exit=0'
  assert_grep "review prompt via stdin" "$S/calls/call-1.stdin" 'review the diff'
  assert_grep "findings prompt via stdin" "$T/args.stdin" 'Return the final findings JSON'
  assert_grep "model comes from the roster" "$T/args" '^gpt-5.6-sol$'
  assert_grep "effort comes from the roster" "$T/args" '^model_reasoning_effort=max$'
  assert_grep "prompt review uses compact reviewer instructions" "$T/args" '^model_instructions_file=.*scripts/lib/reviewer-instructions.md$'
  # the seat's environment is not visible in argv: REV_ACTIVE is the recursion guard, -C is the repo root
  assert_grep "seat carries REV_ACTIVE=1" "$T/args.env" '^REV_ACTIVE=1$'
  assert_nogrep "no seat runs unguarded" "$T/args.env" '^REV_ACTIVE=unset$'
  assert_grep "seat disables cmux hooks" "$T/args.env" '^CMUX_CODEX_HOOKS_DISABLED=1$'
  assert_grep "seat disables cmux computer-use MCP" "$T/args.env" '^CMUX_COMPUTER_USE_MCP_DISABLED=1$'
  assert_grep "seat records its cwd" "$T/args.env" '^cwd=/'
  assert_grep "codex gets the repo root with -C" "$S/calls/call-1.args" "^$T$"
  assert_grep "read-only sandbox" "$T/args" '^(read-only|sandbox_mode="read-only")$'
  assert_grep "schema passed" "$T/args" 'findings.schema.json$'
  assert_nogrep "no write flags" "$T/args" 'danger|workspace-write|--approve'
  SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-terra "$S" 2 "$S/p.md" >/dev/null
  assert_grep "terra model from the roster" "$T/args" '^gpt-5.6-terra$'
  assert_grep "terra effort is its own roster entry" "$T/args" '^model_reasoning_effort=xhigh$'
  assert_exit "notauth → 3" 3 env SHIM_MODE=notauth "$SCRIPTS/rev-seat.sh" codex-sol "$S" 3 "$S/p.md"
  assert_exit "ratelimit → 4" 4 env SHIM_MODE=ratelimit "$SCRIPTS/rev-seat.sh" codex-sol "$S" 4 "$S/p.md"
  local classifier_bin="$T/seat-classifier-bin" seat_path=$PATH
  mkdir -p "$classifier_bin"
  cat > "$classifier_bin/codex" <<'SH'
#!/bin/bash
case "${FAILURE_MODE:-}" in
  capacity) printf '%s\n' '{"type":"error","message":"Credit balance is too low; provider capacity exhausted"}' ;;
  prose) printf '%s\n' '{"type":"item.completed","item":{"type":"agent_message","text":"the reviewed code says quota exceeded"}}' ;;
esac
exit 1
SH
  chmod +x "$classifier_bin/codex"
  PATH="$classifier_bin:$PATH" FAILURE_MODE=capacity \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 4c "$S/p.md" >/dev/null 2>&1
  assert_eq "provider capacity exhaustion uses the quota exit" "$?" 4
  PATH="$classifier_bin:$PATH" FAILURE_MODE=prose \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 4p "$S/p.md" >/dev/null 2>&1
  assert_eq "quota words in model prose do not use the quota exit" "$?" 2
  PATH=$seat_path
  assert_exit "empty → 2" 2 env SHIM_MODE=empty "$SCRIPTS/rev-seat.sh" codex-sol "$S" 5 "$S/p.md"
  assert_exit "badjson → 2" 2 env SHIM_MODE=badjson "$SCRIPTS/rev-seat.sh" codex-sol "$S" 6 "$S/p.md"
  assert_grep "exit file records 2" "$S/r6-codex-sol.exit" '^2$'
  : > "$T/codex-notools-calls"
  SHIM_MODE=notools SHIM_CALLS_FILE="$T/codex-notools-calls" "$SCRIPTS/rev-seat.sh" codex-sol "$S" 6n "$S/p.md" > "$T/codex-notools.out" 2>&1
  assert_eq "Codex no-tool review exits unusable" "$?" 2
  assert_eq "Codex no-tool review retries once" "$(wc -l < "$T/codex-notools-calls" | tr -d ' ')" 4
  assert_grep "Codex no-tool log explains the rejection" "$S/r6n-codex-sol.log" 'answered without a single tool call \(attempt 2\)'
  assert_exit "codex-review needs --base" 1 env SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-review "$S" 7 "$S/p.md"
  SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-review "$S" 7 "$S/p.md" --base abc123 >/dev/null
  assert_grep "codex-review uses review subcommand" "$T/args" '^review$'
  assert_grep "codex-review passes base" "$T/args" '^abc123$'
  assert_nogrep "native review keeps its own instructions" "$T/args" '^model_instructions_file='
    assert_nogrep "codex-review passes no sandbox flag (exec review has no -s)" "$T/args" '^(-s|read-only)$'
  assert_exit "seat that is not in the roster → 1" 1 "$SCRIPTS/rev-seat.sh" mystery "$S" 8 "$S/p.md"
  "$SCRIPTS/rev-seat.sh" mystery "$S" 8 "$S/p.md" 2> "$T/noseat.err"
  assert_grep "unknown seat says run preflight first" "$T/noseat.err" 'run preflight first'
  assert_exit "missing prompt → 1" 1 "$SCRIPTS/rev-seat.sh" codex-sol "$S" 9 "$S/nope.md"
  # a session without a roster has not been through preflight: refuse, do not guess a model
  local N="$T/seat-noroster"; mkdir -p "$N"; echo "review" > "$N/p.md"
  assert_exit "no roster → 1" 1 "$SCRIPTS/rev-seat.sh" codex-sol "$N" 1 "$N/p.md"
  "$SCRIPTS/rev-seat.sh" codex-sol "$N" 1 "$N/p.md" 2> "$T/noroster.err"
  assert_grep "missing roster says run preflight first" "$T/noroster.err" 'run preflight first'
  # a roster naming an adapter this plugin has no script for is a broken roster, not a seat to guess at
  local A="$T/seat-badadapter"; mkdir -p "$A"; echo "review" > "$A/p.md"
  cat > "$A/roster.json" <<'JSON'
{ "generated_at": "t", "seats": [ { "seat": "codex-sol", "lab": "openai", "adapter": "nosuchcli", "model": "m", "effort": "max", "extra": false } ], "excluded": [] }
JSON
  assert_exit "roster adapter with no script → 1" 1 env SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$A" 1 "$A/p.md"
  # a truncated roster must fail like a missing one, not crash with a python traceback for an exit code
  local B="$T/seat-badroster"; mkdir -p "$B"; echo "review" > "$B/p.md"; printf '{ "seats": [ {' > "$B/roster.json"
  assert_exit "unreadable roster → 1" 1 env SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$B" 1 "$B/p.md"
  env SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$B" 1 "$B/p.md" 2> "$T/badroster.err"
  assert_grep "unreadable roster says run preflight first" "$T/badroster.err" 'run preflight first'
  # the agent seat is launched by the skill through the Agent tool - there is no CLI to run here
  assert_exit "agent seat → 1" 1 env SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" opus "$S" 1 "$S/p.md"
  "$SCRIPTS/rev-seat.sh" opus "$S" 1 "$S/p.md" 2> "$T/agent.err"
  assert_grep "agent seat explains itself" "$T/agent.err" 'Agent tool'
  # a failed run whose model stream merely quotes a 401 is "no output" (2), not "not signed in" (3)
  assert_exit "quoted 401 in stream → 2, not 3" 2 env SHIM_MODE=noise401 "$SCRIPTS/rev-seat.sh" codex-sol "$S" 10 "$S/p.md"
  assert_grep "the 401 really is in the raw stream" "$S/r10-codex-sol.stream.ndjson" '401 Unauthorized'
  # …and it reaches the LOG too, as the model's own `text:` line - that is exactly the line classify_failure
  # must ignore. Only CLI-originated lines decide sign-in and cap.
  assert_grep "the 401 is in the log as model text" "$S/r10-codex-sol.log" '^text: .*401 Unauthorized'
  assert_nogrep "no CLI-originated 401 line" "$S/r10-codex-sol.log" '^(error|exec|done): .*401'
  # the roster effort is the probed and receipted launch authority; later overrides cannot diverge
  assert_exit "REV_CODEX_EFFORT cannot lower the receipted effort" 1 env \
    REV_CODEX_EFFORT=high SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-terra "$S" 11 "$S/p.md"
  assert_exit "--effort cannot raise the receipted effort" 1 env \
    SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-terra "$S" 12 "$S/p.md" --effort max
  assert_exit "REV_CODEX_EFFORT cannot raise the receipted effort" 1 env \
    REV_CODEX_EFFORT=ultra SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$S" 13 "$S/p.md"
  SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-terra "$S" 14 "$S/p.md" --effort xhigh >/dev/null
  assert_grep "an exact matching effort preserves the roster launch" "$T/args" \
    '^model_reasoning_effort=xhigh$'
  # Codex requires the exact effort selected before its availability probe.
  local E="$T/seat-noeffort"; mkdir -p "$E"; echo "review" > "$E/p.md"
  cat > "$E/roster.json" <<'JSON'
{ "generated_at": "t", "seats": [ { "seat": "codex-sol", "lab": "openai", "adapter": "codex", "model": "gpt-5.6-sol", "effort": null, "extra": false } ], "excluded": [] }
JSON
  assert_exit "an effort-less Codex roster entry cannot launch" 1 env \
    SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$E" 1 "$E/p.md"

  local C="$T/seat-call-cap"; seat_roster "$C"; seat_codex_prompt "$C/p.md"
  : > "$T/capped-calls"
  local call
  for call in 1 2 3 4; do
    SHIM_MODE=ok SHIM_CALLS_FILE="$T/capped-calls" \
      "$SCRIPTS/rev-seat.sh" codex-sol "$C" cap "$C/p.md" >/dev/null
    assert_eq "adapter launch $call stays within the persistent cap" "$?" 0
  done
  printf '%s\n' '{"prior":"audit"}' > "$C/rcap-codex-sol.read-audit.json"
  local artifact
  for artifact in json read-audit.json stream.ndjson; do
    cp "$C/rcap-codex-sol.$artifact" "$C/before-cap.$artifact"
  done
  SHIM_MODE=ok SHIM_CALLS_FILE="$T/capped-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$C" cap "$C/p.md" >/dev/null 2>&1
  assert_eq "fifth adapter launch is rejected before launch" "$?" 7
  assert_eq "four capped review launches each use a bounded turn and a findings turn" \
    "$(wc -l < "$T/capped-calls" | tr -d ' ')" 8
  for artifact in json read-audit.json stream.ndjson; do
    assert_exit "cap refusal preserves prior $artifact" 0 \
      cmp -s "$C/before-cap.$artifact" "$C/rcap-codex-sol.$artifact"
  done
  assert_grep "cap refusal persists its diagnostic in the seat log" \
    "$C/rcap-codex-sol.log" '^persistent adapter-launch cap reached for this seat generation$'
  assert_grep "cap refusal writes a fresh exit" "$C/rcap-codex-sol.exit" '^7$'

  local A="$T/seat-archive-failure" archive_path="$T/archive-path" real_python
  seat_roster "$A"; seat_codex_prompt "$A/p.md"
  printf 'prior stream\n' > "$A/rarchive-codex-sol.stream.ndjson"
  mkdir -p "$archive_path"
  real_python=$(command -v python3)
  cat > "$archive_path/python3" <<'SH'
#!/bin/bash
if [ "$1" = "$ATTEMPT_HELPER" ] && [ "$2" = reserve ]; then
  "$REAL_PYTHON" - "$@" <<'PY'
import os
import runpy
import sys

helper, *args = sys.argv[1:]
replace = os.replace
def reject_stream_archive(source, destination):
    target = str(destination)
    if (os.environ.get('FAIL_REPLACE') == 'archive'
            and target.endswith('.stream.attempt1.ndjson')):
        raise OSError('injected transcript archival failure')
    if (os.environ.get('FAIL_REPLACE') == 'attempt-write'
            and '/attempts/' in target and target.endswith('.json')):
        raise OSError('injected attempt state write failure')
    return replace(source, destination)
os.replace = reject_stream_archive
sys.argv = [helper, *args]
runpy.run_path(helper, run_name='__main__')
PY
  exit $?
fi
exec "$REAL_PYTHON" "$@"
SH
  chmod +x "$archive_path/python3"
  : > "$T/archive-calls"
  PATH="$archive_path:$PATH" REAL_PYTHON="$real_python" FAIL_REPLACE=archive \
    ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SHIM_MODE=ok SHIM_CALLS_FILE="$T/archive-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$A" archive "$A/p.md" >/dev/null 2>&1
  assert_eq "failed transcript archival exits before provider launch" "$?" 1
  assert_eq "failed transcript archival consumes no provider call" \
    "$(wc -l < "$T/archive-calls" | tr -d ' ')" 0
  assert_eq "failed transcript archival leaves no empty attempt record" \
    "$(find "$A/attempts" -type f -name '*.json' -print | wc -l | tr -d ' ')" 0
  PATH="$archive_path:$PATH" REAL_PYTHON="$real_python" FAIL_REPLACE=attempt-write \
    ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SHIM_MODE=ok SHIM_CALLS_FILE="$T/archive-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$A" archive "$A/p.md" >/dev/null 2>&1
  assert_eq "failed reservation state write exits before provider launch" "$?" 1
  assert_eq "failed reservation state write consumes no provider call" \
    "$(wc -l < "$T/archive-calls" | tr -d ' ')" 0
  assert_grep "failed reservation state write restores the prior transcript" \
    "$A/rarchive-codex-sol.stream.ndjson" '^prior stream$'
  assert_eq "failed reservation state write removes its archived copy" \
    "$(find "$A" -maxdepth 1 -name 'rarchive-codex-sol.stream.attempt*.ndjson' -print | wc -l | tr -d ' ')" 0
  assert_eq "failed reservation state write leaves no empty attempt record" \
    "$(find "$A/attempts" -type f -name '*.json' -print | wc -l | tr -d ' ')" 0
  for call in 1 2 3 4; do
    SHIM_MODE=ok SHIM_CALLS_FILE="$T/archive-calls" \
      "$SCRIPTS/rev-seat.sh" codex-sol "$A" archive "$A/p.md" >/dev/null
    assert_eq "archive recovery retains provider call $call" "$?" 0
  done
  assert_eq "archive recovery retains all four review launches and their bounded turns" \
    "$(wc -l < "$T/archive-calls" | tr -d ' ')" 8

  local D="$T/seat-corrupt-cap"; seat_roster "$D"; seat_codex_prompt "$D/p.md"
  : > "$T/corrupt-calls"
  SHIM_MODE=ok SHIM_CALLS_FILE="$T/corrupt-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$D" corrupt "$D/p.md" >/dev/null
  printf '{' > "$(find "$D/attempts" -type f -name '*.json' -print -quit)"
  SHIM_MODE=ok SHIM_CALLS_FILE="$T/corrupt-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$D" corrupt "$D/p.md" >/dev/null 2>&1
  assert_eq "corrupt persistent attempt state fails closed" "$?" 1
  assert_eq "corrupt attempt state launches no replacement provider turn" \
    "$(wc -l < "$T/corrupt-calls" | tr -d ' ')" 2
  assert_grep "corrupt attempt state preserves the prior completion exit" \
    "$D/rcorrupt-codex-sol.exit" '^0$'

  local W="$T/seat-reserve-window"; seat_roster "$W"; seat_codex_prompt "$W/p.md"
  echo 0 > "$W/rblocked-codex-sol.exit"
  printf 'prior launch\n' > "$W/rblocked-codex-sol.started"
  local python_bin="$T/reserve-python-bin" real_python reserve_pid reserve_rc i=0
  real_python=$(command -v python3)
  mkdir -p "$python_bin"
  cat > "$python_bin/python3" <<'SH'
#!/bin/bash
if [ "$1" = "$RESERVE_HELPER" ] && [ "$2" = reserve ]; then
  : > "$RESERVE_READY"
  while [ ! -e "$RESERVE_RELEASE" ]; do sleep 0.02; done
  exit 7
fi
exec "$REAL_PYTHON" "$@"
SH
  chmod +x "$python_bin/python3"
  env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" \
    RESERVE_HELPER="$SCRIPTS/lib/rev-attempt.py" RESERVE_READY="$T/reserve.ready" \
    RESERVE_RELEASE="$T/reserve.release" SHIM_MODE=ok \
    "$SCRIPTS/rev-seat.sh" codex-sol "$W" blocked "$W/p.md" > "$T/reserve.out" 2>&1 &
  reserve_pid=$!
  while [ ! -e "$T/reserve.ready" ] && kill -0 "$reserve_pid" 2>/dev/null && [ "$i" -lt 100 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$T/reserve.ready" ]; then
    fail "reserve test reaches the blocked reservation" "wrapper exited before reservation"
  elif grep -qx '0' "$W/rblocked-codex-sol.exit"; then
    ok "the prior exit remains until a reservation succeeds"
  else
    fail "the prior exit remains until a reservation succeeds" "the old exit was removed or changed"
  fi
  assert_eq "a blocked reservation preserves prior launch evidence" \
    "$(cat "$W/rblocked-codex-sol.started")" "prior launch"
  : > "$T/reserve.release"
  wait "$reserve_pid"; reserve_rc=$?
  assert_eq "blocked cap refusal exits with reserve status" "$reserve_rc" 7
  assert_grep "blocked cap refusal publishes a fresh exit" "$W/rblocked-codex-sol.exit" '^7$'
  assert_grep "blocked cap refusal persists its diagnostic" \
    "$W/rblocked-codex-sol.log" '^persistent adapter-launch cap reached for this seat generation$'
  seat_env_reset "$_path"
}
test_seat_zero_tool_incomplete_proof_keeps_its_retry() {
  local _path="$PATH"; seat_env
  local S="$T/seat-zero-tool-proof" bin="$T/seat-zero-tool-bin" label
  seat_roster "$S"; seat_codex_prompt "$S/p.md"; mkdir -p "$bin"
  cat > "$bin/codex" <<'SH'
#!/bin/bash
out=""; prev=""; schema=""
for a in "$@"; do
  [ "$prev" != "-o" ] || out=$a
  [ "$prev" != "--output-schema" ] || schema=${a##*/}
  prev=$a
done
if [ "$(wc -l < "$ZERO_TOOL_CALLS" | tr -d ' ')" -lt 2 ]; then
  printf '%s\n' call >> "$ZERO_TOOL_CALLS"
  cat > /dev/null
  if [ "$schema" = review-turn.schema.json ]; then
    printf '%s\n' '{"type":"thread.started","thread_id":"fixture-thread"}' '{"type":"turn.started"}' '{"type":"turn.completed"}'
    printf '%s\n' '{"status":"ready","next_step":""}' > "$out"
  else
    printf '%s\n' '{"type":"thread.started","thread_id":"fixture-thread"}' '{"type":"turn.started"}' \
      '{"type":"item.completed","item":{"id":"answer","type":"agent_message","text":"INCOMPLETE PROOF"}}' \
      '{"type":"turn.completed"}'
    printf '%s\n' '{"summary":"INCOMPLETE PROOF: no assigned source was read","findings":[]}' > "$out"
  fi
  exit 0
fi
exec "$SHIM_CODEX" "$@"
SH
  chmod +x "$bin/codex"
  SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$S" 2 "$S/p.md" >/dev/null 2>&1
  assert_eq "label 2's setup launch exits 0" "$?" 0
  assert_eq "label 2 starts with a completed launch on record" \
    "$(python3 -c 'import glob,json,sys; print([r.get("launches") for r in (json.load(open(p)) for p in glob.glob(sys.argv[1] + "/attempts/*.json")) if (r.get("panel"), r.get("seat")) == ("2", "codex-sol")])' "$S")" \
    "[[0]]"
  # With a completed launch on record, only discarding the zero-tool answer lets label 2's retry reserve.
  for label in 1 2; do
    : > "$T/zero-tool-calls"
    PATH="$bin:$PATH" ZERO_TOOL_CALLS="$T/zero-tool-calls" SHIM_CODEX="$SHIMS/codex" SHIM_MODE=ok \
      "$SCRIPTS/rev-seat.sh" codex-sol "$S" "$label" "$S/p.md" >/dev/null 2>&1
    assert_eq "label $label: a zero-tool INCOMPLETE PROOF answer still gets its retry" "$?" 0
    assert_eq "label $label: the initial incomplete review has two bounded Codex turns" \
      "$(wc -l < "$T/zero-tool-calls" | tr -d ' ')" 2
    assert_grep "label $label: the tool-using retry is the seat's result" \
      "$S/r$label-codex-sol.json" '"severity": ?"P1"'
    assert_grep "label $label: the log names the zero-tool answer" "$S/r$label-codex-sol.log" \
      'answered without a single tool call \(attempt 1\)'
  done
  seat_env_reset "$_path"
}
seat_incomplete_relaunch_case() {
  local variant=$1 expected_calls=2 legacy=0 refusals=1 refusal relaunch_rc
  local _path="$PATH"; seat_env
  local S="$T/seat-incomplete-$variant" bin="$T/seat-incomplete-$variant-bin"
  local calls="$T/incomplete-$variant-calls" artifact
  seat_roster "$S"; seat_codex_prompt "$S/p.md"; mkdir -p "$bin"
  cat > "$bin/codex" <<'SH'
#!/bin/bash
out=""; prev=""; schema=""
for a in "$@"; do
  [ "$prev" != "-o" ] || out=$a
  [ "$prev" != "--output-schema" ] || schema=${a##*/}
  prev=$a
done
if [ "${INCOMPLETE_MODE:-}" = zero-tool ] && [ ! -s "$SHIM_CALLS_FILE" ] \
    && [ "$schema" = review-turn.schema.json ]; then
  printf '%s\n' call >> "$SHIM_CALLS_FILE"
  cat > /dev/null
  printf '%s\n' '{"type":"thread.started","thread_id":"fixture-thread"}' '{"type":"turn.started"}' '{"type":"turn.completed"}'
  printf '%s\n' '{"status":"ready","next_step":""}' > "$out"
  exit 0
fi
"$SHIM_CODEX" "$@" || exit
if [ "$schema" = findings.schema.json ]; then
  printf '%s\n' '{"summary":"INCOMPLETE PROOF: the tool budget ran out with source unread","findings":[]}' > "$out"
fi
SH
  chmod +x "$bin/codex"
  : > "$calls"
  [ "$variant" != zero-tool ] || expected_calls=4
  PATH="$bin:$PATH" SHIM_CODEX="$SHIMS/codex" INCOMPLETE_MODE="$variant" SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" >/dev/null 2>&1
  assert_eq "$variant: a tool-using incomplete launch exits 0" "$?" 0
  assert_eq "$variant: bounded review and findings turns are recorded for each launch" \
    "$(wc -l < "$calls" | tr -d ' ')" "$expected_calls"
  case "$variant" in
    legacy-*)
      legacy=1; refusals=2
      # Legacy sessions retain the genuine completion but predate the retirement marker.
      rm "$S/r1-codex-sol.incomplete-proof"
      assert_exit "$variant: the fixture has no retirement marker" 1 \
        test -e "$S/r1-codex-sol.incomplete-proof"
      assert_grep "$variant: the legacy completion still has its original exit" \
        "$S/r1-codex-sol.exit" '^0$'
      cp "$S/r1-codex-sol.exit" "$S/before-precheck.exit"
      mkdir "$S/before-reservation"
      cp "$S"/attempts/*.json "$S/before-reservation/";;
  esac
  if [ "$variant" = zero-tool ]; then
    python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert len(records) == 1 and records[0]['calls'] == 2 and records[0]['launches'] == [0], records
PY
    assert_eq "zero-tool: two reservations with one successful completion still retire an incomplete assignment" "$?" 0
  fi
  for artifact in json read-audit.json stream.ndjson; do
    cp "$S/r1-codex-sol.$artifact" "$S/before-relaunch.$artifact"
  done
  cp "$S/p.md" "$S/launched-prompt.md"
  case "$variant" in
    hardlink|legacy-hardlink) ln "$S/r1-codex-sol.json" "$S/retained-result.json";;
    symlink|legacy-symlink)
      mv "$S/r1-codex-sol.json" "$S/retained-result.json"
      ln -s retained-result.json "$S/r1-codex-sol.json";;
    changed-prompt) printf '\nAlso check consumer ordering.\n' >> "$S/p.md";;
  esac
  for ((refusal=1; refusal<=refusals; refusal++)); do
    SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
      "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" >/dev/null 2> "$S/relaunch.err"
    relaunch_rc=$?
    if [ "$legacy" = 1 ]; then
      if [ "$relaunch_rc" -ne 0 ]; then ok "$variant: relaunch $refusal fails closed"
      else fail "$variant: relaunch $refusal fails closed" "unsafe legacy result launched again"
      fi
      for artifact in "$S"/before-reservation/*.json; do
        assert_exit "$variant: refusal $refusal spends no reservation" 0 \
          cmp -s "$artifact" "$S/attempts/${artifact##*/}"
      done
      assert_exit "$variant: refusal $refusal invents no completion marker" 1 \
        test -e "$S/r1-codex-sol.incomplete-proof"
      assert_exit "$variant: refusal $refusal retains the original completion evidence" 0 \
        cmp -s "$S/before-precheck.exit" "$S/r1-codex-sol.exit"
      if [ "$variant" = legacy-symlink ]; then
        assert_exit "$variant: refusal $refusal retains the unresolved symbolic link" 0 \
          test -L "$S/r1-codex-sol.json"
      else
        assert_exit "$variant: refusal $refusal retains the unresolved hard link" 0 \
          test "$S/r1-codex-sol.json" -ef "$S/retained-result.json"
      fi
    else
      assert_eq "$variant: rev-seat.sh refuses the same assignment" "$relaunch_rc" 2
      assert_grep "$variant: refusal identifies the incomplete result" "$S/relaunch.err" 'INCOMPLETE PROOF'
      assert_grep "$variant: refusal publishes its exit" "$S/r1-codex-sol.exit" '^2$'
    fi
    assert_eq "$variant: refusal $refusal spends no additional provider call" \
      "$(wc -l < "$calls" | tr -d ' ')" "$expected_calls"
    for artifact in json read-audit.json stream.ndjson; do
      assert_exit "$variant: refusal $refusal preserves the prior $artifact" 0 \
        cmp -s "$S/before-relaunch.$artifact" "$S/r1-codex-sol.$artifact"
    done
  done
  python3 - "$SCRIPTS/lib/rev-attempt.py" "$S" "$S/p.md" "$legacy" <<'PY'
import importlib.util
from pathlib import Path
import shutil
import sys

spec = importlib.util.spec_from_file_location('rev_attempt', sys.argv[1])
attempt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(attempt)
if sys.argv[4] == '1':
    session = Path(sys.argv[2])
    try:
        terminal = attempt.terminal_failure(session, '1', 'codex-sol', Path(sys.argv[3]))
    except (OSError, ValueError):
        terminal = False
    assert not terminal, 'unsafe legacy bytes cannot establish replacement eligibility'
    restored = session / 'restored-result.json'
    shutil.copyfile(session / 'before-relaunch.json', restored)
    restored.replace(session / 'r1-codex-sol.json')
    assert attempt.terminal_failure(session, '1', 'codex-sol', Path(sys.argv[3])), \
        'repairing only the result must restore genuine legacy completion eligibility'
else:
    assert attempt.terminal_failure(Path(sys.argv[2]), '1', 'codex-sol', Path(sys.argv[3]))
PY
  assert_eq "$variant: refusal preserves honest replacement eligibility" "$?" 0
  if [ "$legacy" = 1 ]; then
    SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
      "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" >/dev/null 2> "$S/repaired-relaunch.err"
    assert_eq "$variant: the repaired legacy result retires without relaunching" "$?" 2
    assert_exit "$variant: genuine completion now has a retirement record" 0 \
      test -s "$S/r1-codex-sol.incomplete-proof"
    assert_eq "$variant: repairing the result spends no provider call" \
      "$(wc -l < "$calls" | tr -d ' ')" "$expected_calls"
    for artifact in "$S"/before-reservation/*.json; do
      assert_exit "$variant: recovering retirement spends no reservation" 0 \
        cmp -s "$artifact" "$S/attempts/${artifact##*/}"
    done
    for artifact in json read-audit.json stream.ndjson; do
      assert_exit "$variant: recovering retirement retains the original $artifact" 0 \
        cmp -s "$S/before-relaunch.$artifact" "$S/r1-codex-sol.$artifact"
    done
  fi
  SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
    "$SCRIPTS/rev-seat.sh" codex-terra "$S" 1 "$S/p.md" >/dev/null 2>&1
  assert_eq "$variant: a sibling under the same label still launches" "$?" 0
  SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 2 "$S/p.md" >/dev/null 2>&1
  assert_eq "$variant: the same seat under the next label still launches" "$?" 0
  assert_eq "$variant: the sibling and later label each use their bounded review turns" \
    "$(wc -l < "$calls" | tr -d ' ')" "$((expected_calls + 4))"
  seat_env_reset "$_path"
}
test_seat_incomplete_proof_refuses_a_relaunch() {
  seat_incomplete_relaunch_case regular
}
test_seat_hardlinked_incomplete_proof_refuses_a_relaunch() {
  seat_incomplete_relaunch_case hardlink
  seat_incomplete_relaunch_case legacy-hardlink
}
test_seat_symlinked_incomplete_proof_refuses_a_relaunch() {
  seat_incomplete_relaunch_case symlink
  seat_incomplete_relaunch_case legacy-symlink
}
test_seat_incomplete_proof_refuses_a_changed_prompt_relaunch() {
  seat_incomplete_relaunch_case changed-prompt
}
test_seat_zero_tool_retry_completed_incomplete_proof_is_terminal() {
  seat_incomplete_relaunch_case zero-tool
}
test_seat_unrecorded_failed_incomplete_proof_keeps_its_exact_retry() {
  local _path="$PATH"; seat_env
  local S="$T/seat-unrecorded-failure" bin="$T/unrecorded-failure-bin" real_python
  local calls="$T/unrecorded-failure-calls"
  seat_roster "$S"; seat_codex_prompt "$S/p.md"; mkdir -p "$bin"
  : > "$calls"
  SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" >/dev/null 2>&1
  assert_eq "the earlier complete launch exits 0" "$?" 0
  real_python=$(command -v python3)
  cat > "$bin/python3" <<'SH'
#!/bin/bash
if [ "$1" = "$ATTEMPT_HELPER" ] && [ "$2" = record ]; then exit 1; fi
exec "$REAL_PYTHON" "$@"
SH
  cat > "$bin/codex" <<'SH'
#!/bin/bash
out=""; prev=""; schema=""
for a in "$@"; do
  [ "$prev" != "-o" ] || out=$a
  [ "$prev" != "--output-schema" ] || schema=${a##*/}
  prev=$a
done
"$SHIM_CODEX" "$@" || exit
if [ "$schema" = findings.schema.json ]; then
  printf '%s\n' '{"summary":"INCOMPLETE PROOF: the failed launch left source unread","findings":[]}' > "$out"
  exit 1
fi
exit 0
SH
  chmod +x "$bin/python3" "$bin/codex"
  PATH="$bin:$PATH" REAL_PYTHON="$real_python" ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" \
    SHIM_CODEX="$SHIMS/codex" SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" >/dev/null 2>&1
  assert_eq "the next incomplete launch fails with exit 1" "$?" 1
  assert_grep "the failed launch publishes its exit before recording" "$S/r1-codex-sol.exit" '^1$'
  assert_grep "the fixture reaches the failed completion-record write" "$S/r1-codex-sol.log" \
    '^cannot record this launch.s exit$'
  python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert len(records) == 1 and records[0]['calls'] == 2 and records[0]['launches'] == [0], records
PY
  assert_eq "the failed record leaves an older success after the new reservation" "$?" 0
  cp "$S/r1-codex-sol.json" "$S/failed-result.json"
  SHIM_MODE=ok SHIM_CALLS_FILE="$calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md" >/dev/null 2>&1
  assert_eq "the current failed incomplete launch keeps its real wrapper retry" "$?" 0
  assert_eq "the permitted retry uses its bounded review and findings turns" \
    "$(wc -l < "$calls" | tr -d ' ')" 6
  assert_grep "the retry's complete result replaces the failed incomplete result" \
    "$S/r1-codex-sol.json" '"severity": ?"P1"'
  assert_grep "the failed result remains available in the retained diagnostic" \
    "$S/failed-result.json" 'INCOMPLETE PROOF'

  python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert (len(records) == 1 and records[0]['calls'] == 3
        and records[0]['launches'] == [0, 1, 0]
        and records[0]['completed_calls'] == 3
        and records[0]['active_launch'] is None), records
PY
  assert_eq "retry records the interrupted launch before its successor" "$?" 0

  local A="$T/seat-active-launch" active_calls="$T/active-launch-calls"
  seat_roster "$A"; seat_codex_prompt "$A/p.md"
  : > "$active_calls"
  python3 - "$SCRIPTS/lib/rev-attempt.py" "$A" "$A/p.md" <<'PY'
import importlib.util
import json
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location('rev_attempt', sys.argv[1])
attempt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(attempt)
session, prompt = Path(sys.argv[2]), Path(sys.argv[3])
path, identity = attempt.record_path(session, '1', 'codex-sol', prompt)
path.parent.mkdir(mode=0o700, exist_ok=True)
record = dict(identity, calls=1, launches=[], lifecycle_version=2,
              completed_calls=0, active_launch='a' * 32, last_launch=None)
path.write_text(json.dumps(record) + '\n')
path.chmod(0o600)
PY
  echo 0 > "$A/r1-codex-sol.exit"
  printf '{"summary":"prior completion"}\n' > "$A/r1-codex-sol.json"
  cp "$A/r1-codex-sol.json" "$T/active-launch-prior.json"
  local reserve_bin="$T/active-reserve-bin" real_python active_pid active_rc i=0
  local reserve_ready="$T/active-reserve.ready" reserve_release="$T/active-reserve.release"
  local active_raw="$A/r1-codex-sol.stream.ndjson"
  printf 'active provider stream\n' > "$active_raw"
  cp "$active_raw" "$T/active-launch-prior-stream.ndjson"
  real_python=$(command -v python3); mkdir -p "$reserve_bin"
  cat > "$reserve_bin/python3" <<'SH'
#!/bin/bash
if [ "$1" = "$ATTEMPT_HELPER" ] && [ "$2" = reserve ]; then
  : > "$RESERVE_READY"
  while [ ! -e "$RESERVE_RELEASE" ]; do sleep 0.02; done
  exit 1
fi
exec "$REAL_PYTHON" "$@"
SH
  chmod +x "$reserve_bin/python3"
  env PATH="$reserve_bin:$PATH" REAL_PYTHON="$real_python" \
    ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" \
    RESERVE_READY="$reserve_ready" RESERVE_RELEASE="$reserve_release" \
    SHIM_MODE=ok SHIM_CALLS_FILE="$active_calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$A" 1 "$A/p.md" > "$T/active-reserve.out" 2>&1 &
  active_pid=$!
  while [ ! -e "$reserve_ready" ] && kill -0 "$active_pid" 2>/dev/null && [ "$i" -lt 100 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$reserve_ready" ]; then
    fail "a competing wrapper reaches its reservation" "wrapper exited before reserve"
  else
    assert_exit "a competing wrapper leaves the active transcript in place" 0 \
      cmp -s "$T/active-launch-prior-stream.ndjson" "$active_raw"
  fi
  : > "$reserve_release"
  wait "$active_pid"; active_rc=$?
  assert_eq "a competing wrapper cannot take an active reservation" "$active_rc" 1
  assert_eq "active reservation refusals launch no provider" \
    "$(wc -l < "$active_calls" | tr -d ' ')" 0
  assert_exit "a competing wrapper preserves the active transcript" 0 \
    cmp -s "$T/active-launch-prior-stream.ndjson" "$active_raw"
  assert_grep "a competing wrapper preserves the prior exit" \
    "$A/r1-codex-sol.exit" '^0$'
  assert_exit "a competing wrapper preserves the prior result" 0 \
    cmp -s "$T/active-launch-prior.json" "$A/r1-codex-sol.json"
  python3 - "$A" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert (len(records) == 1 and records[0]['calls'] == 1
        and records[0]['launches'] == []
        and records[0]['completed_calls'] == 0
        and records[0]['active_launch'] == 'a' * 32), records
PY
  assert_eq "active reservation state remains unchanged" "$?" 0
  seat_env_reset "$_path"
}
test_seat_process_group_cancellation_preserves_partial_stream() {
  local _path="$PATH"; seat_env
  local S="$T/seat-cancel"; seat_roster "$S"
  seat_codex_prompt "$S/r1-codex-sol.prompt.md"
  "$SCRIPTS/rev-state.sh" "$S" round=1 min_rounds=1 phase=collect \
    'seats=["codex-sol"]' open.P0=0 open.P1=0 open.P2=0 fixed=0 >/dev/null
  local child_file="$T/seat-cancel-child.pid" leader pgid child i=0
  set -m
  SHIM_MODE=hang_with_child SHIM_CHILD_PID_FILE="$child_file" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/r1-codex-sol.prompt.md" \
    > "$T/seat-cancel.out" 2>&1 &
  leader=$!
  while [ ! -s "$child_file" ] && kill -0 "$leader" 2>/dev/null && [ "$i" -lt 100 ]; do
    sleep 0.1; i=$((i + 1))
  done
  if [ ! -s "$child_file" ]; then
    fail "cancellation shim records its sleeping descendant" "leader exited before publishing a child PID"
    kill -9 "$leader" 2>/dev/null || true
    wait "$leader" 2>/dev/null || true
    set +m
    seat_env_reset "$_path"
    return
  fi
  child=$(cat "$child_file")
  pgid=$(ps -o pgid= -p "$leader" | tr -d ' ')
  assert_eq "rev-seat background job owns its process group" "$pgid" "$leader"
  kill -TERM "-$pgid" 2>/dev/null || true
  wait "$leader" 2>/dev/null || true
  set +m
  i=0
  while kill -0 "$child" 2>/dev/null && [ "$i" -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
  if kill -0 "$leader" 2>/dev/null; then fail "cancellation kills the rev-seat leader" "PID $leader remains"; else ok "cancellation kills the rev-seat leader"; fi
  if kill -0 "$child" 2>/dev/null; then
    fail "cancellation reaches the provider descendant" "PID $child remains"
    kill -9 "$child" 2>/dev/null || true
  else
    ok "cancellation reaches the provider descendant"
  fi
  assert_grep "cancellation retains the partial provider stream" \
    "$S/r1-codex-sol.stream.ndjson" '"type":"item.started"'
  assert_grep "cancellation records a terminal exit" "$S/r1-codex-sol.exit" '^143$'
  python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert (len(records) == 1 and records[0].get('active_launch') is None
        and records[0].get('completed_calls') == records[0].get('calls')
        and records[0].get('launches') == [143]
        and records[0].get('terminal_intent') is None), records
PY
  assert_eq "cancellation closes its reserved attempt as exit 143" "$?" 0
  local status_line; status_line=$("$SCRIPTS/rev-status.sh" "$S")
  assert_grep "cancelled seat is no longer reported as running" \
    <(printf '%s\n' "$status_line") 'sol: failed exit=143'
  seat_env_reset "$_path"
}
test_seat_signals_close_attempt_lifecycle() {
  local _path="$PATH"; seat_env
  local real_python python_bin pid pgid rc i S="$T/seat-complete-signal"
  seat_roster "$S"; seat_codex_prompt "$S/p.md"
  real_python=$(PATH="$_path" command -v python3)
  python_bin="$T/complete-signal-python"; seat_write_signal_gate "$python_bin"
  env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" \
    SIGNAL_ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SIGNAL_GATE_OPERATION=complete \
    SIGNAL_GATE_READY="$T/complete.ready" SIGNAL_GATE_RELEASE="$T/complete.release" \
    SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$S" complete "$S/p.md" \
    > "$T/complete-signal.out" 2>&1 &
  pid=$!; i=0
  while [ ! -e "$T/complete.ready" ] && kill -0 "$pid" 2>/dev/null && [ "$i" -lt 250 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$T/complete.ready" ]; then
    fail "completion test reaches the persisted success intent" "wrapper exited before completion was gated"
    : > "$T/complete.release"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  else
    kill -TERM "$pid" 2>/dev/null || true
    : > "$T/complete.release"
    wait "$pid"; rc=$?
    assert_eq "a signal after success intent preserves the successful exit" "$rc" 0
    assert_grep "completion keeps its successful exit" "$S/rcomplete-codex-sol.exit" '^0$'
    python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert (len(records) == 1 and records[0].get('active_launch') is None
        and records[0].get('completed_calls') == records[0].get('calls')
        and records[0].get('launches') == [0]
        and records[0].get('terminal_intent') is None), records
PY
    assert_eq "success intent is recorded once after a catchable signal" "$?" 0
  fi

  S="$T/seat-reserve-signal"; seat_roster "$S"; seat_codex_prompt "$S/p.md"
  python_bin="$T/reserve-signal-python"; seat_write_signal_gate "$python_bin"
  : > "$T/reserve-signal-calls"
  env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" \
    SIGNAL_ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SIGNAL_GATE_OPERATION=reserve \
    SIGNAL_GATE_READY="$T/reserve-signal.ready" SIGNAL_GATE_RELEASE="$T/reserve-signal.release" \
    SHIM_MODE=ok SHIM_CALLS_FILE="$T/reserve-signal-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" reserve "$S/p.md" \
    > "$T/reserve-signal.out" 2>&1 &
  pid=$!; i=0
  while [ ! -e "$T/reserve-signal.ready" ] && kill -0 "$pid" 2>/dev/null && [ "$i" -lt 250 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$T/reserve-signal.ready" ]; then
    fail "reserve test reaches the persisted launch token" "wrapper exited before reservation was gated"
    : > "$T/reserve-signal.release"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  else
    kill -TERM "$pid" 2>/dev/null || true
    : > "$T/reserve-signal.release"
    wait "$pid"; rc=$?
    assert_eq "a signal after reservation records cancellation" "$rc" 143
    assert_grep "a signalled reservation publishes its exit" "$S/rreserve-codex-sol.exit" '^143$'
    assert_eq "a signalled reservation never launches the provider" \
      "$(wc -l < "$T/reserve-signal-calls" | tr -d ' ')" 0
    python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert (len(records) == 1 and records[0].get('active_launch') is None
        and records[0].get('completed_calls') == records[0].get('calls')
        and records[0].get('launches') == [143]
        and records[0].get('terminal_intent') is None), records
PY
    assert_eq "reservation token closes after a catchable signal" "$?" 0
  fi

  S="$T/seat-reserve-group-signal"; seat_roster "$S"
  seat_codex_prompt "$S/rreserve-group-codex-sol.prompt.md"
  python_bin="$T/reserve-group-signal-python"; seat_write_signal_gate "$python_bin"
  : > "$T/reserve-group-signal-calls"
  set -m
  env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" \
    SIGNAL_ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SIGNAL_GATE_OPERATION=reserve \
    SIGNAL_GATE_READY="$T/reserve-group-signal.ready" SIGNAL_GATE_RELEASE="$T/reserve-group-signal.release" \
    SHIM_MODE=ok SHIM_CALLS_FILE="$T/reserve-group-signal-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" reserve-group "$S/rreserve-group-codex-sol.prompt.md" \
    > "$T/reserve-group-signal.out" 2>&1 &
  pid=$!; i=0
  while [ ! -e "$T/reserve-group-signal.ready" ] && kill -0 "$pid" 2>/dev/null && [ "$i" -lt 250 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$T/reserve-group-signal.ready" ]; then
    fail "group cancellation test reaches the persisted launch token" "wrapper exited before reservation was gated"
    : > "$T/reserve-group-signal.release"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  else
    pgid=$(ps -o pgid= -p "$pid" | tr -d ' ')
    assert_eq "reservation test owns an isolated process group" "$pgid" "$pid"
    kill -TERM "-$pgid" 2>/dev/null || true
    wait "$pid"; rc=$?
    assert_eq "group cancellation preserves the wrapper signal exit" "$rc" 143
    assert_grep "group cancellation publishes its reserved exit" "$S/rreserve-group-codex-sol.exit" '^143$'
    assert_eq "group cancellation never launches the provider" \
      "$(wc -l < "$T/reserve-group-signal-calls" | tr -d ' ')" 0
    python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

records = [json.loads(path.read_text()) for path in (Path(sys.argv[1]) / 'attempts').glob('*.json')]
assert (len(records) == 1 and records[0].get('active_launch') is None
        and records[0].get('completed_calls') == records[0].get('calls')
        and records[0].get('launches') == [143]
        and records[0].get('terminal_intent') is None), records
PY
    assert_eq "group cancellation closes its persisted reservation" "$?" 0
    python3 - "$S" "$SCRIPTS/rev-evidence.py" <<'PY'
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location('review_council_evidence_test', sys.argv[2])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.pr_progress_idle(Path(sys.argv[1]))
PY
    assert_eq "PR progression accepts a completed signal-exit launch" "$?" 0
  fi

  S="$T/seat-reserve-precommit-group-signal"; seat_roster "$S"; seat_codex_prompt "$S/p.md"
  python_bin="$T/reserve-precommit-python"; seat_write_signal_gate "$python_bin"
  local site_dir="$T/reserve-precommit-site"
  mkdir -p "$site_dir"
  cat > "$site_dir/sitecustomize.py" <<'PY'
import json
import os
import time
from pathlib import Path

original_dump = json.dump
original_replace = os.replace

def gated_dump(value, stream, *args, **kwargs):
    ready = os.environ.get('SIGNAL_GATE_READY')
    release = os.environ.get('SIGNAL_GATE_RELEASE')
    if (isinstance(value, dict) and value.get('calls') == 1
            and isinstance(value.get('active_launch'), str)
            and os.environ.get('SIGNAL_GATE_POINT') != 'after-publication'
            and ready and release and not os.path.exists(ready)):
        with open(ready, 'w', encoding='utf-8'):
            pass
        while not os.path.exists(release):
            time.sleep(0.02)
    return original_dump(value, stream, *args, **kwargs)

def gated_replace(source, destination, *args, **kwargs):
    result = original_replace(source, destination, *args, **kwargs)
    ready = os.environ.get('SIGNAL_GATE_READY')
    release = os.environ.get('SIGNAL_GATE_RELEASE')
    if (os.environ.get('SIGNAL_GATE_POINT') == 'after-publication'
            and Path(source).name.startswith('.attempt-')
            and Path(destination).suffix == '.json'
            and ready and release and not os.path.exists(ready)):
        with open(ready, 'w', encoding='utf-8'):
            pass
        while not os.path.exists(release):
            time.sleep(0.02)
    return result

json.dump = gated_dump
os.replace = gated_replace
PY
  : > "$T/reserve-precommit-calls"
  env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" PYTHONPATH="$site_dir" \
    SIGNAL_ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SIGNAL_GATE_OPERATION=reserve \
    SIGNAL_GATE_READY="$T/reserve-precommit.ready" SIGNAL_GATE_RELEASE="$T/reserve-precommit.release" \
    SHIM_MODE=ok SHIM_CALLS_FILE="$T/reserve-precommit-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" reserve-precommit "$S/p.md" \
    > "$T/reserve-precommit.out" 2>&1 &
  pid=$!; i=0
  while [ ! -e "$T/reserve-precommit.ready" ] && kill -0 "$pid" 2>/dev/null && [ "$i" -lt 500 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$T/reserve-precommit.ready" ]; then
    fail "first reservation can be interrupted before publication" "reservation write was not gated"
    : > "$T/reserve-precommit.release"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  else
    pgid=$(ps -o pgid= -p "$pid" | tr -d ' ')
    assert_eq "prepublication cancellation test owns an isolated process group" "$pgid" "$pid"
    kill -TERM "-$pgid" 2>/dev/null || true
    : > "$T/reserve-precommit.release"
    wait "$pid" 2>/dev/null; rc=$?
    assert_eq "group cancellation interrupts the first reservation" "$rc" 143
    local records; records=$(python3 - "$S/attempts" <<'PY'
from pathlib import Path
import sys
print(len(list(Path(sys.argv[1]).glob('*.json'))))
PY
    )
    assert_eq "a cancelled first reservation publishes no partial attempt record" "$records" 0
    env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" SHIM_MODE=ok \
      SHIM_CALLS_FILE="$T/reserve-precommit-calls" \
      "$SCRIPTS/rev-seat.sh" codex-sol "$S" reserve-precommit "$S/p.md" \
      > "$T/reserve-precommit-retry.out" 2>&1
    rc=$?
    assert_eq "same-label reservation succeeds after prepublication cancellation" "$rc" 0
  fi

  S="$T/seat-reserve-publication-signal"; seat_roster "$S"; seat_codex_prompt "$S/p.md"
  : > "$T/reserve-publication-calls"
  env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" PYTHONPATH="$site_dir" \
    SIGNAL_ATTEMPT_HELPER="$SCRIPTS/lib/rev-attempt.py" SIGNAL_GATE_OPERATION=reserve \
    SIGNAL_GATE_POINT=after-publication SIGNAL_GATE_READY="$T/reserve-publication.ready" \
    SIGNAL_GATE_RELEASE="$T/reserve-publication.release" SHIM_MODE=ok \
    SHIM_CALLS_FILE="$T/reserve-publication-calls" \
    "$SCRIPTS/rev-seat.sh" codex-sol "$S" reserve-publication "$S/p.md" \
    > "$T/reserve-publication.out" 2>&1 &
  pid=$!; i=0
  while [ ! -e "$T/reserve-publication.ready" ] && kill -0 "$pid" 2>/dev/null && [ "$i" -lt 500 ]; do
    sleep 0.02; i=$((i + 1))
  done
  if [ ! -e "$T/reserve-publication.ready" ]; then
    fail "first reservation publishes atomically before returning" "rename window was not gated"
    : > "$T/reserve-publication.release"
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  else
    pgid=$(ps -o pgid= -p "$pid" | tr -d ' ')
    assert_eq "publication cancellation test owns an isolated process group" "$pgid" "$pid"
    kill -TERM "-$pgid" 2>/dev/null || true
    : > "$T/reserve-publication.release"
    wait "$pid" 2>/dev/null; rc=$?
    assert_eq "cancellation after atomic publication closes its reservation" "$rc" 143
    python3 - "$S" <<'PY'
import json
from pathlib import Path
import sys

paths = list((Path(sys.argv[1]) / 'attempts').glob('*.json'))
records = [json.loads(path.read_text()) for path in paths]
assert (len(records) == 1 and paths[0].stat().st_nlink == 1
        and records[0].get('active_launch') is None
        and records[0].get('completed_calls') == records[0].get('calls')
        and records[0].get('launches') == [143]
        and records[0].get('terminal_intent') is None), records
PY
    assert_eq "post-publication cancellation leaves a complete single-link record" "$?" 0
    env PATH="$python_bin:$PATH" REAL_PYTHON="$real_python" SHIM_MODE=ok \
      SHIM_CALLS_FILE="$T/reserve-publication-calls" \
      "$SCRIPTS/rev-seat.sh" codex-sol "$S" reserve-publication "$S/p.md" \
      > "$T/reserve-publication-retry.out" 2>&1
    rc=$?
    assert_eq "same-label reservation succeeds after publication cancellation" "$rc" 0
  fi

  local A="$T/pr-progress-active-agent"; mkdir -p "$A"
  printf 'agent\nagent-task-123\n' > "$A/r1-opus.started"
  python3 - "$A" "$SCRIPTS/rev-evidence.py" <<'PY'
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location('review_council_progress_test', sys.argv[2])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
session = Path(sys.argv[1])
try:
    module.pr_progress_idle(session)
except ValueError as error:
    assert 'unresolved provider launch' in str(error), error
else:
    raise AssertionError('active Agent launch was treated as idle')
(session / 'r1-opus.exit').write_text('143\n', encoding='utf-8')
(session / 'r1-opus.stream.ndjson').write_text('{"type":"agent transcript"}\n', encoding='utf-8')
module.pr_progress_idle(session)
PY
  assert_eq "PR progression waits for an Agent launch and accepts its terminal transcript" "$?" 0
  set +m
  seat_env_reset "$_path"
}

test_seat_scope_env_selects_root_outside_repository() {
  local _path="$PATH"; seat_env
  local R="$T/scope-root'quoted" S="$T/seat-scope-root" CALLER="$T/caller"
  mkrepo "$R"
  seat_roster "$S"
  seat_codex_prompt "$S/p.md"
  python3 - "$S/scope.env" "$R" <<'PY'
import shlex
import sys

with open(sys.argv[1], 'w', encoding='utf-8') as stream:
    stream.write('REV_ROOT=' + shlex.quote(sys.argv[2]) + '\n')
PY
  mkdir -p "$CALLER"
  : > "$T/args"
  : > "$T/args.env"
  (
    cd "$CALLER"
    env -u REV_REPO SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$S" 1 "$S/p.md"
  ) > "$T/scope-root.out"
  assert_eq "scope-root seat exits successfully outside the repository" "$?" 0
  assert_eq "the review and findings turns run from the frozen scope root" \
    "$(grep -Fx -c "cwd=$R" "$T/args.env" | tr -d ' ')" 2
  assert_eq "Codex does not run from the caller's unrelated directory" \
    "$(grep -Fx -c "cwd=$CALLER" "$T/args.env" | tr -d ' ')" 0
  env REV_REPO="$CALLER" SHIM_MODE=ok "$SCRIPTS/rev-seat.sh" codex-sol "$S" 2 "$S/p.md" > "$T/scope-override.out"
  assert_eq "scope root overrides a stale REV_REPO" "$?" 0
  assert_eq "the stale override still uses the frozen scope root" \
    "$(grep -Fx -c "cwd=$R" "$T/args.env" | tr -d ' ')" 4
  assert_eq "the stale override cannot redirect the provider" \
    "$(grep -Fx -c "cwd=$CALLER" "$T/args.env" | tr -d ' ')" 0
  seat_env_reset "$_path"
}
