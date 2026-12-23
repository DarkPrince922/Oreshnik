"""Single-process supervisor. Private Unix socket, no TCP, database or user-supplied Docker options."""
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import threading

from fastapi import FastAPI, HTTPException, Path as Param

PROJECT = os.environ["AGENT_PROJECT"]
IMAGE = os.environ["AGENT_IMAGE"]
VOLUME = os.environ["AGENT_HOMES_VOLUME"]
ROOT = Path("/homes/users")
LABEL = "io.oreshnik.agents"
SCOPE = hashlib.sha256(PROJECT.encode()).hexdigest()[:16]
ALLOWED_ENV = ("AGENT_IDLE_SECONDS", "AGENT_MAX_PROCESSES", "AGENT_APPROVAL_TIMEOUT_SECONDS",
               "AGENT_MAX_UPLOAD_MB", "AGENT_MAX_ARCHIVE_MB")
lock = threading.Lock()
log = logging.getLogger("uvicorn.error")


def docker(*args, env=None, timeout=25):
    result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout, env=env)
    if result.returncode:
        raise RuntimeError(result.stderr[:500])
    return result.stdout.strip()


def inspect(kind, name):
    result = docker(kind, "ls", "-q", "--no-trunc", "--filter", f"name=^{name}$",
                    *(["-a"] if kind == "container" else []))
    if not result and kind == "container":
        # Container names in Docker's name filter include a leading slash.
        result = docker("container", "ls", "-aq", "--no-trunc", "--filter", f"name=^/{name}$")
    if not result:
        return None
    data = json.loads(docker(kind, "inspect", result))[0]
    labels = data["Config"]["Labels"] if kind == "container" else data["Labels"]
    if (labels or {}).get(LABEL) != SCOPE or data["Name"].lstrip("/") != name:
        raise RuntimeError("Resource name collision")
    return data


def peers():
    for service in ("backend", "agent-worker"):
        ids = docker("ps", "-q", "--no-trunc", "--filter", f"label=com.docker.compose.project={PROJECT}",
                     "--filter", f"label=com.docker.compose.service={service}")
        for cid in ids.splitlines():
            yield service, cid


def check_network(container, network, trusted):
    if network and (network["Driver"] != "bridge" or network["Scope"] != "local"):
        raise RuntimeError("Unexpected network driver or scope")
    permitted = set(trusted)
    if container:
        permitted.add(container["Id"])
        host = container["HostConfig"]
        attached = set(container["NetworkSettings"]["Networks"])
        if (attached != {container["HostConfig"]["NetworkMode"]} or host.get("PortBindings")
                or host.get("PublishAllPorts") or host.get("Privileged")):
            raise RuntimeError("Unexpected agent network attachment or host ports")
    if network and set(network.get("Containers") or {}) - permitted:
        raise RuntimeError("Untrusted peer on private bridge")


def provision(uid):
    if not (ROOT / ".complete").is_file():
        raise RuntimeError("Agent migration incomplete")
    home = ROOT / str(uid)
    home.mkdir(mode=0o700, exist_ok=True)
    if home.is_symlink() or not home.is_dir():
        raise RuntimeError("Invalid user home")
    name = f"ore-{SCOPE}-u{uid}"
    net = name + "-net"
    label = f"{LABEL}={SCOPE}"
    network = inspect("network", net)
    container = inspect("container", name)
    trusted = {cid: service for service, cid in peers()}
    check_network(container, network, trusted)
    if not network:
        docker("network", "create", "--driver", "bridge", "--label", label, net)
    attached = (network or {}).get("Containers") or {}
    for cid, service in trusted.items():
        if cid not in attached:
            # Attaching a peer to a bridge with hundreds of published listener ports can take longer than
            # the default Docker CLI budget on a small VPS; do not fail provisioning halfway through.
            docker("network", "connect", "--alias", service, net, cid, timeout=120)

    image_id = docker("image", "inspect", "--format", "{{.Id}}", IMAGE)
    env = {k: os.environ[k] for k in ALLOWED_ENV if k in os.environ}
    memory = os.getenv("AGENT_MEM_LIMIT", "2g")
    config = hashlib.sha256(json.dumps([image_id, VOLUME, memory, env], sort_keys=True).encode()).hexdigest()
    if container and container["Config"]["Labels"].get("io.oreshnik.config") != config:
        docker("rm", "-f", container["Id"])
        container = None
    if not container:
        token = secrets.token_hex(32)
        docker("create", "--name", name, "--label", label, "--label", f"io.oreshnik.config={config}",
               "--network", net, "--user", "0:0", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--pids-limit", "512", "--memory", memory, "--tmpfs", "/tmp",
               "--mount", f"type=volume,src={VOLUME},dst=/data/agent,volume-subpath=users/{uid},volume-nocopy",
               "--env", "AGENT_TOKEN", "--env", "AGENT_EXIT_ON_IDLE=1",
               *(arg for key in env for arg in ("--env", key)), image_id,
               env={**os.environ, "AGENT_TOKEN": token})
        container = inspect("container", name)
    mounts = container["HostConfig"]["Mounts"]
    if (len(mounts) != 1 or mounts[0]["Source"] != VOLUME or
            mounts[0].get("VolumeOptions", {}).get("Subpath") != f"users/{uid}" or
            container["HostConfig"]["NetworkMode"] != net):
        raise RuntimeError("Docker did not preserve the isolated mount/network")
    token = next(e.split("=", 1)[1] for e in container["Config"]["Env"] if e.startswith("AGENT_TOKEN="))
    if not container["State"]["Running"]:
        docker("start", container["Id"])
    # Check the effective Docker state, including attachments made outside this manager.
    current = inspect("container", name)
    actual = inspect("network", net)
    if not actual or not current or current["Id"] != container["Id"] or current["Id"] not in (actual.get("Containers") or {}):
        raise RuntimeError("Agent is not on its private bridge")
    check_network(current, actual, trusted)
    return {"host": name, "token": token}


def clean_up():
    # Keep persistent homes. Only remove resources created by this project's supervisor.
    label = f"label={LABEL}={SCOPE}"
    containers = docker("ps", "-aq", "--filter", label).splitlines()
    if containers:
        docker("rm", "-f", *containers)
    for net in docker("network", "ls", "-q", "--filter", label).splitlines():
        members = json.loads(docker("network", "inspect", net))[0].get("Containers") or {}
        for cid in members:
            docker("network", "disconnect", net, cid)
        docker("network", "rm", net)


@asynccontextmanager
async def lifespan(app):
    version = docker("version", "--format", "{{.Server.APIVersion}}")
    if tuple(map(int, version.split("."))) < (1, 45):
        raise RuntimeError("Docker Engine 26+ required for volume-subpath")
    try:
        yield
    finally:
        clean_up()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.post("/users/{uid}")
def ensure_user(uid: int = Param(gt=0, le=2147483647)):
    with lock:
        try:
            return provision(uid)
        except (RuntimeError, subprocess.SubprocessError, OSError, LookupError) as exc:
            log.error("Cannot start user %d: %s", uid, exc)
            raise HTTPException(503, "Personal agent unavailable") from exc
