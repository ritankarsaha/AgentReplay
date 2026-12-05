"""github app integration and generated test pull requests

Revision ID: 0009_github_pr_integration
Revises: 0008_incident_details
Create Date: 2026-12-05

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_github_pr_integration"
down_revision: Union[str, None] = "0008_incident_details"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = [
    "github_installations",
    "github_install_states",
    "github_project_configs",
    "generated_test_prs",
    "github_audit_logs",
]


def _ts(name: str, nullable: bool = False, default: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.func.now() if default else None,
        nullable=nullable,
    )


def upgrade() -> None:
    op.create_table(
        "github_installations",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("app_id", sa.String(), nullable=False),
        sa.Column("account_login", sa.String(), nullable=True),
        sa.Column("account_type", sa.String(), nullable=True),
        sa.Column("repository_selection", sa.String(), nullable=False, server_default="selected"),
        sa.Column("permissions", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("repositories", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        sa.Column("installed_by_email", sa.String(), nullable=True),
        _ts("installed_at", default=True),
        _ts("revoked_at", nullable=True),
        sa.Column("revoked_by_email", sa.String(), nullable=True),
        _ts("updated_at", default=True),
    )
    op.create_index(
        "ix_github_installations_project_id", "github_installations", ["project_id"], unique=True
    )
    op.create_index(
        "ix_github_installations_installation_id", "github_installations", ["installation_id"]
    )

    op.create_table(
        "github_install_states",
        sa.Column("nonce", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("owner_email", sa.String(), nullable=False),
        _ts("expires_at"),
        _ts("consumed_at", nullable=True),
        _ts("created_at", default=True),
    )
    op.create_index("ix_github_install_states_project_id", "github_install_states", ["project_id"])

    op.create_table(
        "github_project_configs",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("repository_full_name", sa.String(), nullable=True),
        sa.Column("base_branch", sa.String(), nullable=True),
        sa.Column("test_dir", sa.String(), nullable=False, server_default="tests/agentreplay"),
        sa.Column("fixture_dir", sa.String(), nullable=False, server_default="tests/agentreplay"),
        sa.Column("spec_dir", sa.String(), nullable=False, server_default="tests/agentreplay/specs"),
        sa.Column(
            "test_filename_template", sa.String(), nullable=False, server_default="test_{slug}.py"
        ),
        sa.Column(
            "fixture_filename_template",
            sa.String(),
            nullable=False,
            server_default="fixture_{slug}.py",
        ),
        sa.Column(
            "spec_filename_template", sa.String(), nullable=False, server_default="{slug}.json"
        ),
        sa.Column(
            "branch_name_template",
            sa.String(),
            nullable=False,
            server_default="agentreplay/regression-{slug}",
        ),
        sa.Column(
            "pr_title_template",
            sa.String(),
            nullable=False,
            server_default="[AgentReplay] Add regression test for {failure_class} ({run_id})",
        ),
        sa.Column("commit_fixture", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("commit_test", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("commit_spec", sa.Boolean(), nullable=False, server_default=sa.true()),
        _ts("updated_at", default=True),
    )

    op.create_table(
        "generated_test_prs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column(
            "run_id", sa.String(), sa.ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("repository_full_name", sa.String(), nullable=False),
        sa.Column("branch_name", sa.String(), nullable=False),
        sa.Column("base_branch", sa.String(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("pr_url", sa.String(), nullable=True),
        sa.Column("pr_state", sa.String(), nullable=False, server_default="pending"),
        sa.Column("entrypoint", sa.String(), nullable=False),
        sa.Column("fixture_path", sa.String(), nullable=False),
        sa.Column("test_path", sa.String(), nullable=False),
        sa.Column("spec_path", sa.String(), nullable=False),
        sa.Column("files_sha256", sa.String(64), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("last_commit_sha", sa.String(), nullable=True),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.Column("created_by", sa.String(), nullable=True),
        _ts("created_at", default=True),
        _ts("updated_at", default=True),
        sa.UniqueConstraint(
            "project_id",
            "run_id",
            "repository_full_name",
            name="uq_generated_test_prs_project_run_repo",
        ),
    )
    op.create_index("ix_generated_test_prs_project_id", "generated_test_prs", ["project_id"])
    op.create_index("ix_generated_test_prs_run_id", "generated_test_prs", ["run_id"])

    op.create_table(
        "github_audit_logs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=True),
        sa.Column("repository_full_name", sa.String(), nullable=True),
        sa.Column("details", postgresql.JSONB(), nullable=False, server_default="{}"),
        _ts("created_at", default=True),
    )
    op.create_index("ix_github_audit_logs_project_id", "github_audit_logs", ["project_id"])
    op.create_index("ix_github_audit_logs_created_at", "github_audit_logs", ["created_at"])

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        op.drop_table(table)
