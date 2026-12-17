"""MCP ツール定義・プロンプトインジェクション防御モード制御 (read-only / draft-only / full)"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from xcli.core.config import McpMode
from xcli.core.exceptions import XCliError
from xcli.core.services import AppContext, AuthService, DraftService, PostService


class McpPermissionError(XCliError):
    """現在のMCP保護モードで許可されていないツール呼び出しを拒否する例外"""


class McpToolRegistry:
    """起動モードに応じて公開ツールスキーマと実行時ガードの両方を強制するレジストリ"""

    def __init__(
        self,
        *,
        app_dir: Path | None = None,
        account_override: str | None = None,
        backend_override: str | None = None,
        mode: McpMode = "draft-only",
        allow_delete: bool = False,
    ) -> None:
        self.app_dir = app_dir
        self.account_override = account_override
        self.backend_override = backend_override
        self.mode: McpMode = mode
        self.allow_delete = allow_delete

    def _new_context(self) -> AppContext:
        return AppContext(
            app_dir=self.app_dir,
            account_override=self.account_override,
            backend_override=self.backend_override,
        )

    def list_tools(self) -> list[dict[str, Any]]:
        """現在のモードで許可されている MCP Tool スキーマ一覧を返す"""
        tools: list[dict[str, Any]] = [
            {
                "name": "x_auth_status",
                "description": (
                    "現在ログイン中のXアカウント情報、サーキットブレーカー保護状態、"
                    "およびMCPサーバーの動作モード（read-only / draft-only / full）を確認します。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "verify_online": {
                            "type": "boolean",
                            "description": "true の場合、X内部APIへ軽量リクエストを送ってセッション有効性を確認します（既定: false）",
                            "default": False,
                        }
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "x_list_posts",
                "description": (
                    "自分のX投稿一覧を取得します。既定ではSQLiteのTTLキャッシュから高速に返し、"
                    "refresh=true 指定時のみXから最新一覧を取得します。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "取得件数 (1〜40, 既定: 10)",
                            "minimum": 1,
                            "maximum": 40,
                            "default": 10,
                        },
                        "refresh": {
                            "type": "boolean",
                            "description": "キャッシュTTLを無視して最新一覧をAPI取得するか（既定: false）",
                            "default": False,
                        },
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "x_list_user_posts",
                "description": (
                    "指定したXユーザー（@ユーザー名）の直近投稿を取得します（既定: 直近10件、最大20件）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "screen_name": {
                            "type": "string",
                            "description": "取得対象のXユーザー名（@あり・なし両対応。例: 'elonmusk' や '@elonmusk'）",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "取得件数 (1〜20, 既定: 10)",
                            "minimum": 1,
                            "maximum": 20,
                            "default": 10,
                        },
                    },
                    "required": ["screen_name"],
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "x_list_bookmarks",
                "description": (
                    "自分のXアカウントでブックマークしている投稿一覧を取得します（既定: 直近20件、最大40件）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "取得件数 (1〜40, 既定: 20)",
                            "minimum": 1,
                            "maximum": 40,
                            "default": 20,
                        },
                        "cursor": {
                            "type": "string",
                            "description": "次ページ取得用のページネーションカーソル（任意）",
                        },
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "x_get_post_stats",
                "description": (
                    "投稿のインプレッション・いいね・リポスト・ブックマーク数と、"
                    "前回計測スナップショットからの増分（+差分）を取得します。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "post_id": {
                            "type": "string",
                            "description": "単一投稿のID（省略時は直近の複数投稿をまとめて取得）",
                        },
                        "recent_count": {
                            "type": "integer",
                            "description": "post_id 省略時に取得する直近投稿数 (1〜20, 既定: 5)",
                            "minimum": 1,
                            "maximum": 20,
                            "default": 5,
                        },
                        "offline_only": {
                            "type": "boolean",
                            "description": "API通信を行わずローカル蓄積スナップショットのみ参照するか（既定: false）",
                            "default": False,
                        },
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "x_list_drafts",
                "description": "ローカルSQLiteに保存されている下書き一覧を取得します（API通信なし）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["draft", "published", "failed"],
                            "description": "ステータス絞り込み（省略時は全件）",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "default": 20,
                        },
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
        ]

        if self.mode in ("draft-only", "full"):
            post_desc = (
                "新規X投稿を作成します。【注意】現在サーバーは `draft-only` 保護モードのため、"
                "Xへは直接送信されずローカル下書きとして安全に保存されます（人間が `xcli draft publish <ID>` で公開可能）。"
                if self.mode == "draft-only"
                else "新規X投稿を本番送信します（ジッター待機・サーキットブレーカー保護付き）。"
            )
            tools.extend(
                [
                    {
                        "name": "x_create_post",
                        "description": post_desc,
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "text": {
                                    "type": "string",
                                    "description": "投稿本文",
                                },
                                "reply_to_id": {
                                    "type": "string",
                                    "description": "返信先の投稿ID（任意）",
                                },
                                "quote_post_id": {
                                    "type": "string",
                                    "description": "引用元の投稿ID（任意）",
                                },
                            },
                            "required": ["text"],
                        },
                        "annotations": {
                            "readOnlyHint": False,
                            "destructiveHint": False,
                        },
                    },
                    {
                        "name": "x_save_draft",
                        "description": "投稿文をローカルSQLiteに下書きとして保存します（Xへの送信は行いません）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string", "description": "下書き本文"},
                                "note": {"type": "string", "description": "管理用メモ（任意）"},
                                "reply_to_id": {"type": "string", "description": "返信先投稿ID（任意）"},
                                "quote_post_id": {"type": "string", "description": "引用元投稿ID（任意）"},
                            },
                            "required": ["content"],
                        },
                        "annotations": {"readOnlyHint": False},
                    },
                    {
                        "name": "x_update_draft",
                        "description": "既存のローカル下書きの本文またはメモを更新します。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "draft_id": {"type": "integer", "description": "更新する下書きID"},
                                "content": {"type": "string", "description": "新しい下書き本文"},
                                "note": {"type": "string", "description": "新しい管理用メモ（任意）"},
                            },
                            "required": ["draft_id", "content"],
                        },
                        "annotations": {"readOnlyHint": False},
                    },
                    {
                        "name": "x_delete_draft",
                        "description": "ローカルSQLite上の下書きを削除します（公開済みX投稿には影響しません）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "draft_id": {"type": "integer", "description": "削除する下書きID"},
                            },
                            "required": ["draft_id"],
                        },
                        "annotations": {"readOnlyHint": False, "destructiveHint": True},
                    },
                ]
            )

        if self.mode == "full":
            tools.append(
                {
                    "name": "x_publish_draft",
                    "description": "指定IDのローカル下書きをXへ本番投稿します（fullモード限定）。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "draft_id": {"type": "integer", "description": "公開する下書きID"},
                        },
                        "required": ["draft_id"],
                    },
                    "annotations": {"readOnlyHint": False},
                }
            )
            if self.allow_delete:
                tools.append(
                    {
                        "name": "x_delete_post",
                        "description": "公開済みのX投稿を削除します（full + allow-delete 指定時のみ有効）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "post_id": {"type": "string", "description": "削除する投稿ID"},
                            },
                            "required": ["post_id"],
                        },
                        "annotations": {"readOnlyHint": False, "destructiveHint": True},
                    }
                )

        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """ツールを実行し、MCP CallToolResult 形式 ({content: [...], isError: bool}) を返す"""
        args = arguments or {}
        try:
            payload = self._dispatch_tool(name, args)
            text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
            return {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }
        except Exception as exc:
            return {
                "content": [{"type": "text", "text": f"Error ({exc.__class__.__name__}): {exc}"}],
                "isError": True,
            }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        ctx = self._new_context()

        # ---- Read-only tools (all modes) ----
        if name == "x_auth_status":
            verify = bool(args.get("verify_online", False))
            report = AuthService(ctx).get_status(verify_online=verify)
            return {
                "mcp_mode": self.mode,
                "allow_delete": self.allow_delete,
                "logged_in": report.account is not None and report.has_credentials,
                "account": {
                    "account_id": report.account.account_id,
                    "screen_name": report.account.screen_name,
                    "display_name": report.account.display_name,
                }
                if report.account
                else None,
                "backend": report.backend_name,
                "online_verified": report.online_verified,
                "circuit_breaker": report.guard_state.model_dump(mode="json")
                if report.guard_state
                else None,
            }

        if name == "x_list_posts":
            limit = max(1, min(int(args.get("limit", 10)), 40))
            refresh = bool(args.get("refresh", False))
            page = PostService(ctx).list_posts(limit=limit, refresh=refresh)
            return {
                "from_cache": page.from_cache,
                "count": len(page.posts),
                "posts": [
                    {
                        "post_id": p.post_id,
                        "url": p.url,
                        "content": p.content,
                        "created_at": p.created_at.isoformat(),
                        "metrics": p.metrics.model_dump(mode="json"),
                    }
                    for p in page.posts
                ],
            }

        if name == "x_list_user_posts":
            screen_name = str(args.get("screen_name") or "").strip().lstrip("@")
            if not screen_name:
                raise XCliError("screen_name は必須です。")
            limit = max(1, min(int(args.get("limit", 10)), 20))
            target_user, page = PostService(ctx).list_user_posts(screen_name, limit=limit)
            return {
                "user": {
                    "account_id": target_user.account_id,
                    "screen_name": target_user.screen_name,
                    "display_name": target_user.display_name,
                },
                "count": len(page.posts),
                "posts": [
                    {
                        "post_id": p.post_id,
                        "url": p.url,
                        "content": p.content,
                        "created_at": p.created_at.isoformat(),
                        "metrics": p.metrics.model_dump(mode="json"),
                    }
                    for p in page.posts
                ],
            }

        if name == "x_list_bookmarks":
            limit = max(1, min(int(args.get("limit", 20)), 40))
            cursor = str(args["cursor"]).strip() if args.get("cursor") else None
            page = PostService(ctx).list_bookmarks(limit=limit, cursor=cursor)
            return {
                "count": len(page.posts),
                "next_cursor": page.next_cursor,
                "posts": [
                    {
                        "post_id": p.post_id,
                        "screen_name": p.screen_name,
                        "url": p.url,
                        "content": p.content,
                        "created_at": p.created_at.isoformat(),
                        "metrics": p.metrics.model_dump(mode="json"),
                    }
                    for p in page.posts
                ],
            }

        if name == "x_get_post_stats":
            post_svc = PostService(ctx)
            post_id = str(args.get("post_id") or "").strip()
            offline = bool(args.get("offline_only", False))
            if post_id:
                p, d = post_svc.get_post_stats(post_id, offline_only=offline)
                items = [(p, d)]
            else:
                recent = max(1, min(int(args.get("recent_count", 5)), 20))
                items = post_svc.get_recent_stats(limit=recent, refresh=not offline)
            return {
                "items": [
                    {
                        "post_id": p.post_id,
                        "url": p.url,
                        "content": p.content,
                        "created_at": p.created_at.isoformat(),
                        "metrics": d.current.model_dump(mode="json"),
                        "delta_since_last_check": {
                            "impressions": d.impression_delta,
                            "likes": d.like_delta,
                            "retweets": d.retweet_delta,
                            "replies": d.reply_delta,
                            "bookmarks": d.bookmark_delta,
                        }
                        if d.previous
                        else None,
                    }
                    for p, d in items
                ]
            }

        if name == "x_list_drafts":
            status = args.get("status")
            limit = max(1, min(int(args.get("limit", 20)), 100))
            drafts = DraftService(ctx).list_drafts(status=status, limit=limit)
            return {
                "count": len(drafts),
                "drafts": [d.model_dump(mode="json") for d in drafts],
            }

        # ---- Write / Draft guard check ----
        if self.mode == "read-only":
            raise McpPermissionError(
                f"サーバーは `--read-only` モードで起動中のため `{name}` は実行できません。"
            )

        if name == "x_save_draft":
            content = str(args.get("content") or "").strip()
            if not content:
                raise XCliError("content は必須です。")
            created = DraftService(ctx).add_draft(
                content,
                note=str(args.get("note") or ""),
                reply_to_id=str(args["reply_to_id"]) if args.get("reply_to_id") else None,
                quote_post_id=str(args["quote_post_id"]) if args.get("quote_post_id") else None,
            )
            return {"saved": True, "draft": created.model_dump(mode="json")}

        if name == "x_update_draft":
            draft_id = int(args["draft_id"])
            content = str(args.get("content") or "").strip()
            if not content:
                raise XCliError("content は空にできません。")
            note = str(args["note"]) if "note" in args and args["note"] is not None else None
            updated = DraftService(ctx).update_draft(draft_id, content=content, note=note)
            return {"updated": True, "draft": updated.model_dump(mode="json")}

        if name == "x_delete_draft":
            draft_id = int(args["draft_id"])
            deleted = DraftService(ctx).remove_draft(draft_id)
            return {"draft_id": draft_id, "deleted": deleted}

        if name == "x_create_post":
            text = str(args.get("text") or "").strip()
            if not text:
                raise XCliError("投稿本文 (text) は空にできません。")
            reply_to = str(args["reply_to_id"]) if args.get("reply_to_id") else None
            quote_id = str(args["quote_post_id"]) if args.get("quote_post_id") else None

            # プロンプトインジェクション対策: draft-only 時はローカル下書き止まりにする
            if self.mode == "draft-only":
                draft = DraftService(ctx).add_draft(
                    text,
                    note="MCP draft-only モードにより自動下書き保存",
                    reply_to_id=reply_to,
                    quote_post_id=quote_id,
                )
                return {
                    "published_to_x": False,
                    "saved_as_draft": True,
                    "mcp_mode": "draft-only",
                    "draft_id": draft.id,
                    "content": draft.content,
                    "message": (
                        f"サーバーが `draft-only` 保護モードのため、Xへ直接投稿せずローカル下書き #{draft.id} "
                        f"として保存しました。公開する場合は人間のターミナルから `xcli draft publish {draft.id}` を実行してください。"
                    ),
                }

            # full モード時のみ実投稿（GuardedXClient によりジッター待機＆サーキットブレーカー適用）
            post = PostService(ctx).create_post(
                text,
                reply_to_id=reply_to,
                quote_post_id=quote_id,
            )
            return {
                "published_to_x": True,
                "post_id": post.post_id,
                "url": post.url,
                "content": post.content,
                "created_at": post.created_at.isoformat(),
            }

        # ---- Full-mode exclusive tools ----
        if self.mode != "full":
            raise McpPermissionError(
                f"ツール `{name}` は `--mode full` 起動時のみ許可されています（現在のモード: {self.mode}）。"
            )

        if name == "x_publish_draft":
            draft_id = int(args["draft_id"])
            post = DraftService(ctx).publish_draft(draft_id)
            return {
                "published_to_x": True,
                "draft_id": draft_id,
                "post_id": post.post_id,
                "url": post.url,
                "content": post.content,
            }

        if name == "x_delete_post":
            if not self.allow_delete:
                raise McpPermissionError(
                    "`x_delete_post` は `--mode full --allow-delete` を明示指定した場合のみ有効です。"
                )
            post_id = str(args.get("post_id") or "").strip()
            if not post_id:
                raise XCliError("post_id は必須です。")
            ok = PostService(ctx).delete_post(post_id)
            return {"post_id": post_id, "deleted": ok}

        raise XCliError(f"未知のツール名です: {name}")
