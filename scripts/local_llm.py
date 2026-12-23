#!/usr/bin/env python3
"""Local OpenAI-compatible model servers (LM Studio direct llama-server & MTPLX) for agents4bio-agent.

Supports unattended headless server launch WITHOUT opening the LM Studio GUI app:
  - `{lmstudio_llama_server}` expands to the newest `llama-server` bundled under
    `~/.lmstudio/extensions/backends/` (macOS/Linux/WSL2).
  - When nothing answers at `local_servers.<backend>.base_url`, `ensure_server()` launches
    the configured command in its own process group (`state/<backend>-server.log`), polls
    `/v1/models` until ready (`launch_wait_s`, default 900s for slow external drives), and
    returns a `ManagedServer` handle that tears down cleanly when the run ends (unless
    `--keep-server` is passed).
  - Bypasses HTTP(S)_PROXY on loopback addresses and maps `prompt_tokens_details.cached_tokens`
    onto `cache_read_tokens` with `cost_usd: 0.0`.
"""

from __future__ import annotations

import glob
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

PRESETS: dict[str, dict[str, str]] = {
    "lmstudio": {
        "label": "LM Studio (llama-server)",
        "base_url": "http://127.0.0.1:1235/v1",
        "model": "",
        "start_hint": (
            "Configure `local_servers.lmstudio.launch` with `{lmstudio_llama_server}` in state/config.json "
            "for automatic headless launch without the LM Studio app, or run `llama-server` directly."
        ),
    },
    "mtplx": {
        "label": "MTPLX",
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "mtplx",
        "start_hint": "Configure `local_servers.mtplx.launch` or run `mtplx serve --port 8000`.",
    },
}

LOCAL_BACKENDS = tuple(PRESETS)
DEFAULT_URLS = {k: v["base_url"] for k, v in PRESETS.items()}
DEFAULT_MAX_TOKENS = 32768
DEFAULT_LAUNCH_WAIT_S = 1500
DEFAULT_SERVER_UP_TIMEOUT_S = 10.0
REQUEST_TIMEOUT_CAP_S = 3600
LMSTUDIO_LLAMA_SERVER = "{lmstudio_llama_server}"

