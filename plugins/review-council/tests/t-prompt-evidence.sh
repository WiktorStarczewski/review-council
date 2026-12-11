#!/bin/bash

test_prompt_artifact_set_validator() {
  ( local R="$T/prompt-set-root" S="$T/prompt-set-session"
    mkdir -p "$R" "$S"
    local prompt="$S/r1p-sonnet.prompt.md"
    cat > "$prompt" <<EOF
Canonical assigned patch: $S/r1p-sonnet.patch SHA-256 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa bytes 8
Assigned patch chunk 1/1: $S/r1p-patch-p01-001.txt bytes 0-8 SHA-256 bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
Source context packet: $S/r1p-sonnet-source-context-1.json
Required source segment 1/1: use Read to read $S/r1p-sonnet-source-segment-001-001.txt in full raw bytes 8 visible bytes 8 content SHA-256 cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
Evidence navigation index: $S/r1p-evidence.md
EOF
    python3 - "$SCRIPTS/lib/review-read-audit.py" "$R" "$S" "$prompt" <<'PY'
import importlib.util
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location('review_read_audit', sys.argv[1])
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
root, session, prompt = map(Path, sys.argv[2:])
required = [
    'r1p-patch-p01-001.txt',
    'r1p-sonnet-source-context-1.json',
    'r1p-sonnet-source-segment-001-001.txt',
    'r1p-sonnet.patch',
]
manifest = {
    'schema_version': 4,
    'phase': 'plan',
    'session': str(session),
    'label': '1p',
    'plan': {'common_artifacts': ['r1p-evidence.md']},
    'assignments': {'sonnet': {'required_artifacts': required}},
}

audit.validate_prompt_artifact_set(manifest, 'sonnet', prompt, root, session)
original = prompt.read_text()
mutations = [
    original.replace('Source context packet:', 'Source packet:'),
    original + 'Exact frozen assigned patch: ' + str(session / 'r1p-full.patch') + '\n',
    original + 'Read the entire assigned patch in bounded windows of at most 240 lines: '
        + str(session / 'r1p-opus.patch') + '\n',
    original + 'Source context packet: '
        + str(session / 'r1p-opus-source-context-1.json') + '\n',
    original.replace('Evidence navigation index:', 'Navigation index:'),
]
for index, text in enumerate(mutations):
    candidate = session / ('candidate-' + str(index) + '.prompt.md')
    candidate.write_text(text)
    try:
        audit.validate_prompt_artifact_set(manifest, 'sonnet', candidate, root, session)
    except ValueError:
        continue
    raise AssertionError('malformed prompt artifact set was accepted: ' + str(index))
PY
    assert_eq "prompt compiler rejects missing and surplus artifact authorization" "$?" 0
  )
}

