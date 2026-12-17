# Antigravity (agy) setup

Council's native Antigravity package provides `rev` and `stack` for `agy` and runs
Gemini `hydrogen` and `neon` reviewer and workhorse seats exclusively when
orchestrating from Antigravity (`REVIEW_COUNCIL_HOST=agy`).

## Install

No checkout required:

```bash
curl -fsSL https://raw.githubusercontent.com/WiktorStarczewski/review-council/main/install-agy.sh | bash
```

That builds the native plugin bundle and installs it at
`~/.gemini/config/plugins/review-council`, replacing an existing Council bundle
there. `--ref <branch-or-tag>` or `REVIEW_COUNCIL_REF` selects the Git ref.
`REVIEW_COUNCIL_SOURCE` installs from a local checkout instead of cloning.
`REVIEW_COUNCIL_AGY_DEST` overrides the install directory (must be absolute and
end in `review-council`).

Verify structure and discovery with the Antigravity CLI:

```bash
agy plugin validate --strict ~/.gemini/config/plugins/review-council
agy plugin list --json
```

## Build only

From a checkout, the same install is `REVIEW_COUNCIL_SOURCE="$PWD" ./install-agy.sh`.
To only build the bundle directory without installing it:

```bash
python3 scripts/build-agy-plugin.py --output dist/agy/review-council
agy plugin validate --strict dist/agy/review-council
```

The bundle contains root `plugin.json`, `skills/rev/SKILL.md` (with `phases/*.md`),
`skills/stack/SKILL.md`, scripts, schema, docs and tests. Foreign host manifests and
hooks (`.claude-plugin`, `.codex-plugin`, `.cursor-plugin`, `hooks`) are omitted.

## Chain and Google ToC isolation

When running from Antigravity (`REVIEW_COUNCIL_HOST=agy`):

- The current Gemini model in your `agy` session orchestrates the review loop.
- The normal default panel seats four Gemini `hydrogen` reviewers via `agy`,
  falling back to four Codex Luna seats if `hydrogen` is unavailable.
- `high effort` still selects two Codex Sol seats and two Claude Opus seats.
- Explicit requests support `N*hydrogen`, `N*neon`, `N*luna`, `N*sol`, `N*terra`.
- The workhorse and review escalation chain is:
  `hydrogen -> luna -> sonnet -> sol -> neon -> opus`.
- `hydrogen` and `neon` models through `agy` are strictly refused on all other
  hosts (`claude`, `codex`, `cursor`, `pi`) across roster building, panel
  requests, workhorse escalation, `rev-seat.sh`, and `seats.d/agy.sh` to respect
  Google Terms of Service.

## How seats execute

Antigravity reviewer seats launch as isolated headless `agy` processes in read-only
`--sandbox` mode (`--output-format stream-json --json-schema <findings.schema.json>`),
so every finding carries an independent schema-validated stream transcript and bounded
read audit. Reviewers use shell `cat --`, `sed -n`, and bounded `rg ... | head -80` via
`run_command` so exact file bytes appear verbatim in the `stream-json` audit log.
Evidence navigation indexes, evidence packets, patch chunks, and required source
segments for `agy` seats are capped at 8 KiB so `cat --` output stays below `agy`
`run_command`'s ~10 KiB stdout truncation limit; when an index still exceeds the limit,
the read audit accepts complete coverage across bounded `sed -n` windows, and prompts
guide `agy` seats to keep source reads to at most 100 lines (and under ~8 KiB, starting at
the exact required `sed -n` target range without widening, or consecutive <=100-line /
~8 KiB `sed -n` windows when a target spans more than 100 lines), warn that truncated
`run_command` outputs receive zero audit credit, keep `run_command` command lines under
400 characters (below `agy`'s 512-character recorded `CommandLine` truncation), keep each
`cat --`, `sed -n`, and `rg` call standalone with no redirections (such as `> /dev/null`)
or `&&`/`||`/`;` chaining, and inspect source, tests, and existing CI evidence without
running tests, package managers, builds, linters, or interpreters (avoiding refused
commands such as `pnpm --filter ... test`, `node --test`, `yarn jest`, and `yarn --cwd`).
Complete phase-2-bounded reads across distinct required source ranges retain an
`evidence-read-order` advisory rather than a fatal `reordered-required-source-segments`
failure when every range's own segments stay in order, un-interleaved, and ahead of the
evidence index and source expansion; within-range reordering, interleaved ranges, and
incomplete or post-index segment reads remain fatal. When an `agy` run completes with only
recoverable unread evidence gaps (`READABLE_GAP_CODES`), `seats.d/agy.sh` runs one bounded
in-session `agy --resume` continuation turn after filtering any replayed `step_update`
events. A failed single-file read of a
non-existent typoed artifact in the seat's own numbered evidence family (including a
single-component typo in a non-existent session parent directory on an exact authorized
artifact), or a non-zero `agy --sandbox` command wrapper carrying its sandbox error
notice, is handled cleanly by the read audit instead of failing with
`unnamed-session-artifact`, `path-outside-scope`, or counting toward the repository
expansion budget. Evidence preparation (`rev-evidence.py`) uses that same 100-line
`agy` source-window limit when sizing mandatory cluster windows, capacity budgets, and
automatic plan-source promotions. Because each `agy` window reads at most 100 lines
(half of Codex's 200-line source reads) inside a 1M-token context window, `agy`
`hydrogen` and `neon` seats receive a 12× repository read-budget multiplier (`192`
expansion / `144` mandatory with a target; `240` expansion / `192` mandatory without
a target), matching Codex Luna's line-coverage budget without failing on small read
limits.
