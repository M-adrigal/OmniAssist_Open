# 部署指南

面向：在一台 Linux 服务器上首次部署，或从旧版本升级。跑起来之后的日常运维与故障排查见 [`OPERATIONS.md`](OPERATIONS.md)。本文所有路径以 `/home/agent/Lightweight_agent_service` 为例，用户名以 `agent` 为例——换成你自己的即可，全文一致即可。

| 项 | 默认值 |
|---|---|
| 主服务端口 | `17520` |
| 数据库管理界面 | `17521`（仅监听 `127.0.0.1`） |
| 数据目录 | `data/`（SQLite + 密钥，受 `.gitignore` 保护） |
| 用户产出目录 | `document_output/{public_id}/` |
| 沙箱目录 | `tool_sandbox/` |
| 日志目录 | `logs/` |

**最少要做的只有 1–6**：装好依赖、跑起来、确认能登录。7–9（systemd、Nginx、防火墙）是上线必需，10–11 是配置与约束，12–14 是参考。

## 1. 准备服务器

- Ubuntu 20.04+ / Debian 11+
- Python 3.10+（3.10 ~ 3.14 均可）
- 至少 2GB 内存、10GB 磁盘

本文命令按 Debian 系写。CentOS / RHEL 把 `apt` 换成 `dnf`、`ufw` 换成 `firewalld`，包名也略有差异（`python3-devel`、`git`、`nginx` 同名）。

```bash
ssh root@your-server-ip
adduser agent
usermod -aG sudo agent
su - agent
```

## 2. 安装系统依赖

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-pip python3-venv git nginx sqlite3 curl
```

中文 PDF 输出需要系统字体（文档技能用到）：

```bash
sudo apt install -y fonts-noto-cjk
# 字体通常落在 /usr/share/fonts/opentype/noto/ 或 /usr/share/fonts/truetype/noto/
```

## 3. 获取代码

```bash
cd /home/agent
git clone https://github.com/M-adrigal/OmniAssist_Open.git Lightweight_agent_service
cd Lightweight_agent_service
```

无法直连 GitHub 时，也可以在本地打包上传：

```bash
scp -r /path/to/Lightweight_agent_service agent@your-server-ip:/home/agent/
```

## 4. 安装 Python 依赖

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## 5. 构建沙箱依赖

技能脚本跑在每用户独立 venv 里，通过 `PYTHONPATH` 继承共享基础 venv（`tool_sandbox/shared/pyX.Y/venv`）里的通用库，不必每个用户重装 python-docx / openpyxl / reportlab 这类重型库。

```bash
python3 scripts/build_sandbox_venv.py

# 默认用清华源；需要换源：
SANDBOX_PIP_INDEX=https://pypi.org/simple python3 scripts/build_sandbox_venv.py
```

**装完就跑，别留给第一个用户。** 跳过这步服务照样起得来，但首次用到某个技能才懒构建，那一等就是几分钟，网络不通还直接失败。

技能沙箱与终端沙箱的区别、依赖安装和排查见 [`docs/SANDBOX.md`](docs/SANDBOX.md)。

## 5.1 交互终端沙箱（可选，推荐生产启用）

Docker/Colima 是宿主机上的独立服务，**不是 Agent 服务的一部分**：需要 Docker 隔离时先启动 daemon，
再启动 `python server/main.py`；只使用宿主终端/宿主技能沙箱时不需要 Docker。Agent 服务本身始终单独启动。
容器只挂载当前会话 workspace，默认 **无网络**。

### 构建镜像

标准方式（需要能拉取 Docker Hub 的 `ubuntu:24.04`）：

```bash
docker build -f deploy/terminal.Dockerfile -t omniassist-terminal:latest .
```

国内网络或 Docker Hub 不可用时，用最小 Alpine 镜像：

```bash
curl -L -o /tmp/alpine.tar.gz \
  https://mirrors.aliyun.com/alpine/v3.21/releases/aarch64/alpine-minirootfs-3.21.3-aarch64.tar.gz