test_prompt_evidence_contract() {
  ( local ROOT="$T/prompt-evidence-repo" S="$T/prompt-evidence-session"
    mkrepo "$ROOT"
    mkdir -p "$S"
    printf 'changed\n' > "$ROOT/a.txt"
    printf '{}\n' > "$ROOT/package-lock.json"
    printf 'Root rule marker.\n' > "$ROOT/AGENTS.md"
    local base; base=$(git -C "$ROOT" rev-parse HEAD)
    printf "REV_BASE='%s'\nREV_BRANCH='feature'\nREV_DEFAULT='main'\nREV_ROOT='%s'\nREV_SCOPE='branch'\n" \
      "$base" "$ROOT" > "$S/scope.env"
    printf 'a.txt\npackage-lock.json\n' > "$S/files.txt"
    : > "$S/untracked.txt"
    printf '%s\n' '{"seats":[{"seat":"sol","adapter":"codex"},{"seat":"terra","adapter":"codex"},{"seat":"opus","adapter":"claude"},{"seat":"sonnet","adapter":"claude"}]}' > "$S/roster.json"

    local assignments=(
      --assignment sol=correctness-boundaries
      --assignment terra=security-state-api
      --assignment opus=concurrency-resources-performance
      --assignment sonnet=tests-observability-maintenance-regression
    )
    local manifest
    manifest=$(REV_PATCH_CHUNKS=auto REV_SOURCE_CONTEXT=1 \
      python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 1 --phase risk "${assignments[@]}") || return

    local seat expected_bundle prompt fragment line
    for seat in sol terra opus sonnet; do
      case "$seat" in
        sol) expected_bundle=correctness-boundaries;;
        terra) expected_bundle=security-state-api;;
        opus) expected_bundle=concurrency-resources-performance;;
        sonnet) expected_bundle=tests-observability-maintenance-regression;;
      esac
      prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 "$seat" "$expected_bundle" verification --evidence "$manifest") || return
      fragment=$(python3 "$SCRIPTS/rev-evidence.py" render "$manifest" "$seat") || return
      while IFS= read -r line; do
        grep -Fxq -- "$line" "$prompt" || fail "$seat prompt preserves evidence renderer output" "missing $line"
      done <<< "$fragment"
      assert_grep "$seat prompt names its exact risk bundle" "$prompt" "^Assigned risk bundle: $expected_bundle$"
      assert_grep "$seat embeds manifest-bound repository instructions" "$prompt" '^Root rule marker\.$'
      assert_grep "$seat prompt has bounded evidence steps" "$prompt" '^## Bounded evidence protocol$'
      case "$seat" in
        sol)
          assert_grep "$seat prompt bounds Codex patch windows to 160 lines" "$prompt" \
            '^Read the entire assigned patch in bounded windows of at most 160 lines, ending at line [0-9]+:'
          assert_grep "$seat prompt uses a portable shell window recipe" "$prompt" \
            "^First assigned-patch action: run .*sed -n '[0-9][0-9]*,[0-9][0-9]*p' .*r1-.*\\.patch"
          assert_nogrep "$seat prompt never asks Codex for a native read tool" "$prompt" \
            'First assigned-patch action:.*Read|First assigned-patch action:.*read_file'
          ;;
        terra)
          assert_grep "$seat prompt bounds Codex patch windows to 160 lines" "$prompt" \
            '^Read the entire assigned patch in bounded windows of at most 160 lines, ending at line [0-9]+:'
          assert_grep "$seat prompt uses a portable shell window recipe" "$prompt" \
            "^First assigned-patch action: run .*sed -n '[0-9][0-9]*,[0-9][0-9]*p' .*r1-.*\\.patch"
          ;;
        opus)
          assert_grep "$seat prompt keeps Claude patch windows at 240 lines" "$prompt" \
            'read every byte of the assigned patch.*window mode.*at most 240 lines'
          assert_grep "$seat prompt uses Claude Read" "$prompt" \
            '^First assigned-patch action: use Read with offset 1 and limit 240 '
          ;;
        sonnet)
          assert_grep "$seat prompt keeps Claude patch windows at 240 lines" "$prompt" \
            'read every byte of the assigned patch.*window mode.*at most 240 lines'
          assert_grep "$seat prompt uses Claude Read" "$prompt" \
            '^First assigned-patch action: use Read with offset 1 and limit 240 '
          ;;
      esac
      case "$seat" in
        sol|terra)
          assert_grep "$seat prompt prefers simple fixed-string shell searches" "$prompt" \
            '^For shell searches, prefer simple fixed-string patterns such as .*rg -n -F.*'
          assert_grep "$seat prompt avoids mixed shell quote fragments" "$prompt" \
            'avoid mixing single- and double-quoted fragments'
          assert_grep "$seat prompt gives a stable literal for mixed quote searches" "$prompt" \
            'If a pattern needs both quote types, search a stable literal such as the attribute name with `-F`\.'
          assert_grep "$seat prompt says later searches cannot repair an unmatched quote" "$prompt" \
            'An unmatched quote invalidates the read audit, even if a later query succeeds\.'
          ;;
      esac
      assert_grep "$seat prompt forbids all pre-patch artifact reads" "$prompt" \
        '^First assigned-patch action:.*Do not read the evidence index, source context, or original source until the assigned patch is complete\.$'
      assert_nogrep "$seat prompt does not request the embedded instruction artifact" "$prompt" \
        'repository instructions: /.*-instructions\.md$'
      case "$seat" in
        sol|terra)
          assert_grep "$seat review uses CI for runtime checks" "$prompt" \
            'Use existing CI evidence for runtime checks.*without executing tests, builds, linters, or type checks'
          assert_nogrep "$seat review omits local runner instructions" "$prompt" \
            'Test runners on existing files'
          ;;
        *)
          assert_grep "$seat review treats test execution as optional evidence" "$prompt" \
            'Test runners on existing files.*are optional and read-only'
          assert_grep "$seat review skips an optional test when its runner or dependency is missing" "$prompt" \
            'optional test cannot start because its runner or dependency is missing'
          assert_grep "$seat review skips optional tests when the package-manager cache is unavailable" "$prompt" \
            'package-manager cache is unavailable or unwritable.*without installing or changing dependencies.*runtime validation as unverified'
          assert_grep "$seat review skips optional tests blocked by runtime permissions" "$prompt" \
            'runtime permissions block it, skip the test without installing or changing dependencies'
          assert_grep "$seat review does not mark an unavailable optional test incomplete" "$prompt" \
            'this alone is not incomplete proof'
          ;;
      esac
      assert_grep "$seat review keeps required evidence and call limits fail-closed" "$prompt" \
        '[Uu]nread assigned evidence or an exhausted review-call budget still requires an INCOMPLETE PROOF result'
      assert_grep "$seat prompt gives one explicit post-patch evidence order" "$prompt" \
        '^Post-patch evidence order: read every listed source-context packet and required source segment in exact order before the evidence index or original source\.$'
      assert_grep "$seat prompt makes the evidence index a numbered required read" "$prompt" \
        '^[0-9]+\. Read the complete evidence navigation index after all listed source-context packets, before opening or searching original repository source: .*/r1-evidence\.md$'
      assert_grep "$seat prompt treats opened source-context ranges as source proof" "$prompt" \
        'Prepared source-context packet lines are exact source bytes from the frozen repository tree.*already verify every plan site they cover and may support finding citations; do not reopen a covered range unless a concrete unresolved question requires context outside it\.'
      assert_grep "$seat prompt limits source-context packets to one per turn" "$prompt" \
        '^Source context packet batch limit: 1$'
      case "$seat" in
        sol|terra)
          assert_grep "$seat prompt gives an exact first source-context action" "$prompt" \
            '^First source-context action: run cat -- .*source-context-1\.json as the only source-context packet read in this turn; continue with one listed packet per turn in exact order\.$'
          ;;
        opus|sonnet)
          assert_grep "$seat prompt gives an exact first source-context action" "$prompt" \
            '^First source-context action: use Read to read .*source-context-1\.json in full as the only source-context packet read in this turn; continue with one listed packet per turn in exact order\.$'
          ;;
      esac
      local packet_line index_line omitted_line
      packet_line=$(grep -n '^Source context packet:' "$prompt" | cut -d: -f1 | head -1)
      index_line=$(grep -n '^Evidence navigation index:' "$prompt" | cut -d: -f1 | head -1)
      omitted_line=$(grep -n '^Required post-index original-source target:' "$prompt" | cut -d: -f1 | head -1)
      if [ -n "$packet_line" ] && [ -n "$index_line" ] && [ "$packet_line" -lt "$index_line" ]; then
        ok "$seat prompt lists source context before the evidence index"
      else
        fail "$seat prompt lists source context before the evidence index" \
          "packet=$packet_line index=$index_line"
      fi
      if [ -z "$omitted_line" ] || { [ -n "$index_line" ] && [ "$index_line" -lt "$omitted_line" ]; }; then
        ok "$seat prompt lists required original-source expansion after the evidence index"
      else
        fail "$seat prompt lists required original-source expansion after the evidence index" \
          "index=$index_line omitted=$omitted_line"
      fi
      assert_nogrep "$seat prompt has no pre-index direct-read target" "$prompt" \
        '^Required omitted source direct-read target:'
      assert_nogrep "$seat prompt never asks for a live git diff" "$prompt" \
        'Produce the diff yourself|run `git diff|use `git diff'
      assert_grep "$seat prompt locates symbols before reading" "$prompt" 'Locate the enclosing symbol or named section'
      assert_grep "$seat prompt reads narrow windows" "$prompt" 'Read the smallest useful line window'
      assert_grep "$seat prompt recommends portable byte-preserving source reads" "$prompt" \
        "sed -n 'START,ENDp' 'FILE'"
      assert_nogrep "$seat prompt avoids BSD-incompatible sed separators" "$prompt" \
        "sed -n 'START,ENDp' -- FILE"
      assert_grep "$seat prompt rejects shell interpolation in search patterns" "$prompt" \
        'Never put backticks or command substitutions in shell search patterns'
      assert_grep "$seat prompt prohibits numbered source pipelines" "$prompt" \
        'Do not use `nl -ba \.\.\. \| sed`'
      assert_grep "$seat prompt expands only for a concrete question" "$prompt" 'concrete question that could prove or refute a finding'
      assert_grep "$seat prompt keeps the question out of the command" "$prompt" \
        'in your reasoning, never as a comment inside the command'
      assert_grep "$seat prompt warns that head bounds lines, not bytes" "$prompt" \
        '`head` limits lines, not bytes'
      assert_grep "$seat prompt forbids interpreters and inline scripts" "$prompt" \
        'Never run an interpreter or inline script \(`node`, `python3`, `bash -c`, `eval`\)'
      assert_grep "$seat prompt reports an execution-only claim instead of running code" "$prompt" \
        'say in the finding that it is unverified at runtime'
      assert_nogrep "$seat window prompt excludes inactive chunk failure guidance" "$prompt" \
        'out-of-order chunk read fails your whole review'
      assert_grep "$seat prompt never counts another revision as source" "$prompt" \
        '`git show` of the base or any other revision is context only and never satisfies a required read or a citation'
      assert_grep "$seat prompt stops answered evidence paths" "$prompt" 'Stop that evidence path when the question is answered'
      assert_grep "$seat prompt treats packet excerpts as original source" "$prompt" \
        'source-context.*exact.*original source|exact original source.*source-context'
      assert_grep "$seat prompt limits full reads to exact prompt inputs" "$prompt" \
        'Only exact full-read artifacts and document inputs named in this prompt are exceptions'
      assert_grep "$seat prompt requires citation coverage" "$prompt" \
        'finding.*intersect.*packet.*opened.*source range'
      assert_grep "$seat prompt names an assigned source-context shard" "$prompt" \
        '^Source context packet: '
      assert_eq "$seat prompt does not duplicate repository instruction text" \
        "$(grep -c '^Root rule marker\.$' "$prompt")" 1
    done

    local LARGE_ROOT="$T/prompt-many-omissions-repo" LARGE_S="$T/prompt-many-omissions-session"
    mkrepo "$LARGE_ROOT"; mkdir -p "$LARGE_S"
    python3 - "$LARGE_ROOT/many.py" <<'PY'
