#!/usr/bin/env python3
"""Offline unit tests for backends, WTU math, JSON extraction, and safety helpers."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import a4b_env  # noqa: E402
import agy_cli  # noqa: E402
import benchmark  # noqa: E402
import claude_cli  # noqa: E402
import gemini_handoff_cli  # noqa: E402
import helper  # noqa: E402
import local_llm  # noqa: E402
import run_a4b  # noqa: E402


class TestRunnersAndBenchmark(unittest.TestCase):
    def test_wtu_and_cost_math(self):
        # WTU = uncached + 0.05 * cache_read + 5.0 * output
        self.assertAlmostEqual(benchmark.compute_wtu(10_000, 100_000, 2_000), 25_000.0)
        m = benchmark.usage_metrics(
            {"input_tokens": 10_000, "cache_read_tokens": 100_000, "output_tokens": 2_000, "num_turns": 2},
            "gemini-4-neon-medium",
        )
        self.assertEqual(m["wtu"], 25_000.0)
        # 10k * $3/1M + 100k * $0.15/1M + 2k * $15/1M = 0.03 + 0.015 + 0.03 = 0.075
        self.assertAlmostEqual(m["est_api_usd"], 0.075, places=4)

    def test_json_extractor_handles_think_and_fences(self):
        raw = "<think>let me check</think>\nHere is the result:\n```json\n{\"verdicts\": [{\"claim_id\": \"c01\"}]}\n```"
        obj = local_llm.extract_json_object(raw)
        self.assertIsInstance(obj, dict)
        self.assertEqual(obj["verdicts"][0]["claim_id"], "c01")

    def test_release_line_detection(self):
        self.assertEqual(run_a4b.release_line("RELEASE: prompt injection detected"), "prompt injection detected")
        self.assertEqual(run_a4b.release_line('{"claims": []}'), "")

    def test_agy_and_claude_cmd_safety(self):
        cmd = agy_cli.build_agy_cmd("agy", "hi", "gemini-4-neon", "medium", 120, "")
        self.assertIn("--sandbox", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)

        u = claude_cli.normalize_claude_usage({
            "usage": {"input_tokens": 500, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 200, "output_tokens": 300},
            "total_cost_usd": 0.0123,
            "num_turns": 1,
        })
        self.assertEqual(u["input_tokens"], 700)
        self.assertEqual(u["cache_read_tokens"], 10000)
        self.assertEqual(u["output_tokens"], 300)

    def test_agy_merge_usage_no_double_counting(self):
        t1 = {"input_tokens": 10000, "cache_read_tokens": 0, "output_tokens": 500, "total_tokens": 10500, "num_turns": 1}
        t2_cum = {"input_tokens": 12000, "cache_read_tokens": 8000, "output_tokens": 900, "total_tokens": 12900, "num_turns": 2}
        merged = agy_cli.merge_usage(t1, t2_cum)
        self.assertEqual(merged["input_tokens"], 12000)
        self.assertEqual(merged["output_tokens"], 900)
        self.assertEqual(merged["num_turns"], 2)

    def test_apply_curate_patch(self):
        base = {"contexts": [{"context_id": "ctx1"}], "experiments": [{"experiment_id": "e01", "assay": "old"}],
                "claims": [{"predicate": "increases"}, {"predicate": "decreases"}], "skipped_figures": []}
        patched = run_a4b.apply_curate_patch(base, {
            "add_experiments": [{"experiment_id": "e01", "assay": "updated"}, {"experiment_id": "e02", "assay": "new"}],
            "replace_claims": {"1": {"predicate": "no_effect_on"}},
            "add_claims": [{"predicate": "binds"}],
            "add_skipped_figures": [{"figure_or_table": "Figure 6", "reason": "schematic"}],
        })
        self.assertEqual(len(patched["experiments"]), 2)
        self.assertEqual(patched["experiments"][0]["assay"], "updated")
        self.assertEqual(patched["experiments"][1]["experiment_id"], "e02")
        self.assertEqual(len(patched["claims"]), 3)
        self.assertEqual(patched["claims"][1]["predicate"], "no_effect_on")
        self.assertEqual(patched["claims"][2]["predicate"], "binds")
        self.assertEqual(len(patched["skipped_figures"]), 1)

    def test_apply_curate_patch_resolves_compiled_claim_ids_after_drop(self):
        # Draft index 0 was dropped during compile, so c01 -> draft[1] and c02 -> draft[2]
        base = {
            "contexts": [{"context_id": "ctx1"}],
            "experiments": [{"experiment_id": "e01"}],
            "claims": [
                {"predicate": "dropped_claim"},
                {"predicate": "keep_or_drop_c01"},
                {"predicate": "fix_c02"},
            ],
        }
        cmap = {"PMC9999000.c01": 1, "PMC9999000.c02": 2}
        patched = run_a4b.apply_curate_patch(
            base,
            {
                "replace_claims": {"PMC9999000.c02": {"predicate": "fixed_c02"}},
                "drop_claim_indices": ["c01"],
            },
            claim_index_map=cmap,
        )
        # draft[1] dropped, draft[2] updated, draft[0] untouched
        self.assertEqual([c["predicate"] for c in patched["claims"]], ["dropped_claim", "fixed_c02"])

    def test_pre_curate_word_count_skips_before_llm(self):
        fake_staged = {
            "pmcid": "PMC9999111",
            "stage_dir": "/tmp/fake",
            "text_path": "/tmp/fake/PMC9999111.txt",
            "digest_text": "short abstract",
            "paper_text": "short abstract",
            "meta": {"title": "Short", "access_status": "open_access_reuse"},
            "paper_map": {},
            "sentences": [],
            "word_count": 180,
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(helper, "stage_paper_external", return_value=fake_staged), \
             mock.patch.object(run_a4b, "BareReader", side_effect=AssertionError("LLM should not be called")):
            res = run_a4b.run_curate_one(
                "PMC9999111",
                out_dir=Path(td) / "PMC9999111",
                min_words=500,
                cfg={"github_login": "tester"},
                run_log_path=Path(td) / "run_log.jsonl",
            )
        self.assertEqual(res["status"], "skipped_abstract_only")
        self.assertEqual(res["attempts"], 0)
        self.assertEqual(res["completeness"]["word_count"], 180)
        self.assertEqual(res["metrics"]["est_api_usd"], 0.0)

    def test_live_review_refuses_missing_reviewer_id_and_invalid_pmcid(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                run_a4b.run_review_one(
                    "PMC9999111",
                    paper_dir=Path(td),
                    out_file=Path(td) / "out.yaml",
                    reviewer="your-github-login",
                    reviewer_id=0,
                    require_real_reviewer_id=True,
                    cfg={"github_login": "your-github-login", "github_user_id": 0},
                )
            with self.assertRaises(ValueError):
                run_a4b.run_review_one(
                    "PMC9999111",
                    paper_dir=Path(td),
                    out_file=Path(td) / "out.yaml",
                    reviewer="realuser",
                    reviewer_id=0,
                    require_real_reviewer_id=True,
                    cfg={"github_login": "realuser", "github_user_id": 0},
                )
        with self.assertRaises(ValueError):
            a4b_env.validate_pmcid("../etc/passwd")
        with self.assertRaises(ValueError):
            a4b_env.validate_pmcid("PMC123/bad")
        self.assertEqual(a4b_env.validate_pmcid("PMC13858687"), "PMC13858687")
        rc = run_a4b.main(["--mode", "curate", "--pmcid", "../escape", "--dry-run"])
        self.assertEqual(rc, 2)

    def test_gemini_handoff_cmd_splitting_and_exit_codes(self):
        self.assertEqual(gemini_handoff_cli.normalize_model("gemini-4-hydrogen"), "Hydrogen")
        self.assertEqual(gemini_handoff_cli.normalize_thinking("medium"), "medium")
        self.assertEqual(
            gemini_handoff_cli.reported_model_name("Hydrogen", "medium"),
            "gemini-4-hydrogen-medium",
        )
        bm, eff, rep = run_a4b.resolve_route("gemini_handoff", "curate", "", "", {})
        self.assertEqual((bm, eff, rep), ("Hydrogen", "medium", "gemini-4-hydrogen-medium"))

        with tempfile.TemporaryDirectory() as td:
            fake_cli = Path(td) / "gemini_handoff.py"
            fake_cli.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            # Oversized paper digest moves untrusted PAPER_TEXT into an attachment inside allowed-root cwd
            big_prompt = (
                "Rubric header\n<<<PAPER_TEXT\n"
                + ("Sentence text here.\n" * 3000)
                + "PAPER_TEXT>>>\nReply with JSON."
            )
            short_p, atts = gemini_handoff_cli._split_large_prompt(big_prompt, td, inline_max_bytes=4096)
            self.assertEqual(len(atts), 1)
            self.assertTrue(Path(atts[0]).is_file())
            self.assertIn("paper_input.txt", short_p)
            self.assertLess(len(short_p), 2000)

            # Verify structured exit code handling (0=SUCCESS, 10=HUMAN_GATE, 12=QUOTA_LIMIT, 15=SECRET_BLOCKED)
            def _fake_run_rc(rc: int, payload: dict):
                return mock.Mock(returncode=rc, stdout=__import__("json").dumps(payload), stderr="")

            with mock.patch("subprocess.run", return_value=_fake_run_rc(0, {"ok": True, "reply": '{"ok": true}', "tab_id": "T1", "active_model": "Hydrogen"})):
                st, reply, u, meta = gemini_handoff_cli.invoke_gemini_handoff(
                    cli_path=str(fake_cli), prompt="hi", session_key="agents4bio:curate:PMC1234567",
                    cwd=td, model="Hydrogen", thinking="medium", first=True,
                )
            self.assertEqual(st, "SUCCESS")
            self.assertEqual(reply, '{"ok": true}')
            self.assertEqual(u["cost_usd"], 0.0)
            self.assertEqual(meta["tab_id"], "T1")

            with mock.patch("subprocess.run", return_value=_fake_run_rc(10, {"ok": False, "error": "CAPTCHA detected"})):
                st10, _, _, _ = gemini_handoff_cli.invoke_gemini_handoff(
                    cli_path=str(fake_cli), prompt="hi", session_key="s", cwd=td,
                )
            self.assertEqual(st10, "HUMAN_GATE")

            with mock.patch("subprocess.run", return_value=_fake_run_rc(12, {"ok": False, "error": "usage limit reached"})):
                st12, _, _, _ = gemini_handoff_cli.invoke_gemini_handoff(
                    cli_path=str(fake_cli), prompt="hi", session_key="s", cwd=td,
                )
            self.assertEqual(st12, "QUOTA_LIMIT")

            with mock.patch("subprocess.run", return_value=_fake_run_rc(15, {"ok": False, "error": "blocked", "findings": ["secret"]})):
                st15, msg15, _, _ = gemini_handoff_cli.invoke_gemini_handoff(
                    cli_path=str(fake_cli), prompt="hi", session_key="s", cwd=td,
                )
            self.assertEqual(st15, "SECRET_BLOCKED")
            self.assertIn("secret", msg15)

    def test_apply_curate_patch_requires_contexts_and_reports_invalid_targets(self):
        base = {
            "models": [{"model_id": "m1", "label": "old-m1"}],
            "contexts": [{"context_id": "ctx1", "taxon": "NCBITaxon:10090"}],
            "experiments": [{"experiment_id": "e01", "assay": "old"}],
            "claims": [{"predicate": "increases"}],
        }
        # Missing `contexts` must NOT wipe base draft as a full replacement
        merged = run_a4b.apply_curate_patch(base, {
            "experiments": [{"experiment_id": "e02"}],
            "claims": [{"predicate": "decreases"}],
        })
        self.assertEqual(merged["contexts"], base["contexts"])
        self.assertEqual(merged["models"], base["models"])

        invalid: list[str] = []
        patched = run_a4b.apply_curate_patch(
            base,
            {
                "replace_models": [{"model_id": "m1", "label": "new-m1"}, {"model_id": "m2", "label": "added-m2"}],
                "replace_contexts": [{"context_id": "ctx1", "taxon": "NCBITaxon:9606"}],
                "replace_claims": {"c99": {"predicate": "binds"}},
                "drop_claim_indices": [99],
                "drop_claim_ids": ["PMC0000.c88"],
            },
            claim_index_map={"PMC0000.c01": 0},
            invalid_targets=invalid,
        )
        self.assertEqual(len(patched["models"]), 2)
        self.assertEqual(patched["models"][0]["label"], "new-m1")
        self.assertEqual(patched["contexts"][0]["taxon"], "NCBITaxon:9606")
        self.assertEqual(len(invalid), 3)

    def test_curate_repair_appends_parse_error_and_blocks_unresolved_feedback(self):
        fake_staged = {
            "pmcid": "PMC9999222",
            "stage_dir": "",
            "text_path": "",
            "digest_text": "Paper digest",
            "paper_text": "Paper text",
            "meta": {"title": "Test", "access_status": "open_access_reuse"},
            "paper_map": {},
            "sentences": [],
            "word_count": 2000,
        }
        fake_compiled = {
            "claims": {"claims": []},
            "experiments": {"experiments": []},
            "resolver_stats": {},
            "claim_index_map": {},
            "blocking_issues": [],
            "semantic_warnings": [],
        }
        seen_prompts: list[str] = []

        class FakeReader:
            def __init__(self, **_kw):
                self.usage = {}
                self.messages = []
                self.backend = "agy"
            def ask(self, prompt, first):
                seen_prompts.append(prompt)
                if first:
                    return "SUCCESS", '{"contexts": [], "experiments": [], "claims": []}'
                return "SUCCESS", "not valid json at all"
            def close(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            fake_staged["stage_dir"] = td
            fake_staged["text_path"] = str(Path(td) / "PMC9999222.txt")
            with mock.patch.object(helper, "stage_paper_external", return_value=fake_staged), \
                 mock.patch.object(run_a4b, "BareReader", FakeReader), \
                 mock.patch.object(run_a4b.a4b_builder, "RegistryResolver", return_value=object()), \
                 mock.patch.object(run_a4b.a4b_builder, "compile_curate_draft", return_value=fake_compiled), \
                 mock.patch.object(run_a4b.a4b_builder, "write_curate_entry"), \
                 mock.patch.object(run_a4b.a4b_builder, "run_check_paper", return_value=(0, {"errors": [], "completeness": {}})), \
                 mock.patch.object(run_a4b.a4b_builder, "format_repair_feedback", return_value="Uncovered Figure 2"), \
                 mock.patch.object(run_a4b.a4b_builder, "build_pr_body", return_value="PR body"):
                res = run_a4b.run_curate_one(
                    "PMC9999222",
                    out_dir=Path(td) / "out",
                    max_repairs=1,
                    cfg={"github_login": "tester"},
                    run_log_path=Path(td) / "run_log.jsonl",
                )
        self.assertEqual(res["status"], "failed")
        self.assertIn("Uncovered Figure 2", res["last_feedback"])
        self.assertIn("valid JSON object", res["last_feedback"])

    def test_zero_word_paper_skipped_before_llm(self):
        fake_staged = {
            "pmcid": "PMC9999333",
            "stage_dir": "/tmp/fake",
            "text_path": "/tmp/fake/PMC9999333.txt",
            "digest_text": "",
            "paper_text": "",
            "meta": {"title": "Empty", "access_status": "open_access_reuse"},
            "paper_map": {},
            "sentences": [],
            "word_count": 0,
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(helper, "stage_paper_external", return_value=fake_staged), \
             mock.patch.object(run_a4b, "BareReader", side_effect=AssertionError("LLM should not be called")):
            res = run_a4b.run_curate_one(
                "PMC9999333",
                out_dir=Path(td) / "PMC9999333",
                min_words=500,
                cfg={"github_login": "tester"},
                run_log_path=Path(td) / "run_log.jsonl",
            )
        self.assertEqual(res["status"], "skipped_abstract_only")
        self.assertEqual(res["attempts"], 0)

    def test_run_review_one_rejects_non_reuse_access_status(self):
        fake_staged = {
            "pmcid": "PMC9999444",
            "stage_dir": "/tmp/fake",
            "text_path": "/tmp/fake/PMC9999444.txt",
            "paper_text": "paper",
            "meta": {"title": "Closed", "access_status": "open_access_non_reuse"},
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(helper, "stage_paper_external", return_value=fake_staged), \
             mock.patch.object(run_a4b, "BareReader", side_effect=AssertionError("LLM should not be called")):
            res = run_a4b.run_review_one(
                "PMC9999444",
                paper_dir=Path(td),
                out_file=Path(td) / "out.yaml",
                reviewer="tester",
                reviewer_id=12345,
                require_real_reviewer_id=True,
                cfg={"github_login": "tester", "github_user_id": 12345},
                run_log_path=Path(td) / "run_log.jsonl",
            )
        self.assertEqual(res["status"], "skipped_non_reuse")
        self.assertEqual(res["attempts"], 0)

    def test_bare_reader_keeps_tab_open_on_human_gate(self):
        reader = run_a4b.BareReader(
            backend="gemini_handoff",
            model="Hydrogen",
            effort="medium",
            system_prompt="sys",
            cfg={"gemini_handoff": {"cli_path": "/fake/cli", "close_tab_on_close": True}},
            session_key="agents4bio:curate:PMC9999555",
        )
        reader.handoff_cfg["cli_path"] = "/fake/cli"
        reader.handoff_tab_id = "TAB42"
        with mock.patch.object(gemini_handoff_cli, "invoke_gemini_handoff", return_value=("HUMAN_GATE", "CAPTCHA", {}, {"tab_id": "TAB42"})), \
             mock.patch.object(gemini_handoff_cli, "cleanup_session") as mock_clean:
            st, _ = reader.ask("hello", first=True)
            self.assertEqual(st, "HUMAN_GATE")
            reader.close()
        self.assertFalse(mock_clean.call_args.kwargs["close_tab"])

    def test_local_server_ensure_healthy_busy_slot_and_mid_request_retry(self):
        sess = run_a4b.LocalServerSession("lmstudio", {"local_servers": {"lmstudio": {"model": "m"}}}, log=lambda _m: None)
        sess.srv = mock.Mock()
        sess.srv.proc = mock.Mock()
        sess.srv.proc.poll.return_value = None  # alive & busy!
        # Probe 1 times out, probe 2 succeeds -> MUST NOT stop/relaunch server
        with mock.patch.object(local_llm, "server_up", side_effect=[False, True]) as mock_up:
            sess.ensure_healthy(probes=3, probe_timeout_s=10.0, probe_sleep_s=0.0)
        self.assertEqual(mock_up.call_count, 2)
        sess.srv.stop.assert_not_called()

        # Mid-request RemoteDisconnected triggers 1 health check + retry
        class FakeLocalReader:
            backend = "lmstudio"
            def __init__(self):
                self.calls = 0
                self.messages = [{"role": "system", "content": "s"}]
            def ask(self, prompt, first):
                self.calls += 1
                self.messages.append({"role": "user", "content": prompt})
                if self.calls == 1:
                    return "ERROR", "RemoteDisconnected: Remote end closed connection without response"
                return "SUCCESS", '{"ok": true}'

        fake_reader = FakeLocalReader()
        fake_sess = mock.Mock()
        st, reply, retried = run_a4b._ask_with_local_recovery(
            fake_reader, "audit", first=True, server_session=fake_sess, retried_conn=False, log=lambda _m: None
        )
        self.assertEqual((st, reply, retried), ("SUCCESS", '{"ok": true}', True))
        fake_sess.ensure_healthy.assert_called_once()
        self.assertEqual(fake_reader.calls, 2)
        # Ensure failed user turn was popped before retry (no duplicate user message)
        self.assertEqual(sum(1 for m in fake_reader.messages if m["role"] == "user"), 1)

    def test_helper_check_local_and_review_build_guards(self):
        # Missing -m in launch argv -> ready=False
        with mock.patch.object(local_llm, "server_up", return_value=False), \
             mock.patch.object(local_llm, "launch_argv", return_value=["/bin/llama-server", "--port", "1235"]), \
             mock.patch.object(local_llm, "inspect_gguf_args", return_value={
                 "gguf_path": "", "gguf_exists": None, "missing_shards": [],
                 "draft_gguf_path": "", "draft_gguf_exists": None,
             }), \
             mock.patch.object(a4b_env, "load_config", return_value={"local_servers": {"lmstudio": {"model": "muse"}}}):
            rc = helper.cmd_check_local(mock.Mock(config="", backend="lmstudio"))
        self.assertEqual(rc, 1)

        # Server up, but configured_model missing from served_models -> ready=False
        with mock.patch.object(local_llm, "server_up", return_value=True), \
             mock.patch.object(local_llm, "list_models", return_value=["other-model"]), \
             mock.patch.object(local_llm, "launch_argv", return_value=[]), \
             mock.patch.object(local_llm, "inspect_gguf_args", return_value={
                 "gguf_path": "", "gguf_exists": None, "missing_shards": [],
                 "draft_gguf_path": "", "draft_gguf_exists": None,
             }), \
             mock.patch.object(a4b_env, "load_config", return_value={"local_servers": {"lmstudio": {"model": "muse-glimmer-1.5"}}}):
            rc2 = helper.cmd_check_local(mock.Mock(config="", backend="lmstudio"))
        self.assertEqual(rc2, 1)

        # cmd_review_build refuses placeholder reviewer/id when not dry_run
        with mock.patch.object(a4b_env, "load_config", return_value={"github_login": "your-github-login", "github_user_id": 0}):
            rc3 = helper.cmd_review_build(mock.Mock(
                config="", pmcid="PMC1234567", draft="d.json", paper_dir="", out_file="",
                cache_dir="", reviewer="", reviewer_id=0, model="", dry_run=False,
            ))
        self.assertEqual(rc3, 2)

    def test_cross_module_regressions_extract_handoff_benchmark(self):
        # 1. Multi-fence extract_json_object returns LAST dict
        raw = "Example:\n```json\n{\"bad_example\": 1}\n```\nAnswer:\n```json\n{\"real\": 2}\n```"
        obj = local_llm.extract_json_object(raw)
        self.assertEqual(obj, {"real": 2})

        # 2. gemini_handoff_cli _parse_json_stdout tolerates trailing non-JSON text via raw_decode
        parsed = gemini_handoff_cli._parse_json_stdout('{"ok": true, "reply": "hi"} trailing notice')
        self.assertEqual(parsed, {"ok": True, "reply": "hi"})

        # 3. benchmark.usage_metrics ignores boolean counters
        m = benchmark.usage_metrics(
            {"input_tokens": True, "cache_read_tokens": False, "output_tokens": 100, "num_turns": True},
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(m["uncached_input_tokens"], 0)
        self.assertEqual(m["cache_read_tokens"], 0)
        self.assertEqual(m["output_tokens"], 100)
        self.assertEqual(m["num_turns"], 1)  # raw_turns=0 because True rejected -> inferred 1 turn for processed=100
        m_zero = benchmark.usage_metrics(
            {"input_tokens": True, "cache_read_tokens": False, "output_tokens": True, "num_turns": True},
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(m_zero["output_tokens"], 0)
        self.assertEqual(m_zero["num_turns"], 0)

    def test_run_curate_one_self_audit_opt_in_and_non_runtime_loop_error(self):
        fake_staged = {
            "pmcid": "PMC9999666",
            "stage_dir": "",
            "text_path": "",
            "digest_text": "Paper digest",
            "paper_text": "Paper text",
            "meta": {"title": "Test", "access_status": "open_access_reuse"},
            "paper_map": {},
            "sentences": [],
            "word_count": 2000,
        }
        fake_compiled = {
            "claims": {"claims": [{"claim_id": "PMC9999666.c01", "predicate": "increases"}]},
            "experiments": {"contexts": [], "experiments": []},
            "resolver_stats": {},
            "claim_index_map": {},
            "blocking_issues": [],
            "semantic_warnings": [],
        }

        class FakeReader:
            def __init__(self, backend="agy", **_kw):
                self.backend = backend
                self.usage = {}
                self.messages = []
            def ask(self, _prompt, first):
                if self.backend == "lmstudio":
                    return "SUCCESS", '{"flags": [{"claim_id": "PMC9999666.c01", "issue": "overclaim", "reason": "no test"}]}'
                return "SUCCESS", '{"contexts": [], "experiments": [], "claims": []}'
            def close(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            fake_staged["stage_dir"] = td
            fake_staged["text_path"] = str(Path(td) / "PMC9999666.txt")
            with mock.patch.object(helper, "stage_paper_external", return_value=fake_staged), \
                 mock.patch.object(run_a4b, "BareReader", FakeReader), \
                 mock.patch.object(run_a4b.a4b_builder, "RegistryResolver", return_value=object()), \
                 mock.patch.object(run_a4b.a4b_builder, "compile_curate_draft", return_value=fake_compiled), \
                 mock.patch.object(run_a4b.a4b_builder, "write_curate_entry"), \
                 mock.patch.object(run_a4b.a4b_builder, "run_check_paper", return_value=(0, {"errors": [], "completeness": {}})), \
                 mock.patch.object(run_a4b.a4b_builder, "format_repair_feedback", return_value=None), \
                 mock.patch.object(run_a4b.a4b_builder, "build_pr_body", return_value="PR body"):
                res = run_a4b.run_curate_one(
                    "PMC9999666",
                    out_dir=Path(td) / "out",
                    self_audit=True,
                    cfg={"github_login": "tester"},
                    run_log_path=Path(td) / "run_log.jsonl",
                )
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["self_audit_status"], "ok")
        self.assertEqual(len(res["self_audit_flags"]), 1)
        self.assertEqual(res["self_audit_flags"][0]["issue"], "overclaim")

        # run_a4b.main catches non-RuntimeError exceptions from a4b_loop.run_loop cleanly
        import a4b_loop
        with mock.patch.object(a4b_loop, "run_loop", side_effect=ValueError("bad config value")):
            rc = run_a4b.main(["--mode", "loop", "--dry-run"])
        self.assertEqual(rc, 2)

    def test_helper_stage_version_invalidation_and_atomic_writes(self):
        try:
            import a4b_env
            a4b_env.ensure_a4b_importable()
            import a4b.paper_text  # noqa: F401
        except (ImportError, ModuleNotFoundError):
            self.skipTest("a4b SDK not installed (install vendor/Agents4Bio to run stage_paper_external test)")
        fake_xml = b"<article/>"
        fake_meta = {"pmcid": "PMC9999777", "title": "T", "access_status": "open_access_reuse", "source": "pmc-mirror"}
        fake_digest = {
            "digest_text": "digest",
            "sentences": [{"id": 1, "text": "hello"}],
            "paper_map": {},
            "total_sentences": 1,
            "raw_chars": 5,
            "digest_chars": 6,
            "reduction_pct": 0.0,
        }
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td) / "PMC9999777"
            stage.mkdir()
            (stage / "PMC9999777.txt").write_text("stale text", encoding="utf-8")
            (stage / "meta.json").write_text('{"access_status": "open_access_reuse"}', encoding="utf-8")
            (stage / "stage_meta.json").write_text('{"stage_version": 1}', encoding="utf-8")
            with mock.patch.object(helper, "_fetch_article_xml_and_text", return_value=(fake_xml, "fresh text", {}, "pmc-mirror", [], "cc-by")) as mock_fetch, \
                 mock.patch.object(helper, "_extract_xml_metadata", return_value=fake_meta), \
                 mock.patch.object(helper.a4b_digest, "build_curate_digest", return_value=fake_digest):
                res = helper.stage_paper_external("PMC9999777", cache_dir=Path(td), cfg={})
                self.assertEqual(mock_fetch.call_count, 1)
                self.assertEqual(res["paper_text"], "fresh text")
                # Second call with matching stage_version hits cache
                res2 = helper.stage_paper_external("PMC9999777", cache_dir=Path(td), cfg={})
                self.assertEqual(mock_fetch.call_count, 1)
                self.assertEqual(res2["paper_text"], "fresh text")

    def test_benchmark_verify_results_matches_readme_table(self):
        rep = benchmark.verify_archived_results()
        by_name = {s["suite"]: s for s in rep["suites"]}
        gt = by_name["Grand Total (9 tasks)"]
        self.assertEqual(gt["raw"]["processed_tokens"], 4955734)
        self.assertEqual(gt["workflow_v2"]["processed_tokens"], 358762)
        self.assertEqual(gt["delta"]["processed_tokens"], "-92.8%")
        self.assertEqual(gt["delta"]["wtu"], "-56.2%")
        self.assertEqual(gt["delta"]["wall_s"], "-45.3%")
        self.assertAlmostEqual(gt["raw"]["est_api_usd"], 5.1525, places=3)
        self.assertAlmostEqual(gt["workflow_v2"]["est_api_usd"], 2.2575, places=3)


if __name__ == "__main__":
    unittest.main()
