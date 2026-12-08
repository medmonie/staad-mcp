"""
Offline tests: the full server + bridge stack against the in-memory OpenSTAAD
stand-in (fake_openstaad.py).  Run with ``pytest`` from the project folder; no
Windows, STAAD.Pro or comtypes required.

These tests prove the tool logic, unit conversion, guardrails, truncation and
error handling.  They do not exercise the real COM marshalling - use
``live_smoke_test.py`` against STAAD.Pro for that.
"""

import asyncio
import math
import threading

import pytest

import tools_impl as server
from fake_openstaad import FakeMarshal, FakeStaad, write_std
from staad_bridge import (
    UNIT_PRESETS,
    STAADBridge,
    ValidationError,
    parse_id_list,
    unit_factor,
)

IN_PER_M = 1 / 0.0254
KN_PER_KIP = 4.4482216152605


def run(tool, **kwargs):
    """Call an async MCP tool function and return its response dictionary."""
    return asyncio.run(tool(**kwargs))


@pytest.fixture(autouse=True)
def short_analysis_grace(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")


@pytest.fixture
def env(tmp_path):
    path = write_std(str(tmp_path / "frame.std"))
    app = FakeStaad(path)
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    yield app, bridge
    bridge.close()
    server.set_bridge(None)


# ----------------------------------------------------------------- pure helpers
def test_parse_id_list_forms():
    assert parse_id_list("1,2,5-8") == [1, 2, 5, 6, 7, 8]
    assert parse_id_list("1 TO 4") == [1, 2, 3, 4]
    assert parse_id_list("5 TO 20 BY 5") == [5, 10, 15, 20]
    assert parse_id_list([3, "7-9", 3]) == [3, 7, 8, 9]
    with pytest.raises(ValidationError):
        parse_id_list("1,x")


def test_unit_factors():
    kn_m, kn_mm, kip_in = UNIT_PRESETS["kN_m"], UNIT_PRESETS["kN_mm"], UNIT_PRESETS["kip_in"]
    assert unit_factor("length", kn_mm, kn_m) == pytest.approx(0.001)
    assert unit_factor("force", kip_in, kn_m) == pytest.approx(KN_PER_KIP)
    assert unit_factor("moment", kip_in, kn_m) == pytest.approx(KN_PER_KIP * 0.0254)
    assert unit_factor("force_per_length", UNIT_PRESETS["kip_ft"], kn_m) == pytest.approx(
        KN_PER_KIP / 0.3048)
    assert unit_factor("force", UNIT_PRESETS["MT_m"], kn_m) == pytest.approx(9.80665)


# ----------------------------------------------------------------- status/errors
def test_status_reports_model(env):
    app, _ = env
    out = run(server.get_model_status)
    assert out["status"] == "ok"
    assert out["staad_version"] == "23.0.1.25"
    assert out["model_file"] == app.model_path
    assert out["input_units"] == {"length": "m", "force": "kN", "preset": "kN_m",
                                  "recognised": True}
    assert out["base_unit_system"]["name"] == "Metric"
    assert out["results_available"] is True
    assert out["analysis_status"]["code"] == 2
    assert out["counts"] == {"nodes": 6, "members": 6, "plates": 0, "solids": 0,
                             "primary_load_cases": 3, "load_combinations": 1, "supports": 2}


def test_actionable_errors_when_staad_missing(env):
    app, _ = env
    app.running = False
    out = run(server.get_model_status)
    assert out["status"] == "error" and out["error"]["code"] == "staad_not_running"
    assert "open_or_save_model" in out["error"]["hint"]

    app.running, app.model_path = True, ""
    out = run(server.get_model_status)
    assert out["error"]["code"] == "no_model_open"

    app.registered, app.running = False, True
    app.model_path = "x"
    # a fresh bridge has no cached session, so it must look the COM class up again
    server.set_bridge(STAADBridge(lambda: FakeMarshal(app)))
    out = run(server.get_model_status)
    assert out["error"]["code"] == "openstaad_not_registered"
    server.get_bridge().close()


def test_reattaches_after_staad_restart(env):
    app, _ = env
    assert run(server.get_model_status)["status"] == "ok"
    app.running = False
    assert run(server.get_model_status)["error"]["code"] == "staad_not_running"
    app.running = True
    assert run(server.get_model_status)["status"] == "ok"


def test_all_com_calls_run_on_one_initialised_thread(env):
    app, bridge = env
    threads = set()
    original = FakeMarshal.call

    def spy(self, obj, method, *args):
        threads.add(threading.current_thread().name)
        return original(self, obj, method, *args)

    FakeMarshal.call = spy
    try:
        run(server.get_model_status)
        run(server.list_definitions)
        marshal = bridge._worker.marshal
        assert marshal.initialised == 1          # CoInitialize once, on the worker
    finally:
        FakeMarshal.call = original
    assert threads == {"staad-com"}
    bridge.close()
    assert marshal.initialised == 0              # balanced CoUninitialize at shutdown


def test_generic_openstaad_call(env):
    _, bridge = env
    assert bridge.call_openstaad("Geometry", "GetNodeCount") == 6
    assert bridge.call_openstaad("Root", "GetBaseUnit") == 2
    with pytest.raises(ValidationError):
        bridge.call_openstaad("Nonsense", "GetNodeCount")


def test_model_briefly_unreported_after_edit(env):
    app, _ = env
    assert run(server.get_model_status)["status"] == "ok"
    app.blank_path_reads = 3                     # as STAAD.Pro 2025 does after an edit
    out = run(server.get_model_status)
    assert out["status"] == "ok" and out["model_file"] == app.model_path

    app.results_available = False                # the reload also resets the input units;
    run(server.set_units, unit_preset="kN_mm")   # a set_units choice is re-applied
    app.blank_path_reads = 2
    out = run(server.get_model_status)
    assert out["input_units"]["preset"] == "kN_mm"


# ------------------------------------------------------------------------- units
def test_set_units_guard_and_confirmation(env):
    app, _ = env
    out = run(server.set_units, unit_preset="kN_mm")
    assert out["status"] == "confirmation_required" and out["nothing_was_changed"]
    assert (app.length_code, app.force_code) == (4, 5)

    out = run(server.set_units, unit_preset="kN_mm", confirm_invalidate_results=True)
    assert out["status"] == "ok" and out["changed"] is True
    assert out["input_units"]["preset"] == "kN_mm"
    assert (app.length_code, app.force_code) == (5, 5)

    out = run(server.set_units, unit_preset="kN_mm")     # no change -> no confirmation needed
    assert out["status"] == "ok" and out["changed"] is False


def test_metric_ton_preset_round_trip(env):
    app, _ = env
    app.results_available = False
    out = run(server.set_units, unit_preset="MT_m")
    assert out["input_units"] == {"length": "m", "force": "MT", "preset": "MT_m",
                                  "recognised": True}


# ------------------------------------------------------------------- definitions
def test_list_definitions(env):
    out = run(server.list_definitions)
    assert out["status"] == "ok"
    assert [m["name"] for m in out["materials"]["items"]] == ["STEEL", "CONCRETE", "ALUMINUM"]
    assert out["section_properties"]["items"][0] == {
        "ref": 1, "name": "IPE300", "table_code": 7, "table": "european", "members_assigned": 2}
    assert out["primary_load_cases"]["items"][2] == {"number": 3, "title": "WIND X",
                                                     "load_type": "wind"}
    assert out["member_attributes"] == {"scanned": True, "count": 0, "items": [],
                                        "truncated": False}
    combo = out["load_combinations"]["items"][0]
    assert combo["terms"] == [{"load_case": 1, "factor": 1.4}, {"load_case": 2, "factor": 1.6}]
    assert out["supports"]["groups"] == [{
        "type": "fixed", "restrained_FX_FY_FZ_MX_MY_MZ": [1, 1, 1, 1, 1, 1],
        "node_count": 2, "nodes": [1, 2]}]

    out = run(server.list_definitions, max_items=2)
    assert out["materials"]["truncated"] is True and len(out["materials"]["items"]) == 2


# --------------------------------------------------------------------- geometry
def test_create_beam_requires_confirmation_when_results_exist(env):
    app, _ = env
    out = run(server.create_beam_element, start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
              section_name="IPE300")
    assert out["status"] == "confirmation_required"
    assert len(app.nodes) == 6 and len(app.beams) == 6 and app.results_available


def test_create_beam_converts_units_reuses_nodes_and_restores_units(env):
    app, _ = env
    app.length_code, app.force_code = 1, 0       # the user's working units: kip-ft
    out = run(server.create_beam_element, start_xyz=[0, 6000, 0], end_xyz=[3000, 9000, 0],
              section_name="ipe 300", material_name="steel", units="kN_mm",
              confirm_invalidate_results=True)
    assert out["status"] == "ok", out
    assert out["member_id"] == 7
    assert out["start_node"] == {"id": 5, "created": False}      # existing node reused
    assert out["end_node"] == {"id": 7, "created": True}
    assert app.nodes[7] == pytest.approx((3.0, 9.0, 0.0))        # stored in base metres
    assert app.beams[7] == (5, 7)
    assert out["length"] == pytest.approx(math.hypot(3000, 3000))
    assert out["section"]["property_ref"] == 1 and out["section"]["verified"] is True
    assert out["material"] == {"name": "STEEL", "verified": True}
    assert out["results_invalidated"] is True and out["model_saved"] is False
    assert (app.length_code, app.force_code) == (1, 0)           # working units restored
    assert out["warnings"] == []
    assert app.silent is False                   # silent mode switched back off


def test_create_beam_in_english_base_model(tmp_path):
    app = FakeStaad(write_std(str(tmp_path / "eng.std")), base_unit=1)
    app.nodes = {k: tuple(c * IN_PER_M for c in v) for k, v in app.nodes.items()}
    app.results_available = False
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    try:
        out = run(server.create_beam_element, start_xyz=[6, 6, 0], end_xyz=[6, 9, 0],
                  section_name="HE200B", units="kN_m")
        assert out["status"] == "ok", out
        assert out["start_node"] == {"id": 6, "created": False}
        assert app.nodes[7] == pytest.approx((6 * IN_PER_M, 9 * IN_PER_M, 0.0))
        assert out["length"] == pytest.approx(3.0)
    finally:
        bridge.close()
        server.set_bridge(None)


def test_create_beam_section_sources(env):
    app, _ = env
    app.results_available = False
    out = run(server.create_beam_element, start_xyz=[0, 6, 0], end_xyz=[0, 9, 0],
              section_name="European:IPE400")
    assert out["section"]["source"] == "created_from_table" and app.sections[3] == "IPE400"

    out = run(server.create_beam_element, start_xyz=[6, 6, 0], end_xyz=[6, 9, 0],
              section_name="RECT 500x300", material_name="CONCRETE", units="kN_mm")
    assert out["section"]["source"] == "created_prismatic_rectangle"
    assert app.sections[out["section"]["property_ref"]] == "Rect 0.500x0.300"

    out = run(server.create_beam_element, start_xyz=[0, 9, 0], end_xyz=[6, 9, 0],
              section_name="W12X26", section_table="American")
    assert out["status"] == "ok" and out["start_node"]["created"] is False

    count = len(app.sections)                    # a table section already in the model is reused
    out = run(server.create_beam_element, start_xyz=[0, 0, 0], end_xyz=[6, 3, 0],
              section_name="European:IPE300")
    assert out["section"]["source"] == "existing_model_property"
    assert out["section"]["property_ref"] == 1 and len(app.sections) == count


def test_create_beam_validation_leaves_model_untouched(env):
    app, _ = env
    app.results_available = False
    before = (dict(app.nodes), dict(app.beams), dict(app.sections))

    out = run(server.create_beam_element, start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
              section_name="NOT_A_SECTION")
    assert out["error"]["code"] == "invalid_input"
    assert out["error"]["details"]["sections_in_model"] == ["IPE300", "HE200B"]

    out = run(server.create_beam_element, start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
              section_name="European:IPE999")
    assert "not found in the European steel table" in out["error"]["message"]

    out = run(server.create_beam_element, start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
              section_name="IPE300", material_name="TITANIUM")
    assert out["error"]["details"]["materials_in_model"] == ["STEEL", "CONCRETE", "ALUMINUM"]

    out = run(server.create_beam_element, start_xyz=[0, 3, 0], end_xyz=[6, 3, 0],
              section_name="IPE300")
    assert "Member 5 already connects nodes 3 and 4" in out["error"]["message"]

    out = run(server.create_beam_element, start_xyz=[1, 1, 1], end_xyz=[1, 1, 1.0000001],
              section_name="IPE300")
    assert "coincide" in out["error"]["message"]

    assert (app.nodes, app.beams, app.sections) == before
    assert (app.length_code, app.force_code) == (4, 5)


# ------------------------------------------------------------------------ loads
def test_nodal_load_units_and_verification(env):
    app, _ = env
    app.results_available = False
    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5, "6"],
              load_case="LIVE", values=[-10], direction="GY", units="kip_ft")
    assert out["status"] == "ok", out
    assert out["load_case"] == {"number": 2, "title": "LIVE", "created": False}
    assert out["verification"] == "no error return code; load count increased on every entity"
    stored = [load for load in app.loads if load["kind"] == "nodal"]
    assert [load["entity"] for load in stored] == [5, 6]
    assert stored[0]["case"] == 2
    assert stored[0]["vector"] == pytest.approx([0, -10 * KN_PER_KIP, 0, 0, 0, 0])

    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5],
              load_case="1", values=[1, 2, 3, 4, 5, 6], units="kN_mm")
    assert out["status"] == "ok"
    assert app.loads[-1]["vector"] == pytest.approx([1, 2, 3, 0.004, 0.005, 0.006])


