# Copyright (c) 2026 Milkeyyy

"""クイズ開始モーダル"""

import discord
from pycord.localizer import t

from mogutune.components import PanelTemplates, panel_view
from mogutune.debug_logger import DebugLogger
from mogutune.quiz.prepare import PLAYBACK_MODES, prepare_play

Q_COUNT_MIN = 1
Q_COUNT_MAX = 50
DEFAULT_Q_COUNT = 10


def _parse_q_count(raw: str | None) -> int | None:
	"""問題数の入力値を 1〜50 の整数へ変換する (不正なら None)"""
	try:
		q_count = int((raw or "").strip())
	except ValueError:
		return None
	if not Q_COUNT_MIN <= q_count <= Q_COUNT_MAX:
		return None
	return q_count


class QuizStartModal(discord.ui.DesignerModal):
	"""URLと問題数を入力してクイズを開始するモーダル"""

	def __init__(
		self,
		*,
		default_url: str = "",
		default_q_count: int = DEFAULT_Q_COUNT,
		default_playback_mode: str = "intro",
	) -> None:
		super().__init__(title=t("cmd.play.modal.title"))
		if default_playback_mode not in PLAYBACK_MODES:
			default_playback_mode = "intro"

		self.url_input = discord.ui.InputText(
			style=discord.InputTextStyle.short,
			placeholder=t("cmd.play.modal.url_placeholder"),
			value=default_url or None,
			required=True,
		)
		self.add_item(discord.ui.Label(t("cmd.play.modal.url_label"), self.url_input))

		self.q_count_input = discord.ui.InputText(
			style=discord.InputTextStyle.short,
			value=str(default_q_count),
			min_length=1,
			max_length=2,
			required=True,
		)
		self.add_item(discord.ui.Label(t("cmd.play.modal.q_count_label"), self.q_count_input))

		self.playback_mode = discord.ui.RadioGroup(
			options=[
				discord.RadioGroupOption(
					label=t(f"cmd.play.modal.playback_mode.{mode}"),
					value=mode,
					default=mode == default_playback_mode,
				)
				for mode in PLAYBACK_MODES
			],
			required=True,
		)
		self.add_item(discord.ui.Label(t("cmd.play.modal.playback_mode_label"), self.playback_mode))

	async def callback(self, interaction: discord.Interaction) -> None:
		url = (self.url_input.value or "").strip()
		if not url:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("cmd.play.modal.empty_url"))),
				ephemeral=True,
			)
			return

		q_count = _parse_q_count(self.q_count_input.value)
		if q_count is None:
			await interaction.response.send_message(
				view=panel_view(PanelTemplates.error(description=t("cmd.play.modal.invalid_q_count"))),
				ephemeral=True,
			)
			return

		if interaction.guild is None or not isinstance(interaction.user, discord.Member):
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=await DebugLogger.report_internal_error("QuizStartModal - guild or member is None")
					)
				)
			)
			return

		playback_mode = self.playback_mode.value if self.playback_mode.value in PLAYBACK_MODES else "intro"
		await prepare_play(interaction, interaction.user, interaction.guild, url, q_count, playback_mode=playback_mode)
