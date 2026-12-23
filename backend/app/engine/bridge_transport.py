"""Installation and SSH transport for the scan-local Strix adapter."""
import json
import os
from pathlib import Path
import shutil
from uuid import UUID

from app.core.config import settings

BRIDGE_NAME = ".oreshnik-strix.py"
STATE_NAME = ".oreshnik-approvals.json"
DECISIONS_NAME = ".oreshnik-decisions"


def bridge_enabled():
    return settings.strix_action_approval_mode == "ask" or not settings.strix_proxy


def bridge_source():
    return Path(__file__).with_name("strix_bridge.py").read_bytes()


def local_bridge_argv(argv, work_dir):
    launcher = shutil.which(argv[0])
    if not launcher:
        raise FileNotFoundError(argv[0])
    python = Path(launcher).resolve().with_name("python")
    if not python.is_file():
        raise OSError("Для ручных подтверждений требуется Strix, установленный через pip/uv")
    (work_dir / BRIDGE_NAME).write_bytes(bridge_source())
    return [str(python), BRIDGE_NAME, *argv[1:]]


def sync_controls(conn, work_dir, remote):
    temporary = work_dir / (STATE_NAME + ".download")
    if conn.get_file(f"{remote}/{STATE_NAME}", temporary, max_bytes=2_000_000):
        # Do not let a partial download replace the last usable snapshot.
        json.loads(temporary.read_text())
        os.replace(temporary, work_dir / STATE_NAME)
    for path in (work_dir / DECISIONS_NAME).glob("*.json"):
        try:
            UUID(path.stem)
        except ValueError:
            continue
        conn.makedirs(f"{remote}/{DECISIONS_NAME}")
        # write_file closes the remote file before rename; the consumer never reads a partial JSON.
        remote_path = f"{remote}/{DECISIONS_NAME}/{path.name}"
        conn.write_file(remote_path + ".tmp", path.read_bytes())
        from app.services.ssh import q
        result = conn.run(f"mv -- {q(remote_path + '.tmp')} {q(remote_path)}")
        if result.status == 0:
            path.unlink(missing_ok=True)
