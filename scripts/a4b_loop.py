#!/usr/bin/env python3
"""Autonomous split-model continuous loop runner for Agents for Biology (`--mode loop`).

Designed to run hands-free for hours or overnight directly in a terminal with zero supervisor
tokens, combining:
  - Cloud curation (default: Gemini 4 Hydrogen medium via `agy -p`)
  - Local $0 claim reviews (default: Qwen4 35B-A3B xhigh via headless LM Studio `llama-server`)
  - Optional 0-token Stage-1 data reruns (`a4b reproduce-data`, respecting the 5/24h upstream cap)

Built-in safety rails:
  - Requires `owner_approved: true` in `state/config.json` (unless `--dry-run`)
  - Checks `state/stop_requested` before every task and during sleeps (graceful stop)
  - Verifies upstream playbook content SHA-256 (`a4b_env.check_upstream_pin`) before starting & periodically
  - Hard budget cap (`--max-cost-usd`), unit cap (`--max-units`, 0 = unlimited), and circuit breaker
    (`--max-consecutive-failures`)
  - Strict staged-file whitelist before every `git commit` + automatic PR spacing (>= 65s)
  - Clean desk lease management (`a4b beat` / `a4b release`) and git cleanup on skip/failure
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import a4b_builder  # noqa: E402
import a4b_env  # noqa: E402
import gemini_handoff_cli  # noqa: E402
import local_llm  # noqa: E402

STOP_FILE = a4b_env.STATE_DIR / "stop_requested"
STATUS_FILE = a4b_env.STATE_DIR / "loop_status.json"
UPSTREAM_REPO = "Harlan144/Agents4Bio"


class _LoopTerminated(BaseException):
    """Raised on SIGTERM/SIGHUP so `with LocalServerSession` and `finally:` run full teardown."""

    _force_stop_server = True

    def __init__(self, sig_name: str):
        super().__init__(f"terminated by {sig_name}")
        self.sig_name = sig_name


class _GhQueryError(RuntimeError):
    """Raised when `gh` cannot verify whether a paper already has a claiming/open PR."""


class LeaseHeartbeat:
    """Periodically renew an active desk lease (`a4b beat <lease_id>`) while a long task runs."""

    def __init__(
        self,
        lease_id: str,
        repo: Path,
        cfg: dict[str, Any],
        *,
        beat_every_s: int = 600,
        interval_s: float | None = None,
        beat_fn=None,
        log=print,
    ):
        self.lease_id = str(lease_id or "").strip()
        self.repo = repo
        self.cfg = cfg
        clamped = max(600, min(3600, int(beat_every_s or 600)))
        self.interval_s = (
            float(interval_s)
            if interval_s is not None
            else max(60.0, min(clamped * 0.5, clamped - 60.0))
        )
        self._beat_fn = beat_fn
        self.log = log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.beats_sent = 0
        self.errors = 0

    def _beat_once(self) -> None:
        try:
            if self._beat_fn is not None:
                self._beat_fn(self.lease_id)
                self.beats_sent += 1
                return
            a4b_bin = str(a4b_env.resolve_a4b_bin(self.cfg))
            rc, _, err = _run(
                [a4b_bin, "beat", self.lease_id],
                cwd=self.repo,
                env=_desk_env(self.cfg),
                timeout=30,
            )
            if rc == 0:
                self.beats_sent += 1
            else:
                self.errors += 1
                self.log(f"[loop] lease beat {self.lease_id[:8]} failed (rc={rc}): {err.strip()[:120]}")
        except Exception as exc:
            self.errors += 1
            self.log(f"[loop] lease beat {self.lease_id[:8]} error: {exc}")

    def _run_loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._beat_once()

    def __enter__(self) -> "LeaseHeartbeat":
        if self.lease_id:
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name=f"a4b-beat-{self.lease_id[:8]}",
                daemon=True,
            )
            self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=5.0)
            self._thread = None


def check_git_remotes(repo: Path) -> None:
    """Verify `vendor/Agents4Bio` has both a fork `origin` remote and `upstream` pointing to Harlan144/Agents4Bio."""
    rc_u, url_u, _ = _run(["git", "remote", "get-url", "upstream"], cwd=repo, timeout=15)
    rc_o, url_o, _ = _run(["git", "remote", "get-url", "origin"], cwd=repo, timeout=15)
    if rc_u != 0 or not url_u.strip():
        raise RuntimeError(
            "Missing git remote 'upstream' in vendor/Agents4Bio. Live loop requires 'origin' = your fork "
            "and 'upstream' = https://github.com/Harlan144/Agents4Bio.git (see README Setup)."
        )
    if rc_o != 0 or not url_o.strip():
        raise RuntimeError(
            "Missing git remote 'origin' (your fork) in vendor/Agents4Bio (see README Setup)."
        )
    if UPSTREAM_REPO.lower() in url_o.strip().lower():
        raise RuntimeError(
            f"git remote 'origin' in vendor/Agents4Bio points to {UPSTREAM_REPO} instead of your fork; "
            "set 'origin' to your fork and 'upstream' to Harlan144/Agents4Bio (see README Setup)."
        )


def default_loop_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = dict(cfg.get("loop") or {})
    c_backend = str(raw.get("curate_backend") or "agy")
    routing = cfg.get("a4b_routing") or {}
    curate_route = routing.get(f"curate_{c_backend}") or routing.get("curate_agy") or {}
    return {
        "curate_backend": c_backend,
        "curate_model": str(raw.get("curate_model") or curate_route.get("model") or ("Hydrogen" if c_backend == "gemini_handoff" else "gemini-4-hydrogen")),
        "curate_effort": str(raw.get("curate_effort") or curate_route.get("effort") or "medium"),
        "review_backend": str(raw.get("review_backend") or "lmstudio"),
        "review_model": str(raw.get("review_model") or ""),
        "review_effort": str(raw.get("review_effort") or "xhigh"),
        "include_reruns": bool(raw.get("include_reruns", True)),
        "review_every_n_papers": int(raw.get("review_every_n_papers") or cfg.get("review_every_n_papers") or 3),
        "max_units": int(raw.get("max_units", 0)),
        "max_cost_usd": float(raw.get("max_cost_usd", 5.0)),
        "max_consecutive_failures": int(raw.get("max_consecutive_failures", 3)),
        "min_curate_words": int(raw.get("min_curate_words", 500)),
        "pr_spacing_seconds": int(raw.get("pr_spacing_seconds") or cfg.get("pr_spacing_seconds") or 65),
        "idle_sleep_seconds": int(raw.get("idle_sleep_seconds", 120)),
        "max_reruns_per_24h": int(raw.get("max_reruns_per_24h", 5)),
    }


def choose_next_kind(
    *,
    curates_since_review: int,
    review_every_n: int,
    only_kind: str = "",
    try_rerun_next: bool = False,
    include_reruns: bool = True,
    reruns_last_24h: int = 0,
    max_reruns_per_24h: int = 5,
) -> str:
    """Deterministic task-mix scheduler: N curates -> 1 review -> optional 0-token rerun."""
    if only_kind in ("curate", "review", "rerun"):
        return only_kind
    if try_rerun_next and include_reruns and reruns_last_24h < max_reruns_per_24h:
        return "rerun"
    if review_every_n > 0 and curates_since_review >= review_every_n:
        return "review"
    return "curate"


def verify_staged_paths(staged: list[str], *, mode: str, pmcid: str, login: str) -> list[str]:
    """Return a list of policy violations if staged git paths stray outside the single allowed target."""
    try:
        pmcid = a4b_env.validate_pmcid(pmcid)
    except ValueError as exc:
        return [str(exc)]
    shard = pmcid[:7]
    prefix = f"papers/{shard}/{pmcid}/"
    login_low = login.lower()
    if mode == "curate":
        allowed = {f"{prefix}paper.yaml", f"{prefix}experiments.yaml", f"{prefix}claims.yaml"}
        required = set(allowed)
    elif mode == "review":
        allowed = {f"{prefix}reviews/{login_low}.yaml"}
        required = set(allowed)
    elif mode == "rerun":
        allowed = {f"{prefix}reproductions/{login_low}.yaml"}
        required = set(allowed)
    else:
        return [f"unknown mode {mode!r}"]

    staged_set = {p.strip() for p in staged if p.strip()}
    violations: list[str] = []
    extra = sorted(staged_set - allowed)
    missing = sorted(required - staged_set)
    if extra:
        violations.append(f"disallowed staged files: {extra}")
    if missing:
        violations.append(f"missing required staged files: {missing}")
    return violations


def stop_requested(stop_file: Path = STOP_FILE) -> bool:
    return stop_file.is_file()


def interruptible_sleep(seconds: float, *, stop_file: Path = STOP_FILE, poll_s: float = 2.0) -> bool:
    """Sleep up to `seconds`, waking early if `stop_file` appears. Returns True if interrupted."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if stop_requested(stop_file):
            return True
        rem = end - time.monotonic()
        if rem <= 0:
            return False
        time.sleep(min(poll_s, rem))


