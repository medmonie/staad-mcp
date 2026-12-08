"""STAAD.Pro MCP server (stdio). The MCP client (Claude Desktop, Codex, Gemini CLI, Antigravity) launches this
process; it drives Bentley STAAD.Pro through OpenSTAAD.

The same method as the CSI (ETABS / SAP2000 / SAFE), Revit and Civil 3D MCP servers: ONE tool named `staad`
with `action` and `params`, so the Claude app has a single thing to allow, once. Set STAAD_MCP_SPLIT=1 to expose two
tools instead (`staad_read`, `staad_edit`) to allow reading without allowing changes (--configure-clients sets it
for Codex, Gemini CLI and Antigravity).

    server.py                                 run over stdio
    server.py --configure-clients [command]   add "staad" to Claude Desktop / Codex / Gemini CLI / Antigravity
                                              (removes the old "staad-pro")
    server.py --remove-clients                remove it again
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from typing import Any

# Reserve the original pipe before importing SDKs or native COM libraries, so a native write to fd 1 can never
# corrupt the protocol stream (as in the CSI server).
_wire = None
if __name__ == "__main__" and not {"--configure-clients", "--remove-clients", "-h", "--help"} & set(sys.argv[1:]):
    _wire = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        set_stdout = ctypes.WinDLL("kernel32", use_last_error=True).SetStdHandle
        set_stdout.argtypes = (wintypes.DWORD, wintypes.HANDLE)
        set_stdout.restype = wintypes.BOOL
        if not set_stdout(-11, msvcrt.get_osfhandle(sys.stdout.fileno())):
            raise ctypes.WinError(ctypes.get_last_error())

import logging

import pydantic_core
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolRequest, CallToolResult, ListToolsRequest, PingRequest, TextContent, ToolAnnotations

import actions
import catalog
import tools_impl
from stdio_transport import serve
from staad_bridge import preload_com

log = logging.getLogger("staad_mcp.server")

#: request id -> True once the action started working (it then cannot be cancelled)
STARTED: dict[Any, bool] = {}


def may_cancel(request_id: Any) -> bool:
    """notifications/cancelled: withdraw a call that is still waiting; a call STAAD.Pro is working on cannot be
    stopped, so its cancellation is ignored (as the MCP specification allows) and it answers with its outcome."""
    if STARTED.get(request_id):
        log.warning("Cancellation ignored: STAAD.Pro is already working on the call.")
        return False
    return True


class StaadServer(FastMCP):
    """Tools only; refuse unknown top-level arguments instead of silently dropping them."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        handlers = self._mcp_server.request_handlers
        for request in [r for r in handlers if r not in (PingRequest, ListToolsRequest, CallToolRequest)]:
            del handlers[request]

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            props = dict(tool.inputSchema.get("properties") or {})
            if "params" in props:
                # FastMCP describes `params: dict | None = None` as anyOf [object, null] next to "default" and
                # "title". Gemini's function calling validates tool schemas strictly and clients built on it
                # refuse anyOf with sibling keywords, so the tool is advertised with a plain optional object;
                # call_tool still accepts params omitted or null.
                props["params"] = {
                    "type": "object", "title": "Params",
                    "description": "The action's parameters as an object (action='help' lists them); omit or {} "
                                   "when the action takes none."}
            tool.inputSchema = {**tool.inputSchema, "properties": props, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments):
        if set(arguments or {}) - {"action", "params"}:
            return _error({"status": "error", "error": {"code": "invalid_parameters",
                                                        "message": "Only action and params are accepted."}})
        if not isinstance((arguments or {}).get("action"), str):
            return _error({"status": "error", "error": {"code": "invalid_parameters",
                                                        "message": "action must be a string."}})
        if arguments.get("params") is not None and not isinstance(arguments["params"], dict):
            return _error({"status": "error", "error": {"code": "invalid_parameters",
                                                        "message": "params must be an object."}})
        return await super().call_tool(name, arguments)

    async def run_stdio_async(self):
        await serve(self._mcp_server, {t.name for t in await self.list_tools()},
                    sys.stdin.buffer, _wire or sys.stdout.buffer, may_cancel)


def _text(result: Any) -> str:
    return pydantic_core.to_json(result, fallback=str, inf_nan_mode="null").decode()


