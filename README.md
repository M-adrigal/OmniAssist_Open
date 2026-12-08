# OmniAssist

自托管的多用户 AI Agent。能力按技能扩展：每个技能是一个文件夹（`SKILL.md` + `scripts/*.py`），
模型按需调用其中的脚本；脚本在每用户独立的 venv 与子进程里执行，敏感操作先经审批。

当前版本：`v2.6.3`，变更见 [`CHANGELOG.md`](CHANGELOG.md)。

## 文档索引

| 文件 | 内容 |
|---|---|
| `README.md` | 项目定位、能力清单、启动方式 |
| `AGENTS.md` | 改代码的规范：目录结构、改动路径、架构约束、测试 |
| `deploy.md` | 生产部署与上线配置 |
| `OPERATIONS.md` | 日常运维：更新、日志、备份恢复、用户与数据库、故障排查 |
| `docs/ARCHITECTURE.md` | 架构约束、事故复盘、踩坑记录 |
| `CHANGELOG.md` | 版本历史 |

## 能力

| 模块 | 能力 |
|---|---|
| 对话 | 流式输出、中途停止、重新生成、多会话并行、消息导航、上下文超限自动压缩、`/help` 与 `/reset`；需要人工操作时直接在正文说明，不再弹卡片 |
| 思考过程 | 四档 `off / low / high / max`，解析 `<thinking>` 标签后单独展示；`max` 只在支持该档位的模型上生效，其余落回 `high` |
| 图片 | 上传或粘贴，交给模型的视觉能力；只发送本轮图片 |
| 文档 | 按需注入：本轮上传或引用、消息中提及、最近一轮，三类信号触发；其余只在清单里列出 |
| 联网搜索 | 模型自主调用 `web_search`；供应商可选 DeepSeek 官方 Search 或 Tavily；结果与抓取内容分别缓存；失败时明确标记，不当作资料使用 |
| 长期记忆 | 分段结构，注册表可扩展；手写或从会话提炼（提炼出的条目需勾选才落库）；每次改动留档可恢复；关闭开关只停注入，不删内容 |
| 文件 | 上传、预览、下载、重命名；产出按 `document_output/{public_id}/` 隔离，回答内可点击 |
| 技能 | 系统技能 + 用自然语言创建 + 上传 zip / SKILL.md（安装前扫描风险）；**技能市场**直连 SkillHub 检索安装（同一套校验与风险扫描，付费技能不代装）；卸载为软删除可恢复；用户技能的脚本按用户注册为工具；sidecar manifest 记录能力/版本/哈希，按版本信任，支持 Skill Docker |
| 模型 | 多供应商（OpenAI 兼容）；平台 Key 与用户自配 Key 隔离；温度策略 `auto` / `static`；最大迭代次数可配 |
| 安全 | 对外只暴露不透明 `public_id`；用户沙箱；浏览器按用户隔离；三档访问范围（只读 / 工作区内修改 / 完全权限，完全权限仅管理员）；敏感操作审批；出口代理认证、配额与审计 |
| 观测 | Token 用量区分服务商回传的精确值与本地估算；状态栏按当前会话显示用量与上下文占用；压缩前留存原文，可恢复 |
| 形象 | 每人一份几何定义，欢迎页与执行态悬浮展示；预设、换色、材质、大小、背景与表情可调；自然语言生成后经引擎校验 |
| 浏览器 | 右侧实时 Chrome，可点击、输入、滚动、上传文件、下载到 `workspace/downloads/`、复制页面文本；每个用户独立 profile，空闲自动回收 |
| 终端 | xterm.js + PTY；支持方向键、Ctrl、resize；多标签；可选 Docker 沙箱，默认无网络；首次输入二次确认 |
| 应用联网 | 全局 / 按 app 域名白名单；个人密钥 `{secret:name}` 与密钥作用域；HTTP、流式、WebSocket、二进制响应 |
| 外部工具 | MCP 远程 HTTP 与本地命令两种传输；平台共享定义，开关与凭据按人保存；配置可粘贴导入 |
| 朗读 | 消息用浏览器原生语音朗读，音色按浏览器实际暴露的名字匹配；设置里可查看本机音色列表并试听，选择只存本机 |
| 子智能体 | 内置分析、文档、调研、需求拆解、采购参谋、成长教练、复盘官等配置；输入框工具栏以 chip 选用，列表由 `/api/agents` 返回 |

