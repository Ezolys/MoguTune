import datetime
import logging
import traceback
from os import getenv

import discord
from discord.ext import commands
from mogutune_core import ranking
from mogutune_core.models import Player
from pycord.localizer import t

from mogutune import leaderboard
from mogutune.about import collect_backend_lines, format_backend_field
from mogutune.app import App
from mogutune.client import client
from mogutune.components import PanelTemplates, link_button, panel_view
from mogutune.debug_logger import DebugLogger
from mogutune.quiz import quiz_session_manager
from mogutune.quiz.results import LIST_MAX_CHARS, rank_icon, truncate_lines

logger = logging.getLogger(__name__)


class GeneralCommands(discord.Cog):
	def __init__(self, bot: discord.Bot) -> None:
		self.bot = bot

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(administrator=True)
	@commands.cooldown(2, 5)
	async def ping(self, ctx: discord.ApplicationContext) -> None:
		ping = round(client.latency * 1000)
		await ctx.respond(view=panel_view(PanelTemplates.success(title="Ping", description=t("cmd.ping.result", ping))))

	@commands.slash_command()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def about(self, ctx: discord.ApplicationContext) -> None:
		try:
			description = (
				f"**Version**\n`{App.VERSION_STRING}` (`{App.get_git_commit_hash()[0:7]}`)\n\n"
				f"**Backends**\n{format_backend_field(await collect_backend_lines(list(client.sl_client.nodes)))}\n\n"
				"**Developer**\n"
				f"- {App.DEVELOPER_NAME}"
			)
			panel = PanelTemplates.info(title=App.NAME, description=description, icon="", colour=discord.Colour.blue())
			panel.thumbnail_url = client.user.display_avatar.url
			panel.footer = App.COPYRIGHT
			buttons = [
				button
				for button in (
					link_button("Website", App.DEVELOPER_WEBSITE_URL),
					link_button("Twitter", App.DEVELOPER_TWITTER_URL),
				)
				if button is not None
			]
			controls = [discord.ui.ActionRow(*buttons)] if buttons else []
			await ctx.respond(view=panel_view(panel, controls=controls))
		except Exception:
			logger.error(traceback.format_exc())
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc())))
			)

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def sessions(self, ctx: discord.ApplicationContext) -> None:
		try:
			active_sessions = len(quiz_session_manager.sessions)
			max_sessions = int(getenv("MAX_SESSIONS", "0"))
			logger.info(getenv("MAX_SESSIONS"))

			limit_str = t("cmd.sessions.result.limit_none")
			if max_sessions > 0:
				limit_str = f"{max_sessions}"

			now = int(datetime.datetime.now().timestamp())

			description = (
				f"{t('cmd.sessions.result.last_update')}: <t:{now}:f> (<t:{now}:R>)\n\n"
				f"**{t('cmd.sessions.result.current')}**: `{active_sessions}` / `{limit_str}`"
			)
			await ctx.respond(
				view=panel_view(PanelTemplates.info(title=t("cmd.sessions.result.title"), description=description, icon="📊"))
			)
		except Exception:
			logger.error(traceback.format_exc())
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc())))
			)

	async def _leaderboard_lines(self, guild: discord.Guild, entries: list[leaderboard.LeaderboardEntry]) -> list[str]:
		"""リーダーボードの表示行を生成する (順位付けは core のランキングロジックを再利用する)"""
		ranked = ranking.build_ranking([Player(id=e.user_id, point=e.correct) for e in entries])
		entry_by_id = {e.user_id: e for e in entries}
		lines: list[str] = []
		for rank_entry in ranked:
			entry = entry_by_id[rank_entry.player_id]
			member: discord.Member | None = await guild.get_or_fetch(discord.Member, entry.user_id)
			name = (member.mention or member.display_name) if member is not None else str(entry.user_id)
			lines.append(
				t(
					"cmd.leaderboard.result.line",
					rank_icon(rank_entry.rank),
					name,
					entry.correct,
					f"{leaderboard.accuracy_percent(entry.correct, entry.questions):.1f}",
				)
			)
		return lines

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def leaderboard(
		self,
		ctx: discord.ApplicationContext,
		limit: discord.Option(int, min_value=1, max_value=25, required=False, default=10),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""このサーバーのクイズのリーダーボードを表示する"""
		assert ctx.guild_id is not None  # noqa: S101
		assert ctx.guild is not None  # noqa: S101
		try:
			entries = await leaderboard.fetch_top(ctx.guild_id, limit)
			if not entries:
				await ctx.respond(
					view=panel_view(
						PanelTemplates.info(
							title=t("cmd.leaderboard.result.title"),
							description=t("cmd.leaderboard.result.empty"),
							icon="🏆",
						)
					)
				)
				return

			kept, omitted = truncate_lines(await self._leaderboard_lines(ctx.guild, entries), LIST_MAX_CHARS)
			if omitted:
				kept.append(t("msg.q.others", omitted))

			await ctx.respond(
				view=panel_view(
					PanelTemplates.info(
						title=t("cmd.leaderboard.result.title"),
						description="\n".join(kept),
						icon="🏆",
					)
				)
			)
		except Exception:
			logger.error(traceback.format_exc())
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc())))
			)

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(send_messages=True)
	@commands.cooldown(2, 5)
	async def stats(self, ctx: discord.ApplicationContext) -> None:
		"""あなたのクイズ統計を表示する"""
		assert ctx.guild_id is not None  # noqa: S101
		try:
			rank, entry = await leaderboard.fetch_rank(ctx.guild_id, ctx.user.id)
			if entry is None:
				await ctx.respond(
					view=panel_view(
						PanelTemplates.info(
							title=t("cmd.stats.result.title"),
							description=t("cmd.stats.result.no_record"),
							icon="📊",
						)
					),
					ephemeral=True,
				)
				return

			description = "\n".join(
				[
					f"**{t('cmd.stats.result.rank')}**: {t('cmd.stats.result.rank_value', rank)}",
					f"**{t('cmd.stats.result.correct')}**: `{entry.correct}`",
					f"**{t('cmd.stats.result.questions')}**: `{entry.questions}`",
					f"**{t('cmd.stats.result.accuracy')}**: `{leaderboard.accuracy_percent(entry.correct, entry.questions):.1f}%`",
					f"**{t('cmd.stats.result.quizzes')}**: `{entry.quizzes}`",
				]
			)
			await ctx.respond(
				view=panel_view(PanelTemplates.info(title=t("cmd.stats.result.title"), description=description, icon="📊")),
				ephemeral=True,
			)
		except Exception:
			logger.error(traceback.format_exc())
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))),
				ephemeral=True,
			)


def setup(bot: discord.Bot) -> None:
	bot.add_cog(GeneralCommands(bot))
