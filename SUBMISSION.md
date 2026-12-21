# 好任务

本 Skill 面向“规范导出与文件检查”中的**给定作图脚本 → 规范图文件 + 可复核预检**这一类任务。典型输入是技术要求 JSON（目标文件名、TIFF/PDF/EPS、物理尺寸、分辨率、颜色模式、压缩方式、字体与嵌入、透明度、线宽、文件大小限制、矢量保留）和定义了 `make_figure()` 的 Python 作图脚本；期望产出是按要求导出的实际图文件、逐项给出 `required`/`measured`/`pass` 与 `all_pass` 的 `preflight.json`，以及包含 `case_id` 与案例 `output_contract` 字段的 `result.json`。

本 Skill 明确不处理：新增科学数据分析、重画科研内容、替换原图数据或坐标；不把位图插值放大冒充高分辨率；不声称在未实际运行的软件中“验证过兼容”；不把内嵌 RGB 图像谎称为已转为 CMYK。它值得做，是因为科研图在预览、导出、排版之间最常见的失败不是“画不出”，而是导出后物理尺寸、DPI、字体嵌入、压缩、透明度、线宽或文件大小与要求不一致，而人工逐项核对费时且容易把配置值当成实测值。把导出与实测绑定到一个可重复执行的脚本，能让每次交付都有可追溯的证据，也能让后续修订直接复用。

# 好作品

入口为 `SKILL.md`（含 `name`、`description` YAML frontmatter）。`SKILL.md` 要求 Agent 先读 `/input/case.json` 与 `/input/task.md`，按固定命令调用脚本，再读真实 `preflight.json` 并补齐 `output_contract` 字段；不允许手改实测值或把失败项写成通过。

分工如下：

- `export_artwork.py`（根目录启动器）与 `scripts/export_artwork.py`：解析要求（支持扁平/嵌套、英文/中文别名、带单位数值、仅给宽或高时保持原图长宽比），导入 `make_figure()`，应用物理尺寸、字体、最小字号、最小线宽、背景透明度，调用各格式后端导出，写出 `preflight.json` 与 `result.json`。
- `scripts/artwork_preflight.py`：解析真实 TIFF/PDF/EPS 文件。TIFF 读取像素尺寸、DPI 标签、模式、压缩标签与 alpha 范围；PDF 读取 MediaBox、页数、字体与 `/FontFile*`、ExtGState、`/Filter`、内容流算子、线宽、位图对象与颜色空间；EPS 读取 `HiResBoundingBox`、嵌入字体块、`setlinewidth`、颜色算子与图像算子；可选调用 `pdftoppm` 或 Pillow 做实际读取/渲染检查。
- `scripts/pdf_cmyk.py`：对矢量 PDF/EPS 重写真实颜色算子与 `/DeviceRGB` 资源，实现 CMYK/GRAY 后处理；无法安全转换的栅格图像与复杂着色不会静默改标签。
- `references/interface.md`：字段别名、导出决策、预检键定义、真实限制。
- `examples/`：最小输入与示意输出，均标注为示例。

主要判断规则：物理尺寸优先于脚本默认 figsize，不使用会改变尺寸的 `bbox_inches='tight'`；若文字越界，仅尝试一次 `tight_layout` 并重新实测；请求字体不存在时使用回退字体并让 `font_family` 失败，而不是声称使用了请求字体；EPS 透明请求压平并如实失败；文件超限时不静默降低 DPI/尺寸/颜色模式。新案例只需替换要求 JSON 与作图脚本，脚本接口和预检字段保持不变。

# 好效果

用自备的合成作图脚本完成了 17 个案例的本地验收（`tests/run_suite.py`），覆盖：TIFF RGB 600 dpi/LZW、TIFF CMYK、TIFF GRAY/Deflate、TIFF BW、TIFF RGBA 透明、TIFF RGB+透明、PDF RGB 矢量、PDF CMYK、PDF GRAY、PDF 透明、PDF 无压缩、EPS RGB、EPS CMYK、嵌套要求、中文要求、仅给宽度，以及一个故意设置 1 KB 上限的失败案例。验收脚本除检查 `all_pass` 与 `required`/`measured`/`pass` 结构外，还独立用 Pillow、PDF MediaBox、EPS BoundingBox 复核了图文件；所有预期通过案例均 `all_pass=true`，故意超限案例如实得到 `all_pass=false` 且 `result.json` 标记为 `partial`。另外验证了中文标签+CJK 回退、含 imshow 的混合矢量/位图 PDF、`constrained_layout`、相对数据文件加载；含位图图稿在 `vector_only=true` 时被如实判失败。

