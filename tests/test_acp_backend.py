from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from pathlib import Path

import pytest
import pytest_asyncio

from app.services.cli_backends import acp_backend
from app.services.cli_backends.acp_backend import AcpError, AcpQuestion
from config import AppConfig, DefaultsConfig, MCPConfig, TelegramConfig, ToolConfig
from session import SessionManager, set_session_cli_model_settings
from sessions.session_run_service import SessionRunService

FAKE_AGENT = str(Path(__file__).with_name("fake_agy_acp.py"))


@pytest_asyncio.fixture(autouse=True)
async def _release_runtimes():
    yield
    for runtime in list(acp_backend._RUNTIMES.values()):
        await acp_backend._drop_runtime(runtime)


def _log_path(tmp_path) -> Path:
    return tmp_path / "fake_acp.jsonl"


def _received(tmp_path) -> list[dict]:
    path = _log_path(tmp_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _methods(tmp_path) -> list[str]:
    return [str(item.get("method")) for item in _received(tmp_path) if item.get("method")]


async def _wait_for_prompt(tmp_path) -> None:
    for _ in range(100):
        if "session/prompt" in _methods(tmp_path):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("session/prompt was not sent")


async def _turn(tmp_path, prompt, *, key="s1", resume_token="", ask=None, events=None, model="", effort=""):
    return await acp_backend.run_turn(
        key=key,
        cmd=[sys.executable, FAKE_AGENT],
        cwd=str(tmp_path),
        env={**os.environ, "FAKE_ACP_LOG": str(_log_path(tmp_path))},
        resume_token=resume_token,
        prompt=prompt,
        on_event=(events.append if events is not None else (lambda _event: None)),
        ask=ask,
        model=model,
        effort=effort,
    )


@pytest.mark.asyncio
async def test_acp_process_group(tmp_path, monkeypatch):
    monkeypatch.setenv("CLI_PROXY_WORKGROUP", "team-test")
    spawn = asyncio.create_subprocess_exec
    groups = []

    async def capture_group(*args, **kwargs):
        groups.append(kwargs.pop("group", None))
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_group)
    await _turn(tmp_path, "hello")
    assert groups == ["team-test"]


