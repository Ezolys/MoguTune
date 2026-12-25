# Copyright (c) 2026 Milkeyyy

"""クイズ終了後のフィードバック送信 UI"""

import logging
import math
import time
from dataclasses import dataclass

import discord
from pycord.localizer import t

from mogutune.chorus import YTMostReplayedAPI
from mogutune.components import Panel, PanelTemplates, panel_container, panel_view
from mogutune.text_safety import escape_markdown

logger = logging.getLogger(__name__)

FEEDBACK_RATE_WINDOW_SECONDS = 30.0
"""フィードバック送信のレート制限ウィンドウ (秒)"""
FEEDBACK_RATE_MAX = 5
"""同一ユーザーがウィンドウ内に送信できる最大回数"""
_FEEDBACK_RATE_MAP_MAX = 1024
FEEDBACK_DIRECT_MAX = 25
"""モーダル内のドロップダウンに直接表示できる最大問題数 (Discord の Select 上限)"""
FEEDBACK_PAGE_SIZE = 25
"""問題選択ビューの1ページあたりの問題数"""
_OPTION_LABEL_MAX_LENGTH = 100
"""SelectOption のラベル最大文字数"""
_last_feedback_at: dict[int, list[float]] = {}
"""ユーザーID → ウィンドウ内のフィードバック送信時刻 (time.monotonic)"""


@dataclass(frozen=True)
class FeedbackTrack:
	"""フィードバック対象として保持する問題のスナップショット"""

	number: int
	display_title: str
	title: str
	author: str | None
	uri: str | None
	identifier: str | None
	video_id: str | None
	source_name: str


def _truncate(text: str, max_length: int = _OPTION_LABEL_MAX_LENGTH) -> str:
	"""1行に整形しつつ指定文字数以下へ切り詰める"""
	normalized = " ".join(text.split())
	if len(normalized) <= max_length:
		return normalized
	return normalized[: max_length - 1] + "…"


def _question_options(tracks: list[FeedbackTrack], page: int) -> list[discord.SelectOption]:
	"""指定ページの問題を SelectOption の一覧へ変換する"""
	start = page * FEEDBACK_PAGE_SIZE
	end = start + FEEDBACK_PAGE_SIZE
	return [
		discord.SelectOption(
			label=_truncate(f"{track.number}. {track.display_title}"),
			value=str(track.number),
		)
		for track in tracks[start:end]
	]


def _find_track(tracks: list[FeedbackTrack], number: int) -> FeedbackTrack | None:
	"""問題番号からスナップショットを取得する"""
	for track in tracks:
		if track.number == number:
			return track
	return None


def _feedback_rate_ok(user_id: int) -> bool:
	"""フィードバックのレート制限を判定し、許可なら送信時刻を記録して True を返す"""
	now = time.monotonic()
	recent = [ts for ts in _last_feedback_at.get(user_id, []) if now - ts < FEEDBACK_RATE_WINDOW_SECONDS]
	if len(recent) >= FEEDBACK_RATE_MAX:
		_last_feedback_at[user_id] = recent
		return False
	recent.append(now)
	_last_feedback_at[user_id] = recent
	if len(_last_feedback_at) > _FEEDBACK_RATE_MAP_MAX:
		for uid, timestamps in list(_last_feedback_at.items()):
			if not timestamps or now - timestamps[-1] >= FEEDBACK_RATE_WINDOW_SECONDS:
				del _last_feedback_at[uid]
	return True


async def _send_error(interaction: discord.Interaction, description: str) -> None:
	"""エラーを ephemeral で返す (未応答なら応答、応答済みなら followup)"""
	try:
		view = panel_view(PanelTemplates.error(description=description))
		if interaction.response.is_done():
			await interaction.followup.send(view=view, ephemeral=True)
		else:
			await interaction.response.send_message(view=view, ephemeral=True)
	except Exception:
		logger.debug("フィードバックのエラー応答送信に失敗しました", exc_info=True)


