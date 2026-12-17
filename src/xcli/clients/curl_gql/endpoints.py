"""X Webバンドルからの GraphQL queryId / features 管理と動的自己修復キャッシュ"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xcli.core.config import get_gql_cache_path

# x.com Webクライアント共通の公開OAuth2 Bearerトークン（認証本体は auth_token + ct0 Cookie が担う）
WEB_BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

# ベースライン queryId（Webビルド更新で404になった場合は refresh_from_web_bundles で自動更新される）
DEFAULT_QUERY_IDS: dict[str, str] = {
    "Viewer": "okNaf-6AQWu2DD2H_MAoVw",
    "UserByRestId": "tD8zKvQzwY3kdx5yz6YmOw",
    "UserByScreenName": "1VOOyvKkiI3FMmkeDNxM9A",
    "CreateTweet": "xT36w0XM3A8jDynpkram2A",
    "DeleteTweet": "VaenaVgh5q5ih7kvyVjgtg",
    "UserTweets": "E3opETHurmVJflFsUBVuUQ",
    "Bookmarks": "fjf5b5Lu82lYMSBRhppK2g",
    "TweetResultByRestId": "zAz9764BcLZOJ0JU2wrd1A",
    "TweetDetail": "_8aYOgEDz35BrBcBal1-_w",
}

# GraphQL エンドポイントが要求する共通 feature flags
DEFAULT_GQL_FEATURES: dict[str, bool] = {
    "articles_preview_enabled": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "communities_web_enable_tweet_community_results_fetch": True,
    "creator_subscriptions_quote_tweet_preview_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "payments_enabled": False,
    "premium_content_api_read_enabled": False,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": True,
    "responsive_web_grok_image_annotation_enabled": True,
    "responsive_web_grok_share_attachment_enabled": True,
    "responsive_web_grok_show_grok_translated_post": False,
    "responsive_web_jetfuel_frame": False,
    "responsive_web_media_download_video_enabled": False,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "rweb_tipjar_consumption_enabled": True,
    "rweb_video_screen_enabled": False,
    "standardized_nudges_misinfo": True,
    "tweet_awards_web_tipping_enabled": False,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "verified_phone_label_enabled": False,
    "view_counts_everywhere_api_enabled": True,
}

_SCRIPT_SRC_RE = re.compile(
    r'https://abs\.twimg\.com/responsive-web/client-web/[A-Za-z0-9._~-]+\.js'
)
_OPERATION_RE = re.compile(
    r'queryId\s*:\s*"([A-Za-z0-9_-]{15,40})"\s*,\s*operationName\s*:\s*"([A-Za-z0-9_]+)"'
)


class EndpointRegistry:
    """GraphQL queryId と features を保持し、~/.xcli/gql_endpoints.json に永続キャッシュする"""

    def __init__(self, cache_path: Path | None = None) -> None:
        self.cache_path = cache_path or get_gql_cache_path()
        self.query_ids: dict[str, str] = dict(DEFAULT_QUERY_IDS)
        self.features: dict[str, bool] = dict(DEFAULT_GQL_FEATURES)
        self._load_cache()

    def get_operation_path(self, operation_name: str) -> str:
        qid = self.query_ids.get(operation_name)
        if not qid:
            raise KeyError(f"未登録のGraphQLオペレーションです: {operation_name}")
        return f"/i/api/graphql/{qid}/{operation_name}"

    def get_operation_url(self, operation_name: str) -> str:
        return f"https://x.com{self.get_operation_path(operation_name)}"

    def update_from_html_and_bundles(self, home_html: str, fetch_text_fn: Any) -> int:
        """x.com HTML内の client-web JSバンドルから最新の queryId マップを抽出して保存する"""
        script_urls = list(dict.fromkeys(_SCRIPT_SRC_RE.findall(home_html)))
        # main.*.js や api.*.js を優先的に走査（最大5ファイルに抑えて余計な通信を防ぐ）
        prioritized = sorted(
            script_urls,
            key=lambda u: (0 if "/main." in u else 1 if "api" in u else 2),
        )[:5]

        updated = 0
        for url in prioritized:
            try:
                js_code = fetch_text_fn(url)
            except Exception:
                continue
            for qid, op_name in _OPERATION_RE.findall(js_code):
                if op_name in DEFAULT_QUERY_IDS and self.query_ids.get(op_name) != qid:
                    self.query_ids[op_name] = qid
                    updated += 1
                elif op_name in DEFAULT_QUERY_IDS:
                    self.query_ids[op_name] = qid

        if updated > 0 or not self.cache_path.exists():
            self._save_cache()
        return updated

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            cached_qids = data.get("query_ids", {})
            if isinstance(cached_qids, dict):
                for k, v in cached_qids.items():
                    if isinstance(k, str) and isinstance(v, str) and v:
                        self.query_ids[k] = v
            cached_features = data.get("features", {})
            if isinstance(cached_features, dict):
                for k, v in cached_features.items():
                    if isinstance(k, str) and isinstance(v, bool):
                        self.features[k] = v
        except Exception:
            pass

    def _save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.now(UTC).isoformat(),
            "query_ids": self.query_ids,
            "features": self.features,
        }
        self.cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
