"""X内部GraphQLレスポンスのエラー分類・データ正規化パーサー"""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from xcli.core.exceptions import (
    XAccountLockedError,
    XApiError,
    XAuthExpiredError,
    XNotFoundError,
    XRateLimitError,
    XSchemaChangedError,
)
from xcli.models.auth import AccountInfo
from xcli.models.post import Post, PostMetrics, TimelinePage

# Xの標準日時フォーマット: "Wed Oct 10 20:19:24 +0000 2018"
X_CREATED_AT_FMT = "%a %b %d %H:%M:%S %z %Y"


def classify_and_raise_http_error(
    status_code: int,
    headers: dict[str, str],
    body_text: str,
    json_data: dict[str, Any] | None,
    *,
    is_graphql_endpoint: bool = True,
) -> None:
    """HTTPステータスおよびGraphQL errors配列を検査し、正規化されたドメイン例外を送出する"""
    lowered_headers = {k.lower(): v for k, v in headers.items()}

    # 1. GraphQL ペイロード内の errors 配列を先に抽出
    gql_errors = (json_data or {}).get("errors", []) if isinstance(json_data, dict) else []
    first_err = gql_errors[0] if gql_errors and isinstance(gql_errors[0], dict) else {}
    gql_code = _safe_int(first_err.get("code"))
    gql_msg = str(first_err.get("message", "")).strip()

    # 2. HTTP 429 または GraphQL code 88 (Rate limit exceeded)
    if status_code == 429 or gql_code == 88:
        reset_at = _parse_rate_limit_reset(lowered_headers.get("x-rate-limit-reset"))
        raise XRateLimitError(
            gql_msg or "X APIのレート制限 (429) に到達しました。",
            reset_at=reset_at,
            http_status=status_code,
            gql_code=gql_code,
        )

    # 3. HTTP 401 または 認証失効コード (32: Could not authenticate, 89: Invalid/expired token, 135)
    if status_code == 401 or gql_code in (32, 89, 135):
        raise XAuthExpiredError(
            gql_msg or "Cookieセッションが無効または期限切れです (401)。",
            http_status=status_code,
            gql_code=gql_code,
        )

    # 4. HTTP 403 または アカウントロック・凍結・CSRF不整合
    if status_code == 403 or gql_code in (64, 326, 353):
        if gql_code == 353 or "csrf" in gql_msg.lower() or "csrf" in body_text.lower():
            raise XAuthExpiredError(
                f"CSRFトークン (ct0) の不整合が検知されました: {gql_msg or 'code 353'}",
                http_status=status_code,
                gql_code=gql_code,
            )
        raise XAccountLockedError(
            gql_msg
            or f"403 Forbidden / アカウント保護・ロックまたはBot検知の可能性があります (code={gql_code})。",
            http_status=status_code,
            gql_code=gql_code,
        )

    # 5. HTTP 404 (2026年X GraphQL特有の queryId / x-client-transaction-id 不整合 404)
    if status_code == 404:
        if is_graphql_endpoint and not isinstance(json_data, dict):
            raise XSchemaChangedError(
                "GraphQLエンドポイントが404を返しました（queryId または transaction-id 更新が必要）。",
                http_status=404,
            )
        raise XNotFoundError(gql_msg or "指定されたリソースが見つかりません (404)。", http_status=404)

    # 6. HTTP 400 / 422 での features フラグ不整合
    if (
        status_code in (400, 422)
        and is_graphql_endpoint
        and ("features" in body_text.lower() or "queryid" in body_text.lower())
    ):
        raise XSchemaChangedError(
            f"GraphQLスキーマまたはfeaturesフラグが更新されています: {gql_msg or body_text[:200]}",
            http_status=status_code,
            gql_code=gql_code,
        )

    # 7. HTTP 200 でも data が無く errors のみ返却された場合
    if status_code >= 400 or (gql_errors and not (json_data or {}).get("data")):
        if gql_code == 144:
            raise XNotFoundError(gql_msg or "該当の投稿は存在しないか削除されています。", gql_code=144)
        raise XApiError(
            gql_msg or f"X APIエラー (HTTP {status_code}): {body_text[:200]}",
            http_status=status_code,
            gql_code=gql_code,
        )


