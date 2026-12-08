# 文档预览组件

主界面按需加载，不进入首屏 bundle。所有组件为同源本地文件，用户文档不会上传到
Office/WPS 在线预览。

| 目录 | 组件 | 版本 | 用途 | 许可证 |
|---|---|---|---|---|
| `mammoth/` | Mammoth | 1.13.0 | DOCX → 安全 HTML（标题/表格/图片） | BSD-2-Clause |
| `sheetjs/` | SheetJS | 0.18.5 | XLSX 工作表解析与网格渲染 | Apache-2.0 |
| `pptx-preview/` | pptx-preview | 1.0.7 | PPTX 幻灯片渲染 | ISC |

`server/routes/files.py` 返回 `{type: "docx|xlsx|pptx", path, fallback_*}`；
`static/js/21-preview-dock.js::renderOfficePreview` 负责取原始文件并渲染，
失败时使用服务端摘要，不出现空白预览。
