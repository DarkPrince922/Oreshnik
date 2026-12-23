import secrets
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, SecretStr, StringConstraints
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.api.deps import require_admin
from app.core.crypto import decrypt, encrypt
from app.core.db import SessionLocal, get_db
from app.models.llm_profile import LLMProfile
from app.models.user import User
from app.models.vast import VastAccount, VastDeployment
from app.services import vast

router = APIRouter(prefix="/api/vast", tags=["vast"])
Admin = Annotated[User, Depends(require_admin)]
DB = Annotated[Session, Depends(get_db)]


class AccountIn(BaseModel):
    api_key: SecretStr = Field(min_length=1, max_length=500)


class SearchIn(BaseModel):
    gpu: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""
    vram: int = Field(default=96, ge=0, le=512)
    minimum: float = Field(default=1, ge=0, le=100)
    maximum: float = Field(default=1.5, gt=0, le=100)
    disk: int = Field(default=125, ge=20, le=1000)


class RentIn(SearchIn):
    request_id: UUID
    offer_id: int = Field(gt=0)
    gguf_url: str = Field(max_length=1000)


def _key(db: Session, user: User) -> str:
    account = db.get(VastAccount, user.id)
    if account is None:
        raise HTTPException(422, "Добавьте API-ключ Vast.ai")
    return decrypt(account.key_enc)


