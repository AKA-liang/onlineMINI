from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

import httpx
from pydantic import SecretStr
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import Settings, get_settings
from app.metrics import record_chanmama_account_state
from app.providers.base import ProviderDisabledError

API_BASE = "https://api-service.chanmama.com"
WEB_BASE = "https://www.chanmama.com"
CLIENT_HASH = "8a619f192888d54c8157895f1988c9939fc09927"


class ChanmamaAccountState(StrEnum):
    HEALTHY = "HEALTHY"
    AUTH_ERROR = "AUTH_ERROR"
    AUTH_BLOCKED = "AUTH_BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"


@dataclass(frozen=True, slots=True)
class ChanmamaAccount:
    account_id: str
    username: str
    password: SecretStr
    credential_version: str = "1"
    enabled: bool = True
    max_qps: float = 2.0
    max_concurrency: int = 2


class ChanmamaAuthenticationError(PermissionError):
    def __init__(self, message: str, *, blocked: bool = False) -> None:
        super().__init__(message)
        self.blocked = blocked


class TokenStore(Protocol):
    async def get(self) -> str | None: ...

    async def set(self, token: str, ttl_seconds: int) -> None: ...

    async def delete(self) -> None: ...

    def lock(self) -> AbstractAsyncContextManager[Any]: ...


class AccountHealthStore(Protocol):
    async def failure_status(self, account_id: str) -> ChanmamaAccountState | None: ...

    async def mark_failure(
        self, account_id: str, status: ChanmamaAccountState, ttl_seconds: int
    ) -> None: ...

    async def mark_success(self, account_id: str) -> None: ...

    async def snapshot(self, account_id: str) -> dict[str, Any]: ...


class AccountRequestLimiter(Protocol):
    def limit(self, account: ChanmamaAccount) -> AbstractAsyncContextManager[None]: ...


class NullAccountHealthStore:
    async def failure_status(self, account_id: str) -> ChanmamaAccountState | None:
        del account_id
        return None

    async def mark_failure(
        self, account_id: str, status: ChanmamaAccountState, ttl_seconds: int
    ) -> None:
        del account_id, status, ttl_seconds

    async def mark_success(self, account_id: str) -> None:
        del account_id

    async def snapshot(self, account_id: str) -> dict[str, Any]:
        return {"account_id": account_id, "state": ChanmamaAccountState.HEALTHY.value}


class NullAccountRequestLimiter:
    @asynccontextmanager
    async def limit(self, account: ChanmamaAccount) -> AsyncIterator[None]:
        del account
        yield


class RedisTokenStore:
    """Per-account token/client identity isolated by credential version."""

    def __init__(
        self,
        redis: Redis,
        account_id: str,
        *,
        credential_version: str = "1",
        lock_timeout_seconds: int = 45,
    ) -> None:
        namespace = f"{account_id}\0{credential_version}"
        suffix = hashlib.sha256(namespace.encode()).hexdigest()[:16]
        self.redis = redis
        self.key = f"onlinemini:chanmama:token:{suffix}"
        self.lock_key = f"{self.key}:refresh"
        self.client_id_key = f"{self.key}:client-id"
        self.lock_timeout_seconds = lock_timeout_seconds

    async def get(self) -> str | None:
        value = await self.redis.get(self.key)
        return value.decode() if isinstance(value, bytes) else value

    async def set(self, token: str, ttl_seconds: int) -> None:
        await self.redis.set(self.key, token, ex=max(60, ttl_seconds))

    async def delete(self) -> None:
        await self.redis.delete(self.key)

    def lock(self) -> AbstractAsyncContextManager[Any]:
        return self.redis.lock(
            self.lock_key,
            timeout=self.lock_timeout_seconds,
            blocking_timeout=self.lock_timeout_seconds,
        )

    async def get_client_id(self) -> str:
        value = await self.redis.get(self.client_id_key)
        if value:
            return value.decode() if isinstance(value, bytes) else str(value)
        candidate = uuid.uuid4().hex
        await self.redis.set(self.client_id_key, candidate, nx=True)
        stored = await self.redis.get(self.client_id_key)
        if not stored:  # pragma: no cover - Redis invariant
            raise RuntimeError("Chanmama client identity was not persisted")
        return stored.decode() if isinstance(stored, bytes) else str(stored)


