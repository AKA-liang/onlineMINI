import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.config import Settings
from app.providers.chanmama import ChanmamaProvider, RedisTokenStore


class Tokens:
    def __init__(self, token: str | None = "token") -> None:
        self.token = token
        self.ttls: list[int] = []

    async def get(self) -> str | None:
        return self.token

    async def set(self, token: str, ttl_seconds: int) -> None:
        self.token = token
        self.ttls.append(ttl_seconds)

    async def delete(self) -> None:
        self.token = None

    @asynccontextmanager
    async def lock(self) -> AsyncIterator[None]:
        yield


def pool_settings() -> Settings:
    return Settings(
        chanmama_accounts_json=SecretStr(
            json.dumps(
                [
                    {
                        "accountId": "account-b",
                        "username": "user-b",
                        "password": "password-b",
                        "credentialVersion": 3,
                        "maxQps": 1.5,
                        "maxConcurrency": 4,
                    },
                    {
                        "account_id": "account-a",
                        "username": "user-a",
                        "password": "password-a",
                        "credential_version": 2,
                        "max_qps": 2,
                        "max_concurrency": 3,
                    },
                    {
                        "accountId": "disabled",
                        "enabled": False,
                    },
                ]
            )
        )
    )


def test_pool_supports_delivery_shape_and_ignores_disabled_accounts() -> None:
    provider = ChanmamaProvider(
        pool_settings(), token_store_factory=lambda account_id: Tokens(f"token-{account_id}")
    )
    assert provider.account_ids == ("account-a", "account-b")
    assert provider.accounts[0].credential_version == "2"
    assert provider.accounts[0].max_qps == 2
    assert provider.accounts[1].max_concurrency == 4


@pytest.mark.asyncio
async def test_disabled_accounts_remain_visible_to_operations_health() -> None:
    provider = ChanmamaProvider(
        pool_settings(), token_store_factory=lambda account_id: Tokens(f"token-{account_id}")
    )

    health = await provider.account_health()

    disabled = next(item for item in health if item["account_id"] == "disabled")
    assert disabled["enabled"] is False
    assert disabled["state"] == "DISABLED"


def test_health_namespace_changes_with_credential_version() -> None:
    provider = ChanmamaProvider(
        pool_settings(), token_store_factory=lambda account_id: Tokens(f"token-{account_id}")
    )

    assert provider._health_subject("account-a") == "account-a\0" + "2"


def test_account_routing_is_stable_and_preferred_account_wins() -> None:
    provider = ChanmamaProvider(
        pool_settings(), token_store_factory=lambda account_id: Tokens(f"token-{account_id}")
    )
    assert provider.primary_account_id("Exact-ID") == provider.primary_account_id("exact-id")
    assert provider._stable_order("exact-id", "account-b")[0] == "account-b"


def test_token_namespace_changes_with_credential_version() -> None:
    redis = object()
    old = RedisTokenStore(redis, "account-a", credential_version="1")  # type: ignore[arg-type]
    new = RedisTokenStore(redis, "account-a", credential_version="2")  # type: ignore[arg-type]
    assert old.key != new.key
    assert old.client_id_key != new.client_id_key


@pytest.mark.asyncio
@pytest.mark.parametrize("milliseconds", [False, True])
async def test_token_refresh_accepts_epoch_seconds_and_milliseconds(milliseconds: bool) -> None:
    expires_at = int(time.time()) + 7200
    expires = expires_at * 1000 if milliseconds else expires_at
    tokens = Tokens(None)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/access/token"
        return httpx.Response(
            200,
            json={"errCode": 0, "data": {"token": "fresh", "expire_time": expires}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        provider = ChanmamaProvider(
            Settings(
                chanmama_username="user",
                chanmama_password=SecretStr("pass"),
                chanmama_account_id="legacy",
            ),
            token_store=tokens,
            client=client,
        )
        token = await provider._providers["legacy"]._login()
    finally:
        await client.aclose()
    assert token == "fresh"
    assert 6800 <= tokens.ttls[0] <= 6900


def test_invalid_account_limits_are_rejected() -> None:
    encoded = json.dumps(
        [
            {
                "accountId": "account-a",
                "username": "user",
                "password": "pass",
                "maxConcurrency": 0,
            }
        ]
    )
    with pytest.raises(ValidationError, match="maxConcurrency"):
        Settings(chanmama_accounts_json=SecretStr(encoded))
