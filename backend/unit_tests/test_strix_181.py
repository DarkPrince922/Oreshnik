"""Strix CLI contract tests; no database, Docker or model calls required."""
import json
from pathlib import Path

import pytest
from app.core.config import settings
from app.core.runtime_settings import BY_KEY, parse
from app.engine.base import ScanSpec, strix_tuning_env
from app.engine.local import LocalRunner, strix_argv
from app.engine.ssh import build_script
from app.models.llm_profile import LLMProfile, Provider
from app.services import activity, llm


def spec(tmp_path):
    return ScanSpec(1, ["https://example.test"], "quick", None, 2, tmp_path, "test-run")


def test_models_use_the_scan_connection(monkeypatch):
    monkeypatch.setattr(settings, "strix_effort_llms", "small, big")
    monkeypatch.setattr(llm, "decrypt", lambda value: "test-key")
    profile = LLMProfile(provider=Provider.custom, model="root", base_url="http://localhost/v1", api_key_enc="ciphertext")
    env = llm.build_strix_env(profile)
    assert json.loads(env["STRIX_EFFORT_LLMS"]) == ["openai/small", "openai/big"]
    assert env["STRIX_LLM"] == "openai/root"
    assert env["LLM_API_BASE"] == "http://localhost/v1"
    assert env["LLM_API_KEY"] == "test-key"


def test_settings_reach_both_runners(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "strix_skills", "idor,mass_assignment")
    monkeypatch.setattr(settings, "strix_skills_dir", "/opt/team skills:/opt/common")
    monkeypatch.setattr(settings, "strix_pause_on_provider_quota", True)
    run = spec(tmp_path)
    argv = strix_argv(run, "strix")
    assert "--skills=idor,mass_assignment" in argv
    env = LocalRunner(strix_bin="strix").build_env(run)
    assert env["STRIX_PAUSE_ON_PROVIDER_QUOTA"] == "true"
    assert env["STRIX_ACTION_APPROVAL_MODE"] == "auto"
    assert env["STRIX_ACTION_APPROVAL_ON_TIMEOUT"] == "block"
    script = build_script(run, argv, "/tmp/scan")
    assert "export STRIX_PAUSE_ON_PROVIDER_QUOTA=true" in script
    assert "export STRIX_SKILLS_DIR='/opt/team skills:/opt/common'" in script
    assert "--skills=idor,mass_assignment" in script


def test_ui_settings_validate():
    assert parse(BY_KEY["strix_effort_llms"], "small,big") == "small,big"
    with pytest.raises(ValueError):
        parse(BY_KEY["strix_skills"], "idor; touch /tmp/x")
    with pytest.raises(ValueError):
        parse(BY_KEY["strix_action_approval_timeout_seconds"], 0)


def test_roster_reads_181_metadata_and_preserves_finished_agents(tmp_path):
    path = tmp_path / "agents.json"
    path.write_text(json.dumps({
        "statuses": {"a": "running", "b": "completed"},
        "metadata": {"a": {"model": "openai/small", "effort": 1}},
        "pause_reason": "provider_quota",
    }))
    rows = activity.read_roster(path)
    a, b = rows
    assert (a["model"], a["effort"], a["status"]) == ("openai/small", 1, "provider_paused")
    assert b["status"] == "completed"
    assert b["model"] is None


def test_legacy_roster_still_works(tmp_path):
    path = tmp_path / "agents.json"
    path.write_text('{"statuses":{"a":"running"}}')
    row = activity.read_roster(path)[0]
    assert row["status"] == "running"
    assert row["model"] is None


def test_automatic_mode_never_requests_approval(monkeypatch):
    monkeypatch.setattr(settings, "strix_action_approval_mode", "auto")
    assert strix_tuning_env()["STRIX_ACTION_APPROVALS"] == "false"
    monkeypatch.setattr(settings, "strix_action_approval_mode", "ask")
    assert strix_tuning_env()["STRIX_ACTION_APPROVALS"] == "true"


