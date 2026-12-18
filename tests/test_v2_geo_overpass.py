import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import geo_solver
import overpass_compiler

GEO_SCRIPT = ROOT / "scripts" / "geo_solver.py"
OVERPASS_SCRIPT = ROOT / "scripts" / "overpass_compiler.py"


class GeoSolverTests(unittest.TestCase):
    def run_cli(self, script: Path, *args: str):
        return subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_solar_ephemeris_northern_and_southern_hemisphere_ground_truth(self):
        # London Summer Solstice noon UTC: Sun near South (~180 deg), elevation ~61.9 deg
        london = geo_solver.solar_position(51.5074, -0.1278, geo_solver.parse_utc("2024-06-21T12:00:00Z"))
        self.assertTrue(london["daylight"])
        self.assertAlmostEqual(london["sun_elevation_apparent_deg"], 61.9, delta=1.0)
        self.assertLess(abs(geo_solver.angular_diff(london["sun_azimuth_deg"], 180.0)), 4.0)
        self.assertLess(abs(geo_solver.angular_diff(london["shadow_azimuth_deg"], 0.0)), 4.0)

        # Sydney March Equinox local solar noon (~02:00Z at 151.2E): Sun near North (~0 deg), elevation ~56.1 deg
        sydney = geo_solver.solar_position(-33.8688, 151.2093, geo_solver.parse_utc("2024-03-20T02:02:00Z"))
        self.assertTrue(sydney["daylight"])
        self.assertAlmostEqual(sydney["sun_elevation_apparent_deg"], 56.1, delta=1.5)
        self.assertLess(abs(geo_solver.angular_diff(sydney["sun_azimuth_deg"], 0.0)), 5.0)
        self.assertLess(abs(geo_solver.angular_diff(sydney["shadow_azimuth_deg"], 180.0)), 5.0)

    def test_inverse_shadow_to_time_recovers_true_timestamp(self):
        # Forward simulate Tokyo at 2024-09-15T05:30:00Z
        truth = geo_solver.solar_position(35.6762, 139.6503, geo_solver.parse_utc("2024-09-15T05:30:00Z"))
        solved = geo_solver.solve_shadow_time(
            35.6762, 139.6503, "2024-09-15",
            shadow_az=truth["shadow_azimuth_deg"], az_tol=3.0,
            height_to_shadow=truth["object_height_per_unit_shadow"], elev_tol=2.0,
            step_minutes=2,
        )
        self.assertGreaterEqual(solved["window_count"], 1)
        best = geo_solver.parse_utc(solved["best_fit"]["utc"])
        delta_min = abs((best - geo_solver.parse_utc("2024-09-15T05:30:00Z")).total_seconds()) / 60.0
        self.assertLessEqual(delta_min, 4.0)

    def test_inverse_shadow_to_location_recovers_warsaw_coordinates_globally(self):
        # Forward simulate Warsaw at 2024-07-10T09:15:00Z, then invert ONLY from shadow + UTC
        warsaw = (52.2297, 21.0122)
        truth = geo_solver.solar_position(warsaw[0], warsaw[1], geo_solver.parse_utc("2024-07-10T09:15:00Z"))
        inv = geo_solver.solve_shadow_location(
            "2024-07-10T09:15:00Z",
            shadow_az=truth["shadow_azimuth_deg"],
            height_to_shadow=truth["object_height_per_unit_shadow"],
        )
        self.assertGreaterEqual(inv["solution_count"], 1)
        min_dist_km = min(
            geo_solver.geodesic_bearing_distance(warsaw[0], warsaw[1], s["lat"], s["lon"])["distance_km"]
            for s in inv["solutions"]
        )
        self.assertLess(min_dist_km, 2.0, f"Expected <2km recovery error, got {min_dist_km}km")

    def test_spherical_camera_triangulation_recovers_exact_standpoint(self):
        true_cam = (52.22970, 21.01220)
        landmark_1 = (52.23350, 21.01550)
        landmark_2 = (52.22850, 21.02100)
        az1 = geo_solver.geodesic_bearing_distance(*true_cam, *landmark_1)["forward_bearing_deg"]
        az2 = geo_solver.geodesic_bearing_distance(*true_cam, *landmark_2)["forward_bearing_deg"]

        tri = geo_solver.triangulate_camera(landmark_1, az1, landmark_2, az2)
        self.assertTrue(tri["valid_intersection"])
        err_m = geo_solver.geodesic_bearing_distance(
            true_cam[0], true_cam[1],
            tri["camera_position"]["lat"], tri["camera_position"]["lon"],
        )["distance_m"]
        self.assertLess(err_m, 2.0)

    def test_camera_geometry_check_detects_inverted_left_right_order(self):
        camera = (52.2290, 21.0120)
        target = (52.2300, 21.0120)  # Due North
        landmarks_ok = [
            {"name": "West Tower", "lat": 52.2305, "lon": 21.0105, "expected_side": "left"},
            {"name": "East Arch", "lat": 52.2305, "lon": 21.0135, "expected_side": "right"},
        ]
        ok = geo_solver.camera_geometry_check(camera, target, landmarks_ok)
        self.assertTrue(ok["geometry_consistent"])
        self.assertEqual(ok["behind_photographer_compass"], "S")
        self.assertEqual(ok["left_to_right_visible_order"], ["West Tower", "East Arch"])

        landmarks_bad = [
            {"name": "West Tower", "lat": 52.2305, "lon": 21.0105, "expected_side": "right"},
        ]
        bad = geo_solver.camera_geometry_check(camera, target, landmarks_bad)
        self.assertFalse(bad["geometry_consistent"])
        self.assertEqual(len(bad["contradictions"]), 1)

    def test_cli_fov_and_bearing(self):
        fov_res = self.run_cli(GEO_SCRIPT, "fov", "--focal-35mm", "36", "--target-width-m", "10", "--frame-fraction", "0.5")
        self.assertEqual(fov_res.returncode, 0, fov_res.stderr)
        fov_data = json.loads(fov_res.stdout)
        self.assertAlmostEqual(fov_data["horizontal_fov_deg"], 53.13, delta=0.1)
        self.assertAlmostEqual(fov_data["estimated_distance_m"], 20.0, delta=0.2)


