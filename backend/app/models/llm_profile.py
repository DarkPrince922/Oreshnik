import enum
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Provider(str, enum.Enum):
    claude = "claude"
    openai = "openai"
    grok = "grok"
    custom = "custom"


class LLMProfile(Base):
    """A per-user LLM configuration. The API key is stored encrypted (Fernet)."""

    __tablename__ = "llm_profiles"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_llm_profiles_user_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(100))
    provider: Mapped[Provider] = mapped_column(Enum(Provider, name="llm_provider"))
    model: Mapped[str] = mapped_column(String(200))
    # Every model the provider served when «Загрузить модели» was last run (and the one typed in by hand): what a scan may pick from.
    # `model` above stays the profile's default; it is always selectable even if it is not in this list.
    models: Mapped[list[str]] = mapped_column(JSON, default=list)
    codex_only: Mapped[bool] = mapped_column(default=False, server_default=false())
    base_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    api_key_enc: Mapped[str] = mapped_column(Text)
    api_key_hint: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
