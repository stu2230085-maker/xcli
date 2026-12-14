# xcli

公式API不要・ブラウザCookie認証（`auth_token`, `ct0`）でX（旧Twitter）の投稿・下書き・エンゲージメント計測を安全に管理するWindows / PowerShell対応CLIツールです。

詳細なアーキテクチャ設計・DBスキーマ・シーケンス図は [docs/architecture.md](docs/architecture.md) を参照してください。

---

## 主な特徴

- **CLI完結の安全なブラウザCookie回収（App-Bound Encryption回避）**
  - 既存のChrome保存ファイル直読みではなく、専用プロファイル（`~/.xcli/browser-profile`）でWindows標準の **Microsoft Edge / Google Chrome** を起動し、ローカルCDP経由でログイン完了時に `auth_token` / `ct0` / `twid` / `User-Agent` を自動回収します（Playwrightの巨大なブラウザDL不要）。
  - SSH環境等向けに、PowerShellの履歴ファイル（`ConsoleHost_history.txt`）へトークンを残さない対話マスク入力モード（`xcli auth login --manual`）も備えています。
- **Git誤コミットの構造的防止 & OS暗号化保存**
  - 取得したCookieはリポジトリ内には一切置かず、**Windows 資格情報マネージャー（`keyring`）** に暗号化保存します（非GUI環境のみ `~/.xcli/credentials.json` に `0600` 制限でフォールバック）。
- **アカウントロック・BAN対策（Jitter & SQLite永続サーキットブレーカー）**
  - コマンド実行を跨いで最終通信時刻をSQLiteに記録し、読取・書込ごとにランダム待機（ジッター）を自動挿入します。
  - `401`（セッション切れ）・`403`（ロック/Botチャレンジ検知）・`429`（レート制限）を検知した瞬間にサーキットブレーカーを作動させ、安全確認（`xcli auth unlock` または再ログイン）が完了するまで後続リクエストを即座に遮断します。
- **差し替え可能な通信バックエンド層（`XClientProtocol`）**
  - デフォルトの軽量TLS偽装クライアント **`curl_gql`**（`curl_cffi` + `XClientTransaction` + Webバンドルからの `queryId` 自動更新）に加え、設定1行で **`twikit`**（`twifork`）や **`playwright`** バックエンドへ切り替え可能です。
- **ローカル下書き管理 & TTLキャッシュ・時系列エンゲージメント差分**
  - SQLite（`~/.xcli/xcli.db`）により、`xcli list` のTTLキャッシュ高速表示、`xcli stats` での前回確認時からの伸び（`+Likes`, `+Impressions`）表示、完全オフラインの `xcli draft` ワークフローを提供します。

---

## セットアップ（Windows PowerShell / macOS / Linux）

前提: Python 3.12 以上および [`uv`](https://docs.astral.sh/uv/)

```powershell
# リポジトリルートでグローバルCLIツールとしてインストール
uv tool install .

# 動作確認
xcli --version
xcli --help
```

開発用（テスト・Linter込み）セットアップ:

```powershell
uv sync --extra dev
uv run pytest
```

オプショナルバックエンドを追加する場合:

```powershell
# twikit互換フォーク (twifork) を使う場合
uv sync --extra twikit

# Playwright フォールバックを使う場合
uv sync --extra browser
uv run playwright install chromium
```

---

## 使い方

### 1. 認証管理 (`auth`)

```powershell
# Windows標準の Edge / Chrome を起動してログイン完了後にCookieを自動回収（推奨）
xcli auth login

# SSH / ヘッドレス環境向けの手動マスク入力（Cookieヘッダ一括貼り付け・JSON・個別入力に対応）
xcli auth login --manual

# セッションとサーキットブレーカーの状態確認（--verify でAPI疎通テスト）
xcli auth status
xcli auth status --verify

# 403等でサーキットブレーカーが TRIPPED_LOCK になった後の手動解除
xcli auth unlock
```

### 2. 投稿・削除・一覧・エンゲージメント確認 (`post`, `del`, `list`, `stats`)

```powershell
# 投稿作成（--dry-run で送信前プレビュー）
xcli post "PowerShellから投稿テスト" --dry-run
xcli post "PowerShellから投稿テスト"

# ファイルからの本文読込・画像添付・リプライ
xcli post --file .\post.txt --media .\image.png --reply-to 1899999999999999999

# 投稿一覧（TTL 5分以内はSQLiteキャッシュから通信ゼロで表示、--refresh で最新取得）
xcli list --limit 10
xcli list --refresh

# PowerShellパイプ連携用のJSON出力
xcli list --json | ConvertFrom-Json

# エンゲージメント確認（インプレッション・いいね等と前回計測時からの +増分 を表示）
xcli stats 1899999999999999999
xcli stats --recent 5

# 投稿削除
xcli del 1899999999999999999
```

### 3. ローカル下書き管理 (`draft`)

```powershell
# オフラインで下書き追加
xcli draft add "後で推敲して出すネタ" --note "開発ログ"

# 下書き一覧・エディタ編集（Windowsでは既定で notepad.exe または $env:EDITOR が起動）
xcli draft list
xcli draft edit 1

# 下書きを本番投稿へ昇格（投稿完了後に post_id が紐付け記録される）
xcli draft publish 1
```

---

## 設定ファイル (`~/.xcli/config.toml`)

初回起動時に `%USERPROFILE%\.xcli\config.toml`（Linux/macOSでは `~/.xcli/config.toml`）が自動生成されます。機密情報は含まれません。

```toml
[client]
backend = "curl_gql"      # "curl_gql" | "twikit" | "playwright"
impersonate = "chrome"
timeout_sec = 20.0

[auth]
default_provider = "cdp"  # "cdp" | "playwright" | "manual"
storage_backend = "auto"  # "auto" (keyring優先) | "keyring" | "file"
preferred_browser = "auto"

[safety]
enabled = true
read_jitter_min_sec = 1.2
read_jitter_max_sec = 3.5
write_jitter_min_sec = 3.0
write_jitter_max_sec = 7.5
default_cooldown_minutes = 15

[cache]
list_ttl_sec = 300
```
