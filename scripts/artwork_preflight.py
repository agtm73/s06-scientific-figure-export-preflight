#!/usr/bin/env python3
"""Measure real exported artwork files and build an honest preflight report.

Only the Python standard library, Pillow and (when available) NumPy are used.
PDF and EPS are inspected by parsing the actual generated file; no measurement
is copied from the requested configuration.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None  # type: ignore

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def _f(value: Any) -> Optional[float]:
    """Best-effort numeric conversion (handles '85 mm', '600 dpi', rationals)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (tuple, list)) and value:
        return _f(value[0])
    s = str(value).strip().replace("\u00a0", " ")
    if not s:
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(key).lower())


def canon_format(value: Any) -> str:
    s = str(value or "").strip().lower().lstrip(".")
    if s in {"tif", "tiff"} or "tiff" in s or s.startswith("tif"):
        return "TIFF"
    if s in {"pdf"} or "pdf" in s:
        return "PDF"
    if s in {"eps", "epsf", "postscript", "ps"} or "eps" in s or "postscript" in s:
        return "EPS"
    return s.upper() or "UNKNOWN"


def canon_color(value: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    if "cmyk" in s or "processcmyk" in s:
        return "CMYK"
    if "rgba" in s:
        return "RGBA"
    if s.startswith("rgb") or "srgb" in s or "devicergb" in s:
        return "RGB"
    if "gray" in s or "grey" in s or s in {"l", "8bitgray", "devicegray"}:
        return "GRAY"
    if s in {"bw", "1bit", "1", "binary", "mono", "monochrome"} or ("black" in s and "white" in s):
        return "BW"
    if s in {"lab"}:
        return "LAB"
    return s.upper() or "UNKNOWN"


def canon_compression(value: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    if s in {"", "none", "raw", "uncompressed", "nocompression", "off", "no"} or "uncompressed" in s:
        return "NONE"
    if "lzw" in s:
        return "LZW"
    if "deflate" in s or "zip" in s or s in {"flate", "flatedecode", "zlib"}:
        return "DEFLATE"
    if "packbits" in s or s in {"rle"}:
        return "PACKBITS"
    if "jpeg" in s or "jpg" in s or s in {"dct"}:
        return "JPEG"
    if "group4" in s or "ccitt" in s or "fax4" in s:
        return "GROUP4"
    return s.upper() or "UNKNOWN"


def _strip_subset_prefix(name: str) -> str:
    # TrueType subsets look like ABCDEF+DejaVuSans
    return re.sub(r"^[A-Z]{6}\+", "", str(name or "").strip())


def _norm_font_name(name: str) -> str:
    s = _strip_subset_prefix(name)
    try:
        import unicodedata
        s = unicodedata.normalize("NFKC", s)
    except Exception:
        pass
    return re.sub(r"[^a-z0-9]+", "", s.lower())


# ---------------------------------------------------------------------------
# TIFF measurement
# ---------------------------------------------------------------------------

_PIL_COMPRESSION = {
    "raw": "NONE",
    "none": "NONE",
    "tiff_lzw": "LZW",
    "lzw": "LZW",
    "tiff_adobe_deflate": "DEFLATE",
    "tiff_deflate": "DEFLATE",
    "deflate": "DEFLATE",
    "zip": "DEFLATE",
    "packbits": "PACKBITS",
    "tiff_packbits": "PACKBITS",
    "jpeg": "JPEG",
    "tiff_jpeg": "JPEG",
    "group4": "GROUP4",
}


def measure_tiff(path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"format": "TIFF", "readable": False, "errors": []}
    if Image is None:
        out["errors"].append("Pillow is not available")
        return out
    try:
        with Image.open(path) as im:
            im.load()
            out["readable"] = True
            out["format"] = (im.format or "TIFF").upper()
            out["page_count"] = 1
            out["pixel_width"], out["pixel_height"] = int(im.size[0]), int(im.size[1])
            out["color_mode_raw"] = im.mode
            out["bits_per_sample"] = list(im.tag_v2.get(258, ())) if hasattr(im, "tag_v2") else []
            out["samples_per_pixel"] = int(im.tag_v2.get(277, 0)) if hasattr(im, "tag_v2") else 0
            out["photometric"] = im.tag_v2.get(262) if hasattr(im, "tag_v2") else None

            dpi = im.info.get("dpi")
            dx = dy = None
            if isinstance(dpi, (tuple, list)) and len(dpi) >= 2:
                dx, dy = _f(dpi[0]), _f(dpi[1])
            elif dpi is not None:
                dx = dy = _f(dpi)
            if (dx is None or dx <= 0) and hasattr(im, "tag_v2"):
                dx = _f(im.tag_v2.get(282))
                dy = _f(im.tag_v2.get(283))
                unit = int(im.tag_v2.get(296, 2) or 2)
                if dx and unit == 3:  # pixels per cm
                    dx, dy = dx * 2.54, (dy or dx) * 2.54
            out["dpi_x"] = dx
            out["dpi_y"] = dy
            out["dpi"] = min(dx, dy) if dx and dy else (dx or dy)
            if out["dpi"] and out["dpi"] > 0:
                out["width_mm"] = out["pixel_width"] / float(out["dpi"]) * 25.4
                out["height_mm"] = out["pixel_height"] / float(out["dpi"]) * 25.4

            comp_raw = im.info.get("compression")
            comp_tag = im.tag_v2.get(259) if hasattr(im, "tag_v2") else None
            if comp_raw is not None:
                comp = _PIL_COMPRESSION.get(str(comp_raw).lower(), str(comp_raw).upper())
            else:
                comp = {1: "NONE", 5: "LZW", 7: "JPEG", 8: "DEFLATE", 32773: "PACKBITS", 4: "GROUP4"}.get(comp_tag, "UNKNOWN")
            out["compression"] = canon_compression(comp)

            # transparency: alpha channel, extra samples, or palette transparency
            extra = im.tag_v2.get(338) if hasattr(im, "tag_v2") else None
            has_alpha = im.mode in {"RGBA", "LA", "PA"} or bool(extra) or ("transparency" in im.info)
            out["has_alpha"] = bool(has_alpha)
            # Matplotlib writes RGBA even when the background is opaque; use the
            # minimum alpha value to decide whether transparency is actually visible.
            background_transparent = False
            if im.mode in {"RGBA", "LA"}:
                try:
                    if np is not None:
                        arr = np.asarray(im)
                        background_transparent = bool(arr[..., -1].min() < 250)
                    else:
                        alpha = im.getchannel("A")
                        background_transparent = alpha.getextrema()[0] < 250
                except Exception:
                    background_transparent = bool(has_alpha)
            elif "transparency" in im.info:
                background_transparent = True
            out["background_transparent"] = bool(background_transparent)

            if im.mode == "CMYK":
                out["color_mode"] = "CMYK"
            elif im.mode in {"RGB", "RGBA"}:
                out["color_mode"] = "RGB"
            elif im.mode in {"L", "LA", "I;16"}:
                out["color_mode"] = "GRAY"
            elif im.mode == "1":
                out["color_mode"] = "BW"
            elif im.mode == "P":
                out["color_mode"] = "RGB"
            else:
                out["color_mode"] = canon_color(im.mode)
            out["color_mode_measured"] = "RGBA" if (out["color_mode"] == "RGB" and has_alpha) else out["color_mode"]
    except Exception as exc:  # pragma: no cover
        out["errors"].append(f"{type(exc).__name__}: {exc}")
    return out


# ---------------------------------------------------------------------------
# PDF measurement
# ---------------------------------------------------------------------------

def _pdf_streams(raw: bytes) -> List[Dict[str, Any]]:
    """Return PDF stream objects with object number, header dict and raw data."""
    streams: List[Dict[str, Any]] = []
    # Resolve indirect /Length references (Matplotlib writes /Length 12 0 R).
    int_objects: Dict[int, int] = {}
    for im in re.finditer(rb"(?<![\w])(\d+)\s+0\s+obj\s*(\d+)\s*endobj", raw):
        try:
            int_objects[int(im.group(1))] = int(im.group(2))
        except Exception:
            pass
    for m in re.finditer(rb"(?<![\w])(\d+)\s+(\d+)\s+obj\b", raw):
        num = int(m.group(1))
        obj_start = m.end()
        # locate 'stream' before the next 'endobj'
        endobj = raw.find(b"endobj", obj_start)
        stream_pos = raw.find(b"stream", obj_start, endobj if endobj != -1 else len(raw))
        if stream_pos == -1:
            continue
        header = raw[obj_start:stream_pos]
        p = stream_pos + 6
        if raw[p:p + 2] == b"\r\n":
            p += 2
        elif raw[p:p + 1] in (b"\n", b"\r"):
            p += 1
        # use /Length when it is a direct integer or an indirect integer object
        length = None
        lm_ind = re.search(rb"/Length\s+(\d+)\s+0\s+R", header)
        if lm_ind:
            length = int_objects.get(int(lm_ind.group(1)))
        if length is None:
            lm = re.search(rb"/Length\s+(\d+)(?!\s+\d+\s+R)", header)
            if lm:
                try:
                    length = int(lm.group(1))
                except Exception:
                    length = None
        if length is not None and length >= 0 and p + length <= len(raw):
            data = raw[p:p + length]
            endstream = raw.find(b"endstream", p + length)
            if endstream == -1:
                endstream = raw.find(b"endstream", p)
        else:
            endstream = raw.find(b"endstream", p)
            data = raw[p:endstream] if endstream != -1 else b""
        if endstream == -1:
            continue
        # trim only line endings immediately before endstream
        data = re.sub(rb"(?:\r\n|\n|\r)$", b"", data)
        streams.append({"num": num, "header": header, "data": data})
    return streams


def _decode_pdf_stream(header: bytes, data: bytes) -> Optional[bytes]:
    if b"/FlateDecode" in header:
        for candidate in (data, data.strip(), data + b"\n"):
            try:
                return zlib.decompress(candidate)
            except Exception:
                pass
        return None
    if b"/Filter" in header:
        # ASCIIHex / ASCII85 support is intentionally conservative; report unknown.
        return None
    return data


def _pdf_content_streams(raw: bytes) -> List[bytes]:
    """Return decoded page content streams referenced by /Contents."""
    refs: List[int] = []
    for m in re.finditer(rb"/Contents\s*(?:\[([^\]]*)\]|(\d+)\s+0\s+R)", raw, re.S):
        if m.group(1) is not None:
            refs.extend(int(x) for x in re.findall(rb"(\d+)\s+0\s+R", m.group(1)))
        elif m.group(2) is not None:
            refs.append(int(m.group(2)))
    all_streams = _pdf_streams(raw)
    by_num = {s["num"]: s for s in all_streams}
    contents: List[bytes] = []
    for r in refs:
        s = by_num.get(r)
        if s is not None:
            dec = _decode_pdf_stream(s["header"], s["data"])
            if dec is not None:
                contents.append(dec)
    if not contents:
        # fallback: decode streams that are not images/fonts and look like page content
        for s in all_streams:
            h = s["header"]
            if b"/Subtype /Image" in h or b"/Length1" in h or b"/FontFile" in h:
                continue
            dec = _decode_pdf_stream(h, s["data"])
            if dec is not None and (b" Tj" in dec or b" TJ" in dec or b" m\n" in dec or b" re\n" in dec):
                contents.append(dec)
    return contents


def measure_pdf(path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"format": "PDF", "readable": False, "errors": []}
    try:
        raw = path.read_bytes()
    except Exception as exc:
        out["errors"].append(f"{type(exc).__name__}: {exc}")
        return out

    out["readable"] = raw.startswith(b"%PDF-")
    out["pdf_header"] = raw[:8].decode("latin-1", "replace")
    out["file_size_bytes"] = len(raw)
    out["page_count"] = len(re.findall(rb"/Type\s*/Page\b", raw))

    # MediaBox: prefer the first page box; fall back to CropBox/MediaBox arrays
    box = None
    m = re.search(rb"/MediaBox\s*\[\s*([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s*\]", raw)
    if m:
        try:
            x0, y0, x1, y1 = [float(v) for v in m.groups()]
            box = (x0, y0, x1, y1)
        except Exception:
            box = None
    if box:
        out["width_pt"] = box[2] - box[0]
        out["height_pt"] = box[3] - box[1]
        out["width_mm"] = out["width_pt"] * 25.4 / 72.0
        out["height_mm"] = out["height_pt"] * 25.4 / 72.0
        out["mediabox_pt"] = list(box)

    # Fonts
    base_fonts = [x.decode("latin-1", "replace") for x in re.findall(rb"/BaseFont\s*/([^\s/<>\[\]()]+)", raw)]
    font_names_raw = [x.decode("latin-1", "replace") for x in re.findall(rb"/FontName\s*/([^\s/<>\[\]()]+)", raw)]
    all_font_names = []
    for n in base_fonts + font_names_raw:
        n = re.sub(r"#([0-9A-Fa-f]{2})", lambda mm: chr(int(mm.group(1), 16)), n)
        n = _strip_subset_prefix(n)
        if n and n not in all_font_names and not re.fullmatch(r"F\d+", n):
            all_font_names.append(n)
    out["font_names"] = all_font_names
    out["font_types"] = sorted(set(x.decode("latin-1") for x in re.findall(rb"/Subtype\s*/(Type0|Type1|Type3|TrueType|CIDFontType0|CIDFontType2)\b", raw)))
    font_objects = len(re.findall(rb"/Type\s*/Font\b", raw))
    font_files = len(re.findall(rb"/FontFile[123]?\b", raw))
    type3 = len(re.findall(rb"/Subtype\s*/Type3\b", raw))
    out["font_object_count"] = font_objects
    out["font_file_count"] = font_files
    out["type3_font_count"] = type3
    if font_objects == 0:
        out["font_embedded"] = True  # no live text/font objects (text may be paths)
        out["font_embedded_note"] = "no font objects (text may be outlined or absent)"
    else:
        out["font_embedded"] = bool(font_files > 0 or type3 > 0)
        out["font_embedded_note"] = f"{font_files} FontFile streams, {type3} Type3 fonts, {font_objects} font objects"

    # transparency / alpha
    # Only semi-transparent states count (0.001 < v < 0.999): a fully
    # transparent (/CA 0, e.g. from edgecolor="none") paints nothing, and
    # fully opaque (/ca 1) is fine; neither violates a "no transparency" rule.
    alpha_values: List[float] = []
    for pat in (rb"/ca\s+([-+0-9.eE]+)", rb"/CA\s+([-+0-9.eE]+)"):
        for v in re.findall(pat, raw):
            fv = _f(v)
            if fv is not None:
                alpha_values.append(fv)
    has_alpha = any(0.001 < v < 0.999 for v in alpha_values)
    out["has_alpha_objects"] = bool(has_alpha)
    out["alpha_values"] = sorted(set(round(v, 4) for v in alpha_values))[:12]
    out["has_smask"] = bool(re.search(rb"/SMask\s*(?:<<|/)", raw) and not re.search(rb"/SMask\s*/None", raw))

    # images and content streams
    out["image_count"] = len(re.findall(rb"/Subtype\s*/Image\b", raw))
    # effective dpi of embedded bitmaps: pixel dims from XObject headers,
    # displayed size from the cm matrix preceding each /ImN Do
    try:
        raw_t = raw.decode("latin-1", "replace")
        xobj_map = {mm.group(1): mm.group(2) for mm in re.finditer(r"/([A-Za-z][A-Za-z0-9]*)\s+(\d+)\s+0\s+R", raw_t)}
        dims_by_obj: Dict[str, Tuple[int, int]] = {}
        # parse each object chunk individually; a single cross-file regex can
        # start at an earlier object and assign the dims to the wrong number
        for mm in re.finditer(r"(\d+)\s+0\s+obj\b", raw_t):
            start = mm.end()
            end = raw_t.find("endobj", start)
            chunk = raw_t[start:end if end != -1 else start + 4096]
            header = chunk.split("stream", 1)[0]
            if not re.search(r"/Subtype\s*/Image", header):
                continue
            wm = re.search(r"/Width\s+(\d+)", header)
            hm = re.search(r"/Height\s+(\d+)", header)
            if wm and hm:
                dims_by_obj[mm.group(1)] = (int(wm.group(1)), int(hm.group(1)))
        effs: List[Dict[str, Any]] = []
        cm_do = re.compile(r"([-+0-9.eE]+)\s+[-+0-9.eE]+\s+[-+0-9.eE]+\s+([-+0-9.eE]+)\s+[-+0-9.eE]+\s+[-+0-9.eE]+\s+cm\s*/([A-Za-z][A-Za-z0-9]*)\s+Do")
        for cs in _pdf_content_streams(raw):
            for mm in cm_do.finditer(cs.decode("latin-1", "replace")):
                a, d, name = float(mm.group(1)), float(mm.group(2)), mm.group(3)
                dims = dims_by_obj.get(xobj_map.get(name, ""))
                if dims and abs(a) > 1e-9 and abs(d) > 1e-9:
                    effs.append({"name": name,
                                 "dpi_x": round(dims[0] * 72.0 / abs(a), 1),
                                 "dpi_y": round(dims[1] * 72.0 / abs(d), 1)})
        out["image_effective_dpi"] = effs
        if effs:
            out["min_image_effective_dpi"] = min(min(e["dpi_x"], e["dpi_y"]) for e in effs)
    except Exception:
        pass
    try:
        out["rgb_image_count"] = sum(
            1 for s in _pdf_streams(raw)
            if b"/Subtype /Image" in s["header"] and b"/DeviceRGB" in s["header"] and b"/DeviceCMYK" not in s["header"]
        )
    except Exception:
        out["rgb_image_count"] = 0
    contents = _pdf_content_streams(raw)
    out["content_stream_count"] = len(contents)
    text = b"\n".join(contents).decode("latin-1", "replace")
    out["content_text_preview"] = text[:600]
    # Strip parenthesised PDF strings so letters inside labels are not mistaken for operators.
    code_text = re.sub(r"\((?:\\.|[^\\()])*\)", " ", text)

    # background transparency: a full-page white fill at the start means opaque
    head = code_text[:1200]
    opaque_white = bool(re.search(r"(?s)(?:1\s+g|1\s+1\s+1\s+rg|0\s+0\s+0\s+0\s+k).{0,320}?\n\s*h\s*\n\s*f\s*(?:\n|$)", head)) or \
                   bool(re.search(r"(?s)(?:1\s+g|1\s+1\s+1\s+rg|0\s+0\s+0\s+0\s+k).{0,320}?\n\s*f\s*(?:\n|$)", head))
    out["background_transparent"] = not opaque_white if contents else None

    # line widths actually used by stroking operators (state resets before text do not count)
    token_re = re.compile(r"(?<![\w.\-])([0-9]*\.?[0-9]+)\s+w(?![A-Za-z])|(?<![\w.])(?:S|s|B|b|B\*|b\*)(?![A-Za-z])")
    cur_width = 1.0
    stroke_widths: List[float] = []
    for tm in token_re.finditer(code_text):
        if tm.group(1) is not None:
            try:
                cur_width = float(tm.group(1))
            except Exception:
                pass
        else:
            if cur_width > 0:
                stroke_widths.append(cur_width)
    widths = [w for w in stroke_widths if w > 0]
    out["line_width_min_pt"] = min(widths) if widths else None
    out["line_width_max_pt"] = max(widths) if widths else None
    out["line_width_values_pt"] = sorted(set(round(w, 4) for w in widths))[:20]
    out["stroke_operator_count"] = len(stroke_widths)

    # vector / image operators
    ops = {
        "moveto": len(re.findall(r"(?<![\w.])m(?![A-Za-z])", code_text)),
        "lineto": len(re.findall(r"(?<![\w.])l(?![A-Za-z])", code_text)),
        "curveto": len(re.findall(r"(?<![\w.])c(?![A-Za-z])", code_text)),
        "rectangle": len(re.findall(r"(?<![\w.])re(?![A-Za-z])", code_text)),
        "stroke": len(re.findall(r"(?<![\w.])[Ss](?![A-Za-z])", code_text)),
        "fill": len(re.findall(r"(?<![\w.])(?:f|f\*|F)(?![A-Za-z])", code_text)),
        "image_do": len(re.findall(r"(?<![\w.])Do(?![A-Za-z])", code_text)),
    }
    out["vector_operator_counts"] = ops
    out["vector_path_count"] = ops["moveto"] + ops["lineto"] + ops["curveto"] + ops["rectangle"]
    out["vector_elements_present"] = bool(out["vector_path_count"] > 0)

    # text operators and colors
    out["text_show_operator_count"] = len(re.findall(r"(?<![\w.])(?:Tj|TJ)(?![A-Za-z])", text))
    tf_sizes = [float(x) for x in re.findall(r"(?<![\w.\-])([0-9]*\.?[0-9]+)\s+Tf(?![A-Za-z])", code_text)]
    tf_sizes = [x for x in tf_sizes if x > 0]
    out["font_size_min_pt"] = min(tf_sizes) if tf_sizes else None
    rgb_ops = len(re.findall(r"(?<![\w.\-])(?:[-+]?\d*\.?\d+\s+){3}(?:rg|RG)(?![A-Za-z])", code_text))
    cmyk_ops = len(re.findall(r"(?<![\w.\-])(?:[-+]?\d*\.?\d+\s+){4}(?:k|K)(?![A-Za-z])", code_text))
    gray_ops = len(re.findall(r"(?<![\w.\-])[-+]?\d*\.?\d+\s+(?:g|G)(?![A-Za-z])", code_text))
    out["rgb_operator_count"] = rgb_ops
    out["cmyk_operator_count"] = cmyk_ops
    out["gray_operator_count"] = gray_ops
    if rgb_ops and cmyk_ops:
        mode = "MIXED"
    elif cmyk_ops:
        mode = "MIXED" if out.get("rgb_image_count", 0) > 0 else "CMYK"
    elif rgb_ops:
        mode = "RGB"
    elif gray_ops:
        mode = "MIXED" if out.get("rgb_image_count", 0) > 0 and (b"/DeviceCMYK" in raw) else "GRAY"
    else:
        if b"/DeviceCMYK" in raw and out.get("rgb_image_count", 0) == 0:
            mode = "CMYK"
        elif b"/DeviceCMYK" in raw and out.get("rgb_image_count", 0) > 0:
            mode = "MIXED"
        elif b"/DeviceRGB" in raw:
            mode = "RGB"
        elif b"/DeviceGray" in raw:
            mode = "GRAY"
        else:
            mode = "UNKNOWN"
    out["color_mode"] = mode
    out["color_mode_measured"] = mode
    out["device_colorspaces"] = {
        "DeviceRGB": raw.count(b"/DeviceRGB"),
        "DeviceCMYK": raw.count(b"/DeviceCMYK"),
        "DeviceGray": raw.count(b"/DeviceGray"),
    }

    # compression / filters
    filters = [x.decode("latin-1") for x in re.findall(rb"/Filter\s*/([A-Za-z0-9]+)", raw)]
    out["filters"] = sorted(set(filters))
    if "FlateDecode" in filters:
        out["compression"] = "DEFLATE"
    elif filters:
        out["compression"] = ",".join(sorted(set(filters))).upper()
    else:
        out["compression"] = "NONE"

    out["catalog_ok"] = bool(re.search(rb"/Root\s+\d+\s+\d+\s+R", raw))
    out["trailer_ok"] = b"trailer" in raw
    out["startxref_ok"] = b"startxref" in raw
    out["render_ok_structural"] = bool(out["readable"] and out["page_count"] >= 1 and out["content_stream_count"] >= 1)
    return out


# ---------------------------------------------------------------------------
# EPS measurement
# ---------------------------------------------------------------------------

def measure_eps(path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"format": "EPS", "readable": False, "errors": []}
    try:
        raw = path.read_bytes()
    except Exception as exc:
        out["errors"].append(f"{type(exc).__name__}: {exc}")
        return out
    text = raw.decode("latin-1", "replace")
    out["readable"] = text.startswith("%!PS-Adobe")
    out["file_size_bytes"] = len(raw)
    out["eps_header"] = text.splitlines()[0] if text.splitlines() else ""

    # BoundingBox (use HiRes when present)
    def _bbox(pat: str) -> Optional[Tuple[float, float, float, float]]:
        m = re.search(pat, text, re.M)
        if not m:
            return None
        try:
            vals = [float(v) for v in m.groups()]
            if len(vals) == 4:
                return vals[0], vals[1], vals[2], vals[3]
        except Exception:
            return None
        return None

    bb = _bbox(r"^%%HiResBoundingBox:\s*([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)")
    if bb is None:
        bb = _bbox(r"^%%BoundingBox:\s*([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)")
    if bb:
        out["bounding_box_pt"] = list(bb)
        out["width_pt"] = bb[2] - bb[0]
        out["height_pt"] = bb[3] - bb[1]
        out["width_mm"] = out["width_pt"] * 25.4 / 72.0
        out["height_mm"] = out["height_pt"] * 25.4 / 72.0

    # fonts
    full_names = re.findall(r"/FullName\s*\(([^)]*)\)", text)
    family_names = re.findall(r"/FamilyName\s*\(([^)]*)\)", text)
    font_names = []
    for n in full_names + family_names:
        n = n.strip()
        if n and n not in font_names:
            font_names.append(n)
    out["font_names"] = font_names
    out["truetype_font_blocks"] = text.count("%%!PS-TrueTypeFont")
    out["fonttype42_blocks"] = len(re.findall(r"/FontType\s+42\b", text))
    out["fonttype3_blocks"] = len(re.findall(r"/FontType\s+3\b", text))
    out["fonttype1_blocks"] = len(re.findall(r"/FontType\s+1\b", text))
    out["font_embedded"] = bool(out["truetype_font_blocks"] > 0 or out["fonttype42_blocks"] > 0 or out["fonttype3_blocks"] > 0)
    out["font_embedded_note"] = (
        f"{out['truetype_font_blocks']} TrueType font blocks, "
        f"{out['fonttype42_blocks']} /FontType 42, {out['fonttype3_blocks']} /FontType 3"
    )

    # transparency: PostScript transparency extensions (rarely emitted by matplotlib)
    out["has_alpha_objects"] = bool(re.search(r"(?:setopacityalpha|setshapealpha|\.setopacityalpha)\s+([0-9.]+)", text))
    out["background_transparent"] = bool(out["has_alpha_objects"] and re.search(r"setopacityalpha\s+0(?:\.0+)?\b", text))

    # extractable text: (string) show operators, or glyphshow (matplotlib's
    # Type42 path keeps glyph references that extractors map back to text)
    out["text_show_operator_count"] = len(re.findall(r"\((?:\\.|[^\\()])*\)\s*(?:show|ashow)", text)) + \
        len(re.findall(r"glyphshow", text))

    # line widths
    widths = [float(x) for x in re.findall(r"(?<![\w.\-])([0-9]*\.?[0-9]+)\s+setlinewidth", text)]
    widths = [w for w in widths if w > 0]
    out["line_width_min_pt"] = min(widths) if widths else None
    out["line_width_max_pt"] = max(widths) if widths else None
    out["line_width_values_pt"] = sorted(set(round(w, 4) for w in widths))[:20]

    # vector / images
    out["vector_operator_counts"] = {
        "moveto": len(re.findall(r"(?<![\w.])m(?![A-Za-z])", text)),
        "lineto": len(re.findall(r"(?<![\w.])l(?![A-Za-z])", text)),
        "curveto": len(re.findall(r"(?<![\w.])c(?![A-Za-z])", text)),
        "stroke": text.count("stroke"),
        "fill": text.count("fill"),
        "image": len(re.findall(r"(?<![\w])colorimage\b", text)) + len(re.findall(r"(?<![\w])image\b", text)),
    }
    out["vector_path_count"] = sum(out["vector_operator_counts"][k] for k in ("moveto", "lineto", "curveto"))
    out["vector_elements_present"] = bool(out["vector_path_count"] > 0)
    out["image_count"] = out["vector_operator_counts"]["image"]

    # colors
    rgb = text.count("setrgbcolor")
    cmyk = text.count("setcmykcolor")
    gray = text.count("setgray")
    out["rgb_operator_count"] = rgb
    out["cmyk_operator_count"] = cmyk
    out["gray_operator_count"] = gray
    if rgb and cmyk:
        mode = "MIXED"
    elif cmyk:
        mode = "MIXED" if out.get("image_count", 0) > 0 else "CMYK"
    elif rgb:
        mode = "RGB"
    elif gray:
        mode = "GRAY"
    else:
        mode = "UNKNOWN"
    out["color_mode"] = mode
    out["color_mode_measured"] = mode
    out["compression"] = "NONE"
    out["page_count"] = 1
    out["render_ok_structural"] = bool(out["readable"] and (out["width_pt"] > 0 if "width_pt" in out else True))
    return out


# ---------------------------------------------------------------------------
# Optional external render check
# ---------------------------------------------------------------------------

def try_render_preview(path: Path, fmt: str, out_dir: Path) -> Dict[str, Any]:
    """Render a real preview when a local external renderer is available.

    Returns a normalised dict; never claims success when the tool is absent.
    """
    info: Dict[str, Any] = {"attempted": False, "ok": None, "method": None, "preview_path": None, "note": None}
    fmt = canon_format(fmt)
    pdftoppm = shutil.which("pdftoppm")
    if fmt == "PDF" and pdftoppm:
        info["attempted"] = True
        info["method"] = "pdftoppm"
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".render_", suffix=".png", dir=str(out_dir))
            os.close(fd)
            os.unlink(tmp_name)
            base = str(Path(tmp_name).with_suffix(""))
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", "96", "-singlefile", str(path), base],
                capture_output=True, text=True, timeout=60,
            )
            png = Path(base + ".png")
            if proc.returncode == 0 and png.exists() and png.stat().st_size > 0:
                info["ok"] = True
                info["preview_path"] = str(png)
                info["note"] = "rendered with pdftoppm"
            else:
                info["ok"] = False
                info["note"] = (proc.stderr or proc.stdout or "pdftoppm failed")[:300]
                try:
                    if png.exists():
                        png.unlink()
                except Exception:
                    pass
        except Exception as exc:
            info["ok"] = False
            info["note"] = f"{type(exc).__name__}: {exc}"
    elif fmt == "TIFF" and Image is not None:
        info["attempted"] = True
        info["method"] = "Pillow"
        try:
            with Image.open(path) as im:
                im.verify()
            info["ok"] = True
            info["note"] = "Pillow verify() succeeded"
        except Exception as exc:
            info["ok"] = False
            info["note"] = f"{type(exc).__name__}: {exc}"
    else:
        info["ok"] = None
        info["note"] = "no external renderer available for this format"
    return info


