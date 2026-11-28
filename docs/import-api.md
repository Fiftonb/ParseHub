# YouTube 媒体导入 API

首版只接受公开的 YouTube 单视频。接口不接收 Cookie、代理、格式、请求头或任何下载参数，只接受一个 HTTPS YouTube URL。健康检查不需要鉴权，常规导入和读取接口要求服务级导入 API key。可选的 YouTube session 管理接口使用另一枚管理令牌。

## 启动

先在本机生成仅用于这台服务和验收环境的随机 API key。以下命令写入已由 Git 和 Docker 构建上下文忽略的 `.env`，不会把密钥输出到终端，也不会把真实值放进命令行。`.env` 权限保持 `0600`：

```bash
(
  umask 077
  python3 - <<'PY'
from pathlib import Path
import secrets

with Path(".env").open("x", encoding="utf-8") as env_file:
    env_file.write(f"PARSEHUB_IMPORT_API_KEY={secrets.token_urlsafe(32)}\n")
PY
)
```

如果 `.env` 已存在，`open(..., "x")` 会拒绝写入。请按现有 secret 管理方式只添加或更新 `PARSEHUB_IMPORT_API_KEY` 一项，不要覆盖文件中的其他设置，并确认文件权限为 `0600`：

```bash
chmod 600 .env
```

本机源码运行：

```bash
set -a
. ./.env
set +a
uv sync --frozen --no-dev
PYTHONPATH=src PARSEHUB_IMPORT_STORAGE_DIR=./data/imports \
  uv run --frozen python -m parsehub.import_api
```

Docker Compose：

```bash
docker compose up --build
```

Compose 要求显式提供 `PARSEHUB_IMPORT_API_KEY`。服务启动时未设置、为空或包含空白字符会直接失败，不会以无鉴权模式运行。

本机使用 Colima 时给 Docker 命令加 `--context colima`：

```bash
docker --context colima compose up --build
```

服务只映射到宿主 `127.0.0.1:8765`。Compose 默认使用 Docker 宿主原生架构。单独验证 Linux/amd64 时显式设置：

```bash
DOCKER_DEFAULT_PLATFORM=linux/amd64 docker compose up --build
```

镜像固定使用 `python:3.12.12-slim-bookworm`、`node:24.22.3-bookworm-slim` 和仓库锁文件，并包含 `ffmpeg`、`ffprobe`。yt-dlp 明确使用 Node JS runtime，禁用远程组件下载。

## API

提交：

```bash
curl -sS http://127.0.0.1:8765/v1/imports \
  -H "Authorization: Bearer $PARSEHUB_IMPORT_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=SieRSKUSrmk"}'
```

返回 `202`：

```json
{
  "id": "a-uuid",
  "status": "queued",
  "sourceUrl": "https://www.youtube.com/watch?v=SieRSKUSrmk",
  "statusUrl": "http://127.0.0.1:8765/v1/imports/a-uuid",
  "video": null,
  "cover": null
}
```

查询：

```bash
curl -sS http://127.0.0.1:8765/v1/imports/a-uuid \
  -H "Authorization: Bearer $PARSEHUB_IMPORT_API_KEY"
```

状态为 `queued`、`downloading`、`processing`、`succeeded` 或 `failed`。成功后：

任务轮询、退避与恢复边界见 [导入任务进度约定](import-progress.md)。

```json
{
  "id": "a-uuid",
  "status": "succeeded",
  "sourceUrl": "https://www.youtube.com/watch?v=SieRSKUSrmk",
  "statusUrl": "http://127.0.0.1:8765/v1/imports/a-uuid",
  "video": {
    "url": "http://127.0.0.1:8765/v1/imports/a-uuid/video",
    "bytes": 123456789,
    "width": 1920,
    "height": 1080,
    "durationSeconds": 674.0
  },
  "cover": {
    "url": "http://127.0.0.1:8765/v1/imports/a-uuid/cover",
    "bytes": 123456,
    "width": 1280,
    "height": 720
  },
  "error": null
}
```

文件接口支持 `Range`，视频、封面、状态查询和 `HEAD` 请求也必须携带相同的 Bearer key。可免鉴权的简单健康检查为 `GET /healthz` 和 `HEAD /healthz`。

