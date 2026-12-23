"""«Код» на личном SSH-раннере: agentd на раннере доставляется через SSH direct-tcpip-туннель, сессия закреплена за раннером."""

import io
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from app.core.config import settings
from app.core.crypto import encrypt
from app.core.db import SessionLocal
from app.models import Role, Runner, RunnerKind, RunnerStatus
from app.models.agent import AgentSession
from app.services import agent as agent_service
from app.services import agent_runner, agent_tunnel
from tests.conftest import auth_headers, make_runner, make_ssh_runner, make_user
from tests.test_agent import events, new_session, openai_profile, op_user, send, wait_idle
from tests.test_agentd import TOKEN, agentd  # noqa: F401


@pytest.fixture
def remote(client, agentd, fake_host, monkeypatch):
    agent_runner.reset_cache()
    agent_tunnel.close_all()
    monkeypatch.setattr(settings, "agent_token", TOKEN)
    # Prove traffic goes through the SSH tunnel, never to settings.agent_url.
    monkeypatch.setattr(settings, "agent_url", "http://127.0.0.1:1")
    monkeypatch.setattr(agent_service, "listener_note", lambda: "")
    fake_host.forward_port(8100, agentd.port)
    fake_host.mark_agentd_running()
    user, headers = op_user(client, "remote@example.com")
    runner = make_ssh_runner(fake_host, name="my-box", trusted=True, status=RunnerStatus.online, owner_id=user.id)
    with SessionLocal() as db:
        row = db.get(Runner, runner.id)
        row.agent_installed = True
        row.agent_token_enc = encrypt(TOKEN)
        db.commit()
    yield SimpleNamespace(agentd=agentd, host=fake_host, user=user, headers=headers, runner_id=runner.id)
    agent_tunnel.close_all()
    agent_runner.reset_cache()