def _error(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(isError=True, content=[TextContent(type="text", text=_text(payload))])


def _wants_progress(ctx: Context | None) -> bool:
    try:
        meta = ctx.request_context.meta if ctx is not None else None
    except (AttributeError, ValueError, LookupError):
        return False
    return meta is not None and getattr(meta, "progressToken", None) is not None


async def _heartbeat(ctx: Context, action: str) -> None:
    """notifications/progress every STAAD_MCP_PROGRESS_EVERY seconds (default 15) while a call runs, when the
    request asked for progress (_meta.progressToken). The MCP specification lets a client reset its timeout on
    progress, so a long plate mesh or analysis is not given up and then repeated. No total: STAAD.Pro reports none."""
    try:
        every = max(1.0, float(os.environ.get("STAAD_MCP_PROGRESS_EVERY", 15)))
    except ValueError:
        every = 15.0
    started = time.monotonic()
    beats = 0
    try:
        while True:
            await asyncio.sleep(every)
            beats += 1
            await ctx.report_progress(beats, message=f"STAAD.Pro is working on {action}: "
                                                     f"{time.monotonic() - started:.0f} s")
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - progress is best effort; the call itself goes on
        log.debug("Progress notification failed", exc_info=True)


async def run_tool(ctx: Context | None, action: str, params: dict[str, Any] | None, allow_read: bool,
                   allow_edit: bool) -> Any:
    name = (action or "").strip()
    act = actions.ACTIONS.get(name)
    if act is not None and act.kind == "edit" and not allow_edit:
        return _error({"status": "error", "error": {"code": "wrong_tool",
                                                    "message": f"'{name}' changes the model: use staad_edit."}})
    if act is not None and act.kind == "read" and not allow_read:
        return _error({"status": "error", "error": {"code": "wrong_tool",
                                                    "message": f"'{name}' only reads: use staad_read."}})
    try:
        rid = ctx.request_context.request_id if ctx is not None else object()
    except (AttributeError, ValueError, LookupError):      # called outside a request, as _wants_progress allows
        rid = object()
    STARTED[rid] = False
    beat = asyncio.create_task(_heartbeat(ctx, name)) if _wants_progress(ctx) else None
    try:
        result = await actions.execute(name, params, on_start=lambda: STARTED.__setitem__(rid, True))
    finally:
        STARTED.pop(rid, None)
        if beat is not None:
            beat.cancel()
    if isinstance(result, dict) and result.get("status") == "error":
        return _error(result)
    return _text(result)


READ_TOOL = ToolAnnotations(title="STAAD.Pro (read models and results)", readOnlyHint=True, destructiveHint=False,
                            openWorldHint=False)
EDIT_TOOL = ToolAnnotations(title="STAAD.Pro", readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                            openWorldHint=False)


def create_server() -> FastMCP:
    mcp = StaadServer(catalog.SERVER_NAME, instructions=catalog.SERVER_INSTRUCTIONS)
    mcp._mcp_server.version = catalog.SERVER_VERSION
    if os.environ.get("STAAD_MCP_SPLIT", "").strip().lower() in ("1", "true", "yes"):
        @mcp.tool(name="staad_read", description=catalog.tool_description("read"), annotations=READ_TOOL)
        async def tool_read(action: str, ctx: Context, params: dict[str, Any] | None = None) -> Any:
            return await run_tool(ctx, action, params, allow_read=True, allow_edit=False)

        @mcp.tool(name="staad_edit", description=catalog.tool_description("edit"), annotations=EDIT_TOOL)
        async def tool_edit(action: str, ctx: Context, params: dict[str, Any] | None = None) -> Any:
            return await run_tool(ctx, action, params, allow_read=False, allow_edit=True)
    else:
        @mcp.tool(name="staad", description=catalog.tool_description("all"), annotations=EDIT_TOOL)
        async def staad(action: str, ctx: Context, params: dict[str, Any] | None = None) -> Any:
            return await run_tool(ctx, action, params, allow_read=True, allow_edit=True)
    return mcp


def _default_entry() -> dict[str, Any]:
    if getattr(sys, "frozen", False):
        return {"command": sys.executable}
    return {"command": sys.executable, "args": [os.path.abspath(__file__)]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="STAAD.Pro MCP server (stdio)")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--configure-clients", nargs="?", const="", metavar="COMMAND",
                       help="add this server to Claude Desktop, Codex, Gemini CLI and Antigravity "
                            "(COMMAND default: this server)")
    modes.add_argument("--remove-clients", action="store_true",
                       help="remove it from Claude Desktop, Codex, Gemini CLI and Antigravity")
    args = parser.parse_args(argv)
    if args.configure_clients is not None or args.remove_clients:
        import client_config
        if args.remove_clients:
            return client_config.run(None)
        entry = {"command": args.configure_clients} if args.configure_clients else _default_entry()
        return client_config.run(entry)
    preload_com()
    log.info("STAAD.Pro MCP server %s starting: %d actions", catalog.SERVER_VERSION, len(actions.ACTIONS))
    try:
        create_server().run(transport="stdio")
    finally:
        bridge = tools_impl._bridge
        if bridge is not None:
            bridge.close()
        if _wire:
            _wire.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
