# Prepare the fourth total Gemini runs in Morning

Give the user one pinned Colab link that collects one additional 200-case run each for Argon, Carbon and Neon. Reuse the completed seven-arm suite's notebook, Python collector, direct route and automatic repairs.

## Current State

2026-12-12 IST, Codex: implementation and offline validation complete; publishing the scoped source release next. Before edits, all local runtime source, notebook, original repeat configuration and shared admission tests matched published commit `7884e77a0cdf1ca5e57ef7b0d3bb062f25964df9` after line-ending normalization. No study calls were sent. The actual notebook collection cells passed synthetic concurrency, partial resume, automatic cap repair, private finalization and no-call replay. The existing five-suite regression passed 63 tests.

## Locked Facts

There are three counted runs for each model. Historical OpenRouter Argon is deprecated. The parent for this addition is `gemini_repeats_20261206_gemini_4_neon_direct_repeat_2`, whose promoted CSV used for completed Jev scoring has SHA-256 `1cde2a85f6d58bfc24be99ccb4509a8f56dc9ce54e8c6e31e09112534f58a137`. Runtime admission must validate its raw CSV, contract, journal and checkpoint before collection. The old Hydrogen/Neon backup requirement does not apply to this newer parent.

New IDs are `gemini_4_argon_direct_run_4`, `gemini_4_carbon_direct_run_4`, and `gemini_4_neon_direct_run_4`. Collect in that order, restarting cases at 1 for each arm and using two slots within the current arm. Argon and Carbon start at high; Neon starts at xhigh. Keep the existing prompt, images, 32,768 cap, native request format, reasoning extraction, two ordinary attempts, spaced automatic repairs, timeout/cap follow-ups, journal recovery and once-only private finalization. Preserve all historical IDs and folders; no retrospective naming migration.

## Do Not Revisit

No temporary code folders or worktrees, no benchmark image disclosure or paid requests for preparation, no source dataset changes, no manual lock deletion or retry-budget reset, no changes to the completed seven-arm config or frozen outputs. Leave unrelated dirty files alone. Codex Colab execution, if needed, must use hosted MCP, not the notebook browser. Offline mocked transport is sufficient for verifying this configuration-only extension; live route metadata remains checked by the existing launcher.

## Progress

- [x] 2026-12-12 IST, Codex: inspect canonical files and compare runtime code to the prior published release.
- [x] 2026-12-12 IST, Codex: added the scoped configuration, two-line admission extension, and three notebook setup/sequential-selection edits.
- [x] 2026-12-12 IST, Codex: verified payload equivalence and unchanged old seven-arm expansion. Actual notebook cells resumed a partially collected Argon, repaired synthetic Carbon from HIGH to MEDIUM through the existing automatic policy, retained all parent bytes and journal history, finalized once, then replayed with zero additional native calls. Synthetic peak concurrency was two. Existing shared admission, retry, reasoning, artifact and recovery suites passed 63 tests.
- [ ] Publish only scoped source files atop the known public commit, verify exact remote bytes and immutable Git reference, and return the Colab link.

## Surprises & Discoveries

2026-12-12 IST, Codex: incrementing old repeat counts would insert Argon into frozen intermediate parent chains. A separate three-arm batch is required. Explicitly named single arms avoid Argon's existing `_repeat_3` collision and confusing `_repeat_4` naming. Existing admission already supplies sequential chaining and retry scoping; allow a model without a repeat count to retain its explicit name within that same loop.

## Decision Log

2026-12-12 IST, Codex: user declined the naming migration and asked to proceed with the link. Preserve historical names, give all new arms `_run_4` IDs, and use one optional `sequential` batch flag. `repeat_arm_configs` defaults missing repeat count to one and retains the explicit model name when absent; old repeated templates expand exactly as before. Notebook orchestration remains the same except recognizing that flag and switching the two setup pins. Do not alter shared retry or provider machinery.

## Implementation and Validation

Add `configs/radle_collection_gemini_fourth_runs.json`, based on the old JSON. Replace the parent/run/release/repair IDs; remove `required_parent_backup`; copy each model template exactly except name and removal of `repeats`; add `sequential: true`. In `src/radle_collection_admission.py`, default count to one and use the original name when the model has no `repeats`. In `notebooks/RadLE_v1_5_Morning.ipynb`, change `REPO_REF`, `CONFIG_FILENAME` and the sequential-mode detection only. Update the corresponding setup-pin assertions and add focused tests in `tests/test_gemini_fourth_runs.py`.

Run `python -m unittest discover -s tests -p test_gemini_fourth_runs.py`, followed by shared admission, direct transport, retry, artifact, recovery and reasoning tests. Use synthetic native replies and an isolated output directory under `outputs/morning_gemini_fourth_smoke_20261212` for actual notebook cells 3 and 4. Keep fixture outputs as verification evidence, not as runnable code copies. Expected result: exactly three additional arms, two in-flight calls observed, inherited cells unchanged, a cap-triggered lower-effort retry through the existing policy, a resumed partial arm, a single new private manifest, and zero additional calls on completed replay.

Use the GitHub connector to construct a source-only commit descended from `7884e7`, then attach an immutable named release reference. Remote tree diff must contain only this task's config, admission/notebook edits, focused tests and plan. Verify remote blobs match local normalized bytes and that the pinned Colab URL responds before handoff. No local branch switch or staging of unrelated working-tree changes is necessary.

## Suggested Skills By Phase

Plan: execplan, manual. Notebook: jupyter-notebook and colab-github-drive-workflow, manual, retaining the current four cells. Offline validation: existing unittest and mocked transport, none. Hosted execution, only if needed: colab-headless-mcp, manual. Release: exact source hash verification, none.

## Revision Notes

2026-12-12 IST, Codex: initial plan; work in Local on `codex/radle-v2`, preserving its dirty tree. Publish a scoped descendant through the GitHub API rather than switching checkouts.

## Outcomes & Retrospective

The permanent smoke evidence is `outputs/morning_gemini_fourth_smoke_20261212/smoke_receipt.json`; sanitized output is `outputs/gemini_fourth_smoke_20261212.log`. It reports three new arms, 600 production pairs, three synthetic cases per arm, peak two concurrent requests, preserved parent/journal evidence, HIGH then MEDIUM automatic cap recovery, one private promotion and zero-call full replay. No live provider request was made. The fixture advances only its scheduler clock to exercise the existing spacing policy without waiting real minutes; production spacing remains unchanged. On Windows, tests must use extended-length paths for both artifact writing and fixture cleanup. Pending remote verification and handoff.
