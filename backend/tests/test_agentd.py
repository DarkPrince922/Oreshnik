"""agentd on its own, against a stand-in for `codex app-server` (tests/fake_appserver.py) that speaks the protocol the way the real Codex 0.169
did in the recorded exchanges. Served by a real uvicorn, because what matters happens *during* a turn (live text, questions, steering, stopping)."""

import importlib.util
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

AGENTD_DIR = Path(__file__).resolve().parents[2] / "agentd"
FAKE = Path(__file__).parent / "fake_appserver.py"
TOKEN = "agent-test-token"
KEY = "secret-key-123456"


def load_agentd():
    if str(AGENTD_DIR) not in sys.path:
        sys.path.insert(0, str(AGENTD_DIR))
    spec = importlib.util.spec_from_file_location("agentd_main", AGENTD_DIR / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Live:
    """A running agentd and the calls a test makes to it."""

    def __init__(self, module, port: int):
        self.module, self.port = module, port
        self.url = f"http://127.0.0.1:{port}"
        self.headers = {"Authorization": f"Bearer {TOKEN}"}

    def call(self, method: str, path: str, **kw) -> httpx.Response:
        return httpx.request(method, self.url + path, headers=self.headers, timeout=60, **kw)

    def body(self, prompt: str = "hello", **over) -> dict:
        body = {"session_key": "k1", "action": "message", "prompt": prompt, "model": "m", "base_url": "http://x/v1", "api_key": KEY, "timeout_seconds": 30}
        body.update(over)
        return body

    def turn(self, prompt: str = "hello", **over) -> list[dict]:
        """Run a turn to its end and return its events."""
        events: list[dict] = []
        with httpx.stream("POST", self.url + "/turn", json=self.body(prompt, **over), headers=self.headers, timeout=60) as response:
            assert response.status_code == 200, response.read()
            for line in response.iter_lines():
                if line.strip():
                    events.append(json.loads(line))
        return events

    def start(self, prompt: str, **over) -> "Running":
        return Running(self, self.body(prompt, **over))

    def report(self, **over) -> dict:
        events = self.turn("report", **over)
        text = next(e["item"]["text"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "agent_message")
        return json.loads(text)


class Running:
    """A turn in a background thread, so the test can answer, steer or stop it while it runs."""

    def __init__(self, live: Live, body: dict):
        self.events: list[dict] = []
        self.status: int | None = None
        self.done = threading.Event()
        self._response = None
        self._thread = threading.Thread(target=self._run, args=(live, body), daemon=True)
        self._thread.start()

    def _run(self, live: Live, body: dict) -> None:
        try:
            with httpx.stream("POST", live.url + "/turn", json=body, headers=live.headers, timeout=60) as response:
                self._response = response
                self.status = response.status_code
                if response.status_code == 200:
                    for line in response.iter_lines():
                        if line.strip():
                            self.events.append(json.loads(line))
        except httpx.HTTPError:
            pass
        finally:
            self.done.set()

    def wait_for(self, predicate, timeout: float = 15.0):
        end = time.time() + timeout
        while time.time() < end:
            for event in list(self.events):
                if predicate(event):
                    return event
            time.sleep(0.02)
        raise AssertionError(f"event never came; got {[e['type'] for e in self.events]}")

    def finish(self, timeout: float = 20.0) -> list[dict]:
        assert self.done.wait(timeout), "the turn did not end"
        return self.events

    def hang_up(self) -> None:
        if self._response is not None:
            self._response.close()
        self.done.wait(5)


@pytest.fixture
def agentd(monkeypatch, tmp_path):
    module = load_agentd()
    FAKE.chmod(0o755)
    monkeypatch.setattr(module, "CODEX_BIN", str(FAKE))
    monkeypatch.setattr(module, "DATA_DIR", tmp_path / "agent-data")
    monkeypatch.setattr(module, "TOKEN", TOKEN)
    monkeypatch.setattr(module, "PING_SECONDS", 0.3)
    monkeypatch.setattr(module, "LIVE_SECONDS", 0.02)
    monkeypatch.setattr(module, "INTERRUPT_WAIT", 3.0)
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(module, "PORT", port)
    server = uvicorn.Server(uvicorn.Config(module.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield Live(module, port)
    server.should_exit = True
    thread.join(15)


def kinds(events: list[dict]) -> list[str]:
    return [e["type"] for e in events]


# ── auth and input checking ───────────────────────────────────────────────────────

def test_every_call_needs_the_token(agentd):
    for method, path, body in (("POST", "/turn", agentd.body()), ("POST", "/stop", {"session_key": "k"}), ("POST", "/steer", {"session_key": "k", "text": "x"}),
                               ("POST", "/approve", {"session_key": "k", "request_id": "1", "decision": "accept"}),
                               ("POST", "/sessions/k/fork", {"new_key": "k2"}), ("DELETE", "/sessions/k", None), ("GET", "/sessions/k/fs", None),
                               ("GET", "/sessions/k/file?path=a", None), ("PUT", "/sessions/k/file?path=a", None), ("GET", "/sessions/k/archive", None),
                               ("POST", "/sessions/k/clone", {"url": "https://h/o/r"})):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            r = httpx.request(method, agentd.url + path, json=body, headers=headers, timeout=20)
            assert r.status_code == 401, (method, path)


def test_an_unset_token_refuses_everything(agentd, monkeypatch):
    monkeypatch.setattr(agentd.module, "TOKEN", "")
    r = httpx.post(agentd.url + "/turn", json=agentd.body(), headers={"Authorization": "Bearer anything"}, timeout=20)
    assert r.status_code == 401


@pytest.mark.parametrize("over", [
    {"session_key": "../etc"}, {"session_key": "a/b"}, {"thread_id": "x; rm -rf /"}, {"model": "a b"}, {"model": "--oss"}, {"effort": "extreme"},
    {"prompt": "   "}, {"action": "shell", "prompt": ""}, {"action": "revert"}, {"action": "revert", "revert_before": "a b"},
    {"action": "review", "review_target": {"type": "baseBranch", "branch": "--evil"}}, {"action": "review", "review_target": {"type": "commit", "sha": "zz"}},
    {"action": "review", "review_target": {"type": "other"}}, {"action": "nope"},
])
def test_unsafe_or_incomplete_input_is_refused(agentd, over):
    r = agentd.call("POST", "/turn", json=agentd.body(**over))
    assert r.status_code in (404, 422), (over, r.text)


# ── a turn ────────────────────────────────────────────────────────────────────────

def test_a_turn_streams_the_answer_as_it_is_written_and_then_the_finished_item(agentd):
    events = agentd.turn("hello")
    assert kinds(events)[:3] == ["thread.started", "thread.instructions", "turn.started"] and kinds(events)[-2:] == ["turn.completed", "agentd.exit"]
    lives = [e["item"]["text"] for e in events if e["type"] == "live" and e["item"]["type"] == "agent_message"]
    assert lives and all(a in b for a, b in zip(lives, lives[1:]))  # a snapshot only ever grows
    final = [e for e in events if e["type"] == "item.completed" and e["item"]["type"] == "agent_message"]
    assert [f["item"]["text"] for f in final] == ["Привет! Это ответ."]
    done = next(e for e in events if e["type"] == "turn.completed")
    assert done["status"] == "completed" and done["usage"]["input_tokens"] > 0 and done["usage"]["output_tokens"] > 0
    assert events[-1] == {"type": "agentd.exit", "code": 0, "timed_out": False, "lingered": False, "stderr": ""}


def test_the_users_own_message_is_not_echoed_back(agentd):
    events = agentd.turn("hello")
    assert not any(e["type"] == "item.completed" and e["item"].get("type") == "user_message" for e in events)


def test_what_codex_is_started_and_told(agentd):
    report = agentd.report(instructions="Всегда кратко.", effort="low")
    argv = report["argv"]
    assert argv[0] == "app-server" and 'model="m"' in argv and 'model_provider="oreshnik"' in argv
    assert any(a.startswith("model_providers.oreshnik=") and 'base_url = "http://x/v1"' in a and 'wire_api = "responses"' in a for a in argv)
    assert argv[-2:] == ["--disable", "goals"] and argv.count("--disable") == 1 and 'web_search="disabled"' not in argv  # the full tool set, but no self-set goals
    assert report["key_env"] == KEY and report["leaked"] == []
    assert Path(report["codex_home"]).is_dir() and report["cwd"].endswith("/work") and (Path(report["cwd"]) / ".git").is_dir()
    seen = report["seen"]
    assert seen["sandbox"] == "danger-full-access" and seen["approvalPolicy"] == "never" and seen["developerInstructions"] == "Всегда кратко."
    assert seen["model"] == "m" and seen["effort"] == "low" and seen["method"] == "thread/start"


def test_a_gateway_gets_function_tools_only(agentd):
    argv = agentd.report(function_tools_only=True)["argv"]
    run = ["-c", 'web_search="disabled"', "--disable", "multi_agent", "--disable", "image_generation", "--disable", "goals"]
    assert any(argv[i:i + len(run)] == run for i in range(len(argv)))


def test_self_installed_tools_land_in_the_sessions_own_folder_and_are_on_the_path(agentd):
    """Layer 2 (agentd/main.py spawn_env): pip --user, npm -g and micromamba must all write under the session's own writable
    home, never a system path the sandboxed, non-root agent container cannot write to — and that home's bin directories must
    be on PATH so a self-installed tool is runnable by bare name, not just by pip/npm/micromamba's own invocation."""
    report = agentd.report()
    home = report["cwd"].removesuffix("/work")  # cwd is "<home>/work"; HOME and CODEX_HOME sit next to it
    assert report["mamba_root"] == f"{home}/.micromamba" and report["npm_prefix"] == f"{home}/.npm-global"
    path_entries = report["path"].split(":")
    assert f"{home}/.local/bin" in path_entries  # `pip install --user`
    assert f"{home}/.npm-global/bin" in path_entries  # `npm install -g` with NPM_CONFIG_PREFIX
    assert f"{home}/.micromamba/envs/tools/bin" in path_entries  # `micromamba create -n tools ...`
    assert "/opt/agent-tools/bin" in path_entries  # the baked-in venv for pip-only CLIs such as sqlmap


@pytest.mark.parametrize("gateway,choice,off", [(True, "auto", True), (True, "on", False), (True, "off", True), (False, "auto", False), (False, "off", True), (False, "on", False)])
def test_web_search_follows_the_sessions_choice(agentd, gateway, choice, off):
    argv = agentd.report(function_tools_only=gateway, web_search=choice)["argv"]
    assert ('web_search="disabled"' in argv) is off


def test_changing_web_search_restarts_the_process_on_the_same_thread(agentd):
    first = agentd.report(web_search="on")
    second = agentd.report(web_search="off")
    assert first["pid"] != second["pid"] and second["seen"]["method"] == "thread/resume"


def test_the_toml_in_the_command_line_cannot_be_broken_out_of(agentd):
    argv = agentd.report(base_url='http://x/v1"\nwire_api = "evil')["argv"]
    provider = next(a for a in argv if a.startswith("model_providers.oreshnik="))
    assert "\n" not in provider and '\\"' in provider


def test_the_same_process_serves_the_next_message_and_the_thread_goes_on(agentd):
    first = agentd.report()
    second = agentd.report()
    assert first["pid"] == second["pid"]
    assert first["seen"]["method"] == "thread/start"
    threads = {e["thread_id"] for e in agentd.turn("hello") if e["type"] == "thread.started"}
    assert len(threads) == 1


def instructions_events(events: list[dict]) -> list:
    return [e["instructions"] for e in events if e["type"] == "thread.instructions"]


def test_a_new_thread_starts_with_the_instructions_and_the_panel_is_told(agentd):
    events = agentd.turn("report", instructions="одно", applied_instructions=None)
    assert instructions_events(events) == ["одно"]
    seen = json.loads(next(e["item"]["text"] for e in events if e["type"] == "item.completed"))["seen"]
    assert seen["developerInstructions"] == "одно" and seen["lastPrompt"] == "report"  # given at the start, not repeated in the message


def test_unchanged_instructions_are_not_repeated(agentd):
    agentd.turn("hello", instructions="одно")
    events = agentd.turn("report", instructions="одно", applied_instructions="одно")
    assert instructions_events(events) == []
    assert json.loads(next(e["item"]["text"] for e in events if e["type"] == "item.completed"))["seen"]["lastPrompt"] == "report"


def test_changed_instructions_are_handed_over_in_the_next_message_without_a_restart(agentd):
    """Checked with the real Codex: on a thread that exists it ignores new developer instructions, so the change travels in the message."""
    first = agentd.report(instructions="одно")
    events = agentd.turn("report", instructions="другое", applied_instructions="одно")
    info = json.loads(next(e["item"]["text"] for e in events if e["type"] == "item.completed"))
    prompt = info["seen"]["lastPrompt"]
    assert "ТОЛЬКО эти (прежние отменены)" in prompt and "другое" in prompt and prompt.endswith("\n\nreport")
    assert instructions_events(events) == ["другое"] and info["pid"] == first["pid"]  # the same process: nothing restarted


def test_cleared_instructions_are_cancelled_in_the_next_message(agentd):
    agentd.turn("hello", instructions="одно")
    events = agentd.turn("report", instructions="", applied_instructions="одно")
    prompt = json.loads(next(e["item"]["text"] for e in events if e["type"] == "item.completed"))["seen"]["lastPrompt"]
    assert "прежние свои инструкции больше не действуют" in prompt and instructions_events(events) == [None]


def test_only_a_message_carries_the_change(agentd):
    agentd.turn("hello", instructions="одно")
    assert instructions_events(agentd.turn(action="shell", prompt="ls", instructions="другое", applied_instructions="одно")) == []
    assert instructions_events(agentd.turn("hello", instructions="другое", applied_instructions="одно")) == ["другое"]  # it waited for a message


def test_a_process_restart_does_not_resend_instructions_the_thread_already_has(agentd):
    agentd.turn("hello", instructions="одно")
    events = agentd.turn("report", instructions="одно", applied_instructions="одно", normalize_responses=True)  # a different endpoint setup restarts the process
    info = json.loads(next(e["item"]["text"] for e in events if e["type"] == "item.completed"))
    assert info["seen"]["method"] == "thread/resume" and info["seen"]["lastPrompt"] == "report" and instructions_events(events) == []


def test_a_lost_thread_is_replaced_instead_of_refusing_to_answer(agentd):
    events = agentd.turn("report", thread_id="gone-forever", instructions="нужное", applied_instructions="нужное")
    info = json.loads(next(e["item"]["text"] for e in events if e["type"] == "item.completed"))
    assert info["seen"]["method"] == "thread/start" and info["seen"]["developerInstructions"] == "нужное"
    assert instructions_events(events) == ["нужное"]  # a new thread: the instructions go in at its start, and the panel is told


def test_the_effort_and_the_approval_mode_change_between_messages_without_a_restart(agentd):
    first = agentd.report(effort="low", approval_mode="auto")
    second = agentd.report(effort="high", approval_mode="ask")
    assert first["pid"] == second["pid"] and second["seen"]["effort"] == "high" and second["seen"]["approvalPolicy"] == "untrusted"


def test_a_second_turn_while_one_runs_is_refused(agentd):
    running = agentd.start("slow")
    running.wait_for(lambda e: e["type"] == "turn.started")
    assert agentd.call("POST", "/turn", json=agentd.body("again")).status_code == 409
    agentd.call("POST", "/stop", json={"session_key": "k1"})
    running.finish()


def test_sessions_are_separate_processes_with_their_own_folders(agentd):
    a = agentd.report(session_key="sa")
    b = agentd.report(session_key="sb")
    assert a["pid"] != b["pid"] and a["cwd"] != b["cwd"]


def test_too_many_active_sessions_are_refused_with_a_reason(agentd, monkeypatch):
    monkeypatch.setattr(agentd.module, "MAX_PROCESSES", 1)
    first = agentd.start("slow", session_key="sa")
    first.wait_for(lambda e: e["type"] == "turn.started")
    r = agentd.call("POST", "/turn", json=agentd.body("hi", session_key="sb"))
    assert r.status_code == 503 and "не больше 1" in r.json()["detail"]
    agentd.call("POST", "/stop", json={"session_key": "sa"})
    first.finish()
    assert agentd.call("POST", "/turn", json=agentd.body("hi", session_key="sb")).status_code == 200  # the idle one made room


def test_an_idle_session_gives_up_its_process_and_resumes_later(agentd, monkeypatch):
    monkeypatch.setattr(agentd.module, "IDLE_SECONDS", 0.2)
    first = agentd.report()
    deadline = time.time() + 40
    while time.time() < deadline and agentd.call("GET", "/health").json()["sessions"] != 0:
        time.sleep(1)
    assert agentd.call("GET", "/health").json()["sessions"] == 0
    second = agentd.report()
    assert second["pid"] != first["pid"] and second["seen"]["method"] == "thread/resume"


# ── what is shown and kept ─────────────────────────────────────────────────────────

def test_a_command_is_shown_as_the_user_would_type_it_with_its_output(agentd):
    events = agentd.turn("run a command")
    done = next(e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "command_execution")
    assert done["command"] == "echo hi-from-agent" and done["aggregated_output"] == "hi-from-agent\n" and done["exit_code"] == 0 and done["status"] == "completed"


def test_a_file_change_comes_with_its_diff_and_the_turns_diff(agentd):
    events = agentd.turn("patch this")
    change = next(e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "file_change")
    assert change["changes"] == [{"path": "hello.txt", "kind": "add", "diff": "hi\nthere\n"}] and change["status"] == "completed"
    assert any(e["type"] == "turn.diff" and "+++ b/hello.txt" in e["diff"] for e in events)
    assert (Path(agentd.module.DATA_DIR) / "k1" / "work" / "hello.txt").read_text() == "hi\nthere\n"


def test_a_plan_is_shown_live_and_kept_at_the_end(agentd):
    events = agentd.turn("plan")
    plan = next(e for e in events if e["type"] == "turn.plan")
    assert [(s["text"], s["completed"], s["in_progress"]) for s in plan["steps"]] == [("Прочитать код", True, False), ("Написать тест", False, True), ("Починить", False, False)]
    assert any(e["type"] == "live.plan" for e in events)


def test_a_failed_turn_says_why(agentd):
    done = next(e for e in agentd.turn("fail") if e["type"] == "turn.completed")
    assert done["status"] == "failed" and done["error"] == "model exploded"


def test_a_crashing_process_is_reported_and_the_next_message_starts_a_new_one(agentd):
    events = agentd.turn("crash")
    assert any(e["type"] == "agentd.error" for e in events) and events[-1]["type"] == "agentd.exit"
    assert agentd.report()["seen"]["method"] == "thread/resume"


# ── the user's side: questions, steering, stopping ───────────────────────────────────

def test_approving_a_command_lets_it_run(agentd):
    running = agentd.start("run a command", approval_mode="ask")
    asked = running.wait_for(lambda e: e["type"] == "approval.requested")
    assert asked["approval"]["kind"] == "command" and asked["approval"]["command"] == "echo hi-from-agent"
    assert not any(e["type"] == "item.completed" and e["item"]["type"] == "command_execution" for e in running.events)  # held until answered
    assert agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "accept"}).status_code == 200
    events = running.finish()
    assert any(e["type"] == "approval.resolved" and e["request_id"] == asked["request_id"] for e in events)
    assert next(e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "command_execution")["status"] == "completed"


def test_declining_a_command_stops_it_from_running(agentd):
    running = agentd.start("run a command", approval_mode="ask")
    asked = running.wait_for(lambda e: e["type"] == "approval.requested")
    agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "decline"})
    done = next(e["item"] for e in running.finish() if e["type"] == "item.completed" and e["item"]["type"] == "command_execution")
    assert done["status"] == "declined" and not done["aggregated_output"]


