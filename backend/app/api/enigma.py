"""«Агент»: EnIGMA — автономный CTF-агент (SWE-agent v0.7 CTF mode).

Sessions are private to their owner. By default a session runs on the local panel server (the worker starts the
self-contained agent script and a Docker sandbox container). An administrator can also attach a Strix runner over SSH:
EnIGMA is installed there together with Strix, and a session may choose that runner as its host.
"""

import base64
import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.api.agent_server import require_agent_user
from app.core.db import get_db
from app.models.enigma import EnigmaEvent, EnigmaSession
from app.models.llm_profile import LLMProfile
from app.models.runner import Runner, RunnerKind, RunnerStatus
from app.models.scan import Finding, Scan
from app.models.user import Role, User
from app.schemas.enigma import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    MAX_ATTACHMENTS_BYTES,
    EnigmaEventOut,
    EnigmaFromScan,
    EnigmaHostOut,
    EnigmaSessionCreate,
    EnigmaSessionOut,
)
from app.services.llm import validate_model
from app.services.scan_files import find_run_dir, scan_dir
from app.worker.tasks import enigma_api_base, enigma_run

log = logging.getLogger("oreshnik.enigma_api")

router = APIRouter(prefix="/api/enigma", tags=["enigma"])

NEW_TITLE = "Новая CTF-сессия"
# Сериализует старты CTF-сессий, чтобы подсчёт занятых слотов не гонялся между запросами.
ENIGMA_START_LOCK = 760412


def _own_or_404(db: Session, user: User, session_id: int) -> EnigmaSession:
    session = db.scalar(select(EnigmaSession).where(EnigmaSession.id == session_id, EnigmaSession.user_id == user.id))
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сессия не найдена")
    return session


def _out(db: Session, session: EnigmaSession) -> EnigmaSessionOut:
    profile = db.get(LLMProfile, session.llm_profile_id) if session.llm_profile_id else None
    runner = db.get(Runner, session.runner_id) if session.runner_id else None
    names = [str(item.get("name")) for item in (session.attachments or []) if isinstance(item, dict)]
    return EnigmaSessionOut(
        id=session.id, title=session.title, category=session.category, challenge_name=session.challenge_name,
        description=session.description, server_info=session.server_info, flag_format=session.flag_format,
        attachments=names, runner_id=session.runner_id, runner_name=runner.name if runner else None,
        llm_profile_id=session.llm_profile_id, llm_profile_name=profile.name if profile else None,
        llm_model=session.llm_model or (profile.model if profile else None),
        max_turns=session.max_turns, status=session.status, flag=session.flag, error=session.error,
        cancel_requested=session.cancel_requested, turns=session.turns, event_count=session.next_seq,
        created_at=session.created_at, updated_at=session.updated_at,
    )


def _usable_profile(db: Session, user: User, profile_id: int, model: str | None) -> LLMProfile:
    profile = db.scalar(select(LLMProfile).where(LLMProfile.id == profile_id, LLMProfile.user_id == user.id))
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "LLM-профиль не найден")
    try:
        validate_model(profile, model)
        enigma_api_base(profile)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return profile


def _usable_runner(db: Session, user: User, runner_id: int | None) -> Runner | None:
    if runner_id is None:
        return None
    runner = db.scalar(select(Runner).where(Runner.id == runner_id, Runner.owner_id == user.id))
    if runner is None or runner.kind != RunnerKind.ssh:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Раннер не найден")
    if not runner.enigma_installed or runner.status != RunnerStatus.online:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "На раннере ещё не установлен EnIGMA или он не в сети: откройте «Раннеры» и нажмите «Установить»",
        )
    return runner


def _visible_scan(db: Session, user: User, scan_id: int) -> Scan:
    """Operators may pass only their own scans; admins may pass any scan."""
    stmt = select(Scan).where(Scan.id == scan_id)
    if user.role == Role.operator:
        stmt = stmt.where(Scan.user_id == user.id)
    scan = db.scalar(stmt)
    if scan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Скан не найден")
    return scan


def _scan_attachments(db: Session, scan: Scan) -> tuple[list[tuple[str, bytes]], int, bool]:
    """The scan's report and stored findings as EnIGMA attachments, kept inside the attachment size limits.

    Returns (files, findings_count, report_too_large). The report goes first so it always gets the space it needs.
    """
    findings = list(db.scalars(select(Finding).where(Finding.scan_id == scan.id).order_by(Finding.id)))
    candidates: list[tuple[str, bytes]] = []
    report_too_large = False
    run_dir = find_run_dir(scan_dir(scan.id))
    report = run_dir / "penetration_test_report.md" if run_dir is not None else None
    if report is not None and report.is_file() and not report.is_symlink():
        if report.stat().st_size <= MAX_ATTACHMENT_BYTES:
            candidates.append(("scan-report.md", report.read_bytes()))
        else:
            report_too_large = True
    if findings:
        payload = json.dumps(
            [{
                "id": f.vuln_id, "title": f.title, "severity": f.severity, "target": f.target,
                "endpoint": f.endpoint, "method": f.method, "cve": f.cve, "cwe": f.cwe,
                "cvss": f.cvss, "details": f.data,
            } for f in findings],
            ensure_ascii=False, indent=2,
        ).encode("utf-8")
        if len(payload) <= MAX_ATTACHMENT_BYTES:
            candidates.append(("findings.json", payload))
    files: list[tuple[str, bytes]] = []
    total = 0
    for name, data in candidates:
        if len(files) >= MAX_ATTACHMENTS or total + len(data) > MAX_ATTACHMENTS_BYTES:
            continue
        files.append((name, data))
        total += len(data)
    return files, len(findings), report_too_large


