import asyncio
import json
import logging
import os
import stat
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.cli_backends.tmux_backend as tmux_backend_module
from config import ToolConfig
from app.services.cli_backends.tmux_backend import TmuxExecutionBackend, build_tmux_attach_command
from app.services.cli_backends.tmux_driver import TmuxDriverError
from app.services.cli_backends.transcript_reader import TranscriptLocator, TranscriptPollResult
from app.services.cli_backends.terminal_screen import TerminalScreen
from app.services.session_transfer.reader_claude import _project_key as _claude_project_key
from app.services.session_transfer.reader_kimi import _workspace_key as _kimi_workspace_key
from app.services.session_transfer.reader_qwen import _project_key_candidates as _qwen_project_keys
from session import Session, session_runtime_uid

# Готовый экран Kimi Code 0.34.0: рамка ввода и статус-бар с индикатором контекста.
KIMI_READY_PANE = "│ > │\n yolo  /work                                        context: 0%"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Журналы CLI лежат в домашнем каталоге — в тестах он свой."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def _iso_utc(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


_TRANSCRIPT_CLIS = ("claude", "codex", "gemini", "qwen", "kimi", "grok")


def _write_cli_transcript(*, cli: str, workdir: str, session_id: str, text: str) -> Path:
    """Пишет журнал CLI так, как его пишет сам CLI: ответ и конец хода.

    Именно журнал закрывает ход: маркеров завершения в промпте больше нет.
    """
    root = Path(os.path.expanduser("~"))
    workdir = os.path.realpath(workdir)
    stamp = _iso_utc(time.time())
    if cli == "claude":
        path = root / ".claude" / "projects" / _claude_project_key(workdir) / f"{session_id}.jsonl"
        records = [
            {
                "type": "assistant",
                "sessionId": session_id,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            },
            {
                "type": "system",
                "subtype": "turn_duration",
                "pendingBackgroundAgentCount": 0,
                "sessionId": session_id,
                "timestamp": stamp,
            },
        ]
    elif cli == "codex":
        path = root / ".codex" / "sessions" / f"rollout-2026-08-21T00-00-00-{session_id}.jsonl"
        records = [
            {"type": "session_meta", "timestamp": stamp, "payload": {"id": session_id, "cwd": workdir}},
            {
                "type": "event_msg",
                "timestamp": stamp,
                "payload": {"type": "task_complete", "last_agent_message": text},
            },
        ]
    elif cli == "qwen":
        path = root / ".qwen" / "projects" / _qwen_project_keys(workdir)[0] / "chats" / f"{session_id}.jsonl"
        # Отдельной записи о конце хода qwen не пишет: ход закрывает текст без вызова инструмента.
        records = [
            {
                "type": "assistant",
                "sessionId": session_id,
                "timestamp": stamp,
                "message": {"role": "model", "parts": [{"text": text}]},
            }
        ]
    elif cli == "grok":
        path = root / ".grok" / "sessions" / urllib.parse.quote(workdir, safe="") / session_id / "updates.jsonl"
        records = [
            {
                "timestamp": time.time(),
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}},
                },
            },
            {
                "timestamp": time.time(),
                "method": "_x.ai/session/update",
                "params": {"sessionId": session_id, "update": {"sessionUpdate": "turn_completed"}},
            },
        ]
    elif cli == "kimi":
        path = (
            root
            / ".kimi-code"
            / "sessions"
            / _kimi_workspace_key(workdir)
            / session_id
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        now_ms = int(time.time() * 1000)
        records = [
            {
                "type": "context.append_loop_event",
                "time": now_ms,
                "event": {"type": "content.part", "part": {"type": "text", "text": text}},
            },
            {"type": "turn.ended", "time": now_ms, "turnId": 0, "reason": "completed"},
        ]
    elif cli == "gemini":
        # gemini держит снимок сессии целиком и переписывает его на каждом ходе.
        path = root / ".gemini" / "tmp" / "project-hash" / "chats" / f"session-{session_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "sessionId": session_id,
                    "cwd": workdir,
                    "messages": [{"id": "m1", "type": "gemini", "content": text, "timestamp": stamp}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return path
    else:
        raise AssertionError(f"нет журнала для CLI {cli}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


class FakeTmuxDriver:
    def __init__(self):
        self.sessions = set()
        self.log_path = None
        self.pipe_calls = 0
        self.active_pipes = set()
        self.loaded_prompt_path = None
        self._submitted = False
        self.sent_ctrl_c = False
        self.killed = []
        self.kill_result = True
        self.new_session_commands = []
        self.new_session_envs = []
        self.fail_load = False
        self.autowrite_transcript = True
        self.fallback_session_id = "00000000-0000-4000-8000-000000000001"
        self.loaded_buffer_name = None
        self.pasted_buffer_name = None
        self.paste_delete = False
        self.deleted_buffers = []
        self.ctrl_c_result = True
        self.fail_paste = False
        self.capture_outputs = ["❯"]
        self.capture_calls = 0
        self.events = []
        self.has_session_calls = []
        self.response_text = "assistant answer"
        self.sent_prompts = []
        self.sent_key_sequences = []

    async def has_session(self, session_name):
        self.has_session_calls.append(session_name)
        return session_name in self.sessions

    async def new_session(self, session_name, *, workdir, command, env=None):
        self.sessions.add(session_name)
        self.new_session_commands.append((session_name, workdir, list(command)))
        self.new_session_envs.append(dict(env or {}))

    async def pipe_pane(self, pane_target, log_path):
        if pane_target in self.active_pipes:
            return
        self.active_pipes.add(pane_target)
        self.pipe_calls += 1
        self.log_path = log_path
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        open(log_path, "a", encoding="utf-8").close()

    async def load_buffer(self, prompt_path, *, buffer_name=None):
        if self.fail_load:
            raise RuntimeError("load failed")
        self.events.append("load_buffer")
        self.loaded_prompt_path = prompt_path
        self._submitted = False
        self.loaded_buffer_name = buffer_name

    async def paste_buffer(self, pane_target, *, buffer_name=None, delete=False):
        if self.fail_paste:
            raise RuntimeError("paste failed")
        self.events.append("paste_buffer")
        self.pasted_buffer_name = buffer_name
        self.paste_delete = bool(delete)
        return None

    async def delete_buffer(self, *, buffer_name):
        self.deleted_buffers.append(buffer_name)

    async def send_enter(self, pane_target):
        self._submitted = True
        self.events.append("send_enter")
        if self.events[-2:-1] != ["type_text"]:
            prompt = open(self.loaded_prompt_path, encoding="utf-8").read()
            self.sent_prompts.append(prompt)
        if not self.log_path:
            return
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(f"{self.response_text}\n")
        if self.autowrite_transcript:
            self.write_transcript()

    async def type_text(self, pane_target, text):
        self.events.append("type_text")
        self.sent_prompts.append(text)

    async def send_keys(self, pane_target, *keys):
        self.sent_key_sequences.append((pane_target, keys))

    def _workdir(self):
        # runtime_dir = <workdir>/.cli-proxy/runtime/tmux/<key>, pane.log лежит в нём.
        path = os.path.abspath(str(self.log_path or ""))
        for _ in range(5):
            path = os.path.dirname(path)
        return path

    def _transcript_target(self):
        """CLI и идентификатор сессии — те же, что видит настоящий журнал."""
        command = self.new_session_commands[-1][2] if self.new_session_commands else ["claude"]
        # Команда может начинаться с обёртки вида `env VAR=... claude`.
        args = []
        cli = "claude"
        for index, token in enumerate(command):
            if os.path.basename(token) in _TRANSCRIPT_CLIS:
                cli = os.path.basename(token)
                args = command[index + 1:]
                break
        session_id = ""
        for flag in ("--session-id", "--resume"):
            if flag in args:
                index = args.index(flag)
                if index + 1 < len(args):
                    session_id = args[index + 1]
        if not session_id and args[:1] == ["resume"] and len(args) > 1:
            session_id = args[-1]
        return cli, session_id or self.fallback_session_id

    def write_transcript(self, text=None):
        cli, session_id = self._transcript_target()
        return _write_cli_transcript(
            cli=cli,
            workdir=self._workdir(),
            session_id=session_id,
            text=self.response_text if text is None else text,
        )

    async def capture_pane(self, pane_target):
        self.capture_calls += 1
        self.events.append("capture_pane")
        if self.capture_outputs:
            return self.capture_outputs.pop(0)
        if self.loaded_prompt_path and not self._submitted and os.path.exists(self.loaded_prompt_path):
            return open(self.loaded_prompt_path, encoding="utf-8").read()
        if self.log_path and os.path.exists(self.log_path):
            with open(self.log_path, "rb") as handle:
                handle.seek(max(0, os.path.getsize(self.log_path) - 64000))
                text = handle.read().decode("utf-8", "replace")
            screen = TerminalScreen()
            screen.feed(text)
            return screen.viewport_text().strip() + ("\n❯" if self._submitted else "")
        return "❯"

    async def send_ctrl_c(self, pane_target):
        self.sent_ctrl_c = True
        return self.ctrl_c_result

    async def kill_session(self, session_name):
        self.killed.append(session_name)
        if self.kill_result:
            self.sessions.discard(session_name)
        return self.kill_result


def _session(tmp_path):
    return SimpleNamespace(
        id="s1",
        workdir=str(tmp_path),
        idle_timeout_sec=1,
        tool=ToolConfig(
            name="claude",
            mode="headless",
            cmd=["claude", "-p", "{prompt}"],
            interactive_cmd=["claude"],
            env={"ANTHROPIC_API_KEY": None},
        ),
        cli=SimpleNamespace(active_cli="claude"),
        conversation_scope=SimpleNamespace(session_uid="chat:1:s1"),
    )


@pytest.mark.asyncio
async def test_capture_screen_reads_only_the_managed_session_pane(tmp_path):
    session = _session(tmp_path)
    captured = []

    async def capture_pane(pane_target):
        captured.append(pane_target)
        return "Visible terminal screen\n"

    backend = TmuxExecutionBackend(driver=SimpleNamespace(capture_pane=capture_pane))
    paths = backend.paths(session)
    assert await backend.capture_screen(session) is None
    assert captured == []
    assert not Path(paths["runtime_dir"]).exists()

    backend._write_state(paths, {"backend": "tmux", "pane_target": "other:1.0"})
    assert await backend.capture_screen(session) == "Visible terminal screen\n"
    assert captured == [paths["pane_target"]]


@pytest.mark.asyncio
async def test_capture_screen_returns_none_when_the_pane_disappeared(tmp_path):
    session = _session(tmp_path)

    async def capture_pane(_pane_target):
        raise TmuxDriverError("can't find pane")

    backend = TmuxExecutionBackend(driver=SimpleNamespace(capture_pane=capture_pane))
    backend._write_state(backend.paths(session), {"backend": "tmux"})
    assert await backend.capture_screen(session) is None


@pytest.mark.asyncio
async def test_agy_tmux_waits_for_done_and_delivers_only_current_native_reply(tmp_path, _isolated_home):
    conversation = "da2359f9-a925-46d9-a871-43d2292d34c1"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    submitted = asyncio.Event()

    class AgyDriver(FakeTmuxDriver):
        async def send_enter(self, pane_target):
            await super().send_enter(pane_target)
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write("\x1b]7501;state=idle:app=antigravity\x07")
                handle.write("\x1b]7501;state=working:app=antigravity\x07")
                handle.write(f"\x1b]2;cli-proxy-agy {conversation}\x07")
            submitted.set()

        def append_reply(self, text):
            records = [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": self.sent_prompts[-1]},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": text},
            ]
            with transcript.open("a", encoding="utf-8") as handle:
                for record in records:
                    record.update(created_at=_iso_utc(int(time.time())), status="DONE")
                    handle.write(json.dumps(record) + "\n")

    driver = AgyDriver()
    driver.autowrite_transcript = False
    driver.response_text = "TUI chrome"
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=5, answer_idle_sec=0)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    for text in ("first", "second"):
        submitted.clear()
        driver.capture_outputs = ["────\n>\n────"]
        task = asyncio.create_task(backend.run(
            session, text, request_context={"prompt": text, "dest": {"kind": "telegram", "chat_id": 42}},
        ))
        try:
            await asyncio.wait_for(submitted.wait(), timeout=1)
            driver.append_reply(text)
            assert await _wait_for_preview(session) == text
            assert not task.done()
            with open(driver.log_path, "a", encoding="utf-8") as handle:
                handle.write("\x1b]7501;state=done:app=antigravity:msg=" + "A" * 600 + "\x07")
            result = await asyncio.wait_for(task, timeout=1)
            assert result.text == text
            assert result.diagnostics["completion_source"] == "agy-transcript"
            assert result.diagnostics["transcript_path"] == str(transcript)
            assert session.resume_token == conversation
            recovery = await backend.get_recovery_request(session)
            assert recovery is not None and recovery.request_id == result.request_id
            assert (await backend.recover(session, recovery)).text == text
            assert backend.mark_request_delivered(session, result.request_id)
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    assert len(driver.new_session_commands) == 1
    command = driver.new_session_commands[0][2]
    assert "AGY_CLI_OSC7501=on" in command
    assert "cli-proxy-agy" in command[command.index("--settings") + 1]


AGY_FOLDER_TRUST_PANE = (
    "Accessing workspace:\n"
    "/tmp/new-project\n"
    "Do you trust the contents of this project?\n"
    "> Yes, I trust this folder\n"
    "  No, exit\n"
    "  ↑/↓ Navigate · enter Confirm\n"
    "Gemini 4 Neon · medium"
)
AGY_READY_PANE = "────\n>\n────\n? for shortcuts"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pane", "error"),
    [
        ('warning: conversation "da2359f9-a925-46d9-a871-43d2292d34c1" not found\n────\n>\n────', "not found"),
        ("Do you trust the contents of this project?\n  Yes, I trust this folder\n"
         "> No, exit\n  ↑/↓ Navigate · enter Confirm\nGPT-OSS 120B", "workspace trust is required"),
    ],
)
async def test_agy_tmux_does_not_send_input_to_a_blocked_startup(tmp_path, pane, error):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, startup_timeout_sec=1)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    session.resume_token = "da2359f9-a925-46d9-a871-43d2292d34c1"
    driver.capture_outputs = [pane, pane]
    for _ in range(2):
        with pytest.raises(TmuxDriverError, match=error):
            await backend.run(session, "stay in the original conversation")
    assert driver.sent_prompts == []
    assert driver.sent_key_sequences == []


def test_tmux_backend_recognizes_agy_folder_trust_prompt(tmp_path) -> None:
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"

    assert TmuxExecutionBackend._is_agy_folder_trust_prompt(AGY_FOLDER_TRUST_PANE) is True
    assert TmuxExecutionBackend._is_agy_folder_trust_prompt(AGY_FOLDER_TRUST_PANE + "\n" + AGY_READY_PANE) is False
    assert TmuxExecutionBackend._is_agy_folder_trust_prompt(
        AGY_FOLDER_TRUST_PANE.replace("> Yes, I trust this folder", "  Yes, I trust this folder").replace(
            "  No, exit", "> No, exit"
        )
    ) is False
    with pytest.raises(TmuxDriverError, match="workspace trust is required"):
        TmuxExecutionBackend._is_interactive_ready(session, AGY_FOLDER_TRUST_PANE)


def test_tmux_backend_recognizes_agy_ready_prompt_with_placeholder(tmp_path) -> None:
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"

    accept_edits_pane = (
        "────\n"
        "> Accept-edits mode: file edits auto-approved (shift+tab to cycle)\n"
        "────\n"
        "? for shortcuts    accept-edits · Gemini 4 Neon · medium\n"
    )
    assert TmuxExecutionBackend._is_interactive_ready(session, AGY_READY_PANE) is True
    assert TmuxExecutionBackend._is_interactive_ready(session, accept_edits_pane) is True
    assert TmuxExecutionBackend._is_interactive_ready(session, "────\n? for shortcuts\n") is False
    assert TmuxExecutionBackend._is_agy_folder_trust_prompt(AGY_FOLDER_TRUST_PANE + "\n" + accept_edits_pane) is False


@pytest.mark.asyncio
async def test_tmux_backend_confirms_agy_folder_trust_prompt(tmp_path) -> None:
    driver = FakeTmuxDriver()
    driver.capture_outputs = [AGY_FOLDER_TRUST_PANE, AGY_FOLDER_TRUST_PANE, AGY_READY_PANE]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.5,
    )
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    paths = backend.paths(session)

    await backend._wait_for_interactive_ready(session, paths, fresh_start=True)

    assert driver.sent_key_sequences == [(paths["pane_target"], ("Enter",))]


def test_tmux_backend_parses_agy_pane_subagents() -> None:
    pane = (
        "  ● Agent(self: Quoted Above Input) · Gemini 4 Neon  old text · 1m\n"
        "────\n"
        ">\n"
        "────\n"
        "  ● Agent(self: UI Server & Web Reviewer) · Gemini 4 Neon  Running command · 4m49s\n"
        "  ● Agent(research: Greetings Bot Reviewer) · Gemini 4 Neon  Reading file · 4m50s\n"
        "────\n"
        "? for shortcuts                                         Gemini 4 Neon · medium · 2 subagent(s)\n"
    )
    assert TmuxExecutionBackend._parse_agy_pane_subagents(pane) == (
        2,
        ("UI Server & Web Reviewer", "Greetings Bot Reviewer"),
    )
    collapsed = "────\n>\n────\n? for shortcuts   Gemini 4 Neon · medium · 3 subagent(s)\n"
    assert TmuxExecutionBackend._parse_agy_pane_subagents(collapsed) == (3, ())
    survey_overlay = (
        "● Spawned 2 subagents (ctrl+o to expand)\n"
        "How's the CLI experience so far? Help us improve:\n"
        "[1] Good  [2] Fine  [3] Bad  [0] Skip\n"
        "? for shortcuts                                      Gemini 4 Neon · medium · 1 subagent(s)\n"
    )
    assert TmuxExecutionBackend._parse_agy_pane_subagents(survey_overlay) == (1, ())
    hidden_prompt_with_agents = (
        "How's the CLI experience so far? Help us improve:\n"
        "[1] Good  [2] Fine  [3] Bad  [0] Skip\n"
        "────\n"
        "  ● Agent(self: Package A Worker) · Gemini 4 Neon  Reading file · 7s\n"
        "  ● Agent(research: Package B Reviewer) · Gemini 4 Neon  Working · 9s\n"
        "────\n"
        "? for shortcuts                                      Gemini 4 Neon · medium · 2 subagent(s)\n"
    )
    assert TmuxExecutionBackend._parse_agy_pane_subagents(hidden_prompt_with_agents) == (
        2,
        ("Package A Worker", "Package B Reviewer"),
    )
    assert TmuxExecutionBackend._parse_agy_pane_subagents(AGY_READY_PANE) == (0, ())


@pytest.mark.asyncio
async def test_agy_tmux_updates_preview_subagents_from_live_pane(tmp_path, _isolated_home) -> None:
    conversation = "1e0abde0-33ea-4ccf-a275-14653da7b6c5"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    pane_with_subagents = (
        "────\n>\n────\n"
        "  ● Agent(self: UI Server & Web Reviewer) · Gemini 4 Neon  Running command · 1m00s\n"
        "  ● Agent(self: Greetings Bot Reviewer) · Gemini 4 Neon  Reading file · 1m01s\n"
        "────\n"
        "? for shortcuts                                         Gemini 4 Neon · medium · 2 subagent(s)\n"
    )
    seen_subagents: list[tuple[int, tuple[str, ...]]] = []
    submitted = asyncio.Event()
    done_event = asyncio.Event()

    class AgySubagentsDriver(FakeTmuxDriver):
        async def capture_pane(self, target: str) -> str:
            if submitted.is_set() and not done_event.is_set():
                return pane_with_subagents
            return await super().capture_pane(target)

        async def send_enter(self, pane_target: str) -> None:
            await super().send_enter(pane_target)
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write("\x1b]7501;state=working:app=antigravity\x07")
                handle.write(f"\x1b]2;cli-proxy-agy {conversation}\x07")
            submitted.set()

    driver = AgySubagentsDriver()
    driver.autowrite_transcript = False
    driver.capture_outputs = [AGY_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=5, answer_idle_sec=0)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]

    async def watcher() -> None:
        await asyncio.wait_for(submitted.wait(), timeout=2)
        while True:
            current = getattr(session, "_assistant_preview_subagents", (0, ()))
            if current[0] > 0:
                seen_subagents.append(current)
                done_event.set()
                with transcript.open("a", encoding="utf-8") as handle:
                    for record in (
                        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "review with subagents"},
                        {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Готово"},
                    ):
                        record.update(created_at=_iso_utc(int(time.time())), status="DONE")
                        handle.write(json.dumps(record) + "\n")
                with open(driver.log_path, "a", encoding="utf-8") as handle:
                    handle.write("\x1b]7501;state=done:app=antigravity\x07")
                return
            await asyncio.sleep(0.01)

    task = asyncio.create_task(watcher())
    try:
        result = await backend.run(session, "review with subagents")
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert seen_subagents == [(2, ("UI Server & Web Reviewer", "Greetings Bot Reviewer"))]
    assert result.text == "Готово"
    assert session._assistant_preview_subagents == (0, ())


