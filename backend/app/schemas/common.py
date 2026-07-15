from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, StringConstraints

StrictProductId = Annotated[
    str, StringConstraints(pattern=r"^[0-9]+$", min_length=1, max_length=64)
]
DouyinId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class ApiModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class Message(ApiModel):
    message: str


def utcnow() -> datetime:
    return datetime.now(UTC)


def require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must include an explicit timezone")
    return value.astimezone(UTC)


def require_bounded_json(
    value: dict[str, Any], *, max_bytes: int, max_depth: int = 8
) -> dict[str, Any]:
    def depth(item: Any, current: int = 0) -> int:
        if current > max_depth:
            return current
        if isinstance(item, dict):
            return max((depth(child, current + 1) for child in item.values()), default=current)
        if isinstance(item, list):
            return max((depth(child, current + 1) for child in item), default=current)
        return current

    if depth(value) > max_depth:
        raise ValueError(f"JSON nesting must not exceed {max_depth}")
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError("value must be JSON serializable") from exc
    if len(encoded) > max_bytes:
        raise ValueError(f"JSON value must not exceed {max_bytes} bytes")
    return value
