"""Vast.ai provisioning for the coding chat's managed llama.cpp profiles."""

import asyncio
import ipaddress
import json
import logging
import re
import secrets
import shlex
import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import select

from app.core.config import settings
from app.core.crypto import decrypt, encrypt
from app.core.db import SessionLocal
from app.models.llm_profile import LLMProfile, Provider
from app.models.vast import VastDeployment
from app.services.llm import key_hint

API = "https://console.vast.ai"
IMAGE = "ghcr.io/ggml-org/llama.cpp@sha256:65ff7e3c92332ddce51a755b4f00533338ddb19e0faeb99c0a28d72a078419ae"
TLS_NAME = "oreshnik-llm"
PORT = 8443
CONTEXT_TOKENS = 256_000
TEMPERATURE = 0.5
REASONING_EFFORT = "xhigh"
PENDING = ("renting", "installing")
log = logging.getLogger(__name__)


class VastError(Exception):
    pass


def vast(key: str, method: str, path: str, **kwargs):
    try:
        response = httpx.request(method, API + path, headers={"Authorization": f"Bearer {key}"}, timeout=15, **kwargs)
        response.raise_for_status()
        result = response.json()
    except httpx.HTTPStatusError as exc:
        raise VastError(f"Vast.ai вернул HTTP {exc.response.status_code}") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise VastError("Не удалось получить ответ от Vast.ai") from exc
    if isinstance(result, dict) and result.get("success") is False:
        raise VastError("Vast.ai отклонил запрос")
    return result


def offer_query(disk: int, maximum: float) -> dict:
    return {
        "verified": {"eq": True}, "external": {"eq": False},
        "rentable": {"eq": True}, "rented": {"eq": False},
        "num_gpus": {"eq": 1}, "cuda_max_good": {"gte": 12.8},
        "direct_port_count": {"gte": 1}, "disk_space": {"gte": disk},
        "dph_total": {"lte": maximum}, "allocated_storage": disk,
        "type": "on-demand", "order": [["dph_total", "asc"]], "limit": 100,
    }


def search(key: str, *, gpu: str, vram: int, minimum: float, maximum: float, disk: int,
           offer_id: int | None = None) -> list[dict]:
    query = offer_query(disk, maximum)
    if offer_id is not None:
        query["id"] = {"eq": offer_id}
    if gpu and offer_id is None:
        names = vast(key, "GET", "/api/v0/gpu_names/unique/").get("gpu_names", [])
        needle = gpu.casefold().replace("_", " ")
        matches = [name.replace(" ", "_").replace("-", "_") for name in names if needle in name.casefold()]
        if not matches:
            return []
        query["gpu_name"] = {"in": matches}
    if vram:
        query["gpu_ram"] = {"gte": vram * 1000}
    query["dph_total"]["gte"] = minimum
    result = vast(key, "POST", "/api/v0/bundles/", json=query)
    return [
        {"id": row["id"], "gpu": row["gpu_name"], "vram": row["gpu_ram"] / 1000,
         "hourly": row["dph_total"], "location": row.get("geolocation")}
        for row in result.get("offers", [])
        if minimum <= row["dph_total"] <= maximum and (offer_id is None or row["id"] == offer_id)
    ]


def model_source(url: str) -> tuple[str, str, str]:
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    if (parsed.scheme != "https" or parsed.netloc != "huggingface.co" or len(parts) < 5
            or parts[2] not in ("blob", "resolve") or not parts[-1].lower().endswith(".gguf")):
        raise ValueError("Укажите ссылку Hugging Face на конкретный файл .gguf")
    if any(unquote(part) in ("", ".", "..") or any(ord(c) < 32 for c in unquote(part)) for part in parts):
        raise ValueError("Некорректный путь к GGUF")
    parts[2] = "resolve"
    filename = unquote(parts[-1])
    if "/" in filename or "\\" in filename or not 5 < len(filename) <= 180:
        raise ValueError("Некорректное имя файла GGUF")
    shard = re.fullmatch(r"(.+)-(\d{5})-of-(\d{5})\.gguf", filename, re.IGNORECASE)
    if shard and not 1 <= int(shard[2]) <= int(shard[3]) <= 128:
        raise ValueError("Некорректный номер части GGUF")
    stem = shard[1] if shard else filename[:-5]
    model = re.sub(r"[^A-Za-z0-9_.@+-]+", "-", stem).lstrip("_.@+-")
    if not model:
        raise ValueError("В имени GGUF нет допустимого идентификатора модели")
    return f"https://huggingface.co/{'/'.join(parts)}", filename, model


