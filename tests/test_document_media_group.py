import asyncio
import types

import pytest

from bot import BotApp
from config import AppConfig, DefaultsConfig, MCPConfig, TelegramConfig, ToolConfig


def _build_app(tmp_path):
    cfg = AppConfig(
        telegram=TelegramConfig(token="", whitelist_chat_ids=[1], admlist_chat_ids=[1]),
        tools={
            "dummy": ToolConfig(
                name="dummy",
                mode="headless",
                cmd=["bash", "-lc", "cat"],
            )
        },
        defaults=DefaultsConfig(
            workdir=str(tmp_path),
            state_path=str(tmp_path / "state.json"),
            toolhelp_path=str(tmp_path / "toolhelp.json"),
            log_path=str(tmp_path / "bot.log"),
        ),
        mcp=MCPConfig(enabled=False),
        mcp_clients=[],
        presets=[],
        path=str(tmp_path / "config.yaml"),
    )
    app = BotApp(cfg)
    app.get_runtime_by_capability("message_tracking").record_message = lambda *_args, **_kwargs: None
    return app


def _install_authorized_route(app, session):
    route = types.SimpleNamespace(
        reply_chat_id=1,
        owner_chat_id=1,
        message_thread_id=None,
        session_uid=None,
        session=session,
        reply_kwargs=lambda: {"chat_id": 1},
    )
    app.ensure_telegram_inbound_authorized = lambda _update, _ctx, **_kwargs: asyncio.sleep(
        0,
        result=route,
    )
    app.ensure_telegram_inbound_session = lambda _update, _ctx, auto_create=False: asyncio.sleep(
        0,
        result=(None, session),
    )
    return route


def _capture_staged_input(app):
    captured = {"calls": []}

    async def _flush_buffer(_chat_id, _session, _ctx):
        return None

    async def _stage_user_input(_session, payload, _chat_id, _ctx, *, dest=None, image_path=None, image_paths=None):
        _ = image_path, image_paths
        captured["calls"].append({"payload": payload, "dest": dict(dest or {})})

    app._flush_buffer = _flush_buffer
    app._stage_user_input = _stage_user_input
    return captured


def _document_context(data: bytes):
    class _FakeFile:
        async def download_as_bytearray(self):
            return bytearray(data)

    async def _get_file(_file_id):
        return _FakeFile()

    async def _send_message(**_kwargs):
        return types.SimpleNamespace(message_id=1)

    return types.SimpleNamespace(bot=types.SimpleNamespace(get_file=_get_file, send_message=_send_message))


def _document_update(doc, *, caption: str = "", media_group_id: str = ""):
    return types.SimpleNamespace(
        effective_chat=types.SimpleNamespace(id=1),
        effective_user=types.SimpleNamespace(id=10),
        message=types.SimpleNamespace(document=doc, caption=caption, media_group_id=media_group_id),
    )


def _assert_payload_uses_saved_attachment(payload: str, tmp_path, marker: str, data: bytes) -> None:
    assert marker not in payload
    attachment_ref = next(line for line in payload.splitlines() if line.startswith("@"))
    assert attachment_ref.startswith("@.cli-proxy/.attachments/")
    saved_path = tmp_path / attachment_ref[1:]
    assert saved_path.read_bytes() == data


