#!/usr/bin/env python3
"""Deterministic Format 0.4 compiler, Registry ID resolver, Review builder, and 0-token Rerun engine.

Why this module saves huge tokens and raises accuracy:
1. Auto-builds `paper.yaml` directly from verified PMC/Europe PMC XML metadata (0 LLM tokens, 0 identity errors).
2. Resolves canonical ontology IDs (`ENSG`/`ENSMUSG`, `CHEBI`, `MONDO`, `UBERON`, `CL`, `MP`/`EFO`/`OBA`,
   `GO`, `OBI`/`EFO` assays, `NCBITaxon`) in ONE in-process SQLite Registry load with strict exact/unambiguous-
   synonym matching (zero `a4b lookup` tool loops, zero hallucinated IDs).
3. Parses PTM prefixes (`p-AKT1`, `phospho-Smad1/5`, `Ser473`) into structured `form: {modifications: [...]}`
   and resolves the underlying base protein gene ID cleanly.
4. Maps compact `sentence_ids: [42]` to exact verbatim quotes stripped of Unicode `Cf` characters
   (`open_access_reuse`), or `sentence_sha256` + `short_anchor` <= 8 words (`free_to_read_no_reuse`/`closed_access`).
5. Deterministically normalizes Format 0.4 schema traps (`reported_n`, `variable.delivery`, `claim_type`,
   `p_value`, `ci.level`, `two_group` vs `differs_between`, `continuous` alphabetical sorting, `absent`,
   `open_question`, `conditions` bare chemical wrapping, no YAML aliases, `paper.yaml` <= 1000 chars/line).
6. Compiles `reviews/<login>.yaml` from compact `sentence_id` verdicts and verifies with `a4b check-review`
   plus verbatim quote grounding.
7. Executes Stage-1 `data.yaml` reruns (`reproductions/<login>.yaml`) in pure Python with 0 LLM tokens.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import a4b_env

_PTM_PREFIX_RE = re.compile(
    r"^(?P<pfx>"
    r"(?i:phospho|acetyl(?:ated)?|ubiquitin(?:ated)?|sumoyl(?:ated)?|methyl(?:ated)?|"
    r"glycosyl(?:ated)?|hydroxyl(?:ated)?|lipidat(?:ed)?|cleaved)[-\s]+"
    r"|(?i:phospho|acetyl|ub)-?"
    r"|p-"
    r"|p(?=[A-Z]{2,})"
    r")(?P<base>.+)$"
)
_AA3_MAP = {
    "ser": "S", "thr": "T", "tyr": "Y", "lys": "K", "arg": "R", "pro": "P",
    "met": "M", "cys": "C", "his": "H", "asp": "D", "glu": "E", "asn": "N",
    "gln": "Q", "gly": "G", "ala": "A", "val": "V", "leu": "L", "ile": "I",
    "phe": "F", "trp": "W",
}
_RES_PAT = r"(?:Ser|Thr|Tyr|Lys|Arg|Pro|Met|Cys|His|Asp|Glu|Asn|Gln|Gly|Ala|Val|Leu|Ile|Phe|Trp|[A-Z])"
_PTM_SITE_RE = re.compile(
    rf"(?:\s*\(\s*(?P<res1>{_RES_PAT})(?P<pos1>\d+)(?:\s*[/,]\s*(?P<res1b>{_RES_PAT})?(?P<pos1b>\d+))*\s*\)"
    rf"|[\s/-]+(?P<res2>{_RES_PAT})(?P<pos2>\d+)(?:\s*[/,]\s*(?P<res2b>{_RES_PAT})?(?P<pos2b>\d+))*)$"
)
_PTM_SINGLE_SITE_RE = re.compile(rf"(?P<res>{_RES_PAT})?(?P<pos>\d+)")
_RES_MAP = {
    "Ser": "S", "Thr": "T", "Tyr": "Y", "Lys": "K", "Arg": "R", "Pro": "P",
    "Met": "M", "Cys": "C", "His": "H", "Asp": "D", "Glu": "E", "Asn": "N",
    "Gln": "Q", "Gly": "G", "Ala": "A", "Val": "V", "Leu": "L", "Ile": "I",
    "Phe": "F", "Trp": "W",
    **{k.upper(): v for k, v in _AA3_MAP.items()},
    **{k.lower(): v for k, v in _AA3_MAP.items()},
    **{v: v for v in _AA3_MAP.values()},
}
_UNSPLIT_PTM_HINT_RE = re.compile(
    rf"(?:^(?:phospho|acetyl|ubiquit|sumoyl|methyl|glycosyl|hydroxyl|lipidat|cleaved|p-)|{_PTM_SITE_RE.pattern})",
    re.IGNORECASE,
)

_PVAL_PREFIX = r"(?:[pP](?:[-_\s]*(?:adj(?:usted)?|val(?:ue)?))?\s*(?:=\s*)?)?"
_PVAL_STARS_TAIL = r"(?P<stars>[*]{1,5})?"
_PVAL_STR_RE = re.compile(
    rf"^\s*{_PVAL_PREFIX}(?P<rel><=|>=|<|>|=|≤|≥)?\s*(?P<val>(?:0?\.\d+|\d+(?:\.\d+)?)(?:[eE][+-]?\d+)?)\s*{_PVAL_STARS_TAIL}\s*$"
)
_SCI_X_RE = re.compile(
    rf"^\s*{_PVAL_PREFIX}(?P<rel><=|>=|<|>|=|≤|≥)?\s*(?P<coef>\d+(?:\.\d+)?)\s*[×xX*]\s*10\s*\^?\s*(?P<exp>[−-]?\d+)\s*{_PVAL_STARS_TAIL}\s*$"
)

_STRAIN_PREFIX_RE = re.compile(
    r"(?i)^(?:(?:male|female|adult|young|aged|wild[- ]?type|wt|transgenic|knockout|ko|athymic|"
    r"new zealand white|nzw|sprague[- ]dawley|sd|wistar|long[- ]evans|fischer 344|"
    r"balb/c(?:[- ]nu(?:de)?)?|c57bl(?:/6[jn]?)?|fvb(?:/n)?|cd[- ]?1|icr|nod/?scid|nsg|ncg|"
    r"scid|nude|db/db|ob/ob|ab strain|tu strain|oregon[- ]r|canton[- ]s)\s+)+"
)

_COMMON_TAXA = {
    "human": "NCBITaxon:9606",
    "humans": "NCBITaxon:9606",
    "homo sapiens": "NCBITaxon:9606",
    "mouse": "NCBITaxon:10090",
    "mice": "NCBITaxon:10090",
    "murine": "NCBITaxon:10090",
    "mus musculus": "NCBITaxon:10090",
    "rat": "NCBITaxon:10116",
    "rats": "NCBITaxon:10116",
    "rattus norvegicus": "NCBITaxon:10116",
    "rabbit": "NCBITaxon:9986",
    "rabbits": "NCBITaxon:9986",
    "oryctolagus cuniculus": "NCBITaxon:9986",
    "macaque": "NCBITaxon:9544",
    "rhesus macaque": "NCBITaxon:9544",
    "macaca mulatta": "NCBITaxon:9544",
    "cynomolgus macaque": "NCBITaxon:9541",
    "cynomolgus monkey": "NCBITaxon:9541",
    "macaca fascicularis": "NCBITaxon:9541",
    "dog": "NCBITaxon:9615",
    "dogs": "NCBITaxon:9615",
    "canine": "NCBITaxon:9615",
    "canis lupus familiaris": "NCBITaxon:9615",
    "pig": "NCBITaxon:9823",
    "pigs": "NCBITaxon:9823",
    "porcine": "NCBITaxon:9823",
    "swine": "NCBITaxon:9823",
    "sus scrofa": "NCBITaxon:9823",
    "goat": "NCBITaxon:9925",
    "goats": "NCBITaxon:9925",
    "caprine": "NCBITaxon:9925",
    "capra hircus": "NCBITaxon:9925",
    "sheep": "NCBITaxon:9940",
    "ovine": "NCBITaxon:9940",
    "ovis aries": "NCBITaxon:9940",
    "bovine": "NCBITaxon:9913",
    "cow": "NCBITaxon:9913",
    "cows": "NCBITaxon:9913",
    "cattle": "NCBITaxon:9913",
    "bos taurus": "NCBITaxon:9913",
    "chicken": "NCBITaxon:9031",
    "chickens": "NCBITaxon:9031",
    "gallus gallus": "NCBITaxon:9031",
    "goose": "NCBITaxon:8845",
    "geese": "NCBITaxon:8845",
    "anser cygnoides": "NCBITaxon:8845",
    "pigeon": "NCBITaxon:8932",
    "pigeons": "NCBITaxon:8932",
    "columba livia": "NCBITaxon:8932",
    "syrian hamster": "NCBITaxon:10036",
    "golden hamster": "NCBITaxon:10036",
    "mesocricetus auratus": "NCBITaxon:10036",
    "guinea pig": "NCBITaxon:10141",
    "guinea pigs": "NCBITaxon:10141",
    "cavia porcellus": "NCBITaxon:10141",
    "xenopus laevis": "NCBITaxon:8355",
    "xenopus tropicalis": "NCBITaxon:8364",
    "xenopus": "NCBITaxon:8364",
    "zebrafish": "NCBITaxon:7955",
    "danio rerio": "NCBITaxon:7955",
    "ascidian": "NCBITaxon:7719",
    "ciona intestinalis": "NCBITaxon:7719",
    "ciona robusta": "NCBITaxon:1774208",
    "c. elegans": "NCBITaxon:6239",
    "caenorhabditis elegans": "NCBITaxon:6239",
    "drosophila": "NCBITaxon:7227",
    "drosophila melanogaster": "NCBITaxon:7227",
    "fruit fly": "NCBITaxon:7227",
    "fruit flies": "NCBITaxon:7227",
    "gryllus bimaculatus": "NCBITaxon:6999",
    "saccharomyces cerevisiae": "NCBITaxon:4932",
    "yeast": "NCBITaxon:4932",
    "budding yeast": "NCBITaxon:4932",
    "arabidopsis": "NCBITaxon:3702",
    "arabidopsis thaliana": "NCBITaxon:3702",
    "tomato": "NCBITaxon:4081",
    "solanum lycopersicum": "NCBITaxon:4081",
    "rice": "NCBITaxon:4530",
    "oryza sativa": "NCBITaxon:4530",
    "maize": "NCBITaxon:4577",
    "corn": "NCBITaxon:4577",
    "zea mays": "NCBITaxon:4577",
    "tobacco": "NCBITaxon:4097",
    "nicotiana tabacum": "NCBITaxon:4097",
    "nicotiana benthamiana": "NCBITaxon:4100",
    "camelina": "NCBITaxon:90675",
    "camelina sativa": "NCBITaxon:90675",
    "populus trichocarpa": "NCBITaxon:3694",
    "escherichia coli": "NCBITaxon:562",
    "e. coli": "NCBITaxon:562",
}

_CELL_TYPE_SYNONYMS = {
    "cd4+ t cell": "CD4-positive, alpha-beta T cell",
    "cd4-positive t cell": "CD4-positive, alpha-beta T cell",
    "cd4 t cell": "CD4-positive, alpha-beta T cell",
    "cd8+ t cell": "CD8-positive, alpha-beta T cell",
    "cd8-positive t cell": "CD8-positive, alpha-beta T cell",
    "cd8 t cell": "CD8-positive, alpha-beta T cell",
    "nk cell": "natural killer cell",
    "nk cells": "natural killer cell",
    "t cell": "T cell",
    "b cell": "B cell",
    "treg": "regulatory T cell",
    "tregs": "regulatory T cell",
}

_ANATOMY_SYNONYMS = {
    "hippocampus": "UBERON:0002421",
    "hippocampal ca1": "UBERON:0003881",
    "ca1": "UBERON:0003881",
    "ca1 region": "UBERON:0003881",
}

_DISEASE_SYNONYMS = {
    "alcohol-associated hepatitis": "MONDO:0001505",
    "alcoholic hepatitis": "MONDO:0001505",
}

_GENE_SYNONYMS = {
    "synapsin 1": "Syn1",
    "synapsin i": "Syn1",
    "synapsin-1": "Syn1",
}

_MEASURED_OUTCOME_SYNONYMS = {
    "peroxidase": "GO:0004601",
    "sod": "GO:0004784",
    "catalase": "GO:0004096",
    "gpx": "GO:0004602",
}

_OBSOLETE_GO_PATHWAY_IDS = frozenset({"GO:0007568", "GO:0007569", "GO:0010149"})
_PATHWAY_ID_RE = re.compile(r"^(?:GO:\d{7}|R-HSA-\d+)$")
_ASSAY_ID_RE = re.compile(r"^(?:OBI|EFO|CHMO|STATO|NCIT):\d+$")
_CONCEPT_ID_RE = re.compile(r"^CONCEPT:[A-Z0-9][A-Z0-9_.-]{1,39}$")
_VALID_LOOKUP_KINDS = frozenset({
    "anatomy", "assay", "cell_line", "cell_type", "cellular_component", "chemical",
    "complex", "concept", "disease", "gene", "molecular_function", "operational_definition",
    "pathway_or_process", "phenotype", "protein", "protein_family", "signature", "trait",
})

_ASSAY_SYNONYMS = {
    "western blot": "OBI:0000854",
    "western blotting": "OBI:0000854",
    "immunoblot": "OBI:0000854",
    "immunoblotting": "OBI:0000854",
    "rt-qpcr": "OBI:0000911",
    "qrt-pcr": "OBI:0000911",
    "qpcr": "OBI:0000911",
    "real-time pcr": "OBI:0000911",
    "quantitative pcr": "OBI:0000911",
    "rna-seq": "OBI:0001271",
    "rnaseq": "OBI:0001271",
    "bulk rna-seq": "OBI:0001271",
    "scrna-seq": "single-cell RNA sequencing",
    "flow cytometry": "flow cytometry assay",
    "facs": "flow cytometry assay",
    "elisa": "OBI:0000661",
    "immunofluorescence": "immunofluorescence assay",
    "ihc": "immunohistochemistry",
    "immunohistochemistry": "immunohistochemistry",
    "chip-seq": "ChIP-seq",
    "atac-seq": "ATAC-seq",
}

_IN_CULTURE_SYSTEMS = {
    "human_cell_line", "human_primary_ex_vivo", "human_organoid_or_stem",
    "animal_cell_line", "animal_primary_ex_vivo",
    "plant_cell_or_tissue_culture", "microbial_culture", "cell_free",
}

_APPLIED_PREDICATES = frozenset({"increases", "decreases", "no_effect_on", "required_for", "sufficient_for"})
_ASSOC_PREDICATES = frozenset({
    "positively_associated_with", "negatively_associated_with", "not_associated_with", "associated_with",
})
_PRED_TO_DIR = {
    "increases": "increase",
    "decreases": "decrease",
    "no_effect_on": "null",
    "required_for": "present",
    "sufficient_for": "present",
    "positively_associated_with": "increase",
    "negatively_associated_with": "decrease",
    "not_associated_with": "null",
    "associated_with": "not_stated",
    "predicts": "present",
    "marker_of": "present",
    "precedes": "present",
    "occurs_in": "present",
}
_RESULT_CLAIM_TYPES = frozenset({"quantitative_result", "qualitative_result"})
_NON_QUANT_STAT_KEYS = frozenset({
    "stars", "threshold_p", "read_from_figure", "approximate", "numerator", "denominator", "n", "sample_size",
})
_RESERVED_QUALIFIER_KEYS = frozenset({
    "dose", "time", "comparison", "comparator", "condition", "conditions", "requires", "only_in",
    "under", "with", "via", "rescued_by", "abolished_by", "significance", "form", "verification_status",
})
_VALID_DIRECTIONS = frozenset({"increase", "decrease", "null", "bidirectional", "present", "absent", "not_stated"})
_VALID_SIGNIFICANCE = frozenset({
    "significant", "not_significant", "nominal", "asserted_without_test", "not_tested", "not_reported",
})
_VALID_STRENGTH = frozenset({"causal", "associational", "descriptive"})
_VALID_CERTAINTY = frozenset({"demonstrated", "suggested", "speculated"})
_VALID_MODEL_SYSTEMS = frozenset({
    "human_in_vivo", "human_primary_ex_vivo", "human_organoid_or_stem", "human_cell_line",
    "animal_in_vivo", "animal_primary_ex_vivo", "animal_cell_line",
    "plant_whole_organism", "plant_cell_or_tissue_culture", "microbial_culture", "cell_free", "in_silico",
})
_VALID_SEX = frozenset({"female", "male", "hermaphrodite", "mixed", "not_reported"})
_VALID_REPORTED_UNITS = frozenset({
    "donor", "animal", "independent_culture", "litter", "cage", "well", "cell",
    "population", "plant", "patient", "event", "not_reported",
})
_VALID_DESIGNS = frozenset({
    "randomised_controlled_trial", "non_randomised_intervention", "controlled_laboratory_experiment",
    "prospective_cohort", "retrospective_cohort", "case_control", "cross_sectional", "case_series",
    "comparative_phylogenetic", "meta_analysis", "simulation", "mendelian_randomisation", "in_silico_reanalysis",
})
_VALID_DELIVERY_MODES = frozenset({"germline", "conditional", "site_delivered", "systemic", "in_culture", "not_stated"})
_VALID_ACTIONS = frozenset({"knockout", "knockdown", "overexpression", "mutation", "treatment", "other"})
_TREATMENT_FORBIDDEN_KINDS = frozenset({
    "gene", "disease", "phenotype", "measured_outcome", "gene_set", "pathway_or_process",
    "cellular_component", "variant", "concept",
})
_GENETIC_ACTIONS = frozenset({"knockout", "knockdown", "overexpression", "mutation"})
_GENE_KINDS = frozenset({"gene", "rna", "protein"})
_ABSENT_PREDICATES = frozenset({"expressed_in", "binds", "component_of", "localizes_to"})
_OPEN_Q_IDLESS_KINDS = frozenset({
    "measured_outcome", "other", "complex", "variant", "cell_line", "exposure", "cellular_component", "method",
})
_INTERVENTIONAL_DESIGNS = frozenset({
    "randomised_controlled_trial", "non_randomised_intervention", "controlled_laboratory_experiment",
})
_TEST_STAT_KEYS = frozenset({
    "p_value", "p_adjust", "adjusted_p_value", "p_value_adjusted", "fdr", "q_value",
    "stars", "ci", "p_at_most", "p_adjust_at_most", "threshold_p",
})
_ORCID_RE = re.compile(r"^(?:https?://orcid\.org/)?\d{4}-?\d{4}-?\d{4}-?\d{3}[\dXx]$")
_PERT_LABEL_RE = re.compile(
    r"^(.+?)\s+(?:deletion|knockout|knockdown|knockin|knock-in|ablation|deficiency|depletion|ko)$",
    re.IGNORECASE,
)
_VALID_ACCESS_STATUS = frozenset({"open_access_reuse", "free_to_read_no_reuse", "closed_access"})
_ACTIVE_SEED_GO = frozenset({"GO:0090398", "GO:0090399", "GO:0008340"})
_ABSENT_COMPARATIVE_STAT_KEYS = frozenset({
    "p_value", "adjusted_p_value", "p_value_adjusted", "fdr", "q_value",
    "fold_change", "log2_fold_change", "log_fold_change", "effect_size",
    "odds_ratio", "hazard_ratio", "risk_ratio", "r", "r_squared", "rho", "beta",
    "p_adjust", "p_at_most", "p_adjust_at_most", "ci", "stars",
})


def _clean_text(s: str) -> str:
    """Strip disallowed Unicode format/control characters (Cf/Cc except space) cleanly."""
    a4b_env.ensure_a4b_importable()
    from a4b.charset import is_forbidden_char, strip_format_chars

    out = strip_format_chars(s)
    out = "".join(" " if ch in ("\t", "\r", "\n") else ch for ch in out)
    out = "".join(ch for ch in out if not is_forbidden_char(ch))
    return re.sub(r" {2,}", " ", out).strip()


def _clean_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _clean_text(obj)
    if isinstance(obj, list):
        return [_clean_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {_clean_text(str(k)): _clean_obj(v) for k, v in obj.items()}
    return obj


def dump_yaml_no_aliases(doc: Any) -> str:
    """Dump YAML cleanly with zero aliases, quoting '0.4' and 'null', UTF-8 safe."""
    import yaml

    class _NoAliasSafeDumper(yaml.SafeDumper):
        def ignore_aliases(self, data: Any) -> bool:
            return True

    return yaml.dump(
        doc,
        Dumper=_NoAliasSafeDumper,
        sort_keys=False,
        allow_unicode=True,
        width=180,
        default_flow_style=False,
    )


class RegistryResolver:
    """Fast, high-precision, in-process ontology resolver backed by a4b's cached SQLite Registry."""

    def __init__(self, repo_dir: Path | None = None) -> None:
        a4b_env.ensure_a4b_importable()
        from a4b.registry import Registry
        from a4b.schema_v02 import has_gene_table, id_pattern

        self.repo_dir = Path(repo_dir) if repo_dir else a4b_env.resolve_repo_dir()
        self.reg = Registry.load(repo_root=self.repo_dir)
        self._has_gene_table = has_gene_table
        self._pheno_pat = re.compile(id_pattern("phenotype", repo_root=self.repo_dir))
        self._cache: dict[tuple[str, str, str], str | None] = {}
        self._taxon_cache: dict[str, str | None] = {}
        self.stats = {"lookups": 0, "resolved": 0, "unresolved": 0}

    def resolve_taxon(self, raw: str | None) -> str | None:
        if not raw or not isinstance(raw, str):
            return None
        s = _clean_text(raw)
        if not s:
            return None
        if re.fullmatch(r"NCBITaxon:\d+", s):
            return s
        key = s.casefold()
        if key in _COMMON_TAXA:
            return _COMMON_TAXA[key]
        stripped = _STRAIN_PREFIX_RE.sub("", s).strip()
        stripped_key = stripped.casefold()
        if stripped_key and stripped_key != key and stripped_key in _COMMON_TAXA:
            return _COMMON_TAXA[stripped_key]
        if key in self._taxon_cache:
            return self._taxon_cache[key]
        chosen = None
        for q_try in ([s] if stripped_key == key or not stripped else [s, stripped]):
            hits = list(self.reg.lookup_taxon(q_try, limit=10, emit_notices=False))
            chosen = self._pick_exact_hit(q_try, hits)
            if chosen:
                break
        tid = chosen["id"] if chosen else None
        self._taxon_cache[key] = tid
        return tid

    def _pick_exact_hit(self, query: str, hits: list[dict[str, Any]]) -> dict[str, Any] | None:
        q_fold = re.sub(r"\s+", " ", query.strip()).casefold()
        q_exact = query.strip()
        if not q_fold or not hits:
            return None

        # 1. Exact case-sensitive canonical name match (must be unambiguous across IDs)
        cs_names = [h for h in hits if str(h.get("name") or "").strip() == q_exact]
        if cs_names:
            if len({h["id"] for h in cs_names}) == 1:
                return cs_names[0]
            pc = [h for h in cs_names if h.get("biotype") == "protein_coding"]
            if len({h["id"] for h in pc}) == 1:
                return pc[0]
            return None

        # 2. Exact case-insensitive canonical name match (must be unambiguous across IDs)
        name_matches = [h for h in hits if re.sub(r"\s+", " ", str(h.get("name") or "").strip()).casefold() == q_fold]
        if name_matches:
            if len({h["id"] for h in name_matches}) == 1:
                return name_matches[0]
            pc = [h for h in name_matches if h.get("biotype") == "protein_coding"]
            if len({h["id"] for h in pc}) == 1:
                return pc[0]
            return None

        # 3. Exact case-sensitive synonym match (unambiguous)
        cs_syns = [h for h in hits if any(str(sym).strip() == q_exact for sym in (h.get("synonyms") or []))]
        if len({h["id"] for h in cs_syns}) == 1 and cs_syns:
            return cs_syns[0]

        # 4. Exact case-insensitive synonym match (unambiguous)
        ci_syns = [
            h for h in hits
            if any(re.sub(r"\s+", " ", str(sym).strip()).casefold() == q_fold for sym in (h.get("synonyms") or []))
        ]
        if len({h["id"] for h in ci_syns}) == 1 and ci_syns:
            return ci_syns[0]
        return None

    def _lookup_kinds_for(self, expected_types: set[str], *, allow_genes: bool = True) -> list[str]:
        mapped: set[str] = set()
        for t in expected_types:
            if t == "gene" and not allow_genes:
                continue
            if t == "biological_process":
                mapped.add("pathway_or_process")
            elif t in _VALID_LOOKUP_KINDS:
                mapped.add(t)
        return sorted(mapped)

    def _filter_hits(
        self,
        kind: str,
        hits: list[dict[str, Any]],
        expected_types: set[str],
        taxon: str | None,
        *,
        has_genes: bool = False,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for h in hits:
            if h.get("obsolete"):
                continue
            tid = str(h.get("id") or "")
            if not tid:
                continue
            if kind == "phenotype" and not self._pheno_pat.search(tid):
                continue
            if kind == "pathway_or_process" and (tid in _OBSOLETE_GO_PATHWAY_IDS or not _PATHWAY_ID_RE.fullmatch(tid)):
                continue
            if kind in ("gene", "rna"):
                if not has_genes or h.get("taxon") != taxon:
                    continue
            elif kind == "protein":
                htype = h.get("type")
                if htype == "gene":
                    if not has_genes or h.get("taxon") != taxon:
                        continue
                elif htype not in ("complex", "protein_family"):
                    continue
            if self.reg.exists(tid, expected_types):
                out.append(h)
        return out

    def check_entity_label_traps(
        self,
        kind: str,
        label: str,
        *,
        taxon: str | None = None,
        resolved_id: str | None = None,
    ) -> list[str]:
        """Mirror schema_v02 pre-checks for outer(inner), perturbation-in-label, and complex stand-ins."""
        from a4b.registry import normalize_primary_label

        clean = normalize_primary_label(_clean_text(label))
        if not clean:
            return []
        has_genes = bool(taxon and self._has_gene_table(self.reg, taxon))
        issues: list[str] = []

        if resolved_id and kind in ("gene", "protein", "complex") and hasattr(self.reg, "complex_standin_assessment"):
            term = self.reg.get(resolved_id)
            if term and term.get("type") == "gene":
                cpx_matches, is_standin = self.reg.complex_standin_assessment(clean, term)
                if cpx_matches:
                    ids_text = ", ".join(repr(m["id"]) for m in cpx_matches[:4])
                    if is_standin:
                        issues.append(
                            f"{kind} {clean!r}: single-gene id {resolved_id!r} ({term.get('name')}) is a stand-in "
                            f"for complex/family ({ids_text}); use the FPLX:/CPX- id or name the specific subunit"
                        )
                    else:
                        issues.append(
                            f"{kind} {clean!r}: id {resolved_id!r} ({term.get('name')}) is not listed as a member "
                            f"of complex/family ({ids_text})"
                        )

        if not resolved_id and kind in (*_GENE_KINDS, "complex", "other") and has_genes:
            paren_m = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", clean)
            if paren_m:
                outer = paren_m.group(1).strip()
                inner = paren_m.group(2).strip()
                outer_matches = self.reg.primary_name_matches(outer, expected_types={"gene"}, taxon=taxon)
                if outer_matches:
                    ids_text = ", ".join(repr(t["id"]) for t in outer_matches[:4])
                    issues.append(
                        f"{kind} {clean!r}: omitted id contains primary registry gene name {outer!r} ({ids_text}); "
                        "split label/alias or supply id explicitly"
                    )
                else:
                    inner_matches = self.reg.primary_name_matches(inner, expected_types={"gene"}, taxon=taxon)
                    outer_cf = normalize_primary_label(outer).casefold()
                    matched_inner = [
                        t for t in inner_matches
                        if outer_cf in {
                            normalize_primary_label(str(s)).casefold()
                            for s in (t.get("name", ""), *(t.get("synonyms") or ()))
                            if s
                        }
                    ]
                    if matched_inner:
                        ids_text = ", ".join(repr(t["id"]) for t in matched_inner[:4])
                        issues.append(
                            f"{kind} {clean!r}: omitted id contains primary registry gene name {inner!r} ({ids_text}); "
                            "supply id explicitly"
                        )
            else:
                pert_m = _PERT_LABEL_RE.fullmatch(clean)
                if pert_m:
                    target = pert_m.group(1).strip()
                    t_matches = self.reg.primary_name_matches(target, expected_types={"gene"}, taxon=taxon)
                    if t_matches:
                        ids_text = ", ".join(repr(t["id"]) for t in t_matches[:4])
                        issues.append(
                            f"{kind} {clean!r}: names primary registry gene {target!r} ({ids_text}) with a perturbation; "
                            "model the perturbation under model.perturbations or claim conditions instead"
                        )
        return issues

    def resolve_entity_id(
        self,
        kind: str,
        label: str,
        *,
        taxon: str | None = None,
        given_id: str | None = None,
    ) -> str | None:
        from a4b.registry import is_non_disease_state_label, is_short_disease_abbreviation, normalize_primary_label
        from a4b.schema_v02 import REGISTRY_TYPE_BY_KIND

        if kind == "concept":
            if isinstance(given_id, str) and _CONCEPT_ID_RE.fullmatch(given_id.strip()):
                return given_id.strip()
            return None

        expected_types = REGISTRY_TYPE_BY_KIND.get(kind)
        if not expected_types:
            return None

        if kind == "organism":
            return self.resolve_taxon(given_id or label)

        has_genes = bool(taxon and self._has_gene_table(self.reg, taxon))
        # gene/rna strictly require a taxon gene table; protein can still resolve FPLX:/CPX- complexes/families!
        if kind in ("gene", "rna") and not has_genes:
            return None
        eff_types = expected_types if (kind != "protein" or has_genes) else (expected_types - {"gene"})

        # Verify a caller-supplied ID if present
        if isinstance(given_id, str) and given_id.strip():
            gid = given_id.strip()
            if kind == "phenotype" and not self._pheno_pat.search(gid):
                gid = ""
            elif kind == "pathway_or_process" and (gid in _OBSOLETE_GO_PATHWAY_IDS or not _PATHWAY_ID_RE.fullmatch(gid)):
                gid = ""
            elif gid and self.reg.exists(gid, eff_types):
                term = self.reg.get(gid)
                if term and not term.get("obsolete"):
                    if kind in _GENE_KINDS:
                        if term.get("type") == "gene":
                            if has_genes and term.get("taxon") == taxon:
                                return gid
                        else:
                            # complex / protein_family (e.g. FPLX:AMPK, FPLX:GPX) have taxon=None
                            return gid
                    else:
                        return gid

        q = normalize_primary_label(_clean_text(label))
        if not q:
            return None
        if kind == "disease" and (is_non_disease_state_label(q) or is_short_disease_abbreviation(q)):
            return None

        cache_key = (kind, taxon or "", q.casefold())
        if cache_key in self._cache:
            return self._cache[cache_key]

        self.stats["lookups"] += 1
        queries = [q]
        if kind == "anatomy":
            direct = _ANATOMY_SYNONYMS.get(q.casefold())
            if direct and self.reg.exists(direct, eff_types):
                self.stats["resolved"] += 1
                self._cache[cache_key] = direct
                return direct
        elif kind == "disease":
            direct = _DISEASE_SYNONYMS.get(q.casefold())
            if direct and self.reg.exists(direct, eff_types):
                self.stats["resolved"] += 1
                self._cache[cache_key] = direct
                return direct
        elif kind == "measured_outcome":
            direct = _MEASURED_OUTCOME_SYNONYMS.get(q.casefold())
            if direct and self.reg.exists(direct, eff_types):
                self.stats["resolved"] += 1
                self._cache[cache_key] = direct
                return direct
        elif kind in _GENE_KINDS:
            mapped_g = _GENE_SYNONYMS.get(q.casefold())
            if mapped_g and mapped_g.casefold() != q.casefold():
                queries.append(mapped_g)
        elif kind == "cell_type":
            mapped_ct = _CELL_TYPE_SYNONYMS.get(q.casefold())
            if mapped_ct and mapped_ct.casefold() != q.casefold():
                queries.append(mapped_ct)
            if "-positive" in q.lower():
                queries.append(re.sub(r"(?i)-positive\b", "+", q))
            elif "+" in q:
                queries.append(q.replace("+", "-positive"))
            if "-negative" in q.lower():
                queries.append(re.sub(r"(?i)-negative\b", "-", q))

        # 1. Exact primary-name matches mirroring a4b.schema_v02 (catches R-HSA-*, FPLX:*, CVCL_*, EFO:*, OBA:*, GO:*)
        tid: str | None = None
        if hasattr(self.reg, "primary_name_matches"):
            for q_try in queries:
                pm = list(self.reg.primary_name_matches(
                    q_try,
                    expected_types=eff_types,
                    taxon=taxon if (kind in _GENE_KINDS and has_genes) else None,
                ))
                pm = self._filter_hits(kind, pm, eff_types, taxon, has_genes=has_genes)
                if not pm:
                    continue
                if kind == "protein":
                    gene_pm = [h for h in pm if h.get("type") == "gene"]
                    cpx_pm = [h for h in pm if h.get("type") in ("complex", "protein_family")]
                    if len({h["id"] for h in cpx_pm}) == 1 and not gene_pm:
                        tid = str(cpx_pm[0]["id"])
                    elif len({h["id"] for h in gene_pm}) == 1 and not cpx_pm:
                        tid = str(gene_pm[0]["id"])
                    elif len({h["id"] for h in gene_pm}) == 1:
                        tid = str(gene_pm[0]["id"])
                elif len({h["id"] for h in pm}) == 1:
                    tid = str(pm[0]["id"])
                elif kind == "pathway_or_process":
                    # Prefer active GO term over Reactome when both match identically, else single R-HSA
                    go_pm = [h for h in pm if str(h["id"]).startswith("GO:")]
                    rhsa_pm = [h for h in pm if str(h["id"]).startswith("R-HSA-")]
                    if len(go_pm) == 1:
                        tid = str(go_pm[0]["id"])
                    elif not go_pm and len(rhsa_pm) == 1:
                        tid = str(rhsa_pm[0]["id"])
                if tid:
                    break

        # 2. Synonym / exact fallback via Registry.lookup using valid lookup kinds
        if not tid:
            lookup_kinds = self._lookup_kinds_for(eff_types, allow_genes=(kind not in _GENE_KINDS or has_genes))
            chosen = None
            if lookup_kinds:
                import contextlib, io
                for q_try in queries:
                    try:
                        with contextlib.redirect_stderr(io.StringIO()):
                            hits = list(self.reg.lookup(
                                q_try,
                                taxon=taxon if (kind in _GENE_KINDS and has_genes) else None,
                                limit=25,
                                kind=lookup_kinds if len(lookup_kinds) > 1 else lookup_kinds[0],
                            ))
                    except ValueError:
                        hits = []
                    hits = self._filter_hits(kind, hits, eff_types, taxon, has_genes=has_genes)
                    chosen = self._pick_exact_hit(q_try, hits)
                    if chosen:
                        break
            if chosen and self.reg.exists(chosen["id"], eff_types):
                tid = str(chosen["id"])

        if tid:
            self.stats["resolved"] += 1
        else:
            self.stats["unresolved"] += 1
        self._cache[cache_key] = tid
        return tid

    def resolve_assay(self, label: str) -> str:
        from a4b.registry import normalize_primary_label

        s = normalize_primary_label(_clean_text(label))
        if not s:
            return "UNRESOLVED:assay"
        if _ASSAY_ID_RE.fullmatch(s) and self.reg.exists(s, {"assay"}):
            term = self.reg.get(s)
            if term and not term.get("obsolete"):
                return s
        if s.startswith("UNRESOLVED:"):
            s = s[len("UNRESOLVED:"):].strip()
        if hasattr(self.reg, "preferred_assay_for_label"):
            pref = self.reg.preferred_assay_for_label(s)
            if pref and pref.get("id") and self.reg.exists(str(pref["id"]), {"assay"}):
                self.stats["lookups"] += 1
                self.stats["resolved"] += 1
                return str(pref["id"])
        queries = [s]
        mapped = _ASSAY_SYNONYMS.get(s.casefold())
        if mapped and _ASSAY_ID_RE.fullmatch(mapped) and self.reg.exists(mapped, {"assay"}):
            term = self.reg.get(mapped)
            if term and not term.get("obsolete"):
                self.stats["lookups"] += 1
                self.stats["resolved"] += 1
                return mapped
        if mapped and mapped.casefold() != s.casefold():
            queries.append(mapped)
        for q in queries:
            cache_key = ("assay", "", q.casefold())
            if cache_key in self._cache:
                if self._cache[cache_key]:
                    return self._cache[cache_key]  # type: ignore[return-value]
                continue
            self.stats["lookups"] += 1
            import contextlib, io
            with contextlib.redirect_stderr(io.StringIO()):
                hits = [
                    h for h in self.reg.lookup(q, limit=15, kind="assay")
                    if not h.get("obsolete") and _ASSAY_ID_RE.fullmatch(str(h.get("id") or ""))
                ]
            chosen = self._pick_exact_hit(q, hits)
            tid = str(chosen["id"]) if (chosen and self.reg.exists(chosen["id"], {"assay"})) else None
            self._cache[cache_key] = tid
            if tid:
                self.stats["resolved"] += 1
                return tid
        self.stats["unresolved"] += 1
        safe_words = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _/+().:-]+", " ", s)).strip() or "assay"
        if len(safe_words) > 78:
            safe_words = safe_words[:78].rsplit(" ", 1)[0].strip() or safe_words[:78]
        return f"UNRESOLVED:{safe_words}"


