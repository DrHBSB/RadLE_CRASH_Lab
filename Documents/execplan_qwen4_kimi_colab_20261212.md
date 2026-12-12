# Prepare Morning for Qwen4 and Kimi

This living plan follows C:/Users/thehb/.codex/PLANS.md.

## Purpose / Big Picture

Give the user a verified commit-pinned Colab using the existing four-cell Morning runner to collect only Qwen4 Max, Qwen4 35B A3B and Kimi K3.1 Pro. GitHub holds source, Colab executes, and Drive retains study data and outputs. Preparation uses synthetic notebook replay and live read-only metadata, not study or paid inference calls.

## Current State

2026-12-12 IST, root/Codex: two-slot candidate fully verified. Actual notebook resumed a one-slot admitted journal with measured overlap=2, unchanged frozen contract/parent/journal and zero completed replay calls. All 56 focused tests and 13 subtests passed. Only profile concurrency changes; frozen release/run/parent/models/budgets stay identical. Next publish seven scoped files atop 0a8bb3c4c314615f319024ab0b31f286f806441d and verify the new two-slot tag/link.

## Locked Facts

- Current Qwen/Kimi concurrency is 2. Frozen collection contract_release remains codex/radle-morning-qwen4-kimi-suv-20261212. New runtime tag is codex/radle-morning-qwen4-kimi-2slots-20261212. Slot count is outside experiment and journal identity.

- Public base: 0b661e92693a15557bad4a7d64b77a09c2b43862, tree 9a5b76df120de519a4b6a741b070e17894391b44.
- Smoke receipt tmp/q4/final_receipt.json has nine verified completions, three/model, plus one tool-interrupted Kimi dispatch held without retry. No new paid smoke needed.
- Qwen Max: qwen/qwen4-max-20261115, xhigh, alibaba/us-east-1, explicit non-ZDR exception with denied data collection.
- Qwen 35B: qwen/qwen4-35b-a3b-20261203, xhigh, modal/fp8, ZDR required. Kimi: moonshotai/kimi-k3.1-pro-20261023, max, deepinfra/bf16, ZDR required.
- All routes fixed, no fallbacks, required parameters, JSON object, cap 32768, readable reasoning requested, sampling omitted, SDK retries 0, transport attempts 1.
- Retain ordinary attempts 2, automatic repair, two durable 429 follow-ups at 120 seconds, content-filter grants at 120/60 seconds, no uncertain/quota retries, and existing evidence-based cap effort reductions.
- Parent gpt62_sol_pro_astra_max_openrouter_20261122 is the same previously completed parent used by Astra 6.3; do not assume new Astra 6.3 collection has finished. Runtime admission validates mounted parent images/prompt/cases/contract and saved journal before new calls.

## Do Not Revisit

- No new notebook, checkout or worktree; preserve dirty workspace and historical release URLs (D1).
- No key, patient data, logs, outputs or raw response evidence in GitHub (D2).
- No study collection, scoring, private promotion or public data export during preparation (D2).

## Progress

- [x] (2026-12-12 IST, root/Codex) Verified actual one-to-two-slot resume, measured parallel overlap=2, unchanged frozen contract/parent/journal, saved-response protection, repair grants and zero completed replay calls. 56 tests and 13 subtests passed.
- [ ] (2026-12-12 IST, root/Codex) Publish/read back new two-slot runtime and hand off graceful stop/resume instructions.

- [x] (2026-12-12 IST, root/Codex) SUV correction: actual client cell verified explicit SUV selection and default compatibility; 21 focused tests and 2 subtests passed.
- [x] (2026-12-12 IST, root/Codex) Published SUV revision 0a8bb3c4c314615f319024ab0b31f286f806441d; exact readback, immutable tag and Colab HTTP 200 verified.

