"""«Агент»: EnIGMA CTF agent — the loop's parsing helpers, the API, local and SSH-runner execution paths."""

import base64
import json
import uuid

import pytest

from app.core.db import SessionLocal
from app.enigma import agent
from app.models import Provider, Role
from app.models.enigma import EnigmaEvent, EnigmaSession
from app.models.runner import RunnerKind, RunnerStatus
from app.models.scan import Finding, ScanStatus
from app.services.scan_files import scan_dir
from app.services.ssh_runner import RemoteState
from app.worker import tasks
from tests.conftest import make_profile, make_runner, make_scan, make_ssh_runner
from tests.test_agent import custom_gateway, op_user, openai_profile


def _grant_agent(client, admin_headers, user_id: int) -> None:
    r = client.patch(f"/api/users/{user_id}", json={"agent_access": True}, headers=admin_headers)
    assert r.status_code == 200


@pytest.fixture
def agent_user(client):
    from tests.conftest import auth_headers, make_user

    user, headers = op_user(client, "ctf@example.com")
    make_user("admin@example.com", role=Role.admin)
    admin_headers = auth_headers(client, "admin@example.com")
    _grant_agent(client, admin_headers, user.id)
    return user, headers, admin_headers


def session_body(profile_id: int, **over):
    return {
        "llm_profile_id": profile_id,
        "category": "web",
        "challenge_name": "notes",
        "description": "Find the flag in the notes app.",
        **over,
    }


# ── the engine: parsing and history ────────────────────────────────────────

def test_parse_action_takes_the_last_fenced_block_as_the_command():
    thought, command = agent.parse_action("Let's look around.\n```bash\nls -la\n```\nExtra notes")
    assert command == "ls -la" and "Let's look around." in thought and "Extra notes" in thought
    thought, command = agent.parse_action("first\n```sh\nls\n```\nthen\n```\ncat flag\n```")
    assert command == "cat flag" and "first" in thought
    thought, command = agent.parse_action("thinking\n```\nid")
    assert command == "id" and thought == "thinking"
    with pytest.raises(ValueError):
        agent.parse_action("no code block here")
    with pytest.raises(ValueError):
        agent.parse_action("```\n\n```")


def test_submission_marker_is_extracted_from_command_output():
    assert agent.find_submission("noise <<SUBMISSION||flag{test}||SUBMISSION>> tail") == "flag{test}"
    assert agent.find_submission("just output") is None
    assert agent.find_submission("<<SUBMISSION||||SUBMISSION>>") is None


def test_long_output_is_summarized_and_long_runs_are_trimmed():
    short = "a\nb\nc"
    assert agent.summarize_output(short) == short
    long = "\n".join(str(i) for i in range(300))
    summary = agent.summarize_output(long)
    assert "lines omitted" in summary and summary.startswith("0\n1\n") and summary.endswith("\n299")
    assert "\x1b[31m" not in agent.clean_output("\x1b[31mred\x1b[0m")

    history = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "challenge", "_instance": True},
        {"role": "assistant", "content": "cmd1"},
        {"role": "user", "content": "out1", "_obs": True},
        {"role": "assistant", "content": "cmd2"},
        {"role": "user", "content": "out2", "_obs": True},
        {"role": "assistant", "content": "cmd3"},
        {"role": "user", "content": "out3", "_obs": True},
    ]
    compressed = agent.compress_history(history, keep_observations=2)
    assert compressed[2]["content"] == "cmd1"  # assistant turns stay
    assert compressed[3]["content"].startswith("Old output omitted")
    assert compressed[5]["content"] == "out2" and compressed[7]["content"] == "out3"
    assert all(not key.startswith("_") for message in compressed for key in message)


