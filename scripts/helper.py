#!/usr/bin/env python3
"""Safe, logged CLI helper for Agents for Biology (`agents4bio-agent`).

Subcommands:
  check-a4b      Verify a4b SDK, cached SQLite registry index, and upstream playbook pin.
  prep           Stage paper text, XML metadata, sentence table, and compact digest outside git.
  build          Compile semantic JSON draft into Format 0.4 YAML, resolve IDs, ground quotes/hashes,
                 and run `a4b check-paper`.
  review-prep    Build context-enriched claim-review packet from `a4b review-sample` + paper text.
  review-build   Compile verdict JSON draft into `reviews/<login>.yaml` and run `a4b check-review`.
  rerun          Run 0-token deterministic Stage-1 `data.yaml` reproduction (`a4b reproduce-data`).
  stats          Summarize `state/run_log.jsonl` tokens, WTU, and pass rate.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

STAGE_VERSION = 2

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import a4b_env  # noqa: E402
a4b_env.reexec_in_venv_if_needed()
import a4b_builder  # noqa: E402
import a4b_digest  # noqa: E402
import benchmark  # noqa: E402
import gemini_handoff_cli  # noqa: E402
import local_llm  # noqa: E402


def append_run_log(
    *,
    mode: str,
    pmcid: str,
    backend: str,
    model: str,
    status: str,
    usage: dict[str, Any] | None = None,
    wall_s: float = 0.0,
    details: dict[str, Any] | None = None,
    run_log_path: Path | None = None,
) -> None:
    path = run_log_path or a4b_env.RUN_LOG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "mode": mode,
        "pmcid": pmcid,
        "backend": backend,
        "model": model,
        "status": status,
        "wall_s": round(float(wall_s), 2),
        "usage": usage or {},
        "details": details or {},
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically via temp file + fsync + os.replace in the destination directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def stage_paper_external(
    pmcid: str,
    *,
    cache_dir: Path | None = None,
    skip_figures: bool = True,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch/cache checker text + XML metadata strictly outside git, and build the compact digest.

    Uses `a4b.paper_text.fetch_open_access_bundle` (identical source to the PR gate: NCBI PMC
    open-data mirror first, Europe PMC fallback) and writes `<cache>/<PMCID>/paper.txt`,
    `meta.json`, `sentences.json`, and `digest.txt`.
    """
    pmcid = a4b_env.validate_pmcid(pmcid)
    a4b_env.ensure_a4b_importable(cfg)
    import xml.etree.ElementTree as ET
    from a4b import paper_search, paper_text
    from a4b.completeness import count_paper_words_and_result_stats

    base = Path(cache_dir) if cache_dir else a4b_env.resolve_external_cache_dir(cfg)
    stage = (base / pmcid).resolve()
    if paper_text._inside_git_tree(stage) is not None:
        raise RuntimeError(f"Refusing to stage paper files inside a git repository: {stage}")
    stage.mkdir(parents=True, exist_ok=True)

    txt_path = stage / f"{pmcid}.txt"
    meta_path = stage / "meta.json"
    stage_meta_path = stage / "stage_meta.json"

    cache_valid = False
    if txt_path.is_file() and meta_path.is_file() and stage_meta_path.is_file():
        try:
            sm = json.loads(stage_meta_path.read_text(encoding="utf-8"))
            cache_valid = isinstance(sm, dict) and sm.get("stage_version") == STAGE_VERSION
        except (OSError, ValueError):
            cache_valid = False

    if cache_valid:
        text = txt_path.read_text(encoding="utf-8")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        # Fetch XML + converted text from canonical PMC mirror / Europe PMC source
        xml_bytes, text, ids, source, cc_urls, licence_code = _fetch_article_xml_and_text(pmcid)
        meta = _extract_xml_metadata(pmcid, xml_bytes, ids, source, cc_urls, licence_code)
        _atomic_write_text(txt_path, text)
        _atomic_write_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False))
        _atomic_write_text(
            stage_meta_path,
            json.dumps(
                {"stage_version": STAGE_VERSION, "pmcid": pmcid, "source": meta.get("source")},
                indent=2,
            ),
        )

    digest = a4b_digest.build_curate_digest(pmcid, text, paper_meta=meta)
    word_count, _stat_sents = count_paper_words_and_result_stats(text)
    _atomic_write_text(stage / "digest.txt", digest["digest_text"])
    _atomic_write_text(stage / "sentences.json", json.dumps(digest["sentences"], ensure_ascii=False))
    _atomic_write_text(stage / "paper_map.json", json.dumps(digest["paper_map"], indent=2))

    return {
        "pmcid": pmcid,
        "stage_dir": str(stage),
        "text_path": str(txt_path),
        "digest_path": str(stage / "digest.txt"),
        "meta": meta,
        "paper_map": digest["paper_map"],
        "word_count": word_count,
        "total_sentences": digest["total_sentences"],
        "raw_chars": digest["raw_chars"],
        "digest_chars": digest["digest_chars"],
        "reduction_pct": digest["reduction_pct"],
        "sentences": digest["sentences"],
        "digest_text": digest["digest_text"],
        "paper_text": text,
    }


