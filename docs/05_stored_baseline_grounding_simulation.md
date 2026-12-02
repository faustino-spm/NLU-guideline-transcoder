# 05 — Stored RPC + PTP Baseline Grounding: Simulation & Verification Report

Verifies the grounding feature from commit `365f38d` (`feat: ground non-RPC dispositions on the row's stored RPC + PTP CSVs`), which touched [pipeline.py](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/pipeline.py), [prompts.py](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/prompts.py), [_attachment_grounding.txt](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/prompts/_attachment_grounding.txt) and [web.py](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/web.py).

When a run does not select `RPC + PTP`, the pipeline downloads the row's stored `_RIGHT_PARTY_CONTACT` and `_PTP` CSVs, checks them, and sends them to the LLM as a locked baseline together with the original attachments. Rows without a usable baseline still run the single-call prompt and are labelled ungrounded.

**Result:** Grounded runs kept the QA-edited baseline wording on shared rows, used the source PDF only for criteria missing from the baseline, and summed every rule to `100.0`. This held with 5 non-RPC dispositions selected and with multimodal Office attachments (XLSX text plus DOCX PNG slides). An ungrounded control run produced valid CSVs but drifted heavily from the reference wording.

---

## 1. Method

- **Scenarios:** Three single-shot simulations, staged by [stage_sim.py](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/stage_sim.py). Prompts are in [prompts/](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/prompts) and baselines in [baselines/](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/baselines).

  | Sim | Sub-campaign | Dispositions | Inputs | Baseline |
  | --- | --- | --- | --- | --- |
  | 1 | SBC Auto Loan Curing | 5 non-RPC (`PTP_FOLLOW_UP`, `PTP_REMINDER`, `CLAIMING_PAID`, `THIRD_PARTY_CONTACT`, `UNRELATED`) | Source PDF | QA-edited RPC + PTP CSVs, 3PC rows deleted |
  | 2 | SBC Auto Loan Curing | Same 5 | Source PDF | None (ungrounded control) |
  | 3 | HomeCredit Fintech | 2 non-RPC (`PTP_FOLLOW_UP`, `THIRD_PARTY_CONTACT`) | XLSX + 2 DOCX PNG slides | QA-edited RPC + PTP CSVs |

