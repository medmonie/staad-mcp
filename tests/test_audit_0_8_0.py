"""
Regression tests for the code audit of 0.8.0 (8 December 2026), run offline against the simulated OpenSTAAD.

Each test reproduces one confirmed finding of claude/staad-mcp-audit-0.8.0.md and fails on 0.8.0 as released;
those marked "still works" pass on both and guard what the fixes must not break.
"""

import asyncio
import os
import shutil
import time

import pytest

import actions
import staad_bridge
import std_file
import tools_impl
from fake_openstaad import FakeComError, FakeMarshal, FakeStaad
from staad_bridge import STAADBridge
from test_phase4 import FRAME

WIND = ["DEFINE WIND LOAD", "TYPE 1 WIND 1", "INT 0.8 1.0 HEIG 0 4"]
METRIC = "UNIT METER KN"


def call(_action, /, **params):
    return asyncio.run(actions.execute(_action, params))


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")
    monkeypatch.setenv("STAAD_MCP_VIEW_SETTLE", "0")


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


def text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# ------------------------------------------------------------------ H1: apply_std_commands writes its block only
@pytest.mark.parametrize("extra", [
    ["MEMBER PROPERTY AMERICAN", "1 TO 6 TABLE ST W8X10"],
    ["CONSTANTS", "E 1000 ALL"],
    ["SUPPORTS", "1 2 PINNED"],
    ["MEMBER RELEASE", "5 START MZ"],
    ["DELETE MEMBERS 5 6"],
    ["INACTIVE MEMBERS 5"],
    ["PDEL 10 ANAL"],                       # abbreviated words passed the old list of whole words
    ["LOADING 9 TITLE X", "SELFWEIGHT Y -5"],
    ["MEMB INCI", "7 1 2"],
    ["JOINT COOR", "9 1 1 1"],
    ["SOLID INCIDENCES", "1 1 2 3 4 5 6 7 8"],
    ["PARAMETER 1", "CODE AISC UNIFIED 2016", "CHECK CODE ALL"],
])
def test_a_definition_cannot_carry_another_part_of_the_file(extra):
    with pytest.raises(std_file.StdEditError):
        std_file.add_definition(FRAME, WIND + extra, METRIC)


@pytest.mark.parametrize("extra", [["CONSTANTS", "E 1 ALL"], ["MEMBER PROPERTY", "1 PRIS YD 1 ZD 1"],
                                   ["SUPPORTS", "1 PINNED"]])
def test_the_concrete_design_block_cannot_carry_another_part_of_the_file(extra):
    body = ["START CONCRETE DESIGN", "CODE ACI", "FYMAIN 414000 ALL"] + extra + ["END CONCRETE DESIGN"]
    with pytest.raises(std_file.StdEditError):
        std_file.set_concrete_design(FRAME, body, METRIC)


def test_apply_std_commands_refuses_properties_inside_a_definition(env):
    _, _, path = env
    out = call("apply_std_commands", operation="add_definition", units="kN_m",
               lines=WIND + ["MEMBER PROPERTY AMERICAN", "1 TO 6 TABLE ST W8X10"])
    assert out["status"] == "error" and out["error"]["code"] == "invalid_input", out
    assert "do not belong inside DEFINE WIND LOAD" in out["error"]["message"]
    assert "DEFINE WIND LOAD" not in text(path) and "MEMBER PROPERTY" not in text(path)


@pytest.mark.parametrize("body", [
    WIND + ["<! STAAD PRO GENERATED DATA DO NOT MODIFY !!!", "!> END GENERATED DATA BLOCK",
            "EXP 1 JOINT 1 TO 6"],
    ["DEFINE UBC LOAD", "ZONE 0.3 I 1 RWX 8.5 RWZ 8.5 STYP 4 NA 1 NV 1", "SELFWEIGHT 1", "JOINT WEIGHT",
     "5 6 WEIGHT 20", "MEMBER WEIGHT", "5 6 UNI 10", "ELEMENT WEIGHT", "1 PRESSURE 2", "FLOOR WEIGHT",
     "YRANGE 2 7 FLOAD 3"],
    ["DEFINE 1893 LOAD", "ZONE 0.16 RF 3 I 1 SS 1 ST 1 DM 0.05", "CHECK SOFT STORY", "SELFWEIGHT 1"],
    ["DEFINE REFERENCE LOADS", "LOAD R1 LOADTYPE Dead TITLE REF DEAD", "SELFWEIGHT Y -1", "MEMBER LOAD",
     "5 UNI GY -3", "JOINT LOAD", "5 FY -2", "END DEFINE REFERENCE LOADS"],
    ["DEFINE ENVELOPE", "1 TO 3 ENVELOPE 1 TYPE STRENGTH", "END DEFINE ENVELOPE"],
    ["DEFINE TIME HISTORY", "TYPE 1 ACCELERATION", "READ C:\\data\\quake.txt", "ARRIVAL TIME", "0",
     "DAMPING 0.05"],
])
def test_definitions_are_written_as_before(body):                      # still works
    new, info = std_file.add_definition(FRAME, body, METRIC)
    assert info["written"] == body and all(line in new for line in body)


