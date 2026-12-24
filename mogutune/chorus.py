import asyncio
import logging
from os import getenv
from typing import Any, ClassVar

from httpx2 import AsyncClient

from mogutune.url_utils import is_youtube_url

logger = logging.getLogger(__name__)

# 先読みタスクの参照保持 (GC による中断を防ぐ)
_prefetch_tasks: set[asyncio.Task[Any]] = set()


class YTMostReplayedAPI:
	_API_URL: ClassVar[str] = getenv("BACKEND_API_URL", "http://localhost") + "/"
	# BACKEND_API_URL が未設定・空文字なら API 呼び出しを一切行わない
	_HAS_API: ClassVar[bool] = bool(getenv("BACKEND_API_URL", "").strip())
	cl = AsyncClient()

	@classmethod
	async def get_chorus_info(cls, youtube_url: str) -> int | None:  # noqa: PLR0911
		"""Backend API からサビ部分のデータを取得して、サビ開始2秒前の再生位置 (ミリ秒) を返す"""
		if not cls._HAS_API:
			return None
		if not is_youtube_url(youtube_url):
			logger.warning("Backend API /chorus: 許可されていない URL のため送信を中止: %s", youtube_url)
			return None
		logger.debug("Backend API 情報取得")
		try:
			res = await cls.cl.get(
				cls._API_URL + "chorus",
				params={"url": youtube_url},
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=3,
			)
			if res.status_code != 200:
				logger.warning("Backend API /chorus 失敗: status=%s url=%s", res.status_code, youtube_url)
				return None
			d = res.json()
			data = d.get("data")
			if data is None:
				logger.warning("Backend API /chorus: data なし url=%s", youtube_url)
				return None
			start_time = data.get("start_time")
			if start_time is None:
				logger.warning("Backend API /chorus: start_time なし url=%s", youtube_url)
				return None
			# サビ頭からではなく2秒前から再生する
			return max(int(start_time * 1000) - 2000, 0)
		except Exception as e:
			logger.exception("Backend API 情報取得失敗: %s url=%s", type(e).__name__, youtube_url)
		return None

	@classmethod
	async def request_analysis(cls, youtube_url: str) -> None:
		"""バックエンドへサビ解析を依頼する (結果は使わない)"""
		if not cls._HAS_API:
			return
		if not is_youtube_url(youtube_url):
			logger.warning("Backend API /structure: 許可されていない URL のため送信を中止: %s", youtube_url)
			return
		try:
			await cls.cl.get(
				cls._API_URL + "structure",
				params={"url": youtube_url},
				headers={"Secret": getenv("BACKEND_API_SECRET", "")},
				timeout=3,
			)
		except Exception:
			logger.debug("サビ解析の依頼に失敗", exc_info=True)

	@classmethod
	def start_analysis_prefetch(cls, urls: list[str]) -> None:
		"""未解析曲のサビ解析を依頼する"""
		for url in dict.fromkeys(urls):
			task = asyncio.create_task(cls.request_analysis(url))
			_prefetch_tasks.add(task)
			task.add_done_callback(_prefetch_tasks.discard)

	@classmethod
	async def send_feedback(cls, payload: dict[str, object]) -> bool:
		"""フィードバックをバックエンドへ送信する (成功時 True)"""
		if not cls._HAS_API:
			return False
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
		if not cls._HAS_API:
			return {}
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
		if not cls._HAS_API:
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
		if not cls._HAS_API:
			return None
		valid_urls = [url for url in urls if is_youtube_url(url)]
		if not valid_urls:
			return None
		logger.debug("サビ解析ステータス取得")
		try:
			res = await cls.cl.post(
				cls._API_URL + "analysis/status",
				json={"urls": valid_urls},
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