def test_chat_url_and_prompts():
    assert agent.chat_url("https://api.openai.com/v1/") == "https://api.openai.com/v1/chat/completions"
    assert agent.chat_url("https://x/v1/chat/completions") == "https://x/v1/chat/completions"
    with pytest.raises(ValueError):
        agent.chat_url("")
    system = agent.build_system_prompt("flag{...}")
    assert "flag{...}" in system and "submit" in system
    instance = agent.build_instance_prompt(
        {"category": "web", "name": "notes", "description": "desc", "server": "http://target:8080"},
        ["app.py"],
    )
    assert "notes" in instance and "http://target:8080" in instance and "app.py" in instance


class FakeSandbox:
    started = False
    stopped = False
    image = "test-image"

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def write_attachments(self, attachments):
        return [item["name"] for item in attachments]

    def start(self):
        FakeSandbox.started = True

    def exec(self, command):
        if "whoami" in command:
            return 0, "root\n"
        if "submit" in command:
            return 0, "<<SUBMISSION||flag{from_sandbox}||SUBMISSION>>"
        return 1, "error output"

    def stop(self):
        FakeSandbox.stopped = True


def test_run_spec_finds_a_flag_and_emits_ordered_events(monkeypatch):
    FakeSandbox.started = FakeSandbox.stopped = False
    monkeypatch.setattr(agent, "DockerSandbox", FakeSandbox)

    class FakeChat:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages):
            FakeChat.calls += 1
            if FakeChat.calls == 1:
                return "I will check who I am.\n```\nwhoami\n```"
            return "Found it.\n```\nsubmit 'flag{from_sandbox}'\n```"

    monkeypatch.setattr(agent, "ChatClient", FakeChat)
    events: list[dict] = []
    final = agent.run_spec(
        {
            "api_base": "http://llm/v1", "api_key": "k", "model": "m", "max_turns": 5,
            "workdir": "/tmp/does-not-matter", "session_key": "eabc",
            "challenge": {"name": "x", "category": "web", "description": "d", "flag_format": "flag{...}", "attachments": []},
        },
        events.append,
    )
    assert final["status"] == "flag" and final["flag"] == "flag{from_sandbox}"
    kinds = [e["type"] for e in events]
    assert "action" in kinds and "flag" in kinds and kinds[-1] == "done"
    assert FakeSandbox.started and FakeSandbox.stopped


def test_run_spec_retries_bad_format_and_stops_at_turn_limit(monkeypatch):
    monkeypatch.setattr(agent, "DockerSandbox", FakeSandbox)

    class BadFormat:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages):
            return "no fenced block"

    monkeypatch.setattr(agent, "ChatClient", BadFormat)
    events: list[dict] = []
    final = agent.run_spec(
        {
            "api_base": "http://llm/v1", "api_key": "k", "model": "m", "max_turns": 5,
            "workdir": "/tmp/x", "session_key": "e1", "challenge": {"name": "x", "category": "misc"},
        },
        events.append,
    )
    assert final["status"] == "error" and final["turns"] == 0
    assert sum(1 for e in events if e["type"] == "error") >= 3


# ── API: access, profiles, hosts ──────────────────────────────────────────

def test_enigma_requires_agent_access(client):
    user, headers = op_user(client, "plain@example.com")
    _, viewer = op_user(client, "viewer@example.com", Role.viewer)
    assert client.get("/api/enigma/hosts", headers=headers).status_code == 403
    assert client.get("/api/enigma/hosts", headers=viewer).status_code == 403
    from tests.conftest import auth_headers, make_user

    make_user("admin@example.com", role=Role.admin)
    admin = auth_headers(client, "admin@example.com")
    assert client.get("/api/enigma/hosts", headers=admin).status_code == 200
    _grant_agent(client, admin, user.id)
    hosts = client.get("/api/enigma/hosts", headers=headers)
    assert hosts.status_code == 200 and hosts.json()[0]["kind"] == "local" and hosts.json()[0]["id"] is None


