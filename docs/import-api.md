# YouTube 媒体导入 API

首版只接受公开的 YouTube 单视频。接口不接收 Cookie、代理、格式、请求头或任何下载参数，只接受一个 HTTPS YouTube URL。除健康检查外，所有接口都要求同一个服务级 API key。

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

## 可选 YouTube 登录态

默认不读取 Chrome、Firefox 或任何用户目录。运维可提供一个 Netscape Cookie 文件，服务只保留 `youtube.com` 域 Cookie，复制到容器 `/tmp` tmpfs 内的 `0700` 私有临时目录，Cookie 文件权限为 `0600`，并在元数据与下载结束后删除。

```bash
PARSEHUB_YOUTUBE_COOKIES_FILE=/absolute/path/youtube.cookies.txt \
  docker compose -f compose.yaml -f compose.cookies.yaml up --build
```

挂载在容器内为只读，宿主机文件及必要父目录需可由容器 UID `10001` 读取。Cookie 内容不会出现在 API 响应中。需要登录、年龄验证或反机器人验证时，任务以 `login_required` 失败。

生产部署不会自动同步浏览器登录态。可把运维确认允许导出的 Netscape Cookie 文件放入受保护的部署 secret 或只读挂载，再由运行环境定期更换。该文件可能随会话轮换或过期，失效后需要重新导入并更新 secret。容器不会修改挂载源文件，也不会自动访问 Chrome 配置。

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
