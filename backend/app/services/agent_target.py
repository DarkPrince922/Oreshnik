"""Only trusted panel processes mount the manager socket. Never accept an owner from request data."""
from dataclasses import dataclass
import httpx

from app.core.config import settings


@dataclass(frozen=True)
class Target:
    url: str
    token: str

    def options(self):
        return {"base_url": self.url, "headers": {"Authorization": f"Bearer {self.token}"}, "trust_env": False}


def resolve(user_id: int) -> Target:
    if type(user_id) is not int or user_id < 1:
        raise ValueError("Invalid agent owner")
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