def test_a_file_change_waits_for_the_users_word_too(agentd):
    running = agentd.start("patch this", approval_mode="ask")
    asked = running.wait_for(lambda e: e["type"] == "approval.requested")
    assert asked["approval"]["kind"] == "file"
    assert not (Path(agentd.module.DATA_DIR) / "k1" / "work" / "hello.txt").exists()
    agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "accept_session"})
    running.finish()
    assert (Path(agentd.module.DATA_DIR) / "k1" / "work" / "hello.txt").exists()


def test_no_questions_are_asked_when_the_mode_is_auto(agentd):
    assert not any(e["type"] == "approval.requested" for e in agentd.turn("run a command"))


def test_the_agent_can_ask_the_user_a_question_and_gets_the_answer(agentd):
    running = agentd.start("ask me")
    asked = running.wait_for(lambda e: e["type"] == "approval.requested")
    question = asked["approval"]["questions"][0]
    assert asked["approval"]["kind"] == "input" and question["id"] == "color" and [o["label"] for o in question["options"]] == ["красный", "синий"]
    agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "answer", "answers": {"color": "синий"}})
    text = next(e["item"]["text"] for e in running.finish() if e["type"] == "item.completed" and e["item"]["type"] == "agent_message")
    assert text == "выбрано: синий"


