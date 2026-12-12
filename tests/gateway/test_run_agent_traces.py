"""Offline traces through inbound Telegram handling and GatewayRunner._run_agent.

The adapter owns visible sends and edits. The handler emits agent:end for an
owned result, then returns any unsent response for delivery. /stop retires the
claim instead. Its acknowledgement can precede cursor cleanup and worker exit.
"""

import asyncio
import json
import threading

import httpx
import pytest
import yaml

from gateway.config import StreamingConfig
from gateway.platforms.base import SendResult
from gateway.session import build_session_key
from gateway.stream_consumer import GatewayStreamConsumer
from tests.fixtures.app_upgrade.gateway.transport import Gate, LocalPlatform, until
from tests.gateway.test_approval_ownership import COMMAND
from tests.gateway.test_approval_ownership import approval_hooks as approval_hooks
from tests.gateway.test_async_delegation_delivery import gateway as gateway
from tests.gateway.test_async_delegation_delivery import idle

pytestmark = [pytest.mark.serial, pytest.mark.asyncio]
ANSWER = "The local fixture was read successfully."
STOPPED = "⚡ Stopped. You can continue this session."
ERROR = "⚠️ Error code: 400 - {'error': {'message': 'Synthetic provider rejection'}}"


class PausedStream(httpx.SyncByteStream):
    """Hold the SDK reader between its first content delta and the next event."""

    def __init__(self, wire, request, stop):
        content = wire.response(request, {"content": ANSWER}).content
        self.first, self.rest = content.split(b"\n\n", 1)
        if stop:
            self.rest = wire.response(request, {"content": "late delta"}).content
        self.gate = Gate()
        self.reader = None

    def __iter__(self):
        self.reader = threading.current_thread()
        yield self.first + b"\n\n"
        self.gate.wait()
        yield self.rest


@pytest.mark.parametrize("case", ["success", "stop", "approval", "error"])
async def test_run_agent_trace(gateway, approval_hooks, monkeypatch, case):
    from tools import approval

    g = gateway
    path = g.home / "config.yaml"
    config = yaml.safe_load(path.read_text())
    config["display"]["tool_progress"] = "all"
    path.write_text(yaml.safe_dump(config))
    g.runner.config.streaming = StreamingConfig(buffer_threshold=1)
    progress = Gate()
    stream = None
    original = g.wire.handle

    def handle(request):
        nonlocal stream
        messages = json.loads(request.content)["messages"]
        if any("Generate a short, descriptive title" in str(m["content"]) for m in messages):
            return original(request)
        if messages[-1]["role"] != "tool":
            tool = g.wire.tool("read_file", {"path": str(g.wire.path)}, "read-1")
            return g.wire.response(request, tool, "tool_calls")
        progress.wait()
        if case == "error":
            return httpx.Response(
                400, json={"error": {"message": "Synthetic provider rejection"}}, request=request
            )
        stream = PausedStream(g.wire, request, case == "stop")
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream, request=request
        )

    decision = {}
    if case == "approval":

        def guard(**kwargs):
            # Only consult the real guard. No shell command is executed.
            if not decision:
                decision.update(approval.check_all_command_guards(COMMAND, "local"))

        approval_hooks.register_hook("pre_llm_call", guard)

    trace = []
    visible = {}
    deltas = []
    send = g.adapter.send
    delta = GatewayStreamConsumer.on_delta

    def observe(self, text):
        deltas.append(text)
        return delta(self, text)

    async def record_send(chat_id, content, reply_to=None, metadata=None):
        result = await send(chat_id, content, reply_to, metadata)
        visible[result.message_id] = content
        trace.append(("send", content.strip()))
        return result

    async def edit(self, chat_id, message_id, content):
        # Cancellation of the progress sender may repaint identical text.
        # Only changes to the visible message belong in the ordered trace.
        if visible[message_id] != content:
            trace.append(("edit", message_id, content.strip()))
            visible[message_id] = content
        return SendResult(success=True, message_id=message_id)

    async def end(event, context):
        trace.append(("end", context["response"]))

    monkeypatch.setattr(g.wire, "handle", handle)
    monkeypatch.setattr(g.adapter, "send", record_send)
    monkeypatch.setattr(LocalPlatform, "edit_message", edit)
    monkeypatch.setattr(GatewayStreamConsumer, "on_delta", observe)
    g.runner.hooks._handlers.setdefault("agent:end", []).append(end)
    tasks = asyncio.all_tasks()
    expected = []
    key = None
    try:
        event = await g.adapter.inbound_text("GATEWAY: read the local fixture")
        key = build_session_key(event.source)
        if case == "approval":
            await until(lambda: trace and approval.has_blocking_approval(key), "pending approval")
            assert not decision and not progress.entered.is_set()
            prompt = trace[0][-1]
            assert "Dangerous command requires approval" in prompt
            assert COMMAND in prompt and "/approve" in prompt and "/deny" in prompt
            expected.extend(
                [("send", prompt), ("send", "✅ Command approved. The agent is resuming...")]
            )
            await g.adapter.inbound_text("/approve")

        await until(
            lambda: progress.entered.is_set() and any("read_file" in t[-1] for t in trace),
            "tool progress",
        )
        parent = g.runner._agent_cache[key][0]
        assert parent._gateway_worker_owner is not None
        if case == "approval":
            assert decision["approved"] and decision["user_approved"]
        preview = str(g.wire.path)
        if len(preview) > 40:
            preview = preview[:37] + "..."
        expected.append(("send", f'📖 read_file: "{preview}"'))
        progress.release.set()
        if case == "error":
            expected.extend(
                [
                    ("send", "⚠️ Non-retryable error (HTTP 400) — trying fallback..."),
                    (
                        "send",
                        "❌ Non-retryable error (HTTP 400): HTTP 400: Synthetic provider rejection",
                    ),
                    ("end", ERROR),
                    ("send", ERROR),
                ]
            )
        else:
            await until(
                lambda: (
                    stream and stream.gate.entered.is_set() and any(ANSWER in t[-1] for t in trace)
                ),
                "first delta",
            )
            expected.append(("send", ANSWER + " ▉"))
            if case == "stop":
                # A queued tool must not repaint progress after Stop retires the claim.
                parent.tool_progress_callback("tool.started", "buffered_tool")
                await g.adapter.inbound_text("/stop")
                expected.append(("send", STOPPED))
            else:
                stream.gate.release.set()
            expected.append(("edit", "local-4" if case == "approval" else "local-2", ANSWER))
            if case != "stop":
                expected.append(("end", ANSWER))

        # Stop must drain the gateway without waiting for blocked provider I/O.
        await idle(g.adapter)
        assert trace == expected
        assert parent._gateway_worker_owner is None
        assert key not in g.runner._running_agents and key not in g.runner._session_claims
        assert key not in approval._gateway_notify_cbs and not approval.has_blocking_approval(key)
        assert not (asyncio.all_tasks() - tasks)
        if stream:
            assert any(text and ANSWER in text for text in deltas)
            at_idle = deltas.copy()
            stream.gate.release.set()
            await until(lambda: not stream.reader.is_alive(), "provider reader exit")
            assert trace == expected
            assert deltas == at_idle
    finally:
        progress.release.set()
        if key:
            approval.resolve_gateway_approval(key, "deny")
        if stream:
            stream.gate.release.set()
            await until(lambda: not stream.reader or not stream.reader.is_alive(), "reader cleanup")
