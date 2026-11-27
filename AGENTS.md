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

**环境变量**（均有默认值）：

| 变量 | 作用 |
|---|---|
| `AGENT_PORT` | 仅 `scripts/deploy.sh` 的健康探测使用，默认 17520；服务本身端口硬编码在 `server/main.py` |
| `SANDBOX_NETWORK_ALLOWLIST` | 沙箱网络出口白名单（逗号分隔主机后缀）；留空即完全禁止外联 |
| `SANDBOX_WRITE_DIRS` | 追加沙箱写白名单目录 |
| `SANDBOX_PIP_INDEX` | 沙箱依赖安装的 pip 镜像源 |
| `REDIS_URL` | 审批与信任模式共享存储；多 worker 部署必须设，留空用进程内存 |
| `AGENT_STREAM_STOP_GRACE` | 客户端断开后后台任务自动取消的宽限秒数，默认 60，0 表示关闭 |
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
2. **顶层符号名全项目唯一**——多个 `<script>` 共享作用域，重名会静默覆盖。改完跑 `scripts/check_static.py`
3. `12-theme-init.js` 必须最后加载（含 `DOMContentLoaded` 入口）
4. 不引入 ES Module、npm 依赖或构建工具
5. 独立页面（如 `usage.html`）用单独脚本 + IIFE 包裹 + `'use strict'`

新增功能的顺序：在对应 js 文件加函数 → 样式加到 `static/css/` 对应职责文件 → `node --check` → `python3 scripts/check_static.py`。

### 4.2 改动路径