class RedisAccountHealthStore:
    """Cross-worker cooldown plus non-secret account health counters."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    @staticmethod
    def _suffix(account_id: str) -> str:
        return hashlib.sha256(account_id.encode()).hexdigest()[:16]

    @classmethod
    def _status_key(cls, account_id: str) -> str:
        return f"onlinemini:chanmama:health:{cls._suffix(account_id)}"

    @classmethod
    def _metrics_key(cls, account_id: str) -> str:
        return f"onlinemini:chanmama:health-metrics:{cls._suffix(account_id)}"

    async def failure_status(self, account_id: str) -> ChanmamaAccountState | None:
        value = await self.redis.get(self._status_key(account_id))
        if value is None:
            return None
        decoded = value.decode() if isinstance(value, bytes) else str(value)
        try:
            state = ChanmamaAccountState(decoded)
        except ValueError:
            await self.redis.delete(self._status_key(account_id))
            return None
        return None if state == ChanmamaAccountState.HEALTHY else state

    async def mark_failure(
        self, account_id: str, status: ChanmamaAccountState, ttl_seconds: int
    ) -> None:
        ttl = max(5, ttl_seconds)
        now = datetime.now(UTC)
        pipeline = self.redis.pipeline(transaction=True)
        if status == ChanmamaAccountState.AUTH_BLOCKED:
            # Captcha, account freeze and expired credentials require human
            # intervention. The caller namespaces account_id by credential
            # version, so rotating credentials releases this persistent block.
            pipeline.set(self._status_key(account_id), status.value)
            cooldown_until = "0"
        else:
            pipeline.set(self._status_key(account_id), status.value, ex=ttl)
            cooldown_until = str(now.timestamp() + ttl)
        metrics_key = self._metrics_key(account_id)
        pipeline.hset(
            metrics_key,
            mapping={
                "last_failure_at": now.isoformat(),
                "last_failure_state": status.value,
                "cooldown_until": cooldown_until,
            },
        )
        pipeline.hincrby(metrics_key, f"{status.value.casefold()}_count", 1)
        await pipeline.execute()

    async def mark_success(self, account_id: str) -> None:
        pipeline = self.redis.pipeline(transaction=True)
        pipeline.delete(self._status_key(account_id))
        pipeline.hset(
            self._metrics_key(account_id),
            mapping={
                "last_success_at": datetime.now(UTC).isoformat(),
                "cooldown_until": "0",
            },
        )
        await pipeline.execute()

    async def snapshot(self, account_id: str) -> dict[str, Any]:
        status = await self.failure_status(account_id)
        values = await self.redis.hgetall(self._metrics_key(account_id))  # type: ignore[misc]
        decoded = {
            (key.decode() if isinstance(key, bytes) else str(key)): (
                value.decode() if isinstance(value, bytes) else str(value)
            )
            for key, value in values.items()
        }
        return {
            "account_id": account_id,
            # Historical failures stay in the counters, but an expired
            # cooldown is no longer presented as a current outage.
            "state": (
                status.value if status is not None else ChanmamaAccountState.HEALTHY.value
            ),
            "cooldown_active": status is not None,
            **decoded,
        }


class RedisAccountRequestLimiter:
    """Distributed concurrency slots and a conservative per-account QPS gate."""

    _ACQUIRE_SLOT = """
local now = tonumber(ARGV[1])
local expires = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local token = ARGV[4]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < limit then
  redis.call('ZADD', KEYS[1], expires, token)
  redis.call('PEXPIRE', KEYS[1], math.max(1000, expires - now + 1000))
  return 1
