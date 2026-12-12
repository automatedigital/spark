"""Per-turn checks without a provider or network adapter."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.turn_monitor import TurnMonitor


@pytest.mark.asyncio
async def test_backup_and_fast_poll_share_one_interrupt_without_consuming_event():
    key = "telegram:group:123:topic"
    event = SimpleNamespace(text="follow up")
    adapter = Mock(_pending_messages={key: event})
    agent = Mock()
    owned = False
    monitor = TurnMonitor(
        key, lambda: owned, lambda: adapter, lambda: agent, chat_id="123", metadata=None
    )
    monitor.check_interrupt(backup=Mock())
    adapter.has_pending_interrupt.assert_not_called()

    owned = True
    task = asyncio.create_task(monitor.watch_interrupts())
    await asyncio.sleep(0)
    monitor.check_interrupt(backup=task)
    await asyncio.wait_for(task, 2)
    adapter.has_pending_interrupt.assert_called_once_with(key)
    agent.interrupt.assert_called_once_with(event.text)
    assert adapter._pending_messages[key] is event


@pytest.mark.asyncio
async def test_status_and_single_inactivity_warning_keep_topic(monkeypatch):
    monkeypatch.setenv("SPARK_AGENT_NOTIFY_INTERVAL", "0.001")
    metadata = {"thread_id": "topic"}
    owned = True
    activity = dict(
        api_call_count=2, max_iterations=9, current_tool="read_file", seconds_since_activity=60
    )
    agent = Mock()
    agent.get_activity_summary.return_value = activity

    async def retire(*args, **kwargs):
        nonlocal owned
        owned = False

    adapter = Mock(send=AsyncMock(side_effect=retire))
    monitor = TurnMonitor(
        "key", lambda: owned, lambda: adapter, lambda: agent, chat_id="123", metadata=metadata
    )
    await asyncio.wait_for(monitor.notify_long_running(), 1)
    adapter.send.assert_awaited_once_with(
        "123",
        "⏳ Still working... (0 min elapsed — iteration 2/9, running: read_file)",
        metadata=metadata,
    )
    adapter.send = AsyncMock()
    owned = True
    assert not await monitor.inactive(180, 60)
    activity["seconds_since_activity"] = 180
    assert await monitor.inactive(180, 60)
    adapter.send.assert_awaited_once_with(
        "123",
        "⚠️ No activity for 1 min. If the agent does not respond soon, it will be timed out in 2 min. You can continue waiting or use /reset.",
        metadata=metadata,
    )
    agent.interrupt.assert_not_called()