| 要改的东西 | 动哪里 | 注意 |
|---|---|---|
| 加工具能力 | `agent/skills/<name>/SKILL.md` + `scripts/<tool>.py`（含 `execute()`） | 脚本在沙箱跑；额外依赖写 `# DEPENDENCIES:` 注释 |
| 加 API 端点 | `server/routes/` 新模块 → `routes/__init__.py` 的 `routers` 注册 | 字面路径必须排在参数化路径前，否则 `GET /trash` 会被 `GET /{id}` 吃掉 |
| 加表/列 | 核心表在 `server/database.py::init_db()`；`model_providers`/`model_entries` 在 `model_store.py`，`token_usage`/`usage_pending` 在 `usage_store.py`，记忆三表在 `memory_store.py`，`search_usage` 在 `search_runtime.py` | `CREATE TABLE IF NOT EXISTS` + 幂等 `ALTER`；先 `grep` 确认表建在哪个模块，往 `init_db()` 硬塞会与模块自初始化打架 |
| 改 SSE 事件 | 后端 `chat.py` 的 `yield` + 前端 `04-stream.js::handleStreamEvent` | 两处必须同时改；事件名不一致不报错、只静默失效 → 跑 `check_contract.py` |
| 改前端脚本 | `static/js/` 新文件 → `index.html` 按顺序加 `<script>` | 顶层符号唯一；`12-theme-init.js` 永远最后 → 跑 `check_static.py` |
| 改前端请求 | `05-chat-actions.js` / `06-attachments-files.js` 等 | 请求体字段与 `server/models.py` 对齐 → 跑 `check_contract.py` + `test_send_body.py` |
| 改样式 | `static/css/` 对应职责文件 | 文件顺序即层叠顺序 → 跑 `check_static.py` + `test_frontend_flows.py` |
| 改沙箱边界 | `agent/sandbox.py` | 删 `os.*` 前先查标准库是否依赖它（`os.open` → `tempfile`）→ 跑 `test_sandbox_compat.py` |
| 改并行 / 并发额度 | `agent/parallel_executor.py` | 额度令牌只包住「执行那一刻」，**绝不能包住审批等待**（用户不点确认会把全服堵死）。新执行路径必须过 `execute_gated()` / `execute_batch()` → 跑 `test_parallel_executor.py` |
| 改系统提示词 | `agent/agent.py` 的 `_TOOL_BATCH_RULE` / `_DELIVERABLE_RULE` | 不要写具体工具名，名字会漂；判据写成条件式而不是罗列 → 跑 `test_prompt_tools.py` |
| 改技能存储 | `skill_editor.py` / `skill_sync.py` / `skill_upload.py` | 上传技能是 DB-only，对账必须跳过它 → 跑 `test_skill_sync.py` + `test_skill_upload.py` |
| 改用量聚合 / 明细 | `usage_store.list_session_usage` / `session_detail` + `routes/usage.py` + `usage.js::openDetail` | 无会话调用（形象生成、记忆整理）的 `session_id` 是 NULL：按它单键 `GROUP BY` 会把不同功能并成「（无会话）」一行；明细拿空串拼 `/session/` 直接 404。合成键要带 `user_id`（全平台视图不能并人）→ 跑 `test_usage_orphan.py` |
| 改 MCP 接入 | `agent/mcp_client.py` / `mcp_stdio.py` + `server/mcp_*` + `routes/mcp.py` + `js/16-mcp-panel.js` | 远程 HTTP 与本地 stdio 两条路分开验；stdio 仅管理员可配置、在主进程起子进程，不进沙箱 → 跑 `test_mcp_*` |
| 改朗读 | `js/17-tts.js` / `20-tts-settings.js` | `speechSynthesis` 是全局单例，切换会话、发消息、重生成都要 `ttsStop()`；音色名以真实浏览器读回值为准，别照系统命令猜 → 跑 `test_tts.py` / `test_tts_settings.py` |
| 改状态栏统计 | `server/context_usage.py` + `js/18-context-usage.js` / `19-token-usage.js` | 上下文未设上限时只写「未设上限」，不编造百分比；压缩原文与压缩版同事务写，归档失败就不压缩 → 跑 `test_context_usage.py` / `test_status_chips.py` |
| 改对话工具表 | `server/main.py` 的注册处 + `agent/tools.py::classify_skill_risk` | 运维类工具只保留函数、不注册给对话；测试名单必须从注册项反推，不能从 `def diag_*` 反推 → 跑 `test_diag_tool_gate.py` / `test_prompt_tools.py` |
| 改用户产出目录 | `server/database.py::_output_root()` / `_create_user_directories()` | 生产库在 `data/` 时用项目根，临时库用临时目录旁的目录。测试造用户不要往项目 `document_output` 建目录 → 跑 `test_dual_id.py` |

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
  approval_store.py     审批状态机（按 session 隔离）
  trust_store.py        信任模式（request / full）
  kv.py                 上述两者的共享后端（内存 / Redis）
  usage_store.py        Token 用量
  memory_store.py       长期记忆
  model_store.py        供应商与模型池
  search_client.py      搜索与抓取客户端
  search_runtime.py     搜索缓存与计数
  user_tools.py         用户技能脚本注册为工具
  context_usage.py      上下文占用统计（请求级快照，不落库）
  avatar_spec.py        形象定义的结构 / 规模 / 越界校验 + 官方设计提示词读取
  avatar_store.py       user_avatar 表（每人一份形象，覆盖内置 chat）
  mcp_store.py          mcp_servers（平台目录）+ user_mcp_servers（开关、凭据、请求头，按人）
  mcp_config_parse.py   解析各家客户端的配置文本（只解析不落库，凭据明文不出服务端）
  mcp_config_file.py    配置清单：渲染成整份 JSON + 存回来时对账（条目全量、字段部分）
  mcp_tools.py          MCP 工具注册为工具（前缀隔离 / 风险分级 / 定义指纹热更新）
  mcp_agent_tools.py    给 agent 的三件套：mcp_list / mcp_probe / mcp_add（加但不开）
  cleanup_scheduler.py  后台清理
  _restart_helper.py    自重启辅助进程
  prompts/              随代码走的提示词（命名与用途对应，别散落在各路由里）
    avatar_design.md    形象生成提示词（上游 skills/generate-avatar 原文）
  routes/               auth / chat / config / models / files / sessions / skills /
                        skill_upload / upload / users / memory / approval / usage / audit /
                        weather（登录页天气背景，公开端点）/ avatar（形象读写与生成）/
                        mcp（MCP 服务目录、开关、凭据、测试连通、贴配置解析与导入）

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
    weather-bg.js       天气 → 底景/色罩/星光：纯函数算场景，applyScene 写 CSS 变量
    weather-fx.js       降水层：canvas 画雨丝与雪花，precipSpec → 粒子 → 逐帧推进
    weather-video-manifest.js
                        底景视频清单（构建脚本生成，勿手改）：每段的亮度与路径
  css/                  顺序即层叠顺序
  img/                  登录页底图
  video/                登录页底景视频：晴/多云/阴/雾/雪/夜六段 + poster/ 首帧
  vendor/open-bot-avatar/
                        形象引擎 IIFE 产物（open-bot-avatar.min.js + NOTICE + LICENSE）

