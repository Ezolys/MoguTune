# Copyright (c) 2026 Milkeyyy

"""Windows 向けのポータブル起動ランチャー (Docker / MongoDB 不要)"""

from __future__ import annotations

import argparse
import ctypes
import getpass
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
	import http.client
	from io import BufferedWriter

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
DOWNLOAD_DIR = RUNTIME_DIR / "downloads"
LAVALINK_DIR = RUNTIME_DIR / "lavalink"
JAVA_DIR = RUNTIME_DIR / "java"
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"

UV_VERSION = "0.13.5"
LAVALINK_VERSION = "4.2.2"
LAVALINK_JAR_URL = f"https://github.com/lavalink-devs/Lavalink/releases/download/{LAVALINK_VERSION}/Lavalink.jar"
ADOPTIUM_API_URL = "https://api.adoptium.net/v3/assets/latest/17/hotspot?architecture=x64&image_type=jre&os=windows&vendor=eclipse"
USER_AGENT = "MoguTune-Launcher"

MAX_JSON_BYTES = 10 * 1024 * 1024
"""JSON レスポンスの上限 (バイト)。異常な応答によるメモリ枯渇を防ぐ"""
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
"""ダウンロードの合計上限 (バイト)。JRE / Lavalink の実サイズを大きく上回る値"""
DOWNLOAD_TIMEOUT_SECONDS = 600
"""1ダウンロードあたりの制限時間 (秒)"""
MAX_ZIP_MEMBERS = 20000
"""ZIP のエントリ数上限"""
MAX_ZIP_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
"""ZIP の展開後合計サイズ上限"""

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_HANDLE: int | None = None

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _print_step(message: str) -> None:
	print(f"\n== {message} ==", flush=True)


def _env_int(env: dict[str, str], key: str, default: int) -> int:
	value = env.get(key, "").strip() or str(default)
	try:
		return int(value)
	except ValueError as e:
		message = f"{key} が不正です: {value}"
		raise RuntimeError(message) from e


def read_env(path: Path) -> dict[str, str]:
	"""KEY=VALUE 形式の .env を読み込む"""
	result: dict[str, str] = {}
	if not path.exists():
		return result
	for line in path.read_text(encoding="utf-8-sig").splitlines():
		stripped = line.strip()
		if not stripped or stripped.startswith("#") or "=" not in stripped:
			continue
		key, value = stripped.split("=", 1)
		value = value.strip()
		if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
			value = value[1:-1]
		result[key.strip()] = value
	return result


def write_env_value(path: Path, key: str, value: str) -> None:
	"""既存行を置き換え、無ければ末尾に追加する"""
	lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
	replaced = False
	for index, line in enumerate(lines):
		if line.strip().startswith(f"{key}="):
			lines[index] = f"{key}={value}"
			replaced = True
			break
	if not replaced:
		lines.append(f"{key}={value}")
	path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def is_placeholder_db_uri(uri: str) -> bool:
	"""DB_URI が未設定・サンプル値か"""
	value = uri.strip()
	return not value or "fqdn" in value or "user:password@" in value


def is_local_host(host: str) -> bool:
	"""ローカルホストか"""
	return host.strip().lower() in {"localhost", "127.0.0.1", "::1", "[::1]"}


def resolve_backend(env: dict[str, str]) -> str:
	"""STORAGE_BACKEND を決める (明示 > DB_URI の有無 > json)"""
	value = env.get("STORAGE_BACKEND", "").strip().lower()
	if value:
		if value not in {"mongo", "json"}:
			message = f"STORAGE_BACKEND が不正です: {value} (mongo または json)"
			raise RuntimeError(message)
		return value
	return "json" if is_placeholder_db_uri(env.get("DB_URI", "")) else "mongo"


def parse_mongo_host(uri: str) -> tuple[str, int] | None:
	"""MongoDB URI からホストとポートを取り出す"""
	parsed = urllib.parse.urlparse(uri)
	if parsed.scheme not in {"mongodb", "mongodb+srv"} or not parsed.hostname:
		return None
	return parsed.hostname, parsed.port or 27017


