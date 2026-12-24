import logging
import secrets
import traceback
from dataclasses import dataclass, field

import sonolink

from mogutune.debug_logger import DebugLogger
from mogutune.quiz.session import QuizSession

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


@dataclass
class QuizSessionManager:
	"""クイズのセッションマネージャー"""

	sessions: dict[int, QuizSession] = field(default_factory=dict)
	pending_owners: dict[int, tuple[int, str]] = field(default_factory=dict)
	"""準備中のギルドID → (開始実行者ID, 予約トークン)"""

	def set_pending_owner(self, guild_id: int, user_id: int) -> str:
		"""クイズ準備中の実行者を記録し、予約トークンを返す"""
		token = secrets.token_hex(8)
		self.pending_owners[guild_id] = (user_id, token)
		return token

	def get_pending_owner(self, guild_id: int) -> int | None:
		"""クイズ準備中の実行者IDを返す"""
		entry = self.pending_owners.get(guild_id)
		return entry[0] if entry is not None else None

	def clear_pending_owner(self, guild_id: int, token: str | None = None) -> None:
		"""クイズ準備中の実行者記録を削除する (token 指定時は自分の予約が残っている場合のみ)"""
		if token is None or self.pending_owners.get(guild_id, (None, None))[1] == token:
			self.pending_owners.pop(guild_id, None)

	def create_session(
		self,
		guild_id: int,
		channel_id: int,
		player: sonolink.Player,
		query: str,
		text_channel_id: int | None = None,
		*,
		owner_id: int | None = None,
	) -> QuizSession:
		"""セッションを新規作成する (既存セッションがある場合は拒否する)"""
		if guild_id in self.sessions:
			message = f"セッションが既に存在します: {guild_id}"
			raise RuntimeError(message)
		logger.debug(f"セッション新規作成: {guild_id}/{channel_id} (text={text_channel_id})")
		session = QuizSession(guild_id, channel_id, player, query, text_channel_id=text_channel_id)
		session.roster.owner_id = owner_id
		self.sessions[guild_id] = session
		return session

	def delete_session(self, guild_id: int) -> None:
		"""セッションを削除する"""
		logger.debug(f"セッション削除: {guild_id}")
		if guild_id in self.sessions:
			del self.sessions[guild_id]

	def get_session(self, guild_id: int) -> QuizSession | None:
		"""セッションを取得する

		存在しない場合は None を返す
		"""
		return self.sessions.get(guild_id)

	async def end_session(self, guild_id: int) -> None:
		"""セッションを終了して削除する"""
		logger.debug(f"セッション終了: {guild_id}")
		if guild_id in self.sessions:
			session = self.sessions[guild_id]
			await self.sessions[guild_id].end()
			self.delete_session(guild_id)
			# ボイスチャンネルから切断する
			try:
				if session.voice_channel is not None and session.voice_channel.guild.voice_client is not None:
					await session.voice_channel.guild.voice_client.disconnect()
			except Exception:
				logger.error("- ボイスチャンネル切断エラー")
				logger.error(traceback.format_exc())
				await DebugLogger.report_internal_error(traceback.format_exc())


quiz_session_manager = QuizSessionManager()


if __name__ == "__main__":
	# 予約トークンの自己チェック (自分の予約のみ解放できる)
	_manager = QuizSessionManager()
	_guild_id = 1
	_user_id = 100
	_token = _manager.set_pending_owner(_guild_id, _user_id)
	assert _manager.get_pending_owner(_guild_id) == _user_id  # noqa: S101
	# 異なるトークンでは解放されない
	_manager.clear_pending_owner(_guild_id, "wrong-token")
	assert _manager.get_pending_owner(_guild_id) == _user_id  # noqa: S101
	# 一致するトークンでは解放される
	_manager.clear_pending_owner(_guild_id, _token)
	assert _manager.get_pending_owner(_guild_id) is None  # noqa: S101
	# 予約なしでの解放は no-op
	_manager.clear_pending_owner(_guild_id, _token)
	print("manager self-check passed")  # noqa: T201