def test_on_document_media_group_combines_text_documents_into_single_payload(tmp_path):
    async def _run():
        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        route = types.SimpleNamespace(
            reply_chat_id=1,
            owner_chat_id=1,
            message_thread_id=None,
            session_uid=None,
            session=session,
            reply_kwargs=lambda: {"chat_id": 1},
        )
        app.ensure_telegram_inbound_authorized = lambda _update, _ctx, **_kwargs: asyncio.sleep(
            0,
            result=route,
        )
        app.ensure_telegram_inbound_session = lambda _update, _ctx, auto_create=False: asyncio.sleep(
            0,
            result=(None, session),
        )
        app.manager.get = lambda _chat_id, _sid: session

        captured = {"calls": []}

        async def _flush_buffer(_chat_id, _session, _ctx):
            return None

        async def _stage_user_input(_session, payload, _chat_id, _ctx, *, dest=None, image_path=None, image_paths=None):
            _ = image_path, image_paths
            captured["calls"].append({"payload": payload, "dest": dict(dest or {})})

        app._flush_buffer = _flush_buffer
        app._stage_user_input = _stage_user_input

        class _FakeFile:
            def __init__(self, data: bytes):
                self._data = data

            async def download_as_bytearray(self):
                return bytearray(self._data)

        async def _get_file(file_id):
            if file_id == "d1":
                return _FakeFile(b"first-content")
            return _FakeFile(b"second-content")

        async def _send_message(**_kwargs):
            return types.SimpleNamespace(message_id=1)

        ctx = types.SimpleNamespace(bot=types.SimpleNamespace(get_file=_get_file, send_message=_send_message))

        doc1 = types.SimpleNamespace(
            file_id="d1",
            file_name="a.txt",
            file_unique_id="uniq1",
            file_size=20,
            mime_type="text/plain",
        )
        doc2 = types.SimpleNamespace(
            file_id="d2",
            file_name="b.md",
            file_unique_id="uniq2",
            file_size=20,
            mime_type="text/markdown",
        )
        upd1 = types.SimpleNamespace(
            effective_chat=types.SimpleNamespace(id=1),
            message=types.SimpleNamespace(document=doc1, caption="Сводка", media_group_id="g1"),
        )
        upd2 = types.SimpleNamespace(
            effective_chat=types.SimpleNamespace(id=1),
            message=types.SimpleNamespace(document=doc2, caption="", media_group_id="g1"),
        )

        await app.on_document(upd1, ctx)
        await app.on_document(upd2, ctx)
        assert captured["calls"] == []
        assert (1, "g1") in app.media_group_documents

        await app._flush_media_groups_for_chat(1)
        await asyncio.sleep(0)

        assert len(captured["calls"]) == 1
        payload = captured["calls"][0]["payload"]
        assert "Сводка" in payload
        assert "===== Вложение: a.txt =====" in payload
        assert "===== Вложение: b.md =====" in payload
        assert "first-content" in payload
        assert "second-content" in payload
        assert (1, "g1") not in app.media_group_documents

    asyncio.run(_run())


def test_on_document_large_text_document_saves_attachment_and_passes_at_path(tmp_path):
    async def _run():
        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        _install_authorized_route(app, session)

        large_data = b"BEGIN-LARGE-CONTENT\n" + b"x" * (5 * 1024)
        captured = _capture_staged_input(app)
        ctx = _document_context(large_data)
        doc = types.SimpleNamespace(
            file_id="d1",
            file_name="large.md",
            file_unique_id="uniq1",
            file_size=None,
            mime_type="text/markdown",
        )

        await app.on_document(_document_update(doc, caption="Смотри файл"), ctx)

        assert len(captured["calls"]) == 1
        payload = captured["calls"][0]["payload"]
        assert "Смотри файл" in payload
        assert "===== Вложение: large.md =====" in payload
        _assert_payload_uses_saved_attachment(payload, tmp_path, "BEGIN-LARGE-CONTENT", large_data)

    asyncio.run(_run())


def test_on_document_media_group_large_text_document_uses_attachment_path(tmp_path):
    async def _run():
        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        _install_authorized_route(app, session)
        app.manager.get = lambda _chat_id, _sid: session

        large_data = b"GROUP-LARGE-CONTENT\n" + b"y" * (5 * 1024)
        captured = _capture_staged_input(app)
        ctx = _document_context(large_data)
        doc = types.SimpleNamespace(
            file_id="d1",
            file_name="large.log",
            file_unique_id="uniq1",
            file_size=999999,
            mime_type="text/plain",
        )

        await app.on_document(_document_update(doc, caption="Группа", media_group_id="g1"), ctx)
        await app._flush_media_groups_for_chat(1)
        await asyncio.sleep(0)

        assert len(captured["calls"]) == 1
        payload = captured["calls"][0]["payload"]
        assert "Группа" in payload
        assert "===== Вложение: large.log =====" in payload
        _assert_payload_uses_saved_attachment(payload, tmp_path, "GROUP-LARGE-CONTENT", large_data)

    asyncio.run(_run())


