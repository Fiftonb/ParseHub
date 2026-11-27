# 导入任务进度约定

`POST /v1/imports` 的 `202` 响应和认证的 `GET /v1/imports/{id}` 响应都会包含只读的 `progress` 对象。原有 `status`、`sourceUrl`、`statusUrl`、`video`、`cover`、`error` 和时间字段保持不变。

## 响应形状

```json
{
  "progress": {
    "stage": "downloading",
    "downloadedBytes": 15728640,
    "totalBytes": null,
    "percent": null,
    "streams": [
      {
        "index": 0,
        "downloadedBytes": 12582912,
        "totalBytes": 26214400,
        "percent": 48.0
      },
      {
        "index": 1,
        "downloadedBytes": 3145728,
        "totalBytes": null,
        "percent": null
      }
    ]
  }
}
```

`stage` 的可能值：

| `stage` | 含义 |
|---|---|
| `queued` | 任务已接受，尚未开始元数据读取 |
| `metadata` | 正在通过 yt-dlp 读取并校验元数据 |
| `downloading` | 正在传输 yt-dlp 媒体流 |
| `processing` | yt-dlp 进程已退出，正在验证、探测或保存媒体 |
| `done` | 导入成功，最终视频文件已持久化 |
| `failed` | 导入失败，`error` 给出稳定错误码和公开消息 |

`status` 仍是兼容旧客户端的任务状态。元数据读取、下载和后续处理期间，`status` 可以是 `downloading`，具体子阶段以 `progress.stage` 为准。成功和失败分别同时表现为 `status: "succeeded"` / `progress.stage: "done"` 与 `status: "failed"` / `progress.stage: "failed"`。

## 字节与百分比

- `downloadedBytes` 是已观测到的媒体传输字节总和。同一流发生重试或进度回退时，已发布值不会下降。
- 每个流的 `totalBytes` 只使用 yt-dlp 明确报告的 `total_bytes`。估算值、未知值或无效值都返回 `null`。
- 每个流的 `percent` 在明确总量可用时计算；流明确结束后为 `100`，否则可能为 `null`。
- 多流下载期间，顶层 `totalBytes` 和 `percent` 保持 `null`，直到所有预期流都有明确总量。
- `+` 格式选择器可能回退成单个复用音视频流。下载器成功退出后，即使只观测到一个流，也会基于所有实际观测流发布聚合总量与 `100%`。
- 不提供 ETA、速度和虚构百分比。客户端应把 `null` 显示为未知，而不是零。
- 下载字节只描述传输阶段。ffmpeg 合并发生在 yt-dlp 子进程内，此时 `stage` 仍可能是 `downloading` 且字节已经达到 `100%`。yt-dlp 成功退出后才进入 `processing`。

`streams[].index` 按本次导入中首次观测顺序从 `0` 递增。该数组最多保留 16 个流。响应不包含 yt-dlp 格式 ID、文件名、标题、URL、Cookie、请求头或本地路径。

## 持久化与轮询

进度写入现有任务清单，因此服务重启后成功任务和已完成进度仍可读取。旧版清单没有 `progress` 时仍可读取，并根据原有 `status` 推导兼容进度：`queued`、`metadata`、`processing`、`done` 或 `failed`。

任务完成后仍保留最后观测到的传输字节与明确总量。最终媒体文件大小只通过现有的 `video.bytes` 暴露，不覆盖传输计数。旧版任务如果从未记录传输计数，`done` 阶段继续保持 `downloadedBytes`、`totalBytes` 和 `percent` 为 `null`。

高频字节更新最多约每 `250ms` 写入一次。新流出现、流结束、阶段切换和最终结果会立即写入。`GET` 响应仍设置 `Cache-Control: no-store`，建议客户端在前序请求完成后再轮询，并根据阶段变化使用有上限的退避。

失败响应保留最后一次可靠的传输值，同时把 `progress.stage` 改为 `failed`。失败原因只通过现有公开 `error` 字段返回。