def ensure_env() -> dict[str, str]:
	"""初回の .env 作成と TOKEN 入力を処理する"""
	if not ENV_PATH.exists():
		if not ENV_EXAMPLE.exists():
			message = ".env.example がありません"
			raise RuntimeError(message)
		shutil.copyfile(ENV_EXAMPLE, ENV_PATH)
		write_env_value(ENV_PATH, "DB_URI", "")
		write_env_value(ENV_PATH, "STORAGE_BACKEND", "json")
		print("初回設定: .env を作成しました (JSONモード)")

	env = read_env(ENV_PATH)
	if not env.get("TOKEN", "").strip():
		print("Discord Bot Token を入力してください (入力は表示されません)")
		token = getpass.getpass("TOKEN: ").strip()
		if not token:
			message = "TOKEN が入力されませんでした"
			raise RuntimeError(message)
		write_env_value(ENV_PATH, "TOKEN", token)
		env["TOKEN"] = token
	return ensure_lavalink_password(env)


def needs_new_lavalink_password(value: str | None) -> bool:
	"""Lavalink パスワードが未設定または既定値かどうかを返す"""
	normalized = (value or "").strip()
	return not normalized or normalized == "youshallnotpass"


def ensure_lavalink_password(env: dict[str, str]) -> dict[str, str]:
	"""Lavalink パスワードが未設定・既定値ならランダム生成して .env に保存する"""
	if needs_new_lavalink_password(env.get("LAVALINK_PASSWORD")):
		password = secrets.token_urlsafe(24)
		write_env_value(ENV_PATH, "LAVALINK_PASSWORD", password)
		env["LAVALINK_PASSWORD"] = password
		print("Lavalink のランダムパスワードを .env に生成しました")
	return env


def require_lavalink_password(env: dict[str, str]) -> str:
	"""Lavalink パスワードを返す (未設定・既定値はエラー)"""
	password = env.get("LAVALINK_PASSWORD", "").strip()
	if needs_new_lavalink_password(password):
		message = "LAVALINK_PASSWORD が設定されていません (.env に強力なパスワードを設定してください)"
		raise RuntimeError(message)
	return password


def validate_mongo(env: dict[str, str]) -> None:
	"""MongoDB モードの接続先設定を検証する"""
	uri = env.get("DB_URI", "").strip()
	if is_placeholder_db_uri(uri):
		message = "DB_URI が未設定です。MongoDB / Atlas を使う場合は DB_URI を設定してください (JSONなら STORAGE_BACKEND=json)"
		raise RuntimeError(message)
	parsed = parse_mongo_host(uri)
	if parsed is None:
		message = f"DB_URI の形式が不正です: {uri.split('@')[-1]}"
		raise RuntimeError(message)
	host, port = parsed
	if is_local_host(host) and not port_open(host, port):
		message = f"MongoDB ({host}:{port}) に接続できません。STORAGE_BACKEND=json にするか、MongoDB を起動してください"
		raise RuntimeError(message)


def port_open(host: str, port: int) -> bool:
	"""TCP 接続できるか"""
	try:
		with socket.create_connection((host, port), timeout=1):
			return True
	except OSError:
		return False


def is_lavalink(port: int, password: str) -> bool:
	"""既存プロセスが Lavalink か /version で確認する"""
	request = urllib.request.Request(
		f"http://127.0.0.1:{port}/version",
		headers={"Authorization": password, "User-Agent": USER_AGENT},
	)
	try:
		with _LOCAL_OPENER.open(request, timeout=2) as response:
			body = response.read().decode("utf-8", errors="replace").strip()
	except Exception:
		return False
	return re.match(r"\d+\.\d+", body) is not None


def parse_java_major(text: str) -> int:
	"""java -version の出力からメジャーバージョンを取り出す"""
	match = re.search(r'version "(\d+)(?:\.(\d+))?', text)
	if match is None:
		return 0
	major = int(match.group(1))
	minor = int(match.group(2) or 0)
	return minor if major == 1 else major


def java_major_from_command(command: list[str]) -> int:
	"""指定した Java 実行ファイルのメジャーバージョンを返す"""
	try:
		result = subprocess.run(
			[*command, "-version"],
			capture_output=True,
			text=True,
			encoding="utf-8",
			errors="replace",
			timeout=20,
			check=False,
		)
	except (OSError, subprocess.SubprocessError):
		return 0
	return parse_java_major(result.stdout + result.stderr)


