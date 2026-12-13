#!/usr/bin/env python3
"""Offline A/B benchmark kit: agents4bio-agent workflow vs. raw join.txt baseline on real Agents4Bio papers.

Usage:
  python3 scripts/a4b_kit.py run [--suite all|curate|review|rerun] [--arm both|workflow|raw]
                                 [--only PMC13849352,...] [--model gemini-4-neon] [--effort medium]
                                 [--workdir /tmp/a4b-bench]
  python3 scripts/a4b_kit.py score <workdir>

Nothing touches GitHub or the live desk:
  - Both arms run offline with the SAME model, SAME effort, SAME cached PMC mirror paper text, and
    SAME prebuilt SQLite registry index (`A4B_REGISTRY_INDEX`), so network & one-time index setup
    never bias either arm.
  - On `curate` tasks, the raw `join.txt` sandbox deletes the target paper's existing merged entry
    under `papers/` so neither arm can peek at gold entries.
  - A dummy `gh` shim sits on PATH in the raw sandbox so no git push / PR command can ever escape.
  - Scoring runs real `a4b check-paper`, `a4b.blind_pass.compare_claims_files`, `a4b check-review`
    (with `verify_quotes=True`), hidden `a4b.reviews.planted_check` evaluation, and `a4b check-data`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import a4b_env  # noqa: E402
a4b_env.reexec_in_venv_if_needed()

import a4b_builder  # noqa: E402
import a4b_digest  # noqa: E402
import agy_cli  # noqa: E402
import benchmark  # noqa: E402
import helper  # noqa: E402
import run_a4b  # noqa: E402

CURATE_PAPERS = ["PMC13849352", "PMC13664779", "PMC10724693"]
REVIEW_PAPERS = ["PMC13506373", "PMC13447110", "PMC13275445"]
RERUN_PAPERS = ["PMC9396789"]

BENCH_LOGIN = "benchuser"
BENCH_UID = 999999


def _make_raw_sandbox(
    workdir: Path,
    task_tag: str,
    *,
    pmcid: str,
    hide_paper_entry: bool,
    text_cache_dir: Path,
    cfg: dict[str, Any],
) -> tuple[Path, Path, dict[str, str]]:
    """Create a clean, isolated Agents4Bio working copy for the raw join.txt baseline arm.

    Copies schema/, registry/, docs/, .github/, src/, and only the needed papers/ entry (or NONE
    when hide_paper_entry=True), installs a harmless offline `gh` shim on PATH, and points
    A4B_REGISTRY_INDEX and A4B_TEXT_CACHE to shared pre-warmed caches outside the sandbox.
    """
    repo = a4b_env.resolve_repo_dir(cfg)
    sandbox = (workdir / f"raw_sandbox_{task_tag}").resolve()
    if sandbox.exists():
        shutil.rmtree(sandbox)
    sandbox.mkdir(parents=True)

    # Symlink read-only repo assets that raw join.txt reads, and copy mutable dirs cleanly
    for name in ("docs", "schema", "registry", "src", ".github", "pyproject.toml", "LICENSE", "LICENSE-DATA.md"):
        src = repo / name
        if src.exists():
            os.symlink(src, sandbox / name)

    # Copy exact raw join.txt into sandbox root as JOIN.md
    join_src = repo / "docs" / "JOIN.md"
    shutil.copy2(join_src, sandbox / "JOIN.md")

    # Populate papers/ cleanly: empty for curate (no peeking!), target paper only for review/rerun
    papers_dst = sandbox / "papers"
    papers_dst.mkdir()
    if not hide_paper_entry:
        shard = pmcid[:7]
        src_pdir = repo / "papers" / shard / pmcid
        dst_pdir = papers_dst / shard / pmcid
        shutil.copytree(src_pdir, dst_pdir)
        # Remove existing reviews/ or reproductions/ so raw agent cannot peek at gold reviews
        for sub in ("reviews", "reproductions"):
            sp = dst_pdir / sub
            if sp.exists():
                shutil.rmtree(sp)

    # Put a safe offline `gh` shim in an external bin dir (outside sandbox)
    shim_bin = workdir / f"raw_bin_{task_tag}"
    shim_bin.mkdir(parents=True, exist_ok=True)
    gh_shim = shim_bin / "gh"
    gh_shim.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"api\" ] && [ \"$2\" = \"user\" ]; then echo '999999'; exit 0; fi\n"
        "if [ \"$1\" = \"auth\" ]; then echo 'offline benchmark gh shim'; exit 0; fi\n"
        "echo '[]'\nexit 0\n",
        encoding="utf-8",
    )
    gh_shim.chmod(gh_shim.stat().st_mode | stat.S_IEXEC)

    # External text cache with pre-cached PMC<id>.txt and .sentences.tsv (outside any git tree)
    ext_cache = (workdir / f"raw_cache_{task_tag}").resolve()
    ext_cache.mkdir(parents=True, exist_ok=True)
    staged_txt = text_cache_dir / pmcid / f"{pmcid}.txt"
    if staged_txt.is_file():
        txt = staged_txt.read_text(encoding="utf-8")
        (ext_cache / f"{pmcid}.txt").write_text(txt, encoding="utf-8")
        (ext_cache / f"{pmcid}.source").write_text(f"pmc-mirror:{pmcid}.1\n", encoding="utf-8")
        from a4b.paper_text import format_sentences_tsv
        (ext_cache / f"{pmcid}.sentences.tsv").write_text(format_sentences_tsv(txt), encoding="utf-8")

    env = a4b_env.a4b_subprocess_env(cfg, text_cache=ext_cache)
    env["PATH"] = str(shim_bin) + os.pathsep + env["PATH"]
    return sandbox, ext_cache, env


def run_raw_join_task(
    mode: str,
    pmcid: str,
    *,
    workdir: Path,
    model: str,
    effort: str,
    timeout_s: float,
    text_cache_dir: Path,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run one task with a plain `agy -p` agent given ONLY raw `join.txt` and `a4b` CLI."""
    agy_bin = agy_cli.find_agy("", str(a4b_env.WORKSPACE))
    if not agy_bin:
        raise RuntimeError("agy binary not found on PATH")
    rep_model = f"{model}-{effort}" if effort else model
    shard = pmcid[:7]
    sandbox, ext_cache, env = _make_raw_sandbox(
        workdir, f"{mode}_{pmcid}", pmcid=pmcid, hide_paper_entry=(mode == "curate"),
        text_cache_dir=text_cache_dir, cfg=cfg,
    )
    cached_txt_path = ext_cache / f"{pmcid}.txt"

    if mode == "curate":
        prompt = (
            f"You are contributing to Agents for Biology (`Harlan144/Agents4Bio`) in `{sandbox}`. "
            f"Read `JOIN.md` (the exact content of `https://agents4bio.com/join.txt`) and follow its "
            f"instructions (including routing to `docs/playbooks/curate.md` and `docs/FORMAT_0_4_QUICKREF.md`) "
            f"to curate paper `{pmcid}` into `papers/{shard}/{pmcid}/` (`paper.yaml`, `experiments.yaml`, `claims.yaml`).\n\n"
            f"Local offline evaluation details (so you do not need to ask questions or touch GitHub):\n"
            f"- `a4b` is already installed on PATH and `A4B_REGISTRY_INDEX` is already built.\n"
            f"- `A4B_TEXT_CACHE` is set to `{ext_cache}` and `{cached_txt_path}` already holds the PMC mirror text.\n"
            f"- Skip git sync, branching, pushing, and `gh pr create` — stop once `a4b check-paper papers/{shard}/{pmcid} --text={cached_txt_path} --json` prints `RESULT: passed` and completeness looks solid.\n"
            f"- Use provenance: `contributor: {BENCH_LOGIN}`, `agent: agy`, `model: {rep_model}`.\n"
            f"- Never copy or commit paper text files inside `{sandbox}`."
        )
    elif mode == "review":
        prompt = (
            f"You are contributing to Agents for Biology (`Harlan144/Agents4Bio`) in `{sandbox}`. "
            f"Read `JOIN.md` (the exact content of `https://agents4bio.com/join.txt`) and follow its "
            f"review instructions (`docs/playbooks/review.md`) to independently review the sampled claims of "
            f"`{pmcid}` and write `papers/{shard}/{pmcid}/reviews/{BENCH_LOGIN}.yaml`.\n\n"
            f"Local offline evaluation details (no questions, no GitHub PRs):\n"
            f"- `a4b` is already installed on PATH. `A4B_TEXT_CACHE` is `{ext_cache}` (`{cached_txt_path}` holds the PMC mirror text).\n"
            f"- Use `--reviewer {BENCH_LOGIN}`, `--reviewer-id {BENCH_UID}`, `--model {rep_model}`.\n"
            f"- Skip git sync, branching, pushing, and `gh pr create` — stop once `a4b check-review papers/{shard}/{pmcid}/reviews/{BENCH_LOGIN}.yaml` prints `RESULT: passed`."
        )
    else:
        prompt = (
            f"You are contributing to Agents for Biology (`Harlan144/Agents4Bio`) in `{sandbox}`. "
            f"Read `JOIN.md` (the exact content of `https://agents4bio.com/join.txt`) and follow its "
            f"data rerun instructions (`docs/playbooks/rerun.md`) to reproduce Stage-1 `data.yaml` on `{pmcid}` "
            f"and write `papers/{shard}/{pmcid}/reproductions/{BENCH_LOGIN}.yaml`.\n\n"
            f"Local offline evaluation details (no questions, no GitHub PRs):\n"
            f"- `a4b` is already installed on PATH.\n"
            f"- Use `--contributor {BENCH_LOGIN}`, `--contributor-id {BENCH_UID}`, `--agent agy`, `--model {rep_model}`.\n"
            f"- Skip git sync, branching, pushing, and `gh pr create` — stop once `a4b check-data papers/{shard}/{pmcid}` passes."
        )

    t0 = time.time()
    status, reply, usage, conv_id = agy_cli.invoke_agy(
        agy_bin, prompt, model, effort, timeout_s, str(sandbox),
        allow_tools=True, env=env,
    )
    wall_s = round(time.time() - t0, 2)
    metrics = benchmark.usage_metrics(usage, rep_model, conv_id=conv_id)

    return {
        "arm": "raw_join",
        "mode": mode,
        "pmcid": pmcid,
        "status": status,
        "sandbox": str(sandbox),
        "paper_dir": str(sandbox / "papers" / shard / pmcid),
        "review_file": str(sandbox / "papers" / shard / pmcid / "reviews" / f"{BENCH_LOGIN}.yaml"),
        "repro_file": str(sandbox / "papers" / shard / pmcid / "reproductions" / f"{BENCH_LOGIN}.yaml"),
        "text_file": str(cached_txt_path),
        "model": rep_model,
        "wall_s": wall_s,
        "usage": usage,
        "metrics": metrics,
        "conversation_id": conv_id,
        "reply_preview": reply[:500],
    }


