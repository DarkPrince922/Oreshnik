"""Process-local SSH tunnels to agentd on remote runners."""

import threading

from app.models.runner import Runner
from app.services.ssh import SshConnection, SshError
from app.services.ssh_runner import target_for

_lock = threading.Lock()
_tunnels: dict[int, tuple[SshConnection, int]] = {}


def local_port(runner: Runner) -> int:
    """Local loopback port forwarding to 127.0.0.1:8100 on the runner. Recreated if the SSH connection dropped."""
    with _lock:
        item = _tunnels.get(runner.id)
        if item is not None:
            conn, port = item
            if conn._conn is not None and not conn._conn.is_closed():
                return port
            try:
                conn.close()
            except Exception:
                pass
            _tunnels.pop(runner.id, None)
        conn = SshConnection(target_for(runner))
        try:
            conn.open()
            port = conn.forward_tcp("127.0.0.1", 8100)
        except Exception:
            conn.close()
            raise
        _tunnels[runner.id] = (conn, port)
        return port


def _close(conn: SshConnection) -> None:
    try:
        conn.close()
    except Exception:
        pass


def close_runner(runner_id: int) -> None:
    """Forget the cached tunnel of one runner (deleted, moved to another host, credentials or host key changed)."""
    with _lock:
        item = _tunnels.pop(runner_id, None)
    if item is not None:
        _close(item[0])


def close_all() -> None:
    with _lock:
        items = list(_tunnels.values())
        _tunnels.clear()
    for conn, _ in items:
        _close(conn)
