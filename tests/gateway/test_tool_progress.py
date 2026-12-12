"""Offline adapter checks for per-turn tool progress."""

import asyncio
from itertools import count
from types import SimpleNamespace

import pytest

from gateway import tool_progress
from gateway.config import Platform
from gateway.platforms.base import SendResult
from gateway.session import SessionSource
from tests.gateway.test_run_progress_topics import ProgressCaptureAdapter

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("all", '⚙️ first: "a" (×3)\n⚙️ first: "b"\n⚙️ second...'),
        ("new", '⚙️ first: "a"\n⚙️ second...'),
        ("verbose", '⚙️ first: "a"\n' * 3 + '⚙️ first: "b"\n⚙️ second...'),
    ],
)
async def test_cancel_drains_queued_lines_in_order(mode, expected):
    progress = tool_progress.ToolProgress(mode)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat")
    typing = asyncio.Event()

    class Adapter(ProgressCaptureAdapter):
        async def send_typing(self, chat_id, metadata=None):
            typing.set()
            await asyncio.Event().wait()

    adapter = Adapter()
    progress.callback("tool.started", "first", "a")
    task = asyncio.create_task(
        progress.deliver({source.platform: adapter}, source, None, owns_claim=lambda: True)
    )
    try:
        await asyncio.wait_for(typing.wait(), 3)
        progress.callback("tool.completed", "ignored")
        for preview in ["a", "a", "b"]:
            progress.callback("tool.started", "first", preview)
        progress.callback("tool.started", "second")
    finally:
        task.cancel()
        await task

    assert [m["content"] for m in adapter.sent] == ['⚙️ first: "a"']
    assert adapter.edits == [{"chat_id": "chat", "message_id": "progress-1", "content": expected}]


async def test_failed_edit_sends_only_new_lines_and_disables_final_edit(monkeypatch):
    # Advance past the edit throttle without changing the event loop clock.
    monkeypatch.setattr(tool_progress, "time", SimpleNamespace(monotonic=count(10, 2).__next__))
    progress = tool_progress.ToolProgress("all")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat")
    sent = asyncio.Event()

    class Adapter(ProgressCaptureAdapter):
        async def edit_message(self, chat_id, message_id, content):
            self.edits.append(content)
            return SendResult(success=False, error="retry after 23")

        async def send_typing(self, chat_id, metadata=None):
            if len(self.sent) == 3:
                sent.set()
                await asyncio.Event().wait()

    adapter = Adapter()
    for name in ["first", "second", "third"]:
        progress.callback("tool.started", name)
    task = asyncio.create_task(
        progress.deliver({source.platform: adapter}, source, None, owns_claim=lambda: True)
    )
    try:
        await asyncio.wait_for(sent.wait(), 3)
    finally:
        task.cancel()
        await task

    assert adapter.edits == ["⚙️ first...\n⚙️ second..."]
    assert [m["content"] for m in adapter.sent] == ["⚙️ first...", "⚙️ second...", "⚙️ third..."]


@pytest.mark.parametrize("stopped", [False, True])
async def test_cancel_during_empty_poll_flushes_only_owned_progress(monkeypatch, stopped):
    progress = tool_progress.ToolProgress("all")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat")
    adapter = ProgressCaptureAdapter()
    idle = asyncio.Event()
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) == 3:
            idle.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(
        tool_progress,
        "asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )
    monkeypatch.setattr(tool_progress, "time", SimpleNamespace(monotonic=lambda: 10))
    for name in ["first", "second"]:
        progress.callback("tool.started", name)
    owned = True
    task = asyncio.create_task(
        progress.deliver({source.platform: adapter}, source, None, owns_claim=lambda: owned)
    )
    try:
        await asyncio.wait_for(idle.wait(), 3)
        assert sleeps == [0.3, 1.5, 0.3]
        assert not adapter.edits
        owned = not stopped
    finally:
        task.cancel()
        await task

    assert [m["content"] for m in adapter.sent] == ["⚙️ first..."]
    expected = [] if stopped else ["⚙️ first...\n⚙️ second..."]
    assert [m["content"] for m in adapter.edits] == expected
