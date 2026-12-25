# AGENTS.md

## 開発コマンド

```bash
# サブモジュール初期化 (clone 直後 / Core 更新後)
git submodule update --init

# 依存インストール
uv sync

# リント (ruff select = ["ALL"], pyproject.toml で設定済み)
ruff check mogutune/ main.py

# フォーマット (タブインデント, 行長140)
ruff format mogutune/ main.py

# ローカル実行
python main.py

# ストレージ自己チェック (JSON)
python -m mogutune.storage.json_store

# ランチャー自己チェック
python tools/launch.py --self-check

# Windows ワンクリック起動
start.bat

# ロケール差分チェック (core サブモジュールのテストで実施)
# core ディレクトリで: uv run pytest tests/test_locales.py
```

テストフレームワーク・型チェックは未導入 (core サブモジュールには pytest あり)。

## Python / 環境

- **Python 3.13 必須** (`.python-version` / `requires-python = ">=3.13"`)
- パッケージ管理は **uv**。`mogutune-core` は `core/` サブモジュール (`MoguTune-Core`) を `[tool.uv.sources]` の editable path 参照で取り込み、サブモジュールのコミットで固定する。`requirements.txt` は `uv export -o requirements.txt --no-hashes --no-dev` で自動生成（手編集禁止）。`[tool.uv] exclude-newer = "1 week"` で1週間以内のリリースのみ解決
- `main.py` は dotenv のロードを試みて失敗しても続行する（本番では compose で環境変数を注入）
- **モジュール import 時の副作用**:
  - `mogutune/app.py` はモジュール読み込み時に `App.load_pyproject()` を実行する。**`pyproject.toml` が存在しないと失敗する**
  - `mogutune/client.py` の import で `setup_logging()` (`mogutune/logger.py`) が実行され、`./logs/` ディレクトリが作成される
- ローカル実行には Lavalink サーバーが必要。MongoDB は `STORAGE_BACKEND=mongo` の場合のみ必要（`.env.example` / `compose.yml` 参照）。Windows では `start.bat` で JSON モードのまま起動できる

## アーキテクチャ要点

