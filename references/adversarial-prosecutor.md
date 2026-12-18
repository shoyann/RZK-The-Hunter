# Adversarial Prosecutor & Parallel Lane Protocol

Use in **Deep** mode before finalizing a precise claim, or after two stalled
rounds on a high-stakes ambiguity. Never invoke for ordinary `Lookup` tasks.

## Why self-falsification fails

When one continuous context proposes Candidate A and then tries to test
Candidate A, its prior reasoning saturates attention and subtly steers queries
toward confirmation. Separate **discovery** from **prosecution**.

## 1. Parallel investigation lanes (when host supports subagents)

When an investigation splits into independent mechanisms (e.g., complex
geolocation, historical reconstruction, or corporate/infrastructure attribution),
fan out narrow, isolated workers instead of serializing every check in one thread:

| Lane | Scope | Deliverable |
|---|---|---|
| **Forensic & Carrier** | Run `media_forensics.py inspect`, `visual_ops.py grid/crop/rectify/decode-carriers` | Verified raw observations, hashes, decoded payloads, crisp crops |
| **Spatial & Chrono Math** | Run `overpass_compiler.py` and `geo_solver.py` | Candidate coordinate shortlist, shadow windows, camera ray geometry |
| **Archive & Entity Pivot** | Run `osint_probe.py` (Wayback CDX, RDAP/DoH/CT, GLEIF/Wikidata) | Primary dated records, former names/domains, URL lineage audit |

Keep workers read-only with respect to final conclusions. The coordinator
collects evidence IDs, runs `visual_case.py adjudicate` if competing candidates
exist, and gates the final verdict.

## 2. Fresh-Context Prosecutor (红队检察官)

Before declaring a precise `Deep` finding `resolved`, pass a **stripped handoff
packet** to a fresh subagent (or, on single-agent hosts, perform an explicit
cold-reset audit pass that treats the proposed answer as hostile):

```text
PROSECUTOR PACKET (do NOT include the detective's persuasive narrative):
- Exact user question, required precision, and relevant date/era
- Raw supplied artifacts (paths/hashes) or primary evidence excerpts
- Proposed answer and claimed confidence
- Cited evidence IDs / URLs
```

### Mandatory 5-Point Attack Mandate

The Prosecutor's sole objective is to **falsify** the proposed answer using the
cheapest decisive check across five vectors:

1. **Near-match twin hunt:** Does another statue, storefront, branch, namesake
   company, or town match the same visible/textual theme better?
2. **Source-lineage collapse:** Run `osint_probe.py url-lineage` (and check
   syndication/copying). Do the cited "multiple sources" collapse to one
   underlying article, address database, or reposted photograph?
3. **Geometry & viewpoint falsification:** Run `geo_solver.py camera-check` or
   `overpass_compiler.py reverse-context --camera-heading`. Does left-to-right
   landmark order, shadow azimuth, or "street behind photographer" contradict the
   proposed spot?
4. **Temporal interval attack:** Does the cited record actually prove the fact
   at the **required historical time**, or does it conflate upload/archive/2026
   street-view state with the requested era?
5. **Unprocessed primary artifact:** Did the detective skip a frame in a GIF/APNG,
   a trailing payload, a blurred corner crop, an alternate carrier transform, or
   a documented former domain?

## 3. Adjudication rule

- **Prosecutor finds a verified contradiction:** Mark the candidate `FALSIFIED`
  (`score = -2` in `visual_case.py adjudicate`), reopen only the affected
  assumption, and return to investigation within the execution-mode budget.
- **Prosecutor finds an unresolved gap (no contradiction, but missing proof):**
  Either run the single cheapest discriminator within budget, or downgrade the
  ending outcome to `bounded_uncertain` at the supported granularity.
- **Prosecutor finds no defect across applicable vectors:** Proceed to the
  [common convergence gate](hypothesis-convergence.md#common-convergence-gate).

Safety boundaries and official wanted/fugitive activation gates apply identically
to every parallel worker and Prosecutor pass.
