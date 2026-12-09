# AGENTS.md — 改代码的规范

## 1. 项目概述

轻量级 AI Agent 框架：技能系统、多 Agent 池、自然语言创建技能、多用户管理、流式对话，提供 Web 与终端两种交互方式。每个用户有一份可自定义的形象，可接 MCP 外部工具，消息能用浏览器原生语音朗读，底部状态栏按当前会话显示用量与上下文。

管理员账号 `admin`，初始密码随机生成，只打印在首次启动的控制台，首次登录强制改密。

**双 ID 体系**：对外使用不透明 `public_id`（UUID 前缀 `u_`），用于 JWT、前端、文件目录 `document_output/{public_id}/`；内部使用整数自增 `db_id`，用于数据库关联、权限网关 `get_user_role`、沙箱 venv 隔离。

`get_current_user()` 返回的字典里键名是 `public_id` 和 `db_id`，**没有 `"id"` 键**。
写任何 DB 整数外键列、整数技能目录、trust owner 时必须用 `db_id`；`public_id` 只用于对外标识与文件路径。归属比对传错**不报错，只会静默返回空**（SQLite 弱类型，`'u_abc' = 1` 只是不相等）。详见 `docs/ARCHITECTURE.md` 5.34。

## 2. 环境与依赖

- **Python** 3.10+；**pip** + `requirements.txt`
- **核心依赖** `openai>=1.0.0`、`fastapi>=0.100.0`、`uvicorn[standard]>=0.23.0`、`pydantic>=2.0.0`、`python-multipart`、`tavily-python`、`sqlite-web`
- **数据库** SQLite（WAL），`data/users.db`；沙箱 venv 按 Python 小版本分桶
- **前端** 原生 JS/HTML/CSS，无框架、无构建工具
- **时间口径** 全库统一本地时间：代码写 `datetime.now()`，建表默认 `datetime('now','localtime')`。禁用 `CURRENT_TIMESTAMP`（SQLite 中是 UTC），时间字段一律显式传值

**Docker 是独立宿主机服务**：Docker/Colima daemon 与 Agent 服务分别启动；需要 Skill Docker 或终端 Docker 时先 `colima start` / 启动 Docker Desktop，再 `python server/main.py`。只使用宿主沙箱时不需要 Docker。

**环境变量**（均有默认值）：

| 变量 | 作用 |
|---|---|
| `AGENT_PORT` | 仅 `scripts/deploy.sh` 的健康探测使用，默认 17520；服务本身端口硬编码在 `server/main.py` |
| `SANDBOX_NETWORK_ALLOWLIST` | 沙箱网络出口白名单（逗号分隔主机后缀）；留空即完全禁止外联 |
| `APP_NET_ALLOWLIST` | 生成应用可访问的外部 API 域名初始值（设置 → 应用联网里保存的 `data/app_network.json` 优先） |
| `TERMINAL_SANDBOX` | `host`（默认）/ `docker` / `require`；Docker 终端隔离，见 deploy.md 5.1 |
| `TERMINAL_DOCKER_IMAGE` | 终端沙箱镜像，默认 `omniassist-terminal:latest` |
| `TERMINAL_DOCKER_NETWORK` | 终端容器网络，默认 `none`；联网用 `bridge` + `TERMINAL_DOCKER_PROXY=1` |
| `TERMINAL_DOCKER_PROXY` | 容器内是否注入出口代理，默认 `0`；仅 `bridge` 时有意义 |
| `BROWSER_IDLE_SECONDS` | 用户 Chrome 空闲回收秒数，默认 `1800`；`0` 表示不按空闲关闭 |
| `EGRESS_PROXY_BIND` | 出口代理监听地址，默认 `127.0.0.1`；容器联网时才需要改为 `0.0.0.0`，必须配防火墙 |
| `EGRESS_REQUIRE_AUTH` | 出口代理是否强制每用户令牌，默认 `0`；浏览器/终端自动带令牌，截图等匿名调用会失败，需同时改造 |
| `EGRESS_USER_QUOTA` / `EGRESS_USER_QUOTA_WINDOW` | 每用户窗口内请求上限，默认 `300` / `60s`；`0` 关闭 |
| `SANDBOX_WRITE_DIRS` | 追加沙箱写白名单目录 |
| `SKILL_SANDBOX` | Skill 执行隔离：`auto` / `host` / `docker` / `require`；生产建议 `docker` |
| `SKILL_DOCKER_IMAGE` | Skill Docker 镜像，默认 `omniassist-skill-sandbox:latest` |
| `SKILL_DOCKER_NETWORK` | Skill 容器网络，默认 `none`；声明域名时配合 egress proxy |
| `SKILL_DOCKER_USER` | Skill 容器运行用户，默认宿主 UID:GID |
| `SANDBOX_PIP_INDEX` | 沙箱依赖安装的 pip 镜像源 |
| `REDIS_URL` | 审批与信任模式共享存储；多 worker 部署必须设，留空用进程内存 |
| `AGENT_STREAM_STOP_GRACE` | 客户端断开后后台任务自动取消的宽限秒数，默认 0（不自动停，任务与 SSE 解耦）；设 300 可回收孤儿任务 |
| `AGENT_LLM_IDLE_TIMEOUT` | 单条模型流多少秒收不到任何数据就判定僵死、报错收尾，默认 300；`0` 关闭兜底。只发心跳不出数据的网关会让一轮对话无限挂着 |
| `PARALLEL_TOOL_MAX_WORKERS` | **单批**线程数，默认 4；`<=0` 整批退化为串行。只管一批，不是全服上限 |
| `PARALLEL_GLOBAL_FAST` / `PARALLEL_USER_FAST` | 快池（纯本地计算）全局 / 单用户额度，默认 16 / 4 |
| `PARALLEL_GLOBAL_NET` / `PARALLEL_USER_NET` | 网络池（搜索、抓网页）额度，默认 8 / 4 |
| `PARALLEL_GLOBAL_HEAVY` / `PARALLEL_USER_HEAVY` | 重池（沙箱执行、生成文档、**所有未登记工具**）额度，默认 3 / 2。2C2G 机器不要调高：一个名额≈一份独立 Python 解释器的内存 |
| `PARALLEL_ACQUIRE_TIMEOUT` | 等额度的超时秒数，默认 120；超时返回错误给模型，不绕过额度 |

