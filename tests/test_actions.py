"""Offline tests of the single-tool layer (actions.py, catalog.py, server.py): the same method as the CSI, Revit and
Civil 3D MCP servers - help, strict parameters, allow_unlock, dry_run, snapshot, change log, call_api_read,
design actions, and the MCP tool itself."""

import asyncio
import json
import os
import shutil

import pytest

import actions
import catalog
import tools_impl
from fake_openstaad import FakeMarshal, FakeStaad
from staad_bridge import STAADBridge

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
FRAME = """STAAD SPACE
UNIT METER KN
JOINT COORDINATES
1 0 0 0; 2 6 0 0; 3 0 3 0; 4 6 3 0; 5 0 6 0; 6 6 6 0;
MEMBER INCIDENCES
1 1 3; 2 2 4; 3 3 5; 4 4 6; 5 3 4; 6 5 6;
SUPPORTS
1 2 FIXED
LOAD 1 LOADTYPE Dead  TITLE DEAD
SELFWEIGHT Y -1
LOAD 2 LOADTYPE Live  TITLE LIVE
LOAD 3 LOADTYPE Wind  TITLE WIND X
LOAD COMB 101 1.4D+1.6L
1 1.4 2 1.6
PERFORM ANALYSIS
FINISH
"""


def call(_action, /, **params):
    return asyncio.run(actions.execute(_action, params))


