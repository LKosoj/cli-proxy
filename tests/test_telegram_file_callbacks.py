import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.security import SecurityFacade
from app.services.session_files_service import SessionFilesService
from app.services.state_repository import JsonStateRepository
from app.services.telegram_transport import TelegramTransportService
from app.services.telegram_ui_scope import TelegramUiKey
from tg.callback_actions.files import FileActionsMixin


class _FakeQuery:
    def __init__(self) -> None:
        self.message = SimpleNamespace(chat_id=1, message_id=10)
        self.edits = []


class _FileCallbackHarness(FileActionsMixin):
    def __init__(self, bot_app) -> None:
        self.bot_app = bot_app

    async def _edit_msg(self, _context, query, text, *, reply_markup=None, md2=True):
        query.edits.append({"text": text, "reply_markup": reply_markup, "md2": md2})
        return True


def _build_app(tmp_path):
    session = SimpleNamespace(id="s1", chat_id=1, workdir=str(tmp_path))
    ui_key = TelegramUiKey.from_parts(1)
    ui_state = SimpleNamespace(
        files_dir={ui_key: str(tmp_path)},
        files_entries={},
        files_page={ui_key: 0},
        files_pending_delete={},
        files_pending_upload={},
        files_pending_rename={},
    )
    manager = SimpleNamespace(
        get_by_uid=lambda uid: session if uid == "1:s1" else None,
        get=lambda chat_id, session_id: session if int(chat_id) == 1 and session_id == "s1" else None,
    )
    app = SimpleNamespace(
        config=SimpleNamespace(
            miniapp=SimpleNamespace(max_edit_file_size_kb=5120, enable_delete=True),
            path=str(tmp_path / "config.yaml"),
        ),
        manager=manager,
        security=SecurityFacade(),
        ui_state=ui_state,
        sent_documents=[],
        sent_menus=[],
        menus=[],
    )
    (tmp_path / "config.yaml").write_text("tools: {}\n", encoding="utf-8")
    app.session_files_service = SessionFilesService(app)
    app.telegram_ui_key_from_query = lambda _query: ui_key
    app.telegram_ui_key = lambda chat_id, message_thread_id=None: TelegramUiKey.from_parts(chat_id, message_thread_id)
    app.resolve_telegram_callback_scope = lambda _query: (1, None, 1, session)

    async def _send_document(_context, *, document, **kwargs):
        app.sent_documents.append(
            {
                "content": document.read(),
                "name": getattr(document, "name", ""),
                "kwargs": dict(kwargs),
            }
        )
        return True

    async def _send_files_menu(chat_id, menu_session, context, edit_message=None, message_thread_id=None):
        app.menus.append(
            {
                "chat_id": chat_id,
                "session": menu_session,
                "edit_message": edit_message,
                "message_thread_id": message_thread_id,
            }
        )

    async def _send_menu(_context, **kwargs):
        app.sent_menus.append(dict(kwargs))

    app._send_document = _send_document
    app._send_menu = _send_menu
    app._send_files_menu = _send_files_menu
    app._start_files_upload_wait = lambda *_args, **_kwargs: None
    app._stop_files_upload_wait = lambda *_args, **_kwargs: None
    app._start_files_rename_wait = lambda *_args, **_kwargs: None
    app._stop_files_rename_wait = lambda *_args, **_kwargs: None
    return app, ui_key


def test_file_download_via_shared_session_files_service(tmp_path):
    async def _run():
        app, ui_key = _build_app(tmp_path)
        file_path = tmp_path / "artifact.bin"
        file_path.write_bytes(b"\x00\x01telegram-binary")
        app.ui_state.files_entries[ui_key] = [{"path": str(file_path), "rel_path": "artifact.bin", "is_dir": False}]

        query = _FakeQuery()
        handled = await _FileCallbackHarness(app)._cb_file_download(
            data="file_dl:0",
            chat_id=1,
            query=query,
            context=object(),
        )

        assert handled is True
        assert query.edits == []
        assert app.sent_documents == [
            {
                "content": b"\x00\x01telegram-binary",
                "name": "artifact.bin",
                "kwargs": {"chat_id": 1},
            }
        ]

    asyncio.run(_run())


async def _open_card(tmp_path, name: str, content: bytes):
    app, ui_key = _build_app(tmp_path)
    (tmp_path / name).write_bytes(content)
    app.ui_state.files_entries[ui_key] = [{"path": str(tmp_path / name), "rel_path": name, "is_dir": False}]
    handled = await _FileCallbackHarness(app)._cb_file_pick(
        data="file_pick:0", chat_id=1, query=_FakeQuery(), context=object(),
    )
    assert handled is True
    assert len(app.sent_menus) == 1
    return app.sent_menus[0]


def test_file_card_shows_text_preview_with_actions(tmp_path):
    menu = asyncio.run(_open_card(tmp_path, "main.py", b"print('```')\n"))

    assert menu["chat_id"] == 1
    assert "📄 main\\.py" in menu["text"]
    assert "````py\nprint('```')\n````" in menu["text"]
    rows = [[button.callback_data for button in row] for row in menu["reply_markup"].inline_keyboard]
    assert rows == [["file_dl:0", "file_rename:0", "file_del:0"], ["file_nav:refresh"]]