def _scan_description(scan: Scan, files: list[str], findings_count: int, report_too_large: bool) -> str:
    targets = ", ".join(scan.targets) or "—"
    lines = [
        f"Разбери результаты скана #{scan.id} ({targets}).",
        f"Режим: {scan.scan_mode.value}. Статус: {scan.status.value}. Находок: {findings_count}.",
        "",
    ]
    if files:
        lines.append("В /work приложены материалы скана:")
        if "scan-report.md" in files:
            lines.append("- scan-report.md — отчёт скана.")
        elif report_too_large:
            lines.append("- отчёт скана больше 5 МБ и не был приложен; используй находки панели.")
        else:
            lines.append("- отчёт скана не был записан; используй находки панели.")
        if "findings.json" in files:
            lines.append("- findings.json — находки, как их сохранила панель (id, severity, target, endpoint, details).")
    else:
        lines.append("Файлы скана не приложены: отчёта и сохранённых находок нет.")
    lines += [
        "",
        "Изучи отчёт и находки, проверь уязвимости и продолжи эксплуатацию цели. Найденный флаг отправь через submit.",
    ]
    if scan.instruction:
        lines += ["", "Инструкция исходного скана:", scan.instruction]
    return "\n".join(lines)[:20_000]


@router.get("/hosts", response_model=list[EnigmaHostOut])
def list_hosts(user: User = Depends(require_agent_user), db: Session = Depends(get_db)) -> list[EnigmaHostOut]:
    """Where an EnIGMA session may run: always the local panel server, plus SSH runners provisioned with Strix + EnIGMA."""
    hosts = [EnigmaHostOut(id=None, name="Локальный сервер панели", kind="local", available=True, detail="По умолчанию")]
    runners = db.scalars(select(Runner).where(Runner.kind == RunnerKind.ssh, Runner.owner_id == user.id).order_by(Runner.id))
    for runner in runners:
        if not runner.enigma_installed:
            continue
        hosts.append(EnigmaHostOut(
            id=runner.id, name=runner.name, kind="ssh",
            available=runner.status == RunnerStatus.online,
            detail=runner.status_detail,
        ))
    return hosts


@router.get("/sessions", response_model=list[EnigmaSessionOut])
def list_sessions(user: User = Depends(require_agent_user), db: Session = Depends(get_db)) -> list[EnigmaSessionOut]:
    rows = db.scalars(select(EnigmaSession).where(EnigmaSession.user_id == user.id).order_by(EnigmaSession.updated_at.desc()))
    return [_out(db, s) for s in rows]


@router.post("/sessions", response_model=EnigmaSessionOut, status_code=status.HTTP_201_CREATED)
def create_session(
    body: EnigmaSessionCreate, user: User = Depends(require_agent_user), db: Session = Depends(get_db)
) -> EnigmaSessionOut:
    _usable_profile(db, user, body.llm_profile_id, body.llm_model)
    runner = _usable_runner(db, user, body.runner_id)
    count = db.scalar(select(func.count()).select_from(EnigmaSession).where(EnigmaSession.user_id == user.id))
    from app.core.config import settings

    if count >= settings.max_enigma_sessions_per_user:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Не больше {settings.max_enigma_sessions_per_user} CTF-сессий: удалите ненужные",
        )
    title = body.title.strip() or f"{body.category}: {body.challenge_name}"[:200]
    session = EnigmaSession(
        user_id=user.id, title=title[:200], category=body.category, challenge_name=body.challenge_name.strip(),
        description=body.description, server_info=(body.server_info or "").strip() or None,
        flag_format=body.flag_format.strip() or "flag{...}", max_turns=body.max_turns,
        attachments=[item.model_dump() for item in body.attachments],
        runner_id=runner.id if runner else None, llm_profile_id=body.llm_profile_id, llm_model=body.llm_model,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return _out(db, session)


@router.post("/from-scan/{scan_id}", response_model=EnigmaSessionOut, status_code=status.HTTP_201_CREATED)
def create_from_scan(
    scan_id: int,
    body: EnigmaFromScan,
    user: User = Depends(require_agent_user),
    db: Session = Depends(get_db),
) -> EnigmaSessionOut:
    """Create a CTF session for a scan: its report and findings are attached to the challenge automatically."""
    scan = _visible_scan(db, user, scan_id)
    files, findings_count, report_too_large = _scan_attachments(db, scan)
    if not files:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "У скана нет отчёта и находок — нечего передавать в EnIGMA")
    target = scan.targets[0].strip() if scan.targets else ""
    name = (f"Скан #{scan.id}: {target}" if target else f"Скан #{scan.id}")[:200]
    payload = EnigmaSessionCreate(
        llm_profile_id=body.llm_profile_id,
        llm_model=body.llm_model,
        runner_id=body.runner_id,
        title=name,
        category=body.category,
        challenge_name=name,
        description=_scan_description(scan, [f[0] for f in files], findings_count, report_too_large),
        server_info=target[:2_000] if target else None,
        flag_format=body.flag_format,
        max_turns=body.max_turns,
        attachments=[{"name": fname, "content_b64": base64.b64encode(data).decode("ascii")} for fname, data in files],
    )
    return create_session(payload, user, db)