## 3. 常用命令

```bash
pip install -r requirements.txt
python server/main.py          # Web 服务，默认 http://localhost:17520
cd agent && python main.py     # 终端模式
python scripts/clean_orphans.py           # 查孤儿数据（默认只报告，--apply 才删）
```

## 4. 代码规范

**Python**：函数/变量 `snake_case`，类 `PascalCase`，常量 `UPPER_SNAKE`；中文 Google 风格 docstring；导入顺序为标准库 → 第三方 → 项目内部；优先双引号。

**JavaScript（`static/`）**：`camelCase`；请求统一走 `API` 对象（`API.get/post/put/del`）；状态集中在全局 `state`。

**技能（`agent/skills/`）**：每个技能是文件夹，含 `SKILL.md`（YAML frontmatter + Markdown 指令）与 `scripts/`。脚本通过 AST 从 `execute()` 签名与 docstring 生成工具定义，无需手写 schema。系统技能在 `agent/skills/{name}/`，用户技能在 `agent/skills/user/{db_id}/{name}/`。

### 4.1 前端脚本

多文件平铺 + 全局作用域，无模块系统。`static/js/` 下文件按序号顺序在 `index.html` 加载，序号即加载顺序。

1. 新增函数/变量放进职责对应的文件；不好归类时放 `08-picker-ui.js`（通用 UI）或 `01-core.js`（通用工具）
2. **顶层符号名全项目唯一**——多个 `<script>` 共享作用域，重名会静默覆盖。改完跑 `tests/check_static.py`
3. `12-theme-init.js` 必须最后加载（含 `DOMContentLoaded` 入口）
4. 不引入 ES Module、npm 依赖或构建工具
5. 独立页面（如 `usage.html`）用单独脚本 + IIFE 包裹 + `'use strict'`

新增功能的顺序：在对应 js 文件加函数 → 样式加到 `static/css/` 对应职责文件 → `node --check` → `python3 tests/check_static.py`。

### 4.2 改动路径

| 要改的东西 | 动哪里 | 注意 |
|---|---|---|
| 加工具能力 | `agent/skills/<name>/SKILL.md` + `scripts/<tool>.py`（含 `execute()`） | 脚本在沙箱跑；额外依赖写 `# DEPENDENCIES:` 注释 |
| 加 API 端点 | `server/routes/` 新模块 → `routes/__init__.py` 的 `routers` 注册 | 字面路径必须排在参数化路径前，否则 `GET /trash` 会被 `GET /{id}` 吃掉 |
| 改浏览器 / 终端 | `server/browser_manager.py`、`browser_live.py`、`terminal_manager.py`、`routes/browser.py`、`routes/terminal.py`、`static/js/21-preview-dock.js` | 浏览器按 `public_id` 隔离，终端按 `(user_id, session_id, tab)` 隔离；删除会话必须清理两者 |
| 改出口代理 / 应用联网 | `server/net/egress_proxy.py`、`app_network.py`、`app_proxy.py`、`routes/app_network.py` | 代理认证/配额、白名单、密钥作用域和 SSRF 校验必须同时测 |
| 加表/列 | 核心表在 `server/database.py::init_db()`；`model_providers`/`model_entries` 在 `server/stores/model.py`，`token_usage`/`usage_pending` 在 `server/stores/usage.py`，记忆三表在 `server/stores/memory.py`，`search_usage` 在 `search_runtime.py` | `CREATE TABLE IF NOT EXISTS` + 幂等 `ALTER`；先 `grep` 确认表建在哪个模块，往 `init_db()` 硬塞会与模块自初始化打架 |
| 改 SSE 事件 | 后端 `chat.py` 的 `yield` + 前端 `04-stream.js::handleStreamEvent` | 两处必须同时改；事件名不一致不报错、只静默失效 → 跑 `check_contract.py` |
| 改前端脚本 | `static/js/` 新文件 → `index.html` 按顺序加 `<script>` | 顶层符号唯一；`12-theme-init.js` 永远最后 → 跑 `check_static.py` |
| 改前端请求 | `05-chat-actions.js` / `06-attachments-files.js` 等 | 请求体字段与 `server/models.py` 对齐 → 跑 `check_contract.py` + `test_send_body.py` |
| 改样式 | `static/css/` 对应职责文件 | 文件顺序即层叠顺序 → 跑 `check_static.py` + `test_frontend_flows.py` |
| 改沙箱边界 | `agent/sandbox.py` | 删 `os.*` 前先查标准库是否依赖它（`os.open` → `tempfile`）→ 跑 `test_sandbox_compat.py` |
| 改并行 / 并发额度 | `agent/parallel_executor.py` | 额度令牌只包住「执行那一刻」，**绝不能包住审批等待**（用户不点确认会把全服堵死）。新执行路径必须过 `execute_gated()` / `execute_batch()` → 跑 `test_parallel_executor.py` |
| 改访问范围 / 审批 | `server/stores/trust.py`、`server/routes/approval.py`、`server/routes/chat.py`、`server/terminal_policy.py`、`js/08-picker-ui.js` | `read` / `workspace` / `full`；完全权限仅管理员；模式落 `sessions.permission_mode`。工作区内终端命令自动放行，删除/安装/联网/越界才审批；`docker` / `colima` / `kubectl` 也算越界，逐次审批。**skip 必须返回完整结果字典（含 `error=False`、`skipped=True`）**，否则后续 `r["error"]` 会 KeyError → 跑 `test_terminal_manager.py` / `test_shared_state.py` / `test_frontend_flows.py` / `test_terminal_policy.py` |
| 改系统提示词 | `agent/agent.py` 的 `_TOOL_BATCH_RULE` / `_DELIVERABLE_RULE` | 不要写具体工具名，名字会漂；判据写成条件式而不是罗列 → 跑 `test_prompt_tools.py` |
| 改平台操作手册 | `docs/USER_MANUAL.md`、`server/platform_help.py` | 手册不塞系统提示词；`platform_help` 按问题检索，改完跑 `test_platform_help.py` |
| 改技能存储 | `skill_editor.py` / `skill_sync.py` / `server/skill_install.py` / `server/skill_hub.py` | 上传/市场安装是 DB-only，对账必须跳过；新增 DB-only 来源要加进 `skill_sync._DB_ONLY_SOURCES`（漏了列表会被当幽灵行过滤、启动对账还会删）→ 跑 `test_skill_sync.py` + `test_skill_upload.py` + `test_skill_hub.py` |
| 改用量聚合 / 明细 | `usage_store.list_session_usage` / `session_detail` + `routes/usage.py` + `usage.js::openDetail` | 无会话调用（形象生成、记忆整理）的 `session_id` 是 NULL：按它单键 `GROUP BY` 会把不同功能并成「（无会话）」一行；明细拿空串拼 `/session/` 直接 404。合成键要带 `user_id`（全平台视图不能并人）→ 跑 `test_usage_orphan.py` |
| 改 MCP 接入 | `agent/mcp_client.py` / `mcp_stdio.py` + `server/mcp/` + `routes/mcp.py` + `js/16-mcp-panel.js` | 远程 HTTP 与本地 stdio 两条路分开验；stdio 仅管理员可配置、在主进程起子进程，不进沙箱 → 跑 `test_mcp_*` |
| 改朗读 | `js/17-tts.js` / `20-tts-settings.js` | `speechSynthesis` 是全局单例，切换会话、发消息、重生成都要 `ttsStop()`；音色名以真实浏览器读回值为准，别照系统命令猜 → 跑 `test_tts.py` / `test_tts_settings.py` |
| 改状态栏统计 | `server/context_usage.py` + `js/18-context-usage.js` / `19-token-usage.js` | 上下文未设上限时只写「未设上限」，不编造百分比；压缩原文与压缩版同事务写，归档失败就不压缩 → 跑 `test_context_usage.py` / `test_status_chips.py` |
| 改对话工具表 | `server/main.py` 的注册处 + `agent/tools.py::classify_skill_risk` | 运维类工具只保留函数、不注册给对话；测试名单必须从注册项反推，不能从 `def diag_*` 反推 → 跑 `test_diag_tool_gate.py` / `test_prompt_tools.py` |
| 改用户产出目录 | `server/database.py::_output_root()` / `_create_user_directories()` | 生产库在 `data/` 时用项目根，临时库用临时目录旁的目录。测试造用户不要往项目 `document_output` 建目录 → 跑 `test_dual_id.py` |
| 改登录页视觉 / 开场动画 | `login.html` 页内样式 + `js/login-intro.js` | 画布在 `#backdrop` 不在 `#intro`；飞行中的元素禁用 `will-change: transform`；没有回归脚本，靠 CDP 抓帧验（见 ARCHITECTURE 5.44） |