def test_a_bad_or_late_answer_is_refused(agentd):
    assert agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": "1", "decision": "accept"}).status_code == 404
    running = agentd.start("run a command", approval_mode="ask")
    asked = running.wait_for(lambda e: e["type"] == "approval.requested")
    wrong = agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "answer", "answers": {"a": "b"}})
    assert wrong.status_code == 422  # a command cannot be "answered"
    agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "accept"})
    running.finish()
    assert agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "accept"}).status_code == 404


def test_an_unanswered_question_is_declined_after_a_while(agentd, monkeypatch):
    monkeypatch.setattr(agentd.module, "APPROVAL_TIMEOUT", 0.5)
    events = agentd.turn("run a command", approval_mode="ask")
    done = next(e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "command_execution")
    assert done["status"] == "declined"


def test_an_instruction_added_to_a_running_turn_is_taken_into_account(agentd):
    running = agentd.start("slow")
    running.wait_for(lambda e: e["type"] == "turn.started")
    assert agentd.call("POST", "/steer", json={"session_key": "k1", "text": "и ещё ура"}).status_code == 200
    text = next(e["item"]["text"] for e in running.finish() if e["type"] == "item.completed" and e["item"]["type"] == "agent_message")
    assert text.endswith("(учёл: и ещё ура)")


def test_steering_needs_a_running_turn(agentd):
    assert agentd.call("POST", "/steer", json={"session_key": "k1", "text": "x"}).status_code == 409
    agentd.turn("hello")
    assert agentd.call("POST", "/steer", json={"session_key": "k1", "text": "x"}).status_code == 409


def test_stop_interrupts_the_turn_and_the_session_goes_on(agentd):
    running = agentd.start("slow")
    running.wait_for(lambda e: e["type"] == "turn.started")
    assert agentd.call("POST", "/stop", json={"session_key": "k1"}).json() == {"stopped": True}
    events = running.finish()
    assert next(e for e in events if e["type"] == "turn.completed")["status"] == "interrupted" and events[-1]["code"] == 0
    assert agentd.report()["pid"]  # the same session answers the next message


def test_stopping_an_idle_session_is_harmless(agentd):
    assert agentd.call("POST", "/stop", json={"session_key": "nothing"}).json() == {"stopped": False}


def test_a_turn_nobody_reads_any_more_is_interrupted(agentd):
    running = agentd.start("slow")
    running.wait_for(lambda e: e["type"] == "turn.started")
    running.hang_up()
    deadline = time.time() + 15
    while time.time() < deadline and agentd.call("POST", "/turn", json=agentd.body("again")).status_code == 409:
        time.sleep(0.3)
    assert agentd.report()["pid"]  # the session is free again, not stuck "running"


def test_a_turn_that_runs_too_long_is_interrupted_and_flagged(agentd):
    events = agentd.turn("slower", timeout_seconds=10)
    assert events[-1]["type"] == "agentd.exit" and events[-1]["timed_out"] is True
    assert next(e for e in events if e["type"] == "turn.completed")["status"] == "interrupted"


def test_a_turn_waiting_for_an_answer_keeps_pinging(agentd):
    running = agentd.start("ask me")
    running.wait_for(lambda e: e["type"] == "approval.requested")
    first = sum(1 for e in running.events if e["type"] == "agentd.ping")
    time.sleep(1.0)
    assert sum(1 for e in running.events if e["type"] == "agentd.ping") > first
    asked = next(e for e in running.events if e["type"] == "approval.requested")
    agentd.call("POST", "/approve", json={"session_key": "k1", "request_id": asked["request_id"], "decision": "cancel"})
    running.finish()


# ── other actions ───────────────────────────────────────────────────────────────

def test_compacting_the_conversation(agentd):
    agentd.turn("hello")
    events = agentd.turn(action="compact", prompt="")
    assert any(e["type"] == "item.completed" and e["item"]["type"] == "context_compaction" for e in events) and kinds(events)[-2] == "turn.completed"


def test_a_command_the_user_runs_themselves(agentd):
    events = agentd.turn(action="shell", prompt="ls -la")
    item = next(e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "command_execution")
    assert item["source"] == "userShell" and item["aggregated_output"] == "ran: ls -la\n"


