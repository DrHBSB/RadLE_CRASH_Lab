# Repurpose Morning for GPT-6.3 Astra

This living plan follows `C:/Users/thehb/.codex/PLANS.md`.

## Purpose / Big Picture

Give the user a verified, commit-pinned Colab link using the existing four-cell `notebooks/RadLE_v1_5_Morning.ipynb`. Repurpose the preceding Astra configuration with surgical changes. GitHub holds source, Colab runs it, and Drive retains all images, outputs and evidence.

## Current State

2026-12-12 IST, root/Codex: implementation and verification complete; publishing the scoped source release next. Actual notebook-cell synthetic resume/429 repair/reasoning logging/completed replay passed. Eight focused suites passed 79 tests, and the final configuration passed live metadata/ZDR preflight with zero inference calls. No new notebook, worktree or checkout. Preserve unrelated dirty edits and publish only scoped source changes atop verified hosted commit `aef08cc303a3deabcfcf915d16d876eec661205c`. Preparation makes no study or other paid requests.

## Locked Facts

- Existing config `configs/radle_collection.json` is the preceding GPT-6.2 Sol Pro/Astra run, `gpt62_sol_pro_astra_max_openrouter_20261122`. It is the read-only parent for the new single-arm run.
- Arm `gpt_6_3_astra_max` targets `openai/gpt-6.3-astra`, canonical snapshot `openai/gpt-6.3-astra-20261211`.
- Successful synthetic smoke: Responses streaming, reasoning effort max, summary auto, JSON output, store false, cap 32768, standard OpenAI ZDR, no fallbacks or sampling. Final receipt: `tmp/g63/controls_20261212_170647_611827/63/verification.json`.
- Source metadata polling already has the tested 30-second scheduled wait; six provider tests passed. Do not remove this fix from the source release.
- Existing collector/notebook handles ordinary attempts, durable 429/content-filter repair, cap reasoning reductions, CSV/checkpoint/journal resume and saved-completion replay. Keep these mechanisms.

## Do Not Revisit

- Use the same four cells and the old Astra config filename; no new runner or notebook (D1).
- No collection, scoring, promotion or sharing changes during preparation (D2).

## Progress

- [x] (2026-12-12 IST, root/Codex) Inspected current notebook, previous Astra config, public runtime base and synthetic smoke evidence.
- [x] (2026-12-12 IST, root/Codex) Reproduced Responses-preflight rejection, added API-specific readable-summary check, repurposed prior Astra config and changed only two setup strings.
- [x] (2026-12-12 IST, root/Codex) Actual notebook-cell replay passed, 79 focused tests passed, and live metadata/ZDR preflight passed without inference.
- [ ] (2026-12-12 IST, root/Codex) Publish scoped source commit/reference; read back exact bytes and verify pinned Colab URL.

## Surprises & Discoveries

- (2026-12-12 IST, root/Codex) Several existing artifact fixtures exceed the Windows sandbox TEMP path limit. Re-running the same 79 tests with an explicitly workspace-contained extended-length temporary root passed with zero failures/errors; no production workaround was added.

- (2026-12-12 IST, root/Codex) Actual notebook final gate already supports Responses but reads its expected cap from the model entry. Pin max_output_tokens=32768 there as well as output_cap; no final-gate code change is needed.
- (2026-12-12 IST, root/Codex) First synthetic fixture lost its preflight mock when the notebook deliberately reloaded admission. Restoring only that mock boundary after cell 3 fixed the fixture; no runtime workaround was added.

- (2026-12-12 IST, root/Codex) Shared preflight requires Chat Completions exclude=false even for Responses. The tested Responses request instead opts into a readable summary. Add an API-specific check while preserving existing Chat guards.
- (2026-12-12 IST, root/Codex) Main notebook currently selects Gemini fourth runs. The user requested repurposing the existing Astra runner, so switch only its setup reference/config; historical Gemini and Astra release URLs remain immutable.

## Decision Log

- D1 (2026-12-12 IST, root/Codex): reuse `RadLE_v1_5_Morning.ipynb` and `radle_collection.json`; retain collection cells unchanged. No separate notebook.
- D2 (2026-12-12 IST, root/Codex): new run `gpt63_astra_max_openrouter_20261212` inherits the completed previous Astra run, not an unfinished Gemini fourth-run folder. Use 200 cases, one slot, two ordinary attempts, existing bounded repair policies and 200-pair retry authority. Do not auto-promote or export; absent readable reasoning remains an analysis flag without paid repeats of accepted answers.
- D3 (2026-12-12 IST, root/Codex): source-only publication follows the established pinned GitHub/Colab workflow. Construct a scoped Git tree through the connector without staging or switching the dirty local branch. Read back uploaded bytes and diff paths before handoff.

## Plan Of Work

Change only model/run identity, parent, capabilities, provider/API settings and finalization controls in the preceding Astra JSON. Select one new Astra model. Remove its obsolete parent backup requirement. In the notebook change only REPO_REF and CONFIG_FILENAME. Add a small Responses-specific preflight branch requiring an explicit summary and forbidding reasoning exclusion; preserve capability, snapshot, provider, ZDR and cap checks. Include the prior tested metadata wait fix in the hosted source.

## Concrete Steps and Validation

Run `python -B -m unittest discover -s tests -p test_gpt63_morning.py`, provider tests and shared admission/retry/artifact/stream regression checks. The new suite must first reproduce the old Responses-preflight rejection, then pass after the scoped fix. Compile all four notebook cells and execute cells 3 and 4 with a synthetic parent and mocked OpenAI-compatible Responses transport. Require one new arm only, unchanged parent values, exact tested wire settings, saved readable summaries and streaming evidence, resumed partial work, bounded repair and zero new calls on completed replay. Use isolated fixture evidence under `outputs/morning_gpt63_colab_final_20261212`, never study data. Windows fixture paths must support long artifact filenames.

Publish only config, notebook, scoped runtime changes, focused tests and this plan. Verify local normalized source against the known public base before publishing. Require exact remote blob readback and a reachable commit-pinned Colab URL. The user supplies the replacement key as Colab Secret `OPENROUTER_API_KEY` and runs the notebook with mounted Drive; do not copy local keys into it.

## Idempotence and Recovery

Fresh run identity prevents collision with 6.2. Admission must validate the frozen parent contract, cases, images, prompt and journal/checkpoint before new calls. Rerunning the collection cell resumes the same queue and stable retry grants. Never delete journals, reset budgets or overwrite immutable tags. No temporary checkout is needed.

## Suggested Skills By Phase

Notebook adaptation: colab-github-drive-workflow and jupyter-notebook, manual, preserving the four-cell runner. Preflight regression: test-driven-development, manual. Final verification: verification-before-completion, manual. Actual hosted execution is unnecessary for source preparation; if needed later, use colab-headless-mcp.

## Outcomes & Retrospective

Actual notebook-cell smoke passed in `outputs/morning_gpt63_colab_final_20261212/smoke_receipt.json`: five synthetic inference attempts for three cases (one durable 429 repair), three saved stream archives, preserved parent and journal prefix, zero completed-replay calls and no promotion. Initial failed fixtures remain as diagnostic evidence. Eight suites passed all 79 tests; metadata-only preflight verified the exact current snapshot and OpenAI ZDR route. Source publication/readback is pending. The local benchmark and admission source match the known public base plus only the scoped metadata-polling and Responses-preflight changes; notebook cells 2 through 4 are unchanged and cell 1 differs in only two setup strings. No reusable skill change identified.

## Revision Notes

- (2026-12-12 IST, root/Codex) Created the surgical existing-notebook plan following the user's correction; no new notebook will be introduced.
