# Copyright (c) 2026 Milkeyyy

import asyncio
import datetime
import logging
import traceback

import discord
import sonolink
import uuid_utils as uuid
from discord.ext import commands
from pycord.localizer import t
from sonolink.models import Playable as SonoPlayable
from sonolink.models import Playlist as SonoPlaylist

from mogutune.client import client
from mogutune.components import PanelTemplates, panel_container, panel_view
from mogutune.debug_logger import DebugLogger
from mogutune.playlists import MAX_PLAYLISTS_PER_GUILD, Playlist
from mogutune.quiz.results import paginate_lines
from mogutune.storage import storage
from mogutune.text_safety import escape_markdown
from mogutune.track_adapter import unpack_search
from mogutune.url_query_labels import get_url_autocomplete_choice

logger = logging.getLogger(__name__)

LIST_PAGE_MAX_CHARS = 3800
"""一覧の1ページあたりの最大文字数 (V2 の TextDisplay 合計上限 4000 文字から見出し等の余裕を差し引いた上限)"""
LIST_PAGE_TIMEOUT_S = 120
"""一覧のページ送りのタイムアウト (秒)"""
AUTOCOMPLETE_LABEL_MAX = 100
"""オートコンプリートの選択肢ラベルの最大文字数"""

_playlist_add_locks: dict[int, asyncio.Lock] = {}
"""ギルドごとのプレイリスト追加の直列化ロック (上限・重複チェックと登録の間の競合を防ぐ)"""


class PresetListView(discord.ui.DesignerView):
	"""登録済みプレイリスト一覧のページ送り"""

	def __init__(self, pages: list[str], author_id: int) -> None:
		super().__init__(timeout=LIST_PAGE_TIMEOUT_S)
		self.pages = pages
		self.author_id = author_id
		self.page = 0

		self.prev_button = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="⬅️", disabled=True)
		self.prev_button.callback = self.prev_button_callback
		self.page_button = discord.ui.Button(style=discord.ButtonStyle.secondary, disabled=True)
		self.next_button = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="➡️")
		self.next_button.callback = self.next_button_callback

		self.container = self._render_container()
		self.add_item(self.container)

	async def interaction_check(self, interaction: discord.Interaction) -> bool:
		"""コマンド実行者以外のページ操作を拒否する"""
		if interaction.user is not None and interaction.user.id == self.author_id:
			return True
		await interaction.response.send_message(
			view=panel_view(PanelTemplates.error(description=t("cmd.playlist.list.not_author"))),
			ephemeral=True,
			delete_after=3,
		)
		return False

	def _update_controls(self) -> None:
		"""ページ切り替えボタンの状態を更新する"""
		self.prev_button.disabled = self.page == 0
		self.next_button.disabled = self.page >= len(self.pages) - 1
		self.page_button.label = f"{self.page + 1}/{len(self.pages)}"

	def _render_container(self) -> discord.ui.Container:
		"""現在ページの一覧パネルを組み立てる"""
		self._update_controls()
		panel = PanelTemplates.info(
			title=t("cmd.playlist.list.title"),
			description=self.pages[self.page],
			icon="📋",
		)
		row = discord.ui.ActionRow(self.prev_button, self.page_button, self.next_button)
		return panel_container(panel, controls=[row])

	async def _show_page(self, interaction: discord.Interaction) -> None:
		"""現在のページを表示する"""
		self.clear_items()
		self.container = self._render_container()
		self.add_item(self.container)
		try:
			await interaction.response.edit_message(view=self)
		except discord.errors.NotFound:
			pass

	async def prev_button_callback(self, interaction: discord.Interaction) -> None:
		if self.page > 0:
			self.page -= 1
		await self._show_page(interaction)

	async def next_button_callback(self, interaction: discord.Interaction) -> None:
		if self.page < len(self.pages) - 1:
			self.page += 1
		await self._show_page(interaction)


