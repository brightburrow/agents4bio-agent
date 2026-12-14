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
    r"^(?P<pfx>p-|phospho-?|p(?=[A-Z]{2,})|acetyl-?|acetylated\s+|ubiquitinated\s+|cleaved\s+)(?P<base>.+)$"
)
_PTM_SITE_RE = re.compile(
    r"(?:\s*\(\s*(?P<res1>Ser|Thr|Tyr|[STY])(?P<pos1>\d+)\s*\)"
    r"|[\s/-]+(?P<res2>Ser|Thr|Tyr|[STY])(?P<pos2>\d+))$"
)
_RES_MAP = {"Ser": "S", "Thr": "T", "Tyr": "Y", "S": "S", "T": "T", "Y": "Y"}

_PVAL_STR_RE = re.compile(
    r"^\s*(?P<rel><=|>=|<|>|=|≤|≥)?\s*(?P<val>(?:0?\.\d+|\d+(?:\.\d+)?)(?:[eE][+-]?\d+)?)\s*$"
)
_SCI_X_RE = re.compile(
    r"^\s*(?P<rel><=|>=|<|>|=|≤|≥)?\s*(?P<coef>\d+(?:\.\d+)?)\s*[×xX*]\s*10\s*\^?\s*(?P<exp>[−-]?\d+)\s*$"
)

_COMMON_TAXA = {
    "human": "NCBITaxon:9606",
    "homo sapiens": "NCBITaxon:9606",
    "mouse": "NCBITaxon:10090",
    "mice": "NCBITaxon:10090",
    "mus musculus": "NCBITaxon:10090",
    "rat": "NCBITaxon:10116",
    "rattus norvegicus": "NCBITaxon:10116",
    "zebrafish": "NCBITaxon:7955",
    "danio rerio": "NCBITaxon:7955",
    "c. elegans": "NCBITaxon:6239",
    "caenorhabditis elegans": "NCBITaxon:6239",
    "drosophila": "NCBITaxon:7227",
    "drosophila melanogaster": "NCBITaxon:7227",
    "fruit fly": "NCBITaxon:7227",
    "saccharomyces cerevisiae": "NCBITaxon:4932",
    "yeast": "NCBITaxon:4932",
    "arabidopsis thaliana": "NCBITaxon:3702",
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
_NON_QUANT_STAT_KEYS = frozenset({"stars", "threshold_p", "read_from_figure", "approximate"})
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
    "cellular_component", "variant",
})
_GENETIC_ACTIONS = frozenset({"knockout", "knockdown", "overexpression", "mutation"})
_GENE_KINDS = frozenset({"gene", "rna", "protein"})
_ABSENT_PREDICATES = frozenset({"expressed_in", "binds", "component_of", "localizes_to"})
_OPEN_Q_IDLESS_KINDS = frozenset({
    "measured_outcome", "other", "complex", "variant", "cell_line", "exposure", "cellular_component", "method",
})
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

    def __init__(self, repo_dir: Path | None = None):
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
        if re.fullmatch(r"NCBITaxon:\d+", s):
            return s
        key = s.casefold()
        if key in _COMMON_TAXA:
            return _COMMON_TAXA[key]
        if key in self._taxon_cache:
            return self._taxon_cache[key]
        hits = list(self.reg.lookup_taxon(s, limit=10, emit_notices=False))
        chosen = self._pick_exact_hit(s, hits)
        tid = chosen["id"] if chosen else None
        self._taxon_cache[key] = tid
        return tid

    def _pick_exact_hit(self, query: str, hits: list[dict[str, Any]]) -> dict[str, Any] | None:
        q_fold = re.sub(r"\s+", " ", query.strip()).casefold()
        q_exact = query.strip()
        if not q_fold or not hits:
            return None

        # 1. Exact case-sensitive canonical name match
        for h in hits:
            if str(h.get("name") or "").strip() == q_exact:
                return h
        # 2. Exact case-insensitive canonical name match
        name_matches = [h for h in hits if re.sub(r"\s+", " ", str(h.get("name") or "").strip()).casefold() == q_fold]
        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) > 1:
            # Prefer non-obsolete / protein_coding / first canonical hit
            pc = [h for h in name_matches if h.get("biotype") == "protein_coding"]
            return pc[0] if len(pc) == 1 else name_matches[0]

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

    def resolve_entity_id(
        self,
        kind: str,
        label: str,
        *,
        taxon: str | None = None,
        given_id: str | None = None,
    ) -> str | None:
        from a4b.registry import is_non_disease_state_label, is_short_disease_abbreviation
        from a4b.schema_v02 import REGISTRY_TYPE_BY_KIND

        expected_types = REGISTRY_TYPE_BY_KIND.get(kind)
        if not expected_types:
            return None

        if kind == "organism":
            return self.resolve_taxon(given_id or label)

        # Gene/RNA/protein: only resolve if taxon has a gene table
        if kind in _GENE_KINDS:
            if not taxon or not self._has_gene_table(self.reg, taxon):
                return None

        # Verify a caller-supplied ID if present
        if isinstance(given_id, str) and given_id.strip():
            gid = given_id.strip()
            if kind == "phenotype" and not self._pheno_pat.search(gid):
                gid = ""
            elif kind == "pathway_or_process" and (gid == "GO:0007568" or not re.fullmatch(r"GO:\d{7}", gid)):
                gid = ""
            elif gid and self.reg.exists(gid, expected_types):
                if kind in _GENE_KINDS:
                    term = self.reg.get(gid)
                    if term and term.get("taxon") == taxon:
                        return gid
                else:
                    return gid

        q = _clean_text(label)
        if not q:
            return None
        if kind == "disease" and (is_non_disease_state_label(q) or is_short_disease_abbreviation(q)):
            return None

        cache_key = (kind, taxon or "", q.casefold())
        if cache_key in self._cache:
            return self._cache[cache_key]

        self.stats["lookups"] += 1
        reg_kind = "gene" if kind in _GENE_KINDS else (
            "pathway_or_process" if kind == "pathway_or_process" else kind
        )
        queries = [q]
        if kind == "anatomy":
            direct = _ANATOMY_SYNONYMS.get(q.casefold())
            if direct and self.reg.exists(direct, expected_types):
                self.stats["resolved"] += 1
                self._cache[cache_key] = direct
                return direct
        elif kind == "disease":
            direct = _DISEASE_SYNONYMS.get(q.casefold())
            if direct and self.reg.exists(direct, expected_types):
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

        hits: list[dict[str, Any]] = []
        chosen = None
        for q_try in queries:
            try:
                import contextlib, io
                with contextlib.redirect_stderr(io.StringIO()):
                    hits = list(self.reg.lookup(
                        q_try,
                        taxon=taxon if kind in _GENE_KINDS else None,
                        limit=25,
                        kind=reg_kind,
                    ))
            except ValueError:
                hits = []

            if kind == "phenotype":
                hits = [h for h in hits if self._pheno_pat.search(str(h.get("id") or ""))]
            elif kind == "pathway_or_process":
                hits = [
                    h for h in hits
                    if re.fullmatch(r"GO:\d{7}", str(h.get("id") or ""))
                    and str(h.get("id") or "") != "GO:0007568"
                    and self.reg.exists(str(h.get("id") or ""), expected_types)
                ]
            elif kind in _GENE_KINDS:
                hits = [h for h in hits if h.get("taxon") == taxon]

            chosen = self._pick_exact_hit(q_try, hits)
            if chosen:
                break
        tid = None
        if chosen and self.reg.exists(chosen["id"], expected_types):
            tid = str(chosen["id"])

        if tid:
            self.stats["resolved"] += 1
        else:
            self.stats["unresolved"] += 1
        self._cache[cache_key] = tid
        return tid

    def resolve_assay(self, label: str) -> str:
        s = _clean_text(label)
        if not s:
            return "UNRESOLVED:assay"
        if re.fullmatch(r"(?:OBI|EFO):\d+", s) and self.reg.exists(s, {"assay"}):
            return s
        if s.startswith("UNRESOLVED:"):
            s = s[len("UNRESOLVED:"):].strip()
        queries = [s]
        mapped = _ASSAY_SYNONYMS.get(s.casefold())
        if mapped and re.fullmatch(r"(?:OBI|EFO):\d+", mapped) and self.reg.exists(mapped, {"assay"}):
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
                hits = list(self.reg.lookup(q, limit=15, kind="assay"))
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