scripts/                运维脚本 + 回归测试
data/                   运行时数据（不提交）
document_output/        用户产出（按 public_id 隔离，不提交）
tool_sandbox/           沙箱 venv（不提交）
logs/                   日志（不提交）
```

### 约束

- 依赖方向 `server/` → `agent/`，不可反向；`agent/` 可独立运行
- 数据库只通过 `server/database.py` 访问，用 `_get_connection()` 取线程本地连接
- 工具由 `skill_registry.py` 从 `agent/skills/` 加载脚本，AST 解析生成定义，`ToolRegistry.register_tool()` 注册执行器
- 路由：登录页 `/static/login.html`，主页 `/static/index.html`，API 前缀 `/api/`
- **状态持久化**：推理强度（`off`/`low`/`high`/`max`）存 `localStorage` 且同步到服务端 `model_configs.thinking_mode`，两端须一致；温度策略仅存服务端，前端不缓存。`max` 只有支持它的模型才真正生效（DeepSeek 的 `reasoning_effort` 支持 `max`），其余由 `model_gateway` 按 `cap.max_effort` 落回 `high`，不透传非法值
- **并发切换**：`switchSession` 用 `_switchLock` + `_switchSeqId` 防并发混乱，`deleteSession` 用 `_deleteLock`
- **消息字段兼容**：`search`/`thought`/`tools` 均为可选字段，新增时保持向后兼容；`renderHistoryMessage()` 通过 `hasMeta` 判断是否用三段式布局
- **并发三层**：单批线程数 → 单用户额度 → 全局额度，越往外越紧。工具按资源成本分**快 / 网络 / 重**三池，未登记工具默认进重池（漏登记只会限得更紧，不会失控）。满额是排队 + 超时，不是绕过
- **登录页天气背景分五层**：`weather.py`（IP→城市→WMO 代码→九档天象，永不抛 500）→ `weather-bg.js`（天象+时段 → 底景键、亮度增益、暖/冷/灰/暗/星/云）→ 底景视频（九档天象收敛成六段「世界」，见 `SKY_TO_BG`）→ CSS 色罩（只过渡 opacity，因为渐变之间无法插值）→ `weather-fx.js`（降水画在 canvas 上，**雨不来自视频**：素材站没有「天空+雨丝」，所有雨景都是街面或车内）。改其中任何一层的字段名，另一层静默不生效
- **底景视频必须亮度归一**：六段素材原生亮度差三倍（雪 171 / 多云 121 / 夜 29），`clipGain()` 用 `baseLuma / luma` 拉回同一基准，否则换天气时整页亮度会跳一截。`luma` 是 ffmpeg 量出来的，写在 `weather-video-manifest.js`，只能由 `scripts/build_weather_video.py` 生成
- **底景视频必须是 2560×1440**：Retina 下视口是 2560 物理像素，低于这个尺寸就要浏览器运行时放大，边缘成涂抹块——表现只是「有点糊」，不报错。素材站最高只有 1080p，所以 2560 由编码时 `lanczos + unsharp` 放大（`WIDTH=2560 / CRF=26 / SHARPEN=0.5`，夜景 0.25），价值在于把放大从浏览器挪到编码器。清单记 `w`/`h` 并由测试断言，降下去会红
- **视频层失效要退回渐变**：清单缺失、素材 404、`prefers-reduced-motion`、省流量模式，都必须安静退回 `--scene-photo` 的渐变底。`preload="none"` 只是首屏不抢带宽，真决定要放时必须把 `preload` 抬回 `auto` 并 `load()`——否则一直不发起请求，而「解码出首帧才淡入」在等这个请求，画面永远停在渐变底
- **左上角信息块（定位 · 天象 / 日期 · 时间）是独立 DOM，不参与背景合成**：两行，上行「在哪、外面什么样」，下行「什么时候」——四段挤一行会变成一串等权重的字，城市就不成其为起点。订阅 `start({onUpdate})` 拿同一份 payload。四条口径：①城市中文名靠 `ipwho.is?lang=zh-CN`，不带参数返回的是 "Nanchang"/"Jiangxi Sheng"，不要自己维护拼音表（表永远不全）；②时钟与日期共用 `localParts()`——各算一次的话跨零点会一行显示今天、一行显示昨天；优先用接口的 `utc_offset`（按经纬度算），但 `offline` 时它是 `0`，必须判 `timezone` 非空才用，否则整行跳到 UTC；③`.scene-meta [hidden] { display: none }` 必须显式写——作者样式的 display 会覆盖 UA 的 `[hidden]`，症状是「写了 hidden 照样显示」；④天象图标与中文名同在 `weather-bg.js`（`SKY_ICON` / `SKY_LABEL`），测试按 `SKIES` 反查两份名单，加一档天象漏写图标会红
- **内网/本机访问时 IP 定位不生效**：`_is_routable()` 对私有地址直接返回 False，城市固定回落到 `WEATHER_FALLBACK_CITY`（默认北京），天气也是那个城市。本地预览想看真实数据就 `WEATHER_FALLBACK_CITY=宜春`，或从公网 IP 访问
- **天气源必须是两个，且顺序会自己调**：`api.open-meteo.com` 在国内网络下经常 TLS 握手超时（同一台机器同一分钟，一次 1.2s 通、下一次 12s 无响应），只有一个源时它一抖整块就 `offline`，左上角空一片——用户看到的是「定位和天气都没了」。备用源 `wttr.in`（同样免 key），失败后 10 分钟内排到后面，回来自动换回。两条必须记住：①**wttr 用的是 WWO 代码表**（113 晴 / 116 多云 / 119 阴），和 WMO 区间完全错开，拿错表不报错、只会把晴天显示成「阴」，所以 `_WWO_TO_SKY` 与 `_WMO_TO_SKY` 是两张独立的表；②**wttr 不返回 `is_day`**，按当天日出日落 + 定位带回来的时区偏移算，因此 `_resolve_location()` 要顺手把 `tz`/`tz_offset` 带下来
- **`source` 有三档空状态，别混用**：`degraded`＝位置查到了、天气取不到（只显示城市）；`offline`＝连定位都失败（只留日期时间）。前端还要求**有温度才显示天气段**——占位的 `sky=clear` 单独摆出来没有信息量，还会让人以为真查到了
- **形象存 `user_avatar`，不塞 `model_configs`**：那张表的语义是模型与凭据，还有「平台默认 → 个人覆盖」的合并逻辑，形象跟模型无关；混放会让将来清理模型配置顺手把形象带走。`user_id` 一律 `db_id`。服务端（`avatar_spec.py`）只查结构 / 规模 / 越界，**几何合法性以引擎 `validateAvatar()` 为准**——复刻判定等于维护第二份几何规则，引擎升级后表现为「保存成功但画出来是错的」
- **自然语言生成形象必须关思考**：`ModelGateway(name).build_params(False, temperature=0.4)` 取 `api_params` 的 `extra_body` / `reasoning_effort` 透传给 `llm.chat`。实测开思考 11.2s 且 `content` 为空（输出预算全烧在 reasoning 上），关思考 2.3s 出合法 JSON。超时用模块级线程池 `submit().result(timeout=100)`，**不能 `with ThreadPoolExecutor(...)`**——`with` 退出会等线程跑完
- **执行态悬浮头像的忙碌判据必须先判会话存在**：`if (!state.currentSessionId) return false`。缺这一句时 `streamingSessionId === currentSessionId` 是 `null === null` 恒真，任务结束后头像还在转（同类错在会话浮标忙碌圈上已经犯过）。姿态映射集中在 `11c-bot-avatar.js`，不要在 `04-stream.js` 里就地翻译事件名
- **「要不要常驻」只能看当前会话自己的容器**：`state.sessionContainers[sid].element.querySelector('.welcome-message')`，**不能全文档查**。`deleteSession` 会往 `__default__` 容器塞一张欢迎页留着（隐藏但仍在 DOM），全文档查询命中它 → 判成「还在欢迎页」→ 删掉新建的空对话再点回原对话，头像就再也不出现。`deleteSession` 还要主动调一次 `botAvatarFloatSync()`，这条路径不经过 `showSessionContainer`（`createSession` 走 `showSessionContainer(null)`，那里面已统一调用）
- **毛绒材质只能靠 `material:'fluffy'`，不要自己用 SVG 滤镜去凑**：引擎的 fluffy 是 WebGL2 的毛发几何（每根毛发一个 instanced 四边形 + 立体布光），**拿不到 WebGL2 时它静默降级成 flat，只在控制台 warn 一句**——所以在无 GPU 的无头环境里 flat 与 fluffy 的截图逐像素相同。曾经据此判定「材质无效」把它删掉、改用 `feDisplacementMap` 补绒边，结果在真实浏览器里最像样的效果被关掉。**要验这件事只能查源码，不能看截图**。每个 fluffy 实例各占一个 WebGL 上下文，所以按实例分配：欢迎页 / 悬浮头像 / 面板大预览给 fluffy（≤3），七个预设缩略图一律 `material:'flat'`（同挂 7 个会吃光配额，只剩第一个能画出来）。会话容器是隐藏保留的，隐藏容器里的头像照样占上下文 → 切会话时 `botAvatarPrune()` 回收。SVG 滤镜只作为「无 WebGL2」与 flat 实例的兜底，**且 fluffy 实例必须摘掉它**（`.bot-av-fluffy canvas{filter:none}`，真毛发上再叠位移会把毛尖揉成锯齿），「传不传材质」与「叠不叠滤镜」必须由同一个 `BOT_HAS_WEBGL2` 决定。兜底滤镜本身必须是「先膨胀再位移」：`feDisplacementMap` 只搬像素不产生像素，少了 `feMorphology dilate` 轮廓不会往外长（只做位移实测毛长 0.44px，等于没有）；末尾必须 `feComposite in="SourceGraphic" operator="over"` 把原图压回去，否则噪声把眼睛拧歪；**不要用 `operator="in"` 给毛层上色**——取交集会把轮廓外的毛全裁光；滤镜区域 -40%/180%；host 要 `overflow: visible`
- **「待机活泼」来自 `mood:'happy'`，不是另写一个动画**：`state` 只管动作（往哪看、怎么晃），眼睛形状是独立字段 `mood`（只有 `neutral`/`happy`）。`happy` = `eyes.arc=1`（弯成 ^ ^），配上 `idle` 会额外带出 0.92 秒周期的呼吸弹跳（lift 3.2 单位 + sx/sy 挤压回弹）。**不传 `mood` 就一直站在那儿**（只有 0.9 单位呼吸），表现为「毛绒有了但没精神」。`waiting` 必须是 `neutral`：那条分支写着 `eyes.slit = 1 - eyes.arc`，happy 会把「眯着眼等批准」算成 0，看起来像在笑。幅度用 `OpenBotAvatar.computePose({state,mood,time,seed})` 量（纯函数，不用挂实例；实测 neutral 0.89 / happy 3.19），**不要用截图验**——无头没 WebGL2 时毛发层根本不画
- **装 SVG 滤镜/符号的 `<svg>` 必须是流外元素**（`position:absolute; width:0; height:0`）：它是 `body` 的第一个子元素，`width/height=0` 不等于不占位——inline 元素照样撑出一个行盒（实测 18px），把 `#app` 顶下去；而 `#app` 是 `height:100vh`，于是整页下移 18px、底部被切、文档多出纵向溢出（还会带出滚动条）。症状是「页面偏移」而不是报错。不要用 `display:none`（部分浏览器解析不到里面的滤镜）。测试锁 `#app` 顶端与底端都贴住视口
- **形象面板的版面是三个耦合值**：预览 200（展台 216）、弹窗 680、预设 7 格一行。缩略图放大到 52 之后，4 列两行会顶出 774 的可视高度（`min(86vh,880px)` @900 窗口），把「颜色」压到滚动区外。测试锁三条：预览 ≥190、弹窗 ≥660、七格 `offsetTop` 相同。姿态/表情两行在侧栏里（97px，远小于展台 216），不参与撑高——**弹窗要不要滚动只取决于视口高度，别拿小窗口的截图当回归**
- **首屏空态只有形象与名字，不要再加能力卡/标语**：那四张卡讲的是"能干什么"，侧栏技能列表和输入区开关已经能看出来，占掉首屏一半高度只为了让人多读四行字（用户明确要求整块删掉）。删完后欢迎页靠 `margin: auto 0` 垂直居中，而 `auto` 要有剩余空间才生效 → `.session-messages` 必须 `flex: 1 0 auto`，否则欢迎页又贴回 76px 顶部留白下面。**首屏 HTML 有两份**（`index.html` 静态首屏 + `01-core.js::_welcomeHtml()` 给每个会话容器重建用），改一处漏一处会出现「第一条消息前一个样、新建对话后另一个样」
- **形象面板的预设缩略图宿主必须显式给宽高**：`.av-preset-thumb` 是 `span`，在 `align-items:center` 的纵向 flex 里宽度收缩为 0，引擎会量到 0 宽并建 0 宽画布——症状是「格子里只剩标签、没有图」，不报错
- **模型客户端一律用 `agent/llm.py::make_openai_client()` 构造**：国内厂商与内网端点走 `trust_env=False` 直连，其余沿用环境代理。本机代理端口随会话变，进程继承到一个死端口后所有模型请求只会报 `Connection error.`，而手 curl 又是通的（curl 读当次的环境变量）。构造点有三处：`LLMClient.__init__` / `refresh`、`main.py::refresh_global_llm()`、`routes/models.py` 的连通性测试——漏一处就是「换台机器就挂」
- **`stream_options` 的降级重试只认「上游明确拒绝」**（400/422 或报文点名）。对任意异常都降级，会把网络错误写成「上游拒绝 stream_options」，把排查引向参数问题