def test_health_reaches_agentd_on_the_runner_through_the_ssh_tunnel(client, remote):
    r = client.get("/api/agent/health", headers=remote.headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["state"] == "ready"
    assert body["runner_id"] == remote.runner_id and body["runner_name"] == "my-box" and body["runner_kind"] == "ssh"
    assert remote.host.tcp_requests and remote.host.tcp_requests[0][1] == 8100


def test_session_pins_the_runner_and_runs_a_turn_over_the_tunnel(client, remote):
    s = new_session(client, remote.headers, openai_profile(remote.user.id))
    assert s["runner_id"] == remote.runner_id and s["runner_name"] == "my-box"
    assert send(client, remote.headers, s["id"], "hello").status_code == 202
    wait_idle(s["id"])
    got = events(s["id"])
    assert [e.kind for e in got] == ["user", "turn.started", "item.completed", "turn.completed"]
    assert got[2].payload["item"]["text"] == "Привет! Это ответ."


def test_files_and_archive_go_through_the_tunnel(client, remote):
    s = new_session(client, remote.headers, openai_profile(remote.user.id))
    base = f"/api/agent/sessions/{s['id']}/files"
    assert client.put(f"{base}?path=docs/a.txt", content=b"hello tunnel", headers=remote.headers).status_code == 200
    assert [e["name"] for e in client.get(base, headers=remote.headers).json()["entries"]] == ["docs"]
    assert client.get(f"{base}/content", params={"path": "docs/a.txt"}, headers=remote.headers).json()["text"] == "hello tunnel"
    download = client.get(f"{base}/download", params={"path": "docs/a.txt"}, headers=remote.headers)
    assert download.status_code == 200 and download.content == b"hello tunnel"
    archive = client.get(f"{base}/archive", headers=remote.headers)
    assert archive.status_code == 200 and "docs/a.txt" in zipfile.ZipFile(io.BytesIO(archive.content)).namelist()


def test_fork_keeps_the_runner_and_delete_reaches_the_remote_agentd(client, remote):
    s = new_session(client, remote.headers, openai_profile(remote.user.id))
    send(client, remote.headers, s["id"], "hello")
    wait_idle(s["id"])
    r = client.post(f"/api/agent/sessions/{s['id']}/fork", headers=remote.headers)
    assert r.status_code == 201, r.text
    copy = r.json()
    assert copy["runner_id"] == remote.runner_id
    assert [e.kind for e in events(copy["id"])] == [e.kind for e in events(s["id"])]
    with SessionLocal() as db:
        key = db.get(AgentSession, s["id"]).key
    assert (remote.agentd.module.DATA_DIR / key).is_dir()
    assert client.delete(f"/api/agent/sessions/{s['id']}", headers=remote.headers).status_code == 204
    assert not (remote.agentd.module.DATA_DIR / key).exists()


def test_listener_is_unavailable_for_a_remote_session(client, remote, monkeypatch):
    monkeypatch.setattr(settings, "agent_listener_ports", "4444-4450")
    s = new_session(client, remote.headers, openai_profile(remote.user.id))
    assert client.get(f"/api/agent/sessions/{s['id']}/listener", headers=remote.headers).json()["port"] is None
    r = client.post(f"/api/agent/sessions/{s['id']}/listener", json={"port": 4444}, headers=remote.headers)
    assert r.status_code == 409 and "удалённом раннере" in r.json()["detail"]


def test_another_user_cannot_use_or_even_see_the_runner_for_code(client, remote, monkeypatch):
    monkeypatch.setattr(settings, "agent_manager_socket", "/nonexistent.sock")
    admin = make_user("boss@example.com", role=Role.admin)
    ah = auth_headers(client, "boss@example.com")
    health = client.get("/api/agent/health", headers=ah).json()
    assert health["ok"] is False and health["state"] == "needs_runner" and health["runner_id"] is None
    r = client.post("/api/agent/sessions", json={"llm_profile_id": openai_profile(admin.id).id}, headers=ah)
    assert r.status_code == 409
    from app.services.agent_target import resolve

    with pytest.raises(httpx.ConnectError):
        resolve(admin.id, remote.runner_id)


def test_runner_selection_prefers_ready_ssh_then_local_and_ignores_mock():
    from app.models import User

    user = make_user("sel@example.com")
    with SessionLocal() as db:
        u = db.get(User, user.id)

    def pick():
        with SessionLocal() as db:
            return agent_runner.select_runner(db, db.get(User, user.id))

    assert pick().status == "needs_runner"
    mock = make_runner(RunnerKind.mock, "m", owner_id=user.id)
    assert pick().status == "needs_runner"
    local = make_runner(RunnerKind.local, "l", owner_id=user.id)
    sel = pick()
    assert sel.status == "ready" and sel.runner.id == local.id
    ssh = make_runner(RunnerKind.ssh, "s", owner_id=user.id)
    # A ready local runner covers Code while the SSH runner has no Code yet.
    sel = pick()
    assert sel.status == "ready" and sel.runner.id == local.id
    with SessionLocal() as db:
        db.get(Runner, local.id).status = RunnerStatus.offline
        db.commit()
    # With no ready local runner, an SSH runner without Code asks for installation.
    sel = pick()
    assert sel.status == "needs_install" and sel.runner.id == ssh.id and "ключ" in sel.detail
    with SessionLocal() as db:
        db.get(Runner, ssh.id).status = RunnerStatus.provisioning
        db.commit()
    assert "установка" in pick().detail
    with SessionLocal() as db:
        row = db.get(Runner, ssh.id)
        row.status = RunnerStatus.online
        row.ssh_host_key = "ssh-ed25519 AAAA test"
        row.agent_installed = True
        db.commit()
    sel = pick()
    assert sel.status == "ready" and sel.runner.id == ssh.id
    with SessionLocal() as db:
        row = db.get(Runner, ssh.id)
        row.agent_installed = False
        db.commit()
    with SessionLocal() as db:
        db.get(Runner, local.id).status = RunnerStatus.online
        db.commit()
    # SSH is preferred only once it is ready; otherwise the local runner is used.
    sel = pick()
    assert sel.status == "ready" and sel.runner.id == local.id
    with SessionLocal() as db:
        row = db.get(Runner, ssh.id)
        row.agent_installed = True
        row.status = RunnerStatus.offline
        db.commit()
        db.get(Runner, local.id).status = RunnerStatus.offline
        db.commit()
    sel = pick()
    assert sel.status == "offline" and sel.runner.id == ssh.id


def test_tunnel_reconnects_after_the_ssh_connection_drops(remote):
    with SessionLocal() as db:
        runner = db.get(Runner, remote.runner_id)
        first = agent_tunnel.local_port(runner)
        conn, _ = agent_tunnel._tunnels[runner.id]
        assert conn._conn is not None and not conn._conn.is_closed()
        conn.close()
        second = agent_tunnel.local_port(runner)
        new_conn, _ = agent_tunnel._tunnels[runner.id]
        assert new_conn is not conn and not new_conn._conn.is_closed()
        reply = httpx.get(f"http://127.0.0.1:{second}/health", headers={"Authorization": f"Bearer {TOKEN}"}, timeout=10, trust_env=False)
        assert reply.status_code == 200


def test_tunnel_refuses_foreign_runner_lookup(remote):
    from app.services import agent_target

    with pytest.raises(httpx.ConnectError):
        agent_target.resolve(remote.user.id + 1000, remote.runner_id)
