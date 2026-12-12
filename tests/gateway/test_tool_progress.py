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
@pytest.mark.parametrize("phase", ["during_throttle", "idle", "arrival"])
async def test_throttled_progress_respects_ownership(monkeypatch, stopped, phase):
    progress = tool_progress.ToolProgress("all")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat")
    adapter = ProgressCaptureAdapter()
    paused = asyncio.Event()
    owned = True
    now = 10.0
    sleeps = []

    async def sleep(delay):
        nonlocal now, owned
        sleeps.append(delay)
        now += delay
        if len(sleeps) == 2:  # First send's typing delay, then the edit throttle.
            owned = not stopped
            if phase == "arrival":
                progress.callback("tool.started", "third")
            if phase != "during_throttle":
                return
        elif len(sleeps) < 4:  # Let the sender reach the empty queue poll.
            return
        paused.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        tool_progress,
        "asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )
    monkeypatch.setattr(tool_progress, "time", SimpleNamespace(monotonic=lambda: now))
    for name in ["first", "second"]:
        progress.callback("tool.started", name)
    task = asyncio.create_task(
        progress.deliver({source.platform: adapter}, source, None, owns_claim=lambda: owned)
    )
    task.add_done_callback(lambda _: paused.set())
    content = "⚙️ first...\n⚙️ second..."
    if phase == "arrival":
        content += "\n⚙️ third..."
    expected = [] if stopped else [content]
    try:
        await asyncio.wait_for(paused.wait(), 3)
        assert sleeps[:2] == pytest.approx([0.3, 1.2])
        before_cancel = [] if phase == "during_throttle" else expected
        assert [m["content"] for m in adapter.edits] == before_cancel
    finally:
        task.cancel()
        await task

    assert [m["content"] for m in adapter.sent] == ["⚙️ first..."]
    assert [m["content"] for m in adapter.edits] == expected


@pytest.mark.parametrize(
    "phase", ["normal", "repeat", "cancel", "replaced", "fallback_cancel", "sending"]
)
async def test_failed_batch_delivers_only_changed_lines(monkeypatch, phase):
    progress = tool_progress.ToolProgress("all")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat")
    metadata = {"thread_id": "topic"}
    paused = asyncio.Event()
    owned = True
    now = 10.0

    class Adapter(ProgressCaptureAdapter):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            result = await super().send(chat_id, content, reply_to, metadata)
            if phase == "sending" and len(self.sent) == 2:
                paused.set()
                await asyncio.Event().wait()
            return result

        async def edit_message(self, chat_id, message_id, content):
            nonlocal owned
            result = await super().edit_message(chat_id, message_id, content)
            if len(self.edits) == 1:
                return result
            owned = phase != "replaced"
            return SendResult(success=False, error="retry after 23")

    adapter = Adapter()

    async def sleep(delay):
        nonlocal now
        now += delay
        if len(adapter.edits) == 1 and delay > 1:
            progress.callback("tool.started", "third")
            if phase != "cancel":
                return
        elif len(adapter.sent) < 2:
            return
        if phase == "fallback_cancel":
            progress.callback("tool.started", "fourth")
        paused.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        tool_progress,
        "asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )
    monkeypatch.setattr(tool_progress, "time", SimpleNamespace(monotonic=lambda: now))
    middle = "second" if phase == "repeat" else "middle"
    changed = "⚙️ second... (×3)" if phase == "repeat" else "⚙️ middle..."
    for name in ["first", "second", "second", middle]:
        progress.callback("tool.started", name)
    task = asyncio.create_task(
        progress.deliver({source.platform: adapter}, source, metadata, owns_claim=lambda: owned)
    )
    task.add_done_callback(lambda _: paused.set())
    try:
        await asyncio.wait_for(paused.wait(), 3)
    finally:
        task.cancel()
        await task

    assert [m["content"] for m in adapter.edits] == [
        "⚙️ first...\n⚙️ second... (×2)",
        ("⚙️ first..." if phase == "repeat" else "⚙️ first...\n⚙️ second... (×2)")
        + f"\n{changed}\n⚙️ third...",
    ]
    expected = ["⚙️ first..."]
    if phase != "replaced":
        expected.append(f"{changed}\n⚙️ third...")
    if phase == "fallback_cancel":
        expected.append("⚙️ fourth...")
    assert [m["content"] for m in adapter.sent] == expected
    assert all(m["metadata"] == metadata for m in adapter.sent)