@pytest.mark.asyncio
async def test_new_session_streams_text_and_auto_allows_permission(tmp_path) -> None:
    events = []

    result = await _turn(tmp_path, "hello", events=events)

    assert result.text == "echo: hello"
    assert result.stop_reason == "end_turn"
    assert result.error == ""
    assert result.session_id
    kinds = [event.kind for event in events]
    assert kinds == ["progress", "tool_event", "thinking", "assistant_text", "assistant_text"]
    assert events[1].text == "run_command: echo ok completed"
    init = next(item for item in _received(tmp_path) if item.get("method") == "initialize")
    assert init["params"]["clientCapabilities"] == {"elicitation": {"form": {}}}
    permission_reply = next(item for item in _received(tmp_path) if "result" in item and "outcome" in item["result"])
    assert permission_reply["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}


@pytest.mark.asyncio
async def test_second_turn_reuses_process_and_session(tmp_path) -> None:
    first = await _turn(tmp_path, "one")
    pid = acp_backend._RUNTIMES["s1"].connection.proc.pid

    second = await _turn(tmp_path, "two", resume_token=first.session_id)

    assert second.session_id == first.session_id
    assert acp_backend._RUNTIMES["s1"].connection.proc.pid == pid
    assert _methods(tmp_path).count("initialize") == 1
    assert _methods(tmp_path).count("session/new") == 1
    assert "session/load" not in _methods(tmp_path)


def _set_config_calls(tmp_path) -> list[tuple[str, str]]:
    return [
        (item["params"]["configId"], item["params"]["value"])
        for item in _received(tmp_path)
        if item.get("method") == "session/set_config_option"
    ]


@pytest.mark.asyncio
async def test_model_and_effort_are_set_inside_session_once(tmp_path) -> None:
    result = await _turn(tmp_path, "settings", model="gemini-4-pro", effort="high")
    again = await _turn(tmp_path, "settings", resume_token=result.session_id, model="gemini-4-pro", effort="high")

    assert result.text == again.text == "settings: gemini-4-pro/high"
    assert result.warnings == []
    assert _set_config_calls(tmp_path) == [("model", "gemini-4-pro"), ("thought_level", "high")]
    assert _methods(tmp_path).count("initialize") == 1


@pytest.mark.asyncio
async def test_legacy_model_id_is_split_into_model_and_effort(tmp_path) -> None:
    result = await _turn(tmp_path, "settings", model="gemini-4-pro-xhigh")

    assert result.text == "settings: gemini-4-pro/xhigh"
    assert _set_config_calls(tmp_path) == [("model", "gemini-4-pro"), ("thought_level", "xhigh")]


@pytest.mark.asyncio
async def test_unsupported_settings_are_reported(tmp_path) -> None:
    unknown = await _turn(tmp_path, "settings", model="gpt-x", effort="max")
    assert unknown.text == "settings: gemini-4-neon/medium"
    assert unknown.warnings == [
        "model gpt-x is not offered by agent: gemini-4-neon, gemini-4-pro, orchestrator, gemini-4-locked, gemini-4-slow",
        "effort max is not offered by agent: low, medium, high, xhigh",
    ]

    orchestrator = await _turn(tmp_path, "hi", resume_token=unknown.session_id, model="orchestrator", effort="high")
    assert orchestrator.warnings == ["effort high is not supported by the current model"]
    assert _set_config_calls(tmp_path) == [("model", "orchestrator")]


@pytest.mark.asyncio
async def test_settings_reset_returns_to_dialog_defaults(tmp_path) -> None:
    first = await _turn(tmp_path, "settings", model="gemini-4-pro", effort="high")
    reset = await _turn(tmp_path, "settings", resume_token=first.session_id)

    assert reset.text == "settings: gemini-4-neon/medium"
    assert _set_config_calls(tmp_path) == [
        ("model", "gemini-4-pro"), ("thought_level", "high"), ("model", "gemini-4-neon"), ("thought_level", "medium"),
    ]


@pytest.mark.asyncio
async def test_rejected_setting_is_warning_and_keeps_process(tmp_path) -> None:
    first = await _turn(tmp_path, "settings", model="gemini-4-locked", effort="max")
    again = await _turn(tmp_path, "settings", resume_token=first.session_id, model="gemini-4-locked", effort="max")

    assert first.text == again.text == "settings: gemini-4-neon/medium"
    assert first.warnings == [
        "model gemini-4-locked was rejected by agent: unknown config option (code -32602)",
        "effort max is not offered by agent: low, medium, high, xhigh",
    ]
    # Повторное предупреждение не дописывается к каждому ответу.
    assert again.warnings == []
    assert _methods(tmp_path).count("initialize") == 1


@pytest.mark.asyncio
async def test_cancel_while_applying_settings_skips_prompt(tmp_path) -> None:
    task = asyncio.ensure_future(_turn(tmp_path, "hello", model="gemini-4-slow"))
    for _ in range(100):
        if "session/set_config_option" in _methods(tmp_path):
            break
        await asyncio.sleep(0.05)
    await acp_backend.cancel_turn("s1")
    result = await task

    assert result.stop_reason == "cancelled"
    assert "session/prompt" not in _methods(tmp_path)


@pytest.mark.asyncio
async def test_cancel_while_process_starts_skips_prompt(tmp_path) -> None:
    task = asyncio.ensure_future(_turn(tmp_path, "hello"))
    await asyncio.sleep(0)
    await acp_backend.cancel_turn("s1")
    result = await task

    assert result.stop_reason == "cancelled"
    assert "session/prompt" not in _methods(tmp_path)
    assert (await _turn(tmp_path, "again", resume_token=result.session_id)).text == "echo: again"


@pytest.mark.asyncio
async def test_load_skips_history_replay(tmp_path) -> None:
    events = []

    result = await _turn(tmp_path, "fresh", resume_token="conv-1", events=events)

    assert result.session_id == "conv-1"
    assert result.text == "echo: fresh"
    assert all("old" not in str(event.text) for event in events)
    load = next(item for item in _received(tmp_path) if item.get("method") == "session/load")
    assert load["params"] == {"sessionId": "conv-1", "cwd": str(tmp_path), "mcpServers": []}


@pytest.mark.asyncio
async def test_load_error_is_reported_and_process_dropped(tmp_path) -> None:
    with pytest.raises(AcpError, match="conversation not found"):
        await _turn(tmp_path, "x", resume_token="missing")

    assert "s1" not in acp_backend._RUNTIMES


@pytest.mark.asyncio
async def test_question_answer_is_mapped_to_option_value(tmp_path) -> None:
    asked = []

    async def ask(question: AcpQuestion):
        asked.append(question)
        return "Blue"

    result = await _turn(tmp_path, "ask", ask=ask)

    assert asked == [AcpQuestion("Which color?", ("Red", "Blue"), False, True)]
    assert result.text == 'answer={"action": "accept", "content": {"q1": "2"}}'


@pytest.mark.asyncio
async def test_multi_select_answer_and_free_text(tmp_path) -> None:
    async def ask(question: AcpQuestion):
        assert question.multi_select is True
        assert question.options == ("Red", "Blue", "Green")
        return "Red\nGreen\nPurple"

    result = await _turn(tmp_path, "ask-multi", ask=ask)

    reply = json.loads(result.text.removeprefix("answer="))
    assert reply == {"action": "accept", "content": {"q1": ["Red", "Green"], "q1_other": "Purple"}}


@pytest.mark.asyncio
async def test_unanswered_question_cancels_form(tmp_path) -> None:
    async def ask(_question: AcpQuestion):
        return None

    result = await _turn(tmp_path, "ask", ask=ask)

    assert result.text == 'answer={"action": "cancel"}'


@pytest.mark.asyncio
async def test_cancel_turn_sends_session_cancel(tmp_path) -> None:
    task = asyncio.create_task(_turn(tmp_path, "slow"))
    for _ in range(100):
        if "session/prompt" in _methods(tmp_path):
            break
        await asyncio.sleep(0.05)

    await acp_backend.cancel_turn("s1")
    result = await task

    assert result.stop_reason == "cancelled"
    assert "session/cancel" in _methods(tmp_path)
    assert acp_backend.has_runtime("s1")


@pytest.mark.asyncio
async def test_cancel_closes_process_when_agent_ignores_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(acp_backend, "ACP_CANCEL_GRACE_SEC", 0.3)
    task = asyncio.create_task(_turn(tmp_path, "stuck"))
    for _ in range(100):
        if "session/prompt" in _methods(tmp_path):
            break
        await asyncio.sleep(0.05)

    await acp_backend.cancel_turn("s1")
    result = await task

    assert result.stop_reason == "cancelled"
    assert not acp_backend.has_runtime("s1")


@pytest.mark.asyncio
async def test_cancelled_task_stops_agent_turn_before_next_prompt(tmp_path) -> None:
    task = asyncio.create_task(_turn(tmp_path, "slow"))
    for _ in range(100):
        if "session/prompt" in _methods(tmp_path):
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    result = await _turn(tmp_path, "after", resume_token=acp_backend._RUNTIMES["s1"].session_id)

    assert result.text == "echo: after"
    methods = _methods(tmp_path)
    assert methods.index("session/cancel") < len(methods) - 1
    assert methods.count("initialize") == 1


@pytest.mark.asyncio
async def test_cancelling_turn_that_waits_for_previous_stop_keeps_session_usable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(acp_backend, "ACP_CANCEL_GRACE_SEC", 0.5)
    first = asyncio.create_task(_turn(tmp_path, "stuck"))
    await _wait_for_prompt(tmp_path)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(_turn(tmp_path, "two"))
    await asyncio.sleep(0.1)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second

    result = await asyncio.wait_for(_turn(tmp_path, "three"), 10)

    assert result.text == "echo: three"


@pytest.mark.asyncio
async def test_executor_error_marks_turn_failed(tmp_path) -> None:
    result = await _turn(tmp_path, "executor-error")

    assert result.text == "partial"
    assert result.error == "agent executor error: quota exhausted"


@pytest.mark.asyncio
async def test_crash_reports_stderr_and_next_turn_restarts(tmp_path) -> None:
    with pytest.raises(AcpError, match="executor exploded"):
        await _turn(tmp_path, "crash")
    assert "s1" not in acp_backend._RUNTIMES

    result = await _turn(tmp_path, "again")

    assert result.text == "echo: again"
    assert _methods(tmp_path).count("initialize") == 2


@pytest.mark.asyncio
async def test_idle_process_is_released(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(acp_backend, "ACP_IDLE_RELEASE_SEC", 0.2)
    await _turn(tmp_path, "hello")
    proc = acp_backend._RUNTIMES["s1"].connection.proc

    await asyncio.wait_for(proc.wait(), 5)

    assert "s1" not in acp_backend._RUNTIMES


@pytest.mark.asyncio
async def test_resolve_question_only_handles_known_ids() -> None:
    waiter = acp_backend.expect_answer("acp-q1")

    assert acp_backend.resolve_question("other-id", "x") is False
    assert acp_backend.resolve_question("acp-q1", "Red") is True
    assert await waiter == "Red"
    assert acp_backend.resolve_question("acp-q1", "Red") is False


@pytest.mark.asyncio
async def test_free_text_for_array_without_choices_is_kept() -> None:
    async def ask(question: AcpQuestion):
        assert question.options == () and question.allow_custom is True
        return "alpha\nbeta"

    params = {"requestedSchema": {"properties": {"tags": {"type": "array", "title": "Tags"}}}}

    assert await acp_backend.answer_elicitation_form(params, ask) == {"tags": ["alpha", "beta"]}


def test_split_executor_error_standalone() -> None:
    assert acp_backend.split_executor_error("⚠ failed to construct executor: no model\n") == (
        "",
        "failed to construct executor: no model",
    )
    assert acp_backend.split_executor_error("all good") == ("all good", "")


def _agy_config(tmp_path) -> AppConfig:
    return AppConfig(
        telegram=TelegramConfig(token="token", whitelist_chat_ids=[1]),
        tools={
            "agy": ToolConfig(
                name="agy",
                mode="headless",
                cmd=["agy", "--print={prompt}"],
                acp_cmd=[sys.executable, FAKE_AGENT],
                env={"FAKE_ACP_LOG": str(_log_path(tmp_path))},
                execution_backends=["acp"],
                default_execution_backend="acp",
            ),
        },
        defaults=DefaultsConfig(
            workdir=str(tmp_path),
            state_path=str(tmp_path / "state.json"),
            toolhelp_path=str(tmp_path / "toolhelp.json"),
            log_path=str(tmp_path / "bot.log"),
            default_cli="agy",
        ),
        mcp=MCPConfig(enabled=False),
        mcp_clients=[],
        presets=[],
        path=str(tmp_path / "config.yaml"),
    )


@pytest.mark.asyncio
async def test_session_run_prompt_uses_acp_and_keeps_resume_token(tmp_path) -> None:
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))

    first = await session.run_prompt("hello")
    token = session.resume_token
    second = await session.run_prompt("again")

    assert first == "echo: hello"
    assert second == "echo: again"
    assert token and session.resume_token == token
    assert session._active_execution_backend == "none"
    assert _methods(tmp_path).count("session/new") == 1

    (runtime,) = acp_backend._RUNTIMES.values()
    session.close()
    assert not acp_backend._RUNTIMES
    await asyncio.wait_for(runtime.connection.wait_closed(), 5)