@pytest.mark.parametrize(
    "kind,filename,mime_type",
    [
        ("audio", "recording.mp3", "audio/mpeg"),
        ("audio", None, "audio/wav"),
        ("voice", None, "audio/ogg"),
        ("voice", None, None),
        ("document", "recording.MP3", "application/octet-stream"),
        ("document", "recording.bin", "audio/flac"),
        ("document", "report.pdf", "application/pdf"),
        ("document", "schedule.xml", "application/xml"),
        ("document", "page.html", "text/html"),
        ("document", "page.htm", "text/html"),
        ("document", "slides.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
        ("document", "schedule.mpp", "application/vnd.ms-project"),
        ("document", "schedule.mppx", "application/octet-stream"),
        ("document", "data.custom", "application/octet-stream"),
    ],
)
@pytest.mark.parametrize("media_group_id", ["", "audio-album"])
def test_file_saves_bytes_and_passes_caption_and_path(tmp_path, kind, filename, mime_type, media_group_id):
    async def _run():
        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        _install_authorized_route(app, session)
        app.manager.get = lambda _chat_id, _sid: session
        captured = _capture_staged_input(app)
        data = b"AUDIO-BINARY-CONTENT\x00\xff"
        media = types.SimpleNamespace(file_id="a1", file_size=len(data), mime_type=mime_type)
        if kind != "voice":
            media.file_name = filename
        update = _document_update(None, caption="Разбери запись", media_group_id=media_group_id)
        setattr(update.message, kind, media)
        ctx = _document_context(data)

        await app.on_document(update, ctx)
        if media_group_id:
            assert captured["calls"] == []
            await app._flush_media_groups_for_chat(1)
            await asyncio.sleep(0)

        assert len(captured["calls"]) == 1
        payload = captured["calls"][0]["payload"]
        assert "Разбери запись" in payload
        _assert_payload_uses_saved_attachment(payload, tmp_path, "AUDIO-BINARY-CONTENT", data)
        if filename:
            assert filename in payload
        elif mime_type == "audio/wav":
            assert ".wav" in payload
        elif kind == "voice":
            assert ".ogg" in payload or ".oga" in payload

    asyncio.run(_run())


@pytest.mark.parametrize("image_first", [True, False])
def test_mixed_album_sends_one_request_with_direct_topic(tmp_path, image_first):
    async def run():
        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        app.manager.get = lambda *_: session
        calls = []

        async def stage(*args, **kwargs):
            calls.append((args, kwargs))

        app._stage_user_input = stage
        app._flush_buffer = lambda *_: asyncio.sleep(0)
        common = dict(chat_id=1, media_group_id="g", session_id="s1", session_uid=None,
                      owner_chat_id=1, context=object(), direct_messages_topic_id=42)

        async def image():
            await app._add_media_group_image(**common, image_path="/image.jpg", caption="")

        async def document():
            await app._add_media_group_document(**common, block="document", caption="caption")
        for add in ([image, document] if image_first else [document, image]):
            await add()
        await app._flush_media_group((1, "g"))
        assert len(calls) == 1
        assert calls[0][0][1] == "caption\n\ndocument"
        assert calls[0][1]["image_paths"] == ["/image.jpg"]
        assert calls[0][1]["dest"]["direct_messages_topic_id"] == 42
    asyncio.run(run())


@pytest.mark.parametrize("change", ["expired", "timer", "cancelled", "replaced", "moved", "valid"])
def test_pending_upload_is_bound_before_download(tmp_path, change, monkeypatch):
    async def run():
        import time
        from app.services.telegram_ui_scope import TelegramUiKey

        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        _install_authorized_route(app, session)
        captured = _capture_staged_input(app)
        key = TelegramUiKey.from_parts(1, None)
        started = time.time()
        clock = types.SimpleNamespace(time=lambda: started + 119)
        monkeypatch.setattr("tg.file_upload_handler.time", clock)
        pending = {"dir": str(tmp_path), "root": str(tmp_path), "expires_at": started + 120}
        app.ui_state.files_pending_upload[key] = pending
        ctx = _document_context(b"content")
        original_get = ctx.bot.get_file

        async def get_file(file_id):
            result = await original_get(file_id)
            if change == "expired":
                clock.time = lambda: started + 122
            elif change == "timer":
                clock.time = lambda: started + 122
                await app._files_upload_wait_expire(1, None, pending["expires_at"], ctx)
                assert key not in app.ui_state.files_pending_upload
            elif change == "cancelled":
                app.ui_state.files_pending_upload.pop(key)
            elif change == "replaced":
                app.ui_state.files_pending_upload[key] = dict(pending)
            elif change == "moved":
                pending["dir"] = str(tmp_path / "other")
            return result

        ctx.bot.get_file = get_file
        doc = types.SimpleNamespace(file_id="d", file_name="file.txt", file_size=7, mime_type="text/plain")
        await app.on_document(_document_update(doc), ctx)
        assert not captured["calls"]
        assert (tmp_path / "file.txt").exists() == (change == "valid")
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["photo", "image_document"])
@pytest.mark.parametrize("grouped", [False, True])
def test_image_reply_keeps_direct_topic(tmp_path, kind, grouped):
    async def run():
        app = _build_app(tmp_path)
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        route = _install_authorized_route(app, session)
        route.direct_messages_topic_id = 42
        app.manager.get = lambda *_: session
        calls = []

        async def stage(*args, **kwargs):
            calls.append(kwargs)

        app._stage_user_input = stage
        app._flush_buffer = lambda *_: asyncio.sleep(0)
        ctx = _document_context(b"image")
        item = types.SimpleNamespace(file_id="image", file_unique_id="unique", file_size=5,
                                     file_name="image.jpg", mime_type="image/jpeg")
        update = _document_update(item if kind == "image_document" else None,
                                  media_group_id="group" if grouped else "")
        if kind == "photo":
            update.message.photo = [item]
            await app.on_photo(update, ctx)
        else:
            await app.on_document(update, ctx)
        if grouped:
            await app._flush_media_group((1, "group"))
        assert len(calls) == 1
        assert calls[0]["dest"]["direct_messages_topic_id"] == 42
    asyncio.run(run())


