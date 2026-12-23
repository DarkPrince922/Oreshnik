"""Test install.sh with a private command path, fake services and no system changes."""
import io
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from app.api import health
from app.core.config import Settings, settings
from app.main import app


BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
needs_installer = pytest.mark.skipif(
    sys.platform != "linux" or not (ROOT / "install.sh").is_file(), reason="Linux installer in repository checkout"
)


def install(tmp_path, health_response):
    # A disposable working directory and an allowlist of commands. No real Docker or sudo.
    for file in ("install.sh", ".env.example"):
        shutil.copyfile(ROOT / file, tmp_path / file)
    commands = tmp_path / "bin"
    commands.mkdir(exist_ok=True)
    for name in "dirname id head od tr grep cut base64 mktemp cp chmod rm seq".split():
        if not (commands / name).exists():
            (commands / name).symlink_to(shutil.which(name))
    for name, script in {
        "docker": 'if [[ "$1" == version ]]; then echo 1.45; fi',
        "awk": 'if [[ "$*" == *"/proc/meminfo"* ]]; then echo "MemTotal: 4194304 kB" | /usr/bin/awk "$1"; else exec /usr/bin/awk "$@"; fi',
        "cat": 'if [[ "$1" == /proc/sys/vm/overcommit_memory ]]; then echo 1; else exec /usr/bin/cat "$@"; fi',
        "curl": 'if [[ "$*" != *"/dev/null"* ]]; then echo "$BODY"; fi; exit 0',
        "sleep": "exit 0",
        "sudo": "exit 1",
        "sysctl": "exit 1",
    }.items():
        exe = commands / name
        exe.write_text("#!/bin/bash\n" + script + "\n")
        exe.chmod(0o700)
    env = {"PATH": str(commands), "TMPDIR": str(tmp_path), "BODY": health_response.text}
    proc = subprocess.run(["/bin/bash", "./install.sh"], cwd=tmp_path, env=env,
                          text=True, capture_output=True, timeout=15)
    return proc.returncode, "Oreshnik запущен" in proc.stdout, (tmp_path / ".env").read_text()


def simulated_health(monkeypatch, redis_ok):
    monkeypatch.setattr(health, "_check_db", lambda: True)
    monkeypatch.setattr(health, "_check_redis", lambda: redis_ok)
    return TestClient(app).get("/api/health")


@needs_installer
def test_install_4gb(tmp_path, monkeypatch):
    status, success, config = install(tmp_path, simulated_health(monkeypatch, True))
    assert status == 0 and success
    value = next(row for row in config.splitlines() if row.startswith("SCAN_CONCURRENCY="))
    assert value == "SCAN_CONCURRENCY=1"
    (tmp_path / ".env").write_text(config.replace(value, "SCAN_CONCURRENCY=3"))
    status, success, config = install(tmp_path, simulated_health(monkeypatch, True))
    assert status == 0 and success and "SCAN_CONCURRENCY=3" in config.splitlines()


@needs_installer
def test_no_success_message_if_redis_down(tmp_path, monkeypatch):
    health_response = simulated_health(monkeypatch, False)
    assert health_response.json()["status"] == "degraded"
    status, success, _ = install(tmp_path, health_response)
    assert status != 0 and not success


def test_database_url_preserves_at_sign():
    s = Settings(_env_file=None, postgres_host="postgres", postgres_password="test@sample")
    parsed = make_url(s.database_url)
    assert parsed.host == "postgres" and parsed.password == "test@sample"


def test_alembic_handles_percent_in_password(monkeypatch):
    # Exercise the actual env.py in Alembic offline mode. No connection is opened.
    monkeypatch.setattr(settings, "postgres_user", "oreshnik")
    monkeypatch.setattr(settings, "postgres_host", "postgres")
    monkeypatch.setattr(settings, "postgres_password", "sample%test")
    config = Config(output_buffer=io.StringIO())
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    command.upgrade(config, "base", sql=True)
