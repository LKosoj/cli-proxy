"""Подключение acp: постоянный процесс Agent Client Protocol на сессию.

ACP — JSON-RPC 2.0 через stdin/stdout процесса, по одному JSON-объекту в строке.
Процесс (`agy acp`) живёт между запросами одной сессии и закрывается после часа
простоя. Повтор истории при `session/load` приходит до ответа на сам запрос,
поэтому события вне хода просто пропускаются.

Вопросы агента (`elicitation/create`) уходят в колбэк `ask`, разрешения на
инструменты (`session/request_permission`) подтверждаются автоматически.
Модель и уровень рассуждений выставляются в открытом диалоге через
`session/set_config_option` (как в paseo), а не флагами команды.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from app.services.cli_json_stream import CliJsonStreamEvent, _tool_label, _tool_result_text
from config import cli_workgroup
from modes.sdk.runtime.json_normalizer import loads_safe

logger = logging.getLogger(__name__)

ACP_PROTOCOL_VERSION = 1
ACP_IDLE_RELEASE_SEC = 3600.0
ACP_START_TIMEOUT_SEC = 60.0
ACP_CANCEL_GRACE_SEC = 5.0
# Ответ инструмента (rawOutput) приходит одной строкой и бывает большим.
_STREAM_LIMIT = 16 * 1024 * 1024
_METHOD_NOT_FOUND = -32601
_INTERNAL_ERROR = -32603
_OTHER_SUFFIX = "_other"
# Старый вид id модели agy: уровень рассуждений склеен с моделью (gemini-4-neon-high).
_LEGACY_MODEL_RE = re.compile(r"^(.+)-(xhigh|high|medium|low)$")

# agy сообщает о сбое исполнителя текстом ответа при stopReason=end_turn.
_EXECUTOR_ERROR_TRAILING_RE = re.compile(
    r"\n⚠ ((?:agent executor error|failed to construct executor): [^\r\n]+)\n$"
)
_EXECUTOR_ERROR_STANDALONE_RE = re.compile(
    r"^(?:⚠️?\s*)?((?:agent executor error|failed to construct executor): [^\r\n]+)\n?$"
)


class AcpError(RuntimeError):
    """Сбой ACP-процесса или протокола: показывается пользователю как ошибка хода."""


class AcpRequestError(AcpError):
    """Агент ответил на запрос ошибкой; сам процесс исправен."""


class _MethodNotFound(Exception):
    pass


@dataclass(frozen=True)
class AcpQuestion:
    question: str
    options: tuple[str, ...]
    multi_select: bool
    allow_custom: bool


AskCallback = Callable[[AcpQuestion], Awaitable[Optional[str]]]
EventCallback = Callable[[CliJsonStreamEvent], None]


@dataclass
class AcpTurnResult:
    text: str
    stop_reason: str
    session_id: str
    error: str = ""
    warnings: list[str] = field(default_factory=list)


class AcpConnection:
    """JSON-RPC поверх stdio дочернего процесса."""

    def __init__(
        self,
        cmd: list[str],
        *,
        cwd: str,
        env: dict[str, str],
        on_request: Callable[[str, dict], Awaitable[dict]],
        on_notification: Callable[[str, dict], None],
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = cwd
        self.env = env
        self._on_request = on_request
        self._on_notification = on_notification
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._closed_error: Optional[AcpError] = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._tasks: set[asyncio.Task] = set()
        self._readers: list[asyncio.Task] = []

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and self._closed_error is None

    async def start(self) -> None:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.cmd,
                group=cli_workgroup(),
                cwd=self.cwd,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STREAM_LIMIT,
                start_new_session=True,
            )
        except OSError as exc:
            raise AcpError(f"failed to start {' '.join(self.cmd)}: {exc}") from exc
        logger.info("acp process started pid=%s cmd=%s cwd=%s", self.proc.pid, self.cmd, self.cwd)
        self._readers = [
            asyncio.ensure_future(self._read_stdout()),
            asyncio.ensure_future(self._read_stderr()),
        ]

    async def request(self, method: str, params: dict, *, timeout: Optional[float] = None) -> dict:
        if self._closed_error is not None:
            raise self._closed_error
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"id": request_id, "method": method, "params": params})
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError as exc:
            raise AcpError(f"{method}: no response from agent in {timeout:.0f}s") from exc
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict) -> None:
        await self._send({"method": method, "params": params})

    async def close(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None and proc.stdin is not None and not proc.stdin.is_closing():
            # Закрытый stdin — штатный сигнал завершения для `agy acp`.
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), ACP_CANCEL_GRACE_SEC)
        except asyncio.TimeoutError:
            self.kill()
        await self.wait_closed()
        logger.info("acp process closed pid=%s returncode=%s", proc.pid, proc.returncode)

    async def wait_closed(self) -> None:
        """Дождаться выхода процесса и конца чтения его потоков."""

        if self.proc is not None:
            await self.proc.wait()
        await asyncio.gather(*self._readers, return_exceptions=True)

    def kill(self) -> None:
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, message: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise AcpError("agent process is not running")
        line = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n"
        try:
            proc.stdin.write(line.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise AcpError(f"agent process closed its input: {exc}") from exc

    async def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        reason = ""
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                self._dispatch(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            # Строка длиннее лимита: дальше поток не разобрать.
            reason = f"protocol line too long: {exc}"
            logger.error("acp stdout read failed pid=%s: %s", self.proc.pid, exc)
            self.kill()
        try:
            await asyncio.wait_for(self.proc.wait(), 2.0)
        except asyncio.TimeoutError:
            logger.warning("acp stdout closed but process is still running pid=%s", self.proc.pid)
        tail = " | ".join(self._stderr_tail)
        message = reason or f"agent process exited (code {self.proc.returncode})"
        self._closed_error = AcpError(f"{message}: {tail}" if tail else message)
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(self._closed_error)

    async def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        async for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._stderr_tail.append(line)
                logger.debug("acp stderr pid=%s: %s", self.proc.pid, line)

    def _dispatch(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        try:
            message = loads_safe(text)
        except json.JSONDecodeError:
            logger.warning("acp skipped non-JSON line: %.200s", text)
            return
        if not isinstance(message, dict):
            logger.warning("acp skipped non-object line: %.200s", text)
            return
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method and "id" in message:
            self._spawn(self._serve_request(message["id"], str(method), params))
        elif method:
            try:
                self._on_notification(str(method), params)
            except Exception:
                logger.exception("acp notification handler failed method=%s", method)
        elif "id" in message:
            future = self._pending.get(message["id"])
            if future is None or future.done():
                return
            error = message.get("error")
            if isinstance(error, dict):
                future.set_exception(
                    AcpRequestError(f"{error.get('message') or 'agent error'} (code {error.get('code')})")
                )
            else:
                result = message.get("result")
                future.set_result(result if isinstance(result, dict) else {})

    async def _serve_request(self, request_id: Any, method: str, params: dict) -> None:
        try:
            response: dict = {"id": request_id, "result": await self._on_request(method, params)}
        except _MethodNotFound:
            response = {"id": request_id, "error": {"code": _METHOD_NOT_FOUND, "message": f"Method not found: {method}"}}
        except Exception as exc:
            logger.exception("acp request handler failed method=%s", method)
            response = {"id": request_id, "error": {"code": _INTERNAL_ERROR, "message": str(exc)}}
        try:
            await self._send(response)
        except AcpError as exc:
            logger.warning("acp response not delivered method=%s: %s", method, exc)


@dataclass
class _Turn:
    on_event: EventCallback
    ask: Optional[AskCallback]
    text: str = ""
    cancelled: bool = False
    tool_labels: dict[str, str] = field(default_factory=dict)
    finished_tools: set[str] = field(default_factory=set)
    asks: set[asyncio.Task] = field(default_factory=set)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def emit(self, kind: str, text: str, payload: dict, *, session_id: str) -> None:
        if text:
            self.on_event(CliJsonStreamEvent(kind, "agy", payload, session_id, text=text))

    def cancel_asks(self) -> None:
        for task in list(self.asks):
            task.cancel()


class AcpRuntime:
    """Один процесс агента и его текущий ACP-диалог."""

    def __init__(self, key: str, cmd: list[str], cwd: str, env: dict[str, str]) -> None:
        self.key = key
        self.cmd = list(cmd)
        self.cwd = cwd
        self.session_id = ""
        # Настройки диалога из ответов agy: модель, thought_level, mode.
        self.config_options: list[dict] = []
        # Значения диалога до первой нашей правки: к ним возвращает сброс на «по умолчанию».
        self._initial_settings: dict[str, Any] = {}
        # Предупреждения о настройках уже показаны пользователем в этом процессе.
        self._reported_warnings: set[str] = set()
        self.turn: Optional[_Turn] = None
        # Ход, чью задачу отменили: агент ещё может его доигрывать.
        self.abandoned: Optional[asyncio.Task] = None
        self._idle_handle: Optional[asyncio.TimerHandle] = None
        self.connection = AcpConnection(
            cmd, cwd=cwd, env=env, on_request=self._on_request, on_notification=self._on_notification,
        )

    @property
    def alive(self) -> bool:
        return self.connection.alive

    async def start(self) -> None:
        await self.connection.start()
        await self.connection.request(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                # Без elicitation.form agy печатает варианты вопроса текстом и завершает ход.
                "clientCapabilities": {"elicitation": {"form": {}}},
                "clientInfo": {"name": "cli-proxy", "version": "1"},
            },
            timeout=ACP_START_TIMEOUT_SEC,
        )

    async def ensure_session(self, resume_token: str) -> None:
        token = str(resume_token or "").strip()
        if self.session_id and token == self.session_id:
            return
        params = {"cwd": self.cwd, "mcpServers": []}
        self.config_options = []
        self._initial_settings = {}
        if token:
            result = await self.connection.request(
                "session/load", {"sessionId": token, **params}, timeout=ACP_START_TIMEOUT_SEC,
            )
            self.session_id = token
            self._store_config_options(result)
            logger.info("acp session loaded key=%s session_id=%s", self.key, token)
            return
        result = await self.connection.request("session/new", params, timeout=ACP_START_TIMEOUT_SEC)
        session_id = str(result.get("sessionId") or "").strip()
        if not session_id:
            raise AcpError("session/new returned no sessionId")
        self.session_id = session_id
        self._store_config_options(result)
        logger.info("acp session created key=%s session_id=%s", self.key, session_id)

    async def apply_settings(self, model: str, effort: str) -> list[str]:
        """Выставить модель и уровень рассуждений; вернуть предупреждения для пользователя."""

        model = str(model or "").strip()
        effort = str(effort or "").strip().lower()
        warnings: list[str] = []
        if not model:
            await self._restore_option("model", warnings)
        else:
            values = _option_values(self._config_option("model"))
            legacy = _LEGACY_MODEL_RE.match(model)
            if values and model not in values and legacy and legacy.group(1) in values:
                model = legacy.group(1)
                effort = effort or legacy.group(2)
            if values and model not in values:
                warnings.append(f"model {model} is not offered by agent: {', '.join(values)}")
            else:
                await self._set_option("model", model, warnings)
        if not effort:
            await self._restore_option("thought_level", warnings)
        else:
            option = self._config_option("thought_level")
            values = _option_values(option)
            if option is None:
                warnings.append(f"effort {effort} is not supported by the current model")
            elif values and effort not in values:
                warnings.append(f"effort {effort} is not offered by agent: {', '.join(values)}")
            else:
                await self._set_option("thought_level", effort, warnings)
        for warning in warnings:
            logger.warning("acp settings key=%s: %s", self.key, warning)
        # Одно и то же предупреждение не дописываем к каждому ответу.
        fresh = [item for item in warnings if item not in self._reported_warnings]
        self._reported_warnings = set(warnings)
        return fresh

    def _config_option(self, category: str) -> Optional[dict]:
        for option in self.config_options:
            if option.get("category") == category or option.get("id") == category:
                return option
        return None

    async def _restore_option(self, category: str, warnings: list[str]) -> None:
        initial = self._initial_settings.get(category)
        option = self._config_option(category)
        values = _option_values(option)
        # У другой модели исходного уровня может не быть: тогда оставляем её собственный.
        if initial is not None and option is not None and (not values or str(initial) in values):
            await self._set_option(category, str(initial), warnings)

    async def _set_option(self, category: str, value: str, warnings: list[str]) -> None:
        option = self._config_option(category)
        if option is not None and option.get("currentValue") == value:
            return
        config_id = str(option.get("id") or category) if option is not None else category
        previous = option.get("currentValue") if option is not None else None
        if option is not None:
            self._initial_settings.setdefault(category, previous)
            # Пока ответа нет, фактическое значение неизвестно (ход могут отменить).
            option["currentValue"] = None
        try:
            result = await self.connection.request(
                "session/set_config_option",
                {"sessionId": self.session_id, "configId": config_id, "value": value},
                timeout=ACP_START_TIMEOUT_SEC,
            )
        except AcpRequestError as exc:
            if option is not None:
                option["currentValue"] = previous
            warnings.append(f"{config_id} {value} was rejected by agent: {exc}")
            return
        if not self._store_config_options(result) and option is not None:
            option["currentValue"] = value
        logger.info("acp setting applied key=%s %s=%s", self.key, config_id, value)

    def _store_config_options(self, result: dict) -> bool:
        options = result.get("configOptions") if isinstance(result, dict) else None
        if not isinstance(options, list):
            return False
        self.config_options = [item for item in options if isinstance(item, dict)]
        return True

    async def prompt(self, text: str, *, on_event: EventCallback, ask: Optional[AskCallback]) -> AcpTurnResult:
        turn = _Turn(on_event=on_event, ask=ask)
        self.turn = turn
        request = asyncio.ensure_future(self.connection.request(
            "session/prompt",
            {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]},
        ))
        try:
            # asyncio.wait не отменяет запрос вместе с задачей хода: ответ
            # агента дожидается _finish_abandoned_turn.
            await asyncio.wait({request})
            result = request.result()
        except asyncio.CancelledError:
            turn.cancelled = True
            self.abandoned = asyncio.ensure_future(_finish_abandoned_turn(self, request))
            raise
        except AcpError:
            if turn.cancelled:
                return AcpTurnResult(turn.text, "cancelled", self.session_id)
            raise
        finally:
            turn.cancel_asks()
            self.turn = None
            turn.done.set()
        stop_reason = str(result.get("stopReason") or "")
        body, error = split_executor_error(turn.text)
        if not error and stop_reason in {"max_tokens", "refusal"}:
            error = f"agent stopped the turn: {stop_reason}"
        return AcpTurnResult(body, stop_reason, self.session_id, error)

    async def cancel(self) -> None:
        turn = self.turn
        if turn is None:
            return
        turn.cancelled = True
        turn.cancel_asks()
        try:
            await self.connection.notify("session/cancel", {"sessionId": self.session_id})
        except AcpError as exc:
            logger.warning("acp session/cancel not delivered key=%s: %s", self.key, exc)
        try:
            await asyncio.wait_for(turn.done.wait(), ACP_CANCEL_GRACE_SEC)
        except asyncio.TimeoutError:
            logger.warning("acp turn did not stop after cancel, closing process key=%s", self.key)
            await _drop_runtime(self)

    async def close(self) -> None:
        self.cancel_idle_release()
        await self.connection.close()

    def kill(self) -> None:
        self.cancel_idle_release()
        self.connection.kill()

    def schedule_idle_release(self) -> None:
        self.cancel_idle_release()
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(
            ACP_IDLE_RELEASE_SEC, lambda: asyncio.ensure_future(_release_idle(self)),
        )

    def cancel_idle_release(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _on_notification(self, method: str, params: dict) -> None:
        turn = self.turn
        if method != "session/update" or turn is None or params.get("sessionId") != self.session_id:
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = _content_text(update.get("content"))
            turn.text += text
            turn.emit("assistant_text", text, {**update, "delta": True}, session_id=self.session_id)
        elif kind == "agent_thought_chunk":
            turn.emit("thinking", _content_text(update.get("content")), update, session_id=self.session_id)
        elif kind in {"tool_call", "tool_call_update"}:
            tool_id = str(update.get("toolCallId") or "")
            label = turn.tool_labels.get(tool_id) or _acp_tool_label(update)
            turn.tool_labels[tool_id] = label
            if kind == "tool_call":
                turn.emit("progress", label, update, session_id=self.session_id)
            status = update.get("status")
            if status in {"completed", "failed"} and tool_id not in turn.finished_tools:
                turn.finished_tools.add(tool_id)
                turn.emit(
                    "tool_event",
                    _tool_result_text(label, detail="", is_error=status == "failed"),
                    update,
                    session_id=self.session_id,
                )

    async def _on_request(self, method: str, params: dict) -> dict:
        if method == "session/request_permission":
            return _permission_outcome(params, cancelled=self.turn is None or self.turn.cancelled)
        if method == "elicitation/create":
            return await self._elicit(params)
        raise _MethodNotFound(method)

    async def _elicit(self, params: dict) -> dict:
        turn = self.turn
        if turn is None or turn.ask is None or turn.cancelled:
            return {"action": "cancel"}
        task = asyncio.current_task()
        if task is not None:
            turn.asks.add(task)
        try:
            content = await answer_elicitation_form(params, turn.ask)
        except asyncio.CancelledError:
            # Отмену шлёт cancel_asks при прерывании хода: агенту нужен ответ.
            return {"action": "cancel"}
        finally:
            if task is not None:
                turn.asks.discard(task)
        if content is None:
            return {"action": "cancel"}
        return {"action": "accept", "content": content}


_RUNTIMES: dict[str, AcpRuntime] = {}
_QUESTION_WAITERS: dict[str, asyncio.Future] = {}
_CANCEL_TASKS: set[asyncio.Task] = set()
# Ключи, чей ход ещё готовится (ожидание прежнего хода, запуск, load, настройки),
# и те из них, где за это время попросили «стоп».
_PREPARING: set[str] = set()
_CANCEL_PENDING: set[str] = set()


async def run_turn(
    *,
    key: str,
    cmd: list[str],
    cwd: str,
    env: dict[str, str],
    resume_token: str,
    prompt: str,
    on_event: EventCallback,
    ask: Optional[AskCallback],
    on_session: Optional[Callable[[str], None]] = None,
    model: str = "",
    effort: str = "",
) -> AcpTurnResult:
    """Выполнить один ход в постоянном процессе сессии `key`.

    `on_session` получает id диалога сразу после `session/new`/`session/load`,
    чтобы прерванный ход не терял диалог.
    """

    _PREPARING.add(key)
    _CANCEL_PENDING.discard(key)
    try:
        return await _run_turn(
            key=key, cmd=cmd, cwd=cwd, env=env, resume_token=resume_token, prompt=prompt,
            on_event=on_event, ask=ask, on_session=on_session, model=model, effort=effort,
        )
    finally:
        _PREPARING.discard(key)
        _CANCEL_PENDING.discard(key)


async def _run_turn(
    *,
    key: str,
    cmd: list[str],
    cwd: str,
    env: Optional[dict],
    resume_token: str,
    prompt: str,
    on_event: EventCallback,
    ask: Optional[AskCallback],
    on_session: Optional[Callable[[str], None]],
    model: str,
    effort: str,
) -> AcpTurnResult:
    runtime = _RUNTIMES.get(key)
    abandoned = runtime.abandoned if runtime is not None else None
    if abandoned is not None:
        try:
            # Повторная отмена нового хода не должна прерывать остановку прежнего.
            await asyncio.wait({abandoned})
        finally:
            if abandoned.done() and runtime.abandoned is abandoned:
                runtime.abandoned = None
    if runtime is not None and (not runtime.alive or runtime.cmd != list(cmd) or runtime.cwd != cwd):
        # Сменились команда/каталог или процесс умер: поднимаем новый.
        await _drop_runtime(runtime)
        runtime = None
    if runtime is None:
        runtime = AcpRuntime(key, cmd, cwd, env)
        _RUNTIMES[key] = runtime
        try:
            await runtime.start()
        except BaseException:
            await _drop_runtime(runtime)
            raise
    runtime.cancel_idle_release()
    try:
        await runtime.ensure_session(resume_token)
        if on_session is not None:
            on_session(runtime.session_id)
        warnings = await runtime.apply_settings(model, effort)
        # Между проверкой и отправкой session/prompt нет await: «стоп» не потеряется.
        _PREPARING.discard(key)
        if key in _CANCEL_PENDING:
            return AcpTurnResult("", "cancelled", runtime.session_id, warnings=warnings)
        result = await runtime.prompt(prompt, on_event=on_event, ask=ask)
        result.warnings = warnings
        return result
    except AcpError:
        # Процесс после сбоя не переиспользуем: следующий запрос поднимет новый.
        await _drop_runtime(runtime)
        raise
    finally:
        if _RUNTIMES.get(key) is runtime and runtime.alive:
            runtime.schedule_idle_release()


def request_cancel(key: str) -> None:
    """Запустить cancel_turn из синхронного кода, сохранив ссылку на задачу."""

    task = asyncio.get_running_loop().create_task(cancel_turn(key))
    _CANCEL_TASKS.add(task)
    task.add_done_callback(_CANCEL_TASKS.discard)


async def cancel_turn(key: str) -> None:
    """Прервать текущий ход: session/cancel, при зависании — закрыть процесс."""

    if key in _PREPARING:
        # session/prompt ещё не ушёл: ход не начнётся.
        _CANCEL_PENDING.add(key)
        return
    runtime = _RUNTIMES.get(key)
    if runtime is not None:
        await runtime.cancel()


def release(key: str) -> None:
    """Немедленно завершить процесс сессии (закрытие сессии или выключение бота)."""

    runtime = _RUNTIMES.pop(key, None)
    if runtime is not None:
        runtime.kill()


def has_runtime(key: str) -> bool:
    runtime = _RUNTIMES.get(key)
    return runtime is not None and runtime.alive


def expect_answer(question_id: str) -> asyncio.Future:
    future = asyncio.get_running_loop().create_future()
    _QUESTION_WAITERS[question_id] = future
    return future


def forget_answer(question_id: str) -> None:
    _QUESTION_WAITERS.pop(question_id, None)


def resolve_question(question_id: str, answer: str) -> bool:
    """Передать ответ пользователя на вопрос агента. False — вопрос не из ACP."""

    future = _QUESTION_WAITERS.pop(str(question_id or ""), None)
    if future is None or future.done():
        return False
    future.set_result(str(answer))
    return True


def split_executor_error(text: str) -> tuple[str, str]:
    match = _EXECUTOR_ERROR_TRAILING_RE.search(text)
    if match:
        return text[: match.start()], match.group(1)
    match = _EXECUTOR_ERROR_STANDALONE_RE.match(text)
    if match:
        return "", match.group(1)
    return text, ""


async def answer_elicitation_form(params: dict, ask: AskCallback) -> Optional[dict]:
    """Задать вопросы формы по одному. None — пользователь не ответил."""

    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return {}
    fallback_title = str(params.get("message") or "").strip()
    content: dict[str, Any] = {}
    for key, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        if key.endswith(_OTHER_SUFFIX) and key[: -len(_OTHER_SUFFIX)] in properties:
            continue
        other_key = f"{key}{_OTHER_SUFFIX}" if f"{key}{_OTHER_SUFFIX}" in properties else None
        multi = spec.get("type") == "array"
        choices = _choice_options(spec.get("items") if multi else spec)
        title = str(spec.get("title") or spec.get("description") or fallback_title or key)
        answer = await ask(AcpQuestion(
            question=title,
            options=tuple(label for _, label in choices),
            multi_select=multi,
            allow_custom=bool(other_key) or not choices,
        ))
        if answer is None:
            return None
        value_by_label = {label: value for value, label in choices}
        if multi:
            parts = [part.strip() for part in str(answer).split("\n") if part.strip()]
            picked = [value_by_label[part] for part in parts if part in value_by_label]
            rest = [part for part in parts if part not in value_by_label]
            if picked:
                content[key] = picked
            if rest and other_key:
                content[other_key] = "\n".join(rest)
            elif rest and not choices:
                content[key] = rest
        elif answer.strip() in value_by_label:
            content[key] = value_by_label[answer.strip()]
        elif other_key:
            content[other_key] = answer
        else:
            content[key] = answer
    return content


def _choice_options(spec: Any) -> list[tuple[Any, str]]:
    if not isinstance(spec, dict):
        return []
    for field_name in ("oneOf", "anyOf"):
        items = spec.get(field_name)
        if isinstance(items, list):
            return [
                (item.get("const"), str(item.get("title") or item.get("const")).strip())
                for item in items
                if isinstance(item, dict) and "const" in item
            ]
    values = spec.get("enum")
    if isinstance(values, list):
        return [(value, str(value).strip()) for value in values]
    return []


def _permission_outcome(params: dict, *, cancelled: bool) -> dict:
    options = [item for item in params.get("options") or [] if isinstance(item, dict)]
    if not cancelled:
        for prefix in ("allow_once", "allow"):
            for option in options:
                if str(option.get("kind") or "").startswith(prefix) and option.get("optionId") is not None:
                    return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


def _acp_tool_label(update: dict) -> str:
    name = str(update.get("name") or "").strip()
    title = str(update.get("title") or "").strip()
    label = _tool_label(name or title, update.get("rawInput"))
    # Аргументы agy (CommandLine, Path) общий хелпер не знает, а title уже
    # содержит готовую подпись вида «echo ok».
    if label == (name or title) and title and title != name:
        return f"{name}: {title}" if name else title
    return label


def _option_values(option: Optional[dict]) -> list[str]:
    if option is None:
        return []
    values: list[str] = []
    for item in option.get("options") or []:
        # В ACP варианты бывают сгруппированы: {"group": ..., "options": [...]}.
        nested = item.get("options") if isinstance(item, dict) else None
        for entry in nested if isinstance(nested, list) else [item]:
            if isinstance(entry, dict) and entry.get("value") is not None:
                values.append(str(entry["value"]))
    return values


def _content_text(content: Any) -> str:
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "")
    return ""


async def _drop_runtime(runtime: AcpRuntime) -> None:
    if _RUNTIMES.get(runtime.key) is runtime:
        _RUNTIMES.pop(runtime.key, None)
    await runtime.close()


async def _release_idle(runtime: AcpRuntime) -> None:
    if runtime.turn is not None or _RUNTIMES.get(runtime.key) is not runtime:
        return
    logger.info("acp process idle for %.0fs, closing key=%s", ACP_IDLE_RELEASE_SEC, runtime.key)
    await _drop_runtime(runtime)


async def _finish_abandoned_turn(runtime: AcpRuntime, request: asyncio.Future) -> None:
    """Задачу хода отменили: остановить ход агента, иначе закрыть процесс."""

    try:
        if not request.done():
            await runtime.connection.notify("session/cancel", {"sessionId": runtime.session_id})
        done, _ = await asyncio.wait({request}, timeout=ACP_CANCEL_GRACE_SEC)
        if not done:
            raise AcpError(f"no stop after session/cancel in {ACP_CANCEL_GRACE_SEC:.0f}s")
        request.result()
    except AcpError as exc:
        logger.warning("acp abandoned turn did not stop cleanly key=%s: %s", runtime.key, exc)
        await _drop_runtime(runtime)
        # После закрытия процесса запрос завершается ошибкой: забираем её здесь.
        await asyncio.gather(request, return_exceptions=True)
