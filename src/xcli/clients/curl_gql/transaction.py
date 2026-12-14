"""2026年必須の x-client-transaction-id ヘッダ生成マネージャー"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable

import bs4
from x_client_transaction import ClientTransaction
from x_client_transaction.utils import get_ondemand_file_url


class TransactionIdProvider:
    """x.com のホームページHTMLと ondemand.s スクリプトから x-client-transaction-id を算出する"""

    def __init__(self, fetch_html_fn: Callable[[str], str]) -> None:
        self._fetch_html = fetch_html_fn
        self._client_tx: ClientTransaction | None = None
        self._last_home_html: str | None = None

    @property
    def last_home_html(self) -> str | None:
        return self._last_home_html

    def initialize(self, *, force: bool = False) -> None:
        if self._client_tx is not None and not force:
            return
        home_html = self._fetch_html("https://x.com/home")
        self._last_home_html = home_html
        home_soup = bs4.BeautifulSoup(home_html, "html.parser")
        ondemand_url = get_ondemand_file_url(response=home_soup)
        ondemand_js = self._fetch_html(ondemand_url)
        self._client_tx = ClientTransaction(
            home_page_response=home_soup,
            ondemand_file_response=ondemand_js,
        )

    def generate(self, method: str, path: str) -> str:
        """指定HTTPメソッドとパス (例: '/i/api/graphql/.../CreateTweet') に対する署名IDを返す"""
        try:
            self.initialize()
            assert self._client_tx is not None
            return self._client_tx.generate_transaction_id(method=method.upper(), path=path)
        except Exception:
            # 初期化前にX側DOMが変化した場合のフォールバック乱数トークン
            return base64.b64encode(os.urandom(48)).decode("ascii").rstrip("=")