def test_a_review_of_the_changes(agentd):
    events = agentd.turn(action="review", prompt="", review_target={"type": "uncommittedChanges"})
    reviews = [e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "review_mode"]
    assert [r["entered"] for r in reviews] == [True, False]
    assert any(e["type"] == "item.completed" and e["item"].get("text") == "Замечаний нет." for e in events)


def test_a_review_target_is_passed_on_in_the_form_codex_wants(agentd):
    events = agentd.turn(action="review", prompt="", review_target={"type": "baseBranch", "branch": "main", "extra": "dropped"})
    entered = next(e["item"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "review_mode" and e["item"]["entered"])
    assert json.loads(entered["review"]) == {"type": "baseBranch", "branch": "main"}


def test_undoing_the_last_turn(agentd):
    events = agentd.turn(action="revert", prompt="", revert_before="turn-1")
    assert kinds(events) == ["thread.started", "thread.instructions", "thread.reverted", "agentd.exit"]  # no turn to wait for: it is over at once


# ── forking, files ─────────────────────────────────────────────────────────────────

def test_a_fork_has_the_files_and_resumes_the_same_conversation(agentd):
    thread = next(e["thread_id"] for e in agentd.turn("patch this") if e["type"] == "thread.started")
    r = agentd.call("POST", "/sessions/k1/fork", json={"new_key": "k2"})
    assert r.status_code == 200 and r.json() == {"thread_id": thread}
    assert (Path(agentd.module.DATA_DIR) / "k2" / "work" / "hello.txt").read_text() == "hi\nthere\n"
    report = agentd.report(session_key="k2", thread_id=thread)
    assert report["seen"]["method"] == "thread/resume" and report["cwd"].endswith("k2/work")
    assert agentd.call("POST", "/sessions/k1/fork", json={"new_key": "k2"}).status_code == 409  # the copy exists already
    assert agentd.call("POST", "/sessions/nothing/fork", json={"new_key": "k3"}).status_code == 404


def test_a_session_cannot_be_forked_or_deleted_while_it_runs(agentd):
    running = agentd.start("slow")
    running.wait_for(lambda e: e["type"] == "turn.started")
    assert agentd.call("POST", "/sessions/k1/fork", json={"new_key": "k2"}).status_code == 409
    assert agentd.call("DELETE", "/sessions/k1").status_code == 409
    agentd.call("POST", "/stop", json={"session_key": "k1"})
    running.finish()


def test_deleting_a_session_ends_its_process_and_removes_its_files(agentd):
    agentd.turn("patch this")
    assert (Path(agentd.module.DATA_DIR) / "k1").is_dir()
    assert agentd.call("DELETE", "/sessions/k1").json() == {"deleted": True}
    assert not (Path(agentd.module.DATA_DIR) / "k1").exists() and agentd.call("GET", "/health").json()["sessions"] == 0


def test_files_can_be_uploaded_listed_read_and_downloaded(agentd):
    assert agentd.call("PUT", "/sessions/k1/file", params={"path": "docs/a.txt"}, content=b"hello\nworld").json() == {"path": "docs/a.txt", "size": 11}
    listing = agentd.call("GET", "/sessions/k1/fs").json()
    assert [e["name"] for e in listing["entries"]] == ["docs"] and listing["entries"][0]["dir"] is True
    inner = agentd.call("GET", "/sessions/k1/fs", params={"path": "docs"}).json()
    assert inner["path"] == "docs" and inner["entries"][0]["name"] == "a.txt" and inner["entries"][0]["size"] == 11
    assert agentd.call("GET", "/sessions/k1/file", params={"path": "docs/a.txt"}).json() == {"binary": False, "size": 11, "text": "hello\nworld", "truncated": False}
    download = agentd.call("GET", "/sessions/k1/file", params={"path": "docs/a.txt", "download": "true"})
    assert download.content == b"hello\nworld" and "a.txt" in download.headers["content-disposition"] and download.headers["x-content-type-options"] == "nosniff"


def test_a_binary_file_is_described_not_sent(agentd):
    agentd.call("PUT", "/sessions/k1/file", params={"path": "b.bin"}, content=b"\x00\x01\x02" * 100)
    assert agentd.call("GET", "/sessions/k1/file", params={"path": "b.bin"}).json() == {"binary": True, "size": 300, "text": None, "truncated": False}


def test_nothing_outside_the_working_directory_can_be_reached(agentd):
    agentd.turn("hello")
    work = Path(agentd.module.DATA_DIR) / "k1" / "work"
    secret = Path(agentd.module.DATA_DIR) / "outside.txt"
    secret.write_text("secret")
    (work / "link").symlink_to(secret)        # the agent can make links; they must lead nowhere
    (work / "dirlink").symlink_to(secret.parent)
    for call in (lambda p: agentd.call("GET", "/sessions/k1/file", params={"path": p}), lambda p: agentd.call("GET", "/sessions/k1/fs", params={"path": p}),
                 lambda p: agentd.call("PUT", "/sessions/k1/file", params={"path": p}, content=b"x"), lambda p: agentd.call("GET", "/sessions/k1/file", params={"path": p, "download": "true"})):
        for path in ("../outside.txt", "..", "a/../../outside.txt", "/etc/passwd", "link", "dirlink/outside.txt", "dirlink"):
            assert call(path).status_code in (400, 404), path
    assert secret.read_text() == "secret"


def test_an_upload_over_the_limit_leaves_nothing_behind(agentd, monkeypatch):
    import fsops

    monkeypatch.setattr(fsops, "MAX_UPLOAD_BYTES", 1000)
    r = agentd.call("PUT", "/sessions/k1/file", params={"path": "big.bin"}, content=b"x" * 5000)
    assert r.status_code == 413
    assert agentd.call("GET", "/sessions/k1/fs").json()["entries"] == []  # not even a half-written temp file


def test_the_whole_folder_can_be_downloaded_as_a_zip_without_git_internals(agentd):
    import io
    import zipfile

    agentd.turn("hello")
    agentd.call("PUT", "/sessions/k1/file", params={"path": "src/m.py"}, content=b"print(1)")
    reply = agentd.call("GET", "/sessions/k1/archive")
    assert reply.status_code == 200 and reply.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(reply.content)).namelist()
    assert "src/m.py" in names and not any(n.startswith(".git") for n in names)
    leftovers = lambda: list((Path(agentd.module.DATA_DIR) / ".tmp").glob("*.zip"))  # noqa: E731
    deadline = time.time() + 10
    while leftovers() and time.time() < deadline:  # it is removed right after the response has been sent, not before
        time.sleep(0.1)
    assert leftovers() == []


def test_cloning_accepts_only_plain_https_links(agentd):
    for url in ("git@github.com:o/r.git", "file:///etc", "ext::sh -c id", "http://h/o/r", "https://h", "https://h/o/r;rm", "https://h/o/r --upload-pack=x", "ssh://h/o/r", "https://u:p@h/o/r"):
        assert agentd.call("POST", "/sessions/k1/clone", json={"url": url}).status_code == 422, url


def test_a_clone_lands_in_its_own_new_folder(agentd, monkeypatch, tmp_path):
    import fsops

    async def fake_clone(url, dest, env, timeout=300.0):
        dest.mkdir(parents=True)
        (dest / "README").write_text(url)

    monkeypatch.setattr(fsops, "git_clone", fake_clone)
    r = agentd.call("POST", "/sessions/k1/clone", json={"url": "https://github.com/octo/hello.git"})
    assert r.status_code == 200 and r.json() == {"path": "hello"}
    assert (Path(agentd.module.DATA_DIR) / "k1" / "work" / "hello" / "README").read_text() == "https://github.com/octo/hello.git"
    assert agentd.call("POST", "/sessions/k1/clone", json={"url": "https://github.com/octo/hello.git"}).status_code == 409


# ── health, compat proxy ────────────────────────────────────────────────────────────

def script(tmp_path, body: str, name: str = "codex"):
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


def test_health_is_ok_when_codex_starts(agentd, tmp_path, monkeypatch):
    monkeypatch.setattr(agentd.module, "CODEX_BIN", script(tmp_path, "echo codex-cli 0.169.0\n"))
    assert agentd.call("GET", "/health").json() == {"ok": True, "codex": True, "codex_detail": "codex-cli 0.169.0", "sessions": 0}


