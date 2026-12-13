#!/usr/bin/env python3
"""Headless Claude Code (`claude -p`) reader backend for agents4bio-agent.

Runs in an empty folder outside the repo with `--tools ""`, `--system-prompt`, and `--strict-mcp-config`
so Claude Code's built-in coding prompt, CLAUDE.md, and MCP tool schemas never ride along.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

MODEL_ALIASES = {
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "haiku": "claude-haiku-5-5",
}


def resolve_model(name: str) -> str:
    n = (name or "").strip()
    return MODEL_ALIASES.get(n.lower(), n) or "claude-sonnet-5-5"


def find_claude(given: str = "", workspace: str = "") -> str:
    cands = [given, shutil.which("claude") or ""]
    if workspace:
        cands.append(os.path.join(workspace, "state", "bin", "claude"))
    for c in cands:
        if c and (shutil.which(c) or (os.path.isfile(c) and os.access(c, os.X_OK))):
            return c
    return ""


def normalize_claude_usage(env_out: dict[str, Any] | None) -> dict[str, Any]:
    env_out = env_out or {}
    per_model = env_out.get("modelUsage") or {}
    plain = cache_read = cache_write = out = 0
    if isinstance(per_model, dict) and per_model:
        for mu in per_model.values():
            if not isinstance(mu, dict):
                continue
            plain += int(mu.get("inputTokens") or 0)
            cache_read += int(mu.get("cacheReadInputTokens") or 0)
            cache_write += int(mu.get("cacheCreationInputTokens") or 0)
            out += int(mu.get("outputTokens") or 0)
    else:
        u = env_out.get("usage") or {}
        plain = int(u.get("input_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        cache_write = int(u.get("cache_creation_input_tokens") or 0)
        out = int(u.get("output_tokens") or 0)
    usage: dict[str, Any] = {
        "input_tokens": plain + cache_write,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_write,
        "output_tokens": out,
        "total_tokens": plain + cache_write + cache_read + out,
    }
    if isinstance(env_out.get("total_cost_usd"), (int, float)):
        usage["cost_usd"] = round(float(env_out["total_cost_usd"]), 6)
    if isinstance(env_out.get("num_turns"), int):
        usage["num_turns"] = env_out["num_turns"]
    return usage


def merge_claude_usage(first: dict[str, Any] | None, second: dict[str, Any] | None) -> dict[str, Any]:
    first, second = first or {}, second or {}
    if not first:
        return dict(second)
    if not second:
        return dict(first)
    keys = ("input_tokens", "cache_read_tokens", "output_tokens", "cost_usd")
    if all(float(second.get(k) or 0) >= float(first.get(k) or 0) for k in keys):
        return dict(second)
    out: dict[str, Any] = {}
    for k in set(first) | set(second):
        a, b = first.get(k), second.get(k)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
            out[k] = round(a + b, 6) if isinstance(a, float) or isinstance(b, float) else a + b
        else:
            out[k] = b if b is not None else a
    return out


def invoke_claude(
    claude_bin: str,
    prompt: str,
    model: str,
    effort: str,
    system_prompt: str,
    timeout_s: float,
    cwd: str,
    resume: str = "",
) -> tuple[str, str, dict[str, Any], str]:
    cmd = [
        claude_bin,
        "-p",
        prompt,
        "--model",
        resolve_model(model),
        "--output-format",
        "json",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
        "--strict-mcp-config",
    ]
    if effort:
        cmd += ["--effort", effort]
    if system_prompt:
        cmd += ["--system-prompt", system_prompt]
    if resume:
        cmd += ["--resume", resume]
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_s + 30)
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "timeout", {}, resume
    except OSError as e:
        return "ERROR", f"claude could not run: {e}", {}, resume
    try:
        env_out = json.loads(proc.stdout)
    except ValueError:
        return "ERROR", (proc.stderr or proc.stdout).strip()[:300], {}, resume
    usage = normalize_claude_usage(env_out)
    ok = env_out.get("subtype") == "success" and not env_out.get("is_error")
    return ("SUCCESS" if ok else "ERROR"), str(env_out.get("result") or "").strip(), usage, str(env_out.get("session_id") or resume)
