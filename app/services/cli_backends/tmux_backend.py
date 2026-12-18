from __future__ import annotations

import asyncio
import base64
import binascii
import codecs
import hashlib
import json
import logging
import os
import re
import shlex
import stat
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional

from app.services.assistant_preview_service import assistant_preview_enabled
from app.services.logging_service import build_session_log_context
from app.services.session_tick_history_store import batch_session_ticks
from config import cli_workgroup
from session import session_runtime_uid
from utils.cli import resolve_env_value
from utils.text import is_time_only_text, strip_ansi

from .models import ExecutionBackendStatus, ExecutionResult
from .pane_signals import PaneSignalScanner
from .pane_title_status import PaneTitleStatus, classify_pane_title
from .transcript_reader import AGY_CONVERSATION_ID_PATTERN, CliTranscriptReader, TranscriptLocator
from .tmux_driver import TmuxDriver, TmuxDriverError, resolve_user_identity, write_prompt_temp
from .tmux_parser import TmuxDeltaReader, normalize_terminal_text


_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
# Перекрытие между соседними кусками pane.log при поиске resume-токена.
_RESUME_SCAN_TAIL_CHARS = 512
# Восстановление начинает читать pane.log со смещения запроса, а журнал к этому
# моменту вырастает на десятки мегабайт: разбор такого куска идёт секундами и
# держит GIL, то есть тормозит цикл событий даже из отдельного потока. Экран
# определяется последними строками, а текст ответа берётся из JSONL-транскрипта,
# поэтому догоняющее чтение ограничено хвостом.
_PANE_CATCHUP_TAIL_BYTES = 2_000_000
# Экран TUI перерисовывается целиком по многу раз в секунду, поэтому pane.log
# набирает десятки мегабайт за один ход. Прочитанный журнал обнуляется на этом
# пороге: дальше хвоста читатели всё равно не заглядывают.
_PANE_LOG_MAX_BYTES = 16_000_000
# Живым считаем pane, у которого только что рос экран или журнал CLI. Без этого
# окна перезапуск занимал бы наблюдением все tmux-сессии, включая те, где CLI
# просто ждёт ввода, а кнопка «в текущую tmux-сессию» уводила бы запрос мимо
# обычного запуска с отслеживанием ответа.
_OBSERVE_ACTIVITY_WINDOW_SEC = 30.0
_MONITOR_INACTIVITY_SEC = 3600.0
_AGY_TITLE_PREFIX = "cli-proxy-agy"
_AGY_TITLE_RE = re.compile(rf"{_AGY_TITLE_PREFIX} ({AGY_CONVERSATION_ID_PATTERN})")
_AGY_TITLE_COMMAND = shlex.join([
    "python3", "-c", "import json, sys; "
    f"print({_AGY_TITLE_PREFIX!r}, json.load(sys.stdin).get('conversation_id') or '')",
])
_AGY_RESUME_MISSING_RE = re.compile(rf'warning: conversation "({AGY_CONVERSATION_ID_PATTERN})" not found')
_AGY_TRUST_PROMPT = "Do you trust the contents of this project?"
_AGY_PANE_SUBAGENT_RE = re.compile(r"^\s*●\s*Agent\(([^)\r\n]+)\)")
_AGY_PANE_SUBAGENT_COUNT_RE = re.compile(r"\b(\d+)\s+subagent(?:\(s\)|s)?\b", re.IGNORECASE)
_RESUME_CONTROL_FLAGS_BY_CLI: dict[str, set[str]] = {
    "claude": {"--resume", "-r", "--continue", "-c"},
    "gemini": {"--resume", "-r"},
    "qwen": {"--resume", "-r", "--continue", "-c"},
    "grok": {"--resume", "-r", "--continue", "-c"},
    "kimi": {"--session", "-S", "--resume", "-r", "--continue", "-c"},
    "agy": {"--conversation", "--resume", "-r", "--continue", "-c"},
}
_SESSION_ID_CONTROL_FLAGS_BY_CLI: dict[str, set[str]] = {
    "claude": {"--session-id"},
    "qwen": {"--session-id"},
    "grok": {"--session-id"},
}
_RESUME_FLAGS_BY_CLI: dict[str, list[str]] = {
    "claude": ["--resume"],
    "gemini": ["--resume"],
    "qwen": ["--resume"],
    "grok": ["--resume"],
    "kimi": ["--resume"],
    "agy": ["--conversation"],
}
_SESSION_ID_FLAGS_BY_CLI: dict[str, list[str]] = {
    "claude": ["--session-id"],
    "qwen": ["--session-id"],
    "grok": ["--session-id"],
}
_READY_WAIT_CLI_NAMES = {"claude", "codex", "qwen", "grok", "kimi", "agy"}
_CODEX_HEADER_LOADING_RE = re.compile(r"\b(?:model|directory):\s+loading\b")
_CODEX_DUMB_TERM_PROMPT = (
    'warning: term is set to "dumb". codex\'s interactive tui may not work in this terminal. '
    "continue anyway? [y/n]:"
)
# Claude и Codex около 200 мс после открытия диалога доверия глотают нажатия.
_FOLDER_TRUST_INPUT_GRACE_SEC = 0.2
# CLI, у которых нет режима линейного вывода (аналога claude --ax-screen-reader),
# поэтому элементы TUI приходится вычищать на стороне моста.
_TUI_CHROME_CLI_NAMES = {"codex", "qwen", "gemini", "grok", "kimi"}
# Qwen Code пишет журнал чата в <base>/<project_key>/chats/<session_id>.jsonl.
QWEN_CHAT_BASE_DIR = Path("/root/.qwen/projects")
_RECOVERY_DEST_KEYS = (
    "kind",
    "chat_id",
    "user_id",
    "message_thread_id",
    "direct_messages_topic_id",
    "session_uid",
)

logger = logging.getLogger(__name__)

# Claude пишет это на экране, когда оболочки ещё работают после ответа.
_RUNNING_SHELLS_RE = re.compile(r"\d+\s+shells?\s+still\s+running", re.IGNORECASE)
# Поле после пункта Other: «Enter text for option 5 (Other), or Escape for the list:».
_OTHER_TEXT_PROMPT_RE = re.compile(
    r"enter text for option\s+\d+\s*\(\s*other\s*\)",
    re.IGNORECASE,
)
_OTHER_TEXT_WAIT_SEC = 3.0


def _read_pane_chunk(log_path: str, cursor: int, *, max_bytes: int = 0) -> tuple[bytes, int, bool]:
    """Читает байты pane.log, дописанные после cursor.

    max_bytes ограничивает размер одного чтения: отставание больше лимита
    догоняется хвостом файла, середина пропускается.

    Третий элемент — признак разрыва потока: файл усечён/пересоздан либо часть
    отставания пропущена. В обоих случаях накопленный экран относится к другому
    месту журнала.
    """

    if not os.path.exists(log_path):
        return b"", cursor, False
    size = os.path.getsize(log_path)
    truncated = size < cursor
    start = 0 if truncated else max(0, int(cursor))
    if size <= start:
        return b"", start, truncated
    limit = max(0, int(max_bytes))
    skipped = bool(limit) and size - start > limit
    if skipped:
        start = size - limit
    with open(log_path, "rb") as handle:
        handle.seek(start)
        data = handle.read()
    return data, start + len(data), truncated or skipped


@dataclass(frozen=True)
class _PaneAdvance:
    parsed: str
    raw_parsed: Optional[str]
    resume_token: Optional[str]
    # Текущий экран без истории прокрутки. Вопрос с кнопками ищется только здесь:
    # старое меню в scrollback уже не ждёт ответа.
    viewport: str = ""
    title_status: Optional[PaneTitleStatus] = None
    # Заголовок был в чанке, даже если classify_pane_title его не опознал:
    # title_status=None сам по себе не отличает "заголовка не было" от
    # "был, но не распознан" — а для сброса удержания хода важно именно это.
    title_seen: bool = False
    bell_seen: bool = False
    agy_statuses: tuple[str, ...] = ()