@pytest.mark.asyncio
async def test_session_force_fresh_starts_new_acp_session(tmp_path) -> None:
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))
    await session.run_prompt("hello")
    first_token = session.resume_token

    await session.run_prompt("again", force_fresh=True)
    assert session.resume_token == first_token
    await session.run_prompt("back")

    assert _methods(tmp_path).count("session/new") == 2
    load = [item for item in _received(tmp_path) if item.get("method") == "session/load"]
    assert [item["params"]["sessionId"] for item in load] == [first_token]


@pytest.mark.asyncio
async def test_interrupted_first_turn_keeps_session_id(tmp_path) -> None:
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))
    task = asyncio.create_task(session.run_prompt("slow"))
    await _wait_for_prompt(tmp_path)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    (runtime,) = acp_backend._RUNTIMES.values()
    assert session.resume_token and session.resume_token == runtime.session_id


@pytest.mark.asyncio
async def test_session_model_change_keeps_process(tmp_path) -> None:
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))
    await session.run_prompt("hello")
    set_session_cli_model_settings(session, model="gemini-4-pro", effort="low")

    output = await session.run_prompt("settings")

    assert output == "settings: gemini-4-pro/low"
    (runtime,) = acp_backend._RUNTIMES.values()
    assert runtime.connection.cmd == [sys.executable, FAKE_AGENT]
    assert _methods(tmp_path).count("initialize") == 1


