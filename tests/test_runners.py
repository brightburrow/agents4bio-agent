#!/usr/bin/env python3
"""Offline unit tests for backends, WTU math, JSON extraction, and safety helpers."""

from pathlib import Path
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import agy_cli  # noqa: E402
import benchmark  # noqa: E402
import claude_cli  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
