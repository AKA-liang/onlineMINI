from __future__ import annotations

import base64
import gzip
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from redis.exceptions import RedisError

from app.config import Settings
from app.metrics import record_chanmama_incomplete
from app.providers.base import ProviderDisabledError
from app.providers.chanmama import (
    API_BASE,
    ChanmamaAccountPool,
    ChanmamaAccountState,
    ChanmamaAuthenticationError,
    _AccountClient,
)

PRODUCT_ANALYSIS_PATH = "/v5/author/detail/productAnalysis"
# This is an upstream protocol key, not an account credential. Account secrets remain external.
_PAYLOAD_KEY = b"Kj7pQr4Df8s6tXbW"


class HistoryFetchStatus(StrEnum):
    COMPLETE = "COMPLETE"
    NOT_COVERED = "NOT_COVERED"
    PARTIAL = "PARTIAL"
    AUTH_ERROR = "AUTH_ERROR"
    AUTH_BLOCKED = "AUTH_BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"
    PARSE_ERROR = "PARSE_ERROR"


_ERROR_PRIORITY = {
    HistoryFetchStatus.TRANSIENT_ERROR: 1,
    HistoryFetchStatus.RATE_LIMITED: 2,
    HistoryFetchStatus.AUTH_ERROR: 3,
    HistoryFetchStatus.AUTH_BLOCKED: 4,
}

PageHeartbeat = Callable[[int, str], Awaitable[bool | None]]


@dataclass(frozen=True, slots=True)
class HistoricalProduct:
    """A product identity safe for exact Douyin product matching.

    `douyin_product_id` only comes from the `id` query parameter of an upstream
    product URL. Chanmama's opaque record IDs are deliberately not exposed.
    """

    douyin_product_id: str
    product_name: str | None
    product_url: str | None
    product_short_url: str | None
    product_image_url: str | None
    shop_id: str | None
    shop_name: str | None
    source_page: int
    source_position: int
    source_url_field: str
    source_record_sha256: str


@dataclass(frozen=True, slots=True)
class ChanmamaHistoryResult:
    status: HistoryFetchStatus
    douyin_id: str
    author_id: str | None
    start_date: date
    end_date: date
    products: tuple[HistoricalProduct, ...]
    account_id: str
    requested_page_size: int
    pages_fetched: int
    declared_total_pages: int | None
    reported_total_count: int | None
    encrypted_pages: int
    collected_at: datetime
    warnings: tuple[str, ...] = ()
    retry_after_seconds: int | None = None
    source: str = "CHANMAMA_HISTORY"
    endpoint: str = PRODUCT_ANALYSIS_PATH

    @property
    def is_complete(self) -> bool:
        return self.status == HistoryFetchStatus.COMPLETE


class _HistoryFailure(Exception):
    def __init__(
        self,
        status: HistoryFetchStatus,
        reason_code: str,
        *,
        retry_after_seconds: int | None = None,
    ):
        super().__init__(reason_code)
        self.status = status
        self.reason_code = reason_code
        self.retry_after_seconds = retry_after_seconds


class _ContractError(ValueError):
    pass


def _strict_non_negative_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise _ContractError(f"{field} cannot be boolean")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdecimal():
        parsed = int(value.strip())
    else:
        raise _ContractError(f"{field} must be a non-negative integer")
    if parsed < 0:
        raise _ContractError(f"{field} must be a non-negative integer")
    return parsed


def _retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    normalized = value.strip()
    if normalized.isdecimal():
        return min(86_400, int(normalized))
    try:
        parsed = parsedate_to_datetime(normalized)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return min(86_400, max(0, int((parsed.astimezone(UTC) - datetime.now(UTC)).total_seconds())))