def _balance(key: str) -> float:
    try:
        return float(vast.vast(key, "GET", "/api/v0/users/current")["balance"])
    except (vast.VastError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(502, str(exc) if isinstance(exc, vast.VastError) else "Vast.ai не вернул баланс") from exc


def _search(key: str, body: SearchIn, offer_id: int | None = None) -> list[dict]:
    if body.minimum > body.maximum:
        raise HTTPException(422, "Минимальная цена выше максимальной")
    try:
        return vast.search(key, **body.model_dump(include=set(SearchIn.model_fields)), offer_id=offer_id)
    except vast.VastError as exc:
        raise HTTPException(502, str(exc)) from exc


def _deployment(row: VastDeployment) -> dict:
    return {name: getattr(row, name) for name in (
        "id", "instance_id", "label", "model", "hourly", "status", "detail", "profile_id", "created_at",
    )}


@router.get("/account")
def account(user: Admin, db: DB) -> dict:
    row = db.get(VastAccount, user.id)
    return {"configured": row is not None, "balance": _balance(decrypt(row.key_enc)) if row else None}


@router.put("/account")
def save_account(body: AccountIn, user: Admin, db: DB) -> dict:
    key = body.api_key.get_secret_value().strip()
    if not key or any(c.isspace() for c in key):
        raise HTTPException(422, "Некорректный API-ключ Vast.ai")
    balance = _balance(key)
    db.merge(VastAccount(user_id=user.id, key_enc=encrypt(key)))
    db.commit()
    return {"configured": True, "balance": balance}


@router.post("/offers")
def offers(body: SearchIn, user: Admin, db: DB) -> list[dict]:
    return _search(_key(db, user), body)


@router.get("/deployments")
def deployments(user: Admin, db: DB) -> list[dict]:
    rows = db.scalars(select(VastDeployment).where(VastDeployment.user_id == user.id).order_by(VastDeployment.created_at.desc()))
    return [_deployment(row) for row in rows]


@router.post("/deployments", status_code=202)
def rent(body: RentIn, user: Admin, db: DB) -> dict:
    try:
        url, filename, model = vast.model_source(body.gguf_url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Serialize rent attempts by this account and persist the request before contacting Vast.
    if db.scalar(select(User.id).where(User.id == user.id).with_for_update()) is None:
        raise HTTPException(401, "Аккаунт удалён")
    deployment_id = body.request_id.hex
    existing = db.get(VastDeployment, deployment_id)
    if existing is not None:
        if existing.user_id != user.id:
            raise HTTPException(409, "Запрос уже существует")
        return _deployment(existing)
    pending = db.scalar(select(VastDeployment.id).where(
        VastDeployment.user_id == user.id, VastDeployment.status.in_(("renting", "unconfirmed"))
    ).limit(1))
    if pending:
        raise HTTPException(409, "Ожидается подтверждение предыдущей аренды Vast.ai")
    key = _key(db, user)
    matching = _search(key, body, body.offer_id)
    if not matching:
        raise HTTPException(409, "Предложение изменилось или уже недоступно. Обновите список.")
    certificate, private_key = vast.certificate_pair()
    remote_key = secrets.token_urlsafe(32)
    label = f"oreshnik-{deployment_id}"
    row = VastDeployment(
        id=deployment_id, user_id=user.id, offer_id=body.offer_id, model=model,
        label=label, hourly=matching[0]["hourly"], status="renting",
        detail="Ожидаем подтверждения аренды Vast.ai", remote_key_enc=encrypt(remote_key),
        relay_key_enc=encrypt(secrets.token_urlsafe(32)), vast_key_enc=encrypt(key), certificate=certificate,
    )
    db.add(row)
    db.commit()
    outcome = {}
    try:
        reply = vast.vast(key, "PUT", f"/api/v0/asks/{body.offer_id}/", json={
            "client_id": "me", "image": vast.IMAGE, "disk": body.disk, "label": label,
            "runtype": "ssh_proxy", "target_state": "running", "cancel_unavail": True, "force": False,
            "env": {f"-p {vast.PORT}:{vast.PORT}/tcp": "1"},
            "onstart": vast.startup(url, filename, model, remote_key, certificate, private_key),
        })
        instance_id = int(reply["new_contract"])
        if instance_id <= 0:
            raise ValueError("Invalid Vast.ai instance ID")
    except (vast.VastError, KeyError, TypeError, ValueError) as exc:
        # A definitive client error is safe to retry on a new offer. A timeout is not.
        cause = exc.__cause__
        if isinstance(cause, httpx.HTTPStatusError) and 400 <= cause.response.status_code < 500:
            outcome = {"status": "failed", "detail": str(exc)}
    else:
        outcome = {"instance_id": instance_id, "status": "installing",
                   "detail": "Инстанс арендован. Ожидаем загрузки GGUF."}
    if outcome:
        db.execute(update(VastDeployment).where(
            VastDeployment.id == deployment_id, VastDeployment.status == "renting",
        ).values(**outcome))
        db.commit()
    return _deployment(row)


@router.delete("/deployments/{deployment_id}")
def destroy(deployment_id: str, user: Admin, db: DB) -> dict:
    row = db.scalar(select(VastDeployment).where(
        VastDeployment.id == deployment_id, VastDeployment.user_id == user.id,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Развёртывание не найдено")
    if row.status == "destroyed":
        return _deployment(row)
    if row.status == "renting":
        raise HTTPException(409, "Дождитесь подтверждения Vast.ai")
    key = decrypt(row.vast_key_enc)
    if row.instance_id is None and row.status == "unconfirmed":
        try:
            found = vast.list_instances(key, row.label)
        except vast.VastError as exc:
            raise HTTPException(502, str(exc)) from exc
        if len(found) > 1:
            raise HTTPException(409, "Vast.ai вернул несколько инстансов. Проверьте раздел Instances.")
        if found:
            row.instance_id = found[0]["id"]
    if row.instance_id is not None:
        try:
            vast.vast(key, "DELETE", f"/api/v0/instances/{row.instance_id}/")
        except vast.VastError as exc:
            # Only a 404 for this exact instance confirms it is already gone.
            cause = exc.__cause__
            if not isinstance(cause, httpx.HTTPStatusError) or cause.response.status_code != 404:
                raise HTTPException(502, str(exc)) from exc
    if row.profile_id is not None:
        profile = db.get(LLMProfile, row.profile_id)
        if profile is not None:
            db.delete(profile)
        row.profile_id = None
    row.status = "destroyed"
    row.detail = ""
    db.commit()
    return _deployment(row)


@router.api_route("/inference/{deployment_id}/v1/{route:path}", methods=["GET", "POST"], include_in_schema=False)
async def inference(
    deployment_id: str, route: Literal["responses", "models", "responses/input_tokens"],
    request: Request, authorization: Annotated[str, Header()] = "",
):
    if (request.method == "GET") != (route == "models"):
        raise HTTPException(405)
    with SessionLocal() as db:
        row = db.get(VastDeployment, deployment_id)
        if row is None or row.status != "ready" or row.profile_id is None or not row.endpoint:
            raise HTTPException(404)
        if not secrets.compare_digest(
            authorization.encode(), f"Bearer {decrypt(row.relay_key_enc)}".encode()
        ):
            raise HTTPException(401)
        endpoint, certificate, upstream_key = row.endpoint, row.certificate, decrypt(row.remote_key_enc)

    client = vast.model_client(certificate)
    try:
        outgoing = vast.model_request(
            client, request.method, endpoint, route, upstream_key,
            content=await request.body(),
        )
        if request.method == "POST":
            outgoing.headers["Content-Type"] = "application/json"
        upstream = await client.send(outgoing, stream=True)
    except BaseException as exc:
        await client.aclose()
        if isinstance(exc, httpx.HTTPError):
            raise HTTPException(502, "Сервер модели Vast.ai недоступен") from exc
        raise

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        stream(), status_code=upstream.status_code, media_type=upstream.headers.get("content-type"),
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )
