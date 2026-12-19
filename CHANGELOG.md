# Changelog

## Unreleased

## 0.11.12

- Replace retired Antigravity (`agy`) Gemini `hydrogen` seats with `helium` across the default normal panel (`4*helium` with Luna fallback), explicit `N*helium` panel requests, `agy_models` (`latest-helium`), the workhorse/escalation chain (`helium -> luna -> sonnet -> sol -> neon -> opus`), and generated Antigravity skills and docs.
- Support both unversioned (`gemini-helium-<effort>`) and versioned (`gemini-<gen>-(helium|neon)-<effort>`) Antigravity Gemini slugs in `AGY_MODEL_RE`, `parse_agy_models`, and `review_limits.is_agy_model` (preserving 12× repository read-budget validation compatibility for historical `gemini-4-hydrogen-*` manifests).

## 0.11.11

- Preserve binary detection on oversized Git blobs (`OVERSIZED_BINARY_BLOB`) via streaming UTF-8 and NUL inspection in `Repository.iter_blobs`, treat them as opaque in `plan_source_context`, and guard `review_origin` against opaque and oversized blobs.
- Exclude non-code test fixtures (such as JSON/snapshot/golden fixtures under test directories) from mandatory `code_proof_obligations` so unsegmentable fixture lines drop cleanly without inflating `task_capacity` mandatory read counts, while keeping real test code in all languages and import config ranges mandatory.
- Allow path-partitioned capacity shares (`partitioned_shares: true`) for oversized Antigravity (`agy`) verification panels under compact source proofs (`compact_proofs: true`), including single oversized connected components, and validate those share records in `validate_share_records`.

## 0.11.10

- Fall back from `chain_context_floor` to `owner_budget` in `split_full_state_owner` when an indivisible connected component exceeds a smaller replacement-chain model's budget yet fits the owning seat's own context budget, and preserve that seat-budget floor during final share overflow enforcement.
- Size semantic components and mechanical patches in `split_full_state_owner` using `partition_patch_chunks` (`raw_limit`, `visible_limit`, and `PATCH_CHUNK_LINE_LIMIT`) so packed shares cannot overflow at final capacity validation due to line-bounded or prefix-reserved chunk splits.

## 0.11.9

- Scale the repository read and refutation budget by 12× (`144`/`192` mandatory reads; `192`/`240` expansion calls) for Antigravity (`agy`) `hydrogen` and `neon` models so 100-line `run_command` reads achieve parity with Codex Luna on large diffs.
- Keep `codex_review_turn_call_limit_for_model` scoped to Luna models and preserve backward validation and audit compatibility for pre-0.11.9 unscaled `agy` evidence manifests.

## 0.11.8

- Parse the `agy --sandbox` error-notice wrapper on non-zero `run_command` exits in `review-read-audit.py` so self-corrected typos skip cleanly instead of inflating expansion calls or failing with `unnamed-session-artifact`.
- Tolerate a small nonexistent single-component typo in an ancestor directory when reading an exact authorized session artifact for that seat, while keeping `..` traversal and existing sibling paths blocked.
- Remind Codex prepared-evidence turns to run each listed command only once when the previous turn repeated a successful read.

## 0.11.7

- Guide Antigravity (`agy`) reviewers to inspect source and existing CI evidence without running package-manager or test commands, and to start required targets at bounded `sed -n` windows without widening into truncated `run_command` output.
- Accept complete phase-2-bounded cross-range segment reads in `review-read-audit.py` as an `evidence-read-order` advisory rather than a fatal failure when each range stays in order, contiguous, and ahead of post-segment reads.
- Resume an `agy` seat once via `agy --resume` with filtered replayed steps when a run finishes with only recoverable unread evidence gaps, clearing stale Turn-1 output before Turn 2 starts.

## 0.11.6

- Repeat verified prepared evidence completion on resumed Codex investigation turns, including when the read budget runs out.

## 0.11.5

- Retry a failed prepared replacement with its original model, effort, and evidence after successor selection changes.

## 0.11.4

- Explain the exact-file grants on Codex prepared evidence turns so reviewers attempt the listed reads even when their parent directory is denied.

## 0.11.3

- Repeat shell quoting guidance in each Codex investigation turn to help prevent rejected reads.

## 0.11.2

- Bind reviewer replacements to the failed panel’s executor and read limits, and ignore context refusals from older prompts.
- Restrict prepared Codex turns on macOS to the assigned evidence files by excluding shared scratch paths.

## 0.11.1

- Scope import investigation in the shared evidence index to each reviewer's assigned changes.

## 0.11.0

- Ground review findings in reachable behavior, concrete maintenance costs, and the smallest complete fix.
- Give Codex one bounded turn in the same review to verify missing citations before the final audit.
- Carry forward audited proof for independent, unchanged fix-plan clusters when the frozen source and scope still match.

## 0.10.24

- Report an unavailable process lookup without marking the reviewer interrupted.
- Reuse validated Codex evidence during gap checks before the final proof audit.

## 0.10.23

- Repair a failed assignment against its frozen PR revision while other reviewers finish.
- Show provider HTTP 429 backoff in live review status and clear it when reviewer work resumes.

## 0.10.22

- Keep audited Codex proof eligible when only the investigation pacing target was exceeded.

## 0.10.21

- Reuse compact snapshot navigation for large verification assignments while preserving every source range and proof.
- Store repeated source-range digests once so complete evidence fits within the existing manifest limit.

## 0.10.20

- Stop retrying Claude reviews when the provider reports a terminal subscription payment failure.

## 0.10.19

- State which generated files mechanical review assignments cover so reviewers can finish the required checks within the existing read limits.

## 0.10.18

- Reuse exact frozen patch evidence when compiling large Codex review assignments.
- Pack repeated source ranges and account for rendered packet hashes before splitting verification assignments.
- Resume existing patch-backed review evidence with the current Codex recovery workflow.

## 0.10.17

- Restrict prepared Codex proof turns to the evidence files scheduled for that turn. The read audit and the configured review budgets remain in force.
- Limit vacuity and sibling-site checks to each reviewer's assigned evidence while preserving full-panel coverage.

## 0.10.16

- Use source inspection and existing CI results in bounded Codex reviews so local test setup stays out of the review turn.

## 0.10.15

- Retry verification with compact, exact source proofs when the repository-read budget is exceeded.

## 0.10.14

- Keep reviewer navigation within the assigned proof packet and retain a verifiable rejection when a prepared evidence stage fails its read audit.

## 0.10.13

- Keep patch evidence stable as Git object storage grows, and replay existing receipts and plans against their original source without rewriting evidence.

## 0.10.12

- Allow one explicitly requested retry of an original failed review assignment using the same model and effort on a new, bound label.

## 0.10.11

- Direct scoped code reviewers to cite the frozen cause and record defects found only in live sibling files in their summary.

## 0.10.10

- Fit oversized review assignments by packing exact source proofs into bounded packets while retaining every required range and the existing context limits.
- Keep original dependency groups and historical source proofs intact when spreading full-state verification across multiple assignments.
- Show the frozen source boundary in scoped fix-plan prompts and direct reviewers to cite the inline plan for cross-scope omissions.
- Run the deterministic release verifier on Ubuntu 24.04.

## 0.10.9

- Preserve pending reviewers when quota fallback replaces one seat.
- Ignore recovered Codex provider errors after a completed turn.
- Explain which workspace command forms the reviewer audit rejects and how to use existing test evidence.

## 0.10.8

- Validate prepared Codex read batches before execution and audit large navigation indexes in bounded windows.
- Recover a failed capacity share through the existing replacement chain while preserving its exact patch, components, and sibling results.

## 0.10.7

