"""Regression tests for the second audit of 0.8.0 (8 Dec 2026, by Gemini) and for Gemini CLI / Antigravity as
MCP clients. Written by Gemini against 0.8.0; reviewed and merged on top of the first audit's fixes
(test_audit_0_8_0.py), with the tests of the changes that were not taken replaced (see docs/AUDIT_2_REVIEW.md)."""

import asyncio
import json
import os
import time

import pytest

import actions
import client_config
import fake_openstaad
import server
import staad_bridge
import std_file
import stdio_transport
import tools_impl
from fake_openstaad import FakeMarshal, FakeStaad
from staad_bridge import STAADBridge
from test_actions import FRAME


def call(_action, /, **params):
    return asyncio.run(actions.execute(_action, params))


@pytest.fixture(autouse=True)
def short_analysis_grace(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STAAD_MCP_OUTPUT", str(tmp_path / "output"))
    path = str(tmp_path / "frame.std")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(FRAME)
    app = FakeStaad(os.path.abspath(path))
    app.results_available = False
    bridge = STAADBridge(lambda: FakeMarshal(app), busy_retries=1)
    tools_impl.set_bridge(bridge)
    yield app, bridge, path
    bridge.close()
    tools_impl.set_bridge(None)


# ------------------------------------------------------------------ MCP protocol & stdio transport
def _run_stdio(messages: list[str], expected_replies: int, split: bool = False) -> list[dict | list]:
    """Feed messages line-by-line over an OS pipe, waiting for replies before closing stdin (as real clients do)."""
    old = os.environ.get("STAAD_MCP_SPLIT")
    os.environ["STAAD_MCP_SPLIT"] = "1" if split else "0"
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    try:
        mcp = server.create_server()
        stdin = os.fdopen(r_in, "rb", buffering=0)
        stdout = os.fdopen(w_out, "wb", buffering=0)
        client_w = os.fdopen(w_in, "wb", buffering=0)
        client_r = os.fdopen(r_out, "rb", buffering=0)
        replies: list[dict | list] = []

        async def driver():
            import anyio
            for raw in messages:
                await anyio.to_thread.run_sync(client_w.write, (raw + "\n").encode("utf-8"))
                # Wait for initialize response before sending notifications/initialized (MCP handshake order)
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("method") == "initialize":
                    line = await anyio.to_thread.run_sync(client_r.readline)
                    replies.append(json.loads(line.decode("utf-8")))
            while len(replies) < expected_replies:
                line = await anyio.to_thread.run_sync(client_r.readline)
                if not line:
                    break
                replies.append(json.loads(line.decode("utf-8")))
            client_w.close()

        async def go():
            import anyio
            tool_names = {t.name for t in await mcp.list_tools()}
            async with anyio.create_task_group() as tg:
                tg.start_soon(driver)
                await stdio_transport.serve(mcp._mcp_server, tool_names, stdin, stdout, server.may_cancel)
            stdout.close()

        asyncio.run(go())
        client_r.close()
        stdin.close()
        return replies
    finally:
        if old is None:
            os.environ.pop("STAAD_MCP_SPLIT", None)
        else:
            os.environ["STAAD_MCP_SPLIT"] = old


def test_stdio_accepts_null_params_on_initialized_and_tools_list(env):
    """Clients sending params: null on parameterless messages must not wedge the session."""
    replies = _run_stdio([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                               "clientInfo": {"name": "gemini-cli", "version": "1.0"}}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": None}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": None}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": None}),
    ], expected_replies=3)
    by_id = {r["id"]: r for r in replies}
    assert "result" in by_id[1]
    assert "result" in by_id[2] and by_id[2]["result"]["tools"][0]["name"] == "staad"
    assert "result" in by_id[3]


def _handshake(version: str) -> list[str]:
    return [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": version, "capabilities": {},
                                   "clientInfo": {"name": "client", "version": "1.0"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})]


def test_stdio_batches_only_on_2025_03_26(env):
    """JSON-RPC batching was added in MCP 2025-03-26 and removed in 2025-06-18; 2024-11-05 never had it."""
    batch = json.dumps([
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 1, "progress": 1}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    ])
    replies = _run_stdio(_handshake("2025-03-26") + [batch], expected_replies=2)
    assert isinstance(replies[1], list) and {r["id"] for r in replies[1]} == {2, 3}
    for version in ("2024-11-05", "2025-06-18"):
        replies = _run_stdio(_handshake(version) + [json.dumps([{"jsonrpc": "2.0", "id": 2, "method": "ping"}])],
                             expected_replies=2)
        assert replies[1]["error"]["code"] == -32600, version


