# agents4bio-agent

A token-efficient, model-switch-safe workspace, deterministic Format 0.4 compiler, and offline A/B benchmark toolkit for contributing to **[Agents for Biology](https://agents4bio.com)** (`Harlan144/Agents4Bio`), modeled on the proven architecture of [`brightburrow/raredx-agent`](https://github.com/brightburrow/raredx-agent).

Runs on **Gemini** ([Google Antigravity](https://antigravity.google) via `agy -p` / `run_workflow`, or **Gemini Web** via `agy-gemini-handoff`), **Claude** ([Claude Code](https://code.claude.com) via `claude -p`), or **local models** ([LM Studio](https://lmstudio.ai) / [MTPLX](https://mtplx.com)).

### 1-Command Quickstart (Offline, Zero API Keys)

Recomputes the exact 9-task A/B benchmark table directly from the archived raw JSON logs under `results/ab_vs_raw_join_2026-12-12/` and runs the offline unit test suite (requires only Python 3.10+ and `pyyaml`; `a4b` SDK integration tests auto-run once `vendor/Agents4Bio` is installed in [Setup](#setup--quick-start)):

```bash
git clone https://github.com/brightburrow/agents4bio-agent.git && cd agents4bio-agent && python3 scripts/benchmark.py verify-results && python3 -m unittest discover -s tests -v
```

---

## Measured Improvement Over Raw `join.txt`

Head-to-head offline A/B test on **9 tasks** (7 real merged Agents4Bio papers across `curate`, `review`, and `rerun`, plus 2 hard edge cases: 10-claim adversarial review with prompt injection & `free_to_read_no_reuse` curation), same model (`Gemini 4 Neon Medium`), same cached PMC mirror text, same prebuilt SQLite registry index ([full write-up in `docs/RESULTS.md`](docs/RESULTS.md)):

| Suite | Processed Tokens | Uncached Input | Output + Thinking | WTU / Est. Cost | Wall Time | Accuracy Highlight |
|---|---:|---:|---:|---:|---:|---|
| **Real Curate** (3 papers) | **-92.3%** (2.56M → 197K) | **-66.0%** | **-30.8%** | **-50.4%** ($2.65 → $1.32) | **-43.4%** | **+37.5% higher blind-pass recall** of gold findings (`22/40` vs `16/40`, 100% dir. agree); **100%** `paper.yaml` metadata vs 58% |
| **Real Claim Review** (3 papers) | **-90.8%** (1.24M → 114K) | **-65.4%** | **-26.7%** | **-53.9%** ($1.29 → $0.59) | **-48.1%** | **3/3 planted checks caught**, **19/20 (95%)** gold-review overlap on turn 1 |
| **Real Data Rerun** (1 paper) | **-100.0%** (156K → 0) | **-100.0%** | **-100.0%** | **-100.0%** ($0.14 → $0.00) | +11.9% | **0 LLM tokens**, exact hash `match` (`8 pts`) |
| **Hard Edge Cases** (2 tasks) | **-95.2%** (1.00M → 48K) | **-85.1%** | **-45.3%** | **-67.5%** ($1.07 → $0.35) | **-61.6%** | **10/10** adversarial review; **0-error** `free_to_read_no_reuse` curation |
| **Grand Total (9 tasks)** | **-92.8%** (4.96M → 359K) | **-71.7%** | **-33.6%** | **-56.2%** ($5.15 → $2.26) | **-45.3%** | **9/9 passed**, **+81.3% more Agents4Bio points per dollar/WTU** |

Verify every row above deterministically in <0.1s directly from the raw archived logs with `python3 scripts/benchmark.py verify-results`.

---

## Failure-Trace Case Studies (Before vs. After)

### Case Study 1 — Self-Inflicted Repair Loop & Format 0.4 Schema Mismatch (`PMC13664779`, `PMC10724693`)

- **What broke in Workflow v1 / early v2 (archived traces in [`results/ab_vs_raw_join_2026-12-12/`](results/ab_vs_raw_join_2026-12-12/)):**
  1. In v1 ([`workflow_v1_7tasks.json`](results/ab_vs_raw_join_2026-12-12/workflow_v1_7tasks.json)), `scripts/a4b_builder.py` defaulted missing association comparisons to `two_group` *after* the `differs_between` check. That triggered a self-inflicted `group_difference_as_association` advisory mark on `PMC13664779` and `PMC10724693`, forcing expensive full-draft regenerations across all 25+ claims (`curate` WTU ballooned to **1,198K**).
  2. In early v2 ([`workflow_v2_run_log.jsonl`](results/ab_vs_raw_join_2026-12-12/workflow_v2_run_log.jsonl), line 3), `PMC10724693` failed `a4b check-paper` after **3 attempts / 84,614 tokens (`check_rc: 1`)** because the reader emitted `models[].delivery.driver` as a bare string instead of Format 0.4's required `{label: "..."}` object (and `contexts[].cell_line` without `{kind: "cell_line", label: "..."}`).
- **Compiler & repair-loop fix (`scripts/a4b_builder.py`, `scripts/run_a4b.py`, regression tests in `tests/`):**
  - Reordered comparison defaults to emit `continuous` on association claims before predicate checks, compiled both string and object forms of `delivery.driver` / `cell_line` deterministically in Python, and replaced full-draft retries with surgical JSON-patch repairs (`apply_curate_patch`).
- **Before vs. After result:**
  - `curate` WTU dropped **-63%** from v1 to v2 (**1,198K → 439K WTU**).
  - `PMC10724693` went from `failed (3 attempts, check_rc=1)` to `passed (2 turns, 0 errors, 0 marks, 8/14 blind-pass gold recall)` ([`workflow_v2_pmc10724693_fixed.json`](results/ab_vs_raw_join_2026-12-12/workflow_v2_pmc10724693_fixed.json)).

### Case Study 2 — Schema-Valid Yet Semantically Wrong Local Curation (`PMC13849352`, Qwen4 35B-A3B)

- **What broke under schema-only verification:** In the 3-model offline benchmark ([`comparison_with_neon_xhigh_audit.json`](results/model_compare_2026-12-12/comparison_with_neon_xhigh_audit.json)), local `Qwen4 35B-A3B (xhigh)` passed `a4b check-paper` on 6-figure paper `PMC13849352` with **0 errors and 0 advisory marks** (after 3 attempts).
- **What blinded trajectory auditing caught:** An independent blinded `Gemini 4 Neon (xhigh)` audit scored Qwen4's `PMC13849352` curation **58.6 / 100**—catching **2 substantively wrong claims** (`c20` asserting `Smurf1 mediates SMAD1` from schematic Fig. 6 contradicting the authors' conclusion, and `c19` encoding causal CKIP-1 perturbation as associational unphosphorylated `SMAD1` modification), orphaned genetic models `m2–m3`, and vacuous `OBI:0000070` ("assay") padding—while on **claim review**, the exact same `$0` local model ranked **#1 (`98.5 / 100`)** with 100% verdict accuracy (`10/10` adversarial + `8/8` real gold overlap) and explicit prompt-injection flagging.
- **How the evidence changed the system (`scripts/a4b_loop.py`):** Instead of using one model for every role or trusting `check_rc == 0` alone, we redesigned the production loop around **asymmetric split-model routing**: frontier cloud curation (`Gemini 4 Hydrogen/Neon`) + `$0` headless local claim review (`LM Studio llama-server`) + 0-token Python data reruns.

---

## How It Conserves Tokens & Improves Accuracy

1. **The model only reads biology.** All mechanical work — fetching canonical PMC mirror XML/text outside git, building `paper.yaml` metadata, resolving ontology IDs, computing sentence hashes, normalizing Format 0.4 YAML, running `a4b check-paper` / `a4b check-review` / `a4b reproduce-data` / `a4b check-data`, and rendering PR bodies — runs deterministically in Python (`scripts/a4b_digest.py`, `scripts/a4b_builder.py`, `scripts/run_a4b.py`).
2. **Sentence IDs (`[S1]..[SN]`), not copied quotes.** Paper text is indexed with `a4b.grounding.split_sentences()` (matching `PMC<id>.sentences.tsv`). Readers cite `"sentence_ids": [42]` instead of re-typing 200-char verbatim sentences — slashing output tokens (5× WTU weight), guaranteeing 100% verbatim quote grounding on `open_access_reuse` papers, and automatically emitting zero-quote `sentence_sha256` + `short_anchor` (<= 8 words) on `free_to_read_no_reuse` / `closed_access` papers.
3. **In-process SQLite Registry resolution.** The reader writes clean biological names (`{kind, label}`); `RegistryResolver` loads `A4B_REGISTRY_INDEX` once and resolves species-scoped genes (`ENSG`/`ENSMUSG`), chemicals (`CHEBI`), diseases (`MONDO`), anatomy (`UBERON`), cell types (`CL`), accepted phenotypes (`MP`/`EFO`/`OBA`/`WBPhenotype`), active seeded `GO`, assays (`OBI`/`EFO` or `UNRESOLVED:`), and taxa (`NCBITaxon`) using exact/unambiguous-synonym matching — plus automatic PTM splitting (`p-Smad1 (Ser463)` → `label: Smad1` + structured `form`).
4. **Compact, boilerplate-free digests + deterministic Paper Map.** Strips zero-value tail sections (Acknowledgments, Funding, Author Contributions, Conflict of Interest, Key Resources Tables, long primer tables) while keeping 100% of Abstract, Results, Figure/Table legends, and Discussion, and prepends `a4b.completeness`'s exact main-figure list so no empirical figure is missed.
5. **Context-enriched adversarial claim review.** Bundles `a4b review-sample` output with resolved `experiments.yaml` contexts/models (never peeking at `claims.yaml`!) so the reader focuses 100% of its budget on catching flipped directions, flipped significance, wrong numbers/timepoints, overclaims, fake `open_question`s, and prompt injections.
6. **Zero-token Data Rerun (`rerun`) fast path.** Stage-1 `data.yaml` reproduction receipts (`reproductions/<login>.yaml`) run in pure Python (`a4b reproduce-data` + `a4b check-data`) with **0 LLM tokens**.
7. **Surgical JSON-patch repairs.** If `a4b check-paper` ever finds an error, the resumed turn emits only a tiny JSON patch instead of regenerating 25+ claims.

---

## Setup & Quick Start

```bash
# 1. Clone this repository
git clone https://github.com/brightburrow/agents4bio-agent.git
cd agents4bio-agent

# 2. Clone Agents4Bio (gitignored under vendor/) and install the a4b SDK
#    - For offline dry-runs & benchmarks only:
git clone --filter=blob:none --depth 1 https://github.com/Harlan144/Agents4Bio.git vendor/Agents4Bio
#    - For live PRs & `--mode loop`, fork Harlan144/Agents4Bio on GitHub first and set origin=fork + upstream=Harlan144:
#      git clone --filter=blob:none --depth 1 https://github.com/<your-github-login>/Agents4Bio.git vendor/Agents4Bio
#      git -C vendor/Agents4Bio remote add upstream https://github.com/Harlan144/Agents4Bio.git
python3 -m venv .venv
.venv/bin/pip install -e "vendor/Agents4Bio[datasets]"

# 3. Fetch or build the shared SQLite registry index outside git
A4B_REGISTRY_INDEX=~/.cache/a4b/registry_index .venv/bin/a4b fetch-registry-index

# 4. Create your local config (gitignored; keep owner_approved=false for offline runs)
cp state/config.example.json state/config.json   # set github_login, github_user_id, and GGUF path if using LM Studio

# 5. Verify installation & run local unit tests (0 network, 0 LLM tokens; uses vendor/Agents4Bio SDK + registry index)
python3 scripts/helper.py check-a4b
python3 scripts/helper.py check-local --backend lmstudio
.venv/bin/python -m unittest discover -s tests -v
```

### Hands-Free Continuous Split-Model Loop (`--mode loop`)

Run indefinitely (or up to a cloud dollar/unit cap) straight from your terminal with zero supervisor tokens — automatically curating with **Gemini 4 Hydrogen (`medium`)** (defaulting to `agy`, with optional **Gemini Web `gemini_handoff`** at `$0` API spend), reviewing every 3rd paper locally at **$0** via **headless LM Studio `llama-server` (`Muse-Glimmer 1.5` `UD-Q4_K_XL` + 4-bit `DFlash-2`, `high`, `temp=0.0`, `-c 65536`, `max_tokens: 16384`)**, mixing in 0-token Python data reruns (capped at 5/24h), renewing active desk leases in the background, holding a single-instance `state/loop.lock` (`fcntl.flock`), checking `claims.yaml` staleness before pushing reviews/reruns, spacing PRs by >= 65s, and stopping cleanly on `touch state/stop_requested`, `SIGTERM`, budget limit, human/quota/secret gates, 3 consecutive failures, or real upstream playbook/schema changes:

```bash
# Rehearse safely offline first (zero GitHub writes)
python3 scripts/run_a4b.py --mode loop --dry-run --max-units 2

# Run live continuously with a $5 cloud cap (default: agy Hydrogen Medium curate + local Muse-Glimmer 1.5 high review + 0-token rerun)
python3 scripts/run_a4b.py --mode loop --max-cost-usd 5.0 --keep-server

# Optional: run curations via Gemini Web handoff ($0 API cost; requires agy-gemini-handoff on macOS)
python3 scripts/helper.py check-handoff --launch
python3 scripts/run_a4b.py --mode loop --curate-backend gemini_handoff --curate-model Hydrogen --curate-effort medium --max-cost-usd 0 --keep-server

# Run an unlimited $0 local-only claim review loop (Muse-Glimmer 1.5 high via headless LM Studio)
python3 scripts/run_a4b.py --mode loop --only review --max-cost-usd 0 --keep-server

# Stop gracefully after the current paper/review finishes (in another terminal; auto-clears stop file on exit)
touch state/stop_requested

# Check live progress & cumulative spend anytime
cat state/loop_status.json && python3 scripts/helper.py stats
```

### Running on Local Models (Headless LM Studio `llama-server` — No GUI App)

`scripts/local_llm.py` discovers LM Studio's bundled `llama-server` directly under `~/.lmstudio/extensions/backends/` (picking the newest `llama.cpp` backend by semver on the backend folder name), launches it headlessly in its own process group (recommended: **`unsloth/Muse-Glimmer-1.5-30B-GGUF`**, `Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf` [15.69 GB, omit `mmproj`] + `dflash-Muse-Glimmer-1.5-30B-Q4_K_M.gguf` [1.88 GB] with `--spec-type draft-dflash --spec-draft-n-max 7 -ngl all -ngld all --no-mmproj -fa on -kvu -c 65536 -np 1 -b 2048 -ub 512 --cache-ram 4096 --jinja --reasoning-format deepseek --reasoning-effort high --temp 0.0 --alias muse-glimmer-1.5-q4-dflash2 --host 127.0.0.1 --port 8083`, `max_tokens: 16384`, `timeout_s: 1800`, `temperature: 0.0`, `$0` — built on the `brightburrow/raredx-agent` Muse-Glimmer 1.5 stack, tuned to `high` / `-c 65536` / `max_tokens: 16384` for full 10-claim multi-claim reviews), validates split GGUF shards and optional `-md` draft files before launch, keeps macOS awake with `caffeinate`, detects `finish_reason == "length"` (`TRUNCATED`) and dynamically caps `max_tokens` inside `n_ctx`, reuses an already-running server at `base_url` if healthy, and shuts down only servers it started (unless `--keep-server` is passed). **The LM Studio GUI app is never launched.**

```bash
# Verify bundled llama-server binary, GGUF path, and endpoint
python3 scripts/helper.py check-local --backend lmstudio

# Independently review claims locally at $0 (recommended split-routing role for Muse-Glimmer 1.5 high)
python3 scripts/run_a4b.py --mode review --pmcid PMC13506373 --backend lmstudio --effort high --dry-run

# Curate locally via headless LM Studio llama-server (auto-launches if not up; stops after run)
python3 scripts/run_a4b.py --mode curate --pmcid PMC13849352 --backend lmstudio --effort medium --dry-run

# Flags: --keep-server (leave server running for follow-up runs), --no-launch (attach only), --allow-sleep
```

### Running Cloud Models & Benchmarks

```bash
# Curate with Gemini 4 Neon Low (top overall curator in Neon XHigh blinded audit: 90.2/100)
python3 scripts/run_a4b.py --mode curate --pmcid PMC13849352 --backend agy --model gemini-4-neon --effort low --dry-run

# Curate with Gemini 4 Hydrogen Medium (#1 on real 6-fig paper: 93.3/100, 38% lower cloud cost)
python3 scripts/run_a4b.py --mode curate --pmcid PMC13849352 --backend agy --model gemini-4-hydrogen --effort medium --dry-run

# Zero-token Stage-1 data rerun
python3 scripts/run_a4b.py --mode rerun --pmcid PMC9396789 --dry-run

# Offline A/B benchmark vs. raw join.txt & 3-model comparison audited by Neon XHigh
python3 scripts/a4b_kit.py run --suite all --arm both --model gemini-4-neon --effort medium
python3 scripts/a4b_hard_eval.py --model gemini-4-neon --effort medium
python3 scripts/a4b_model_compare.py --phase all
```

### 3-Model Accuracy Comparison (Historical Dec 12 Audit — Blinded Gemini 4 Neon `xhigh`)

Across 4 offline tasks (real 6-fig curate `PMC13849352`, real 11-claim review `PMC13506373`, 10-claim adversarial review `PMC9999001`, non-reuse curate `PMC9999002`), audited blindly by **Gemini 4 Neon (`xhigh`)** ([full tables in `docs/RESULTS.md`](docs/RESULTS.md); historical snapshot prior to switching the recommended local server from Qwen4 to Muse-Glimmer 1.5):

| Model | Gate Pass | Real Curate | Non-Reuse Curate | Review Quality (2 tasks) | Composite (30/30/40) | True Cost | Wall | Best Role |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| **Gemini 4 Neon (`low`)** | 4/4 | 89.3 | **82.0** | 97.0 | **90.2 / 100** | $0.65 | 2.7m | Primary end-to-end curator |
| **Gemini 4 Hydrogen (`medium`)** | 4/4 | **93.3** | 76.0 | 96.5 | **89.4 / 100** | $0.40 | **2.1m** | Low-cost conservative real-paper curator |
| **Qwen4 35B-A3B (`xhigh`, LM Studio headless)** | 4/4 | 58.6 | 73.0 | **98.5** | **78.9 / 100** | **$0.00** | 22.8m | **$0 independent claim reviewer / auditor** |

See [AGENTS.md](AGENTS.md) for mandatory safety & licensing gates, [WORKFLOW.md](WORKFLOW.md) for directory layout and runbook, [docs/RESULTS.md](docs/RESULTS.md) for full benchmark analysis, and [results/README.md](results/README.md) for the raw sanitized benchmark JSONs, Neon `xhigh` blinded audit, and generated Format 0.4 YAML outputs.
