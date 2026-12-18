# Changelog

## Unreleased

## 2.1.1

- **Lossless Two-Stage Frame Deduplication (`scripts/visual_ops.py`, `scripts/fast_triage.py`)**: Fixed a false-skip hazard in animated/multi-frame carrier decoding where a 9×8 perceptual `dHash` could collide on frames differing only in a small corner or subtle region (e.g. a corner digit, micro-QR, or stego tweak in a 1280×720 frame). Replaced lossy `dHash` skipping with a two-stage lossless check: 9×8 `dHash` now serves strictly as a fast bucket filter (`~0.7ms`), and any collision triggers exact C-level `BLAKE2b` full-pixel verification before skipping.
- **Automatic Subtle-Diff ROI Pinpointing**: When two frames share the same macro `dHash` but differ in actual pixels, `decode-carriers` never skips the frame, reports the exact `subtle_frame_diffs` bounding box (`changed_bbox_px`), and automatically runs carrier decoding on a native-resolution padded crop of localized changes.
- **Explicit `--no-dedup` Flag**: Added `--no-dedup` to both `visual_ops.py decode-carriers` and `fast_triage.py media` for analysts who want unconditional per-frame processing in Deep forensics.

## 2.1.0

- **Single-Turn Concurrent Triage (`scripts/fast_triage.py`)**: Collapsed 3–4 sequential cold-start turns into ONE parallel call for local media (forensics + `A1..D4` grid + carrier sweep + auto-derived EXIF FOV & expected solar shadow cross-check) and domains (RDAP + 8-way DoH + `crt.sh` + TLS + optional Wayback CDX).
- **Network Concurrency, Hedged Racing & Caching**: Upgraded `scripts/osint_probe.py` to query all 8 DoH record types concurrently with independent `crt.sh` timeouts and atomic disk TTL caching (`--cache-dir`); upgraded `scripts/overpass_compiler.py` with hedged mirror racing (`--hedge-delay`) and TTL response caching so sluggish primary mirrors no longer stall investigations.
- **Hot-Path Micro-Optimizations (5x–100x faster)**:
  - `scripts/media_forensics.py`: Replaced byte-by-byte JPEG scan with C-level `bytes.find(b"\xff")` jump scanning, switched ELA block stats from per-pixel Python lists to C-level `PIL.ImageStat` (`compress_level=1`), and accelerated perceptual hash thumbnails.
  - `scripts/geo_solver.py`: Precomputed daily solar ephemeris + analytic sunrise/sunset daylight windows + coarse-to-fine scanning for full 365-day zero-skip `shadow-time` inversion (~20x faster) and eliminated repeated ephemeris recalculation inside `shadow-locate`.
  - `scripts/visual_ops.py`: Parallelized `variants` generation and `decode-carriers` across threads, added frame-level `dHash` deduplication and `--fast` 5-transform tier, and switched lossless PNG writes to `compress_level=1`.
  - `scripts/cataloglib.py` / `search_catalog.py` / `select_tools.py`: Added single-pass `CatalogIndex` inverted index + ASCII fast-path normalization + once-per-query regex compilation.
- **Token-Trimmed Cheatsheet**: Added a one-screen quick command card to `references/forensic-solvers.md` and updated package verification and speed/regression test coverage.

## 2.0.0