def parse_account_from_user_result(user_result: dict[str, Any]) -> AccountInfo:
    """GraphQL User オブジェクトから AccountInfo を抽出する"""
    node = _unwrap_result(user_result)
    rest_id = str(node.get("rest_id") or node.get("id_str") or "")
    core = node.get("core", {}) if isinstance(node.get("core"), dict) else {}
    legacy = node.get("legacy", {}) if isinstance(node.get("legacy"), dict) else {}

    screen_name = str(
        core.get("screen_name") or legacy.get("screen_name") or node.get("screen_name") or ""
    )
    display_name = str(core.get("name") or legacy.get("name") or node.get("name") or "")

    if not rest_id or not screen_name:
        raise XApiError("ユーザープロフィールの解析に失敗しました（レスポンス構造不一致）。")

    return AccountInfo(
        account_id=rest_id,
        screen_name=screen_name,
        display_name=display_name,
    )


def parse_tweet_result(
    tweet_result: dict[str, Any],
    *,
    fallback_account_id: str = "",
) -> Post | None:
    """GraphQL Tweet / TweetWithVisibilityResults ノードを Post ドメインモデルに変換する"""
    node = _unwrap_tweet_node(tweet_result)
    if not node:
        return None

    typename = node.get("__typename")
    if typename in ("TweetTombstone", "TweetUnavailable"):
        return None

    rest_id = str(node.get("rest_id") or "")
    legacy = node.get("legacy", {})
    if not rest_id or not isinstance(legacy, dict):
        return None

    # 長文投稿 (note_tweet) があれば full_text より優先
    content = _extract_note_tweet_text(node) or str(legacy.get("full_text") or legacy.get("text") or "")

    # 投稿者情報
    user_res = (
        node.get("core", {})
        .get("user_results", {})
        .get("result", {})
    )
    user_node = _unwrap_result(user_res) if isinstance(user_res, dict) else {}
    user_core = user_node.get("core", {}) if isinstance(user_node.get("core"), dict) else {}
    user_legacy = user_node.get("legacy", {}) if isinstance(user_node.get("legacy"), dict) else {}

    account_id = str(
        user_node.get("rest_id")
        or legacy.get("user_id_str")
        or fallback_account_id
    )
    screen_name = str(user_core.get("screen_name") or user_legacy.get("screen_name") or "")

    # メディアURL抽出
    media_items = (
        legacy.get("extended_entities", {}).get("media")
        or legacy.get("entities", {}).get("media")
        or []
    )
    media_urls = [
        str(m.get("media_url_https") or m.get("url"))
        for m in media_items
        if isinstance(m, dict) and (m.get("media_url_https") or m.get("url"))
    ]

    # インプレッション（views.count）とエンゲージメント数値
    views_count = _safe_int(node.get("views", {}).get("count")) or 0
    metrics = PostMetrics(
        impression_count=views_count,
        like_count=_safe_int(legacy.get("favorite_count")) or 0,
        retweet_count=_safe_int(legacy.get("retweet_count")) or 0,
        reply_count=_safe_int(legacy.get("reply_count")) or 0,
        quote_count=_safe_int(legacy.get("quote_count")) or 0,
        bookmark_count=_safe_int(legacy.get("bookmark_count")) or 0,
    )

    created_at = _parse_x_datetime(legacy.get("created_at"))
    reply_to_id = str(legacy["in_reply_to_status_id_str"]) if legacy.get("in_reply_to_status_id_str") else None
    quote_post_id = str(legacy["quoted_status_id_str"]) if legacy.get("quoted_status_id_str") else None

    return Post(
        post_id=rest_id,
        account_id=account_id,
        screen_name=screen_name,
        content=content,
        reply_to_id=reply_to_id,
        quote_post_id=quote_post_id,
        media_urls=media_urls,
        created_at=created_at,
        metrics=metrics,
        raw_data=node,
    )


