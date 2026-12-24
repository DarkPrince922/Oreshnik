"""Администратор может запретить пользователю локальный раннер (Strix + Docker на сервере панели)."""

from app.core.db import SessionLocal
from app.models import Role, Runner, RunnerKind, RunnerStatus, User
from app.services import agent_runner
from tests.conftest import auth_headers, make_profile, make_user


def me(client, headers) -> dict:
    return client.get("/api/auth/me", headers=headers).json()


def test_operator_can_create_local_runner_by_default(client, operator):
    r = client.post("/api/runners", headers=operator, json={"name": "local-1", "kind": "local"})
    assert r.status_code == 201
    assert me(client, operator)["local_runner_access"] is True


def test_admin_can_forbid_local_runner_to_a_user(client, admin, operator):
    op = make_user("forbid@example.com", role=Role.operator)
    h = auth_headers(client, "forbid@example.com")
    rid = client.post("/api/runners", headers=h, json={"name": "loc", "kind": "local"}).json()["id"]
    h_admin = admin

    r = client.patch(f"/api/users/{op.id}", headers=h_admin, json={"local_runner_access": False})
    assert r.status_code == 200 and r.json()["local_runner_access"] is False
    assert me(client, h)["local_runner_access"] is False

    # Новый локальный раннер запрещён, SSH и mock — нет.
    r = client.post("/api/runners", headers=h, json={"name": "loc2", "kind": "local"})
    assert r.status_code == 403 and "Локальный раннер запрещён" in r.json()["detail"]
    assert client.post("/api/runners", headers=h, json={"name": "m", "kind": "mock"}).status_code == 201

    # Уже созданный локальный раннер виден (его можно удалить), но проверять/менять/использовать нельзя.
    rows = client.get("/api/runners", headers=h).json()
    assert any(x["id"] == rid and x["kind"] == "local" for x in rows)
    assert client.post(f"/api/runners/{rid}/check", headers=h).status_code == 403
    assert client.patch(f"/api/runners/{rid}", headers=h, json={"name": "renamed"}).status_code == 403
    assert client.delete(f"/api/runners/{rid}", headers=h).status_code == 204


def test_forbidden_local_runner_cannot_be_used_for_scans_schedules_or_code(client, admin, operator, monkeypatch):
    from app.api import scans as scans_api

    monkeypatch.setattr(scans_api.scan_run, "delay", lambda *_a, **_k: None)
    op_id = me(client, operator)["id"]
    prof = make_profile(op_id)
    with SessionLocal() as db:
        runner = Runner(name="loc", kind=RunnerKind.local, status=RunnerStatus.online, owner_id=op_id)
        db.add(runner)
        db.commit()
        rid = runner.id

    # Пока разрешено — скан создаётся.
    r = client.post("/api/scans", headers=operator, json={"targets": ["https://example.com"], "runner_id": rid, "llm_profile_id": prof.id})
    assert r.status_code == 201

    assert client.patch(f"/api/users/{op_id}", headers=admin, json={"local_runner_access": False}).status_code == 200

    r = client.post("/api/scans", headers=operator, json={"targets": ["https://example.com"], "runner_id": rid, "llm_profile_id": prof.id})
    assert r.status_code == 403 and "Локальный раннер запрещён" in r.json()["detail"]

    r = client.post("/api/schedules", headers=operator, json={
        "name": "s", "cron": "0 3 * * *", "targets": ["https://example.com"],
        "runner_id": rid, "llm_profile_id": prof.id, "max_budget": 5.0,
    })
    assert r.status_code == 403 and "Локальный раннер запрещён" in r.json()["detail"]

    # «Код» больше не выбирает локальный раннер по умолчанию.
    with SessionLocal() as db:
        user = db.get(User, op_id)
        sel = agent_runner.select_runner(db, user)
        assert sel.status == "needs_runner"
        assert sel.runner is None

    # После снятия запрета всё снова работает.
    assert client.patch(f"/api/users/{op_id}", headers=admin, json={"local_runner_access": True}).status_code == 200
    r = client.post("/api/scans", headers=operator, json={"targets": ["https://example.com"], "runner_id": rid, "llm_profile_id": prof.id})
    assert r.status_code == 201
    with SessionLocal() as db:
        sel = agent_runner.select_runner(db, db.get(User, op_id))
        assert sel.status == "ready" and sel.runner.id == rid


def test_admins_are_never_restricted(client, admin):
    admin_id = me(client, admin)["id"]
    r = client.patch(f"/api/users/{admin_id}", headers=admin, json={"local_runner_access": False})
    assert r.status_code == 200 and r.json()["local_runner_access"] is False
    # Администратору локальный раннер доступен всё равно.
    assert client.post("/api/runners", headers=admin, json={"name": "admin-local", "kind": "local"}).status_code == 201
