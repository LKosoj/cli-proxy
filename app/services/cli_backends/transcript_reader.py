from __future__ import annotations

import logging
import os
import pwd
import re
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from app.services.cli_json_stream import (
    ClaudeJsonStreamAdapter,
    _tool_arguments,
    _tool_label,
    _tool_result_detail,
    _tool_result_text,
    update_codex_subagents,
)
from app.services.session_tick_history_store import MAX_TICKS_PER_SESSION
from app.services.session_transfer.reader_claude import _project_key as _claude_project_key
from app.services.session_transfer.reader_kimi import _workspace_key as _kimi_workspace_key
from app.services.session_transfer.reader_qwen import _project_key_candidates as _qwen_project_keys
from modes.sdk.runtime.json_normalizer import loads_safe


logger = logging.getLogger(__name__)

_SUPPORTED_PROVIDERS = {"claude", "codex", "grok", "qwen", "gemini", "kimi", "agy"}
_DISCOVERY_TAIL_BYTES = 4 * 1024 * 1024
_DISCOVERY_CANDIDATE_LIMIT = 30
_CODEX_SESSION_ID_RE = re.compile(r"-([0-9a-fA-F-]{36})\.jsonl$")
AGY_CONVERSATION_ID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_CLAUDE_AGENT_FINISHED_RE = re.compile(
    r"^<task-notification>\s*<task-id>([^<]+)</task-id>\s*<tool-use-id>([^<]+)</tool-use-id>"
    r"(?:\s*<output-file>[^<]*</output-file>)?\s*<status>(?:completed|failed|stopped|killed|cancelled)</status>",
)


@dataclass(frozen=True)
class TranscriptLocator:
    provider: str
    path: str
    start_offset: int
    session_id: str = ""


@dataclass(frozen=True)
class TranscriptPollResult:
    assistant_text: str = ""
    complete: bool = False
    available: bool = False
    recognized: bool = False
    activity_at: Optional[float] = None
    session_id: str = ""
    locator: Optional[TranscriptLocator] = None
    # Текст ошибки, которой Codex закрыл ход (last_agent_message при этом пустой).
    terminal_error: str = ""
    # Запрос пользователя, на котором ход оборвался. Нужен кнопке «Повторить».
    retry_prompt: str = ""
    # Заметки модели (thinking). Превью их показывает, итоговый ответ — нет.
    thinking_text: str = ""
    # Сколько фоновых агентов ещё работают. 0 — ход родителя можно закрывать.
    background_pending: int = 0
    # False: журнал ещё не подтвердил, что все фоновые агенты завершились.
    background_agents_settled: bool = True
    # Только события, прочитанные за этот опрос, в порядке журнала.
    activity: tuple[tuple[str, str], ...] = ()
    subagent_labels: tuple[str, ...] = ()
    replayed_activity: tuple[tuple[str, str], ...] = ()


def _claude_pending_count(record: dict[str, Any]) -> Optional[int]:
    """Число живых агентов из turn_duration. None — поля в записи нет."""
    if "pendingBackgroundAgentCount" not in record:
        return None
    try:
        return max(0, int(record.get("pendingBackgroundAgentCount") or 0))
    except (TypeError, ValueError):
        return 0


