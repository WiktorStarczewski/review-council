#!/bin/bash
# Panel prompt rendering: manifest cost, sibling-site verification text, and render timing.

test_panel_source_snapshot_lists_each_tree_once() {
  python3 - "$SCRIPTS/rev-evidence.py" <<'PY'
import hashlib, importlib.util, sys, tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location('panel_snapshot_cost', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
raw = b''.join(b'line %d\n' % index for index in range(1, 41))
lines = raw.splitlines(True)
oid = hashlib.sha1(b'blob %d\0' % len(raw) + raw).hexdigest()

class Repo:
    listings = 0
    def entries(self, tree):
        Repo.listings += 1
        return {'main.py': ('100644', oid)}
    def blob(self, entry):
        return raw

rows = [{'path': 'main.py', 'blob_tree': '1' * 40, 'blob_mode': '100644', 'blob_oid': oid,
         'line_start': start, 'line_end': start + 1,
         'content_sha256': hashlib.sha256(b''.join(lines[start - 1:start + 1])).hexdigest()}
        for start in range(1, 40, 2)]
manifest = {'source_context': {'snapshot_tree': '1' * 40, 'base_tree': '2' * 40, 'seats': {
    'sol': {'shards': [], 'omitted_source_ranges': rows, 'required_source_ranges': []}}}}
with tempfile.TemporaryDirectory() as session:
    module.validate_source_context_bytes(Repo(), Path(session), manifest)
assert Repo.listings == 1, Repo.listings
PY
  assert_eq "source snapshot validation lists each tree once, not once per range" "$?" 0
}

panel_prompt_fixture() {  # panel_prompt_fixture <repo> <session> <panel-tsv>
  mkrepo "$1"; mkdir -p "$2"
  printf 'changed\n' > "$1/a.txt"
  printf 'Root rule marker.\n' > "$1/AGENTS.md"
  printf "REV_BASE='%s'\nREV_BRANCH='feature'\nREV_DEFAULT='main'\nREV_ROOT='%s'\nREV_SCOPE='branch'\n" \
    "$(git -C "$1" rev-parse HEAD)" "$1" > "$2/scope.env"
  printf 'a.txt\n' > "$2/files.txt"
  : > "$2/untracked.txt"
  printf '%s\n' '{"seats":[{"seat":"sol","adapter":"codex","model":"gpt-5.6-sol","effort":"high","extra":false},{"seat":"terra","adapter":"codex","extra":false},{"seat":"opus","adapter":"claude","extra":false},{"seat":"sonnet","adapter":"claude","model":"opus","effort":"high","extra":false}]}' > "$2/roster.json"
  printf '%s\t%s\t%s\n' sol correctness-boundaries 'round focus' terra security-state-api 'round focus' \
    opus concurrency-resources-performance 'round focus' \
    sonnet tests-observability-maintenance-regression 'round focus' > "$3"
}

panel_prompt_prepare() {  # panel_prompt_prepare <session> <label> <phase>
  REV_PATCH_CHUNKS=auto REV_SOURCE_CONTEXT=1 python3 "$SCRIPTS/rev-evidence.py" prepare "$1" "$2" \
    --phase "$3" --assignment sol=correctness-boundaries --assignment terra=security-state-api \
    --assignment opus=concurrency-resources-performance \
    --assignment sonnet=tests-observability-maintenance-regression --full-seat sonnet
}

test_panel_verification_prompts_carry_sibling_site_check() {
  ( local ROOT="$T/panel-sibling-repo" S="$T/panel-sibling-session" TSV="$T/panel-sibling.tsv"
    panel_prompt_fixture "$ROOT" "$S" "$TSV"
    local check='Sibling-site completeness: for each fix commit since the base, name the rule it applies and search the repository for sites, arms, realms, callers and copies (tests, JSDoc, docs) the rule reaches but the commit missed.'
    local prompt seat verification risk

    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 sol correctness-boundaries 'round focus' --phase verification) || return
    assert_eq "legacy verification prompt appends the sibling-site check to its emphasis" \
      "$(grep -Fxc -- "Round emphasis: round focus $check" "$prompt")" 1
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 terra security-state-api '' --phase verification) || return
    assert_eq "empty verification emphasis becomes the sibling-site check" \
      "$(grep -Fxc -- "Round emphasis: $check" "$prompt")" 1
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 opus concurrency-resources-performance verification --phase risk) || return
    assert_eq "legacy risk prompt has no sibling-site check" "$(grep -Fc 'Sibling-site completeness:' "$prompt")" 0
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 sonnet tests-observability-maintenance-regression verification) || return
    assert_eq "legacy prompt without a phase has no sibling-site check" \
      "$(grep -Fc 'Sibling-site completeness:' "$prompt")" 0
    assert_exit "unknown prompt phase is rejected" 1 \
      "$SCRIPTS/rev-prompt.sh" "$S" 1 sol correctness-boundaries 'round focus' --phase review
    "$SCRIPTS/rev-prompt.sh" "$S" 1 --panel "$TSV" --phase verification > "$T/panel-sibling-legacy.out" || return
    while IFS= read -r prompt; do
      assert_eq "legacy verification panel prompt $(basename "$prompt") carries the sibling-site check" \
        "$(grep -Fxc -- "Round emphasis: round focus $check" "$prompt")" 1
    done < "$T/panel-sibling-legacy.out"

    verification=$(panel_prompt_prepare "$S" 2 verification) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 2 sol correctness-boundaries 'round focus' --evidence "$verification") || return
    assert_grep "evidence verification prompt takes the phase from its manifest" "$prompt" \
      '^Round emphasis: round focus Sibling-site completeness:'
    "$SCRIPTS/rev-prompt.sh" "$S" 2 --panel "$TSV" --evidence "$verification" > "$T/panel-sibling-evidence.out" || return
    assert_eq "evidence verification panel renders four prompts" "$(grep -c . "$T/panel-sibling-evidence.out")" 4
    while IFS= read -r prompt; do
      assert_grep "evidence verification panel prompt $(basename "$prompt") carries the sibling-site check" \
        "$prompt" '^Round emphasis: round focus Sibling-site completeness:'
    done < "$T/panel-sibling-evidence.out"

    risk=$(panel_prompt_prepare "$S" 3 risk) || return
    "$SCRIPTS/rev-prompt.sh" "$S" 3 --panel "$TSV" --evidence "$risk" > "$T/panel-sibling-risk.out" || return
    while IFS= read -r prompt; do
      assert_eq "evidence risk panel prompt $(basename "$prompt") has no sibling-site check" \
        "$(grep -Fc 'Sibling-site completeness:' "$prompt")" 0
    done < "$T/panel-sibling-risk.out"
    printf 'stale\n' > "$S/r3-sol.prompt.md"
    "$SCRIPTS/rev-prompt.sh" "$S" 3 sol correctness-boundaries 'round focus' --phase verification \
      --evidence "$risk" > /dev/null 2> "$T/panel-sibling-conflict.err"
    assert_eq "per-seat --phase that conflicts with the manifest is rejected" "$?" 1
    assert_grep "phase conflict names the manifest phase" "$T/panel-sibling-conflict.err" \
      'evidence manifest phase is risk, not verification'
    assert_exit "phase conflict removes the stale prompt" 1 test -e "$S/r3-sol.prompt.md"

    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 3 sol correctness-boundaries 'round focus' --phase risk \
      --evidence "$risk") || return
    local attempt="$SCRIPTS/lib/rev-attempt.py"
    for code in 2 2; do
      python3 "$attempt" reserve "$S" 3 sol "$prompt" || return
      python3 "$attempt" record "$S" 3 sol "$prompt" "$code" || return
    done
    printf '2\n' > "$S/r3-sol.exit"
    local repair
    repair=$(REV_PATCH_CHUNKS=auto REV_SOURCE_CONTEXT=1 python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 3x \
      --phase repair --assignment sonnet=correctness-boundaries --full-seat sonnet \
      --parent-assignment 3:sol) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 3x sonnet correctness-boundaries 'round focus' --phase verification \
      --evidence "$repair") || return
    assert_grep "a repair of a verification panel keeps the sibling-site check" "$prompt" \
      '^Round emphasis: round focus Sibling-site completeness:'
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 3x sonnet correctness-boundaries 'round focus' --phase risk \
      --evidence "$repair") || return
    assert_eq "a repair of a risk panel has no sibling-site check" "$(grep -Fc 'Sibling-site completeness:' "$prompt")" 0
    assert_exit "a repair seat cannot claim a plan phase" 1 \
      "$SCRIPTS/rev-prompt.sh" "$S" 3x sonnet correctness-boundaries 'round focus' --phase plan --evidence "$repair"
    assert_exit "panel --phase that conflicts with the manifest is rejected" 1 \
      "$SCRIPTS/rev-prompt.sh" "$S" 3 --panel "$TSV" --phase verification --evidence "$risk"
    for seat in sol terra opus sonnet; do
      assert_exit "panel phase conflict removes the $seat prompt" 1 test -e "$S/r3-$seat.prompt.md"
    done

    assert_exit "risk evidence cannot claim the discovery phase" 1 \
      "$SCRIPTS/rev-prompt.sh" "$S" 3 sol correctness-boundaries 'round focus' --phase discovery --evidence "$risk"
    local discovery discovery_repair discovery_rc
    discovery=$(REV_PATCH_CHUNKS=auto REV_SOURCE_CONTEXT=1 python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 5 \
      --phase discovery) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 5 terra simplicity 'round focus' --phase discovery \
      --evidence "$discovery") || return
    python3 "$SCRIPTS/lib/rev-attempt.py" reserve "$S" 5 terra "$prompt" || return
    printf '%s\n' '{"summary":"INCOMPLETE PROOF: assigned source remains unread","findings":[]}' > "$S/r5-terra.json"
    printf '0\n' > "$S/r5-terra.exit"
    python3 "$SCRIPTS/lib/rev-attempt.py" record "$S" 5 terra "$prompt" 0 || return
    assert_exit "discovery replacement records the incomplete-proof retirement" 0 test -s "$S/r5-terra.incomplete-proof"
    discovery_repair=$(python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 5x \
      --phase repair --assignment sol=simplicity --parent-assignment 5:terra) || return
    python3 - "$discovery" "$discovery_repair" <<'PY'
