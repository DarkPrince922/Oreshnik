"""Strix 1.8.1 CLI adapter, copied to each scan's runner (stdlib only).

Keeps the upstream CLI lifecycle and adds a file-backed approval transport.
Only the worker/API can write decision files; scanned code runs in the sandbox.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path

STATE = Path(".oreshnik-approvals.json")
DECISIONS = Path(".oreshnik-decisions")


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


async def run_with_controls(original, **kwargs):
    coordinator = kwargs["coordinator"]
    history = []
    pending = {}
    DECISIONS.mkdir(mode=0o700, exist_ok=True)
    for path in DECISIONS.glob("*.json"):
        path.unlink()

    def publish():
        atomic_json(STATE, {"pending": list(pending.values()), "history": history[-20:]})

    def on_event(event):
        event_id = event.get("approval_id")
        if event.get("type") == "requested":
            pending[event_id] = event
        elif event.get("type") in ("resolved", "blocked"):
            pending.pop(event_id, None)
            history.append(event)
            del history[:-20]
        publish()

    async def consume():
        while True:
            guard = coordinator.action_approvals
            if guard is not None:
                for path in DECISIONS.glob("*.json"):
                    try:
                        if path.stat().st_size > 4096:
                            continue
                        decision = json.loads(path.read_text())
                        if type(decision.get("approved")) is bool:
                            guard.resolve(path.stem, decision["approved"], decision.get("decided_by"))
                    except (OSError, ValueError, TypeError):
                        pass
                    finally:
                        path.unlink(missing_ok=True)
            await asyncio.sleep(0.25)

    publish()
    kwargs["approval_event_sink"] = on_event
    kwargs["proxy"] = os.environ.get("ORESHNIK_STRIX_PROXY", "true") == "true"
    task = asyncio.create_task(consume())
    try:
        return await original(**kwargs)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        pending.clear()
        publish()


def main():
    from importlib.metadata import version
    if version("strix-agent") != "1.8.1":
        raise SystemExit("Oreshnik: manual approvals/proxy settings require Strix 1.8.1; update the runner")
    import strix.interface.cli as cli
    original = cli.run_strix_scan

    async def adapted(**kwargs):
        return await run_with_controls(original, **kwargs)

    cli.run_strix_scan = adapted
    from strix.interface.main import main as upstream_main
    upstream_main()


if __name__ == "__main__":
    main()
