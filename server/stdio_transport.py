"""Bounded UTF-8 stdio framing for the handshake-based MCP Python SDK."""
from __future__ import annotations

import json
import re
import time
from typing import BinaryIO, Callable

import anyio
from mcp import types
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

MAX_FRAME = 8 << 20     # the largest request the action schemas allow (20 000 table rows) is a few MiB
MAX_RESPONSE = 8 << 20
MAX_BATCH = 64          # members of one JSON-RPC batch (the pending-request limit is 64 as well)
_ID = rb'(-?\d{1,18}|"[^"\\]{0,128}")'
# the id is read only where it cannot belong to a nested object: before params at the very start of the frame
# (Python SDK order) or as the last member before the closing brace (TypeScript SDK order: method, params, jsonrpc, id)
_HEAD_ID = re.compile(rb'^\s*\{(?:\s*"(?:jsonrpc|method)"\s*:\s*"[^"\\]{0,80}"\s*,)*\s*"id"\s*:\s*' + _ID + rb'\s*[,}]')
_TAIL_ID = re.compile(rb'[\]}"\d]\s*,\s*(?:"jsonrpc"\s*:\s*"2\.0"\s*,\s*)?"id"\s*:\s*' + _ID + rb'\s*\}\s*$')


class Oversized:
    """A frame that was dropped; `rid` is its request id when it could be read without parsing the frame."""

    def __init__(self, head: bytes, tail: bytes) -> None:
        found = _HEAD_ID.match(head) or _TAIL_ID.search(tail)
        try:
            self.rid = json.loads(found.group(1)) if found else None
        except ValueError:
            self.rid = None


def _read_frame(stream: BinaryIO) -> bytes | Oversized | None:
    """One line. b"" = end of input; None = a last line cut off by the end of input; Oversized = dropped."""
    line = stream.readline(MAX_FRAME + 1)
    if len(line) > MAX_FRAME and line.endswith(b"\n"):
        return Oversized(line[:512], line[-512:])
    if line and not line.endswith(b"\n"):
        if len(line) <= MAX_FRAME:
            return None
        head = tail = line[:512]
        while line and not line.endswith(b"\n"):
            tail = (tail + line[-512:])[-512:]     # never join a whole 8 MiB chunk to keep 512 bytes
            line = stream.readline(MAX_FRAME + 1)
        return Oversized(head, (tail + line[-512:])[-512:])
    return line


class _Batch:
    """Replies of one JSON-RPC batch, sent together as one array."""

    RESERVE = 512     # bytes kept for each reply still to come, enough for an error envelope with a 128-character id

    def __init__(self, size: int) -> None:
        self.left = size              # members that may still add a reply
        self.used = 2                 # the brackets
        self.waiting: set = set()
        self.replies: list = []
        self.complete = False
        self.sent = False


def _invalid_constant(value: str):
    raise ValueError("non-finite JSON number")


