from types import SimpleNamespace

import pytest

from app.services.input_dispatch_models import PendingInput
from app.services.input_dispatch_service import InputDispatchService


@pytest.mark.asyncio
async def test_append_targets_original_item_after_reordering():
    first = {"text": "first", "dest": {"chat_id": 1}, "image_paths": ["a.png"]}
    second = {"text": "second", "dest": {"chat_id": 1}}
    session = SimpleNamespace(queue=[first, second])
    pending = PendingInput(session_id="s", text="detail", dest={"chat_id": 1})
    service = InputDispatchService(SimpleNamespace())
    await service.refresh_busy_pending_action(session, pending)
    session.queue.reverse()
    assert service.append_pending_to_queue_tail(session, pending)
    assert "detail" in session.queue[0]["text"]
    assert session.queue[1] is first


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["remove", "replace", "edit"])
async def test_append_rejects_changed_target_without_losing_input(change):
    item = {"text": "original", "dest": {"chat_id": 1}}
    session = SimpleNamespace(queue=[item])
    pending = PendingInput(session_id="s", text="detail", dest={"chat_id": 1})
    service = InputDispatchService(SimpleNamespace())
    await service.refresh_busy_pending_action(session, pending)
    if change == "remove":
        session.queue.clear()
    elif change == "replace":
        session.queue[0] = dict(item)
    else:
        item["text"] = "changed"
    assert not service.append_pending_to_queue_tail(session, pending)
    assert pending.text == "detail"
