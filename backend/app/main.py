import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import agent, agent_server, enigma, app_settings, attention, auth, costs, health, llm_profiles, ops, mcp, personas, runners, skills, scans, schedules, users, vast
from app.bootstrap import run_bootstrap
from app.core.config import settings
from app.core import runtime_settings
from app.core.db import SessionLocal
from app.services import agent_listener, agent_tunnel, vast as vast_service

log = logging.getLogger("oreshnik")


def check_config() -> None:
    key_problem = settings.encryption_key_problem()
    if key_problem:  # in any environment: with a broken key the panel starts and then fails on the first profile saved
        log.error(key_problem)
        raise RuntimeError(key_problem)
    problems = settings.insecure_secrets()
    if not problems:
        return
    if settings.is_dev:
        log.warning("Using placeholder/weak secrets (dev only): %s", ", ".join(problems))
    else:
        raise RuntimeError(
            f"Refusing to start with placeholder/weak secrets in ORESHNIK_ENV="
            f"{settings.oreshnik_env}: {', '.join(problems)}"
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    check_config()
    runtime_settings.start_refresher()  # settings changed in the panel reach this process within seconds
    try:
        with SessionLocal() as db:
            run_bootstrap(db)
    except Exception:
        # Typically: migrations have not run yet. Keep serving /api/health so the
        # problem is visible instead of crash-looping.
        log.exception("Bootstrap failed (have migrations been applied?)")
    sweep = asyncio.create_task(agent_listener.sweep_loop())
    provisioning = asyncio.create_task(vast_service.watch())
    try:
        yield
    finally:
        sweep.cancel()
        provisioning.cancel()
        await agent_listener.close_all()  # nothing is left listening on the host past this process's life
        agent_tunnel.close_all()


app = FastAPI(
    title="Oreshnik API",
    version=__version__,
    description="Web control-plane around the Strix pentesting CLI.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(llm_profiles.router)
app.include_router(runners.router)
app.include_router(scans.router)
app.include_router(schedules.router)
app.include_router(costs.router)
app.include_router(ops.router)
app.include_router(agent.router)
app.include_router(personas.router)
app.include_router(skills.router)
app.include_router(mcp.router)
app.include_router(agent_server.router)
app.include_router(enigma.router)
app.include_router(app_settings.router)
app.include_router(attention.router)
app.include_router(vast.router)


@app.get("/")
def root() -> dict:
    return {"name": "Oreshnik", "version": __version__, "docs": "/docs"}
