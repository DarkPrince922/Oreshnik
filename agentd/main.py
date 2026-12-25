"""agentd: the only thing that runs a coding agent (Codex CLI) for the panel.

It lives in its own container with NO access to the panel's database, Redis, secrets, or the Docker socket — the agent runs any command it
likes (sandbox policy `danger-full-access`, because Codex's own sandbox cannot run inside a container), so the container itself is the
sandbox. Every request carries `Authorization: Bearer $AGENT_TOKEN`. The model's API key arrives in the /turn body, is put in the Codex
process's environment, and is never written to disk or logged here.

One `codex app-server` process per session (spoken to over stdio JSON-RPC, see rpc.py), started on the first message and ended after
AGENT_IDLE_SECONDS without work; the conversation lives in the session's CODEX_HOME, so the next message resumes it.

  POST /turn            one action of a session (a message, compact, shell command, review, revert) -> a stream of events (application/x-ndjson)
  POST /stop            interrupt the running turn
  POST /steer           add an instruction to the running turn
  POST /approve         answer a pending question of the agent (approve a command, a file change, answer a question)
  POST /sessions/{key}/fork, DELETE /sessions/{key}
  GET/PUT /sessions/{key}/fs|file|archive, POST /sessions/{key}/clone     the session's files
  GET  /health
"""

import asyncio
import hashlib
import json
import os
import signal
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import anyio
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.background import BackgroundTask

import fsops
import toolfold
from normalize import approval_from_request, approval_result, normalize_item, plan_steps, usage_from
from rpc import AppServer, RpcError

CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
DATA_DIR = Path(os.environ.get("AGENT_DATA_DIR", "/data/agent"))
TOKEN = os.environ.get("AGENT_TOKEN", "")
KEY_ENV = "ORESHNIK_AGENT_API_KEY"
PORT = int(os.environ.get("AGENT_PORT", "8100"))  # where uvicorn listens: Codex reaches the compat proxy below on this port, on loopback
PING_SECONDS = float(os.environ.get("AGENT_PING_SECONDS", "15"))
LIVE_SECONDS = float(os.environ.get("AGENT_LIVE_SECONDS", "0.15"))        # at most this often a snapshot of an item still being written
IDLE_SECONDS = float(os.environ.get("AGENT_IDLE_SECONDS", "900"))          # a session's process is ended after this long without work
MAX_PROCESSES = int(os.environ.get("AGENT_MAX_PROCESSES", "8"))
APPROVAL_TIMEOUT = float(os.environ.get("AGENT_APPROVAL_TIMEOUT_SECONDS", "900"))  # an unanswered question is declined after this
INTERRUPT_WAIT = float(os.environ.get("AGENT_INTERRUPT_WAIT_SECONDS", "10"))
GOAL_NEXT_TURN_WAIT = float(os.environ.get("AGENT_GOAL_NEXT_TURN_WAIT_SECONDS", "20"))  # an active goal whose next turn does not start in this time is over
ORPHAN_SECONDS = 30.0   # a turn nobody ever started reading is given up on after this long

_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy",
                "no_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
_SESSION_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_THREAD_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,199}$")
_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,199}$")


@asynccontextmanager
async def lifespan(_: FastAPI):
    reaper = asyncio.create_task(_reaper())
    yield
    reaper.cancel()
    for session in list(_sessions.values()):
        await _stop_server(session)


