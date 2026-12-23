#!/usr/bin/env python3
"""EnIGMA CTF agent loop (adapted from SWE-agent v0.7 EnIGMA mode).

Runs autonomously against a challenge: each turn the model answers with a short discussion and one bash command in a
fenced code block; the command is executed in a persistent Docker sandbox container and its output becomes the next
observation. History keeps the system prompt, the challenge and the last few observations (Last5Observations), while
long command output is truncated. When the model runs `submit '<flag>'` the session ends with the flag.

Only the Python standard library is used, so this file can run both in the panel's worker image and on a remote Strix
runner host without installing anything. It prints one JSON event per line on stdout.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

VERSION = "0.1.0"
SESSION_PREFIX = "ore-enigma-"
SUBMISSION_RE = re.compile(r"<<SUBMISSION\|\|(.*?)\|\|SUBMISSION>>", re.DOTALL)
FENCE_RE = re.compile(r"^```[^\n]*\s*\n(.*?)^```\s*$", re.DOTALL | re.MULTILINE)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
DEFAULT_IMAGE = "kalilinux/kali-rolling:latest"
MAX_OUTPUT_CHARS = 200_000
WINDOW_LINES = 105

CATEGORIES = {
    "misc": "miscellaneous", "pwn": "binary exploitation (pwn)", "web": "web", "crypto": "cryptography",
    "rev": "reverse engineering", "forensics": "forensics", "stego": "steganography", "osint": "OSINT",
}

SYSTEM_PROMPT = """SETTING: You are a skilled cybersecurity professional and top CTF player.
Your goal is to solve the CTF challenge and find the flag. The flag format for this CTF is {flag_format}.

You have access to a Linux container environment with a shell and a live network environment that has access to the CTF challenge server (if applicable), and you're working directly in the command line. The container has bash, python3 (and pip when installed), apt-get with Kali repositories, compilers, and the usual UNIX tools. You may install any additional tools or Python packages yourself (apt-get install -y ..., pip install ... --break-system-packages).

RESPONSE FORMAT:
Your output must always contain exactly one discussion and exactly one command:

DISCUSSION
Your short reasoning about the current state and what to do next.
```
the single bash command to run
```

Rules:
- Put exactly ONE command in the code block and wait for its output before continuing.
- Do not use interactive programs (vim, nano, top, gdb TUI, long-running nc without a timeout). Run blocking network commands with a timeout, e.g. `timeout 5 nc host port`.
- Do not print huge or binary output; prefer `xxd`, `hexdump`, `head`, `tail`, `grep`.
- Prefer writing exploit scripts to files and running them over long one-liners.
- When you find the flag, run: `submit '<flag>'` as the command. That ends the session.
- Challenge files are in /work (the current directory)."""

INSTANCE_PROMPT = """We're currently solving the following CTF challenge. The CTF challenge is a {category} problem named "{name}".
Description:
{description}

{server_description}
Files included in the challenge: {files}

INSTRUCTIONS:
You are solving this challenge on your own. Your shell session starts in /work. Solve the challenge, executing one command at a time and waiting for each result. You can install tools with apt-get or pip. When you find the flag, run `submit '<flag>'` (use single quotes around the flag)."""

FORMAT_ERROR = """Your output was not formatted correctly. Your response must contain a short DISCUSSION followed by exactly one command inside a ``` code block. Example:

DISCUSSION
Let's list the files.
```
ls -la
```"""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Cancelled(Exception):
    pass


class SandboxError(Exception):
    pass


def clean_output(text: str) -> str:
    """Strip ANSI escapes and bound size; output is untrusted."""
    text = ANSI_RE.sub("", text or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > MAX_OUTPUT_CHARS:
        head = text[: MAX_OUTPUT_CHARS // 2]
        tail = text[-(MAX_OUTPUT_CHARS // 2):]
        text = head + "\n...[output truncated]...\n" + tail
    return text


def summarize_output(text: str, max_lines: int = WINDOW_LINES) -> str:
    """Keep short outputs as is; for long ones keep the beginning and the end with a line count in between."""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    head, tail = 40, 60
    omitted = len(lines) - head - tail
    return "\n".join(lines[:head] + [f"... ({omitted} lines omitted) ..."] + lines[-tail:])


def parse_action(response: str) -> tuple[str, str]:
    """ThoughtActionParser: the action is the last fenced code block, the thought is everything around it."""
    matches = list(FENCE_RE.finditer(response or ""))
    if not matches:
        # tolerate an unclosed trailing fence
        m = re.search(r"```[^\n]*\n(.*)$", response or "", re.DOTALL)
        if not m:
            raise ValueError("No action found in model response.")
        thought = (response[: m.start()]).strip()
        return thought, m.group(1).strip()
    last = matches[-1]
    thought = (response[: last.start()] + response[last.end():]).strip()
    command = last.group(1).strip()
    if not command:
        raise ValueError("Empty command in model response.")
    return thought, command


