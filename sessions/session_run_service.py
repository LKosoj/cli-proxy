import asyncio
import hashlib
import logging
import re
import time
import uuid
from collections.abc import Mapping
from typing import List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter

from app.services.assistant_preview_service import (
    ASSISTANT_PREVIEW_TIMER_REFRESH_INTERVAL_SEC,
    AssistantPreviewRateLimiter,
    assistant_preview_enabled,
    assistant_preview_supported_dest,
    watch_session_assistant_preview,
)
from app.services.cli_backends import acp_backend
from app.services.cli_backends.terminal_screen import DEFAULT_HEIGHT
from app.services.cli_backends.tmux_backend import _RECOVERY_DEST_KEYS, TmuxExecutionBackend, TmuxRecoveryRequest
from app.services.input_dispatch_models import DIRECT_TMUX_DEST_KEY, QueuedInputBlocked
from app.services.logging_service import bind_session_log_context

from app.services.runtime_progress_service import clear_runtime_progress, emit_runtime_progress
from app.services.task_bearing_cli_hook_service import get_task_bearing_cli_hook_service
from app.services.session_tick_history_store import clear_session_ticks
from app.services.state_repository import get_state_repository
from app.services.telegram_transport import TelegramEditOutcome
from session import (
    consume_session_cli_switch_notice_text,
    get_session_execution_backend,
    session_runtime_uid,
    switch_session_active_cli_if_needed,
)
from sessions.conversation_scope import ConversationScope
from sessions.queue_item import normalize_queue_item
from sessions.session_state_access import (
    get_active_mode,
    get_orchestrator_pending_input,
    is_orchestrator_enabled,
    set_orchestrator_last_mode_id,
    set_orchestrator_last_mode_output,
    set_orchestrator_pending_input,
)
from app.services.core_orchestration_service import CoreOrchestrationService
from app.services.final_output_delivery import clear_final_output_delivery_guard
from i18n import t
from utils.lang import resolve_user_lang
from utils.text import build_preview, strip_ansi