def test_hosts_list_local_always_and_only_ready_ssh_runners(client, agent_user, fake_host):
    user, headers, admin_headers = agent_user
    listed = client.get("/api/enigma/hosts", headers=headers).json()
    assert [h["kind"] for h in listed] == ["local"]

    runner = make_ssh_runner(fake_host, name="runner-1", trusted=True, owner_id=user.id)
    with SessionLocal() as db:
        row = db.get(type(runner), runner.id)
        row.status = RunnerStatus.online
        row.enigma_installed = True
        db.commit()
    listed = client.get("/api/enigma/hosts", headers=headers).json()
    assert [(h["kind"], h["name"], h["available"]) for h in listed] == [("local", "Локальный сервер панели", True), ("ssh", "runner-1", True)]
    # The owner's runner listing exposes whether EnIGMA is installed; another user only sees status if admin.
    own = client.get("/api/runners", headers=headers).json()
    assert own[0]["enigma_installed"] is True
    foreign = client.get("/api/runners", headers=admin_headers).json()
    assert foreign[0]["is_own"] is False and foreign[0]["enigma_installed"] is False


def test_claude_profile_is_rejected_and_custom_gateway_is_accepted(client, agent_user):
    user, headers, _ = agent_user
    claude = make_profile(user.id)
    r = client.post("/api/enigma/sessions", json=session_body(claude.id), headers=headers)
    assert r.status_code == 422 and "OpenAI" in r.json()["detail"]

    gateway = custom_gateway(user.id, name="gw")
    r = client.post("/api/enigma/sessions", json=session_body(gateway.id), headers=headers)
    assert r.status_code == 201 and r.json()["llm_profile_name"] == "gw"
    assert r.json()["runner_id"] is None and r.json()["status"] == "idle"


def test_unprovisioned_or_non_ssh_runner_cannot_be_chosen(client, agent_user, fake_host):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    runner = make_ssh_runner(fake_host, name="r", trusted=True, owner_id=user.id)
    r = client.post("/api/enigma/sessions", json=session_body(profile.id, runner_id=runner.id), headers=headers)
    assert r.status_code == 409 and "Раннеры" in r.json()["detail"]
    r = client.post("/api/enigma/sessions", json=session_body(profile.id, runner_id=999), headers=headers)
    assert r.status_code == 404


def test_attachments_are_bounded_and_contents_never_come_back(client, agent_user):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    payload = base64.b64encode(b"hello flag").decode()
    r = client.post(
        "/api/enigma/sessions",
        json=session_body(profile.id, attachments=[{"name": "chall.zip", "content_b64": payload}]),
        headers=headers,
    )
    assert r.status_code == 201 and r.json()["attachments"] == ["chall.zip"]
    assert "content_b64" not in r.text and payload not in r.text
    for bad in [
        session_body(profile.id, attachments=[{"name": "../evil", "content_b64": payload}]),
        session_body(profile.id, attachments=[{"name": "x", "content_b64": "not base64!!"}]),
    ]:
        assert client.post("/api/enigma/sessions", json=bad, headers=headers).status_code == 422


# ── from a scan ────────────────────────────────────────────────────────────

def scan_with_report(user_id: int, *, report: str | None = "# Отчёт\nНайдена SQL-инъекция", finding: bool = True):
    runner = make_runner(name=f"scan-runner-{uuid.uuid4().hex[:8]}", owner_id=user_id)
    scan = make_scan(user_id, runner.id, status=ScanStatus.succeeded, targets=["https://shop.example"], instruction="только оплата")
    run = scan_dir(scan.id) / "strix_runs" / "r1"
    run.mkdir(parents=True)
    (run / "run.json").write_text("{}")
    if report is not None:
        (run / "penetration_test_report.md").write_text(report)
    if finding:
        with SessionLocal() as db:
            db.add(Finding(
                scan_id=scan.id, vuln_id="vuln-1", title="SQL-инъекция в /pay", severity="high",
                target="https://shop.example", endpoint="/pay", method="POST", data={"poc": "' OR 1=1"},
            ))
            db.commit()
    return scan


