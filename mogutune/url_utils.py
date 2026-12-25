# Copyright (c) 2026 Milkeyyy

from urllib.parse import parse_qs, urlparse

_YOUTUBE_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com"}
_YOUTUBE_HOST_PREFIXES = ("www.", "m.", "music.")
_SOUNDCLOUD_HOST = "soundcloud.com"


def _https_hostname(url: str | None) -> str | None:
	"""HTTPS URL のホスト名を返す (スキーム・認証情報・不正値は None)"""
	if not isinstance(url, str) or not url:
		return None
	try:
		parsed = urlparse(url)
		host = (parsed.hostname or "").lower().rstrip(".")
	except ValueError:
		return None
	if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
		return None
	return host or None


def _is_youtube_host(host: str) -> bool:
	for prefix in _YOUTUBE_HOST_PREFIXES:
		host = host.removeprefix(prefix)
	return host in _YOUTUBE_HOSTS


def youtube_video_id_from_url(url: str | None) -> str | None:
	"""YouTube URL から動画IDを抽出する (YouTube 以外・不正値は None)"""
	if not isinstance(url, str) or not url:
		return None
	try:
		parsed = urlparse(url if "://" in url else f"https://{url.lstrip('/')}")
	except ValueError:
		return None
	host = (parsed.hostname or "").lower()
	for prefix in _YOUTUBE_HOST_PREFIXES:
		host = host.removeprefix(prefix)
	if host == "youtu.be":
		candidate = parsed.path.lstrip("/").split("/", 1)[0]
	elif host in {"youtube.com", "youtube-nocookie.com"}:
		if parsed.path == "/watch":
			candidate = (parse_qs(parsed.query).get("v") or [None])[0]
		elif parsed.path.startswith(("/shorts/", "/embed/", "/live/")):
			path_parts = parsed.path.split("/")[2:]
			candidate = path_parts[0] if path_parts else None
		else:
			candidate = None
	else:
		return None
	return candidate if isinstance(candidate, str) and candidate else None


def is_youtube_url(url: str | None) -> bool:
	"""HTTPS の YouTube 動画 URL かどうかを返す"""
	host = _https_hostname(url)
	if host is None or not _is_youtube_host(host):
		return False
	return youtube_video_id_from_url(url) is not None


def is_allowed_lufs_url(url: str | None) -> bool:
	"""LUFS 解析 API へ送ってよい https URL かどうかを返す (YouTube / SoundCloud のみ)"""
	host = _https_hostname(url)
	if host is None:
		return False
	if _is_youtube_host(host):
		return youtube_video_id_from_url(url) is not None
	return host == _SOUNDCLOUD_HOST or host.endswith(f".{_SOUNDCLOUD_HOST}")


if __name__ == "__main__":
	assert youtube_video_id_from_url("https://www.youtube.com/watch?v=abc123") == "abc123"  # noqa: S101
	assert youtube_video_id_from_url("https://youtu.be/abc123") == "abc123"  # noqa: S101
	assert youtube_video_id_from_url("https://youtube.com.evil.example/watch?v=abc") is None  # noqa: S101
	assert is_youtube_url("https://www.youtube.com/watch?v=abc123") is True  # noqa: S101
	assert is_youtube_url("https://youtu.be/abc123") is True  # noqa: S101
	assert is_youtube_url("http://www.youtube.com/watch?v=abc123") is False  # noqa: S101
	assert is_youtube_url("https://evil.example/?youtube.com/watch?v=abc") is False  # noqa: S101
	assert is_youtube_url("https://youtube.com.evil.example/watch?v=abc") is False  # noqa: S101
	assert is_youtube_url("javascript:alert(1)") is False  # noqa: S101
	assert is_allowed_lufs_url("https://soundcloud.com/artist/track") is True  # noqa: S101
	assert is_allowed_lufs_url("https://www.youtube.com/watch?v=abc123") is True  # noqa: S101
	assert is_allowed_lufs_url("https://www.youtube.com/playlist?list=PL123") is False  # noqa: S101
	assert is_allowed_lufs_url("https://soundcloud.com.evil.example/track") is False  # noqa: S101
	assert is_allowed_lufs_url("http://soundcloud.com/artist/track") is False  # noqa: S101
	print("url_utils self-check passed")  # noqa: T201
