"""Поддельный `agy acp` для тестов: повторяет сообщения из живой разведки agy 1.5.21.

Каждое полученное сообщение пишется строкой JSON в файл из FAKE_ACP_LOG.
Поведение хода выбирается текстом запроса:
- `ask` / `ask-multi` — вопрос через elicitation/create, ответ попадает в текст;
- `slow` — ждёт session/cancel и отвечает stopReason=cancelled;
- `stuck` — игнорирует session/cancel;
- `executor-error` — ошибка исполнителя в конце текста при end_turn;
- `crash` — процесс падает с сообщением в stderr;
- `settings` — ответ `settings: <модель>/<уровень>` с текущими настройками;
- иначе — инструмент с запросом разрешения и ответ `echo: <текст>`.

Модель и уровень рассуждений меняются через session/set_config_option, как в agy:
список уровней свой у каждой модели, у `orchestrator` уровней нет; `gemini-4-locked`
есть в списке, но agy её отклоняет; установка `gemini-4-slow` отвечает через секунду.
"""

import json
import os
import sys
import threading
import time
import uuid

LOG_PATH = os.environ["FAKE_ACP_LOG"]
_write_lock = threading.Lock()
_responses = {}
_responses_cond = threading.Condition()
_cancelled = threading.Event()
_sessions = {}
_next_request_id = [0]
_THINKING = ["low", "medium", "high", "xhigh"]
_settings = {"model": "gemini-4-neon", "thought_level": "medium"}


def config_options():
    options = [{"id": "model", "name": "Model", "category": "model", "type": "select",
                "currentValue": _settings["model"],
                "options": [{"value": "gemini-4-neon", "name": "Neon"}, {"value": "gemini-4-pro", "name": "Pro"},
                            {"value": "orchestrator", "name": "Orchestrator"},
                            {"value": "gemini-4-locked", "name": "Locked"}, {"value": "gemini-4-slow", "name": "Slow"}]}]
    if _settings["model"] != "orchestrator":
        options.append({"id": "thought_level", "name": "Thinking", "category": "thought_level", "type": "select",
                        "currentValue": _settings["thought_level"],
                        "options": [{"value": value, "name": value} for value in _THINKING]})
    options.append({"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
                    "options": [{"value": "default", "name": "Default"}]})
    return options


def log(message):
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(message, ensure_ascii=False) + "\n")


def send(message):
    with _write_lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def update(session_id, payload):
    send({"method": "session/update", "params": {"sessionId": session_id, "update": payload}})


def chunk(session_id, text, kind="agent_message_chunk"):
    update(session_id, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})


def ask_client(method, params):
    _next_request_id[0] += 1
    request_id = str(_next_request_id[0])
    send({"id": request_id, "method": method, "params": params})
    with _responses_cond:
        while request_id not in _responses:
            _responses_cond.wait()
        return _responses.pop(request_id)


