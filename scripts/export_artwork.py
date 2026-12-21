#!/usr/bin/env python3
"""Export a matplotlib figure to TIFF / PDF / EPS and preflight the real file.

Usage (fixed by the task statement):
    export_artwork.py <requirements.json> <figure_script.py> <output_dir>

The script:
  1. reads the technical requirements JSON (flat or nested; English/Chinese aliases),
  2. imports the supplied script and calls make_figure(),
  3. applies the requested physical size, font, line width and background,
  4. exports the named TIFF / PDF / EPS file,
  5. measures the actual generated file and writes preflight.json,
  6. writes result.json with case_id and common output_contract fields.

It never copies requested values into measured fields.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sys
import tempfile
import traceback
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import artwork_preflight as ap  # noqa: E402
import pdf_cmyk  # noqa: E402


# ---------------------------------------------------------------------------
# Requirements parsing
# ---------------------------------------------------------------------------

def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(s).lower())


def _flatten(obj: Any, prefix: str = "") -> List[Tuple[str, Any]]:
    items: List[Tuple[str, Any]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            items.append((path, v))
            if isinstance(v, (dict, list)):
                items.extend(_flatten(v, path))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, (dict, list)):
                items.extend(_flatten(v, f"{prefix}[{i}]"))
    return items


_BOOL_TRUE = {"true", "yes", "y", "1", "on", "required", "require", "embed", "embedded", "preserve", "keep", "transparent", "alpha", "enable", "enabled"}
_BOOL_FALSE = {"false", "no", "n", "0", "off", "none", "notrequire", "flatten", "flattened", "opaque", "disable", "disabled", "noalpha"}


def as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, dict):
        for k in ("required", "value", "enabled", "enabled", "is_required", "need", "mode", "type"):
            if k in value:
                b = as_bool(value[k])
                if b is not None:
                    return b
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    s = _norm(value)
    if s in _BOOL_TRUE or s in {"嵌入", "保留", "透明", "是"}:
        return True
    if s in _BOOL_FALSE or s in {"不透明", "压平", "否", "无", "不嵌入"}:
        return False
    if "not" in s or "no" == s[:2]:
        return False
    return None


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (list, tuple)):
        return _number(value[0]) if value else None
    if isinstance(value, dict):
        for k in ("value", "dpi", "width", "height", "size", "pt", "mm"):
            if k in value:
                v = _number(value[k])
                if v is not None:
                    return v
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", str(value))
    return float(m.group(0)) if m else None


def _length_mm(value: Any, unit: Optional[str] = None) -> Optional[float]:
    """Parse a length and return millimetres."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        u = _norm(unit or "mm")
    else:
        s = str(value).strip().lower()
        m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
        if not m:
            return None
        u = _norm(unit or "")
        # explicit unit in the value wins (word-boundary tests avoid 'points' matching 'in')
        if re.search(r"\bmm\b|毫米", s):
            u = "mm"
        elif re.search(r"\bcm\b|厘米", s):
            u = "cm"
        elif re.search(r"\b(?:in|inch|inches)\b|英寸", s):
            u = "in"
        elif re.search(r"\b(?:pt|point|points)\b", s):
            u = "pt"
        elif re.search(r"\b(?:px|pixel|pixels)\b", s):
            u = "px"
        elif not u:
            u = "mm"
    n = _number(value)
    if n is None:
        return None
    if u in {"mm", "millimeter", "millimeters", "毫米"}:
        return n
    if u in {"cm", "centimeter", "centimeters", "厘米"}:
        return n * 10.0
    if u in {"in", "inch", "inches", "英寸"}:
        return n * 25.4
    if u in {"pt", "point", "points"}:
        return n * 25.4 / 72.0
    if u in {"px", "pixel", "pixels"}:
        # Pixels cannot be converted without a dpi value; return None so callers
        # treat the dimension as unknown instead of magnifying it 25x into mm.
        return None
    return n


def _length_pt(value: Any, unit: Optional[str] = None) -> Optional[float]:
    mm = _length_mm(value, unit)
    if mm is None:
        return None
    return mm * 72.0 / 25.4


def _bytes_size(value: Any, key: Optional[str] = None) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    n = _number(value)
    if n is None:
        return None
    k = _norm(key or "")
    s = str(value).lower()
    if "gb" in s or "gb" in k or "g字节" in s:
        return int(n * 1024 ** 3)
    if "mb" in s or "mb" in k:
        return int(n * 1024 ** 2)
    if "kb" in s or "kb" in k or "kib" in s:
        return int(n * 1024)
    if "byte" in s or "bytes" in s or "bytes" in k or "b" == k[-1:]:
        return int(n)
    # bare number: assume bytes unless it looks like a KB convention
    return int(n)


class SpecReader:
    def __init__(self, data: Any):
        self.data = data
        self.items = _flatten(data)
        self.by_leaf: Dict[str, List[Tuple[str, Any]]] = {}
        for path, value in self.items:
            leaf = _norm(path.split(".")[-1].split("[")[0])
            self.by_leaf.setdefault(leaf, []).append((_norm(path), value))

    def _pick(self, entries: List[Tuple[str, Any]]) -> Any:
        if not entries:
            return None
        if len(entries) == 1:
            return entries[0][1]
        # Prefer entries whose path hints at the actual export requirement.
        hints = ("require", "output", "spec", "export", "technical", "target", "contract", "config", "artifact")
        scored = []
        for path, value in entries:
            score = sum(2 for h in hints if h in path)
            score -= path.count(".")
            scored.append((score, value))
        scored.sort(key=lambda x: -x[0])
        return scored[0][1]

    def get(self, aliases: Iterable[str]) -> Any:
        for alias in aliases:
            key = _norm(alias)
            entries = self.by_leaf.get(key)
            if entries:
                return self._pick(entries)
        return None

    def get_path_contains(self, *parts: str) -> Any:
        wanted = [_norm(p) for p in parts]
        for path, value in self.items:
            if all(w in path for w in wanted):
                return value
        return None

    def find_dict_with(self, keys: Iterable[str]) -> Optional[Dict[str, Any]]:
        keys_n = [_norm(k) for k in keys]
        for _, value in self.items:
            if isinstance(value, dict):
                present = {_norm(k) for k in value.keys()}
                if all(k in present for k in keys_n[:1]) and any(k in present for k in keys_n[1:]):
                    return value
        return None


