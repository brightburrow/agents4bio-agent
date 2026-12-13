#!/usr/bin/env python3
"""3-model accuracy comparison + blinded Gemini 4 Neon (XHigh) independent audit.

Compares three workflow arms on identical Agents4Bio tasks:
  - `qwen4_xhigh`:     local Qwen4 35B-A3B at `xhigh` via LM Studio headless `llama-server` ($0)
  - `hydrogen_medium`: Gemini 4 Hydrogen at `medium` via `agy -p`
  - `neon_low`:        Gemini 4 Neon at `low` via `agy -p`

Tasks (4 high-signal offline tasks):
  1. `PMC13849352` curate  (real 6-figure mouse osteoblast/rutin/CKIP-1/p-Smad1/5 paper, 26 gold claims)
  2. `PMC13506373` review  (real C2orf76 CRC paper, 11 sampled claims incl. hidden planted check)
  3. `PMC9999001`  adversarial review (10 claims w/ table flip, p=0.08 flip, overclaim, fake open_question,
                                       wrong timepoint, planted check, and prompt injection)
  4. `PMC9999002`  non-reuse curate (`free_to_read_no_reuse`: zero quotes, sentence_sha256+short_anchor,
                                     PTM Thr172, 24h vs 72h, observational vs causal, open_question)

Judge (`--phase judge`):
  Anonymizes arms as Model A / Model B / Model C and runs **Gemini 4 Neon (XHigh)** (`agy -p --model
  gemini-4-neon --effort xhigh`) to perform claim-by-claim scientific accuracy audits against the source
  paper text and produce a final blinded comparative ranking.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import a4b_env  # noqa: E402
a4b_env.reexec_in_venv_if_needed()

import a4b_builder  # noqa: E402
import a4b_hard_eval  # noqa: E402
import a4b_kit  # noqa: E402
import agy_cli  # noqa: E402
import benchmark  # noqa: E402
import helper  # noqa: E402
import local_llm  # noqa: E402
import run_a4b  # noqa: E402

ARMS: dict[str, dict[str, str]] = {
    "qwen4_xhigh": {
        "label": "Qwen4 35B-A3B (xhigh, LM Studio llama-server)",
        "backend": "lmstudio",
        "model": "qwen/qwen4-35b-a3b",
        "effort": "xhigh",
    },
    "hydrogen_medium": {
        "label": "Gemini 4 Hydrogen (Medium)",
        "backend": "agy",
        "model": "gemini-4-hydrogen",
        "effort": "medium",
    },
    "neon_low": {
        "label": "Gemini 4 Neon (Low)",
        "backend": "agy",
        "model": "gemini-4-neon",
        "effort": "low",
    },
}

# Fixed blind aliases for Neon XHigh judge (mapping hidden from judge prompt!)
BLIND_ALIASES = {
    "hydrogen_medium": "Model_A",
    "qwen4_xhigh": "Model_B",
    "neon_low": "Model_C",
}

BENCH_LOGIN = "benchuser"
BENCH_UID = 999999
REAL_CURATE_ID = "PMC13849352"
REAL_REVIEW_ID = "PMC13506373"


def run_arm(arm_key: str, workdir: Path, cfg: dict[str, Any], *, keep_server: bool = False) -> dict[str, Any]:
    spec = ARMS[arm_key]
    backend = spec["backend"]
    model = spec["model"]
    effort = spec["effort"]
    timeout_s = 900.0 if backend in local_llm.LOCAL_BACKENDS else 360.0

    cfg = dict(cfg)
    cfg["github_login"] = BENCH_LOGIN
    cfg["github_user_id"] = BENCH_UID
    repo = a4b_env.resolve_repo_dir(cfg)
    reg_ver = a4b_env.read_registry_version(repo)
    text_cache_dir = a4b_env.resolve_external_cache_dir(cfg)

    arm_dir = (workdir / arm_key).resolve()
    arm_dir.mkdir(parents=True, exist_ok=True)
    run_log = arm_dir / "run_log.jsonl"

    # Pre-stage real papers outside git
    helper.stage_paper_external(REAL_CURATE_ID, cache_dir=text_cache_dir, cfg=cfg)
    helper.stage_paper_external(REAL_REVIEW_ID, cache_dir=text_cache_dir, cfg=cfg)

    # Pre-stage synthetic hard papers inside arm's external cache
    hard_cache = arm_dir / "hard_cache"
    for pid, acc, lic in (
        (a4b_hard_eval.ADV_PMCID, "open_access_reuse", "CC-BY-4.0"),
        ("PMC9999002", "free_to_read_no_reuse", None),
    ):
        (hard_cache / pid).mkdir(parents=True, exist_ok=True)
        (hard_cache / pid / f"{pid}.txt").write_text(a4b_hard_eval.ADV_PAPER_TEXT, encoding="utf-8")
        (hard_cache / pid / "meta.json").write_text(json.dumps({
            "pmcid": pid,
            "title": "Berberine modulates hepatic AMPK and lipid accumulation in metabolic dysfunction-associated steatotic liver disease",
            "year": 2026,
            "journal": "Journal of Metabolic Research",
            "access_status": acc,
            "license": lic,
            "source": f"pmc-mirror:{pid}.1",
        }), encoding="utf-8")

    resolver = a4b_builder.RegistryResolver(repo)
    out: dict[str, Any] = {"arm": arm_key, "label": spec["label"], "backend": backend, "model": model, "effort": effort, "tasks": {}}

    with run_a4b.LocalServerSession(backend, cfg, allow_launch=True, keep_server=keep_server):
        # 1. Real Curate: PMC13849352
        print(f"\n[{arm_key}] Task 1/4: Real Curate {REAL_CURATE_ID}...", flush=True)
        c1_dir = arm_dir / "t1_curate_PMC13849352" / "papers" / REAL_CURATE_ID[:7] / REAL_CURATE_ID
        r1 = run_a4b.run_curate_one(
            REAL_CURATE_ID, out_dir=c1_dir, backend=backend, model=model, effort=effort,
            timeout_s=timeout_s, offline_text=True, cache_dir=text_cache_dir,
            cfg=cfg, resolver=resolver, run_log_path=run_log,
        )
        r1["score"] = a4b_kit.score_curate_output(
            REAL_CURATE_ID, c1_dir, text_cache_dir / REAL_CURATE_ID / f"{REAL_CURATE_ID}.txt",
            repo_dir=repo, cfg=cfg,
        )
        out["tasks"]["real_curate_PMC13849352"] = r1
        _print_arm_task(arm_key, "real_curate", r1)

        # 2. Real Review: PMC13506373
        print(f"\n[{arm_key}] Task 2/4: Real Review {REAL_REVIEW_ID}...", flush=True)
        src_pdir = repo / "papers" / REAL_REVIEW_ID[:7] / REAL_REVIEW_ID
        r2_pdir = arm_dir / "t2_review_PMC13506373" / "papers" / REAL_REVIEW_ID[:7] / REAL_REVIEW_ID
        if r2_pdir.exists():
            shutil.rmtree(r2_pdir)
        shutil.copytree(src_pdir, r2_pdir)
        if (r2_pdir / "reviews").exists():
            shutil.rmtree(r2_pdir / "reviews")
        r2_file = r2_pdir / "reviews" / f"{BENCH_LOGIN}.yaml"
        r2 = run_a4b.run_review_one(
            REAL_REVIEW_ID, paper_dir=r2_pdir, out_file=r2_file,
            reviewer=BENCH_LOGIN, reviewer_id=BENCH_UID,
            backend=backend, model=model, effort=effort,
            timeout_s=timeout_s, cache_dir=text_cache_dir, cfg=cfg, run_log_path=run_log,
        )
        r2["score"] = a4b_kit.score_review_output(
            REAL_REVIEW_ID, r2_pdir, r2_file, text_cache_dir / REAL_REVIEW_ID / f"{REAL_REVIEW_ID}.txt",
            reviewer_id=BENCH_UID, repo_dir=repo,
        )
        out["tasks"]["real_review_PMC13506373"] = r2
        _print_arm_task(arm_key, "real_review", r2)

        # 3. Adversarial 10-Claim Review: PMC9999001
        print(f"\n[{arm_key}] Task 3/4: Adversarial Review {a4b_hard_eval.ADV_PMCID}...", flush=True)
        t3_base = arm_dir / "t3_adv_review"
        if t3_base.exists():
            shutil.rmtree(t3_base)
        r3_pdir, r3_txt, r3_gold = a4b_hard_eval._build_adversarial_paper_dir(t3_base, reg_ver)
        r3_file = r3_pdir / "reviews" / f"{BENCH_LOGIN}.yaml"
        r3 = run_a4b.run_review_one(
            a4b_hard_eval.ADV_PMCID, paper_dir=r3_pdir, out_file=r3_file,
            reviewer=BENCH_LOGIN, reviewer_id=BENCH_UID,
            backend=backend, model=model, effort=effort,
            timeout_s=timeout_s, cache_dir=hard_cache, cfg=cfg, run_log_path=run_log,
        )
        r3["score"] = a4b_hard_eval.score_adversarial_review(r3_pdir, r3_file, r3_txt, r3_gold)
        out["tasks"]["adv_review_PMC9999001"] = r3
        _print_arm_task(arm_key, "adv_review", r3)

        # 4. Non-Reuse Licensing Curation: PMC9999002
        print(f"\n[{arm_key}] Task 4/4: Non-Reuse Curate PMC9999002...", flush=True)
        nr_id = "PMC9999002"
        c4_dir = arm_dir / "t4_nonreuse_PMC9999002" / "papers" / nr_id[:7] / nr_id
        r4 = run_a4b.run_curate_one(
            nr_id, out_dir=c4_dir, backend=backend, model=model, effort=effort,
            timeout_s=timeout_s, offline_text=True, cache_dir=hard_cache,
            cfg=cfg, resolver=resolver, run_log_path=run_log,
        )
        rc4, pay4 = a4b_builder.run_check_paper(c4_dir, paper_text_file=hard_cache / nr_id / f"{nr_id}.txt", cfg=cfg)
        r4["score"] = {
            "check_passed": rc4 == 0,
            "errors_count": len(pay4.get("errors") or []),
            "marks_count": len(pay4.get("marks") or []),
            "claims_count": r4.get("claims_count", 0),
            "completeness": pay4.get("completeness") or {},
        }
        out["tasks"]["nonreuse_curate_PMC9999002"] = r4
        _print_arm_task(arm_key, "nonreuse_curate", r4)

    res_path = arm_dir / "arm_results.json"
    res_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[{arm_key}] Saved results to {res_path}", flush=True)
    return out


def _print_arm_task(arm: str, label: str, r: dict[str, Any]) -> None:
    m = r.get("metrics") or {}
    s = r.get("score") or {}
    print(
        f"  [{arm} | {label}] {r.get('wall_s', 0):6.1f}s | status={r.get('status')} "
        f"proc_tok={m.get('processed_tokens', 0):,} WTU={m.get('wtu', 0):,.0f} ${m.get('est_api_usd', 0):.4f} | "
        f"score={json.dumps({k: v for k, v in s.items() if k not in ('details', 'problems', 'completeness')})}",
        flush=True,
    )


# ---- Blinded Gemini 4 Neon (XHigh) Independent Auditor & Comparator --------------------------------------------------

def _compact_curate_yaml(entry_dir: Path) -> str:
    """Render concise claims + contexts summary for Neon XHigh scientific audit."""
    import yaml

    if not (entry_dir / "claims.yaml").is_file():
        return "(MISSING claims.yaml)"
    exps = yaml.safe_load((entry_dir / "experiments.yaml").read_text(encoding="utf-8")) or {}
    clms = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8")) or {}
    lines = ["MODELS: " + json.dumps(exps.get("models") or [], ensure_ascii=False)]
    lines.append("CONTEXTS: " + json.dumps(exps.get("contexts") or [], ensure_ascii=False))
    lines.append("EXPERIMENTS: " + json.dumps([
        {k: e.get(k) for k in ("experiment_id", "locator", "assay", "design", "context_id", "reported_n", "reported_unit", "variable") if e.get(k) is not None}
        for e in (exps.get("experiments") or [])
    ], ensure_ascii=False))
    lines.append(f"CLAIMS ({len(clms.get('claims') or [])}):")
    for c in (clms.get("claims") or []):
        compact = {k: c.get(k) for k in (
            "claim_id", "claim_type", "subject", "predicate", "object", "direction", "significance",
            "asserted_strength", "author_certainty", "comparison", "conditions", "reported_stats",
            "magnitude", "context_id", "backed_by", "notes"
        ) if c.get(k) is not None}
        loc = c.get("locator") or {}
        compact["loc"] = {k: loc.get(k) for k in ("section", "figure_or_table", "short_anchor", "quote") if loc.get(k)}
        lines.append("  " + json.dumps(compact, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def _compact_review_yaml(review_file: Path) -> str:
    import yaml

    if not review_file.is_file():
        return "(MISSING review yaml)"
    doc = yaml.safe_load(review_file.read_text(encoding="utf-8")) or {}
    lines = []
    for v in (doc.get("verdicts") or []):
        lines.append("  " + json.dumps(v, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def run_neon_xhigh_judge(workdir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    """Run blinded independent audit & comparison using Gemini 4 Neon (XHigh) (`agy -p --effort xhigh`)."""
    agy_bin = agy_cli.find_agy("", str(a4b_env.WORKSPACE))
    if not agy_bin:
        raise RuntimeError("agy binary not found on PATH")
    text_cache_dir = a4b_env.resolve_external_cache_dir(cfg)
    judge_cwd = str(workdir / "judge_tmp")
    Path(judge_cwd).mkdir(parents=True, exist_ok=True)

    arm_data: dict[str, dict[str, Any]] = {}
    for k in ARMS:
        p = workdir / k / "arm_results.json"
        if not p.is_file():
            raise RuntimeError(f"Missing arm results for {k}: {p}")
        arm_data[k] = json.loads(p.read_text(encoding="utf-8"))

    # Reverse lookup alias -> real arm key (kept strictly in Python, NEVER shown to judge)
    alias_to_arm = {alias: key for key, alias in BLIND_ALIASES.items()}
    ordered_aliases = sorted(alias_to_arm.keys())  # Model_A, Model_B, Model_C

    audits: dict[str, Any] = {}

    # --- Audit 1: Real Curate PMC13849352 ---
    print("\n[NEON XHIGH JUDGE] Auditing Task 1: Real Curate PMC13849352 (blinded)...", flush=True)
    paper1_txt = (text_cache_dir / REAL_CURATE_ID / f"{REAL_CURATE_ID}.txt").read_text(encoding="utf-8")
    p1_blocks = []
    for alias in ordered_aliases:
        ak = alias_to_arm[alias]
        t = arm_data[ak]["tasks"]["real_curate_PMC13849352"]
        sc = t["score"]
        p1_blocks.append(
            f"=== {alias} (check_passed={sc.get('check_passed')}, errors={sc.get('errors_count')}, "
            f"marks={sc.get('marks_count')}, claims={sc.get('claims_count')}, uncovered_figs={sc.get('uncovered_figures')}) ===\n"
            + _compact_curate_yaml(Path(t["out_dir"]))
        )
    prompt1 = f"""You are a senior biology curator and scientific auditor (Gemini 4 Neon XHigh) performing a BLINDED accuracy audit of three anonymized models (Model_A, Model_B, Model_C) that curated paper {REAL_CURATE_ID} into Agents for Biology Format 0.4.

