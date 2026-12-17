#!/usr/bin/env python3
"""Pure-Python colour-space post-processing for simple vector PDF/EPS exports.

Matplotlib has no native CMYK output.  For vector PDFs and EPS files this module
rewrites the actual colour operators (and the DeviceRGB colour-space resources)
so the delivered file really is DeviceCMYK/DeviceGray.  It is deliberately
conservative: embedded raster images and complex shadings are reported as
unconverted instead of being silently mislabelled.
"""
from __future__ import annotations

import re
import shutil
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_NUM = r"[-+]?(?:\d+\.\d*|\.\d+|\d+)"
_RGB_RE = re.compile(r"(?<![\w.\-])(" + _NUM + r")\s+(" + _NUM + r")\s+(" + _NUM + r")\s+(rg|RG)\b")
_CMYK_RE = re.compile(r"(?<![\w.\-])(" + _NUM + r")\s+(" + _NUM + r")\s+(" + _NUM + r")\s+(" + _NUM + r")\s+(k|K)\b")
_GRAY_RE = re.compile(r"(?<![\w.\-])(" + _NUM + r")\s+(g|G)\b")


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def rgb_to_cmyk(r: float, g: float, b: float) -> Tuple[float, float, float, float]:
    r, g, b = _clamp(r), _clamp(g), _clamp(b)
    c, m, y = 1.0 - r, 1.0 - g, 1.0 - b
    k = min(c, m, y)
    if k >= 1.0 - 1e-12:
        return 0.0, 0.0, 0.0, 1.0
    return (c - k) / (1.0 - k), (m - k) / (1.0 - k), (y - k) / (1.0 - k), k


def cmyk_to_gray(c: float, m: float, y: float, k: float) -> float:
    c, m, y, k = _clamp(c), _clamp(m), _clamp(y), _clamp(k)
    r = (1.0 - c) * (1.0 - k)
    g = (1.0 - m) * (1.0 - k)
    b = (1.0 - y) * (1.0 - k)
    return 0.299 * r + 0.587 * g + 0.114 * b


def _fmt(v: float) -> str:
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def rewrite_pdf_content(text: str, target: str) -> Tuple[str, Dict[str, int]]:
    """Rewrite colour operators in one PDF content stream."""
    target = target.upper()
    stats = {"rgb_to_target": 0, "cmyk_to_gray": 0, "gray_to_target": 0}

    # Keep parenthesised text strings untouched; rewrite only drawing-operator segments.
    parts = re.split(r"(\((?:\\.|[^\\()])*\))", text)
    for idx in range(0, len(parts), 2):
        seg = parts[idx]
        if not seg:
            continue
        if target == "CMYK":
            def rgb_repl(m: re.Match, _stats=stats) -> str:
                c, mm, y, k = rgb_to_cmyk(float(m.group(1)), float(m.group(2)), float(m.group(3)))
                _stats["rgb_to_target"] += 1
                op = "K" if m.group(4) == "RG" else "k"
                return f"{_fmt(c)} {_fmt(mm)} {_fmt(y)} {_fmt(k)} {op}"

            def gray_repl(m: re.Match, _stats=stats) -> str:
                g = _clamp(float(m.group(1)))
                _stats["gray_to_target"] += 1
                op = "K" if m.group(2) == "G" else "k"
                return f"0 0 0 {_fmt(1.0 - g)} {op}"

            seg = _RGB_RE.sub(rgb_repl, seg)
            seg = _GRAY_RE.sub(gray_repl, seg)
            seg = seg.replace("/DeviceRGB", "/DeviceCMYK").replace("/DeviceGray", "/DeviceCMYK")
        elif target == "GRAY":
            def rgb_gray(m: re.Match, _stats=stats) -> str:
                r, g, b = _clamp(float(m.group(1))), _clamp(float(m.group(2))), _clamp(float(m.group(3)))
                gray = 0.299 * r + 0.587 * g + 0.114 * b
                _stats["rgb_to_target"] += 1
                op = "G" if m.group(4) == "RG" else "g"
                return f"{_fmt(gray)} {op}"

            def cmyk_gray(m: re.Match, _stats=stats) -> str:
                gray = cmyk_to_gray(float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)))
                _stats["cmyk_to_gray"] += 1
                op = "G" if m.group(5) == "K" else "g"
                return f"{_fmt(gray)} {op}"

            seg = _CMYK_RE.sub(cmyk_gray, seg)
            seg = _RGB_RE.sub(rgb_gray, seg)
            seg = seg.replace("/DeviceRGB", "/DeviceGray").replace("/DeviceCMYK", "/DeviceGray")
        parts[idx] = seg
    return "".join(parts), stats


