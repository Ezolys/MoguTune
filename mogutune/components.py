# Copyright (c) 2026 Milkeyyy

"""Discord Components V2 の共通パネル基盤"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import discord
from pycord.localizer import t

if TYPE_CHECKING:
	from collections.abc import Sequence

MAX_COMPONENTS = 40
"""1メッセージあたりの最大コンポーネント数 (ネスト含む)"""

MAX_TEXT_DISPLAY_CHARS = 4000
"""1メッセージ内の全 TextDisplay の合計最大文字数"""

INFO_COLOUR = discord.Colour.from_rgb(74, 126, 183)
"""情報表示用のアクセントカラー"""

SUCCESS_COLOUR = discord.Colour.from_rgb(140, 176, 91)
"""成功時用のアクセントカラー"""

WARNING_COLOUR = discord.Colour.from_rgb(255, 204, 77)
"""警告用のアクセントカラー"""

ERROR_COLOUR = discord.Colour.from_rgb(221, 46, 68)
"""エラー用のアクセントカラー"""


def truncate_text(text: str, max_chars: int = MAX_TEXT_DISPLAY_CHARS) -> str:
	"""文字列を指定文字数以内に収める (切り詰めた場合は末尾に … を付ける)"""
	if max_chars <= 0:
		return ""
	if len(text) <= max_chars:
		return text
	return text[: max_chars - 1] + "…"


def count_components(components: Sequence[dict[str, object]]) -> int:
	"""コンポーネントツリー (ネスト含む) の総数を返す"""
	total = 0
	for component in components:
		total += 1
		children = component.get("components")
		if isinstance(children, list):
			total += count_components(children)
		accessory = component.get("accessory")
		if isinstance(accessory, dict):
			total += count_components([accessory])
	return total


def text_display_length(components: Sequence[dict[str, object]]) -> int:
	"""コンポーネントツリー内の TextDisplay の合計文字数を返す"""
	total = 0
	for component in components:
		if component.get("type") == int(discord.ComponentType.text_display):
			content = component.get("content")
			if isinstance(content, str):
				total += len(content)
		children = component.get("components")
		if isinstance(children, list):
			total += text_display_length(children)
		accessory = component.get("accessory")
		if isinstance(accessory, dict):
			total += text_display_length([accessory])
	return total


@dataclass
class Panel:
	"""V2 の単一コンテナに表示する内容"""

	title: str = ""
	description: str = ""
	icon: str = ""
	colour: discord.Colour | None = None
	thumbnail_url: str | None = None
	footer: str = ""

	def copy(self) -> Panel:
		"""同じ内容の新しい Panel を返す"""
		return replace(self)


class PanelTemplates:
	"""共通パネルのテンプレート集"""

	@classmethod
	def info(
		cls,
		title: str,
		description: str = "",
		icon: str = ":information_source:",
		colour: discord.Colour | None = None,
	) -> Panel:
		"""情報表示用パネル"""
		return Panel(
			title=title,
			description=description,
			icon=icon,
			colour=INFO_COLOUR if colour is None else colour,
		)

	@classmethod
	def success(cls, title: str = "", description: str = "", icon: str = ":white_check_mark:") -> Panel:
		"""成功時用パネル"""
		if title == "":
			title = t("embed.success.title")

		return Panel(title=title, description=description, icon=icon, colour=SUCCESS_COLOUR)

	@classmethod
	def warning(cls, title: str = "", description: str = "", icon: str = ":warning:") -> Panel:
		"""警告用パネル"""
		if title == "":
			title = t("embed.warning.title")

		return Panel(title=title, description=description, icon=icon, colour=WARNING_COLOUR)

	@classmethod
	def error(cls, title: str = "", description: str = "", icon: str = ":no_entry_sign:") -> Panel:
		"""エラー発生時用パネル"""
		if title == "":
			title = t("embed.error.title")

		return Panel(title=title, description=description, icon=icon, colour=ERROR_COLOUR)

	@classmethod
	def internal_error(cls, description: str | None = None, error_code: str | None = None) -> Panel:
		"""内部エラー発生時用パネル (エラーコードがある場合は末尾に追記する)"""
		icon = ":closed_book:"
		title = t("embed.internal_error.title")
		text = description or t("embed.internal_error.description")
		if error_code:
			suffix = f"\n\n> :pencil: Error Code\n> ```{error_code}```"
			# エラーコードが切り詰められないよう、説明文側を先に上限へ収める
			heading = f"## {icon} {title}"
			budget = MAX_TEXT_DISPLAY_CHARS - len(heading) - 2 - len(suffix)
			text = truncate_text(text, max(0, budget)) + suffix
		return Panel(title=title, description=text, icon=icon, colour=ERROR_COLOUR)


def _heading_text(panel: Panel) -> str:
	"""パネルの見出し部分 (Markdown) を返す"""
	heading = f"{panel.icon} {panel.title}".strip()
	return f"## {heading}" if heading else ""


def _footer_text(panel: Panel) -> str:
	"""パネルのフッター部分 (小さめの Markdown) を返す"""
	if not panel.footer:
		return ""
	return "\n".join(f"-# {line}" for line in panel.footer.splitlines())


def _body_text(panel: Panel) -> str:
	"""パネルの本文 TextDisplay 用テキストを返す (TextDisplay の上限内に収める)"""
	heading = _heading_text(panel)
	footer_text = _footer_text(panel)
	separator = 2 if heading and panel.description else 0
	description_budget = MAX_TEXT_DISPLAY_CHARS - len(heading) - len(footer_text) - separator
	description = truncate_text(panel.description, max(0, description_budget)) if panel.description else ""
	return "\n\n".join(part for part in (heading, description) if part)


def panel_container(
	panel: Panel,
	*,
	controls: Sequence[discord.ui.ActionRow] = (),
) -> discord.ui.Container:
	"""Panel の内容を1つの Container として組み立てる"""
	items: list[discord.ui.ViewItem] = []

	body = _body_text(panel)
	if body:
		if panel.thumbnail_url:
			items.append(
				discord.ui.Section(
					discord.ui.TextDisplay(body),
					accessory=discord.ui.Thumbnail(panel.thumbnail_url),
				)
			)
		else:
			items.append(discord.ui.TextDisplay(body))

	footer_text = _footer_text(panel)
	if footer_text:
		items.append(discord.ui.Separator(divider=True, spacing=discord.SeparatorSpacingSize.small))
		items.append(discord.ui.TextDisplay(footer_text))

	items.extend(controls)
	return discord.ui.Container(*items, colour=panel.colour)


def panel_view(
	panel: Panel,
	*,
	controls: Sequence[discord.ui.ActionRow] = (),
	timeout: float | None = 180.0,
) -> discord.ui.DesignerView:
	"""Panel を1つの Container に収めた DesignerView を返す"""
	return discord.ui.DesignerView(panel_container(panel, controls=controls), timeout=timeout)


async def _self_check() -> None:
	"""レンダリングと文字数上限の自己チェック"""
	from types import SimpleNamespace  # noqa: PLC0415

	from pycord.localizer import I18n  # noqa: PLC0415

	# ロケール未初期化でもテンプレートを検証できるよう最小の I18n を用意する
	i18n = I18n(
		SimpleNamespace(before_invoke=lambda _callback: None),
		ja={
			"strings": {
				"embed.success.title": "完了",
				"embed.warning.title": "警告",
				"embed.error.title": "エラー",
				"embed.internal_error.title": "内部エラー",
				"embed.internal_error.description": "内部エラーが発生しました。",
			}
		},
	)
	i18n.current_locale = "ja"

	# truncate_text
	assert truncate_text("abc", 3) == "abc"  # noqa: S101
	assert truncate_text("abcdef", 4) == "abc…"  # noqa: S101
	assert truncate_text("abcdef", 1) == "…"  # noqa: S101
	assert truncate_text("abcdef", 0) == ""  # noqa: S101

	# info パネルの基本構造
	info_view = panel_view(PanelTemplates.info(title="Title", description="Body"))
	assert info_view.is_components_v2()  # noqa: S101
	info_components = info_view.to_components()
	info_payload = info_components[0]
	assert info_payload["type"] == int(discord.ComponentType.container)  # noqa: S101
	assert info_payload["accent_color"] == INFO_COLOUR.value  # noqa: S101
	info_text = info_payload["components"][0]["content"]  # type: ignore[index]
	assert info_text.startswith("## :information_source: Title")  # noqa: S101
	assert "Body" in info_text  # noqa: S101

	# サムネイルは Section + Thumbnail になり、コントロールは ActionRow で追加される
	button = discord.ui.Button(style=discord.ButtonStyle.primary, label="OK", custom_id="ok")
	row = discord.ui.ActionRow(button)
	thumb_panel = PanelTemplates.success(title="Done", description="Result")
	thumb_panel.thumbnail_url = "https://example.com/art.png"
	thumb_panel.footer = "ISRC: ABC\nSource: test"
	thumb_view = panel_view(thumb_panel, controls=[row])
	thumb_payload = thumb_view.to_components()[0]
	assert thumb_payload["type"] == int(discord.ComponentType.container)  # noqa: S101
	assert thumb_payload["accent_color"] == SUCCESS_COLOUR.value  # noqa: S101
	children = thumb_payload["components"]
	assert children[0]["type"] == int(discord.ComponentType.section)  # noqa: S101
	assert children[0]["accessory"]["type"] == int(discord.ComponentType.thumbnail)  # noqa: S101
	assert children[0]["accessory"]["media"]["url"] == "https://example.com/art.png"  # noqa: S101
	assert children[1]["type"] == int(discord.ComponentType.separator)  # noqa: S101
	assert children[2]["content"] == "-# ISRC: ABC\n-# Source: test"  # noqa: S101
	assert children[3]["type"] == int(discord.ComponentType.action_row)  # noqa: S101
	assert count_components(thumb_view.to_components()) <= MAX_COMPONENTS  # noqa: S101
	assert text_display_length(thumb_view.to_components()) <= MAX_TEXT_DISPLAY_CHARS  # noqa: S101

	# 各テンプレートの既定タイトル・色・エラーコード
	assert PanelTemplates.warning().colour == WARNING_COLOUR  # noqa: S101
	assert PanelTemplates.warning().title == t("embed.warning.title")  # noqa: S101
	assert PanelTemplates.error().colour == ERROR_COLOUR  # noqa: S101
	internal = PanelTemplates.internal_error(description="failed", error_code="abc")
	assert internal.icon == ":closed_book:"  # noqa: S101
	assert internal.description == "failed\n\n> :pencil: Error Code\n> ```abc```"  # noqa: S101
	internal_view = panel_view(internal)
	assert text_display_length(internal_view.to_components()) <= MAX_TEXT_DISPLAY_CHARS  # noqa: S101

	# 長文でも TextDisplay の合計上限を超えない
	long_panel = PanelTemplates.info(title="Long", description="あ" * 5000)
	long_panel.footer = "footer"
	long_view = panel_view(long_panel)
	assert text_display_length(long_view.to_components()) <= MAX_TEXT_DISPLAY_CHARS  # noqa: S101
	assert "…" in long_view.to_components()[0]["components"][0]["content"]  # noqa: S101

	print("components self-check passed")  # noqa: T201


if __name__ == "__main__":
	import asyncio

	asyncio.run(_self_check())
