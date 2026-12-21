# Copyright (c) 2026 Milkeyyy

"""Discord Components V2 の共通パネル基盤"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import discord
from discord.components import Thumbnail as ThumbnailComponent
from pycord.localizer import t

if TYPE_CHECKING:
	from collections.abc import Sequence

	from discord.components import UnfurledMediaItem

MAX_COMPONENTS = 40
"""1メッセージあたりの最大コンポーネント数 (ネスト含む)"""

MAX_TEXT_DISPLAY_CHARS = 4000
"""1メッセージ内の全 TextDisplay の合計最大文字数"""

MAX_LINK_URL_LENGTH = 512
"""リンクボタンの URL 最大文字数 (Discord 制限)"""

MAX_BUTTON_LABEL_LENGTH = 80
"""ボタンラベルの最大文字数 (Discord 制限)"""

INFO_COLOUR = discord.Colour.from_rgb(74, 126, 183)
"""情報表示用のアクセントカラー"""

SUCCESS_COLOUR = discord.Colour.from_rgb(140, 176, 91)
"""成功時用のアクセントカラー"""

WARNING_COLOUR = discord.Colour.from_rgb(255, 204, 77)
"""警告用のアクセントカラー"""

ERROR_COLOUR = discord.Colour.from_rgb(221, 46, 68)
"""エラー用のアクセントカラー"""

THUMBNAIL_SIZE_LARGE = 1
"""Thumbnail の表示サイズ (1=Large, 85px)"""


class _SizedThumbnailComponent(ThumbnailComponent):
	"""py-cord が未対応の Thumbnail.size をシリアライズするコンポーネント"""

	__slots__ = ("size",)

	def to_dict(self) -> dict[str, object]:
		payload = super().to_dict()
		payload["size"] = self.size
		return payload


class _SizedThumbnail(discord.ui.Thumbnail):
	"""Thumbnail.size を指定できるようにする py-cord 互換 UI コンポーネント"""

	def __init__(
		self,
		url: str,
		*,
		size: int = THUMBNAIL_SIZE_LARGE,
		description: str | None = None,
		spoiler: bool = False,
		id: int | None = None,  # noqa: A002
	) -> None:
		self.size = size
		super().__init__(url, description=description, spoiler=spoiler, id=id)

	# shortcut: py-cord 2.8.1 が Thumbnail.size に未対応のため独自シリアライズする。公式対応後に削除する
	def _generate_underlying(
		self,
		*,
		media: UnfurledMediaItem | None = None,
		description: str | None = None,
		spoiler: bool | None = False,
		id: int | None = None,  # noqa: A002
	) -> _SizedThumbnailComponent:
		if self._underlying is None:
			self._underlying = _SizedThumbnailComponent._raw_construct(  # noqa: SLF001
				type=discord.ComponentType.thumbnail,
				id=None,
				media=None,
				description=None,
				spoiler=None,
				size=self.size,
			)
		existing = self._underlying
		self._underlying = _SizedThumbnailComponent._raw_construct(  # noqa: SLF001
			type=discord.ComponentType.thumbnail,
			id=id or existing.id,
			media=media or existing.media,
			description=description or existing.description,
			spoiler=spoiler if spoiler is not None else existing.spoiler,
			size=self.size,
		)
		return self._underlying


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
	thumbnail_text: str = ""
	thumbnail_text_first: bool = False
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


def _panel_texts(panel: Panel) -> tuple[str, str, str, str]:
	"""パネルの (見出し, 本文, 画像横テキスト, フッター) を返す (TextDisplay の上限内に収める)"""
	heading = _heading_text(panel)
	footer_text = _footer_text(panel)
	separator = 2 if heading and panel.description else 0
	thumbnail_text = panel.thumbnail_text
	if thumbnail_text:
		budget = max(0, MAX_TEXT_DISPLAY_CHARS - len(heading) - len(footer_text) - separator)
		thumbnail_text = truncate_text(thumbnail_text, budget)
		description_budget = budget - len(thumbnail_text)
		description = truncate_text(panel.description, max(0, description_budget)) if panel.description else ""
		return heading, description, thumbnail_text, footer_text
	description_budget = MAX_TEXT_DISPLAY_CHARS - len(heading) - len(footer_text) - separator
	description = truncate_text(panel.description, max(0, description_budget)) if panel.description else ""
	return heading, description, "", footer_text


def panel_container(  # noqa: PLR0915
	panel: Panel,
	*,
	controls: Sequence[discord.ui.ActionRow] = (),
) -> discord.ui.Container:
	"""Panel の内容を1つの Container として組み立てる"""
	items: list[discord.ui.ViewItem] = []

	heading, description, thumbnail_text, footer_text = _panel_texts(panel)
	if panel.thumbnail_url:
		if panel.thumbnail_text_first and thumbnail_text:
			if heading:
				items.append(discord.ui.TextDisplay(heading))
			section_texts = [thumbnail_text]
			if description:
				section_texts.append(description)
			if footer_text:
				section_texts.append(footer_text)
			items.append(
				discord.ui.Section(
					*(discord.ui.TextDisplay(text) for text in section_texts),
					accessory=_SizedThumbnail(panel.thumbnail_url, size=THUMBNAIL_SIZE_LARGE),
				)
			)
			footer_text = ""
		elif thumbnail_text:
			if heading:
				items.append(discord.ui.TextDisplay(heading))
			if description:
				items.append(discord.ui.TextDisplay(description))
			section_texts = [thumbnail_text]
			if footer_text:
				section_texts.append(footer_text)
			items.append(
				discord.ui.Section(
					*(discord.ui.TextDisplay(text) for text in section_texts),
					accessory=_SizedThumbnail(panel.thumbnail_url, size=THUMBNAIL_SIZE_LARGE),
				)
			)
			footer_text = ""
		else:
			section_texts = []
			main_text = "\n\n".join(part for part in (heading, description) if part)
			if main_text:
				section_texts.append(main_text)
			if footer_text:
				section_texts.append(footer_text)
			if section_texts:
				items.append(
					discord.ui.Section(
						*(discord.ui.TextDisplay(text) for text in section_texts),
						accessory=_SizedThumbnail(panel.thumbnail_url, size=THUMBNAIL_SIZE_LARGE),
					)
				)
				footer_text = ""
	elif thumbnail_text:
		if panel.thumbnail_text_first:
			if heading:
				items.append(discord.ui.TextDisplay(heading))
			items.append(discord.ui.TextDisplay(thumbnail_text))
			if description:
				items.append(discord.ui.TextDisplay(description))
		else:
			if heading:
				items.append(discord.ui.TextDisplay(heading))
			if description:
				items.append(discord.ui.TextDisplay(description))
			items.append(discord.ui.TextDisplay(thumbnail_text))
	else:
		body = "\n\n".join(part for part in (heading, description) if part)
		if body:
			items.append(discord.ui.TextDisplay(body))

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


def link_button(label: str, url: str | None, *, emoji: str | None = None) -> discord.ui.Button | None:
	"""http(s) の有効なURLからリンクボタンを生成する (無効な場合は None)"""
	if not url or not url.startswith(("http://", "https://")) or len(url) > MAX_LINK_URL_LENGTH:
		return None
	if len(label) > MAX_BUTTON_LABEL_LENGTH:
		label = label[: MAX_BUTTON_LABEL_LENGTH - 1] + "…"
	return discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url, emoji=emoji)


async def _self_check() -> None:  # noqa: PLR0915
	"""レンダリングと文字数上限の自己チェック"""
	import importlib.resources  # noqa: PLC0415
	import json  # noqa: PLC0415
	from types import SimpleNamespace  # noqa: PLC0415

	from pycord.localizer import I18n  # noqa: PLC0415

	# 実際のロケールを読み込み、各画面の自己チェックでも同じ文言を使う
	locale_file = importlib.resources.files("mogutune_core") / "locales" / "ja.json"
	locale_data = json.loads(locale_file.read_text(encoding="utf-8"))
	i18n = I18n(SimpleNamespace(before_invoke=lambda _callback: None), ja=locale_data)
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
	section_children = children[0]["components"]
	assert section_children[0]["content"] == "## :white_check_mark: Done\n\nResult"  # noqa: S101
	assert section_children[1]["content"] == "-# ISRC: ABC\n-# Source: test"  # noqa: S101
	assert children[0]["accessory"]["type"] == int(discord.ComponentType.thumbnail)  # noqa: S101
	assert children[0]["accessory"]["media"]["url"] == "https://example.com/art.png"  # noqa: S101
	assert children[0]["accessory"]["size"] == THUMBNAIL_SIZE_LARGE  # noqa: S101
	assert children[1]["type"] == int(discord.ComponentType.action_row)  # noqa: S101
	# サーバーから再取得したThumbnailでrefreshされてもsizeを維持する
	thumb_section = thumb_view.children[0].items[0]  # type: ignore[attr-defined]
	refreshed_thumbnail = ThumbnailComponent(
		{"type": 11, "id": 9, "media": {"url": "https://example.com/art.png"}, "description": None, "spoiler": False}
	)
	thumb_section.accessory.refresh_component(refreshed_thumbnail)  # type: ignore[union-attr]
	assert thumb_view.to_components()[0]["components"][0]["accessory"]["size"] == THUMBNAIL_SIZE_LARGE  # noqa: S101
	assert count_components(thumb_view.to_components()) <= MAX_COMPONENTS  # noqa: S101
	assert text_display_length(thumb_view.to_components()) <= MAX_TEXT_DISPLAY_CHARS  # noqa: S101

	# thumbnail_text 指定時は見出し・本文の下に曲名行＋フッターの Section を配置する
	song_panel = PanelTemplates.success(title="Done", description="Answerer: @user")
	song_panel.thumbnail_url = "https://example.com/art.png"
	song_panel.thumbnail_text = "☑️ Answer: **Song**"
	song_panel.footer = "Source: test"
	song_view = panel_view(song_panel)
	song_children = song_view.to_components()[0]["components"]
	assert len(song_children) == 3  # noqa: S101, PLR2004
	assert song_children[0]["content"] == "## :white_check_mark: Done"  # noqa: S101
	assert song_children[1]["content"] == "Answerer: @user"  # noqa: S101
	assert song_children[2]["type"] == int(discord.ComponentType.section)  # noqa: S101
	song_section_children = song_children[2]["components"]
	assert song_section_children[0]["content"] == "☑️ Answer: **Song**"  # noqa: S101
	assert song_section_children[1]["content"] == "-# Source: test"  # noqa: S101
	assert song_children[2]["accessory"]["type"] == int(discord.ComponentType.thumbnail)  # noqa: S101
	assert song_children[2]["accessory"]["size"] == THUMBNAIL_SIZE_LARGE  # noqa: S101
	assert text_display_length(song_view.to_components()) <= MAX_TEXT_DISPLAY_CHARS  # noqa: S101

	# リンクボタン (http(s) の有効なURLのみ)
	listen_button = link_button("聴く", "https://www.youtube.com/watch?v=JVSyQA1IATY", emoji="🎧")
	assert listen_button is not None  # noqa: S101
	assert listen_button.style is discord.ButtonStyle.link  # noqa: S101
	assert listen_button.url == "https://www.youtube.com/watch?v=JVSyQA1IATY"  # noqa: S101
	assert link_button("x", "spotify:track:abc") is None  # noqa: S101
	assert link_button("x", "https://example.com/" + "a" * 600) is None  # noqa: S101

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

	await _integration_self_check()
	print("components self-check passed")  # noqa: T201


async def _integration_self_check() -> None:  # noqa: PLR0915
	"""代表的な画面のV2レンダリングがコンポーネント数・文字数上限内であることを確認する"""
	from types import SimpleNamespace  # noqa: PLC0415
	from unittest.mock import patch  # noqa: PLC0415

	from mogutune_core import Mode  # noqa: PLC0415

	from mogutune import components  # noqa: PLC0415
	from mogutune.cogs.commands.dev import _build_node_containers  # noqa: PLC0415
	from mogutune.cogs.commands.playlists import PresetListView  # noqa: PLC0415
	from mogutune.quiz.feedback import FeedbackTrack, QuizFeedbackQuestionSelectView  # noqa: PLC0415
	from mogutune.quiz.manager import quiz_session_manager  # noqa: PLC0415
	from mogutune.quiz.session import QuizSession  # noqa: PLC0415
	from mogutune.quiz.views import QuizAnswerButtonView, QuizEndView, QuizReadyButtonView  # noqa: PLC0415

	def _assert_limits(view: discord.ui.DesignerView, label: str) -> None:
		payload = view.to_components()
		component_count = count_components(payload)
		text_length = text_display_length(payload)
		assert component_count <= MAX_COMPONENTS, (label, component_count)  # noqa: S101
		assert text_length <= MAX_TEXT_DISPLAY_CHARS, (label, text_length)  # noqa: S101
		assert view.is_components_v2(), label  # noqa: S101

	class _Roster:
		def __init__(self) -> None:
			self.players = [SimpleNamespace(id=1), SimpleNamespace(id=2)]

	class _Session:
		def __init__(self) -> None:
			self.roster = _Roster()
			self.start_after_analysis = False
			self.ready_threshold = "majority"
			self.progression_mode = Mode.HOST
			self.vote_progression = None
			self.current_q_number = 1
			self.q_tracks_count = 2
			self.owner = None
			self.START_VOTE_CHANGED = SimpleNamespace(set=lambda: None)

	with patch.object(quiz_session_manager, "get_session", return_value=_Session()):
		# 開始メッセージ (情報・解析状況の2パネル + 準備完了ボタン)
		playlist_url = "https://www.youtube.com/playlist?list=PL123"
		playlist_artwork = "https://example.com/playlist.jpg"
		start_panel = components.PanelTemplates.info(title="Quiz", description="Players")
		start_panel.thumbnail_url = playlist_artwork
		start_panel.thumbnail_text = "- Playlist: **My Playlist**"
		start_panel.thumbnail_text_first = True
		start_view = QuizReadyButtonView(
			1,
			[start_panel],
			playlist_url=playlist_url,
		)
		_assert_limits(start_view, "start")
		assert start_view.after_analysis_button.label == t("view.q.ready_button.label.after_analysis") + " (0/2)"  # noqa: S101
		# セッションが消えている場合でも開始ビュー構築で落ちない (票数は 0 人表示)
		with patch.object(quiz_session_manager, "get_session", return_value=None):
			none_session_view = QuizReadyButtonView(1, [start_panel])
		assert none_session_view.after_analysis_button.label == t("view.q.ready_button.label.after_analysis") + " (0/0)"  # noqa: S101
		# 2 択投票では「サビ解析終了後に開始」ボタンにも票数を表示する
		vote_session = _Session()
		vote_session.progression_mode = Mode.VOTE
		with patch.object(quiz_session_manager, "get_session", return_value=vote_session):
			vote_start_view = QuizReadyButtonView(1, [start_panel])
		assert vote_start_view.after_analysis_button.label == t("view.q.ready_button.label.after_analysis") + " (0/2)"  # noqa: S101
		# 2 択投票: 同数は準備完了、サビ解析待ちが多ければ待機状態になる
		vote_session.ready_votes = {1}
		vote_session.after_analysis_votes = {2}
		assert vote_start_view._resolve_start_vote() is True  # noqa: S101, SLF001
		assert vote_session.start_after_analysis is False  # noqa: S101
		assert vote_start_view.ready_button.disabled is False  # noqa: S101
		assert vote_start_view.after_analysis_button.disabled is False  # noqa: S101
		vote_session2 = _Session()
		vote_session2.progression_mode = Mode.VOTE
		vote_session2.ready_votes = set()
		vote_session2.after_analysis_votes = {1, 2}
		with patch.object(quiz_session_manager, "get_session", return_value=vote_session2):
			vote_start_view2 = QuizReadyButtonView(1, [start_panel])
		assert vote_start_view2._resolve_start_vote() is True  # noqa: S101, SLF001
		assert vote_session2.start_after_analysis is True  # noqa: S101
		assert vote_start_view2.after_analysis_button.label == t("view.q.ready_button.label.after_analysis_waiting")  # noqa: S101
		# 開始待ち中に準備完了へ押し直すと待機を解除できる
		vote_session2.ready_votes = {1, 2}
		vote_session2.after_analysis_votes = set()
		assert vote_start_view2._resolve_start_vote() is True  # noqa: S101, SLF001
		assert vote_session2.start_after_analysis is False  # noqa: S101
		start_payload = start_view.to_components()
		info_children = start_payload[0]["components"]
		assert info_children[0]["content"] == "## :information_source: Quiz"  # noqa: S101
		assert info_children[1]["type"] == int(discord.ComponentType.section)  # noqa: S101
		start_section_children = info_children[1]["components"]
		assert start_section_children[0]["content"] == "- Playlist: **My Playlist**"  # noqa: S101
		assert start_section_children[1]["content"] == "Players"  # noqa: S101
		assert info_children[1]["accessory"]["media"]["url"] == playlist_artwork  # noqa: S101
		assert info_children[1]["accessory"]["size"] == THUMBNAIL_SIZE_LARGE  # noqa: S101
		info_link_row = info_children[-1]
		assert info_link_row["type"] == int(discord.ComponentType.action_row)  # noqa: S101
		assert info_link_row["components"][0]["url"] == playlist_url  # noqa: S101
		start_panel_updated = components.PanelTemplates.info(title="Quiz", description="Players2")
		start_panel_updated.thumbnail_url = playlist_artwork
		start_panel_updated.thumbnail_text = "- Playlist: **My Playlist**"
		start_panel_updated.thumbnail_text_first = True
		start_view.update_panels(
			[start_panel_updated],
			show_controls=False,
		)
		_assert_limits(start_view, "start-no-controls")
		start_payload = start_view.to_components()
		assert len(start_payload) == 1  # noqa: S101
		start_children = start_payload[0]["components"]
		assert start_children[0]["content"] == "## :information_source: Quiz"  # noqa: S101
		assert start_children[1]["accessory"]["media"]["url"] == playlist_artwork  # noqa: S101
		assert start_children[1]["components"][1]["content"] == "Players2"  # noqa: S101
		assert start_children[-1]["components"][0]["url"] == playlist_url  # noqa: S101

		# 画像なしでもプレイリスト名の行は表示される
		no_art_panel = components.PanelTemplates.info(title="Quiz", description="Players")
		no_art_panel.thumbnail_text = "- Playlist: **No Art**"
		no_art_panel.thumbnail_text_first = True
		no_art_children = components.panel_view(no_art_panel).to_components()[0]["components"]
		assert no_art_children[0]["content"] == "## :information_source: Quiz"  # noqa: S101
		assert no_art_children[1]["content"] == "- Playlist: **No Art**"  # noqa: S101
		assert no_art_children[2]["content"] == "Players"  # noqa: S101

		# 終了メッセージ (ページ + フィードバック案内 + 操作ボタン)
		end_view = QuizEndView(
			"https://example.com/playlist",
			2,
			[
				components.PanelTemplates.info(title="End", description="Ranking"),
				components.PanelTemplates.info(title="End", description="Ranking2"),
			],
			feedback_notice=components.PanelTemplates.info(title="Feedback", description="Report"),
			feedback_tracks=[],
			guild_id=1,
			channel_id=2,
		)
		_assert_limits(end_view, "end")
		end_payload = end_view.to_components()
		assert len(end_payload) == 2  # noqa: S101, PLR2004
		assert all(component["type"] == int(discord.ComponentType.container) for component in end_payload)  # noqa: S101
		page_children = end_payload[0]["components"]
		assert page_children[-2]["type"] == int(discord.ComponentType.action_row)  # noqa: S101
		assert page_children[-1]["type"] == int(discord.ComponentType.action_row)  # noqa: S101
		assert [button.get("emoji", {}).get("name") for button in page_children[-2]["components"]] == ["🔁"]  # noqa: S101
		page_nav_row = page_children[-1]["components"]
		assert len(page_nav_row) == 3  # noqa: S101, PLR2004
		assert page_nav_row[0]["disabled"] is True  # noqa: S101
		assert page_nav_row[2]["disabled"] is False  # noqa: S101
		feedback_children = end_payload[1]["components"]
		assert feedback_children[-1]["type"] == int(discord.ComponentType.action_row)  # noqa: S101
		assert feedback_children[-1]["components"][0]["emoji"]["name"] == "📝"  # noqa: S101
		end_view.page = 1
		end_view._render()  # noqa: SLF001
		page_payload = end_view.to_components()
		assert len(page_payload) == 2  # noqa: S101, PLR2004
		assert page_payload[0]["components"][-1]["components"][0]["disabled"] is False  # noqa: S101
		assert page_payload[0]["components"][-1]["components"][2]["disabled"] is True  # noqa: S101
		single_end_view = QuizEndView(
			"https://example.com/playlist",
			1,
			[components.PanelTemplates.info(title="End", description="Ranking")],
			feedback_notice=components.PanelTemplates.info(title="Feedback", description="Report"),
			feedback_tracks=[],
			guild_id=1,
			channel_id=2,
		)
		_assert_limits(single_end_view, "end-single")
		single_payload = single_end_view.to_components()
		assert len(single_payload) == 2  # noqa: S101, PLR2004
		assert len(single_payload[0]["components"]) == 2  # noqa: S101, PLR2004

		# 出題結果 (曲名行横のサムネイル + フッター + 操作ボタン)
		result_panel = components.PanelTemplates.success(title="Correct", description="解答者: @user\n\n☑️ 答え: **Song**")
		result_panel = QuizSession.set_track_artwork(
			result_panel,
			SimpleNamespace(artwork="https://example.com/art.png"),
		)
		assert result_panel.description == "解答者: @user"  # noqa: S101
		assert result_panel.thumbnail_text == "☑️ 答え: **Song**"  # noqa: S101
		result_panel.footer = "ISRC: ABC\nSource: test"
		answer_view = QuizAnswerButtonView(1, result_panel)
		_assert_limits(answer_view, "answer")
		listen_url = "https://www.youtube.com/watch?v=JVSyQA1IATY"
		answer_view.update_panel(result_panel, show_controls=False, listen_url=listen_url)
		_assert_limits(answer_view, "answer-link")
		answer_link_row = answer_view.to_components()[0]["components"][-1]
		assert answer_link_row["type"] == int(discord.ComponentType.action_row)  # noqa: S101
		assert answer_link_row["components"][0]["style"] == int(discord.ButtonStyle.link)  # noqa: S101
		assert answer_link_row["components"][0]["url"] == listen_url  # noqa: S101
		answer_children = answer_view.to_components()[0]["components"]
		assert answer_children[0]["content"] == "## :white_check_mark: Correct"  # noqa: S101
		assert answer_children[1]["content"] == "解答者: @user"  # noqa: S101
		assert answer_children[2]["type"] == int(discord.ComponentType.section)  # noqa: S101
		answer_section_children = answer_children[2]["components"]
		assert answer_section_children[0]["content"] == "☑️ 答え: **Song**"  # noqa: S101
		assert answer_section_children[1]["content"] == "-# ISRC: ABC\n-# Source: test"  # noqa: S101
		assert answer_children[2]["accessory"]["size"] == THUMBNAIL_SIZE_LARGE  # noqa: S101
		assert answer_children[2]["accessory"]["media"]["url"] == "https://example.com/art.png"  # noqa: S101
		answer_view.update_panel(
			components.PanelTemplates.info(title="Q", description="D"),
			show_controls=True,
			reset_controls=True,
		)
		_assert_limits(answer_view, "answer-reset")

	# フィードバック問題選択 (26問以上)
	tracks = [
		FeedbackTrack(
			number=number,
			display_title=f"Song {number}",
			title=f"Song {number}",
			author="Artist",
			uri="https://example.com/track",
			identifier=None,
			video_id=None,
			source_name="youtube",
		)
		for number in range(1, 31)
	]
	feedback_view = QuizFeedbackQuestionSelectView(query="query", guild_id=1, channel_id=2, tracks=tracks)
	_assert_limits(feedback_view, "feedback-select")

	# プレイリスト一覧 (ページ送り)
	preset_view = PresetListView(["page1", "page2"], 1)
	_assert_limits(preset_view, "playlist-list")

	# 終了メッセージのページ分割 (ページ + フィードバック案内の合計が4000文字以内)
	session = QuizSession(guild_id=1, channel_id=2, pl=None, query="")
	feedback_panel = session._feedback_notice_panel()  # noqa: SLF001
	feedback_len = text_display_length([panel_container(feedback_panel).to_component_dict()])
	question_lines = [f"{i}. `song` - nobody" for i in range(1, 201)]
	for page in session._end_panels("rank", question_lines):  # noqa: SLF001
		page_len = text_display_length([panel_container(page).to_component_dict()])
		assert page_len + feedback_len <= MAX_TEXT_DISPLAY_CHARS, (page_len, feedback_len)  # noqa: S101

	# ノード情報 (25件でもコンポーネント数・文字数上限内)
	node_panels = [components.Panel(title=f"Node: n{i}", description="x" * 500) for i in range(25)]
	node_containers = _build_node_containers(node_panels)
	_assert_limits(discord.ui.DesignerView(*node_containers), "node-info")


if __name__ == "__main__":
	import asyncio

	asyncio.run(_self_check())