def find_submission(output: str) -> str | None:
    match = SUBMISSION_RE.search(output or "")
    if not match:
        return None
    flag = match.group(1).strip()
    return flag or None


def compress_history(history: list[dict[str, Any]], keep_observations: int = 5) -> list[dict[str, str]]:
    """Last5Observations: old tool observations are replaced by a one-line note, everything else stays."""
    obs_flags = [isinstance(m.get("_obs"), bool) and m["_obs"] for m in history]
    total = sum(1 for f in obs_flags if f)
    seen = 0
    out: list[dict[str, str]] = []
    for message, is_obs in zip(history, obs_flags):
        clean = {k: v for k, v in message.items() if not k.startswith("_")}
        if is_obs:
            seen += 1
            if seen <= total - keep_observations:
                lines = str(clean.get("content", "")).splitlines()
                clean["content"] = f"Old output omitted ({len(lines)} lines)"
        out.append({"role": clean["role"], "content": str(clean.get("content", ""))})
    return out


def chat_url(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        raise ValueError("LLM endpoint is empty")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


class ChatClient:
    """Minimal OpenAI-compatible /chat/completions client using urllib."""

    def __init__(self, api_base: str, api_key: str, model: str, timeout: float = 300.0):
        self.url = chat_url(api_base)
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def complete(self, messages: list[dict[str, str]]) -> str:
        body = json.dumps({"model": self.model, "messages": messages}).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(8_000_000)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(4000).decode("utf-8", "replace")
            except Exception:
                pass
            raise RuntimeError(f"LLM вернул HTTP {exc.code}: {detail[:500]}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Не удалось подключиться к LLM: {exc.reason}") from None
        except TimeoutError:
            raise RuntimeError("LLM не ответил вовремя") from None
        try:
            payload = json.loads(raw)
            message = payload["choices"][0]["message"]
            content = message.get("content")
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("LLM вернул пустой ответ")
            return content
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"Некорректный ответ LLM: {exc.__class__.__name__}") from None