- **Collect `CLAUDE.md` and `.claude/CLAUDE.md` repository instructions (#148):** Discover root/directory-scoped `CLAUDE.md` and root `.claude/CLAUDE.md` alongside `AGENTS.override.md` and `AGENTS.md` across both evidence preparation (`rev-evidence.py`) and legacy prompt collection (`rev-prompt.sh`) via shared `repo_instructions.py`, resolving safe in-repo relative symlinks step-by-step (rejecting redirected ancestors even before `..` segments), deduplicating identical bytes per owning directory, and rejecting mixed or invalid instruction manifests.
- **Instruction context budgeting and delta fallback (#148):** Include embedded instruction size beyond the calibrated `AGENTS.md` baseline (`INSTRUCTION_BASELINE_BYTES = 18_500`) in `fixed_context_tokens` / `projected_context_tokens` and full-state owner capacity splitting while preserving validation compatibility for pre-`0.10.7` `AGENTS.md`-only sessions, and fall back to cumulative semantic patches instead of crashing when existing root instructions already exceed the delta word budget.
- **Reviewer rule-check and vacuity guardrails (#148):** Instruct reviewers not to accept unverified inline comments, TODOs, or merge-conflict annotations as proof that a fallback or rule violation is intentional, and flag mocks reading nonexistent component props or parameters in `--vacuity` checks.
- **Optional `rejected_findings` in PR review summaries (#148):** Support an optional `rejected_findings` list in `rev-pr-review.py` (`docs/pr-review.md`, `70-publish.md`) rendered as `<details><summary>Rejected (N)</summary>` with publication link validation and stack-finalization SHA remapping, while preserving byte-identical output for legacy inputs without the key.

## 0.10.6

- **Skip failed typo reads of missing session artifacts (#145):** Update `review-read-audit.py` (and `codex-proof-stages.py`) to skip a verified failed single-file read of a non-existent typoed filename matching this seat's own authorized patch-chunk, source-packet, or source-segment series (returning one `No such file or directory` / missing-file error line and zero bytes) so an immediate typo recovery no longer fails with `unnamed-session-artifact` or counts toward `repository-expansion-call-limit`, while keeping PreToolUse hooks and non-existent sibling/ledger/symlink checks strictly fatal.

## 0.10.5

- **Antigravity (`agy`) standalone command & test-runner policy guidance:** Expand the `agy` prompt block in `rev-prompt.sh` (and `docs/agy.md`) to require standalone `cat --`, `sed -n`, and `rg` calls without redirections (such as `> /dev/null`) or `&&`/`||`/`;` chaining, and document the read-only test-runner allowlist (explicitly disallowing `node --test`, `python3`, `make`, bare `tsc`, `yarn --cwd`, `yarn jest`, `yarn ts`, and write flags while listing permitted `yarn`/`npm`/`pnpm` scripts, `npx` subcommands, `cargo`, `go test`, and `pytest`).

## 0.10.4

- **Antigravity (`agy`) backwards-compatible manifest validation:** Keep `validated_manifest()` compatible with genuine pre-`0.10.3` `agy` manifests constructed under the `240`-line limit (retrying with `READ_LINES` on canonical mismatch when the manifest contains an `agy` seat while strictly enforcing `AGY_SOURCE_READ_LINES = 100` for all new preparations and restoring it afterward) so in-progress sessions upgrade cleanly mid-run.

## 0.10.3

- **Antigravity (`agy`) evidence preparation window sizing (`rev-evidence.py`):** Update `read_line_limit('agy')` to return `AGY_SOURCE_READ_LINES` (`100`) instead of `READ_LINES` (`240`) so mandatory cluster source windows, capacity accounting, and automatic plan-source promotions stay consistent with `agy`'s 100-line prompt window cap (`missing-plan-cluster-source`).

## 0.10.2

- **Antigravity (`agy`) command-line length guidance:** Guide `agy` seats in `rev-prompt.sh` and `docs/agy.md` to keep every `run_command` command line under 400 characters using repo-relative paths and shorter search patterns/path lists so `agy`'s `stream-json` exporter does not truncate `CommandLine` at 512 characters (`U+2026`) and break shell parsing (`unsupported-shell-command`).

## 0.10.1

- **Antigravity (`agy`) evidence navigation index cap & bounded multi-window audit (#136):** Cap `r*-evidence.md` at 8 KiB when an `agy` seat is assigned so `cat --` stays under `run_command`'s ~10 KiB stdout cap, normalize macOS PTY `\r+\n` line endings in `AGY_COMMAND_OUTPUT` and `delivered_matches_bytes`, and accept complete `r*-evidence.md` coverage assembled from bounded `sed -n` slices before crediting post-index source reads.
- **Antigravity (`agy`) prompt source-window sizing (#140):** Prompt `agy` seats to keep source windows to at most 100 lines (`AGY_SOURCE_READ_LINES = 100`) so dense source files stay under `run_command`'s ~10 KiB stdout truncation limit while keeping the 240-line audit ceiling unchanged.
- **Codex cmux wrapper opt-out (#138):** Export `CMUX_CODEX_HOOKS_DISABLED=1` and `CMUX_COMPUTER_USE_MCP_DISABLED=1` for headless Codex review seats and availability probes so `cmux` does not register ephemeral review seats or attach the computer-use MCP helper.

## 0.10.0

- Take the recommended action on design decisions inside the reviewed change instead of leaving them to the PR author, for every reviewed PR. When the loop would hand such a decision to the author (a constant or limit the diff introduces, the scope or boundary of its own behavior, a contract it documents, or a trade-off between two ways to make that code correct), the orchestrator uses the recommendation the findings or panel carry, or forms one from the stated goal, existing behavior and sibling code, and runs it through the normal path: plan, red-before test when behavior changes, one unsquashed commit per cluster, verification panel. The ledger records it as `TAKEN (decision; why)`.
- Boundary: the rule covers only choices inside what the reviewed diff already touches. When the recommended action would change files or behavior outside that, or concerns product direction or roadmap, architecture beyond the PR, public API or protocol contracts owned by other components or repos, or cross-PR or cross-repo design, the decision stays flagged for the author as `DEFERRED`. Decisions that need an authority the review cannot hold also stay flagged: spending funds or credentials, destructive or irreversible production actions, release or deployment, who owns or may merge the code, and legal or licensing. P3 findings stay ignored and P0-P2 handling is unchanged.
- PR receipts gain an optional `decisions_taken` input (title, SHA-pinned location, option chosen, why, commit). When present the summary reads `N taken, M for you`, a `Decisions taken` section follows `Decisions for you`, and taken commits and locations are bound to the reviewed repository, ancestry and head like fixes and decisions, including stack finalization. Inputs without the key render byte-for-byte as before, so receipts from older versions still validate and render. Taken decisions are not counted again under fixes.
- The Claude, Codex, Pi, Cursor and Antigravity workflow contracts, the standing policy, the README and the publication docs carry the same rule and exceptions.

## 0.9.17

- Cap `agy` seat source-context packets, required source segments, and assigned patch chunks at 8 KiB (with an 8 KiB window threshold in `auto` chunk mode and an 8 KiB `sed -n` guidance note) so `agy` `run_command` stdout stays below its ~10 KiB truncation limit and passes read-audit verification.

## 0.9.16

- Add native Antigravity (`agy`) host support, one-line installer (`install-agy.sh`), bundle builder (`scripts/build-agy-plugin.py`), and `agy-package` workflow publishing a standalone plugin at `~/.gemini/config/plugins/review-council` (or `$REVIEW_COUNCIL_AGY_DEST`).
- Support running `rev` and `stack` from Antigravity with the current Gemini model as orchestrator and headless `agy` Gemini `hydrogen` and `neon` seats via `scripts/seats.d/agy.sh`, bounded shell-command read audits (`review-read-audit.py`), stream summarization, and token usage accounting.
- Add the `hydrogen -> luna -> sonnet -> sol -> neon -> opus` escalation and workhorse chain when hosted on Antigravity (`REVIEW_COUNCIL_HOST=agy`), defaulting Antigravity normal panels to four `hydrogen` seats with fallback to four Luna seats, while refusing `hydrogen`, `neon`, and `agy` probes or launches on all other hosts for Google Terms of Service compliance.
- Restore the missing `test-costs.tsv` metadata row for `test_roster_classifies_claude_limit_phrases_as_quota` and expand schema-4 wired `source_context` manifests in the evidence test fixtures so the shell and Python suites pass cleanly.

## 0.9.15

- Cap chain escalation by a Claude family's context window as well as a Codex family's, since a Claude seat that overflows compacts and the read audit now rejects the compacted stream; add the missing cost rows for two 0.9.14 tests, without which the test runner refuses the suite for missing metadata.

## 0.9.14

- Anchor a test hunk that deletes lines at the end of a file on the last surviving line, so evidence preparation no longer refuses the panel with "required code proof lies outside source" and the capacity count no longer includes a mandatory read past the end of the file.

- Bound the evidence manifest at one 16 MiB limit shared by `prepare` and the Codex seat reader, and store each seat's component id sets once in the manifest (`source_context` schema 4, schema 3 still accepted) instead of repeating them in every range row. A very large PR published a 19 MB manifest that every Codex seat refused at launch while Claude seats read it; the same manifest is now about 6 MB, and `prepare` refuses an over-bound manifest up front, naming its largest fields.

- Make a replacement seat reproduce the scope, components, patch and source packet role of the full or semantic assignment it replaces instead of taking the full cumulative state, so a specialist replacement no longer fails prepare with `proof reads exceed repository capacity` on a large PR. A standalone repair and a replacement of a delta or closure assignment stay full-scope.

- Fail the read audit with `context-compacted` when a Claude seat's stream contains a `compact_boundary` event, and log the compaction in the seat log. An auto-compaction replaces everything the seat read with a summary of about 8K tokens, yet the audit still certified the earlier reads: every full-scope replacement seat on a very large PR compacted near its last quarter and was accepted as valid.

- Stop a replacement from walking the escalation chain into families that cannot hold the failed assignment: `rev-workhorse.py escalate` skips a family whose Codex context budget or direct-read limit is below the failed assignment's recorded load and fails with `no eligible family can hold this assignment` when none remains (an explicit `escalation_overrides` entry still wins), and a Codex seat's deterministic context-capacity refusal is recorded in `r<N>-<seat>.capacity-refusal` so it is terminal after one launch instead of being relaunched.

- Publish a GitHub Release automatically for every `review-council--v*` tag from its CHANGELOG section, and require the release check in the release procedure.

- Split a full-state owner whose assignment no seat on the replacement chain can hold into component-granular `<seat>-s<k>` capacity shares at prepare, and refuse a single component too large to split before any provider launches. The owner held the whole cumulative patch and every component, so its context grew with the pull request and its seat failed at launch, round after round, once a pull request passed about 580 KB. Each assignment's projected context and budget are recorded in `task_capacity`, `rev-evidence.py seats` lists the launch seats, and the launch check shares its arithmetic with preparation through `lib/context_budget.py`.

## 0.9.13

- Classify a seat that hits the Claude CLI's weekly, session, daily, monthly or per-model (such as Opus) limit, runs out of extra usage, or reports a weekly, session, 5-hour, daily or per-model limit reached as a quota failure (exit 4) instead of an unclassified provider failure (exit 2). Only the plain "hit your limit" wording matched, so such a seat spent its exact retry and replacement chain on an exhausted account and quota_fallback never engaged.

- Make the seat wait loop in the discovery phase split `PENDING_SEATS` under zsh as well as bash. The unquoted variable stayed one word under zsh, the Bash tool's shell on macOS, so no seat's `.exit` file was ever found and every wait call ran its full 9 minutes.

## 0.9.12

- Make a fresh orchestrator wait for seats, panels and CI inside one bounded foreground call (an `until` loop over the seats' exit files, or `rev-mechanical.sh ci`, each returning within about 9 minutes) instead of ending its turn, in the Claude, Codex, Pi and Cursor skills. Every turn that ended to wait reached the parent session as its own "waiting on background work" notification, dozens of them over one 4-seat round of 10 minutes or more. The turn now ends only on a seat result or permanent seat failure, a finding or a phase that needs a decision, a completed review, or a genuine block, and `rev-mechanical.sh ci` exits 124 while the run is still going instead of holding `gh run watch` open.

- Count a read a Codex seat repeats inside one turn as one proof read in the post-run read audit, as the PreToolUse read gate already does. The batch limits counted calls, so a source packet run twice in one turn, an evidence index run three times, or a patch chunk or required segment repeated three times raised a fatal pacing code and refused the seat at once, instead of costing at most a repair turn; a live Luna attempt was refused on a 5.8 KB packet `cat` run four times in one turn, and Luna repeats a read in about one stage in four. A byte-identical repeat of a credited patch chunk is also no longer charged as a second read toward the 32 KiB turn limit while the turn stays within the paired-read limits, so a doubled chunk no longer voids the first read and spends a repair turn. Two different packets, chunks or segments in one turn still exceed the limits.

- Count a Claude seat's Grep result by the lines or files it shows when the CLI reports `appliedLimit`, instead of the pre-limit `totalLines` or `totalFiles`. A seat that obeyed the prompt's `head_limit` of 80 or less was stopped with `discovery-output-too-large` whenever its pattern matched more than 80 lines anywhere, ending its stream as `hook_stopped` with no reason in the seat log; the post-run audit already counted only the visible lines. 4 of 11 recorded Sonnet streams were lost this way. A visible result over 80, a truncated marker and a response without `appliedLimit` still stop the seat, and a non-integer or negative `appliedLimit` is an unsupported hook response.

- Keep a Codex seat reviewing when its command ran nothing because a pipeline stage was mistyped, such as `rg ... | head-80`: the shell exited 127 with one `command not found` line naming that word, and the command is still read-only with the word replaced by `true`. The read audit and the review-turn refusal skip such a call, which earns no read credit, instead of failing the seat's assignment for it. A command that ran, a second command, a first pipeline word such as `node`, or a not-found line naming another word stays refused. A mistyped limiter cost a Luna seat 23.6M input tokens when its attempt was replaced.

- Send a Claude seat back when its finding cites a source range no packet, patch chunk or read covers, instead of letting it submit and fail the post-run audit. The stop gate now lists the cited lines as an original-source item to read with a bounded Read (offset and limit), or the finding to drop, within its existing three blocks and no-progress guard; its message no longer tells a seat to read original source completely with no offset or limit.

- Name why a seat failed in its log: a seat whose bounded-read audit rejects it now logs `bounded-read audit violations: <codes>` (sorted, unique) before the replacement line, and a Claude seat whose result carries a `terminal_reason` other than `completed`, such as `hook_stopped`, ends its summary with `terminal_reason=<value>`. Both were computed but only in the audit JSON and the raw stream, so a failed seat needed manual forensics; no exit code or existing log sentence changes.

## 0.9.11

- Keep a Codex seat reviewing when it returns ready while the read audit, replayed over its stream so far with no findings, still lacks a read that a later turn can supply: a plan cluster source or sibling search, the required original-source read or target, or the evidence navigation index. The next turn names each uncredited location or exact search command and the seat log says why the review continues, within the same review-turn count and repository-call allowance; once those are used up, the findings turn reports an incomplete proof and the post-run audit judges the stream. A stream the audit would reject whatever is read next finalizes at once. This replaces the check of the required post-index target alone, which let a plan seat whose 17 site reads fell in one review turn over 32 KiB finalize and fail its audit instead of reading them again.

- Measure a Codex review turn's 32 KiB as the read audit does, over the commands that succeeded only. The audit sets a failed command, such as a failing test run, apart from its turn, so its output no longer voids the reads beside it or counts in the turn's reported KiB; a command that exits 0 but reports a failed status earns no read credit in the adapter either, as in the audit. A failing 57 KB `yarn test` injected into a recorded Luna review turn made the adapter void two reads the audit credits.

- Let a Codex review turn that returns more than 32 KiB continue instead of failing the seat, as the read audit treats it: the audit credits none of that turn's reads or searches and only advises on it. The seat log and the next turn's prompt name the turn and the ranges it read, and the findings turn lists every range the review read only in such a turn or by a command the audit flags. 14 of the 48 review-turn failures in the recorded Luna streams were over 32 KiB.

- Let a Codex review turn that runs more command calls than its per-turn limit (6 for Luna, 2 for other models) continue instead of failing the seat. The read audit has no per-turn call rule, so the limit now only paces the seat: the seat log records the overrun and the next turn's prompt names it. Of the 48 review-turn failures in 154 recorded Luna attempt streams, 34 were turns over only this limit that the audit's own rules accept, among them both attempts of one seat. The assignment's repository-call allowance, no tools once it is used up, the review-turn count and a findings turn without tools stay hard limits on what a seat spends; a turn past the allowance now fails as "review turn exceeded the assignment's repository-call allowance".

- Show a Codex seat, in every review turn after the first, how many command calls and KiB of output its previous turn used against the turn's caps, and in every review turn how many of the assignment's repository tool calls it has used and how many remain. Codex shows a seat no tool-call counter, and in 34 of the 35 Luna turns refused for their call count that were checked, the seat ran its calls one at a time, seeing each output before choosing the next.

- State a Codex seat's bounded review-turn rules before its assignment in the first review turn, as the rules that govern the assignment's repository-call plan and what each turn returns, and in every review turn count searches toward the per-turn command cap, plan one command under a cap above two, run no program the read-only policy refuses (an interpreter, `make`, bare `tsc`, a `yarn`, `npm` or `pnpm` script not named test, tests, lint, typecheck, type-check, check, tsc, types, coverage or spec, alone or before a `:`, which refuses `yarn ts` and `yarn jest`, an `npx` tool other than `jest`, `vitest run`, `tsc --noEmit`, `eslint`, `mocha` or `prettier --check`, or a runner given `--fix`, `--write` or `-u`), with the script names taken from the policy itself, count a permitted test command toward the turn's caps like any read, and keep the space in `| head -80`. Luna seats most often overshot the cap by exactly one (28 of 39 refusals), counted only their source reads against it, made 25 of their 48 review-turn refusals in the first review turn, and ran `node --test`, `yarn ts` or `head-80` in four attempts.

- Stop a Codex seat at the review turn that runs a command the read audit rejects, such as a program the read-only policy refuses (`node --test`, `yarn ts`, or `head-80` without its space) or a path outside the review's scope, name the audit's code in the seat log, and audit the stream as it stands, so the seat fails its read audit and its assignment is replaced on another seat, never retried. The audit rejects such a stream whatever the seat reads next; three Luna seats that ran one kept reviewing for 3 to 12 more turns and 0.9M to 6.8M more input tokens before their audit failed. A command the audit only advises on still continues, as does any command in a review without an evidence manifest, whose result the seat keeps whatever its audit finds.

## 0.9.10

- Validate a seat's evidence manifest once per attempt for the read audit's in-run replays, the Claude stop gate and each Codex slow prepared-evidence step, instead of on every replay. The seat validates it in the background from launch, and a replay reuses that result only while every file the validation opened and every directory it listed is unchanged. On a 637 KB patch the stop gate took more than its 300 s hook timeout, so the CLI accepted the result unchecked; it now takes about a second, and a Codex slow step takes about 1 to 3 s instead of about a minute. The post-run audit still validates in full.
- Answer a Claude seat's stop gate within 90% of its 300 s hook timeout. A replay still running then allows the StructuredOutput call or Stop unchecked, as the CLI's timeout did, and the seat log now says so instead of the gate timing out silently.
- Read evidence blobs through one long-lived `git cat-file --batch` per repository view instead of one `git cat-file` process per blob. Validating the evidence of a 637 KB patch started about 22,000 of them and took about 460 s; that validation now takes about 150 s, in every audit and in preparation. Any answer other than a blob still goes to the one-shot read, so a missing or non-blob object fails as before.
- Answer a repeated `ls-tree` or `cat-file blob` of an object named by hash once per process, across repository views, and send `cat-file blob` through the batch reader. The read audit's required-source lookups ran two git processes per range on every assessment pass; a Codex slow prepared-evidence step that rejected its stream took about 8 s and now takes about 2 s.

## 0.9.9

- Prove a required source range whose snapshot lines all lie in the new side of the seat's own assigned patch hunks by those patch lines, and prepare no source segments for it. The prompt lists it as a patch-proven range with the patch lines that hold it, and the read audit credits the range, and a finding citing it, only once the seat's exact reads of the patch chunks or windows holding those lines are credited; the manifest validators recompute that coverage byte for byte from the assigned patch. A range with any line outside the hunks keeps all its segments. This applies to every adapter; on the 637 KB C7 review it removes 8 to 61 ranges and 31-316 KB of segments per Luna seat.
- Print each required source range once in a seat prompt, in its evidence section, instead of repeating it in the numbered required-reads list, for every adapter. A Codex seat's first review turn reads a copy of its assignment prompt without the tree, blob and content SHA-256 values on its evidence lines, which it never checks; the read audit and the stage plan keep reading the receipted prompt file, and the context capacity check projects the copy the seat reads. On the C7 Luna seats the prompt a seat reads shrinks by 53-65% of its projected tokens.
- Run a Codex seat whose projected context is over 55% of its model's usable default window, but within 55% of the usable share of the larger `max_context_window` in the model's Codex cache row, at that larger window: every `codex exec` of the seat passes `-c model_context_window=<max>`, and the seat log names the window and the projection. Setting `REVIEW_COUNCIL_CODEX_MAX_CONTEXT_WINDOW` to `0`, or to any other non-empty value except `1`, keeps the refusal, and a seat whose evidence the larger window cannot hold either still refuses before any model call. On the C7 review a gpt-6-luna specialist seat ran this way and passed its read audit on the first attempt: Codex 0.170.0 applied an 828,400-token effective window, 63 requests went past the 272,000-token default to about 423K tokens with no error or compaction, and the seat used 43.7M input tokens, 97% of them cached.
- Keep 20 unchanged lines inside the Cursor SDK qualification probe's required source range, so a patch-proven range never replaces the required segment reads the probe qualifies through the real reader.

## 0.9.8

- Refuse a Codex seat before its first model call when its prepared evidence, their read turns and its assignment prompt are projected to fill more than 55% of the usable context window its model's row in the Codex model cache gives. Codex compacts an overflowing thread without a stream event, so the read audit could pass a seat that had lost evidence. The seat log names the projected and allowed tokens, and the refusal is a recorded seat failure, so the assignment is replaced as after any other. A model the cache does not list, or lists without a valid window, launches as before with one log line saying its capacity is unknown.
- Stage a Codex seat's required source segments one per turn. In a pair, reading ahead into the next segment made three proof reads in one turn, which the audit never accepts; read alone, a skipped segment gets a repair turn and a read-ahead of exactly the next segment is kept. Seats take one more prepared-evidence turn per former pair.
- Treat a lone repeated required source segment in a Codex seat's stream as an audit advisory, as for Claude seats, so the seat continues instead of failing; this replaces the 0.9.7 rule that such a repeat fails the seat at once. The repeat still earns no credit and no proof-read count, and its bytes still count toward the turn's output limits, so three new proof reads in one turn, or a repeat that takes a paired turn past 32 KiB, still fail the audit.

## 0.9.7

- Write a Codex seat adapter's own refusal, such as an exceeded review-turn budget or a prepared-evidence failure, to the seat log as well as to stderr, so the session can name why the seat failed. Those lines never classify a seat as signed out or out of quota.
- Repair a Codex seat's prepared-evidence read stage instead of failing the seat when a turn does not run exactly its listed reads. The adapter replays the post-run read audit over the stream so far: a read the audit has not credited, such as one the turn skipped, gets a repair turn that reads only it, and a read the audit already credited is not asked for again. A shape the audit accepts, such as a repeated evidence index or a stray command, continues, and a stream it can no longer accept, such as a repeated required source segment, fails the seat at once with the audit's codes. A stage gets at most one more repair turn than it has reads, and an attempt a tenth of its stage count, at least four.
- Stage a Codex seat's prepared patch chunks one per turn unless the pair, read twice, still fits the audit's 32 KiB turn output. A repeated read in a pair of typical 20 KiB or larger chunks voided its turn and could never pass the audit; read alone, a repeated chunk gets a repair turn and a read-ahead chunk is kept. Large patches take one more prepared-evidence turn per former pair.
- Repair a fix-plan gate Codex seat's prepared-evidence stages as other seats' are. The stage replay no longer refuses a plan seat for the cluster searches and sources its review turns read after every stage, or for its first-call contract while the stream has no call yet, so an empty first stage, a read-ahead patch chunk or a repeated evidence index continues as the post-run audit allows.

## 0.9.6

- Refuse a Claude seat's partial Read or Grep of a patch chunk, source packet or required source segment when it is made, naming the whole-file read the audit needs.
- Send a Claude seat back, at most three times per attempt, when the audit of the result it submits with StructuredOutput, or of its stop, would fail only for required reads it can still make, listing the next ones in protocol order. A required original-source read is listed by a file the current tree holds. A finding that cites evidence the seat has not read yet counts as such a gap. An INCOMPLETE PROOF result is never sent back. The post-run audit is unchanged.
- Refuse a Claude seat's required read that the audit cannot credit in order when it is made: a patch chunk or required source segment ahead of an unread one, or an ordered proof read past the per-turn batch limit. A repeated read of a credited chunk or segment, which the audit only advises on, is refused only beside more than two required segment reads in one turn, where the audit rejects it. The denial names the next required read. A per-attempt state file, started empty at each launch and fed by PostToolUse from the delivered output, records the credited reads, and a read the audit voids because its finished turn returned more than 32 KiB counts as unread, as it does in the audit. Without the state file the call is allowed and the audit decides.
- Leave a Read or Grep that the read hook blocked out of the audit when the claude CLI reports the block without `tool_result_meta`, as 2.1.121 does, so a seat that corrects itself after a denial is not failed for it. A call that ran still counts.
- Run each Claude seat on the claude binary that preflight recorded in the roster, and refuse a CLI older than 2.1.328, the oldest the read gates are verified on, naming its version and path. Each seat log records the `claude_code_version` and model that actually ran, and the PR review names that model for a `claude` seat.

## 0.9.5

- Guide Codex reviewers to use smaller source-read batches within the existing turn, aggregate read and evidence limits.

## 0.9.4

- Set new HIGH reviews to two Sol seats and two Opus seats across hosts. ECO, explicit per-review overrides and initialized frozen rosters remain unchanged.
- Account for every required repeated seat during HIGH availability substitution, while preserving explicit exclusions and legacy mixed-family HIGH configurations.

## 0.9.3

- Show one visible space between the Council footer icon and label, using explicit emoji presentation to keep terminal cell width consistent.
- Test the actual Pi footer renderer in addition to raw status output and same-process hot reload.

## 0.9.2

- Make Pi `/reload` pick up Council upgrades without restarting the process by loading the extension through Pi's transformed TypeScript path instead of cached native ESM.
- Verify same-path, same-process upgrades with the real Pi loader, alongside existing command and package discovery checks.

## 0.9.1

- Add `/council` as the primary Pi review command, retaining `/rev` as an alias.
- Show an independent Council footer and select ECO (four Luna) or HIGH (Opus, Sol, Sonnet and Luna) with `/council eco` and `/council high`, without requiring Ponytail.
- Persist the panel selection per session and apply it to new command, conversational and direct-skill reviews while preserving explicit overrides and frozen review rosters.

## 0.9.0

- Add native Pi `/rev` with one-line Git package installation, setup diagnostics and a host-bound workflow that cannot be shadowed by shared Codex skills.
- Keep Pi reviewer and workhorse calls on explicit external transports, preserve review evidence and recovery rules, and support Pi phase resumption without requiring a subagent extension.
- Validate Pi host contracts, generated workflow drift and real package command discovery in CI. Pi stack hosting is not included.

## 0.8.15

- Recover exit-3 provider failures and explicitly recorded same-provider cancellations through the replacement chain while keeping exit 4 on quota fallback.

## 0.8.14

- Allow Luna Codex review turns to use up to six command executions while keeping other models at two and preserving aggregate read, output, scope, ordering, proof, and seat-attempt limits.

## 0.8.13

- Accept validated root-relative plan locations and prefer exact root paths when nested files share their basename, while preserving path traversal and ambiguous-basename refusals.

## 0.8.12

- Keep reviewer seats pending until launch evidence exists, report dead CLI launches as interrupted, and close reservations after catchable cancellation.
- Publish first attempt records atomically, pair launch status with its marker timestamp, and wait for Agent launch exits before PR progression.
- Bind Codex command IDs to explicit turns and keep prepared proof batches under the audited output-byte ceiling.
- Clarify per-turn call and aggregate read limits, support bounded patch-window reads, and guide narrow source searches.
- Skip shell-only plan evidence reconstruction for native hooks and bound contract replay concurrency to its selected worker limit.
- Register numbered fresh plan generations and bind replacement children to their exact root, with the newest generation required by the fix gate.
- Recover token-bound terminal completion records before a permitted exact reviewer retry.

## 0.8.11

- Give Luna model seats six times the aggregate repository-read budget while preserving source scope, proof order, per-read bounds, and response-size limits.
- Run Codex custom reviews through bounded resumable turns with or without prepared evidence, and verify the exact required post-index source range before findings can be finalized.
- Difference Codex's cumulative thread-usage snapshots across resumed turns and disclose resets instead of double-counting earlier work.
- Preserve legacy Codex input/output usage while marking uncached input unknown when cache counters are absent.

## 0.8.10

- Let Codex make up to two separate, ordered proof reads in one completed turn while retaining independent artifact checks, the single-packet limit, and existing size caps.
- Pair reads only when each successful command output arrives within the same completed Codex turn as its call.

- Bind prepared plan search output to each assigned cluster so identical search results remain valid, while retaining unambiguous historical prompt bindings.
- Add explicit controller-owned PR generation progression with immutable source and predecessor bindings.

## 0.8.9

- Memoize canonical source-context reconstruction within a prepare pass while rechecking source bytes and validation inputs on every visit.

## 0.8.8

- Reject unfinished mandatory review generations with immutable evidence bindings, one-seat recovery and preserved receipt history.
- Retry publication advances the coverage head when it still names the successor's predecessor, while preserving a head already moved to a newer panel.

## 0.8.7

- Give source-required seats without prepared context four extra calls while keeping required reads within 16 calls and preserving the four-call refutation reserve; render their assigned source boundary and separate complete Codex patch-chunk reads from line-window guidance.

## 0.8.6

- Keep the navigation index within its 16 KiB byte limit while retaining complete omission metadata and limitations.

## 0.8.5

- Give Codex reviewers safe fixed-string search guidance so malformed mixed-quote commands do not invalidate otherwise complete read audits.

## 0.8.4

- Put evidence-index reads in the required order and use prepared source-context packet lines as proof for covered plan sites, avoiding redundant post-index reads.

## 0.8.3

- Bind reviewer launches and read audits to the repository root frozen in the session scope, even when the caller starts elsewhere.

## 0.8.2

- Treat unavailable optional test tooling, dependencies, caches, or permissions as unverified runtime validation while keeping required review proof binding (#77).

## 0.8.1

- Keep deleted declarations from resolving live references, require the exact assigned plan-search command for sentinel proof, and reject invalid path segments in explicit PR repositories.
- Report replacement eligibility only after confirming the parent assignment has a terminal failure.
- Repair the 0.8.0 CI fixtures for bounded plan reads, repository-call accounting, and the split proof-preparation job.

## 0.8.0

- Live status lines narrate phase progress, reviewer activity, recorded P0-P2 findings, and fixes. The Codex watcher stays attached until the review reaches a terminal phase.
- PR-scoped reviews pin the GitHub repository, number, head, and base at preflight. Rendering and evidence preparation reject live identity drift before creating a target or evidence snapshot.
- Failed review assignments can continue through the configured replacement chain with each child bound to its failed parent, preserving sibling results and selecting only the terminal valid result.

## 0.7.14

- Retain assigned component ownership when promoting boundary caller and test proofs, so routed specialists can prepare their complete evidence without inventing ownership from a caller path.

## 0.7.13

- Resolve Rust module declarations, explicit paths and integration crate roots without inventing alternate files or treating comments as declarations.
- Deliver complete code proofs through exact audited source segments, preserving historical blobs and ambiguous candidates within unchanged read limits.
- Accept bounded search pipelines without applying source-window limits to their result limiters. Retain deleted import callers and TypeScript declaration-file evidence.

## 0.7.12

- Bound Codex patch and repository reads to 40 lines, keep responses under a 24 KiB target, and align capacity estimates and audits with those limits.
- Expand cross-file proof through TypeScript default imports and comment-aware Rust grouped imports, with unresolved import paths counted as proof obligations.
- Quote compiler-rendered plan searches and reject shell expansion before granting their overflow-sentinel proof; limit reviewer-composed searches to 80 results.

## 0.7.11

- Plan replacement retries can continue through the configured model chain while remaining bound to the original failed assignment. Fix-plan edits require fresh prepared evidence, and every original plan seat must have a valid current-hash result before code changes begin.
- Prepared plan prompts show the estimated workload and any provider hard limit. Codex source-proof instructions now make clear that each shell call may contain only one source-producing pipeline.
- Council repository changes use one independent normal reviewer. Review Council does not review its own repository, plugin, skills, scripts, or release artifacts.

## 0.7.10

- Each failed panel assignment can receive one separately bound replacement, with unique child labels for additional failures. A panel no longer has a replacement-wide cap, and valid sibling results stay selected.
- Per-review escalation overrides can send a failed family directly to a selected higher family, such as Luna to Sol. An unavailable override fails explicitly instead of silently selecting another family.
- Canonical PR review reports now list the orchestrator model immediately after the panel models.

## 0.7.9

- Code-review preparation counts edited-test assertions, changed consumers, and sibling tests that are not already in a source packet against the frozen post-index read budget, including when source packets are off. A scope whose proof reads exceed that budget is refused before launch, so a seat is not sent into an incomplete proof. The non-certifying diagnostic names path-scope partitions that each fit. The read limit is unchanged. That refusal is not a legacy rerender and not a provider-seat retry.
- A source line that cannot fit in one bounded segment is left out of the code-review source packet. Preparation no longer aborts that panel, and the seat is not required to open the line. Plan preparation still refuses an unsplittable plan site.

## 0.7.8

- Plan preparation names the read limit, the calculated count, the mandatory windows, and the selected target when repository capacity is exceeded, and keeps that breakdown in a non-certifying `prepare-diagnostic-<label>.json`. Stderr stage lines identify snapshot, plan-search, prior-coverage, source-context, and capacity. `REV_PREPARE_TIMEOUT` (default 1200 seconds) ends a stuck prepare with that diagnostic. Promotion counts the current-source target in the same budget as the final capacity check. The read limit and coverage requirements are unchanged. A capacity refusal or a prepare timeout is not retried as a provider-seat failure.

## 0.7.7

- The usage report prints `seat_yield` after each panel: runs, usable results, audit-invalid results, incomplete proofs, and failure codes by model.
- An evidence prompt lists the required patch, packet, and source reads, in order, before the rules. Searches stay at 80 lines; a longer result is narrowed and read as the next page.
- When every finding in an audit-invalid result cites a source range the seat actually read, that result is kept. The audit records `citation_reaudit` and the missed protocol checks stay visible as advisories.

## 0.7.6

- The injected rev skill is a short core. Discovery, triage, plan, fix, verification, and publish load from phase files only when that phase runs. Seat coverage, audits, and receipts are unchanged.
- A loop starts from `$S/state.json` via `rev-brief.py`, not from the parent conversation. Render, publish, CI watch, and close-out are one `rev-mechanical.sh` call. `host_mechanical_model` names a cheaper model for those phases.
- The 10-minute status wake is off unless `status_tick` is true. The host wakes on a phase change, a seat failure, or a terminal result.
- A whole-file `Read` with no offset is audited from line 1. The read auditor no longer raises `StopIteration` and drops a finished seat.
- Binary diffs are a path, size, and sha256 pointer in the seat patch. The binary body is not carried into patch chunks. A seat that needs the bytes reads the path.
- A path scope still refuses findings outside it. A seat may read other repository files for context, and those reads stay in the audit.

## 0.7.5

- The default writer on every host is `grok-4.7-xhigh` through the Cursor agent CLI, including reviews started from Codex or Claude Code. The workhorse writes every fix plan. The orchestrator implements a local cluster: one file, at most 3 sites, and no new mechanism, realm, or public contract. The writer implements every other cluster. If `grok-4.7-xhigh` is missing, not signed in, or out of credits, the writer falls through Luna, Sonnet, Sol, then Opus. Exit 4 advances immediately. A raw Cursor exit 4 that is not a credit or auth failure stays an ordinary retry. Review seats are unchanged.
- The orchestrator never stops to ask. An incomplete panel is retried once on the next higher enforced seat, Luna then Sonnet then Sol then Opus. If that seat fails, the orchestrator finishes the assignment in the spirit of its lens and records the decision. That coverage is not a certified seat.

## 0.7.4

- Normal mode is the default. On Cursor its panel is four Grok seats when the SDK
  can seat them, and four Luna seats otherwise. Off Cursor it is four Luna seats.
  `high effort` selects one Opus, one Sol, one Sonnet, and one Luna. Opus and Sol
  stand in for each other when one is unavailable, and Sonnet and Luna do the same.
  An explicit `4*luna` or `4*grok` overrides the preset. The session script writes
  that roster; later panels keep it, and the workhorse does not replace those seats.
- The normal workhorse chain is Luna, then Sonnet, then Sol, then Opus. On Cursor,
  Cursor Grok is tried before that chain. A workhorse that fails twice advances to
  the next family on the same chain. A review seat that fails twice is replaced by
  the next enforced family on that chain.

## 0.7.3

- Workhorse selection is Luna, then Sonnet, then Cursor Grok, on every host.
  A Claude session uses Luna when Luna is available.

## 0.7.2

- The session model orchestrates. OpenAI Luna, Anthropic Sonnet, and Cursor Grok
  (`cursor-grok-*`, only on the Cursor host) are the cheap workhorses. Whichever
  is available drafts the fix plan, reviews that plan, and implements it. Frontier
  seats still review the code. `plan_seats: "all"` stays on the core roster.

## 0.7.1

- Install the native Cursor package with one command. `install-cursor.sh`
  builds the bundle and replaces `~/.cursor/plugins/local/review-council`.
  A checkout is optional. Claude Code and Codex installs are unchanged.

## 0.7.0

- Add native Cursor rev and stack workflows with explicit host routing and
  self-contained packaging.
- Add opt-in Cursor-served Grok reviewers through the pinned local SDK, normal
  browser sign-in, exact xhigh selection and enforced bounded-source evidence.
  Existing default reviewers remain unchanged.
- Preserve full cumulative evidence for numeric code reviews and stack legs using
  SDK seats. SDK document reviews and incompatible opaque extras refuse before
  reviewer calls.
- Keep source and instruction-budget proof valid when verification paths are
  restored to their baseline (#48).

## 0.6.2

- Repository checks inherit existing CI routing, guarded local fallback and
  opt-in gates on both hosts and across stack legs. Manual-only workflows use
  explicit requests and record the tested revision instead of assuming a push
  starts CI.

## 0.6.1

- Discovery-seat replacements render with the correct phase and retain their
  canonical assignment instead of failing prompt preparation.
- Required reads for deleted and renamed files bind to the reviewed snapshot.
  Historical deletion lines remain context, and canonical validation preserves
  the existing evidence-read and bounded-work gates.

## 0.6.0

- An exit-0 result whose summary begins `INCOMPLETE PROOF` retires its assignment
  instead of sealing it or relaunching the same seat under the same label. Result
  validation and audit hashes use the same captured private-file bytes; prelaunch
  checks preserve legacy completion evidence. Existing replacement limits remain.
- Evidence-scoped prompts now describe overflowing searches and prefixed source
  reads as advisories that earn no proof credit for that call. Required evidence,
  citation checks, and hard audit failures still gate completion; legacy audit
  wording stays strict.
- Automatic production-caller proof skips unchanged generated files, including
  incidental source-map matches. Changed generated files, authoritative changed
  paths, and pinned dependency evidence retain their existing requirements.

## 0.5.10

- `codex_models` takes one to four entries, and an entry may repeat: the model
  is seated once per entry, so four `latest-luna` entries seat `codex-luna`
  through `codex-luna-4`. Two different selectors that resolve to one model
  still refuse, and a pin cannot seat a model more often than the list names it.
- A stack push completes under Git 2.56, which records a push to a configured
  remote's URL in that remote's tracking ref itself. Before, the stack's own
  record of the push refused the ref Git had already moved and the leg failed.

## 0.5.9

- `latest-sol` and `latest-luna` follow the Codex binary that launches seats.
  A shared model cache whose `client_version` differs from `codex --version` is
  refreshed with that binary, or the run stops with a retryable error naming
  both versions. A missing configured family stays a blocker.

## 0.5.8

- The default council is the newest visible Sol, the newest visible Luna, Opus,
  and Sonnet, all at `xhigh`. An omitted config resolves `latest-sol` and
  `latest-luna`. An explicit `codex_models` list stays a strict roster, and an
  explicit `codex_effort` of `max` still selects `max`.

## 0.5.7

- OpenAI review models support `latest-sol` and `latest-luna` selectors with an
  explicit `codex_effort`. Each run resolves the provider catalog once, freezes
  exact model and effort identities, and refuses unavailable configurations.
- CLI reviewers use compact read-only startup instructions. Local contract checks
  precede provider probes, and phase context and status remain provider-free.
- An unchanged final red-team panel can also satisfy verification when a current
  enforced receipt covers every assignment. Any subsequent fix requires fresh
  verification; native Agent receipts retain separate verification.
- Usage accounting preserves cached input, reasoning within output, failed attempts
  and unknown charges. Reusable cost, timing and quality benchmarks include paired
  faulty and clean multi-file cases, executable truth and held-out transfer tests.
- Complete bounded evidence-index reads are accepted. Ambiguous native compound
  source proofs are refused; exact standalone source reads remain supported.

## 0.5.6

- The advisory read audit of Agent seats runs only when `REV_UNENFORCED_AUDIT=1`. Every
  verify-panel, receipt and predecessor walk re-ran it for every Agent seat of every earlier round,
  and each audit it spawned walked its own panel's predecessors again, so the receipts of rounds 1-3
  ran 4, 28 and 148 audits. One review round on a loaded 10-core machine spent about 3.5 hours in
  that bookkeeping around 6 minutes of seat review, with 39 audits running at once and each ending
  in the 300-second timeout. Unset, each row records `would_pass: false` with the reason
  `advisory read audit is off` and nothing is spawned; the receipt keeps its keys, and nothing gated
  on the verdict before. Keep one setting for a whole session, since the receipt records the
  verdict.
- With the flag set, an audit is reused while nothing it reads has changed: the transcript, prompt
  and result bytes, the manifest hash, every argument of the audit command (adapter, root,
  dependency and session paths, as passed and resolved), the plugin's scripts and schema, and the
  Python version. A missing, stale or unreadable entry audits afresh, and the gate always judges the
  audit file itself, so an entry can skip an audit but never pass one. Five delta rounds now spawn
  four audits per receipt. The enforced gate for CLI seats is unchanged: it only validates the read
  audit written at seat time, about 3 ms a seat, so it has nothing worth caching.

## 0.5.5

- A delta verification panel is no longer refused with `component routing is not canonical` when
  one component's first file sits inside another component's boundary, as it does for a test that
  imports two modules or a shared mock. The offline check rebuilt each component's prior owners
  from a finding placed on every component's first file, which handed a neighbour owners its real
  findings never gave it. It now re-derives routing from the owners the manifest records, and those
  owners are still checked against the predecessor's findings whenever validation is not offline.
  Four wallet reviews hit it at their final verification: three ran that panel uncertified, and one
  waited for this fix.

## 0.5.4

- Review commits are no longer squashed. Each fix (one finding cluster) is its own commit, and its
  subject names the finding IDs it closes, for example `fix(rev): F-012, F-019 re-check hold
  ownership after every parking await`, never the round. The rev skill drops the `rev-squash.sh`
  step after the loop, the Codex copy drops the authorized squash, and the stack finisher now
  defaults to `NO_SQUASH=1` on Claude Code as it already did on Codex. `NO_SQUASH=0` is kept as a
  legacy opt-in that collapses each repository's run with `rev-squash.sh` and discards the mapping.
  The finding-to-commit mapping is the audit trail; a PR's own squash-merge still collapses the
  commits on the target branch. The Commit step now stages and commits each cluster on its own,
  the round record lists one SHA per fixed cluster, and finding IDs are unique within a session.

- Stack PR-review finalization kept rewriting every fix link to the pushed head, as if the fixes had
  been squashed. With unsquashed commits (the new default, and Codex's before it) a stack rendered
  under `NO_PUSH=1` and pushed later collapsed every fix row onto the tip commit. A fix link is now
  remapped only when its commit is no longer in the pushed head's history, which is what a squash
  does; otherwise it keeps its own SHA.

## 0.5.3

- The reviewer prompt now says that running an interpreter or an inline script (`node`, `python3`,
  `bash -c`, `eval`) fails the whole review, because the read-only policy refuses it. Test runners
  on existing files (`npx tsc --noEmit`, `cargo test`) are the only execution allowed. A claim that
  can only be settled by running new code stays a finding, marked unverified at runtime. It also
  says that a skipped, partial, repeated, or out-of-order patch chunk read fails the review. On
  web-sdk PR 418 both mistakes, one per codex seat, cost the final verification panel its
  security bundle: the seat's replacement ran `node -e` to test a TypeScript hypothesis.

## 0.5.2

- A seat's read audit now fails only on codes that mean the review cannot be shown complete, cannot
  be trusted as the seat's own work, or cannot be seen. Size codes (`tool-output-too-large`,
  `tool-turn-output-too-large`, `unbounded-read`, `unbounded-search`), codex source-batch conduct
  (`unsupported-source-batch`, `source-batch-lines-too-large`, `overlapping-source-batch`,
  `source-batch-output-mismatch`) and the four proof-batch pacing counts are advisories. Before,
  any one of them stopped the whole panel, forbade a retry and latched the session: on one 14-file
  pull request a single `rg ... | head -80` over minified `dist/` output did that to a seat whose
  review was otherwise complete.

- Softening a code can never make an incomplete review complete, because a call that raises any
  violation, fatal or advisory, now earns nothing: no source range, patch window or chunk, packet,
  required segment, evidence-index or plan-search proof, and so no citation. Calls in an oversized
  turn earn nothing either. An oversized output may not have reached the model in full, so its
  bytes in the transcript prove nothing. Two kinds of count revoke nothing: pacing counts, taken
  over reads that were each byte-proved on their own, and whole-transcript counts (read order,
  repository call count, a missing evidence index). A full Read of a document the prompt names earns its whole range.

- The read-only command policy now runs before every shape check, so a refused program such as a
  `python3` heredoc or `sed ...; python3 -c ...` always reports `unsupported-shell-command` and
  can never hide behind a batch or redirection code that is now an advisory. Every operand of a
  codex source batch is checked for scope and session artifacts first, so a sibling's prompt or
  result inside a batch is still `unnamed-session-artifact`.

- In a repository with a `Cargo.lock`, when `REV_DEPS_DIR` is unset, `rev-evidence.py prepare`
  builds a per-crate view, `$S/deps/<name>-<version>`, with one link per registry package the
  panel snapshot's `Cargo.lock` pins, and records it in the manifest. `rev-seat.sh` passes it to
  the read audit as `--deps`, and the prompt names it as the only place to read pinned dependency
  source. A lockfile edit gets a fresh view on the next panel; other cached versions of a crate stay
  `path-outside-scope`. A codex seat that listed and read its pinned crate in the cargo registry
  had failed with `path-outside-scope`.

- A hard audit failure no longer stops the panel or latches the session. `rev-attempt.py` refuses
  only a relaunch of the same label and seat (an invalid `read-audit.json` or an archived
  `audit-invalid.json`); the session and panel stop markers and the `stop` and `check` commands are
  gone. On the wallet C1 review, 8 hard failures had each forced a new session.

- An assignment without a valid result gets at most one replacement on another eligible seat:
  after its exact retry for an execution failure, immediately for a hard audit failure. This rule
  replaces coverage repair. `prepare <N>x --phase repair --assignment <executor>=<parent bundle>
  --parent-assignment <N>:<failed seat>` keys the child by the seat that runs it, and refuses the
  failed seat itself, an Agent seat, a parent with no recorded terminal failure (an archived
  `audit-invalid.json`, or an exact retry that also exited 1 or 2, which `rev-seat.sh` now records
  per launch) and a second replacement in the panel. The receipt reads the replacement's result,
  audit and findings under the executing seat. A failed plan seat is replaced by an ordinary
  one-seat `<N>px` plan panel, and `phase=fix` accepts `<N>p` or `<N>px`.

- A review-origin breaker. `rev-evidence.py review-origin <S> <N>` counts, from round `<N>`'s
  sealed receipt, the chosen citations on lines the review itself changed since its first
  receipt. `phase=fix` records the count and refuses once two rounds since the last
  `review_origin_ack=<N>` have a nonzero count, so the user decides whether to revert the review's
  own changes. `rev-state.sh <fallback> inherit-breaker <parent>` carries the window into a quota
  fallback session. On the wallet C1 review about 30 of 38 later findings were defects in the
  review's own fixes.

## 0.5.1

- A codex seat that reads the frozen snapshot through `git show <snapshot tree>:<path> | sed -n`
  (or `| head -n N`) no longer fails the bounded-read audit. The audit used to see no source
  range in that read, so a seat that read exactly its required target was rejected as having
  skipped it, and its findings as uncited. That read now earns a range, but only when its bytes
  match the frozen snapshot blob; the tree is taken from the evidence manifest, and a `git show`
  of the base commit, the base tree or any other revision is context that never earns a range or
  satisfies a citation. On macOS `/usr/bin/git` is an `xcrun` shim that, inside the codex
  sandbox, prints `xcodebuild` and `git: warning|error:` lines to stderr before git runs, and
  codex merges stderr into the output. Those leading lines are dropped for these reads alone,
  and every remaining byte must still match.

- Shell comments no longer decide how a command is audited. Seats had put a `# Question: ...` line
  on each call, as the prompt's "name the question first and record the window in the tool call"
  seemed to ask. The audit read the comment as a second command, so every such call was an
  unsupported source batch, and an apostrophe in the comment made it an unparseable shell shape.
  A comment still cannot hide a second command on its own line. The prompt now asks for the
  question in the reviewer's reasoning, not in the command. It also says that `head` limits lines,
  not bytes, so searches should stay off minified build output: a line-bounded `rg` over a
  `dist/` bundle returned about 1 MB and failed the output ceiling, a failure that is real and
  stays hard.

- On one 14-file pull request this cleared one of the two hard audit failures seen across six
  codex launches. The other was that 1 MB search.

## 0.5.0

- A fix plan now has to say which test fails without it, and the loop has to watch that happen.
  `Prediction` joins `Findings`, `Rule` and `Sites` as a required plan-cluster field, naming the
  test, the arm and the assertion or message that fails today. The Fix step then runs that test
  before the fix exists and records the observed failure line beside the prediction in
  `fix-plan.md`; a failure whose message does not match is a stop, not a note, because a test that
  fails for an unrelated reason proves nothing about the defect. Verify reads the prediction a
  second time, against the failure line `rev-mutate.sh` prints beside each pinned hunk. That
  comparison is yours to make: nothing in the tool reads a plan, so it surfaces what failed and
  stops there. The measurement behind this: over twelve fix-doing sessions, 262 of 591 findings
  were defects in the loop's own earlier fixes, and the single most common shape was a test
  asserting on the arm the fix touched rather than the arm the defect lived on. That test passes a
  mutation check and fails a red-first run, which is why both halves ship together rather than
  either alone.

- A plan's sites are now reconciled against its own search in both directions. The search already
  had to find every path the plan named; now every path the search finds must be fixed, or listed
  under `Excluded:` with a reason. Entries separate on `;` so a reason may contain a comma, a bare
  path with no reason is refused by name, and excluding a path the search never found is itself a
  refusal, so a typo cannot quietly reconcile a real hit. Reconciliation runs against every path
  the plan declares, including those in `Test`, `Tests` and `Regression`, so a cluster need not
  exclude its own test file. Incomplete-sites was the largest script-catchable class in the
  measurement, 73 of 262: a finding names one call site, the fix covers exactly that, and the next
  round finds the sibling. Covering eight of ten is no longer possible without writing down the two.

- `scripts/rev-mutate.sh` reverts each changed hunk on its own and checks whether any test notices,
  and the Verify step now runs it. A hunk whose revert leaves the suite green is unpinned: no test
  proves that line. It refuses while a panel is live, because seats read the live tree and a script
  that reverts hunks for seconds shows them a tree that is neither base nor fix. It proves each
  revert actually changed bytes before counting the verdict, since a mutation that silently fails
  to apply produces a green run indistinguishable from a real one. And it runs the command once
  before the loop and once on the restored tree afterwards: the first proves the command can pass
  at all, the second proves it still can, so a suite that was already red, a missing binary, a
  poisoned cache or a flake cannot make every hunk read as pinned.

- The fix-design gate no longer accepts a stale counter. It hung entirely off `open` being greater
  than zero, so a round whose counts still held the previous round's zeroes walked straight
  through; the stale case is exactly the one that short-circuited. `rev-state.sh` now stamps
  `open_stamp` when all three severities are written in one call, and refuses `phase=fix` when the
  counts predate the round's newest seat exit. Freshness is scoped to that round's own receipts,
  `r<N>-<seat>.exit` and `r<N>x-<seat>.exit`: a repair panel produces findings needing triage so
  its exits invalidate the counts, while a plan panel reviews a triage that already happened so
  its exits must not. A session with no seat exits is not stale.

### Upgrading

Three things now refuse where they previously passed. All fail closed and name their way out.

- An existing `fix-plan.md` has no `Prediction` field and will not parse. Add one per cluster.
- A plan manifest prepared by 0.4.8 fails validation, because `excluded` joins the cluster's
  structural key set. Re-run `prepare`.
- A session resumed across the upgrade refuses its first `phase=fix`, because it carries no
  `open_stamp`. Re-run triage and set `open.P0`, `open.P1` and `open.P2` in one call.

## 0.4.8

- Plan panels now run on an Agent-only roster instead of refusing. An Agent seat cannot supply the
  enforced read transcript, so such a panel is never certified - but the value of the fix-design
  gate is its schema-4 structure (per-cluster closure obligations, sibling-site search proofs,
  source shards), and that structure works on an Agent seat. Refusing meant a Claude-only Agent
  roster, which is what a degraded panel falls back to, got no plan gate at all unless the host was
  told to force one by hand. Preparation records the seats in `unenforced_seats`, validation skips
  only their read audit while still binding their result, exit and prompt hashes, and each receipt
  row carries `enforced`. The host picks a plan seat from the whole roster rather than only from
  CLI-backed rows. The list is DERIVED from the roster during manifest validation and compared
  against the declared one, so a hand-edited manifest cannot name a CLI seat and have its audit
  skipped, and the relaxation is scoped to the plan phase: an Agent seat reaching a code manifest
  still has to prove its reads.
- Republishes the 0.4.7 Stop guard under a new version. 0.4.7's manifest bump landed in the pull
  request BEFORE its fourteen review fixes, so `main` published version 0.4.7 twice: once with the
  original guard and once with the repaired one. `claude plugin update` compares version strings,
  so an install that picked up the first never receives the second. Anyone on 0.4.7 should update.

## 0.4.7

- Install a `Stop` hook that refuses to end a turn while a review session is mid-run. The
  recurring failure is stopping on a status summary with queue items left, so the hook reads the
  newest session's `state.json` and blocks while it is not `done`, naming the round, phase and
  open findings. It fails open in every ambiguous case - no session, a session untouched for six
  hours, unreadable state, no `python3`, or a counter it cannot persist - releases after three
  consecutive blocks, and allows a genuine wait where the round is parked on unanswered seats,
  every returned seat is triaged and the tree is clean. The consecutive-block counter is keyed per
  stopping session and the release is sticky: one shared counter was not a cap at all, because every
  allow path resets it, so any other session ending a turn zeroed the count of a session being
  blocked and it never reached the release - observed live, a session blocked four times against a
  cap of three. Resetting to zero on release also made the cap a toll rather than a release, costing
  three more blocked turns on every later stop. Session discovery is limited to directories owned by
  the current user, since /tmp is world-writable, and accepts a root override so tests can own the
  state they read instead of planting fixtures in the shared namespace. Session text never reaches a
  shell or JSON control channel: the state fields cross one per line rather than positionally,
  because a single space in an attacker-writable `phase` shifted every later field and made the cap
  unreachable, and responses are built with `json.dumps` rather than interpolated, so a crafted
  `phase` cannot inject a decision. A run can also end without reaching `done` - a stack leg is
  required to finish at `stack-ready` - so the terminal set is wider, and a receipt counts only as a
  non-empty regular file (matching `rev-state.sh`), so `touch report.md` cannot end a live review.
  The candidate list is capped after scoping rather than before, so out-of-scope sessions cannot
  push the live one out of it. A seat that FAILED counts as answered: `rev-seat.sh` writes `.exit`
  for every outcome and `.json` only on a valid result, so scoring "no result" as "still running"
  made the guard allow the stop, claiming every returned seat was triaged, at the exact moment the
  contract requires an immediate retry or a halt. A result sitting untriaged is outstanding work
  too. Receipts are matched with `lstat`, the call `rev-state.sh` itself uses, so a symlink is not
  a receipt in either place. State is untrusted in SHAPE as well as content: rev-state.sh stores a
  value that is not JSON as a bare string, so `seats=sol` arrived as a string whose every character
  read as an unanswered seat and produced a false "genuine wait" during a live panel; a seats list
  the hook cannot parse is now never a wait. Plan and repair panels park on seats with the same
  receipt shape, so they count as waits too. The candidate cap keeps the newest sessions rather than
  whatever order the filesystem returned, and a `git status` that fails is no longer read as a clean
  tree. It is scoped to the stopping session's
  working tree: review sessions share a `/tmp` namespace, so an unscoped guard blocks every
  concurrent session on the machine for as long as one review is open anywhere, which was observed
  live. A review whose `scope.env` cannot be read still blocks, since dropping it would disarm the
  guard. The stdin read is bounded, so a missing or never-closed payload cannot hang the hook to
  its timeout. Hosts that already installed the guard by hand should remove their personal `Stop`
  entry, or it runs twice against two counters.

## 0.4.6

- Tell a plan seat which cluster source windows it must open. Preparation already bounds the cited plan rows a seat opens by hand to at most `MANDATORY_REPOSITORY_READ_LIMIT` merged windows, but the prompt listed only the cited rows, so a seat had to derive the window set itself; two plan panels on a 112-file review each stopped a few windows short and failed the audit with `missing-plan-cluster-source` after a full paid run. The seat packet now publishes `mandatory_source_windows`, the plan prompt renders one `Mandatory cluster source window: <path>:<start>-<end>` line per window, and the auditor binds those lines so a prompt cannot drop or duplicate one. Manifest validation checks the rows for shape, scope, line bounds, the window limit, and that they still close the plan, so a stale list fails preparation instead of a panel. The field is optional, so manifests written before it still validate, and a plan panel prepared with source context disabled publishes the same list.

## 0.4.5

- Seat Claude Code's Opus and Sonnet rows on the `claude` CLI adapter when the CLI is signed in, so plan panels and evidence-mode code panels run from a Claude Code host. `claude_adapter` (`auto`, `cli`, `agent`; env `REVIEW_COUNCIL_CLAUDE_ADAPTER`) controls the choice, and `agent` keeps the previous roster byte for byte. Padding falls back to Agent seats when the CLI is unusable, and `roster.json` records why `auto` fell back. Every nested `claude -p` (seat, probe, or stack leg) drops the parent session's identity variables and keeps auth and provider variables.
- Resolve ripgrep once for plan searches: `REV_RG`, then `PATH`, then Claude Code's embedded ripgrep, else `ripgrep binary not found on PATH; set REV_RG to a ripgrep executable`. The session input lock no longer relabels errors raised inside it.
- Make the plan panel one plan-completeness seat by default (`plan_seats: "all"` restores four lenses), run it after triage and before any edit, and refuse `rev-state.sh phase=fix` while P0-P2 findings are open until the plan panel completes or `findings.md` records `Plan panel r<N>p - SKIPPED: <reason>`. Plan preparation uses source context like code panels. A normal adaptive review now plans 9 launches, a large or high-risk one 17, and an important one 13.
- Plan preparation refuses only an assigned plan seat on the `agent` adapter, and `rev-state.sh` refuses a plan launch whose `seats` is not a JSON array of names.
- Read plan locations only from `Sites:` and the first token of a test field, so prose such as `600`, `client.sync`, `try/catch` and `onStage(a)/b` no longer fails preparation. Every plan refusal names the cluster, field and token and suggests the fix.
- Add a sibling-site completeness sentence to every verification prompt, including a repair seat that names the verification panel it covers with `--phase`, render a whole panel with `rev-prompt.sh --panel` and one manifest validation, and report per-seat render time in `rev-profile.py`.
- Stop listing the same git tree once per source-context row during evidence validation. On a 7,680-line synthetic change one seat's evidence render drops from 35.6 s to 0.72 s and `verify` from 33.4 s to 0.55 s.

## 0.4.4

- Document the bounded release lane: N-1 review from the signed 0.4.3 tag, the existing
  deterministic candidate gate, P0/P1-only repairs, and a two-generation cap without a
  separate release authority.
- Add rotating composite red-team emphasis to every code panel at zero extra provider calls, plus one pre-plan four-bundle adversarial panel for large, high-risk, important, or explicitly adversarial adaptive reviews, with explicit compatibility, recovery, security, and integration routing.
- Publish every completed PR-associated review as a `COMMENTED` GitHub review using the canonical badge, verdict tip, decisions, fixes, verified-sound, coverage, and footer structure. Rendering is deterministic from validated session JSON; the inspected body, open PR, and reviewed head are frozen for exact retries; reviews without an associated open PR skip without posting.
- Make GitHub publication part of the success receipt for normal and read-only code reviews. Preserve the rendered body and an exact retry command on every post-dispatch failure. Bind discovery and durable target state to an exact frozen GitHub remote repository set, a clean committed tree, the reviewed merge base, and the pushed head. Pin every CLI request to `github.com`, require GitHub object links with immutable commit identities, bind source links to the reviewed head, accept GitHub's explicit-port and SSH-over-HTTPS clone forms, and escape raw HTML outside balanced Markdown code spans. Create each review through the GitHub API with the frozen commit ID, serialize finalization and publication state, revalidate the head after review listing and POST confirmation, validate every paginated review item, and accept a moved base tip only when the merge base remains unchanged. No-push rendering makes no GitHub calls. Stack legs inherit no-push and no-squash settings, use a distinct joint completion receipt until publication, recover brief post-push head propagation, publish successful repositories when a sibling fails, validate the unchanged reviewed tree before push, push an immutable commit to a captured literal endpoint, prove the merge base before mapping reviewed-PR SHA links, preserve separate-PR fix links, attribute missing durable state to the failing phase, and derive retry finalization from durable review state.
- Treat closure or merge before the review POST, including during stack head propagation, as the exact no-open-PR skip. Persist every publication failure and exact retry command in the session; direct success clears it immediately, while stack success clears it only after final report promotion.
- Contain malformed session text inside the durable publication receipt boundary. Freeze the original semantic render separately from the published body, validate complete original and finalized stack states before both push and no-push completion, and let only real-push retries recover an interrupted body-before-target finalization.

## 0.4.3

- Make the host skill an explicit executable workflow contract in both the always-loaded Claude Code policy and the Claude and Codex skill bodies. Runs that omit an applicable step or an artifact required by their selected mode remain incomplete and cannot claim Review Council completion.
- Preserve substantively complete reviews when only evidence read order, repository call budget, output overflow, navigation-index omission, or duplicate completed patch and required-source reads fail. These conditions remain receipt advisories, while incomplete patch, required-source, citation, result, or transcript proof still fails closed.
- Stop the current panel after a hard evidence-audit failure instead of retrying the same prompt or widening into full-state repair. Preserve the rejected findings under a diagnostic filename, keep them outside receipt selection, block every seat under the failed label before another provider call, and direct the host to stop. Provider execution failures retain one exact seat-local retry, and receipt failures end the run before another reviewer launch.
- Render required original-source expansion only after the evidence index, with one deterministic qualifying target. Quota fallback now uses a fresh sibling session, refuses to overwrite an initialized session, verifies content-addressed source identity, and permits at most one full-panel restart.
- Keep source-context packets within the 16 KiB envelope observed across live reviewer transports while retaining 16 KiB required-source segments.

## 0.4.2

- Add opt-in quota fallback that temporarily maps unavailable Claude seats to Terra and unavailable OpenAI seats to Sonnet, restarts a quota-failed panel from the same frozen source, records every substitution in roster profiles, and retries the preferred roster on the next review. Persistent local attempt exhaustion has its own exit code and cannot be mistaken for provider quota.
- Compile proof, source, repository, and response obligations against provider call and turn capacity before launch. The optimized source packets and patch chunks are now the default, while explicit baseline settings remain available for comparable measurements.
- Publish installed plugin bundles with one atomic directory exchange, keep verifier state descriptor-relative outside reviewed source, constrain recursive evidence search to one documented form, keep Claude moving after compaction, and make the inline fix plan the sole plan artifact reviewers may open.
- Add fail-closed ordered `claude_models` rosters so Opus and Sonnet can run as distinct maximum-effort seats, while preserving `claude_seats` as the repeated-Opus compatibility setting.
- Retain valid reviewers when one code evidence seat fails. Retry the exact generation once, then bind a full-scope child generation to the failed parent assignment and seal one composite receipt without rerunning valid siblings. A persistent four-call budget survives wrapper restarts and refuses before changing prior artifacts.
- Route schema-4 plan specialists to receipt-relative fix deltas or cumulative cluster closures while one completeness seat retains full state. Compile each rendered task against its exact plan, scope, lens, manifest hash, and authorized artifacts before publication; name and audit one mandatory native first read; reserve capacity for the required result JSON; retain valid siblings on exact seat retries; and never broaden a plan specialist to legacy full scope. Agent plan rosters fail before publication because they cannot supply the enforced transcript.
- Replay preserved provider envelopes through the current auditor before paid self-host probes, classify unused read-only exploration separately from required-proof failures, probe independent providers concurrently, and fail malformed exact-roster configuration closed.
- Batch exact patch and required-source proof for Claude, narrow reviewer tool surfaces, inspect completed seats while siblings run, and schedule exact isolated shell tests longest first. The unified verifier freezes one tree, runs shell, Python, build, validator, and static gates once, and publishes a hash-bound receipt only after exact inventory and log reconciliation. Add a disabled-by-default Codex source-window batch with strict line, byte, path, overlap, and frozen-output checks for a single Sol canary. Provider-specific inline evidence remains gated on a clean held-out council run.
- Bind self-host replay to provider boundaries, local CLI versions, evidence inputs, and the ordered core roster. Claude accepts its exact terminal-newline rendering and omits only provider-confirmed nonexecuted Read or Grep calls, while neutral reviewer mode retains the read-only guards. Plan artifacts reject source-name collisions, finding ranges require a bound path, benchmark seats use their configured model and effort, and extras survive only a matching model probe.
- Replace Grok in every live roster, probe, launch, extra, status, example, and current-session contract with Terra while preserving historical transcript decoders and baseline labels. The exact configured council is Sol, Terra, Opus, and Sonnet at maximum effort.
- Reject reciprocal quota substitutions and keep unrelated provider failures subject to `min_labs`. Fail malformed evidence declarations closed, accept the documented 80-result plan-search boundary, enforce Claude's compiled turn cap, count code source and refutation turns, and promote adjacent omitted source ranges together when they jointly remove a mandatory read.
- Treat exact bound evidence artifacts as artifacts even when a session is inside the repository, and require every evidence-scoped transcript to read the complete byte-matching evidence index before repository expansion.

## 0.4.1

- Replace the fixed eight-round default with adaptive discovery, plan, and verification panels. A normal four-seat review plans 12 launches: four simplicity, four conditional plan, and four final verification launches. A large or high-risk review plans 16 by adding four risk-discovery launches. Explicit numeric rounds keep each host's legacy schedule and convergence rules.
- Compact reviewer prompts, remove repeated schemas and cumulative ledgers, inline immutable plans, warn on oversized context, and bound evidence collection. Gemini now receives the rendered prompt unchanged.
- Add `rev-profile.py` for completed, metered, and unmetered call counts, prompt size, provider usage, cost, and finding yield. Current sessions require schema-valid results with successful exit receipts; a valid versioned roster policy preserves exact hashed receiptless results from older sessions, while present invalid receipt metadata fails closed. Usage-bearing failed attempts remain metered. Retry streams are archived before each adapter attempt so usage is not overwritten.
- Add hashed review snapshots, dependency-component routing, finding ownership, immutable coverage receipts, later-round semantic deltas, single-seat routing for mechanical files, and deterministic navigation. Every seat proves bounded coverage of its assigned patch. Large safe patches use ordered hash-bound chunks only when they save at least 10% of proof reads; exact reconstruction, provider-visible bytes, and read order are audited. Literal source packets carry exact declarations, callers, tests, and gates; oversized bodies require tree-bound, byte-verified integration reads. Every evidence error restores full scope. The profiler separates projected words, provider usage, cache metrics, and patch proof activity.
- Narrow adaptive plan panels with an immutable all-cluster site and local-import closure for every specialist while retaining the full cumulative patch on the plan-completeness seat. Every seat sees the complete plan, runs each cluster's bounded repository-root sibling search, and proves its named source ranges. Search proof binds one `rg` or recursive `grep` engine and pattern rooted at literal `.`, requires 1-79 NUL-delimited, line-numbered path results that include each named site, and rejects engine substitutions, traversal filters, redirects, filename suppression, and producer errors. A non-persisting validator rejects stale or incomplete attempts without advancing code coverage; any failure reruns the whole plan panel at fresh full scope.
- Honor exact `codex_models`, `claude_seats`, and `min_labs` settings before probes and launches, require explicitly counted Claude seats to remain Opus, ignore stale pins on inactive extras, refuse incomplete explicit counts before padding, propagate retryable versus permanent status with one canonical reason, and cache repeated adapter-model probes. Invalid or configuration-impossible lab floors exit 6 before probes; satisfiable availability shortfalls remain retryable exit 5.

## 0.4.0

- Add a Codex plugin with native review and stack skills, a GitHub marketplace and curl installer, a guarded Claude CLI reviewer, provider-aware fallback panels, and Codex stack legs. Both plugins share the existing engine with separate skill and hook discovery. Detect integer-major Codex model names and respect `CODEX_HOME` for the model cache.

## 0.3.2

- Measured on the eight-case blind benchmark, the 0.3.0/0.3.1 defaults lost recall: the author's PR description in seat prompts cost more load-bearing rows than it gained (anchoring on the author's framing), and replacing one simplicity seat with the `clean-room` design seat lost rows outright. Round 1 is back to `simplicity` on every seat; `clean-room` stays available as an additional seat and `--pr` as an opt-in, neither a default. The eight-round plan and the benchmark tooling stay.

## 0.3.1

- The `clean-room` lens is dealt to the Claude seat (listed first in the round-1 lens list, so the dealing rule lands it on the last roster position) instead of the third seat; on the benchmark it had landed on the weakest seat.

## 0.3.0

- Round 1 is simplicity for the whole panel: three seats run the `simplicity` lens and one runs the new `clean-room` lens, which writes the smallest design for the named consumer before reading the diff and reports where the change exceeds it. Correctness lenses move to round 2; the minimum is eight rounds; the extra seats join in rounds 3 and 4. Measured on held-out PRs, one seat with the lens found about half of what four found together.
- Every prompt carries the author's PR description (`rev-prompt.sh --pr`, saved to `$S/pr.md` at setup), because proportionality is judged against the consumer the author names.
- `eval/`: the blind held-out benchmark - isolated single-lineage checkouts, all seats including a headless Claude seat, a ground-truth builder and a scorer that prints only a summary line - with lens and PR-description options.

## 0.2.2

- The `simplicity` lens is rewritten from a two-case held-out evaluation (`docs/simplicity-lens-eval-2026-09-06.md`): the burden of proof sits on each new mechanism; native engine or framework features over hand-rolled ones; proportionality to the named consumer; one value or one implementation means no parameter and no generic; migrations from schemas created on the same unreleased branch fold into the original; public surface follows the file's re-export convention; test axes, helpers and divergence tests must still have two sides; consistency with siblings is not a justification. Structural recall on the held-out cases went from 1/3 and 1/5 to 2/3 and 3/5 with no case-specific wording.
- `REV_SEAT_OFFLINE=1` at prompt-render time adds an offline paragraph to every seat prompt for blind evaluations: no network, no other checkout, no published versions of the repository's own packages, no whole-registry searches.

## 0.2.1

- Preflight no longer assumes the change was cut from `origin/HEAD`: the base is `--base <ref>` (or `REV_BASE_REF`), else the open PR's base via `gh`, else the nearest fork point among the default branch, `next`, `develop`, `dev` and `release`. A branch cut from a `next` line was previously reviewed with everything `next` carried past `main`. `scope.env` gains `REV_BASE_BRANCH`, the preflight line prints `base_branch=<name> (<how>)`, and HEAD sitting on the chosen base is refused like any shared branch.

## 0.2.0

- The fix-plan gate: triage now clusters accepted findings by root cause, and after round 1 (and any later round that accepts a P0/P1 or opens a new cluster) the orchestrator writes `fix-plan.md` - one rule per cluster with every site, branch, realm and doc copy enumerated by search, what it must not break, and the test that fails without it - and the same seats review the plan before any code is written. Fixes then land one cluster per commit with every listed site in it.
- `rev-prompt.sh --plan <file>` renders the plan-review prompt; four plan lenses (`plan-completeness`, `plan-soundness`, `plan-simplicity`, `plan-tests`) are dealt like any round's. Every seat's `suggested_fix` must now state the general rule and its sibling sites, not a patch for the cited line.
- A `simplicity` lens leads round 1: a checklist for shrinking the change by reuse - workarounds whose stated reason no longer holds on the pinned dependency, parameters every caller passes identically, forwarding-only wrappers, single-value test axes - accepted at triage only with the existing symbol named at a location and version; scope cuts are deferred to the author.
- Why: measured over 11 past runs, 56% of findings were fixes of an earlier round's fix (68% from round 5 on), 55% of them incomplete fixes. `docs/churn-analysis-2026-09-06.md` has the numbers and method.

## 0.1.3

- Stack: a blank or failing status script is reported on the status line (`(status unavailable - see status.err)`) and its stderr is kept, instead of an empty field; `idle` can no longer print negative when a file mtime runs a second ahead of the clock.

## 0.1.2

- Graceful degradation: a machine with fewer than three seats is no longer refused. The roster pads the panel up to three with Claude seats (`claude-1`, `claude-2`, … , each dealt its own lens) and marks itself `degraded` with a one-sentence reason, which the session banner, preflight's `WARNING` line and the report's `Degraded panel:` opener all carry. A Claude-Code-only machine can now use the plugin.
- `min_labs` (default 1) is the opt-in hard floor that brings the old refusal back: below it the roster exits 5 with `strict: <k> lab(s) available, min_labs=<N>` and preflight stops the run.
- `roster.json` gains `labs`, `padded` and `degraded` (plus `degradation` when degraded), and padded seats carry `"padded": true`.

## 0.1.1

- Installing through `install.sh` now turns on auto-update for the review-council marketplace, so new releases arrive on their own; `--no-auto-update` (or `REVIEW_COUNCIL_NO_AUTO_UPDATE=1`) opts out and leaves `settings.json` untouched.
- The plugin's version lives only in `plugins/review-council/.claude-plugin/plugin.json`; the marketplace entry no longer pins one, where it would silently have overridden the manifest.
- Opt-in update notice: with `check_updates: true` in the config, the session banner adds one line when a newer version is published. Off by default, cached for a day, and silent on any failure.

## 0.1.0

- Initial release: `/review-council:rev` multi-model review-and-fix loop and `/review-council:stack` cross-repo orchestrator, ported from the in-harness `rev` skill.
- Roster built at run time from whichever of the Codex, Grok, Gemini and Claude (Opus) seats are installed and signed in, instead of a hardcoded seat list.
- `SessionStart` hook injects the standing review policy and a one-line roster summary every session.
- Portable across macOS and Linux; shimmed unit test suite with no network access, run in CI on both platforms.