def write_status(doc: dict[str, Any], path: Path = STATUS_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _gh_token() -> str:
    try:
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=15)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _desk_env(cfg: dict[str, Any]) -> dict[str, str]:
    env = a4b_env.a4b_subprocess_env(cfg)
    tok = _gh_token()
    if tok:
        env["GH_TOKEN"] = tok
    return env


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None, timeout: float = 120.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def sync_upstream_main(repo: Path, *, log=print) -> bool:
    """Ensure `vendor/Agents4Bio` is clean and fast-forwarded to `upstream/main`."""
    _run(["git", "checkout", "-f", "main"], cwd=repo)
    _run(["git", "reset", "--hard", "HEAD"], cwd=repo)
    _run(["git", "clean", "-fd", "papers"], cwd=repo)
    rc, _, err = _run(["git", "fetch", "upstream", "main", "--depth", "1"], cwd=repo, timeout=90)
    if rc != 0:
        log(f"[loop] git fetch upstream main failed: {err.strip()[:200]}")
        return False
    rc, _, err = _run(["git", "checkout", "-B", "main", "upstream/main"], cwd=repo, timeout=60)
    if rc != 0:
        log(f"[loop] git checkout upstream/main failed: {err.strip()[:200]}")
        return False
    return True


def cleanup_branch(repo: Path, branch: str) -> None:
    _run(["git", "checkout", "-f", "main"], cwd=repo)
    _run(["git", "reset", "--hard", "main"], cwd=repo)
    _run(["git", "clean", "-fd", "papers"], cwd=repo)
    if branch and branch != "main":
        _run(["git", "branch", "-D", branch], cwd=repo)