- **Canaries:** The baselines were edited with QA-style changes that do not appear in the source documents, so any wording taken from the source instead of the baseline is detectable.
- **Model runs:** `delegate_task` on `gemini-4-hydrogen` failed on concurrent startup for Sim 3 (`exit code 2`), so all three ran as native Antigravity subagents (`nlu_transcoder_sim`, `Model: inherit`, `medium` thought level). Native `invoke_subagent` offers only `inherit | flash_lite | flash | pro`, not an explicit `gemini-4-hydrogen` selector.
- **Isolation check:** A transcript audit confirmed each subagent read only its staged prompt and attachment(s) and ran no Python or shell commands. Their `write_file` calls timed out on the 60 s write-permission prompt, so the exact `Content` strings were extracted from each subagent's `transcript_full.jsonl` into [sim1.csv](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/outputs/sim1.csv), [sim2.csv](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/outputs/sim2.csv) and [sim3.csv](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/outputs/sim3.csv).
- **Scoring:** [evaluate_sim.py](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/evaluate_sim.py) checks CSV hygiene, compares shared intents against the baseline, measures cross-disposition drift, checks the canaries, and replays the real `_process_row` with `FakeClient`. Raw results: [sim_summary.json](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/sim_summary.json). Chart: [chart.html](file:///C:/Users/SPM/.t3/userdata/providers/antigravity/ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/antigravity-acp/brain/343766d0-306d-4f9c-80a9-4f2305b76777/scratch/grounding_sim/chart.html).
- **Metric definitions:** For rows whose intent appears in both the output and the baseline, *taxonomy* compares Component and Checklist Name, *logic* compares Speaker, Intent and Special Condition, and *remarks* compares the remark and recommendation columns. All comparisons are exact string matches.

---

## 2. Results

| Sim | Rows | Hygiene issues | Shared rows | Taxonomy lock | Logic lock | Remarks lock | Cross-disposition drift-free |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 (grounded) | 141 | 0 | 99 | 98/99 (99.0%) | 99/99 (100%) | 99/99 (100%) | 26/28 (92.9%) |
| 2 (ungrounded) | 148 | 0 | 63 | 9/63 (14.3%) | 63/63 (100%) | 0/63 (0.0%) | 26/28 (92.9%) |
| 3 (grounded) | 60 | 0 | 45 | 45/45 (100%) | 45/45 (100%) | 45/45 (100%) | 15/15 (100%) |

No run re-emitted baseline (`_RIGHT_PARTY_CONTACT` / `_PTP`) rules.

### 2.1 Sim 1: SBC, 5 non-RPC dispositions, grounded

- **Canary A (baseline wins over PDF on shared rows):**
  - Component `Opening & Regulatory Disclosure` was kept instead of the PDF's `Opening the Call` in 5/5 dispositions.
  - The custom QA remark on `recording_disclosure_intent` (`"...per RA 4200 and SBC QA memo."`) was kept in 5/5 dispositions.
  - Checklist `Maintained Appropriate Tone and Word Choice` was kept instead of the PDF typo `Used of Appropriate Tone and Choices of Words` in 4/4 dispositions that include it. `UNRELATED` has no tone row.
- **Canary B (PDF used when the baseline lacks the criteria):** The 3PC rows were deleted from the baseline. `SBC_AUTO_CURING_THIRD_PARTY_CONTACT` read the PDF and restored SBC's exact 3PC pillar `Collection Call Proper - 3rd Party Contact (3PC)` with its printed checklists:
  - `Probed the Relationship of 3rd Party with Borrower`
  - `Probed for New Number and Availability (Best Time to Call) of Cardholder/Borrower`
  - `Left Message with Proper Notations in Collections System`

  It added `data_privacy_act_compliance_intent` and re-normalized the rule to `100.0`.
- **The one taxonomy difference (98/99):** `alternative_contact_number_intent` moved from `Closing the Call` into the 3PC checklist under `THIRD_PARTY_CONTACT`. This follows [third_party_contact.txt](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/prompts/third_party_contact.txt) and is intended.
- **Cross-disposition drift:** 26 of 28 intents shared across dispositions used identical taxonomy. The two that varied, `alternative_contact_number_intent` and `callee_identification_intent`, differ between `Closing`, `3PC` and `UNRELATED` by design.

### 2.2 Sim 2: SBC, 5 non-RPC dispositions, ungrounded control

- Every rule was valid and summed to `100.0`, and intent logic matched the reference on all 63 shared rows.
- Wording drifted: 14.3% taxonomy match and 0% verbatim remark match. Examples:
  - Casing and spacing changes such as `Proper Opening Spiel/ Introduction` and lowercase checklists.
  - Shortened component names such as `Collection Call Proper`.
  - Different intent granularity, e.g. `polite_and_civil_language_intent`, `rfd_documentation_accuracy_intent`.
- This is the failure mode grounding exists to prevent: without the stored baseline, follow-up dispositions do not match the QA-approved RPC + PTP wording.

### 2.3 Sim 3: HomeCredit, 2 non-RPC dispositions, multimodal grounded

- **Canary C:** Component `Opening & Call Recording` and checklist `Q1 - Assumptive Opening (QA Approved)` were kept in both dispositions. The model did not revert to the raw `Q1 - Assumptive Opening` header found in the spreadsheet and slides.
- 100% taxonomy, logic and remark lock on 45/45 shared rows, 0/15 cross-disposition drift, and both rules re-normalized to `100.0`.

---

## 3. Pipeline Replay & Edge Cases

The real `_process_row` was replayed against the simulation outputs with `FakeClient`.

| Case | Status | Behaviour |
| --- | --- | --- |
| Sim 1 replay | `Integrated` | Kept stored `tok_rpc` and `tok_ptp`, replaced the prior `UNRELATED` attachment, uploaded 5 new CSV slices. Detail: `1 file(s) read · grounded on stored RPC + PTP baseline · 5 disposition(s)` |
| Sim 1 with re-emitted baseline rows | `Integrated` | Synthetically prepended `_RIGHT_PARTY_CONTACT` rows were stripped by `drop_baseline_rules` |
| Sim 2 replay | `Integrated` | Ran ungrounded, 5 uploads. Detail: `ungrounded (no stored RPC + PTP CSV; select RPC + PTP to ground it)` |
| Sim 3 replay | `Integrated` | Kept `tok_rpc`, `tok_ptp` and the untouched `tok_cp` (`CLAIMING_PAID`), appended the 2 new slices |
| `_PTP_FOLLOW_UP.csv` / `_PTP_REMINDER.csv` present, no `_PTP.csv` | `Integrated` (ungrounded) | `find_baseline_outputs` does not mistake the suffixed files for the PTP baseline |
| Mismatched slugs (`A_RIGHT_PARTY_CONTACT.csv` + `B_PTP.csv`) | `Integrated` (ungrounded) | Detail: `stored RPC and PTP CSVs use different sub-campaign slugs` |
| Malformed 13-column RPC CSV | `Integrated` (ungrounded) | Detail: `stored RIGHT_PARTY_CONTACT CSV is not a 14-column rule CSV` |
| LLM returns only RPC/PTP rows on a grounded run | `Failed` | `ValueError: the LLM returned only RPC/PTP rows, none for the requested dispositions`. Existing output attachments left untouched |

---

## 4. Test Suite

- `python -m pytest -q tests/test_pipeline.py tests/test_web.py tests/test_prompts.py`: **130 passed, 0 failed**.
- An earlier full-suite run had `3 failed, 268 passed`. All 3 failures are in [tests/test_llm.py](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/tests/test_llm.py), which still asserts reasoning effort `"high"` after commit `00c6511` switched it to `"medium"`. These predate the grounding change and were left untouched.

---

## 5. Open Items

- Update the 3 stale `"high"` assertions in [tests/test_llm.py](file:///C:/Users/SPM/Documents/NLU-guideline-transcoder/tests/test_llm.py) to `"medium"`.
- The simulations ran on the Antigravity `inherit` model, not an explicitly pinned `gemini-4-hydrogen`. A confirmation run through the production NanoGPT path would remove that gap.
- Each scenario ran once. Repeated runs would show how stable the 99–100% lock rates are.
