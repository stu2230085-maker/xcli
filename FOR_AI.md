# FOR_AI.md — AI エージェント向け `xcli` / Web版 Gemini MCP 導入手順

このドキュメントは、Claude Code / Antigravity / Cursor 等の AI エージェントが、ユーザーの指示を受けて対象マシンに `xcli` および Web版 Gemini 向け MCP サーバー（`xcli mcp`）を導入する際の手順と厳守事項です。**ユーザーの明示的な指示がある場合のみ実行してください。**

---

## ハードルール（絶対厳守）

1. **秘密情報を一切出力・記録しない。**
   - `~/.xcli/mcp/` 配下の `owner_code`、`master_bearer`、`cookie_secret`、`oauth_store.json`、および X の認証情報（`auth_token`、`ct0`、`credentials.json`）の**中身を絶対に読み上げたり、チャット・ログ・コミット・メモリに出力したりしない**こと。
   - `xcli mcp init --show-owner-code` は**人間専用**フラグであり、AI エージェントは実行禁止（`xcli mcp init` と `xcli mcp status` のみを使うこと）。存在確認はファイル名とパーミッション（`0600`）の確認までに留める。
2. **X ログイン操作と OAuth 承認ページの `owner_code` 入力はユーザー本人が行う。**
   - `xcli auth login` で開くブラウザログイン、および Web版 Gemini のカスタムアプリ登録時に開く `/oauth/authorize` 承認ページでは、**エージェントはコードを入力せず一時停止し、ユーザーに操作を引き継ぐ**こと。
   - IME化け等でどうしても承認代行（`xcli mcp approve-latest`）を使う場合は、**毎回、実行直前に「承認をホスト側で自動解決してもよいですか？」とユーザーに確認し、明示的な同意を得てから**実行すること（過去の同意を流用しない）。
3. **`xcli mcp serve` を `127.0.0.1` 以外にバインドしない。**
   - `--allow-non-loopback` は使わない。外部公開は必ず HTTPS 終端トンネル（Tailscale Funnel / Cloudflare Tunnel / `localhost.run`）経由のみとする。
4. **権限モード（既定 `--draft-only`）とツール確認バイパスは必ずユーザーに確認する。**
   - `xcli mcp serve` の既定は安全な **`draft-only`**（Gemini からの投稿要求をローカルSQLite下書きに自動隔離し、本番投稿や削除を遮断するモード）である。`--mode full` や `--allow-delete` に変更する場合は、必ずユーザーへリスクを説明し明示的な指示を得ること。
   - Web版 Gemini 側の設定で「ツールの呼び出し確認をバイパス（常に許可）」にするかどうかも、必ずユーザーへ確認してから案内すること。
5. **稼働中の無関係なサービスを勝手に止めない。**
   - 既定ポート（`8020`）が `xcli` 以外のプロセスに使用されている場合は勝手に kill せず、ポートを変更（`--port`）するかユーザーに確認する。
6. **環境固有値（公開ホスト名やユーザー名）をリポジトリ内のファイルに書き戻さない。**

---

## 導入手順

`xcli mcp` は **OAuth 2.1 認可サーバーと MCP Streamable HTTP サーバーが単一の Python プロセスに統合**されているため、Node.js や `supergateway` の導入は不要です。

### ステップ 1: `xcli` のインストールと X 認証の確認

1. Python 3.12+ と `uv` が導入済みであることを確認し、リポジトリルートで以下を実行する:
   ```powershell
   uv tool install .
   xcli --version
   ```
2. X アカウントのログイン状態を確認する:
   ```powershell
   xcli auth status
   ```
   未ログインの場合は `xcli auth login`（SSH環境ならユーザー自身による `xcli auth login --manual`）を案内し、ユーザーがブラウザログインを完了するのを待つ。

### ステップ 2: MCP 秘密鍵の初期化と全フロー自己検証

```powershell
xcli mcp init
xcli mcp test
```
- `xcli mcp init` で `~/.xcli/mcp/` に秘密鍵が自動生成される（中身は `cat` / `Get-Content` しないこと）。
- `xcli mcp test` で `ALL PASS` が表示され、DCR・PKCE(S256)・ワンクリックCookie・HTTP/1.1 Keep-Alive未読ボディドレイン・Chunked MCP JSON-RPC がすべて正常に動作することを確認する。

### ステップ 3: 公開方式の選択（ユーザーにどちらにするか確認する）

Web版 Gemini は Google のクラウドサーバーから接続してくるため、**ポートルート（`https://<ホスト名>/mcp`）で到達できる HTTPS 公開 URL** が必要です（`https://<ホスト>/subpath/mcp` のようなサブパス配下では RFC 9728 の `/.well-known/oauth-protected-resource` 発見が失敗します）。

#### パターン A: 30秒でお試し（アカウント登録・追加ソフト不要）
Windows 10/11 標準の `OpenSSH`（`ssh.exe`）を使って一時トンネルで起動する:
```powershell
xcli mcp serve --expose ssh
```
起動パネルに表示される `https://<ランダム>.lhr.life/mcp` を確認する（※起動ごとにURLが変わるため一時検証向け）。

#### パターン B: 常用・固定URL + Windows バックグラウンド常駐（推奨）
Tailscale Funnel（無料枠可）を使い、PC再起動後も Gemini の接続が維持される構成にする:

1. Tailscale のフルホスト名（`<マシン名>.<tailnet>.ts.net`）を確認し、ポート `8020` を Funnel 公開する:
   ```powershell
   tailscale status --self --json
   tailscale funnel --bg 8020
   tailscale funnel status
   ```
2. Windows タスクスケジューラへ非表示常駐タスク（`wscript.exe` + `run-hidden.vbs` 経由、コンソール窓なし）として登録・起動する:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\windows\install-task.ps1 -PublicUrl https://<マシン名>.<tailnet>.ts.net -Mode draft-only
   ```
3. 疎通を確認する:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:8020/healthz
   Invoke-RestMethod https://<マシン名>.<tailnet>.ts.net/.well-known/oauth-protected-resource
   ```

### ステップ 4: Web版 Gemini への登録（ユーザーと一緒に進める）

1. Web版 Gemini → **設定** → **パーソナル インテリジェンス / アプリ連携** → **カスタムアプリを作成** を開く。
2. サーバー URL に `https://<公開ホスト>/mcp` を入力して「接続」を押す。
3. **承認ページが開いたらエージェントは停止する。**
   - ユーザーにローカルの `~/.xcli/mcp/owner_code` ファイルを開いて `owner_code` を貼り付け、「承認する」を押してもらう（ハードルール 1 & 2）。
   - 初回承認に成功するとブラウザに30日有効の署名付き Cookie が保存され、次回以降（信頼済み Google リダイレクト先のみ）はワンクリックで承認できる。
4. アプリ名を付けて保存し、連携一覧で「接続済み」とツール群が表示されることを確認する。
5. チャット欄で **`@登録したアプリ名` とメンション**を付けて「認証ステータスと下書き一覧を確認して」と送信し、ツール応答が返ることを確認して完了とする（※メンションを付けないと Gemini はカスタム MCP ツールを呼び出さない仕様）。

---

## 承認の自動解決と転記事故の防止（要・毎回ユーザー同意）

承認画面でユーザーのコード入力が IME 等で弾かれる場合の予備手段です。

1. **必ずユーザーに「承認をホスト側で自動解決してもよいですか？」と確認し、同意を得る。**
2. ホスト上で `xcli mcp approve-latest` を実行する。
   - Google OAuth のリダイレクト URL は `state` だけで約1,000文字以上の高エントロピー文字列を持つため、チャットテキストとして URL をそのまま転記すると文字化けし Google 側で `KeymasterException` になる。
   - `xcli mcp approve-latest` は長大な URL を直接出力せず、192bit ランダムトークン付きの**ワンショット短縮リダイレクト URL（初回302応答または180秒で自動終了）**を起動するので、その短縮 URL をブラウザで開くこと。
   - Google 側のセッションは「接続」押下から十数分で `Session token is expired` になるため、間を空けずに実行すること。

---

## トラブルシューティング・緊急対応

| 症状 | 確認・対処 |
| :--- | :--- |
| Gemini がサーバーを発見できない | URL がポートルート（`https://<host>/mcp`）になっているか、`https://<host>/.well-known/oauth-protected-resource` が JSON を返すか確認 |
| `HEAD /mcp 401` がログに出る | Gemini の正常な OAuth 発見プローブなので無害 |
| Gemini で投稿を頼んだら下書きに入った | 既定の `--draft-only` 保護モードの正常動作。公開は人間が PowerShell で `xcli draft publish <ID>` を実行する |
| トークンやURLの漏洩が疑われる | 即座に `xcli mcp revoke --yes`（必要に応じて `--all --rotate-owner-code`）を実行する。サーバー再起動を待たずに全トークンと承認 Cookie が即時失効する |
