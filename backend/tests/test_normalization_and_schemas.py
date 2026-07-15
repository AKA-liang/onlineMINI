from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.schemas.activity import ActivityCreate, MembersAdd
from app.services.normalization import normalize_douyin_id, normalize_product_id


def test_product_id_is_preserved_as_an_exact_string() -> None:
    assert normalize_product_id("00012345678901234567890") == "00012345678901234567890"


@pytest.mark.parametrize("value", ["1e20", "12.0", "+12", " 12", "12 ", "", 12])
def test_product_id_rejects_lossy_or_non_string_values(value: object) -> None:
    with pytest.raises(ValueError):
        normalize_product_id(value)  # type: ignore[arg-type]


def test_douyin_id_normalization_is_strict() -> None:
    assert normalize_douyin_id("  AbC_123  ") == ("AbC_123", "abc_123")
    with pytest.raises(ValueError):
        normalize_douyin_id("https://douyin.example/user")


def test_members_schema_accepts_compact_internal_contract() -> None:
    value = MembersAdd.model_validate({"douyin_ids": ["creator_a", "creator_b"]})
    assert [member.douyin_id for member in value.members] == ["creator_a", "creator_b"]


def test_activity_requires_timezone_and_positive_window() -> None:
    start = datetime.now(UTC)
    value = ActivityCreate(
        name="launch", product_id="001", start_at=start, end_at=start + timedelta(hours=1)
    )
    assert value.product_id == "001"
    with pytest.raises(ValidationError):
        ActivityCreate(name="bad", product_id="1", start_at=start, end_at=start)
    with pytest.raises(ValidationError):
        ActivityCreate(
            name="naive",
            product_id="1",
            start_at=datetime.now(),
            end_at=datetime.now() + timedelta(hours=1),
        )
