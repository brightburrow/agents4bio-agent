#!/usr/bin/env python3
"""Offline unit tests for headless local model server launch & OpenAI-compatible client (scripts/local_llm.py)."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import local_llm  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


STUB_SERVER_PY = """
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

port = int(sys.argv[1])
reject_reasoning = "--reject-reasoning" in sys.argv
multi_model = "--multi-model" in sys.argv

class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        if self.path == "/v1/models":
            models = [{"id": "qwen/qwen4-35b-a3b"}]
            if multi_model:
                models.append({"id": "helper-40m"})
            body = json.dumps({"object": "list", "data": models}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(n).decode())
        if reject_reasoning and "reasoning_effort" in req:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error": "unsupported field reasoning_effort"}')
            return
        resp = {
            "model": "qwen/qwen4-35b-a3b",
            "choices": [{"message": {"role": "assistant", "content": "<think>checking</think>{\\"ok\\": true}"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 18, "prompt_tokens_details": {"cached_tokens": 40}},
        }
        body = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


class TestLocalLLM(unittest.TestCase):
    def test_find_newest_lmstudio_llama_server_and_expand_argv(self):
        with tempfile.TemporaryDirectory() as td:
            old_dir = Path(td) / ".lmstudio" / "extensions" / "backends" / "llama.cpp-2.70.0"
            new_dir = Path(td) / ".lmstudio" / "extensions" / "backends" / "llama.cpp-2.86.1"
            old_dir.mkdir(parents=True)
            new_dir.mkdir(parents=True)
            old_bin = old_dir / "llama-server"
            new_bin = new_dir / "llama-server"
            old_bin.write_text("#!/bin/sh\nexit 0\n")
            new_bin.write_text("#!/bin/sh\nexit 0\n")
            old_bin.chmod(old_bin.stat().st_mode | stat.S_IEXEC)
            new_bin.chmod(new_bin.stat().st_mode | stat.S_IEXEC)
            # Even if the older version has a newer mtime, semantic version 2.86.1 must win!
            os.utime(old_bin, (3000, 3000))
            os.utime(new_bin, (2000, 2000))

            found = local_llm.find_lmstudio_llama_server(home=td)
            self.assertEqual(found, str(new_bin))

            argv = local_llm.launch_argv(
                {"launch": ["{lmstudio_llama_server}", "-m", "~/model.gguf", "--port", "1235"]},
                home=td,
            )
            self.assertEqual(argv[0], str(new_bin))
            self.assertTrue(argv[2].endswith("/model.gguf") and not argv[2].startswith("~"))

    def test_missing_llama_server_raises_clearly(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(local_llm.LocalServerError):
                local_llm.launch_argv({"launch": ["{lmstudio_llama_server}"]}, home=td)

    def test_ensure_server_headless_launch_chat_and_teardown(self):
        port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            stub = Path(td) / "stub_server.py"
            stub.write_text(STUB_SERVER_PY, encoding="utf-8")
            log_file = Path(td) / "server.log"
            settings = {
                "base_url": f"http://127.0.0.1:{port}/v1",
                "model": "qwen/qwen4-35b-a3b",
                "effort": "xhigh",
                "max_tokens": 512,
                "launch": [sys.executable, str(stub), str(port), "--reject-reasoning"],
                "launch_wait_s": 15,
            }
            # --no-launch must refuse when server is down
            with self.assertRaises(local_llm.LocalServerError):
                local_llm.ensure_server(settings, str(log_file), allow_launch=False)

            srv = local_llm.ensure_server(settings, str(log_file), log=lambda _m: None)
            self.assertIsNotNone(srv)
            try:
                self.assertTrue(local_llm.server_up(settings["base_url"]))
                self.assertEqual(
                    local_llm.detect_served_model("lmstudio", settings["base_url"]),
                    "qwen/qwen4-35b-a3b",
                )
                # Ensure second call reuses running server (returns None)
                self.assertIsNone(local_llm.ensure_server(settings, str(log_file), log=lambda _m: None))

                # Chat falls back cleanly when server rejects reasoning_effort & accounts cached tokens at $0
                st, content, usage, msgs = local_llm.chat(
                    base_url=settings["base_url"],
                    model="qwen/qwen4-35b-a3b",
                    messages=[{"role": "user", "content": "hi"}],
                    effort="xhigh",
                    max_tokens=256,
                    timeout_s=15.0,
                )
                self.assertEqual(st, "SUCCESS")
                self.assertEqual(content, '{"ok": true}')
                self.assertEqual(usage["input_tokens"], 80)       # 120 - 40 cached
                self.assertEqual(usage["cache_read_tokens"], 40)
                self.assertEqual(usage["output_tokens"], 18)
                self.assertEqual(usage["cost_usd"], 0.0)
                self.assertEqual(len(msgs), 2)
            finally:
                srv.stop()

            # Verify server is actually stopped
            time.sleep(0.2)
            self.assertFalse(local_llm.server_up(settings["base_url"]))

    def test_ambiguous_model_refuses_to_guess(self):
        port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            stub = Path(td) / "stub_server.py"
            stub.write_text(STUB_SERVER_PY, encoding="utf-8")
            settings = {
                "base_url": f"http://127.0.0.1:{port}/v1",
                "launch": [sys.executable, str(stub), str(port), "--multi-model"],
                "launch_wait_s": 15,
            }
            srv = local_llm.ensure_server(settings, str(Path(td) / "s.log"), log=lambda _m: None)
            try:
                with self.assertRaises(local_llm.AmbiguousModel):
                    local_llm.detect_served_model("lmstudio", settings["base_url"])
            finally:
                srv.stop()

    def test_inspect_gguf_args_split_shards_and_draft_model(self):
        with tempfile.TemporaryDirectory() as td:
            s1 = Path(td) / "Qwen4-35B-A3B-UD-Q6_K_XL-00001-of-00002.gguf"
            s2 = Path(td) / "Qwen4-35B-A3B-UD-Q6_K_XL-00002-of-00002.gguf"
            draft = Path(td) / "mtp-Qwen4-35B-A3B-Q8_0.gguf"
            s1.write_bytes(b"gguf1")

            # Shard 2 missing & draft missing
            info = local_llm.inspect_gguf_args(["llama-server", "-m", str(s1), "-md", str(draft)])
            self.assertFalse(info["gguf_exists"])
            self.assertEqual(info["missing_shards"], [str(s2)])
            self.assertFalse(info["draft_gguf_exists"])

            # Both shards + draft present
            s2.write_bytes(b"gguf2")
            draft.write_bytes(b"mtp")
            info2 = local_llm.inspect_gguf_args(["llama-server", "-m", str(s1), "--spec-draft-model", str(draft)])
            self.assertTrue(info2["gguf_exists"])
            self.assertEqual(info2["missing_shards"], [])
            self.assertTrue(info2["draft_gguf_exists"])

    def test_local_server_session_auto_relaunches_after_crash(self):
        import run_a4b
        port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            stub = Path(td) / "stub_server.py"
            stub.write_text(STUB_SERVER_PY, encoding="utf-8")
            cfg = {
                "local_servers": {
                    "lmstudio": {
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "model": "qwen/qwen4-35b-a3b",
                        "effort": "xhigh",
                        "launch": [sys.executable, str(stub), str(port)],
                        "launch_wait_s": 15,
                    }
                }
            }
            with run_a4b.LocalServerSession("lmstudio", cfg, allow_sleep=True, log=lambda _m: None) as sess:
                self.assertTrue(local_llm.server_up(f"http://127.0.0.1:{port}/v1"))
                old_pid = sess.srv.proc.pid if sess.srv and sess.srv.proc else 0
                # Simulate mid-run server death
                sess.srv.stop()
                time.sleep(0.2)
                self.assertFalse(local_llm.server_up(f"http://127.0.0.1:{port}/v1"))
                # ensure_healthy() must auto-relaunch cleanly
                sess.ensure_healthy()
                self.assertTrue(local_llm.server_up(f"http://127.0.0.1:{port}/v1"))
                new_pid = sess.srv.proc.pid if sess.srv and sess.srv.proc else 0
                self.assertNotEqual(old_pid, new_pid)


if __name__ == "__main__":
    unittest.main()
