from app.core.db import SessionLocal
from app.models import Runner

KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"


def ssh_body(**over):
    body = {"name": "box", "kind": "ssh", "ssh_host": "10.0.0.5", "ssh_user": "root", "ssh_private_key": KEY}
    body.update(over)
    return body


def test_owners_manage_their_runners_and_viewers_cannot(client, admin, operator, viewer):
    # Operator creates and manages their own runner; viewer has no access at all.
    own = client.post("/api/runners", headers=operator, json={"name": "m", "kind": "mock"})
    assert own.status_code == 201 and own.json()["is_own"] is True
    rid = own.json()["id"]
    assert client.post(f"/api/runners/{rid}/check", headers=operator).status_code == 200
    assert client.patch(f"/api/runners/{rid}", headers=operator, json={"name": "m2"}).status_code == 200
    assert client.delete(f"/api/runners/{rid}", headers=operator).status_code == 204

    # Viewers cannot create or touch runners.
    assert client.post("/api/runners", headers=viewer, json={"name": "v", "kind": "mock"}).status_code == 403
    assert client.delete("/api/runners/1", headers=viewer).status_code == 403
    assert client.post("/api/runners/1/check", headers=viewer).status_code == 403

    # A runner owned by someone else is invisible / untouchable even for an admin.
    admin_r = client.post("/api/runners", headers=admin, json={"name": "a", "kind": "mock"}).json()
    assert client.delete(f"/api/runners/{admin_r['id']}", headers=operator).status_code == 404
    assert client.post(f"/api/runners/{admin_r['id']}/check", headers=operator).status_code == 404
    op_r = client.post("/api/runners", headers=operator, json={"name": "o", "kind": "mock"}).json()
    assert client.patch(f"/api/runners/{op_r['id']}", headers=admin, json={"name": "hijack"}).status_code == 404
    assert client.post(f"/api/runners/{op_r['id']}/check", headers=admin).status_code == 404
    assert client.get("/api/runners").status_code == 401


def test_ssh_runner_requires_connection_details(client, admin):
    assert client.post("/api/runners", headers=admin, json={"name": "x", "kind": "ssh"}).status_code == 422
    assert client.post("/api/runners", headers=admin, json=ssh_body(ssh_private_key="not a key")).status_code == 422
    assert client.post("/api/runners", headers=admin, json=ssh_body(ssh_host=None)).status_code == 422


def test_ssh_key_is_encrypted_and_never_returned(client, admin):
    r = client.post("/api/runners", headers=admin, json=ssh_body())
    assert r.status_code == 201
    assert "PRIVATE KEY" not in r.text and r.json()["has_ssh_key"] is True
    assert "PRIVATE KEY" not in client.get("/api/runners", headers=admin).text
    with SessionLocal() as db:
        assert "PRIVATE KEY" not in db.query(Runner).one().ssh_key_enc


def test_foreign_runners_are_status_only_and_invisible_to_operators(client, admin, operator):
    client.post("/api/runners", headers=admin, json=ssh_body(name="admin-box"))
    # Operator does not see the admin's runner at all.
    assert client.get("/api/runners", headers=operator).json() == []
    # The admin sees the operator's runner only as status: no connection details, secrets or controls.
    client.post("/api/runners", headers=operator, json=ssh_body(name="op-box", ssh_host="10.0.0.6"))
    rows = client.get("/api/runners", headers=admin).json()
    own = next(r for r in rows if r["name"] == "admin-box")
    foreign = next(r for r in rows if r["name"] == "op-box")
    assert own["is_own"] is True and own["ssh_host"] == "10.0.0.5" and own["ssh_user"] == "root"
    assert foreign["is_own"] is False and foreign["owner_email"]
    assert foreign["ssh_host"] is None and foreign["ssh_user"] is None and foreign["ssh_port"] is None
    assert foreign["has_ssh_key"] is False and foreign["has_ssh_password"] is False
    assert foreign["ssh_host_key_fingerprint"] is None and foreign["ssh_host_key_pending_fingerprint"] is None
    assert foreign["max_scans_per_user"] is None and foreign["max_targets"] is None
    assert foreign["has_provision_log"] is False
    # And the admin's own list still includes the full owned object.
    op_rows = client.get("/api/runners", headers=operator).json()
    assert [r["name"] for r in op_rows] == ["op-box"] and op_rows[0]["ssh_host"] == "10.0.0.6"


def test_ssh_fields_are_dropped_for_non_ssh_kinds(client, admin):
    r = client.post("/api/runners", headers=admin, json={"name": "m", "kind": "mock", "ssh_host": "h", "ssh_user": "u", "ssh_private_key": KEY})
    assert r.status_code == 201 and r.json()["ssh_host"] is None and r.json()["has_ssh_key"] is False


def test_duplicate_runner_name_conflicts(client, admin):
    client.post("/api/runners", headers=admin, json={"name": "m", "kind": "mock"})
    assert client.post("/api/runners", headers=admin, json={"name": "m", "kind": "local"}).status_code == 409


def test_update_keeps_ssh_key_unless_replaced(client, admin):
    rid = client.post("/api/runners", headers=admin, json=ssh_body()).json()["id"]
    r = client.patch(f"/api/runners/{rid}", headers=admin, json={"name": "renamed", "ssh_host": "10.0.0.9"})
    assert r.status_code == 200 and r.json()["name"] == "renamed" and r.json()["ssh_host"] == "10.0.0.9"
    assert r.json()["has_ssh_key"] is True


def test_check_mock_runner_goes_online(client, admin):
    rid = client.post("/api/runners", headers=admin, json={"name": "m", "kind": "mock"}).json()["id"]
    assert client.get("/api/runners", headers=admin).json()[0]["status"] == "offline"
    r = client.post(f"/api/runners/{rid}/check", headers=admin)
    assert r.status_code == 200 and r.json()["status"] == "online" and r.json()["last_seen_at"]


def test_check_local_runner_reports_what_is_missing(client, admin, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    rid = client.post("/api/runners", headers=admin, json={"name": "l", "kind": "local"}).json()["id"]
    r = client.post(f"/api/runners/{rid}/check", headers=admin).json()
    assert r["status"] == "offline" and "strix CLI" in r["status_detail"] and "docker CLI" in r["status_detail"]


def test_check_when_worker_is_unreachable_marks_offline(client, admin, monkeypatch):
    from app.api import runners as runners_api

    class Boom:
        def delay(self, *_):
            raise ConnectionError("broker down")

    monkeypatch.setattr(runners_api, "runner_check", Boom())
    rid = client.post("/api/runners", headers=admin, json={"name": "m", "kind": "mock"}).json()["id"]
    r = client.post(f"/api/runners/{rid}/check", headers=admin).json()
    assert r["status"] == "offline" and "Воркер" in r["status_detail"]


def test_missing_runner_is_404(client, admin):
    assert client.post("/api/runners/999/check", headers=admin).status_code == 404
    assert client.delete("/api/runners/999", headers=admin).status_code == 404
    assert client.patch("/api/runners/999", headers=admin, json={"name": "x"}).status_code == 404
