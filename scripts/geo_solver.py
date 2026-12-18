#!/usr/bin/env python3
"""Deterministic astronomical, chrono-geolocation, and camera-geometry solver.

Pure Python standard library — zero external dependencies.
Provides:
- NOAA/Meeus solar azimuth, elevation, shadow azimuth, and shadow-length ratio
- Inverse shadow-to-time solver (candidate date or date range -> UTC time windows)
- Inverse shadow-to-location solver (UTC + shadow azimuth + elevation/ratio -> Earth coordinates)
- Geodesic distance, forward/reverse bearing, and 16-point compass rose
- Two-landmark spherical ray triangulation for camera position
- Camera viewpoint & left/right landmark order geometric verification
- Optical FOV & subject distance estimation from EXIF 35mm-equivalent focal length
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

EARTH_RADIUS_M = 6_371_008.8
COMPASS_16 = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)


def parse_latlon(text: str) -> tuple[float, float]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 2:
        raise ValueError(f"Expected LAT,LON pair, got {text!r}")
    lat, lon = float(parts[0]), float(parts[1])
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ValueError("Coordinates must be finite numbers")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError(f"Coordinates out of range: ({lat}, {lon})")
    return lat, lon


def parse_utc(text: str) -> datetime:
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def angular_diff(a: float, b: float) -> float:
    """Signed shortest angle (a - b) in [-180, 180)."""
    return (a - b + 180.0) % 360.0 - 180.0


def compass_label(deg: float) -> str:
    return COMPASS_16[int(((deg % 360.0) + 11.25) // 22.5) % 16]


def atmospheric_refraction_deg(true_elev_deg: float) -> float:
    """NOAA approximate atmospheric refraction correction in degrees."""
    e = true_elev_deg
    if e > 85.0:
        return 0.0
    if e > 5.0:
        t = math.tan(math.radians(e))
        return (58.1 / t - 0.07 / (t ** 3) + 0.000086 / (t ** 5)) / 3600.0
    if e > -0.575:
        return (1735.0 + e * (-518.2 + e * (103.4 + e * (-12.79 + e * 0.711)))) / 3600.0
    return (-20.772 / math.tan(math.radians(e))) / 3600.0 if abs(e) > 1e-6 else 0.0


def solar_ephemeris(dt_utc: datetime) -> dict[str, float]:
    """Compute Sun declination, equation of time, and subsolar point (NOAA/Meeus)."""
    jd = dt_utc.timestamp() / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0

    l0 = (280.46646 + t * (36000.76983 + 0.0003032 * t)) % 360.0
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    m_rad = math.radians(m)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)

    c = (
        math.sin(m_rad) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2.0 * m_rad) * (0.019993 - 0.000101 * t)
        + math.sin(3.0 * m_rad) * 0.000289
    )
    true_long = l0 + c
    omega = 125.04 - 1934.136 * t
    app_long = true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))

    eps0 = 23.0 + (26.0 + ((21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0)) / 60.0
    eps = eps0 + 0.00256 * math.cos(math.radians(omega))
    eps_rad = math.radians(eps)
    app_long_rad = math.radians(app_long)

    decl_rad = math.asin(max(-1.0, min(1.0, math.sin(eps_rad) * math.sin(app_long_rad))))
    decl_deg = math.degrees(decl_rad)

    y = math.tan(eps_rad / 2.0) ** 2
    l0_rad = math.radians(l0)
    eq_time = 4.0 * math.degrees(
        y * math.sin(2.0 * l0_rad)
        - 2.0 * e * math.sin(m_rad)
        + 4.0 * e * y * math.sin(m_rad) * math.cos(2.0 * l0_rad)
        - 0.5 * y * y * math.sin(4.0 * l0_rad)
        - 1.25 * e * e * math.sin(2.0 * m_rad)
    )

    utc_minutes = dt_utc.hour * 60.0 + dt_utc.minute + (dt_utc.second + dt_utc.microsecond / 1e6) / 60.0
    subsolar_lon = ((720.0 - (utc_minutes + eq_time)) / 4.0 + 180.0) % 360.0 - 180.0
    return {
        "julian_day": jd,
        "declination_deg": decl_deg,
        "equation_of_time_min": eq_time,
        "subsolar_lat": decl_deg,
        "subsolar_lon": subsolar_lon,
        "utc_minutes": utc_minutes,
    }


def _solar_angles_fast(
    sin_lat: float,
    cos_lat: float,
    lon: float,
    sin_decl: float,
    cos_decl: float,
    eq_time: float,
    utc_minutes: float,
) -> tuple[float, float, float, float]:
    """Return (sun_az_deg, true_elev_deg, app_elev_deg, shadow_az_deg) from precomputed trig."""
    tst = (utc_minutes + eq_time + 4.0 * lon) % 1440.0
    h_r = math.radians(tst / 4.0 - 180.0)
    cos_h = math.cos(h_r)
    sin_alt = sin_lat * sin_decl + cos_lat * cos_decl * cos_h
    true_elev = math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))
    app_elev = true_elev + atmospheric_refraction_deg(true_elev)
    east = -cos_decl * math.sin(h_r)
    north = sin_decl * cos_lat - cos_decl * sin_lat * cos_h
    sun_az = math.degrees(math.atan2(east, north)) % 360.0
    return sun_az, true_elev, app_elev, (sun_az + 180.0) % 360.0


def solar_position(lat: float, lon: float, dt_utc: datetime, _eph: dict[str, float] | None = None) -> dict[str, Any]:
    eph = _eph or solar_ephemeris(dt_utc)
    lat_r = math.radians(lat)
    decl_r = math.radians(eph["declination_deg"])
    sun_az, true_elev, app_elev, shadow_az = _solar_angles_fast(
        math.sin(lat_r), math.cos(lat_r), lon,
        math.sin(decl_r), math.cos(decl_r),
        eph["equation_of_time_min"], eph["utc_minutes"],
    )

    shadow_ratio = None
    height_to_shadow = None
    if app_elev > 0.25:
        tan_e = math.tan(math.radians(app_elev))
        height_to_shadow = round(tan_e, 5)
        shadow_ratio = round(1.0 / tan_e, 5)

    solar_noon_min = (720.0 - 4.0 * lon - eph["equation_of_time_min"]) % 1440.0
    noon_h, noon_m = divmod(int(round(solar_noon_min)), 60)

    return {
        "utc": dt_utc.isoformat(),
        "location": {"lat": lat, "lon": lon},
        "sun_azimuth_deg": round(sun_az, 3),
        "sun_compass": compass_label(sun_az),
        "sun_elevation_true_deg": round(true_elev, 3),
        "sun_elevation_apparent_deg": round(app_elev, 3),
        "daylight": app_elev > 0.0,
        "shadow_azimuth_deg": round(shadow_az, 3),
        "shadow_compass": compass_label(shadow_az),
        "shadow_length_per_unit_height": shadow_ratio,
        "object_height_per_unit_shadow": height_to_shadow,
        "solar_noon_utc": f"{noon_h % 24:02d}:{noon_m:02d}Z",
        "subsolar_point": {
            "lat": round(eph["subsolar_lat"], 4),
            "lon": round(eph["subsolar_lon"], 4),
        },
    }


def _daylight_minute_ranges(lat_r: float, lon: float, decl_r: float, eq_time: float) -> list[tuple[int, int]]:
    """Analytically compute UTC minute intervals [start, end) where Sun is above horizon."""
    tan_prod = -math.tan(lat_r) * math.tan(decl_r)
    if tan_prod >= 1.0:
        return []  # Polar night
    if tan_prod <= -1.0:
        return [(0, 1440)]  # Midnight sun
    half_day = math.degrees(math.acos(tan_prod)) * 4.0 + 18.0  # +18 min refraction/twilight margin
    noon = (720.0 - 4.0 * lon - eq_time) % 1440.0
    s = int(math.floor(noon - half_day))
    e = int(math.ceil(noon + half_day))
    if e - s >= 1440:
        return [(0, 1440)]
    if s < 0:
        return [(0, e), (1440 + s, 1440)]
    if e > 1440:
        return [(0, e - 1440), (s, 1440)]
    return [(s, e)]


def solve_shadow_time(
    lat: float,
    lon: float,
    date_start: str,
    date_end: str | None = None,
    shadow_az: float | None = None,
    az_tol: float = 5.0,
    height_to_shadow: float | None = None,
    shadow_to_height: float | None = None,
    sun_elev: float | None = None,
    elev_tol: float = 3.0,
    step_minutes: int = 2,
) -> dict[str, Any]:
    if shadow_az is None and height_to_shadow is None and shadow_to_height is None and sun_elev is None:
        raise ValueError("Provide at least one constraint: --shadow-az, --height-to-shadow, --shadow-to-height, or --sun-elev")
    if step_minutes < 1 or step_minutes > 60:
        raise ValueError("--step-minutes must be between 1 and 60")

    target_elev = sun_elev
    if height_to_shadow is not None:
        if height_to_shadow <= 0:
            raise ValueError("--height-to-shadow must be positive")
        target_elev = math.degrees(math.atan(height_to_shadow))
    elif shadow_to_height is not None:
        if shadow_to_height <= 0:
            raise ValueError("--shadow-to-height must be positive")
        target_elev = math.degrees(math.atan(1.0 / shadow_to_height))

    d0 = date.fromisoformat(date_start)
    d1 = date.fromisoformat(date_end) if date_end else d0
    if d1 < d0:
        raise ValueError("date_end must not precede date_start")
    span_days = (d1 - d0).days + 1
    if span_days > 366:
        raise ValueError("Date range exceeds 366 days; narrow the range or sample representative dates")

    lat_r = math.radians(lat)
    sin_lat, cos_lat = math.sin(lat_r), math.cos(lat_r)
    az_denom = max(az_tol, 0.1)
    el_denom = max(elev_tol, 0.1)

    windows = []
    best_match = None
    best_err = float("inf")

    # Daily-ephemeris + analytic daylight + coarse-to-fine scan covers all 365 days in ~15ms with zero day skipping.
    cur_day = d0
    while cur_day <= d1:
        day_base = datetime(cur_day.year, cur_day.month, cur_day.day, tzinfo=timezone.utc)
        eph_day = solar_ephemeris(day_base + timedelta(hours=12))
        decl_deg = eph_day["declination_deg"]
        decl_r = math.radians(decl_deg)
        sin_decl, cos_decl = math.sin(decl_r), math.cos(decl_r)
        eq_time = eph_day["equation_of_time_min"]

        # Near-zenith solar passes rotate azimuth quickly, so tighten coarse step when |lat - decl| < 12 deg.
        near_zenith = abs(lat - decl_deg) < 12.0
        coarse = max(step_minutes, 4 if near_zenith else 12)
        coarse_az_tol = az_tol + (45.0 if near_zenith else 12.0)
        coarse_el_tol = elev_tol + 6.0

        day_hits: list[tuple[int, dict[str, Any]]] = []
        seen_minutes: set[int] = set()
        for r_start, r_end in _daylight_minute_ranges(lat_r, lon, decl_r, eq_time):
            m = (r_start // coarse) * coarse
            if m < r_start:
                m = r_start
            while m < r_end:
                _, _, app_el, sh_az = _solar_angles_fast(sin_lat, cos_lat, lon, sin_decl, cos_decl, eq_time, float(m))
                if app_el > -1.0:
                    az_ok_c = shadow_az is None or abs(angular_diff(sh_az, shadow_az)) <= coarse_az_tol
                    el_ok_c = target_elev is None or abs(app_el - target_elev) <= coarse_el_tol
                    if az_ok_c and el_ok_c:
                        fine_start = max(r_start, m - coarse)
                        fine_end = min(r_end, m + coarse + 1)
                        fm = (fine_start // step_minutes) * step_minutes
                        if fm < fine_start:
                            fm += step_minutes
                        while fm < fine_end:
                            if fm not in seen_minutes:
                                seen_minutes.add(fm)
                                _, _, f_el, f_sh = _solar_angles_fast(
                                    sin_lat, cos_lat, lon, sin_decl, cos_decl, eq_time, float(fm)
                                )
                                if f_el > 0.0:
                                    az_err = abs(angular_diff(f_sh, shadow_az)) if shadow_az is not None else 0.0
                                    el_err = abs(f_el - target_elev) if target_elev is not None else 0.0
                                    if (shadow_az is None or az_err <= az_tol) and (target_elev is None or el_err <= elev_tol):
                                        combined = math.hypot(az_err / az_denom, el_err / el_denom)
                                        hh, mm = divmod(fm, 60)
                                        hit = {
                                            "utc": f"{cur_day.isoformat()}T{hh:02d}:{mm:02d}:00Z",
                                            "shadow_az_deg": round(f_sh, 3),
                                            "sun_elev_deg": round(f_el, 3),
                                            "az_err_deg": round(az_err, 2),
                                            "elev_err_deg": round(el_err, 2),
                                            "norm_error": round(combined, 4),
                                        }
                                        day_hits.append((fm, hit))
                                        if combined < best_err:
                                            best_err = combined
                                            best_match = hit
                            fm += step_minutes
                m += coarse

        if day_hits:
            day_hits.sort(key=lambda pair: pair[0])
            start_m, start_hit = day_hits[0]
            prev_m, prev_hit = start_m, start_hit
            best_in_win = start_hit
            for cur_m, h in day_hits[1:]:
                if cur_m - prev_m <= step_minutes:
                    prev_m, prev_hit = cur_m, h
                    if h["norm_error"] < best_in_win["norm_error"]:
                        best_in_win = h
                else:
                    windows.append({
                        "date": cur_day.isoformat(),
                        "start_utc": start_hit["utc"],
                        "end_utc": prev_hit["utc"],
                        "best_utc": best_in_win["utc"],
                        "az_err_deg": best_in_win["az_err_deg"],
                        "elev_err_deg": best_in_win["elev_err_deg"],
                    })
                    start_m = prev_m = cur_m
                    start_hit = prev_hit = best_in_win = h
            windows.append({
                "date": cur_day.isoformat(),
                "start_utc": start_hit["utc"],
                "end_utc": prev_hit["utc"],
                "best_utc": best_in_win["utc"],
                "az_err_deg": best_in_win["az_err_deg"],
                "elev_err_deg": best_in_win["elev_err_deg"],
            })
        cur_day += timedelta(days=1)

    return {
        "schema_version": 1,
        "operation": "shadow_to_time",
        "location": {"lat": lat, "lon": lon},
        "constraints": {
            "date_start": date_start,
            "date_end": d1.isoformat(),
            "shadow_azimuth_deg": shadow_az,
            "az_tol_deg": az_tol,
            "target_sun_elevation_deg": round(target_elev, 3) if target_elev is not None else None,
            "elev_tol_deg": elev_tol,
        },
        "window_count": len(windows),
        "best_fit": best_match,
        "windows": windows[:40],
        "note": "Check terrain slope, camera tilt, and DST/local timezone offsets before claiming exact capture time.",
    }


def destination_point(lat: float, lon: float, bearing_deg: float, angular_dist_rad: float) -> tuple[float, float]:
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    brng = math.radians(bearing_deg)
    sin_lat2 = math.sin(lat1) * math.cos(angular_dist_rad) + math.cos(lat1) * math.sin(angular_dist_rad) * math.cos(brng)
    lat2 = math.asin(max(-1.0, min(1.0, sin_lat2)))
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(angular_dist_rad) * math.cos(lat1),
        math.cos(angular_dist_rad) - math.sin(lat1) * math.sin(lat2),
    )
    lon2_deg = (math.degrees(lon2) + 540.0) % 360.0 - 180.0
    return math.degrees(lat2), lon2_deg


def geodesic_bearing_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> dict[str, Any]:
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dp, dl = p2 - p1, l2 - l1
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    dist_m = EARTH_RADIUS_M * c

    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    fwd = math.degrees(math.atan2(y, x)) % 360.0

    y_rev = math.sin(-dl) * math.cos(p1)
    x_rev = math.cos(p2) * math.sin(p1) - math.sin(p2) * math.cos(p1) * math.cos(-dl)
    rev = math.degrees(math.atan2(y_rev, x_rev)) % 360.0

    return {
        "from": {"lat": lat1, "lon": lon1},
        "to": {"lat": lat2, "lon": lon2},
        "distance_m": round(dist_m, 2),
        "distance_km": round(dist_m / 1000.0, 4),
        "forward_bearing_deg": round(fwd, 3),
        "forward_compass": compass_label(fwd),
        "reverse_bearing_deg": round(rev, 3),
        "reverse_compass": compass_label(rev),
        "behind_observer_deg": round((fwd + 180.0) % 360.0, 3),
        "behind_observer_compass": compass_label((fwd + 180.0) % 360.0),
    }


def _solve_circle_roots(
    sub_lat: float,
    sub_lon: float,
    eph: dict[str, float],
    target_sun_az: float,
    true_elev_deg: float,
) -> list[tuple[float, float]]:
    zenith_rad = math.radians(90.0 - true_elev_deg)
    decl_r = math.radians(eph["declination_deg"])
    sin_decl, cos_decl = math.sin(decl_r), math.cos(decl_r)
    eq_time = eph["equation_of_time_min"]
    utc_min = eph["utc_minutes"]

    def residual(beta: float) -> float:
        olat, olon = destination_point(sub_lat, sub_lon, beta, zenith_rad)
        lat_r = math.radians(olat)
        sun_az, _, _, _ = _solar_angles_fast(
            math.sin(lat_r), math.cos(lat_r), olon, sin_decl, cos_decl, eq_time, utc_min
        )
        return angular_diff(sun_az, target_sun_az)

    roots: list[tuple[float, float]] = []
    step = 2.0
    prev_b = 0.0
    prev_r = residual(prev_b)
    for k in range(1, int(360 / step) + 1):
        cur_b = k * step
        cur_r = residual(cur_b)
        if abs(cur_r - prev_r) < 120.0 and (prev_r == 0.0 or prev_r * cur_r <= 0.0):
            lo, hi = prev_b, cur_b
            r_lo = prev_r
            for _ in range(36):
                mid = 0.5 * (lo + hi)
                r_mid = residual(mid)
                if abs(r_mid) < 1e-6:
                    lo = hi = mid
                    break
                if r_lo * r_mid <= 0.0:
                    hi = mid
                else:
                    lo, r_lo = mid, r_mid
            sol_b = 0.5 * (lo + hi)
            if abs(residual(sol_b)) < 0.05:
                slat, slon = destination_point(sub_lat, sub_lon, sol_b, zenith_rad)
                if not any(abs(slat - rl) < 0.05 and abs(angular_diff(slon, rln)) < 0.05 for rl, rln in roots):
                    roots.append((slat, slon))
        prev_b, prev_r = cur_b, cur_r
    return roots


def solve_shadow_location(
    utc_str: str,
    shadow_az: float,
    height_to_shadow: float | None = None,
    shadow_to_height: float | None = None,
    sun_elev: float | None = None,
    az_tol: float = 3.0,
    elev_tol: float = 1.5,
) -> dict[str, Any]:
    """Invert (UTC, shadow_az, sun_elev/ratio) -> exact candidate coordinates on Earth."""
    dt_utc = parse_utc(utc_str)
    if sun_elev is not None:
        app_elev = sun_elev
    elif height_to_shadow is not None:
        if height_to_shadow <= 0:
            raise ValueError("--height-to-shadow must be positive")
        app_elev = math.degrees(math.atan(height_to_shadow))
    elif shadow_to_height is not None:
        if shadow_to_height <= 0:
            raise ValueError("--shadow-to-height must be positive")
        app_elev = math.degrees(math.atan(1.0 / shadow_to_height))
    else:
        raise ValueError("Provide --sun-elev, --height-to-shadow, or --shadow-to-height")

    if not (0.5 <= app_elev <= 89.5):
        raise ValueError("Sun elevation must be between 0.5 and 89.5 degrees for stable inversion")

    # Remove approximate atmospheric refraction to get geometric zenith distance
    true_elev = app_elev - atmospheric_refraction_deg(app_elev)
    target_sun_az = (shadow_az + 180.0) % 360.0
    eph = solar_ephemeris(dt_utc)

    roots = _solve_circle_roots(eph["subsolar_lat"], eph["subsolar_lon"], eph, target_sun_az, true_elev)
    solutions = []
    for slat, slon in roots:
        verify = solar_position(slat, slon, dt_utc, _eph=eph)
        # Estimate uncertainty bbox from ±az_tol and ±elev_tol boundary perturbations (4 corners suffice)
        pert_lats, pert_lons = [slat], [slon]
        for daz in (-az_tol, az_tol):
            for delv in (-elev_tol, elev_tol):
                pe = max(0.5, min(89.5, true_elev + delv))
                for pl, pln in _solve_circle_roots(
                    eph["subsolar_lat"], eph["subsolar_lon"], eph, (target_sun_az + daz) % 360.0, pe
                ):
                    if geodesic_bearing_distance(slat, slon, pl, pln)["distance_km"] < 2500.0:
                        pert_lats.append(pl)
                        pert_lons.append(pln)
        solutions.append({
            "lat": round(slat, 5),
            "lon": round(slon, 5),
            "osm_url": f"https://www.openstreetmap.org/?mlat={slat:.5f}&mlon={slon:.5f}#map=9/{slat:.5f}/{slon:.5f}",
            "verification": {
                "computed_shadow_az_deg": verify["shadow_azimuth_deg"],
                "computed_sun_elev_app_deg": verify["sun_elevation_apparent_deg"],
            },
            "uncertainty_bbox_swne": [
                round(min(pert_lats), 4),
                round(min(pert_lons), 4),
                round(max(pert_lats), 4),
                round(max(pert_lons), 4),
            ],
        })

    return {
        "schema_version": 1,
        "operation": "shadow_to_location",
        "utc": dt_utc.isoformat(),
        "subsolar_point": {"lat": round(eph["subsolar_lat"], 4), "lon": round(eph["subsolar_lon"], 4)},
        "input": {
            "shadow_azimuth_deg": shadow_az,
            "target_sun_azimuth_deg": round(target_sun_az, 3),
            "apparent_sun_elevation_deg": round(app_elev, 3),
        },
        "solution_count": len(solutions),
        "solutions": solutions,
        "note": "Exact spherical inversion; real-world shadow errors (±2-5 deg) map to regional uncertainty boxes. Always corroborate with landscape/imagery.",
    }


def _latlon_to_vec(lat: float, lon: float) -> tuple[float, float, float]:
    la, lo = math.radians(lat), math.radians(lon)
    return (math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la))


def _vec_to_latlon(v: tuple[float, float, float]) -> tuple[float, float]:
    x, y, z = v
    norm = math.sqrt(x * x + y * y + z * z)
    if norm < 1e-12:
        raise ValueError("Zero vector")
    x, y, z = x / norm, y / norm, z / norm
    return math.degrees(math.asin(max(-1.0, min(1.0, z)))), math.degrees(math.atan2(y, x))


def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def triangulate_camera(
    p1: tuple[float, float],
    az_to_p1: float,
    p2: tuple[float, float],
    az_to_p2: float,
) -> dict[str, Any]:
    """Solve camera position given bearings FROM camera TO two known landmarks P1, P2."""
    # Rays start at P1/P2 pointing back toward the camera along reverse bearing
    q1 = destination_point(p1[0], p1[1], (az_to_p1 + 180.0) % 360.0, 0.01)
    q2 = destination_point(p2[0], p2[1], (az_to_p2 + 180.0) % 360.0, 0.01)

    v_p1, v_q1 = _latlon_to_vec(*p1), _latlon_to_vec(*q1)
    v_p2, v_q2 = _latlon_to_vec(*p2), _latlon_to_vec(*q2)

    n1 = _cross(v_p1, v_q1)
    n2 = _cross(v_p2, v_q2)
    inter = _cross(n1, n2)
    norm = math.sqrt(_dot(inter, inter))
    if norm < 1e-10:
        raise ValueError("Rays are parallel or collinear; cannot triangulate uniquely")

    cand_a = _vec_to_latlon(inter)
    cand_b = _vec_to_latlon((-inter[0], -inter[1], -inter[2]))

    def score_cand(cam: tuple[float, float]) -> tuple[float, dict[str, Any]]:
        g1 = geodesic_bearing_distance(cam[0], cam[1], p1[0], p1[1])
        g2 = geodesic_bearing_distance(cam[0], cam[1], p2[0], p2[1])
        err1 = abs(angular_diff(g1["forward_bearing_deg"], az_to_p1))
        err2 = abs(angular_diff(g2["forward_bearing_deg"], az_to_p2))
        return err1 + err2, {"g1": g1, "g2": g2, "err1": err1, "err2": err2}

    sa, da = score_cand(cand_a)
    sb, db = score_cand(cand_b)
    cam, err_sum, detail = (cand_a, sa, da) if sa <= sb else (cand_b, sb, db)

    valid = err_sum < 5.0
    return {
        "schema_version": 1,
        "operation": "camera_triangulation",
        "valid_intersection": valid,
        "camera_position": {
            "lat": round(cam[0], 6),
            "lon": round(cam[1], 6),
            "osm_url": f"https://www.openstreetmap.org/?mlat={cam[0]:.6f}&mlon={cam[1]:.6f}#map=18/{cam[0]:.6f}/{cam[1]:.6f}",
        },
        "landmark_1": {
            "coords": list(p1),
            "expected_bearing_deg": az_to_p1,
            "computed_bearing_deg": detail["g1"]["forward_bearing_deg"],
            "residual_deg": round(detail["err1"], 3),
            "distance_m": detail["g1"]["distance_m"],
        },
        "landmark_2": {
            "coords": list(p2),
            "expected_bearing_deg": az_to_p2,
            "computed_bearing_deg": detail["g2"]["forward_bearing_deg"],
            "residual_deg": round(detail["err2"], 3),
            "distance_m": detail["g2"]["distance_m"],
        },
        "warning": None if valid else "Rays diverge behind landmarks (no valid forward intersection matching both bearings).",
    }


def camera_geometry_check(
    camera: tuple[float, float],
    target: tuple[float, float],
    landmarks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify camera line-of-sight, behind-photographer direction, and left/right visual order."""
    primary = geodesic_bearing_distance(camera[0], camera[1], target[0], target[1])
    heading = primary["forward_bearing_deg"]
    behind = primary["behind_observer_deg"]

    checked = []
    contradictions = []
    for lm in landmarks or []:
        name = str(lm.get("name", "landmark"))
        ll = lm.get("lat"), lm.get("lon")
        if ll[0] is None or ll[1] is None:
            raise ValueError(f"Landmark {name!r} requires numeric lat and lon")
        g = geodesic_bearing_distance(camera[0], camera[1], float(ll[0]), float(ll[1]))
        rel = angular_diff(g["forward_bearing_deg"], heading)
        if abs(rel) <= 2.0:
            side = "center"
        elif -90.0 < rel < 0.0:
            side = "left"
        elif 0.0 < rel < 90.0:
            side = "right"
        else:
            side = "behind_camera"
        expected_side = lm.get("expected_side")
        matches = None
        if expected_side is not None:
            matches = (str(expected_side).lower() == side)
            if not matches:
                contradictions.append(
                    f"{name}: expected {expected_side!r} in frame, but geometry places it {side!r} ({rel:+.1f} deg from target)"
                )
        checked.append({
            "name": name,
            "distance_m": g["distance_m"],
            "bearing_deg": g["forward_bearing_deg"],
            "relative_angle_deg": round(rel, 2),
            "computed_side": side,
            "expected_side": expected_side,
            "matches_observation": matches,
        })

    # Sort visible landmarks from left to right across the camera frame
    visible_lr = [c["name"] for c in sorted(checked, key=lambda x: x["relative_angle_deg"]) if c["computed_side"] != "behind_camera"]
    return {
        "schema_version": 1,
        "operation": "camera_geometry_check",
        "camera": {"lat": camera[0], "lon": camera[1]},
        "target": {"lat": target[0], "lon": target[1]},
        "camera_to_target_bearing_deg": heading,
        "camera_to_target_compass": primary["forward_compass"],
        "distance_to_target_m": primary["distance_m"],
        "behind_photographer_bearing_deg": behind,
        "behind_photographer_compass": primary["behind_observer_compass"],
        "left_to_right_visible_order": visible_lr,
        "landmarks": checked,
        "geometry_consistent": len(contradictions) == 0,
        "contradictions": contradictions,
    }


