# Deterministic Forensic & Spatial Solvers (v2.1)

Use these local helpers to replace visual guesswork, mental map approximation,
and repetitive shell one-liners with reproducible, SHA-256-tracked evidence.
Every script is read-only toward source artifacts; all derived images carry JSON
provenance sidecars. Never use generative upscaling or AI pixel fill as evidence.

## 0. One-Screen Fast Cheatsheet (Read First — Zero Multi-Turn Overhead)

```bash
# Single-turn media cold start (concurrent forensics + A1..D4 grid + carrier sweep + auto EXIF FOV & solar cross-check)
python scripts/fast_triage.py media photo.jpg --out-dir case/triage

# Single-turn domain cold start (concurrent RDAP + 8-way DoH + crt.sh + TLS + optional Wayback CDX + TTL cache)
python scripts/fast_triage.py domain example.org --wayback --cache-dir case/.cache

# Active microscope: 1:1 crop / 4-point perspective rectify / 10-view contact sheet / carrier sweep
python scripts/visual_ops.py crop photo.jpg --out case/sign.png --cell B2 --upscale 3 --enhance clahe
python scripts/visual_ops.py rectify photo.jpg --out case/flat.png --quad X1,Y1,X2,Y2,X3,Y3,X4,Y4 --enhance sharpen

# Spatial & chrono math: Overpass topology (hedged racing) + solar/camera geometry + hard-veto adjudication
python scripts/overpass_compiler.py query --anchor statue --near canal:60 --near tram:120 --area-iso PL --execute --cache-dir case/.cache
python scripts/geo_solver.py shadow-locate --utc 2024-07-10T09:15:00Z --shadow-az 331.49 --height-to-shadow 1.547
python scripts/visual_case.py adjudicate case/location-candidates.csv --json
```

## 1. Offline Media & Document Forensics (`scripts/media_forensics.py`)

Run first on any supplied local image, animation, or PDF before broad search:

```bash
# Full binary triage: hashes, magic-vs-ext, EXIF/GPS/XMP/C2PA, PNG chunks, trailing polyglots, multi-frame extraction
python scripts/media_forensics.py inspect photo.png --extract-dir case/extracted --strings --json

# Perceptual duplicate / avatar / repost comparison (SHA-256 + dHash + aHash Hamming distance)
python scripts/media_forensics.py compare avatar_a.jpg avatar_b.png --json

# Deterministic Error Level Analysis triage heatmap (lead only, never standalone proof)
python scripts/media_forensics.py ela photo.jpg --out case/ela.png --quality 90 --scale 15 --json
```

## 2. Active Visual Microscope & Carrier Sweeper (`scripts/visual_ops.py`)

Stop guessing blurred 30-pixel plaques from downsampled whole frames. Overlay a
grid, crop at native 1:1 resolution, rectify angled signs, and sweep carriers:

```bash
# 1. Generate annotated A1..D4 coordinate grid so you can target exact regions
python scripts/visual_ops.py grid photo.jpg --out case/grid.png --cols 4 --rows 4

# 2. Extract native 1:1 crop by cell, pixel box, or normalized box with deterministic enhancement
python scripts/visual_ops.py crop photo.jpg --out case/sign.png --cell B2 --pad 0.15 --upscale 3 --enhance clahe

# 3. 4-point perspective homography rectification (TL,TR,BR,BL) for angled street signs or plaques (pure Pillow, no OpenCV needed)
python scripts/visual_ops.py rectify photo.jpg --out case/sign_flat.png --quad 410,220,540,245,535,310,405,290 --enhance sharpen

# 4. Generate all deterministic channel/contrast/Otsu/edge views + single contact sheet
python scripts/visual_ops.py variants photo.jpg --out-dir case/sign_variants --cell B2 --upscale 2

# 5. Multi-transform & multi-frame QR/barcode sweep (two-stage exact lossless dedup + subtle-diff ROI; pass --no-dedup for raw every-frame audit)
python scripts/visual_ops.py decode-carriers mystery.gif --out-dir case/carrier_views
```

## 3. Astronomical Chrono-Geo & Camera Geometry Solver (`scripts/geo_solver.py`)

Pure-Python NOAA solar astronomy + spherical geodesy (zero dependencies):