### 4.3 多文件服务的归集

同一类服务一旦超过 2 个模块（例如 MCP 的存储 / 解析 / 清单 / 诊断 / 注册），
不要再在 `server/` 根下平铺 `mcp_xxx.py`，统一归到 `server/<service>/` 包：

```
server/mcp/
  store.py
  config_parse.py
  config_file.py
  yaml_config.py
  hub.py
  diagnose.py
  tools.py
  agent_tools.py
server/routes/mcp.py     ← HTTP 入口仍单独放 routes，不塞进领域包
```

- 入口路由保持 `server/routes/<service>.py`，领域逻辑放 `server/<service>/`，和 `server/chat/` 一致。
- 包内用绝对导入 `from server.<service>.<module> import ...`，不要依赖 `from server import <service>_xxx` 的旧平铺路径。
- `__init__.py` 只做包标记，不 import 子模块，避免循环导入。
- 移动模块时同步更新：所有 import、`tests/` 里的直接路径、`docs/` 目录树、`AGENTS.md`；
- 一个模块能说清的小功能不要为了“整齐”硬拆包；3 个以上再归集。

已按这个规则归集的现成例子：

```text
server/chat/        对话主循环（ReAct / 上下文 / 事件）
server/mcp/         MCP 存储、解析、清单、诊断、工具注册
server/stores/      用量 / 记忆 / 模型 / 形象 / 审批 / 信任 / KV
server/net/         出口代理 / 应用白名单 / 应用代理
```

`server/` 根只留入口、公共模型和单个职责的模块；同类第 3 个文件出现时就该建包。

## 5. 架构约束

### 目录结构