class QuizFeedbackModal(discord.ui.DesignerModal):
	"""フィードバック入力モーダル (問題選択・報告種別・詳細)"""

	def __init__(
		self,
		*,
		query: str,
		guild_id: int,
		channel_id: int | None,
		tracks: list[FeedbackTrack],
		selected_track: FeedbackTrack | None = None,
	) -> None:
		super().__init__(title=t("view.q.feedback.modal_title"))
		self.query = query
		self.guild_id = guild_id
		self.channel_id = channel_id
		self.tracks = tracks
		self.selected_track = selected_track

		if selected_track is None:
			self.question_select = discord.ui.Select(
				placeholder=t("view.q.feedback.question.placeholder"),
				options=_question_options(tracks, 0),
				min_values=1,
				max_values=1,
			)
			self.add_item(discord.ui.TextDisplay(t("view.q.feedback.privacy_notice")))
			self.add_item(discord.ui.Label(t("view.q.feedback.question.label"), self.question_select))
		else:
			self.question_select = None
			target = t(
				"view.q.feedback.target_line",
				str(selected_track.number),
				escape_markdown(selected_track.display_title),
			)
			self.add_item(discord.ui.TextDisplay(f"{target}\n{t('view.q.feedback.privacy_notice')}"))

		self.report_type = discord.ui.RadioGroup(
			options=[
				discord.RadioGroupOption(label=t("view.q.feedback.type.title"), value="title"),
				discord.RadioGroupOption(label=t("view.q.feedback.type.chorus"), value="chorus"),
				discord.RadioGroupOption(label=t("view.q.feedback.type.other"), value="other"),
			],
			required=True,
		)
		self.add_item(discord.ui.Label(t("view.q.feedback.type.label"), self.report_type))

		self.details = discord.ui.InputText(
			style=discord.InputTextStyle.paragraph,
			placeholder=t("view.q.feedback.details.placeholder"),
			min_length=1,
			max_length=1000,
			required=True,
		)
		self.add_item(discord.ui.Label(t("view.q.feedback.details.label"), self.details))

	async def callback(self, interaction: discord.Interaction) -> None:  # noqa: PLR0911
		try:
			track = self.selected_track
			if track is None:
				values = self.question_select.values if self.question_select is not None else []
				if not values:
					await _send_error(interaction, t("view.q.feedback.invalid_question"))
					return
				try:
					number = int(values[0])
				except ValueError:
					await _send_error(interaction, t("view.q.feedback.invalid_question"))
					return
				track = _find_track(self.tracks, number)
				if track is None:
					await _send_error(interaction, t("view.q.feedback.invalid_question"))
					return

			report_type = self.report_type.value
			details = (self.details.value or "").strip()
			if not details:
				await _send_error(interaction, t("view.q.feedback.empty_message"))
				return
			if report_type not in {"title", "chorus", "other"}:
				await _send_error(interaction, t("view.q.feedback.failed"))
				return

			user = interaction.user
			if user is None:
				await _send_error(interaction, t("view.q.feedback.failed"))
				return

			if not _feedback_rate_ok(user.id):
				await _send_error(interaction, t("view.q.feedback.cooldown"))
				return

			payload = {
				"type": report_type,
				"guild_id": self.guild_id,
				"channel_id": self.channel_id,
				"user_id": user.id,
				"user_name": user.name,
				"query": self.query,
				"question_number": track.number,
				"question_total": len(self.tracks),
				"video_id": track.video_id,
				"uri": track.uri,
				"source_name": track.source_name,
				"reported_title": track.title,
				"reported_author": track.author,
				"message": details,
			}

			await interaction.response.defer(ephemeral=True)
			ok = await YTMostReplayedAPI.send_feedback(payload)
			panel = (
				PanelTemplates.success(description=t("view.q.feedback.sent"))
				if ok
				else PanelTemplates.error(description=t("view.q.feedback.failed"))
			)
			await interaction.followup.send(view=panel_view(panel), ephemeral=True)
		except Exception:
			logger.exception("フィードバック送信処理に失敗しました")
			await _send_error(interaction, t("view.q.feedback.failed"))


