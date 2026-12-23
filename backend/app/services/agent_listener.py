"""Single-process, session-owned TCP listeners: the host-published port range (Compose) is proxied, on request, to the same
port inside the owner's agent container. Inside the backend container the listener binds 0.0.0.0: Docker may publish a host
port through any network interface the backend is attached to (including a per-user agent bridge), so binding a single
interface breaks external access once the backend joins that user's network."""
import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from app.core.config import settings
from app.services import agent_target
from app.services.agent import AgentError

log = logging.getLogger("oreshnik.agent_listener")

_RANGE_RE = re.compile(r"^(\d{1,5})-(\d{1,5})$")
AGENT_HOST = "127.0.0.1"  # standalone loopback test fixture only
BIND_HOST = "0.0.0.0"  # the host-facing side of the pipe; a test overrides this (and AGENT_HOST) to tell the two apart on one machine
PIPE_CHUNK = 65536


def port_range() -> tuple[int, int] | None:
    """The configured (min, max), or None when the listener is off (`AGENT_LISTENER_PORTS` empty or malformed)."""
    match = _RANGE_RE.match((settings.agent_listener_ports or "").strip())
    if not match:
        return None
    lo, hi = int(match.group(1)), int(match.group(2))
    if not (0 < lo <= hi <= 65535):
        return None
    return lo, hi


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Listener:
    port: int
    session_key: str
    session_id: int
    user_id: int
    server: asyncio.base_events.Server
    opened_at: datetime = field(default_factory=_now)
    last_active: datetime = field(default_factory=_now)
    connections: set[asyncio.Task] = field(default_factory=set, repr=False)

    def owned_by(self, user_id: int, session_id: int, session_key: str) -> bool:
        return (self.user_id, self.session_id, self.session_key) == (user_id, session_id, session_key)


_listeners: dict[int, Listener] = {}
_lock = asyncio.Lock()


def status_for(user_id: int, session_id: int, session_key: str) -> Listener | None:
    return next((item for item in _listeners.copy().values() if item.owned_by(user_id, session_id, session_key)), None)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, listener: Listener) -> None:
    try:
        while True:
            chunk = await reader.read(PIPE_CHUNK)
            if not chunk:
                break
            listener.last_active = _now()
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        writer.close()


async def _accept(listener: Listener, caller_reader: asyncio.StreamReader, caller_writer: asyncio.StreamWriter) -> None:
    # A queued accept must never be handed to the next owner of this port.
    if _listeners.get(listener.port) is not listener:
        caller_writer.close()
        return
    task = asyncio.current_task()
    listener.connections.add(task)
    try:
        await _forward(listener, caller_reader, caller_writer)
    finally:
        listener.connections.discard(task)
        caller_writer.close()


async def _forward(listener: Listener, caller_reader: asyncio.StreamReader, caller_writer: asyncio.StreamWriter) -> None:
    port = listener.port
    try:
        host = AGENT_HOST
        if settings.agent_manager_socket:
            target = await asyncio.to_thread(agent_target.resolve, listener.user_id)
            host = httpx.URL(target.url).host
        agent_reader, agent_writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10.0)
    except (OSError, asyncio.TimeoutError, httpx.HTTPError):
        log.info("listener on %s: nothing is listening inside the agent container yet", port)
        caller_writer.close()
        return
    if _listeners.get(port) is not listener:
        agent_writer.close()
        return
    listener.last_active = _now()
    await asyncio.gather(
        _pipe(caller_reader, agent_writer, listener), _pipe(agent_reader, caller_writer, listener), return_exceptions=True,
    )


async def open_listener(*, port: int, session_key: str, session_id: int, user_id: int) -> Listener:
    rng = port_range()
    if rng is None:
        raise AgentError("Листенер выключен: AGENT_LISTENER_PORTS не задан на сервере", 503)
    if not (rng[0] <= port <= rng[1]):
        raise AgentError(f"Порт должен быть в диапазоне {rng[0]}–{rng[1]}", 422)
    async with _lock:
        existing = _listeners.get(port)
        if existing is not None:
            if existing.user_id != user_id:
                raise AgentError("Нет доступа к порту", 403)
            if existing.owned_by(user_id, session_id, session_key):
                return existing
            raise AgentError(f"Порт {port} уже занят другой сессией", 409)
        for other_port, other in list(_listeners.items()):
            if other.owned_by(user_id, session_id, session_key):  # one listener per session at a time
                await _close(other_port)
        try:
            server = await asyncio.start_server(
                lambda r, w: _accept(listener, r, w), host=BIND_HOST, port=port, start_serving=False,
            )
        except OSError as exc:
            raise AgentError(f"Не удалось занять порт {port}: {exc}", 409)
        listener = Listener(port=port, session_key=session_key, session_id=session_id, user_id=user_id, server=server)
        _listeners[port] = listener
        try:
            await server.start_serving()
        except BaseException:
            await _close(port)
            raise
        log.info("listener opened: port=%s session=%s user=%s", port, session_key, user_id)
        return listener


async def _close(port: int) -> None:
    listener = _listeners.pop(port, None)
    if listener is not None:
        listener.server.close()
        for task in tuple(listener.connections):
            task.cancel()
        log.info("listener closed: port=%s session=%s", port, listener.session_key)


async def close_listener(port: int, *, user_id: int, session_id: int, session_key: str) -> bool:
    async with _lock:
        item = _listeners.get(port)
        if item is None:
            return False
        if not item.owned_by(user_id, session_id, session_key):
            raise AgentError("Нет доступа к порту", 403)
        await _close(port)
        return True


async def close_for_session(user_id: int, session_id: int, session_key: str) -> None:
    async with _lock:
        for port, item in list(_listeners.items()):
            if item.owned_by(user_id, session_id, session_key):
                await _close(port)


async def revoke_user(user_id: int) -> None:
    async with _lock:
        for port, item in list(_listeners.items()):
            if item.user_id == user_id:
                await _close(port)


async def close_all() -> None:
    async with _lock:
        for port in list(_listeners):
            await _close(port)


async def sweep_idle() -> None:
    """Close whatever nobody has sent a byte through for `agent_listener_idle_seconds` — an operator who forgets to close
    a listener must not leave a port open on the host indefinitely."""
    async with _lock:
        cutoff = settings.agent_listener_idle_seconds
        now = _now()
        for port, listener in list(_listeners.items()):
            if (now - listener.last_active).total_seconds() > cutoff:
                log.info("listener on %s closed: idle for more than %ss", port, cutoff)
                await _close(port)


async def sweep_loop(interval: float = 30.0) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await sweep_idle()
        except Exception:
            log.exception("listener idle sweep failed")