```
agent/                  核心（不依赖 server/）
  agent.py              ReAct 主循环
  agent_pool.py         子 Agent 池（profiles/*.yaml）
  llm.py                LLM 客户端
  tools.py              工具注册与执行分发
  sandbox.py            沙箱：独立 venv + 子进程 + 读写边界 + 命令白名单
  config.py             加密配置
  model_gateway.py      模型能力位（温度 / 视觉）
  temperature.py        温度策略
  logger.py             日志
  skill_registry.py     技能注册（系统 / 用户双仓库、脚本发现、上下文注入）
  skill_editor.py       用户技能 CRUD + 软删除 + 备份恢复
  skill_sync.py         磁盘 ↔ user_skills 表对账（磁盘为真相源）
  skill_risk.py         上传技能风险扫描（P0 拒绝 / P1 需确认 / P2 放行）
  loop_guard.py         迭代级循环防护
  parallel_executor.py  多工具并行 + 三层并发额度（快 / 网络 / 重）
  diagnostics.py        diag_* 管理员工具
  intent_keywords.py    用户级意图关键词
  task_reviewer.py      任务复盘
  file_parser.py        文件解析（含图片多模态）
  tool_secrets.py       工具级密钥
  user_secrets.py       用户级密钥
  mcp_client.py         MCP 客户端（远程 Streamable HTTP：JSON / SSE 两种响应）+ 按 transport 分发
  mcp_stdio.py          MCP 客户端（本地命令型：拉起子进程、按行 JSON、失败分三类）
  crypto_utils.py       加解密
  profiles/             子 Agent 配置
  skills/               系统技能 + user/{db_id}/ + .trash/

server/                 Web 层
  main.py               应用入口、安全响应头、端口检查、启动对账
  database.py           SQLite 访问层（表操作唯一入口）
  models.py             请求/响应模型
  agent_audit.py        执行审计
  stores/               持久化与状态存储（多文件归集）
    approval.py          审批状态机（按 session 隔离）
    trust.py             访问范围（read / workspace / full，DB 持久化）
    skill_trust.py       按 Skill 版本/哈希的信任
    kv.py                审批/信任的共享后端（内存 / Redis）
    usage.py             Token 用量
    memory.py            长期记忆
    model.py             供应商与模型池
    avatar.py            user_avatar 表（每人一份形象，覆盖内置 chat）
  search_client.py      搜索与抓取客户端
  search_runtime.py     搜索缓存与计数
  browser_manager.py     每用户 Chrome / CDP 页面
  browser_live.py        CDP screencast / 鼠标键盘 / 上传 / 下载
  terminal_manager.py    PTY 终端、多标签、Docker 沙箱
  terminal_policy.py      终端命令风险分级
  net/                  出网与代理（多文件归集）
    egress_proxy.py       本机 HTTP/CONNECT 出口代理（认证/配额/审计）
    app_network.py        应用域名白名单与密钥作用域
    app_proxy.py          应用 HTTP / 流式 / WebSocket 代理
  user_tools.py         用户技能脚本注册为工具
  context_usage.py      上下文占用统计（请求级快照，不落库）
  avatar_spec.py        形象定义的结构 / 规模 / 越界校验 + 官方设计提示词读取
  mcp/                  MCP 服务（多文件归集，同 chat/）
    store.py             mcp_servers（平台目录）+ user_mcp_servers（开关、凭据、请求头，按人）
    config_parse.py      解析各家客户端的配置文本（只解析不落库，凭据明文不出服务端）
    config_file.py       配置清单：渲染成整份 JSON + 存回来时对账（条目全量、字段部分）
    yaml_config.py       YAML 清单导入/导出
    hub.py               应用内 MCP 服务目录
    diagnose.py          连通性/401/地址错误的环境归类
    tools.py             MCP 工具注册（前缀隔离 / 风险分级 / 定义指纹热更新）
    agent_tools.py       给 agent 的三件套：mcp_list / mcp_probe / mcp_add（加但不开）
  cleanup_scheduler.py  后台清理
  _restart_helper.py    自重启辅助进程
  prompts/              随代码走的提示词（命名与用途对应，别散落在各路由里）
    avatar_design.md    形象生成提示词（上游 skills/generate-avatar 原文）
  skill_install.py      用户技能安装核心：zip 安全解压 + 结构校验 + 风险扫描 + 写库
                        （上传与技能市场共用同一条信任边界，不要各写一份）
  skill_hub.py          SkillHub 广场客户端：检索 / 详情 / 图标代理 / 下载 / 安装
  routes/               auth / chat / config / models / files / sessions / workspaces / skills /
                        skill_upload / skill_hub / upload / users / memory / approval / usage / audit /
                        weather（登录页天气背景，公开端点）/ avatar（形象读写与生成）/
                        mcp（MCP 服务目录、开关、凭据、测试连通、贴配置解析与导入）/
                        skill_trust（能力清单、版本信任、按 Skill 的 manifest 编辑）

static/
  index.html            主界面
  login.html            登录页（单文件，不共用 css）
  usage.html + usage.js 用量看板
  js/                   顺序加载、共享全局作用域（数量看目录，别写死）
    11c-bot-avatar.js   形象引擎接线：欢迎页 logo 位 + 执行态悬浮头像 + 姿态映射
    11e-avatar-shapes.js 引擎包外的 16 个预设形状
    11d-avatar-panel.js 形象面板：预设 / 换色 / 自然语言生成 / 保存与恢复默认
    16-mcp-panel.js     MCP 服务面板：目录 / 按人开关 / 自己的凭据 / 表单与粘贴配置两种录入
    17-tts.js           朗读：文本提纯 / 音色打分 / 全局单例状态
    18-context-usage.js 上下文占用环与明细
    19-token-usage.js   当前会话 Token 用量 chip 与明细
    20-tts-settings.js  朗读设置：本机音色列表 / 选择 / 试听
    weather-bg.js       天气数据与左上角文案：纯函数算天象/时钟，applyScene 写 CSS 变量（背景层已撤，见架构约束）
    weather-fx.js       降水层：canvas 画雨丝与雪花（`#scene-precip` 已不在页面上，当前不挂载）
    weather-video-manifest.js
                        底景视频清单（构建脚本生成，勿手改；当前不挂载）
    login-intro.js      登录开场：星场/银河/流星画在 #backdrop，logo 落点展开卡片，退场沿弧线收回
  css/                  顺序即层叠顺序
  fonts/                DSEG14 数码管字体（只取 ENTER 五个字形，5.6KB，含 OFL 许可）
  img/                  bg-dark / bg-light（已无引用）
  video/                底景视频六段 + poster/ 首帧（约 24MB，当前不挂载）
  vendor/open-bot-avatar/
                        形象引擎 IIFE 产物（open-bot-avatar.min.js + NOTICE + LICENSE）

