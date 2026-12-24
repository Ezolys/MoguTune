import asyncio
import logging
import traceback
from os import getenv

import discord
import sonolink
from pycord.localizer import t
from sonolink.models import Playlist as SonoPlaylist

from mogutune import maintenance
from mogutune.client import client
from mogutune.components import PanelTemplates, panel_view
from mogutune.debug_logger import DebugLogger
from mogutune.discord_io import safe_edit, safe_send
from mogutune.normalizer import apply_loudness_normalization
from mogutune.playlists import Playlist
from mogutune.quiz.manager import quiz_session_manager
from mogutune.quiz.permissions import check_voice_permissions
from mogutune.storage import storage
from mogutune.track_adapter import TrackCollection, unpack_search

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

PLAYBACK_MODES = ("intro", "chorus")
"""出題時の再生モード (intro: 曲の先頭から / chorus: サビから)"""

PLAYLIST_TRACK_LIMIT_DEFAULT = 500
"""プレイリスト曲数の既定上限 (無制限にすると解析・検索の資源を浪費するため既定で制限する)"""


def _playlist_track_limit(guild_id: int) -> int | None:
	"""ギルドのプレイリスト曲数上限を返す (無制限ギルドは None)"""
	_unlimited = getenv("PLAYLIST_UNLIMITED_GUILD_IDS", "")
	if str(guild_id) in {part.strip() for part in _unlimited.split(",") if part.strip()}:
		return None
	try:
		limit = int(getenv("PLAYLIST_TRACK_LIMIT", str(PLAYLIST_TRACK_LIMIT_DEFAULT)))
	except ValueError:
		limit = PLAYLIST_TRACK_LIMIT_DEFAULT
	return limit if limit > 0 else None


async def _leave_vc(guild: discord.Guild) -> bool:
	"""VCに残留接続があれば切断する (失敗時はログのみ残す)。切断したら True を返す"""
	try:
		voice_client = guild.voice_client
		if voice_client is None:
			return False
		await voice_client.disconnect()
	except Exception:
		logger.exception("残留VC接続の切断に失敗")
		return False
	return True


