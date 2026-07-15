import base64
import gzip
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from pydantic import SecretStr

from app.config import Settings
from app.providers.base import ProviderDisabledError
from app.providers.chanmama import ChanmamaAccountState
from app.providers.chanmama_history import (
    ChanmamaHistoryProvider,
    HistoryFetchStatus,
)

_TEST_PROTOCOL_KEY = b"Kj7pQr4Df8s6tXbW"
_START = date(2026, 7, 7)
_END = date(2026, 7, 13)


class Tokens:
    def __init__(self, token: str | None = "token"):
        self.token = token

    async def get(self) -> str | None:
        return self.token

    async def set(self, token: str, ttl_seconds: int) -> None:
        self.token = token

    async def delete(self) -> None:
        self.token = None

    @asynccontextmanager
    async def lock(self) -> AsyncIterator[None]:
        yield


def history_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "chanmama_history_calls_enabled": True,
        "chanmama_username": "user",
        "chanmama_password": SecretStr("pass"),
        "chanmama_history_page_size": 2,
        "chanmama_history_max_pages": 100,
    }
    values.update(overrides)
    return Settings(**values)


def search_response(*, candidates: list[dict[str, Any]] | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "errCode": 0,
            "data": {
                "list": candidates
                if candidates is not None
                else [{"unique_id": "exact-id", "author_id": "author-7"}]
            },
        },
    )


def product_record(product_id: str, title: str = "商品") -> dict[str, Any]:
    return {
        # These upstream values are deliberately misleading and must never be used.
        "product_id": f"opaque-{product_id}",
        "promotion_id": "9999999999999999999",
        "product_title": title,
        "product_url": f"https://haohuo.jinritemai.com/views/product/item2?id={product_id}&x=1",
        "product_short_url": f"https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id={product_id}",
        "product_image": "https://example.test/image.jpg",
        "shop_id": 42,
        "shop_name": "店铺",
    }


def page_response(
    page: int,
    total_pages: int,
    records: list[dict[str, Any]],
    *,
    total_count: int | None = None,
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "errCode": 0,
            "data": {
                "list": records,
                "page_info": {
                    "page": page,
                    "totalPage": total_pages,
                    "totalCount": total_count if total_count is not None else len(records),
                },
            },
        },
    )


def encrypted_page_response(data: dict[str, Any]) -> httpx.Response:
    compressed = gzip.compress(json.dumps(data).encode())
    padder = padding.PKCS7(128).padder()
    padded = padder.update(compressed) + padder.finalize()
    encryptor = Cipher(algorithms.AES(_TEST_PROTOCOL_KEY), modes.ECB()).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return httpx.Response(
        200,
        json={
            "errCode": 0,
            "data": {
                "is_encrypt": True,
                "data": base64.b64encode(ciphertext).decode(),
            },
        },
    )


