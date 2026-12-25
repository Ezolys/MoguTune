import logging

import discord
import sonolink
from discord.ext import commands
from pycord.localizer import t

from mogutune import maintenance
from mogutune.client import client
from mogutune.components import (
	MAX_COMPONENTS,
	MAX_TEXT_DISPLAY_CHARS,
	Panel,
	PanelTemplates,
	panel_container,
	panel_view,
	text_display_length,
	truncate_text,
)

logger = logging.getLogger(__name__)


async def build_node_panel(label: str, node: sonolink.Node) -> Panel:
	"""単一ノードの情報パネルを生成する"""
	lines: list[str] = []
	if node.is_connected:
		status = "🟢 Connected"
	elif node.is_connecting:
		status = "🟡 Connecting"
	else:
		status = "🔴 Disconnected"
	lines.append(f"**Status**: {status}")
	lines.append(f"**URI**: `{node.uri}`")

	# /info エンドポイントからバージョン・ソース・プラグイン一覧を取得
	try:
		info = await node.fetch_info()
		lines.append(f"**Lavalink Version**: v{info.version.semver}")
		if info.source_managers:
			lines.append("**Sources**: `" + "`, `".join(info.source_managers) + "`")
		if info.plugins:
			plugin_lines = [f"- {p.name} v{p.version}" for p in info.plugins]
			lines.append("**Plugins**\n" + "\n".join(plugin_lines))
	except Exception:
		logger.warning("Failed to fetch /info for node %s", label)

	# プレイヤー数
	try:
		players = await node.fetch_players()
		lines.append(f"**Players**: {len(players)}")
	except Exception:
		logger.warning("Failed to fetch players for node %s", label)

	# 統計情報
	stats = node.stats
	if stats is not None:
		uptime = stats.uptime
		total_seconds = uptime / 1000 if isinstance(uptime, (int, float)) else uptime.total_seconds()
		uptime_h = int(total_seconds // 3600)
		uptime_m = int((total_seconds % 3600) // 60)

		mem_used = stats.memory.used / 1024 / 1024
		mem_alloc = stats.memory.allocated / 1024 / 1024

		lines.append(f"**Playing**: {stats.playing_players}/{stats.players}")
		lines.append(f"**Memory**: {mem_used:.1f} / {mem_alloc:.1f} MB")
		cpu = stats.cpu
		cpu_value = f"{cpu.cores} cores | sys: {cpu.system_load * 100:.1f}% | ll: {cpu.lavalink_load * 100:.1f}%"
		lines.append(f"**CPU**: {cpu_value}")
		lines.append(f"**Uptime**: {uptime_h}h {uptime_m}m")

	return Panel(title=f"Node: {label}", description="\n".join(lines))


def _build_node_containers(panels: list[Panel]) -> list[discord.ui.Container]:
	"""ノードパネルをコンポーネント数・合計文字数の上限内でコンテナ一覧にする"""
	containers: list[discord.ui.Container] = []
	remaining = MAX_TEXT_DISPLAY_CHARS
	for panel in panels:
		if len(containers) >= MAX_COMPONENTS // 2 or remaining <= 0:
			break
		container = panel_container(panel)
		text_len = text_display_length([container.to_component_dict()])
		if text_len > remaining:
			probe = panel.copy()
			probe.description = ""
			fixed = text_display_length([panel_container(probe).to_component_dict()])
			separator = 2 if panel.title and panel.description else 0
			budget = remaining - fixed - separator
			if budget <= 0:
				break
			panel.description = truncate_text(panel.description, budget)
			container = panel_container(panel)
			text_len = text_display_length([container.to_component_dict()])
			if text_len > remaining:
				break
		containers.append(container)
		remaining -= text_len
	return containers


class DevCommands(discord.Cog):
	def __init__(self, bot: discord.Bot) -> None:
		self.bot = bot

	async def get_node_labels(self, ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
		"""登録済み Lavalink node の ID 一覧を返す"""
		nodes = {n.id: n for n in client.sl_client.nodes}
		return [discord.OptionChoice(name=node_id, value=node_id) for node_id in nodes if ctx.value.lower() in node_id.lower()]

	@commands.slash_command()
	@discord.guild_only()
	@discord.default_permissions(administrator=True)
	@commands.cooldown(2, 5)
	@commands.is_owner()
	async def lavalink_node_info(
		self,
		ctx: discord.ApplicationContext,
		node_label: discord.Option(str, name="node", required=False, autocomplete=get_node_labels),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""Lavalink ノードの情報を表示する"""
		await ctx.defer(ephemeral=True)

		nodes = {n.id: n for n in client.sl_client.nodes}
		if not nodes:
			await ctx.followup.send(view=panel_view(PanelTemplates.error(description="No nodes available")), ephemeral=True)
			return

		# ノード選択
		if node_label:
			node = nodes.get(node_label)
			if not node:
				await ctx.followup.send(
					view=panel_view(PanelTemplates.error(description=f"Node `{node_label}` not found")),
					ephemeral=True,
				)
				return
			target_nodes = {node_label: node}
		else:
			target_nodes = nodes

		panels = [await build_node_panel(label, node) for label, node in target_nodes.items()]
		containers = _build_node_containers(panels)
		await ctx.followup.send(view=discord.ui.DesignerView(*containers), ephemeral=True)

	@commands.slash_command()
	@commands.is_owner()
	async def maintenance(
		self,
		ctx: discord.ApplicationContext,
		enabled: discord.Option(bool, required=True),  # pyright: ignore[reportInvalidTypeForm]
		message: discord.Option(str, required=False, max_length=500),  # pyright: ignore[reportInvalidTypeForm]
	) -> None:
		"""メンテナンスモードを切り替える (クイズの開始を停止する)"""
		await maintenance.set_state(enabled=enabled, updated_by=f"discord:{ctx.user.id}", message=message)
		state_text = t("cmd.maintenance.on") if enabled else t("cmd.maintenance.off")
		await ctx.respond(
			view=panel_view(PanelTemplates.success(description=t("cmd.maintenance.updated", state_text))),
			ephemeral=True,
		)


def setup(bot: discord.Bot) -> None:
	bot.add_cog(DevCommands(bot))