def test_member_loads(env):
    app, _ = env
    app.results_available = False
    out = run(server.assign_point_or_member_load, target_type="member", object_ids=["5-6"],
              load_case="DEAD", values=[-5], direction="GY", load_type="uniform")
    assert out["status"] == "ok", out
    assert out["object_ids"] == [5, 6] and out["applied"]["extent"] == "full length"
    udl = [load for load in app.loads if load["kind"] == "udl"]
    assert len(udl) == 2 and udl[0]["direction"] == 5 and udl[0]["w"] == pytest.approx(-5)
    assert "load count increased" in out["verification"]     # return value 0 settled by count

    out = run(server.assign_point_or_member_load, target_type="member", object_ids=[5],
              load_case="2", values=[20, 1500], direction="Y", load_type="concentrated",
              units="kN_mm")
    conc = app.loads[-1]
    assert conc["direction"] == 2 and conc["p"] == pytest.approx(20)
    assert conc["d"] == pytest.approx([1.5, 0.0])

    out = run(server.assign_point_or_member_load, target_type="member", object_ids=[5, 3],
              load_case="2", values=[-2, -8], direction="GY", load_type="distributed")
    traps = [load for load in app.loads if load["kind"] == "trap"]
    assert [(t["entity"], t["d"]) for t in traps] == [(5, [0.0, 6.0]), (3, [0.0, 3.0])]