@pytest.mark.asyncio
async def test_session_shows_settings_warning(tmp_path) -> None:
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))
    set_session_cli_model_settings(session, model="orchestrator", effort="high")

    output = await session.run_prompt("settings")

    assert output == "settings: orchestrator/medium\n\n⚠️ effort high is not supported by the current model"


@pytest.mark.asyncio
async def test_session_run_prompt_appends_executor_error(tmp_path) -> None:
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))

    output = await session.run_prompt("executor-error")

    assert output == "partial\n\n⚠️ agent executor error: quota exhausted"


def _run_service(tmp_path, *, started: list):
    bot_app = types.SimpleNamespace(
        config=types.SimpleNamespace(defaults=types.SimpleNamespace(state_path=str(tmp_path / "state.json"))),
        manager=None,
        _shutdown_in_progress=False,
        ui_state=types.SimpleNamespace(pending_questions={}),
    )
    service = SessionRunService(
        bot_app=bot_app,
        persist_sessions=lambda: None,
        mode_tasks_list=lambda **_kwargs: [],
        mode_tasks_create=lambda **_kwargs: None,
        log_cli_dialog=lambda *_args, **_kwargs: None,
        reset_session_fields_like_sessions_reset=lambda *_args, **_kwargs: None,
    )
    service.start_prompt_task = lambda session, prompt, dest, context, task_name="": started.append(
        (session, prompt, dest, task_name)
    ) or True
    return service