# ---------------------------------------------------------------------------
# Evaluation against normalised requirements
# ---------------------------------------------------------------------------

def _check(required: Any, measured: Any, passed: bool, **extra: Any) -> Dict[str, Any]:
    d: Dict[str, Any] = {"required": required, "measured": measured, "pass": bool(passed)}
    d.update(extra)
    return d


def _sniff_format(path: Path) -> Optional[str]:
    """Detect the real container type from magic bytes (never from the spec)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except Exception:
        return None
    if head.startswith(b"%PDF-"):
        return "PDF"
    if head.startswith(b"%!PS"):
        return "EPS"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "TIFF"
    return "UNKNOWN"


def build_preflight(path: Path, spec: Dict[str, Any], source_checks: Optional[Dict[str, Any]] = None,
                    render_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Measure *path* and evaluate every requirement in *spec*.

    spec keys are the normalised keys produced by export_artwork.normalise_spec.
    """
    fmt = canon_format(spec.get("format") or path.suffix.lstrip("."))
    if fmt == "TIFF":
        m = measure_tiff(path)
    elif fmt == "PDF":
        m = measure_pdf(path)
    elif fmt == "EPS":
        m = measure_eps(path)
    else:
        m = {"format": fmt, "readable": False, "errors": [f"unsupported format {fmt}"]}
    measured_format = _sniff_format(path) or m.get("format")
    m["file_path"] = str(path)
    m["file_name"] = path.name
    m["format"] = fmt
    m["measured_format"] = measured_format
    try:
        m["file_size_bytes"] = path.stat().st_size
    except Exception:
        m["file_size_bytes"] = None

    checks: Dict[str, Dict[str, Any]] = {}

    # 1. readable / renderable
    readable = bool(m.get("readable")) and not m.get("errors")
    checks["file_readable"] = _check(True, readable, readable, method="structural parse")
    render_ok = m.get("render_ok_structural")
    if render_info and render_info.get("attempted"):
        render_ok = bool(render_info.get("ok"))
    if render_ok is not None:
        checks["render_ok"] = _check(True, bool(render_ok), bool(render_ok),
                                     method=(render_info or {}).get("method") or "structural parse")

    # 2. file name / format
    req_name = spec.get("file_name")
    if req_name:
        checks["file_name"] = _check(req_name, path.name, path.name == req_name)
    checks["format"] = _check(fmt, measured_format, measured_format == fmt)

    # 3. physical size
    for dim in ("width_mm", "height_mm"):
        req = spec.get(dim)
        if req is not None:
            meas = m.get(dim)
            tol = spec.get("size_tolerance_mm")
            if tol is None:
                tol = max(0.15, 0.002 * float(req))
            passed = meas is not None and abs(float(meas) - float(req)) <= float(tol)
            checks[dim] = _check(round(float(req), 4), None if meas is None else round(float(meas), 4), passed,
                                 tolerance_mm=round(float(tol), 4))

    # 4. resolution
    if spec.get("dpi") is not None:
        req_dpi = float(spec["dpi"])
        if fmt == "TIFF":
            meas = m.get("dpi")
            passed = meas is not None and abs(float(meas) - req_dpi) <= max(0.5, req_dpi * 0.002)
            checks["dpi"] = _check(req_dpi, None if meas is None else round(float(meas), 3), passed)
        else:
            # vector formats: DPI applies to raster elements only. Record honestly.
            checks["dpi"] = _check(req_dpi, None, True, applicable=False,
                                   note="vector format: page geometry is resolution-independent; export used this dpi for any rasterized artists")

    # 5. color mode
    if spec.get("color_mode"):
        req_cm = canon_color(spec["color_mode"])
        meas_cm = m.get("color_mode_measured") or m.get("color_mode")
        base = {"RGBA": "RGB", "LA": "GRAY"}.get(str(meas_cm).upper(), str(meas_cm).upper())
        passed = False
        if req_cm == base:
            passed = True
        elif req_cm == "RGBA":
            passed = bool(m.get("has_alpha") or m.get("has_alpha_objects"))
        elif req_cm == "RGB" and base == "GRAY":
            passed = True  # achromatic figure is representable in RGB
        elif req_cm == "GRAY" and base in {"GRAY", "BW"}:
            passed = True
        elif req_cm == "BW" and base in {"BW", "GRAY"}:
            passed = True
        checks["color_mode"] = _check(req_cm, meas_cm, passed)

    # 6. compression
    if spec.get("compression") is not None:
        req_c = canon_compression(spec["compression"])
        meas_c = canon_compression(m.get("compression"))
        # PDF: a single Stream filter is enough; if requirement says NONE and file has Flate, fail honestly.
        passed = (req_c == meas_c)
        checks["compression"] = _check(req_c, meas_c, passed)

    # 7. fonts
    if spec.get("font_family"):
        req_font = str(spec["font_family"])
        if fmt == "TIFF":
            checks["font_family"] = _check(req_font, None, True, applicable=False,
                                           note="raster format: fonts are not stored as text/font objects; source font family is in source_checks")
        else:
            names = m.get("font_names") or []
            req_norm = _norm_font_name(req_font)
            aliases = {
                "arial": {"arial", "arialmt", "arialbold", "arialboldmt", "arialitalic", "arialitalicmt", "arialbolditalicmt"},
                "helvetica": {"helvetica", "helveticaoblique", "helveticabold", "helveticaboldoblique"},
                "timesnewroman": {"timesnewroman", "timesnewromanpsmt", "timesnewromanpsboldmt", "timesnewromanpsitalicmt", "timesnewromanpsbolditalicmt"},
                "times": {"times", "timesroman", "timesbold", "timesitalic", "timesbolditalic"},
                "couriernew": {"couriernew", "couriernewpsmt", "couriernewboldmt", "couriernewitalicmt"},
                "courier": {"courier", "courierbold", "courieroblique"},
                "liberationsans": {"liberationsans", "liberationsansregular"},
                "liberationserif": {"liberationserif", "liberationserifregular"},
                "dejavusans": {"dejavusans"},
                "dejavuserif": {"dejavuserif"},
                "simsun": {"simsun", "nsimsun"},
                "simhei": {"simhei"},
                "microsoftyahei": {"microsoftyahei", "microsoftyaheiui"},
            }
            accepted = aliases.get(req_norm, {req_norm})
            hit = any(_norm_font_name(n) in accepted for n in names) if names else False
            # If no text/font objects at all, the check is not applicable.
            if not names and (m.get("font_object_count", 0) == 0 or m.get("truetype_font_blocks", 0) == 0):
                checks["font_family"] = _check(req_font, None, True, applicable=False,
                                               note="no text/font objects detected in file")
            else:
                checks["font_family"] = _check(req_font, names, hit)

    if spec.get("font_embedded") is not None:
        req_embed = bool(spec["font_embedded"])
        if fmt == "TIFF":
            checks["font_embedded"] = _check(req_embed, None, True, applicable=False,
                                             note="raster format: no font objects are stored")
        else:
            meas_embed = m.get("font_embedded")
            checks["font_embedded"] = _check(req_embed, meas_embed, bool(meas_embed) == req_embed)

    # 8. transparency
    if spec.get("transparent") is not None:
        req_t = bool(spec["transparent"])
        meas_t = m.get("background_transparent")
        # For EPS, PostScript has no general background alpha; if measured None use False.
        if meas_t is None:
            meas_t = False
        checks["transparent"] = _check(req_t, bool(meas_t), bool(meas_t) == req_t)

    # 9. line width
    req_lw = spec.get("line_width_pt")
    if req_lw is not None:
        req_lw = float(req_lw)
        if fmt == "TIFF":
            src_lw = (source_checks or {}).get("source_line_width_min_pt")
            passed = src_lw is not None and src_lw >= req_lw - 1e-6
            checks["line_width_pt"] = _check(req_lw, src_lw, passed, method="source artists (raster file has no stroke widths)")
        else:
            meas_lw = m.get("line_width_min_pt")
            passed = meas_lw is not None and meas_lw >= req_lw - 1e-6
            checks["line_width_pt"] = _check(req_lw, meas_lw, passed, method="file stroke operators")

    # 9b. minimum font size (measured from PDF Tf operators, else source artists)
    if spec.get("min_font_size_pt") is not None:
        req_fs = float(spec["min_font_size_pt"])
        meas_fs = None
        if fmt == "PDF":
            meas_fs = m.get("font_size_min_pt")
        if meas_fs is None:
            meas_fs = (source_checks or {}).get("source_font_size_min_pt")
        passed = meas_fs is not None and float(meas_fs) >= req_fs - 1e-6
        checks["font_size_pt"] = _check(req_fs, meas_fs, passed,
                                        method="PDF Tf operators" if fmt == "PDF" and m.get("font_size_min_pt") is not None else "source text artists")

    # 10. file size
    if spec.get("max_file_size_bytes") is not None:
        limit = int(spec["max_file_size_bytes"])
        meas_size = m.get("file_size_bytes")
        checks["file_size_bytes"] = _check(limit, meas_size, meas_size is not None and int(meas_size) <= limit)

    # 11. vector / image properties
    if spec.get("require_vector"):
        vec = bool(m.get("vector_elements_present"))
        img = int(m.get("image_count") or 0)
        if spec.get("vector_only"):
            passed = vec and img == 0
            note = "vector-only requirement"
        else:
            passed = vec
            note = "vector elements preserved; embedded raster images are reported separately"
        checks["vector_elements"] = _check(True, {"vector_path_count": m.get("vector_path_count"), "raster_image_count": img},
                                           passed, note=note)
    if spec.get("vector_only") and not spec.get("require_vector"):
        img = int(m.get("image_count") or 0)
        checks["vector_elements"] = _check(True, {"vector_path_count": m.get("vector_path_count"), "raster_image_count": img},
                                           bool(m.get("vector_elements_present")) and img == 0)

    # 12. page count (single-page formats)
    if fmt in {"TIFF", "PDF", "EPS"} and spec.get("page_count") is not None:
        req_pc = int(spec["page_count"])
        meas_pc = m.get("page_count")
        checks["page_count"] = _check(req_pc, meas_pc, meas_pc == req_pc)

    # 13. source-level visual checks (clipping / glyph warnings)
    if source_checks:
        if source_checks.get("text_clipped") is not None:
            checks["text_clipped"] = _check(False, bool(source_checks["text_clipped"]), not bool(source_checks["text_clipped"]),
                                            method="matplotlib text bbox vs canvas")
        if source_checks.get("edge_ink_touch") is not None:
            # Heuristic: ink touching the outermost pixel can also be a deliberate full-bleed
            # axes frame, so it is reported as a warning and never fails the export by itself.
            checks["edge_ink_touch"] = _check(False, bool(source_checks["edge_ink_touch"]), True,
                                              applicable=False, warning=bool(source_checks["edge_ink_touch"]),
                                              method="rendered preview border ink check (heuristic)")
        if source_checks.get("glyph_warnings"):
            checks["glyph_warnings"] = _check(0, len(source_checks["glyph_warnings"]), len(source_checks["glyph_warnings"]) == 0)
        if source_checks.get("source_line_width_min_pt") is not None and fmt == "TIFF":
            checks["source_line_width_pt"] = _check(">= configured minimum", source_checks["source_line_width_min_pt"], True,
                                                    applicable=False, method="source artists")

    # 14. Always expose every common metric, even when the spec did not constrain it.
    def _optional(key: str, measured: Any, note: str, **extra: Any) -> None:
        if key not in checks:
            checks[key] = _check(None, measured, True, applicable=False, note=note, **extra)

    _optional("width_mm", None if m.get("width_mm") is None else round(float(m.get("width_mm")), 4),
              "not specified in requirements")
    _optional("height_mm", None if m.get("height_mm") is None else round(float(m.get("height_mm")), 4),
              "not specified in requirements")
    _optional("dpi", None if m.get("dpi") is None else round(float(m.get("dpi")), 3),
              "not specified in requirements")
    _optional("color_mode", m.get("color_mode_measured") or m.get("color_mode"),
              "not specified in requirements")
    _optional("compression", m.get("compression"), "not specified in requirements")
    _optional("font_family", m.get("font_names"), "not specified in requirements")
    _optional("font_embedded", m.get("font_embedded"), "not specified in requirements")
    _optional("transparent", bool(m.get("background_transparent")) if m.get("background_transparent") is not None else None,
              "not specified in requirements")
    _optional("line_width_pt", m.get("line_width_min_pt") if fmt != "TIFF" else (source_checks or {}).get("source_line_width_min_pt"),
              "not specified in requirements")
    _optional("font_size_pt", (m.get("font_size_min_pt") if fmt == "PDF" else None) or (source_checks or {}).get("source_font_size_min_pt"),
              "not specified in requirements")
    _optional("file_size_bytes", m.get("file_size_bytes"), "not specified in requirements")
    _optional("vector_elements", {"vector_path_count": m.get("vector_path_count"), "raster_image_count": int(m.get("image_count") or 0)},
              "not specified in requirements")
    _optional("page_count", m.get("page_count"), "not specified in requirements")
    if source_checks:
        _optional("text_clipped", bool(source_checks.get("text_clipped")),
                  "not specified in requirements", method="matplotlib text bbox vs canvas")
        _optional("glyph_warnings", len(source_checks.get("glyph_warnings") or []),
                  "not specified in requirements")

    failures = [k for k, v in checks.items() if v.get("pass") is False]
    all_pass = len(failures) == 0
    report: Dict[str, Any] = {
        "schema_version": "1.0",
        "generated_by": "export_artwork.py / artwork_preflight.py",
        "file": {
            "path": str(path),
            "name": path.name,
            "format": fmt,
            "size_bytes": m.get("file_size_bytes"),
        },
        "requirements_applied": spec,
        "measurements": m,
        "source_checks": source_checks or {},
        "render_check": render_info or {},
        "checks": checks,
        "checks_list": [dict({"metric": k}, **v) for k, v in checks.items()],
        "failures": failures,
        "all_pass": all_pass,
    }
    return report


if __name__ == "__main__":  # pragma: no cover
    import argparse
    ap = argparse.ArgumentParser(description="Measure an artwork file and print a preflight report.")
    ap.add_argument("file")
    ap.add_argument("--spec", default=None, help="optional requirements JSON")
    args = ap.parse_args()
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8")) if args.spec else {"format": Path(args.file).suffix.lstrip(".")}
    rep = build_preflight(Path(args.file), spec)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
