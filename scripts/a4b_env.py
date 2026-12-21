#!/usr/bin/env python3
"""Environment, paths, config, and upstream pin resolution for agents4bio-agent.

Ensures the Agents4Bio SDK (`a4b`), shared registry SQLite index (`A4B_REGISTRY_INDEX`), and
external paper/figure caches live strictly outside any git working tree, matching `join.txt`.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

WORKSPACE = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = WORKSPACE / "scripts"
STATE_DIR = WORKSPACE / "state"
CONFIG_PATH = STATE_DIR / "config.json"
EXAMPLE_CONFIG_PATH = STATE_DIR / "config.example.json"
RUN_LOG_PATH = STATE_DIR / "run_log.jsonl"
UPSTREAM_PIN_PATH = SCRIPTS_DIR / "upstream_pin.json"
RUBRICS_DIR = WORKSPACE / ".agents" / "skills" / "agents4bio-worker" / "references"
PMCID_RE = re.compile(r"^PMC[0-9]{4,12}$")


def validate_pmcid(pmcid: str) -> str:
    """Validate canonical `PMC<digits>` format before using a PMCID in file or git paths."""
    s = str(pmcid or "").strip()
    if not PMCID_RE.fullmatch(s):
        raise ValueError(f"Invalid PMCID {pmcid!r}: expected 'PMC' followed by 4-12 digits")
    return s


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else CONFIG_PATH
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    if EXAMPLE_CONFIG_PATH.is_file():
        return json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    return {}


def resolve_repo_dir(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    raw = os.environ.get("A4B_REPO_DIR") or cfg.get("a4b_repo_dir") or "vendor/Agents4Bio"
    p = Path(os.path.expanduser(str(raw)))
    if not p.is_absolute():
        p = (WORKSPACE / p).resolve()
    return p


def resolve_venv_python(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    raw = os.environ.get("A4B_VENV_PYTHON") or cfg.get("a4b_venv_python") or ".venv/bin/python"
    p = Path(os.path.expanduser(str(raw)))
    if not p.is_absolute():
        p = Path(os.path.abspath(WORKSPACE / p))
    if p.is_file():
        return p
    return Path(sys.executable)


def resolve_a4b_bin(cfg: dict[str, Any] | None = None) -> Path:
    py = resolve_venv_python(cfg)
    cand = py.parent / "a4b"
    if cand.is_file():
        return cand
    return Path("a4b")


def resolve_registry_index_dir(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    raw = os.environ.get("A4B_REGISTRY_INDEX") or cfg.get("registry_index_dir") or "~/.cache/a4b/registry_index"
    p = Path(os.path.expanduser(str(raw))).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def resolve_external_cache_dir(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    raw = os.environ.get("A4B_EXTERNAL_CACHE") or cfg.get("external_cache_dir") or "~/.cache/a4b/paper_cache"
    p = Path(os.path.expanduser(str(raw))).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def ensure_a4b_importable(cfg: dict[str, Any] | None = None) -> Path:
    """Add Agents4Bio's src/ to sys.path and set A4B_REGISTRY_INDEX so in-process imports work."""
    repo = resolve_repo_dir(cfg)
    src = repo / "src"
    if src.is_dir() and str(src) not in sys.path:
        sys.path.insert(0, str(src))
    reg_dir = resolve_registry_index_dir(cfg)
    os.environ.setdefault("A4B_REGISTRY_INDEX", str(reg_dir))
    return repo


def reexec_in_venv_if_needed() -> None:
    """If yaml/jsonschema are unavailable in the current interpreter, re-exec under .venv/bin/python."""
    try:
        import jsonschema  # noqa: F401
        import yaml  # noqa: F401
        return
    except ImportError:
        py = resolve_venv_python()
        if py.is_file() and Path(sys.executable).resolve() != py.resolve():
            os.execv(str(py), [str(py), *sys.argv])