class _PaneStream:
    """Шаг чтения pane.log: новые байты, экран, resume-токен.

    Метод advance() целиком синхронный и рассчитан на asyncio.to_thread: чтение
    с диска и декодирование стоят не меньше самого разбора, а при восстановлении
    первым куском приходит вся история запроса.
    """

    def __init__(self, log_path: str, request_id: str, *, offset: int = 0) -> None:
        self._log_path = log_path
        self._request_id = request_id
        self._cursor = max(0, int(offset))
        self._restart()

    def _restart(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._reader = TmuxDeltaReader()
        self._resume_tail = ""
        self._signal_scanner = PaneSignalScanner()

    def truncate_read_log(self, max_bytes: int) -> bool:
        """Обнуляет pane.log, когда он дорос до предела и уже дочитан.

        Усечение идёт только по дочитанному файлу, поэтому поток не рвётся:
        накопленный экран и хвост для resume-токена остаются валидными, а
        `cat >>` из pipe-pane после усечения пишет с нулевого смещения.
        """

        try:
            size = os.path.getsize(self._log_path)
        except OSError:
            logger.debug("pane log size probe failed path=%s", self._log_path, exc_info=True)
            return False
        if size < max_bytes or self._cursor < size:
            return False
        try:
            os.truncate(self._log_path, 0)
        except OSError:
            logger.exception("tmux pane log truncate failed path=%s", self._log_path)
            return False
        self._cursor = 0
        logger.info(
            "tmux pane log truncated at %s bytes request_id=%s path=%s",
            size,
            self._request_id,
            self._log_path,
        )
        return True

    def advance(
        self,
        *,
        resume_regex: str = "",
        claude_screen_reader: bool = False,
        tui_chrome: bool = False,
        cli_name: str = "",
    ) -> _PaneAdvance:
        previous_cursor = self._cursor
        chunk_bytes, self._cursor, discontinuous = _read_pane_chunk(
            self._log_path,
            self._cursor,
            max_bytes=_PANE_CATCHUP_TAIL_BYTES,
        )
        if discontinuous:
            # pane.log пересоздан или прочитан с пропуском — накопленный экран
            # относится к другому месту потока.
            self._restart()
            skipped = self._cursor - len(chunk_bytes) - previous_cursor
            if skipped > 0:
                logger.info(
                    "tmux pane catch-up skipped %s bytes request_id=%s path=%s",
                    skipped,
                    self._request_id,
                    self._log_path,
                )
        resume_token = None
        title_status: Optional[PaneTitleStatus] = None
        title_seen = False
        bell_seen = False
        agy_statuses: tuple[str, ...] = ()
        chunk = self._decoder.decode(chunk_bytes)
        if chunk:
            # OSC-заголовок и BEL читаются из того же decoded-чанка, что и
            # resume-токен: сканер стейтфул и переживает границы вызовов advance().
            signals = self._signal_scanner.feed(chunk)
            bell_seen = signals.bell_count > 0
            if signals.title is not None:
                title_seen = True
                title_status = classify_pane_title(signals.title, cli_name=cli_name)
            # Хвост предыдущего куска нужен, чтобы токен, разрезанный границей
            # чтения, всё равно попал под регулярку.
            resume_token = _find_resume_token(self._resume_tail + chunk, resume_regex)
            if cli_name == "agy":
                title = _AGY_TITLE_RE.fullmatch(str(signals.title or "").strip())
                if title:
                    resume_token = title.group(1)
                agy_statuses = signals.agy_statuses
            self._resume_tail = (self._resume_tail + chunk)[-_RESUME_SCAN_TAIL_CHARS:]
            self._reader.feed(chunk)
        parsed = self._reader.parse(claude_screen_reader=claude_screen_reader, tui_chrome=tui_chrome)
        raw_parsed = None
        if claude_screen_reader:
            try:
                raw_parsed = self._reader.parse(claude_screen_reader=False)
            except Exception:
                logger.debug("raw pane parse for choice detection failed", exc_info=True)
        return _PaneAdvance(
            parsed=parsed,
            raw_parsed=raw_parsed,
            resume_token=resume_token,
            viewport=self._reader.viewport_text(),
            title_status=title_status,
            title_seen=title_seen,
            bell_seen=bell_seen,
            agy_statuses=agy_statuses,
        )


@dataclass(frozen=True)
class TmuxRecoveryRequest:
    request_id: str
    started_at: float
    offset: int
    prompt: str
    dest: dict[str, Any]
    transcript_locator: Optional[TranscriptLocator] = None
    # Чтение живого pane без своего запроса: конец хода относится к уже
    # доставленному ответу, поэтому завершать по нему наблюдение нельзя.
    observe: bool = False
    replay_end: int | None = None


def _session_uid(session: Any) -> str:
    scope = getattr(session, "scope", None) or getattr(session, "conversation_scope", None)
    token = str(getattr(scope, "session_uid", "") or "").strip()
    if token:
        session_id = str(getattr(session, "id", "") or "").strip()
        if token.startswith("chat:") and token.count(":") == 1 and session_id:
            return f"{token}:{session_id}"
        return token
    return str(getattr(session, "id", "") or "session").strip() or "session"


def _stable_session_identity(session: Any) -> str:
    session_id = str(getattr(session, "id", "") or "session").strip() or "session"
    scope = getattr(session, "scope", None) or getattr(session, "conversation_scope", None)
    chat_id = getattr(scope, "chat_id", None)
    if chat_id is not None:
        try:
            chat_token = str(int(chat_id))
        except Exception:
            chat_token = _safe_token(str(chat_id), max_len=24)
        return f"chat:{chat_token}:session:{session_id}"
    token = str(getattr(scope, "session_uid", "") or "").strip()
    if token:
        return f"{token}:session:{session_id}"
    return f"session:{session_id}"


def _safe_token(value: str, *, max_len: int = 42) -> str:
    token = _SAFE_TOKEN_RE.sub("-", str(value or "").strip()).strip("-._")
    return (token or "session")[:max_len]


def _active_cli(session: Any) -> str:
    return str(
        getattr(getattr(session, "cli", None), "active_cli", "")
        or getattr(getattr(session, "tool", None), "name", "")
        or "cli"
    ).strip()


def tmux_runtime_paths(session: Any) -> dict[str, str]:
    workdir = str(getattr(session, "workdir", "") or os.getcwd())
    active_cli = _active_cli(session)
    stable_identity = _stable_session_identity(session)
    identity = f"{stable_identity}|{active_cli}|{os.path.realpath(workdir)}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    safe_key = f"{_safe_token(stable_identity)}-{_safe_token(active_cli, max_len=16)}-{digest}"
    runtime_dir = os.path.join(workdir, ".cli-proxy", "runtime", "tmux", safe_key)
    session_name = f"cli-proxy-{_safe_token(active_cli, max_len=16)}-{digest}"
    return {
        "runtime_dir": runtime_dir,
        "state_path": os.path.join(runtime_dir, "state.json"),
        "pane_log": os.path.join(runtime_dir, "pane.log"),
        "last_request_path": os.path.join(runtime_dir, "last_request.json"),
        "session_name": session_name,
        "pane_target": f"{session_name}:0.0",
    }


def _driver_for_session(session: Any) -> TmuxDriver:
    user = str(getattr(getattr(session, "tool", None), "tmux_user", "") or "").strip() or None
    return TmuxDriver(user=user)


def build_tmux_attach_command(session: Any) -> str:
    session_name = tmux_runtime_paths(session)["session_name"]
    return shlex.join(_driver_for_session(session).command("attach-session", "-r", "-t", session_name))


def _get_resume_token(session: Any) -> Optional[str]:
    token = str(getattr(session, "resume_token", "") or "").strip()
    if token:
        return token
    tokens = getattr(getattr(session, "cli", None), "resume_tokens", None)
    if isinstance(tokens, dict):
        token = str(tokens.get(_active_cli(session)) or "").strip()
        if token:
            return token
    return None


def _set_resume_token(session: Any, token: Optional[str]) -> None:
    value = str(token or "").strip() or None
    try:
        setattr(session, "resume_token", value)
    except Exception:
        logger.exception("failed to set tmux resume token session_id=%s", getattr(session, "id", "?"))
    tokens = getattr(getattr(session, "cli", None), "resume_tokens", None)
    if isinstance(tokens, dict):
        tokens[_active_cli(session)] = value


def _is_claude_command(command: list[str]) -> bool:
    return bool(command) and os.path.basename(str(command[0])) == "claude"


def _command_cli_name(session: Any, command: list[str]) -> str:
    explicit = str(getattr(getattr(session, "tool", None), "name", "") or "").strip().lower()
    if explicit:
        return explicit
    if command:
        return os.path.basename(str(command[0])).lower()
    return _active_cli(session).lower()


def _has_flag(command: list[str], flags: set[str]) -> bool:
    return any(
        part in flags
        or any(str(part).startswith(f"{flag}=") for flag in flags)
        for part in command
    )


def _has_resume_control(command: list[str], cli_name: str) -> bool:
    if cli_name == "codex" and len(command) > 1 and str(command[1]) == "resume":
        return True
    return _has_flag(command, _RESUME_CONTROL_FLAGS_BY_CLI.get(cli_name, set()))


def _has_session_id_control(command: list[str], cli_name: str) -> bool:
    return _has_flag(command, _SESSION_ID_CONTROL_FLAGS_BY_CLI.get(cli_name, set()))


def _has_fresh_session_control(command: list[str], cli_name: str) -> bool:
    return _has_resume_control(command, cli_name) or _has_session_id_control(command, cli_name)


def _without_session_id_control(command: list[str], cli_name: str) -> list[str]:
    flags = _SESSION_ID_CONTROL_FLAGS_BY_CLI.get(cli_name, set())
    if not flags:
        return command
    result: list[str] = []
    skip_next = False
    for part in command:
        item = str(part)
        if skip_next:
            skip_next = False
            continue
        if item in flags:
            skip_next = True
            continue
        if any(item.startswith(f"{flag}=") for flag in flags):
            continue
        result.append(item)
    return result


def _replace_command_placeholder(command: list[str], placeholder: str, value: str) -> tuple[list[str], bool]:
    changed = False
    result: list[str] = []
    for part in command:
        item = str(part)
        if placeholder in item:
            item = item.replace(placeholder, value)
            changed = True
        result.append(item)
    return result, changed


def _command_with_resume(session: Any, command: list[str], token: str) -> list[str]:
    tool = getattr(session, "tool", None)
    cli_name = _command_cli_name(session, command)
    resume_command = [str(part) for part in (getattr(tool, "interactive_resume_cmd", None) or [])]
    if resume_command:
        resume_command, replaced = _replace_command_placeholder(resume_command, "{resume}", token)
        if replaced:
            return resume_command
        return resume_command + [token]

    command, replaced = _replace_command_placeholder(command, "{resume}", token)
    if replaced or _has_resume_control(command, cli_name):
        return command
    command = _without_session_id_control(command, cli_name)
    if cli_name == "codex" and command:
        return [command[0], "resume", *command[1:], token]
    flags = _RESUME_FLAGS_BY_CLI.get(cli_name)
    if flags:
        return command + [flags[0], token]
    raise TmuxDriverError(f"interactive resume command is not configured for CLI '{cli_name}'")


def _command_with_session_id(session: Any, command: list[str], token: str) -> tuple[list[str], bool]:
    cli_name = _command_cli_name(session, command)
    command, replaced = _replace_command_placeholder(command, "{session_id}", token)
    if replaced:
        return command, True
    if _has_fresh_session_control(command, cli_name):
        return command, False
    flags = _SESSION_ID_FLAGS_BY_CLI.get(cli_name)
    if flags:
        return command + [flags[0], token], True
    return command, False


def _state_resume_token(state: dict[str, Any]) -> Optional[str]:
    for key in ("resume_token", "claude_resume_token"):
        token = str(state.get(key) or "").strip()
        if token:
            return token
    return None


def _find_resume_token(output: str, regex: str) -> Optional[str]:
    """Ищет resume-токен в выводе CLI. Без побочных эффектов — зовётся из потока."""

    pattern = str(regex or "").strip()
    if not pattern:
        return None
    match = re.search(pattern, strip_ansi(output))
    return match.group(1) if match else None


def _session_resume_regex(session: Any) -> str:
    return str(getattr(getattr(session, "tool", None), "resume_regex", "") or "").strip()


def _agy_panel_status(raw: str) -> tuple[str, str]:
    fields = dict(field.split("=", 1) for field in raw.split(":") if "=" in field)
    if fields.get("app") != "antigravity":
        return "", ""
    return fields.get("state", ""), fields.get("msg", "")


def _last_agy_panel_state(log_path: str, *, max_bytes: int = 65536) -> str:
    """Последний известный статус OSC 7501 в хвосте pane.log."""
    if not log_path or not os.path.exists(log_path):
        return ""
    try:
        size = os.path.getsize(log_path)
        start = max(0, size - max_bytes)
        with open(log_path, "rb") as handle:
            if start:
                handle.seek(start)
            chunk = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    signals = PaneSignalScanner().feed(chunk)
    last_state = ""
    for raw in signals.agy_statuses:
        state_name, _ = _agy_panel_status(raw)
        if state_name:
            last_state = state_name
    return last_state


def _new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def _request_recovery_payload(request_context: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(request_context, dict):
        return {"delivery_state": "unmanaged"}
    raw_dest = request_context.get("dest")
    dest = {
        key: raw_dest.get(key)
        for key in _RECOVERY_DEST_KEYS
        if isinstance(raw_dest, dict) and key in raw_dest
    }
    return {
        "prompt": str(request_context.get("prompt") or ""),
        "dest": dest,
        "delivery_state": "pending",
    }


def _transcript_locator_from_payload(payload: dict[str, Any]) -> Optional[TranscriptLocator]:
    provider = str(payload.get("transcript_provider") or "").strip()
    path = str(payload.get("transcript_path") or "").strip()
    if not provider or not path:
        return None
    try:
        offset = max(0, int(payload.get("transcript_offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    return TranscriptLocator(
        provider=provider,
        path=path,
        start_offset=offset,
        session_id=str(payload.get("transcript_session_id") or "").strip(),
    )


def _prepare_interactive_command(session: Any, state: dict[str, Any], *, force_fresh: bool = False) -> list[str]:
    tool = getattr(session, "tool", None)
    command = [str(part) for part in (getattr(tool, "interactive_cmd", None) or [])]
    if not command:
        raise TmuxDriverError("interactive_cmd is required for tmux backend")
    state_stopped = str(state.get("state") or "").strip().lower() == "stopped"
    if not force_fresh and not state_stopped and not _get_resume_token(session):
        state_token = _state_resume_token(state)
        if state_token:
            _set_resume_token(session, state_token)

    resume_token = None if force_fresh else _get_resume_token(session)
    if resume_token:
        return _command_with_resume(session, command, resume_token)

    session_id = str(uuid.uuid4())
    command, token_assigned = _command_with_session_id(session, command, session_id)
    if token_assigned:
        _set_resume_token(session, session_id)
    return command


def _legacy_claude_resume_token(session: Any) -> Optional[str]:
    command = [str(part) for part in (getattr(getattr(session, "tool", None), "interactive_cmd", None) or [])]
    if not _is_claude_command(command):
        return None
    return _get_resume_token(session)


def _start_command(session: Any, state: Optional[dict[str, Any]] = None, *, force_fresh: bool = False) -> list[str]:
    command = _prepare_interactive_command(session, state or {}, force_fresh=force_fresh)
    env_cmd = ["env", "-u", "CLAUDECODE"]
    for key in sorted(os.environ):
        if key.startswith("CLAUDE_CODE_"):
            env_cmd.extend(["-u", key])
    tool = getattr(session, "tool", None)
    for key, raw_value in (getattr(tool, "env", None) or {}).items():
        value = resolve_env_value(raw_value)
        if value is not None:
            env_cmd.append(f"{key}={value}")
    cli_name = _command_cli_name(session, command)
    from app.services.cli_model_service import apply_cli_model_args
    from session import get_session_cli_effort, get_session_cli_model

    command = apply_cli_model_args(
        cli_name,
        command,
        model=get_session_cli_model(session, cli_name),
        effort=get_session_cli_effort(session, cli_name),
    )
    if cli_name == "agy":
        env_cmd.append("AGY_CLI_OSC7501=on")
        if _has_flag(command, {"--settings"}):
            raise TmuxDriverError("agy tmux uses --settings to read the conversation ID; edit agy's settings.json instead")
        settings = {"title": {"type": "command", "enabled": True, "command": _AGY_TITLE_COMMAND}}
        command.extend(["--settings", json.dumps(settings)])
    return env_cmd + command


def _chmod_or_ignore(path: Path, mode_bits: int) -> None:
    try:
        current = stat.S_IMODE(path.stat().st_mode)
        os.chmod(path, current | mode_bits)
    except OSError:
        pass


def _chown_chmod_for_user(path: Path, *, uid: int, gid: int, mode: int) -> None:
    try:
        os.chown(path, uid, gid)
        os.chmod(path, mode)
    except OSError as exc:
        raise TmuxDriverError(f"failed to prepare tmux path permissions for {path}: {exc}") from exc


def _ensure_shared_runtime_permissions(paths: dict[str, str], *, user: Optional[str]) -> None:
    identity = resolve_user_identity(user)
    if identity is None:
        return
    uid, gid = identity
    shared = cli_workgroup() is not None
    runtime_dir = Path(paths["runtime_dir"])
    _chmod_or_ignore(runtime_dir.parent.parent.parent, stat.S_IXGRP | stat.S_IXOTH)
    for current in (runtime_dir.parent.parent, runtime_dir.parent, runtime_dir):
        current.mkdir(parents=True, exist_ok=True)
        _chown_chmod_for_user(current, uid=uid, gid=gid, mode=0o2770 if shared else 0o700)
    pane_log = Path(paths["pane_log"])
    pane_log.touch(exist_ok=True)
    _chown_chmod_for_user(pane_log, uid=uid, gid=gid, mode=0o660 if shared else 0o600)


def _ensure_private_runtime_permissions(paths: dict[str, str]) -> None:
    runtime_dir = Path(paths["runtime_dir"])
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(runtime_dir, stat.S_IRWXU)
        fd = os.open(paths["pane_log"], os.O_CREAT | os.O_APPEND, stat.S_IRUSR | stat.S_IWUSR)
        try:
            os.close(fd)
        except OSError:
            pass
        os.chmod(paths["pane_log"], stat.S_IRUSR | stat.S_IWUSR)
    except OSError as exc:
        raise TmuxDriverError(f"failed to prepare private tmux runtime permissions: {exc}") from exc


class TmuxExecutionBackend:
    name = "tmux"

    def __init__(
        self,
        *,
        driver: Optional[TmuxDriver] = None,
        poll_interval_sec: float = 0.25,
        idle_fallback_sec: Optional[float] = None,
        startup_timeout_sec: float = 60.0,
        quiet_timeout_sec: float = 600.0,  # 10 мин: если журнал так и молчит, ход считаем зависшим
        answer_idle_sec: float = 30.0,  # ответ уже есть, агентов не осталось и журнал замер — отдаём, не дожидаясь 10 мин
    ):
        self.driver = driver
        self.poll_interval_sec = float(poll_interval_sec)
        self.idle_fallback_sec = idle_fallback_sec
        self.startup_timeout_sec = float(startup_timeout_sec)
        self.quiet_timeout_sec = float(quiet_timeout_sec)
        self.answer_idle_sec = float(answer_idle_sec)

    def _driver(self, session: Any) -> TmuxDriver:
        return self.driver or _driver_for_session(session)

    def paths(self, session: Any) -> dict[str, str]:
        return tmux_runtime_paths(session)

    @staticmethod
    def _pane_lock(session: Any) -> asyncio.Lock:
        lock = getattr(session, "_tmux_pane_lock", None)
        if isinstance(lock, asyncio.Lock):
            return lock
        lock = asyncio.Lock()
        setattr(session, "_tmux_pane_lock", lock)
        return lock

    @staticmethod
    def _has_active_runtime_state(session: Any, state: dict[str, Any]) -> bool:
        active_backend = str(getattr(session, "_active_execution_backend", "") or "").strip().lower()
        return bool(
            active_backend == "tmux"
            and str(state.get("state") or "").strip().lower() == "active"
            and str(state.get("active_request_id") or "").strip()
        )

    async def is_active(self, session: Any) -> bool:
        paths = self.paths(session)
        state = self._read_state(paths)
        if not self._has_active_runtime_state(session, state):
            return False
        return bool(await self._driver(session).has_session(paths["session_name"]))

    @classmethod
    def _pane_works_now(cls, paths: dict[str, str], payload: Optional[dict[str, Any]] = None) -> bool:
        """Признаки жизни pane за последние секунды.

        Экран (pane.log) и структурный журнал CLI (JSONL) растут независимо:
        на долгом инструменте экран может стоять, пока журнал пишется, и
        наоборот. Активным считаем pane, у которого обновился хотя бы один.
        """

        watched = [paths["pane_log"]]
        if payload is None:
            payload = cls._read_last_request(paths)
        transcript_path = str(payload.get("transcript_path") or "").strip()
        if transcript_path:
            watched.append(transcript_path)
        deadline = time.time() - _OBSERVE_ACTIVITY_WINDOW_SEC
        for path in watched:
            try:
                if os.stat(path).st_mtime >= deadline:
                    return True
            except OSError:
                continue
        return False

    def _last_real_activity_at(self, session: Any) -> float:
        paths = self.paths(session)
        payload = self._read_last_request(paths)
        state = self._read_state(paths)
        activity_at = max(float(payload.get("started_at") or 0), float(state.get("last_cli_activity_at") or 0))
        transcript_path = str(payload.get("transcript_path") or "")
        watched = [Path(transcript_path)] if transcript_path else []
        if transcript_path and payload.get("transcript_provider") == "claude":
            transcript = Path(transcript_path)
            watched.extend((transcript.parent / transcript.stem / "subagents").glob("*.jsonl"))
        elif transcript_path and payload.get("transcript_provider") == "kimi":
            agents_dir = Path(transcript_path).parent.parent
            if agents_dir.name == "agents":
                watched.extend(agents_dir.glob("*/wire.jsonl"))
        for path in watched:
            try:
                activity_at = max(activity_at, path.stat().st_mtime)
            except OSError:
                logger.debug("tmux activity probe failed path=%s", path, exc_info=True)
        return activity_at

    def has_recent_activity(self, session: Any) -> bool:
        return time.time() - self._last_real_activity_at(session) < _MONITOR_INACTIVITY_SEC

    def record_input_activity(self, session: Any) -> None:
        paths = self.paths(session)
        state = self._read_state(paths)
        state["last_cli_activity_at"] = time.time()
        if self._has_active_runtime_state(session, state):
            state["last_activity_at"] = state["last_cli_activity_at"]
        self._write_state(paths, state)

    async def can_accept_input(self, session: Any) -> bool:
        """Можно ли дописать текст в pane прямо сейчас.

        Кроме своего активного запроса это разрешено и когда CLI работает сам по
        себе: после доставки ответа бот запрос закрывает, но пользователю всё
        ещё нужно направлять живого агента.
        """

        if await self.is_active(session):
            return True
        paths = self.paths(session)
        if not self._pane_works_now(paths):
            return False
        return bool(await self._driver(session).has_session(paths["session_name"]))

    def is_tmux_live(self, session: Any) -> bool:
        """Return True if a tmux pane/session actually exists right now for this conversation.

        This is independent of the configured default_execution_backend.
        Used to make status reporting reflect reality.
        """
        try:
            paths = self.paths(session)
            state = self._read_state(paths)
            if not state:
                return False
            if str(state.get("backend", "")).strip().lower() != self.name:
                return False
            driver = self._driver(session)
            return bool(driver.has_session_sync(paths["session_name"]))
        except Exception:
            return False

    async def capture_screen(self, session: Any) -> Optional[str]:
        """Capture the current visible pane of an existing managed session."""
        paths = self.paths(session)
        if self._read_state(paths).get("backend") != self.name:
            return None
        return await self._capture_pane_text(session, paths)

    async def _deliver_prompt(
        self,
        session: Any,
        paths: dict[str, str],
        prompt: str,
        *,
        buffer_name: str,
        ready_wait_sec: float,
    ) -> None:
        """Вставить текст в pane и отправить его Enter'ом.

        Вставка и Enter неделимы: отмена задачи между ними (перечитывание tmux,
        остановка бота) оставила бы текст висеть в поле ввода CLI — запрос бы не
        ушёл, а бот ждал бы ответ на неотправленный промпт. Поэтому при отмене
        уже вставленный текст всё равно досылается.
        """

        driver = self._driver(session)
        prompt_path = write_prompt_temp(paths["runtime_dir"], prompt, owner_user=getattr(driver, "user", None))
        buffer_loaded = False
        buffer_pasted = False
        # Пустая вставка экран не меняет, ждать её отклика бессмысленно: без
        # этой отсечки ожидание всегда выбирало бы весь дедлайн. Обрезаются
        # только ASCII-пробелы: неразрывный пробел и подобные str.strip()
        # считает пустотой, но в панели они рисуются и экран меняют.
        ready_wait = self._uses_ready_wait(session) and bool(prompt.strip(" \t\r\n\v\f"))
        try:
            # Снимок панели тоже внутри try: между ним и paste_buffer возможна
            # отмена, и без finally временный файл промпта остался бы на диске.
            pane_before = await self._capture_pane_text(session, paths) if ready_wait else None
            if pane_before and _OTHER_TEXT_PROMPT_RE.search(pane_before):
                await self._type_other_text(session, paths, prompt)
                return
            await driver.load_buffer(prompt_path, buffer_name=buffer_name)
            buffer_loaded = True
            await driver.paste_buffer(paths["pane_target"], buffer_name=buffer_name, delete=True)
            buffer_pasted = True
            if ready_wait:
                await self._wait_for_paste_echo(session, paths, before=pane_before, max_wait_sec=ready_wait_sec)
            await driver.send_enter(paths["pane_target"])
        except asyncio.CancelledError:
            if buffer_pasted:
                try:
                    await driver.send_enter(paths["pane_target"])
                except Exception:
                    logger.exception(
                        "failed to submit pasted prompt on cancel session_id=%s",
                        getattr(session, "id", "?"),
                    )
            raise
        finally:
            if buffer_loaded and not buffer_pasted:
                try:
                    await driver.delete_buffer(buffer_name=buffer_name)
                except Exception:
                    logger.exception("failed to delete tmux buffer buffer=%s", buffer_name)
            try:
                os.remove(prompt_path)
            except OSError:
                logger.exception("failed to remove tmux prompt path=%s", prompt_path)

    async def send_input(self, session: Any, text: str) -> None:
        prompt = str(text or "")
        if not prompt.strip():
            raise TmuxDriverError("cannot send empty input to active tmux session")

        paths = self.paths(session)
        async with self._pane_lock(session):
            if not await self.can_accept_input(session):
                raise TmuxDriverError("active tmux session is unavailable")

            await self._deliver_prompt(
                session,
                paths,
                prompt,
                buffer_name=f"cli-proxy-steer-{_new_request_id()}",
                ready_wait_sec=3.0,
            )

            self.record_input_activity(session)

    async def send_choice(self, session: Any, choice: str, *, multi_question_id: str = "") -> None:
        """Send a TUI choice as key events, not as pasted text.

        Число — пункт меню. Буквы y/n — подтверждение ответов Claude.
        """
        value = str(choice or "").strip()
        if multi_question_id:
            if not re.fullmatch(r"[1-9](?:,[1-9])*", value):
                raise TmuxDriverError("invalid tmux multiple choice")
        elif re.fullmatch(r"[yn]", value, re.IGNORECASE):
            value = value.lower()
        elif not value.isdigit():
            raise TmuxDriverError("tmux choice must be a number or y/n")

        paths = self.paths(session)
        async with self._pane_lock(session):
            if not await self.can_accept_input(session):
                raise TmuxDriverError("active tmux session is unavailable")

            driver = self._driver(session)
            if multi_question_id:
                from sessions.session_run_service import SessionRunService

                pane = await self._capture_pane_text(session, paths) or ""
                footer = SessionRunService._tmux_multi_select_footer(pane)
                question, options = SessionRunService._parse_cli_choice_question(pane)
                current_id = SessionRunService._tmux_choice_question_id(str(session.id), question, options)
                is_agy = self._interactive_cli_name(session) == "agy"
                if (
                    not footer
                    or (not is_agy and not pane.rstrip().endswith(":"))
                    or current_id != multi_question_id
                ):
                    raise TmuxDriverError("tmux multiple-choice menu changed or already has input")
                if multi_question_id in getattr(session, "_answered_tmux_choice_ids", ()):
                    raise TmuxDriverError("tmux multiple-choice menu already answered")
                if is_agy:
                    # Antigravity переключает чекбоксы нажатием отдельных цифр и отправляет по Enter.
                    for digit in value.split(","):
                        await driver.send_keys(paths["pane_target"], digit)
                        await asyncio.sleep(0.05)
                    await driver.send_keys(paths["pane_target"], "Enter")
                else:
                    # Claude принимает цифры и запятые по одной клавише.
                    await driver.type_text(paths["pane_target"], value)
                    expected = "".join(footer.split()) + value
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        current = await self._capture_pane_text(session, paths)
                        if current and "".join(current.split()).endswith(expected):
                            break
                        await asyncio.sleep(min(self.poll_interval_sec, 0.25))
                    else:
                        raise TmuxDriverError("tmux multiple-choice input was not accepted")
                    await driver.send_enter(paths["pane_target"])
                SessionRunService.remember_answered_tmux_choice(session, multi_question_id)
            else:
                await driver.send_keys(paths["pane_target"], *value)
                await driver.send_enter(paths["pane_target"])

            self.record_input_activity(session)

    async def pane_is_other_text_prompt(self, session: Any) -> bool:
        paths = self.paths(session)
        pane = await self._capture_pane_text(session, paths)
        return bool(pane and _OTHER_TEXT_PROMPT_RE.search(pane))

    async def send_other_text(self, session: Any, text: str, choice_number: str = "") -> None:
        """Набрать текст в поле Other. Цифру пункта саму по себе не оставляем.

        Если поле уже открыто, набираем текст и Enter. Иначе сначала цифра,
        и только после появления поля — текст. Нет поля — в меню цифр не вставляем.
        """

        prompt = str(text or "").strip()
        if not prompt:
            raise TmuxDriverError("cannot send empty input to active tmux session")

        paths = self.paths(session)
        async with self._pane_lock(session):
            if not await self.can_accept_input(session):
                raise TmuxDriverError("active tmux session is unavailable")

            pane = await self._capture_pane_text(session, paths) or ""
            if not _OTHER_TEXT_PROMPT_RE.search(pane):
                number = str(choice_number or "").strip()
                if not number.isdigit():
                    raise TmuxDriverError("tmux other text field is not open")
                driver = self._driver(session)
                await driver.send_keys(paths["pane_target"], *number)
                await driver.send_enter(paths["pane_target"])
                if not await self._other_text_prompt_opened(session, paths):
                    raise TmuxDriverError("tmux other text field did not open")

            await self._type_other_text(session, paths, prompt)
            self.record_input_activity(session)

    async def _type_other_text(self, session: Any, paths: dict[str, str], prompt: str) -> None:
        driver = self._driver(session)
        typing = asyncio.create_task(driver.type_text(paths["pane_target"], prompt))
        try:
            await asyncio.shield(typing)
        except asyncio.CancelledError:
            # Завершить набор перед Enter, чтобы в поле не остался обрывок ответа.
            await typing
            await driver.send_enter(paths["pane_target"])
            raise
        await driver.send_enter(paths["pane_target"])
        deadline = time.time() + _OTHER_TEXT_WAIT_SEC
        while time.time() < deadline:
            pane = await self._capture_pane_text(session, paths)
            if pane and pane.strip() and not _OTHER_TEXT_PROMPT_RE.search(pane):
                return
            await asyncio.sleep(min(self.poll_interval_sec, 0.25))
        raise TmuxDriverError("tmux other text was not accepted")

    async def _other_text_prompt_opened(self, session: Any, paths: dict[str, str]) -> bool:
        deadline = time.time() + _OTHER_TEXT_WAIT_SEC
        while time.time() < deadline:
            pane = await self._capture_pane_text(session, paths)
            if pane and _OTHER_TEXT_PROMPT_RE.search(pane):
                return True
            await asyncio.sleep(min(self.poll_interval_sec, 0.25))
        return False

    async def _ensure_started(self, session: Any, paths: dict[str, str], *, force_fresh: bool = False) -> bool:
        driver = self._driver(session)
        Path(paths["runtime_dir"]).mkdir(parents=True, exist_ok=True)
        user = getattr(driver, "user", None)
        if user or cli_workgroup():
            _ensure_shared_runtime_permissions(paths, user=user)
        else:
            _ensure_private_runtime_permissions(paths)
        state = self._read_state(paths)
        has_session = await driver.has_session(paths["session_name"])
        created_session = False
        if not has_session:
            start_task = asyncio.create_task(
                driver.new_session(
                    paths["session_name"],
                    workdir=str(getattr(session, "workdir", "") or os.getcwd()),
                    command=_start_command(session, state, force_fresh=force_fresh),
                    # Канонический uid сессии бота, а не _session_uid: события пишет
                    # task_bearing_cli_hook_service через session_runtime_uid, и без
                    # совпадения фолбэков (у desktop-сессий это "s1" против
                    # "desktop:s1") native-хук нельзя связать с нашей сессией.
                    env={"CLI_PROXY_SESSION_UID": session_runtime_uid(session)},
                )
            )
            try:
                await asyncio.shield(start_task)
            except asyncio.CancelledError:
                # Отмена ожидания не останавливает команду tmux в потоке.
                # Дождаться её под блокировкой, прежде чем /interrupt закроет окно.
                try:
                    await start_task
                except Exception:
                    logger.exception("tmux startup failed during cancellation session_id=%s", getattr(session, "id", "?"))
                raise
            created_session = True
        await driver.pipe_pane(paths["pane_target"], paths["pane_log"])
        resume_token = _get_resume_token(session)
        cli_state = getattr(session, "cli", None)
        tmux_users = getattr(cli_state, "tmux_users", None)
        if isinstance(tmux_users, dict):
            tmux_users[_active_cli(session)] = str(getattr(driver, "user", "") or "").strip() or None
        self._write_state(
            paths,
            {
                "schema_version": 1,
                "backend": self.name,
                "session_name": paths["session_name"],
                "pane_target": paths["pane_target"],
                "session_runtime_uid": _session_uid(session),
                "active_cli": _active_cli(session),
                "workdir": str(getattr(session, "workdir", "") or ""),
                "tmux_user": str(getattr(driver, "user", "") or "").strip() or None,
                "resume_token": resume_token,
                "claude_resume_token": _legacy_claude_resume_token(session),
                "last_activity_at": time.time(),
                "state": "idle",
            },
        )
        return created_session

    @staticmethod
    def _interactive_cli_name(session: Any) -> str:
        command = [str(part) for part in (getattr(getattr(session, "tool", None), "interactive_cmd", None) or [])]
        return _command_cli_name(session, command)

    @classmethod
    def _uses_claude_code(cls, session: Any) -> bool:
        return cls._interactive_cli_name(session) == "claude"

    @classmethod
    def _uses_claude_screen_reader(cls, session: Any) -> bool:
        if not cls._uses_claude_code(session):
            return False
        tool = getattr(session, "tool", None)
        configured_commands = [
            *list(getattr(tool, "interactive_cmd", None) or []),
            *list(getattr(tool, "interactive_resume_cmd", None) or []),
        ]
        return "--ax-screen-reader" in configured_commands

    @classmethod
    def _uses_tui_chrome(cls, session: Any) -> bool:
        return cls._interactive_cli_name(session) in _TUI_CHROME_CLI_NAMES

    @classmethod
    def _uses_ready_wait(cls, session: Any) -> bool:
        return cls._interactive_cli_name(session) in _READY_WAIT_CLI_NAMES

    @staticmethod
    def _is_claude_folder_trust_prompt(pane: str) -> bool:
        """Живой экран «Yes, I trust this folder». Цитата выше по истории — не он.

        Папку мы уже выбрали запуском, поэтому этот вопрос подтверждаем сами.
        """

        text = normalize_terminal_text(pane)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return False
        # Поле ввода уже открыто: диалог выше — цитата, отвечать некому.
        if lines[-1].startswith("❯"):
            return False
        tail = "\n".join(lines[-12:]).lower()
        if "enter y/n" not in tail:
            return False
        return "trust this folder" in tail

    @staticmethod
    def _is_codex_folder_trust_prompt(pane: str) -> bool:
        """Живой экран Codex «Trust and continue». Цитата в ответе — не он.

        Папку мы уже выбрали запуском, поэтому этот вопрос подтверждаем сами.
        «Open restricted» сюда не входит: тот пункт доверие не включает.
        """

        text = normalize_terminal_text(pane)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return False
        # Поле ввода уже открыто: диалог выше — цитата, отвечать некому.
        # Строка «› 1. Trust and continue» — сам пункт меню, не поле ввода.
        last = lines[-1]
        if last.startswith(("›", "❯")) and "trust and continue" not in last.lower():
            return False
        tail = "".join("\n".join(lines[-18:]).lower().split())
        return "trustthisfolder?" in tail and "trustandcontinue" in tail

    @staticmethod
    def _has_agy_input_prompt(lines: list[str]) -> bool:
        return any(
            (line == ">" or line.startswith("> "))
            and lines[index - 1].startswith("──")
            and lines[index + 1].startswith("──")
            for index, line in enumerate(lines)
            if 0 < index < len(lines) - 1
        )

    @staticmethod
    def _is_agy_idle_screen(pane: Optional[str], *, subagent_count: int) -> bool:
        return (
            subagent_count == 0
            and pane is not None
            and "? for shortcuts" in pane
            and "esc to cancel" not in pane.lower()
        )

    @staticmethod
    def _parse_agy_pane_subagents(pane: str) -> tuple[int, tuple[str, ...]]:
        """Читает список и счётчик живых сабагентов из нижней панели Antigravity CLI."""

        def _extract_label(line: str) -> str:
            agent_match = _AGY_PANE_SUBAGENT_RE.match(line)
            if agent_match is None:
                return ""
            raw_label = agent_match.group(1).strip()
            if ": " in raw_label:
                raw_label = raw_label.split(": ", 1)[1].strip() or raw_label
            return raw_label

        text = normalize_terminal_text(pane)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return (0, ())
        prompt_index = -1
        for index in range(len(lines) - 2, 0, -1):
            is_prompt = lines[index] == ">" or lines[index].startswith("> ")
            if is_prompt and lines[index - 1].startswith("──") and lines[index + 1].startswith("──"):
                prompt_index = index
                break
        hidden_candidates: list[str] = []
        if prompt_index >= 0:
            footer = lines[prompt_index + 2:]
        else:
            # Когда agy временно скрывает поле ввода `>` (например, показывает
            # опрос «How's the CLI experience so far?»), счётчик в статус-баре
            # в самом низу экрана всё равно остаётся.
            footer = lines[-1:]
            tail = lines[-12:]
            sep_idx = next((i for i in range(len(tail) - 1, -1, -1) if tail[i].startswith("──")), -1)
            if sep_idx >= 0:
                footer = tail[sep_idx + 1:]
                prev_sep_idx = next((i for i in range(sep_idx - 1, -1, -1) if tail[i].startswith("──")), -1)
                if prev_sep_idx >= 0:
                    hidden_candidates = tail[prev_sep_idx + 1:sep_idx]
        labels: list[str] = []
        status_count = 0
        for line in footer:
            raw_label = _extract_label(line)
            if raw_label:
                labels.append(raw_label)
                continue
            count_match = _AGY_PANE_SUBAGENT_COUNT_RE.search(line)
            if count_match is not None:
                try:
                    status_count = max(status_count, int(count_match.group(1)))
                except ValueError:
                    pass
        if not labels and status_count > 0 and hidden_candidates:
            for line in hidden_candidates:
                raw_label = _extract_label(line)
                if raw_label:
                    labels.append(raw_label)
        count = max(status_count, len(labels))
        return (count, tuple(labels))

    @classmethod
    def _is_agy_folder_trust_prompt(cls, pane: str) -> bool:
        """Живой экран Antigravity CLI «Yes, I trust this folder». Цитата в ответе — не он.

        Папку мы уже выбрали запуском, поэтому подтверждаем только когда курсор на «Yes».
        """

        text = normalize_terminal_text(pane)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines or cls._has_agy_input_prompt(lines):
            return False
        tail = lines[-12:]
        return (
            _AGY_TRUST_PROMPT in tail
            and "↑/↓ Navigate · enter Confirm" in lines[-6:]
            and any(line.startswith(">") and "yes, i trust this folder" in line.lower() for line in tail)
        )

    @classmethod
    def _workspace_trust_confirm_keys(cls, session: Any, pane: str) -> Optional[tuple[str, ...]]:
        """Клавиши «да» для диалога доверия папке. None — это не тот диалог."""

        cli_name = cls._interactive_cli_name(session)
        if cli_name == "claude" and cls._is_claude_folder_trust_prompt(pane):
            # y выбирает «Yes, I trust this folder», Enter подтверждает.
            return ("y", "Enter")
        if cli_name == "codex" and cls._is_codex_folder_trust_prompt(pane):
            # 1 ставит курсор на «Trust and continue», Enter подтверждает.
            # Один Enter без 1 нажал бы «Quit», если курсор уже съехал вниз.
            return ("1", "Enter")
        if cli_name == "agy" and cls._is_agy_folder_trust_prompt(pane):
            # Курсор уже на «> Yes, I trust this folder», Enter подтверждает.
            return ("Enter",)
        return None

    @staticmethod
    def _is_interactive_ready(session: Any, pane: str, *, fresh_start: bool = False) -> bool:
        cli_name = TmuxExecutionBackend._interactive_cli_name(session)
        text = normalize_terminal_text(pane)
        lower = text.lower()
        compact = "".join(lower.split())
        if cli_name == "agy":
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if lines and _AGY_RESUME_MISSING_RE.fullmatch(lines[0]):
                raise TmuxDriverError(lines[0])
            if _AGY_TRUST_PROMPT in lines[-12:] and "↑/↓ Navigate · enter Confirm" in lines[-6:]:
                raise TmuxDriverError("agy workspace trust is required; open agy in this workdir and confirm the folder")
            return TmuxExecutionBackend._has_agy_input_prompt(lines)
        if "doyoutrust" in compact or "trustthisfolder?" in compact:
            # У Codex та же фраза бывает цитатой в ответе. Живой экран
            # подтверждается раньше, до этого вызова.
            quoted_codex = (
                cli_name == "codex"
                and "trustthisfolder?" in compact
                and not TmuxExecutionBackend._is_codex_folder_trust_prompt(pane)
            )
            if not quoted_codex:
                raise TmuxDriverError(
                    f"{cli_name} workspace trust prompt is blocking tmux backend; "
                    f"open {cli_name} once in this workdir and trust it"
                )
        if cli_name == "claude":
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            screen_reader_ready = bool(
                lines
                and lines[-1] == "$"
                and TmuxExecutionBackend._uses_claude_screen_reader(session)
            )
            return "❯" in text or screen_reader_ready
        if cli_name == "codex":
            # Признаки стартового экрана проверяются только у свежесозданной
            # панели: в живой панели те же фразы могут оказаться текстом ответа.
            if fresh_start:
                # Модалка обновления рисует свой «›» у пункта «1. Update now»,
                # и Enter в неё запустил бы `npm install -g` вместо отправки.
                if "update available" in lower and "press enter to continue" in lower:
                    raise TmuxDriverError(
                        "codex update prompt is blocking tmux backend; "
                        "add `-c check_for_update_on_startup=false` to interactive_cmd"
                    )
                # Первый кадр codex уже содержит composer с «›», но пока в шапке
                # «model: loading», Enter игнорируется и вставленный текст виснет.
                if _CODEX_HEADER_LOADING_RE.search(lower):
                    return False
            if "starting mcp servers" in lower:
                return False
            return "›" in text or "❯" in text
        if cli_name == "qwen":
            if "инициализация" in lower or "initializing" in lower:
                return False
            return "введите сообщение" in lower or "enter message" in lower or "❯" in text
        if cli_name == "grok":
            return "❯" in text or ("grok build" in lower and "ctrl+c" in lower)
        if cli_name == "kimi":
            # Статус-бар с индикатором контекста рисуется только на готовом экране ввода.
            return "context:" in lower
        return True

    async def _wait_for_interactive_ready(self, session: Any, paths: dict[str, str], *, fresh_start: bool) -> None:
        deadline = time.time() + max(0.1, self.startup_timeout_sec)
        last_pane = ""
        dumb_term_confirmed = False
        trust_confirmed = False
        while time.time() < deadline:
            # Сбойный захват (None) - не свидетельство готовности: для CLI без
            # своей ветки в _is_interactive_ready пустой экран прошёл бы через
            # общий "return True" и запустил бы отправку в неготовую панель.
            pane = await self._capture_pane_text(session, paths)
            if pane is not None:
                last_pane = pane
                # Поле Other не содержит ❯. Текст нового сообщения — как раз для него.
                if _OTHER_TEXT_PROMPT_RE.search(pane):
                    return
                normalized = " ".join(normalize_terminal_text(pane).lower().split())
                if (
                    not dumb_term_confirmed
                    and self._interactive_cli_name(session) == "codex"
                    and normalized == _CODEX_DUMB_TERM_PROMPT
                ):
                    await self._driver(session).send_keys(paths["pane_target"], "y", "Enter")
                    dumb_term_confirmed = True
                    continue
                trust_keys = self._workspace_trust_confirm_keys(session, pane)
                if trust_keys:
                    if not trust_confirmed:
                        trust_confirmed = True
                        logger.info(
                            "confirming workspace trust prompt cli=%s pane=%s",
                            self._interactive_cli_name(session),
                            paths["pane_target"],
                        )
                        await asyncio.sleep(_FOLDER_TRUST_INPUT_GRACE_SEC)
                        await self._driver(session).send_keys(paths["pane_target"], *trust_keys)
                    await asyncio.sleep(min(self.poll_interval_sec, 0.25))
                    continue
                if self._is_interactive_ready(session, pane, fresh_start=fresh_start):
                    return
            await asyncio.sleep(min(self.poll_interval_sec, 0.25))
        snippet = (last_pane or "").strip()[-300:]
        raise TmuxDriverError(
            f"{self._interactive_cli_name(session)} interactive prompt did not become ready; last pane: {snippet!r}"
        )

    async def _capture_pane_text(self, session: Any, paths: dict[str, str]) -> Optional[str]:
        # None (а не "") — чтобы сбой захвата нельзя было спутать с пустой
        # панелью: иначе ожидание отклика приняло бы ошибку tmux за изменение
        # экрана и отправило Enter до того, как CLI увидел вставку.
        try:
            return await self._driver(session).capture_pane(paths["pane_target"])
        except Exception:
            logger.debug("pane capture failed pane=%s", paths["pane_target"], exc_info=True)
            return None

    async def _wait_for_paste_echo(
        self,
        session: Any,
        paths: dict[str, str],
        *,
        before: Optional[str],
        max_wait_sec: float = 10.0,
    ) -> None:
        """Дождаться, пока панель отреагирует на вставку.

        Признак — изменение экрана, а не сам вставленный текст: длинную вставку
        CLI сворачивает в плейсхолдер вида "[Pasted Content 2927 chars]", и поиск
        текста не совпал бы ни разу за весь дедлайн. Неудачные захваты (None)
        пропускаются: сравнивать можно только два реально прочитанных экрана.
        """

        deadline = time.time() + min(max(0.5, self.startup_timeout_sec), max_wait_sec)
        baseline = before
        while time.time() < deadline:
            current = await self._capture_pane_text(session, paths)
            if current is not None:
                if baseline is None:
                    baseline = current
                elif current != baseline:
                    await asyncio.sleep(min(max(self.poll_interval_sec, 0.1), 0.5))
                    return
            await asyncio.sleep(min(self.poll_interval_sec, 0.25))

    @staticmethod
    def _read_state(paths: dict[str, str]) -> dict[str, Any]:
        try:
            with open(paths["state_path"], "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _write_runtime_json(path: str, payload: dict[str, Any]) -> None:
        directory = Path(path).parent
        directory.mkdir(parents=True, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            if stat.S_IMODE(directory.stat().st_mode) == 0o2770:
                os.fchmod(handle.fileno(), 0o660)
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)

    @staticmethod
    def _write_state(paths: dict[str, str], payload: dict[str, Any]) -> None:
        TmuxExecutionBackend._write_runtime_json(paths["state_path"], payload)

    @staticmethod
    def _write_last_request(paths: dict[str, str], payload: dict[str, Any]) -> None:
        TmuxExecutionBackend._write_runtime_json(paths["last_request_path"], payload)

    @staticmethod
    def _read_last_request(paths: dict[str, str]) -> dict[str, Any]:
        try:
            with open(paths["last_request_path"], "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception:
            logger.exception("failed to read tmux last request path=%s", paths["last_request_path"])
            return {}

    @classmethod
    def _remember_retry_prompt(cls, paths: dict[str, str], request_id: str, prompt: str) -> None:
        """Запоминает текст, который кнопка «Повторить» отправит ещё раз.

        Пишется в тот же last_request.json, что и сам запрос: после перезапуска
        бота кнопке есть откуда взять фразу, даже если память процесса пустая.
        """

        text = str(prompt or "").strip()
        if not text:
            return
        payload = cls._read_last_request(paths)
        if str(payload.get("request_id") or "").strip() != str(request_id or "").strip():
            return
        payload["retry_prompt"] = text
        cls._write_last_request(paths, payload)

    @classmethod
    def mark_request_delivered(cls, session: Any, request_id: str) -> bool:
        paths = tmux_runtime_paths(session)
        payload = cls._read_last_request(paths)
        if str(payload.get("request_id") or "").strip() != str(request_id or "").strip():
            return False
        payload.update({"delivery_state": "delivered", "delivered_at": time.time()})
        cls._write_last_request(paths, payload)
        return True

    @classmethod
    def _persist_transcript_locator(
        cls,
        paths: dict[str, str],
        request_id: str,
        locator: TranscriptLocator,
    ) -> bool:
        payload = cls._read_last_request(paths)
        if str(payload.get("request_id") or "").strip() != str(request_id or "").strip():
            return False
        payload.update(
            {
                "transcript_provider": locator.provider,
                "transcript_path": locator.path,
                "transcript_offset": locator.start_offset,
                "transcript_session_id": locator.session_id,
            }
        )
        cls._write_last_request(paths, payload)
        return True

    @staticmethod
    def _build_transcript_reader(
        session: Any,
        request: TmuxRecoveryRequest,
    ) -> Optional[CliTranscriptReader]:
        tool = getattr(session, "tool", None)
        return CliTranscriptReader(
            cli_name=_active_cli(session),
            workdir=str(getattr(session, "workdir", "") or ""),
            started_at=request.started_at,
            username=str(getattr(tool, "tmux_user", "") or ""),
            session_id=_get_resume_token(session) or "",
            locator=request.transcript_locator,
        )

    @staticmethod
    def _find_qwen_transcript_path(session: Any) -> Optional[str]:
        """Discover qwen session jsonl for the workdir."""
        try:
            workdir = str(getattr(session, "workdir", "") or "")
            if not workdir:
                return None
            raw = os.path.realpath(workdir).rstrip(os.sep) or workdir
            slash_key = raw.replace(os.sep, "-")
            compact_key = re.sub(r"[^A-Za-z0-9]+", "-", raw)
            if raw.startswith(os.sep) and not compact_key.startswith("-"):
                compact_key = "-" + compact_key
            compact_key = compact_key.rstrip("-")
            for project_key in (slash_key, compact_key):
                chat_dir = QWEN_CHAT_BASE_DIR / project_key / "chats"
                if chat_dir.exists():
                    jsonl_files = sorted(
                        chat_dir.glob("*.jsonl"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if jsonl_files:
                        return str(jsonl_files[0])
            return None
        except Exception:
            return None

    async def get_recovery_request(self, session: Any) -> Optional[TmuxRecoveryRequest]:
        paths = self.paths(session)
        state = self._read_state(paths)
        if not state:
            return None
        state_name = str(state.get("state") or "").strip().lower()
        active_request_id = str(state.get("active_request_id") or "").strip()
        payload = self._read_last_request(paths)
        payload_request_id = str(payload.get("request_id") or "").strip()
        driver = self._driver(session)
        if not await driver.has_session(paths["session_name"]):
            if state_name in {"active", "idle", "running"}:
                missing_state = "failed" if state_name == "active" else "stopped"
                state.update({"state": missing_state, "active_request_id": None, "last_activity_at": time.time()})
                self._write_state(paths, state)
            return None
        request_id = active_request_id if state_name == "active" and active_request_id else payload_request_id
        if not request_id:
            return None
        delivery_state = str(payload.get("delivery_state") or "").strip().lower()
        if delivery_state in {"delivered", "unmanaged"}:
            return None

        metadata_matches = not payload_request_id or payload_request_id == request_id
        try:
            started_at = float(payload.get("started_at") or state.get("last_activity_at") or time.time())
        except (TypeError, ValueError):
            started_at = time.time()
        try:
            offset = int(payload.get("offset") or 0) if metadata_matches else 0
        except (TypeError, ValueError):
            offset = 0
        prompt = str(payload.get("prompt") or "") if metadata_matches else ""
        raw_dest = payload.get("dest") if metadata_matches else None
        dest = dict(raw_dest) if isinstance(raw_dest, dict) else {}
        recovery = TmuxRecoveryRequest(
            request_id=request_id,
            started_at=started_at,
            offset=max(0, offset),
            prompt=prompt,
            dest=dest,
            transcript_locator=_transcript_locator_from_payload(payload) if metadata_matches else None,
        )
        if state_name == "active":
            return recovery
        if delivery_state != "pending":
            return None
        if _active_cli(session) == "agy":
            # Завершение agy отмечает в панели. Сам журнал содержит только шаги.
            stream = _PaneStream(paths["pane_log"], request_id, offset=recovery.offset)
            update = await asyncio.to_thread(stream.advance, cli_name="agy")
            previous_status = ""
            for raw in update.agy_statuses:
                panel_status, _ = _agy_panel_status(raw)
                if panel_status in {"done", "error"} or (panel_status == "idle" and previous_status == "working"):
                    return recovery
                if panel_status:
                    previous_status = panel_status
            return None
        try:
            transcript_reader = self._build_transcript_reader(session, recovery)
            transcript = await asyncio.to_thread(transcript_reader.poll) if transcript_reader is not None else None
        except Exception:
            logger.exception(
                "structured transcript recovery check failed session_id=%s request_id=%s",
                getattr(session, "id", "?"),
                recovery.request_id,
            )
            return None
        return recovery if transcript is not None and transcript.complete else None

    async def wait_for_output(self, session: Any) -> Optional[TmuxRecoveryRequest]:
        """Дождаться нового вывода живой панели, сохранив позицию до изменения."""
        if not self.has_recent_activity(session):
            logger.info("tmux watch skipped after one hour without activity session_id=%s", getattr(session, "id", "?"))
            return None
        request = await self.build_observe_request(session)
        if request is None:
            return None
        paths = self.paths(session)
        state = self._read_state(paths)
        if state.get("observed_request_id") == request.request_id:
            request = replace(
                request, offset=int(state.get("observed_pane_offset", request.offset)),
                started_at=float(state.get("observed_at", request.started_at)),
            )
            if request.transcript_locator and state.get("observed_transcript_path") == request.transcript_locator.path:
                request = replace(request, transcript_locator=replace(
                    request.transcript_locator,
                    start_offset=int(state.get("observed_transcript_offset", request.transcript_locator.start_offset)),
                ))
        locator = request.transcript_locator
        transcript_mtime = os.path.getmtime(locator.path) if locator and os.path.exists(locator.path) else None
        if state.get("observed_request_id") == request.request_id and locator and state.get("observed_transcript_path") == locator.path:
            transcript_mtime = state.get("observed_transcript_mtime", transcript_mtime)
        watch_reader = None
        pane_before = await self._capture_pane_text(session, paths)
        while True:
            await asyncio.sleep(1.0)
            if not await self._driver(session).has_session(paths["session_name"]):
                return None
            # Новый запрос уже имеет собственное чтение вывода.
            if getattr(session, "busy", False):
                return None
            if not self.has_recent_activity(session):
                logger.info("tmux watch stopped after one hour without activity session_id=%s", getattr(session, "id", "?"))
                return None
            pane = await self._capture_pane_text(session, paths)
            transcript_changed = bool(
                locator and os.path.exists(locator.path) and (
                    os.path.getsize(locator.path) != (watch_reader.cursor if watch_reader else locator.start_offset)
                    or (locator.provider == "gemini" and os.path.getmtime(locator.path) != transcript_mtime)
                )
            )
            if transcript_changed and locator.provider in {"claude", "agy"}:
                # Claude и Antigravity дописывают служебные записи (away_summary,
                # SYSTEM_MESSAGE, GENERIC) после завершения хода. Они не должны
                # занимать сессию и вешать превью на стоящий процесс.
                if watch_reader is None:
                    watch_reader = await asyncio.to_thread(self._build_transcript_reader, session, request)
                if watch_reader is not None and watch_reader.locator is not None:
                    await asyncio.to_thread(watch_reader.poll)
                    transcript_changed = (
                        watch_reader.has_claude_turn_activity
                        if locator.provider == "claude"
                        else watch_reader.has_agy_turn_activity
                    )
            if transcript_changed:
                logger.info("tmux watch woke on transcript session_id=%s request_id=%s", getattr(session, "id", "?"), request.request_id)
                return request
            if pane and pane_before is not None and pane != pane_before:
                from sessions.session_run_service import SessionRunService

                if SessionRunService._is_cli_choice_question(pane) or _OTHER_TEXT_PROMPT_RE.search(pane):
                    current_other = _OTHER_TEXT_PROMPT_RE.search(pane)
                    previous_other = _OTHER_TEXT_PROMPT_RE.search(pane_before)
                    if current_other and previous_other and current_other.group() == previous_other.group():
                        continue
                    current_question, current_options = SessionRunService._parse_cli_choice_question(pane)
                    previous_question, previous_options = SessionRunService._parse_cli_choice_question(pane_before)
                    # Неполный список вариантов при redraw — всё ещё прежний вопрос.
                    if previous_options and " ".join(current_question.split()) == " ".join(previous_question.split()):
                        continue
                    logger.info("tmux watch woke on choice session_id=%s request_id=%s", getattr(session, "id", "?"), request.request_id)
                    state = self._read_state(paths)
                    state["last_cli_activity_at"] = time.time()
                    self._write_state(paths, state)
                    return request
            if pane_before is None and pane:
                pane_before = pane

    async def build_reread_request(self, session: Any) -> Optional[TmuxRecoveryRequest]:
        """Перечитать сохранённый ответ, затем следить за продолжением."""
        request = await self.build_observe_request(session)
        if request is None:
            return None
        paths = self.paths(session)
        if self._interactive_cli_name(session) not in {"claude", "codex"}:
            return request
        payload = self._read_last_request(paths)
        return replace(
            request,
            started_at=float(payload.get("started_at") or request.started_at),
            transcript_locator=_transcript_locator_from_payload(payload),
            replay_end=request.transcript_locator.start_offset if request.transcript_locator else None,
        )

    async def build_observe_request(
        self,
        session: Any,
        *,
        require_recent_activity: bool = False,
    ) -> Optional[TmuxRecoveryRequest]:
        """Запрос на чтение живого pane, когда своего запроса у бота уже нет.

        После доставки ответа запрос помечается delivered, и get_recovery_request
        перестаёт его отдавать — а CLI в pane продолжает работать. Чтение
        начинается с текущего конца pane.log и журнала, поэтому уже отданный
        текст не дублируется.

        require_recent_activity включает проверку, что pane работал только что:
        она нужна автоподхвату на старте, где кандидатами идут все сессии сразу.
        По прямой команде пользователя проверка не нужна.
        """

        paths = self.paths(session)
        if not await self._driver(session).has_session(paths["session_name"]):
            return None
        payload = self._read_last_request(paths)
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            # Через бота в этом pane запросов не было: ни адресата, ни журнала.
            return None
        if require_recent_activity:
            if not self._pane_works_now(paths, payload):
                return None
            if self._interactive_cli_name(session) == "agy":
                last_state = await asyncio.to_thread(_last_agy_panel_state, paths["pane_log"])
                live_pane = await self._capture_pane_text(session, paths) or ""
                subagent_count, _ = self._parse_agy_pane_subagents(live_pane)
                if subagent_count == 0 and (
                    last_state in {"done", "idle", "error"}
                    or self._is_agy_idle_screen(live_pane, subagent_count=subagent_count)
                ):
                    return None
            logger.info(
                "tmux observe: live pane picked up session_id=%s request_id=%s",
                getattr(session, "id", "?"),
                request_id,
            )
        log_path = paths["pane_log"]
        offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        locator = _transcript_locator_from_payload(payload)
        if locator is not None and os.path.exists(locator.path):
            locator = replace(locator, start_offset=os.path.getsize(locator.path))
        raw_dest = payload.get("dest")
        return TmuxRecoveryRequest(
            request_id=request_id,
            started_at=time.time(),
            offset=offset,
            prompt=str(payload.get("prompt") or ""),
            dest=dict(raw_dest) if isinstance(raw_dest, dict) else {},
            transcript_locator=locator,
            observe=True,
        )

    async def _handle_request_cancellation(self, session: Any, paths: dict[str, str]) -> None:
        if bool(getattr(session, "_preserve_tmux_on_shutdown", False)):
            logger.info(
                "tmux request monitor detached for shutdown session_id=%s request_id=%s",
                getattr(session, "id", "?"),
                self._read_state(paths).get("active_request_id"),
            )
            return
        sent = False
        try:
            sent = bool(await self._driver(session).send_ctrl_c(paths["pane_target"]))
        except Exception:
            logger.exception("failed to interrupt cancelled tmux request session_id=%s", getattr(session, "id", "?"))
        state = self._read_state(paths)
        if state.get("state") == "stopped":
            return
        state.update(
            {
                "state": "idle" if sent else "failed",
                "active_request_id": None,
                "last_activity_at": time.time(),
            }
        )
        self._write_state(paths, state)

    async def _monitor_request(
        self,
        session: Any,
        paths: dict[str, str],
        request: TmuxRecoveryRequest,
    ) -> ExecutionResult:
        # Пока монитор читает панель, запрос активен независимо от того, свой он
        # или подхваченный: без этой отметки наблюдение (recover/observe) выглядит
        # как простой, и дописать текст в живую панель нельзя.
        monitor_state = self._read_state(paths)
        monitor_state.update(
            {
                "state": "active",
                "active_request_id": request.request_id,
                "last_activity_at": time.time(),
            }
        )
        self._write_state(paths, monitor_state)
        log_context = build_session_log_context(session=session, chat_id=(request.dest or {}).get("chat_id"))
        logger.info(
            "tmux request monitoring started request_id=%s cli=%s pane=%s observe=%s",
            request.request_id, _active_cli(session), paths["pane_target"], request.observe, extra=log_context,
        )

        idle_probe_interval = self.idle_fallback_sec
        if idle_probe_interval is None:
            idle_probe_interval = max(1.0, float(getattr(session, "idle_timeout_sec", 100) or 100))
        quiet_timeout = self.quiet_timeout_sec
        answer_idle = max(0.0, self.answer_idle_sec)
        # Висящий вопрос удерживает ход только тогда, когда пользователь его
        # видит: кнопки шлёт assistant preview в Telegram. Без превью или в
        # другом канале отвечать некому, и ход должен закрыться по таймауту.
        choice_holds_turn = (
            assistant_preview_enabled(getattr(session, "config", None))
            and str((request.dest or {}).get("kind") or "telegram").strip().lower() == "telegram"
        )
        driver = self._driver(session)
        log_path = paths["pane_log"]
        last_size = request.offset
        last_change = time.time()
        last_idle_probe_at = last_change
        last_real_activity = self._last_real_activity_at(session) or request.started_at
        from sessions.session_run_service import (
            SessionRunService as _SRS,
            _is_claude_selected_answer_review,
        )

        initial_pane = await self._capture_pane_text(session, paths) or ""
        question, options = _SRS._parse_cli_choice_question(initial_pane)
        last_question = " ".join(question.split()) if options else ""
        pane_stream = _PaneStream(log_path, request.request_id, offset=request.offset)
        pane_latest_text = ""
        # Диагностика: последний статус из OSC-заголовка панели и число
        # опросов, где встретился настоящий BEL-звонок. На завершение хода не
        # влияют — авторитетен только транскрипт CLI (см. правило ниже).
        latest_title_status: Optional[PaneTitleStatus] = None
        total_bell_count = 0
        transcript_latest_text = ""
        transcript_thinking_text = ""
        latest_text = ""
        # Одноразовый снимок экрана для превью; после подхвата он читается заново.
        session._tmux_choice_text = ""
        session.last_assistant_text_value = ""
        session._tmux_assistant_preview_text = ""
        session._assistant_preview_subagents = (0, ())
        last_status_assistant = ""
        update_activity = getattr(session, "_update_activity", None)

        def remember_assistant(text: str) -> None:
            nonlocal last_status_assistant
            last_status_assistant = text
            session.last_assistant_text_value = text
            session.last_assistant_text_ts = time.time()
            session.last_output_ts = session.last_assistant_text_ts

        def report_activity(kind: str, text: str) -> None:
            is_assistant = kind == "assistant_text"
            if is_assistant and (text == last_status_assistant or is_time_only_text(text)):
                return
            if callable(update_activity):
                try:
                    update_activity(
                        text, tick_kind=kind, allow_short=True,
                        replace_last=is_assistant and bool(last_status_assistant) and text.startswith(last_status_assistant),
                    )
                except Exception:
                    logger.exception("tmux status update failed request_id=%s kind=%s", request.request_id, kind)
            if is_assistant:
                remember_assistant(text)
        # Один ответ на один показ. Пока экран не сменился, клавиши второй раз не шлём.
        folder_trust_sent = False
        answer_review_sent: Optional[bool] = None
        complete = False
        completion_source = ""
        # Ошибка, которой Codex закрыл ход. Пустая, пока в журнале её нет.
        terminal_error = ""
        retry_prompt = ""
        agy = self._interactive_cli_name(session) == "agy"
        agy_state = ""
        agy_error = ""
        agy_terminal_at = 0.0
        transcript_authoritative = False
        transcript_reader = None
        persisted_locator = request.transcript_locator
        last_transcript_size = 0
        replay_end = request.replay_end
        transcript_path = None

        # Multi-transcript liveness tracking (main + Claude subagents).
        # Subagent JSONLs are written to <session>/subagents/*.jsonl and must
        # count for quiet_timeout to avoid dropping long-running planner tasks.
        watched_transcript_paths: list[str] = []
        last_transcript_sizes: dict[str, int] = {}
        # Рост журнала агента, не основного хода. Пока он свежий, конец родителя
        # не снимает превью.
        last_agent_change = 0.0
        last_transcript_change = 0.0
        # В наблюдении первая же запись «ход закончен» может относиться к уже
        # отданному ходу. Принимаем только ту, что появилась после открытого опроса.
        last_read_at = request.started_at
        last_transcript_mtime = None
        # Сколько помощников ещё работают. Пока число больше нуля, короткая
        # пауза в 30 секунд ход не закрывает: агент может молчать в долгом тесте.
        background_pending = 0

        def _refresh_watched_transcripts() -> bool:
            """Refresh list of watched transcripts. Returns True if any new file appeared."""
            nonlocal watched_transcript_paths, last_transcript_size
            current: list[str] = []
            if transcript_reader is not None:
                try:
                    current = list(transcript_reader.get_all_relevant_paths())
                except Exception:
                    current = []
            # Always include the primary transcript_path (qwen etc. may not go through reader locator)
            if transcript_path and transcript_path not in current:
                current.append(transcript_path)
            # Preserve any paths we were already watching (new subagents may appear)
            for old_p in list(last_transcript_sizes.keys()):
                if old_p not in current:
                    current.append(old_p)
            watched_transcript_paths = current

            new_activity = False
            for p in watched_transcript_paths:
                if p and os.path.exists(p):
                    try:
                        if p not in last_transcript_sizes:
                            last_transcript_sizes[p] = os.path.getsize(p)
                            new_activity = True  # new transcript file appeared = liveness signal
                        # keep legacy var in sync for the primary one
                        if p == transcript_path:
                            last_transcript_size = last_transcript_sizes[p]
                    except Exception:
                        logger.debug("watched transcript size probe failed path=%s", p, exc_info=True)
            return new_activity

        try:
            transcript_reader = self._build_transcript_reader(session, request)
            if transcript_reader is not None and getattr(transcript_reader, 'locator', None) and transcript_reader.locator:
                transcript_path = transcript_reader.locator.path
                if transcript_path and os.path.exists(transcript_path):
                    last_transcript_size = os.path.getsize(transcript_path)
            # Запасной путь: пока в журнале нет записей текущего хода, читатель к
            # нему не привязан, но рост файла уже годится как признак живого хода.
            if not transcript_path:
                cli_name = _active_cli(session)
                if cli_name == "qwen":
                    qwen_path = self._find_qwen_transcript_path(session)
                    if qwen_path and os.path.exists(qwen_path):
                        transcript_path = qwen_path
                        last_transcript_size = os.path.getsize(qwen_path)

            _refresh_watched_transcripts()
        except Exception:
            logger.exception(
                "failed to initialize structured transcript reader session_id=%s request_id=%s",
                getattr(session, "id", "?"),
                request.request_id,
            )
        try:
            while True:
                await asyncio.sleep(self.poll_interval_sec)
                last_read_at = time.time()
                size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
                if size != last_size:
                    last_size = size
                    last_change = time.time()

                # Track transcript JSONL growth for liveness (main + any Claude subagents).
                # Subagent .jsonl files under <sessid>/subagents/ are now considered.
                # This keeps the request alive while background planners / sub-agents write.
                if _refresh_watched_transcripts():
                    last_change = time.time()
                grew = False
                agent_grew = False
                for tpath in watched_transcript_paths:
                    if tpath and os.path.exists(tpath):
                        try:
                            tsize = os.path.getsize(tpath)
                            prev = last_transcript_sizes.get(tpath, 0)
                            if tsize != prev:
                                last_transcript_sizes[tpath] = tsize
                                grew = True
                                if tpath != transcript_path:
                                    agent_grew = True
                            # Also keep legacy single-value in sync for main path
                            if tpath == transcript_path:
                                last_transcript_size = tsize
                        except Exception:
                            logger.debug("transcript growth probe failed path=%s", tpath, exc_info=True)
                if agent_grew:
                    last_agent_change = time.time()
                if grew:
                    last_change = time.time()
                    last_transcript_change = last_change
                # Чтение pane.log и разбор экрана держатся вне event loop: оба
                # шага линейны по объёму вывода, а он доходит до сотен мегабайт.
                advance = await asyncio.to_thread(
                    pane_stream.advance,
                    resume_regex=_session_resume_regex(session),
                    claude_screen_reader=self._uses_claude_screen_reader(session),
                    tui_chrome=self._uses_tui_chrome(session),
                    cli_name=_active_cli(session),
                )
                if advance.resume_token:
                    _set_resume_token(session, advance.resume_token)
                    if agy and getattr(transcript_reader, "session_id", "") != advance.resume_token:
                        transcript_reader = self._build_transcript_reader(
                            session, replace(request, transcript_locator=None),
                        )
                        transcript_latest_text = ""
                if agy:
                    for status in advance.agy_statuses:
                        state_name, message = _agy_panel_status(status)
                        if (
                            state_name in {"done", "error"}
                            or (state_name == "idle" and (agy_state == "working" or bool(transcript_latest_text)))
                        ):
                            agy_terminal_at = time.time()
                            agy_state = state_name
                        elif state_name in {"blocked", "working", "idle"}:
                            agy_state = state_name
                            if state_name in {"blocked", "working"}:
                                agy_terminal_at = 0.0
                        if state_name == "error":
                            try:
                                agy_error = base64.b64decode(message, validate=True).decode("utf-8")
                            except (binascii.Error, UnicodeError):
                                agy_error = ""
                            agy_error = agy_error or "Antigravity CLI reported an error"
                pane_latest_text = advance.parsed or pane_latest_text
                if advance.bell_seen:
                    total_bell_count += 1
                if advance.title_seen:
                    # Новый заголовок обновляет статус, даже нераспознанный:
                    # нераспознанный = статус неизвестен, удержание снимается.
                    latest_title_status = advance.title_status
                if pane_stream.truncate_read_log(_PANE_LOG_MAX_BYTES):
                    last_size = 0

                # Меню TUI живёт на текущем экране и не попадает в события транскрипта.
                # История прокрутки его не содержит как живой вопрос: иначе старый
                # «Yes/No» снова и снова уходит в чат, хотя CLI уже ушёл дальше.
                live_pane = await self._capture_pane_text(session, paths)
                pane_for_choice = live_pane if live_pane is not None else advance.viewport
                # «Доверяете папке?» в чат не уходит: папка уже выбрана запуском.
                trust_keys = self._workspace_trust_confirm_keys(session, pane_for_choice)
                if trust_keys:
                    if not folder_trust_sent:
                        logger.info(
                            "confirming workspace trust prompt during request cli=%s session_id=%s",
                            self._interactive_cli_name(session),
                            getattr(session, "id", "?"),
                        )
                        await asyncio.sleep(_FOLDER_TRUST_INPUT_GRACE_SEC)
                        await self._driver(session).send_keys(paths["pane_target"], *trust_keys)
                        folder_trust_sent = True
                        last_change = time.time()
                    continue
                folder_trust_sent = False

                transcript_update = None
                if transcript_path and os.path.exists(transcript_path):
                    last_transcript_mtime = os.path.getmtime(transcript_path)
                if transcript_reader is not None:
                    try:
                        if replay_end is not None:
                            transcript_update = await asyncio.to_thread(transcript_reader.poll, replay_end=replay_end)
                            replay_end = None
                        else:
                            transcript_update = await asyncio.to_thread(transcript_reader.poll)
                    except Exception:
                        logger.exception(
                            "structured transcript reader failed session_id=%s request_id=%s",
                            getattr(session, "id", "?"),
                            request.request_id,
                        )
                        transcript_reader = None
                if transcript_update is not None:
                    transcript_authoritative = transcript_authoritative or (
                        transcript_update.available and transcript_update.recognized
                    )
                    if transcript_update.terminal_error:
                        # Ход умер на ошибке модели. Текст ошибки важнее прошлого
                        # комментария агента и важнее экрана, где его прячет TUI.
                        terminal_error = transcript_update.terminal_error
                        retry_prompt = str(transcript_update.retry_prompt or request.prompt or "").strip()
                        transcript_latest_text = terminal_error
                    elif transcript_update.assistant_text or agy:
                        if transcript_update.assistant_text != transcript_latest_text:
                            last_transcript_change = time.time()
                        transcript_latest_text = transcript_update.assistant_text
                    transcript_thinking_text = str(transcript_update.thinking_text or "")
                    if transcript_update.replayed_activity:
                        with batch_session_ticks(session):
                            for kind, text in transcript_update.replayed_activity:
                                report_activity(kind, text)
                    activity = transcript_update.activity
                    for kind, text in activity:
                        report_activity(kind, text)
                    # Ответ мог предшествовать всем сохранённым событиям.
                    if (
                        transcript_update.replayed_activity and not last_status_assistant
                        and transcript_latest_text and not terminal_error and not is_time_only_text(transcript_latest_text)
                    ):
                        remember_assistant(transcript_latest_text)
                    if activity:
                        logger.info(
                            "tmux CLI activity request_id=%s events=%d kinds=%s",
                            request.request_id, len(activity), ",".join(dict.fromkeys(kind for kind, _ in activity)),
                            extra=log_context,
                        )
                    if transcript_update.session_id and transcript_update.session_id != _get_resume_token(session):
                        _set_resume_token(session, transcript_update.session_id)
                        active_state = self._read_state(paths)
                        active_state.update(
                            {
                                "resume_token": _get_resume_token(session),
                                "claude_resume_token": _legacy_claude_resume_token(session),
                            }
                        )
                        self._write_state(paths, active_state)
                    if transcript_update.locator is not None and transcript_update.locator != persisted_locator:
                        if self._persist_transcript_locator(paths, request.request_id, transcript_update.locator):
                            persisted_locator = transcript_update.locator
                    # (re)check transcript path after poll in case it was discovered
                    if transcript_reader is not None and getattr(transcript_reader, 'locator', None) and transcript_reader.locator:
                        new_tpath = transcript_reader.locator.path
                        if new_tpath and new_tpath != transcript_path:
                            transcript_path = new_tpath
                            if os.path.exists(transcript_path):
                                last_transcript_size = os.path.getsize(transcript_path)
                    # Refresh subagent paths too (new subagents can appear mid-run)
                    if _refresh_watched_transcripts():
                        last_change = time.time()
                    try:
                        background_pending = max(0, int(transcript_update.background_pending or 0))
                    except (TypeError, ValueError):
                        background_pending = 0
                    agent_labels = transcript_update.subagent_labels
                    session._assistant_preview_subagents = (max(background_pending, len(agent_labels)), agent_labels)
                    # Журнал подтверждает конец фоновой работы счётчиком
                    # или уведомлениями о завершении известных агентов.
                    background_agents_settled = bool(
                        getattr(transcript_update, "background_agents_settled", True)
                    )
                    parent_done = bool(transcript_update.complete)
                    agents_recent = background_pending > 0 or (
                        last_agent_change > 0 and time.time() - last_agent_change < answer_idle
                    )
                    if parent_done and background_agents_settled and not agents_recent:
                        # Конец хода виден только в журнале CLI: экран панели о нём не сообщает.
                        # Живые фоновые агенты этот конец откладывают.
                        complete = True
                        completion_source = "transcript"

                agy_subagent_count = 0
                if agy and live_pane is not None:
                    agy_subagent_count, agy_subagent_labels = self._parse_agy_pane_subagents(live_pane)
                    session._assistant_preview_subagents = (agy_subagent_count, agy_subagent_labels)
                    if agy_subagent_count > 0:
                        last_real_activity = time.time()

                last_real_activity = max(last_real_activity, self._last_real_activity_at(session))
                if last_read_at - last_real_activity >= _MONITOR_INACTIVITY_SEC:
                    latest_text = ""
                    complete = True
                    completion_source = "monitor-idle-timeout"
                    break
                if live_pane is not None and self._uses_claude_code(session):
                    if not _is_claude_selected_answer_review(live_pane):
                        answer_review_sent = None
                    elif answer_review_sent is None:
                        # Пользователь уже выбрал ответы. Подтверждаем только
                        # текущий экран, перечитанный под блокировкой ввода.
                        async with self._pane_lock(session):
                            current_pane = await self._capture_pane_text(session, paths)
                            if current_pane is None or not _is_claude_selected_answer_review(current_pane):
                                continue
                            try:
                                await driver.send_keys(paths["pane_target"], "y", "Enter")
                            except TmuxDriverError:
                                answer_review_sent = False
                                logger.exception("failed to submit Claude answers session_id=%s", session.id)
                            else:
                                answer_review_sent = True
                                self.record_input_activity(session)
                                last_change = time.time()
                                logger.info("submitted Claude answers session_id=%s", session.id)
                if answer_review_sent:
                    session._tmux_choice_text = ""
                    continue
                # Перерисованный терминал содержит историю, а не новый ответ.
                latest_text = transcript_latest_text if request.observe or agy else (transcript_latest_text or pane_latest_text)
                # Меню ищется на текущем экране: в события транскрипта его нет,
                # а копия в истории прокрутки уже не ждёт ответа.
                # Меню хранится отдельно от текста ответа и не закрывает ход.
                awaiting_choice = False
                session._tmux_choice_text = ""
                try:
                    choice_in_pane = _SRS._is_cli_choice_question(pane_for_choice)
                    if choice_in_pane:
                        pane_question, pane_options = _SRS._parse_cli_choice_question(pane_for_choice)
                        # Сохраняется только распознанный блок меню. Текст ответа
                        # из журнала CLI остаётся отдельным источником.
                        if pane_options:
                            # Превью повторно распознаёт меню перед отправкой кнопок.
                            # Строка Other остаётся в тексте: без неё следующий номер
                            # выпадает, и кнопка «свой вариант» не появляется.
                            session._tmux_choice_text = _SRS._choice_preview_text(
                                pane_question,
                                pane_options,
                                _SRS._claude_other_choice_number(pane_for_choice),
                                _SRS._tmux_multi_select_footer(pane_for_choice),
                            )
                            if not transcript_authoritative:
                                latest_text = session._tmux_choice_text
                            elif not choice_holds_turn:
                                latest_text = "\n\n".join(filter(None, (transcript_latest_text, session._tmux_choice_text)))
                            question = " ".join(pane_question.split())
                            if question != last_question:
                                last_question = question
                                last_real_activity = time.time()
                                state = self._read_state(paths)
                                state["last_cli_activity_at"] = last_real_activity
                                self._write_state(paths, state)
                        elif not transcript_authoritative:
                            latest_text = pane_for_choice or latest_text
                    awaiting_choice = bool(session._tmux_choice_text)
                except Exception:
                    logger.exception("failed to parse live tmux choice session_id=%s", getattr(session, "id", "?"))
                # Статус "ждёт разрешения" из заголовка панели сознательно не
                # удерживает ход. Удержание имело бы смысл только там, где ход
                # уже помечен завершённым, а это делает единственный источник -
                # распознанный транскрипт. Он же авторитетнее заголовка, так что
                # правило оказалось бы недостижимым, а блокировать им
                # quiet_timeout нельзя: заголовок может перестать обновляться, и
                # ход завис бы бессрочно. Статус остаётся в diagnostics.
                if agy and agy_state == "idle" and transcript_latest_text and not agy_terminal_at:
                    agy_terminal_at = time.time()
                if awaiting_choice:
                    complete = False
                elif agy and agy_terminal_at:
                    if agy_state == "error":
                        # OSC может прийти до заголовка с идентификатором разговора.
                        if advance.resume_token or time.time() - agy_terminal_at >= 1.0:
                            terminal_error = agy_error
                    elif transcript_latest_text:
                        complete = True
                        completion_source = "agy-transcript"
                    elif time.time() - agy_terminal_at >= max(1.0, answer_idle):
                        if request.observe:
                            complete = True
                            completion_source = "agy-observe-idle"
                        else:
                            terminal_error = "Antigravity CLI finished without a reply in its transcript"
                    if terminal_error:
                        retry_prompt = request.prompt
                        report_activity("failed", terminal_error)
                # Превью показывает ответ агента и его заметки (thinking).
                # Пока распознанный транскрипт ведёт ход, этот текст авторитетен:
                # экран панели в это время содержит вывод инструментов, и пускать
                # его в превью нельзя. Панель остаётся источником только для CLI
                # без распознанного транскрипта и для доставки вопроса с выбором.
                # В итоговый ответ заметки не входят: latest_text остаётся репликой.
                if awaiting_choice:
                    preview_text = transcript_latest_text if transcript_authoritative else ""
                elif not transcript_authoritative:
                    preview_text = latest_text
                else:
                    preview_text = transcript_latest_text
                    thinking = transcript_thinking_text.strip()
                    if thinking:
                        preview_text = f"{preview_text}\n\n{thinking}" if preview_text else thinking
                if terminal_error:
                    # Наблюдение обычно не закрывает ход по журналу: оно ждёт,
                    # пока экран затихнет. Ошибка перегрузки так не дожидается —
                    # таймер TUI может тикать, а в чат уходит пусто.
                    latest_text = terminal_error
                    preview_text = terminal_error
                    complete = True
                    completion_source = "agy-error" if agy else "transcript-error"
                session._tmux_assistant_preview_text = preview_text
                status_text = transcript_latest_text if transcript_authoritative else preview_text
                if status_text and status_text != last_status_assistant and not terminal_error:
                    report_activity("assistant_text", status_text)
                    if not transcript_authoritative:
                        logger.info(
                            "tmux CLI activity request_id=%s source=pane output_chars=%d",
                            request.request_id, len(status_text), extra=log_context,
                        )
                # Поле Other — то же ожидание, что меню: CLI ждёт строку, журнал молчит.
                other_text_open = bool(_OTHER_TEXT_PROMPT_RE.search(pane_for_choice or ""))
                if other_text_open and not terminal_error:
                    complete = False
                if (
                    agy
                    and not complete
                    and not awaiting_choice
                    and not other_text_open
                    and not terminal_error
                    and bool(transcript_latest_text)
                    and self._is_agy_idle_screen(live_pane, subagent_count=agy_subagent_count)
                    and last_transcript_change > 0
                    and time.time() - last_transcript_change >= max(answer_idle, 3.0)
                ):
                    complete = True
                    completion_source = "agy-idle-screen"
                if complete:
                    break

                # Тишина. Вопрос с кнопками не закрывает ход: CLI ждёт ответа,
                # экран и журнал при этом не растут.
                # Ответ уже есть, живых агентов нет и файлы замерли ненадолго — отдаём его.
                # Пока счётчик агентов больше нуля, эту короткую паузу не используем.
                # Если текста нет или агенты так и не закончились, ждём десять минут.
                shells_running = bool(_RUNNING_SHELLS_RE.search(pane_for_choice or ""))
                choice_blocking = (awaiting_choice or other_text_open) and choice_holds_turn
                idle_for = time.time() - last_change
                if (
                    not agy
                    and not choice_blocking
                    and not shells_running
                    and background_pending == 0
                    and (
                        not transcript_authoritative
                        or bool(transcript_update and transcript_update.complete)
                        or (awaiting_choice and not choice_holds_turn)
                    )
                    and str(latest_text or "").strip()
                    and idle_for >= answer_idle
                ):
                    complete = True
                    completion_source = "answer-idle"
                    break
                agy_observe_idle_for = time.time() - max(request.started_at, last_transcript_change)
                if (
                    agy
                    and request.observe
                    and not choice_blocking
                    and agy_subagent_count == 0
                    and (
                        (agy_state not in {"working", "blocked"} and idle_for >= max(answer_idle, 2.0))
                        or (
                            not transcript_latest_text
                            and self._is_agy_idle_screen(live_pane, subagent_count=agy_subagent_count)
                            and agy_observe_idle_for >= max(answer_idle, 2.0)
                        )
                    )
                ):
                    complete = True
                    completion_source = "agy-observe-idle"
                    break
                if not choice_blocking and idle_for >= quiet_timeout:
                    if agy and not request.observe:
                        terminal_error = "Antigravity CLI did not report completion before the timeout"
                        latest_text = terminal_error
                        retry_prompt = request.prompt
                        complete = True
                        completion_source = "agy-error"
                        report_activity("failed", terminal_error)
                    elif agy:
                        complete = True
                        completion_source = "agy-observe-idle"
                    elif not complete:
                        complete = True
                        has_json = bool(watched_transcript_paths or transcript_path)
                        completion_source = "json-quiet-timeout" if has_json else "pane-quiet-timeout"
                    break

                # Проверка панели стоит после предела тишины: оба срока могут
                # совпасть, и сброс таймера здесь не должен отменять уже наступивший предел.
                if time.time() - max(last_change, last_idle_probe_at) >= idle_probe_interval:
                    last_idle_probe_at = time.time()
                    if not await driver.has_session(paths["session_name"]):
                        logger.warning(
                            "tmux session disappeared while request was active session_id=%s request_id=%s",
                            getattr(session, "id", "?"),
                            request.request_id,
                        )
                        break
                    if not agy:
                        last_change = time.time()
        except asyncio.CancelledError:
            await self._handle_request_cancellation(session, paths)
            raise
        finally:
            session._assistant_preview_subagents = (0, ())
            state = self._read_state(paths)
            state.update({
                "observed_request_id": request.request_id,
                "observed_at": last_read_at,
                "observed_pane_offset": pane_stream._cursor,
                "observed_transcript_path": transcript_path,
                "observed_transcript_mtime": last_transcript_mtime,
                "observed_transcript_offset": (
                    last_transcript_size if self._interactive_cli_name(session) == "gemini"
                    else getattr(transcript_reader, "cursor", last_transcript_size)
                ),
            })
            self._write_state(paths, state)

        finished_at = time.time()
        state = self._read_state(paths)
        state.update(
            {
                "state": "idle" if complete else "failed",
                "active_request_id": None,
                "last_activity_at": finished_at,
                "resume_token": _get_resume_token(session),
                "claude_resume_token": _legacy_claude_resume_token(session),
            }
        )
        self._write_state(paths, state)
        # Журнал - единственный потребитель сигналов панели: без этой записи
        # title_status/bell_count вычислялись бы и выбрасывались, а именно по
        # ним разбирают зависший ход (чем CLI был занят в момент закрытия).
        if terminal_error:
            self._remember_retry_prompt(paths, request.request_id, retry_prompt)
        logger.info(
            "tmux request finished session_id=%s request_id=%s completion=%s title_status=%s bells=%d",
            getattr(session, "id", "?"),
            request.request_id,
            completion_source or "none",
            latest_title_status or "none",
            total_bell_count,
            extra=log_context,
        )
        if completion_source == "monitor-idle-timeout":
            # Остановить только чтение: вне обработчика отмены, который шлёт Ctrl+C.
            raise asyncio.CancelledError("tmux monitoring stopped after one hour of inactivity")
        return ExecutionResult(
            text=latest_text.strip(),
            backend=self.name,
            request_id=request.request_id,
            started_at=request.started_at,
            finished_at=finished_at,
            abnormal_stop=not complete,
            diagnostics={
                "session_name": paths["session_name"],
                "pane_target": paths["pane_target"],
                "completion_source": completion_source,
                "transcript_path": persisted_locator.path if persisted_locator is not None else "",
                "failure_reason": "" if complete else "tmux_session_missing",
                "title_status": latest_title_status or "",
                "bell_count": str(total_bell_count),
                "terminal_error": terminal_error,
                "retry_prompt": retry_prompt if terminal_error else "",
            },
        )

    async def recover(self, session: Any, request: TmuxRecoveryRequest) -> ExecutionResult:
        paths = self.paths(session)
        if not await self._driver(session).has_session(paths["session_name"]):
            raise TmuxDriverError(f"tmux session disappeared during recovery: {paths['session_name']}")
        await self._driver(session).pipe_pane(paths["pane_target"], paths["pane_log"])
        return await self._monitor_request(session, paths, request)

    async def run(
        self,
        session: Any,
        prompt: str,
        *,
        image_path: Optional[str] = None,
        image_paths: Optional[list[str]] = None,
        force_fresh: bool = False,
        request_context: Optional[dict[str, Any]] = None,
    ) -> ExecutionResult:
        if image_path or image_paths:
            raise RuntimeError("tmux backend does not support image requests in v1")
        paths = self.paths(session)
        if force_fresh:
            await self.close(session)
            if self._interactive_cli_name(session) == "agy":
                _set_resume_token(session, None)
        async with self._pane_lock(session):
            fresh_start = await self._ensure_started(session, paths, force_fresh=force_fresh)
        if self._uses_ready_wait(session):
            try:
                await self._wait_for_interactive_ready(session, paths, fresh_start=fresh_start)
            except Exception:
                if fresh_start and self._interactive_cli_name(session) == "agy":
                    await self.close(session)
                failed_at = time.time()
                state = self._read_state(paths)
                state.update(
                    {
                        "state": "failed",
                        "active_request_id": None,
                        "last_activity_at": failed_at,
                    }
                )
                self._write_state(paths, state)
                raise

        request_id = _new_request_id()
        started_at = time.time()
        log_path = paths["pane_log"]
        offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        buffer_name = f"cli-proxy-{request_id}"
        request = TmuxRecoveryRequest(
            request_id=request_id,
            started_at=started_at,
            offset=offset,
            prompt=str((request_context or {}).get("prompt") or ""),
            dest=dict((request_context or {}).get("dest") or {}),
        )
        if not force_fresh and self._interactive_cli_name(session) == "agy":
            reader = self._build_transcript_reader(session, request)
            if reader is not None:
                locator = await asyncio.to_thread(reader.agy_transcript_tail)
                request = replace(request, transcript_locator=locator)
        state = self._read_state(paths)
        state.update(
            {
                "state": "active",
                "active_request_id": request_id,
                "last_activity_at": started_at,
            }
        )
        self._write_state(paths, state)
        self._write_last_request(
            paths,
            {
                "request_id": request_id,
                "started_at": started_at,
                "offset": offset,
                **_request_recovery_payload(request_context),
            },
        )
        if request.transcript_locator is not None:
            self._persist_transcript_locator(paths, request_id, request.transcript_locator)

        try:
            async with self._pane_lock(session):
                await self._deliver_prompt(
                    session,
                    paths,
                    prompt,
                    buffer_name=buffer_name,
                    ready_wait_sec=10.0,
                )
        except asyncio.CancelledError:
            await self._handle_request_cancellation(session, paths)
            raise
        except Exception:
            failed_at = time.time()
            state = self._read_state(paths)
            state.update(
                {
                    "state": "failed",
                    "active_request_id": None,
                    "last_activity_at": failed_at,
                }
            )
            self._write_state(paths, state)
            raise
        return await self._monitor_request(session, paths, request)

    async def interrupt(self, session: Any) -> bool:
        paths = self.paths(session)
        try:
            sent = await self._driver(session).send_ctrl_c(paths["pane_target"])
        except Exception:
            state = self._read_state(paths)
            if state:
                state.update({"state": "failed", "active_request_id": None, "last_activity_at": time.time()})
                self._write_state(paths, state)
            raise
        state = self._read_state(paths)
        if state:
            state.update(
                {
                    "state": "idle" if sent else "failed",
                    "active_request_id": None,
                    "last_activity_at": time.time(),
                }
            )
            self._write_state(paths, state)
        return sent

    async def restart_for_settings(self, session: Any) -> bool:
        """Закрывает живую tmux-панель с сохранением resume_token, чтобы новый ход стартовал с новыми флагами."""
        paths = self.paths(session)
        driver = self._driver(session)
        if not await driver.has_session(paths["session_name"]):
            return False
        existing_state = self._read_state(paths)
        if not _get_resume_token(session):
            state_token = _state_resume_token(existing_state)
            if state_token:
                _set_resume_token(session, state_token)
        return await self.close(session)

    async def close(self, session: Any) -> bool:
        paths = self.paths(session)
        existing_state = self._read_state(paths)
        driver = self._driver(session)
        killed = await driver.kill_session(paths["session_name"])
        if not killed and await driver.has_session(paths["session_name"]):
            raise TmuxDriverError(f"tmux session is still running after close: {paths['session_name']}")
        if not killed and not existing_state:
            return False
        state = existing_state or {
            "backend": self.name,
            "session_name": paths["session_name"],
            "pane_target": paths["pane_target"],
            "tmux_user": str(getattr(driver, "user", "") or "").strip() or None,
        }
        state.update({"state": "stopped", "active_request_id": None, "last_activity_at": time.time()})
        self._write_state(paths, state)
        return killed

    async def status(self, session: Any) -> ExecutionBackendStatus:
        paths = self.paths(session)
        state = self._read_state(paths)
        if not state:
            return ExecutionBackendStatus(
                backend=self.name,
                state="stopped",
                session_name=paths["session_name"],
                pane_target=paths["pane_target"],
                runtime_dir=paths["runtime_dir"],
            )
        tmux_state = str(state.get("state") or "unknown")
        if tmux_state not in {"running", "active", "idle", "failed", "stopped", "unknown"}:
            tmux_state = "unknown"
        return ExecutionBackendStatus(
            backend=self.name,
            state=tmux_state,  # type: ignore[arg-type]
            session_name=str(state.get("session_name") or paths["session_name"]),
            pane_target=str(state.get("pane_target") or paths["pane_target"]),
            last_activity_at=state.get("last_activity_at"),
            runtime_dir=paths["runtime_dir"],
        )