deploy/                 Dockerfile（terminal / skill sandbox）
scripts/                运维脚本（部署 / 迁移 / 清理）
tests/                  回归测试 / 静态门禁 / 评测集 / Excel 报告（本地，不入库）
data/                   运行时数据（不提交）
document_output/        用户产出（按 public_id 隔离，不提交）
tool_sandbox/           沙箱 venv（不提交）
logs/                   日志（不提交）
```

### 工作区与 session（v3：工作区是独立实体）

```
workspaces(id, user_id, name, kind, created_at, updated_at, archived)   # DB 实体
sessions.workspace_id                                             # 会话挂到工作区

document_output/{public_id}/workspaces/{workspace_id}/
  workspace.json   工作区元信息（workspace_id / id / name / created_at）
  apps/{app}/      HTML/CSS/JS 应用；同一应用的资源必须同目录
  files/           文档、表格、数据
  uploads/         用户上传的图片/附件（模型可见，路径 uploads/xxx）
  word_output/ ... 各 save_* 脚本的既有子目录
document_output/{public_id}/workspaces/{session_id} -> {workspace_id}
                  共享工作区的会话别名（符号链接；只摘链接，不删目标）
sessions/{session_id}/artifacts/   ← v1 老布局，读取/同名覆盖兼容（不新增）
```

- 存量迁移**零文件移动**：老会话的 `workspace_id = session.id`，原目录直接成为工作区；
  `workspaces` 表和 `sessions.workspace_id` 由 `init_db()` 幂等回填。
- `workspaces.kind` 分 `single`（单会话隐藏工作区，侧栏单列表）与 `project`（项目工作区，
  侧栏工作区树）；老库工作区回填为 `single`，`/api/workspaces` 新建为 `project`。
  单会话删除时若没有其他会话，连带清理隐藏工作区与目录；项目工作区不随会话删除。
- 新会话可以带 `workspace_id` 挂到已有工作区；首会话用同名真实目录，后续会话建
  `workspaces/{sid} -> workspaces/{wid}` 符号链接。沙箱/终端/文件 API 暂时仍按
  session 工作区路径访问，通过链接看到同一份文件，避免大范围改路径参数。
- **删除 session 不删工作区**：只删消息、审批、终端/浏览器资源、v1 抽屉和共享链接；
  工作区目录保留到显式删除。**删除工作区**默认要求没有会话；`force=true` 才连带删
  会话消息，文件清理限定在本用户 `document_output` 边界内。
- 扫描同时看工作区（canonical）和 v1 artifacts；文件库带 `workspace_id`，预览按
  `workspace_id` 查询，不按 session 重名。
- 第三方前端依赖只走本地 `static/app-vendor/manifest.json`（chart.js / three / echarts），
  由 `use_vendor` 复制到 `apps/{app}/vendor/`；HTML 用 `./vendor/...` 相对路径，禁止 CDN 外链。
  `vendor/` 与 `deps.json` 不计入产出文件/文件库。

### 约束

- 依赖方向 `server/` → `agent/`，不可反向；`agent/` 可独立运行
- 数据库只通过 `server/database.py` 访问，用 `_get_connection()` 取线程本地连接
- 工具由 `skill_registry.py` 从 `agent/skills/` 加载脚本，AST 解析生成定义，`ToolRegistry.register_tool()` 注册执行器
- 路由：登录页 `/static/login.html`，主页 `/static/index.html`，API 前缀 `/api/`
- **状态持久化**：推理强度（`off`/`low`/`high`/`max`）存 `localStorage` 且同步到服务端 `model_configs.thinking_mode`，两端须一致；温度策略仅存服务端，前端不缓存。`max` 只有支持它的模型才真正生效（DeepSeek 的 `reasoning_effort` 支持 `max`），其余由 `model_gateway` 按 `cap.max_effort` 落回 `high`，不透传非法值
- **并发切换**：`switchSession` 用 `_switchLock` + `_switchSeqId` 防并发混乱，`deleteSession` 用 `_deleteLock`
- **消息字段兼容**：`search`/`thought`/`thought_steps`/`tools` 均为可选字段，新增时保持向后兼容；`renderHistoryMessage()` 通过 `hasMeta` 判断是否用三段式布局。`thought_steps` + `tools.iteration` 还原 ReAct 分组，老消息自动退回紧凑摘要
- **并发三层**：单批线程数 → 单用户额度 → 全局额度，越往外越紧。工具按资源成本分**快 / 网络 / 重**三池，未登记工具默认进重池（漏登记只会限得更紧，不会失控）。满额是排队 + 超时，不是绕过
- **登录页只有一块背景：`#backdrop` 上的常驻银河**：`login-intro.js` 把星场、银河、流星三个 canvas 画在 `#backdrop`（`position: fixed`，底色 `#070b12`）。开场演完只移除遮罩层 `#intro`，画布留在原地继续旋转——开场动画与之后的画面是同一块画布，不要为「进入后的背景」再画一遍。`#intro` 必须保持透明，它一旦自带底色，银河就被盖住了
- **天气只喂左上角文字，不再参与背景合成**：`weather.py`（IP→城市→WMO 代码→九档天象，永不抛 500）→ `weather-bg.js` 的 `start({onUpdate})` → `scene-meta` 两行。`applyScene()` 仍往 `:root` 写 `--scene-*`，`weather-fx.js`、`weather-video-manifest.js`、`static/video/`（约 24MB）与 `tools/build_weather_video.py` 也都还在，但 `login.html` 已没有 `#scene-video` / `#scene-precip` 与四层色罩——`syncVideo()` 恒返回 null、`bgKey` 恒 null、`sceneLuma` 恒 145，`scene-dark` 由 `<body>` 写死兜住。**改这段视觉代码不会有可见效果**。要恢复就先把这个 DOM 放回去，再按 `clipGain()` 做亮度归一（六段原生亮度差三倍：雪 171 / 多云 121 / 夜 29，不归一则换天象时整页亮度跳一截），素材保持 2560×1440（更低要浏览器运行时放大，只显得糊）
- **左上角信息块（定位 · 天象 / 日期 · 时间）是独立 DOM**：上行「在哪、外面什么样」，下行「什么时候」——四段挤一行会变成一串等权重的字。四条口径：①城市中文名靠 `ipwho.is?lang=zh-CN`，不带参数返回的是 "Nanchang"，别自己维护拼音表；②时钟与日期共用 `localParts()`，各算一次跨零点会一行今天一行昨天；优先用接口的 `utc_offset`，但 `offline` 时它是 `0`，必须判 `timezone` 非空才用；③`.scene-meta [hidden] { display: none }` 必须显式写——作者样式会覆盖 UA 的 `[hidden]`，症状是「写了 hidden 照样显示」；④天象图标与中文名同在 `weather-bg.js`（`SKY_ICON` / `SKY_LABEL`），测试按 `SKIES` 反查两份名单，漏一个就红
- **内网/本机访问时 IP 定位不生效**：`_is_routable()` 对私有地址直接返回 False，城市固定回落 `WEATHER_FALLBACK_CITY`（默认北京）。本地预览想看真实数据就设 `WEATHER_FALLBACK_CITY=宜春`，或从公网 IP 访问
- **天气源必须是两个，且顺序会自己调**：`api.open-meteo.com` 在国内经常 TLS 握手超时（同机同分钟，一次 1.2s 通、下一次 12s 无响应），只有一个源时它一抖整块就 `offline`——用户看到的是「定位和天气都没了」。备用 `wttr.in` 同样免 key，失败后 10 分钟内排到后面，回来自动换回。两条必须记住：①**wttr 用 WWO 代码表**（113 晴 / 116 多云 / 119 阴），与 WMO 区间完全错开，拿错表不报错、只把晴天显示成「阴」，所以 `_WWO_TO_SKY` 与 `_WMO_TO_SKY` 是两张独立的表；②**wttr 不返回 `is_day`**，按日出日落 + 定位带回来的时区偏移算，`_resolve_location()` 要顺手带上 `tz` / `tz_offset`
- **`source` 有三档空状态，别混用**：`degraded`＝位置查到了、天气取不到（只显示城市）；`offline`＝连定位都失败（只留日期时间）。前端还要求**有温度才显示天气段**——占位的 `sky=clear` 没有信息量，还会让人以为真查到了
- **形象存 `user_avatar`，不塞 `model_configs`**：那张表的语义是模型与凭据，还有「平台默认 → 个人覆盖」的合并逻辑，形象跟模型无关；混放会让将来清理模型配置顺手把形象带走。`user_id` 一律 `db_id`。服务端（`avatar_spec.py`）只查结构 / 规模 / 越界，**几何合法性以引擎 `validateAvatar()` 为准**——复刻判定等于维护第二份几何规则，引擎升级后表现为「保存成功但画出来是错的」
- **自然语言生成形象必须关思考**：`ModelGateway(name).build_params(False, temperature=0.4)` 取 `api_params` 的 `extra_body` / `reasoning_effort` 透传给 `llm.chat`。开思考实测 11.2s 且 `content` 为空（预算全烧在 reasoning 上），关思考 2.3s 出合法 JSON。超时用模块级线程池 `submit().result(timeout=100)`，**不能 `with ThreadPoolExecutor(...)`**——`with` 退出会等线程跑完
- **执行态悬浮头像的忙碌判据必须先判会话存在**：`if (!state.currentSessionId) return false`。缺这一句时 `streamingSessionId === currentSessionId` 是 `null === null` 恒真，任务结束后头像还在转（同类错在会话浮标忙碌圈上已经犯过）。姿态映射集中在 `11c-bot-avatar.js`，不要在 `04-stream.js` 里就地翻译事件名
- **「要不要常驻」只能看当前会话自己的容器**：`state.sessionContainers[sid].element.querySelector('.welcome-message')`，**不能全文档查**。`deleteSession` 会往 `__default__` 容器塞一张欢迎页留着（隐藏但仍在 DOM），全文档查询命中它 → 判成「还在欢迎页」→ 删掉新建的空对话再点回原对话，头像就再也不出现。`deleteSession` 还要主动调一次 `botAvatarFloatSync()`，这条路径不经过 `showSessionContainer`（`createSession` 走 `showSessionContainer(null)`，那里面已统一调用）
- **毛绒材质只能靠 `material:'fluffy'`**：它是 WebGL2 的毛发几何（每根毛发一个 instanced 四边形 + 立体布光），**拿不到 WebGL2 时静默降级成 flat**（只 console.warn 一句），所以在无 GPU 的无头环境里两者截图逐像素相同——曾据此判定「材质无效」删掉、改用 SVG 滤镜凑绒边，结果关掉了真浏览器里最像样的效果。**验这件事只能查源码，不能看截图**。每个 fluffy 实例独占一个 WebGL 上下文：欢迎页 / 悬浮头像 / 面板大预览给 fluffy（上限 3），预设缩略图一律 flat（同挂 23 个会吃光配额，只剩第一个能画出来）；隐藏容器里的头像照样占上下文 → 切会话时 `botAvatarPrune()` 回收。SVG 滤镜只作「无 WebGL2」与 flat 实例的兜底，**fluffy 实例必须摘掉它**（`.bot-av-fluffy canvas{filter:none}`，真毛发上再叠位移会把毛尖揉成锯齿），「传不传材质」与「叠不叠滤镜」由同一个 `BOT_HAS_WEBGL2` 决定。兜底滤镜必须**先膨胀再位移**：`feDisplacementMap` 只搬像素不产生像素，缺 `feMorphology dilate` 实测毛长只有 0.44px；末尾必须 `feComposite in="SourceGraphic" operator="over"` 把原图压回去，否则噪声把眼睛拧歪；**不要用 `operator="in"` 上色**——取交集会把轮廓外的毛全裁光；滤镜区域 -40%/180%，host 要 `overflow: visible`
- **「待机活泼」来自 `mood:'happy'`，不是另写一个动画**：`state` 只管动作（往哪看、怎么晃），眼睛形状是独立字段 `mood`（只有 `neutral`/`happy`）。`happy` = `eyes.arc=1`（弯成 ^ ^），配上 `idle` 会额外带出 0.92 秒周期的呼吸弹跳（lift 3.2 单位 + sx/sy 挤压回弹）。**不传 `mood` 就一直站在那儿**（只有 0.9 单位呼吸），表现为「毛绒有了但没精神」。`waiting` 必须是 `neutral`：那条分支写着 `eyes.slit = 1 - eyes.arc`，happy 会把「眯着眼等批准」算成 0，看起来像在笑。幅度用 `OpenBotAvatar.computePose({state,mood,time,seed})` 量（纯函数，不用挂实例；实测 neutral 0.89 / happy 3.19），**不要用截图验**——无头没 WebGL2 时毛发层根本不画
- **装 SVG 滤镜/符号的 `<svg>` 必须是流外元素**（`position:absolute; width:0; height:0`）：它是 `body` 的第一个子元素，`width/height=0` 不等于不占位——inline 元素照样撑出一个行盒（实测 18px），把 `#app` 顶下去；而 `#app` 是 `height:100vh`，于是整页下移 18px、底部被切、文档多出纵向溢出（还会带出滚动条）。症状是「页面偏移」而不是报错。不要用 `display:none`（部分浏览器解析不到里面的滤镜）。测试锁 `#app` 顶端与底端都贴住视口
- **形象面板的版面是几个耦合值**：展台 216 固定（画布 210，靠 `transform: scale()` 缩档位，拖动不重建），弹窗走 `.modal-setting` 的 960×760，预设 7 列、限高 196 只露两行多。颜色块必须紧跟展台——放到形状库后面会被 23 个形状顶出可视区。测试锁：预览 ≥190、弹窗 ≥660、每行 ≤7、形状区可滚、六姿态与三表情都在。姿态/表情/外观都在侧栏（约 97px），不参与撑高
- **首屏空态只有形象与名字，不要再加能力卡/标语**：那四张卡讲的是"能干什么"，侧栏技能列表和输入区开关已经能看出来，占掉首屏一半高度只为了让人多读四行字（用户明确要求整块删掉）。删完后欢迎页靠 `margin: auto 0` 垂直居中，而 `auto` 要有剩余空间才生效 → `.session-messages` 必须 `flex: 1 0 auto`，否则欢迎页又贴回 76px 顶部留白下面。**首屏 HTML 有两份**（`index.html` 静态首屏 + `01-core.js::_welcomeHtml()` 给每个会话容器重建用），改一处漏一处会出现「第一条消息前一个样、新建对话后另一个样」
- **形象面板的预设缩略图宿主必须显式给宽高**：`.av-preset-thumb` 是 `span`，在 `align-items:center` 的纵向 flex 里宽度收缩为 0，引擎会量到 0 宽并建 0 宽画布——症状是「格子里只剩标签、没有图」，不报错
- **模型客户端一律用 `agent/llm.py::make_openai_client()` 构造**：国内厂商与内网端点走 `trust_env=False` 直连，其余沿用环境代理。本机代理端口随会话变，进程继承到一个死端口后所有模型请求只会报 `Connection error.`，而手 curl 又是通的（curl 读当次的环境变量）。构造点有三处：`LLMClient.__init__` / `refresh`、`main.py::refresh_global_llm()`、`routes/models.py` 的连通性测试——漏一处就是「换台机器就挂」
- **`stream_options` 的降级重试只认「上游明确拒绝」**（400/422 或报文点名）。对任意异常都降级，会把网络错误写成「上游拒绝 stream_options」，把排查引向参数问题