@pytest.mark.asyncio
async def test_interrupted_turn_is_continued_once_after_restart(tmp_path) -> None:
    started = []
    service = _run_service(tmp_path, started=started)
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))
    service.bot_app.manager = manager

    service._mark_acp_turn(session, {"kind": "telegram", "chat_id": 1, "message_thread_id": 7, "image_paths": ["x"]},
                           active=True)

    assert await service.recover_acp_turns(None) == 1
    assert await service.recover_acp_turns(None) == 0
    recovered_session, prompt, dest, task_name = started[0]
    assert recovered_session is session
    assert prompt == "продолжи"
    assert task_name == "acp_recovery"
    assert dest["chat_id"] == 1 and dest["message_thread_id"] == 7
    assert "image_paths" not in dest


@pytest.mark.asyncio
async def test_finished_turn_clears_restart_marker(tmp_path) -> None:
    started = []
    service = _run_service(tmp_path, started=started)
    manager = SessionManager(_agy_config(tmp_path))
    session = manager.create(1, "agy", str(tmp_path))
    service.bot_app.manager = manager

    service._mark_acp_turn(session, {"chat_id": 1}, active=True)
    service._mark_acp_turn(session, {"chat_id": 1}, active=False)

    assert await service.recover_acp_turns(None) == 0
    assert started == []


@pytest.mark.asyncio
async def test_ask_callback_sends_card_and_waits_for_answer(tmp_path) -> None:
    started = []
    service = _run_service(tmp_path, started=started)
    sent = []
    cleared = []

    async def send_ask(_context, chat_id, session_id, qid, question, options, **kwargs):
        sent.append((chat_id, session_id, qid, question, options, kwargs))
        service.bot_app.ui_state.pending_questions[qid] = {"question": question}

    service.bot_app._send_ask_question = send_ask
    service.bot_app._clear_pending_question = lambda qid: cleared.append(
        service.bot_app.ui_state.pending_questions.pop(qid, None)
    )
    session = types.SimpleNamespace(id="sid")
    ask = service._acp_ask_callback(session, {"chat_id": 5, "message_thread_id": 9}, None)

    task = asyncio.create_task(ask(AcpQuestion("Which?", ("A", "B"), True, True)))
    for _ in range(50):
        if sent:
            break
        await asyncio.sleep(0.01)
    chat_id, session_id, qid, question, options, kwargs = sent[0]
    assert (chat_id, session_id, question, options) == (5, "sid", "Which?", ["A", "B"])
    assert kwargs["allow_custom"] is True and kwargs["message_thread_id"] == 9
    assert acp_backend.resolve_question(qid, "A\nB") is True

    assert await task == "A\nB"
    assert cleared and qid not in service.bot_app.ui_state.pending_questions