# ---------------------------------------------------------------------------
# Minimal PDF object reader / writer
# ---------------------------------------------------------------------------

_OBJ_HEAD = re.compile(rb"(?<![\w])(\d+)\s+(\d+)\s+obj\b")


def _stream_regions(raw: bytes) -> List[Tuple[int, int]]:
    """Byte ranges of stream payloads, where 'N 0 obj' byte patterns are data,
    not object headers."""
    regions: List[Tuple[int, int]] = []
    for sm in re.finditer(rb"(?<!end)stream\r?\n", raw):
        start = sm.end()
        end = raw.find(b"endstream", start)
        if end == -1:
            continue
        regions.append((start, end))
    return regions


def _parse_objects(raw: bytes) -> Tuple[List[Dict[str, Any]], Dict[int, int]]:
    streams = _stream_regions(raw)

    def in_stream(pos: int) -> bool:
        return any(a <= pos < b for a, b in streams)

    int_objects: Dict[int, int] = {}
    for im in re.finditer(rb"(?<![\w])(\d+)\s+0\s+obj\s*(\d+)\s*endobj", raw):
        if in_stream(im.start()):
            continue
        try:
            int_objects[int(im.group(1))] = int(im.group(2))
        except Exception:
            pass

    objects: List[Dict[str, Any]] = []
    for m in _OBJ_HEAD.finditer(raw):
        if in_stream(m.start()):
            continue
        num, gen = int(m.group(1)), int(m.group(2))
        obj_start = m.end()
        endobj = raw.find(b"endobj", obj_start)
        if endobj == -1:
            continue
        stream_pos = raw.find(b"stream", obj_start, endobj)
        if stream_pos != -1:
            header = raw[obj_start:stream_pos]
            p = stream_pos + 6
            if raw[p:p + 2] == b"\r\n":
                p += 2
            elif raw[p:p + 1] in (b"\n", b"\r"):
                p += 1
            length = None
            lm_ind = re.search(rb"/Length\s+(\d+)\s+0\s+R", header)
            if lm_ind:
                length = int_objects.get(int(lm_ind.group(1)))
            if length is None:
                lm = re.search(rb"/Length\s+(\d+)\s+0\s+R", header)
                if lm:
                    length = int_objects.get(int(lm.group(1)))
            if length is None:
                lm = re.search(rb"/Length\s+(\d+)(?!\s+\d+\s+R)", header)
                if lm:
                    try:
                        length = int(lm.group(1))
                    except Exception:
                        length = None
            if length is not None and p + length <= len(raw):
                data = raw[p:p + length]
                endstream = raw.find(b"endstream", p + length)
            else:
                endstream = raw.find(b"endstream", p)
                data = raw[p:endstream] if endstream != -1 else b""
            if endstream == -1:
                # malformed: treat as plain object
                objects.append({"num": num, "gen": gen, "header": None, "data": None,
                                "plain": raw[obj_start:endobj]})
                continue
            data = re.sub(rb"(?:\r\n|\n|\r)$", b"", data)
            objects.append({"num": num, "gen": gen, "header": header, "data": data, "plain": None})
        else:
            objects.append({"num": num, "gen": gen, "header": None, "data": None,
                            "plain": raw[obj_start:endobj]})
    return objects, int_objects