import hashlib, json, sys
from pathlib import Path

parent_path, child_path = map(Path, sys.argv[1:])
parent, child = (json.loads(path.read_text()) for path in (parent_path, child_path))
binding = child['parent_assignment']
assert parent['phase'] == 'discovery' and child['phase'] == 'repair'
assert binding['manifest'] == 'r5-evidence.manifest.json' and binding['seat'] == 'terra'
assert binding['manifest_sha256'] == hashlib.sha256(parent_path.read_bytes()).hexdigest()
assert binding['bundle'] == parent['assignments']['terra']['bundle'] == 'simplicity'
assert list(child['assignments']) == ['sol']
assert child['assignments']['sol']['bundle'] == 'simplicity'
assert child['assignments']['sol']['scope'] == parent['assignments']['terra']['scope'] == 'semantic'
assert child['snapshot_tree'] == parent['snapshot_tree'] and child['source'] == parent['source']
assert child['patch_chunks_mode'] == parent['patch_chunks_mode'] == 'auto'
assert child['source_context']['enabled'] is parent['source_context']['enabled'] is True
PY
    assert_eq "discovery repair is bound to its actual parent assignment and evidence modes" "$?" 0
    "$SCRIPTS/rev-prompt.sh" "$S" 5x sol simplicity 'round focus' --phase discovery \
      --evidence "$discovery_repair" > "$T/panel-discovery-repair.out" 2> "$T/panel-discovery-repair.err"
    discovery_rc=$?
    assert_eq "a repair covering discovery renders its per-seat prompt" "$discovery_rc" 0
    if [ "$discovery_rc" -ne 0 ]; then
      cat "$T/panel-discovery-repair.err" >&2
      return 0
    fi
    prompt=$(cat "$T/panel-discovery-repair.out")
    assert_eq "a repair covering discovery keeps the original emphasis" \
      "$(grep -Fxc -- 'Round emphasis: round focus' "$prompt")" 1
    assert_eq "a repair covering discovery has no verification sibling-site check" \
      "$(grep -Fc 'Sibling-site completeness:' "$prompt")" 0
  )
}

