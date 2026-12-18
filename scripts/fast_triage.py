#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=10.4"]
# ///
"""Single-turn concurrent OSINT triage engine.

Compresses 3-4 sequential agent tool turns into ONE parallel local/network call:
- `media`: concurrently runs binary/EXIF/XMP/PNG/polyglot/multi-frame forensics,
  annotated coordinate grid rendering, and deduplicated carrier decoding, plus
  auto-derives EXIF FOV and expected solar shadow angles when GPS+UTC exist.
- `domain`: concurrently runs RDAP + 8-way parallel DoH + crt.sh + TLS + optional
  Wayback CDX in one shot with optional disk TTL caching.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import geo_solver
import media_forensics
import osint_probe
import visual_ops

IMAGE_TYPES = {"png", "jpeg", "gif", "webp", "tiff", "bmp"}


def _parse_exif_utc(img_info: dict[str, Any]) -> datetime | None:
    gps = img_info.get("gps") or {}
    if gps.get("gps_date") and gps.get("gps_time_utc"):
        d = str(gps["gps_date"]).replace(":", "-")
        t = str(gps["gps_time_utc"]).rstrip("Z")
        try:
            # Handle fractional seconds safely
            parts = t.split(":")
            if len(parts) == 3:
                sec = int(float(parts[2]))
                return datetime.fromisoformat(f"{d}T{int(parts[0]):02d}:{int(parts[1]):02d}:{sec:02d}+00:00")
        except ValueError:
            pass
    exif = img_info.get("exif") or {}
    dto = exif.get("DateTimeOriginal")
    offset = exif.get("OffsetTimeOriginal") or exif.get("OffsetTime")
    if dto and offset:
        m = re.match(r"^(\d{4}):(\d{2}):(\d{2})\s+(\d{2}:\d{2}:\d{2})$", str(dto).strip())
        if m:
            iso = f"{m.group(1)}-{m.group(2)}-{m.group(3)}T{m.group(4)}{str(offset).strip()}"
            try:
                return geo_solver.parse_utc(iso)
            except ValueError:
                pass
    return None


def triage_media(
    file_path: Path,
    out_dir: Path,
    cols: int = 4,
    rows: int = 4,
    include_grid: bool = True,
    include_carriers: bool = True,
    exhaustive_carriers: bool = False,
    no_dedup: bool = False,
    include_strings: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    src = file_path.resolve(strict=True)
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Peek magic header (<64 bytes) so we know immediately whether image tasks apply
    with src.open("rb") as fh:
        head = fh.read(64)
    magic_type, _ = media_forensics.detect_magic(head)
    is_image = magic_type in IMAGE_TYPES

    tasks: dict[str, Any] = {
        "forensics": lambda: media_forensics.inspect_file(
            src, extract_dir=out_dir / "extracted", include_strings=include_strings
        ),
    }
    if is_image and include_grid:
        tasks["grid"] = lambda: visual_ops.render_grid(
            src, out_dir / "grid.png", cols=cols, rows=rows, force=force
        )
    if is_image and include_carriers:
        tasks["carriers"] = lambda: visual_ops.decode_carriers(
            src, all_frames=True, fast=not exhaustive_carriers, dedup=not no_dedup
        )

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:
                errors[name] = str(exc)

    forensics = results.get("forensics", {})
    derived: dict[str, Any] = {}
    next_actions: list[str] = []

    img_info = forensics.get("image") or {}
    exif = img_info.get("exif") or {}
    gps = img_info.get("gps") or {}

    if "FocalLengthIn35mmFilm" in exif:
        try:
            f35 = float(exif["FocalLengthIn35mmFilm"])
            if f35 > 0:
                derived["camera_fov"] = geo_solver.compute_fov(f35)
        except (ValueError, TypeError):
            pass

    if "latitude" in gps and "longitude" in gps:
        utc_dt = _parse_exif_utc(img_info)
        if utc_dt is not None:
            derived["expected_solar_at_exif_gps_utc"] = geo_solver.solar_position(
                gps["latitude"], gps["longitude"], utc_dt
            )
            next_actions.append(
                "Cross-check visible shadows in photo against derived expected_solar_at_exif_gps_utc to detect spoofed/stale EXIF."
            )
        else:
            next_actions.append("Verify EXIF GPS coordinates against visible scene/map geometry before trusting metadata.")

    if forensics.get("alerts"):
        next_actions.append("Inspect forensic alerts first (hidden chunks, trailing payloads, extension mismatch, or extra frames).")
    if results.get("grid"):
        next_actions.append(
            f"Inspect {results['grid']['output_file']} and crop high-signal text/plaques at 1:1 with visual_ops.py crop/rectify."
        )
    carriers = results.get("carriers") or {}
    if carriers.get("subtle_frame_diffs"):
        next_actions.append(
            f"Subtle localized pixel change(s) detected across frames ({carriers['subtle_frame_diffs']}); inspect changed_bbox_px at native resolution."
        )
    if carriers.get("distinct_payloads"):
        next_actions.append(
            f"Verify all {len(carriers['distinct_payloads'])} distinct decoded carrier payload(s) before finalizing."
        )

    summary = {
        "schema_version": 1,
        "operation": "fast_triage_media",
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "file": str(src),
        "detected_type": forensics.get("detected_type", magic_type),
        "sha256": (forensics.get("hashes") or {}).get("sha256"),
        "alerts": forensics.get("alerts", []),
        "forensics": forensics,
        "grid": results.get("grid"),
        "carriers": carriers or None,
        "derived_intelligence": derived or None,
        "recommended_next_actions": next_actions,
        "errors": errors or None,
    }
    summary_path = out_dir / "triage_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary["summary_file"] = str(summary_path)
    return summary


def triage_domain(
    domain: str,
    include_wayback: bool = False,
    wayback_from: str | None = None,
    wayback_to: str | None = None,
    include_crt: bool = True,
    include_tls: bool = True,
    timeout: int = 12,
    crt_timeout: int = 10,
    cache_dir: Path | None = None,
    cache_ttl: int = 3600,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    clean = osint_probe.validate_public_domain(domain)

    tasks: dict[str, Any] = {
        "domain_probe": lambda: osint_probe.probe_domain(
            clean, include_crt=include_crt, include_tls=include_tls,
            timeout=timeout, crt_timeout=crt_timeout,
            cache_dir=cache_dir, cache_ttl=cache_ttl,
        ),
    }
    if include_wayback:
        tasks["wayback_cdx"] = lambda: osint_probe.query_wayback_cdx(
            clean, from_date=wayback_from, to_date=wayback_to,
            match_type="domain", limit=25, timeout=timeout,
            cache_dir=cache_dir, cache_ttl=cache_ttl,
        )

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:
                errors[name] = str(exc)

    return {
        "schema_version": 1,
        "operation": "fast_triage_domain",
        "domain": clean,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        **results,
        "errors": errors or None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_m = sub.add_parser("media", help="single-turn concurrent forensics + grid + carrier sweep + auto FOV/solar check")
    p_m.add_argument("file", type=Path)
    p_m.add_argument("--out-dir", type=Path, required=True)
    p_m.add_argument("--cols", type=int, default=4)
    p_m.add_argument("--rows", type=int, default=4)
    p_m.add_argument("--no-grid", action="store_true")
    p_m.add_argument("--no-carriers", action="store_true")
    p_m.add_argument("--exhaustive-carriers", action="store_true", help="sweep all 13 transforms per unique frame")
    p_m.add_argument("--no-dedup", action="store_true", help="disable exact-pixel frame deduplication for deep frame-by-frame forensics")
    p_m.add_argument("--strings", action="store_true")
    p_m.add_argument("--force", action="store_true")

    p_d = sub.add_parser("domain", help="single-turn concurrent RDAP + parallel DoH + crt.sh + TLS + optional Wayback CDX")
    p_d.add_argument("domain")
    p_d.add_argument("--wayback", action="store_true", help="also fetch Wayback CDX captures concurrently")
    p_d.add_argument("--wayback-from", help="Wayback start YYYY[MM[DD]]")
    p_d.add_argument("--wayback-to", help="Wayback end YYYY[MM[DD]]")
    p_d.add_argument("--no-crt", action="store_true")
    p_d.add_argument("--no-tls", action="store_true")
    p_d.add_argument("--timeout", type=int, default=12)
    p_d.add_argument("--crt-timeout", type=int, default=10)
    p_d.add_argument("--cache-dir", type=Path)
    p_d.add_argument("--cache-ttl", type=int, default=3600)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "media":
            res = triage_media(
                args.file, args.out_dir, args.cols, args.rows,
                not args.no_grid, not args.no_carriers,
                args.exhaustive_carriers, args.no_dedup, args.strings, args.force,
            )
        elif args.command == "domain":
            res = triage_domain(
                args.domain, args.wayback, args.wayback_from, args.wayback_to,
                not args.no_crt, not args.no_tls, args.timeout, args.crt_timeout,
                args.cache_dir, args.cache_ttl,
            )
        else:
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
