import asyncio
import datetime
import logging
import posixpath
import random
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from os import getenv

import discord
import sonolink
from discord.utils import MISSING
from mogutune_core import Mode, answers, ranking, trackpool
from mogutune_core.models import is_same_track
from mogutune_core.progression import VoteProgression
from mogutune_core.roster import RemoveReason, Roster
from pycord.localizer import t
from sonolink.models import Playable as SonoPlayable

from mogutune import leaderboard, telemetry
from mogutune.chorus import YTMostReplayedAPI
from mogutune.client import client
from mogutune.components import (
	MAX_LINK_URL_LENGTH,
	Panel,
	PanelTemplates,
	link_button,
	panel_container,
	panel_view,
	text_display_length,
)
from mogutune.debug_logger import DebugLogger
from mogutune.quiz.feedback import FeedbackTrack
from mogutune.quiz.message_writer import QuizMessageWriter
from mogutune.quiz.permissions import check_voice_permissions
from mogutune.quiz.player import QuizPlayer
from mogutune.quiz.results import (
	LIST_MAX_CHARS,
	MARGIN,
	RANK_ICONS,
	TEXT_DISPLAY_MAX,
	USER_LINE_MIN_WIDTH,
	paginate_lines,
	rank_icon,
	truncate_lines,
)
from mogutune.settings import guild_settings_manager
from mogutune.sfx import SFX
from mogutune.text_safety import escape_inline_code, escape_markdown
from mogutune.track_adapter import (
	TrackCollection,
	is_youtube_music_track,
	prefetch_title_overrides,
	resolve_youtube_url,
	resolve_youtube_video_id,
	title_override_for,
	to_core_track,
	to_core_tracks,
	to_sono_tracks,
	unpack_search,
)
from mogutune.url_utils import is_youtube_url

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

# 開始メッセージの進捗ポーリングタスクの参照保持 (GC による中断を防ぐ)
_poll_tasks: set[asyncio.Task[None]] = set()

# SFX に許可する Lavalink 内ディレクトリ (local ソースで identifier 解決する)
SFX_LOCAL_DIR = "/opt/Lavalink/sfx/"

# SFX の解決結果キャッシュ (query -> SonoPlayable)。毎回の Lavalink 検索を省く
_SFX_RESOLVE_CACHE_MAX = 64
_sfx_resolve_cache: dict[str, SonoPlayable] = {}


@dataclass
class RaiseHandWindow:
	"""早押しの判定ウィンドウ (Snowflake 昇順で勝者を決める)"""

	candidates: list[tuple[int, int]] = field(default_factory=list)
	done: asyncio.Event = field(default_factory=asyncio.Event)
	winner_snowflake: int | None = None
	rejected: dict[int, answers.RaiseHandError] = field(default_factory=dict)
	task: asyncio.Task | None = field(default=None, repr=False, compare=False)


def filter_roster_participants(roster: Roster, participants: set[int]) -> list[int]:
	"""roster から participants に含まれないプレイヤーを削除し、削除したIDを返す"""
	removed = [player.id for player in roster.players if player.id not in participants]
	for user_id in removed:
		roster.remove_player(user_id)
	return removed


def is_valid_chorus_position(position: int | None, length_ms: object) -> bool:
	"""サビ再生位置が取得済みで曲長の範囲内かを返す"""
	if position is None or isinstance(position, bool):
		return False
	return not (isinstance(length_ms, int) and length_ms > 0 and position >= length_ms)