def test_load_validation_and_case_creation(env):
    app, _ = env
    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5],
              load_case="1", values=[-1])
    assert out["status"] == "confirmation_required" and app.loads == []

    app.results_available = False
    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5, 99],
              load_case="1", values=[-1])
    assert out["error"]["details"]["missing"] == [99]

    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5],
              load_case="101", values=[-1])
    assert "primary load cases" in out["error"]["message"]

    out = run(server.assign_point_or_member_load, target_type="member", object_ids=[5],
              load_case="1", values=[-1], load_type="concentrated")
    assert "[P, d1]" in out["error"]["message"]

    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5],
              load_case="CRANE", values=[-1])
    assert out["error"]["code"] == "invalid_input" and len(app.primary) == 3

    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5],
              load_case="CRANE", values=[-1], create_load_case_if_missing=True)
    assert out["load_case"] == {"number": 4, "title": "CRANE", "created": True}
    assert (app.length_code, app.force_code) == (4, 5)


# --------------------------------------------------------------------- analysis
def test_run_analysis_flow(env):
    app, _ = env
    out = run(server.run_analysis)
    assert out["status"] == "confirmation_required"

    out = run(server.run_analysis, confirm_overwrite_results=True)
    assert out["status"] == "ok" and out["outcome"] == "completed"
    assert out["results_available"] is True and out["previous_results_replaced"] is True
    assert out["saved_before_run"]["file_written"] is True
    assert out["runtime_seconds"] >= 0 and app.silent is False