@pytest.mark.parametrize("fail_download", [False, True])
@pytest.mark.parametrize("kind", ["document", "photo"])
def test_album_waits_for_received_element_download(tmp_path, fail_download, kind):
    async def run():
        app = _build_app(tmp_path)
        app.media_group_idle_sec = 0.02
        session = types.SimpleNamespace(id="s1", workdir=str(tmp_path))
        _install_authorized_route(app, session)
        app.manager.get = lambda *_: session
        captured = _capture_staged_input(app)

        async def stage(_session, payload, _chat_id, _context, *, dest=None, image_paths=None):
            captured["calls"].append({"payload": payload, "images": image_paths or []})

        app._stage_user_input = stage
        started = asyncio.Event()
        release = asyncio.Event()
        context = _document_context(b"first")

        class SlowFile:
            async def download_as_bytearray(self):
                started.set()
                await release.wait()
                if fail_download:
                    raise RuntimeError("download failed")
                return bytearray(b"second")

        original_get = context.bot.get_file

        async def get_file(file_id):
            return SlowFile() if file_id == "slow" else await original_get(file_id)

        context.bot.get_file = get_file
        first = types.SimpleNamespace(file_id="first", file_name="first.txt", file_size=5, mime_type="text/plain")
        second = types.SimpleNamespace(file_id="slow", file_unique_id="second", file_name="second.txt",
                                       file_size=6, mime_type="text/plain")
        await app.on_document(_document_update(first, media_group_id="group"), context)
        if kind == "photo":
            update = _document_update(None, media_group_id="group")
            update.message.photo = [second]
            task = asyncio.create_task(app.on_photo(update, context))
        else:
            task = asyncio.create_task(app.on_document(_document_update(second, media_group_id="group"), context))
        await started.wait()
        await asyncio.sleep(0.06)
        assert captured["calls"] == []
        release.set()
        await task
        await asyncio.sleep(0.06)
        assert len(captured["calls"]) == 1
        assert "first" in captured["calls"][0]["payload"]
        if kind == "document":
            assert ("second" in captured["calls"][0]["payload"]) is not fail_download
        else:
            assert bool(captured["calls"][0]["images"]) is not fail_download
        assert not app.media_group_downloads

    asyncio.run(run())
