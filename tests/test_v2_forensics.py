import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, PngImagePlugin

ROOT = Path(__file__).resolve().parents[1]
FORENSICS = ROOT / "scripts" / "media_forensics.py"
VISUAL_OPS = ROOT / "scripts" / "visual_ops.py"
FAST_TRIAGE = ROOT / "scripts" / "fast_triage.py"


class MediaForensicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def run_cli(self, script: Path, *args: str):
        return subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_png_hidden_chunks_trailing_polyglot_and_ext_mismatch(self):
        img = Image.new("RGB", (80, 60), (40, 120, 200))
        meta = PngImagePlugin.PngInfo()
        meta.add_text("Author", "Archive Unit 7")
        meta.add_itxt("Description", "Canal Bridge 2009 — https://museum-old.example/doc")
        buf = io.BytesIO()
        img.save(buf, format="PNG", pnginfo=meta)
        trailing = b"PK\x03\x04hidden-polyglot-payload-data"
        # Deliberately save PNG bytes with .jpg extension to trigger mismatch alert
        target = self.dir / "disguised.jpg"
        target.write_bytes(buf.getvalue() + trailing)

        extract_dir = self.dir / "extracted"
        res = self.run_cli(
            FORENSICS, "inspect", str(target),
            "--extract-dir", str(extract_dir), "--strings", "--json",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["detected_type"], "png")
        self.assertTrue(data["extension_mismatch"])
        keys = {m["key"]: m["value"] for m in data["png"]["text_metadata"]}
        self.assertEqual(keys["Author"], "Archive Unit 7")
        self.assertIn("Canal Bridge 2009", keys["Description"])
        self.assertEqual(data["png"]["trailing_bytes"], len(trailing))
        self.assertEqual(data["png"]["trailing_magic"], "zip")
        extracted_path = Path(data["extracted_trailing_payload"]["path"])
        self.assertTrue(extracted_path.is_file())
        self.assertEqual(extracted_path.read_bytes(), trailing)
        self.assertEqual(
            data["extracted_trailing_payload"]["sha256"],
            hashlib.sha256(trailing).hexdigest(),
        )
        self.assertIn("https://museum-old.example/doc", data["carved_signals"]["urls"])

    def test_jpeg_xmp_drone_metadata_and_trailing_bytes(self):
        img = Image.new("RGB", (100, 80), (180, 90, 50))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        raw = buf.getvalue()
        xmp_xml = (
            b'http://ns.adobe.com/xap/1.0/\x00'
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/" '
            b'drone-dji:GpsLatitude="+52.2297" drone-dji:GpsLongitude="+21.0122" '
            b'drone-dji:GimbalYawDegree="-45.2"/>'
            b'</rdf:RDF></x:xmpmeta>'
        )
        app1 = b"\xff\xe1" + (len(xmp_xml) + 2).to_bytes(2, "big") + xmp_xml
        # Inject APP1 right after SOI (FFD8) and append trailing text after EOI
        stitched = raw[:2] + app1 + raw[2:] + b"SECRET_TRAILER_123"
        jpg = self.dir / "drone.jpg"
        jpg.write_bytes(stitched)

        res = self.run_cli(FORENSICS, "inspect", str(jpg), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["detected_type"], "jpeg")
        self.assertEqual(data["jpeg"]["xmp"]["GpsLatitude"], "+52.2297")
        self.assertEqual(data["jpeg"]["xmp"]["GimbalYawDegree"], "-45.2")
        self.assertEqual(data["jpeg"]["trailing_bytes"], len(b"SECRET_TRAILER_123"))

    def test_multiframe_gif_extraction_and_distinct_dhashes(self):
        f0 = Image.new("RGB", (64, 64), (20, 20, 20))
        ImageDraw.Draw(f0).rectangle([4, 4, 30, 60], fill=(240, 240, 240))
        f1 = Image.new("RGB", (64, 64), (240, 240, 240))
        ImageDraw.Draw(f1).ellipse([16, 16, 56, 56], fill=(10, 10, 10))
        gif = self.dir / "carrier.gif"
        f0.save(gif, save_all=True, append_images=[f1], duration=200, loop=0)

        extract_dir = self.dir / "frames"
        res = self.run_cli(FORENSICS, "inspect", str(gif), "--extract-dir", str(extract_dir), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["image"]["n_frames"], 2)
        self.assertEqual(len(data["image"]["frames"]), 2)
        self.assertNotEqual(data["image"]["frames"][0]["dhash64"], data["image"]["frames"][1]["dhash64"])
        for frame in data["image"]["frames"]:
            self.assertTrue(Path(frame["extracted_path"]).is_file())

    def test_pdf_metadata_and_uri_extraction(self):
        pdf = self.dir / "filing.pdf"
        pdf.write_bytes(
            b"%PDF-1.4\n1 0 obj << /Title (Annual Report 2009) /Author (Registry Clerk) "
            b"/CreationDate (D:20090615100000Z) >> endobj\n"
            b"2 0 obj << /Type /Page /URI (https://registry.example/archive/2009) >> endobj\n%%EOF\n"
        )
        res = self.run_cli(FORENSICS, "inspect", str(pdf), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["detected_type"], "pdf")
        self.assertEqual(data["pdf"]["metadata"]["Title"], "Annual Report 2009")
        self.assertEqual(data["pdf"]["metadata"]["Author"], "Registry Clerk")
        self.assertIn("https://registry.example/archive/2009", data["pdf"]["embedded_uris"])

    def test_perceptual_compare_and_ela(self):
        img = Image.new("RGB", (120, 120), (30, 30, 40))
        d = ImageDraw.Draw(img)
        d.rectangle([10, 10, 55, 110], fill=(230, 200, 40))
        d.ellipse([65, 20, 110, 100], fill=(40, 180, 220))
        p1 = self.dir / "a.jpg"
        p2 = self.dir / "a_resized.png"
        p3 = self.dir / "different.png"
        img.save(p1, format="JPEG", quality=85)
        img.resize((80, 80)).save(p2, format="PNG")
        Image.new("RGB", (120, 120), (255, 255, 255)).save(p3, format="PNG")

        same = json.loads(self.run_cli(FORENSICS, "compare", str(p1), str(p2), "--json").stdout)
        self.assertFalse(same["byte_identical"])
        self.assertLessEqual(same["dhash_hamming_distance"], 4)

        diff = json.loads(self.run_cli(FORENSICS, "compare", str(p1), str(p3), "--json").stdout)
        self.assertGreater(diff["dhash_hamming_distance"], 10)

        ela_out = self.dir / "ela.png"
        ela_res = self.run_cli(FORENSICS, "ela", str(p1), "--out", str(ela_out), "--json")
        self.assertEqual(ela_res.returncode, 0, ela_res.stderr)
        ela_data = json.loads(ela_res.stdout)
        self.assertTrue(ela_out.is_file())
        self.assertTrue(ela_out.with_suffix(".json").is_file())
        self.assertEqual(len(ela_data["top_residual_cells"]), 5)


class VisualOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.img_path = self.dir / "scene.png"
        img = Image.new("RGB", (400, 300), (20, 40, 60))
        d = ImageDraw.Draw(img)
        # Distinct colored quadrant blocks for verifying exact crops & homography
        d.rectangle([100, 0, 200, 75], fill=(220, 50, 50))
        d.polygon([(220, 90), (350, 110), (340, 230), (210, 210)], fill=(245, 245, 245))
        d.line([(235, 130), (330, 145)], fill=(10, 10, 10), width=6)
        img.save(self.img_path, format="PNG")

    def run_ops(self, *args: str):
        return subprocess.run(
            [sys.executable, str(VISUAL_OPS), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_grid_crop_rectify_and_variants(self):
        grid_out = self.dir / "grid.png"
        r_grid = self.run_ops("grid", str(self.img_path), "--out", str(grid_out), "--cols", "4", "--rows", "4")
        self.assertEqual(r_grid.returncode, 0, r_grid.stderr)
        gdata = json.loads(r_grid.stdout)
        self.assertEqual(gdata["grid"]["cells"]["B1"], [100, 0, 200, 75])
        self.assertTrue(grid_out.is_file() and grid_out.with_suffix(".json").is_file())

        # Native 1:1 cell crop + upscale + enhance
        crop_out = self.dir / "crop_b1.png"
        r_crop = self.run_ops(
            "crop", str(self.img_path), "--out", str(crop_out),
            "--cell", "B1", "--upscale", "2", "--enhance", "otsu",
        )
        self.assertEqual(r_crop.returncode, 0, r_crop.stderr)
        cdata = json.loads(r_crop.stdout)
        self.assertEqual(cdata["output_size"], [200, 150])
        self.assertFalse(cdata["transforms"]["generative_fill"])

        # Refuse overwriting input file even with --force
        r_bad = self.run_ops("crop", str(self.img_path), "--out", str(self.img_path), "--force")
        self.assertEqual(r_bad.returncode, 2)

        # 4-point perspective homography rectification (pure Pillow)
        rect_out = self.dir / "rectified.png"
        r_rect = self.run_ops(
            "rectify", str(self.img_path), "--out", str(rect_out),
            "--quad", "220,90,350,110,340,230,210,210", "--width", "200", "--height", "160",
            "--enhance", "autocontrast",
        )
        self.assertEqual(r_rect.returncode, 0, r_rect.stderr)
        rdata = json.loads(r_rect.stdout)
        self.assertEqual(rdata["output_size"], [200, 160])
        with Image.open(rect_out) as rect_img:
            self.assertEqual(rect_img.size, (200, 160))

        # Forensic multi-variant pack + contact sheet
        var_dir = self.dir / "variants"
        r_var = self.run_ops("variants", str(self.img_path), "--out-dir", str(var_dir), "--cell", "B1", "--upscale", "1")
        self.assertEqual(r_var.returncode, 0, r_var.stderr)
        vdata = json.loads(r_var.stdout)
        self.assertGreaterEqual(len(vdata["variants"]), 8)
        self.assertTrue(Path(vdata["contact_sheet"]["path"]).is_file())

    def test_decode_carriers_runs_cleanly_on_multiframe(self):
        out_dir = self.dir / "carrier_out"
        res = self.run_ops("decode-carriers", str(self.img_path), "--out-dir", str(out_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["frames_checked"], 1)
        self.assertGreaterEqual(data["transforms_tested"], 10)
        self.assertTrue((out_dir / "frame000_invert.png").is_file())

        # Fast mode runs only 5-transform tier; duplicate frames in animated GIF are skipped
        f_a = Image.new("RGB", (64, 64), (20, 20, 20))
        ImageDraw.Draw(f_a).rectangle([4, 4, 30, 60], fill=(240, 240, 240))
        f_b = Image.new("RGB", (64, 64), (240, 240, 240))
        ImageDraw.Draw(f_b).ellipse([16, 16, 56, 56], fill=(10, 10, 10))
        dup_gif = self.dir / "dup_frames.gif"
        # Alternate frames so Pillow's GIF writer preserves all 5 frames (2 unique, 3 duplicates)
        f_a.save(dup_gif, save_all=True, append_images=[f_b, f_a, f_b, f_a], duration=100, loop=0)
        r_fast = self.run_ops("decode-carriers", str(dup_gif), "--fast")
        self.assertEqual(r_fast.returncode, 0, r_fast.stderr)
        fdata = json.loads(r_fast.stdout)
        self.assertEqual(fdata["frames_checked"], 2)
        self.assertEqual(fdata["skipped_duplicate_frames"], 3)
        self.assertEqual(fdata["dedup_mode"], "exact_lossless")
        self.assertEqual(fdata["transforms_tested"], 10)  # 2 unique frames * 5 fast transforms

        # --no-dedup disables frame skipping completely for exhaustive deep forensics
        r_nodedup = self.run_ops("decode-carriers", str(dup_gif), "--fast", "--no-dedup")
        self.assertEqual(r_nodedup.returncode, 0, r_nodedup.stderr)
        nd_data = json.loads(r_nodedup.stdout)
        self.assertEqual(nd_data["frames_checked"], 5)
        self.assertEqual(nd_data["skipped_duplicate_frames"], 0)
        self.assertEqual(nd_data["dedup_mode"], "disabled")

    def test_decode_carriers_never_skips_subtle_720p_corner_change_and_pinpoints_bbox(self):
        # Reproduce exact 1280x720 bottom-right "1" vs "2" experiment where 9x8 dHash collides
        sys.path.insert(0, str(ROOT / "scripts"))
        import visual_ops

        f1 = Image.new("RGB", (1280, 720), (30, 40, 50))
        f2 = f1.copy()
        ImageDraw.Draw(f1).text((1250, 695), "1", fill=(255, 255, 255))
        ImageDraw.Draw(f2).text((1250, 695), "2", fill=(255, 255, 255))
        # Verify 9x8 dHash indeed collides on this subtle localized change
        self.assertEqual(visual_ops._frame_dhash(f1), visual_ops._frame_dhash(f2))

        gif = self.dir / "corner_1_vs_2.gif"
        f1.save(gif, save_all=True, append_images=[f2], duration=200, loop=0)

        out_dir = self.dir / "subtle_out"
        res = self.run_ops("decode-carriers", str(gif), "--fast", "--out-dir", str(out_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["dedup_mode"], "exact_lossless")
        self.assertEqual(data["frames_checked"], 2)
        self.assertEqual(data["skipped_duplicate_frames"], 0)
        self.assertEqual(len(data["subtle_frame_diffs"]), 1)
        bbox = data["subtle_frame_diffs"][0]["changed_bbox_px"]
        self.assertGreaterEqual(bbox[0], 1240)
        self.assertGreaterEqual(bbox[1], 685)
        # Native-resolution localized diff crop must also be saved when --out-dir is passed
        self.assertTrue((out_dir / "frame001_subtle_diff_native_crop.png").is_file())

    def test_fast_triage_media_concurrent_and_auto_exif_fov_solar(self):
        jpg = self.dir / "geo_tagged.jpg"
        img = Image.new("RGB", (320, 240), (60, 100, 160))
        exif = img.getexif()
        exif[41989] = 28  # FocalLengthIn35mmFilm
        exif[36867] = "2024:06:21 12:00:00"  # DateTimeOriginal
        exif[36881] = "+00:00"  # OffsetTimeOriginal
        gps_ifd = exif.get_ifd(0x8825)
        gps_ifd[1] = "N"
        gps_ifd[2] = (51.0, 30.0, 26.0)
        gps_ifd[3] = "W"
        gps_ifd[4] = (0.0, 7.0, 40.0)
        img.save(jpg, format="JPEG", exif=exif.tobytes())

        triage_dir = self.dir / "triage"
        res = subprocess.run(
            [sys.executable, str(FAST_TRIAGE), "media", str(jpg), "--out-dir", str(triage_dir)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["operation"], "fast_triage_media")
        self.assertTrue(Path(data["grid"]["output_file"]).is_file())
        self.assertTrue(Path(data["summary_file"]).is_file())
        self.assertIn("camera_fov", data["derived_intelligence"])
        self.assertAlmostEqual(data["derived_intelligence"]["camera_fov"]["horizontal_fov_deg"], 65.47, delta=0.2)
        solar = data["derived_intelligence"]["expected_solar_at_exif_gps_utc"]
        self.assertTrue(solar["daylight"])
        self.assertAlmostEqual(solar["sun_elevation_apparent_deg"], 61.9, delta=1.5)


if __name__ == "__main__":
    unittest.main()
