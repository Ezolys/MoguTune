# Copyright (c) 2026 Milkeyyy

"""JSON ファイルを使うストレージ (デスクトップ向け・単一プロセス前提)"""

from __future__ import annotations

import asyncio
import copy
import datetime
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
	from collections.abc import Callable

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1
_MAINTENANCE_ID = "maintenance"
_T = TypeVar("_T")

_DEFAULT_DATA: dict[str, Any] = {
	"schema": _SCHEMA_VERSION,
	"guild_settings": {},
	"playlists": {},
	"presets": [],
	"leaderboard": {},
	"loudness_cache": {},
	"bot_state": {},
}


def _json_default(value: object) -> str:
	"""値を ISO 文字列として保存する"""
	if isinstance(value, datetime.datetime):
		return value.isoformat()
	message = f"JSON に変換できない値です: {type(value)!r}"
	raise TypeError(message)


def _as_datetime(value: object) -> datetime.datetime | None:
	"""ISO 文字列を datetime に戻す (不正値は None)"""
	if isinstance(value, datetime.datetime):
		return value
	if isinstance(value, str):
		try:
			return datetime.datetime.fromisoformat(value)
		except ValueError:
			return None
	return None


def _non_negative_int(value: object) -> int:
	"""0 以上の int だけを許可する"""
	return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _sort_int(value: object) -> int:
	"""ソート用に int 以外を 0 として扱う"""
	return value if isinstance(value, int) and not isinstance(value, bool) else 0


