#!/usr/bin/env python3
"""Offline unit tests for scripts/a4b_builder.py (Registry resolution, OA & non-reuse grounding, Format 0.4 check)."""

from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import a4b_builder  # noqa: E402
import a4b_digest  # noqa: E402
import a4b_env  # noqa: E402

FIXTURE_TEXT = """# Rutin reduces CKIP-1 and increases phospho-SMAD1 in mouse osteoblasts

## Abstract

Rutin treatment suppressed CKIP-1 protein abundance and promoted osteoblast differentiation in MC3T3-E1 cells.

## Results

Cell viability remained above 80% across 0.01 to 100 umol/L rutin with no statistically significant difference versus vehicle control (p > 0.05; Figure 1A).
At 50 umol/L for 48 h, rutin significantly decreased CKIP-1 protein levels relative to the 0 umol/L vehicle group (p < 0.001; Figure 1B).
Furthermore, 50 umol/L rutin increased phospho-Smad1 (Ser463) relative to total Smad1 (Figure 1C).
In an observational patient cohort, serum rutin levels were lower in osteoporosis patients than in healthy controls (p = 0.02; Figure 2A).

[Figure 1]
Rutin effects on viability, CKIP-1, and p-Smad1.

[Figure 2]
Observational comparison of serum rutin in osteoporosis.

## Discussion

Whether rutin directly regulates TP53 in mouse osteoblasts remains unknown.
"""


class TestBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = a4b_env.resolve_repo_dir()
        if not (cls.repo / "schema" / "v0.4").is_dir():
            raise unittest.SkipTest("vendor/Agents4Bio not available")
        cls.resolver = a4b_builder.RegistryResolver(cls.repo)
        cls.reg_ver = a4b_env.read_registry_version(cls.repo)
        cls.sentences = a4b_digest.build_sentence_table(FIXTURE_TEXT)

    def _find_sid(self, substr: str) -> int:
        for s in self.sentences:
            if substr in s["text"]:
                return s["id"]
        raise AssertionError(f"substring not found in sentences: {substr}")

    def test_registry_resolution_and_ptm_splitting(self):
        self.assertEqual(self.resolver.resolve_taxon("Mus musculus"), "NCBITaxon:10090")
        self.assertEqual(self.resolver.resolve_entity_id("gene", "CKIP-1", taxon="NCBITaxon:10090"), "ENSMUSG00000015745")
        self.assertEqual(self.resolver.resolve_entity_id("chemical", "rutin"), "CHEBI:28527")
        self.assertEqual(self.resolver.resolve_assay("Western blot"), "OBI:0000854")
        self.assertIsNotNone(self.resolver.resolve_entity_id("cell_type", "CD4-positive T cell"))

        base, form = a4b_builder._extract_ptm_form("p-Smad1 (Ser463)", None)
        self.assertEqual(base, "Smad1")
        self.assertEqual(form["modifications"][0]["type"], "phosphorylation")
        self.assertEqual(form["modifications"][0]["residue"], "S")
        self.assertEqual(form["modifications"][0]["position"], 463)

    def test_compile_and_pass_real_a4b_check_paper_oa_reuse(self):
        sid_viab = self._find_sid("Cell viability remained above 80%")
        sid_ckip = self._find_sid("significantly decreased CKIP-1")
        sid_smad = self._find_sid("phospho-Smad1")
        sid_obs = self._find_sid("osteoporosis patients")
        sid_oq = self._find_sid("remains unknown")

        draft = {
            "paper_kind": "research",
            "models": [
                {
                    "model_id": "m_cond",
                    "taxon": "Mus musculus",
                    "perturbations": [{"action": "knockout", "entity": {"kind": "gene", "label": "Tsc2"}}],
                    "delivery": {"mode": "conditional", "driver": "Nestin-CreERT2"},
                    "models_disease": [],
                }
            ],
            "contexts": [
                {
                    "context_id": "ctx_mouse",
                    "taxon": "Mus musculus",
                    "anatomy": [],
                    "cell_type": ["osteoblast"],
                    "model_system": "animal_cell_line",
                    "sex": "not_reported",
                    "age_or_stage": "not_reported",
                    "cell_line": "MC3T3-E1",
                },
                {
                    "context_id": "ctx_human",
                    "taxon": "Homo sapiens",
                    "anatomy": ["blood serum"],
                    "cell_type": [],
                    "model_system": "human_in_vivo",
                    "sex": "mixed",
                    "age_or_stage": "adult",
                },
            ],
            "experiments": [
                {
                    "experiment_id": "e01",
                    "locator": "Figure 1A-C",
                    "assay": "Western blot",
                    "design": "controlled_laboratory_experiment",
                    "context_id": "ctx_mouse",
                    "reported_n": 3,
                    "reported_unit": "independent_culture",
                    # Intentionally omit delivery on variable to verify auto-in_culture normalization
                    "variable": {"action": "treatment", "entity": {"kind": "chemical", "label": "rutin"}},
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                },
                {
                    "experiment_id": "e02",
                    "locator": "Figure 2A",
                    "assay": "LC-MS/MS",
                    "design": "case_control",
                    "context_id": "ctx_human",
                    "reported_n": None,  # Verify None -> "not_reported"
                    "reported_unit": "patient",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                },
            ],
            "claims": [
                {
                    "subject": {"action": "treatment", "entity": {"kind": "chemical", "label": "rutin"}, "dose": {"label": "0.01 to 100 umol/L"}},
                    "predicate": "no_effect_on",
                    "object": {"kind": "measured_outcome", "label": "cell viability", "unit": "percent"},
                    "direction": "null",
                    "context_id": "ctx_mouse",
                    "backed_by": ["e01"],
                    "claim_type": "quantitative_result",
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "significance": "not_significant",
                    "comparison": {"type": "multi_level"},
                    "reported_stats": {"p_value": "> 0.05"},
                    "rests_on": "text",
                    "section": "Results",
                    "figure_or_table": "Figure 1A",
                    "sentence_ids": [sid_viab],
                },
                {
                    # Intentionally pass bare chemical to verify auto-wrapping into treatment perturbation
                    "subject": {"kind": "chemical", "label": "rutin"},
                    "predicate": "decreases",
                    "object": {"kind": "protein", "label": "CKIP-1"},
                    "direction": "decrease",
                    "context_id": "ctx_mouse",
                    "backed_by": ["e01"],
                    "claim_type": "qualitative_result",  # Should auto-upgrade to quantitative_result because p_value present
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "significance": "significant",
                    "comparison": {"type": "two_group", "comparator": "vehicle control"},
                    "reported_stats": {"p_value": "< 0.001"},
                    "rests_on": "both",  # figures_inspected=False -> should downgrade to "text"
                    "section": "Results",
                    "figure_or_table": "Figure 1B",
                    "sentence_ids": [sid_ckip],
                },
                {
                    "subject": {"action": "treatment", "entity": {"kind": "chemical", "label": "rutin"}, "dose": {"value": 50, "unit": "umol/L"}},
                    "predicate": "increases",
                    "object": {"kind": "protein", "label": "p-Smad1 (Ser463)"},
                    "direction": "increase",
                    "context_id": "ctx_mouse",
                    "backed_by": ["e01"],
                    "claim_type": "quantitative_result",  # Only stars -> should auto-downgrade to qualitative_result
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "significance": "significant",
                    "comparison": {"type": "two_group", "comparator": {"label": "vehicle"}},
                    "reported_stats": {"stars": "***"},
                    "rests_on": "text",
                    "section": "Results",
                    "figure_or_table": "Figure 1C",
                    "sentence_ids": [sid_smad],
                },
                {
                    # Intentionally use negatively_associated_with + two_group -> auto-fixes to differs_between!
                    "subject": {"kind": "chemical", "label": "rutin"},
                    "predicate": "negatively_associated_with",
                    "object": {"kind": "disease", "label": "osteoporosis"},
                    "direction": "decrease",
                    "context_id": "ctx_human",
                    "backed_by": ["e02"],
                    "claim_type": "quantitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "significance": "significant",
                    "comparison": {"type": "two_group", "comparator": {"label": "healthy controls"}},
                    "reported_stats": {"p_value": 0.02, "ci": {"low": 0.2, "high": 0.8, "level": 0.95}},
                    "rests_on": "text",
                    "section": "Results",
                    "figure_or_table": "Figure 2A",
                    "sentence_ids": [sid_obs],
                },
                {
                    "subject": {"kind": "chemical", "label": "rutin"},
                    "predicate": "increases",
                    "object": {"kind": "gene", "label": "Trp53"},
                    "direction": "increase",  # Should force not_stated
                    "context_id": "ctx_mouse",
                    "backed_by": ["e01"],
                    "claim_type": "open_question",
                    "asserted_strength": "causal",
                    "author_certainty": "speculated",
                    "significance": "not_tested",  # Should be stripped
                    "rests_on": "text",
                    "section": "Discussion",
                    "sentence_ids": [sid_oq],
                    "notes": "Authors ask if rutin regulates Trp53 in mouse osteoblasts.",
                },
            ],
        }

        compiled = a4b_builder.compile_curate_draft(
            "PMC0000099",
            draft,
            paper_meta={"title": "Rutin reduces CKIP-1", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            sentences=self.sentences,
            paper_text=FIXTURE_TEXT,
            resolver=self.resolver,
            registry_version=self.reg_ver,
            contributor="testuser",
            agent_name="agy",
            model_name="gemini-4-neon-medium",
            figures_inspected=False,
        )

        # Verify deterministic normalizations
        claims = compiled["claims"]["claims"]
        self.assertEqual(len(claims), 5)
        self.assertEqual(claims[1]["claim_type"], "quantitative_result")
        self.assertEqual(claims[1]["rests_on"], "text")
        self.assertEqual(claims[1]["object"]["id"], "ENSMUSG00000015745")
        self.assertEqual(claims[1]["subject"]["action"], "treatment")
        self.assertEqual(claims[2]["claim_type"], "qualitative_result")
        self.assertEqual(claims[2]["object"]["form"]["modifications"][0]["type"], "phosphorylation")
        self.assertEqual(claims[3]["predicate"], "differs_between")
        self.assertEqual(claims[3]["reported_stats"]["ci"]["level"], 95)
        self.assertEqual(claims[4]["claim_type"], "open_question")
        self.assertEqual(claims[4]["direction"], "not_stated")
        self.assertNotIn("significance", claims[4])

        # Verify against REAL `a4b check-paper --text`!
        with tempfile.TemporaryDirectory() as td:
            entry_dir = Path(td) / "papers" / "PMC0000" / "PMC0000099"
            txt_file = Path(td) / "PMC0000099.txt"
            txt_file.write_text(FIXTURE_TEXT, encoding="utf-8")
            a4b_builder.write_curate_entry(entry_dir, compiled)
            rc, payload = a4b_builder.run_check_paper(entry_dir, paper_text_file=txt_file)
            self.assertEqual(rc, 0, msg=f"a4b check-paper failed: {payload}")
            self.assertEqual(payload["result"], "passed")
            self.assertEqual(payload["completeness"]["uncovered_figures"], [])
            self.assertEqual(payload["marks"], [])

    def test_non_reuse_emits_zero_quotes_and_passes_check_paper(self):
        sid_ckip = self._find_sid("significantly decreased CKIP-1")
        draft = {
            "paper_kind": "research",
            "contexts": [{
                "context_id": "ctx1", "taxon": "Mus musculus", "anatomy": [], "cell_type": [],
                "model_system": "animal_cell_line", "sex": "not_reported", "age_or_stage": "not_reported",
            }],
            "experiments": [{
                "experiment_id": "e01", "locator": "Figure 1B", "assay": "Western blot",
                "design": "controlled_laboratory_experiment", "context_id": "ctx1",
                "reported_n": 3, "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }],
            "claims": [{
                "subject": {"action": "treatment", "entity": {"kind": "chemical", "label": "rutin"}},
                "predicate": "decreases",
                "object": {"kind": "protein", "label": "CKIP-1"},
                "direction": "decrease",
                "context_id": "ctx1",
                "backed_by": ["e01"],
                "claim_type": "quantitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "significance": "significant",
                "comparison": {"type": "two_group", "comparator": {"label": "vehicle"}},
                "reported_stats": {"p_value": "< 0.001"},
                "rests_on": "text",
                "section": "Results",
                "figure_or_table": "Figure 1B",
                "sentence_ids": [sid_ckip],
            }],
        }
        compiled = a4b_builder.compile_curate_draft(
            "PMC0000099",
            draft,
            paper_meta={"title": "Rutin study", "year": 2026, "access_status": "free_to_read_no_reuse", "license": None},
            sentences=self.sentences,
            paper_text=FIXTURE_TEXT,
            resolver=self.resolver,
            registry_version=self.reg_ver,
            contributor="testuser",
            agent_name="agy",
            model_name="gemini-4-neon-medium",
        )
        loc = compiled["claims"]["claims"][0]["locator"]
        self.assertNotIn("quote", loc)
        self.assertIn("sentence_sha256", loc)
        self.assertIn("short_anchor", loc)
        self.assertLessEqual(len(loc["short_anchor"].split()), 8)

        with tempfile.TemporaryDirectory() as td:
            entry_dir = Path(td) / "papers" / "PMC0000" / "PMC0000099"
            txt_file = Path(td) / "PMC0000099.txt"
            txt_file.write_text(FIXTURE_TEXT, encoding="utf-8")
            a4b_builder.write_curate_entry(entry_dir, compiled)
            rc, payload = a4b_builder.run_check_paper(entry_dir, paper_text_file=txt_file)
            self.assertEqual(rc, 0, msg=f"non-reuse check-paper failed: {payload}")

    def test_assay_direct_obi_mappings_and_unresolved_length_cap(self):
        self.assertEqual(self.resolver.resolve_assay("RT-qPCR"), "OBI:0000911")
        self.assertEqual(self.resolver.resolve_assay("RNA-seq"), "OBI:0001271")
        self.assertEqual(self.resolver.resolve_assay("Western blot"), "OBI:0000854")
        long_label = (
            "transmission electron microscopy, Nissl staining, Golgi staining, "
            "ATP/ADP assay, NAD+/NADH assay, and Western blot"
        )
        res = self.resolver.resolve_assay(long_label)
        self.assertTrue(res.startswith("UNRESOLVED:"))
        self.assertLessEqual(len(res[len("UNRESOLVED:"):]), 80)

    def test_live_synonyms_strip_sentence_tags_and_drop_intro_open_question(self):
        self.assertEqual(self.resolver.resolve_entity_id("anatomy", "hippocampus"), "UBERON:0002421")
        self.assertEqual(self.resolver.resolve_entity_id("anatomy", "hippocampal CA1"), "UBERON:0003881")
        self.assertEqual(self.resolver.resolve_entity_id("disease", "alcohol-associated hepatitis"), "MONDO:0001505")
        self.assertEqual(self.resolver.resolve_entity_id("protein", "synapsin 1", taxon="NCBITaxon:10090"), "ENSMUSG00000037217")
        # Format 0.4 requires ^GO:[0-9]{7}$ for pathway_or_process (must reject Reactome R-HSA-* IDs)
        p_id = self.resolver.resolve_entity_id("pathway_or_process", "Glycolysis", given_id="R-HSA-70171")
        if p_id is not None:
            self.assertRegex(p_id, r"^GO:\d{7}$")

        cleaned = a4b_builder._strip_sentence_tags(
            "Confirmed (S62) and corroborated in S201 with enrichment (S161, CUT&Tag) and (S66, and S63 for shRNA)."
        )
        self.assertNotIn("S62", cleaned)
        self.assertNotIn("S201", cleaned)
        self.assertNotIn("S161", cleaned)
        self.assertIn("(CUT&Tag)", cleaned)

        # Abstract/Introduction open_question should be dropped while Discussion open_question stays
        sid_oq = self._find_sid("remains unknown")
        draft = {
            "paper_kind": "research",
            "contexts": [{
                "context_id": "ctx1", "taxon": "Mus musculus", "anatomy": [], "cell_type": [],
                "model_system": "animal_cell_line", "sex": "not_reported", "age_or_stage": "not_reported",
            }],
            "experiments": [{
                "experiment_id": "e01", "locator": "Figure 1", "assay": "Western blot",
                "design": "controlled_laboratory_experiment", "context_id": "ctx1",
                "reported_n": 3, "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }],
            "claims": [
                {
                    "subject": {"kind": "chemical", "label": "rutin"}, "predicate": "increases",
                    "object": {"kind": "gene", "label": "Trp53"}, "direction": "not_stated",
                    "context_id": "ctx1", "backed_by": ["e01"], "claim_type": "open_question",
                    "asserted_strength": "causal", "author_certainty": "speculated",
                    "rests_on": "text", "section": "Abstract", "sentence_ids": [sid_oq],
                },
                {
                    "subject": {"kind": "chemical", "label": "rutin"}, "predicate": "increases",
                    "object": {"kind": "gene", "label": "Trp53"}, "direction": "not_stated",
                    "context_id": "ctx1", "backed_by": ["e01"], "claim_type": "open_question",
                    "asserted_strength": "causal", "author_certainty": "speculated",
                    "rests_on": "text", "section": "Discussion", "sentence_ids": [sid_oq],
                },
            ],
        }
        compiled = a4b_builder.compile_curate_draft(
            "PMC0000099", draft,
            paper_meta={"title": "Rutin", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            sentences=self.sentences, paper_text=FIXTURE_TEXT, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        self.assertEqual(len(compiled["claims"]["claims"]), 1)
        self.assertEqual(compiled["claims"]["claims"][0]["locator"]["section"], "Discussion")
        # Draft index 0 was dropped, so compiled c01 must map to draft_index=1 and dropped_claims must report draft_index=0
        self.assertEqual(compiled["claim_index_map"], {"PMC0000099.c01": 1})
        self.assertEqual(compiled["compiled_pos_to_draft_idx"], {0: 1})
        self.assertEqual(len(compiled["dropped_claims"]), 1)
        self.assertEqual(compiled["dropped_claims"][0]["draft_index"], 0)

    def test_dropped_claims_annotate_repair_feedback_with_draft_indices(self):
        sid_oq = self._find_sid("remains unknown")
        draft = {
            "paper_kind": "research",
            "contexts": [{
                "context_id": "ctx1", "taxon": "Mus musculus", "anatomy": [], "cell_type": [],
                "model_system": "animal_cell_line", "sex": "not_reported", "age_or_stage": "not_reported",
            }],
            "experiments": [{
                "experiment_id": "e01", "locator": "Figure 1", "assay": "Western blot",
                "design": "controlled_laboratory_experiment", "context_id": "ctx1",
                "reported_n": 3, "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }],
            "claims": [
                # draft[0] dropped: invalid sentence_id
                {
                    "subject": {"kind": "chemical", "label": "rutin"}, "predicate": "increases",
                    "object": {"kind": "gene", "label": "Trp53"}, "direction": "increase",
                    "context_id": "ctx1", "backed_by": ["e01"], "claim_type": "qualitative_result",
                    "rests_on": "text", "section": "Results", "figure_or_table": "Figure 1A", "sentence_ids": [99999],
                },
                # draft[1] kept -> PMC0000088.c01 (compiled pos 0)
                {
                    "subject": {"kind": "chemical", "label": "rutin"}, "predicate": "increases",
                    "object": {"kind": "gene", "label": "Trp53"}, "direction": "not_stated",
                    "context_id": "ctx1", "backed_by": ["e01"], "claim_type": "open_question",
                    "asserted_strength": "causal", "author_certainty": "speculated",
                    "rests_on": "text", "section": "Discussion", "sentence_ids": [sid_oq],
                },
                # draft[2] kept -> PMC0000088.c02 (compiled pos 1)
                {
                    "subject": {"kind": "chemical", "label": "rutin"}, "predicate": "decreases",
                    "object": {"kind": "gene", "label": "Trp53"}, "direction": "not_stated",
                    "context_id": "ctx1", "backed_by": ["e01"], "claim_type": "open_question",
                    "asserted_strength": "causal", "author_certainty": "speculated",
                    "rests_on": "text", "section": "Discussion", "sentence_ids": [sid_oq],
                },
            ],
        }
        compiled = a4b_builder.compile_curate_draft(
            "PMC0000088", draft,
            paper_meta={"title": "Rutin", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            sentences=self.sentences, paper_text=FIXTURE_TEXT, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        self.assertEqual(compiled["claim_index_map"], {"PMC0000088.c01": 1, "PMC0000088.c02": 2})
        self.assertEqual(compiled["compiled_pos_to_draft_idx"], {0: 1, 1: 2})
        fb = a4b_builder.format_repair_feedback(
            1,
            {"errors": [{"kind": "FORMAT", "message": "claims.yaml: $.claims[1] (PMC0000088.c02): bad field"}]},
            compiled,
        )
        self.assertIsNotNone(fb)
        self.assertIn("draft_index=2", fb)
        self.assertIn("DROPPED_DRAFT_CLAIMS", fb)
        self.assertIn("draft_index=0", fb)
        self.assertIn("COMPILED_TO_DRAFT_MAP", fb)


if __name__ == "__main__":
    unittest.main()
