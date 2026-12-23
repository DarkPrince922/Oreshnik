"""«Агент»: the panel's chat API, the worker's turn, and the whole path to agentd — against a stand-in for `codex app-server` that speaks the
protocol the way the real Codex 0.169 did in the recorded exchanges (tests/fake_appserver.py), served by a real agentd (see test_agentd.py)."""

import json
import threading
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from app.core.config import settings
from app.core.crypto import encrypt
from app.core.db import SessionLocal
from app.models import Finding, LLMProfile, Provider, Role, ScanStatus
from app.models.agent import AgentEvent, AgentLive, AgentSession, AgentSessionStatus
from app.services import agent as agent_service
from tests.conftest import auth_headers, make_profile, make_runner, make_scan, make_user
from tests.test_agentd import TOKEN, agentd  # noqa: F401  (the `agentd` fixture)


@pytest.fixture
def wired(agentd, monkeypatch):
    """The panel talking to the real agentd that runs the stand-in Codex."""
    monkeypatch.setattr(settings, "agent_token", TOKEN)
    monkeypatch.setattr(settings, "agent_url", agentd.url)
    # The panel's own note about ports is off here, so these tests see the user's instructions alone; it has tests of its own below.
    monkeypatch.setattr(agent_service, "listener_note", lambda: "")
    return agentd


REAL_LISTENER_NOTE = agent_service.listener_note


def openai_profile(user_id: int, name: str = "oa", models=()) -> LLMProfile:
    with SessionLocal() as db:
        p = LLMProfile(user_id=user_id, name=name, provider=Provider.openai, model="gpt-5", models=list(models), api_key_enc=encrypt("sk-live-key-9999"), api_key_hint="…9999")
        db.add(p)
        db.commit()
        db.refresh(p)
        return p


def custom_gateway(user_id: int, name: str = "gw") -> LLMProfile:
    with SessionLocal() as db:
        p = LLMProfile(user_id=user_id, name=name, provider=Provider.custom, model="m", base_url="http://gw.internal/v1", api_key_enc=encrypt("k" * 20), api_key_hint="…kkkk")
        db.add(p)
        db.commit()
        db.refresh(p)
        return p


def op_user(client, email="op@example.com", role: Role = Role.operator):
    user = make_user(email, role=role)
    return user, auth_headers(client, email)


def events(session_id: int) -> list[AgentEvent]:
    with SessionLocal() as db:
        return list(db.query(AgentEvent).filter(AgentEvent.session_id == session_id).order_by(AgentEvent.seq))


def kinds_of(session_id: int) -> list[str]:
    return [e.kind for e in events(session_id)]


def load(session_id: int) -> AgentSession:
    with SessionLocal() as db:
        return db.get(AgentSession, session_id)


def new_session(client, headers, profile, **over) -> dict:
    r = client.post("/api/agent/sessions", json={"llm_profile_id": profile.id, **over}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def wait_for(predicate, timeout: float = 20.0, what: str = "the condition"):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"{what} never came")


def wait_idle(session_id: int, timeout: float = 25.0) -> AgentSession:
    return wait_for(lambda: (s := load(session_id)).status == AgentSessionStatus.idle and s, timeout, "idle")


def send(client, headers, session_id: int, text: str, path: str = "messages"):
    return client.post(f"/api/agent/sessions/{session_id}/{path}", json={"text": text}, headers=headers)


class Bg:
    """A request in a background thread: the worker runs inline here, so a message request lasts as long as the turn."""

    def __init__(self, fn):
        self.result = None
        self.thread = threading.Thread(target=lambda: setattr(self, "result", fn()), daemon=True)
        self.thread.start()

    def join(self, timeout: float = 30.0):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "the request did not end"
        return self.result


def start_turn(client, headers, session_id: int, text: str) -> Bg:
    return Bg(lambda: send(client, headers, session_id, text))


def has_event(session_id: int, kind: str):
    return lambda: next((e for e in events(session_id) if e.kind == kind), None)


def report(client, headers, session_id: int) -> dict:
    send(client, headers, session_id, "report")
    wait_idle(session_id)
    last = [e for e in events(session_id) if e.kind == "item.completed" and e.payload["item"]["type"] == "agent_message"][-1]
    return json.loads(last.payload["item"]["text"])


# ── access ──────────────────────────────────────────────────────────────────

def test_disabled_without_a_token(client, monkeypatch):
    monkeypatch.setattr(settings, "agent_token", "")
    user, h = op_user(client)
    assert client.post("/api/agent/sessions", json={"llm_profile_id": openai_profile(user.id).id}, headers=h).status_code == 503
    assert client.get("/api/agent/health", headers=h).json()["ok"] is False


def test_viewer_and_anonymous_are_refused(client, viewer):
    assert client.get("/api/agent/sessions", headers=viewer).status_code == 403
    assert client.get("/api/agent/sessions").status_code == 401


def test_a_claude_profile_is_refused_with_a_reason(client, wired):
    user, h = op_user(client)
    r = client.post("/api/agent/sessions", json={"llm_profile_id": make_profile(user.id).id}, headers=h)
    assert r.status_code == 422 and "Responses" in r.json()["detail"]


def test_someone_elses_profile_and_session_are_invisible(client, wired):
    a, ha = op_user(client, "a@example.com")
    b, hb = op_user(client, "b@example.com")
    assert client.post("/api/agent/sessions", json={"llm_profile_id": openai_profile(a.id).id}, headers=hb).status_code == 404
    s = new_session(client, ha, openai_profile(a.id, "mine"))
    sid = s["id"]
    for method, path, body in (("GET", "", None), ("PATCH", "", {"title": "x"}), ("POST", "/messages", {"text": "hi"}), ("POST", "/steer", {"text": "hi"}),
                               ("POST", "/stop", None), ("POST", "/fork", None), ("POST", "/actions", {"action": "compact"}), ("GET", "/events", None),
                               ("POST", "/approvals/1", {"decision": "accept"}), ("GET", "/files", None), ("GET", "/files/content?path=a", None),
                               ("GET", "/files/download?path=a", None), ("PUT", "/files?path=a", None), ("GET", "/files/archive", None),
                               ("POST", "/files/clone", {"url": "https://h/o/r"}), ("DELETE", "", None)):
        r = client.request(method, f"/api/agent/sessions/{sid}{path}", json=body, headers=hb)
        assert r.status_code == 404, (method, path, r.status_code)
    assert client.get("/api/agent/sessions", headers=hb).json() == []


# ── a turn ──────────────────────────────────────────────────────────────────