def find_java() -> list[str] | None:
	"""Java 17+ を探す (PATH → ポータブル JRE)"""
	java = shutil.which("java")
	if java is not None and java_major_from_command([java]) >= 17:
		return [java]
	for candidate in sorted(JAVA_DIR.glob("**/bin/java.exe")):
		if java_major_from_command([str(candidate)]) >= 17:
			return [str(candidate)]
	return None


def fetch_json(url: str) -> Any:
	"""JSON を取得する (応答サイズに上限を設ける)"""
	request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
	with urllib.request.urlopen(request, timeout=30) as response:
		data = response.read(MAX_JSON_BYTES + 1)
	if len(data) > MAX_JSON_BYTES:
		message = f"レスポンスが大きすぎます: {url}"
		raise RuntimeError(message)
	return json.loads(data.decode("utf-8"))


def sha256_file(path: Path) -> str:
	"""SHA-256 を計算する"""
	digest = hashlib.sha256()
	with path.open("rb") as file:
		for chunk in iter(lambda: file.read(1024 * 1024), b""):
			digest.update(chunk)
	return digest.hexdigest()


def _print_progress(label: str, done: int, total: int | None) -> None:
	if total:
		percent = done / total * 100
		print(f"\r  {label}: {percent:5.1f}% ({done / 1e6:.1f}/{total / 1e6:.1f} MB)", end="", flush=True)
	else:
		print(f"\r  {label}: {done / 1e6:.1f} MB", end="", flush=True)


def _copy_response_to_file(response: http.client.HTTPResponse, file: BufferedWriter, *, label: str, done: int, total: int | None) -> int:
	"""レスポンスを .part ファイルへコピーする (サイズ・時間上限つき)。書き込み後の合計バイト数を返す"""
	deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
	while True:
		chunk = response.read(1024 * 1024)
		if not chunk:
			return done
		done += len(chunk)
		if done > MAX_DOWNLOAD_BYTES:
			message = f"{label} のダウンロードサイズが上限 ({MAX_DOWNLOAD_BYTES / 1e6:.0f} MB) を超えました"
			raise RuntimeError(message)
		if time.monotonic() > deadline:
			message = f"{label} のダウンロードが制限時間 ({DOWNLOAD_TIMEOUT_SECONDS} 秒) を超えました"
			raise RuntimeError(message)
		file.write(chunk)
		_print_progress(label, done, total)


def download(url: str, dest: Path, *, label: str, checksum: str | None = None) -> None:
	"""進捗表示・中断再開・チェックサム検証つきダウンロード"""
	dest.parent.mkdir(parents=True, exist_ok=True)
	if dest.exists() and dest.stat().st_size > 0:
		if checksum is None or sha256_file(dest) == checksum:
			return
		dest.unlink()

	part = dest.with_name(dest.name + ".part")
	offset = part.stat().st_size if part.exists() else 0
	request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
	if offset:
		request.add_header("Range", f"bytes={offset}-")
	try:
		response = urllib.request.urlopen(request, timeout=60)
	except urllib.error.HTTPError as e:
		if e.code == 416:
			part.unlink(missing_ok=True)
			download(url, dest, label=label, checksum=checksum)
			return
		raise

	with response:
		if offset and getattr(response, "status", 200) != 206:
			offset = 0
		total_header = response.headers.get("Content-Length")
		total = offset + int(total_header) if total_header and total_header.isdigit() else None
		if total is not None and total > MAX_DOWNLOAD_BYTES:
			message = f"{label} のダウンロードサイズが上限を超えています"
			raise RuntimeError(message)
		mode = "ab" if offset else "wb"
		try:
			with part.open(mode) as file:
				_copy_response_to_file(response, file, label=label, done=offset, total=total)
		except Exception:
			# 中断した .part を残さない (次回起動時に空き容量を圧迫しない)
			part.unlink(missing_ok=True)
			raise
	if total is not None:
		print()
	part.replace(dest)
	if checksum is not None and sha256_file(dest) != checksum:
		dest.unlink(missing_ok=True)
		message = f"{label} のチェックサムが一致しません"
		raise RuntimeError(message)
	if total is None:
		print(f"  {label}: 完了")