@pytest.mark.asyncio
async def test_agy_build_observe_request_skips_idle_panel_on_startup(tmp_path) -> None:
    driver = FakeTmuxDriver()
    driver.capture_outputs = [AGY_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    backend._write_last_request(paths, {"request_id": "req-1", "delivery_state": "delivered", "prompt": "hi"})

    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=working:app=antigravity\x07\x1b]7501;state=done:app=antigravity\x07")
    assert await backend.build_observe_request(session, require_recent_activity=True) is None

    # Даже если последний OSC был blocked (или потерян), стоящая панель с `? for shortcuts` и 0 сабагентов не подхватывается.
    driver.capture_outputs = [AGY_READY_PANE]
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=blocked:kind=permission:app=antigravity:msg=QXBwcm92ZSBwbGFu\x07")
        handle.write("\x1b[?2004h\x1b[>4;2m" * 20)
    assert await backend.build_observe_request(session, require_recent_activity=True) is None

    with open(paths["pane_log"], "a", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=working:app=antigravity\x07")
    observed = await backend.build_observe_request(session, require_recent_activity=True)
    assert observed is not None
    assert observed.observe is True


@pytest.mark.asyncio
async def test_agy_wait_for_output_ignores_service_transcript_records(tmp_path, _isolated_home, monkeypatch) -> None:
    conversation = "1e0abde0-33ea-4ccf-a275-14653da7b6c5"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")

    driver = FakeTmuxDriver()
    driver.capture_outputs = [AGY_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    session.resume_token = conversation
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    now = time.time()
    backend._write_last_request(
        paths,
        {
            "request_id": "req-agy-watch",
            "delivery_state": "delivered",
            "started_at": now,
            "transcript_provider": "agy",
            "transcript_path": str(transcript),
            "transcript_offset": 0,
            "transcript_session_id": conversation,
        },
    )

    real_sleep = asyncio.sleep
    monkeypatch.setattr("app.services.cli_backends.tmux_backend.asyncio.sleep", lambda _s: real_sleep(0.01))

    watch_task = asyncio.create_task(backend.wait_for_output(session))
    await real_sleep(0.03)
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "Reminder"}) + "\n")
        handle.write(json.dumps({"type": "GENERIC", "source": "MODEL", "content": "meta"}) + "\n")
    await real_sleep(0.05)
    assert not watch_task.done()

    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({
                "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                "content": "Новый ответ", "created_at": _iso_utc(int(time.time())),
            }) + "\n"
        )
    woke = await asyncio.wait_for(watch_task, timeout=1)
    assert woke is not None
    assert woke.observe is True


@pytest.mark.asyncio
async def test_agy_observe_completes_on_idle_after_reply_without_working_marker(tmp_path, _isolated_home) -> None:
    conversation = "1e0abde0-33ea-4ccf-a275-14653da7b6c5"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({
            "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "content": "Финальный ответ", "created_at": _iso_utc(int(time.time())),
        }) + "\n",
        encoding="utf-8",
    )

    driver = FakeTmuxDriver()
    driver.capture_outputs = [AGY_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=5, answer_idle_sec=0)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    session.resume_token = conversation
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=idle:app=antigravity\x07")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="obs-idle",
        started_at=time.time() - 1,
        offset=0,
        prompt="hi",
        dest={"kind": "telegram", "chat_id": 42},
        transcript_locator=TranscriptLocator(
            provider="agy",
            path=str(transcript),
            start_offset=0,
            session_id=conversation,
        ),
        observe=True,
    )
    result = await backend.recover(session, request)
    assert result.text == "Финальный ответ"
    assert result.diagnostics["completion_source"] == "agy-transcript"


@pytest.mark.asyncio
async def test_agy_observe_exits_quietly_on_done_without_reply(tmp_path, _isolated_home) -> None:
    conversation = "1e0abde0-33ea-4ccf-a275-14653da7b6c5"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")

    driver = FakeTmuxDriver()
    driver.capture_outputs = [AGY_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=5, answer_idle_sec=0)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    session.resume_token = conversation
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=done:app=antigravity\x07")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="obs-empty",
        started_at=time.time(),
        offset=0,
        prompt="hi",
        dest={"kind": "telegram", "chat_id": 42},
        transcript_locator=TranscriptLocator(
            provider="agy",
            path=str(transcript),
            start_offset=0,
            session_id=conversation,
        ),
        observe=True,
    )
    result = await backend.recover(session, request)
    assert result.text == ""
    assert result.diagnostics["completion_source"] == "agy-observe-idle"
    assert not result.diagnostics.get("terminal_error")


@pytest.mark.asyncio
async def test_agy_observe_exits_quietly_on_idle_screen_despite_pane_log_noise(
    tmp_path, _isolated_home, monkeypatch
) -> None:
    conversation = "1e0abde0-33ea-4ccf-a275-14653da7b6c5"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")

    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.capture_outputs = [AGY_READY_PANE] * 20
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=10, answer_idle_sec=0)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    session.resume_token = conversation
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=blocked:kind=permission:app=antigravity:msg=QXBwcm92ZSBwbGFu\x07")

    base_now = time.time()
    clock = {"now": base_now}
    monkeypatch.setattr("app.services.cli_backends.tmux_backend.time.time", lambda: clock["now"])

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="obs-noise",
        started_at=base_now,
        offset=0,
        prompt="hi",
        dest={"kind": "telegram", "chat_id": 42},
        transcript_locator=TranscriptLocator(
            provider="agy",
            path=str(transcript),
            start_offset=0,
            session_id=conversation,
        ),
        observe=True,
    )

    async def write_noise_and_advance() -> None:
        for step in range(4):
            await asyncio.sleep(0.015)
            with open(paths["pane_log"], "a", encoding="utf-8") as handle:
                handle.write("\x1b[?2004h\x1b[>4;2m")
            clock["now"] = base_now + (step + 1) * 0.7

    task = asyncio.create_task(write_noise_and_advance())
    try:
        result = await asyncio.wait_for(backend.recover(session, request), timeout=2)
    finally:
        await task

    assert result.text == ""
    assert result.diagnostics["completion_source"] == "agy-observe-idle"
    assert not result.diagnostics.get("terminal_error")


def test_agy_choice_questions_single_and_multi_select_parsing() -> None:
    from sessions.session_run_service import SessionRunService as SRS

    single_pane = (
        "────\n"
        "Question 1/1: What is your favorite fruit?\n"
        "> 1. Apple\n"
        "  2. Banana\n"
        "  3. Cherry\n"
        "  4. Write-in...\n"
        "  ↑/↓ Navigate · enter Select · esc Skip\n"
        "esc to cancel                                              Gemini 4 Neon · medium\n"
    )
    assert SRS._is_cli_choice_question(single_pane) is True
    q, opts = SRS._parse_cli_choice_question(single_pane)
    assert q == "Question 1/1: What is your favorite fruit?"
    assert opts == ["1. Apple", "2. Banana", "3. Cherry"]
    assert SRS._claude_other_choice_number(single_pane) == "4"
    assert SRS._tmux_multi_select_footer(single_pane) == ""

    preview = SRS._choice_preview_text(q, opts, "4", "")
    assert SRS._is_cli_choice_question(preview) is True
    assert SRS._claude_other_choice_number(preview) == "4"

    # Экран доверия папке не должен путаться с вопросом выбора.
    assert SRS._is_cli_choice_question(AGY_FOLDER_TRUST_PANE) is False

    multi_pane = (
        "────\n"
        "Question 1/1: Pick toppings\n"
        "> 1. [ ] Cheese\n"
        "  2. [ ] Pepperoni\n"
        "  3. [ ] Olives\n"
        "  4. Write-in...\n"
        "  ↑/↓ Navigate · space Toggle · enter Submit · esc Skip\n"
        "esc to cancel                                              Gemini 4 Neon · medium\n"
    )
    assert SRS._is_cli_choice_question(multi_pane) is True
    mq, mopts = SRS._parse_cli_choice_question(multi_pane)
    assert mq == "Question 1/1: Pick toppings"
    assert mopts == ["1. Cheese", "2. Pepperoni", "3. Olives"]
    footer = SRS._tmux_multi_select_footer(multi_pane)
    assert "space Toggle" in footer
    mpreview = SRS._choice_preview_text(mq, mopts, "4", footer)
    assert SRS._tmux_multi_select_footer(mpreview) == footer


@pytest.mark.parametrize(
    ("header", "footer_line", "is_multi"),
    [
        ("Question 1/3: First question?", "  ↑/↓ Navigate · → Next · enter Select · esc Skip", False),
        (
            "Question 2/3: Как приводим в соответствие каталоги и инструкции?",
            "  ↑/↓ Navigate · ← Back · → Next · enter Select · esc Skip",
            False,
        ),
        ("Question 3/3: Last question?", "  ↑/↓ Navigate · ← Back · enter Select · esc Skip", False),
        ("Question 3/3: Last question submit all?", "  ↑/↓ Navigate · ← Back · enter Submit All · esc Skip", False),
        (
            "Question 2/3: Future footer hints?",
            "  ↑/↓ Navigate · tab Review · ← Back · enter Select · esc Cancel",
            False,
        ),
        (
            "Question 2/3: Select multiple?",
            "  ↑/↓ Navigate · ← Back · → Next · space Toggle · enter Submit · esc Skip",
            True,
        ),
        (
            "Question 3/3: Last multi-select submit all?",
            "  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip",
            True,
        ),
        (
            "Question 2/3: Future multi-select hints?",
            "  ↑/↓ Navigate · tab Review · space Toggle · ← Back · enter Submit · ? Help",
            True,
        ),
    ],
)
def test_agy_multi_question_wizard_with_blank_lines_and_nav_footer(
    header: str,
    footer_line: str,
    is_multi: bool,
) -> None:
    from sessions.session_run_service import SessionRunService as SRS

    opt_prefix = "[ ] " if is_multi else ""
    pane = (
        "Question\n"
        "────────────────────────────────────────────────────\n"
        "\n"
        f"{header}\n"
        "\n"
        f"> 1. {opt_prefix}(Recommended) Первый вариант\n"
        f"  2. {opt_prefix}Второй вариант\n"
        f"  3. {opt_prefix}Третий вариант\n"
        "  4. Write-in...\n"
        "\n"
        f"{footer_line}\n"
        "esc to cancel                                          accept-edits · Gemini 4 Neon · medium\n"
    )
    assert SRS._is_cli_choice_question(pane) is True
    q, opts = SRS._parse_cli_choice_question(pane)
    assert q == header
    assert opts == [
        "1. (Recommended) Первый вариант",
        "2. Второй вариант",
        "3. Третий вариант",
    ]
    assert SRS._claude_other_choice_number(pane) == "4"
    multi_footer = SRS._tmux_multi_select_footer(pane)
    assert bool(multi_footer) is is_multi
    preview = SRS._choice_preview_text(q, opts, "4", multi_footer)
    assert SRS._is_cli_choice_question(preview) is True
    assert SRS._parse_cli_choice_question(preview) == (q, opts)
    assert SRS._claude_other_choice_number(preview) == "4"
    assert SRS._tmux_multi_select_footer(preview) == multi_footer


@pytest.mark.asyncio
async def test_agy_send_choice_submits_multi_select_digits_and_enter(tmp_path) -> None:
    from sessions.session_run_service import SessionRunService as SRS

    multi_pane = (
        "────\n"
        "Question 1/1: Pick toppings\n"
        "> 1. [ ] Cheese\n"
        "  2. [ ] Pepperoni\n"
        "  3. [ ] Olives\n"
        "  4. Write-in...\n"
        "  ↑/↓ Navigate · space Toggle · enter Submit · esc Skip\n"
        "esc to cancel                                              Gemini 4 Neon · medium\n"
    )
    driver = FakeTmuxDriver()
    driver.capture_outputs = [multi_pane]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    session._active_execution_backend = "tmux"
    backend._write_state(paths, {"state": "active", "active_request_id": "req-q"})

    q, opts = SRS._parse_cli_choice_question(multi_pane)
    qid = SRS._tmux_choice_question_id(str(session.id), q, opts)

    await backend.send_choice(session, "1,3", multi_question_id=qid)

    assert driver.sent_key_sequences == [
        (paths["pane_target"], ("1",)),
        (paths["pane_target"], ("3",)),
        (paths["pane_target"], ("Enter",)),
    ]


@pytest.mark.asyncio
async def test_agy_completes_on_idle_screen_when_osc_done_missing(tmp_path, _isolated_home, monkeypatch) -> None:
    conversation = "9a4bf599-8c24-42d6-bee0-06d25ebe545c"
    transcript = (
        _isolated_home / ".gemini" / "antigravity-cli" / "brain" / conversation
        / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")

    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.capture_outputs = [AGY_READY_PANE] * 20
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=10, answer_idle_sec=0)
    session = _session(tmp_path)
    session.tool.name = session.cli.active_cli = "agy"
    session.tool.interactive_cmd = ["agy"]
    session.resume_token = conversation
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    driver.sessions.add(paths["session_name"])
    # В pane.log последний сигнал — blocked (как в s30 после Approve plan), done не пришёл.
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("\x1b]7501;state=working:app=antigravity\x07")
        handle.write("\x1b]7501;state=blocked:kind=permission:app=antigravity:msg=QXBwcm92ZSBwbGFu\x07")

    base_now = time.time()
    clock = {"now": base_now}
    monkeypatch.setattr("app.services.cli_backends.tmux_backend.time.time", lambda: clock["now"])

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="s30-missing-done",
        started_at=base_now - 1,
        offset=0,
        prompt="plan and execute",
        dest={"kind": "telegram", "chat_id": 42},
        transcript_locator=TranscriptLocator(
            provider="agy",
            path=str(transcript),
            start_offset=0,
            session_id=conversation,
        ),
    )

    async def write_reply_and_advance() -> None:
        await asyncio.sleep(0.03)
        transcript.write_text(
            json.dumps({
                "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                "content": "Итоговый отчёт готов", "created_at": _iso_utc(int(base_now)),
            }) + "\n",
            encoding="utf-8",
        )
        await asyncio.sleep(0.03)
        clock["now"] = base_now + 4.0

    task = asyncio.create_task(write_reply_and_advance())
    try:
        result = await asyncio.wait_for(backend.recover(session, request), timeout=2)
    finally:
        await task

    assert result.text == "Итоговый отчёт готов"
    assert result.diagnostics["completion_source"] == "agy-idle-screen"