def test_a_turn_stores_the_conversation_and_the_thread_goes_on(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert send(client, h, s["id"], "first").status_code == 202
    first = wait_idle(s["id"])
    assert first.thread_id and first.turn_count == 1 and first.last_error is None and first.title == "first"
    got = events(s["id"])
    assert [e.seq for e in got] == list(range(len(got)))
    assert [e.kind for e in got] == ["user", "turn.started", "item.completed", "turn.completed"]
    assert got[0].payload == {"text": "first"} and got[2].payload["item"]["text"] == "Привет! Это ответ."
    done = got[3].payload
    assert done["status"] == "completed" and done["usage"]["input_tokens"] > 0 and done["usage"]["output_tokens"] > 0
    send(client, h, s["id"], "second")
    second = wait_idle(s["id"])
    assert second.thread_id == first.thread_id and second.turn_count == 2


def test_the_api_key_never_reaches_the_history(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    info = report(client, h, s["id"])
    assert info["key_env"] == "[ключ скрыт]"  # the process did get the key: that is what was redacted
    assert "sk-live-key-9999" not in json.dumps([e.payload for e in events(s["id"])])


def test_what_codex_is_given_comes_from_the_session(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id, models=["gpt-5", "o3"]), llm_model="o3", instructions="Всегда кратко.", reasoning_effort="low", approval_mode="ask")
    seen = report(client, h, s["id"])["seen"]
    assert seen["model"] == "o3" and seen["developerInstructions"] == "Всегда кратко." and seen["effort"] == "low" and seen["approvalPolicy"] == "untrusted"
    assert seen["sandbox"] == "danger-full-access" and seen["method"] == "thread/start"


def test_a_big_command_output_is_cut_before_it_is_stored(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "bigout")
    wait_idle(s["id"])
    out = next(e.payload["item"]["aggregated_output"] for e in events(s["id"]) if e.kind == "item.completed")
    assert len(out) < 21_000 and "обрезано" in out


def test_a_failed_turn_is_reported_and_the_chat_stays_usable(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "fail")
    done = wait_idle(s["id"])
    assert done.last_error == "model exploded" and kinds_of(s["id"])[-1] == "turn.error"
    send(client, h, s["id"], "again")
    assert wait_idle(s["id"]).last_error is None


def test_a_crashing_codex_is_reported_and_the_next_message_works(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "crash")
    assert "завершился" in wait_idle(s["id"]).last_error
    send(client, h, s["id"], "again")
    assert wait_idle(s["id"]).last_error is None


def test_an_unreachable_agent_container_is_an_error_not_a_hang(client, monkeypatch):
    monkeypatch.setattr(settings, "agent_token", TOKEN)
    monkeypatch.setattr(settings, "agent_url", "http://127.0.0.1:1")
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "hi")
    assert "Нет связи" in wait_idle(s["id"]).last_error


def test_a_lost_worker_is_reaped_and_what_it_was_writing_is_dropped(client, wired):
    from datetime import datetime, timedelta, timezone

    from app.worker.tasks import reap_stale_agent_turns

    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    with SessionLocal() as db:
        row = db.get(AgentSession, s["id"])
        row.status = AgentSessionStatus.running
        row.heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=settings.agent_stale_seconds + 5)
        db.add(AgentLive(session_id=s["id"], key="m1", payload={"id": "m1", "type": "agent_message", "text": "half"}, rev=3))
        db.commit()
    assert reap_stale_agent_turns() == 1
    after = load(s["id"])
    assert after.status == AgentSessionStatus.idle and "Воркер потерян" in after.last_error
    with SessionLocal() as db:
        assert db.query(AgentLive).count() == 0
    assert reap_stale_agent_turns() == 0


def test_a_message_while_a_turn_runs_is_refused_and_leaves_no_trace(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "slow")
    wait_for(has_event(s["id"], "turn.started"), what="the turn")
    before = len(events(s["id"]))
    assert send(client, h, s["id"], "x").status_code == 409
    assert client.delete(f"/api/agent/sessions/{s['id']}", headers=h).status_code == 409
    assert len(events(s["id"])) == before
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()


# ── live view ───────────────────────────────────────────────────────────────

def test_what_is_being_written_is_visible_live_and_gone_when_the_item_is_finished(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "slow")

    def live_text():
        with SessionLocal() as db:
            row = db.query(AgentLive).filter(AgentLive.session_id == s["id"], AgentLive.key == "m1").first()
            return row.payload["text"] if row else None

    first = wait_for(live_text, what="a live snapshot")
    later = wait_for(lambda: (t := live_text()) and len(t) > len(first) and t, what="a longer snapshot")
    assert later.startswith(first)
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()
    with SessionLocal() as db:
        assert db.query(AgentLive).count() == 0


def collect_frames(client, token, session_id, until, timeout=25.0):
    """The frames the socket sends until `until(frame, all_frames)` holds. Read in a thread, so a frame that never comes fails the test
    instead of blocking it (the thread ends when the socket closes with the session)."""
    frames: list[dict] = []

    def read():
        try:
            with client.websocket_connect(f"/api/agent/sessions/{session_id}/ws") as ws:
                ws.send_text(json.dumps({"token": token, "from": 0}))
                while True:
                    frames.append(ws.receive_json())
        except Exception:
            pass

    threading.Thread(target=read, daemon=True).start()
    end = time.time() + timeout
    while time.time() < end:
        for index, frame in enumerate(list(frames)):
            if until(frame, frames[: index + 1]):
                return frames[: index + 1]
        time.sleep(0.05)
    raise AssertionError(f"the frame never came; got {[(f['type'], f.get('kind') or f.get('key')) for f in frames]}")


def test_the_socket_sends_live_text_growing_and_then_the_finished_event(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    token = h["Authorization"].split()[1]
    bg = start_turn(client, h, s["id"], "hello")
    frames = collect_frames(client, token, s["id"], lambda f, all_: f["type"] == "event" and f["kind"] == "turn.completed")
    bg.join()
    assert frames[0] == {"type": "status", "status": "running"} or frames[0]["type"] == "status"
    live = [f["payload"]["text"] for f in frames if f["type"] == "live" and f["key"] == "m1"]
    assert all(a in b for a, b in zip(live, live[1:]))
    assert any(f["type"] == "event" and f["kind"] == "item.completed" and f["payload"]["item"]["text"] == "Привет! Это ответ." for f in frames)
    seqs = [f["seq"] for f in frames if f["type"] == "event"]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


def test_a_late_client_gets_the_history_and_what_is_being_written_now(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    token = h["Authorization"].split()[1]
    bg = start_turn(client, h, s["id"], "slow")
    wait_for(lambda: len(events(s["id"])) >= 2 and has_event(s["id"], "turn.started")(), what="the turn")
    time.sleep(0.5)
    frames = collect_frames(client, token, s["id"], lambda f, all_: any(x["type"] == "live" and x["key"] == "m1" for x in all_))
    assert [f["kind"] for f in frames if f["type"] == "event"][:2] == ["user", "turn.started"]
    assert any(f["type"] == "live" and f["key"] == "m1" and f["payload"]["text"].startswith("слово0") for f in frames)
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()


def test_the_socket_says_when_a_live_item_is_gone(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    token = h["Authorization"].split()[1]
    bg = start_turn(client, h, s["id"], "slow")
    watcher = Bg(lambda: collect_frames(client, token, s["id"], lambda f, all_: f["type"] == "live_end"))
    wait_for(lambda: has_event(s["id"], "turn.started")() and _live_rows(s["id"]), what="an unfinished item")
    time.sleep(0.6)  # the socket polls: let it see the item before the turn ends
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()
    frames = watcher.join()
    assert any(f["type"] == "live" and f["key"] == "m1" for f in frames) and frames[-1] == {"type": "live_end", "key": "m1"}


def _live_rows(session_id: int) -> int:
    with SessionLocal() as db:
        return db.query(AgentLive).filter(AgentLive.session_id == session_id).count()


def test_the_socket_rejects_a_bad_token_and_a_foreign_session(client, wired):
    a, ha = op_user(client, "a@example.com")
    _, hb = op_user(client, "b@example.com")
    s = new_session(client, ha, openai_profile(a.id))
    for token, code in (("nope", 4401), (hb["Authorization"].split()[1], 4404)):
        with client.websocket_connect(f"/api/agent/sessions/{s['id']}/ws") as ws:
            ws.send_text(json.dumps({"token": token, "from": 0}))
            with pytest.raises(WebSocketDisconnect) as error:
                ws.receive_json()
            assert error.value.code == code


# ── questions to the user ──────────────────────────────────────────────────

def test_approving_a_command_in_the_ask_mode(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), approval_mode="ask")
    bg = start_turn(client, h, s["id"], "run a command")
    asked = wait_for(has_event(s["id"], "approval.requested"), what="the question").payload
    assert asked["approval"]["kind"] == "command" and asked["approval"]["command"] == "echo hi-from-agent"
    assert not any(e.kind == "item.completed" and e.payload["item"]["type"] == "command_execution" for e in events(s["id"]))
    assert client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "accept"}, headers=h).status_code == 204
    bg.join()
    got = events(s["id"])
    assert any(e.kind == "approval.resolved" and e.payload["request_id"] == asked["request_id"] for e in got)
    assert next(e.payload["item"] for e in got if e.kind == "item.completed" and e.payload["item"]["type"] == "command_execution")["status"] == "completed"