docker import /tmp/alpine.tar.gz omniassist-alpine:3.21
docker build -f deploy/terminal.alpine.Dockerfile -t omniassist-terminal:alpine .
```

对应的 systemd 配置：

```ini
Environment="TERMINAL_DOCKER_IMAGE=omniassist-terminal:alpine"
```

### 启用

在 systemd 的 `[Service]` 中加：

```ini
Environment="TERMINAL_SANDBOX=docker"
Environment="TERMINAL_DOCKER_IMAGE=omniassist-terminal:latest"
Environment="TERMINAL_DOCKER_NETWORK=none"
```

`TERMINAL_SANDBOX=require` 时 Docker 不可用会直接拒绝创建终端，不会静默退回宿主。

终端支持多标签：每个标签独立 PTY，按 `(user_id, session_id, tab)` 隔离。删除会话会关闭该会话全部标签。

### 需要终端联网

默认 `none`。需要 `curl/git` 等联网时：

```ini
Environment="TERMINAL_DOCKER_NETWORK=bridge"
Environment="TERMINAL_DOCKER_PROXY=1"
Environment="EGRESS_PROXY_BIND=0.0.0.0"
```

说明：

- 容器内的 `127.0.0.1` 不是宿主机，代码会把代理地址改成 `host.docker.internal`；
- `EGRESS_PROXY_BIND=0.0.0.0` 会让出口代理监听所有网卡，必须配合防火墙，只允许 Docker 网桥访问代理端口；
- 更严格的生产方案是用独立 Docker 网络 + 固定网段 + 防火墙规则，不要直接暴露到公网；
- 不建议使用 `TERMINAL_DOCKER_NETWORK=host`，那会绕过容器的网络隔离。

### 验证

```bash
docker run --rm --network none -v "$PWD:/workspace" -w /workspace omniassist-terminal:latest bash -lc 'pwd && python3 --version'
```

## 5.2 浏览器隔离（自动）

Agent 浏览器的每个用户（`public_id`）有独立 headless Chrome 进程与临时 profile：

- Cookie / localStorage / 登录态不跨用户；
- profile 在服务退出时清理；
- 同一用户的不同会话共用该用户浏览器登录态；
- 每个用户一个 Chrome，内存占用随在线浏览器用户数增长，2C2G 机器要控制并发；
- 删除会话会关闭对应 page；最后一个 page 关闭后回收该用户 Chrome；
- `BROWSER_IDLE_SECONDS` 控制空闲回收，默认 1800 秒。

不需要额外配置。要从一个用户会话彻底清掉浏览器状态，删除会话或关闭浏览器即可。

### 5.2.1 出口代理认证、配额与审计

出口代理会给浏览器/终端生成每用户令牌（写进代理 URL，不出现在日志）：

```ini
Environment="EGRESS_REQUIRE_AUTH=0"     # 默认 0；浏览器/终端带令牌，匿名调用需放行时保持 0
Environment="EGRESS_USER_QUOTA=300"     # 每用户窗口内请求上限
Environment="EGRESS_USER_QUOTA_WINDOW=60"
```

- 强制认证会把没有令牌的调用（例如应用自动截图）挡掉，开启前先确认这些调用已改造；
- 审计最近 500 条，管理员在「设置 → 应用联网 → 出口审计」查看；
- 代理仍只绑回环，生产容器网络仍应做 egress 强制，不能只依赖代理环境变量。

### 5.2.2 应用外部 API 三种入口

- `POST /api/apps/net/fetch`：普通请求，JSON 返回；二进制响应带 `encoding=base64`；
- `POST /api/apps/net/stream`：流式响应，原样转发上游字节（不缓冲、不 base64）；
- `WS /api/apps/net/ws?url=wss://...`：同源 WebSocket 入口，服务端按白名单连接上游。

三个入口都走同一套：

```text
全局/按 app 域名白名单 + {secret:名字} 用户密钥 + 密钥作用域 + SSRF 防护
```

按 app 白名单在「设置 → 应用联网」配置：

```text
weather_app: api.open-meteo.com
map_app: *.example.org
```

调用时在 JSON body / WebSocket query 里带 `app`：

```json
{ "app": "weather_app", "url": "https://api.open-meteo.com/..." }
```

未配置的 app 继续使用全局白名单；配置了的 app 只能访问自己的域名列表。

WebSocket 上游只接受 `ws/wss` 公网地址；流式入口不做重定向跟随。

## 5.3 macOS 最小验证（Colima，可选）

没有 Docker Desktop 时，可以用 Colima 起一个最小 Linux VM 验证终端沙箱。

```bash
# 安装（Homebrew）
brew install colima docker
# macOS 15 + Colima 建议 virtiofs；sshfs 在某些版本会卡在 fuse allow_other
colima start --cpu 2 --memory 2 --disk 10 --vm-type vz --mount-type virtiofs

# 国内网络用最小 Alpine 镜像
curl -L -o /tmp/alpine.tar.gz \
  https://mirrors.aliyun.com/alpine/v3.21/releases/aarch64/alpine-minirootfs-3.21.3-aarch64.tar.gz
docker import /tmp/alpine.tar.gz omniassist-alpine:3.21
docker build -f deploy/terminal.alpine.Dockerfile -t omniassist-terminal:alpine .
```