class PlaylistCommands(discord.Cog):
	def __init__(self, bot: discord.Bot) -> None:
		self.bot = bot

	preset = discord.SlashCommandGroup(
		"preset",
		"お気に入りのプレイリストを登録・管理します。",
		default_member_permissions=discord.Permissions(manage_guild=True),
	)

	async def get_playlists(self, ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
		"""サーバーのプレイリスト一覧を返す (入力内容で名前を絞り込む)"""
		guild_id = ctx.interaction.guild_id
		if guild_id is None:
			return []
		docs = await storage.list_playlists(guild_id, query=ctx.value or None, limit=MAX_PLAYLISTS_PER_GUILD)
		choices: list[discord.OptionChoice] = []
		for doc in docs:
			name = doc.get("name", "")
			desc = doc.get("description", "")
			label = f"{name} | {desc}" if isinstance(desc, str) and desc != "" else name
			if len(label) > AUTOCOMPLETE_LABEL_MAX:
				label = label[:AUTOCOMPLETE_LABEL_MAX]
			choices.append(discord.OptionChoice(name=label, value=str(doc.get("_id", ""))))
		return choices

	async def get_url_choice(self, ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
		"""URL の種別ラベルを返す (既存の /play と同じ判定を利用)"""
		if ctx.value == "":
			return []
		choice = get_url_autocomplete_choice(ctx.value, str(ctx.interaction.locale) if ctx.interaction else None)
		if choice is not None:
			label, value = choice
			return [discord.OptionChoice(name=label, value=value)]
		return []

	async def _fetch(self, url: str) -> SonoPlayable | list[SonoPlayable] | SonoPlaylist | None:
		"""URL を Lavalink で解決する (失敗時は None)"""
		try:
			return unpack_search(await client.sl_client.search_track(url, source=sonolink.TrackSourceType.YOUTUBE_MUSIC))
		except Exception:
			logger.exception("楽曲取得失敗: %s", url)
			return None

	@preset.command(name="add")
	@discord.guild_only()
	@commands.cooldown(2, 5)
	async def add_playlist(
		self,
		ctx: discord.ApplicationContext,
		url: discord.Option(str, required=True, autocomplete=get_url_choice),  # pyright: ignore[reportInvalidTypeForm]
		name: discord.Option(str, required=False),  # pyright: ignore[reportInvalidTypeForm]
		description: discord.Option(str, required=False),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""お気に入りのプレイリストを登録する"""
		# ギルド限定コマンドのため guild_id は必ず存在する
		assert ctx.guild_id is not None  # noqa: S101
		try:
			# URL 解決に時間がかかってもよいように先に応答を保留する (3秒制限対策)
			await ctx.defer(ephemeral=True)

			# 上限・重複チェックと登録の間で競合しないようギルド単位で直列化する
			lock = _playlist_add_locks.setdefault(ctx.guild_id, asyncio.Lock())
			async with lock:
				# ギルドごとの上限チェック
				playlist_count = await storage.count_playlists(ctx.guild_id)
				if playlist_count >= MAX_PLAYLISTS_PER_GUILD:
					await ctx.followup.send(
						view=panel_view(PanelTemplates.error(description=t("cmd.playlist.error.guild_limit"))),
						ephemeral=True,
					)
					return

				# 同じ URL の重複登録チェック
				if await storage.find_playlist_by_url(ctx.guild_id, url) is not None:
					await ctx.followup.send(
						view=panel_view(PanelTemplates.warning(description=t("cmd.playlist.add.error.already_registered"))),
						ephemeral=True,
					)
					return

				# URL を解決してプレイリストか検証する (曲リストは保存せず曲数のみ記録する)
				result = await self._fetch(url)
				if not isinstance(result, SonoPlaylist):
					await ctx.followup.send(
						view=panel_view(PanelTemplates.error(description=t("cmd.play.not_a_playlist_url"))),
						ephemeral=True,
					)
					return

				track_count = len(result.tracks)
				preset_name = (name or "").strip() or result.name
				doc = {
					"_id": str(uuid.uuid7()),
					"guild_id": ctx.guild_id,
					"name": preset_name,
					"description": (description or "").strip(),
					"url": url,
					"track_count": track_count,
					"author_id": ctx.author.id,
					"created_at": datetime.datetime.now(tz=datetime.UTC),
				}
				await storage.add_playlist(doc)

			await ctx.followup.send(
				view=panel_view(
					PanelTemplates.success(
						description=t(
							"cmd.playlist.add.registered",
							escape_markdown(preset_name),
							track_count,
							escape_markdown(url),
						)
					)
				),
				ephemeral=True,
			)
		except Exception:
			logger.exception("プレイリスト登録エラー")
			await ctx.followup.send(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))),
				ephemeral=True,
			)

	@preset.command(name="list")
	@discord.guild_only()
	@commands.cooldown(2, 5)
	async def list_playlists(self, ctx: discord.ApplicationContext) -> None:
		"""登録済みのプレイリスト一覧を表示する"""
		# ギルド限定コマンドのため guild_id は必ず存在する
		assert ctx.guild_id is not None  # noqa: S101
		try:
			docs = await storage.list_playlists(ctx.guild_id, limit=MAX_PLAYLISTS_PER_GUILD)
			playlists = [pl for pl in (Playlist.from_doc(doc) for doc in docs) if pl is not None]
			if not playlists:
				await ctx.respond(
					view=panel_view(
						PanelTemplates.info(title=t("cmd.playlist.list.title"), description=t("cmd.playlist.list.empty"), icon="📋")
					),
					ephemeral=True,
				)
				return

			lines = [t("cmd.playlist.list.line", escape_markdown(pl.name), pl.track_count, escape_markdown(pl.url)) for pl in playlists]
			pages = paginate_lines(lines, LIST_PAGE_MAX_CHARS)
			if len(pages) > 1:
				await ctx.respond(view=PresetListView(pages, ctx.author.id))
			else:
				panel = PanelTemplates.info(title=t("cmd.playlist.list.title"), description=pages[0], icon="📋")
				await ctx.respond(view=panel_view(panel))
		except Exception:
			logger.exception("プレイリスト一覧表示エラー")
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))),
				ephemeral=True,
			)

	@preset.command(name="edit")
	@discord.guild_only()
	@commands.cooldown(2, 5)
	async def edit_playlist(
		self,
		ctx: discord.ApplicationContext,
		playlist: discord.Option(str, required=True, autocomplete=get_playlists),  # pyright: ignore[reportInvalidTypeForm]
		name: discord.Option(str, required=False),  # pyright: ignore[reportInvalidTypeForm]
		description: discord.Option(str, required=False),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""プレイリストの名前・説明を編集する"""
		# ギルド限定コマンドのため guild_id は必ず存在する
		assert ctx.guild_id is not None  # noqa: S101
		try:
			update: dict[str, object] = {}
			if name is not None:
				update["name"] = name
			if description is not None:
				update["description"] = description
			if not update:
				await ctx.respond(
					view=panel_view(PanelTemplates.warning(description=t("cmd.playlist.edit.nothing_specified"))),
					ephemeral=True,
				)
				return

			updated = await storage.update_playlist(playlist, ctx.guild_id, update)
			if not updated:
				await ctx.respond(
					view=panel_view(PanelTemplates.error(description=t("cmd.playlist.error.not_found"))),
					ephemeral=True,
				)
				return
			await ctx.respond(view=panel_view(PanelTemplates.success(description=t("cmd.playlist.edit.updated"))))
		except Exception:
			logger.exception("プレイリスト編集エラー")
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))),
				ephemeral=True,
			)

	@preset.command(name="delete")
	@discord.guild_only()
	@commands.cooldown(2, 5)
	async def delete_playlist(
		self,
		ctx: discord.ApplicationContext,
		playlist: discord.Option(str, required=True, autocomplete=get_playlists),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""プレイリストの登録を解除する"""
		# ギルド限定コマンドのため guild_id は必ず存在する
		assert ctx.guild_id is not None  # noqa: S101
		try:
			if not await storage.delete_playlist(playlist, ctx.guild_id):
				await ctx.respond(
					view=panel_view(PanelTemplates.error(description=t("cmd.playlist.error.not_found"))),
					ephemeral=True,
				)
				return
			await ctx.respond(view=panel_view(PanelTemplates.success(description=t("cmd.playlist.delete.deleted"))))
		except Exception:
			logger.exception("プレイリスト削除エラー")
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))),
				ephemeral=True,
			)

	@preset.command(name="detail")
	@discord.guild_only()
	@commands.cooldown(2, 5)
	async def detail_playlist(
		self,
		ctx: discord.ApplicationContext,
		playlist: discord.Option(str, required=True, autocomplete=get_playlists),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""プレイリストの詳細を表示する"""
		# ギルド限定コマンドのため guild_id は必ず存在する
		assert ctx.guild_id is not None  # noqa: S101
		try:
			doc = await storage.get_playlist(playlist, ctx.guild_id)
			pl = Playlist.from_doc(doc)
			if pl is None:
				await ctx.respond(
					view=panel_view(PanelTemplates.error(description=t("cmd.playlist.error.not_found"))),
					ephemeral=True,
				)
				return

			# 登録者名を取得 (在籍していない場合は ID を表示)
			author_label = str(pl.author_id)
			if ctx.guild is not None:
				member = await ctx.guild.get_or_fetch(discord.Member, pl.author_id)
				if member is not None:
					author_label = member.mention

			description = "\n\n".join(
				[
					f"**{t('cmd.playlist.detail.name')}**\n{escape_markdown(pl.name)}",
					f"**{t('cmd.playlist.detail.description')}**\n{escape_markdown(pl.description) if pl.description else '-'}",
					f"**{t('cmd.playlist.detail.url')}**\n{escape_markdown(pl.url)}",
					f"**{t('cmd.playlist.detail.author')}**: {author_label}",
					f"**{t('cmd.playlist.detail.created_at')}**: <t:{int(pl.created_at.timestamp())}:f>",
					f"**{t('cmd.playlist.detail.track_count')}**: {pl.track_count}",
				]
			)
			await ctx.respond(
				view=panel_view(PanelTemplates.info(title=t("cmd.playlist.detail.title"), description=description, icon="📋"))
			)
		except Exception:
			logger.exception("プレイリスト詳細表示エラー")
			await ctx.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error(traceback.format_exc()))),
				ephemeral=True,
			)


def setup(bot: discord.Bot) -> None:
	bot.add_cog(PlaylistCommands(bot))
