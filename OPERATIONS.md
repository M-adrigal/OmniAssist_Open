# 运维与排障

面向：已经按 [`deploy.md`](deploy.md) 部署完成、服务正在运行。首次部署与模型配置看那份，这里只管「跑起来之后」。

| 项 | 值 |
|---|---|
| systemd 服务名 | `agent` |
| 主端口 | `17520` |
| 数据库 | `data/users.db`（SQLite，WAL） |
| 用户产出 | `document_output/{public_id}/` |
| 日志 | `logs/` |

| 要做的事 | 小节 |
|---|---|
| 升级到新版本 | 1 更新代码 |
| 看日志 | 2 日志 |
| 备份 / 恢复 | 3 备份与恢复 |
| 加人、改角色、看服务活着没 | 4 用户管理与健康检查 |
| 出故障 | 5 故障排除 |
| 浏览器 / 终端 / 出口代理 | 5.7 / 5.8 / 5.9 |
| 跑回归 | 5.12 |

## 1. 更新代码

```bash
bash scripts/deploy.sh
```

依次做：端口预检并清理手动残留 → `git pull --ff-only` → 装依赖 → 重启 systemd → 15 次健康探测。

> ⚠️ **它不跑数据库迁移。** 正确顺序：`git pull` → **跑迁移** → `bash scripts/deploy.sh`（迁移先备份，服务还没重启，出问题好回退）。

**从旧版本升级**：只有两处需要手动迁移，都幂等。逐版明细见 [`CHANGELOG.md`](CHANGELOG.md)。

| 适用 | 脚本 | 作用 |
|---|---|---|
| v2.0.0 之前的老库 | `python3 scripts/migrate_public_id.py` | 回填 `public_id` 并重命名产出目录。否则存量用户全部被判未登录（401 锁死）。结尾若提示「仍有 N 个用户缺少 public_id」，**禁止启动服务**，先排查 |
| 含时间基准变更的版本 | `python3 scripts/migrate_timezone.py` | 全库时间统一为本地时间。先 `--dry-run` 看要改什么；自动备份到 `data/users.db.bak-tz` |

v2.6.0 及之后无需手动迁移，`ensure_table()` 在启动时建表补列，重启即可。

手动分步（顺序不可颠倒）：

```bash
git pull
source venv/bin/activate
pip install -r requirements.txt
sudo systemctl stop agent
python3 scripts/migrate_public_id.py     # 仅 v2.0.0 之前的老库需要
python3 scripts/migrate_timezone.py      # 仅含时间基准变更的版本需要，见上
sudo systemctl start agent
```

迁移脚本只重命名目录、不删文件；`data/` 与 `document_output/` 在 `.gitignore` 内，`git pull` 不碰用户数据。

## 2. 日志

| 文件 | 内容 |
|---|---|
| `logs/app.log` | 全量 INFO 及以上 |
| `logs/error.log` | 仅 ERROR |
| `logs/audit.log` | 审批决议、权限模式切换 |
| `logs/sandbox_audit.log` | 沙箱越权尝试与放行（网络、文件、命令） |
| `logs/archive/` | 轮转与清理前的归档 |

按天轮转，单文件上限 10MB，保留 30 天。格式 `[时间戳] [级别] [模块] [user:N] [sess:xxx] 消息`。uvicorn 内部日志已统一接入 `app.log`，不会在根目录散落 `serverN.log`。

```bash
tail -f logs/app.log
sudo journalctl -u agent -f
```

## 3. 备份与恢复

```bash
# 备份。data/ 里有 .db_secret 与 .db_web_password，备份文件按密钥对待
tar -czf agent-backup-$(date +%Y%m%d).tar.gz data/ document_output/ logs/

# 恢复：先停服务，解包到项目根，再启动
sudo systemctl stop agent
tar -xzf agent-backup-20261127.tar.gz -C /home/agent/Lightweight_agent_service
sudo systemctl start agent
```

> SQLite 开着 WAL，运行中直接 `cp` 出来的库可能不一致。要热备份用 `sqlite3 data/users.db ".backup data/users.db.bak"`，或停服打包。

## 4. 用户管理、数据库与健康检查

管理员在「用户管理」页创建用户、改密改角色、删除用户。确认服务活着：

```bash
curl -s http://127.0.0.1:17520/api/health     # 期望 {"status":"ok"}
```

### 数据库管理界面

随服务启动（sqlite-web），地址 `http://127.0.0.1:17521`，Basic Auth 用管理员账号密码。只绑回环，本地访问需 SSH 隧道：

```bash
ssh -L 17521:127.0.0.1:17521 agent@your-server-ip
# 本机浏览器打开 http://127.0.0.1:17521
```