def parse_spec(data: Any, figure_size_in: Optional[Tuple[float, float]] = None) -> Dict[str, Any]:
    """Normalise a requirements JSON into the keys used by the exporter/preflight."""
    r = SpecReader(data)

    spec: Dict[str, Any] = {}

    cid = r.get(["case_id", "caseid", "task_id", "taskid", "id", "案例编号", "编号"])
    if cid is not None and not isinstance(cid, (dict, list)):
        spec["case_id"] = str(cid)

    # format
    raw_fmt = r.get(["format", "file_format", "output_format", "target_format", "file_type", "export_format",
                     "save_format", "image_format", "target_file_format", "格式", "文件格式", "输出格式", "输出文件格式"])
    if isinstance(raw_fmt, dict):
        raw_fmt = raw_fmt.get("name") or raw_fmt.get("type") or raw_fmt.get("extension")
    fmt = ap.canon_format(raw_fmt) if raw_fmt else ""

    # file name
    file_name = r.get(["file_name", "filename", "output_file", "output_filename", "target_filename", "output_name", "文件名", "输出文件名"])
    if isinstance(file_name, dict):
        file_name = file_name.get("name") or file_name.get("value")
    if not file_name:
        # fall back to a path-like string containing an extension
        for path, value in r.items:
            if isinstance(value, str) and re.search(r"\.(tiff?|pdf|eps)$", value, re.I) and \
                    any(h in path for h in ("file", "output", "target", "result")):
                file_name = value
                break
    if file_name:
        file_name = Path(str(file_name)).name
        if not fmt:
            fmt = ap.canon_format(Path(file_name).suffix)
    if not fmt:
        # Do not invent a default format: an undeterminable format must fail
        # honestly later instead of silently exporting the wrong container.
        fmt = ""
    spec["format"] = fmt
    ext = {"TIFF": "tiff", "PDF": "pdf", "EPS": "eps"}.get(fmt, fmt.lower()) if fmt else ""
    if not file_name:
        file_name = f"figure.{ext}" if ext else "figure"
    if ext and not Path(file_name).suffix:
        file_name = f"{file_name}.{ext}"
    spec["file_name"] = file_name

    # resolution
    dpi_val = r.get(["dpi", "resolution_dpi", "output_dpi", "ppi", "resolution", "分辨率", "dpi_resolution",
                     "resolution_ppi", "min_dpi", "target_dpi", "print_resolution", "raster_dpi",
                     "output_resolution", "最低分辨率", "打印分辨率"])
    if isinstance(dpi_val, dict):
        dpi_val = dpi_val.get("dpi") or dpi_val.get("value") or dpi_val.get("ppi")
    if isinstance(dpi_val, (list, tuple)):
        dpi_val = dpi_val[0] if dpi_val else None
    if dpi_val is not None:
        d = _number(dpi_val)
        if d is not None and d > 0:
            spec["dpi"] = d

    # physical size: explicit unit-specific keys first
    unit = r.get(["unit", "units", "size_unit", "length_unit", "dimension_unit", "单位"])
    if isinstance(unit, dict):
        unit = unit.get("length") or unit.get("size") or unit.get("value")
    unit = str(unit).strip() if unit else None

    def find_dim(dim: str) -> Tuple[Optional[float], Optional[str]]:
        # 1) direct keys with unit suffix
        aliases = []
        for u in ("mm", "cm", "in", "inch", "inches", "pt"):
            aliases += [f"{dim}_{u}", f"{u}_{dim}", f"{dim}{u}"]
        aliases += [dim, f"{'总' if dim == 'width' else '总'}{'宽度' if dim == 'width' else '高度'}"]
        # 0) physical_<dim>_<unit> variants
        for u in ("mm", "cm", "in", "inch", "inches", "pt"):
            for key in (f"physical_{dim}_{u}", f"{dim}_{u}_physical", f"figure_{dim}_{u}", f"output_{dim}_{u}"):
                v = r.get([key])
                if v is not None and not isinstance(v, (dict, list)):
                    return _length_mm(v, u if u not in ("inch", "inches") else "in"), None
        # exact suffix priority: mm, cm, in, pt, then bare
        for u in ("mm", "cm", "in", "inch", "inches", "pt"):
            for key in (f"{dim}_{u}", f"{u}_{dim}", f"{dim}{u}"):
                v = r.get([key])
                if v is not None and not isinstance(v, (dict, list)):
                    return _length_mm(v, u if u not in ("inch", "inches") else "in"), None if u != "px" else "px"
        # 2) bare key with global/nearest unit (including nested {value, unit} and px)
        v = r.get([dim, "宽度" if dim == "width" else "高度"])
        if isinstance(v, list):
            v = None
        if isinstance(v, dict):
            vv = v.get("value") if "value" in v else (v.get("mm") if "mm" in v else (v.get("cm") if "cm" in v else (v.get("in") if "in" in v else v.get("px"))))
            uu = v.get("unit") or v.get("units") or unit or "mm"
            if vv is not None:
                if _norm(uu) in {"px", "pixel", "pixels"} and spec.get("dpi"):
                    return _number(vv) / spec["dpi"] * 25.4, "px"
                return _length_mm(vv, uu), None
            return None, None
        if v is not None:
            if _norm(unit or "") in {"px", "pixel", "pixels"}:
                if spec.get("dpi"):
                    return _number(v) / spec["dpi"] * 25.4, "px"
                return None, None
            if isinstance(v, str) and re.search(r"\b(?:px|pixel|pixels)\b", v.lower()):
                # e.g. "2550 px": convert only when dpi is known; never read px as mm
                if spec.get("dpi"):
                    n = _number(v)
                    return (n / spec["dpi"] * 25.4 if n is not None else None), "px"
                return None, None
            return _length_mm(v, unit or "mm"), None
        return None, None

    # nested physical_size / size / dimensions dict or pair
    size_dict = None
    for cand in ("physical_size", "physicalsize", "physical_size_mm", "size_mm", "figure_size", "figuresize", "figure_size_mm",
                 "size", "dimensions", "dimension", "dimensions_mm", "dims", "canvas", "page_size", "pagesize", "output_size", "outputsize", "尺寸", "物理尺寸"):
        # find any dict key matching candidate
        for path, value in r.items:
            leaf = _norm(path.split(".")[-1].split("[")[0])
            if leaf == _norm(cand):
                if isinstance(value, dict):
                    size_dict = value
                    break
                if isinstance(value, (list, tuple)) and len(value) >= 2:
                    size_dict = {"width": value[0], "height": value[1], "unit": value[2] if len(value) > 2 else (unit or "mm")}
                    break
                if isinstance(value, str) and re.search(r"\d", value):
                    nums = re.findall(r"\d+(?:\.\d+)?", value)
                    low = value.lower()
                    u = "mm"
                    if re.search(r"\bmm\b|毫米", low): u = "mm"
                    elif re.search(r"\bcm\b|厘米", low): u = "cm"
                    elif re.search(r"\b(?:in|inch|inches)\b|英寸", low): u = "in"
                    elif re.search(r"\b(?:pt|point|points)\b", low): u = "pt"
                    elif re.search(r"\b(?:px|pixel|pixels)\b", low): u = "px"
                    if len(nums) >= 2:
                        size_dict = {"width": nums[0], "height": nums[1], "unit": u}
                        break
        if size_dict:
            break

    w_mm = h_mm = None
    size_unit = unit
    if isinstance(size_dict, dict):
        su = size_dict.get("unit") or size_dict.get("units") or size_dict.get("length_unit") or unit or "mm"
        size_unit = su
        # width / height may themselves be "85 mm"
        wv = None
        hv = None
        for k, v in size_dict.items():
            kn = _norm(k)
            if kn in {"width", "w", "x", "宽度", "宽"}:
                wv = v
            elif kn in {"height", "h", "y", "高度", "高"}:
                hv = v
        if wv is not None:
            if _norm(su) in {"px", "pixel", "pixels"}:
                if spec.get("dpi"):
                    w_mm = _number(wv) / spec["dpi"] * 25.4
            elif isinstance(wv, str) and re.search(r"\b(?:px|pixel|pixels)\b", wv.lower()):
                if spec.get("dpi"):
                    n = _number(wv)
                    w_mm = n / spec["dpi"] * 25.4 if n is not None else None
            else:
                w_mm = _length_mm(wv, su)
            if isinstance(wv, str) and "mm" in wv.lower(): w_mm = _length_mm(wv, "mm")
        if hv is not None:
            if _norm(su) in {"px", "pixel", "pixels"}:
                if spec.get("dpi"):
                    h_mm = _number(hv) / spec["dpi"] * 25.4
            elif isinstance(hv, str) and re.search(r"\b(?:px|pixel|pixels)\b", hv.lower()):
                if spec.get("dpi"):
                    n = _number(hv)
                    h_mm = n / spec["dpi"] * 25.4 if n is not None else None
            else:
                h_mm = _length_mm(hv, su)
            if isinstance(hv, str) and "mm" in hv.lower(): h_mm = _length_mm(hv, "mm")
        if size_dict.get("width_mm") is not None: w_mm = _length_mm(size_dict["width_mm"], "mm")
        if size_dict.get("height_mm") is not None: h_mm = _length_mm(size_dict["height_mm"], "mm")
        if size_dict.get("width_cm") is not None: w_mm = _length_mm(size_dict["width_cm"], "cm")
        if size_dict.get("height_cm") is not None: h_mm = _length_mm(size_dict["height_cm"], "cm")

    if w_mm is None:
        w_mm, _ = find_dim("width")
    if h_mm is None:
        h_mm, _ = find_dim("height")

    # px dimensions with dpi
    if w_mm is None:
        wpx = _number(r.get(["width_px", "px_width", "pixel_width", "width_pixels"]))
        if wpx and spec.get("dpi"):
            w_mm = wpx / spec["dpi"] * 25.4
    if h_mm is None:
        hpx = _number(r.get(["height_px", "px_height", "pixel_height", "height_pixels"]))
        if hpx and spec.get("dpi"):
            h_mm = hpx / spec["dpi"] * 25.4

    # If only one dimension is given, preserve the figure's aspect ratio.
    if w_mm is not None and h_mm is None and figure_size_in:
        h_mm = w_mm * (figure_size_in[1] / figure_size_in[0])
    if h_mm is not None and w_mm is None and figure_size_in:
        w_mm = h_mm * (figure_size_in[0] / figure_size_in[1])
    if w_mm is not None:
        spec["width_mm"] = float(w_mm)
    if h_mm is not None:
        spec["height_mm"] = float(h_mm)
    if size_unit:
        spec["unit_source"] = str(size_unit)

    # color mode (bare "color"/"模式" excluded: they usually describe figure
    # content, not a colour-space requirement; unknown values are discarded)
    cm = r.get(["color_mode", "colour_mode", "color_space", "colour_space", "colorspace",
                "色彩模式", "颜色模式", "色彩空间"])
    if isinstance(cm, dict):
        cm = cm.get("mode") or cm.get("name") or cm.get("value") or cm.get("space")
    if cm:
        canon_cm = ap.canon_color(cm)
        if canon_cm in {"RGB", "RGBA", "CMYK", "GRAY", "BW"}:
            spec["color_mode"] = canon_cm

    # compression
    comp = r.get(["compression", "compress", "tiff_compression", "image_compression", "compression_type", "压缩", "压缩方式"])
    if isinstance(comp, dict):
        comp = comp.get("type") or comp.get("name") or comp.get("value")
    if comp:
        spec["compression"] = ap.canon_compression(comp)

    # fonts
    font = r.get(["font_family", "font_name", "fontfamily", "font", "typeface", "字体", "字体名称"])
    if isinstance(font, dict):
        font = font.get("family") or font.get("name") or font.get("value")
    if font:
        spec["font_family"] = str(font).strip()
    fe = r.get(["font_embedded", "embed_fonts", "embed_font", "font_embedding", "font_embed", "fonts_embedded",
                "font_embedded_required", "embed", "嵌入字体"])
    if fe is not None:
        b = as_bool(fe)
        if b is not None:
            spec["font_embedded"] = b
    fsize = r.get(["min_font_size_pt", "font_size_pt", "min_font_pt", "fontsize_pt", "font_size",
                   "minimum_font_size", "min_font_size", "smallest_font_size", "min_font_size_points", "最小字号", "字号"])
    if fsize is not None:
        if isinstance(fsize, dict):
            fv = fsize.get("value") if "value" in fsize else (fsize.get("pt") if "pt" in fsize else None)
            fu = fsize.get("unit") or fsize.get("units") or "pt"
            fsize = fv if fv is not None else None
        else:
            fu = "pt"
        if fsize is not None:
            pt = _length_pt(fsize, fu)
            if pt is not None:
                spec["min_font_size_pt"] = pt

    # transparency
    tr = r.get(["transparent", "transparency", "background_transparent", "transparent_background", "alpha_background",
                "transparency_mode", "transparency_preserved", "透明度", "透明背景", "背景透明"])
    if tr is not None:
        b = as_bool(tr)
        if b is not None:
            spec["transparent"] = b
    if spec.get("color_mode") == "RGBA" and "transparent" not in spec:
        spec["transparent"] = True

    # contract field: transparency_allowed (False -> no alpha anywhere; semi-transparent
    # colours must be composited onto white before export)
    ta = r.get(["transparency_allowed", "allow_transparency", "transparency_permitted",
                "alpha_allowed", "允许透明", "允许透明度"])
    if ta is not None:
        b = as_bool(ta)
        if b is not None:
            spec["no_transparency"] = not b

    # contract field: fonts ("embed" | "outline" | null); TIFF uses null
    fm = r.get(["fonts", "font_mode", "font_handling", "font_treatment", "字体处理", "字体嵌入方式"])
    if isinstance(fm, dict):
        fm = fm.get("mode") or fm.get("value") or fm.get("handling")
    if fm is not None:
        sfm = re.sub(r"[^a-z]+", "", str(fm).lower())
        if sfm in {"embed", "embedded", "embedding", "嵌入"} or "embed" in sfm:
            spec["fonts_mode"] = "embed"
        elif sfm in {"outline", "outlined", "outlines", "curves", "topath", "paths", "转曲", "轮廓"} or "outline" in sfm:
            spec["fonts_mode"] = "outline"
        else:
            spec["fonts_mode"] = str(fm).strip().lower()

    # contract field: journal name (informational only)
    jr = r.get(["journal", "journal_name", "期刊", "期刊名称"])
    if jr is not None and not isinstance(jr, (dict, list)):
        spec["journal"] = str(jr)

    # contract field: max_height_mm — an upper bound, not an exact height;
    # keep the figure's aspect ratio and cap the height at this value
    mh = r.get(["max_height_mm", "height_max_mm", "maxheight_mm", "max_height",
                "height_limit_mm", "最大高度", "高度上限", "限高"])
    if mh is not None and not isinstance(mh, (dict, list)):
        v = _length_mm(mh, "mm")
        if v is not None and v > 0:
            spec["max_height_mm"] = v

    # line width
    for key in ("min_line_width_pt", "line_width_pt", "linewidth_pt", "min_linewidth_pt", "minimum_line_width_pt",
                "line_width", "linewidth", "min_line_width", "线宽"):
        v = r.get([key])
        if v is None:
            continue
        if isinstance(v, dict):
            vv = v.get("value") if "value" in v else (v.get("pt") if "pt" in v else (v.get("mm") if "mm" in v else v.get("minimum")))
            uu = v.get("unit") or v.get("units") or ("pt" if "pt" in v else ("mm" if "mm" in v else None))
            if vv is None:
                continue
            pt = _length_pt(vv, uu or "pt")
        else:
            unit_hint = "pt"
            if isinstance(v, str):
                low = v.lower()
                if re.search(r"\bmm\b|毫米", low): unit_hint = "mm"
                elif re.search(r"\bcm\b|厘米", low): unit_hint = "cm"
                elif re.search(r"\b(?:in|inch|inches)\b|英寸", low): unit_hint = "in"
                elif re.search(r"\b(?:pt|point|points)\b", low): unit_hint = "pt"
            pt = _length_pt(v, unit_hint)
        if pt is not None:
            spec["line_width_pt"] = pt
            break

    # file size
    fs_unit = r.get(["max_file_size_unit", "file_size_unit", "size_limit_unit", "最大文件大小单位", "文件大小单位"])
    fs_unit = str(fs_unit).strip() if isinstance(fs_unit, (str, int, float)) else ""
    for key in ("max_file_size_bytes", "max_file_size_kb", "max_file_size_mb", "max_size_kb", "max_size_mb",
                "max_size_bytes", "file_size_limit_kb", "file_size_limit_mb", "file_size_limit_bytes",
                "max_file_size", "max_size", "maximum_file_size", "size_limit", "size_max", "file_size_max_kb",
                "最大文件大小", "文件大小限制"):
        v = r.get([key])
        if v is None:
            continue
        direct_unit = any(t in key.lower() for t in ("_kb", "_mb", "_bytes"))
        if isinstance(v, dict):
            vv = v.get("value") if "value" in v else v.get("bytes")
            uu = v.get("unit") or v.get("units") or fs_unit or "bytes"
            if vv is None:
                continue
            unit_key = str(uu) + ("_kb" if str(uu).lower() in ("kb", "kib") else ("_mb" if str(uu).lower() in ("mb", "mib") else "_bytes"))
            spec["max_file_size_bytes"] = _bytes_size(vv, unit_key)
        else:
            if fs_unit and not direct_unit:
                spec["max_file_size_bytes"] = _bytes_size(v, str(fs_unit) + "_" + str(fs_unit).lower())
            else:
                n = _number(v)
                if direct_unit:
                    spec["max_file_size_bytes"] = _bytes_size(v, key)
                elif n is not None and n <= 50:
                    spec["max_file_size_bytes"] = int(n * 1024 * 1024)  # bare small number -> MB
                elif n is not None and n <= 200000:
                    spec["max_file_size_bytes"] = int(n * 1024)  # bare medium number -> KB
                else:
                    spec["max_file_size_bytes"] = _bytes_size(v, key)
        break

    # vector requirements
    for key in ("vector_only", "pure_vector", "no_raster", "仅矢量"):
        b = as_bool(r.get([key]))
        if b is not None:
            spec["vector_only"] = b
    for key in ("require_vector", "vector", "vector_required", "vector_preserve", "keep_vector", "preserve_vector",
                "vector_requirement", "保留矢量", "矢量要求"):
        v = r.get([key])
        if v is not None:
            b = as_bool(v)
            if b is not None:
                spec["require_vector"] = b
                break

    # page count
    pc = r.get(["page_count", "pages", "page_number", "页数"])
    if pc is not None and not isinstance(pc, dict):
        n = _number(pc)
        if n is not None:
            spec["page_count"] = int(n)

    # background color (optional); a transparent/none value means transparency,
    # not a colour name (matplotlib cannot parse "transparent" as a facecolor)
    bg = r.get(["background_color", "bgcolor", "background", "facecolor", "背景色"])
    if isinstance(bg, str) and bg.strip():
        bgv = bg.strip()
        if _norm(bgv) in {"transparent", "none", "透明", "无背景", "背景透明"}:
            spec["transparent"] = True
        else:
            spec["background_color"] = bgv

    spec["_raw_keys"] = sorted({_norm(k) for k, _ in r.items if isinstance(k, str)})[:120]
    return spec