### 最容易踩的 10 条

1. **双 ID**：DB 整数外键、沙箱 venv 目录、trust owner 用 `db_id`；JWT、前端、文件路径用 `public_id`。传错静默返回空
2. **沙箱里删危险函数 ≠ 安全**：`os.open` 删了 `tempfile` 就瘫，pandas/PIL/openpyxl 全废。要换成带同样校验的包装；`_safe_import` 钩子每次 `import os` 都会重删一遍，必须把受控版本装回去
3. **上传技能是 DB-only**（`source='uploaded'`）：磁盘为真相源的对账必须跳过它，否则启动对账会删光用户上传的技能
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
| 文件与消息格式 | 5.1 文档输出隔离 · 5.2 文件预览 · 5.3 消息存储 · 5.4 前端四段式布局 |
| 账号与鉴权 | 5.5 密码与 DB 管理 · 5.18 安全基线 |
| 日志 | 5.6 日志系统 |
| 沙箱与审批 | 5.7 用户沙箱隔离 · 5.11 审批与权限模式 · 5.14 自伤型工具隔离 · 5.26 沙箱兼容性 |
| 技能系统 | 5.8 双仓库 · 5.13 磁盘为真相源 · 5.15 软删除与保留期 · 5.21 用户自助上传 |
| 模型与用量 | 5.16 全局/个人配置隔离 · 5.19 用量双轨 · 5.20 记账时机 · 5.24 中断对账 · 5.36 出网代理陷阱 |
| 上下文与多模态 | 5.17 图片支持 · 5.22 图片只发本轮 + 文档按需注入 |
| 循环与编排 | 5.23 循环防护判据 |
| 可观测与质量 | 5.9 意图关键词 · 5.10 任务复盘 · 5.12 执行审计 · 5.25 质量评估集 · 5.27 流程级缺陷 |
| 会话与权限 | 5.28 `/reset` 是上下文边界 · 5.29 模型可见性在解析层生效 |
| 记忆 | 5.30 记忆是第三份用户数据 · 5.32 段注册表 + 条目存储 · 5.33 进化通道 |
| 存储 | 5.31 数据库连接线程共享，用完不许关 |
| 形象 | 5.35 每人一份的几何描述（结构校验 / 生成关思考 / 执行态悬浮） |