def test_concrete_design_is_written_as_before():                       # still works
    body = ["START CONCRETE DESIGN", "CODE ACI 318-14", "FC 28000 ALL", "FYMAIN 414000 ALL", "TRACK 2 ALL",
            "DESIGN BEAM 5 6", "DESIGN COLUMN 1 TO 4", "CONCRETE TAKE OFF", "END CONCRETE DESIGN"]
    new, _ = std_file.set_concrete_design(FRAME, body, METRIC)
    assert new.index("START CONCRETE DESIGN") < new.index("FINISH")


def test_lines_cannot_name_a_network_path(monkeypatch):
    body = ["DEFINE TIME HISTORY", "TYPE 1 ACCELERATION", "READ \\\\host\\share\\quake.txt", "ARRIVAL TIME", "0"]
    with pytest.raises(std_file.StdEditError, match="network path"):
        std_file.add_definition(FRAME, body, METRIC)
    monkeypatch.setenv("STAAD_MCP_ALLOW_UNC", "1")
    std_file.add_definition(FRAME, body, METRIC)


# ------------------------------------------------------------------ H2: results STAAD.Pro still holds are watched
def test_an_edit_of_a_model_with_stale_results_watches_for_the_reload(env, monkeypatch):
    app, _, _ = env
    assert call("set_analysis_type", analysis="pdelta", iterations=20)["status"] == "ok"
    app.results_available = True                 # STAAD.Pro still holds the results of the old input
    assert call("get_model_status")["results_available"] is False      # ...which this server calls stale
    watched: list[int] = []
    settle = STAADBridge._settle_after_reload
    monkeypatch.setattr(STAADBridge, "_settle_after_reload",
                        lambda self: (watched.append(1), settle(self))[1])
    out = call("define_load_case", title="NEW", load_type="live")       # no allow_unlock needed: they are stale
    assert out["status"] == "ok", out
    assert watched, "the first edit starts STAAD.Pro's reload; nothing waited for it"


# ------------------------------------------------------------------ M1: units are never left changed
def test_units_are_refused_when_the_file_sets_none_to_restore(env):
    _, _, path = env
    bare = FRAME.replace("UNIT METER KN\n", "")
    with pytest.raises(std_file.StdEditError, match="sets no UNIT"):
        std_file.add_definition(bare, WIND, "UNIT FEET KIP")
    with pytest.raises(std_file.StdEditError, match="sets no UNIT"):
        std_file.add_to_load_case(bare, 1, ["WIND LOAD X 1 TYPE 1"], "UNIT FEET KIP")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(bare)
    out = call("apply_std_commands", operation="add_definition", lines=WIND, units="kip_ft")
    assert out["error"]["code"] == "invalid_input" and "UNIT FEET KIP" not in text(path)


# ------------------------------------------------------------------ M2: a failed restore is not called a restore
def test_a_failed_restore_is_reported_as_one(env, monkeypatch):
    app, _, path = env
    reopen = type(app.root).OpenSTAADFile
    opened: list[str] = []

    def reload_changes_the_model(self, target):
        opened.append(target)
        reopen(self, target)
        if len(opened) == 1:
            app.nodes[99] = (9.0, 9.0, 9.0)       # the entity count changes: the edit must be undone

    monkeypatch.setattr(type(app.root), "OpenSTAADFile", reload_changes_the_model)
    copy = shutil.copyfile

    def locked(src, dst, *args, **kwargs):
        if str(src).endswith(".mcp.bak"):
            raise PermissionError(13, "the file is in use")
        return copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", locked)
    out = call("set_analysis_type", analysis="pdelta", iterations=20)
    assert out["status"] == "error", out
    assert "PDELTA 20" in text(path)              # the file still holds the edit ...
    message = out["error"]["message"]
    assert "NOT be restored" in message and "was restored" not in message      # ... and the answer says so
    assert out["error"]["details"]["restored"] is False
    assert out["error"]["details"]["backup"].endswith(".mcp.bak")