from pathlib import Path
import sys

Path(sys.argv[1]).write_text(''.join(
    f'def value_{index:03d}():\n    return "{index:03d}{"x" * 64}"\n\n'
    for index in range(300)))
PY
    local large_base; large_base=$(git -C "$LARGE_ROOT" rev-parse HEAD)
    printf "REV_BASE='%s'\nREV_BRANCH='feature'\nREV_DEFAULT='main'\nREV_ROOT='%s'\nREV_SCOPE='branch'\n" \
      "$large_base" "$LARGE_ROOT" > "$LARGE_S/scope.env"
    printf 'many.py\n' > "$LARGE_S/files.txt"
    printf 'many.py\n' > "$LARGE_S/untracked.txt"
    cp "$S/roster.json" "$LARGE_S/roster.json"
    local large_manifest large_seat large_bundle omitted_count target_start target_end large_prompt large_words
    large_manifest=$(REV_PATCH_CHUNKS=1 REV_SOURCE_CONTEXT=1 \
      python3 "$SCRIPTS/rev-evidence.py" prepare "$LARGE_S" many --phase risk \
      "${assignments[@]}") || return
    read -r large_seat large_bundle omitted_count target_start target_end < <(python3 - "$large_manifest" <<'PY'
import json, pathlib, sys

manifest = json.loads(pathlib.Path(sys.argv[1]).read_text())
candidates = []
for seat, packet in manifest['source_context']['seats'].items():
    rows = [row for row in packet['omitted_source_ranges']
            if row['path'] == 'many.py' and row['blob_tree'] == manifest['snapshot_tree']
            and any(not reason.startswith('gate:') for reason in row['reasons'])]
    if len(rows) >= 100:
        candidates.append((len(packet['shards']), seat, packet, rows))
assert candidates, 'real preparation must retain at least 100 current omissions'
_, seat, packet, rows = min(candidates, key=lambda item: (item[0], item[1]))
target = min(rows, key=lambda row: (
    row['priority'], row['path'], row['blob_tree'], row['line_start'], row['line_end']))
assert len(rows) == len(packet['omitted_source_ranges'])
assert packet['source_read_required']
assert target['line_end'] > target['line_start']
print(seat, manifest['assignments'][seat]['bundle'], len(rows),
      target['line_start'], target['line_end'])
PY
)
    if [ "$omitted_count" -ge 100 ]; then
      ok "large prompt fixture retains at least one hundred omitted source identities"
    else
      fail "large prompt fixture retains at least one hundred omitted source identities" \
        "count=$omitted_count"
    fi
    large_prompt=$("$SCRIPTS/rev-prompt.sh" "$LARGE_S" many "$large_seat" "$large_bundle" \
      verification --evidence "$large_manifest") || return
    assert_eq "large prompt renders one deterministic required post-index source target" \
      "$(grep -c '^Required post-index original-source target:' "$large_prompt")" 1
    assert_grep "large prompt chooses the highest-priority omitted source identity" \
      "$large_prompt" "^Required post-index original-source target: many\\.py:$target_start-$target_end "
    local large_index_line large_target_line
    large_index_line=$(grep -n '^Evidence navigation index:' "$large_prompt" | cut -d: -f1)
    large_target_line=$(grep -n '^Required post-index original-source target:' "$large_prompt" | cut -d: -f1)
    if [ "$large_index_line" -lt "$large_target_line" ]; then
      ok "large prompt puts required source expansion after the evidence index"
    else
      fail "large prompt puts required source expansion after the evidence index" \
        "index=$large_index_line target=$large_target_line"
    fi
    assert_nogrep "large prompt does not enumerate retained omitted source identities" \
      "$large_prompt" '^Omitted source range:'
    assert_grep "large prompt reports every additional retained omission without listing it" \
      "$large_prompt" "^Additional omitted source identities retained in manifest: $((omitted_count - 1))\\. Read them only for a concrete question that could prove or refute a finding\\.$"
    large_words=$(wc -w < "$large_prompt" | tr -d ' ')
    if [ "$large_words" -le 1800 ]; then
      ok "many omitted identities keep the code prompt within its word budget"
    else
      fail "many omitted identities keep the code prompt within its word budget" \
        "words=$large_words"
    fi

    python3 - "$SCRIPTS/rev-evidence.py" <<'PY'
import runpy, sys

read_batch_limit = runpy.run_path(sys.argv[1])['read_batch_limit']
assert read_batch_limit('claude') == 2
assert read_batch_limit('codex') == 2
assert read_batch_limit('gemini') == 1
assert runpy.run_path(sys.argv[1])['SOURCE_PACKET_BATCH_LIMIT'] == 1
PY
    assert_eq "patch and source limits share one adapter capability" "$?" 0

    local first="$S/r1-sol.prompt.md" frozen="$T/r1-sol.prompt.md"
    cp "$first" "$frozen"
    "$SCRIPTS/rev-prompt.sh" "$S" 1 sol correctness-boundaries verification --evidence "$manifest" >/dev/null || return
    assert_exit "evidence prompt rerender is byte-identical" 0 cmp -s "$frozen" "$first"

    local race_manifest real_python shim_dir
    race_manifest=$(REV_PATCH_CHUNKS=1 REV_SOURCE_CONTEXT=1 \
      python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 14 --phase risk "${assignments[@]}") || return
    real_python=$(command -v python3); shim_dir="$T/prompt-python-shim"; mkdir -p "$shim_dir"
    cat > "$shim_dir/python3" <<'SH'
#!/bin/bash
if [ "${1:-}" = "$REV_SWAP_EVIDENCE" ] && [ "${2:-}" = render ]; then
  count=0
  [ ! -f "$REV_SWAP_COUNT" ] || count=$(cat "$REV_SWAP_COUNT")
  count=$((count + 1)); printf '%s\n' "$count" > "$REV_SWAP_COUNT"
  if [ "$count" = 2 ]; then printf '\n' >> "$REV_SWAP_MANIFEST"; fi
