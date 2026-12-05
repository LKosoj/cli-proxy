# Node: app

Generated: 2026-06-17T10:46:18Z

## Purpose
Instruction node for `app` area.

## Scope
- Source glob: `app/**`
- Estimated files: 168
- Current files: 176 under `app/**` as of last review.

## Instructions for agent
- Read only files relevant to the active task.
- Prefer deterministic checks before edits.
- Keep changes minimal and validate with tests/linters where applicable.

## Source of truth
- `app/**`
- `app/__init__.py`
- `app/config_runtime/__init__.py`
- `app/events/__init__.py`
- `app/security/__init__.py`
- `app/services/__init__.py`
- `app/services/lint_evolution/schemas/classification_v1.json`
- `app/services/lint_evolution/schemas/decision_weights.yaml`
- `app/bootstrap.py`
- `app/config_runtime/adapter.py`
- `app/config_runtime/field_paths.py`
- `app/services/cli_backends/acp_backend.py`
- `app/services/cli_backends/pane_signals.py`
- `app/services/cli_backends/pane_title_status.py`
- `app/services/cli_backends/tmux_backend.py`
- `app/services/cli_backends/tmux_driver.py`
- `app/services/memory_native_hook_adapter.py`

## Module API
Детальные интерфейсы модулей этой области:

- [app/services/__init__.py](../api/app/services/__init__-py.md)
- [app/bootstrap.py](../api/app/bootstrap-py.md)
- [app/config_runtime/adapter.py](../api/app/config_runtime/adapter-py.md)
- [app/config_runtime/loader.py](../api/app/config_runtime/loader-py.md)
- [app/config_runtime/models.py](../api/app/config_runtime/models-py.md)
- [app/config_runtime/serialization.py](../api/app/config_runtime/serialization-py.md)
- [app/events/bus.py](../api/app/events/bus-py.md)
- [app/mode_dependencies.py](../api/app/mode_dependencies-py.md)
- [app/security/audit.py](../api/app/security/audit-py.md)
- [app/security/auth.py](../api/app/security/auth-py.md)
- [app/security/errors.py](../api/app/security/errors-py.md)
- [app/security/facade.py](../api/app/security/facade-py.md)
- [app/security/interfaces.py](../api/app/security/interfaces-py.md)
- [app/security/rate_limits.py](../api/app/security/rate_limits-py.md)
- [app/security/validators.py](../api/app/security/validators-py.md)
- [app/services/access_policy_service.py](../api/app/services/access_policy_service-py.md)
- [app/services/actor_identity.py](../api/app/services/actor_identity-py.md)

## When to update
- Any commit touching `app/**`.
- Any commit touching `agent/**` because this node has import/call dependency on it.
- Any commit touching `bot.py` because this node has import/call dependency on it.
- Any commit touching `config.py` because this node has import/call dependency on it.
- Any commit touching `config_example.yaml` because this node has import/call dependency on it.
- Any commit touching `desktop/**` because this node has import/call dependency on it.
- Any architecture or behavior change affecting this area.

## Related nodes
- `nodes/agent.md`
- `nodes/bot-py.md`
- `nodes/config-py.md`
- `nodes/config-example-yaml.md`
- `nodes/desktop.md`
- `nodes/i18n.md`
- `nodes/locales.md`
- `nodes/miniapp.md`
- `agent` confidence=0.95 via L0/L1/L2
- `bot.py` confidence=0.95 via L0/L2
- `config.py` confidence=0.90 via L0/L2
- `config_example.yaml` confidence=0.94 via L0
- `desktop` confidence=0.95 via L0
- `i18n` confidence=0.90 via L0/L1/L2
- `locales` confidence=0.95 via L0
- `miniapp` confidence=0.95 via L0/L1/L2

