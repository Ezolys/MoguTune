import logging
import re
import traceback
from typing import get_args

import discord
from discord.ext import commands
from pycord.localizer import Locale, t

from mogutune.components import PanelTemplates, panel_view
from mogutune.debug_logger import DebugLogger
from mogutune.localizations import Localization
from mogutune.quiz import prepare_play, quiz_session_manager
from mogutune.quiz.prepare import PLAYBACK_MODES
from mogutune.quiz.start_modal import QuizStartModal
from mogutune.storage import storage
from mogutune.url_query_labels import get_url_autocomplete_choice

logger = logging.getLogger(__name__)

AUTOCOMPLETE_LABEL_MAX = 100
"""オートコンプリートの選択肢ラベルの最大文字数"""


class QuizCommands(discord.Cog):
	def __init__(self, bot: discord.Bot) -> None:
		self.bot = bot

	preset_list: list
	preset_choices: dict[str, list[discord.OptionChoice]]

	async def load_presets(self, i18n: Localization) -> None:
		logger.info("プレイリストプリセットを読み込み")
		self.i18n = i18n

		# データベースから最新のプリセットを取得して整形する
		presets = await storage.list_presets(limit=100)
		self.preset_list = presets

		# 各言語の OptionChoice のリストを作成
		self.preset_choices = {}
		for lang_code in get_args(Locale):
			self.preset_choices[lang_code] = []
			for info in self.preset_list:
				title = ""
				desc = ""
				title_desc = ""
				if info.get("title_" + lang_code) is not None and info.get("description_" + lang_code) is not None:
					title = info.get("title_" + lang_code)
					desc = info.get("description_" + lang_code)
				else:
					title = info.get("title_" + "en-GB")
					desc = info.get("description_" + "en-GB")
				# 説明文が設定されていない場合はセパレーターを除いてタイトルのみにする
				title_desc = f"{title} | {desc}" if desc != "" and desc is not None else title
				# URL が設定されている場合のみ一覧へ追加する
				if "url" in info and info.get("url") is not None:
					self.preset_choices[lang_code].append(
						discord.OptionChoice(
							name=f"[{i18n.translate(text='cmd.play.query_preset', lang=lang_code)}] " + title_desc,
							value=info.get("url"),
						)
					)

	async def get_presets(self, ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
		"""プリセットとサーバーに登録されたお気に入りプレイリストをDiscordのコマンドオプションの選択肢として取得する"""
		# 入力内容が0文字の場合のみ一覧を返す
		# インタラクションの言語に合わせて一覧を取得する 存在しない場合は英語のを返す
		if ctx.value == "":
			# キャッシュのリストを直接変更しないようコピーしてからプレイリストを追加する
			choices = list(self.preset_choices.get(ctx.interaction.locale or "en-GB", self.preset_choices["en-GB"]))
			# サーバーに登録されたお気に入りプレイリストを追加する (value は `playlist:<id>` 形式)
			guild_id = ctx.interaction.guild_id
			if guild_id is not None:
				docs = await storage.list_playlists(guild_id, limit=100)
				lang = str(ctx.interaction.locale) if ctx.interaction.locale else "en-GB"
				for info in docs:
					name = info.get("name", "")
					desc = info.get("description", "")
					title_desc = f"{name} | {desc}" if isinstance(desc, str) and desc != "" else name
					label = f"[{self.i18n.translate(text='cmd.play.query_preset', lang=lang)}] " + title_desc
					if len(label) > AUTOCOMPLETE_LABEL_MAX:
						label = label[:AUTOCOMPLETE_LABEL_MAX]
					choices.append(discord.OptionChoice(name=label, value="playlist:" + str(info.get("_id", ""))))
			return choices
		choice = get_url_autocomplete_choice(ctx.value, str(ctx.interaction.locale) if ctx.interaction else None)
		if choice is not None:
			label, value = choice
			return [discord.OptionChoice(name=label, value=value)]
		return []

	@commands.message_command()
	@discord.guild_only()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def play_context_menu(self, ctx: discord.ApplicationContext, message: discord.Message) -> None:
		# メッセージからURLを抽出
		url_pattern = r"https?://[\w/:%#\$&\?\(\)~\.=\+\-]+"
		match = re.search(url_pattern, message.content)
		await ctx.response.send_modal(QuizStartModal(default_url=match.group(0) if match else ""))

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def play(
		self,
		ctx: discord.ApplicationContext,
		query: discord.Option(str, required=False, autocomplete=get_presets),  # pyright: ignore[reportInvalidTypeForm]
		# preset: discord.Option(
		# 	str,
		# 	required=False,
		# 	autocomplete=get_presets,
		# ),  # pyright: ignore[reportInvalidTypeForm]
		q_count: discord.Option(int, min_value=1, max_value=50, required=False, default=10),  # pyright: ignore[reportInvalidTypeForm]
		playback_mode: discord.Option(str, choices=list(PLAYBACK_MODES), required=False, default="intro"),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		if ctx.guild is None:
			logger.error("Guild is None")
			await ctx.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=await DebugLogger.report_internal_error("QuizCommands.play - ctx.guild is None")
					)
				)
			)
			return
		if ctx.channel is None:
			logger.error("Channel is None")
			await ctx.respond(
				view=panel_view(
					PanelTemplates.internal_error(
						error_code=await DebugLogger.report_internal_error("QuizCommands.play - ctx.channel is None")
					)
				)
			)
			return

		# URLが指定されていない場合はモーダルを表示
		if not query:
			await ctx.response.send_modal(QuizStartModal(default_q_count=q_count, default_playback_mode=playback_mode))
			return

		# クイズを開始
		await prepare_play(ctx.interaction, ctx.user, ctx.guild, query, q_count, playback_mode=playback_mode)

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def end(self, ctx: discord.ApplicationContext) -> None:
		if ctx.guild is None:
			logger.error("Guild is None")
			msg = "Guild is None"
			raise RuntimeError(msg)

		session = quiz_session_manager.get_session(ctx.guild.id)
		if session:
			# 実行者がクイズの主催者かチェック (owner 未設定の準備中でも fail-closed にする)
			owner_id = session.owner.id if session.owner is not None else session.roster.owner_id
			if owner_id != ctx.user.id:
				await ctx.respond(
					view=panel_view(
						PanelTemplates.error(
							description=t("cmd.end.do_not_have_permission"),
						)
					),
					ephemeral=True,
				)
				return
			# クイズを強制終了する
			await session.end()
			await ctx.respond(
				view=panel_view(PanelTemplates.success(description=t("cmd.end.ended", ctx.guild.get_channel(session.channel_id).mention))),
				ephemeral=True,
			)
		else:
			# セッションはないがVCに残留接続がある場合は救済切断する (準備失敗時の居座り対策)
			voice_client = ctx.guild.voice_client
			if voice_client is not None:
				pending_owner = quiz_session_manager.get_pending_owner(ctx.guild.id)
				guild_permissions = getattr(ctx.user, "guild_permissions", None)
				if pending_owner != ctx.user.id and not (guild_permissions is not None and guild_permissions.manage_guild):
					await ctx.respond(
						view=panel_view(
							PanelTemplates.error(
								description=t("cmd.end.do_not_have_permission"),
							)
						),
						ephemeral=True,
					)
					return
				try:
					await voice_client.disconnect()
				except Exception:
					logger.exception("残留VC接続の切断に失敗")
					await ctx.respond(
						view=panel_view(
							PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))
						),
						ephemeral=True,
					)
					return
				await ctx.respond(
					view=panel_view(PanelTemplates.success(description=t("cmd.end.stale_disconnected"))),
					ephemeral=True,
				)
			else:
				await ctx.respond(
					view=panel_view(PanelTemplates.error(description=t("cmd.end.quiz_not_started"))),
					ephemeral=True,
				)


def setup(bot: discord.Bot) -> None:
	bot.add_cog(QuizCommands(bot))
