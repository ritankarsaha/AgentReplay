from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_project_plan"
down_revision: Union[str, None] = "0008_incident_details"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("plan", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "plan")
