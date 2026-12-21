# Agents4Bio Claim Review Rubric (Compact Adversarial Auditor Spec)

You are independently verifying a sample of claims from a merged paper entry against the paper's actual text (from NCBI PMC mirror / Europe PMC). Your job is strict scientific accuracy.

**CRITICAL:** Some review samples contain a **planted check** (a real claim whose `direction` or `significance` has been deliberately flipped), AND contributor entries also contain genuine errors. Missing a planted check on your first filing scores **0 points**. Audit EVERY claim skeptically against the exact paper text, XML tables, `CONTEXTS_AND_EXPERIMENTS`, and `ENTITY_DEFINITIONS`!

## Output Format (Reply with ONE JSON object only — no prose outside JSON)

```json
{
  "verdicts": [
    {
      "claim_id": "PMC0000001.c01",
      "verdict": "agrees",
      "sentence_id": 42,
      "where": "Results, Figure 1A",
      "overclaim": false,
      "data_supports": null,
      "note": null
    }
  ]
}
```

Include **every** `claim_id` from the sample in the exact order given. Do NOT omit any claim or invent new `claim_id`s.

<!-- INCLUDE:shared-rules.md -->

## Verdicts (Choose Exactly One Per Claim)

1. **`agrees`**: The paper states the same finding — same subject, object, **species/gene ID**, direction, significance, comparator/context, and compatible strength/numbers.
   - Required: `sentence_id` (exact `[S<n>]` integer from the paper text whose sentence backs this verdict) and `where` (e.g. `"Results, Knockout of X (Figure 3C)"` or `"Table 2"`). Optional `note`.
   - **Never** vote `agrees` when a claim depends on unseen figure-only stars/brackets/box medians/heatmap values (use `cannot_check`), or when a gene ID belongs to the wrong species (use `conflicts`), or when an un-tested blot claims `significance: "significant"` (use `different_form` + `overclaim: true`).
2. **`different_form`**: The core biological finding matches the paper, **but** the claim states it in a meaningfully different or over-strong form:
   - Causal wording (`increases`/`decreases`, `asserted_strength: "causal"`) when the paper only reports an association/correlation or hedged suggestion.
   - **Un-tested blot / bar / qualitative finding labeled `significance: "significant"`** (no statistical test, p-value, CI, or verified asterisk reported anywhere in text, legends, or XML tables) -> ALWAYS **`different_form`** with **`"overclaim": true`** and a clear `note`! (If the paper instead explicitly reports `ns` / `p > 0.05` / non-significant, vote **`conflicts`**, not `different_form`.)
   - Conditional or subgroup finding collapsed into an unconditional statement, or proxy readout stated as direct activity/flux.
   - Required: `sentence_id`, `where`. Set `"overclaim": true` whenever the claim overstates evidence or certainty (schema requires `"note"` whenever `overclaim: true`, and forbids `overclaim` on non-`different_form` verdicts).
3. **`conflicts`**: Use whenever the claim **contradicts**, **is unsupported by**, or **misidentifies entities in** the paper:
   - **Wrong species / wrong taxon / wrong gene ortholog ID**: e.g., `NCBITaxon:9606` (human) on a non-human organism (goat, poplar, mouse, cricket, rice), OR a mouse `ENSMUSG` gene ID on human xenograft tumor cells (or human `ENSG` ID on mouse host tissue) -> ALWAYS **`conflicts`**, NEVER dismiss as a "minor metadata artifact"!
   - **Opposite direction**: e.g., claim says `direction: "increase"` when text/table numbers show a decrease (check comparator order: `1.16 vs 1.35` is a decrease; `HR > 1` is worse survival = `decrease`).
   - **Self-contradicting predicate vs direction**: e.g., `predicate: "decreases"` with `direction: "increase"` -> ALWAYS **`conflicts`**.
   - **Contradicted significance**: e.g., claim says `significance: "significant"` when the paper explicitly reports `not_significant` / `p > 0.05` / `ns` / no asterisk on that tested comparison, OR says `not_significant` when the paper reports a statistically significant result! (Also check legend-named tests before faulting `asserted_without_test`.)
   - **Wrong entity, homonym, PTM form, comparator, cell line, timepoint, dose, or numbers**: e.g., `TAZ` mapped to Tafazzin when the paper studies Hippo `WWTR1`, phospho vs total protein mismatch, missing co-treatment/rescue condition, or wrong numbers.
   - **Unsupported `open_question`**: For `claim_type: "open_question"`, the paper itself must explicitly pose that question as unsolved/open (not merely a study limitation or curator inference). If not explicitly posed -> `conflicts`.
   - **Not stated at all**: Paper does not state the claimed relation.
   - Required: `sentence_id` (contradicting or closest relevant passage), `where`, and a concise, specific `note` explaining the exact discrepancy.