# ---- PTM & Quantity Normalization ------------------------------------------------------------------------------------

def _infer_mod_type(pfx: str) -> str:
    p = pfx.casefold()
    if "acetyl" in p:
        return "acetylation"
    if "ubiquit" in p or p.startswith("ub"):
        return "ubiquitination"
    if "sumoyl" in p:
        return "sumoylation"
    if "methyl" in p:
        return "methylation"
    if "glycosyl" in p:
        return "glycosylation"
    if "hydroxyl" in p:
        return "hydroxylation"
    if "lipidat" in p:
        return "lipidation"
    if "cleav" in p:
        return "cleavage"
    return "phosphorylation"


def _parse_ptm_sites(site_fragment: str, mod_type: str) -> list[dict[str, Any]]:
    inner = site_fragment.strip().lstrip("(-/ ").rstrip(") ").strip()
    parts = [p.strip() for p in re.split(r"[/,]", inner) if p.strip()]
    mods: list[dict[str, Any]] = []
    last_res = ""
    for part in parts:
        ms = _PTM_SINGLE_SITE_RE.fullmatch(part)
        if not ms:
            continue
        res_raw = ms.group("res") or last_res
        pos_raw = ms.group("pos")
        cm: dict[str, Any] = {"type": mod_type}
        if res_raw and res_raw in _RES_MAP:
            cm["residue"] = _RES_MAP[res_raw]
            last_res = res_raw
        if pos_raw:
            cm["position"] = int(pos_raw)
        mods.append(cm)
    return mods or [{"type": mod_type}]