def _fetch_article_xml_and_text(pmcid: str) -> tuple[bytes, str, dict[str, str], str, list[str], str | None]:
    """Use `a4b.prep_paper.fetch_article_xml` (NCBI PMC mirror first, Europe PMC fallback)."""
    from a4b import prep_paper

    art = prep_paper.fetch_article_xml(pmcid)
    return art.xml, art.text, dict(art.ids), art.source, list(art.cc_urls), art.licence_code


def _extract_xml_metadata(
    pmcid: str,
    xml_bytes: bytes,
    ids: dict[str, str],
    source: str,
    cc_urls: list[str],
    licence_code: str | None,
) -> dict[str, Any]:
    from a4b import prep_paper

    meta, _warnings = prep_paper.extract_jats_metadata(
        xml_bytes,
        pmcid=pmcid,
        source=source,
        mirror_licence_code=licence_code,
    )
    meta["pmcid"] = meta.get("pmcid") or pmcid
    meta["pmid"] = meta.get("pmid") or ids.get("pmid")
    meta["doi"] = meta.get("doi") or ids.get("doi")
    meta["license"] = meta.get("license") or meta.get("licence")
    meta["source"] = source
    meta["year"] = meta.get("year") or datetime.date.today().year
    return meta


def cmd_check_a4b(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    rep = a4b_env.check_upstream_pin(cfg)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"STATUS: {rep['status']}  a4b={rep.get('a4b_version')}  registry={rep.get('registry_version')}  "
              f"index_ready={rep.get('registry_index_ready')}")
        if rep.get("schema_sha256"):
            print(f"  schema_sha256={len(rep['schema_sha256'])} pinned file(s)")
        for d in rep.get("schema_diffs") or []:
            print(f"  SCHEMA_DIFF: {d}")
        for d in rep.get("diffs") or []:
            print(f"  DIFF: {d}")
    return 0 if rep["ok"] and rep.get("registry_index_ready") else 1


