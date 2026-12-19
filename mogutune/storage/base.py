# Copyright (c) 2026 Milkeyyy

"""Bot が使うストレージの共通インターフェース"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
	import datetime


class Storage(Protocol):
	"""MongoDB / JSON を切り替えられる用途単位のストレージ"""

	telemetry_enabled: bool
	"""ダッシュボード向けテレメトリを記録できるバックエンドか"""

	async def connect(self) -> None:
		"""ストレージへ接続する (失敗時は例外を送出する)"""
		...

	async def get_guild_settings(self, guild_id: int) -> dict[str, object] | None:
		"""ギルド設定を取得する"""
		...

	async def set_guild_settings(self, guild_id: int, values: dict[str, object]) -> dict[str, object] | None:
		"""ギルド設定を更新して更新後のドキュメントを返す"""
		...

	async def list_playlists(self, guild_id: int, *, query: str | None = None, limit: int = 50) -> list[dict[str, object]]:
		"""ギルドのプレイリストを取得する (名前の部分一致で絞り込み可能)"""
		...

	async def count_playlists(self, guild_id: int) -> int:
		"""ギルドのプレイリスト数を返す"""
		...

	async def find_playlist_by_url(self, guild_id: int, url: str) -> dict[str, object] | None:
		"""同じ URL のプレイリストを取得する"""
		...

	async def get_playlist(self, playlist_id: str, guild_id: int) -> dict[str, object] | None:
		"""プレイリストを取得する (ギルド不一致は None)"""
		...

	async def add_playlist(self, doc: dict[str, object]) -> None:
		"""プレイリストを登録する"""
		...

	async def update_playlist(self, playlist_id: str, guild_id: int, values: dict[str, object]) -> bool:
		"""プレイリストを更新する (更新対象が無ければ False)"""
		...

	async def delete_playlist(self, playlist_id: str, guild_id: int) -> bool:
		"""プレイリストを削除する (削除対象が無ければ False)"""
		...

	async def list_presets(self, limit: int = 100) -> list[dict[str, object]]:
		"""プリセット一覧を取得する"""
		...

	async def apply_quiz_results(self, guild_id: int, stats: list[dict[str, int]], now: datetime.datetime) -> None:
		"""クイズ結果をリーダーボードへ加算する"""
		...

	async def top_leaderboard(self, guild_id: int, limit: int) -> list[dict[str, object]]:
		"""ギルドの上位リーダーボードを取得する"""
		...

	async def get_leaderboard_rank(self, guild_id: int, user_id: int) -> tuple[int, dict[str, object] | None]:
		"""ユーザーの順位 (1始まり) とエントリを返す (未登録は (0, None))"""
		...

	async def get_lufs(self, uri: str) -> float | None:
		"""LUFS キャッシュを取得する"""
		...

	async def set_lufs(self, uri: str, lufs: float) -> None:
		"""LUFS キャッシュを保存する"""
		...

	async def get_maintenance_state(self) -> dict[str, object] | None:
		"""メンテナンス状態を取得する"""
		...

	async def set_maintenance_state(self, *, enabled: bool, updated_by: str, message: str | None) -> None:
		"""メンテナンス状態を更新する"""
		...

	async def get_dashboard_info(self) -> dict[str, object] | None:
		"""ダッシュボードが起動時に保存したバージョン情報を取得する"""
		...
