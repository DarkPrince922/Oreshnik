import asyncio
import json
import ssl
import subprocess
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from app.core.config import settings
from app.core.crypto import decrypt, encrypt
from app.core.db import SessionLocal
from app.models import Role
from app.models.vast import VastDeployment
from app.services import vast
from tests.conftest import make_user


MODEL_URL = "https://huggingface.co/example/model/blob/main/example-q4.gguf"


def test_vast_rent_to_codex_profile(client, admin, operator, monkeypatch):
    outbound = []

    def provider(key, method, path, **kwargs):
        assert key == "test-vast-key"
        outbound.append((method, path))
        if path.endswith("users/current"):
            return {"balance": 15.25}
        if path.endswith("gpu_names/unique/"):
            return {"gpu_names": ["RTX PRO 6000 S", "RTX PRO 6000 WS", "RTX 4090"]}
        if path.endswith("bundles/"):
            query = kwargs["json"]
            if "id" not in query:
                assert query["gpu_name"] == {"in": ["RTX_PRO_6000_S", "RTX_PRO_6000_WS"]}
            assert query["allocated_storage"] == 125
            return {"offers": [{"id": 11, "gpu_name": "RTX PRO 6000 S", "gpu_ram": 97887, "dph_total": 1.25}]}
        if path.endswith("asks/11/"):
            assert kwargs["json"]["env"] == {"-p 8443:8443/tcp": "1"}
            assert "/resolve/main/example-q4.gguf" in kwargs["json"]["onstart"]
            assert "--ctx-size 256000 --temp 0.5" in kwargs["json"]["onstart"]
            subprocess.run(["bash", "-n"], input=kwargs["json"]["onstart"], text=True, check=True)
            return {"new_contract": 22}
        if method == "DELETE":
            return {"success": True}
        assert path.endswith("instances/22/")
        return {"instances": {"actual_status": "running", "public_ipaddr": "1.1.1.1",
                              "ports": {"8443/tcp": [{"HostPort": "49152"}]}}}

    async def upstream(request):
        assert request.url.host == "1.1.1.1"
        assert request.url.port == 49152
        assert request.extensions["sni_hostname"] == vast.TLS_NAME
        assert request.headers["authorization"].startswith("Bearer ")
        assert request.headers["content-type"] == "application/json"
        if b'"stream":true' in request.content:
            return httpx.Response(200, text="data: example\n\n", headers={"Content-Type": "text/event-stream"})
        assert json.loads(request.content)["reasoning"] == {"effort": "xhigh"}
        return httpx.Response(200, json={"output": [{"type": "message"}]})

    monkeypatch.setattr(vast, "vast", provider)
    monkeypatch.setattr(vast, "model_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    assert client.put("/api/vast/account", headers=operator, json={"api_key": "test-vast-key"}).status_code == 403
    response = client.put("/api/vast/account", headers=admin, json={"api_key": "test-vast-key"})
    assert response.json() == {"configured": True, "balance": 15.25}
    offer = client.post("/api/vast/offers", headers=admin, json={"gpu": "RTX PRO 6000"}).json()[0]
    assert offer["hourly"] == 1.25
    request_id = uuid4()
    body = {"request_id": str(request_id), "offer_id": 11, "gguf_url": MODEL_URL, "gpu": "RTX PRO 6000", "maximum": 1.25}
    for _ in range(2):
        response = client.post("/api/vast/deployments", headers=admin, json=body)
        assert response.status_code == 202, response.text
        assert response.json()["instance_id"] == 22
    assert outbound.count(("PUT", "/api/v0/asks/11/")) == 1
    assert client.get("/api/llm-profiles", headers=admin).json() == []
    asyncio.run(vast.reconcile(request_id.hex))
    assert client.get("/api/vast/deployments", headers=admin).json()[0]["status"] == "ready"
    assert client.get("/api/vast/deployments", headers=admin).json()[0]["model"] == "example-q4"
    profile = client.get("/api/llm-profiles", headers=admin).json()[0]
    assert profile["codex_only"] is True
    monkeypatch.setattr(settings, "agent_token", "test-agent-token")
    session = client.post("/api/agent/sessions", headers=admin, json={"llm_profile_id": profile["id"]})
    assert session.status_code == 201
    assert session.json()["reasoning_effort"] == "xhigh"
    assert session.json()["context_window"] == 256_000
    assert client.get("/api/llm-profiles?scan_compatible=true", headers=admin).json() == []
    relay = profile["base_url"].removeprefix(settings.vast_relay_base) + "/responses"
    assert client.post(relay, headers=admin, json={}).status_code == 401
    with SessionLocal() as db:
        row = db.get(VastDeployment, request_id.hex)
        token = decrypt(row.relay_key_enc)
    streamed = client.post(relay, headers={"Authorization": f"Bearer {token}"}, json={"stream": True})
    assert streamed.status_code == 200
    assert streamed.text == "data: example\n\n"
    assert client.delete(f"/api/vast/deployments/{request_id.hex}", headers=admin).json()["status"] == "destroyed"
    assert client.get("/api/llm-profiles", headers=admin).json() == []


def test_vast_model_file_and_pinned_tls(tmp_path):
    cert, key = vast.certificate_pair()
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert_path = tmp_path / "server.crt"
    key_path = tmp_path / "server.key"
    cert_path.write_text(cert)
    key_path.write_text(key)
    server_context.load_cert_chain(cert_path, key_path)

    async def respond(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
        await writer.drain()
        writer.close()

    async def check_tls():
        server = await asyncio.start_server(respond, "127.0.0.1", 0, ssl=server_context)
        async with server, vast.model_client(cert) as model_client:
            port = server.sockets[0].getsockname()[1]
            request = vast.model_request(model_client, "GET", f"https://127.0.0.1:{port}/v1", "models", "test")
            assert (await model_client.send(request)).text == "OK"

    asyncio.run(check_tls())
    url, filename, model = vast.model_source(MODEL_URL.replace("example-q4.gguf", "example-q4-00002-of-00003.gguf"))
    script = vast.startup(url, filename, model, "test", cert, key)
    assert model == "example-q4"
    assert "i<= 3" in script
    assert "--model ./example-q4-00001-of-00003.gguf" in script
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def deployment(owner, state, instance=None):
    did = uuid4().hex
    with SessionLocal() as db:
        db.add(VastDeployment(
            id=did, user_id=owner, status=state, instance_id=instance,
            offer_id=11, hourly=1.25, label=f"test-{did}", model="demo",
            vast_key_enc=encrypt("fake"), remote_key_enc=encrypt("fake"),
            relay_key_enc=encrypt("fake"), certificate="unused",
            created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        ))
        db.commit()
    return did


def test_keep_track_of_active_rental_on_user_delete(client, admin, monkeypatch):
    owner = make_user("second-admin@example.com", role=Role.admin)
    did = deployment(owner.id, "installing", instance=22)
    other = deployment(owner.id, "failed", instance=23)
    calls = []

    def provider(key, method, path, **kwargs):
        calls.append((method, path))
        return {"success": True}

    monkeypatch.setattr(vast, "vast", provider)
    r = client.delete(f"/api/users/{owner.id}", headers=admin)
    with SessionLocal() as db:
        tracked = db.get(VastDeployment, did) is not None
    assert r.status_code == 409 and tracked and not calls
    assert did in r.json()["detail"] and other in r.json()["detail"]


def test_lookup_404_is_not_confirmation_of_deletion(client, admin, monkeypatch):
    uid = client.get("/api/auth/me", headers=admin).json()["id"]
    did = deployment(uid, "unconfirmed")
    calls = []

    def provider(key, method, path, **kwargs):
        calls.append((method, path))
        try:
            httpx.Response(404, request=httpx.Request(method, "https://example.invalid" + path)).raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise vast.VastError("Vast.ai вернул HTTP 404") from exc

    monkeypatch.setattr(vast, "vast", provider)
    r = client.delete(f"/api/vast/deployments/{did}", headers=admin)
    with SessionLocal() as db:
        status = db.get(VastDeployment, did).status
    assert r.status_code == 502 and status == "unconfirmed"
    assert calls == [("GET", "/api/v1/instances/")]


@pytest.mark.parametrize("reply", [{}, {"instances": None}, {"instances": [{"label": "demo"}]},
                                   {"instances": [], "next_token": "same-page"}])
def test_incomplete_instance_lookup_cannot_confirm_deletion(monkeypatch, reply):
    pages = iter([reply, reply])
    monkeypatch.setattr(vast, "vast", lambda *args, **kwargs: next(pages))
    with pytest.raises(vast.VastError):
        vast.list_instances("key", "demo")


def test_renting_does_not_get_stuck_on_lookup_errors(client, admin, monkeypatch):
    uid = client.get("/api/auth/me", headers=admin).json()["id"]
    did = deployment(uid, "renting")

    def offline(*args, **kwargs):
        raise vast.VastError("No reply")

    monkeypatch.setattr(vast, "vast", offline)
    asyncio.run(vast.reconcile(did))
    row = client.get("/api/vast/deployments", headers=admin).json()[0]
    assert row["status"] == "unconfirmed" and row["label"] in row["detail"]


@pytest.mark.parametrize("status,instance,expected", [
    ("failed", None, 204), ("destroyed", 22, 204), ("failed", 22, 409),
    ("renting", None, 409), ("unconfirmed", None, 409), ("ready", 22, 409),
])
def test_user_deletion_requires_resolved_rentals(client, admin, status, instance, expected):
    owner = make_user("owner@example.com", role=Role.admin)
    deployment(owner.id, status, instance)
    assert client.delete(f"/api/users/{owner.id}", headers=admin).status_code == expected


def test_instance_404_is_idempotent(client, admin, monkeypatch):
    uid = client.get("/api/auth/me", headers=admin).json()["id"]
    did = deployment(uid, "failed", 22)

    def missing(key, method, path, **kwargs):
        assert (method, path) == ("DELETE", "/api/v0/instances/22/")
        try:
            httpx.Response(404, request=httpx.Request(method, "https://example.invalid" + path)).raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise vast.VastError("Vast.ai вернул HTTP 404") from exc

    monkeypatch.setattr(vast, "vast", missing)
    assert client.delete(f"/api/vast/deployments/{did}", headers=admin).json()["status"] == "destroyed"