def _rebuild_pdf(original: bytes, objects: List[Dict[str, Any]], trailer: bytes) -> bytes:
    header_end = _OBJ_HEAD.search(original)
    header = original[:header_end.start()] if header_end else b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    if not header.endswith(b"\n"):
        header += b"\n"
    out = bytearray(header)
    offsets: Dict[int, int] = {}
    max_num = 0
    for obj in sorted(objects, key=lambda o: o["num"]):
        num, gen = obj["num"], obj["gen"]
        max_num = max(max_num, num)
        offsets[num] = len(out)
        out += f"{num} {gen} obj\n".encode("latin-1")
        if obj.get("plain") is not None:
            out += obj["plain"]
        else:
            out += obj["header"]
            out += b"stream\n"
            out += obj["data"]
            out += b"\nendstream\n"
        out += b"endobj\n"
    xref_pos = len(out)
    size = max_num + 1
    out += f"xref\n0 {size}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for i in range(1, size):
        if i in offsets:
            out += f"{offsets[i]:010d} 00000 n \n".encode("latin-1")
        else:
            out += b"0000000000 65535 f \n"
    # remove /Prev from trailer; keep the rest of the original trailer dictionary
    trailer = re.sub(rb"/Prev\s+\d+", b"", trailer)
    out += b"trailer\n" + trailer + b"\n"
    out += f"startxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    return bytes(out)


