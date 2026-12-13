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
    so when `b` is >= `a` on all core counters, `b` already includes `a` and is kept as-is.
    """
    a, b = a or {}, b or {}
    if not a:
        return dict(b)
    if not b:
        return dict(a)
    keys = ("input_tokens", "cache_read_tokens", "output_tokens", "total_tokens")
    if all(int(b.get(k) or 0) >= int(a.get(k) or 0) for k in keys):
        return dict(b)
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = out.get(k, 0) + v
    return out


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
    env_out = None
    # agy may print notices before the final JSON line; try full parse then last JSON line
    try:
        env_out = json.loads(raw_out)
    except ValueError:
        for line in reversed(raw_out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    env_out = json.loads(line)
                    break
                except ValueError:
                    pass
    if not isinstance(env_out, dict):
        return "ERROR", (proc.stderr or raw_out or "agy printed nothing").strip()[:400], {}, conv_id

    status = str(env_out.get("status") or "ERROR").upper()
    reply = str(env_out.get("response") or env_out.get("error") or "").strip()
    if status == "WAITING" and not allow_tools:
        status, reply = "ERROR", "agy waited for a tool approval; the reader has no tools"
    usage = normalize_agy_usage(env_out.get("usage"), env_out.get("num_turns"))
    return ("SUCCESS" if status == "SUCCESS" else "ERROR"), reply, usage, str(env_out.get("conversation_id") or conv_id)