- **L1 Offline Media Forensics (`scripts/media_forensics.py`)**: Added deterministic binary triage (SHA-256/SHA-1/MD5, magic-vs-extension checks, EXIF/GPS/XMP/DJI/C2PA extraction, PNG `tEXt`/`zTXt`/`iTXt`/`acTL` parsing, trailing polyglot payload detection & extraction, multi-frame extraction, PDF metadata/URI carving, perceptual `dHash`/`aHash` image comparison, and Error Level Analysis heatmaps with provenance sidecars).
- **L1 Active Visual Microscope (`scripts/visual_ops.py`)**: Added annotated coordinate grid overlays (`A1..D4`), native 1:1 deterministic crops with optical/channel/Otsu/CLAHE enhancements, pure-Python + Pillow 4-point projective homography rectification for angled signs/plaques, multi-variant contact sheets, and multi-transform/multi-frame structured visual carrier decoding (`decode-carriers`).
- **L2 Astronomical & Camera Geometry Solver (`scripts/geo_solver.py`)**: Added pure-Python NOAA/Meeus solar position, inverse shadow-to-time window solving, inverse shadow-to-Earth-coordinate solving with uncertainty bounding boxes, geodesic bearing/behind-photographer geometry, two-landmark spherical ray triangulation, left-to-right visual landmark consistency checking, and EXIF FOV/distance estimation.
- **L2 OSM Overpass Spatial Topology Compiler (`scripts/overpass_compiler.py`)**: Added bounded multi-constraint spatial intersection compiler with 40+ built-in OSINT presets (`--anchor` + repeatable `--near FEATURE:RADIUS_M`), dry-run default with optional `--execute`, and camera-heading sector classification (`AHEAD`/`BEHIND`/`LEFT`/`RIGHT`) for surrounding roads and POIs.
- **L3 Zero-Key Primary-Source Probe (`scripts/osint_probe.py`)**: Added concurrent public-only probes for Wayback Machine CDX historical captures, IANA RDAP + DoH DNS + `crt.sh` Certificate Transparency + live TLS leaf certs, RIPEstat IP/ASN/rDNS, GLEIF LEI + Wikidata entity registries, SSRF private-IP guards, direct `evidence_ledger.py add-batch` JSONL export, and offline URL canonicalization & source-lineage collapse auditing.
- **L4 Hard Falsification Veto & Adjudication (`scripts/visual_case.py`)**: Added `adjudicate` and `score --veto` to strictly quarantine candidates with weighted direct contradictions (`-2`) as `FALSIFIED`, deduplicate copied `source_lineage` support rows, compute relative Bayesian support across viable candidates, and identify the top separating discriminator while keeping legacy `score` output backward-compatible.
- **L5 Word-Boundary BM25 Catalog Retrieval (`scripts/cataloglib.py`, `search_catalog.py`, `select_tools.py`)**: Fixed short-token substring false matches (e.g. `ip` matching `wikipedia`/`description`), added corpus BM25 IDF weighting, and expanded Chinese OSINT query expansions from 29 to 59 concepts.
- **L6 Adversarial Prosecutor & Pivot/Habitat Atlas**: Added `references/adversarial-prosecutor.md` (parallel lanes + zero-narrative fresh-context red-team falsification), `references/pivot-habitat-atlas.md` (entity pivot graph + regional/specialist producer habitats), and `references/forensic-solvers.md`, routed conditionally from `SKILL.md` without adding overhead to `Lookup` tasks.

## 1.6.1

- Single evidence entries now use the same header validation, newline handling and atomic writes as batch entries.
- Visual evidence boards hash the exact image and specification bytes used to render each board.
- Catalog refreshes maintain snapshot details in ATTRIBUTION.md. The README now focuses on installation and everyday use.

## 1.6.0

- Added an optional offline visual evidence-board renderer for an original image, reference photographs or maps, source credits, matching observations and unresolved questions
- Preserved aspect ratio and source files, recorded input hashes and display transformations in a provenance sidecar, and kept unverified camera position visible by default
- Added explicit camera-verification evidence requirements, output/input collision checks and multilingual font support; rendering itself does not validate claims or calibrate confidence
- Routed visual investigations to this helper only when a comparison is useful or requested; no mandatory rendering stage, extra search quota or performance claim
- Added renderer regression coverage and included its optional Pillow dependency in CI

## 1.5.0

- Added Lookup/Standard/Deep routing and bounded completion outcomes, keeping user hard budgets and guarded workflow requirements authoritative
- Replaced the large default workflow with a focused entrypoint and conditional references; unified precise-conclusion rules and made compact reports/notes the default
- Split visual investigation into coarse and precise work without fixed clue, candidate or tool quotas; retained exact-scene, independent-evidence and geometry checks for precise claims
- Changed catalog search defaults to 3 results and compact JSON; added field projection, full-detail compatibility, stage selection and explicit all-stage plans
- Added validated, atomic JSONL evidence batches and optional quick visual case initialization with non-destructive upgrades
- Serialized ledger writes with an exclusive lock so concurrent single/batch additions cannot silently overwrite evidence
- Kept the v1 trajectory auditor unchanged and documented separate optional usage records; no model A/B trial or end-to-end performance claim accompanies this release
- Added CLI, batch-integrity, visual initialization and package regression coverage

## 1.4.1

