"""GraphQLエラー分類・Tweet/Timelineパーサー・動的queryId更新の単体テスト"""

from __future__ import annotations

from pathlib import Path

import pytest

from xcli.clients.curl_gql.endpoints import EndpointRegistry
from xcli.clients.curl_gql.parser import (
    classify_and_raise_http_error,
    parse_timeline_response,
    parse_tweet_result,
)
from xcli.core.exceptions import (
    XAccountLockedError,
    XAuthExpiredError,
    XNotFoundError,
    XRateLimitError,
    XSchemaChangedError,
)


def test_classify_http_and_graphql_errors() -> None:
    with pytest.raises(XAuthExpiredError):
        classify_and_raise_http_error(401, {}, "Unauthorized", None)

    # 403 code 326 -> アカウントロック
    with pytest.raises(XAccountLockedError):
        classify_and_raise_http_error(
            403,
            {},
            "",
            {"errors": [{"code": 326, "message": "To protect our users from spam..."}]},
        )

    # 403 code 353 -> CSRF不整合は再認証扱い
    with pytest.raises(XAuthExpiredError):
        classify_and_raise_http_error(
            403,
            {},
            "",
            {"errors": [{"code": 353, "message": "This request requires a matching csrf cookie and header."}]},
        )

    # 429 + x-rate-limit-reset
    with pytest.raises(XRateLimitError) as rl_exc:
        classify_and_raise_http_error(
            429,
            {"x-rate-limit-reset": "1800000000"},
            "Rate limit",
            None,
        )
    assert rl_exc.value.reset_at is not None

    # 2026年特有の GraphQL エンドポイント空404 -> スキーマ変更として検知
    with pytest.raises(XSchemaChangedError):
        classify_and_raise_http_error(404, {}, "", None, is_graphql_endpoint=True)

    # 200 + GraphQL code 144 -> 削除済みツイート
    with pytest.raises(XNotFoundError):
        classify_and_raise_http_error(
            200,
            {},
            "",
            {"errors": [{"code": 144, "message": "No status found with that ID."}]},
        )


def test_parse_tweet_and_timeline_with_visibility_wrapper() -> None:
    sample_tweet = {
        "result": {
            "__typename": "TweetWithVisibilityResults",
            "tweet": {
                "rest_id": "1888888888888888888",
                "core": {
                    "user_results": {
                        "result": {
                            "rest_id": "12345",
                            "legacy": {"screen_name": "dev_user", "name": "Dev"},
                        }
                    }
                },
                "views": {"count": "1520"},
                "legacy": {
                    "created_at": "Sun Dec 13 12:00:00 +0000 2026",
                    "full_text": "テスト投稿です",
                    "favorite_count": 25,
                    "retweet_count": 4,
                    "reply_count": 2,
                    "quote_count": 1,
                    "bookmark_count": 7,
                },
            },
        }
    }
    post = parse_tweet_result(sample_tweet)
    assert post is not None
    assert post.post_id == "1888888888888888888"
    assert post.account_id == "12345"
    assert post.screen_name == "dev_user"
    assert post.content == "テスト投稿です"
    assert post.metrics.impression_count == 1520
    assert post.metrics.like_count == 25
    assert post.metrics.bookmark_count == 7

    timeline_payload = {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {
                            "instructions": [
                                {
                                    "type": "TimelineAddEntries",
                                    "entries": [
                                        {
                                            "entryId": "tweet-1888888888888888888",
                                            "content": {
                                                "itemContent": {"tweet_results": sample_tweet}
                                            },
                                        },
                                        {
                                            "entryId": "cursor-bottom-1",
                                            "content": {
                                                "cursorType": "Bottom",
                                                "value": "DAABCgABG...",
                                            },
                                        },
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        }
    }
    page = parse_timeline_response(timeline_payload)
    assert len(page.posts) == 1
    assert page.posts[0].post_id == "1888888888888888888"
    assert page.next_cursor == "DAABCgABG..."


def test_endpoint_registry_dynamic_bundle_update(tmp_path: Path) -> None:
    cache_file = tmp_path / "gql_endpoints.json"
    reg = EndpointRegistry(cache_file)

    fake_html = '<script src="https://abs.twimg.com/responsive-web/client-web/main.9999abcd.js"></script>'
    fake_js = (
        'e.exports={queryId:"NEW_CREATE_TWEET_ID_12345",operationName:"CreateTweet",operationType:"mutation"};'
        'e.exports={queryId:"NEW_USER_TWEETS_ID_67890",operationName:"UserTweets",operationType:"query"};'
    )

    updated = reg.update_from_html_and_bundles(fake_html, lambda _url: fake_js)
    assert updated == 2
    assert reg.query_ids["CreateTweet"] == "NEW_CREATE_TWEET_ID_12345"
    assert reg.query_ids["UserTweets"] == "NEW_USER_TWEETS_ID_67890"

    # 再ロード時も永続化キャッシュから復元されることを確認
    reg2 = EndpointRegistry(cache_file)
    assert reg2.query_ids["CreateTweet"] == "NEW_CREATE_TWEET_ID_12345"
