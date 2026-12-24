# Copyright (c) 2026 Milkeyyy

from __future__ import annotations

import asyncio
import logging
import time

import discord
from discord.utils import MISSING
from mogutune_core import Action, Mode
from pycord.localizer import t
from sonolink.models import Playable as SonoPlayable

from mogutune.components import Panel, PanelTemplates, link_button, panel_container, panel_view
from mogutune.debug_logger import DebugLogger
from mogutune.quiz.feedback import (
	FEEDBACK_DIRECT_MAX,
	FeedbackTrack,
	QuizFeedbackModal,
	QuizFeedbackQuestionSelectView,
)
from mogutune.quiz.manager import quiz_session_manager
from mogutune.quiz.session import QuizSession
from mogutune.sfx import SFX
from mogutune.text_safety import escape_markdown

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

_REPLAY_COOLDOWN_MAX = 2
_REPLAY_COOLDOWN_SECONDS = 5.0
_replay_cooldowns: dict[int, list[float]] = {}
"""ユーザーごとのリプレイ実行時刻 (/play と同じ 2回/5秒 のクールダウン)"""


def _replay_cooldown_ok(user_id: int) -> float:
	"""リプレイのクールダウンを判定し、実行可能なら 0、クールダウン中なら残り秒数を返す"""
	now = time.monotonic()
	recent = [ts for ts in _replay_cooldowns.get(user_id, []) if now - ts < _REPLAY_COOLDOWN_SECONDS]
	if len(recent) >= _REPLAY_COOLDOWN_MAX:
		_replay_cooldowns[user_id] = recent
		return _REPLAY_COOLDOWN_SECONDS - (now - recent[0])
	recent.append(now)
	_replay_cooldowns[user_id] = recent
	return 0.0


async def _try_advance_resolved(session: QuizSession, interaction: discord.Interaction) -> bool:  # noqa: PLR0911
	"""解答が確定した問題で、残っている解答/スキップボタンを「次の問題へ」として処理する

	進めた、または権限エラー等の応答を返した場合は True、未確定で通常処理を続ける場合は False を返す
	"""
	if not session.q_resolved or session.NEXT.is_set():
		return False
	if interaction.user is None:
		return False
	user_id = interaction.user.id

	# 投票モード: 次の問題への進行投票として受け付ける
	if session.progression_mode is Mode.VOTE:
		if not session.roster.is_joined(user_id):
			await interaction.respond(
				view=panel_view(PanelTemplates.error(description=t("view.q.next_q_button.not_joined"))),
				ephemeral=True,
				delete_after=3,
			)
			return True
		vote_progression = session.vote_progression
		if vote_progression is None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=await DebugLogger.report_internal_error("advance_resolved: vote_progression is None")
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return True
		vote_progression.vote(Action.NEXT, user_id, session.roster)
		players = len(session.roster.players)
		if not vote_progression.should_advance(Action.NEXT, players):
			votes = vote_progression.votes(Action.NEXT)
			await interaction.respond(
				view=panel_view(
					PanelTemplates.info(
						title=t("view.q.next_q_button.label.next"),
						description=f"({votes}/{players})",
						icon="⏭️",
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return True
		await interaction.response.defer()
		await session.advance_to_next()
		return True

	# 主催者モード: 次ボタンと同じく主催者のみが進められる (owner が解決できない場合は全員を拒否する)
	if session.roster.owner_id != user_id:
		await interaction.respond(
			view=panel_view(PanelTemplates.error(description=t("view.q.next_q_button.do_not_have_permission"))),
			ephemeral=True,
			delete_after=3,
		)
		return True

	await interaction.response.defer()
	await session.advance_to_next()
	return True


async def _replay_from_view(view: QuizReplayButtonView | QuizEndView, interaction: discord.Interaction) -> None:
	"""リプレイボタンの共通処理"""
	from mogutune.quiz.prepare import prepare_play  # noqa: PLC0415

	logger.debug("リプレイボタンクリック")

	# ユーザー&ギルドのチェック
	if interaction.user is None:
		await interaction.respond(
			view=panel_view(
				PanelTemplates.internal_error(
					error_code=await DebugLogger.report_internal_error(f"{view.__class__.__name__} interaction.user is None")
				)
			)
		)
		return
	if not isinstance(interaction.user, discord.Member):
		await interaction.respond(
			view=panel_view(
				PanelTemplates.internal_error(
					error_code=await DebugLogger.report_internal_error(f"{view.__class__.__name__} interaction.user is not a Member")
				)
			)
		)
		return
	if interaction.guild is None:
		await interaction.respond(
			view=panel_view(
				PanelTemplates.internal_error(
					error_code=await DebugLogger.report_internal_error(f"{view.__class__.__name__} interaction.guild is None")
				)
			)
		)
		return

	# /play と同じくチャンネルでの送信権限を要求する (権限のないメンバーによる旧メッセージからの開始を防ぐ)
	channel = interaction.channel
	perms_for = getattr(channel, "permissions_for", None)
	perms = perms_for(interaction.user) if perms_for is not None else None
	if perms is None or not perms.send_messages:
		await interaction.respond(
			view=panel_view(PanelTemplates.error(description=t("view.q.replay.no_permission"))),
			ephemeral=True,
			delete_after=3,
		)
		return

	# /play と同じクールダウン (2回/5秒) を適用する (連打による準備処理の集中を防ぐ)
	remaining = _replay_cooldown_ok(interaction.user.id)
	if remaining > 0:
		await interaction.respond(
			view=panel_view(PanelTemplates.warning(description=t("cmdmsg.cooldown_warning", int(remaining) + 1))),
			ephemeral=True,
			delete_after=3,
		)
		return

	# クイズを開始する
	await prepare_play(
		interaction,
		interaction.user,
		interaction.guild,
		view.query,
		q_count=view.q_count,
		playback_mode=view.playback_mode,
	)


class QuizReplayButtonView(discord.ui.DesignerView):
	def __init__(self, query: str, q_count: int, playback_mode: str = "intro") -> None:
		self.query = query
		self.q_count = q_count
		self.playback_mode = playback_mode

		self.replay_button = discord.ui.Button(style=discord.ButtonStyle.primary, label=t("view.q.replay_button.label"), emoji="🔁")
		self.replay_button.callback = self.replay_button_callback
		super().__init__(panel_container(Panel(), controls=[discord.ui.ActionRow(self.replay_button)]), timeout=None)

	async def replay_button_callback(self, interaction: discord.Interaction) -> None:
		await _replay_from_view(self, interaction)


class QuizEndView(discord.ui.DesignerView):
	"""終了メッセージのページ送り (問題ごとの正解者) 付きリプレイボタン"""

	def __init__(  # noqa: PLR0913
		self,
		query: str,
		q_count: int,
		panels: list[Panel],
		*,
		feedback_notice: Panel | None = None,
		feedback_tracks: list[FeedbackTrack] | None = None,
		guild_id: int | None = None,
		channel_id: int | None = None,
		playback_mode: str = "intro",
	) -> None:
		self.query = query
		self.q_count = q_count
		self.playback_mode = playback_mode
		self.panels = panels
		self.page = 0
		self.feedback_notice = feedback_notice
		self.feedback_tracks = feedback_tracks or []
		self.guild_id = guild_id
		self.channel_id = channel_id

		self.replay_button = discord.ui.Button(style=discord.ButtonStyle.primary, label=t("view.q.replay_button.label"), emoji="🔁")
		self.replay_button.callback = self.replay_button_callback
		self.feedback_button = discord.ui.Button(style=discord.ButtonStyle.secondary, label=t("view.q.feedback.button"), emoji="📝")
		self.feedback_button.callback = self.feedback_button_callback

		if len(panels) > 1:
			self.prev_button = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="⬅️", disabled=True)
			self.prev_button.callback = self.prev_button_callback
			self.page_button = discord.ui.Button(style=discord.ButtonStyle.secondary, label="1/1", disabled=True)
			self.next_button = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="➡️")
			self.next_button.callback = self.next_button_callback

		super().__init__(timeout=None)
		self._render()

	def _render(self) -> None:
		"""現在ページの終了パネルと操作ボタンを組み立てる"""
		first_row = [self.replay_button]
		if self.feedback_notice is None:
			first_row.append(self.feedback_button)
		page_controls = [discord.ui.ActionRow(*first_row)]
		if len(self.panels) > 1:
			self.prev_button.disabled = self.page == 0
			self.next_button.disabled = self.page >= len(self.panels) - 1
			self.page_button.label = f"{self.page + 1}/{len(self.panels)}"
			page_controls.append(discord.ui.ActionRow(self.prev_button, self.page_button, self.next_button))

		self.clear_items()
		self.add_item(panel_container(self.panels[self.page], controls=page_controls))
		if self.feedback_notice is not None:
			self.add_item(panel_container(self.feedback_notice, controls=[discord.ui.ActionRow(self.feedback_button)]))

	async def replay_button_callback(self, interaction: discord.Interaction) -> None:
		await _replay_from_view(self, interaction)

	async def feedback_button_callback(self, interaction: discord.Interaction) -> None:
		logger.debug("フィードバックボタンクリック")
		if not self.feedback_tracks or self.guild_id is None:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.feedback.failed"))),
				ephemeral=True,
			)
			return

		context = {
			"query": self.query,
			"guild_id": self.guild_id,
			"channel_id": self.channel_id,
			"tracks": self.feedback_tracks,
		}
		try:
			if len(self.feedback_tracks) <= FEEDBACK_DIRECT_MAX:
				await interaction.response.send_modal(QuizFeedbackModal(**context))
			else:
				view = QuizFeedbackQuestionSelectView(**context)
				await interaction.response.send_message(view=view, ephemeral=True)
		except Exception:
			logger.exception("フィードバック UI の表示に失敗しました")
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.feedback.failed"))),
				ephemeral=True,
			)

	async def _show_page(self, interaction: discord.Interaction) -> None:
		"""現在のページを表示する"""
		self._render()
		try:
			await interaction.response.edit_message(view=self)
		except discord.errors.NotFound:
			pass

	async def prev_button_callback(self, interaction: discord.Interaction) -> None:
		if self.page > 0:
			self.page -= 1
		await self._show_page(interaction)

	async def next_button_callback(self, interaction: discord.Interaction) -> None:
		if self.page < len(self.panels) - 1:
			self.page += 1
		await self._show_page(interaction)


