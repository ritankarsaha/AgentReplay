"""usage metering and billing tables

Revision ID: 0011_usage_metering_and_billing
Revises: 0010_project_members
Create Date: 2026-12-16

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_usage_metering_and_billing"
down_revision: Union[str, None] = "0010_project_members"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "billing_accounts",
        sa.Column("owner_email", sa.String(), nullable=False),
        sa.Column("plan", sa.String(), nullable=False, server_default="free"),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        sa.Column("stripe_customer_id", sa.String(), nullable=True),
        sa.Column("stripe_subscription_id", sa.String(), nullable=True),
        sa.Column("stripe_subscription_item_seat_id", sa.String(), nullable=True),
        sa.Column("stripe_subscription_item_usage_id", sa.String(), nullable=True),
        sa.Column("seat_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("current_period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "cancel_at_period_end",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("owner_email"),
    )
    op.create_index(
        "ix_billing_accounts_stripe_customer_id",
        "billing_accounts",
        ["stripe_customer_id"],
        unique=True,
    )
    op.create_index(
        "ix_billing_accounts_stripe_subscription_id",
        "billing_accounts",
        ["stripe_subscription_id"],
        unique=True,
    )
    op.execute("ALTER TABLE billing_accounts ENABLE ROW LEVEL SECURITY")

    op.create_table(
        "project_monthly_usage",
        sa.Column(
            "project_id",
            sa.String(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("period_month", sa.String(length=7), nullable=False),
        sa.Column("span_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("llm_span_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("server_llm_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("billed_span_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("billed_llm_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("soft_warned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("project_id", "period_month"),
    )
    op.execute("ALTER TABLE project_monthly_usage ENABLE ROW LEVEL SECURITY")

    op.create_table(
        "billing_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("owner_email", sa.String(), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_billing_events_owner_email", "billing_events", ["owner_email"])
    op.execute("ALTER TABLE billing_events ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("ALTER TABLE billing_events DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_billing_events_owner_email", table_name="billing_events")
    op.drop_table("billing_events")

    op.execute("ALTER TABLE project_monthly_usage DISABLE ROW LEVEL SECURITY")
    op.drop_table("project_monthly_usage")

    op.execute("ALTER TABLE billing_accounts DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_billing_accounts_stripe_subscription_id", table_name="billing_accounts")
    op.drop_index("ix_billing_accounts_stripe_customer_id", table_name="billing_accounts")
    op.drop_table("billing_accounts")