fi
if [ "${1:-}" = "$REV_SWAP_EVIDENCE" ] && [ "${2:-}" = verify ]; then
  count=0
  [ ! -f "$REV_VERIFY_COUNT" ] || count=$(cat "$REV_VERIFY_COUNT")
  printf '%s\n' "$((count + 1))" > "$REV_VERIFY_COUNT"
fi
exec "$REV_REAL_PYTHON" "$@"
SH
    chmod +x "$shim_dir/python3"; : > "$T/prompt-render-count"; printf '0\n' > "$T/prompt-verify-count"
    PATH="$shim_dir:$PATH" REV_REAL_PYTHON="$real_python" \
      REV_SWAP_EVIDENCE="$SCRIPTS/rev-evidence.py" \
      REV_SWAP_COUNT="$T/prompt-render-count" REV_VERIFY_COUNT="$T/prompt-verify-count" \
      REV_SWAP_MANIFEST="$race_manifest" \
      "$SCRIPTS/rev-prompt.sh" "$S" 14 sol correctness-boundaries verification \
        --evidence "$race_manifest" > "$T/prompt-race.out" 2> "$T/prompt-race.err"
    assert_eq "same-label manifest swap during prompt render is rejected" "$?" 1
    assert_eq "publication revalidates with a second no-replay render" \
      "$(cat "$T/prompt-render-count")" 2
    assert_eq "prompt rendering never replays prepared searches" \
      "$(cat "$T/prompt-verify-count")" 0
    assert_exit "manifest swap publishes no stale prompt" 1 test -e "$S/r14-sol.prompt.md"
    assert_eq "manifest swap leaves no evidence fragment temporaries" \
      "$(find "$S" -maxdepth 1 -name '.rev-evidence-fragment.*' | wc -l | tr -d ' ')" 0

    assert_grep "Codex source batching defaults off" "$first" \
      '^Codex source batching enabled: false$'
    assert_nogrep "default Codex prompt does not invite source batching" "$first" \
      'one Bash call may contain semicolon-separated pure'
    REV_CODEX_SOURCE_BATCH=1 "$SCRIPTS/rev-prompt.sh" "$S" 1 sol \
      correctness-boundaries verification --evidence "$manifest" \
      > "$T/retired-batch.out" 2> "$T/retired-batch.err"
    assert_eq "retired Codex source batching explicitly refuses an opt-in" "$?" 1
    assert_grep "retired source batching explains the bounded standalone alternative" "$T/retired-batch.err" \
      'REV_CODEX_SOURCE_BATCH=1.*retired.*standalone bounded'
    assert_exit "refused source batch opt-in publishes no stale prompt" 1 test -e "$S/r1-sol.prompt.md"

    local disabled_manifest disabled_prompt
    disabled_manifest=$(REV_PATCH_CHUNKS=auto REV_SOURCE_CONTEXT=0 python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 12 \
      --phase risk "${assignments[@]}") || return
    disabled_prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 12 sol correctness-boundaries \
      verification --evidence "$disabled_manifest") || return
    assert_grep "paired baseline records disabled source context" "$disabled_prompt" \
      '^Source context enabled: false$'
    assert_nogrep "paired baseline emits no source-context packet" "$disabled_prompt" \
      '^Source context packet: '
    assert_grep "paired baseline requires direct source reads" "$disabled_prompt" \
      '^Source read required: true$'
    assert_grep "paired baseline names its required assigned source boundary" "$disabled_prompt" \
      '^Required post-index original-source boundary: .+$'
    python3 - "$SCRIPTS/rev-evidence.py" "$disabled_manifest" <<'PY'
import contextlib
import io
import json
import runpy
import sys

module = runpy.run_path(sys.argv[1])
with open(sys.argv[2], encoding='utf-8') as stream:
    manifest = json.load(stream)
context = manifest['source_context']['seats']['sol']
component_id = context['components'][0]
context['components'] = [component_id]
component = next(row for row in manifest['components'] if row['id'] == component_id)
component['boundary'] = ['000-deleted.py', 'a.txt']
rendered = io.StringIO()
with contextlib.redirect_stdout(rendered):
    module['render_seat'](manifest, 'a' * 64, 'sol', None)
assert ('Required post-index original-source boundary: a.txt\n'
        in rendered.getvalue()), rendered.getvalue()
PY
    assert_eq "required source boundary skips paths absent from the frozen snapshot" "$?" 0
    python3 - "$SCRIPTS/rev-evidence.py" "$manifest" <<'PY'
import contextlib
import copy
import io
import json
import runpy
import sys

module = runpy.run_path(sys.argv[1])
with open(sys.argv[2], encoding='utf-8') as stream:
    manifest = json.load(stream)
manifest = copy.deepcopy(manifest)
manifest['assignments']['sol']['model'] = 'gpt-6.1-luna'
capacity = manifest['task_capacity']
capacity['schema_version'] = 1
capacity['seats']['sol']['repository_refutation_turns'] = 4
for row in capacity['seats'].values():
    row.pop('repository_expansion_call_limit', None)
    row.pop('repository_refutation_call_reserve', None)
    row.pop('mandatory_repository_read_limit', None)
rendered = io.StringIO()
with contextlib.redirect_stdout(rendered):
    module['render_seat'](manifest, 'a' * 64, 'sol', None)
assert 'refutation reserve 24 turns' in rendered.getvalue(), rendered.getvalue()
PY
    assert_eq "legacy schema-1 Luna estimate shows its normalized refutation reserve" "$?" 0
    assert_grep "paired baseline renders the narrow no-context expansion budget" "$disabled_prompt" \
      'use at most 20 repository tool calls.*Finish required reads by call 16.*reserve calls 17-20 for refutation'
    assert_grep "paired baseline keeps component-scoped assigned patch" "$disabled_prompt" \
      '^Read the entire assigned patch in bounded windows of at most 160 lines, ending at line [0-9]+: '
    python3 - "$SCRIPTS/lib/review_limits.py" <<'PY'
import runpy, sys
limit = runpy.run_path(sys.argv[1])['repository_expansion_call_limit_for_seat']
assert limit(True, None) == 20
assert limit(False, None) == 16
assert limit(True, {'path': 'src/asset.rs'}) == 16
assert limit(True, None, 'gpt-6.1-luna') == 120
assert limit(False, None, 'gpt-6.1-luna') == 96
assert limit(True, {'path': 'src/asset.rs'}, 'gpt-6.1-luna') == 96
assert limit(True, None, 'gpt-6.1-sol') == 20
PY
    assert_eq "Luna receives six times the aggregate repository-call budget by model" "$?" 0

    local default_manifest
    default_manifest=$(python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 13 \
      --phase risk "${assignments[@]}") || return
    python3 - "$default_manifest" "$S" <<'PY'