# ---------------------------------------------------------------------------
# Matplotlib helpers
# ---------------------------------------------------------------------------

def _find_font_family(requested: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """Return (available requested-or-substitute family, fallback list)."""
    if not requested:
        return None, []
    from matplotlib import font_manager
    aliases = {
        "arial": ["Arial", "Liberation Sans", "DejaVu Sans"],
        "helvetica": ["Helvetica", "Arial", "Liberation Sans", "DejaVu Sans"],
        "timesnewroman": ["Times New Roman", "Liberation Serif", "Times", "DejaVu Serif", "STIXGeneral"],
        "times": ["Times", "Times New Roman", "Liberation Serif", "DejaVu Serif", "STIXGeneral"],
        "couriernew": ["Courier New", "Liberation Mono", "DejaVu Sans Mono"],
        "courier": ["Courier", "Courier New", "Liberation Mono", "DejaVu Sans Mono"],
        "calibri": ["Calibri", "Carlito", "Liberation Sans", "DejaVu Sans"],
        "simsun": ["SimSun", "宋体", "Noto Serif CJK SC", "Source Han Serif SC", "DejaVu Sans"],
        "simhei": ["SimHei", "黑体", "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Zen Hei", "DejaVu Sans"],
        "microsoftyahei": ["Microsoft YaHei", "微软雅黑", "Noto Sans CJK SC", "Source Han Sans SC", "DejaVu Sans"],
    }
    key = _norm(requested)
    candidates = [requested] + aliases.get(key, [])
    found: List[str] = []
    for c in candidates:
        try:
            font_manager.findfont(c, fallback_to_default=False)
            if c not in found:
                found.append(c)
        except Exception:
            continue
    if found:
        return found[0], found[1:]
    return None, []


def _find_cjk_font() -> Optional[str]:
    from matplotlib import font_manager
    candidates = ["Noto Sans CJK SC", "Noto Serif CJK SC", "Source Han Sans SC", "SimHei", "Microsoft YaHei",
                  "SimSun", "WenQuanYi Zen Hei", "WenQuanYi Micro Hei", "Arial Unicode MS"]
    available = {f.name for f in font_manager.fontManager.ttflist}
    for c in candidates:
        if c in available:
            return c
    for f in font_manager.fontManager.ttflist:
        if any(tok in f.name.lower() for tok in ("cjk", "hei", "song", "yahei", "wenquanyi", "noto sans sc", "noto serif sc")):
            return f.name
    return None


def _apply_font(fig: Any, families: List[str]) -> None:
    if not families:
        return
    try:
        from matplotlib.text import Text
        for t in fig.findobj(Text):
            try:
                t.set_fontfamily(families)
            except Exception:
                pass
    except Exception:
        pass


def _apply_min_font_size(fig: Any, min_pt: float) -> None:
    try:
        from matplotlib.text import Text
        for t in fig.findobj(Text):
            try:
                if t.get_visible() and t.get_text().strip() and float(t.get_fontsize()) < min_pt:
                    t.set_fontsize(min_pt)
            except Exception:
                pass
    except Exception:
        pass


def _apply_min_linewidth(fig: Any, min_pt: float) -> None:
    if not min_pt:
        return
    try:
        from matplotlib.lines import Line2D
        from matplotlib.patches import Patch
        from matplotlib.collections import Collection
        for obj in fig.findobj(Line2D):
            try:
                if obj.get_linewidth() > 0 and obj.get_linewidth() < min_pt:
                    obj.set_linewidth(min_pt)
                if obj.get_markeredgewidth() > 0 and obj.get_markeredgewidth() < min_pt:
                    obj.set_markeredgewidth(min_pt)
            except Exception:
                pass
        for obj in fig.findobj(Patch):
            try:
                if obj.get_linewidth() > 0 and obj.get_linewidth() < min_pt:
                    obj.set_linewidth(min_pt)
            except Exception:
                pass
        for obj in fig.findobj(Collection):
            try:
                lws = obj.get_linewidths()
                if lws is None:
                    continue
                import numpy as _np
                arr = _np.asarray(lws, dtype=float)
                arr = _np.where(arr > 0, _np.maximum(arr, min_pt), arr)
                obj.set_linewidth(arr.tolist())
            except Exception:
                pass
    except Exception:
        pass


def _measure_source_fontsize(fig: Any) -> Optional[float]:
    vals: List[float] = []
    try:
        from matplotlib.text import Text
        for t in fig.findobj(Text):
            try:
                if t.get_visible() and t.get_text().strip():
                    vals.append(float(t.get_fontsize()))
            except Exception:
                pass
    except Exception:
        pass
    return min(vals) if vals else None


def _measure_source_linewidth(fig: Any) -> Optional[float]:
    vals: List[float] = []
    try:
        from matplotlib.lines import Line2D
        from matplotlib.patches import Patch
        for obj in fig.findobj(Line2D):
            try:
                lw = float(obj.get_linewidth())
                if obj.get_visible() and lw > 0:
                    vals.append(lw)
            except Exception:
                pass
        for obj in fig.findobj(Patch):
            try:
                lw = float(obj.get_linewidth())
                if obj.get_visible() and lw > 0:
                    vals.append(lw)
            except Exception:
                pass
    except Exception:
        pass
    return min(vals) if vals else None


def _text_clipping(fig: Any) -> Tuple[bool, List[str]]:
    clipped: List[str] = []
    try:
        from matplotlib.text import Text
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        W, H = float(fig.bbox.width), float(fig.bbox.height)
        tol = 1.0
        # Tick labels outside the current data limits are not rendered by the final image;
        # do not count them as clipped text.
        skip_ids = set()
        for ax in fig.axes:
            for axis, getter in ((ax.xaxis, ax.get_xticks), (ax.yaxis, ax.get_yticks)):
                try:
                    labels = axis.get_ticklabels()
                    locs = list(getter())
                    lim = axis.get_view_interval()
                    lo, hi = min(lim), max(lim)
                    if len(labels) == len(locs):
                        for lab, loc in zip(labels, locs):
                            if loc < lo or loc > hi:
                                skip_ids.add(id(lab))
                except Exception:
                    pass
        for t in fig.findobj(Text):
            try:
                if id(t) in skip_ids:
                    continue
                if not t.get_visible() or not t.get_text().strip():
                    continue
                bb = t.get_window_extent(renderer=renderer)
                if bb.x0 < -tol or bb.y0 < -tol or bb.x1 > W + tol or bb.y1 > H + tol:
                    clipped.append(t.get_text()[:80])
            except Exception:
                pass
    except Exception:
        pass
    return bool(clipped), clipped


def _render_source_preview(fig: Any, png_path: Path, dpi: int = 120) -> Dict[str, Any]:
    info: Dict[str, Any] = {"edge_ink_touch": None, "preview_width": None, "preview_height": None}
    try:
        fig.savefig(png_path, format="png", dpi=dpi, facecolor="white", transparent=False)
        if ap.Image is not None and ap.np is not None:
            with ap.Image.open(png_path) as im:
                arr = ap.np.asarray(im.convert("RGB"))
                info["preview_width"], info["preview_height"] = int(arr.shape[1]), int(arr.shape[0])
                ink = (arr.min(axis=2) < 245)
                info["edge_ink_touch"] = bool(ink[0, :].any() or ink[-1, :].any() or ink[:, 0].any() or ink[:, -1].any())
                info["ink_fraction"] = float(ink.mean())
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def _load_figure_script(script: Path) -> Any:
    """Import the supplied figure script and call make_figure()."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.figure import Figure

    module_name = "supplied_figure_" + hashlib.sha1(str(script.resolve()).encode("utf-8")).hexdigest()[:10]
    spec = importlib.util.spec_from_file_location(module_name, str(script))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import figure script: {script}")
    module = importlib.util.module_from_spec(spec)
    old_cwd = os.getcwd()
    figs_before = set(plt.get_fignums())
    try:
        os.chdir(str(script.parent))
        spec.loader.exec_module(module)
    finally:
        os.chdir(old_cwd)
    if not hasattr(module, "make_figure"):
        raise AttributeError(f"{script} does not define make_figure()")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            os.chdir(str(script.parent))
            result = module.make_figure()
        except (FileNotFoundError, PermissionError, OSError):
            # Some supplied scripts resolve data relative to the runner's working
            # directory rather than to __file__; retry there before giving up.
            os.chdir(old_cwd)
            result = module.make_figure()
        finally:
            os.chdir(old_cwd)
    fig = None
    if isinstance(result, Figure):
        fig = result
    elif isinstance(result, (tuple, list)):
        for v in result:
            if isinstance(v, Figure):
                fig = v
                break
        if fig is None:
            for v in result:
                if hasattr(v, "figure") and isinstance(getattr(v, "figure"), Figure):
                    fig = v.figure
                    break
    elif isinstance(result, dict):
        for v in result.values():
            if isinstance(v, Figure):
                fig = v
                break
    elif hasattr(result, "figure") and isinstance(getattr(result, "figure"), Figure):
        fig = result.figure
    if fig is None:
        # Only accept a figure the script actually created during this call.
        # plt.gcf() would fabricate a blank 6.4x4.8 figure and report it as valid.
        new_figs = [n for n in plt.get_fignums() if n not in figs_before]
        if new_figs:
            fig = plt.figure(new_figs[-1])
    if fig is None:
        raise RuntimeError("make_figure() did not return or create a matplotlib Figure")
    warnings_list = [str(w.message) for w in caught]
    return fig, warnings_list, module


# ---------------------------------------------------------------------------
# Export backends
# ---------------------------------------------------------------------------

def _flatten_alpha_artists(fig: Any) -> int:
    """Composite every semi-transparent artist colour onto white in place.

    Contract requirement when transparency_allowed is false: semi-transparent
    colours must be flattened as c_out = alpha * c + (1 - alpha) * 1.0, so the
    exported file contains no ExtGState alpha, no soft masks and no alpha
    channels. Returns the number of colours adjusted."""
    import matplotlib.colors as mcolors

    adjusted = 0

    def flat(color: Any) -> Any:
        nonlocal adjusted
        try:
            r, g, b, a = mcolors.to_rgba(color)
        except Exception:
            return color
        if a >= 0.999:
            return color
        adjusted += 1
        return (a * r + (1 - a), a * g + (1 - a), a * b + (1 - a), 1.0)

    def flat_array(arr: Any) -> Any:
        nonlocal adjusted
        try:
            import numpy as np
            a = np.asarray(arr, dtype=float)
            if a.ndim == 2 and a.shape[1] == 4 and (a[:, 3] < 0.999).any():
                alpha = a[:, 3:4]
                a[:, :3] = alpha * a[:, :3] + (1.0 - alpha)
                a[:, 3] = 1.0
                adjusted += 1
                return a
        except Exception:
            pass
        return arr

    for patch in fig.findobj(match=lambda x: hasattr(x, "get_facecolor") and hasattr(x, "set_facecolor")):
        try:
            patch.set_facecolor(flat(patch.get_facecolor()))
            patch.set_edgecolor(flat(patch.get_edgecolor()))
            if hasattr(patch, "set_alpha") and patch.get_alpha() not in (None, 1.0):
                try:
                    fc = mcolors.to_rgba(patch.get_facecolor())
                    a = float(patch.get_alpha())
                    if a < 0.999:
                        patch.set_facecolor((a * fc[0] + (1 - a), a * fc[1] + (1 - a), a * fc[2] + (1 - a), 1.0))
                        adjusted += 1
                    patch.set_alpha(1.0)
                except Exception:
                    patch.set_alpha(1.0)
        except Exception:
            continue
    import matplotlib.lines as mlines
    for ln in fig.findobj(match=mlines.Line2D):
        try:
            ln.set_color(flat(ln.get_color()))
            if ln.get_alpha() not in (None, 1.0):
                import matplotlib.colors as _mc
                c = _mc.to_rgba(ln.get_color())
                a = float(ln.get_alpha())
                ln.set_color((a * c[0] + (1 - a), a * c[1] + (1 - a), a * c[2] + (1 - a), 1.0))
                ln.set_alpha(1.0)
                adjusted += 1
        except Exception:
            continue
    import matplotlib.collections as mcollections
    for coll in fig.findobj(match=mcollections.Collection):
        try:
            if hasattr(coll, "get_facecolors") and len(coll.get_facecolors()):
                coll.set_facecolors(flat_array(coll.get_facecolors()))
            if hasattr(coll, "get_edgecolors") and len(coll.get_edgecolors()):
                coll.set_edgecolors(flat_array(coll.get_edgecolors()))
            if coll.get_alpha() not in (None, 1.0):
                coll.set_alpha(1.0)
        except Exception:
            continue
    import matplotlib.text as mtext
    for t in fig.findobj(match=mtext.Text):
        try:
            t.set_color(flat(t.get_color()))
            if t.get_alpha() not in (None, 1.0):
                c = mcolors.to_rgba(t.get_color())
                a = float(t.get_alpha())
                t.set_color((a * c[0] + (1 - a), a * c[1] + (1 - a), a * c[2] + (1 - a), 1.0))
                t.set_alpha(1.0)
        except Exception:
            continue
    return adjusted


def _outline_figure_text(fig: Any, warnings_list: List[str]) -> int:
    """Replace every Text artist with filled vector paths (fonts: "outline").

    After conversion the PDF/EPS contains no font objects and no extractable
    text, matching the contract's outline mode. Returns converted count."""
    import matplotlib.text as mtext
    from matplotlib.textpath import TextPath
    from matplotlib.patches import PathPatch
    from matplotlib.transforms import Affine2D

    try:
        fig.canvas.draw()
    except Exception:
        pass
    texts = [t for t in fig.findobj(match=mtext.Text) if t.get_visible() and str(t.get_text()).strip()]
    converted = 0
    for t in texts:
        try:
            s = str(t.get_text())
            tp = TextPath((0, 0), s, size=float(t.get_fontsize()), prop=t.get_fontproperties())
            ext = tp.get_extents()
            ha = str(t.get_ha())
            va = str(t.get_va())
            dx = {"left": -ext.x0, "center": -(ext.x0 + ext.width / 2.0), "right": -ext.x1}.get(ha, -ext.x0)
            dy = {"baseline": 0.0, "bottom": -ext.y0, "center": -(ext.y0 + ext.height / 2.0),
                  "center_baseline": -(ext.y0 + ext.height / 2.0), "top": -ext.y1}.get(va, 0.0)
            trans = Affine2D().translate(dx, dy).rotate_deg(float(t.get_rotation() or 0.0)) + t.get_transform()
            patch = PathPatch(tp, transform=trans, facecolor=t.get_color(), edgecolor="none",
                              lw=0, zorder=t.get_zorder(), clip_on=False)
            if t.axes is not None:
                t.axes.add_patch(patch)
                if t.get_clip_on():
                    try:
                        patch.set_clip_on(True)
                        patch.set_clip_path(t.axes.patch)
                    except Exception:
                        pass
            else:
                # tick labels / axis labels may have axes=None: draw at figure level
                fig.add_artist(patch)
            t.set_visible(False)
            converted += 1
        except Exception as exc:
            warnings_list.append(f"outline: failed to convert text {str(t.get_text())[:30]!r}: {exc}")
    return converted


# ---------------------------------------------------------------------------

_TIFF_COMPRESSION_PIL = {
    "NONE": "raw",
    "LZW": "tiff_lzw",
    "DEFLATE": "tiff_adobe_deflate",
    "PACKBITS": "packbits",
    "JPEG": "jpeg",
    "GROUP4": "group4",
}


def export_tiff(fig: Any, path: Path, spec: Dict[str, Any], warnings_list: List[str]) -> Dict[str, Any]:
    from PIL import Image
    import matplotlib
    import matplotlib.pyplot as plt

    dpi = float(spec.get("dpi") or 300)
    transparent = bool(spec.get("transparent"))
    color = ap.canon_color(spec.get("color_mode") or "RGB")
    comp = ap.canon_compression(spec.get("compression") or "LZW")
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".png", dir=str(path.parent))
    os.close(tmp_fd)
    tmp_png = Path(tmp_name)
    meta: Dict[str, Any] = {"compression_probe": True}
    # matplotlib truncates pixels with int(inch*dpi); at low dpi that truncation
    # exceeds the size tolerance. Render at a higher dpi and resample to the
    # exact rounded pixel dimensions so measured physical size stays truthful.
    w_in, h_in = [float(x) for x in fig.get_size_inches()]
    target_px = (max(1, int(round(w_in * dpi))), max(1, int(round(h_in * dpi))))
    render_dpi = max(dpi, 600.0)
    if w_in * render_dpi * h_in * render_dpi > 150_000_000:
        render_dpi = dpi
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fig.savefig(tmp_png, format="png", dpi=render_dpi, transparent=transparent,
                        facecolor="none" if transparent else "white", edgecolor="none")
        warnings_list.extend(str(w.message) for w in caught)
        meta["render_dpi"] = render_dpi
        with Image.open(tmp_png) as im:
            im.load()
            if im.size != target_px:
                im = im.resize(target_px, Image.LANCZOS)
            if transparent:
                if im.mode != "RGBA":
                    im = im.convert("RGBA")
            else:
                if im.mode in ("RGBA", "LA", "PA"):
                    # flatten alpha onto white
                    if im.mode != "RGBA":
                        im = im.convert("RGBA")
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    bg.paste(im.convert("RGB"), mask=im.getchannel("A"))
                    im = bg
                elif im.mode not in ("RGB", "L", "CMYK", "1"):
                    im = im.convert("RGB")

            if color == "CMYK":
                if transparent:
                    meta["note"] = "CMYK TIFF cannot carry alpha; transparency flattened"
                if im.mode == "RGBA":
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    bg.paste(im.convert("RGB"), mask=im.getchannel("A"))
                    im = bg
                im = im.convert("CMYK")
            elif color in ("GRAY", "BW"):
                if transparent and im.mode == "RGBA":
                    # keep alpha via LA
                    im = im.convert("LA")
                else:
                    im = im.convert("L" if color == "GRAY" else "1")
            else:  # RGB / RGBA
                if transparent:
                    im = im.convert("RGBA")
                else:
                    im = im.convert("RGB")

            pil_comp = _TIFF_COMPRESSION_PIL.get(comp, "tiff_lzw")
            if comp == "GROUP4" and im.mode != "1":
                # libtiff refuses GROUP4 for anything but 1-bit images
                im = im.convert("1")
                meta["note"] = (meta.get("note", "") + "; GROUP4 requires 1-bit: converted to mode 1").strip("; ")
            save_kwargs: Dict[str, Any] = {"dpi": (dpi, dpi), "compression": pil_comp}
            if comp == "JPEG":
                save_kwargs["quality"] = 95
            im.save(path, format="TIFF", **save_kwargs)
    finally:
        try:
            tmp_png.unlink()
        except Exception:
            pass
    return {"method": "matplotlib -> PNG -> Pillow TIFF", "compression": comp, "dpi": dpi, **meta}