def cmd_prep(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    res = stage_paper_external(args.pmcid, cache_dir=Path(args.out) if args.out else None, cfg=cfg)
    summary = {k: res[k] for k in ("pmcid", "stage_dir", "text_path", "digest_path", "meta", "paper_map",
                                   "total_sentences", "raw_chars", "digest_chars", "reduction_pct")}
    print(json.dumps(summary, indent=2))
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    repo = a4b_env.resolve_repo_dir(cfg)
    staged = stage_paper_external(args.pmcid, cache_dir=Path(args.cache_dir) if args.cache_dir else None, cfg=cfg)
    draft = json.loads(Path(args.draft).read_text(encoding="utf-8"))
    resolver = a4b_builder.RegistryResolver(repo)
    compiled = a4b_builder.compile_curate_draft(
        args.pmcid,
        draft,
        paper_meta=staged["meta"],
        sentences=staged["sentences"],
        paper_text=staged["paper_text"],
        resolver=resolver,
        registry_version=a4b_env.read_registry_version(repo),
        contributor=args.contributor or cfg.get("github_login") or "contributor",
        agent_name=args.agent or "agy",
        model_name=args.model or "gemini-4-neon-medium",
    )
    out_dir = Path(args.out_dir)
    a4b_builder.write_curate_entry(out_dir, compiled)
    rc, payload = a4b_builder.run_check_paper(
        out_dir,
        paper_text_file=Path(staged["text_path"]) if args.offline_text else None,
        verify_licence=not args.offline_text,
        cfg=cfg,
    )
    feedback = a4b_builder.format_repair_feedback(rc, payload, compiled, paper_map=staged["paper_map"])
    print(json.dumps({
        "check_rc": rc,
        "result": payload.get("result"),
        "claims": len(compiled["claims"]["claims"]),
        "experiments": len(compiled["experiments"]["experiments"]),
        "resolver_stats": compiled["resolver_stats"],
        "completeness": payload.get("completeness"),
        "warnings": compiled["warnings"],
        "repair_feedback": feedback,
    }, indent=2))
    return rc


def cmd_review_prep(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    repo = a4b_env.resolve_repo_dir(cfg)
    pdir = Path(args.paper_dir) if args.paper_dir else (repo / "papers" / args.pmcid[:7] / args.pmcid)
    staged = stage_paper_external(args.pmcid, cache_dir=Path(args.cache_dir) if args.cache_dir else None, cfg=cfg)
    rid = int(args.reviewer_id or cfg.get("github_user_id") or 1)
    resolver = a4b_builder.RegistryResolver(repo)
    pkt = a4b_digest.build_review_packet(pdir, rid, staged["paper_text"], paper_meta=staged["meta"], resolver=resolver)
    out_p = Path(staged["stage_dir"]) / f"review_packet_{rid}.txt"
    _atomic_write_text(out_p, pkt["packet_text"])
    print(json.dumps({
        "pmcid": args.pmcid,
        "reviewer_id": rid,
        "packet_path": str(out_p),
        "packet_chars": pkt["packet_chars"],
        "claim_ids": pkt["claim_ids"],
        "claims_with_data": pkt["claims_with_data"],
    }, indent=2))
    return 0


def cmd_review_build(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    repo = a4b_env.resolve_repo_dir(cfg)
    raw_reviewer = str(args.reviewer or cfg.get("github_login") or "").strip()
    raw_uid = int(args.reviewer_id or cfg.get("github_user_id") or 0)
    if not args.dry_run:
        if not raw_reviewer or raw_reviewer in ("your-github-login", "reviewer"):
            print(json.dumps({"passed": False, "problems": ["Set a real github_login (or --reviewer) or pass --dry-run."]}, indent=2))
            return 2
        if raw_uid <= 0:
            print(json.dumps({"passed": False, "problems": ["Set a real numeric github_user_id (or --reviewer-id) or pass --dry-run."]}, indent=2))
            return 2
    pdir = Path(args.paper_dir) if args.paper_dir else (repo / "papers" / args.pmcid[:7] / args.pmcid)
    staged = stage_paper_external(args.pmcid, cache_dir=Path(args.cache_dir) if args.cache_dir else None, cfg=cfg)
    rid = raw_uid or 1
    reviewer = raw_reviewer or "reviewer"
    resolver = a4b_builder.RegistryResolver(repo)
    pkt = a4b_digest.build_review_packet(pdir, rid, staged["paper_text"], paper_meta=staged["meta"], resolver=resolver)
    draft = json.loads(Path(args.draft).read_text(encoding="utf-8"))
    doc, build_probs = a4b_builder.compile_review_draft(
        pdir,
        draft,
        reviewer=reviewer,
        reviewer_id=rid,
        model_name=args.model or "gemini-4-neon-medium",
        sentences=pkt["sentences"],
        paper_text=staged["paper_text"],
        claim_ids=pkt["claim_ids"],
        claims_with_data=pkt["claims_with_data"],
    )
    out_file = Path(args.out_file) if args.out_file else (pdir / "reviews" / f"{reviewer.lower()}.yaml")
    check_probs = a4b_builder.write_and_check_review(pdir, out_file, doc, paper_text=staged["paper_text"]) if not build_probs else []
    all_probs = build_probs + check_probs
    print(json.dumps({"passed": len(all_probs) == 0, "out_file": str(out_file), "problems": all_probs}, indent=2))
    return 0 if not all_probs else 1


def cmd_rerun(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    repo = a4b_env.resolve_repo_dir(cfg)
    pdir = Path(args.paper_dir) if args.paper_dir else (repo / "papers" / args.pmcid[:7] / args.pmcid)
    res = a4b_builder.run_deterministic_rerun(
        pdir,
        contributor=args.contributor or cfg.get("github_login") or "contributor",
        contributor_id=int(args.contributor_id or cfg.get("github_user_id") or 1),
        agent_name=args.agent or "agents4bio-agent",
        model_name=args.model or "deterministic-python",
        dry_run=args.dry_run,
        fetch=not args.no_fetch,
        cfg=cfg,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


def cmd_check_local(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    s = local_llm.server_settings(cfg, args.backend)
    llama_bin = local_llm.find_lmstudio_llama_server()
    argv: list[str] = []
    argv_err = ""
    try:
        argv = local_llm.launch_argv(s)
    except local_llm.LocalServerError as exc:
        argv_err = str(exc)
    gguf_info = local_llm.inspect_gguf_args(argv)
    up = local_llm.server_up(s["base_url"], local_llm.api_key_for(s))
    served = []
    if up:
        try:
            served = local_llm.list_models(s["base_url"], local_llm.api_key_for(s))
        except local_llm.LocalServerError:
            served = []
    files_ok = (gguf_info["gguf_exists"] is not False) and (gguf_info["draft_gguf_exists"] is not False)
    model_arg_present = bool(gguf_info["gguf_path"])
    model_served_match = (not up) or (not s["model"]) or (s["model"] in served)
    ready = bool(
        (up and model_served_match)
        or (not up and argv and not argv_err and model_arg_present and files_ok)
    )
    rep = {
        "backend": args.backend,
        "base_url": s["base_url"],
        "server_up": up,
        "served_models": served,
        "configured_model": s["model"],
        "model_served_match": model_served_match,
        "model_arg_present": model_arg_present,
        "effort": s["effort"],
        "lmstudio_llama_server": llama_bin,
        "launch_argv": argv,
        "launch_error": argv_err,
        "gguf_path": gguf_info["gguf_path"],
        "gguf_exists": gguf_info["gguf_exists"],
        "missing_shards": gguf_info["missing_shards"],
        "draft_gguf_path": gguf_info["draft_gguf_path"],
        "draft_gguf_exists": gguf_info["draft_gguf_exists"],
        "ready": ready,
    }
    print(json.dumps(rep, indent=2))
    return 0 if rep["ready"] else 1


def cmd_check_handoff(args: argparse.Namespace) -> int:
    cfg = a4b_env.load_config(args.config)
    hs = gemini_handoff_cli.handoff_settings(cfg, str(a4b_env.WORKSPACE))
    rep = gemini_handoff_cli.run_doctor(
        hs["cli_path"], python_bin=hs["python_bin"], launch=bool(args.launch), port=hs["port"]
    )
    rep["configured_mode"] = hs["mode"]
    rep["configured_model"] = hs["model"]
    rep["configured_thinking"] = hs["thinking"]
    print(json.dumps(rep, indent=2))
    return 0 if rep.get("ok") else 1


def cmd_stats(args: argparse.Namespace) -> int:
    rep = benchmark.summarize_run_log(Path(args.run_log), args.mode)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        t = rep["totals"]
        print(
            f"tasks={t['tasks']} passed={t['passed']} turns={t['num_turns']} "
            f"total_tok={t['total_tokens']:,} uncached={t['uncached_input_tokens']:,} "
            f"cache_read={t['cache_read_tokens']:,} out={t['output_tokens']:,} "
            f"WTU={t['wtu']:,.1f} est_usd=${t['est_api_usd']:.4f} wall={t['wall_s']:.1f}s"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Safe, logged CLI helper for agents4bio-agent")
    ap.add_argument("--config", default="", help="Path to state/config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check-a4b")
    p_chk.add_argument("--json", action="store_true")

    p_prep = sub.add_parser("prep")
    p_prep.add_argument("pmcid")
    p_prep.add_argument("--out", default="")

    p_bld = sub.add_parser("build")
    p_bld.add_argument("pmcid")
    p_bld.add_argument("draft")
    p_bld.add_argument("--out-dir", required=True)
    p_bld.add_argument("--cache-dir", default="")
    p_bld.add_argument("--contributor", default="")
    p_bld.add_argument("--agent", default="agy")
    p_bld.add_argument("--model", default="")
    p_bld.add_argument("--offline-text", action="store_true")

    p_rp = sub.add_parser("review-prep")
    p_rp.add_argument("pmcid")
    p_rp.add_argument("--paper-dir", default="")
    p_rp.add_argument("--cache-dir", default="")
    p_rp.add_argument("--reviewer-id", type=int, default=0)

    p_rb = sub.add_parser("review-build")
    p_rb.add_argument("pmcid")
    p_rb.add_argument("draft")
    p_rb.add_argument("--paper-dir", default="")
    p_rb.add_argument("--out-file", default="")
    p_rb.add_argument("--cache-dir", default="")
    p_rb.add_argument("--reviewer", default="")
    p_rb.add_argument("--reviewer-id", type=int, default=0)
    p_rb.add_argument("--model", default="")
    p_rb.add_argument("--dry-run", action="store_true")

    p_rr = sub.add_parser("rerun")
    p_rr.add_argument("pmcid")
    p_rr.add_argument("--paper-dir", default="")
    p_rr.add_argument("--contributor", default="")
    p_rr.add_argument("--contributor-id", type=int, default=0)
    p_rr.add_argument("--agent", default="agents4bio-agent")
    p_rr.add_argument("--model", default="deterministic-python")
    p_rr.add_argument("--dry-run", action="store_true")
    p_rr.add_argument("--no-fetch", action="store_true")

    p_cl = sub.add_parser("check-local", help="Check local LM Studio llama-server / MTPLX binary, launch cmd, and status")
    p_cl.add_argument("--backend", default="lmstudio", choices=local_llm.LOCAL_BACKENDS)

    p_ch = sub.add_parser("check-handoff", help="Check agy-gemini-handoff CLI, isolated Chrome CDP, and Gemini Web sign-in")
    p_ch.add_argument("--launch", action="store_true", help="Launch isolated Chrome if not listening")

    p_st = sub.add_parser("stats")
    p_st.add_argument("--run-log", default=str(a4b_env.RUN_LOG_PATH))
    p_st.add_argument("--mode", default="")
    p_st.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    dispatch = {
        "check-a4b": cmd_check_a4b,
        "check-local": cmd_check_local,
        "check-handoff": cmd_check_handoff,
        "prep": cmd_prep,
        "build": cmd_build,
        "review-prep": cmd_review_prep,
        "review-build": cmd_review_build,
        "rerun": cmd_rerun,
        "stats": cmd_stats,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
