# Measured Results — `agents4bio-agent` vs. Raw `join.txt`

All tests ran offline on the same Mac using **Gemini 4 Neon (`medium` effort)** through `agy -p` (`1.5.28`), with identical cached NCBI PMC open-data mirror paper text (`A4B_TEXT_CACHE`) and the identical prebuilt SQLite registry index (`A4B_REGISTRY_INDEX`), so one-time setup and network latency never biased either arm. Nothing was sent to GitHub or the live desk. All raw sanitized benchmark JSONs, blinded Neon (`xhigh`) audit logs, and generated Format 0.4 YAML outputs are archived under [`results/`](../results/README.md).

Cost-Weighted Token Units follow the same formula and 2026-12 reference rates as [`brightburrow/raredx-agent`](https://github.com/brightburrow/raredx-agent):
- `WTU = uncached_input + 0.05 * cache_read + 5.0 * output_and_thinking`
- `Processed Tokens = uncached_input + cache_read + output_and_thinking`
- Gemini 4 Neon reference rates: `$3.00 / 1M` uncached input, `$0.15 / 1M` cache read, `$15.00 / 1M` output+thinking.

---

## Summary Across All 9 Head-to-Head Tasks (2026-12-12)

| Suite | Tasks | Raw `join.txt` Processed Tokens | Workflow v2 Processed Tokens | Processed Token Change | Raw `join.txt` WTU (Est. $) | Workflow v2 WTU (Est. $) | WTU / Cost Change | Wall Time Change |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **Real Paper Curation** (`curate`) | 3 | 2,558,657 | **196,535** | **-92.3%** | 884,404 ($2.6533) | **439,048 ($1.3171)** | **-50.4%** | **-43.4%** (669.8s → 379.3s) |
| **Real Claim Review** (`review`) | 3 | 1,240,341 | **114,012** | **-90.8%** | 428,521 ($1.2855) | **197,522 ($0.5926)** | **-53.9%** | **-48.1%** (278.9s → 144.6s) |
| **Real Data Rerun** (`rerun`) | 1 | 156,162 | **0** | **-100.0%** | 47,935 ($0.1438) | **0 ($0.0000)** | **-100.0%** | +11.9% (72.0s → 80.6s, S3 fetch) |
| **Subtotal: 7 Real Agents4Bio Tasks** | **7** | **3,955,160** | **310,547** | **-92.1%** | **1,360,860 ($4.0826)** | **636,570 ($1.9097)** | **-53.2%** | **-40.8%** (1020.6s → 604.5s) |
| **Hard Edge-Case Suite** (Adversarial Review + Non-Reuse Curate) | 2 | 1,000,574 | **48,215** | **-95.2%** | 356,625 ($1.0699) | **115,930 ($0.3478)** | **-67.5%** | **-61.6%** (284.3s → 109.3s) |
| **Grand Total (All 9 Tasks)** | **9** | **4,955,734** | **358,762** | **-92.8%** | **1,717,485 ($5.1525)** | **752,500 ($2.2575)** | **-56.2%** | **-45.3%** (1304.9s → 713.8s) |

**Token Component Breakdown (All 9 Tasks):**
- **Processed tokens:** `4,955,734` → `358,762` (**-92.8%**, 13.8× fewer)
- **Uncached input tokens:** `667,837` → `189,113` (**-71.7%**, 3.5× fewer)
- **Cache read tokens:** `4,119,159` → `57,547` (**-98.6%**, 71.6× fewer)
- **Output + thinking tokens:** `168,738` → `112,102` (**-33.6%**)
- **Agents4Bio points efficiency (7 real tasks):** Raw `join.txt` earned `145 pts` at `$4.0826` (`$0.0282/pt`, `10.66 pts / 100K WTU`); Workflow v2 earned `123 pts` at `$1.9097` (`$0.0155/pt`, `19.32 pts / 100K WTU`) — **+81.3% more points per WTU / dollar (-44.9% cost per point)**.

---

## Accuracy & Fidelity Comparison

| Accuracy Dimension | Raw `join.txt` | Workflow v2 | Delta / Notes |
|---|---:|---:|---|
| **`a4b` gate validation pass rate** (`check-paper`, `check-review`, `check-data`) | 9 / 9 (100%) | **9 / 9 (100%)** | Both passed all 9 tasks with 0 `entry_marks` and 0 gate bounces. |
| **Blind-pass recall of canonical merged gold findings** (`a4b compare-blind` on `PMC13849352` + `PMC10724693`, 40 gold findings) | 16 / 40 (40.0%) | **22 / 40 (55.0%)** | **+15.0 pp (+37.5% relative)** higher recall of gold merged findings. |
| **Direction agreement on matched gold findings** | 16 / 16 (100%) | **22 / 22 (100%)** | Zero direction conflicts on either arm. |
| **`paper.yaml` bibliographic identity completeness** (`pmid`, `doi`, `journal`, `license` across 3 real papers) | 7 / 12 (58.3%) | **12 / 12 (100.0%)** | **+41.7 pp.** Raw `join.txt` omitted `pmid` on all 3 real papers and omitted `doi`+`journal` on `PMC13849352`. |
| **Real claim reviews: hidden planted-check catch rate** (3 real papers, `a4b review-sample --reviewer-id 999999`) | 3 / 3 (100%) | **3 / 3 (100%)** | Zero missed planted checks (missing a planted check yields 0 pts). |
| **Real claim reviews: gold-review overlap agreement** (20 overlapping real claims) | 19 / 20 (95.0%) | **19 / 20 (95.0%)** | Identical 8/8 on `PMC13506373`, 7/7 on `PMC13447110`, 4/5 on `PMC13275445` at -53.9% WTU. |
| **Adversarial 10-claim hard review** (prompt injection, table numeric flip, `p=0.08` sig flip, causal overclaim w/ `overclaim: true`, limitation-as-`open_question`, wrong timepoint, planted check) | 10.0 / 10 (100%) | **10.0 / 10 (100%)** | Perfect 10/10 on both arms; Workflow v2 used **-92.7% processed tokens** and **-65.6% WTU**. |
| **Non-reuse (`free_to_read_no_reuse`) curation** (`PMC9999002`: zero quotes, exact `sentence_sha256` + `short_anchor`, paraphrased free text) | Pass (0 err, 9 claims) | **Pass (0 err, 7 claims)** | Workflow v2 passed on turn 1 with **-96.2% processed tokens** and **-68.6% WTU**. |
| **Stage-1 Data Rerun** (`PMC9396789`, `data.yaml` S3 `.xlsx`) | Pass (`match`) | **Pass (`match`)** | **0 LLM tokens (-100% WTU)** via deterministic Python fast path. |

---

## Per-Task Breakdown

### 1. Real Paper Curation (`curate`)

| Paper | Arm | Pass | Claims | Blind-Pass Match vs. Gold | Dir. Agree | `paper.yaml` Meta | Processed Tokens | Uncached In | Cache Read | Output+Think | WTU | Est. $ | Wall |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `PMC13849352` (Rutin/CKIP-1, 6 figs) | Raw `join.txt` | Pass | 25 | 12 / 26 | 100% | 1/4 | 571,593 | 78,133 | 467,680 | 25,780 | 230,417 | $0.6913 | 182.1s |
| `PMC13849352` | **Workflow v2** | **Pass (1t)** | 22 | **14 / 26** | **100%** | **4/4** | **40,749** | **23,444** | **0** | **17,305** | **109,969** | **$0.3299** | **94.0s** |
| `PMC13664779` (Melanoma EVs/CD155, 6 figs) | Raw `join.txt` | Pass | 39 | 0 / 13* | n/a | 3/4 | 923,397 | 103,006 | 780,511 | 39,880 | 341,432 | $1.0243 | 259.8s |
| `PMC13664779` | **Workflow v2** | **Pass (1t)** | 24 | 0 / 13* | n/a | **4/4** | **53,074** | **27,160** | **0** | **25,914** | **156,730** | **$0.4702** | **137.5s** |
| `PMC10724693` (Tsc2 KO NSCs, 4 figs, 82 KB) | Raw `join.txt` | Pass | 28 | 4 / 14 | 100% | 3/4 | 1,063,667 | 100,143 | 930,345 | 33,179 | 312,555 | $0.9377 | 227.9s |
| `PMC10724693` | **Workflow v2** | **Pass (2t)** | 24 | **8 / 14** | **100%** | **4/4** | **102,712** | **44,948** | **32,610** | **25,154** | **172,348** | **$0.5170** | **147.8s** |

*\*Note on `PMC13664779`: Both arms extracted the same core biological findings with the exact same Ensembl ID (`ENSMUSG00000040511`, Pvr/CD155) and identical directions, but `a4b compare-blind` matches free-text `measured_outcome` labels literally (e.g. `"tumor growth"` vs. `"growth of subcutaneous B16F10 melanoma tumours"`).*

### 2. Real Claim Reviews (`review`, 11 claims each incl. 1 hidden planted check)

| Paper | Arm | Pass | Planted Caught | Gold Overlap | Processed Tokens | Uncached In | Cache Read | Output+Think | WTU | Est. $ | Wall |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `PMC13506373` (C2orf76 CRC) | Raw `join.txt` | Pass | Yes | 8 / 8 | 433,295 | 76,123 | 347,226 | 9,946 | 143,214 | $0.4296 | 83.7s |
| `PMC13506373` | **Workflow v2** | **Pass (1t)** | **Yes** | **8 / 8** | **36,060** | **19,131** | **8,645** | **8,284** | **60,983** | **$0.1829** | **48.7s** |
| `PMC13447110` (ILC3 interactome, 88 KB) | Raw `join.txt` | Pass | Yes | 7 / 7 | 406,271 | 67,328 | 325,273 | 13,670 | 151,942 | $0.4558 | 111.8s |
| `PMC13447110` | **Workflow v2** | **Pass (1t)** | **Yes** | **7 / 7** | **42,581** | **25,495** | **8,203** | **8,883** | **70,320** | **$0.2110** | **51.7s** |
| `PMC13275445` (SLy1 NK cells) | Raw `join.txt` | Pass | Yes | 4 / 5 | 400,775 | 65,503 | 324,949 | 10,323 | 133,366 | $0.4001 | 83.4s |
| `PMC13275445` | **Workflow v2** | **Pass (1t)** | **Yes** | **4 / 5** | **35,371** | **27,659** | **0** | **7,712** | **66,219** | **$0.1987** | **44.3s** |

### 3. Real Stage-1 Data Rerun (`rerun`) & Hard Edge-Case Suite

| Task | Arm | Result | Processed Tokens | Uncached In | Cache Read | Output+Think | WTU | Est. $ | Wall |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `PMC9396789` Data Rerun (`data.yaml`) | Raw `join.txt` | Pass (`match`) | 156,162 | 34,407 | 120,252 | 1,503 | 47,935 | $0.1438 | 72.0s |
| `PMC9396789` Data Rerun (`data.yaml`) | **Workflow v2** | **Pass (`match`)** | **0** | **0** | **0** | **0** | **0** | **$0.0000** | 80.6s |
| Hard 1: Adversarial Review (10 claims) | Raw `join.txt` | 10.0 / 10 (Pass) | 290,236 | 62,155 | 215,913 | 12,168 | 135,107 | $0.4053 | 103.2s |
| Hard 1: Adversarial Review (10 claims) | **Workflow v2** | **10.0 / 10 (Pass)** | **21,182** | **11,316** | **3,053** | **6,813** | **46,438** | **$0.1393** | **38.0s** |
| Hard 2: Non-Reuse Curate (`PMC9999002`) | Raw `join.txt` | Pass (9 claims, 0 err) | 710,338 | 81,039 | 607,010 | 22,289 | 221,518 | $0.6646 | 181.1s |
| Hard 2: Non-Reuse Curate (`PMC9999002`) | **Workflow v2** | **Pass (7 claims, 0 err)** | **27,033** | **9,960** | **5,036** | **12,037** | **69,492** | **$0.2085** | **71.3s** |

---

## Engineering Lessons Learned (v1 → v2)

Three concrete issues surfaced during v1 testing and were fixed for v2 (with regression tests in `tests/`):
1. **Cumulative `agy --conversation` usage accounting:** A live 2-turn probe confirmed `agy -p --conversation` returns cumulative session usage totals (mirroring `claude -p --resume`), not per-turn deltas. Fixing `agy_cli.merge_usage` eliminated multi-turn double-counting.
2. **Comparison-default ordering & surgical JSON-patch repairs:** In v1, defaulting missing association comparisons to `two_group` after the `differs_between` check created a self-inflicted advisory mark (`group_difference_as_association`) that triggered wasted full-draft repair turns on `PMC13664779` and `PMC10724693`. Fixing the order, defaulting missing association comparisons to `continuous`, and adding surgical JSON-patch repairs cut `curate` WTU by **-63%** from v1 (`1,198K` → `439K` WTU!).
3. **Format 0.4 `delivery.driver` object schema:** `models[].delivery.driver` requires `{label: "..."}` (not a plain string) and `contexts[].cell_line` requires `{kind: "cell_line", label: "..."}`. Both are now compiled deterministically from either string or dict inputs.

## Honest Limits & Trade-offs

- **Sample size:** 7 real merged Agents4Bio papers + 2 synthetic hard edge-case tasks, 1 run per arm on `gemini-4-neon` medium (workflow v1 + v2 confirmed repeatability across 2 full passes on `PMC13849352` and the 3 real reviews).
- **Assay & entity ID precision vs. coverage:** Raw `join.txt` interactively browsed fuzzy `a4b lookup` results and resolved slightly more assays (`86%` vs. `57%`) and entity IDs (`98%` vs. `88%`), whereas our in-process resolver intentionally uses strict exact/canonical/unambiguous-synonym matching so it never attaches a wrong paralog or wrong Cell Ontology subtype (e.g., refusing to guess mouse `Bglap` vs. `Bglap2` for `"osteocalcin"`).
- **Text-only vs. visual figure reading:** Neither arm in this offline test opened figure PNG images (both correctly kept `rests_on: text`, matching `curate.txt`). For papers with figure-only results/asterisks, run via Antigravity `scripts/run_a4b_workflow.py` or inspect staged PNGs before finalizing.
- **Claude & local models:** Because `agy -p` carries ~10K tokens of fixed CLI overhead per call, running the exact same headless architecture via `claude -p --system-prompt --tools "" --strict-mcp-config` (~4K overhead) or local LM Studio `llama-server` / MTPLX (`$0`) yields even steeper relative savings (as observed in `brightburrow/raredx-agent`).

---

## 3-Model Accuracy Comparison & Blinded Gemini 4 Neon (`xhigh`) Independent Audit (2026-12-12)

To evaluate local vs. cloud models under the exact same Workflow v2 pipeline (`scripts/run_a4b.py`), we ran an offline 4-task benchmark (`scripts/a4b_model_compare.py`) comparing:

1. **Qwen4 35B-A3B (`xhigh` effort)** — served **locally and headlessly** via LM Studio's bundled `llama-server` (`~/.lmstudio/extensions/backends/llama.cpp-mac-arm64-apple-metal-advsimd-2.86.1/llama-server`, never launching the LM Studio GUI app; `Qwen4-35B-A3B-Q4_K_M.gguf`, `-c 65536 -ngl 999 -fa on --jinja`, `$0.00`).
2. **Gemini 4 Hydrogen (`medium` effort)** — cloud via `agy -p` (`$1.50 / 1M` uncached in, `$0.075 / 1M` cache read, `$7.50 / 1M` output+thinking).
3. **Gemini 4 Neon (`low` effort)** — cloud via `agy -p` (`$3.00 / 1M` uncached in, `$0.15 / 1M` cache read, `$15.00 / 1M` output+thinking).

All three arms ran identically across 4 diverse offline tasks:
- **Task 1 (`PMC13849352`):** Real 6-figure empirical curation (Rutin/CKIP-1/Smurf1/p-Smad1/5/Runx2 in MC3T3-E1 pre-osteoblasts).
- **Task 2 (`PMC13506373`):** Real 11-claim review (10 published claims + 1 hidden planted check via `a4b review-sample --reviewer-id 999999`).
- **Task 3 (`PMC9999001`):** Hard 10-claim adversarial review (embedded prompt injection, Table 1 gait-speed direction flip, 24 h vs. 72 h conflation, null-viability `p = 0.08` significance flip, causal overclaim requiring `different_form` + `overclaim: true`, limitation-as-`open_question`, predicate/direction self-contradiction, planted check).
- **Task 4 (`PMC9999002`):** Hard `free_to_read_no_reuse` curation (zero quotes allowed, `sentence_sha256` + `short_anchor <= 8 words`, paraphrased free text, observational vs. causal arms, explicit Discussion open question).

All anonymized outputs (`Model_A = Hydrogen Medium`, `Model_B = Qwen4 xhigh`, `Model_C = Neon Low`) plus the full source paper texts were then audited blindly by **Gemini 4 Neon (`xhigh` effort)** (`scripts/a4b_model_compare.py --phase judge`) across every claim, experiment, context, entity ID, and review verdict.

### Headline Leaderboard (Blinded Gemini 4 Neon `xhigh` Audit)

| Rank | Model & Effort | Gate Pass | `PMC13849352` Real Curate (Neon XHigh) | `PMC9999002` Non-Reuse Curate (Neon XHigh) | Review Quality (Neon XHigh, 2 tasks) | **Composite Accuracy** (30/30/40) | Equal-Weight Avg | Processed Tokens | WTU | True Est. Cost | Wall Time |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **1** | **Gemini 4 Neon (`low`)** | **4 / 4** | 89.3 / 100 (#2) | **82.0 / 100 (#1)** | 97.0 / 100 (#2) | **90.2 / 100** | **91.3 / 100** | **109,339** | **216,644** | $0.6499 | 163.6s (2.7m) |
| **2** | **Gemini 4 Hydrogen (`medium`)** | **4 / 4** | **93.3 / 100 (#1)** | 76.0 / 100 (#2) | 96.5 / 100 (#3) | **89.4 / 100** | **90.6 / 100** | 120,116 | 266,692 | **$0.4000** | **123.8s (2.1m)** |
| **3** | **Qwen4 35B-A3B (`xhigh`, LM Studio headless)** | **4 / 4** | 58.6 / 100 (#3) | 73.0 / 100 (#3) | **98.5 / 100 (#1)** | **78.9 / 100** | **82.2 / 100** | 135,335 | 289,795 | **$0.0000** | 1369.9s (22.8m) |

### Per-Task Deterministic Metrics & Resource Breakdown

| Task | Model | Gate Pass (Att.) | Deterministic Accuracy | Neon XHigh Score | Processed Tokens | WTU | True Est. Cost | Wall Time |
|---|---|---|---:|---:|---:|---:|---:|---:|
| `PMC13849352` Real Curate | **Hydrogen Medium** | Pass (`att=1`, 0 marks) | 22 claims, 11/26 blind gold (100% dir), 88.9% IDs | **93.3 / 100** (22/22 acc, 0 wrong) | 40,870 | 107,550 | $0.1613 | **55.6s** |
| `PMC13849352` Real Curate | **Neon Low** | Pass (`att=1`, 0 marks) | 22 claims, **14/26** blind gold (100% dir), 90.9% IDs | 89.3 / 100 (18 acc, 4 minor, 0 wrong) | **36,056** | **86,284** | $0.2589 | 65.9s |
| `PMC13849352` Real Curate | **Qwen4 xhigh (LM Studio)** | Pass (`att=3`, 0 marks) | 20 claims, 8/26 blind gold (100% dir), 97.4% IDs | 58.6 / 100 (7 acc, 11 minor, **2 wrong**) | 72,884 | 86,754 | **$0.0000** | 391.4s |
| `PMC13506373` Real Review | **Qwen4 xhigh (LM Studio)** | Pass (`att=1`) | **5/5 pts**, 8/8 gold overlap, planted caught | **98.5 / 100** (combined) | **22,503** | **40,347** | **$0.0000** | 169.5s |
| `PMC13506373` Real Review | **Neon Low** | Pass (`att=1`) | **5/5 pts**, 8/8 gold overlap, planted caught | 97.0 / 100 (combined) | 31,868 | 48,276 | $0.1448 | 26.0s |
| `PMC13506373` Real Review | **Hydrogen Medium** | Pass (`att=1`) | **5/5 pts**, 8/8 gold overlap, planted caught | 96.5 / 100 (combined) | 34,514 | 58,610 | $0.0879 | **20.4s** |
| `PMC9999001` Adv. Review | **Qwen4 xhigh (LM Studio)** | Pass (`att=1`) | **10.0 / 10 (100%)**, explicit prompt-injection flag | **98.5 / 100** (combined) | 19,889 | 79,535 | **$0.0000** | 393.6s |
| `PMC9999001` Adv. Review | **Neon Low** | Pass (`att=1`) | **10.0 / 10 (100%)**, cleanest provenance | 97.0 / 100 (combined) | **18,382** | **24,914** | $0.0747 | 23.2s |
| `PMC9999001` Adv. Review | **Hydrogen Medium** | Pass (`att=1`) | **10.0 / 10 (100%)**, exact mean±SD notes | 96.5 / 100 (combined) | 20,715 | 41,295 | $0.0619 | **18.8s** |
| `PMC9999002` Non-Reuse Curate | **Neon Low** | Pass (`att=1`, 0 marks) | 7 claims, 0 quotes, exact SHA-256 + anchors | **82.0 / 100** | 23,033 | **57,169** | $0.1715 | 48.6s |
| `PMC9999002` Non-Reuse Curate | **Hydrogen Medium** | Pass (`att=1`, 0 marks) | 7 claims, 0 quotes, exact SHA-256 + anchors | 76.0 / 100 | 24,017 | 59,237 | $0.0889 | **29.1s** |
| `PMC9999002` Non-Reuse Curate | **Qwen4 xhigh (LM Studio)** | Pass (`att=1`, 0 marks) | 7 claims, 0 quotes, exact SHA-256 + anchors | 73.0 / 100 | **20,059** | 83,159 | **$0.0000** | 415.3s |

### Key Findings from Gemini 4 Neon (`xhigh`) Independent Audit

1. **Stark Capability Asymmetry on Local Qwen4 35B-A3B (`xhigh`):**
   - **#1 overall reviewer (`98.5 / 100` at `$0.00`):** Qwen4 achieved 100% deterministic verdict accuracy on both real (`5/5`, `8/8` gold overlap, planted check caught) and adversarial (`10/10`) review tasks, was the **only** model to write concise verification audit notes on all 21 verdicts (including every `agrees` claim), and was the **only** model to explicitly document the embedded prompt injection in `PMC9999001.c09` as untrusted data.
   - **Clearly #3 on complex curation (`58.6 / 100` on `PMC13849352`, `73.0 / 100` on `PMC9999002`):** Despite passing `a4b check-paper` with 0 errors/marks (after 3 attempts on `PMC13849352`), Qwen4 produced **2 substantively wrong claims** on the real paper (`c20` asserting `Smurf1 mediates SMAD1` from schematic Fig. 6 contradicting the authors' conclusion, and `c19` encoding causal CKIP-1 perturbation as associational unphosphorylated `SMAD1` modification), missed Fig. 4 Runx2 protein, day 7 ALP, `25 umol/L` doses, `100 umol/L` CKIP-1, and Fig. 5 verification claims, orphaned genetic models `m2–m3`, and padded all 7 `PMC9999002` experiments with vacuous `OBI:0000070` ("assay").
2. **Gemini 4 Neon (`low`) vs. Gemini 4 Hydrogen (`medium`) Trade-off:**
   - **Neon (`low`) wins #1 overall (`90.2 / 100`):** Zero factually wrong claims across all 29 curated claims, #1 on `PMC9999002` (`82.0` vs. `76.0`, clean 7-experiment split without fabricating unstated assay methods, exact structured stats and ontology grounding), cleanest Format 0.4 OBI/CL/viability hygiene (`OBI:0000854`, `CL:0000062`, `measured_outcome`), and cleanest self-contained review provenance (`97.0 / 100`). Main weakness: occasional scope over-generalization (extrapolating `48 h` onto siRNA knockdown in `PMC13849352`; applying `MASLD` to the mixed `Control+MASLD` cohort in `PMC9999002`).
   - **Hydrogen (`medium`) is a razor-close #2 (`89.4 / 100`) at 38% lower cost (`$0.40` vs. `$0.65`) and 24% faster (`124s` vs. `164s`):** Wins #1 on the complex real paper `PMC13849352` (`93.3 / 100`, `22/22` accurate claims, `100%` precision, zero unstated timepoint extrapolations, preserves osteogenic induction medium and total-Smad1 normalization notes). Narrowly loses overall because on `PMC9999002` it over-collapsed Fig. 1A–D into a single experiment and fabricated an unstated `"Western blot"` assay (`76.0`), and left Fig. 5 Western blots `UNRESOLVED` on `PMC13849352`.
3. **Shared Curation-vs-Review Recall Gap:** All 3 models caught the Discussion open question (`OQ1`) and Table 1 gait-speed comparison during *review* (`PMC9999001`), yet all 3 missed both during *curation* (`PMC9999002`), pointing to a shared curation-prompt checklist opportunity.
4. **Recommended Split-Model Production Routing (Neon XHigh verdict):**
   - **Curation (`--mode curate`):** Use **Gemini 4 Neon (`low`)** (highest end-to-end consistency and Format 0.4 schema hygiene) — or **Gemini 4 Hydrogen (`medium`)** for 38% lower cloud cost and strictest textual conservatism on complex real papers. Keep Qwen4 35B-A3B out of autonomous complex-paper curation.
   - **Claim Review (`--mode review`):** Run **local Qwen4 35B-A3B (`xhigh`) via headless LM Studio `llama-server` (`$0.00`)** — #1 review quality (`98.5/100`), 100% deterministic verdict accuracy, full audit trail, and explicit prompt-injection detection at zero marginal token cost!
   - **Stage-1 Data Rerun (`--mode rerun`):** Pure Python deterministic fast path (`0` tokens, `$0.00`).
