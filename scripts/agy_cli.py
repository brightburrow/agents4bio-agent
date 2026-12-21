#!/usr/bin/env python3
"""Headless Antigravity CLI (`agy -p`) reader backend for agents4bio-agent.

Runs in an empty folder outside any git repository with `--sandbox`, `--disable-slash-commands`,
and without `--dangerously-skip-permissions`, so the reader cannot invoke tools and returns
pure structured text/JSON in a single turn. Repair turns resume the same `--conversation` so
the rubric and paper digest are never re-sent uncached.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_EFFORT = "medium"


def find_agy(given: str = "", workspace: str = "") -> str:
    cands = [given, shutil.which("agy") or ""]
    if workspace:
        cands.append(os.path.join(workspace, "state", "bin", "agy"))
    for c in cands:
        if c and (shutil.which(c) or (os.path.isfile(c) and os.access(c, os.X_OK))):
            return c
    return ""


def build_agy_cmd(
    agy_bin: str,
    prompt: str,
    model: str,
    effort: str,
    timeout_s: float,
    conv_id: str = "",
    *,
    allow_tools: bool = False,
    json_schema: str = "",
) -> list[str]:
    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model or DEFAULT_MODEL,
        "--output-format",
        "json",
        "--print-timeout",
        f"{max(1, int(timeout_s))}s",
        "--sandbox",
    ]
    if not allow_tools:
        cmd += ["--disable-slash-commands"]
    else:
        cmd += ["--dangerously-skip-permissions"]
    if effort:
        cmd += ["--effort", effort]
    if conv_id:
        cmd += ["--conversation", conv_id]
    if json_schema:
        cmd += ["--json-schema", json_schema]
    return cmd


def normalize_agy_usage(u: dict[str, Any] | None, num_turns: int | None = None) -> dict[str, Any]:
    u = u or {}
    out: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"):
        v = u.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[key] = int(v)
    if "total_tokens" not in out and out:
        out["total_tokens"] = (
            out.get("input_tokens", 0)
            + out.get("output_tokens", 0)
            + out.get("cache_read_tokens", 0)
        )
    if isinstance(num_turns, int) and num_turns > 0:
        out["num_turns"] = num_turns
    return out


def merge_usage(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any]:
    """Combine usage across resumed `agy -p --conversation` turns without double-counting.

    `agy -p --conversation` reports cumulative session totals (mirroring `claude -p --resume`),
    though a single counter can occasionally stay flat or dip across turns (and turn 2 may report
    higher uncached `input_tokens` when context misses cache). When `b` looks cumulative (more
    turns than `a`, or every shared core counter is >= `a`), merge per-key with `max` instead of
    falling back to an additive sum that would double-count the entire session.
    """
    a, b = a or {}, b or {}
    if not a:
        return dict(b)
    if not b:
        return dict(a)
    keys = ("input_tokens", "cache_read_tokens", "output_tokens", "total_tokens")
    shared_keys = [k for k in keys if k in a and k in b]
    a_turns = int(a.get("num_turns") or 0) if not isinstance(a.get("num_turns"), bool) else 0
    b_turns = int(b.get("num_turns") or 0) if not isinstance(b.get("num_turns"), bool) else 0
    all_non_decreasing = bool(shared_keys) and all(int(b.get(k) or 0) >= int(a.get(k) or 0) for k in shared_keys)
    looks_cumulative = all_non_decreasing or (b_turns > a_turns > 0)
    if looks_cumulative:
        out: dict[str, Any] = {}
        for k in set(a) | set(b):
            va, vb = a.get(k), b.get(k)
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and not isinstance(va, bool) and not isinstance(vb, bool):
                out[k] = max(va, vb)
            elif vb is not None:
                out[k] = vb
            else:
                out[k] = va
        return out
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            prev = out.get(k, 0)
            out[k] = (prev if isinstance(prev, (int, float)) and not isinstance(prev, bool) else 0) + v
    return out


def _parse_last_json_dict(raw_out: str) -> dict[str, Any] | None:
    s = (raw_out or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    dec = json.JSONDecoder()
    last_obj: dict[str, Any] | None = None
    idx = 0
    while True:
        pos = s.find("{", idx)
        if pos < 0:
            return last_obj
        try:
            obj, end_rel = dec.raw_decode(s[pos:])
            if isinstance(obj, dict):
                last_obj = obj
                idx = pos + max(1, end_rel)
                continue
        except ValueError:
            pass
        idx = pos + 1


def invoke_agy(
    agy_bin: str,
    prompt: str,
    model: str,
    effort: str,
    timeout_s: float,
    cwd: str,
    conv_id: str = "",
    *,
    allow_tools: bool = False,
    json_schema: str = "",
    env: dict[str, str] | None = None,
) -> tuple[str, str, dict[str, Any], str]:
    """Run one headless `agy -p` turn. Returns (status, reply, usage, conversation_id)."""
    cmd = build_agy_cmd(
        agy_bin, prompt, model, effort, timeout_s, conv_id,
        allow_tools=allow_tools, json_schema=json_schema,
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s + 45,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "timeout", {}, conv_id
    except OSError as e:
        return "ERROR", f"agy could not run: {e}", {}, conv_id

    raw_out = (proc.stdout or "").strip()
    # agy may print notices before a single- or multi-line JSON object; scan via raw_decode and take the last dict.
    env_out = _parse_last_json_dict(raw_out)
    if not isinstance(env_out, dict):
        return "ERROR", (proc.stderr or raw_out or "agy printed nothing").strip()[:400], {}, conv_id

    status = str(env_out.get("status") or "ERROR").upper()
    reply = str(env_out.get("response") or env_out.get("error") or "").strip()
    if status == "WAITING" and not allow_tools:
        status, reply = "ERROR", "agy waited for a tool approval; the reader has no tools"
    usage = normalize_agy_usage(env_out.get("usage"), env_out.get("num_turns"))
    out_status = "SUCCESS" if status == "SUCCESS" else ("TIMEOUT" if status == "TIMEOUT" else "ERROR")
    return out_status, reply, usage, str(env_out.get("conversation_id") or conv_id)