async def serve(server, tool_names: set[str], stdin: BinaryIO, stdout: BinaryIO,
                may_cancel: Callable[[object], bool] | None = None) -> None:
    """The SDK owns negotiation, tools, progress and result serialization.

    Cancellation: the SDK answers a cancelled request with "Request cancelled" at once, whatever the handler is
    doing. A STAAD.Pro call that already runs on the COM thread cannot be stopped, so `may_cancel(request_id)` decides:
    True = forward the notification (the call had not started and is withdrawn), False = ignore it, as the MCP
    specification allows for a request that cannot be cancelled; the call then answers with its real outcome.
    """
    source, incoming = anyio.create_memory_object_stream(0)
    outgoing, sink = anyio.create_memory_object_stream(0)
    methods = {model.model_fields["method"].default for model in server.request_handlers} | {"initialize"}
    state = "new"
    protocol_version = None
    init_id = None
    pending = set()
    lock = anyio.Lock()
    credits, last = 32.0, time.monotonic()

    batch_of: dict = {}     # request id -> the batch it came in

    async def write(data: bytes) -> None:
        async with lock:
            await anyio.to_thread.run_sync(stdout.write, data + b"\n")
            await anyio.to_thread.run_sync(stdout.flush)

    async def deliver(batch: "_Batch | None", reply: dict | bytes) -> None:
        """One reply: written at once, or kept until every request of its batch is answered."""
        if batch is None:
            await write(reply if isinstance(reply, bytes) else json.dumps(reply).encode())
            return
        data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        # the replies of a batch share one frame of MAX_RESPONSE: a reply is kept while it leaves room for an error
        # envelope from every member still to answer (a fixed share per member would refuse one large table in a
        # batch of small replies)
        batch.left = max(0, batch.left - 1)
        if batch.used + len(data) + 1 + batch.left * batch.RESERVE > MAX_RESPONSE:
            message = json.loads(data)
            data = json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "error": {
                "code": -32603, "message": "Batch response limit exceeded. Inspect edits before retrying."}}).encode()
        batch.used += len(data) + 1
        batch.replies.append(data)
        await flush(batch)

    async def flush(batch: "_Batch") -> None:
        if batch.complete and not batch.waiting and batch.replies and not batch.sent:
            batch.sent = True
            data = b"[" + b",".join(batch.replies) + b"]"
            if len(data) > MAX_RESPONSE:
                await error(None, -32603, "Batch response exceeds delivery limit. Inspect edits before retrying.")
            else:
                await write(data)

    async def error(rid, code, message, batch: "_Batch | None" = None):
        await deliver(batch, {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    def silent(batch: "_Batch | None") -> None:
        """A batch member that sends no reply (a notification, a stray response) frees its reserved share."""
        if batch is not None:
            batch.left = max(0, batch.left - 1)

    async def handle(msg, batch: "_Batch | None") -> None:
        nonlocal state, init_id, credits, last
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            await error(None, -32600, "Invalid request", batch)
            return
        method, rid = msg.get("method"), msg.get("id")
        if "method" not in msg and ("error" in msg or "result" in msg):
            # This tools-only server makes no requests to the client.
            silent(batch)
            return
        notification = "id" not in msg
        if not isinstance(method, str) or (not notification and type(rid) not in (int, str)):
            await error(None, -32600, "Invalid request", batch)
            return
        if "result" in msg or "error" in msg:
            if not notification:
                await error(rid, -32600, "Mixed request and response fields", batch)
            else:
                silent(batch)
            return
        if not notification and method not in methods:
            await error(rid, -32601, "Method not found", batch)
            return
        if batch is not None and method == "initialize" and not notification:
            # MCP 2025-03-26: the initialize request MUST NOT be part of a JSON-RPC batch
            await error(rid, -32600, "initialize cannot be sent in a batch", batch)
            return
        try:
            # "params": null is accepted where the method takes none (some clients write it on
            # notifications/initialized, tools/list and ping; dropping the notification would leave the session
            # in "negotiated" for good). The SDK models below still refuse null where params are required.
            if msg.get("params") is not None and not isinstance(msg["params"], dict):
                raise ValueError("params must be an object")
            if notification:
                types.ClientNotification.model_validate(msg, strict=True)
            else:
                types.ClientRequest.model_validate(msg, strict=True)
            envelope = types.JSONRPCMessage.model_validate(msg, strict=True)
        except (ValueError, ValidationError, RecursionError):
            if not notification:
                await error(rid, -32602, "Invalid request parameters", batch)
            else:
                silent(batch)
            return
        if notification:
            silent(batch)
            if method == "notifications/initialized" and state == "negotiated":
                state = "ready"
            elif state != "ready" or method == "notifications/initialized":
                return
            elif (method == "notifications/cancelled" and may_cancel is not None
                  and not may_cancel((msg.get("params") or {}).get("requestId"))):
                return
        else:
            if len(pending) >= 64:
                await error(rid, -32000, "Too many pending requests", batch)
                return
            if rid in pending:
                await error(rid, -32600, "Request ID already in use", batch)
                return
            if method == "initialize" and state == "new":
                state, init_id = "initializing", rid
            elif method == "initialize" or (state != "ready" and method != "ping"):
                await error(rid, -32600, "Invalid request for the current initialization state", batch)
                return
            if method == "tools/call":
                if msg["params"].get("name") not in tool_names:
                    await error(rid, -32602, "Unknown tool", batch)
                    return
                now = time.monotonic()
                credits, last = min(32.0, credits + (now - last) * 8), now
                if credits < 1:
                    await error(rid, -32000, "STAAD tool call rate exceeded. This call did not start.", batch)
                    return
                credits -= 1
            pending.add(rid)
            if batch is not None:
                batch.waiting.add(rid)
                batch_of[rid] = batch
        await source.send(SessionMessage(envelope))

    async def read():
        async with source:
            while True:
                line = await anyio.to_thread.run_sync(_read_frame, stdin)
                if line == b"":
                    return
                if isinstance(line, Oversized):
                    # answer with the request's own id when it could be read, so the client is not left waiting
                    await error(line.rid, -32600, f"MCP frame over {MAX_FRAME >> 20} MiB. This request did not start.")
                    continue
                if line is None:
                    await error(None, -32600, "Incomplete MCP frame")
                    continue
                if not line.strip():
                    continue        # a blank line between frames is not a message: nothing to answer
                try:
                    msg = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
                except (ValueError, RecursionError):
                    await error(None, -32700, "Parse error")
                    continue
                if not isinstance(msg, list):
                    await handle(msg, None)
                    continue
                # JSON-RPC batch (MCP 2025-03-26 servers MUST accept them): each member is handled as its own
                # message; the replies go back as one array once every request of the batch is answered.
                if protocol_version is not None and protocol_version != "2025-03-26":
                    await error(None, -32600, "This MCP revision does not support batches")
                    continue
                if not msg or len(msg) > MAX_BATCH:
                    await error(None, -32600, "Invalid request" if not msg else f"Batch over {MAX_BATCH} messages")
                    continue
                batch = _Batch(len(msg))
                for member in msg:
                    await handle(member, batch)
                batch.complete = True
                await flush(batch)

    async def output():
        nonlocal state, init_id, protocol_version
        async with sink:
            async for message in sink:
                response = message.message.root
                batch = None
                if isinstance(response, (types.JSONRPCResponse, types.JSONRPCError)):
                    pending.discard(response.id)
                    batch = batch_of.pop(response.id, None)
                    if batch is not None:
                        batch.waiting.discard(response.id)
                    if state == "initializing" and response.id == init_id:
                        if isinstance(response, types.JSONRPCResponse):
                            protocol_version = response.result.get("protocolVersion")
                        state = "negotiated" if isinstance(response, types.JSONRPCResponse) else "new"
                data = response.model_dump_json(by_alias=True, exclude_none=True).encode()
                if len(data) > MAX_RESPONSE and isinstance(response, types.JSONRPCResponse):
                    await error(response.id, -32603, "Result exceeds delivery limit. Inspect edits before retrying.",
                                batch)
                else:
                    await deliver(batch, data)

    async with anyio.create_task_group() as group:
        group.start_soon(read)
        group.start_soon(output)
        await server.run(incoming, outgoing, server.create_initialization_options())