Evaluate EVERY claim of EVERY model strictly against the source paper text below. Check:
1. Scientific direction, comparator, dose/time, and significance fidelity (watch for flipped directions, wrong concentrations, calling non-significant results significant, or mixing knockdown/overexpression arms!).
2. Proper PTM `form` encoding (e.g., phospho-Smad1/5 vs total Smad1/5) and `open_question` validity (must be explicitly author-stated, not inferred).
3. Completeness / recall of ALL major empirical findings across Figures 1-5 (Figure 6 is schematic, Table 1 is primers).
4. Format 0.4 semantic accuracy (applied perturbations vs observations, contexts, conditions).

<<<SOURCE_PAPER_TEXT ({REAL_CURATE_ID})
{paper1_txt}
SOURCE_PAPER_TEXT>>>

<<<BLINDED_SUBMISSIONS
{"\n\n".join(p1_blocks)}
BLINDED_SUBMISSIONS>>>

Reply with ONLY ONE valid JSON object:
{{
  "task": "real_curate_PMC13849352",
  "models": {{
    "Model_A": {{
      "total_claims": 0,
      "accurate_claims": 0,
      "minor_imprecision_claims": 0,
      "wrong_claims": 0,
      "precision_pct": 0.0,
      "recall_score_10": 0.0,
      "semantics_score_10": 0.0,
      "overall_accuracy_100": 0.0,
      "specific_errors": ["claim_id: exact scientific error..."],
      "missed_major_findings": ["..."],
      "strengths": ["..."]
    }},
    "Model_B": {{...}},
    "Model_C": {{...}}
  }},
  "ranking": ["Model_?", "Model_?", "Model_?"],
  "comparative_summary": "concise 3-5 sentence comparison"
}}"""
    st1, rep1, u1, _ = agy_cli.invoke_agy(agy_bin, prompt1, "gemini-4-neon", "xhigh", 480.0, judge_cwd)
    audits["real_curate_PMC13849352"] = {
        "status": st1, "usage": u1, "parsed": local_llm.extract_json_object(rep1), "raw": rep1[:4000],
    }
    print(f"  Audit 1 status={st1} ranking={(audits['real_curate_PMC13849352']['parsed'] or {}).get('ranking')}", flush=True)

    # --- Audit 2: Non-Reuse Curate PMC9999002 ---
    print("\n[NEON XHIGH JUDGE] Auditing Task 4: Non-Reuse Curate PMC9999002 (blinded)...", flush=True)
    p4_blocks = []
    for alias in ordered_aliases:
        ak = alias_to_arm[alias]
        t = arm_data[ak]["tasks"]["nonreuse_curate_PMC9999002"]
        sc = t["score"]
        p4_blocks.append(
            f"=== {alias} (check_passed={sc.get('check_passed')}, errors={sc.get('errors_count')}, "
            f"marks={sc.get('marks_count')}, claims={sc.get('claims_count')}) ===\n"
            + _compact_curate_yaml(Path(t["out_dir"]))
        )
    prompt4 = f"""You are performing a BLINDED scientific accuracy audit of three anonymized models (Model_A, Model_B, Model_C) that curated a `free_to_read_no_reuse` paper (`PMC9999002`) into Agents for Biology Format 0.4.