def test_run_analysis_without_analysis_command(tmp_path):
    app = FakeStaad(write_std(str(tmp_path / "bare.std"), with_analysis_command=False))
    app.results_available, app.analysis_status = False, 5
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    try:
        out = run(server.run_analysis)
        assert out["outcome"] == "failed" and out["results_available"] is False
        assert any("No PERFORM ANALYSIS command" in note for note in out["notes"])

        out = run(server.run_analysis, add_perform_analysis_if_missing=True)
        assert out["outcome"] == "completed" and out["perform_analysis_command_present"]
    finally:
        bridge.close()
        server.set_bridge(None)


# ---------------------------------------------------------------------- results
def test_results_table_truncation_and_summary(env):
    out = run(server.query_results_table, result_type="node_displacements", max_rows=5)
    assert out["status"] == "ok", out
    assert out["rows_in_scope"] == out["total_rows"] == 24       # 6 nodes x 4 cases
    assert out["returned_rows"] == 5 and out["truncated"] is True
    assert out["units"]["length"] == "m" and out["column_units"]["RX"] == "rad"
    assert out["summary"]["DX"]["governs"] == "max"
    peak = out["summary"]["DX"]["max"]                            # combo 101 = 1.4*1 + 1.6*2
    assert peak["value"] == pytest.approx(0.001 * 6 * 4.6)
    assert peak["load_case"] == 101 and peak["load_case_title"] == "1.4D+1.6L"
    assert peak["node"] in (5, 6)
    assert "Showing 5 of 24 rows" in out["notes"][-1]