def convert_pdf_color(path: Path, target: str = "CMYK") -> Dict[str, Any]:
    """Convert a vector PDF's colour operators to *target* (CMYK or GRAY).

    The file is rewritten atomically only when the operation is structurally safe.
    Returns a status dictionary; `complete` is False when raster images or
    unsupported shadings remain in RGB.
    """
    target = target.upper()
    result: Dict[str, Any] = {"requested": target, "changed": False, "complete": False, "notes": [], "stats": {}}
    original = path.read_bytes()
    if not original.startswith(b"%PDF-"):
        result["notes"].append("not a PDF")
        return result
    m_trailer = re.search(rb"trailer\s*(<<.*?>>)\s*startxref", original, re.S)
    if not m_trailer:
        result["notes"].append("classic trailer not found (PDF may use xref streams); no rewrite attempted")
        return result
    trailer = m_trailer.group(1)
    objects, _ = _parse_objects(original)
    if not objects:
        result["notes"].append("no PDF objects parsed")
        return result

    # Pre-scan: sc/scn/sh carry colour through resource/shading dictionaries and
    # cannot be rewritten safely by a simple operator substitution. Leave the file
    # untouched (still valid RGB) rather than relabelling its resources.
    for obj in objects:
        if obj.get("plain") is not None:
            continue
        header = obj.get("header") or b""
        data = obj.get("data")
        if data is None or b"/Subtype /Image" in header or b"/Length1" in header or b"/FontFile" in header:
            continue
        if b"/FlateDecode" in header:
            try:
                dec = zlib.decompress(data)
            except Exception:
                continue
        elif b"/Filter" in header:
            continue
        else:
            dec = data
        probe = dec.decode("latin-1", "replace")
        probe = re.sub(r"\((?:\\.|[^\\()])*\)", " ", probe)
        if re.search(r"(?<![\w.])(?:sc|scn|SC|SCN|sh)(?![\w.])", probe):
            result["notes"].append("sc/scn/sh colour operators found; vector rewrite skipped to avoid corrupting resources")
            result["complete"] = False
            return result

    total_rgb = 0
    total_cmyk = 0
    images = 0
    unsupported_ops = 0
    for obj in objects:
        if obj.get("plain") is not None:
            # Resource / function dictionaries: relabel safe DeviceRGB references.
            if target == "CMYK":
                obj["plain"] = obj["plain"].replace(b"/DeviceRGB", b"/DeviceCMYK").replace(b"/DeviceGray", b"/DeviceCMYK")
            elif target == "GRAY":
                obj["plain"] = obj["plain"].replace(b"/DeviceRGB", b"/DeviceGray").replace(b"/DeviceCMYK", b"/DeviceGray")
            continue
        header = obj["header"]
        data = obj["data"]
        if b"/Subtype /Image" in header or b"/Length1" in header or b"/FontFile" in header:
            if b"/Subtype /Image" in header:
                images += 1
                if b"/DeviceRGB" in header:
                    result["notes"].append("embedded RGB image remains RGB (not raster-converted)")
            continue
        if b"/FlateDecode" in header:
            try:
                dec = zlib.decompress(data)
                compressed = True
            except Exception:
                dec = None
                compressed = False
        elif b"/Filter" in header:
            dec = None
            compressed = False
        else:
            dec = data
            compressed = False
        if dec is None:
            continue
        text = dec.decode("latin-1")
        new_text, st = rewrite_pdf_content(text, target)
        for k, v in st.items():
            result["stats"][k] = result["stats"].get(k, 0) + v
        total_rgb += len(re.findall(r"(?<![\w.\-])(?:[-+]?\d*\.?\d+\s+){3}(?:rg|RG)(?![A-Za-z])", new_text))
        total_cmyk += len(re.findall(r"(?<![\w.\-])(?:[-+]?\d*\.?\d+\s+){4}(?:k|K)(?![A-Za-z])", new_text))
        unsupported_ops += len(re.findall(r"(?<![\w.])(?:sc|scn|SC|SCN)(?![A-Za-z])", new_text))
        if new_text != text:
            new_data = new_text.encode("latin-1")
            if compressed:
                new_data = zlib.compress(new_data, 9)
            # Always write a direct /Length, replacing a direct or indirect value.
            header = re.sub(rb"/Length\s+(?:\d+\s+0\s+R|\d+)", b"/Length " + str(len(new_data)).encode("ascii"), header)
            obj["data"] = new_data
            obj["header"] = header
            result["changed"] = True
        elif target == "CMYK" and b"/DeviceRGB" in header:
            obj["header"] = header.replace(b"/DeviceRGB", b"/DeviceCMYK")
            result["changed"] = True

    if not result["changed"]:
        result["complete"] = (total_rgb == 0 and images == 0 and unsupported_ops == 0)
        result["notes"].append("no colour operators needed conversion")
        return result

    # Safety: update indirect /Length objects to the new stream lengths.
    # Collect new lengths for stream objects with indirect length.
    length_updates: Dict[int, int] = {}
    for obj in objects:
        if obj.get("plain") is not None or obj.get("header") is None:
            continue
        lm = re.search(rb"/Length\s+(\d+)\s+0\s+R", obj["header"])
        if lm and obj.get("data") is not None:
            length_updates[int(lm.group(1))] = len(obj["data"])
    for obj in objects:
        if obj.get("plain") is not None:
            txt = obj["plain"]
            if obj["num"] in length_updates:
                new_val = str(length_updates[obj["num"]]).encode("ascii")
                if re.fullmatch(rb"\s*\d+\s*", txt):
                    obj["plain"] = new_val
    new_pdf = _rebuild_pdf(original, objects, trailer)
    # verify new file is structurally parseable before replacing
    import os as _os
    fd, tmp_name = tempfile.mkstemp(suffix=".pdf", dir=str(path.parent))
    _os.close(fd)
    test = Path(tmp_name)
    try:
        test.write_bytes(new_pdf)
        check = _parse_objects(new_pdf)
        if not check[0]:
            result["notes"].append("rebuilt PDF has no objects; original retained")
            return result
        shutil.move(str(test), str(path))
    finally:
        if test.exists():
            try:
                test.unlink()
            except Exception:
                pass

    result["complete"] = bool(target == "CMYK" and total_rgb == 0 and images == 0 and unsupported_ops == 0
                              or target == "GRAY" and total_rgb == 0 and images == 0 and unsupported_ops == 0)
    result["remaining_rgb_ops"] = total_rgb
    result["remaining_images"] = images
    result["unsupported_sc_ops"] = unsupported_ops
    if images:
        result["notes"].append(f"{images} raster image(s) remain in RGB colour space")
    if unsupported_ops:
        result["notes"].append(f"{unsupported_ops} sc/scn colour operator(s) could not be rewritten safely")
    if target == "CMYK" and total_cmyk == 0:
        result["notes"].append("no CMYK colour operators found after rewrite")
    return result