@dataclass
class QuizSession:
	"""クイズのセッション"""

	guild_id: int
	"""クイズが実行されているサーバーのID"""
	channel_id: int
	"""クイズが実行されているボイスチャンネルのID"""

	pl: sonolink.Player
	"""プレイヤー (SonoLink)"""

	query: str
	"""プレイリストのURL"""

	text_channel_id: int | None = None
	"""実行元テキストチャンネルID（送信失敗時のフォールバック通知先）"""

	PL_VOLUME: int = int(getenv("MUSIC_VOLUME", "10"))
	"""プレイヤーで再生する音楽の音量"""

	PL_SFX_VOLUME: int = int(getenv("SFX_VOLUME", "10"))
	"""プレイヤーで再生するSFXの音量"""

	roster: Roster = field(default_factory=Roster)
	"""参加者 (プレイヤー一覧・参加待ちキュー・主催者) の管理"""
	playing: bool = False
	"""クイズが開始されているかどうか"""
	guild: discord.Guild | None = None
	"""クイズが実行されているサーバー (play() で設定される)"""
	voice_channel: discord.VoiceChannel | None = None
	"""クイズが実行されているボイスチャンネル (play() で設定される)"""
	started_at: datetime.datetime | None = None
	"""クイズの開始時刻"""

	rng: random.Random = field(default_factory=random.Random)
	"""乱数生成器 (core へ注入する)"""

	owner: QuizPlayer | None = None
	"""クイズの主催者"""

	answering_player: QuizPlayer | None = None
	"""現在解答中のプレイヤー"""
	current_q_number: int = 0
	"""問題番号"""
	q_start_time: datetime.datetime | None = None
	"""問題開始時刻"""
	DEFAULT_Q_WAIT_SECONDS: int = 1
	q_wait_seconds: int = 1
	"""問題開始待ち時間 (秒)"""

	q_original_tracks: list[SonoPlayable] | None = None
	"""問題の元のトラック一覧"""
	q_tracks: list[SonoPlayable] | None = None
	"""問題のトラック一覧"""
	q_tracks_count: int = 0
	"""問題のトラック数"""
	current_q_track: SonoPlayable | None = None
	"""現在出題しようとしているトラック"""
	answer_target_track: SonoPlayable | None = None
	"""解答ウィンドウで判定対象となるトラック (受理時に捕獲する。再生終了イベントで player.current が None になっても判定を維持する)"""
	is_skipping_current_q_by_exception: bool = False
	"""現在の問題を再生例外によってスキップ中かどうか"""

	next_cleanup_messages: list[discord.Message | discord.WebhookMessage] = field(default_factory=list)
	"""次の問題開始時に削除するメッセージのリスト"""

	q_msg: discord.Message | None = None
	"""解答ボタンなどがくっついているメッセージ"""

	can_answered: bool = False
	"""解答ができる状態かどうか"""

	NEXT: asyncio.Event = field(default_factory=asyncio.Event)
	ANSWERED: asyncio.Event = field(default_factory=asyncio.Event)
	SFX_FINISHED: asyncio.Event = field(default_factory=asyncio.Event)
	"""SFX再生完了イベント"""
	ANALYSIS_DONE: asyncio.Event = field(default_factory=asyncio.Event)
	"""サビ解析の完了/失敗確定イベント"""

	is_playing_sfx: bool = False
	"""SFXを再生しているかどうか"""
	sfx_track_playing: SonoPlayable | None = None
	"""現在実際に再生中の SFX トラック (resolve 中の先行占有を区別するため play() 発行時にのみ設定)"""
	restore_track_after_sfx: bool = True
	"""SFX再生後に元のトラックを復帰するかどうか"""
	original_track_before_sfx: SonoPlayable | None = None
	"""SFX再生前のトラック"""
	original_position_before_sfx: int = 0
	"""SFX再生前の再生位置"""
	was_playing_before_sfx: bool = False
	"""SFX再生前に再生中だったかどうか"""
	PLAYBACK_EXCEPTION_NOTICE_SECONDS: int = 4
	"""再生例外で問題をスキップする際の通知表示時間"""
	RESUME_SEEK_BACK_MS: int = 3000
	"""回答後の再生再開時に巻き戻す時間 (ミリ秒)"""
	RESUME_SEEK_MIN_POSITION_MS: int = 4000
	"""巻き戻しを適用する回答開始時再生位置の下限 (ミリ秒) 未満の場合は最初から再生する"""
	answer_pause_position: int = 0
	"""回答開始時に一時停止した再生位置 (ミリ秒)"""
	expect_user_next: bool = False
	"""解答確定後のリプレイ終了を次ボタン待ちにするかどうか"""
	q_resolved: bool = False
	"""現在の問題の解答が確定したかどうか (正解・スキップ・タイムアップなど)"""
	advancing: bool = False
	"""次の問題への進行処理中かどうか"""

	NEXT_FALLBACK_SECONDS: int = 15
	"""解答確定後のリプレイ終了から自動で次の問題へ進むまでの待ち時間 (秒)"""
	RAISE_HAND_WINDOW_SECONDS: float = 0.15
	"""早押しの判定ウィンドウ (秒)。この間の押下を Snowflake 昇順で評価する"""
	next_fallback_task: asyncio.Task | None = field(default=None, repr=False, compare=False)
	"""リプレイ終了後の自動進行タスク"""
	_raise_hand_window: RaiseHandWindow | None = field(default=None, repr=False, compare=False)
	"""受付中の早押し判定ウィンドウ"""
	q_writer: QuizMessageWriter | None = field(default=None, repr=False, compare=False)
	"""q_msg の表示を直列に更新するライター"""
	q_view: discord.ui.DesignerView | None = field(default=None, repr=False, compare=False)
	"""q_msg の表示を担う永続ビュー"""
	_footer_tasks: set[asyncio.Task] = field(default_factory=set, repr=False, compare=False)
	"""サビ解析状況フッターの後追い更新タスクの参照保持 (GC による中断を防ぐ)"""
	_sfx_tasks: set[asyncio.Task] = field(default_factory=set, repr=False, compare=False)
	"""背後で再生する SFX の参照保持"""
	_refresh_start_view: Callable[[], Awaitable[None]] | None = field(default=None, repr=False, compare=False)
	"""受付中のVC参加・退出で開始メッセージを再描画するコールバック"""

	READY: asyncio.Event = field(default_factory=asyncio.Event)
	"""クイズ開始イベント (主催者が開始ボタンを押すとセットされる)"""
	READY_TIMEOUT_SECONDS: int = 90
	"""準備完了待ちのタイムアウト (秒)"""
	ANALYSIS_POLL_INTERVAL_SECONDS: float = 5.0
	"""サビ解析進捗のポーリング間隔 (秒)"""
	ANALYSIS_STATUS_TIMEOUT_SECONDS: float = 5.0
	"""サビ解析状況取得のタイムアウト (秒)"""
	FEEDBACK_VIDEO_ID_TIMEOUT_SECONDS: float = 3.0
	"""フィードバック用 YouTube 動画ID解決のタイムアウト (秒)"""
	TRACK_LINK_RESOLVE_TIMEOUT_SECONDS: float = 2.0
	"""結果表示のリンクボタン用URL解決のタイムアウト (秒)"""
	RESOLVE_YOUTUBE_TIMEOUT_SECONDS: float = 30.0
	"""サビ解析・サビ位置取得用 URL 解決のタイムアウト (秒)。スタックした検索で準備やフッター更新が固まるのを防ぐ"""
	ANALYSIS_STATUS_FAILED_THRESHOLD: int = 2
	"""サビ解析状況の取得失敗を「取得できませんでした」と確定するまでの連続失敗回数"""
	analysis_state: str = "unknown"
	"""サビ解析の状態 (unknown / fetching / progress / complete / failed)"""
	start_after_analysis: bool = False
	"""準備完了後もサビ解析の完了を待ってから開始するかどうか"""
	playback_mode: str = "intro"
	"""出題時の再生モード ("intro" | "chorus")"""
	chorus_positions: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
	"""chorus モードで取得したサビ再生位置 (曲URI -> ミリ秒)"""
	analysis_urls: list[str] = field(default_factory=list, repr=False, compare=False)
	"""開始時に解決したサビ解析状況の対象 URL (待機中の再解決による母数変動を防ぐ)"""
	CHORUS_ANALYSIS_TIMEOUT_SECONDS: float = 300.0
	"""chorus モードでサビ解析を待つ最大時間 (秒)"""
	participants: set[int] = field(default_factory=set)
	"""参加ボタンを押してクイズへの参加を表明したユーザーID"""
	recruiting: bool = False
	"""参加者受付中かどうか (受付中はVCへの途中参加も許可する)"""
	progression_mode: Mode = Mode.VOTE
	"""進行モード。play() 開始時に設定からスナップショットする"""
	vote_progression: VoteProgression | None = None
	"""投票による進行 (VOTE モードのみ生成)"""

	q_results: dict[int, int | None] = field(default_factory=dict)
	"""問題番号ごとの正解者ID (None は正解者なし。開始していない問題は含まれない)"""
	participant_questions: dict[int, int] = field(default_factory=dict)
	"""参加したユーザーIDごとの参加問題数 (途中参加・途中退出を反映する。リーダーボードの集計対象)"""
	quiz_id: str = ""
	"""クイズ記録を紐付けるID"""
	playlist_record: telemetry.PlaylistSnapshot | None = field(default=None, repr=False, compare=False)
	"""クイズで使われたプレイリスト/アルバムの記録用情報"""
	_question_records: list[telemetry.QuestionRecord] = field(default_factory=list, repr=False, compare=False)
	"""開始した問題の記録"""
	_current_question_record: telemetry.QuestionRecord | None = field(default=None, repr=False, compare=False)
	"""現在の問題の記録"""

	async def add_player(self, user_id: int) -> None:
		"""プレイヤーを追加"""
		if self.roster.is_joined(user_id):
			return
		logger.debug(f"プレイヤー追加: {user_id}")
		self.roster.add_player(user_id)
		self.participant_questions.setdefault(user_id, 0)

	async def remove_player(self, user_id: int) -> RemoveReason:
		"""プレイヤーを削除する

		終了処理は呼び出し側が RemoveReason を見て行う
		"""
		logger.debug(f"プレイヤー削除: {user_id}")
		return self.roster.remove_player(user_id)

	async def refresh_start_view(self) -> None:
		"""受付中なら開始メッセージのプレイヤー一覧とボタン表示を更新する"""
		callback = self._refresh_start_view
		if callback is None or not (self.playing and self.recruiting):
			return
		try:
			await callback()
		except discord.errors.NotFound:
			pass
		except Exception:
			logger.debug("開始メッセージの更新に失敗しました", exc_info=True)

	def finalize_participants(self) -> int:
		"""参加者を確定し、参加表明していないプレイヤーを roster から除外する"""
		removed = filter_roster_participants(self.roster, self.participants)
		for user_id in removed:
			self.participant_questions.pop(user_id, None)
		return len(self.roster.players)

	def _start_question_record(self, track: SonoPlayable) -> None:
		"""現在の問題の記録を開始する"""
		record = telemetry.QuestionRecord(
			guild_id=self.guild_id,
			channel_id=self.channel_id,
			question_number=self.current_q_number,
			track=telemetry.TrackSnapshot.from_core_track(to_core_track(track)),
			started_at=self.q_start_time or datetime.datetime.now(tz=datetime.UTC),
			participant_ids=sorted(player.id for player in self.roster.players),
		)
		self._question_records.append(record)
		self._current_question_record = record

	def _resolve_question_record(self, outcome: str, *, correct_user_id: int | None = None) -> None:
		"""現在の問題の結果を記録する (既に確定済みなら上書きしない)"""
		record = self._current_question_record
		if record is None or record.outcome != "unfinished":
			return
		record.outcome = outcome
		record.correct_user_id = correct_user_id
		record.resolved_at = datetime.datetime.now(tz=datetime.UTC)

	def _record_wrong_attempt(self, user_id: int, reason: str) -> None:
		"""現在の問題の誤答を記録する"""
		record = self._current_question_record
		if record is None or record.outcome != "unfinished":
			return
		record.wrong_attempts.append(telemetry.WrongAttempt(user_id=user_id, reason=reason, at=datetime.datetime.now(tz=datetime.UTC)))

	def mark_question_skipped(self) -> None:
		"""現在の問題をスキップとして記録する"""
		self._resolve_question_record("skipped")

	def is_player_joined(self, user_id: int) -> bool:
		"""プレイヤーが参加しているかどうかを返す"""
		return self.roster.is_joined(user_id)

	async def get_player(self, user_id: int) -> QuizPlayer | None:
		"""プレイヤーを取得"""
		return self.roster.get(user_id)

	async def _player_list_text(self, max_chars: int) -> str:
		"""参加表明しているプレイヤーの一覧テキストを生成する (上限を超える分は「他 N 人」に省略する)"""
		lines: list[str] = []
		for p in self.roster.players:
			if p.id not in self.participants:
				continue
			member: discord.Member | None = await self.guild.get_or_fetch(discord.Member, p.id)
			name = str(p.id) if member is None else (member.mention or member.display_name)
			lines.append(f"  - {name}")
		# 「他 N 人」行の分を確保してから切り詰める
		kept, omitted = truncate_lines(lines, max(0, max_chars - USER_LINE_MIN_WIDTH), min_line_width=USER_LINE_MIN_WIDTH)
		if omitted:
			kept.append(f"  - {t('msg.q.others', omitted)}")
		return "\n".join(kept)

	async def get_answer_tracks(self) -> list[SonoPlayable]:
		"""解答候補のトラック一覧を生成"""
		if self.q_original_tracks is None:
			return []
		if self.q_tracks is None:
			return []
		if self.pl is None:
			return []

		# 解答対象は受理時に捕獲したトラックを優先する (再生終了イベントで player.current が None になっても選択肢を生成できるように)
		target = self.answer_target_track if self.answer_target_track is not None else self.pl.current
		if target is None:
			return []

		# 正解の曲を除いてダミーの選択肢を4つサンプリングし、正解を足してシャッフルする
		choices = answers.generate_choices(to_core_track(target), to_core_tracks(self.q_original_tracks), self.rng)
		# core.Track を URI で元の SonoPlayable へ引き戻す
		return to_sono_tracks(choices, self.q_original_tracks)

	def get_current_track(self) -> SonoPlayable | None:
		"""再生中の楽曲を取得する"""
		if self.pl is None:
			return None
		return self.pl.current

	def get_track_from_uri(self, uri: str) -> SonoPlayable | None:
		"""URIからトラックを取得する"""
		if self.q_original_tracks is None:
			return None
		for track in self.q_original_tracks:
			if track.uri == uri:
				return track
		return None

	@staticmethod
	def format_track_title(track: SonoPlayable | None, max_length: int | None = None, *, with_author: bool = False) -> str:
		"""表示用の楽曲タイトルを返す (YouTube の UGC 動画は動画タイトルに作者名が含まれるため作者名を付けない)"""
		if track is None:
			return "Unknown"

		title = track.title
		author = track.author
		has_override_artist = False
		_override = title_override_for(track)
		if _override is not None:
			title, override_artist = _override
			if override_artist is not None:
				author = override_artist
				has_override_artist = True
		if with_author and author is not None and (track.source_name != "youtube" or is_youtube_music_track(track) or has_override_artist):
			title += f" - {author}"
		if max_length is not None and len(title) > max_length:
			return title[:max_length] + "..."
		return title

	@staticmethod
	def set_track_artwork(panel: Panel, track: SonoPlayable | None) -> Panel:
		"""トラックのジャケット画像をパネルへ設定し、曲名行を画像横へ分離する"""
		if track is not None and track.artwork is not None:
			panel.thumbnail_url = track.artwork
			parts = panel.description.rsplit("\n\n", 1)
			if len(parts) == 2 and all(parts):  # noqa: PLR2004
				panel.description, panel.thumbnail_text = parts[0], parts[1]
		return panel

	@staticmethod
	def set_footer_track_info(panel: Panel, track: SonoPlayable | None, analysis: bool | None = None) -> Panel:
		"""トラックの追加情報をパネルのフッターへ設定する (analysis が None 以外ならサビ解析状況も追記する)"""
		if track is not None:
			text = ""
			if track.isrc is not None:
				text += f"ISRC: {escape_markdown(str(track.isrc))}\n"
			text += f"Source: {escape_markdown(track.author)} via {escape_markdown(track.source_name)}"
			if analysis is not None:
				text += "\n" + t("msg.q.footer.analysis_done" if analysis else "msg.q.footer.analysis_pending")
			panel.footer = text
		return panel

	def _question_panel(self) -> Panel:
		"""問題表示用のパネルを生成する"""
		return PanelTemplates.info(
			title=t("msg.q.start.title", str(self.current_q_number)),
			description=t("msg.q.start.description"),
			icon="❔",
		)

	async def _ranking_lines(self) -> list[str]:
		"""トップ3 (順位が3位以内の同点者を含む) のランキング表示行を生成する"""
		stats = leaderboard.build_quiz_stats(self.q_results, self.participant_questions)
		if not stats:
			return [t("msg.q.end.no_players")]

		lines: list[str] = []
		for entry in ranking.build_ranking([QuizPlayer(id=s.user_id, point=s.correct) for s in stats]):
			if entry.rank > len(RANK_ICONS):
				break
			member: discord.Member | None = await self.guild.get_or_fetch(discord.Member, entry.player_id)
			pn = str(entry.player_id) if member is None else (member.mention or member.display_name)

			pt = t("cmd.play.ranking.point") if entry.point == 1 else t("cmd.play.ranking.points")
			lines.append(f"{rank_icon(entry.rank)} {pn}: **`{entry.point}`** {pt}")
		return lines

	async def _question_result_lines(self) -> list[str]:
		"""問題ごとの正解者表示行を生成する (中断された問題は「正解者なし」扱い)"""
		lines: list[str] = []
		for number, track in enumerate(self.q_tracks or [], 1):
			if number > self.current_q_number:
				break
			title = escape_inline_code(self.format_track_title(track, max_length=80))
			player_id = self.q_results.get(number)
			if player_id is None:
				who = t("msg.q.end.questions.nobody")
			else:
				member: discord.Member | None = await self.guild.get_or_fetch(discord.Member, player_id)
				who = member.mention if member is not None else str(player_id)
			uri = track.uri
			if uri is not None and uri.startswith(("http://", "https://")):
				lines.append(t("msg.q.end.questions.line_link", number, title, uri, who))
			else:
				lines.append(t("msg.q.end.questions.line", number, title, who))
		return lines

	@staticmethod
	def _feedback_notice_panel() -> Panel:
		"""フィードバック案内用のパネルを生成する"""
		return PanelTemplates.info(
			title=t("msg.q.end.feedback.title"),
			description=t("msg.q.end.feedback.description"),
			icon="📝",
			colour=discord.Colour.from_rgb(230, 126, 34),
		)

	def _end_panels(self, ranking_text: str, question_lines: list[str]) -> list[Panel]:
		"""終了メッセージのページ一覧を生成する (問題が無い場合は1ページのみ)"""
		base = t("msg.q.end.description", ranking_text)
		if not question_lines:
			return [PanelTemplates.info(title=t("msg.q.end.title"), description=base, icon="🏁")]

		header = base + "\n\n" + t("msg.q.end.questions.title") + "\n"
		feedback_len = text_display_length([panel_container(self._feedback_notice_panel()).to_component_dict()])
		page_overhead = len(f"## 🏁 {t('msg.q.end.title')}") + 2
		budget = max(TEXT_DISPLAY_MAX - feedback_len - page_overhead - MARGIN - len(header), 256)
		return [
			PanelTemplates.info(title=t("msg.q.end.title"), description=header + page, icon="🏁")
			for page in paginate_lines(question_lines, budget)
		]

	def _set_q_msg_state(
		self,
		panel: Panel,
		*,
		show_controls: bool | None = None,
		reset_controls: bool = False,
		listen_url: str | None = MISSING,
	) -> None:
		"""q_msg の表示状態を更新する (描画と実際の編集はライターが直列に行う)"""
		if self.q_writer is None or self.q_view is None:
			logger.warning("q_msg のライターまたはビューが未初期化のため表示状態の更新をスキップします")
			return
		view = self.q_view
		self.q_writer.set_state(
			view,
			render=lambda: view.update_panel(
				panel,
				show_controls=show_controls,
				reset_controls=reset_controls,
				listen_url=listen_url,
			),
		)

	def _close_q_writer(self) -> None:
		"""q_msg のライターを停止する"""
		if self.q_writer is not None:
			self.q_writer.close()
			self.q_writer = None
		self.q_view = None

	def is_question_active(self, q_number: int) -> bool:
		"""指定した問題が解答確定後の演出中も含めてまだ進行中かどうか"""
		return self.playing and self.current_q_number == q_number and not self.NEXT.is_set() and not self.advancing

	async def announce_result_with_next(self, panel: Panel, *, listen_url: str | None = None) -> None:
		"""解答結果を q_msg に表示し、「次の問題へ」ボタンを別メッセージで送信する

		結果表示の編集がDiscord側で巻き戻っても進行できなくならないよう、進行ボタンは
		別メッセージに置く。ボタンの送信に失敗した場合も自動進行で復帰する。
		"""
		from mogutune.quiz.views import QuizNextQButtonView  # noqa: PLC0415

		if not self.playing:
			return
		q_number = self.current_q_number
		if not self.is_question_active(q_number):
			return

		# 早押しを検知できるよう、ボタン送信前に次ボタン待ちの状態にする
		self.expect_user_next = True
		# 結果表示からはボタンを外す (古いボタンが巻き戻っても _try_advance_resolved で復帰できる)
		self._set_q_msg_state(panel, show_controls=False, listen_url=listen_url)

		next_msg = await self._send_to_vc(view=QuizNextQButtonView(self.guild_id, disabled=False))
		if next_msg is None:
			logger.warning("次の問題へボタンの送信に失敗しました (タイムアウト後に自動で次の問題へ進みます)")
			return
		if not self.is_question_active(q_number):
			# 送信中に次の問題へ進まれた場合は、遅れて表示されたボタンを残さない
			try:
				await next_msg.delete()
			except discord.errors.NotFound:
				pass
			except Exception:
				logger.debug("遅延した次の問題へボタンの削除に失敗しました", exc_info=True)
			return
		self.next_cleanup_messages.append(next_msg)
		logger.debug("次の問題へボタンを送信: %s", next_msg.id)

	async def _cleanup_messages(self) -> None:
		"""削除対象のメッセージを削除する"""
		for msg in self.next_cleanup_messages:
			try:
				await msg.delete()
				logger.debug("- メッセージ削除: %s", msg.id)
			except discord.errors.NotFound:
				logger.debug("- メッセージ削除失敗 - NotFound: %s", msg.id)
			except Exception:
				logger.exception("- メッセージクリーンアップエラー")
				await DebugLogger.report_internal_error(traceback.format_exc())
		self.next_cleanup_messages = []

	def _get_text_channel(self) -> discord.abc.Messageable | None:
		"""実行元テキストチャンネルを取得 (フォールバック通知先)"""
		if self.text_channel_id is None:
			return None
		if self.guild is None:
			return None
		ch = self.guild.get_channel(self.text_channel_id)
		if ch is None:
			return None
		if hasattr(ch, "send"):
			return ch  # type: ignore[return-value]
		return None

	async def _send_to_vc(self, **kwargs: object) -> discord.Message | discord.WebhookMessage | None:
		"""VCテキストチャットへ送信。Forbidden時は実行元テキストチャンネルへフォールバック通知しNoneを返す。"""
		if self.voice_channel is None:
			logger.warning("VC送信失敗 - voice_channel is None")
			return None
		try:
			return await self.voice_channel.send(**kwargs)
		except discord.errors.Forbidden:
			logger.warning("VCテキストチャット送信失敗 (Forbidden) guild=%s vc=%s", self.guild_id, self.channel_id)
			try:
				tc = self._get_text_channel()
				if tc is not None:
					await tc.send(view=panel_view(PanelTemplates.error(description=t("cmd.play.error.send_forbidden_fallback"))))
			except Exception:
				logger.error("フォールバック通知送信失敗")
				logger.error(traceback.format_exc())
			return None
		except Exception:
			logger.error("VCテキストチャット送信失敗")
			logger.error(traceback.format_exc())
			try:
				err_code = await DebugLogger.report_internal_error(traceback.format_exc())
				tc = self._get_text_channel()
				if tc is not None:
					await tc.send(view=panel_view(PanelTemplates.internal_error(error_code=err_code)))
			except Exception:
				logger.error("内部エラー報告送信失敗")
				logger.error(traceback.format_exc())
			return None

	def is_question_track_exception_target(self, track: SonoPlayable) -> bool:
		"""現在の出題トラックに対する再生例外かどうかを返す"""
		if not self.playing:
			return False
		if self.is_playing_sfx:
			return False
		if not self.can_answered:
			return False
		if self.answering_player is not None:
			return False
		if self.is_skipping_current_q_by_exception:
			return False
		return is_same_track(self.current_q_track, track)

	def clear_current_q_track_state(self) -> None:
		"""現在の出題トラックに関する状態をリセットする"""
		self.current_q_track = None
		self.is_skipping_current_q_by_exception = False

	async def skip_current_q_by_track_exception(self, track: SonoPlayable) -> None:
		"""出題トラックの再生例外時に現在の問題をスキップする"""
		if self.is_skipping_current_q_by_exception:
			return

		q_number = self.current_q_number
		self.is_skipping_current_q_by_exception = True
		self.can_answered = False
		self.q_resolved = True
		self.answering_player = None
		self.q_results.setdefault(self.current_q_number, None)
		self._resolve_question_record("playback_error")
		self.refresh()
		self.q_wait_seconds = 0

		try:
			if self.voice_channel is not None:
				_panel = self.set_track_artwork(
					PanelTemplates.warning(
						title=t("msg.q.playback_exception_skip.title"),
						description=t(
							"msg.q.playback_exception_skip.description",
							escape_markdown(self.format_track_title(track, with_author=True)),
						),
						icon="⚠️",
					),
					track,
				)
				_panel = self.set_footer_track_info(_panel, track)
				listen_url = await self.resolve_track_link_url(track)
				listen_button = link_button(t("view.q.listen_button.label"), listen_url, emoji="🎧") if listen_url is not None else None
				controls = [discord.ui.ActionRow(listen_button)] if listen_button is not None else []
				msg = await self._send_to_vc(view=panel_view(_panel, controls=controls))
				if msg is not None:
					self.next_cleanup_messages.append(msg)
			if self.playing:
				await self.play_sfx(SFX.ERROR, restore=False)
				await asyncio.sleep(self.PLAYBACK_EXCEPTION_NOTICE_SECONDS)
		finally:
			if self.is_question_active(q_number):
				self.NEXT.set()

	async def reveal_answer_on_timeout(self, track: SonoPlayable) -> None:
		"""誰も正解しないまま再生が終わった際に正解情報を表示してサビから再生する (スキップと同様)"""
		q_number = self.current_q_number
		self.can_answered = False
		self.q_resolved = True
		self.expect_user_next = True
		self.q_results.setdefault(q_number, None)
		self._resolve_question_record("timed_out")
		self.q_wait_seconds = 4

		_title = escape_markdown(self.format_track_title(track, with_author=True))
		_panel = self.set_track_artwork(
			PanelTemplates.info(
				title=t("msg.q.timeout.title"),
				description=t("msg.q.timeout.description", _title),
				icon="⏰",
			),
			track,
		)
		_panel = self.set_footer_track_info(_panel, track)
		listen_url = await self.resolve_track_link_url(track)

		# 結果表示と次の問題へボタンを送信する (早期に押された場合はリプレイをスキップする)
		await self.announce_result_with_next(_panel, listen_url=listen_url)
		if not self.is_question_active(q_number):
			logger.debug("- 次へ進む要求済みのためリプレイをスキップ")
			return
		# サビ解析状況は表示を待たせず、完了後にフッターへ追記する
		self.schedule_analysis_footer(_panel, track)

		_position = await self.resolve_chorus_position(track)
		logger.info("Play Position: %s", _position)
		logger.debug(f"Resuming track (Timeout): {track.uri} at {_position}")
		try:
			if not self.is_question_active(q_number):
				logger.debug("- 次へ進む要求済みのためリプレイをスキップ")
				return
			await self.pl.play(track, start=_position, volume=self.PL_VOLUME, paused=False)
		except Exception:
			logger.error("タイムアップ後の楽曲再生に失敗しました")
			logger.error(traceback.format_exc())
			if self.is_question_active(q_number):
				self.NEXT.set()

	def refresh(self) -> None:
		"""全プレイヤーの不正解フラグをリセット"""
		answers.refresh_misses(self.roster)

	def reset(self) -> None:
		"""クイズセッションをリセット"""
		# 全プレイヤーのポイントと不正解フラグをリセット
		[player.reset() for player in self.roster.players]
		# 各変数をリセット
		self.q_original_tracks = []
		self.q_tracks = []
		self.q_tracks_count = 0
		self.clear_current_q_track_state()
		self.answer_target_track = None
		self.current_q_number = 0
		self.q_start_time = None
		self.q_wait_seconds = self.DEFAULT_Q_WAIT_SECONDS
		self.can_answered = False
		self.answering_player = None
		self.next_cleanup_messages = []
		self._close_q_writer()
		self.q_msg = None
		self.owner = None
		self.started_at = None
		self.roster.owner_id = None
		self.expect_user_next = False
		self.q_resolved = False
		self.advancing = False
		self.cancel_next_fallback()
		self.cancel_raise_hand_window()
		self.restore_track_after_sfx = True
		self.sfx_track_playing = None
		self.answer_pause_position = 0
		self.participants.clear()
		self.recruiting = False
		self._refresh_start_view = None
		self.vote_progression = None
		self.q_results = {}
		self.participant_questions = {}
		self.quiz_id = ""
		self.playlist_record = None
		self._question_records = []
		self._current_question_record = None
		self.analysis_state = "unknown"
		self.ANALYSIS_DONE.clear()
		self.start_after_analysis = False
		self.playback_mode = "intro"
		self.chorus_positions = {}
		self.analysis_urls = []

	def cancel_next_fallback(self) -> None:
		"""リプレイ終了後の自動進行タスクをキャンセルする"""
		task = self.next_fallback_task
		self.next_fallback_task = None
		if task is not None and not task.done():
			task.cancel()

	async def advance_to_next(self) -> None:
		"""次の問題へ進む (次ボタンと同じ動作。既に進行要求済みの場合は何もしない)"""
		if self.NEXT.is_set() or self.advancing:
			return
		self.advancing = True
		self.cancel_next_fallback()
		self.expect_user_next = False
		try:
			await self.pl.stop()
		except Exception:
			logger.exception("- 再生停止エラー")
		self.NEXT.set()

	def schedule_next_fallback(self) -> None:
		"""リプレイ終了後に一定時間待って自動で次の問題へ進むタスクを開始する"""
		if self.NEXT.is_set():
			return
		self.cancel_next_fallback()
		self.next_fallback_task = asyncio.create_task(
			self._next_fallback(self.current_q_number),
			name=f"quiz-next-fallback-{self.guild_id}",
		)

	async def _next_fallback(self, q_number: int) -> None:
		"""一定時間内に次へ進まなかった場合に自動で次の問題へ進む"""
		timed_out = False
		try:
			await asyncio.wait_for(self.NEXT.wait(), timeout=self.NEXT_FALLBACK_SECONDS)
		except TimeoutError:
			timed_out = True
		finally:
			# 自分自身を保持から外す (advance_to_next からのキャンセルを防ぐ)
			self.next_fallback_task = None
		if not timed_out:
			return
		if not self.playing or self.current_q_number != q_number or self.NEXT.is_set():
			return
		logger.info("次の問題への自動進行を実行 (問題 %d, 待機 %d 秒)", q_number, self.NEXT_FALLBACK_SECONDS)
		await self.advance_to_next()

	async def play_sfx(self, sfx_query: str | SFX, restore: bool = True) -> None:
		"""SFXを再生する

		再生中の楽曲を一時停止し、SFXを再生する
		"""
		if self.is_playing_sfx:
			logger.warning("SFX再生中止 - 既に別のSFXを再生中です")
			return

		if isinstance(sfx_query, SFX) and sfx_query.value is None:
			logger.warning(f"SFX再生中止 - SFX の URL またはファイルパスが設定されていません (SFX.{sfx_query.name})")
			return

		# 解決待ちの間も多重起動を防ぐため先に占有する (finally で解放する)
		self.is_playing_sfx = True
		self.SFX_FINISHED.clear()

		# 解答可能かどうかを記憶
		before_can_answered = self.can_answered

		try:
			# SFXを解決する (再生不可の場合は一時停止せずに戻る。解決失敗時も finally で占有を解放する)
			track = await self.resolve_sfx_track(sfx_query)
			if track is None:
				return

			# 解決待ちの間に解答が確定した場合は、リプレイ再生を上書きしないよう SFX を再生しない
			if self.q_resolved and restore:
				return

			# 解答できない状態にする
			self.can_answered = False

			self.restore_track_after_sfx = restore

			# 元のトラックと再生位置を保存
			self.original_track_before_sfx = self.pl.current
			if self.original_track_before_sfx:
				self.original_position_before_sfx = self.pl.position
				# 再生中だったかどうかを保存 (paused が False かつ current がある場合)
				self.was_playing_before_sfx = not self.pl.paused
			else:
				self.original_position_before_sfx = 0
				self.was_playing_before_sfx = False

			# 再生を一時停止
			await self.pl.pause()

			# SFXを再生 (SonoLink の play() は現在の paused 状態を引き継ぐため明示的に解除する)
			# play() を発行した時点で sfx_track_playing を設定し、resolve 中の先行占有と区別する
			self.sfx_track_playing = track
			await self.pl.play(track, volume=self.PL_SFX_VOLUME, paused=False)

			# SFXの再生終了を待つ (イベント喪失時の永久停止を防ぐためタイムアウト付き。TimeoutError は下の except で復帰処理が走る)
			await asyncio.wait_for(self.SFX_FINISHED.wait(), timeout=track.length / 1000 + 10)

		except Exception:
			logger.error("SFXの再生に失敗しました。")
			logger.error(traceback.format_exc())
			# キャッシュしたトラックが無効になった可能性があるため捨てて次回再解決する
			cache_key = sfx_query if isinstance(sfx_query, str) else sfx_query.value
			if cache_key is not None:
				_sfx_resolve_cache.pop(cache_key, None)
			# エラーが発生した場合は元の楽曲の再生を再開する
			# (解答確定後は answer() が restore_track_after_sfx=False にしているため復帰しない)
			if self.restore_track_after_sfx and self.original_track_before_sfx:
				try:
					await self.pl.play(
						self.original_track_before_sfx,
						start=self.original_position_before_sfx,
						volume=self.PL_VOLUME,
						paused=not self.was_playing_before_sfx,
					)
					if not self.was_playing_before_sfx:
						await self.pl.pause()
				except Exception:
					logger.error("元の楽曲の復帰に失敗しました。")
					logger.error(traceback.format_exc())

		finally:
			restore_after_sfx = self.restore_track_after_sfx
			self.is_playing_sfx = False
			self.restore_track_after_sfx = True
			self.sfx_track_playing = None
			self.SFX_FINISHED.set()
			# SFX再生前が解答できる状態だった場合は解答できる状態に戻す (解答確定後は戻さない)
			if restore_after_sfx and before_can_answered:
				self.can_answered = True

	async def resolve_sfx_track(self, sfx_query: str | SFX) -> SonoPlayable | None:
		"""SFX のクエリ (URL・Lavalink内パス・SFX Enum) を解決する (再生不可の場合は None)"""
		query: str | None = sfx_query if isinstance(sfx_query, str) else sfx_query.value
		if query is None:
			return None
		is_http = query.startswith(("http://", "https://"))
		# Lavalink内パスは SFX_LOCAL_DIR 配下のみ許可する (../ 排除。パスは Lavalink 側のものなので posix 固定)
		if not is_http and (posixpath.normpath(query) != query or not query.startswith(SFX_LOCAL_DIR)):
			logger.warning("SFX再生中止 - 許可されていないパスです: %s", query)
			return None

		# 解決結果はキャッシュする (検索のたびに Lavalink へ問い合わせない)
		cached = _sfx_resolve_cache.get(query)
		if cached is not None:
			return cached

		if is_http:
			sfx_result = unpack_search(await client.sl_client.search_track(query))
		else:
			# ローカルファイルは Lavalink v4 の local ソースで解決する (identifier = 生の絶対パス)。
			# sonolink の source="local" は identifier に local: プレフィックスを付けてしまい、
			# LavaPlayer 側で除去されずファイル不在扱いになる。また Client.search_track の
			# デフォルト source は ytsearch のため、source=None を明示してパスを素通しする
			sfx_result = unpack_search(await client.sl_client.search_track(query, source=None))
		if isinstance(sfx_result, SonoPlayable):
			track = sfx_result
		elif isinstance(sfx_result, list) and sfx_result:
			track = sfx_result[0]
		else:
			logger.warning("SFX再生中止 - トラックを解決できませんでした: %s", query)
			return None
		_sfx_resolve_cache[query] = track
		while len(_sfx_resolve_cache) > _SFX_RESOLVE_CACHE_MAX:
			_sfx_resolve_cache.pop(next(iter(_sfx_resolve_cache)))
		return track

	async def resolve_youtube_track_uri(self, track: SonoPlayable) -> str | None:
		"""トラックのYouTube URLを解決する (本体は track_adapter.resolve_youtube_url に移動)"""
		try:
			return await asyncio.wait_for(resolve_youtube_url(track), timeout=self.RESOLVE_YOUTUBE_TIMEOUT_SECONDS)
		except TimeoutError:
			logger.debug("YouTube URL の解決がタイムアウトしました")
			return None

	async def resolve_track_link_url(self, track: SonoPlayable | None) -> str | None:
		"""結果表示のリンクボタンに使える http(s) URL を返す"""
		if track is None:
			return None
		if track.uri and track.uri.startswith(("http://", "https://")):
			return track.uri if len(track.uri) <= MAX_LINK_URL_LENGTH else None
		try:
			url = await asyncio.wait_for(resolve_youtube_url(track), timeout=self.TRACK_LINK_RESOLVE_TIMEOUT_SECONDS)
		except TimeoutError:
			logger.debug("リンク用URLの解決がタイムアウトしました")
			return None
		except Exception:
			logger.debug("リンク用URLの解決に失敗しました", exc_info=True)
			return None
		if isinstance(url, str) and url.startswith(("http://", "https://")) and len(url) <= MAX_LINK_URL_LENGTH:
			return url
		return None

	async def analysis_flag(self, track: SonoPlayable | None) -> bool | None:
		"""トラックのサビ解析が完了しているかを返す (YouTube に解決できない・取得失敗時は None)"""
		if track is None:
			return None
		try:
			uri = await asyncio.wait_for(resolve_youtube_url(track), timeout=self.RESOLVE_YOUTUBE_TIMEOUT_SECONDS)
		except TimeoutError:
			logger.debug("サビ解析状況確認用のURL解決がタイムアウトしました")
			return None
		if not is_youtube_url(uri):
			return None
		status = await YTMostReplayedAPI.get_analysis_status([uri])
		if not isinstance(status, dict):
			return None
		items = status.get("items")
		if isinstance(items, list) and items and isinstance(items[0], dict):
			analyzed = items[0].get("analyzed")
			if isinstance(analyzed, bool):
				return analyzed
		return None

	def schedule_analysis_footer(self, panel: Panel, track: SonoPlayable | None) -> None:
		"""サビ解析状況をフッターへ後追いで追記する (パネルの先行表示を待たせない)"""
		q_number = self.current_q_number

		async def _append() -> None:
			try:
				if not self.is_question_active(q_number):
					return
				analysis = await self.analysis_flag(track)
				if analysis is None or not self.is_question_active(q_number):
					return
				self._set_q_msg_state(self.set_footer_track_info(panel.copy(), track, analysis), show_controls=False)
			except Exception:
				logger.debug("解析状況フッターの後追い更新に失敗しました", exc_info=True)

		task = asyncio.create_task(_append())
		self._footer_tasks.add(task)
		task.add_done_callback(self._footer_tasks.discard)

	async def _resolved_youtube_urls(self, tracks: list[SonoPlayable] | None = None) -> list[str]:
		"""対象トラックの YouTube URL を並列解決する (解析対象外の曲は除く)"""
		target_tracks = [track for track in (self.q_tracks if tracks is None else tracks) or [] if track.uri is not None]
		if not target_tracks:
			return []
		resolved = await asyncio.gather(
			*(asyncio.wait_for(resolve_youtube_url(track), timeout=self.RESOLVE_YOUTUBE_TIMEOUT_SECONDS) for track in target_tracks),
			return_exceptions=True,
		)
		return [url for url in resolved if isinstance(url, str) and is_youtube_url(url)]

	async def _get_chorus_position_or_none(self, track: SonoPlayable) -> int | None:
		"""トラックのサビ再生位置を返す (取得不可・曲長超過は None)"""
		url = await self.resolve_youtube_track_uri(track)
		if url is None:
			url = track.uri
		if not is_youtube_url(url):
			logger.debug("サビ位置取得対象外 (YouTube URL なし): uri=%s resolved=%s", track.uri, url)
			return None
		position = await YTMostReplayedAPI.get_chorus_info(url)
		length = getattr(track, "length", None)
		if not is_valid_chorus_position(position, length):
			if position is not None:
				logger.warning("サビ位置が曲長を超過: position=%s length=%s url=%s", position, length, url)
			return None
		return position

	async def resolve_chorus_position(self, track: SonoPlayable) -> int:
		"""リプレイ用のサビ再生位置を返す (取得できない場合は 0)"""
		if track.uri is not None and track.uri in self.chorus_positions:
			return self.chorus_positions[track.uri]
		position = await self._get_chorus_position_or_none(track)
		if position is None:
			return 0
		if track.uri is not None:
			self.chorus_positions[track.uri] = position
		return position

	async def _fetch_chorus_positions(self, tracks: list[SonoPlayable]) -> dict[str, int]:
		"""トラック一覧のサビ再生位置を並列取得する (曲URI -> ミリ秒)"""
		results = await asyncio.gather(*(self._get_chorus_position_or_none(track) for track in tracks), return_exceptions=True)
		positions: dict[str, int] = {}
		for track, result in zip(tracks, results, strict=True):
			if track.uri is not None and isinstance(result, int) and not isinstance(result, bool):
				positions[track.uri] = result
		return positions

	def _analysis_in_progress(self) -> bool:
		"""サビ解析が進行中かどうか (状況未取得も進行中として扱う)"""
		return self.analysis_state in ("unknown", "fetching", "progress")

	async def _analysis_status(self, urls: list[str] | None = None) -> dict | None:
		"""サビ解析状況を取得する (URL 未指定なら解決する。取得できなければ None)"""
		if urls is None:
			urls = await self._resolved_youtube_urls()
		if not urls:
			return None
		return await YTMostReplayedAPI.get_analysis_status(urls, timeout_seconds=self.ANALYSIS_STATUS_TIMEOUT_SECONDS)

	@staticmethod
	def _analysis_progress_line_from_status(status: dict | None) -> tuple[str | None, bool]:
		"""サビ解析状況を (進捗行, 完了フラグ) で返す (取得できなければ None, False)"""
		if not isinstance(status, dict):
			return None, False
		analyzed = status.get("analyzed")
		total = status.get("total")
		if not isinstance(analyzed, int) or not isinstance(total, int) or total <= 0:
			return None, False
		if analyzed >= total:
			return t("msg.q.init.analysis_complete", analyzed, total), True
		return t("msg.q.init.analysis_progress", analyzed, total), False

	async def _analysis_progress_line(self, urls: list[str] | None = None) -> tuple[str | None, bool]:
		"""サビ解析状況を (進捗行, 完了フラグ) で返す (取得できなければ None, False)"""
		return self._analysis_progress_line_from_status(await self._analysis_status(urls))

	@staticmethod
	def _unanalyzed_urls(status: dict | None) -> list[str]:
		"""サビ解析状況の items から未解析曲の YouTube URL を返す"""
		if not isinstance(status, dict):
			return []
		items = status.get("items")
		if not isinstance(items, list):
			return []
		return [
			f"https://www.youtube.com/watch?v={item['video_id']}"
			for item in items
			if isinstance(item, dict) and item.get("analyzed") is False and isinstance(item.get("video_id"), str)
		]

	async def _wait_analysis_for_urls(  # noqa: PLR0911
		self,
		urls: list[str],
		state: dict[str, str | bool | int],
		edit: Callable[[], Awaitable[None]],
		*,
		deadline: float,
		update_ui: bool = True,
	) -> None:
		"""指定 URL のサビ解析完了を待つ (期限切れ・失敗・終了時は打ち切る)"""
		if not urls or not self.playing or time.monotonic() >= deadline:
			return
		if update_ui:
			state["analysis"] = ""
			state["analysis_done"] = False
			state["analysis_failures"] = 0
		self.analysis_state = "fetching"
		if update_ui:
			try:
				await edit()
			except discord.errors.NotFound:
				return
		failures = 0
		while self.playing:
			try:
				line, done = await self._analysis_progress_line(urls)
			except Exception:
				logger.debug("サビ解析の進捗取得に失敗しました", exc_info=True)
				line, done = None, False
			if line is not None:
				self.analysis_state = "complete" if done else "progress"
				failures = 0
				if update_ui:
					state["analysis"] = line
					state["analysis_done"] = done
					state["analysis_failures"] = 0
					try:
						await edit()
					except discord.errors.NotFound:
						return
				if done:
					return
			else:
				failures += 1
				if failures >= self.ANALYSIS_STATUS_FAILED_THRESHOLD:
					self.analysis_state = "failed"
					if update_ui:
						state["analysis_failures"] = failures
						try:
							await edit()
						except discord.errors.NotFound:
							return
					return
			if time.monotonic() >= deadline:
				logger.warning("サビ解析待ちがタイムアウトしました")
				self.analysis_state = "failed"
				if update_ui:
					state["analysis"] = ""
					state["analysis_failures"] = self.ANALYSIS_STATUS_FAILED_THRESHOLD
					try:
						await edit()
					except discord.errors.NotFound:
						pass
				return
			await asyncio.sleep(self.ANALYSIS_POLL_INTERVAL_SECONDS)

	async def _select_chorus_tracks(
		self,
		q_count: int,
		state: dict[str, str | bool | int],
		edit: Callable[[], Awaitable[None]],
		*,
		deadline: float,
	) -> list[SonoPlayable]:
		"""Chorus モードで出題可能な曲 (サビ位置取得済み) を q_count 曲選ぶ"""
		selected: list[SonoPlayable] = []
		batch = list(self.q_tracks or [])
		used_uris = {track.uri for track in batch}
		remaining = [track for track in self.q_original_tracks or [] if track.uri not in used_uris]
		first_batch = True
		while batch and self.playing:
			if time.monotonic() >= deadline:
				logger.warning("サビ位置取得の期限を超過したため曲選択を打ち切ります")
				break
			if not first_batch:
				urls = await self._resolved_youtube_urls(batch)
				YTMostReplayedAPI.start_analysis_prefetch(urls)
				await self._wait_analysis_for_urls(urls, state, edit, deadline=deadline, update_ui=False)
				if not self.playing:
					break
				if time.monotonic() >= deadline:
					logger.warning("サビ位置取得の期限を超過したため曲選択を打ち切ります")
					break
			positions = await self._fetch_chorus_positions(batch)
			for track in batch:
				if track.uri is None or track.uri not in positions:
					continue
				selected.append(track)
				self.chorus_positions[track.uri] = positions[track.uri]
				if len(selected) >= q_count:
					break
			first_batch = False
			if len(selected) >= q_count or not remaining:
				break
			need = q_count - len(selected)
			if need >= len(remaining):
				batch = remaining
				remaining = []
			else:
				core_batch = trackpool.sample_questions(to_core_tracks(remaining), need, self.rng)
				batch = to_sono_tracks(core_batch, remaining)
				batch_uris = {track.uri for track in batch}
				remaining = [track for track in remaining if track.uri not in batch_uris]
		return selected

	async def _poll_analysis_progress(self, state: dict[str, str | bool | int], edit: Callable[[], Awaitable[None]]) -> None:
		"""サビ解析の進捗を開始メッセージへ表示する (解析完了 or クイズ終了まで)"""
		while self.playing:
			await asyncio.sleep(self.ANALYSIS_POLL_INTERVAL_SECONDS)
			if not self.playing:
				return
			done = False
			try:
				line, done = await self._analysis_progress_line(self.analysis_urls)
				if line is not None:
					self.analysis_state = "complete" if done else "progress"
					state["analysis"] = line
					state["analysis_done"] = done
					state["analysis_failures"] = 0
					if done:
						self.ANALYSIS_DONE.set()
					await edit()
				else:
					state["analysis_failures"] = int(state["analysis_failures"]) + 1
					# 未取得のまま失敗が続いた場合のみ「取得できませんでした」へ切り替える
					if not state["analysis"] and int(state["analysis_failures"]) == self.ANALYSIS_STATUS_FAILED_THRESHOLD:
						self.analysis_state = "failed"
						self.ANALYSIS_DONE.set()
						await edit()
			except discord.errors.NotFound:
				return
			except Exception:
				logger.debug("サビ解析の進捗表示更新に失敗しました", exc_info=True)
			if done:
				return

	def status_snapshot(self) -> dict:
		"""ダッシュボード表示用のセッション状態を返す"""
		return {
			"guild_id": self.guild_id,
			"guild_name": self.guild.name if self.guild is not None else None,
			"channel_id": self.channel_id,
			"voice_channel_name": self.voice_channel.name if isinstance(self.voice_channel, discord.VoiceChannel) else None,
			"owner_id": self.owner.id if self.owner is not None else None,
			"query": self.query,
			"question_index": self.current_q_number,
			"question_total": self.q_tracks_count,
			"participants": len(self.roster.players),
			"phase": "preparing" if not self.playing else ("answering" if self.can_answered else "playing"),
			"started_at": self.started_at,
		}

	async def end(self) -> None:
		"""クイズを終了する"""
		self.playing = False
		try:
			await self.pl.stop()
		except Exception:
			logger.error("- 再生終了エラー")
			logger.error(traceback.format_exc())

		# 待機状態を解除してループを回す
		self.NEXT.set()
		# 準備完了待機中に終了された場合も即座に解除する
		self.READY.set()
		# SFX 再生待ちで停止している場合も解除する (イベント喪失時の救済)
		self.SFX_FINISHED.set()
		# サビ解析の完了待ちで停止している場合も解除する
		self.ANALYSIS_DONE.set()

	async def play(  # noqa: C901, PLR0911, PLR0912, PLR0915
		self,
		tracks: TrackCollection,
		q_count: int,
		owner_id: int,
		query: str,
		playback_mode: str = "intro",
	) -> bool | str:
		"""クイズを開始する"""
		from mogutune.quiz.views import QuizAnswerButtonView, QuizEndView, QuizReadyButtonView  # noqa: PLC0415

		try:
			self.playing = True
			self.reset()
			self.recruiting = True
			# 主催者は自動で参加する
			self.participants.add(owner_id)
			self.roster.owner_id = owner_id
			self.playback_mode = playback_mode if playback_mode == "chorus" else "intro"
			self.start_after_analysis = self.playback_mode == "chorus"
			self.started_at = datetime.datetime.now(tz=datetime.UTC)
			self.quiz_id = telemetry.new_quiz_id()

			self.guild = client.get_guild(self.guild_id)  # fetch
			if self.guild is None:
				return await DebugLogger.report_internal_error("クイズ開始処理失敗: Guild not found")
			self.voice_channel = self.guild.get_channel(self.channel_id)
			if self.voice_channel is None:
				try:
					tc = self._get_text_channel()
					if tc is not None:
						await tc.send(view=panel_view(PanelTemplates.error(description=t("cmd.play.error.view_channel_missing"))))
				except Exception:
					logger.error("view_channel_missing 通知失敗")
					logger.error(traceback.format_exc())
				return await DebugLogger.report_internal_error("クイズ開始処理失敗: Voice Channel not found")
			if not isinstance(self.voice_channel, discord.VoiceChannel):
				try:
					tc = self._get_text_channel()
					if tc is not None:
						await tc.send(view=panel_view(PanelTemplates.error(description=t("cmd.play.error.view_channel_missing"))))
				except Exception:
					logger.error("view_channel_missing 通知失敗")
					logger.error(traceback.format_exc())
				return await DebugLogger.report_internal_error("クイズ開始処理失敗: Channel is not Voice Channel")

			# 設定を読み込み、クイズ中の設定はスナップショットする (途中変更は次回以降のクイズに反映)
			settings = await guild_settings_manager.get(self.guild_id)
			self.progression_mode = Mode(settings.progression_mode)
			self.vote_progression = VoteProgression(threshold_ratio=0.5) if self.progression_mode is Mode.VOTE else None

			# 送信権限チェック（VCテキストチャットへの送信可否。V2 コンポーネントは embed_links 不要）
			try:
				missing = check_voice_permissions(self.voice_channel)
				if "send_messages" in missing:
					description = t("cmd.play.error.missing_permissions.send_messages", self.voice_channel.mention)
					try:
						tc = self._get_text_channel()
						if tc is not None:
							await tc.send(view=panel_view(PanelTemplates.error(description=description)))
						else:
							logger.warning("送信権限不足だがフォールバック先なし: %s", description)
					except Exception:
						logger.error("送信権限不足通知失敗")
						logger.error(traceback.format_exc())
					self.playing = False
					self.reset()
					return False
			except Exception:
				logger.error("送信権限チェック失敗")
				logger.error(traceback.format_exc())

			# クイズの主催者を設定
			self.owner = await self.get_player(owner_id)
			self.roster.owner_id = owner_id

			# トラック一覧
			self.q_original_tracks = tracks.tracks
			# 重複したトラックを除く (core で判定し、URI で SonoPlayable へ引き戻す)
			unique_core_tracks = trackpool.dedupe(to_core_tracks(self.q_original_tracks))
			self.q_original_tracks = to_sono_tracks(unique_core_tracks, self.q_original_tracks)

			# 出題プールの検証
			pool_error = trackpool.validate(len(self.q_original_tracks), q_count)

			# 楽曲数が2曲未満の場合はエラーメッセージを返す
			if pool_error is trackpool.PoolError.TOO_FEW_TRACKS:
				await self._send_to_vc(view=panel_view(PanelTemplates.error(description=t("msg.q.init.must_be_at_least_two_songs"))))
				# 終了
				self.playing = False
				self.reset()
				return False

			# 有効なトラック数が問題数 (および選択肢生成に必要な最小数) よりも少ない場合はエラーメッセージを返す
			if pool_error is trackpool.PoolError.NOT_ENOUGH_TRACKS:
				await self._send_to_vc(
					view=panel_view(PanelTemplates.error(description=t("msg.q.init.not_enough_song", len(self.q_original_tracks), q_count)))
				)
				# 終了
				self.playing = False
				self.reset()
				return False

			# トラック一覧から指定された数だけランダムに取り出す (問題の生成)
			core_questions = trackpool.sample_questions(to_core_tracks(self.q_original_tracks), q_count, self.rng)
			self.q_tracks = to_sono_tracks(core_questions, self.q_original_tracks)
			self.q_tracks_count = q_count

			if self.playback_mode != "chorus":
				# 出題対象の楽曲名の手動上書きを取得しておく (失敗時は通常の曲名で表示)
				try:
					await prefetch_title_overrides(self.q_tracks)
				except Exception:
					logger.debug("楽曲名の上書き取得に失敗", exc_info=True)

			# 出題対象のサビ解析状況 (取得できなければ None)
			urls = await self._resolved_youtube_urls()
			self.analysis_urls = urls
			status = await self._analysis_status(urls)
			analysis_line, analysis_done = self._analysis_progress_line_from_status(status)
			if analysis_done:
				self.analysis_state = "complete"
			elif analysis_line is not None:
				self.analysis_state = "progress"
			else:
				self.analysis_state = "fetching"

			# 未解析曲だけサビ解析を先読みする (準備完了待ちの進捗表示のため、バックエンドへ解析を依頼する)
			YTMostReplayedAPI.start_analysis_prefetch(self._unanalyzed_urls(status))

			logger.debug(f"クイズ開始: {self.guild_id}/{self.channel_id}")

			logger.debug("Tracks Plugin Info")
			logger.debug(tracks.plugin_info)

			# 表示するプレイリスト (アルバム) のタイトルの種類を設定する
			is_album = (
				tracks.plugin_info is not None and tracks.tracks[0].source_name == "spotify" and tracks.plugin_info.get("type") == "album"
			)
			playlist_kind = "album" if is_album else "playlist"
			playlist_title_prefix = t(f"msg.q.init.description.playlist_type.{playlist_kind}")
			self.playlist_record = telemetry.PlaylistSnapshot(
				key=telemetry.playlist_key(query),
				name=tracks.name,
				kind=playlist_kind,
				source=telemetry.playlist_source(query),
				track_total=len(tracks.tracks),
			)

			# 表示するプレイリスト名のテキストを生成 (URLはプレイリストボタンで開く)
			playlist_title = playlist_title_prefix + ": **" + escape_markdown(tracks.name) + "**"
			playlist_line = f"- {playlist_title}"
			playlist_url = query if query.startswith(("http://", "https://")) else None

			# プレイヤー一覧の表示上限 (開始・解析パネル・参加カードの合計が V2 の文字数上限に収まるようにする)
			card_text_len = (
				len(t("msg.q.recruiting.status") + "\n" + t("msg.q.recruiting.hint"))
				+ len(t("view.q.participating_card.title"))
				+ len(t("view.q.host_card.title"))
				+ len(t("view.q.host_card.description"))
			)
			info_heading_len = len(f"## ▶️ {t('msg.q.init.title')}")
			analysis_title = t("msg.q.init.analysis_title")
			analysis_heading_len = max(len(f"## {icon} {analysis_title}") for icon in ("✅", "⏳", "⚠️"))
			analysis_note_key = "msg.q.init.analysis_note.chorus" if self.playback_mode == "chorus" else "msg.q.init.analysis_note"
			analysis_note = "\n\n" + t(analysis_note_key)
			playback_mode_line = "\n" + t("msg.q.init.playback_mode.chorus") if self.playback_mode == "chorus" else ""
			analysis_desc_max = max(
				len(t("msg.q.init.analysis_complete", 9999, 9999)),
				len(t("msg.q.init.analysis_progress", 9999, 9999)) + len(analysis_note),
				len(t("msg.q.init.analysis_fetching")) + len(analysis_note),
				len(t("msg.q.init.analysis_unavailable")) + len(analysis_note),
			)
			fixed_text_budget = (
				info_heading_len
				+ len(playlist_line)
				+ len(t("msg.q.init.description_body", q_count, ""))
				+ len(playback_mode_line)
				+ card_text_len
				+ analysis_heading_len
				+ 2
				+ analysis_desc_max
			)
			player_budget = max(TEXT_DISPLAY_MAX - fixed_text_budget - MARGIN, 0)

			logger.debug("- プレイヤー一覧生成")
			player_list_text = await self._player_list_text(player_budget)

			# 開始メッセージの表示状態 (サビ解析の進捗行 / 解析完了フラグ / 取得失敗回数 / プレイヤー一覧)
			ui_state: dict[str, str | bool | int] = {
				"analysis": analysis_line or "",
				"analysis_done": analysis_done,
				"analysis_failures": 0 if analysis_line is not None else 1,
				"players": player_list_text,
			}
			edit_lock = asyncio.Lock()

			def _render_panels() -> list[Panel]:
				desc = t("msg.q.init.description_body", q_count, str(ui_state["players"])) + playback_mode_line
				info_panel = PanelTemplates.info(
					title=t("msg.q.init.title"),
					description=desc,
					icon="▶️",
				)
				info_panel.thumbnail_text = playlist_line
				info_panel.thumbnail_text_first = True
				if tracks.artwork:
					info_panel.thumbnail_url = tracks.artwork
				analysis = str(ui_state["analysis"])
				if analysis:
					analysis_icon = "⏳"
					analysis += "\n\n" + t(analysis_note_key)
				elif int(ui_state["analysis_failures"]) >= self.ANALYSIS_STATUS_FAILED_THRESHOLD:
					analysis_icon = "⚠️"
					analysis = t("msg.q.init.analysis_unavailable") + "\n\n" + t(analysis_note_key)
				else:
					analysis_icon = "⏳"
					analysis = t("msg.q.init.analysis_fetching") + "\n\n" + t(analysis_note_key)
				if ui_state["analysis_done"]:
					return [info_panel]
				analysis_panel = PanelTemplates.info(
					title=t("msg.q.init.analysis_title"),
					description=analysis,
					icon=analysis_icon,
					colour=discord.Colour.from_rgb(155, 89, 182),
				)
				return [info_panel, analysis_panel]

			start_view = QuizReadyButtonView(self.guild_id, _render_panels(), playlist_url=playlist_url)

			async def _edit(*, show_controls: bool | None = None) -> None:
				async with edit_lock:
					start_view.update_panels(_render_panels(), show_controls=show_controls)
					await start_msg.edit(view=start_view)

			# クイズ開始メッセージを送信 (参加ボタン・主催者用開始ボタン付き)
			start_msg = await self._send_to_vc(view=start_view)
			if start_msg is None:
				self.playing = False
				self.reset()
				return False

			async def _refresh_players() -> None:
				ui_state["players"] = await self._player_list_text(player_budget)
				await _edit()

			self._refresh_start_view = _refresh_players

			# クイズ終了 (self.playing = False) か解析完了まで、サビ解析の進捗を表示し続ける
			poll_task = asyncio.create_task(self._poll_analysis_progress(ui_state, _edit))
			_poll_tasks.add(poll_task)
			poll_task.add_done_callback(_poll_tasks.discard)

			# 準備完了待ち (条件成立またはタイムアウトまで。サビ解析が進行中の間は絶対期限まで待機を延長する)
			self.READY.clear()
			ready_deadline = time.monotonic() + self.READY_TIMEOUT_SECONDS + self.CHORUS_ANALYSIS_TIMEOUT_SECONDS
			while True:
				try:
					await asyncio.wait_for(self.READY.wait(), timeout=self.READY_TIMEOUT_SECONDS)
					break
				except TimeoutError:
					if not self.playing:
						break
					# サビ解析が進行中の間は絶対期限まで待機を延長する
					if self._analysis_in_progress() and time.monotonic() < ready_deadline:
						continue
					self.analysis_state = "failed"
					try:
						await start_msg.delete()
					except discord.errors.NotFound:
						pass
					except discord.errors.HTTPException:
						logger.exception("準備完了メッセージの削除に失敗しました")
					await self._send_to_vc(
						view=panel_view(
							PanelTemplates.warning(
								title=t("msg.q.ready_timeout.title"),
								description=t("msg.q.ready_timeout.description"),
								icon="⏹️",
							)
						)
					)
					self.playing = False
					self.reset()
					return False
			if not self.playing:
				try:
					await start_msg.delete()
				except discord.errors.NotFound:
					pass
				except discord.errors.HTTPException:
					logger.exception("準備完了メッセージの削除に失敗しました")
				return False  # 待機中に end() された場合 (全員退出など)

			# 受付終了・参加者確定
			self.recruiting = False
			self._refresh_start_view = None
			if self.finalize_participants() == 0:
				try:
					await start_msg.delete()
				except discord.errors.NotFound:
					pass
				except discord.errors.HTTPException:
					logger.exception("開始メッセージの削除に失敗しました")
				await self._send_to_vc(
					view=panel_view(PanelTemplates.warning(description=t("view.q.start_button.no_participants"), icon="⏹️"))
				)
				self.playing = False
				self.reset()
				return False

			# サビ解析完了後に開始が選ばれている場合は、解析が終わるまで開始を待つ
			analysis_deadline = time.monotonic() + self.CHORUS_ANALYSIS_TIMEOUT_SECONDS
			if self.playing and self.start_after_analysis and self._analysis_in_progress():
				try:
					await asyncio.wait_for(self.ANALYSIS_DONE.wait(), timeout=max(analysis_deadline - time.monotonic(), 0))
				except TimeoutError:
					logger.warning("サビ解析待ちがタイムアウトしました")
					self.analysis_state = "failed"
			if self.playback_mode == "chorus" and not poll_task.done():
				poll_task.cancel()
			if not self.playing:
				try:
					await start_msg.delete()
				except discord.errors.NotFound:
					pass
				except discord.errors.HTTPException:
					logger.exception("準備完了メッセージの削除に失敗しました")
				return False

			# 準備完了成立後は start_msg から準備完了ボタンを外す
			try:
				await _edit(show_controls=False)
			except discord.errors.NotFound:
				pass

			if self.playback_mode == "chorus":
				selected_tracks = await self._select_chorus_tracks(q_count, ui_state, _edit, deadline=analysis_deadline)
				if not self.playing:
					try:
						await start_msg.delete()
					except discord.errors.NotFound:
						pass
					except discord.errors.HTTPException:
						logger.exception("準備完了メッセージの削除に失敗しました")
					return False
				if len(selected_tracks) < q_count:
					try:
						await start_msg.delete()
					except discord.errors.NotFound:
						pass
					except discord.errors.HTTPException:
						logger.exception("準備完了メッセージの削除に失敗しました")
					await self._send_to_vc(
						view=panel_view(
							PanelTemplates.error(description=t("msg.q.init.not_enough_chorus_songs", len(selected_tracks), q_count))
						)
					)
					self.playing = False
					self.reset()
					return False
				self.q_tracks = selected_tracks
				self.q_tracks_count = len(selected_tracks)
				try:
					await prefetch_title_overrides(self.q_tracks)
				except Exception:
					logger.debug("楽曲名の上書き取得に失敗", exc_info=True)

			for i, q in enumerate(self.q_tracks, 1):
				if not self.playing:
					break

				logger.debug(f"{i}問目")

				self.current_q_number = i
				self.current_q_track = q
				self.answer_target_track = None
				self.is_skipping_current_q_by_exception = False
				self.q_resolved = False

				# プレイヤー一覧テキストを更新する
				logger.debug("- プレイヤー一覧更新")
				ui_state["players"] = await self._player_list_text(player_budget)
				await _edit()

				self.NEXT.clear()
				self.advancing = False
				self.expect_user_next = False
				self.cancel_next_fallback()
				self.cancel_raise_hand_window()
				# 前の問題の進行投票をリセットする
				if self.vote_progression is not None:
					self.vote_progression.reset()

				logger.debug("- タイトル更新")
				# タイトルを更新 (結果表示から問題表示へ戻す際に解答/スキップボタンを復元する)
				# 最初の問題はプレースホルダを経由せず、最終状態のまま送信する (送信直後の編集を避ける)
				if self.q_msg is None:
					q_view = QuizAnswerButtonView(self.guild_id, self._question_panel())
					sent = await self._send_to_vc(view=q_view)
					if sent is None:
						try:
							await start_msg.delete()
						except Exception:
							logger.debug("開始メッセージの削除に失敗しました", exc_info=True)
						self.playing = False
						self.reset()
						return False
					self.q_msg = sent
					self.q_view = q_view
					self.q_writer = QuizMessageWriter(sent, guild_id=self.guild_id, label=f"q_msg (guild={self.guild_id})")
				else:
					self._set_q_msg_state(self._question_panel(), show_controls=True, reset_controls=True)

				# SFX
				await self.play_sfx(SFX.Q)
				# SFX 再生中に end() された場合は問題を開始しない
				if not self.playing:
					break

				# 問題開始時刻を更新
				self.q_start_time = datetime.datetime.now(tz=datetime.UTC)

				# 解答ができる状態にする
				self.can_answered = True

				# 問題が実際に開始した時点で結果を「正解者なし」として記録する
				self.q_results.setdefault(self.current_q_number, None)

				# 参加中プレイヤーの参加問題数を加算する (問題が実際に開始した時点で数える)
				for player in self.roster.players:
					self.participant_questions[player.id] = self.participant_questions.get(player.id, 0) + 1

				# 問題ごとの記録を開始する
				self._start_question_record(q)

				logger.debug("- 再生開始")

				# 再生 (SonoLink の play() は現在の paused 状態を引き継ぐため明示的に解除する)
				logger.debug("再生状態 - paused: %s, position: %s, volume: %s", self.pl.paused, self.pl.position, self.PL_VOLUME)
				start_position = self.chorus_positions.get(q.uri, 0) if self.playback_mode == "chorus" and q.uri is not None else 0
				if start_position:
					logger.debug("サビ位置から再生: %s (%d ms)", q.uri, start_position)
				await self.pl.play(q, start=start_position, volume=self.PL_VOLUME, paused=False)
				await self.NEXT.wait()  # 待機
				if not self.is_skipping_current_q_by_exception:
					await self.pl.pause()  # 念の為一時停止

				# 解答ができない状態にする
				self.can_answered = False
				# 解答者をリセット
				self.answering_player = None
				# 全プレイヤーの不正解フラグをリセット
				self.refresh()
				self.clear_current_q_track_state()

				logger.debug("- 再生終了")

				# 削除対象のメッセージたちを削除する
				await self._cleanup_messages()

				# 待機
				logger.debug("待機")
				if not self.playing:
					break
				await asyncio.sleep(self.q_wait_seconds)
				# 待機時間をリセット
				self.q_wait_seconds = self.DEFAULT_Q_WAIT_SECONDS

			# 解答メッセージと残りの削除対象メッセージを削除する
			self._close_q_writer()
			if self.q_msg is not None:
				self.next_cleanup_messages.append(self.q_msg)
				self.q_msg = None
			await self._cleanup_messages()

			try:
				logger.debug("ランキング生成")
				# ランキングテキストを生成 (トップ3まで。表示上限を超える分は「他 N 人」に省略)
				kept_ranking, omitted_ranking = truncate_lines(await self._ranking_lines(), LIST_MAX_CHARS)
				if omitted_ranking:
					kept_ranking.append(t("msg.q.others", omitted_ranking))
				ranking_text = "\n".join(kept_ranking)

				# 問題ごとの正解者をページ分割して終了メッセージで送信する
				panels = self._end_panels(ranking_text, await self._question_result_lines())
				feedback_notice = self._feedback_notice_panel()
				_feedback_q_tracks = list(self.q_tracks or [])
				try:
					_resolved_video_ids = await asyncio.wait_for(
						asyncio.gather(
							*(resolve_youtube_video_id(track) for track in _feedback_q_tracks),
							return_exceptions=True,
						),
						timeout=self.FEEDBACK_VIDEO_ID_TIMEOUT_SECONDS,
					)
				except TimeoutError:
					_resolved_video_ids = [None] * len(_feedback_q_tracks)
				feedback_video_ids = [video_id if isinstance(video_id, str) and video_id else None for video_id in _resolved_video_ids]
				feedback_tracks = [
					FeedbackTrack(
						number=number,
						display_title=self.format_track_title(track, with_author=True),
						title=track.title,
						author=track.author,
						uri=track.uri,
						identifier=getattr(track, "identifier", None),
						video_id=video_id,
						source_name=track.source_name,
					)
					for number, (track, video_id) in enumerate(zip(_feedback_q_tracks, feedback_video_ids, strict=True), 1)
				]
				view = QuizEndView(
					self.query,
					q_count,
					panels,
					feedback_notice=feedback_notice,
					feedback_tracks=feedback_tracks,
					guild_id=self.guild_id,
					channel_id=self.channel_id,
					playback_mode=self.playback_mode,
				)  # 再度プレイ + ページ送り + フィードバック
				await self._send_to_vc(view=view)
			except Exception:
				logger.error("- 終了メッセージ送信/ランキング生成エラー")
				logger.error(traceback.format_exc())

			# リーダーボードへ結果を記録する (失敗しても終了処理は継続する)
			try:
				stats = leaderboard.build_quiz_stats(self.q_results, self.participant_questions)
				await leaderboard.record_quiz_results(self.guild_id, stats, datetime.datetime.now(tz=datetime.UTC))
			except Exception:
				logger.error("- リーダーボード記録エラー")
				logger.error(traceback.format_exc())
				await DebugLogger.report_internal_error(traceback.format_exc())

			# クイズ履歴を記録する (ダッシュボード用。失敗しても終了処理は継続する)
			try:
				correct_counts: dict[int, int] = {}
				for player_id in self.q_results.values():
					if player_id is not None:
						correct_counts[player_id] = correct_counts.get(player_id, 0) + 1
				await telemetry.record_quiz_history(
					telemetry.QuizHistory(
						quiz_id=self.quiz_id,
						playlist=self.playlist_record,
						guild_id=self.guild_id,
						guild_name=self.guild.name if self.guild is not None else None,
						channel_id=self.channel_id,
						voice_channel_name=self.voice_channel.name if isinstance(self.voice_channel, discord.VoiceChannel) else None,
						owner_id=self.owner.id if self.owner is not None else None,
						query=self.query,
						question_total=self.q_tracks_count,
						completed_questions=len(self.q_results),
						participants=sorted(self.participant_questions),
						correct_counts=correct_counts,
						started_at=self.started_at,
						ended_at=datetime.datetime.now(tz=datetime.UTC),
					)
				)
			except Exception:
				logger.exception("- クイズ履歴記録エラー")

			# 問題ごとの記録を保存する (ダッシュボード用。失敗しても終了処理は継続する)
			try:
				await telemetry.record_quiz_questions(self.quiz_id, self._question_records)
			except Exception:
				logger.exception("- 問題記録エラー")

			logger.debug("クイズ終了")
			# 終了
			self.reset()
			# await self.end()
			return True
		except Exception:
			return await DebugLogger.report_internal_error(traceback.format_exc())

	def _build_answer_state(self, current_track: SonoPlayable | None) -> answers.AnswerState:
		"""早押し受理判定用の状態を組み立てる"""
		state = answers.AnswerState()
		state.current_track_uri = current_track.uri if current_track is not None else None
		state.answering_player_id = self.answering_player.id if self.answering_player is not None else None
		state.can_answer = self.can_answered
		state.question_started_at = self.q_start_time
		return state

	def _answer_time_sec(self) -> str:
		"""問題開始からの経過時間 (表示用)"""
		if self.q_start_time is None:
			return "-1"
		return f"{(datetime.datetime.now(tz=datetime.UTC) - self.q_start_time).total_seconds():.3f}"

	async def _send_raise_hand_error(self, interaction: discord.Interaction, error: answers.RaiseHandError) -> None:
		"""早押しの拒否理由を ephemeral で返す"""
		if error is answers.RaiseHandError.NOT_PLAYING:
			await interaction.respond(
				view=panel_view(PanelTemplates.warning(description=t("msg.q.answering.not_playing.description"))),
				ephemeral=True,
				delete_after=2,
			)
			return
		if error is answers.RaiseHandError.ALREADY_ANSWERING and self.answering_player is not None and self.guild is not None:
			# 解答中のプレイヤー名を取得
			mb = await self.guild.get_or_fetch(discord.Member, self.answering_player.id)
			pn = mb.mention if mb is not None else str(self.answering_player.id)
			await interaction.respond(
				view=panel_view(
					PanelTemplates.warning(
						title=t("msg.q.answering.title"),
						description=t("msg.q.answering.already.description", pn, self._answer_time_sec()),
						icon="⚠️",
					)
				),
				ephemeral=True,
				delete_after=3,
			)
			return
		if error is answers.RaiseHandError.NOT_JOINED:
			# クイズに参加していないユーザーがクリックした場合はエラーメッセージを返す
			await interaction.respond(
				view=panel_view(PanelTemplates.error(description=t("view.q.answer_button.not_joined"))),
				ephemeral=True,
				delete_after=3,
			)
			return
		if error is answers.RaiseHandError.MISS:
			# お手つき中のプレイヤーをはじく (プレイヤー数一人の場合ははじかない)
			await interaction.respond(
				view=panel_view(PanelTemplates.error(description=t("view.q.answer_button.miss"))),
				ephemeral=True,
				delete_after=3,
			)
			return
		# CANNOT_ANSWER (ALREADY_ANSWERING で解答者が取れない場合もここへフォールバック)
		await interaction.respond(
			view=panel_view(PanelTemplates.warning(description=t("view.q.answer_button.cannot_answered"))),
			ephemeral=True,
			delete_after=3,
		)

	async def _decide_raise_hand_window(self, window: RaiseHandWindow) -> None:
		"""判定ウィンドウ終了後に Snowflake 昇順で勝者を確定する"""
		try:
			await asyncio.sleep(self.RAISE_HAND_WINDOW_SECONDS)
			current_track = self.pl.current if self.pl is not None else None
			answer_state = self._build_answer_state(current_track)
			answer_state.can_answer = answer_state.can_answer and self.playing and not self.q_resolved
			winner, rejected = answers.select_raise_hand_winner(answer_state, self.roster, window.candidates)
			window.rejected = rejected
			if winner is not None:
				snowflake, user_id = winner
				player = self.roster.get(user_id)
				if player is None:
					window.rejected[user_id] = answers.RaiseHandError.NOT_JOINED
				else:
					window.winner_snowflake = snowflake
					self.answering_player = player
					self.answer_target_track = current_track
					logger.debug("早押し確定: user=%s snowflake=%s 候補=%d", user_id, snowflake, len(window.candidates))
		except asyncio.CancelledError:
			for _snowflake, user_id in window.candidates:
				window.rejected.setdefault(user_id, answers.RaiseHandError.CANNOT_ANSWER)
			raise
		except Exception:
			logger.exception("早押し判定ウィンドウの処理に失敗しました")
			for _snowflake, user_id in window.candidates:
				window.rejected.setdefault(user_id, answers.RaiseHandError.CANNOT_ANSWER)
		finally:
			if self._raise_hand_window is window:
				self._raise_hand_window = None
			window.task = None
			window.done.set()

	def cancel_raise_hand_window(self) -> None:
		"""受付中の早押し判定ウィンドウを破棄する"""
		window = self._raise_hand_window
		if window is None:
			return
		self._raise_hand_window = None
		for _snowflake, user_id in window.candidates:
			window.rejected.setdefault(user_id, answers.RaiseHandError.CANNOT_ANSWER)
		if window.task is not None and not window.task.done():
			window.task.cancel()
		window.done.set()

	async def raise_hand(self, interaction: discord.Interaction, user_id: int) -> None:
		"""早押しを受け付け、判定ウィンドウ後に再生を一時停止して解答の選択肢を送信する"""
		from mogutune.quiz.views import QuizAnswerSelectView  # noqa: PLC0415

		logger.debug(f"解答開始: {user_id}")
		if self.pl is None:
			await interaction.respond(
				view=panel_view(
					PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error("Session.player is None"))
				),
				ephemeral=True,
			)
			return
		if self.guild is None:
			await interaction.respond(
				view=panel_view(PanelTemplates.internal_error(error_code=await DebugLogger.report_internal_error("Session.guild is None"))),
				ephemeral=True,
			)
			return

		# 解答対象のトラックを受理判定の前に捕獲する (以降の await 中に player.current が None になっても判定を維持する)
		current_track = self.pl.current
		result = answers.check_raise_hand(self._build_answer_state(current_track), self.roster, user_id)
		if isinstance(result, answers.RaiseHandError):
			await self._send_raise_hand_error(interaction, result)
			return

		# 押下を同期的にウィンドウへ登録してから defer する (defer の応答順に左右されないようにする)
		window = self._raise_hand_window
		if window is None:
			window = RaiseHandWindow()
			self._raise_hand_window = window
			window.candidates.append((interaction.id, user_id))
			window.task = asyncio.create_task(self._decide_raise_hand_window(window), name=f"quiz-raise-hand-{self.guild_id}")
		else:
			window.candidates.append((interaction.id, user_id))

		try:
			await interaction.response.defer()
		except Exception:
			# 応答できなかった押下は候補から外す (勝者に選ばれていた場合は状態を戻す)
			window.candidates = [candidate for candidate in window.candidates if candidate[0] != interaction.id]
			if window.winner_snowflake == interaction.id:
				window.winner_snowflake = None
				self.answering_player = None
				self.answer_target_track = None
			raise
		await window.done.wait()

		# 勝者以外は拒否理由を返す (勝者より後に押した人は「解答中」扱い)
		if window.winner_snowflake != interaction.id:
			error = window.rejected.get(user_id, answers.RaiseHandError.ALREADY_ANSWERING)
			await self._send_raise_hand_error(interaction, error)
			return

		# 解答中プレイヤーと対象トラックは判定時に確定済み
		pl = self.answering_player
		if pl is None:
			await self._send_raise_hand_error(interaction, answers.RaiseHandError.CANNOT_ANSWER)
			return

		# 解答までにかかった時間を計算
		answer_time_sec = self._answer_time_sec()

		# 解答中のプレイヤー名を取得
		mb = await self.guild.get_or_fetch(discord.Member, pl.id)
		pn = mb.mention if mb is not None else str(pl.id)

		# 部品を無効化
		# if interaction.view is not None:
		# 	interaction.view.disable_all_items()

		# 一時停止する
		self.ANSWERED.clear()
		logger.debug("- 一時停止")
		self.answer_pause_position = self.pl.position
		await self.pl.pause()

		# 全プレイヤーの不正解フラグをリセット
		self.refresh()

		# 解答中メッセージを表示する (解答ボタン付きメッセージのパネルを更新)
		self._set_q_msg_state(
			PanelTemplates.info(
				title=t("msg.q.answering.title"),
				description=t(
					"msg.q.answering.description",
					pn,
					answer_time_sec,
				),
				icon="💭",
			)
		)

		# SFX (解答受付音) は背後で鳴らし、選択肢メニューは終了を待たずに出す
		# (解答確定時は answer() が restore_track_after_sfx=False にするため、SFX終了時の復帰がリプレイ再生を上書きしない)
		sfx_task = asyncio.create_task(self.play_sfx(SFX.A))
		self._sfx_tasks.add(sfx_task)
		sfx_task.add_done_callback(self._sfx_tasks.discard)

		# SFX 再生中にクイズが終了した場合は選択肢を出さない
		if not self.playing:
			return

		# 解答の選択肢セレクターを送信する
		settings = await guild_settings_manager.get(self.guild_id)
		select_msg = await interaction.followup.send(
			view=QuizAnswerSelectView(self.guild_id, await self.get_answer_tracks(), with_author=settings.artist_in_answers),
			ephemeral=True,
			wait=True,
		)

		try:
			# ユーザーが解答するまで最大7秒待機
			await asyncio.wait_for(self.ANSWERED.wait(), timeout=7.0)
		except TimeoutError:
			# タイムアウトした場合 (解答がなかった場合)
			logger.debug("- 解答なし: 不正解判定")
			if self.answering_player:
				# 不正解
				self.answering_player.incorrect()
				self._record_wrong_attempt(self.answering_player.id, "answer_timeout")
				# 解答時間切れを全員に表示する
				self._set_q_msg_state(
					PanelTemplates.error(
						title=t("msg.q.answering.timeout.title"),
						description=t("msg.q.answering.timeout.description", pn),
						icon="⌛",
					)
				)
				# セレクターを削除する (解答時は answer_select_callback 側で削除済み)
				try:
					await select_msg.delete()
				except discord.errors.NotFound:
					pass
		finally:
			await asyncio.sleep(2)
			# 正解が出ておらず、次の問題に進んでいない場合のみ再生を再開する
			if self.can_answered:
				# 解答ができる状態にする
				self.answering_player = None
				# 不正解 SFX などが再生中の場合はその終了を待ってから再開する
				if self.is_playing_sfx:
					try:
						await asyncio.wait_for(self.SFX_FINISHED.wait(), timeout=10)
					except TimeoutError:
						logger.warning("SFX の終了待機がタイムアウトしました")
				# 解答ウィンドウ中に出題トラックが終了した場合は復帰できないため、タイムアップ処理へ移す
				if self.pl.current is None:
					# クイズ終了済みの場合は何もしない (再生やタイムアップ処理を行わない)
					if self.playing:
						logger.debug("- 出題トラック終了済み: タイムアップ処理へ")
						target = self.answer_target_track if self.answer_target_track is not None else self.current_q_track
						if target is None:
							self.NEXT.set()
						else:
							try:
								await self.reveal_answer_on_timeout(target)
							except Exception:
								logger.exception("タイムアップ処理に失敗しました")
								self.NEXT.set()
				else:
					# 再生再開
					logger.debug("- 再生再開")
					# 回答開始時の再生位置から3秒戻して再生する (回答開始時の再生位置が4秒未満の場合は最初から再生する)
					if self.answer_pause_position >= self.RESUME_SEEK_MIN_POSITION_MS:
						resume_position = self.answer_pause_position - self.RESUME_SEEK_BACK_MS
					else:
						resume_position = 0
					await self.pl.seek(resume_position)
					await self.pl.resume()

		# 解答中メッセージを問題表示に戻す (正解時は正解パネルと次ボタンを維持する)
		if self.can_answered:
			self._set_q_msg_state(self._question_panel())

		# 部品を有効化
		# if interaction.view is not None:
		# 	interaction.view.enable_all_items()

	async def answer(self, user_id: int, answer: str) -> SonoPlayable | None:
		"""解答する"""
		logger.debug(f"解答判定: {user_id} - {answer}")
		if self.ANSWERED.is_set() or self.q_resolved or self.answering_player is None or self.answering_player.id != user_id:
			logger.debug("解答できない状態または解答者以外のため拒否: %s", user_id)
			return None
		# 二重送信を防ぐため、await より前に解答済みとしてロックする
		self.ANSWERED.set()
		# 背後で SFX.A が鳴っている場合に備え、解答確定後は SFX終了時の問題曲復帰を無効化する
		self.restore_track_after_sfx = False
		if self.pl is None:
			await DebugLogger.report_internal_error("Session.player is None")
			return None

		# 解答対象は受理時に捕獲したトラックを使う (再生終了イベントで player.current が None になっても判定できるように)
		target = self.answer_target_track if self.answer_target_track is not None else self.pl.current
		if target is None:
			logger.warning("解答対象のトラックが見つかりません: %s", user_id)
			return None
		if target.uri is None:
			logger.warning("解答対象のトラックに URI がありません: %s", user_id)
			return None

		if not self.roster.is_joined(user_id):
			await DebugLogger.report_internal_error("User is not in players")
			return None

		# 回答者を取得
		player = await self.get_player(user_id)
		if player is None:
			await DebugLogger.report_internal_error("Player not found")
			# 解答者をリセット
			self.answering_player = None
			self.ANSWERED.set()
			return None

		if answers.is_correct(answer, target.uri):
			logger.debug("- 正解")
			# 解答ができない状態にする
			self.can_answered = False
			self.q_resolved = True
			correct_track = target
			# 正解
			player.correct()
			# 問題ごとの正解者を記録する (正解は1問につき1人)
			self.q_results[self.current_q_number] = player.id
			self._resolve_question_record("correct", correct_user_id=player.id)
			# 次の問題へ進む
			# logger.debug("- 次の問題へ")
			# self.NEXT.set()
			# await self.pl.stop()
			self.ANSWERED.set()
			return correct_track
		# 不正解
		logger.debug("- 不正解")
		# 解答ができる状態にする
		self.can_answered = True
		player.incorrect()
		self._record_wrong_attempt(user_id, "wrong_answer")
		self.ANSWERED.set()
		return None


if __name__ == "__main__":
	# 参加者確定で参加表明していないプレイヤーだけが除外される
	_roster = Roster()
	for _uid in (1, 2, 3):
		_roster.add_player(_uid)
	assert filter_roster_participants(_roster, {1, 3}) == [2]  # noqa: S101
	assert [player.id for player in _roster.players] == [1, 3]  # noqa: S101
	assert filter_roster_participants(_roster, {1, 2, 3}) == []  # noqa: S101
	# サビ再生位置の検証 (None・曲長超過は無効、先頭 0ms は有効)
	assert is_valid_chorus_position(None, 180000) is False  # noqa: S101
	assert is_valid_chorus_position(0, 180000) is True  # noqa: S101
	assert is_valid_chorus_position(179999, 180000) is True  # noqa: S101
	assert is_valid_chorus_position(180000, 180000) is False  # noqa: S101
	assert is_valid_chorus_position(5000, None) is True  # noqa: S101
	assert is_valid_chorus_position(True, 180000) is False  # noqa: S101
	print("filter_roster_participants self-check passed")  # noqa: T201