def test_a_batch_notification_frees_its_reserved_share():
    """A member that sends no reply must not keep 512 bytes of the batch's response frame reserved."""
    import anyio

    class Quiet:
        request_handlers: dict = {}

        def create_initialization_options(self):
            return None

        async def run(self, incoming, outgoing, options):
            async with incoming, outgoing:
                async for _ in incoming:
                    pass

    seen: list = []
    original = stdio_transport._Batch

    class Watched(original):
        def __init__(self, size):
            super().__init__(size)
            seen.append(self)

    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    members = [{"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 1, "progress": 1}},
               {"jsonrpc": "2.0", "id": 9, "result": {}},
               {"jsonrpc": "2.0", "method": "x", "result": {}}]
    os.write(w_in, (json.dumps(members) + "\n").encode())
    os.close(w_in)
    stdio_transport._Batch = Watched
    try:
        with os.fdopen(r_in, "rb", buffering=0) as stdin, os.fdopen(w_out, "wb", buffering=0) as stdout:
            anyio.run(stdio_transport.serve, Quiet(), set(), stdin, stdout)
    finally:
        stdio_transport._Batch = original
        os.close(r_out)
    assert len(seen) == 1 and seen[0].left == 0


def test_gemini_compatible_tool_input_schema(monkeypatch):
    """Tool inputSchema must emit plain object params (no anyOf/null union) for Gemini."""
    for split in ("0", "1"):
        monkeypatch.setenv("STAAD_MCP_SPLIT", split)
        mcp = server.create_server()
        tools = asyncio.run(mcp.list_tools())
        for tool in tools:
            params_schema = tool.inputSchema["properties"]["params"]
            assert params_schema["type"] == "object"
            assert "anyOf" not in params_schema
            assert tool.inputSchema["additionalProperties"] is False


# ------------------------------------------------------------------ Security & validation fixes
def test_apply_std_commands_blocks_semicolon_injection():
    with pytest.raises(std_file.StdEditError):
        std_file.add_to_load_case(
            FRAME, 1, ['WIND LOAD X 1 TYPE 1 ; INCLUDE "C:\\evil.std"'], None)
    with pytest.raises(std_file.StdEditError):
        std_file.add_definition(
            FRAME, ["DEFINE WIND LOAD", "TYPE 1 ; DELETE MEMBER 1 TO 6"], "UNIT METER KN")
    with pytest.raises(std_file.StdEditError):
        std_file.add_definition(
            FRAME, ["DEFINE WIND LOAD ; FINISH", "TYPE 1"], "UNIT METER KN")


def test_direct_command_rejects_bool_nan_and_bad_types():
    with pytest.raises(std_file.StdEditError):
        std_file.direct_command(tau_tolerance=True)
    with pytest.raises(std_file.StdEditError):
        std_file.direct_command(tau_tolerance=float("nan"))
    with pytest.raises(std_file.StdEditError):
        std_file.direct_command(direct_iterations="abc")  # type: ignore[arg-type]


def test_define_steel_design_does_not_save_when_locked_or_analyzing(env, monkeypatch):
    app, _, _ = env
    app.results_available = True
    saves = []
    orig_save = app.root.SaveModel

    def spy_save(flag):
        saves.append(flag)
        return orig_save(flag)

    monkeypatch.setattr(app.root, "SaveModel", spy_save)
    out = call("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000.0}])
    assert out["status"] == "confirmation_required"
    assert saves == []


def test_define_steel_design_rejects_bool_and_preserves_members_on_command_switch(env):
    bad = call("set_design_settings", parameters=[{"parameter": "FYLD", "value": True}])
    assert bad["status"] == "error" and bad["error"]["code"] == "invalid_input"

    first = call("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000.0}],
                 command="check_code", members=[1, 2, 3])
    assert first["status"] == "ok"
    switched = call("set_design_settings", command="select")
    assert switched["status"] == "ok"
    assert any("SELECT MEMB 1 TO 3" in line for line in switched["design_block"])


def test_plate_forces_summary_includes_moments_shears_and_membrane(env):
    app, _, _ = env
    app.results_available = True
    out = call("create_plates", incidences=[[1, 2, 4, 3]], thickness=0.25, allow_unlock=True)
    assert out["status"] == "ok"
    app.results_available = True
    summary = call("get_analysis_summary", result_type="plate_forces", load_cases=["1"])
    assert summary["status"] == "ok", summary
    peaks = summary["summary"]["peaks"]
    assert set(peaks) >= {"MX", "MY", "MXY", "QX", "QY", "NX", "NY", "NXY"}


def test_plate_line_resultants_coincident_nodes_returns_validation_error(env):
    app, _, _ = env
    app.nodes[99] = (0.0, 0.0, 0.0)   # coincides with node 1
    out = call("create_plates", incidences=[[1, 2, 4, 3]], thickness=0.25)
    assert out["status"] == "ok"
    app.results_available = True
    res = call("get_results", result_type="plate_line_resultants",
               filters={"plate": "1", "start_node": "1", "end_node": "99"})
    assert res["status"] == "error" and res["error"]["code"] == "invalid_input"


def test_number_filter_rejects_nan_and_negative_deflection_limit(env):
    app, _, _ = env
    app.results_available = True
    out = call("get_results", result_type="support_reactions",
               filters={"component": "FY", "min_abs": "nan"})
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"
    out = call("get_results", result_type="member_deflections", filters={"limit": "-360"})
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"


def test_export_report_handles_modal_table_and_malformed_specs(env):
    app, _, _ = env
    app.results_available = True
    out = call("export_report", title="Audit check",
               summaries=["node_displacements", "mode_shapes"],
               tables=[{"result_type": "modal_frequencies"}, {"result_type": "support_reactions", "max_rows": -1}],
               units="kip_ft")
    assert out["status"] == "ok", out
    html_text = open(out["report_file"], encoding="utf-8").read()
    assert "Table: modal_frequencies" in html_text
    assert any("mode_shapes" in p for p in out["not_included"])
    assert any("max_rows" in p for p in out["not_included"])


def test_call_api_read_rejects_bad_size_and_extra_keys(env):
    out = call("call_api_read", object="Geometry", method="GetNodeList",
               args=[{"out": "long_array", "size": "not_int"}])
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"
    out = call("call_api_read", object="Geometry", method="GetNodeList",
               args=[{"out": "long_array", "size": True}])
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"
    out = call("call_api_read", object="Geometry", method="GetNodeCount",
               args=[{"out": "long", "typo": 1}])
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"


def test_set_job_info_refuses_while_analyzing(env, monkeypatch):
    monkeypatch.setattr(fake_openstaad._Root, "IsAnalyzing", lambda self: 1)
    out = call("set_job_info", fields={"job_name": "Blocked"})
    assert out["status"] == "error" and out["error"]["code"] == "analysis_running"


def test_capture_view_restores_scales_on_failure(env, monkeypatch):
    app, _, _ = env
    app.results_available = True
    before = list(app.root.View.scales)

    def fail_refresh():
        raise fake_openstaad.FakeComError(-2147467259)

    monkeypatch.setattr(app.root.View, "RefreshView", fail_refresh)
    out = call("capture_view", show=["bending_z"], scale_factor=5.0)
    assert out["status"] == "error"
    assert app.root.View.scales == before
    assert app.root.View.diagrams == set()


def test_list_available_results_reports_all_summary_tools(env):
    app, _, _ = env
    app.results_available = True
    out = call("list_available_results")
    by_name = {e["result_type"]: e for e in out["result_types"]}
    for name in ("plate_forces", "plate_stresses", "static_check", "member_force_envelope",
                 "member_deflections", "plate_corner_forces"):
        assert by_name[name]["summary_tool"] is True


def test_queued_action_times_out_with_busy_when_active_exceeds_limit(env, monkeypatch):
    monkeypatch.setenv("STAAD_MCP_BUSY_AFTER", "5")

    async def scenario():
        await actions._lock.acquire()
        # Simulate an active call that has already been running for 4.8s (0.2s left of 5s limit)
        actions._running = actions._Running("get_model_status", time.monotonic() - 4.8)
        try:
            return await actions.execute("get_model_status", {})
        finally:
            actions._running = None
            actions._lock.release()

    out = asyncio.run(scenario())
    assert out["status"] == "error" and out["error"]["code"] == "busy"


def test_dry_run_not_swallowed_by_try(env):
    _, bridge, _ = env
    assert call("get_model_status")["status"] == "ok"   # attach COM worker first
    with pytest.raises(staad_bridge.DryRunStop):
        bridge.submit("_try", "Root", "UpdateStructure", _dry_run=True).result()


# ------------------------------------------------------------------ Gemini & multi-client configuration
def test_client_config_configures_and_removes_gemini_cli_and_antigravity(tmp_path, monkeypatch):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    local = tmp_path / "local"
    (appdata / "Claude").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "settings.json").write_text(
        json.dumps({"theme": "Dark", "mcpServers": {"other": {"command": "other.exe"}, "staad-pro": {"command": "old"}}}),
        encoding="utf-8",
    )
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".gemini" / "antigravity" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"etabs": {"command": "etabs.exe"}}}),
        encoding="utf-8",
    )
    (home / ".gemini" / "config").mkdir(parents=True)

    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("GEMINI_CLI_HOME", raising=False)
    monkeypatch.setattr(client_config.shutil, "which", lambda _: None)

    entry = {"command": r"C:\StaadMcp\staad-mcp-server.exe"}
    assert client_config.run(entry) == 0

    # Claude Desktop: single-tool (no STAAD_MCP_SPLIT)
    claude_cfg = json.loads((appdata / "Claude" / "claude_desktop_config.json").read_text(encoding="utf-8"))
    assert claude_cfg["mcpServers"]["staad"] == entry

    # Codex: split mode
    codex_text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert 'STAAD_MCP_SPLIT = "1"' in codex_text and 'model = "gpt-5"' in codex_text

    # Gemini CLI: preserves theme + other servers, removes legacy staad-pro, sets STAAD_MCP_SPLIT=1
    cli_cfg = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert cli_cfg["theme"] == "Dark"
    assert "other" in cli_cfg["mcpServers"] and "staad-pro" not in cli_cfg["mcpServers"]
    assert cli_cfg["mcpServers"]["staad"]["command"] == entry["command"]
    assert cli_cfg["mcpServers"]["staad"]["env"]["STAAD_MCP_SPLIT"] == "1"

    # Antigravity (both ~/.gemini/antigravity and ~/.gemini/config): preserves etabs, sets STAAD_MCP_SPLIT=1
    agy_cfg = json.loads((home / ".gemini" / "antigravity" / "mcp_config.json").read_text(encoding="utf-8"))
    assert agy_cfg["mcpServers"]["etabs"] == {"command": "etabs.exe"}
    assert agy_cfg["mcpServers"]["staad"]["env"]["STAAD_MCP_SPLIT"] == "1"

    agy2_cfg = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert agy2_cfg["mcpServers"]["staad"]["env"]["STAAD_MCP_SPLIT"] == "1"

    # Idempotent re-run preserves user env overrides
    cli_cfg["mcpServers"]["staad"]["env"]["STAAD_MCP_SPLIT"] = "0"
    (home / ".gemini" / "settings.json").write_text(json.dumps(cli_cfg), encoding="utf-8")
    assert client_config.run(entry) == 0
    cli_cfg_after = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert cli_cfg_after["mcpServers"]["staad"]["env"]["STAAD_MCP_SPLIT"] == "0"

    # Removal cleans all clients while preserving other servers
    assert client_config.run(None) == 0
    assert "staad" not in json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "other" in json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "staad" not in json.loads((home / ".gemini" / "antigravity" / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "etabs" in json.loads((home / ".gemini" / "antigravity" / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]


def test_codex_malformed_toml_table_handled_cleanly(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('mcp_servers = "not_a_table"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a TOML table"):
        client_config._codex(cfg, {"command": "staad.exe"})


def test_antigravity_1x_file_is_not_created_beside_a_2x_config(tmp_path, monkeypatch):
    """2.x keeps other data in ~/.gemini/antigravity: that folder alone is not a 1.x install."""
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".gemini" / "config").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("GEMINI_CLI_HOME", raising=False)
    monkeypatch.setattr(client_config.shutil, "which", lambda _: None)
    assert [(label, path.parent.name) for label, path in client_config.gemini_files()] == [("Antigravity", "config")]
    (home / ".gemini" / "config").rmdir()                # a 1.x-only install: its folder is the sign
    assert [label for label, _ in client_config.gemini_files()] == ["Antigravity 1.x"]
    # Gemini CLI: its settings file, or `gemini` on PATH; GEMINI_CLI_HOME moves its .gemini folder
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("GEMINI_CLI_HOME", str(other))
    monkeypatch.setattr(client_config.shutil, "which", lambda _: "gemini.cmd")
    assert ("Gemini CLI", other / ".gemini" / "settings.json") in client_config.gemini_files()


def test_codex_uninstall_when_staad_is_its_only_server(tmp_path):
    """0.8.0: removing the last [mcp_servers.*] table failed the TOML round-trip check and left the entry."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('model = "gpt-5"\n', encoding="utf-8")
    assert client_config._codex(cfg, {"command": "staad.exe"}) == "configured"
    assert client_config._codex(cfg, None) == "removed"
    assert "staad" not in cfg.read_text(encoding="utf-8") and 'model = "gpt-5"' in cfg.read_text(encoding="utf-8")
    cfg.write_text("a = = 1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not valid TOML"):
        client_config._codex(cfg, {"command": "staad.exe"})


def test_dry_run_of_set_units_gives_the_refusals_of_the_call(env, monkeypatch):
    app, _, _ = env
    app.results_available = True
    current = call("get_model_status")["input_units"]["preset"]
    other = "kip_ft" if current != "kip_ft" else "kN_m"
    locked = call("set_units", unit_preset=other, dry_run=True)
    assert locked["status"] == "confirmation_required" and locked["dry_run"]
    assert call("set_units", unit_preset=other, dry_run=True, allow_unlock=True)["status"] == "ok"
    assert call("set_units", unit_preset=current, dry_run=True)["status"] == "ok"    # no change needs nothing
    monkeypatch.setattr(fake_openstaad._Root, "GetAnalysisStatus", lambda self, *a: 1)
    assert call("set_units", unit_preset=other, dry_run=True)["error"]["code"] == "analysis_running"


def test_semicolons_inside_allowed_blocks():
    # data items separated by ';' are still written
    text, info = std_file.add_to_load_case(FRAME, 1, ["NOTIONAL LOAD", "1 X 0.002 ; 1 Z 0.002"], None)
    assert "1 X 0.002 ; 1 Z 0.002" in text
    # a command behind a ';' is checked like a line of its own, in every block
    for lines in (["NOTIONAL LOAD", "1 X 0.002 ; MEMBER PROPERTY AMERICAN"],
                  ["NOTIONAL LOAD ; PERFORM ANALYSIS"]):
        with pytest.raises(std_file.StdEditError):
            std_file.add_to_load_case(FRAME, 1, lines, None)
    with pytest.raises(std_file.StdEditError):
        std_file.add_definition(FRAME, ["DEFINE WIND LOAD", "TYPE 1 ; SUPPORTS", "1 PINNED"], "UNIT METER KN")
    for block in (["START CONCRETE DESIGN", "CODE ACI", "END CONCRETE DESIGN ; FINISH"],
                  ["START CONCRETE DESIGN ; CONSTANTS", "CODE ACI", "END CONCRETE DESIGN"],
                  ["START CONCRETE DESIGN", "CODE ACI ; DELETE MEMBER 1", "END CONCRETE DESIGN"]):
        with pytest.raises(std_file.StdEditError):
            std_file.set_concrete_design(FRAME, block, None)
    with pytest.raises(std_file.StdEditError):
        std_file.add_to_load_case(FRAME, 1, ["NOTIONAL LOAD", "1 X 0.002\x7f"], None)


def test_design_members_empty_list_asks_for_all(env):
    first = call("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000.0}],
                 command="check_code", members=[1, 2, 3])
    assert first["status"] == "ok"
    everything = call("set_design_settings", command="select", members=[])
    assert everything["status"] == "ok"
    assert any(line.strip().upper() == "SELECT ALL" for line in everything["design_block"]), everything["design_block"]


def test_log_level_and_timeouts_survive_a_mistyped_setting(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_OPEN_TIMEOUT", "3 minutes")
    monkeypatch.setenv("STAAD_MCP_VIEW_SETTLE", "nan")
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_TIMEOUT", "0")
    assert staad_bridge._env_float("STAAD_MCP_OPEN_TIMEOUT", 180.0, minimum=1.0) == 180.0
    assert staad_bridge._env_float("STAAD_MCP_VIEW_SETTLE", 1.0) == 1.0
    assert staad_bridge._env_float("STAAD_MCP_ANALYSIS_TIMEOUT", 3600.0, minimum=1.0) == 1.0
