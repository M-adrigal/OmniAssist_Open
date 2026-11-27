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
# Environment="AGENT_STREAM_STOP_GRACE=60"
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

**模型**：填 Key、Base URL（OpenAI 兼容端点）、模型名、上下文上限（`32k`/`128k`，留空不限）四项即可，迭代次数与温度用默认。管理员配「全局模型配置」供全站共享，个人配置优先级更高。

**联网搜索**（可选）：「设置 → 联网搜索」选 DeepSeek 或 Tavily，两把 Key 独立。选了哪家只用哪家，**不回落**：选 DeepSeek 没填 Key 会直接报「未配置」。

**MCP 外部工具**（可选）：「设置 → MCP」里加，支持远程 Streamable HTTP（填 URL）和本地命令型（stdio，命令须先装在服务器上）。本地命令型**仅管理员可配，不进沙箱、不受命令白名单约束**，以服务进程权限运行——只装可信命令。两种都能粘贴各家客户端的整段 JSON。

**外观**（可选）：朗读用浏览器原生语音，服务端不用装 TTS；形象的毛绒材质依赖 WebGL2，不支持时降级为平涂。

登录页背景是六段天气视频（`static/video/`，已入库约 24MB），想换素材就重建，**不要手改生成的清单**：

```bash
python3 scripts/build_weather_video.py    # 需 ffmpeg 与网络，只在本机跑一次
```

不想用视频就删掉 `static/js/weather-video-manifest.js`，页面退回渐变底，不报错。

## 11. 两个不要做

**不要装 Redis。** 它只影响审批状态与会话权限模式，单进程下内存实现语义等价；设了连不上也会自动退回内存。真要用（多 worker 场景）再加 `Environment="REDIS_URL=redis://127.0.0.1:6379/0"`，且只绑回环。

**不要开多 worker。** 不要 `gunicorn -w N` 或 `uvicorn --workers N`，**配了 Redis 也不行**。流式对话的任务句柄是进程内字典（`server/routes/chat.py`），多进程下这些接口会打到没有该任务的进程，直接 404：刷新重连（页面空白但后台还在烧 token）、停止按钮、重新生成、审批决议。Redis 只让审批**数据**跨进程可读，解决不了审批**请求**落错进程。

单进程 + 异步 I/O 够用。要更高并发，先调大三组额度里最先满的那组（通常是 `PARALLEL_GLOBAL_HEAVY`），别加 worker 进程。

## 12. 上线之后

运维与排障单独成册：[`OPERATIONS.md`](OPERATIONS.md)。

| 要做的事 | 去哪 |
|---|---|
| 升级到新版本 | OPERATIONS 1（`bash scripts/deploy.sh`） |
| 服务起不来、反复重启 | OPERATIONS 5.1（先看 `journalctl -u agent -n 50`） |
| 模型请求全部 `Connection error.` | OPERATIONS 5.3（`grep "模型出网" logs/app.log`） |
| 技能跑不起来 / 依赖缺失 | OPERATIONS 5.5 |
| 进数据库管理界面 | OPERATIONS 4（`ssh -L 17521:127.0.0.1:17521`） |
| 备份与恢复 | OPERATIONS 3 |

## 13. 安全边界（默认已生效，无需配置）

每用户独立沙箱（网络全阻断、读写限本人产出目录、命令白名单制），API Key 加密存储（密钥来自 `data/.db_secret`，备份按密钥对待），会话入库前遮盖密钥样例与 JWT，对话工具表内不含重启服务、删改文件、列目录与读文件。

唯一例外是 MCP 本地命令型：仅管理员可配，以服务进程权限运行，不进沙箱也不受命令白名单约束。

完整清单与设计理由见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 的 5.7 / 5.14 / 5.26。

## 14. 环境变量速查

全部可选，不设即用默认值。

| 变量 | 默认 | 作用 |
|---|---|---|
| `REDIS_URL` | 空 | 审批/信任状态改用 Redis。空 = 进程内存。见第 11 节 |
| `AGENT_STREAM_STOP_GRACE` | `60` | 客户端断连后后台任务再跑多少秒自动取消。宽限期内重连会取消倒计时，正常刷新不受影响。`0` = 关闭自动停止 |
| `SANDBOX_NETWORK_ALLOWLIST` | 空 | 沙箱网络出口白名单，逗号分隔主机后缀。匹配「等于」或「以 `.该项` 结尾」才放行。空 = 全阻断 |
| `SANDBOX_WRITE_DIRS` | 空 | 追加沙箱可写目录（逗号分隔） |
| `SANDBOX_PIP_INDEX` | 清华源 | 沙箱依赖安装的 pip 镜像源，见第 5 节 |
| `SANDBOX_PIP_TIMEOUT` | `300` | 沙箱内 pip 安装超时（秒） |
| `PARALLEL_TOOL_MAX_WORKERS` | `4` | **单批**并行的线程数，`0` = 整批退化为串行。全服上限由下面三组额度决定 |
| `PARALLEL_GLOBAL_FAST` / `PARALLEL_USER_FAST` | `16` / `4` | 快池（算术、时间、字符统计等纯本地计算），几乎不吃资源 |
| `PARALLEL_GLOBAL_NET` / `PARALLEL_USER_NET` | `8` / `4` | 网络池（联网搜索、抓网页）。调太高会被搜索服务限流 |
| `PARALLEL_GLOBAL_HEAVY` / `PARALLEL_USER_HEAVY` | `3` / `2` | 重池（沙箱执行、生成文档、用户上传技能）。每个名额是一份独立 Python 进程。**2C2G 机器不要调高**，要放宽先看内存 |
| `PARALLEL_ACQUIRE_TIMEOUT` | `120` | 排队等额度的超时秒数。超时后该工具返回「本次未执行」，不会绕过额度 |
| `TRUSTED_PROXY_IPS` | 空 | 可信反向代理 IP 白名单。只有来自这些 IP 的 `X-Forwarded-For` 才被采信，用于登录失败按真实 IP 计数 |
| `WEATHER_FALLBACK_CITY` / `_LAT` / `_LON` | `北京` / 39.90 / 116.41 | 登录页天气的兜底城市，内网或本机访问时用的就是这组。三处必须一起改 |
| `WEATHER_PROVIDER` | `open-meteo` | 首选天气源（`open-meteo` / `wttr`）。只是初始顺序，运行时会按成败自动调整 |
| `WEATHER_CACHE_TTL` / `WEATHER_TIMEOUT` | `300` / `4` | 天气缓存秒数与单次上游超时。取不到就换源，全失败则保持页面当前画面 |
| `WEATHER_MOCK` / `_CLOUD` / `_IS_DAY` | 空 | 强制返回指定天象，用于调试与测试。**生产环境不要设** |