def _decrypt_payload(encrypted: str) -> dict[str, Any]:
    try:
        ciphertext = base64.b64decode(encrypted, validate=True)
        if not ciphertext or len(ciphertext) % 16:
            raise ValueError("invalid AES block length")
        decryptor = Cipher(algorithms.AES(_PAYLOAD_KEY), modes.ECB()).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        compressed = unpadder.update(padded) + unpadder.finalize()
        decoded = json.loads(gzip.decompress(compressed).decode("utf-8"))
    except (ValueError, TypeError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _ContractError("encrypted response could not be decoded") from exc
    if not isinstance(decoded, dict):
        raise _ContractError("decrypted response data is not an object")
    return decoded


def _response_data(body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    data = body.get("data")
    encrypted = False
    if isinstance(data, dict) and data.get("is_encrypt") is True:
        payload = data.get("data")
        if not isinstance(payload, str) or not payload:
            raise _ContractError("encrypted response payload is missing")
        data = _decrypt_payload(payload)
        encrypted = True
    elif body.get("is_encrypt") is True and isinstance(data, str):
        data = _decrypt_payload(data)
        encrypted = True
    if not isinstance(data, dict):
        raise _ContractError("response data is not an object")
    # Some upstream variants encrypt the ordinary API envelope rather than only its data.
    if "list" not in data and "page_info" not in data and isinstance(data.get("data"), dict):
        data = data["data"]
    return data, encrypted


def _clean_optional_text(record: dict[str, Any], key: str) -> str | None:
    value = record.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _ContractError(f"{key} must be a string")
    normalized = value.strip()
    return normalized or None


def _clean_shop_id(record: dict[str, Any]) -> str | None:
    value = record.get("shop_id")
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise _ContractError("shop_id must be a string or integer")
    normalized = str(value).strip()
    return normalized or None


def _clean_url(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _ContractError("product URL must be a string")
    normalized = value.strip()
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise _ContractError("product URL must be an absolute HTTP URL")
    return normalized


def _url_product_id(url: str | None) -> str | None:
    if url is None:
        return None
    values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("id", [])
    unique = {value for value in values if value}
    if not unique:
        return None
    if len(unique) != 1:
        raise _ContractError("product URL contains conflicting id parameters")
    product_id = next(iter(unique))
    if not product_id.isdecimal() or not product_id.strip("0"):
        raise _ContractError("product URL id must be a positive decimal string")
    return product_id


def _parse_product(record: dict[str, Any], page: int, position: int) -> HistoricalProduct:
    product_url = _clean_url(record.get("product_url"))
    product_short_url = _clean_url(record.get("product_short_url"))
    url_id = _url_product_id(product_url)
    short_url_id = _url_product_id(product_short_url)
    ids = {value for value in (url_id, short_url_id) if value is not None}
    if not ids:
        raise _ContractError("no exact Douyin product id is present in product URLs")
    if len(ids) != 1:
        raise _ContractError("product URLs disagree on the Douyin product id")
    douyin_product_id = next(iter(ids))
    source_field = "product_url" if url_id == douyin_product_id else "product_short_url"
    canonical = json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return HistoricalProduct(
        douyin_product_id=douyin_product_id,
        product_name=_clean_optional_text(record, "product_title"),
        product_url=product_url,
        product_short_url=product_short_url,
        product_image_url=_clean_optional_text(record, "product_image"),
        shop_id=_clean_shop_id(record),
        shop_name=_clean_optional_text(record, "shop_name"),
        source_page=page,
        source_position=position,
        source_url_field=source_field,
        source_record_sha256=hashlib.sha256(canonical).hexdigest(),
    )


def _page_contract(
    data: dict[str, Any], requested_page: int
) -> tuple[list[dict[str, Any]], int, int | None]:
    records = data.get("list")
    page_info = data.get("page_info")
    if not isinstance(records, list):
        raise _ContractError("product page list is missing or not a list")
    if any(not isinstance(record, dict) for record in records):
        raise _ContractError("product page contains a non-object record")
    if not isinstance(page_info, dict):
        raise _ContractError("product page_info is missing or not an object")
    if "totalPage" not in page_info:
        raise _ContractError("product page_info.totalPage is missing")
    total_pages = _strict_non_negative_int(page_info["totalPage"], "totalPage")
    if total_pages == 0 and records:
        raise _ContractError("zero-page response cannot contain records")
    if "page" in page_info:
        response_page = _strict_non_negative_int(page_info["page"], "page")
        if response_page != requested_page:
            raise _ContractError("response page does not match requested page")
    total_count = None
    if "totalCount" in page_info and page_info["totalCount"] is not None:
        total_count = _strict_non_negative_int(page_info["totalCount"], "totalCount")
    return records, total_pages, total_count


class ChanmamaHistoryProvider(ChanmamaAccountPool):
    """Standalone, strict, full-pagination Chanmama historical product provider."""

    def __init__(self, settings: Settings | None = None, **kwargs: Any) -> None:
        super().__init__(settings, **kwargs)

    async def _get(
        self,
        account: _AccountClient,
        path: str,
        params: dict[str, Any],
        token: str,
    ) -> httpx.Response:
        await account._ensure_client_id()
        owns_client = account.client is None
        client = account.client or httpx.AsyncClient(
            timeout=self.settings.chanmama_history_timeout_seconds,
            follow_redirects=True,
        )
        try:
            async with self.limiter.limit(account.account):
                return await client.get(
                    f"{API_BASE}{path}", headers=account._headers(token), params=params
                )
        finally:
            if owns_client:
                await client.aclose()

    async def _request_json(
        self,
        account: _AccountClient,
        path: str,
        params: dict[str, Any],
        token: str,
    ) -> tuple[dict[str, Any], str]:
        refreshed = False
        while True:
            response = await self._get(account, path, params, token)
            if response.status_code in (401, 403):
                if refreshed:
                    raise _HistoryFailure(HistoryFetchStatus.AUTH_ERROR, "AUTH_REJECTED")
                token = await account._login(force=True, stale_token=token)
                refreshed = True
                continue
            if response.status_code == 429:
                raise _HistoryFailure(
                    HistoryFetchStatus.RATE_LIMITED,
                    "RATE_LIMITED",
                    retry_after_seconds=_retry_after_seconds(
                        response.headers.get("Retry-After")
                    ),
                )
            if response.status_code >= 500:
                raise _HistoryFailure(HistoryFetchStatus.TRANSIENT_ERROR, "UPSTREAM_5XX")
            if response.status_code >= 400:
                raise _HistoryFailure(HistoryFetchStatus.TRANSIENT_ERROR, "UPSTREAM_HTTP_ERROR")
            try:
                body = response.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise _ContractError("response is not valid JSON") from exc
            if not isinstance(body, dict):
                raise _ContractError("response is not an object")
            code = body.get("errCode", body.get("code", 0))
            if code in (40004, 40005, 401, 403):
                if refreshed:
                    raise _HistoryFailure(HistoryFetchStatus.AUTH_ERROR, "AUTH_REJECTED")
                token = await account._login(force=True, stale_token=token)
                refreshed = True
                continue
            if code not in (0, 200, None):
                raise _HistoryFailure(
                    HistoryFetchStatus.TRANSIENT_ERROR, "UPSTREAM_APPLICATION_ERROR"
                )
            return body, token

    def _result(
        self,
        *,
        status: HistoryFetchStatus,
        douyin_id: str,
        author_id: str | None,
        start_date: date,
        end_date: date,
        account_id: str,
        products: list[HistoricalProduct] | None = None,
        pages_fetched: int = 0,
        declared_total_pages: int | None = None,
        reported_total_count: int | None = None,
        encrypted_pages: int = 0,
        warnings: list[str] | tuple[str, ...] = (),
        retry_after_seconds: int | None = None,
    ) -> ChanmamaHistoryResult:
        return ChanmamaHistoryResult(
            status=status,
            douyin_id=douyin_id,
            author_id=author_id,
            start_date=start_date,
            end_date=end_date,
            products=tuple(products or ()),
            account_id=account_id,
            requested_page_size=self.settings.chanmama_history_page_size,
            pages_fetched=pages_fetched,
            declared_total_pages=declared_total_pages,
            reported_total_count=reported_total_count,
            encrypted_pages=encrypted_pages,
            collected_at=datetime.now(UTC),
            warnings=tuple(warnings),
            retry_after_seconds=retry_after_seconds,
        )

    @staticmethod
    def _author_id(candidate: dict[str, Any]) -> str:
        value = candidate.get("author_id")
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise _ContractError("matched candidate author_id is missing or invalid")
        normalized = str(value).strip()
        if not normalized:
            raise _ContractError("matched candidate author_id is empty")
        return normalized

    async def _fetch_account(
        self,
        account: _AccountClient,
        douyin_id: str,
        start_date: date,
        end_date: date,
        page_heartbeat: PageHeartbeat | None = None,
    ) -> ChanmamaHistoryResult:
        account_id = account.account.account_id
        author_id: str | None = None
        products: list[HistoricalProduct] = []
        pages_fetched = 0
        declared_total_pages: int | None = None
        reported_total_count: int | None = None
        encrypted_pages = 0
        warnings: list[str] = []
        try:
            token = await account._login()
            search_body, token = await self._request_json(
                account,
                "/v5/home/author/search",
                {"keyword": douyin_id, "page": 1, "page_size": 30},
                token,
            )
            search_data, _ = _response_data(search_body)
            exact = next(
                (
                    item
                    for item in account._candidates({"data": search_data})
                    if account._strict_match(item, douyin_id)
                ),
                None,
            )
            if exact is None:
                return self._result(
                    status=HistoryFetchStatus.NOT_COVERED,
                    douyin_id=douyin_id,
                    author_id=None,
                    start_date=start_date,
                    end_date=end_date,
                    account_id=account_id,
                )
            author_id = self._author_id(exact)

            target_pages: int | None = None
            page_fingerprints: set[str] = set()
            page = 1
            while True:
                try:
                    body, token = await self._request_json(
                        account,
                        PRODUCT_ANALYSIS_PATH,
                        {
                            "author_id": author_id,
                            "start_date": start_date.isoformat(),
                            "end_date": end_date.isoformat(),
                            "is_new_corp": 0,
                            "page": page,
                            "page_size": self.settings.chanmama_history_page_size,
                        },
                        token,
                    )
                    data, encrypted = _response_data(body)
                    records, current_total_pages, current_total_count = _page_contract(data, page)
                except (_ContractError, ValueError, TypeError, json.JSONDecodeError):
                    if pages_fetched:
                        warnings.append(f"PAGE_CONTRACT_ERROR:{page}")
                        break
                    raise _HistoryFailure(
                        HistoryFetchStatus.PARSE_ERROR, "PAGE_CONTRACT_ERROR"
                    ) from None

                pages_fetched += 1
                encrypted_pages += int(encrypted)
                if target_pages is None:
                    target_pages = current_total_pages
                    declared_total_pages = current_total_pages
                elif current_total_pages != declared_total_pages:
                    warnings.append(f"TOTAL_PAGE_CHANGED:{page}")
                    target_pages = max(target_pages, current_total_pages)
                    declared_total_pages = target_pages
                if reported_total_count is None:
                    reported_total_count = current_total_count
                elif (
                    current_total_count is not None
                    and current_total_count != reported_total_count
                ):
                    warnings.append(f"TOTAL_COUNT_CHANGED:{page}")
                    reported_total_count = max(reported_total_count, current_total_count)

                page_fingerprint = hashlib.sha256(
                    json.dumps(
                        records, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8")
                ).hexdigest()
                if records and page_fingerprint in page_fingerprints:
                    warnings.append(f"REPEATED_PAGE:{page}")
                    break
                if records:
                    page_fingerprints.add(page_fingerprint)
                elif target_pages is not None and page < target_pages:
                    warnings.append(f"EARLY_EMPTY_PAGE:{page}")

                for position, record in enumerate(records, start=1):
                    try:
                        products.append(_parse_product(record, page, position))
                    except (_ContractError, ValueError, TypeError):
                        warnings.append(f"PRODUCT_RECORD_INVALID:{page}:{position}")

                if page_heartbeat is not None:
                    lease_is_current = await page_heartbeat(page, account_id)
                    if lease_is_current is False:
                        raise _HistoryFailure(
                            HistoryFetchStatus.TRANSIENT_ERROR,
                            "SCAN_LEASE_LOST",
                        )

                if not target_pages or page >= target_pages:
                    break
                if page >= self.settings.chanmama_history_max_pages:
                    warnings.append("MAX_PAGES_EXCEEDED")
                    break
                page += 1

            return self._result(
                status=(HistoryFetchStatus.PARTIAL if warnings else HistoryFetchStatus.COMPLETE),
                douyin_id=douyin_id,
                author_id=author_id,
                start_date=start_date,
                end_date=end_date,
                account_id=account_id,
                products=products,
                pages_fetched=pages_fetched,
                declared_total_pages=declared_total_pages,
                reported_total_count=reported_total_count,
                encrypted_pages=encrypted_pages,
                warnings=warnings,
            )
        except _HistoryFailure as exc:
            return self._result(
                status=exc.status,
                douyin_id=douyin_id,
                author_id=author_id,
                start_date=start_date,
                end_date=end_date,
                account_id=account_id,
                products=products,
                pages_fetched=pages_fetched,
                declared_total_pages=declared_total_pages,
                reported_total_count=reported_total_count,
                encrypted_pages=encrypted_pages,
                warnings=(exc.reason_code,),
                retry_after_seconds=exc.retry_after_seconds,
            )
        except ChanmamaAuthenticationError as exc:
            return self._result(
                status=(
                    HistoryFetchStatus.AUTH_BLOCKED
                    if exc.blocked
                    else HistoryFetchStatus.AUTH_ERROR
                ),
                douyin_id=douyin_id,
                author_id=author_id,
                start_date=start_date,
                end_date=end_date,
                account_id=account_id,
                products=products,
                pages_fetched=pages_fetched,
                declared_total_pages=declared_total_pages,
                reported_total_count=reported_total_count,
                encrypted_pages=encrypted_pages,
                warnings=("AUTH_REJECTED",),
            )
        except (httpx.TimeoutException, httpx.NetworkError, RedisError, TimeoutError):
            return self._result(
                status=HistoryFetchStatus.TRANSIENT_ERROR,
                douyin_id=douyin_id,
                author_id=author_id,
                start_date=start_date,
                end_date=end_date,
                account_id=account_id,
                products=products,
                pages_fetched=pages_fetched,
                declared_total_pages=declared_total_pages,
                reported_total_count=reported_total_count,
                encrypted_pages=encrypted_pages,
                warnings=("NETWORK_OR_TOKEN_STORE_ERROR",),
            )
        except (_ContractError, ValueError, TypeError, httpx.DecodingError):
            return self._result(
                status=HistoryFetchStatus.PARSE_ERROR,
                douyin_id=douyin_id,
                author_id=author_id,
                start_date=start_date,
                end_date=end_date,
                account_id=account_id,
                warnings=("RESPONSE_CONTRACT_ERROR",),
            )

    @staticmethod
    def _health_status(status: HistoryFetchStatus) -> ChanmamaAccountState:
        return {
            HistoryFetchStatus.AUTH_ERROR: ChanmamaAccountState.AUTH_ERROR,
            HistoryFetchStatus.AUTH_BLOCKED: ChanmamaAccountState.AUTH_BLOCKED,
            HistoryFetchStatus.RATE_LIMITED: ChanmamaAccountState.RATE_LIMITED,
            HistoryFetchStatus.TRANSIENT_ERROR: ChanmamaAccountState.TRANSIENT_ERROR,
        }[status]

    @staticmethod
    def _history_status(status: ChanmamaAccountState) -> HistoryFetchStatus:
        return {
            ChanmamaAccountState.AUTH_ERROR: HistoryFetchStatus.AUTH_ERROR,
            ChanmamaAccountState.AUTH_BLOCKED: HistoryFetchStatus.AUTH_BLOCKED,
            ChanmamaAccountState.RATE_LIMITED: HistoryFetchStatus.RATE_LIMITED,
            ChanmamaAccountState.TRANSIENT_ERROR: HistoryFetchStatus.TRANSIENT_ERROR,
        }.get(status, HistoryFetchStatus.TRANSIENT_ERROR)

    async def fetch(
        self,
        douyin_id: str,
        start_date: date,
        end_date: date,
        *,
        preferred_account_id: str | None = None,
        page_heartbeat: PageHeartbeat | None = None,
    ) -> ChanmamaHistoryResult:
        normalized_id = douyin_id.strip()
        if not normalized_id:
            raise ValueError("douyin_id cannot be empty")
        if start_date > end_date:
            raise ValueError("start_date cannot be after end_date")
        if not self.settings.chanmama_history_calls_enabled:
            raise ProviderDisabledError("Chanmama historical product calls are disabled")
        if not self.accounts:
            raise ProviderDisabledError("Chanmama credentials are not configured")

        order = self._stable_order(normalized_id, preferred_account_id)
        cached: dict[str, HistoryFetchStatus] = {}
        for account_id in order:
            health_status = await self._failure_status(account_id)
            if health_status is not None:
                cached[account_id] = self._history_status(health_status)
        candidates = [
            account_id for account_id in order if account_id not in cached
        ][: self.settings.chanmama_max_accounts_per_probe]
        failures = [
            self._result(
                status=cached[account_id],
                douyin_id=normalized_id,
                author_id=None,
                start_date=start_date,
                end_date=end_date,
                account_id=account_id,
                warnings=("ACCOUNT_COOLDOWN",),
            )
            for account_id in order
            if account_id in cached
        ]
        partial_positive: ChanmamaHistoryResult | None = None
        for account_id in candidates:
            result = await self._fetch_account(
                self._providers[account_id],
                normalized_id,
                start_date,
                end_date,
                page_heartbeat,
            )
            if result.status in {
                HistoryFetchStatus.COMPLETE,
                HistoryFetchStatus.PARTIAL,
            }:
                await self._mark_success(account_id)
                if result.status == HistoryFetchStatus.PARTIAL:
                    record_chanmama_incomplete(
                        account_id, result.warnings[0] if result.warnings else "PARTIAL"
                    )
                return result
            if result.products and (
                partial_positive is None
                or (result.pages_fetched, len(result.products))
                > (partial_positive.pages_fetched, len(partial_positive.products))
            ):
                partial_positive = result
            if result.status in {
                HistoryFetchStatus.NOT_COVERED,
                HistoryFetchStatus.PARSE_ERROR,
            }:
                await self._mark_success(account_id)
                if partial_positive is None:
                    return result
                failures.append(result)
                continue
            await self._mark_failure(
                account_id,
                self._health_status(result.status),
                retry_after_seconds=result.retry_after_seconds,
            )
            failures.append(result)

        if partial_positive is not None:
            return self._result(
                status=HistoryFetchStatus.PARTIAL,
                douyin_id=partial_positive.douyin_id,
                author_id=partial_positive.author_id,
                start_date=partial_positive.start_date,
                end_date=partial_positive.end_date,
                account_id=partial_positive.account_id,
                products=list(partial_positive.products),
                pages_fetched=partial_positive.pages_fetched,
                declared_total_pages=partial_positive.declared_total_pages,
                reported_total_count=partial_positive.reported_total_count,
                encrypted_pages=partial_positive.encrypted_pages,
                warnings=[*partial_positive.warnings, "ACCOUNT_FAILOVER_EXHAUSTED"],
            )
        if not failures:  # pragma: no cover - non-empty credentials and bounded account count
            raise RuntimeError("Chanmama account pool produced no history result")
        return max(failures, key=lambda result: _ERROR_PRIORITY.get(result.status, 0))