**不要在防火墙上开放 17521**，普通用户通不过认证，仅管理员可进。

## 5. 故障排除

### 5.1 服务起不来 / 反复重启

```bash
sudo systemctl status agent --no-pager
sudo journalctl -u agent -n 50 --no-pager      # 真实报错在这里
sudo ss -tlnp | grep 17520                     # 端口是否被别的进程占着
venv/bin/python -c "import fastapi, openai"    # 依赖是否装进了 venv
```

`exit-code=3` 且不停重启，基本都是端口被手动启动的残留进程占着。按 `ss` 输出的 pid 确认后杀掉（若该进程 cgroup 里含 `agent.service`，别手动杀，直接 restart）：

```bash
sudo kill 94909
sudo systemctl restart agent && curl -s http://127.0.0.1:17520/api/health
```

要看完整堆栈就前台跑一次（**先停 systemd，否则争抢端口**），排障完必须 `start` 恢复托管：

```bash
sudo systemctl stop agent
cd /home/agent/Lightweight_agent_service && source venv/bin/activate
python server/main.py
```

### 5.2 页面能开但功能异常

```bash
sudo ufw status
sudo nginx -t && sudo systemctl status nginx
sudo systemctl status agent
tail -50 logs/error.log
```

### 5.3 模型请求失败 / 不确定当前用哪家

先看实际对话模型：

```bash
grep "对话模型:" logs/app.log | tail -3
grep "模型客户端出网" logs/app.log | tail -5
```

`对话模型` 行包含 `provider / model / base / source`。`source` 是 `session`、`user_default` 还是 `platform_default`，能直接看出为什么选中这家。

启动时的 `全局默认模型` 只用于后台任务和子 Agent，不代表当前对话。看结尾是「直连」还是「经环境代理」。国内厂商与内网端点应当直连；显示「经环境代理」说明这个域名不在直连名单里，请求走了进程启动时继承的那份代理变量。代理端口失效时，所有模型请求只报 `Connection error.`，而手动 `curl` 却是通的——curl 读的是当前 shell 的变量，服务读的是启动时那份。

清掉 `HTTP_PROXY` / `HTTPS_PROXY` 后重启即可。换用的国内厂商若不在 `agent/llm.py` 的 `_DIRECT_HOST_SUFFIXES` 里，把它加进去，否则会一直被当成境外端点（日志显示「经环境代理」）。

### 5.4 数据库与内存

```bash
sqlite3 data/users.db "PRAGMA integrity_check;"
sqlite3 data/users.db "SELECT id, username, user_type FROM users;"
free -h && top -o %MEM
```

内存吃紧可在 unit 文件加 `MemoryHigh=1G` / `MemoryMax=2G`。

### 5.5 技能跑不起来 / 依赖缺失

```bash
ls tool_sandbox/shared/                    # 为空 = deploy 第 5 步漏了，补跑 build_sandbox_venv.py
ls tool_sandbox/user_1/venv/bin/python
```

跨 Python 版本时共享 venv 与用户 venv 的小版本必须一致，否则会跳过继承、改为各自安装：

```bash
cat tool_sandbox/shared/py3.14/venv/pyvenv.cfg
cat tool_sandbox/user_1/venv/pyvenv.cfg
```

pip 超时换源，或整个重建某个用户的沙箱：

```bash
tool_sandbox/user_1/venv/bin/pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple
rm -rf tool_sandbox/1 && sudo systemctl restart agent
```

共享 venv 里没有的依赖，首次执行时通过 AST 解析 `import` 自动装进该用户自己的 venv。

若日志出现 `UnicodeEncodeError: ... surrogates not allowed`，是模型输出里带了半个 emoji（常见于截图 OCR 回填）。当前 `save_text` 会先移除孤立代理字符再写文件；旧进程需要重启后才会用新逻辑。

技能沙箱与终端 Docker 的边界见 [`docs/SANDBOX.md`](docs/SANDBOX.md)。

### 5.6 登录页天气不显示

`/api/weather/current` 先问 `api.open-meteo.com`，失败再问 `wttr.in`，都免 key。国内网络下 open-meteo 经常 TLS 超时，某个源失败会在 10 分钟内被排到后面，第一个访客可能多等一次超时。

```bash
curl -s http://127.0.0.1:17520/api/weather/current | head -c 300
```

看返回体的 `provider`（哪个源给的数据）和 `source`：`degraded` = 位置查到了但天气取不到，只显示城市；`offline` = 连定位都失败，只显示日期。内网 / 本机访问（`127.0.0.1`、`192.168.*`）不做 IP 定位，城市取 `WEATHER_FALLBACK_CITY`（默认北京），要换得同时改经纬度。

