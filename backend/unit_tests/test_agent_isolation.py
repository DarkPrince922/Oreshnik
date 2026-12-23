from pathlib import Path
import socket
import httpx
import pytest

from app import migrate_agent
from app.services import agent_target


def seed(source, name, content):
    path = source / name
    (path / "work" / ".git").mkdir(parents=True)
    (path / "work" / ".git" / "HEAD").write_text(content)
    (path / ".codex").mkdir()
    (path / ".codex" / "history.jsonl").write_text(content)
    return path


def test_old_sessions_preserve_paths_and_private_state(tmp_path):
    old, root = tmp_path / "old", tmp_path / "new"
    root.mkdir()
    a = seed(old, "one", "alice")
    seed(old, "two", "bob")
    seed(old, "three", "also alice")
    seed(old, "unknown", "keep offline")
    (a / "work" / "link").symlink_to("../../two")
    rows = [(1, "one", "thread-a", False), (2, "two", "thread-b", False),
            (1, "three", None, False), (3, "unused", None, False)]
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(a / "sock"))
        migrate_agent.migrate(old, root, rows)
    first, second = root / "users/1", root / "users/2"
    assert {p.name for p in first.iterdir()} == {"one", "three"}
    assert {p.name for p in second.iterdir()} == {"two"}
    assert (first / "one/.codex/history.jsonl").read_text() == "alice"
    assert (second / "two/work/.git/HEAD").read_text() == "bob"
    assert (first / "one/work/link").is_symlink() and not (first / "one/work/link").exists()
    assert not (first / "one/sock").exists()
    assert (old / "unknown/.codex/history.jsonl").read_text() == "keep offline"
    (first / "one/work/.git/HEAD").write_text("new content")
    migrate_agent.migrate(old, root, rows)
    assert (first / "one/work/.git/HEAD").read_text() == "new content"
    assert (a / "work/.git/HEAD").read_text() == "alice"


def test_failed_copy_is_never_published(tmp_path, monkeypatch):
    old, root = tmp_path / "old", tmp_path / "new"
    root.mkdir()
    seed(old, "one", "secret")
    rows = [(1, "one", "t", False)]
    with monkeypatch.context() as m:
        m.setattr(migrate_agent, "digest", lambda p: old in Path(p).parents)
        with pytest.raises(OSError):
            migrate_agent.migrate(old, root, rows)
    assert not list(root.iterdir())
    migrate_agent.migrate(old, root, rows)
    assert (root / "users/1/one/.codex/history.jsonl").read_text() == "secret"


@pytest.mark.parametrize("key,busy", [("../escape", False), ("missing", False), ("link", False), ("one", True)])
def test_bad_sources_fail_closed(tmp_path, key, busy):
    seed(tmp_path, "one", "secret")
    (tmp_path / "link").symlink_to("one")
    with pytest.raises((ValueError, RuntimeError, FileNotFoundError)):
        migrate_agent.migrate(tmp_path, tmp_path, [(1, key, "thread", busy)])
    assert not (tmp_path / "users").exists()


def test_no_shared_fallback_on_manager_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_target.settings, "agent_manager_socket", str(tmp_path / "missing.sock"))
    with pytest.raises(httpx.HTTPError):
        agent_target.resolve(1)
    with pytest.raises(ValueError):
        agent_target.resolve(0)