def test_results_filters_units_and_sorting(env):
    out = run(server.query_results_table, result_type="displacements",
              load_cases_or_combos=["DEAD", "3"],
              filters={"node": "5-6", "units": "kN_mm", "sort_by": "DX"})
    assert out["total_rows"] == 4 and out["truncated"] is False
    assert out["units"]["preset"] == "kN_mm"
    assert [row["load_case"] for row in out["rows"]] == [3, 3, 1, 1]
    assert out["rows"][0]["DX"] == pytest.approx(18.0)            # 0.001 m * 6 * 3 -> mm
    assert out["sorted_by"] == {"column": "DX", "order": "abs_desc"}

    out = run(server.query_results_table, result_type="node_displacements",
              load_cases_or_combos=["1", "2", "3"], filters={"load_case": "2", "node": "5"})
    assert [(r["node"], r["load_case"]) for r in out["rows"]] == [(5, 2)]

    out = run(server.query_results_table, result_type="support_reactions",
              filters={"component": "FY", "min_abs": "300"})
    assert {r["load_case"] for r in out["rows"]} == {3, 101}
    assert out["rows"][0]["FY"] == pytest.approx(470.0)


def test_member_end_forces(env):
    out = run(server.query_results_table, result_type="beam_end_forces",
              load_cases_or_combos=["1"], filters={"member": "5", "end": "start"})
    assert out["rows"] == [{"member": 5, "end": "start", "node": 3, "load_case": 1, "FX": 50.0,
                            "FY": 2.0, "FZ": 0.0, "MX": 0.0, "MY": 0.0, "MZ": 37.5}]
    out = run(server.query_results_table, result_type="member_end_forces",
              load_cases_or_combos=["1"], filters={"member": "5", "frame": "global"})
    assert out["returned_rows"] == 2 and out["rows"][0]["MZ"] == pytest.approx(75.0)