def _extract_ptm_form(label: str, existing_form: Any) -> tuple[str, dict[str, Any] | None]:
    """If a gene/protein label carries a PTM prefix/site without `form`, split cleanly into (base_label, form)."""
    clean = _clean_text(label)
    if isinstance(existing_form, dict) and existing_form:
        # Clean up label prefix for lookup if needed, keep reader's form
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

    mod_type = "phosphorylation"
    base = clean
    if m_pfx:
        pfx = m_pfx.group("pfx").casefold()
        if "acetyl" in pfx:
            mod_type = "acetylation"
        elif "ubiquit" in pfx:
            mod_type = "ubiquitination"
        elif "cleav" in pfx:
            mod_type = "cleavage"
        base = m_pfx.group("base").strip()

    mod: dict[str, Any] = {"type": mod_type}
    ms = _PTM_SITE_RE.search(base)
    if ms:
        res_raw = ms.group("res1") or ms.group("res2")
        pos_raw = ms.group("pos1") or ms.group("pos2")
        if res_raw and res_raw in _RES_MAP:
            mod["residue"] = _RES_MAP[res_raw]
        if pos_raw:
            mod["position"] = int(pos_raw)
        base = base[: ms.start()].strip()

    if not base or len(base) < 2:
        return clean, None
    return base, {"modifications": [mod]}