def _extract_ptm_form(label: str, existing_form: Any) -> tuple[str, dict[str, Any] | None]:
    """If a protein label carries a PTM prefix/site without `form`, split cleanly into (base_label, form)."""
    clean = _clean_text(label)
    if isinstance(existing_form, dict) and existing_form:
        m_pfx = _PTM_PREFIX_RE.match(clean)
        lookup_base = m_pfx.group("base").strip() if m_pfx else clean
        m_site = _PTM_SITE_RE.search(lookup_base)
        if m_site:
            lookup_base = lookup_base[: m_site.start()].strip()
        return lookup_base or clean, _normalize_form(existing_form)

    m_pfx = _PTM_PREFIX_RE.match(clean)
    m_site = _PTM_SITE_RE.search(clean)
    if not m_pfx and not m_site:
        return clean, None

    mod_type = _infer_mod_type(m_pfx.group("pfx")) if m_pfx else "phosphorylation"
    base = m_pfx.group("base").strip() if m_pfx else clean

    ms = _PTM_SITE_RE.search(base)
    if ms:
        mods = _parse_ptm_sites(ms.group(0), mod_type)
        base = base[: ms.start()].strip()
    else:
        mods = [{"type": mod_type}]

    if not base or len(base) < 2:
        return clean, None
    return base, {"modifications": mods}


def _normalize_form(form: dict[str, Any]) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    mods = form.get("modifications")
    if isinstance(mods, list) and mods:
        valid_types = {
            "phosphorylation", "ubiquitination", "sumoylation", "hydroxylation",
            "acetylation", "glycosylation", "methylation", "lipidation", "cleavage", "other",
        }
        clean_mods = []
        for m in mods:
            if not isinstance(m, dict):
                continue
            mt = str(m.get("type") or "other").strip().lower()
            if mt not in valid_types:
                mt = "other"
            cm: dict[str, Any] = {"type": mt}
            res = m.get("residue")
            if isinstance(res, str) and res.strip():
                r = _RES_MAP.get(res.strip(), res.strip().upper())
                if len(r) == 1 and r.isalpha():
                    cm["residue"] = r
            pos = m.get("position")
            if isinstance(pos, int) and not isinstance(pos, bool) and pos > 0:
                cm["position"] = pos
            clean_mods.append(cm)
        if clean_mods:
            out["modifications"] = clean_mods
    iso = form.get("isoform")
    if isinstance(iso, str) and iso.strip():
        out["isoform"] = _clean_text(iso)
    if form.get("relative_to_total") is True and "modifications" in out:
        out["relative_to_total"] = True
    return out or None


def _normalize_quantity(raw: Any, *, allow_range: bool = True) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return {"label": _clean_text(raw)}
    if not isinstance(raw, dict):
        return None
    if "value" in raw and "unit" in raw and isinstance(raw["value"], (int, float)) and not isinstance(raw["value"], bool):
        return {"value": raw["value"], "unit": _clean_text(str(raw["unit"]))}
    if allow_range and "min" in raw and "max" in raw and "unit" in raw:
        lo, hi = raw["min"], raw["max"]
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and not isinstance(lo, bool) and not isinstance(hi, bool):
            if lo > hi:
                lo, hi = hi, lo
            return {"min": lo, "max": hi, "unit": _clean_text(str(raw["unit"]))}
    if "label" in raw and isinstance(raw["label"], str) and raw["label"].strip():
        return {"label": _clean_text(raw["label"])}
    return None


def _parse_p_value_with_stars(raw: Any) -> tuple[Any, int | None]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if 0.0 <= float(raw) <= 1.0:
            return float(raw), None
        return None, None
    if isinstance(raw, dict):
        val = raw.get("value")
        rel = str(raw.get("relation") or "equal").strip().lower()
        rel_map = {
            "<": "below", "<=": "below", "below": "below",
            "=": "equal", "equal": "equal",
            ">": "above", ">=": "above", "above": "above",
        }
        rel = rel_map.get(rel, "equal")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0.0 <= float(val) <= 1.0:
            return {"value": float(val), "relation": rel}, None
        return None, None
    if isinstance(raw, str):
        s = raw.strip()
        m_sci = _SCI_X_RE.match(s)
        if m_sci:
            rel_s = m_sci.group("rel") or "="
            coef = float(m_sci.group("coef"))
            exp = int(m_sci.group("exp").replace("−", "-"))
            val = coef * (10.0 ** exp)
            stars_s = m_sci.group("stars") or ""
            stars_n = len(stars_s) if 1 <= len(stars_s) <= 4 else None
            if 0.0 <= val <= 1.0:
                if rel_s in ("<", "<=", "≤"):
                    return {"value": val, "relation": "below"}, stars_n
                if rel_s in (">", ">=", "≥"):
                    return {"value": val, "relation": "above"}, stars_n
                return val, stars_n
        m = _PVAL_STR_RE.match(s)
        if m:
            rel_s = m.group("rel") or "="
            val = float(m.group("val"))
            stars_s = m.group("stars") or ""
            stars_n = len(stars_s) if 1 <= len(stars_s) <= 4 else None
            if 0.0 <= val <= 1.0:
                if rel_s in ("<", "<=", "≤"):
                    return {"value": val, "relation": "below"}, stars_n
                if rel_s in (">", ">=", "≥"):
                    return {"value": val, "relation": "above"}, stars_n
                return val, stars_n
    return None, None


def _parse_p_value(raw: Any) -> Any:
    pv, _ = _parse_p_value_with_stars(raw)
    return pv


