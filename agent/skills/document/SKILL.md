---
name: document
description: 生成各种格式的文档文件，包括 Excel 表格、PDF 文档、Word 文档、PPT 演示文稿，以及 Markdown、HTML、CSV、JSON 等任意文本文件。当用户需要生成、导出、保存数据为文件时使用此技能。
---

# 文档生成

生成 Excel/PDF/Word/PPT 及任意文本文件，保存在 `document_output/` 目录下，产出后会自动出现在对话的「产出文件」中，可预览、可下载。

脚本：
- `save_excel` — Excel 表格，参数：headers（表头）, rows（数据行）, filename, formatting（可选）
- `save_pdf` — PDF 文档，参数：content, filename, formatting（可选）
- `save_word` — Word 文档，参数：content, filename, formatting（可选）, verify_against（可选）
- `compare_docx` — 对照两份 .docx 的排版差异（reference, actual），返回逐项「目标/实际/是否通过」

- `save_ppt` — PPT 演示，参数：content, filename, formatting（可选）
- `read_text` — 读取本会话已产出的文本文件原文，参数：filename, subdir（可选）。修改已有文件前必须先读
- `save_text` — 任意文本文件，参数：filename（必须带扩展名，如 页面.html / 报告.md / 数据.csv）, content（完整正文）, subdir（应用名/子目录）。HTML/CSS/JS 会落到工作区的 apps/{subdir}/，同一应用的资源必须用**同一个 subdir**，页面内用 ./style.css、./app.js 相对引用；普通文档落到 files/{subdir}/。
- `list_vendor_libs` — 列出离线可用的前端依赖库（chart.js / three / echarts 等），无参数。
- `use_vendor` — 把本地精选依赖复制到 apps/{app}/vendor/，参数：lib, version（可选）, app。只复制本地文件，不联网。

## Word 排版模式（save_word）

- `content` 是简单模式正文；传了 `formatting.sections` 时以 sections 为准。
- 每个标题/正文段落写 `text` 或 `content` 均可；标题还可写 `level`。
- 表格写 `headers` + `rows`；图片写 `{"type":"image","path":"image_output/xxx.png","width_cm":...}`。
- `sections` 里不要只放表格和图片：标题/正文必须同时存在。保存后必须检查返回值里的 `[排版提示]`；有「段落缺少 content/text」或「空白文档」就修正后重新保存，不能直接告诉用户文档已完成。
- **照某个文档的格式排**（用户说「照这个格式」「和原件一致」）时，`save_word` 必须带 `verify_against`（原件路径，如 `uploads/原件.docx`）：保存后会自动对照页边距/纸张/正文字体字号/行距/首行缩进/各级标题字号，返回 `[自检] 16 项中 2 项未通过` 与具体差异。**有未通过项先按差异改，不要声称已完成**；需要单独复查时用 `compare_docx(reference, actual)`。
- `formatting` 兼容 `profile_docx` 的输出结构：`page.size`、`page.margin_cm`（top/bottom/left/right）、标题段落的 `size_pt` / `bold` / `align`（或 `alignment`）、`first_line_indent_cm`、`line_spacing`（数字即倍数）。不需要手工翻译成另一套字段名。

示例：

```json
{"page":{"size":"A4"},"sections":[
  {"type":"heading","level":1,"text":"一、背景"},
  {"type":"paragraph","text":"正文内容"},
  {"type":"table","headers":["列A","列B"],"rows":[["值1","值2"]]}
]}
```

## 修改已有文件（重要）

用户说「改一下 / 调整 / 优化 / 重写」本会话已产出的文件时：

1. 先 `read_text(filename, subdir)` 读取原文件（docx/xlsx/pdf 用 `read_uploaded_document`）；
2. 在原文基础上改，**用同一个 filename 覆盖保存**（`save_text`），不要新建 `xxx-v2.html`、`xxx-final.html`；
3. 只有用户明确说「另存为 / 保留原版 / 生成新版本」时才换文件名；
4. 生成文件类需求必须真正调用 `save_*` 把内容写入文件；不要只在回答里贴源码。
5. 只有 `save_*` 返回「文件已成功保存」且没有 `[排版提示]` 警告后，才能在回答里说「文件已生成：文件名」。没真正调用保存工具、或保存返回空白/缺段落警告时，都不要说已生成；先修复再重存。


## 应用文件

HTML/CSS/JS 应用统一放在工作区 `apps/{应用名}/`：先保存 `index.html`（subdir=应用名），
再把它的 css/js 用同一个 subdir 保存。多页面应用也放同一目录，页面之间用相对路径跳转。
不要把同一应用的资源拆到不同目录，也不要给每个页面单独建一个应用目录。


## 应用视觉（避免千篇一律）

视觉优先级：**用户明确要求 > 应用主题 > 你自己的选择**。用户说了风格、配色或背景，
就严格按用户要求做，不要用任何默认皮肤覆盖；用户没要求时，再由你按应用主题决定。

不要默认「深色底 + 蓝紫径向渐变」这一套。没有明确要求时，可参考这些方向：

- 浅色纸感：米白/暖灰底、深墨文字、细边框、留白
- 极简单色：纯白或纯黑底 + 一个高饱和强调色
- 深色单色：炭黑底 + 青绿/琥珀单色强调
- 暖色复古：奶油、砖红、橄榄绿 + 衬线标题
- 冷色编辑：雾蓝/灰蓝底、杂志式分栏
- 高对比：黑底 + 荧光黄/青，粗硬边框
- 玻璃拟态：浅色/中性底 + 半透明卡片
- 大地色：沙色、苔绿、赤陶
- 杂志排版：黑白 + 品牌色，大标题、严格网格
- 手绘涂鸦：纸张纹理、手写字体、胶带/贴纸
- 赛博终端：黑底、等宽字、荧光绿/琥珀
- 日系清新：白/浅木色、低饱和绿/蓝
- 奢华暗金：深棕/黑 + 香槟金、衬线
- 孟菲斯波普：高饱和撞色、几何块、粗黑边
- 数据仪表盘：深海军蓝/石墨、单色数据强调
- 水彩柔光：低饱和水彩晕染、圆角留白

背景优先纯色、纸张纹理或单色/双色渐变，不要每个应用都放同样的蓝紫光斑。
同一会话生成多个应用时，视觉方向要明显不同；生成后在回答里用一句话说明选了什么方向。

## 第三方前端依赖

优先用原生 JS/CSS 实现，不要默认引入库。

确实需要图表 / 3D / 可视化能力时：

1. 先调 `list_vendor_libs` 查看本地 vendor 目录；
2. 再调 `use_vendor(lib="chart.js", version="4.4.3", app="应用名")`；
3. HTML 里只写本地相对路径，例如 `<script src="./vendor/chart.umd.min.js"></script>`；
4. 禁止写 CDN 外链（CSP 的 `default-src 'self'` 会拦截），也不要自己 curl/npm 下载；
5. `vendor/` 和 `deps.json` 是内部依赖文件，不会出现在产出文件卡片里。