class JsonStorage:
	"""単一の JSON ファイルを使うストレージ"""

	telemetry_enabled = False

	def __init__(self, path: Path | None = None) -> None:
		self._path = path or Path(os.getenv("JSON_STORAGE_PATH", "data/mogutune.json"))
		self._data: dict[str, Any] = {}
		self._lock: asyncio.Lock | None = None
		self._connected = False

	async def connect(self) -> None:
		"""JSON ファイルを読み込む (失敗時は ValueError を送出する)"""
		if self._connected:
			return
		self._load()
		self._lock = asyncio.Lock()
		self._connected = True

	def _load(self) -> None:
		"""JSON ファイルを読み込み、必要なら初期ファイルを作成する"""
		self._path.parent.mkdir(parents=True, exist_ok=True)
		if not self._path.exists():
			self._data = copy.deepcopy(_DEFAULT_DATA)
			self._write(self._data)
			logger.info("JSONストレージを作成: %s", self._path)
			return

		try:
			raw = self._path.read_text(encoding="utf-8-sig")
			data = json.loads(raw)
		except (OSError, json.JSONDecodeError) as e:
			message = f"JSONストレージを読み込めません: {self._path} ({e})"
			raise ValueError(message) from e
		if not isinstance(data, dict):
			message = f"JSONストレージの形式が不正です: {self._path}"
			raise ValueError(message)

		schema = data.get("schema", _SCHEMA_VERSION)
		if not isinstance(schema, int) or isinstance(schema, bool) or schema > _SCHEMA_VERSION:
			message = f"未対応の JSON スキーマです: {schema} ({self._path})"
			raise ValueError(message)

		self._data = self._normalize(data)
		try:
			shutil.copy2(self._path, self._path.with_name(self._path.name + ".bak"))
		except OSError:
			logger.warning("JSONストレージのバックアップ作成に失敗: %s", self._path)
		self._write(self._data)

	def _normalize(self, data: dict[str, Any]) -> dict[str, Any]:
		"""既定キーの不足を補い、型不一致はエラーにする"""
		normalized = copy.deepcopy(_DEFAULT_DATA)
		for key, default in _DEFAULT_DATA.items():
			if key == "schema":
				continue
			value = data.get(key, default)
			if not isinstance(value, type(default)):
				message = f"JSONストレージの {key} が不正です: {self._path}"
				raise ValueError(message)
			normalized[key] = value
		return normalized

	def _write(self, data: dict[str, Any]) -> None:
		"""一時ファイルへ書いてから原子的に置き換える"""
		tmp = self._path.with_name(self._path.name + ".tmp")
		try:
			tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")
			tmp.replace(self._path)
		except Exception:
			tmp.unlink(missing_ok=True)
			raise

	async def _commit(self, mutator: Callable[[dict[str, Any]], _T]) -> _T:
		"""コピーを変更して保存に成功した場合だけメモリへ反映する"""
		if self._lock is None:
			message = "JsonStorage は接続されていません"
			raise RuntimeError(message)
		async with self._lock:
			data = copy.deepcopy(self._data)
			result = mutator(data)
			self._write(data)
			self._data = data
			return result

	def _playlist_copy(self, doc: dict[str, Any]) -> dict[str, object]:
		"""プレイリストのコピーを作り、created_at を datetime に戻す"""
		result = copy.deepcopy(doc)
		created_at = _as_datetime(result.get("created_at"))
		if created_at is not None:
			result["created_at"] = created_at
		return result

	async def get_guild_settings(self, guild_id: int) -> dict[str, object] | None:
		"""ギルド設定を取得する"""
		doc = self._data["guild_settings"].get(str(guild_id))
		return copy.deepcopy(doc) if isinstance(doc, dict) else None

	async def set_guild_settings(self, guild_id: int, values: dict[str, object]) -> dict[str, object] | None:
		"""ギルド設定を更新して更新後のドキュメントを返す"""

		def mutate(data: dict[str, Any]) -> dict[str, object]:
			docs = data["guild_settings"]
			doc = docs.get(str(guild_id))
			if not isinstance(doc, dict):
				doc = {}
				docs[str(guild_id)] = doc
			doc.update(values)
			return copy.deepcopy(doc)

		return await self._commit(mutate)

	async def list_playlists(self, guild_id: int, *, query: str | None = None, limit: int = 50) -> list[dict[str, object]]:
		"""ギルドのプレイリストを取得する (名前の部分一致で絞り込み可能)"""
		docs = [doc for doc in self._data["playlists"].values() if isinstance(doc, dict) and doc.get("guild_id") == guild_id]
		if query:
			needle = query.casefold()
			docs = [doc for doc in docs if needle in str(doc.get("name", "")).casefold()]
		docs.sort(key=lambda doc: str(doc.get("created_at", "")))
		return [self._playlist_copy(doc) for doc in docs[:limit]]

	async def count_playlists(self, guild_id: int) -> int:
		"""ギルドのプレイリスト数を返す"""
		return sum(1 for doc in self._data["playlists"].values() if isinstance(doc, dict) and doc.get("guild_id") == guild_id)

	async def find_playlist_by_url(self, guild_id: int, url: str) -> dict[str, object] | None:
		"""同じ URL のプレイリストを取得する"""
		for doc in self._data["playlists"].values():
			if isinstance(doc, dict) and doc.get("guild_id") == guild_id and doc.get("url") == url:
				return self._playlist_copy(doc)
		return None

	async def get_playlist(self, playlist_id: str, guild_id: int) -> dict[str, object] | None:
		"""プレイリストを取得する (ギルド不一致は None)"""
		doc = self._data["playlists"].get(playlist_id)
		if isinstance(doc, dict) and doc.get("guild_id") == guild_id:
			return self._playlist_copy(doc)
		return None

	async def add_playlist(self, doc: dict[str, object]) -> None:
		"""プレイリストを登録する"""

		def mutate(data: dict[str, Any]) -> None:
			stored = copy.deepcopy(doc)
			playlist_id = stored.get("_id")
			if not isinstance(playlist_id, str):
				message = "プレイリストの _id が不正です"
				raise ValueError(message)
			created_at = stored.get("created_at")
			if isinstance(created_at, datetime.datetime):
				stored["created_at"] = created_at.isoformat()
			data["playlists"][playlist_id] = stored

		await self._commit(mutate)

	async def update_playlist(self, playlist_id: str, guild_id: int, values: dict[str, object]) -> bool:
		"""プレイリストを更新する (更新対象が無ければ False)"""

		def mutate(data: dict[str, Any]) -> bool:
			doc = data["playlists"].get(playlist_id)
			if not isinstance(doc, dict) or doc.get("guild_id") != guild_id:
				return False
			doc.update(values)
			return True

		return await self._commit(mutate)

	async def delete_playlist(self, playlist_id: str, guild_id: int) -> bool:
		"""プレイリストを削除する (削除対象が無ければ False)"""

		def mutate(data: dict[str, Any]) -> bool:
			doc = data["playlists"].get(playlist_id)
			if not isinstance(doc, dict) or doc.get("guild_id") != guild_id:
				return False
			del data["playlists"][playlist_id]
			return True

		return await self._commit(mutate)

	async def list_presets(self, limit: int = 100) -> list[dict[str, object]]:
		"""プリセット一覧を取得する"""
		return [copy.deepcopy(preset) for preset in self._data["presets"] if isinstance(preset, dict)][:limit]

	async def apply_quiz_results(self, guild_id: int, stats: list[dict[str, int]], now: datetime.datetime) -> None:
		"""クイズ結果をリーダーボードへ加算する"""
		if not stats:
			return
		now_value = now.isoformat()

		def mutate(data: dict[str, Any]) -> None:
			for stat in stats:
				user_id = stat["user_id"]
				key = f"{guild_id}:{user_id}"
				doc = data["leaderboard"].get(key)
				if not isinstance(doc, dict):
					doc = {
						"_id": key,
						"guild_id": guild_id,
						"user_id": user_id,
						"correct": 0,
						"questions": 0,
						"quizzes": 0,
						"created_at": now_value,
					}
					data["leaderboard"][key] = doc
				doc["correct"] = _non_negative_int(doc.get("correct")) + stat["correct"]
				doc["questions"] = _non_negative_int(doc.get("questions")) + stat["questions"]
				doc["quizzes"] = _non_negative_int(doc.get("quizzes")) + 1
				doc["updated_at"] = now_value

		await self._commit(mutate)

	async def top_leaderboard(self, guild_id: int, limit: int) -> list[dict[str, object]]:
		"""ギルドの上位リーダーボードを取得する"""
		docs = [doc for doc in self._data["leaderboard"].values() if isinstance(doc, dict) and doc.get("guild_id") == guild_id]
		docs.sort(key=lambda doc: (-_non_negative_int(doc.get("correct")), _sort_int(doc.get("user_id"))))
		return [copy.deepcopy(doc) for doc in docs[:limit]]

	async def get_leaderboard_rank(self, guild_id: int, user_id: int) -> tuple[int, dict[str, object] | None]:
		"""ユーザーの順位 (1始まり) とエントリを返す (未登録は (0, None))"""
		doc = self._data["leaderboard"].get(f"{guild_id}:{user_id}")
		if not isinstance(doc, dict) or not isinstance(doc.get("user_id"), int):
			return 0, None
		correct = _non_negative_int(doc.get("correct"))
		higher = sum(
			1
			for entry in self._data["leaderboard"].values()
			if isinstance(entry, dict) and entry.get("guild_id") == guild_id and _non_negative_int(entry.get("correct")) > correct
		)
		return higher + 1, copy.deepcopy(doc)

	async def get_lufs(self, uri: str) -> float | None:
		"""LUFS キャッシュを取得する"""
		doc = self._data["loudness_cache"].get(uri)
		lufs = doc.get("lufs") if isinstance(doc, dict) else None
		if isinstance(lufs, (int, float)) and not isinstance(lufs, bool):
			return float(lufs)
		return None

	async def set_lufs(self, uri: str, lufs: float) -> None:
		"""LUFS キャッシュを保存する"""

		def mutate(data: dict[str, Any]) -> None:
			data["loudness_cache"][uri] = {"lufs": lufs}

		await self._commit(mutate)

	async def get_maintenance_state(self) -> dict[str, object] | None:
		"""メンテナンス状態を取得する"""
		doc = self._data["bot_state"].get(_MAINTENANCE_ID)
		return copy.deepcopy(doc) if isinstance(doc, dict) else None

	async def set_maintenance_state(self, *, enabled: bool, updated_by: str, message: str | None) -> None:
		"""メンテナンス状態を更新する"""

		def mutate(data: dict[str, Any]) -> None:
			data["bot_state"][_MAINTENANCE_ID] = {
				"enabled": enabled,
				"message": message,
				"updated_by": updated_by,
				"updated_at": datetime.datetime.now(tz=datetime.UTC).isoformat(),
			}

		await self._commit(mutate)

	async def get_dashboard_info(self) -> dict[str, object] | None:
		"""ダッシュボードは JSON モードでは使えないため常に None"""
		return None