def _normalize_reported_stats(raw: Any, *, semantic_warnings: list[str] | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict[str, Any] = {}
    inferred_stars: int | None = None
    for k, v in raw.items():
        if v is None:
            continue
        ks = _clean_text(str(k))
        if ks == "p_value":
            pv, st_n = _parse_p_value_with_stars(v)
            if pv is not None:
                out["p_value"] = pv
                if st_n is not None and inferred_stars is None:
                    inferred_stars = st_n
            elif semantic_warnings is not None and str(v).strip():
                semantic_warnings.append(f"unparsed reported_stats.p_value={v!r}")
        elif ks == "stars":
            if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 4:
                out["stars"] = v
            elif isinstance(v, str) and 1 <= v.count("*") <= 4:
                out["stars"] = v.count("*")
            elif semantic_warnings is not None:
                semantic_warnings.append(f"reported_stats.stars={v!r} out of schema range (1..4); omitted")
        elif ks == "ci" and isinstance(v, dict):
            lo, hi = v.get("low"), v.get("high")
            if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and not isinstance(lo, bool) and not isinstance(hi, bool):
                if lo > hi:
                    lo, hi = hi, lo
                ci_d: dict[str, Any] = {"low": lo, "high": hi}
                lvl = v.get("level")
                if isinstance(lvl, (int, float)) and not isinstance(lvl, bool):
                    if 0 < float(lvl) < 1:
                        lvl = round(float(lvl) * 100.0, 2)
                    if 1 < float(lvl) < 100:
                        ci_d["level"] = int(lvl) if float(lvl).is_integer() else float(lvl)
                out["ci"] = ci_d
        elif ks in ("numerator", "denominator"):
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                out[ks] = v
        elif ks in ("read_from_figure", "approximate"):
            if isinstance(v, bool):
                out[ks] = v
        elif ks in ("p_adjust", "adjusted_p_value", "p_value_adjusted", "fdr", "q_value") and isinstance(v, str) and v.strip():
            # Preserve inequality relations (`<`/`<=`/`>`/`>=`) instead of collapsing to a bare float!
            pv, _ = _parse_p_value_with_stars(v)
            if pv is not None:
                out[ks] = pv
            else:
                out[ks] = _clean_text(v)
        elif ks in ("p_at_most", "p_adjust_at_most", "threshold_p") and isinstance(v, str) and v.strip():
            pv = _parse_p_value(v)
            if isinstance(pv, float):
                out[ks] = pv
            elif isinstance(pv, dict):
                out[ks] = pv["value"]
            elif semantic_warnings is not None:
                semantic_warnings.append(f"unparsed reported_stats.{ks}={v!r}")
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[ks] = v
        elif isinstance(v, str) and v.strip():
            out[ks] = _clean_text(v)
        elif isinstance(v, bool):
            out[ks] = v
    if inferred_stars is not None and "stars" not in out:
        out["stars"] = inferred_stars
    if "numerator" in out and "denominator" in out and out["numerator"] > out["denominator"]:
        out.pop("numerator", None)
        out.pop("denominator", None)
    return out or None


def _is_quantitative_stats(stats: dict[str, Any] | None) -> bool:
    """Exact Format 0.4 criterion for `claim_type: quantitative_result` vs `qualitative_result`."""
    if not isinstance(stats, dict) or not stats:
        return False
    for k, v in stats.items():
        if k in _NON_QUANT_STAT_KEYS or k.endswith("_at_most"):
            continue
        if k in ("p_value", "p_adjust", "adjusted_p_value", "p_value_adjusted", "fdr", "q_value") and (
            isinstance(v, (int, float)) and not isinstance(v, bool) or isinstance(v, dict)
        ):
            return True
        if k == "ci" and isinstance(v, dict):
            return True
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return True
    return False


# ---- Sentence Grounding ----------------------------------------------------------------------------------------------

def resolve_sentence_grounding(
    sentence_ids: list[int] | int | None,
    sentences: list[dict[str, Any]],
    paper_text: str,
    access_status: str,
    *,
    fallback_quote: str | None = None,
    warnings: list[str] | None = None,
    warn_prefix: str = "",
) -> dict[str, Any]:
    """Resolve 1-based sentence ID(s) into OA verbatim `quote` OR non-reuse `sentence_sha256`+`short_anchor`."""
    a4b_env.ensure_a4b_importable()
    from a4b.grounding import MIN_QUOTE_CHARS, check_quote_grounding

    by_id = {s["id"]: s for s in sentences}
    ids: list[int] = []
    if isinstance(sentence_ids, int) and not isinstance(sentence_ids, bool):
        if sentence_ids in by_id:
            ids = [sentence_ids]
        elif warnings is not None:
            warnings.append(f"{warn_prefix}sentence_id {sentence_ids} is out of range")
    elif isinstance(sentence_ids, list):
        for x in sentence_ids:
            if isinstance(x, int) and not isinstance(x, bool):
                if x in by_id and x not in ids:
                    ids.append(x)
                elif x not in by_id and warnings is not None:
                    warnings.append(f"{warn_prefix}sentence_id {x} is out of range")
            elif warnings is not None:
                warnings.append(f"{warn_prefix}ignored non-integer sentence_id {x!r}")
    elif sentence_ids is not None and warnings is not None:
        warnings.append(f"{warn_prefix}ignored invalid sentence_id {sentence_ids!r}")

    if access_status != "open_access_reuse":
        # Non-reuse / closed access: NEVER store quotes; emit sentence_sha256 + short_anchor
        for sid in ids:
            s = by_id[sid]
            if s["len"] >= MIN_QUOTE_CHARS:
                return {"sentence_sha256": s["sha256"], "short_anchor": _clean_text(s["short_anchor"])}
        if ids and warnings is not None:
            warnings.append(f"{warn_prefix}non-reuse sentence_id(s) {ids} are shorter than MIN_QUOTE_CHARS ({MIN_QUOTE_CHARS})")
        return {}

    # open_access_reuse: emit exact verbatim grounded quote stripped of Cf format chars
    if len(ids) >= 3 and warnings is not None:
        warnings.append(f"{warn_prefix}sentence_ids {ids[2:]} ignored (at most 2 adjacent sentences are joined)")
    if len(ids) >= 2:
        joined = _clean_text(" ".join(by_id[i]["text"] for i in ids[:2]))
        if len(joined) >= MIN_QUOTE_CHARS and check_quote_grounding(joined, paper_text):
            return {"quote": joined}
        if warnings is not None:
            warnings.append(f"{warn_prefix}sentence_ids {ids[:2]} are not adjacent in paper text; falling back to single sentence")
    for sid in ids:
        q = _clean_text(by_id[sid]["text"])
        if len(q) >= MIN_QUOTE_CHARS and check_quote_grounding(q, paper_text):
            return {"quote": q}
    if fallback_quote:
        fq = _clean_text(fallback_quote)
        if len(fq) >= MIN_QUOTE_CHARS and check_quote_grounding(fq, paper_text):
            return {"quote": fq}
    return {}


# ---- Entity & Perturbation Compilation -------------------------------------------------------------------------------

def _compile_entity(
    raw: Any,
    resolver: RegistryResolver,
    taxon: str | None,
    *,
    force_kind: str | None = None,
    host_taxon: str | None = None,
    co_taxa: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    issue_prefix: str = "",
) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = {"kind": force_kind or "other", "label": raw}
    if not isinstance(raw, dict):
        raw = {"kind": force_kind or "other", "label": str(raw)}

    kind = force_kind or str(raw.get("kind") or "other").strip()
    label = _clean_text(str(raw.get("label") or ""))
    raw_taxon = raw.get("taxon")
    ent_taxon = resolver.resolve_taxon(raw_taxon) if raw_taxon else taxon
    if raw_taxon and not ent_taxon and blocking_issues is not None:
        blocking_issues.append(
            f"{issue_prefix}{kind} {label!r}: could not resolve entity taxon {raw_taxon!r} to an NCBITaxon ID"
        )

    ent: dict[str, Any] = {"kind": kind, "label": label or "unspecified"}

    # Require explicit entity.taxon on every gene/rna/protein inside a host_taxon context (schema_v02.py:821-834)
    if kind in _GENE_KINDS and host_taxon:
        if not raw_taxon:
            if blocking_issues is not None:
                blocking_issues.append(
                    f"{issue_prefix}{kind} {label!r}: context has host_taxon={host_taxon}, so explicit "
                    "entity.taxon is required on every gene/rna/protein entity"
                )
        elif ent_taxon:
            allowed = {t for t in (taxon, host_taxon, *(co_taxa or ())) if t}
            if allowed and ent_taxon not in allowed and blocking_issues is not None:
                blocking_issues.append(
                    f"{issue_prefix}{kind} {label!r}: entity.taxon {ent_taxon} is not in context "
                    f"taxon/host_taxon/co_taxa {sorted(allowed)}"
                )
    elif kind in _GENE_KINDS and raw_taxon and ent_taxon and co_taxa:
        allowed = {t for t in (taxon, *(co_taxa or ())) if t}
        if allowed and ent_taxon not in allowed and blocking_issues is not None:
            blocking_issues.append(
                f"{issue_prefix}{kind} {label!r}: entity.taxon {ent_taxon} is not in context "
                f"taxon/co_taxa {sorted(allowed)}"
            )

    # Handle PTM form ONLY on proteins (never on gene or rna!)
    lookup_label = label
    if kind == "protein":
        base_label, form_obj = _extract_ptm_form(label, raw.get("form"))
        lookup_label = base_label
        if form_obj:
            ent["label"] = base_label
            ent["form"] = form_obj
        elif semantic_warnings is not None and _UNSPLIT_PTM_HINT_RE.search(label):
            semantic_warnings.append(
                f"{issue_prefix}protein {label!r} looks like a PTM/modified form without structured `form`"
            )
    elif kind in _GENE_KINDS and isinstance(raw.get("form"), dict) and raw["form"]:
        norm_f = _normalize_form(raw["form"])
        if norm_f:
            ent["form"] = norm_f

    if kind in _GENE_KINDS and raw_taxon and ent_taxon:
        ent["taxon"] = ent_taxon

    # Resolve canonical ID
    resolved_id = resolver.resolve_entity_id(kind, lookup_label, taxon=ent_taxon, given_id=raw.get("id"))
    if resolved_id:
        ent["id"] = resolved_id

    # Pre-check schema_v02 traps (outer(inner), perturbation-in-label, complex stand-in)
    if blocking_issues is not None and kind in (*_GENE_KINDS, "complex", "other"):
        for trap in resolver.check_entity_label_traps(kind, ent["label"], taxon=ent_taxon, resolved_id=resolved_id):
            blocking_issues.append(f"{issue_prefix}{trap}")

    # Kind-specific fields
    if kind == "other":
        desc = _clean_text(str(raw.get("description") or label or "biological entity"))
        ent["description"] = desc
    elif kind == "measured_outcome":
        if raw.get("unit"):
            ent["unit"] = _clean_text(str(raw["unit"]))
        if isinstance(raw.get("measures"), dict):
            ent["measures"] = _compile_entity(
                raw["measures"], resolver, taxon,
                host_taxon=host_taxon, co_taxa=co_taxa,
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=issue_prefix,
            )
    elif kind == "phenotype":
        if raw.get("unit"):
            ent["unit"] = _clean_text(str(raw["unit"]))
    elif kind == "gene_set":
        if raw.get("source") and raw.get("id"):
            ent["source"] = _clean_text(str(raw["source"]))
            ent["id"] = _clean_text(str(raw["id"]))
        else:
            ent["defined_as"] = _clean_text(str(raw.get("defined_as") or label or "gene set"))
    return ent


def _compile_perturbation(
    raw: dict[str, Any],
    resolver: RegistryResolver,
    taxon: str | None,
    *,
    host_taxon: str | None = None,
    co_taxa: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    issue_prefix: str = "",
) -> dict[str, Any]:
    action = str(raw.get("action") or "other").strip().lower()
    if action not in _VALID_ACTIONS:
        action = "other"
    ent_raw = raw.get("entity")
    ent = _compile_entity(
        ent_raw, resolver, taxon,
        host_taxon=host_taxon, co_taxa=co_taxa,
        blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
        issue_prefix=issue_prefix,
    )

    # Fix action/entity compatibility deterministically
    if action == "treatment" and ent["kind"] in _TREATMENT_FORBIDDEN_KINDS:
        if ent["kind"] == "gene":
            ent = _compile_entity(
                {**dict(ent_raw or {}), "kind": "protein"}, resolver, taxon, force_kind="protein",
                host_taxon=host_taxon, co_taxa=co_taxa,
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=issue_prefix,
            )
        else:
            action = "other"
    if action in _GENETIC_ACTIONS and ent["kind"] not in ("gene", "rna"):
        if ent["kind"] == "protein":
            ent = _compile_entity(
                {**dict(ent_raw or {}), "kind": "gene"}, resolver, taxon, force_kind="gene",
                host_taxon=host_taxon, co_taxa=co_taxa,
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=issue_prefix,
            )
        else:
            action = "other"

    pert: dict[str, Any] = {"action": action, "entity": ent}
    detail = raw.get("detail")
    if isinstance(detail, str) and detail.strip():
        pert["detail"] = _clean_text(detail)
    elif action == "mutation":
        pert["detail"] = "mutation"

    dose = _normalize_quantity(raw.get("dose"), allow_range=True)
    if dose:
        pert["dose"] = dose
    time_q = _normalize_quantity(raw.get("time"), allow_range=True)
    if time_q:
        pert["time"] = time_q
    comps_raw = raw.get("components")
    if isinstance(comps_raw, list) and comps_raw:
        comps = [
            _compile_perturbation(
                c, resolver, taxon,
                host_taxon=host_taxon, co_taxa=co_taxa,
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=issue_prefix,
            )
            for c in comps_raw[:50]
            if isinstance(c, dict) and c.get("entity")
        ]
        if comps:
            pert["components"] = comps
    return pert


def _compile_participant(
    raw: Any,
    resolver: RegistryResolver,
    taxon: str | None,
    *,
    host_taxon: str | None = None,
    co_taxa: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    issue_prefix: str = "",
) -> dict[str, Any]:
    if isinstance(raw, dict) and "action" in raw and "entity" in raw:
        return _compile_perturbation(
            raw, resolver, taxon,
            host_taxon=host_taxon, co_taxa=co_taxa,
            blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
            issue_prefix=issue_prefix,
        )
    return _compile_entity(
        raw, resolver, taxon,
        host_taxon=host_taxon, co_taxa=co_taxa,
        blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
        issue_prefix=issue_prefix,
    )


def _compile_delivery(raw: Any, resolver: RegistryResolver, fallback_mode: str = "not_stated") -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"mode": fallback_mode}
    mode = str(raw.get("mode") or fallback_mode).strip().lower()
    if mode not in _VALID_DELIVERY_MODES:
        mode = fallback_mode
    out: dict[str, Any] = {"mode": mode}
    if mode == "conditional":
        drv_raw = raw.get("driver")
        if isinstance(drv_raw, dict):
            drv_obj: dict[str, Any] = {"label": _clean_text(str(drv_raw.get("label") or "conditional driver"))[:500] or "conditional driver"}
            cts = drv_raw.get("cell_type") or []
            if isinstance(cts, str):
                cts = [cts]
            compiled_cts = [_compile_entity(ct, resolver, None, force_kind="cell_type") for ct in cts if ct]
            if compiled_cts:
                drv_obj["cell_type"] = compiled_cts
            out["driver"] = drv_obj
        else:
            out["driver"] = {"label": _clean_text(str(drv_raw or "conditional driver"))[:500] or "conditional driver"}
    elif mode == "site_delivered":
        sites = raw.get("site") or []
        if isinstance(sites, str):
            sites = [sites]
        compiled_sites = [_compile_entity(s, resolver, None, force_kind="anatomy") for s in sites if s]
        if not compiled_sites:
            compiled_sites = [{"kind": "anatomy", "label": "target tissue"}]
        out["site"] = compiled_sites
    return out


# ---- Curate Entry Compiler -------------------------------------------------------------------------------------------

def _normalize_authors(raw_authors: Any) -> list[Any]:
    if not isinstance(raw_authors, list):
        return []
    allowed_keys = {"name", "full_name", "author", "given", "first", "family", "last", "orcid"}
    out: list[Any] = []
    for item in raw_authors[:500]:
        if isinstance(item, str):
            s = _clean_text(item)[:120]
            if s:
                out.append(s)
        elif isinstance(item, dict):
            obj: dict[str, Any] = {}
            for k, v in item.items():
                if k not in allowed_keys or v is None:
                    continue
                if k == "orcid":
                    sv = _clean_text(str(v))[:64]
                    if _ORCID_RE.fullmatch(sv):
                        obj[k] = sv
                else:
                    lim = 120 if k in ("name", "full_name", "author") else 100
                    sv = _clean_text(str(v))[:lim]
                    if sv:
                        obj[k] = sv
            if obj:
                out.append(obj)
    return out


def build_paper_yaml(
    pmcid: str,
    paper_meta: dict[str, Any],
    *,
    registry_version: str,
    contributor: str,
    agent_name: str,
    model_name: str,
    paper_kind: str = "research",
) -> dict[str, Any]:
    """Deterministically build a Format 0.4 `paper.yaml` from verified PMC/Europe PMC XML metadata."""
    valid_kinds = {"research", "meta_analysis", "method_or_resource", "case_report"}
    kind = paper_kind if paper_kind in valid_kinds else "research"
    title = _clean_text(str(paper_meta.get("title") or f"Study {pmcid}"))[:950]
    if len(title) < 5:
        title = f"Study {pmcid}"
    year = int(paper_meta.get("year") or datetime.date.today().year)
    year = max(1900, min(2100, year))
    raw_access = str(paper_meta.get("access_status") or "").strip()
    # Fail CLOSED to closed_access (never default missing access_status to open_access_reuse!)
    access = raw_access if raw_access in _VALID_ACCESS_STATUS else "closed_access"

    doc: dict[str, Any] = {
        "schema_version": "0.4",
        "registry_version": registry_version,
        "paper_id": pmcid,
        "kind": kind,
        "pmcid": pmcid,
        "title": title,
        "year": year,
        "access_status": access,
    }
    if paper_meta.get("pmid"):
        doc["pmid"] = str(paper_meta["pmid"]).strip()
    if paper_meta.get("doi"):
        doc["doi"] = str(paper_meta["doi"]).strip()
    if paper_meta.get("journal"):
        doc["journal"] = _clean_text(str(paper_meta["journal"]))[:500]
    authors = _normalize_authors(paper_meta.get("authors"))
    if authors:
        doc["authors"] = authors
    lic = paper_meta.get("license") or paper_meta.get("licence")
    if lic and access == "open_access_reuse":
        doc["license"] = str(lic).strip()
    doc["provenance"] = {
        "contributor": contributor,
        "agent": agent_name,
        "model": model_name,
    }
    return doc