缺失、错误或重复的 `Authorization` 头统一返回：

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer realm="parsehub-import-api"
Connection: close
```

API key 只从环境变量读取，使用常量时间比较，不写入 URL、响应、日志或仓库。不要在命令行中直接粘贴真实密钥，优先使用受保护的 `.env` 或部署平台的 secret 注入。

## YouTube 登录态同步

默认不读取 Chrome、Firefox 或任何用户目录。仓库提供只接受显式 Netscape Cookie 文件的同步命令：

```bash
scripts/sync-youtube-session --help
```

命令会拒绝浏览器 profile 路径、源文件符号链接、非法 Netscape 记录和过期凭据，只保留真实的 `youtube.com` 或其子域。匿名 visitor Cookie 不足以更新已有登录文件。输出固定为 `youtube-cookies.txt`，先在内存中完成校验和筛选，再在同目录临时写入、`fsync` 并原子替换。替换开始前的失败会保留旧文件。替换成功后若目录 `fsync` 失败，命令会明确报告新文件已经安装但持久化未确认，重试是安全的。

### 本机与容器目录

首次创建专用 session 目录并导入导出文件：

```bash
scripts/sync-youtube-session \
  --source /absolute/path/youtube-cookies.txt \
  --output-dir "$HOME/.config/parsehub/youtube-session"
```

默认目录权限为 `0700`，文件权限为 `0600`。Compose 只挂载这个专用子目录，不暴露其父目录。

Linux 上容器进程以 UID `10001` 运行。使用专用只读组时，先创建组并把运行同步命令的账号加入该组，重新登录后取得数字 GID：

```bash
sudo groupadd --system parsehub-youtube-session
sudo usermod -aG parsehub-youtube-session <deploy-user>
getent group parsehub-youtube-session
```

然后让命令输出组可读模式：

```bash
scripts/sync-youtube-session \
  --source /absolute/path/youtube-cookies.txt \
  --output-dir /srv/parsehub-youtube-session \
  --group-gid <numeric-gid>
```

组模式使用目录 `0750`、文件 `0640`，用户仍是所有者。Compose 的 `PARSEHUB_YOUTUBE_SESSION_GID` 必须设为同一个数字 GID。macOS Colima 可用当前用户主组：

```bash
scripts/sync-youtube-session \
  --source /absolute/path/youtube-cookies.txt \
  --output-dir "$HOME/.config/parsehub/youtube-session" \
  --group-gid "$(id -g)"
```

Compose 读取两个宿主环境变量：

| 变量 | 用途 |
|---|---|
| `PARSEHUB_YOUTUBE_SESSION_DIR` | 必填，专用 session 目录的绝对路径 |
| `PARSEHUB_YOUTUBE_SESSION_GID` | 可选，数字 GID，默认 `10001` |

在已有受保护 `.env` 中只追加这两项，不覆盖其他配置：

```dotenv
PARSEHUB_YOUTUBE_SESSION_DIR=/absolute/path/parsehub-youtube-session
PARSEHUB_YOUTUBE_SESSION_GID=<numeric-gid>
```

使用目录挂载的 Compose：

```bash
docker compose -f compose.yaml -f compose.cookies.yaml up --build
```

容器内的当前文件路径为 `/run/parsehub/youtube-cookies.txt`。挂载和目标目录均为只读。验证运行容器里的 UID `10001` 可以读取：

```bash
docker compose -f compose.yaml -f compose.cookies.yaml exec --user 10001 \
  import-api test -r /run/parsehub/youtube-cookies.txt
```

挂载的是目录而不是单文件。运行中的同一容器里，新导入任务会在开始时读取并复制当前 `youtube-cookies.txt`，已有任务继续使用自己的 `/tmp` 私有副本；更新登录态不需要重启容器，也不会影响已经运行的任务。若原子替换后遇到容器挂载层短暂的不可见窗口，服务只对已配置 Cookie 路径的 `ENOENT` 做最多约 1.25 秒的有界退避重试，其他读取错误立即失败。服务只保留 `youtube.com` 域 Cookie，私有副本目录为 `0700`、文件为 `0600`，任务结束后删除。

### HTTPS 管理令牌更新

日常远程更新可使用独立的 HTTPS 管理接口。该接口只在显式配置管理令牌和专用可写 session 目录后启用。管理令牌与普通导入 API key 必须不同，普通导入 key 不能调用写入接口。

在受保护的 `.env` 中生成独立管理令牌，不覆盖已有变量：

```bash
(
  umask 077
  python3 - <<'PY'
from pathlib import Path
import secrets

path = Path(".env")
contents = path.read_text(encoding="utf-8")
name = "PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN"
if any(line.startswith(f"{name}=") for line in contents.splitlines()):
    raise SystemExit(f"{name} already exists; refusing to append a duplicate")

with path.open("a", encoding="utf-8") as env_file:
    if contents and not contents.endswith("\n"):
        env_file.write("\n")
    env_file.write(
        f"{name}="
        f"{secrets.token_urlsafe(32)}\n"
    )
PY
)
chmod 600 .env
```

片段在变量已存在时直接失败，不会覆盖已有 secret 或追加重复行。

服务端使用专用命名卷启动。命名卷由镜像内 UID `10001` 初始化为私有目录，不要求宿主 session 目录权限：

```bash
docker compose \
  -f compose.yaml \
  -f compose.session-management.yaml \
  up --build
