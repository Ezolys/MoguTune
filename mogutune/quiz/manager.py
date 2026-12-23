import logging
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
	pending_owners: dict[int, int] = field(default_factory=dict)
	"""準備中のギルドID → 開始実行者ID"""

	def set_pending_owner(self, guild_id: int, user_id: int) -> None:
		"""クイズ準備中の実行者を記録する"""
		self.pending_owners[guild_id] = user_id

	def get_pending_owner(self, guild_id: int) -> int | None:
		"""クイズ準備中の実行者IDを返す"""
		return self.pending_owners.get(guild_id)

	def clear_pending_owner(self, guild_id: int, user_id: int | None = None) -> None:
		"""クイズ準備中の実行者記録を削除する (user_id 指定時は一致する場合のみ)"""
		if user_id is None or self.pending_owners.get(guild_id) == user_id:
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
		self.clear_pending_owner(guild_id)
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