上游全都连不上时页面保持当前画面，不报错——所以「没有天气」通常不是服务挂了。


### 5.7 浏览器面板打不开 / 占内存

```bash
ps aux | grep -i 'chrome.*headless' | head
```

每个用户一个 Chrome profile。删除会话会关闭对应 page 并回收进程；空闲超过 `BROWSER_IDLE_SECONDS`（默认 1800 秒）也会回收。若 Chrome 反复启动失败：

```bash
grep "BROWSER" logs/app.log | tail -20
```

常见原因是系统没有 Chrome/Chromium，或 profile 临时目录无法写。生产机建议装 Chrome 后重启服务。

macOS 上如果弹出「找不到用于储存 “Chrome” 的钥匙串」，是临时 Chrome profile 在请求登录钥匙串；新版启动参数已加 `--use-mock-keychain` 和 `--password-store=basic`，重启后端并关闭旧 Chrome 进程后不再出现。

日志里的 `keepalive ping failed` 是 WebSocket ping 超时，不是浏览器进程崩溃。当前已关闭本机 CDP 连接的 ping，并把服务端 ping timeout 放宽到 60 秒；前端在页面可见时会自动重连，最多 5 次。若仍然频繁断线，先看 Chrome 进程是否被系统回收，再检查浏览器到 `17520` 的网络。

### 5.8 终端打不开 / Docker 不可用

```bash
grep "TERMINAL" logs/app.log | tail -20
docker info
docker images | grep omniassist-terminal
```

- `TERMINAL_SANDBOX=host`：直接跑宿主 PTY，不需要 Docker；
- `TERMINAL_SANDBOX=docker`：Docker 不可用时回退宿主，并记 warning；
- `TERMINAL_SANDBOX=require`：Docker 不可用时拒绝创建终端，不会静默降级。

Docker 内网络默认 `none`。需要联网时按 `deploy.md` 5.1 配 `bridge`、`TERMINAL_DOCKER_PROXY=1` 和出口代理防火墙。

终端多标签按 `(user_id, session_id, tab)` 隔离；删除会话会关闭全部标签。

### 5.9 出口代理与应用联网

```bash
grep "EGRESS" logs/app.log | tail -30
```

管理员可在「设置 → 应用联网」查看：

- 域名白名单；
- 按 app 域名白名单；
- 密钥作用域；
- 最近 500 条出口审计与当前配额。

浏览器/终端自动带用户令牌。`EGRESS_REQUIRE_AUTH=1` 会拒绝无令牌调用；开启前先确认截图等匿名调用已改造。

排查顺序：

1. 目标域名是否在全局白名单；
2. 请求带 `app` 时，是否在该 app 白名单；
3. `{secret:name}` 是否在该域名密钥作用域内；
4. 目标是否解析到私网/本机（会被 SSRF 校验拒绝）。

### 5.10 任务跑到最大迭代

访问范围只决定工具边界和审批，不改变迭代上限。迭代次数按 `model_configs.max_iterations` 执行；设置页没有前端上限，需要更长任务时直接调大。若模型在调试同一个问题（例如反复改 OCR 脚本），仍可能消耗到配置值后结束。

当前已在系统提示词中要求：同一问题连续 3 轮只换命令参数就停止并汇报；平台也没有内置 OCR，不能把自制模板匹配说成可用。`需要你操作` 卡只用于登录/扫码/验证码/支付/手动上传等必须用户完成的外部动作；方案二选一、安装依赖、提供文件属于普通提问，不会生成操作卡。历史消息里的同类卡片也不会再显示，正文按 Markdown 与紧凑列表排版。用户明确说「不要再调 / 不要用工具 / 直接告诉我」时，本轮会硬下发空工具集，模型只能用已有上下文回答。遇到已终止的任务，在会话里发「继续」会从已有文件继续，但不会自动恢复被重启中断的那一轮。

### 5.11 审批卡长时间不操作

审批等待 600 秒后后端自动按拒绝处理；前端卡片到点会置灰并提示「审批已过期」，可在右上角关闭并结束本轮。任务结束后再点旧卡会提示「没有正在运行的任务」，此时直接关闭卡片即可。访问范围新增只读 / 工作区内修改 / 完全权限，完全权限仅管理员可用。

### 5.12 回归测试

```bash
python3 tests/run_tests.py
python3 tests/run_tests.py --skip-chrome
```

当前全量 110 项。Docker 用例在没有 Docker 或镜像时自动跳过，不算失败。
