# Copyright (c) 2026 Milkeyyy

"""/about に表示する各バックエンドのバージョン情報の取得と整形"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from mogutune.chorus import YTMostReplayedAPI
from mogutune.storage import storage

if TYPE_CHECKING:
	import sonolink

logger = logging.getLogger(__name__)

BACKEND_TIMEOUT_S = 1.5
"""バックエンドごとの取得タイムアウト (秒)。Discord の 3 秒制限に収める"""
MAX_FIELD_CHARS = 1024
"""Embed フィールドの値の最大文字数"""


def _version_text(version: object) -> str:
	"""バージョン値を表示用に整形する (未取得は Unknown)"""
	return f"`v{version}`" if isinstance(version, str) and version else "Unknown"


def _format_api_lines(result: dict | None) -> list[str]:
	"""YTMostReplayedAPI と SheetSage Worker の表示行を返す"""
	if result is None:
		return ["- YTMostReplayedAPI: Unknown", "- SheetSage Worker: Unknown"]
	lines = [f"- YTMostReplayedAPI: {_version_text(result.get('api'))}"]
	worker = result.get("worker")
	worker_version = worker.get("version") if isinstance(worker, dict) else None
	if not isinstance(worker_version, str) or not worker_version:
		lines.append("- SheetSage Worker: Unknown")
		return lines
	suffix = "" if worker.get("online") else " (offline)"
	lines.append(f"- SheetSage Worker: {_version_text(worker_version)}{suffix}")
	return lines


async def _fetch_api_lines() -> list[str]:
	"""バックエンド API から API とワーカーのバージョンを取得する"""
	try:
		return _format_api_lines(await YTMostReplayedAPI.get_backend_version())
	except Exception:
		logger.debug("YTMostReplayedAPI のバージョン取得に失敗", exc_info=True)
		return _format_api_lines(None)


async def _fetch_lavalink_lines(nodes: list[sonolink.Node]) -> list[str]:
	"""Lavalink ノードごとのバージョン・プラグインの表示行を返す"""
	if not nodes:
		return ["- Lavalink: Unknown"]
	multiple = len(nodes) > 1
	lines: list[str] = []
	for index, node in enumerate(nodes, start=1):
		label = f"Lavalink #{index}" if multiple else "Lavalink"
		if not node.is_connected:
			lines.append(f"- {label}: Unknown")
			continue
		try:
			info = await asyncio.wait_for(node.fetch_info(), timeout=BACKEND_TIMEOUT_S)
			plugins = ", ".join(f"`{plugin.name} v{plugin.version}`" for plugin in info.plugins)
			value = _version_text(info.version.semver) + (f" ({plugins})" if plugins else "")
		except Exception:
			logger.debug("Lavalink のバージョン取得に失敗", exc_info=True)
			value = "Unknown"
		lines.append(f"- {label}: {value}")
	return lines


async def _fetch_dashboard_line() -> str:
	"""ダッシュボードが保存したバージョンの表示行を返す"""
	try:
		info = await storage.get_dashboard_info()
	except Exception:
		logger.debug("ダッシュボードのバージョン取得に失敗", exc_info=True)
		return "- Dashboard: Unknown"
	version = info.get("version") if isinstance(info, dict) else None
	return f"- Dashboard: {_version_text(version)}"


def format_backend_field(lines: list[str], limit: int = MAX_FIELD_CHARS) -> str:
	"""取得した行を Embed フィールドの文字数上限に収まるよう切り詰める"""
	text = "\n".join(lines)
	if len(text) <= limit:
		return text
	return text[: limit - 1] + "…"


async def collect_backend_lines(nodes: list[sonolink.Node]) -> list[str]:
	"""各バックエンドのバージョン表示行を並列に取得する"""
	api_lines, lavalink_lines, dashboard_line = await asyncio.gather(
		_fetch_api_lines(),
		_fetch_lavalink_lines(nodes),
		_fetch_dashboard_line(),
	)
	return [*api_lines, *lavalink_lines, dashboard_line]


def _self_check() -> None:
	"""純粋ロジックの自己チェック"""
	assert format_backend_field(["a", "b"]) == "a\nb"  # noqa: S101
	limit = 10
	clipped = format_backend_field(["abcdef", "ghijkl"], limit=limit)
	assert len(clipped) == limit  # noqa: S101
	assert clipped.endswith("…")  # noqa: S101

	assert _version_text(None) == "Unknown"  # noqa: S101
	assert _version_text("") == "Unknown"  # noqa: S101
	assert _version_text("1.2.3") == "`v1.2.3`"  # noqa: S101
	assert _format_api_lines(None) == ["- YTMostReplayedAPI: Unknown", "- SheetSage Worker: Unknown"]  # noqa: S101
	assert _format_api_lines({"api": "0.6.1", "worker": {"version": "0.6.1", "online": True}}) == [  # noqa: S101
		"- YTMostReplayedAPI: `v0.6.1`",
		"- SheetSage Worker: `v0.6.1`",
	]
	assert _format_api_lines({"api": "0.6.1", "worker": {"version": "0.6.1", "online": False}}) == [  # noqa: S101
		"- YTMostReplayedAPI: `v0.6.1`",
		"- SheetSage Worker: `v0.6.1` (offline)",
	]
	assert _format_api_lines({"api": "0.6.1", "worker": None}) == [  # noqa: S101
		"- YTMostReplayedAPI: `v0.6.1`",
		"- SheetSage Worker: Unknown",
	]
	assert _format_api_lines({"api": None, "worker": {"version": None, "online": False}}) == [  # noqa: S101
		"- YTMostReplayedAPI: Unknown",
		"- SheetSage Worker: Unknown",
	]
	print("about self-check passed")  # noqa: T201


if __name__ == "__main__":
	_self_check()