def test_a_restore_that_works_is_still_reported_as_undone(env, monkeypatch):
    app, _, path = env
    reopen = type(app.root).OpenSTAADFile
    opened: list[str] = []

    def reload_changes_the_model(self, target):
        opened.append(target)
        reopen(self, target)
        if len(opened) == 1:
            app.nodes[99] = (9.0, 9.0, 9.0)

    monkeypatch.setattr(type(app.root), "OpenSTAADFile", reload_changes_the_model)
    out = call("set_analysis_type", analysis="pdelta", iterations=20)
    assert "was undone" in out["error"]["message"] and out["error"]["details"]["restored"] is True
    assert "PDELTA 20" not in text(path) and not os.path.exists(path + ".mcp.tmp")


# ------------------------------------------------------------------ M3: busy is not answered with another form
def test_a_busy_repeat_load_is_not_tried_in_another_form(env, monkeypatch):
    app, _, _ = env
    forms: list[str] = []
    original = FakeMarshal.call

    def busy(self, obj, method, *args):
        if method == "AddRepeatLoad":
            forms.append(type(args[0]).__name__)
            raise FakeComError(-2147418111)
        return original(self, obj, method, *args)

    monkeypatch.setattr(FakeMarshal, "call", busy)
    out = call("define_repeat_load", title="RL", terms=[{"load_case": "1", "factor": 1.4}])
    assert out["status"] == "error" and "busy" in out["error"]["message"], out
    assert set(forms) == {"list"}                 # the by-value form and its retry; never by reference
    assert out["error"]["details"]["load_case"] in app.primary


def test_no_load_case_is_created_when_repeat_load_is_missing(env):
    app, _, _ = env
    app.disabled_methods.add("AddRepeatLoad")
    cases = dict(app.primary)
    out = call("define_repeat_load", title="RL", terms=[{"load_case": "1", "factor": 1.4}])
    assert out["error"]["code"] == "not_supported_by_this_staad_version"
    assert app.primary == cases


# ------------------------------------------------------------------ M4: nothing changes while an analysis runs
def test_job_information_and_saving_wait_for_the_analysis(env, monkeypatch, tmp_path):
    app, _, path = env
    job, saved = list(app.job_info), text(path)
    monkeypatch.setattr(type(app.root), "IsAnalyzing", lambda self: 1)
    out = call("set_job_info", fields={"engineer": "X"})
    assert out["error"]["code"] == "analysis_running" and app.job_info == job
    out = call("open_or_save_model", action="save")
    assert out["error"]["code"] == "analysis_running" and text(path) == saved
    other = str(tmp_path / "other.std")
    shutil.copyfile(path, other)
    out = call("open_or_save_model", action="open", file_path=other, if_model_open="switch_without_saving")
    assert out["error"]["code"] == "analysis_running" and app.model_path == os.path.abspath(path)
    out = call("run_design")
    assert out["error"]["code"] == "analysis_running" and text(path) == saved


# ------------------------------------------------------------------ M5: the API route leaves an analysis command
def test_a_failed_api_route_falls_back_to_the_input_file(env, monkeypatch):
    _, _, path = env
    original = FakeMarshal.call

    def refuse(self, obj, method, *args):
        if method == "PerformPDeltaAnalysisEx":
            raise FakeComError(-2147352567)
        return original(self, obj, method, *args)

    monkeypatch.setattr(FakeMarshal, "call", refuse)
    out = call("set_analysis_type", analysis="pdelta", iterations=20, route="api")
    assert out["status"] == "ok" and out["route"] == "input_file", out
    assert any("API route was not used" in w for w in out["warnings"])
    assert std_file.describe(text(path))["analysis_commands"] == ["PDELTA 20 ANALYSIS SMALLDELTA"]


# ------------------------------------------------------------------ M6: the report
def test_the_report_asks_for_the_design_in_its_own_units(env, monkeypatch):
    asked: dict = {}

    async def design(**kwargs):
        asked.update(kwargs)
        return {"status": "ok", "rows": [{"member": 5, "ratio": 0.8, "FX": 1.0}], "units": kwargs["units"],
                "truncated": True, "returned_rows": 1, "total_rows": 7}

    monkeypatch.setattr(tools_impl, "get_steel_design_results", design)
    out = call("export_report", title="R", include_design=True, units="kip_ft")
    assert out["status"] == "ok", out
    assert asked["units"] == "kip_ft" and asked["export_csv"] == "never"
    page = text(out["report_file"])
    assert "Units: kip_ft" in page and "1 highest ratios of 7 members" in page


@pytest.mark.parametrize("bad", [
    {"tables": [{"result_type": "node_displacements", "filters": "abc"}]},          # 0.8.0: TypeError
    {"tables": [{"result_type": "node_displacements", "max_rows": "many"}]},        # 0.8.0: ValueError
    {"tables": [{"result_type": "node_displacements", "max_rows": 100000}]},        # 0.8.0: no row limit
])
def test_bad_table_entries_are_listed_not_raised(env, bad):
    app, _, _ = env
    app.results_available = True
    out = call("export_report", title="R", **bad)
    assert out["status"] == "ok" and len(out["not_included"]) == 1, out
    assert "max_rows (1 to 500)" in out["not_included"][0]
    assert "Not included" in text(out["report_file"])


