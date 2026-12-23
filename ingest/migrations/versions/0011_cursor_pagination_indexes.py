"""composite indexes for stable cursor pagination

Revision ID: 0011_cursor_pagination_indexes
Revises: 0010_project_members
Create Date: 2026-12-11

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_cursor_pagination_indexes"
down_revision: Union[str, None] = "0010_project_members"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEXES = [
    ("ix_runs_project_started_id", "runs", ["project_id", sa.text("started_at DESC"), sa.text("id DESC")]),
    ("ix_spans_run_started_id", "spans", ["run_id", sa.text("started_at ASC"), sa.text("id ASC")]),
    (
        "ix_regression_cases_project_created_id",
        "regression_cases",
        ["project_id", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
    (
        "ix_regression_cases_project_status_created_id",
        "regression_cases",
        ["project_id", "status", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
    (
        "ix_test_results_case_created_id",
        "test_results",
        ["case_id", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
    ("ix_login_events_created_id", "login_events", [sa.text("created_at DESC"), sa.text("id DESC")]),
    (
        "ix_trust_scores_agent_computed_id",
        "trust_scores",
        ["agent_id", sa.text("computed_at DESC"), sa.text("id DESC")],
    ),
    (
        "ix_incidents_project_created_id",
        "incidents",
        ["project_id", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
    (
        "ix_incidents_project_status_created_id",
        "incidents",
        ["project_id", "status", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
    ("ix_filings_incident_type_id", "filings", ["incident_id", sa.text("type ASC"), sa.text("id ASC")]),
    (
        "ix_model_runs_project_created_id",
        "model_runs",
        ["project_id", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
    (
        "ix_model_runs_project_source_created_id",
        "model_runs",
        ["project_id", "source_run_id", sa.text("created_at DESC"), sa.text("id DESC")],
    ),
]


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols)


def downgrade() -> None:
    for name, table, _ in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