def _save_pdf(fig: Any, path: Path, spec: Dict[str, Any], warnings_list: List[str]) -> None:
    import matplotlib.pyplot as plt
    dpi = float(spec.get("dpi") or 300)
    transparent = bool(spec.get("transparent"))
    comp = ap.canon_compression(spec.get("compression") or "DEFLATE")
    plt.rcParams["pdf.compression"] = 0 if comp == "NONE" else 9
    embed = spec.get("font_embedded")
    plt.rcParams["pdf.fonttype"] = 42 if (embed is None or bool(embed)) else 3
    plt.rcParams["pdf.use14corefonts"] = False
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        fig.savefig(path, format="pdf", dpi=dpi, transparent=transparent,
                    facecolor="none" if transparent else "white", edgecolor="none",
                    metadata={"Title": path.name, "Creator": "export_artwork.py"})
    warnings_list.extend(str(w.message) for w in caught)


def export_pdf(fig: Any, path: Path, spec: Dict[str, Any], warnings_list: List[str]) -> Dict[str, Any]:
    _save_pdf(fig, path, spec, warnings_list)
    info: Dict[str, Any] = {"method": "matplotlib PDF"}
    color = ap.canon_color(spec.get("color_mode") or "RGB")
    if color in ("CMYK", "GRAY"):
        info["color_conversion"] = pdf_cmyk.convert_pdf_color(path, color)
    return info


