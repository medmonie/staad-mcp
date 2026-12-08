"""Regression tests for the defects found in the code audit of 7 Dec 2026 (offline, fake OpenSTAAD)."""

import asyncio
import os
import time

import pytest

import actions
import fake_openstaad
import staad_bridge
import tools_impl
from fake_openstaad import FakeComError, FakeMarshal, FakeStaad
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


@pytest.fixture
def com_calls(monkeypatch):
    """Names of the OpenSTAAD methods called, in order."""
    seen: list[str] = []
    original = FakeMarshal.call

    def spy(self, obj, method, *args):
        seen.append(method)
        return original(self, obj, method, *args)

    monkeypatch.setattr(FakeMarshal, "call", spy)
    return seen


# ------------------------------------------------------------------ a dry run stays a dry run
def test_dry_run_survives_cancellation_of_the_request(env, monkeypatch):
    """The client goes away while a dry run is still checking: the job must not turn real."""
    app, bridge, _ = env
    nodes = dict(app.nodes)
    original = FakeMarshal.call

    def slow(self, obj, method, *args):
        if method == "GetNodeCount":
            time.sleep(0.4)
        return original(self, obj, method, *args)

    monkeypatch.setattr(FakeMarshal, "call", slow)

    async def scenario():
        task = asyncio.create_task(actions.execute(
            "create_nodes", {"coordinates": [[7.0, 7.0, 7.0]], "dry_run": True}))
        await asyncio.sleep(0.15)                 # the job is on the COM thread, still reading
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    bridge.close()                                # waits for the job that was in progress
    assert app.nodes == nodes
    assert bridge.dry_run is False


# ------------------------------------------------------------------ reads do not save
def test_read_actions_do_not_save_the_model(env, com_calls):
    assert call("get_analysis_setup")["status"] == "ok"
    assert call("get_design_settings")["status"] == "ok"
    assert "SaveModel" not in com_calls