def test_health_catches_a_launcher_whose_binary_is_missing(agentd, tmp_path, monkeypatch):
    """The real failure seen after a build: `codex` is on the PATH, but its platform package was never installed."""
    msg = "Error: Missing optional dependency @openai/codex-linux-x64. Reinstall Codex: npm install -g @openai/codex@latest"
    monkeypatch.setattr(agentd.module, "CODEX_BIN", script(tmp_path, f"echo '{msg}' >&2\nexit 1\n"))
    body = agentd.call("GET", "/health").json()
    assert body["codex"] is False and "Missing optional dependency" in body["codex_detail"]


def test_health_reports_a_missing_binary(agentd, monkeypatch):
    monkeypatch.setattr(agentd.module, "CODEX_BIN", "definitely-not-installed-codex")
    body = agentd.call("GET", "/health").json()
    assert body["codex"] is False and "не найден" in body["codex_detail"]


def test_health_does_not_start_codex_on_every_poll(agentd, tmp_path, monkeypatch):
    counter = tmp_path / "runs"
    monkeypatch.setattr(agentd.module, "CODEX_BIN", script(tmp_path, f"echo x >> {counter}\necho v\n"))
    for _ in range(3):
        assert agentd.call("GET", "/health").json()["codex"] is True
    assert len(counter.read_text().splitlines()) == 1


BROKEN = {"type": "response.completed", "response": {"id": "r1", "usage": {"input_tokens": 7, "input_tokens_details": {}, "output_tokens": 3, "output_tokens_details": {}}}}


def sse(event: dict) -> str:
    return "data: " + json.dumps(event, separators=(",", ":"))


def test_the_missing_usage_numbers_are_filled_in(agentd):
    fixed = json.loads(agentd.module.fix_sse_line(sse(BROKEN))[5:])["response"]["usage"]
    assert fixed == {"input_tokens": 7, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 10}


def test_numbers_the_gateway_did_send_are_kept(agentd):
    event = {"type": "response.completed", "response": {"usage": {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105,
             "input_tokens_details": {"cached_tokens": 64, "text_tokens": 100}, "output_tokens_details": {"reasoning_tokens": 2}}}}
    usage = json.loads(agentd.module.fix_sse_line(sse(event))[5:])["response"]["usage"]
    assert usage["input_tokens_details"] == {"cached_tokens": 64, "text_tokens": 100} and usage["output_tokens_details"] == {"reasoning_tokens": 2} and usage["total_tokens"] == 105


def test_a_chat_style_usage_in_a_responses_stream_is_mapped(agentd):
    event = {"type": "response.completed", "response": {"usage": {"prompt_tokens": 9, "completion_tokens": 4}}}
    usage = json.loads(agentd.module.fix_sse_line(sse(event))[5:])["response"]["usage"]
    assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (9, 4, 13)


@pytest.mark.parametrize("line", [
    "", "event: response.completed", ": keep-alive", "data: [DONE]", "data: not json {",
    sse({"type": "response.output_text.delta", "delta": "hi", "usage": "word"}),
    sse({"type": "response.completed", "response": {"id": "r"}}), sse({"type": "response.completed", "response": {"usage": None}}),
])
def test_every_other_line_passes_through_untouched(agentd, line):
    assert agentd.module.fix_sse_line(line) == line


def test_the_proxy_is_closed_to_everyone_but_this_container(agentd):
    agentd.module._compat["tok"] = agentd.module.Compat("http://127.0.0.1:1/v1")
    assert httpx.post(agentd.url + "/compat/unknown/v1/responses", json={}, timeout=20).status_code == 404  # no such token


def run_upstream(events: list[str], seen: list):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": json.loads(body)})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for line in events:
                self.wfile.write((line + "\n").encode())
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_gateways_stream_comes_through_with_a_complete_usage(agentd):
    seen: list = []
    delta = sse({"type": "response.output_text.delta", "delta": "Привет"})
    upstream = run_upstream(["event: response.created", sse({"type": "response.created", "response": {"id": "r1"}}), "", "event: response.output_text.delta", delta, "",
                             "event: response.completed", sse(BROKEN), "", "data: [DONE]", ""], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json={"model": "m", "input": []}, headers={"Authorization": "Bearer gateway-key"}, timeout=20)
    finally:
        upstream.shutdown()
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert seen[0]["path"] == "/v1/responses" and seen[0]["auth"] == "Bearer gateway-key" and seen[0]["body"] == {"model": "m", "input": []}
    lines = r.text.split("\n")
    assert delta in lines and "data: [DONE]" in lines and "event: response.completed" in lines
    done = json.loads(next(l for l in lines if '"response.completed"' in l and l.startswith("data:"))[5:])["response"]["usage"]
    assert done["input_tokens_details"] == {"cached_tokens": 0} and done["output_tokens_details"] == {"reasoning_tokens": 0}


def _sse_types(text: str) -> list[str]:
    return [json.loads(line[5:])["type"] for line in text.splitlines() if line.startswith("data:") and line[5:].strip().startswith("{")]


def _message_item(item_id: str = "msg_1", text: str = "Привет") -> dict:
    return {"id": item_id, "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def test_a_sparse_gateway_stream_gets_the_standard_item_events(agentd):
    """The rvyprivate adapter streams only created/delta/completed; Codex 0.169 needs output_item.done to show the answer.
    Without the synthesized events the turn completed with tokens spent and no text in the chat."""
    seen: list = []
    item = _message_item()
    upstream = run_upstream([
        "event: response.created", sse({"type": "response.created", "response": {"id": "r1", "output": [], "status": "in_progress"}}), "",
        "event: response.output_text.delta", sse({"type": "response.output_text.delta", "content_index": 0, "delta": "Привет", "item_id": "msg_1", "output_index": 0}), "",
        "event: response.completed", sse({"type": "response.completed", "response": {"id": "r1", "output": [item], "output_text": "Привет",
                                                "status": "completed", "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}}), "",
    ], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json={"model": "m", "input": []}, timeout=20)
    finally:
        upstream.shutdown()
    types = _sse_types(r.text)
    assert types == ["response.created", "response.output_item.added", "response.content_part.added", "response.output_text.delta",
                     "response.output_text.done", "response.content_part.done", "response.output_item.done", "response.completed"]
    done = next(json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:") and '"response.output_item.done"' in line)
    assert done["item"] == item and done["output_index"] == 0


def test_a_complete_gateway_stream_is_not_duplicated(agentd):
    seen: list = []
    item = _message_item()
    upstream = run_upstream([
        "event: response.created", sse({"type": "response.created", "response": {"id": "r1", "output": []}}), "",
        "event: response.output_item.added", sse({"type": "response.output_item.added", "output_index": 0,
                                                  "item": {"id": "msg_1", "type": "message", "role": "assistant", "status": "in_progress", "content": []}}), "",
        "event: response.content_part.added", sse({"type": "response.content_part.added", "item_id": "msg_1", "output_index": 0, "content_index": 0,
                                                    "part": {"type": "output_text", "text": "", "annotations": []}}), "",
        "event: response.output_text.delta", sse({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "Привет"}), "",
        "event: response.output_item.done", sse({"type": "response.output_item.done", "output_index": 0, "item": item}), "",
        "event: response.completed", sse({"type": "response.completed", "response": {"id": "r1", "output": [item], "status": "completed",
                                                "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}}), "",
    ], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json={"model": "m", "input": []}, timeout=20)
    finally:
        upstream.shutdown()
    types = _sse_types(r.text)
    assert types.count("response.output_item.added") == 1 and types.count("response.output_item.done") == 1
    assert types.count("response.output_text.done") == 0 and types[-1] == "response.completed"


def test_a_final_response_item_that_was_never_streamed_still_gets_done_events(agentd):
    seen: list = []
    item = _message_item()
    upstream = run_upstream([
        "event: response.created", sse({"type": "response.created", "response": {"id": "r1", "output": []}}), "",
        "event: response.completed", sse({"type": "response.completed", "response": {"id": "r1", "output": [item], "status": "completed",
                                                "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}}), "",
    ], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json={"model": "m", "input": []}, timeout=20)
    finally:
        upstream.shutdown()
    types = _sse_types(r.text)
    assert types == ["response.created", "response.output_item.added", "response.content_part.added", "response.output_text.done",
                     "response.content_part.done", "response.output_item.done", "response.completed"]


def test_a_system_message_in_the_middle_is_folded_into_instructions(agentd):
    """Codex after a context compaction rebuilds its history with the developer spec mid-list; Qwen's template (via
    llama.cpp) answers such a request with HTTP 500 "System message must be at the beginning", and Codex masks it as
    "experiencing high demand". The proxy must hand the gateway a leading system message instead."""
    body = {"model": "m", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "spec"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "more"}]},
    ]}
    fixed = agentd.module.fold_system_into_instructions(body)
    assert [i["role"] for i in fixed["input"]] == ["user", "user"]
    assert fixed["instructions"] == "spec"
    assert "input" in body and len(body["input"]) == 3  # the caller's body is not mutated


def test_existing_instructions_are_kept_ahead_of_the_hoisted_text(agentd):
    fixed = agentd.module.fold_system_into_instructions({"instructions": "base", "input": [
        {"role": "user", "content": "go"}, {"role": "system", "content": "extra"}]})
    assert fixed["instructions"] == "base\n\nextra"


def test_a_system_item_without_text_stays_as_an_ordinary_message(agentd):
    fixed = agentd.module.fold_system_into_instructions({"input": [
        {"role": "user", "content": "go"}, {"role": "developer", "content": [{"type": "input_image", "image_url": "x"}]}]})
    assert [i["role"] for i in fixed["input"]] == ["user", "user"] and "instructions" not in fixed


def test_a_body_without_stray_system_messages_is_left_alone(agentd):
    body = {"model": "m", "input": [{"role": "user", "content": "go"}]}
    assert agentd.module.fold_system_into_instructions(body) is body


def test_images_in_the_history_become_a_text_placeholder(agentd):
    """A text-only model on llama.cpp answers a request with an image with HTTP 500 "image input is not supported",
    which Codex masks as "experiencing high demand". Codex's own view_image tool puts such an image into the history."""
    body = {"model": "m", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "look"}, {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]},
        {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "shot"}, {"type": "input_image", "image_url": "data:image/png;base64,BBBB"}]},
    ]}
    fixed = agentd.module.strip_images(body)
    parts = fixed["input"][0]["content"]
    assert parts == [{"type": "input_text", "text": "look"}, {"type": "input_text", "text": agentd.module.IMAGE_PLACEHOLDER}]
    out = fixed["input"][1]["output"]
    assert out[0] == {"type": "input_text", "text": "shot"} and out[1]["type"] == "input_text"
    assert "data:image" not in json.dumps(fixed) and "data:image" in json.dumps(body)  # the caller's body is not mutated


def test_a_bare_image_output_and_a_top_level_image_item_are_wrapped(agentd):
    fixed = agentd.module.strip_images({"input": [
        {"type": "function_call_output", "call_id": "c1", "output": {"type": "input_image", "image_url": "x"}},
        {"type": "input_image", "image_url": "y"},
    ]})
    assert fixed["input"][0]["output"] == [{"type": "input_text", "text": agentd.module.IMAGE_PLACEHOLDER}]
    assert fixed["input"][1] == {"type": "message", "role": "user", "content": [{"type": "input_text", "text": agentd.module.IMAGE_PLACEHOLDER}]}


def test_the_view_image_tool_is_taken_away(agentd):
    body = {"input": [], "tools": [
        {"type": "function", "name": "view_image", "parameters": {}},
        {"type": "function", "name": "exec_command", "parameters": {}},
        {"type": "function", "function": {"name": "view_image"}},
    ]}
    fixed = agentd.module.strip_images(body)
    assert [t.get("name") or t["function"]["name"] for t in fixed["tools"]] == ["exec_command"]


def test_a_body_without_images_is_left_alone(agentd):
    body = {"model": "m", "input": [{"role": "user", "content": "go"}], "tools": [{"type": "function", "name": "exec_command"}]}
    assert agentd.module.strip_images(body) is body


def test_the_gateway_receives_the_folded_body(agentd):
    seen: list = []
    upstream = run_upstream(["data: [DONE]", ""], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        body = {"model": "m", "input": [
            {"type": "message", "role": "user", "content": "go"},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "spec"}]},
        ]}
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json=body, timeout=20)
    finally:
        upstream.shutdown()
    assert r.status_code == 200
    sent = seen[0]["body"]
    assert sent["instructions"] == "spec" and [i["role"] for i in sent["input"]] == ["user"]


