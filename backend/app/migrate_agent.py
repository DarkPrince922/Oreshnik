"""Offline, copy-once migration. Only this job can see the read-only legacy volume."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def copy_verified(src, dst):
    shutil.copy2(src, dst)
    if digest(Path(src)) != digest(Path(dst)):
        raise OSError(f"Verification failed: {src}")
    return dst


def skip_transient(directory, names):
    # Never follow links out of a session. Unix sockets belong to the old processes.
    return [n for n in names if stat.S_ISSOCK((Path(directory) / n).lstat().st_mode)]


def migrate(old: Path, root: Path, rows):
    live = root / "users"
    if live.exists():
        if not (live / ".complete").is_file():
            raise RuntimeError("Unrecognised agent storage; refusing to overwrite")
        return
    seen = set()
    jobs = []
    for uid, key, thread, running in rows:
        if uid < 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) or key in seen:
            raise ValueError("Invalid session mapping")
        seen.add(key)
        if running:
            raise RuntimeError(f"Finish active turns before upgrading: {key}")
        src = old / key
        if src.is_symlink() or (src.exists() and not src.is_dir()):
            raise ValueError(f"Unsafe session root: {key}")
        if src.is_dir():
            jobs.append((src, uid))
        elif thread:
            raise FileNotFoundError(f"Missing directory for existing Codex thread: {key}")
    unknown = sum(p.name not in seen and not p.name.startswith(".") for p in old.iterdir())
    if unknown:
        print(f"Unmapped entries retained only on the legacy volume: {unknown}", flush=True)
    # Publish all owners together. On failure neither the source nor a live home changes.
    stage = Path(tempfile.mkdtemp(dir=root, prefix=".copy-"))
    try:
        for src, uid in jobs:
            dest = stage / str(uid) / src.name
            dest.parent.mkdir(mode=0o700, exist_ok=True)
            shutil.copytree(src, dest, symlinks=True, copy_function=copy_verified, ignore=skip_transient)
        (stage / ".complete").write_text(f"{len(jobs)} sessions\n")
        stage.rename(live)
        print(f"Verified and published {len(jobs)} session directories", flush=True)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


if __name__ == "__main__":
    from sqlalchemy import inspect, text
    from app.core.db import engine

    root = Path("/homes")
    old = Path("/legacy")
    if not os.path.ismount(old) or not os.path.ismount(root):
        raise RuntimeError("Missing agent volumes")
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(174913482)"))
        if inspect(conn).has_table("agent_sessions"):
            rows = conn.execute(text("SELECT user_id, key, thread_id, status = 'running' FROM agent_sessions")).all()
        else:
            if any(old.iterdir()):
                raise RuntimeError("Legacy volume found without agent_sessions. Check database and Compose project.")
            rows = []
        migrate(old, root, rows)
