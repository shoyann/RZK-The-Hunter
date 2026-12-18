#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=10.4"]
# ///
"""Active visual microscope and structured carrier decoder for OSINT evidence.

Performs strictly deterministic, non-destructive visual operations:
- Annotated pixel/cell coordinate grid overlay for exact region targeting
- Native 1:1 crop + Lanczos upscale + deterministic optical/channel transforms
- 4-point projective homography rectification (pure Python + Pillow, no OpenCV required)
- Multi-variant contact sheet for unreadable signage/plaques
- Multi-transform & multi-frame QR/barcode structured carrier sweep

Never invents pixels (no generative upscaling or AI fill); always writes a
SHA-256 provenance sidecar documenting the exact transformation chain.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENHANCE_MODES = (
    "none", "autocontrast", "clahe", "sharpen", "invert",
    "gray", "r", "g", "b", "hsv_s", "hsv_v", "edges", "otsu",
)


def _require_pillow():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps
        return Image, ImageDraw, ImageFilter, ImageFont, ImageOps
    except ImportError as exc:
        raise ValueError(
            "Pillow is required. Run: uv run scripts/visual_ops.py ... (or install Pillow>=10.4)"
        ) from exc


def _check_safe_output(out: Path, inputs: list[Path], force: bool) -> None:
    out_res = out.resolve()
    for inp in inputs:
        if out_res == inp.resolve() or (out_res.exists() and inp.exists() and os.path.samefile(out_res, inp)):
            raise ValueError(f"Output would overwrite an input file: {out}")
    if out_res.exists() and not force:
        raise ValueError(f"Output already exists: {out}; pass --force to replace")


def _atomic_save_png(image: Any, out: Path) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".visual-ops-", dir=out.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        # compress_level=1 is strictly lossless and 3-4x faster on 4K images.
        image.save(tmp_path, format="PNG", compress_level=1)
        digest = hashlib.sha256(tmp_path.read_bytes()).hexdigest()
        os.replace(tmp_path, out)
        return digest
    finally:
        tmp_path.unlink(missing_ok=True)


def _load_upright(path: Path) -> tuple[Any, str, tuple[int, int]]:
    Image, _, _, _, ImageOps = _require_pillow()
    src = path.resolve(strict=True)
    raw = src.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    with Image.open(io.BytesIO(raw)) as img:
        orig_size = img.size
        upright = ImageOps.exif_transpose(img).convert("RGB")
    return upright, digest, orig_size


def _otsu_threshold(gray_img: Any) -> int:
    hist = gray_img.histogram()
    total = sum(hist)
    if total == 0:
        return 128
    sum_all = sum(i * h for i, h in enumerate(hist))
    sum_bg = 0.0
    weight_bg = 0
    best_var = -1.0
    best_t = 128
    for t in range(256):
        weight_bg += hist[t]
        if weight_bg == 0:
            continue
        weight_fg = total - weight_bg
        if weight_fg == 0:
            break
        sum_bg += t * hist[t]
        mean_bg = sum_bg / weight_bg
        mean_fg = (sum_all - sum_bg) / weight_fg
        var_between = weight_bg * weight_fg * (mean_bg - mean_fg) ** 2
        if var_between > best_var:
            best_var = var_between
            best_t = t
    return best_t


def apply_enhance(image: Any, mode: str) -> tuple[Any, str]:
    Image, _, ImageFilter, _, ImageOps = _require_pillow()
    if mode not in ENHANCE_MODES:
        raise ValueError(f"Unknown enhance mode {mode!r}; choose from {', '.join(ENHANCE_MODES)}")
    rgb = image.convert("RGB")
    if mode == "none":
        return rgb, "none"
    if mode == "autocontrast":
        return ImageOps.autocontrast(rgb, cutoff=1), "pillow_autocontrast_cutoff_1"
    if mode == "clahe":
        try:
            import cv2
            import numpy as np
            arr = np.array(rgb)
            lab = cv2.cvtColor(arr, cv2.COLOR_RGB2LAB)
            clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
            lab[:, :, 0] = clahe.apply(lab[:, :, 0])
            out = cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)
            return Image.fromarray(out), "opencv_lab_clahe_3.0_8x8"
        except ImportError:
            return ImageOps.equalize(rgb), "pillow_histogram_equalize_fallback"
    if mode == "sharpen":
        return rgb.filter(ImageFilter.UnsharpMask(radius=2.0, percent=180, threshold=2)), "pillow_unsharp_mask_r2_p180"
    if mode == "invert":
        return ImageOps.invert(rgb), "pillow_invert"
    if mode == "gray":
        return rgb.convert("L").convert("RGB"), "grayscale"
    if mode in {"r", "g", "b"}:
        idx = {"r": 0, "g": 1, "b": 2}[mode]
        ch = rgb.split()[idx]
        return ImageOps.autocontrast(ch, cutoff=1).convert("RGB"), f"channel_{mode}_autocontrast"
    if mode in {"hsv_s", "hsv_v"}:
        hsv = rgb.convert("HSV")
        idx = 1 if mode == "hsv_s" else 2
        ch = hsv.split()[idx]
        return ImageOps.autocontrast(ch, cutoff=1).convert("RGB"), f"{mode}_autocontrast"
    if mode == "edges":
        gray = rgb.convert("L")
        edges = gray.filter(ImageFilter.FIND_EDGES)
        return ImageOps.autocontrast(edges, cutoff=1).convert("RGB"), "pillow_find_edges"
    if mode == "otsu":
        gray = rgb.convert("L")
        thresh = _otsu_threshold(gray)
        bw = gray.point(lambda p: 255 if p > thresh else 0, mode="L")
        return bw.convert("RGB"), f"otsu_threshold_{thresh}"
    return rgb, "none"


def parse_box(
    width: int,
    height: int,
    box_str: str | None = None,
    norm_str: str | None = None,
    cell_str: str | None = None,
    cols: int = 4,
    rows: int = 4,
    pad: float = 0.0,
) -> tuple[int, int, int, int]:
    chosen = sum(x is not None for x in (box_str, norm_str, cell_str))
    if chosen == 0:
        return (0, 0, width, height)
    if chosen > 1:
        raise ValueError("Specify at most one of --box, --norm, or --cell")

    if box_str is not None:
        parts = [float(x.strip()) for x in box_str.split(",")]
        if len(parts) != 4:
            raise ValueError("--box must be X1,Y1,X2,Y2")
        x1, y1, x2, y2 = parts
    elif norm_str is not None:
        parts = [float(x.strip()) for x in norm_str.split(",")]
        if len(parts) != 4:
            raise ValueError("--norm must be X1,Y1,X2,Y2 in [0,1]")
        if any(p < 0 or p > 1 for p in parts):
            raise ValueError("--norm coordinates must be between 0 and 1")
        x1, y1, x2, y2 = parts[0] * width, parts[1] * height, parts[2] * width, parts[3] * height
    else:
        assert cell_str is not None
        m = re.fullmatch(r"([A-Za-z])(\d+)", cell_str.strip())
        if not m:
            raise ValueError(f"Invalid --cell {cell_str!r}; expected e.g. A1, B2")
        col = ord(m.group(1).upper()) - ord("A")
        row = int(m.group(2)) - 1
        if not (0 <= col < cols and 0 <= row < rows):
            raise ValueError(f"Cell {cell_str!r} outside {cols}x{rows} grid")
        x1, x2 = col * width / cols, (col + 1) * width / cols
        y1, y2 = row * height / rows, (row + 1) * height / rows

    if pad > 0:
        pw, ph = (x2 - x1) * pad, (y2 - y1) * pad
        x1 -= pw
        x2 += pw
        y1 -= ph
        y2 += ph

    ix1 = max(0, min(width - 1, int(round(x1))))
    iy1 = max(0, min(height - 1, int(round(y1))))
    ix2 = max(ix1 + 1, min(width, int(round(x2))))
    iy2 = max(iy1 + 1, min(height, int(round(y2))))
    if ix2 <= ix1 or iy2 <= iy1:
        raise ValueError(f"Degenerate crop box: {(ix1, iy1, ix2, iy2)}")
    return (ix1, iy1, ix2, iy2)


def solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Pure-Python Gaussian elimination with partial pivoting (for 8x8 homography)."""
    n = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot_row][col]) < 1e-12:
            raise ValueError("Degenerate quad: corners are collinear or duplicated")
        aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        pivot = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= pivot
        for r in range(n):
            if r != col:
                factor = aug[r][col]
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def find_perspective_coeffs(
    dst_pts: list[tuple[float, float]],
    src_pts: list[tuple[float, float]],
) -> tuple[float, ...]:
    """Compute Pillow Image.Transform.PERSPECTIVE coefficients mapping dst -> src."""
    matrix = []
    rhs = []
    for (dx, dy), (sx, sy) in zip(dst_pts, src_pts):
        matrix.append([dx, dy, 1.0, 0.0, 0.0, 0.0, -sx * dx, -sx * dy])
        rhs.append(sx)
        matrix.append([0.0, 0.0, 0.0, dx, dy, 1.0, -sy * dx, -sy * dy])
        rhs.append(sy)
    return tuple(solve_linear_system(matrix, rhs))


