import asyncio
import logging
import traceback
from os import getenv
from typing import ClassVar

from httpx2 import AsyncClient

logger = logging.getLogger(__name__)

# 先読みタスクの参照保持 (GC による中断を防ぐ)
_prefetch_tasks: set[asyncio.Task[int | None]] = set()


class YTMostReplayedAPI:
	_API_URL: ClassVar[str] = getenv("BACKEND_API_URL", "http://localhost") + "/"
	cl = AsyncClient()

	@classmethod
	async def get_chorus_info(cls, youtube_url: str) -> int | None:
		"""YTMostReplayedAPI サビ部分のデータを取得して、サビ開始2秒前の再生位置 (ミリ秒) を返す"""
		logger.debug("YTMostReplayedAPI 情報取得")
		try:
			res = await cls.cl.get(
				cls._API_URL + "chorus",
				params={"url": youtube_url},
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=3,
			)
			if res.status_code == 200:
				d = res.json()
				if d.get("data") is not None:
					start_time = d["data"].get("start_time")
					if start_time is not None:
						# サビ頭からではなく2秒前から再生する
						return max(int(start_time * 1000) - 2000, 0)
		except Exception:
			logger.error("YTMostReplayedAPI 情報取得失敗")
			logger.error(traceback.format_exc())
		return None

	@classmethod
	def start_analysis_prefetch(cls, urls: list[str]) -> None:
		"""サビ解析をバックグラウンドで開始する (結果は使わない。バックエンドへの解析依頼が目的)"""
		for url in dict.fromkeys(urls):
			task = asyncio.create_task(cls.get_chorus_info(url))
			_prefetch_tasks.add(task)
			task.add_done_callback(_prefetch_tasks.discard)

	@classmethod
	async def send_feedback(cls, payload: dict[str, object]) -> bool:
		"""フィードバックをバックエンドへ送信する (成功時 True)"""
		try:
			res = await cls.cl.post(
				cls._API_URL + "feedback",
				json=payload,
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=5,
			)
			if res.status_code == 200:
				return True
			logger.warning("フィードバック送信失敗 - ステータスコード: %s", res.status_code)
		except Exception:
			logger.exception("フィードバック送信失敗")
		return False

	@classmethod
	async def get_title_overrides(
		cls,
		video_ids: list[str],
		track_uris: list[str] | None = None,
	) -> dict[str, dict[str, object]]:
		"""動画ID・曲URI一覧に対応する楽曲名の手動上書きを取得する (失敗時は空辞書)"""
		if not video_ids and not track_uris:
			return {}
		try:
			payload: dict[str, list[str]] = {"video_ids": video_ids}
			if track_uris:
				payload["track_uris"] = track_uris
			res = await cls.cl.post(
				cls._API_URL + "overrides/titles/resolve",
				json=payload,
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=3,
			)
			if res.status_code == 200:
				d = res.json()
				data = d.get("data")
				if isinstance(data, dict):
					overrides = data.get("overrides")
					if isinstance(overrides, dict):
						return overrides
			else:
				logger.warning("楽曲名の上書き取得失敗 - ステータスコード: %s", res.status_code)
		except Exception:
			logger.debug("楽曲名の上書き取得失敗", exc_info=True)
		return {}

	@classmethod
	async def get_backend_version(cls) -> dict | None:
		"""バックエンド API と解析ワーカーのバージョンを取得する (未設定・失敗時は None)"""
		if not getenv("BACKEND_API_URL", "").strip():
			return None
		try:
			res = await cls.cl.get(
				cls._API_URL + "version",
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=1.5,
			)
			if res.status_code == 200:  # noqa: PLR2004
				d = res.json()
				info = d.get("info")
				data = d.get("data")
				worker = data.get("worker") if isinstance(data, dict) else None
				return {
					"api": info.get("version") if isinstance(info, dict) else None,
					"worker": worker if isinstance(worker, dict) else None,
				}
			logger.warning("バックエンドバージョン取得失敗 - ステータスコード: %s", res.status_code)
		except Exception:
			logger.debug("バックエンドバージョン取得失敗", exc_info=True)
		return None

	@classmethod
	async def get_analysis_status(cls, urls: list[str], *, timeout_seconds: float = 2) -> dict | None:
		"""サビ解析の完了状況を取得する (失敗時は None)"""
		logger.debug("サビ解析ステータス取得")
		try:
			res = await cls.cl.post(
				cls._API_URL + "analysis/status",
				json={"urls": urls},
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=timeout_seconds,
			)
			if res.status_code == 200:
				d = res.json()
				data = d.get("data")
				if isinstance(data, dict):
					return data
		except Exception:
			logger.exception("サビ解析ステータス取得失敗")
		return None
