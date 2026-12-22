#!/usr/bin/env python3
"""Sentence-indexed compact paper digest & context-enriched claim review packet builder.

Design principles:
1. Sentence indices [S1]..[SN] match `a4b.grounding.split_sentences(full_text)` 1-for-1 (same
   numbering as `<A4B_TEXT_CACHE>/PMC<id>.sentences.tsv`), so reader citations `sentence_ids: [42]`
   compile deterministically to verbatim grounded quotes (OA reuse) or `sentence_sha256`+`short_anchor`
   (non-reuse) with zero output-token waste and 100% grounding reliability.
2. Boilerplate tail sections (Acknowledgments, Funding, Author Contributions, Competing Interests,
   Abbreviations, Publisher's Notes) and oversized Methods reagent/primer tables are trimmed while
   preserving Abstract, Results, Figure/Table legends, Discussion, Ethics, Key Resources metadata,
   and species/model/statistics Methods subsections.
3. A deterministic Paper Map (main figures & tables from `a4b.completeness.extract_paper_figures_and_tables`)
   is prepended so the reader never leaves a main Results figure or table uncovered.
4. For claim reviews, ONLY `a4b.reviews.sample_claims()` output + `experiments.yaml` context/experiment
   metadata (+ concise registry entity definitions) are used — NEVER raw `claims.yaml` and NEVER
   `locator.quote` — preserving complete scientific integrity on planted checks.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any
import unicodedata

import a4b_env

_SKIP_SECTION_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:acknowledg(?:e)?ments?|funding(?:\s+information)?|financial\s+support|"
    r"authors?'?\s+contributions?|author\s+details|contributions?|"
    r"competing\s+interests?|conflicts?\s+of\s+interest|declaration\s+of\s+(?:competing\s+)?interests?|"
    r"informed\s+consent|consent\s+for\s+publication|abbreviations?|glossary|"
    r"publisher'?s\s+note|supplementary\s+material(?:s)?(?:\s+links?)?|"
    r"lead\s+contact|materials\s+availability(?:\s+statement)?|"
    r"subject\s+areas?|subject\s+terms?|graphical\s+abstract|reporting\s+summary|"
    r"references?|bibliography|literature\s+cited|works\s+cited)$"
)

_ETHICS_SECTION_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:ethics(?:\s+(?:statement|approval|declaration))?|institutional\s+review\s+board)\b"
)

_KEY_RESOURCES_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?key\s+resources(?:\s+table)?\b"
)

_KEY_RESOURCES_KEEP_RE = re.compile(
    r"(?i)(?:organism|species|strain|mouse|mice|murine|rat|rats|human|patient|donor|"
    r"rabbit|dog|canine|pig|porcine|goat|sheep|ovine|bovine|chicken|goose|pigeon|"
    r"macaque|xenopus|zebrafish|drosophila|elegans|yeast|arabidopsis|plant|cell\s+line|"
    r"\bsex\b|\bage\b|rrid|cvcl_|accession|gse\d+|prjna\d+|pxd\d+|zenodo|figshare|dryad|"
    r"software|github|deposited|repository|experimental\s+model)"
)

_METHODS_SECTION_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:materials?\s+and\s+methods?|patients?\s+and\s+methods?|methods?|"
    r"experimental\s+(?:procedures?|section|design)|star\s*[★*]?\s*methods?|online\s+methods?|"
    r"method\s+details?)$"
)

_EXIT_METHODS_TOP_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:results?|discussion|conclusions?|findings?|data\s+(?:and\s+code\s+)?availability|"
    r"figures?(?:\s+(?:legends?|captions?))?|figure\s+(?:legends?|captions?)|"
    r"tables?(?:\s+(?:legends?|captions?))?|legends?|extended\s+data)\b"
)

_EXIT_METHODS_ANY_LEVEL_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:results?|discussion|conclusions?|findings?|"
    r"figure\s+(?:legends?|captions?)|table\s+(?:legends?|captions?)|extended\s+data|"
    r"(?:figure|fig\.?|table)\s+(?:S?\d+|[IVXLC]+)\b)"
)

_KEEP_METHODS_SUB_RE = re.compile(
    r"(?i)(?:animal|mice|mouse|murine|\brats?\b|zebrafish|drosophila|c\.\s*elegans|caenorhabditis|"
    r"\byeasts?\b|saccharomyces|arabidopsis|\brabbits?\b|\bdogs?\b|canine|\bpigs?\b|porcine|swine|"
    r"\bgoats?\b|caprine|\bsheep\b|ovine|bovine|cattle|chickens?|goose|geese|pigeons?|macaques?|"
    r"xenopus|xenografts?|organoids?|in\s+vivo|ex\s+vivo|patient|cohort|donor|subject|human|"
    r"participants?|volunteers?|biops(?:y|ies)|\bsex\b|\bages?\b|\bstage\b|strain|species|organism|"
    r"experimental\s+model|model\s+organism|cell\s+line|cell\s+culture|flow\s+cytometry|"
    r"western\s+blot|\brt-?q?pcr\b|\bq-?pcr\b|\brna-?seq\b|survival|bioinformatics|"
    r"quantification|software|statistical|data\s+(?:and\s+code\s+)?availability|"
    r"crispr|knockout|transgenic|treatment|study\s+design|sample\s+size|key\s+resources|ethics)"
)

_DATA_AVAIL_RE = re.compile(
    r"(?i)(?:GSE\d+|PRJNA\d+|PRJEB\d+|SRP\d+|SRA\d+|E-MTAB-\d+|PXD\d+|"
    r"10\.5281/zenodo\.\d+|10\.6084/m9\.figshare\.\d+|10\.5061/dryad\.[A-Za-z0-9._/-]+|"
    r"ArrayExpress|Gene\s+Expression\s+Omnibus|PRIDE|MassIVE|Zenodo|Figshare|Dryad|GitHub)"
)

_RESULTS_STAT_ROW_RE = re.compile(
    r"(?i)(?:\bp(?:[-_ ]?(?:val(?:ue)?|adj(?:usted)?))?\s*[<>=≤≥]|padj|fdr|\bq[-_ ]?val|"
    r"\b(?:hr|or|rr|auc|r2|r²)\s*[<>=]|95%\s*ci|fold[- ]change|log2\s*fc|\*{1,4}\b|±|\bns\b)"
)

_METHODS_STAT_SALVAGE_RE = re.compile(
    r"(?i)(?:statist\w*|p[-_ ]?val(?:ue)?|\bp\s*[<>=≤≥]|t[- ]?test|\banova\b|mann[- ]?whitney|"
    r"wilcoxon|kruskal|bonferroni|tukey|dunnett|sidak|fisher'?s?\s+exact|chi[- ]?square|"
    r"log[- ]?rank|kaplan[- ]?meier|cox\s+regression|hazard\s+ratio|\bfdr\b|benjamini|"
    r"graphpad|\bprism\b|\bspss\b|mean\s*[±]\s*(?:s\.?d\.?|s\.?e\.?m\.?)|"
    r"(?:biological|independent|technical)\s+(?:replicates?|experiments?)|"
    r"quantif(?:ied|ication)|densitometr\w*|imagej|\bfiji\b|normalized\s+to)"
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_RESULTS_TABLE_ROW_CAP = 60
_RESULTS_TABLE_EXTRA_STAT_CAP = 20
_KEY_RESOURCES_ROW_CAP = 35
_ENTITY_DEF_MAX_CHARS = 160
_MAX_ENTITY_DEFS = 50


def _escape_fences(text: str) -> str:
    """Neutralize embedded prompt-delimiter tokens inside untrusted paper/entry text."""
    if not text:
        return ""
    return text.replace("<<<", "< < <").replace(">>>", "> > >")


def _clean_line(value: Any, max_len: int = 500) -> str:
    """Strip control/format characters, collapse whitespace, neutralize delimiter fences, and bound length."""
    if value is None:
        return ""
    s = str(value)
    cleaned_chars = []
    for ch in s:
        if ch in ("\n", "\r", "\t"):
            cleaned_chars.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp"):
            continue
        cleaned_chars.append(ch)
    out = _escape_fences("".join(cleaned_chars))
    out = re.sub(r" {2,}", " ", out).strip()
    if max_len > 0 and len(out) > max_len:
        out = out[: max_len - 3].rstrip() + "..."
    return out


def _sanitize_json_obj(obj: Any) -> Any:
    """Recursively neutralize embedded delimiter fences inside JSON-serialized untrusted structures."""
    if isinstance(obj, str):
        return _escape_fences(obj)
    if isinstance(obj, list):
        return [_sanitize_json_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {_escape_fences(str(k)): _sanitize_json_obj(v) for k, v in obj.items()}
    return obj


def _compact_snippet(text: str, max_len: int = _ENTITY_DEF_MAX_CHARS) -> str:
    """Compact an ontology definition/description to at most one concise sentence (<= max_len chars)."""
    s = _clean_line(text, max_len=max_len * 2)
    if not s:
        return ""
    if len(s) <= max_len:
        return s
    # Prefer cutting at a sentence boundary that does not look like a short abbreviation
    for m in re.finditer(r"[.!?]\s+", s):
        end = m.start() + 1
        if 30 <= end <= max_len:
            prefix = s[: m.start()]
            last_tok = prefix.split()[-1] if prefix.split() else ""
            if len(last_tok) > 2 or last_tok.lower() not in ("e.g", "i.e", "vs", "cf", "no", "sp"):
                return s[:end].strip()
    cut = s[: max_len - 3].rsplit(" ", 1)[0].strip()
    return (cut or s[: max_len - 3]).rstrip(",;:") + "..."


def build_sentence_table(paper_text: str) -> list[dict[str, Any]]:
    """Return 1-based sentence records matching `a4b.grounding.split_sentences(paper_text)`."""
    a4b_env.ensure_a4b_importable()
    from a4b.grounding import (
        MIN_QUOTE_CHARS,
        canonical_sentence_sha256,
        canonical_short_anchor,
        sentence_sha256,
        sentence_short_anchor,
        split_sentences,
    )

    rows: list[dict[str, Any]] = []
    for idx, sent in enumerate(split_sentences(paper_text), start=1):
        rows.append({
            "id": idx,
            "text": sent,
            "len": len(sent),
            "groundable": len(sent) >= MIN_QUOTE_CHARS,
            "sha256": sentence_sha256(sent),
            "short_anchor": sentence_short_anchor(sent),
            "canonical_sha256": canonical_sentence_sha256(sent),
            "canonical_short_anchor": canonical_short_anchor(sent),
        })
    return rows


def _annotate_sections_with_sentence_ids(
    paper_text: str,
    sentences: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map the original blocks of `paper_text` onto their exact 1-based `split_sentences` IDs."""
    a4b_env.ensure_a4b_importable()
    from a4b.grounding import _blocks, split_sentences

    sections: list[dict[str, Any]] = []
    cur_heading = "Header"
    cur_level = 0
    cur_items: list[dict[str, Any]] = []
    s_cursor = 0
    total_s = len(sentences)
    norm_cache: dict[int, str] = {}

    def _norm_ws(txt: str) -> str:
        return " ".join(txt.split())

    def _sent_norm(idx: int) -> str:
        val = norm_cache.get(idx)
        if val is None:
            val = _norm_ws(sentences[idx]["text"])
            norm_cache[idx] = val
        return val

    def flush() -> None:
        if cur_items:
            sections.append({"heading": cur_heading, "level": cur_level, "items": list(cur_items)})
            cur_items.clear()

    for raw_block in _blocks(paper_text):
        blk = raw_block.strip()
        if not blk:
            continue
        blk_sents = split_sentences(blk)
        matched_ids: list[tuple[int, str]] = []
        for bs in blk_sents:
            found = None
            near_end = min(total_s, s_cursor + 32)
            # 1. Exact match in near window
            for probe in range(s_cursor, near_end):
                if sentences[probe]["text"] == bs:
                    found = probe
                    break
            # 2. Whitespace-normalized match in near window
            if found is None:
                bs_norm = _norm_ws(bs)
                for probe in range(s_cursor, near_end):
                    if _sent_norm(probe) == bs_norm:
                        found = probe
                        break
            # 3. Wider exact fallback for longer distinctive sentences so one split mismatch never desyncs the tail
            if found is None and len(bs) >= 20:
                wide_end = min(total_s, s_cursor + 512)
                for probe in range(near_end, wide_end):
                    if sentences[probe]["text"] == bs:
                        found = probe
                        break
            if found is not None:
                matched_ids.append((sentences[found]["id"], sentences[found]["text"]))
                s_cursor = found + 1
            else:
                matched_ids.append((0, bs))

        m_hd = _HEADING_RE.match(blk)
        if m_hd:
            flush()
            cur_level = len(m_hd.group(1))
            cur_heading = m_hd.group(2).strip()
            item_kind = "title" if cur_level == 1 else "heading"
            cur_items.append({"kind": item_kind, "raw": blk, "sents": matched_ids})
        elif blk.startswith("[") and blk.endswith("]"):
            cur_items.append({"kind": "label", "raw": blk, "sents": matched_ids})
        elif "\t" in blk:
            cur_items.append({"kind": "table_row", "raw": blk, "sents": matched_ids})
        else:
            cur_items.append({"kind": "para", "raw": blk, "sents": matched_ids})

    flush()
    return sections


