import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_WATCH_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"})
_SHORT_HOST = "youtu.be"


class InvalidYoutubeUrl(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class YoutubeSource:
    video_id: str
    canonical_url: str


def normalize_youtube_url(value: str) -> YoutubeSource:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise InvalidYoutubeUrl("url 必须是长度不超过 2048 的字符串")

    try:
        parsed = urlparse(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise InvalidYoutubeUrl("url 不是有效链接") from exc

    if parsed.scheme != "https":
        raise InvalidYoutubeUrl("仅允许 HTTPS YouTube 链接")
    if parsed.username or parsed.password:
        raise InvalidYoutubeUrl("YouTube 链接不能包含用户信息")
    if port not in (None, 443):
        raise InvalidYoutubeUrl("YouTube 链接不能指定非默认端口")

    host = (parsed.hostname or "").lower()
    video_id = _extract_video_id(parsed.path, parsed.query, host)
    if not YOUTUBE_ID.fullmatch(video_id):
        raise InvalidYoutubeUrl("YouTube 视频 ID 无效")

    return YoutubeSource(
        video_id=video_id,
        canonical_url=f"https://www.youtube.com/watch?v={video_id}",
    )


def _extract_video_id(path: str, query: str, host: str) -> str:
    if host in _WATCH_HOSTS:
        if path in {"", "/"}:
            raise InvalidYoutubeUrl("缺少 YouTube 视频 ID")
        if path == "/watch":
            values = parse_qs(query, keep_blank_values=True).get("v", [])
            if len(values) != 1:
                raise InvalidYoutubeUrl("YouTube watch 链接必须且只能包含一个 v 参数")
            return values[0]
        if path.startswith("/shorts/"):
            parts = [part for part in path.split("/") if part]
            if len(parts) == 2:
                return parts[1]
        raise InvalidYoutubeUrl("仅支持 YouTube 单视频 watch 或 shorts 链接")

    if host == _SHORT_HOST:
        parts = [part for part in path.split("/") if part]
        if len(parts) == 1:
            return parts[0]
        raise InvalidYoutubeUrl("仅支持 youtu.be 单视频链接")

    raise InvalidYoutubeUrl("仅支持公开的 YouTube 单视频链接")


__all__ = ["InvalidYoutubeUrl", "YoutubeSource", "normalize_youtube_url"]
