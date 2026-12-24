"""Selecting and starting the agent runtime on a user's own runner.

A user's «Код» runs on their own runner: the first online SSH runner with agentd + Codex installed, otherwise their
online local runner (the local per-user container). Admins use only their own runners too.
"""

import threading
import time
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt
from app.models.runner import Runner, RunnerKind, RunnerStatus
from app.models.user import User
from app.services.runner_access import can_use_local_runner
from app.services.ssh import SshConnection, SshError, SshErrorKind
from app.services.ssh_runner import target_for

START_CACHE_SECONDS = 30.0
_started: dict[int, float] = {}
_start_lock = threading.Lock()


@dataclass
class Selection:
    status: str  # ready | needs_runner | needs_install | offline
    runner: Runner | None
    detail: str


def select_runner(db: Session, user: User) -> Selection:
    runners = list(db.scalars(select(Runner).where(Runner.owner_id == user.id).order_by(Runner.id)))
    ssh = [r for r in runners if r.kind == RunnerKind.ssh]
    for r in ssh:
        if r.status == RunnerStatus.online and r.agent_installed and r.ssh_host_key:
            return Selection("ready", r, f"Выполняется на раннере «{r.name}»")
    if can_use_local_runner(user):
        for r in runners:
            if r.kind == RunnerKind.local and r.status == RunnerStatus.online:
                return Selection("ready", r, f"Выполняется локально (раннер «{r.name}»)")
    if ssh:
        if any(r.status == RunnerStatus.provisioning for r in ssh):
            return Selection("needs_install", ssh[0], "На раннере идёт установка — дождитесь её окончания")
        ready_host = [r for r in ssh if r.status == RunnerStatus.online and r.ssh_host_key]
        if ready_host:
            return Selection("needs_install", ready_host[0], "На раннере не установлен Код — нажмите «Установить»")
        offline = [r for r in ssh if r.ssh_host_key]
        if offline:
            return Selection("offline", offline[0], "Раннер не в сети — проверьте его на странице «Раннеры»")
        return Selection("needs_install", ssh[0], "Подтвердите ключ хоста и установите раннер")
    return Selection("needs_runner", None, "Добавьте SSH-раннер и установите его, чтобы открыть «Код»")


def agent_token(runner: Runner) -> str:
    if not runner.agent_token_enc:
        raise SshError(SshErrorKind.other, "На раннере не установлен Код")
    return decrypt(runner.agent_token_enc)


def ensure_started(runner: Runner) -> None:
    """Make sure agentd is running on the runner (started on demand; it exits when idle)."""
    if runner.kind != RunnerKind.ssh:
        return
    if not runner.agent_installed:
        raise SshError(SshErrorKind.other, "На раннере не установлен Код — нажмите «Установить» на странице «Раннеры»")
    now = time.monotonic()
    with _start_lock:
        last = _started.get(runner.id)
        if last is not None and now - last < START_CACHE_SECONDS:
            return
    target = target_for(runner)
    try:
        with SshConnection(target) as conn:
            health = conn.run(
                "curl -fsS --max-time 2 http://127.0.0.1:8100/health >/dev/null 2>&1", timeout=10
            )
            if health.status != 0:
                start = (
                    'cd "$HOME/oreshnik/agent/app" && set -a && . "$HOME/oreshnik/agent/env" && set +a && '
                    'setsid nohup "$HOME/oreshnik/agent/venv/bin/uvicorn" main:app --host 127.0.0.1 --port 8100 '
                    '>"$HOME/oreshnik/agent/agentd.log" 2>&1 </dev/null &'
                )
                conn.run(start, timeout=15)
                wait = (
                    "for i in $(seq 1 40); do "
                    "curl -fsS --max-time 2 http://127.0.0.1:8100/health >/dev/null 2>&1 && exit 0; "
                    "sleep 1; done; tail -n 20 \"$HOME/oreshnik/agent/agentd.log\" >&2; exit 1"
                )
                ready = conn.run(wait, timeout=50)
                if ready.status != 0:
                    raise SshError(SshErrorKind.other, f"Код на раннере не запустился: {ready.stderr.strip()[-300:]}")
    except SshError:
        with _start_lock:
            _started.pop(runner.id, None)
        raise
    with _start_lock:
        _started[runner.id] = time.monotonic()


def reset_cache(runner_id: int | None = None) -> None:
    with _start_lock:
        if runner_id is None:
            _started.clear()
        else:
            _started.pop(runner_id, None)