@pytest.fixture(autouse=True)
def short_analysis_grace(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")


@pytest.fixture
def env(tmp_path, monkeypatch):
    out = tmp_path / "output"
    monkeypatch.setenv("STAAD_MCP_OUTPUT", str(out))
    path = str(tmp_path / "frame.std")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(FRAME)
    app = FakeStaad(os.path.abspath(path))
    app.results_available = False
    bridge = STAADBridge(lambda: FakeMarshal(app))
    tools_impl.set_bridge(bridge)
    yield app, bridge, path, out
    bridge.close()
    tools_impl.set_bridge(None)


def log_lines(out):
    path = out / "change_log.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# ------------------------------------------------------------------ help and parameters
def test_help_index_topics_and_unknown(env):
    out = call("help")
    assert out["status"] == "ok" and "get_model_status" in out["readActions"]
    assert "set_design_settings" in out["editActions"]
    out = call("help", topic="set_design_settings")
    params = out["set_design_settings"]["params"]
    assert params["allow_unlock"]["default"] is False and "dry_run" in params and "snapshot" in params
    assert params["command"]["one_of"][:2] == ["check_code", "select"]
    out = call("help", topics=["get_results", "run_design"])
    assert set(out) >= {"get_results", "run_design"}
    assert call("help", topic="nope")["status"] == "error"
    assert call("help", bogus=1)["status"] == "error"


def test_tool_description_lists_actions_without_parameters():
    text = catalog.tool_description()
    assert "action='help'" in text and "- set_design_settings:" in text and "LOCKED MODELS" in text
    assert "allow_unlock" in text and "dry_run" in text and "AISC 360-16" in text
    assert "max_rows" not in text.split("READ ACTIONS")[1].split("\n")[1]
    assert "- get_results:" in catalog.tool_description("read")
    assert "- run_analysis:" not in catalog.tool_description("read")


def test_unknown_action_and_strict_parameters(env):
    assert call("bogus")["error"]["code"] == "unknown_action"
    out = call("get_model_status", extra=1)
    assert out["error"]["code"] == "invalid_parameters" and "extra" in out["error"]["message"]
    assert "help" in out["error"]["hint"]
    out = call("define_load_case", title="X", load_type="dead", confirm_invalidate_results=True)
    assert out["error"]["code"] == "invalid_parameters"        # the old name is refused
    out = call("create_nodes", coordinates=[[0, 0, "1"]])
    assert out["error"]["code"] == "invalid_parameters"        # strict: no text for numbers


# ------------------------------------------------------------------ allow_unlock, change log
def test_allow_unlock_and_change_log(env):
    app, _, _, out_dir = env
    assert call("run_analysis")["status"] == "ok"
    out = call("define_load_case", title="EXTRA", load_type="live")
    assert out["status"] == "confirmation_required"
    out = call("define_load_case", title="EXTRA", load_type="live", allow_unlock=True)
    assert out["status"] == "ok"
    lines = log_lines(out_dir)
    assert [x["action"] for x in lines] == ["run_analysis", "define_load_case", "define_load_case"]
    assert [x["status"] for x in lines] == ["ok", "confirmation_required", "ok"]
    assert lines[-1]["params"]["title"] == "EXTRA"
    call("get_model_status")
    assert len(log_lines(out_dir)) == 3                        # reads are not logged


# ------------------------------------------------------------------ dry_run
def test_dry_run_stops_at_the_first_change(env):
    app, bridge, _, out_dir = env
    nodes = dict(app.nodes)
    out = call("create_nodes", coordinates=[[1, 2, 3], [4, 5, 6]], dry_run=True)
    assert out["status"] == "ok" and out["dry_run"] is True and out["changed"] is False
    assert out["would_call"] == "Geometry.AddNode" and out["preview"] == "up to the first change"
    assert app.nodes == nodes and bridge.dry_run is False
    out = call("create_beam_element", start_xyz=[0, 0, 0], end_xyz=[1, 0, 0], section_name="NOPE",
               dry_run=True)
    assert out["status"] == "error" and out["dry_run"] is True    # the checks still run
    assert log_lines(out_dir) == []                               # dry runs are not logged


def test_dry_run_of_an_input_file_edit_shows_the_diff(env):
    _, _, path, _ = env
    before = open(path, encoding="utf-8").read()
    out = call("set_analysis_type", analysis="pdelta", iterations=20, dry_run=True)
    assert out["status"] == "ok" and out["preview"] == "complete"
    assert "+PDELTA 20 ANALYSIS SMALLDELTA" in out["diff"] and "-PERFORM ANALYSIS" in out["diff"]
    assert open(path, encoding="utf-8").read() == before
    out = call("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000}], dry_run=True)
    assert out["status"] == "ok" and "+CODE AISC UNIFIED 2016" in out["diff"]
    assert open(path, encoding="utf-8").read() == before


def test_dry_run_of_set_units_and_save(env):
    app, _, _, _ = env
    units = (app.length_code, app.force_code)
    out = call("set_units", unit_preset="kip_ft", dry_run=True)
    assert out["dry_run"] and out["would"] == {"set_units_to": "kip_ft"}
    assert (app.length_code, app.force_code) == units
    out = call("open_or_save_model", action="save", dry_run=True)
    assert out["dry_run"] and out["would_save"]


# ------------------------------------------------------------------ snapshot
def test_snapshot_before_an_edit_and_on_its_own(env):
    _, _, path, _ = env
    out = call("define_load_case", title="SNOW", load_type="snow", snapshot=True)
    assert out["status"] == "ok", out
    snap = out["snapshot"]["snapshot"]
    assert os.path.isfile(snap) and "_staad_mcp_snapshots" in snap
    assert open(snap, encoding="utf-8").read().startswith("STAAD SPACE")
    out = call("snapshot_model", label="before review")
    assert out["status"] == "ok" and out["snapshot"].endswith("_before_review.std")
    out = call("define_load_case", title="SNOW2", load_type="snow", snapshot=True, dry_run=True)
    assert "snapshot" not in out                                   # no file for a dry run


# ------------------------------------------------------------------ raw reads, logs, groups
def test_call_api_read(env):
    out = call("call_api_read", object="Geometry", method="GetNodeCount")
    assert out["status"] == "ok" and out["return_value"] == 6 and out["changed"] is False
    out = call("call_api_read", object="Geometry", method="GetNodeCoordinates",
               args=[2, {"out": "double"}, {"out": "double"}, {"out": "double"}])
    assert [v["value"] for v in out["outputs"].values()] == [6.0, 0.0, 0.0]
    out = call("call_api_read", object="Geometry", method="AddNode", args=[1, 2, 3])
    assert out["status"] == "error" and "read-only" in out["error"]["message"]
    out = call("call_api_read", object="Root", method="GetSTAADFile", args=[{"out": "string"}, True])
    assert out["status"] == "ok"
    out = call("call_api_read", object="Geometry", method="GetNodeList", args=[{"out": "nope"}])
    assert out["status"] == "error"


def test_analysis_log_groups_and_selection(env):
    app, _, _, _ = env
    app.unstable_nodes = [(5, "FX")]
    assert call("run_analysis")["status"] == "ok"
    out = call("get_analysis_log")
    assert out["status"] == "ok" and out["instabilities"] == [{"node": 5, "direction": "FX"}]
    assert out["results_stale"] is False
    out = call("set_group", name="COLS", entity_type="member", ids=[1, 2], allow_unlock=True)
    assert out["status"] == "ok", out
    out = call("get_groups", name="_COLS")
    assert out["status"] == "ok"
    assert call("get_groups")["status"] == "ok"
    out = call("select_objects", entity_type="member", ids=[1], dry_run=True)
    assert out["dry_run"] is True
    assert call("get_selected")["status"] == "ok"


# ------------------------------------------------------------------ design actions
def test_design_settings_run_design_and_results(env, monkeypatch):
    app, bridge, path, _ = env
    out = call("run_design")
    assert out["status"] == "error" and "set_design_settings" in out["error"]["hint"]
    out = call("get_design_settings")
    assert out["status"] == "ok" and out["steel_design"] is None
    assert out["steel_codes"]["default"] == "AISC 360-16"
    out = call("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000}])
    assert out["status"] == "ok" and out["code"] == "AISC 360-16" and out["code_source"] == "default"
    assert call("get_design_settings")["steel_design"]["code"] == "AISC 360-16"

    real = app.root.AnalyzeEx

    def analyse_with_design(silent, hidden, wait):
        rc = real(silent, hidden, wait)
        shutil.copyfile(os.path.join(DATA, "design_aisc360.anl"), os.path.splitext(path)[0] + ".ANL")
        return rc

    monkeypatch.setattr(app.root, "AnalyzeEx", analyse_with_design)
    app.steel_ratios = {1: 0.0386417, 2: 0.0764315, 3: 0.0386418, 4: 0.935335, 5: 0.935348, 6: 1.07608}
    out = call("run_design")
    assert out["status"] == "ok", out
    assert out["design"]["governing"]["member"] == 6 and out["design"]["count_failing"] == 1
    out = call("get_design_results", view="table", only_failing=True)
    assert [r["member"] for r in out["rows"]] == [6]


# ------------------------------------------------------------------ the MCP tool
def test_one_tool_over_mcp(env):
    from mcp.shared.memory import create_connected_server_and_client_session

    import server

    async def session():
        mcp = server.create_server()
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            tools = (await client.list_tools()).tools
            assert [t.name for t in tools] == ["staad"]
            assert set(tools[0].inputSchema["properties"]) == {"action", "params"}
            ok = await client.call_tool("staad", {"action": "get_model_status"})
            assert not ok.isError and json.loads(ok.content[0].text)["status"] == "ok"
            bad = await client.call_tool("staad", {"action": "bogus"})
            assert bad.isError and "unknown_action" in bad.content[0].text
            hlp = await client.call_tool("staad", {"action": "help", "params": {"topic": "run_design"}})
            assert "run_design" in json.loads(hlp.content[0].text)

    asyncio.run(session())


def test_split_tools(env, monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session

    import server
    monkeypatch.setenv("STAAD_MCP_SPLIT", "1")

    async def session():
        mcp = server.create_server()
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            assert sorted(t.name for t in (await client.list_tools()).tools) == ["staad_edit", "staad_read"]
            out = await client.call_tool("staad_read", {"action": "run_analysis"})
            assert out.isError and "staad_edit" in out.content[0].text
            out = await client.call_tool("staad_edit", {"action": "get_model_status"})
            assert out.isError and "staad_read" in out.content[0].text

    asyncio.run(session())


def test_busy_answer_when_an_action_runs_too_long(env, monkeypatch):
    import time

    async def scenario():
        await actions._lock.acquire()
        actions._running = actions._Running("run_analysis", time.monotonic() - 99999)
        try:
            return await actions.execute("get_model_status", {})
        finally:
            actions._running = None
            actions._lock.release()

    out = asyncio.run(scenario())
    assert out["status"] == "error" and out["error"]["code"] == "busy"
