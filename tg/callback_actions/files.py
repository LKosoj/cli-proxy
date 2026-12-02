"""Files-menu callback actions."""

import codecs
import io
import logging
import os
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.services.redaction import redact_text
from app.services.session_files_service import BINARY_EXTENSIONS, FileTypeError, FilesServiceError, PathValidationError
from i18n import t, lang_from_query
from tg.files_service_adapter import files_rel_path, resolve_files_payload, session_files_service, session_uid_for_files
from tg.markdown import escape_markdown_v2_all


_SEND_LIMIT_BYTES = 45 * 1024 * 1024
_PREVIEW_LIMIT_BYTES = 20 * 1024


def _preview_markdown(name: str, raw: bytes, size: int, lang: str) -> str:
    """Первые 20 КБ (raw) текстового файла блоком кода; для бинарных — только пометка."""
    if os.path.splitext(name)[1].lower() in BINARY_EXTENSIONS or b"\x00" in raw[:8192]:
        return t('msg.files.preview_binary', lang)
    try:
        # final=False: обрезка по 20 КБ может разрезать многобайтный символ — хвост отбрасываем.
        text = codecs.getincrementaldecoder("utf-8")().decode(raw[:_PREVIEW_LIMIT_BYTES], final=False)
    except UnicodeDecodeError:
        return t('msg.files.preview_binary', lang)
    if not text.strip():
        return t('msg.files.preview_empty', lang)
    text = redact_text(text)
    longest_ticks = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest_ticks + 1)
    language = re.sub(r"[^a-z0-9+_-]", "", os.path.splitext(name)[1].lower())
    block = f"{fence}{language}\n{text.rstrip(chr(10))}\n{fence}"
    if size > _PREVIEW_LIMIT_BYTES:
        block += "\n" + t('msg.files.preview_truncated', lang, kb=_PREVIEW_LIMIT_BYTES // 1024)
    return block


class FileActionsMixin:
    def _ui_key(self, chat_id: int, query):
        return self.bot_app.telegram_ui_key_from_query(query) or self.bot_app.telegram_ui_key(int(chat_id))

    def _current_scope(self, chat_id: int, query):
        resolver = getattr(self.bot_app, "resolve_telegram_callback_scope", None)
        if callable(resolver):
            reply_chat_id, thread_id, owner_chat_id, session = resolver(query)
            return reply_chat_id, thread_id, owner_chat_id, session
        return chat_id, None, chat_id, None

    def _current_scope_session(self, chat_id: int, query):
        _reply_chat_id, _thread_id, _owner_chat_id, session = self._current_scope(chat_id, query)
        return session

    @staticmethod
    def _path_validation_text(exc: FilesServiceError, *, default: str, lang: str = 'ru') -> str:
        if isinstance(exc, PathValidationError) and "escapes" in str(exc):
            return t('msg.files.escapes_workdir', lang)
        return default

    async def _cb_file_save_here(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        target_dir = self.bot_app.ui_state.files_dir.get(ui_key, session.workdir)
        session_uid = session_uid_for_files(owner_chat_id, session)
        rel_path = files_rel_path(session, target_dir)
        try:
            meta = await resolve_files_payload(
                session_files_service(self.bot_app).meta(
                    owner_chat_id,
                    session_uid,
                    rel_path,
                    protect_sensitive=False,
                )
            )
        except FilesServiceError as exc:
            await self._edit_msg(context, query, self._path_validation_text(exc, default=t('msg.files.dir_unavailable', lang), lang=lang))
            return True
        if not bool(meta.get("is_dir")):
            await self._edit_msg(context, query, t('msg.files.dir_unavailable', lang))
            return True
        self.bot_app._start_files_upload_wait(
            chat_id,
            target_dir,
            session.workdir,
            context,
            message_thread_id=ui_key.message_thread_id,
        )
        await self.bot_app._send_files_menu(
            chat_id,
            session,
            context,
            edit_message=query,
            message_thread_id=ui_key.message_thread_id,
        )
        return True

    def _file_entry(self, chat_id: int, query, data: str):
        """Resolve ``<prefix>:<idx>`` callback data to (lang, ui_key, entry, session, owner_chat_id, rel_path)."""
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        idx = int(str(data).split(":", 1)[1])
        items = self.bot_app.ui_state.files_entries.get(ui_key, [])
        item = items[idx] if 0 <= idx < len(items) else None
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        rel_path = ""
        if item is not None and session:
            path = item.get("path") if isinstance(item, dict) else item
            rel_path = item.get("rel_path") if isinstance(item, dict) else None
            rel_path = str(rel_path or files_rel_path(session, path))
        return lang, ui_key, item, session, owner_chat_id, rel_path

    async def _download_file(self, owner_chat_id: int, session, rel_path: str, *, head_bytes=None):
        return await resolve_files_payload(
            session_files_service(self.bot_app).download(
                owner_chat_id,
                session_uid_for_files(owner_chat_id, session),
                rel_path,
                allow_binary=True,
                max_size_bytes=_SEND_LIMIT_BYTES,
                protect_sensitive=False,
                head_bytes=head_bytes,
            )
        )

    async def _cb_file_pick(self, *, data: str, chat_id: int, query, context) -> bool:
        """Карточка файла: превью текста + скачать/переименовать/удалить/назад."""
        lang, ui_key, item, session, owner_chat_id, rel_path = self._file_entry(chat_id, query, data)
        if item is None:
            await self._edit_msg(context, query, t('msg.files.file_not_found', lang))
            return True
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        name = os.path.basename(rel_path)
        try:
            payload = await self._download_file(owner_chat_id, session, rel_path, head_bytes=_PREVIEW_LIMIT_BYTES)
        except FilesServiceError as exc:
            await self._edit_msg(context, query, self._path_validation_text(exc, default=t('msg.files.file_not_found', lang), lang=lang))
            return True
        size = int(payload.get("size") or 0)
        safe_name = escape_markdown_v2_all(name).replace("<", "\\<")
        text = t('msg.files.card', lang, name=safe_name, size=f"{size / 1024:.1f}")
        text += "\n\n" + _preview_markdown(name, bytes(payload.get("content") or b""), size, lang)
        idx = str(data).split(":", 1)[1]
        actions = [
            InlineKeyboardButton(t('btn.files.rename', lang), callback_data=f"file_rename:{idx}"),
            InlineKeyboardButton(t('btn.files.delete', lang), callback_data=f"file_del:{idx}"),
        ]
        if size > _SEND_LIMIT_BYTES:
            text += "\n\n" + t('msg.files.file_too_large', lang)
        else:
            actions.insert(0, InlineKeyboardButton(t('btn.files.download', lang), callback_data=f"file_dl:{idx}"))
        keyboard = InlineKeyboardMarkup(
            [actions, [InlineKeyboardButton(t('btn.session.back', lang), callback_data="file_nav:refresh")]]
        )
        # Новое сообщение, а не правка: rich-правка ограничена 4090 символами, превью длиннее.
        await self.bot_app._send_menu(context, text=text, reply_markup=keyboard, button_position="top", **ui_key.reply_kwargs())
        return True

    async def _cb_file_download(self, *, data: str, chat_id: int, query, context) -> bool:
        lang, ui_key, item, session, owner_chat_id, rel_path = self._file_entry(chat_id, query, data)
        if item is None:
            await self._edit_msg(context, query, t('msg.files.file_not_found', lang))
            return True
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        try:
            payload = await self._download_file(owner_chat_id, session, rel_path)
        except FileTypeError:
            await self._edit_msg(context, query, t('msg.files.file_too_large', lang))
            return True
        except FilesServiceError as exc:
            await self._edit_msg(context, query, self._path_validation_text(exc, default=t('msg.files.file_not_found', lang), lang=lang))
            return True
        filename = str(payload.get("filename") or os.path.basename(rel_path) or "download.txt")
        try:
            document = io.BytesIO(bytes(payload.get("content") or b""))
            document.name = filename
            ok = await self.bot_app._send_document(context, document=document, **ui_key.reply_kwargs())
            if not ok:
                await self._edit_msg(context, query, t('msg.files.send_error', lang))
        except Exception as e:
            logging.exception(f"Ошибка отправки файла из меню: {e}")
            await self._edit_msg(context, query, t('msg.files.send_error', lang))
        return True

    async def _cb_file_nav(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        action = str(data).split(":", 1)[1]
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        if action == "cancel":
            self.bot_app._stop_files_upload_wait(chat_id, message_thread_id=ui_key.message_thread_id)
            self.bot_app._stop_files_rename_wait(chat_id, message_thread_id=ui_key.message_thread_id)
            await self._edit_msg(context, query, t('msg.files.operation_cancelled', lang))
            return True
        if action == "refresh":
            await self.bot_app._send_files_menu(
                chat_id, session, context, edit_message=query, message_thread_id=ui_key.message_thread_id,
            )
            return True
        if action.startswith("open:"):
            idx = int(action.split(":", 1)[1])
            entries = self.bot_app.ui_state.files_entries.get(ui_key, [])
            if idx < 0 or idx >= len(entries):
                await self._edit_msg(context, query, t('msg.files.folder_not_found', lang))
                return True
            entry = entries[idx]
            path = entry.get("path") if isinstance(entry, dict) else None
            rel_path = entry.get("rel_path") if isinstance(entry, dict) else None
            rel_path = str(rel_path or files_rel_path(session, path))
            try:
                meta = await resolve_files_payload(
                    session_files_service(self.bot_app).meta(
                        owner_chat_id,
                        session_uid_for_files(owner_chat_id, session),
                        rel_path,
                        protect_sensitive=False,
                    )
                )
            except FilesServiceError as exc:
                msg = self._path_validation_text(exc, default=t('msg.files.folder_not_found', lang), lang=lang)
                await self._edit_msg(context, query, msg)
                return True
            if not bool(meta.get("is_dir")):
                await self._edit_msg(context, query, t('msg.files.folder_not_found', lang))
                return True
            self.bot_app.ui_state.files_dir[ui_key] = path
            self.bot_app.ui_state.files_page[ui_key] = 0
            await self.bot_app._send_files_menu(
                chat_id,
                session,
                context,
                edit_message=query,
                message_thread_id=ui_key.message_thread_id,
            )
            return True
        if action == "up":
            current = self.bot_app.ui_state.files_dir.get(ui_key, session.workdir)
            root = session.workdir
            if os.path.abspath(current) == os.path.abspath(root):
                await self._edit_msg(context, query, t('msg.files.already_at_root', lang))
                return True
            parent = os.path.dirname(current)
            rel_path = files_rel_path(session, parent)
            try:
                meta = await resolve_files_payload(
                    session_files_service(self.bot_app).meta(
                        owner_chat_id,
                        session_uid_for_files(owner_chat_id, session),
                        rel_path,
                        protect_sensitive=False,
                    )
                )
            except FilesServiceError as exc:
                msg = self._path_validation_text(exc, default=t('msg.files.folder_not_found', lang), lang=lang)
                await self._edit_msg(context, query, msg)
                return True
            if not bool(meta.get("is_dir")):
                await self._edit_msg(context, query, t('msg.files.folder_not_found', lang))
                return True
            self.bot_app.ui_state.files_dir[ui_key] = parent
            self.bot_app.ui_state.files_page[ui_key] = 0
            await self.bot_app._send_files_menu(
                chat_id,
                session,
                context,
                edit_message=query,
                message_thread_id=ui_key.message_thread_id,
            )
            return True
        if action == "prev":
            page = max(0, self.bot_app.ui_state.files_page.get(ui_key, 0) - 1)
            self.bot_app.ui_state.files_page[ui_key] = page
            await self.bot_app._send_files_menu(
                chat_id,
                session,
                context,
                edit_message=query,
                message_thread_id=ui_key.message_thread_id,
            )
            return True
        if action == "next":
            page = self.bot_app.ui_state.files_page.get(ui_key, 0) + 1
            self.bot_app.ui_state.files_page[ui_key] = page
            await self.bot_app._send_files_menu(
                chat_id,
                session,
                context,
                edit_message=query,
                message_thread_id=ui_key.message_thread_id,
            )
            return True
        return True

    async def _cb_file_del(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        idx = int(str(data).split(":", 1)[1])
        entries = self.bot_app.ui_state.files_entries.get(ui_key, [])
        if idx < 0 or idx >= len(entries):
            await self._edit_msg(context, query, t('msg.files.item_not_found', lang))
            return True
        entry = entries[idx]
        path = entry.get("path") if isinstance(entry, dict) else None
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        if not path:
            await self._edit_msg(context, query, t('msg.files.item_not_found', lang))
            return True
        rel_path = files_rel_path(session, path)
        try:
            await resolve_files_payload(
                session_files_service(self.bot_app).meta(
                    owner_chat_id,
                    session_uid_for_files(owner_chat_id, session),
                    rel_path,
                    protect_sensitive=False,
                )
            )
        except FilesServiceError as exc:
            await self._edit_msg(context, query, self._path_validation_text(exc, default=t('msg.files.item_not_found', lang), lang=lang))
            return True
        name = os.path.basename(path)
        self.bot_app.ui_state.files_pending_delete[ui_key] = path
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(t('btn.files.confirm_yes', lang), callback_data="file_del_confirm"),
                    InlineKeyboardButton(t('btn.session.cancel', lang), callback_data="file_del_cancel"),
                ]
            ]
        )
        await self._edit_msg(context, query, t('msg.files.delete_confirm', lang, name=name), reply_markup=keyboard)
        return True

    async def _cb_file_rename(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        target = str(data).split(":", 1)[1]
        if target == "cur":
            path = self.bot_app.ui_state.files_dir.get(ui_key, session.workdir)
            if os.path.abspath(path) == os.path.abspath(session.workdir):
                await self._edit_msg(context, query, t('msg.files.cannot_rename_root', lang))
                return True
        else:
            idx = int(target)
            entries = self.bot_app.ui_state.files_entries.get(ui_key, [])
            if idx < 0 or idx >= len(entries):
                await self._edit_msg(context, query, t('msg.files.item_not_found', lang))
                return True
            entry = entries[idx]
            path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            await self._edit_msg(context, query, t('msg.files.item_not_found', lang))
            return True
        rel_path = files_rel_path(session, path)
        try:
            await resolve_files_payload(
                session_files_service(self.bot_app).meta(
                    owner_chat_id,
                    session_uid_for_files(owner_chat_id, session),
                    rel_path,
                    protect_sensitive=False,
                )
            )
        except FilesServiceError as exc:
            await self._edit_msg(context, query, self._path_validation_text(exc, default=t('msg.files.item_not_found', lang), lang=lang))
            return True
        self.bot_app._start_files_rename_wait(
            chat_id,
            path,
            session.workdir,
            context,
            message_thread_id=ui_key.message_thread_id,
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton(t('btn.session.cancel', lang), callback_data="file_rename_cancel")]]
        )
        await self._edit_msg(
            context,
            query,
            t('msg.files.enter_new_name', lang),
            reply_markup=keyboard,
        )
        return True

    async def _cb_file_del_current(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        current = self.bot_app.ui_state.files_dir.get(ui_key, session.workdir)
        root = session.workdir
        if os.path.abspath(current) == os.path.abspath(root):
            await self._edit_msg(context, query, t('msg.files.cannot_delete_root', lang))
            return True
        rel_path = files_rel_path(session, current)
        try:
            meta = await resolve_files_payload(
                session_files_service(self.bot_app).meta(
                    owner_chat_id,
                    session_uid_for_files(owner_chat_id, session),
                    rel_path,
                    protect_sensitive=False,
                )
            )
        except FilesServiceError as exc:
            await self._edit_msg(context, query, self._path_validation_text(exc, default=t('msg.files.folder_not_found', lang), lang=lang))
            return True
        if not bool(meta.get("is_dir")):
            await self._edit_msg(context, query, t('msg.files.folder_not_found', lang))
            return True
        self.bot_app.ui_state.files_pending_delete[ui_key] = current
        name = os.path.basename(current)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(t('btn.files.confirm_yes', lang), callback_data="file_del_confirm"),
                    InlineKeyboardButton(t('btn.session.cancel', lang), callback_data="file_del_cancel"),
                ]
            ]
        )
        await self._edit_msg(context, query, t('msg.files.delete_folder_confirm', lang, name=name), reply_markup=keyboard)
        return True

    async def _cb_file_del_confirm(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        _reply_chat_id, _thread_id, owner_chat_id, session = self._current_scope(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        path = self.bot_app.ui_state.files_pending_delete.pop(ui_key, None)
        if not path:
            await self._edit_msg(context, query, t('msg.files.no_pending_delete', lang))
            return True
        try:
            await resolve_files_payload(
                session_files_service(self.bot_app).delete(
                    owner_chat_id,
                    session_uid_for_files(owner_chat_id, session),
                    files_rel_path(session, path),
                    recursive=True,
                    protect_sensitive=False,
                )
            )
            await self._edit_msg(context, query, t('msg.files.deleted', lang))
        except FilesServiceError as exc:
            if isinstance(exc, PathValidationError) and "escapes" in str(exc):
                await self._edit_msg(context, query, t('msg.files.escapes_workdir', lang))
            else:
                await self._edit_msg(context, query, t('msg.files.delete_error', lang, error=exc))
        except Exception as e:
            logging.exception(f"tool failed {str(e)}")
            await self._edit_msg(context, query, t('msg.files.delete_error', lang, error=e))
        current = self.bot_app.ui_state.files_dir.get(ui_key, session.workdir)
        try:
            meta = await resolve_files_payload(
                session_files_service(self.bot_app).meta(
                    owner_chat_id,
                    session_uid_for_files(owner_chat_id, session),
                    files_rel_path(session, current),
                    protect_sensitive=False,
                )
            )
            current_available = bool(meta.get("is_dir"))
        except FilesServiceError:
            current_available = False
        if not current_available:
            current = session.workdir
            self.bot_app.ui_state.files_dir[ui_key] = current
            self.bot_app.ui_state.files_page[ui_key] = 0
        await self.bot_app._send_files_menu(
            chat_id,
            session,
            context,
            edit_message=None,
            message_thread_id=ui_key.message_thread_id,
        )
        return True

    async def _cb_file_del_cancel(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        self.bot_app.ui_state.files_pending_delete.pop(ui_key, None)
        session = self._current_scope_session(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.error.session_no_scope', lang))
            return True
        await self._edit_msg(context, query, t('msg.files.delete_cancelled', lang))
        await self.bot_app._send_files_menu(
            chat_id,
            session,
            context,
            edit_message=None,
            message_thread_id=ui_key.message_thread_id,
        )
        return True

    async def _cb_file_rename_cancel(self, *, data: str, chat_id: int, query, context) -> bool:
        lang = lang_from_query(query, self.bot_app.config)
        ui_key = self._ui_key(chat_id, query)
        self.bot_app._stop_files_rename_wait(chat_id, message_thread_id=ui_key.message_thread_id)
        session = self._current_scope_session(chat_id, query)
        if not session:
            await self._edit_msg(context, query, t('msg.files.rename_cancelled', lang))
            return True
        await self._edit_msg(context, query, t('msg.files.rename_cancelled', lang))
        await self.bot_app._send_files_menu(
            chat_id,
            session,
            context,
            edit_message=None,
            message_thread_id=ui_key.message_thread_id,
        )
        return True
