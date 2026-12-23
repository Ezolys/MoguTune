import logging
from os import getenv

import sonolink
from sonolink.models import Filters

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


def _fenv(name: str, default: float) -> float:
	"""環境変数から float を読み込む (未設定・空文字・不正値は default)"""
	try:
		return float(getenv(name, str(default)))
	except ValueError:
		return default


# ラウドネスノーマライゼーション設定 (L3N-Plugin の loudnessNormalization フィルタへ渡す)
ENABLED = getenv("NORMALIZE_ENABLED", "true").lower() == "true"
TARGET_LUFS = _fenv("NORMALIZE_TARGET_LUFS", -14)
MAX_BOOST_DB = _fenv("NORMALIZE_MAX_BOOST_DB", 14)
MAX_CUT_DB = _fenv("NORMALIZE_MAX_CUT_DB", 10)
LIMITER_MAX_AMPLITUDE = _fenv("NORMALIZE_LIMITER_MAX_AMPLITUDE", 0.95)


async def apply_loudness_normalization(player: sonolink.Player) -> None:
	"""ラウドネスノーマライゼーション (L3N-Plugin の loudnessNormalization フィルタ) を適用する。失敗してもクイズを止めない

	K-weighting で計測した momentary loudness を targetLufs に近づけるよう動的にゲインを補正し、
	ピークを limiterMaxAmplitude に制限する。プレイヤー全体に掛かるため SFX にも作用する。
	"""
	if not ENABLED:
		return
	try:
		await player.set_filters(
			Filters(
				plugin_filters={
					"loudnessNormalization": {
						"targetLufs": TARGET_LUFS,
						"maxBoostDb": MAX_BOOST_DB,
						"maxCutDb": MAX_CUT_DB,
						"limiterMaxAmplitude": LIMITER_MAX_AMPLITUDE,
					}
				}
			)
		)
		logger.debug("ラウドネスノーマライゼーションを適用しました (targetLufs=%s)", TARGET_LUFS)
	except Exception:
		logger.exception("ラウドネスノーマライゼーションの適用に失敗しました (補正なしで続行)")