app = FastAPI(title="Oreshnik agentd", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


# Track entire ASGI requests including streamed responses and file transfers.
class Activity:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global last_request, in_flight
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            last_request = time.monotonic()
            in_flight -= 1


last_request = time.monotonic()
in_flight = 0
if os.getenv("AGENT_EXIT_ON_IDLE") == "1":
    app.add_middleware(Activity)


def require_token(authorization: str = Header(default="")) -> None:
    expected = f"Bearer {TOKEN}"
    if not TOKEN or not secrets.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(401, "bad token")


# ── request bodies ───────────────────────────────────────────────────────────────────────────

_SKILL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SkillIn(BaseModel):
    """One Agent Skill from the panel: its folder name and its files (SKILL.md among them), base64."""
    name: str = Field(max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    files: dict[str, str] = Field(max_length=201)


_ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
# Variables an MCP server's env may not set: they would change how the agent itself or every program it starts behaves.
_RESERVED_ENV = {"PATH", "HOME", "CODEX_HOME", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "NODE_OPTIONS", "SHELL", "USER", "TERM",
                 "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}


class McpIn(BaseModel):
    """One MCP server from the panel. A command runs inside this container; a URL is a streamable-HTTP server. The secrets (env values,
    header values, the bearer token) reach Codex through its environment, never through its command line."""
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    command: str | None = Field(default=None, max_length=500)
    args: list[str] = Field(default_factory=list, max_length=100)
    url: str | None = Field(default=None, max_length=2000, pattern=r"^https?://")
    env: dict[str, str] = Field(default_factory=dict, max_length=50)
    headers: dict[str, str] = Field(default_factory=dict, max_length=50)
    bearer_token: str | None = Field(default=None, max_length=8000)
    startup_timeout_sec: int = Field(default=30, ge=1, le=600)
    tool_timeout_sec: int = Field(default=120, ge=1, le=3600)

    @model_validator(mode="after")
    def _one_transport(self) -> "McpIn":
        if bool(self.command) == bool(self.url):
            raise ValueError("an MCP server has either a command or a URL")
        for key in self.env:
            if not re.match(_ENV_NAME, key) or key in _RESERVED_ENV or key.startswith("ORESHNIK_"):
                raise ValueError(f"bad env name {key!r}")
        for key in self.headers:
            if not re.match(r"^[A-Za-z0-9-]{1,100}$", key):
                raise ValueError(f"bad header {key!r}")
        return self

    def env_key(self, suffix: str) -> str:
        return "ORESHNIK_MCP_" + re.sub(r"[^A-Z0-9]", "_", self.name.upper()) + "_" + suffix


class Turn(BaseModel):
    session_key: str
    action: Literal["message", "compact", "shell", "review", "revert", "goal", "goal_clear"] = "message"
    prompt: str = Field(default="", max_length=100_000)     # the message, or the shell command
    thread_id: str | None = None
    require_existing_thread: bool = False
    model: str
    context_window: int | None = Field(default=None, gt=0)
    base_url: str = Field(max_length=500)
    api_key: str = Field(min_length=1, max_length=2000)
    timeout_seconds: int = Field(default=1800, ge=10, le=24 * 3600)
    # Offer the model plain function tools only. A gateway that is not OpenAI itself usually refuses Codex's other tool types with
    # 400 "This endpoint supports function tools only": the built-in web_search and the multi_agent namespace.
    function_tools_only: bool = False
    # Route Codex's requests through the compat proxy below, which completes the `usage` of the final stream event. Some gateways leave
    # `cached_tokens` out and Codex then treats the finished answer as a dropped stream: it asks again up to 5 times and fails.
    normalize_responses: bool = False
    # The gateway's Responses API is incomplete (drops tool calls): talk to its chat completions endpoint instead and
    # translate the stream back into Responses events (see ChatResponsesStream).
    chat_completions: bool = False
    instructions: str | None = Field(default=None, max_length=24_000)   # the session's own system prompt (Codex "developer instructions") plus the panel's own note (the user's part is capped at 20 000 by the panel)
    # What the conversation already has as instructions (the panel remembers it). Codex ignores new developer instructions on a thread that
    # exists, so a change is handed over inside the next message instead (see `instructions_notice`).
    applied_instructions: str | None = Field(default=None, max_length=24_000)
    effort: str | None = None                                           # reasoning effort of the model
    approval_mode: Literal["auto", "ask"] = "auto"                      # ask: Codex asks before commands and file changes
    review_target: dict | None = None
    revert_before: str | None = None
    # Web search of Codex itself: "auto" = off for gateways (they refuse the tool), on otherwise.
    web_search: Literal["auto", "on", "off"] = "auto"
    # Goals: an objective Codex keeps working on BY ITSELF, turn after turn, until it is done or its token budget is spent (checked with
    # the real Codex: an active goal starts turns without anybody asking). So the feature is off unless the session uses it, a goal always
    # has a budget, every self-started turn is read by the panel, and a goal is paused whenever nobody is reading.
    goals: bool = False
    goal_budget: int | None = Field(default=None, ge=1000, le=50_000_000)
    # The user's Agent Skills, written to ~/.agents/skills where Codex finds them; a new digest restarts the process (Codex reads skills
    # when it starts).
    skills: list[SkillIn] = Field(default_factory=list, max_length=500)
    skills_digest: str = Field(default="", max_length=64)
    # The user's MCP servers. Codex offers their tools to the model; for a gateway that takes plain functions only, the compat proxy
    # unfolds them (see `flatten_tools`).
    mcp_servers: list[McpIn] = Field(default_factory=list, max_length=50)
    # When set, the agent may open its OWN session's listener: this per-session token and the panel's internal URL are put into the
    # command environment so the `oreshnik-listen` helper can call the panel. Absent = the agent cannot open a port by itself.
    listener_token: str | None = Field(default=None, max_length=4000)
    panel_url: str | None = Field(default=None, max_length=500, pattern=r"^https?://")

    @field_validator("mcp_servers")
    @classmethod
    def _mcp_unique(cls, v: list[McpIn]) -> list[McpIn]:
        if len({m.name for m in v}) != len(v):
            raise ValueError("MCP server names must be unique")
        seen: dict[str, str] = {}
        for m in v:
            for key, value in m.env.items():
                if seen.setdefault(key, value) != value:
                    raise ValueError(f"two MCP servers set {key} to different values")
        return v

    @field_validator("effort")
    @classmethod
    def _effort(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if v not in _EFFORTS:
            raise ValueError("bad effort")
        return v

    @model_validator(mode="after")
    def _by_action(self) -> "Turn":
        if self.action in ("message", "shell") and not self.prompt.strip():
            raise ValueError("prompt is required")
        if self.action == "goal" and self.prompt.strip() and self.goal_budget is None:
            raise ValueError("a new goal needs goal_budget")
        if self.action in ("goal", "goal_clear") and not self.goals:
            raise ValueError("goals are off for this turn")
        if self.action == "revert" and not (self.revert_before and _THREAD_RE.match(self.revert_before)):
            raise ValueError("revert_before is required")
        if self.action == "review":
            target = self.review_target or {"type": "uncommittedChanges"}
            kind = target.get("type")
            if kind == "baseBranch" and _BRANCH_RE.match(str(target.get("branch", ""))):
                self.review_target = {"type": "baseBranch", "branch": target["branch"]}
            elif kind == "commit" and _SHA_RE.match(str(target.get("sha", ""))):
                self.review_target = {"type": "commit", "sha": target["sha"], "title": None}
            elif kind == "uncommittedChanges":
                self.review_target = {"type": "uncommittedChanges"}
            else:
                raise ValueError("bad review_target")
        return self


class Stop(BaseModel):
    session_key: str


class Steer(BaseModel):
    session_key: str
    text: str = Field(min_length=1, max_length=100_000)


class Approve(BaseModel):
    session_key: str
    request_id: str = Field(max_length=64)
    decision: Literal["accept", "accept_session", "decline", "cancel", "answer"]
    answers: dict | None = None


class Fork(BaseModel):
    new_key: str


class Clone(BaseModel):
    url: str = Field(max_length=500)


def session_dir(key: str) -> Path:
    if not _SESSION_KEY_RE.match(key):
        raise HTTPException(422, "bad session_key")
    return DATA_DIR / key


def toml_string(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


# ── sessions ───────────────────────────────────────────────────────────────────────────────────

@dataclass
class Session:
    key: str
    home: Path
    workdir: Path
    server: AppServer | None = None
    fingerprint: str = ""
    thread_id: str | None = None
    thread_new: bool = False               # the thread was created by the last `ensure_server` (so it got the instructions at its start)
    # the turn in progress
    busy: bool = False
    busy_since: float = 0.0
    attached: bool = False                 # a client is reading this turn's stream
    sink: "asyncio.Queue[str | None] | None" = None
    active_turn: str | None = None
    live: dict[str, dict] = field(default_factory=dict)       # item id -> the item as written so far (not finished)
    dirty: set[str] = field(default_factory=set)
    diff: str | None = None
    plan: dict | None = None
    usage_base: dict | None = None
    usage_last: dict | None = None
    pending: dict[str, dict] = field(default_factory=dict)    # request id -> {"id": raw id, "kind": ...} awaiting the user
    compat_token: str | None = None
    goal: dict | None = None               # the thread's goal as Codex last reported it
    goal_mode: bool = False                # this stream follows a goal: Codex's self-started turns belong to it
    goal_wait: float = 0.0                 # when the last turn of the goal ended (the next one must start soon, or the run is over)
    fallback_window: bool = False          # Codex does not know this model: its context window is a default, not a fact
    last_used: float = field(default_factory=time.monotonic)

    def emit(self, event: dict) -> None:
        if self.sink is not None:
            self.sink.put_nowait(json.dumps(event, ensure_ascii=False))

    def wake(self) -> None:
        if self.sink is not None:
            self.sink.put_nowait(None)


_sessions: dict[str, Session] = {}
@dataclass
class Compat:
    """What the compat proxy does for one session: where it forwards (never the key: the caller sends it) and what it fixes."""
    upstream: str
    fix_usage: bool = True
    flatten: bool = False
    chat: bool = False


_compat: dict[str, Compat] = {}   # compat proxy: unguessable token -> its settings


def get_session(key: str) -> Session:
    home = session_dir(key)
    session = _sessions.get(key)
    if session is None:
        session = _sessions[key] = Session(key=key, home=home, workdir=home / "work")
    return session


def prepare_dirs(session: Session) -> None:
    session.workdir.mkdir(parents=True, exist_ok=True)
    (session.home / ".codex").mkdir(parents=True, exist_ok=True)  # Codex refuses to start when CODEX_HOME does not exist


SKILLS_MANIFEST = ".oreshnik-skills.json"


def _skill_file(root: Path, rel: str) -> Path:
    """Where a skill's file goes, never outside its folder."""
    parts = rel.replace("\\", "/").split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\x00" in rel or len(rel) > 300:
        raise HTTPException(422, "bad skill file path")
    return root.joinpath(*parts)


def sync_skills(session: Session, turn: Turn) -> None:
    """The panel's skills in ~/.agents/skills (checked with the real Codex: it loads `~/.agents/skills/<name>/SKILL.md`). Only the
    folders the panel put there are replaced or removed; a skill the agent made itself next to them is left alone."""
    base = session.home / ".agents" / "skills"
    manifest = base / SKILLS_MANIFEST
    try:
        before = json.loads(manifest.read_text())
    except (OSError, ValueError):
        before = {}
    if before.get("digest", "") == turn.skills_digest and (turn.skills_digest or not before.get("names")):
        return
    import base64

    for name in before.get("names", []):
        if isinstance(name, str) and _SKILL_NAME.match(name):
            shutil.rmtree(base / name, ignore_errors=True)
    names = []
    for skill in turn.skills:
        folder = base / skill.name
        shutil.rmtree(folder, ignore_errors=True)
        for rel, content in skill.files.items():
            target = _skill_file(folder, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.write_bytes(base64.b64decode(content, validate=True))
            except ValueError:
                raise HTTPException(422, "bad skill file content")
            if target.suffix in (".sh", ".py") or rel.startswith("scripts/"):
                target.chmod(0o755)
        names.append(skill.name)
    base.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"digest": turn.skills_digest, "names": names}))


async def init_git(session: Session) -> None:
    """A git repository in the working directory: Codex shows a turn's diff and reviews changes through it."""
    if (session.workdir / ".git").exists():
        return
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    for args in (["init", "-q"], ["config", "user.name", "Oreshnik agent"], ["config", "user.email", "agent@oreshnik.local"]):
        proc = await asyncio.create_subprocess_exec("git", *args, cwd=session.workdir, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await proc.wait()


def spawn_env(turn: Turn, session: Session) -> dict[str, str]:
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    home = str(session.home)
    # Layer-2 self-install locations: all three point into the session's OWN folder on the `agent_data` volume, so each
    # session keeps its own tools and they survive container restarts (the rest of the root filesystem is ephemeral). The
    # container runs as root, so system installs (apt, npm -g) also work; we still keep per-session HOME here. `pip install
    # --user` already defaults under $HOME with no extra variable; npm and micromamba need to be told explicitly. The matching PATH prepend that makes
    # anything installed this way (plus the Layer-1 apt/venv tools baked into the image) reachable by bare name lives in
    # /etc/profile.d/agent-tools.sh (agentd/Dockerfile) — commands actually run as `bash -lc "..."`, a LOGIN shell, and
    # Debian's /etc/profile resets PATH before sourcing profile.d, so a plain env var here would be overwritten for those;
    # it is still set here too for the few code paths that are not a login shell.
    env["NPM_CONFIG_PREFIX"] = f"{home}/.npm-global"
    env["MAMBA_ROOT_PREFIX"] = f"{home}/.micromamba"
    tool_path = os.environ.get("AGENT_TOOL_PATH", "")
    prefix = f"{tool_path}:" if tool_path else ""
    env["PATH"] = prefix + f"{home}/.local/bin:{home}/.npm-global/bin:{home}/.micromamba/envs/tools/bin:/opt/agent-tools/bin:" + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update({
        "HOME": home, "CODEX_HOME": str(session.home / ".codex"), "TERM": "dumb", "NO_COLOR": "1", KEY_ENV: turn.api_key,
        "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Oreshnik agent", "GIT_AUTHOR_EMAIL": "agent@oreshnik.local",
        "GIT_COMMITTER_NAME": "Oreshnik agent", "GIT_COMMITTER_EMAIL": "agent@oreshnik.local",
    })
    env.update(mcp_env(turn.mcp_servers))
    if turn.listener_token and turn.panel_url:
        env["ORESHNIK_LISTENER_TOKEN"] = turn.listener_token
        env["ORESHNIK_PANEL_URL"] = turn.panel_url
    return env


def spawn_argv(turn: Turn, base_url: str) -> list[str]:
    if not _MODEL_RE.match(turn.model):
        raise HTTPException(422, "bad model")
    provider = "{ name = \"Oreshnik\", base_url = " + toml_string(base_url) + f", env_key = \"{KEY_ENV}\", wire_api = \"responses\" }}"
    argv = [CODEX_BIN, "app-server", "-c", f"model={toml_string(turn.model)}", "-c", 'model_provider="oreshnik"', "-c", f"model_providers.oreshnik={provider}"]
    if turn.context_window is not None:
        argv += ["-c", f"model_context_window={turn.context_window}"]
    # Checked with the real Codex 0.169 against a request-logging endpoint: by default it sends function tools plus a `web_search`
    # tool and a `namespace` tool (multi_agent_v1); without those only `function` tools are left (exec_command, write_stdin, view_image…).
    if turn.web_search == "off" or (turn.web_search == "auto" and turn.function_tools_only):
        argv += ["-c", 'web_search="disabled"']
    if turn.function_tools_only:
        argv += ["--disable", "multi_agent", "--disable", "image_generation"]
    if not turn.goals:
        argv += ["--disable", "goals"]  # otherwise the model could set itself a goal and Codex would go on working unasked
    argv += mcp_args(turn.mcp_servers)
    return argv


def mcp_args(servers: list[McpIn]) -> list[str]:
    """`-c mcp_servers.<name>={...}` for each server — checked with the real Codex 0.169: `env_vars` hands a variable of Codex's own
    environment to a command, `bearer_token_env_var` and `env_http_headers` read a URL server's token and headers from it, and
    `default_tools_approval_mode = "approve"` runs the tools without asking (otherwise every call fails: "requires approval, but approval
    policy is never"). The server was added on purpose by the user; «ask» sessions still ask before commands and file changes."""
    out: list[str] = []
    for m in servers:
        parts = [f"startup_timeout_sec = {m.startup_timeout_sec}", f"tool_timeout_sec = {m.tool_timeout_sec}", 'default_tools_approval_mode = "approve"']
        if m.command:
            parts += [f"command = {toml_string(m.command)}", "args = [" + ", ".join(toml_string(a) for a in m.args) + "]"]
            if m.env:
                parts.append("env_vars = [" + ", ".join(toml_string(k) for k in sorted(m.env)) + "]")
        else:
            parts.append(f"url = {toml_string(m.url or '')}")
            if m.bearer_token:
                parts.append(f"bearer_token_env_var = {toml_string(m.env_key('TOKEN'))}")
            if m.headers:
                pairs = ", ".join(f"{toml_string(h)} = {toml_string(m.env_key(f'H{i}'))}" for i, h in enumerate(sorted(m.headers)))
                parts.append("env_http_headers = { " + pairs + " }")
        out += ["-c", f"mcp_servers.{m.name}={{ " + ", ".join(parts) + " }"]
    return out


def _mcp_error(error: object) -> str | None:
    """Codex's MCP error, cut before the long transport type names it appends (`Transport [codex_rmcp_client::…]`)."""
    if not error:
        return None
    text = re.sub(r"\s*Transport \[[^\]]*\]+", "", str(error))
    return text[:600]


def mcp_env(servers: list[McpIn]) -> dict[str, str]:
    env: dict[str, str] = {}
    for m in servers:
        env.update(m.env)
        if m.url and m.bearer_token:
            env[m.env_key("TOKEN")] = m.bearer_token
        for i, h in enumerate(sorted(m.headers)):
            env[m.env_key(f"H{i}")] = m.headers[h]
    return env


def fingerprint(turn: Turn) -> str:
    """Process settings include the endpoint, key, model and tools. A change restarts it. (Not the system prompt:
    a thread that exists keeps the one it was started with, however often the process is restarted.)"""
    raw = json.dumps([turn.base_url, turn.api_key, turn.model, turn.context_window, turn.function_tools_only, turn.normalize_responses,
                      turn.chat_completions, turn.web_search, turn.goals,
                      turn.skills_digest, [m.model_dump() for m in turn.mcp_servers]])
    return hashlib.sha256(raw.encode()).hexdigest()


def approval_policy(turn: Turn) -> str:
    return "untrusted" if turn.approval_mode == "ask" else "never"


async def _stop_server(session: Session) -> None:
    server, session.server = session.server, None
    if session.compat_token:
        _compat.pop(session.compat_token, None)
        session.compat_token = None
    session.pending.clear()
    if server is not None:
        await server.stop()


async def _make_room() -> None:
    running = [s for s in _sessions.values() if s.server is not None and s.server.alive]
    if len(running) < MAX_PROCESSES:
        return
    idle = sorted((s for s in running if not s.busy and not s.pending), key=lambda s: s.last_used)
    if not idle:
        raise HTTPException(503, f"Слишком много активных сессий агента (не больше {MAX_PROCESSES} одновременно)")
    await _stop_server(idle[0])


async def ensure_server(session: Session, turn: Turn) -> None:
    """The session's app-server process, running and attached to its thread (a new one when the settings that need a restart changed)."""
    prepare_dirs(session)
    sync_skills(session, turn)
    await init_git(session)
    fp = fingerprint(turn)
    thread_matches = not turn.require_existing_thread or session.thread_id == turn.thread_id
    if session.server is not None and session.server.alive and session.fingerprint == fp and thread_matches:
        return
    await _stop_server(session)
    await _make_room()
    base_url = turn.base_url
    if turn.normalize_responses or turn.chat_completions or (turn.function_tools_only and turn.mcp_servers):
        session.compat_token = secrets.token_urlsafe(16)
        _compat[session.compat_token] = Compat(turn.base_url.rstrip("/"), fix_usage=turn.normalize_responses,
                                               flatten=turn.function_tools_only or turn.chat_completions, chat=turn.chat_completions)
        base_url = f"http://127.0.0.1:{PORT}/compat/{session.compat_token}"
    # The callbacks know which process they belong to: a process being replaced may still report (its own exit, a last notification)
    # while the next one already serves a turn, and that must not reach the new turn.
    holder: list[AppServer] = []
    server = AppServer(
        spawn_argv(turn, base_url), spawn_env(turn, session), str(session.workdir),
        on_notification=lambda m: session.server is holder[0] and on_notification(session, m),
        on_request=lambda m: on_request(session, m, holder[0]),
        on_exit=lambda: on_exit(session, holder[0]),
    )
    holder.append(server)
    session.server = server
    try:
        await server.start()
        await server.request("initialize", {"clientInfo": {"name": "oreshnik", "title": "Oreshnik", "version": "1"}}, timeout=30)
        server.notify("initialized")
        params: dict[str, Any] = {"cwd": str(session.workdir), "approvalPolicy": approval_policy(turn), "sandbox": "danger-full-access", "model": turn.model}
        thread_id = turn.thread_id if turn.require_existing_thread else session.thread_id or turn.thread_id
        result = None
        session.thread_new = False
        if thread_id:
            try:
                result = await server.request("thread/resume", {"threadId": thread_id, **params}, timeout=60)
            except RpcError as exc:
                if turn.require_existing_thread:
                    raise HTTPException(409, "Codex не смог возобновить историю этой сессии после смены модели") from exc
                result = None  # the thread's files are gone (the container was rebuilt): start over rather than refuse to answer
        if result is None:
            # Only a NEW thread takes developer instructions (checked with the real Codex: on `thread/resume` they are ignored).
            result = await server.request("thread/start", {**params, "developerInstructions": turn.instructions or None}, timeout=60)
            session.thread_new = True
        session.thread_id = result["thread"]["id"]
        session.fingerprint = fp
        if turn.goals and not session.thread_new:
            try:  # a goal left active (the container was stopped mid-run) would start working the moment the thread is back
                found = goal_view((await server.request("thread/goal/get", {"threadId": session.thread_id}, timeout=15)).get("goal"))
                session.goal = found
                if found and found["status"] == "active" and turn.action != "goal":
                    await pause_goal(session)
            except (RpcError, ConnectionError, TimeoutError):
                pass
    except BaseException:
        tail = bytes(server.stderr_tail).decode("utf-8", "replace").replace(turn.api_key, "[key]").strip()
        await _stop_server(session)
        if tail:
            raise HTTPException(502, f"Codex не запустился: {tail[-400:]}")
        raise


# ── what the process tells us ───────────────────────────────────────────────────────────────

def on_exit(session: Session, server: AppServer) -> None:
    if session.server is server and session.busy and session.sink is not None:
        session.emit({"type": "agentd.error", "message": "Процесс Codex завершился во время хода"})
        session.sink.put_nowait("__done__")


def _live_item(session: Session, item_id: str, kind: str) -> dict:
    item = session.live.get(item_id)
    if item is None:
        item = session.live[item_id] = {"id": item_id, "type": kind, **({"text": ""} if kind in ("agent_message", "reasoning", "plan_text") else {})}
        if kind == "command_execution":
            item.update({"command": "", "aggregated_output": "", "exit_code": None, "status": "in_progress", "source": "agent"})
    return item


def _append(item: dict, field_name: str, text: str, cap: int = 200_000) -> None:
    if len(item[field_name]) < cap:
        item[field_name] = (item[field_name] + text)[:cap]


def on_notification(session: Session, message: dict) -> None:
    method = message.get("method", "")
    params = message.get("params") or {}
    thread = params.get("threadId")
    if thread and session.thread_id and thread != session.thread_id:
        return
    cwd = str(session.workdir)

    if method == "turn/started":
        session.active_turn = (params.get("turn") or {}).get("id")
        session.goal_wait = 0.0
        if not session.busy:  # a turn nobody asked for and nobody reads (an active goal): stop it
            asyncio.create_task(_unattended(session))
            return
        session.emit({"type": "turn.started", "turn_id": session.active_turn})
    elif method == "mcpServer/startupStatus/updated":
        # Codex starts the MCP servers with its process: a server that fails is only a note in the feed (the agent goes on without it)
        if params.get("status") in ("ready", "failed"):
            session.emit({"type": "mcp.status", "name": params.get("name"), "status": params["status"], "error": _mcp_error(params.get("error"))})
    elif method == "thread/goal/updated":
        session.goal = goal_view(params.get("goal"))
        session.emit({"type": "goal.updated", "goal": session.goal})
        if session.goal and session.goal["status"] == "active" and not session.goal_mode:
            asyncio.create_task(pause_goal(session))  # only a goal the user started may run
        elif session.goal_mode and session.goal and session.goal["status"] != "active" and session.active_turn is None and session.sink is not None:
            session.sink.put_nowait("__done__")
    elif method == "thread/goal/cleared":
        session.goal = None
        session.emit({"type": "goal.cleared"})
        if session.goal_mode and session.active_turn is None and session.sink is not None:
            session.sink.put_nowait("__done__")
    elif method in ("item/started", "item/completed"):
        item = normalize_item(params.get("item") or {}, cwd, completed=(method == "item/completed"))
        if item is None:
            return
        previous = session.live.get(item["id"])
        if previous and item["type"] in ("agent_message", "reasoning") and not item.get("text"):
            item["text"] = previous.get("text", "")  # a finished item carries its full text; a just-started one does not
        if method == "item/started":
            session.live[item["id"]] = item
            session.dirty.add(item["id"])
        else:
            session.live.pop(item["id"], None)
            session.dirty.discard(item["id"])
            session.emit({"type": "item.completed", "item": item})
    elif method == "item/agentMessage/delta":
        _append(_live_item(session, str(params.get("itemId")), "agent_message"), "text", str(params.get("delta") or ""))
        session.dirty.add(str(params.get("itemId")))
    elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
        _append(_live_item(session, str(params.get("itemId")), "reasoning"), "text", str(params.get("delta") or ""))
        session.dirty.add(str(params.get("itemId")))
    elif method == "item/reasoning/summaryPartAdded":
        item = _live_item(session, str(params.get("itemId")), "reasoning")
        if item["text"]:
            _append(item, "text", "\n\n")
    elif method == "item/plan/delta":
        _append(_live_item(session, str(params.get("itemId")), "plan_text"), "text", str(params.get("delta") or ""))
        session.dirty.add(str(params.get("itemId")))
    elif method == "item/commandExecution/outputDelta":
        _append(_live_item(session, str(params.get("itemId")), "command_execution"), "aggregated_output", str(params.get("delta") or ""))
        session.dirty.add(str(params.get("itemId")))
    elif method == "item/fileChange/patchUpdated":
        item = normalize_item({"type": "fileChange", "id": params.get("itemId"), "changes": params.get("changes"), "status": "inProgress"}, cwd)
        if item:
            session.live[item["id"]] = item
            session.dirty.add(item["id"])
    elif method == "turn/diff/updated":
        session.diff = str(params.get("diff") or "")
        session.dirty.add("__diff__")
    elif method == "turn/plan/updated":
        session.plan = {"steps": plan_steps(params.get("plan")), "explanation": params.get("explanation")}
        session.dirty.add("__plan__")
    elif method == "thread/tokenUsage/updated":
        usage = params.get("tokenUsage") or {}
        if session.usage_base is None:
            # what the thread had spent before this turn's first model call: its total then minus that call's own part
            total, last = usage.get("total") or {}, usage.get("last") or {}
            session.usage_base = {k: (total.get(k) or 0) - (last.get(k) or 0) for k in total if isinstance(total.get(k), int)}
        session.usage_last = usage
    elif method == "serverRequest/resolved":
        request_id = str(params.get("requestId"))
        session.pending.pop(request_id, None)
        session.emit({"type": "approval.resolved", "request_id": request_id})
    elif method == "warning":
        if "fallback metadata" in str(params.get("message") or ""):
            session.fallback_window = True
        session.emit({"type": "item.completed", "item": {"id": "", "type": "error", "message": str(params.get("message") or "")}})
    elif method == "error":
        # Not necessarily the end: with `willRetry` Codex is about to ask the model again. Shown quietly; a failed turn reports itself
        # in `turn/completed`.
        err = params.get("error")
        text = (err.get("message") if isinstance(err, dict) else None) or params.get("message") or "Ошибка Codex"
        session.emit({"type": "item.completed", "item": {"id": "", "type": "error", "message": ("Повтор: " if params.get("willRetry") else "") + str(text)}})
    elif method == "turn/completed":
        turn = params.get("turn") or {}
        if turn.get("id") and session.active_turn and turn["id"] != session.active_turn:
            return  # the end of a turn that is not the one being read (e.g. an interrupted one finishing late)
        flush_live(session, force=True)
        if session.diff:
            session.emit({"type": "turn.diff", "diff": session.diff})
        if session.plan and session.plan["steps"]:
            session.emit({"type": "turn.plan", **session.plan})
        error = turn.get("error")
        session.emit({
            "type": "turn.completed", "turn_id": turn.get("id"), "status": turn.get("status") or "completed",
            "error": (error.get("message") if isinstance(error, dict) else error) or None,
            "usage": usage_from(session.usage_last, session.usage_base),
            "context": context_view(session),
        })
        session.active_turn = None
        goal_on = session.goal_mode and session.goal is not None and session.goal["status"] == "active" and turn.get("status") == "completed"
        if goal_on:
            # The goal is not reached yet: Codex starts the next turn by itself. Keep reading; each turn is accounted on its own.
            session.usage_base = dict((session.usage_last or {}).get("total") or {})
            session.diff = session.plan = None
            session.goal_wait = time.monotonic()
        elif session.sink is not None:
            session.sink.put_nowait("__done__")
    session.wake()


def goal_view(goal: Any) -> dict | None:
    if not isinstance(goal, dict):
        return None
    return {
        "objective": str(goal.get("objective") or ""), "status": str(goal.get("status") or ""), "token_budget": goal.get("tokenBudget"),
        "tokens_used": goal.get("tokensUsed") or 0, "seconds_used": goal.get("timeUsedSeconds") or 0,
    }


def context_view(session: Session) -> dict | None:
    """How full the model's context is after the turn: the size of the last request against the window Codex assumes for the model."""
    usage = session.usage_last or {}
    last = usage.get("last") or {}
    if not isinstance(last.get("totalTokens"), int):
        return None
    window = usage.get("modelContextWindow")
    return {"used": last["totalTokens"], "window": window if isinstance(window, int) and window > 0 else None, "window_known": not session.fallback_window}


async def pause_goal(session: Session) -> None:
    server = session.server
    if server is None or not server.alive or session.thread_id is None:
        return
    try:
        await server.request("thread/goal/set", {"threadId": session.thread_id, "status": "paused"}, timeout=15)
    except (RpcError, ConnectionError, TimeoutError):
        pass


async def _unattended(session: Session) -> None:
    await pause_goal(session)
    await interrupt(session)
    session.active_turn = None


_last_flush: dict[str, float] = {}


def flush_live(session: Session, force: bool = False) -> None:
    """Snapshots of what is still being written (a message so far, a command's output so far, the turn's diff, the plan), at most
    every LIVE_SECONDS — the page shows them as they grow. They are not stored as history; the finished item is."""
    now = time.monotonic()
    if not session.dirty or (not force and now - _last_flush.get(session.key, 0.0) < LIVE_SECONDS):
        return
    _last_flush[session.key] = now
    for key in sorted(session.dirty):
        if key == "__diff__":
            session.emit({"type": "live.diff", "diff": session.diff or ""})
        elif key == "__plan__":
            session.emit({"type": "live.plan", **(session.plan or {})})
        elif key in session.live:
            session.emit({"type": "live", "item": session.live[key]})
    session.dirty.clear()


async def on_request(session: Session, message: dict, server: AppServer) -> None:
    """Something the agent needs answered before it goes on: a command or a file change to approve, a question to the user."""
    if session.server is not server:
        return
    method, params, request_id = message.get("method", ""), message.get("params") or {}, message.get("id")
    approval = approval_from_request(method, params, str(session.workdir))
    if approval is None:
        server.respond(request_id, error={"code": -32601, "message": f"{method} is not supported"})
        return
    key = str(request_id)
    session.pending[key] = {"id": request_id, "kind": approval["kind"]}
    session.emit({"type": "approval.requested", "request_id": key, "approval": approval})
    session.wake()
    await asyncio.sleep(APPROVAL_TIMEOUT)
    if key in session.pending and session.server is server:  # nobody answered in time: refuse, so the turn does not hang for ever
        result = approval_result(approval["kind"], "decline")
        if result is not None:
            server.respond(request_id, result)


# ── the turn ────────────────────────────────────────────────────────────────────────────────────────

async def interrupt(session: Session) -> bool:
    server, turn_id = session.server, session.active_turn
    if server is None or not server.alive or not turn_id or session.thread_id is None:
        return False
    for key, pending in list(session.pending.items()):  # a turn waiting for an answer would never see the interrupt
        result = approval_result(pending["kind"], "cancel")
        if result is not None:
            server.respond(pending["id"], result)
    try:
        await server.request("turn/interrupt", {"threadId": session.thread_id, "turnId": turn_id}, timeout=10)
    except (RpcError, ConnectionError, TimeoutError):
        return False
    return True


def instructions_notice(turn: Turn) -> str:
    """The text put before a message when the session's instructions changed after its conversation began."""
    new = (turn.instructions or "").strip()
    if not new:
        return "[Инструкции сессии изменены: прежние свои инструкции больше не действуют, действуют только стандартные.]\n\n"
    return f"[Инструкции сессии изменены. С этого момента действуют ТОЛЬКО эти (прежние отменены):\n{new}\n]\n\n"


async def dispatch(session: Session, turn: Turn) -> None:
    """Hand the action to Codex. The answers come back as notifications into `session.sink`."""
    server, thread = session.server, session.thread_id
    assert server is not None and thread is not None
    if turn.action == "message":
        prompt = turn.prompt
        wanted = (turn.instructions or "").strip()
        if not session.thread_new and wanted != (turn.applied_instructions or "").strip():
            prompt = instructions_notice(turn) + prompt                                    # the thread has older ones: say so in the message
            session.emit({"type": "thread.instructions", "instructions": wanted or None})
        params: dict[str, Any] = {"threadId": thread, "input": [{"type": "text", "text": prompt, "text_elements": []}], "model": turn.model,
                                  "approvalPolicy": approval_policy(turn)}
        if turn.effort:
            params["effort"] = turn.effort
        await server.request("turn/start", params, timeout=60)
    elif turn.action == "compact":
        await server.request("thread/compact/start", {"threadId": thread}, timeout=60)
    elif turn.action == "shell":
        await server.request("thread/shellCommand", {"threadId": thread, "command": turn.prompt, "timeoutMs": turn.timeout_seconds * 1000}, timeout=60)
    elif turn.action == "review":
        await server.request("review/start", {"threadId": thread, "target": turn.review_target}, timeout=60)
    elif turn.action == "revert":
        await server.request("thread/revert", {"threadId": thread, "beforeTurnId": turn.revert_before}, timeout=60)
    elif turn.action == "goal":
        # A new objective (with its budget), or — with no text — the existing goal set going again. Codex then starts turns by itself.
        params = {"threadId": thread, "status": "active"}
        if turn.prompt.strip():
            params["objective"] = turn.prompt.strip()
        if turn.goal_budget is not None:
            params["tokenBudget"] = turn.goal_budget
        session.goal_mode = True
        session.goal_wait = time.monotonic()
        result = await server.request("thread/goal/set", params, timeout=60)
        session.goal = goal_view(result.get("goal"))
        session.emit({"type": "goal.updated", "goal": session.goal})
    elif turn.action == "goal_clear":
        await server.request("thread/goal/clear", {"threadId": thread}, timeout=60)
        session.goal = None
        session.emit({"type": "goal.cleared"})


async def _events(session: Session, turn: Turn, queue: "asyncio.Queue[str | None]"):
    """The lines of the response: events as they come, a ping while nothing does, and at the end an `agentd.exit` line."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + turn.timeout_seconds
    timed_out = False
    finished = False
    session.attached = True
    try:
        if turn.action == "goal_clear":
            while not queue.empty():
                first = queue.get_nowait()
                if first and first != "__done__":
                    yield first + "\n"
            finished = True
        if turn.action == "revert":
            while not queue.empty():  # what was queued first (the thread being attached) comes first
                first = queue.get_nowait()
                if first and first != "__done__":
                    yield first + "\n"
            yield json.dumps({"type": "thread.reverted"}) + "\n"
            finished = True
        while not finished:
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = await asyncio.wait_for(queue.get(), min(PING_SECONDS, LIVE_SECONDS if session.dirty else PING_SECONDS, remaining))
            except TimeoutError:
                line = None
                if not session.dirty:
                    yield '{"type":"agentd.ping"}\n'
            flush_live(session)
            if session.goal_mode and session.goal_wait and session.active_turn is None and time.monotonic() - session.goal_wait > GOAL_NEXT_TURN_WAIT:
                finished = True  # the goal is still "active" but Codex started no further turn: the run is over
            while True:  # everything the handler queued meanwhile, in order
                if line == "__done__":
                    finished = True
                elif line:
                    yield line + "\n"
                try:
                    line = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            if finished:
                while not queue.empty():
                    tail = queue.get_nowait()
                    if tail and tail != "__done__":
                        yield tail + "\n"
    finally:
        # Reached on a normal end, a timeout, and when the panel hangs up mid-turn: a turn nobody reads must not go on.
        if not finished:
            # shielded: when the panel hangs up, the task is being cancelled, and a cancelled scope would cut every `await` below short
            with anyio.CancelScope(shield=True):
                await interrupt(session)
                deadline_wait = loop.time() + INTERRUPT_WAIT
                while session.active_turn and loop.time() < deadline_wait:
                    await asyncio.sleep(0.1)
                if session.active_turn and session.server is not None:
                    await _stop_server(session)  # it did not stop: end the process (the thread stays on disk)
        if session.goal_mode:
            # Nobody reads from here on: a goal must not go on working by itself.
            with anyio.CancelScope(shield=True):
                if session.goal is not None and session.goal["status"] == "active":
                    await pause_goal(session)
                    await asyncio.sleep(0.2)  # let the "paused" notification reach the queue
            session.goal_mode = False
            session.goal_wait = 0.0
        session.sink = None
        session.busy = False
        session.attached = False
        session.active_turn = None
        session.last_used = time.monotonic()
    while not queue.empty():  # after a timeout or an interrupt the turn's last events (its end, "interrupted") are still in the queue
        rest = queue.get_nowait()
        if rest and rest != "__done__":
            yield rest + "\n"
    tail = ""
    if session.server is not None:
        tail = bytes(session.server.stderr_tail).decode("utf-8", "replace").replace(turn.api_key, "[key]")
    yield json.dumps({"type": "agentd.exit", "code": 0, "timed_out": timed_out, "lingered": False, "stderr": tail[-1000:] if timed_out else ""}) + "\n"


@app.post("/turn", dependencies=[Depends(require_token)])
async def run_turn(body: Turn) -> StreamingResponse:
    session = get_session(body.session_key)
    if body.thread_id is not None and not _THREAD_RE.match(body.thread_id):
        raise HTTPException(422, "bad thread_id")
    if session.busy:
        raise HTTPException(409, "a turn of this session is already running")
    session.busy, session.busy_since, session.attached = True, time.monotonic(), False
    queue: "asyncio.Queue[str | None]" = asyncio.Queue()
    session.sink = queue
    session.live.clear()
    session.dirty.clear()
    session.diff = session.plan = session.usage_base = session.usage_last = None
    try:
        await ensure_server(session, body)
        queue.put_nowait(json.dumps({"type": "thread.started", "thread_id": session.thread_id}))
        if session.thread_new:  # a thread that begins now begins with the instructions
            queue.put_nowait(json.dumps({"type": "thread.instructions", "instructions": (body.instructions or "").strip() or None}))
        await dispatch(session, body)
        session.thread_new = False
    except HTTPException:
        session.sink, session.busy = None, False
        raise
    except RpcError as exc:
        session.sink, session.busy = None, False
        raise HTTPException(502, str(exc)[:400])
    except (ConnectionError, TimeoutError, OSError) as exc:
        session.sink, session.busy = None, False
        await _stop_server(session)
        raise HTTPException(502, f"Codex не отвечает ({exc.__class__.__name__})")
    return StreamingResponse(_events(session, body, queue), media_type="application/x-ndjson")


@app.post("/stop", dependencies=[Depends(require_token)])
async def stop(body: Stop) -> dict:
    session = _sessions.get(body.session_key)
    if session is None or not session.busy:
        return {"stopped": False}
    if session.goal_mode:
        # Between two turns of a goal there is nothing to interrupt: pausing the goal is what stops the run (and ends the stream).
        await pause_goal(session)
        await interrupt(session)
        return {"stopped": True}
    return {"stopped": await interrupt(session)}


@app.post("/steer", dependencies=[Depends(require_token)])
async def steer(body: Steer) -> dict:
    session = _sessions.get(body.session_key)
    if session is None or not session.busy or not session.active_turn or session.server is None or session.thread_id is None:
        raise HTTPException(409, "no turn is running")
    try:
        await session.server.request("turn/steer", {
            "threadId": session.thread_id, "expectedTurnId": session.active_turn, "input": [{"type": "text", "text": body.text, "text_elements": []}],
        }, timeout=30)
    except RpcError as exc:
        raise HTTPException(409, str(exc)[:300])
    except (ConnectionError, TimeoutError):
        raise HTTPException(502, "Codex не отвечает")
    return {"steered": True}


@app.post("/approve", dependencies=[Depends(require_token)])
async def approve(body: Approve) -> dict:
    session = _sessions.get(body.session_key)
    pending = session.pending.get(body.request_id) if session else None
    if session is None or pending is None or session.server is None:
        raise HTTPException(404, "Вопрос уже закрыт")
    result = approval_result(pending["kind"], body.decision, body.answers)
    if result is None:
        raise HTTPException(422, "Такой ответ здесь невозможен")
    session.server.respond(pending["id"], result)
    return {"answered": True}


@app.post("/sessions/{session_key}/fork", dependencies=[Depends(require_token)])
async def fork(session_key: str, body: Fork) -> dict:
    """A copy of the session — its files, its conversation — under a new key. The thread id stays: the copy has its own CODEX_HOME."""
    source = get_session(session_key)
    if source.busy:
        raise HTTPException(409, "Сначала дождитесь конца хода")
    target = session_dir(body.new_key)
    if target.exists():
        raise HTTPException(409, "Такая сессия уже есть")
    if not source.home.exists():
        raise HTTPException(404, "У сессии ещё нет данных")
    await _stop_server(source)  # its database is copied: nothing may be writing to it
    await asyncio.to_thread(shutil.copytree, source.home, target, symlinks=True)
    copy = get_session(body.new_key)
    copy.thread_id = source.thread_id
    return {"thread_id": source.thread_id}


@app.delete("/sessions/{session_key}", dependencies=[Depends(require_token)])
async def delete_session(session_key: str) -> dict:
    session = get_session(session_key)
    if session.busy:
        raise HTTPException(409, "a turn of this session is running")
    await _stop_server(session)
    _sessions.pop(session_key, None)
    shutil.rmtree(session_dir(session_key), ignore_errors=True)
    return {"deleted": True}


# ── files ─────────────────────────────────────────────────────────────────────────────────────────

def _root(key: str) -> Path:
    session = get_session(key)
    session.workdir.mkdir(parents=True, exist_ok=True)
    return session.workdir


def _fs(call):
    try:
        return call()
    except fsops.FsError as exc:
        raise HTTPException(exc.status, exc.message)


@app.get("/sessions/{session_key}/fs", dependencies=[Depends(require_token)])
async def files_list(session_key: str, path: str = "") -> dict:
    return _fs(lambda: fsops.list_dir(_root(session_key), path))


@app.get("/sessions/{session_key}/file", dependencies=[Depends(require_token)])
async def file_read(session_key: str, path: str, download: bool = False) -> Response:
    root = _root(session_key)
    if download:
        target = _fs(lambda: fsops.resolve(root, path))
        if not target.is_file():
            raise HTTPException(404, "Файла нет")
        return FileResponse(target, filename=target.name, headers={"X-Content-Type-Options": "nosniff"})
    return Response(json.dumps(_fs(lambda: fsops.read_preview(root, path)), ensure_ascii=False), media_type="application/json")


@app.put("/sessions/{session_key}/file", dependencies=[Depends(require_token)])
async def file_write(session_key: str, path: str, request: Request) -> dict:
    root = _root(session_key)
    try:
        size = await fsops.write_stream(root, path, request.stream())
    except fsops.FsError as exc:
        raise HTTPException(exc.status, exc.message)
    return {"path": path, "size": size}


@app.post("/sessions/{session_key}/clone", dependencies=[Depends(require_token)])
async def clone(session_key: str, body: Clone) -> dict:
    root = _root(session_key)
    try:
        url, dest = fsops.clone_target(root, body.url)
        await fsops.git_clone(url, dest, {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ})
    except fsops.FsError as exc:
        raise HTTPException(exc.status, exc.message)
    return {"path": dest.name}


@app.get("/sessions/{session_key}/archive", dependencies=[Depends(require_token)])
async def archive(session_key: str) -> FileResponse:
    root = _root(session_key)
    try:
        path = await asyncio.to_thread(fsops.make_archive, root, DATA_DIR / ".tmp")
    except fsops.FsError as exc:
        raise HTTPException(exc.status, exc.message)
    return FileResponse(path, filename=f"{session_key}.zip", media_type="application/zip", background=BackgroundTask(lambda: path.unlink(missing_ok=True)))


# ── housekeeping ───────────────────────────────────────────────────────────────────────────────────

async def _reaper() -> None:
    """Ends processes of sessions that have been idle for long, and gives up on turns whose stream nobody ever started reading."""
    while True:
        await asyncio.sleep(30)
        now = time.monotonic()
        for session in list(_sessions.values()):
            if session.busy and not session.attached and now - session.busy_since > ORPHAN_SECONDS:
                await interrupt(session)
                await _stop_server(session)
                session.sink, session.busy, session.active_turn = None, False, None
            elif session.server is not None and not session.busy and not session.pending and now - session.last_used > IDLE_SECONDS:
                await _stop_server(session)
        if (os.getenv("AGENT_EXIT_ON_IDLE") == "1" and not in_flight and now - last_request > IDLE_SECONDS
                and not any(s.busy or s.pending for s in _sessions.values())):
            os.kill(os.getpid(), signal.SIGTERM)
            return


_codex_check: tuple[float, bool, str] | None = None
CODEX_CHECK_SECONDS = 60.0


async def codex_status() -> tuple[bool, str]:
    """Whether Codex really STARTS (`codex --version`), not merely whether a file called codex is on the PATH: the launcher can be
    installed while its platform binary is missing. Remembered for a minute so polling the health does not spawn a process each time."""
    global _codex_check
    now = asyncio.get_running_loop().time()
    if _codex_check is not None and now - _codex_check[0] < CODEX_CHECK_SECONDS:
        return _codex_check[1], _codex_check[2]
    if shutil.which(CODEX_BIN) is None:
        ok, detail = False, f"{CODEX_BIN}: не найден в PATH"
    else:
        try:
            proc = await asyncio.create_subprocess_exec(
                CODEX_BIN, "--version", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={k: os.environ[k] for k in _PASSTHROUGH if k in os.environ} | {"HOME": str(DATA_DIR), "CODEX_HOME": str(DATA_DIR / ".codex-check")},
            )
            out, err = await asyncio.wait_for(proc.communicate(), 15)
            text = (out or err).decode("utf-8", "replace").strip()
            ok, detail = proc.returncode == 0, (text.splitlines()[0] if proc.returncode == 0 and text else text[-300:] or f"код {proc.returncode}")
        except (OSError, TimeoutError) as exc:
            ok, detail = False, f"не запускается ({exc.__class__.__name__})"
    _codex_check = (now, ok, detail)
    return ok, detail


@app.get("/health")
async def health() -> dict:
    ok, detail = await codex_status()
    return {"ok": True, "codex": ok, "codex_detail": detail, "sessions": sum(1 for s in _sessions.values() if s.server is not None and s.server.alive)}


# ── checking an MCP server ─────────────────────────────────────────────────────────────────────

class McpCheck(BaseModel):
    server: McpIn


@app.post("/mcp/check", dependencies=[Depends(require_token)])
async def mcp_check(body: McpCheck) -> dict:
    """Start the server the way a session would and list its tools (checked with the real Codex: `mcpServerStatus/list` waits for the
    servers to start and returns their tools, or why they did not start). Runs in a throwaway home, without any session's files."""
    home = DATA_DIR / ".tmp" / f"mcp-{secrets.token_hex(6)}"
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    env.update({"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "TERM": "dumb", "NO_COLOR": "1"})
    env.update(mcp_env([body.server]))
    argv = [CODEX_BIN, "app-server", "-c", 'model="mcp-check"', *mcp_args([body.server])]
    server = AppServer(argv, env, str(home), on_notification=lambda m: None, on_request=_refuse_request, on_exit=lambda: None)
    try:
        await server.start()
        await server.request("initialize", {"clientInfo": {"name": "oreshnik", "title": "Oreshnik", "version": "1"}}, timeout=30)
        server.notify("initialized")
        result = await server.request("mcpServerStatus/list", {"detail": "toolsAndAuthOnly", "serverName": body.server.name},
                                      timeout=body.server.startup_timeout_sec + 30)
    except (RpcError, ConnectionError, TimeoutError, OSError) as exc:
        tail = bytes(server.stderr_tail).decode("utf-8", "replace").strip()
        return {"ok": False, "tools": [], "error": (tail[-400:] or f"{exc.__class__.__name__}: {exc}")}
    finally:
        await server.stop(grace=2.0)
        shutil.rmtree(home, ignore_errors=True)
    found = next((d for d in result.get("data") or [] if d.get("name") == body.server.name), None)
    if found is None:
        return {"ok": False, "tools": [], "error": "Codex не нашёл этот сервер в настройках"}
    tools = found.get("tools") or {}
    listed = [{"name": t.get("name") or key, "description": (t.get("description") or "")[:300]}
              for key, t in (tools.items() if isinstance(tools, dict) else enumerate(tools)) if isinstance(t, dict)]
    error = _mcp_error(found.get("toolsError"))
    return {"ok": error is None, "tools": sorted(listed, key=lambda t: t["name"]), "error": error}


async def _refuse_request(message: dict) -> None:
    return None


# ── the compat proxy: a gateway's answers, made digestible for Codex ─────────────────────────────
#
# Reproduced with the real Codex 0.169 against an endpoint whose final `response.completed` event carries `input_tokens_details` without
# `cached_tokens`: Codex fails to parse it ("stream disconnected before completion: failed to parse ResponseCompleted: missing field
# `cached_tokens`"), repeats the whole request, and after its retries fails the turn. The proxy changes nothing but the `usage` numbers of
# the final events, filling in what is missing with zeros; everything else passes through byte for byte.

_LOOPBACK = {"127.0.0.1", "::1"}
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
        "host", "content-length", "content-encoding", "accept-encoding"}
_FINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed", "response.done"}


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def fix_usage(usage: dict) -> dict:
    """`usage` with every number Codex's parser insists on present: the `*_tokens_details` objects with `cached_tokens` / `reasoning_tokens`."""
    usage = dict(usage)
    if "input_tokens" not in usage and "prompt_tokens" in usage:  # a chat-completions-style usage in a Responses stream
        usage["input_tokens"] = usage["prompt_tokens"]
    if "output_tokens" not in usage and "completion_tokens" in usage:
        usage["output_tokens"] = usage["completion_tokens"]
    usage["input_tokens"] = _count(usage.get("input_tokens"))
    usage["output_tokens"] = _count(usage.get("output_tokens"))
    usage["total_tokens"] = _count(usage.get("total_tokens")) or usage["input_tokens"] + usage["output_tokens"]
    for details, field_name in (("input_tokens_details", "cached_tokens"), ("output_tokens_details", "reasoning_tokens")):
        value = usage.get(details)
        value = dict(value) if isinstance(value, dict) else {}
        value[field_name] = _count(value.get(field_name))
        usage[details] = value
    return usage


def fix_sse_line(line: str) -> str:
    """One line of the event stream, with the final events' `usage` completed; any other line is returned as it came."""
    if not line.startswith("data:") or '"usage"' not in line:
        return line
    try:
        event = json.loads(line[5:].strip())
    except ValueError:
        return line
    response = event.get("response") if isinstance(event, dict) else None
    if not isinstance(response, dict) or event.get("type") not in _FINAL_EVENTS or not isinstance(response.get("usage"), dict):
        return line
    response["usage"] = fix_usage(response["usage"])
    return "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":"))


def _sse_event_lines(event: dict) -> list[str]:
    """The SSE block for one event, as lines without line endings (the last, empty line separates it from the next event)."""
    return ["event: " + str(event["type"]), "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")), ""]


class SseRepair:
    """Adds the standard Responses stream events a sparse gateway leaves out, which Codex 0.169 needs to show an answer.

    The rvyprivate adapter (glm-5.4-uncensored) streams only `response.created`, `response.output_text.delta` and
    `response.completed`; Codex reads those deltas and the usage but never receives `response.output_item.done` for the
    assistant message, so the turn completes with tokens spent and no text in the chat. For every message item that
    arrives without `response.output_item.added` this synthesizes the missing item/content/part/done events around the
    upstream ones. A gateway that already sends them is passed through untouched (its ids are remembered in `added`/`done`).
    """

    def __init__(self) -> None:
        self.added: set[str] = set()
        self.done: set[str] = set()

    def _add_item(self, item_id: str, output_index: int) -> list[str]:
        if item_id in self.added:
            return []
        self.added.add(item_id)
        return [
            *_sse_event_lines({"type": "response.output_item.added", "output_index": output_index,
                               "item": {"id": item_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []}}),
            *_sse_event_lines({"type": "response.content_part.added", "item_id": item_id, "output_index": output_index, "content_index": 0,
                               "part": {"type": "output_text", "text": "", "annotations": []}}),
        ]

    def lines(self, line: str) -> list[str]:
        """The lines to send for one upstream line, with any synthetic events placed before it."""
        if not line.startswith("data:"):
            return [line]
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            return [line]
        if not isinstance(event, dict):
            return [line]
        etype = event.get("type")
        before: list[str] = []
        if etype == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                self.added.add(item["id"])
        elif etype == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                self.done.add(item["id"])
        elif etype == "response.output_text.delta":
            item_id = event.get("item_id")
            index = event.get("output_index")
            if isinstance(item_id, str):
                before += self._add_item(item_id, index if isinstance(index, int) else 0)
        elif etype in _FINAL_EVENTS:
            response = event.get("response")
            output = response.get("output") if isinstance(response, dict) else None
            if isinstance(output, list):
                for index, item in enumerate(output):
                    if not isinstance(item, dict) or item.get("type") != "message":
                        continue
                    item_id = item.get("id")
                    if not isinstance(item_id, str) or item_id in self.done:
                        continue
                    before += self._add_item(item_id, index)
                    text = "".join(part.get("text", "") for part in item.get("content") or []
                                   if isinstance(part, dict) and isinstance(part.get("text"), str))
                    before += _sse_event_lines({"type": "response.output_text.done", "item_id": item_id, "output_index": index,
                                                "content_index": 0, "text": text})
                    before += _sse_event_lines({"type": "response.content_part.done", "item_id": item_id, "output_index": index,
                                                "content_index": 0, "part": {"type": "output_text", "text": text, "annotations": []}})
                    before += _sse_event_lines({"type": "response.output_item.done", "output_index": index, "item": item})
                    self.done.add(item_id)
        return before + [line]


def _input_item_text(item: dict) -> str:
    """The text of a Responses `input` message item, whichever shape its `content` came in."""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def fold_system_into_instructions(body: dict) -> dict:
    """Every `system`/`developer` item of `input` -> the request's `instructions`.

    llama.cpp turns `instructions` into the single leading system message and gives the rest of `input` to the model's Jinja
    chat template. Qwen's template refuses a system/developer message anywhere but first ("System message must be at the
    beginning"), and Codex after a context compaction rebuilds its history with the developer specification in the middle:
    every request then gets HTTP 500, which Codex shows as its fake "experiencing high demand" warning. Instructions are
    where those items belong anyway — the converter puts them ahead of the conversation.
    """
    items = body.get("input")
    if not isinstance(items, list):
        return body
    kept: list = []
    hoisted: list[str] = []
    changed = False
    for item in items:
        role = item.get("role") if isinstance(item, dict) else None
        if role not in ("system", "developer"):
            kept.append(item)
            continue
        text = _input_item_text(item)
        if text:
            hoisted.append(text)
        else:  # non-text content: keep it in the conversation, just not as a system message
            kept.append({**item, "role": "user"})
        changed = True
    if not changed:
        return body
    body = dict(body)
    body["input"] = kept
    if hoisted:
        instructions = body.get("instructions")
        parts = [instructions] if isinstance(instructions, str) and instructions else []
        body["instructions"] = "\n\n".join(parts + hoisted)
    return body


IMAGE_PLACEHOLDER = "[image omitted: this model does not accept image input]"
_IMAGE_PART_TYPES = ("input_image", "image_url", "image")


def _replace_image_parts(value):
    """(new value, changed): every image content part anywhere in `value` becomes a text placeholder of the same position."""
    if isinstance(value, dict):
        if value.get("type") in _IMAGE_PART_TYPES:
            return {"type": "input_text", "text": IMAGE_PLACEHOLDER}, True
        changed = False
        out = {}
        for key, item in value.items():
            new, item_changed = _replace_image_parts(item)
            out[key] = new
            changed = changed or item_changed
        return (out if changed else value), changed
    if isinstance(value, list):
        changed = False
        out = []
        for item in value:
            new, item_changed = _replace_image_parts(item)
            out.append(new)
            changed = changed or item_changed
        return (out if changed else value), changed
    return value, False


def strip_images(body: dict) -> dict:
    """Images in `input` -> a text placeholder; the `view_image` tool is taken away.

    A text-only model on llama.cpp (no mmproj) answers any request carrying an image with HTTP 500 "image input is not
    supported", which Codex masks as its fake "experiencing high demand". The image does not have to be attached by the
    user: Codex's own `view_image` tool returns a picture, and once that tool result is in the history every following
    request of the session fails. The placeholder keeps the conversation usable and tells the model why it sees no picture.
    """
    changed = False
    out = dict(body)
    items = body.get("input")
    if isinstance(items, list):
        new_items = []
        for item in items:
            if isinstance(item, dict) and item.get("type") in _IMAGE_PART_TYPES:
                # a bare image item is not a valid response input on its own; wrap it back into a user message
                new_items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": IMAGE_PLACEHOLDER}]})
                changed = True
            elif isinstance(item, dict) and isinstance(item.get("output"), dict) and item["output"].get("type") in _IMAGE_PART_TYPES:
                new_items.append({**item, "output": [{"type": "input_text", "text": IMAGE_PLACEHOLDER}]})
                changed = True
            else:
                new, item_changed = _replace_image_parts(item)
                new_items.append(new)
                changed = changed or item_changed
        if changed:
            out["input"] = new_items
    tools = body.get("tools")
    if isinstance(tools, list):
        def is_view_image(tool) -> bool:
            if not isinstance(tool, dict):
                return False
            fn = tool.get("function")
            name = tool.get("name") or (fn.get("name") if isinstance(fn, dict) else None)
            return name == "view_image"
        kept = [t for t in tools if not is_view_image(t)]
        if len(kept) != len(tools):
            out["tools"] = kept
            changed = True
    return out if changed else body


_TEXT_PART_TYPES = ("input_text", "output_text", "text")


def _text_parts_text(parts) -> str | None:
    """The joined text of a content array made only of text parts, or None when it has anything else."""
    if not isinstance(parts, list) or not parts:
        return None
    texts = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") not in _TEXT_PART_TYPES or not isinstance(part.get("text"), str):
            return None
        texts.append(part["text"])
    return "\n".join(texts)


def flatten_text_content(body: dict) -> dict:
    """Message content / tool output given as an array of text parts -> a plain string.

    Codex always sends user messages as `[{"type": "input_text", "text": …}]`, while some gateways (the «rvyprivate»
    Responses adapter behind 13.143.163.243, model glm-5.4-uncensored) answer that exact shape with 400
    `rvyprivate: invalid request parameters` but take the same text as a string (OpenAI's own API takes both). Parts that
    are not all text are left alone — `strip_images` has already replaced images in a proxied request, so in practice
    every array becomes a string.
    """
    items = body.get("input")
    if not isinstance(items, list):
        return body
    changed = False
    out = []
    for item in items:
        if isinstance(item, dict):
            if item.get("role") in ("user", "assistant", "system", "developer") and isinstance(item.get("content"), list):
                text = _text_parts_text(item["content"])
                if text is not None:
                    item = {**item, "content": text}
                    changed = True
            elif item.get("type") == "function_call_output" and isinstance(item.get("output"), list):
                text = _text_parts_text(item["output"])
                if text is not None:
                    item = {**item, "output": text}
                    changed = True
        out.append(item)
    if not changed:
        return body
    return {**body, "input": out}


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return "" if value is None else str(value)


def chat_request(body: dict) -> dict:
    """A Responses request turned into a chat-completions one (messages, function tools, tool_choice)."""
    messages: list[dict] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    items = body.get("input")
    if isinstance(items, str):
        messages.append({"role": "user", "content": items})
    elif isinstance(items, list):
        pending_calls: list[dict] = []

        def flush_calls() -> None:
            nonlocal pending_calls
            if not pending_calls:
                return
            if messages and messages[-1].get("role") == "assistant" and not messages[-1].get("tool_calls"):
                messages[-1]["tool_calls"] = pending_calls
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": pending_calls})
            pending_calls = []

        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "function_call":
                call_id = item.get("call_id") or item.get("id") or ("call_" + secrets.token_hex(8))
                pending_calls.append({"id": str(call_id), "type": "function",
                                      "function": {"name": str(item.get("name") or ""), "arguments": str(item.get("arguments") or "")}})
                continue
            flush_calls()
            if item_type == "function_call_output":
                messages.append({"role": "tool", "tool_call_id": str(item.get("call_id") or ""), "content": _content_text(item.get("output"))})
                continue
            role = item.get("role")
            if role in ("user", "assistant", "system", "developer") or item_type == "message":
                chat_role = "system" if role in ("system", "developer") else (role or "user")
                messages.append({"role": chat_role, "content": _content_text(item.get("content"))})
        flush_calls()
    out: dict[str, Any] = {"model": body.get("model"), "messages": messages, "stream": True, "stream_options": {"include_usage": True}}
    tools = body.get("tools")
    if isinstance(tools, list):
        chat_tools = []
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("type") != "function" or not tool.get("name"):
                continue
            function: dict[str, Any] = {"name": str(tool["name"])}
            if isinstance(tool.get("description"), str):
                function["description"] = tool["description"]
            if isinstance(tool.get("parameters"), dict):
                function["parameters"] = tool["parameters"]
            chat_tools.append({"type": "function", "function": function})
        if chat_tools:
            out["tools"] = chat_tools
            choice = body.get("tool_choice")
            if isinstance(choice, str) and choice in ("auto", "required", "none"):
                out["tool_choice"] = choice
            elif isinstance(choice, dict) and choice.get("type") == "function" and choice.get("name"):
                out["tool_choice"] = {"type": "function", "function": {"name": str(choice["name"])}}
            if isinstance(body.get("parallel_tool_calls"), bool):
                out["parallel_tool_calls"] = body["parallel_tool_calls"]
    if isinstance(body.get("max_output_tokens"), int):
        out["max_tokens"] = body["max_output_tokens"]
    return out


class ChatResponsesStream:
    """Chat-completions chunks (and tool_calls) turned into the Responses SSE events Codex understands."""

    def __init__(self, model: str, mapping: dict[str, tuple[str, str]] | None = None) -> None:
        self.model = model
        self.mapping = mapping or {}
        self.response_id = "resp_" + secrets.token_hex(12)
        self.created_at = int(time.time())
        self.next_index = 0
        self.items: dict[int, dict] = {}
        self.message_index: int | None = None
        self.message_id: str | None = None
        self.message_text: list[str] = []
        self.message_open = False
        self.tool_calls: dict[int, dict] = {}
        self.upstream_usage: dict | None = None
        self.finished = False
        self.failed = False

    def start_lines(self) -> list[str]:
        response = {"id": self.response_id, "object": "response", "created_at": self.created_at,
                    "status": "in_progress", "model": self.model, "output": []}
        return _sse_event_lines({"type": "response.created", "response": response})

    def _open_message(self) -> list[str]:
        if self.message_open:
            return []
        self.message_index = self.next_index
        self.next_index += 1
        self.message_id = "msg_" + secrets.token_hex(8)
        self.message_open = True
        return [
            *_sse_event_lines({"type": "response.output_item.added", "output_index": self.message_index,
                               "item": {"id": self.message_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []}}),
            *_sse_event_lines({"type": "response.content_part.added", "item_id": self.message_id, "output_index": self.message_index,
                               "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}}),
        ]

    def _tool_call(self, tc: dict) -> list[str]:
        lines: list[str] = []
        index = tc.get("index") if isinstance(tc.get("index"), int) else 0
        function = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        if index not in self.tool_calls:
            call_id = tc.get("id") or ("call_" + secrets.token_hex(8))
            name = str(function.get("name") or "")
            namespace = None
            if name in self.mapping:
                namespace, name = self.mapping[name]
            out_index = self.next_index
            self.next_index += 1
            item_id = "fc_" + secrets.token_hex(8)
            item: dict[str, Any] = {"id": item_id, "type": "function_call", "status": "in_progress",
                                    "call_id": str(call_id), "name": name, "arguments": ""}
            if namespace:
                item["namespace"] = namespace
            self.tool_calls[index] = {"item": item, "item_id": item_id, "output_index": out_index, "arguments": []}
            lines += _sse_event_lines({"type": "response.output_item.added", "output_index": out_index, "item": item})
        entry = self.tool_calls[index]
        arguments = function.get("arguments")
        if isinstance(arguments, str) and arguments:
            entry["arguments"].append(arguments)
            lines += _sse_event_lines({"type": "response.function_call_arguments.delta", "item_id": entry["item_id"],
                                       "output_index": entry["output_index"], "delta": arguments})
        return lines

    def feed(self, line: str) -> list[str]:
        if self.finished or not line.startswith("data:"):
            return []
        payload = line[5:].strip()
        if payload == "[DONE]":
            return self.finish()
        try:
            chunk = json.loads(payload)
        except ValueError:
            return []
        if not isinstance(chunk, dict):
            return []
        if isinstance(chunk.get("error"), dict) or isinstance(chunk.get("error"), str):
            self.failed = self.finished = True
            return _sse_event_lines({"type": "response.failed", "response": {"id": self.response_id, "status": "failed", "error": chunk["error"]}})
        if isinstance(chunk.get("usage"), dict):
            self.upstream_usage = chunk["usage"]
        lines: list[str] = []
        choices = chunk.get("choices")
        if isinstance(choices, list) and choices:
            choice = choices[0] if isinstance(choices[0], dict) else {}
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                lines += self._open_message()
                self.message_text.append(content)
                lines += _sse_event_lines({"type": "response.output_text.delta", "item_id": self.message_id,
                                           "output_index": self.message_index, "content_index": 0, "delta": content})
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        lines += self._tool_call(tc)
        return lines

    def finish(self) -> list[str]:
        if self.finished:
            return []
        self.finished = True
        lines: list[str] = []
        if self.message_open:
            text = "".join(self.message_text)
            item = {"id": self.message_id, "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}]}
            lines += _sse_event_lines({"type": "response.output_text.done", "item_id": self.message_id, "output_index": self.message_index,
                                       "content_index": 0, "text": text})
            lines += _sse_event_lines({"type": "response.content_part.done", "item_id": self.message_id, "output_index": self.message_index,
                                       "content_index": 0, "part": {"type": "output_text", "text": text, "annotations": []}})
            lines += _sse_event_lines({"type": "response.output_item.done", "output_index": self.message_index, "item": item})
            self.items[self.message_index] = item
        for entry in sorted(self.tool_calls.values(), key=lambda e: e["output_index"]):
            arguments = "".join(entry["arguments"])
            item = {**entry["item"], "status": "completed", "arguments": arguments}
            lines += _sse_event_lines({"type": "response.function_call_arguments.done", "item_id": entry["item_id"],
                                       "output_index": entry["output_index"], "arguments": arguments})
            lines += _sse_event_lines({"type": "response.output_item.done", "output_index": entry["output_index"], "item": item})
            self.items[entry["output_index"]] = item
        output = [self.items[index] for index in sorted(self.items)]
        usage = dict(self.upstream_usage) if isinstance(self.upstream_usage, dict) else {}
        if "input_tokens_details" not in usage and isinstance(usage.get("prompt_tokens_details"), dict):
            usage["input_tokens_details"] = {"cached_tokens": _count(usage["prompt_tokens_details"].get("cached_tokens"))}
        if "output_tokens_details" not in usage and isinstance(usage.get("completion_tokens_details"), dict):
            usage["output_tokens_details"] = {"reasoning_tokens": _count(usage["completion_tokens_details"].get("reasoning_tokens"))}
        usage = fix_usage(usage)
        text = "".join(self.message_text) if self.message_open else ""
        response = {"id": self.response_id, "object": "response", "created_at": self.created_at, "status": "completed",
                    "model": self.model, "output": output, "output_text": text, "usage": usage}
        lines += _sse_event_lines({"type": "response.completed", "response": response})
        return lines


@app.api_route("/compat/{token}/{path:path}", methods=["GET", "POST"])
async def compat(token: str, path: str, request: Request) -> Response:
    conf = _compat.get(token)
    if conf is None or request.client is None or request.client.host not in _LOOPBACK:
        raise HTTPException(404)
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
    content = await request.body()
    mapping: dict[str, tuple[str, str]] = {}
    chat_mode = False
    chat_model = ""
    if content and "json" in request.headers.get("content-type", "json"):
        try:
            body = json.loads(content)
        except ValueError:
            body = None
        if isinstance(body, dict):
            fixed = fold_system_into_instructions(body)
            if fixed is not body:
                body = fixed
                content = json.dumps(body, ensure_ascii=False).encode()
            clean = strip_images(body)
            if clean is not body:
                body = clean
                content = json.dumps(body, ensure_ascii=False).encode()
            flat = flatten_text_content(body)
            if flat is not body:
                body = flat
                content = json.dumps(body, ensure_ascii=False).encode()
            if conf.flatten or conf.chat:
                body, mapping = toolfold.unfold_request(body)
                content = json.dumps(body, ensure_ascii=False).encode()
            if conf.chat and request.method == "POST" and path.rstrip("/").endswith("responses"):
                chat_mode = True
                chat_model = str(body.get("model") or "")
                content = json.dumps(chat_request(body), ensure_ascii=False).encode()
    client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None))
    upstream_url = f"{conf.upstream}/chat/completions" if chat_mode else f"{conf.upstream}/{path}"
    upstream_request = client.build_request(
        request.method, upstream_url, params=None if chat_mode else request.query_params, headers=headers, content=content
    )
    try:
        reply = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(502, f"upstream: {exc.__class__.__name__}") from exc
    out_headers = {k: v for k, v in reply.headers.items() if k.lower() not in _HOP}
    if "text/event-stream" not in reply.headers.get("content-type", ""):
        body_bytes = await reply.aread()
        await reply.aclose()
        await client.aclose()
        if mapping and "function_call" in body_bytes.decode("utf-8", "replace"):
            try:
                body_bytes = json.dumps(toolfold.fold_event(json.loads(body_bytes), mapping), ensure_ascii=False).encode()
            except (ValueError, TypeError, AttributeError):
                pass
        return Response(body_bytes, status_code=reply.status_code, headers=out_headers)

    async def events():
        repair = SseRepair()
        try:
            if chat_mode:
                chat_stream = ChatResponsesStream(chat_model, mapping)
                for part in chat_stream.start_lines():
                    yield part + "\n"
                async for line in reply.aiter_lines():
                    for part in chat_stream.feed(line):
                        yield part + "\n"
                for part in chat_stream.finish():
                    yield part + "\n"
                return
            async for line in reply.aiter_lines():
                if conf.fix_usage:
                    line = fix_sse_line(line)
                line = toolfold.fold_sse_line(line, mapping)
                for part in repair.lines(line):
                    yield part + "\n"
        finally:
            await reply.aclose()
            await client.aclose()

    return StreamingResponse(events(), status_code=reply.status_code, headers=out_headers, media_type="text/event-stream")
