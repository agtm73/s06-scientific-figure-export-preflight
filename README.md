# S06 · 规范导出与文件检查 Skill

本目录可直接作为北化分站第二期 S06（`challenge-aa714625`）的提交包根目录。入口为 `SKILL.md`，运行时主脚本为 `export_artwork.py`（根目录启动器）或 `scripts/export_artwork.py`。

## 快速开始

```bash
python export_artwork.py <requirements.json> <figure_script.py> <output_dir>
```

- `<requirements.json>`：技术要求 JSON；也可以是包含 `requirements` / `output_contract` 的 `case.json`。
- `<figure_script.py>`：定义 `make_figure()` 的 matplotlib 作图脚本。
- `<output_dir>`：输出目录，生成指定图文件、`preflight.json`、`result.json`。

示例：

```bash
python export_artwork.py examples/sample_requirements.json examples/sample_make_figure.py /tmp/out
```

## 目录

| 路径 | 作用 |
|---|---|
| `SKILL.md` | Skill 入口（YAML frontmatter + 可执行步骤） |
| `export_artwork.py` | 根目录启动器，调用 `scripts/export_artwork.py` |
| `scripts/export_artwork.py` | 配置解析、matplotlib 导出、结果契约 |
| `scripts/artwork_preflight.py` | TIFF/PDF/EPS 实测与预检报告 |
| `scripts/pdf_cmyk.py` | PDF/EPS 矢量 CMYK/GRAY 颜色算子后处理 |
| `references/interface.md` | 字段别名、导出决策、预检键、限制 |
| `examples/` | 最小输入与示意输出（明确标注为示例） |
| `SUBMISSION.md` | 好任务 / 好作品 / 好效果 |
| `requirements.txt` | 依赖说明（matplotlib、numpy、Pillow） |
| `LICENSE` | MIT License |

## 依赖

- Python 3.10+
- `matplotlib`（3.6+ 建议）、`numpy`、`Pillow`
- 可选：`pdftoppm`（poppler）用于 PDF 实际渲染检查；没有时 PDF 以结构解析为准，并在报告中注明。

## 边界

- 只处理 TIFF、PDF、EPS 三种目标格式。
- EPS/PostScript 不支持通用背景透明；透明请求会被压平并在预检中如实失败。
- PDF/EPS 的 CMYK/GRAY 转换针对矢量算子；内嵌 RGB 栅格图像不会被转换，报告为 `MIXED`。
- 矢量 PDF/EPS 的 DPI 仅作用于位图元素；页面几何与 DPI 无关。
- 不伪造测量值、不改变原图科学内容、不静默降低 DPI/物理尺寸来满足文件大小。