class OverpassCompilerTests(unittest.TestCase):
    def run_cli(self, *args: str):
        return subprocess.run(
            [sys.executable, str(OVERPASS_SCRIPT), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_multi_constraint_spatial_intersection_compilation(self):
        res = self.run_cli(
            "query",
            "--anchor", "statue",
            "--near", "canal:60",
            "--near", "tram:120",
            "--area-iso", "PL",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertFalse(data["executed"])
        ql = data["overpass_ql"]
        self.assertIn('area["ISO3166-1"="PL"]->.searchArea;', ql)
        self.assertIn("(around.cand:60)->.near1;", ql)
        self.assertIn("nwr.cand(around.near1:60)->.cand;", ql)
        self.assertIn("(around.cand:120)->.near2;", ql)
        self.assertIn("nwr.cand(around.near2:120)->.cand;", ql)
        self.assertIn(".cand out center tags 100;", ql)

    def test_invalid_overpass_inputs_rejected(self):
        for bad_args in (
            ("query", "--anchor", "statue"),  # missing scope
            ("query", "--anchor", "statue", "--area-iso", "INVALID_CODE"),
            ("query", "--anchor", "statue", "--bbox", "50,20,40,30"),  # S > N
            ("query", "--anchor", "statue", "--area", "Poland", "--near", "canal:999999"),
        ):
            with self.subTest(args=bad_args):
                res = self.run_cli(*bad_args)
                self.assertEqual(res.returncode, 2)

    def test_reverse_context_camera_sector_classification(self):
        # Camera at (52.2300, 21.0120) facing due North (0 deg):
        # South Lane is due South -> MUST be classified BEHIND photographer!
        cam = (52.2300, 21.0120)
        mock_overpass = {
            "elements": [
                {"type": "way", "id": 1, "center": {"lat": 52.2297, "lon": 21.0120},
                 "tags": {"highway": "residential", "name": "South Lane"}},
                {"type": "way", "id": 2, "center": {"lat": 52.2300, "lon": 21.0125},
                 "tags": {"highway": "primary", "name": "East Road"}},
                {"type": "way", "id": 3, "center": {"lat": 52.2304, "lon": 21.0120},
                 "tags": {"highway": "pedestrian", "name": "North Promenade"}},
            ]
        }
        summarized = overpass_compiler.summarize_elements(mock_overpass, ref_point=cam)
        classified = overpass_compiler.classify_camera_sectors(summarized, camera_heading_deg=0.0)
        behind_names = [r["name"] for r in classified["roads_by_camera_sector"]["BEHIND"]]
        right_names = [r["name"] for r in classified["roads_by_camera_sector"]["RIGHT"]]
        ahead_names = [r["name"] for r in classified["roads_by_camera_sector"]["AHEAD"]]
        self.assertEqual(behind_names, ["South Lane"])
        self.assertEqual(right_names, ["East Road"])
        self.assertEqual(ahead_names, ["North Promenade"])

    def test_overpass_hedged_racing_and_disk_cache(self):
        calls: list[str] = []

        def fake_post(url: str, payload: bytes, timeout: int):
            calls.append(url)
            if "overpass-api.de" in url:
                time.sleep(0.35)
                return {"elements": [{"type": "node", "id": 1, "lat": 1.0, "lon": 1.0}]}, url, "slowsha"
            return {"elements": [{"type": "node", "id": 2, "lat": 2.0, "lon": 2.0}]}, url, "fastsha"

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            ql = "[out:json];node(1);out;"
            with patch.object(overpass_compiler, "_post_overpass", side_effect=fake_post):
                data1, url1, sha1 = overpass_compiler.execute_overpass(
                    ql, hedge_delay=0.05, cache_dir=cache_dir, cache_ttl=3600
                )
            self.assertEqual(sha1, "fastsha")
            self.assertIn("kumi", url1)
            self.assertEqual(data1["elements"][0]["id"], 2)

            # Second call must hit disk cache with zero network requests
            with patch.object(overpass_compiler, "_post_overpass", side_effect=AssertionError("should not hit network")):
                data2, url2, sha2 = overpass_compiler.execute_overpass(
                    ql, hedge_delay=0.05, cache_dir=cache_dir, cache_ttl=3600
                )
            self.assertEqual(sha2, "fastsha")
            self.assertIn("(cached)", url2)
            self.assertEqual(data2["elements"][0]["id"], 2)

    def test_full_year_shadow_time_zero_skip_finds_exact_day(self):
        truth = geo_solver.solar_position(52.2297, 21.0122, geo_solver.parse_utc("2024-07-17T08:40:00Z"))
        res = geo_solver.solve_shadow_time(
            52.2297, 21.0122, "2024-01-01", "2024-12-31",
            shadow_az=truth["shadow_azimuth_deg"], az_tol=1.5,
            height_to_shadow=truth["object_height_per_unit_shadow"], elev_tol=0.8,
            step_minutes=2,
        )
        matched_dates = {w["date"] for w in res["windows"]}
        self.assertIn("2024-07-17", matched_dates)


if __name__ == "__main__":
    unittest.main()