def export_eps(fig: Any, path: Path, spec: Dict[str, Any], warnings_list: List[str]) -> Dict[str, Any]:
    import matplotlib.pyplot as plt
    dpi = float(spec.get("dpi") or 300)
    transparent = bool(spec.get("transparent"))
    embed = spec.get("font_embedded")
    plt.rcParams["ps.fonttype"] = 42 if (embed is None or bool(embed)) else 3
    plt.rcParams["ps.useafm"] = False
    if transparent:
        warnings_list.append("PostScript/EPS does not support general background transparency; background was flattened")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        fig.savefig(path, format="eps", dpi=dpi, transparent=False,
                    facecolor="white", edgecolor="none")
    warnings_list.extend(str(w.message) for w in caught)
    info: Dict[str, Any] = {"method": "matplotlib EPS", "transparency_flattened": bool(transparent)}
    color = ap.canon_color(spec.get("color_mode") or "RGB")
    if color in ("CMYK", "GRAY"):
        info["color_conversion"] = pdf_cmyk.convert_eps_color(path, color)
    return info


# ---------------------------------------------------------------------------
# Result contract
# ---------------------------------------------------------------------------

def _load_case(req_data: Dict[str, Any], req_path: Path) -> Tuple[Dict[str, Any], Optional[Path]]:
    # If the requirements file itself carries the contract, it is the case file.
    if isinstance(req_data, dict) and ("output_contract" in req_data or "outputContract" in req_data):
        return req_data, req_path
    candidates = [req_path.parent / "case.json", Path("/input/case.json"), Path("/app/input/case.json")]
    for p in candidates:
        try:
            if p.exists() and p.resolve() != req_path.resolve():
                d = json.loads(p.read_text(encoding="utf-8-sig"))
                if isinstance(d, dict):
                    # Keep the case metadata/contract and make the passed requirements
                    # available under a nested key as well.
                    merged = dict(d)
                    if isinstance(req_data, dict):
                        merged["requirements_input"] = req_data
                        for k in ("case_id", "caseId"):
                            if k in req_data and k not in merged:
                                merged[k] = req_data[k]
                    return merged, p
        except Exception:
            continue
    if isinstance(req_data, dict) and any(k in req_data for k in ("case_id", "caseId", "id")):
        return req_data, req_path
    return {}, None


