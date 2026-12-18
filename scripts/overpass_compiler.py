#!/usr/bin/env python3
"""OpenStreetMap Overpass QL spatial topology compiler and optional executor.

Pure Python standard library — zero external dependencies.
Compiles visual-scene spatial clues ("monument within 50m of a canal bridge
AND within 100m of a tram line") into bounded Overpass QL intersection queries,
and classifies surrounding streets/buildings around a coordinate relative to
camera heading (AHEAD / BEHIND / LEFT / RIGHT).

Defaults to compile-only (--dry-run) unless --execute is explicitly passed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from geo_solver import angular_diff, compass_label, geodesic_bearing_distance, parse_latlon

DEFAULT_ENDPOINT = "https://overpass-api.de/api/interpreter"
FALLBACK_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

# High-signal OSINT feature presets mapped to Overpass tag filter expressions.
FEATURE_PRESETS: dict[str, list[str]] = {
    "statue": ['"artwork_type"="statue"', '"historic"="memorial"', '"tourism"="artwork"'],
    "monument": ['"historic"~"^(monument|memorial)$"'],
    "artwork": ['"tourism"="artwork"'],
    "fountain": ['"amenity"="fountain"'],
    "bridge": ['"bridge"="yes"', '"man_made"="bridge"'],
    "canal": ['"waterway"="canal"'],
    "river": ['"waterway"~"^(river|stream)$"'],
    "water": ['"natural"="water"', '"waterway"~"^(river|canal)$"'],
    "lake": ['"natural"="water"'],
    "coast": ['"natural"="coastline"'],
    "tram": ['"railway"="tram"'],
    "railway": ['"railway"~"^(rail|light_rail|tram|subway)$"'],
    "station": ['"railway"~"^(station|halt|tram_stop)$"'],
    "bus_stop": ['"highway"="bus_stop"', '"public_transport"="platform"'],
    "roundabout": ['"junction"="roundabout"'],
    "crossing": ['"highway"="crossing"'],
    "traffic_signals": ['"highway"="traffic_signals"'],
    "church": ['"amenity"="place_of_worship"', '"building"="church"'],
    "tower": ['"man_made"~"^(tower|water_tower|communications_tower)$"'],
    "lighthouse": ['"man_made"="lighthouse"'],
    "wind_turbine": ['"generator:source"="wind"'],
    "power_tower": ['"power"="tower"'],
    "castle": ['"historic"="castle"'],
    "museum": ['"tourism"="museum"'],
    "library": ['"amenity"="library"'],
    "school": ['"amenity"~"^(school|university|college)$"'],
    "hospital": ['"amenity"~"^(hospital|clinic)$"'],
    "pharmacy": ['"amenity"="pharmacy"'],
    "hotel": ['"tourism"~"^(hotel|hostel|motel)$"'],
    "cafe": ['"amenity"="cafe"'],
    "restaurant": ['"amenity"~"^(restaurant|fast_food|pub|bar)$"'],
    "bank": ['"amenity"="bank"'],
    "fuel": ['"amenity"="fuel"'],
    "parking": ['"amenity"="parking"'],
    "park": ['"leisure"~"^(park|garden)$"'],
    "playground": ['"leisure"="playground"'],
    "stadium": ['"leisure"~"^(stadium|pitch)$"'],
    "marina": ['"leisure"="marina"'],
    "cemetery": ['"landuse"="cemetery"', '"amenity"="grave_yard"'],
    "clock": ['"amenity"="clock"'],
    "cinema": ['"amenity"="cinema"'],
    "building": ['"building"'],
}

TAG_KEY_RE = re.compile(r"^[A-Za-z0-9:_-]{1,64}$")


def _escape_ql(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def parse_feature_spec(spec: str) -> list[str]:
    """Turn a preset name or raw OSM tag ('key=value', 'key~regex', 'key') into Overpass selectors."""
    raw = spec.strip()
    if not raw:
        raise ValueError("Empty feature specification")
    lower = raw.lower()
    if lower in FEATURE_PRESETS:
        return FEATURE_PRESETS[lower]
    for op in ("!=", "!~", "=", "~"):
        if op in raw:
            key, val = raw.split(op, 1)
            key = key.strip()
            val = val.strip()
            if not TAG_KEY_RE.fullmatch(key) or not val:
                raise ValueError(f"Invalid OSM tag selector: {spec!r}")
            return [f'"{key}"{op}"{_escape_ql(val)}"']
    if TAG_KEY_RE.fullmatch(raw):
        return [f'"{raw}"']
    raise ValueError(f"Unknown preset or invalid OSM tag selector: {spec!r}")


def parse_near_clause(clause: str) -> tuple[str, list[str], int]:
    """Parse 'FEATURE:RADIUS_M' e.g. 'canal:60' or 'amenity=pharmacy:120'."""
    if ":" not in clause:
        raise ValueError(f"--near must use FEATURE:RADIUS_M format, got {clause!r}")
    feature, radius_str = clause.rsplit(":", 1)
    try:
        radius = int(radius_str.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid radius in --near {clause!r}") from exc
    if not (1 <= radius <= 50_000):
        raise ValueError(f"Radius must be between 1 and 50000 meters, got {radius}")
    return feature.strip(), parse_feature_spec(feature), radius


def _union_nwr(selectors: list[str], filter_suffix: str, out_set: str) -> str:
    if len(selectors) == 1:
        return f"nwr[{selectors[0]}]{filter_suffix}->.{out_set};"
    lines = ["("]
    for sel in selectors:
        lines.append(f"  nwr[{sel}]{filter_suffix};")
    lines.append(f")->.{out_set};")
    return "\n".join(lines)


def compile_spatial_query(
    anchor: str,
    near_clauses: list[str],
    area: str | None = None,
    area_iso: str | None = None,
    bbox: str | None = None,
    around: str | None = None,
    timeout: int = 25,
    limit: int = 100,
) -> dict[str, Any]:
    scopes = sum(x is not None for x in (area, area_iso, bbox, around))
    if scopes != 1:
        raise ValueError("Specify exactly one spatial scope: --area, --area-iso, --bbox, or --around")
    if not (5 <= timeout <= 180):
        raise ValueError("--timeout must be between 5 and 180 seconds")
    if not (1 <= limit <= 500):
        raise ValueError("--limit must be between 1 and 500")

    anchor_sels = parse_feature_spec(anchor)
    parsed_near = [parse_near_clause(c) for c in near_clauses]

    header = f"[out:json][timeout:{timeout}];"
    body = [header]
    scope_desc: dict[str, Any] = {}

    if area is not None:
        clean_area = _escape_ql(area.strip())
        if not clean_area:
            raise ValueError("--area cannot be empty")
        body.append(f'area["name"="{clean_area}"]["boundary"="administrative"]->.searchArea;')
        scope_filter = "(area.searchArea)"
        scope_desc = {"type": "area_name", "value": area.strip()}
    elif area_iso is not None:
        code = area_iso.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}(?:-[A-Z0-9]{1,3})?", code):
            raise ValueError(f"Invalid ISO3166 code: {area_iso!r}")
        tag = "ISO3166-2" if "-" in code else "ISO3166-1"
        body.append(f'area["{tag}"="{code}"]->.searchArea;')
        scope_filter = "(area.searchArea)"
        scope_desc = {"type": tag, "value": code}
    elif bbox is not None:
        vals = [float(x.strip()) for x in bbox.split(",")]
        if len(vals) != 4 or not all(math.isfinite(v) for v in vals):
            raise ValueError("--bbox must be S,W,N,E")
        s, w, n, e = vals
        if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
            raise ValueError(f"Invalid bbox bounds S,W,N,E: {vals}")
        scope_filter = f"({s},{w},{n},{e})"
        scope_desc = {"type": "bbox_swne", "value": vals}
    else:
        assert around is not None
        parts = [p.strip() for p in around.split(",")]
        if len(parts) != 3:
            raise ValueError("--around must be LAT,LON,RADIUS_M")
        lat, lon = parse_latlon(f"{parts[0]},{parts[1]}")
        rad = int(parts[2])
        if not (10 <= rad <= 100_000):
            raise ValueError("Around radius must be between 10 and 100000 meters")
        scope_filter = f"(around:{rad},{lat},{lon})"
        scope_desc = {"type": "around", "lat": lat, "lon": lon, "radius_m": rad}

    body.append(_union_nwr(anchor_sels, scope_filter, "cand"))

    for idx, (_fname, sels, radius) in enumerate(parsed_near, start=1):
        near_set = f"near{idx}"
        body.append(_union_nwr(sels, f"(around.cand:{radius})", near_set))
        body.append(f"nwr.cand(around.{near_set}:{radius})->.cand;")

    body.append(f".cand out center tags {limit};")
    ql = "\n".join(body) + "\n"
    return {
        "schema_version": 1,
        "operation": "overpass_compile",
        "anchor": anchor,
        "scope": scope_desc,
        "near_constraints": [{"feature": f, "radius_m": r} for f, _, r in parsed_near],
        "overpass_ql": ql,
        "query_sha256": hashlib.sha256(ql.encode("utf-8")).hexdigest(),
    }


def compile_reverse_context(lat: float, lon: float, radius: int = 120, timeout: int = 20) -> str:
    if not (10 <= radius <= 2000):
        raise ValueError("--radius must be between 10 and 2000 meters")
    return (
        f"[out:json][timeout:{timeout}];\n"
        "(\n"
        f'  way["highway"]["name"](around:{radius},{lat},{lon});\n'
        f'  nwr["name"]["building"](around:{radius},{lat},{lon});\n'
        f'  nwr["name"]["shop"](around:{radius},{lat},{lon});\n'
        f'  nwr["name"]["amenity"](around:{radius},{lat},{lon});\n'
        f'  nwr["name"]["tourism"](around:{radius},{lat},{lon});\n'
        f'  nwr["name"]["historic"](around:{radius},{lat},{lon});\n'
        ");\n"
        "out center tags 150;\n"
    )


def _post_overpass(url: str, payload: bytes, timeout: int) -> tuple[dict[str, Any], str, str]:
    req = Request(
        url,
        data=payload,
        headers={
            "User-Agent": "RZK-The-Hunter/2.1 (OSINT research; public Overpass client)",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        },
    )
    with urlopen(req, timeout=timeout + 5) as resp:
        raw = resp.read(10 * 1024 * 1024)
    return json.loads(raw.decode("utf-8")), url, hashlib.sha256(raw).hexdigest()


def execute_overpass(
    ql: str,
    endpoint: str | None = None,
    timeout: int = 30,
    hedge_delay: float = 2.5,
    cache_dir: Path | None = None,
    cache_ttl: int = 3600,
) -> tuple[dict[str, Any], str, str]:
    """Execute Overpass QL with optional TTL disk cache and hedged mirror racing."""
    q_key = hashlib.sha256(ql.encode("utf-8")).hexdigest()[:24]
    if cache_dir is not None and cache_ttl > 0:
        cfile = cache_dir / f"overpass_{q_key}.json"
        try:
            if time.time() - cfile.stat().st_mtime <= cache_ttl:
                cached = json.loads(cfile.read_text(encoding="utf-8"))
                return cached["data"], f"{cached['endpoint']} (cached)", cached["sha256"]
        except (OSError, KeyError, ValueError):
            pass

    urls = [endpoint] if endpoint else list(FALLBACK_ENDPOINTS)
    payload = urlencode({"data": ql}).encode("utf-8")

    def _save_cache(data: dict[str, Any], used_url: str, sha: str) -> None:
        if cache_dir is None:
            return
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cfile = cache_dir / f"overpass_{q_key}.json"
            fd, tmp_name = tempfile.mkstemp(prefix=".overpass-cache-", dir=cache_dir)
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                tmp_path.write_text(
                    json.dumps({"endpoint": used_url, "sha256": sha, "data": data}, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(tmp_path, cfile)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    if len(urls) == 1:
        try:
            data, used_url, sha = _post_overpass(urls[0], payload, timeout)
            _save_cache(data, used_url, sha)
            return data, used_url, sha
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            raise RuntimeError(f"Overpass query failed on {urls[0]}: {exc}") from exc

    # Hedged racing: launch primary immediately; if still pending after hedge_delay, race mirror concurrently.
    errors: list[str] = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(urls))
    try:
        active: dict[concurrent.futures.Future, str] = {
            pool.submit(_post_overpass, urls[0], payload, timeout): urls[0]
        }
        next_idx = 1
        while active:
            wait_sec = hedge_delay if next_idx < len(urls) else None
            done, _ = concurrent.futures.wait(
                list(active.keys()), timeout=wait_sec, return_when=concurrent.futures.FIRST_COMPLETED
            )
            for fut in done:
                used = active.pop(fut)
                try:
                    data, used_url, sha = fut.result()
                    _save_cache(data, used_url, sha)
                    return data, used_url, sha
                except Exception as exc:
                    errors.append(f"{used}: {exc}")
            if next_idx < len(urls):
                mirror = urls[next_idx]
                next_idx += 1
                active[pool.submit(_post_overpass, mirror, payload, timeout)] = mirror
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    raise RuntimeError(f"Overpass query failed across endpoints: {'; '.join(errors)}")


def summarize_elements(data: dict[str, Any], ref_point: tuple[float, float] | None = None) -> list[dict[str, Any]]:
    rows = []
    seen = set()
    for el in data.get("elements", []):
        lat = el.get("lat") if "lat" in el else (el.get("center") or {}).get("lat")
        lon = el.get("lon") if "lon" in el else (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue
        key = (el.get("type"), el.get("id"))
        if key in seen:
            continue
        seen.add(key)
        tags = el.get("tags") or {}
        row: dict[str, Any] = {
            "osm_id": f"{el.get('type')}/{el.get('id')}",
            "name": tags.get("name") or tags.get("int_name") or tags.get("alt_name") or "",
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "osm_url": f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}",
            "map_url": f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=18/{lat:.6f}/{lon:.6f}",
            "key_tags": {
                k: v for k, v in tags.items()
                if k in {
                    "highway", "building", "historic", "tourism", "artwork_type",
                    "amenity", "shop", "waterway", "railway", "man_made", "addr:street", "addr:housenumber", "addr:city",
                }
            },
        }
        if ref_point is not None:
            geo = geodesic_bearing_distance(ref_point[0], ref_point[1], float(lat), float(lon))
            row["distance_m"] = geo["distance_m"]
            row["bearing_deg"] = geo["forward_bearing_deg"]
            row["compass"] = geo["forward_compass"]
        rows.append(row)
    if ref_point is not None:
        rows.sort(key=lambda r: r.get("distance_m", 1e9))
    return rows


def classify_camera_sectors(
    elements: list[dict[str, Any]],
    camera_heading_deg: float | None = None,
) -> dict[str, Any]:
    """Group nearby roads and POIs by compass direction and camera-relative sector."""
    roads = []
    pois = []
    seen_roads: set[str] = set()
    for item in elements:
        tags = item.get("key_tags", {})
        if camera_heading_deg is not None and "bearing_deg" in item:
            rel = angular_diff(item["bearing_deg"], camera_heading_deg)
            if abs(rel) <= 45.0:
                sector = "AHEAD"
            elif abs(rel) >= 135.0:
                sector = "BEHIND"
            elif rel < 0:
                sector = "LEFT"
            else:
                sector = "RIGHT"
            item["relative_angle_deg"] = round(rel, 1)
            item["camera_sector"] = sector
        if "highway" in tags and item.get("name"):
            if item["name"] not in seen_roads:
                seen_roads.add(item["name"])
                roads.append(item)
        else:
            pois.append(item)

    sectors: dict[str, list[dict[str, Any]]] = {"AHEAD": [], "BEHIND": [], "LEFT": [], "RIGHT": []}
    if camera_heading_deg is not None:
        for road in roads:
            sec = road.get("camera_sector")
            if sec in sectors:
                sectors[sec].append({
                    "name": road["name"],
                    "distance_m": road.get("distance_m"),
                    "bearing_deg": road.get("bearing_deg"),
                    "compass": road.get("compass"),
                })
    return {
        "camera_heading_deg": camera_heading_deg,
        "behind_heading_deg": round((camera_heading_deg + 180.0) % 360.0, 1) if camera_heading_deg is not None else None,
        "roads_by_camera_sector": sectors if camera_heading_deg is not None else None,
        "named_roads": roads[:30],
        "named_pois": pois[:40],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-presets", help="list built-in OSINT spatial feature presets")

    p_q = sub.add_parser("query", help="compile (and optionally execute) a multi-constraint Overpass spatial intersection")
    p_q.add_argument("--anchor", required=True, help="anchor preset (e.g. statue) or OSM tag (e.g. historic=memorial)")
    p_q.add_argument("--near", action="append", default=[], help="repeatable FEATURE:RADIUS_M constraint (e.g. canal:60)")
    p_q.add_argument("--area", help="administrative area name e.g. Poland or Krakow")
    p_q.add_argument("--area-iso", help="ISO3166-1/2 code e.g. PL, GB, JP-13")
    p_q.add_argument("--bbox", help="bounding box S,W,N,E")
    p_q.add_argument("--around", help="LAT,LON,RADIUS_M")
    p_q.add_argument("--timeout", type=int, default=25)
    p_q.add_argument("--limit", type=int, default=100)
    p_q.add_argument("--execute", action="store_true", help="send compiled query to public Overpass API")
    p_q.add_argument("--endpoint", help="custom Overpass interpreter URL")
    p_q.add_argument("--hedge-delay", type=float, default=2.5, help="seconds before racing fallback Overpass mirror")
    p_q.add_argument("--cache-dir", type=Path, help="optional disk TTL cache directory")
    p_q.add_argument("--cache-ttl", type=int, default=3600)
    p_q.add_argument("--save-raw", type=Path, help="save raw Overpass JSON response for provenance")

    p_ctx = sub.add_parser("reverse-context", help="query roads/POIs around a point and classify relative to camera heading")
    p_ctx.add_argument("--coords", required=True, help="LAT,LON")
    p_ctx.add_argument("--radius", type=int, default=120)
    p_ctx.add_argument("--camera-heading", type=float, help="camera look azimuth in degrees clockwise from N")
    p_ctx.add_argument("--execute", action="store_true")
    p_ctx.add_argument("--endpoint")
    p_ctx.add_argument("--hedge-delay", type=float, default=2.5)
    p_ctx.add_argument("--cache-dir", type=Path)
    p_ctx.add_argument("--cache-ttl", type=int, default=3600)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "list-presets":
            print(json.dumps(FEATURE_PRESETS, ensure_ascii=False, indent=2))
            return 0
        if args.command == "query":
            compiled = compile_spatial_query(
                args.anchor, args.near, args.area, args.area_iso, args.bbox,
                args.around, args.timeout, args.limit,
            )
            if args.execute:
                raw_data, used_url, resp_sha = execute_overpass(
                    compiled["overpass_ql"], args.endpoint, args.timeout,
                    args.hedge_delay, args.cache_dir, args.cache_ttl,
                )
                ref_pt = None
                if compiled["scope"]["type"] == "around":
                    ref_pt = (compiled["scope"]["lat"], compiled["scope"]["lon"])
                results = summarize_elements(raw_data, ref_pt)
                if args.save_raw:
                    args.save_raw.parent.mkdir(parents=True, exist_ok=True)
                    args.save_raw.write_text(json.dumps(raw_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                compiled.update({
                    "executed": True,
                    "executed_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                    "endpoint": used_url,
                    "response_sha256": resp_sha,
                    "candidate_count": len(results),
                    "candidates": results,
                })
            else:
                compiled["executed"] = False
            print(json.dumps(compiled, ensure_ascii=False, indent=2))
            return 0
        if args.command == "reverse-context":
            lat, lon = parse_latlon(args.coords)
            ql = compile_reverse_context(lat, lon, args.radius)
            out: dict[str, Any] = {
                "schema_version": 1,
                "operation": "reverse_context",
                "coords": {"lat": lat, "lon": lon},
                "radius_m": args.radius,
                "overpass_ql": ql,
                "executed": False,
            }
            if args.execute:
                raw_data, used_url, resp_sha = execute_overpass(
                    ql, args.endpoint, hedge_delay=args.hedge_delay,
                    cache_dir=args.cache_dir, cache_ttl=args.cache_ttl,
                )
                items = summarize_elements(raw_data, (lat, lon))
                sectors = classify_camera_sectors(items, args.camera_heading)
                out.update({
                    "executed": True,
                    "executed_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                    "endpoint": used_url,
                    "response_sha256": resp_sha,
                    **sectors,
                })
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
