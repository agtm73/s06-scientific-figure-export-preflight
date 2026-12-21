---
name: scientific-figure-export-preflight
description: Export a supplied matplotlib make_figure() script to TIFF, PDF or EPS according to a technical requirements JSON (physical size, DPI, colour mode, compression, fonts, transparency, line width, file size, vector preservation), preflight the genuinely generated file, and write preflight.json plus result.json.
---

# Scientific figure export and file preflight

In Harbor, read `/input/case.json` and `/input/task.md` first, then read the actual requirements JSON and figure script referenced there. Honour the case `case_id` and every field of its `output_contract`. Work in `/app/work`; write final files to `/app/output`.

## When to use

Use when a case supplies:
- a technical requirements JSON (often `case.json` itself, or a file referenced by it), and
- a Python script defining `make_figure()` that returns a matplotlib `Figure`,
and asks for an exported TIFF/PDF/EPS plus a `preflight.json` whose measured values come from the real generated file.

Do not invent measurements, resize a raster to fake DPI, or change scientific content, data, axes, colours or layout beyond the requested technical specification.

## Procedure

1. **Resolve inputs.**
   - Read `/input/case.json`, `/input/task.md`, and any referenced files. Identify the requirements JSON path and the `make_figure` script path.
   - If the requirements are embedded in `case.json`, pass `case.json` as `<requirements.json>`. If `case.json` names the figure script (`figure_script`, `script`, `figure`, or a path in `task.md`), pass that script; never pass `case.json` as the figure script.
   - Do not guess missing values; if a required field is ambiguous, keep it in `limitations` rather than fabricating it.

2. **Run the exporter (fixed CLI).**

   ```bash
   python /skills/weekly-skill/scripts/export_artwork.py \
     <requirements.json> <figure_script.py> /app/output
   ```

   The root launcher `/skills/weekly-skill/export_artwork.py` accepts the same three arguments. Run it with the case's real paths. It creates the named output file, `preflight.json` and `result.json`.

   Before running:
   - If `/skills/weekly-skill/` does not exist, locate `export_artwork.py` in the directory containing this `SKILL.md` and use that path instead; the CLI contract (`<requirements.json> <figure_script.py> <output_dir>`) is unchanged.
   - Use `python3` if `python` is not on PATH.
   - The exporter needs `matplotlib`, `numpy` and `Pillow` (see `requirements.txt`). If an import fails, install them once with `pip install -r requirements.txt` (or `pip install matplotlib numpy Pillow`) and re-run; record this in `limitations`.

3. **Read the preflight result.**
   - Open `/app/output/preflight.json`; check `all_pass` and the per-check `pass` flags.
   - The report follows the published contract (task.md §6.4): top level is `file` / `checks` / `all_pass`; every check has `required`, `measured`, `pass`, and `measured` was parsed from the real file. Mandatory keys: `format`, `width_mm`, `height_mm`, `file_size_mb` for every format; TIFF adds `dpi`, `color_mode` (and `compression` when LZW is required); PDF/EPS add `fonts`, `min_line_width_pt` (and `dpi` when a PDF embeds bitmaps); `transparency` is present when `transparency_allowed` is false. The extended internal report is in `preflight_internal.json`.
   - If a check fails, inspect whether the cause is fixable without violating the task (for example a wrong input path, a missing font, or a size limit). Re-run the exporter after a safe fix and re-read the new `preflight.json`. Never hand-edit a measured value or set `pass: true` by hand.

4. **Complete `result.json` against the contract.**
   - The exporter already writes `case_id`, `figure_file`, `preflight_file`, `preflight`, `checks`, `metrics`, `all_pass`, `failures`, `artifacts`, `limitations`, and maps common `output_contract` fields.
   - Compare `/app/output/result.json` with the actual `output_contract` in `/input/case.json`. If a required field has no automatic mapping, fill it from the real file/preflight values; do not leave a required field absent.
   - Keep honest `status`: `completed` only when `all_pass` is true; otherwise `partial` or `failed` with the failed checks listed.

5. **Final visual and file check.**
   - Confirm the target file exists with the exact `file_name`, opens/parses, and has the requested physical size and format.
   - If a PDF renderer (`pdftoppm`) is available, inspect the preview; otherwise rely on `render_ok`, `text_clipped`, `glyph_warnings` and structural measurements, and state explicitly in `limitations` that a render-level check was not possible. Do not claim visual completeness you did not verify.
   - Do not place preview PNGs, logs or credentials into `/app/output` unless the contract explicitly requires them. Never put API keys or account data in any file.

6. **Report.**
   - In the final message, state the actual output path, `all_pass`, failed checks (if any), and unresolved limitations. Do not claim a hidden score.

## Rules and failure handling

- **Canonical input schema (v2 contract)**: `journal`, `file_name`, `format`, `width_mm`, `max_height_mm`, `dpi`, `color_mode`, `compression`, `transparency_allowed`, `fonts`, `min_line_width_pt`, `max_file_size_mb`. `width_mm` is exact (±0.5 mm); `max_height_mm` is an upper bound and the figure's aspect ratio is preserved under it; `color_mode`/`compression` apply to TIFF only; `fonts` is `embed` (embedded non-Type-3 fonts, extractable text) or `outline` (all text converted to vector paths, no fonts); `min_line_width_pt` applies to every stroke in PDF/EPS; `transparency_allowed: false` means no alpha anywhere and semi-transparent colours are composited onto white. Alias spellings are still accepted, but the canonical keys take precedence.
- **Physical size wins over the script's default figsize**: the exporter calls `set_size_inches()`; it does not use `bbox_inches='tight'`.
- **Fonts**: the requested family must exist in the runtime; otherwise the exporter uses a documented fallback and the `font_family` check fails honestly. Do not claim the requested font was used.
- **Transparency**: EPS/PostScript has no general background alpha; the exporter flattens and reports the limitation.
- **Colour**: CMYK/GRAY is implemented for vector PDF/EPS by rewriting real colour operators; embedded RGB raster images are reported as `MIXED`, not mislabelled CMYK.
- **DPI**: for vector PDF/EPS, DPI is not applicable to page geometry; it is applied to rasterized artists and reported with `applicable:false`.
- **Size limit**: the exporter never silently lowers DPI, physical size or quality to meet a limit; it reports the failure.
- **Missing `make_figure()` / unreadable script**: the exporter writes an honest failed `preflight.json` and `result.json`; report the error instead of fabricating output.
- **Unsupported format**: only TIFF, PDF and EPS are in scope. Do not substitute another format.

For the complete alias table, preflight keys and export decisions, read [references/interface.md](references/interface.md).
