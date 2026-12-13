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
from typing import Any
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
REQUEST_TIMEOUT_CAP_S = 1500
LMSTUDIO_LLAMA_SERVER = "{lmstudio_llama_server}"

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


class LocalServerError(Exception):
    def __init__(self, message: str, status: int = 0, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class AmbiguousModel(LocalServerError):
    """Raised when multiple LLM models are loaded and no explicit model name is configured."""

    def __init__(self, candidates: list[str]):
        super().__init__("multiple chat models are loaded: " + ", ".join(candidates))
        self.candidates = list(candidates)


# ---- Config helpers --------------------------------------------------------------------------------------------------

def server_settings(cfg: dict[str, Any] | None, backend: str) -> dict[str, Any]:
    """Overlay `state/config.json` `local_servers.<backend>` onto backend preset defaults."""
    preset = PRESETS[backend]
    over = ((cfg or {}).get("local_servers") or {}).get(backend) or {}
    return {
        "base_url": str(over.get("base_url") or preset["base_url"]).rstrip("/"),
        "model": str(over.get("model") if over.get("model") is not None else preset["model"]).strip(),
        "reported_model": str(over.get("reported_model") or over.get("pnp_model") or "").strip(),
        "effort": str(over.get("effort") or "").strip(),
        "max_tokens": int(over.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "temperature": over.get("temperature"),
        "api_key_env": str(over.get("api_key_env") or "").strip(),
        "launch": [str(a) for a in (over.get("launch") or []) if str(a)],
        "launch_wait_s": int(over.get("launch_wait_s") or DEFAULT_LAUNCH_WAIT_S),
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
    cleaned = _THINK_TAG_RE.sub("", text or "")
    if "</think>" in cleaned:
        cleaned = cleaned.split("</think>", 1)[1]
    return cleaned.strip()


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first valid JSON object from a model reply, stripping `<think>` blocks and code fences."""
    if not text:
        return None
    cleaned = strip_thinking(text)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    for m in _FENCE_RE.finditer(cleaned):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    dec = json.JSONDecoder()
    idx = 0
    while True:
        pos = cleaned.find("{", idx)
        if pos == -1:
            return None
        try:
            obj, _ = dec.raw_decode(cleaned[pos:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = pos + 1


def add_usage(acc: dict[str, Any] | None, usage: dict[str, Any] | None, served: str = "") -> dict[str, Any]:
    """Normalize OpenAI-style local server usage onto agents4bio-agent's run_log keys ($0 cost)."""
    out = dict(acc or {})
    u = usage or {}
    prompt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    details = u.get("prompt_tokens_details") or {}
    cached = int((details.get("cached_tokens") if isinstance(details, dict) else 0) or u.get("cached_tokens") or 0)
    cached = min(cached, prompt)
    comp = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    out["input_tokens"] = out.get("input_tokens", 0) + (prompt - cached)
    out["cache_read_tokens"] = out.get("cache_read_tokens", 0) + cached
    out["output_tokens"] = out.get("output_tokens", 0) + comp
    out["total_tokens"] = out.get("total_tokens", 0) + prompt + comp
    out["cost_usd"] = 0.0
    out["num_turns"] = out.get("num_turns", 0) + 1
    if served:
        out["models"] = sorted(set(out.get("models") or []) | {served})
    return out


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
) -> tuple[str, str, dict[str, Any], list[dict[str, str]]]:
    """Run one tool-free chat turn against a local OpenAI-compatible server."""
    msgs = list(messages)
    send_effort = effort not in ("", "default")
    deadline = time.monotonic() + float(timeout_s)
    usage: dict[str, Any] = {}

    for _ in range(2):
        left = deadline - time.monotonic()
        if left <= 1.0:
            return "TIMEOUT", "timeout", usage, msgs
        payload: dict[str, Any] = {
            "model": model or "local",
            "messages": msgs,
            "max_tokens": int(max_tokens or DEFAULT_MAX_TOKENS),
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
            if exc.status == 400 and send_effort and "reasoning" in (exc.body or "").lower():
                send_effort = False
                continue
            return ("TIMEOUT" if exc.body == "timeout" else "ERROR"), str(exc)[:300], usage, msgs

        usage = add_usage(usage, resp.get("usage") or {}, str(resp.get("model") or ""))
        choices = resp.get("choices") or []
        msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else None) or {}
        content = strip_thinking(str(msg.get("content") or ""))
        msgs.append({"role": "assistant", "content": content})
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
        m = _VER_RE.search(os.path.dirname(path))
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)
        return (ver, os.path.getmtime(path))

    return max(found, key=_sort_key)


def launch_argv(settings: dict[str, Any], home: str = "") -> list[str]:
    """Expand `{lmstudio_llama_server}` and `~` in `settings['launch']`."""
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
            out.append(os.path.expanduser(a) if a.startswith("~") else a)
    return out


def server_up(base_url: str, api_key: str = "", timeout: float = 3.0) -> bool:
    try:
        list_models(base_url, api_key, timeout)
        return True
    except LocalServerError:
        return False


class ManagedServer:
    """A headless local model server started by this run in its own process group."""

    def __init__(self, argv: list[str], log_path: str):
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
    log=print,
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

    def __init__(self, enabled: bool = True):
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