def test_declining_keeps_the_command_from_running(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), approval_mode="ask")
    bg = start_turn(client, h, s["id"], "run a command")
    asked = wait_for(has_event(s["id"], "approval.requested"), what="the question").payload
    client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "decline"}, headers=h)
    bg.join()
    assert next(e.payload["item"] for e in events(s["id"]) if e.kind == "item.completed" and e.payload["item"]["type"] == "command_execution")["status"] == "declined"


def test_a_file_change_waits_for_approval_and_its_diff_is_kept(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), approval_mode="ask")
    bg = start_turn(client, h, s["id"], "patch this")
    asked = wait_for(has_event(s["id"], "approval.requested"), what="the question").payload
    assert asked["approval"]["kind"] == "file"
    client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "accept_session"}, headers=h)
    bg.join()
    got = {e.kind: e for e in events(s["id"])}
    assert "+++ b/hello.txt" in got["turn.diff"].payload["diff"]
    change = next(e.payload["item"] for e in events(s["id"]) if e.kind == "item.completed" and e.payload["item"]["type"] == "file_change")
    assert change["changes"][0]["path"] == "hello.txt" and change["changes"][0]["diff"] == "hi\nthere\n"


def test_the_agent_can_ask_a_question_and_the_answer_reaches_it(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "ask me")
    asked = wait_for(has_event(s["id"], "approval.requested"), what="the question").payload
    assert asked["approval"]["kind"] == "input" and asked["approval"]["questions"][0]["options"][1]["label"] == "синий"
    r = client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "answer", "answers": {"color": "синий"}}, headers=h)
    assert r.status_code == 204
    bg.join()
    assert any(e.kind == "item.completed" and e.payload["item"].get("text") == "выбрано: синий" for e in events(s["id"]))


def test_a_wrong_or_late_answer_is_refused(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), approval_mode="ask")
    assert client.post(f"/api/agent/sessions/{s['id']}/approvals/1", json={"decision": "accept"}, headers=h).status_code == 404
    assert client.post(f"/api/agent/sessions/{s['id']}/approvals/1", json={"decision": "maybe"}, headers=h).status_code == 422
    bg = start_turn(client, h, s["id"], "run a command")
    asked = wait_for(has_event(s["id"], "approval.requested"), what="the question").payload
    assert client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "answer", "answers": {"a": "b"}}, headers=h).status_code == 422
    client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "accept"}, headers=h)
    bg.join()
    assert client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "accept"}, headers=h).status_code == 404


# ── steering and stopping ───────────────────────────────────────────────────

def test_an_instruction_can_be_added_to_the_turn_that_is_running(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "slow")
    wait_for(has_event(s["id"], "turn.started"), what="the turn")
    r = send(client, h, s["id"], "и ещё ура", "steer")
    assert r.status_code == 200 and r.json()["status"] == "running"
    bg.join()
    got = events(s["id"])
    assert [e.payload for e in got if e.kind == "user"] == [{"text": "slow"}, {"text": "и ещё ура", "steer": True}]
    assert next(e.payload["item"]["text"] for e in got if e.kind == "item.completed").endswith("(учёл: и ещё ура)")


def test_steering_needs_a_running_turn(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert send(client, h, s["id"], "x", "steer").status_code == 409
    assert send(client, h, s["id"], "   ", "steer").status_code == 422


def test_stop_ends_the_turn_and_says_so(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "slow")
    wait_for(has_event(s["id"], "turn.started"), what="the turn")
    assert client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h).json()["cancel_requested"] is True
    bg.join()
    done = load(s["id"])
    assert done.status == AgentSessionStatus.idle and done.last_error is None and done.cancel_requested is False
    assert kinds_of(s["id"])[-1] == "turn.stopped"
    send(client, h, s["id"], "hello")
    assert wait_idle(s["id"]).last_error is None


# ── settings of the session ─────────────────────────────────────────────────

def test_the_settings_can_be_changed_between_messages(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    first = report(client, h, s["id"])
    assert first["seen"]["approvalPolicy"] == "never" and first["seen"].get("developerInstructions") is None
    r = client.patch(f"/api/agent/sessions/{s['id']}", json={"instructions": " Отвечай по-русски. ", "reasoning_effort": "high", "approval_mode": "ask", "title": "Новое имя"}, headers=h)
    assert r.status_code == 200 and r.json()["instructions"] == "Отвечай по-русски." and r.json()["reasoning_effort"] == "high" and r.json()["title"] == "Новое имя"
    assert load(s["id"]).thread_instructions is None  # the conversation does not have them yet
    second = report(client, h, s["id"])
    assert second["seen"]["effort"] == "high" and second["seen"]["approvalPolicy"] == "untrusted"
    # Codex ignores new instructions on a thread that exists: they go inside the message, and nothing is restarted
    assert "Отвечай по-русски." in second["seen"]["lastPrompt"] and second["seen"]["lastPrompt"].endswith("report") and second["pid"] == first["pid"]
    assert load(s["id"]).thread_instructions == "Отвечай по-русски."
    third = report(client, h, s["id"])
    assert third["seen"]["lastPrompt"] == "report"  # said once: the conversation has it now
    cleared = client.patch(f"/api/agent/sessions/{s['id']}", json={"instructions": "", "reasoning_effort": ""}, headers=h).json()
    assert cleared["instructions"] is None and cleared["reasoning_effort"] is None
    assert "прежние свои инструкции больше не действуют" in report(client, h, s["id"])["seen"]["lastPrompt"] and load(s["id"]).thread_instructions is None


def test_instructions_given_when_the_session_is_created_are_in_the_thread_from_its_start(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), instructions="С самого начала.")
    info = report(client, h, s["id"])
    assert info["seen"]["developerInstructions"] == "С самого начала." and info["seen"]["lastPrompt"] == "report"
    assert load(s["id"]).thread_instructions == "С самого начала."