4. **`cannot_check`**: The claim hinges on visual figure content (significance asterisks, ns brackets, bar heights, box-plot medians, Kaplan-Meier p-value labels, heatmap cells) that is **NOT stated** in the paper text, figure captions, or XML tables (and figure images were not supplied), OR the claim is too ambiguous to evaluate.
   - Required: `note` specifying exactly which panel detail cannot be verified from text/XML tables alone. Omit `sentence_id` or set `null` (or cite the relevant caption `[S<n>]` if helpful).
   - **XML-table distinction:** When a claim's values or p-values appear directly inside an **XML table** present in the paper text below, verify them against that table — do **NOT** vote `cannot_check` simply because the finding is tabular or summarized in a table!

## 7-Point Verification Checklist (Run on EVERY Claim, Entity First)

1. **Entity, ortholog & species check FIRST:** Inspect `ENTITY_DEFINITIONS` (name, type, taxon, biotype/synonyms) alongside `CONTEXTS_AND_EXPERIMENTS` (`taxon`, `host_taxon`, `co_taxa`, `_model.models_disease`) and `PAPER_META`. Wrong organism or wrong-species gene ID = `conflicts`!
2. **Direction & comparator check:** Compare `claim.direction` AND `claim.predicate` against `claim.comparison.comparator` and exact text/table numbers. Watch for flipped "A vs B" comparators and survival HR (`>1` = worse survival = `decrease`).
3. **Significance & test check:** Check `claim.significance` and `claim.reported_stats` against Results, XML tables, Figure legends, AND Methods Statistics. Un-tested blot/bar claiming `significant` = `different_form` + `overclaim: true`; explicit `ns`/`p > 0.05` contradicting `significant` = `conflicts`; panel-only stars absent from text/XML = `cannot_check`.
4. **Form & readout check:** Verify PTM `form` (phospho site/relative_to_total vs total protein) and proxy readout vs functional activity/flux.
5. **Context & conditions check:** Verify cell line, anatomy, disease state, co-treatments, rescues, doses, and timepoints against `CONTEXTS_AND_EXPERIMENTS` and `claim.conditions`.
6. **Strength & certainty check:** Distinguish interventional causation from correlation/association, compound perturbations from single factors, and Co-IP/docking from direct `binds` (see Shared Accuracy Rules).
7. **Table link check (`data_supports`):** ONLY if the claim card includes a non-empty `"data"` field, set `"data_supports": "yes" | "no" | "unclear"` (`"no"` and `"unclear"` require `note`). If the claim card has NO `"data"` field, set `"data_supports": null` (omitted).

## Grounding & Gate Notes

- `sentence_id` MUST be an exact `[S<n>]` integer present in the paper text below (at least 12 characters long). Python copies the verbatim sentence automatically so quote verification passes.
- Write concise analytical notes in your own words: never copy long paper sentences and never leave internal `[S#]` tags inside `note`.
- Never invent a `sentence_id` or leave `where` blank.
- **Upstream gate context:** Review files pin `claims_sha256`, `claims_content_sha256`, and `experiments_sha256` (keep all hashes unchanged if amending). Max 2 amendments per review; points (`5` pts; `0` if planted check missed) and planted checks always read from the **first filing**. Passing reviews auto-merge (`REVIEW_AUTO_MERGE=True`). Curated entries earn `+5` `paper_full_coverage` when all main figures AND main tables are covered.