@pytest.mark.parametrize("bad", [
    {"views": [{"view": "isometric", "show": "loads"}]},
    {"views": [{"view": "isometric", "scale_factor": "big"}]},
    {"summaries": ["no_such_summary"]},
])
def test_other_bad_report_entries_are_listed_as_before(env, bad):      # still works
    app, _, _ = env
    app.results_available = True
    out = call("export_report", title="R", **bad)
    assert out["status"] == "ok" and len(out["not_included"]) == 1, out


# ------------------------------------------------------------------ M7: a queued call does not wait for ever
@pytest.fixture
def own_lock(monkeypatch):
    """The server has one event loop; each test here runs its own, so each gets its own lock."""
    monkeypatch.setattr(actions, "_lock", asyncio.Lock())


def test_a_queued_call_answers_busy_once_the_running_one_overruns(env, own_lock, monkeypatch):
    monkeypatch.setattr(actions, "busy_limit", lambda action: 0.6)

    async def scenario():
        await actions._lock.acquire()                     # an action that has just started and then hangs
        actions._running = actions._Running("create_plates", time.monotonic())
        started = time.monotonic()
        try:
            out = await asyncio.wait_for(actions.execute("get_model_status", {}), timeout=5)
            return out, time.monotonic() - started
        finally:
            actions._running = None
            actions._lock.release()

    out, waited = asyncio.run(scenario())                # 0.8.0: asyncio.TimeoutError, the call never answers
    assert out["status"] == "error" and out["error"]["code"] == "busy" and 0.5 <= waited < 3
    assert "create_plates" in out["error"]["message"]


def test_a_queued_call_still_runs_when_the_running_one_finishes_in_time(env, own_lock, monkeypatch):   # still works
    monkeypatch.setattr(actions, "busy_limit", lambda action: 30.0)

    async def scenario():
        await actions._lock.acquire()
        actions._running = actions._Running("create_plates", time.monotonic())

        async def finish():
            await asyncio.sleep(0.3)
            actions._running = None
            actions._lock.release()

        done = asyncio.create_task(finish())
        out = await actions.execute("get_model_status", {})
        await done
        return out

    out = asyncio.run(scenario())
    assert out["status"] == "ok" and not actions._lock.locked() and actions._running is None


# ------------------------------------------------------------------ low
def test_a_load_case_keeps_its_support_displacement_and_notional_loads():
    case = "LOAD 3 LOADTYPE Wind  TITLE WIND X\nJOINT LOAD\n5 FX 10\n"
    model = FRAME.replace(case, case + "SUPPORT DISPLACEMENT LOAD\n1 FY -0.01\nNOTIONAL LOAD\n1 X 0.002\n")
    names = [row["block"] for row in std_file.outline(model)]
    assert "SUPPORT" not in names and "NOTIONAL" not in names          # 0.8.0 listed both as blocks
    _, lines = std_file.block_lines(model, "LOAD 3")
    assert lines[-1] == "1 X 0.002" and len(lines) == 7                # 0.8.0: 3 lines, the items cut off
    new, _ = std_file.add_to_load_case(model, 3, ["WIND LOAD X 1 TYPE 1"], None)
    out = new.splitlines()
    assert out[out.index("1 X 0.002") + 1] == "WIND LOAD X 1 TYPE 1"   # at the end of the case


def test_a_direct_analysis_option_that_is_not_a_number_is_invalid_input(env):
    out = call("set_analysis_type", analysis="direct", direct_definition={"flex": {"value": 1}},
               direct_options={"tau_tolerance": "abc"})
    assert out["error"]["code"] == "invalid_input", out


def test_a_mistyped_number_in_the_environment_does_not_stop_the_server(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_MAX_BATCH", "5,000")
    monkeypatch.setenv("STAAD_MCP_SCAN_LIMIT", "")
    bridge = STAADBridge(lambda: FakeMarshal(FakeStaad("")))          # 0.8.0: ValueError on every call
    assert bridge.max_batch_items == 5000 and bridge.scan_limit == 20000
    bridge.close()


def test_every_summarised_result_type_is_reported_as_one(env):
    assert set(tools_impl._SUMMARISERS) == set(staad_bridge.SUMMARY_RESULT_TYPES)
    listed = call("list_available_results")["result_types"]
    with_summary = {r["result_type"] for r in listed if r["summary_tool"]}
    assert with_summary == set(staad_bridge.SUMMARY_RESULT_TYPES) & {r["result_type"] for r in listed}
    assert "static_check" in with_summary and "member_deflections" in with_summary