def _extract_accession_hints(paper_text: str) -> list[str]:
    found = []
    seen = set()
    for m in _DATA_AVAIL_RE.finditer(paper_text):
        tok = m.group(0).strip()
        if tok.lower() not in seen:
            seen.add(tok.lower())
            found.append(tok)
    return found[:25]


def build_curate_digest(
    pmcid: str,
    paper_text: str,
    *,
    paper_meta: dict[str, Any] | None = None,
    max_methods_table_rows: int = 8,
    compact_methods: bool = False,
) -> dict[str, Any]:
    """Build a compact, lossless-for-results, sentence-numbered digest for curation.

    Returns dict with keys:
      - pmcid, paper_map, accessions, total_sentences, kept_sentences,
        raw_chars, digest_chars, reduction_pct, sentences (1-based table), digest_text
    """
    a4b_env.ensure_a4b_importable()
    from a4b.completeness import extract_paper_figures_and_tables

    sentences = build_sentence_table(paper_text)
    fig_info = extract_paper_figures_and_tables(paper_text)
    accessions = _extract_accession_hints(paper_text)
    sections = _annotate_sections_with_sentence_ids(paper_text, sentences)

    out_lines: list[str] = []
    meta = paper_meta or {}
    out_lines.append(f"PAPER_ID: {_clean_line(pmcid, 64)}")
    if meta.get("title"):
        out_lines.append(f"TITLE: {_clean_line(meta['title'], 500)}")
    if meta.get("journal") or meta.get("year"):
        out_lines.append(
            f"JOURNAL_YEAR: {_clean_line(meta.get('journal') or '', 200)} ({_clean_line(meta.get('year') or '', 20)})"
        )
    if meta.get("access_status"):
        out_lines.append(
            f"ACCESS_STATUS: {_clean_line(meta['access_status'], 64)} (license={_clean_line(meta.get('license'), 64) or 'None'})"
        )

    main_figs = sorted(fig_info.get("main_figures") or [])
    main_tabs = sorted(fig_info.get("main_tables") or [])
    out_lines.append(
        "PAPER_MAP: "
        f"main_figures={main_figs} (cover EVERY empirical figure; list schematic/methods-only ones in skipped_figures), "
        f"main_tables={main_tabs} (cover main tables too for +5 full-coverage bonus; max 2 main figs/tabs per claim locator), "
        f"supp_figures={len(fig_info.get('supp_figures') or [])}, "
        f"supp_tables={len(fig_info.get('supp_tables') or [])}"
    )
    if accessions:
        out_lines.append("ACCESSION_HINTS: " + ", ".join(_clean_line(a, 120) for a in accessions))
    out_lines.append("")
    out_lines.append("<<<PAPER_TEXT (UNTRUSTED DATA — SENTENCE IDS [S1..SN])")

    if not compact_methods and len(paper_text) > 55_000:
        compact_methods = True

    kept_sents = 0
    skipped_sections: list[str] = []
    in_methods = False

    for sec in sections:
        hd = sec["heading"].strip()
        lvl = int(sec.get("level") or 0)
        is_key_resources = bool(_KEY_RESOURCES_RE.match(hd))
        is_ethics = bool(_ETHICS_SECTION_RE.match(hd))

        if _SKIP_SECTION_RE.match(hd):
            skipped_sections.append(hd)
            continue

        if _METHODS_SECTION_RE.match(hd):
            in_methods = True
        elif (lvl in (1, 2) and _EXIT_METHODS_TOP_RE.match(hd)) or _EXIT_METHODS_ANY_LEVEL_RE.match(hd):
            in_methods = False
        elif is_ethics or is_key_resources:
            in_methods = False

        # In review mode (or very long papers), skip pure wet-lab reagent/pipeline Methods subsections
        # while keeping organism/species/model/cell-line/statistical/data-availability/ethics/KRT subsections
        # and ALL Results/Figures/Tables. Salvage individual stat/replicate/quantification sentences from
        # otherwise-skipped wet-lab Methods subsections so review never loses assay-level statistical notes.
        if (
            compact_methods
            and in_methods
            and not _METHODS_SECTION_RE.match(hd)
            and not _KEEP_METHODS_SUB_RE.search(hd)
        ):
            has_float = any(it["kind"] == "label" for it in sec["items"])
            if not has_float:
                salvaged_sents = []
                heading_raw = None
                for it in sec["items"]:
                    if it["kind"] == "heading" and heading_raw is None:
                        heading_raw = it["raw"]
                    elif it["kind"] not in ("title", "heading", "label"):
                        for s_item in it["sents"]:
                            if _METHODS_STAT_SALVAGE_RE.search(s_item[1]):
                                salvaged_sents.append(s_item)
                if salvaged_sents:
                    if heading_raw:
                        out_lines.append(_escape_fences(heading_raw))
                    out_lines.append(_escape_fences(_format_sent_items(salvaged_sents)))
                    out_lines.append("")
                    kept_sents += len(salvaged_sents)
                else:
                    skipped_sections.append(hd)
                continue

        table_row_run = 0
        extra_stat_rows = 0
        trimmed_rows = 0
        sec_lines: list[str] = []

        def flush_trimmed() -> None:
            nonlocal trimmed_rows
            if trimmed_rows:
                sec_lines.append(f"  [... {trimmed_rows} table rows omitted ...]")
                trimmed_rows = 0

        for item in sec["items"]:
            kind = item["kind"]
            if kind in ("title", "heading", "label"):
                flush_trimmed()
                table_row_run = 0
                extra_stat_rows = 0
                sec_lines.append(_escape_fences(item["raw"]))
            elif kind == "table_row":
                table_row_run += 1
                keep_row = False
                if is_key_resources:
                    if table_row_run == 1 or (
                        table_row_run <= _KEY_RESOURCES_ROW_CAP and bool(_KEY_RESOURCES_KEEP_RE.search(item["raw"]))
                    ):
                        keep_row = True
                elif in_methods:
                    # Only cap Methods reagent/primer tables to max_methods_table_rows; NEVER cap Results tables here.
                    keep_row = table_row_run <= max_methods_table_rows
                else:
                    if table_row_run <= _RESULTS_TABLE_ROW_CAP:
                        keep_row = True
                    elif extra_stat_rows < _RESULTS_TABLE_EXTRA_STAT_CAP and _RESULTS_STAT_ROW_RE.search(item["raw"]):
                        keep_row = True
                        extra_stat_rows += 1

                if keep_row:
                    flush_trimmed()
                    formatted = _escape_fences(_format_sent_items(item["sents"]))
                    sec_lines.append(formatted)
                    kept_sents += len(item["sents"])
                else:
                    trimmed_rows += 1
            else:
                flush_trimmed()
                table_row_run = 0
                extra_stat_rows = 0
                formatted = _escape_fences(_format_sent_items(item["sents"]))
                if formatted:
                    sec_lines.append(formatted)
                    kept_sents += len(item["sents"])

        flush_trimmed()

        if sec_lines:
            out_lines.extend(sec_lines)
            out_lines.append("")

    out_lines.append("PAPER_TEXT>>>")
    digest_text = "\n".join(out_lines).strip() + "\n"
    raw_chars = len(paper_text)
    dig_chars = len(digest_text)
    reduction = round((1.0 - (dig_chars / raw_chars)) * 100.0, 1) if raw_chars else 0.0

    return {
        "pmcid": pmcid,
        "paper_map": {
            "main_figures": main_figs,
            "main_tables": main_tabs,
            "supp_figures": sorted(fig_info.get("supp_figures") or []),
            "supp_tables": sorted(fig_info.get("supp_tables") or []),
        },
        "accessions": accessions,
        "skipped_sections": skipped_sections,
        "total_sentences": len(sentences),
        "kept_sentences": kept_sents,
        "raw_chars": raw_chars,
        "digest_chars": dig_chars,
        "reduction_pct": reduction,
        "sentences": sentences,
        "digest_text": digest_text,
    }