启动服务时：

```bash
export PATH="$(brew --prefix)/bin:$PATH"
export TERMINAL_SANDBOX=docker
export TERMINAL_DOCKER_IMAGE=omniassist-terminal:alpine
export TERMINAL_DOCKER_NETWORK=none
python3 server/main.py
```

验证：

```bash
python3 tests/test_terminal_docker_e2e.py
```

停止 VM：

```bash
colima stop
```

Colima 的 Docker socket 在 `~/.colima/default/docker.sock`；`docker context ls` 应看到 `colima *`。
终端管理器会保留宿主 `HOME`/`DOCKER_HOST`，容器内 `HOME` 仍是 `/workspace`。
重启机器后 Colima 不会自动恢复，需要重新 `colima start`；Agent 服务也要单独重启。

Skill Docker 镜像与终端镜像分开：

```bash
bash scripts/build_skill_sandbox.sh                 # 默认 python:3.12-slim
SKILL_SANDBOX_DOCKERFILE=deploy/skill-sandbox.alpine.Dockerfile   bash scripts/build_skill_sandbox.sh               # Docker Hub 不可达时
docker images | grep -E 'omniassist-(terminal|skill)' 
```

`SKILL_SANDBOX=docker/require` 需要 `omniassist-skill-sandbox:latest`；`TERMINAL_SANDBOX=docker/require`
需要 `omniassist-terminal:latest`（或配置的镜像）。两者都不是 Agent 内置。

## 6. 首次启动

只用来初始化和验证：跑通、确认能登录就停掉，长期交给 systemd（第 7 节）。

```bash
python server/main.py
```

首次启动自动完成：在 `data/` 下建库 `users.db` 并初始化默认权限（`admin` 全量、`user` 基础）；建默认管理员 `admin`，**初始密码随机生成，只打印在控制台**；生成 `data/.db_web_password`（`0600`）供数据库管理界面认证。

> ⚠️ 初始密码只进 stdout，不写 `logs/`（日志文件管理员可下载）。记下控制台 `默认管理员初始密码` 那一行。首次登录必须改密，否则平台功能不可用；改密后 `.db_web_password` 自动同步。

浏览器访问 `http://your-server-ip:17520`，确认能登录后 `Ctrl+C` 停掉。

## 7. 交给 systemd 托管

> **生产铁律：只允许 systemd 托管，禁止 `nohup` / 手动前台启动。** 两种方式并存会争抢 17520：systemd 绑定失败（`exit-code=3`），配合 `Restart=always` 陷入反复重启，服务长时间不可用。

```bash
sudo nano /etc/systemd/system/agent.service
```

```ini
[Unit]
Description=OmniAssist
After=network.target

[Service]
Type=simple
User=agent
Group=agent
WorkingDirectory=/home/agent/Lightweight_agent_service

# 必须显式列出系统目录：systemd 一旦用 Environment= 设了 PATH，就不再追加默认路径。
# 只写 venv/bin 会让服务进程里没有 /bin、/usr/bin，沙箱内 run_command 直接 FileNotFoundError。
Environment="PATH=/home/agent/Lightweight_agent_service/venv/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# 环境变量（可选，按需开）。各自含义见第 14 节。
# Environment="AGENT_STREAM_STOP_GRACE=0"
# Environment="SANDBOX_NETWORK_ALLOWLIST=api.example.com"
# Environment="REDIS_URL=redis://127.0.0.1:6379/0"

ExecStart=/home/agent/Lightweight_agent_service/venv/bin/python server/main.py
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=agent

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now agent
sudo systemctl status agent
```

服务自带端口守卫：手动启动时若检测到 systemd 托管会拒绝启动；systemd 重启时会清理手动残留实例。

## 8. 反向代理与 HTTPS

```bash
sudo nano /etc/nginx/sites-available/agent
```

```nginx
server {
    listen 80;
    server_name your-domain.com;

    client_max_body_size 50m;

    location / {
        proxy_pass http://127.0.0.1:17520;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection 'upgrade';
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_cache_bypass $http_upgrade;

        # 对话是流式长连接，超时必须放大，否则长任务会在中途被切断
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/agent /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

HTTPS：

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.com
sudo certbot renew --dry-run
```