def compute_fov(
    focal_35mm: float,
    target_width_m: float | None = None,
    frame_fraction: float | None = None,
) -> dict[str, Any]:
    if focal_35mm <= 0:
        raise ValueError("--focal-35mm must be positive")
    hfov = 2.0 * math.degrees(math.atan(36.0 / (2.0 * focal_35mm)))
    vfov = 2.0 * math.degrees(math.atan(24.0 / (2.0 * focal_35mm)))
    out: dict[str, Any] = {
        "focal_length_35mm_equiv": focal_35mm,
        "horizontal_fov_deg": round(hfov, 2),
        "vertical_fov_deg": round(vfov, 2),
    }
    if target_width_m is not None and frame_fraction is not None:
        if target_width_m <= 0 or not (0.0 < frame_fraction <= 1.0):
            raise ValueError("target_width_m must be > 0 and frame_fraction in (0, 1]")
        full_scene_width = target_width_m / frame_fraction
        dist_m = full_scene_width / (2.0 * math.tan(math.radians(hfov / 2.0)))
        out["estimated_distance_m"] = round(dist_m, 2)
        out["note"] = "Assumes uncropped 3:2 frame and target perpendicular to optical axis."
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_sun = sub.add_parser("sun-pos", help="solar azimuth, elevation, and shadow direction for a place and UTC time")
    p_sun.add_argument("--coords", required=True, help="LAT,LON")
    p_sun.add_argument("--utc", required=True, help="ISO-8601 UTC timestamp e.g. 2024-06-21T12:00:00Z")

    p_st = sub.add_parser("shadow-time", help="invert shadow azimuth and/or length ratio to candidate UTC windows")
    p_st.add_argument("--coords", required=True, help="LAT,LON")
    p_st.add_argument("--date", required=True, help="YYYY-MM-DD (or start date)")
    p_st.add_argument("--date-end", help="optional YYYY-MM-DD end date")
    p_st.add_argument("--shadow-az", type=float, help="observed shadow pointing direction in degrees clockwise from N")
    p_st.add_argument("--az-tol", type=float, default=5.0)
    p_st.add_argument("--height-to-shadow", type=float, help="object_height / shadow_length")
    p_st.add_argument("--shadow-to-height", type=float, help="shadow_length / object_height")
    p_st.add_argument("--sun-elev", type=float, help="observed apparent sun elevation in degrees")
    p_st.add_argument("--elev-tol", type=float, default=3.0)
    p_st.add_argument("--step-minutes", type=int, default=2)

    p_sl = sub.add_parser("shadow-locate", help="invert UTC + shadow azimuth + elevation/ratio -> Earth coordinates")
    p_sl.add_argument("--utc", required=True, help="exact ISO-8601 UTC timestamp")
    p_sl.add_argument("--shadow-az", type=float, required=True, help="shadow direction in degrees clockwise from N")
    p_sl.add_argument("--height-to-shadow", type=float)
    p_sl.add_argument("--shadow-to-height", type=float)
    p_sl.add_argument("--sun-elev", type=float)
    p_sl.add_argument("--az-tol", type=float, default=3.0)
    p_sl.add_argument("--elev-tol", type=float, default=1.5)

    p_brg = sub.add_parser("bearing", help="geodesic distance, forward/reverse bearing, and behind-observer direction")
    p_brg.add_argument("--from", dest="src", required=True, help="LAT,LON")
    p_brg.add_argument("--to", dest="dst", required=True, help="LAT,LON")

    p_tri = sub.add_parser("triangulate", help="triangulate camera position from bearings to two landmarks")
    p_tri.add_argument("--p1", required=True, help="Landmark 1 LAT,LON")
    p_tri.add_argument("--az1", type=float, required=True, help="Bearing FROM camera TO Landmark 1 (deg)")
    p_tri.add_argument("--p2", required=True, help="Landmark 2 LAT,LON")
    p_tri.add_argument("--az2", type=float, required=True, help="Bearing FROM camera TO Landmark 2 (deg)")

    p_cam = sub.add_parser("camera-check", help="verify viewpoint geometry, behind-camera bearing, and left/right order")
    p_cam.add_argument("--camera", required=True, help="Proposed camera LAT,LON")
    p_cam.add_argument("--target", required=True, help="Primary subject LAT,LON")
    p_cam.add_argument("--landmarks-json", help="JSON string or file path: list of {name, lat, lon, expected_side?}")

    p_fov = sub.add_parser("fov", help="compute camera FOV and approximate distance from 35mm-equiv focal length")
    p_fov.add_argument("--focal-35mm", type=float, required=True)
    p_fov.add_argument("--target-width-m", type=float)
    p_fov.add_argument("--frame-fraction", type=float)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "sun-pos":
            lat, lon = parse_latlon(args.coords)
            res = solar_position(lat, lon, parse_utc(args.utc))
        elif args.command == "shadow-time":
            lat, lon = parse_latlon(args.coords)
            res = solve_shadow_time(
                lat, lon, args.date, args.date_end, args.shadow_az, args.az_tol,
                args.height_to_shadow, args.shadow_to_height, args.sun_elev, args.elev_tol, args.step_minutes,
            )
        elif args.command == "shadow-locate":
            res = solve_shadow_location(
                args.utc, args.shadow_az, args.height_to_shadow, args.shadow_to_height,
                args.sun_elev, args.az_tol, args.elev_tol,
            )
        elif args.command == "bearing":
            res = geodesic_bearing_distance(*parse_latlon(args.src), *parse_latlon(args.dst))
        elif args.command == "triangulate":
            res = triangulate_camera(parse_latlon(args.p1), args.az1, parse_latlon(args.p2), args.az2)
        elif args.command == "camera-check":
            lms = None
            if args.landmarks_json:
                raw = args.landmarks_json.strip()
                if raw.startswith("["):
                    lms = json.loads(raw)
                else:
                    lms = json.loads(Path(raw).read_text(encoding="utf-8"))
            res = camera_geometry_check(parse_latlon(args.camera), parse_latlon(args.target), lms)
        elif args.command == "fov":
            res = compute_fov(args.focal_35mm, args.target_width_m, args.frame_fraction)
        else:
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, TypeError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
