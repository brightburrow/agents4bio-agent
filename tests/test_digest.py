#!/usr/bin/env python3
"""Offline unit tests for scripts/a4b_digest.py."""

from pathlib import Path
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import a4b_digest  # noqa: E402
import a4b_env  # noqa: E402

SAMPLE_PAPER_TEXT = """# Rutin modulates CKIP-1 signaling in osteoblasts

## Abstract

Rutin treatment significantly decreased CKIP-1 protein abundance in MC3T3-E1 cells (p < 0.01).

## Materials and Methods

MC3T3-E1 cells were cultured in alpha-MEM.
Gene\tForward\tReverse
Gapdh\tATG\tCTA
Runx2\tATG\tCTA
Alp\tATG\tCTA
Ocn\tATG\tCTA
Col1a1\tATG\tCTA
Sp7\tATG\tCTA
Smad1\tATG\tCTA
Smad5\tATG\tCTA
Bmp2\tATG\tCTA
Ckip1\tATG\tCTA
Actb\tATG\tCTA
Bglap\tATG\tCTA
Ibsp\tATG\tCTA
Spp1\tATG\tCTA

## Results

Cell viability remained above 80% across 0.01 to 100 umol/L rutin (p > 0.05; Figure 1A).
At 50 umol/L rutin, CKIP-1 protein expression decreased markedly compared with vehicle control (p < 0.001; Figure 1B).
Rutin also enhanced Smad1/5 phosphorylation in osteogenic cultures (Figure 2A).

[Figure 1]
Rutin effects on cell viability and CKIP-1 protein levels.

[Figure 2]
Rutin stimulates Smad1/5 phosphorylation.

## Discussion

Whether rutin directly binds CKIP-1 in primary human osteoblasts remains an open question.

## Acknowledgments

We thank the imaging core facility for technical support.

## Funding

Supported by Grant 12345.
"""


class TestDigest(unittest.TestCase):
    def test_sentence_table_matches_a4b_split_sentences(self):
        a4b_env.ensure_a4b_importable()
        from a4b.grounding import split_sentences

        rows = a4b_digest.build_sentence_table(SAMPLE_PAPER_TEXT)
        raw_sents = split_sentences(SAMPLE_PAPER_TEXT)
        self.assertEqual(len(rows), len(raw_sents))
        self.assertEqual(rows[0]["id"], 1)
        self.assertEqual(rows[-1]["id"], len(raw_sents))
        for r, s in zip(rows, raw_sents):
            self.assertEqual(r["text"], s)

    def test_digest_strips_boilerplate_and_extracts_paper_map(self):
        dig = a4b_digest.build_curate_digest(
            "PMC0000099",
            SAMPLE_PAPER_TEXT,
            paper_meta={"title": "Rutin study", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            max_methods_table_rows=4,
        )
        self.assertEqual(dig["paper_map"]["main_figures"], [1, 2])
        self.assertIn("Acknowledgments", dig["skipped_sections"])
        self.assertIn("Funding", dig["skipped_sections"])
        self.assertNotIn("imaging core facility", dig["digest_text"])
        self.assertNotIn("Grant 12345", dig["digest_text"])
        self.assertIn("table rows omitted", dig["digest_text"])
        self.assertIn("<<<PAPER_TEXT", dig["digest_text"])
        self.assertIn("PAPER_TEXT>>>", dig["digest_text"])
        self.assertIn("[S", dig["digest_text"])

    def test_review_packet_uses_sample_claims_and_contexts(self):
        repo = a4b_env.resolve_repo_dir()
        pdir = repo / "papers" / "PMC1350" / "PMC13506373"
        if not pdir.is_dir():
            self.skipTest("vendor/Agents4Bio not cloned")
        pkt = a4b_digest.build_review_packet(pdir, 123456, SAMPLE_PAPER_TEXT)
        self.assertGreaterEqual(len(pkt["claim_ids"]), 10)
        self.assertIn("<<<CONTEXTS_AND_EXPERIMENTS", pkt["packet_text"])
        self.assertIn("<<<SAMPLED_CLAIMS_TO_AUDIT", pkt["packet_text"])


if __name__ == "__main__":
    unittest.main()