def certificate_pair() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, TLS_NAME)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(TLS_NAME)]), critical=False)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode())


def startup(url: str, filename: str, model: str, token: str, certificate: str, private_key: str) -> str:
    q = shlex.quote
    shard = re.fullmatch(r"(.+)-(\d{5})-of-(\d{5})\.gguf", filename, re.IGNORECASE)
    if shard:
        # llama.cpp opens the first shard and locates the others beside it.
        filename = f"{shard[1]}-00001-of-{shard[3]}.gguf"
        encoded_stem = re.sub(r"-\d{5}-of-\d{5}\.gguf$", "", url, flags=re.IGNORECASE)
        downloads = f"""for ((i=1; i<= {int(shard[3])}; i++)); do
    suffix=$(printf -- '-%05d-of-{shard[3]}.gguf' "$i")
    download {q(encoded_stem)}"$suffix" {q(shard[1])}"$suffix"
done"""
    else:
        downloads = f"download {q(url)} {q(filename)}"
    return f"""#!/bin/bash
set -euo pipefail
umask 077
mkdir -p /workspace/oreshnik-llm
cd /workspace/oreshnik-llm
printf '%s' {q(certificate)} > server.crt
printf '%s' {q(private_key)} > server.key
printf '%s\\n' {q(token)} > api.key
download() {{
    if [ ! -s "$2" ]; then
        curl --fail --location --proto '=https' --proto-redir '=https' --retry 4 \
            --output model.partial -- "$1"
        test "$(head -c 4 model.partial)" = GGUF
        mv -- model.partial "$2"
    fi
}}
{downloads}
exec /app/llama-server --host 0.0.0.0 --port {PORT} --model {q('./' + filename)} \
    --alias {q(model)} --api-key-file api.key --ssl-cert-file server.crt --ssl-key-file server.key \
    --n-gpu-layers 999 --ctx-size {CONTEXT_TOKENS} --temp {TEMPERATURE} --parallel 1 --jinja
"""


def instance_endpoint(row: dict) -> str | None:
    try:
        ip = ipaddress.IPv4Address(row.get("public_ipaddr", ""))
        port = int(row["ports"][f"{PORT}/tcp"][0]["HostPort"])
    except (ValueError, KeyError, TypeError, IndexError):
        return None
    if not ip.is_global or ip.is_multicast or not 1 <= port <= 65535:
        return None
    return f"https://{ip}:{port}/v1"


def model_client(certificate: str) -> httpx.AsyncClient:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=certificate)
    # This one deployment's leaf is the trust anchor, even when it is self-signed.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return httpx.AsyncClient(verify=context, trust_env=False, timeout=httpx.Timeout(300, connect=6))


def model_request(client: httpx.AsyncClient, method: str, endpoint: str, route: str, key: str, **kwargs):
    return client.build_request(method, f"{endpoint}/{route}", headers={"Authorization": f"Bearer {key}"},
                                extensions={"sni_hostname": TLS_NAME}, **kwargs)


def list_instances(key: str, label: str) -> list[dict]:
    rows = []
    seen_tokens = set()
    params = {"select_filters": {"label": {"eq": label}}, "limit": 25}
    while True:
        result = vast(key, "GET", "/api/v1/instances/", params={
            name: value if not isinstance(value, dict) else json.dumps(value)
            for name, value in params.items()
        })
        if not isinstance(result, dict) or not isinstance(result.get("instances"), list):
            raise VastError("Vast.ai не вернул список инстансов")
        for row in result["instances"]:
            if not isinstance(row, dict):
                raise VastError("Некорректный список инстансов Vast.ai")
            if row.get("label") == label:
                if type(row.get("id")) is not int or row["id"] <= 0:
                    raise VastError("Vast.ai не вернул номер инстанса")
                rows.append(row)
        token = result.get("next_token")
        if not token:
            return rows
        if not isinstance(token, str) or token in seen_tokens:
            raise VastError("Не удалось получить полный список инстансов Vast.ai")
        seen_tokens.add(token)
        params["after_token"] = token