def render_grid(path: Path, out: Path, cols: int = 4, rows: int = 4, force: bool = False) -> dict[str, Any]:
    Image, ImageDraw, _, ImageFont, _ = _require_pillow()
    if not (1 <= cols <= 12 and 1 <= rows <= 12):
        raise ValueError("cols and rows must be between 1 and 12")
    if out.suffix.lower() != ".png":
        raise ValueError("--out must have a .png extension")
    src = path.resolve(strict=True)
    out = out.resolve()
    sidecar = out.with_suffix(".json")
    _check_safe_output(out, [src], force)
    _check_safe_output(sidecar, [src], force)

    img, src_sha, orig_size = _load_upright(src)
    w, h = img.size
    canvas = img.convert("RGBA")
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    line_w = max(1, min(w, h) // 400)
    font = ImageFont.load_default()

    cells: dict[str, list[int]] = {}
    for c in range(1, cols):
        x = int(round(c * w / cols))
        draw.line([(x, 0), (x, h)], fill=(255, 220, 40, 210), width=line_w)
    for r in range(1, rows):
        y = int(round(r * h / rows))
        draw.line([(0, y), (w, y)], fill=(255, 220, 40, 210), width=line_w)

    for r in range(rows):
        for c in range(cols):
            x0, x1 = int(round(c * w / cols)), int(round((c + 1) * w / cols))
            y0, y1 = int(round(r * h / rows)), int(round((r + 1) * h / rows))
            label = f"{chr(65 + c)}{r + 1}"
            cells[label] = [x0, y0, x1, y1]
            coord_text = f"{label} ({x0},{y0})"
            bbox = draw.textbbox((0, 0), coord_text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            pad = 4
            bx, by = x0 + 6, y0 + 6
            draw.rectangle([bx - pad, by - pad, bx + tw + pad, by + th + pad], fill=(15, 20, 28, 195))
            draw.text((bx, by), coord_text, fill=(255, 235, 90, 255), font=font)

    combined = Image.alpha_composite(canvas, overlay).convert("RGB")
    out_sha = _atomic_save_png(combined, out)
    record = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "operation": "coordinate_grid",
        "source_file": str(src),
        "source_sha256": src_sha,
        "original_size": list(orig_size),
        "upright_size": [w, h],
        "grid": {"cols": cols, "rows": rows, "cells": cells},
        "output_file": str(out),
        "output_sha256": out_sha,
    }
    sidecar.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def run_crop(
    path: Path,
    out: Path,
    box_str: str | None = None,
    norm_str: str | None = None,
    cell_str: str | None = None,
    cols: int = 4,
    rows: int = 4,
    pad: float = 0.0,
    upscale: float = 1.0,
    rotate: int = 0,
    mirror: str = "none",
    enhance: str = "none",
    force: bool = False,
) -> dict[str, Any]:
    Image, _, _, _, ImageOps = _require_pillow()
    if out.suffix.lower() != ".png":
        raise ValueError("--out must have a .png extension")
    if not (0.25 <= upscale <= 8.0):
        raise ValueError("--upscale must be between 0.25 and 8.0")
    if rotate not in (0, 90, 180, 270):
        raise ValueError("--rotate must be 0, 90, 180, or 270")
    if mirror not in ("none", "h", "v"):
        raise ValueError("--mirror must be none, h, or v")

    src = path.resolve(strict=True)
    out = out.resolve()
    sidecar = out.with_suffix(".json")
    _check_safe_output(out, [src], force)
    _check_safe_output(sidecar, [src], force)

    img, src_sha, orig_size = _load_upright(src)
    w, h = img.size
    box = parse_box(w, h, box_str, norm_str, cell_str, cols, rows, pad)
    cropped = img.crop(box)

    if rotate:
        cropped = cropped.rotate(-rotate, expand=True)
    if mirror == "h":
        cropped = ImageOps.mirror(cropped)
    elif mirror == "v":
        cropped = ImageOps.flip(cropped)
    if upscale != 1.0:
        nw = max(1, int(round(cropped.width * upscale)))
        nh = max(1, int(round(cropped.height * upscale)))
        if nw * nh > 40_000_000:
            raise ValueError("Upscaled crop exceeds 40 megapixel safety limit")
        cropped = cropped.resize((nw, nh), Image.Resampling.LANCZOS)
    enhanced, enhance_detail = apply_enhance(cropped, enhance)
    out_sha = _atomic_save_png(enhanced, out)

    record = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "operation": "deterministic_crop",
        "source_file": str(src),
        "source_sha256": src_sha,
        "original_size": list(orig_size),
        "upright_size": [w, h],
        "crop_box_px": list(box),
        "crop_box_norm": [round(box[0] / w, 4), round(box[1] / h, 4), round(box[2] / w, 4), round(box[3] / h, 4)],
        "transforms": {
            "rotate_cw_deg": rotate,
            "mirror": mirror,
            "upscale_lanczos": upscale,
            "enhance": enhance_detail,
            "generative_fill": False,
        },
        "output_size": list(enhanced.size),
        "output_file": str(out),
        "output_sha256": out_sha,
    }
    sidecar.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def run_rectify(
    path: Path,
    out: Path,
    quad_str: str,
    width: int | None = None,
    height: int | None = None,
    enhance: str = "none",
    force: bool = False,
) -> dict[str, Any]:
    Image, _, _, _, _ = _require_pillow()
    if out.suffix.lower() != ".png":
        raise ValueError("--out must have a .png extension")
    nums = [float(x.strip()) for x in quad_str.split(",")]
    if len(nums) != 8 or not all(math.isfinite(x) for x in nums):
        raise ValueError("--quad must be 8 finite numbers: X1,Y1,X2,Y2,X3,Y3,X4,Y4 (TL,TR,BR,BL)")
    src_pts = [(nums[0], nums[1]), (nums[2], nums[3]), (nums[4], nums[5]), (nums[6], nums[7])]

    src = path.resolve(strict=True)
    out = out.resolve()
    sidecar = out.with_suffix(".json")
    _check_safe_output(out, [src], force)
    _check_safe_output(sidecar, [src], force)

    img, src_sha, orig_size = _load_upright(src)
    top_w = math.hypot(src_pts[1][0] - src_pts[0][0], src_pts[1][1] - src_pts[0][1])
    bot_w = math.hypot(src_pts[2][0] - src_pts[3][0], src_pts[2][1] - src_pts[3][1])
    left_h = math.hypot(src_pts[3][0] - src_pts[0][0], src_pts[3][1] - src_pts[0][1])
    right_h = math.hypot(src_pts[2][0] - src_pts[1][0], src_pts[2][1] - src_pts[1][1])

    out_w = width or max(16, int(round(max(top_w, bot_w))))
    out_h = height or max(16, int(round(max(left_h, right_h))))
    if out_w < 8 or out_h < 8 or out_w * out_h > 40_000_000:
        raise ValueError("Rectified output dimensions out of safe bounds")

    dst_pts = [(0.0, 0.0), (float(out_w), 0.0), (float(out_w), float(out_h)), (0.0, float(out_h))]
    coeffs = find_perspective_coeffs(dst_pts, src_pts)
    rectified = img.transform((out_w, out_h), Image.Transform.PERSPECTIVE, coeffs, resample=Image.Resampling.BICUBIC)
    enhanced, enhance_detail = apply_enhance(rectified, enhance)
    out_sha = _atomic_save_png(enhanced, out)

    record = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "operation": "perspective_rectification",
        "source_file": str(src),
        "source_sha256": src_sha,
        "original_size": list(orig_size),
        "source_quad_tl_tr_br_bl": [list(p) for p in src_pts],
        "output_size": [out_w, out_h],
        "enhance": enhance_detail,
        "generative_fill": False,
        "output_file": str(out),
        "output_sha256": out_sha,
    }
    sidecar.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def run_variants(
    path: Path,
    out_dir: Path,
    box_str: str | None = None,
    norm_str: str | None = None,
    cell_str: str | None = None,
    cols: int = 4,
    rows: int = 4,
    pad: float = 0.0,
    upscale: float = 2.0,
    contact_sheet: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    Image, ImageDraw, _, ImageFont, ImageOps = _require_pillow()
    src = path.resolve(strict=True)
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    img, src_sha, _ = _load_upright(src)
    w, h = img.size
    box = parse_box(w, h, box_str, norm_str, cell_str, cols, rows, pad)
    base = img.crop(box)
    if upscale != 1.0:
        base = base.resize(
            (max(1, int(round(base.width * upscale))), max(1, int(round(base.height * upscale)))),
            Image.Resampling.LANCZOS,
        )

    modes = ["none", "autocontrast", "clahe", "sharpen", "invert", "r", "g", "b", "hsv_s", "otsu"]
    for mode in modes:
        _check_safe_output(out_dir / f"variant_{mode}.png", [src], force)

    def _build_one(mode: str) -> tuple[str, Any, dict[str, Any]]:
        variant_img, detail = apply_enhance(base, mode)
        dest = out_dir / f"variant_{mode}.png"
        digest = _atomic_save_png(variant_img, dest)
        return mode, variant_img, {"mode": mode, "detail": detail, "path": str(dest), "sha256": digest}

    workers = min(len(modes), os.cpu_count() or 4)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_build_one, modes))

    generated = [meta for _, _, meta in results]
    rendered_panels = [(mode, img_obj) for mode, img_obj, _ in results]

    sheet_path = None
    sheet_sha = None
    if contact_sheet:
        sheet_dest = out_dir / "variants_sheet.png"
        _check_safe_output(sheet_dest, [src], force)
        tile_w, tile_h = 360, 260
        label_h = 26
        grid_cols = 2
        grid_rows = math.ceil(len(rendered_panels) / grid_cols)
        sheet = Image.new("RGB", (grid_cols * tile_w + 30, grid_rows * (tile_h + label_h) + 20), "#151a20")
        draw = ImageDraw.Draw(sheet)
        font = ImageFont.load_default()
        for idx, (label, panel_img) in enumerate(rendered_panels):
            r, c = divmod(idx, grid_cols)
            px = 10 + c * (tile_w + 10)
            py = 10 + r * (tile_h + label_h)
            draw.text((px + 4, py + 4), label, fill="#f5d76e", font=font)
            fitted = ImageOps.contain(panel_img, (tile_w, tile_h - 4), Image.Resampling.LANCZOS)
            ox = px + (tile_w - fitted.width) // 2
            oy = py + label_h + (tile_h - 4 - fitted.height) // 2
            sheet.paste(fitted, (ox, oy))
        sheet_sha = _atomic_save_png(sheet, sheet_dest)
        sheet_path = str(sheet_dest)

    record = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "operation": "forensic_variants",
        "source_file": str(src),
        "source_sha256": src_sha,
        "crop_box_px": list(box),
        "upscale_lanczos": upscale,
        "contact_sheet": {"path": sheet_path, "sha256": sheet_sha} if sheet_path else None,
        "variants": generated,
    }
    (out_dir / "variants_manifest.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def _decode_pil_image(pil_img: Any) -> list[dict[str, str]]:
    """Decode QR/barcodes using available local backends (OpenCV and/or pyzbar)."""
    hits: list[dict[str, str]] = []
    try:
        import cv2
        import numpy as np
        arr = cv2.cvtColor(np.array(pil_img.convert("RGB")), cv2.COLOR_RGB2BGR)
        detector = cv2.QRCodeDetector()
        try:
            ok, decoded_info, _, _ = detector.detectAndDecodeMulti(arr)
            if ok and decoded_info:
                for payload in decoded_info:
                    if payload:
                        hits.append({"decoder": "opencv_qr_multi", "type": "QRCODE", "payload": payload})
        except Exception:
            pass
        if not hits:
            payload, _, _ = detector.detectAndDecode(arr)
            if payload:
                hits.append({"decoder": "opencv_qr", "type": "QRCODE", "payload": payload})
    except ImportError:
        pass

    try:
        from pyzbar.pyzbar import decode as zbar_decode  # type: ignore
        for obj in zbar_decode(pil_img):
            payload = obj.data.decode("utf-8", errors="replace")
            if payload:
                hits.append({"decoder": "pyzbar", "type": obj.type, "payload": payload})
    except ImportError:
        pass
    return hits


def _frame_dhash(image: Any) -> int:
    Image, _, _, _, _ = _require_pillow()
    gray = image.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(gray.getdata())
    bits = 0
    for r in range(8):
        off = r * 9
        for c in range(8):
            bits = (bits << 1) | (1 if px[off + c] > px[off + c + 1] else 0)
    return bits


def _exact_frame_digest(image: Any) -> tuple[tuple[int, int], bytes]:
    """Lossless exact-pixel signature (C-level BLAKE2b); detects even a 1-bit corner pixel change."""
    return image.size, hashlib.blake2b(image.tobytes(), digest_size=16).digest()


def decode_carriers(
    path: Path,
    all_frames: bool = True,
    max_dim: int = 1200,
    out_dir: Path | None = None,
    fast: bool = False,
    dedup: bool = True,
) -> dict[str, Any]:
    Image, _, _, _, ImageOps = _require_pillow()
    from PIL import ImageChops

    src = path.resolve(strict=True)
    raw = src.read_bytes()
    src_sha = hashlib.sha256(raw).hexdigest()

    available_decoders = []
    try:
        import cv2  # noqa: F401
        available_decoders.append("opencv_qr")
    except ImportError:
        pass
    try:
        import pyzbar  # noqa: F401
        available_decoders.append("pyzbar")
    except ImportError:
        pass

    payloads: dict[str, list[dict[str, Any]]] = {}
    frames_checked = 0
    skipped_duplicate_frames = 0
    transforms_tested = 0
    subtle_frame_diffs: list[dict[str, Any]] = []
    # Two-stage lossless dedup buckets: dhash -> list of [frame_idx, exact_digest_or_None, pil_ref_or_None]
    # Normal distinct frames pay only 0.7ms dHash; exact BLAKE2b runs lazily ONLY on dHash collision.
    dhash_buckets: dict[int, list[list[Any]]] = {}
    buffered_pixels = 0
    max_buffered_pixels = 16_000_000  # ~48 MB cap for held RGB refs

    def _evict_refs_if_needed() -> None:
        nonlocal buffered_pixels
        if buffered_pixels <= max_buffered_pixels:
            return
        for bucket in dhash_buckets.values():
            for entry in bucket:
                if entry[2] is not None:
                    if entry[1] is None:
                        entry[1] = _exact_frame_digest(entry[2])
                    buffered_pixels -= entry[2].width * entry[2].height
                    entry[2] = None

    def _run_batch(fidx: int, batch: list[tuple[str, Any]]) -> list[tuple[str, list[dict[str, str]]]]:
        if not available_decoders:
            return [(tname, []) for tname, _ in batch]
        workers = min(len(batch), os.cpu_count() or 4)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [(tname, pool.submit(_decode_pil_image, timg)) for tname, timg in batch]
            return [(tname, fut.result()) for tname, fut in futs]

    with Image.open(io.BytesIO(raw)) as img:
        n_frames = getattr(img, "n_frames", 1)
        frame_indices = list(range(min(n_frames, 64))) if all_frames else [0]
        for fidx in frame_indices:
            if n_frames > 1:
                img.seek(fidx)
            native_frame = ImageOps.exif_transpose(img).convert("RGB")
            localized_diff_crop = None

            if n_frames > 1 and dedup:
                fh = _frame_dhash(native_frame)
                bucket = dhash_buckets.get(fh)
                if bucket is None:
                    dhash_buckets[fh] = [[fidx, None, native_frame]]
                    buffered_pixels += native_frame.width * native_frame.height
                    _evict_refs_if_needed()
                else:
                    # dHash collided -> verify exact lossless pixels before ever skipping a frame!
                    cur_digest = _exact_frame_digest(native_frame)
                    is_exact_dup = False
                    diff_ref_idx = None
                    diff_bbox = None
                    for entry in bucket:
                        if entry[1] is None and entry[2] is not None:
                            entry[1] = _exact_frame_digest(entry[2])
                        if entry[1] == cur_digest:
                            is_exact_dup = True
                            break
                        if diff_bbox is None and entry[2] is not None and entry[2].size == native_frame.size:
                            box = ImageChops.difference(entry[2], native_frame).getbbox()
                            if box is not None:
                                diff_ref_idx = entry[0]
                                diff_bbox = list(box)
                    if is_exact_dup:
                        skipped_duplicate_frames += 1
                        continue
                    # Subtle local difference caught (same coarse dHash, different actual pixels)!
                    bucket.append([fidx, cur_digest, native_frame])
                    buffered_pixels += native_frame.width * native_frame.height
                    _evict_refs_if_needed()
                    if diff_bbox is not None:
                        subtle_frame_diffs.append({
                            "frame": fidx,
                            "compared_to_frame": diff_ref_idx,
                            "changed_bbox_px": diff_bbox,
                        })
                        bw = diff_bbox[2] - diff_bbox[0]
                        bh = diff_bbox[3] - diff_bbox[1]
                        if bw * bh < 0.25 * native_frame.width * native_frame.height:
                            pad = max(16, int(max(bw, bh) * 0.25))
                            x1 = max(0, diff_bbox[0] - pad)
                            y1 = max(0, diff_bbox[1] - pad)
                            x2 = min(native_frame.width, diff_bbox[2] + pad)
                            y2 = min(native_frame.height, diff_bbox[3] + pad)
                            localized_diff_crop = native_frame.crop((x1, y1, x2, y2))

            frame = native_frame
            if max(frame.size) > max_dim:
                frame = ImageOps.contain(frame, (max_dim, max_dim), Image.Resampling.BILINEAR)
            frames_checked += 1

            gray = frame.convert("L")
            otsu_t = _otsu_threshold(gray)
            otsu_img = gray.point(lambda p, t=otsu_t: 255 if p > t else 0).convert("RGB")
            inv_img = ImageOps.invert(frame)

            tier1 = [
                ("original", frame),
                ("invert", inv_img),
                ("mirror_h", ImageOps.mirror(frame)),
                ("otsu", otsu_img),
                ("otsu_invert", ImageOps.invert(otsu_img)),
            ]
            if localized_diff_crop is not None:
                tier1.append(("subtle_diff_native_crop", localized_diff_crop))
                tier1.append(("subtle_diff_native_invert", ImageOps.invert(localized_diff_crop)))

            r, g, b = frame.split()
            tier2 = [
                ("rot90", frame.rotate(-90, expand=True)),
                ("rot180", frame.rotate(-180, expand=True)),
                ("rot270", frame.rotate(-270, expand=True)),
                ("mirror_v", ImageOps.flip(frame)),
                ("invert_mirror_h", ImageOps.mirror(inv_img)),
                ("channel_r", r.convert("RGB")),
                ("channel_g", g.convert("RGB")),
                ("channel_b", b.convert("RGB")),
            ]

            if out_dir is not None:
                out_dir.mkdir(parents=True, exist_ok=True)
                for tname, timg in tier1:
                    if tname in {"original", "invert", "mirror_h", "otsu", "subtle_diff_native_crop"}:
                        timg.save(out_dir / f"frame{fidx:03d}_{tname}.png", format="PNG", compress_level=1)

            batches = [tier1] if fast else [tier1, tier2]
            frame_hit = False
            for batch in batches:
                transforms_tested += len(batch)
                for tname, hits in _run_batch(fidx, batch):
                    for hit in hits:
                        frame_hit = True
                        entry = {"frame": fidx, "transform": tname, "decoder": hit["decoder"], "type": hit["type"]}
                        payloads.setdefault(hit["payload"], []).append(entry)
                if fast and frame_hit:
                    break

    distinct = [
        {
            "payload": payload,
            "hit_count": len(provenance),
            "first_detected": provenance[0],
            "all_detections": provenance,
        }
        for payload, provenance in payloads.items()
    ]
    return {
        "schema_version": 1,
        "source_file": str(src),
        "source_sha256": src_sha,
        "available_decoders": available_decoders,
        "frames_checked": frames_checked,
        "skipped_duplicate_frames": skipped_duplicate_frames,
        "dedup_mode": "exact_lossless" if dedup else "disabled",
        "subtle_frame_diffs": subtle_frame_diffs,
        "transforms_tested": transforms_tested,
        "fast_mode": fast,
        "distinct_payloads": distinct,
        "note": (
            "No local QR/barcode decoder installed (install opencv-python-headless or pyzbar for automatic decode)."
            if not available_decoders
            else "Keep distinct payloads separate until each carrier's role in the source is verified."
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_grid = sub.add_parser("grid", help="render an annotated coordinate grid overlay")
    p_grid.add_argument("file", type=Path)
    p_grid.add_argument("--out", type=Path, required=True)
    p_grid.add_argument("--cols", type=int, default=4)
    p_grid.add_argument("--rows", type=int, default=4)
    p_grid.add_argument("--force", action="store_true")

    p_crop = sub.add_parser("crop", help="extract a native-resolution deterministic crop with optional enhancement")
    p_crop.add_argument("file", type=Path)
    p_crop.add_argument("--out", type=Path, required=True)
    p_crop.add_argument("--box", help="pixel box X1,Y1,X2,Y2")
    p_crop.add_argument("--norm", help="normalized box X1,Y1,X2,Y2 in [0,1]")
    p_crop.add_argument("--cell", help="grid cell label e.g. B2")
    p_crop.add_argument("--cols", type=int, default=4)
    p_crop.add_argument("--rows", type=int, default=4)
    p_crop.add_argument("--pad", type=float, default=0.0, help="fractional padding around selection")
    p_crop.add_argument("--upscale", type=float, default=1.0)
    p_crop.add_argument("--rotate", type=int, default=0, choices=(0, 90, 180, 270))
    p_crop.add_argument("--mirror", default="none", choices=("none", "h", "v"))
    p_crop.add_argument("--enhance", default="none", choices=ENHANCE_MODES)
    p_crop.add_argument("--force", action="store_true")

    p_rect = sub.add_parser("rectify", help="4-point projective homography rectification of angled signs/plaques")
    p_rect.add_argument("file", type=Path)
    p_rect.add_argument("--out", type=Path, required=True)
    p_rect.add_argument("--quad", required=True, help="4 corners clockwise X1,Y1,X2,Y2,X3,Y3,X4,Y4 (TL,TR,BR,BL)")
    p_rect.add_argument("--width", type=int)
    p_rect.add_argument("--height", type=int)
    p_rect.add_argument("--enhance", default="none", choices=ENHANCE_MODES)
    p_rect.add_argument("--force", action="store_true")

    p_var = sub.add_parser("variants", help="generate deterministic optical/channel enhancement variants + contact sheet")
    p_var.add_argument("file", type=Path)
    p_var.add_argument("--out-dir", type=Path, required=True)
    p_var.add_argument("--box")
    p_var.add_argument("--norm")
    p_var.add_argument("--cell")
    p_var.add_argument("--cols", type=int, default=4)
    p_var.add_argument("--rows", type=int, default=4)
    p_var.add_argument("--pad", type=float, default=0.0)
    p_var.add_argument("--upscale", type=float, default=2.0)
    p_var.add_argument("--no-sheet", action="store_true")
    p_var.add_argument("--force", action="store_true")

    p_dec = sub.add_parser("decode-carriers", help="multi-transform and multi-frame structured visual carrier sweep")
    p_dec.add_argument("file", type=Path)
    p_dec.add_argument("--first-frame-only", action="store_true")
    p_dec.add_argument("--max-dim", type=int, default=1200)
    p_dec.add_argument("--out-dir", type=Path)
    p_dec.add_argument("--fast", action="store_true", help="run high-yield 5-transform tier only (faster triage)")
    p_dec.add_argument("--no-dedup", action="store_true", help="disable exact-pixel frame deduplication (process every frame)")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "grid":
            res = render_grid(args.file, args.out, args.cols, args.rows, args.force)
        elif args.command == "crop":
            res = run_crop(
                args.file, args.out, args.box, args.norm, args.cell,
                args.cols, args.rows, args.pad, args.upscale, args.rotate,
                args.mirror, args.enhance, args.force,
            )
        elif args.command == "rectify":
            res = run_rectify(args.file, args.out, args.quad, args.width, args.height, args.enhance, args.force)
        elif args.command == "variants":
            res = run_variants(
                args.file, args.out_dir, args.box, args.norm, args.cell,
                args.cols, args.rows, args.pad, args.upscale, not args.no_sheet, args.force,
            )
        elif args.command == "decode-carriers":
            res = decode_carriers(
                args.file, not args.first_frame_only, args.max_dim, args.out_dir, args.fast, not args.no_dedup
            )
        else:
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