async def prepare_play(  # noqa: C901, PLR0911, PLR0912, PLR0915
	inter: discord.Interaction,
	user: discord.Member,
	guild: discord.Guild,
	query: str = "",
	q_count: int = 10,
	playback_mode: str = "intro",
) -> None:
	"""クイズを開始する"""
	session = None
	pending_token: str | None = None
	try:
		if playback_mode not in PLAYBACK_MODES:
			playback_mode = "intro"
		# プレイリストのURLとプリセットどちらも指定されていない場合はエラーメッセージを返す
		if query == "":
			await inter.respond(view=panel_view(PanelTemplates.error(description=t("cmd.play.no_query"))), ephemeral=True)
			return

		# メンテナンスモード中はクイズを開始できない (ダッシュボードから切り替え可能)
		maintenance_state = await maintenance.fetch_state()
		if maintenance_state["enabled"]:
			description = maintenance_state.get("message") or t("cmd.start.maintenance_mode")
			if isinstance(inter, discord.Message):
				await inter.reply(view=panel_view(PanelTemplates.warning(description=description)))
			else:
				await inter.respond(view=panel_view(PanelTemplates.warning(description=description)), ephemeral=True)
			return

		if isinstance(inter, discord.Message):
			msg = inter
		else:
			# 準備中メッセージを送信
			_inter = await inter.response.send_message(
				view=panel_view(
					PanelTemplates.info(
						title=t("cmd.play.preparing.title"),
						description=t("cmd.play.preparing.description"),
						icon="🔳",
					)
				),
				ephemeral=True,
			)
			msg = await _inter.original_message()

		# ユーザーがボイスチャンネルに接続しているかチェック
		if user.voice is None:
			# ボイスチャンネルに参加していない場合はエラー
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.start.not_specified_voice_channel"))))
			return
		if not isinstance(user.voice.channel, discord.VoiceChannel):
			# 参加しているチャンネルがボイスチャンネルではない場合はエラー
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.start.not_specified_voice_channel"))))
			return

		voice_channel: discord.VoiceChannel = user.voice.channel

		# 実行元テキストチャンネルID（フォールバック通知先）
		text_channel_id: int | None = None
		try:
			_ch = getattr(inter, "channel", None)
			if (
				_ch is not None
				and not isinstance(_ch, (discord.CategoryChannel, discord.ForumChannel, discord.MediaChannel))
				and hasattr(_ch, "id")
			):
				text_channel_id = _ch.id  # type: ignore[attr-defined]
		except Exception:
			text_channel_id = None

		# サーバー内で既にクイズが開始・準備中かチェック
		session = quiz_session_manager.get_session(guild.id)
		if session:
			await safe_edit(
				msg,
				view=panel_view(
					PanelTemplates.error(description=t("cmd.start.already_started", guild.get_channel(session.channel_id).mention))
				),
			)
			return
		if quiz_session_manager.get_pending_owner(guild.id) is not None:
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.start.already_preparing"))))
			return

		# セッション数制限チェック (準備中のセッションも含めて数える)
		max_sessions = int(getenv("MAX_SESSIONS", "0"))
		if max_sessions > 0 and len(quiz_session_manager.sessions) + len(quiz_session_manager.pending_owners) >= max_sessions:
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.start.limit_reached"))))
			return

		# ここからセッション作成まで await を挟むため、先に準備中として予約する
		pending_token = quiz_session_manager.set_pending_owner(guild.id, user.id)

		# 事前権限チェック（不足があれば詳細メッセージで中断）
		try:
			missing = check_voice_permissions(voice_channel)
			if missing:
				descs = [t(f"cmd.play.error.missing_permissions.{m}", voice_channel.mention) for m in missing]
				description = "- " + "\n- ".join(descs)
				await safe_edit(msg, view=panel_view(PanelTemplates.error(description=description)))
				return
		except Exception:
			logger.error("事前権限チェック失敗")
			logger.error(traceback.format_exc())

		# VCへ接続 (残留接続があれば先に切断する)
		if await _leave_vc(voice_channel.guild):
			await asyncio.sleep(2)

		try:
			player = await voice_channel.connect(cls=sonolink.Player)
		except discord.errors.Forbidden:
			await _leave_vc(voice_channel.guild)
			try:
				retry_missing = check_voice_permissions(voice_channel)
			except Exception:
				retry_missing = []
			if retry_missing:
				descs = [t(f"cmd.play.error.missing_permissions.{m}", voice_channel.mention) for m in retry_missing]
				desc = "- " + "\n- ".join(descs)
			else:
				desc = t("cmd.play.error.voice_channel_forbidden", voice_channel.mention)
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=desc)))
			return
		except discord.errors.NotFound:
			await _leave_vc(voice_channel.guild)
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.play.error.view_channel_missing"))))
			return
		except TimeoutError:
			await _leave_vc(voice_channel.guild)
			try:
				retry_missing = check_voice_permissions(voice_channel)
			except Exception:
				retry_missing = []
			if retry_missing:
				descs = [t(f"cmd.play.error.missing_permissions.{m}", voice_channel.mention) for m in retry_missing]
				desc = "- " + "\n- ".join(descs)
			elif (
				voice_channel.user_limit is not None
				and voice_channel.user_limit != 0
				and len(voice_channel.members) >= voice_channel.user_limit
			):
				desc = t("cmd.play.error.voice_channel_full", voice_channel.mention)
			else:
				desc = t("cmd.play.cannot_connect_voice_channel")
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=desc)))
			return
		except Exception:
			await _leave_vc(voice_channel.guild)
			if (
				voice_channel.user_limit is not None
				and voice_channel.user_limit != 0
				and len(voice_channel.members) >= voice_channel.user_limit
			):
				await safe_edit(
					msg,
					view=panel_view(PanelTemplates.error(description=t("cmd.play.error.voice_channel_full", voice_channel.mention))),
				)
			else:
				await safe_edit(
					msg,
					view=panel_view(PanelTemplates.error(description=t("cmd.play.cannot_connect_voice_channel"))),
				)
			return

		# ラウドネスノーマライゼーションを適用する (失敗してもログのみでクイズは続行する)
		await apply_loudness_normalization(player)

		# 検索ソース
		search_source = sonolink.TrackSourceType.YOUTUBE_MUSIC

		# 登録済みのプリセット (お気に入りプレイリスト) が指定された場合は URL を取得して通常のURLとして扱う
		if query.startswith("playlist:"):
			preset_id = query[len("playlist:") :]
			preset = Playlist.from_doc(await storage.get_playlist(preset_id, guild.id))
			if preset is None:
				await _leave_vc(voice_channel.guild)
				await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.play.playlist_not_found"))))
				return
			query = preset.url

		# プレイリストを検索
		logger.debug("プレイリスト検索 - %s: %s", search_source, query)
		try:
			playlist_result = unpack_search(await client.sl_client.search_track(query, source=search_source))
		except Exception:
			await _leave_vc(voice_channel.guild)
			await safe_edit(
				msg,
				view=panel_view(
					PanelTemplates.internal_error(
						description=t("cmd.play.tracks_fetch_error"),
						error_code=await DebugLogger.report_internal_error(traceback.format_exc()),
					)
				),
			)
			return

		# プレイリスト (楽曲) が見つからない場合
		if not playlist_result:
			await _leave_vc(voice_channel.guild)
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.play.no_tracks_found"))))
			return
		# 指定されたクエリーがプレイリストではない場合
		if not isinstance(playlist_result, SonoPlaylist):
			await _leave_vc(voice_channel.guild)
			await safe_edit(msg, view=panel_view(PanelTemplates.error(description=t("cmd.play.not_a_playlist_url"))))
			return

		# プレイリスト曲数の上限を適用する (無制限ギルドを除き、資源消費を曲数上限で bound する)
		playlist_tracks = playlist_result.tracks
		truncated_notice: str | None = None
		track_limit = _playlist_track_limit(guild.id)
		if track_limit is not None and len(playlist_tracks) > track_limit:
			playlist_tracks = playlist_tracks[:track_limit]
			truncated_notice = t("msg.q.init.playlist_truncated", track_limit)

		tracks = TrackCollection(
			tracks=playlist_tracks,
			name=playlist_result.name,
			plugin_info=playlist_result.extras,
			artwork=playlist_result.artwork or (playlist_result.tracks[0].artwork if playlist_result.tracks else None),
		)

		# クイズセッションを新規作成
		session = quiz_session_manager.create_session(
			guild.id,
			voice_channel.id,
			player,
			query,
			text_channel_id=text_channel_id,
			owner_id=user.id,
		)
		# 自分の予約がまだ残っている場合のみ解除する (他の呼び出しの予約を壊さない)
		quiz_session_manager.clear_pending_owner(guild.id, pending_token)
		bot_id = client.user.id if client.user else 0
		# VCに参加しているユーザーをプレイヤーとして追加する
		for u in voice_channel.voice_states:  # .members を使うと正しくメンバー一覧を取得できない
			# 自分自身は除外
			_m = await guild.get_or_fetch(discord.Member, u)
			if u == bot_id:
				continue
			# ボットは除外
			if _m is not None and _m.bot:
				continue
			# クイズにユーザーを追加
			await session.add_player(u)

		# クイズ準備完了メッセージ送信
		complete_description = t("cmd.play.preparing_complete.description", voice_channel.mention)
		if truncated_notice is not None:
			complete_description = f"{complete_description}\n{truncated_notice}"
		await safe_edit(
			msg,
			view=panel_view(
				PanelTemplates.info(
					title=t("cmd.play.preparing_complete.title"),
					description=complete_description,
					icon="☑️",
				)
			),
		)
		# クイズ開始
		play_result = await session.play(tracks, q_count, user.id, query, playback_mode=playback_mode)

		# 内部エラー
		if isinstance(play_result, str):
			await safe_edit(msg, view=panel_view(PanelTemplates.internal_error(error_code=play_result)))

		# クイズセッションを終了する (別セッションに置き換わっている場合は終了しない)
		if quiz_session_manager.get_session(session.guild_id) is session:
			await quiz_session_manager.end_session(session.guild_id)

		# ボイスチャンネルから切断できていない場合は念の為切断する
		if voice_channel is not None:
			await _leave_vc(voice_channel.guild)

	except asyncio.CancelledError:
		raise
	except Exception:
		try:
			# クイズセッションを終了する
			if session is not None:
				await quiz_session_manager.end_session(session.guild_id)
		except Exception:
			logger.error("クイズ実行エラー - クイズ終了失敗")
			logger.error(traceback.format_exc())
		err_code = await DebugLogger.report_internal_error("クイズ実行エラー\n\n" + traceback.format_exc())
		# セッション確立前の失敗でもVC残留があり得るため best-effort で切断する
		await _leave_vc(guild)
		try:
			if inter.channel is not None and not isinstance(
				inter.channel, (discord.CategoryChannel, discord.ForumChannel, discord.MediaChannel)
			):
				await safe_send(inter.channel, view=panel_view(PanelTemplates.internal_error(error_code=err_code)))
		except Exception:
			logger.exception("Internal Error Message Send Failed")
	finally:
		# 自分が取得した予約のみを解放する (拒否された重複呼び出しが他の予約を壊さないように)
		if pending_token is not None:
			quiz_session_manager.clear_pending_owner(guild.id, pending_token)


if __name__ == "__main__":
	# プレイリスト曲数上限の自己チェック
	import os

	os.environ["PLAYLIST_UNLIMITED_GUILD_IDS"] = " 111 , 222"
	os.environ["PLAYLIST_TRACK_LIMIT"] = "500"
	assert _playlist_track_limit(111) is None  # noqa: S101
	assert _playlist_track_limit(222) is None  # noqa: S101
	assert _playlist_track_limit(333) == PLAYLIST_TRACK_LIMIT_DEFAULT  # noqa: S101
	os.environ["PLAYLIST_TRACK_LIMIT"] = "abc"
	assert _playlist_track_limit(333) == PLAYLIST_TRACK_LIMIT_DEFAULT  # noqa: S101
	os.environ["PLAYLIST_TRACK_LIMIT"] = "0"
	assert _playlist_track_limit(333) is None  # noqa: S101
	print("prepare self-check passed")  # noqa: T201
