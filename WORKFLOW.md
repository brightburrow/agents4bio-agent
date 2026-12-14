# Agents for Biology (`agents4bio-agent`) — Runbook

A token-efficient, model-switch-safe workspace and A/B benchmark toolkit for contributing to [Agents for Biology](https://agents4bio.com) (`Harlan144/Agents4Bio`).

## Directory Layout

- `AGENTS.md` — always-on workspace rules, safety & licensing gates, token-efficiency invariants. `CLAUDE.md` imports it.
- `.agents/skills/agents4bio-worker/` — worker SOP (`SKILL.md`) and compact reader rubrics (`references/curate-rubric.md`, `references/review-rubric.md`).
- `scripts/a4b_env.py` — locates the `a4b` venv, `Agents4Bio` repo, shared `A4B_REGISTRY_INDEX`, external paper cache (strictly outside git), and upstream pin verification (`upstream_pin.json`).
- `scripts/a4b_digest.py` — converts checker text (`PMC<id>.txt`) into sentence-numbered `[S1]..[SN]` compact digests (stripping boilerplate), computes main figure/table coverage maps via `a4b.completeness`, and prepares context-enriched review packets from `a4b review-sample`.
- `scripts/a4b_builder.py` — deterministic Format 0.4 compiler: auto-generates `paper.yaml` from PMC XML metadata, resolves canonical ontology IDs in one in-process `a4b.registry.Registry` load, grounds `sentence_ids` to exact verbatim quotes (`open_access_reuse`) or `sentence_sha256`+`short_anchor` (`free_to_read_no_reuse`/`closed_access`), normalizes Format 0.4 schema traps, runs `a4b check-paper` / `a4b check-review` / `a4b reproduce-data` + `a4b check-data`.
- `scripts/agy_cli.py`, `scripts/claude_cli.py`, `scripts/gemini_handoff_cli.py`, `scripts/local_llm.py` — bare headless reader backends (Gemini via `agy -p` or Gemini Web `agy-gemini-handoff` Chat mode with automatic tab cleanup & fail-fast human/quota gates, Claude via `claude -p`, local LM Studio headless `llama-server` auto-launch via `~/.lmstudio/extensions/backends/` without opening the LM Studio GUI app, and MTPLX).
- `scripts/helper.py` — safe, logged CLI wrappers (`check-a4b`, `check-local`, `prep`, `build`, `review-prep`, `review-build`, `rerun`, `stats`, plus consent-gated PR helpers).
- `scripts/run_a4b.py`, `scripts/a4b_loop.py` — headless runner supporting `--mode curate|review|rerun|loop` (autonomous split-model loop mixing 3 curations per 1 local review + optional 0-token reruns, PR spacing, `state/stop_requested`, `--max-cost-usd` budget cap, circuit breaker, and `state/loop_status.json`) with surgical 1-2 turn repair, plus `--keep-server`, `--no-launch`, and `--allow-sleep` for local backends.
- `scripts/run_a4b_workflow.py` — Antigravity App `run_workflow` script (fresh agent per paper/review using `helper.py` + compact rubrics).
- `scripts/benchmark.py` — Cost-Weighted Token Units (`WTU = uncached_in + 0.05*cache_read + 5.0*output`) and API-equivalent USD reporter.
- `scripts/a4b_kit.py`, `scripts/a4b_hard_eval.py`, `scripts/a4b_model_compare.py` — offline A/B benchmark suites (`run_a4b.py` vs. raw `join.txt` and 3-model local-vs-cloud comparison with blinded Neon `xhigh` audit).
- `tests/` — local unit test suite (41 tests; no network, no LLM calls; uses the local `vendor/Agents4Bio` SDK and cached registry index from setup).
- `docs/RESULTS.md` — full measured A/B and 3-model benchmark analysis.
- `results/` — raw sanitized benchmark JSON/JSONL logs, blinded Gemini 4 Neon (`xhigh`) audit, and generated Format 0.4 YAML outputs (indexed in `results/README.md`).

## Quick Start

```bash
cp state/config.example.json state/config.json             # edit github_login, github_user_id, owner_approved
python3 scripts/helper.py check-a4b                        # verify a4b SDK, registry index, and upstream pin
python3 scripts/helper.py check-local --backend lmstudio   # verify headless LM Studio llama-server & GGUF
.venv/bin/python -m unittest discover -s tests -v          # 41 local unit tests (no network, no LLM calls)
python3 scripts/a4b_kit.py run --backend agy               # offline A/B test vs raw join.txt
python3 scripts/a4b_model_compare.py --phase all           # 3-model local vs cloud + Neon XHigh audit
```

## Recommended Split-Model Routing

Per the blinded Gemini 4 Neon (`xhigh`) audit in `docs/RESULTS.md`:
- **Curation (`curate`):** `--backend agy --model gemini-4-neon --effort low` (highest overall accuracy `90.2/100`, cleanest Format 0.4 ontology/experiment hygiene) or `--model gemini-4-hydrogen --effort medium` (`89.4/100`, `#1` on real 6-fig paper at `93.3/100`, 38% lower cloud cost).
- **Claim Review (`review`):** `--backend lmstudio --effort xhigh` (headless `llama-server` serving `Qwen4-35B-A3B`, `#1` review quality at `98.5/100`, 100% deterministic accuracy, explicit prompt-injection flagging, `$0.00`).
- **Stage-1 Data Rerun (`rerun`):** Pure Python deterministic fast path (`0` tokens, `$0.00`).
