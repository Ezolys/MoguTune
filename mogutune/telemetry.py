# Copyright (c) 2026 Milkeyyy

"""ダッシュボード向けのテレメトリ (コマンド実行・内部エラー・稼働状況・サーバー一覧・クイズ履歴) の記録"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import logging
import re
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import uuid_utils as uuid
from mogutune_core.db import DBManager
from pymongo import UpdateOne

from mogutune.storage import storage

if TYPE_CHECKING:
	from collections.abc import Iterable
	from urllib.parse import ParseResult

	import pymongo.asynchronous.collection
	from mogutune_core.models import Track as CoreTrack

logger = logging.getLogger(__name__)

SECONDS_PER_DAY = 60 * 60 * 24
COMMAND_LOG_TTL_DAYS = 90
"""コマンド実行ログを保持する日数"""
ERROR_LOG_TTL_DAYS = 180
"""内部エラーを保持する日数"""
BOT_STATUS_ID = "current"
"""稼働状況ドキュメントのID"""

# repr に含まれるメモリアドレスを除去して同一エラーを同じハッシュに寄せる
_ADDRESS_PATTERN = re.compile(r"0x[0-9a-fA-F]+")


def utcnow() -> datetime.datetime:
	"""現在時刻 (UTC, tz-aware) を返す"""
	return datetime.datetime.now(tz=datetime.UTC)


def _collection(name: str) -> pymongo.asynchronous.collection.AsyncCollection:
	"""テレメトリ用コレクションを取得する"""
	return DBManager.db.get_collection(name)


def _traceback_hash(traceback_text: str) -> str:
	"""トレースバックを正規化したハッシュを返す (同一エラーの集計用)"""
	normalized = _ADDRESS_PATTERN.sub("0xADDR", traceback_text)
	return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()


def new_quiz_id() -> str:
	"""クイズ記録を紐付けるIDを生成する"""
	return str(uuid.uuid7())


def _normalized_host(url: str) -> str | None:
	"""URL を正規化済みホスト名へ変換する (URL でない・不正な場合は None)"""
	try:
		parsed = urlparse(url)
		host = (parsed.hostname or "").lower()
	except ValueError:
		return None
	for _prefix in ("www.", "m.", "music."):
		host = host.removeprefix(_prefix)
	if parsed.scheme not in {"http", "https"} or not host:
		return None
	return host


def _host_is(host: str, domain: str) -> bool:
	"""ホストがドメインそのものかそのサブドメインかを判定する (evilspotify.com 等の見た目だけのドメインを弾く)"""
	return host == domain or host.endswith(f".{domain}")


def playlist_source(query: str) -> str:
	"""プレイリスト URL の配信元名を返す (URL でない検索クエリは "search")"""
	host = _normalized_host(query.strip())
	if host is None:
		return "search"
	if _host_is(host, "spotify.com"):
		return "spotify"
	if host in {"youtube.com", "youtu.be", "youtube-nocookie.com"}:
		return "youtube"
	if _host_is(host, "soundcloud.com"):
		return "soundcloud"
	return host


def _spotify_playlist_key(host: str, parsed: ParseResult) -> str | None:
	"""Spotify のプレイリスト/アルバム URL から正規化キーを返す"""
	if not _host_is(host, "spotify.com"):
		return None
	parts = [part for part in parsed.path.split("/") if part]
	if len(parts) >= 2 and parts[-2] in {"playlist", "album"}:  # noqa: PLR2004
		return f"spotify:{parts[-2]}:{parts[-1]}"
	return None


def _youtube_playlist_key(host: str, parsed: ParseResult, params: dict[str, list[str]]) -> str | None:
	"""YouTube のプレイリスト/動画 URL から正規化キーを返す"""
	if host not in {"youtube.com", "youtu.be", "youtube-nocookie.com"}:
		return None
	playlist_id = (params.get("list") or [None])[0]
	if isinstance(playlist_id, str) and playlist_id:
		return f"youtube:playlist:{playlist_id}"
	if host == "youtu.be":
		video_id = parsed.path.lstrip("/").split("/", 1)[0]
		return f"youtube:video:{video_id}" if video_id else None
	if parsed.path == "/watch":
		video_id = (params.get("v") or [None])[0]
		if isinstance(video_id, str) and video_id:
			return f"youtube:video:{video_id}"
	return None


def playlist_key(query: str) -> str:
	"""プレイリスト・アルバムを同一視するための正規化キーを返す"""
	stripped = query.strip()
	fallback = " ".join(stripped.split()).casefold()
	try:
		parsed = urlparse(stripped)
		params = parse_qs(parsed.query, keep_blank_values=True)
	except ValueError:
		return fallback
	host = _normalized_host(stripped)
	if host is None:
		return fallback
	special = _spotify_playlist_key(host, parsed) or _youtube_playlist_key(host, parsed, params)
	if special is not None:
		return special
	filtered = sorted((key, value) for key, values in params.items() if key != "si" and not key.startswith("utm_") for value in values)
	return urlunparse((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/") or "/", "", urlencode(filtered), ""))


def track_key(*, isrc: str | None, source: str, uri: str | None, identifier: str | None) -> str:
	"""楽曲を同一視するための正規化キーを返す (ISRC → YouTube 動画ID → URI の優先順)"""
	if isrc is not None and isrc.strip():
		return f"isrc:{isrc.strip().upper()}"
	if source == "youtube" and identifier:
		return f"youtube:{identifier}"
	if uri:
		return f"uri:{uri}"
	if identifier:
		return f"{source}:{identifier}"
	return f"{source}:{uri or ''}"


@dataclasses.dataclass(frozen=True)
class PlaylistSnapshot:
	"""クイズに使われたプレイリスト/アルバムの情報"""

	key: str
	"""同一視用の正規化キー"""
	name: str
	"""プレイリスト/アルバム名"""
	kind: str
	"""種類 ("album" | "playlist")"""
	source: str | None
	"""配信元 (spotify / youtube / soundcloud / search など)"""
	track_total: int
	"""元の収録曲数"""


@dataclasses.dataclass(frozen=True)
class TrackSnapshot:
	"""問題で出題した楽曲のメタデータ"""

	key: str
	"""同一視用の正規化キー"""
	title: str
	author: str
	source: str
	uri: str | None = None
	identifier: str | None = None
	isrc: str | None = None

	@classmethod
	def from_core_track(cls, track: CoreTrack) -> TrackSnapshot:
		"""core.Track からスナップショットを生成する"""
		return cls(
			key=track_key(isrc=track.isrc, source=track.source, uri=track.uri, identifier=track.identifier),
			title=track.title,
			author=track.author,
			source=track.source,
			uri=track.uri,
			identifier=track.identifier,
			isrc=track.isrc,
		)


@dataclasses.dataclass(frozen=True)
class WrongAttempt:
	"""1回の誤答 (誤選択または解答画面タイムアウト)"""

	user_id: int
	reason: str
	"""誤答の種類 ("wrong_answer" | "answer_timeout")"""
	at: datetime.datetime


@dataclasses.dataclass
class QuestionRecord:
	"""クイズ1問分の記録"""

	guild_id: int
	channel_id: int
	question_number: int
	track: TrackSnapshot
	started_at: datetime.datetime
	participant_ids: list[int]
	outcome: str = "unfinished"
	"""結果 (correct / skipped / timed_out / playback_error / unfinished)"""
	resolved_at: datetime.datetime | None = None
	correct_user_id: int | None = None
	wrong_attempts: list[WrongAttempt] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class CommandRecord:
	"""コマンド実行ログの1件"""

	command: str
	ok: bool = True
	guild_id: int | None = None
	guild_name: str | None = None
	channel_id: int | None = None
	user_id: int | None = None
	options: list[str] = dataclasses.field(default_factory=list)
	error_type: str | None = None
	error_code: str | None = None


@dataclasses.dataclass
class ErrorRecord:
	"""内部エラーの1件"""

	source: str = ""
	description: str = ""
	traceback_text: str = ""
	guild_id: int | None = None
	user_id: int | None = None
	command: str | None = None


@dataclasses.dataclass
class QuizHistory:
	"""クイズ1回分の履歴"""

	guild_id: int
	query: str
	question_total: int
	completed_questions: int
	participants: list[int]
	correct_counts: dict[int, int]
	ended_at: datetime.datetime
	guild_name: str | None = None
	channel_id: int | None = None
	voice_channel_name: str | None = None
	owner_id: int | None = None
	started_at: datetime.datetime | None = None
	quiz_id: str = ""
	playlist: PlaylistSnapshot | None = None


@dataclasses.dataclass(frozen=True)
class GuildInfo:
	"""ダッシュボード表示用のサーバー情報"""

	id: int
	name: str
	member_count: int
	icon_url: str | None = None
	joined_at: datetime.datetime | None = None


async def ensure_indexes() -> None:
	"""テレメトリ用コレクションのインデックスを作成する (失敗しても起動処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		col_commands = _collection("command_logs")
		await col_commands.create_index("created_at", expireAfterSeconds=COMMAND_LOG_TTL_DAYS * SECONDS_PER_DAY)
		await col_commands.create_index([("guild_id", 1), ("created_at", -1)])
		await col_commands.create_index([("command", 1), ("created_at", -1)])

		col_errors = _collection("internal_errors")
		await col_errors.create_index("created_at", expireAfterSeconds=ERROR_LOG_TTL_DAYS * SECONDS_PER_DAY)
		await col_errors.create_index([("traceback_hash", 1), ("created_at", -1)])
		await col_errors.create_index([("source", 1), ("created_at", -1)])

		await _collection("quiz_history").create_index([("guild_id", 1), ("ended_at", -1)])
		await _collection("quiz_history").create_index("playlist.key")

		col_questions = _collection("quiz_questions")
		await col_questions.create_index("quiz_id")
		await col_questions.create_index([("guild_id", 1), ("started_at", -1)])
		await col_questions.create_index([("track.key", 1), ("started_at", -1)])
		await col_questions.create_index("track.author")
		await col_questions.create_index([("correct_user_id", 1), ("started_at", -1)])
		await col_questions.create_index([("wrong_attempts.user_id", 1), ("started_at", -1)])
	except Exception:
		logger.exception("テレメトリのインデックス作成に失敗")


async def record_command(record: CommandRecord) -> None:
	"""コマンド実行ログを記録する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		await _collection("command_logs").insert_one(
			{
				"command": record.command,
				"ok": record.ok,
				"guild_id": record.guild_id,
				"guild_name": record.guild_name,
				"channel_id": record.channel_id,
				"user_id": record.user_id,
				"options": record.options,
				"error_type": record.error_type,
				"error_code": record.error_code,
				"created_at": utcnow(),
			}
		)
	except Exception:
		logger.exception("コマンド実行ログの記録に失敗")


async def record_error(error_code: str, record: ErrorRecord) -> None:
	"""内部エラーを記録する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		await _collection("internal_errors").insert_one(
			{
				"_id": error_code,
				"source": record.source,
				"description": record.description,
				"traceback": record.traceback_text,
				"traceback_hash": _traceback_hash(record.traceback_text),
				"guild_id": record.guild_id,
				"user_id": record.user_id,
				"command": record.command,
				"created_at": utcnow(),
			}
		)
	except Exception:
		logger.exception("内部エラーの記録に失敗")


async def update_bot_status(status: dict) -> None:
	"""稼働状況のスナップショットを保存する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		now = utcnow()
		await _collection("bot_status").update_one(
			{"_id": BOT_STATUS_ID},
			{"$set": {**status, "updated_at": now}, "$setOnInsert": {"created_at": now}},
			upsert=True,
		)
	except Exception:
		logger.exception("稼働状況の記録に失敗")


def _guild_update(info: GuildInfo, now: datetime.datetime) -> UpdateOne:
	"""サーバー情報の upsert 操作を生成する"""
	return UpdateOne({"_id": info.id}, _guild_set(info, now), upsert=True)


def _guild_set(info: GuildInfo, now: datetime.datetime) -> dict:
	"""サーバー情報の $set / $setOnInsert を生成する"""
	return {
		"$set": {
			"name": info.name,
			"member_count": info.member_count,
			"icon_url": info.icon_url,
			"updated_at": now,
		},
		"$setOnInsert": {"joined_at": info.joined_at or now},
	}


async def sync_guilds(guilds: Iterable[GuildInfo]) -> None:
	"""サーバー一覧を同期する (渡された一覧に無いサーバーは削除する。失敗しても起動処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		infos = list(guilds)
		now = utcnow()
		if infos:
			await _collection("guilds").bulk_write([_guild_update(info, now) for info in infos], ordered=False)
		await _collection("guilds").delete_many({"_id": {"$nin": [info.id for info in infos]}})
	except Exception:
		logger.exception("サーバー一覧の同期に失敗")


async def upsert_guild(info: GuildInfo) -> None:
	"""サーバー1件を追加・更新する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		await _collection("guilds").update_one({"_id": info.id}, _guild_set(info, utcnow()), upsert=True)
	except Exception:
		logger.exception("サーバー情報の更新に失敗")


async def remove_guild(guild_id: int) -> None:
	"""サーバー1件を削除する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		await _collection("guilds").delete_one({"_id": guild_id})
	except Exception:
		logger.exception("サーバー情報の削除に失敗")


async def record_quiz_history(history: QuizHistory) -> None:
	"""クイズ履歴を記録する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled:
		return
	try:
		playlist = (
			None
			if history.playlist is None
			else {
				"key": history.playlist.key,
				"name": history.playlist.name,
				"kind": history.playlist.kind,
				"source": history.playlist.source,
				"track_total": history.playlist.track_total,
			}
		)
		await _collection("quiz_history").insert_one(
			{
				"quiz_id": history.quiz_id,
				"guild_id": history.guild_id,
				"guild_name": history.guild_name,
				"channel_id": history.channel_id,
				"voice_channel_name": history.voice_channel_name,
				"owner_id": history.owner_id,
				"query": history.query,
				"playlist": playlist,
				"question_total": history.question_total,
				"completed_questions": history.completed_questions,
				"participants": history.participants,
				"correct_counts": {str(user_id): count for user_id, count in history.correct_counts.items()},
				"started_at": history.started_at,
				"ended_at": history.ended_at,
			}
		)
	except Exception:
		logger.exception("クイズ履歴の記録に失敗")


async def record_quiz_questions(quiz_id: str, records: list[QuestionRecord]) -> None:
	"""問題ごとの記録を保存する (失敗しても呼び出し元の処理は継続させる)"""
	if not storage.telemetry_enabled or not records:
		return
	try:
		docs = [
			{
				"quiz_id": quiz_id,
				"guild_id": record.guild_id,
				"channel_id": record.channel_id,
				"question_number": record.question_number,
				"started_at": record.started_at,
				"resolved_at": record.resolved_at,
				"outcome": record.outcome,
				"correct_user_id": record.correct_user_id,
				"wrong_attempts": [
					{"user_id": attempt.user_id, "reason": attempt.reason, "at": attempt.at} for attempt in record.wrong_attempts
				],
				"participant_ids": record.participant_ids,
				"track": {
					"key": record.track.key,
					"title": record.track.title,
					"author": record.track.author,
					"source": record.track.source,
					"uri": record.track.uri,
					"identifier": record.track.identifier,
					"isrc": record.track.isrc,
				},
			}
			for record in records
		]
		await _collection("quiz_questions").insert_many(docs)
	except Exception:
		logger.exception("問題記録の保存に失敗")


if __name__ == "__main__":
	# 純粋ロジックの自己チェック
	assert playlist_key("https://open.spotify.com/playlist/ABC?si=xyz") == "spotify:playlist:ABC"  # noqa: S101
	assert playlist_key("https://open.spotify.com/intl-ja/album/DEF?si=1") == "spotify:album:DEF"  # noqa: S101
	assert playlist_key("https://www.youtube.com/watch?v=vid&list=PL1&si=x") == "youtube:playlist:PL1"  # noqa: S101
	assert playlist_key("https://music.youtube.com/playlist?list=PL2&si=x") == "youtube:playlist:PL2"  # noqa: S101
	assert playlist_key("https://youtu.be/vid?si=x") == "youtube:video:vid"  # noqa: S101
	assert playlist_key("  My  Playlist ") == "my playlist"  # noqa: S101
	assert playlist_source("https://open.spotify.com/playlist/ABC") == "spotify"  # noqa: S101
	assert playlist_source("https://music.youtube.com/playlist?list=PL") == "youtube"  # noqa: S101
	assert playlist_source("https://soundcloud.com/a/sets/b") == "soundcloud"  # noqa: S101
	assert playlist_source("https://evilspotify.com/playlist/ABC") == "evilspotify.com"  # noqa: S101
	assert playlist_source("https://open.evilspotify.com/a") == "open.evilspotify.com"  # noqa: S101
	assert playlist_source("https://open.spotify.com.evil.net/playlist/ABC") == "open.spotify.com.evil.net"  # noqa: S101
	assert _spotify_playlist_key("open.evilspotify.com", urlparse("https://open.evilspotify.com/playlist/ABC")) is None  # noqa: S101
	assert playlist_source("アニソン") == "search"  # noqa: S101
	assert track_key(isrc=" jp123 ", source="spotify", uri="spotify:track:x", identifier=None) == "isrc:JP123"  # noqa: S101
	assert (  # noqa: S101
		track_key(isrc=None, source="youtube", uri="https://www.youtube.com/watch?v=abc", identifier="abc") == "youtube:abc"
	)
	assert (  # noqa: S101
		track_key(isrc=None, source="spotify", uri="spotify:track:x", identifier=None) == "uri:spotify:track:x"
	)
	print("telemetry self-check passed")  # noqa: T201