> 走反向代理时，若要让登录失败锁定按真实 IP 计数，需在 systemd 单元里加 `Environment="TRUSTED_PROXY_IPS=127.0.0.1"`。不在白名单内的来源，`X-Forwarded-For` **不被采信**（防伪造）。

## 9. 防火墙

```bash
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

只开放这三个。`17520` 由 Nginx 反代访问，`17521` 只绑回环，都不需要对外。

## 10. 配置模型、搜索、MCP 与外观

全部在「设置」里点选，改完保存即热更新，无需重启。

**访问范围**：输入框底部可切换「仅可查看 / 工作区内修改 / 完全权限」。普通用户只能选前两档，完全权限仅管理员；模式存数据库，重启不丢。工作区模式要真正隔离服务器文件，建议 `TERMINAL_SANDBOX=docker`。

**模型**：填 Key、Base URL（OpenAI 兼容端点）、模型名、上下文上限（自由填写，如 `128k`；留空表示不限）四项即可，迭代次数与温度用默认。平台模型供全站共享，个人配置优先。

启动日志里的 `全局默认模型` 只服务后台任务和子 Agent；用户对话按「会话记录 → 用户默认 → 平台默认」解析。排查时看 `对话模型:` 那行，里面会写 provider、model、base 和 source。

**联网搜索**（可选）：「设置 → 联网搜索」选 DeepSeek 或 Tavily，两把 Key 独立。选了哪家只用哪家，**不回落**：选 DeepSeek 没填 Key 会直接报「未配置」。

**MCP 外部工具**（可选）：「设置 → MCP」里加，支持远程 Streamable HTTP（填 URL）和本地命令型（stdio，命令须先装在服务器上）。本地命令型**仅管理员可配，不进沙箱、不受命令白名单约束**，以服务进程权限运行——只装可信命令。两种都能粘贴各家客户端的整段 JSON。

**外观**（可选）：朗读用浏览器原生语音，服务端不用装 TTS；形象的毛绒材质依赖 WebGL2，不支持时降级为平涂。

登录页背景是一块常驻旋转的银河，由前端绘制，不需要素材、不需要 ffmpeg，也不用配置。

`static/video/` 里还留着六段天气视频（约 24MB）与生成脚本 `tools/build_weather_video.py`，但页面已不再挂载视频层，**删掉它们不影响登录页任何可见效果**。想恢复视频背景属于前端改动，见 `AGENTS.md` 的架构约束。

## 11. 两个不要做

**不要装 Redis。** 它只影响审批状态与会话权限模式，单进程下内存实现语义等价；设了连不上也会自动退回内存。真要用（多 worker 场景）再加 `Environment="REDIS_URL=redis://127.0.0.1:6379/0"`，且只绑回环。

**不要开多 worker。** 不要 `gunicorn -w N` 或 `uvicorn --workers N`，**配了 Redis 也不行**。流式对话的任务句柄是进程内字典（`server/routes/chat.py`），多进程下这些接口会打到没有该任务的进程，直接 404：刷新重连（页面空白但后台还在烧 token）、停止按钮、重新生成、审批决议。Redis 只让审批**数据**跨进程可读，解决不了审批**请求**落错进程。

单进程 + 异步 I/O 够用。要更高并发，先调大三组额度里最先满的那组（通常是 `PARALLEL_GLOBAL_HEAVY`），别加 worker 进程。

## 12. 上线之后

运维与排障单独成册：[`OPERATIONS.md`](OPERATIONS.md)。常用四个入口：升级跑 `bash scripts/deploy.sh`；
服务起不来先看 `journalctl -u agent -n 50`；模型请求全报 `Connection error.` 看它的 5.3；
进数据库管理界面走 SSH 隧道（`ssh -L 17521:127.0.0.1:17521`）。

## 13. 安全边界（默认已生效，无需配置）

每用户独立沙箱（网络全阻断、读写限本人产出目录、命令白名单制），API Key 加密存储（密钥来自 `data/.db_secret`，备份按密钥对待），会话入库前遮盖密钥样例与 JWT，对话工具表内不含重启服务、删改文件、列目录与读文件。

唯一例外是 MCP 本地命令型：仅管理员可配，以服务进程权限运行，不进沙箱也不受命令白名单约束。

完整清单与设计理由见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 的 5.7 / 5.14 / 5.26。

## 14. 环境变量速查

全部可选，不设即用默认值。

| 变量 | 默认 | 作用 |
|---|---|---|
| `REDIS_URL` | 空 | 审批/信任状态改用 Redis。空 = 进程内存。见第 11 节 |
| `AGENT_STREAM_STOP_GRACE` | `0` | 客户端断连后后台任务再跑多少秒自动取消。`0` = 关闭自动停止（默认，任务与 SSE 解耦）；设 `300` 可回收关闭标签页后的孤儿任务 |
| `SANDBOX_NETWORK_ALLOWLIST` | 空 | 沙箱网络出口白名单，逗号分隔主机后缀。匹配「等于」或「以 `.该项` 结尾」才放行。空 = 全阻断 |
| `SANDBOX_WRITE_DIRS` | 空 | 追加沙箱可写目录（逗号分隔） |
| `SKILL_SANDBOX` | `auto` | Skill 执行隔离：`host` / `docker` / `require` / `auto`。生产建议 `docker`；`require` 镜像缺失时直接报错，不静默退回 host |
| `SKILL_DOCKER_IMAGE` | `omniassist-skill-sandbox:latest` | Skill 沙箱镜像，构建：`bash scripts/build_skill_sandbox.sh`；Docker Hub 不可达时用 `docker build -f deploy/skill-sandbox.alpine.Dockerfile -t omniassist-skill-sandbox:latest .`（基于本机 `omniassist-terminal:alpine`） |
| `SKILL_DOCKER_NETWORK` | `none` | Skill 容器网络；声明网络域名的 Skill 应配合 egress proxy，通常设 `bridge` |
| `SKILL_DOCKER_USER` | 宿主 UID:GID | 容器运行用户；默认继承宿主 UID，保证 workspace 可写 |
| `SANDBOX_PIP_INDEX` | 清华源 | 沙箱依赖安装的 pip 镜像源，见第 5 节 |
| `SANDBOX_PIP_TIMEOUT` | `300` | 沙箱内 pip 安装超时（秒） |
| `PARALLEL_TOOL_MAX_WORKERS` | `4` | **单批**并行的线程数，`0` = 整批退化为串行。全服上限由下面三组额度决定 |
| `PARALLEL_GLOBAL_FAST` / `PARALLEL_USER_FAST` | `16` / `4` | 快池（算术、时间、字符统计等纯本地计算），几乎不吃资源 |
| `PARALLEL_GLOBAL_NET` / `PARALLEL_USER_NET` | `8` / `4` | 网络池（联网搜索、抓网页）。调太高会被搜索服务限流 |
| `PARALLEL_GLOBAL_HEAVY` / `PARALLEL_USER_HEAVY` | `3` / `2` | 重池（沙箱执行、生成文档、用户上传技能）。每个名额是一份独立 Python 进程。**2C2G 机器不要调高**，要放宽先看内存 |
| `PARALLEL_ACQUIRE_TIMEOUT` | `120` | 排队等额度的超时秒数。超时后该工具返回「本次未执行」，不会绕过额度 |
| `TERMINAL_DOCKER_PROXY` | `0` | `TERMINAL_DOCKER_NETWORK=bridge` 时是否注入出口代理 |
| `BROWSER_IDLE_SECONDS` | `1800` | 用户 Chrome 空闲回收秒数；`0` 不按空闲关闭 |
| `EGRESS_PROXY_BIND` | `127.0.0.1` | 出口代理监听地址；容器联网时才改 `0.0.0.0`，必须配防火墙 |
| `EGRESS_REQUIRE_AUTH` | `0` | 出口代理强制每用户令牌；匿名截图等调用会被挡 |
| `EGRESS_USER_QUOTA` / `_WINDOW` | `300` / `60` | 每用户窗口内请求上限 / 窗口秒数；`0` 关闭 |
| `TRUSTED_PROXY_IPS` | 空 | 可信反向代理 IP 白名单。只有来自这些 IP 的 `X-Forwarded-For` 才被采信，用于登录失败按真实 IP 计数 |
| `WEATHER_FALLBACK_CITY` / `_LAT` / `_LON` | `北京` / 39.90 / 116.41 | 登录页天气的兜底城市，内网或本机访问时用的就是这组。三处必须一起改 |
| `WEATHER_PROVIDER` | `open-meteo` | 首选天气源（`open-meteo` / `wttr`）。只是初始顺序，运行时会按成败自动调整 |
| `WEATHER_CACHE_TTL` / `WEATHER_TIMEOUT` | `300` / `4` | 天气缓存秒数与单次上游超时。取不到就换源，全失败则保持页面当前画面 |
| `WEATHER_MOCK` / `_CLOUD` / `_IS_DAY` | 空 | 强制返回指定天象，用于调试与测试。**生产环境不要设** |
