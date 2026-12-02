# Node: tests

Generated: 2026-06-17T10:46:18Z

## Purpose
Instruction node for `tests` area.

## Scope
- Source glob: `tests/**`
- Estimated files: 566
- Current files: 388 under `tests/**` as of last review.

## Instructions for agent
- Read only files relevant to the active task.
- Prefer deterministic checks before edits.
- Keep changes minimal and validate with tests/linters where applicable.

## Source of truth
- `tests/**`
- `tests/conftest.py`
- `tests/smoke/_smoke_support.py`
- `tests/smoke/test_bot_entrypoint_smoke.py`
- `tests/smoke/test_desktop_entrypoint_smoke.py`
- `tests/smoke/test_miniapp_server_smoke.py`
- `tests/smoke/test_setup_bot_script.py`
- `tests/smoke/test_setup_bot_smoke.py`
- `tests/smoke/test_source_artifact_smoke.py`
- `tests/smoke/test_startup_smoke.py`
- `tests/test_admin_allowlist.py`
- `tests/test_pane_signals.py`
- `tests/test_pane_title_status.py`
- `tests/test_session_unread.py`
- `tests/test_cli_session_uid_env.py`
- `tests/test_mode_callback_access_control.py`
- `tests/test_session_callback_access_control.py`

## Module API
Детальные интерфейсы модулей этой области:

- [tests/smoke/_smoke_support.py](../api/tests/smoke/_smoke_support-py.md)
- [tests/smoke/test_bot_entrypoint_smoke.py](../api/tests/smoke/test_bot_entrypoint_smoke-py.md)
- [tests/smoke/test_desktop_entrypoint_smoke.py](../api/tests/smoke/test_desktop_entrypoint_smoke-py.md)
- [tests/smoke/test_miniapp_server_smoke.py](../api/tests/smoke/test_miniapp_server_smoke-py.md)
- [tests/smoke/test_setup_bot_script.py](../api/tests/smoke/test_setup_bot_script-py.md)
- [tests/smoke/test_setup_bot_smoke.py](../api/tests/smoke/test_setup_bot_smoke-py.md)
- [tests/smoke/test_source_artifact_smoke.py](../api/tests/smoke/test_source_artifact_smoke-py.md)
- [tests/smoke/test_startup_smoke.py](../api/tests/smoke/test_startup_smoke-py.md)
- [tests/test_admin_allowlist.py](../api/tests/test_admin_allowlist-py.md)
- [tests/test_admin_analyzer.py](../api/tests/test_admin_analyzer-py.md)
- [tests/test_admin_autonomy_e2e.py](../api/tests/test_admin_autonomy_e2e-py.md)
- [tests/test_admin_autonomy_loop.py](../api/tests/test_admin_autonomy_loop-py.md)
- [tests/test_admin_autonomy_policy.py](../api/tests/test_admin_autonomy_policy-py.md)
- [tests/test_admin_autopilot_telegram_format.py](../api/tests/test_admin_autopilot_telegram_format-py.md)
- [tests/test_admin_baseline.py](../api/tests/test_admin_baseline-py.md)
- [tests/test_admin_chat_autopilot_verdict.py](../api/tests/test_admin_chat_autopilot_verdict-py.md)
- [tests/test_admin_chat_gateway.py](../api/tests/test_admin_chat_gateway-py.md)
- [tests/test_admin_chat_memory.py](../api/tests/test_admin_chat_memory-py.md)
- [tests/test_admin_chat_schemas.py](../api/tests/test_admin_chat_schemas-py.md)
- [tests/test_admin_chat_service.py](../api/tests/test_admin_chat_service-py.md)
- [tests/test_admin_config_store.py](../api/tests/test_admin_config_store-py.md)
- [tests/test_admin_drift.py](../api/tests/test_admin_drift-py.md)
- [tests/test_admin_executor.py](../api/tests/test_admin_executor-py.md)

## When to update
- Any commit touching `tests/**`.
- Any commit touching `agent/**` because this node has import/call dependency on it.
- Any commit touching `app/**` because this node has import/call dependency on it.
- Any commit touching `bot.py` because this node has import/call dependency on it.
- Any commit touching `config.py` because this node has import/call dependency on it.
- Any commit touching `config_example.yaml` because this node has import/call dependency on it.
- Any architecture or behavior change affecting this area.

## Related nodes
- `nodes/agent.md`
- `nodes/app.md`
- `nodes/bot-py.md`
- `nodes/config-py.md`
- `nodes/config-example-yaml.md`
- `nodes/desktop.md`
- `nodes/i18n.md`
- `nodes/locales.md`
- `agent` confidence=0.95 via L0/L1/L2
- `app` confidence=0.95 via L0/L1/L2
- `bot.py` confidence=0.95 via L0/L2
- `config.py` confidence=0.90 via L0/L2
- `config_example.yaml` confidence=0.94 via L0
- `desktop` confidence=0.95 via L0/L1/L2
- `i18n` confidence=0.90 via L0/L1/L2
- `locales` confidence=0.95 via L0

## Owner
- project-maintainers