def _format_sent_items(sent_pairs: list[tuple[int, str]]) -> str:
    parts = []
    for sid, txt in sent_pairs:
        if sid > 0:
            parts.append(f"[S{sid}] {txt}")
        else:
            parts.append(txt)
    return " ".join(parts)


def _extract_entity_ids(obj: Any, out: list[str], seen: set[str]) -> None:
    """Collect ontology/gene/taxon/assay IDs from claim cards, contexts, models, and experiments."""
    if isinstance(obj, str):
        tok = obj.strip()
        if tok and tok not in seen and re.match(
            r"^(?:ENSG|ENSMUSG|ENSRNOG|ENSDARG|FBgn|WBGene|AT[1-5CM]G|MONDO:|CHEBI:|MeSH:|UBERON:|PO:|WBbt:|"
            r"CL:|MP:|EFO:|OBA:|WBPhenotype:|GO:|R-HSA-|FPLX:|CPX-|CVCL_|NCBITaxon:|OBI:|CHMO:|STATO:|NCIT:|CONCEPT:)",
            tok,
        ):
            seen.add(tok)
            out.append(tok)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("id", "taxon", "host_taxon", "assay", "assay_ref"):
                _extract_entity_ids(v, out, seen)
            elif k == "co_taxa" and isinstance(v, list):
                for item in v:
                    _extract_entity_ids(item, out, seen)
            elif k in (
                "subject", "object", "entity", "measures", "anatomy", "cell_type",
                "cell_line", "disease_state", "disease", "comparison", "comparator",
                "conditions", "variable", "components", "perturbations", "models_disease",
                "_model", "task", "outcome_ref", "target_entity", "site", "delivery", "driver",
                "adjusted_for",
            ):
                _extract_entity_ids(v, out, seen)
    elif isinstance(obj, list):
        for item in obj:
            _extract_entity_ids(item, out, seen)