def a4b_subprocess_env(cfg: dict[str, Any] | None = None, text_cache: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    reg_dir = resolve_registry_index_dir(cfg)
    env["A4B_REGISTRY_INDEX"] = str(reg_dir)
    if text_cache is not None:
        env["A4B_TEXT_CACHE"] = str(text_cache)
    else:
        tc = resolve_external_cache_dir(cfg) / "text_cache"
        tc.mkdir(parents=True, exist_ok=True)
        env["A4B_TEXT_CACHE"] = str(tc)
    venv_bin = str(resolve_venv_python(cfg).parent)
    env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
    return env


_INCLUDE_RE = re.compile(r"<!--\s*INCLUDE:([^\s>]+)\s*-->")


def read_registry_version(repo_dir: Path) -> str:
    seed = repo_dir / "registry" / "seed_terms.yaml"
    if not seed.is_file():
        return ""
    try:
        lines = seed.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    non_empty: list[str] = []
    for raw in lines[:40]:
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        non_empty.append(ln)
        if re.match(r"^(?:registry_)?version\s*:", ln, re.IGNORECASE):
            return ln.split(":", 1)[1].strip().strip("'\"")
    if non_empty:
        first = non_empty[0]
        if ":" in first:
            return first.split(":", 1)[1].strip().strip("'\"")
        return first
    return ""


def get_playbook_provenance(mode: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    repo = resolve_repo_dir(cfg)
    a4b_bin = resolve_a4b_bin(cfg)
    try:
        proc = subprocess.run(
            [str(a4b_bin), "playbook", mode, "--json"],
            cwd=str(repo),
            env=a4b_subprocess_env(cfg),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"error": f"a4b playbook {mode} failed: {exc}", "formatted": ""}
    if proc.returncode != 0:
        return {"error": (proc.stderr or proc.stdout).strip(), "formatted": ""}
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {"error": "invalid json from a4b playbook", "formatted": ""}


def check_upstream_pin(cfg: dict[str, Any] | None = None, *, pin_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compare installed a4b version, registry_version, playbook content SHA-256, and optional
    schema_sha256 entries against scripts/upstream_pin.json.

    Pins playbook *content* SHA-256 when present so routine paper merges on upstream main do not falsely
    trigger UPSTREAM_CHANGED, while any actual playbook/schema/SDK change (or unreadable pin inputs) halts.
    """
    pin = pin_override if pin_override is not None else (
        json.loads(UPSTREAM_PIN_PATH.read_text(encoding="utf-8")) if UPSTREAM_PIN_PATH.is_file() else {}
    )
    repo = resolve_repo_dir(cfg)
    reg_idx = resolve_registry_index_dir(cfg) / "registry_v1.sqlite"
    cur_reg_ver = read_registry_version(repo)
    playbooks_cur: dict[str, str] = {}
    playbooks_sha_cur: dict[str, str] = {}
    schema_sha_cur: dict[str, str] = {}
    sdk_ver = ""
    diffs: list[str] = []

    if not repo.is_dir():
        return {"ok": False, "status": "MISSING_REPO", "repo": str(repo), "diffs": [f"Missing Agents4Bio clone at {repo}"]}

    pinned_shas = pin.get("playbook_sha256") or {}
    for mode in ("curate", "review", "rerun"):
        info = get_playbook_provenance(mode, cfg)
        if info.get("error"):
            diffs.append(f"playbook {mode} error: {info['error']}")
            continue
        sdk_ver = sdk_ver or str(info.get("a4b_version") or "")
        commit = str(info.get("commit") or "")
        content = str(info.get("content") or "")
        if not content.strip():
            diffs.append(f"playbook {mode} content empty or missing")
            playbooks_cur[mode] = commit
            playbooks_sha_cur[mode] = ""
            continue
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        playbooks_cur[mode] = commit
        playbooks_sha_cur[mode] = sha
        pinned_sha = pinned_shas.get(mode)
        if pinned_sha:
            if sha != pinned_sha:
                diffs.append(f"playbook {mode} content changed: pinned={pinned_sha[:12]} current={sha[:12]}")
        else:
            pinned_c = (pin.get("playbooks") or {}).get(mode)
            if pinned_c and commit and commit != pinned_c:
                diffs.append(f"playbook {mode} commit changed: pinned={pinned_c[:10]} current={commit[:10]}")

    if pin.get("a4b_version") and sdk_ver and sdk_ver != pin["a4b_version"]:
        diffs.append(f"a4b version changed: pinned={pin['a4b_version']} current={sdk_ver}")
    if pin.get("registry_version"):
        if not cur_reg_ver:
            diffs.append("registry_version missing or unreadable from registry/seed_terms.yaml")
        elif cur_reg_ver != pin["registry_version"]:
            diffs.append(f"registry_version changed: pinned={pin['registry_version']} current={cur_reg_ver}")

    pinned_schemas = pin.get("schema_sha256") or {}
    if isinstance(pinned_schemas, dict):
        repo_resolved = repo.resolve()
        for rel_path, expected_sha in pinned_schemas.items():
            if not isinstance(rel_path, str) or not expected_sha:
                continue
            target = (repo / rel_path).resolve()
            if not target.is_relative_to(repo_resolved) or not target.is_file():
                diffs.append(f"schema missing or outside repo: {rel_path}")
                schema_sha_cur[rel_path] = ""
                continue
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            schema_sha_cur[rel_path] = actual_sha
            if actual_sha != expected_sha:
                diffs.append(f"schema {rel_path} changed: pinned={expected_sha[:12]} current={actual_sha[:12]}")

    result: dict[str, Any] = {
        "ok": len(diffs) == 0,
        "status": "OK" if not diffs else "UPSTREAM_CHANGED",
        "repo": str(repo),
        "a4b_version": sdk_ver,
        "registry_version": cur_reg_ver,
        "registry_index_ready": reg_idx.is_file(),
        "registry_index_path": str(reg_idx),
        "playbooks": playbooks_cur,
        "playbook_sha256": playbooks_sha_cur,
        "diffs": diffs,
    }
    if schema_sha_cur:
        result["schema_sha256"] = schema_sha_cur
    return result


def _expand_rubric_includes(text: str, rubrics_dir: Path, *, depth: int = 0) -> str:
    if depth > 2:
        raise ValueError("Rubric INCLUDE nesting exceeded max depth (2)")
    root = rubrics_dir.resolve()

    def _replace(match: re.Match[str]) -> str:
        rel = match.group(1).strip()
        if not rel or "/" in rel or "\\" in rel or ".." in rel:
            raise ValueError(f"Unsafe rubric INCLUDE target {rel!r}: must be a sibling filename")
        target = (root / rel).resolve()
        if target.parent != root or not target.is_file():
            raise FileNotFoundError(f"Rubric INCLUDE target not found inside rubrics dir: {rel!r}")
        included = target.read_text(encoding="utf-8").strip()
        return _expand_rubric_includes(included, root, depth=depth + 1)

    return _INCLUDE_RE.sub(_replace, text)


def load_rubric(kind: str, *, rubrics_dir: Path | None = None) -> str:
    base_dir = Path(rubrics_dir) if rubrics_dir is not None else RUBRICS_DIR
    name = "curate-rubric.md" if kind == "curate" else "review-rubric.md"
    raw = (base_dir / name).read_text(encoding="utf-8").strip()
    return _expand_rubric_includes(raw, base_dir).strip()
