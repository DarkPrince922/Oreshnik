"""EnIGMA CTF sessions: a challenge, the host that runs it and the ordered events of its autonomous run."""

import secrets
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_session_key() -> str:
    return "e" + secrets.token_hex(12)


class EnigmaSession(Base):
    __tablename__ = "enigma_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Names the sandbox container and the working directory on the execution host.
    key: Mapped[str] = mapped_column(String(32), unique=True, default=new_session_key)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(32), default="misc")
    challenge_name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    server_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    flag_format: Mapped[str] = mapped_column(String(100), default="flag{...}")
    # Uploaded challenge files: [{name, content_b64}] (bounded by the API schema).
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    # None = run on the local panel server (worker). Otherwise an SSH runner provisioned with Strix + EnIGMA.
    runner_id: Mapped[int | None] = mapped_column(ForeignKey("runners.id", ondelete="SET NULL"), nullable=True)
    llm_profile_id: Mapped[int | None] = mapped_column(ForeignKey("llm_profiles.id", ondelete="SET NULL"), nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    max_turns: Mapped[int] = mapped_column(Integer, default=40)
    status: Mapped[str] = mapped_column(String(16), default="idle")  # idle | running | done | failed | stopped
    flag: Mapped[str | None] = mapped_column(String(500), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    turns: Mapped[int] = mapped_column(Integer, default=0)
    next_seq: Mapped[int] = mapped_column(Integer, default=0)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class EnigmaEvent(Base):
    __tablename__ = "enigma_events"
    __table_args__ = (UniqueConstraint("session_id", "seq", name="uq_enigma_events_session_seq"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("enigma_sessions.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