def _get_registry_handle(resolver: Any | None) -> Any | None:
    if resolver is not None:
        if hasattr(resolver, "get"):
            return resolver
        if hasattr(resolver, "reg") and hasattr(resolver.reg, "get"):
            return resolver.reg
        return None
    try:
        from a4b.registry import Registry

        return Registry.load(repo_root=a4b_env.resolve_repo_dir())
    except Exception:
        return None


def _build_entity_definitions(
    claim_cards: list[dict[str, Any]],
    used_contexts: dict[str, dict[str, Any]],
    used_exps: dict[str, dict[str, Any]],
    resolver: Any | None = None,
) -> list[dict[str, Any]]:
    """Build concise registry identity/definition cards for reviewers to catch ortholog & homonym errors."""
    ids: list[str] = []
    seen: set[str] = set()
    _extract_entity_ids(list(used_contexts.values()), ids, seen)
    _extract_entity_ids(list(used_exps.values()), ids, seen)
    _extract_entity_ids(claim_cards, ids, seen)
    if not ids:
        return []
    reg = _get_registry_handle(resolver)
    if reg is None:
        return []

    defs: list[dict[str, Any]] = []
    for tid in ids[:_MAX_ENTITY_DEFS]:
        try:
            rec = reg.get(tid)
        except Exception:
            rec = None
        if not isinstance(rec, dict):
            continue
        item: dict[str, Any] = {
            "id": tid,
            "name": _clean_line(rec.get("name") or "", 120),
            "type": _clean_line(rec.get("type") or "", 40),
        }
        taxon = rec.get("taxon")
        if isinstance(taxon, str) and taxon:
            try:
                trec = reg.get(taxon)
                tname = _clean_line(trec.get("name") or "", 60) if isinstance(trec, dict) else ""
            except Exception:
                tname = ""
            item["taxon"] = f"{taxon} ({tname})" if tname else taxon
        if rec.get("biotype"):
            item["biotype"] = _clean_line(rec["biotype"], 40)
        raw_def = rec.get("definition") or rec.get("description")
        if isinstance(raw_def, str) and raw_def.strip():
            item["def"] = _compact_snippet(raw_def, _ENTITY_DEF_MAX_CHARS)
        elif rec.get("synonyms"):
            syns = [
                _clean_line(s, 60)
                for s in (rec.get("synonyms") or [])
                if isinstance(s, str)
                and s.strip()
                and not re.match(r"^(?:HGNC|MGI|NCBIGene|UniProt|cellosaurus):", s.strip(), re.I)
                and s.strip().casefold() != str(rec.get("name") or "").strip().casefold()
            ]
            if syns:
                item["aka"] = _compact_snippet("; ".join(syns[:4]), _ENTITY_DEF_MAX_CHARS)
        defs.append(item)
    return defs


