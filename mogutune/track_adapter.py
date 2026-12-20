# Copyright (c) 2026 Milkeyyy

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import sonolink
from mogutune_core.models import Track as CoreTrack
from sonolink.models import Playable as SonoPlayable
from sonolink.models import Playlist as SonoPlaylist
from sonolink.models import SearchResult

from mogutune.chorus import YTMostReplayedAPI
from mogutune.client import client

logger = logging.getLogger(__name__)


def youtube_video_id_from_url(url: str | None) -> str | None:
	"""YouTube URL から動画IDを抽出する (YouTube 以外・不正値は None)"""
	if not isinstance(url, str) or not url:
		return None
	_parsed = urlparse(url if "://" in url else f"https://{url.lstrip('/')}")
	_host = (_parsed.hostname or "").lower()
	for _prefix in ("www.", "m.", "music."):
		_host = _host.removeprefix(_prefix)
	if _host == "youtu.be":
		_candidate = _parsed.path.lstrip("/").split("/", 1)[0]
	elif _host in {"youtube.com", "youtube-nocookie.com"}:
		if _parsed.path == "/watch":
			_candidate = (parse_qs(_parsed.query).get("v") or [None])[0]
		elif _parsed.path.startswith(("/shorts/", "/embed/", "/live/")):
			_path_parts = _parsed.path.split("/")[2:]
			_candidate = _path_parts[0] if _path_parts else None
		else:
			_candidate = None
	else:
		return None
	return _candidate if isinstance(_candidate, str) and _candidate else None


@dataclass
class TrackCollection:
	"""session.play が受け取る楽曲コンテナ (sonolink.Playlist 由来の曲リスト共通)"""

	tracks: list[SonoPlayable]
	name: str
	plugin_info: dict | None = None
	artwork: str | None = None
	"""プレイリスト/アルバムのジャケット画像 URL"""


def to_core_track(track: SonoPlayable) -> CoreTrack:
	"""sonolink.Playable を core.Track へ変換する"""
	_isrc = track.isrc
	# ISRC がない場合は plugin_info から探してみる
	if _isrc is None:
		_plugin_info = getattr(track.data, "plugin_info", None)
		if isinstance(_plugin_info, dict) and _plugin_info:
			_isrc = _plugin_info.get("isrc")
	return CoreTrack(
		uri=track.uri,
		title=track.title,
		author=track.author,
		source=track.source_name,
		identifier=getattr(track, "identifier", None),
		artwork_url=track.artwork,
		isrc=_isrc,
		length_ms=getattr(track, "length", None),
	)


def to_core_tracks(tracks: list[SonoPlayable]) -> list[CoreTrack]:
	"""sonolink.Playable の一覧を core.Track の一覧へ変換する"""
	return [to_core_track(t) for t in tracks]


def to_sono_track(core_track: CoreTrack, source_tracks: list[SonoPlayable]) -> SonoPlayable | None:
	"""core.Track を URI で元の sonolink.Playable へ引き戻す (見つからない場合は None)"""
	for track in source_tracks:
		if track.uri is not None and track.uri == core_track.uri:
			return track
	return None


def to_sono_tracks(core_tracks: list[CoreTrack], source_tracks: list[SonoPlayable]) -> list[SonoPlayable]:
	"""core.Track の一覧を URI で元の sonolink.Playable の一覧へ引き戻す"""
	return [t for t in (to_sono_track(c, source_tracks) for c in core_tracks) if t is not None]


def unpack_search(result: SearchResult) -> SonoPlayable | list[SonoPlayable] | SonoPlaylist | None:
	"""SearchResult を正規化する (エラー・空結果は None)"""
	if result.is_error() or result.is_empty() or result.result is None:
		return None
	return result.result


def is_youtube_music_track(track: SonoPlayable) -> bool:
	"""YouTube Music の楽曲動画 (曲名とアーティスト名が分離されているトラック) かどうかを返す"""
	if track.source_name != "youtube":
		return False
	_plugin_info = getattr(track.data, "plugin_info", None)
	if not isinstance(_plugin_info, dict):
		return False
	_video_type = _plugin_info.get("musicVideoType")
	return isinstance(_video_type, str) and _video_type != "MUSIC_VIDEO_TYPE_UGC"


_TITLE_OVERRIDES_MAX = 4096
_title_overrides: dict[str, tuple[str, str | None]] = {}


def _title_lookup_key(track: SonoPlayable) -> str | None:
	"""楽曲名上書きの参照キーを返す (YouTube は動画ID、それ以外は曲 URI)"""
	if track.source_name == "youtube":
		_identifier = getattr(track, "identifier", None)
		return _identifier if isinstance(_identifier, str) and _identifier else None
	_uri = getattr(track, "uri", None)
	return _uri if isinstance(_uri, str) and _uri else None


def title_override_for(track: SonoPlayable) -> tuple[str, str | None] | None:
	"""トラックに対応する手動上書き (曲名, アーティスト名) を返す"""
	_key = _title_lookup_key(track)
	if _key is None:
		return None
	return _title_overrides.get(_key)