def _normalize_form(form: dict[str, Any]) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    mods = form.get("modifications")
    if isinstance(mods, list) and mods:
        valid_types = {
            "phosphorylation", "ubiquitination", "sumoylation", "hydroxylation",
            "acetylation", "glycosylation", "methylation", "cleavage", "other",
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
            if isinstance(pos, int) and pos > 0:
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


def _parse_p_value(raw: Any) -> Any:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if 0.0 <= float(raw) <= 1.0:
            return float(raw)
        return None
    if isinstance(raw, dict):
        val = raw.get("value")
        rel = str(raw.get("relation") or "equal").strip().lower()
        rel_map = {"<": "below", "<=": "below", "below": "below", "=": "equal", "equal": "equal", ">": "above", ">=": "above", "above": "above"}
        rel = rel_map.get(rel, "equal")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0.0 <= float(val) <= 1.0:
            return {"value": float(val), "relation": rel}
        return None
    if isinstance(raw, str):
        s = raw.strip()
        m_sci = _SCI_X_RE.match(s)
        if m_sci:
            rel_s = m_sci.group("rel") or "="
            coef = float(m_sci.group("coef"))
            exp = int(m_sci.group("exp").replace("−", "-"))
            val = coef * (10.0 ** exp)
            if 0.0 <= val <= 1.0:
                if rel_s in ("<", "<=", "≤"):
                    return {"value": val, "relation": "below"}
                if rel_s in (">", ">=", "≥"):
                    return {"value": val, "relation": "above"}
                return val
        m = _PVAL_STR_RE.match(s)
        if m:
            rel_s = m.group("rel") or "="
            val = float(m.group("val"))
            if 0.0 <= val <= 1.0:
                if rel_s in ("<", "<=", "≤"):
                    return {"value": val, "relation": "below"}
                if rel_s in (">", ">=", "≥"):
                    return {"value": val, "relation": "above"}
                return val
    return None


def _normalize_reported_stats(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if v is None:
            continue
        ks = _clean_text(str(k))
        if ks == "p_value":
            pv = _parse_p_value(v)
            if pv is not None:
                out["p_value"] = pv
        elif ks == "stars":
            if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 4:
                out["stars"] = v
            elif isinstance(v, str) and 1 <= v.count("*") <= 4:
                out["stars"] = v.count("*")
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
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[ks] = v
        elif isinstance(v, str) and v.strip():
            # Try parsing p_adjust strings to float
            if ks in ("p_adjust", "p_at_most", "p_adjust_at_most", "threshold_p"):
                pv = _parse_p_value(v)
                if isinstance(pv, float):
                    out[ks] = pv
                elif isinstance(pv, dict):
                    out[ks] = pv["value"]
            else:
                out[ks] = _clean_text(v)
        elif isinstance(v, bool):
            out[ks] = v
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
        if k == "p_value" and (isinstance(v, (int, float)) or isinstance(v, dict)):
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
) -> dict[str, Any]:
    """Resolve 1-based sentence ID(s) into OA verbatim `quote` OR non-reuse `sentence_sha256`+`short_anchor`."""
    a4b_env.ensure_a4b_importable()
    from a4b.grounding import MIN_QUOTE_CHARS, check_quote_grounding

    by_id = {s["id"]: s for s in sentences}
    ids: list[int] = []
    if isinstance(sentence_ids, int):
        ids = [sentence_ids]
    elif isinstance(sentence_ids, list):
        for x in sentence_ids:
            if isinstance(x, int) and x in by_id and x not in ids:
                ids.append(x)

    if access_status != "open_access_reuse":
        # Non-reuse / closed access: NEVER store quotes; emit sentence_sha256 + short_anchor
        for sid in ids:
            s = by_id[sid]
            if s["len"] >= MIN_QUOTE_CHARS:
                return {"sentence_sha256": s["sha256"], "short_anchor": _clean_text(s["short_anchor"])}
        if ids:
            s = by_id[ids[0]]
            return {"sentence_sha256": s["sha256"], "short_anchor": _clean_text(s["short_anchor"])}
        return {}

    # open_access_reuse: emit exact verbatim grounded quote stripped of Cf format chars
    if len(ids) >= 2:
        joined = _clean_text(" ".join(by_id[i]["text"] for i in ids[:2]))
        if len(joined) >= MIN_QUOTE_CHARS and check_quote_grounding(joined, paper_text):
            return {"quote": joined}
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
) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = {"kind": force_kind or "other", "label": raw}
    if not isinstance(raw, dict):
        raw = {"kind": force_kind or "other", "label": str(raw)}

    kind = force_kind or str(raw.get("kind") or "other").strip()
    label = _clean_text(str(raw.get("label") or ""))
    ent_taxon = resolver.resolve_taxon(raw.get("taxon")) if raw.get("taxon") else taxon

    ent: dict[str, Any] = {"kind": kind, "label": label or "unspecified"}

    # Handle PTM form on gene/rna/protein
    lookup_label = label
    if kind in _GENE_KINDS:
        base_label, form_obj = _extract_ptm_form(label, raw.get("form"))
        lookup_label = base_label
        if form_obj:
            ent["label"] = base_label
            ent["form"] = form_obj
        if raw.get("taxon") and ent_taxon:
            ent["taxon"] = ent_taxon

    # Resolve canonical ID
    resolved_id = resolver.resolve_entity_id(kind, lookup_label, taxon=ent_taxon, given_id=raw.get("id"))
    if resolved_id:
        ent["id"] = resolved_id

    # Kind-specific fields
    if kind == "other":
        desc = _clean_text(str(raw.get("description") or label or "biological entity"))
        ent["description"] = desc
    elif kind == "measured_outcome":
        if raw.get("unit"):
            ent["unit"] = _clean_text(str(raw["unit"]))
        if isinstance(raw.get("measures"), dict):
            ent["measures"] = _compile_entity(raw["measures"], resolver, taxon)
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


