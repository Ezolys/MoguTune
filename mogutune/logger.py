import logging
import logging.handlers
import re
from pathlib import Path

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _sanitize_log_text(text: str) -> str:
	"""ログ出力に含まれる改行・制御文字をエスケープする"""
	text = text.replace("\r", "\\r").replace("\n", "\\n")
	return _CONTROL_CHARS_RE.sub(lambda match: f"\\x{ord(match.group()):02x}", text)


class SanitizingFormatter(logging.Formatter):
	"""メッセージ中の改行・制御文字をエスケープするフォーマッタ"""

	def format(self, record: logging.LogRecord) -> str:
		# 例外トレースバック・スタック情報は formatMessage を通らず出力に結合されるため、整形後の全体に適用する
		return _sanitize_log_text(super().format(record))


def setup_logging(console_level: int = logging.INFO, file_level: int = logging.DEBUG) -> None:
	"""アプリケーション全体のロガーを設定する関数"""
	# 1. ログ出力先のディレクトリを作成
	log_dir = Path("./logs")
	log_dir.mkdir(exist_ok=True)

	# 2. フォーマッタを定義
	# ログの出力形式をここで統一できる
	log_formatter = SanitizingFormatter(
		# [日時.ミリ秒] [ログレベル(左寄せ8文字)] [ロガー名] メッセージ
		fmt="[%(asctime)s.%(msecs)03d] [%(levelname)-8s] [%(name)s] %(message)s",
		datefmt="%Y-%m-%d %H:%M:%S",
	)

	# 3. ルートロガーを取得
	# logging.getLogger() でルートロガーが取得できる
	root_logger = logging.getLogger()
	# ハンドラが処理するログの最低レベルをDEBUGに設定
	# これにより、各ハンドラがそれぞれのレベルでログをフィルタリングできる
	root_logger.setLevel(logging.DEBUG)

	# 4. コンソール出力用のハンドラ (StreamHandler)
	stream_handler = logging.StreamHandler()
	stream_handler.setLevel(console_level)  # コンソールにはINFO以上を表示
	stream_handler.setFormatter(log_formatter)
	root_logger.addHandler(stream_handler)

	# 5. ファイル出力用のハンドラ (RotatingFileHandler)
	# ファイルが一定サイズに達すると新しいファイルに切り替わる
	log_file_path = log_dir / "app.log"
	rotating_handler = logging.handlers.RotatingFileHandler(
		log_file_path,
		mode="a",
		maxBytes=1024 * 1024 * 5,  # 5MB
		backupCount=5,
		encoding="utf-8",
	)
	rotating_handler.setLevel(file_level)  # ファイルにはDEBUG以上の全てを記録
	rotating_handler.setFormatter(log_formatter)
	root_logger.addHandler(rotating_handler)

	# 6. ライブラリごとのログレベルを設定
	# Pycordのログは非常に多いので、重要なエラーのみに絞る
	logging.getLogger("discord").setLevel(logging.ERROR)
	# ただし HTTP 層の警告 (レート制限・リトライ) は調査に必要なので WARNING 以上を出力する
	logging.getLogger("discord.http").setLevel(logging.WARNING)
	# 必要に応じて他のライブラリのログレベルも設定できる
	# logging.getLogger("urllib3").setLevel(logging.INFO)

	logging.info("ロガーの設定が完了しました。")


if __name__ == "__main__":
	assert _sanitize_log_text("a\nb\r\x1b[31m") == "a\\nb\\r\\x1b[31m"  # noqa: S101
	# 例外トレースバックも含めてサニタイズされること
	_error = ValueError("x\ny\x1b[31m")
	_record = logging.LogRecord(
		"t",
		logging.ERROR,
		__file__,
		1,
		"boom\nnewline",
		args=(),
		exc_info=(ValueError, _error, _error.__traceback__),
		func=None,
		sinfo=None,
	)
	_formatted = SanitizingFormatter().format(_record)
	assert "\n" not in _formatted  # noqa: S101
	assert "\x1b" not in _formatted  # noqa: S101
	print("logger self-check passed")  # noqa: T201