async def _wait_for_preview(session, timeout: float = 5.0) -> str:
    """Ждёт текст, который монитор отдаёт в превью, не дожидаясь конца хода."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = str(getattr(session, "_tmux_assistant_preview_text", "") or getattr(session, "_tmux_choice_text", ""))
        if value:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError("монитор не отдал текст в превью")


def test_tmux_runtime_paths_are_stable_across_thread_rebind(tmp_path):
    backend = TmuxExecutionBackend(driver=FakeTmuxDriver(), poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.conversation_scope = SimpleNamespace(
        chat_id=-100777,
        message_thread_id=10,
        session_uid="thread:-100777:10",
    )
    before = backend.paths(session)

    session.conversation_scope = SimpleNamespace(
        chat_id=-100777,
        message_thread_id=20,
        session_uid="thread:-100777:20",
    )
    after = backend.paths(session)

    other_session = _session(tmp_path)
    other_session.id = "s2"
    other_session.conversation_scope = session.conversation_scope
    other = backend.paths(other_session)

    assert after["runtime_dir"] == before["runtime_dir"]
    assert after["session_name"] == before["session_name"]
    assert other["runtime_dir"] != before["runtime_dir"]
    assert other["session_name"] != before["session_name"]


def test_tmux_attach_command_uses_exact_session_name_and_tmux_user(tmp_path):
    session = _session(tmp_path)
    session.tool.tmux_user = "claude-bot"
    session_name = TmuxExecutionBackend().paths(session)["session_name"]

    command = build_tmux_attach_command(session)

    assert command == f"su - claude-bot -c 'tmux attach-session -r -t {session_name}'"


@pytest.mark.asyncio
async def test_tmux_backend_run_returns_delta_and_state(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    result = await backend.run(
        session,
        "do work",
        request_context={
            "prompt": "do work",
            "dest": {"kind": "telegram", "chat_id": 42, "message_thread_id": 7},
        },
    )
    status = await backend.status(session)
    last_request = TmuxExecutionBackend._read_last_request(backend.paths(session))

    assert result.text == "assistant answer"
    assert result.backend == "tmux"
    assert result.abnormal_stop is False
    assert status.state == "idle"
    assert driver.new_session_commands
    assert "-p" not in driver.new_session_commands[0][2]
    assert driver.loaded_buffer_name == driver.pasted_buffer_name
    assert str(driver.loaded_buffer_name).startswith("cli-proxy-")
    assert driver.paste_delete is True
    assert driver.deleted_buffers == []
    assert last_request["prompt"] == "do work"
    assert last_request["dest"] == {"kind": "telegram", "chat_id": 42, "message_thread_id": 7}
    assert last_request["delivery_state"] == "pending"


@pytest.mark.asyncio
async def test_tmux_backend_passes_session_identity_env_to_new_session(tmp_path):
    # T4: без env native-хуки CLI пишут события со своим session_id, который никогда
    # не совпадает с session_uid бота — связать событие с сессией бота невозможно.
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    await backend.run(
        session,
        "do work",
        request_context={
            "prompt": "do work",
            "dest": {"kind": "telegram", "chat_id": 42, "message_thread_id": 7},
        },
    )

    assert driver.new_session_envs
    assert driver.new_session_envs[-1] == {"CLI_PROXY_SESSION_UID": "chat:1:s1"}


@pytest.mark.asyncio
async def test_tmux_backend_env_uid_matches_canonical_uid_for_desktop_session(tmp_path):
    # У desktop-сессии нет scope-токена, и локальный _session_uid дал бы "s1",
    # тогда как события пишутся под session_runtime_uid == "desktop:s1". Разойдись
    # они здесь, хук нельзя было бы связать с сессией именно в этом случае.
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.conversation_scope = None

    await backend.run(
        session,
        "do work",
        request_context={"prompt": "do work", "dest": {"kind": "desktop"}},
    )

    assert driver.new_session_envs
    assert driver.new_session_envs[-1] == {"CLI_PROXY_SESSION_UID": session_runtime_uid(session)}
    assert driver.new_session_envs[-1]["CLI_PROXY_SESSION_UID"] == "desktop:s1"


@pytest.mark.asyncio
async def test_tmux_backend_prefers_structured_transcript_and_persists_locator(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "garbled terminal repaint"
    transcript_path = tmp_path / "structured.jsonl"
    locator = TranscriptLocator(
        provider="claude",
        path=str(transcript_path),
        start_offset=17,
        session_id="structured-session",
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Чистый структурированный ответ",
                activity=(("tool_event", "Bash"), ("assistant_text", "Чистый структурированный ответ")),
                complete=True,
                available=True,
                recognized=True,
                session_id="structured-session",
                locator=locator,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    progress_updates = []
    session._update_activity = lambda text, **kwargs: progress_updates.append((kwargs["tick_kind"], text))

    result = await asyncio.wait_for(
        backend.run(
            session,
            "do work",
            request_context={
                "prompt": "do work",
                "dest": {"kind": "telegram", "chat_id": 42},
            },
        ),
        timeout=1,
    )
    last_request = TmuxExecutionBackend._read_last_request(backend.paths(session))

    assert result.text == "Чистый структурированный ответ"
    assert result.abnormal_stop is False
    assert result.diagnostics["completion_source"] == "transcript"
    assert driver.sent_ctrl_c is False
    assert progress_updates == [("tool_event", "Bash"), ("assistant_text", "Чистый структурированный ответ")]
    assert session.last_assistant_text_value == "Чистый структурированный ответ"
    assert session.resume_token == "structured-session"
    assert last_request["transcript_provider"] == "claude"
    assert last_request["transcript_path"] == str(transcript_path)
    assert last_request["transcript_offset"] == 17
    assert last_request["transcript_session_id"] == "structured-session"


@pytest.mark.asyncio
async def test_tmux_backend_uses_structured_transcript_without_request_context(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    locator = TranscriptLocator(
        provider="claude",
        path=str(tmp_path / "structured.jsonl"),
        start_offset=0,
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            assert kwargs["started_at"]

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Структурированный ответ прямого вызова",
                complete=True,
                available=True,
                recognized=True,
                locator=locator,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)

    result = await backend.run(_session(tmp_path), "do work")

    assert result.text == "Структурированный ответ прямого вызова"
    assert result.abnormal_stop is False
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_waits_for_structured_completion_after_pane_done(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    locator = TranscriptLocator(
        provider="claude",
        path=str(tmp_path / "structured.jsonl"),
        start_offset=0,
        session_id="structured-session",
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            self.poll_count = 0

        def poll(self):
            self.poll_count += 1
            if self.poll_count == 1:
                return TranscriptPollResult(
                    assistant_text="Промежуточный ответ",
                    available=True,
                    recognized=True,
                    locator=locator,
                )
            return TranscriptPollResult(
                assistant_text="Финал из transcript",
                complete=True,
                available=True,
                recognized=True,
                locator=locator,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    result = await backend.run(
        session,
        "do work",
        request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
    )

    assert result.text == "Финал из transcript"
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_observe_honors_transcript_completion(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            # Читатель сообщает состояние текущего хода, старое завершение уже сброшено.
            return TranscriptPollResult(
                assistant_text="Новый текст живого агента",
                complete=True,
                available=True,
                recognized=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.3,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("старый ответ\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="req-1",
        started_at=time.time(),
        offset=0,
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
        observe=True,
    )
    started_at = time.time()
    result = await asyncio.wait_for(backend.recover(session, request), timeout=5)

    assert result.text == "Новый текст живого агента"
    assert result.diagnostics["completion_source"] == "transcript"
    assert time.time() - started_at < 0.3


@pytest.mark.asyncio
async def test_tmux_backend_keeps_turn_while_background_agent_log_grows(tmp_path, monkeypatch):
    """Пока журнал агента растёт или агенты ещё числятся живыми, превью не снимается.

    После остановки роста ход закрывается только когда счётчик агентов падает до нуля.
    """
    driver = FakeTmuxDriver()
    agent_log = tmp_path / "agent.jsonl"
    agent_log.write_text("{}\n", encoding="utf-8")
    stop_growth = asyncio.Event()
    pending = {"count": 2}

    class BackgroundAgentsReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Запустил агентов",
                complete=True,
                available=True,
                recognized=True,
                background_pending=pending["count"],
                subagent_labels=("Проверить тесты",) if pending["count"] else (),
            )

        def get_all_relevant_paths(self):
            return [str(agent_log)]

    async def _grow_agent_log() -> None:
        while not stop_growth.is_set():
            with agent_log.open("a", encoding="utf-8") as handle:
                handle.write('{"tick": true}\n')
            await asyncio.sleep(0.05)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", BackgroundAgentsReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=5.0,
        answer_idle_sec=0.3,
    )
    session = _session(tmp_path)
    grow_task = asyncio.create_task(_grow_agent_log())
    monitor = asyncio.create_task(
        backend.run(
            session,
            "do work",
            request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
        )
    )
    try:
        await _wait_for_preview(session)
        assert session._assistant_preview_subagents == (2, ("Проверить тесты",))
        await asyncio.sleep(0.5)
        assert not monitor.done()
        stop_growth.set()
        await asyncio.sleep(0.5)
        assert not monitor.done()
        pending["count"] = 0
        result = await asyncio.wait_for(monitor, timeout=2)
    finally:
        stop_growth.set()
        grow_task.cancel()
        with suppress(asyncio.CancelledError):
            await grow_task
        if not monitor.done():
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor

    assert result.text == "Запустил агентов"
    assert session._assistant_preview_subagents == (0, ())
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_delivers_stable_unrecognized_answer_without_deadman_wait(tmp_path, monkeypatch):
    """Ответ без распознанного журнала по-прежнему доставляется по тишине."""
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "Готовый ответ"

    class StableAnswerReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                available=True,
                recognized=False,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", StableAnswerReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=5.0,
        answer_idle_sec=0.2,
    )
    started_at = time.time()

    result = await asyncio.wait_for(
        backend.run(
            _session(tmp_path),
            "do work",
            request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
        ),
        timeout=2,
    )

    assert result.text == "Готовый ответ"
    assert result.diagnostics["completion_source"] == "answer-idle"
    assert time.time() - started_at < 2


@pytest.mark.asyncio
async def test_tmux_backend_holds_text_while_background_agents_are_pending(tmp_path, monkeypatch):
    """Текст уже есть, но агенты ещё работают: 30 секунд ход не закрывают.

    Закрывает только общий предел тишины. Дольше этого молчания ход не живёт.
    """
    driver = FakeTmuxDriver()

    class PendingAgentsReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Промежуточный статус",
                complete=True,
                available=True,
                recognized=True,
                background_pending=2,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", PendingAgentsReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=0.45,
        answer_idle_sec=0.1,
    )
    started_at = time.time()

    result = await asyncio.wait_for(
        backend.run(
            _session(tmp_path),
            "do work",
            request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
        ),
        timeout=2,
    )

    assert result.text == "Промежуточный статус"
    assert result.diagnostics["completion_source"].endswith("quiet-timeout")
    assert time.time() - started_at >= 0.45


def test_tmux_backend_quiet_timeout_defaults_to_ten_minutes():
    backend = TmuxExecutionBackend(driver=FakeTmuxDriver())

    assert backend.quiet_timeout_sec == 600


@pytest.mark.asyncio
async def test_tmux_backend_waits_when_agent_count_is_missing(tmp_path, monkeypatch):
    """Запись «шаг закончен» без числа агентов ход сразу не закрывает."""
    driver = FakeTmuxDriver()

    class UnknownPendingReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Готовый ответ",
                complete=True,
                available=True,
                recognized=True,
                background_pending=0,
                background_agents_settled=False,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", UnknownPendingReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=5.0,
        answer_idle_sec=0.25,
    )
    started_at = time.time()

    result = await asyncio.wait_for(
        backend.run(
            _session(tmp_path),
            "do work",
            request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
        ),
        timeout=2,
    )

    assert result.text == "Готовый ответ"
    assert result.diagnostics["completion_source"] == "answer-idle"
    assert time.time() - started_at >= 0.25


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli", "answer", "pane"),
    [
        ("claude", "Готово", "Cooked for 10m 42s · done 7:14 AM · 4 shells still running"),
        ("codex", "Бот видит фразу 4 shells still running.", "• Бот видит фразу 4 shells still running."),
    ],
)
async def test_tmux_backend_returns_completed_answer_with_shells_message(tmp_path, cli, answer, pane):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=0.45,
        answer_idle_sec=0.1,
    )
    session = _session(tmp_path)
    session.tool.name = cli
    session.cli.active_cli = cli
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    Path(paths["pane_log"]).write_text(f"{pane}\n", encoding="utf-8")

    started_at = time.time()
    transcript = _write_cli_transcript(
        cli=cli, workdir=session.workdir, session_id=driver.fallback_session_id, text=answer,
    )
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="shells-1",
        started_at=started_at,
        offset=0,
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
        transcript_locator=TranscriptLocator(provider=cli, path=str(transcript), start_offset=0),
    )
    result = await asyncio.wait_for(backend.recover(session, request), timeout=2)

    assert result.text == answer
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_waits_deadman_when_answer_never_appears(tmp_path, monkeypatch):
    """Без текста ответа короткая пауза ход не закрывает."""
    driver = FakeTmuxDriver()

    class SilentTranscriptReader:
        def __init__(self, **kwargs):
            self.locator = None

        def poll(self):
            return TranscriptPollResult()

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SilentTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=0.35,
        answer_idle_sec=0.05,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("экран без ответа\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="silent-1",
        started_at=time.time(),
        offset=os.path.getsize(paths["pane_log"]),
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
    )
    started_at = time.time()
    result = await asyncio.wait_for(backend.recover(session, request), timeout=2)

    assert result.diagnostics["completion_source"].endswith("quiet-timeout")
    assert time.time() - started_at >= 0.35


@pytest.mark.asyncio
async def test_tmux_backend_finishes_immediately_without_background_agents(tmp_path, monkeypatch):
    """Обычный конец хода без фоновых агентов по-прежнему сразу закрывает чтение."""
    driver = FakeTmuxDriver()

    class FinishedReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Готово",
                complete=True,
                available=True,
                recognized=True,
                background_pending=0,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FinishedReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=5.0,
        answer_idle_sec=5.0,
    )
    started_at = time.time()

    result = await asyncio.wait_for(
        backend.run(
            _session(tmp_path),
            "do work",
            request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
        ),
        timeout=2,
    )

    assert result.text == "Готово"
    assert result.diagnostics["completion_source"] == "transcript"
    assert time.time() - started_at < 1.5


@pytest.mark.asyncio
async def test_tmux_backend_observe_honors_completion_that_arrives_while_watching(tmp_path, monkeypatch):
    """Конец хода, пришедший уже во время наблюдения, закрывает его сразу."""
    driver = FakeTmuxDriver()

    class RisingCompletionReader:
        def __init__(self, **kwargs):
            self.polls = 0

        def poll(self):
            self.polls += 1
            if self.polls == 1:
                return TranscriptPollResult(
                    assistant_text="ещё думаю",
                    complete=False,
                    available=True,
                    recognized=True,
                )
            return TranscriptPollResult(
                assistant_text="Готово",
                complete=True,
                available=True,
                recognized=True,
                background_pending=0,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", RisingCompletionReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=5.0,
        answer_idle_sec=5.0,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("старый ответ\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="observe-rising",
        started_at=time.time(),
        offset=os.path.getsize(paths["pane_log"]),
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
        observe=True,
    )
    started_at = time.time()
    result = await asyncio.wait_for(backend.recover(session, request), timeout=1)

    assert result.text == "Готово"
    assert result.diagnostics["completion_source"] == "transcript"
    assert time.time() - started_at < 1


@pytest.mark.asyncio
async def test_tmux_backend_observe_returns_model_capacity_error_immediately(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    error = "Selected model is at capacity. Please try a different model."

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text=error,
                complete=True,
                available=True,
                recognized=True,
                terminal_error=error,
                retry_prompt="Какой статус?",
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=30.0,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("⚠ 1 warning · f2 to view\n")
    backend._write_last_request(
        paths,
        {
            "request_id": "req-1",
            "prompt": "старый запрос",
            "dest": {"kind": "telegram", "chat_id": 42},
        },
    )
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="req-1",
        started_at=time.time(),
        offset=0,
        prompt="старый запрос",
        dest={"kind": "telegram", "chat_id": 42},
        observe=True,
    )

    result = await asyncio.wait_for(backend.recover(session, request), timeout=2)

    assert result.text == error
    assert result.diagnostics["completion_source"] == "transcript-error"
    assert result.diagnostics["retry_prompt"] == "Какой статус?"
    stored = backend._read_last_request(paths)
    assert stored["retry_prompt"] == "Какой статус?"


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_starts_from_current_tail(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("уже доставленный вывод\n")
    transcript_path = tmp_path / "rollout.jsonl"
    transcript_path.write_text('{"type": "event_msg"}\n', encoding="utf-8")
    backend._write_last_request(
        paths,
        {
            "request_id": "req-1",
            "started_at": 10.0,
            "offset": 0,
            "prompt": "исходный промпт",
            "dest": {"kind": "telegram", "chat_id": 42},
            "delivery_state": "delivered",
            "transcript_provider": "claude",
            "transcript_path": str(transcript_path),
            "transcript_offset": 0,
            "transcript_session_id": "sess-1",
        },
    )

    request = await backend.build_observe_request(session)

    assert request is not None
    assert request.request_id == "req-1"
    # Уже отданный вывод не перечитывается: курсоры стоят на текущем конце.
    assert request.offset == os.path.getsize(paths["pane_log"])
    assert request.dest == {"kind": "telegram", "chat_id": 42}
    assert request.transcript_locator is not None
    assert request.transcript_locator.start_offset == transcript_path.stat().st_size


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_skips_idle_pane_on_startup(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("давно доставленный вывод\n")
    stale = time.time() - 600
    os.utime(paths["pane_log"], (stale, stale))
    backend._write_last_request(
        paths,
        {"request_id": "req-1", "delivery_state": "delivered", "dest": {"kind": "telegram", "chat_id": 42}},
    )

    # Автоподхват на старте: pane молчит, занимать сессию наблюдением не за чем.
    assert await backend.build_observe_request(session, require_recent_activity=True) is None
    # По прямой команде пользователя наблюдение начинается без этой проверки.
    assert await backend.build_observe_request(session) is not None


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_picks_up_live_pane_on_startup(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("CLI печатает прямо сейчас\n")
    backend._write_last_request(
        paths,
        {"request_id": "req-1", "delivery_state": "delivered", "dest": {"kind": "telegram", "chat_id": 42}},
    )

    request = await backend.build_observe_request(session, require_recent_activity=True)

    assert request is not None
    assert request.observe is True
    assert request.offset == os.path.getsize(paths["pane_log"])


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_picks_up_pane_with_growing_transcript(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("экран стоит на месте\n")
    stale = time.time() - 600
    os.utime(paths["pane_log"], (stale, stale))
    transcript_path = tmp_path / "rollout.jsonl"
    transcript_path.write_text('{"type": "event"}\n', encoding="utf-8")
    backend._write_last_request(
        paths,
        {
            "request_id": "req-1",
            "delivery_state": "delivered",
            "dest": {"kind": "telegram", "chat_id": 42},
            "transcript_provider": "codex",
            "transcript_path": str(transcript_path),
        },
    )

    # Экран замер на долгом инструменте, но CLI пишет в журнал — он работает.
    request = await backend.build_observe_request(session, require_recent_activity=True)

    assert request is not None
    assert request.observe is True


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_skips_pane_with_stale_transcript(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("давно доставленный вывод\n")
    transcript_path = tmp_path / "rollout.jsonl"
    transcript_path.write_text('{"type": "event"}\n', encoding="utf-8")
    stale = time.time() - 600
    os.utime(paths["pane_log"], (stale, stale))
    os.utime(transcript_path, (stale, stale))
    backend._write_last_request(
        paths,
        {
            "request_id": "req-1",
            "delivery_state": "delivered",
            "dest": {"kind": "telegram", "chat_id": 42},
            "transcript_provider": "codex",
            "transcript_path": str(transcript_path),
        },
    )

    # Не растёт ни экран, ни журнал — активного в pane ничего нет.
    assert await backend.build_observe_request(session, require_recent_activity=True) is None


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_requires_live_session(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    backend._write_last_request(paths, {"request_id": "req-1", "delivery_state": "delivered"})

    assert await backend.build_observe_request(session) is None


@pytest.mark.asyncio
async def test_tmux_backend_observe_request_requires_known_request(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)

    assert await backend.build_observe_request(session) is None


@pytest.mark.asyncio
async def test_tmux_backend_falls_back_to_pane_for_unrecognized_transcript(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                available=True,
                recognized=False,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)

    result = await asyncio.wait_for(
        backend.run(
            session,
            "do work",
            request_context={"prompt": "do work", "dest": {"kind": "telegram", "chat_id": 42}},
        ),
        timeout=5,
    )

    # Журнал не распознан, конца хода взять неоткуда — ход закрывает тишина.
    assert result.text == "assistant answer"
    assert result.abnormal_stop is False
    assert result.diagnostics["completion_source"] == "pane-quiet-timeout"


def _preview_recording_session(tmp_path):
    """Сессия, запоминающая каждую запись в превью (last_assistant_text_value)."""
    base = _session(tmp_path)
    history: list[str] = []

    class _Rec(SimpleNamespace):
        def __setattr__(self, name, value):
            object.__setattr__(self, name, value)
            if name == "last_assistant_text_value" and value:
                history.append(value)

    session = _Rec(**vars(base))
    session.preview_history = history
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("pane_text", [
    "• Ran ls -la /tmp\n  drwxr-xr-x host_bwrap\n  -rw-r--r-- secrets.txt",
    "Пример упражнения:\n> 1. Какие варианты вы рассматриваете?\n> 2. Что для вас важнее всего?",
])
async def test_tmux_backend_preview_skips_tool_output_while_transcript_is_authoritative(tmp_path, monkeypatch, pane_text):
    # Пока распознанный транскрипт ещё не отдал ответ агента (идёт работа
    # инструментов), в превью не должен просачиваться экран панели с их выводом.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = pane_text

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            self._polls = 0

        def poll(self):
            self._polls += 1
            if self._polls < 3:
                # Фаза инструментов: ход распознан, но ответа агента ещё нет.
                return TranscriptPollResult(assistant_text="", available=True, recognized=True)
            return TranscriptPollResult(
                assistant_text="Готово: собрал три файла",
                complete=True,
                available=True,
                recognized=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=1.0,
    )
    session = _preview_recording_session(tmp_path)

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert result.text == "Готово: собрал три файла"
    assert result.diagnostics["completion_source"] == "transcript"
    assert session.last_assistant_text_value == "Готово: собрал три файла"
    assert session.preview_history == ["Готово: собрал три файла"]
    assert all("Ran ls" not in value for value in session.preview_history)


@pytest.mark.asyncio
async def test_tmux_backend_keeps_transcript_when_pane_choice_has_no_options(tmp_path, monkeypatch):
    # Экран TUI перерисован так, что варианты не читаются, а транскрипт распознан:
    # раньше сырой буфер экрана вытеснял текст из JSONL и уходил в чат целиком.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "• Ran find /tmp -name 'host_bwrap' -printf '%T@ %p\\n' | sort -nr\n"
        "  1754161234.5678900 /tmp/pytest-of-root/pytest-242/host_bwrap\n"
        "  1754161200.1234500 /tmp/pytest-of-root/pytest-241/host_bwrap\n"
        "Enter selection [1-2]:"
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Чистый ответ из JSONL",
                available=True,
                recognized=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.3,
    )
    session = _session(tmp_path)

    task = asyncio.create_task(backend.run(session, "do work"))
    try:
        assert await _wait_for_preview(session) == "Чистый ответ из JSONL"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_tmux_backend_reports_only_menu_block_for_real_choice(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "• Ran pytest -q\n"
        "  120 passed\n"
        "\n"
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No, tell Claude what to do differently"
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(available=True, recognized=False)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.1,
    )
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    task = asyncio.create_task(backend.run(session, "do work"))
    try:
        assert await _wait_for_preview(session) == (
            "Do you want to proceed?\n❯ 1. Yes\n2. No, tell Claude what to do differently"
        )
        from sessions.session_run_service import SessionRunService

        questions = []

        async def send_question(*args, **kwargs):
            questions.append((args[4], args[5]))

        service = SessionRunService(
            bot_app=SimpleNamespace(
                _send_ask_question=send_question,
                ui_state=SimpleNamespace(pending_questions={}),
            ),
            persist_sessions=lambda: None,
            mode_tasks_list=lambda **kwargs: [],
            mode_tasks_create=lambda **kwargs: None,
            log_cli_dialog=lambda *args, **kwargs: None,
            reset_session_fields_like_sessions_reset=lambda *args, **kwargs: None,
        )
        session.tool.execution_backends = ["tmux"]
        session.tool.default_execution_backend = "tmux"
        await service._upsert_telegram_assistant_preview(
            session, {"kind": "telegram", "chat_id": 123}, object(), getattr(session, "last_assistant_text_value", ""),
        )
        assert questions == [("Do you want to proceed?", ["1. Yes", "2. No, tell Claude what to do differently"])]
        # Вопрос уходит в чат из превью, поэтому тишина на экране — это ожидание
        # ответа, а не конец хода: таймаут её не закрывает.
        await asyncio.sleep(0.3)
        assert task.done() is False
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_tmux_backend_does_not_revive_choice_scrolled_off_screen(tmp_path, monkeypatch):
    # Меню осталось в истории прокрутки, на экране уже другая работа.
    # Его нельзя подменять блоком кнопок и нельзя спрашивать заново.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No\n"
        + "\n".join(f"working {index}" for index in range(80))
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(available=True, recognized=False)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.1,
    )
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert "working 79" in result.text
    assert result.text != "Do you want to proceed?\n❯ 1. Yes\n2. No"
    assert result.diagnostics["completion_source"] == "pane-quiet-timeout"

    questions = []

    async def send_question(*args, **kwargs):
        questions.append((args, kwargs))

    async def send_preview(_context, *, text, **kwargs):
        return SimpleNamespace(message_id=43)

    from sessions.session_run_service import SessionRunService

    service = SessionRunService(
        bot_app=SimpleNamespace(
            _send_ask_question=send_question,
            _send_message=send_preview,
            ui_state=SimpleNamespace(pending_questions={}),
        ),
        persist_sessions=lambda: None,
        mode_tasks_list=lambda **kwargs: [],
        mode_tasks_create=lambda **kwargs: None,
        log_cli_dialog=lambda *args, **kwargs: None,
        reset_session_fields_like_sessions_reset=lambda *args, **kwargs: None,
    )
    session.tool.execution_backends = ["tmux"]
    session.tool.default_execution_backend = "tmux"
    session.send_lock = asyncio.Lock()
    session.assistant_preview_message_id = None
    session.assistant_preview_last_value = None
    session.assistant_preview_creation_attempted = False
    await service._upsert_telegram_assistant_preview(
        session,
        {"kind": "telegram", "chat_id": 123},
        object(),
        result.text,
    )
    assert questions == []


@pytest.mark.asyncio
async def test_tmux_backend_shows_later_reply_when_old_menu_left_the_screen(tmp_path, monkeypatch):
    # Старое меню осталось в истории прокрутки. Новые реплики Claude лежат в журнале
    # и должны сменять превью. Раньше меню забирало превью себе, и первая реплика замирала.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No\n"
        + "\n".join(f"working {index}" for index in range(80))
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            self._polls = 0

        def poll(self):
            self._polls += 1
            if self._polls < 3:
                return TranscriptPollResult(
                    assistant_text="Три агента планирования запущены.",
                    available=True,
                    recognized=True,
                )
            return TranscriptPollResult(
                assistant_text="Правки ядра готовы: 13 069 проверок, 0 ошибок.",
                available=True,
                recognized=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=5.0,
    )
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    task = asyncio.create_task(backend.run(session, "do work"))
    try:
        deadline = time.monotonic() + 5
        last = ""
        while time.monotonic() < deadline:
            last = str(getattr(session, "last_assistant_text_value", "") or "")
            if "Правки ядра готовы" in last:
                break
            await asyncio.sleep(0.01)
        assert "Правки ядра готовы" in last
        assert "Do you want to proceed?" not in last
        assert task.done() is False
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_tmux_backend_preview_includes_thinking_and_final_answer_does_not(tmp_path, monkeypatch):
    # Заметки видны в превью рядом с репликой. В итоговый ответ они не входят.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "working"

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Задача E готова.",
                thinking_text="Замечания по H устранены.",
                complete=True,
                available=True,
                recognized=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=5.0,
    )
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert result.text == "Задача E готова."
    assert session.last_assistant_text_value == "Задача E готова."
    assert session._tmux_assistant_preview_text == "Задача E готова.\n\nЗамечания по H устранены."
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_closes_turn_on_choice_without_preview(tmp_path, monkeypatch):
    # Без превью вопрос кнопками не уходит, отвечать на него некому: ход
    # закрывается по тишине, а меню попадает в чат обычным текстом.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No, tell Claude what to do differently"
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(available=True, recognized=False)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.1,
    )
    session = _session(tmp_path)

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert result.text == (
        "Do you want to proceed?\n❯ 1. Yes\n2. No, tell Claude what to do differently"
    )
    assert result.diagnostics["completion_source"] == "pane-quiet-timeout"


@pytest.mark.asyncio
async def test_tmux_backend_diagnostics_report_title_status_and_bell(tmp_path, caplog):
    # Полный прогон backend.run() должен прокидывать OSC-статус и счётчик
    # звонков в diagnostics: это чисто диагностические поля, ход они не закрывают.
    driver = FakeTmuxDriver()
    driver.response_text = "\x1b]0;✳ claude idle\x07\x07assistant answer"
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    with caplog.at_level(logging.INFO, logger=tmux_backend_module.__name__):
        result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert result.diagnostics["title_status"] == "idle"
    assert result.diagnostics["bell_count"] == "1"
    # Сигналы обязаны быть наблюдаемы: diagnostics никто не читает, журнал - да.
    assert "title_status=idle bells=1" in caplog.text


@pytest.mark.asyncio
async def test_tmux_backend_transcript_completion_overrides_permission_title(tmp_path, monkeypatch):
    # Критическая гарантия консервативного принципа: транскрипт остаётся
    # единственным авторитетным источником завершения хода. Даже если панель
    # одновременно показывает "✋", распознанный и завершённый транскрипт
    # закрывает ход штатно, а не через title-сигнал.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "\x1b]0;✋ gemini waiting for permission\x07финальный ответ"

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="финальный ответ",
                available=True,
                recognized=True,
                complete=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=5.0,
    )
    session = _session(tmp_path)
    session.cli.active_cli = "gemini"
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert result.diagnostics["completion_source"] == "transcript"
    assert result.text == "финальный ответ"


@pytest.mark.asyncio
async def test_tmux_backend_diagnostics_ignore_false_positive_title(tmp_path, monkeypatch):
    # "reworking" в пути — не статус: generic-регулярка с границами слова не
    # должна сработать на "~/project/reworking".
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "\x1b]0;~/project/reworking\x07assistant answer"

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(available=True, recognized=False)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.1,
    )
    session = _session(tmp_path)
    session.cli.active_cli = "codex"

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    assert result.diagnostics["title_status"] == ""


@pytest.mark.asyncio
async def test_tmux_backend_permission_title_does_not_block_quiet_timeout(tmp_path, monkeypatch):
    # Заголовок "ждёт разрешения" не удерживает ход: если транскрипт никогда не
    # становится recognized (сломанный ридер, неизвестный формат), quiet_timeout
    # обязан сработать как страховка, а не дать ходу висеть бессрочно.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "\x1b]0;✋ gemini waiting for permission\x07обычный текст без признаков вопроса"

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(available=True, recognized=False)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.1,
    )
    session = _session(tmp_path)
    session.cli.active_cli = "gemini"
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    # Ограниченный таймаут сам по себе доказывает отсутствие вечного зависания.
    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=3)

    assert result.diagnostics["completion_source"] == "pane-quiet-timeout"


@pytest.mark.asyncio
async def test_tmux_backend_text_choice_hold_ignores_concurrent_permission_title(tmp_path, monkeypatch):
    # F1c регрессия: когда awaiting_choice поднят текстовым детектором меню
    # (а не только title-сигналом), quiet_timeout по-прежнему НЕ закрывает ход
    # при choice_holds_turn=True — даже если заголовок панели одновременно
    # показывает "✋". title_permission_hold не должен трогать этот путь.
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "\x1b]0;✋ gemini waiting for permission\x07"
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No, tell Claude what to do differently"
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(available=True, recognized=False)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.1,
    )
    session = _session(tmp_path)
    session.cli.active_cli = "gemini"
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))

    task = asyncio.create_task(backend.run(session, "do work"))
    try:
        await asyncio.sleep(0.3)
        assert task.done() is False
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_tmux_backend_sends_plain_input_to_active_session(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": 1.0,
        },
    )

    assert await backend.is_active(session) is True
    await backend.send_input(session, "steer the active request")

    state = TmuxExecutionBackend._read_state(paths)
    assert driver.sent_prompts[-1] == "steer the active request"
    assert driver.paste_delete is True
    paste_index = driver.events.index("paste_buffer")
    enter_index = driver.events.index("send_enter")
    assert "capture_pane" in driver.events[paste_index + 1:enter_index]
    assert state["state"] == "active"
    assert state["active_request_id"] == "request-1"
    assert state["last_activity_at"] > 1.0


@pytest.mark.asyncio
async def test_tmux_backend_sends_choice_as_key_events(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": 1.0,
        },
    )
    driver.loaded_prompt_path = str(tmp_path / "choice.txt")
    (tmp_path / "choice.txt").write_text("1", encoding="utf-8")

    await backend.send_choice(session, "1")

    assert driver.sent_key_sequences == [(paths["pane_target"], ("1",))]
    assert driver.events[-1] == "send_enter"

    await backend.send_choice(session, "y")

    assert driver.sent_key_sequences[-1] == (paths["pane_target"], ("y",))
    assert driver.events[-1] == "send_enter"


_OTHER_TEXT_PROMPT = "Enter text for option 5 (Other), or Escape for the list:"


def _activate_tmux(backend, session, driver):
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": 1.0,
        },
    )
    return paths


@pytest.mark.asyncio
async def test_tmux_multiple_choice_waits_for_typed_numbers_before_enter(tmp_path):
    from sessions.session_run_service import SessionRunService

    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    paths = _activate_tmux(backend, session, driver)

    async def send_enter(pane_target):
        assert pane_target == paths["pane_target"]
        driver.events.append("send_enter")

    driver.send_enter = send_enter
    pane = (
        "Questions: Changes, Details\n> Which changes?\n1. First\n2. Second\n3. Other\n"
        "Select with numbers [1-3] (comma- or space-separated\n"
        "for several). Then Enter to Next, bare Enter for defaults, or Escape to cancel:"
    )
    question, options = SessionRunService._parse_cli_choice_question(pane)
    footer = SessionRunService._tmux_multi_select_footer(pane)
    assert footer
    assert SessionRunService._is_cli_choice_question(pane)
    preview = SessionRunService._choice_preview_text(question, options, "3", footer)
    assert SessionRunService._tmux_multi_select_footer(preview) == footer
    assert SessionRunService._parse_cli_choice_question(preview) == (question, options)
    qid = SessionRunService._tmux_choice_question_id(session.id, question, options)

    driver.capture_outputs = [pane + " 1,2", pane, pane, pane + " 1", pane + " 1,\n2", pane]
    with pytest.raises(TmuxDriverError, match="changed or already has input"):
        await backend.send_choice(session, "1,2", multi_question_id=qid)
    await backend.send_choice(session, "1,2", multi_question_id=qid)
    with pytest.raises(TmuxDriverError, match="already answered"):
        await backend.send_choice(session, "1,2", multi_question_id=qid)

    assert driver.sent_prompts == ["1,2"]
    assert driver.sent_key_sequences == []
    typed = driver.events.index("type_text")
    submitted = driver.events.index("send_enter")
    assert driver.events[typed + 1:submitted] == ["capture_pane"] * 3


@pytest.mark.asyncio
async def test_tmux_multiple_choice_does_not_submit_partial_input(tmp_path, monkeypatch):
    from sessions.session_run_service import SessionRunService

    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    pane = (
        "Question: Items\n> Which items?\n1. First\n2. Second\n3. Other\n"
        "Select with numbers [1-3] (comma- or space-separated for several). Then Enter to Submit or Escape to cancel:"
    )
    question, options = SessionRunService._parse_cli_choice_question(pane)
    qid = SessionRunService._tmux_choice_question_id(session.id, question, options)
    driver.capture_outputs = [pane, pane + " 1"]
    ticks = iter([0.0, 1.0, 3.0])
    monkeypatch.setattr(tmux_backend_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: next(ticks)))

    with pytest.raises(TmuxDriverError, match="multiple-choice input was not accepted"):
        await backend.send_choice(session, "1,2", multi_question_id=qid)

    assert driver.sent_prompts == ["1,2"]
    assert "send_enter" not in driver.events
    assert qid not in getattr(session, "_answered_tmux_choice_ids", ())


@pytest.mark.asyncio
async def test_send_other_text_types_when_field_is_already_open(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [_OTHER_TEXT_PROMPT, _OTHER_TEXT_PROMPT, "pasted"]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)

    await backend.send_other_text(session, "Кухня мира", choice_number="5")

    assert driver.sent_key_sequences == []
    assert driver.sent_prompts == ["Кухня мира"]
    assert "type_text" in driver.events
    assert "paste_buffer" not in driver.events


@pytest.mark.asyncio
async def test_send_other_text_opens_field_before_typing(tmp_path):
    driver = FakeTmuxDriver()
    menu = "5. Other\n6. Chat about this\nSelect with numbers [1-6]. Then Enter to submit:"
    driver.capture_outputs = [menu, _OTHER_TEXT_PROMPT, _OTHER_TEXT_PROMPT, "pasted"]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = _activate_tmux(backend, session, driver)
    dummy = tmp_path / "digit.txt"
    dummy.write_text("5", encoding="utf-8")
    driver.loaded_prompt_path = str(dummy)

    await backend.send_other_text(session, "Кухня мира", choice_number="5")

    assert driver.sent_key_sequences == [(paths["pane_target"], ("5",))]
    assert driver.sent_prompts[-1] == "Кухня мира"
    digit_enter = driver.events.index("send_enter")
    typed_at = driver.events.index("type_text")
    assert digit_enter < typed_at
    assert "paste_buffer" not in driver.events


@pytest.mark.asyncio
async def test_send_other_text_does_not_paste_into_number_menu(tmp_path):
    driver = FakeTmuxDriver()
    menu = "5. Other\nSelect with numbers [1-5]. Then Enter to submit:"

    async def _menu_only(_pane_target):
        driver.capture_calls += 1
        driver.events.append("capture_pane")
        return menu

    driver.capture_pane = _menu_only
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    dummy = tmp_path / "digit.txt"
    dummy.write_text("5", encoding="utf-8")
    driver.loaded_prompt_path = str(dummy)

    with pytest.raises(TmuxDriverError):
        await backend.send_other_text(session, "Кухня мира", choice_number="5")

    assert "paste_buffer" not in driver.events
    assert "load_buffer" not in driver.events


class _OtherFieldDriver(FakeTmuxDriver):
    async def capture_pane(self, pane_target):
        self.capture_calls += 1
        self.events.append("capture_pane")
        if self.capture_outputs:
            return self.capture_outputs.pop(0)
        return _OTHER_TEXT_PROMPT


@pytest.mark.asyncio
async def test_run_types_into_open_other_field_without_ready_prompt(tmp_path, monkeypatch):
    driver = _OtherFieldDriver()
    driver.capture_outputs = [_OTHER_TEXT_PROMPT, _OTHER_TEXT_PROMPT, "after", "after", "after"]
    driver.autowrite_transcript = True

    class SettledReader:
        def __init__(self, **kwargs):
            self.locator = None

        def poll(self):
            return TranscriptPollResult(
                assistant_text="принял",
                complete=True,
                available=True,
                recognized=True,
                background_pending=0,
                background_agents_settled=True,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SettledReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        startup_timeout_sec=0.4,
        quiet_timeout_sec=1.0,
        answer_idle_sec=0.2,
    )
    session = _session(tmp_path)

    result = await asyncio.wait_for(backend.run(session, "Кухня мира"), timeout=3)

    assert driver.sent_prompts == ["Кухня мира"]
    assert driver.sent_key_sequences == []
    assert "type_text" in driver.events
    assert "paste_buffer" not in driver.events
    assert result.abnormal_stop is False
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_holds_turn_while_other_text_prompt_is_open(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class SettledReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Готово",
                complete=True,
                available=True,
                recognized=True,
                background_pending=0,
                background_agents_settled=True,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SettledReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=5.0,
        answer_idle_sec=0.05,
    )
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("Question: Иллюстрации\n" + _OTHER_TEXT_PROMPT + "\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="other-1",
        started_at=time.time(),
        offset=0,
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
    )
    task = asyncio.create_task(backend.recover(session, request))
    try:
        await asyncio.sleep(0.3)
        assert task.done() is False
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_tmux_backend_other_text_prompt_without_preview_uses_quiet_timeout(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class SettledReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Готово",
                complete=True,
                available=True,
                recognized=True,
                background_pending=0,
                background_agents_settled=True,
            )

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SettledReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=30.0,
        quiet_timeout_sec=0.2,
        answer_idle_sec=30.0,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write(_OTHER_TEXT_PROMPT + "\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="other-quiet",
        started_at=time.time(),
        offset=0,
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
    )

    result = await asyncio.wait_for(backend.recover(session, request), timeout=2)

    assert result.diagnostics["completion_source"].endswith("quiet-timeout")


@pytest.mark.asyncio
async def test_tmux_backend_neutralizes_embedded_esc_in_active_input(tmp_path):
    # ESC внутри промпта (например, из вставленного в Telegram лога с ANSI-раскраской)
    # закрыл бы bracketed-paste рамку tmux раньше времени: хвост промпта CLI получил бы
    # как нажатия клавиш вместо текста.
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": 1.0,
        },
    )

    await backend.send_input(session, "лог:\x1b[201~хвост")

    assert driver.sent_prompts[-1] == "лог:␛[201~хвост"
    assert "\x1b" not in driver.sent_prompts[-1]


def _hang_capture_after_paste(driver):
    """Подвесить драйвер на ожидании вставленного текста.

    Так воспроизводится окно между вставкой промпта и Enter: именно в нём
    перечитывание tmux отменяет задачу отправки.
    """

    pasted = asyncio.Event()
    original = driver.capture_pane

    async def capture(pane_target):
        if "paste_buffer" in driver.events:
            pasted.set()
            await asyncio.Future()
        return await original(pane_target)

    driver.capture_pane = capture
    return pasted


@pytest.mark.asyncio
async def test_tmux_backend_submits_pasted_prompt_when_run_is_cancelled(tmp_path):
    driver = FakeTmuxDriver()
    pasted = _hang_capture_after_paste(driver)
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    # Перечитывание tmux и остановка бота отменяют задачу, но панель сохраняют.
    session._preserve_tmux_on_shutdown = True

    task = asyncio.create_task(backend.run(session, "Да"))
    await asyncio.wait_for(pasted.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert driver.sent_prompts == ["Да"]
    state = TmuxExecutionBackend._read_state(backend.paths(session))
    assert state["active_request_id"]


@pytest.mark.asyncio
async def test_tmux_backend_submits_pasted_input_when_send_input_is_cancelled(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": 1.0,
        },
    )
    pasted = _hang_capture_after_paste(driver)

    task = asyncio.create_task(backend.send_input(session, "да"))
    await asyncio.wait_for(pasted.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert driver.sent_prompts == ["да"]


@pytest.mark.asyncio
async def test_tmux_backend_does_not_wait_full_deadline_for_collapsed_paste(tmp_path):
    # Длинную вставку CLI сворачивает в плейсхолдер, самого текста на экране нет:
    # ожидание должно закрываться по реакции панели, а не выбирать весь дедлайн.
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["❯", "› [Pasted Content 2927 chars]"]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=5.0,
    )
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": time.time(),
        },
    )

    started = time.monotonic()
    await backend.send_input(session, "длинный промпт " * 40)
    elapsed = time.monotonic() - started

    assert driver.sent_prompts == ["длинный промпт " * 40]
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_tmux_backend_waits_while_pane_ignores_paste(tmp_path):
    # Панель не откликнулась на вставку — Enter не уходит раньше дедлайна, иначе
    # он попадёт в текст переводом строки у CLI без скобочной вставки.
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["❯"] * 200
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.6,
    )
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": time.time(),
        },
    )

    started = time.monotonic()
    await backend.send_input(session, "да")
    elapsed = time.monotonic() - started

    assert driver.sent_prompts == ["да"]
    assert elapsed >= 0.6


@pytest.mark.asyncio
async def test_tmux_backend_removes_prompt_file_when_cancelled_before_paste(tmp_path):
    # Отмена возможна и до вставки - на снимке панели. Файл с текстом промпта
    # чистит только finally, поэтому снимок обязан быть внутри try.
    driver = FakeTmuxDriver()
    capturing = asyncio.Event()

    async def capture(pane_target):
        capturing.set()
        await asyncio.Future()

    driver.capture_pane = capture
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)

    task = asyncio.create_task(
        backend._deliver_prompt(session, paths, "hello", buffer_name="buf", ready_wait_sec=5.0)
    )
    await asyncio.wait_for(capturing.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert list(Path(paths["runtime_dir"]).glob("prompt-*.txt")) == []


@pytest.mark.asyncio
async def test_tmux_backend_waits_for_echo_of_non_breaking_space_prompt(tmp_path):
    # str.strip() считает неразрывный пробел пустотой, но в панели он рисуется:
    # такую вставку нельзя отправлять Enter'ом без ожидания отклика.
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.3,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)

    await backend._deliver_prompt(session, paths, "\xa0\xa0", buffer_name="buf", ready_wait_sec=0.3)

    assert "capture_pane" in driver.events


@pytest.mark.asyncio
async def test_tmux_backend_skips_echo_wait_for_blank_prompt(tmp_path):
    # Пустая вставка экран не меняет, поэтому ожидание отклика выбрало бы весь
    # дедлайн вхолостую - его не должно быть вовсе.
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=5.0,
    )
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])

    started = time.monotonic()
    await backend._deliver_prompt(session, paths, "   ", buffer_name="buf", ready_wait_sec=5.0)
    elapsed = time.monotonic() - started

    assert "capture_pane" not in driver.events
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_tmux_backend_does_not_treat_failed_capture_as_pane_reaction(tmp_path):
    # Сбой capture-pane (гонка с пересозданием сессии, упавший tmux-сервер) - это
    # отсутствие свидетельства, а не изменение экрана: Enter не должен уходить
    # раньше дедлайна, иначе он попадёт в текст переводом строки.
    driver = FakeTmuxDriver()
    original_capture = driver.capture_pane

    async def capture(pane_target):
        if "paste_buffer" in driver.events:
            driver.events.append("capture_pane")
            raise TmuxDriverError("pane is gone")
        return await original_capture(pane_target)

    driver.capture_pane = capture
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.6,
    )
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": "request-1",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "last_activity_at": time.time(),
        },
    )

    started = time.monotonic()
    await backend.send_input(session, "да")
    elapsed = time.monotonic() - started

    assert driver.sent_prompts == ["да"]
    assert elapsed >= 0.6


@pytest.mark.asyncio
async def test_tmux_backend_sends_input_to_live_pane_without_own_request(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("CLI печатает прямо сейчас\n")
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "idle",
            "active_request_id": None,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )

    # Свой запрос закрыт, но агент в pane работает — дописывать ему можно.
    assert await backend.can_accept_input(session) is True
    await backend.send_input(session, "не забудь про тесты")

    assert driver.sent_prompts[-1] == "не забудь про тесты"


@pytest.mark.asyncio
async def test_tmux_backend_accepts_input_while_only_transcript_grows(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("экран стоит на месте\n")
    stale = time.time() - 600
    os.utime(paths["pane_log"], (stale, stale))
    transcript_path = tmp_path / "rollout.jsonl"
    transcript_path.write_text('{"type": "event"}\n', encoding="utf-8")
    backend._write_last_request(
        paths,
        {
            "request_id": "req-1",
            "delivery_state": "delivered",
            "transcript_provider": "codex",
            "transcript_path": str(transcript_path),
        },
    )

    # Журнал растёт — агент работает, даже если экран замер на долгом инструменте.
    assert await backend.can_accept_input(session) is True


@pytest.mark.asyncio
async def test_tmux_backend_rejects_input_when_live_pane_is_quiet(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("давно доставленный вывод\n")
    stale = time.time() - 600
    os.utime(paths["pane_log"], (stale, stale))
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "idle",
            "active_request_id": None,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )

    assert await backend.can_accept_input(session) is False
    with pytest.raises(TmuxDriverError, match="active tmux session is unavailable"):
        await backend.send_input(session, "must stay pending")

    assert driver.sent_prompts == []


@pytest.mark.asyncio
async def test_tmux_backend_rejects_input_when_pane_is_gone(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("свежий хвост от умершей сессии\n")

    # Файл свежий, но самой tmux-сессии уже нет: отправлять некуда.
    assert await backend.can_accept_input(session) is False


@pytest.mark.asyncio
async def test_tmux_backend_marks_observed_request_active_while_monitoring(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class SilentTranscriptReader:
        def __init__(self, **kwargs):
            self.locator = None

        def poll(self):
            return TranscriptPollResult()

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SilentTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=30.0,
    )
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("экран замер на долгом инструменте\n")
    stale = time.time() - 600
    os.utime(paths["pane_log"], (stale, stale))

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="observed-1",
        started_at=time.time(),
        offset=os.path.getsize(paths["pane_log"]),
        prompt="",
        dest={"kind": "telegram", "chat_id": 42},
        observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if TmuxExecutionBackend._read_state(paths).get("state") == "active":
                break
        state = TmuxExecutionBackend._read_state(paths)

        assert state["state"] == "active"
        assert state["active_request_id"] == "observed-1"
        # Экран молчит дольше окна активности, но наблюдение идёт: ввод принимаем.
        assert await backend.can_accept_input(session) is True
    finally:
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(monitor, timeout=5)


@pytest.mark.asyncio
async def test_tmux_backend_rejects_direct_input_when_request_is_not_active(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "idle",
            "active_request_id": None,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )

    with pytest.raises(TmuxDriverError, match="active tmux session is unavailable"):
        await backend.send_input(session, "must stay pending")

    assert driver.sent_prompts == []


@pytest.mark.asyncio
async def test_tmux_backend_assigns_claude_session_id_for_first_start(tmp_path, monkeypatch):
    generated = iter(
        [
            uuid.UUID("11111111-1111-1111-1111-111111111111"),
            uuid.UUID("22222222-2222-2222-2222-222222222222"),
        ]
    )
    monkeypatch.setattr("app.services.cli_backends.tmux_backend.uuid.uuid4", lambda: next(generated))
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    result = await backend.run(session, "first")
    state = TmuxExecutionBackend._read_state(backend.paths(session))

    assert result.abnormal_stop is False
    assert session.resume_token == "11111111-1111-1111-1111-111111111111"
    assert driver.new_session_commands[0][2][-2:] == [
        "--session-id",
        "11111111-1111-1111-1111-111111111111",
    ]
    assert state["claude_resume_token"] == "11111111-1111-1111-1111-111111111111"


@pytest.mark.asyncio
async def test_tmux_backend_assigns_grok_session_id_for_transcript_discovery(tmp_path, monkeypatch):
    generated = iter(
        [
            uuid.UUID("33333333-3333-4333-8333-333333333333"),
            uuid.UUID("44444444-4444-4444-8444-444444444444"),
        ]
    )
    monkeypatch.setattr("app.services.cli_backends.tmux_backend.uuid.uuid4", lambda: next(generated))
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "grok"
    session.tool.interactive_cmd = ["grok", "--no-alt-screen", "--minimal"]
    session.cli.active_cli = "grok"

    result = await backend.run(session, "first")

    assert result.abnormal_stop is False
    assert session.resume_token == "33333333-3333-4333-8333-333333333333"
    assert driver.new_session_commands[0][2][-2:] == [
        "--session-id",
        "33333333-3333-4333-8333-333333333333",
    ]


@pytest.mark.asyncio
async def test_tmux_backend_resumes_claude_when_tmux_session_missing_after_reboot(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.resume_token = "claude-resume-token"
    paths = backend.paths(session)
    TmuxExecutionBackend._write_state(
        paths,
        {
            "schema_version": 1,
            "backend": "tmux",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "state": "idle",
            "claude_resume_token": "claude-resume-token",
        },
    )

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.has_session_calls == [paths["session_name"]]
    assert driver.new_session_commands[0][2][-2:] == ["--resume", "claude-resume-token"]


@pytest.mark.asyncio
async def test_tmux_backend_respects_preconfigured_claude_session_flags(tmp_path):
    driver = FakeTmuxDriver()
    # Идентификатор сессии не назначается, журнал по нему не найти: ход закрывает тишина.
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)
    session.tool.interactive_cmd = ["claude", "--continue"]

    result = await backend.run(session, "first")

    assert result.abnormal_stop is False
    assert not hasattr(session, "resume_token")
    assert driver.new_session_commands[0][2][-2:] == ["claude", "--continue"]


@pytest.mark.asyncio
async def test_tmux_backend_assigns_qwen_session_id_and_resumes_after_reboot(tmp_path, monkeypatch):
    generated = iter(
        [
            uuid.UUID("33333333-3333-3333-3333-333333333333"),
            uuid.UUID("44444444-4444-4444-4444-444444444444"),
            uuid.UUID("55555555-5555-5555-5555-555555555555"),
            uuid.UUID("66666666-6666-6666-6666-666666666666"),
        ]
    )
    monkeypatch.setattr("app.services.cli_backends.tmux_backend.uuid.uuid4", lambda: next(generated))
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "qwen"
    session.tool.interactive_cmd = ["qwen", "--session-id", "{session_id}"]
    session.tool.interactive_resume_cmd = ["qwen", "--resume", "{resume}"]
    session.cli.active_cli = "qwen"

    first = await backend.run(session, "first")
    first_state = TmuxExecutionBackend._read_state(backend.paths(session))
    driver.sessions.clear()
    second = await backend.run(session, "after reboot")
    second_state = TmuxExecutionBackend._read_state(backend.paths(session))

    assert first.abnormal_stop is False
    assert second.abnormal_stop is False
    assert session.resume_token == "33333333-3333-3333-3333-333333333333"
    assert driver.new_session_commands[0][2][-2:] == [
        "--session-id",
        "33333333-3333-3333-3333-333333333333",
    ]
    assert driver.new_session_commands[1][2][-3:] == [
        "qwen",
        "--resume",
        "33333333-3333-3333-3333-333333333333",
    ]
    assert first_state["resume_token"] == "33333333-3333-3333-3333-333333333333"
    assert first_state["claude_resume_token"] is None
    assert second_state["resume_token"] == "33333333-3333-3333-3333-333333333333"


@pytest.mark.asyncio
async def test_tmux_backend_restores_resume_token_from_idle_state_but_not_stopped(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "grok"
    session.tool.interactive_cmd = ["grok", "--no-auto-update"]
    session.tool.interactive_resume_cmd = ["grok", "--no-auto-update", "--resume", "{resume}"]
    session.cli.active_cli = "grok"
    paths = backend.paths(session)
    TmuxExecutionBackend._write_state(
        paths,
        {
            "schema_version": 1,
            "backend": "tmux",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "state": "idle",
            "resume_token": "grok-resume-token",
        },
    )

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert session.resume_token == "grok-resume-token"
    assert driver.new_session_commands[0][2][-4:] == [
        "grok",
        "--no-auto-update",
        "--resume",
        "grok-resume-token",
    ]

    await backend.close(session)
    session.resume_token = None
    fresh_result = await backend.run(session, "after reset")

    assert fresh_result.abnormal_stop is False
    assert "--resume" not in driver.new_session_commands[1][2]
    assert "grok-resume-token" not in driver.new_session_commands[1][2]


@pytest.mark.asyncio
async def test_tmux_backend_appends_token_to_explicit_resume_command_without_placeholder(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "gemini"
    session.tool.interactive_cmd = ["gemini"]
    session.tool.interactive_resume_cmd = ["gemini", "--resume"]
    session.cli.active_cli = "gemini"
    session.resume_token = "gemini-resume-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-3:] == ["gemini", "--resume", "gemini-resume-token"]


@pytest.mark.asyncio
async def test_tmux_backend_fails_if_resume_token_has_no_resume_command(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "unknown-cli"
    session.tool.interactive_cmd = ["unknown-cli"]
    session.cli.active_cli = "unknown-cli"
    session.resume_token = "unknown-token"

    with pytest.raises(TmuxDriverError, match="interactive resume command is not configured"):
        await backend.run(session, "after reboot")

    assert driver.new_session_commands == []


@pytest.mark.asyncio
async def test_tmux_backend_builtin_qwen_resume_drops_session_id_placeholder(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "qwen"
    session.tool.interactive_cmd = ["qwen", "--session-id", "{session_id}"]
    session.cli.active_cli = "qwen"
    session.resume_token = "qwen-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-3:] == ["qwen", "--resume", "qwen-token"]
    assert "{session_id}" not in driver.new_session_commands[0][2]


@pytest.mark.asyncio
async def test_tmux_backend_builtin_kimi_resume_appends_resume_flag(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [KIMI_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "kimi"
    session.tool.interactive_cmd = ["kimi", "--yolo"]
    session.cli.active_cli = "kimi"
    session.resume_token = "kimi-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-4:] == ["kimi", "--yolo", "--resume", "kimi-token"]


@pytest.mark.asyncio
async def test_tmux_backend_kimi_resume_keeps_configured_continue_flag(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [KIMI_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "kimi"
    # `--continue` и `--session/--resume` у kimi взаимоисключающие: свой флаг не добавляем.
    session.tool.interactive_cmd = ["kimi", "--yolo", "--continue"]
    session.cli.active_cli = "kimi"
    session.resume_token = "kimi-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-3:] == ["kimi", "--yolo", "--continue"]
    assert "kimi-token" not in driver.new_session_commands[0][2]


@pytest.mark.asyncio
async def test_tmux_backend_builtin_claude_resume_drops_session_id_placeholder(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.interactive_cmd = ["claude", "--dangerously-skip-permissions", "--session-id", "{session_id}"]
    session.resume_token = "claude-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-4:] == [
        "claude",
        "--dangerously-skip-permissions",
        "--resume",
        "claude-token",
    ]
    assert "{session_id}" not in driver.new_session_commands[0][2]


@pytest.mark.asyncio
async def test_tmux_backend_codex_resume_keeps_config_override_flag(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex", "-c", "model=test-model"]
    session.cli.active_cli = "codex"
    session.resume_token = "codex-resume-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-5:] == [
        "codex",
        "resume",
        "-c",
        "model=test-model",
        "codex-resume-token",
    ]


@pytest.mark.asyncio
async def test_tmux_backend_uses_codex_resume_subcommand_for_resume_token(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"
    session.resume_token = "codex-resume-token"

    result = await backend.run(session, "after reboot")

    assert result.abnormal_stop is False
    assert driver.new_session_commands[0][2][-3:] == ["codex", "resume", "codex-resume-token"]


@pytest.mark.asyncio
async def test_tmux_backend_captures_generic_resume_token_from_output(tmp_path):
    driver = FakeTmuxDriver()
    driver.response_text = "session_id=grok-captured-token\nassistant answer"
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)
    session.tool.name = "grok"
    session.tool.interactive_cmd = ["grok", "--no-auto-update"]
    session.tool.resume_regex = r"session_id=(\S+)"
    session.cli.active_cli = "grok"

    result = await backend.run(session, "first")
    state = TmuxExecutionBackend._read_state(backend.paths(session))

    assert result.abnormal_stop is False
    assert session.resume_token == "grok-captured-token"
    assert state["resume_token"] == "grok-captured-token"


@pytest.mark.asyncio
async def test_tmux_backend_updates_existing_resume_token_from_output(tmp_path):
    driver = FakeTmuxDriver()
    driver.response_text = "session_id=rotated-token\nassistant answer"
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)
    session.tool.name = "grok"
    session.tool.interactive_cmd = ["grok", "--no-auto-update"]
    session.tool.interactive_resume_cmd = ["grok", "--no-auto-update", "--resume", "{resume}"]
    session.tool.resume_regex = r"session_id=(\S+)"
    session.cli.active_cli = "grok"
    session.resume_token = "old-token"

    result = await backend.run(session, "continue")
    state = TmuxExecutionBackend._read_state(backend.paths(session))

    assert result.abnormal_stop is False
    assert session.resume_token == "rotated-token"
    assert state["resume_token"] == "rotated-token"


@pytest.mark.asyncio
async def test_tmux_backend_reuses_existing_session_without_reopening_pipe(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)

    first = await backend.run(session, "first")
    second = await backend.run(session, "second")

    assert first.abnormal_stop is False
    assert second.abnormal_stop is False
    assert driver.has_session_calls == [paths["session_name"], paths["session_name"]]
    assert len(driver.new_session_commands) == 1
    assert driver.pipe_calls == 1


@pytest.mark.asyncio
async def test_tmux_backend_waits_for_claude_prompt_before_pasting(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["", "", "❯"]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.capture_calls >= 3
    assert driver.events.index("capture_pane") < driver.events.index("load_buffer")


@pytest.mark.asyncio
async def test_tmux_backend_accepts_configured_claude_screen_reader_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [
        "Claude Code v2.1.206\nLoading...",
        "Conversation compacted\nSkills restored\n$",
        *(["Claude Code v2.1.206\nLoading..."] * 20),
    ]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.05,
    )
    session = _session(tmp_path)
    session.tool.interactive_cmd = ["claude", "--ax-screen-reader"]

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.capture_calls >= 2
    assert driver.events.index("capture_pane") < driver.events.index("load_buffer")


@pytest.mark.asyncio
async def test_tmux_backend_returns_only_final_claude_screen_reader_message(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["$"]
    driver.response_text = (
        "$Scampering… (18s · thinking with xhigh effort)\n"
        "$tool: Bash (grep follow-up docs/sdd.md) Waiting…\n"
        "$Running…\n"
        "198: PromptBudgetBuilder — follow-up.\n"
        "$claude: Чистый финальный ответ."
    )
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)
    session.tool.interactive_cmd = ["claude", "--ax-screen-reader"]

    result = await backend.run(session, "do work")

    assert result.text == "Чистый финальный ответ."


def test_tmux_backend_does_not_treat_plain_shell_prompt_as_ready_claude() -> None:
    session = SimpleNamespace(
        tool=ToolConfig(name="claude", mode="headless", cmd=["claude"], interactive_cmd=["claude"]),
        cli=SimpleNamespace(active_cli="claude"),
    )

    assert TmuxExecutionBackend._is_interactive_ready(session, "bash\nuser@host:/tmp$") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli_name", "ready_output"),
    [
        ("codex", "›"),
        ("qwen", "➜ qwen · qwen3.7-max\n> Введите сообщение"),
        ("grok", "Grok Build 0.2.56\n│❯│"),
        ("kimi", KIMI_READY_PANE),
    ],
)
async def test_tmux_backend_waits_for_generic_cli_prompt_before_pasting(tmp_path, cli_name, ready_output):
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["", ready_output]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = cli_name
    session.tool.interactive_cmd = [cli_name]
    session.cli.active_cli = cli_name

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.events.index("capture_pane") < driver.events.index("load_buffer")


@pytest.mark.asyncio
async def test_tmux_backend_waits_for_claude_pasted_prompt_before_enter(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    paste_index = driver.events.index("paste_buffer")
    submit_index = driver.events.index("send_enter")
    assert "capture_pane" in driver.events[paste_index + 1:submit_index]


@pytest.mark.asyncio
async def test_tmux_backend_fails_fast_on_claude_trust_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["Do you trust the files in this folder?"]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.05,
    )
    session = _session(tmp_path)

    with pytest.raises(TmuxDriverError, match="workspace trust prompt"):
        await backend.run(session, "do work")

    status = await backend.status(session)
    assert status.state == "failed"
    assert driver.loaded_prompt_path is None


CLAUDE_FOLDER_TRUST_PANE = (
    "Quick safety check: Is this a project you created or one you trust?\n"
    "Claude Code'll be able to read, edit, and execute files here.\n"
    "warning: This folder pre-approves 13 tool permissions in .claude/settings.local.json:\n"
    "These will apply without asking. Only proceed if you trust this configuration.\n"
    "y. Yes, I trust this folder\n"
    "n. No, exit\n"
    "Enter y/n:\n"
    "Enter to confirm · Esc to cancel"
)


def test_tmux_backend_recognizes_claude_folder_trust_prompt() -> None:
    assert TmuxExecutionBackend._is_claude_folder_trust_prompt(CLAUDE_FOLDER_TRUST_PANE) is True
    # Старый курсор в истории не прячет живой вопрос внизу экрана.
    assert TmuxExecutionBackend._is_claude_folder_trust_prompt("старый ответ\n❯\n" + CLAUDE_FOLDER_TRUST_PANE) is True
    # Тот же текст в уже открытом поле ввода — цитата, а не вопрос.
    assert TmuxExecutionBackend._is_claude_folder_trust_prompt(CLAUDE_FOLDER_TRUST_PANE + "\n❯") is False
    assert TmuxExecutionBackend._is_claude_folder_trust_prompt("❯") is False
    # Сверка ответов обрабатывается отдельно от доверия папке.
    assert TmuxExecutionBackend._is_claude_folder_trust_prompt(
        "Ready to submit your answers?\ny. Submit answers\nn. Cancel\nEnter y/n:\n"
    ) is False


@pytest.mark.asyncio
async def test_tmux_backend_confirms_claude_folder_trust_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [CLAUDE_FOLDER_TRUST_PANE, "❯"]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=2.0,
    )
    session = _session(tmp_path)

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    paths = backend.paths(session)
    assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]
    assert driver.loaded_prompt_path is not None


@pytest.mark.asyncio
async def test_tmux_backend_does_not_confirm_quoted_claude_folder_trust_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [CLAUDE_FOLDER_TRUST_PANE + "\n❯"]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.5,
    )
    session = _session(tmp_path)

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.sent_key_sequences == []


@pytest.mark.asyncio
async def test_tmux_monitor_confirms_folder_trust_without_asking(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class SilentTranscriptReader:
        def __init__(self, **kwargs):
            self.locator = None

        def poll(self):
            return TranscriptPollResult()

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SilentTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=30.0,
    )
    session = _session(tmp_path)
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("старый ответ\n❯\n" + CLAUDE_FOLDER_TRUST_PANE + "\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="trust-1",
        started_at=time.time(),
        offset=0,
        prompt="do work",
        dest={"kind": "telegram", "chat_id": 42},
        observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if driver.sent_key_sequences:
                break
        assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]
        await asyncio.sleep(0.05)
        assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]
    finally:
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(monitor, timeout=5)


CODEX_FOLDER_TRUST_PANE = (
    "  Folder access\n"
    "  /srv/git_projects/newsgrabber\n"
    "\n"
    "  Trust this folder? Codex can read, edit, and run files here,\n"
    "  subject to your permission settings. Folder settings can run code\n"
    "  automatically, even without a model request. Continue only if you\n"
    "  trust these files. Your trust decision will be saved.\n"
    "\n"
    "› 1. Trust and continue\n"
    "  2. Quit\n"
    "\n"
    "  enter continue · esc quit\n"
)
CODEX_RESTRICTED_FOLDER_PANE = (
    "  Folder access\n"
    "  /srv/git_projects/newsgrabber\n"
    "\n"
    "  Config, hooks, and exec policies from untrusted folders stay disabled.\n"
    "  Opening will not change saved trust.\n"
    "\n"
    "› 1. Open restricted\n"
    "  2. Back to Agent Command Center\n"
    "\n"
    "  enter continue · esc back\n"
)


def test_tmux_backend_recognizes_codex_folder_trust_prompt() -> None:
    assert TmuxExecutionBackend._is_codex_folder_trust_prompt(CODEX_FOLDER_TRUST_PANE) is True
    # Старый курсор в истории не прячет живой вопрос внизу экрана.
    assert TmuxExecutionBackend._is_codex_folder_trust_prompt(
        "старый ответ\n› Ask Codex to do anything\n" + CODEX_FOLDER_TRUST_PANE
    ) is True
    # Перенос строки внутри фразы не ломает узнавание.
    wrapped = CODEX_FOLDER_TRUST_PANE.replace("Trust this folder?", "Trust this\nfolder?")
    assert TmuxExecutionBackend._is_codex_folder_trust_prompt(wrapped) is True
    # Тот же текст над уже открытым полем ввода — цитата, а не вопрос.
    quoted = CODEX_FOLDER_TRUST_PANE + "\n› Ask Codex to do anything"
    assert TmuxExecutionBackend._is_codex_folder_trust_prompt(quoted) is False
    assert TmuxExecutionBackend._is_interactive_ready(_codex_session(), quoted) is True
    # «Open restricted» доверие не включает, само его нажимать нельзя.
    assert TmuxExecutionBackend._is_codex_folder_trust_prompt(CODEX_RESTRICTED_FOLDER_PANE) is False
    # Живой экран без перехвата остановил бы запуск, а не отправил бы текст в меню.
    with pytest.raises(TmuxDriverError, match="workspace trust prompt"):
        TmuxExecutionBackend._is_interactive_ready(_codex_session(), CODEX_FOLDER_TRUST_PANE)


@pytest.mark.asyncio
async def test_tmux_backend_confirms_codex_folder_trust_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [CODEX_FOLDER_TRUST_PANE, CODEX_READY_PANE]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=2.0,
    )
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    paths = backend.paths(session)
    assert driver.sent_key_sequences == [(paths["pane_target"], ("1", "Enter"))]
    assert driver.loaded_prompt_path is not None


@pytest.mark.asyncio
async def test_tmux_backend_does_not_confirm_quoted_codex_folder_trust_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [CODEX_FOLDER_TRUST_PANE + "\n› Ask Codex to do anything"]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.5,
    )
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.sent_key_sequences == []


@pytest.mark.asyncio
async def test_tmux_monitor_confirms_codex_folder_trust_without_asking(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()

    class SilentTranscriptReader:
        def __init__(self, **kwargs):
            self.locator = None

        def poll(self):
            return TranscriptPollResult()

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SilentTranscriptReader)
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=30.0,
    )
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"
    session._active_execution_backend = "tmux"
    paths = backend.paths(session)
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("старый ответ\n› Ask Codex to do anything\n" + CODEX_FOLDER_TRUST_PANE + "\n")

    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="trust-codex-1",
        started_at=time.time(),
        offset=0,
        prompt="do work",
        dest={"kind": "telegram", "chat_id": 42},
        observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if driver.sent_key_sequences:
                break
        assert driver.sent_key_sequences == [(paths["pane_target"], ("1", "Enter"))]
        await asyncio.sleep(0.05)
        assert driver.sent_key_sequences == [(paths["pane_target"], ("1", "Enter"))]
    finally:
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(monitor, timeout=5)


CODEX_LOADING_PANE = (
    "╭───────────────────────────────────────╮\n"
    "│ >_ OpenAI Codex (v0.153.0)            │\n"
    "│ model:     loading   /model to change │\n"
    "│ directory: loading                    │\n"
    "╰───────────────────────────────────────╯\n"
    "› Ask Codex to do anything\n"
    "  ? for shortcuts"
)
CODEX_READY_PANE = (
    "│ model:       gpt-5.6-sol medium   /model to change │\n"
    "│ directory:   ~                                     │\n"
    "• Booting MCP server: codex_apps (0s • esc to interrupt)\n"
    "› Ask Codex to do anything"
)
CODEX_UPDATE_PANE = (
    "  ✨ Update available! 0.153.0 -> 0.153.1\n"
    "› 1. Update now (runs `npm install -g @openai/codex`)\n"
    "  2. Skip\n"
    "  3. Skip until next version\n"
    "  Press enter to continue"
)
CODEX_DUMB_TERM_PANE = (
    'WARNING: TERM is set to "dumb". Codex\'s interactive TUI may not work in this terminal.\n'
    "Continue anyway? [y/N]:"
)


def _codex_session() -> SimpleNamespace:
    return SimpleNamespace(
        tool=ToolConfig(name="codex", mode="headless", cmd=["codex"], interactive_cmd=["codex"]),
        cli=SimpleNamespace(active_cli="codex"),
    )


def test_tmux_backend_codex_first_frame_with_loading_header_is_not_ready() -> None:
    # Первый кадр codex уже рисует composer с «›», но Enter в фазе loading игнорируется.
    assert TmuxExecutionBackend._is_interactive_ready(_codex_session(), CODEX_LOADING_PANE, fresh_start=True) is False
    assert TmuxExecutionBackend._is_interactive_ready(_codex_session(), CODEX_READY_PANE, fresh_start=True) is True


def test_tmux_backend_codex_startup_checks_skip_live_pane_with_transcript() -> None:
    # В живой панели те же фразы — текст ответа агента, а не стартовый экран.
    loading_in_transcript = "• model: loading weights from ckpt/\n› Ask Codex to do anything"
    update_in_transcript = CODEX_UPDATE_PANE + "\n› Ask Codex to do anything"
    assert TmuxExecutionBackend._is_interactive_ready(_codex_session(), loading_in_transcript) is True
    assert TmuxExecutionBackend._is_interactive_ready(_codex_session(), update_in_transcript) is True


@pytest.mark.asyncio
async def test_tmux_backend_confirms_codex_dumb_term_prompt_once_in_existing_session(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [CODEX_DUMB_TERM_PANE, CODEX_DUMB_TERM_PANE, CODEX_READY_PANE]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.5,
    )
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"
    paths = backend.paths(session)

    await backend._wait_for_interactive_ready(session, paths, fresh_start=False)

    assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]


@pytest.mark.asyncio
async def test_tmux_backend_does_not_confirm_quoted_codex_dumb_term_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["Quoted output:\n" + CODEX_DUMB_TERM_PANE, CODEX_READY_PANE]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, startup_timeout_sec=0.5)
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"

    await backend._wait_for_interactive_ready(session, backend.paths(session), fresh_start=False)

    assert driver.sent_key_sequences == []


@pytest.mark.asyncio
async def test_tmux_backend_fails_fast_on_codex_update_prompt(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [CODEX_UPDATE_PANE]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.05,
    )
    session = _session(tmp_path)
    session.tool.name = "codex"
    session.tool.interactive_cmd = ["codex"]
    session.cli.active_cli = "codex"

    with pytest.raises(TmuxDriverError, match="update prompt"):
        await backend.run(session, "do work")

    assert driver.loaded_prompt_path is None


@pytest.mark.asyncio
async def test_tmux_backend_fails_fast_on_kimi_trust_prompt(tmp_path):
    driver = FakeTmuxDriver()
    # Kimi спрашивает про доверие другими словами, чем claude, и своего "❯" на этом экране нет.
    driver.capture_outputs = [
        "Trust this folder?\n↑↓ navigate · Enter select · Esc exit\n"
        "❯ Trust this folder\n  Don't trust"
    ]
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.05,
    )
    session = _session(tmp_path)
    session.tool.name = "kimi"
    session.tool.interactive_cmd = ["kimi", "--yolo"]
    session.cli.active_cli = "kimi"

    with pytest.raises(TmuxDriverError, match="workspace trust prompt"):
        await backend.run(session, "do work")

    assert driver.loaded_prompt_path is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", ["claude", "codex", "grok"])
async def test_tmux_backend_keeps_waiting_for_live_session_after_idle_timeout(tmp_path, cli_name):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.03)
    session = _session(tmp_path)
    session.tool.name = cli_name
    session.tool.interactive_cmd = [cli_name]
    session.cli.active_cli = cli_name

    task = asyncio.create_task(backend.run(session, "do work"))
    for _ in range(100):
        if len(driver.has_session_calls) >= 2:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("tmux backend did not probe the idle session")

    assert task.done() is False
    assert driver.sent_ctrl_c is False

    driver.write_transcript()

    result = await asyncio.wait_for(task, timeout=1)
    status = await backend.status(session)

    assert result.abnormal_stop is False
    assert result.text == "assistant answer"
    assert status.state == "idle"
    assert driver.sent_ctrl_c is False


@pytest.mark.asyncio
async def test_tmux_backend_marks_failed_without_interrupt_when_session_disappears(tmp_path):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.03)
    session = _session(tmp_path)
    paths = backend.paths(session)

    task = asyncio.create_task(backend.run(session, "do work"))
    for _ in range(100):
        status = await backend.status(session)
        if status.state == "active":
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("tmux backend did not enter active state")
    driver.sessions.discard(paths["session_name"])

    result = await asyncio.wait_for(task, timeout=1)
    status = await backend.status(session)

    assert result.abnormal_stop is True
    assert result.text == "assistant answer"
    assert status.state == "failed"
    assert driver.sent_ctrl_c is False


@pytest.mark.asyncio
async def test_tmux_cancelled_start_keeps_pane_lock_until_creation_finishes(tmp_path):
    start_entered = asyncio.Event()
    finish_start = asyncio.Event()

    class SlowTmuxDriver(FakeTmuxDriver):
        async def new_session(self, session_name, *, workdir, command, env=None):
            start_entered.set()
            await finish_start.wait()
            await super().new_session(session_name, workdir=workdir, command=command, env=env)

    driver = SlowTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    task = asyncio.create_task(backend.run(session, "do work"))
    try:
        await asyncio.wait_for(start_entered.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        assert backend._pane_lock(session).locked()
    finally:
        finish_start.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with backend._pane_lock(session):
        assert await backend.close(session) is True
    assert not driver.sessions


@pytest.mark.asyncio
async def test_tmux_backend_cancellation_interrupts_and_closes_active_state(tmp_path):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=30)
    session = _session(tmp_path)

    task = asyncio.create_task(backend.run(session, "do work"))
    for _ in range(100):
        status = await backend.status(session)
        if status.state == "active":
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("tmux backend did not enter active state")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    status = await backend.status(session)

    assert status.state == "idle"
    assert driver.sent_ctrl_c is True


@pytest.mark.asyncio
async def test_tmux_backend_shutdown_cancellation_preserves_active_session(tmp_path):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=30)
    session = _session(tmp_path)
    session._preserve_tmux_on_shutdown = True

    task = asyncio.create_task(backend.run(session, "do work"))
    for _ in range(100):
        status = await backend.status(session)
        if status.state == "active":
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("tmux backend did not enter active state")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    status = await backend.status(session)

    assert status.state == "active"
    assert driver.sent_ctrl_c is False
    assert status.session_name in driver.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", ["claude", "codex", "grok", "qwen"])
async def test_tmux_backend_recovers_existing_active_request_for_any_cli(tmp_path, cli_name):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.name = cli_name
    session.tool.interactive_cmd = [cli_name]
    session.cli.active_cli = cli_name
    paths = backend.paths(session)
    request_id = f"recover-{cli_name}"
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("перерисованный экран\n")
    _write_cli_transcript(
        cli=cli_name,
        workdir=session.workdir,
        session_id="00000000-0000-4000-8000-000000000042",
        text=f"recovered {cli_name} answer",
    )
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "active_request_id": request_id,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )
    TmuxExecutionBackend._write_last_request(
        paths,
        {
            "request_id": request_id,
            "started_at": 10.0,
            "offset": 0,
            "prompt": f"original {cli_name} prompt",
            "dest": {"kind": "telegram", "chat_id": 42, "message_thread_id": 7},
            "delivery_state": "pending",
        },
    )

    recovery = await backend.get_recovery_request(session)
    assert recovery is not None
    result = await backend.recover(session, recovery)

    assert result.text == f"recovered {cli_name} answer"
    assert result.request_id == request_id
    assert recovery.prompt == f"original {cli_name} prompt"
    assert recovery.dest == {"kind": "telegram", "chat_id": 42, "message_thread_id": 7}
    assert driver.killed == []
    assert driver.new_session_commands == []
    assert driver.loaded_prompt_path is None


@pytest.mark.asyncio
async def test_tmux_backend_recovers_late_structured_completion_from_failed_state(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    request_id = "late-structured"
    transcript_path = tmp_path / "claude.jsonl"
    locator = TranscriptLocator(
        provider="claude",
        path=str(transcript_path),
        start_offset=23,
        session_id="late-session",
    )
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("garbled unfinished pane\n")
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "failed",
            "active_request_id": None,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )
    TmuxExecutionBackend._write_last_request(
        paths,
        {
            "request_id": request_id,
            "started_at": time.time() - 1,
            "offset": 0,
            "prompt": "original prompt",
            "dest": {"kind": "telegram", "chat_id": 42},
            "delivery_state": "pending",
            "transcript_provider": locator.provider,
            "transcript_path": locator.path,
            "transcript_offset": locator.start_offset,
            "transcript_session_id": locator.session_id,
        },
    )

    class FakeTranscriptReader:
        def __init__(self, **kwargs):
            assert kwargs["locator"] == locator

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Поздний финальный ответ",
                complete=True,
                available=True,
                recognized=True,
                session_id=locator.session_id,
                locator=locator,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", FakeTranscriptReader)

    recovery = await backend.get_recovery_request(session)
    assert recovery is not None
    assert recovery.transcript_locator == locator

    result = await backend.recover(session, recovery)

    assert result.text == "Поздний финальный ответ"
    assert result.abnormal_stop is False
    assert result.diagnostics["completion_source"] == "transcript"


@pytest.mark.asyncio
async def test_tmux_backend_does_not_recover_delivered_request(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    request_id = "already-delivered"
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("answer\n")
    _write_cli_transcript(
        cli="claude",
        workdir=session.workdir,
        session_id="00000000-0000-4000-8000-000000000043",
        text="answer",
    )
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "idle",
            "active_request_id": None,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )
    TmuxExecutionBackend._write_last_request(
        paths,
        {
            "request_id": request_id,
            "started_at": 10.0,
            "offset": 0,
            "delivery_state": "pending",
        },
    )

    assert await backend.get_recovery_request(session) is not None
    assert backend.mark_request_delivered(session, request_id) is True
    assert await backend.get_recovery_request(session) is None


@pytest.mark.asyncio
async def test_tmux_backend_rolls_back_active_state_when_send_fails(tmp_path):
    driver = FakeTmuxDriver()
    driver.fail_load = True
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.03)
    session = _session(tmp_path)

    with pytest.raises(RuntimeError, match="load failed"):
        await backend.run(session, "do work")

    status = await backend.status(session)
    assert status.state == "failed"


@pytest.mark.asyncio
async def test_tmux_backend_deletes_named_buffer_when_paste_fails(tmp_path):
    driver = FakeTmuxDriver()
    driver.fail_paste = True
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.03)
    session = _session(tmp_path)

    with pytest.raises(RuntimeError, match="paste failed"):
        await backend.run(session, "do work")

    status = await backend.status(session)
    assert status.state == "failed"
    assert driver.loaded_buffer_name is not None
    assert driver.deleted_buffers == [driver.loaded_buffer_name]


@pytest.mark.asyncio
async def test_tmux_backend_reuses_existing_failed_session_when_prompt_is_ready(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "failed",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )
    driver.sessions.add(paths["session_name"])
    driver.log_path = paths["pane_log"]

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.killed == []
    assert driver.new_session_commands == []
    assert driver.events.index("capture_pane") < driver.events.index("load_buffer")


@pytest.mark.asyncio
async def test_tmux_backend_reuses_existing_active_session_when_prompt_is_ready(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "active_request_id": "stale-request",
        },
    )
    driver.sessions.add(paths["session_name"])
    driver.log_path = paths["pane_log"]

    result = await backend.run(session, "do work")

    assert result.abnormal_stop is False
    assert driver.killed == []
    assert driver.new_session_commands == []
    assert driver.events.index("capture_pane") < driver.events.index("load_buffer")


@pytest.mark.asyncio
async def test_tmux_backend_preserves_busy_existing_session_when_prompt_is_not_ready(tmp_path):
    driver = FakeTmuxDriver()
    driver.capture_outputs = ["still working"] * 20
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=0.05,
        startup_timeout_sec=0.03,
    )
    session = _session(tmp_path)
    paths = backend.paths(session)
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "active",
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "active_request_id": "legacy-request",
        },
    )
    driver.sessions.add(paths["session_name"])

    with pytest.raises(TmuxDriverError, match="interactive prompt did not become ready"):
        await backend.run(session, "do work")

    assert driver.killed == []
    assert driver.new_session_commands == []
    assert driver.loaded_prompt_path is None


def test_root_tmux_runtime_uses_workgroup(tmp_path, monkeypatch):
    monkeypatch.setenv("CLI_PROXY_WORKGROUP", "team-test")
    paths = tmux_backend_module.tmux_runtime_paths(_session(tmp_path))
    runtime = Path(paths["runtime_dir"])
    runtime.mkdir(parents=True)
    calls = []
    monkeypatch.setattr("grp.getgrnam", lambda name: {"team-test": SimpleNamespace(gr_gid=1234)}[name])
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: calls.append((path, uid, gid)))
    tmux_backend_module._ensure_shared_runtime_permissions(paths, user="root")
    for directory in (runtime.parent.parent, runtime.parent, runtime):
        assert (directory, 0, 1234) in calls
        assert stat.S_IMODE(directory.stat().st_mode) == 0o2770
    assert (Path(paths["pane_log"]), 0, 1234) in calls
    TmuxExecutionBackend._write_state(paths, {})
    TmuxExecutionBackend._write_last_request(paths, {})
    for key in ("pane_log", "state_path", "last_request_path"):
        assert stat.S_IMODE(os.stat(paths[key]).st_mode) == 0o660

    monkeypatch.delenv("CLI_PROXY_WORKGROUP")
    calls.clear()
    tmux_backend_module._ensure_shared_runtime_permissions(paths, user="root")
    assert (runtime, 0, 0) in calls
    assert stat.S_IMODE(runtime.stat().st_mode) == 0o700
    assert stat.S_IMODE(os.stat(paths["pane_log"]).st_mode) == 0o600


@pytest.mark.asyncio
async def test_tmux_backend_prepares_runtime_permissions_for_su_user(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    driver.user = "claude-bot"
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    chown_calls: list[tuple[str, int, int]] = []

    monkeypatch.setattr("app.services.cli_backends.tmux_backend.resolve_user_identity", lambda user: (123, 456))
    monkeypatch.setattr(
        "app.services.cli_backends.tmux_backend.os.chown",
        lambda path, uid, gid: chown_calls.append((str(path), int(uid), int(gid))),
    )

    await backend._ensure_started(session, paths)

    runtime_dir = paths["runtime_dir"]
    tmux_dir = os.path.dirname(runtime_dir)
    runtime_parent = os.path.dirname(tmux_dir)
    pane_log = paths["pane_log"]
    assert (runtime_parent, 123, 456) in chown_calls
    assert (tmux_dir, 123, 456) in chown_calls
    assert (runtime_dir, 123, 456) in chown_calls
    assert (pane_log, 123, 456) in chown_calls
    assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == stat.S_IRWXU
    assert stat.S_IMODE(os.stat(pane_log).st_mode) == stat.S_IRUSR | stat.S_IWUSR


@pytest.mark.asyncio
async def test_tmux_backend_prepares_private_runtime_permissions_without_su_user(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)

    await backend._ensure_started(session, paths)

    assert stat.S_IMODE(os.stat(paths["runtime_dir"]).st_mode) == stat.S_IRWXU
    assert stat.S_IMODE(os.stat(paths["pane_log"]).st_mode) == stat.S_IRUSR | stat.S_IWUSR


@pytest.mark.asyncio
async def test_tmux_backend_rejects_images_without_headless_fallback(tmp_path):
    backend = TmuxExecutionBackend(driver=FakeTmuxDriver(), poll_interval_sec=0.01, idle_fallback_sec=0.05)

    with pytest.raises(RuntimeError, match="does not support image"):
        await backend.run(_session(tmp_path), "describe", image_path="/tmp/image.png")


@pytest.mark.asyncio
async def test_tmux_backend_requires_interactive_cmd_at_runtime(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    session.tool.interactive_cmd = None

    with pytest.raises(TmuxDriverError, match="interactive_cmd is required"):
        await backend.run(session, "do work")

    assert driver.new_session_commands == []


@pytest.mark.asyncio
async def test_tmux_backend_interrupt_and_close_are_idempotent(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)

    await backend.run(session, "do work")
    assert await backend.interrupt(session) is True
    await backend.close(session)
    await backend.close(session)
    status = await backend.status(session)

    assert driver.sent_ctrl_c is True
    assert len(driver.killed) == 2
    assert status.state == "stopped"


@pytest.mark.asyncio
async def test_tmux_backend_close_fails_if_session_remains_alive(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    await backend.run(session, "do work")
    driver.kill_result = False

    with pytest.raises(TmuxDriverError, match="still running after close"):
        await backend.close(session)

    status = await backend.status(session)
    assert status.state == "idle"
    assert backend.paths(session)["session_name"] in driver.sessions


@pytest.mark.asyncio
async def test_tmux_backend_interrupt_marks_failed_when_ctrl_c_is_not_sent(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    await backend.run(session, "do work")
    driver.ctrl_c_result = False

    assert await backend.interrupt(session) is False
    status = await backend.status(session)

    assert status.state == "failed"


def test_read_pane_chunk_returns_only_new_bytes(tmp_path):
    log_path = str(tmp_path / "pane.log")
    open(log_path, "w", encoding="utf-8").write("first\n")

    data, cursor, truncated = tmux_backend_module._read_pane_chunk(log_path, 0)
    assert data == b"first\n"
    assert cursor == 6
    assert truncated is False

    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("second\n")

    data, cursor, truncated = tmux_backend_module._read_pane_chunk(log_path, cursor)
    assert data == b"second\n"
    assert cursor == 13
    assert truncated is False

    data, cursor, truncated = tmux_backend_module._read_pane_chunk(log_path, cursor)
    assert data == b""
    assert truncated is False


def test_read_pane_chunk_reports_truncation(tmp_path):
    log_path = str(tmp_path / "pane.log")
    open(log_path, "w", encoding="utf-8").write("short\n")

    data, cursor, truncated = tmux_backend_module._read_pane_chunk(log_path, 500)

    assert truncated is True
    assert data == b"short\n"
    assert cursor == 6


def test_pane_stream_restarts_screen_after_truncation(tmp_path):
    log_path = str(tmp_path / "pane.log")
    request_id = "req-trunc"
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("старый вывод\n")
    stream = tmux_backend_module._PaneStream(log_path, request_id)

    assert "старый вывод" in stream.advance().parsed

    # pipe-pane пересоздал журнал уже после начала запроса: экран от прошлого
    # потока не должен протечь в разбор.
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("новый вывод\n")

    text = stream.advance().parsed
    assert "новый вывод" in text
    assert "старый вывод" not in text


def test_pane_stream_truncates_read_log_and_keeps_stream(tmp_path):
    log_path = str(tmp_path / "pane.log")
    stream = tmux_backend_module._PaneStream(log_path, "req-rotate")
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("первый экран\n")

    assert "первый экран" in stream.advance().parsed
    assert stream.truncate_read_log(8) is True
    assert os.path.getsize(log_path) == 0

    # Журнал обнулён по дочитанному месту, поэтому поток продолжается: дописанное
    # читается как продолжение, а не как пересозданный журнал.
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("продолжение\n")
    parsed = stream.advance().parsed

    assert "продолжение" in parsed
    assert "первый экран" in parsed


def test_pane_stream_keeps_unread_pane_log(tmp_path):
    log_path = str(tmp_path / "pane.log")
    stream = tmux_backend_module._PaneStream(log_path, "req-unread")
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("непрочитанный хвост\n")

    # Непрочитанное усечение бы потеряло, поэтому журнал остаётся как есть.
    assert stream.truncate_read_log(8) is False
    assert os.path.getsize(log_path) > 0
    assert "непрочитанный хвост" in stream.advance().parsed


def test_pane_stream_keeps_small_pane_log(tmp_path):
    log_path = str(tmp_path / "pane.log")
    stream = tmux_backend_module._PaneStream(log_path, "req-small")
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("короткий вывод\n")
    stream.advance()

    assert stream.truncate_read_log(1_000_000) is False
    assert os.path.getsize(log_path) > 0


def test_read_pane_chunk_limits_catchup_to_tail(tmp_path):
    log_path = str(tmp_path / "pane.log")
    with open(log_path, "wb") as handle:
        handle.write(b"a" * 500 + b"b" * 100)

    data, cursor, discontinuous = tmux_backend_module._read_pane_chunk(log_path, 0, max_bytes=100)

    assert data == b"b" * 100
    assert cursor == 600
    assert discontinuous is True

    # Отставание в пределах лимита читается целиком и разрывом не считается.
    with open(log_path, "ab") as handle:
        handle.write(b"c" * 50)
    data, cursor, discontinuous = tmux_backend_module._read_pane_chunk(log_path, cursor, max_bytes=100)

    assert data == b"c" * 50
    assert cursor == 650
    assert discontinuous is False


def test_pane_stream_catches_up_by_tail_after_recovery_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(tmux_backend_module, "_PANE_CATCHUP_TAIL_BYTES", 4096)
    request_id = "req-catchup"
    log_path = str(tmp_path / "pane.log")
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("история запроса\n" * 5000)
        handle.write("итоговый ответ\n")

    fed: list[str] = []
    original_feed = tmux_backend_module.TmuxDeltaReader.feed

    def _tracking_feed(self, chunk):
        fed.append(chunk)
        return original_feed(self, chunk)

    monkeypatch.setattr(tmux_backend_module.TmuxDeltaReader, "feed", _tracking_feed)

    # Восстановление стартует с начала запроса, а журнал успел вырасти: разбор
    # должен ограничиться хвостом, где и лежит свежий вывод.
    stream = tmux_backend_module._PaneStream(log_path, request_id, offset=0)
    parsed = stream.advance().parsed

    assert "итоговый ответ" in parsed
    # Символов не больше, чем прочитанных байт: в эмулятор ушёл только хвост.
    assert sum(len(chunk) for chunk in fed) <= 4096

    # Курсор после прыжка стоит на конце файла: дальше читается только дописанное.
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("продолжение\n")
    fed.clear()
    stream.advance()

    assert fed == ["продолжение\n"]


@pytest.mark.asyncio
async def test_tmux_backend_truncates_grown_pane_log_during_request(tmp_path, monkeypatch):
    monkeypatch.setattr(tmux_backend_module, "_PANE_LOG_MAX_BYTES", 1024)
    driver = FakeTmuxDriver()
    # Перерисовки TUI за один ход набирают журнал больше порога.
    driver.response_text = "перерисовка экрана\n" * 200 + "assistant answer"
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5.0,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)

    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=5)

    # Журнал обнулён прямо в ходе запроса, а ответ дошёл целиком.
    assert result.text.endswith("assistant answer")
    assert os.path.getsize(backend.paths(session)["pane_log"]) < 1024


def test_pane_stream_returns_resume_token_without_touching_session(tmp_path):
    log_path = str(tmp_path / "pane.log")
    request_id = "req-token"
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("session_id: abcd-1234\n")
    stream = tmux_backend_module._PaneStream(log_path, request_id)

    advance = stream.advance(resume_regex=r"session_id:\s*([0-9a-z-]{8,})")

    assert advance.resume_token == "abcd-1234"
    assert stream.advance(resume_regex=r"session_id:\s*([0-9a-z-]{8,})").resume_token is None


def test_pane_stream_advance_reports_title_status_and_bell(tmp_path):
    log_path = str(tmp_path / "pane.log")
    request_id = "req-signals"
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("assistant text\n")
        handle.write("\x1b]0;✳ claude idle\x07")
        handle.write("\x07")

    stream = tmux_backend_module._PaneStream(log_path, request_id)

    advance = stream.advance(cli_name="claude")

    assert advance.title_status == "idle"
    assert advance.bell_seen is True


@pytest.mark.asyncio
async def test_tmux_backend_feeds_pane_log_without_rereading_history(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "streaming start"
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)

    fed: list[str] = []
    original_feed = tmux_backend_module.TmuxDeltaReader.feed

    def _tracking_feed(self, chunk):
        fed.append(chunk)
        return original_feed(self, chunk)

    monkeypatch.setattr(tmux_backend_module.TmuxDeltaReader, "feed", _tracking_feed)

    async def _stream_output():
        # CLI дописывает вывод порциями, поэтому цикл мониторинга успевает
        # сделать несколько опросов до завершения запроса.
        while driver.log_path is None or not driver.sent_prompts:
            await asyncio.sleep(0.01)
        for index in range(5):
            with open(driver.log_path, "a", encoding="utf-8") as handle:
                handle.write(f"chunk {index}: " + "x" * 500 + "\n")
            await asyncio.sleep(0.05)

    streamer = asyncio.create_task(_stream_output())
    try:
        await backend.run(session, "do work")
    finally:
        streamer.cancel()
        await asyncio.gather(streamer, return_exceptions=True)

    pane_size = os.path.getsize(backend.paths(session)["pane_log"])
    total_fed = sum(len(chunk.encode("utf-8")) for chunk in fed)

    # Каждый байт pane.log попадает в эмулятор ровно один раз: раньше цикл
    # мониторинга переигрывал всю историю запроса на каждом опросе.
    assert len(fed) > 1, "цикл должен был сделать несколько опросов"
    assert total_fed <= pane_size


def _slow_pane_read(monkeypatch, delay: float) -> None:
    """Имитирует чтение многомегабайтного pane.log: блокирующая задержка на syscall."""

    original = tmux_backend_module._read_pane_chunk

    def _slow(log_path, cursor, **kwargs):
        time.sleep(delay)
        return original(log_path, cursor, **kwargs)

    monkeypatch.setattr(tmux_backend_module, "_read_pane_chunk", _slow)


@asynccontextmanager
async def _loop_lag_probe():
    """Копит задержки между тиками: они растут, если цикл событий кто-то держит."""

    lags: list[float] = []

    async def _tick():
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.01)
            lags.append(time.monotonic() - before)

    task = asyncio.create_task(_tick())
    await asyncio.sleep(0)
    try:
        yield lags
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_tmux_monitor_keeps_event_loop_responsive(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=5)
    session = _session(tmp_path)
    _slow_pane_read(monkeypatch, 0.8)

    async with _loop_lag_probe() as lags:
        await backend.run(session, "do work")

    assert lags, "проба должна была сделать хотя бы один тик"
    # Чтение pane.log и разбор экрана уходят в поток, поэтому цикл событий
    # продолжает крутиться всё время, пока они длятся.
    assert max(lags) < 0.3


@pytest.mark.asyncio
async def test_tmux_recovery_check_keeps_event_loop_responsive(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, idle_fallback_sec=0.05)
    session = _session(tmp_path)
    paths = backend.paths(session)
    request_id = "recovery-lag"
    driver.sessions.add(paths["session_name"])
    os.makedirs(paths["runtime_dir"], exist_ok=True)
    with open(paths["pane_log"], "w", encoding="utf-8") as handle:
        handle.write("ответ\n")
    TmuxExecutionBackend._write_state(
        paths,
        {
            "state": "failed",
            "active_request_id": None,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
        },
    )
    TmuxExecutionBackend._write_last_request(
        paths,
        {"request_id": request_id, "started_at": 10.0, "offset": 0, "delivery_state": "pending"},
    )

    class SlowTranscriptReader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            # Чтение журнала упирается в диск — оно обязано уйти в поток.
            time.sleep(0.8)
            return TranscriptPollResult(
                assistant_text="ответ",
                complete=True,
                available=True,
                recognized=True,
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", SlowTranscriptReader)

    async with _loop_lag_probe() as lags:
        recovery = await backend.get_recovery_request(session)

    assert recovery is not None
    assert lags, "проба должна была сделать хотя бы один тик"
    assert max(lags) < 0.3


@pytest.mark.asyncio
async def test_tmux_backend_captures_resume_token_split_across_reads(tmp_path):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = "working"
    backend = TmuxExecutionBackend(
        driver=driver,
        poll_interval_sec=0.01,
        idle_fallback_sec=5,
        quiet_timeout_sec=0.2,
    )
    session = _session(tmp_path)
    session.tool.resume_regex = r"session_id:\s*([0-9a-f-]{8,})"

    async def _stream_output():
        while driver.log_path is None or not driver.sent_prompts:
            await asyncio.sleep(0.01)
        # Токен разрывается между двумя опросами: первый кусок обрывается
        # посреди строки с идентификатором сессии.
        with open(driver.log_path, "a", encoding="utf-8") as handle:
            handle.write("session_id: 1234abcd-")
        await asyncio.sleep(0.08)
        with open(driver.log_path, "a", encoding="utf-8") as handle:
            handle.write("5678-9abc\n")

    streamer = asyncio.create_task(_stream_output())
    try:
        await backend.run(session, "do work")
    finally:
        streamer.cancel()
        await asyncio.gather(streamer, return_exceptions=True)

    assert session.resume_token == "1234abcd-5678-9abc"


@pytest.mark.asyncio
async def test_send_other_text_fails_if_cli_keeps_field_open(tmp_path, monkeypatch):
    driver = _OtherFieldDriver()
    driver.capture_outputs = [_OTHER_TEXT_PROMPT, "", _OTHER_TEXT_PROMPT]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    monkeypatch.setattr(tmux_backend_module, "_OTHER_TEXT_WAIT_SEC", 0.05)

    with pytest.raises(TmuxDriverError, match="not accepted"):
        await backend.send_other_text(session, "Кухня мира", choice_number="5")

    assert driver.sent_prompts == ["Кухня мира"]
    assert "paste_buffer" not in driver.events


@pytest.mark.asyncio
async def test_other_text_capture_failure_does_not_fall_back_to_paste(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    driver.capture_outputs = [_OTHER_TEXT_PROMPT]
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    monkeypatch.setattr(tmux_backend_module, "_OTHER_TEXT_WAIT_SEC", 0.05)

    async def capture(_pane_target):
        if driver.capture_outputs:
            return driver.capture_outputs.pop(0)
        raise TmuxDriverError("capture failed")

    driver.capture_pane = capture
    with pytest.raises(TmuxDriverError, match="not accepted"):
        await backend.send_other_text(session, "Ответ")
    assert driver.sent_prompts == ["Ответ"]
    assert "paste_buffer" not in driver.events


@pytest.mark.asyncio
async def test_cancelling_other_acceptance_wait_does_not_send_second_enter(tmp_path):
    driver = _OtherFieldDriver()
    driver.capture_outputs = []
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    waiting = asyncio.Event()

    async def capture(_pane_target):
        if "send_enter" in driver.events:
            waiting.set()
        return _OTHER_TEXT_PROMPT

    driver.capture_pane = capture
    task = asyncio.create_task(backend.send_other_text(session, "Ответ"))
    await asyncio.wait_for(waiting.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert driver.events.count("send_enter") == 1


@pytest.mark.asyncio
async def test_cancelling_other_typing_finishes_answer_before_enter(tmp_path):
    driver = _OtherFieldDriver()
    driver.capture_outputs = []
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    started = asyncio.Event()
    release = asyncio.Event()

    async def type_text(_pane_target, text):
        started.set()
        await release.wait()
        driver.events.append("type_text")
        driver.sent_prompts.append(text)

    driver.type_text = type_text
    task = asyncio.create_task(backend.send_other_text(session, "Полный ответ"))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert driver.sent_prompts == ["Полный ответ"]
    assert driver.events[-2:] == ["type_text", "send_enter"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["menu", "transcript"])
async def test_idle_tmux_wait_keeps_cursor_until_new_output(tmp_path, monkeypatch, _isolated_home, change):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = False
    paths = _activate_tmux(backend, session, driver)
    log = Path(paths["pane_log"])
    log.write_text("old", encoding="utf-8")
    transcript = _isolated_home / ".claude" / "projects" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    old_reply = '{"type":"assistant","message":{"content":"old"}}\n'
    transcript.write_text(old_reply, encoding="utf-8")
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="observe", started_at=time.time(), offset=3, prompt="",
        dest={"kind": "telegram", "chat_id": 1}, observe=True,
        transcript_locator=TranscriptLocator(provider="claude", path=str(transcript), start_offset=len(old_reply)),
    )

    backend._write_last_request(paths, {"request_id": "observe", "started_at": time.time(), "transcript_path": str(transcript)})

    async def observe(_session):
        return request

    monkeypatch.setattr(backend, "build_observe_request", observe)
    captured = asyncio.Event()

    async def capture(_target):
        captured.set()
        if change == "menu" and log.read_text() != "old":
            return "Choose\n1. Yes\n2. No\nSelect with numbers [1-2]. Then Enter to submit:"
        return "old pane"

    driver.capture_pane = capture
    task = asyncio.create_task(backend.wait_for_output(session))
    await asyncio.wait_for(captured.wait(), timeout=1)
    assert not task.done()
    assert session.busy is False
    metadata = (
        '{"type":"system","subtype":"away_summary"}\n'
        '{"type":"file-history-snapshot"}\n'
    )
    transcript.write_text(old_reply + metadata, encoding="utf-8")
    await asyncio.sleep(1.1)
    assert not task.done()
    if change == "transcript":
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write('{"type":"user","message":{"content":"new request"}}\n')
    else:
        # Новый вопрос выбора виден на экране, но отсутствует в JSONL.
        log.write_text("new", encoding="utf-8")
    result = await asyncio.wait_for(task, timeout=2)
    assert result is request
    assert result.offset == 3
    assert result.transcript_locator.start_offset == len(old_reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False])
async def test_idle_tmux_wait_stops_for_new_run_or_closed_pane(tmp_path, monkeypatch, busy):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = busy
    paths = _activate_tmux(backend, session, driver)
    backend._write_last_request(paths, {"request_id": "observe", "started_at": time.time()})
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="observe", started_at=time.time(), offset=0, prompt="", dest={}, observe=True,
    )

    async def observe(_session):
        return request

    monkeypatch.setattr(backend, "build_observe_request", observe)
    if not busy:
        driver.sessions.clear()
    assert await asyncio.wait_for(backend.wait_for_output(session), timeout=2) is None


@pytest.mark.asyncio
async def test_idle_watch_keeps_output_written_during_final_delivery(tmp_path, _isolated_home):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = False
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("old new", encoding="utf-8")
    transcript = _isolated_home / ".claude" / "projects" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    old_reply = '{"type":"assistant","message":{"content":"old"}}\n'
    transcript.write_text(
        old_reply + '{"type":"assistant","message":{"content":"new"}}\n', encoding="utf-8",
    )
    backend._write_last_request(paths, {
        "request_id": "done", "delivery_state": "delivered", "started_at": time.time(),
        "transcript_path": str(transcript), "transcript_provider": "claude", "transcript_offset": 0,
    })
    state = backend._read_state(paths)
    state.update(
        observed_request_id="done", observed_pane_offset=3,
        observed_transcript_path=str(transcript), observed_transcript_offset=len(old_reply),
    )
    backend._write_state(paths, state)

    request = await asyncio.wait_for(backend.wait_for_output(session), timeout=2)

    assert request is not None
    assert request.offset == 3
    assert request.observe is True


@pytest.mark.asyncio
async def test_idle_snapshot_watch_preserves_time_boundary_and_detects_same_size_rewrite(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = False
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("old", encoding="utf-8")
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("new", encoding="utf-8")
    boundary = time.time() - 10
    backend._write_last_request(paths, {
        "request_id": "done", "delivery_state": "delivered",
        "transcript_provider": "gemini", "transcript_path": str(snapshot), "transcript_offset": 0,
    })
    state = backend._read_state(paths)
    state.update(
        observed_request_id="done", observed_pane_offset=3, observed_at=boundary,
        observed_transcript_path=str(snapshot), observed_transcript_offset=3, observed_transcript_mtime=boundary,
    )
    backend._write_state(paths, state)

    request = await asyncio.wait_for(backend.wait_for_output(session), timeout=2)

    assert request.started_at == boundary
    assert request.transcript_locator.start_offset == 3


@pytest.mark.asyncio
async def test_cancelled_monitor_saves_cursor_before_idle_watch(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, answer_idle_sec=100)
    session = _session(tmp_path)
    session.busy = False
    session._preserve_tmux_on_shutdown = True
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("new answer", encoding="utf-8")
    backend._write_last_request(paths, {"request_id": "cancelled", "delivery_state": "delivered", "started_at": time.time()})
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="cancelled", started_at=time.time(), offset=0, prompt="", dest={},
    )

    class Reader:
        locator = None
        cursor = 10

        def poll(self):
            return TranscriptPollResult(assistant_text="new answer", available=True, recognized=True)

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: Reader())
    monitor = asyncio.create_task(backend._monitor_request(session, paths, request))
    await asyncio.wait_for(_wait_for_preview(session), timeout=1)
    monitor.cancel()
    await asyncio.gather(monitor, return_exceptions=True)
    state = backend._read_state(paths)
    assert state["observed_request_id"] == "cancelled"
    assert state["observed_pane_offset"] == len("new answer")

    watcher = asyncio.create_task(backend.wait_for_output(session))
    try:
        await asyncio.sleep(1.1)
        assert not watcher.done()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", ["claude", "codex"])
async def test_explicit_reread_reads_saved_reply_for_claude_and_codex(tmp_path, cli_name):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.cli.active_cli = cli_name
    session.tool.name = cli_name
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("old pane", encoding="utf-8")
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("old answer", encoding="utf-8")
    backend._write_last_request(paths, {
        "request_id": "done", "started_at": 10.0, "delivery_state": "delivered",
        "transcript_provider": cli_name, "transcript_path": str(transcript), "transcript_offset": 2,
    })

    request = await backend.build_reread_request(session)

    assert request.observe is True
    assert request.offset == len("old pane")
    assert request.started_at == 10.0
    assert request.transcript_locator.start_offset == 2
    background_request = await backend.build_observe_request(session)
    assert background_request.transcript_locator.start_offset == transcript.stat().st_size


@pytest.mark.asyncio
@pytest.mark.parametrize("notes_after_reply, new_reply", [(False, False), (True, False), (False, True)])
async def test_codex_reread_writes_only_last_100_events_once(tmp_path, monkeypatch, notes_after_reply, new_reply):
    from app.services import session_tick_history_store as ticks

    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, answer_idle_sec=0.05)
    session = _session(tmp_path)
    session.cli.active_cli = session.tool.name = "codex"
    session.last_tick_value = ""
    session.tick_seen = 0
    session._update_activity = Session._update_activity.__get__(session)
    paths = _activate_tmux(backend, session, driver)
    transcript = _write_cli_transcript(cli="codex", workdir=session.workdir, session_id="thread", text="Итог")
    records = [
        json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": f"Шаг {i:04d}"}})
        for i in range(1000)
    ]
    records.append(transcript.read_text(encoding="utf-8").strip())
    expected = [f"Шаг {i:04d}" for i in range(901, 1000)] + ["Итог"]
    if notes_after_reply:
        expected = [f"Заметка {i}" for i in range(100)]
        records.append(json.dumps({
            "type": "response_item", "payload": {"type": "reasoning", "summary": [{"text": t} for t in expected]},
        }))
    transcript.write_text("\n".join(records) + "\n", encoding="utf-8")
    backend._write_last_request(paths, {
        "request_id": "done", "started_at": time.time() - 120, "delivery_state": "delivered",
        "transcript_provider": "codex", "transcript_path": str(transcript), "transcript_offset": 0,
        "transcript_session_id": "thread",
    })
    writes = []
    monkeypatch.setattr(ticks, "_write_atomic", lambda path, items: writes.append(list(items)))
    request = await backend.build_reread_request(session)
    if new_reply:
        with transcript.open("a", encoding="utf-8") as stream:
            for payload in (
                {"type": "agent_message", "message": "Следующий шаг"},
                {"type": "task_complete", "last_agent_message": "Новый итог"},
            ):
                stream.write(json.dumps({"type": "event_msg", "payload": payload}) + "\n")
    result = await asyncio.wait_for(backend.recover(session, request), timeout=2)

    assert result.text == session.last_assistant_text_value == ("Новый итог" if new_reply else "Итог")
    assert [item["value"] for item in writes[0]] == expected
    assert session.tick_seen == (102 if new_reply else 100)
    assert [items[-1]["value"] for items in writes[1:]] == (["Следующий шаг", "Новый итог"] if new_reply else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", ["claude", "codex"])
async def test_reread_shows_latest_saved_reply_without_new_output(tmp_path, cli_name):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, answer_idle_sec=0.05)
    session = _session(tmp_path)
    session.cli.active_cli = cli_name
    session.tool.name = cli_name
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("", encoding="utf-8")
    transcript = _write_cli_transcript(
        cli=cli_name, workdir=session.workdir, session_id="claude-thread", text="Последний ответ агента",
    )
    records = transcript.read_text(encoding="utf-8")
    previous = {
        "type": "assistant", "sessionId": "claude-thread", "timestamp": _iso_utc(time.time() - 60),
        "message": {"role": "assistant", "content": [{"type": "text", "text": "Предыдущий ответ"}]},
    }
    transcript.write_text(json.dumps(previous) + "\n" + records, encoding="utf-8")
    backend._write_last_request(paths, {
        "request_id": "done", "started_at": time.time() - 120, "delivery_state": "delivered",
        "transcript_provider": cli_name, "transcript_path": str(transcript), "transcript_offset": 0,
        "transcript_session_id": "claude-thread",
    })
    before = transcript.stat().st_size
    request = await backend.build_reread_request(session)
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        preview = await asyncio.wait_for(_wait_for_preview(session), timeout=1)
        assert preview == "Последний ответ агента"
        result = await asyncio.wait_for(monitor, timeout=2)
        assert result.text == "Последний ответ агента"
        assert transcript.stat().st_size == before
        assert driver.sent_key_sequences == []
        assert driver.sent_prompts == []
    finally:
        if not monitor.done():
            monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("reader_available", [False, True])
async def test_observe_never_delivers_terminal_history_without_new_assistant_record(tmp_path, monkeypatch, reader_available):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, answer_idle_sec=0.02, quiet_timeout_sec=0.06)
    session = _session(tmp_path)
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("Старый ответ\nИстория давно завершённой работы\n", encoding="utf-8")

    class Reader:
        locator = None

        def poll(self):
            return TranscriptPollResult(available=True, recognized=True)

        def get_all_relevant_paths(self):
            return []

    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: Reader() if reader_available else None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="old", started_at=time.time(), offset=0, prompt="", dest={}, observe=True,
    )
    result = await asyncio.wait_for(backend.recover(session, request), timeout=1)
    assert result.text == ""
    assert not getattr(session, "last_assistant_text_value", "")


def test_monitoring_activity_ignores_fresh_redraw_of_old_transcript(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("fresh redraw", encoding="utf-8")
    transcript = tmp_path / "old.jsonl"
    transcript.write_text("old", encoding="utf-8")
    old = time.time() - 3601
    os.utime(transcript, (old, old))
    backend._write_last_request(paths, {"request_id": "old", "started_at": old, "transcript_path": str(transcript)})
    assert backend.has_recent_activity(session) is False
    backend.record_input_activity(session)
    assert backend.has_recent_activity(session) is True


@pytest.mark.asyncio
async def test_monitor_detaches_after_inactivity_without_ctrl_c_or_final_reply(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=100, answer_idle_sec=100)
    session = _session(tmp_path)
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text("old answer", encoding="utf-8")
    monkeypatch.setattr(tmux_backend_module, "_MONITOR_INACTIVITY_SEC", 0.04, raising=False)
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="old", started_at=time.time(), offset=0, prompt="", dest={}, observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(monitor, timeout=0.5)
    assert driver.sent_ctrl_c is False
    assert paths["session_name"] in driver.sessions
    assert backend._read_state(paths)["state"] == "idle"


@pytest.mark.asyncio
async def test_idle_watch_ignores_redraw_until_transcript_grows(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = False
    paths = _activate_tmux(backend, session, driver)
    log = Path(paths["pane_log"])
    log.write_text("old", encoding="utf-8")
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("old", encoding="utf-8")
    backend._write_last_request(paths, {
        "request_id": "done", "started_at": time.time(), "delivery_state": "delivered",
        "transcript_provider": "codex", "transcript_path": str(transcript), "transcript_offset": 0,
    })
    ready = asyncio.Event()

    async def capture(_target):
        ready.set()
        return "Перерисовка старого ответа" if log.read_text() != "old" else "old pane"

    driver.capture_pane = capture
    watcher = asyncio.create_task(backend.wait_for_output(session))
    try:
        await asyncio.wait_for(ready.wait(), timeout=1)
        log.write_text("redraw old history", encoding="utf-8")
        await asyncio.sleep(1.1)
        assert not watcher.done()
        transcript.write_text("old new assistant response", encoding="utf-8")
        request = await asyncio.wait_for(watcher, timeout=2)
        assert request.transcript_locator.start_offset == len("old")
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.parametrize("age,expected", [(3599, True), (3600, False), (3601, False)])
def test_monitor_activity_hour_boundary_ignores_monitor_start_timestamp(tmp_path, monkeypatch, age, expected):
    backend = TmuxExecutionBackend(driver=FakeTmuxDriver())
    session = _session(tmp_path)
    paths = backend.paths(session)
    now = time.time()
    backend._write_last_request(paths, {"request_id": "old", "started_at": now - age})
    backend._write_state(paths, {"state": "active", "last_activity_at": now})
    monkeypatch.setattr(tmux_backend_module.time, "time", lambda: now)
    assert backend.has_recent_activity(session) is expected


@pytest.mark.asyncio
async def test_idle_wait_expires_without_any_terminal_reads_after_hour(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = False
    paths = _activate_tmux(backend, session, driver)
    backend._write_last_request(paths, {"request_id": "recent", "started_at": time.time()})
    monkeypatch.setattr(tmux_backend_module, "_MONITOR_INACTIVITY_SEC", 0.1)
    assert await asyncio.wait_for(backend.wait_for_output(session), timeout=2) is None
    assert driver.sent_ctrl_c is False
    assert driver.capture_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["Choose\n1. Yes\n2. No\nSelect with numbers [1-2]. Then Enter to submit:", _OTHER_TEXT_PROMPT])
async def test_waiting_for_number_or_other_expires_without_ctrl_c(tmp_path, monkeypatch, prompt):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=100, answer_idle_sec=100)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text(prompt, encoding="utf-8")
    monkeypatch.setattr(tmux_backend_module, "_MONITOR_INACTIVITY_SEC", 0.08)
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="waiting", started_at=time.time(), offset=0, prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(backend.recover(session, request), timeout=0.5)
    assert driver.sent_ctrl_c is False
    assert paths["session_name"] in driver.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("partial_redraw", [False, True])
async def test_recovering_old_menu_does_not_restart_inactivity_clock(tmp_path, monkeypatch, partial_redraw):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=10000, answer_idle_sec=10000)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    paths = _activate_tmux(backend, session, driver)
    menu = "Choose\n1. Yes\n2. No\nSelect with numbers [1-2]. Then Enter to submit:"
    Path(paths["pane_log"]).write_text("" if partial_redraw else menu, encoding="utf-8")
    driver.capture_outputs = [menu]
    clock = [time.time()]
    old = clock[0] - 3599
    backend._write_last_request(paths, {"request_id": "old", "started_at": old})
    monkeypatch.setattr(tmux_backend_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="old", started_at=old, offset=0, prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        if partial_redraw:
            await asyncio.sleep(0.03)
            Path(paths["pane_log"]).write_text(menu, encoding="utf-8")
        await asyncio.wait_for(_wait_for_preview(session), timeout=1)
        assert "last_cli_activity_at" not in backend._read_state(paths)
        clock[0] += 2
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(monitor, timeout=1)
        assert driver.sent_ctrl_c is False
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_redrawing_same_choice_does_not_wake_watch_or_refresh_activity(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    session.busy = False
    paths = _activate_tmux(backend, session, driver)
    backend._write_last_request(paths, {"request_id": "old", "started_at": time.time()})
    menu = "Choose\n1. Yes\n2. No\nSelect with numbers [1-2]. Then Enter to submit:"
    ready = asyncio.Event()

    async def capture(_target):
        if not ready.is_set():
            ready.set()
            return menu
        return menu + "\n"

    driver.capture_pane = capture
    watcher = asyncio.create_task(backend.wait_for_output(session))
    try:
        await asyncio.wait_for(ready.wait(), timeout=1)
        await asyncio.sleep(1.1)
        assert not watcher.done()
        assert "last_cli_activity_at" not in backend._read_state(paths)
        monkeypatch.setattr(tmux_backend_module, "_MONITOR_INACTIVITY_SEC", 0)
        assert await asyncio.wait_for(watcher, timeout=2) is None
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_partial_option_list_does_not_extend_monitoring(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=10000, answer_idle_sec=10000)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    paths = _activate_tmux(backend, session, driver)
    full = "Choose\n1. Yes\n2. No\n3. Other\nSelect with numbers [1-3]. Then Enter to submit:"
    partial = "Choose\n1. Yes\n2. No\nSelect with numbers [1-3]. Then Enter to submit:"
    log = Path(paths["pane_log"])
    log.write_text(full, encoding="utf-8")
    driver.capture_outputs = [full]
    clock = [time.time()]
    old = clock[0] - 3599
    backend._write_last_request(paths, {"request_id": "old", "started_at": old})
    monkeypatch.setattr(tmux_backend_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="old", started_at=old, offset=0, prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        await asyncio.wait_for(_wait_for_preview(session), timeout=1)
        for frame in (partial, full):
            with log.open("a", encoding="utf-8") as handle:
                handle.write("\x1b[2J\x1b[H" + frame)
            await asyncio.sleep(0.06)
            assert "last_cli_activity_at" not in backend._read_state(paths)
        clock[0] += 2
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(monitor, timeout=1)
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_recover_reconnects_pipe_and_reads_existing_confirmation_from_live_pane(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    paths = _activate_tmux(backend, session, driver)
    log = Path(paths["pane_log"])
    log.write_text("old frozen pane", encoding="utf-8")
    old = time.time() - 7200
    backend._write_last_request(paths, {"request_id": "s46", "started_at": old})
    # Ответ на Other — свежая активность, хотя исходному запросу уже два часа.
    backend.record_input_activity(session)
    confirmation = "Review your answers\nReady to submit your answers?\ny. Submit answers\nn. Cancel\nEnter y/n:"

    async def capture(_target):
        return confirmation

    driver.capture_pane = capture
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="s46", started_at=old, offset=log.stat().st_size,
        prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    session._preserve_tmux_on_shutdown = True
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        preview = await asyncio.wait_for(_wait_for_preview(session), timeout=0.5)
        from sessions.session_run_service import SessionRunService

        assert SessionRunService._parse_cli_choice_question(preview)[1] == ["y. Submit answers", "n. Cancel"]
        assert driver.pipe_calls == 1
        assert driver.new_session_commands == []
        assert log.read_text() == "old frozen pane"
        assert driver.sent_key_sequences == []
        assert driver.sent_prompts == []
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_live_ready_pane_does_not_revive_confirmation_from_frozen_log(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=0.05)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    paths = _activate_tmux(backend, session, driver)
    Path(paths["pane_log"]).write_text(
        "Review your answers\n> Что сделать?\n→ Да\ny. Submit answers\nn. Cancel\nEnter y/n:", encoding="utf-8",
    )

    async def capture(_target):
        return "Ответ принят\n❯"

    driver.capture_pane = capture
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="old", started_at=time.time(), offset=0, prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    result = await asyncio.wait_for(backend.recover(session, request), timeout=0.3)
    assert result.text == ""
    assert not getattr(session, "last_assistant_text_value", "")
    assert driver.sent_key_sequences == []


@pytest.mark.asyncio
async def test_existing_tmux_session_reconnects_pipe_before_submitting_input(tmp_path):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver)
    session = _session(tmp_path)
    paths = _activate_tmux(backend, session, driver)
    created = await backend._ensure_started(session, paths)
    assert created is False
    assert driver.new_session_commands == []
    assert driver.pipe_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hint", ["", "Answer y or n.\n"])
async def test_other_answer_is_submitted_automatically_with_monitor_running(tmp_path, monkeypatch, hint):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    session._preserve_tmux_on_shutdown = True
    paths = _activate_tmux(backend, session, driver)
    log = Path(paths["pane_log"])
    log.write_text("frozen old output", encoding="utf-8")
    screen = [_OTHER_TEXT_PROMPT]
    confirmation_seen_again = asyncio.Event()
    confirmation = (
        "Questions: Действие (answered)\nReview your answers\n> Что сделать?\n→ Мой ответ\n"
        f"y. Submit answers\nn. Cancel\n{hint}Enter y/n:"
    )

    async def capture(_target):
        if screen[0] == confirmation and driver.sent_key_sequences:
            confirmation_seen_again.set()
        return screen[0]

    async def enter(_target):
        driver.events.append("send_enter")
        screen[0] = confirmation

    driver.capture_pane = capture
    driver.send_enter = enter
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="old", started_at=time.time(), offset=log.stat().st_size,
        prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        await backend.send_other_text(session, "Мой ответ")
        await asyncio.wait_for(confirmation_seen_again.wait(), timeout=1)
        assert session._tmux_choice_text == ""
        assert driver.sent_prompts == ["Мой ответ"]
        assert driver.events.count("send_enter") == 1
        assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]
        assert log.read_text() == "frozen old output"
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_answered_questions_screen_is_submitted_without_buttons(tmp_path, monkeypatch):
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, quiet_timeout_sec=30)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    session._preserve_tmux_on_shutdown = True
    paths = _activate_tmux(backend, session, driver)
    confirmation = (
        "Мой совет: формат «Сравнение вариантов».\n"
        "Questions: Формат (answered), Название (answered)\n"
        "Формат: Сравнение (Recommended)\n"
        "Название: Квадрант Gartner\n"
        "y. Submit answers\n"
        "n. Cancel\n"
        "Enter y/n:\n"
        "esc to cancel\n"
    )

    async def capture(_target):
        return confirmation

    driver.capture_pane = capture
    monkeypatch.setattr(backend, "_build_transcript_reader", lambda *_args: None)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="s46", started_at=time.time(), offset=0,
        prompt="", dest={"kind": "telegram", "chat_id": 42}, observe=True,
    )
    monitor = asyncio.create_task(backend.recover(session, request))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if driver.sent_key_sequences:
                break
        assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]
        assert session._tmux_choice_text == ""
        await asyncio.sleep(0.05)
        assert driver.sent_key_sequences == [(paths["pane_target"], ("y", "Enter"))]
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", _TRANSCRIPT_CLIS)
async def test_transcript_menu_example_does_not_hold_cli_turn(tmp_path, monkeypatch, cli_name):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    if cli_name == "kimi":
        driver.capture_outputs = [KIMI_READY_PANE]
    driver.response_text = "Working"
    answer = "Пример меню:\n1. Да\n2. Нет\nSelect with numbers [1-2]. Then Enter to submit:"

    class Reader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(assistant_text=answer, available=True, recognized=True, complete=True)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", Reader)
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01)
    session = _session(tmp_path)
    session.cli.active_cli = cli_name
    session.tool.name = cli_name
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=True))
    result = await asyncio.wait_for(backend.run(session, "do work"), timeout=2)
    assert result.text == answer
    assert result.diagnostics["completion_source"] == "transcript"
    assert session._tmux_choice_text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("preview_enabled", [False, True])
async def test_live_menu_keeps_transcript_explanation_separate(tmp_path, monkeypatch, preview_enabled):
    driver = FakeTmuxDriver()
    driver.autowrite_transcript = False
    driver.response_text = (
        "Почему так вышло:\n1. Завышен объём.\n2. Требуется дописывание.\n\n"
        "Questions: План\n> Чинить планировщик?\n1. Да\n2. Нет\n3. Other\n"
        "Select with numbers [1-3]. Then Enter to submit or Escape to cancel:"
    )

    original_capture = driver.capture_pane

    async def capture(target):
        return driver.response_text if driver._submitted else await original_capture(target)

    driver.capture_pane = capture
    explanation = "Полное значимое пояснение. " * 300

    class Reader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(assistant_text=explanation, available=True, recognized=True)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", Reader)
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, answer_idle_sec=0.05)
    session = _session(tmp_path)
    session.config = SimpleNamespace(defaults=SimpleNamespace(assistant_preview_enabled=preview_enabled))
    session._preserve_tmux_on_shutdown = True
    monitor = asyncio.create_task(backend.run(session, "do work"))
    try:
        assert await _wait_for_preview(session) == explanation
        from sessions.session_run_service import SessionRunService

        question, options = SessionRunService._parse_cli_choice_question(session._tmux_choice_text)
        assert question == "Questions: План\n> Чинить планировщик?"
        assert options == ["1. Да", "2. Нет"]
        assert session.last_assistant_text_value == explanation
        if preview_enabled:
            assert not monitor.done()
        else:
            result = await asyncio.wait_for(monitor, timeout=1)
            assert result.text.startswith(explanation)
            assert "Чинить планировщик?" in result.text
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_unfinished_native_reply_survives_pause_until_completion(tmp_path, monkeypatch):
    finished = [False]

    class Reader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(
                assistant_text="Готово" if finished[0] else "Ещё работаю",
                available=True, recognized=True, complete=finished[0],
            )

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", Reader)
    backend = TmuxExecutionBackend(driver=FakeTmuxDriver(), poll_interval_sec=0.01, answer_idle_sec=0.03)
    session = _session(tmp_path)
    monitor = asyncio.create_task(backend.run(session, "do work"))
    try:
        assert await _wait_for_preview(session) == "Ещё работаю"
        await asyncio.sleep(0.15)
        assert not monitor.done()
        finished[0] = True
        result = await asyncio.wait_for(monitor, timeout=1)
        assert result.text == "Готово"
        assert result.diagnostics["completion_source"] == "transcript"
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_observe_accepts_completed_reply_in_first_poll(tmp_path, monkeypatch):
    class Reader:
        def __init__(self, **kwargs):
            pass

        def poll(self):
            return TranscriptPollResult(assistant_text="Готово", available=True, recognized=True, complete=True)

    monkeypatch.setattr(tmux_backend_module, "CliTranscriptReader", Reader)
    driver = FakeTmuxDriver()
    backend = TmuxExecutionBackend(driver=driver, poll_interval_sec=0.01, answer_idle_sec=30)
    session = _session(tmp_path)
    _activate_tmux(backend, session, driver)
    request = tmux_backend_module.TmuxRecoveryRequest(
        request_id="done", started_at=time.time(), offset=0, prompt="", dest={}, observe=True,
    )
    result = await asyncio.wait_for(backend.recover(session, request), timeout=1)
    assert result.text == "Готово"
    assert result.diagnostics["completion_source"] == "transcript"