def _contract_fields(contract: Any) -> List[str]:
    names: List[str] = []
    if not contract:
        return names
    if isinstance(contract, str):
        return [contract]
    if isinstance(contract, list):
        for x in contract:
            if isinstance(x, str):
                names.append(x)
            elif isinstance(x, dict):
                for k in ("name", "field", "key", "id"):
                    if isinstance(x.get(k), str):
                        names.append(x[k]); break
        return names
    if isinstance(contract, dict):
        for key in ("required_fields", "requiredFields", "fields", "properties", "required", "keys",
                    "required_outputs", "requiredOutputs", "required_artifacts", "outputs_required"):
            v = contract.get(key)
            if isinstance(v, list):
                names.extend([x for x in v if isinstance(x, str)])
            elif isinstance(v, dict):
                names.extend([x for x in v.keys() if isinstance(x, str)])
        # outputs may declare field names
        for key in ("outputs", "artifacts", "files"):
            v = contract.get(key)
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict):
                        for k in ("name", "field", "result_field"):
                            if isinstance(x.get(k), str):
                                names.append(x[k]); break
    # unique preserving order
    out: List[str] = []
    for n in names:
        if n not in out:
            out.append(n)
    return out


def build_result(out_dir: Path, file_name: str, req: Path, fig_script: Path, spec: Dict[str, Any],
                 preflight: Dict[str, Any], case_data: Dict[str, Any], export_info: Dict[str, Any],
                 source_checks: Dict[str, Any], status: str, error: Optional[str] = None) -> Dict[str, Any]:
    case_id = (case_data.get("case_id") or case_data.get("caseId") or case_data.get("id")
               or spec.get("case_id") or req.stem)
    fig_path = out_dir / file_name
    preflight_path = out_dir / "preflight.json"
    checks = preflight.get("checks", {})
    failures = preflight.get("failures", [])
    all_pass = bool(preflight.get("all_pass"))
    limitations: List[str] = []
    if spec.get("transparent") and spec.get("format") == "EPS":
        limitations.append("EPS/PostScript has no general background alpha; transparency was flattened.")
    if spec.get("color_mode") in ("CMYK", "GRAY") and spec.get("format") in ("PDF", "EPS"):
        conv = export_info.get("color_conversion") or {}
        if conv and not conv.get("complete"):
            limitations.append("Colour-space post-processing was incomplete: " + "; ".join(conv.get("notes", [])))
    if failures:
        limitations.append("Failed checks: " + ", ".join(failures))
    if error:
        limitations.append(error)

    result: Dict[str, Any] = {
        "case_id": case_id,
        "status": status,
        "success": bool(all_pass and not error),
        "all_pass": all_pass,
        "figure_file": file_name,
        "output_file": str(fig_path),
        "file_path": str(fig_path),
        "figure_path": str(fig_path),
        "preflight_file": "preflight.json",
        "preflight_path": str(preflight_path),
        "artifacts": [
            {"path": file_name, "type": "figure", "format": spec.get("format"), "role": "primary_output"},
            {"path": "preflight.json", "type": "preflight_report", "role": "measured_checks"},
            {"path": "result.json", "type": "result_metadata", "role": "result"},
        ],
        "files": [file_name, "preflight.json", "result.json"],
        "outputs": [file_name, "preflight.json"],
        "output_files": [file_name, "preflight.json"],
        "preflight": preflight,
        "checks": checks,
        "checks_list": preflight.get("checks_list"),
        "measurements": preflight.get("measurements"),
        "metrics": {k: v.get("measured") for k, v in checks.items() if isinstance(v, dict)},
        "required": {k: v.get("required") for k, v in checks.items() if isinstance(v, dict)},
        "passes": {k: v.get("pass") for k, v in checks.items() if isinstance(v, dict)},
        "failures": failures,
        "limitations": limitations,
        "preflight_all_pass": all_pass,
        "preflight_passed": all_pass,
        "report_file": "preflight.json",
        "checks_file": "preflight.json",
        "source": {
            "requirements": str(req),
            "figure_script": str(fig_script),
            "figure_script_sha256": hashlib.sha256(fig_script.read_bytes()).hexdigest() if fig_script.exists() else None,
        },
        "export_info": export_info,
        "source_checks": source_checks,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generator": "export_artwork.py v1.0",
        "notes": [
            "All 'measured' values in preflight.json were read from the actual generated file.",
            "Vector PDF/EPS page geometry is resolution-independent; dpi applies to rasterized artists.",
        ],
    }
    contract = case_data.get("output_contract") or case_data.get("outputContract") or case_data.get("contract")
    if contract:
        result["output_contract"] = contract
        for field in _contract_fields(contract):
            if field in result:
                continue
            key = _norm(field)
            aliases = {
                "figurefile": file_name, "outputfile": str(fig_path), "filepath": str(fig_path),
                "figurepath": str(fig_path), "artifactpath": str(fig_path), "preflightfile": "preflight.json",
                "preflightpath": str(preflight_path), "preflight": preflight, "checks": checks,
                "allpass": all_pass, "caseid": case_id, "status": status, "summary": preflight.get("summary", ""),
                "metrics": result["metrics"], "failures": failures, "limitations": limitations,
                "measurements": preflight.get("measurements"), "requiredchecks": result["required"],
                "results": preflight.get("checks_list"), "checkslist": preflight.get("checks_list"),
                "artifacts": result["artifacts"], "files": result["files"],
                "preflightok": all_pass, "preflightpassed": all_pass, "passed": all_pass,
                "preflightallpass": all_pass, "reportfile": "preflight.json",
                "checksfile": "preflight.json", "outputartifacts": result["artifacts"],
                "outputfiles": result["files"],
                "outputs": result["outputs"],
                "outputpaths": result["outputs"],
            }
            if key in aliases:
                result[field] = aliases[key]
            else:
                result[field] = None
                limitations.append(f"output_contract field '{field}' had no automatic mapping; inspect/complete result.json")

    # Make the JSON-safe representation (convert non-serialisable to strings)
    def _safe(x: Any) -> Any:
        try:
            json.dumps(x)
            return x
        except Exception:
            if isinstance(x, dict):
                return {str(k): _safe(v) for k, v in x.items()}
            if isinstance(x, (list, tuple)):
                return [_safe(v) for v in x]
            return str(x)
    return _safe(result)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _contract_checks(spec: Dict[str, Any], m: Dict[str, Any]) -> Dict[str, Any]:
    """Build the preflight.json `checks` object in the exact contract shape
    (task.md §6.4): each entry is {required, measured, pass}, with the
    mandatory key set for the target format. Every measured value comes from
    `m`, i.e. from parsing the real exported file."""
    fmt = ap.canon_format(spec.get("format"))
    checks: Dict[str, Any] = {}

    # --- mandatory for all formats -------------------------------------
    meas_fmt = m.get("measured_format") or m.get("format")
    checks["format"] = {"required": fmt, "measured": meas_fmt, "pass": bool(meas_fmt == fmt)}

    wm = m.get("width_mm")
    if spec.get("width_mm") is not None:
        req_w = round(float(spec["width_mm"]), 3)
        checks["width_mm"] = {"required": req_w,
                              "measured": round(wm, 3) if isinstance(wm, (int, float)) else wm,
                              "pass": bool(isinstance(wm, (int, float)) and abs(wm - req_w) <= 0.5)}
    else:
        checks["width_mm"] = {"required": None,
                              "measured": round(wm, 3) if isinstance(wm, (int, float)) else wm,
                              "pass": isinstance(wm, (int, float))}

    hm = m.get("height_mm")
    if spec.get("max_height_mm"):
        cap = float(spec["max_height_mm"])
        checks["height_mm"] = {"required": f"<= {cap:g}",
                               "measured": round(hm, 3) if isinstance(hm, (int, float)) else hm,
                               "pass": bool(isinstance(hm, (int, float)) and hm <= cap + 0.1)}
    elif spec.get("height_mm") is not None:
        req_h = round(float(spec["height_mm"]), 3)
        checks["height_mm"] = {"required": req_h,
                               "measured": round(hm, 3) if isinstance(hm, (int, float)) else hm,
                               "pass": bool(isinstance(hm, (int, float)) and abs(hm - req_h) <= 0.5)}
    else:
        checks["height_mm"] = {"required": None,
                               "measured": round(hm, 3) if isinstance(hm, (int, float)) else hm,
                               "pass": isinstance(hm, (int, float))}

    # --- TIFF-specific --------------------------------------------------
    if fmt == "TIFF":
        if spec.get("dpi"):
            dx = m.get("dpi_x") or m.get("dpi")
            req_dpi = float(spec["dpi"])
            checks["dpi"] = {"required": req_dpi,
                             "measured": round(dx, 1) if isinstance(dx, (int, float)) else dx,
                             "pass": bool(isinstance(dx, (int, float)) and abs(dx - req_dpi) <= max(1.0, 0.01 * req_dpi))}
        if spec.get("color_mode"):
            spell_req = {"RGB": "RGB", "RGBA": "RGB", "CMYK": "CMYK", "GRAY": "Grayscale", "BW": "Grayscale"}
            req_cm = spell_req.get(str(spec["color_mode"]).upper(), str(spec["color_mode"]))
            raw_cm = str(m.get("color_mode") or "").upper()
            spell_meas = {"RGB": "RGB", "RGBA": "RGB", "CMYK": "CMYK", "SEPARATED": "CMYK",
                          "GRAY": "Grayscale", "GREY": "Grayscale", "BW": "Grayscale",
                          "MINISBLACK": "Grayscale", "MINISWHITE": "Grayscale", "L": "Grayscale", "1": "Grayscale"}
            meas_cm = spell_meas.get(raw_cm, m.get("color_mode"))
            checks["color_mode"] = {"required": req_cm, "measured": meas_cm, "pass": bool(meas_cm == req_cm)}
        if str(spec.get("compression") or "").upper() == "LZW":
            mc = m.get("compression")
            checks["compression"] = {"required": "LZW", "measured": mc,
                                     "pass": bool(str(mc or "").upper() == "LZW")}

    # --- PDF/EPS-specific ----------------------------------------------
    if fmt in {"PDF", "EPS"}:
        fmode = spec.get("fonts_mode") or "embed"
        if fmode == "outline":
            no_fonts = (m.get("font_object_count") or 0) == 0 and (m.get("font_names") in (None, [])) and \
                       (m.get("fonttype42_blocks") or 0) == 0 and (m.get("fonttype3_blocks") or 0) == 0 and \
                       (m.get("fonttype1_blocks") or 0) == 0 and (m.get("truetype_font_blocks") or 0) == 0
            no_text = (m.get("text_show_operator_count") or 0) == 0
            ok = bool(no_fonts and no_text)
            checks["fonts"] = {"required": "outline", "measured": "outlined (no fonts)" if ok else "fonts/text present",
                               "pass": ok}
        else:
            types = [str(t) for t in (m.get("font_types") or [])]
            label = "TrueType" if ("TrueType" in types or "CIDFontType2" in types) else \
                    ("Type1" if "Type1" in types else (types[0] if types else
                     ("TrueType" if (m.get("truetype_font_blocks") or m.get("fonttype42_blocks")) else "none")))
            no_type3 = (m.get("type3_font_count") or 0) == 0 and (m.get("fonttype3_blocks") or 0) == 0
            has_fonts = (m.get("font_object_count") or 0) > 0 or (m.get("font_names") or []) != []
            text_ok = (m.get("text_show_operator_count") or 0) > 0
            ok = bool(m.get("font_embedded")) and no_type3 and has_fonts and text_ok
            checks["fonts"] = {"required": "embed", "measured": label, "pass": ok}
        lw_req = spec.get("line_width_pt")
        if lw_req is not None:
            lw = m.get("line_width_min_pt")
            checks["min_line_width_pt"] = {"required": f">= {float(lw_req):g}",
                                           "measured": round(lw, 4) if isinstance(lw, (int, float)) else lw,
                                           "pass": bool(isinstance(lw, (int, float)) and lw >= float(lw_req) - 1e-3)}
        if fmt == "PDF" and (m.get("image_count") or 0) > 0 and spec.get("dpi"):
            ed = m.get("min_image_effective_dpi")
            checks["dpi"] = {"required": float(spec["dpi"]), "measured": ed,
                             "pass": bool(isinstance(ed, (int, float)) and ed >= float(spec["dpi"]) - 1.0)}

    # --- transparency when the contract forbids it ----------------------
    if spec.get("no_transparency"):
        if fmt == "TIFF":
            has_alpha = bool(m.get("has_alpha"))
            measured = "alpha channel" if has_alpha else "none"
        else:
            ao = bool(m.get("has_alpha_objects"))
            sm = bool(m.get("has_smask"))
            has_alpha = ao or sm
            measured = ("alpha ExtGState" if ao else "soft mask") if has_alpha else "none"
        checks["transparency"] = {"required": "none", "measured": measured, "pass": not has_alpha}

    # --- mandatory for all formats -------------------------------------
    size_bytes = m.get("file_size_bytes")
    mb = (size_bytes / 1048576.0) if isinstance(size_bytes, (int, float)) else None
    if spec.get("max_file_size_bytes"):
        limit_mb = float(spec["max_file_size_bytes"]) / 1048576.0
        checks["file_size_mb"] = {"required": f"<= {limit_mb:g}",
                                  "measured": round(mb, 4) if mb is not None else None,
                                  "pass": bool(mb is not None and mb <= limit_mb)}
    else:
        checks["file_size_mb"] = {"required": None,
                                  "measured": round(mb, 4) if mb is not None else None,
                                  "pass": mb is not None}
    return checks


