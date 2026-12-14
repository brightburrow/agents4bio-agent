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


if __name__ == "__main__":
    unittest.main()
