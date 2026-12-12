"""Event-loop monitoring for one gateway turn. The runner owns all tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.run_agent import AIAgent
    from gateway.platforms.base import BasePlatformAdapter

logger = logging.getLogger(__name__)


class TurnMonitor:
    def __init__(
        self,
        session_key: str | None,
        owns_claim: Callable[[], bool],
        adapter: Callable[[], BasePlatformAdapter | None],
        agent: Callable[[], AIAgent | None],
    ):
        self._key = session_key
        self._owns_claim = owns_claim
        self._adapter = adapter
        self._agent = agent
        self._signalled = False

    def check_interrupt(self, *, backup: asyncio.Task | None = None) -> None:
        """Share one latch between the fast monitor and the worker poll."""
        if self._signalled or not self._key or not self._owns_claim():
            return
        # Resolve on each poll so a reconnect can replace the adapter.
        adapter = self._adapter()
        agent = self._agent()
        if not adapter or not agent or not hasattr(adapter, "has_pending_interrupt"):
            return
        if not adapter.has_pending_interrupt(self._key):
            return

        # Leave the full event (including media) for the runner's post-turn dequeue.
        event = adapter._pending_messages.get(self._key)
        if backup is not None:
            logger.info(
                "Backup interrupt detected for session %s (monitor task state: %s)",
                self._key[:20],
                "done" if backup.done() else "running",
            )
        agent.interrupt(event.text if event else None)
        self._signalled = True

    async def watch_interrupts(self) -> None:
        if not self._key:
            return
        while not self._signalled and self._owns_claim():
            await asyncio.sleep(0.2)
            try:
                self.check_interrupt()
            except Exception as error:
                logger.debug("Interrupt monitor error (will retry): %s", error)