test_prompt_evidence_contract_scopes_verification_checks() {
  ( local ROOT="$T/panel-scope-repo" S="$T/panel-scope-session" TSV="$T/panel-scope.tsv"
    panel_prompt_fixture "$ROOT" "$S" "$TSV" || return
    local module manifest specialist integration legacy
    for module in alpha beta; do
      printf 'def %s():\n    return 1\n' "$module" > "$ROOT/$module.py"
      printf 'from %s import %s\n\ndef test_%s():\n    assert %s() == 1\n' \
        "$module" "$module" "$module" "$module" > "$ROOT/test_$module.py"
    done
    git -C "$ROOT" add alpha.py beta.py test_alpha.py test_beta.py &&
      git -C "$ROOT" commit -qm 'add independent test fixtures' || return
    printf "REV_BASE='%s'\nREV_BRANCH='feature'\nREV_DEFAULT='main'\nREV_ROOT='%s'\nREV_SCOPE='branch'\n" \
      "$(git -C "$ROOT" rev-parse HEAD)" "$ROOT" > "$S/scope.env"
    for module in alpha beta; do
      printf 'def %s():\n    return 2\n' "$module" > "$ROOT/$module.py"
      printf 'from %s import %s\n\ndef test_%s():\n    assert %s() == 2\n' \
        "$module" "$module" "$module" "$module" > "$ROOT/test_$module.py"
    done
    printf '%s\n' a.txt alpha.py beta.py test_alpha.py test_beta.py > "$S/files.txt"
    manifest=$(panel_prompt_prepare "$S" 1 verification) || return
    python3 - "$manifest" <<'PY'
import json, sys
from pathlib import Path

assignments = json.loads(Path(sys.argv[1]).read_text())['assignments']
for seat, scope, expected in [('sol', 'semantic', 1), ('sonnet', 'full', 2)]:
    assignment = assignments[seat]
    assert assignment['scope'] == scope, assignment
    patch = Path(assignment['patch']).read_text()
    tests = [name for name in ('alpha', 'beta') if f'diff --git a/test_{name}.py b/test_{name}.py' in patch]
    assert len(tests) == expected, (seat, tests)
PY
    assert_eq "specialist patch includes one changed test and the integration patch includes both" "$?" 0
    "$SCRIPTS/rev-prompt.sh" "$S" 1 --panel "$TSV" --evidence "$manifest" --vacuity >/dev/null || return
    specialist="$S/r1-sol.prompt.md"
    integration="$S/r1-sonnet.prompt.md"
    assert_grep "specialist vacuity check is limited to its assigned patch" "$specialist" \
      '^Check every assertion .*assigned patch'
    assert_nogrep "specialist has no whole-diff vacuity check" "$specialist" \
      '^Check every assertion the diff adds or edits'
    assert_grep "specialist sibling search starts from its assigned patch" "$specialist" \
      'Sibling-site completeness: .*assigned patch'
    assert_grep "specialist still searches for relevant callers and copies" "$specialist" \
      'search the repository for sites, arms, realms, callers and copies'
    assert_grep "integration keeps the vacuity check over its full patch" "$integration" \
      '^Check every assertion (the diff|.*assigned patch)'
    assert_grep "integration keeps the sibling-site check" "$integration" 'Sibling-site completeness:'

    legacy=$("$SCRIPTS/rev-prompt.sh" "$S" 2 sol correctness-boundaries 'round focus' \
      --phase verification --vacuity) || return
    assert_grep "legacy vacuity check covers the whole diff" "$legacy" '^Check every assertion the diff adds or edits'
    assert_grep "legacy sibling search covers each fix commit" "$legacy" \
      'Sibling-site completeness: for each fix commit since the base,'
  )
}