```

`compose.session-management.yaml` 要求
`PARSEHUB_IMPORT_YOUTUBE_SESSION_MANAGEMENT_TOKEN`，并把导入读取路径和原子替换目标固定为卷内的
`/run/parsehub/session/youtube-cookies.txt`。它与只读的 `compose.cookies.yaml` 分开，不会修改已有 SSH 更新部署。

新命名卷初始为空。应先启动服务并完成第一次管理接口上传，再放行导入流量；在第一次上传成功前，配置中的 session 文件尚不存在，导入会返回 `cookie_file_invalid`，包括不需要登录的公开视频。

客户端只向固定路径 `PUT /v1/youtube-session` 提交经过本地校验和 YouTube 过滤的显式导出文件。API 根地址必须是不含凭据和路径的 HTTPS origin，可使用标准端口或显式的有效自定义端口。管理令牌只从环境变量读取，不进入 argv、URL 或输出：

```bash
export PARSEHUB_YOUTUBE_SESSION_API_URL=https://hub.keykey.best
export PARSEHUB_YOUTUBE_SESSION_API_TOKEN='<management-token>'

scripts/sync-youtube-session \
  --source /absolute/path/youtube-only-cookies.txt
```

客户端拒绝 HTTP、带凭据的 URL 和重定向，因此令牌与 Cookie 只会发往显式配置的 HTTPS origin。服务端再次执行完整 Netscape 格式、登录态、过期时间和 YouTube 域校验，要求准确的 `Content-Length`，在内存中完成过滤后于专用目录临时写入、`fsync`、原子替换并同步目录。无效、匿名、过期或截断的请求在替换前失败并保留旧文件。

成功响应为 `204 No Content`，不返回 Cookie、摘要、路径或 session 状态。接口不接受 `GET` 或 `HEAD`，因此不能通过 API 读回 Cookie。若替换后的目录同步或连接回执丢失，服务返回不可确认结果，客户端可安全重试同一文件。运行中的导入任务继续使用自己的私有快照，后续任务读取新文件，无需重启容器。

### SSH 更新

显式选择 SSH 目标：

```bash
scripts/sync-youtube-session \
  --source /absolute/path/youtube-cookies.txt \
  --ssh-target deploy@example.invalid \
  --remote-dir /srv/parsehub-youtube-session \
  --group-gid <numeric-gid>
```

SSH 始终启用 `BatchMode=yes` 和 `StrictHostKeyChecking=yes`。省略 `--ssh-known-hosts` 时使用 OpenSSH 已配置的受信 known_hosts。需要指定文件时可显式传入：

```bash
scripts/sync-youtube-session \
  --source /absolute/path/youtube-cookies.txt \
  --ssh-target deploy@example.invalid \
  --ssh-known-hosts /absolute/path/known_hosts \
  --remote-dir /srv/parsehub-youtube-session