### 最容易踩的 10 条

1. **双 ID**：DB 整数外键、沙箱 venv 目录、trust owner 用 `db_id`；JWT、前端、文件路径用 `public_id`。传错静默返回空
2. **沙箱里删危险函数 ≠ 安全**：`os.open` 删了 `tempfile` 就瘫，pandas/PIL/openpyxl 全废。要换成带同样校验的包装；`_safe_import` 钩子每次 `import os` 都会重删一遍，必须把受控版本装回去
3. **上传/市场安装是 DB-only**（`source='uploaded'` / `'hub'`）：磁盘为真相源的对账必须跳过它们，否则启动对账会删光用户技能；新增 DB-only 来源要加进 `skill_sync._DB_ONLY_SOURCES`。技能市场与上传共用 `server/skill_install.py`，广场只负责「取字节」

**补充：技能定义与 MCP 配置都是「宽容解析」。** 技能 frontmatter 走 `agent/skill_frontmatter.py`（YAML 优先、逐行兜底，认 `name`/`slug`/`title`、`description`/`summary`/`desc`、`metadata:` 嵌套），目录布局支持 4 层；MCP 配置走 `server/mcp/config_parse.py`，JSON / YAML / TOML 都认，容器支持 `mcpServers`/`servers`/`mcp.servers`/`context_servers`。放宽的是**输入形态**，不是安全边界：解压限额、扩展名白名单、风险扫描、凭据不出服务端不能跟着放宽。
4. **SSE 事件名与请求体字段前后端必须同时改**：不一致不报错、只静默失效
5. **字面路径路由排在参数化路径之前**
6. **前端无模块系统**：顶层符号唯一，`12-theme-init.js` 最后加载。`$` 是 querySelector 语义，必须带 `#`/`.`
7. **重新生成不带历史图片**：历史不记录原轮上传清单，全发会回到图片叠加问题
8. **迁移脚本要在改目录/改令牌载荷之前跑完**：`migrate_public_id.py` 未跑完就重启，存量用户全部 401
9. **f-string 替换字段不能嵌同种引号**：`f"{d["k"]}"` 仅 3.12+ 支持，3.10/3.11 导入即 SyntaxError
10. **并发额度绕不过去才有意义**：新增任何「执行工具」的分支都要走 `execute_gated()` / `execute_batch()`，直调 `registry.execute()` 等于不受任何限额（`chat.py` 的单工具分支曾经就是）。串行降级分支同样要过闸门