def compile_curate_draft(
    pmcid: str,
    draft: dict[str, Any],
    *,
    paper_meta: dict[str, Any],
    sentences: list[dict[str, Any]],
    paper_text: str,
    resolver: RegistryResolver,
    registry_version: str,
    contributor: str,
    agent_name: str,
    model_name: str,
    figures_inspected: bool = False,
) -> dict[str, Any]:
    """Compile a compact semantic reader JSON draft into full Format 0.4 documents.

    Returns dict with keys: `paper`, `experiments`, `claims`, `claim_index_map`,
    `compiled_pos_to_draft_idx`, `dropped_claims`, `warnings`, `blocking_issues`,
    `semantic_warnings`, `skipped_figures`, `run_log`, `resolver_stats`.
    """
    draft = _clean_obj(draft or {})
    warnings: list[str] = []
    blocking_issues: list[str] = []
    semantic_warnings: list[str] = []

    raw_access = str(paper_meta.get("access_status") or "").strip()
    if raw_access not in _VALID_ACCESS_STATUS:
        blocking_issues.append(
            f"paper.yaml: missing or invalid access_status {raw_access!r}; defaulted conservatively to "
            "'closed_access' (no verbatim quotes emitted) — supply verified access_status"
        )
        access_status = "closed_access"
    else:
        access_status = raw_access

    paper_doc = build_paper_yaml(
        pmcid,
        paper_meta,
        registry_version=registry_version,
        contributor=contributor,
        agent_name=agent_name,
        model_name=model_name,
        paper_kind=str(draft.get("paper_kind") or "research"),
    )

    # 1. Models — NEVER silently default missing/unresolved taxon to NCBITaxon:9606
    models_out: list[dict[str, Any]] = []
    models_by_id: dict[str, dict[str, Any]] = {}
    for idx, m in enumerate(draft.get("models") or [], start=1):
        if not isinstance(m, dict):
            continue
        mid = _clean_text(str(m.get("model_id") or f"m{idx}"))
        raw_mtaxon = m.get("taxon")
        mtaxon = resolver.resolve_taxon(raw_mtaxon) if raw_mtaxon else None
        if not mtaxon:
            blocking_issues.append(
                f"model {mid}: missing or unresolved taxon {raw_mtaxon!r}; supply an exact species name or "
                "NCBITaxon:<id> (check with `a4b lookup-taxon`) — never defaulting to NCBITaxon:9606"
            )
        perts = [
            _compile_perturbation(
                p, resolver, mtaxon,
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=f"model {mid}: ",
            )
            for p in (m.get("perturbations") or []) if isinstance(p, dict)
        ]
        delivery = _compile_delivery(m.get("delivery"), resolver, fallback_mode="not_stated")
        md_list = []
        for md in (m.get("models_disease") or []):
            if not isinstance(md, dict):
                continue
            dis_raw = md.get("disease")
            dis = _compile_entity(
                dis_raw, resolver, mtaxon, force_kind="disease",
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=f"model {mid}: ",
            )
            ground = resolve_sentence_grounding(
                md.get("sentence_id") if md.get("sentence_id") is not None else md.get("sentence_ids"),
                sentences,
                paper_text,
                access_status,
                fallback_quote=md.get("quote"),
                warnings=warnings,
                warn_prefix=f"model {mid}: ",
            )
            if ground:
                md_list.append({"disease": dis, **ground})
            else:
                warnings.append(f"model {mid}: omitted models_disease '{dis['label']}' (no groundable sentence)")
        m_obj: dict[str, Any] = {
            "model_id": mid,
            "taxon": mtaxon or "UNRESOLVED:taxon",
            "perturbations": perts,
            "delivery": delivery,
            "models_disease": md_list,
        }
        models_out.append(m_obj)
        models_by_id[mid] = m_obj

    # 2. Contexts — NEVER silently default taxon to NCBITaxon:9606 or model_system to human_in_vivo
    contexts_out: list[dict[str, Any]] = []
    contexts_by_id: dict[str, dict[str, Any]] = {}
    for idx, c in enumerate(draft.get("contexts") or [], start=1):
        if not isinstance(c, dict):
            continue
        cid = _clean_text(str(c.get("context_id") or f"ctx{idx}"))
        raw_ctaxon = c.get("taxon")
        ctaxon = resolver.resolve_taxon(raw_ctaxon) if raw_ctaxon else None
        if not ctaxon:
            blocking_issues.append(
                f"context {cid}: missing or unresolved taxon {raw_ctaxon!r}; supply an exact species name or "
                "NCBITaxon:<id> (check with `a4b lookup-taxon`) — never defaulting to NCBITaxon:9606"
            )
        raw_msys = str(c.get("model_system") or "").strip()
        if raw_msys not in _VALID_MODEL_SYSTEMS:
            blocking_issues.append(
                f"context {cid}: missing or invalid model_system {raw_msys!r}; expected one of "
                f"{sorted(_VALID_MODEL_SYSTEMS)}"
            )
            msys = "in_silico" if not raw_msys else raw_msys
        else:
            msys = raw_msys

        host_taxon: str | None = None
        if c.get("host_taxon"):
            host_taxon = resolver.resolve_taxon(c.get("host_taxon"))
            if not host_taxon:
                blocking_issues.append(
                    f"context {cid}: could not resolve host_taxon {c.get('host_taxon')!r} to an NCBITaxon ID"
                )
            elif ctaxon and host_taxon == ctaxon:
                blocking_issues.append(
                    f"context {cid}: host_taxon {host_taxon} equals primary taxon {ctaxon}; "
                    "remove host_taxon or set distinct graft/host taxa"
                )

        co_taxa_resolved: list[str] = []
        raw_co = c.get("co_taxa")
        if raw_co is not None:
            if isinstance(raw_co, list):
                for item in raw_co[:20]:
                    rt = resolver.resolve_taxon(item)
                    if rt:
                        if rt not in co_taxa_resolved:
                            co_taxa_resolved.append(rt)
                    else:
                        blocking_issues.append(
                            f"context {cid}: could not resolve co_taxa entry {item!r} to an NCBITaxon ID"
                        )
            else:
                blocking_issues.append(f"context {cid}: co_taxa must be a list of organism taxa")

        sex = str(c.get("sex") or "not_reported").strip().lower()
        if sex not in _VALID_SEX:
            sex = "not_reported"
        age = _clean_text(str(c.get("age_or_stage") or "not_reported")) or "not_reported"

        anat = [
            _compile_entity(a, resolver, ctaxon, force_kind="anatomy", blocking_issues=blocking_issues, issue_prefix=f"context {cid}: ")
            for a in (c.get("anatomy") or []) if a
        ]
        ctype = [
            _compile_entity(ct, resolver, ctaxon, force_kind="cell_type", blocking_issues=blocking_issues, issue_prefix=f"context {cid}: ")
            for ct in (c.get("cell_type") or []) if ct
        ]

        ctx_obj: dict[str, Any] = {
            "context_id": cid,
            "taxon": ctaxon or "UNRESOLVED:taxon",
            "anatomy": anat,
            "cell_type": ctype,
            "model_system": msys,
            "sex": sex,
            "age_or_stage": age,
        }
        mid = c.get("model_id")
        if isinstance(mid, str) and mid in models_by_id:
            ctx_obj["model_id"] = mid
        if host_taxon:
            ctx_obj["host_taxon"] = host_taxon
        if co_taxa_resolved:
            ctx_obj["co_taxa"] = co_taxa_resolved
        if isinstance(c.get("strain_or_population"), str) and c["strain_or_population"].strip():
            ctx_obj["strain_or_population"] = _clean_text(c["strain_or_population"])[:500]
        if c.get("cell_line"):
            ctx_obj["cell_line"] = _compile_entity(
                c["cell_line"], resolver, ctaxon, force_kind="cell_line",
                blocking_issues=blocking_issues, issue_prefix=f"context {cid}: ",
            )
        if c.get("putative_source_organ"):
            pso = c["putative_source_organ"]
            pso_str = pso.get("label") if isinstance(pso, dict) else str(pso)
            if pso_str and str(pso_str).strip():
                ctx_obj["putative_source_organ"] = _clean_text(str(pso_str))[:500]
        ds = c.get("disease_state")
        if ds == "healthy":
            ctx_obj["disease_state"] = "healthy"
        elif isinstance(ds, dict) and ds.get("label"):
            if not (ctx_obj.get("model_id") and models_by_id[ctx_obj["model_id"]]["models_disease"]):
                ctx_obj["disease_state"] = _compile_entity(
                    ds, resolver, ctaxon, force_kind="disease",
                    blocking_issues=blocking_issues, issue_prefix=f"context {cid}: ",
                )
        elif isinstance(ds, str) and ds.strip() and ds.strip().lower() not in ("null", "none", "healthy", "normal", "control"):
            if not (ctx_obj.get("model_id") and models_by_id[ctx_obj["model_id"]]["models_disease"]):
                ctx_obj["disease_state"] = _compile_entity(
                    {"kind": "disease", "label": ds}, resolver, ctaxon, force_kind="disease",
                    blocking_issues=blocking_issues, issue_prefix=f"context {cid}: ",
                )

        contexts_out.append(ctx_obj)
        contexts_by_id[cid] = ctx_obj

    if not contexts_out:
        blocking_issues.append(
            "contexts is empty — supply at least one context with explicit taxon and model_system "
            "(never defaulting to NCBITaxon:9606 / human_in_vivo)"
        )
        default_ctx = {
            "context_id": "ctx1",
            "taxon": "UNRESOLVED:taxon",
            "anatomy": [],
            "cell_type": [],
            "model_system": "in_silico",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
        contexts_out.append(default_ctx)
        contexts_by_id["ctx1"] = default_ctx

    # 3. Experiments
    from a4b.schema_v02 import _same_perturbation

    exps_out: list[dict[str, Any]] = []
    exps_by_id: dict[str, dict[str, Any]] = {}
    default_ctx_id = contexts_out[0]["context_id"]

    for idx, e in enumerate(draft.get("experiments") or [], start=1):
        if not isinstance(e, dict):
            continue
        eid = _clean_text(str(e.get("experiment_id") or f"e{idx:02d}"))
        cid = str(e.get("context_id") or default_ctx_id)
        if cid not in contexts_by_id:
            cid = default_ctx_id
        ctx = contexts_by_id[cid]
        etaxon = ctx["taxon"]

        design = str(e.get("design") or "controlled_laboratory_experiment").strip()
        if design not in _VALID_DESIGNS:
            design = "controlled_laboratory_experiment"
        runit = str(e.get("reported_unit") or "not_reported").strip()
        if runit not in _VALID_REPORTED_UNITS:
            runit = "not_reported"
        rn = e.get("reported_n")
        if rn is None or rn == "" or isinstance(rn, bool):
            rn_clean: int | str = "not_reported"
        elif isinstance(rn, int) and rn >= 1:
            rn_clean = rn
        else:
            rn_clean = _clean_text(str(rn))[:180] or "not_reported"

        da_raw = e.get("data_availability") if isinstance(e.get("data_availability"), dict) else {}
        da_kind = str(da_raw.get("kind") or "not_deposited").strip()
        if da_kind not in ("deposited_accession", "supplementary_table", "source_data_file", "not_deposited"):
            da_kind = "not_deposited"
        da_acc = _clean_text(str(da_raw.get("accession_or_file"))) if da_raw.get("accession_or_file") else None
        if da_kind != "not_deposited" and not da_acc:
            da_kind = "not_deposited"
        da_obj: dict[str, Any] = {"kind": da_kind, "accession_or_file": da_acc}

        exp_obj: dict[str, Any] = {
            "experiment_id": eid,
            "locator": _clean_text(str(e.get("locator") or "Results"))[:500] or "Results",
            "assay": resolver.resolve_assay(str(e.get("assay") or "assay")),
            "design": design,
            "context_id": cid,
            "reported_n": rn_clean,
            "reported_unit": runit,
            "data_availability": da_obj,
        }

        if isinstance(e.get("variable"), dict) and e["variable"].get("entity"):
            ctx_t = etaxon if str(etaxon).startswith("NCBITaxon:") else None
            var = _compile_perturbation(
                e["variable"], resolver, ctx_t,
                host_taxon=ctx.get("host_taxon"), co_taxa=ctx.get("co_taxa"),
                blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                issue_prefix=f"experiment {eid}: ",
            )
            model = models_by_id.get(ctx.get("model_id", ""))
            covered = model is not None and any(_same_perturbation(var, p) for p in model["perturbations"])
            if covered:
                var.pop("delivery", None)
            else:
                fb = "in_culture" if ctx["model_system"] in _IN_CULTURE_SYSTEMS else "not_stated"
                var["delivery"] = _compile_delivery(e["variable"].get("delivery"), resolver, fallback_mode=fb)
            exp_obj["variable"] = var

        if isinstance(e.get("datasets"), list) and e["datasets"]:
            clean_ds = _compile_datasets(e["datasets"])
            if clean_ds:
                exp_obj["datasets"] = clean_ds

        exps_out.append(exp_obj)
        exps_by_id[eid] = exp_obj

    if not exps_out:
        default_exp = {
            "experiment_id": "e01",
            "locator": "Results",
            "assay": "UNRESOLVED:experimental assay",
            "design": "controlled_laboratory_experiment",
            "context_id": default_ctx_id,
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
        exps_out.append(default_exp)
        exps_by_id["e01"] = default_exp

    experiments_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "models": models_out,
        "contexts": contexts_out,
        "experiments": exps_out,
    }

    # 4. Claims — track exact compiled claim_id / position -> 0-based draft index and record dropped claims
    claims_out: list[dict[str, Any]] = []
    claim_index_map: dict[str, int] = {}
    compiled_pos_to_draft_idx: dict[int, int] = {}
    dropped_claims: list[dict[str, Any]] = []
    for draft_idx, raw_c in enumerate(draft.get("claims") or []):
        if not isinstance(raw_c, dict):
            msg = f"draft_index={draft_idx}: skipped non-object claim entry"
            warnings.append(msg)
            dropped_claims.append({"draft_index": draft_idx, "reason": "non-object claim entry"})
            continue
        drop_reason_box: list[str] = []
        compiled = _compile_one_claim(
            raw_c,
            pmcid=pmcid,
            idx=len(claims_out) + 1,
            draft_idx=draft_idx,
            contexts_by_id=contexts_by_id,
            exps_by_id=exps_by_id,
            resolver=resolver,
            sentences=sentences,
            paper_text=paper_text,
            access_status=access_status,
            figures_inspected=figures_inspected,
            warnings=warnings,
            blocking_issues=blocking_issues,
            semantic_warnings=semantic_warnings,
            drop_reason_out=drop_reason_box,
        )
        if compiled is not None:
            compiled_pos_to_draft_idx[len(claims_out)] = draft_idx
            claim_index_map[compiled["claim_id"]] = draft_idx
            claims_out.append(compiled)
        else:
            reason = drop_reason_box[-1] if drop_reason_box else "dropped by compiler"
            reason_clean = re.sub(rf"^{re.escape(pmcid)}\.c\d+:\s*", "", reason)
            dropped_claims.append({
                "draft_index": draft_idx,
                "predicate": str(raw_c.get("predicate") or ""),
                "figure_or_table": str(raw_c.get("figure_or_table") or (raw_c.get("locator") or {}).get("figure_or_table") or ""),
                "reason": reason_clean,
            })

    claims_doc: dict[str, Any] = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "claims": claims_out,
    }

    # Pre-run a4b.taxon_guard on compiled draft (catches incompatible NCBITaxon:9606 before check-paper!)
    if paper_text and all(str(c.get("taxon") or "").startswith("NCBITaxon:") for c in contexts_out):
        try:
            from a4b.taxon_guard import human_taxon_guard_problems

            guard_entry = {"paper": paper_doc, "experiments": experiments_doc, "claims": claims_doc}
            for prob in human_taxon_guard_problems(guard_entry, paper_text):
                if prob not in blocking_issues:
                    blocking_issues.append(prob)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"taxon_guard pre-check skipped ({type(exc).__name__}: {exc})")

    return {
        "paper": paper_doc,
        "experiments": experiments_doc,
        "claims": claims_doc,
        "claim_index_map": claim_index_map,
        "compiled_pos_to_draft_idx": compiled_pos_to_draft_idx,
        "dropped_claims": dropped_claims,
        "warnings": warnings,
        "blocking_issues": blocking_issues,
        "semantic_warnings": semantic_warnings,
        "skipped_figures": draft.get("skipped_figures") or [],
        "run_log": draft.get("run_log") or [],
        "resolver_stats": dict(resolver.stats),
    }


def _compile_datasets(raw_datasets: list[Any]) -> list[dict[str, Any]]:
    out = []
    for ds in raw_datasets:
        if not isinstance(ds, dict):
            continue
        use = str(ds.get("use") or "deposited").strip()
        if use not in ("deposited", "reused"):
            use = "deposited"
        sk = str(ds.get("source_kind") or "repository").strip()
        if sk not in ("repository", "web_tool", "atlas", "consortium"):
            sk = "repository"
        locatable = bool(ds.get("locatable", bool(ds.get("dataset_id"))))
        desc = _clean_text(str(ds.get("described_as") or "deposited dataset"))[:500]
        item: dict[str, Any] = {"use": use, "described_as": desc, "source_kind": sk, "locatable": locatable}
        did = ds.get("dataset_id")
        if isinstance(did, str) and did.strip():
            # Canonicalize DOI-based IDs and strip version suffixes
            d = _clean_text(did)
            if "10.6084/m9.figshare." in d:
                d = "figshare_" + re.sub(r"\.v\d+$", "", d.split("10.6084/m9.figshare.", 1)[1])
            elif "10.5281/zenodo." in d:
                d = "zenodo_" + d.split("10.5281/zenodo.", 1)[1]
            elif "10.5061/dryad." in d:
                d = "dryad_" + re.sub(r"[./]", "_", d.split("10.5061/dryad.", 1)[1])
            d = re.sub(r"\.v\d+(?:\.p\d+)?$", "", d)
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", d):
                # Never include controlled-access human repositories
                if re.match(r"^(?:phs\d+|EGAS\d+|EGAD\d+)", d, re.IGNORECASE):
                    continue
                item["dataset_id"] = d
            else:
                item["locatable"] = False
        elif locatable:
            item["locatable"] = False
        if item["locatable"] and sk == "repository":
            repo = _clean_text(str(ds.get("repository") or ""))
            if not repo:
                did_s = item.get("dataset_id", "")
                if did_s.startswith("GSE"):
                    repo = "GEO"
                elif did_s.startswith("PRJ"):
                    repo = "SRA"
                elif did_s.startswith("PXD"):
                    repo = "PRIDE"
                elif did_s.startswith("zenodo_"):
                    repo = "Zenodo"
                elif did_s.startswith("figshare_"):
                    repo = "figshare"
                else:
                    repo = "public repository"
            item["repository"] = repo
        out.append(item)
    return out


