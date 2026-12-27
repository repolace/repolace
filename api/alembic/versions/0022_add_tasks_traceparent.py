"""add tasks.traceparent

The W3C trace context a task's spans belong to, written at enqueue. On the row and not in the queue
message, so a message the sweeper republishes still joins the same trace, and the task page can find it.
NULL when tracing was off. Nullable and additive, so the previous image runs against the new schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("traceparent", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "traceparent")
