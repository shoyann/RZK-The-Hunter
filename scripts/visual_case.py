#!/usr/bin/env python3
"""Initialize and score a multi-signal image/video geolocation case."""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"

FILES = {
    "visual-clues.csv": TEMPLATES / "visual-clue-inventory.csv",
    "location-candidates.csv": TEMPLATES / "location-candidate-matrix.csv",
    "image-geolocation-report.md": TEMPLATES / "image-geolocation-report.md",
}

QUICK_NOTES = """# Visual Case Notes

- Requested output and precision:
- Original source or file:
- Decisive observation and evidence reference:
- Working answer and confidence:
- Strongest relevant alternative or contradiction, and check:
- Unresolved uncertainty or next useful action:

Keep observations separate from interpretations. Add only evidence needed for the
requested answer; do not invent extra candidates to fill a quota. Escalate to
full mode if ambiguity, conflicting evidence or a precise viewpoint requires it.
Full mode adds templates without replacing these notes.

Detailed guidance when needed: workflows/image-video-geolocation.md and
references/hypothesis-convergence.md in the skill package.
"""

QUICK_CHECKLIST = """# Visual Investigation Checklist

Use only checks relevant to the requested precision; mark others not applicable.

- [ ] Requested output and available original source identified
- [ ] Answer linked to the decisive observed evidence
- [ ] Relevant ambiguity or strongest contradiction checked
- [ ] Exact identity/viewpoint, date or carrier completeness checked when required
- [ ] Confidence, limitations and remaining uncertainty stated

Escalate to full mode when the evidence needs structured comparison. Additional
candidates, crops and falsification tests need a concrete information benefit.
"""

FULL_CHECKLIST = """# Visual Investigation Checklist

Use templates and checks only where they affect the requested answer. For an
ordinary lookup, direct support and a relevant ambiguity check may be sufficient.
Exact identification requires discriminating evidence; viewpoint, historical and
multi-frame questions also need the corresponding geometry, time or carrier check.
No fixed number of clue families, candidates or falsification tests is required.

- [ ] Requested target and required precision defined
- [ ] Relevant original evidence preserved; hash if provenance needs it
- [ ] Scene observations distinguished from interpretation
- [ ] Crops or alternate OCR readings inspected where they could resolve ambiguity
- [ ] Useful clues and genuine competing candidates compared, if any
- [ ] Source lineages recorded for evidence used in the answer
- [ ] Near-match or strongest-alternative test performed for ambiguous/exact identity
- [ ] Camera/object/road geometry verified when the answer depends on viewpoint
- [ ] Relevant historical date or carrier completeness verified when required
- [ ] Contradictions and unresolved questions reported
"""


def init_case(case_dir: Path, force: bool = False, mode: str = "full") -> int:
    if mode not in {"quick", "full"}:
        raise ValueError("mode must be quick or full")
    case_dir.mkdir(parents=True, exist_ok=True)
    created = []
    skipped = []
    for output_name, template in (FILES.items() if mode == "full" else ()):
        destination = case_dir / output_name
        if destination.exists() and not force:
            skipped.append(output_name)
            continue
        shutil.copyfile(template, destination)
        created.append(output_name)

    if mode == "quick":
        notes = case_dir / "case-notes.md"
        # Notes are analyst work, not a template to reset with --force.
        if notes.exists():
            skipped.append(notes.name)
        else:
            notes.write_text(QUICK_NOTES, encoding="utf-8")
            created.append(notes.name)

    checklist = case_dir / "workflow-checklist.md"
    if not checklist.exists() or force:
        checklist.write_text(
            QUICK_CHECKLIST if mode == "quick" else FULL_CHECKLIST,
            encoding="utf-8",
        )
        created.append("workflow-checklist.md")
    else:
        skipped.append("workflow-checklist.md")

    print(f"Case directory: {case_dir}")
    if created:
        print("Created:", ", ".join(created))
    if skipped:
        print("Skipped existing files:", ", ".join(skipped))
    return 0


def parse_float(value: str, field: str, row_number: int) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"row {row_number}: invalid {field}={value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"row {row_number}: {field} must be finite, got {value!r}")
    return parsed