def convert_eps_color(path: Path, target: str = "CMYK") -> Dict[str, Any]:
    """Rewrite PostScript colour operators in an EPS file to *target*."""
    target = target.upper()
    text = path.read_text(encoding="latin-1")
    result: Dict[str, Any] = {"requested": target, "changed": False, "complete": False, "notes": [], "stats": {}}
    rgb = [0]

    def rgb_to_cmyk_repl(m: re.Match) -> str:
        c, mm, y, k = rgb_to_cmyk(float(m.group(1)), float(m.group(2)), float(m.group(3)))
        rgb[0] += 1
        return f"{_fmt(c)} {_fmt(mm)} {_fmt(y)} {_fmt(k)} setcmykcolor"

    def gray_to_cmyk_repl(m: re.Match) -> str:
        g = _clamp(float(m.group(1)))
        return f"0 0 0 {_fmt(1.0 - g)} setcmykcolor"

    def rgb_to_gray_repl(m: re.Match) -> str:
        r, g, b = _clamp(float(m.group(1))), _clamp(float(m.group(2))), _clamp(float(m.group(3)))
        rgb[0] += 1
        return f"{_fmt(0.299 * r + 0.587 * g + 0.114 * b)} setgray"

    cmyk_re = re.compile(r"(?<![\w.\-])(" + _NUM + r")\s+(" + _NUM + r")\s+(" + _NUM + r")\s+(" + _NUM + r")\s+setcmykcolor\b")
    rgb_re = re.compile(r"(?<![\w.\-])(" + _NUM + r")\s+(" + _NUM + r")\s+(" + _NUM + r")\s+setrgbcolor\b")
    gray_re = re.compile(r"(?<![\w.\-])(" + _NUM + r")\s+setgray\b")

    if target == "CMYK":
        new = rgb_re.sub(rgb_to_cmyk_repl, text)
        new = gray_re.sub(gray_to_cmyk_repl, new)
    elif target == "GRAY":
        def cmyk_to_gray_repl(m: re.Match) -> str:
            return f"{_fmt(cmyk_to_gray(float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))))} setgray"
        new = cmyk_re.sub(cmyk_to_gray_repl, text)
        new = rgb_re.sub(rgb_to_gray_repl, new)
    else:
        return result

    images = new.count("colorimage") + new.count("image")
    remaining_rgb = len(re.findall(r"setrgbcolor\b", new))
    result["changed"] = new != text
    result["stats"] = {"rgb_converted": rgb[0]}
    result["notes"] = []
    if images:
        result["notes"].append("EPS contains raster image operators; their pixel data remain RGB")
    if remaining_rgb:
        result["notes"].append(f"{remaining_rgb} setrgbcolor operators remain")
    result["complete"] = bool(images == 0 and remaining_rgb == 0 and result["changed"])
    if result["changed"]:
        import os as _os
        fd, tmp_name = tempfile.mkstemp(suffix=".eps", dir=str(path.parent))
        _os.close(fd)
        tmp = Path(tmp_name)
        try:
            tmp.write_text(new, encoding="latin-1")
            shutil.move(str(tmp), str(path))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
    return result
