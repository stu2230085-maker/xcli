# xcli

公式API不要・ブラウザCookie認証（`auth_token`, `ct0`）でX（旧Twitter）の投稿・下書き・エンゲージメント計測を安全に管理でき、**Web版 Gemini 等から単一プロセス（OAuth 2.1 + Streamable HTTP）で MCP 接続できる** Windows / PowerShell 対応CLIツールです。

- コア設計書: [docs/architecture.md](docs/architecture.md)
- Web版 Gemini MCP / OAuth 2.1 統合設計書: [docs/mcp_architecture.md](docs/mcp_architecture.md)
- セキュリティ設計・緊急失効手順: [SECURITY.md](SECURITY.md)
- **AIエージェントへの導入委譲ガイド**: [FOR_AI.md](FOR_AI.md)（Claude Code / Antigravity 等にそのまま読ませてセットアップを任せられます）

---

## 主な特徴

- **CLI完結の安全なブラウザCookie回収（App-Bound Encryption回避）**
  - 専用プロファイル（`~/.xcli/browser-profile`）でWindows標準の **Microsoft Edge / Google Chrome** を起動し、ローカルCDP経由でログイン完了時に `auth_token` / `ct0` / `twid` / `User-Agent` を自動回収します（Playwrightの巨大なブラウザDL不要）。
  - SSH環境等向けに、PowerShellの履歴ファイル（`ConsoleHost_history.txt`）へトークンを残さない対話マスク入力モード（`xcli auth login --manual`）も備えています。
- **Git誤コミットの構造的防止 & OS暗号化保存**
  - 取得したCookieはリポジトリ内には一切置かず、**Windows 資格情報マネージャー（`keyring`）** に暗号化保存します。
- **アカウントロック・BAN対策（Jitter & SQLite永続サーキットブレーカー）**
  - コマンド実行を跨いで最終通信時刻をSQLiteに記録し、読取・書込ごとにランダム待機（ジッター）を自動挿入します。
  - `401` / `403` / `429` 検知時はサーキットブレーカーが即座に作動し、安全確認（`xcli auth unlock` または再ログイン）まで後続リクエストを自動遮断します。
- **Web版 Gemini 対応・単一プロセス MCP + OAuth 2.1 サーバー (`xcli mcp`)**
  - Node.js や `supergateway` 不要の **1プロセス統合**。30日アクセストークン・非ローテーションRefresh・信頼ホスト限定ワンクリック承認Cookieに対応。
  - プロンプトインジェクション対策として、既定の **`--draft-only` モード**ではAIからの投稿要求を自動的にローカルSQLite下書き止まりに隔離し、緊急全失効コマンド（`xcli mcp revoke`）も備えています。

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

---

## 基本コマンドの使い方

### 1. 認証管理 (`auth`)

```powershell
# Windows標準の Edge / Chrome を起動してログイン完了後にCookieを自動回収（推奨）
xcli auth login

# SSH / ヘッドレス環境向けの手動マスク入力
xcli auth login --manual

# セッションとサーキットブレーカーの状態確認（--verify でAPI疎通テスト）
xcli auth status --verify

# 403等でサーキットブレーカーが遮断状態になった後の手動解除
xcli auth unlock
```

### 2. 投稿・削除・一覧・エンゲージメント確認 (`post`, `del`, `list`, `stats`)

```powershell
xcli post "PowerShellから投稿テスト" --dry-run
xcli post "PowerShellから投稿テスト"
xcli post --file .\post.txt --media .\image.png --reply-to 1899999999999999999

# 投稿一覧（TTL 5分以内はSQLiteキャッシュから通信ゼロで高速表示）
xcli list --limit 10
xcli list --refresh
xcli list --user elonmusk --limit 10
xcli bookmarks --limit 10
xcli list --json | ConvertFrom-Json

# エンゲージメント確認（インプレッション・いいね等と前回計測時からの +増分 を表示）
xcli stats 1899999999999999999
xcli stats --recent 5

# 投稿削除
xcli del 1899999999999999999
```

### 3. ローカル下書き管理 (`draft`)

```powershell
xcli draft add "後で推敲して出すネタ" --note "開発ログ"
xcli draft list
xcli draft edit 1         # Windowsでは既定で notepad.exe または $env:EDITOR が起動
xcli draft publish 1      # 本番投稿へ昇格し post_id を記録
```

---

## Web版 Gemini と MCP 接続する (`xcli mcp`)

AIエージェントにセットアップを丸投げする場合は **[FOR_AI.md](FOR_AI.md)** を参照させてください。

```powershell
# 初回秘密鍵生成 (~/.xcli/mcp/owner_code 等を 0600 で作成) と全フロー自己診断
xcli mcp init
xcli mcp test
```

### A. 30秒でお試し接続（アカウント登録・追加ソフト不要）

Windows 10/11 標準の `OpenSSH` (`ssh.exe`) だけで一時HTTPSトンネルを自動確立します。

```powershell
xcli mcp serve --expose ssh
```

表示された `https://<random>.lhr.life/mcp` を Web版 Gemini のカスタムアプリURLに登録し、初回のみ `~/.xcli/mcp/owner_code` の文字列で承認してください（既定は安全な `draft-only` モードで起動します）。

### B. 常用セットアップ（Tailscale Funnel 固定URL + Windows 非表示常駐）

PCを再起動しても Gemini の連携が切れずにずっと使える推奨構成です。

```powershell
# 1. Tailscale Funnel で 8020 番ポートをバックグラウンドHTTPS公開
tailscale funnel --bg 8020

# 2. Windows タスクスケジューラへ非表示常駐登録 (wscript.exe + run-hidden.vbs)
powershell -ExecutionPolicy Bypass -File .\windows\install-task.ps1 -PublicUrl https://<マシン名>.<tailnet>.ts.net -Mode draft-only

# 状態確認 / 緊急全トークン即時失効
xcli mcp status
xcli mcp revoke
```

権限モードの切り替え（フォアグラウンド実行または `install-task.ps1 -Mode ...`）:
- `--draft-only`（**既定・推奨**）: 閲覧・分析・下書き編集を許可。AIからの投稿要求はすべてローカル下書きに自動保存され、誤投稿やプロンプトインジェクションによるスパム発信を構造的に防ぎます。
- `--read-only`: 閲覧・分析のみ許可（下書き追加・変更も不可）。
- `--mode full`: AIからの直接本番投稿を許可（削除ツールはさらに `--allow-delete` 指定時のみ解禁）。

---

## ライセンス・謝辞

- [MIT License](LICENSE) (`Copyright (c) 2026 stu2230085-maker`)
- OAuth 2.1 プロキシ・HTTP/1.1 フレーミング・Windows 非表示常駐の設計および一部実装は [`kuraneko1/gemini-desktop-commander-mcp`](https://github.com/kuraneko1/gemini-desktop-commander-mcp) (MIT License) を参考にしています（詳細は [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