class QuizReadyButtonView(discord.ui.DesignerView):
	"""クイズ開始メッセージのビュー (参加ボタンと主催者用の開始ボタン)"""

	def __init__(self, session_id: int, panels: list[Panel], *, playlist_url: str | None = None) -> None:
		self.session_id = session_id
		self.session = quiz_session_manager.get_session(session_id)
		self.panels = panels
		self.show_controls = True

		# セッションが存在するかチェック
		if self.session is None:
			logger.error("%s.session is None", self.__class__.__name__)

		# 参加ボタン (ラベルに参加者数/VC参加者数を表示)
		self.join_button = discord.ui.Button(
			style=discord.ButtonStyle.green,
			label=self._join_label(),
			emoji="✋",
		)
		self.join_button.callback = self.join_button_callback

		# 主催者用の開始ボタン (押した人だけに表示はできないため、押下時に主催者か検証する)
		self.start_button = discord.ui.Button(
			style=discord.ButtonStyle.primary,
			label=t("view.q.start_button.label.start"),
			emoji="▶️",
		)
		self.start_button.callback = self.start_button_callback
		self.start_after_analysis_button = discord.ui.Button(
			style=discord.ButtonStyle.primary,
			label=t("view.q.start_button.label.after_analysis"),
			emoji="⏳",
		)
		self.start_after_analysis_button.callback = self.start_after_analysis_button_callback

		self.playlist_button = link_button(t("msg.q.init.playlist_button"), playlist_url, emoji="🔗") if playlist_url else None

		super().__init__(timeout=None)
		self._render()

	def _render(self) -> None:
		"""現在の panels とボタン状態からビューを組み立てる"""
		self.clear_items()
		for index, panel in enumerate(self.panels):
			controls: list[discord.ui.ActionRow] = []
			if index == 0 and self.playlist_button is not None:
				controls.append(discord.ui.ActionRow(self.playlist_button))
			self.add_item(panel_container(panel, controls=controls))
		recruiting = self.session is not None and self.session.recruiting
		if recruiting:
			status = t("msg.q.recruiting.status") + "\n" + t("msg.q.recruiting.hint")
			participating_panel = PanelTemplates.info(
				title=t("view.q.participating_card.title"),
				description=status,
				icon="✋",
				colour=discord.Colour.green(),
			)
			controls = [discord.ui.ActionRow(self.join_button)] if self.show_controls else []
			self.add_item(panel_container(participating_panel, controls=controls))
			if self.show_controls:
				host_panel = PanelTemplates.info(
					title=t("view.q.host_card.title"),
					description=t("view.q.host_card.description"),
					icon="🎛️",
					colour=discord.Colour.blurple(),
				)
				self.add_item(
					panel_container(host_panel, controls=[discord.ui.ActionRow(self.start_button, self.start_after_analysis_button)])
				)

	def update_panels(self, panels: list[Panel], *, show_controls: bool | None = None) -> None:
		"""表示内容を更新する (ボタンの状態は保持する)"""
		self.panels = panels
		if show_controls is not None:
			self.show_controls = show_controls
		self.join_button.label = self._join_label()
		self._render()

	def _join_label(self) -> str:
		"""参加ボタンのラベルを生成する"""
		players = len(self.session.roster.players) if self.session is not None else 0
		joined = len(self.session.participants) if self.session is not None else 0
		return t("view.q.join_button.label") + f" ({joined}/{players})"

	async def _respond_user_none(self, interaction: discord.Interaction) -> None:
		await interaction.respond(
			view=panel_view(
				PanelTemplates.internal_error(
					error_code=(await DebugLogger.report_internal_error(f"{self.__class__.__name__}.interaction.user is None"))
				)
			),
			ephemeral=True,
			delete_after=3,
		)

	async def _get_session_or_respond(self, interaction: discord.Interaction) -> QuizSession | None:
		self.session = quiz_session_manager.get_session(self.session_id)
		if self.session is None:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.ready_button.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
		return self.session

	# 参加ボタン
	async def join_button_callback(self, interaction: discord.Interaction) -> None:
		logger.debug("参加ボタンクリック: %s", self.session_id)

		if interaction.user is None:
			await self._respond_user_none(interaction)
			return

		session = await self._get_session_or_respond(interaction)
		if session is None:
			return

		# 受付終了後は参加できない
		if not session.recruiting:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.ready_button.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 主催者は自動参加のため参加取消できない
		if session.roster.owner_id == interaction.user.id:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.warning(description=t("view.q.join_button.host_auto_joined"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# クイズに参加していないユーザーがクリックした場合はエラーメッセージを返す
		if not session.roster.is_joined(interaction.user.id):
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.join_button.not_joined"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 押し直しで参加/参加取消を切り替える
		if interaction.user.id in session.participants:
			session.participants.discard(interaction.user.id)
		else:
			session.participants.add(interaction.user.id)

		# 参加者一覧とボタン表示を更新する
		await interaction.response.defer()
		await session.refresh_start_view()

	async def _start_quiz(self, interaction: discord.Interaction, *, after_analysis: bool) -> None:
		if interaction.user is None:
			await self._respond_user_none(interaction)
			return

		session = await self._get_session_or_respond(interaction)
		if session is None:
			return

		# 主催者以外は開始できない
		if session.roster.owner_id != interaction.user.id:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.start_button.do_not_have_permission"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		if not session.recruiting:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.ready_button.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		if not session.participants:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.start_button.no_participants"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		session.start_after_analysis = after_analysis or session.playback_mode == "chorus"
		session.recruiting = False
		self.join_button.disabled = True
		self.start_button.disabled = True
		self.start_after_analysis_button.disabled = True
		try:
			await interaction.response.edit_message(view=self)
		except discord.errors.NotFound:
			pass
		session.READY.set()

	# 開始ボタン
	async def start_button_callback(self, interaction: discord.Interaction) -> None:
		logger.debug("開始ボタンクリック: %s", self.session_id)
		await self._start_quiz(interaction, after_analysis=False)

	# サビ解析完了後に開始ボタン
	async def start_after_analysis_button_callback(self, interaction: discord.Interaction) -> None:
		logger.debug("サビ解析完了後に開始ボタンクリック: %s", self.session_id)
		await self._start_quiz(interaction, after_analysis=True)


class QuizNextQButtonView(discord.ui.DesignerView):
	def __init__(self, session_id: int, disabled: bool = False) -> None:
		self.session_id = session_id
		self.session = quiz_session_manager.get_session(session_id)
		self.q_number: int | None = self.session.current_q_number if self.session is not None else None
		self.next_q_button = discord.ui.Button(
			style=discord.ButtonStyle.primary,
			label=t("view.q.next_q_button.label.next"),
			emoji="⏭️",
			disabled=disabled,
		)
		self.next_q_button.callback = self.next_q_button_callback

		# セッションが存在するかチェック
		if self.session is None:
			logger.error("%s.session is None", self.__class__.__name__)
			super().__init__(panel_container(Panel(), controls=[discord.ui.ActionRow(self.next_q_button)]), timeout=None)
			return

		# 結果画面へ移行するため進行投票をリセットする (スキップ票が次の問題への投票を妨げないように)
		if self.session.vote_progression is not None:
			self.session.vote_progression.reset()

		# 次の問題があるかどうかに応じてラベルと絵文字を設定
		self._is_end = self.session.current_q_number >= self.session.q_tracks_count
		label, emoji = (t("view.q.next_q_button.label.next"), "⏭️") if not self._is_end else (t("view.q.next_q_button.label.end"), "🏁")
		# 投票モードでは初期から票数を表示する
		if self.session.progression_mode is Mode.VOTE:
			label += f" (0/{len(self.session.roster.players)})"

		self.next_q_button.label = label
		self.next_q_button.emoji = emoji
		super().__init__(panel_container(Panel(), controls=[discord.ui.ActionRow(self.next_q_button)]), timeout=None)

	# 次の問題ボタン
	async def next_q_button_callback(self, interaction: discord.Interaction) -> None:  # noqa: PLR0911
		logger.debug(f"次の問題ボタンクリック: {self.session_id}")

		# 二重押し対策 (edit 反映前に再入した場合は無視する)
		if self.next_q_button.disabled:
			return

		if interaction.user is None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=(await DebugLogger.report_internal_error(f"{self.__class__.__name__}.interaction.user is None"))
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# セッションを取得し直す
		self.session = quiz_session_manager.get_session(self.session_id)

		# セッションが存在するかチェック
		if self.session is None:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.next_q_button.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		if interaction.message is None:
			await interaction.response.send_message(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=await DebugLogger.report_internal_error("QuizNextQButtonView.interaction.message is None")
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 古い問題の「次の問題へ」ボタンが残っていた場合は進行させず無効化する
		if self.q_number is not None and self.session.current_q_number != self.q_number:
			self.disable_all_items()
			try:
				await interaction.response.edit_message(view=self)
			except discord.errors.NotFound:
				pass
			return

		# 投票モード: 参加者全員が投票できる (過半数で可決)
		if self.session.progression_mode is Mode.VOTE:
			if not self.session.roster.is_joined(interaction.user.id):
				await interaction.response.send_message(
					view=panel_view(PanelTemplates.error(description=t("view.q.next_q_button.not_joined"))),
					ephemeral=True,
					delete_after=3,
				)
				return
			vote_progression = self.session.vote_progression
			if vote_progression is None:
				await interaction.response.send_message(
					view=panel_view(
						PanelTemplates.internal_error(
							error_code=await DebugLogger.report_internal_error("next_q_button: vote_progression is None")
						)
					),
					ephemeral=True,
					delete_after=3,
				)
				return
			vote_progression.vote(Action.NEXT, interaction.user.id, self.session.roster)
			players = len(self.session.roster.players)
			votes = vote_progression.votes(Action.NEXT)
			self.next_q_button.label = (
				t("view.q.next_q_button.label.end") if self._is_end else t("view.q.next_q_button.label.next")
			) + f" ({votes}/{players})"
			if not vote_progression.should_advance(Action.NEXT, players):
				try:
					await interaction.response.edit_message(view=self)
				except discord.errors.NotFound:
					pass
				return
		# 主催者モード: クイズのオーナーだけがこのボタンを押せるようにする (owner 未解決でも owner_id で判定する)
		elif self.session.roster.owner_id != interaction.user.id:
			await interaction.response.send_message(
				view=panel_view(
					PanelTemplates.error(
						description=t("view.q.next_q_button.do_not_have_permission"),
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 二重押しを防ぐためにボタンを無効化する (q_msg は次の問題で再利用するため削除しない)
		self.disable_all_items()
		try:
			await interaction.response.edit_message(view=self)
		except discord.errors.NotFound:
			pass
		# 再生停止 (=次の問題へ)
		await self.session.advance_to_next()


class QuizAnswerSelectView(discord.ui.DesignerView):
	def __init__(self, session_id: int, answer_tracks: list[SonoPlayable], *, with_author: bool = False) -> None:
		self.session_id = session_id
		self.session = quiz_session_manager.get_session(session_id)
		panel = PanelTemplates.info(title=t("msg.q.answer.title"), description=t("msg.q.answer.description"), icon="🗨️")

		# セッションが存在するかチェック
		if self.session is None:
			logger.error("%s.session is None", self.__class__.__name__)
			super().__init__(panel_container(panel))
			return

		logger.debug("Answer Select Options")
		for at in answer_tracks:
			logger.debug(f"{at.title}: {at.uri}")

		self.answer_select = discord.ui.Select(discord.ComponentType.string_select)
		# 解答候補一覧 (uri がないトラックは SelectOption の value にできないため除外)
		for tr in answer_tracks:
			if tr.uri is None:
				continue
			_title = self.session.format_track_title(tr, max_length=90, with_author=with_author)
			self.answer_select.options.append(
				discord.SelectOption(
					label=_title,
					value=tr.uri,
				)
			)
		self.answer_select.callback = self.answer_select_callback
		super().__init__(panel_container(panel, controls=[discord.ui.ActionRow(self.answer_select)]))

	async def _prepare_replay(self, track: SonoPlayable) -> tuple[int, int]:
		"""正解後リプレイの再生位置 (ミリ秒) と音量を取得する"""
		position = await self.session.resolve_chorus_position(track)
		volume = self.session.PL_VOLUME
		return position, volume

	# 解答選択肢
	async def answer_select_callback(self, interaction: discord.Interaction) -> None:
		logger.debug(f"解答選択肢クリック: {self.session_id}")

		if interaction.user is None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=(await DebugLogger.report_internal_error(f"{self.__class__.__name__}.interaction.user is None"))
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# セッションを取得し直す
		self.session = quiz_session_manager.get_session(self.session_id)

		# セッションが存在するかチェック
		if self.session is None:
			_ = await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.answer_select.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# クリックしたユーザーが解答者ではない場合はエラーメッセージを返す
		if self.session.answering_player is None or self.session.answering_player.id != interaction.user.id:
			_ = await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("view.q.answer_select.do_not_have_permission.description"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 既に解答済み・問題確定済みの場合は二重受理しない
		if self.session.q_resolved or self.session.ANSWERED.is_set():
			_ = await interaction.response.send_message(
				view=panel_view(
					PanelTemplates.warning(description=t("view.q.answer_button.cannot_answered")),
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		q_number = self.session.current_q_number
		result = await self.session.answer(interaction.user.id, interaction.data["values"][0])

		# 選択肢セレクターを即削除して選択し直しを防ぐ
		await interaction.response.defer()
		try:
			await interaction.delete_original_response()
		except discord.errors.NotFound:
			pass

		# 不正解
		# FIXME: 解答判定時に問題があった場合も None が返ってきて不正解判定になるので、問題があった場合は別の処理を行うようにする
		if result is None:
			_track = self.session.get_track_from_uri(interaction.data["values"][0])
			_title = escape_markdown(self.session.format_track_title(_track))
			# 不正解を q_msg に表示する (全員に見える)
			self.session._set_q_msg_state(  # noqa: SLF001
				PanelTemplates.error(
					title=t("view.q.answer_select.incorrect.title"),
					description=t("view.q.answer_select.incorrect.description", _title),
					icon="❌",
				)
			)
			# SFX
			await self.session.play_sfx(SFX.INCORRECT)
			await asyncio.sleep(0.5)
		# 正解
		else:
			_track = result
			_title = escape_markdown(self.session.format_track_title(_track, with_author=True))
			_panel = self.session.set_track_artwork(
				PanelTemplates.success(
					title=t("view.q.answer_select.correct.title"),
					description=t("view.q.answer_select.correct.description", interaction.user.mention, _title),
					icon="✅",
				),
				_track,
			)
			_panel = self.session.set_footer_track_info(_panel, _track)
			listen_url = await self.session.resolve_track_link_url(_track)

			# q_msg に正解パネルを表示し、次の問題へボタンを別メッセージで送信する
			# リプレイ終了は次ボタン待ちにする (自然終了での自動進行を防ぐ。早押しを検知できるよう先に立てる)
			await self.session.announce_result_with_next(_panel, listen_url=listen_url)
			# 既に次へ進む要求がある場合は SFX とリプレイをスキップする
			if not self.session.is_question_active(q_number):
				logger.debug("- 次へ進む要求済みのため SFX とリプレイをスキップ")
				return
			# サビ解析状況は表示を待たせず、完了後にフッターへ追記する
			self.session.schedule_analysis_footer(_panel, _track)
			# 答えの楽曲の再生位置と音量は SFX の再生と並行して先に取得しておく
			replay_task = asyncio.create_task(self._prepare_replay(_track))
			# SFX
			await self.session.play_sfx(SFX.CORRECT, restore=False)  # restore を False にして解答できないままにする
			await asyncio.sleep(0.5)

			# 答えの楽曲を再生する (終了時間を None にして最後まで再生する)
			logger.debug("- 正解後再生開始")
			# ボタンが既に押されて進行要求済みの場合はリプレイを再生しない
			if not self.session.is_question_active(q_number):
				logger.debug("- 次へ進む要求済みのためリプレイをスキップ")
				replay_task.cancel()
				return
			try:
				_position, _volume = await replay_task
				if not self.session.is_question_active(q_number):
					logger.debug("- 次へ進む要求済みのためリプレイをスキップ")
					return
				logger.info("Play Position: %s", _position)
				logger.debug("Resuming track: %s at %s", _track.uri, _position)
				await self.session.pl.play(_track, start=_position, volume=_volume, paused=False)
			except Exception:
				logger.exception("正解後の楽曲再生に失敗しました")
				if self.session.is_question_active(q_number):
					self.session.NEXT.set()


class QuizAnswerButtonView(discord.ui.DesignerView):
	"""問題表示メッセージ用の永続ビュー (パネル表示と解答・スキップボタン)"""

	def __init__(self, session_id: int, panel: Panel) -> None:
		self.session_id = session_id
		self.session = quiz_session_manager.get_session(session_id)
		if self.session is None:
			logger.error("%s.session is None", self.__class__.__name__)

		self.panel = panel
		self.show_controls = True
		self.listen_url: str | None = None

		# 解答ボタン
		self.answer_button = discord.ui.Button(style=discord.ButtonStyle.green, label=t("view.q.answer_button.label"), emoji="💭")
		self.answer_button.callback = self.answer_button_callback

		# 問題スキップボタン
		self.skip_button = discord.ui.Button(style=discord.ButtonStyle.gray, label=t("view.q.skip_button.label"), emoji="⏭️")
		self.skip_button.callback = self.skip_button_callback
		if self.session is not None and self.session.progression_mode is Mode.VOTE:
			self.skip_button.label += f" (0/{len(self.session.roster.players)})"

		super().__init__(timeout=None)
		self._render()

	def _render(self) -> None:
		"""現在のパネルとボタン状態からビューを組み立てる"""
		self.clear_items()
		controls: list[discord.ui.ActionRow] = []
		if self.show_controls:
			controls.append(discord.ui.ActionRow(self.answer_button, self.skip_button))
		elif self.listen_url:
			listen_button = link_button(t("view.q.listen_button.label"), self.listen_url, emoji="🎧")
			if listen_button is not None:
				controls.append(discord.ui.ActionRow(listen_button))
		self.add_item(panel_container(self.panel, controls=controls))

	def _reset_controls(self) -> None:
		"""次の問題に向けてスキップボタンの票数表示を初期化する"""
		self.skip_button.label = t("view.q.skip_button.label")
		session = quiz_session_manager.get_session(self.session_id)
		if session is not None and session.progression_mode is Mode.VOTE:
			self.skip_button.label += f" (0/{len(session.roster.players)})"
		self.listen_url = None

	def update_panel(
		self,
		panel: Panel,
		*,
		show_controls: bool | None = None,
		reset_controls: bool = False,
		listen_url: str | None = MISSING,
	) -> None:
		"""表示するパネルを更新する"""
		self.panel = panel
		if show_controls is not None:
			self.show_controls = show_controls
		if reset_controls:
			self._reset_controls()
		if listen_url is not MISSING:
			self.listen_url = listen_url
		self._render()

	# 解答ボタン
	async def answer_button_callback(self, interaction: discord.Interaction) -> None:
		logger.debug(f"解答ボタンクリック: {self.session_id}")

		if interaction.user is None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=(await DebugLogger.report_internal_error(f"{self.__class__.__name__}.interaction.user is None"))
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# セッションを取得し直す
		self.session = quiz_session_manager.get_session(self.session_id)

		# セッションが存在するかチェック
		if self.session is None:
			# セッションが見つからない場合はエラーメッセージを送信する
			await interaction.respond(
				view=panel_view(PanelTemplates.error(description=t("view.q.skip_button.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 解答が確定済みの場合は「次の問題へ」として処理する (次ボタンの編集が反映されなかった場合の復帰)
		if await _try_advance_resolved(self.session, interaction):
			return

		# 受付登録・defer・再生停止&解答セレクター送信は raise_hand 内で行う
		await self.session.raise_hand(interaction, interaction.user.id)

	# スキップボタン
	async def skip_button_callback(self, interaction: discord.Interaction) -> None:  # noqa: PLR0911, PLR0915
		logger.debug(f"スキップボタンクリック: {self.session_id}")

		if interaction.user is None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=(await DebugLogger.report_internal_error(f"{self.__class__.__name__}.interaction.user is None"))
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# セッションを取得し直す
		self.session = quiz_session_manager.get_session(self.session_id)

		# セッションが存在するかチェック
		if self.session is None:
			# セッションが見つからない場合はエラーメッセージを送信する
			await interaction.respond(
				view=panel_view(PanelTemplates.error(description=t("view.q.skip_button.session_not_found"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 解答が確定済みの場合は「次の問題へ」として処理する (次ボタンの編集が反映されなかった場合の復帰)
		if await _try_advance_resolved(self.session, interaction):
			return

		q_number = self.session.current_q_number

		# 楽曲を再生していない場合はエラーメッセージを返す (モード共通)
		if self.session.pl.current is None:
			await interaction.respond(
				view=panel_view(PanelTemplates.error(description=t("view.q.skip_button.not_playing"))),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 解答ができない状態の場合はエラーメッセージを送信する (モード共通)
		if not self.session.can_answered or self.session.answering_player is not None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.warning(
						description=t("view.q.skip_button.cannot_skipped"),
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return

		# 投票モード: 参加者全員が投票できる (過半数で可決)
		if self.session.progression_mode is Mode.VOTE:
			if not self.session.roster.is_joined(interaction.user.id):
				await interaction.response.send_message(
					view=panel_view(PanelTemplates.error(description=t("view.q.skip_button.not_joined"))),
					ephemeral=True,
					delete_after=3,
				)
				return
			vote_progression = self.session.vote_progression
			if vote_progression is None:
				await interaction.response.send_message(
					view=panel_view(
						PanelTemplates.internal_error(
							error_code=await DebugLogger.report_internal_error("skip_button: vote_progression is None")
						)
					),
					ephemeral=True,
					delete_after=3,
				)
				return
			vote_progression.vote(Action.SKIP, interaction.user.id, self.session.roster)
			players = len(self.session.roster.players)
			votes = vote_progression.votes(Action.SKIP)
			self.skip_button.label = t("view.q.skip_button.label") + f" ({votes}/{players})"
			if not vote_progression.should_advance(Action.SKIP, players):
				try:
					await interaction.response.edit_message(view=self)
				except discord.errors.NotFound:
					pass
				return
		# 主催者モード: クイズのオーナーだけがこのボタンを押せるようにする (owner 未解決でも owner_id で判定する)
		else:
			if self.session.roster.owner_id != interaction.user.id:
				await interaction.respond(
					view=panel_view(
						PanelTemplates.error(
							description=t("view.q.skip_button.do_not_have_permission"),
						)
					),
					ephemeral=True,
					delete_after=3,
				)
				return

			# クリックしたプレイヤーを取得
			pl = await self.session.get_player(interaction.user.id)

			# クイズに参加していないユーザーがクリックした場合はエラーメッセージを返す
			if pl is None:
				await interaction.followup.send(
					view=panel_view(PanelTemplates.error(description=t("view.q.skip_button.not_joined"))),
					ephemeral=True,
					delete_after=3,
				)
				return

		# 解答ができない状態にする
		self.session.can_answered = False
		self.session.q_resolved = True
		# 背後で SFX.A が鳴っている場合に備え、SFX終了時の問題曲復帰を無効化する
		self.session.restore_track_after_sfx = False
		# 問題ごとの結果に「正解者なし」を記録する (正解済みの場合は上書きしない)
		self.session.q_results.setdefault(self.session.current_q_number, None)
		self.session.mark_question_skipped()

		# 通知メッセージを表示させるために問題終了後の待機時間を4秒にする
		self.session.q_wait_seconds = 4

		# 通知メッセージに情報を表示するために再生している楽曲を保持する
		pl_current = self.session.pl.current

		# トラックを取得
		_track = pl_current
		_title = escape_markdown(self.session.format_track_title(_track, with_author=True))
		_panel = self.session.set_track_artwork(
			PanelTemplates.info(
				title=t("msg.q.skip.title"),
				description=t("msg.q.skip.description", _title),
				icon="⏭️",
			),
			_track,
		)
		_panel = self.session.set_footer_track_info(_panel, _track)

		# 通知メッセージを送信する
		await interaction.response.defer()
		listen_url = await self.session.resolve_track_link_url(_track)
		# リプレイ終了は次ボタン待ちにする (自然終了での自動進行を防ぐ。早押しを検知できるよう先に立てる)
		await self.session.announce_result_with_next(_panel, listen_url=listen_url)
		# ボタンが既に押されて進行要求済みの場合はフッター更新とリプレイを行わない
		if not self.session.is_question_active(q_number):
			logger.debug("- 次へ進む要求済みのためリプレイをスキップ")
			return
		# サビ解析状況は表示を待たせず、完了後にフッターへ追記する
		self.session.schedule_analysis_footer(_panel, _track)

		# 答えの楽曲を再生する
		# ソースが YouTube の場合は Backend API からリプレイ回数が最も多い部分を取得してそこから再生する
		if self.session.pl.current is not None and self.session.pl.current.uri is not None:
			logger.debug("- スキップ後再生開始")
			try:
				_position = await self.session.resolve_chorus_position(pl_current)
				volume = self.session.PL_VOLUME
				if not self.session.is_question_active(q_number):
					logger.debug("- 次へ進む要求済みのためリプレイをスキップ")
					return
				logger.info("Play Position: %s", _position)
				logger.debug("Resuming track (Skip): %s at %s", pl_current.uri, _position)
				await self.session.pl.play(pl_current, start=_position, volume=volume, paused=False)
			except Exception:
				logger.exception("スキップ後の楽曲再生に失敗しました")
				if self.session.is_question_active(q_number):
					self.session.NEXT.set()
