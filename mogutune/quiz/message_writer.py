# Copyright (c) 2026 Milkeyyy

import asyncio
import contextlib
import logging
from dataclasses import dataclass

import discord

from mogutune.debug_logger import DebugLogger

logger = logging.getLogger(__name__)

APPLY_DEBOUNCE_SECONDS = 0.2
"""連続した状態変更を1回の編集にまとめるための待ち時間 (秒)"""

VERIFY_DELAY_SECONDS = 0.7
"""編集が反映されたかを確認するまでの待ち時間 (秒)"""

REAPPLY_DELAY_SECONDS = 1.5
"""反映されていない場合に再適用するまでの待ち時間 (秒)"""

MAX_APPLY_ATTEMPTS = 3
"""1つの状態を適用する最大試行回数"""


def _sanitize_value(value: object) -> object:
	"""比較に不要な API 採番の id を除いて正規化する"""
	if isinstance(value, dict):
		return {key: _sanitize_value(item) for key, item in value.items() if key != "id"}
	if isinstance(value, list):
		return [_sanitize_value(item) for item in value]
	return value


def _emoji_signature(emoji: object) -> tuple[object, object] | None:
	"""絵文字の表示内容 (名前・ID) を返す"""
	if isinstance(emoji, dict):
		return (emoji.get("name"), emoji.get("id"))
	return None


def _component_signature(components: list[dict[str, object]]) -> list[object]:
	"""コンポーネントツリーの表示内容と操作状態の並びを返す"""
	signature: list[object] = []
	for component in components:
		component_type = component.get("type")
		if component_type == int(discord.ComponentType.container):
			children = component.get("components")
			signature.append(
				(
					component_type,
					component.get("accent_color") or None,
					bool(component.get("spoiler", False)),
					_component_signature(children if isinstance(children, list) else []),
				)
			)
		elif component_type == int(discord.ComponentType.text_display):
			signature.append((component_type, component.get("content") or ""))
		elif component_type == int(discord.ComponentType.section):
			children = component.get("components")
			accessory = component.get("accessory")
			signature.append(
				(
					component_type,
					_component_signature(children if isinstance(children, list) else []),
					_component_signature([accessory]) if isinstance(accessory, dict) else [],
				)
			)
		elif component_type == int(discord.ComponentType.thumbnail):
			media = component.get("media")
			url = media.get("url") if isinstance(media, dict) else None
			signature.append(
				(
					component_type,
					url,
					component.get("description") or "",
					bool(component.get("spoiler", False)),
				)
			)
		elif component_type == int(discord.ComponentType.separator):
			spacing = component.get("spacing")
			signature.append(
				(
					component_type,
					bool(component.get("divider", True)),
					spacing if isinstance(spacing, int) else 1,
				)
			)
		elif component_type == int(discord.ComponentType.action_row):
			children = component.get("components")
			signature.append((component_type, _component_signature(children if isinstance(children, list) else [])))
		elif component_type == int(discord.ComponentType.button):
			style = component.get("style")
			signature.append(
				(
					component_type,
					component.get("custom_id"),
					component.get("label") or "",
					style if isinstance(style, int) else 0,
					bool(component.get("disabled", False)),
					_emoji_signature(component.get("emoji")),
					component.get("url"),
				)
			)
		elif component_type == int(discord.ComponentType.string_select):
			options = component.get("options")
			normalized_options = (
				[
					(
						option.get("label"),
						option.get("value"),
						option.get("description") or "",
						bool(option.get("default", False)),
					)
					for option in options
					if isinstance(option, dict)
				]
				if isinstance(options, list)
				else []
			)
			min_values = component.get("min_values")
			max_values = component.get("max_values")
			signature.append(
				(
					component_type,
					component.get("custom_id"),
					component.get("placeholder") or "",
					min_values if isinstance(min_values, int) else 1,
					max_values if isinstance(max_values, int) else 1,
					bool(component.get("disabled", False)),
					normalized_options,
				)
			)
		elif component_type == int(discord.ComponentType.media_gallery):
			items = component.get("items")
			normalized_items: list[tuple[object, object, bool]] = []
			if isinstance(items, list):
				for item in items:
					if isinstance(item, dict):
						media = item.get("media")
						normalized_items.append(
							(
								media.get("url") if isinstance(media, dict) else None,
								item.get("description") or "",
								bool(item.get("spoiler", False)),
							)
						)
			signature.append((component_type, normalized_items))
		else:
			sanitized = {key: _sanitize_value(value) for key, value in component.items() if key != "id"}
			signature.append((component_type, sanitized))
	return signature