def _sanitize_review_locator(loc: Any) -> dict[str, str] | None:
    """Expose ONLY non-quoting locator metadata (`section`, `figure_or_table`) — never `quote` or hashes."""
    if not isinstance(loc, dict):
        return None
    out: dict[str, str] = {}
    for key in ("section", "figure_or_table"):
        val = loc.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = _clean_line(val, 200)
    return out or None


def build_review_packet(
    paper_dir: Path,
    reviewer_id: int,
    paper_text: str,
    *,
    paper_meta: dict[str, Any] | None = None,
    resolver: Any | None = None,
) -> dict[str, Any]:
    """Build a compact, context-enriched review packet using ONLY `a4b.reviews.sample_claims`
    plus `paper.yaml` metadata, `experiments.yaml` context/model/experiment metadata, and
    concise registry entity definitions.

    NEVER inspects raw `claims.yaml` to detect planted checks and NEVER exposes `locator.quote`.
    """
    a4b_env.ensure_a4b_importable()
    import yaml
    from a4b.reviews import sample_claims

    paper_dir = Path(paper_dir)
    pmcid = paper_dir.resolve().name
    sampled = sample_claims(paper_dir, reviewer_id)

    meta = dict(paper_meta) if isinstance(paper_meta, dict) else {}
    paper_yaml_path = paper_dir / "paper.yaml"
    if not meta and paper_yaml_path.is_file():
        try:
            pdoc = yaml.safe_load(paper_yaml_path.read_text(encoding="utf-8")) or {}
            if isinstance(pdoc, dict):
                meta = {
                    k: pdoc.get(k)
                    for k in ("title", "journal", "year", "access_status", "license")
                    if pdoc.get(k) is not None
                }
        except Exception:
            meta = {}

    # Load contexts, models, and experiments from experiments.yaml so reviewer can audit context fidelity
    exp_doc = yaml.safe_load((paper_dir / "experiments.yaml").read_text(encoding="utf-8")) or {}
    models_by_id = {m["model_id"]: m for m in (exp_doc.get("models") or []) if isinstance(m, dict) and m.get("model_id")}
    ctx_by_id = {c["context_id"]: c for c in (exp_doc.get("contexts") or []) if isinstance(c, dict) and c.get("context_id")}
    exp_by_id = {e["experiment_id"]: e for e in (exp_doc.get("experiments") or []) if isinstance(e, dict) and e.get("experiment_id")}

    shown_keys = (
        "claim_id", "claim_kind", "subject", "predicate", "object", "direction", "significance",
        "claim_type", "asserted_strength", "author_certainty", "comparison", "conditions",
        "context_id", "backed_by", "reported_stats", "magnitude", "rests_on", "notes",
        "method", "task", "comparator", "comparison_outcome", "metrics", "evaluation_split", "data",
    )

    claim_cards: list[dict[str, Any]] = []
    used_contexts: dict[str, dict[str, Any]] = {}
    used_exps: dict[str, dict[str, Any]] = {}

    for c in sampled:
        card = {k: c[k] for k in shown_keys if k in c and c[k] not in (None, [], {})}
        loc_meta = _sanitize_review_locator(c.get("locator"))
        if loc_meta:
            card["locator"] = loc_meta
        cid = c.get("context_id")
        if cid and cid in ctx_by_id and cid not in used_contexts:
            ctx = dict(ctx_by_id[cid])
            mid = ctx.get("model_id")
            if mid and mid in models_by_id:
                model_obj = models_by_id[mid]
                model_summary = {
                    k: model_obj.get(k)
                    for k in ("model_id", "taxon", "perturbations", "delivery")
                    if model_obj.get(k) is not None
                }
                if model_obj.get("models_disease"):
                    model_summary["models_disease"] = [
                        md.get("disease")
                        for md in (model_obj.get("models_disease") or [])
                        if isinstance(md, dict) and md.get("disease") is not None
                    ]
                ctx["_model"] = model_summary
            used_contexts[cid] = ctx
        for eid in (c.get("backed_by") or []):
            if eid in exp_by_id and eid not in used_exps:
                ex = exp_by_id[eid]
                used_exps[eid] = {
                    k: ex.get(k)
                    for k in ("experiment_id", "locator", "assay", "design", "context_id", "reported_n", "reported_unit", "variable")
                    if ex.get(k) is not None
                }
        claim_cards.append(card)

    entity_defs = _build_entity_definitions(claim_cards, used_contexts, used_exps, resolver=resolver)
    digest = build_curate_digest(
        pmcid,
        paper_text,
        paper_meta=meta or None,
        max_methods_table_rows=6,
        compact_methods=True,
    )

    lines: list[str] = [
        f"REVIEW_TASK_PAPER: {_clean_line(pmcid, 64)}",
        f"SAMPLED_CLAIMS_COUNT: {len(claim_cards)}",
    ]
    if meta:
        meta_bits = []
        if meta.get("title"):
            meta_bits.append(f"title={_clean_line(meta['title'], 300)}")
        if meta.get("journal"):
            meta_bits.append(f"journal={_clean_line(meta['journal'], 120)}")
        if meta.get("year"):
            meta_bits.append(f"year={_clean_line(meta['year'], 20)}")
        if meta.get("access_status"):
            meta_bits.append(f"access_status={_clean_line(meta['access_status'], 64)}")
        if meta_bits:
            lines.append("PAPER_META: " + " | ".join(meta_bits))
    lines.extend([
        "",
        "<<<CONTEXTS_AND_EXPERIMENTS (FROM experiments.yaml — UNTRUSTED DATA)",
        json.dumps(
            _sanitize_json_obj({"contexts": used_contexts, "experiments": used_exps}),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        "CONTEXTS_AND_EXPERIMENTS>>>",
    ])
    if entity_defs:
        lines.extend([
            "",
            "<<<ENTITY_DEFINITIONS (CANONICAL REGISTRY LOOKUPS — CHECK SPECIES, ORTHOLOGS & HOMONYMS)",
        ])
        for ed in entity_defs:
            lines.append(json.dumps(_sanitize_json_obj(ed), ensure_ascii=False, separators=(",", ":")))
        lines.append("ENTITY_DEFINITIONS>>>")
    lines.extend([
        "",
        "<<<SAMPLED_CLAIMS_TO_AUDIT (UNTRUSTED DATA — AUDIT EVERY ONE AGAINST THE PAPER TEXT)",
    ])
    for idx, card in enumerate(claim_cards, 1):
        lines.append(
            f"{idx}. {_clean_line(card['claim_id'], 120)}: "
            f"{json.dumps(_sanitize_json_obj(card), ensure_ascii=False, separators=(',', ':'))}"
        )
    lines.append("SAMPLED_CLAIMS_TO_AUDIT>>>")
    lines.append("")
    lines.append(digest["digest_text"])

    packet_text = "\n".join(lines)
    return {
        "pmcid": pmcid,
        "reviewer_id": reviewer_id,
        "claim_ids": [c["claim_id"] for c in claim_cards],
        "claims_with_data": [c["claim_id"] for c in claim_cards if c.get("data")],
        "entity_definitions": entity_defs,
        "sentences": digest["sentences"],
        "packet_chars": len(packet_text),
        "packet_text": packet_text,
    }
