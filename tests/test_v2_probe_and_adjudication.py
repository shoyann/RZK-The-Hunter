import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cataloglib
import osint_probe

PROBE_SCRIPT = ROOT / "scripts" / "osint_probe.py"
VISUAL_CASE = ROOT / "scripts" / "visual_case.py"
LEDGER_SCRIPT = ROOT / "scripts" / "evidence_ledger.py"


class OsintProbeTests(unittest.TestCase):
    def test_ssrf_blocks_private_and_internal_targets(self):
        for bad_domain in ("localhost", "printer.local", "db.internal", "127.0.0.1", "not a domain"):
            with self.subTest(domain=bad_domain):
                with self.assertRaises(ValueError):
                    osint_probe.validate_public_domain(bad_domain)
        for bad_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"):
            with self.subTest(ip=bad_ip):
                with self.assertRaises(ValueError):
                    osint_probe.validate_public_ip(bad_ip)
        self.assertEqual(osint_probe.validate_public_domain("Example.ORG."), "example.org")
        self.assertEqual(osint_probe.validate_public_ip("93.184.216.34"), "93.184.216.34")

    def test_offline_url_lineage_unwraps_archives_mobile_amp_and_tracking(self):
        urls = [
            "https://www.example.org/news/2009/museum?utm_source=twitter&fbclid=123",
            "https://m.example.org/news/2009/museum/amp/",
            "https://web.archive.org/web/20090612040000id_/http://example.org/news/2009/museum",
            "https://independent.co.uk/report/42",
        ]
        res = subprocess.run(
            [sys.executable, str(PROBE_SCRIPT), "url-lineage", *urls],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["total_urls"], 4)
        self.assertEqual(data["unique_canonical_urls"], 2)
        self.assertEqual(data["unique_root_domains"], 2)
        self.assertEqual(len(data["duplicate_canonical_clusters"]), 1)
        self.assertEqual(data["duplicate_canonical_clusters"][0]["count"], 3)
        self.assertIn("collapse", data["warning"])

    def test_mocked_wayback_cdx_exports_valid_evidence_ledger_batch(self):
        mock_payload = [
            ["timestamp", "original", "mimetype", "statuscode", "digest", "length"],
            ["20030601120000", "http://collections-old.example/visit", "text/html", "200", "ABC123", "4512"],
            ["20040915080000", "http://collections-old.example/visit", "text/html", "200", "DEF456", "4800"],
        ]
        with patch.object(osint_probe, "fetch_json", return_value=(mock_payload, "deadbeef" * 8, 200)):
            res = osint_probe.query_wayback_cdx("collections-old.example", from_date="2003", to_date="2005", match_type="domain")
        self.assertEqual(res["capture_count"], 2)
        self.assertEqual(res["earliest_utc"], "2003-06-01T12:00:00Z")
        self.assertIn("20030601120000id_", res["captures"][0]["raw_archive_url"])

        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path = Path(tmp) / "batch.jsonl"
            ledger_path = Path(tmp) / "ledger.csv"
            count = osint_probe.export_ledger_jsonl(res, jsonl_path)
            self.assertEqual(count, 1)
            run = subprocess.run(
                [sys.executable, str(LEDGER_SCRIPT), "add-batch", str(ledger_path), "--input", str(jsonl_path)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("Added 1 findings.", run.stdout)

    def test_disk_ttl_cache_eliminates_repeat_network_calls(self):
        payload = json.dumps({"ok": True, "val": 42}).encode("utf-8")

        class FakeResp:
            status = 200
            def read(self, _n): return payload
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            with patch.object(osint_probe, "urlopen", return_value=FakeResp()) as mock_open:
                d1, sha1, st1 = osint_probe.fetch_json("https://example.org/api", cache_dir=cache_dir, cache_ttl=3600)
                d2, sha2, st2 = osint_probe.fetch_json("https://example.org/api", cache_dir=cache_dir, cache_ttl=3600)
            self.assertEqual(mock_open.call_count, 1)
            self.assertEqual((d1, sha1, st1), (d2, sha2, st2))


class HardVetoAdjudicationTests(unittest.TestCase):
    def _write_matrix(self, tmp: Path, rows: list[list[str]]) -> Path:
        matrix = tmp / "candidates.csv"
        header = [
            "candidate_id", "candidate_name", "clue_id", "clue_weight",
            "match_score_minus2_to_plus2", "source_lineage", "contradiction",
        ]
        with matrix.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        return matrix

    def test_hard_falsification_veto_and_lineage_deduplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            matrix = self._write_matrix(Path(tmp), [
                # Seductive near-match: 4 copies from SAME lineage + 1 direct contradiction (-2)!
                ["C1", "Botanical Garden Near-Match", "k1", "2", "2", "tourism-blog-A", ""],
                ["C1", "Botanical Garden Near-Match", "k2", "2", "2", "tourism-blog-A", ""],
                ["C1", "Botanical Garden Near-Match", "k3", "2", "2", "tourism-blog-A", ""],
                ["C1", "Botanical Garden Near-Match", "k4", "3", "1", "plate-guess", ""],
                ["C1", "Botanical Garden Near-Match", "k5", "1", "-2", "map-geometry", "Wrong road side"],
                # True match: lower raw sum, 2 independent lineages, ZERO contradictions
                ["C2", "Lakeside Promenade", "k1", "2", "2", "exact-photo-1", ""],
                ["C2", "Lakeside Promenade", "k5", "2", "2", "map-geometry", ""],
            ])
            # Adjudicate must quarantine C1 as FALSIFIED (prob 0.0) and rank C2 #1
            res = subprocess.run(
                [sys.executable, str(VISUAL_CASE), "adjudicate", str(matrix), "--json"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            report = json.loads(res.stdout)
            self.assertEqual(report["verdict"], "SINGLE_VIABLE_CHECK_GATE")
            self.assertEqual(report["candidates"][0]["candidate_id"], "C2")
            self.assertEqual(report["candidates"][0]["status"], "VIABLE")
            self.assertEqual(report["candidates"][0]["relative_support_prob"], 1.0)

            c1 = report["candidates"][1]
            self.assertEqual(c1["candidate_id"], "C1")
            self.assertEqual(c1["status"], "FALSIFIED")
            self.assertEqual(c1["relative_support_prob"], 0.0)
            self.assertEqual(c1["collapsed_duplicate_rows"], 2)  # 3 rows from tourism-blog-A -> 2 collapsed

            # Also check score --veto flag quarantines C1 below C2
            veto_res = subprocess.run(
                [sys.executable, str(VISUAL_CASE), "score", str(matrix), "--veto", "--json"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(veto_res.returncode, 0, veto_res.stderr)
            vrows = json.loads(veto_res.stdout)
            self.assertEqual(vrows[0]["candidate_id"], "C2")
            self.assertEqual(vrows[1]["status"], "FALSIFIED")


class CatalogBm25WordBoundaryTests(unittest.TestCase):
    def test_short_token_does_not_match_midword_substrings(self):
        wiki = {"name": "Wikipedia", "description": "Clip script description", "category": "General", "tags": [], "domain": "wikipedia.org", "risk_tier": "low"}
        ip_tool = {"name": "IP Geolocation", "description": "Lookup IP ASN", "category": "Domain and IP Research", "tags": ["ip"], "domain": "ipinfo.io", "risk_tier": "low"}
        self.assertEqual(cataloglib.score_tool(wiki, "ip"), 0.0)
        self.assertGreater(cataloglib.score_tool(ip_tool, "ip"), 0.0)

    def test_bm25_idf_prefers_rare_specific_terms_over_common_words(self):
        tools = [
            {"name": f"Generic Search {i}", "description": "search tool online", "category": "General Search", "tags": ["search"], "domain": f"s{i}.example", "risk_tier": "low"}
            for i in range(20)
        ] + [
            {"name": "Overpass Turbo", "description": "search OpenStreetMap overpass spatial data", "category": "Geospatial", "tags": ["overpass"], "domain": "overpass-turbo.eu", "risk_tier": "low"},
        ]
        idf = cataloglib.build_idf(tools)
        self.assertGreater(idf["overpass"], idf["search"])
        ranked = sorted(tools, key=lambda t: cataloglib.score_tool(t, "overpass search", idf=idf), reverse=True)
        self.assertEqual(ranked[0]["name"], "Overpass Turbo")

    def test_expanded_chinese_osint_queries(self):
        catalog = cataloglib.load_catalog(ROOT / "references" / "catalog.json")
        idf = cataloglib.build_idf(catalog["tools"])
        for q, expected_cats in (
            ("船舶 海事", {"Maritime", "Geospatial Research and Mapping Tools"}),
            ("卫星 航拍 街景", {"Geospatial Research and Mapping Tools"}),
        ):
            with self.subTest(query=q):
                ranked = sorted(
                    ((cataloglib.score_tool(t, q, idf=idf), t) for t in catalog["tools"]),
                    key=lambda x: x[0], reverse=True,
                )
                top_cats = {t["category"] for s, t in ranked[:10] if s > 0}
                self.assertTrue(expected_cats & top_cats, f"Query {q!r} top cats were {top_cats}")

    def test_catalog_index_matches_score_tool_exactly(self):
        catalog = cataloglib.load_catalog(ROOT / "references" / "catalog.json")
        tools = catalog["tools"]
        index = cataloglib.CatalogIndex(tools)
        for query in ("domain certificate history", "ip", "卫星 航拍 街景", "overpass"):
            with self.subTest(query=query):
                idx_scores = {i: round(s, 6) for s, i in index.query_scores(query)}
                ref_scores = {
                    i: round(s, 6)
                    for i, t in enumerate(tools)
                    if (s := cataloglib.score_tool(t, query, idf=index.idf)) > 0
                }
                self.assertEqual(idx_scores, ref_scores)


if __name__ == "__main__":
    unittest.main()