## Behavior notes
- `app/services/artifact_intent_service.py::resolve`: абсолютный `file_pattern` (LLM часто возвращает полный путь) переводится в относительный к `project_root` перед `Path.glob` — иначе `NotImplementedError('Non-relative patterns are unsupported')`; вне корня → ошибка «выходит за пределы проекта».
- `defaults.openai_decision_model` (env `OPENAI_DECISION_MODEL`, напр. `llmgateway/decision`): если задана — `artifact_intent_service.classify` сначала спрашивает Decisions API (`noul` «это запрос файла?»; < 0.5 → без chat LLM, chat нужен только для извлечения пути), а `skill_runtime_service._select_skill_ids` выбирает скиллы по `noul`-вопросу на каждый скилл (≥ 0.5, top-4 по вероятности); в том же вызове вопрос `needs_skills` — «новая задача или уточнение/ответ/подтверждение?»: < 0.5 → скиллов нет, `model_used=skills_not_needed`, auto-discovery не запускается (при `auto` без локальных скиллов тот же вопрос задаётся отдельно через `_input_needs_skills`: decision → chat — только если есть сессия и `skill_install_policy` ∈ {`allowlisted_auto`,`admin_approve`}, т.е. автопоиск реально может что-то поставить). Без decision-модели chat-селектор возвращает тот же признак `needs_skills` (критерий общий — `_NEEDS_SKILLS_RULE`); `false` → `skills_not_needed`. Ошибка/кривой ответ Decisions → прежний chat-механизм. Клиент: `openai_client.decisions`.
- `app/services/input_dispatch_service.py::stage_user_input`: простаивающая сессия с backend `tmux`, живой панелью (`has_live_tmux`) и без активного режима идёт через `_send_to_live_tmux` → `_route_mode_or_cli` (lint_evolution сохраняется), минуя оркестратор; проверка «пришли файл» остаётся (LLM только при пути в тексте); `has_live_tmux` — через `asyncio.to_thread`. `dest[DIRECT_TMUX_DEST_KEY]` → `session_run_service.run_prompt` зовёт `prepare_prompt(task_bearing=False)` (без подбора скиллов); вложения из `dest['image_paths']` дописываются `session.run_prompt` как `@`-ссылки.
- `task_bearing_cli_hook_service._selector_bypass_reason`: запрос короче 12 символов без «/» → `short_prompt`, скиллы не подбираются.
- `artifact_intent_service.resolve`: кроме `project_root` разрешены файлы из `/tmp` (`_EXTRA_ALLOWED_ROOT`); паттерн всегда переводится относительно выбранного корня (иначе `../x/*` или абсолютный путь ищутся не там); прямой путь и КАЖДОЕ совпадение glob раскрываются через `resolve()` и фильтруются `_allowed_root` + `_is_blocked_name` ДО подсчёта/листинга — симлинк наружу/на секрет не проходит и не светит имена.
- `app/services/message_buffer_service.py::flush_after_delay`: любое исключение `stage_user_input` логируется через `logger.exception` с chat_id/session_id (fire-and-forget задача; раньше терялось как «Task exception was never retrieved»).

## Owner
- project-maintainers

## Last reviewed
- 2026-12-05 — `TelegramTransportService.send_rich_message_draft` нормализует локальные ссылки (`file:///...` и `/...`) в `rich_message["markdown"]`.
- 2026-12-02 — в карточке файла Telegram все кнопки расположены перед содержимым файла.