## Last reviewed
- 2026-12-02 — в карточке файла Telegram все кнопки расположены перед содержимым файла.
- 2026-12-01 — Добавлены `tests/test_acp_backend.py` и поддельный агент `tests/fake_agy_acp.py`: поток текста, повторное использование процесса, повтор истории при `session/load`, вопросы, прерывание, сбой процесса, закрытие по простою, `force_fresh`, модель и уровень через `session/set_config_option` с предупреждениями, сброс на «по умолчанию», отказ агента, отмена во время настроек, продолжение после перезапуска и карточка вопроса.
- 2026-11-29 — Проверены сохранённые названия в Resume, фильтр по рабочей папке и сохранение выбранного ID.
- 2026-11-27 — Добавлены тесты пропуска стоящей панели `agy` после `blocked`, выхода `observe` при шуме `pane.log`, извлечения имён сабагентов при скрытом поле ввода `>` и независимой очереди владельцев в `AssistantPreviewRateLimiter`.
- 2026-11-26 — Проверены разбор и отправка одиночных и множественных вопросов `agy` в `tests/test_tmux_backend.py`.
- 2026-11-26 — Добавлены тесты выбора модели и уровня рассуждений (`tests/test_cli_model_selection.py`).
- 2026-11-26 — Проверены игнорирование служебных записей `agy` в `wait_for_output`, пропуск стоящей панели на старте и завершение `observe` в `tests/test_tmux_backend.py`.
- 2026-11-26 — Проверен учёт сабагентов `grok` в `headless` (`tests/test_cli_json_stream.py`).
- 2026-11-26 — Проверены разбор и передача в превью работающих сабагентов `agy` в `tests/test_tmux_backend.py`.
- 2026-11-26 — Проверено автоподтверждение экрана доверия новому каталогу `agy` в `tests/test_tmux_backend.py`.
- 2026-11-26 — Проверены парсинг, форматирование, изолированный сбор через tmux и сэмплинг квот Antigravity CLI (`agy`).
- 2026-11-26 — Проверено имя вложения `terminal.md` для команды `/tui`.
- 2026-11-25 — Проверена выдача завершённых ответов при статусе фоновых команд Claude и при цитате этого статуса в ответе Codex.
- 2026-11-25 — Проверены автоподтверждение и разбор экрана Claude с подсказкой `Answer y or n.`.
- 2026-11-25 — Проверено чтение событий сабагентов Claude, Codex, Grok и Antigravity и обновление превью.
- 2026-11-25 — Проверены мутации очереди через Telegram и MiniApp и перенос диалогов Antigravity.
- 2026-11-25 — Проверены предпросмотр очереди, снимок панели tmux и команды продолжения диалога.
- 2026-11-25 — Проверены поток ответа Antigravity CLI, передача ошибки и продолжение только подтверждённого диалога.
- 2026-11-24 — Проверена одинаковая история событий Gemini в статусе MiniApp для headless и tmux.
- 2026-11-24 — Проверены ввод нескольких вариантов в tmux и отказ от отправки неполного ввода.
- 2026-11-22 — Проверены отправка полного пояснения к вопросу tmux и отсутствие повторов после обновления карточки.
- 2026-11-22 — Проверены уведомления Claude во вложениях и восстановление учёта агентов из журнала.
- 2026-11-22 — Проверен учёт возобновлённых агентов Claude при чтении журнала и восстановлении сессии.
- 2026-11-21 — Проверены переход от таймера к тексту и удаление превью после подхваченного хода без ответа.
- 2026-11-21 — Проверено, что служебные записи Claude не занимают tmux-сессию, а новый ход и вопрос на экране подхватываются.
- 2026-11-21 — Проверены ожидание закрытия tmux, ошибка закрытия и отмена во время запуска.
- 2026-11-20 — проверено завершение фоновых агентов Claude с повтором уведомления и восстановлением позиции в журнале.
- 2026-11-20 — Проверены отметки через Rich Edit и отправка нескольких номеров одним вводом.
- 2026-11-20 — проверены автоматическая отправка выбранных ответов Claude и игнорирование старой сверки из журнала tmux.
- 2026-11-17 — после попытки отправки сообщения в текущую tmux-сессию превью перечитывается с сохранённым текстом и переносится вниз чата, в том числе после сообщения об ошибке отправки.
- 2026-11-17 — новый ход CLI сбрасывает прежнее завершение; пауза не закрывает незавершённый ответ, наблюдение принимает завершение с первого чтения.
- 2026-11-17 — меню tmux отделено от ответа CLI; проверены списки перед вопросом, ложное меню в ответе, полный контекст и переход между вопросами.
- 2026-11-12 — восстановление pipe-pane при подхвате существующей панели без отключения активной записи; текущие вопросы читаются с живого экрана.
- 2026-11-12 — перерисовка tmux не отправляется как ответ; мониторинг и автоподхват прекращаются после часа без ввода/записей CLI/нового меню.
- 2026-11-12 — перечитывание Claude включает сохранённый ответ; фоновое наблюдение по-прежнему читает только новый вывод.
- 2026-11-12 — после завершения превью живая tmux-панель ожидает новый вывод и возобновляет чтение с сохранённой позиции.
- 2026-11-11 — поле Other получает отдельные клавиши; успех требует закрытия поля после Enter.
- 2026-10-24 — проверены сохранение документов любого формата и аудио, пути в CLI, подписи, альбомы и маршрутизация голосовых.