def _parse_timestamp(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        logger.debug("structured transcript timestamp is invalid value=%r", text)
        return None


def _event_timestamp(raw: Any) -> float:
    stamp = _parse_timestamp(raw)
    return stamp if stamp is not None else time.time()


def _kimi_activity(raw: Any) -> float:
    """Kimi stamps every wire record in epoch milliseconds, unlike the other CLIs."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw) / 1000.0
    return time.time()


def _codex_error_message(payload: dict[str, Any]) -> str:
    """Текст из task_complete.error. У успешного хода этого поля нет."""

    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "").strip()
    if isinstance(error, str):
        return error.strip()
    return ""


def _codex_message_text(content: Any) -> str:
    """Текст реплики Codex: и ответ модели, и сообщение пользователя."""

    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        return str(content.get("text") or "").strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").strip()
        if kind not in {"text", "input_text", "output_text"}:
            continue
        text = str(item.get("text") or "").strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def _content_text(content: Any, *, strip: bool = True) -> str:
    """Текст сообщения CLI.

    strip=False нужен стриминговым чанкам: они склеиваются встык, поэтому
    пробелы по краям значимы — иначе «Grok » + «готов» даёт «Grokготов».
    """
    if isinstance(content, str):
        return content.strip() if strip else content
    if isinstance(content, dict):
        text = str(content.get("text") or "")
        return text.strip() if strip else text
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "").strip() != "text":
            continue
        text = str(item.get("text") or "")
        if strip:
            text = text.strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def _content_thinking(content: Any) -> str:
    """Заметки модели. В превью они видны, в итоговый ответ не входят."""

    items = [content] if isinstance(content, dict) else content if isinstance(content, list) else []
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict) or str(item.get("type") or "").strip() != "thinking":
            continue
        text = str(item.get("thinking") or item.get("text") or "").strip()
        if text:
            parts.append(text)
    return "\n\n".join(parts)


class CliTranscriptReader:
    def __init__(
        self,
        *,
        cli_name: str,
        workdir: str,
        started_at: float,
        username: str = "",
        session_id: str = "",
        home_dir: Optional[Path] = None,
        locator: Optional[TranscriptLocator] = None,
    ):
        self.provider = str(cli_name or "").strip().lower()
        self.workdir = os.path.realpath(str(workdir or ""))
        self.started_at = float(started_at)
        self.session_id = str(session_id or "").strip()
        self.home_dir = Path(home_dir) if home_dir is not None else self._resolve_home(username)
        self.root = self._provider_root()
        self.locator: Optional[TranscriptLocator] = None
        self.cursor = 0
        self.latest_assistant_text = ""
        self.latest_thinking_text = ""
        self.complete = False
        self.recognized = False
        self.has_claude_turn_activity = False
        self.has_agy_turn_activity = False
        self.activity_at: Optional[float] = None
        self._grok_stream_key = ""
        self._grok_stream_chunks: list[str] = []
        self._kimi_step_parts: list[str] = []
        self._gemini_turn_end: tuple[str, str] = ("", "")
        self._activity: list[tuple[str, str]] = []
        self._tool_labels: dict[str, str] = {}
        self._gemini_seen: set[tuple[str, str, str]] = set()
        self._claude_stream = ClaudeJsonStreamAdapter() if self.provider == "claude" else None
        self.terminal_error = ""
        self.retry_prompt = ""
        self.background_pending = 0
        self.background_agents_settled = True
        self._claude_running_agents: dict[str, tuple[str, str]] = {}
        self._claude_unidentified_agents: Optional[int] = None
        self._subagents: dict[str, str] = {}
        # Реплика пользователя текущего хода. task_started начинает ход заново.
        self._turn_user_text = ""
        if locator is not None:
            self._restore_locator(locator)

    @staticmethod
    def _resolve_home(username: str) -> Path:
        name = str(username or "").strip()
        if not name:
            return Path.home()
        try:
            return Path(pwd.getpwnam(name).pw_dir)
        except KeyError:
            logger.warning("structured transcript user does not exist username=%s", name)
            return Path.home()

    def _provider_root(self) -> Path:
        if self.provider == "claude":
            return self.home_dir / ".claude" / "projects"
        if self.provider == "codex":
            return self.home_dir / ".codex" / "sessions"
        if self.provider == "grok":
            return self.home_dir / ".grok" / "sessions"
        if self.provider == "qwen":
            return self.home_dir / ".qwen" / "projects"
        if self.provider == "gemini":
            return self.home_dir / ".gemini" / "tmp"
        if self.provider == "kimi":
            return self.home_dir / ".kimi-code" / "sessions"
        if self.provider == "agy":
            return self.home_dir / ".gemini" / "antigravity-cli" / "brain"
        return self.home_dir / ".cli-proxy-unsupported-transcript"

    def _path_is_allowed(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.root.resolve())
            return True
        except (OSError, ValueError):
            return False

    def _restore_locator(self, locator: TranscriptLocator) -> None:
        if str(locator.provider or "").strip().lower() != self.provider:
            return
        path = Path(str(locator.path or ""))
        if not self._path_is_allowed(path):
            logger.warning("structured transcript locator rejected path=%s provider=%s", path, self.provider)
            return
        self.locator = TranscriptLocator(
            provider=self.provider,
            path=str(path.resolve()),
            start_offset=max(0, int(locator.start_offset)),
            session_id=str(locator.session_id or self.session_id).strip(),
        )
        self.cursor = self.locator.start_offset
        if self.locator.session_id:
            self.session_id = self.locator.session_id
        self._seed_background_pending()

    def _exact_paths(self) -> list[Path]:
        """Журналы треда, найденные по известному идентификатору сессии."""
        if self.provider not in _SUPPORTED_PROVIDERS or not self.session_id or not self.root.is_dir():
            return []
        if self.provider in {"claude", "qwen"}:
            return list(self.root.rglob(f"{self.session_id}.jsonl"))
        if self.provider == "codex":
            return list(self.root.rglob(f"*-{self.session_id}.jsonl"))
        if self.provider == "gemini":
            return list(self.root.rglob(f"session-{self.session_id}.json"))
        if self.provider == "grok":
            workspace_key = urllib.parse.quote(self.workdir, safe="")
            direct = self.root / workspace_key / self.session_id / "updates.jsonl"
            return [direct] if direct.is_file() else []
        if self.provider == "agy":
            if not re.fullmatch(AGY_CONVERSATION_ID_PATTERN, self.session_id):
                return []
            direct = self.root / self.session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
            return [direct] if self._path_is_allowed(direct) and direct.is_file() else []
        direct = (
            self.root
            / _kimi_workspace_key(self.workdir)
            / self.session_id
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        return [direct] if direct.is_file() else []

    def _workspace_dirs(self) -> list[Path]:
        """Каталоги журналов провайдера, закреплённые за рабочей директорией.

        У codex и gemini путь журнала workdir не кодирует, поэтому для них
        принадлежность проверяется по полю cwd внутри самого журнала.
        """
        if not self.workdir:
            return []
        if self.provider == "claude":
            return [self.root / _claude_project_key(self.workdir)]
        if self.provider == "qwen":
            return [self.root / key / "chats" for key in _qwen_project_keys(self.workdir)]
        if self.provider == "grok":
            return [self.root / urllib.parse.quote(self.workdir, safe="")]
        if self.provider == "kimi":
            return [self.root / _kimi_workspace_key(self.workdir)]
        return []

    def _matches_workdir(self, path: Path) -> bool:
        if not self.workdir or self.provider not in {"codex", "gemini"}:
            return True
        cwd = ""
        try:
            if self.provider == "gemini":
                payload = loads_safe(path.read_text(encoding="utf-8", errors="replace"), strict_first=True)
                cwd = str(payload.get("cwd") or "").strip() if isinstance(payload, dict) else ""
            else:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for _ in range(5):
                        line = handle.readline()
                        if not line:
                            break
                        record = loads_safe(line.strip(), strict_first=True)
                        if not isinstance(record, dict) or record.get("type") != "session_meta":
                            continue
                        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
                        cwd = str(payload.get("cwd") or "").strip()
                        break
        except Exception:
            logger.debug("structured transcript workdir probe failed path=%s", path, exc_info=True)
            return False
        return not cwd or os.path.realpath(cwd) == self.workdir

    def _recent_paths(self) -> list[Path]:
        """Свежие журналы провайдера — когда тред по идентификатору не найден."""
        if self.provider not in _SUPPORTED_PROVIDERS or self.provider == "agy":
            return []

        if self.provider == "grok":
            pattern = "updates.jsonl"
        elif self.provider == "kimi":
            pattern = "wire.jsonl"
        elif self.provider == "gemini":
            pattern = "session-*.json"
        else:
            pattern = "*.jsonl"
        # Каталог рабочей директории — исчерпывающий ответ: если журнала там нет,
        # его нет и вовсе, а поиск по всему корню подцепил бы чужой проект.
        roots = self._workspace_dirs() or [self.root]
        candidates: list[tuple[float, Path]] = []
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for path in root.rglob(pattern):
                    try:
                        stat_result = path.stat()
                    except OSError:
                        logger.debug("structured transcript candidate stat failed path=%s", path, exc_info=True)
                        continue
                    if stat_result.st_mtime < self.started_at - 30:
                        continue
                    candidates.append((float(stat_result.st_mtime), path))
            except OSError:
                logger.exception("structured transcript discovery failed root=%s", root)
        candidates.sort(key=lambda item: item[0], reverse=True)
        return [path for _, path in candidates[:_DISCOVERY_CANDIDATE_LIMIT]]

    def _line_timestamp(self, raw_line: bytes) -> Optional[float]:
        try:
            text = raw_line.decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        if not text:
            return None
        try:
            record = loads_safe(text, strict_first=True)
        except Exception:
            return None
        if not isinstance(record, dict):
            return None
        if self.provider == "kimi":
            # Kimi пишет время в миллисекундах эпохи, остальные CLI — в ISO.
            raw = record.get("time")
            stamp = _parse_timestamp(raw)
            return stamp / 1000.0 if stamp and stamp > 0 else None
        return _parse_timestamp(record.get("created_at" if self.provider == "agy" else "timestamp"))

    def _start_offset(self, path: Path) -> Optional[int]:
        """Смещение первой записи журнала, появившейся после старта запроса.

        Границу хода задаёт время: запись с меткой раньше started_at относится к
        прошлому ходу, всё после неё — к текущему.
        """
        try:
            size = path.stat().st_size
            start = max(0, size - _DISCOVERY_TAIL_BYTES)
            with path.open("rb") as handle:
                handle.seek(start)
                data = handle.read()
        except OSError:
            logger.debug("structured transcript tail read failed path=%s", path, exc_info=True)
            return None
        if start:
            # Хвост мог начаться посреди строки — она достанется прошлому ходу.
            head = data.find(b"\n")
            if head < 0:
                return None
            start += head + 1
            data = data[head + 1:]
        offset = None
        position = start + len(data)
        # agy пишет время с точностью до секунды. При известном журнале
        # на момент отправки смещение сохраняется отдельно.
        started_at = int(self.started_at) if self.provider == "agy" else self.started_at
        for raw_line in reversed(data.splitlines(keepends=True)):
            position -= len(raw_line)
            stamp = self._line_timestamp(raw_line)
            if stamp is None:
                continue
            if stamp < started_at:
                break
            offset = position
        return offset

    def _session_id_from_path(self, path: Path) -> str:
        if self.provider in {"claude", "qwen"}:
            return path.stem
        if self.provider == "grok":
            return path.parent.name
        if self.provider == "kimi":
            # <sessions>/<workspace key>/<session id>/agents/<agent id>/wire.jsonl
            parents = path.parents
            return parents[2].name if len(parents) > 2 else ""
        if self.provider == "agy":
            return self.session_id
        if self.provider == "gemini":
            return path.stem[len("session-"):] if path.stem.startswith("session-") else path.stem
        match = _CODEX_SESSION_ID_RE.search(path.name)
        return match.group(1) if match else ""

    def _attach(self, path: Path, offset: int) -> None:
        session_id = self._session_id_from_path(path) or self.session_id
        self.locator = TranscriptLocator(
            provider=self.provider,
            path=str(path.resolve()),
            start_offset=offset,
            session_id=session_id,
        )
        self.cursor = offset
        if session_id:
            self.session_id = session_id
        self._seed_background_pending()

    def _seed_background_pending(self) -> None:
        """Восстанавливает учёт фоновых агентов из записей до курсора.

        Наблюдение начинает читать с конца файла и саму запись уже не видит.
        Текст ответа и признак конца хода из неё не берём.
        """
        if self.provider != "claude" or self.locator is None or self.cursor <= 0:
            return
        path = Path(self.locator.path)
        try:
            with path.open("rb") as handle:
                start = max(0, self.cursor - _DISCOVERY_TAIL_BYTES)
                handle.seek(start)
                data = handle.read(self.cursor - start)
        except OSError:
            logger.debug("claude pending seed read failed path=%s", path, exc_info=True)
            return
        if start:
            # Хвост мог начаться посреди строки.
            head = data.find(b"\n")
            if head < 0:
                return
            data = data[head + 1:]
        for raw_line in data.splitlines():
            try:
                text = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue
            if not text:
                continue
            try:
                record = loads_safe(text, strict_first=True)
            except Exception:
                continue
            if isinstance(record, dict):
                self._update_claude_background_agents(record)

    def _update_claude_background_agents(self, record: dict[str, Any]) -> None:
        event_type = record.get("type")
        if event_type == "system" and record.get("subtype") == "turn_duration":
            pending = _claude_pending_count(record)
            if pending is not None:
                if pending == 0:
                    self._claude_running_agents.clear()
                # Сохраняем и тех, чей запуск остался за пределами прочитанного журнала.
                self._claude_unidentified_agents = max(0, pending - len(self._claude_running_agents))
        elif event_type in {"user", "attachment"}:
            if event_type == "attachment":
                attachment = record.get("attachment")
                if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
                    return
                content = attachment.get("prompt")
                origin = attachment.get("origin")
                result = None
            else:
                message = record.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                result = record.get("toolUseResult")
                origin = record.get("origin")
            if isinstance(result, dict) and isinstance(content, list):
                if result.get("status") == "async_launched":
                    agent_id = str(result.get("agentId") or "")
                elif result.get("success") is True:
                    # SendMessage возобновляет того же агента с новым tool_use_id.
                    agent_id = str(result.get("resumedAgentId") or "")
                else:
                    return
                if not agent_id:
                    return
                tool_id = next(
                    (str(item["tool_use_id"]) for item in content
                     if isinstance(item, dict) and item.get("type") == "tool_result" and item.get("tool_use_id")),
                    "",
                )
                if tool_id:
                    _, previous_label = self._claude_running_agents.get(agent_id, ("", agent_id))
                    label = str(result.get("description") or "").strip() or previous_label
                    self._claude_running_agents[agent_id] = (tool_id, label)
            elif isinstance(origin, dict) and origin.get("kind") == "task-notification" and isinstance(content, str):
                finished = _CLAUDE_AGENT_FINISHED_RE.match(content)
                if finished:
                    tool_id, _ = self._claude_running_agents.get(finished[1], ("", ""))
                    if tool_id == finished[2]:
                        del self._claude_running_agents[finished[1]]
            else:
                return
        else:
            return
        self.background_pending = len(self._claude_running_agents) + (self._claude_unidentified_agents or 0)
        self.background_agents_settled = self.background_pending == 0 and self._claude_unidentified_agents == 0

    def _attach_new_records(self, paths: Iterable[Path]) -> bool:
        for path in paths:
            if not self._matches_workdir(path):
                continue
            offset = self._start_offset(path)
            if offset is not None:
                self._attach(path, offset)
                return True
        return False

    def _discover(self) -> None:
        if self.provider == "gemini":
            # Снимок сессии переписывается целиком, поэтому смещение не нужно:
            # границу хода задаёт время сообщений при каждом чтении.
            for path in (*self._exact_paths(), *self._recent_paths()):
                if self._matches_workdir(path):
                    self._attach(path, 0)
                    return
            return
        if self._attach_new_records(self._exact_paths()):
            return
        # Тред мог уехать в другой журнал: CLI умеет продолжить его новым файлом.
        self._attach_new_records(self._recent_paths())

    def agy_transcript_tail(self) -> Optional[TranscriptLocator]:
        """Смещение перед отправкой запроса в уже известный разговор agy."""
        for path in self._exact_paths():
            try:
                return TranscriptLocator(self.provider, str(path.resolve()), path.stat().st_size, self.session_id)
            except OSError:
                continue
        return None

    def _handle_claude(self, record: dict[str, Any]) -> None:
        event_type = str(record.get("type") or "").strip()
        self._update_claude_background_agents(record)
        if event_type in {"user", "assistant", "system", "progress"}:
            self.recognized = True
        if event_type in {"user", "assistant", "progress"}:
            self.has_claude_turn_activity = True
        if event_type in {"user", "assistant"}:
            self.complete = False
        self.activity_at = _event_timestamp(record.get("timestamp"))
        if event_type == "assistant":
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            content = message.get("content")
            text = _content_text(content)
            thinking = _content_thinking(content)
            if text:
                self.latest_assistant_text = text
            if thinking:
                self.latest_thinking_text = thinking
            elif text:
                # Новая реплика без заметок: старые заметки к ней уже не относятся.
                self.latest_thinking_text = ""
        elif event_type == "system" and str(record.get("subtype") or "").strip() == "turn_duration":
            self.complete = True
        if self._claude_stream is not None and event_type:
            self._activity.extend(
                (event.kind, event.text)
                for event in self._claude_stream.feed_record(record)
                if event.text and event.kind in {"tool_event", "progress", "failed"}
            )

    def _record_tool_call(self, call_id: Any, name: Any, arguments: Any) -> None:
        label = _tool_label(name, arguments)
        if call_id:
            self._tool_labels[str(call_id)] = label
        self._activity.append(("tool_event", label))

    def _record_tool_result(self, call_id: Any, name: Any, output: Any, *, failed: bool = False) -> None:
        label = self._tool_labels.pop(str(call_id), "") or str(name or "tool")
        self._activity.append(("tool_event", _tool_result_text(
            label, detail=_tool_result_detail(output), is_error=failed,
        )))

    def _handle_codex(self, record: dict[str, Any]) -> None:
        record_type = str(record.get("type") or "").strip()
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if record_type == "response_item":
            item_type = str(payload.get("type") or "").strip()
            role = str(payload.get("role") or "").strip()
            if item_type == "message" and role in {"user", "assistant"}:
                self.complete = False
            if item_type == "message" and role == "user":
                text = _codex_message_text(payload.get("content"))
                if text:
                    self._turn_user_text = text
                return
            if item_type in {"function_call", "custom_tool_call"}:
                arguments = _tool_arguments(payload.get("arguments"))
                self._record_tool_call(payload.get("call_id"), payload.get("name"), arguments)
            elif item_type in {"function_call_output", "custom_tool_call_output"}:
                self._record_tool_result(payload.get("call_id"), None, payload.get("output"))
            elif item_type == "reasoning":
                summary = payload.get("summary")
                if isinstance(summary, list):
                    for part in summary:
                        if isinstance(part, dict) and part.get("text"):
                            self._activity.append(("thinking", str(part["text"])))
            if item_type != "message" or role != "assistant":
                return
            text = "\n".join(
                str(item.get("text") or "").strip()
                for item in payload.get("content", [])
                if isinstance(item, dict)
                and str(item.get("type") or "").strip() == "output_text"
                and str(item.get("text") or "").strip()
            )
            if text:
                self.recognized = True
                self.activity_at = _event_timestamp(record.get("timestamp"))
                self.latest_assistant_text = text
            return
        if record_type != "event_msg":
            return
        event_type = str(payload.get("type") or "").strip()
        if event_type in {"user_message", "agent_message", "task_started", "task_complete", "token_count"}:
            self.recognized = True
        self.activity_at = _event_timestamp(record.get("timestamp"))
        if event_type in {"task_started", "user_message", "agent_message"}:
            self.complete = False
        if event_type == "task_started":
            self.terminal_error = ""
            self.retry_prompt = ""
            self._turn_user_text = ""
            self._activity.append(("progress", "Codex turn started"))
        elif event_type == "user_message":
            text = str(payload.get("message") or "").strip()
            if text:
                self._turn_user_text = text
        elif event_type == "item_completed":
            item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
            update_codex_subagents(self._subagents, item)
            if str(item.get("type") or "").strip() == "UserMessage":
                text = _codex_message_text(item.get("content"))
                if text:
                    self._turn_user_text = text
        elif event_type == "sub_agent_activity":
            update_codex_subagents(self._subagents, payload)
        elif event_type == "agent_message":
            text = str(payload.get("message") or "").strip()
            if text:
                self.latest_assistant_text = text
        elif event_type == "task_complete":
            # Перегрузка модели приходит сюда: last_agent_message пустой, а текст
            # лежит в error.message. Раньше ход закрывался прошлым комментарием,
            # и эта строка до бота не доходила.
            error_message = _codex_error_message(payload)
            text = str(payload.get("last_agent_message") or "").strip()
            if error_message:
                self.latest_assistant_text = error_message
                self.terminal_error = error_message
                self.retry_prompt = str(self._turn_user_text or "").strip()
                self._activity.append(("failed", error_message))
            else:
                self.terminal_error = ""
                self.retry_prompt = ""
                if text:
                    self.latest_assistant_text = text
            self._turn_user_text = ""
            self.complete = True

    def _handle_grok(self, record: dict[str, Any]) -> None:
        params = record.get("params") if isinstance(record.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        event_type = str(update.get("sessionUpdate") or "").strip()
        if record.get("method") == "_x.ai/session/update":
            attempt_id = update.get("attempt_id")
            agent_id = update.get("subagent_id")
            if isinstance(agent_id, str) and agent_id and isinstance(attempt_id, str):
                key = f"{agent_id}:{attempt_id}"
                if event_type == "subagent_spawned":
                    self._subagents[key] = str(update.get("description") or update.get("subagent_type") or agent_id)
                elif event_type == "subagent_finished":
                    self._subagents.pop(key, None)
        if event_type:
            self.recognized = True
        self.activity_at = _event_timestamp(record.get("timestamp"))
        if event_type in {"user_message", "user_message_chunk", "agent_message_chunk", "tool_call"}:
            self.complete = False
        if event_type == "tool_call":
            self._record_tool_call(update.get("toolCallId"), update.get("title"), update.get("rawInput"))
        elif event_type == "tool_call_update" and update.get("status") in {"completed", "failed"}:
            self._record_tool_result(
                update.get("toolCallId"), update.get("title"), update.get("rawOutput") or update.get("content"),
                failed=update.get("status") == "failed",
            )
        elif event_type == "agent_message_chunk":
            text = _content_text(update.get("content"), strip=False)
            if text:
                metadata = update.get("_meta") if isinstance(update.get("_meta"), dict) else params.get("_meta")
                metadata = metadata if isinstance(metadata, dict) else {}
                stream_key = str(metadata.get("streamStartMs") or metadata.get("promptId") or "default")
                if stream_key != self._grok_stream_key:
                    self._grok_stream_key = stream_key
                    self._grok_stream_chunks = []
                self._grok_stream_chunks.append(text)
                self.latest_assistant_text = "".join(self._grok_stream_chunks).strip()
        elif event_type == "turn_completed":
            self.complete = True

    def _handle_qwen(self, record: dict[str, Any]) -> None:
        event_type = str(record.get("type") or "").strip()
        if event_type in {"user", "assistant", "system", "tool_result"}:
            self.recognized = True
        self.activity_at = _event_timestamp(record.get("timestamp"))
        if event_type in {"user", "assistant", "tool_result"}:
            self.complete = False
        if event_type not in {"assistant", "tool_result"}:
            return
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        parts = message.get("parts")
        if not isinstance(parts, list):
            return
        texts: list[str] = []
        called_tool = False
        for part in parts:
            if not isinstance(part, dict):
                continue
            response = part.get("functionResponse")
            if isinstance(response, dict):
                output = response.get("response")
                failed = isinstance(output, dict) and bool(output.get("error"))
                self._record_tool_result(response.get("id"), response.get("name"), output, failed=failed)
                continue
            if event_type != "assistant":
                continue
            call = part.get("functionCall")
            if isinstance(call, dict):
                called_tool = True
                self._record_tool_call(call.get("id"), call.get("name"), call.get("args"))
                continue
            # thought=true — внутренние рассуждения модели, в ответ пользователю они не идут.
            if part.get("thought"):
                if part.get("text"):
                    self._activity.append(("thinking", str(part["text"])))
                continue
            text = str(part.get("text") or "").strip()
            if text:
                texts.append(text)
        text = "\n".join(texts)
        if not text:
            return
        self.latest_assistant_text = text
        # Отдельной записи о конце хода qwen не пишет: ход закончен, когда модель
        # ответила текстом и не позвала инструмент.
        if not called_tool:
            self.complete = True

    def _handle_kimi(self, record: dict[str, Any]) -> None:
        """Kimi journals a turn as prompt -> loop events -> turn.ended.

        Assistant text never arrives as one record: each step emits its blocks as
        separate `content.part` events, so the parts of the running step are joined
        back together on every poll.
        """
        record_type = str(record.get("type") or "").strip()
        if record_type in {"turn.prompt", "context.append_message", "context.append_loop_event", "turn.ended"}:
            self.recognized = True
        self.activity_at = _kimi_activity(record.get("time"))

        if record_type in {"turn.prompt", "context.append_message", "context.append_loop_event"}:
            self.complete = False
        if record_type == "turn.ended":
            self.complete = True
            return

        if record_type == "context.append_message":
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            if str(message.get("role") or "").strip() != "assistant":
                return
            text = _content_text(message.get("content"))
            if text:
                self.latest_assistant_text = text
            return

        if record_type != "context.append_loop_event":
            return
        event = record.get("event") if isinstance(record.get("event"), dict) else {}
        event_type = str(event.get("type") or "").strip()
        if event_type == "step.begin":
            self._kimi_step_parts = []
        elif event_type == "tool.call":
            self._record_tool_call(event.get("toolCallId"), event.get("name"), event.get("args"))
        elif event_type == "tool.result":
            result = event.get("result")
            failed = isinstance(result, dict) and bool(result.get("isError"))
            self._record_tool_result(event.get("toolCallId"), None, result, failed=failed)
        elif event_type == "content.part":
            part = event.get("part")
            if isinstance(part, dict) and part.get("type") == "thinking":
                thinking = _content_thinking(part)
                if thinking:
                    self._activity.append(("thinking", thinking))
            text = _content_text([part]) if isinstance(part, dict) else ""
            if not text:
                return
            self._kimi_step_parts.append(text)
            self.latest_assistant_text = "\n".join(self._kimi_step_parts).strip()

    def _handle_record(self, record: dict[str, Any]) -> None:
        if self.provider == "claude":
            self._handle_claude(record)
        elif self.provider == "codex":
            self._handle_codex(record)
        elif self.provider == "qwen":
            self._handle_qwen(record)
        elif self.provider == "grok":
            self._handle_grok(record)
        elif self.provider == "kimi":
            self._handle_kimi(record)
        elif self.provider == "agy":
            record_type = record.get("type")
            if record_type == "USER_INPUT":
                self.recognized = True
                self.has_agy_turn_activity = True
                self.activity_at = _event_timestamp(record.get("created_at"))
                self.latest_assistant_text = ""
            elif record.get("source") == "MODEL" and record_type == "PLANNER_RESPONSE":
                self.recognized = True
                self.has_agy_turn_activity = True
                self.activity_at = _event_timestamp(record.get("created_at"))
                if record.get("status") == "DONE":
                    text = record.get("content")
                    if isinstance(text, str) and text.strip():
                        self.latest_assistant_text = text.strip()

    def _read_gemini_snapshot(self) -> None:
        """Перечитывает файл сессии gemini целиком.

        В отличие от остальных CLI, gemini не дописывает журнал, а каждый раз
        переписывает его заново, поэтому байтовый курсор неприменим: сообщения
        текущего запроса каждый раз отбираются заново по времени старта.
        """
        if self.locator is None:
            return
        path = Path(self.locator.path)
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            logger.debug("structured transcript read failed path=%s", path, exc_info=True)
            return
        if not raw:
            return
        try:
            payload = loads_safe(raw, strict_first=True)
        except Exception:
            # Файл переписывается целиком, поэтому в момент записи бывает неполным.
            logger.debug("gemini session snapshot is not readable path=%s", path, exc_info=True)
            return
        messages = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(messages, list):
            return
        # Границей служит время старта запроса; сообщения без времени считаем прошлыми.
        start = -1
        for index, item in enumerate(messages):
            if not isinstance(item, dict):
                continue
            stamp = item.get("timestamp")
            if (_event_timestamp(stamp) if stamp else 0.0) < self.started_at:
                start = index
        self.recognized = True
        turn_end: tuple[str, str] = ("", "")
        for index, item in enumerate(messages[start + 1:], start + 1):
            if not isinstance(item, dict):
                continue
            self.activity_at = _event_timestamp(item.get("timestamp"))
            item_type = str(item.get("type") or "").strip()
            item_id = str(item.get("id") or index)
            if item_type == "error":
                self._record_gemini_activity(item_id, "failed", _content_text(item.get("content")))
            if item_type != "gemini":
                if item_type == "user":
                    turn_end = ("", "")
                continue
            for thought in item.get("thoughts") or []:
                if isinstance(thought, dict):
                    self._record_gemini_activity(
                        item_id, "thinking", str(thought.get("description") or thought.get("subject") or ""),
                    )
            text = _content_text(item.get("content"))
            self._record_gemini_activity(item_id, "assistant_text", text)
            for index_in_item, call in enumerate(item.get("toolCalls") or []):
                if not isinstance(call, dict):
                    continue
                call_id = f"{item_id}:{call.get('id') or index_in_item}"
                label = _tool_label(call.get("name"), call.get("args"))
                self._record_gemini_activity(call_id, "tool_event", label)
                status = str(call.get("status") or "").lower()
                if status in {"success", "completed", "error", "failed", "cancelled"}:
                    result = _tool_result_text(
                        label, detail=_tool_result_detail(call.get("resultDisplay") or call.get("result") or call),
                        is_error=status in {"error", "failed", "cancelled"},
                    )
                    self._record_gemini_activity(call_id, "tool_event", result)
            if not text:
                continue
            self.latest_assistant_text = text
            turn_end = ("", "") if item.get("toolCalls") else (str(item.get("id") or ""), text)
        # Записи о конце хода в снимке нет, а вызовы инструментов дописываются в
        # то же сообщение следом за текстом: ход закончен, когда последний ответ
        # модели не изменился между чтениями и инструментов в нём так и нет.
        self.complete = bool(turn_end[1] and turn_end == self._gemini_turn_end)
        self._gemini_turn_end = turn_end

    def _record_gemini_activity(self, item_id: str, kind: str, text: str) -> None:
        key = (item_id, kind, text)
        if text and key not in self._gemini_seen:
            self._gemini_seen.add(key)
            self._activity.append((kind, text))

    def _read_new_records(self, end_offset: int | None = None) -> None:
        if self.locator is None:
            return
        path = Path(self.locator.path)
        try:
            size = path.stat().st_size
            if self.cursor > size:
                self.cursor = self.locator.start_offset if self.locator.start_offset <= size else 0
            with path.open("rb") as handle:
                handle.seek(self.cursor)
                data = handle.read() if end_offset is None else handle.read(max(0, end_offset - self.cursor))
        except OSError:
            logger.debug("structured transcript read failed path=%s", path, exc_info=True)
            return
        if not data:
            return

        consumed = 0
        lines = data.splitlines(keepends=True)
        for index, raw_line in enumerate(lines):
            terminated = raw_line.endswith((b"\n", b"\r"))
            try:
                text = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError:
                if index == len(lines) - 1 and not terminated:
                    break
                logger.debug("structured transcript line decode failed path=%s", path)
                consumed += len(raw_line)
                continue
            if not text:
                consumed += len(raw_line)
                continue
            try:
                record = loads_safe(text, strict_first=True)
            except Exception:
                if index == len(lines) - 1 and not terminated:
                    break
                logger.debug("structured transcript JSONL record skipped path=%s", path, exc_info=True)
                consumed += len(raw_line)
                continue
            consumed += len(raw_line)
            if isinstance(record, dict):
                previous_text = self.latest_assistant_text
                previous_thinking = self.latest_thinking_text
                self._handle_record(record)
                if self.latest_thinking_text and self.latest_thinking_text != previous_thinking:
                    self._activity.append(("thinking", self.latest_thinking_text))
                if self.latest_assistant_text and self.latest_assistant_text != previous_text and not self.terminal_error:
                    self._activity.append(("assistant_text", self.latest_assistant_text))
        self.cursor += consumed

    def get_all_relevant_paths(self) -> list[str]:
        """Return paths to all transcripts that should be considered for liveness.

        For Claude this includes the main session JSONL plus any subagent
        transcripts under <session_id>/subagents/*.jsonl. For Kimi it includes
        every agents/*/wire.jsonl of the same session. Used to prevent
        quiet-timeout while background/sub-agents are still writing.
        """
        paths: list[str] = []
        if self.locator and self.locator.path:
            paths.append(self.locator.path)

        if self.provider == "kimi" and self.locator and self.locator.path:
            agents_dir = Path(self.locator.path).resolve().parent.parent
            if agents_dir.name == "agents" and agents_dir.is_dir():
                for wire in sorted(agents_dir.glob("*/wire.jsonl")):
                    resolved = str(wire.resolve())
                    if resolved not in paths:
                        paths.append(resolved)
            return paths

        if self.provider != "claude" or not self.session_id:
            return paths

        try:
            if not self.root.is_dir():
                return paths

            session = self.session_id
            # Try to locate the subagents directory relative to a known main transcript
            sub_dirs: list[Path] = []
            for main_p in self.root.rglob(f"{session}.jsonl"):
                cand = main_p.parent / session / "subagents"
                if cand.is_dir():
                    sub_dirs.append(cand)

            if not sub_dirs:
                # Fallback: search for subagents dir directly (works even if main .jsonl not indexed yet)
                for cand in self.root.glob(f"**/{session}/subagents"):
                    if cand.is_dir():
                        sub_dirs.append(cand)

            for sub_dir in sub_dirs:
                for sub_file in sorted(sub_dir.glob("*.jsonl")):
                    sp = str(sub_file.resolve())
                    if sp not in paths:
                        paths.append(sp)
        except Exception:
            logger.debug("get_all_relevant_paths failed to collect subagent transcripts", exc_info=True)

        return paths

    def poll(self, *, replay_end: int | None = None) -> TranscriptPollResult:
        if self.provider not in _SUPPORTED_PROVIDERS:
            return TranscriptPollResult()
        self._activity.clear()
        if self.locator is None:
            self._discover()
        replayed_activity = ()
        if self.provider == "gemini":
            self._read_gemini_snapshot()
        else:
            if replay_end is not None:
                self._read_new_records(replay_end)
                replayed_activity = tuple(self._activity[-MAX_TICKS_PER_SESSION:])
                self._activity.clear()
            self._read_new_records()
        return TranscriptPollResult(
            assistant_text=self.latest_assistant_text,
            complete=self.complete,
            available=self.locator is not None,
            recognized=self.recognized,
            activity_at=self.activity_at,
            session_id=self.session_id if self.locator is not None else "",
            locator=self.locator,
            terminal_error=self.terminal_error,
            retry_prompt=self.retry_prompt,
            thinking_text=self.latest_thinking_text,
            background_pending=self.background_pending,
            background_agents_settled=self.background_agents_settled,
            activity=tuple(self._activity),
            replayed_activity=replayed_activity,
            subagent_labels=(
                tuple(label for _, label in self._claude_running_agents.values()) if self.provider == "claude"
                else tuple(self._subagents.values())
            ),
        )
