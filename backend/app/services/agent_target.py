"""Only trusted panel processes mount the manager socket. Never accept an owner from request data."""
from dataclasses import dataclass
import httpx

from app.core.config import settings
from app.models.runner import Runner, RunnerKind


@dataclass(frozen=True)
class Target:
    url: str
    token: str

    def options(self):
        return {"base_url": self.url, "headers": {"Authorization": f"Bearer {self.token}"}, "trust_env": False}


def _resolve_remote(user_id: int, runner_id: int) -> Target:
    from app.core.db import SessionLocal
    from app.services import agent_runner, agent_tunnel

    with SessionLocal() as db:
        runner = db.get(Runner, runner_id)
        if runner is None or runner.owner_id != user_id:
            raise httpx.ConnectError("Раннер для «Кода» недоступен")
        if runner.kind != RunnerKind.ssh:
            raise httpx.ConnectError("Раннер не поддерживает удалённый «Код»")
        try:
            agent_runner.ensure_started(runner)
            port = agent_tunnel.local_port(runner)
            token = agent_runner.agent_token(runner)
        except Exception as exc:
            raise httpx.ConnectError(f"Раннер «{runner.name}» недоступен") from exc
    return Target(f"http://127.0.0.1:{port}", token)


def resolve(user_id: int, runner_id: int | None = None) -> Target:
    if type(user_id) is not int or user_id < 1:
        raise ValueError("Invalid agent owner")
    if runner_id is not None:
        from app.core.db import SessionLocal
        from app.models.runner import Runner as _Runner

        with SessionLocal() as db:
            runner = db.get(_Runner, runner_id)
            kind = runner.kind if runner is not None and runner.owner_id == user_id else None
            name = runner.name if runner is not None else None
        if kind == RunnerKind.ssh:
            return _resolve_remote(user_id, runner_id)
        if kind is None:
            raise httpx.ConnectError("Раннер для «Кода» удалён или недоступен")
        # local runner: the local per-user container path below
    if not settings.agent_manager_socket:
        # Standalone agentd is for local, single-user development only.
        if not settings.is_dev or httpx.URL(settings.agent_url).host != "127.0.0.1":
            raise httpx.ConnectError("Agent isolation is not configured")
        return Target(settings.agent_url, settings.agent_token)
    with httpx.Client(transport=httpx.HTTPTransport(uds=settings.agent_manager_socket), timeout=150) as client:
        reply = client.post(f"http://manager/users/{user_id}")
        reply.raise_for_status()
        data = reply.json()
    return Target(f"http://{data['host']}:8100", data["token"])