- **リポジトリ構成**: `core/` は [MoguTune-Core](https://github.com/Ezolys/MoguTune-Core) の git submodule（クイズの純粋ロジック `mogutune_core` とロケールの単一ソース）。clone 時は `--recurse-submodules` が必要で、Core 更新は `cd core && git pull` → 親リポジトリで `git add core` してコミットする
- **エントリポイント**: `main.py` → `mogutune/client.py:run()` で locale 読込 → Cog 読込 → コマンドのローカライズ → Bot 起動
- **Cog のロード**: `client.load_extensions("mogutune.cogs.commands")` — Cog モジュールは `mogutune/cogs/commands/` 直下に `.py` ファイルとして置く（`dev.py` / `general.py` / `quiz.py`。`cogs/commands/` には `__init__.py` 不要）
- **ストレージ**: `mogutune/storage/` の `Storage` 抽象を `on_ready` で `connect()`（失敗時は `os._exit(1)`）。`STORAGE_BACKEND=mongo` (既定) は `mogutune_core.db.DBManager` (`DB_URI` / `DB_NAME` 必須、`pymongo.AsyncMongoClient`) を使う `MongoStorage`、`json` は `data/mogutune.json` (`JSON_STORAGE_PATH` で変更可) を使う `JsonStorage`。JSONは単一プロセス前提で、書き込みはコピー→原子的replace→メモリ反映、起動時に `.bak` を作成。JSON時はダッシュボード向けテレメトリを無効化し、ダッシュボードは Mongo 専用。保存項目は `presets` / `guild_settings` / `playlists` / `leaderboard` (`playlists` は `/preset` コマンドで登録するお気に入りプレイリスト (URL・曲数のみ保持)、`leaderboard` は `/leaderboard` コマンドで扱う) に加え、ダッシュボード向けの `command_logs` / `internal_errors` / `bot_status` / `guilds` / `quiz_history` / `quiz_questions` / `bot_state`
- **Lavalink**: sonolink を使用。ノード情報は環境変数 `LAVALINK_HOST` / `LAVALINK_PORT` / `LAVALINK_PASSWORD` / `LAVALINK_SECURE` / `LAVALINK_LABEL`（ノード ID として使用）から読み込み。`LAVALINK_SECURE=true` の場合は `https://` URI 形式で登録する（sonolink 1.3.0 の `create_node` に secure 引数がないため）。ノード登録は Bot の `__init__` で同期的に行い、接続（`sl_client.start()`）は py-cord の `on_connect` で最大5回・5秒間隔でリトライし、全失敗時は `sys.exit(1)` と KumaSan error ping。接続後は `on_ready` から5分間隔の監視タスク (`check_lavalink_nodes`) が動き、未接続ノードは `node.reconnect()` で再接続する（sonolink の自動再接続が retries を使い切った後は `connect()` が無視されるため）。接続済みでも REST (`/v4/info`) が10秒応答しなければゾンビ接続とみなして `node.reconnect()` する。自動切断 (Inactivity) は無効化し、切断管理はクイズセッション側に一任する
- **ボイス接続**: `voice_channel.connect(cls=sonolink.Player)` (`quiz/prepare.py`) — sonolink の Player クラスを使う。検索は `sl_client.search_track()` で行い、`SearchResult` を `track_adapter.unpack_search()` で正規化する（エラー・空結果は None）
- **クイズ**: `mogutune/quiz/` サブパッケージ（manager / session / views / feedback / prepare / events / results / message_writer に分割、`__init__.py` で全公開。`player.py` は core の再エクスポート）。`quiz_session_manager` シングルトンが guild_id をキーに管理し、1ギルドにつき1セッションまで。**ゲームロジック (Roster / trackpool / answers / ranking) は `mogutune-core` パッケージの純粋ロジックを使用**。`session.py` はオーケストレーション (Discord UI / sonolink 再生 / SFX / ロケール写像) のみを担い、`mogutune/track_adapter.py` (quiz パッケージ外) が sonolink.Playable ↔ core.Track の変換を集約する (変換はこの1箇所のみ)。`resolve_youtube_url()` も同ファイルにあり、サビ検出 (`QuizSession.resolve_youtube_track_uri` はデリゲート) で共用する。q_msg の表示更新は `message_writer.py` の `QuizMessageWriter` が単一ワーカーで直列化・合流し、編集後に fetch で反映を確認して未反映なら再適用する（Discord 側の編集巻き戻り対策。discord-api-docs #7980 / #8631）。出題中のメッセージにはアートワーク画像を付けない（正解・スキップ・タイムアップの結果表示には付ける）。スタートメッセージのプレイリストサムネイルは毎問編集されるため表示しない。解答確定時の進行ボタン（次の問題へ）は q_msg ではなく別メッセージで送信し、送信に失敗した場合は `NEXT_FALLBACK_SECONDS` の自動進行で復帰する。`on_sonolink_track_end` の FINISHED は現在の問題のトラック以外（前の問題のリプレイ等の遅延イベント）を無視する。終了画面はトップ3ランキング + 問題ごとの正解者を表示し、文字数上限を超える場合は `results.py` の `truncate_lines` / `paginate_lines` で省略・ページ分割する (`QuizEndView` のページ送りボタン)。問題ごとの正解者 ID は `QuizSession.q_results`、プレイヤーごとの参加問題数は `QuizSession.participant_questions` に記録する
- **リーダーボード**: `mogutune/leaderboard.py` がストレージのリーダーボード (`_id = "{guild_id}:{user_id}"`) へクイズ終了時に正解数・参加問題数 (プレイヤーごとの在籍問題数)・参加クイズ数を加算し、`/leaderboard` コマンド (`general.py`) がギルド単位の上位 N 件を、`/stats` コマンドが実行者自身の順位・統計 (ephemeral) を表示する
- **プリセット更新**: `on_ready` で1時間おきに `update_presets` タスクが起動し、Cog `QuizCommands.load_presets()` がストレージからプリセットを再読込する
- **効果音 (SFX)**: `mogutune/sfx.py` の `SFX` Enum が `SFX_QUIZ_{CORRECT,INCORRECT,Q,A,ERROR}` 環境変数からパスを読み込み。URL または Lavalink内の絶対パス（`/opt/Lavalink/sfx/` 配下のみ許可、`session.py::resolve_sfx_track` で検査。Lavalink v4 の local ソースは生の絶対パスを identifier に要求するため、`source=None` を明示して `search_track` に素通しする）を指定し、未設定・解決不可の SFX はスキップされる
- **フィードバック**: クイズ終了メッセージの「フィードバック」ボタンから `mogutune/quiz/feedback.py` のモーダルで楽曲名・サビ位置の誤りを報告できる。25問以下はモーダル内のドロップダウン、26問以上は ephemeral のページ切り替え問題選択ビューを経由する。`YTMostReplayedAPI.send_feedback()` が `BACKEND_API_URL` の `POST /feedback` へ送信し、報告者ユーザーID・ユーザー名も送信する（モーダルと問題選択画面に注意文を表示）。Spotify 等の非 YouTube 曲も送信時に `track_adapter.resolve_youtube_video_id()` で YouTube 動画IDへ解決して `video_id` に送る（解決失敗時は None）。送信失敗時は ephemeral でエラー表示し、クイズ終了処理には影響させない。ダッシュボードから報告元の動画へ楽曲名（`title_overrides`）・サビ位置（`manual_chorus`）を手動上書きでき、Bot はプレイリスト読込時に `YTMostReplayedAPI.get_title_overrides()` で楽曲名の上書きを取得して `track_adapter.py` のキャッシュ経由で `format_track_title()` に反映する（YouTube 曲は動画ID、非 YouTube 曲は曲 URI をキーにし、バックエンドは報告元の曲 URI も `track_uris` として保持する。サビ位置は `/chorus` が上書きを優先して返す）
- **サビ検出**: `mogutune/chorus.py` の `YTMostReplayedAPI` が `BACKEND_API_URL` / `BACKEND_API_SECRET` の外部 API からサビ再生位置 (ミリ秒) を取得。`get_analysis_status()` でサビ解析の完了状況を取得し、クイズ開始メッセージの解析状況表示と、正解・タイムアップ・スキップのフッター表示に使う。`get_backend_version()` は `/version` から API と解析 Worker のバージョンを取得し `/about` に表示する (Worker は Backend API 側が `bot_state` のハートビートで `online` を判定する)。Spotify 起源曲は `track_adapter.resolve_youtube_url()` の成功キャッシュ（同時解決を共有）で YouTube URL に解決してから問い合わせる
- **再生モード**: `/play` の `playback_mode` オプションまたは開始モーダルで `intro` (曲の先頭から) / `chorus` (サビから) をクイズ開始ごとに選択する (`prepare_play` → `QuizSession.play` に渡し、`QuizEndView` / リプレイボタンへ引き継ぐ)。`chorus` モードでは `start_after_analysis` を強制して解析完了まで待ち、`q_count` 曲の候補ごとに `/chorus` でサビ位置を取得して取得できない曲・曲長を超える曲を除外する。不足時は未試行の曲から補充して解析・判定を繰り返し、揃わなければ `msg.q.init.not_enough_chorus_songs` で中断する。確定した曲は `chorus_positions` にキャッシュし、問題再生を `pl.play(q, start=...)` でサビ位置から開始する。正解・スキップ・タイムアップのリプレイは `resolve_chorus_position()` 経由で同じキャッシュを利用する
- **ラウドネス**: `mogutune/normalizer.py` が Lavalink プラグイン `L3N-Plugin` (https://github.com/Ezolys/L3N-Plugin) の `loudnessNormalization` フィルタを `player.set_filters` で適用する。プラグイン側が K-weighting (ITU-R BS.1770) で momentary loudness を計測し、`NORMALIZE_TARGET_LUFS` へ向けてゲインを動的補正しつつピークを `NORMALIZE_LIMITER_MAX_AMPLITUDE` に制限する (Backend API の `/lufs` 解析・`loudness_cache`・解析待ちは廃止)。音量は `MUSIC_VOLUME` をそのまま使用し、SFX にも同じフィルタが作用する
- **死活監視**: `mogutune/kumasan.py` の `KumaSan` が Uptime Kuma へ heartbeat を送信。`UPTIME_KUMA_PUSH_URL` 未設定ならスキップ。`on_ready` 時と1分ごとの `send_heartbeat` ループ、Lavalink 接続失敗時にも ping 送信
- **共通モジュール**:
  - `app.py`: `App` クラス — pyproject.toml から名前・バージョンを読み込み、開発者情報を保持（`/about` で使用）
  - `embeds.py`: `EmbedsTemplates` — info/success/warning/error/internal_error の埋め込みテンプレート。応答メッセージはこれを使う
  - `debug_logger.py`: `DebugLogger.report_internal_error()` — 内部例外を UUID7 ベースのエラーコード付きでデバッグチャンネルへ投稿し、同時に `internal_errors` へ記録する（`source` / `guild_id` / `user_id` / `command` を任意で受け取る）
  - `logger.py`: `setup_logging()` — コンソール INFO + `logs/app.log` へローテーション出力 (5MB×5)
  - `localizations.py`: `Localization` — pycord-localizer の `I18n` ラッパー + 手動翻訳用 `translate()`
  - `url_query_labels.py`: `/play` の URL オートコンプリート用に Spotify / YouTube / SoundCloud の URL 種別判定とローカライズ済みラベル生成
  - `about.py`: `collect_backend_lines()` — `/about` 用に Backend API / CA Worker (`/version`)、Dashboard (`storage.get_dashboard_info()` で `bot_state` の `_id = "dashboard"`)、Lavalink (`fetch_info()` でバージョン) のバージョンを並列取得する。取得失敗・未設定は `Unknown`、フィールドは 1024 文字で切り詰め、`python -m mogutune.about` で自己チェックできる
- **テレメトリ (ダッシュボード向け)**: `mogutune/telemetry.py` が `command_logs` / `internal_errors` / `bot_status` / `guilds` / `quiz_history` / `quiz_questions` への記録を集約する。すべて失敗しても本処理を止めない。保存する値 (コマンドオプション・クエリ・曲メタデータ・ギルド/チャンネル名等) は**ユーザー由来の生テキストで HTML エスケープせずに保存する**。描画時のエスケープは Dashboard (React の出力エンコード) が担う契約のため、Dashboard 側でこれらの値を HTML として描画しないこと (`dangerouslySetInnerHTML` の使用禁止)。`on_ready` で `ensure_indexes()`（TTL: command_logs 90日, internal_errors 180日）と `sync_guilds()` を実行し、30秒間隔の `report_bot_status` タスクが `QuizSession.status_snapshot()` と Lavalink ノード状態を `bot_status` へ書き込む。コマンドの成否は `client.py` の `on_application_command_completion` / `on_application_command_error` から記録し、`on_guild_join` / `on_guild_remove` で `guilds` を同期する。クイズ終了時は `session.py` が `quiz_history`（`quiz_id` と正規化した `playlist` 情報を含む）と `quiz_questions`（1問ごとの出題楽曲スナップショット・結果 correct/skipped/timed_out/playback_error/unfinished・正解者・誤答試行・参加者）を記録する。`quiz_questions` の楽曲キーは ISRC → YouTube 動画ID → URI の優先順、アーティストは `author` をそのまま記録する
- **メンテナンスモード**: `mogutune/maintenance.py` が `bot_state` (`_id = "maintenance"`) を読み書きする。`prepare_play` の冒頭で `fetch_state()` を確認し、有効なら `cmd.start.maintenance_mode` (またはダッシュボードで設定した任意メッセージ) を返して開始しない。ダッシュボードの `PUT /api/maintenance` と Bot の `/maintenance` コマンド (オーナー専用, `dev.py`) の両方から切り替えられる
- **管理ダッシュボード**: 別リポジトリ ([MoguTune-Dashboard](https://github.com/Ezolys/MoguTune-Dashboard)) で管理する。Bot が書き込むテレメトリ用コレクションを読み、`bot_state` のメンテナンス状態と自身のバージョン (`_id = "dashboard"`、`/about` 用) のみ書き込む

## 多言語

- ロケールファイル: **`mogutune-core` パッケージ内** (`mogutune_core/locales/{ja,en_GB}.json`、`importlib.resources` で読み込み)。単一ソース化のため bot リポジトリには置かない
- `pycord-localizer` (`consider_user_locale=True`) でユーザー設定を反映
- 存在しないロケールのリクエストは `en_GB` にフォールバック
- ja/en_GB 間のキー差分は core サブモジュールの `tests/test_locales.py` (pytest) で検出する。キーのリネームは禁止 (追加のみ許可)
- メンテナンス関連のキー (`cmd.start.maintenance_mode` / `cmd.maintenance.*` と `commands.maintenance`) は core 側に追加済み

## デバッグモード

環境変数 `DEBUG=true` で以下が有効化:
- `client.debug_guilds` にハードコードされたギルドID (`client.py:72`) が設定され、コマンド同期が高速化。テスト用ギルドを追加する場合はこのリストを編集する。

`DEBUG_GUILD_ID` / `DEBUG_TEXT_CHANNEL_ID` が設定されていれば `on_ready` で `DebugLogger` が初期化され、内部エラー発生時に UUID7 ベースのエラーコードとトレースバックを Debug チャンネルに投稿する（DEBUG 変数とは独立）。

## デプロイ

`compose.yml` で `bot` + `lavalink` の2サービス（Bot 側は `./` を `/code/logs` にマウント、Lavalink 側は `./sfx` を `/opt/Lavalink/sfx` に `:ro` でマウント）。Bot イメージは `Dockerfile` で COPY 命令は指定ファイルのみ（全ファイルをコピーしない）。`core/` サブモジュールは editable インストールのため `/code/core` へコピーするので、**ビルド前に `git submodule update --init` が必須**。ビルドコンテキストは `.dockerignore` で `.venv` / `__pycache__` / `.git` などを除外する。Lavalink は `Dockerfile.lavalink` + `application.yml` の設定を使い、`lavasrc-plugin` と `youtube-plugin` が必須。`lavasrc-plugin` は Spotify API に `Accept-Language: ja` を送る MoguTune フォーク (`Ezolys/LavaSrc`) を JitPack から取得し、`youtube-plugin` もプレイリスト日本語化用の MoguTune フォーク (`Ezolys/youtube-source`) を使う。環境変数はすべて `.env.example` に定義。Bot と Lavalink を別サーバーで動かす場合は `compose.bot.yml`（Bot のみ。`LAVALINK_HOST` は `${LAVALINK_HOST:?error}` で必須）と `compose.lavalink.yml`（Lavalink のみ。`./sfx` マウントはこちら側）を使い、それぞれ `docker compose -f compose.bot.yml up -d --build` / `docker compose -f compose.lavalink.yml up -d --build` で起動する。`lavalink-plugins` ボリュームは各 compose ファイルで top-level `volumes` に宣言する（未宣言だと Compose v5 以降で `invalid compose project` になる）。ダッシュボードは [MoguTune-Dashboard](https://github.com/Ezolys/MoguTune-Dashboard) の `compose.yml` で起動する。cloudflared は同じホストで `http://localhost:8787` へルーティングし、Cloudflare Access の JWT をオリジン側でも検証する。

Windows デスクトップ向けには `start.bat` + `tools/launch.py` のポータブルランチャーがある。uv / Python 3.13 / Lavalink / 必要なら Temurin JRE 17 を `runtime/` に取得し、既定で JSON モード (MongoDB不要) で起動する。既存の `.env` に `DB_URI` があり `STORAGE_BACKEND` が未設定なら mongo モード。`runtime/` は再取得可能、`data/mogutune.json` はバックアップ対象。

## コミット

- コミットメッセージには `docs:` / `feat:` / `fix:` / `refactor:` / `chore:` などの接頭語を付ける（例: `docs: README から ready_threshold の記述を削除`）

## コードスタイル

- **インデント**: タブ（スペース禁止）
- **行長**: 140文字
- **ruff**: `select = ["ALL"]`、`pyproject.toml` で多くのルールを ignore（D1系 docstring ルール, COM812 末尾カンマ, BLE001, ERA001, SIM105 等）
- **リント unfixable**: F401（未使用 import）, F841（未使用変数）は自動修正しない
- McCabe 複雑度: 最大30 / pylint max-branches: 最大30
- pylint max-args: 最大6