test_panel_render_matches_per_seat_and_validates_manifest_once() {
  ( local ROOT="$T/panel-render-repo" S="$T/panel-render-session" TSV="$T/panel-render.tsv"
    panel_prompt_fixture "$ROOT" "$S" "$TSV"
    local manifest seat lens
    manifest=$(panel_prompt_prepare "$S" 1 risk) || return
    local counter="$T/panel-load-counter"; mkdir -p "$counter"
    cat > "$counter/sitecustomize.py" <<'PY'
import os, sys

LOG = os.environ.get('REV_PANEL_LOAD_LOG')
if LOG:
    def count_manifest_loads(frame, event, arg):
        if (event == 'call' and frame.f_code.co_name == 'validated_manifest'
                and frame.f_code.co_filename.endswith('rev-evidence.py')):
            with open(LOG, 'a') as log:
                log.write('validated_manifest\n')
    sys.setprofile(count_manifest_loads)
PY
    while IFS="$(printf '\t')" read -r seat lens _; do
      : > "$T/panel-load-seat.log"
      PYTHONPATH="$counter" REV_PANEL_LOAD_LOG="$T/panel-load-seat.log" \
        "$SCRIPTS/rev-prompt.sh" "$S" 1 "$seat" "$lens" 'round focus' --evidence "$manifest" > /dev/null || return
      cp "$S/r1-$seat.prompt.md" "$T/panel-render-$seat.expected"
    done < "$TSV"
    assert_eq "per-seat evidence render validates the manifest three times" \
      "$(grep -c . "$T/panel-load-seat.log")" 3

    printf 'stale\n' > "$S/r1-render.json"
    : > "$T/panel-load.log"
    PYTHONPATH="$counter" REV_PANEL_LOAD_LOG="$T/panel-load.log" \
      "$SCRIPTS/rev-prompt.sh" "$S" 1 --panel "$TSV" --evidence "$manifest" > "$T/panel-render.out" || return
    assert_eq "four-seat panel validates the manifest once" "$(grep -c . "$T/panel-load.log")" 1
    assert_eq "panel prints every prompt path in assignment order" "$(cat "$T/panel-render.out")" \
      "$(printf '%s\n' "$S/r1-sol.prompt.md" "$S/r1-terra.prompt.md" "$S/r1-opus.prompt.md" "$S/r1-sonnet.prompt.md")"
    for seat in sol terra opus sonnet; do
      assert_exit "panel $seat prompt is byte-identical to the per-seat render" 0 \
        cmp -s "$T/panel-render-$seat.expected" "$S/r1-$seat.prompt.md"
    done
    python3 - "$S/r1-render.json" <<'PY'
import json, sys
timing = json.load(open(sys.argv[1]))
assert timing['schema_version'] == 1, timing
assert list(timing['seats']) == ['sol', 'terra', 'opus', 'sonnet'], timing
assert all(type(ms) is int and ms >= 0 for ms in timing['seats'].values()), timing
assert type(timing['total_ms']) is int and timing['total_ms'] >= sum(timing['seats'].values()), timing
PY
    assert_eq "panel records per-seat render milliseconds" "$?" 0
    "$SCRIPTS/rev-profile.py" --json "$S" > "$T/panel-render-profile.json" || return
    python3 - "$T/panel-render-profile.json" <<'PY'
import json, sys
panels = json.load(open(sys.argv[1]))['sessions'][0]['render_timing']['panels']
assert [panel['label'] for panel in panels] == ['1'], panels
assert sorted(panels[0]['seats']) == ['opus', 'sol', 'sonnet', 'terra'], panels
PY
    assert_eq "profile reads the panel's recorded render timing" "$?" 0

    local stale
    for stale in sol terra other; do printf 'stale\n' > "$S/r1-$stale.prompt.md"; done
    printf 'newer worktree state\n' > "$ROOT/a.txt"
    "$SCRIPTS/rev-prompt.sh" "$S" 1 --panel "$TSV" --evidence "$manifest" \
      > "$T/panel-render-stale.out" 2> "$T/panel-render-stale.err"
    assert_eq "panel rejects evidence that no longer matches the worktree" "$?" 1
    assert_grep "stale panel names every listed seat" "$T/panel-render-stale.err" \
      'rendered prompts do not match their evidence assignments: sol terra opus sonnet'
    assert_eq "failed panel prints no prompt path" "$(cat "$T/panel-render-stale.out")" ""
    for seat in sol terra opus sonnet; do
      assert_exit "failed panel publishes no $seat prompt" 1 test -e "$S/r1-$seat.prompt.md"
    done
    assert_exit "failed panel removes the stale render timing" 1 test -e "$S/r1-render.json"
    assert_exit "failed panel keeps an unlisted seat's prompt" 0 test -e "$S/r1-other.prompt.md"
    assert_eq "failed panel leaves no temporaries" \
      "$(find "$S" -maxdepth 1 \( -name '.rev-prompt.*' -o -name '.rev-evidence-fragment.*' -o -name '.rev-render.*' \) | wc -l | tr -d ' ')" 0
    printf 'changed\n' > "$ROOT/a.txt"

    local swap real_python shim="$T/panel-swap-shim"
    swap=$(panel_prompt_prepare "$S" 4 risk) || return
    real_python=$(command -v python3); mkdir -p "$shim"
    cat > "$shim/python3" <<'SH'
#!/bin/bash
if [ "${1:-}" = "$REV_SWAP_EVIDENCE" ] && [ "${2:-}" = render-panel ]; then
  "$REV_REAL_PYTHON" "$@" || exit
  printf '\n' >> "$REV_SWAP_MANIFEST"
  exit 0
fi
exec "$REV_REAL_PYTHON" "$@"
SH
    chmod +x "$shim/python3"
    PATH="$shim:$PATH" REV_REAL_PYTHON="$real_python" REV_SWAP_EVIDENCE="$SCRIPTS/rev-evidence.py" \
      REV_SWAP_MANIFEST="$swap" "$SCRIPTS/rev-prompt.sh" "$S" 4 --panel "$TSV" --evidence "$swap" \
      > /dev/null 2> "$T/panel-swap.err"
    assert_eq "manifest change after panel render is rejected" "$?" 1
    assert_grep "manifest change fails the prompt hash binding" "$T/panel-swap.err" \
      'does not bind the evidence manifest exactly once'
    for seat in sol terra opus sonnet; do
      assert_exit "manifest change publishes no $seat prompt" 1 test -e "$S/r4-$seat.prompt.md"
    done

    printf 'sol\tcorrectness-boundaries\tone\nsol\tsecurity-state-api\ttwo\n' > "$T/panel-duplicate.tsv"
    "$SCRIPTS/rev-prompt.sh" "$S" 5 --panel "$T/panel-duplicate.tsv" > /dev/null 2> "$T/panel-duplicate.err"
    assert_eq "panel rejects a duplicate seat" "$?" 1
    assert_grep "duplicate seat is named" "$T/panel-duplicate.err" 'duplicate panel seat: sol'
    printf 'sol\tcorrectness-boundaries\n' > "$T/panel-malformed.tsv"
    assert_exit "panel rejects a line without an emphasis field" 1 \
      "$SCRIPTS/rev-prompt.sh" "$S" 5 --panel "$T/panel-malformed.tsv"
  )
}