def _parse_matrix(matrix_path: Path) -> list[dict]:
    if not matrix_path.exists():
        raise FileNotFoundError(f"Matrix not found: {matrix_path}")
    rows: list[dict] = []
    with matrix_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {
            "candidate_id",
            "candidate_name",
            "clue_weight",
            "match_score_minus2_to_plus2",
        }
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise KeyError(f"Missing columns: {', '.join(sorted(missing))}")

        for row_number, row in enumerate(reader, start=2):
            candidate_id = (row.get("candidate_id") or "").strip()
            if not candidate_id:
                continue
            candidate_name = (row.get("candidate_name") or candidate_id).strip()
            weight = parse_float(row.get("clue_weight", ""), "clue_weight", row_number)
            if weight < 0:
                raise ValueError(f"row {row_number}: clue_weight must be non-negative")
            score = parse_float(
                row.get("match_score_minus2_to_plus2", ""),
                "match_score_minus2_to_plus2",
                row_number,
            )
            if score < -2 or score > 2:
                raise ValueError(f"row {row_number}: match score must be between -2 and +2")
            weighted = weight * score
            if not math.isfinite(weighted):
                raise ValueError(f"row {row_number}: weighted score exceeds the finite numeric range")
            rows.append({
                "row_number": row_number,
                "candidate_id": candidate_id,
                "candidate_name": candidate_name,
                "clue_id": (row.get("clue_id") or f"row-{row_number}").strip(),
                "weight": weight,
                "score": score,
                "weighted": weighted,
                "source_lineage": (row.get("source_lineage") or "").strip(),
                "contradiction_note": (row.get("contradiction") or "").strip(),
                "verification_status": (row.get("verification_status") or "").strip(),
            })
    return rows


def score_candidates(matrix_path: Path, veto: bool = False, as_json: bool = False) -> int:
    try:
        parsed_rows = _parse_matrix(matrix_path)
    except (FileNotFoundError, KeyError) as exc:
        print(str(exc).strip("'\""), file=sys.stderr)
        return 2

    totals: dict[str, float] = defaultdict(float)
    names: dict[str, str] = {}
    positive: dict[str, int] = defaultdict(int)
    negative: dict[str, int] = defaultdict(int)
    contradictions: dict[str, int] = defaultdict(int)
    weighted_contradictions: dict[str, int] = defaultdict(int)

    for entry in parsed_rows:
        cid = entry["candidate_id"]
        total = totals[cid] + entry["weighted"]
        if not math.isfinite(total):
            raise ValueError(f"row {entry['row_number']}: candidate total exceeds the finite numeric range")
        totals[cid] = total
        names[cid] = entry["candidate_name"]
        if entry["score"] > 0:
            positive[cid] += 1
        elif entry["score"] < 0:
            negative[cid] += 1
        if entry["score"] == -2:
            contradictions[cid] += 1
            if entry["weight"] > 0:
                weighted_contradictions[cid] += 1

    if not totals:
        if as_json:
            print("[]")
        else:
            print("No scored candidate rows found.")
        return 0

    if veto:
        ranked = sorted(
            totals,
            key=lambda key: (weighted_contradictions[key] > 0, -totals[key], key),
        )
    else:
        ranked = sorted(totals, key=lambda key: totals[key], reverse=True)

    if as_json:
        out = [
            {
                "candidate_id": cid,
                "candidate_name": names[cid],
                "status": "FALSIFIED" if (veto and weighted_contradictions[cid] > 0) else "VIABLE",
                "weighted_total": round(totals[cid], 4),
                "positive": positive[cid],
                "negative": negative[cid],
                "direct_contradictions": contradictions[cid],
            }
            for cid in ranked
        ]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if veto:
        print("candidate_id\tcandidate_name\tstatus\tweighted_total\tpositive\tnegative\tdirect_contradictions")
        for cid in ranked:
            status = "FALSIFIED" if weighted_contradictions[cid] > 0 else "VIABLE"
            print(
                f"{cid}\t{names[cid]}\t{status}\t{totals[cid]:.2f}"
                f"\t{positive[cid]}\t{negative[cid]}\t{contradictions[cid]}"
            )
    else:
        print("candidate_id\tcandidate_name\tweighted_total\tpositive\tnegative\tdirect_contradictions")
        for cid in ranked:
            print(
                f"{cid}\t{names[cid]}\t{totals[cid]:.2f}"
                f"\t{positive[cid]}\t{negative[cid]}\t{contradictions[cid]}"
            )
    print("\nScores organize evidence; they do not override a direct contradiction or missing geometry.")
    return 0