各架构小节的完整说明在 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

| 主题 | 小节 |
|---|---|
| 文件与消息格式 | 5.1 文档输出隔离 · 5.2 文件预览 · 5.3 消息存储 · 5.4 前端四段式布局 · 5.57 文件库分组与垃圾清理 |
| 账号与鉴权 | 5.5 密码与 DB 管理 · 5.18 安全基线 |
| 日志 | 5.6 日志系统 |
| 沙箱与审批 | 5.7 用户沙箱隔离 · 5.11 审批与访问范围 · 5.14 自伤型工具隔离 · 5.26 沙箱兼容性 · [SANDBOX.md](docs/SANDBOX.md) |
| 技能系统 | 5.8 双仓库 · 5.13 磁盘为真相源 · 5.15 软删除与保留期 · 5.21 用户自助上传 · 5.54 技能市场与 DB-only 来源 |
| 模型与用量 | 5.16 全局/个人配置隔离 · 5.19 用量双轨 · 5.20 记账时机 · 5.24 中断对账 · 5.36 出网代理陷阱 |
| 上下文与多模态 | 5.17 图片支持 · 5.22 图片只发本轮 + 文档按需注入 |
| 循环与编排 | 5.23 循环防护判据 |
| 可观测与质量 | 5.9 意图关键词 · 5.10 任务复盘 · 5.12 执行审计 · 5.25 质量评估集 · 5.27 流程级缺陷 |
| 会话与权限 | 5.28 `/reset` 是上下文边界 · 5.29 模型可见性在解析层生效 |
| 记忆 | 5.30 记忆是第三份用户数据 · 5.32 段注册表 + 条目存储 · 5.33 进化通道 |
| 存储 | 5.31 数据库连接线程共享，用完不许关 |
| 形象 | 5.35 每人一份的几何描述（结构校验 / 生成关思考 / 执行态悬浮） |
| 浏览器 / 终端 | 5.45 浏览器隔离与实时交互 · 5.46 PTY 终端、多标签与 Docker |
| 出口 / 应用联网 | 5.47 出口代理认证、配额、审计 · 5.48 应用联网与三类代理入口 |
| 模型 / 续跑 | 5.49 全局模型与用户模型解析 · 5.50 人工操作正文模式与历史兼容 |
| 访问 / 依赖 | 5.53 只读 / 工作区内修改 / 完全权限 · 5.52 生成应用只用工作区 vendor |
| 任务与预览 | 5.55 任务注册表的延迟清理 · 5.56 预览不跨会话切走 |
| 任务提速 | 5.58 环境自述 · 直连读写工具 · 保存即自检 · 探查刹车 |
| Agent 预设 | 5.59 标准 / PTC 双预设 · run_code 文件队列桥 · 会话级覆盖 |
| 设计系统 | [DESIGN_SYSTEM.md](docs/DESIGN_SYSTEM.md) 8pt 网格 · 控件度量 · 焦点环 |