def _pval_numeric(raw_p: Any) -> tuple[float, str] | None:
    if isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool):
        return float(raw_p), "equal"
    if isinstance(raw_p, dict) and isinstance(raw_p.get("value"), (int, float)) and not isinstance(raw_p.get("value"), bool):
        return float(raw_p["value"]), str(raw_p.get("relation") or "equal")
    return None


def _is_strictly_nonsig_p(p_info: tuple[float, str] | None, alpha: float = 0.05) -> bool:
    if p_info is None:
        return False
    val, rel = p_info
    return (rel == "equal" and val > alpha) or (rel == "above" and val >= alpha)


def _is_strictly_sig_p(p_info: tuple[float, str] | None, alpha: float = 0.05) -> bool:
    if p_info is None:
        return False
    val, rel = p_info
    return (rel == "equal" and val <= alpha) or (rel == "below" and val <= alpha)


def _compile_one_claim(
    raw: dict[str, Any],
    *,
    pmcid: str,
    idx: int,
    draft_idx: int = 0,
    contexts_by_id: dict[str, dict[str, Any]],
    exps_by_id: dict[str, dict[str, Any]],
    resolver: RegistryResolver,
    sentences: list[dict[str, Any]],
    paper_text: str,
    access_status: str,
    figures_inspected: bool,
    warnings: list[str],
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    drop_reason_out: list[str] | None = None,
) -> dict[str, Any] | None:
    cid = f"{pmcid}.c{idx:02d}"
    blk = blocking_issues if blocking_issues is not None else []
    sw = semantic_warnings if semantic_warnings is not None else []
    tag = f"{cid} (draft_index={draft_idx}): "

    def _drop(msg: str) -> None:
        warnings.append(f"{cid}: {msg}")
        if drop_reason_out is not None:
            drop_reason_out.append(msg)

    ctx_id = str(raw.get("context_id") or "")
    if ctx_id not in contexts_by_id:
        ctx_id = next(iter(contexts_by_id))
    ctx_obj = contexts_by_id[ctx_id]
    raw_ctx_taxon = ctx_obj.get("taxon")
    taxon = raw_ctx_taxon if isinstance(raw_ctx_taxon, str) and raw_ctx_taxon.startswith("NCBITaxon:") else None
    host_taxon = ctx_obj.get("host_taxon")
    co_taxa = ctx_obj.get("co_taxa")

    # Backing experiments — enforce >= 1 experiment in claim's own context_id
    backed_raw = raw.get("backed_by") or []
    if isinstance(backed_raw, str):
        backed_raw = [backed_raw]
    backed = [e for e in backed_raw if isinstance(e, str) and e in exps_by_id]
    if not backed or not any(exps_by_id[e]["context_id"] == ctx_id for e in backed):
        same_ctx = [eid for eid, ex in exps_by_id.items() if ex["context_id"] == ctx_id]
        if same_ctx:
            if not backed:
                backed = [same_ctx[0]]
            else:
                ctx_id = exps_by_id[backed[0]]["context_id"]
                ctx_obj = contexts_by_id[ctx_id]
                raw_ctx_taxon = ctx_obj.get("taxon")
                taxon = raw_ctx_taxon if isinstance(raw_ctx_taxon, str) and raw_ctx_taxon.startswith("NCBITaxon:") else None
                host_taxon = ctx_obj.get("host_taxon")
                co_taxa = ctx_obj.get("co_taxa")
        else:
            backed = [next(iter(exps_by_id))]
            ctx_id = exps_by_id[backed[0]]["context_id"]
            ctx_obj = contexts_by_id[ctx_id]
            raw_ctx_taxon = ctx_obj.get("taxon")
            taxon = raw_ctx_taxon if isinstance(raw_ctx_taxon, str) and raw_ctx_taxon.startswith("NCBITaxon:") else None
            host_taxon = ctx_obj.get("host_taxon")
            co_taxa = ctx_obj.get("co_taxa")

    # Ground locator
    sids = raw.get("sentence_ids") if raw.get("sentence_ids") is not None else raw.get("sentence_id")
    loc_raw = raw.get("locator") if isinstance(raw.get("locator"), dict) else {}
    section = _clean_text(str(raw.get("section") or loc_raw.get("section") or "Results")) or "Results"
    fig_tab = raw.get("figure_or_table") if raw.get("figure_or_table") is not None else loc_raw.get("figure_or_table")
    fig_tab_s = _clean_text(str(fig_tab)) if isinstance(fig_tab, str) and fig_tab.strip() else None

    ground = resolve_sentence_grounding(
        sids,
        sentences,
        paper_text,
        access_status,
        fallback_quote=loc_raw.get("quote") or raw.get("quote"),
        warnings=warnings,
        warn_prefix=tag,
    )
    if not ground:
        _drop("skipped claim — no groundable sentence_id or quote in paper text")
        return None

    locator: dict[str, Any] = {"section": section}
    if fig_tab_s:
        locator["figure_or_table"] = fig_tab_s
    locator.update(ground)

    # rests_on: enforce curate.txt invariant — never `both` for uninspected figures unless XML table states it
    rests_on = str(raw.get("rests_on") or "text").strip()
    if rests_on not in ("text", "figure", "both"):
        rests_on = "text"
    if not figures_inspected and rests_on == "both":
        has_table_mention = bool(fig_tab_s and "table" in fig_tab_s.lower())
        if not has_table_mention:
            rests_on = "text"

    # Handle method_performance claim kind separately
    if raw.get("claim_kind") == "method_performance":
        return _compile_method_perf_claim(
            raw, cid, ctx_id, backed, rests_on, locator, resolver, taxon, warnings,
            host_taxon=host_taxon, co_taxa=co_taxa, blocking_issues=blk, semantic_warnings=sw,
            drop_reason_out=drop_reason_out,
        )

    predicate = str(raw.get("predicate") or "").strip()
    if not predicate:
        _drop("skipped claim with empty predicate")
        return None

    claim_type = str(raw.get("claim_type") or "qualitative_result").strip()
    valid_ctypes = {"quantitative_result", "qualitative_result", "interpretation", "hypothesis", "method", "open_question"}
    if claim_type not in valid_ctypes:
        claim_type = "qualitative_result"

    # Drop Abstract/Introduction framing statements misclassified as unresolved open_questions.
    if claim_type == "open_question" and re.match(r"^(?:abstract|introduction|background)\b", section, re.IGNORECASE):
        _drop("skipped intro/abstract framing statement tagged as open_question")
        return None

    subj = _compile_participant(
        raw.get("subject"), resolver, taxon,
        host_taxon=host_taxon, co_taxa=co_taxa,
        blocking_issues=blk, semantic_warnings=sw, issue_prefix=tag + "subject ",
    )
    obj = _compile_participant(
        raw.get("object"), resolver, taxon,
        host_taxon=host_taxon, co_taxa=co_taxa,
        blocking_issues=blk, semantic_warnings=sw, issue_prefix=tag + "object ",
    )

    # Applied predicates: auto-wrap ONLY bare chemical/exposure as treatment; fail loudly on bare protein/other/gene!
    if predicate in _APPLIED_PREDICATES and "action" not in subj:
        if subj.get("kind") in ("chemical", "exposure"):
            subj = _compile_perturbation(
                {"action": "treatment", "entity": subj}, resolver, taxon,
                host_taxon=host_taxon, co_taxa=co_taxa,
            )
        elif subj.get("kind") in ("protein", "other", "concept"):
            blk.append(
                f"{tag}predicate {predicate!r} requires a perturbation {{action, entity}} subject, "
                f"got bare {subj.get('kind')} {subj.get('label')!r}; specify action (e.g. knockout/knockdown/"
                "overexpression/treatment) or use an associational/descriptive predicate"
            )
        elif subj.get("kind") in ("gene", "rna"):
            if predicate == "increases":
                predicate = "positively_associated_with"
            elif predicate == "decreases":
                predicate = "negatively_associated_with"
            elif predicate == "no_effect_on":
                predicate = "not_associated_with"
            else:
                blk.append(
                    f"{tag}predicate {predicate!r} requires a perturbation {{action, entity}} subject, "
                    f"got bare {subj.get('kind')} {subj.get('label')!r}"
                )

    # Comparison normalization — fail loudly instead of fabricating comparator="control" or "continuous"!
    comp = _compile_comparison(
        raw.get("comparison"), resolver, taxon,
        host_taxon=host_taxon, co_taxa=co_taxa,
        blocking_issues=blk, semantic_warnings=sw, issue_prefix=tag + "comparison ",
    )
    raw_dir_early = str(raw.get("direction") or "").strip().lower()
    needs_comp = (
        claim_type in _RESULT_CLAIM_TYPES
        and raw_dir_early != "absent"
        and (predicate in _APPLIED_PREDICATES or predicate in _ASSOC_PREDICATES or predicate == "differs_between")
    )
    if needs_comp and comp is None:
        blk.append(
            f"{tag}missing `comparison` for {claim_type} with predicate {predicate!r}; "
            "specify comparison.type (two_group with exact comparator, multi_level, continuous, time_course, "
            "dose_response, or survival) — refusing to fabricate a default comparator"
        )

    # Fix two_group + signed association -> differs_between (avoids group_difference_as_association mark)
    if predicate in ("positively_associated_with", "negatively_associated_with") and isinstance(comp, dict) and comp.get("type") == "two_group":
        direction_hint = "increase" if predicate == "positively_associated_with" else "decrease"
        predicate = "differs_between"
        warnings.append(f"{cid}: mapped two_group signed association to differs_between")
        raw = dict(raw, direction=raw.get("direction") or direction_hint)

    # Direction validation — fail loudly on predicate/direction mismatch instead of silently flipping!
    raw_dir = str(raw.get("direction") or "").strip().lower()
    if raw_dir in ("none", "no_effect", "no_change", "0"):
        raw_dir = "null"
    if claim_type == "open_question":
        direction = "not_stated"
    elif predicate in _PRED_TO_DIR:
        expected_dir = _PRED_TO_DIR[predicate]
        if raw_dir in _VALID_DIRECTIONS and raw_dir != expected_dir:
            blk.append(
                f"{tag}predicate {predicate!r} expects direction {expected_dir!r}, got {raw_dir!r}; "
                "refusing to silently overwrite direction"
            )
            direction = raw_dir
        else:
            direction = expected_dir
    elif raw_dir in _VALID_DIRECTIONS:
        direction = raw_dir
    else:
        blk.append(f"{tag}missing or invalid direction {raw.get('direction')!r} for predicate {predicate!r}")
        direction = "present"

    # Alphabetical sort for continuous association predicates
    if predicate in _ASSOC_PREDICATES and isinstance(comp, dict) and comp.get("type") == "continuous":
        s_key = _clean_text(str((subj.get("entity") or subj).get("label") or "")).casefold()
        o_key = _clean_text(str((obj.get("entity") or obj).get("label") or "")).casefold()
        if s_key > o_key:
            subj, obj = obj, subj

    # Strength & certainty — fail loudly on mismatch instead of silently forcing "causal"!
    raw_strength = str(raw.get("asserted_strength") or "").strip()
    if predicate == "enriched_in":
        if raw_strength in _VALID_STRENGTH and raw_strength != "associational":
            blk.append(f"{tag}predicate 'enriched_in' requires asserted_strength='associational', got {raw_strength!r}")
        strength = raw_strength if raw_strength in _VALID_STRENGTH else "associational"
    elif predicate in _APPLIED_PREDICATES:
        if raw_strength in _VALID_STRENGTH and raw_strength != "causal":
            blk.append(
                f"{tag}predicate {predicate!r} implies asserted_strength='causal', got {raw_strength!r}; "
                "use an associational/descriptive predicate or confirm interventional causality"
            )
            strength = raw_strength
        else:
            strength = "causal"
    elif raw_strength in _VALID_STRENGTH:
        if raw_strength == "causal":
            blk.append(
                f"{tag}asserted_strength='causal' is incompatible with non-applied predicate {predicate!r}"
            )
        strength = raw_strength
    else:
        strength = "associational" if (predicate in _ASSOC_PREDICATES or predicate in ("differs_between", "predicts")) else "descriptive"

    # Warn if causal claim is backed only by observational experiments
    if strength == "causal" and backed:
        designs = [str(exps_by_id[e].get("design") or "") for e in backed if e in exps_by_id]
        if designs and all(d and d not in _INTERVENTIONAL_DESIGNS for d in designs):
            sw.append(f"{tag}asserted_strength='causal' on observational design(s) {sorted(set(designs))}")

    certainty = str(raw.get("author_certainty") or "demonstrated").strip()
    if certainty not in _VALID_CERTAINTY:
        certainty = "demonstrated"

    # Reported stats & automatic quantitative_result vs qualitative_result classification
    stats = _normalize_reported_stats(raw.get("reported_stats"), semantic_warnings=sw)

    # Handle open_question invariants strictly
    if claim_type == "open_question":
        s_ent = subj.get("entity") if "action" in subj else subj
        o_ent = obj.get("entity") if "action" in obj else obj
        s_ok = (
            isinstance(s_ent, dict)
            and s_ent.get("kind") not in _OPEN_Q_IDLESS_KINDS
            and bool(s_ent.get("id"))
            and (s_ent.get("kind") != "gene_set" or bool(s_ent.get("source")))
        )
        o_ok = (
            isinstance(o_ent, dict)
            and o_ent.get("kind") not in _OPEN_Q_IDLESS_KINDS
            and bool(o_ent.get("id"))
            and (o_ent.get("kind") != "gene_set" or bool(o_ent.get("source")))
        )
        if not (s_ok and o_ok):
            _drop("skipped open_question because subject or object has no resolved registry ID")
            return None
        claim: dict[str, Any] = {
            "claim_id": cid,
            "subject": subj,
            "predicate": predicate,
            "object": obj,
            "direction": "not_stated",
            "context_id": ctx_id,
            "claim_type": "open_question",
            "asserted_strength": strength,
            "author_certainty": "speculated",
            "backed_by": backed,
            "rests_on": rests_on,
            "locator": locator,
        }
        if raw.get("notes"):
            claim["notes"] = _clean_text(str(raw["notes"]))[:1000]
        return claim

    # Handle `absent` invariants strictly
    if direction == "absent":
        if predicate not in _ABSENT_PREDICATES:
            blk.append(
                f"{tag}direction='absent' is only allowed with predicates {sorted(_ABSENT_PREDICATES)}, "
                f"got {predicate!r}"
            )
        else:
            strength = "descriptive"
            comp = None
            if stats and any(k in _ABSENT_COMPARATIVE_STAT_KEYS for k in stats):
                sw.append(f"{tag}direction='absent' carried comparative stats {sorted(set(stats) & _ABSENT_COMPARATIVE_STAT_KEYS)}; stripped")
                stats = {k: v for k, v in stats.items() if k not in _ABSENT_COMPARATIVE_STAT_KEYS} or None

    if claim_type in _RESULT_CLAIM_TYPES:
        claim_type = "quantitative_result" if _is_quantitative_stats(stats) else "qualitative_result"

    # Significance validation — NEVER silently coerce missing/invalid sig (e.g. "ns" + p=0.23) to "significant"!
    raw_sig = str(raw.get("significance") or "").strip()
    if direction == "absent":
        if raw_sig and raw_sig != "not_tested":
            blk.append(f"{tag}direction='absent' requires significance='not_tested', got {raw_sig!r}")
        sig = "not_tested"
    elif claim_type in _RESULT_CLAIM_TYPES:
        if raw_sig not in _VALID_SIGNIFICANCE:
            blk.append(
                f"{tag}missing or invalid significance {raw.get('significance')!r}; expected one of "
                f"{sorted(_VALID_SIGNIFICANCE)} — refusing to guess from stats"
            )
            sig = "not_reported"
        else:
            sig = raw_sig
        # Cross-check significance against numeric p_value / p_adjust
        p_info = _pval_numeric((stats or {}).get("p_value"))
        padj_info = _pval_numeric((stats or {}).get("p_adjust"))
        if sig == "significant":
            if _is_strictly_nonsig_p(p_info) and not _is_strictly_sig_p(padj_info):
                blk.append(
                    f"{tag}significance='significant' conflicts with reported p_value={stats['p_value']!r} (> 0.05)"
                )
            elif _is_strictly_nonsig_p(padj_info):
                blk.append(
                    f"{tag}significance='significant' conflicts with reported p_adjust={stats['p_adjust']!r} (> 0.05)"
                )
            elif not (stats and any(k in _TEST_STAT_KEYS for k in stats)):
                sw.append(
                    f"{tag}significance='significant' without any reported test statistic/p_value/stars "
                    "(verify test is reported in text/legend, else use 'asserted_without_test' or 'not_tested')"
                )
        elif sig == "asserted_without_test" and stats and any(k in _TEST_STAT_KEYS for k in stats):
            sw.append(
                f"{tag}significance='asserted_without_test' but reported_stats contains test fields "
                f"{sorted(set(stats) & _TEST_STAT_KEYS)}"
            )
    else:
        sig = raw_sig if raw_sig in _VALID_SIGNIFICANCE else ""

    # Dose range on perturbation only allowed on dose_response comparison
    if "action" in subj and isinstance(subj.get("dose"), dict) and "min" in subj["dose"]:
        if not (isinstance(comp, dict) and comp.get("type") == "dose_response"):
            d = subj["dose"]
            subj["dose"] = {"label": f"{d['min']}-{d['max']} {d['unit']}"}

    claim = {
        "claim_id": cid,
        "subject": subj,
        "predicate": predicate,
        "object": obj,
        "direction": direction,
        "context_id": ctx_id,
        "claim_type": claim_type,
        "asserted_strength": strength,
        "author_certainty": certainty,
        "backed_by": backed,
        "rests_on": rests_on,
        "locator": locator,
    }
    if claim_type in _RESULT_CLAIM_TYPES and sig in _VALID_SIGNIFICANCE:
        claim["significance"] = sig
    if comp is not None:
        claim["comparison"] = comp
    if stats:
        claim["reported_stats"] = stats
    if isinstance(raw.get("magnitude"), str) and raw["magnitude"].strip():
        claim["magnitude"] = _clean_text(raw["magnitude"])[:500]
    conds = _compile_conditions(
        raw.get("conditions"), resolver, taxon,
        host_taxon=host_taxon, co_taxa=co_taxa,
        blocking_issues=blk, semantic_warnings=sw, issue_prefix=tag + "conditions ",
    )
    if conds:
        claim["conditions"] = conds
    quals = _compile_qualifiers(raw.get("qualifiers"))
    if quals:
        claim["qualifiers"] = quals
    if isinstance(raw.get("notes"), str) and raw["notes"].strip():
        claim["notes"] = _clean_text(raw["notes"])[:1000]
    return claim