@router.get("/sessions/{session_id}", response_model=EnigmaSessionOut)
def get_session(session_id: int, user: User = Depends(require_agent_user), db: Session = Depends(get_db)) -> EnigmaSessionOut:
    return _out(db, _own_or_404(db, user, session_id))


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(session_id: int, user: User = Depends(require_agent_user), db: Session = Depends(get_db)) -> None:
    session = _own_or_404(db, user, session_id)
    if session.status == "running":
        raise HTTPException(status.HTTP_409_CONFLICT, "Сначала остановите сессию")
    db.delete(session)
    db.commit()


@router.get("/sessions/{session_id}/events", response_model=list[EnigmaEventOut])
def list_events(
    session_id: int, after: int = Query(default=-1, ge=-1),
    user: User = Depends(require_agent_user), db: Session = Depends(get_db),
) -> list[EnigmaEvent]:
    _own_or_404(db, user, session_id)
    return list(db.scalars(
        select(EnigmaEvent).where(EnigmaEvent.session_id == session_id, EnigmaEvent.seq > after)
        .order_by(EnigmaEvent.seq).limit(5000)
    ))


@router.post("/sessions/{session_id}/start", response_model=EnigmaSessionOut, status_code=status.HTTP_202_ACCEPTED)
def start_session(session_id: int, user: User = Depends(require_agent_user), db: Session = Depends(get_db)) -> EnigmaSessionOut:
    session = _own_or_404(db, user, session_id)
    if session.status == "running":
        raise HTTPException(status.HTTP_409_CONFLICT, "EnIGMA уже работает над этой задачей")
    if session.llm_profile_id is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "LLM-профиль удалён — создайте новую сессию")
    _usable_profile(db, user, session.llm_profile_id, session.llm_model)
    _usable_runner(db, user, session.runner_id)
    from app.core.config import settings

    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ENIGMA_START_LOCK})
    active_user = db.scalar(select(func.count()).select_from(EnigmaSession).where(
        EnigmaSession.user_id == user.id, EnigmaSession.status == "running",
    ))
    if active_user >= settings.enigma_max_active_per_user:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Уже выполняется {active_user} CTF-задача: дождитесь завершения или остановите её (лимит на аккаунт — {settings.enigma_max_active_per_user})",
        )
    if session.runner_id is None:
        active_local = db.scalar(select(func.count()).select_from(EnigmaSession).where(
            EnigmaSession.runner_id.is_(None), EnigmaSession.status == "running",
        ))
        if active_local >= settings.enigma_max_active_local:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Сервер панели занят CTF-задачами ({active_local}/{settings.enigma_max_active_local}): попробуйте позже или выберите SSH-раннер",
            )
    else:
        active_runner = db.scalar(select(func.count()).select_from(EnigmaSession).where(
            EnigmaSession.runner_id == session.runner_id, EnigmaSession.status == "running",
        ))
        if active_runner >= settings.enigma_max_active_per_runner:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Раннер занят CTF-задачами ({active_runner}/{settings.enigma_max_active_per_runner}): попробуйте позже или выберите другой хост",
            )
    db.execute(delete(EnigmaEvent).where(EnigmaEvent.session_id == session.id))
    session.status = "running"
    session.flag = None
    session.error = None
    session.turns = 0
    session.next_seq = 0
    session.cancel_requested = False
    db.commit()
    try:
        enigma_run.delay(session.id)
    except Exception as exc:
        log.error("could not enqueue EnIGMA session %s: %s", session.id, exc)
        session = db.get(EnigmaSession, session_id)
        if session is not None:
            session.status, session.error, session.cancel_requested = "failed", "Очередь задач недоступна — запуск не начат", False
            db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Очередь задач недоступна, сессия не запущена") from exc
    db.expire_all()
    session = db.get(EnigmaSession, session_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сессия удалена")
    return _out(db, session)


@router.post("/sessions/{session_id}/stop", response_model=EnigmaSessionOut)
def stop_session(session_id: int, user: User = Depends(require_agent_user), db: Session = Depends(get_db)) -> EnigmaSessionOut:
    session = _own_or_404(db, user, session_id)
    if session.status == "running":
        session.cancel_requested = True
        session.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(session)
    return _out(db, session)
