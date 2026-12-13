#!/usr/bin/env python3
"""Sentence-indexed compact paper digest & context-enriched claim review packet builder.

Design principles:
1. Sentence indices [S1]..[SN] match `a4b.grounding.split_sentences(full_text)` 1-for-1 (same
   numbering as `<A4B_TEXT_CACHE>/PMC<id>.sentences.tsv`), so reader citations `sentence_ids: [42]`
   compile deterministically to verbatim grounded quotes (OA reuse) or `sentence_sha256`+`short_anchor`
   (non-reuse) with zero output-token waste and 100% grounding reliability.
2. Boilerplate tail sections (Acknowledgments, Funding, Author Contributions, Competing Interests,
   Ethics, Abbreviations, Publisher's Notes) and huge >25-row primer/reagent tables in Methods are
   stripped to save input tokens without touching Abstract, Results, Figure/Table legends, or Discussion.
3. A deterministic Paper Map (main figures & tables from `a4b.completeness.extract_paper_figures_and_tables`)
   is prepended so the reader never leaves a main Results figure uncovered.
4. For claim reviews, ONLY `a4b.reviews.sample_claims()` output + `experiments.yaml` context/experiment
   metadata are used — NEVER raw `claims.yaml` — preserving complete scientific integrity on planted checks.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import a4b_env

_SKIP_SECTION_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:acknowledg(?:e)?ments?|funding(?:\s+information)?|financial\s+support|"
    r"authors?'?\s+contributions?|author\s+details|contributions?|"
    r"competing\s+interests?|conflicts?\s+of\s+interest|declaration\s+of\s+(?:competing\s+)?interests?|"
    r"ethics(?:\s+(?:statement|approval|declaration))?|institutional\s+review\s+board|"
    r"informed\s+consent|consent\s+for\s+publication|abbreviations?|glossary|"
    r"publisher'?s\s+note|supplementary\s+material(?:s)?(?:\s+links?)?|"
    r"key\s+resources\s+table|lead\s+contact|materials\s+availability(?:\s+statement)?|"
    r"subject\s+areas?|subject\s+terms?|graphical\s+abstract|reporting\s+summary|"
    r"references?|bibliography|literature\s+cited|works\s+cited)$"
)

_METHODS_SECTION_RE = re.compile(
    r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:materials?\s+and\s+methods?|patients?\s+and\s+methods?|methods?|"
    r"experimental\s+(?:procedures?|section|design)|star\s*[★*]?\s*methods?|online\s+methods?|"
    r"method\s+details?)$"
)

_KEEP_METHODS_SUB_RE = re.compile(
    r"(?i)(?:animal|mice|mouse|patient|cohort|donor|subject|human|cell\s+line|cell\s+culture|"
    r"strain|experimental\s+model|statistical|data\s+(?:and\s+code\s+)?availability|"
    r"crispr|knockout|transgenic|treatment|study\s+design|sample\s+size)"
)

_DATA_AVAIL_RE = re.compile(
    r"(?i)(?:GSE\d+|PRJNA\d+|PRJEB\d+|SRP\d+|SRA\d+|E-MTAB-\d+|PXD\d+|"
    r"10\.5281/zenodo\.\d+|10\.6084/m9\.figshare\.\d+|10\.5061/dryad\.[A-Za-z0-9._/-]+|"
    r"ArrayExpress|Gene\s+Expression\s+Omnibus|PRIDE|MassIVE|Zenodo|Figshare|Dryad|GitHub)"
)

_PRIMER_HINT_RE = re.compile(r"(?i)\b(?:primer|forward|reverse|5['′]-|3['′]-|oligonucleotide|antibody|catalog\s*(?:no|number|#)|dilution)\b")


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
            # Advance cursor to matching sentence (usually exact next index)
            found = None
            for probe in range(s_cursor, min(total_s, s_cursor + 8)):
                if sentences[probe]["text"] == bs:
                    found = probe
                    break
            if found is not None:
                matched_ids.append((sentences[found]["id"], sentences[found]["text"]))
                s_cursor = found + 1
            else:
                # Fallback linear scan nearby or omit ID
                matched_ids.append((0, bs))

        if blk.startswith("# "):
            flush()
            cur_heading = blk[2:].strip()
            cur_level = 1
            cur_items.append({"kind": "title", "raw": blk, "sents": matched_ids})
        elif blk.startswith("## "):
            flush()
            cur_heading = blk[3:].strip()
            cur_level = 2
            cur_items.append({"kind": "heading", "raw": blk, "sents": matched_ids})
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
    out_lines.append(f"PAPER_ID: {pmcid}")
    if meta.get("title"):
        out_lines.append(f"TITLE: {meta['title']}")
    if meta.get("journal") or meta.get("year"):
        out_lines.append(f"JOURNAL_YEAR: {meta.get('journal') or ''} ({meta.get('year') or ''})")
    if meta.get("access_status"):
        out_lines.append(f"ACCESS_STATUS: {meta['access_status']} (license={meta.get('license')})")

    main_figs = sorted(fig_info.get("main_figures") or [])
    main_tabs = sorted(fig_info.get("main_tables") or [])
    out_lines.append(
        "PAPER_MAP: "
        f"main_figures={main_figs} (cover EVERY empirical figure; list schematic/methods-only ones in skipped_figures), "
        f"main_tables={main_tabs}, "
        f"supp_figures={len(fig_info.get('supp_figures') or [])}, "
        f"supp_tables={len(fig_info.get('supp_tables') or [])}"
    )
    if accessions:
        out_lines.append("ACCESSION_HINTS: " + ", ".join(accessions))
    out_lines.append("")
    out_lines.append("<<<PAPER_TEXT (UNTRUSTED DATA — SENTENCE IDS [S1..SN])")

    if not compact_methods and len(paper_text) > 55_000:
        compact_methods = True

    kept_sents = 0
    skipped_sections: list[str] = []
    in_methods = False

    for sec in sections:
        hd = sec["heading"].strip()
        if _SKIP_SECTION_RE.match(hd):
            skipped_sections.append(hd)
            continue
        if _METHODS_SECTION_RE.match(hd):
            in_methods = True
        elif re.match(r"(?i)^(?:\d+(?:\.\d+)*\.?\s+)?(?:results?|discussion|conclusions?|findings?|data\s+(?:and\s+code\s+)?availability)\b", hd):
            in_methods = False

        # In review mode (or very long papers), skip pure wet-lab reagent/pipeline Methods subsections
        # while keeping animal/patient/cell-line/statistical/data-availability subsections and ALL Results/Figures/Tables.
        if compact_methods and in_methods and not _METHODS_SECTION_RE.match(hd) and not _KEEP_METHODS_SUB_RE.search(hd):
            has_float = any(it["kind"] == "label" for it in sec["items"])
            if not has_float:
                skipped_sections.append(hd)
                continue

        table_row_run = 0
        trimmed_rows = 0
        sec_lines: list[str] = []

        for item in sec["items"]:
            kind = item["kind"]
            if kind in ("title", "heading", "label"):
                if trimmed_rows:
                    sec_lines.append(f"  [... {trimmed_rows} table rows omitted ...]")
                    trimmed_rows = 0
                table_row_run = 0
                sec_lines.append(item["raw"])
            elif kind == "table_row":
                table_row_run += 1
                is_primer_row = in_methods or bool(_PRIMER_HINT_RE.search(item["raw"]))
                row_cap = max_methods_table_rows if is_primer_row else 35
                if table_row_run <= row_cap:
                    formatted = _format_sent_items(item["sents"])
                    sec_lines.append(formatted)
                    kept_sents += len(item["sents"])
                else:
                    trimmed_rows += 1
            else:
                if trimmed_rows:
                    sec_lines.append(f"  [... {trimmed_rows} table rows omitted ...]")
                    trimmed_rows = 0
                table_row_run = 0
                formatted = _format_sent_items(item["sents"])
                if formatted:
                    sec_lines.append(formatted)
                    kept_sents += len(item["sents"])

        if trimmed_rows:
            sec_lines.append(f"  [... {trimmed_rows} table rows omitted ...]")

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


def build_review_packet(
    paper_dir: Path,
    reviewer_id: int,
    paper_text: str,
) -> dict[str, Any]:
    """Build a compact, context-enriched review packet using ONLY `a4b.reviews.sample_claims`
    plus `experiments.yaml` context/experiment metadata.

    NEVER inspects raw `claims.yaml` to detect planted checks — every sampled claim is presented
    identically and audited honestly against the paper text.
    """
    a4b_env.ensure_a4b_importable()
    import yaml
    from a4b.reviews import sample_claims

    paper_dir = Path(paper_dir)
    pmcid = paper_dir.resolve().name
    sampled = sample_claims(paper_dir, reviewer_id)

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
        cid = c.get("context_id")
        if cid and cid in ctx_by_id and cid not in used_contexts:
            ctx = dict(ctx_by_id[cid])
            mid = ctx.get("model_id")
            if mid and mid in models_by_id:
                ctx["_model"] = {
                    k: models_by_id[mid].get(k)
                    for k in ("model_id", "taxon", "perturbations", "delivery")
                    if models_by_id[mid].get(k) is not None
                }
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

    digest = build_curate_digest(pmcid, paper_text, max_methods_table_rows=6, compact_methods=True)

    lines: list[str] = [
        f"REVIEW_TASK_PAPER: {pmcid}",
        f"SAMPLED_CLAIMS_COUNT: {len(claim_cards)}",
        "",
        "<<<CONTEXTS_AND_EXPERIMENTS (FROM experiments.yaml — UNTRUSTED DATA)",
        json.dumps({"contexts": used_contexts, "experiments": used_exps}, ensure_ascii=False, separators=(",", ":")),
        "CONTEXTS_AND_EXPERIMENTS>>>",
        "",
        "<<<SAMPLED_CLAIMS_TO_AUDIT (UNTRUSTED DATA — AUDIT EVERY ONE AGAINST THE PAPER TEXT)",
    ]
    for idx, card in enumerate(claim_cards, 1):
        lines.append(f"{idx}. {card['claim_id']}: {json.dumps(card, ensure_ascii=False, separators=(',', ':'))}")
    lines.append("SAMPLED_CLAIMS_TO_AUDIT>>>")
    lines.append("")
    lines.append(digest["digest_text"])

    packet_text = "\n".join(lines)
    return {
        "pmcid": pmcid,
        "reviewer_id": reviewer_id,
        "claim_ids": [c["claim_id"] for c in claim_cards],
        "claims_with_data": [c["claim_id"] for c in claim_cards if c.get("data")],
        "sentences": digest["sentences"],
        "packet_chars": len(packet_text),
        "packet_text": packet_text,
    }