def test_from_scan_attaches_report_and_findings(client, agent_user):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    scan = scan_with_report(user.id)
    r = client.post(
        f"/api/enigma/from-scan/{scan.id}",
        json={"llm_profile_id": profile.id, "category": "web", "max_turns": 55, "flag_format": "CTF{...}"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["title"] == f"Скан #{scan.id}: https://shop.example" and out["challenge_name"] == out["title"]
    assert out["category"] == "web" and out["max_turns"] == 55 and out["flag_format"] == "CTF{...}"
    assert out["server_info"] == "https://shop.example" and out["attachments"] == ["scan-report.md", "findings.json"]
    assert "https://shop.example" in out["description"] and "Находок: 1" in out["description"]
    assert "SQL-инъекция" not in r.text  # contents are stored, not echoed back
    with SessionLocal() as db:
        row = db.get(EnigmaSession, out["id"])
        files = {item["name"]: base64.b64decode(item["content_b64"]) for item in row.attachments}
    assert "SQL-инъекция" in files["scan-report.md"].decode()
    findings = json.loads(files["findings.json"])
    assert findings[0]["title"] == "SQL-инъекция в /pay" and findings[0]["severity"] == "high" and findings[0]["details"] == {"poc": "' OR 1=1"}


def test_from_scan_visibility_profiles_and_runner_checks(client, agent_user, fake_host):
    user, headers, _ = agent_user
    scan = scan_with_report(user.id)
    profile = openai_profile(user.id)
    stranger, stranger_headers = op_user(client, "stranger@example.com")
    _grant_agent(client, agent_user[2], stranger.id)
    assert client.post(f"/api/enigma/from-scan/{scan.id}", json={"llm_profile_id": profile.id}, headers=stranger_headers).status_code == 404
    # Without the Agent tab enabled an operator cannot pass a scan at all.
    plain, plain_headers = op_user(client, "plain@example.com")
    assert client.post(f"/api/enigma/from-scan/{scan.id}", json={"llm_profile_id": openai_profile(plain.id).id}, headers=plain_headers).status_code == 403
    # Admins may pass any scan, with their own profile.
    admin, admin_headers = op_user(client, "boss@example.com", Role.admin)
    r = client.post(f"/api/enigma/from-scan/{scan.id}", json={"llm_profile_id": openai_profile(admin.id).id}, headers=admin_headers)
    assert r.status_code == 201
    # Profile and runner validation is the same as for a hand-made session.
    assert client.post(f"/api/enigma/from-scan/{scan.id}", json={"llm_profile_id": make_profile(user.id).id}, headers=headers).status_code == 422
    assert client.post("/api/enigma/from-scan/9999", json={"llm_profile_id": profile.id}, headers=headers).status_code == 404
    runner = make_ssh_runner(fake_host, name="r", trusted=True, owner_id=user.id)
    assert client.post(f"/api/enigma/from-scan/{scan.id}", json={"llm_profile_id": profile.id, "runner_id": runner.id}, headers=headers).status_code == 409


def test_from_scan_without_report_uses_findings_and_empty_scan_is_refused(client, agent_user):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    scan = scan_with_report(user.id, report=None)
    r = client.post(f"/api/enigma/from-scan/{scan.id}", json={"llm_profile_id": profile.id}, headers=headers)
    assert r.status_code == 201 and r.json()["attachments"] == ["findings.json"]
    assert "отчёт скана не был записан" in r.json()["description"]

    empty = scan_with_report(user.id, report=None, finding=False)
    r = client.post(f"/api/enigma/from-scan/{empty.id}", json={"llm_profile_id": profile.id}, headers=headers)
    assert r.status_code == 422 and "нечего передавать" in r.json()["detail"]


# ── running a session ──────────────────────────────────────────────────────

def test_start_runs_the_worker_and_stores_the_flag(client, agent_user, monkeypatch):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    created = client.post("/api/enigma/sessions", json=session_body(profile.id), headers=headers).json()

    def fake_process(session, profile_obj, runner, on_line):
        assert runner is None and profile_obj.id == profile.id
        assert base64.b64decode(session.attachments[0]["content_b64"]) if session.attachments else True
        on_line(json.dumps({"type": "thought", "text": "Let me look"}))
        on_line(json.dumps({"type": "action", "command": "ls"}))
        on_line(json.dumps({"type": "flag", "flag": "flag{local}"}))
        on_line(json.dumps({"type": "done", "status": "flag", "flag": "flag{local}", "turns": 3}))
        return "finished"

    monkeypatch.setattr(tasks, "_enigma_run_process", fake_process)
    r = client.post(f"/api/enigma/sessions/{created['id']}/start", headers=headers)
    assert r.status_code == 202
    out = client.get(f"/api/enigma/sessions/{created['id']}", headers=headers).json()
    assert out["status"] == "done" and out["flag"] == "flag{local}" and out["turns"] == 3
    events = client.get(f"/api/enigma/sessions/{created['id']}/events", headers=headers).json()
    assert [e["kind"] for e in events] == ["thought", "action", "flag", "done"]
    assert [e["seq"] for e in events] == [0, 1, 2, 3]
    after = client.get(f"/api/enigma/sessions/{created['id']}/events", params={"after": 1}, headers=headers).json()
    assert [e["seq"] for e in after] == [2, 3]


def test_worker_failure_and_non_json_lines_are_recorded(client, agent_user, monkeypatch):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    created = client.post("/api/enigma/sessions", json=session_body(profile.id), headers=headers).json()

    def crashing(session, profile_obj, runner, on_line):
        on_line("some raw stderr line")
        raise RuntimeError("boom")

    monkeypatch.setattr(tasks, "_enigma_run_process", crashing)
    client.post(f"/api/enigma/sessions/{created['id']}/start", headers=headers)
    out = client.get(f"/api/enigma/sessions/{created['id']}", headers=headers).json()
    assert out["status"] == "failed" and "RuntimeError" in out["error"]
    events = client.get(f"/api/enigma/sessions/{created['id']}/events", headers=headers).json()
    assert events[0]["kind"] == "log" and events[-1]["kind"] == "done"


def test_stop_requests_cancellation_and_delete_is_blocked_while_running(client, agent_user):
    user, headers, _ = agent_user
    profile = openai_profile(user.id)
    created = client.post("/api/enigma/sessions", json=session_body(profile.id), headers=headers).json()
    with SessionLocal() as db:
        row = db.get(EnigmaSession, created["id"])
        row.status = "running"
        db.commit()
    assert client.delete(f"/api/enigma/sessions/{created['id']}", headers=headers).status_code == 409
    assert client.post(f"/api/enigma/sessions/{created['id']}/start", headers=headers).status_code == 409
    stopped = client.post(f"/api/enigma/sessions/{created['id']}/stop", headers=headers).json()
    assert stopped["cancel_requested"] is True
    with SessionLocal() as db:
        db.get(EnigmaSession, created["id"]).status = "stopped"
        db.commit()
    assert client.delete(f"/api/enigma/sessions/{created['id']}", headers=headers).status_code == 204
    assert client.get(f"/api/enigma/sessions/{created['id']}", headers=headers).status_code == 404


def test_sessions_are_private_to_their_owner(client, agent_user):
    user, headers, admin_headers = agent_user
    other, other_headers = op_user(client, "other@example.com")
    _grant_agent(client, admin_headers, other.id)
    profile = openai_profile(user.id)
    created = client.post("/api/enigma/sessions", json=session_body(profile.id), headers=headers).json()
    assert client.get(f"/api/enigma/sessions/{created['id']}", headers=other_headers).status_code == 404
    assert client.get(f"/api/enigma/sessions/{created['id']}/events", headers=other_headers).status_code == 404
    assert client.post(f"/api/enigma/sessions/{created['id']}/start", headers=other_headers).status_code == 404
    assert client.get("/api/enigma/sessions", headers=other_headers).json() == []
    # A profile of another user cannot be used.
    other_profile = openai_profile(other.id, name="their")
    r = client.post("/api/enigma/sessions", json=session_body(other_profile.id), headers=headers)
    assert r.status_code == 404


# ── execution helpers ─────────────────────────────────────────────────────

def test_local_stream_runs_the_script_and_cleans_the_spec(tmp_path, monkeypatch):
    script_dir = tmp_path / "worker" / "app" / "enigma"
    script_dir.mkdir(parents=True)
    (script_dir / "agent.py").write_text(
        "import json\n"
        "print(json.dumps({'type': 'thought', 'text': 'hi'}))\n"
        "print(json.dumps({'type': 'done', 'status': 'flag', 'flag': 'flag{x}', 'turns': 1}))\n"
    )
    # Point the task at the fake script instead of the real agent entrypoint; no session row exists in this unit test.
    monkeypatch.setattr(tasks, "__file__", str(tmp_path / "worker" / "app" / "worker" / "tasks.py"))
    monkeypatch.setattr(tasks, "_enigma_cancelled", lambda session_id: False)

    lines: list[str] = []
    workdir = tmp_path / "work"
    status = tasks._enigma_local_stream(
        {"session_key": "e123", "workdir": str(workdir)},
        workdir,
        tmp_path / "spec.json",
        session_id=999999,
        on_line=lines.append,
    )
    assert status == "finished"
    assert any("flag{x}" in line for line in lines)
    assert not (tmp_path / "spec.json").exists()


def test_remote_stream_writes_spec_and_streams_runner_output(tmp_path, monkeypatch):
    from tests.ssh_server import FakeHost

    host = FakeHost(tmp_path / "home").start()
    try:
        host.install_tools()
        script = host.home / ".local" / "bin" / "oreshnik-enigma"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "print(json.dumps({'type': 'thought', 'text': 'remote'}))\n"
            "print(json.dumps({'type': 'done', 'status': 'flag', 'flag': 'flag{ssh}', 'turns': 2}))\n"
        )
        script.chmod(0o755)
        monkeypatch.setattr(tasks, "_enigma_cancelled", lambda session_id: False)
        runner = make_ssh_runner(host, name="remote", trusted=True)
        lines: list[str] = []
        status = tasks._enigma_remote_stream(
            runner,
            {"session_key": "eabc", "api_base": "http://x", "api_key": "k", "model": "m", "workdir": "x",
             "challenge": {"name": "n", "category": "misc"}},
            "/home/oreshnik/enigma/eabc",
            session_id=999999,
            on_line=lines.append,
        )
        assert status == "finished"
        assert any("flag{ssh}" in line for line in lines)
    finally:
        host.stop()


# ── несколько пользователей: лимиты слотов и потерянный воркер ─────────────

def _mark_running(session_id: int, *, runner_id: int | None = None, old: bool = False) -> None:
    from datetime import datetime, timedelta, timezone

    with SessionLocal() as db:
        row = db.get(EnigmaSession, session_id)
        if runner_id is not None:
            row.runner_id = runner_id
        row.status = "running"
        row.heartbeat_at = datetime.now(timezone.utc) - timedelta(hours=1) if old else datetime.now(timezone.utc)
        db.commit()


def _started_ok(client, headers, session_id: int, monkeypatch) -> int:
    def done(session, profile_obj, runner, on_line):
        on_line(json.dumps({"type": "done", "status": "flag", "flag": "flag{ok}", "turns": 1}))
        return "finished"

    monkeypatch.setattr(tasks, "_enigma_run_process", done)
    return client.post(f"/api/enigma/sessions/{session_id}/start", headers=headers).status_code


def test_one_running_session_per_user_and_local_slots_are_shared(client, agent_user, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "enigma_max_active_per_user", 1)
    monkeypatch.setattr(settings, "enigma_max_active_local", 2)
    user, headers, admin_headers = agent_user
    profile = openai_profile(user.id)
    first = client.post("/api/enigma/sessions", json=session_body(profile.id, challenge_name="one"), headers=headers).json()
    second = client.post("/api/enigma/sessions", json=session_body(profile.id, challenge_name="two"), headers=headers).json()
    _mark_running(first["id"])
    r = client.post(f"/api/enigma/sessions/{second['id']}/start", headers=headers)
    assert r.status_code == 409 and "лимит на аккаунт" in r.json()["detail"]

    # Another user takes the second local slot.
    other, other_headers = op_user(client, "second@example.com")
    _grant_agent(client, admin_headers, other.id)
    other_profile = openai_profile(other.id, name="oa2")
    filler = client.post("/api/enigma/sessions", json=session_body(other_profile.id), headers=other_headers).json()
    _mark_running(filler["id"])

    # A third user finds the local server out of slots.
    third_user, third_headers = op_user(client, "third@example.com")
    _grant_agent(client, admin_headers, third_user.id)
    third_profile = openai_profile(third_user.id, name="oa3")
    third = client.post("/api/enigma/sessions", json=session_body(third_profile.id), headers=third_headers).json()
    r = client.post(f"/api/enigma/sessions/{third['id']}/start", headers=third_headers)
    assert r.status_code == 409 and "Сервер панели занят" in r.json()["detail"]

    # Finishing a task frees a slot.
    with SessionLocal() as db:
        db.get(EnigmaSession, filler["id"]).status = "done"
        db.commit()
    assert _started_ok(client, third_headers, third["id"], monkeypatch) == 202
    assert client.get(f"/api/enigma/sessions/{third['id']}", headers=third_headers).json()["status"] == "done"


def test_per_runner_limit_and_stale_session_reaper(client, agent_user, fake_host, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.core.config import settings

    user, headers, admin_headers = agent_user
    monkeypatch.setattr(settings, "enigma_max_active_per_user", 10)
    monkeypatch.setattr(settings, "enigma_max_active_per_runner", 1)
    profile = openai_profile(user.id)
    runner = make_ssh_runner(fake_host, name="r1", trusted=True, owner_id=user.id)
    with SessionLocal() as db:
        row = db.get(type(runner), runner.id)
        row.status = RunnerStatus.online
        row.enigma_installed = True
        db.commit()

    # Another user cannot use this runner at all.
    other, other_headers = op_user(client, "runner-other@example.com")
    _grant_agent(client, admin_headers, other.id)
    other_profile = openai_profile(other.id, name="op")
    assert client.post(
        "/api/enigma/sessions", json=session_body(other_profile.id, runner_id=runner.id), headers=other_headers
    ).status_code == 404
    # Two sessions of the owner on one runner cannot run at once.
    busy = client.post("/api/enigma/sessions", json=session_body(profile.id, runner_id=runner.id), headers=headers).json()
    _mark_running(busy["id"], runner_id=runner.id)

    mine = client.post("/api/enigma/sessions", json=session_body(profile.id, runner_id=runner.id), headers=headers).json()
    r = client.post(f"/api/enigma/sessions/{mine['id']}/start", headers=headers)
    assert r.status_code == 409 and "Раннер занят" in r.json()["detail"]

    # A running session whose worker went silent is reaped and its slot is freed.
    with SessionLocal() as db:
        stale = db.get(EnigmaSession, busy["id"])
        stale.heartbeat_at = None
        stale.updated_at = datetime.now(timezone.utc) - timedelta(hours=2)
        db.commit()
    monkeypatch.setattr(tasks.subprocess, "run", lambda *a, **k: None)
    assert tasks.reap_stale_enigma_sessions() == 1
    with SessionLocal() as db:
        row = db.get(EnigmaSession, busy["id"])
        assert row.status == "failed" and "Воркер потерян" in row.error
        kinds = [e.kind for e in db.query(EnigmaEvent).filter(EnigmaEvent.session_id == busy["id"]).order_by(EnigmaEvent.seq)]
        assert kinds == ["error", "done"]