def test_message_content_arrays_become_strings_for_the_gateway(agentd):
    """Codex sends user messages as `[{"type":"input_text",...}]`; the rvyprivate Responses adapter behind the glm-5.4
    VIP gateway answers that with 400 `rvyprivate: invalid request parameters` and takes the text as a string."""
    body = {"model": "m", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "two"}, {"type": "text", "text": "parts"}]},
        {"type": "function_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "out"}]},
        {"role": "user", "content": "already a string"},
    ]}
    fixed = agentd.module.flatten_text_content(body)
    assert [i.get("content") or i.get("output") for i in fixed["input"]] == ["go", "ok", "two\nparts", "out", "already a string"]
    assert "input" in body and isinstance(body["input"][0]["content"], list)  # the caller's body is not mutated


def test_content_with_non_text_parts_is_left_alone(agentd):
    body = {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "f1"}]}]}
    assert agentd.module.flatten_text_content(body) is body


def test_a_body_without_content_arrays_is_left_alone(agentd):
    body = {"input": [{"role": "user", "content": "go"}, {"type": "function_call_output", "call_id": "c1", "output": "out"}]}
    assert agentd.module.flatten_text_content(body) is body


def test_the_gateway_receives_text_content_as_strings(agentd):
    seen: list = []
    upstream = run_upstream(["data: [DONE]", ""], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        body = {"model": "m", "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
        ]}
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json=body, timeout=20)
    finally:
        upstream.shutdown()
    assert r.status_code == 200
    assert seen[0]["body"]["input"] == [{"type": "message", "role": "user", "content": "go"}]


def test_the_gateway_receives_no_images_and_no_view_image_tool(agentd):
    seen: list = []
    upstream = run_upstream(["data: [DONE]", ""], seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        body = {"model": "m", "tools": [{"type": "function", "name": "view_image"}], "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}, {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]},
        ]}
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json=body, timeout=20)
    finally:
        upstream.shutdown()
    assert r.status_code == 200
    sent = seen[0]["body"]
    assert sent["tools"] == [] and json.dumps(sent["input"]).count(agentd.module.IMAGE_PLACEHOLDER) == 1


def test_a_gateway_turn_goes_through_the_proxy_and_the_route_is_dropped_with_the_process(agentd):
    report = agentd.report(normalize_responses=True)
    provider = next(a for a in report["argv"] if a.startswith("model_providers.oreshnik="))
    assert f'base_url = "http://127.0.0.1:{agentd.port}/compat/' in provider and "x/v1" not in provider  # Codex never talks to the gateway itself
    assert len(agentd.module._compat) == 1
    agentd.call("DELETE", "/sessions/k1")
    assert agentd.module._compat == {}


def test_openai_itself_is_not_proxied(agentd):
    provider = next(a for a in agentd.report(base_url="https://api.openai.com/v1")["argv"] if a.startswith("model_providers.oreshnik="))
    assert 'base_url = "https://api.openai.com/v1"' in provider and agentd.module._compat == {}


# ── context, goals ────────────────────────────────────────────────────────────────

def test_a_turn_reports_how_full_the_context_is(agentd):
    done = next(e for e in agentd.turn("hello") if e["type"] == "turn.completed")
    assert done["context"] == {"used": 62, "window": 258400, "window_known": True}


def test_the_window_of_a_model_codex_does_not_know_is_marked_as_a_guess(agentd):
    done = next(e for e in agentd.turn("hello", model="unknown-model") if e["type"] == "turn.completed")
    assert done["context"]["window_known"] is False and done["context"]["window"] == 258400


def goal_turn(agentd, objective="довести тесты до зелёного", **over):
    return agentd.turn(action="goal", prompt=objective, goals=True, goal_budget=over.pop("goal_budget", 100_000), **over)


def test_a_goal_runs_turn_after_turn_until_it_is_reached(agentd):
    events = goal_turn(agentd)
    assert [e["item"]["text"] for e in events if e["type"] == "item.completed"] == ["шаг 1 к цели", "шаг 2 к цели", "шаг 3 к цели"]
    assert sum(1 for e in events if e["type"] == "turn.started") == 3 and sum(1 for e in events if e["type"] == "turn.completed") == 3
    goals = [e["goal"] for e in events if e["type"] == "goal.updated"]
    assert goals[0]["status"] == "active" and goals[0]["objective"] == "довести тесты до зелёного" and goals[0]["token_budget"] == 100_000
    assert goals[-1]["status"] == "complete" and goals[-1]["tokens_used"] == 186
    assert [e["usage"]["output_tokens"] for e in events if e["type"] == "turn.completed"] == [12, 12, 12]  # each turn is accounted on its own
    assert events[-1]["type"] == "agentd.exit" and events[-1]["timed_out"] is False


