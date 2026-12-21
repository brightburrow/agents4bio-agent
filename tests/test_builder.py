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
        # Format 0.4 allows GO:0000000 and Reactome R-HSA-<n>, and refuses obsolete GO:0007568/0007569/0010149
        self.assertEqual(
            self.resolver.resolve_entity_id("pathway_or_process", "Glycolysis", given_id="R-HSA-70171"),
            "R-HSA-70171",
        )
        self.assertEqual(
            self.resolver.resolve_entity_id("pathway_or_process", "apoptosis"),
            "R-HSA-109581",
        )
        self.assertIsNone(
            self.resolver.resolve_entity_id("pathway_or_process", "aging", given_id="GO:0007568")
        )
        self.assertIsNone(
            self.resolver.resolve_entity_id("pathway_or_process", "aging", given_id="GO:0007569")
        )
        self.assertIsNone(
            self.resolver.resolve_entity_id("pathway_or_process", "obsolete", given_id="GO:0010149")
        )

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

    def test_missing_registry_id_clusters_and_assay_prefixes(self):
        # Exact clusters behind closed PRs #881,#919,#944,#953,#956,#958,#968,#970,#979
        expectations = [
            ("pathway_or_process", "apoptosis", None, "R-HSA-109581"),
            ("pathway_or_process", "Apoptosis", None, "R-HSA-109581"),
            ("cell_line", "HepAD38", None, "CVCL_M177"),
            ("cell_line", "BEAS-2B", None, "CVCL_0168"),
            ("cell_line", "HEK293", None, "CVCL_0045"),
            ("cell_line", "HeLa", None, "CVCL_0030"),
            ("cell_line", "SH-SY5Y", None, "CVCL_0019"),
            ("cellular_component", "lipid droplet", None, "GO:0005811"),
            ("measured_outcome", "overall survival", None, "EFO:0000638"),
            ("measured_outcome", "body weight", None, "EFO:0004338"),
            ("measured_outcome", "alkaline phosphatase activity", None, "GO:0004035"),
            ("measured_outcome", "mitochondrial membrane potential", None, "OBA:0000105"),
            ("measured_outcome", "peroxidase", None, "GO:0004601"),
            ("measured_outcome", "SOD", None, "GO:0004784"),
            ("measured_outcome", "catalase", None, "GO:0004096"),
            ("measured_outcome", "GPX", None, "GO:0004602"),
            ("protein", "AMPK", "NCBITaxon:9606", "FPLX:AMPK"),
            ("protein", "GPX", "NCBITaxon:9606", "FPLX:GPX"),
        ]
        for kind, label, taxon, expected_id in expectations:
            got = self.resolver.resolve_entity_id(kind, label, taxon=taxon)
            self.assertEqual(got, expected_id, msg=f"({kind}, {label!r}, {taxon}) -> {got!r} != {expected_id!r}")

        # Verify caller-supplied FPLX ID passes taxon check (taxon=None on family/complex terms)
        self.assertEqual(
            self.resolver.resolve_entity_id("protein", "AMPK", taxon="NCBITaxon:9606", given_id="FPLX:AMPK"),
            "FPLX:AMPK",
        )
        # Verify concept ID format handling
        self.assertEqual(
            self.resolver.resolve_entity_id("concept", "senescence load", given_id="CONCEPT:SENESCENCE_LOAD"),
            "CONCEPT:SENESCENCE_LOAD",
        )
        self.assertIsNone(self.resolver.resolve_entity_id("concept", "bad", given_id="bad_id"))
        # Verify _pick_exact_hit refuses ambiguous distinct canonical IDs instead of picking [0]
        ambig = [
            {"id": "X:1", "name": "Foo"},
            {"id": "X:2", "name": "Foo"},
        ]
        self.assertIsNone(self.resolver._pick_exact_hit("Foo", ambig))
        # Verify outer(inner) & perturbation-in-label pre-checks
        self.assertTrue(self.resolver.check_entity_label_traps("gene", "TP53 (p53)", taxon="NCBITaxon:9606"))
        self.assertTrue(self.resolver.check_entity_label_traps("gene", "TP53 knockout", taxon="NCBITaxon:9606"))
        # Verify concept forbidden from treatment and lipidation accepted in form
        self.assertIn("concept", a4b_builder._TREATMENT_FORBIDDEN_KINDS)
        self.assertEqual(
            a4b_builder._normalize_form({"modifications": [{"type": "lipidation"}]})["modifications"][0]["type"],
            "lipidation",
        )

    def test_taxon_expansion_strain_stripping_and_no_silent_9606(self):
        # Strain stripping and expanded common/non-human species
        self.assertEqual(self.resolver.resolve_taxon("New Zealand white rabbit"), "NCBITaxon:9986")
        self.assertEqual(self.resolver.resolve_taxon("rabbit"), "NCBITaxon:9986")
        self.assertEqual(self.resolver.resolve_taxon("BALB/c mouse"), "NCBITaxon:10090")
        self.assertEqual(self.resolver.resolve_taxon("C57BL/6J mice"), "NCBITaxon:10090")
        self.assertEqual(self.resolver.resolve_taxon("Sprague-Dawley rats"), "NCBITaxon:10116")
        self.assertEqual(self.resolver.resolve_taxon("macaque"), "NCBITaxon:9544")
        self.assertEqual(self.resolver.resolve_taxon("canine"), "NCBITaxon:9615")
        self.assertEqual(self.resolver.resolve_taxon("porcine"), "NCBITaxon:9823")
        self.assertEqual(self.resolver.resolve_taxon("goat"), "NCBITaxon:9925")
        self.assertEqual(self.resolver.resolve_taxon("ovine"), "NCBITaxon:9940")
        self.assertEqual(self.resolver.resolve_taxon("goose"), "NCBITaxon:8845")
        self.assertEqual(self.resolver.resolve_taxon("pigeon"), "NCBITaxon:8932")
        self.assertEqual(self.resolver.resolve_taxon("Xenopus laevis"), "NCBITaxon:8355")
        self.assertEqual(self.resolver.resolve_taxon("Ciona intestinalis"), "NCBITaxon:7719")
        self.assertEqual(self.resolver.resolve_taxon("tomato"), "NCBITaxon:4081")
        self.assertEqual(self.resolver.resolve_taxon("rice"), "NCBITaxon:4530")
        self.assertEqual(self.resolver.resolve_taxon("Camelina"), "NCBITaxon:90675")
        self.assertEqual(self.resolver.resolve_taxon("Populus trichocarpa"), "NCBITaxon:3694")

        # Unresolved taxon and empty contexts must NEVER silently default to NCBITaxon:9606 / human_in_vivo
        sid_ckip = self._find_sid("significantly decreased CKIP-1")
        draft = {
            "models": [{"model_id": "m1", "taxon": "Unknown alien beast", "perturbations": []}],
            "contexts": [{"context_id": "ctx1", "taxon": "Unknown alien beast"}],
            "experiments": [{"experiment_id": "e01", "assay": "Western blot", "context_id": "ctx1", "reported_n": 3, "reported_unit": "animal"}],
            "claims": [{
                "subject": {"kind": "protein", "label": "TP53"},
                "predicate": "increases",
                "object": {"kind": "phenotype", "label": "apoptosis"},
                "direction": "decrease",
                "significance": "ns",
                "reported_stats": {"p_value": 0.23},
                "asserted_strength": "associational",
                "context_id": "ctx1",
                "backed_by": ["e01"],
                "claim_type": "quantitative_result",
                "sentence_ids": [sid_ckip],
            }],
        }
        compiled = a4b_builder.compile_curate_draft(
            "PMC0000123", draft,
            paper_meta={"title": "Test non-human study", "year": 2026, "access_status": ""},
            sentences=self.sentences, paper_text=FIXTURE_TEXT, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        # Missing access_status must fail CLOSED to closed_access (no quotes leaked!)
        self.assertEqual(compiled["paper"]["access_status"], "closed_access")
        self.assertNotIn("NCBITaxon:9606", str(compiled["experiments"]))
        issues = compiled["blocking_issues"]
        self.assertTrue(any("access_status" in x for x in issues))
        self.assertTrue(any("model m1" in x and "taxon" in x for x in issues))
        self.assertTrue(any("context ctx1" in x and "taxon" in x for x in issues))
        self.assertTrue(any("model_system" in x for x in issues))
        self.assertTrue(any("bare protein" in x for x in issues))
        self.assertTrue(any("missing `comparison`" in x for x in issues))
        self.assertTrue(any("refusing to silently overwrite direction" in x for x in issues))
        self.assertTrue(any("asserted_strength='causal'" in x or "implies asserted_strength='causal'" in x for x in issues))
        self.assertTrue(any("missing or invalid significance" in x for x in issues))

        # format_repair_feedback must report blocking_issues even when check_rc == 0!
        fb = a4b_builder.format_repair_feedback(0, {"completeness": {}}, compiled)
        self.assertIsNotNone(fb)
        self.assertIn("ERROR [COMPILER]", fb)

        # Empty contexts list must emit blocking issue and never emit NCBITaxon:9606
        empty_comp = a4b_builder.compile_curate_draft(
            "PMC0000124", {"contexts": [], "experiments": [], "claims": []},
            paper_meta={"title": "Empty ctx", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            sentences=self.sentences, paper_text=FIXTURE_TEXT, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        self.assertTrue(any("contexts is empty" in x for x in empty_comp["blocking_issues"]))
        self.assertNotEqual(empty_comp["experiments"]["contexts"][0]["taxon"], "NCBITaxon:9606")

    def test_host_taxon_requires_entity_taxon_and_supports_co_taxa_and_components(self):
        sid_ckip = self._find_sid("significantly decreased CKIP-1")
        draft = {
            "paper_kind": "research",
            "contexts": [{
                "context_id": "ctx_xeno",
                "taxon": "Homo sapiens",
                "host_taxon": "Mus musculus",
                "co_taxa": ["Escherichia coli"],
                "model_system": "human_cell_line",
                "cell_line": "HeLa",
            }],
            "experiments": [{
                "experiment_id": "e01",
                "assay": "Western blot",
                "context_id": "ctx_xeno",
                "reported_n": 3,
                "reported_unit": "animal",
                "variable": {
                    "action": "other",
                    "entity": {"kind": "chemical", "label": "rutin"},
                    "components": [
                        {"action": "knockdown", "entity": {"kind": "gene", "label": "TP53", "taxon": "Homo sapiens"}},
                    ],
                },
            }],
            "claims": [{
                "subject": {"kind": "chemical", "label": "rutin"},
                "predicate": "decreases",
                # Intentionally omit entity.taxon on protein inside host_taxon context -> MUST block!
                "object": {"kind": "protein", "label": "TP53"},
                "direction": "decrease",
                "significance": "significant",
                "reported_stats": {"p_value": 0.001},
                "comparison": {"type": "two_group", "comparator": "vehicle"},
                "asserted_strength": "causal",
                "context_id": "ctx_xeno",
                "backed_by": ["e01"],
                "claim_type": "quantitative_result",
                "sentence_ids": [sid_ckip],
            }],
        }
        compiled = a4b_builder.compile_curate_draft(
            "PMC0000125", draft,
            paper_meta={
                "title": "Xenograft study", "year": 2026,
                "access_status": "open_access_reuse", "license": "CC-BY-4.0",
                "authors": ["Ada Lovelace", {"given": "Grace", "family": "Hopper", "orcid": "0000-0002-1825-0097"}],
            },
            sentences=self.sentences, paper_text=FIXTURE_TEXT, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        self.assertEqual(compiled["paper"]["authors"][0], "Ada Lovelace")
        self.assertEqual(compiled["experiments"]["contexts"][0]["co_taxa"], ["NCBITaxon:562"])
        self.assertIn("components", compiled["experiments"]["experiments"][0]["variable"])
        self.assertTrue(
            any("explicit entity.taxon is required" in x for x in compiled["blocking_issues"]),
            msg=compiled["blocking_issues"],
        )

    def test_taxon_guard_precheck_and_significance_p_value_conflict(self):
        sid_ckip = self._find_sid("significantly decreased CKIP-1")
        plant_text = "# Poplar drought study\n\n## Methods\n\nPopulus trichocarpa cuttings were grown in greenhouse.\n\n## Results\n\nDrought significantly decreased CKIP-1 transcript abundance (p = 0.23).\n"
        p_sents = a4b_digest.build_sentence_table(plant_text)
        p_sid = [s["id"] for s in p_sents if "Drought" in s["text"]][0]
        draft = {
            "contexts": [{"context_id": "ctx1", "taxon": "Homo sapiens", "model_system": "plant_whole_organism"}],
            "experiments": [{"experiment_id": "e01", "assay": "RT-qPCR", "context_id": "ctx1", "reported_n": 3, "reported_unit": "plant"}],
            "claims": [{
                "subject": {"kind": "exposure", "label": "drought"},
                "predicate": "decreases",
                "object": {"kind": "gene", "label": "CKIP-1"},
                "direction": "decrease",
                "significance": "significant",
                "reported_stats": {"p_value": 0.23},
                "comparison": {"type": "two_group", "comparator": "well-watered control"},
                "asserted_strength": "causal",
                "context_id": "ctx1",
                "backed_by": ["e01"],
                "claim_type": "quantitative_result",
                "sentence_ids": [p_sid],
            }],
        }
        compiled = a4b_builder.compile_curate_draft(
            "PMC0000126", draft,
            paper_meta={"title": "Poplar drought", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            sentences=p_sents, paper_text=plant_text, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        self.assertTrue(any("plant_whole_organism" in x for x in compiled["blocking_issues"]))
        self.assertTrue(any("conflicts with reported p_value" in x for x in compiled["blocking_issues"]))
        # Also verify semantic_warnings flags significant without test stats
        draft2 = {
            "contexts": [{"context_id": "ctx1", "taxon": "Mus musculus", "model_system": "animal_cell_line"}],
            "experiments": [{"experiment_id": "e01", "assay": "Western blot", "context_id": "ctx1", "reported_n": 3, "reported_unit": "independent_culture"}],
            "claims": [{
                "subject": {"kind": "chemical", "label": "rutin"},
                "predicate": "decreases",
                "object": {"kind": "protein", "label": "CKIP-1"},
                "direction": "decrease",
                "significance": "significant",
                "comparison": {"type": "two_group", "comparator": "vehicle"},
                "asserted_strength": "causal",
                "context_id": "ctx1",
                "backed_by": ["e01"],
                "claim_type": "qualitative_result",
                "sentence_ids": [sid_ckip],
            }],
        }
        comp2 = a4b_builder.compile_curate_draft(
            "PMC0000127", draft2,
            paper_meta={"title": "Rutin", "year": 2026, "access_status": "open_access_reuse", "license": "CC-BY-4.0"},
            sentences=self.sentences, paper_text=FIXTURE_TEXT, resolver=self.resolver,
            registry_version=self.reg_ver, contributor="testuser", agent_name="agy", model_name="test",
        )
        self.assertTrue(any("without any reported test statistic" in w for w in comp2["semantic_warnings"]))

    def test_ptm_splitting_and_stats_parsing_edge_cases(self):
        base, form = a4b_builder._extract_ptm_form("cleaved-PARP", None)
        self.assertEqual(base, "PARP")
        self.assertEqual(form["modifications"][0]["type"], "cleavage")

        base2, form2 = a4b_builder._extract_ptm_form("acetyl-p53 (Lys382)", None)
        self.assertEqual(base2, "p53")
        self.assertEqual(form2["modifications"][0], {"type": "acetylation", "residue": "K", "position": 382})

        base3, form3 = a4b_builder._extract_ptm_form("p-S6 (S235/236)", None)
        self.assertEqual(base3, "S6")
        self.assertEqual(
            form3["modifications"],
            [
                {"type": "phosphorylation", "residue": "S", "position": 235},
                {"type": "phosphorylation", "residue": "S", "position": 236},
            ],
        )

        # P-value prefixes, trailing stars, p_adjust relation preservation, and numerator/denominator non-quant
        self.assertEqual(a4b_builder._normalize_reported_stats({"p_value": "p < 0.001"}), {"p_value": {"value": 0.001, "relation": "below"}})
        self.assertEqual(a4b_builder._normalize_reported_stats({"p_value": "P = 0.02"}), {"p_value": 0.02})
        self.assertEqual(a4b_builder._normalize_reported_stats({"p_value": "<0.001***"}), {"p_value": {"value": 0.001, "relation": "below"}, "stars": 3})
        self.assertEqual(a4b_builder._normalize_reported_stats({"p_adjust": "< 0.05"}), {"p_adjust": {"value": 0.05, "relation": "below"}})
        sw: list[str] = []
        self.assertIsNone(a4b_builder._normalize_reported_stats({"stars": "*****"}, semantic_warnings=sw))
        self.assertTrue(sw)
        self.assertFalse(a4b_builder._is_quantitative_stats({"numerator": 3, "denominator": 5}))

        # Resolve grounding guards bool-as-int and out-of-range scalar IDs (no KeyError)
        gw: list[str] = []
        self.assertEqual(a4b_builder.resolve_sentence_grounding(True, self.sentences, FIXTURE_TEXT, "open_access_reuse", warnings=gw), {})
        self.assertEqual(a4b_builder.resolve_sentence_grounding(99999, self.sentences, FIXTURE_TEXT, "open_access_reuse", warnings=gw), {})
        self.assertTrue(gw)
        # Non-adjacent IDs emit warning
        gw2: list[str] = []
        a4b_builder.resolve_sentence_grounding([self.sentences[0]["id"], self.sentences[-1]["id"]], self.sentences, FIXTURE_TEXT, "open_access_reuse", warnings=gw2)
        self.assertTrue(any("not adjacent" in w for w in gw2))

    def test_strip_sentence_tags_preserves_bio_tokens_and_review_compiler_strictness(self):
        # Bio tokens must survive untouched
        self.assertEqual(
            a4b_builder._strip_sentence_tags("Phosphorylation at S473 increased (S473/T308 ratio doubled)."),
            "Phosphorylation at S473 increased (S473/T308 ratio doubled).",
        )
        self.assertEqual(
            a4b_builder._strip_sentence_tags("Treatment with S1P antagonist (S1PR1 blockade) reduced fibrosis."),
            "Treatment with S1P antagonist (S1PR1 blockade) reduced fibrosis.",
        )
        self.assertEqual(
            a4b_builder._strip_sentence_tags("Mutation at S12 abolished binding in S201 cells."),
            "Mutation at S12 abolished binding in S201 cells.",
        )
        self.assertEqual(
            a4b_builder._strip_sentence_tags("Marker (S100A8/A9 levels) was elevated (S45)."),
            "Marker (S100A8/A9 levels) was elevated.",
        )

        # skipped_figures prose must NOT suppress uncovered figures, and uncovered_tables must be flagged
        fb_no_suppress = a4b_builder.format_repair_feedback(
            0,
            {"completeness": {"uncovered_figures": [1], "uncovered_tables": [2]}},
            {"skipped_figures": [{"figure_or_table": "Figure 4", "reason": "Study workflow for cohort 1 and table 2"}], "claims": {"claims": []}},
        )
        self.assertIsNotNone(fb_no_suppress)
        self.assertIn("Main figure(s) [1]", fb_no_suppress)
        self.assertIn("Main table(s) [2]", fb_no_suppress)

        # compile_review_draft: emits experiments_sha256, rejects duplicate claim_id, overclaim on agrees, and missing data_supports
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "PMC0000199"
            pdir.mkdir(parents=True)
            (pdir / "claims.yaml").write_text("schema_version: '0.4'\npaper_id: PMC0000199\nclaims: []\n", encoding="utf-8")
            (pdir / "experiments.yaml").write_text("schema_version: '0.4'\npaper_id: PMC0000199\n", encoding="utf-8")
            sid = self._find_sid("significantly decreased CKIP-1")
            doc, probs = a4b_builder.compile_review_draft(
                pdir,
                {
                    "verdicts": [
                        {"claim_id": "PMC0000199.c01", "verdict": "agrees", "overclaim": True, "sentence_id": sid},
                        {"claim_id": "PMC0000199.c01", "verdict": "agrees", "sentence_id": sid},
                        {"claim_id": "PMC0000199.c02", "verdict": "agrees", "sentence_id": sid},
                    ]
                },
                reviewer="tester",
                reviewer_id=42,
                model_name="muse-glimmer-1.5",
                sentences=self.sentences,
                paper_text=FIXTURE_TEXT,
                claim_ids=["PMC0000199.c01", "PMC0000199.c02"],
                claims_with_data=["PMC0000199.c02"],
            )
            self.assertIn("experiments_sha256", doc)
            self.assertTrue(any("duplicate verdict" in p for p in probs))
            self.assertTrue(any("overclaim=true" in p for p in probs))
            self.assertTrue(any("data_supports is required" in p for p in probs))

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