import json, pathlib, sys
m = json.load(open(sys.argv[1])); session = pathlib.Path(sys.argv[2])
assert m['patch_chunks_mode'] == 'auto'
assert m['patch_chunks_effective_mode'] == 'auto'
assert m['patch_chunks_enabled'] is True
assert m['source_context']['enabled'] is False
assert {row['patch_read_mode'] for row in m['assignments'].values()} == {'windows'}
assert not list(session.glob('r13-patch-p*.txt'))
assert not list(session.glob('r13-*-source-context-*.json'))
PY
    assert_eq "patch chunks default to auto while source context remains opt-in" "$?" 0

    local clean
    clean=$("$SCRIPTS/rev-prompt.sh" "$S" 17 sol clean-room design) || return
    local clean_rule protocol_rule
    clean_rule=$(grep -n 'Do NOT read the diff first' "$clean" | cut -d: -f1 | head -1)
    protocol_rule=$(grep -n '^## Bounded evidence protocol$' "$clean" | cut -d: -f1)
    if [ -n "$clean_rule" ] && [ -n "$protocol_rule" ] && [ "$clean_rule" -lt "$protocol_rule" ]; then
      ok "clean-room design comes before bounded evidence reads"
    else
      fail "clean-room design comes before bounded evidence reads" "clean=$clean_rule protocol=$protocol_rule"
    fi
    clean=$("$SCRIPTS/rev-prompt.sh" "$S" 18 terra clean-room design) || return
    assert_nogrep "Terra clean-room prompt does not order an immediate diff read" "$clean" 'FIRST run your tools: read the diff'

    printf '1. Verify the caller.\n' > "$S/fix-plan.md"
    assert_exit "plan prompt rejects a non-plan evidence manifest" 1 \
      "$SCRIPTS/rev-prompt.sh" "$S" 1 terra plan-tests plan \
      --plan "$S/fix-plan.md" --evidence "$manifest"
    "$SCRIPTS/rev-prompt.sh" "$S" 1 terra security-state-api verification \
      --evidence "$manifest" >/dev/null || return

    local legacy session_real
    session_real=$(cd "$S" && pwd -P)
    legacy=$("$SCRIPTS/rev-prompt.sh" "$S" 8 sol regression numeric) || return
    assert_grep "legacy prompt names its exact frozen patch" "$legacy" \
      "^Exact frozen assigned patch: $session_real/r8-full\\.patch$"
    local legacy_patch_lines
    legacy_patch_lines=$(awk 'END {print NR}' "$S/r8-full.patch") || return
    assert_grep "legacy prompt binds the frozen patch line count" "$legacy" \
      "^Assigned patch line count: $legacy_patch_lines$"
    assert_grep "legacy Codex prompt makes a portable patch read the first evidence action" "$legacy" \
      "^First evidence action: run portable bounded sed windows over .* from line 1 through line $legacy_patch_lines, then stop\\.$"
    printf '%s\n' '{"seats":[{"seat":"sol","adapter":"codex","model":"gpt-6.1-luna"}]}' > "$S/roster.json"
    legacy_luna=$("$SCRIPTS/rev-prompt.sh" "$S" 8 sol regression numeric) || return
    assert_grep "manifest-free Luna prompt uses the sixfold repository-call budget" "$legacy_luna" \
      'use at most 96 repository tool calls.*Finish required reads by call 72.*reserve calls 73-96 for refutation'
    local legacy_agent
    printf '%s\n' '{"seats":[{"seat":"opus","adapter":"agent"}]}' > "$S/roster.json"
    legacy_agent=$("$SCRIPTS/rev-prompt.sh" "$S" 8 opus regression numeric) || return
    assert_grep "legacy Agent prompt uses the Claude Read tool" "$legacy_agent" \
      '^First evidence action: use Read to read the exact frozen assigned patch '
    printf '%s\n' '{"seats":[{"seat":"sol","adapter":"codex"},{"seat":"terra","adapter":"codex"},{"seat":"opus","adapter":"claude"},{"seat":"sonnet","adapter":"claude"}]}' > "$S/roster.json"
    assert_nogrep "legacy prompt never asks for a live git diff" "$legacy" \
      'Produce the diff yourself|run `git diff|use `git diff'
    assert_grep "legacy frozen patch includes tracked worktree changes" "$S/r8-full.patch" \
      '^diff --git a/a\.txt b/a\.txt$'
    assert_grep "legacy frozen patch includes untracked changes" "$S/r8-full.patch" \
      '^diff --git a/package-lock\.json b/package-lock\.json$'
    assert_grep "legacy frozen patch keeps untracked contents" "$S/r8-full.patch" '^\+\{\}$'
    cp "$S/r8-full.patch" "$T/r8-full.frozen"
    printf 'changed after freeze\n' > "$ROOT/a.txt"
    local legacy_peer
    legacy_peer=$("$SCRIPTS/rev-prompt.sh" "$S" 8 terra security-state-api numeric) || return
    assert_exit "same-label legacy seats reuse one byte-stable frozen patch" 0 \
      cmp -s "$T/r8-full.frozen" "$S/r8-full.patch"
    assert_grep "peer legacy prompt names the shared frozen patch" "$legacy_peer" \
      "^Exact frozen assigned patch: $session_real/r8-full\\.patch$"
    printf 'changed\n' > "$ROOT/a.txt"
    assert_eq "legacy patch generation leaves no patch temporary" \
      "$(find "$S" -maxdepth 1 -name '.rev-patch.*' | wc -l | tr -d ' ')" 0
    assert_eq "legacy patch generation leaves no temporary index" \
      "$(find "$S" -maxdepth 1 -name '.evidence-index-*' | wc -l | tr -d ' ')" 0

    cp "$S/scope.env" "$T/scope-valid.env"
    sed "s#REV_SCOPE='branch'#REV_SCOPE='../../outside'#" "$T/scope-valid.env" > "$S/scope.env"
    "$SCRIPTS/rev-prompt.sh" "$S" 83 sol regression invalid-path \
      > "$T/prompt-patch-invalid.out" 2> "$T/prompt-patch-invalid.err"
    local patch_rc=$?
    if [ "$patch_rc" -ne 0 ]; then
      ok "failed legacy patch capture is rejected"
    else
      fail "failed legacy patch capture is rejected" "exit $patch_rc"
    fi
    assert_exit "failed legacy patch capture publishes no partial artifact" 1 \
      test -e "$S/r83-full.patch"
    assert_eq "failed legacy patch capture removes temporaries" \
      "$(find "$S" -maxdepth 1 \( -name '.rev-patch.*' -o -name '.evidence-index-*' \) | wc -l | tr -d ' ')" 0
    cp "$T/scope-valid.env" "$S/scope.env"
    assert_nogrep "absent evidence has no manifest claim" "$legacy" '^Evidence manifest SHA-256:'
    assert_grep "numeric code prompt still uses bounded reads" "$legacy" '^## Bounded evidence protocol$'

    printf 'OUTSIDE_SENTINEL\n' > "$T/prompt-outside.txt"
    ln -s "$T/prompt-outside.txt" "$ROOT/link.py"
    printf 'link.py\n' > "$S/files.txt"
    local symlink_prompt
    symlink_prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 81 sol regression symlink) || return
    assert_grep "external file symlink keeps frozen-patch rendering" "$symlink_prompt" '^Exact frozen assigned patch:'
    assert_nogrep "external file symlink does not read its target" "$symlink_prompt" 'OUTSIDE_SENTINEL'

    mkdir -p "$T/prompt-outside-dir"
    printf 'OUTSIDE_DIRECTORY_SENTINEL\n' > "$T/prompt-outside-dir/item.py"
    ln -s "$T/prompt-outside-dir" "$ROOT/linked-dir"
    printf 'linked-dir/item.py\n' > "$S/files.txt"
    symlink_prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 82 sol regression symlink-dir) || return
    assert_grep "external directory symlink keeps frozen-patch rendering" "$symlink_prompt" '^Exact frozen assigned patch:'
    assert_nogrep "external directory symlink does not read its target" "$symlink_prompt" 'OUTSIDE_DIRECTORY_SENTINEL'
    printf 'a.txt\npackage-lock.json\n' > "$S/files.txt"

    local composite sol_prefix terra_prefix opus_prefix claude_prefix
    composite=$("$SCRIPTS/rev-prompt.sh" "$S" 8 sol \
      correctness-boundaries+security-state-api composite) || return
    assert_grep "composite lens keeps correctness instructions" "$composite" \
      '^Check logic, boundary inputs, partial failure, cleanup, and error contracts\.'
    assert_grep "composite lens keeps security instructions" "$composite" \
      '^Check trust boundaries, authorization, durable-state invariants, serialization, idempotency, compatibility, and public API behavior\.'

    python3 - "$frozen" "$clean" "$composite" "$S/r1-opus.prompt.md" "$T" <<'PY'
