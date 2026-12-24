"""Who may create and use a local runner (Strix + Docker on the panel server)."""

from app.models.user import Role, User

LOCAL_RUNNER_FORBIDDEN = "Локальный раннер запрещён администратором — используйте SSH-раннер"


def can_use_local_runner(user: User) -> bool:
    """Administrators always may; other accounts only when the administrator has not forbidden it."""
    return user.role == Role.admin or user.local_runner_access
