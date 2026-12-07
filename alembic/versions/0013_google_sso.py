"""Add Google SSO support: nullable password + unique google_sub on user."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0013"
down_revision: Union[str, Sequence[str], None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column("google_sub", sa.String(length=64), nullable=True),
    )
    op.create_unique_constraint("uq_user_google_sub", "user", ["google_sub"])
    op.alter_column("user", "password", existing_type=sa.String(), nullable=True)


def downgrade() -> None:
    op.alter_column("user", "password", existing_type=sa.String(), nullable=False)
    op.drop_constraint("uq_user_google_sub", "user", type_="unique")
    op.drop_column("user", "google_sub")