test_scoped_plan_cites_frozen_source_or_inline_plan() {
  ( local R="$T/scoped-plan-root" S="$T/scoped-plan-session" TSV="$T/scoped-plan.tsv"
    panel_prompt_fixture "$R" "$S" "$TSV" || return
    python3 - "$S/scope.env" <<'PY_SCOPE'
from pathlib import Path
import sys
p = Path(sys.argv[1])
p.write_text(p.read_text().replace("REV_SCOPE='branch'", "REV_SCOPE='a.txt'"))
PY_SCOPE
    cat > "$S/fix-plan.md" <<'PLAN'
## C-01 - keep the changed value visible
Findings: F1
Rule: Keep the changed value visible.
Sites: a.txt:1 (found by: grep --exclude-dir=.git --null -r -n -- 'changed' .)
Test: a.txt - Check the displayed value.
Prediction: The displayed value assertion fails if the change is reverted.
PLAN
    local plan_hash manifest prompt
    plan_hash=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$S/fix-plan.md") || return
    manifest=$(python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 1p --phase plan \
      --plan "$S/fix-plan.md" --plan-sha256 "$plan_hash" --full-seat sol \
      --assignment sol=plan-completeness) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1p sol plan-completeness check \
      --plan "$S/r1p-plan.md" --evidence "$manifest") || return
    assert_grep "scoped plan identifies the frozen source boundary" "$prompt" \
      'Only a.txt is overlaid from the reviewed source'
    assert_grep "scoped plan gives the exact citation for a cross-scope omission" "$prompt" \
      'cite the numbered line in `r1p-plan.md`'
  )
}