def test_long_file_card_sends_all_buttons_before_preview(tmp_path):
    async def run():
        menu = await _open_card(tmp_path, "long.txt", b"line\n" * 4000)
        app = SimpleNamespace(state_repository=JsonStateRepository(str(tmp_path / "state.sqlite3")))
        service = TelegramTransportService(app)
        app._send_message = service.send_message
        post = AsyncMock(return_value=SimpleNamespace(message_id=11))
        context = SimpleNamespace(bot=SimpleNamespace(_post=post, send_message=AsyncMock()))

        await service.send_menu(context, **menu)

        assert post.await_args.args == ("sendRichMessage",)
        markdown = post.await_args.kwargs["data"]["rich_message"]["markdown"]
        header, preview = markdown.split("```txt\n", 1)
        assert preview.startswith("line\n")
        for action in ("file_dl:0", "file_rename:0", "file_del:0", "file_nav:refresh"):
            assert f'data="{action}"' in header

    asyncio.run(run())


def test_file_card_truncates_preview_to_20kb_without_breaking_utf8(tmp_path):
    # 'я' — 2 байта; 20 КБ режут последний символ пополам.
    menu = asyncio.run(_open_card(tmp_path, "notes.txt", b"a" + "я".encode() * 12000))

    assert "Показаны первые 20 КБ." in menu["text"]
    preview = menu["text"].split("```txt\n", 1)[1].split("\n```", 1)[0]
    assert preview == "a" + "я" * 10239


def test_file_card_reads_only_preview_head_of_large_file(tmp_path, monkeypatch):
    original_open = open
    reads = []

    class _Spy:
        def __init__(self, handle):
            self._handle = handle

        def read(self, *args):
            reads.append(args)
            return self._handle.read(*args)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

    def spy_open(path, mode="r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        return _Spy(handle) if str(path).endswith("big.log") and "b" in mode else handle

    monkeypatch.setattr("builtins.open", spy_open)
    menu = asyncio.run(_open_card(tmp_path, "big.log", b"line\n" * 100_000))

    assert reads == [(20 * 1024,)]
    assert "Размер: 488.3 КБ" in menu["text"]
    assert "Показаны первые 20 КБ." in menu["text"]


def test_file_card_escapes_name_and_language(tmp_path):
    menu = asyncio.run(_open_card(tmp_path, "__a__.p`y", b"x\n"))

    assert "📄 \\_\\_a\\_\\_\\.p\\`y" in menu["text"]
    assert "```py\nx\n```" in menu["text"]


def test_file_card_hides_preview_for_binary(tmp_path):
    menu = asyncio.run(_open_card(tmp_path, "data.dat", b"\x00\x01\x02"))

    assert "Бинарный файл — превью недоступно." in menu["text"]
    assert "```" not in menu["text"]
    assert menu["reply_markup"].inline_keyboard[0][0].callback_data == "file_dl:0"


def test_file_rename_current_dir_and_refuses_root(tmp_path):
    async def _run():
        app, ui_key = _build_app(tmp_path)
        started = []
        app._start_files_rename_wait = lambda _chat_id, path, *_args, **_kwargs: started.append(path)
        harness = _FileCallbackHarness(app)

        root_query = _FakeQuery()
        await harness._cb_file_rename(data="file_rename:cur", chat_id=1, query=root_query, context=object())
        assert root_query.edits[-1]["text"] == "Нельзя переименовать корневую рабочую директорию."
        assert started == []

        nested = tmp_path / "nested"
        nested.mkdir()
        app.ui_state.files_dir[ui_key] = str(nested)
        await harness._cb_file_rename(data="file_rename:cur", chat_id=1, query=_FakeQuery(), context=object())
        assert started == [str(nested)]

    asyncio.run(_run())


def test_file_delete_confirmation_keeps_callback_data_and_uses_recursive_service_delete(tmp_path):
    async def _run():
        app, ui_key = _build_app(tmp_path)
        target_dir = tmp_path / "nested"
        target_dir.mkdir()
        (target_dir / "child.txt").write_text("content", encoding="utf-8")
        app.ui_state.files_entries[ui_key] = [{"path": str(target_dir), "rel_path": "nested", "is_dir": True}]

        harness = _FileCallbackHarness(app)
        confirm_query = _FakeQuery()
        handled = await harness._cb_file_del(data="file_del:0", chat_id=1, query=confirm_query, context=object())

        assert handled is True
        assert confirm_query.edits[-1]["text"] == "Удалить nested? Подтвердите:"
        buttons = confirm_query.edits[-1]["reply_markup"].inline_keyboard[0]
        assert [button.callback_data for button in buttons] == ["file_del_confirm", "file_del_cancel"]

        delete_query = _FakeQuery()
        handled = await harness._cb_file_del_confirm(
            data="file_del_confirm",
            chat_id=1,
            query=delete_query,
            context=object(),
        )

        assert handled is True
        assert not target_dir.exists()
        assert delete_query.edits[0]["text"] == "Удалено."
        assert len(app.menus) == 1

    asyncio.run(_run())


def test_file_refresh_keeps_directory_and_page(tmp_path):
    async def run():
        app, ui_key = _build_app(tmp_path)
        app.ui_state.files_dir[ui_key] = str(tmp_path / "subdir")
        app.ui_state.files_page[ui_key] = 2
        query = _FakeQuery()
        handler = _FileCallbackHarness(app)
        await handler._cb_file_nav(data="file_nav:refresh", chat_id=1, query=query, context=SimpleNamespace())
        assert app.ui_state.files_dir[ui_key] == str(tmp_path / "subdir")
        assert app.ui_state.files_page[ui_key] == 2
        assert app.menus[0]["edit_message"] is query
    asyncio.run(run())