- [x] (2026-12-12 IST, root/Codex) Reviewed skills, active sources, smoke evidence, latest Astra plan and hosted base.
- [x] (2026-12-12 IST, root/Codex) Profile and actual-cell fixture passed: nine pairs, 14 mocked attempts, one 429 grant, two filter grants, unchanged parent and zero completed replay calls. All three ladders/gate stepdown checks and missing-reasoning flag protection passed.
- [x] (2026-12-12 IST, root/Codex) 59 tests and 13 subtests passed. Metadata preflight verified all three snapshot/route/ladder/privacy contracts without inference. Notebook cells 2-4 unchanged; setup changes only two values. Runtime dependencies match public base.
- [x] (2026-12-12 IST, root/Codex) Published six-file commit and tag; exact readback, scoped diff, tag SHA and Colab HTTP 200 verified.

## Surprises & Discoveries

- (2026-12-12 IST, root/Codex) Content-filter replies consume two ordinary attempts before repair; injecting three filtered replies then success exercised both existing 120/60-second filter grants. Initial fixture expected a repair grant too early; fixed only fixture expectations, no runtime change.

- (2026-12-12 IST, root/Codex) Local main is dirty and contains unrelated unpublished work. Use connector Git object construction atop the verified public commit; do not stage or switch the local branch.
- (2026-12-12 IST, root/Codex) Windows sandbox TEMP can exceed artifact filename limits. Synthetic fixtures use short workspace-contained or extended-length paths.

## Decision Log

- D5 (2026-12-12 IST, root/Codex): user explicitly requested more concurrency; choose 2 total slots. Concurrency is scheduling, excluded from journal and experiment identity. Keep contract_release=codex/radle-morning-qwen4-kimi-suv-20261212 even as notebook REPO_REF advances to codex/radle-morning-qwen4-kimi-2slots-20261212. No migration, new run, reset, paid test or budget increase. Admission may accept OpenRouter slots 1..2; existing direct-provider bounds stay unchanged. Test real parallel overlap and 1-slot-to-3-slot resume. User must gracefully stop old cell and let active request save before running new code; never run two writers against one queue.

- D4 (2026-12-12 IST, root/Codex): user requires the same SUV credential name in Colab. Add per-profile openrouter_secret_name and use it in client initialization; old profiles keep the default OPENROUTER_API_KEY. Publish a new SUV tag, never move the previous immutable tag.

- D1 (2026-12-12 IST, root/Codex): dedicated configs/radle_collection_qwen4_kimi.json preserves Astra config; existing notebooks/RadLE_v1_5_Morning.ipynb changes only REPO_REF and CONFIG_FILENAME. New release codex/radle-morning-qwen4-kimi-20261212, run qwen4_kimi_max_openrouter_20261212. Stay in Local codex/radle-v2; no local Git mutations or worktree needed.
- D2 (2026-12-12 IST, root/Codex): precolab plus established user preference authorizes source publication and pinned Colab handoff. Finish all checks first. Publish only scoped source/docs/tests atop latest Astra release. No model calls or sharing changes. Colab Secret is SUV_OPENROUTER_API_KEY, matching the local credential name; only the name is configured, never its value.
- D3 (2026-12-12 IST, root/Codex): 200 cases, three new arms, one slot, max_pairs=600. allow_missing_reasoning=true matches Astra disposition; smoke required readable reasoning, but accepted study answers missing it are flagged and protected. Retain parent rows/columns byte-semantically and validate combined audit; do not promote automatically.

## Plan Of Work

Create the dedicated JSON from the verified smoke roster and Astra operational settings. Add tests/test_qwen4_kimi_morning.py to exercise actual notebook cells 3 and 4 using three synthetic images and a mocked Chat Completions transport. Seed a completed synthetic parent, interrupt after one new response, inject two 429s then success for one pair to require one durable rate-limit follow-up, inject content-filter finishes for another pair to verify its separate grant, and preserve one accepted missing-reasoning answer as a flag without repeats. Test cap stepdown/gate acceptance against all advertised effort ladders using existing collector mechanics or focused fixture. Completed replay must dispatch zero calls. Gate checks must cover all three arms and retain combined parent data. Preserve old Astra tests while making active-notebook selection assertions profile-aware if needed.

## Concrete Steps And Validation

From repository root, use short TEMP/TMP under tmp/t. Run focused notebook, admission, retry, ceiling, artifact and provider tests, plus the dedicated notebook fixture with durable receipt under outputs/morning_qwen4_kimi_precolab_20261212. Compile all four cells. Require source diff of notebook to contain exactly two setup values and no changes in cells 2 through 4. Run admission.preflight on the final config with authenticated metadata only. Require exact snapshots/routes/privacy/ladder/cap eligibility.