from pathlib import Path
import sys
for source, name in zip(sys.argv[1:5], ('sol', 'terra', 'composite', 'claude')):
    text = Path(source).read_text()
    assert text.startswith('# Reviewer contract\n')
    prefix, marker, _ = text.partition('\n## Review assignment\n')
    assert marker
    Path(sys.argv[5], name + '.prefix').write_text(prefix + '\n')
PY
    sol_prefix="$T/sol.prefix"; terra_prefix="$T/terra.prefix"; opus_prefix="$T/composite.prefix"
    claude_prefix="$T/claude.prefix"
    assert_nogrep "ordinary prefix excludes clean-room ordering" "$sol_prefix" 'Clean-room ordering:'
    assert_nogrep "legacy composite prefix excludes packet guidance" "$opus_prefix" 'source-context packet'
    assert_grep "clean-room prefix carries design ordering" "$terra_prefix" 'write the smallest design before any patch or source read'
    assert_grep "Claude prefix carries exact Read bound" "$claude_prefix" 'offset.*limit.*240'
    assert_grep "Claude prefix carries exact search bound" "$claude_prefix" 'result limit.*80'
    local recovery_adapter recovery_prefix
    for recovery_adapter in codex claude; do
      case "$recovery_adapter" in
        codex) recovery_prefix="$sol_prefix";;
        claude) recovery_prefix="$claude_prefix";;
      esac
      assert_grep "$recovery_adapter prefix caps every shell search at 80 result lines" \
        "$recovery_prefix" '\| head -80.*at most 80 result lines'
      assert_grep "$recovery_adapter prefix scopes the overflow probe to required plan searches" \
        "$recovery_prefix" 'Never compose a `head -81` search yourself.*sole plan-audit exception.*Use `head -80`'
      assert_grep "$recovery_adapter prefix identifies search overflow as an advisory" \
        "$recovery_prefix" '81st line.*advisory'
      assert_grep "$recovery_adapter prefix gives overflowing search no proof credit" \
        "$recovery_prefix" '81st line.*no proof credit'
      assert_grep "$recovery_adapter prefix narrows a full search result and continues" \
        "$recovery_prefix" '[Nn]arrow.*continue.*bounded search'
      assert_grep "$recovery_adapter prefix gives transformed source no proof credit" \
        "$recovery_prefix" 'added prefixes.*no proof credit'
      assert_grep "$recovery_adapter prefix recovers needed source with byte-preserving bounded reads" \
        "$recovery_prefix" '[Rr]epeat.*byte-preserving.*bounded.*read'
      assert_nogrep "$recovery_adapter prefix does not turn an advisory into whole-audit failure" \
        "$recovery_prefix" '81st line invalidates the audit|a rejected call invalidates the audit'
      assert_grep "$recovery_adapter prefix keeps hard audit failures invalid" \
        "$recovery_prefix" '[Hh]ard audit (failures|violations).*invalid'
      assert_grep "$recovery_adapter prefix keeps missing proof invalid" \
        "$recovery_prefix" '[Mm]issing.*required.*proof.*invalid'
      assert_grep "$recovery_adapter prefix keeps unsupported citations invalid" \
        "$recovery_prefix" '[Uu]nsubstantiated.*citation.*invalid'
      case "$recovery_adapter" in
        codex)
          assert_grep "$recovery_adapter prefix keeps inclusive 200-line source windows" \
            "$recovery_prefix" 'END - START \+ 1 <= 200'
          assert_grep "$recovery_adapter prefix sets a safe per-turn byte target" \
            "$recovery_prefix" 'under 24 KiB per response and per ordinary turn'
          assert_grep "$recovery_adapter prefix preserves larger ordered proof turns" \
            "$recovery_prefix" 'Ordered proof phases may use their rendered 60 KiB turn budget'
          assert_grep "$recovery_adapter prefix names the hard byte ceiling" \
            "$recovery_prefix" 'Hard ceilings are 32 KiB per response and for an ordinary turn'
          assert_grep "$recovery_adapter prefix caps Codex patch windows at 160 lines" \
            "$recovery_prefix" \
            'at most 200 lines for every repository source window and at most 160 lines for each assigned-patch window'
          assert_grep "$recovery_adapter prefix applies 200-line windows to repository reads" \
            "$recovery_prefix" 'at most 200 lines for every repository source window'
          assert_grep "$recovery_adapter prefix splits over-target outputs before reading" \
            "$recovery_prefix" 'if a planned response or turn may exceed 24 KiB, narrow it before reading';;
        claude)
          assert_grep "$recovery_adapter prefix keeps inclusive 240-line source windows" \
            "$recovery_prefix" 'END - START \+ 1 <= 240'
          assert_grep "$recovery_adapter prefix carries per-turn byte bound" \
            "$recovery_prefix" 'ordinary tool turns within 32 KiB combined output';;
      esac
      assert_grep "$recovery_adapter prefix carries ordered proof turn bound" \
        "$recovery_prefix" 'at most the rendered proof read limit.*60 KiB combined output ceiling'
      assert_grep "$recovery_adapter prefix keeps source packets on the ordinary cap" \
        "$recovery_prefix" 'Source-context packets and repository reads keep the ordinary 32 KiB turn ceiling'
      assert_grep "$recovery_adapter prefix preserves the post-proof completion window" \
        "$recovery_prefix" 'use at most 16 repository tool calls.*no new evidence path after call 12'
      assert_grep "$recovery_adapter prefix names unfinished obligations in its incomplete result" \
        "$recovery_prefix" 'summary.*INCOMPLETE PROOF:.*unfinished obligations'
      assert_grep "$recovery_adapter prefix never treats an incomplete result as complete" \
        "$recovery_prefix" 'Such a result is never review-complete'
    done
    assert_grep "legacy prefix keeps receiptless search overflow fatal" "$legacy" \
      '\| head -80.*81st line invalidates the audit'
    assert_nogrep "Codex prefix avoids ambiguous generic batching language" "$sol_prefix" 'Batch independent bounded tool calls into one turn'
    assert_grep "Codex prefix distinguishes separate calls from source batching" "$sol_prefix" 'Codex source batching is disabled.*Each source read is a separate tool call'
    assert_grep "Codex prefix uses bounded patch windows" "$sol_prefix" 'at most 160 lines, then continue at the next line'
    assert_grep "Codex prefix uses wider source windows within the byte ceiling" "$sol_prefix" 'at most 200 lines for every repository source window.*under 24 KiB per response'
    assert_grep "Codex prefix budgets each response below the audit ceiling" "$sol_prefix" 'under 24 KiB per response.*Line limits do not limit bytes'
    assert_grep "Codex prefix gives a safe bounded source-read command" "$sol_prefix" "sed -n '40,75p' 'src/file.ts'"
    assert_grep "Codex prefix gives a bounded literal-search command" "$sol_prefix" "rg -n -F 'symbolName' 'src/path' \\| head -80"
    assert_grep "Codex prefix forbids combining ranges in a shell command" "$sol_prefix" 'Do not combine source files or ranges with.*&&.*;'
    assert_grep "stable prefix rejects per-file search caps as global bounds" "$sol_prefix" \
      'rg --max-count.*per file'
    assert_grep "stable prefix keeps one-producer behavior as the default" "$sol_prefix" \
      'each shell tool call to one producer pipeline'
    assert_grep "stable prefix forbids mixed search and source output" "$sol_prefix" \
      'Never mix source reads and searches in one shell call'
    assert_grep "stable prefix reserves the required structured result" "$sol_prefix" \
      'reserve capacity to return the required JSON'
    assert_nogrep "Terra prompt keeps source batching disabled" "$clean" \
      'Codex source batching:'
    assert_grep "patch chunks use the rendered per-turn batch limit" "$large_prompt" \
      'rendered patch chunk batch limit'
    assert_nogrep "volatile repository path stays after prefix" "$sol_prefix" "$ROOT"

    printf 'Root rule marker.\n' > "$ROOT/AGENTS.md"
    local with_rules
    with_rules=$("$SCRIPTS/rev-prompt.sh" "$S" 11 sol correctness rules) || return
    assert_grep "applicable repo rules are embedded" "$with_rules" '^Root rule marker\.$'
    assert_grep "repo rules section is after stable prefix" "$with_rules" '^## Applicable repository instructions$'

    printf '%s\n' "$S/fix-plan.md" > "$S/documents.txt"
    local docs
    docs=$("$SCRIPTS/rev-prompt.sh" "$S" 9 sol correctness documents --read-only "$S/documents.txt") || return
    assert_grep "document review still requires full reads" "$docs" 'Documents to review \(read them in full\):'
    assert_nogrep "document review does not use hunk protocol" "$docs" '^## Bounded evidence protocol$'
    "$SCRIPTS/rev-prompt.sh" "$S" 1 sol correctness documents --read-only "$S/documents.txt" --evidence "$manifest" \
      > "$T/prompt-evidence-docs.out" 2> "$T/prompt-evidence-docs.err"
    local rc=$?
    if [ "$rc" -ne 0 ]; then
      ok "document review rejects an inapplicable evidence manifest"
    else
      fail "document review rejects an inapplicable evidence manifest" "exit $rc"
    fi
    assert_exit "document evidence mismatch leaves no prompt" 1 test -e "$S/r1-sol.prompt.md"

    printf 'stale prompt\n' > "$S/r2-sol.prompt.md"
    "$SCRIPTS/rev-prompt.sh" "$S" 2 sol correctness wrong-label --evidence "$manifest" \
      > "$T/prompt-evidence-label.out" 2> "$T/prompt-evidence-label.err"
    rc=$?
    if [ "$rc" -ne 0 ]; then
      ok "evidence label must match the prompt label"
    else
      fail "evidence label must match the prompt label" "exit $rc"
    fi
    assert_exit "wrong-label evidence removes stale prompt" 1 test -e "$S/r2-sol.prompt.md"

    local manifest10
    manifest10=$(REV_PATCH_CHUNKS=1 REV_SOURCE_CONTEXT=1 \
      python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 10 --phase risk "${assignments[@]}") || return
    printf 'newer worktree state\n' > "$ROOT/a.txt"
    printf 'stale prompt\n' > "$S/r10-sol.prompt.md"
    "$SCRIPTS/rev-prompt.sh" "$S" 10 sol correctness invalid --evidence "$manifest10" \
      > "$T/prompt-evidence-invalid.out" 2> "$T/prompt-evidence-invalid.err"
    rc=$?
    if [ "$rc" -ne 0 ]; then
      ok "stale evidence is rejected"
    else
      fail "stale evidence is rejected" "exit $rc"
    fi
    assert_eq "invalid evidence prints no prompt path" "$(cat "$T/prompt-evidence-invalid.out")" ""
    assert_exit "invalid evidence removes stale prompt" 1 test -e "$S/r10-sol.prompt.md"
    assert_eq "invalid evidence leaves no prompt temporaries" \
      "$(find "$S" -maxdepth 1 -name '.rev-prompt.*' | wc -l | tr -d ' ')" 0
    assert_eq "invalid evidence leaves no fragment temporaries" \
      "$(find "$S" -maxdepth 1 -name '.rev-evidence-fragment.*' | wc -l | tr -d ' ')" 0
  )
}

