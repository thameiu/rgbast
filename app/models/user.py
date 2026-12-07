from sqlalchemy import BigInteger, TIMESTAMP, text
from sqlmodel import Field, SQLModel
from datetime import datetime
from secrets import token_hex


class User(SQLModel, table=True):
    id: int = Field(primary_key=True, sa_type=BigInteger(), nullable=False)
    username: str = Field(default=None, index=True, unique=True, nullable=False)
    email: str = Field(default=None, index=True, unique=True, nullable=False)
    firstname: str | None = Field(default=None, nullable=True)
    lastname: str | None = Field(default=None, nullable=True)
    profile_color: str = Field(default_factory=lambda: token_hex(3).upper(), max_length=6, nullable=False)
    password: str | None = Field(default=None, nullable=True)
    google_sub: str | None = Field(default=None, index=True, unique=True, nullable=True, max_length=64)
    birthdate: datetime | None = Field(default=None, nullable=True)
    is_email_verified: bool = Field(default=False, nullable=False)
    email_verified_at: datetime | None = Field(
        sa_type=TIMESTAMP(timezone=True),
        default=None,
        nullable=True,
    )
    email_verify_code_hash: str | None = Field(default=None, nullable=True, max_length=128)
    email_verify_code_expires_at: datetime | None = Field(
        sa_type=TIMESTAMP(timezone=True),
        default=None,
        nullable=True,
    )
    password_reset_code_hash: str | None = Field(default=None, nullable=True, max_length=128)
    password_reset_code_expires_at: datetime | None = Field(
        sa_type=TIMESTAMP(timezone=True),
        default=None,
        nullable=True,
    )
    created_at: datetime = Field(
        sa_type=TIMESTAMP(timezone=True),
        sa_column_kwargs={"server_default": text("CURRENT_TIMESTAMP")},
        nullable=False,
    )