打包后我们又对三个脚本做了一轮对抗式代码审查，刻意构造"形状不对的输入"来攻击它。审查发现并修复了以下真实缺陷（旧版本的行为一并如实列出）：作图脚本在模块级使用 argparse/`sys.exit` 时进程直接退出、连失败报告都没有（现捕获 `BaseException` 并写出 `status=failed` 的报告）；`make_figure()` 返回非 Figure 对象时会导出一张空白图却报 `all_pass=true`（现只接受脚本本次真正创建的 Figure，并对零墨迹图稿直接判失败）；`format` 检查的 measured 取自配置值而非真实文件（现用魔数嗅探真实容器类型）；像素单位尺寸在缺 dpi 时被当作毫米放大 25 倍（现仅在 dpi 已知时换算，否则按未知维度处理）；低 DPI（约 170 以下）TIFF 因像素截断必然尺寸超差（现高分辨率渲染后重采样到精确像素数）；`background:"transparent"` 字符串直接崩溃（现映射为透明请求）；裸 `color` 键会把图元颜色描述污染成色彩模式要求（现对色彩模式值做白名单校验）；GROUP4 压缩遇到非 1 位图直接编码异常（现自动转 1 位并注明）。每一项修复都有对应的复现探针验证（12/12 通过），并保留一个原有通过案例的冒烟验证。这次审查同时说明：此前 17/17 只覆盖了"形状正确的输入"，对抗性输入是单独的一类验证，不能互相替代。

2026-12-20 主办方发布 v2 公开契约（12 个输入字段与 `preflight.json` 必填键名）后，我们按契约做了第三轮对齐：高度语义从"精确值"改为"`max_height_mm` 上限内保纵横比"（宽度仍保持 89 mm ±0.5 精确）；新增 `transparency_allowed=false` 时的全图稿 alpha 白底拼合；新增 `fonts:"outline"` 的全部文字转曲（导出文件无字体对象、无可提取文本）与 `embed` 的字体类型/可提取性实测；`preflight.json` 改为契约精确结构（顶层 `file`/`checks`/`all_pass`，按格式给齐必填键名，`required` 用 `"<= 240"`、`">= 0.5"` 式样，`color_mode` 实测值用 `"RGB"/"CMYK"/"Grayscale"` 拼写）；PDF 内嵌位图按 cm/Do 矩阵实算有效分辨率。由于文渊数据集下载在本环境受认证限制，验证用例是按已公布的 12 字段模式自行构造的（TIFF RGB/LZW/600dpi、PDF embed、PDF/EPS outline、alpha 拼合、TIFF CMYK、TIFF Grayscale、限高截断、内嵌位图 dpi、transparency_allowed=true 省略检查、多余字段容忍、required 字符串式样、EPS embed），共 13 例全部通过，且对抗探针 12/12 回归通过。仍未覆盖的边界：多行/旋转文本转曲的视觉效果未经渲染复核（结构验证通过）；文渊官方两个示例 JSON 未能下载比对，若其字段拼写超出已公布模式，解析器以别名表兜底。

已确认的限制：EPS/PostScript 无通用背景透明，透明请求只能压平并报告失败；PDF/EPS 的 CMYK/GRAY 转换针对矢量算子，内嵌 RGB 栅格图像仍为 RGB（报告为 `MIXED`）；矢量 PDF/EPS 的 DPI 不作用于页面几何，只对位图元素生效；TIFF 不存储字体对象，字体项为 N/A 并记录源字体；请求字体缺失时会回退并让字体项失败。以上均为本地合成验证结果，不代表隐藏测试得分，也未编造任何基准分数。