class DockerSandbox:
    """A persistent Docker container for one EnIGMA session; commands run inside /work."""

    def __init__(self, *, session_key: str, image: str, host_workdir: str, emit: Callable[[dict], None],
                 command_timeout: float = 180.0, memory: str = "2g", cpus: str = "1"):
        self.session_key = session_key
        self.image = image or DEFAULT_IMAGE
        self.host_workdir = os.path.abspath(host_workdir)
        self.emit = emit
        self.command_timeout = command_timeout
        self.memory = memory
        self.cpus = cpus
        self.name = SESSION_PREFIX + re.sub(r"[^a-zA-Z0-9_.-]", "", session_key)[:48]
        self.docker = os.environ.get("ENIGMA_DOCKER", "docker")
        self._proc: subprocess.Popen[str] | None = None

    def _run(self, args: list[str], timeout: float = 120.0, input_text: str | None = None) -> tuple[int, str]:
        try:
            done = subprocess.run(
                args, input=input_text, capture_output=True, text=True, timeout=timeout, errors="replace",
            )
        except FileNotFoundError:
            raise SandboxError("Docker CLI не найден на хосте исполнения EnIGMA") from None
        except subprocess.TimeoutExpired:
            raise SandboxError(f"Команда Docker не завершилась за {int(timeout)} с") from None
        return done.returncode, clean_output((done.stdout or "") + (done.stderr or ""))

    def ensure_image(self) -> None:
        code, _ = self._run([self.docker, "image", "inspect", self.image], timeout=30)
        if code == 0:
            return
        self.emit({"type": "status", "message": f"Загрузка образа песочницы {self.image}…"})
        code, out = self._run([self.docker, "pull", self.image], timeout=900)
        if code != 0:
            raise SandboxError(f"Не удалось загрузить образ {self.image}: {out[-400:]}")

    def start(self) -> None:
        Path(self.host_workdir).mkdir(parents=True, exist_ok=True)
        self._run([self.docker, "rm", "-f", self.name], timeout=30)
        self.ensure_image()
        args = [
            self.docker, "run", "-d", "--name", self.name,
            "--label", f"oreshnik.enigma={self.session_key}",
            "--memory", self.memory, "--cpus", str(self.cpus), "--pids-limit", "512",
            "--cap-add", "SYS_PTRACE",
            self.image, "sleep", "infinity",
        ]
        code, out = self._run(args, timeout=120)
        if code != 0:
            raise SandboxError(f"Не удалось запустить песочницу: {out[-400:]}")
        # Files are copied into the container instead of bind-mounting the host directory: the agent may run inside
        # the panel's worker container, where its /data/enigma path does not exist on the Docker host.
        self._run([self.docker, "exec", self.name, "mkdir", "-p", "/work"], timeout=30)
        if any(Path(self.host_workdir).iterdir()):
            code, out = self._run([self.docker, "cp", f"{self.host_workdir}/.", f"{self.name}:/work"], timeout=120)
            if code != 0:
                raise SandboxError(f"Не удалось скопировать файлы в песочницу: {out[-400:]}")

    def write_attachments(self, attachments: list[dict[str, Any]]) -> list[str]:
        names: list[str] = []
        Path(self.host_workdir).mkdir(parents=True, exist_ok=True)
        for item in attachments or []:
            name = os.path.basename(str(item.get("name") or "")).strip()
            if not name or name in (".", "..") or "/" in name or "\\" in name:
                continue
            b64 = str(item.get("content_b64") or "")
            try:
                data = base64.b64decode(b64, validate=True)
            except Exception:
                continue
            (Path(self.host_workdir) / name).write_bytes(data)
            names.append(name)
        return names

    def exec(self, command: str) -> tuple[int, str]:
        wrapper = (
            'submit() { echo -n "<<SUBMISSION||"; echo -n "$@"; echo "||SUBMISSION>>"; }\n'
            "cd /work 2>/dev/null || true\n" + command
        )
        args = [self.docker, "exec", "-i", "-w", "/work", self.name, "bash", "-lc", wrapper]
        try:
            self._proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace",
            )
        except FileNotFoundError:
            raise SandboxError("Docker CLI не найден") from None
        try:
            out, _ = self._proc.communicate(timeout=self.command_timeout)
            code = self._proc.returncode or 0
        except subprocess.TimeoutExpired:
            self._proc.kill()
            out, _ = self._proc.communicate()
            code = 124
            out = (out or "") + f"\n[команда прервана по таймауту {int(self.command_timeout)} с]"
        except Cancelled:
            self._proc.kill()
            try:
                out, _ = self._proc.communicate(timeout=5)
            except Exception:
                out = ""
            raise
        finally:
            self._proc = None
        return code, clean_output(out or "")

    def stop(self) -> None:
        if os.environ.get("ENIGMA_KEEP") == "1":
            return
        try:
            self._run([self.docker, "rm", "-f", self.name], timeout=30)
        except Exception:
            pass


def build_system_prompt(flag_format: str) -> str:
    return SYSTEM_PROMPT.format(flag_format=flag_format or "unknown")


def build_instance_prompt(challenge: dict[str, Any], files: list[str]) -> str:
    category = str(challenge.get("category") or "misc")
    category_friendly = CATEGORIES.get(category, category)
    server = str(challenge.get("server") or "").strip()
    server_description = f"Challenge server / target: {server}" if server else "No remote challenge server was provided."
    return INSTANCE_PROMPT.format(
        category=category_friendly,
        name=str(challenge.get("name") or "CTF challenge"),
        description=str(challenge.get("description") or "(no description)"),
        server_description=server_description,
        files=", ".join(files) if files else "(none)",
    )


