from datetime import datetime, timezone

from sqlalchemy import DateTime, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class VastAccount(Base):
    __tablename__ = "vast_accounts"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    key_enc: Mapped[str] = mapped_column(Text)


class VastDeployment(Base):
    __tablename__ = "vast_deployments"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    offer_id: Mapped[int]
    instance_id: Mapped[int | None]
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("llm_profiles.id", ondelete="SET NULL"))
    label: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(200))
    hourly: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(24))
    detail: Mapped[str] = mapped_column(Text, default="")
    remote_key_enc: Mapped[str] = mapped_column(Text)
    relay_key_enc: Mapped[str] = mapped_column(Text)
    vast_key_enc: Mapped[str] = mapped_column(Text)
    certificate: Mapped[str] = mapped_column(Text)
    endpoint: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