def _view_signature(view: discord.ui.DesignerView) -> list[object]:
	"""表示したい V2 ビューのシグネチャを返す"""
	return _component_signature(view.to_components())


@dataclass
class _MessageState:
	"""メッセージに表示したい状態"""

	view: discord.ui.DesignerView


class QuizMessageWriter:
	"""メッセージ編集を直列化・合流し、反映されるまで再適用する単一ライター

	Discord側で編集が巻き戻る事象 (discord-api-docs #7980 / #8631) への対策として、
	同じメッセージへの編集を1つのワーカーから順に送信し、編集後に反映を確認して
	反映されていなければ再適用する。進行判定は呼び出し側の状態を正とするため、
	ここでの反映失敗は進行を止めない。
	"""

	def __init__(self, message: discord.Message, *, guild_id: int, label: str) -> None:
		self._message = message
		self._guild_id = guild_id
		self._label = label
		self._desired: _MessageState | None = None
		self._dirty = asyncio.Event()
		self._closed = False
		self._reported_not_reflected = False
		self._task = asyncio.create_task(self._run(), name=f"quiz-message-writer-{message.id}")
		self._task.add_done_callback(self._on_task_done)

	def set_state(self, view: discord.ui.DesignerView) -> None:
		"""表示したい状態を設定する (実際の編集はワーカーが直列に行う)"""
		if self._closed:
			return
		self._desired = _MessageState(view=view)
		self._dirty.set()

	def close(self) -> None:
		"""ライターを停止する (保留中の編集は破棄する)"""
		if self._closed:
			return
		self._closed = True
		self._dirty.set()
		self._task.cancel()

	def _on_task_done(self, task: asyncio.Task) -> None:
		"""ワーカーが異常終了した場合にログへ残す"""
		if task.cancelled():
			return
		exception = task.exception()
		if exception is not None:
			logger.error("%s: ライターの処理が異常終了しました: %r", self._label, exception)

	async def _run(self) -> None:
		"""最新の状態を直列に適用するワーカー"""
		while not self._closed:
			await self._dirty.wait()
			# 連続する状態変更をまとめる (途中状態は最新の状態で上書きする)
			await asyncio.sleep(APPLY_DEBOUNCE_SECONDS)
			self._dirty.clear()
			state = self._desired
			if state is not None:
				await self._apply(state)

	async def _apply(self, state: _MessageState) -> None:
		"""状態を適用し、反映されるまで再適用する"""
		for attempt in range(1, MAX_APPLY_ATTEMPTS + 1):
			try:
				await self._message.edit(view=state.view)
			except discord.errors.NotFound:
				self._closed = True
				return
			except Exception as e:
				logger.warning("%s: メッセージ編集に失敗 (%d/%d): %s", self._label, attempt, MAX_APPLY_ATTEMPTS, e)
				await asyncio.sleep(REAPPLY_DELAY_SECONDS)
				continue

			# より新しい状態が設定されている場合は、この状態の反映確認は行わない
			if self._desired is not state:
				return
			await asyncio.sleep(VERIFY_DELAY_SECONDS)
			if self._desired is not state or self._closed:
				return
			if await self._is_reflected(state):
				return
			logger.warning("%s: 編集が反映されませんでした (試行 %d/%d)", self._label, attempt, MAX_APPLY_ATTEMPTS)
			await asyncio.sleep(REAPPLY_DELAY_SECONDS)
		await self._report_not_reflected(state)

	async def _is_reflected(self, state: _MessageState) -> bool:
		"""編集内容がメッセージに反映されているかを確認する (確認不能な場合は反映済みとして扱う)"""
		try:
			fetched = await self._message.channel.fetch_message(self._message.id)
		except discord.errors.NotFound:
			self._closed = True
			return True
		except Exception:
			logger.debug("%s: 編集の反映確認に失敗しました", self._label, exc_info=True)
			return True

		expected = _view_signature(state.view)
		actual = _component_signature([component.to_dict() for component in fetched.components])
		return expected == actual

	async def _report_not_reflected(self, state: _MessageState) -> None:
		"""再適用しても反映されなかった場合に内部エラーとして記録する (ライターにつき1回)"""
		if self._closed or self._desired is not state or self._reported_not_reflected:
			return
		self._reported_not_reflected = True
		logger.warning("%s: 編集を再適用しても反映されませんでした (message=%s)", self._label, self._message.id)
		with contextlib.suppress(Exception):
			await DebugLogger.report_internal_error(
				f"メッセージ編集が再適用後も反映されませんでした。\n- Message: {self._message.id}\n- Label: {self._label}",
				description=f"{self._label}: メッセージ {self._message.id} の編集が反映されませんでした",
				source="message_writer",
				guild_id=self._guild_id,
			)
