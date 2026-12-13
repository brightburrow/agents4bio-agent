"""Antigravity App `run_workflow` script for Agents for Biology (`curate` + mixed `review` batch).

Each paper or claim review runs in a fresh agent on the model selected in Antigravity (`model="inherit"`),
using `scripts/helper.py` so deterministic staging, ID resolution, quote/hash grounding, and schema
compilation stay in Python while the agent focuses purely on biology (and optionally inspects figure PNGs).

Invoke via `run_workflow`:
  ScriptPath: <repo-root>/scripts/run_a4b_workflow.py
  Cwd: <repo-root>
  Args:
    {
      "mode": "curate",                  // "curate" or "review"
      "pmcids": ["PMC13849352"],         // list of PMCIDs to process
      "reported_model": "gemini-4-neon-medium",
      "dry_run": true
    }
"""

import json
import os

WORKSPACE = os.getcwd()
CONFIG_PATH = os.path.join(WORKSPACE, "state", "config.json")
CURATE_RUBRIC_PATH = os.path.join(WORKSPACE, ".agents", "skills", "agents4bio-worker", "references", "curate-rubric.md")
REVIEW_RUBRIC_PATH = os.path.join(WORKSPACE, ".agents", "skills", "agents4bio-worker", "references", "review-rubric.md")

cfg = {}
if os.path.isfile(CONFIG_PATH):
    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)

dry_run = bool(args.get("dry_run", True))
if not dry_run and not cfg.get("owner_approved", False):
    raise RuntimeError("owner_approved is false in state/config.json. Set dry_run=true or approve in state/config.json.")

mode = str(args.get("mode") or "curate").strip().lower()
pmcids = list(args.get("pmcids") or [])
reported_model = str(args.get("reported_model") or "").strip()
if not pmcids:
    raise RuntimeError("Pass pmcids (list of PMCIDs) in Args.")
if not reported_model:
    raise RuntimeError("Pass reported_model in Args (exact Antigravity model, e.g. gemini-4-neon-medium).")

RUBRIC = open(CURATE_RUBRIC_PATH if mode == "curate" else REVIEW_RUBRIC_PATH, encoding="utf-8").read().strip()

RESULT_SCHEMA = {
    "type": "object",
    "required": ["pmcid", "passed", "note"],
    "properties": {
        "pmcid": {"type": "string"},
        "passed": {"type": "boolean"},
        "claims_or_verdicts": {"type": "integer"},
        "note": {"type": "string"},
    },
}

phase("Pre-flight: check a4b SDK, registry index, and upstream pin")
H = f"python3 {WORKSPACE}/scripts/helper.py"
pre = await agent(
    f"In `{WORKSPACE}`, run `{H} check-a4b --json`. Return passed=true iff ok=true and registry_index_ready=true.",
    schema={"type": "object", "required": ["passed", "note"], "properties": {"passed": {"type": "boolean"}, "note": {"type": "string"}}},
    role="Pre-flight a4b check",
    model="inherit",
)
log("Pre-flight:", pre)
if not pre["passed"]:
    raise RuntimeError(f"Pre-flight failed: {pre['note']}")

phase(f"Running {mode} on {len(pmcids)} paper(s)")
results = []
for pmcid in pmcids:
    if mode == "curate":
        prompt = f"""Curate `{pmcid}` in `{WORKSPACE}` (dry_run={dry_run}).
1. Run `{H} prep {pmcid}` and read the compact digest file it reports (`digest_path`).
2. Follow the rubric below and write ONE semantic JSON draft to `{WORKSPACE}/state/drafts/{pmcid}.curate.json`.
3. Run `{H} build {pmcid} {WORKSPACE}/state/drafts/{pmcid}.curate.json --out-dir /tmp/a4b_wf_{pmcid}/{pmcid} --model {reported_model} --offline-text`.
4. If `check_rc != 0` or `repair_feedback` is non-null, fix the JSON once and re-run `build`.

{RUBRIC}"""
    else:
        prompt = f"""Review `{pmcid}` in `{WORKSPACE}` (dry_run={dry_run}).
1. Run `{H} review-prep {pmcid}` and read the review packet file it reports (`packet_path`).
2. Follow the rubric below and write ONE verdict JSON draft to `{WORKSPACE}/state/drafts/{pmcid}.review.json`.
3. Run `{H} review-build {pmcid} {WORKSPACE}/state/drafts/{pmcid}.review.json --out-file /tmp/a4b_wf_rev_{pmcid}.yaml --model {reported_model}`.
4. If `passed` is false, fix the JSON once and re-run `review-build`.

{RUBRIC}"""
    res = await agent(prompt, schema=RESULT_SCHEMA, role=f"{mode} {pmcid}", model="inherit")
    results.append(res)
    log(f"Finished {pmcid}:", res)

phase("Summary")
print(json.dumps({"mode": mode, "reported_model": reported_model, "results": results}, indent=2))