def test_a_goal_stops_when_its_token_budget_is_spent(agentd):
    events = goal_turn(agentd, "работай forever", goal_budget=1000 if False else 1000)
    assert [e["goal"]["status"] for e in events if e["type"] == "goal.updated"][-1] == "budgetLimited"
    assert sum(1 for e in events if e["type"] == "turn.started") == 17  # 62 tokens a turn against a budget of 1000


def test_stop_pauses_the_goal_so_it_does_not_go_on_by_itself(agentd):
    running = agentd.start("работай forever", action="goal", goals=True, goal_budget=10_000_000)
    running.wait_for(lambda e: e["type"] == "item.completed")
    assert agentd.call("POST", "/stop", json={"session_key": "k1"}).json() == {"stopped": True}
    events = running.finish()
    assert [e["goal"]["status"] for e in events if e["type"] == "goal.updated"][-1] == "paused"
    turns = sum(1 for e in events if e["type"] == "turn.started")
    time.sleep(1.5)  # nothing goes on behind our back: the next message finds the session free and the goal still paused
    report = agentd.report(goals=True)
    assert report["seen"]["goalSet"]["status"] == "paused" and turns >= 1


def test_a_paused_goal_can_be_set_going_again_without_retyping_it(agentd):
    running = agentd.start("работай forever", action="goal", goals=True, goal_budget=10_000_000)
    running.wait_for(lambda e: e["type"] == "item.completed")
    agentd.call("POST", "/stop", json={"session_key": "k1"})
    running.finish()
    again = agentd.start("", action="goal", goals=True)
    again.wait_for(lambda e: e["type"] == "item.completed")
    first = next(e["goal"] for e in again.events if e["type"] == "goal.updated")
    assert first["status"] == "active" and first["objective"] == "работай forever" and first["token_budget"] == 10_000_000
    agentd.call("POST", "/stop", json={"session_key": "k1"})
    again.finish()


def test_a_hung_up_reader_pauses_the_goal_too(agentd):
    running = agentd.start("работай forever", action="goal", goals=True, goal_budget=10_000_000)
    running.wait_for(lambda e: e["type"] == "item.completed")
    running.hang_up()
    deadline = time.time() + 15
    while time.time() < deadline and agentd.call("POST", "/turn", json=agentd.body("again", goals=True)).status_code == 409:
        time.sleep(0.3)
    assert agentd.report(goals=True)["seen"]["goalSet"]["status"] == "paused"


def test_a_goal_whose_next_turn_never_starts_ends_the_run(agentd, monkeypatch):
    monkeypatch.setattr(agentd.module, "GOAL_NEXT_TURN_WAIT", 1.0)
    start = time.time()
    events = goal_turn(agentd, "silent цель")
    assert events[-1]["type"] == "agentd.exit" and time.time() - start < 15
    assert [e["goal"]["status"] for e in events if e["type"] == "goal.updated"][-1] == "paused"  # and it is not left active


def test_a_goal_can_be_cleared(agentd):
    goal_turn(agentd)
    events = agentd.turn(action="goal_clear", prompt="", goals=True)
    assert "goal.cleared" in kinds(events) and events[-1]["type"] == "agentd.exit"


def test_a_goal_left_active_does_not_start_working_when_the_thread_comes_back(agentd):
    """E.g. the container was stopped in the middle of a goal: the next ordinary message must not wake an unattended worker."""
    running = agentd.start("работай forever", action="goal", goals=True, goal_budget=10_000_000)
    running.wait_for(lambda e: e["type"] == "item.completed")
    thread = next(e["thread_id"] for e in running.events if e["type"] == "thread.started")
    session = agentd.module._sessions["k1"]
    os.killpg(session.server.proc.pid, 9)  # dies with the goal still "active" on disk
    running.finish()
    events = agentd.turn("hello", goals=True, thread_id=thread)
    assert [e["item"]["text"] for e in events if e["type"] == "item.completed" and e["item"]["type"] == "agent_message"] == ["Привет! Это ответ."]
    time.sleep(1.0)
    assert agentd.report(goals=True)["seen"]["goalSet"]["status"] == "paused"


def test_goals_are_refused_unless_the_session_uses_them_and_a_new_goal_needs_a_budget(agentd):
    assert agentd.call("POST", "/turn", json=agentd.body("цель", action="goal", goal_budget=5000)).status_code == 422          # goals off
    assert agentd.call("POST", "/turn", json=agentd.body("цель", action="goal", goals=True)).status_code == 422               # no budget
    assert agentd.call("POST", "/turn", json=agentd.body("цель", action="goal", goals=True, goal_budget=10)).status_code == 422  # absurd budget
    assert agentd.call("POST", "/turn", json=agentd.body("", action="goal", goals=True)).status_code == 502                   # nothing to resume
    assert agentd.report()["argv"][-2:] == ["--disable", "goals"] and agentd.report(goals=True)["argv"][-1] != "goals"


def _skill(name: str, text: str, **extra: str) -> dict:
    import base64

    files = {"SKILL.md": text, **extra}
    return {"name": name, "files": {p: base64.b64encode(c.encode()).decode() for p, c in files.items()}}


def test_skills_land_in_agents_skills_and_a_change_restarts_codex_on_the_same_thread(agentd):
    skills_dir = Path(agentd.module.DATA_DIR) / "k1" / ".agents" / "skills"
    one = _skill("recon", "---\nname: recon\ndescription: d\n---\nx", **{"scripts/run.sh": "echo hi"})
    first = agentd.report(skills=[one], skills_digest="d1")
    assert (skills_dir / "recon" / "SKILL.md").read_text().startswith("---\nname: recon")
    assert (skills_dir / "recon" / "scripts" / "run.sh").read_text() == "echo hi"
    (skills_dir / "own-made").mkdir()                       # a skill the agent made itself
    same = agentd.report(skills=[one], skills_digest="d1")
    assert same["pid"] == first["pid"]                      # nothing changed: the same process
    other = _skill("jwt", "---\nname: jwt\ndescription: d\n---\ny")
    changed = agentd.report(skills=[other], skills_digest="d2")
    assert changed["pid"] != first["pid"] and changed["seen"]["method"] == "thread/resume"
    assert not (skills_dir / "recon").exists() and (skills_dir / "jwt" / "SKILL.md").exists() and (skills_dir / "own-made").is_dir()
    agentd.report(skills=[], skills_digest="")
    assert not (skills_dir / "jwt").exists() and (skills_dir / "own-made").is_dir()


def test_a_skill_file_cannot_leave_its_folder(agentd):
    for bad in ("../escape.txt", "/etc/x", "a/../../x"):
        body = agentd.body("hello", skills=[_skill("s", "---\nname: s\ndescription: d\n---\n", **{bad: "x"})], skills_digest="z")
        assert agentd.call("POST", "/turn", json=body).status_code == 422
    assert not (Path(agentd.module.DATA_DIR) / "k1" / "escape.txt").exists()
    body = agentd.body("hello", skills=[{"name": "../up", "files": {}}], skills_digest="z")
    assert agentd.call("POST", "/turn", json=body).status_code == 422


# ── MCP servers ───────────────────────────────────────────────────────────────────

def _mcp_arg(argv: list[str], name: str) -> str:
    return next(a for a in argv if a.startswith(f"mcp_servers.{name}="))


def test_mcp_servers_reach_codex_with_their_secrets_in_the_environment_only(agentd):
    servers = [
        {"name": "shodan", "command": "npx", "args": ["-y", "shodan-mcp"], "env": {"TEST_MCP_KEY": "s3cr3t"}},
        {"name": "burp", "url": "http://10.0.0.5:9876/mcp", "bearer_token": "tok-123", "headers": {"X-Api-Key": "hdr-456"}},
    ]
    report = agentd.report(mcp_servers=servers)
    argv = " ".join(report["argv"])
    assert "s3cr3t" not in argv and "tok-123" not in argv and "hdr-456" not in argv          # never on the command line
    shodan = _mcp_arg(report["argv"], "shodan")
    assert 'command = "npx", args = ["-y", "shodan-mcp"]' in shodan and 'env_vars = ["TEST_MCP_KEY"]' in shodan
    assert 'default_tools_approval_mode = "approve"' in shodan                              # otherwise every call fails under approval "never"
    burp = _mcp_arg(report["argv"], "burp")
    assert 'url = "http://10.0.0.5:9876/mcp"' in burp and 'bearer_token_env_var = "ORESHNIK_MCP_BURP_TOKEN"' in burp
    assert 'env_http_headers = { "X-Api-Key" = "ORESHNIK_MCP_BURP_H0" }' in burp
    assert report["mcp_env"] == {"TEST_MCP_KEY": "s3cr3t", "ORESHNIK_MCP_BURP_TOKEN": "tok-123", "ORESHNIK_MCP_BURP_H0": "hdr-456"}
    again = agentd.report(mcp_servers=servers[:1])
    assert again["pid"] != report["pid"] and "mcp_servers.burp=" not in " ".join(again["argv"])   # a change restarts the process