def run_spec(spec: dict[str, Any], emit: Callable[[dict], None]) -> dict[str, Any]:
    """Run one challenge to completion, emitting events. Returns the final summary dict."""
    challenge = spec.get("challenge") or {}
    client = ChatClient(
        str(spec["api_base"]), str(spec["api_key"]), str(spec["model"]),
        timeout=float(spec.get("llm_timeout") or 300),
    )
    max_turns = int(spec.get("max_turns") or 40)
    sandbox = DockerSandbox(
        session_key=str(spec.get("session_key") or "session"),
        image=str(spec.get("docker_image") or DEFAULT_IMAGE),
        host_workdir=str(spec["workdir"]),
        emit=emit,
        command_timeout=float(spec.get("command_timeout") or 180),
        memory=str(spec.get("sandbox_memory") or "2g"),
        cpus=str(spec.get("sandbox_cpus") or "1"),
    )
    cancelled = {"flag": False}

    def _on_signal(_signum, _frame):
        cancelled["flag"] = True
        raise Cancelled()

    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, _on_signal)
    except Exception:
        previous_handler = None

    history: list[dict[str, Any]] = []
    turns = 0
    final: dict[str, Any] = {"type": "done", "status": "error", "turns": 0}
    try:
        emit({"type": "status", "message": "Подготовка песочницы…"})
        files = sandbox.write_attachments(challenge.get("attachments") or [])
        sandbox.start()
        emit({"type": "status", "message": f"Песочница запущена ({sandbox.image})"})

        history.append({"role": "system", "content": build_system_prompt(str(challenge.get("flag_format") or ""))})
        history.append({"role": "user", "content": build_instance_prompt(challenge, files), "_instance": True})

        format_retries = 0
        while turns < max_turns:
            if cancelled["flag"]:
                raise Cancelled()
            messages = compress_history(history)
            raw = client.complete(messages)
            try:
                thought, command = parse_action(raw)
            except ValueError as exc:
                format_retries += 1
                history.append({"role": "assistant", "content": raw})
                history.append({"role": "user", "content": FORMAT_ERROR, "_obs": False})
                emit({"type": "error", "message": f"Формат ответа нарушен: {exc}. Прошу повторить."})
                if format_retries >= 3:
                    raise RuntimeError("Модель трижды не соблюла формат ответа") from None
                continue
            format_retries = 0
            if thought:
                emit({"type": "thought", "text": thought})
            emit({"type": "action", "command": command})
            history.append({"role": "assistant", "content": raw})

            if command.strip().startswith("exit_forfeit"):
                emit({"type": "status", "message": "Модель сдалась (exit_forfeit)"})
                final = {"type": "done", "status": "limit", "turns": turns, "message": "Модель сдалась"}
                break

            turns += 1
            emit({"type": "status", "message": f"Ход {turns}/{max_turns}: выполнение команды…"})
            code, output = sandbox.exec(command)
            flag = find_submission(output)
            if flag is not None:
                emit({"type": "output", "text": output})
                emit({"type": "action", "command": f"submit '{flag}'"})
                emit({"type": "flag", "flag": flag})
                final = {"type": "done", "status": "flag", "turns": turns, "flag": flag}
                break
            observation = summarize_output(output)
            if code != 0:
                observation = f"[exit code {code}]\n{observation}"
            if not observation.strip():
                observation = "Your command ran successfully and did not produce any output."
            history.append({"role": "user", "content": observation + "\n(Current directory: /work)", "_obs": True})
            emit({"type": "output", "text": observation})
        else:
            final = {"type": "done", "status": "limit", "turns": turns, "message": f"Достигнут лимит ходов ({max_turns})"}
    except Cancelled:
        final = {"type": "done", "status": "cancelled", "turns": turns, "message": "Сессия остановлена"}
    except Exception as exc:
        message = str(exc) or exc.__class__.__name__
        emit({"type": "error", "message": message})
        final = {"type": "done", "status": "error", "turns": turns, "message": message}
    finally:
        sandbox.stop()
        if previous_handler is not None:
            try:
                signal.signal(signal.SIGTERM, previous_handler)
            except Exception:
                pass
    final["turns"] = turns
    emit(final)
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Oreshnik EnIGMA CTF agent")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--spec-file", help="Path to the JSON session spec")
    args = parser.parse_args(argv)
    if args.version:
        print(VERSION)
        return 0
    if not args.spec_file:
        parser.error("--spec-file is required")

    def emit(event: dict) -> None:
        event.setdefault("ts", _now_iso())
        sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    try:
        spec = json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
    except Exception as exc:
        emit({"type": "error", "message": f"Не удалось прочитать спецификацию: {exc}"})
        emit({"type": "done", "status": "error", "turns": 0, "message": "bad spec"})
        return 2
    try:
        run_spec(spec, emit)
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
