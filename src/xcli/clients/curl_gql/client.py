"""curl_cffi (ブラウザTLS偽装) + XClientTransaction による軽量・標準X内部GraphQLバックエンド"""

from __future__ import annotations

import json
import mimetypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from curl_cffi import requests as curl_requests

from xcli.clients.curl_gql.endpoints import WEB_BEARER_TOKEN, EndpointRegistry
from xcli.clients.curl_gql.parser import (
    classify_and_raise_http_error,
    parse_account_from_user_result,
    parse_timeline_response,
    parse_tweet_result,
)
from xcli.clients.curl_gql.transaction import TransactionIdProvider
from xcli.core.config import ClientConfig
from xcli.core.exceptions import XApiError, XNotFoundError
from xcli.models.auth import AccountInfo, CookieCredentials
from xcli.models.post import Post, PostMetrics, TimelinePage


class CurlCffiGraphQLClient:
    """Chrome同等のTLS/HTTP2フィンガープリントでX内部GraphQL APIと通信する本命クライアント"""

    def __init__(
        self,
        credentials: CookieCredentials,
        config: ClientConfig,
        *,
        registry: EndpointRegistry | None = None,
    ) -> None:
        self._creds = credentials
        self._config = config
        self._registry = registry or EndpointRegistry()
        self._user_agent = credentials.user_agent or config.default_user_agent

        self._session = curl_requests.Session(
            impersonate=config.impersonate,  # type: ignore[arg-type]
            timeout=config.timeout_sec,
        )
        for k, v in credentials.to_cookie_dict().items():
            self._session.cookies.set(k, v, domain=".x.com")

        self._tx_provider = TransactionIdProvider(self._fetch_raw_text)

    @property
    def backend_name(self) -> str:
        return "curl_gql"

    def verify_session(self) -> AccountInfo:
        """ログイン中セッションの有効性を検証し、AccountInfoを返す（twid未指定時にも対応）"""
        uid = self._creds.extract_user_id()
        if uid:
            data = self._gql_get(
                "UserByRestId",
                variables={"userId": uid, "withSafetyModeUserFields": True},
            )
            user_res = data.get("data", {}).get("user", {})
            info = parse_account_from_user_result(user_res)
            info.user_agent = self._user_agent
            return info

        # twid Cookie が無い場合（--manual で auth_token / ct0 のみ入力時）は settings.json から screen_name を取得
        settings_path = "/i/api/1.1/account/settings.json"
        settings = self._rest_get(f"https://x.com{settings_path}", sign_path=settings_path)
        screen_name = str(settings.get("screen_name") or "")
        if not screen_name:
            raise XApiError("アカウント設定から screen_name を取得できませんでした。")

        data = self._gql_get(
            "UserByScreenName",
            variables={"screen_name": screen_name, "withSafetyModeUserFields": True},
        )
        user_res = data.get("data", {}).get("user", {})
        info = parse_account_from_user_result(user_res)
        info.user_agent = self._user_agent
        return info

    def get_user_by_screen_name(self, screen_name: str) -> AccountInfo:
        clean = screen_name.strip().lstrip("@")
        if not clean:
            raise XNotFoundError("ユーザー名 (screen_name) を指定してください。")
        data = self._gql_get(
            "UserByScreenName",
            variables={"screen_name": clean, "withSafetyModeUserFields": True},
        )
        user_res = data.get("data", {}).get("user", {})
        result = user_res.get("result") if isinstance(user_res, dict) else None
        if not isinstance(result, dict) or not result:
            raise XNotFoundError(f"ユーザー @{clean} が見つかりません。")
        if result.get("__typename") == "UserUnavailable":
            reason = result.get("reason") or "利用不可"
            raise XNotFoundError(f"ユーザー @{clean} は取得できません ({reason})。")
        return parse_account_from_user_result(user_res)

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        media_entities: list[dict[str, Any]] = []
        if media_paths:
            for mp in media_paths:
                media_id = self._upload_media(mp)
                media_entities.append({"media_id": media_id, "tagged_users": []})

        variables: dict[str, Any] = {
            "tweet_text": text,
            "dark_request": False,
            "media": {
                "media_entities": media_entities,
                "possibly_sensitive": False,
            },
            "semantic_annotation_ids": [],
        }
        if reply_to_id:
            variables["reply"] = {
                "in_reply_to_tweet_id": reply_to_id,
                "exclude_reply_user_ids": [],
            }
        if quote_post_id:
            variables["attachment_url"] = f"https://x.com/i/status/{quote_post_id}"

        data = self._gql_post("CreateTweet", variables=variables)
        tweet_res = (
            data.get("data", {})
            .get("create_tweet", {})
            .get("tweet_results", {})
        )
        uid = self._creds.extract_user_id() or ""
        post = parse_tweet_result(tweet_res, fallback_account_id=uid)
        if not post:
            raise XApiError("投稿レスポンスから投稿IDを抽出できませんでした。")
        return post

    def delete_post(self, post_id: str) -> bool:
        variables = {"tweet_id": post_id, "dark_request": False}
        self._gql_post("DeleteTweet", variables=variables)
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

        data = self._gql_get("UserTweets", variables=variables)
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

        data = self._gql_get("Bookmarks", variables=variables)
        page = parse_timeline_response(data)
        page.posts = page.posts[:limit]
        return page

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        variables: dict[str, Any] = {
            "tweetId": post_id,
            "withCommunity": False,
            "includePromotedContent": False,
            "withVoice": False,
        }
        data = self._gql_get("TweetResultByRestId", variables=variables)
        tweet_res = data.get("data", {}).get("tweetResult", {})
        post = parse_tweet_result(tweet_res, fallback_account_id=self._creds.extract_user_id() or "")
        if not post:
            raise XNotFoundError(f"投稿 (ID: {post_id}) が見つからないか削除されています。")
        post.metrics.captured_at = datetime.now(UTC)
        return post, post.metrics

    def refresh_schema(self) -> bool:
        """Webビルド更新時に x.com/home と JSバンドルを再走査して queryId と transaction鍵を更新する"""
        try:
            self._tx_provider.initialize(force=True)
            home_html = self._tx_provider.last_home_html or self._fetch_raw_text("https://x.com/home")
            updated = self._registry.update_from_html_and_bundles(home_html, self._fetch_raw_text)
            return updated >= 0
        except Exception:
            return False

    # --- Internal HTTP helpers ---

    def _build_api_headers(self, method: str, path: str) -> dict[str, str]:
        # ct0 がレスポンスCookieでローテーションされた場合は最新値を優先
        latest_ct0 = self._session.cookies.get("ct0") or self._creds.ct0
        tx_id = self._tx_provider.generate(method, path)
        return {
            "authorization": f"Bearer {WEB_BEARER_TOKEN}",
            "x-csrf-token": latest_ct0,
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": "ja",
            "x-client-transaction-id": tx_id,
            "content-type": "application/json",
            "accept": "*/*",
            "origin": "https://x.com",
            "referer": "https://x.com/home",
            "user-agent": self._user_agent,
        }

    def _gql_get(self, operation: str, *, variables: dict[str, Any]) -> dict[str, Any]:
        path = self._registry.get_operation_path(operation)
        url = self._registry.get_operation_url(operation)
        params = {
            "variables": json.dumps(variables, separators=(",", ":")),
            "features": json.dumps(self._registry.features, separators=(",", ":")),
        }
        headers = self._build_api_headers("GET", path)
        resp = self._session.get(url, params=params, headers=headers)
        return self._handle_response(resp, is_graphql_endpoint=True)

    def _gql_post(self, operation: str, *, variables: dict[str, Any]) -> dict[str, Any]:
        path = self._registry.get_operation_path(operation)
        url = self._registry.get_operation_url(operation)
        qid = self._registry.query_ids[operation]
        payload = {
            "variables": variables,
            "features": self._registry.features,
            "queryId": qid,
        }
        headers = self._build_api_headers("POST", path)
        resp = self._session.post(url, json=payload, headers=headers)
        return self._handle_response(resp, is_graphql_endpoint=True)

    def _rest_get(self, url: str, *, sign_path: str) -> dict[str, Any]:
        headers = self._build_api_headers("GET", sign_path)
        resp = self._session.get(url, headers=headers)
        return self._handle_response(resp, is_graphql_endpoint=False)

    def _upload_media(self, file_path: Path) -> str:
        """upload.x.com の INIT / APPEND / FINALIZE チャンクプロトコルで画像・動画をアップロードする"""
        if not file_path.is_file():
            raise XApiError(f"添付メディアファイルが見つかりません: {file_path}")

        raw_bytes = file_path.read_bytes()
        total_bytes = len(raw_bytes)
        mime_type, _ = mimetypes.guess_type(str(file_path))
        mime_type = mime_type or "application/octet-stream"
        category = "tweet_video" if mime_type.startswith("video/") else "tweet_image"

        upload_url = "https://upload.x.com/i/media/upload.json"
        sign_path = "/i/media/upload.json"

        # 1. INIT
        init_headers = self._build_api_headers("POST", sign_path)
        init_headers.pop("content-type", None)
        init_resp = self._session.post(
            upload_url,
            params={
                "command": "INIT",
                "total_bytes": str(total_bytes),
                "media_type": mime_type,
                "media_category": category,
            },
            headers=init_headers,
        )
        init_data = self._handle_response(init_resp, is_graphql_endpoint=False)
        media_id = str(init_data.get("media_id_string") or "")
        if not media_id:
            raise XApiError("メディアアップロード(INIT)で media_id を取得できませんでした。")

        # 2. APPEND (4MB チャンク分割)
        chunk_size = 4 * 1024 * 1024
        from curl_cffi import CurlMime

        for seg_idx, offset in enumerate(range(0, total_bytes, chunk_size)):
            chunk = raw_bytes[offset : offset + chunk_size]
            mp = CurlMime()
            mp.addpart(
                name="media",
                content_type=mime_type,
                filename=file_path.name,
                data=chunk,
            )
            append_headers = self._build_api_headers("POST", sign_path)
            append_headers.pop("content-type", None)
            app_resp = self._session.post(
                upload_url,
                params={
                    "command": "APPEND",
                    "media_id": media_id,
                    "segment_index": str(seg_idx),
                },
                multipart=mp,
                headers=append_headers,
            )
            if app_resp.status_code >= 400:
                self._handle_response(app_resp, is_graphql_endpoint=False)

        # 3. FINALIZE
        fin_headers = self._build_api_headers("POST", sign_path)
        fin_headers.pop("content-type", None)
        fin_resp = self._session.post(
            upload_url,
            params={"command": "FINALIZE", "media_id": media_id},
            headers=fin_headers,
        )
        self._handle_response(fin_resp, is_graphql_endpoint=False)
        return media_id

    def _fetch_raw_text(self, url: str) -> str:
        resp = self._session.get(
            url,
            headers={
                "user-agent": self._user_agent,
                "accept": "text/html,application/xhtml+xml,application/javascript,*/*",
                "accept-language": "ja,en-US;q=0.9,en;q=0.8",
            },
        )
        if resp.status_code >= 400:
            raise XApiError(f"リソース取得失敗 ({url}): HTTP {resp.status_code}", http_status=resp.status_code)
        return resp.text

    @staticmethod
    def _handle_response(resp: Any, *, is_graphql_endpoint: bool) -> dict[str, Any]:
        body_text = resp.text or ""
        json_data: dict[str, Any] | None = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                json_data = parsed
        except Exception:
            json_data = None

        headers_dict = {str(k): str(v) for k, v in resp.headers.items()}
        classify_and_raise_http_error(
            resp.status_code,
            headers_dict,
            body_text,
            json_data,
            is_graphql_endpoint=is_graphql_endpoint,
        )
        return json_data or {}