def validate_zip_members(members: list) -> None:
	"""ZIP のエントリ数・展開後サイズの上限を検査する (zip bomb 対策)"""
	if len(members) > MAX_ZIP_MEMBERS:
		message = f"ZIP のエントリ数が上限 ({MAX_ZIP_MEMBERS}) を超えています"
		raise RuntimeError(message)
	if sum(info.file_size for info in members) > MAX_ZIP_UNCOMPRESSED_BYTES:
		message = f"ZIP の展開後サイズが上限 ({MAX_ZIP_UNCOMPRESSED_BYTES / 1e6:.0f} MB) を超えています"
		raise RuntimeError(message)


def extract_zip(zip_path: Path, dest: Path) -> None:
	"""ZIP を展開する (エントリ数・展開後サイズの上限を検査する)"""
	dest.mkdir(parents=True, exist_ok=True)
	with zipfile.ZipFile(zip_path) as archive:
		validate_zip_members(archive.infolist())
		archive.extractall(dest)


def ensure_java() -> list[str]:
	"""Java 17+ を用意する (無ければ Temurin JRE を取得)"""
	existing = find_java()
	if existing is not None:
		print(f"Java を使用: {existing[0]}")
		return existing

	_print_step("Temurin JRE 17 を取得しています")
	assets = fetch_json(ADOPTIUM_API_URL)
	if not isinstance(assets, list) or not assets or not isinstance(assets[0], dict):
		message = "Temurin JRE の情報を取得できませんでした"
		raise RuntimeError(message)
	binary = assets[0].get("binary")
	if not isinstance(binary, dict):
		message = "Temurin JRE の binary 情報が不正です"
		raise RuntimeError(message)
	package = binary.get("package")
	if not isinstance(package, dict):
		message = "Temurin JRE の package 情報が不正です"
		raise RuntimeError(message)
	link = package.get("link")
	name = package.get("name")
	checksum = package.get("checksum")
	if not isinstance(link, str) or not isinstance(name, str):
		message = "Temurin JRE のダウンロード情報が不正です"
		raise RuntimeError(message)

	zip_path = DOWNLOAD_DIR / name
	download(link, zip_path, label=name, checksum=checksum if isinstance(checksum, str) else None)
	if JAVA_DIR.exists():
		shutil.rmtree(JAVA_DIR)
	extract_zip(zip_path, JAVA_DIR)
	java = find_java()
	if java is None:
		message = "Temurin JRE の展開後に java.exe が見つかりません"
		raise RuntimeError(message)
	print(f"Java を使用: {java[0]}")
	return java


def ensure_lavalink_jar() -> Path:
	"""Lavalink.jar を取得する"""
	dest = LAVALINK_DIR / f"Lavalink-{LAVALINK_VERSION}.jar"
	if dest.exists() and dest.stat().st_size > 50 * 1024 * 1024:
		return dest
	_print_step(f"Lavalink {LAVALINK_VERSION} を取得しています")
	download(LAVALINK_JAR_URL, dest, label=f"Lavalink {LAVALINK_VERSION}")
	return dest


def _yaml_escape(value: str) -> str:
	return value.replace("\\", "\\\\").replace('"', '\\"')


def patch_application_yml(text: str, *, port: int, password: str, client_id: str, client_secret: str) -> str:
	"""リポジトリの application.yml にローカル用の設定を差し込む"""

	def replace(pattern: str, replacement: str, label: str, *, required: bool = True) -> str:
		nonlocal text
		text, count = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
		if count != 1:
			if required:
				message = f"application.yml の {label} を置換できませんでした"
				raise RuntimeError(message)
			print(f"  {label} が見つからないためスキップします")
		return text

	replace(r"^  port: \d+$", f"  port: {port}", "server.port")
	replace(r"^  address: \S+$", "  address: 127.0.0.1", "server.address")
	replace(r'^    password: ".*"$', f'    password: "{_yaml_escape(password)}"', "lavalink.server.password")
	replace(
		r'^      clientId: ".*"$',
		f'      clientId: "{_yaml_escape(client_id)}"',
		"plugins.lavasrc.spotify.clientId",
		required=False,
	)
	replace(
		r'^      clientSecret: ".*"$',
		f'      clientSecret: "{_yaml_escape(client_secret)}"',
		"plugins.lavasrc.spotify.clientSecret",
		required=False,
	)
	return text