class QuizFeedbackQuestionSelectView(discord.ui.DesignerView):
	"""26問以上の場合に問題を選ぶための一時ビュー"""

	def __init__(
		self,
		*,
		query: str,
		guild_id: int,
		channel_id: int | None,
		tracks: list[FeedbackTrack],
	) -> None:
		self.query = query
		self.guild_id = guild_id
		self.channel_id = channel_id
		self.tracks = tracks
		self.page = 0
		self.total_pages = max(1, math.ceil(len(tracks) / FEEDBACK_PAGE_SIZE))

		self.question_select = discord.ui.Select(
			placeholder=t("view.q.feedback.question.placeholder"),
			options=_question_options(tracks, 0),
			min_values=1,
			max_values=1,
		)
		self.question_select.callback = self.question_select_callback

		if self.total_pages > 1:
			self.prev_button = discord.ui.Button(style=discord.ButtonStyle.secondary, label=t("view.q.feedback.prev_button"), disabled=True)
			self.prev_button.callback = self.prev_button_callback
			self.page_button = discord.ui.Button(style=discord.ButtonStyle.secondary, disabled=True)
			self.page_button.label = t("view.q.feedback.page_label", "1", str(self.total_pages))
			self.next_button = discord.ui.Button(style=discord.ButtonStyle.secondary, label=t("view.q.feedback.next_button"))
			self.next_button.callback = self.next_button_callback

		super().__init__(timeout=300)
		self._render()

	@property
	def _panel(self) -> Panel:
		"""問題選択用のパネルを返す"""
		description = t("view.q.feedback.select_question.description") + "\n\n" + t("view.q.feedback.privacy_notice")
		return PanelTemplates.info(title=t("view.q.feedback.select_question.title"), description=description, icon="📝")

	def _render(self) -> None:
		"""現在ページの問題選択ビューを組み立てる"""
		self.clear_items()
		rows = [discord.ui.ActionRow(self.question_select)]
		if self.total_pages > 1:
			self.prev_button.disabled = self.page == 0
			self.next_button.disabled = self.page >= self.total_pages - 1
			self.page_button.label = t("view.q.feedback.page_label", str(self.page + 1), str(self.total_pages))
			rows.append(discord.ui.ActionRow(self.prev_button, self.page_button, self.next_button))
		self.add_item(panel_container(self._panel, controls=rows))

	async def question_select_callback(self, interaction: discord.Interaction) -> None:
		values = self.question_select.values
		if not values:
			return
		try:
			number = int(values[0])
		except ValueError:
			await _send_error(interaction, t("view.q.feedback.invalid_question"))
			return
		track = _find_track(self.tracks, number)
		if track is None:
			await _send_error(interaction, t("view.q.feedback.invalid_question"))
			return
		modal = QuizFeedbackModal(
			query=self.query,
			guild_id=self.guild_id,
			channel_id=self.channel_id,
			tracks=self.tracks,
			selected_track=track,
		)
		await interaction.response.send_modal(modal)

	async def _show_page(self, interaction: discord.Interaction) -> None:
		"""現在ページの問題とページ操作を表示する"""
		self.question_select.options = _question_options(self.tracks, self.page)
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
		if self.page < self.total_pages - 1:
			self.page += 1
		await self._show_page(interaction)


if __name__ == "__main__":
	# 5回連続は許可、6回目は拒否される
	_last_feedback_at.clear()
	assert all(_feedback_rate_ok(1) for _ in range(FEEDBACK_RATE_MAX))  # noqa: S101
	assert not _feedback_rate_ok(1)  # noqa: S101
	# ユーザーごとに独立している
	assert _feedback_rate_ok(2)  # noqa: S101
	# ウィンドウ経過後は再び許可される
	_last_feedback_at[1] = [time.monotonic() - FEEDBACK_RATE_WINDOW_SECONDS - 1.0] * FEEDBACK_RATE_MAX
	assert _feedback_rate_ok(1)  # noqa: S101
	# マップ上限超過時に古いエントリが掃除される
	_last_feedback_at.clear()
	_old = time.monotonic() - FEEDBACK_RATE_WINDOW_SECONDS - 1.0
	for _uid in range(_FEEDBACK_RATE_MAP_MAX + 1):
		_last_feedback_at[_uid] = [_old]
	assert _feedback_rate_ok(99999)  # noqa: S101
	assert len(_last_feedback_at) == 1  # noqa: S101
	_last_feedback_at.clear()
	print("feedback self-check passed")  # noqa: T201
