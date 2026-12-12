"""Per-turn gateway tool progress. The runner owns the delivery task."""

import asyncio
import json
import logging
import queue
import time
from collections.abc import Callable, Mapping

from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter
from gateway.session import SessionSource

logger = logging.getLogger(__name__)


class ToolProgress:
    """Queue worker callbacks for one editable message on the event loop."""

    def __init__(self, mode: str):
        self._mode = mode
        self._queue: queue.Queue[tuple[str, int]] = queue.Queue()
        self._last_tool: str | None = None
        self._last_message: str | None = None
        self._count = 0

    def callback(
        self,
        event_type: str,
        tool_name: str | None = None,
        preview: str | None = None,
        args: dict | None = None,
        **kwargs,
    ) -> None:
        if event_type != "tool.started":
            return
        if self._mode == "new" and tool_name == self._last_tool:
            return
        self._last_tool = tool_name

        from agent.display import get_tool_emoji, get_tool_preview_max_len

        emoji = get_tool_emoji(tool_name or "", default="⚙️")
        label = f"{emoji} {tool_name}"
        verbose = self._mode == "verbose"
        if verbose and args:
            limit = get_tool_preview_max_len()
            detail = json.dumps(args, ensure_ascii=False, default=str)
            if limit > 0 and len(detail) > limit:
                detail = detail[: limit - 3] + "..."
            msg = f"{label}({list(args)})\n{detail}"
        elif preview:
            if not verbose:
                limit = get_tool_preview_max_len()
                cap = limit if limit > 0 else 40
                if len(preview) > cap:
                    preview = preview[: cap - 3] + "..."
            msg = f'{label}: "{preview}"'
        else:
            msg = f"{label}..."

        # Verbose mode always appends a separate line.
        if not verbose and msg == self._last_message:
            self._count += 1
        else:
            self._last_message = msg
            self._count = 1
        self._queue.put((msg, self._count))

    def _consume(self, lines: list[str]) -> str:
        """Apply the next line or repeat count, including during the final drain."""
        msg, count = self._queue.get_nowait()
        if count == 1:
            lines.append(msg)
        elif lines:
            lines[-1] = f"{msg} (×{count})"
        return lines[-1] if lines else msg

    async def deliver(
        self,
        adapters: Mapping[Platform, BasePlatformAdapter],
        source: SessionSource,
        metadata: dict[str, str] | None,
        *,
        owns_claim: Callable[[], bool],
    ) -> None:
        adapter = adapters.get(source.platform)
        if not adapter:
            return

        # Skip tool progress for platforms that don't support message
        # editing (e.g. iMessage/BlueBubbles) — each progress update
        # would become a separate message bubble, which is noisy.
        if type(adapter).edit_message is BasePlatformAdapter.edit_message:
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                except Exception:
                    break
            return

        progress_lines: list[str] = []  # Accumulated tool lines
        progress_msg_id = None  # ID of the progress message to edit
        can_edit = True  # False once an edit fails (platform doesn't support it)
        _last_edit_ts = 0.0  # Throttle edits to avoid Telegram flood control
        _PROGRESS_EDIT_INTERVAL = 1.5  # Minimum seconds between edits

        pending_edit = False
        while owns_claim():
            try:
                # Keep the idle wait inside the cancellation boundary. A
                # throttled line can already be buffered with an empty queue.
                try:
                    msg = self._consume(progress_lines)
                except queue.Empty:
                    await asyncio.sleep(0.3)
                    continue
                pending_edit = True

                # Throttle edits: batch rapid tool updates into fewer
                # API calls to avoid hitting Telegram flood control.
                # (grammY auto-retry pattern: proactively rate-limit
                # instead of reacting to 429s.)
                _now = time.monotonic()
                _remaining = _PROGRESS_EDIT_INTERVAL - (_now - _last_edit_ts)
                if _remaining > 0:
                    await asyncio.sleep(_remaining)
                    if not owns_claim():
                        return
                    # Include the next queued line in the edit, if any.
                    # Otherwise the buffered line is ready to send now.
                    if can_edit and not self._queue.empty():
                        continue

                if can_edit and progress_msg_id is not None:
                    # Try to edit the existing progress message
                    full_text = "\n".join(progress_lines)
                    result = await adapter.edit_message(
                        chat_id=source.chat_id,
                        message_id=progress_msg_id,
                        content=full_text,
                    )
                    if not result.success:
                        _err = (getattr(result, "error", "") or "").lower()
                        if "flood" in _err or "retry after" in _err:
                            # Flood control hit — disable further edits,
                            # switch to sending new messages only for
                            # important updates.  Don't block 23s.
                            logger.info(
                                "[%s] Progress edits disabled due to flood control",
                                adapter.name,
                            )
                        can_edit = False
                        if not owns_claim():
                            return
                        await adapter.send(chat_id=source.chat_id, content=msg, metadata=metadata)
                else:
                    if can_edit:
                        # First tool: send all accumulated text as new message
                        full_text = "\n".join(progress_lines)
                        result = await adapter.send(
                            chat_id=source.chat_id, content=full_text, metadata=metadata
                        )
                    else:
                        # Editing unsupported: send just this line
                        result = await adapter.send(
                            chat_id=source.chat_id, content=msg, metadata=metadata
                        )
                    if result.success and result.message_id:
                        progress_msg_id = result.message_id

                pending_edit = False
                _last_edit_ts = time.monotonic()

                # Restore typing indicator
                await asyncio.sleep(0.3)
                if owns_claim():
                    await adapter.send_typing(source.chat_id, metadata=metadata)

            except asyncio.CancelledError:
                # Both completion and Stop cancel this task. Only an owned turn
                # may flush queued progress to the original message.
                if not owns_claim():
                    return
                # Drain remaining queued messages
                while not self._queue.empty():
                    try:
                        self._consume(progress_lines)
                        pending_edit = True
                    except Exception:
                        break
                # Final edit with all remaining tools (only if editing works)
                if pending_edit and can_edit and progress_lines and progress_msg_id:
                    full_text = "\n".join(progress_lines)
                    try:
                        await adapter.edit_message(
                            chat_id=source.chat_id,
                            message_id=progress_msg_id,
                            content=full_text,
                        )
                    except Exception:
                        logger.debug("Ignoring error in ToolProgress.deliver()", exc_info=True)
                return
            except Exception as e:
                logger.error("Progress message error: %s", e)
                await asyncio.sleep(1)