## 6. NEVER 规则

1. 硬编码 API Key、密码或密钥 —— 用 `AgentConfig` 加密存储或数据库
2. 在 `agent/` 中导入 `server/` 的任何内容
3. 直接操作 `data/users.db` —— 必须通过 `server/database.py`
4. 用 SQL 修改用户密码 —— 密码加盐哈希，覆盖后原密码不可恢复
5. 在工具 `execution_code` 中执行危险操作 —— 沙箱会拦截，但不应依赖沙箱
6. 修改 `agent/skills/` 中已有技能的 `name` 字段 —— 会破坏已有会话的工具调用记录
7. 在前端引入 npm 依赖或构建工具
8. 在生产代码中保留 `print()` —— 用 `agent.logger` 的 `get_logger()`
9. 修改 `document_output/` 的目录结构或命名规则 —— 沙箱路径替换、文件 API、前端渲染均依赖 `{public_id}/{type_output}/`
10. 修改 `agent/skills/` 中系统技能的脚本 —— 用户技能必须放 `agent/skills/user/{db_id}/`
11. 移除 `chat.py` 的 `MAX_MESSAGE_LENGTH`（10000）或 `sessions.py` 的 `MAX_TITLE_LENGTH`（200）
12. 移除 `chat_stream` 的 `get_session()` 存在性检查
13. 移除 `.session-messages` 的 `display: flex; flex-direction: column` —— 用户消息右对齐依赖它
14. 让 `_classify_skill_risk()` 对用户自建技能返回 `require_approval=False`
15. 移除 `approval_store.py` / `trust_store.py` 中的 `session_id` 归属校验

## 7. 测试

回归测试、静态门禁与质量评测脚本由维护者持有，**不随公开仓分发**（其中含验收标准与评测集）。

公开仓只带运行与升级所需的 5 个脚本：`deploy.sh`、`build_sandbox_venv.py`、`migrate_public_id.py`、`migrate_timezone.py`、`clean_orphans.py`。

本文其它位置出现的 `python3 scripts/xxx.py`（`run_tests` / `check_*` / `test_*` / `eval_*`）是维护者自用命令，公开仓不含这些文件。

## 8. 提交约定

- commit message 用中文，格式 `type: 简短描述`（`feat:` / `fix:` / `refactor:` / `docs:` / `chore:`）
- 只提交、不推送；推送由维护者执行
- 需要测 API 时创建临时测试用户，不改动已有用户的密码或数据
- 需求或接口格式不确定时先询问，不猜端点、参数或业务逻辑