async def prefetch_title_overrides(tracks: list[SonoPlayable]) -> None:
	"""楽曲名の手動上書きをバックエンドから取得してキャッシュする (失敗時は通常表示)"""
	video_ids: list[str] = []
	track_uris: list[str] = []
	keys: list[str] = []
	for track in tracks:
		_key = _title_lookup_key(track)
		if _key is None:
			continue
		keys.append(_key)
		if track.source_name == "youtube":
			video_ids.append(_key)
		else:
			track_uris.append(_key)
	video_ids = list(dict.fromkeys(video_ids))
	track_uris = list(dict.fromkeys(track_uris))
	for _key in keys:
		_title_overrides.pop(_key, None)
	if not video_ids and not track_uris:
		return
	overrides = await YTMostReplayedAPI.get_title_overrides(video_ids, track_uris)
	requested = set(video_ids) | set(track_uris)
	for _key, data in overrides.items():
		if not isinstance(_key, str) or _key not in requested or not isinstance(data, dict):
			continue
		_title = data.get("title")
		if not isinstance(_title, str) or not _title:
			continue
		_artist = data.get("artist")
		_title_overrides[_key] = (_title, _artist if isinstance(_artist, str) and _artist else None)
		while len(_title_overrides) > _TITLE_OVERRIDES_MAX:
			_title_overrides.pop(next(iter(_title_overrides)))


_RESOLVE_CACHE_MAX = 1024
_resolve_cache: dict[str, str] = {}
_resolve_inflight: dict[str, asyncio.Future[str | None]] = {}


async def resolve_youtube_url(track: SonoPlayable) -> str | None:
	"""トラックを YouTube URL に解決する (youtube ソースは uri をそのまま返す。成功結果はキャッシュし、同時解決を共有する)

	サビ検出・サビ解析状況・LUFS 解析の対象 URL 解決で共用する。
	"""
	if track.source_name == "youtube":
		return track.uri

	key = track.uri or track.isrc
	if not isinstance(key, str) or not key:
		return await _resolve_youtube_url_uncached(track)

	cached = _resolve_cache.get(key)
	if cached is not None:
		return cached

	inflight = _resolve_inflight.get(key)
	if inflight is not None:
		return await asyncio.shield(inflight)

	future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
	_resolve_inflight[key] = future
	try:
		resolved = await _resolve_youtube_url_uncached(track)
	except asyncio.CancelledError:
		if not future.done():
			future.cancel()
		raise
	except Exception as e:
		if not future.done():
			future.set_exception(e)
		raise
	else:
		if resolved is not None:
			_resolve_cache[key] = resolved
			while len(_resolve_cache) > _RESOLVE_CACHE_MAX:
				_resolve_cache.pop(next(iter(_resolve_cache)))
		if not future.done():
			future.set_result(resolved)
		return resolved
	finally:
		_resolve_inflight.pop(key, None)


def _lava_src_search_queries(isrc: str | None, title: str | None, author: str | None) -> list[tuple[str, bool]]:
	"""LavaSrc の providers (ytsearch:"%ISRC%" → ytsearch:%QUERY%) と同じ検索クエリを順に返す (クエリ, ISRC 検索か)"""
	queries: list[tuple[str, bool]] = []
	if isrc:
		queries.append((f'"{isrc.replace("-", "")}"', True))
	_text = (title or "").strip()
	if author and author != "unknown":
		_text = f"{_text} {author}".strip()
	if _text:
		queries.append((_text, False))
	return queries


async def _resolve_youtube_url_uncached(track: SonoPlayable) -> str | None:
	"""実際の YouTube 検索 (再生側 LavaSrc と同じ ISRC → タイトル検索の順)"""
	# ISRC を取得してみる (ない場合は plugin_info から探す)
	_isrc = track.isrc
	if _isrc is None:
		_plugin_info = getattr(track.data, "plugin_info", None)
		if isinstance(_plugin_info, dict) and _plugin_info:
			_isrc = _plugin_info.get("isrc")

	async def _search_first(query: str, source: sonolink.TrackSourceType) -> SonoPlayable | None:
		_search_result = unpack_search(await client.sl_client.search_track(query, source=source))
		if isinstance(_search_result, SonoPlayable):
			return _search_result
		if isinstance(_search_result, list) and _search_result:
			return _search_result[0]
		return None

	logger.info("Searching YouTube for: %s - %s (ISRC: %s)", track.author, track.title, _isrc)
	try:
		for _query, _is_isrc in _lava_src_search_queries(_isrc, track.title, track.author):
			_found = await _search_first(_query, sonolink.TrackSourceType.YOUTUBE)
			if _found is not None:
				logger.info("Found YouTube track%s: %s", "" if _is_isrc else " (Title)", _found.uri)
				return _found.uri
	except Exception:
		logger.exception("Failed to search YouTube track.")
	return None


async def resolve_youtube_video_id(track: SonoPlayable) -> str | None:
	"""トラックの YouTube 動画IDを返す (YouTube は identifier、非 YouTube は解決した URL から抽出)"""
	if track.source_name == "youtube":
		_identifier = getattr(track, "identifier", None)
		if isinstance(_identifier, str) and _identifier:
			return _identifier
	_url = await resolve_youtube_url(track)
	return youtube_video_id_from_url(_url)


if __name__ == "__main__":
	assert _lava_src_search_queries("JPSR09915082", "ヒトリノ夜", "ポルノグラフィティ") == [  # noqa: S101
		('"JPSR09915082"', True),
		("ヒトリノ夜 ポルノグラフィティ", False),
	]
	assert _lava_src_search_queries("JP-SR0-99-15082", "ヒトリノ夜", "unknown") == [  # noqa: S101
		('"JPSR09915082"', True),
		("ヒトリノ夜", False),
	]
	assert _lava_src_search_queries(None, "タイトル", None) == [("タイトル", False)]  # noqa: S101
	print("track_adapter search query self-check passed")  # noqa: T201
