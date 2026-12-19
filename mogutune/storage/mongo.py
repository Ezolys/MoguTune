# Copyright (c) 2026 Milkeyyy

"""MongoDB ストレージ (既存の DBManager をラップする)"""

from __future__ import annotations

import datetime
import re

from mogutune_core.db import DBManager
from pymongo import UpdateOne

_MAINTENANCE_ID = "maintenance"
"""bot_state コレクションのメンテナンスドキュメントID"""


class MongoStorage:
	"""MongoDB を使うストレージ"""

	telemetry_enabled = True

	def __init__(self) -> None:
		self._connected = False

	async def connect(self) -> None:
		"""MongoDB へ接続する (失敗時は ConnectionError を送出する)"""
		if self._connected:
			return
		await DBManager.connect()
		self._connected = True

	async def get_guild_settings(self, guild_id: int) -> dict[str, object] | None:
		"""ギルド設定を取得する"""
		return await DBManager.col_guild_settings.find_one({"_id": guild_id})

	async def set_guild_settings(self, guild_id: int, values: dict[str, object]) -> dict[str, object] | None:
		"""ギルド設定を更新して更新後のドキュメントを返す"""
		await DBManager.col_guild_settings.update_one({"_id": guild_id}, {"$set": values}, upsert=True)
		return await DBManager.col_guild_settings.find_one({"_id": guild_id})

	async def list_playlists(self, guild_id: int, *, query: str | None = None, limit: int = 50) -> list[dict[str, object]]:
		"""ギルドのプレイリストを取得する (名前の部分一致で絞り込み可能)"""
		filter_doc: dict[str, object] = {"guild_id": guild_id}
		if query:
			filter_doc["name"] = {"$regex": re.escape(query), "$options": "i"}
		cursor = DBManager.col_playlists.find(filter_doc).sort("created_at", 1)
		return await cursor.to_list(length=limit)

	async def count_playlists(self, guild_id: int) -> int:
		"""ギルドのプレイリスト数を返す"""
		return await DBManager.col_playlists.count_documents({"guild_id": guild_id})

	async def find_playlist_by_url(self, guild_id: int, url: str) -> dict[str, object] | None:
		"""同じ URL のプレイリストを取得する"""
		return await DBManager.col_playlists.find_one({"guild_id": guild_id, "url": url})

	async def get_playlist(self, playlist_id: str, guild_id: int) -> dict[str, object] | None:
		"""プレイリストを取得する (ギルド不一致は None)"""
		return await DBManager.col_playlists.find_one({"_id": playlist_id, "guild_id": guild_id})

	async def add_playlist(self, doc: dict[str, object]) -> None:
		"""プレイリストを登録する"""
		await DBManager.col_playlists.insert_one(doc)

	async def update_playlist(self, playlist_id: str, guild_id: int, values: dict[str, object]) -> bool:
		"""プレイリストを更新する (更新対象が無ければ False)"""
		result = await DBManager.col_playlists.update_one({"_id": playlist_id, "guild_id": guild_id}, {"$set": values})
		return result.matched_count > 0

	async def delete_playlist(self, playlist_id: str, guild_id: int) -> bool:
		"""プレイリストを削除する (削除対象が無ければ False)"""
		result = await DBManager.col_playlists.delete_one({"_id": playlist_id, "guild_id": guild_id})
		return result.deleted_count > 0

	async def list_presets(self, limit: int = 100) -> list[dict[str, object]]:
		"""プリセット一覧を取得する"""
		return await DBManager.col_presets.find().to_list(length=limit)

	async def apply_quiz_results(self, guild_id: int, stats: list[dict[str, int]], now: datetime.datetime) -> None:
		"""クイズ結果をリーダーボードへ加算する"""
		if not stats:
			return
		operations = [
			UpdateOne(
				{"_id": f"{guild_id}:{stat['user_id']}", "guild_id": guild_id, "user_id": stat["user_id"]},
				{
					"$inc": {"correct": stat["correct"], "questions": stat["questions"], "quizzes": 1},
					"$set": {"updated_at": now},
					"$setOnInsert": {"created_at": now},
				},
				upsert=True,
			)
			for stat in stats
		]
		await DBManager.col_leaderboard.bulk_write(operations)

	async def top_leaderboard(self, guild_id: int, limit: int) -> list[dict[str, object]]:
		"""ギルドの上位リーダーボードを取得する"""
		cursor = DBManager.col_leaderboard.find({"guild_id": guild_id}).sort([("correct", -1), ("user_id", 1)]).limit(limit)
		return await cursor.to_list(length=limit)

	async def get_leaderboard_rank(self, guild_id: int, user_id: int) -> tuple[int, dict[str, object] | None]:
		"""ユーザーの順位 (1始まり) とエントリを返す (未登録は (0, None))"""
		doc = await DBManager.col_leaderboard.find_one({"_id": f"{guild_id}:{user_id}"})
		if not isinstance(doc, dict) or not isinstance(doc.get("user_id"), int):
			return 0, None
		correct = doc.get("correct")
		correct_value = correct if isinstance(correct, int) and correct >= 0 else 0
		higher = await DBManager.col_leaderboard.count_documents({"guild_id": guild_id, "correct": {"$gt": correct_value}})
		return higher + 1, doc

	async def get_lufs(self, uri: str) -> float | None:
		"""LUFS キャッシュを取得する"""
		doc = await DBManager.db.get_collection("loudness_cache").find_one({"_id": uri})
		lufs = doc.get("lufs") if isinstance(doc, dict) else None
		if isinstance(lufs, (int, float)) and not isinstance(lufs, bool):
			return float(lufs)
		return None

	async def set_lufs(self, uri: str, lufs: float) -> None:
		"""LUFS キャッシュを保存する"""
		await DBManager.db.get_collection("loudness_cache").replace_one({"_id": uri}, {"_id": uri, "lufs": lufs}, upsert=True)

	async def get_maintenance_state(self) -> dict[str, object] | None:
		"""メンテナンス状態を取得する"""
		return await DBManager.db.get_collection("bot_state").find_one({"_id": _MAINTENANCE_ID})

	async def set_maintenance_state(self, *, enabled: bool, updated_by: str, message: str | None) -> None:
		"""メンテナンス状態を更新する"""
		now = datetime.datetime.now(tz=datetime.UTC)
		await DBManager.db.get_collection("bot_state").update_one(
			{"_id": _MAINTENANCE_ID},
			{"$set": {"enabled": enabled, "message": message, "updated_by": updated_by, "updated_at": now}},
			upsert=True,
		)

	async def get_dashboard_info(self) -> dict[str, object] | None:
		"""ダッシュボードが起動時に保存したバージョン情報を取得する"""
		return await DBManager.db.get_collection("bot_state").find_one({"_id": "dashboard"})