def test_approval_decisions_expiry_and_duplicates(tmp_path):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from app.services.scan_approvals import submit_decision
    from app.engine.bridge_transport import STATE_NAME, DECISIONS_NAME
    identifier = str(uuid4())
    event = {"approval_id": identifier, "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
    snapshot = tmp_path / STATE_NAME
    snapshot.write_text(json.dumps({"pending": [event]}))
    submit_decision(tmp_path, identifier, True, 7)
    decision = json.loads((tmp_path / DECISIONS_NAME / (identifier + ".json")).read_text())
    assert decision == {"approved": True, "decided_by": "user:7"}
    with pytest.raises(ValueError, match="уже отправлено"):
        submit_decision(tmp_path, identifier, False, 8)
    with pytest.raises(ValueError):
        submit_decision(tmp_path, "../../unsafe", True, 7)
    event["approval_id"] = str(uuid4())
    event["truncated"] = True
    snapshot.write_text(json.dumps({"pending": [event]}))
    with pytest.raises(ValueError, match="не полностью"):
        submit_decision(tmp_path, event["approval_id"], True, 7)
    event["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    snapshot.write_text(json.dumps({"pending": [event]}))
    with pytest.raises(ValueError, match="истекло"):
        submit_decision(tmp_path, event["approval_id"], False, 7)


def test_bridge_delivers_decision_on_coordinator_loop(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4
    from app.engine import strix_bridge
    from app.services.scan_approvals import submit_decision
    from datetime import datetime, timedelta, timezone
    monkeypatch.chdir(tmp_path)
    identifier = str(uuid4())
    received = []
    class Guard:
        def resolve(self, *args):
            received.append(args)
            return True
    coordinator = SimpleNamespace(action_approvals=Guard())
    async def upstream(**kwargs):
        assert kwargs["proxy"] is True
        kwargs["approval_event_sink"]({"type": "requested", "approval_id": identifier,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()})
        submit_decision(tmp_path, identifier, False, 7)
        for _ in range(20):
            if received:
                break
            await asyncio.sleep(.05)
        assert received == [(identifier, False, "user:7")]
    asyncio.run(strix_bridge.run_with_controls(upstream, coordinator=coordinator))
    assert json.loads((tmp_path / strix_bridge.STATE).read_text())["pending"] == []


def test_approval_routes_enforce_roles_and_visibility(monkeypatch, tmp_path):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from app.api import scans
    from app.api.deps import get_current_user
    from app.core.db import get_db
    from app.models.user import Role
    from app.models.scan import ScanStatus
    app = FastAPI()
    app.include_router(scans.router)
    app.dependency_overrides[get_db] = lambda: None
    who = SimpleNamespace(id=1, role=Role.viewer)
    app.dependency_overrides[get_current_user] = lambda: who
    def visible(db, user, scan_id):
        if scan_id != 1:
            raise HTTPException(404)
        return SimpleNamespace(status=ScanStatus.running)
    monkeypatch.setattr(scans, "_get_visible", visible)
    monkeypatch.setattr(scans, "scan_dir", lambda _: tmp_path)
    client = TestClient(app)
    assert client.get("/api/scans/1/approvals").status_code == 403
    assert client.post("/api/scans/1/approvals/x", json={"approved": True}).status_code == 403
    who.role = Role.operator
    assert client.get("/api/scans/2/approvals").status_code == 404
    assert client.get("/api/scans/1/approvals").json() == {"pending": [], "history": []}
    assert client.post("/api/scans/1/approvals/x", json={"approved": "false"}).status_code == 422


def test_ssh_control_transfer_is_atomic_and_consumes_only_sent_commands(tmp_path):
    from app.engine.bridge_transport import sync_controls, STATE_NAME, DECISIONS_NAME
    from types import SimpleNamespace
    from uuid import uuid4
    remote = tmp_path / "remote"
    remote.mkdir()
    local = tmp_path / "local"
    local.mkdir()
    (remote / STATE_NAME).write_text('{"pending":[],"history":[]}')
    decisions = local / DECISIONS_NAME
    decisions.mkdir()
    identifier = str(uuid4())
    path = decisions / (identifier + ".json")
    path.write_text('{"approved":false}')
    class Connection:
        def get_file(self, source, destination, max_bytes):
            destination.write_bytes(Path(source).read_bytes())
            return True
        def makedirs(self, directory):
            Path(directory).mkdir(exist_ok=True)
        def write_file(self, destination, data):
            assert destination.endswith(".tmp")
            Path(destination).write_bytes(data)
        def run(self, command):
            import shlex
            args = shlex.split(command)
            Path(args[-2]).replace(args[-1])
            return SimpleNamespace(status=0)
    sync_controls(Connection(), local, str(remote))
    assert not path.exists()
    assert json.loads((remote / DECISIONS_NAME / path.name).read_text()) == {"approved": False}
    assert (local / STATE_NAME).is_file()


def test_bridge_uses_the_strix_python_not_panel_python(monkeypatch, tmp_path):
    from app.engine.bridge_transport import local_bridge_argv, BRIDGE_NAME
    binary = tmp_path / "bin"
    binary.mkdir()
    python = binary / "python"
    python.touch()
    strix = binary / "strix"
    strix.write_text("#!/bin/sh\n")
    strix.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary))
    argv = local_bridge_argv(["strix", "-n", "--target=example.test"], tmp_path)
    assert argv == [str(python), BRIDGE_NAME, "-n", "--target=example.test"]
    assert (tmp_path / BRIDGE_NAME).is_file()


def test_provision_upgrades_an_existing_older_strix(monkeypatch):
    from app.services.provision import plan, default_commands
    from app.services.ssh_runner import RemoteState
    monkeypatch.setattr(settings, "strix_version", "1.8.1")
    state = RemoteState(docker_cli=True, docker_ok=True, strix_path="/venv/bin/strix",
                        strix_version="Strix 1.7.0", python3=True, setsid=True, uv=True, enigma=True)
    assert [step.key for step in plan(state, default_commands())] == ["strix", "image"]
    state.strix_version = "Strix 1.8.1"
    assert plan(state, default_commands()) == []