def adjudicate_candidates(matrix_path: Path, as_json: bool = False) -> int:
    """Hard-veto falsification + source-lineage deduplication + relative Bayesian support."""
    try:
        parsed_rows = _parse_matrix(matrix_path)
    except (FileNotFoundError, KeyError) as exc:
        print(str(exc).strip("'\""), file=sys.stderr)
        return 2

    if not parsed_rows:
        payload = {"schema_version": 1, "verdict": "NO_CANDIDATES", "candidates": []}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else "No scored candidate rows found.")
        return 0

    by_cand: dict[str, list[dict]] = defaultdict(list)
    names: dict[str, str] = {}
    for entry in parsed_rows:
        by_cand[entry["candidate_id"]].append(entry)
        names[entry["candidate_id"]] = entry["candidate_name"]

    summaries = []
    for cid, rows in by_cand.items():
        # Deduplicate positive support rows that share a non-empty source_lineage
        lineage_best_pos: dict[str, float] = {}
        unlined_pos_sum = 0.0
        neg_sum = 0.0
        raw_total = 0.0
        contradictions = []
        distinct_support_lineages: set[str] = set()
        collapsed_duplicates = 0

        for r in rows:
            raw_total += r["weighted"]
            if not math.isfinite(raw_total):
                raise ValueError(f"row {r['row_number']}: candidate total exceeds the finite numeric range")
            if r["score"] == -2 and r["weight"] > 0:
                contradictions.append({
                    "clue_id": r["clue_id"],
                    "weight": r["weight"],
                    "note": r["contradiction_note"] or "direct contradiction (-2)",
                })
            if r["score"] > 0 and r["weight"] > 0:
                lin = r["source_lineage"].casefold()
                if lin:
                    distinct_support_lineages.add(lin)
                    if lin in lineage_best_pos:
                        collapsed_duplicates += 1
                        lineage_best_pos[lin] = max(lineage_best_pos[lin], r["weighted"])
                    else:
                        lineage_best_pos[lin] = r["weighted"]
                else:
                    distinct_support_lineages.add(f"unlabeled:{r['clue_id']}")
                    unlined_pos_sum += r["weighted"]
            elif r["score"] < 0 and r["weight"] > 0:
                neg_sum += r["weighted"]

        dedup_score = sum(lineage_best_pos.values()) + unlined_pos_sum + neg_sum
        falsified = len(contradictions) > 0
        summaries.append({
            "candidate_id": cid,
            "candidate_name": names[cid],
            "status": "FALSIFIED" if falsified else "VIABLE",
            "dedup_evidence_score": round(dedup_score, 4),
            "raw_linear_score": round(raw_total, 4),
            "collapsed_duplicate_rows": collapsed_duplicates,
            "independent_support_lineages": len(distinct_support_lineages),
            "direct_contradictions": len(contradictions),
            "contradiction_details": contradictions,
            "relative_support_prob": 0.0,
        })

    # Rank viable candidates first by dedup_evidence_score, falsified candidates strictly quarantined below.
    summaries.sort(key=lambda item: (item["status"] == "FALSIFIED", -item["dedup_evidence_score"], item["candidate_id"]))

    viable = [s for s in summaries if s["status"] == "VIABLE"]
    if viable:
        # Softmax over deduplicated log-evidence scores (temperature=2.0 for calibrated spread)
        max_s = max(s["dedup_evidence_score"] for s in viable)
        exps = [math.exp((s["dedup_evidence_score"] - max_s) / 2.0) for s in viable]
        denom = sum(exps) or 1.0
        for s, e in zip(viable, exps):
            s["relative_support_prob"] = round(e / denom, 4)

    # Identify top separating clue between #1 and #2 viable candidates
    top_discriminator = None
    if len(viable) >= 2:
        c1, c2 = viable[0]["candidate_id"], viable[1]["candidate_id"]
        c1_clues = {r["clue_id"]: r["weighted"] for r in by_cand[c1]}
        c2_clues = {r["clue_id"]: r["weighted"] for r in by_cand[c2]}
        shared = set(c1_clues) | set(c2_clues)
        if shared:
            best_clue = max(shared, key=lambda k: abs(c1_clues.get(k, 0.0) - c2_clues.get(k, 0.0)))
            top_discriminator = {
                "clue_id": best_clue,
                "leader_score": round(c1_clues.get(best_clue, 0.0), 3),
                "runner_up_score": round(c2_clues.get(best_clue, 0.0), 3),
                "margin": round(c1_clues.get(best_clue, 0.0) - c2_clues.get(best_clue, 0.0), 3),
            }

    if not viable:
        verdict = "ALL_FALSIFIED_REOPEN"
    elif len(viable) == 1:
        verdict = (
            "SINGLE_VIABLE_CHECK_GATE"
            if viable[0]["independent_support_lineages"] >= 2
            else "SINGLE_VIABLE_NEEDS_INDEPENDENT_MECHANISM"
        )
    else:
        margin = viable[0]["dedup_evidence_score"] - viable[1]["dedup_evidence_score"]
        if margin >= 3.0 and viable[0]["independent_support_lineages"] >= 2:
            verdict = "LEADING_VIABLE_CHECK_GATE"
        else:
            verdict = "AMBIGUOUS_NEED_DISCRIMINATOR"

    report = {
        "schema_version": 1,
        "operation": "candidate_adjudication",
        "verdict": verdict,
        "viable_count": len(viable),
        "falsified_count": len(summaries) - len(viable),
        "top_discriminator": top_discriminator,
        "candidates": summaries,
        "note": (
            "Hard falsification veto quarantines any candidate with a weighted direct contradiction (-2). "
            "Deduplicated lineage scores prevent copied sources from inflating support, but final certainty "
            "still requires passing the common convergence gate and geometry/time checks."
        ),
    }

    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"Verdict: {verdict} (viable={len(viable)}, falsified={len(summaries) - len(viable)})")
    print("candidate_id\tcandidate_name\tstatus\tdedup_score\trel_prob\tlineages\tcontradictions")
    for s in summaries:
        print(
            f"{s['candidate_id']}\t{s['candidate_name']}\t{s['status']}\t"
            f"{s['dedup_evidence_score']:.2f}\t{s['relative_support_prob']:.2f}\t"
            f"{s['independent_support_lineages']}\t{s['direct_contradictions']}"
        )
    if top_discriminator:
        print(
            f"\nTop discriminator between #1 and #2 viable: {top_discriminator['clue_id']} "
            f"(margin {top_discriminator['margin']:+.2f})"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="initialize a visual investigation directory")
    init_parser.add_argument("case_dir", type=Path)
    init_parser.add_argument("--mode", choices=("quick", "full"), default="full",
                             help="quick notes/checklist or full templates (default: full)")
    init_parser.add_argument("--force", action="store_true", help="overwrite existing template files")

    score_parser = subparsers.add_parser("score", help="aggregate a filled candidate matrix")
    score_parser.add_argument("matrix", type=Path)
    score_parser.add_argument("--veto", action="store_true",
                              help="quarantine candidates with weighted direct contradictions (-2) as FALSIFIED")
    score_parser.add_argument("--json", action="store_true", help="output structured JSON")

    adj_parser = subparsers.add_parser(
        "adjudicate",
        help="hard-veto falsification, source-lineage deduplication, and Bayesian support adjudication",
    )
    adj_parser.add_argument("matrix", type=Path)
    adj_parser.add_argument("--json", action="store_true", help="output structured JSON")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "init":
            return init_case(args.case_dir, args.force, args.mode)
        if args.command == "score":
            return score_candidates(args.matrix, args.veto, args.json)
        if args.command == "adjudicate":
            return adjudicate_candidates(args.matrix, args.json)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
