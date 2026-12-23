import enum
from datetime import datetime, timezone

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RunnerKind(str, enum.Enum):
    mock = "mock"    # simulated Strix run, no LLM calls
    local = "local"  # strix CLI + Docker on the worker's own host
    ssh = "ssh"      # remote host reached over SSH


class RunnerStatus(str, enum.Enum):
    online = "online"
    offline = "offline"
    provisioning = "provisioning"
    error = "error"


class Runner(Base):
    __tablename__ = "runners"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_runners_owner_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Every runner belongs to one account: only the owner manages and uses it. Admins see other owners' runners as status only.
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    owner = relationship("User")
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[RunnerKind] = mapped_column(Enum(RunnerKind, name="runner_kind"))
    status: Mapped[RunnerStatus] = mapped_column(
        Enum(RunnerStatus, name="runner_status"), default=RunnerStatus.offline
    )
    status_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    ssh_host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ssh_port: Mapped[int] = mapped_column(Integer, default=22)
    ssh_user: Mapped[str | None] = mapped_column(String(100), nullable=True)
    ssh_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Login by password instead of (or in addition to) the key. Encrypted; never returned by the API.
    ssh_password_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # OpenSSH public key lines. `ssh_host_key` is pinned: every connection is checked against it. `ssh_host_key_pending` is
    # what the host presented and still has to be confirmed by an administrator (fingerprint comparison).
    ssh_host_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    ssh_host_key_pending: Mapped[str | None] = mapped_column(Text, nullable=True)
    # How much this runner takes on. Both are checked when a scan is created or continued (services/scan_factory.py).
    # `max_scans_per_user`: active scans one account may have here; NULL = the panel default (MAX_ACTIVE_SCANS_PER_USER).
    # `max_targets`: distinct targets (domains / hosts) being scanned here at once, all accounts together; NULL = no limit.
    max_scans_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_targets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # EnIGMA CTF agent is installed on this host (provisioned together with Strix); it can run EnIGMA sessions.
    enigma_installed: Mapped[bool] = mapped_column(default=False, server_default="false")
    # agentd + Codex CLI installed on this host (user-space); required for «Код» on this runner.
    agent_installed: Mapped[bool] = mapped_column(default=False, server_default="false")
    agent_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    provision_log: Mapped[str | None] = mapped_column(Text, nullable=True)
    provision_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