_THINK_CLOSED_RE = re.compile(r"<(think|thought)>.*?</\1>", re.DOTALL | re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</(?:think|thought)>", re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<(?:think|thought)>.*$", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_CTX_LIMIT_RE = re.compile(r"(?:exceeds?|maximum|max|limit|context)[^0-9]{0,25}(\d{3,7})", re.IGNORECASE)


class LocalServerError(Exception):
    def __init__(self, message: str, status: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class AmbiguousModel(LocalServerError):
    """Raised when multiple LLM models are loaded and no explicit model name is configured."""

    def __init__(self, candidates: list[str]) -> None:
        super().__init__("multiple chat models are loaded: " + ", ".join(candidates))
        self.candidates = list(candidates)


# ---- Config helpers --------------------------------------------------------------------------------------------------

def server_settings(cfg: dict[str, Any] | None, backend: str) -> dict[str, Any]:
    """Overlay `state/config.json` `local_servers.<backend>` onto backend preset defaults."""
    preset = PRESETS[backend]
    over = ((cfg or {}).get("local_servers") or {}).get(backend) or {}
    launch = [str(a) for a in (over.get("launch") or []) if str(a)]
    raw_ctx = over.get("n_ctx")
    n_ctx: int | None = None
    if isinstance(raw_ctx, int) and not isinstance(raw_ctx, bool) and raw_ctx > 0:
        n_ctx = raw_ctx
    else:
        ctx_tok = _flag_value(launch, ("-c", "--ctx-size"))
        if ctx_tok.isdigit() and int(ctx_tok) > 0:
            n_ctx = int(ctx_tok)
    raw_to = over.get("timeout_s")
    timeout_s: float | None = (
        float(raw_to)
        if isinstance(raw_to, (int, float)) and not isinstance(raw_to, bool) and raw_to > 0
        else None
    )
    return {
        "base_url": str(over.get("base_url") or preset["base_url"]).rstrip("/"),
        "model": str(over.get("model") if over.get("model") is not None else preset["model"]).strip(),
        "reported_model": str(over.get("reported_model") or over.get("pnp_model") or "").strip(),
        "effort": str(over.get("effort") or "").strip(),
        "max_tokens": int(over.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "temperature": over.get("temperature"),
        "api_key_env": str(over.get("api_key_env") or "").strip(),
        "launch": launch,
        "launch_wait_s": int(over.get("launch_wait_s") or DEFAULT_LAUNCH_WAIT_S),
        "n_ctx": n_ctx,
        "timeout_s": timeout_s,
    }


def api_key_for(settings: dict[str, Any]) -> str:
    env = settings.get("api_key_env") or "A4B_LOCAL_API_KEY"
    return os.environ.get(env, "")


# ---- Loopback-safe HTTP ----------------------------------------------------------------------------------------------

def _is_loopback(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _opener(url: str) -> urllib.request.OpenerDirector:
    if _is_loopback(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def http_json(url: str, payload: Any = None, api_key: str = "", timeout: float = 30.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key or 'local'}")
    try:
        with _opener(url).open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        raise LocalServerError(f"HTTP {exc.code} from {url}: {body[:300]}", exc.code, body) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            raise LocalServerError(f"timeout after {int(timeout)}s waiting for {url}", 0, "timeout") from None
        raise LocalServerError(f"cannot reach {url}: {reason}") from None
    try:
        parsed = json.loads(body)
        if not isinstance(parsed, dict):
            raise LocalServerError(f"non-object JSON from {url}: {body[:200]}")
        return parsed
    except ValueError:
        raise LocalServerError(f"not JSON from {url}: {body[:200]}") from None


def list_models(base_url: str, api_key: str = "", timeout: float = 5.0) -> list[str]:
    out = http_json(f"{base_url}/models", api_key=api_key, timeout=timeout)
    return [str(m.get("id")) for m in (out.get("data") or []) if isinstance(m, dict) and m.get("id")]


def detect_served_model(backend: str, base_url: str, api_key: str = "", timeout: float = 5.0) -> str:
    """Detect the single active LLM model on the local server; raises AmbiguousModel if >1 loaded."""
    if backend == "lmstudio":
        root = base_url[:-3] if base_url.endswith("/v1") else base_url
        try:
            out = http_json(f"{root}/api/v0/models", api_key=api_key, timeout=timeout)
            loaded = [
                str(m.get("id"))
                for m in (out.get("data") or [])
                if isinstance(m, dict)
                and m.get("id")
                and m.get("state") == "loaded"
                and m.get("type") in ("llm", "vlm")
            ]
            if len(loaded) > 1:
                raise AmbiguousModel(loaded)
            if loaded:
                return loaded[0]
        except AmbiguousModel:
            raise
        except LocalServerError as exc:
            # Direct llama-server has no /api/v0/models (404); fall through to /v1/models
            if not exc.status:
                raise
    ids = list_models(base_url, api_key, timeout)
    if len(ids) > 1:
        raise AmbiguousModel(ids)
    return ids[0] if ids else ""


# ---- Text/JSON extraction & usage accounting -------------------------------------------------------------------------

def strip_thinking(text: str) -> str:
    cleaned = _THINK_CLOSED_RE.sub("", text or "")
    last_close = None
    for m in _THINK_CLOSE_RE.finditer(cleaned):
        last_close = m
    if last_close is not None:
        cleaned = cleaned[last_close.end():]
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned)
    return cleaned.strip()


def _last_json_dict(s: str) -> dict[str, Any] | None:
    dec = json.JSONDecoder()
    last_obj: dict[str, Any] | None = None
    idx = 0
    while True:
        pos = s.find("{", idx)
        if pos == -1:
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


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the last valid top-level JSON object from a reply, stripping `<think>`/`<thought>` blocks."""
    if not text:
        return None
    cleaned = strip_thinking(text)
    if not cleaned:
        return None
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    last_fenced: dict[str, Any] | None = None
    for m in _FENCE_RE.finditer(cleaned):
        candidate = _last_json_dict(m.group(1))
        if candidate is not None:
            last_fenced = candidate
    if last_fenced is not None:
        return last_fenced
    return _last_json_dict(cleaned)


def _safe_int(val: Any) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val)
    return 0


def add_usage(acc: dict[str, Any] | None, usage: dict[str, Any] | None, served: str = "") -> dict[str, Any]:
    """Normalize OpenAI-style local server usage onto agents4bio-agent's run_log keys ($0 cost)."""
    out = dict(acc or {})
    u = usage or {}
    prompt = _safe_int(u.get("prompt_tokens") or u.get("input_tokens"))
    details = u.get("prompt_tokens_details") or {}
    cached = _safe_int((details.get("cached_tokens") if isinstance(details, dict) else 0) or u.get("cached_tokens"))
    cached = min(cached, prompt)
    comp = _safe_int(u.get("completion_tokens") or u.get("output_tokens"))
    comp_details = u.get("completion_tokens_details") or {}
    reasoning = _safe_int((comp_details.get("reasoning_tokens") if isinstance(comp_details, dict) else 0) or u.get("reasoning_tokens"))
    out["input_tokens"] = out.get("input_tokens", 0) + (prompt - cached)
    out["cache_read_tokens"] = out.get("cache_read_tokens", 0) + cached
    out["output_tokens"] = out.get("output_tokens", 0) + comp
    if reasoning > 0:
        out["thinking_tokens"] = out.get("thinking_tokens", 0) + reasoning
    out["total_tokens"] = out.get("total_tokens", 0) + prompt + comp
    out["cost_usd"] = 0.0
    out["num_turns"] = out.get("num_turns", 0) + 1
    if served:
        out["models"] = sorted(set(out.get("models") or []) | {served})
    return out


def _cap_max_tokens(requested: int, messages: list[dict[str, str]], n_ctx: int | None) -> tuple[int, str]:
    eff = max(1, int(requested or DEFAULT_MAX_TOKENS))
    if not n_ctx or n_ctx <= 0:
        return eff, ""
    est_prompt = len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) // 3 + 256
    available = n_ctx - est_prompt
    if available <= 64:
        return 0, f"prompt (~{est_prompt} tok) leaves too little room in n_ctx={n_ctx}"
    return min(eff, available), ""


def chat(
    *,
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    effort: str = "",
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float | None = None,
    api_key: str = "",
    timeout_s: float = 900.0,
    n_ctx: int | None = None,
) -> tuple[str, str, dict[str, Any], list[dict[str, str]]]:
    """Run one tool-free chat turn against a local OpenAI-compatible server."""
    msgs = list(messages)
    send_effort = effort not in ("", "default")
    eff_max_tokens, cap_err = _cap_max_tokens(max_tokens, msgs, n_ctx)
    if cap_err:
        return "ERROR", cap_err, {}, msgs
    deadline = time.monotonic() + float(timeout_s)
    usage: dict[str, Any] = {}
    shrunk_once = False

    for _ in range(3):
        left = deadline - time.monotonic()
        if left <= 1.0:
            return "TIMEOUT", "timeout", usage, msgs
        payload: dict[str, Any] = {
            "model": model or "local",
            "messages": msgs,
            "max_tokens": int(eff_max_tokens),
            "stream": False,
        }
        if send_effort:
            payload["reasoning_effort"] = effort
        if temperature is not None:
            payload["temperature"] = temperature
        try:
            resp = http_json(
                f"{base_url.rstrip('/')}/chat/completions",
                payload,
                api_key=api_key,
                timeout=min(left, REQUEST_TIMEOUT_CAP_S),
            )
        except LocalServerError as exc:
            body_low = (exc.body or "").lower()
            if exc.status == 400 and send_effort and ("reasoning" in body_low or "effort" in body_low):
                send_effort = False
                continue
            if (
                exc.status == 400
                and not shrunk_once
                and eff_max_tokens > 256
                and any(k in body_low for k in ("max_tokens", "context", "n_ctx", "exceeds"))
            ):
                m_lim = _CTX_LIMIT_RE.search(body_low)
                if m_lim:
                    parsed_lim = int(m_lim.group(1))
                    if 256 <= parsed_lim < eff_max_tokens:
                        eff_max_tokens = parsed_lim
                    else:
                        eff_max_tokens = max(256, eff_max_tokens // 2)
                else:
                    eff_max_tokens = max(256, eff_max_tokens // 2)
                shrunk_once = True
                continue
            return ("TIMEOUT" if exc.body == "timeout" else "ERROR"), str(exc)[:300], usage, msgs

        choices = resp.get("choices") or []
        if resp.get("error") and not choices:
            return "ERROR", str(resp["error"])[:300], usage, msgs
        usage = add_usage(usage, resp.get("usage") or {}, str(resp.get("model") or ""))
        choice0 = choices[0] if choices and isinstance(choices[0], dict) else {}
        msg = (choice0.get("message") if isinstance(choice0, dict) else None) or {}
        finish_reason = str(choice0.get("finish_reason") or "").lower()
        content = strip_thinking(str(msg.get("content") or ""))
        msgs.append({"role": "assistant", "content": content})
        if finish_reason == "length":
            return "TRUNCATED", content, usage, msgs
        return "SUCCESS", content, usage, msgs

    return "ERROR", "local server refused the request", usage, msgs


# ---- Headless LM Studio llama-server / MTPLX launcher (no GUI app) ---------------------------------------------------

_VER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_SPLIT_GGUF_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


def _flag_value(argv: list[str], flags: tuple[str, ...]) -> str:
    for i, tok in enumerate(argv):
        if tok in flags and i + 1 < len(argv):
            return argv[i + 1]
        for f in flags:
            if tok.startswith(f + "="):
                return tok.split("=", 1)[1]
    return ""


def inspect_gguf_args(argv: list[str]) -> dict[str, Any]:
    """Check `-m/--model` (including all split GGUF shards) and `-md/--spec-draft-model` paths."""
    model_path = _flag_value(argv, ("-m", "--model"))
    model_exists: bool | None = None
    missing_shards: list[str] = []
    if model_path:
        m = _SPLIT_GGUF_RE.match(model_path)
        if m:
            prefix, _idx_s, total_s = m.group(1), m.group(2), m.group(3)
            total = int(total_s)
            for k in range(1, total + 1):
                shard = f"{prefix}-{k:05d}-of-{total:05d}.gguf"
                if not os.path.isfile(shard):
                    missing_shards.append(shard)
            model_exists = os.path.isfile(model_path) and not missing_shards
        else:
            model_exists = os.path.isfile(model_path)

    draft_path = _flag_value(argv, ("-md", "--spec-draft-model", "--model-draft"))
    draft_exists: bool | None = os.path.isfile(draft_path) if draft_path else None
    return {
        "gguf_path": model_path,
        "gguf_exists": model_exists,
        "missing_shards": missing_shards,
        "draft_gguf_path": draft_path,
        "draft_gguf_exists": draft_exists,
    }


def find_lmstudio_llama_server(home: str = "") -> str:
    """Locate the highest-version `llama-server` bundled inside LM Studio's extensions/backends directory."""
    base_home = home or os.path.expanduser("~")
    root = os.path.join(base_home, ".lmstudio", "extensions", "backends")
    patterns = [
        os.path.join(root, "*", "llama-server"),
        os.path.join(root, "*", "*", "llama-server"),
    ]
    found: list[str] = []
    for pat in patterns:
        for p in glob.glob(pat):
            if os.path.isfile(p) and os.access(p, os.X_OK):
                found.append(p)
    if not found:
        return ""

    def _sort_key(path: str) -> tuple[tuple[int, int, int], float]:
        # Match semantic version on the immediate backend folder name only (ignore ancestor dirs like /macos-15.2.0/).
        m = _VER_RE.search(os.path.basename(os.path.dirname(path)))
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)
        return (ver, os.path.getmtime(path))

    return max(found, key=_sort_key)


def _expand_arg_tilde(arg: str) -> str:
    if arg.startswith("~"):
        return os.path.expanduser(arg)
    if "=" in arg:
        k, v = arg.split("=", 1)
        if v.startswith("~"):
            return f"{k}={os.path.expanduser(v)}"
    return arg


def launch_argv(settings: dict[str, Any], home: str = "") -> list[str]:
    """Expand `{lmstudio_llama_server}` and `~` (including `--flag=~/path`) in `settings['launch']`."""
    out: list[str] = []
    for a in settings.get("launch") or []:
        if a == LMSTUDIO_LLAMA_SERVER:
            resolved = find_lmstudio_llama_server(home)
            if not resolved:
                raise LocalServerError(
                    "launch references {lmstudio_llama_server}, but no executable llama-server was found under "
                    "~/.lmstudio/extensions/backends (install LM Studio's llama.cpp runtime first)"
                )
            out.append(resolved)
        else:
            out.append(_expand_arg_tilde(a))
    return out


def server_up(base_url: str, api_key: str = "", timeout: float = DEFAULT_SERVER_UP_TIMEOUT_S) -> bool:
    try:
        list_models(base_url, api_key, timeout)
        return True
    except LocalServerError:
        return False


class ManagedServer:
    """A headless local model server started by this run in its own process group.

    Direct `subprocess.Popen` inherits standard user scheduling (unlike a launchd `Background` job,
    which gets `PRIO_DARWIN_BG` throttling on macOS). If wrapping a runner in launchd, set
    `ProcessType` to `Standard`.
    """

    def __init__(self, argv: list[str], log_path: str) -> None:
        self.argv = list(argv)
        self.log_path = log_path
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
        log_fh = open(self.log_path, "ab")
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log_fh.close()

    def wait_ready(
        self,
        base_url: str,
        api_key: str = "",
        wait_s: float = DEFAULT_LAUNCH_WAIT_S,
        poll_s: float = 5.0,
    ) -> None:
        deadline = time.monotonic() + float(wait_s)
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise LocalServerError(
                    f"server exited with code {self.proc.returncode} while loading (see {self.log_path})"
                )
            if server_up(base_url, api_key):
                return
            time.sleep(poll_s)
        raise LocalServerError(f"server did not become ready within {int(wait_s)}s (see {self.log_path})")

    def stop(self, grace_s: float = 30.0) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=10)
            except ProcessLookupError:
                pass
        except ProcessLookupError:
            pass


def ensure_server(
    settings: dict[str, Any],
    log_path: str,
    *,
    allow_launch: bool = True,
    log: Callable[[str], Any] = print,
    home: str = "",
) -> ManagedServer | None:
    """Ensure the local server responds at `base_url`; launch headlessly (no GUI app) if down.

    Returns a `ManagedServer` if this call launched it (so the caller can stop it on exit),
    or `None` when a server was already answering or `allow_launch` is False / no `launch` command set.
    """
    key = api_key_for(settings)
    if server_up(settings["base_url"], key):
        return None
    if not allow_launch:
        raise LocalServerError(
            f"No server answering at {settings['base_url']} and --no-launch was set."
        )
    argv = launch_argv(settings, home)
    if not argv:
        raise LocalServerError(
            f"No server answering at {settings['base_url']} and no `launch` command configured in state/config.json."
        )
    gguf_info = inspect_gguf_args(argv)
    if gguf_info["gguf_exists"] is False:
        missing = gguf_info["missing_shards"] or [gguf_info["gguf_path"]]
        raise LocalServerError(f"Configured GGUF file(s) not found on disk: {', '.join(missing)}")
    if gguf_info["draft_gguf_exists"] is False:
        raise LocalServerError(f"Configured draft GGUF file not found on disk: {gguf_info['draft_gguf_path']}")
    log(f"No server at {settings['base_url']}: launching headless {os.path.basename(argv[0])} (log: {log_path})")
    srv = ManagedServer(argv, log_path)
    srv.start()
    try:
        srv.wait_ready(
            settings["base_url"],
            key,
            wait_s=settings.get("launch_wait_s") or DEFAULT_LAUNCH_WAIT_S,
        )
    except BaseException:
        srv.stop()
        raise
    log(f"Headless server ready at {settings['base_url']}")
    return srv


class CaffeinateGuard:
    """Keep macOS awake during unattended local-model runs (`caffeinate -i -s -w <pid>`)."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and sys.platform == "darwin" and bool(shutil.which("caffeinate"))
        self.proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> "CaffeinateGuard":
        if self.enabled:
            self.proc = subprocess.Popen(
                ["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