@pytest.mark.asyncio
async def test_fetches_every_declared_page_and_uses_only_url_product_id() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response(
                candidates=[
                    {"nickname": "exact-id", "unique_id": "other", "author_id": "wrong"},
                    {"unique_id": "exact-id", "author_id": "author-7"},
                ]
            )
        page = int(request.url.params["page"])
        requested_pages.append(page)
        assert request.url.params["author_id"] == "author-7"
        assert request.url.params["start_date"] == "2026-07-07"
        assert request.url.params["end_date"] == "2026-07-13"
        assert request.url.params["is_new_corp"] == "0"
        return page_response(
            page,
            3,
            [product_record(f"000000000000000000{page}", f"商品{page}")],
            total_count=3,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.COMPLETE
    assert requested_pages == [1, 2, 3]
    assert [product.douyin_product_id for product in result.products] == [
        "0000000000000000001",
        "0000000000000000002",
        "0000000000000000003",
    ]
    assert result.products[0].source_url_field == "product_url"
    assert result.products[0].shop_id == "42"
    assert result.pages_fetched == 3
    assert result.declared_total_pages == 3
    assert result.reported_total_count == 3
    assert result.warnings == ()


@pytest.mark.asyncio
async def test_total_page_drift_fetches_expanded_range_but_is_partial() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        requested_pages.append(page)
        total_pages = 2 if page == 1 else 3
        return page_response(page, total_pages, [product_record(str(100 + page))])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert requested_pages == [1, 2, 3]
    assert result.status == HistoryFetchStatus.PARTIAL
    assert result.declared_total_pages == 3
    assert "TOTAL_PAGE_CHANGED:2" in result.warnings


@pytest.mark.asyncio
async def test_repeated_page_is_detected_and_never_reported_complete() -> None:
    repeated = [product_record("3827976174177484956")]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        return page_response(page, 3, repeated, total_count=3)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.PARTIAL
    assert result.pages_fetched == 2
    assert result.warnings == ("REPEATED_PAGE:2",)
    assert len(result.products) == 1


@pytest.mark.asyncio
async def test_early_empty_page_is_flagged_but_later_pages_are_still_collected() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        requested_pages.append(page)
        records = [] if page == 2 else [product_record(str(200 + page))]
        return page_response(page, 3, records, total_count=2)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert requested_pages == [1, 2, 3]
    assert result.status == HistoryFetchStatus.PARTIAL
    assert "EARLY_EMPTY_PAGE:2" in result.warnings
    assert [product.douyin_product_id for product in result.products] == ["201", "203"]


@pytest.mark.asyncio
async def test_max_pages_fuse_returns_partial_even_when_no_products_were_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        return page_response(page, 5, [], total_count=0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(chanmama_history_max_pages=2),
            token_store=Tokens(),
            client=client,
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.PARTIAL
    assert result.products == ()
    assert result.pages_fetched == 2
    assert "MAX_PAGES_EXCEEDED" in result.warnings


@pytest.mark.asyncio
async def test_internal_product_and_promotion_ids_cannot_create_a_match() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        return page_response(
            1,
            1,
            [
                {
                    "product_id": "3827976174177484956",
                    "promotion_id": "3790843536421814430",
                    "product_title": "无可验证商品链接",
                    "product_url": "https://example.test/product?promotion_id=3827976174177484956",
                }
            ],
            total_count=1,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.PARTIAL
    assert result.products == ()
    assert result.warnings == ("PRODUCT_RECORD_INVALID:1:1",)


@pytest.mark.asyncio
async def test_short_url_id_is_used_and_encrypted_response_is_supported() -> None:
    record = product_record("3790843536421814430")
    record["product_url"] = "https://example.test/product?promotion_id=123"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        return encrypted_page_response(
            {
                "list": [record],
                "page_info": {"page": 1, "totalPage": 1, "totalCount": 1},
            }
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.COMPLETE
    assert result.encrypted_pages == 1
    assert result.products[0].douyin_product_id == "3790843536421814430"
    assert result.products[0].source_url_field == "product_short_url"


@pytest.mark.asyncio
async def test_first_page_contract_error_is_parse_error_not_empty_complete() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        return httpx.Response(
            200,
            json={"errCode": 0, "data": {"list": [], "page_info": {"page": 1}}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.PARSE_ERROR
    assert result.products == ()
    assert result.pages_fetched == 0


@pytest.mark.asyncio
async def test_missing_exact_douyin_identity_is_not_covered() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: search_response(
                candidates=[{"nickname": "exact-id", "unique_id": "other", "author_id": "a"}]
            )
        )
    )
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END)
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.NOT_COVERED
    assert result.author_id is None


@pytest.mark.asyncio
async def test_disabled_history_provider_fails_closed() -> None:
    provider = ChanmamaHistoryProvider(
        Settings(
            chanmama_username="user",
            chanmama_password=SecretStr("pass"),
            chanmama_history_calls_enabled=False,
        ),
        token_store=Tokens(),
    )
    with pytest.raises(ProviderDisabledError):
        await provider.fetch("exact-id", _START, _END)


def test_zero_accounts_are_an_observable_runtime_state() -> None:
    settings = Settings(
        chanmama_history_calls_enabled=True,
        chanmama_username="",
        chanmama_password=SecretStr(""),
        chanmama_accounts_json=SecretStr("[]"),
    )
    provider = ChanmamaHistoryProvider(settings)
    assert provider.account_ids == ()


class Health:
    def __init__(self) -> None:
        self.failures: list[tuple[str, ChanmamaAccountState, int]] = []

    async def failure_status(self, account_id: str) -> ChanmamaAccountState | None:
        del account_id
        return None

    async def mark_failure(
        self, account_id: str, status: ChanmamaAccountState, ttl_seconds: int
    ) -> None:
        self.failures.append((account_id, status, ttl_seconds))

    async def mark_success(self, account_id: str) -> None:
        del account_id

    async def snapshot(self, account_id: str) -> dict[str, Any]:
        return {"account_id": account_id, "state": "HEALTHY"}


def pool_history_settings() -> Settings:
    return Settings(
        chanmama_history_calls_enabled=True,
        chanmama_history_page_size=2,
        chanmama_accounts_json=SecretStr(
            json.dumps(
                [
                    {
                        "accountId": "account-a",
                        "username": "user-a",
                        "password": "pass-a",
                    },
                    {
                        "accountId": "account-b",
                        "username": "user-b",
                        "password": "pass-b",
                    },
                ]
            )
        ),
    )


@pytest.mark.asyncio
async def test_mid_pagination_429_switches_account_and_restarts_at_page_one() -> None:
    calls: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        account = request.headers["authorization"].removeprefix("token-")
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        calls.append((account, page))
        if account == "account-a" and page == 2:
            return httpx.Response(429, headers={"Retry-After": "17"})
        return page_response(page, 2, [product_record(f"{account[-1] == 'b' and 9 or 8}{page}")])

    health = Health()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        provider = ChanmamaHistoryProvider(
            pool_history_settings(),
            token_store_factory=lambda account_id: Tokens(f"token-{account_id}"),
            health_store=health,
            client=client,
        )
        result = await provider.fetch(
            "exact-id", _START, _END, preferred_account_id="account-a"
        )
    finally:
        await client.aclose()

    assert calls == [
        ("account-a", 1),
        ("account-a", 2),
        ("account-b", 1),
        ("account-b", 2),
    ]
    assert result.status == HistoryFetchStatus.COMPLETE
    assert result.account_id == "account-b"
    assert health.failures[0][0:2] == (
        "account-a\0" + provider.accounts[0].credential_version,
        ChanmamaAccountState.RATE_LIMITED,
    )
    assert health.failures[0][2] >= 17


@pytest.mark.asyncio
async def test_exhausted_failover_preserves_partial_positive_evidence() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        if page == 1:
            return page_response(1, 2, [product_record("3827976174177484956")])
        return httpx.Response(503)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            pool_history_settings(),
            token_store_factory=lambda account_id: Tokens(f"token-{account_id}"),
            health_store=Health(),
            client=client,
        ).fetch("exact-id", _START, _END, preferred_account_id="account-a")
    finally:
        await client.aclose()

    assert result.status == HistoryFetchStatus.PARTIAL
    assert result.products[0].douyin_product_id == "3827976174177484956"
    assert "ACCOUNT_FAILOVER_EXHAUSTED" in result.warnings


@pytest.mark.asyncio
async def test_successful_pages_invoke_lease_heartbeat() -> None:
    heartbeats: list[tuple[int, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/author/search"):
            return search_response()
        page = int(request.url.params["page"])
        return page_response(page, 2, [product_record(str(700 + page))])

    async def heartbeat(page: int, account_id: str) -> bool:
        heartbeats.append((page, account_id))
        return True

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await ChanmamaHistoryProvider(
            history_settings(), token_store=Tokens(), client=client
        ).fetch("exact-id", _START, _END, page_heartbeat=heartbeat)
    finally:
        await client.aclose()
    assert result.status == HistoryFetchStatus.COMPLETE
    assert [page for page, _account_id in heartbeats] == [1, 2]
    assert {account_id for _page, account_id in heartbeats} == {result.account_id}