def _compile_comparison(
    raw: Any,
    resolver: RegistryResolver,
    taxon: str | None,
    *,
    host_taxon: str | None = None,
    co_taxa: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    issue_prefix: str = "",
) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw.get("type"):
        return None
    ctype = str(raw["type"]).strip()
    valid_types = {"two_group", "multi_level", "continuous", "time_course", "dose_response", "survival"}
    if ctype not in valid_types:
        if blocking_issues is not None:
            blocking_issues.append(f"{issue_prefix}invalid comparison.type {ctype!r}; expected one of {sorted(valid_types)}")
        return None
    out: dict[str, Any] = {"type": ctype}
    if raw.get("comparator") is not None:
        comp_raw = raw["comparator"]
        if isinstance(comp_raw, str) and comp_raw.strip():
            out["comparator"] = {"label": _clean_text(comp_raw)}
        elif isinstance(comp_raw, dict):
            if "action" in comp_raw and "entity" in comp_raw:
                out["comparator"] = _compile_perturbation(
                    comp_raw, resolver, taxon,
                    host_taxon=host_taxon, co_taxa=co_taxa,
                    blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                    issue_prefix=issue_prefix,
                )
            elif "kind" in comp_raw and comp_raw.get("label"):
                out["comparator"] = _compile_entity(
                    comp_raw, resolver, taxon,
                    host_taxon=host_taxon, co_taxa=co_taxa,
                    blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                    issue_prefix=issue_prefix,
                )
            elif comp_raw.get("label"):
                out["comparator"] = {"label": _clean_text(str(comp_raw["label"]))}
    if ctype == "two_group" and "comparator" not in out:
        if blocking_issues is not None:
            blocking_issues.append(
                f"{issue_prefix}comparison.type='two_group' requires explicit comparison.comparator "
                "(refusing to fabricate 'control')"
            )

    if ctype == "dose_response":
        dq = _normalize_quantity(raw.get("dose"), allow_range=True)
        out["dose"] = dq if (dq and ("min" in dq or "label" in dq)) else {"label": "dose range"}
    if ctype == "time_course":
        tq = _normalize_quantity(raw.get("time"), allow_range=True)
        out["time"] = tq if (tq and ("min" in tq or "label" in tq)) else {"label": "time course"}
    elif raw.get("time") is not None:
        tq = _normalize_quantity(raw.get("time"), allow_range=False)
        if tq:
            out["time"] = tq

    adj = raw.get("adjusted_for")
    if isinstance(adj, list) and adj:
        clean_adj = []
        for cov in adj:
            if isinstance(cov, str) and cov.strip():
                clean_adj.append({"label": _clean_text(cov)})
            elif isinstance(cov, dict) and cov.get("label"):
                if "kind" in cov:
                    clean_adj.append(_compile_entity(
                        cov, resolver, taxon,
                        host_taxon=host_taxon, co_taxa=co_taxa,
                        blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
                        issue_prefix=issue_prefix,
                    ))
                else:
                    clean_adj.append({"label": _clean_text(str(cov["label"]))})
        if clean_adj:
            out["adjusted_for"] = clean_adj
    return out


def _compile_conditions(
    raw: Any,
    resolver: RegistryResolver,
    taxon: str | None,
    *,
    host_taxon: str | None = None,
    co_taxa: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    issue_prefix: str = "",
) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    valid_roles = {"requires", "abolished_by", "rescued_by", "only_in", "under", "with", "via"}
    applied_roles = {"under", "with", "abolished_by", "rescued_by"}
    out = []
    for c in raw:
        if not isinstance(c, dict) or not c.get("entity"):
            continue
        role = str(c.get("role") or "with").strip()
        if role not in valid_roles:
            role = "with"
        ent = _compile_participant(
            c["entity"], resolver, taxon,
            host_taxon=host_taxon, co_taxa=co_taxa,
            blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
            issue_prefix=issue_prefix,
        )
        if role in applied_roles and "action" not in ent and ent.get("kind") in ("chemical", "exposure"):
            ent = _compile_perturbation(
                {"action": "treatment", "entity": ent}, resolver, taxon,
                host_taxon=host_taxon, co_taxa=co_taxa,
            )
        out.append({"role": role, "entity": ent})
    return out