def _extract_json_block(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    idx = s.find("{")
    if idx >= 0:
        try:
            obj = json.loads(s[idx:])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            pass
    return None


def lease_from_desk(
    kind: str,
    repo: Path,
    cfg: dict[str, Any],
    *,
    seen_pmcids: set[str],
    log=print,
) -> dict[str, Any] | None:
    """Request the next task via `a4b next`. Handles find-papers JSON fallback cleanly."""
    a4b_bin = str(a4b_env.resolve_a4b_bin(cfg))
    flag = "--paper" if kind == "curate" else ("--review" if kind == "review" else "--rerun")
    cmd = [a4b_bin, "next", flag, "--json"]
    rc, out, err = _run(cmd, cwd=repo, env=_desk_env(cfg), timeout=120)
    data = _extract_json_block(out)
    if rc != 0 or not data:
        if isinstance(data, dict) and (data.get("error") or data.get("reason")):
            msg = str(data.get("error") or data.get("reason"))
        else:
            lines = [ln.strip() for ln in (err or out).splitlines() if ln.strip() and ln.strip() not in ("{", "}")]
            msg = lines[-1] if lines else f"exit {rc}"
        log(f"[loop] a4b next {flag} unavailable: {msg[:180]}")
        if kind in ("review", "rerun"):
            login = str(cfg.get("github_login") or "").strip()
            local_cand = pick_local_eligible_target(kind, repo, login, seen_pmcids, check_open_prs=True, log=log)
            if local_cand:
                local_cand["playbook_formatted"] = a4b_env.get_playbook_provenance(kind, cfg).get("formatted") or ""
                log(f"[loop] Falling back to eligible local {kind} paper on main: {local_cand['pmcid']}")
                return local_cand
        return None

    # Direct desk lease
    if data.get("paper"):
        raw_pmcid = str(data["paper"])
        lease_id = str(data.get("lease_id") or "")
        try:
            pmcid = a4b_env.validate_pmcid(raw_pmcid)
        except ValueError as exc:
            log(f"[loop] Rejecting malformed desk PMCID: {exc}")
            if lease_id:
                release_lease(lease_id, "declined", repo, cfg)
            return None
        if pmcid in seen_pmcids:
            if lease_id:
                release_lease(lease_id, "declined", repo, cfg)
            return None
        beat_raw = data.get("beat_every")
        try:
            beat_every = max(600, min(3600, int(beat_raw))) if beat_raw else 600
        except (TypeError, ValueError):
            beat_every = 600
        return {
            "pmcid": pmcid,
            "title": str(data.get("title") or ""),
            "lease_id": lease_id,
            "beat_every": beat_every,
            "kind": kind,
            "playbook_formatted": str((data.get("playbook_provenance") or {}).get("formatted") or ""),
        }

    # Fallback `find-papers` JSON payload on `--paper`
    if kind == "curate":
        cand_lists: list[list[dict[str, Any]]] = []
        if isinstance(data.get("papers"), list):
            cand_lists.append(data["papers"])
        try:
            chosen = _pick_open_curate_from_lists(cand_lists, repo, seen_pmcids, cfg)
            if chosen:
                return chosen
            # Escalate to deeper shuffled find-papers pools (`starter` limit=100, then `ageing` limit=100)
            for set_name in ("starter", "ageing"):
                rc2, out2, _ = _run(
                    [a4b_bin, "find-papers", "--set", set_name, "--limit", "100", "--json"],
                    cwd=repo,
                    env=_desk_env(cfg),
                    timeout=120,
                )
                d2 = _extract_json_block(out2) if rc2 == 0 else None
                if isinstance((d2 or {}).get("papers"), list):
                    chosen = _pick_open_curate_from_lists([d2["papers"]], repo, seen_pmcids, cfg)
                    if chosen:
                        log(f"[loop] Selected open curate paper via find-papers --set {set_name}: {chosen['pmcid']}")
                        return chosen
        except _GhQueryError as exc:
            log(f"[loop] Aborting curate candidate scan (gh error, failing closed): {exc}")
            return None
        log("[loop] curate fallback: all scanned find-papers candidates were already claimed or entered")
    return None


def _pick_open_curate_from_lists(
    lists: list[list[dict[str, Any]]],
    repo: Path,
    seen_pmcids: set[str],
    cfg: dict[str, Any],
) -> dict[str, Any] | None:
    for papers in lists:
        for cand in papers:
            if not isinstance(cand, dict):
                continue
            try:
                pmcid = a4b_env.validate_pmcid(str(cand.get("pmcid") or ""))
            except ValueError:
                continue
            if pmcid in seen_pmcids:
                continue
            if cand.get("status") != "open":
                continue
            if cand.get("access_status") != "open_access_reuse":
                continue
            if cand.get("preprint"):
                continue
            if (repo / "papers" / pmcid[:7] / pmcid / "paper.yaml").is_file():
                seen_pmcids.add(pmcid)
                continue
            if _is_paper_claimed_or_merged(pmcid, raise_on_error=True):
                seen_pmcids.add(pmcid)
                continue
            return {
                "pmcid": pmcid,
                "title": str(cand.get("title") or ""),
                "lease_id": "",
                "beat_every": 600,
                "kind": "curate",
                "playbook_formatted": a4b_env.get_playbook_provenance("curate", cfg).get("formatted") or "",
            }
    return None


def _is_pr_claiming(pr: dict[str, Any], *, now_utc: datetime.datetime | None = None, stale_draft_hours: float = 6.0) -> bool:
    """Match a4b's claiming policy: merged PRs, non-draft open PRs, or active draft PRs (<6h old) claim a paper."""
    state = str(pr.get("state") or "").upper()
    if state == "MERGED":
        return True
    if state != "OPEN":
        return False
    if not pr.get("isDraft"):
        return True
    upd_raw = str(pr.get("updatedAt") or "").strip()
    if not upd_raw:
        return True
    try:
        upd = datetime.datetime.fromisoformat(upd_raw.replace("Z", "+00:00"))
        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        age_h = (now - upd).total_seconds() / 3600.0
        return age_h < stale_draft_hours
    except ValueError:
        return True


def _is_paper_claimed_or_merged(
    pmcid: str,
    *,
    stale_draft_hours: float = 6.0,
    raise_on_error: bool = False,
) -> bool:
    """Return True if an active/merged PR claims `pmcid`. Fails CLOSED (True or raises) on `gh` errors."""
    rc, out, err = _run(
        [
            "gh", "pr", "list", "-R", UPSTREAM_REPO,
            "--state", "all", "--search", pmcid,
            "--json", "number,state,isDraft,updatedAt,title",
        ],
        cwd=a4b_env.WORKSPACE,
        timeout=30,
    )
    if rc != 0:
        if raise_on_error:
            raise _GhQueryError(f"gh pr list exited {rc} for {pmcid}: {(err or out).strip()[:160]}")
        return True
    try:
        arr = json.loads(out)
        if not isinstance(arr, list):
            if raise_on_error:
                raise _GhQueryError(f"gh pr list returned non-list JSON for {pmcid}")
            return True
        for pr in arr:
            if not isinstance(pr, dict):
                continue
            title = str(pr.get("title") or "")
            if pmcid.lower() not in title.lower():
                continue
            if _is_pr_claiming(pr, stale_draft_hours=stale_draft_hours):
                return True
        return False
    except ValueError as exc:
        if raise_on_error:
            raise _GhQueryError(f"gh pr list returned invalid JSON for {pmcid}: {exc}") from None
        return True


def beat_and_release_lease(lease_id: str, pr_num: str, repo: Path, cfg: dict[str, Any]) -> None:
    if not lease_id:
        return
    a4b_bin = str(a4b_env.resolve_a4b_bin(cfg))
    env = _desk_env(cfg)
    if pr_num:
        _run([a4b_bin, "beat", lease_id, "--pr", pr_num], cwd=repo, env=env, timeout=30)
    _run([a4b_bin, "release", lease_id, "--reason", "done"], cwd=repo, env=env, timeout=30)


def release_lease(lease_id: str, reason: str, repo: Path, cfg: dict[str, Any]) -> None:
    if not lease_id:
        return
    a4b_bin = str(a4b_env.resolve_a4b_bin(cfg))
    _run([a4b_bin, "release", lease_id, "--reason", reason], cwd=repo, env=_desk_env(cfg), timeout=30)


def _has_open_pr_for(pmcid: str, kind: str, *, raise_on_error: bool = False) -> bool:
    """Return True if an open PR already targets `pmcid` for this `kind`. Fails CLOSED on `gh` errors."""
    rc, out, err = _run(
        ["gh", "pr", "list", "-R", UPSTREAM_REPO, "--state", "open", "--search", pmcid, "--json", "title,headRefName"],
        cwd=a4b_env.WORKSPACE,
        timeout=30,
    )
    if rc != 0:
        if raise_on_error:
            raise _GhQueryError(f"gh pr list exited {rc} for {pmcid} ({kind}): {(err or out).strip()[:160]}")
        return True
    try:
        arr = json.loads(out)
        if not isinstance(arr, list):
            if raise_on_error:
                raise _GhQueryError(f"gh pr list returned non-list JSON for {pmcid} ({kind})")
            return True
        for pr in arr:
            title = str(pr.get("title") or "").lower()
            ref = str(pr.get("headRefName") or "").lower()
            if pmcid.lower() in title or pmcid.lower() in ref:
                if kind == "review" and ("review" in title or "review" in ref):
                    return True
                if kind == "rerun" and ("rerun" in title or "reproduction" in title or "rerun" in ref):
                    return True
        return False
    except ValueError as exc:
        if raise_on_error:
            raise _GhQueryError(f"gh pr list returned invalid JSON for {pmcid} ({kind}): {exc}") from None
        return True


def pick_local_eligible_target(
    kind: str,
    repo: Path,
    login: str,
    seen_pmcids: set[str],
    *,
    check_open_prs: bool = False,
    log=print,
) -> dict[str, Any] | None:
    """Select an eligible merged paper on `main` following review.md / rerun.md eligibility rules."""
    papers_root = repo / "papers"
    if not papers_root.is_dir():
        return None
    login_low = login.lower()
    # Reverse sort prioritizes newest merged papers first
    for p_yaml in sorted(papers_root.glob("PMC*/PMC*/paper.yaml"), reverse=True):
        pdir = p_yaml.parent
        try:
            pmcid = a4b_env.validate_pmcid(pdir.name)
        except ValueError:
            continue
        if pmcid in seen_pmcids:
            continue
        txt = p_yaml.read_text(encoding="utf-8", errors="replace")
        if login_low and f"contributor: {login_low}" in txt.lower():
            continue
        if kind == "review":
            if "access_status: open_access_reuse" not in txt:
                continue
            if (pdir / "data.yaml").is_file():
                d_txt = (pdir / "data.yaml").read_text(encoding="utf-8", errors="replace")
                if login_low and f"contributor: {login_low}" in d_txt.lower():
                    continue
            revs = list((pdir / "reviews").glob("*.yaml")) if (pdir / "reviews").is_dir() else []
            if len(revs) >= 2 or (login_low and (pdir / "reviews" / f"{login_low}.yaml").is_file()):
                continue
            if check_open_prs:
                try:
                    if _has_open_pr_for(pmcid, "review", raise_on_error=True):
                        seen_pmcids.add(pmcid)
                        continue
                except _GhQueryError as exc:
                    log(f"[loop] Aborting local review fallback scan (gh error, failing closed): {exc}")
                    return None
            return {"pmcid": pmcid, "title": "", "lease_id": "", "beat_every": 600, "kind": "review", "playbook_formatted": ""}
        if kind == "rerun":
            if not (pdir / "data.yaml").is_file():
                continue
            d_txt = (pdir / "data.yaml").read_text(encoding="utf-8", errors="replace")
            if login_low and f"contributor: {login_low}" in d_txt.lower():
                continue
            if login_low and (pdir / "reproductions" / f"{login_low}.yaml").is_file():
                continue
            if check_open_prs:
                try:
                    if _has_open_pr_for(pmcid, "rerun", raise_on_error=True):
                        seen_pmcids.add(pmcid)
                        continue
                except _GhQueryError as exc:
                    log(f"[loop] Aborting local rerun fallback scan (gh error, failing closed): {exc}")
                    return None
            return {"pmcid": pmcid, "title": "", "lease_id": "", "beat_every": 600, "kind": "rerun", "playbook_formatted": ""}
        if kind == "curate":
            if "access_status: open_access_reuse" not in txt:
                continue
            return {"pmcid": pmcid, "title": "", "lease_id": "", "beat_every": 600, "kind": "curate", "playbook_formatted": ""}
    return None


def pick_dry_run_target(kind: str, repo: Path, login: str, seen_pmcids: set[str]) -> dict[str, Any] | None:
    """Select an eligible local paper for offline `--dry-run` testing without calling the live desk."""
    return pick_local_eligible_target(kind, repo, login, seen_pmcids, check_open_prs=False)


def _build_review_pr_body(pmcid: str, res: dict[str, Any], playbook_line: str) -> str:
    tally = res.get("verdict_tally") or {}
    parts = [f"{v} `{k}`" for k, v in sorted(tally.items())]
    summary = ", ".join(parts) or "completed"
    return (
        f"Paper: {pmcid}\n"
        f"Agent: {res.get('backend') or 'lmstudio'}\n"
        f"Model: {res.get('model') or 'unknown'}\n"
        f"Playbook: {playbook_line}\n\n"
        f"Independent claim review of {res.get('sampled_count', 0)} sampled claims ({summary}), "
        "validated with `a4b check-review` (`RESULT: passed`).\n"
    )


def _build_rerun_pr_body(pmcid: str, playbook_line: str) -> str:
    return (
        f"Paper: {pmcid}\n"
        "Agent: agents4bio-agent\n"
        "Model: deterministic-python\n"
        f"Playbook: {playbook_line}\n\n"
        "Deterministic Stage-1 `data.yaml` reproduction receipt validated with `a4b check-data`.\n"
    )


def _commit_push_open_pr(
    *,
    repo: Path,
    branch: str,
    mode: str,
    pmcid: str,
    login: str,
    title: str,
    body_path: Path,
    add_path: str,
    last_pr_ts: float,
    pr_spacing_s: int,
    stop_file: Path,
    log=print,
) -> tuple[bool, str, str, float]:
    """Stage, whitelist-verify, commit, space PRs, push branch, and open PR. Returns (ok, pr_url, err, new_pr_ts)."""
    rc, _, err = _run(["git", "add", add_path], cwd=repo)
    if rc != 0:
        return False, "", f"git add failed: {err.strip()}", last_pr_ts

    rc, staged_out, _ = _run(["git", "diff", "--cached", "--name-only"], cwd=repo)
    if rc != 0:
        return False, "", "git diff --cached failed", last_pr_ts
    violations = verify_staged_paths(staged_out.splitlines(), mode=mode, pmcid=pmcid, login=login)
    if violations:
        return False, "", "; ".join(violations), last_pr_ts

    commit_msg = f"{pmcid}: {title[:72]}" if mode == "curate" else (
        f"{pmcid}: claim review" if mode == "review" else f"{pmcid}: data reproduction receipt"
    )
    rc, _, err = _run(["git", "commit", "-m", commit_msg], cwd=repo)
    if rc != 0:
        return False, "", f"git commit failed: {err.strip()}", last_pr_ts

    # Enforce PR spacing before opening the next PR
    if last_pr_ts > 0 and pr_spacing_s > 0:
        wait_s = pr_spacing_s - (time.time() - last_pr_ts)
        if wait_s > 1:
            log(f"[loop] Respecting PR spacing: waiting {wait_s:.0f}s before pushing {pmcid}...")
            if interruptible_sleep(wait_s, stop_file=stop_file):
                return False, "", "stop_requested during PR spacing", last_pr_ts

    rc, _, err = _run(["git", "push", "-u", "origin", branch], cwd=repo, timeout=90)
    if rc != 0:
        return False, "", f"git push failed: {err.strip()}", last_pr_ts

    pr_title = f"{pmcid}: {title[:110]}" if (mode == "curate" and title) else (
        f"{pmcid}: claim review" if mode == "review" else f"{pmcid}: data rerun"
    )
    rc, pr_out, err = _run(
        [
            "gh", "pr", "create",
            "--repo", UPSTREAM_REPO,
            "--head", f"{login}:{branch}",
            "--title", pr_title,
            "--body-file", str(body_path),
        ],
        cwd=repo,
        timeout=60,
    )
    if rc != 0:
        return False, "", f"gh pr create failed: {err.strip()}", last_pr_ts
    pr_url = pr_out.strip().splitlines()[-1].strip()
    return True, pr_url, "", time.time()


def run_loop(
    *,
    cfg: dict[str, Any],
    curate_backend: str = "",
    curate_model: str = "",
    curate_effort: str = "",
    review_backend: str = "",
    review_model: str = "",
    review_effort: str = "",
    only_kind: str = "",
    include_reruns: bool | None = None,
    review_every_n: int | None = None,
    max_units: int | None = None,
    max_cost_usd: float | None = None,
    max_consecutive_failures: int | None = None,
    min_curate_words: int | None = None,
    pr_spacing_seconds: int | None = None,
    idle_sleep_seconds: int | None = None,
    dry_run: bool = False,
    keep_server: bool = False,
    allow_launch: bool = True,
    allow_sleep: bool = False,
    stop_file: Path = STOP_FILE,
    status_file: Path = STATUS_FILE,
    log=print,
) -> dict[str, Any]:
    """Run the autonomous split-model loop until stop_file, budget, max_units, or circuit breaker."""
    import run_a4b  # local import avoids circular import at module load

    s = default_loop_settings(cfg)
    c_backend = curate_backend or s["curate_backend"]
    c_model = curate_model or s["curate_model"]
    c_effort = curate_effort or s["curate_effort"]
    r_backend = review_backend or s["review_backend"]
    r_model = review_model or s["review_model"]
    r_effort = review_effort or s["review_effort"]
    inc_reruns = s["include_reruns"] if include_reruns is None else include_reruns
    rev_every = s["review_every_n_papers"] if review_every_n is None else review_every_n
    cap_units = s["max_units"] if max_units is None else max_units
    cap_cost = s["max_cost_usd"] if max_cost_usd is None else max_cost_usd
    cap_fail = s["max_consecutive_failures"] if max_consecutive_failures is None else max_consecutive_failures
    min_words = s["min_curate_words"] if min_curate_words is None else min_curate_words
    pr_space = s["pr_spacing_seconds"] if pr_spacing_seconds is None else pr_spacing_seconds
    idle_s = s["idle_sleep_seconds"] if idle_sleep_seconds is None else idle_sleep_seconds
    max_reruns_24h = s["max_reruns_per_24h"]

    if not dry_run and not cfg.get("owner_approved", False):
        raise RuntimeError("owner_approved is false in state/config.json; pass --dry-run or approve in config.")

    login = str(cfg.get("github_login") or "").strip()
    uid = int(cfg.get("github_user_id") or 0)
    if not dry_run and (not login or login == "your-github-login" or uid <= 0):
        raise RuntimeError("Set valid github_login and numeric github_user_id in state/config.json before live loop.")
    login = login or "dryrun"
    uid = uid or 999999

    repo = a4b_env.resolve_repo_dir(cfg)
    if not dry_run:
        check_git_remotes(repo)
    pin = a4b_env.check_upstream_pin(cfg)
    if not pin.get("ok") or not pin.get("registry_index_ready"):
        raise RuntimeError(f"Preflight failed ({pin.get('status')}): {pin.get('diffs')}")

    uses_handoff = (
        (only_kind in ("", "curate") and c_backend == "gemini_handoff")
        or (only_kind in ("", "review") and r_backend == "gemini_handoff")
    )
    if not dry_run and uses_handoff:
        hs = gemini_handoff_cli.handoff_settings(cfg, str(a4b_env.WORKSPACE))
        doc = gemini_handoff_cli.run_doctor(
            hs["cli_path"], python_bin=hs["python_bin"], launch=True, port=hs["port"]
        )
        if not doc.get("ok"):
            raise RuntimeError(f"gemini-handoff preflight failed: {doc.get('message') or 'not ready'}")

    status_doc: dict[str, Any] = {
        "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "state": "running",
        "stop_reason": "",
        "dry_run": dry_run,
        "routing": {
            "curate": {"backend": c_backend, "model": c_model, "effort": c_effort},
            "review": {"backend": r_backend, "model": r_model or "(server default)", "effort": r_effort},
            "include_reruns": inc_reruns,
            "review_every_n_papers": rev_every,
        },
        "limits": {
            "max_units": cap_units,
            "max_cost_usd": cap_cost,
            "max_consecutive_failures": cap_fail,
            "min_curate_words": min_words,
        },
        "completed": 0,
        "curates": 0,
        "reviews": 0,
        "reruns": 0,
        "skipped": 0,
        "failed": 0,
        "consecutive_failures": 0,
        "session_cost_usd": 0.0,
        "prs": [],
        "last_event": {},
    }
    write_status(status_doc, status_file)

    # Determine which local backend (if any) needs a persistent LocalServerSession across the loop
    local_backend = ""
    if only_kind != "curate" and r_backend in local_llm.LOCAL_BACKENDS:
        local_backend = r_backend
    elif only_kind != "review" and c_backend in local_llm.LOCAL_BACKENDS:
        local_backend = c_backend

    resolver = a4b_builder.RegistryResolver(repo)
    seen_pmcids: set[str] = set()
    curates_since_review = 0
    try_rerun_next = False
    rerun_timestamps: list[float] = []
    last_pr_ts = 0.0
    units_done = 0

    log(
        f"[loop] Starting {'DRY-RUN ' if dry_run else 'LIVE '}split-model loop: "
        f"curate={c_backend}:{c_model}({c_effort}), review={r_backend}({r_effort}), "
        f"every={rev_every}, max_units={cap_units or 'unlimited'}, "
        f"max_cost={f'${cap_cost:.2f}' if cap_cost > 0 else 'unlimited'}"
    )

    prev_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_term(signum: int, _frame: Any) -> None:
            sig_name = signal.Signals(signum).name.lower()
            raise _LoopTerminated(sig_name)

        for sig_attr in ("SIGTERM", "SIGHUP"):
            sig = getattr(signal, sig_attr, None)
            if sig is not None:
                prev_handlers[int(sig)] = signal.signal(sig, _handle_term)

    active_lease_id = ""
    active_branch = ""
    try:
        with run_a4b.LocalServerSession(
            local_backend,
            cfg,
            allow_launch=allow_launch,
            keep_server=keep_server,
            allow_sleep=allow_sleep,
            log=log,
        ) as server_session:
            while True:
                if stop_requested(stop_file):
                    status_doc["stop_reason"] = "stop_requested"
                    break
                if cap_units > 0 and units_done >= cap_units:
                    status_doc["stop_reason"] = "max_units_reached"
                    break
                if cap_cost > 0 and status_doc["session_cost_usd"] >= cap_cost:
                    status_doc["stop_reason"] = "max_cost_usd_reached"
                    break
                if status_doc["consecutive_failures"] >= cap_fail:
                    status_doc["stop_reason"] = "max_consecutive_failures"
                    break

                # Sync upstream main and verify playbook content SHA-256 BEFORE every live task
                if not dry_run:
                    if not sync_upstream_main(repo, log=log):
                        status_doc["consecutive_failures"] += 1
                        status_doc["last_event"] = {"event": "sync_failed"}
                        write_status(status_doc, status_file)
                        if interruptible_sleep(30, stop_file=stop_file):
                            status_doc["stop_reason"] = "stop_requested"
                            break
                        continue
                    pin = a4b_env.check_upstream_pin(cfg)
                    if not pin.get("ok"):
                        status_doc["stop_reason"] = f"upstream_changed: {pin.get('diffs')}"
                        break

                now = time.time()
                rerun_timestamps = [t for t in rerun_timestamps if now - t < 86400]
                kind = choose_next_kind(
                    curates_since_review=curates_since_review,
                    review_every_n=rev_every,
                    only_kind=only_kind,
                    try_rerun_next=try_rerun_next,
                    include_reruns=inc_reruns,
                    reruns_last_24h=len(rerun_timestamps),
                    max_reruns_per_24h=max_reruns_24h,
                )

                # Lease / pick target
                task = (
                    pick_dry_run_target(kind, repo, login, seen_pmcids)
                    if dry_run
                    else lease_from_desk(kind, repo, cfg, seen_pmcids=seen_pmcids, log=log)
                )
                if not task and kind == "rerun":
                    try_rerun_next = False
                    continue
                if not task and kind == "review" and not only_kind:
                    # No review waiting right now; fall back to curate
                    curates_since_review = 0
                    kind = "curate"
                    task = (
                        pick_dry_run_target("curate", repo, login, seen_pmcids)
                        if dry_run
                        else lease_from_desk("curate", repo, cfg, seen_pmcids=seen_pmcids, log=log)
                    )
                if not task:
                    log(f"[loop] No {kind} task available right now; sleeping {idle_s}s...")
                    status_doc["last_event"] = {"event": "idle", "kind": kind}
                    write_status(status_doc, status_file)
                    if dry_run or interruptible_sleep(idle_s, stop_file=stop_file):
                        status_doc["stop_reason"] = "queue_empty" if dry_run else "stop_requested"
                        break
                    continue

                pmcid = a4b_env.validate_pmcid(task["pmcid"])
                lease_id = task.get("lease_id") or ""
                beat_every = int(task.get("beat_every") or 600)
                playbook_line = task.get("playbook_formatted") or (
                    a4b_env.get_playbook_provenance(kind, cfg).get("formatted") or ""
                )
                seen_pmcids.add(pmcid)
                branch = f"{kind}-{pmcid}"
                shard = pmcid[:7]
                active_lease_id = lease_id if not dry_run else ""
                active_branch = branch if not dry_run else ""
                log(f"[loop] >>> Task #{units_done + 1}: {kind.upper()} {pmcid} (lease={lease_id[:8] or 'none'})")

                try:
                    with LeaseHeartbeat(
                        lease_id if not dry_run else "",
                        repo,
                        cfg,
                        beat_every_s=beat_every,
                        log=log,
                    ):
                        if not dry_run:
                            rc, _, err = _run(["git", "checkout", "-B", branch, "main"], cwd=repo)
                            if rc != 0:
                                raise RuntimeError(f"git checkout -B {branch} failed: {err.strip()}")

                        if kind == "curate":
                            if c_backend in local_llm.LOCAL_BACKENDS and hasattr(server_session, "ensure_healthy"):
                                server_session.ensure_healthy()
                            out_dir = (
                                Path(tempfile.mkdtemp(prefix=f"a4b-loop-curate-{pmcid}-")) / "papers" / shard / pmcid
                                if dry_run
                                else (repo / "papers" / shard / pmcid)
                            )
                            cur_timeout = (
                                900.0 if c_backend in local_llm.LOCAL_BACKENDS
                                else (600.0 if c_backend == "gemini_handoff" else 360.0)
                            )
                            res = run_a4b.run_curate_one(
                                pmcid,
                                out_dir=out_dir,
                                backend=c_backend,
                                model=c_model,
                                effort=c_effort,
                                timeout_s=cur_timeout,
                                min_words=min_words,
                                offline_text=dry_run,
                                cfg=cfg,
                                resolver=resolver,
                            )
                            cost = float((res.get("metrics") or {}).get("est_api_usd") or 0.0)
                            status_doc["session_cost_usd"] = round(status_doc["session_cost_usd"] + cost, 4)
                            word_count = int((res.get("completeness") or {}).get("word_count") or 0)
                            if res.get("status") == "skipped_abstract_only" or (
                                min_words > 0 and word_count > 0 and word_count < min_words and res.get("status") == "passed"
                            ):
                                log(f"[loop] Skipping abstract-only {pmcid} ({word_count} < {min_words} words, ${cost:.4f})")
                                status_doc["skipped"] += 1
                                status_doc["last_event"] = {"kind": "curate", "pmcid": pmcid, "status": "skipped_abstract_only", "words": word_count}
                                if not dry_run:
                                    cleanup_branch(repo, branch)
                                    release_lease(lease_id, "declined", repo, cfg)
                                active_lease_id = ""
                                active_branch = ""
                                write_status(status_doc, status_file)
                                continue
                            if res.get("status") != "passed" or res.get("check_rc") != 0:
                                raise RuntimeError(f"curate failed: status={res.get('status')} feedback={res.get('last_feedback', '')[:160]}")

                            pr_url = "(dry-run)"
                            if not dry_run:
                                ok, pr_url, pr_err, last_pr_ts = _commit_push_open_pr(
                                    repo=repo,
                                    branch=branch,
                                    mode="curate",
                                    pmcid=pmcid,
                                    login=login,
                                    title=task.get("title") or pmcid,
                                    body_path=Path(res["pr_body_path"]),
                                    add_path=f"papers/{shard}/{pmcid}/",
                                    last_pr_ts=last_pr_ts,
                                    pr_spacing_s=pr_space,
                                    stop_file=stop_file,
                                    log=log,
                                )
                                if not ok:
                                    raise RuntimeError(pr_err)
                                beat_and_release_lease(lease_id, pr_url.rsplit("/", 1)[-1], repo, cfg)
                                active_lease_id = ""
                                _run(["git", "checkout", "main"], cwd=repo)
                                active_branch = ""

                            status_doc["curates"] += 1
                            curates_since_review += 1
                            units_done += 1
                            status_doc["completed"] = units_done
                            status_doc["consecutive_failures"] = 0
                            status_doc["prs"].append({"kind": "curate", "pmcid": pmcid, "url": pr_url, "claims": res.get("claims_count"), "cost_usd": cost})
                            status_doc["last_event"] = {"kind": "curate", "pmcid": pmcid, "status": "submitted", "url": pr_url, "cost_usd": cost}
                            log(f"[loop] OK curate {pmcid}: {res.get('claims_count')} claims, ${cost:.4f} -> {pr_url}")

                        elif kind == "review":
                            if r_backend in local_llm.LOCAL_BACKENDS and hasattr(server_session, "ensure_healthy"):
                                server_session.ensure_healthy()
                            pdir = repo / "papers" / shard / pmcid
                            out_file = (
                                Path(tempfile.mkdtemp(prefix=f"a4b-loop-rev-{pmcid}-")) / f"{login.lower()}.yaml"
                                if dry_run
                                else (pdir / "reviews" / f"{login.lower()}.yaml")
                            )
                            rev_timeout = (
                                1500.0 if r_backend in local_llm.LOCAL_BACKENDS
                                else (600.0 if r_backend == "gemini_handoff" else 240.0)
                            )
                            res = run_a4b.run_review_one(
                                pmcid,
                                paper_dir=pdir,
                                out_file=out_file,
                                reviewer=login,
                                reviewer_id=uid,
                                require_real_reviewer_id=not dry_run,
                                backend=r_backend,
                                model=r_model,
                                effort=r_effort,
                                timeout_s=rev_timeout,
                                cfg=cfg,
                            )
                            cost = float((res.get("metrics") or {}).get("est_api_usd") or 0.0)
                            status_doc["session_cost_usd"] = round(status_doc["session_cost_usd"] + cost, 4)
                            if res.get("status") != "passed":
                                raise RuntimeError(f"review failed: status={res.get('status')} problems={res.get('problems', [])[:3]}")

                            pr_url = "(dry-run)"
                            if not dry_run:
                                body_path = a4b_env.resolve_external_cache_dir(cfg) / pmcid / "review_pr_body.md"
                                body_path.parent.mkdir(parents=True, exist_ok=True)
                                body_path.write_text(_build_review_pr_body(pmcid, res, playbook_line), encoding="utf-8")
                                ok, pr_url, pr_err, last_pr_ts = _commit_push_open_pr(
                                    repo=repo,
                                    branch=branch,
                                    mode="review",
                                    pmcid=pmcid,
                                    login=login,
                                    title="claim review",
                                    body_path=body_path,
                                    add_path=f"papers/{shard}/{pmcid}/reviews/{login.lower()}.yaml",
                                    last_pr_ts=last_pr_ts,
                                    pr_spacing_s=pr_space,
                                    stop_file=stop_file,
                                    log=log,
                                )
                                if not ok:
                                    raise RuntimeError(pr_err)
                                beat_and_release_lease(lease_id, pr_url.rsplit("/", 1)[-1], repo, cfg)
                                active_lease_id = ""
                                _run(["git", "checkout", "main"], cwd=repo)
                                active_branch = ""

                            status_doc["reviews"] += 1
                            curates_since_review = 0
                            try_rerun_next = inc_reruns
                            units_done += 1
                            status_doc["completed"] = units_done
                            status_doc["consecutive_failures"] = 0
                            status_doc["prs"].append({"kind": "review", "pmcid": pmcid, "url": pr_url, "tally": res.get("verdict_tally"), "cost_usd": cost})
                            status_doc["last_event"] = {"kind": "review", "pmcid": pmcid, "status": "submitted", "url": pr_url, "cost_usd": cost}
                            log(f"[loop] OK review {pmcid}: {res.get('verdict_tally')}, ${cost:.4f} -> {pr_url}")

                        elif kind == "rerun":
                            pdir = repo / "papers" / shard / pmcid
                            res = a4b_builder.run_deterministic_rerun(
                                pdir,
                                contributor=login,
                                contributor_id=uid,
                                agent_name="agents4bio-agent",
                                model_name="deterministic-python",
                                dry_run=dry_run,
                                cfg=cfg,
                            )
                            try_rerun_next = False
                            if not res.get("ok"):
                                raise RuntimeError(f"rerun failed: {res.get('stderr', '')[:160]}")

                            pr_url = "(dry-run)"
                            if not dry_run:
                                body_path = a4b_env.resolve_external_cache_dir(cfg) / pmcid / "rerun_pr_body.md"
                                body_path.parent.mkdir(parents=True, exist_ok=True)
                                body_path.write_text(_build_rerun_pr_body(pmcid, playbook_line), encoding="utf-8")
                                ok, pr_url, pr_err, last_pr_ts = _commit_push_open_pr(
                                    repo=repo,
                                    branch=branch,
                                    mode="rerun",
                                    pmcid=pmcid,
                                    login=login,
                                    title="data rerun",
                                    body_path=body_path,
                                    add_path=f"papers/{shard}/{pmcid}/reproductions/{login.lower()}.yaml",
                                    last_pr_ts=last_pr_ts,
                                    pr_spacing_s=pr_space,
                                    stop_file=stop_file,
                                    log=log,
                                )
                                if not ok:
                                    raise RuntimeError(pr_err)
                                beat_and_release_lease(lease_id, pr_url.rsplit("/", 1)[-1], repo, cfg)
                                active_lease_id = ""
                                _run(["git", "checkout", "main"], cwd=repo)
                                active_branch = ""

                            status_doc["reruns"] += 1
                            rerun_timestamps.append(time.time())
                            units_done += 1
                            status_doc["completed"] = units_done
                            status_doc["consecutive_failures"] = 0
                            status_doc["prs"].append({"kind": "rerun", "pmcid": pmcid, "url": pr_url, "cost_usd": 0.0})
                            status_doc["last_event"] = {"kind": "rerun", "pmcid": pmcid, "status": "submitted", "url": pr_url, "cost_usd": 0.0}
                            log(f"[loop] OK rerun {pmcid}: 0 tokens ($0.00) -> {pr_url}")

                except Exception as exc:
                    err_s = str(exc)
                    log(f"[loop] ERROR on {kind} {pmcid}: {err_s[:240]}")
                    status_doc["failed"] += 1
                    status_doc["consecutive_failures"] += 1
                    status_doc["last_event"] = {"kind": kind, "pmcid": pmcid, "status": "error", "error": err_s[:240]}
                    if not dry_run:
                        cleanup_branch(repo, branch)
                        release_lease(lease_id, "blocked", repo, cfg)
                    active_lease_id = ""
                    active_branch = ""
                    if "stop_requested" in err_s:
                        status_doc["stop_reason"] = "stop_requested"
                        break
                    if "status=reader_human_gate" in err_s:
                        status_doc["stop_reason"] = "gemini_handoff_human_gate"
                        break
                    if "status=reader_quota_limit" in err_s:
                        status_doc["stop_reason"] = "gemini_handoff_quota_limit"
                        break

                write_status(status_doc, status_file)
    except _LoopTerminated as exc:
        status_doc["stop_reason"] = exc.sig_name
        log(f"[loop] Received {exc.sig_name.upper()}; cleaning up active lease/branch/server...")
    except KeyboardInterrupt:
        status_doc["stop_reason"] = "sigint"
        log("[loop] Interrupted by SIGINT; cleaning up active lease/branch/server...")
    finally:
        for signum, prev in prev_handlers.items():
            try:
                signal.signal(signum, prev)
            except (OSError, ValueError):
                pass
        if not dry_run:
            if active_branch:
                cleanup_branch(repo, active_branch)
            if active_lease_id:
                release_lease(active_lease_id, "blocked", repo, cfg)
        if status_doc.get("stop_reason") == "stop_requested":
            try:
                stop_file.unlink(missing_ok=True)
                log(f"[loop] Cleared stop file {stop_file} after graceful stop.")
            except OSError:
                pass
        status_doc["state"] = "stopped"
        write_status(status_doc, status_file)

    log(
        f"[loop] Stopped ({status_doc['stop_reason']}): completed={status_doc['completed']} "
        f"(curate={status_doc['curates']}, review={status_doc['reviews']}, rerun={status_doc['reruns']}), "
        f"cost=${status_doc['session_cost_usd']:.4f}"
    )
    return status_doc
