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
    if "qwen" in m or "local" in m or "llama" in m:
        return (0.0, 0.0, 0.0), True
    return MODEL_RATES["gemini-4-neon"], False


def compute_wtu(uncached_in: int, cache_read: int, output_tok: int) -> float:
    return float(uncached_in) + 0.05 * float(cache_read) + 5.0 * float(output_tok)


def compute_cost_usd(uncached_in: int, cache_read: int, output_tok: int, model_name: str) -> tuple[float, bool]:
    (r_in, r_cache, r_out), known = match_rates(model_name)
    cost = (uncached_in * r_in + cache_read * r_cache + output_tok * r_out) / 1_000_000.0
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
                it = int(row.get("input_tokens") or 0)
                ct = int(row.get("cache_read_tokens") or 0)
                ot = int(row.get("output_tokens") or 0)
                if it or ct or ot:
                    turns += 1
    except Exception:  # noqa: BLE001
        return None
    return turns or None


def usage_metrics(usage: dict[str, Any], model_name: str, *, conv_id: str = "") -> dict[str, Any]:
    """Compute standardized token/WTU/USD summary from normalized backend usage."""
    u = usage or {}
    uncached = int(u.get("input_tokens") or 0)
    cache_read = int(u.get("cache_read_tokens") or 0)
    # Both agy and claude report output_tokens inclusive of thinking_tokens
    out_tok = int(u.get("output_tokens") or 0)
    thinking = int(u.get("thinking_tokens") or 0)
    if out_tok == 0 and thinking > 0:
        out_tok = thinking
    billed_io = uncached + out_tok
    processed = uncached + cache_read + out_tok
    wtu = compute_wtu(uncached, cache_read, out_tok)
    est_usd, known = compute_cost_usd(uncached, cache_read, out_tok, model_name)
    exact_usd = float(u["cost_usd"]) if isinstance(u.get("cost_usd"), (int, float)) else None
    llm_turns = count_transcript_llm_turns(conv_id) if conv_id else None
    turns = llm_turns if llm_turns is not None else int(u.get("num_turns") or (0 if processed == 0 else 1))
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
    }
    for r in rows:
        m = usage_metrics(r.get("usage") or {}, str(r.get("model") or ""))
        for k in ("uncached_input_tokens", "cache_read_tokens", "output_tokens", "total_tokens", "num_turns"):
            totals[k] += m[k]
        totals["wtu"] = round(totals["wtu"] + m["wtu"], 1)
        totals["est_api_usd"] = round(totals["est_api_usd"] + m["est_api_usd"], 4)
        totals["wall_s"] = round(totals["wall_s"] + float(r.get("wall_s") or 0.0), 1)
    return {"totals": totals, "rows": rows}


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
    args = ap.parse_args(argv)

    if args.cmd == "tokens":
        rep = summarize_run_log(Path(args.run_log), args.mode)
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

    base = json.loads(Path(args.baseline_json).read_text(encoding="utf-8"))
    wf = json.loads(Path(args.workflow_json).read_text(encoding="utf-8"))
    bt, wt = base.get("totals", base), wf.get("totals", wf)
    for k in ("total_tokens", "uncached_input_tokens", "cache_read_tokens", "output_tokens", "wtu", "est_api_usd", "num_turns"):
        bv, wv = float(bt.get(k) or 0), float(wt.get(k) or 0)
        print(f"{k:<24} baseline={bv:>12,.2f}  workflow={wv:>12,.2f}  delta={pct_delta(wv, bv)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
