from __future__ import annotations

import re
import unicodedata

PRODUCT_ID_PATTERN = re.compile(r"^[0-9]+$")


def normalize_product_id(value: str) -> str:
    if not isinstance(value, str) or not PRODUCT_ID_PATTERN.fullmatch(value):
        raise ValueError("product_id must be a decimal digit string")
    if len(value) > 64:
        raise ValueError("product_id exceeds 64 digits")
    return value


def normalize_douyin_id(value: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("douyin_id must be a string")
    display = unicodedata.normalize("NFKC", value).strip()
    if not display or len(display) > 64:
        raise ValueError("invalid douyin_id length")
    if any(
        character.isspace() or unicodedata.category(character).startswith("C")
        for character in display
    ):
        raise ValueError("douyin_id cannot contain whitespace or control characters")
    if "://" in display or display.startswith("@"):
        raise ValueError("provide the exact Douyin account, not a URL or @handle")
    return display, display.casefold()