test_claude_instructions_and_vacuity_prompt() {
  ( local ROOT="$T/claude-prompt-repo" S="$T/claude-prompt-session"
    mkrepo "$ROOT"
    mkdir -p "$ROOT/.claude" "$ROOT/src" "$ROOT/other" "$ROOT/docs" "$S"
    printf 'Root agents rule.\n' > "$ROOT/AGENTS.md"
    printf 'Root claude rule.\n' > "$ROOT/CLAUDE.md"
    printf 'Dot claude rule.\n' > "$ROOT/.claude/CLAUDE.md"
    printf '{}\n' > "$ROOT/.claude/hooks.json"
    printf 'Src claude rule.\n' > "$ROOT/src/CLAUDE.md"
    printf 'Other claude rule.\n' > "$ROOT/other/CLAUDE.md"
    printf 'Shared docs rule.\n' > "$ROOT/docs/shared.md"
    printf 'export const x = 1;\n' > "$ROOT/src/a.ts"
    git -C "$ROOT" add . && git -C "$ROOT" commit -qm "init rules" || return
    local base; base=$(git -C "$ROOT" rev-parse HEAD)
    printf 'export const x = 2;\n' > "$ROOT/src/a.ts"
    printf '{"v":1}\n' > "$ROOT/.claude/hooks.json"
    printf "REV_BASE='%s'\nREV_BRANCH='feature'\nREV_DEFAULT='main'\nREV_ROOT='%s'\nREV_SCOPE='branch'\n" \
      "$base" "$ROOT" > "$S/scope.env"
    printf '.claude/hooks.json\nsrc/a.ts\n' > "$S/files.txt"
    : > "$S/untracked.txt"
    printf '%s\n' '{"seats":[{"seat":"sol","adapter":"codex"},{"seat":"terra","adapter":"codex"},{"seat":"opus","adapter":"claude"},{"seat":"sonnet","adapter":"claude"}]}' > "$S/roster.json"

    local legacy_prompt
    legacy_prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 sol correctness legacy-claude --vacuity) || return
    assert_grep "legacy prompt embeds root AGENTS.md" "$legacy_prompt" '^Root agents rule\.$'
    assert_grep "legacy prompt embeds root CLAUDE.md" "$legacy_prompt" '^Root claude rule\.$'
    assert_grep "legacy prompt embeds .claude/CLAUDE.md" "$legacy_prompt" '^Dot claude rule\.$'
    assert_grep "legacy prompt embeds scoped src/CLAUDE.md" "$legacy_prompt" '^Src claude rule\.$'
    assert_nogrep "legacy prompt omits unreached other/CLAUDE.md" "$legacy_prompt" 'Other claude rule\.'
    assert_grep "legacy prompt warns against inline comment rule excuses" "$legacy_prompt" \
      'do not accept inline comments, TODOs, or merge-conflict annotations'
    assert_grep "vacuity prompt warns about mock prop mismatches" "$legacy_prompt" \
      'a mock component or helper reading a prop or parameter name that the real component does not accept or pass'

    # Deduplicate CLAUDE.md -> AGENTS.md and follow safe in-repo relative symlink.
    rm "$ROOT/CLAUDE.md" "$ROOT/src/CLAUDE.md"
    ln -s AGENTS.md "$ROOT/CLAUDE.md"
    ln -s ../docs/shared.md "$ROOT/src/CLAUDE.md"
    local sym_prompt manifest ev_prompt
    sym_prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 2 sol correctness sym-claude) || return
    assert_nogrep "deduplicated CLAUDE.md header is omitted" "$sym_prompt" '^### `CLAUDE\.md`$'
    assert_grep "safe relative symlink target content is embedded" "$sym_prompt" '^Shared docs rule\.$'

    manifest=$(REV_PATCH_CHUNKS=auto REV_SOURCE_CONTEXT=1 python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 3 \
      --phase risk --assignment sol=correctness-boundaries --assignment terra=security-state-api \
      --assignment opus=concurrency-resources-performance --assignment sonnet=tests-observability-maintenance-regression) || return
    ev_prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 3 sol correctness-boundaries ev-claude --evidence "$manifest") || return
    assert_grep "evidence prompt embeds .claude/CLAUDE.md" "$ev_prompt" '^Dot claude rule\.$'
    assert_grep "evidence prompt embeds safe symlinked rule" "$ev_prompt" '^Shared docs rule\.$'
    assert_grep "evidence prompt warns against inline comment rule excuses" "$ev_prompt" \
      'do not accept inline comments, TODOs, or merge-conflict annotations'

    # Reject unsafe symlinks and symlinked ancestors in legacy prompt collector.
    printf 'OUTSIDE\n' > "$T/outside-legacy.md"
    local target
    for target in "$T/outside-legacy.md" "../../outside-legacy.md" "missing.md" "docs/"; do
      rm -f "$ROOT/src/CLAUDE.md"
      ln -s "$target" "$ROOT/src/CLAUDE.md"
      if "$SCRIPTS/rev-prompt.sh" "$S" 4 sol correctness bad-sym >"$T/bad.out" 2>"$T/bad.err"; then
        fail "legacy collector rejects unsafe symlink $target" "unexpected exit 0"
      else
        assert_grep "legacy collector error names regular file violation for $target" \
          "$T/bad.err" 'repository instruction is not a regular file:'
      fi
    done

    ln -s loop.md "$ROOT/loop-a.md"
    rm -f "$ROOT/src/CLAUDE.md"
    ln -s ../loop-a.md "$ROOT/src/CLAUDE.md"
    ln -sf src/CLAUDE.md "$ROOT/loop.md"
    if "$SCRIPTS/rev-prompt.sh" "$S" 5 sol correctness bad-cycle >"$T/cycle.out" 2>"$T/cycle.err"; then
      fail "legacy collector rejects cyclic symlink" "unexpected exit 0"
    else
      assert_grep "legacy collector rejects cyclic symlink" "$T/cycle.err" \
        'repository instruction is not a regular file:'
    fi

    rm -f "$ROOT/src/CLAUDE.md" && printf 'ok\n' > "$ROOT/src/CLAUDE.md"
    mkdir -p "$ROOT/real_claude" && printf 'escaped\n' > "$ROOT/real_claude/CLAUDE.md"
    rm -rf "$ROOT/.claude" && ln -s real_claude "$ROOT/.claude"
    if "$SCRIPTS/rev-prompt.sh" "$S" 6 sol correctness bad-ancestor >"$T/anc.out" 2>"$T/anc.err"; then
      fail "legacy collector rejects symlinked .claude ancestor" "unexpected exit 0"
    else
      assert_grep "legacy collector reports redirected ancestor" "$T/anc.err" \
        'redirected repository instruction ancestor:'
    fi

    # Restore valid .claude and verify linkdir/../AGENTS.md and symlinked changed subdirs fail closed.
    rm -f "$ROOT/.claude" && mkdir -p "$ROOT/.claude" && printf 'Dot claude rule.\n' > "$ROOT/.claude/CLAUDE.md"
    ln -s "$T" "$ROOT/linkdir"
    rm -f "$ROOT/CLAUDE.md" && ln -s 'linkdir/../AGENTS.md' "$ROOT/CLAUDE.md"
    if "$SCRIPTS/rev-prompt.sh" "$S" 7 sol correctness bad-dotdot >"$T/dotdot.out" 2>"$T/dotdot.err"; then
      fail "legacy collector rejects symlinked intermediate dir before .." "unexpected exit 0"
    else
      assert_grep "legacy collector catches linkdir/.. bypass" "$T/dotdot.err" \
        'redirected repository instruction ancestor:'
    fi
    rm -f "$ROOT/CLAUDE.md" "$ROOT/linkdir" && printf 'Root claude rule.\n' > "$ROOT/CLAUDE.md"
    ln -s src "$ROOT/sym_src"
    printf 'sym_src/a.ts\n' > "$S/files.txt"
    if "$SCRIPTS/rev-prompt.sh" "$S" 8 sol correctness bad-changed-dir >"$T/cdir.out" 2>"$T/cdir.err"; then
      fail "legacy collector rejects symlinked changed subdir with CLAUDE.md" "unexpected exit 0"
    else
      assert_grep "legacy collector fails closed on symlinked changed subdir" "$T/cdir.err" \
        'redirected repository instruction ancestor:'
    fi
  )
}
