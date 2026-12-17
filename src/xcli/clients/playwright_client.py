"""Playwright (Optional: xcli[browser]) 緊急フォールバック通信バックエンド"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xcli.clients.curl_gql.endpoints import WEB_BEARER_TOKEN, EndpointRegistry
from xcli.clients.curl_gql.parser import (
    classify_and_raise_http_error,
    parse_account_from_user_result,
    parse_timeline_response,
    parse_tweet_result,
)
from xcli.core.config import ClientConfig
from xcli.core.exceptions import XApiError, XNotFoundError
from xcli.models.auth import AccountInfo, CookieCredentials
from xcli.models.post import Post, PostMetrics, TimelinePage


class PlaywrightBackendClient:
    """X側の署名アルゴリズム急変時に、実ブラウザコンテキスト内の fetch で通信を行う緊急避難バックエンド"""

    def __init__(self, credentials: CookieCredentials, config: ClientConfig) -> None:
        try:
            import playwright.sync_api  # noqa: F401  # type: ignore[import-not-found]
        except ImportError as exc:
            raise XApiError(
                "playwright バックエンドを使用するには `uv sync --extra browser` および `playwright install chromium` が必要です。"
            ) from exc

        self._creds = credentials
        self._config = config
        self._registry = EndpointRegistry()

    @property
    def backend_name(self) -> str:
        return "playwright"

    def verify_session(self) -> AccountInfo:
        uid = self._creds.extract_user_id()
        if not uid:
            raise XApiError("playwright バックエンドでは twid Cookie が必要です。")
        data = self._browser_gql_request(
            "GET",
            "UserByRestId",
            variables={"userId": uid, "withSafetyModeUserFields": True},
        )
        return parse_account_from_user_result(data.get("data", {}).get("user", {}))

    def get_user_by_screen_name(self, screen_name: str) -> AccountInfo:
        clean = screen_name.strip().lstrip("@")
        if not clean:
            raise XNotFoundError("ユーザー名 (screen_name) を指定してください。")
        data = self._browser_gql_request(
            "GET",
            "UserByScreenName",
            variables={"screen_name": clean, "withSafetyModeUserFields": True},
        )
        user_res = data.get("data", {}).get("user", {})
        result = user_res.get("result") if isinstance(user_res, dict) else None
        if not isinstance(result, dict) or not result:
            raise XNotFoundError(f"ユーザー @{clean} が見つかりません。")
        return parse_account_from_user_result(user_res)

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        if media_paths:
            raise XApiError("playwright フォールバックバックエンドでは現在メディア添付は未サポートです（curl_gqlを使用してください）。")
        variables: dict[str, Any] = {
            "tweet_text": text,
            "dark_request": False,
            "media": {"media_entities": [], "possibly_sensitive": False},
            "semantic_annotation_ids": [],
        }
        if reply_to_id:
            variables["reply"] = {"in_reply_to_tweet_id": reply_to_id, "exclude_reply_user_ids": []}
        if quote_post_id:
            variables["attachment_url"] = f"https://x.com/i/status/{quote_post_id}"

        data = self._browser_gql_request("POST", "CreateTweet", variables=variables)
        tweet_res = data.get("data", {}).get("create_tweet", {}).get("tweet_results", {})
        post = parse_tweet_result(tweet_res, fallback_account_id=self._creds.extract_user_id() or "")
        if not post:
            raise XApiError("Playwright経由の投稿レスポンス解析に失敗しました。")
        return post

    def delete_post(self, post_id: str) -> bool:
        self._browser_gql_request(
            "POST",
            "DeleteTweet",
            variables={"tweet_id": post_id, "dark_request": False},
        )
        return True

    def get_user_posts(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        variables: dict[str, Any] = {
            "userId": user_id,
            "count": max(1, min(limit, 40)),
            "includePromotedContent": False,
            "withQuickPromoteEligibilityTweetFields": True,
            "withVoice": True,
            "withV2Timeline": True,
        }
        if cursor:
            variables["cursor"] = cursor
        data = self._browser_gql_request("GET", "UserTweets", variables=variables)
        page = parse_timeline_response(data, fallback_account_id=user_id)
        page.posts = page.posts[:limit]
        return page

    def get_bookmarks(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        variables: dict[str, Any] = {
            "count": max(1, min(limit, 40)),
            "includePromotedContent": False,
        }
        if cursor:
            variables["cursor"] = cursor
        data = self._browser_gql_request("GET", "Bookmarks", variables=variables)
        page = parse_timeline_response(data)
        page.posts = page.posts[:limit]
        return page

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        data = self._browser_gql_request(
            "GET",
            "TweetResultByRestId",
            variables={
                "tweetId": post_id,
                "withCommunity": False,
                "includePromotedContent": False,
                "withVoice": False,
            },
        )
        tweet_res = data.get("data", {}).get("tweetResult", {})
        post = parse_tweet_result(tweet_res, fallback_account_id=self._creds.extract_user_id() or "")
        if not post:
            raise XNotFoundError(f"投稿 (ID: {post_id}) が見つかりません。")
        post.metrics.captured_at = datetime.now(UTC)
        return post, post.metrics

    def refresh_schema(self) -> bool:
        return False

    def _browser_gql_request(
        self,
        method: str,
        operation: str,
        *,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        from playwright.sync_api import sync_playwright

        url = self._registry.get_operation_url(operation)
        qid = self._registry.query_ids[operation]
        features = self._registry.features

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ua = self._creds.user_agent or self._config.default_user_agent
                ctx = browser.new_context(user_agent=ua)
                cookies_pw = [
                    {"name": k, "value": v, "domain": ".x.com", "path": "/"}
                    for k, v in self._creds.to_cookie_dict().items()
                ]
                ctx.add_cookies(cookies_pw)  # type: ignore[arg-type]
                page = ctx.new_page()
                page.goto("https://x.com/robots.txt", wait_until="domcontentloaded")

                result = page.evaluate(
                    """async ({ method, url, variables, features, qid, bearer, ct0 }) => {
                        const headers = {
                            "authorization": "Bearer " + bearer,
                            "x-csrf-token": ct0,
                            "x-twitter-auth-type": "OAuth2Session",
                            "x-twitter-active-user": "yes",
                            "x-twitter-client-language": "ja",
                            "content-type": "application/json"
                        };
                        let targetUrl = url;
                        let init = { method, headers, credentials: "include" };
                        if (method === "GET") {
                            const params = new URLSearchParams({
                                variables: JSON.stringify(variables),
                                features: JSON.stringify(features),
                            });
                            targetUrl = url + "?" + params.toString();
                        } else {
                            init.body = JSON.stringify({ variables, features, queryId: qid });
                        }
                        const resp = await fetch(targetUrl, init);
                        const text = await resp.text();
                        return { status: resp.status, text };
                    }""",
                    {
                        "method": method,
                        "url": url,
                        "variables": variables,
                        "features": features,
                        "qid": qid,
                        "bearer": WEB_BEARER_TOKEN,
                        "ct0": self._creds.ct0,
                    },
                )
            finally:
                browser.close()

        status_code = int(result["status"])
        body_text = str(result["text"])
        json_data: dict[str, Any] | None = None
        try:
            json_data = json.loads(body_text)
        except Exception:
            json_data = None

        classify_and_raise_http_error(
            status_code,
            {},
            body_text,
            json_data,
            is_graphql_endpoint=True,
        )
        return json_data or {}