test_scoped_code_prompts_cite_frozen_source() {
  ( local R="$T/scoped-code-root" S="$T/scoped-code-session" TSV="$T/scoped-code.tsv"
    panel_prompt_fixture "$R" "$S" "$TSV" || return
    python3 - "$S/scope.env" <<'PY_SCOPE'
from pathlib import Path
import sys
p = Path(sys.argv[1])
p.write_text(p.read_text().replace("REV_SCOPE='branch'", "REV_SCOPE='a.txt'"))
PY_SCOPE
    printf 'connected source added outside the scope\n' > "$R/sibling.txt"
    local phase label lens manifest prompt
    for phase in discovery verification; do
      if [ "$phase" = discovery ]; then
        label=1
        lens=simplicity
        manifest=$(REV_SOURCE_CONTEXT=1 python3 "$SCRIPTS/rev-evidence.py" prepare "$S" "$label" --phase "$phase") || return
      else
        label=2
        lens=correctness-boundaries
        manifest=$(panel_prompt_prepare "$S" "$label" "$phase") || return
      fi
      prompt=$("$SCRIPTS/rev-prompt.sh" "$S" "$label" sol "$lens" check --evidence "$manifest") || return
      assert_grep "$phase limits findings to the frozen code scope" "$prompt" \
        'Cite the scoped cause in the frozen source'
      assert_grep "$phase explains where to record a sibling-only defect" "$prompt" \
        'Record a defect entirely in a live sibling file in the summary'
    done
  )
}