def run_prompt(request_id, params):
    session_id = params["sessionId"]
    text = params["prompt"][0]["text"].strip().split()[-1]
    _sessions.setdefault(session_id, []).append(text)
    _cancelled.clear()
    update(session_id, {"sessionUpdate": "usage_update", "used": 10, "size": 1000})
    if text == "crash":
        sys.stderr.write("fatal: executor exploded\n")
        sys.stderr.flush()
        os._exit(3)
    if text == "slow":
        chunk(session_id, "counting 1")
        _cancelled.wait(10)
        send({"id": request_id, "result": {"stopReason": "cancelled"}})
        return
    if text == "stuck":
        chunk(session_id, "stuck")
        return
    if text == "settings":
        chunk(session_id, f"settings: {_settings['model']}/{_settings['thought_level']}")
        send({"id": request_id, "result": {"stopReason": "end_turn"}})
        return
    if text == "executor-error":
        chunk(session_id, "partial\n⚠ agent executor error: quota exhausted\n")
        send({"id": request_id, "result": {"stopReason": "end_turn"}})
        return
    if text in ("ask", "ask-multi"):
        tool_id = "call_ask"
        update(session_id, {
            "sessionUpdate": "tool_call", "toolCallId": tool_id, "name": "ask_question",
            "status": "in_progress", "kind": "other", "title": "Run ask_question",
            "rawInput": {"questions": [{"question": "Which color?", "options": ["Red", "Blue"]}]},
        })
        if text == "ask":
            schema = {"q1": {"type": "string", "title": "Which color?", "oneOf": [
                {"const": "1", "title": "Red"}, {"const": "2", "title": "Blue"},
            ]}, "q1_other": {"type": "string", "title": "Other"}}
        else:
            schema = {"q1": {"type": "array", "title": "Which colors?", "items": {"enum": ["Red", "Blue", "Green"]}},
                      "q1_other": {"type": "string", "title": "Other"}}
        reply = ask_client("elicitation/create", {
            "sessionId": session_id, "toolCallId": tool_id, "mode": "form",
            "message": "The agent has a question.", "requestedSchema": {"type": "object", "properties": schema},
        })
        update(session_id, {"sessionUpdate": "tool_call_update", "toolCallId": tool_id, "name": "ask_question",
                            "status": "completed", "kind": "other", "title": "Run ask_question"})
        chunk(session_id, "answer=" + json.dumps(reply.get("result"), sort_keys=True))
        send({"id": request_id, "result": {"stopReason": "end_turn"}})
        return
    tool_id = "call_cmd"
    tool_call = {"sessionUpdate": "tool_call", "toolCallId": tool_id, "name": "run_command",
                 "status": "pending", "kind": "execute", "title": "echo ok",
                 "rawInput": {"CommandLine": "echo ok"}}
    update(session_id, tool_call)
    reply = ask_client("session/request_permission", {
        "sessionId": session_id, "toolCall": tool_call,
        "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny", "name": "Deny", "kind": "reject_once"}],
    })
    status = "completed" if reply.get("result", {}).get("outcome", {}).get("optionId") == "allow" else "failed"
    update(session_id, {**tool_call, "sessionUpdate": "tool_call_update", "status": status})
    chunk(session_id, "thinking about it", kind="agent_thought_chunk")
    chunk(session_id, "echo: ")
    chunk(session_id, text)
    send({"id": request_id, "result": {"stopReason": "end_turn"}})


def main():
    for raw in sys.stdin:
        message = json.loads(raw)
        log(message)
        method = message.get("method")
        if method is None:
            with _responses_cond:
                _responses[str(message["id"])] = message
                _responses_cond.notify_all()
            continue
        params = message.get("params") or {}
        if method == "initialize":
            send({"id": message["id"], "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
        elif method == "session/new":
            session_id = str(uuid.uuid4())
            _sessions[session_id] = []
            send({"id": message["id"], "result": {"sessionId": session_id, "configOptions": config_options()}})
        elif method == "session/load":
            session_id = params["sessionId"]
            if session_id == "missing":
                send({"id": message["id"], "error": {"code": -32002, "message": "conversation not found"}})
                continue
            # Повтор истории приходит до ответа на session/load.
            update(session_id, {"sessionUpdate": "user_message_chunk",
                                "content": {"type": "text", "text": "old question"}})
            chunk(session_id, "old answer")
            send({"id": message["id"], "result": {"configOptions": config_options()}})
            update(session_id, {"sessionUpdate": "available_commands_update", "availableCommands": []})
        elif method == "session/prompt":
            threading.Thread(target=run_prompt, args=(message["id"], params), daemon=True).start()
        elif method == "session/set_config_option":
            values = [item["value"] for option in config_options() if option["id"] == params["configId"]
                      for item in option["options"]]
            if params["value"] == "gemini-4-slow":
                time.sleep(1)
            if params["value"] not in values or params["value"] == "gemini-4-locked":
                send({"id": message["id"], "error": {"code": -32602, "message": "unknown config option"}})
                continue
            _settings[params["configId"]] = params["value"]
            send({"id": message["id"], "result": {"configOptions": config_options()}})
        elif method == "session/cancel":
            _cancelled.set()
        else:
            send({"id": message["id"], "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    main()
