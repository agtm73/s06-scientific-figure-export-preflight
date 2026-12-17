# Requirements, aliases and preflight reference

## 1. Command

```bash
python /skills/weekly-skill/scripts/export_artwork.py <requirements.json> <figure_script.py> <output_dir>
# equivalent root launcher:
python /skills/weekly-skill/export_artwork.py <requirements.json> <figure_script.py> <output_dir>
```

`<figure_script.py>` must define `make_figure()` returning a matplotlib `Figure` (or `(fig, ...)`; a bare Axes is also accepted through `.figure`). The script may load data relative to its own directory.

Outputs written to `<output_dir>`:

- the file named by `file_name` (TIFF, PDF or EPS);
- `preflight.json` — every check has `required`, `measured`, `pass`, plus `all_pass`, `failures`, `checks_list`;
- `result.json` — `case_id`, file paths, checks/metrics, artifacts, limitations, and any `output_contract` fields that can be mapped automatically.

## 2. Requirements JSON fields

The parser accepts flat JSON, nested objects (e.g. `physical_size.width_mm`, `font.family`, `output.file_name`), English or Chinese keys, and values with units (`"85 mm"`, `"600 dpi"`, `"2 MB"`).

| Meaning | Accepted keys / forms |
|---|---|
| file name | `file_name`, `filename`, `output_file`, `output_filename`, `target_filename`, `output_name`, `文件名`, `输出文件名` |
| format | `format`, `file_format`, `output_format`, `target_format`, `file_type`, `格式`, `文件格式`; `tif/tiff`, `pdf`, `eps` |
| physical size | `width_mm`, `height_mm`, `width_cm`, `width_in`/`width_inch`, `width_pt`, `width_px` with `dpi`; `width`/`height` + `unit`; `physical_size`/`size`/`dimensions` object or `[w,h]`; `physical_width_mm`, `figure_width_mm` |
| resolution | `dpi`, `resolution_dpi`, `output_dpi`, `ppi`, `resolution`; number or `"600 dpi"` |
| colour mode | `color_mode`, `colour_mode`, `color_space`, `colorspace`, `color.mode`, `色彩模式`, `颜色模式`; RGB/RGBA/CMYK/GRAY/Gray/BW |
| compression | `compression`, `compress`, `tiff_compression`, `image_compression`, `compression.type`, `压缩方式`; NONE/raw, LZW, DEFLATE/ZIP, PACKBITS, JPEG, GROUP4 |
| font | `font_family`, `font_name`, `font.family`, `font`, `字体`; `font_size_pt`, `min_font_size_pt` |
| font embedding | `font_embedded`, `embed_fonts`, `embed_font`, `font_embedding`, `font.embed`, `嵌入字体` |
| transparency | `transparent`, `transparency`, `background_transparent`, `transparency_mode`, `透明度`; true/preserve/keep vs false/flatten/opaque |
| line width | `line_width_pt`, `min_line_width_pt`, `linewidth_pt`, `line_width`, `line_width.value` + `unit`, `线宽` |
| file size | `max_file_size_bytes`, `max_file_size_kb`, `max_file_size_mb`, `max_size_kb`, `max_size_mb`, `max_file_size`, `max_size`, `最大文件大小` |
| vector | `require_vector`, `vector`, `vector_required`, `vector_preserve`, `vector_only`, `pure_vector` |
| pages | `page_count`, `pages`, `页数` |

If only `width` or only `height` is given, the figure's own aspect ratio is preserved. If `color_mode` is `RGBA`, transparency is enabled unless explicitly disabled.

## 3. Export decisions