test_whole_tree_path_alias_keeps_full_citations() {
  ( local R="$T/whole-tree-root" S="$T/whole-tree-session" TSV="$T/whole-tree.tsv"
    panel_prompt_fixture "$R" "$S" "$TSV" || return
    python3 - "$S/scope.env" <<'PY_SCOPE'
from pathlib import Path
import sys
p = Path(sys.argv[1])
p.write_text(p.read_text().replace("REV_SCOPE='branch'", "REV_SCOPE='././'"))
PY_SCOPE
    local manifest prompt
    manifest=$(panel_prompt_prepare "$S" 1 verification) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 sol correctness-boundaries check --evidence "$manifest") || return
    assert_eq "whole-tree path alias keeps full source citations" \
      "$(grep -Fc 'Cite the scoped cause in the frozen source' "$prompt")" 0
  )
}

test_prompt_lenses_require_concrete_review_cases() {
  ( local R="$T/concrete-review-root" S="$T/concrete-review-session" TSV="$T/concrete-review.tsv"
    panel_prompt_fixture "$R" "$S" "$TSV" || return
    local manifest prompt
    manifest=$(REV_SOURCE_CONTEXT=1 python3 "$SCRIPTS/rev-evidence.py" prepare "$S" 1 --phase discovery) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 1 sol simplicity check --evidence "$manifest") || return
    assert_grep "simplicity traces the real consumer" "$prompt" 'Trace the real consumer through the changed behavior'
    assert_grep "simplicity asks for concrete impact" "$prompt" 'a reachable failure or concrete maintenance cost'
    assert_grep "simplicity asks for a complete small fix" "$prompt" 'the smallest change that preserves the contract and covers every affected caller'
    assert_grep "simplicity retains pinned dependency checks" "$prompt" 'open the pinned dependency source'
    assert_grep "simplicity retains released-data protection" "$prompt" 'Unreleased history'
    assert_grep "simplicity retains exact citation coverage" "$prompt" 'an audited original source range'
    assert_grep "simplicity retains structured output" "$prompt" 'Return only the JSON object'

    manifest=$(panel_prompt_prepare "$S" 2 risk) || return
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 2 sol correctness-boundaries check --evidence "$manifest") || return
    assert_grep "correctness connects a reachable failure to an affected consumer" "$prompt" 'name the reachable failure and the caller or user it affects'
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 2 terra security-state-api check --evidence "$manifest") || return
    assert_grep "security connects the changed trust boundary to a real effect" "$prompt" 'who can reach the boundary and what changes for them or their data'
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 2 opus concurrency-resources-performance check --evidence "$manifest") || return
    assert_grep "concurrency specifies the ordering or expected workload" "$prompt" 'name the event ordering or workload that triggers the problem'
    prompt=$("$SCRIPTS/rev-prompt.sh" "$S" 2 sonnet tests-observability-maintenance-regression check --evidence "$manifest") || return
    assert_grep "test findings describe a behavioral assertion" "$prompt" 'name the assertion that would fail if the behavior broke'
  )
}
