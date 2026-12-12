"""Event-loop monitoring for one gateway turn. The runner owns all tasks."""

from __future__ import annotations

import asyncio
import logging
import os
import time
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
        *,
        chat_id: str,
        metadata: dict[str, str] | None,
    ):
        self._chat_id = chat_id
        self._metadata = metadata
        self._warning_fired = False
        self._interval = float(os.getenv("SPARK_AGENT_NOTIFY_INTERVAL", 600))
        self._started = time.time()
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

    def _activity(self) -> dict:
        agent = self._agent()
        if agent and hasattr(agent, "get_activity_summary"):
            try:
                return agent.get_activity_summary() or {}
            except Exception:
                logger.debug("Activity summary unavailable", exc_info=True)
        return {}

    async def notify_long_running(self) -> None:
        if not self._interval > 0:
            return
        adapter = self._adapter()
        if not adapter:
            return
        while True:
            await asyncio.sleep(self._interval)
            if not self._owns_claim():
                return
            elapsed = int((time.time() - self._started) // 60)
            activity = self._activity()
            detail = ""
            if "api_call_count" in activity and "max_iterations" in activity:
                tool = activity.get("current_tool")
                description = f"running: {tool}" if tool else activity.get("last_activity_desc", "")
                detail = f" — iteration {activity['api_call_count']}/{activity['max_iterations']}, {description}"
            try:
                await adapter.send(
                    self._chat_id,
                    f"⏳ Still working... ({elapsed} min elapsed{detail})",
                    metadata=self._metadata,
                )
            except Exception as error:
                logger.debug("Long-running notification error: %s", error)

    async def inactive(self, timeout: float, warning: float | None) -> bool:
        """Warn once per turn. Only the runner interrupts a timed-out worker."""
        idle: float = self._activity().get("seconds_since_activity", 0.0)
        if not self._warning_fired and warning is not None and idle >= warning:
            self._warning_fired = True
            adapter = self._adapter()
            if adapter and self._owns_claim():
                elapsed = int(warning // 60) or 1
                remaining = int((timeout - warning) // 60) or 1
                try:
                    await adapter.send(
                        self._chat_id,
                        f"⚠️ No activity for {elapsed} min. "
                        f"If the agent does not respond soon, it will "
                        f"be timed out in {remaining} min. "
                        "You can continue waiting or use /reset.",
                        metadata=self._metadata,
                    )
                except Exception as error:
                    logger.debug("Inactivity warning send error: %s", error)
        return idle >= timeout
