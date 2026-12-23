"""Bounded approval snapshots and atomic, single-decision submissions."""
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from app.engine.bridge_transport import STATE_NAME, DECISIONS_NAME


def read_approvals(directory: Path):
    path = directory / STATE_NAME
    try:
        if path.stat().st_size > 2_000_000:
            return {"pending": [], "history": []}
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError()
        return {key: data.get(key, []) if isinstance(data.get(key, []), list) else [] for key in ("pending", "history")}
    except (OSError, ValueError):
        return {"pending": [], "history": []}


def submit_decision(directory: Path, approval_id: str, approved: bool, user_id: int):
    approval_id = str(UUID(approval_id))
    event = next((e for e in read_approvals(directory)["pending"] if isinstance(e, dict) and e.get("approval_id") == approval_id), None)
    if event is None:
        raise ValueError("Запрос уже закрыт или ещё не получен")
    expires = datetime.fromisoformat(event["expires_at"])
    if expires <= datetime.now(timezone.utc):
        raise ValueError("Время подтверждения истекло")
    if approved and event.get("truncated"):
        raise ValueError("Нельзя подтвердить действие, показанное не полностью")
    folder = directory / DECISIONS_NAME
    folder.mkdir(mode=0o700, exist_ok=True)
    # The API holds a scan-local lock across this call. Keep a receipt after the worker consumes the command.
    receipt = folder / (approval_id + ".submitted")
    if receipt.exists():
        raise ValueError("Решение уже отправлено")
    path = folder / (approval_id + ".json")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"approved": approved, "decided_by": f"user:{user_id}"}))
    temporary.chmod(0o600)
    temporary.replace(path)
    receipt.touch(mode=0o600)