async def reconcile(deployment_id: str) -> None:
    with SessionLocal() as db:
        row = db.scalar(select(VastDeployment).where(
            VastDeployment.id == deployment_id,
        ).with_for_update(skip_locked=True))
        if row is None or row.status not in PENDING:
            return
        key = decrypt(row.vast_key_enc)
        age = datetime.now(timezone.utc) - row.created_at
        if row.instance_id is None:
            # A timeout and a missing result both count towards the confirmation deadline.
            try:
                found = await asyncio.to_thread(list_instances, key, row.label)
                row.detail = "Ожидаем подтверждения аренды Vast.ai"
            except (VastError, httpx.HTTPError, ValueError):
                found = []
                row.detail = "Не удалось получить список инстансов Vast.ai."
            if len(found) == 1:
                row.instance_id = found[0]["id"]
                row.status = "installing"
                row.detail = "Инстанс арендован. Ожидаем загрузки GGUF."
            elif age >= timedelta(minutes=5):
                row.status = "unconfirmed"
                row.detail = f"Аренда не подтверждена. Проверьте метку {row.label} в разделе Instances на Vast.ai."
            db.commit()
            return
        try:
            result = await asyncio.to_thread(vast, key, "GET", f"/api/v0/instances/{row.instance_id}/", params={"owner": "me"})
            instance = result.get("instances") or {}
            endpoint = instance_endpoint(instance)
            if endpoint and instance.get("actual_status") == "running":
                async with model_client(row.certificate) as client:
                    request = model_request(
                        client, "POST", endpoint, "responses", decrypt(row.remote_key_enc),
                        json={
                            "model": row.model, "input": "Reply with OK.", "max_output_tokens": 64,
                            "reasoning": {"effort": REASONING_EFFORT},
                        },
                        timeout=15,
                    )
                    reply = await client.send(request)
                    reply.raise_for_status()
                    if not reply.json().get("output"):
                        raise VastError("Сервер пока не вернул результат через Responses API")
                relay_url = f"{settings.vast_relay_base.rstrip('/')}/api/vast/inference/{row.id}/v1"
                profile = LLMProfile(user_id=row.user_id, name=f"Vast.ai · {row.model[:70]} · {row.id[-8:]}",
                                     provider=Provider.custom,
                                     model=row.model, models=[row.model], base_url=relay_url, codex_only=True,
                                     api_key_enc=row.relay_key_enc, api_key_hint=key_hint(decrypt(row.relay_key_enc)))
                db.add(profile)
                db.flush()
                row.profile_id = profile.id
                row.endpoint = endpoint
                row.status = "ready"
                row.detail = ""
            else:
                row.detail = "Ожидаем запуска контейнера и сетевого порта Vast.ai"
        except (VastError, httpx.HTTPError, ValueError):
            row.detail = "Ожидаем скачивания GGUF, загрузки модели и ответа Responses API"
        if row.status == "installing" and age > timedelta(minutes=45):
            row.status = "failed"
            row.detail = "Модель не ответила за 45 минут. Проверьте логи инстанса в Vast.ai или удалите аренду здесь."
        db.commit()


def pending_ids() -> list[str]:
    with SessionLocal() as db:
        return list(db.scalars(select(VastDeployment.id).where(VastDeployment.status.in_(PENDING))))


async def watch() -> None:
    while True:
        try:
            for deployment_id in await asyncio.to_thread(pending_ids):
                try:
                    await reconcile(deployment_id)
                except Exception:
                    log.exception("Vast deployment reconciliation failed for %s", deployment_id)
        except Exception:
            log.exception("Could not read Vast deployments")
        await asyncio.sleep(10)