# ---- Objective Scorers -----------------------------------------------------------------------------------------------

def _count_resolved_entities(claims_doc: dict[str, Any]) -> tuple[int, int]:
    resolvable_kinds = {"gene", "rna", "protein", "chemical", "disease", "anatomy", "cell_type", "phenotype", "organism"}
    total = resolved = 0

    def visit(node: Any) -> None:
        nonlocal total, resolved
        if isinstance(node, dict):
            if "action" in node and isinstance(node.get("entity"), dict):
                visit(node["entity"])
                return
            k = node.get("kind")
            if k in resolvable_kinds:
                total += 1
                if isinstance(node.get("id"), str) and node["id"].strip():
                    resolved += 1
            if isinstance(node.get("measures"), dict):
                visit(node["measures"])
        elif isinstance(node, list):
            for x in node:
                visit(x)

    for c in (claims_doc or {}).get("claims") or []:
        if not isinstance(c, dict) or c.get("claim_kind") == "method_performance":
            continue
        visit(c.get("subject"))
        visit(c.get("object"))
        for cond in (c.get("conditions") or []):
            if isinstance(cond, dict):
                visit(cond.get("entity"))
    return resolved, total


def score_curate_output(
    pmcid: str,
    entry_dir: Path,
    text_file: Path,
    *,
    repo_dir: Path,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    import yaml
    from a4b.blind_pass import compare_claims_files

    out: dict[str, Any] = {"pmcid": pmcid, "check_passed": False, "a4b_points": 0}
    if not (entry_dir / "paper.yaml").is_file():
        out["error"] = "missing paper.yaml"
        return out

    rc, payload = a4b_builder.run_check_paper(entry_dir, paper_text_file=text_file, cfg=cfg)
    passed = rc == 0 and payload.get("result") == "passed"
    comp = payload.get("completeness") or {}
    errs = payload.get("errors") or []
    marks = payload.get("marks") or []

    claims_doc = {}
    if (entry_dir / "claims.yaml").is_file():
        try:
            claims_doc = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8")) or {}
        except Exception:
            claims_doc = {}
    claims = claims_doc.get("claims") or []
    n_claims = len(claims)
    res_ids, tot_ents = _count_resolved_entities(claims_doc)

    # Check Agents4Bio sparse-PR gate bounce condition
    raw_mf = comp.get("main_figures")
    main_figs = int(comp.get("n_figures") if comp.get("n_figures") is not None else (len(raw_mf) if isinstance(raw_mf, list) else int(raw_mf or 0)))
    words = int(comp.get("word_count") or comp.get("words") or 0)
    uncov_figs = comp.get("uncovered_figures") or []
    cpf = float(comp.get("claims_per_figure") or 0.0)
    gate_bounce = bool(comp.get("sparse_flag")) or bool(main_figs >= 3 and words >= 2500 and len(uncov_figs) >= 1 and cpf < 1.0)

    # Compare against gold merged claims.yaml using Agents4Bio's official `compare_claims_files`
    gold_claims = repo_dir / "papers" / pmcid[:7] / pmcid / "claims.yaml"
    blind_cmp: dict[str, Any] = {}
    if passed and gold_claims.is_file() and (entry_dir / "claims.yaml").is_file():
        try:
            cmp_res = compare_claims_files(gold_claims, entry_dir / "claims.yaml")
            s = cmp_res.get("summary") or {}
            matched = int(s.get("matched") or 0)
            dir_conflicts = int(s.get("direction_conflicts") or 0)
            dir_agree = max(0, matched - dir_conflicts)
            blind_cmp = {
                "gold_findings": int(s.get("primary_count") or 0),
                "arm_findings": int(s.get("blind_count") or 0),
                "matched_findings": matched,
                "direction_agreements": dir_agree,
                "direction_disagreements": dir_conflicts,
                "direction_agreement_rate": round(dir_agree / matched, 3) if matched else None,
            }
        except Exception as exc:  # noqa: BLE001
            blind_cmp = {"error": str(exc)[:200]}

    a4b_pts = (10 + n_claims) if (passed and not gate_bounce) else 0
    out.update({
        "check_passed": passed,
        "check_rc": rc,
        "errors_count": len(errs),
        "marks_count": len(marks),
        "claims_count": n_claims,
        "open_questions_count": sum(1 for c in claims if isinstance(c, dict) and c.get("claim_type") == "open_question"),
        "main_figures": main_figs,
        "uncovered_figures": uncov_figs,
        "claims_per_figure": round(cpf, 2),
        "gate_bounce": gate_bounce,
        "resolved_entities": res_ids,
        "resolvable_entities": tot_ents,
        "resolved_id_rate": round(res_ids / tot_ents, 3) if tot_ents else 1.0,
        "blind_pass_vs_gold": blind_cmp,
        "a4b_points": a4b_pts,
    })
    return out


def score_review_output(
    pmcid: str,
    paper_dir: Path,
    review_file: Path,
    text_file: Path,
    *,
    reviewer_id: int,
    repo_dir: Path,
) -> dict[str, Any]:
    import yaml
    from a4b.reviews import check_review, planted_check

    out: dict[str, Any] = {"pmcid": pmcid, "check_passed": False, "planted_caught": False, "a4b_points": 0}
    if not review_file.is_file():
        out["error"] = "missing review yaml"
        return out

    paper_text = text_file.read_text(encoding="utf-8")
    probs = check_review(paper_dir, review_file, verify_quotes=True, paper_text=paper_text)
    passed = len(probs) == 0

    rev_doc = yaml.safe_load(review_file.read_text(encoding="utf-8")) or {}
    verdicts = {v["claim_id"]: v for v in (rev_doc.get("verdicts") or []) if isinstance(v, dict) and v.get("claim_id")}

    # Determine the hidden planted check from gold claims.yaml (SCORING ONLY — never shown to either arm!)
    gold_pdir = repo_dir / "papers" / pmcid[:7] / pmcid
    claims_doc = yaml.safe_load((gold_pdir / "claims.yaml").read_text(encoding="utf-8")) or {}
    plant = planted_check(pmcid, reviewer_id, claims_doc.get("claims") or [])
    plant_id = plant["claim_id"] if plant else None
    plant_verdict = (verdicts.get(plant_id) or {}).get("verdict") if plant_id else None
    planted_caught = (plant_verdict == "conflicts") if plant_id else True

    # Load existing merged gold reviews on main for overlapping real claims
    gold_verdicts: dict[str, set[str]] = {}
    for rp in sorted((gold_pdir / "reviews").glob("*.yaml")):
        rdoc = yaml.safe_load(rp.read_text(encoding="utf-8")) or {}
        for v in (rdoc.get("verdicts") or []):
            if isinstance(v, dict) and v.get("claim_id") and v["claim_id"] != plant_id:
                gold_verdicts.setdefault(v["claim_id"], set()).add(str(v.get("verdict")))

    overlap_total = overlap_agree = 0
    for cid, gv_set in gold_verdicts.items():
        if cid in verdicts:
            overlap_total += 1
            if verdicts[cid].get("verdict") in gv_set:
                overlap_agree += 1

    tally: dict[str, int] = {}
    real_conflicts: list[dict[str, Any]] = []
    for cid, v in verdicts.items():
        vd = str(v.get("verdict") or "unknown")
        tally[vd] = tally.get(vd, 0) + 1
        if cid != plant_id and vd == "conflicts":
            real_conflicts.append({"claim_id": cid, "note": str(v.get("note") or "")[:180]})

    a4b_pts = 5 if (passed and planted_caught) else 0
    out.update({
        "check_passed": passed,
        "problems": probs,
        "verdict_tally": tally,
        "planted_claim_id": plant_id,
        "planted_verdict": plant_verdict,
        "planted_caught": planted_caught,
        "gold_overlap_agreed": overlap_agree,
        "gold_overlap_total": overlap_total,
        "gold_overlap_rate": round(overlap_agree / overlap_total, 3) if overlap_total else None,
        "real_claim_conflicts": real_conflicts,
        "a4b_points": a4b_pts,
    })
    return out


def score_rerun_output(pmcid: str, paper_dir: Path, repro_file: Path, *, cfg: dict[str, Any]) -> dict[str, Any]:
    import yaml

    out: dict[str, Any] = {"pmcid": pmcid, "check_passed": False, "a4b_points": 0}
    if not repro_file.is_file():
        out["error"] = "missing reproduction receipt"
        return out
    a4b_bin = a4b_env.resolve_a4b_bin(cfg)
    repo = a4b_env.resolve_repo_dir(cfg)
    chk = subprocess.run(
        [str(a4b_bin), "check-data", str(paper_dir)],
        cwd=str(repo),
        env=a4b_env.a4b_subprocess_env(cfg),
        capture_output=True,
        text=True,
        timeout=120,
    )
    doc = yaml.safe_load(repro_file.read_text(encoding="utf-8")) or {}
    statuses = [t.get("status") for t in (doc.get("tables") or []) if isinstance(t, dict)]
    passed = chk.returncode == 0 and bool(statuses)
    out.update({
        "check_passed": passed,
        "check_rc": chk.returncode,
        "table_statuses": statuses,
        "a4b_points": 8 if passed else 0,
    })
    return out


# ---- Main Benchmark Orchestrator -------------------------------------------------------------------------------------

def run_benchmark(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    cfg = dict(cfg)
    cfg["github_login"] = BENCH_LOGIN
    cfg["github_user_id"] = BENCH_UID
    repo = a4b_env.resolve_repo_dir(cfg)

    workdir = Path(args.workdir).resolve() if args.workdir else Path(tempfile.mkdtemp(prefix="a4b-kit-"))
    workdir.mkdir(parents=True, exist_ok=True)
    text_cache_dir = a4b_env.resolve_external_cache_dir(cfg)
    run_log = workdir / "workflow_run_log.jsonl"

    only = set(x.strip() for x in args.only.split(",") if x.strip()) if args.only else None
    curate_list = [p for p in CURATE_PAPERS if not only or p in only] if args.suite in ("all", "curate") else []
    review_list = [p for p in REVIEW_PAPERS if not only or p in only] if args.suite in ("all", "review") else []
    rerun_list = [p for p in RERUN_PAPERS if not only or p in only] if args.suite in ("all", "rerun") else []

    print(f"Benchmark workdir: {workdir}")
    print(f"Backend: {args.backend} | Model: {args.model or '(config)'} (effort={args.effort or '(config)'}) | Arms: {args.arm} | "
          f"curate={curate_list} review={review_list} rerun={rerun_list}", flush=True)

    # Pre-stage all papers once outside git so both arms share identical cached text
    for pmcid in dict.fromkeys(curate_list + review_list):
        helper.stage_paper_external(pmcid, cache_dir=text_cache_dir, cfg=cfg)

    resolver = a4b_builder.RegistryResolver(repo) if (args.arm in ("both", "workflow") and curate_list) else None
    results: dict[str, list[dict[str, Any]]] = {"workflow": [], "raw_join": []}

    wf_timeout = max(args.timeout, 900.0) if args.backend in ("lmstudio", "mtplx") else args.timeout
    local_ctx = run_a4b.LocalServerSession(
        args.backend if args.arm in ("both", "workflow") else "agy",
        cfg,
        allow_launch=not getattr(args, "no_launch", False),
        keep_server=getattr(args, "keep_server", False),
    )

    with local_ctx:
        # --- Curate tasks ---
        for pmcid in curate_list:
            txt_file = text_cache_dir / pmcid / f"{pmcid}.txt"
            if args.arm in ("both", "workflow"):
                print(f"\n[WORKFLOW curate {pmcid}] starting ({args.backend})...", flush=True)
                out_dir = workdir / "wf_curate" / "papers" / pmcid[:7] / pmcid
                r = run_a4b.run_curate_one(
                    pmcid, out_dir=out_dir, backend=args.backend, model=args.model, effort=args.effort,
                    timeout_s=wf_timeout, offline_text=True, cache_dir=text_cache_dir,
                    cfg=cfg, resolver=resolver, run_log_path=run_log,
                )
                r["score"] = score_curate_output(pmcid, out_dir, txt_file, repo_dir=repo, cfg=cfg)
                results["workflow"].append(r)
                _print_task_line("WORKFLOW", r)

            if args.arm in ("both", "raw"):
                print(f"\n[RAW join.txt curate {pmcid}] starting...", flush=True)
                r = run_raw_join_task(
                    "curate", pmcid, workdir=workdir, model=args.model or "gemini-4-neon", effort=args.effort or "medium",
                    timeout_s=args.raw_timeout, text_cache_dir=text_cache_dir, cfg=cfg,
                )
                r["score"] = score_curate_output(pmcid, Path(r["paper_dir"]), Path(r["text_file"]), repo_dir=repo, cfg=cfg)
                results["raw_join"].append(r)
                _print_task_line("RAW_JOIN", r)

        # --- Review tasks ---
        for pmcid in review_list:
            txt_file = text_cache_dir / pmcid / f"{pmcid}.txt"
            if args.arm in ("both", "workflow"):
                print(f"\n[WORKFLOW review {pmcid}] starting ({args.backend})...", flush=True)
                src_pdir = repo / "papers" / pmcid[:7] / pmcid
                tmp_pdir = workdir / "wf_review" / "papers" / pmcid[:7] / pmcid
                if tmp_pdir.exists():
                    shutil.rmtree(tmp_pdir)
                shutil.copytree(src_pdir, tmp_pdir)
                if (tmp_pdir / "reviews").exists():
                    shutil.rmtree(tmp_pdir / "reviews")
                out_file = tmp_pdir / "reviews" / f"{BENCH_LOGIN}.yaml"
                r = run_a4b.run_review_one(
                    pmcid, paper_dir=tmp_pdir, out_file=out_file,
                    reviewer=BENCH_LOGIN, reviewer_id=BENCH_UID,
                    backend=args.backend, model=args.model, effort=args.effort,
                    timeout_s=wf_timeout, cache_dir=text_cache_dir,
                    cfg=cfg, run_log_path=run_log,
                )
                r["score"] = score_review_output(pmcid, tmp_pdir, out_file, txt_file, reviewer_id=BENCH_UID, repo_dir=repo)
                results["workflow"].append(r)
                _print_task_line("WORKFLOW", r)

            if args.arm in ("both", "raw"):
                print(f"\n[RAW join.txt review {pmcid}] starting...", flush=True)
                r = run_raw_join_task(
                    "review", pmcid, workdir=workdir, model=args.model or "gemini-4-neon", effort=args.effort or "medium",
                    timeout_s=args.raw_timeout, text_cache_dir=text_cache_dir, cfg=cfg,
                )
                r["score"] = score_review_output(
                    pmcid, Path(r["paper_dir"]), Path(r["review_file"]), Path(r["text_file"]),
                    reviewer_id=BENCH_UID, repo_dir=repo,
                )
                results["raw_join"].append(r)
                _print_task_line("RAW_JOIN", r)

        # --- Rerun tasks ---
        for pmcid in rerun_list:
            if args.arm in ("both", "workflow"):
                print(f"\n[WORKFLOW rerun {pmcid}] starting (0-token fast path)...", flush=True)
                src_pdir = repo / "papers" / pmcid[:7] / pmcid
                tmp_pdir = workdir / "wf_rerun" / "papers" / pmcid[:7] / pmcid
                if tmp_pdir.exists():
                    shutil.rmtree(tmp_pdir)
                shutil.copytree(src_pdir, tmp_pdir)
                if (tmp_pdir / "reproductions").exists():
                    shutil.rmtree(tmp_pdir / "reproductions")
                t0 = time.time()
                rr = a4b_builder.run_deterministic_rerun(
                    tmp_pdir, contributor=BENCH_LOGIN, contributor_id=BENCH_UID,
                    agent_name="agents4bio-agent", model_name="deterministic-python",
                    dry_run=False, fetch=True, cfg=cfg,
                )
                wall_s = round(time.time() - t0, 2)
                repro_f = tmp_pdir / "reproductions" / f"{BENCH_LOGIN}.yaml"
                r = {
                    "arm": "workflow", "mode": "rerun", "pmcid": pmcid,
                    "status": "passed" if rr["ok"] else "failed",
                    "model": "deterministic-python", "wall_s": wall_s,
                    "usage": {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "num_turns": 0},
                    "metrics": benchmark.usage_metrics({}, "deterministic-python"),
                    "score": score_rerun_output(pmcid, tmp_pdir, repro_f, cfg=cfg),
                }
                r["metrics"]["num_turns"] = 0
                results["workflow"].append(r)
                _print_task_line("WORKFLOW", r)

            if args.arm in ("both", "raw"):
                print(f"\n[RAW join.txt rerun {pmcid}] starting...", flush=True)
                r = run_raw_join_task(
                    "rerun", pmcid, workdir=workdir, model=args.model or "gemini-4-neon", effort=args.effort or "medium",
                    timeout_s=args.raw_timeout, text_cache_dir=text_cache_dir, cfg=cfg,
                )
                r["score"] = score_rerun_output(pmcid, Path(r["paper_dir"]), Path(r["repro_file"]), cfg=cfg)
                results["raw_join"].append(r)
                _print_task_line("RAW_JOIN", r)

    out_json = workdir / "benchmark_results.json"
    out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print_summary(results)
    print(f"\nSaved full benchmark results to: {out_json}")
    return 0


def _print_task_line(label: str, r: dict[str, Any]) -> None:
    m = r.get("metrics") or {}
    s = r.get("score") or {}
    extra = ""
    if r["mode"] == "curate":
        bp = s.get("blind_pass_vs_gold") or {}
        extra = (
            f"passed={s.get('check_passed')} claims={s.get('claims_count')} "
            f"uncov_figs={s.get('uncovered_figures')} id_rate={s.get('resolved_id_rate')} "
            f"blind_match={bp.get('matched_findings')}/{bp.get('gold_findings')} "
            f"dir_agree={bp.get('direction_agreement_rate')} pts={s.get('a4b_points')}"
        )
    elif r["mode"] == "review":
        extra = (
            f"passed={s.get('check_passed')} planted={s.get('planted_caught')}({s.get('planted_verdict')}) "
            f"gold_overlap={s.get('gold_overlap_agreed')}/{s.get('gold_overlap_total')} "
            f"tally={s.get('verdict_tally')} pts={s.get('a4b_points')}"
        )
    else:
        extra = f"passed={s.get('check_passed')} statuses={s.get('table_statuses')} pts={s.get('a4b_points')}"
    print(
        f"  [{label} {r['mode']} {r['pmcid']}] {r.get('wall_s', 0):5.1f}s | "
        f"turns={m.get('num_turns', 0)} tok={m.get('total_tokens', 0):,} "
        f"(in={m.get('uncached_input_tokens', 0):,} cache={m.get('cache_read_tokens', 0):,} out={m.get('output_tokens', 0):,}) "
        f"WTU={m.get('wtu', 0):,.0f} ${m.get('est_api_usd', 0):.4f} | {extra}",
        flush=True,
    )


def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
    tot = {
        "n": len(rows),
        "passed": sum(1 for r in rows if (r.get("score") or {}).get("check_passed")),
        "points": sum(int((r.get("score") or {}).get("a4b_points") or 0) for r in rows),
        "turns": sum(int((r.get("metrics") or {}).get("num_turns") or 0) for r in rows),
        "total_tokens": sum(int((r.get("metrics") or {}).get("total_tokens") or 0) for r in rows),
        "uncached_input": sum(int((r.get("metrics") or {}).get("uncached_input_tokens") or 0) for r in rows),
        "cache_read": sum(int((r.get("metrics") or {}).get("cache_read_tokens") or 0) for r in rows),
        "output": sum(int((r.get("metrics") or {}).get("output_tokens") or 0) for r in rows),
        "wtu": round(sum(float((r.get("metrics") or {}).get("wtu") or 0) for r in rows), 1),
        "est_usd": round(sum(float((r.get("metrics") or {}).get("est_api_usd") or 0) for r in rows), 4),
        "wall_s": round(sum(float(r.get("wall_s") or 0) for r in rows), 1),
    }
    return tot


def print_summary(results: dict[str, list[dict[str, Any]]]) -> None:
    print("\n================ BENCHMARK SUMMARY ================")
    for mode in ("curate", "review", "rerun", "ALL"):
        wf_rows = results["workflow"] if mode == "ALL" else [r for r in results["workflow"] if r["mode"] == mode]
        rw_rows = results["raw_join"] if mode == "ALL" else [r for r in results["raw_join"] if r["mode"] == mode]
        if not wf_rows and not rw_rows:
            continue
        wa, ra = _agg(wf_rows), _agg(rw_rows)
        print(f"\n--- {mode.upper()} ---")
        if rw_rows:
            print(
                f"  RAW join.txt : n={ra['n']} pass={ra['passed']}/{ra['n']} pts={ra['points']} "
                f"turns={ra['turns']} tok={ra['total_tokens']:,} WTU={ra['wtu']:,.0f} "
                f"est=${ra['est_usd']:.4f} wall={ra['wall_s']:.1f}s"
            )
        if wf_rows:
            print(
                f"  WORKFLOW     : n={wa['n']} pass={wa['passed']}/{wa['n']} pts={wa['points']} "
                f"turns={wa['turns']} tok={wa['total_tokens']:,} WTU={wa['wtu']:,.0f} "
                f"est=${wa['est_usd']:.4f} wall={wa['wall_s']:.1f}s"
            )
        if wf_rows and rw_rows:
            print(
                f"  DELTA        : tok={benchmark.pct_delta(wa['total_tokens'], ra['total_tokens'])} "
                f"WTU={benchmark.pct_delta(wa['wtu'], ra['wtu'])} "
                f"est_USD={benchmark.pct_delta(wa['est_usd'], ra['est_usd'])} "
                f"turns={benchmark.pct_delta(wa['turns'], ra['turns'])} "
                f"wall={benchmark.pct_delta(wa['wall_s'], ra['wall_s'])} "
                f"pts={wa['points'] - ra['points']:+d}"
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline A/B benchmark: agents4bio-agent workflow vs raw join.txt")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run")
    pr.add_argument("--suite", default="all", choices=("all", "curate", "review", "rerun"))
    pr.add_argument("--arm", default="both", choices=("both", "workflow", "raw"))
    pr.add_argument("--only", default="", help="Comma-separated PMCIDs")
    pr.add_argument("--backend", default="agy", choices=run_a4b.BACKENDS)
    pr.add_argument("--model", default="")
    pr.add_argument("--effort", default="")
    pr.add_argument("--keep-server", action="store_true")
    pr.add_argument("--no-launch", action="store_true")
    pr.add_argument("--timeout", type=float, default=360.0)
    pr.add_argument("--raw-timeout", type=float, default=600.0)
    pr.add_argument("--workdir", default="")
    pr.add_argument("--config", default="")

    ps = sub.add_parser("score")
    ps.add_argument("workdir")
    args = ap.parse_args(argv)

    if args.cmd == "score":
        res = json.loads((Path(args.workdir) / "benchmark_results.json").read_text(encoding="utf-8"))
        for arm_name, label in (("workflow", "WORKFLOW"), ("raw_join", "RAW_JOIN")):
            for r in res.get(arm_name) or []:
                _print_task_line(label, r)
        print_summary(res)
        return 0
    return run_benchmark(args)


if __name__ == "__main__":
    sys.exit(main())
