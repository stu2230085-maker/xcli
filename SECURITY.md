# Security Policy & Architecture (`SECURITY.md`)

`xcli` は個人の X（旧Twitter）アカウントのセッション Cookie および Web版 Gemini 等の外部 AI クライアントからの MCP 接続を取り扱うため、多層防御（Defense in Depth）を前提に設計されています。

---

## 1. 保護されている範囲と防御機構

### 1.1 X 認証情報（`auth_token` / `ct0`）の保護

| 脅威 | 実装されている防御 |
| :--- | :--- |
| **Git への誤コミット** | 設定・DB・Cookie・MCP秘密鍵はすべてリポジトリ外の `~/.xcli/`（Windows: `%USERPROFILE%\.xcli\`）および OS Vault に分離。さらに `.gitignore` でも二重遮断 |
| **平文ファイルからの窃取** | デフォルトで **Windows 資格情報マネージャー（`keyring`）** に暗号化格納。非GUI環境（SSH等）のファイルフォールバック時も `0600` パーミッションを強制 |
| **PowerShell 履歴（`PSReadLine`）漏洩** | CLI引数でのトークン受け渡しを廃止し、`xcli auth login --manual` ではマスク対話プロンプトのみを使用 |
| **アカウントロック・凍結の連鎖** | SQLite 永続化サーキットブレーカー（[`SafetyGuard`](src/xcli/core/safety.py)）により、プロセスを跨いだランダムジッター待機を強制し、`401` / `403` / `429` 検知時は即座に後続通信を遮断 |

### 1.2 Web版 Gemini 向け MCP + OAuth 2.1 サーバー（`xcli mcp`）の保護

| 脅威 | 実装されている防御 |
| :--- | :--- |
| **ローカルサーバーの直接露出** | 既定バインドは `127.0.0.1:8020` 固定（非ループバック指定は拒否）。Windows では `SO_EXCLUSIVEADDRUSE` により別プロセスによるポート相乗りも防止 |
| **間接プロンプトインジェクション** | `xcli mcp serve` の既定モードを **`--draft-only`** とし、AI からの投稿リクエスト（`x_create_post`）は X API へ送らず自動的にローカル SQLite 下書きへ隔離。削除ツール（`x_delete_post`）は `--mode full --allow-delete` 明示指定時のみ解禁 |
| **不正 DCR クライアントのワンクリック承認** | ワンクリック承認 Cookie（`xcli_mcp_owner`, HMAC-SHA256, `HttpOnly; Secure; SameSite=Lax`）は、`redirect_uri` ホストが `trusted_redirect_hosts`（既定: `oauth-redirect.googleusercontent.com`, `gemini.google.com`）に**完全一致**する場合のみ有効。それ以外は警告バナー表示＋毎回 `owner_code` 入力必須 |
| **承認画面の CSRF / Clickjacking** | Cookie SHA-256・`client_id`・`redirect_uri` に紐付く15分有効の署名付き CSRF トークン必須、`X-Frame-Options: DENY`、`frame-ancestors 'none'` CSP を適用 |
| **認可コード横取り・タイミング攻撃** | 全クライアントに **PKCE (`S256`) を必須化**（`plain` 拒否、`client_credentials` 不許可）、認可コードは10分・単回使用。全秘密値比較は UTF-8 バイト化＋ `hmac.compare_digest` 定数時間比較 |
| **総当たり・HTTP Smuggling / Keep-Alive Desync** | `owner_code` 失敗回数制限（5分5回で `429`）、DCR 登録レート制限、`Transfer-Encoding` / `Content-Length` 厳格検証、エラー応答前の未読リクエストボディ一元ドレイン＋Lingering Close、ログ内トークン自動マスク |

---

## 2. 緊急時の全失効手順（トークン・Cookie 漏洩が疑われる場合）

### MCP OAuth トークン / 承認 Cookie の緊急全失効

稼働中の `xcli mcp serve`（またはタスクスケジューラ常駐プロセス）を停止・再起動することなく、以下の1コマンドで**即座（0秒）に全アクセストークン・リフレッシュトークン・ワンクリック承認 Cookie を無効化**できます。

```powershell
# 全トークン破棄 + cookie_secret / master_bearer ローテーション
xcli mcp revoke --yes

# 登録済みDCRクライアント削除と owner_code パスワード自体の再生成も行う場合
xcli mcp revoke --all --rotate-owner-code --yes
```

### X セッション Cookie の無効化

1. ローカルに保存した X Cookie を削除します:
   ```powershell
   xcli auth logout --yes
   ```
2. ブラウザ上の X（`https://x.com/settings/security_and_account_access` →「アプリとセッション」）から該当セッションをログアウトさせてサーバー側の `auth_token` を失効させてください。

---

## 3. 利用上の注意事項・免責

- 本ツールは個人アカウントの自己管理・効率化を目的としています。X の利用規約および過度な自動化・スクレイピングに関する制限を遵守し、自己責任で運用してください。
- セキュリティ上の問題を発見された場合は、公開 Issue に生のトークンや再現用認証情報を含めないよう注意のうえ、リポジトリの Issue または Pull Request にてご報告ください。
