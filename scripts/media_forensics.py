#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=10.4"]
# ///
"""Deterministic offline media and document forensics for OSINT triage.

Extracts cryptographic hashes, magic-byte validation, EXIF/GPS/XMP/IPTC/C2PA
signals, PNG text/compressed chunks, trailing polyglot payloads, multi-frame
layers, PDF metadata, perceptual hashes (dHash/aHash), and Error Level Analysis.
Never modifies input files; all outputs are evidence leads requiring verification.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import tempfile
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_INSPECT_BYTES = 100 * 1024 * 1024
MAX_INFLATE_BYTES = 512 * 1024
MAX_PNG_CHUNKS = 2000
MAX_FRAMES = 128

MAGIC_SIGNATURES = [
    (b"\x89PNG\r\n\x1a\n", "png", {".png", ".apng"}),
    (b"\xff\xd8\xff", "jpeg", {".jpg", ".jpeg", ".jpe", ".jfif"}),
    (b"GIF87a", "gif", {".gif"}),
    (b"GIF89a", "gif", {".gif"}),
    (b"%PDF-", "pdf", {".pdf"}),
    (b"PK\x03\x04", "zip", {".zip", ".docx", ".xlsx", ".pptx", ".jar", ".kmz"}),
    (b"II*\x00", "tiff", {".tif", ".tiff"}),
    (b"MM\x00*", "tiff", {".tif", ".tiff"}),
    (b"BM", "bmp", {".bmp"}),
    (b"Rar!\x1a\x07", "rar", {".rar"}),
    (b"7z\xbc\xaf\x27\x1c", "7z", {".7z"}),
]

EXIF_TAGS_OF_INTEREST = {
    271: "Make",
    272: "Model",
    274: "Orientation",
    305: "Software",
    306: "DateTime",
    315: "Artist",
    33432: "Copyright",
    36867: "DateTimeOriginal",
    36868: "DateTimeDigitized",
    36880: "OffsetTime",
    36881: "OffsetTimeOriginal",
    36882: "OffsetTimeDigitized",
    37386: "FocalLength",
    41989: "FocalLengthIn35mmFilm",
    42035: "LensMake",
    42036: "LensModel",
    42033: "BodySerialNumber",
    37510: "UserComment",
    270: "ImageDescription",
}

GPS_TAGS = {
    1: "GPSLatitudeRef",
    2: "GPSLatitude",
    3: "GPSLongitudeRef",
    4: "GPSLongitude",
    5: "GPSAltitudeRef",
    6: "GPSAltitude",
    7: "GPSTimeStamp",
    16: "GPSImgDirectionRef",
    17: "GPSImgDirection",
    29: "GPSDateStamp",
}


def detect_magic(data: bytes) -> tuple[str, set[str]]:
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", {".webp"}
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].decode("ascii", errors="replace").strip().lower()
        if brand in {"heic", "heix", "hevc", "mif1", "msf1"}:
            return "heif", {".heic", ".heif"}
        if brand in {"avif", "avis"}:
            return "avif", {".avif"}
        return "mp4", {".mp4", ".mov", ".m4v", ".m4a", ".3gp"}
    for sig, kind, exts in MAGIC_SIGNATURES:
        if data.startswith(sig):
            return kind, exts
    return "unknown", set()


def compute_hashes(data: bytes) -> dict[str, str]:
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "sha1": hashlib.sha1(data).hexdigest(),
        "md5": hashlib.md5(data).hexdigest(),
    }


def _safe_text(raw: bytes, limit: int = 2000) -> str:
    text = raw[:limit].decode("utf-8", errors="replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return text.strip()


def _safe_float(val: Any) -> float | None:
    try:
        if hasattr(val, "numerator") and hasattr(val, "denominator"):
            return float(val.numerator) / float(val.denominator) if val.denominator else None
        if isinstance(val, (tuple, list)) and len(val) == 2:
            return float(val[0]) / float(val[1]) if val[1] else None
        out = float(val)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _dms_to_decimal(dms: Any, ref: str) -> float | None:
    if not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    parts = [_safe_float(p) for p in dms]
    if any(p is None for p in parts):
        return None
    deg, mins, secs = parts[0], parts[1], parts[2]
    dec = deg + mins / 60.0 + secs / 3600.0
    if str(ref).strip().upper() in {"S", "W"}:
        dec = -abs(dec)
    return round(dec, 7)


def parse_xmp(xml_bytes: bytes) -> dict[str, Any]:
    """Extract high-signal XMP attributes/elements (camera, drone, C2PA, dates)."""
    result: dict[str, Any] = {}
    text = xml_bytes.decode("utf-8", errors="replace")
    start = text.find("<x:xmpmeta")
    if start == -1:
        start = text.find("<rdf:RDF")
    end = text.rfind("</x:xmpmeta>")
    if end != -1:
        snippet = text[start if start != -1 else 0 : end + len("</x:xmpmeta>")]
    else:
        end_rdf = text.rfind("</rdf:RDF>")
        snippet = text[start if start != -1 else 0 : end_rdf + len("</rdf:RDF>")] if end_rdf != -1 else text

    interesting_keys = (
        "CreatorTool", "CreateDate", "ModifyDate", "DateCreated", "DateTimeOriginal",
        "Make", "Model", "Lens", "Software", "Description", "Title", "Creator",
        "GpsLatitude", "GpsLongitude", "AbsoluteAltitude", "RelativeAltitude",
        "GimbalYawDegree", "GimbalPitchDegree", "GimbalRollDegree",
        "FlightYawDegree", "FlightPitchDegree", "FlightRollDegree",
        "DigitalSourceType", "credit", "Source",
    )
    try:
        root = ET.fromstring(snippet)
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            for attr_key, attr_val in elem.attrib.items():
                short_k = attr_key.split("}")[-1]
                if any(k.lower() in short_k.lower() for k in interesting_keys) and attr_val.strip():
                    result[short_k] = attr_val.strip()[:500]
            if elem.text and elem.text.strip():
                if any(k.lower() in tag.lower() for k in interesting_keys):
                    result[tag] = elem.text.strip()[:500]
    except ET.ParseError:
        for key in interesting_keys:
            m = re.search(rf'(?:[a-zA-Z0-9_-]+:)?{re.escape(key)}="([^"{{}}\n]{{1,300}})"', snippet)
            if m:
                result[key] = m.group(1).strip()

    if re.search(r"c2pa|contentauth|jumbf", text, re.IGNORECASE):
        result["c2pa_signal_in_xmp"] = True
    return result


def inspect_png(data: bytes) -> dict[str, Any]:
    info: dict[str, Any] = {
        "chunks": [],
        "text_metadata": [],
        "animated_apng": False,
        "c2pa_signal": False,
        "trailing_bytes": 0,
        "trailing_magic": None,
        "trailing_preview": "",
    }
    pos = 8
    iend_end = None
    chunk_count = 0
    while pos + 12 <= len(data) and chunk_count < MAX_PNG_CHUNKS:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        if cdata_end + 4 > len(data):
            info["truncated_chunk"] = ctype.decode("latin1", errors="replace")
            break
        cdata = data[cdata_start:cdata_end]
        cname = ctype.decode("latin1", errors="replace")
        info["chunks"].append({"type": cname, "length": length})
        chunk_count += 1

        if cname == "IHDR" and length >= 13:
            w, h, depth, col, comp, flt, inter = struct.unpack(">IIBBBBB", cdata[:13])
            info["ihdr"] = {
                "width": w, "height": h, "bit_depth": depth,
                "color_type": col, "interlace": inter,
            }
        elif cname == "acTL" and length >= 8:
            num_frames, num_plays = struct.unpack(">II", cdata[:8])
            info["animated_apng"] = num_frames > 1
            info["apng_frames"] = num_frames
            info["apng_plays"] = num_plays
        elif cname == "tIME" and length == 7:
            yr, mo, dy, hr, mn, sc = struct.unpack(">HBBBBB", cdata)
            info["png_time_utc"] = f"{yr:04d}-{mo:02d}-{dy:02d}T{hr:02d}:{mn:02d}:{sc:02d}Z"
        elif cname == "pHYs" and length == 9:
            ppux, ppuy, unit = struct.unpack(">IIB", cdata)
            info["physical_dims"] = {"ppu_x": ppux, "ppu_y": ppuy, "unit": "meter" if unit == 1 else "unknown"}
        elif cname == "tEXt":
            nul = cdata.find(b"\x00")
            if nul != -1:
                k = cdata[:nul].decode("latin1", errors="replace")
                v = cdata[nul + 1 :].decode("latin1", errors="replace")
                info["text_metadata"].append({"chunk": "tEXt", "key": k, "value": v[:2000]})
        elif cname == "zTXt":
            nul = cdata.find(b"\x00")
            if nul != -1 and nul + 2 <= len(cdata):
                k = cdata[:nul].decode("latin1", errors="replace")
                try:
                    dec = zlib.decompress(cdata[nul + 2 :], bufsize=4096)
                    val = _safe_text(dec[:MAX_INFLATE_BYTES], 2000)
                except zlib.error:
                    val = "<zlib decompression failed>"
                info["text_metadata"].append({"chunk": "zTXt", "key": k, "value": val})
        elif cname == "iTXt":
            nul = cdata.find(b"\x00")
            if nul != -1 and nul + 3 <= len(cdata):
                k = cdata[:nul].decode("utf-8", errors="replace")
                comp_flag = cdata[nul + 1]
                rest = cdata[nul + 3 :]
                parts = rest.split(b"\x00", 2)
                raw_val = parts[2] if len(parts) == 3 else rest
                if comp_flag == 1:
                    try:
                        raw_val = zlib.decompress(raw_val)[:MAX_INFLATE_BYTES]
                    except zlib.error:
                        raw_val = b"<zlib decompression failed>"
                val = _safe_text(raw_val, 2000)
                info["text_metadata"].append({"chunk": "iTXt", "key": k, "value": val})
                if "xmp" in k.lower() or b"<x:xmpmeta" in raw_val:
                    info["xmp"] = parse_xmp(raw_val)
        elif cname in {"caBX", "jumb"}:
            info["c2pa_signal"] = True

        pos = cdata_end + 4
        if cname == "IEND":
            iend_end = pos
            break

    if iend_end is not None and iend_end < len(data):
        trailing = data[iend_end:]
        info["trailing_bytes"] = len(trailing)
        t_magic, _ = detect_magic(trailing)
        info["trailing_magic"] = t_magic
        info["trailing_sha256"] = hashlib.sha256(trailing).hexdigest()
        info["trailing_preview"] = _safe_text(trailing, 240)
        info["_trailing_offset"] = iend_end
    return info


def inspect_jpeg(data: bytes) -> dict[str, Any]:
    info: dict[str, Any] = {
        "segments": [],
        "comments": [],
        "xmp": {},
        "c2pa_signal": False,
        "quantization_tables": 0,
        "trailing_bytes": 0,
        "trailing_magic": None,
        "trailing_preview": "",
    }
    pos = 2
    n = len(data)
    eoi_end = None
    while pos + 2 <= n:
        if data[pos] != 0xFF:
            # Inside entropy-coded scan data; look for EOI marker FFD9.
            eoi = data.find(b"\xff\xd9", pos)
            if eoi != -1:
                eoi_end = eoi + 2
            break
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:  # EOI
            eoi_end = pos
            break
        if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        seg_start = pos + 2
        seg_end = pos + seg_len
        if seg_len < 2 or seg_end > n:
            break
        payload = data[seg_start:seg_end]
        info["segments"].append(f"0xFF{marker:02X}({seg_len})")

        if marker == 0xDB:  # DQT
            info["quantization_tables"] += 1
        elif marker in {0xC0, 0xC2} and len(payload) >= 6:
            prec, height, width, comps = struct.unpack(">BHHB", payload[:6])
            info["sof"] = {
                "progressive": marker == 0xC2,
                "precision": prec, "width": width, "height": height, "components": comps,
            }
        elif marker == 0xFE:  # COM
            info["comments"].append(_safe_text(payload, 1000))
        elif marker == 0xE1:  # APP1
            if payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
                xmp_raw = payload[len(b"http://ns.adobe.com/xap/1.0/\x00") :]
                info["xmp"].update(parse_xmp(xmp_raw))
        elif marker == 0xEB:  # APP11 (JUMBF / C2PA)
            if b"jumb" in payload[:64] or b"c2pa" in payload.lower():
                info["c2pa_signal"] = True
        elif marker == 0xDA:  # SOS -> C-level find(0xFF) jump scan until unescaped FFD9
            scan = seg_end
            while scan < n - 1:
                ff = data.find(b"\xff", scan)
                if ff == -1 or ff >= n - 1:
                    break
                nxt = data[ff + 1]
                if nxt == 0x00 or (0xD0 <= nxt <= 0xD7):
                    scan = ff + 2
                    continue
                if nxt == 0xFF:
                    scan = ff + 1
                    continue
                if nxt == 0xD9:
                    eoi_end = ff + 2
                    break
                scan = ff + 2
            break
        pos = seg_end

    if eoi_end is not None and eoi_end < n:
        trailing = data[eoi_end:]
        info["trailing_bytes"] = len(trailing)
        t_magic, _ = detect_magic(trailing)
        info["trailing_magic"] = t_magic
        info["trailing_sha256"] = hashlib.sha256(trailing).hexdigest()
        info["trailing_preview"] = _safe_text(trailing, 240)
        info["_trailing_offset"] = eoi_end
    return info


def inspect_pdf(data: bytes) -> dict[str, Any]:
    text = data.decode("latin1", errors="replace")
    meta: dict[str, Any] = {}
    for key in ("Title", "Author", "Subject", "Keywords", "Creator", "Producer", "CreationDate", "ModDate"):
        m = re.search(rf"/{key}\s*\(([^)]{{1,400}})\)", text)
        if m:
            meta[key] = m.group(1).strip()
    uris = sorted(set(re.findall(r"/URI\s*\((https?://[^)\s]{4,300})\)", text)))[:30]
    pages = len(re.findall(r"/Type\s*/Page\b", text))
    xmp_match = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", data, re.DOTALL)
    xmp = parse_xmp(xmp_match.group(0)) if xmp_match else {}
    return {
        "metadata": meta,
        "estimated_pages": pages,
        "embedded_uris": uris,
        "xmp": xmp,
    }


def extract_high_signal_strings(data: bytes, limit: int = 40) -> dict[str, list[str]]:
    text = data.decode("latin1", errors="replace")
    urls = sorted(set(re.findall(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]{8,220}", text)))[:limit]
    iso_dates = sorted(set(re.findall(r"\b20\d{2}[-:/](?:0[1-9]|1[0-2])[-:/](?:0[1-9]|[12]\d|3[01])(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\b", text)))[:limit]
    coords = sorted(set(re.findall(r"(?<![0-9.])[-+]?(?:[1-8]?\d\.\d{4,7})\s*,\s*[-+]?(?:1[0-7]\d\.\d{4,7}|[1-9]?\d\.\d{4,7})(?![0-9.])", text)))[:limit]
    return {"urls": urls, "timestamps": iso_dates, "coordinate_like": coords}


def compute_dhash(image: Any, hash_size: int = 8) -> str:
    from PIL import Image
    gray = image.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return f"{bits:0{hash_size * hash_size // 4}x}"


def compute_ahash(image: Any, hash_size: int = 8) -> str:
    from PIL import Image
    gray = image.convert("L").resize((hash_size, hash_size), Image.Resampling.BILINEAR)
    pixels = list(gray.getdata())
    avg = sum(pixels) / len(pixels)
    bits = 0
    for px in pixels:
        bits = (bits << 1) | (1 if px >= avg else 0)
    return f"{bits:0{hash_size * hash_size // 4}x}"


def hamming_distance_hex(h1: str, h2: str) -> int:
    return bin(int(h1, 16) ^ int(h2, 16)).count("1")


def inspect_image_pillow(data: bytes, extract_dir: Path | None = None) -> dict[str, Any]:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return {"pillow_available": False}

    info: dict[str, Any] = {"pillow_available": True}
    with Image.open(io.BytesIO(data)) as img:
        info["format"] = img.format
        info["mode"] = img.mode
        info["size"] = [img.width, img.height]
        info["aspect_ratio"] = round(img.width / img.height, 4) if img.height else None
        n_frames = getattr(img, "n_frames", 1)
        info["n_frames"] = n_frames

        # Extract EXIF & GPS
        exif_out: dict[str, Any] = {}
        gps_out: dict[str, Any] = {}
        raw_exif = img.getexif()
        if raw_exif:
            for tag_id, label in EXIF_TAGS_OF_INTEREST.items():
                if tag_id in raw_exif:
                    val = raw_exif[tag_id]
                    if isinstance(val, bytes):
                        exif_out[label] = _safe_text(val, 400)
                    else:
                        fval = _safe_float(val) if label in {"FocalLength"} else None
                        exif_out[label] = round(fval, 3) if fval is not None else str(val)[:400]
            try:
                exif_ifd = raw_exif.get_ifd(0x8769)
                for tag_id, label in EXIF_TAGS_OF_INTEREST.items():
                    if tag_id in exif_ifd and label not in exif_out:
                        val = exif_ifd[tag_id]
                        if isinstance(val, bytes):
                            exif_out[label] = _safe_text(val, 400)
                        else:
                            fval = _safe_float(val) if label in {"FocalLength"} else None
                            exif_out[label] = round(fval, 3) if fval is not None else str(val)[:400]
            except Exception:
                pass
            try:
                gps_ifd = raw_exif.get_ifd(0x8825)
                if gps_ifd:
                    raw_gps = {GPS_TAGS.get(k, str(k)): v for k, v in gps_ifd.items()}
                    lat = _dms_to_decimal(raw_gps.get("GPSLatitude"), str(raw_gps.get("GPSLatitudeRef", "N")))
                    lon = _dms_to_decimal(raw_gps.get("GPSLongitude"), str(raw_gps.get("GPSLongitudeRef", "E")))
                    if lat is not None and lon is not None:
                        gps_out["latitude"] = lat
                        gps_out["longitude"] = lon
                        gps_out["osm_url"] = f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=18/{lat}/{lon}"
                    alt = _safe_float(raw_gps.get("GPSAltitude"))
                    if alt is not None:
                        alt_ref = raw_gps.get("GPSAltitudeRef", 0)
                        if alt_ref in (1, b"\x01"):
                            alt = -abs(alt)
                        gps_out["altitude_m"] = round(alt, 2)
                    direction = _safe_float(raw_gps.get("GPSImgDirection"))
                    if direction is not None:
                        gps_out["img_direction_deg"] = round(direction, 2)
                        gps_out["img_direction_ref"] = str(raw_gps.get("GPSImgDirectionRef", ""))
                    if "GPSDateStamp" in raw_gps:
                        gps_out["gps_date"] = str(raw_gps["GPSDateStamp"])
                    if "GPSTimeStamp" in raw_gps and isinstance(raw_gps["GPSTimeStamp"], (tuple, list)):
                        hms = [_safe_float(x) for x in raw_gps["GPSTimeStamp"]]
                        if len(hms) == 3 and all(x is not None for x in hms):
                            gps_out["gps_time_utc"] = f"{int(hms[0]):02d}:{int(hms[1]):02d}:{hms[2]:05.2f}Z"
            except Exception:
                pass
        if exif_out:
            info["exif"] = exif_out
        if gps_out:
            info["gps"] = gps_out

        # Perceptual hash on upright frame 0
        upright = ImageOps.exif_transpose(img)
        info["upright_size"] = [upright.width, upright.height]
        info["perceptual_hashes"] = {
            "dhash64": compute_dhash(upright),
            "ahash64": compute_ahash(upright),
        }

        # Multi-frame report & optional extraction
        if n_frames > 1:
            frames_meta = []
            limit = min(n_frames, MAX_FRAMES)
            if extract_dir is not None:
                extract_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(limit):
                img.seek(idx)
                frame = img.convert("RGBA")
                entry: dict[str, Any] = {
                    "frame_index": idx,
                    "size": [frame.width, frame.height],
                    "duration_ms": img.info.get("duration"),
                    "dhash64": compute_dhash(frame),
                }
                if extract_dir is not None:
                    out_path = extract_dir / f"frame_{idx:03d}.png"
                    frame.save(out_path, format="PNG")
                    entry["extracted_path"] = str(out_path)
                    entry["sha256"] = hashlib.sha256(out_path.read_bytes()).hexdigest()
                frames_meta.append(entry)
            info["frames"] = frames_meta
            if n_frames > limit:
                info["frames_truncated"] = True

    return info


def inspect_file(path: Path, extract_dir: Path | None = None, include_strings: bool = False, max_strings: int = 40) -> dict[str, Any]:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"Not a regular file: {path}")
    size = path.stat().st_size
    if size > MAX_INSPECT_BYTES:
        raise ValueError(f"File exceeds {MAX_INSPECT_BYTES // (1024 * 1024)} MB safety limit")
    data = path.read_bytes()
    magic_type, expected_exts = detect_magic(data)
    ext = path.suffix.lower()
    ext_mismatch = bool(expected_exts and ext and ext not in expected_exts)

    report: dict[str, Any] = {
        "schema_version": 1,
        "inspected_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "file": str(path),
        "size_bytes": size,
        "extension": ext,
        "detected_type": magic_type,
        "extension_mismatch": ext_mismatch,
        "hashes": compute_hashes(data),
        "alerts": [],
    }
    if ext_mismatch:
        report["alerts"].append(f"Extension {ext!r} does not match detected magic type {magic_type!r}")

    trailing_offset = None
    if magic_type == "png":
        png_info = inspect_png(data)
        trailing_offset = png_info.pop("_trailing_offset", None)
        report["png"] = png_info
        if png_info.get("text_metadata"):
            report["alerts"].append(f"PNG contains {len(png_info['text_metadata'])} embedded text/compressed metadata chunk(s)")
        if png_info.get("animated_apng"):
            report["alerts"].append(f"APNG multi-frame container detected ({png_info.get('apng_frames')} frames)")
        if png_info.get("c2pa_signal"):
            report["alerts"].append("C2PA / Content Credentials chunk detected")
        if png_info.get("trailing_bytes", 0) > 0:
            report["alerts"].append(
                f"Appended payload after PNG IEND: {png_info['trailing_bytes']} bytes (magic={png_info['trailing_magic']})"
            )
    elif magic_type == "jpeg":
        jpg_info = inspect_jpeg(data)
        trailing_offset = jpg_info.pop("_trailing_offset", None)
        report["jpeg"] = jpg_info
        if jpg_info.get("comments"):
            report["alerts"].append(f"JPEG contains {len(jpg_info['comments'])} COM comment segment(s)")
        if jpg_info.get("c2pa_signal"):
            report["alerts"].append("C2PA / JUMBF Content Credentials signal detected")
        if jpg_info.get("trailing_bytes", 0) > 0:
            report["alerts"].append(
                f"Appended payload after JPEG EOI: {jpg_info['trailing_bytes']} bytes (magic={jpg_info['trailing_magic']})"
            )
    elif magic_type == "pdf":
        report["pdf"] = inspect_pdf(data)

    if trailing_offset is not None and extract_dir is not None:
        extract_dir.mkdir(parents=True, exist_ok=True)
        trailing = data[trailing_offset:]
        t_magic, _ = detect_magic(trailing)
        suffix = f".{t_magic}" if t_magic != "unknown" else ".bin"
        out_trail = extract_dir / f"trailing_payload{suffix}"
        out_trail.write_bytes(trailing)
        report["extracted_trailing_payload"] = {
            "path": str(out_trail),
            "size_bytes": len(trailing),
            "magic": t_magic,
            "sha256": hashlib.sha256(trailing).hexdigest(),
        }

    if magic_type in {"png", "jpeg", "gif", "webp", "tiff", "bmp"}:
        img_info = inspect_image_pillow(data, extract_dir=extract_dir)
        report["image"] = img_info
        if img_info.get("gps"):
            report["alerts"].append(
                f"Embedded EXIF GPS found: ({img_info['gps'].get('latitude')}, {img_info['gps'].get('longitude')}) — treat as lead and verify against scene"
            )
        if img_info.get("n_frames", 1) > 1:
            report["alerts"].append(f"Multi-frame media ({img_info['n_frames']} frames) — inspect all frames before concluding")

    if include_strings:
        report["carved_signals"] = extract_high_signal_strings(data, limit=max_strings)

    return report


def compare_images(path1: Path, path2: Path) -> dict[str, Any]:
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("Pillow is required for perceptual comparison (install Pillow>=10.4)") from exc

    p1, p2 = path1.resolve(strict=True), path2.resolve(strict=True)
    b1, b2 = p1.read_bytes(), p2.read_bytes()
    h1, h2 = hashlib.sha256(b1).hexdigest(), hashlib.sha256(b2).hexdigest()
    with Image.open(io.BytesIO(b1)) as i1, Image.open(io.BytesIO(b2)) as i2:
        u1, u2 = ImageOps.exif_transpose(i1), ImageOps.exif_transpose(i2)
        d1, d2 = compute_dhash(u1), compute_dhash(u2)
        a1, a2 = compute_ahash(u1), compute_ahash(u2)
        s1, s2 = list(u1.size), list(u2.size)
    d_dist = hamming_distance_hex(d1, d2)
    a_dist = hamming_distance_hex(a1, a2)
    return {
        "schema_version": 1,
        "file_a": {"path": str(p1), "sha256": h1, "size": s1, "dhash64": d1, "ahash64": a1},
        "file_b": {"path": str(p2), "sha256": h2, "size": s2, "dhash64": d2, "ahash64": a2},
        "byte_identical": h1 == h2,
        "dhash_hamming_distance": d_dist,
        "dhash_similarity_pct": round((64 - d_dist) / 64 * 100, 2),
        "ahash_hamming_distance": a_dist,
        "ahash_similarity_pct": round((64 - a_dist) / 64 * 100, 2),
        "interpretation": (
            "Perceptual hash proximity is a triage lead (useful for repost/avatar linkage); "
            "crops, re-encoding, and unrelated dark/uniform images can distort Hamming distance."
        ),
    }


def run_ela(path: Path, out: Path, quality: int = 90, scale: int = 15, grid: int = 4, force: bool = False) -> dict[str, Any]:
    try:
        from PIL import Image, ImageChops, ImageEnhance, ImageOps, ImageStat
    except ImportError as exc:
        raise ValueError("Pillow is required for ELA (install Pillow>=10.4)") from exc

    if not 1 <= quality <= 100:
        raise ValueError("quality must be between 1 and 100")
    if not 1 <= scale <= 100:
        raise ValueError("scale must be between 1 and 100")
    if not 1 <= grid <= 12:
        raise ValueError("grid must be between 1 and 12")

    src = path.resolve(strict=True)
    out = out.resolve()
    sidecar = out.with_suffix(".json")
    if out.suffix.lower() != ".png":
        raise ValueError("--out must have a .png extension")
    if out == src or sidecar == src:
        raise ValueError("Output path must not overwrite source image")
    if not force and (out.exists() or sidecar.exists()):
        raise ValueError(f"Output already exists ({out} or {sidecar}); use --force to overwrite")

    raw_bytes = src.read_bytes()
    src_sha = hashlib.sha256(raw_bytes).hexdigest()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        orig = ImageOps.exif_transpose(img).convert("RGB")
        buf = io.BytesIO()
        orig.save(buf, format="JPEG", quality=quality)
        buf.seek(0)
        with Image.open(buf) as resaved:
            diff = ImageChops.difference(orig, resaved.convert("RGB"))

    extrema = diff.getextrema()
    max_diff = max(hi for _, hi in extrema)
    amplified = ImageEnhance.Brightness(diff).enhance(float(scale))

    # C-level block residual statistics via ImageStat (zero per-pixel Python allocations)
    w, h = diff.size
    gray_diff = diff.convert("L")
    cells = []
    for r in range(grid):
        for c in range(grid):
            x0, x1 = int(c * w / grid), int((c + 1) * w / grid)
            y0, y1 = int(r * h / grid), int((r + 1) * h / grid)
            patch = gray_diff.crop((x0, y0, max(x0 + 1, x1), max(y0 + 1, y1)))
            stat = ImageStat.Stat(patch)
            mean_val = stat.mean[0] if stat.mean else 0.0
            max_val = patch.getextrema()[1]
            label = f"{chr(65 + c)}{r + 1}"
            cells.append({
                "cell": label,
                "box": [x0, y0, x1, y1],
                "mean_residual": round(mean_val, 3),
                "max_residual": int(max_val),
            })
    cells.sort(key=lambda item: (-item["mean_residual"], -item["max_residual"]))

    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ela-", dir=out.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        amplified.save(tmp_path, format="PNG", compress_level=1)
        out_sha = hashlib.sha256(tmp_path.read_bytes()).hexdigest()
        os.replace(tmp_path, out)
    finally:
        tmp_path.unlink(missing_ok=True)

    record = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "operation": "error_level_analysis",
        "source_file": str(src),
        "source_sha256": src_sha,
        "output_file": str(out),
        "output_sha256": out_sha,
        "parameters": {"jpeg_quality": quality, "scale": scale, "grid": grid},
        "global_max_channel_diff": max_diff,
        "top_residual_cells": cells[:5],
        "interpretation": (
            "ELA highlights recompression variance (edges, high-contrast textures, and PNGs naturally show high residuals). "
            "Treat as a forensic lead only; corroborate with provenance and visual geometry."
        ),
    }
    sidecar.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def format_inspect_text(rep: dict[str, Any]) -> str:
    lines = [
        f"File: {rep['file']}",
        f"Type: {rep['detected_type']} (ext={rep['extension'] or 'none'}, size={rep['size_bytes']:,} bytes)",
        f"SHA-256: {rep['hashes']['sha256']}",
    ]
    if rep.get("alerts"):
        lines.append("\nForensic Alerts:")
        for alert in rep["alerts"]:
            lines.append(f"  [!] {alert}")
    img = rep.get("image") or {}
    if img.get("size"):
        lines.append(f"\nImage: {img['size'][0]}x{img['size'][1]} ({img.get('format')}, {img.get('mode')}, frames={img.get('n_frames', 1)})")
    if img.get("perceptual_hashes"):
        ph = img["perceptual_hashes"]
        lines.append(f"Perceptual hashes: dHash={ph['dhash64']} aHash={ph['ahash64']}")
    if img.get("exif"):
        lines.append("\nEXIF:")
        for k, v in img["exif"].items():
            lines.append(f"  {k}: {v}")
    if img.get("gps"):
        lines.append("\nGPS (verify independently):")
        for k, v in img["gps"].items():
            lines.append(f"  {k}: {v}")
    png = rep.get("png") or {}
    if png.get("text_metadata"):
        lines.append("\nPNG Text Metadata:")
        for item in png["text_metadata"]:
            lines.append(f"  [{item['chunk']}] {item['key']}: {item['value'][:200]}")
    jpg = rep.get("jpeg") or {}
    if jpg.get("xmp"):
        lines.append("\nXMP:")
        for k, v in jpg["xmp"].items():
            lines.append(f"  {k}: {v}")
    pdf = rep.get("pdf") or {}
    if pdf.get("metadata"):
        lines.append("\nPDF Metadata:")
        for k, v in pdf["metadata"].items():
            lines.append(f"  {k}: {v}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="deep offline forensic inspection of an image or document")
    p_ins.add_argument("file", type=Path)
    p_ins.add_argument("--extract-dir", type=Path, help="save extracted multi-frames and trailing payloads here")
    p_ins.add_argument("--strings", action="store_true", help="carve URL, timestamp, and coordinate-like strings")
    p_ins.add_argument("--max-strings", type=int, default=40)
    p_ins.add_argument("--json", action="store_true")

    p_cmp = sub.add_parser("compare", help="compare two images via SHA-256 and perceptual hashes (dHash/aHash)")
    p_cmp.add_argument("file_a", type=Path)
    p_cmp.add_argument("file_b", type=Path)
    p_cmp.add_argument("--json", action="store_true")

    p_ela = sub.add_parser("ela", help="generate a deterministic Error Level Analysis heatmap")
    p_ela.add_argument("file", type=Path)
    p_ela.add_argument("--out", type=Path, required=True)
    p_ela.add_argument("--quality", type=int, default=90)
    p_ela.add_argument("--scale", type=int, default=15)
    p_ela.add_argument("--grid", type=int, default=4)
    p_ela.add_argument("--force", action="store_true")
    p_ela.add_argument("--json", action="store_true")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            result = inspect_file(args.file, args.extract_dir, args.strings, args.max_strings)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(format_inspect_text(result))
            return 0
        if args.command == "compare":
            result = compare_images(args.file_a, args.file_b)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "ela":
            result = run_ela(args.file, args.out, args.quality, args.scale, args.grid, args.force)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
    except (ValueError, OSError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