- Physical size is set with `Figure.set_size_inches()`; `bbox_inches='tight'` is not used because it changes physical size.
- If text extends outside the canvas, `tight_layout(pad=0.3)` is tried once and the result is re-measured. Any residual clipping is reported as a failed `text_clipped` check.
- Font: requested family is looked up with matplotlib's font manager; common metric-compatible fallbacks are tried, and the actual family used is recorded. A CJK fallback is appended only if a CJK font is installed.
- Line width: all visible `Line2D`, `Patch`/spine and `Collection` stroke widths above zero are raised to at least the requested value. Text/path resets are ignored when measuring.
- TIFF: rendered with matplotlib then converted with Pillow; opaque files are flattened onto white; RGB/RGBA/CMYK/GRAY/BW and TIFF compression are set explicitly; DPI and pixel dimensions are written.
- PDF: matplotlib PDF backend; `pdf.fonttype=42` for embedded TrueType (Type 3 only when embedding is explicitly disabled); Flate compression unless `compression: none`; CMYK/GRAY conversion is done by rewriting actual vector colour operators and `/DeviceRGB` resources.
- EPS: matplotlib PostScript backend; `ps.fonttype=42` for embedded fonts; CMYK/GRAY is rewritten with `setcmykcolor`/`setgray`. EPS/PostScript has no general background alpha, so transparent requests are flattened and reported.
- EPS with an embedded RGB raster image cannot be fully converted to CMYK; PDF with RGB images is reported as `MIXED`, not `CMYK`.
- If `max_file_size_bytes` is exceeded, only safe options are attempted (e.g. EPS Type 3 font when embedding is not required). The script never silently changes DPI, physical size, colour mode or compression to meet a size limit.

## 4. Preflight check keys

`preflight.json` contains `checks` (dict) and `checks_list` (list). Each entry has exactly:

```json
{"required": ..., "measured": ..., "pass": true|false}
```

plus optional `method`, `tolerance_mm`, `applicable`, `note`, `warning`.

Keys:

| key | measured from |
|---|---|
| `file_readable` | structural parse of the real file |
| `render_ok` | Pillow verify (TIFF) / `pdftoppm` render (PDF) / structural parse |
| `file_name`, `format` | actual path / container signature |
| `width_mm`, `height_mm` | TIFF pixel size ÷ DPI; PDF MediaBox; EPS HiResBoundingBox |
| `dpi` | TIFF X/Y resolution tags; N/A for vector formats (reported `applicable:false`) |
| `color_mode` | TIFF mode/tags; PDF content-stream colour operators + image colour spaces; EPS colour operators |
| `compression` | TIFF Compression tag; PDF `/Filter`; EPS = NONE |
| `font_family` | `/BaseFont`/`/FontName` (PDF), `/FullName`/`/FamilyName` (EPS); N/A for TIFF |
| `font_embedded` | `/FontFile*` or Type 3 (PDF); `PS-TrueTypeFont`/`/FontType 42/3` blocks (EPS) |
| `transparent` | TIFF alpha range; PDF page background fill; EPS alpha extension |
| `line_width_pt` | min width used by PDF stroking operators; min `setlinewidth` (EPS); source artists for TIFF |
| `file_size_bytes` | `stat()` of the real file |
| `vector_elements` | vector path operator count and raster image count |
| `page_count` | PDF page objects |
| `text_clipped` | matplotlib text bbox outside canvas after layout fix |
| `edge_ink_touch` | heuristic preview border-ink check; informational, never fails alone |
| `glyph_warnings` | matplotlib missing-glyph warnings captured during make/save |

`all_pass` is true only when every check with `pass == false` is absent; `failures` lists failing keys.

## 5. Honest limits

- CMYK/GRAY PDF/EPS conversion uses a naive, non-ICC formula and cannot convert raster image pixels or complex shadings; such files are reported as `MIXED` or incomplete.
- Vector PDF/EPS have no intrinsic DPI; the requested DPI controls rasterized artists only.
- TIFF stores no font objects, so font checks are N/A and the source family is recorded in `source_checks`.
- EPS has no general background transparency; a transparent request fails the `transparent` check honestly.
- Fonts must exist in the runtime. A missing requested font is recorded as a fallback; `font_family` then fails rather than claiming the requested family was used.
