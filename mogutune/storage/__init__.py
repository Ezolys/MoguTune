# Copyright (c) 2026 Milkeyyy

"""ストレージバックエンドの選択"""

from __future__ import annotations

from os import getenv

from mogutune.storage.base import Storage

BACKEND_MONGO = "mongo"
BACKEND_JSON = "json"


def create_storage() -> Storage:
	"""STORAGE_BACKEND に応じたストレージを生成する"""
	backend = getenv("STORAGE_BACKEND", BACKEND_MONGO).strip().lower() or BACKEND_MONGO
	if backend == BACKEND_JSON:
		from mogutune.storage.json_store import JsonStorage  # noqa: PLC0415

		return JsonStorage()
	if backend == BACKEND_MONGO:
		from mogutune.storage.mongo import MongoStorage  # noqa: PLC0415

		return MongoStorage()
	message = f"不正な STORAGE_BACKEND です: {backend} (mongo または json を指定してください)"
	raise ValueError(message)


storage: Storage = create_storage()

__all__ = ["Storage", "create_storage", "storage"]