def parse_timeline_response(
    data: dict[str, Any],
    *,
    fallback_account_id: str = "",
) -> TimelinePage:
    """UserTweets 等の Timeline instructions から投稿配列と next_cursor を抽出する"""
    instructions = _find_timeline_instructions(data)
    posts: list[Post] = []
    seen_ids: set[str] = set()
    next_cursor: str | None = None

    for inst in instructions:
        if not isinstance(inst, dict):
            continue
        entries = inst.get("entries", [])
        if inst.get("entry") and isinstance(inst.get("entry"), dict):
            entries = [inst["entry"]]

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("entryId", ""))
            content = entry.get("content", {})
            if not isinstance(content, dict):
                continue

            # Bottom カーソル取得
            if content.get("cursorType") == "Bottom" or entry_id.startswith("cursor-bottom"):
                val = content.get("value")
                if isinstance(val, str) and val:
                    next_cursor = val
                continue

            # 単一ツイートエントリおよびスレッドモジュール内のアイテムを走査
            for tweet_res in _iter_entry_tweet_results(content):
                post = parse_tweet_result(tweet_res, fallback_account_id=fallback_account_id)
                if post and post.post_id not in seen_ids:
                    seen_ids.add(post.post_id)
                    posts.append(post)

    return TimelinePage(posts=posts, next_cursor=next_cursor, from_cache=False)


def _unwrap_result(node: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    if "result" in node and isinstance(node["result"], dict):
        return _unwrap_result(node["result"])
    return node


def _unwrap_tweet_node(tweet_result: dict[str, Any]) -> dict[str, Any]:
    node = _unwrap_result(tweet_result)
    if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        return node["tweet"]
    return node


def _extract_note_tweet_text(node: dict[str, Any]) -> str | None:
    try:
        text = (
            node.get("note_tweet", {})
            .get("note_tweet_results", {})
            .get("result", {})
            .get("text")
        )
        return str(text) if text else None
    except Exception:
        return None


def _find_timeline_instructions(obj: Any) -> list[dict[str, Any]]:
    """ネスト構造の差異（user.result.timeline_v2.timeline.instructions 等）を再帰探索で吸収する"""
    if isinstance(obj, dict):
        if "instructions" in obj and isinstance(obj["instructions"], list):
            return obj["instructions"]
        for v in obj.values():
            found = _find_timeline_instructions(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_timeline_instructions(item)
            if found:
                return found
    return []


def _iter_entry_tweet_results(content: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    item_content = content.get("itemContent")
    if isinstance(item_content, dict):
        tr = item_content.get("tweet_results")
        if isinstance(tr, dict):
            results.append(tr)

    items = content.get("items")
    if isinstance(items, list):
        for wrapper in items:
            if isinstance(wrapper, dict):
                ic = wrapper.get("item", {}).get("itemContent")
                if isinstance(ic, dict) and isinstance(ic.get("tweet_results"), dict):
                    results.append(ic["tweet_results"])
    return results


def _parse_x_datetime(raw: Any) -> datetime:
    if isinstance(raw, str) and raw:
        try:
            return datetime.strptime(raw, X_CREATED_AT_FMT).astimezone(UTC)
        except ValueError:
            try:
                return parsedate_to_datetime(raw).astimezone(UTC)
            except Exception:
                pass
    return datetime.now(UTC)


def _parse_rate_limit_reset(raw: str | None) -> datetime | None:
    val = _safe_int(raw)
    if val and val > 0:
        return datetime.fromtimestamp(val, tz=UTC)
    return None


def _safe_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None