```

Cookie 内容只通过 SSH stdin 传输，不进入 argv 或日志。远端校验完整长度和 SHA-256 后才在同目录原子替换。截断、远端格式校验或权限检查在替换前失败时保留旧文件。替换后的目录同步失败或 SSH 回执丢失时，命令会通过第二次受信 SSH 连接读取目标 SHA-256 进行复核：摘要一致时报告已安装并给出告警，无法复核时明确报告结果未知，绝不会错误声称旧文件仍然存在。远端目录必须预先存在并由 SSH 用户拥有。

### 常用环境缺省

配置以下环境变量后，日常只需运行 `scripts/sync-youtube-session`：

| 变量 | 用途 |
|---|---|
| `PARSEHUB_YOUTUBE_SESSION_SOURCE` | 显式 Netscape 导出文件 |
| `PARSEHUB_YOUTUBE_SESSION_DIR` | 本机目标目录 |
| `PARSEHUB_YOUTUBE_SESSION_GID` | 可选只读组 GID |
| `PARSEHUB_YOUTUBE_SSH_TARGET` | SSH `host` 或 `user@host` |
| `PARSEHUB_YOUTUBE_SSH_KNOWN_HOSTS` | 可选显式 known_hosts |
| `PARSEHUB_YOUTUBE_REMOTE_DIR` | SSH 模式远端目录 |
| `PARSEHUB_YOUTUBE_SESSION_API_URL` | HTTPS 管理接口的可信 origin |
| `PARSEHUB_YOUTUBE_SESSION_API_TOKEN` | 独立 HTTPS 管理令牌，只从环境读取 |

本机目录、SSH 目标和 HTTPS API 三选一。
脚本不会自动加载 `.env`。请通过受保护的 shell profile、进程管理器或一次性启动包装把上述变量导出到命令环境。

### 从单文件挂载迁移

旧部署若使用单个 `PARSEHUB_YOUTUBE_COOKIES_FILE` 文件挂载，先把现有文件安全导入专用目录，再更新环境变量：

```bash
scripts/sync-youtube-session \
  --source /absolute/path/current-youtube-cookies.txt \
  --output-dir /srv/parsehub-youtube-session \
  --group-gid <numeric-gid>
```

然后从宿主 `.env` 移除旧的 `PARSEHUB_YOUTUBE_COOKIES_FILE` 单文件挂载变量，追加 `PARSEHUB_YOUTUBE_SESSION_DIR` 和 `PARSEHUB_YOUTUBE_SESSION_GID`，重新应用 `compose.cookies.yaml`。容器内部的 `PARSEHUB_IMPORT_YOUTUBE_COOKIES_FILE` 由 Compose 设置，不需要人工覆盖。

生产不会自动同步浏览器登录态。运维确认允许导出的会话文件需要通过受保护本地路径、部署 secret 或受信 SSH 显式传递。该文件可能随会话轮换或过期，失效后重新导出并执行同一条同步命令。仓库内工具不会访问 Chrome 配置。

## 下载与存储约束

- 格式选择最高不超过 1080p，并强制检查最终文件包含视频流与音轨。
- 封面来自 yt-dlp 下载的真实 YouTube 缩略图，不使用生成图。
- 宽高、时长和音轨使用下载后的 `ffprobe` 实测。
- 默认单任务最长 1800 秒，单文件最大 2 GiB，并发 1，排队总数 8。
- 默认总存储预留上限 32 GiB，按每个活动任务最多一个视频加一个封面预留；空间不足时新任务返回 `507 storage_full`。
- 默认保留成功和失败记录 7 天，最多 100 个任务。
- 服务重启后，成功任务及文件继续可查；未完成任务标记为 `failed`，错误码 `import_interrupted`。

可用环境变量：

| 变量 | 默认值 |
|---|---:|
| `PARSEHUB_IMPORT_BIND` | `127.0.0.1` |
| `PARSEHUB_IMPORT_PORT` | `8765` |
| `PARSEHUB_IMPORT_PUBLIC_BASE_URL` | `http://127.0.0.1:8765` |
| `PARSEHUB_IMPORT_STORAGE_DIR` | `./data/imports` |
| `PARSEHUB_IMPORT_MAX_CONCURRENCY` | `1` |
| `PARSEHUB_IMPORT_QUEUE_CAPACITY` | `8` |
| `PARSEHUB_IMPORT_JOB_TIMEOUT_SECONDS` | `1800` |
| `PARSEHUB_IMPORT_MAX_FILE_BYTES` | `2147483648` |
| `PARSEHUB_IMPORT_MAX_STORAGE_BYTES` | `34359738368` |
| `PARSEHUB_IMPORT_RETENTION_SECONDS` | `604800` |
| `PARSEHUB_IMPORT_MAX_JOBS` | `100` |
| `PARSEHUB_IMPORT_YOUTUBE_COOKIES_FILE` | 未设置 |

## 离线测试

```bash
uv run --frozen pytest test/test_import_api.py
uv run --frozen ruff check src/parsehub/import_api test/test_import_api.py
uv run --frozen mypy src/parsehub/import_api
```
