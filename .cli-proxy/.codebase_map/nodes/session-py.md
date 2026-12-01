# Node: session.py

Generated: 2026-06-17T10:46:19Z

## Purpose
Instruction node for `session.py` area.

## Scope
- Source glob: `session.py`
- Estimated files: 1

## Instructions for agent
- Read only files relevant to the active task.
- Prefer deterministic checks before edits.
- Keep changes minimal and validate with tests/linters where applicable.

## Source of truth
- `session.py`
- `session.py`

## Module API
Детальные интерфейсы модулей этой области:

- [session.py](../api/session-py.md)

## When to update
- Any commit touching `session.py`.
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
- `nodes/miniapp.md`
- `agent` confidence=0.94 via L0
- `app` confidence=0.95 via L0/L1/L2
- `bot.py` confidence=0.66 via L0
- `config.py` confidence=0.90 via L2
- `config_example.yaml` confidence=0.77 via L0
- `desktop` confidence=0.77 via L0
- `i18n` confidence=0.90 via L1/L2
- `miniapp` confidence=0.94 via L0

## Owner
- project-maintainers

## Last reviewed
- 2026-12-01 — Добавлен backend `acp`: `Session._run_acp` запускает ход через `acp_backend.run_turn` (модель и effort передаются в `run_turn` и выставляются через `session/set_config_option`, команда без флагов; id диалога пишется в `resume_token` сразу после `session/new`/`session/load`, а при `force_fresh` основной диалог не трогается), `interrupt` шлёт `session/cancel`, `close` завершает процесс.
- 2026-11-25 — Headless передаёт в превью список работающих сабагентов из структурированного вывода CLI.
- 2026-11-25 — При сохранении очереди остаются запросы с вложениями без текста и идентификаторы запросов.
- 2026-11-25 — Headless Antigravity отправляет запрос после подтверждения ID продолженного диалога. Поток JSON читается полными строками.
- 2026-09-12T06:13:13Z
