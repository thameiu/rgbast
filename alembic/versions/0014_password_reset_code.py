"""Add password reset code fields on user.

Revision ID: 0014
Revises: 0013
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0014"
down_revision: Union[str, Sequence[str], None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column("password_reset_code_hash", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "user",
        sa.Column("password_reset_code_expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user", "password_reset_code_expires_at")
    op.drop_column("user", "password_reset_code_hash")