- Fixed unrelated catalog queries receiving a positive score solely from low-risk preference; retained English/Chinese matching and existing CLI no-result behavior
- Rejected non-finite visual scores/weights, negative weights and arithmetic overflow before emitting rankings; retained valid negative match scores and zero weights
- Added explicit finalization lifecycle reporting: investigation after a conclusion supersedes it and may freely continue, resolve new evidence and record a new conclusion
- Made strict audit flag a reopened investigation without a fresh finalization, while allowing repeated investigation/finalization cycles and preserving historical warnings
- Added search, numeric-input and reopening CLI regressions, and included visual scoring tests in the release manifest

## 1.4.0

- Added Adaptive Investigation Strategy: choose a discriminatory action before its tool; execute or explicitly defer the fastest falsifier before expanding an unverified branch
- Added qualitative representation/habitat pivots, time-indexed evidence handling, source-lifetime awareness, AI fidelity guidance and deterministic/manual fallbacks
- Added a compact strategy checkpoint for query-family evolution, deferred clues and documented technique transfer without an automatic memory database
- Added a read-only trajectory auditor with evidenced-progress validation, advisory stalls, source-cluster repetition, hypothesis/contradiction latency and finalization warnings
- Added synthetic positive/negative trace regressions plus ten perturbed raw task packets for future matched model evaluations
- Documented v1.3 baseline integrity results, minimal architecture, ablation protocol and explicit limits: no measured end-to-end solve-rate improvement is claimed
- Integrated strategy into existing hypothesis, visual, query and tool-selection routes; preserved safety, wanted-person gates and convergence requirements
- Kept the catalog snapshot unchanged and synchronized version markers and release manifest
- Moved the skill version into supported `metadata.version` frontmatter and added AIS package-completeness checks

## 1.3.0

- Promoted the guarded `wanted-person-location-intelligence` workflow into the released package for adults covered by an active official wanted/fugitive notice
- Added direct routing from `SKILL.md` for verified official wanted/fugitive cases instead of relying only on the generic people-research workflow
- Added activation requirements for official status verification, identity matching, lawful purpose, adult target status, and public/lawfully supplied evidence
- Enabled bounded public-source location inference for verified wanted-person cases, including recent-location clue correlation and exact geolocation when evidence supports it
- Added mandatory freshness labels, confidence, contradiction/falsification checks, and official-status rechecks before finalizing a location finding
- Added wanted-person capabilities to `skill.json` and synchronized package metadata, documentation, and release markers to `1.3.0`
- Added package-integrity checks that fail CI if the wanted-person workflow drifts out of the manifest, core routing, metadata, safety policy, README, or people-research handoff
- Upgraded the release pipeline so a verified `main` build can create the missing version tag and publish the matching GitHub Release automatically, while refusing mismatched tags or duplicate releases
- Preserved hard boundaries against private-account access, credential/breach data, device/carrier/brokered telemetry, deception, third-party contact, continuous live surveillance, and tactical apprehension guidance

## 1.2.0

- Added a mandatory primary-evidence queue so unresolved first-party artifacts block final convergence
- Added an explicit hypothesis ledger with support, contradictions, falsifiers, independence, and state transitions
- Added a convergence gate that separates plausible/high-confidence findings from submission-safe final answers
- Added a rejection/retry loop modeled on agentic test-fail-inspect-revise-retest behavior; rejected answers now reopen evidence instead of encouraging wording brute force
- Added structured visual-carrier handling for alternate QR/barcode/layered-artifact decodes when rotation, mirror, inversion, or other transformations are source-signaled or structurally motivated
- Added `references/hypothesis-convergence.md` with a reusable investigation state machine and premature-convergence controls
- Hardened the evidence-confidence rubric against search-coincidence clusters and unprocessed primary evidence

## 1.1.1

- Added lawful human CAPTCHA checkpoints without allowing automated CAPTCHA circumvention or verification-token handling
- Clarified purpose-bound private-person profiling rules and proportionality limits
- Unified package version metadata and release validation around a canonical `VERSION` file

## 1.1.0

- Rebuilt the image/video geolocation workflow around exhaustive clue harvesting before search
- Added a 14-family visual clue taxonomy, uncertain-transcription protocol, and negative-clue collection
- Added parallel search lanes, multi-candidate scoring, source-lineage controls, exact-object matching, and deliberate falsification
- Added a strict camera/object/road geometry gate for exact street and building answers
- Added visual clue, candidate matrix, and image geolocation report templates
- Added a worked example showing how to avoid a single-clue near-match failure

## 1.0.0

- Initial release
- Structured catalog generated from jivoi/awesome-osint
- Added safety gates, nine investigation workflows, search and selection scripts, evidence ledger, templates, and package verification