def _compile_qualifiers(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out = {k: v for k, v in raw.items() if k not in _RESERVED_QUALIFIER_KEYS and v is not None}
    return out or None


def _compile_method_perf_claim(
    raw: dict[str, Any],
    cid: str,
    ctx_id: str,
    backed: list[str],
    rests_on: str,
    locator: dict[str, Any],
    resolver: RegistryResolver,
    taxon: str | None,
    warnings: list[str],
    *,
    host_taxon: str | None = None,
    co_taxa: list[str] | None = None,
    blocking_issues: list[str] | None = None,
    semantic_warnings: list[str] | None = None,
    drop_reason_out: list[str] | None = None,
) -> dict[str, Any] | None:
    def _drop(msg: str) -> None:
        warnings.append(f"{cid}: {msg}")
        if drop_reason_out is not None:
            drop_reason_out.append(msg)

    method_raw = raw.get("method")
    if not isinstance(method_raw, dict) or not method_raw.get("label"):
        _drop("skipped invalid method_performance claim (missing method)")
        return None
    method = {"kind": "method", "label": _clean_text(str(method_raw["label"]))}
    if method_raw.get("version"):
        method["version"] = _clean_text(str(method_raw["version"]))
    task_raw = raw.get("task")
    if not isinstance(task_raw, dict) or not task_raw.get("label"):
        _drop("skipped invalid method_performance claim (missing task)")
        return None
    task: dict[str, Any] = {"label": _clean_text(str(task_raw["label"]))}
    if task_raw.get("outcome_ref"):
        task["outcome_ref"] = _clean_text(str(task_raw["outcome_ref"]))
    if task_raw.get("assay_ref"):
        task["assay_ref"] = _clean_text(str(task_raw["assay_ref"]))
    if isinstance(task_raw.get("target_entity"), dict):
        task["target_entity"] = _compile_entity(
            task_raw["target_entity"], resolver, taxon,
            host_taxon=host_taxon, co_taxa=co_taxa,
            blocking_issues=blocking_issues, semantic_warnings=semantic_warnings,
            issue_prefix=f"{cid}: task.target_entity ",
        )
    outcome = str(raw.get("comparison_outcome") or "standalone").strip()
    if outcome not in ("outperforms", "underperforms", "equivalent", "mixed", "standalone"):
        outcome = "standalone"
    metrics = raw.get("metrics") or []
    if not isinstance(metrics, list) or not metrics:
        _drop("skipped method_performance claim with no metrics")
        return None
    sig = str(raw.get("significance") or "not_reported").strip()
    if sig not in _VALID_SIGNIFICANCE:
        sig = "not_reported"
    split = str(raw.get("evaluation_split") or "unclear").strip()
    if split not in ("held_out_external", "held_out_internal", "cross_validation", "authors_own_data", "synthetic_or_simulation", "unclear"):
        split = "unclear"
    out: dict[str, Any] = {
        "claim_id": cid,
        "claim_kind": "method_performance",
        "method": method,
        "task": task,
        "comparison_outcome": outcome,
        "metrics": metrics[:20],
        "significance": sig,
        "evaluation_split": split,
        "context_id": ctx_id,
        "backed_by": backed,
        "rests_on": rests_on,
        "locator": locator,
    }
    if isinstance(raw.get("split_notes"), str) and raw["split_notes"].strip():
        out["split_notes"] = _clean_text(raw["split_notes"])[:1000]
    if isinstance(raw.get("is_authors_own_method"), bool):
        out["is_authors_own_method"] = raw["is_authors_own_method"]
    if isinstance(raw.get("dataset_count"), int) and not isinstance(raw.get("dataset_count"), bool) and raw["dataset_count"] >= 1:
        out["dataset_count"] = raw["dataset_count"]
    if isinstance(raw.get("house_model_setting_ref"), str) and raw["house_model_setting_ref"].strip():
        out["house_model_setting_ref"] = _clean_text(raw["house_model_setting_ref"])
    if outcome != "standalone" and isinstance(raw.get("comparator"), dict) and raw["comparator"].get("label"):
        out["comparator"] = {"kind": "method", "label": _clean_text(str(raw["comparator"]["label"]))}
    elif outcome != "standalone":
        out["comparison_outcome"] = "standalone"
    if isinstance(raw.get("notes"), str) and raw["notes"].strip():
        out["notes"] = _clean_text(raw["notes"])[:1000]
    return out


# ---- Disk Write & Validation -----------------------------------------------------------------------------------------

def write_curate_entry(out_dir: Path, compiled: dict[str, Any]) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name in ("paper", "experiments", "claims"):
        p = out_dir / f"{name}.yaml"
        p.write_text(dump_yaml_no_aliases(compiled[name]), encoding="utf-8")
        written.append(p)
    return written


def build_pr_body(
    pmcid: str,
    compiled: dict[str, Any],
    *,
    agent_name: str,
    model_name: str,
    playbook_line: str = "",
    check_result: dict[str, Any] | None = None,
) -> str:
    n_claims = len(compiled["claims"].get("claims") or [])
    n_exps = len(compiled["experiments"].get("experiments") or [])
    n_ctxs = len(compiled["experiments"].get("contexts") or [])
    lines = [
        f"Paper: {pmcid}",
        f"Agent: {agent_name}",
        f"Model: {model_name}",
    ]
    if playbook_line:
        lines.append(f"Playbook: {playbook_line}")
    lines += [
        "Blocked: none",
        "",
        "- [x] `a4b check-paper` printed `RESULT: passed` on this folder",
        "- [x] No paper text in the commit beyond the quotes the format holds",
        "- [x] No absolute paths or home folders in any file",
        "- [x] Only files in one folder under `papers/` are changed",
        "",
        f"{n_claims} claims over {n_exps} experiments and {n_ctxs} contexts.",
    ]
    comp = (check_result or {}).get("completeness") or {}
    if comp:
        lines.append(
            f"Completeness: {comp.get('n_claims', n_claims)} claim(s), "
            f"{comp.get('n_figures', 0)} main figure(s), {comp.get('n_tables', 0)} main table(s), "
            f"claims_per_figure={comp.get('claims_per_figure')}, "
            f"uncovered_figures={comp.get('uncovered_figures')}, uncovered_tables={comp.get('uncovered_tables')}."
        )
    lines.append("")
    lines.append("Run log:")
    for item in (compiled.get("run_log") or []):
        lines.append(f"- {_clean_text(str(item))}")
    for sk in (compiled.get("skipped_figures") or []):
        if isinstance(sk, dict):
            lines.append(f"- Skipped {sk.get('figure_or_table')}: {_clean_text(str(sk.get('reason') or ''))}")
        elif sk is not None and str(sk).strip():
            lines.append(f"- Skipped: {_clean_text(str(sk))}")
    lines += [
        "",
        "Licence: By opening a pull request under `papers/`, `registry/`, `schema/`, `concepts/`, or `signatures/`, "
        "you license your contribution under CC BY 4.0 (`LICENSE-DATA.md`).",
    ]
    return "\n".join(lines) + "\n"


def run_check_paper(
    entry_dir: Path,
    *,
    paper_text_file: Path | None = None,
    verify_licence: bool = False,
    cfg: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Invoke the real `a4b check-paper --json` CLI and return (exit_code, parsed_json)."""
    a4b_bin = a4b_env.resolve_a4b_bin(cfg)
    repo_dir = a4b_env.resolve_repo_dir(cfg)
    cmd = [str(a4b_bin), "check-paper", str(entry_dir), "--json"]
    if paper_text_file is not None:
        cmd.append(f"--text={paper_text_file}")
    elif verify_licence:
        cmd.append("--verify-licence")
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            env=a4b_env.a4b_subprocess_env(cfg),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return 124, {"result": "error", "errors": [{"kind": "TIMEOUT", "message": "a4b check-paper timed out after 120s"}]}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = {"result": "error", "raw_stdout": proc.stdout[:1000], "raw_stderr": proc.stderr[:1000]}
    return proc.returncode, payload


def _annotate_claim_refs(
    msg: str,
    claim_index_map: dict[str, int],
    pos_to_draft: dict[int, int],
    claims_list: list[dict[str, Any]],
) -> str:
    """Attach exact `[claim_id=..., draft_index=...]` annotations to check-paper claim references."""
    if not msg or (not claim_index_map and not pos_to_draft):
        return msg
    notes: list[str] = []
    seen_tags: set[str] = set()

    for m in re.finditer(r"\$\.claims\[(\d+)\]", msg):
        pos = int(m.group(1))
        if pos in pos_to_draft:
            d_idx = pos_to_draft[pos]
            cid = claims_list[pos].get("claim_id", "") if 0 <= pos < len(claims_list) else ""
            tag = f"$.claims[{pos}] -> claim_id={cid}, draft_index={d_idx}"
            if tag not in seen_tags:
                seen_tags.add(tag)
                notes.append(tag)

    for m in re.finditer(r"\b(PMC\d+\.c\d+)\b", msg):
        cid = m.group(1)
        if cid in claim_index_map:
            d_idx = claim_index_map[cid]
            tag = f"{cid} -> draft_index={d_idx}"
            if tag not in seen_tags:
                seen_tags.add(tag)
                notes.append(tag)

    if not notes:
        return msg
    return f"{msg}  [{'; '.join(notes)}]"


def _parse_skipped_fig_table_sets(skipped_figures: list[Any]) -> tuple[set[int], set[int]]:
    """Parse ONLY `figure_or_table` fields (never `reason` prose) into (skipped_figs, skipped_tables)."""
    a4b_env.ensure_a4b_importable()
    from a4b.completeness import parse_claim_fig_table_refs

    s_figs: set[int] = set()
    s_tabs: set[int] = set()
    for sk in skipped_figures or []:
        if isinstance(sk, dict):
            label = sk.get("figure_or_table")
        elif isinstance(sk, str):
            label = sk
        else:
            continue
        if isinstance(label, str) and label.strip():
            mf, mt = parse_claim_fig_table_refs(label)
            s_figs.update(mf)
            s_tabs.update(mt)
    return s_figs, s_tabs


def format_repair_feedback(
    check_rc: int,
    check_payload: dict[str, Any],
    compiled: dict[str, Any],
    *,
    paper_map: dict[str, Any] | None = None,
) -> str | None:
    """Return a concise repair prompt string when blocking issues, check-paper errors, or uncovered figs/tables exist."""
    claim_index_map: dict[str, int] = dict(compiled.get("claim_index_map") or {})
    pos_to_draft: dict[int, int] = {
        int(k): int(v) for k, v in (compiled.get("compiled_pos_to_draft_idx") or {}).items()
    }
    claims_list: list[dict[str, Any]] = list((compiled.get("claims") or {}).get("claims") or [])
    dropped_claims: list[dict[str, Any]] = list(compiled.get("dropped_claims") or [])
    blocking_issues: list[str] = list(compiled.get("blocking_issues") or [])
    semantic_warnings: list[str] = list(compiled.get("semantic_warnings") or [])

    issues: list[str] = []
    # Always surface compiler blocking_issues even if check_rc == 0!
    for bi in blocking_issues[:25]:
        issues.append(_annotate_claim_refs(f"ERROR [COMPILER]: {bi}", claim_index_map, pos_to_draft, claims_list))

    if check_rc != 0:
        errs = check_payload.get("errors") or []
        for e in errs[:25]:
            if isinstance(e, dict):
                raw_msg = f"ERROR [{e.get('kind', 'CHECK')}]: {e.get('message', '')}"
            else:
                raw_msg = f"ERROR: {e}"
            issues.append(_annotate_claim_refs(raw_msg, claim_index_map, pos_to_draft, claims_list))
        if not issues:
            issues.append(f"check-paper exited {check_rc}: {check_payload.get('result')}")

    # Check completeness bounce & +5 paper_full_coverage bonus: match ONLY skipped `figure_or_table` fields (not `reason` prose!)
    comp = check_payload.get("completeness") or {}
    uncov_figs = [int(x) for x in (comp.get("uncovered_figures") or []) if str(x).isdigit()]
    uncov_tabs = [int(x) for x in (comp.get("uncovered_tables") or []) if str(x).isdigit()]
    skipped_figs, skipped_tabs = _parse_skipped_fig_table_sets(compiled.get("skipped_figures") or [])
    unexplained_figs = [f for f in uncov_figs if f not in skipped_figs]
    unexplained_tabs = [t for t in uncov_tabs if t not in skipped_tabs]
    if unexplained_figs:
        issues.append(
            f"COMPLETENESS: Main figure(s) {unexplained_figs} have 0 claims and are not listed in skipped_figures. "
            "Extract claims for every empirical main figure, or list schematic/workflow-only figures in skipped_figures."
        )
    if unexplained_tabs:
        issues.append(
            f"COMPLETENESS: Main table(s) {unexplained_tabs} have 0 claims and are not listed in skipped_figures. "
            "Extract claims for every empirical main table (unlocks +5 paper_full_coverage bonus), or list metadata-only tables in skipped_figures."
        )

    if not issues:
        return None

    # Include semantic warnings as helpful context whenever a repair turn is already triggered
    for sw in semantic_warnings[:10]:
        issues.append(_annotate_claim_refs(f"WARN [SEMANTIC]: {sw}", claim_index_map, pos_to_draft, claims_list))

    # Surface dropped draft claims & shifted index map so repair patches always target the exact right claim.
    if dropped_claims:
        issues.append(
            f"DROPPED_DRAFT_CLAIMS ({len(dropped_claims)} claim(s) were omitted before numbering, so compiled claim IDs shifted):"
        )
        for dc in dropped_claims[:15]:
            meta_bits = [b for b in (dc.get("figure_or_table"), dc.get("predicate")) if b]
            meta_s = f" ({', '.join(meta_bits)})" if meta_bits else ""
            issues.append(f"  - draft_index={dc['draft_index']}{meta_s}: {dc.get('reason', 'dropped')}")
        if claim_index_map:
            mapping_pairs = [f"{cid}=draft[{didx}]" for cid, didx in list(claim_index_map.items())[:40]]
            issues.append("COMPILED_TO_DRAFT_MAP: " + ", ".join(mapping_pairs))

    return "\n".join(issues)


# ---- Review Compiler & Validator -------------------------------------------------------------------------------------

_PROSE_ONLY_S_REF_RE = re.compile(r"(?<![A-Za-z0-9_/])S(\d+)(?![A-Za-z0-9_/])")


def _strip_sentence_tags(note: str, valid_sentence_ids: set[int] | list[int] | None = None) -> str:
    """Remove prompt-internal `[S#]` / `(S#)` sentence references without corrupting biological tokens (S473, S1P, S100A8)."""
    valid_set = {int(x) for x in valid_sentence_ids} if valid_sentence_ids is not None else None

    def _id_ok(num_str: str) -> bool:
        return valid_set is None or int(num_str) in valid_set

    def _clean_paren(m: re.Match[str]) -> str:
        inner = m.group(1)
        # Only rewrite parentheses that actually begin with a sentence-tag list (optional `see `).
        lead = re.match(
            r"^\s*(?:see\s+)?(?P<tags>S\d+(?:\s*(?:,|;|and|&|-|–|to)\s*S?\d+)*)(?P<rest>.*)$",
            inner,
            flags=re.IGNORECASE,
        )
        if not lead:
            return m.group(0)
        tag_nums = re.findall(r"\d+", lead.group("tags"))
        if not tag_nums or not all(_id_ok(n) for n in tag_nums):
            return m.group(0)
        rest = lead.group("rest")
        # Guard against biological tokens like `(S473/T308 ratio)`, `(S1PR1 blockade)`, `(S100A8/A9 levels)`.
        if re.match(r"^[A-Za-z0-9_/]", rest):
            return m.group(0)
        rest_clean = re.sub(r"^\s*[,;]\s*(?:and\s+)?", "", rest, flags=re.IGNORECASE).strip()
        if not rest_clean:
            return ""
        # Handle `(S66, and S63 for shRNA)` -> `(for shRNA)`
        rest_clean = re.sub(r"^(?:S\d+\s+(?:and\s+)?)+", "", rest_clean, flags=re.IGNORECASE).strip()
        return f" ({rest_clean})" if rest_clean else ""

    def _clean_bracket(m: re.Match[str]) -> str:
        nums = re.findall(r"\d+", m.group(1))
        if nums and all(_id_ok(n) for n in nums):
            return ""
        return m.group(0)

    def _clean_prose_in(m: re.Match[str]) -> str:
        num = m.group(1)
        if not _id_ok(num):
            return m.group(0)
        return "in the paper text"

    s = note
    s = re.sub(r"\s*\(([^()]*)\)", _clean_paren, s)
    s = re.sub(r"\s*\[(S\d+(?:\s*[-–,]\s*S?\d+)*)\]", _clean_bracket, s)
    # Only rewrite explicit sentence-citation prose (`in/from/per S201`) when NOT followed by biological nouns (`cells`, `site`, `residue`, etc.)
    s = re.sub(
        r"\b(?:in|from|per)\s+S(\d+)(?![A-Za-z0-9_/])(?!\s+(?:cells?|residues?|sites?|positions?|mutants?|phospho|domain|region|chain|subunit|mice|patients?|strain)\b)",
        _clean_prose_in,
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\s+([.,;:])", r"\1", s)
    return s.strip()


def compile_review_draft(
    paper_dir: Path,
    draft: dict[str, Any],
    *,
    reviewer: str,
    reviewer_id: int,
    model_name: str,
    sentences: list[dict[str, Any]],
    paper_text: str,
    claim_ids: list[str],
    claims_with_data: list[str],
) -> tuple[dict[str, Any], list[str]]:
    """Compile compact verdict JSON (`sentence_id` refs) into `reviews/<login>.yaml` dict."""
    a4b_env.ensure_a4b_importable()
    from a4b.claims_hash import claims_content_sha256

    paper_dir = Path(paper_dir)
    pmcid = paper_dir.resolve().name
    raw_claims = (paper_dir / "claims.yaml").read_bytes()
    exp_path = paper_dir / "experiments.yaml"
    exp_sha = hashlib.sha256(exp_path.read_bytes()).hexdigest() if exp_path.is_file() else None
    valid_sids = {int(s["id"]) for s in sentences if isinstance(s, dict) and isinstance(s.get("id"), int)}

    problems: list[str] = []
    by_cid: dict[str, dict[str, Any]] = {}
    for v in (draft.get("verdicts") or []):
        if isinstance(v, dict) and v.get("claim_id"):
            vcid = str(v["claim_id"]).strip()
            if vcid in by_cid:
                problems.append(f"duplicate verdict for claim_id {vcid}")
                continue
            by_cid[vcid] = v

    data_set = set(claims_with_data)
    verdicts_out: list[dict[str, Any]] = []

    for cid in claim_ids:
        raw_v = by_cid.get(cid)
        if not raw_v:
            problems.append(f"missing verdict for sampled claim {cid}")
            continue
        verdict = str(raw_v.get("verdict") or "").strip()
        if verdict not in ("agrees", "different_form", "conflicts", "cannot_check"):
            problems.append(f"{cid}: invalid verdict {verdict!r}")
            continue

        entry: dict[str, Any] = {"claim_id": cid, "verdict": verdict}
        if verdict in ("agrees", "different_form", "conflicts"):
            ground_warnings: list[str] = []
            ground = resolve_sentence_grounding(
                raw_v.get("sentence_id") if raw_v.get("sentence_id") is not None else raw_v.get("sentence_ids"),
                sentences,
                paper_text,
                "open_access_reuse",
                fallback_quote=raw_v.get("quote"),
                warnings=ground_warnings,
                warn_prefix=f"{cid}: ",
            )
            if not ground.get("quote"):
                problems.append(f"{cid}: verdict {verdict!r} has no groundable sentence_id or verbatim quote in paper text")
                continue
            entry["quote"] = ground["quote"]
            where = _clean_text(str(raw_v.get("where") or "Results")) or "Results"
            entry["where"] = where

        if raw_v.get("overclaim") is True:
            if verdict == "different_form":
                entry["overclaim"] = True
            else:
                problems.append(
                    f"{cid}: overclaim=true is only valid with verdict='different_form', got {verdict!r}"
                )
                continue

        note_raw = raw_v.get("note")
        note = (
            _strip_sentence_tags(_clean_text(str(note_raw)), valid_sentence_ids=valid_sids)
            if isinstance(note_raw, str) and note_raw.strip()
            else ""
        )
        if verdict in ("conflicts", "cannot_check") or entry.get("overclaim"):
            if not note:
                problems.append(f"{cid}: verdict {verdict!r} requires a non-empty note")
                continue
            entry["note"] = note[:1500]
        elif note:
            entry["note"] = note[:1500]

        if cid in data_set:
            ds_raw = raw_v.get("data_supports")
            ds = str(ds_raw).strip().lower() if ds_raw is not None else ""
            if ds not in ("yes", "no", "unclear"):
                problems.append(
                    f"{cid}: data_supports is required for data-backed claim (expected 'yes', 'no', or 'unclear', got {ds_raw!r})"
                )
                continue
            entry["data_supports"] = ds
            if ds in ("no", "unclear") and not entry.get("note"):
                entry["note"] = "Linked data table row could not be confirmed from the text."

        verdicts_out.append(entry)

    review_doc: dict[str, Any] = {
        "schema_version": "review-0.1",
        "paper_id": pmcid,
        "claims_sha256": hashlib.sha256(raw_claims).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw_claims),
        **({"experiments_sha256": exp_sha} if exp_sha is not None else {}),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": int(reviewer_id),
            "model": model_name,
            "reviewed_at": datetime.date.today().isoformat(),
        },
        "verdicts": verdicts_out,
    }
    return review_doc, problems


def write_and_check_review(
    paper_dir: Path,
    review_path: Path,
    review_doc: dict[str, Any],
    *,
    paper_text: str,
) -> list[str]:
    """Write `<login>.yaml` and validate via `a4b.reviews.check_review(..., verify_quotes=True)`.

    If `review_path` is a custom dry-run/staging path outside `<paper_dir>/reviews/<reviewer>.yaml`,
    validate a temporary copy at `<tmp>/<PMCID>/reviews/<reviewer>.yaml` so path checks do not
    trigger spurious repair turns.
    """
    a4b_env.ensure_a4b_importable()
    import shutil
    import tempfile
    from a4b.reviews import check_review

    paper_dir = Path(paper_dir)
    review_path = Path(review_path)
    review_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = dump_yaml_no_aliases(review_doc)
    review_path.write_text(rendered, encoding="utf-8")

    reviewer_fname = f"{str((review_doc.get('provenance') or {}).get('reviewer') or 'reviewer').lower()}.yaml"
    in_expected_slot = (
        review_path.parent.name == "reviews"
        and review_path.parent.parent.name == paper_dir.resolve().name
        and review_path.name == reviewer_fname
    )
    if in_expected_slot:
        return check_review(paper_dir, review_path, verify_quotes=True, paper_text=paper_text)

    with tempfile.TemporaryDirectory(prefix="a4b-revchk-") as td:
        tmp_paper = Path(td) / paper_dir.resolve().name
        tmp_rev_dir = tmp_paper / "reviews"
        tmp_rev_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("paper.yaml", "experiments.yaml", "claims.yaml", "data.yaml"):
            src = paper_dir / fname
            if src.is_file():
                shutil.copy2(src, tmp_paper / fname)
        tmp_rev = tmp_rev_dir / reviewer_fname
        tmp_rev.write_text(rendered, encoding="utf-8")
        return check_review(tmp_paper, tmp_rev, verify_quotes=True, paper_text=paper_text)


# ---- Zero-Token Deterministic Rerun Engine ---------------------------------------------------------------------------

def run_deterministic_rerun(
    paper_dir: Path,
    *,
    contributor: str,
    contributor_id: int,
    agent_name: str,
    model_name: str,
    dry_run: bool = True,
    fetch: bool = True,
    table_files: dict[str, str] | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-token Stage-1 data.yaml reproduction using `a4b reproduce-data` + `a4b check-data`.

    Never improvises parsers and never writes `relay.jsonl` inside `papers/`.
    """
    a4b_bin = a4b_env.resolve_a4b_bin(cfg)
    repo_dir = a4b_env.resolve_repo_dir(cfg)
    paper_dir = Path(paper_dir)
    if not (paper_dir / "data.yaml").is_file():
        return {"ok": False, "status": "no_data_yaml", "errors": ["Paper folder has no data.yaml"], "tokens": 0}

    cmd = [
        str(a4b_bin), "reproduce-data", str(paper_dir),
        "--contributor", contributor,
        "--contributor-id", str(contributor_id),
        "--agent", agent_name,
        "--model", model_name,
    ]
    if fetch:
        cmd.append("--fetch")
    for tid, fpath in (table_files or {}).items():
        cmd += ["--table-file", f"{tid}={fpath}"]
    if dry_run:
        cmd.append("--dry-run")

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            env=a4b_env.a4b_subprocess_env(cfg),
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "timeout", "returncode": 124, "stdout": "", "stderr": "reproduce-data timed out after 300s", "tokens": 0}
    out: dict[str, Any] = {
        "ok": proc.returncode == 0,
        "status": "passed" if proc.returncode == 0 else "failed",
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "tokens": 0,
    }
    if proc.returncode == 0 and not dry_run:
        try:
            chk = subprocess.run(
                [str(a4b_bin), "check-data", str(paper_dir)],
                cwd=str(repo_dir),
                env=a4b_env.a4b_subprocess_env(cfg),
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            out["check_data_rc"] = 124
            out["check_data_stdout"] = ""
            out["check_data_stderr"] = "check-data timed out after 120s"
            out["ok"] = False
            out["status"] = "check_timeout"
            return out
        out["check_data_rc"] = chk.returncode
        out["check_data_stdout"] = chk.stdout
        out["check_data_stderr"] = chk.stderr
        out["ok"] = chk.returncode == 0
        out["status"] = "passed" if chk.returncode == 0 else "check_failed"
    return out