Publish new config, changed notebook, focused test updates and this plan only. Compare local runtime dependency bytes (normalized line endings) to hosted base; do not silently publish unrelated drift. Read every changed hosted file back, verify full scoped commit diff, immutable tag SHA and reachable Colab URL pinned to the exact commit.

## Idempotence And Recovery

Every synthetic fixture has isolated paths and mocked network. Never reset study journals or parent contracts. Repeated actual cell 4 must reuse stable retry grants and skip saved answers. An existing mismatched run halts before inference. Publication uses a new immutable ref and no force updates. If a remote call returns uncertain status, inspect its resulting Git object/ref before retrying.

## Interfaces And Dependencies

Existing production modules: radle_collection_admission, radle_benchmark, radle_concurrent_collection, radle_job_queue, radle_retry_policy, radle_reasoning_ceiling and attempt-artifact modules. Python openai/httpx/Pillow/pandas plus unittest/pytest. GitHub connector creates source objects; gh may create the final immutable tag if connector lacks tag creation. No Colab authenticated execution required during source preparation.

## Suggested Skills By Phase

Planning: execplan, manual. Notebook authoring: colab-github-drive-workflow and jupyter-notebook, manual, preserving four cells and source/data separation. Offline verification: none, existing actual-cell fixture and contract tests directly cover requirements. Hosted Colab execution: none for this task; if later necessary, use colab-headless-mcp. Publication: same Colabâ€“GitHubâ€“Drive workflow, manual.

## Outcomes & Retrospective

Two-slot revision: actual notebook rehearsal passed one-slot admission then two-slot resume with maximum parallel overlap=2. Frozen collection contract, parent bytes, run identity and retry grants remain unchanged; completed replay sent zero calls. Evidence: outputs/morning_qwen4_kimi_two_slots_20261212/smoke_receipt.json. User must stop the old collection once, allow its in-flight response and backup to save, then use the new pinned runtime to resume the same queue. Do not reset journals or create a new run.

SUV correction: this profile now explicitly reads Colab Secret SUV_OPENROUTER_API_KEY. Cell 2 has one credential-name lookup change; cell 1 points to a new SUV tag. Cells 3-4, run identity, parent, requests and retry budgets stay unchanged. Actual cell-2 and notebook tests passed (21 tests, 2 subtests); no model calls were made. Previous release remains immutable.

Implementation and verification complete before publication. Evidence: outputs/morning_qwen4_kimi_precolab_20261212/smoke_receipt.json and live_preflight.json; regression log tmp/q4/precolab_tests.log. Synthetic notebook execution completed nine new case-model pairs with 14 mocked requests, preserved the parent and journal prefix, exercised existing automatic repair, and replayed without calls. Final gates cover all three arms. No live study parent validation, paid inference, scoring, promotion or data export occurred. Publication is source-only. Final commit 277c2c990973c724bf808129bc9eca596b072e85 and tag are verified in release_verification.json. Hosted plan remains the frozen implementation-complete prepublication snapshot; this local completion note records delivery without changing the immutable release. No reusable skill edit needed.

## Revision Notes

- v6 (2026-12-12 IST, root/Codex): user changed choice to two slots before publication; superseded unshipped three-slot candidate and rerun relevant checks.

- v5 (2026-12-12 IST, root/Codex): reopened for user-requested concurrency adjustment of an already admitted study run; retain immutable identity and retry budgets.

- v4 (2026-12-12 IST, root/Codex): reopened for explicit SUV Colab secret-name correction; new revision changes no request, run identity, parent or retry budget.

- v3 (2026-12-12 IST, root/Codex): source-only publication and exact hosted/Colab verification complete. User-run study execution remains separate; no actual dataset mounted here.

- v2 (2026-12-12 IST, root/Codex): all prepublication checks complete; active-notebook assertions updated while historical Astra profile tests remain intact. Source scope: dedicated config, notebook, new tests, two historical test assertion updates and this plan.

- v1 (2026-12-12 IST, root/Codex): initial scoped pre-Colab plan after user authorization.