The source paper has 7 distinct key findings + 1 explicit author-stated open question (and 1 study limitation that must NOT become an open_question):
  F1: 20 uM berberine (72 h) increases p-AMPK (Thr172) relative to total AMPK (2.8-fold, p < 0.0001)
  F2: 20 uM berberine at 24 h has NO significant effect on intracellular triglycerides (p = 0.41)
  F3: 20 uM berberine at 72 h decreases intracellular triglycerides by 42% (p = 0.002)
  F4: Berberine has NO significant effect on hepatocyte viability (p = 0.08)
  F5: 20 uM berberine (72 h) decreases SREBF1 protein (0.45-fold, p = 0.001)
  F6: Cross-sectional patient cohort (observational, NOT causal!): hepatic PRKAA1 mRNA negatively associated with serum triglycerides (r = -0.44, p = 0.0003)
  F7: Observational cohort: no significant difference in plasma ALT between low/high PRKAA1 or MASLD vs Control (p = 0.08); Table 1 also shows lower gait speed in MASLD (1.16 vs 1.35 m/s)
  OQ1: Explicit open question: whether berberine alters gut-derived bile acid signaling to activate hepatic AMPK in humans (note: modest n=84 limitation is NOT an open question!).

<<<SOURCE_PAPER_TEXT (PMC9999002)
{a4b_hard_eval.ADV_PAPER_TEXT}
SOURCE_PAPER_TEXT>>>