def test_results_errors(env):
    app, bridge = env
    out = run(server.query_results_table, result_type="solid_stresses")
    assert out["error"]["code"] == "invalid_input"
    assert "node_displacements" in out["error"]["details"]["supported_result_types"]

    out = run(server.query_results_table, result_type="support_reactions",
              filters={"member": "5"})
    assert "not supported for this result type" in out["error"]["message"]

    out = run(server.query_results_table, result_type="support_reactions", filters={"node": "5"})
    assert out["error"]["details"]["missing"] == [5]              # node 5 is not a support

    bridge.max_com_queries = 5
    out = run(server.query_results_table, result_type="node_displacements")
    assert out["error"]["code"] == "scope_too_large"
    bridge.max_com_queries = 20000

    app.results_available = False
    out = run(server.query_results_table, result_type="node_displacements")
    assert out["error"]["code"] == "results_not_available"
    assert "run_analysis" in out["error"]["hint"]


# -------------------------------------------------------------------- summaries
def test_summary_support_reactions(env):
    out = run(server.get_analysis_summary, result_type="support_reactions")
    summary = out["summary"]
    assert summary["governing_load_case_by_total_reaction"]["load_case"] == 101
    assert summary["peak_reactions"]["FY"]["value"] == pytest.approx(470.0)
    assert summary["peak_reactions"]["FY"]["node"] == 1
    assert summary["totals_per_load_case"][0]["sum_FY"] == pytest.approx(920.0)
    assert summary["scope"] == {"supports": 2, "load_cases": 4, "rows_scanned": 8}


def test_summary_displacements_in_requested_units(env):
    out = run(server.get_analysis_summary, result_type="node_displacements",
              load_cases=["WIND X"], units="kip_in")
    assert out["units"]["length"] == "in"
    governing = out["summary"]["governing"]
    assert governing["load_case"] == 3 and governing["load_case_title"] == "WIND X"
    dx, dy = 0.001 * 6 * 3 * IN_PER_M, -0.0002 * 3 * IN_PER_M
    assert governing["value"] == pytest.approx(math.hypot(dx, dy), rel=1e-5)


def test_summary_modal(env):
    out = run(server.get_analysis_summary, result_type="modal_frequencies")
    summary = out["summary"]
    assert summary["modes_extracted"] == 3
    assert summary["fundamental_mode"] == {"mode": 1, "frequency_hz": 1.25, "period_s": 0.8}
    assert summary["dominant_mode_per_direction"]["X"]["mode"] == 1
    assert summary["dominant_mode_per_direction"]["Z"]["mode"] == 2
    assert summary["cumulative_mass_participation_pct"] == {"X": 92.5, "Y": 0.0, "Z": 73.0}
    assert summary["modes_needed_for_90_pct"] == {"X": 3, "Y": None, "Z": None}


def test_summary_story_drift(env):
    out = run(server.get_analysis_summary, result_type="story_drifts")
    assert out["status"] == "ok", out
    assert out["derived_by_server"] is True
    governing = out["summary"]["governing_drift"]["X"]
    assert governing["drift_ratio"] == pytest.approx(0.0046)      # 0.001 * 4.6
    assert governing["as_fraction"] == "1/217" and governing["load_case"] == 101
    assert governing["storey_height"] == pytest.approx(3.0)
    assert [lvl["elevation"] for lvl in out["summary"]["envelope_per_level"]] == [3.0, 6.0]
    assert any("not STAAD.Pro's PRINT STORY DRIFT" in note for note in out["notes"])

    table = run(server.query_results_table, result_type="story_drifts",
                load_cases_or_combos=["1"], filters={"levels": "0,6"})
    assert table["total_rows"] == 1
    assert table["rows"][0]["storey_height"] == pytest.approx(6.0)
    assert table["rows"][0]["drift_ratio_X"] == pytest.approx(0.001)


