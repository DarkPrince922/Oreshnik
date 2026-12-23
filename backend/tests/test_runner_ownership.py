"""Личные раннеры: владение, изоляция между пользователями, дубли имён и миграция backfill."""

import uuid
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import create_engine, text

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Role, Runner, RunnerKind, RunnerStatus
from tests.conftest import auth_headers, make_profile, make_runner, make_ssh_runner, make_user
from tests.test_agent import openai_profile


def me(client, headers) -> int:
    return client.get("/api/auth/me", headers=headers).json()["id"]


def test_runner_names_are_unique_per_owner_and_may_repeat_across_owners(client, admin, operator):
    assert client.post("/api/runners", headers=operator, json={"name": "box", "kind": "mock"}).status_code == 201
    assert client.post("/api/runners", headers=operator, json={"name": "box", "kind": "local"}).status_code == 409
    assert client.post("/api/runners", headers=admin, json={"name": "box", "kind": "mock"}).status_code == 201
    assert client.post("/api/runners", headers=admin, json={"name": "box", "kind": "mock"}).status_code == 409
    assert [r["name"] for r in client.get("/api/runners", headers=operator).json()] == ["box"]
    assert len(client.get("/api/runners", headers=admin).json()) == 2


def test_viewer_sees_no_runners_at_all(client, admin, operator, viewer):
    client.post("/api/runners", headers=admin, json={"name": "a", "kind": "mock"})
    client.post("/api/runners", headers=operator, json={"name": "o", "kind": "mock"})
    assert client.get("/api/runners", headers=viewer).json() == []


def test_foreign_runner_cannot_be_used_in_scans_or_schedules(client, admin, operator, monkeypatch):
    from app.api import scans as scans_api

    monkeypatch.setattr(scans_api.scan_run, "delay", lambda *_a, **_k: None)
    admin_id = me(client, admin)
    op_id = me(client, operator)
    foreign_runner = make_runner(RunnerKind.mock, "admin-mock", owner_id=admin_id)
    own = make_runner(RunnerKind.mock, "op-mock", owner_id=op_id)
    r = client.post("/api/scans", headers=operator, json={"targets": ["https://example.com"], "runner_id": foreign_runner.id})
    assert r.status_code == 404
    assert client.post("/api/scans", headers=operator, json={"targets": ["https://example.com"], "runner_id": own.id}).status_code == 201
    r = client.post("/api/schedules", headers=operator, json={"name": "s", "cron": "0 3 * * *", "targets": ["https://example.com"], "runner_id": foreign_runner.id})
    assert r.status_code == 404
    r = client.post("/api/schedules", headers=operator, json={"name": "s", "cron": "0 3 * * *", "targets": ["https://example.com"], "runner_id": own.id})
    assert r.status_code == 201


def test_foreign_runner_cannot_be_used_in_enigma(client, admin, operator, monkeypatch):
    from tests.test_enigma import session_body

    admin_id = me(client, admin)
    op_id = me(client, operator)
    r = client.patch(f"/api/users/{op_id}", json={"agent_access": True}, headers=admin)
    assert r.status_code == 200
    profile = openai_profile(op_id)
    foreign = make_runner(RunnerKind.ssh, "foreign-ctf", owner_id=admin_id)
    with SessionLocal() as db:
        row = db.get(Runner, foreign.id)
        row.ssh_host_key = "ssh-ed25519 AAAA test"
        row.enigma_installed = True
        row.status = RunnerStatus.online
        db.commit()
    hosts = client.get("/api/enigma/hosts", headers=operator).json()
    assert all(h["id"] != foreign.id for h in hosts)
    body = session_body(profile.id, runner_id=foreign.id)
    r = client.post("/api/enigma/sessions", headers=operator, json=body)
    assert r.status_code == 404


def test_admin_operations_only_target_admin_own_runners(client, admin, operator, fake_host, monkeypatch):
    from app.services import ops

    monkeypatch.setattr(ops, "draft_script", lambda *a, **k: "#!/bin/sh\necho ok\n")
    admin_id = me(client, admin)
    op_id = me(client, operator)
    foreign = make_ssh_runner(fake_host, name="op-box", trusted=True, owner_id=op_id)
    own = make_ssh_runner(fake_host, name="admin-box", trusted=True, owner_id=admin_id)
    listed = client.get("/api/ops/runners", headers=admin).json()
    assert [r["id"] for r in listed] == [own.id]
    profile = make_profile(admin_id)
    r = client.post("/api/ops", headers=admin, json={"goal": "echo ok", "llm_profile_id": profile.id, "runner_ids": [foreign.id]})
    assert r.status_code == 404


def test_migration_backfills_existing_runners_to_the_first_admin(monkeypatch):
    """Upgrade to 0027 with pre-existing rows: every runner gets the first admin as owner, and per-owner names work."""
    from alembic import command
    from alembic.config import Config

    host, port, user, password = settings.postgres_host, settings.postgres_port, settings.postgres_user, settings.postgres_password
    name = f"oreshnik_mig_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(host=host, port=port, user=user, password=password, dbname="postgres", autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        monkeypatch.setattr(settings, "postgres_db", name)
        cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
        cfg.set_main_option("script_location", str(Path(__file__).resolve().parent.parent / "alembic"))
        command.upgrade(cfg, "0026_enigma")
        engine = create_engine(settings.database_url)
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO users (email, password_hash, role, is_active, agent_access, created_at) VALUES "
                    "('op@x.test', 'h', 'operator', true, false, now()), "
                    "('admin1@x.test', 'h', 'admin', true, false, now()), "
                    "('admin2@x.test', 'h', 'admin', true, false, now())"
                ))
                conn.execute(text("INSERT INTO runners (name, kind, status) VALUES ('old-mock', 'mock', 'online')"))
                conn.execute(text("INSERT INTO runners (name, kind, status) VALUES ('old-ssh', 'ssh', 'offline')"))
            command.upgrade(cfg, "head")
            with engine.begin() as conn:
                admins = list(conn.execute(text("SELECT id FROM users WHERE role = 'admin' ORDER BY id")).scalars())
                admin1, admin2 = admins
                owners = list(conn.execute(text("SELECT DISTINCT owner_id FROM runners")).scalars())
                assert owners == [admin1]
                assert conn.execute(text("SELECT count(*) FROM runners WHERE agent_installed = false")).scalar_one() == 2
                # The global unique on name is gone: a second owner may reuse a name.
                conn.execute(text("INSERT INTO runners (name, kind, status, owner_id) VALUES ('old-mock', 'mock', 'online', :o)"),
                             {"o": admin2})
                # ...but the same owner still cannot.
                with pytest.raises(Exception):
                    with conn.begin_nested():
                        conn.execute(text("INSERT INTO runners (name, kind, status, owner_id) VALUES ('old-mock', 'mock', 'online', :o)"),
                                     {"o": admin2})
        finally:
            engine.dispose()
    finally:
        with psycopg.connect(host=host, port=port, user=user, password=password, dbname="postgres", autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
