from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated machine identity used by the private operations API."""

    subject: str
    scopes: frozenset[str] = frozenset()
    authentication: str = "api_key"

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.authentication}:{self.subject}".encode()).hexdigest()


def has_scope(principal: Principal, scope: str) -> bool:
    return "*" in principal.scopes or scope in principal.scopes


def hash_api_secret(secret: str) -> str:
    """Return a salted, deliberately expensive digest for an operations API secret."""

    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(secret.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    salt_value = base64.urlsafe_b64encode(salt).decode()
    digest_value = base64.urlsafe_b64encode(digest).decode()
    return f"scrypt${salt_value}${digest_value}"


def verify_api_secret(encoded: str, secret: str) -> bool:
    try:
        algorithm, salt_text, digest_text = encoded.split("$", 2)
        if algorithm != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_text)
        expected = base64.urlsafe_b64decode(digest_text)
        actual = hashlib.scrypt(secret.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(expected, actual)
    except (ValueError, TypeError, binascii.Error):
        return False


def generate_api_token(prefix: str) -> tuple[str, str]:
    """Generate a token and return ``(plaintext, secret_hash)``."""

    secret = secrets.token_urlsafe(32)
    return f"{prefix}.{secret}", hash_api_secret(secret)
