"""Per-turn checks without a provider or network adapter."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway.turn_monitor import TurnMonitor


@pytest.mark.asyncio
async def test_backup_and_fast_poll_share_one_interrupt_without_consuming_event():
    key = "telegram:group:123:topic"
    event = SimpleNamespace(text="follow up")
    adapter = Mock(_pending_messages={key: event})
    agent = Mock()
    owned = False
    monitor = TurnMonitor(key, lambda: owned, lambda: adapter, lambda: agent)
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