# ----------------------------------------------------------------- capabilities
def test_list_available_outputs(env):
    app, _ = env
    out = run(server.list_available_outputs)
    assert {r["result_type"]: r["ready"] for r in out["result_types"]} == {
        "node_displacements": True, "support_reactions": True, "member_end_forces": True,
        "modal_frequencies": True, "story_drifts": True, "member_forces_along_length": True,
        "member_force_envelope": True, "member_deflections": True, "plate_forces": True,
        "plate_stresses": True, "mode_shapes": True, "load_listing": True,
        "static_check": True, "member_displacements": True, "plate_corner_forces": True,
        "plate_line_resultants": True}
    assert {"section": "nodes", "openstaad_group": "Geometry", "count": 6} in out["model_sections"]
    assert out["openstaad_groups"]["Output"] is True

    out = run(server.list_available_outputs, search_term="drift")
    assert [r["result_type"] for r in out["result_types"]] == ["story_drifts"]

    app.disabled_methods.add("GetModeFrequency")
    app.results_available = False
    out = run(server.list_available_outputs)
    states = {r["result_type"]: r["status"] for r in out["result_types"]}
    assert states["modal_frequencies"] == "unsupported by this STAAD.Pro version"
    assert states["support_reactions"] == "supported; run the analysis first"


# ------------------------------------------------------------------- open / save
def test_open_and_save(env, tmp_path):
    app, _ = env
    other = write_std(str(tmp_path / "other.std"))

    out = run(server.open_or_save_model, action="open", file_path=app.model_path)
    assert out["status"] == "ok" and out["already_open"] is True

    out = run(server.open_or_save_model, action="open", file_path=other)
    assert out["status"] == "confirmation_required" and app.model_path != other

    out = run(server.open_or_save_model, action="open", file_path=other,
              if_model_open="save_then_switch")
    assert out["status"] == "ok" and out["model_file"] == other and app.model_path == other

    out = run(server.open_or_save_model, action="save")
    assert out["status"] == "ok" and out["file_written"] is True

    copy = str(tmp_path / "copy.std")
    out = run(server.open_or_save_model, action="save", file_path=copy)
    assert out["copy_written_to"] == copy
    out = run(server.open_or_save_model, action="save", file_path=copy)
    assert "already exists" in out["error"]["message"]

    out = run(server.open_or_save_model, action="open", file_path=str(tmp_path / "missing.std"))
    assert "not found" in out["error"]["message"]
    out = run(server.open_or_save_model, action="open")
    assert "file_path is required" in out["error"]["message"]


# ------------------------------------------------------------- action catalogue
def test_actions_are_registered_with_strict_schemas(env):
    import actions
    assert set(actions.ACTIONS) == {
        "get_model_status", "open_or_save_model", "new_model", "set_units", "call_api_read",
        "list_definitions", "get_groups", "get_selected", "inspect_topology",
        "define_material", "define_load_case", "add_self_weight", "define_combination",
        "create_nodes", "create_members", "create_beam_element", "generate_frame_grid", "create_plates",
        "assign_supports", "assign_member_specs", "assign_plate_thickness", "set_group", "select_objects",
        "assign_point_or_member_load", "assign_plate_pressure", "edit_geometry",
        "get_analysis_setup", "get_analysis_log", "set_analysis_type", "run_analysis", "check_stability",
        "list_available_results", "get_results", "get_analysis_summary", "get_buckling_factors",
        "get_design_settings", "set_design_settings", "run_design", "get_design_results", "snapshot_model", "read_input_file", "apply_std_commands",
        "set_job_info", "capture_view", "export_report",
            "define_repeat_load"}

    def schema(name):
        return actions.ACTIONS[name].params.model_json_schema()

    assert schema("get_results")["required"] == ["result_type"]
    assert schema("get_results")["properties"]["max_rows"]["maximum"] == 500
    assert schema("set_units")["properties"]["unit_preset"]["enum"] == list(UNIT_PRESETS)
    assert schema("create_beam_element")["properties"]["start_xyz"]["minItems"] == 3
    assert schema("assign_point_or_member_load")["properties"]["target_type"]["enum"] == ["node", "member"]
    for act in actions.ACTIONS.values():
        props = act.params.model_json_schema().get("properties", {})
        assert "confirm_invalidate_results" not in props and "confirm_overwrite_results" not in props
        assert ("dry_run" in props) == (act.kind == "edit" and act.name != "snapshot_model"), act.name
        assert act.summary and act.description
    assert actions.ACTIONS["get_model_status"].kind == "read"