- 2026-12-01 — Добавлено подключение `acp` (`app/services/cli_backends/acp_backend.py`): постоянный процесс `agy acp` на сессию по Agent Client Protocol (JSON-RPC через stdio), закрытие после часа простоя, `session/new`/`session/load` по `resume_token`, модель и `thought_level` через `session/set_config_option` по `configOptions` агента (старый id `модель-уровень` делится, отказ агента и недоступное значение → предупреждение без падения хода, сброс возвращает исходное значение диалога), автоподтверждение разрешений, вопросы `elicitation/create` через колбэк, прерывание `session/cancel`; `lifecycle_service` после старта продолжает прерванные выключением ходы. Поле `tools.<cli>.acp_cmd` в `config_runtime`.
- 2026-11-29 — `cli_session_history` показывает недавние диалоги Antigravity и подгружает сохранённые названия диалогов в меню Resume.
- 2026-11-27 — `TmuxExecutionBackend` отбрасывает стоящую панель `agy` по экрану простоя (`? for shortcuts` без `esc to cancel` и 0 сабагентов) даже после `blocked` и при шуме `pane.log`; `_parse_agy_pane_subagents` сохраняет имена сабагентов при скрытом поле ввода `>`; `AssistantPreviewRateLimiter` хранит отложенные обновления отдельно по каждому `owner` (сессии/топику) внутри `chat_id`.
- 2026-11-27 — `TmuxExecutionBackend._has_agy_input_prompt` принимает поле ввода `agy` с подсказкой-плейсхолдером вида `> Accept-edits mode: ...` между рамками `──`.
- 2026-11-26 — `TmuxExecutionBackend` завершает ход `agy` по экрану простоя (`? for shortcuts`, 0 сабагентов, замерший транскрипт с ответом), если сам `agy` не прислал OSC 7501 `done` (например после `blocked`).
- 2026-11-26 — Поддержана отправка множественного выбора для вопросов `agy` в `TmuxExecutionBackend.send_choice`.
- 2026-11-26 — Добавлен `app/services/cli_model_service.py` (каталог моделей/effort и подстановка флагов для `agy`, `claude`, `codex`, `grok` в headless и tmux) и `TmuxExecutionBackend.restart_for_settings`.
- 2026-11-26 — Исправлено завершение хода и фоновое наблюдение `agy` в `tmux`: фильтр служебных записей, пропуск стоящей панели и тихий сброс превью при `observe`.
- 2026-11-26 — Добавлен учёт работающих сабагентов `grok` в `headless` (`GrokJsonStreamAdapter.subagent_labels`).
- 2026-11-26 — Превью в `tmux` получает работающих сабагентов `agy` из нижней панели живого экрана (`_parse_agy_pane_subagents`).
- 2026-11-26 — Добавлено автоподтверждение экрана доверия новому каталогу для `agy` в `TmuxExecutionBackend`.
- 2026-11-26 — Добавлен сбор квот и получасовой сэмплинг для Antigravity CLI (`agy`) в `CliLimitsService`.
- 2026-11-25 — Подтверждённый журналом конец хода освобождает превью при надписи `shells still running`.
- 2026-11-25 — Автоподтверждение ответов Claude распознаёт экран с подсказкой `Answer y or n.`.
- 2026-11-25 — Превью получает работающих сабагентов из событий Claude, Codex, Grok в tmux и Antigravity в headless.
- 2026-11-25 — Добавлен перенос диалогов Antigravity и сохранение изменений отдельных запросов очереди.
- 2026-11-25 — Снимок читает только существующую панель tmux, текст очереди привязан к своей теме Telegram.
- 2026-11-25 — Добавлены чтение потока Antigravity CLI в headless и поддержка интерактивной панели tmux.
- 2026-11-24 — Монитор tmux пишет начало, ход и итог запроса в основной журнал. События CLI поступают в общую историю активности.
- 2026-11-24 — Множественный выбор в Claude Code отправляется после появления всех цифр на экране.
- 2026-11-22 — Учитываются уведомления о завершении агента Claude, сохранённые как вложения к сообщению.
- 2026-11-22 — Исправлено форматирование в модулях лимитов CLI.
- 2026-11-22 — Возобновление фонового агента Claude через SendMessage учитывается по новому идентификатору вызова.
- 2026-11-21 — Таймер превью tmux показывается с начала работы, даже пока CLI не вывел текст.
- 2026-11-21 — Фоновое наблюдение за tmux Claude пропускает служебные записи журнала после завершения хода.
- 2026-11-21 — Явное прерывание дожидается закрытия выбранной tmux-сессии, включая отмену во время запуска.
- 2026-11-20 — журнал Claude учитывает завершение известных фоновых агентов по уведомлениям.
- 2026-11-20 — Номера выбранных пунктов Claude передаются одним вводом в текущее меню tmux.
- 2026-11-20 — итоговая сверка Claude автоматически отправляется по текущему экрану tmux.
- 2026-11-17 — новый ход CLI сбрасывает прежнее завершение; пауза не закрывает незавершённый ответ, наблюдение принимает завершение с первого чтения.
- 2026-11-17 — меню tmux отделено от ответа CLI; проверены списки перед вопросом, ложное меню в ответе, полный контекст и переход между вопросами.
- 2026-11-12 — восстановление pipe-pane при подхвате существующей панели без отключения активной записи; текущие вопросы читаются с живого экрана.
- 2026-11-12 — перерисовка tmux не отправляется как ответ; мониторинг и автоподхват прекращаются после часа без ввода/записей CLI/нового меню.
- 2026-11-12 — перечитывание Claude включает сохранённый ответ; фоновое наблюдение по-прежнему читает только новый вывод.
- 2026-11-12 — после завершения превью живая tmux-панель ожидает новый вывод и возобновляет чтение с сохранённой позиции.
- 2026-11-11 — поле Other получает отдельные клавиши; успех требует закрытия поля после Enter.
- 2026-11-03 — Codex tmux capacity errors retry automatically after 60 seconds and keep retry status in the preview.
