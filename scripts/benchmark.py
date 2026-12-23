#!/usr/bin/env python3
"""Cost-Weighted Token Units (WTU), API-equivalent USD, and A/B benchmark reporter for agents4bio-agent.

WTU = uncached_input + 0.05 * cache_read + 5.0 * output_and_thinking
(identical formula and 2026-12 reference rates to brightburrow/raredx-agent so numbers compare cleanly).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

MODEL_RATES_AS_OF = "2026-12"
# Reference API rates per 1M tokens: (uncached_input, cache_read, output_and_thinking)
MODEL_RATES: dict[str, tuple[float, float, float]] = {
    "gemini-4-neon": (3.00, 0.15, 15.00),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50),
    "gemini-4-carbon": (4.00, 0.20, 20.00),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
    "claude-opus-5-5": (4.00, 0.20, 20.00),
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
}


def _as_int(val: Any) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val)
    return 0


def _as_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def match_rates(model_name: str) -> tuple[tuple[float, float, float], bool]:
    m = (model_name or "").strip().lower().replace(".", "-")
    for prefix in sorted(MODEL_RATES, key=len, reverse=True):
        if prefix in m:
            return MODEL_RATES[prefix], True
    if "sonnet" in m:
        return MODEL_RATES["claude-sonnet-5-5"], True
    if "opus" in m:
        return MODEL_RATES["claude-opus-5-5"], True
    if "haiku" in m:
        return MODEL_RATES["claude-haiku-5-5"], True
    if any(tok in m for tok in ("qwen", "muse", "glimmer", "local", "llama")):
        return (0.0, 0.0, 0.0), True
    return MODEL_RATES["gemini-4-neon"], False


def compute_wtu(uncached_in: int, cache_read: int, output_tok: int) -> float:
    return float(uncached_in) + 0.05 * float(cache_read) + 5.0 * float(output_tok)


def compute_cost_usd(
    uncached_in: int,
    cache_read: int,
    output_tok: int,
    model_name: str,
    *,
    cache_creation: int = 0,
) -> tuple[float, bool]:
    """Estimate USD cost. When `cache_creation` is passed, applies the 0.25x input surcharge
    (since `claude_cli.normalize_claude_usage` already folds `cache_creation_tokens` into `input_tokens`,
    yielding 1.25x input total for prompt-cache writes)."""
    (r_in, r_cache, r_out), known = match_rates(model_name)
    cc_surcharge = max(0, int(cache_creation)) * (0.25 * r_in)
    cost = (uncached_in * r_in + cc_surcharge + cache_read * r_cache + output_tok * r_out) / 1_000_000.0
    return cost, known


def count_transcript_llm_turns(conv_id: str, brain_root: str = "~/.gemini/antigravity/brain") -> int | None:
    """Count real PLANNER_RESPONSE LLM calls from an Antigravity conversation transcript.jsonl."""
    if not conv_id:
        return None
    p = Path(os.path.expanduser(brain_root)) / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not p.is_file():
        return None
    turns = 0
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            row = json.loads(ln)
            if row.get("type") == "PLANNER_RESPONSE":
                it = _as_int(row.get("input_tokens"))
                ct = _as_int(row.get("cache_read_tokens"))
                ot = _as_int(row.get("output_tokens"))
                if it or ct or ot:
                    turns += 1
    except Exception:  # noqa: BLE001
        return None
    return turns or None


def usage_metrics(usage: dict[str, Any], model_name: str, *, conv_id: str = "") -> dict[str, Any]:
    """Compute standardized token/WTU/USD summary from normalized backend usage."""
    u = usage or {}
    uncached = _as_int(u.get("input_tokens"))
    cache_read = _as_int(u.get("cache_read_tokens"))
    cache_create = _as_int(u.get("cache_creation_tokens"))
    # Both agy and claude report output_tokens inclusive of thinking_tokens
    out_tok = _as_int(u.get("output_tokens"))
    thinking = _as_int(u.get("thinking_tokens"))
    if out_tok == 0 and thinking > 0:
        out_tok = thinking
    billed_io = uncached + out_tok
    processed = uncached + cache_read + out_tok
    wtu = compute_wtu(uncached, cache_read, out_tok)
    est_usd, known = compute_cost_usd(uncached, cache_read, out_tok, model_name, cache_creation=cache_create)
    exact_usd = _as_float(u.get("cost_usd"))
    llm_turns = count_transcript_llm_turns(conv_id) if conv_id else None
    raw_turns = _as_int(u.get("num_turns"))
    turns = llm_turns if llm_turns is not None else (raw_turns or (0 if processed == 0 else 1))
    return {
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "output_tokens": out_tok,
        "thinking_tokens": thinking,
        "total_tokens": billed_io,
        "processed_tokens": processed,
        "num_turns": turns,
        "wtu": round(wtu, 1),
        "est_api_usd": round(exact_usd if exact_usd is not None else est_usd, 4),
        "rate_known": known,
    }


def pct_delta(new_val: float, base_val: float) -> str:
    if base_val == 0:
        return "n/a"
    d = ((new_val - base_val) / base_val) * 100.0
    return f"{d:+.1f}%"


def summarize_run_log(run_log_path: Path, mode_filter: str = "") -> dict[str, Any]:
    rows = []
    if run_log_path.is_file():
        for ln in run_log_path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if mode_filter and r.get("mode") != mode_filter:
                continue
            rows.append(r)

    totals = {
        "tasks": len(rows),
        "passed": sum(1 for r in rows if r.get("status") in ("passed", "submitted")),
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "num_turns": 0,
        "wtu": 0.0,
        "est_api_usd": 0.0,
        "wall_s": 0.0,
        "unknown_rate_tasks": 0,
    }
    for r in rows:
        m = usage_metrics(r.get("usage") or {}, str(r.get("model") or ""))
        for k in ("uncached_input_tokens", "cache_read_tokens", "output_tokens", "total_tokens", "num_turns"):
            totals[k] += m[k]
        totals["wtu"] = round(totals["wtu"] + m["wtu"], 1)
        totals["est_api_usd"] = round(totals["est_api_usd"] + m["est_api_usd"], 4)
        totals["wall_s"] = round(totals["wall_s"] + (_as_float(r.get("wall_s")) or 0.0), 1)
        if not m["rate_known"]:
            totals["unknown_rate_tasks"] += 1
    return {"totals": totals, "rows": rows}


def verify_archived_results(results_dir: Path | None = None) -> dict[str, Any]:
    """Recompute the 9-task A/B benchmark table directly from archived raw JSON logs.

    Zero external dependencies, zero network, zero API keys.
    """
    base_dir = results_dir or (Path(__file__).resolve().parent.parent / "results" / "ab_vs_raw_join_2026-12-12")
    raw7 = json.loads((base_dir / "raw_join_7tasks.json").read_text(encoding="utf-8"))["raw_join"]
    v1_7 = json.loads((base_dir / "workflow_v1_7tasks.json").read_text(encoding="utf-8"))["workflow"]
    v2_log = [
        json.loads(line)
        for line in (base_dir / "workflow_v2_run_log.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    v2_fix = json.loads((base_dir / "workflow_v2_pmc10724693_fixed.json").read_text(encoding="utf-8"))["workflow"][0]
    hard = json.loads((base_dir / "hard_eval_2tasks.json").read_text(encoding="utf-8"))["tests"]

    def _row_tuple(m: dict[str, Any], wall_s: float) -> tuple[int, int, int, float, float, float]:
        uncached = _as_int(m.get("uncached_input_tokens"))
        cache_read = _as_int(m.get("cache_read_tokens"))
        out_tok = _as_int(m.get("output_tokens"))
        processed = uncached + cache_read + out_tok
        return (processed, uncached, out_tok, float(m.get("wtu") or 0.0), float(m.get("est_api_usd") or 0.0), float(wall_s))

    raw_by_mode: dict[str, list[tuple[int, int, int, float, float, float]]] = {"curate": [], "review": [], "rerun": []}
    for r in raw7:
        raw_by_mode[r["mode"]].append(_row_tuple(r["metrics"], r["wall_s"]))

    v2_by_mode: dict[str, list[tuple[int, int, int, float, float, float]]] = {"curate": [], "review": [], "rerun": []}
    for r in v2_log:
        if r.get("status") != "passed":
            continue
        m = usage_metrics(r.get("usage") or {}, str(r.get("model") or ""))
        v2_by_mode[r["mode"]].append(_row_tuple(m, r["wall_s"]))
    v2_by_mode["curate"].append(_row_tuple(v2_fix["metrics"], v2_fix["wall_s"]))
    for r in v1_7:
        if r["mode"] == "rerun":
            v2_by_mode["rerun"].append(_row_tuple(r["metrics"], r["wall_s"]))

    raw_hard: list[tuple[int, int, int, float, float, float]] = []
    v2_hard: list[tuple[int, int, int, float, float, float]] = []
    for k in ("adversarial_review", "non_reuse_curate"):
        raw_hard.append(_row_tuple(hard[k]["raw_join"]["metrics"], hard[k]["raw_join"]["wall_s"]))
        v2_hard.append(_row_tuple(hard[k]["workflow"]["metrics"], hard[k]["workflow"]["wall_s"]))

    def _agg(rows: list[tuple[int, int, int, float, float, float]]) -> dict[str, Any]:
        return {
            "tasks": len(rows),
            "processed_tokens": sum(x[0] for x in rows),
            "uncached_input_tokens": sum(x[1] for x in rows),
            "output_tokens": sum(x[2] for x in rows),
            "wtu": round(sum(x[3] for x in rows), 1),
            "est_api_usd": round(sum(x[4] for x in rows), 4),
            "wall_s": round(sum(x[5] for x in rows), 1),
        }

    suites: list[dict[str, Any]] = []
    for label, r_rows, w_rows in [
        ("Real Curate (3 papers)", raw_by_mode["curate"], v2_by_mode["curate"]),
        ("Real Claim Review (3 papers)", raw_by_mode["review"], v2_by_mode["review"]),
        ("Real Data Rerun (1 paper)", raw_by_mode["rerun"], v2_by_mode["rerun"]),
        ("Hard Edge Cases (2 tasks)", raw_hard, v2_hard),
        (
            "Grand Total (9 tasks)",
            raw_by_mode["curate"] + raw_by_mode["review"] + raw_by_mode["rerun"] + raw_hard,
            v2_by_mode["curate"] + v2_by_mode["review"] + v2_by_mode["rerun"] + v2_hard,
        ),
    ]:
        ra, wa = _agg(r_rows), _agg(w_rows)
        suites.append(
            {
                "suite": label,
                "raw": ra,
                "workflow_v2": wa,
                "delta": {
                    "processed_tokens": pct_delta(wa["processed_tokens"], ra["processed_tokens"]),
                    "uncached_input_tokens": pct_delta(wa["uncached_input_tokens"], ra["uncached_input_tokens"]),
                    "output_tokens": pct_delta(wa["output_tokens"], ra["output_tokens"]),
                    "wtu": pct_delta(wa["wtu"], ra["wtu"]),
                    "wall_s": pct_delta(wa["wall_s"], ra["wall_s"]),
                },
            }
        )
    return {"results_dir": str(base_dir), "suites": suites}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure WTU and API-equivalent cost from agents4bio-agent logs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pt = sub.add_parser("tokens")
    pt.add_argument("--run-log", default=str(Path(__file__).resolve().parent.parent / "state" / "run_log.jsonl"))
    pt.add_argument("--mode", default="")
    pt.add_argument("--json", action="store_true")

    pc = sub.add_parser("compare")
    pc.add_argument("baseline_json")
    pc.add_argument("workflow_json")

    pv = sub.add_parser("verify-results", help="Recompute the 9-task README A/B table directly from archived results/")
    pv.add_argument("--results-dir", default="")
    pv.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "verify-results":
        rep = verify_archived_results(Path(args.results_dir) if args.results_dir else None)
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            print("| Suite | Processed Tokens (Raw -> v2) | Uncached In | Output+Think | WTU / Est. Cost | Wall Time |")
            print("|---|---:|---:|---:|---:|---:|")
            for s in rep["suites"]:
                r, w, d = s["raw"], s["workflow_v2"], s["delta"]
                print(
                    f"| {s['suite']} | {d['processed_tokens']} ({r['processed_tokens']:,} -> {w['processed_tokens']:,}) "
                    f"| {d['uncached_input_tokens']} | {d['output_tokens']} "
                    f"| {d['wtu']} (${r['est_api_usd']:.2f} -> ${w['est_api_usd']:.2f}) | {d['wall_s']} |"
                )
        return 0

    if args.cmd == "tokens":
        rep = summarize_run_log(Path(args.run_log), args.mode)
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            t = rep["totals"]
            warn = (
                f" [WARN: {t['unknown_rate_tasks']} task(s) used fallback pricing]"
                if t.get("unknown_rate_tasks")
                else ""
            )
            print(
                f"tasks={t['tasks']} passed={t['passed']} turns={t['num_turns']} "
                f"total_tok={t['total_tokens']:,} uncached={t['uncached_input_tokens']:,} "
                f"cache_read={t['cache_read_tokens']:,} out={t['output_tokens']:,} "
                f"WTU={t['wtu']:,.1f} est_usd=${t['est_api_usd']:.4f} wall={t['wall_s']:.1f}s{warn}"
            )
        return 0

    base = json.loads(Path(args.baseline_json).read_text(encoding="utf-8"))
    wf = json.loads(Path(args.workflow_json).read_text(encoding="utf-8"))
    bt, wt = base.get("totals", base), wf.get("totals", wf)
    for k in ("total_tokens", "uncached_input_tokens", "cache_read_tokens", "output_tokens", "wtu", "est_api_usd", "num_turns"):
        bv, wv = float(bt.get(k) or 0), float(wt.get(k) or 0)
        print(f"{k:<24} baseline={bv:>12,.2f}  workflow={wv:>12,.2f}  delta={pct_delta(wv, bv)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