```bash
# Forward solar azimuth, elevation, and shadow direction/ratio at a candidate location & UTC time
python scripts/geo_solver.py sun-pos --coords 51.5074,-0.1278 --utc 2024-06-21T12:00:00Z

# Inverse: shadow direction and/or height-to-shadow ratio -> matching UTC capture time windows
python scripts/geo_solver.py shadow-time --coords 51.5074,-0.1278 --date 2024-06-21 --shadow-az 348 --height-to-shadow 1.85

# Inverse: exact UTC + shadow direction + ratio/elevation -> Earth candidate coordinate(s) + uncertainty bbox
python scripts/geo_solver.py shadow-locate --utc 2024-06-21T10:30:00Z --shadow-az 318 --height-to-shadow 1.42

# Geodesic distance, forward bearing, and exact "behind photographer" opposite bearing
python scripts/geo_solver.py bearing --from 52.2297,21.0122 --to 52.2310,21.0150

# Triangulate camera position from observed compass bearings to two known landmarks
python scripts/geo_solver.py triangulate --p1 52.231,21.015 --az1 45 --p2 52.230,21.019 --az2 110

# Verify camera viewpoint geometry and left-to-right landmark visual order (falsifies impossible viewpoints)
python scripts/geo_solver.py camera-check --camera 52.2297,21.0122 --target 52.2310,21.0150 \
  --landmarks-json '[{"name":"Tower","lat":52.232,"lon":21.013,"expected_side":"left"}]'

# Estimate horizontal/vertical FOV and subject distance from EXIF 35mm-equiv focal length
python scripts/geo_solver.py fov --focal-35mm 28 --target-width-m 6 --frame-fraction 0.25
```

## 4. OSM Overpass Spatial Topology Compiler (`scripts/overpass_compiler.py`)

Compile multi-clue spatial constraints into bounded Overpass QL (dry-run by
default; pass `--execute` to query public Overpass API):

```bash
# List built-in OSINT feature presets (statue, canal, bridge, tram, fountain, lighthouse, ...)
python scripts/overpass_compiler.py list-presets

# Intersect spatial topology: statue within 60m of a canal AND within 120m of a tram line in Poland
python scripts/overpass_compiler.py query --anchor statue --near canal:60 --near tram:120 --area-iso PL --execute

# Classify nearby roads & POIs into AHEAD / BEHIND / LEFT / RIGHT relative to camera heading
python scripts/overpass_compiler.py reverse-context --coords 52.2297,21.0122 --radius 120 --camera-heading 45 --execute
```

## 5. Zero-Key Primary-Source OSINT Probe (`scripts/osint_probe.py`)

Strictly public authoritative endpoints with SSRF private-IP guards and optional
`evidence_ledger.py add-batch` JSONL export:

```bash
# Wayback Machine CDX historical capture lookup (exact, prefix, host, or domain wildcard)
python scripts/osint_probe.py wayback-cdx "museum-old.example" --from 2003 --to 2005 --match domain --ledger-jsonl case/wb.jsonl

# Concurrent authoritative domain dossier: IANA RDAP + DoH DNS + crt.sh CT logs + live TLS leaf cert
python scripts/osint_probe.py domain example.org --ledger-jsonl case/dom.jsonl

# Public IP ASN, prefix, reverse DNS, and IANA RDAP
python scripts/osint_probe.py ip 93.184.216.34

# Global legal entity lookup (GLEIF LEI + Wikidata)
python scripts/osint_probe.py entity "Example Foundation" --source all

# Offline URL canonicalization & source-lineage collapse audit (unwraps Wayback/AMP/mobile/tracking params)
python scripts/osint_probe.py url-lineage "https://web.archive.org/web/20200101/https://example.org/p?utm_source=x" "https://m.example.org/p"
```

## 6. Hard-Veto Candidate Adjudication (`scripts/visual_case.py`)

```bash
# Hard-veto falsification + source-lineage deduplication + relative Bayesian support + top discriminator
python scripts/visual_case.py adjudicate case/location-candidates.csv --json

# Or legacy score table with hard contradiction quarantine
python scripts/visual_case.py score case/location-candidates.csv --veto
```