def test_bad_mcp_servers_are_refused(agentd):
    for server in ({"name": "x", "command": "a", "env": {"PATH": "/evil"}}, {"name": "x", "command": "a", "env": {"ORESHNIK_AGENT_API_KEY": "v"}},
                   {"name": "x"}, {"name": "x", "command": "a", "url": "http://h/"}, {"name": "Bad Name", "command": "a"}):
        assert agentd.call("POST", "/turn", json=agentd.body("hi", mcp_servers=[server])).status_code == 422, server


def test_a_gateway_with_mcp_tools_goes_through_the_proxy_even_without_the_usage_fix(agentd):
    report = agentd.report(function_tools_only=True, mcp_servers=[{"name": "s", "command": "a"}])
    provider = next(a for a in report["argv"] if a.startswith("model_providers.oreshnik="))
    assert "/compat/" in provider
    conf = next(iter(agentd.module._compat.values()))
    assert conf.flatten and not conf.fix_usage


def test_the_proxy_unfolds_mcp_namespaces_for_a_gateway_and_folds_the_models_call_back(agentd):
    seen: list = []
    call = {"type": "function_call", "id": "fc", "call_id": "c1", "name": "mcp__demo__echo", "arguments": "{}", "status": "completed"}
    upstream = run_upstream(["event: response.output_item.done", sse({"type": "response.output_item.done", "output_index": 0, "item": call}), "",
                             "event: response.completed", sse({"type": "response.completed", "response": {"id": "r", "output": [call], "usage": {}}}), ""], seen)
    body = {"model": "m", "tools": [{"type": "function", "name": "exec_command"},
                                    {"type": "namespace", "name": "mcp__demo", "tools": [{"type": "function", "name": "echo", "parameters": {}}]}],
            "input": [{"type": "function_call", "namespace": "mcp__demo", "name": "echo", "call_id": "c0", "arguments": "{}"}]}
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1", fix_usage=False, flatten=True)
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json=body, timeout=20)
    finally:
        upstream.shutdown()
    sent = seen[0]["body"]
    assert [(t["type"], t["name"]) for t in sent["tools"]] == [("function", "exec_command"), ("function", "mcp__demo__echo")]
    assert sent["input"][0] == {"type": "function_call", "name": "mcp__demo__echo", "call_id": "c0", "arguments": "{}"}
    folded = [json.loads(l[5:]) for l in r.text.split("\n") if l.startswith("data:")]
    assert folded[0]["item"]["namespace"] == "mcp__demo" and folded[0]["item"]["name"] == "echo"
    assert folded[1]["response"]["output"][0]["namespace"] == "mcp__demo" and folded[1]["response"]["usage"] == {}   # no usage fix asked


def test_long_mcp_tool_names_are_shortened_without_clashing():
    sys.path.insert(0, str(AGENTD_DIR))
    import toolfold

    a, b = toolfold.flat_name("mcp__server", "x" * 80), toolfold.flat_name("mcp__server", "x" * 79 + "y")
    assert len(a) == len(b) == 64 and a != b and toolfold.flat_name("mcp__s", "t") == "mcp__s__t"


def test_a_responses_request_becomes_a_chat_completions_request(agentd):
    body = {
        "model": "glm-5.4-uncensored",
        "instructions": "spec",
        "input": [
            {"type": "message", "role": "user", "content": "go"},
            {"type": "message", "role": "assistant", "content": "ok"},
            {"type": "function_call", "call_id": "c1", "name": "exec_command", "arguments": "{\"cmd\":\"ls\"}"},
            {"type": "function_call_output", "call_id": "c1", "output": "file"},
            {"type": "message", "role": "user", "content": "now what"},
        ],
        "tools": [
            {"type": "function", "name": "exec_command", "description": "run", "parameters": {"type": "object"}},
            {"type": "web_search"},
        ],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
    }
    chat = agentd.module.chat_request(body)
    assert chat["model"] == "glm-5.4-uncensored" and chat["stream"] is True and chat["stream_options"] == {"include_usage": True}
    assert chat["messages"] == [
        {"role": "system", "content": "spec"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "ok", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "exec_command", "arguments": "{\"cmd\":\"ls\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "file"},
        {"role": "user", "content": "now what"},
    ]
    assert chat["tools"] == [{"type": "function", "function": {"name": "exec_command", "description": "run", "parameters": {"type": "object"}}}]
    assert chat["tool_choice"] == "auto" and chat["parallel_tool_calls"] is True


def test_a_chat_stream_back_becomes_responses_events(agentd):
    seen: list = []
    lines = [
        sse({"choices": [{"delta": {"role": "assistant", "reasoning_content": "think"}}]}), "",
        sse({"choices": [{"delta": {"content": "При"}}]}), "",
        sse({"choices": [{"delta": {"content": "вет"}}]}), "",
        sse({"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13,
             "prompt_tokens_details": {"cached_tokens": 2}, "completion_tokens_details": {"reasoning_tokens": 1}}}), "",
        "data: [DONE]", "",
    ]
    upstream = run_upstream(lines, seen)
    try:
        agentd.module._compat["tok"] = agentd.module.Compat(f"http://127.0.0.1:{upstream.server_address[1]}/v1", chat=True)
        r = httpx.post(f"{agentd.url}/compat/tok/responses", json={"model": "m", "input": [{"role": "user", "content": "hi"}]}, timeout=20)
    finally:
        upstream.shutdown()
    assert seen[0]["path"] == "/v1/chat/completions"
    assert seen[0]["body"]["messages"] == [{"role": "user", "content": "hi"}] and seen[0]["body"]["stream"] is True
    types = _sse_types(r.text)
    assert types == ["response.created", "response.output_item.added", "response.content_part.added", "response.output_text.delta",
                     "response.output_text.delta", "response.output_text.done", "response.content_part.done", "response.output_item.done",
                     "response.completed"]
    events = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:") and line[5:].strip().startswith("{")]
    deltas = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
    assert deltas == ["При", "вет"]
    done = next(e for e in events if e["type"] == "response.completed")["response"]
    assert done["output"][0]["content"][0]["text"] == "Привет" and done["output_text"] == "Привет"
    assert done["usage"]["input_tokens"] == 9 and done["usage"]["output_tokens"] == 4 and done["usage"]["total_tokens"] == 13
    assert done["usage"]["input_tokens_details"] == {"cached_tokens": 2}
    assert done["usage"]["output_tokens_details"] == {"reasoning_tokens": 1}
    assert "think" not in r.text


def test_a_chat_tool_call_stream_becomes_a_namespaced_function_call(agentd):
    stream = agentd.module.ChatResponsesStream("m", {"mcp__srv__run": ("mcp__srv", "run")})
    out: list[str] = []
    for line in [
        sse({"choices": [{"delta": {"content": "сейчас"}}]}),
        sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                     "function": {"name": "mcp__srv__run", "arguments": ""}}]}}]}),
        sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\"cmd\":"}}]}}]}),
        sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"echo hi\"}"}}]}}]}),
        "data: [DONE]",
    ]:
        out += stream.feed(line)
    events = [json.loads(line[5:]) for line in out if line.startswith("data:")]
    types = [e["type"] for e in events]
    assert types == ["response.output_item.added", "response.content_part.added", "response.output_text.delta",
                     "response.output_item.added", "response.function_call_arguments.delta", "response.function_call_arguments.delta",
                     "response.output_text.done", "response.content_part.done", "response.output_item.done",
                     "response.function_call_arguments.done", "response.output_item.done", "response.completed"]
    added = next(e for e in events if e["type"] == "response.output_item.added" and e["item"]["type"] == "function_call")["item"]
    assert added["namespace"] == "mcp__srv" and added["name"] == "run" and added["call_id"] == "call_1"
    done = events[-1]["response"]["output"]
    assert done[0]["type"] == "message" and done[0]["content"][0]["text"] == "сейчас"
    assert done[1]["type"] == "function_call" and done[1]["namespace"] == "mcp__srv" and done[1]["name"] == "run"
    assert done[1]["arguments"] == '{"cmd":"echo hi"}'