def test_effort_and_approval_changes_do_not_restart_the_process(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    first = report(client, h, s["id"])
    client.patch(f"/api/agent/sessions/{s['id']}", json={"reasoning_effort": "low", "approval_mode": "ask"}, headers=h)
    second = report(client, h, s["id"])
    assert first["pid"] == second["pid"] and second["seen"]["effort"] == "low" and second["seen"]["approvalPolicy"] == "untrusted"


@pytest.mark.parametrize("body", [{"reasoning_effort": "extreme"}, {"approval_mode": "yolo"}, {"instructions": "x" * 20_001}, {"title": ""}])
def test_invalid_settings_are_refused(client, wired, body):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert client.patch(f"/api/agent/sessions/{s['id']}", json=body, headers=h).status_code == 422


def test_settings_can_be_given_when_the_session_is_created(client, wired):
    user, h = op_user(client)
    r = client.post("/api/agent/sessions", json={"llm_profile_id": openai_profile(user.id).id, "approval_mode": "yolo"}, headers=h)
    assert r.status_code == 422
    s = new_session(client, h, openai_profile(user.id, "ok"), instructions="  ", reasoning_effort="")
    assert s["instructions"] is None and s["reasoning_effort"] is None and s["approval_mode"] == "auto"


# ── compress, review, a command of your own, undo ─────────────────────────────

def act(client, headers, session_id: int, **body):
    return client.post(f"/api/agent/sessions/{session_id}/actions", json=body, headers=headers)


def test_the_conversation_can_be_compressed(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "hello")
    wait_idle(s["id"])
    assert act(client, h, s["id"], action="compact").status_code == 202
    wait_idle(s["id"])
    got = events(s["id"])
    assert got[-4].kind == "action" and got[-4].payload == {"action": "compact"}
    assert any(e.kind == "item.completed" and e.payload["item"]["type"] == "context_compaction" for e in got)


def test_the_user_can_run_a_command_in_the_session(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert act(client, h, s["id"], action="shell").status_code == 422 and act(client, h, s["id"], action="shell", command="  ").status_code == 422
    assert act(client, h, s["id"], action="shell", command="ls -la").status_code == 202
    wait_idle(s["id"])
    got = events(s["id"])
    assert got[0].kind == "action" and got[0].payload == {"action": "shell", "command": "ls -la"}
    item = next(e.payload["item"] for e in got if e.kind == "item.completed")
    assert item["source"] == "userShell" and item["aggregated_output"] == "ran: ls -la\n"


def test_the_changes_can_be_reviewed(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert act(client, h, s["id"], action="review").status_code == 202
    wait_idle(s["id"])
    assert events(s["id"])[0].payload == {"action": "review", "target": {"type": "uncommittedChanges"}}
    reviews = [e.payload["item"] for e in events(s["id"]) if e.kind == "item.completed" and e.payload["item"]["type"] == "review_mode"]
    assert [r["entered"] for r in reviews] == [True, False]
    assert act(client, h, s["id"], action="review", target={"type": "baseBranch", "branch": "--bad"}).status_code in (202, 502, 422)  # refused by agentd or run: never a crash
    wait_idle(s["id"])


def test_the_last_turn_can_be_undone_one_after_another(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert act(client, h, s["id"], action="revert").status_code == 409  # nothing to undo yet
    send(client, h, s["id"], "one")
    wait_idle(s["id"])
    send(client, h, s["id"], "two")
    wait_idle(s["id"])
    turns = [e.payload["turn_id"] for e in events(s["id"]) if e.kind == "turn.started"]
    assert len(turns) == 2
    assert act(client, h, s["id"], action="revert").status_code == 202
    wait_idle(s["id"])
    assert [e.payload for e in events(s["id"]) if e.kind == "thread.reverted"] == [{"turn_id": turns[1]}]
    assert act(client, h, s["id"], action="revert").status_code == 202
    wait_idle(s["id"])
    assert [e.payload["turn_id"] for e in events(s["id"]) if e.kind == "thread.reverted"] == [turns[1], turns[0]]
    assert act(client, h, s["id"], action="revert").status_code == 409  # everything is undone


def test_nothing_can_be_started_while_a_turn_runs(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "slow")
    wait_for(has_event(s["id"], "turn.started"), what="the turn")
    for body in ({"action": "compact"}, {"action": "shell", "command": "ls"}, {"action": "review"}, {"action": "revert"}):
        assert act(client, h, s["id"], **body).status_code == 409
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()


# ── a copy of the session ──────────────────────────────────────────────────────

def test_a_fork_has_the_history_the_files_and_the_settings(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), instructions="Кратко.", approval_mode="ask")
    bg = start_turn(client, h, s["id"], "patch this")
    asked = wait_for(has_event(s["id"], "approval.requested"), what="the question").payload
    client.post(f"/api/agent/sessions/{s['id']}/approvals/{asked['request_id']}", json={"decision": "accept"}, headers=h)
    bg.join()
    wait_idle(s["id"])
    copy = client.post(f"/api/agent/sessions/{s['id']}/fork", headers=h)
    assert copy.status_code == 201, copy.text
    c = copy.json()
    assert c["id"] != s["id"] and c["title"].endswith("(копия)") and c["instructions"] == "Кратко." and c["approval_mode"] == "ask" and c["status"] == "idle"
    assert [(e.seq, e.kind) for e in events(c["id"])] == [(e.seq, e.kind) for e in events(s["id"])]
    assert load(c["id"]).thread_id == load(s["id"]).thread_id and load(c["id"]).key != load(s["id"]).key
    assert load(c["id"]).thread_instructions == load(s["id"]).thread_instructions == "Кратко."
    listing = client.get(f"/api/agent/sessions/{c['id']}/files", headers=h).json()
    assert "hello.txt" in [e["name"] for e in listing["entries"]]
    # the copy goes on from the same conversation, and the original is untouched
    info = report(client, h, c["id"])
    assert info["seen"]["method"] == "thread/resume" and info["cwd"].endswith(load(c["id"]).key + "/work")
    assert len(events(c["id"])) > len(events(s["id"]))


def test_a_running_session_cannot_be_forked(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = start_turn(client, h, s["id"], "slow")
    wait_for(has_event(s["id"], "turn.started"), what="the turn")
    assert client.post(f"/api/agent/sessions/{s['id']}/fork", headers=h).status_code == 409
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()


def test_a_fork_counts_against_the_limit_of_sessions(client, wired, monkeypatch):
    monkeypatch.setattr(settings, "max_agent_sessions_per_user", 1)
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "hello")
    wait_idle(s["id"])
    assert client.post(f"/api/agent/sessions/{s['id']}/fork", headers=h).status_code == 409


def test_deleting_removes_the_history_and_the_files(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    send(client, h, s["id"], "patch this")
    wait_idle(s["id"])
    key = load(s["id"]).key
    assert (wired.module.DATA_DIR / key).is_dir()
    assert client.delete(f"/api/agent/sessions/{s['id']}", headers=h).status_code == 204
    assert not (wired.module.DATA_DIR / key).exists() and events(s["id"]) == []


# ── the session's files ──────────────────────────────────────────────────────

def test_files_can_be_uploaded_listed_read_downloaded_and_zipped(client, wired):
    import io
    import zipfile

    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    base = f"/api/agent/sessions/{s['id']}/files"
    r = client.put(f"{base}?path=docs/a.txt", content=b"hello\nworld", headers=h)
    assert r.status_code == 200 and r.json() == {"path": "docs/a.txt", "size": 11}
    assert [e["name"] for e in client.get(base, headers=h).json()["entries"]] == ["docs"]
    inner = client.get(base, params={"path": "docs"}, headers=h).json()
    assert inner["path"] == "docs" and inner["entries"][0]["name"] == "a.txt"
    assert client.get(f"{base}/content", params={"path": "docs/a.txt"}, headers=h).json()["text"] == "hello\nworld"
    download = client.get(f"{base}/download", params={"path": "docs/a.txt"}, headers=h)
    assert download.status_code == 200 and download.content == b"hello\nworld" and "a.txt" in download.headers["content-disposition"]
    archive = client.get(f"{base}/archive", headers=h)
    assert archive.status_code == 200 and "docs/a.txt" in zipfile.ZipFile(io.BytesIO(archive.content)).namelist()


def test_the_files_endpoints_pass_on_the_containers_refusals(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    base = f"/api/agent/sessions/{s['id']}/files"
    assert client.get(f"{base}/content", params={"path": "../x"}, headers=h).status_code == 400
    assert client.get(f"{base}/content", params={"path": "missing"}, headers=h).status_code == 404
    assert client.get(f"{base}/download", params={"path": "missing"}, headers=h).status_code == 404
    assert client.put(f"{base}?path=/etc/passwd", content=b"x", headers=h).status_code == 400
    assert client.post(f"{base}/clone", json={"url": "git@github.com:o/r.git"}, headers=h).status_code == 422
    assert client.post(f"{base}/clone", json={"url": ""}, headers=h).status_code == 422


def test_files_are_off_without_a_token_and_report_a_missing_container(client, wired, monkeypatch):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    base = f"/api/agent/sessions/{s['id']}/files"
    monkeypatch.setattr(settings, "agent_url", "http://127.0.0.1:1")
    assert client.get(base, headers=h).status_code == 502 and client.get(f"{base}/archive", headers=h).status_code == 502
    assert client.put(f"{base}?path=a", content=b"x", headers=h).status_code == 502
    monkeypatch.setattr(settings, "agent_token", "")
    assert client.get(base, headers=h).status_code == 503


# ── «Разобрать в агенте» ──────────────────────────────────────────────────────

def scan_with_results(user_id: int, **extra):
    from pathlib import Path

    from app.services.scan_files import scan_dir

    scan = make_scan(user_id, make_runner().id, status=ScanStatus.succeeded, targets=["https://shop.example"], instruction="только оплата", **extra)
    run = scan_dir(scan.id) / "strix_runs" / "r1"
    (run / "vulnerabilities").mkdir(parents=True)
    (run / "run.json").write_text("{}")
    (run / "penetration_test_report.md").write_text("# Отчёт\nНайдена SQL-инъекция")
    (run / "vulnerabilities.json").write_text("[]")
    (run / "vulnerabilities" / "vuln-1.md").write_text("# SQLi in /pay")
    with SessionLocal() as db:
        db.add(Finding(scan_id=scan.id, vuln_id="vuln-1", title="SQL-инъекция в /pay", severity="high", target="https://shop.example", endpoint="/pay", method="POST", data={"poc": "' OR 1=1"}))
        db.commit()
    return scan


def test_a_scans_results_become_the_start_of_a_session(client, wired):
    user, h = op_user(client)
    scan = scan_with_results(user.id)
    profile = openai_profile(user.id, models=["gpt-5", "o3"])
    r = client.post(f"/api/agent/from-scan/{scan.id}", json={"llm_profile_id": profile.id, "llm_model": "o3"}, headers=h)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["session"]["title"].startswith(f"Скан #{scan.id}: https://shop.example") and body["session"]["llm_model"] == "o3" and body["files"] >= 5
    assert str(scan.id) in body["draft"] and "scan/README.md" in body["draft"] and "Находок: 1" in body["draft"]
    base = f"/api/agent/sessions/{body['session']['id']}/files"
    names = [e["name"] for e in client.get(base, params={"path": "scan"}, headers=h).json()["entries"]]
    assert {"README.md", "findings.json", "report.md", "vulnerabilities.json", "vulnerabilities"} <= set(names)
    readme = client.get(f"{base}/content", params={"path": "scan/README.md"}, headers=h).json()["text"]
    assert "https://shop.example" in readme and "только оплата" in readme
    findings = json.loads(client.get(f"{base}/content", params={"path": "scan/findings.json"}, headers=h).json()["text"])
    assert findings[0]["title"] == "SQL-инъекция в /pay" and findings[0]["severity"] == "high" and findings[0]["details"] == {"poc": "' OR 1=1"}
    assert "SQL-инъекция" in client.get(f"{base}/content", params={"path": "scan/report.md"}, headers=h).json()["text"]
    assert "SQLi in /pay" in client.get(f"{base}/content", params={"path": "scan/vulnerabilities/vuln-1.md"}, headers=h).json()["text"]


def test_a_scan_without_files_on_disk_still_gives_its_stored_findings(client, wired):
    user, h = op_user(client)
    scan = make_scan(user.id, make_runner().id, status=ScanStatus.succeeded)
    r = client.post(f"/api/agent/from-scan/{scan.id}", json={"llm_profile_id": openai_profile(user.id).id}, headers=h)
    assert r.status_code == 201 and r.json()["files"] == 2 and "Находок: 0" in r.json()["draft"]


def test_scans_of_other_people_are_not_available_to_an_operator_but_to_an_admin(client, wired):
    owner, _ = op_user(client, "owner@example.com")
    scan = scan_with_results(owner.id)
    stranger, hs = op_user(client, "stranger@example.com")
    assert client.post(f"/api/agent/from-scan/{scan.id}", json={"llm_profile_id": openai_profile(stranger.id).id}, headers=hs).status_code == 404
    admin, ha = op_user(client, "boss@example.com", Role.admin)
    assert client.post(f"/api/agent/from-scan/{scan.id}", json={"llm_profile_id": openai_profile(admin.id).id}, headers=ha).status_code == 201


def test_from_scan_checks_the_profile_the_model_and_the_scan(client, wired):
    user, h = op_user(client)
    scan = make_scan(user.id, make_runner().id, status=ScanStatus.succeeded)
    assert client.post(f"/api/agent/from-scan/{scan.id}", json={"llm_profile_id": make_profile(user.id).id}, headers=h).status_code == 422  # Claude
    assert client.post(f"/api/agent/from-scan/{scan.id}", json={"llm_profile_id": openai_profile(user.id).id, "llm_model": "nope"}, headers=h).status_code == 422
    assert client.post("/api/agent/from-scan/9999", json={"llm_profile_id": openai_profile(user.id, "x").id}, headers=h).status_code == 404
    assert client.get("/api/agent/sessions", headers=h).json() == []  # nothing was left half-made


def test_from_scan_is_closed_to_viewers_and_when_the_agent_is_off(client, wired, viewer, monkeypatch):
    assert client.post("/api/agent/from-scan/1", json={"llm_profile_id": 1}, headers=viewer).status_code == 403
    user, h = op_user(client)
    monkeypatch.setattr(settings, "agent_token", "")
    assert client.post("/api/agent/from-scan/1", json={"llm_profile_id": 1}, headers=h).status_code == 503


# ── gateways ────────────────────────────────────────────────────────────────

FUNCTION_ONLY = ["-c", 'web_search="disabled"', "--disable", "multi_agent", "--disable", "image_generation", "--disable", "goals"]


def has_run(argv: list[str], run: list[str]) -> bool:
    return any(argv[i:i + len(run)] == run for i in range(len(argv)))


def provider_arg(argv: list[str]) -> str:
    return next(a for a in argv if a.startswith("model_providers.oreshnik="))


def test_a_gateway_gets_the_full_tool_set_by_default_but_still_goes_through_the_proxy(client, wired):
    # By default every profile is offered the full Codex tool set, like the stock CLI (a gateway that refuses is downgraded per session
    # at run time). A gateway still goes through the usage-fixing proxy.
    user, h = op_user(client)
    argv = report(client, h, new_session(client, h, custom_gateway(user.id))["id"])["argv"]
    assert "multi_agent" not in argv and 'web_search="disabled"' not in argv
    assert f'base_url = "http://127.0.0.1:{wired.port}/compat/' in provider_arg(argv) and "gw.internal" not in provider_arg(argv)


def test_openai_itself_keeps_all_tools_and_is_not_proxied(client, wired):
    user, h = op_user(client)
    argv = report(client, h, new_session(client, h, openai_profile(user.id))["id"])["argv"]
    assert "multi_agent" not in argv and 'web_search="disabled"' not in argv and 'base_url = "https://api.openai.com/v1"' in provider_arg(argv)


def test_the_settings_override_the_automatic_choices(client, wired, monkeypatch):
    user, h = op_user(client)
    monkeypatch.setattr(settings, "agent_tools", "functions")
    assert has_run(report(client, h, new_session(client, h, openai_profile(user.id, "a"))["id"])["argv"], FUNCTION_ONLY)
    monkeypatch.setattr(settings, "agent_tools", "full")
    monkeypatch.setattr(settings, "agent_response_fix", False)
    argv = report(client, h, new_session(client, h, custom_gateway(user.id))["id"])["argv"]
    assert "multi_agent" not in argv and 'base_url = "http://gw.internal/v1"' in provider_arg(argv)


def test_agent_tools_setting_is_validated():
    from pydantic import ValidationError

    from app.core.config import Settings

    assert Settings(_env_file=None).agent_tools == "auto"
    assert Settings(_env_file=None, agent_tools=" Functions ").agent_tools == "functions"
    with pytest.raises(ValidationError, match="AGENT_TOOLS"):
        Settings(_env_file=None, agent_tools="some")


# ── health ────────────────────────────────────────────────────────────────────

def test_the_panel_shows_why_codex_does_not_start(client, wired, tmp_path, monkeypatch):
    path = tmp_path / "codex"
    path.write_text("#!/bin/sh\necho 'Missing optional dependency @openai/codex-linux-x64' >&2\nexit 1\n")
    path.chmod(0o755)
    monkeypatch.setattr(wired.module, "CODEX_BIN", str(path))
    health = agent_service.agent_health(1)
    assert health["ok"] is False and "не запускается" in health["detail"] and "Missing optional dependency" in health["detail"]


def test_the_panel_says_the_agent_is_fine_when_codex_starts(client, wired, tmp_path, monkeypatch):
    path = tmp_path / "codex"
    path.write_text("#!/bin/sh\necho codex-cli 0.169.0\n")
    path.chmod(0o755)
    monkeypatch.setattr(wired.module, "CODEX_BIN", str(path))
    assert agent_service.agent_health(1) == {"ok": True, "detail": "на связи"}


# ── context and spend ────────────────────────────────────────────────────────

def test_the_session_knows_how_full_the_context_is_and_what_it_has_spent(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert (s["context_used"], s["context_window"], s["tokens_in"], s["tokens_out"]) == (None, None, 0, 0)
    send(client, h, s["id"], "hello")
    wait_idle(s["id"])
    one = client.get(f"/api/agent/sessions/{s['id']}", headers=h).json()
    assert one["context_used"] == 62 and one["context_window"] == 258400 and one["context_window_known"] is True
    assert one["tokens_in"] > 0 and one["tokens_out"] > 0
    send(client, h, s["id"], "hello")
    wait_idle(s["id"])
    two = client.get(f"/api/agent/sessions/{s['id']}", headers=h).json()
    assert two["tokens_in"] > one["tokens_in"] and two["tokens_out"] > one["tokens_out"]  # the total grows, turn by turn
    assert events(s["id"])[-1].payload["context"] == {"used": 62, "window": 258400, "window_known": True}


def test_a_window_codex_only_assumes_is_marked(client, wired):
    user, h = op_user(client)
    with SessionLocal() as db:
        p = LLMProfile(user_id=user.id, name="unk", provider=Provider.custom, model="unknown-model", base_url="http://gw.internal/v1", api_key_enc=encrypt("k" * 20), api_key_hint="…kkkk")
        db.add(p)
        db.commit()
        db.refresh(p)
    s = new_session(client, h, p)
    send(client, h, s["id"], "hello")
    wait_idle(s["id"])
    assert client.get(f"/api/agent/sessions/{s['id']}", headers=h).json()["context_window_known"] is False


# ── web search ────────────────────────────────────────────────────────────────

def test_web_search_is_a_setting_of_the_session(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert s["web_search"] == "auto" and 'web_search="disabled"' not in report(client, h, s["id"])["argv"]
    assert client.patch(f"/api/agent/sessions/{s['id']}", json={"web_search": "off"}, headers=h).json()["web_search"] == "off"
    assert 'web_search="disabled"' in report(client, h, s["id"])["argv"]
    gw = new_session(client, h, custom_gateway(user.id), web_search="on")
    assert 'web_search="disabled"' not in report(client, h, gw["id"])["argv"]  # the user insisted: the gateway gets the tool
    assert client.patch(f"/api/agent/sessions/{s['id']}", json={"web_search": "maybe"}, headers=h).status_code == 422
    assert client.post("/api/agent/sessions", json={"llm_profile_id": openai_profile(user.id, "x").id, "web_search": "maybe"}, headers=h).status_code == 422


# ── goals ───────────────────────────────────────────────────────────────────

def goal(client, headers, session_id: int, **body):
    return client.post(f"/api/agent/sessions/{session_id}/actions", json={"action": "goal", **body}, headers=headers)


def session_json(client, headers, session_id: int) -> dict:
    return client.get(f"/api/agent/sessions/{session_id}", headers=headers).json()


def test_a_goal_makes_the_agent_work_turn_after_turn_until_it_is_reached(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert goal(client, h, s["id"], objective="довести тесты до зелёного", token_budget=100_000).status_code == 202
    done = wait_idle(s["id"])
    assert done.last_error is None and done.goal["status"] == "complete" and done.goal["objective"] == "довести тесты до зелёного" and done.goal["tokens_used"] == 186
    got = events(s["id"])
    assert got[0].kind == "action" and got[0].payload == {"action": "goal", "objective": "довести тесты до зелёного", "token_budget": 100_000}
    assert [e.payload["item"]["text"] for e in got if e.kind == "item.completed"] == ["шаг 1 к цели", "шаг 2 к цели", "шаг 3 к цели"]
    assert [e.payload["goal"]["status"] for e in got if e.kind == "goal.updated"] == ["active", "complete"]  # a line when it changes, not after every turn
    assert sum(1 for e in got if e.kind == "turn.completed") == 3 and done.tokens_out == 36  # every self-started turn is counted


def test_a_goal_needs_an_objective_and_a_budget_within_the_ceiling(client, wired, monkeypatch):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert goal(client, h, s["id"]).status_code == 422                                           # nothing to resume, nothing typed
    assert goal(client, h, s["id"], objective="цель").status_code == 422                         # no budget
    assert goal(client, h, s["id"], objective="цель", token_budget=500).status_code == 422       # absurdly small
    monkeypatch.setattr(settings, "agent_goal_max_tokens", 50_000)
    r = goal(client, h, s["id"], objective="цель", token_budget=60_000)
    assert r.status_code == 422 and "не больше 50000" in r.json()["detail"]
    assert events(s["id"]) == [] and load(s["id"]).status == AgentSessionStatus.idle
    assert client.post(f"/api/agent/sessions/{s['id']}/actions", json={"action": "goal_clear"}, headers=h).status_code == 409


def test_a_goal_stops_at_its_budget(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    goal(client, h, s["id"], objective="работай forever", token_budget=10_000)
    done = wait_idle(s["id"], timeout=120)
    assert done.goal["status"] == "budgetLimited" and done.goal["tokens_used"] >= 10_000 and done.last_error is None


def test_stop_pauses_the_goal_and_it_can_be_set_going_again_or_cleared(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    bg = Bg(lambda: goal(client, h, s["id"], objective="работай forever", token_budget=1_000_000))
    wait_for(lambda: any(e.kind == "item.completed" for e in events(s["id"])), what="the first step")
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    bg.join()
    paused = wait_idle(s["id"])
    assert paused.goal["status"] == "paused" and kinds_of(s["id"])[-1] == "turn.stopped"
    steps = sum(1 for e in events(s["id"]) if e.kind == "item.completed")
    time.sleep(1.2)
    assert sum(1 for e in events(s["id"]) if e.kind == "item.completed") == steps and load(s["id"]).status == AgentSessionStatus.idle  # it does not go on by itself

    again = Bg(lambda: goal(client, h, s["id"]))  # no text: the same goal, going again
    wait_for(lambda: sum(1 for e in events(s["id"]) if e.kind == "item.completed") > steps, what="another step")
    client.post(f"/api/agent/sessions/{s['id']}/stop", headers=h)
    again.join()
    wait_idle(s["id"])
    assert [e.payload for e in events(s["id"]) if e.kind == "action"][-1] == {"action": "goal", "resume": True}

    assert client.post(f"/api/agent/sessions/{s['id']}/actions", json={"action": "goal_clear"}, headers=h).status_code == 202
    cleared = wait_idle(s["id"])
    assert cleared.goal is None and "goal.cleared" in kinds_of(s["id"])


def test_a_reached_goal_cannot_be_resumed(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    goal(client, h, s["id"], objective="цель", token_budget=100_000)
    wait_idle(s["id"])
    assert goal(client, h, s["id"]).status_code == 409


def test_codexs_goal_feature_is_on_only_for_a_session_that_has_a_goal(client, wired):
    """Otherwise the model could set itself a goal and Codex would go on working with nobody watching."""
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id))
    assert report(client, h, s["id"])["argv"][-2:] == ["--disable", "goals"]
    goal(client, h, s["id"], objective="цель", token_budget=100_000)
    wait_idle(s["id"])
    assert "goals" not in report(client, h, s["id"])["argv"]
    assert load(s["id"]).goal["status"] == "complete"  # an ordinary message does not wake a goal that is over


def test_a_fork_keeps_the_goal_the_web_search_choice_and_the_context(client, wired):
    user, h = op_user(client)
    s = new_session(client, h, openai_profile(user.id), web_search="off")
    goal(client, h, s["id"], objective="цель", token_budget=100_000)
    wait_idle(s["id"])
    c = client.post(f"/api/agent/sessions/{s['id']}/fork", headers=h).json()
    assert c["web_search"] == "off" and c["goal"]["status"] == "complete" and c["context_used"] == 62


# ── the agent is told which ports the panel forwards ────────────────────────

def test_the_note_names_the_forwarded_range_or_says_there_is_none(monkeypatch):
    monkeypatch.setattr(settings, "agent_listener_ports", "4444-4450")
    # Self-listener on: the agent is told it opens the port itself with the helper command.
    monkeypatch.setattr(settings, "agent_listener_self", True)
    on = REAL_LISTENER_NOTE()
    assert "4444–4450" in on and "0.0.0.0" in on and "oreshnik-listen" in on
    # Self-listener off: the agent must ask the user to open it in the session settings.
    monkeypatch.setattr(settings, "agent_listener_self", False)
    note = REAL_LISTENER_NOTE()
    assert "4444–4450" in note and "0.0.0.0" in note and "настройках сессии" in note and "oreshnik-listen" not in note
    monkeypatch.setattr(settings, "agent_listener_ports", "4444-4444")
    assert "диапазона 4444 " in REAL_LISTENER_NOTE()  # one port is not written as a range
    monkeypatch.setattr(settings, "agent_listener_ports", "")
    off = REAL_LISTENER_NOTE()
    assert "проброс портов выключен" in off and "4444" not in off and "Не предлагай открыть" in off


def test_the_note_follows_the_users_own_instructions(monkeypatch):
    monkeypatch.setattr(agent_service, "listener_note", lambda: "NOTE")
    assert agent_service.effective_instructions(" Кратко. ") == "Кратко.\n\nNOTE"
    assert agent_service.effective_instructions(None) == "NOTE" and agent_service.effective_instructions("") == "NOTE"
    monkeypatch.setattr(agent_service, "listener_note", lambda: "")
    assert agent_service.effective_instructions("Кратко.") == "Кратко." and agent_service.effective_instructions(None) == ""


def test_a_new_conversation_starts_with_the_note_and_an_old_one_is_told_once(client, wired, monkeypatch):
    monkeypatch.setattr(settings, "agent_listener_ports", "4444-4450")
    user, h = op_user(client)
    profile = openai_profile(user.id)
    old = new_session(client, h, profile, instructions="Кратко.")
    assert report(client, h, old["id"])["seen"]["developerInstructions"] == "Кратко."  # began before the panel had the note

    monkeypatch.setattr(agent_service, "listener_note", REAL_LISTENER_NOTE)
    told = report(client, h, old["id"])["seen"]["lastPrompt"]
    assert "4444–4450" in told and "Кратко." in told and told.endswith("report")  # handed over inside its next message
    assert report(client, h, old["id"])["seen"]["lastPrompt"] == "report"  # and only once
    assert client.get(f"/api/agent/sessions/{old['id']}", headers=h).json()["instructions"] == "Кратко."  # the user's own are not rewritten

    fresh = new_session(client, h, profile)
    seen = report(client, h, fresh["id"])["seen"]
    assert "4444–4450" in seen["developerInstructions"] and seen["lastPrompt"] == "report"


def test_a_gateway_refusing_other_tools_switches_the_session_to_functions_and_asks_again(client, monkeypatch):
    """«This endpoint supports function tools only»: seen when Codex offered web search or sub-agents to a gateway (web search «Включён»,
    AGENT_TOOLS=full, an OpenAI profile). The session is switched to plain functions for good and the turn is asked again, once."""
    user, h = op_user(client)
    profile = openai_profile(user.id)
    with SessionLocal() as db:
        s = AgentSession(user_id=user.id, title="t", llm_profile_id=profile.id, web_search="on")
        db.add(s)
        db.commit()
        sid = s.id
    calls: list[dict] = []
    refusal = '{"error":{"message":"This endpoint supports function tools only","type":"invalid_request_error"}}'

    def fake_stream(**kw):
        calls.append(kw)
        if len(calls) == 1:
            yield {"type": "turn.completed", "status": "failed", "error": refusal, "usage": {"input_tokens": 10, "output_tokens": 0}}
        else:
            yield {"type": "turn.completed", "status": "completed", "usage": {"input_tokens": 10, "output_tokens": 5}}

    monkeypatch.setattr(agent_service, "stream_turn", fake_stream)
    agent_service.run_turn(SessionLocal, sid, "привет")
    assert [(c["function_tools_only"], c["web_search"]) for c in calls] == [(False, "on"), (True, "on")]  # web search kept; only sub-agents dropped
    with SessionLocal() as db:
        s = db.get(AgentSession, sid)
        assert s.functions_only and s.last_error is None
        kinds = [e.kind for e in db.query(AgentEvent).filter(AgentEvent.session_id == sid).order_by(AgentEvent.seq)]
    assert kinds == ["turn.completed", "turn.notice", "turn.completed"]

    calls.clear()
    agent_service.run_turn(SessionLocal, sid, "ещё")                     # the next turn starts with plain functions right away
    assert [(c["function_tools_only"], c["web_search"]) for c in calls] == [(True, "on")]

    # a gateway that refuses even plain functions: asked once more, never in a loop, and the error says what to do
    def always_refuse(**kw):
        calls.append(kw)
        yield {"type": "turn.completed", "status": "failed", "error": refusal}

    calls.clear()
    monkeypatch.setattr(agent_service, "stream_turn", always_refuse)
    agent_service.run_turn(SessionLocal, sid, "и ещё")
    assert len(calls) == 1
    with SessionLocal() as db:
        assert "Какие инструменты видит модель" in db.get(AgentSession, sid).last_error


def test_a_refusal_shown_only_as_a_feed_item_still_triggers_the_retry(client, monkeypatch):
    """The real gateway case: the "function tools only" text arrives as a feed error item (Codex retries it on its own and then ends
    the turn with a generic "stream disconnected" that has no such text). The switch to functions must fire on the feed item too."""
    user, h = op_user(client)
    profile = openai_profile(user.id)
    with SessionLocal() as db:
        s = AgentSession(user_id=user.id, title="t", llm_profile_id=profile.id, web_search="on")
        db.add(s)
        db.commit()
        sid = s.id
    calls: list[dict] = []
    refusal = '{"error":{"message":"This endpoint supports function tools only","type":"invalid_request_error"}}'

    def fake_stream(**kw):
        calls.append(kw)
        if len(calls) == 1:
            # exactly what agentd emits: the refusal as a feed item, then the turn fails with an unrelated message
            yield {"type": "item.completed", "item": {"id": "", "type": "error", "message": refusal}}
            yield {"type": "turn.completed", "status": "failed", "error": "stream disconnected before completion: error sending request"}
        else:
            yield {"type": "turn.completed", "status": "completed", "usage": {"input_tokens": 10, "output_tokens": 5}}

    monkeypatch.setattr(agent_service, "stream_turn", fake_stream)
    agent_service.run_turn(SessionLocal, sid, "сделай разведку")
    assert [(c["function_tools_only"], c["web_search"]) for c in calls] == [(False, "on"), (True, "on")]  # web search kept; only sub-agents dropped  # retried in functions mode
    with SessionLocal() as db:
        s = db.get(AgentSession, sid)
        assert s.functions_only and s.last_error is None


def test_switch_models_from_vast_to_responses_gateway_and_back(client, wired, monkeypatch):
    monkeypatch.setattr(settings, "agent_response_fix", False)
    user, headers = op_user(client)
    qwen = custom_gateway(user.id, "Vast.ai")
    fable = custom_gateway(user.id, "Fable")
    with SessionLocal() as db:
        profile = db.get(LLMProfile, qwen.id)
        profile.codex_only = True
        profile.base_url = "http://vast.internal/v1"
        profile.model = "qwen"
        profile = db.get(LLMProfile, fable.id)
        profile.base_url = "http://fable.internal/v1"
        profile.models = ["fable"]
        db.commit()

    session_id = new_session(client, headers, qwen)["id"]
    first = report(client, headers, session_id)
    initial = wait_idle(session_id)
    path = f"/api/agent/sessions/{session_id}/model"
    assert first["seen"]["model"] == "qwen" and first["seen"]["effort"] == "xhigh"
    assert client.put(path, headers=headers, json={"llm_profile_id": fable.id, "llm_model": "unknown"}).status_code == 422
    assert client.put(path, headers=headers, json={"llm_profile_id": fable.id, "llm_model": "fable"}).json()["llm_model"] == "fable"
    second = report(client, headers, session_id)
    after = wait_idle(session_id)
    assert second["seen"]["model"] == "fable" and second["seen"]["method"] == "thread/resume"
    assert second["seen"].get("effort") is None
    assert second["pid"] != first["pid"]
    assert any("http://fable.internal/v1" in arg for arg in second["argv"])
    assert initial.thread_id == after.thread_id
    assert initial.key == after.key
    assert "model.changed" in kinds_of(session_id)

    back = client.put(path, headers=headers, json={"llm_profile_id": qwen.id}).json()
    assert back["reasoning_effort"] == "xhigh" and back["context_window"] == 256_000
    third = report(client, headers, session_id)
    assert third["seen"]["model"] == "qwen" and third["seen"]["method"] == "thread/resume"
    assert wait_idle(session_id).thread_id == initial.thread_id


def test_switch_rejects_busy_session_and_foreign_profile_and_keeps_missing_thread(client, wired):
    user, headers = op_user(client)
    foreign = make_user("other@example.com")
    old = openai_profile(user.id)
    new = custom_gateway(user.id)
    session_id = new_session(client, headers, old)["id"]
    path = f"/api/agent/sessions/{session_id}/model"
    assert client.put(path, headers=headers, json={"llm_profile_id": openai_profile(foreign.id).id}).status_code == 404
    with SessionLocal() as db:
        session = db.get(AgentSession, session_id)
        session.status = AgentSessionStatus.running
        session.thread_id = "gone-thread"
        db.commit()
    assert client.put(path, headers=headers, json={"llm_profile_id": new.id}).status_code == 409
    with SessionLocal() as db:
        db.get(AgentSession, session_id).status = AgentSessionStatus.idle
        db.commit()
    assert client.put(path, headers=headers, json={"llm_profile_id": new.id}).status_code == 200
    assert send(client, headers, session_id, "continue here").status_code == 202
    after = wait_idle(session_id)
    assert after.thread_id == "gone-thread"
    assert "не смог возобновить историю" in after.last_error


def test_container_selection_is_derived_from_authenticated_owner(client, wired, monkeypatch):
    from app.services import agent_target

    first, a = op_user(client, "alice@example.com")
    second, b = op_user(client, "bob@example.com")
    one = new_session(client, a, openai_profile(first.id))
    two = new_session(client, b, openai_profile(second.id))
    selected = []

    def resolve(owner, runner_id=None):
        selected.append(owner)
        return agent_target.Target(wired.url, TOKEN)

    monkeypatch.setattr(agent_target, "resolve", resolve)
    url = f"/api/agent/sessions/{one['id']}/files"
    assert client.get(url, headers=b).status_code == 404
    assert not selected
    assert client.put(url, params={"path": "note", "user_id": second.id}, headers=a, content=b"one").status_code == 200
    assert selected == [first.id]
    send(client, b, two["id"], "hello")
    assert wait_idle(two["id"]).last_error is None
    assert selected == [first.id, second.id]


def test_broker_failure_does_not_lock_chat(client, operator, monkeypatch):
    from app.api import agent
    from app.main import app
    from fastapi.testclient import TestClient
    from kombu.exceptions import OperationalError

    monkeypatch.setattr(settings, "agent_token", TOKEN)
    user_id = client.get("/api/auth/me", headers=operator).json()["id"]
    sid = new_session(client, operator, openai_profile(user_id))["id"]
    path = f"/api/agent/sessions/{sid}"

    def offline(*args, **kwargs):
        raise OperationalError("test broker offline")

    monkeypatch.setattr(agent.agent_turn_task, "delay", offline)
    api = TestClient(app, raise_server_exceptions=False)
    first = api.post(path + "/messages", headers=operator, json={"text": "Test"})
    status = client.get(path, headers=operator).json()["status"]
    monkeypatch.setattr(agent.agent_turn_task, "delay", lambda *args: None)
    retry = api.post(path + "/messages", headers=operator, json={"text": "Retry"})
    assert first.status_code == 503 and status == "idle" and retry.status_code == 202
    assert kinds_of(sid) == ["user", "turn.error", "user"]


def test_deleted_chat_is_not_an_expired_login(client, operator, monkeypatch):
    from app.services import agent

    monkeypatch.setattr(settings, "agent_token", TOKEN)
    user_id = client.get("/api/auth/me", headers=operator).json()["id"]
    sid = new_session(client, operator, openai_profile(user_id))["id"]
    path = f"/api/agent/sessions/{sid}"
    monkeypatch.setattr(agent, "forget_session", lambda *args: None)
    assert client.delete(path, headers=operator).status_code == 204
    with client.websocket_connect(path + "/ws") as ws:
        ws.send_json({"token": operator["Authorization"].split()[1], "from": 0})
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
    assert client.get("/api/auth/me", headers=operator).status_code == 200
    assert error.value.code == 4404


def test_failed_action_cannot_run_after_retry_or_twice(client, operator, monkeypatch):
    from app.api import agent

    monkeypatch.setattr(settings, "agent_token", TOKEN)
    uid = client.get("/api/auth/me", headers=operator).json()["id"]
    sid = new_session(client, operator, openai_profile(uid))["id"]
    path = f"/api/agent/sessions/{sid}/actions"
    deliveries, turns = [], []

    def lost_ack(*args):
        deliveries.append(args)
        raise ConnectionError("lost ack")

    monkeypatch.setattr(agent.agent_turn_task, "delay", lost_ack)
    monkeypatch.setattr(agent_service, "run_turn", lambda *args: turns.append(args))
    assert client.post(path, headers=operator, json={"action": "compact"}).status_code == 503
    monkeypatch.setattr(agent.agent_turn_task, "delay", lambda *args: deliveries.append(args))
    assert client.post(path, headers=operator, json={"action": "compact"}).status_code == 202
    agent.agent_turn_task(*deliveries[0])
    assert not turns
    agent.agent_turn_task(*deliveries[1])
    agent.agent_turn_task(*deliveries[1])
    assert len(turns) == 1


def test_lost_ack_does_not_unlock_a_turn_the_worker_already_claimed(client, operator, monkeypatch):
    from app.api import agent

    monkeypatch.setattr(settings, "agent_token", TOKEN)
    uid = client.get("/api/auth/me", headers=operator).json()["id"]
    sid = new_session(client, operator, openai_profile(uid))["id"]
    path = f"/api/agent/sessions/{sid}/messages"
    turns = []

    def worker_first(*args):
        agent.agent_turn_task(*args)
        raise ConnectionError("lost ack")

    monkeypatch.setattr(agent.agent_turn_task, "delay", worker_first)
    monkeypatch.setattr(agent_service, "run_turn", lambda *args: turns.append(args))
    assert client.post(path, headers=operator, json={"text": "Test"}).status_code == 202
    assert client.post(path, headers=operator, json={"text": "Retry"}).status_code == 409
    assert len(turns) == 1 and kinds_of(sid) == ["user"]
