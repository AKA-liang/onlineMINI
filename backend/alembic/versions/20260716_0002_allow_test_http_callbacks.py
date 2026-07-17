"""allow explicitly configured HTTP callback URLs outside production

Revision ID: 20260716_0002
Revises: 20260714_0001
Create Date: 2026-07-16 09:20:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20260716_0002"
down_revision: str | None = "20260714_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_external_cooperation_tasks_callback_url_https"),
        "external_cooperation_tasks",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_external_cooperation_tasks_callback_url_http_or_https"),
        "external_cooperation_tasks",
        "callback_url ~* '^https?://'",
    )
    op.drop_constraint(
        op.f("ck_external_callback_deliveries_callback_url_https"),
        "external_callback_deliveries",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_external_callback_deliveries_callback_url_http_or_https"),
        "external_callback_deliveries",
        "callback_url ~* '^https?://'",
    )


def downgrade() -> None:
    # Creating the HTTPS-only constraints first makes downgrade fail safely
    # (and transactionally) when HTTP callback rows still exist.
    op.create_check_constraint(
        op.f("ck_external_cooperation_tasks_callback_url_https"),
        "external_cooperation_tasks",
        "callback_url ~* '^https://'",
    )
    op.drop_constraint(
        op.f("ck_external_cooperation_tasks_callback_url_http_or_https"),
        "external_cooperation_tasks",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_external_callback_deliveries_callback_url_https"),
        "external_callback_deliveries",
        "callback_url ~* '^https://'",
    )
    op.drop_constraint(
        op.f("ck_external_callback_deliveries_callback_url_http_or_https"),
        "external_callback_deliveries",
        type_="check",
    )
