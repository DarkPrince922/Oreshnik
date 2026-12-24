from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import require_admin
from app.core.db import get_db
from app.core.security import hash_password
from app.models.user import Role, User
from app.models.vast import VastDeployment
from app.services.agent_listener import revoke_user
from app.schemas.user import UserCreate, UserOut, UserUpdate

router = APIRouter(prefix="/api/users", tags=["users"])


def _get_or_404(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Пользователь не найден")
    return user


@router.get("", response_model=list[UserOut])
def list_users(_: User = Depends(require_admin), db: Session = Depends(get_db)) -> list[User]:
    return list(db.scalars(select(User).order_by(User.id)))


@router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    body: UserCreate, _: User = Depends(require_admin), db: Session = Depends(get_db)
) -> User:
    user = User(email=body.email, password_hash=hash_password(body.password), role=body.role)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Пользователь с таким email уже существует")
    db.refresh(user)
    return user


@router.patch("/{user_id}", response_model=UserOut)
def update_user(
    user_id: int,
    body: UserUpdate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> User:
    user = _get_or_404(db, user_id)
    # An admin may not demote or deactivate themselves — prevents locking the
    # panel out of its last administrator.
    if user.id == admin.id and (
        (body.role is not None and body.role != user.role) or body.is_active is False
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Нельзя понизить или отключить собственный аккаунт"
        )
    if body.role is not None:
        user.role = body.role
    if body.is_active is not None:
        user.is_active = body.is_active
    if body.agent_access is not None:
        user.agent_access = body.agent_access
    if body.local_runner_access is not None:
        user.local_runner_access = body.local_runner_access
    if body.password is not None:
        user.password_hash = hash_password(body.password)
    db.commit()
    db.refresh(user)
    if not user.is_active or user.role == Role.viewer:
        from_thread.run(revoke_user, user.id)
    return user


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)
) -> None:
    # Serialize account deletion with the reservation in vast.rent().
    user = db.get(User, user_id, with_for_update=True)
    if user is None:
        raise HTTPException(404, "Пользователь не найден")
    if user.id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Нельзя удалить собственный аккаунт")
    pending = db.scalars(select(VastDeployment.label).where(
        VastDeployment.user_id == user_id,
        VastDeployment.status != "destroyed",
        or_(VastDeployment.status != "failed", VastDeployment.instance_id.is_not(None)),
    ).order_by(VastDeployment.created_at)).all()
    if pending:
        raise HTTPException(409, f"Сначала завершите аренду Vast.ai в аккаунте владельца ({', '.join(pending)}).")
    db.delete(user)
    db.commit()
    from_thread.run(revoke_user, user_id)
