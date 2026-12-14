# `xcli` アーキテクチャ設計書

対象リポジトリ: [README.md](file:///home/antigravity/stu2230085-maker/xcli/README.md) (`stu2230085-maker/xcli`)

---

## 1. 技術選定・ライブラリの最終提案

### 1.1 言語比較と結論：**Python 3.12+（パッケージ管理: `uv`）**

Windows CLI としての配布性だけを見れば Go や Rust のシングルバイナリに優位性がありますが、**2026年現在のX内部API（GraphQL）を取り巻くエコシステム**を踏まえると、**Python 3.12+ × `uv`** が最適解となります。

| 評価軸 | **Python 3.12+ (`uv`)【推奨】** | TypeScript (Node.js / Bun) | Go / Rust |
| :--- | :--- | :--- | :--- |
| **X内部API追従性** | **◎ 最強**。`x-client-transaction-id` 生成器や `twikit` 系派生フォーク、`twscrape` の知見がPythonに集中 | ○ `XClientTransactionJS` 等はあるがクライアント実装が分散 | △ 仕様変更（年10回以上の `queryId` / `features` 変更）を全て自力追従する必要あり |
| **TLSフィンガープリント偽装** | **◎ `curl_cffi`**（Chrome同等のJA3/JA4・HTTP/2フレームをCバインディングで完全再現） | △ `got-scraping` 等はあるがバイナリ依存がやや不安定 | ○ `utls` / `rquest` があるがGraphQL層を自作する必要あり |
| **Windows CLI体験** | **◎ `uv tool install`** で独立仮想環境＋`xcli.exe` ラッパーが `%USERPROFILE%\.local\bin` に自動配置 | ○ `npm i -g` で動作 | ◎ 単一 `.exe` 配布が可能 |
| **CDP / Playwright連携** | **◎** 標準 `websockets` で軽量CDP接続も、`playwright` 導入も容易 | ◎ 親和性高い | ○ `chromedp` 利用可能 |

> [!TIP]
> **PowerShellでの起動速度対策（遅延インポート）**
> Python製CLIの弱点である起動遅延（数百ms〜1s）を防ぐため、`cli/` 層では `typer` と `rich` のみを読み込み、`curl_cffi`・`twikit`・`playwright` などの重い通信ライブラリは**実際に通信が発生するコマンド実行時にFactory内で遅延インポート（Lazy Import）**します。これにより `xcli --help` や `xcli draft list`（ローカルDB参照のみ）は **100ms前後** で高速応答します。

---

### 1.2 採用ライブラリ一覧

| カテゴリ | 採用ライブラリ | 選定理由 |
| :--- | :--- | :--- |
| **パッケージ/実行管理** | `uv` + `hatchling` | Windows PowerShell上で `uv tool install .` によりグローバルコマンド `xcli` として即座に利用可能 |
| **CLI / UI表示** | `typer` + `rich` | サブコマンド定義が簡潔。PowerShell / Windows Terminal上でのテーブル描画・スピナー・色分け出力に優れる |
| **データ検証 / 設定** | `pydantic` v2 + `tomli_w` (読込は標準 `tomllib`) | APIレスポンスの型安全な正規化と `~/.xcli/config.toml` のバリデーション |
| **認証情報保護** | **`keyring`** (Windows資格情報マネージャー) | Cookie（`auth_token`, `ct0`）を平文ファイルで置かず、OS標準の暗号化Vault（Windows Credential Manager）に格納 |
| **ブラウザ認証 (CDP)** | `websockets` + 標準 `subprocess` | **Playwrightの300MBブラウザDL不要**。Windows標準のEdge/Chromeを起動しCDP経由でCookieとUser-Agentを回収 |
| **通信バックエンド①** | `curl_cffi` + `XClientTransaction` | ChromeのTLS/HTTP2フィンガープリント偽装＋2026年必須の `x-client-transaction-id` ヘッダ生成による軽量・本命クライアント |
| **通信バックエンド②** | `twikit`（2026年対応フォーク `twifork` 等） | コミュニティのGraphQLパッチをそのまま利用できるアダプタ層 |
| **通信バックエンド③** | `playwright` *(Optional extra: `xcli[browser]`)* | GraphQL署名仕様が突発変更された際の緊急フォールバック（実ブラウザコンテキスト通信）およびヘッドレス環境向けログイン用 |
| **ローカルDB** | 標準 `sqlite3`（WALモード） | WindowsでのC拡張ビルドトラブルがゼロ。軽量ラッパー＋生SQLで高速かつマイグレーション管理が容易 |

---

## 2. ディレクトリ構成とモジュール責務

### 2.1 リポジトリ構成 vs ローカルデータ領域の完全分離

認証情報のGit誤コミットを**構造的に不可能**にするため、リポジトリ内には設定テンプレートすら置かず、すべての状態データを `%USERPROFILE%\.xcli\`（環境変数 `XCLI_HOME` で変更可）と **Windows 資格情報マネージャー** に分離します。さらに多層防御として `.gitignore` にも `*.cookies*`, `*.session*`, `*.db`, `.xcli/` を登録します。

```text
stu2230085-maker/xcli/                  # 【Git管理対象リポジトリ】
├── pyproject.toml                      # uv / hatchling 設定、[project.scripts] xcli = "xcli.main:run"
├── README.md
├── .gitignore                          # 万が一のローカル出力ファイルも遮断
├── src/
│   └── xcli/
│       ├── __init__.py
│       ├── main.py                     # エントリポイント（Windows UTF-8設定・グローバル例外ハンドラ）
│       ├── cli/                        # 【Presentation層】コマンド定義・入出力整形（通信ロジックを持たない）
│       │   ├── app.py                  # Typer ルートアプリ構築
│       │   ├── auth_cmd.py             # `xcli auth login / status / logout / unlock`
│       │   ├── post_cmd.py             # `xcli post`, `xcli del`, `xcli list`, `xcli stats`
│       │   └── draft_cmd.py            # `xcli draft add / list / edit / publish / rm`
│       ├── core/                       # 【Application / Guard層】ユースケースと安全装置
│       │   ├── config.py               # `~/.xcli/config.toml` の読込・初期生成
│       │   ├── exceptions.py           # 正規化されたドメイン例外階層
│       │   ├── safety.py               # ジッター待機・レート制限・永続サーキットブレーカー
│       │   └── services/
│       │       ├── auth_service.py     # ログイン〜セッション検証オーケストレーション
│       │       ├── post_service.py     # キャッシュ判定（TTL）＋通信バックエンド呼び出し＋DB保存
│       │       └── draft_service.py    # 下書きCRUDと投稿昇格フロー
│       ├── auth/                       # 【Auth基盤層】Cookie取得プロバイダとセキュア保存
│       │   ├── store.py                # `keyring` (Windows Vault) + 暗号化ファイルフォールバック
│       │   ├── browser_finder.py       # Windowsレジストリ / 標準パスから Edge・Chrome 実行ファイルを探索
│       │   ├── cdp_provider.py         # 標準ブラウザ起動 + CDP WebSocket での Cookie & UA 自動回収
│       │   ├── playwright_provider.py  # Optional: Playwright によるログイン回収
│       │   └── manual_provider.py      # SSH等向け対話型マスク入力（PowerShell履歴汚染防止）
│       ├── clients/                    # 【Infrastructure / Backend層】X内部通信の抽象化と実装
│       │   ├── protocol.py             # `XClientProtocol` 抽象インターフェース定義
│       │   ├── guarded.py              # `GuardedXClient`（全バックエンド共通の安全装置Decorator）
│       │   ├── factory.py              # 設定に応じたバックエンド遅延ロード生成
│       │   ├── curl_gql/               # バックエンド①: `curl_cffi` 自前軽量GraphQL実装
│       │   │   ├── client.py           # CreateTweet / DeleteTweet / UserTweets / TweetDetail
│       │   │   ├── endpoints.py        # main.js からの `queryId` / `features` 自動抽出・キャッシュ
│       │   │   └── transaction.py      # `x-client-transaction-id` 生成ラッパー
│       │   ├── twikit_client.py        # バックエンド②: `twikit` / `twifork` アダプタ
│       │   └── playwright_client.py    # バックエンド③: ブラウザコンテキスト実行アダプタ
│       ├── db/                         # 【Persistence層】SQLite管理
│       │   ├── connection.py           # WAL有効化・コネクション管理
│       │   ├── migrations.py           # `PRAGMA user_version` ベースの自動スキーママイグレーション
│       │   └── repositories/
│       │       ├── post_repo.py        # 投稿キャッシュ & エンゲージメント履歴保存
│       │       ├── draft_repo.py       # 下書き管理
│       │       └── guard_repo.py       # サーキットブレーカー状態・リクエスト履歴のプロセス間永続化
│       └── models/                     # 【Domain Models】バックエンド非依存のPydanticモデル
│           ├── auth.py                 # `AuthSession`, `AccountInfo`
│           ├── post.py                 # `Post`, `PostMetrics`, `CreatePostResult`
│           └── draft.py                # `Draft`, `DraftStatus`
└── tests/
    ├── unit/                           # SafetyGuard、パーサー、Repositoryの単体テスト（モック通信）
    └── fixtures/                       # X GraphQL レスポンスJSONサンプル（仕様変更時の回帰テスト用）
```

### 2.2 リポジトリ外データ領域（`%USERPROFILE%\.xcli\`）

```text
C:\Users\<User>\.xcli\                  # パーミッション制限（所有者のみフルコントロール）
├── config.toml                         # 非機密設定（使用バックエンド名、ジッター秒数、キャッシュTTL）
├── xcli.db                             # SQLite DB（下書き、投稿キャッシュ、stats時系列、ブレーカー状態）
├── gql_endpoints.json                  # XのWebバンドルから動的取得した GraphQL queryId / features キャッシュ
└── browser-profile\                    # `xcli auth login` 専用の独立Edge/Chromeプロファイル
```

* **`auth_token` と `ct0` の保存先**: ファイルには書き出さず、`keyring.set_password("xcli", f"{account_id}:cookies", json_payload)` によって **Windows 資格情報マネージャー** にOSレベル暗号化で保存します（Linux SSH環境など `keyring` 非対応環境のみ、`0600` パーミッションの `~/.xcli/credentials.enc` にフォールバック）。

---

## 3. コアモジュールの詳細設計

### 3.1 Windows / PowerShell 特有の設計配慮
1. **文字化け防止**: `main.py` 起動直後に `sys.stdout.reconfigure(encoding="utf-8")` / `sys.stderr.reconfigure(encoding="utf-8")` を適用し、絵文字や日本語を含む投稿をPowerShell 5.1 / 7 の双方で安全に表示・入力できるようにします。
2. **PowerShell履歴（`PSReadLine`）へのトークン漏洩防止**: Windows PowerShellは入力した全コマンド引数を `%APPDATA%\Microsoft\Windows\PowerShell\PSReadLine\ConsoleHost_history.txt` に平文保存します。そのため **`xcli auth login --auth-token xxx` のようなCLI引数でのトークン受け渡しは意図的に実装せず**、`--manual` 時は必ず対話型マスクプロンプト（または標準入力パイプ）から受け取ります。

---

### 3.2 `auth` モジュール詳細設計（CDP vs Playwright 比較と認証フロー）

#### なぜ既存プロファイル直読みやデフォルト起動ではダメなのか？
1. **App-Bound Encryption (Chrome 127+ / Edge)**: ローカルの `Cookies` SQLiteファイルはSYSTEM権限サービスと紐づけて暗号化されており、一般ユーザー権限のCLIからの直接復号は困難かつアンチウイルス誤検知の原因になります。
2. **Chrome 136+ のセキュリティ制限と既存プロセス合流問題**: 普段使っているEdge/Chromeが開いている状態でデフォルトプロファイルのまま `--remote-debugging-port` を付けて起動すると、既存ブラウザの新しいタブが開くだけでデバッグポートは無視されます（さらに最新ChromiumはデフォルトUser Data Dirでの `--remote-debugging-port` を拒否します）。

#### 解決策：**専用 `--user-data-dir` × ローカルエフェメラルポートCDP方式**

| 比較項目 | **① 標準Edge/Chrome + CDP【デフォルト推奨】** | ② Playwright (`xcli[browser]`) | ③ 手動入力 (`--manual`) |
| :--- | :--- | :--- | :--- |
| **追加インストール容量** | **0 MB**（Windows標準搭載の `msedge.exe` または `chrome.exe` を利用） | 約 300〜400 MB（Chromiumバイナリ等） | **0 MB** |
| **Xログイン時のBot検知耐性** | **◎ 非常に高い**（自動化ドライバフラグ `navigator.webdriver` が立たない純粋なブラウザ起動） | △ 標準Playwrightはログイン時にArkose/不審ログイン弾きが起きやすい（回避設定が必要） | **◎ 最高**（普段のブラウザから人間がコピペ） |
| **2FA / パスキー対応** | **◎** ブラウザ画面上でそのまま操作可能（次回以降 `~/.xcli/browser-profile` に状態維持） | ○ 画面操作可能 | ◎ 制限なし |
| **SSH / ヘッドレス環境** | × GUIが必要 | △ Xvfb等が必要 | **◎ 完全対応** |

#### CDPログインのシーケンス

```mermaid
sequenceDiagram
    actor User as ユーザー (PowerShell)
    participant CLI as xcli auth login
    participant Browser as Edge / Chrome (専用Profile)
    participant Vault as Windows 資格情報マネージャー

    User->>CLI: xcli auth login
    CLI->>CLI: 空きローカルポート取得 (127.0.0.1:ephemeral)
    CLI->>Browser: subprocess起動 (--user-data-dir=~/.xcli/browser-profile --remote-debugging-port=PORT https://x.com/i/flow/login)
    CLI->>Browser: HTTP GET /json/version -> WebSocket CDP接続
    Browser-->>User: ログイン画面表示（2FA・パスキー等も通常通り操作）
    loop 1.5秒間隔でポーリング (タイムアウト300秒)
        CLI->>Browser: CDP Storage.getCookies (urls: ["https://x.com"])
        Browser-->>CLI: Cookie一覧返却
    end
    Note over CLI,Browser: auth_token と ct0 と twid の3つが揃った瞬間を検知！
    CLI->>Browser: CDP Browser.getVersion (実User-Agent文字列を取得)
    CLI->>Browser: CDP Browser.close (ブラウザを自動クローズ)
    CLI->>Vault: auth_token, ct0, user_agent を暗号化保存
    CLI->>CLI: 軽量検証リクエスト (Viewer Query) で有効性確認
    CLI-->>User: "ログイン成功: @screen_name (ID: xxxxx)"
```

> [!IMPORTANT]
> **実ブラウザの `User-Agent` 同期**
> CDP回収時に `auth_token` / `ct0` だけでなく、ログインに使ったEdge/Chromeの正確な `User-Agent`（およびバージョン番号）を一緒に保存し、`curl_cffi` の `impersonate="chrome"` とヘッダに引き継ぎます。これによりセッションCookieとTLS/UAフィンガープリントの不一致によるアカウントロックリスクを大幅に下げられます。

---

### 3.3 `db` モジュール詳細設計（SQLite テーブル定義）

CLIツールは**1コマンドごとにプロセスが終了する**ため、メモリ上にサーキットブレーカーや前回リクエスト時刻を持っても機能しません。そのため、投稿キャッシュや下書きだけでなく、**安全装置（サーキットブレーカー状態・最終リクエスト時刻）もSQLiteに永続化**します。

```mermaid
erDiagram
    accounts ||--o{ posts : " caches "
    accounts ||--o{ drafts : " owns "
    accounts ||--|| guard_states : " protected_by "
    posts ||--o{ post_metrics_snapshots : " tracks "
    drafts o|--o| posts : " published_as "

    accounts {
        TEXT account_id PK "twidから抽出した数値ID"
        TEXT screen_name "@handle"
        TEXT display_name "表示名"
        TEXT user_agent "ログイン時のブラウザUA"
        INTEGER is_default "1=アクティブ"
        TEXT verified_at "ISO8601 最終認証確認日時"
    }

    posts {
        TEXT post_id PK "Xのrest_id (Snowflake文字列)"
        TEXT account_id FK
        TEXT content "本文"
        TEXT reply_to_id "返信先post_id (NULL可)"
        TEXT quote_post_id "引用元post_id (NULL可)"
        TEXT media_json "添付メディアURL配列JSON"
        TEXT created_at "投稿日時 (ISO8601)"
        INTEGER is_deleted "論理削除フラグ (del実行時に1)"
        TEXT raw_json "GraphQL生レスポンス (将来の項目追加用)"
        TEXT cached_at "キャッシュ取得日時 (TTL判定用)"
    }

    post_metrics_snapshots {
        INTEGER id PK
        TEXT post_id FK
        INTEGER impression_count "インプレッション数"
        INTEGER like_count "いいね数"
        INTEGER retweet_count "RP数"
        INTEGER reply_count "リプライ数"
        INTEGER quote_count "引用数"
        INTEGER bookmark_count "ブックマーク数"
        TEXT captured_at "計測日時 (前回比の差分表示に使用)"
    }

    drafts {
        INTEGER id PK
        TEXT account_id FK
        TEXT content "下書き本文"
        TEXT reply_to_id "返信先ID (スレッド/返信下書き用)"
        TEXT media_paths_json "ローカル画像パス配列JSON"
        TEXT status "draft | published | failed"
        TEXT published_post_id FK "投稿完了後のpost_id"
        TEXT note "管理用メモ"
        TEXT created_at
        TEXT updated_at
    }

    guard_states {
        TEXT account_id PK
        TEXT circuit_status "CLOSED | COOLDOWN | TRIPPED_AUTH | TRIPPED_LOCK"
        TEXT trip_reason "429 RateLimit / 401 Expired / 403 Code 326 等"
        TEXT cooldown_until "再開可能日時 (ISO8601)"
        TEXT last_request_at "最終API通信日時 (プロセス間ジッター計算用)"
        TEXT last_write_at "最終POST/DEL日時 (書込間隔制限用)"
        INTEGER consecutive_errors "連続エラー回数"
    }
```

#### キャッシュ＆差分計測（`stats`）の動作メリット
* **`xcli list`**: デフォルトでは `posts` テーブルの `cached_at` が **TTL（例: 5分）以内であれば通信ゼロで即座にローカル表示**し、`--refresh` 指定時のみAPIを叩きます。
* **`xcli stats <post_id>`**: `post_metrics_snapshots` に履歴を追記していくため、単なる現在値だけでなく `Likes: 42 (+8 since 3h ago)` のように**前回確認時からの伸び（差分）**をRichテーブルで可視化できます。

---

### 3.4 `clients` モジュールと安全装置（Jitter / Circuit Breaker）設計

#### 全体クラス構造（Protocol + Guard Decorator パターン）

ジッター待機やサーキットブレーカーのロジックを各バックエンド（`twikit` や `curl_cffi`）の中に書いてしまうと、バックエンド差し替え時に安全装置が抜け落ちる危険があります。
そこで、抽象インターフェース `XClientProtocol` を定義し、それをラップする **`GuardedXClient`（Decorator）** が全ての通信の前後をフックする構造にします。

```mermaid
flowchart LR
    Service["PostService / AuthService"] --> Guard["GuardedXClient\n(Jitter + CircuitBreaker)"]
    Guard --> Protocol{"XClientProtocol"}
    Protocol -->|default| CurlGQL["CurlCffiGraphQLClient\n(curl_cffi + 動的queryId)"]
    Protocol -->|config切替| Twikit["TwikitAdapterClient\n(twikit / twifork)"]
    Protocol -->|fallback| PW["PlaywrightClient\n(実ブラウザ実行)"]
    Guard <--> DB[("SQLite\nguard_states")]
```

#### 抽象インターフェース定義（`src/xcli/clients/protocol.py` イメージ）

```python
from typing import Protocol
from pathlib import Path
from xcli.models.auth import AccountInfo
from xcli.models.post import Post, PostMetrics, TimelinePage


class XClientProtocol(Protocol):
    """通信バックエンド差し替え用の統一インターフェース（非同期/同期はCLI向けに同期ファサードで統一）"""

    @property
    def backend_name(self) -> str: ...

    def verify_session(self) -> AccountInfo:
        """現在のCookieで認証状態を検証し、自分のアカウント情報を返す"""
        ...

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        """新規投稿（メディア添付時は内部でアップロード後にCreateTweetを実行）"""
        ...

    def delete_post(self, post_id: str) -> bool:
        """指定IDの投稿を削除"""
        ...

    def get_user_posts(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        """指定ユーザーの投稿一覧（メトリクス含む）を取得"""
        ...

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        """単一投稿の詳細および最新エンゲージメント数値（インプレッション含む）を取得"""
        ...
```

#### バックエンド非依存の例外正規化とサーキットブレーカー動作表

各バックエンド固有のHTTPエラーやGraphQL `errors[].code` は、バックエンド境界で以下のドメイン例外に変換し、`GuardedXClient` が `guard_states` テーブルを即座に更新してプロセスを安全停止させます。

| 検知シグナル (HTTP / GraphQL error code) | 正規化例外 | サーキットブレーカー遷移 (`circuit_status`) | 復帰方法・挙動 |
| :--- | :--- | :--- | :--- |
| **HTTP `401`** または GraphQL `code: 32, 89` | `XAuthExpiredError` | **`TRIPPED_AUTH`**（即時全通信遮断） | 自動リトライ禁止。`xcli auth login` 成功時に自動リセット |
| **HTTP `403`** (`code: 326` ロック / `64` 凍結 / Cloudflare・Arkose検知) | `XAccountLockedError` | **`TRIPPED_LOCK`**（即時全通信遮断） | **最重要保護**。ブラウザでロック解除を確認後、`xcli auth unlock` を明示実行するまで一切のリクエストを拒否 |
| **HTTP `429`** または GraphQL `code: 88` | `XRateLimitError` | **`COOLDOWN`**（時限遮断） | `x-rate-limit-reset` ヘッダ（なければ15分＋ランダム3〜7分）を `cooldown_until` に記録し、時刻経過まで通信拒否 |
| **HTTP `404`** (エンドポイント自体の404) / `GqlFeaturesOutdated` | `XSchemaChangedError` | `CLOSED`（アカウント異常ではない） | 1回だけ `gql_endpoints.json`（`queryId`キャッシュ）を再取得して再試行し、失敗時はバックエンド切替を案内して停止 |
| 正常通信（連続リクエスト・短時間連続コマンド実行） | — | `CLOSED` | `last_request_at` を参照し、読取は **1.2〜3.5秒**、書込（`post`/`del`）は **3.0〜7.5秒** の対数正規分布ジッターを自動挿入 |

> [!WARNING]
> **2026年のX GraphQL特有の罠への対策**
> 2026年現在、XのGraphQL APIは `x-client-transaction-id` の欠落や古い `queryId` に対して `400` ではなく **`404 Not Found`** を返すケースが多発します。これを「ツイートが存在しない」と誤認したり無闇にリトライしてBANされたりしないよう、レスポンスボディが空のHTML/テキスト404である場合は `XSchemaChangedError` として明確に区別します。

---

### 3.5 CLI コマンド体系（UX設計）

PowerShellから直感的に叩けるサブコマンド設計です。破壊的操作や外部発信（`post`, `del`）には `--yes` / `--dry-run` オプションを用意します。

```powershell
# 1. 認証管理
xcli auth login                     # 標準Edge/Chromeを専用プロファイルで起動しCDP自動回収
xcli auth login --provider playwright
xcli auth login --manual            # SSH等向け：マスク対話入力で auth_token / ct0 を登録
xcli auth status                    # ローカルセッション確認＋ブレーカー状態表示（--verify でAPI疎通確認）
xcli auth unlock                    # 403検知でTRIPPED_LOCKになったブレーカーの手動解除

# 2. 投稿・削除・一覧・分析
xcli post "今日も開発中"             # ジッター＆ブレーカー経由で投稿、ローカルDBにも即時キャッシュ
xcli post --file .\memo.txt --media .\img.png --reply-to 1899999999999999999
xcli list --limit 10                # キャッシュTTL内なら通信ゼロで高速一覧表示（--refresh で強制取得）
xcli stats 1899999999999999999      # インプレッション・いいね・RP等と「前回計測時からの増分」を表示
xcli stats --recent 5               # 直近5件のエンゲージメント推移をまとめてテーブル確認
xcli del 1899999999999999999        # 確認プロンプト表示後に削除（-y でスキップ）

# 3. ローカル下書き管理（完全オフライン動作）
xcli draft add "後で推敲して出す投稿" --note "技術ネタ"
xcli draft list
xcli draft edit 1                   # $env:EDITOR または notepad.exe で編集
xcli draft publish 1                # 下書きID=1を投稿し、status=published & post_id を紐付け記録
```

---

## 4. 実装のフェーズ分け（ロードマップ）

手戻りを防ぎ、早い段階でWindows実機でのCookie認証〜安全な通信基盤を検証できるよう4フェーズに分割します。

### Phase 1: MVP（基盤・CDP/手動認証・安全装置・単発投稿）
* **ゴール**: リポジトリ外保存とサーキットブレーカーが機能する安全な状態で、自分のアカウントでログインし1ツイート投稿・確認できること。
* **実装範囲**:
  1. `uv` ベースの `pyproject.toml` 構築、`~/.xcli/` 初期化、SQLite基盤（`accounts`, `guard_states`, `posts`）。
  2. `auth`: Windows Edge/Chrome 探索＋専用プロファイルCDPログイン、`--manual` 対話ログイン、`keyring` 保存、`xcli auth status / unlock`。
  3. `core/safety.py` + `GuardedXClient`: SQLite永続化サーキットブレーカー＆プロセス間ジッター。
  4. `clients`: 第1バックエンド実装（導入が速い `twikit` 2026対応フォークアダプタ、または `curl_cffi` 最小構成）による `verify_session` と `create_post`（テキストのみ）。

### Phase 2: 投稿管理・キャッシュ・エンゲージメント時系列計測
* **ゴール**: 無駄なAPI通信を抑えつつ、投稿一覧・削除・インプレッション推移の確認が実用レベルで動くこと。
* **実装範囲**:
  1. `xcli list`（TTLキャッシュ制御 + `--refresh` ページネーション）と `xcli del`。
  2. `post_metrics_snapshots` テーブルと `xcli stats`（前回スナップショットとの `+差分` Rich表示）。
  3. JSON出力オプション（`--json`：PowerShellの `ConvertFrom-Json` とパイプ連携できるようにする）。

### Phase 3: ローカル下書きワークフローとメディア・返信拡張
* **ゴール**: 日常の執筆〜推敲〜投稿をPowerShell上で完結できること。
* **実装範囲**:
  1. `xcli draft add / list / edit / publish / rm`（Windowsでのエディタ起動連携含む）。
  2. 画像等のメディアアップロード対応（`--media`）およびリプライ・引用投稿（`--reply-to`, `--quote`）。
  3. PowerShellタブ補完スクリプト生成（Typer標準の `--install-completion powershell` 調整）。

### Phase 4: 耐障害性強化（マルチバックエンド完成・動的 `queryId` 自己修復）
* **ゴール**: X側のWebビルド更新（`queryId` 変更等）が起きてもコード修正なしで耐えられる構造に仕上げること。
* **実装範囲**:
  1. `curl_cffi` ネイティブGraphQLバックエンドの完成＋Xの `main.js` バンドルからの `queryId` / `features` 自動再取得（Auto-healing）。
  2. 緊急避難用の `PlaywrightClient` バックエンド実装（`config.toml` の `backend = "playwright"` 1行で切替可能に）。
  3. マルチアカウント切替（`xcli --account sub_acc post ...`）。