def test_run_design_honours_save_before_run(env, com_calls):
    assert call("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000.0}])["status"] == "ok"
    com_calls.clear()
    call("run_design", save_before_run=False)
    assert "SaveModel" not in com_calls
    call("run_design", save_before_run=True)
    assert "SaveModel" in com_calls


# ------------------------------------------------------------------ checks before the first change
def test_refused_load_leaves_no_new_load_case(env):
    app, _, _ = env
    cases = dict(app.primary)
    out = call("assign_point_or_member_load", target_type="member", object_ids=[1], load_case="NEW CASE",
               values=[5.0], load_type="concentrated", create_load_case_if_missing=True)
    assert out["error"]["code"] == "invalid_input"
    assert app.primary == cases


def test_dry_run_reports_a_load_that_would_be_refused(env):
    out = call("assign_point_or_member_load", target_type="member", object_ids=[1], load_case="1",
               values=[5.0], direction="NOPE", load_type="uniform", dry_run=True)
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"
    out = call("assign_point_or_member_load", target_type="member", object_ids=[1], load_case="1",
               values=[-5.0], direction="GY", load_type="uniform", dry_run=True)
    assert out["status"] == "ok" and out["checks_passed"] is True and "SetLoadActive" in out["message"]


def test_loads_are_written_as_before(env):
    app, _, _ = env
    out = call("assign_point_or_member_load", target_type="member", object_ids=[1, 2], load_case="2",
               values=[-5.0, -8.0], direction="GY", load_type="distributed")
    assert out["status"] == "ok" and out["applied"]["extent"] == "full length"
    out = call("assign_point_or_member_load", target_type="node", object_ids=[5], load_case="3",
               values=[12.0], direction="GX")
    assert out["status"] == "ok" and out["applied"]["FX"] == 12.0
    assert out["stored_on_first_entity"]["matches_request"] is True


def test_refused_members_create_no_section_property(env, com_calls):
    out = call("create_members", node_pairs=[[1, 999]], section_name="IPE400", section_table="European")
    assert out["error"]["code"] == "invalid_input"
    assert "CreateBeamPropertyFromTable" not in com_calls
    out = call("create_members", node_pairs=[[1, 999]], section_name="IPE400", section_table="European",
               dry_run=True)
    assert out["status"] == "error"


def test_plate_incidences_are_all_checked_before_the_first_plate(env, com_calls):
    out = call("create_plates", incidences=[[1, 2, 4, 3], [3, 4, 999]])
    assert out["error"]["code"] == "invalid_input"
    assert "AddPlate" not in com_calls


@pytest.mark.parametrize("region", [
    {"corners": [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], "divisions": ["a", "b"]},
    {"corners": [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], "divisions": 4},
    {"corners": [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], "mesh_size": "x"},
    {"corners": [1, 2, 3, 4], "mesh_size": 1.0},
    {"corners": 5, "mesh_size": 1.0},
])
def test_malformed_plate_regions_are_invalid_input(env, region):
    out = call("create_plates", regions=[region])
    assert out["error"]["code"] == "invalid_input"


# ------------------------------------------------------------------ error payloads
def test_internal_errors_carry_no_traceback(env, monkeypatch):
    def boom(self):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(staad_bridge.STAADBridge, "_counts", boom)
    out = call("get_model_status")
    assert out["error"]["code"] == "internal_error"
    assert "Traceback" not in str(out) and "staad_bridge.py" not in str(out)


# ------------------------------------------------------------------ names and titles
def test_group_names_follow_one_rule(env):
    assert call("set_group", name="wall north", entity_type="member", ids=[1, 2])["group"] == "_WALL_NORTH"
    out = call("set_group", name="wall north", entity_type="member", ids=[3])
    assert out["error"]["code"] == "invalid_input" and "already exists" in out["error"]["message"]
    out = call("get_groups", name="wall north")
    assert out["status"] == "ok" and out["group"] == "_WALL_NORTH" and out["count"] == 2


@pytest.mark.parametrize("title", ["DEAD 2\nPERFORM ANALYSIS", "A\tB", "A\rB"])
def test_titles_must_be_one_line(env, title):
    app, _, _ = env
    cases = dict(app.primary)
    out = call("define_load_case", title=title, load_type="dead")
    assert out["error"]["code"] == "invalid_input"
    out = call("define_combination", title=title, terms=[{"load_case": 1, "factor": 1.0}])
    assert out["error"]["code"] == "invalid_input"
    assert app.primary == cases


# ------------------------------------------------------------------ analysis in progress
def test_no_edit_while_the_analysis_runs(env, monkeypatch):
    app, _, _ = env
    cases = dict(app.primary)
    monkeypatch.setattr(fake_openstaad._Root, "IsAnalyzing", lambda self: 1)
    out = call("define_load_case", title="LATE", load_type="live")
    assert out["error"]["code"] == "analysis_running"
    out = call("set_analysis_type", analysis="pdelta")
    assert out["error"]["code"] == "analysis_running"
    assert app.primary == cases


# ------------------------------------------------------------------ busy is not retried in another form
def test_busy_array_call_is_not_repeated_per_entity(env, monkeypatch):
    attempts: list[str] = []
    original = FakeMarshal.call

    def busy(self, obj, method, *args):
        if method == "AddMemberUniformForce":
            attempts.append(type(args[0]).__name__)
            raise FakeComError(-2147418111)
        return original(self, obj, method, *args)

    monkeypatch.setattr(FakeMarshal, "call", busy)
    out = call("assign_point_or_member_load", target_type="member", object_ids=[1, 2, 3], load_case="1",
               values=[-5.0], direction="GY", load_type="uniform")
    assert out["error"]["code"] == "openstaad_call_failed" and "busy" in out["error"]["message"]
    assert attempts == ["list", "list"]           # the array call and its one retry; no per-member calls


# ------------------------------------------------------------------ input-file write
def test_failed_input_file_write_leaves_file_and_model_as_they_were(env, monkeypatch):
    _, _, path = env

    def no_space(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(staad_bridge.os, "replace", no_space)
    out = call("set_analysis_type", analysis="pdelta")
    monkeypatch.undo()
    assert out["status"] == "error" and "was not made" in out["error"]["message"]
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    assert "PERFORM ANALYSIS" in text and "PDELTA" not in text and "JOINT COORDINATES" in text
    assert not os.path.exists(path + ".mcp.tmp")
    assert call("get_model_status")["status"] == "ok"          # the model is open again


def test_input_file_edit_still_works(env):
    _, _, path = env
    out = call("set_analysis_type", analysis="pdelta", iterations=15)
    assert out["status"] == "ok" and out["changed"] is True
    with open(path, encoding="utf-8") as handle:
        assert "PDELTA 15 ANALYSIS" in handle.read()
    assert not os.path.exists(path + ".mcp.tmp")


# ------------------------------------------------------------------ H3: a repeated call adds nothing twice
REGION = {"corners": [[0, 0, 0], [2, 0, 0], [2, 0, 2], [0, 0, 2]], "divisions": [2, 2]}


def test_repeated_plate_region_creates_no_second_set(env):
    first = call("create_plates", regions=[REGION], thickness=0.2)
    assert first["status"] == "ok" and first["plate_count"] == 4 and first["plates_skipped"] == 0
    again = call("create_plates", regions=[REGION], thickness=0.2)
    assert again["status"] == "error" and again["error"]["code"] == "invalid_input"
    assert again["error"]["details"]["skipped_count"] == 4
    wider = {"corners": [[0, 0, 0], [3, 0, 0], [3, 0, 2], [0, 0, 2]], "divisions": [3, 2]}
    out = call("create_plates", regions=[wider], thickness=0.2)
    # the 3 x 2 mesh shares the nodes x = 0, 1, 2 with the first one: 4 plates exist, 2 are new
    assert out["status"] == "ok" and out["plate_count"] == 2 and out["plates_skipped"] == 4
    assert len(env[0].plates) == 6


def test_long_call_sends_progress_when_asked(env, monkeypatch):
    """H3: a client that sends a progressToken hears from the server while STAAD.Pro works."""
    import json

    from mcp.shared.memory import create_connected_server_and_client_session

    import server

    monkeypatch.setenv("STAAD_MCP_PROGRESS_EVERY", "1")
    _, bridge, _ = env
    real = bridge.get_model_status

    def slow(*args, **kwargs):
        time.sleep(2.6)
        return real(*args, **kwargs)

    monkeypatch.setattr(bridge, "get_model_status", slow)
    heard: list[tuple[float, str | None]] = []

    async def on_progress(progress, total, message):
        heard.append((progress, message))

    async def session():
        mcp = server.create_server()
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            out = await client.call_tool("staad", {"action": "get_model_status"},
                                         progress_callback=on_progress)
            assert not out.isError and json.loads(out.content[0].text)["status"] == "ok"
            quiet = await client.call_tool("staad", {"action": "help"})   # no token: no progress
            assert not quiet.isError

    asyncio.run(session())
    assert len(heard) >= 2 and heard[0][0] == 1 and "get_model_status" in heard[0][1]


# ------------------------------------------------------------------ M12, L2, L3, L10
@pytest.mark.parametrize("path", [r"\\host\share\model.std", "//host/share/model.std", r"\\?\C:\model.std"])
def test_network_and_device_paths_are_refused(env, path, monkeypatch):
    monkeypatch.delenv("STAAD_MCP_ALLOW_UNC", raising=False)
    for action, params in (("open_or_save_model", {"action": "open", "file_path": path}),
                           ("new_model", {"file_path": path})):
        out = call(action, **params)
        assert out["status"] == "error" and out["error"]["code"] == "invalid_input", out
        assert "network or device path" in out["error"]["message"]


def test_boolean_is_not_a_factor(env):
    out = call("define_combination", title="C", terms=[{"load_case": 1, "factor": True}])
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input"


def test_split_read_tool_is_read_only_and_server_has_instructions(monkeypatch):
    import server

    monkeypatch.setenv("STAAD_MCP_SPLIT", "1")
    mcp = server.create_server()
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools["staad_read"].annotations.readOnlyHint is True
    assert "snapshot_model" in tools["staad_edit"].description
    assert "- snapshot_model:" not in tools["staad_read"].description
    assert "staad(action, params)" in mcp._mcp_server.instructions