## 快速开始

要求 Python 3.10+ 与一个 OpenAI 兼容的 API 端点。浏览器功能需要 Chrome/Chromium；
`TERMINAL_SANDBOX=docker` 或 `SKILL_SANDBOX=docker/require` 需要 Docker。

Docker/Colima 是**宿主机上的独立服务**，不是 Agent 服务的一部分。推荐先启动容器运行时，再启动 Agent：

```bash
# 需要 Docker 隔离时
colima start          # 或启动 Docker Desktop / OrbStack
docker info           # 确认 daemon 可用

pip install -r requirements.txt
python server/main.py
```

只用 host 沙箱、不启用 Docker 时，跳过 `colima start` 即可；Agent 服务仍然需要单独启动。

访问 `http://localhost:17520`。首次启动自动建库并生成管理员账号 `admin`，
初始密码随机生成并只打印在启动控制台，首次登录强制改密。
登录后在「设置 → 模型配置」填写 API Key、Base URL 与模型名。启动日志里的全局默认模型只服务后台任务和子 Agent；对话模型按用户/会话解析，实际使用哪个模型看 `对话模型:` 日志。

数据库管理界面随服务启动，地址 `http://localhost:17521`，仅管理员可进。

终端模式与 Web 共用同一个 Agent 核心：

```bash
cd agent && python main.py
```

## 目录结构

```
agent/            核心（不依赖 server/）
  agent.py        ReAct 主循环
  tools.py        工具注册与执行分发
  llm.py          LLM 客户端（流式 / 用量上报 / 思考解析）
  sandbox.py      沙箱：独立 venv + 子进程 + 读写边界 + 命令白名单
  skill_registry.py / skill_editor.py / skill_sync.py
                  技能加载、编辑、对账、上传风险扫描
  skill_manifest.py
                  sidecar 能力清单 / 版本 / code_hash / 兼容默认
  skill_docker.py Skill Docker 执行后端
  mcp_client.py   MCP 远程 HTTP 客户端
  mcp_stdio.py    MCP 本地命令型客户端（仅管理员配置）
  skills/         系统技能 + user/{db_id}/ 用户技能
server/            Web 层（FastAPI）
  main.py         应用入口
  database.py     SQLite 访问层（所有表操作的唯一入口）
  browser_manager.py / browser_live.py  每用户 Chrome / CDP 实时画面
  terminal_manager.py                   PTY 终端 / 多标签 / Docker 沙箱
  terminal_policy.py                    终端命令风险分级（Docker/Kubectl 逐次审批）
  egress_proxy.py                       本机 HTTP/CONNECT 出口代理
  app_network.py / app_proxy.py         应用白名单、密钥作用域、HTTP/流式/WS 代理
  context_usage.py 上下文占用统计与压缩原文归档
  stores/         用量、模型、记忆、审批、访问范围、Skill 信任、MCP、形象存储
  routes/         API 路由模块（含 skills / skill_trust / skill_upload）
  net/            出口代理、应用联网白名单、应用代理
static/            前端（原生 JS，无构建工具）
  js/17-tts.js   朗读；18/19 状态栏用量；20 朗读设置；16 MCP 面板
  vendor/open-bot-avatar/ 形象引擎 IIFE 产物
scripts/           运维脚本（部署 / 迁移 / 清理）
tools/             内部工具（公开仓发布脚本等）
tests/             回归测试 / 静态门禁 / 评测集 / Excel 报告（本地，不入库）
```

## 执行路径

| 路径 | 执行位置 | 适用范围 |
|---|---|---|
| `local_execution` | 用户沙箱（独立 venv + 子进程），可切 Docker | 绝大多数技能 |
| `http_request` | 主进程 | 调用外部 API；用户上传的技能禁止此路径 |
| 浏览器 / 终端 | 主进程管理 | 人工右侧面板；浏览器按用户 profile，终端可选 Docker |

技能的脚本用 `execute(...)` 声明参数，注册时由 AST 解析成工具定义，工具名即脚本名。
用户 Skill 的能力与限制在 `.omni/skill-manifest.json`；`SKILL.md` 始终保持 Agent Skills 格式。

MCP 工具不走上表：远程服务在主进程发 HTTP 请求，本地命令由主进程起子进程，仅管理员可配置。