## 6. NEVER 规则

1. 硬编码 API Key、密码或密钥 —— 用 `AgentConfig` 加密存储或数据库
2. 在 `agent/` 中导入 `server/` 的任何内容
3. 直接操作 `data/users.db` —— 必须通过 `server/database.py`
4. 用 SQL 修改用户密码 —— 密码加盐哈希，覆盖后原密码不可恢复
5. 在工具 `execution_code` 中执行危险操作 —— 沙箱会拦截，但不应依赖沙箱
6. 修改 `agent/skills/` 中已有技能的 `name` 字段 —— 会破坏已有会话的工具调用记录
7. 在前端引入 npm 依赖或构建工具
8. 在生产代码中保留 `print()` —— 用 `agent.logger` 的 `get_logger()`
9. 随意修改 `document_output/` 的布局 —— 沙箱路径替换、文件 API、前端渲染都依赖它。v3 口径是 `document_output/{public_id}/workspaces/{workspace_id}/`（`apps/`、`files/` 及 `save_*` 的 `*_output/`）；共享 session 用 `workspaces/{session_id}` 符号链接别名；v1 `sessions/{sid}/artifacts/` 只读/同名覆盖兼容，不要在这里新增产出
10. 把用户需求写成系统技能脚本 —— 用户技能必须放 `agent/skills/user/{db_id}/`；平台自身工具升级（如 `document` 技能新增 `read_text`）不受此限，但改 `name` 仍按第 6 条
11. 移除 `chat.py` 的 `MAX_MESSAGE_LENGTH`（10000）或 `sessions.py` 的 `MAX_TITLE_LENGTH`（200）
12. 移除 `chat_stream` 的 `get_session()` 存在性检查
13. 移除 `.session-messages` 的 `display: flex; flex-direction: column` —— 用户消息右对齐依赖它
14. 让 `_classify_skill_risk()` 对用户自建技能返回 `require_approval=False`
15. 移除 `server/stores/approval.py` / `server/stores/trust.py` 中的 `session_id` 归属校验

## 7. 测试

回归测试、静态门禁与质量评测脚本由维护者持有，**不随公开仓分发**（其中含验收标准与评测集）。

公开仓只带运行与升级所需的 5 个脚本：`deploy.sh`、`build_sandbox_venv.py`、`migrate_public_id.py`、`migrate_timezone.py`、`clean_orphans.py`。

回归测试、静态门禁、评测集与 Excel 报告在维护者的 `tests/` 目录，不随公开仓分发；本文出现的 `python3 tests/xxx.py` 也是维护者自用命令。

## 8. 提交约定

- commit message 用中文，格式 `type: 简短描述`（`feat:` / `fix:` / `refactor:` / `docs:` / `chore:`）
- 只提交、不推送；推送由维护者执行
- 需要测 API 时创建临时测试用户，不改动已有用户的密码或数据
- 需求或接口格式不确定时先询问，不猜端点、参数或业务逻辑