def main(argv: Optional[List[str]] = None) -> int:
    ap_parser = argparse.ArgumentParser(description="Export a matplotlib figure and preflight the real file.")
    ap_parser.add_argument("requirements", help="requirements JSON (technical spec or case.json)")
    ap_parser.add_argument("figure_script", help="Python script defining make_figure()")
    ap_parser.add_argument("output_dir", help="directory for the exported file and reports")
    args = ap_parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    req_path = Path(args.requirements).resolve()
    fig_script = Path(args.figure_script).resolve()
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    data: Dict[str, Any] = {}
    error: Optional[str] = None
    status = "failed"
    export_info: Dict[str, Any] = {}
    source_checks: Dict[str, Any] = {}
    preflight: Dict[str, Any] = {}
    spec: Dict[str, Any] = {"format": ap.canon_format(fig_script.suffix), "file_name": "figure"}
    case_data: Dict[str, Any] = {}
    file_name = "figure"
    fig = None
    warnings_list: List[str] = []

    try:
        data = json.loads(req_path.read_text(encoding="utf-8-sig"))
        case_data, _ = _load_case(data, req_path)
        # Follow an indirection such as {"requirements_file": "spec.json"} or
        # {"requirements": "spec.json"} when one is present.
        for ref_key in ("requirements_file", "requirements_path", "spec_file", "spec_path", "config_file"):
            ref = data.get(ref_key) if isinstance(data, dict) else None
            if isinstance(ref, str) and ref.lower().endswith(".json"):
                ref_path = (req_path.parent / ref).resolve()
                if ref_path.exists():
                    data = json.loads(ref_path.read_text(encoding="utf-8-sig"))
                    break
        if isinstance(data, dict) and isinstance(data.get("requirements"), str) and data["requirements"].lower().endswith(".json"):
            ref_path = (req_path.parent / data["requirements"]).resolve()
            if ref_path.exists():
                data = json.loads(ref_path.read_text(encoding="utf-8-sig"))
        # Merge: top-level case data may hold the requirements too.
        merge_sources: List[Any] = [case_data, data]
        # Parse twice: first to learn size, then normalize with the figure's aspect ratio.
        spec = parse_spec(data, None)
        if not spec.get("file_name"):
            spec2 = parse_spec(case_data, None)
            for k, v in spec2.items():
                spec.setdefault(k, v)
        # Ensure case_id
        if not spec.get("case_id"):
            spec["case_id"] = case_data.get("case_id") or data.get("case_id")

        # import matplotlib and configure style before the supplied script runs
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.figure import Figure

        fmt = ap.canon_format(spec.get("format"))
        if not fmt:
            raise ValueError(
                "cannot determine target format: the requirements gave neither a "
                "format field nor a file name with a .tiff/.pdf/.eps extension")
        if fmt not in {"TIFF", "PDF", "EPS"}:
            raise ValueError(f"unsupported target format: {spec.get('format')!r} (expected TIFF, PDF or EPS)")

        # font configuration
        req_family = spec.get("font_family")
        available_family, fallbacks = _find_font_family(req_family)
        cjk_font = _find_cjk_font()
        font_chain: List[str] = []
        if available_family:
            font_chain.append(available_family)
        font_chain.extend([f for f in fallbacks if f not in font_chain])
        if cjk_font and cjk_font not in font_chain:
            font_chain.append(cjk_font)
        if not font_chain:
            font_chain = ["DejaVu Sans"]
        plt.rcParams["font.family"] = font_chain
        plt.rcParams["axes.unicode_minus"] = False
        if available_family is None and req_family:
            warnings_list.append(f"requested font family '{req_family}' not found; using {font_chain[0]}")
        spec["font_family_used"] = font_chain[0]
        spec["font_family_requested"] = req_family
        spec["font_family_chain"] = font_chain

        # rcParams defaults for line widths before the script builds artists
        min_lw = spec.get("line_width_pt")
        if min_lw:
            plt.rcParams["lines.linewidth"] = max(float(plt.rcParams.get("lines.linewidth", 1.5)), float(min_lw))
            plt.rcParams["patch.linewidth"] = max(float(plt.rcParams.get("patch.linewidth", 1.0)), float(min_lw))
            plt.rcParams["axes.linewidth"] = max(float(plt.rcParams.get("axes.linewidth", 0.8)), float(min_lw))

        fig, make_warnings, module = _load_figure_script(fig_script)
        warnings_list.extend(make_warnings)

        # Apply requested font family to every artist (after the script may have set its own rcParams).
        _apply_font(fig, font_chain)
        if spec.get("min_font_size_pt"):
            _apply_min_font_size(fig, float(spec["min_font_size_pt"]))
        if min_lw:
            _apply_min_linewidth(fig, float(min_lw))

        # Determine target size: if only one dim was known before the figure existed, fill it now.
        if spec.get("width_mm") is None and spec.get("height_mm") is None:
            pass
        elif spec.get("width_mm") is None:
            orig_w, orig_h = fig.get_size_inches()
            spec["width_mm"] = float(spec["height_mm"]) * (orig_w / orig_h)
        elif spec.get("height_mm") is None:
            orig_w, orig_h = fig.get_size_inches()
            spec["height_mm"] = float(spec["width_mm"]) * (orig_h / orig_w)

        # Contract: max_height_mm is an upper bound, not an exact height.
        if spec.get("max_height_mm") and spec.get("height_mm") and \
                float(spec["height_mm"]) > float(spec["max_height_mm"]):
            spec["height_mm"] = float(spec["max_height_mm"])

        if spec.get("width_mm") and spec.get("height_mm"):
            orig_w, orig_h = [float(x) for x in fig.get_size_inches()]
            fig.set_size_inches(float(spec["width_mm"]) / 25.4, float(spec["height_mm"]) / 25.4, forward=True)
            spec["original_figure_size_in"] = [orig_w, orig_h]

        # Layout: keep the requested physical size, but fix clipped text when possible.
        clipped, clipped_texts = _text_clipping(fig)
        spec["layout_fix"] = "none"
        if clipped:
            try:
                fig.tight_layout(pad=0.3)
                spec["layout_fix"] = "tight_layout"
            except Exception:
                spec["layout_fix"] = "tight_layout_failed"
            clipped, clipped_texts = _text_clipping(fig)

        # Background handling: transparent -> let savefig make patches transparent; opaque -> white.
        if spec.get("no_transparency"):
            # Contract: no alpha anywhere; semi-transparent colours are composited
            # onto white and the background is always opaque.
            spec["transparent"] = False
            n_flat = _flatten_alpha_artists(fig)
            if n_flat:
                spec["alpha_flattened_colours"] = n_flat
        if spec.get("transparent"):
            fig.patch.set_alpha(0.0)
            for ax in fig.axes:
                try:
                    ax.patch.set_alpha(0.0)
                except Exception:
                    pass
        else:
            fig.patch.set_alpha(1.0)
            try:
                fig.patch.set_facecolor(spec.get("background_color") or "white")
            except Exception:
                fig.patch.set_facecolor("white")
                warnings_list.append(
                    f"unrecognized background_color {spec.get('background_color')!r}; used white")

        # Target file name
        file_name = Path(spec["file_name"]).name
        fmt = ap.canon_format(spec.get("format"))
        # If the user-provided name conflicts with the explicit format, keep the exact name but
        # export using the explicit format (report will record the real container format).
        target = out_dir / file_name
        if target.exists():
            target.unlink()

        # Contract fonts=outline (PDF/EPS): convert all text to vector paths so the
        # file contains no font objects and no extractable text.
        if spec.get("fonts_mode") == "outline" and fmt in {"PDF", "EPS"}:
            n_out = _outline_figure_text(fig, warnings_list)
            spec["outlined_text_count"] = n_out

        # Source-level preview checks (also serves as fallback visual proof for formats without a local renderer)
        fd_prev, prev_name = tempfile.mkstemp(prefix=".source_preview_", suffix=".png", dir=str(out_dir))
        os.close(fd_prev)
        tmp_png = Path(prev_name)
        try:
            try:
                tmp_png.unlink()
            except Exception:
                pass
            prev_info = _render_source_preview(fig, tmp_png)
            ink = prev_info.get("ink_fraction")
            if ink is not None and ink <= 1e-6:
                raise ValueError(
                    "figure contains no visible content (ink_fraction=0); "
                    "refusing to report a blank export as valid")
            source_checks.update({
                "text_clipped": bool(clipped),
                "clipped_texts": clipped_texts[:20],
                "edge_ink_touch": prev_info.get("edge_ink_touch"),
                "preview_width": prev_info.get("preview_width"),
                "preview_height": prev_info.get("preview_height"),
                "ink_fraction": prev_info.get("ink_fraction"),
                "preview_error": prev_info.get("error"),
                "glyph_warnings": [w for w in warnings_list if "Glyph" in w or "missing from font" in w],
                "warnings": warnings_list[:50],
                "source_line_width_min_pt": _measure_source_linewidth(fig),
                "source_font_size_min_pt": _measure_source_fontsize(fig),
                "font_family_requested": req_family,
                "font_family_used": font_chain[0],
            })
        finally:
            try:
                tmp_png.unlink()
            except Exception:
                pass

        # Export
        if fmt == "TIFF":
            export_info = export_tiff(fig, target, spec, warnings_list)
        elif fmt == "PDF":
            export_info = export_pdf(fig, target, spec, warnings_list)
        elif fmt == "EPS":
            export_info = export_eps(fig, target, spec, warnings_list)
        else:
            raise ValueError(f"unsupported format {fmt}")

        # If the file is over the configured limit, try the least invasive allowed optimisation.
        limit = spec.get("max_file_size_bytes")
        if limit and target.exists() and target.stat().st_size > int(limit):
            tried = []
            if fmt == "EPS" and spec.get("font_embedded") is not True:
                # Type 3 fonts are usually smaller than embedded TrueType for EPS; compare both.
                old = target.read_bytes()
                old_size = len(old)
                spec_try = dict(spec); spec_try["font_embedded"] = False
                tmp_eps = target.with_name(target.stem + "_t3.eps")
                export_eps(fig, tmp_eps, spec_try, [])
                if tmp_eps.exists() and tmp_eps.stat().st_size < old_size:
                    shutil.move(str(tmp_eps), str(target)); tried.append("EPS fonttype=3")
                else:
                    tmp_eps.unlink(missing_ok=True)
            if fmt == "TIFF" and not spec.get("compression"):
                # choose the smallest among deflate/lzw
                pass
            export_info["size_optimization"] = tried or ["no safe size reduction applied"]
        elif limit:
            export_info["size_optimization"] = ["within limit"]

        # Final preflight measurement
        # Render check via a temporary prefix file; do not leave preview artefacts in /app/output.
        render_info = ap.try_render_preview(target, fmt, out_dir)
        if render_info.get("preview_path"):
            try:
                Path(render_info["preview_path"]).unlink()
            except Exception:
                pass
            # keep the measured preview only as a temporary path, not a deliverable
            render_info["preview_path"] = None

        # Update source_checks with any warnings discovered during export
        source_checks["glyph_warnings"] = [w for w in warnings_list if "Glyph" in w or "missing from font" in w]
        source_checks["warnings"] = warnings_list[:80]

        preflight = ap.build_preflight(target, spec, source_checks=source_checks, render_info=render_info)
        preflight["export_info"] = export_info
        preflight["case_id"] = spec.get("case_id") or case_data.get("case_id")
        preflight["summary"] = {
            "all_pass": preflight["all_pass"],
            "checked": len(preflight["checks"]),
            "failed": preflight["failures"],
        }
        # Contract preflight.json (task.md §6.4): file / checks / all_pass with the
        # exact mandatory key names; the extended internal report goes to
        # preflight_internal.json.
        contract_checks = _contract_checks(spec, preflight.get("measurements") or {})
        contract = {
            "file": file_name,
            "checks": contract_checks,
            "all_pass": all(c.get("pass") for c in contract_checks.values()) if contract_checks else False,
        }
        preflight_path = out_dir / "preflight.json"
        preflight_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            (out_dir / "preflight_internal.json").write_text(
                json.dumps(preflight, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

        result = build_result(out_dir, file_name, req_path, fig_script, spec, preflight, case_data,
                              export_info, source_checks,
                              status="completed" if contract["all_pass"] else "partial")
        (out_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        status = result["status"]
        print(json.dumps({"status": status, "all_pass": contract["all_pass"], "output_file": str(target),
                          "failed_checks": [k for k, c in contract_checks.items() if not c.get("pass")]}, ensure_ascii=False))
    except BaseException as exc:  # noqa: BLE001 - SystemExit from a supplied script must still produce a report
        error = f"{type(exc).__name__}: {exc}"
        tb = traceback.format_exc()
        # Write an honest failure report even when export failed, in the contract shape.
        preflight = {
            "schema_version": "1.0",
            "file": {"path": str(out_dir / file_name), "name": file_name, "format": spec.get("format")},
            "requirements_applied": spec,
            "measurements": {"readable": False, "errors": [error]},
            "source_checks": source_checks,
            "checks": {"export": {"required": True, "measured": False, "pass": False, "note": error}},
            "checks_list": [{"metric": "export", "required": True, "measured": False, "pass": False, "note": error}],
            "failures": ["export"],
            "all_pass": False,
            "summary": {"all_pass": False, "checked": 1, "failed": ["export"]},
            "error": error,
            "traceback": tb,
        }
        try:
            (out_dir / "preflight.json").write_text(json.dumps(
                {"file": file_name, "checks": {}, "all_pass": False, "error": error},
                ensure_ascii=False, indent=2), encoding="utf-8")
            (out_dir / "preflight_internal.json").write_text(
                json.dumps(preflight, ensure_ascii=False, indent=2), encoding="utf-8")
            result = build_result(out_dir, file_name, req_path, fig_script, spec, preflight, case_data,
                                  export_info, source_checks, status="failed", error=error)
            (out_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        print(json.dumps({"status": "failed", "error": error}, ensure_ascii=False), file=sys.stderr)
    finally:
        try:
            if fig is not None:
                import matplotlib.pyplot as plt
                plt.close(fig)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
