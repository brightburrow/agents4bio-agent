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

    def test_strip_thinking_unclosed_and_stray_close(self):
        self.assertEqual(
            local_llm.strip_thinking("<think>done</think>{\"a\": 1}<think>truncated"),
            '{"a": 1}',
        )
        self.assertEqual(
            local_llm.strip_thinking("prefix</thought><thought>inner</thought>{\"b\": 2}"),
            '{"b": 2}',
        )
        self.assertEqual(local_llm.strip_thinking("<thought>never closed"), "")

    def test_extract_json_object_prefers_last_object_and_fence(self):
        multi_fence = (
            "Example:\n```json\n{\"example\": true}\n```\n"
            "Final answer:\n```json\n{\"verdicts\": [{\"claim_id\": \"c01\"}]}\n```"
        )
        self.assertEqual(
            local_llm.extract_json_object(multi_fence),
            {"verdicts": [{"claim_id": "c01"}]},
        )
        multi_bare = 'Draft {"old": 1} then corrected {"final": 2, "nested": {"x": 3}} done.'
        self.assertEqual(
            local_llm.extract_json_object(multi_bare),
            {"final": 2, "nested": {"x": 3}},
        )

    def test_find_llama_server_ignores_ancestor_dir_version_and_expands_flag_tilde(self):
        with tempfile.TemporaryDirectory() as td:
            v_low = Path(td) / "macos-15.2.0" / ".lmstudio" / "extensions" / "backends" / "llama.cpp-2.80.0"
            v_high = Path(td) / "macos-15.2.0" / ".lmstudio" / "extensions" / "backends" / "llama.cpp-2.89.0"
            v_low.mkdir(parents=True)
            v_high.mkdir(parents=True)
            b_low, b_high = v_low / "llama-server", v_high / "llama-server"
            b_low.write_text("#!/bin/sh\nexit 0\n")
            b_high.write_text("#!/bin/sh\nexit 0\n")
            b_low.chmod(b_low.stat().st_mode | stat.S_IEXEC)
            b_high.chmod(b_high.stat().st_mode | stat.S_IEXEC)
            os.utime(b_low, (5000, 5000))
            os.utime(b_high, (1000, 1000))
            found = local_llm.find_lmstudio_llama_server(home=str(Path(td) / "macos-15.2.0"))
            self.assertEqual(found, str(b_high))

            # Also verify a folder with NO version ignores ancestor 15.2.0
            v_unver = Path(td) / "macos-15.2.0" / ".lmstudio" / "extensions" / "backends" / "llama-custom"
            v_unver.mkdir(parents=True)
            b_unver = v_unver / "llama-server"
            b_unver.write_text("#!/bin/sh\nexit 0\n")
            b_unver.chmod(b_unver.stat().st_mode | stat.S_IEXEC)
            os.utime(b_unver, (9000, 9000))
            found2 = local_llm.find_lmstudio_llama_server(home=str(Path(td) / "macos-15.2.0"))
            self.assertEqual(found2, str(b_high))

            argv = local_llm.launch_argv({"launch": ["llama-server", "--model=~/m.gguf", "-c", "32768"]})
            self.assertTrue(argv[1].startswith("--model=") and "~" not in argv[1])
            s = local_llm.server_settings({"local_servers": {"lmstudio": {"launch": argv, "timeout_s": 420}}}, "lmstudio")
            self.assertEqual(s["n_ctx"], 32768)
            self.assertEqual(s["timeout_s"], 420.0)

    def test_chat_truncated_finish_reason_effort_retry_and_ctx_cap(self):
        from unittest import mock

        # finish_reason == "length" -> TRUNCATED + reasoning_tokens captured
        trunc_resp = {
            "model": "muse-glimmer-1.5-q4-dflash2",
            "choices": [{"finish_reason": "length", "message": {"content": "<think>hi</think>{\"part\": 1"}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 64,
                "completion_tokens_details": {"reasoning_tokens": 40},
            },
        }
        with mock.patch.object(local_llm, "http_json", return_value=trunc_resp):
            st, content, usage, _ = local_llm.chat(
                base_url="http://127.0.0.1:8083/v1",
                model="muse-glimmer-1.5-q4-dflash2",
                messages=[{"role": "user", "content": "hi"}],
                effort="medium",
                max_tokens=4096,
                n_ctx=1000,
            )
        self.assertEqual(st, "TRUNCATED")
        self.assertEqual(content, '{"part": 1')
        self.assertEqual(usage["thinking_tokens"], 40)

        # HTTP 400 mentioning "effort" retries without reasoning_effort, and max_tokens is capped inside n_ctx
        seen_payloads = []

        def fake_http(_url, payload, **_kw):
            seen_payloads.append(dict(payload))
            if "reasoning_effort" in payload:
                raise local_llm.LocalServerError("HTTP 400", 400, '{"error": "unknown effort parameter"}')
            return {
                "model": "muse-glimmer-1.5-q4-dflash2",
                "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5},
            }

        with mock.patch.object(local_llm, "http_json", side_effect=fake_http):
            st, content, _usage, _ = local_llm.chat(
                base_url="http://127.0.0.1:8083/v1",
                model="muse-glimmer-1.5-q4-dflash2",
                messages=[{"role": "user", "content": "x" * 300}],
                effort="medium",
                max_tokens=4096,
                n_ctx=500,
            )
        self.assertEqual(st, "SUCCESS")
        self.assertEqual(content, '{"ok": true}')
        self.assertEqual(len(seen_payloads), 2)
        self.assertLess(seen_payloads[0]["max_tokens"], 500)
        self.assertNotIn("reasoning_effort", seen_payloads[1])

    def test_benchmark_muse_glimmer_zero_cost_bool_guard_and_cache_creation(self):
        import benchmark

        rates, known = benchmark.match_rates("muse-glimmer-1.5-q4-med")
        self.assertEqual(rates, (0.0, 0.0, 0.0))
        self.assertTrue(known)

        unk_rates, unk_known = benchmark.match_rates("mystery-cloud-9")
        self.assertFalse(unk_known)
        self.assertEqual(unk_rates, benchmark.MODEL_RATES["gemini-4-neon"])

        m_bool = benchmark.usage_metrics(
            {"input_tokens": True, "cache_read_tokens": False, "output_tokens": 100, "num_turns": True},
            "muse-glimmer-1.5-q4-med",
        )
        self.assertEqual(m_bool["uncached_input_tokens"], 0)
        self.assertEqual(m_bool["cache_read_tokens"], 0)
        self.assertEqual(m_bool["est_api_usd"], 0.0)
        self.assertTrue(m_bool["rate_known"])

        # Claude prompt-cache writes billed at 1.25x input (0.25x surcharge on cache_creation_tokens)
        m_cc = benchmark.usage_metrics(
            {"input_tokens": 1000, "cache_creation_tokens": 400, "cache_read_tokens": 0, "output_tokens": 0},
            "claude-sonnet-5-5",
        )
        # (1000 * 2.0 + 400 * 0.5) / 1e6 = 0.0022
        self.assertAlmostEqual(m_cc["est_api_usd"], 0.0022, places=6)

    def test_a4b_env_rubric_include_splicing_and_pin_fail_closed(self):
        from unittest import mock
        import a4b_env

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            (rdir / "shared-rules.md").write_text("SHARED BODY", encoding="utf-8")
            (rdir / "curate-rubric.md").write_text("HEAD\n<!-- INCLUDE:shared-rules.md -->\nTAIL", encoding="utf-8")
            self.assertEqual(a4b_env.load_rubric("curate", rubrics_dir=rdir), "HEAD\nSHARED BODY\nTAIL")

            # Path traversal must fail loudly
            (rdir / "review-rubric.md").write_text("<!-- INCLUDE:../secret.md -->", encoding="utf-8")
            with self.assertRaises(ValueError):
                a4b_env.load_rubric("review", rubrics_dir=rdir)

            # Multi-line seed_terms.yaml header
            repo = rdir / "repo"
            (repo / "registry").mkdir(parents=True)
            (repo / "registry" / "seed_terms.yaml").write_text(
                "# header comment\n\nregistry_version: '2026.12.test-v1'\n", encoding="utf-8"
            )
            self.assertEqual(a4b_env.read_registry_version(repo), "2026.12.test-v1")

            # Optional schema_sha256 + fail-closed empty playbook / missing registry_version
            schema_file = repo / "schema.json"
            schema_file.write_text('{"v": 1}', encoding="utf-8")
            bad_pin = {
                "registry_version": "2026.12.test-v1",
                "playbook_sha256": {"curate": "abc", "review": "def", "rerun": "ghi"},
                "schema_sha256": {"schema.json": "0" * 64},
            }
            with mock.patch.object(a4b_env, "resolve_repo_dir", return_value=repo), \
                 mock.patch.object(a4b_env, "resolve_registry_index_dir", return_value=rdir), \
                 mock.patch.object(a4b_env, "read_registry_version", return_value=""), \
                 mock.patch.object(a4b_env, "get_playbook_provenance", return_value={"a4b_version": "0.1.0", "content": ""}):
                rep = a4b_env.check_upstream_pin(pin_override=bad_pin)
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["status"], "UPSTREAM_CHANGED")
            self.assertTrue(any("empty or missing" in d for d in rep["diffs"]))
            self.assertTrue(any("registry_version missing" in d for d in rep["diffs"]))
            self.assertTrue(any("schema schema.json changed" in d for d in rep["diffs"]))

    def test_cli_adapters_timeout_multiline_and_handoff_fixes(self):
        from unittest import mock
        import agy_cli
        import claude_cli
        import gemini_handoff_cli

        # normalize_thinking rejects typos loudly
        with self.assertRaises(ValueError):
            gemini_handoff_cli.normalize_thinking("hihg")

        # raw_decode handles trailing non-JSON noise
        self.assertEqual(
            gemini_handoff_cli._parse_json_stdout('log\n{"ok": true, "reply": "hi"}\ntrailing'),
            {"ok": True, "reply": "hi"},
        )

        # _split_large_prompt handles actual review packet marker (<<<CONTEXTS_AND_EXPERIMENTS)
        with tempfile.TemporaryDirectory() as td:
            rev_prompt = (
                "REVIEW_TASK_PAPER: PMC1234567\n"
                "<<<CONTEXTS_AND_EXPERIMENTS\n" + ("ctx\n" * 600) + "CONTEXTS_AND_EXPERIMENTS>>>\n"
                "<<<PAPER_TEXT\n" + ("sent\n" * 600) + "PAPER_TEXT>>>\nReply with JSON."
            )
            short_p, atts = gemini_handoff_cli._split_large_prompt(rev_prompt, td, inline_max_bytes=2000)
            self.assertEqual(len(atts), 1)
            self.assertIn("paper_input.txt", short_p)
            self.assertIn("CONTEXTS_AND_EXPERIMENTS", Path(atts[0]).read_text(encoding="utf-8"))

            # Non-timeout error mentioning "--timeout" stays ERROR, not TIMEOUT
            fake_cli = Path(td) / "gemini_handoff.py"
            fake_cli.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with mock.patch("subprocess.run", return_value=mock.Mock(returncode=2, stdout='{"ok": false, "error": "invalid value for --timeout"}', stderr="")):
                st, _r, _u, _m = gemini_handoff_cli.invoke_gemini_handoff(
                    cli_path=str(fake_cli), prompt="hi", session_key="s1", cwd=td,
                )
            self.assertEqual(st, "ERROR")

        # agy_cli preserves TIMEOUT and parses multi-line JSON after notice lines
        multiline_out = 'Notice: starting\n{\n  "status": "TIMEOUT",\n  "error": "deadline",\n  "conversation_id": "c9"\n}\n'
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout=multiline_out, stderr="")):
            st, _r, _u, cid = agy_cli.invoke_agy("agy", "p", "gemini-4-hydrogen", "medium", 30, ".")
        self.assertEqual(st, "TIMEOUT")
        self.assertEqual(cid, "c9")

        # agy_cli merge_usage does not double-count when one counter dips on a cumulative turn
        m_agy = agy_cli.merge_usage(
            {"input_tokens": 10000, "cache_read_tokens": 2000, "output_tokens": 500, "total_tokens": 10500, "num_turns": 1},
            {"input_tokens": 12000, "cache_read_tokens": 1500, "output_tokens": 800, "total_tokens": 12800, "num_turns": 2},
        )
        self.assertEqual(m_agy["input_tokens"], 12000)
        self.assertEqual(m_agy["num_turns"], 2)

        # claude_cli merge_claude_usage keeps cost_usd safely when omitted on turn 2
        m_cl = claude_cli.merge_claude_usage(
            {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20, "cost_usd": 0.01, "num_turns": 1},
            {"input_tokens": 150, "cache_read_tokens": 80, "output_tokens": 40, "num_turns": 2},
        )
        self.assertEqual(m_cl["input_tokens"], 150)
        self.assertEqual(m_cl["cost_usd"], 0.01)


if __name__ == "__main__":
    unittest.main()
