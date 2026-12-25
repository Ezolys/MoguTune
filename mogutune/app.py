import subprocess
import tomllib
from os import getenv
from pathlib import Path


class App:
	NAME: str
	VERSION: tuple[int, int, int]
	VERSION_STRING: str
	COPYRIGHT: str = "Copyright (C) 2026 Milkeyyy"

	DEVELOPER_NAME: str = "Milkeyyy"
	DEVELOPER_WEBSITE_URL: str = "https://milkeyyy.com"
	DEVELOPER_TWITTER_URL: str = "https://twitter.com/Milkeyyy_53"
	WEBSITE_URL: str = "https://mogutune.ezolys.com"
	REPOSITORY_URL: str = "https://github.com/Ezolys/MoguTune"

	_git_commit_hash: str | None = None

	@classmethod
	def get_git_commit_hash(cls) -> str:
		"""コミットハッシュを取得する (Coolify の SOURCE_COMMIT → git リポジトリ。取得できない場合は Unknown)"""
		if cls._git_commit_hash is None:
			# Coolify
			commit_hash = getenv("SOURCE_COMMIT", "").strip()
			if not commit_hash:
				try:
					res = subprocess.run(
						["git", "rev-parse", "HEAD"],  # noqa: S607  # PATH から解決される git を利用する
						check=True,
						capture_output=True,
						text=True,
						timeout=5,
					)
				except Exception:  # git 未導入・git リポジトリでない・タイムアウト
					commit_hash = "Unknown"
				else:
					commit_hash = res.stdout.strip() or "Unknown"
			cls._git_commit_hash = commit_hash
		return cls._git_commit_hash

	@classmethod
	def load_pyproject(cls) -> None:
		"""pyproject.toml からアプリの情報を読み込む"""
		with Path("./pyproject.toml").open("rb") as f:
			d = tomllib.load(f)
		cls.NAME = d["project"]["description"]
		cls.VERSION = d["project"]["version"].split(".")
		cls.VERSION_STRING = d["project"]["version"]


App.load_pyproject()