def write_lavalink_config(env: dict[str, str]) -> None:
	"""ローカル用の application.yml を生成する"""
	source = (ROOT / "application.yml").read_text(encoding="utf-8")
	text = patch_application_yml(
		source,
		port=_env_int(env, "LAVALINK_PORT", 2333),
		password=require_lavalink_password(env),
		client_id=env.get("PLUGINS_LAVASRC_SPOTIFY_CLIENT_ID", ""),
		client_secret=env.get("PLUGINS_LAVASRC_SPOTIFY_CLIENT_SECRET", ""),
	)
	LAVALINK_DIR.mkdir(parents=True, exist_ok=True)
	(LAVALINK_DIR / "application.yml").write_text(text, encoding="utf-8")


def stop_process(proc: subprocess.Popen | None) -> None:
	"""子プロセスをプロセスツリーごと停止する"""
	if proc is None or proc.poll() is not None:
		return
	if sys.platform == "win32":
		subprocess.run(
			["taskkill", "/PID", str(proc.pid), "/T", "/F"],
			capture_output=True,
			check=False,
		)
	else:
		proc.terminate()
	try:
		proc.wait(timeout=20)
	except subprocess.TimeoutExpired:
		proc.kill()
		proc.wait()


def tail_logs(log_dir: Path, lines: int = 30) -> str:
	"""最新ログの末尾を返す"""
	files = sorted(log_dir.glob("*.log"), key=lambda path: path.stat().st_mtime, reverse=True) if log_dir.exists() else []
	if not files:
		return "(ログなし)"
	return "\n".join(files[0].read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


def wait_for_lavalink(proc: subprocess.Popen, port: int, timeout: float = 300.0) -> None:
	"""Lavalink のポートが開くまで待つ"""
	deadline = time.monotonic() + timeout
	next_report = time.monotonic() + 10
	while time.monotonic() < deadline:
		code = proc.poll()
		if code is not None:
			message = f"Lavalink が終了しました (code={code})\n{tail_logs(LAVALINK_DIR / 'logs')}"
			raise RuntimeError(message)
		if port_open("127.0.0.1", port):
			print("Lavalink が起動しました")
			return
		if time.monotonic() >= next_report:
			print("  ... Lavalink 起動待ち (初回はプラグイン取得に時間がかかります)")
			next_report += 10
		time.sleep(1)
	message = f"Lavalink の起動がタイムアウトしました\n{tail_logs(LAVALINK_DIR / 'logs')}"
	raise RuntimeError(message)


def start_lavalink(env: dict[str, str]) -> subprocess.Popen | None:
	"""必要ならローカル Lavalink を起動する"""
	host = env.get("LAVALINK_HOST", "localhost").strip() or "localhost"
	port = _env_int(env, "LAVALINK_PORT", 2333)
	if not is_local_host(host):
		print(f"リモート Lavalink を使用: {host}:{port}")
		return None
	if port_open("127.0.0.1", port):
		password = require_lavalink_password(env)
		if is_lavalink(port, password):
			print("既存の Lavalink を再利用します")
			return None
		message = (
			f"ポート {port} は使用中ですが Lavalink として確認できません。停止するか LAVALINK_PASSWORD / LAVALINK_PORT を確認してください"
		)
		raise RuntimeError(message)

	java = ensure_java()
	jar = ensure_lavalink_jar()
	write_lavalink_config(env)
	print("Lavalink を起動しています...")
	proc = subprocess.Popen([*java, "-Xmx1G", "-jar", str(jar)], cwd=str(LAVALINK_DIR))
	_assign_job(proc)
	try:
		wait_for_lavalink(proc, port)
	except Exception:
		stop_process(proc)
		raise
	return proc


def start_bot(env: dict[str, str], backend: str) -> subprocess.Popen:
	"""Bot を起動する"""
	python = ROOT / ".venv" / "Scripts" / "python.exe"
	if not python.exists():
		message = "Python の仮想環境が見つかりません。start.bat から起動してください"
		raise RuntimeError(message)
	child_env = os.environ.copy()
	child_env.update(env)
	child_env["STORAGE_BACKEND"] = backend
	lavalink_host = env.get("LAVALINK_HOST", "").strip() or "localhost"
	local_lavalink = is_local_host(lavalink_host)
	child_env["LAVALINK_HOST"] = "127.0.0.1" if local_lavalink else lavalink_host
	child_env["LAVALINK_PORT"] = str(_env_int(env, "LAVALINK_PORT", 2333))
	child_env["LAVALINK_PASSWORD"] = require_lavalink_password(env)
	if local_lavalink:
		child_env["LAVALINK_SECURE"] = "false"
	if backend == "json":
		child_env.pop("DB_URI", None)
	print(f"Bot を起動しています (ストレージ: {backend})")
	proc = subprocess.Popen([str(python), "main.py"], cwd=str(ROOT), env=child_env)
	_assign_job(proc)
	return proc


def _setup_job() -> None:
	"""このプロセス終了時に子プロセスを道連れにする Job Object を作る"""
	global _JOB_HANDLE
	if sys.platform != "win32":
		return
	kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
	kernel32.CreateJobObjectW.restype = wintypes.HANDLE
	kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
	handle = kernel32.CreateJobObjectW(None, None)
	if not handle:
		return
	info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
	info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
	kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
	kernel32.SetInformationJobObject.restype = wintypes.BOOL
	if not kernel32.SetInformationJobObject(
		handle,
		_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
		ctypes.byref(info),
		ctypes.sizeof(info),
	):
		kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
		kernel32.CloseHandle(handle)
		return
	_JOB_HANDLE = handle


def _assign_job(proc: subprocess.Popen) -> None:
	"""子プロセスを Job Object に割り当てる"""
	if _JOB_HANDLE is None or sys.platform != "win32":
		return
	try:
		kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
		kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
		kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
		kernel32.AssignProcessToJobObject(wintypes.HANDLE(_JOB_HANDLE), wintypes.HANDLE(int(proc._handle)))
	except Exception:
		return


def acquire_lock() -> Any:
	"""二重起動を防止するファイルロックを取得する"""
	if sys.platform != "win32":
		return None
	import msvcrt  # noqa: PLC0415

	lock_path = RUNTIME_DIR / "launcher.lock"
	lock_path.parent.mkdir(parents=True, exist_ok=True)
	lock_file = lock_path.open("a+b")
	if lock_file.seek(0, os.SEEK_END) == 0:
		lock_file.write(b"0")
		lock_file.flush()
	lock_file.seek(0)
	try:
		msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
	except OSError:
		lock_file.close()
		return None
	return lock_file


class _IO_COUNTERS(ctypes.Structure):
	_fields_ = [
		("ReadOperationCount", ctypes.c_ulonglong),
		("WriteOperationCount", ctypes.c_ulonglong),
		("OtherOperationCount", ctypes.c_ulonglong),
		("ReadTransferCount", ctypes.c_ulonglong),
		("WriteTransferCount", ctypes.c_ulonglong),
		("OtherTransferCount", ctypes.c_ulonglong),
	]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
	_fields_ = [
		("PerProcessUserTimeLimit", ctypes.c_longlong),
		("PerJobUserTimeLimit", ctypes.c_longlong),
		("LimitFlags", wintypes.DWORD),
		("MinimumWorkingSetSize", ctypes.c_size_t),
		("MaximumWorkingSetSize", ctypes.c_size_t),
		("ActiveProcessLimit", wintypes.DWORD),
		("Affinity", ctypes.c_size_t),
		("PriorityClass", wintypes.DWORD),
		("SchedulingClass", wintypes.DWORD),
	]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
	_fields_ = [
		("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
		("IoInfo", _IO_COUNTERS),
		("ProcessMemoryLimit", ctypes.c_size_t),
		("JobMemoryLimit", ctypes.c_size_t),
		("PeakProcessMemoryUsed", ctypes.c_size_t),
		("PeakJobMemoryUsed", ctypes.c_size_t),
	]


def _self_check() -> None:
	"""純粋関数の自己チェック"""
	assert parse_java_major('openjdk version "21.0.4" 2024-07-16 LTS') == 21  # noqa: S101
	assert parse_java_major('java version "1.8.0_301"') == 8  # noqa: S101
	assert is_local_host("localhost")  # noqa: S101
	assert is_local_host("127.0.0.1")  # noqa: S101
	assert not is_local_host("lavalink.example.com")  # noqa: S101
	assert is_placeholder_db_uri("")  # noqa: S101
	assert is_placeholder_db_uri("mongodb+srv://user:password@fqdn/?appName=name")  # noqa: S101
	assert not is_placeholder_db_uri("mongodb+srv://u:p@cluster0.example.mongodb.net/")  # noqa: S101
	assert resolve_backend({}) == "json"  # noqa: S101
	assert resolve_backend({"DB_URI": "mongodb://127.0.0.1:27017"}) == "mongo"  # noqa: S101
	assert resolve_backend({"STORAGE_BACKEND": "json", "DB_URI": "mongodb://127.0.0.1:27017"}) == "json"  # noqa: S101
	assert needs_new_lavalink_password("")  # noqa: S101
	assert needs_new_lavalink_password("youshallnotpass")  # noqa: S101
	assert not needs_new_lavalink_password("secret")  # noqa: S101
	assert require_lavalink_password({"LAVALINK_PASSWORD": "secret"}) == "secret"  # noqa: S101
	try:
		require_lavalink_password({})
	except RuntimeError:
		pass
	else:
		raise AssertionError("empty password must raise")  # noqa: TRY003

	sample = """server:
  port: 2333
  address: 0.0.0.0
lavalink:
  server:
    password: "youshallnotpass"
plugins:
  lavasrc:
    spotify:
      clientId: ""
      clientSecret: ""
"""
	patched = patch_application_yml(sample, port=2444, password="secret", client_id="cid", client_secret="csecret")
	assert "  port: 2444" in patched  # noqa: S101
	assert "  address: 127.0.0.1" in patched  # noqa: S101
	assert '    password: "secret"' in patched  # noqa: S101
	assert '      clientId: "cid"' in patched  # noqa: S101
	assert '      clientSecret: "csecret"' in patched  # noqa: S101

	validate_zip_members([SimpleNamespace(file_size=10)])
	try:
		validate_zip_members([SimpleNamespace(file_size=MAX_ZIP_UNCOMPRESSED_BYTES + 1)])
	except RuntimeError:
		pass
	else:
		raise AssertionError("zip size limit must raise")  # noqa: EM101, TRY003
	print("launcher self-check passed")  # noqa: T201


def main() -> int:
	parser = argparse.ArgumentParser(description="MoguTune Windows launcher")
	parser.add_argument("--self-check", action="store_true", help="純粋関数の自己チェックだけ実行する")
	args = parser.parse_args()
	if args.self_check:
		_self_check()
		return 0
	if sys.platform != "win32":
		print("このランチャーは Windows 専用です")
		return 1

	lock = acquire_lock()
	if lock is None:
		print("既に MoguTune が起動しています")
		return 1
	try:
		env = ensure_env()
		backend = resolve_backend(env)
		if backend == "mongo":
			validate_mongo(env)
		print(f"ストレージ: {backend}")
		_setup_job()
		lavalink: subprocess.Popen | None = None
		bot: subprocess.Popen | None = None
		try:
			lavalink = start_lavalink(env)
			bot = start_bot(env, backend)
			print("\n起動しました。終了するには Ctrl+C を押すか、このウィンドウを閉じてください。")
			code = bot.wait()
			if code != 0:
				print(f"Bot が終了しました (code={code})")
			return code
		finally:
			stop_process(bot)
			stop_process(lavalink)
	except KeyboardInterrupt:
		print("\n終了します...")
		return 0
	except Exception as e:
		print(f"\nエラー: {e}")
		traceback.print_exc()
		return 1
	finally:
		lock.close()


if __name__ == "__main__":
	sys.exit(main())