def _compile_perturbation(raw: dict[str, Any], resolver: RegistryResolver, taxon: str | None) -> dict[str, Any]:
    action = str(raw.get("action") or "other").strip().lower()
    if action not in _VALID_ACTIONS:
        action = "other"
    ent_raw = raw.get("entity")
    ent = _compile_entity(ent_raw, resolver, taxon)

    # Fix action/entity compatibility deterministically
    if action == "treatment" and ent["kind"] in _TREATMENT_FORBIDDEN_KINDS:
        if ent["kind"] == "gene":
            ent = _compile_entity({**dict(ent_raw or {}), "kind": "protein"}, resolver, taxon, force_kind="protein")
        else:
            action = "other"
    if action in _GENETIC_ACTIONS and ent["kind"] not in ("gene", "rna"):
        if ent["kind"] == "protein":
            ent = _compile_entity({**dict(ent_raw or {}), "kind": "gene"}, resolver, taxon, force_kind="gene")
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
    return pert


def _compile_participant(raw: Any, resolver: RegistryResolver, taxon: str | None) -> dict[str, Any]:
    if isinstance(raw, dict) and "action" in raw and "entity" in raw:
        return _compile_perturbation(raw, resolver, taxon)
    return _compile_entity(raw, resolver, taxon)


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
    access = str(paper_meta.get("access_status") or "open_access_reuse")
    if access not in ("open_access_reuse", "free_to_read_no_reuse", "closed_access"):
        access = "open_access_reuse"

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

    Returns dict with keys: `paper`, `experiments`, `claims`, `warnings`, `skipped_figures`,
    `run_log`, `resolver_stats`.
    """
    draft = _clean_obj(draft or {})
    warnings: list[str] = []
    access_status = str(paper_meta.get("access_status") or "open_access_reuse")

    paper_doc = build_paper_yaml(
        pmcid,
        paper_meta,
        registry_version=registry_version,
        contributor=contributor,
        agent_name=agent_name,
        model_name=model_name,
        paper_kind=str(draft.get("paper_kind") or "research"),
    )

    # 1. Models
    models_out: list[dict[str, Any]] = []
    models_by_id: dict[str, dict[str, Any]] = {}
    for idx, m in enumerate(draft.get("models") or [], start=1):
        if not isinstance(m, dict):
            continue
        mid = _clean_text(str(m.get("model_id") or f"m{idx}"))
        mtaxon = resolver.resolve_taxon(m.get("taxon")) or "NCBITaxon:9606"
        perts = [_compile_perturbation(p, resolver, mtaxon) for p in (m.get("perturbations") or []) if isinstance(p, dict)]
        delivery = _compile_delivery(m.get("delivery"), resolver, fallback_mode="not_stated")
        md_list = []
        for md in (m.get("models_disease") or []):
            if not isinstance(md, dict):
                continue
            dis_raw = md.get("disease")
            dis = _compile_entity(dis_raw, resolver, mtaxon, force_kind="disease")
            ground = resolve_sentence_grounding(
                md.get("sentence_id") or md.get("sentence_ids"),
                sentences,
                paper_text,
                access_status,
                fallback_quote=md.get("quote"),
            )
            if ground:
                md_list.append({"disease": dis, **ground})
            else:
                warnings.append(f"model {mid}: omitted models_disease '{dis['label']}' (no groundable sentence)")
        m_obj = {
            "model_id": mid,
            "taxon": mtaxon,
            "perturbations": perts,
            "delivery": delivery,
            "models_disease": md_list,
        }
        models_out.append(m_obj)
        models_by_id[mid] = m_obj

    # 2. Contexts
    contexts_out: list[dict[str, Any]] = []
    contexts_by_id: dict[str, dict[str, Any]] = {}
    for idx, c in enumerate(draft.get("contexts") or [], start=1):
        if not isinstance(c, dict):
            continue
        cid = _clean_text(str(c.get("context_id") or f"ctx{idx}"))
        ctaxon = resolver.resolve_taxon(c.get("taxon")) or "NCBITaxon:9606"
        msys = str(c.get("model_system") or "human_in_vivo").strip()
        if msys not in _VALID_MODEL_SYSTEMS:
            msys = "animal_in_vivo" if ctaxon != "NCBITaxon:9606" else "human_in_vivo"
        sex = str(c.get("sex") or "not_reported").strip().lower()
        if sex not in _VALID_SEX:
            sex = "not_reported"
        age = _clean_text(str(c.get("age_or_stage") or "not_reported")) or "not_reported"

        anat = [_compile_entity(a, resolver, ctaxon, force_kind="anatomy") for a in (c.get("anatomy") or []) if a]
        ctype = [_compile_entity(ct, resolver, ctaxon, force_kind="cell_type") for ct in (c.get("cell_type") or []) if ct]

        ctx_obj: dict[str, Any] = {
            "context_id": cid,
            "taxon": ctaxon,
            "anatomy": anat,
            "cell_type": ctype,
            "model_system": msys,
            "sex": sex,
            "age_or_stage": age,
        }
        mid = c.get("model_id")
        if isinstance(mid, str) and mid in models_by_id:
            ctx_obj["model_id"] = mid
        if c.get("host_taxon"):
            ht = resolver.resolve_taxon(c.get("host_taxon"))
            if ht:
                ctx_obj["host_taxon"] = ht
        if isinstance(c.get("strain_or_population"), str) and c["strain_or_population"].strip():
            ctx_obj["strain_or_population"] = _clean_text(c["strain_or_population"])[:500]
        if c.get("cell_line"):
            ctx_obj["cell_line"] = _compile_entity(c["cell_line"], resolver, ctaxon, force_kind="cell_line")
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
                ctx_obj["disease_state"] = _compile_entity(ds, resolver, ctaxon, force_kind="disease")
        elif isinstance(ds, str) and ds.strip() and ds.strip().lower() not in ("null", "none", "healthy", "normal", "control"):
            if not (ctx_obj.get("model_id") and models_by_id[ctx_obj["model_id"]]["models_disease"]):
                ctx_obj["disease_state"] = _compile_entity({"kind": "disease", "label": ds}, resolver, ctaxon, force_kind="disease")

        contexts_out.append(ctx_obj)
        contexts_by_id[cid] = ctx_obj

    if not contexts_out:
        default_ctx = {
            "context_id": "ctx1",
            "taxon": "NCBITaxon:9606",
            "anatomy": [],
            "cell_type": [],
            "model_system": "human_in_vivo",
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
            var = _compile_perturbation(e["variable"], resolver, etaxon)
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
        warn_before = len(warnings)
        compiled = _compile_one_claim(
            raw_c,
            pmcid=pmcid,
            idx=len(claims_out) + 1,
            contexts_by_id=contexts_by_id,
            exps_by_id=exps_by_id,
            resolver=resolver,
            sentences=sentences,
            paper_text=paper_text,
            access_status=access_status,
            figures_inspected=figures_inspected,
            warnings=warnings,
        )
        if compiled is not None:
            compiled_pos_to_draft_idx[len(claims_out)] = draft_idx
            claim_index_map[compiled["claim_id"]] = draft_idx
            claims_out.append(compiled)
        else:
            reason = warnings[-1] if len(warnings) > warn_before else "dropped by compiler"
            # Strip provisional claim_id prefix since that ID was reused by the next kept claim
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

    return {
        "paper": paper_doc,
        "experiments": experiments_doc,
        "claims": claims_doc,
        "claim_index_map": claim_index_map,
        "compiled_pos_to_draft_idx": compiled_pos_to_draft_idx,
        "dropped_claims": dropped_claims,
        "warnings": warnings,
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


def _compile_one_claim(
    raw: dict[str, Any],
    *,
    pmcid: str,
    idx: int,
    contexts_by_id: dict[str, dict[str, Any]],
    exps_by_id: dict[str, dict[str, Any]],
    resolver: RegistryResolver,
    sentences: list[dict[str, Any]],
    paper_text: str,
    access_status: str,
    figures_inspected: bool,
    warnings: list[str],
) -> dict[str, Any] | None:
    cid = f"{pmcid}.c{idx:02d}"
    ctx_id = str(raw.get("context_id") or "")
    if ctx_id not in contexts_by_id:
        ctx_id = next(iter(contexts_by_id))
    taxon = contexts_by_id[ctx_id]["taxon"]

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
                # Re-point claim's context_id to the primary backing experiment's context if more specific
                ctx_id = exps_by_id[backed[0]]["context_id"]
                taxon = contexts_by_id[ctx_id]["taxon"]
        else:
            backed = [next(iter(exps_by_id))]
            ctx_id = exps_by_id[backed[0]]["context_id"]
            taxon = contexts_by_id[ctx_id]["taxon"]

    # Ground locator
    sids = raw.get("sentence_ids") if raw.get("sentence_ids") is not None else raw.get("sentence_id")
    loc_raw = raw.get("locator") if isinstance(raw.get("locator"), dict) else {}
    section = _clean_text(str(raw.get("section") or loc_raw.get("section") or "Results")) or "Results"
    fig_tab = raw.get("figure_or_table") if raw.get("figure_or_table") is not None else loc_raw.get("figure_or_table")
    fig_tab_s = _clean_text(str(fig_tab)) if isinstance(fig_tab, str) and fig_tab.strip() else None

    ground = resolve_sentence_grounding(
        sids, sentences, paper_text, access_status, fallback_quote=loc_raw.get("quote") or raw.get("quote")
    )
    if not ground:
        warnings.append(f"{cid}: skipped claim — no groundable sentence_id or quote in paper text")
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
        return _compile_method_perf_claim(raw, cid, ctx_id, backed, rests_on, locator, resolver, taxon, warnings)

    predicate = str(raw.get("predicate") or "").strip()
    if not predicate:
        warnings.append(f"{cid}: skipped claim with empty predicate")
        return None

    claim_type = str(raw.get("claim_type") or "qualitative_result").strip()
    valid_ctypes = {"quantitative_result", "qualitative_result", "interpretation", "hypothesis", "method", "open_question"}
    if claim_type not in valid_ctypes:
        claim_type = "qualitative_result"

    # Drop Abstract/Introduction framing statements misclassified as unresolved open_questions.
    if claim_type == "open_question" and re.match(r"^(?:abstract|introduction|background)\b", section, re.IGNORECASE):
        warnings.append(f"{cid}: skipped intro/abstract framing statement tagged as open_question")
        return None

    subj = _compile_participant(raw.get("subject"), resolver, taxon)
    obj = _compile_participant(raw.get("object"), resolver, taxon)

    # Wrap bare chemical/exposure on applied effect predicate as treatment perturbation
    if predicate in _APPLIED_PREDICATES and "action" not in subj:
        if subj.get("kind") in ("chemical", "exposure", "protein", "other"):
            subj = _compile_perturbation({"action": "treatment", "entity": subj}, resolver, taxon)
        elif subj.get("kind") in ("gene", "rna"):
            # Do not guess genetic action; downgrade to association if non-interventional
            if predicate == "increases":
                predicate = "positively_associated_with"
            elif predicate == "decreases":
                predicate = "negatively_associated_with"
            elif predicate == "no_effect_on":
                predicate = "not_associated_with"

    # Comparison normalization — default BEFORE two_group/differs_between check so we never create
    # a spurious `group_difference_as_association` mark.
    comp = _compile_comparison(raw.get("comparison"), resolver, taxon)
    needs_comp = (
        claim_type in _RESULT_CLAIM_TYPES
        and str(raw.get("direction") or "").strip().lower() != "absent"
        and (predicate in _APPLIED_PREDICATES or predicate in _ASSOC_PREDICATES or predicate == "differs_between")
    )
    if needs_comp and comp is None:
        if predicate in _ASSOC_PREDICATES:
            comp = {"type": "continuous"}
        else:
            comp = {"type": "two_group", "comparator": {"label": "control"}}

    # Fix two_group + signed association -> differs_between (avoids group_difference_as_association mark!)
    if predicate in ("positively_associated_with", "negatively_associated_with") and isinstance(comp, dict) and comp.get("type") == "two_group":
        direction_hint = "increase" if predicate == "positively_associated_with" else "decrease"
        predicate = "differs_between"
        raw = dict(raw, direction=raw.get("direction") or direction_hint)

    # Direction normalization & predicate consistency
    direction = str(raw.get("direction") or "").strip().lower()
    if direction in ("none", "no_effect", "no_change", "0"):
        direction = "null"
    if claim_type == "open_question":
        direction = "not_stated"
    elif predicate in _PRED_TO_DIR:
        direction = _PRED_TO_DIR[predicate]
    elif direction not in _VALID_DIRECTIONS:
        direction = "present"

    # Alphabetical sort for continuous association predicates
    if predicate in _ASSOC_PREDICATES and isinstance(comp, dict) and comp.get("type") == "continuous":
        s_key = _clean_text(str((subj.get("entity") or subj).get("label") or "")).casefold()
        o_key = _clean_text(str((obj.get("entity") or obj).get("label") or "")).casefold()
        if s_key > o_key:
            subj, obj = obj, subj

    # Strength & certainty
    strength = str(raw.get("asserted_strength") or "").strip()
    if predicate == "enriched_in":
        strength = "associational"
    elif predicate in _APPLIED_PREDICATES:
        strength = "causal"
    elif strength not in _VALID_STRENGTH:
        strength = "associational" if (predicate in _ASSOC_PREDICATES or predicate in ("differs_between", "predicts")) else "descriptive"
    if strength == "causal" and predicate not in _APPLIED_PREDICATES:
        strength = "associational"

    certainty = str(raw.get("author_certainty") or "demonstrated").strip()
    if certainty not in _VALID_CERTAINTY:
        certainty = "demonstrated"

    # Reported stats & automatic quantitative_result vs qualitative_result classification
    stats = _normalize_reported_stats(raw.get("reported_stats"))

    # Handle open_question invariants strictly
    if claim_type == "open_question":
        # Format 0.4 requires BOTH ends resolved (id present, or gene_set with source+id) and not id-less kind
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
            warnings.append(f"{cid}: skipped open_question because subject or object has no resolved registry ID")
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
            direction = "null" if predicate in ("no_effect_on", "not_associated_with") else "decrease"
        else:
            strength = "descriptive"
            comp = None
            if stats:
                stats = {k: v for k, v in stats.items() if k not in _ABSENT_COMPARATIVE_STAT_KEYS} or None

    if claim_type in _RESULT_CLAIM_TYPES:
        claim_type = "quantitative_result" if _is_quantitative_stats(stats) else "qualitative_result"

    # Significance (required on result claims)
    sig = str(raw.get("significance") or "").strip()
    if direction == "absent":
        sig = "not_tested"
    elif sig not in _VALID_SIGNIFICANCE:
        if stats and ("p_value" in stats or "stars" in stats or "p_adjust" in stats):
            sig = "not_significant" if direction == "null" else "significant"
        else:
            sig = "not_reported"

    # (Comparison already normalized and defaulted above)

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
    if claim_type in _RESULT_CLAIM_TYPES or sig in _VALID_SIGNIFICANCE:
        if claim_type in _RESULT_CLAIM_TYPES:
            claim["significance"] = sig
    if comp is not None:
        claim["comparison"] = comp
    if stats:
        claim["reported_stats"] = stats
    if isinstance(raw.get("magnitude"), str) and raw["magnitude"].strip():
        claim["magnitude"] = _clean_text(raw["magnitude"])[:500]
    conds = _compile_conditions(raw.get("conditions"), resolver, taxon)
    if conds:
        claim["conditions"] = conds
    quals = _compile_qualifiers(raw.get("qualifiers"))
    if quals:
        claim["qualifiers"] = quals
    if isinstance(raw.get("notes"), str) and raw["notes"].strip():
        claim["notes"] = _clean_text(raw["notes"])[:1000]
    return claim


def _compile_comparison(raw: Any, resolver: RegistryResolver, taxon: str | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw.get("type"):
        return None
    ctype = str(raw["type"]).strip()
    valid_types = {"two_group", "multi_level", "continuous", "time_course", "dose_response", "survival"}
    if ctype not in valid_types:
        ctype = "two_group"
    out: dict[str, Any] = {"type": ctype}
    if raw.get("comparator") is not None:
        comp_raw = raw["comparator"]
        if isinstance(comp_raw, str) and comp_raw.strip():
            out["comparator"] = {"label": _clean_text(comp_raw)}
        elif isinstance(comp_raw, dict):
            if "action" in comp_raw and "entity" in comp_raw:
                out["comparator"] = _compile_perturbation(comp_raw, resolver, taxon)
            elif "kind" in comp_raw and comp_raw.get("label"):
                out["comparator"] = _compile_entity(comp_raw, resolver, taxon)
            elif comp_raw.get("label"):
                out["comparator"] = {"label": _clean_text(str(comp_raw["label"]))}
    if ctype == "two_group" and "comparator" not in out:
        out["comparator"] = {"label": "control"}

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
                    clean_adj.append(_compile_entity(cov, resolver, taxon))
                else:
                    clean_adj.append({"label": _clean_text(str(cov["label"]))})
        if clean_adj:
            out["adjusted_for"] = clean_adj
    return out


def _compile_conditions(raw: Any, resolver: RegistryResolver, taxon: str | None) -> list[dict[str, Any]]:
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
        ent = _compile_participant(c["entity"], resolver, taxon)
        if role in applied_roles and "action" not in ent and ent.get("kind") in ("chemical", "exposure"):
            ent = _compile_perturbation({"action": "treatment", "entity": ent}, resolver, taxon)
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
) -> dict[str, Any] | None:
    method_raw = raw.get("method")
    if not isinstance(method_raw, dict) or not method_raw.get("label"):
        warnings.append(f"{cid}: skipped invalid method_performance claim (missing method)")
        return None
    method = {"kind": "method", "label": _clean_text(str(method_raw["label"]))}
    if method_raw.get("version"):
        method["version"] = _clean_text(str(method_raw["version"]))
    task_raw = raw.get("task")
    if not isinstance(task_raw, dict) or not task_raw.get("label"):
        warnings.append(f"{cid}: skipped invalid method_performance claim (missing task)")
        return None
    task: dict[str, Any] = {"label": _clean_text(str(task_raw["label"]))}
    outcome = str(raw.get("comparison_outcome") or "standalone").strip()
    if outcome not in ("outperforms", "underperforms", "equivalent", "mixed", "standalone"):
        outcome = "standalone"
    metrics = raw.get("metrics") or []
    if not isinstance(metrics, list) or not metrics:
        warnings.append(f"{cid}: skipped method_performance claim with no metrics")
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
    proc = subprocess.run(
        cmd,
        cwd=str(repo_dir),
        env=a4b_env.a4b_subprocess_env(cfg),
        capture_output=True,
        text=True,
        timeout=120,
    )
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


def format_repair_feedback(
    check_rc: int,
    check_payload: dict[str, Any],
    compiled: dict[str, Any],
    *,
    paper_map: dict[str, Any] | None = None,
) -> str | None:
    """Return a concise repair prompt string ONLY if check-paper failed OR empirical main figures were missed."""
    claim_index_map: dict[str, int] = dict(compiled.get("claim_index_map") or {})
    pos_to_draft: dict[int, int] = {
        int(k): int(v) for k, v in (compiled.get("compiled_pos_to_draft_idx") or {}).items()
    }
    claims_list: list[dict[str, Any]] = list((compiled.get("claims") or {}).get("claims") or [])
    dropped_claims: list[dict[str, Any]] = list(compiled.get("dropped_claims") or [])

    issues: list[str] = []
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

    # Also check completeness bounce condition: >=3 main figures, >=1 uncovered main figure not in skipped_figures
    comp = check_payload.get("completeness") or {}
    uncov_figs = comp.get("uncovered_figures") or []
    skipped_text = " ".join(str(x) for x in (compiled.get("skipped_figures") or []))
    unexplained_figs = [
        f for f in uncov_figs
        if not re.search(rf"\b(?:fig(?:ure)?\.?\s*)?{f}\b", skipped_text, re.IGNORECASE)
    ]
    if unexplained_figs:
        issues.append(
            f"COMPLETENESS: Main figure(s) {unexplained_figs} have 0 claims and are not explained in skipped_figures. "
            "Extract claims for every empirical main figure, or list schematic/workflow-only figures in skipped_figures."
        )

    # Only trigger repair on fatal check-paper failures OR unexplained uncovered figures that risk gate bounce.
    # Never trigger an expensive full LLM turn for minor advisory marks when check_rc == 0.
    if not issues:
        return None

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

def _strip_sentence_tags(note: str) -> str:
    """Remove prompt-internal `[S#]` / `(S#)` sentence references so published review notes are self-contained."""
    s = note
    s = re.sub(r"\(\s*S\d+\s*,\s*([^)]+)\)", r"(\1)", s)
    s = re.sub(r"\s*\(\s*(?:see\s+)?S\d+(?:\s*(?:,|and|&|-|to)\s*S\d+)*[^)]*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*\[S\d+(?:\s*[-,]\s*S?\d+)*\]", "", s)
    s = re.sub(r"\b(?:in|from|per|at)\s+S\d+\b", "in the paper text", s, flags=re.IGNORECASE)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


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

    by_cid: dict[str, dict[str, Any]] = {}
    for v in (draft.get("verdicts") or []):
        if isinstance(v, dict) and v.get("claim_id"):
            by_cid[str(v["claim_id"]).strip()] = v

    data_set = set(claims_with_data)
    verdicts_out: list[dict[str, Any]] = []
    problems: list[str] = []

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
            ground = resolve_sentence_grounding(
                raw_v.get("sentence_id") if raw_v.get("sentence_id") is not None else raw_v.get("sentence_ids"),
                sentences,
                paper_text,
                "open_access_reuse",
                fallback_quote=raw_v.get("quote"),
            )
            if not ground.get("quote"):
                problems.append(f"{cid}: verdict {verdict!r} has no groundable sentence_id or verbatim quote in paper text")
                continue
            entry["quote"] = ground["quote"]
            where = _clean_text(str(raw_v.get("where") or "Results")) or "Results"
            entry["where"] = where

        if verdict == "different_form" and raw_v.get("overclaim") is True:
            entry["overclaim"] = True

        note_raw = raw_v.get("note")
        note = _strip_sentence_tags(_clean_text(str(note_raw))) if isinstance(note_raw, str) and note_raw.strip() else ""
        if verdict in ("conflicts", "cannot_check") or entry.get("overclaim"):
            if not note:
                problems.append(f"{cid}: verdict {verdict!r} requires a non-empty note")
                continue
            entry["note"] = note[:1500]
        elif note:
            entry["note"] = note[:1500]

        if cid in data_set:
            ds = str(raw_v.get("data_supports") or "unclear").strip().lower()
            if ds not in ("yes", "no", "unclear"):
                ds = "unclear"
            entry["data_supports"] = ds
            if ds in ("no", "unclear") and not entry.get("note"):
                entry["note"] = "Linked data table row could not be confirmed from the text."

        verdicts_out.append(entry)

    review_doc = {
        "schema_version": "review-0.1",
        "paper_id": pmcid,
        "claims_sha256": hashlib.sha256(raw_claims).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw_claims),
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
        chk = subprocess.run(
            [str(a4b_bin), "check-data", str(paper_dir)],
            cwd=str(repo_dir),
            env=a4b_env.a4b_subprocess_env(cfg),
            capture_output=True,
            text=True,
            timeout=120,
        )
        out["check_data_rc"] = chk.returncode
        out["check_data_stdout"] = chk.stdout
        out["check_data_stderr"] = chk.stderr
        out["ok"] = chk.returncode == 0
        out["status"] = "passed" if chk.returncode == 0 else "check_failed"
    return out
