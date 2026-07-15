from enum import StrEnum

from sqlalchemy import Enum as SAEnum


def enum_type[EnumT: StrEnum](enum_class: type[EnumT], name: str) -> SAEnum:
    """Portable string enums with explicit checks instead of PostgreSQL enum types."""

    return SAEnum(
        enum_class,
        name=name,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        length=max(len(value.value) for value in enum_class),
    )