async def _self_check() -> None:
	"""JSON ストレージの自己チェック"""
	with tempfile.TemporaryDirectory() as tmp:
		path = Path(tmp) / "mogutune.json"
		store = JsonStorage(path)
		await store.connect()
		assert path.exists()  # noqa: S101
		assert store.telemetry_enabled is False  # noqa: S101

		settings = await store.set_guild_settings(123, {"artist_in_answers": True})
		assert settings is not None  # noqa: S101
		assert settings.get("artist_in_answers") is True  # noqa: S101
		loaded = await store.get_guild_settings(123)
		assert loaded is not None  # noqa: S101
		assert loaded.get("artist_in_answers") is True  # noqa: S101

		now = datetime.datetime.now(tz=datetime.UTC)
		playlist = {
			"_id": "pl-1",
			"guild_id": 10,
			"name": "Test Playlist",
			"description": "",
			"url": "https://example.com/playlist",
			"track_count": 3,
			"author_id": 1,
			"created_at": now,
		}
		await store.add_playlist(playlist)
		assert await store.count_playlists(10) == 1  # noqa: S101
		assert await store.find_playlist_by_url(10, playlist["url"]) is not None  # noqa: S101
		playlists = await store.list_playlists(10)
		assert len(playlists) == 1  # noqa: S101
		assert isinstance(playlists[0]["created_at"], datetime.datetime)  # noqa: S101
		assert playlists[0]["created_at"] == now  # noqa: S101
		assert len(await store.list_playlists(10, query="test")) == 1  # noqa: S101
		assert len(await store.list_playlists(10, query="missing")) == 0  # noqa: S101
		assert await store.update_playlist("pl-1", 10, {"name": "Renamed"}) is True  # noqa: S101
		assert (await store.get_playlist("pl-1", 10))["name"] == "Renamed"  # noqa: S101
		assert await store.update_playlist("pl-1", 99, {"name": "Nope"}) is False  # noqa: S101
		assert await store.delete_playlist("pl-1", 10) is True  # noqa: S101
		assert await store.get_playlist("pl-1", 10) is None  # noqa: S101

		await store.apply_quiz_results(
			10,
			[
				{"user_id": 1, "correct": 2, "questions": 3},
				{"user_id": 2, "correct": 2, "questions": 2},
			],
			now,
		)
		top = await store.top_leaderboard(10, 10)
		assert [entry["user_id"] for entry in top] == [1, 2]  # noqa: S101
		rank, entry = await store.get_leaderboard_rank(10, 2)
		assert rank == 1  # noqa: S101
		assert entry is not None  # noqa: S101
		assert entry["correct"] == 2  # noqa: S101

		await store.set_lufs("https://example.com/track", -14.5)
		assert await store.get_lufs("https://example.com/track") == -14.5  # noqa: S101
		await store.set_maintenance_state(enabled=True, updated_by="test", message="メンテナンス")
		state = await store.get_maintenance_state()
		assert state is not None  # noqa: S101
		assert state["enabled"] is True  # noqa: S101

		reloaded = JsonStorage(path)
		await reloaded.connect()
		reloaded_settings = await reloaded.get_guild_settings(123)
		assert reloaded_settings is not None  # noqa: S101
		assert reloaded_settings.get("artist_in_answers") is True  # noqa: S101
		assert await reloaded.get_lufs("https://example.com/track") == -14.5  # noqa: S101

		path.write_text("{invalid", encoding="utf-8")
		broken = JsonStorage(path)
		try:
			await broken.connect()
		except ValueError:
			pass
		else:
			message = "破損した JSON を検出できませんでした"
			raise AssertionError(message)

	print("json storage self-check passed")  # noqa: T201


if __name__ == "__main__":
	asyncio.run(_self_check())