_SESSION_TASK_MODE_ID = "__session__"
_QUEUE_TASK_NAME = "dispatch_queued_input"
# Вариант меню CLI: одна цифра, необязательный курсор TUI или чекбокс слева/справа.
_CHOICE_OPTION_RE = re.compile(r'^(?:[❯▶►▌»]\s*)?(?:☐\s*)?([1-9])[\.\)]\s+(?:\[[ xX]\]\s+)?(\S.*)$')
# В Antigravity CLI курсор выбора — обычный символ «>», допустим только при футере agy.
_AGY_CHOICE_OPTION_RE = re.compile(r'^(?:[❯▶►▌»>]\s*)?(?:☐\s*)?([1-9])[\.\)]\s+(?:\[[ xX]\]\s+)?(\S.*)$')
# Подтверждение ответов Claude: «y. Submit answers» / «n. Cancel», не цифры.
_CONFIRM_OPTION_RE = re.compile(r'^(?:[❯▶►▌»]\s*)?([yn])[\.\)]\s+(\S.*)$', re.IGNORECASE)
# Курсор выбора на строке варианта — признак настоящего меню, а не текста агента.
_CHOICE_CURSOR_RE = re.compile(r'^[ \t]*(?:[❯▶►▌»][ \t]*(?:☐[ \t]*)?|☐[ \t]*)[1-9][\.\)][ \t]', re.M)
_MULTI_SELECT_FOOTER_RE = re.compile(
    r"^[ \t]*(Select with numbers \[[\d-]+\]\s+\(comma-\s+or\s+space-separated\s+for\s+several\)\."
    r"\s+Then\s+Enter\s+to\s+(?:Next|submit)(?:,\s+bare\s+Enter\s+for\s+defaults,)?"
    r"\s+or\s+Escape\s+to\s+cancel:)[ \t]*[\d, ]*\s*\Z",
    re.IGNORECASE | re.MULTILINE,
)
_AGY_SINGLE_SELECT_FOOTER_RE = re.compile(
    r"^[ \t]*(↑/↓\s+Navigate\s*·(?:[^\n]*·)?\s*enter\s+(?:Select|Submit(?:\s+All)?)(?:\s*·[^\n]*)?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_AGY_MULTI_SELECT_FOOTER_RE = re.compile(
    r"^[ \t]*(↑/↓\s+Navigate\s*·(?:[^\n]*·)?\s*space\s+Toggle\s*·(?:[^\n]*·)?\s*enter\s+Submit(?:\s+All)?"
    r"(?:\s*·[^\n]*)?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_OTHER_OPTION_LABELS = frozenset({"other", "write-in", "write-in..."})
_CHOICE_QUESTION_MAX_LINES = 12
# «Running… (42s · timeout 10m)» и «(6s · timeout 10m)» перерисовываются
# каждую секунду. Точка посередине у Claude — «·», у Codex — «•».
_CHOICE_STATUS_TIMER_RE = re.compile(r"\(\d+(?:m\s+\d+)?s\s*[·•]")
_log = logging.getLogger(__name__)
# Telegram принимает callback_data не длиннее 64 байт.
_CLI_RETRY_CALLBACK_LIMIT = 64
_CLI_CAPACITY_RETRY_DELAY_SEC = 60.0
_ACP_ACTIVE_TURNS_NAMESPACE = "_acp_active_turns"
_ACP_CONTINUE_PROMPT = "продолжи"
# Ошибки, после которых тот же запрос имеет смысл отправить ещё раз.
_CLI_RETRYABLE_ERROR_PARTS = (
    "at capacity",
    "try a different model",
    "try again later",
    "capacity unavailable",
    "flex capacity",
)


def _is_agy_choice_footer(line: str) -> bool:
    """Строка подсказок навигации в вопросе Antigravity CLI."""

    return (
        _AGY_SINGLE_SELECT_FOOTER_RE.match(line) is not None
        or _AGY_MULTI_SELECT_FOOTER_RE.match(line) is not None
    )


def _is_choice_submit_footer(line: str) -> bool:
    """Подсказка TUI «введите номер и Enter», а не пункт меню."""

    lowered = line.strip().lower()
    if not lowered:
        return False
    return (
        lowered.startswith("select with numbers [")
        or lowered.startswith("enter to submit")
        or lowered.startswith("enter selection [")
        or _is_agy_choice_footer(line)
    )


def _is_choice_trailing_hint(line: str) -> bool:
    """Строка горячих клавиш под футером меню выбора Claude."""

    lowered = line.strip().lower()
    if lowered == "esc to cancel" or lowered.startswith(("esc to cancel ·", "esc to cancel •")):
        return True
    # Новый кадр пишет «ctrl+x … · esc to cancel», старый — наоборот.
    return "ctrl+x" in lowered and lowered.endswith("esc to cancel")


def _strip_choice_trailing_hints(lines: List[str]) -> List[str]:
    trimmed = list(lines)
    while trimmed and _is_choice_trailing_hint(trimmed[-1]):
        trimmed.pop()
        while trimmed and not trimmed[-1].strip():
            trimmed.pop()
    return trimmed


def _answer_confirm_lines(text: str) -> List[str]:
    lines = _strip_choice_trailing_hints(text.strip().splitlines())
    if lines and lines[-1].strip().lower() == "enter y/n:":
        lines.pop()
        if lines and lines[-1].strip().lower() == "answer y or n.":
            lines.pop()
    return lines


def _confirm_option_label(line: str) -> str:
    return line.strip().lower().lstrip("❯▶►▌»").lstrip()


def _is_fully_answered_questions_line(line: str) -> bool:
    """Строка «Questions: А (answered), Б (answered)»: каждый пункт уже выбран."""

    stripped = line.strip()
    if not stripped.lower().startswith("questions:"):
        return False
    headers = [part.strip() for part in stripped.split(":", 1)[1].split(",") if part.strip()]
    return bool(headers) and all(part.lower().endswith("(answered)") for part in headers)


def _has_marked_review_selection(lines: List[str]) -> bool:
    """Старый экран сверки: после «Review your answers» есть «→ выбранный ответ»."""

    seen_review = False
    for line in lines:
        if line.strip().lower() == "review your answers":
            seen_review = True
            continue
        if seen_review and re.match(r"→[ \t]+\S", line.strip()):
            return True
    return False


def _submit_answers_footer(lines: List[str]) -> bool:
    return (
        len(lines) >= 2
        and _confirm_option_label(lines[-2]) == "y. submit answers"
        and _confirm_option_label(lines[-1]) == "n. cancel"
    )


def _is_answer_confirm(text: str) -> bool:
    """Экран Claude «подтвердите ответы»: y/n под заголовком сверки.

    Другой вопрос «Do you trust this folder?» тоже кончается на Enter y/n,
    но это не сверка ответов, и его сюда не берём.
    """

    lines = _answer_confirm_lines(str(text or "").lower())
    if not _submit_answers_footer(lines):
        return False
    head = lines[:-2]
    return any(
        line.strip() in {"review your answers", "ready to submit your answers?"}
        for line in head
    ) or any(_is_fully_answered_questions_line(line) for line in head)


def _is_claude_selected_answer_review(text: str) -> bool:
    """Ответы уже выбраны, Claude ждёт только y или n. Такой экран подтверждаем сами.

    Старый кадр показывает «Review your answers» и «→ ответ».
    Новый кадр Claude Code помечает каждый пункт «(answered)» и стрелку не рисует.
    Экран без выбранных ответов («Ready to submit?») остаётся кнопками.
    """

    lines = _answer_confirm_lines(str(text or ""))
    if not _submit_answers_footer(lines):
        return False
    head = lines[:-2]
    return _has_marked_review_selection(head) or any(
        _is_fully_answered_questions_line(line) for line in head
    )


def _parse_answer_confirm(text: str) -> Tuple[str, List[str]]:
    """Вопрос — сверка ответов. Кнопки — отправить или отменить."""

    lines = _answer_confirm_lines(text)
    opts = [
        f"{match.group(1).lower()}. {match.group(2).strip()}"
        for line in lines[-2:]
        if (match := _CONFIRM_OPTION_RE.match(line.strip()))
    ]
    q_lines = lines[:-2]
    review_at = next(
        (idx for idx in reversed(range(len(q_lines))) if q_lines[idx].strip().lower() == "review your answers"),
        None,
    )
    if review_at is not None:
        q_lines = q_lines[review_at:]
    else:
        tail: List[str] = []
        for line in reversed(q_lines):
            if not line.strip() or len(tail) >= _CHOICE_QUESTION_MAX_LINES:
                break
            tail.append(line)
        q_lines = list(reversed(tail))
    q_lines = [line for line in q_lines if not _is_volatile_choice_status_line(line)]
    question = "\n".join(q_lines).strip() or "Ready to submit your answers?"
    return question, opts


def _is_volatile_choice_status_line(line: str) -> bool:
    """Строка статуса TUI с живым таймером, а не текст вопроса.

    Команда на экране Claude начинается с «>» и остаётся частью вопроса.
    """

    stripped = line.strip()
    if not stripped or stripped.startswith(">"):
        return False
    return _CHOICE_STATUS_TIMER_RE.search(stripped) is not None


def cli_terminal_error_is_retryable(message: str) -> bool:
    """Перегрузка модели и похожие временные отказы Codex."""

    lowered = str(message or "").lower()
    return any(part in lowered for part in _CLI_RETRYABLE_ERROR_PARTS)


class SessionRunService:
    def __init__(
        self,
        *,
        bot_app,
        persist_sessions,
        persist_session=None,
        mode_tasks_list,
        mode_tasks_create,
        mode_tasks_track=None,
        log_cli_dialog,
        reset_session_fields_like_sessions_reset,
    ):
        self.bot_app = bot_app
        self._persist_sessions = persist_sessions
        self._persist_session = persist_session
        self._mode_tasks_list = mode_tasks_list
        self._mode_tasks_create = mode_tasks_create
        self._mode_tasks_track = mode_tasks_track
        self._log_cli_dialog = log_cli_dialog
        self._reset_session_fields_like_sessions_reset = reset_session_fields_like_sessions_reset
        self._core_orchestration: Optional[CoreOrchestrationService] = None
        self._assistant_preview_rate_limiter = AssistantPreviewRateLimiter()

    def _get_core_orchestration(self) -> CoreOrchestrationService:
        if self._core_orchestration is None:
            adv_orch = getattr(self.bot_app, "advanced_orchestrator_service", None)
            if adv_orch is None:
                from app.services.advanced_orchestrator_service import AdvancedOrchestratorService
                adv_orch = AdvancedOrchestratorService()
            self._core_orchestration = CoreOrchestrationService(advanced_orchestrator=adv_orch)
        return self._core_orchestration

    def _is_shutting_down(self) -> bool:
        return bool(getattr(self.bot_app, "_shutdown_in_progress", False))

    def _dest_lang(self, dest) -> str:
        try:
            return resolve_user_lang(self.bot_app.config, chat_id=dest.get("chat_id"))
        except Exception:
            return "ru"

    def _safe_create_task(self, coro, *, label: str) -> Optional[asyncio.Task]:
        if self._is_shutting_down():
            try:
                coro.close()
            except Exception:
                _log.exception(
                    "best_effort_cleanup: failed to close coroutine during shutdown operation=%s",
                    label,
                )
            _log.info("skip task scheduling during shutdown: %s", label)
            return None
        try:
            loop = asyncio.get_running_loop()
            if loop.is_closed():
                try:
                    coro.close()
                except Exception:
                    _log.exception(
                        "best_effort_cleanup: failed to close coroutine for closed event loop operation=%s",
                        label,
                    )
                _log.warning("event loop is closed; skip scheduling task: %s", label)
                return None
            return loop.create_task(coro)
        except Exception:
            try:
                coro.close()
            except Exception:
                _log.exception(
                    "best_effort_cleanup: failed to close coroutine after scheduling failure operation=%s",
                    label,
                )
            _log.exception("failed to schedule task: %s", label)
            return None

    def _persist_for_session(self, session, *, fallback_chat_id: Optional[int] = None) -> None:
        callback = self._persist_session
        if callable(callback):
            session_id = str(getattr(session, "id", "") or "").strip()
            chat_id = getattr(session, "chat_id", None)
            if chat_id is None:
                chat_id = fallback_chat_id
            if session_id and chat_id is not None:
                try:
                    if bool(callback(int(chat_id), session_id)):
                        return
                except Exception as e:
                    logging.exception(f"tool failed {str(e)}")
        self._persist_sessions()

    def _track_session_task(self, session, *, name: str) -> None:
        tracker = self._mode_tasks_track
        if not callable(tracker):
            return
        try:
            tracker(
                session_id=session_runtime_uid(session),
                mode_id=_SESSION_TASK_MODE_ID,
                name=name,
            )
        except Exception:
            logging.exception(
                "failed to track session task session=%s name=%s",
                getattr(session, "id", "?"),
                name,
            )

    def start_session_task(self, session, *, coro, name: str) -> bool:
        if self._is_shutting_down():
            try:
                coro.close()
            except Exception:
                logging.getLogger(__name__).exception("failed to close coroutine during shutdown: %s", name)
            logging.getLogger(__name__).info("skip session task scheduling during shutdown: %s", name)
            return False
        self._mode_tasks_create(
            session_id=session_runtime_uid(session),
            mode_id=_SESSION_TASK_MODE_ID,
            coro=coro,
            name=name,
        )
        return True

    def start_prompt_task(self, session, prompt: str, dest: dict, context, *, task_name: str = "run_prompt") -> bool:
        return self.start_session_task(
            session,
            coro=self.run_prompt(session, prompt, dest, context),
            name=task_name,
        )

    async def _run_capacity_retry(self, session, dest: dict, context) -> None:
        await asyncio.sleep(_CLI_CAPACITY_RETRY_DELAY_SEC)
        await self.run_prompt(session, "продолжи", dest, context, capacity_retry=True)

    def _recovery_dest(self, session, persisted_dest: Optional[dict]) -> dict:
        persisted = dict(persisted_dest or {})
        chat_id = persisted.get("chat_id")
        if chat_id is None:
            scope = getattr(session, "conversation_scope", None)
            chat_id = getattr(scope, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(session, "chat_id", None)
        base: dict = {"kind": "telegram"}
        builder = getattr(self.bot_app, "build_telegram_reply_dest", None)
        if chat_id is not None and callable(builder):
            base = builder(
                session,
                int(chat_id),
                user_id=persisted.get("user_id"),
                direct_messages_topic_id=persisted.get("direct_messages_topic_id"),
            )
        elif chat_id is not None:
            base["chat_id"] = int(chat_id)
        base.update(persisted)
        return base

    def _watch_idle_tmux(self, session, context) -> None:
        if self._is_shutting_down() or get_session_execution_backend(session) != "tmux":
            return
        task = getattr(session, "_tmux_output_watch_task", None)
        if task is not None and not task.done():
            return
        session._tmux_output_watch_task = self._safe_create_task(
            self._wait_for_tmux_output(session, context), label="tmux_output_watch",
        )

    async def _wait_for_tmux_output(self, session, context) -> None:
        self._track_session_task(session, name="tmux_output_watch")
        try:
            request = await TmuxExecutionBackend().wait_for_output(session)
            if request is not None and not self._is_shutting_down() and not session.busy:
                manager = getattr(self.bot_app, "manager", None)
                if manager is not None and manager.get(session.chat_id, session.id) is not session:
                    return
                self._start_tmux_recovery(session, request, context)
        except Exception:
            _log.exception("tmux output watch failed session=%s", getattr(session, "id", "?"))

    async def recover_tmux_sessions(self, context) -> int:
        manager = getattr(self.bot_app, "manager", None)
        sessions_by_chat = getattr(manager, "sessions_by_chat", None)
        if not isinstance(sessions_by_chat, dict):
            return 0
        recovered = 0
        seen: set[int] = set()
        for sessions in sessions_by_chat.values():
            if not isinstance(sessions, dict):
                continue
            for session in sessions.values():
                if id(session) in seen:
                    continue
                seen.add(id(session))
                if get_session_execution_backend(session) != "tmux":
                    continue
                request_id = str(getattr(session, "_tmux_recovery_request_id", "") or "").strip()
                if request_id:
                    continue
                backend = TmuxExecutionBackend()
                try:
                    if not backend.has_recent_activity(session):
                        _log.info("tmux startup skipped inactive session=%s", getattr(session, "id", "?"))
                        continue
                    request = await backend.get_recovery_request(session)
                    if request is None:
                        # Свой запрос бот закрыл до перезапуска, но CLI в pane
                        # продолжает печатать — его вывод иначе потеряется.
                        request = await backend.build_observe_request(session, require_recent_activity=True)
                except Exception:
                    _log.exception("tmux startup reconciliation failed session=%s", getattr(session, "id", "?"))
                    continue
                if request is None:
                    self._watch_idle_tmux(session, context)
                    continue
                if self._start_tmux_recovery(session, request, context):
                    recovered += 1
        return recovered

    def _start_tmux_recovery(self, session, request: TmuxRecoveryRequest, context) -> bool:
        dest = self._recovery_dest(session, request.dest)
        if str(dest.get("kind") or "telegram").strip().lower() == "telegram" and dest.get("chat_id") is None:
            _log.error(
                "tmux recovery skipped: Telegram destination is missing session=%s request_id=%s",
                getattr(session, "id", "?"),
                request.request_id,
            )
            return False
        session._tmux_recovery_request_id = request.request_id
        session._active_execution_backend = "tmux"
        session.busy = True
        prompt = request.prompt or f"Recovered tmux request {request.request_id}"
        started = self.start_session_task(
            session,
            coro=self.run_prompt(
                session,
                prompt,
                dest,
                context,
                recovery_request=request,
            ),
            name=f"tmux_recovery:{request.request_id}",
        )
        if not started:
            session._tmux_recovery_request_id = None
            session._active_execution_backend = "none"
            session.busy = False
        return started

    def _acp_turns_repository(self):
        config = getattr(self.bot_app, "config", None)
        defaults = getattr(config, "defaults", None)
        state_path = getattr(defaults, "state_path", None)
        return get_state_repository(state_path) if state_path else None

    def _mark_acp_turn(self, session, dest: dict, *, active: bool) -> None:
        """Метка «ход acp идёт» переживает перезапуск бота: по ней шлём «продолжи»."""

        repo = self._acp_turns_repository()
        uid = session_runtime_uid(session)
        if repo is None or not uid:
            return
        entry = {key: dest.get(key) for key in _RECOVERY_DEST_KEYS if key in dest}

        def _update(bucket: dict) -> dict:
            if active:
                bucket[uid] = {"dest": entry, "started_at": time.time()}
            else:
                bucket.pop(uid, None)
            return bucket

        repo.update_namespace(_ACP_ACTIVE_TURNS_NAMESPACE, _update)

    async def recover_acp_turns(self, context) -> int:
        """После перезапуска продолжить ходы acp, прерванные выключением бота."""

        repo = self._acp_turns_repository()
        if repo is None:
            return 0
        pending = repo.read_namespace(_ACP_ACTIVE_TURNS_NAMESPACE)
        if not pending:
            return 0
        # Одна попытка на ход: при повторном падении «продолжи» не зацикливается.
        repo.write_namespace(_ACP_ACTIVE_TURNS_NAMESPACE, {})
        manager = getattr(self.bot_app, "manager", None)
        recovered = 0
        for uid, entry in pending.items():
            session = manager.get_by_uid(uid) if manager is not None else None
            if session is None or get_session_execution_backend(session) != "acp":
                _log.info("acp startup recovery skipped uid=%s: session missing or backend changed", uid)
                continue
            dest = self._recovery_dest(session, (entry or {}).get("dest") if isinstance(entry, dict) else None)
            if str(dest.get("kind") or "telegram").strip().lower() == "telegram" and dest.get("chat_id") is None:
                _log.error("acp startup recovery skipped uid=%s: Telegram destination is missing", uid)
                continue
            if self.start_prompt_task(session, _ACP_CONTINUE_PROMPT, dest, context, task_name="acp_recovery"):
                recovered += 1
        return recovered

    def _acp_ask_callback(self, session, dest: dict, context):
        """Вопрос агента — карточка в Telegram; ответ приходит через acp_backend.resolve_question."""

        async def _ask(question: acp_backend.AcpQuestion) -> Optional[str]:
            chat_id = dest.get("chat_id")
            if chat_id is None:
                _log.warning("acp question cancelled: no Telegram destination session=%s", session.id)
                return None
            qid = f"acp-{uuid.uuid4().hex[:12]}"
            pending_questions = self.bot_app.ui_state.pending_questions
            if question.multi_select:
                # _send_ask_question берёт флаг множественного выбора из прежней записи.
                pending_questions[qid] = {"tmux_multi_select": True}
            waiter = acp_backend.expect_answer(qid)
            try:
                await self.bot_app._send_ask_question(
                    context,
                    int(chat_id),
                    str(session.id),
                    qid,
                    question.question,
                    list(question.options),
                    allow_custom=question.allow_custom,
                    system_options=False,
                    message_thread_id=dest.get("message_thread_id"),
                )
                return await waiter
            finally:
                acp_backend.forget_answer(qid)
                if qid in pending_questions:
                    self.bot_app._clear_pending_question(qid)

        return _ask

    async def _detach_tmux_monitor(self, session) -> None:
        """Снять текущие задачи сессии, не трогая сам CLI в pane."""

        control = getattr(self.bot_app, "mode_session_control", None)
        cancel = getattr(control, "cancel_session", None)
        if not callable(cancel):
            return
        # Обычная отмена монитора шлёт Ctrl+C в pane, то есть прерывает работающий
        # CLI. Здесь прерывается только чтение вывода, поэтому взводим тот же флаг,
        # что и на выключении бота.
        setattr(session, "_preserve_tmux_on_shutdown", True)
        try:
            await cancel(session_id=session_runtime_uid(session), timeout_s=5.0)
        except Exception:
            _log.exception("tmux reread: task cancellation failed session=%s", getattr(session, "id", "?"))
        finally:
            setattr(session, "_preserve_tmux_on_shutdown", False)

    async def reread_tmux_output(self, session, context, *, include_existing: bool = False) -> str:
        """Переподключить чтение вывода tmux для сессии.

        Возвращает код результата: started / not_tmux / no_request / failed.
        """

        if get_session_execution_backend(session) != "tmux":
            return "not_tmux"
        backend = TmuxExecutionBackend()
        try:
            request = await backend.get_recovery_request(session)
            if request is None:
                # По ручной кнопке возвращаем и записанный ответ Claude.
                # После ответа на меню читаем только продолжение.
                if include_existing:
                    request = await backend.build_reread_request(session)
                else:
                    request = await backend.build_observe_request(session)
        except Exception:
            _log.exception("tmux reread: recovery request failed session=%s", getattr(session, "id", "?"))
            return "failed"
        if request is None:
            return "no_request"
        if include_existing:
            backend.record_input_activity(session)
        await self._detach_tmux_monitor(session)
        # Вопрос с кнопками отправляется один раз на кадр TUI: без сброса тот же
        # кадр после перечитывания будет молча подавлен как дубль.
        clear_pending = getattr(self.bot_app, "_clear_pending_questions", None)
        if callable(clear_pending):
            try:
                clear_pending(session_id=str(getattr(session, "id", "") or ""))
            except Exception:
                _log.exception("tmux reread: pending questions cleanup failed session=%s", getattr(session, "id", "?"))
        setattr(session, "_tmux_recovery_request_id", None)
        return "started" if self._start_tmux_recovery(session, request, context) else "failed"

    @classmethod
    def _is_cli_choice_question(cls, text: str) -> bool:
        if not text:
            return False
        # «Ready to submit your answers?» — подтверждение уже выбранных ответов.
        if _is_answer_confirm(text):
            return True
        # "esc to interrupt" / "shift+tab" — это индикатор работы и подсказка в
        # футере TUI, а не вопрос: по ним нельзя распознавать выбор.
        _, options = cls._parse_cli_choice_question(text)
        if len(options) < 2:
            return False
        # Нумерованный список сам по себе ничего не значит: его печатают и команды
        # (`find -printf '%T@ %p'`, `ls -l`), и сам агент в ответе. Меню TUI
        # отличают курсор выбора или чекбоксы.
        if _CHOICE_CURSOR_RE.search(text):
            return True
        lines = _strip_choice_trailing_hints([line for line in text.strip().splitlines() if line.strip()])
        return bool(
            (lines and _is_choice_submit_footer(lines[-1]))
            or any(_is_agy_choice_footer(line) for line in lines[-3:])
            or cls._tmux_multi_select_footer(text)
        )

    @staticmethod
    def _tmux_choice_question_id(session_key: str, question: str, options: List[str]) -> str:
        """Идентификатор вопроса по его содержимому: повтор того же кадра TUI
        даёт тот же id, поэтому одинаковые вопросы не отправляются дважды."""

        payload = "\x00".join([str(question), *[str(option) for option in options]])
        digest = hashlib.sha1(payload.encode("utf-8", errors="replace")).hexdigest()[:12]
        return f"tmux_choice_{session_key}_{digest}"

    @staticmethod
    def _claude_other_choice_number(text: str) -> str:
        """Номер служебной строки Claude «N. Other». Пустая строка — её нет."""

        if _is_answer_confirm(text):
            return ""
        for line in reversed(str(text or "").splitlines()):
            match = _AGY_CHOICE_OPTION_RE.match(line.strip())
            if match and match.group(2).strip().casefold() in _OTHER_OPTION_LABELS:
                return match.group(1)
            if match and match.group(1) == "1":
                break
        return ""

    @staticmethod
    def _tmux_multi_select_footer(text: str) -> str:
        trimmed = "\n".join(_strip_choice_trailing_hints(str(text or "").strip().splitlines()))
        match = _MULTI_SELECT_FOOTER_RE.search(trimmed)
        if match:
            return " ".join(match.group(1).split())
        agy_match = _AGY_MULTI_SELECT_FOOTER_RE.search(text)
        return " ".join(agy_match.group(1).split()) if agy_match else ""

    @staticmethod
    def _choice_preview_text(
        question: str, options: List[str], other_number: str = "", multi_select_footer: str = "",
    ) -> str:
        """Текст меню для повторного разбора: Other остаётся строкой, не кнопкой.

        Без этой строки номер «Chat about this» перестаёт идти по порядку,
        и повторный разбор выбрасывает пункт.
        """

        rows = [str(opt) for opt in options]
        number = str(other_number or "").strip()
        if number.isdigit():
            other_line = f"{number}. Other"
            if other_line not in rows:
                insert_at = len(rows)
                for index, opt in enumerate(rows):
                    head = opt.split(".", 1)[0].strip()
                    if head.isdigit() and int(head) > int(number):
                        insert_at = index
                        break
                rows.insert(insert_at, other_line)
        if not rows:
            return str(question or "").strip()
        return "\n".join([str(question or ""), f"❯ {rows[0]}", *rows[1:], multi_select_footer]).strip()

    @staticmethod
    def _parse_cli_choice_question(text: str) -> Tuple[str, List[str]]:
        if not text:
            return "Please choose an option:", []
        # Подтверждение y/n важнее старого нумерованного списка выше по экрану.
        if _is_answer_confirm(text):
            return _parse_answer_confirm(text)
        lines = text.splitlines()
        # Если есть курсор/флажок, разбираем его блок, а не предыдущий список
        # из ответа агента. Символ цитаты ">" курсором меню не считается.
        # Берём нижнее меню, а не список из пояснения выше него.
        footer = next((idx for idx in range(len(lines) - 1, -1, -1)
                       if _is_choice_submit_footer(lines[idx])), None)
        cursor = next((idx for idx in range(len(lines) - 1, -1, -1)
                       if _CHOICE_CURSOR_RE.match(lines[idx])), None)
        if cursor is not None and footer is not None and cursor > footer:
            footer = None
        option_re = (
            _AGY_CHOICE_OPTION_RE
            if footer is not None and _is_agy_choice_footer(lines[footer])
            else _CHOICE_OPTION_RE
        )
        start = None
        if footer is not None:
            search_from = footer - 1
            while search_from >= 0 and not lines[search_from].strip():
                search_from -= 1
            for idx in range(search_from, -1, -1):
                if not lines[idx].strip():
                    break
                match = option_re.match(lines[idx].strip())
                if match and match.group(1) == "1":
                    start = idx
                    break
            if start is None:
                return "Please choose:", []
        if start is None:
            start = cursor
            if start is not None:
                while start > 0:
                    current = option_re.match(lines[start].strip())
                    previous = option_re.match(lines[start - 1].strip())
                    if not current or not previous or int(previous.group(1)) != int(current.group(1)) - 1:
                        break
                    start -= 1
            else:
                start = next((idx for idx, line in enumerate(lines)
                              if (match := option_re.match(line.strip())) and match.group(1) == "1"), len(lines))
        q_lines = lines[:start]
        rest = lines[start:]
        # Подсказка «Select with numbers» значит, что ниже ещё меню. Перенос
        # длинного пункта тогда идёт с края экрана, без отступа.
        footer_ahead = any(_is_choice_submit_footer(line.strip()) for line in rest)
        opts = []
        next_number = 1
        for line in rest:
            s = line.strip()
            if _is_choice_submit_footer(s):
                break
            # Support plain "1. foo", "1) foo", "☐ 1. foo", "❯ 1. foo"
            m = option_re.match(s)
            # Нумерация меню идёт подряд с единицы, поэтому "1754161234.567 /tmp/x"
            # из вывода команд вариантом не становится.
            if m and int(m.group(1)) == next_number:
                next_number += 1
                label = m.group(2).strip()
                # Other / Write-in... — служебная строка «свой вариант», не кнопка.
                # Номер всё равно считаем, иначе следующий пункт выпадет.
                if label.casefold() in _OTHER_OPTION_LABELS:
                    continue
                opts.append(f"{m.group(1)}. {label}")
                continue
            if opts and s and (line[:1].isspace() or footer_ahead):
                opts[-1] = f"{opts[-1]} {s}"
                continue
            break
        # Вопрос стоит прямо над вариантами и отделён от остального вывода пустой
        # строкой: без этого в него попадал весь экран TUI, включая логи команд.
        if opts:
            while q_lines and not q_lines[-1].strip():
                q_lines.pop()
            tail: List[str] = []
            for line in reversed(q_lines):
                if not line.strip() or len(tail) >= _CHOICE_QUESTION_MAX_LINES:
                    break
                tail.append(line)
            q_lines = [
                line for line in reversed(tail)
                if not _is_volatile_choice_status_line(line)
            ]
            question_at = next(
                (
                    idx for idx, line in enumerate(q_lines)
                    if line.strip().lower().startswith(("question:", "questions:", "question "))
                ),
                None,
            )
            if question_at is not None:
                q_lines = q_lines[question_at:]
        q = "\n".join(q_lines).strip() or "Please choose:"
        # Заглушки "Option 1..5" не подставляются: без распознанных вариантов
        # кнопки бессмысленны, вызывающий код покажет обычное превью.
        return q, opts[:5]

    @classmethod
    def _is_tmux_choice_preview(cls, session, text: str) -> bool:
        return get_session_execution_backend(session) == "tmux" and cls._is_cli_choice_question(text)

    @staticmethod
    def _visible_choice_text(text: str) -> str:
        """Хвост кадра размером с экран. Меню выше этой зоны уже прокручено и не спрашивается."""

        return "\n".join(str(text or "").splitlines()[-DEFAULT_HEIGHT:])

    @staticmethod
    def remember_answered_tmux_choice(session, question_id: str) -> None:
        """Тот же кадр меню больше не спрашивать, пока он остаётся на экране."""

        qid = str(question_id or "").strip()
        if session is None or not qid:
            return
        answered = getattr(session, "_answered_tmux_choice_ids", None)
        if not isinstance(answered, set):
            answered = set()
            setattr(session, "_answered_tmux_choice_ids", answered)
        answered.add(qid)

    @staticmethod
    def _drop_answered_tmux_choices(session) -> None:
        answered = getattr(session, "_answered_tmux_choice_ids", None)
        if isinstance(answered, set):
            answered.clear()

    async def _send_cli_terminal_error(
        self,
        session,
        dest: dict,
        context,
        message: str,
        retry_prompt: str,
    ) -> bool:
        """Показать ошибку хода Codex и, если она временная, кнопку «Повторить»."""

        if dest.get("chat_id") is None:
            return False
        lang = self._dest_lang(dest)
        reply_markup = None
        prompt = str(retry_prompt or "").strip()
        if prompt and cli_terminal_error_is_retryable(message):
            uid = session_runtime_uid(session)
            callback_data = f"cli_retry:{uid}"
            if uid and len(callback_data.encode("utf-8")) <= _CLI_RETRY_CALLBACK_LIMIT:
                session.pending_cli_retry_prompt = prompt
                reply_markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(t("btn.cli.retry", lang), callback_data=callback_data)]]
                )
        try:
            await self.bot_app._send_message(
                context,
                text=message,
                reply_markup=reply_markup,
                **self._telegram_reply_kwargs(dest, session=session),
            )
        except Exception:
            logging.getLogger("bot.send_output").exception(
                "failed to send cli terminal error session=%s",
                getattr(session, "id", "?"),
            )
            return False
        return True

    async def _send_output_task(self, session, dest: dict, output: str, context) -> bool:
        sent = False
        try:
            await self.bot_app.send_output(session, dest, output, context)
            sent = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.getLogger("bot.send_output").exception("[send_output] task failed: %s", e)
        finally:
            if sent or not str(output or "").strip():
                await self._clear_telegram_assistant_preview(session, dest, context)
        return sent or not str(output or "").strip()

    @staticmethod
    def _telegram_reply_kwargs(
        dest: Optional[dict],
        *,
        fallback_chat_id: Optional[int] = None,
        session=None,
    ) -> dict:
        kwargs: dict = {}
        if isinstance(dest, dict):
            chat_id = dest.get("chat_id")
            if chat_id is not None:
                kwargs["chat_id"] = chat_id
            message_thread_id = dest.get("message_thread_id")
            if message_thread_id is None:
                scope = getattr(session, "conversation_scope", None)
                if (
                    isinstance(scope, ConversationScope)
                    and scope.message_thread_id is not None
                    and chat_id is not None
                    and int(scope.chat_id) == int(chat_id)
                ):
                    message_thread_id = int(scope.message_thread_id)
            if message_thread_id is not None:
                kwargs["message_thread_id"] = message_thread_id
            direct_messages_topic_id = dest.get("direct_messages_topic_id")
            if direct_messages_topic_id is not None:
                kwargs["direct_messages_topic_id"] = direct_messages_topic_id
        if "chat_id" not in kwargs and fallback_chat_id is not None:
            kwargs["chat_id"] = fallback_chat_id
        return kwargs

    @classmethod
    def _merge_fallback_dest(cls, next_dest: dict, fallback_dest: dict) -> dict:
        merged = dict(next_dest or {})
        if merged.get("kind") == "telegram":
            if merged.get("chat_id") is None:
                merged["chat_id"] = fallback_dest.get("chat_id")
            if merged.get("user_id") is None:
                merged["user_id"] = fallback_dest.get("user_id")
            if merged.get("message_thread_id") is None and fallback_dest.get("message_thread_id") is not None:
                merged["message_thread_id"] = fallback_dest.get("message_thread_id")
            if (
                merged.get("direct_messages_topic_id") is None
                and fallback_dest.get("direct_messages_topic_id") is not None
            ):
                merged["direct_messages_topic_id"] = fallback_dest.get("direct_messages_topic_id")
        return merged

    @staticmethod
    def _reset_assistant_preview_state(session) -> None:
        session.assistant_preview_message_id = None
        session.assistant_preview_last_value = None
        session.assistant_preview_creation_attempted = False

    def _mode_framework_sends_output(self, mode, *, session, mode_id: str) -> bool:
        framework_sends_output = getattr(mode, "framework_sends_output", None)
        if not callable(framework_sends_output):
            return True
        try:
            return bool(framework_sends_output())
        except Exception:
            _log.debug(
                "legacy_fallback: failed to resolve framework output policy session=%s mode=%s",
                getattr(session, "id", "?"),
                mode_id,
                exc_info=True,
            )
            return True

    def _telegram_assistant_preview_enabled(self, session, dest: Optional[dict]) -> bool:
        config = getattr(session, "config", None) or getattr(self.bot_app, "config", None)
        if not assistant_preview_enabled(config):
            return False
        if not assistant_preview_supported_dest(dest):
            return False
        if str((dest or {}).get("kind") or "").strip().lower() != "telegram":
            return False
        reply_kwargs = self._telegram_reply_kwargs(dest, session=session)
        return reply_kwargs.get("chat_id") is not None

    async def _upsert_telegram_assistant_preview(
        self,
        session,
        dest: dict,
        context,
        text: Optional[str],
        *,
        timer_only: bool = False,
    ) -> None:
        # Снимок меню приходит только от чтения текущего экрана tmux.
        visible_choice_text = str(getattr(session, "_tmux_choice_text", "") or "")
        if self._is_tmux_choice_preview(session, visible_choice_text):
            question, options = self._parse_cli_choice_question(visible_choice_text)
            if options:
                qid = self._tmux_choice_question_id(str(getattr(session, "id", "x")), question, options)
                answered = getattr(session, "_answered_tmux_choice_ids", None)
                if isinstance(answered, set) and qid in answered:
                    return  # ответ на этот кадр уже ушёл в tmux
                if isinstance(answered, set) and answered:
                    answered.clear()
                pending_questions = self.bot_app.ui_state.pending_questions
                pending = pending_questions.get(qid)
                explanation = str(getattr(session, "last_assistant_text_value", "") or "").strip()
                if pending is not None and (not explanation or pending.get("tmux_explanation_sent")):
                    return
                other_number = self._claude_other_choice_number(visible_choice_text)
                meta = {
                    "question": question,
                    "options": options,
                    "chat_id": dest.get("chat_id"),
                    "message_thread_id": dest.get("message_thread_id"),
                    "session_id": str(getattr(session, "id", "")),
                    "tmux_feed": True,
                    "tmux_multi_select": bool(self._tmux_multi_select_footer(visible_choice_text)),
                }
                if pending is None:
                    pending_questions[qid] = meta
                try:
                    cid = int(dest.get("chat_id") or 0)
                    # Полный ответ перед вопросом нельзя подменять меню или
                    # обрезанным превью. Transport сам делит длинные сообщения.
                    if explanation:
                        sent = await self.bot_app._send_message(
                            context, text=explanation, prefer_rich=False,
                            **self._telegram_reply_kwargs(dest, session=session),
                        )
                        if sent is not None:
                            (pending if pending is not None else meta)["tmux_explanation_sent"] = True
                    if pending is not None:
                        return
                    # Свой вариант только если в кадре был Other: следующее
                    # сообщение — текст для этого поля, а не новый запрос.
                    await self.bot_app._send_ask_question(
                        context,
                        cid,
                        str(getattr(session, "id", "")),
                        qid,
                        question,
                        options,
                        allow_custom=bool(other_number),
                        system_options=False,
                        message_thread_id=dest.get("message_thread_id"),
                    )
                    record = pending_questions.get(qid)
                    if isinstance(record, dict):
                        if other_number:
                            record["tmux_other_choice"] = other_number
                        if meta.get("tmux_explanation_sent"):
                            record["tmux_explanation_sent"] = True
                except Exception:
                    logging.getLogger("bot.preview").exception("failed to send tmux choice as ask from preview")
                return  # do not show plain preview for the choice question
        self._drop_answered_tmux_choices(session)
        if not text:
            return
        send_message = getattr(self.bot_app, "_send_message", None)
        edit_message = getattr(self.bot_app, "_edit_message", None)
        edit_message_outcome = getattr(self.bot_app, "_edit_message_outcome", None)
        if not callable(send_message):
            return
        reply_kwargs = self._telegram_reply_kwargs(dest, session=session)
        chat_id = reply_kwargs.get("chat_id")
        if chat_id is None:
            return
        async with session.send_lock:
            if (
                session.assistant_preview_message_id is not None
                and session.assistant_preview_last_value == text
            ):
                return
            if session.assistant_preview_message_id is None:
                await self._send_telegram_assistant_preview_locked(
                    session,
                    context,
                    text,
                    reply_kwargs,
                )
                return
        if not callable(edit_message_outcome) and not callable(edit_message):
            return
        await self._assistant_preview_rate_limiter.submit(
            chat_id=int(chat_id),
            owner=session_runtime_uid(session),
            timer_only=timer_only,
            apply_update=lambda: self._edit_telegram_assistant_preview(
                session,
                context,
                text,
                reply_kwargs,
            ),
        )

    async def _send_telegram_assistant_preview_locked(
        self,
        session,
        context,
        text: str,
        reply_kwargs: dict,
    ) -> None:
        if getattr(session, "assistant_preview_creation_attempted", False):
            return
        session.assistant_preview_creation_attempted = True
        try:
            message = await self.bot_app._send_message(
                context,
                text=text,
                prefer_rich=False,
                **reply_kwargs,
            )
        except Exception:
            _log.exception(
                "assistant preview send failed session=%s chat_id=%s",
                getattr(session, "id", "?"),
                reply_kwargs.get("chat_id"),
            )
            return
        message_id = getattr(message, "message_id", None)
        if message_id is not None:
            session.assistant_preview_message_id = int(message_id)
            session.assistant_preview_last_value = text

    async def _edit_telegram_assistant_preview(
        self,
        session,
        context,
        text: str,
        reply_kwargs: dict,
    ) -> None:
        edit_message = getattr(self.bot_app, "_edit_message", None)
        edit_message_outcome = getattr(self.bot_app, "_edit_message_outcome", None)
        async with session.send_lock:
            message_id = getattr(session, "assistant_preview_message_id", None)
            if message_id is None or session.assistant_preview_last_value == text:
                return
            try:
                if callable(edit_message_outcome):
                    outcome = await edit_message_outcome(
                        context,
                        chat_id=int(reply_kwargs["chat_id"]),
                        message_id=int(message_id),
                        text=text,
                        md2=True,
                        prefer_rich=False,
                    )
                elif callable(edit_message):
                    edited = await edit_message(
                        context,
                        chat_id=int(reply_kwargs["chat_id"]),
                        message_id=int(message_id),
                        text=text,
                        md2=True,
                        prefer_rich=False,
                    )
                    outcome = TelegramEditOutcome.UPDATED if edited else TelegramEditOutcome.RETRY
                else:
                    return
            except RetryAfter:
                raise
            except Exception:
                _log.debug(
                    "assistant preview edit failed; keeping current message session=%s chat_id=%s message_id=%s",
                    getattr(session, "id", "?"),
                    reply_kwargs.get("chat_id"),
                    message_id,
                    exc_info=True,
                )
                return
            if outcome is TelegramEditOutcome.UPDATED:
                session.assistant_preview_last_value = text
                return
            if outcome is not TelegramEditOutcome.REPLACE:
                return
            session.assistant_preview_message_id = None
            session.assistant_preview_last_value = None
            session.assistant_preview_creation_attempted = False
            await self._send_telegram_assistant_preview_locked(
                session,
                context,
                text,
                reply_kwargs,
            )

    async def _clear_telegram_assistant_preview(self, session, dest: Optional[dict], context) -> bool:
        reply_kwargs = self._telegram_reply_kwargs(dest, session=session)
        chat_id = reply_kwargs.get("chat_id")
        if chat_id is not None:
            await self._assistant_preview_rate_limiter.cancel(
                chat_id=int(chat_id),
                owner=session_runtime_uid(session),
            )
        delete_message = getattr(self.bot_app, "_delete_message", None)
        if chat_id is None:
            self._reset_assistant_preview_state(session)
            return False
        async with session.send_lock:
            message_id = getattr(session, "assistant_preview_message_id", None)
            if message_id is None:
                self._reset_assistant_preview_state(session)
                return True
            if not callable(delete_message):
                self._reset_assistant_preview_state(session)
                return False
            try:
                deleted = bool(await delete_message(context, int(chat_id), int(message_id)))
            except Exception:
                logging.getLogger(__name__).exception(
                    "assistant preview delete failed session=%s chat_id=%s message_id=%s",
                    getattr(session, "id", "?"),
                    chat_id,
                    message_id,
                )
                self._reset_assistant_preview_state(session)
                return False
            if deleted:
                self._reset_assistant_preview_state(session)
                return True
            logging.getLogger(__name__).warning(
                "assistant preview delete returned false session=%s chat_id=%s message_id=%s",
                getattr(session, "id", "?"),
                chat_id,
                message_id,
            )
            self._reset_assistant_preview_state(session)
            return False

    @staticmethod
    def _orchestrator_keyboard(session_uid: str, target_mode_id: str, lang: str = "ru") -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("btn.orch_transition.apply", lang),
                        callback_data=f"orch_transition:apply:{session_uid}:{target_mode_id}",
                    ),
                    InlineKeyboardButton(
                        t("btn.orch_transition.cancel", lang),
                        callback_data=f"orch_transition:cancel:{session_uid}",
                    ),
                ]
            ]
        )

    async def _maybe_offer_post_run_transition(
        self,
        *,
        session,
        mode_id: str,
        output_text: str,
        dest: dict,
        context,
    ) -> None:
        if not is_orchestrator_enabled(session, False):
            return
        if get_orchestrator_pending_input(session, None):
            return
        if str(mode_id or "").strip() == "agent":
            return

        chat_id = dest.get("chat_id")
        if chat_id is None:
            return
        reply_kwargs = self._telegram_reply_kwargs(dest, session=session)

        orch = getattr(self.bot_app, "advanced_orchestrator_service", None)
        mode_registry = getattr(self.bot_app, "mode_registry_service", None)
        if orch is None:
            return

        proposal = None
        try:
            proposal = await orch.propose_transition_hybrid(
                session=session,
                text=str(output_text or ""),
                mode_registry=mode_registry,
                app_config=getattr(self.bot_app, "config", None),
                llm_router_fn=getattr(self.bot_app, "orchestrator_chat_completion", None),
            )
        except Exception:
            logging.getLogger(__name__).exception("post-run orchestrator proposal failed")
            return
        if proposal is None:
            return
        previous_mode_id = str(getattr(session, "_orchestrator_prev_mode_id", "") or "").strip()
        is_return_to_previous = bool(
            previous_mode_id and str(proposal.target_mode_id or "").strip() == previous_mode_id
        )

        handoff_text = orch.build_handoff_input(
            session=session,
            original_user_text=str(output_text or ""),
        )
        set_orchestrator_pending_input(session, {
            "text": handoff_text,
            "dest": dict(dest or {"kind": "telegram", "chat_id": int(chat_id)}),
            "target_mode_id": str(proposal.target_mode_id),
            "disable_orchestrator_on_cancel": True,
        })
        lang = self._dest_lang(dest)
        current_label = orch.current_mode_label(session=session, mode_registry=mode_registry)
        confirm_text = t("run.orch_transition_ready", lang) + orch.build_confirm_text(
            current_mode_label=current_label,
            proposal=proposal,
        )
        if is_return_to_previous:
            confirm_text += t("run.orch_transition_return_warning", lang)
        session_uid = session_runtime_uid(session)
        await self.bot_app._send_message(
            context,
            text=confirm_text,
            reply_markup=self._orchestrator_keyboard(
                session_uid=session_uid,
                target_mode_id=proposal.target_mode_id,
                lang=lang,
            ),
            **reply_kwargs,
        )

    async def run_prompt(
        self,
        session,
        prompt: str,
        dest: dict,
        context,
        *,
        recovery_request: Optional[TmuxRecoveryRequest] = None,
        capacity_retry: bool = False,
    ) -> None:
        watch_task = getattr(session, "_tmux_output_watch_task", None)
        if watch_task is not None and watch_task is not asyncio.current_task():
            watch_task.cancel()
            session._tmux_output_watch_task = None
        self._track_session_task(session, name="run_prompt")
        _rp_log = logging.getLogger("bot.run_prompt")
        with bind_session_log_context(session=session, chat_id=dest.get("chat_id")):
            # У восстановления tmux промпт берётся из last_request.json, поэтому в
            # логе он неотличим от нового ввода пользователя. Помечаем источник.
            origin = ""
            if recovery_request is not None:
                origin = " source={} request_id={}".format(
                    "tmux_observe" if recovery_request.observe else "tmux_recovery",
                    recovery_request.request_id,
                )
            _rp_log.info("[run_prompt] acquiring run_lock session=%s%s prompt=%r", session.id, origin, prompt[:100])
            async with session.run_lock:
                _rp_log.info("[run_prompt] lock acquired session=%s", session.id)
                session.busy = True
                if not capacity_retry:
                    session._cli_capacity_retry_count = 0
                    session._cli_capacity_retry_preview_base = ""
                session.started_at = time.time()
                session.last_output_ts = session.started_at
                session.last_tick_ts = None
                session.last_tick_value = None
                session.last_assistant_text_ts = None
                session.last_assistant_text_value = None
                session._tmux_assistant_preview_text = None
                session._assistant_preview_subagents = (0, ())
                if not capacity_retry:
                    self._reset_assistant_preview_state(session)
                clear_final_output_delivery_guard(session)
                session.tick_seen = 0
                clear_session_ticks(session)
                clear_runtime_progress(session)
                image_path = dest.get("image_path")
                image_paths = dest.get("image_paths")
                source = "telegram_direct" if str((dest or {}).get("kind") or "").strip().lower() == "telegram" else "session_run_service"
                hook = None
                prepared = None
                prompt_for_cli = prompt
                preview_stop_event: Optional[asyncio.Event] = None
                preview_task: Optional[asyncio.Task] = None
                send_output_scheduled = False
                managed_tmux = False
                acp_turn = False
                queue_drain_allowed = False
                hook_config = getattr(session, "config", None) or getattr(self.bot_app, "config", None)
                try:
                    if recovery_request is None:
                        cli_switch = await switch_session_active_cli_if_needed(session)
                        if cli_switch.switched:
                            self._persist_for_session(session, fallback_chat_id=dest.get("chat_id"))
                        switch_notice = consume_session_cli_switch_notice_text(session, lang=self._dest_lang(dest))
                    else:
                        switch_notice = None
                    if switch_notice and dest.get("chat_id") is not None:
                        await self.bot_app._send_message(
                            context,
                            text=switch_notice,
                            **self._telegram_reply_kwargs(dest, session=session),
                        )
                    managed_tmux = recovery_request is not None or get_session_execution_backend(session) == "tmux"
                    acp_turn = recovery_request is None and get_session_execution_backend(session) == "acp"
                    queue_drain_allowed = not managed_tmux
                    if hook_config is not None and recovery_request is None:
                        hook = get_task_bearing_cli_hook_service(hook_config)
                        prepared = await hook.prepare_prompt(
                            session=session,
                            prompt=prompt,
                            source=source,
                            phase="execute",
                            task_bearing=not bool(dest.get(DIRECT_TMUX_DEST_KEY)),
                        )
                        prompt_for_cli = prepared.prompt_for_cli
                    if self._telegram_assistant_preview_enabled(session, dest):
                        preview_stop_event = asyncio.Event()
                        preview_task = self._safe_create_task(
                            watch_session_assistant_preview(
                                session,
                                emit_update=lambda text, timer_only: self._upsert_telegram_assistant_preview(
                                    session,
                                    dest,
                                    context,
                                    text,
                                    timer_only=timer_only,
                                ),
                                stop_event=preview_stop_event,
                                include_elapsed_time=True,
                                timer_without_text=managed_tmux,
                                lang=self._dest_lang(dest),
                                refresh_interval_sec=ASSISTANT_PREVIEW_TIMER_REFRESH_INTERVAL_SEC,
                            ),
                            label=f"assistant_preview:{session.id}",
                        )
                    _rp_log.info("[run_prompt] calling session.run_prompt session=%s", session.id)
                    if recovery_request is not None:
                        output = await session.recover_tmux_request(recovery_request)
                    else:
                        run_kwargs = {
                            "image_path": image_path,
                            "image_paths": image_paths,
                        }
                        if managed_tmux:
                            run_kwargs["tmux_request_context"] = {
                                "prompt": prompt,
                                "dest": dict(dest or {}),
                            }
                        if acp_turn:
                            run_kwargs["acp_ask"] = self._acp_ask_callback(session, dest, context)
                            self._mark_acp_turn(session, dest, active=True)
                        output = await session.run_prompt(prompt_for_cli, **run_kwargs)
                    if acp_turn:
                        # Ход завершён: даже на выключении «продолжи» уже не нужно.
                        self._mark_acp_turn(session, dest, active=False)
                    _rp_log.info("[run_prompt] session.run_prompt returned session=%s output_len=%d", session.id, len(output))
                    if preview_stop_event is not None:
                        preview_stop_event.set()
                    if preview_task is not None:
                        await asyncio.gather(preview_task, return_exceptions=True)

                    if hook is not None and prepared is not None:
                        hook.record_success(prepared, output=output)
                    self._log_cli_dialog(
                        session,
                        prompt,
                        output,
                        chat_id=dest.get("chat_id"),
                        image_path=image_path,
                        image_paths=image_paths,
                    )
                    tmux_request_id = ""
                    if recovery_request is not None:
                        tmux_request_id = recovery_request.request_id
                    elif managed_tmux:
                        tmux_request_id = str(getattr(session, "last_tmux_request_id", "") or "").strip()
                    observed_silence = bool(
                        getattr(recovery_request, "observe", False) and not str(output or "").strip()
                    )
                    terminal_error = str(getattr(session, "last_cli_terminal_error", "") or "").strip()
                    retry_prompt = str(getattr(session, "last_cli_retry_prompt", "") or "").strip()
                    if terminal_error:
                        session.last_cli_terminal_error = ""
                        session.last_cli_retry_prompt = ""
                    if not terminal_error:
                        session._cli_capacity_retry_count = 0
                        session._cli_capacity_retry_preview_base = ""
                    if tmux_request_id and terminal_error:
                        if (
                            managed_tmux
                            and str(getattr(getattr(session, "cli", None), "active_cli", "") or "").lower() == "codex"
                            and cli_terminal_error_is_retryable(terminal_error)
                        ):
                            retry_count = int(getattr(session, "_cli_capacity_retry_count", 0) or 0) + 1
                            session._cli_capacity_retry_count = retry_count
                            previous_preview = str(
                                getattr(session, "_cli_capacity_retry_preview_base", "")
                                or getattr(session, "assistant_preview_last_value", "")
                                or getattr(session, "last_assistant_text_value", "")
                                or terminal_error
                            ).strip()
                            session._cli_capacity_retry_preview_base = previous_preview
                            preview_text = (
                                f"{previous_preview}\n\n"
                                f"⚠️ Модель перегружена. Попытка повтора {retry_count} через 60 секунд."
                            )
                            session.last_assistant_text_value = preview_text
                            await self._upsert_telegram_assistant_preview(
                                session,
                                dest,
                                context,
                                preview_text,
                            )
                            send_output_scheduled = self.start_session_task(
                                session,
                                coro=self._run_capacity_retry(session, dest, context),
                                name="run_prompt.capacity_retry",
                            )
                            queue_drain_allowed = False
                            if TmuxExecutionBackend.mark_request_delivered(session, tmux_request_id) is False:
                                _log.error(
                                    "tmux delivery marker was not persisted session=%s request_id=%s",
                                    session.id,
                                    tmux_request_id,
                                )
                        else:
                            # Обычная доставка превратила бы короткую ошибку в большой
                            # отчёт. Здесь нужно само сообщение и кнопка повтора.
                            session._cli_capacity_retry_count = 0
                            session._cli_capacity_retry_preview_base = ""
                            send_output_scheduled = True
                            delivered = await self._send_cli_terminal_error(
                                session,
                                dest,
                                context,
                                terminal_error,
                                retry_prompt,
                            )
                            if delivered:
                                queue_drain_allowed = TmuxExecutionBackend.mark_request_delivered(
                                    session,
                                    tmux_request_id,
                                )
                                if not queue_drain_allowed:
                                    _log.error(
                                        "tmux delivery marker was not persisted session=%s request_id=%s",
                                        session.id,
                                        tmux_request_id,
                                    )
                    elif tmux_request_id and observed_silence:
                        # Чтение живого pane закончилось тишиной: заголовок с пустым
                        # отчётом в чат слать не за чем.
                        queue_drain_allowed = TmuxExecutionBackend.mark_request_delivered(
                            session,
                            tmux_request_id,
                        )
                    elif managed_tmux:
                        send_output_scheduled = True
                        delivered = await self._send_output_task(session, dest, output, context)
                        if delivered and tmux_request_id:
                            queue_drain_allowed = TmuxExecutionBackend.mark_request_delivered(
                                session,
                                tmux_request_id,
                            )
                            if not queue_drain_allowed:
                                _log.error(
                                    "tmux delivery marker was not persisted session=%s request_id=%s",
                                    session.id,
                                    tmux_request_id,
                                )
                    else:
                        send_output_scheduled = self.start_session_task(
                            session,
                            coro=self._send_output_task(session, dest, output, context),
                            name="send_output",
                        )
                    if not send_output_scheduled:
                        await self._clear_telegram_assistant_preview(session, dest, context)
                    forced = getattr(session, "headless_forced_stop", None)
                    if forced:
                        details = f"{session.id} ({session.name or session.tool.name}) @ {session.workdir}"
                        msg = t("run.cli_abnormal", self._dest_lang(dest), details=details)
                        if dest.get("chat_id") is not None:
                            await self.bot_app._send_message(
                                context,
                                text=msg,
                                **self._telegram_reply_kwargs(dest, session=session),
                            )
                        session.headless_forced_stop = None
                except Exception as e:
                    if preview_stop_event is not None:
                        preview_stop_event.set()
                    if preview_task is not None:
                        await asyncio.gather(preview_task, return_exceptions=True)
                    if hook is not None and prepared is not None:
                        hook.record_error(prepared, error=e)
                    logging.exception(f"tool failed {str(e)}")
                    if dest.get("chat_id") is not None:
                        await self.bot_app._send_message(
                            context,
                            text=t("run.exec_error", self._dest_lang(dest), e=e),
                            **self._telegram_reply_kwargs(dest, session=session),
                        )
                    await self._clear_telegram_assistant_preview(session, dest, context)
                finally:
                    # На выключении метка остаётся: после старта ход продолжит «продолжи».
                    if acp_turn and not (
                        self._is_shutting_down() or getattr(session, "_preserve_tmux_on_shutdown", False)
                    ):
                        self._mark_acp_turn(session, dest, active=False)
                    if preview_stop_event is not None and not preview_stop_event.is_set():
                        preview_stop_event.set()
                    if preview_task is not None and not preview_task.done():
                        await asyncio.gather(preview_task, return_exceptions=True)
                    if not send_output_scheduled:
                        await self._clear_telegram_assistant_preview(session, dest, context)
                    session.busy = False
                    queue_scheduled = queue_drain_allowed and self.start_queue_task(session, dest, context)
                    if recovery_request is not None:
                        setattr(session, "_tmux_recovery_request_id", None)
                    if not session.busy and not queue_scheduled:
                        self._watch_idle_tmux(session, context)

    async def run_mode_pipeline(self, session, prompt: str, dest: dict, context, *, mode_id: str) -> None:
        mode_id = str(mode_id or "").strip()
        if not mode_id:
            raise RuntimeError("mode_id is required for run_mode_pipeline")
        _rw_log = logging.getLogger(f"bot.run_mode.{mode_id}")
        with bind_session_log_context(session=session, chat_id=dest.get("chat_id")):
            _rw_log.info("[run_mode] acquiring run_lock session=%s mode=%s prompt=%r", session.id, mode_id, prompt[:100])
            async with session.run_lock:
                _rw_log.info("[run_mode] lock acquired session=%s mode=%s", session.id, mode_id)
                session.busy = True
                session.started_at = time.time()
                session.last_output_ts = session.started_at
                session.last_tick_ts = None
                session.last_tick_value = None
                session.last_assistant_text_ts = None
                session.last_assistant_text_value = None
                self._reset_assistant_preview_state(session)
                clear_final_output_delivery_guard(session)
                session.tick_seen = 0
                clear_session_ticks(session)
                clear_runtime_progress(session)
                try:
                    emit_runtime_progress(
                        session,
                        {
                            "mode_id": mode_id,
                            "source": "mode_pipeline",
                            "phase": "start",
                            "status": "running",
                            "message": f"Запуск режима {mode_id}",
                        },
                    )
                    registry = getattr(self.bot_app, "mode_registry", None)
                    mode = registry.get(mode_id) if registry else None
                    if mode is None or not hasattr(mode, "run_pipeline"):
                        raise RuntimeError(f"Режим {mode_id} недоступен")
                    preserve_mode_id = None
                    if hasattr(mode, "pre_run_reset_mode_id"):
                        preserve_mode_id = str(mode.pre_run_reset_mode_id() or "").strip() or None
                    if preserve_mode_id:
                        self._reset_session_fields_like_sessions_reset(session, preserve_mode_id=preserve_mode_id)
                        self._persist_for_session(session, fallback_chat_id=dest.get("chat_id"))
                    output = await self._get_core_orchestration().execute_mode_run(
                        session=session,
                        mode=mode,
                        mode_id=mode_id,
                        user_text=prompt,
                        bot_app=self.bot_app,
                        context=context,
                        dest=dest,
                    )
                    try:
                        set_orchestrator_last_mode_output(session, str(output or ""))
                        set_orchestrator_last_mode_id(session, str(mode_id or ""))
                    except Exception:
                        logging.exception("failed to capture orchestrator mode output session=%s mode=%s", session.id, mode_id)
                    now = time.time()
                    session.last_output_ts = now
                    emit_runtime_progress(
                        session,
                        {
                            "mode_id": mode_id,
                            "source": "mode_pipeline",
                            "phase": "final",
                            "status": "ok",
                            "message": f"Режим {mode_id} завершен",
                        },
                    )
                    if self._mode_framework_sends_output(mode, session=session, mode_id=mode_id):
                        await self.bot_app.send_output(
                            session, dest, str(output or ""), context, send_header=False
                        )
                    try:
                        await self._maybe_offer_post_run_transition(
                            session=session,
                            mode_id=mode_id,
                            output_text=str(output or ""),
                            dest=dest,
                            context=context,
                        )
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "post-run orchestrator transition offer failed session=%s mode=%s",
                            session.id,
                            mode_id,
                        )
                    try:
                        preview = build_preview(strip_ansi(str(output or "")), self.bot_app.config.defaults.summary_max_chars)
                        session.state_summary = preview
                        session.state_updated_at = time.time()
                        self._persist_for_session(session, fallback_chat_id=dest.get("chat_id"))
                    except Exception as e:
                        logging.exception(f"tool failed {str(e)}")
                except asyncio.CancelledError:
                    _rw_log.warning("[run_mode] CancelledError session=%s mode=%s", session.id, mode_id)
                    emit_runtime_progress(
                        session,
                        {
                            "mode_id": mode_id,
                            "source": "mode_pipeline",
                            "phase": "cancelled",
                            "status": "error",
                            "message": f"Режим {mode_id} прерван",
                        },
                    )
                    if dest.get("chat_id") is not None:
                        await self.bot_app._send_message(
                            context,
                            text=t("run.mode_interrupted", self._dest_lang(dest), mode_id=mode_id),
                            **self._telegram_reply_kwargs(dest, session=session),
                        )
                    raise
                except Exception as e:
                    _rw_log.exception("[run_mode] exception session=%s mode=%s: %s", session.id, mode_id, e)
                    emit_runtime_progress(
                        session,
                        {
                            "mode_id": mode_id,
                            "source": "mode_pipeline",
                            "phase": "error",
                            "status": "error",
                            "message": f"Ошибка режима {mode_id}: {e}",
                        },
                    )
                    if dest.get("chat_id") is not None:
                        await self.bot_app._send_message(
                            context,
                            text=t("run.mode_error", self._dest_lang(dest), mode_id=mode_id, e=e),
                            **self._telegram_reply_kwargs(dest, session=session),
                        )
                finally:
                    session.busy = False
                    self.start_queue_task(session, dest, context)

    def start_queue_task(self, session, fallback_dest: dict, context) -> bool:
        if not getattr(session, "queue", None) or self._is_shutting_down():
            return False
        if _QUEUE_TASK_NAME in self._mode_tasks_list(
            session_id=session_runtime_uid(session), mode_id=_SESSION_TASK_MODE_ID,
        ):
            return False
        return self.start_session_task(
            session,
            coro=self._drain_queue(session, fallback_dest, context),
            name=_QUEUE_TASK_NAME,
        )

    async def _drain_queue(self, session, fallback_dest: dict, context) -> None:
        # Отложенное извлечение сохраняет очередь, если задачу отменят до её первого шага.
        run_lock = getattr(session, "run_lock", None)
        if getattr(session, "_queue_dispatch_task", None) is not None or getattr(session, "busy", False):
            return
        if run_lock is not None and run_lock.locked():
            return
        session._queue_dispatch_task = asyncio.current_task()
        try:
            while session.queue and not self._is_shutting_down():
                queue = session.queue
                raw = queue.popleft() if hasattr(queue, "popleft") else queue.pop(0)
                try:
                    default_dest = self._merge_fallback_dest({"kind": "telegram"}, fallback_dest)
                    item = normalize_queue_item(raw, fallback_dest=default_dest)
                    dest = self._merge_fallback_dest(item.dest, fallback_dest)
                    if isinstance(raw, Mapping):
                        if raw.get("image_paths"):
                            dest["image_paths"] = list(raw["image_paths"])
                            dest["cleanup_images"] = True
                        if raw.get("image_path"):
                            dest["image_path"] = raw["image_path"]
                            dest["cleanup_image"] = True
                    if dest.get("kind") == "telegram" and dest.get("chat_id") is not None:
                        handled = await self.bot_app.input_dispatch_service.dispatch_ready_input(
                            session=session, text=item.text, chat_id=int(dest["chat_id"]), context=context, dest=dest,
                        )
                    else:
                        handled = False
                        if not self.start_prompt_task(session, item.text, dest, context):
                            raise RuntimeError("could not start queued input")
                except asyncio.CancelledError:
                    # При явном прерывании очередь очищена. При остановке бота
                    # оставляем незавершённый запрос доступным после перезапуска.
                    if self._is_shutting_down():
                        queue.insert(0, raw)
                    raise
                except QueuedInputBlocked:
                    queue.insert(0, raw)
                    break
                except Exception:
                    queue.insert(0, raw)
                    _log.exception("queued input dispatch failed, item restored session=%s", session.id)
                    break
                finally:
                    self._persist_for_session(session, fallback_chat_id=fallback_dest.get("chat_id"))
                if not handled:
                    # Обычный запуск продолжит очередь сам после своей работы.
                    return
        finally:
            session._queue_dispatch_task = None
        if not get_active_mode(session, ""):
            self._watch_idle_tmux(session, context)

    def start_mode_task(self, session, prompt: str, dest: dict, context, *, mode_id=None) -> None:
        mode_id = str(mode_id or get_active_mode(session, "") or "").strip()
        if not mode_id:
            return
        session_uid = session_runtime_uid(session)
        if self._mode_tasks_list(session_id=session_uid, mode_id=mode_id):
            return
        coro = self.run_mode_pipeline(session, prompt, dest, context, mode_id=mode_id)
        task_name = f"run_{mode_id}"
        self._mode_tasks_create(session_id=session_uid, mode_id=mode_id, coro=coro, name=task_name)
