import asyncio
import json
import ssl
import subprocess
from uuid import uuid4

import httpx

from app.core.config import settings
from app.core.crypto import decrypt
from app.core.db import SessionLocal
from app.models.vast import VastDeployment
from app.services import vast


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