end
return 0
"""

    def __init__(self, redis: Redis, *, acquire_timeout_seconds: float = 30.0) -> None:
        self.redis = redis
        self.acquire_timeout_seconds = acquire_timeout_seconds

    @staticmethod
    def _keys(account_id: str) -> tuple[str, str]:
        suffix = hashlib.sha256(account_id.encode()).hexdigest()[:16]
        return (
            f"onlinemini:chanmama:limit:{suffix}:concurrency",
            f"onlinemini:chanmama:limit:{suffix}:qps",
        )

    async def _acquire_concurrency(self, account: ChanmamaAccount, token: str) -> str:
        concurrency_key, _ = self._keys(account.account_id)
        deadline = time.monotonic() + self.acquire_timeout_seconds
        lease_ms = max(5_000, int(self.acquire_timeout_seconds * 2_000))
        while True:
            now_ms = int(time.time() * 1000)
            acquired = await self.redis.eval(
                self._ACQUIRE_SLOT,
                1,
                concurrency_key,
                str(now_ms),
                str(now_ms + lease_ms),
                str(account.max_concurrency),
                token,
            )  # type: ignore[misc]
            if int(acquired or 0) == 1:
                return concurrency_key
            if time.monotonic() >= deadline:
                raise TimeoutError("Chanmama account concurrency limit wait timed out")
            await asyncio.sleep(0.05 + random.uniform(0, 0.05))

    async def _wait_qps(self, account: ChanmamaAccount, token: str) -> None:
        _, qps_key = self._keys(account.account_id)
        interval_ms = max(1, math.ceil(1000 / account.max_qps))
        deadline = time.monotonic() + self.acquire_timeout_seconds
        while True:
            acquired = await self.redis.set(qps_key, token, nx=True, px=interval_ms)
            if acquired:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Chanmama account QPS limit wait timed out")
            remaining_ms = await self.redis.pttl(qps_key)
            wait_seconds = max(0.01, min(1.0, max(0, remaining_ms) / 1000))
            await asyncio.sleep(wait_seconds + random.uniform(0, min(0.05, wait_seconds)))

    @asynccontextmanager
    async def limit(self, account: ChanmamaAccount) -> AsyncIterator[None]:
        token = uuid.uuid4().hex
        concurrency_key = await self._acquire_concurrency(account, token)
        try:
            await self._wait_qps(account, token)
            yield
        finally:
            await self.redis.zrem(concurrency_key, token)


TokenStoreFactory = Callable[[str], TokenStore]


def _item_value(item: dict[str, Any], camel: str, snake: str, default: Any) -> Any:
    return item[camel] if camel in item else item.get(snake, default)


def _accounts_from_settings(settings: Settings) -> tuple[ChanmamaAccount, ...]:
    encoded = settings.chanmama_accounts_json.get_secret_value().strip()
    if encoded:
        payload = json.loads(encoded)
        accounts: list[ChanmamaAccount] = []
        for item in payload:
            enabled = bool(_item_value(item, "enabled", "enabled", True))
            accounts.append(
                ChanmamaAccount(
                    account_id=str(_item_value(item, "accountId", "account_id", "")).strip(),
                    username=str(item.get("username") or "").strip(),
                    password=SecretStr(str(item.get("password") or "")),
                    credential_version=str(
                        _item_value(item, "credentialVersion", "credential_version", "1")
                    ).strip()
                    or "1",
                    enabled=enabled,
                    max_qps=float(
                        _item_value(
                            item,
                            "maxQps",
                            "max_qps",
                            settings.chanmama_account_default_max_qps,
                        )
                    ),
                    max_concurrency=int(
                        _item_value(
                            item,
                            "maxConcurrency",
                            "max_concurrency",
                            settings.chanmama_account_default_max_concurrency,
                        )
                    ),
                )
            )
        return tuple(accounts)
    username = settings.chanmama_username.strip()
    password = settings.chanmama_password.get_secret_value()
    if not username or not password:
        return ()
    return (
        ChanmamaAccount(
            account_id=settings.chanmama_account_id.strip() or username,
            username=username,
            password=SecretStr(password),
            max_qps=settings.chanmama_account_default_max_qps,
            max_concurrency=settings.chanmama_account_default_max_concurrency,
        ),
    )


class _AccountClient:
    """Authentication and strict identity helpers for one credential namespace."""

    def __init__(
        self,
        account: ChanmamaAccount,
        settings: Settings,
        tokens: TokenStore,
        client: httpx.AsyncClient | None,
    ) -> None:
        self.account = account
        self.settings = settings
        self.tokens = tokens
        self.client = client
        self.client_id = hashlib.sha256(account.account_id.encode()).hexdigest()[:16]

    async def _ensure_client_id(self) -> None:
        getter = getattr(self.tokens, "get_client_id", None)
        if getter is not None:
            self.client_id = str(await getter())

    def _headers(self, token: str | None = None, *, login: bool = False) -> dict[str, str]:
        headers = {
            "User-Agent": "Mozilla/5.0 Chrome/138.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "Origin": WEB_BASE,
            "Referer": f"{WEB_BASE}/login.html" if login else f"{WEB_BASE}/douyin/#/login",
            "X-Client-Hash": CLIENT_HASH,
            "X-Client-Version": "1",
            "X-Encrypt-Version": "2",
            "X-Platform-Id": "10000",
            "X-Client-Id": self.client_id,
        }
        if token:
            headers["Authorization"] = token
        return headers

    @staticmethod
    def _blocked_response(body: Any) -> bool:
        if not isinstance(body, dict):
            return False
        message = " ".join(
            str(body.get(key) or "") for key in ("message", "msg", "errMsg", "error")
        ).casefold()
        markers = (
            "captcha",
            "verification code",
            "frozen",
            "freeze",
            "locked",
            "disabled",
            "password expired",
            "验证码",
            "账号冻结",
            "账户冻结",
            "密码过期",
        )
        return any(marker in message for marker in markers)

    async def _login(self, force: bool = False, *, stale_token: str | None = None) -> str:
        await self._ensure_client_id()
        if not force:
            token = await self.tokens.get()
            if token:
                return token
        async with self.tokens.lock():
            token = await self.tokens.get()
            if token and (not force or (stale_token is not None and token != stale_token)):
                return token
            payload = {
                "from_platform": "",
                "appId": 10000,
                "timeStamp": int(time.time()),
                "grant_type": "password",
                "username": self.account.username,
                "password": hashlib.md5(
                    self.account.password.get_secret_value().encode(), usedforsecurity=False
                ).hexdigest(),
                "device": "PC",
            }
            owns_client = self.client is None
            client = self.client or httpx.AsyncClient(
                timeout=self.settings.chanmama_history_timeout_seconds,
                follow_redirects=True,
            )
            try:
                response = await client.post(
                    f"{API_BASE}/v1/access/token",
                    headers=self._headers(login=True),
                    json=payload,
                )
            finally:
                if owns_client:
                    await client.aclose()
            try:
                body = response.json()
            except ValueError:
                body = None
            blocked = self._blocked_response(body)
            if response.status_code in (401, 403):
                raise ChanmamaAuthenticationError("Chanmama login rejected", blocked=blocked)
            response.raise_for_status()
            if not isinstance(body, dict):
                raise ValueError("Chanmama token response is not an object")
            code = body.get("errCode", body.get("code", 0))
            if code not in (0, 200, None):
                raise ChanmamaAuthenticationError(
                    "Chanmama login rejected by application contract", blocked=blocked
                )
            data = body.get("data")
            if not isinstance(data, dict):
                raise ValueError("Chanmama token data is not an object")
            token = data.get("token")
            if not isinstance(token, str) or not token:
                raise ValueError("Chanmama token response schema changed")
            expires = int(data.get("expire_time") or 0)
            if expires <= 0:
                ttl = 3600
            else:
                expires_at = expires // 1000 if expires > 10_000_000_000 else expires
                ttl = expires_at - int(time.time()) - 300
            await self.tokens.set(token, min(max(ttl, 60), 86_400))
            return token

    @staticmethod
    def _candidates(body: dict[str, Any]) -> list[dict[str, Any]]:
        data = body.get("data")
        if not isinstance(data, dict):
            raise ValueError("search response data is not an object")
        found_shape = False
        candidates: list[dict[str, Any]] = []
        for key in ("list", "dy_authors"):
            if key in data:
                found_shape = True
                values = data[key]
                if not isinstance(values, list):
                    raise ValueError(f"search response {key} is not a list")
                if any(not isinstance(item, dict) for item in values):
                    raise ValueError(f"search response {key} contains a non-object candidate")
                candidates.extend(values)
        if not found_shape:
            raise ValueError("search response candidate fields are missing")
        if candidates and not any(
            any(key in item for key in ("unique_id", "short_id")) for item in candidates
        ):
            raise ValueError("search candidates are missing Douyin identity fields")
        return candidates

    @staticmethod
    def _strict_match(candidate: dict[str, Any], douyin_id: str) -> bool:
        target = douyin_id.strip().casefold()
        return any(
            str(candidate.get(key) or "").strip().casefold() == target
            for key in ("unique_id", "short_id")
        )


class ChanmamaProvider:
    """Credential/token/health pool shared by Chanmama daily product adapters."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        token_store: TokenStore | None = None,
        token_store_factory: TokenStoreFactory | None = None,
        health_store: AccountHealthStore | None = None,
        limiter: AccountRequestLimiter | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.configured_accounts = tuple(
            sorted(_accounts_from_settings(self.settings), key=lambda account: account.account_id)
        )
        self.accounts = tuple(account for account in self.configured_accounts if account.enabled)
        if token_store is not None and len(self.accounts) > 1:
            raise ValueError("multi-account providers require an isolated token_store_factory")
        redis: Redis | None = None
        if token_store is None and token_store_factory is None:
            redis = Redis.from_url(self.settings.redis_url.get_secret_value())
        elif health_store is None or limiter is None:
            # Tests and embedders may inject token storage while leaving health/rate
            # state in-process. Never create a surprising Redis dependency for them.
            redis = None
        self._owned_redis = redis
        lock_timeout = self.settings.chanmama_history_timeout_seconds + 15
        stores: dict[str, TokenStore] = {}
        for account in self.accounts:
            if token_store is not None:
                stores[account.account_id] = token_store
            elif token_store_factory is not None:
                stores[account.account_id] = token_store_factory(account.account_id)
            else:
                assert redis is not None
                stores[account.account_id] = RedisTokenStore(
                    redis,
                    account.account_id,
                    credential_version=account.credential_version,
                    lock_timeout_seconds=lock_timeout,
                )
        self._providers = {
            account.account_id: _AccountClient(
                account, self.settings, stores[account.account_id], client
            )
            for account in self.accounts
        }
        self.health = health_store or (
            RedisAccountHealthStore(redis) if redis is not None else NullAccountHealthStore()
        )
        self.limiter = limiter or (
            RedisAccountRequestLimiter(
                redis, acquire_timeout_seconds=self.settings.chanmama_history_timeout_seconds
            )
            if redis is not None
            else NullAccountRequestLimiter()
        )

    def _health_subject(self, account_id: str) -> str:
        account = next(value for value in self.accounts if value.account_id == account_id)
        return f"{account.account_id}\0{account.credential_version}"

    async def aclose(self) -> None:
        if self._owned_redis is not None:
            await self._owned_redis.aclose()

    @property
    def account_ids(self) -> tuple[str, ...]:
        return tuple(account.account_id for account in self.accounts)

    def primary_account_id(self, douyin_id: str) -> str:
        if not self.accounts:
            raise ProviderDisabledError("Chanmama credentials are not configured")
        normalized = douyin_id.strip().casefold()
        return max(
            self.account_ids,
            key=lambda account_id: self._rendezvous_score(normalized, account_id),
        )

    @staticmethod
    def _rendezvous_score(normalized_douyin_id: str, account_id: str) -> int:
        digest = hashlib.sha256(f"{normalized_douyin_id}\0{account_id}".encode()).digest()
        return int.from_bytes(digest, "big")

    def _stable_order(self, douyin_id: str, preferred_account_id: str | None) -> list[str]:
        normalized = douyin_id.strip().casefold()
        ordered = sorted(
            self.account_ids,
            key=lambda account_id: self._rendezvous_score(normalized, account_id),
            reverse=True,
        )
        preferred = (preferred_account_id or "").strip()
        if preferred in ordered:
            ordered.remove(preferred)
            ordered.insert(0, preferred)
        return ordered

    def _cooldown_seconds(self, status: ChanmamaAccountState) -> int:
        if status in {ChanmamaAccountState.AUTH_ERROR, ChanmamaAccountState.AUTH_BLOCKED}:
            return self.settings.chanmama_auth_cooldown_seconds
        if status == ChanmamaAccountState.RATE_LIMITED:
            return self.settings.chanmama_rate_limit_cooldown_seconds
        return self.settings.chanmama_transient_cooldown_seconds

    async def _failure_status(self, account_id: str) -> ChanmamaAccountState | None:
        try:
            return await self.health.failure_status(self._health_subject(account_id))
        except RedisError:
            return None

    async def _mark_failure(
        self,
        account_id: str,
        status: ChanmamaAccountState,
        *,
        retry_after_seconds: int | None = None,
    ) -> None:
        base = self._cooldown_seconds(status)
        cooldown = max(base, retry_after_seconds or 0)
        cooldown += math.ceil(random.uniform(0, max(1.0, cooldown * 0.1)))
        try:
            await self.health.mark_failure(self._health_subject(account_id), status, cooldown)
        except RedisError:
            pass
        record_chanmama_account_state(account_id, status.value)

    async def _mark_success(self, account_id: str) -> None:
        try:
            await self.health.mark_success(self._health_subject(account_id))
        except RedisError:
            pass
        record_chanmama_account_state(account_id, ChanmamaAccountState.HEALTHY.value)

    async def account_health(self) -> list[dict[str, Any]]:
        snapshots: list[dict[str, Any]] = []
        for account in self.configured_accounts:
            if not account.enabled:
                snapshots.append(
                    {
                        "account_id": account.account_id,
                        "state": "DISABLED",
                        "cooldown_active": False,
                        "enabled": False,
                        "credential_version": account.credential_version,
                        "max_qps": account.max_qps,
                        "max_concurrency": account.max_concurrency,
                    }
                )
                continue
            try:
                snapshot = await self.health.snapshot(self._health_subject(account.account_id))
            except RedisError:
                snapshot = {
                    "state": ChanmamaAccountState.TRANSIENT_ERROR.value,
                    "health_store_error": True,
                }
            snapshots.append(
                {
                    **snapshot,
                    "account_id": account.account_id,
                    "enabled": account.enabled,
                    "credential_version": account.credential_version,
                    "max_qps": account.max_qps,
                    "max_concurrency": account.max_concurrency,
                }
            )
        return snapshots


# History code uses this explicit name; the old name remains an import-compatible
# alias while downstream deployments move to the API-only component.
ChanmamaAccountPool = ChanmamaProvider
