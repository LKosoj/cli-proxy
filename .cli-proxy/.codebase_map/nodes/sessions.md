# Node: sessions

Generated: 2026-06-17T10:46:18Z

## Purpose
Instruction node for `sessions` area.

## Scope
- Source glob: `sessions/**`
- Estimated files: 10
- Current files: 10 under `sessions/**` as of last review.

## Instructions for agent
- Read only files relevant to the active task.
- Prefer deterministic checks before edits.
- Keep changes minimal and validate with tests/linters where applicable.

## Source of truth
- `sessions/**`
- `sessions/__init__.py`
- `sessions/conversation_scope.py`
- `sessions/queue_item.py`
- `sessions/scoped_key.py`
- `sessions/session_management.py`
- `sessions/session_output_service.py`
- `sessions/session_run_service.py`
- `sessions/session_state_access.py`
- `sessions/session_status.py`
- `sessions/session_ui.py`

## Module API
Детальные интерфейсы модулей этой области:

- [sessions/conversation_scope.py](../api/sessions/conversation_scope-py.md)
- [sessions/queue_item.py](../api/sessions/queue_item-py.md)
- [sessions/scoped_key.py](../api/sessions/scoped_key-py.md)
- [sessions/session_management.py](../api/sessions/session_management-py.md)
- [sessions/session_output_service.py](../api/sessions/session_output_service-py.md)
- [sessions/session_run_service.py](../api/sessions/session_run_service-py.md)
- [sessions/session_state_access.py](../api/sessions/session_state_access-py.md)
- [sessions/session_status.py](../api/sessions/session_status-py.md)
- [sessions/session_ui.py](../api/sessions/session_ui-py.md)

## When to update
- Any commit touching `sessions/**`.
- Any commit touching `agent/**` because this node has import/call dependency on it.
- Any commit touching `app/**` because this node has import/call dependency on it.
- Any commit touching `bot.py` because this node has import/call dependency on it.
- Any commit touching `desktop/**` because this node has import/call dependency on it.
- Any commit touching `i18n/**` because this node has import/call dependency on it.
- Any architecture or behavior change affecting this area.

## Related nodes
- `nodes/agent.md`
- `nodes/app.md`
- `nodes/bot-py.md`
- `nodes/desktop.md`
- `nodes/i18n.md`
- `nodes/locales.md`
- `nodes/miniapp.md`
- `nodes/modes.md`
- `agent` confidence=0.88 via L0
- `app` confidence=0.90 via L0/L1/L2
- `bot.py` confidence=0.77 via L0
- `desktop` confidence=0.88 via L0
- `i18n` confidence=0.90 via L1/L2
- `locales` confidence=0.66 via L0
- `miniapp` confidence=0.88 via L0
- `modes` confidence=0.90 via L0/L1/L2

## Owner
- project-maintainers

## Last reviewed

- 2026-12-05 — Распознавание меню выбора, мультивыбора и сверки ответов Claude в `SessionRunService` игнорирует хвостовую строку горячих клавиш `Esc to cancel · ...` под футером.
- 2026-12-01 — `SessionRunService` для backend `acp` передаёт колбэк вопросов (карточки Telegram через `_send_ask_question`), отмечает активный ход в `JsonStateRepository` (`_acp_active_turns`) и после перезапуска один раз отправляет «продолжи» (`recover_acp_turns`).
- 2026-11-27 — Исправлено распознавание серии вопросов `agy` (`Question N/M`, `← Back` / `→ Next` в футере, пустые строки вокруг вариантов и вопроса) в `SessionRunService`, а также восстановлена фильтрация цитат `> 1.` и примеров меню над строкой ввода.
- 2026-11-26 — Добавлено распознавание вопросов `agy` (одиночный, множественный выбор и `Write-in...`) в `SessionRunService`.
- 2026-11-25 — Разбор подтверждения ответов Claude учитывает подсказку `Answer y or n.`.
- 2026-11-25 — Превью активного запроса обновляет список работающих сабагентов по данным CLI.
- 2026-11-25 — Запросы очереди редактируются по идентификатору, Telegram обновляет карточку через Rich Edit.
- 2026-11-25 — Добавлены список ожидающих запросов и команда продолжения сохранённого локального диалога в терминале.
- 2026-11-24 — Превью tmux хранится отдельно от последней реплики, которую читает статус сессии.
- 2026-11-22 — Пояснение к вопросу tmux сохраняется обычным сообщением, включая текст, прочитанный после показа кнопок.
- 2026-11-21 — Telegram показывает таймер с начала активного хода tmux, включая подхваченный фоновый ход.
- 2026-11-20 — Превью вопросов Claude сохраняет подсказку о множественном выборе.
- 2026-11-20 — разбор итоговой сверки Claude учитывает экран без строки `Ready to submit your answers?`.
- 2026-11-17 — превью следует завершению текущего хода CLI, а не прежнему завершению или короткой паузе.
- 2026-11-17 — меню tmux отделено от ответа CLI; проверены списки перед вопросом, ложное меню в ответе, полный контекст и переход между вопросами.
- 2026-11-12 — перерисовка tmux не отправляется как ответ; мониторинг и автоподхват прекращаются после часа без ввода/записей CLI/нового меню.
- 2026-11-12 — перечитывание Claude включает сохранённый ответ; фоновое наблюдение по-прежнему читает только новый вывод.
- 2026-11-12 — после завершения превью живая tmux-панель ожидает новый вывод и возобновляет чтение с сохранённой позиции.
- 2026-10-10 — restored pre-redesign menu completion behavior.