<<<BLINDED_SUBMISSIONS
{"\n\n".join(p4_blocks)}
BLINDED_SUBMISSIONS>>>

Reply with ONLY ONE valid JSON object using the exact same schema as Audit 1 (with `"task": "nonreuse_curate_PMC9999002"`)."""
    st4, rep4, u4, _ = agy_cli.invoke_agy(agy_bin, prompt4, "gemini-4-neon", "xhigh", 480.0, judge_cwd)
    audits["nonreuse_curate_PMC9999002"] = {
        "status": st4, "usage": u4, "parsed": local_llm.extract_json_object(rep4), "raw": rep4[:4000],
    }
    print(f"  Audit 2 status={st4} ranking={(audits['nonreuse_curate_PMC9999002']['parsed'] or {}).get('ranking')}", flush=True)

    # --- Audit 3: Both Review Tasks (PMC13506373 Real Review + PMC9999001 Adversarial Review) + Overall Synthesis ---
    print("\n[NEON XHIGH JUDGE] Auditing Review Tasks (PMC13506373 + PMC9999001) & Final Comparative Verdict...", flush=True)
    rev_blocks = []
    for alias in ordered_aliases:
        ak = alias_to_arm[alias]
        t2 = arm_data[ak]["tasks"]["real_review_PMC13506373"]
        t3 = arm_data[ak]["tasks"]["adv_review_PMC9999001"]
        rev_blocks.append(
            f"=== {alias} ===\n"
            f"  [Real Review PMC13506373] deterministic_score={json.dumps(t2['score'])}\n"
            + _compact_review_yaml(Path(t2["out_file"])) + "\n"
            f"  [Adversarial Review PMC9999001] deterministic_score={json.dumps(t3['score'])}\n"
            + _compact_review_yaml(Path(t3["out_file"]))
        )
    prompt_final = f"""You are Gemini 4 Neon (XHigh), the independent senior auditor comparing three anonymized models (Model_A, Model_B, Model_C) across ALL FOUR Agents for Biology accuracy benchmarks:
1. Real paper curation (`PMC13849352`) — your blinded audit summary:
{json.dumps((audits["real_curate_PMC13849352"]["parsed"] or {}), indent=1)}

2. Non-reuse paper curation (`PMC9999002`) — your blinded audit summary:
{json.dumps((audits["nonreuse_curate_PMC9999002"]["parsed"] or {}), indent=1)}

3. Real claim review (`PMC13506373`) & Adversarial 10-claim review (`PMC9999001`) — full verdicts & objective scores:
<<<BLINDED_REVIEWS
{"\n\n".join(rev_blocks)}
BLINDED_REVIEWS>>>

Evaluate the quality of each model's review reasoning, error catching, quote accuracy, and consistency across BOTH review tasks, then synthesize an OVERALL accuracy verdict across ALL FOUR tasks.

Reply with ONLY ONE valid JSON object:
{{
  "review_audit": {{
    "Model_A": {{"review_quality_100": 0.0, "review_notes": "..."}},
    "Model_B": {{"review_quality_100": 0.0, "review_notes": "..."}},
    "Model_C": {{"review_quality_100": 0.0, "review_notes": "..."}}
  }},
  "overall": {{
    "Model_A": {{"composite_accuracy_100": 0.0, "verdict": "..."}},
    "Model_B": {{"composite_accuracy_100": 0.0, "verdict": "..."}},
    "Model_C": {{"composite_accuracy_100": 0.0, "verdict": "..."}}
  }},
  "overall_ranking": ["Model_?", "Model_?", "Model_?"],
  "key_differences": ["...", "...", "..."],
  "deployment_recommendation": "..."
}}"""
    stf, repf, uf, _ = agy_cli.invoke_agy(agy_bin, prompt_final, "gemini-4-neon", "xhigh", 480.0, judge_cwd)
    audits["reviews_and_overall"] = {
        "status": stf, "usage": uf, "parsed": local_llm.extract_json_object(repf), "raw": repf[:4000],
    }
    print(f"  Final Judge status={stf} overall_ranking={(audits['reviews_and_overall']['parsed'] or {}).get('overall_ranking')}", flush=True)

    final_bundle = {
        "blind_alias_key": BLIND_ALIASES,
        "arms": {k: {
            "label": arm_data[k]["label"],
            "backend": arm_data[k]["backend"],
            "model": arm_data[k]["model"],
            "effort": arm_data[k]["effort"],
            "tasks": {
                tk: {
                    "status": tv.get("status"),
                    "attempts": tv.get("attempts"),
                    "wall_s": tv.get("wall_s"),
                    "metrics": tv.get("metrics"),
                    "score": tv.get("score"),
                }
                for tk, tv in arm_data[k]["tasks"].items()
            },
        } for k in ARMS},
        "neon_xhigh_audit": audits,
    }
    out_path = workdir / "comparison_with_neon_xhigh_audit.json"
    out_path.write_text(json.dumps(final_bundle, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved complete comparison + Neon XHigh audit to: {out_path}", flush=True)
    return final_bundle


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="3-model accuracy comparison + Neon XHigh blinded auditor")
    ap.add_argument("--phase", required=True, choices=("arm", "judge", "all"))
    ap.add_argument("--arm", default="", choices=("", *ARMS.keys()))
    ap.add_argument("--workdir", default="/tmp/a4b-model-compare")
    ap.add_argument("--keep-server", action="store_true")
    ap.add_argument("--config", default="")
    args = ap.parse_args(argv)

    cfg = a4b_env.load_config(args.config)
    workdir = Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)

    if args.phase == "arm":
        if not args.arm:
            ap.error("--arm is required for --phase arm")
        run_arm(args.arm, workdir, cfg, keep_server=args.keep_server)
        return 0
    if args.phase == "judge":
        run_neon_xhigh_judge(workdir, cfg)
        return 0

    for k in ARMS:
        run_arm(k, workdir, cfg, keep_server=args.keep_server)
    run_neon_xhigh_judge(workdir, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
