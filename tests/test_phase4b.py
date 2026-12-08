"""
Offline tests for roadmap Phase 4B: the AISC 360 Direct Analysis Method (input file), the analysis
command through OpenSTAAD with its fallback, REPEAT LOAD cases through Load.AddRepeatLoad, and the
design results cross-checked through Output.GetMemberSteelDesignResults.
"""

import os
import shutil

import pytest

import std_file
import tools_impl as server
from test_phase4 import AISC_RATIOS, DATA, FRAME, analysed_with, env, run, text  # noqa: F401


# ------------------------------------------------------------------ direct analysis, input file
def test_direct_table_and_command_text():
    block = std_file.direct_block(flex={"value": 1, "members": None},
                                  fyld={"value": 345000, "members": [1, 2, 3, 5]},
                                  axial={"members": None}, notional_load_factor=0.002)
    assert block == ["DEFINE DIRECT ANALYSIS", "FLEX 1 ALL", "FYLD 345000 LIST 1 TO 3 5",
                     "AXIAL ALL", "NOTIONAL LOAD FACTOR 0.002", "END"]
    assert std_file.direct_command() == "PERFORM DIRECT ANALYSIS"
    assert std_file.direct_command("asd", pdelta_iterations=15, tau_tolerance=0.01,
                                   tau_b_iterations=True) == \
        "PERFORM DIRECT ANALYSIS ASD TAUTOL 0.01 PDITER 15 TBITER"
    with pytest.raises(std_file.StdEditError):
        std_file.direct_command("ultimate")


def test_direct_table_goes_before_the_loads_in_its_own_units():
    new, old = std_file.set_direct_block(FRAME, ["DEFINE DIRECT ANALYSIS", "FYLD 50 ALL", "END"],
                                         "UNIT FEET KIP")
    lines = new.splitlines()
    at = lines.index("DEFINE DIRECT ANALYSIS")
    assert old is None
    assert lines[at - 1] == "UNIT FEET KIP" and lines[at + 3] == "UNIT METER KN"
    assert lines[at + 4].startswith("LOAD 1 ")
    again, old = std_file.set_direct_block(new, ["DEFINE DIRECT ANALYSIS", "FYLD 60 ALL", "END"],
                                           "UNIT FEET KIP")
    assert old == ["DEFINE DIRECT ANALYSIS", "FYLD 50 ALL", "END"]
    assert again.count("DEFINE DIRECT ANALYSIS") == 1 and "FYLD 60 ALL" in again
    same, _ = std_file.set_direct_block(FRAME, ["DEFINE DIRECT ANALYSIS", "AXIAL ALL", "END"],
                                        "UNIT METER KN")
    assert "UNIT METER KN\nDEFINE DIRECT" not in same.replace("UNIT METER KN\nJOINT", "")
    removed, old = std_file.set_direct_block(again, None)
    assert "DEFINE DIRECT" not in removed and old[1] == "FYLD 60 ALL"


def test_set_analysis_type_direct(env):
    _, _, path = env
    out = run(server.set_analysis_type, analysis="direct", direct_method="LRFD",
              direct_options={"pdelta_iterations": 15},
              direct_definition={"flex": {"value": 1}, "axial": {}},
              combinations="repeat_load")
    assert out["status"] == "ok", out
    body = text(path)
    assert "PERFORM DIRECT ANALYSIS LRFD PDITER 15" in body and "PERFORM ANALYSIS" not in body
    assert body.index("DEFINE DIRECT ANALYSIS") < body.index("LOAD 1 ")
    assert "FLEX 1 ALL" in body and "AXIAL ALL" in body and "FYLD" not in body.split(
        "DEFINE DIRECT ANALYSIS")[1].split("END")[0]
    assert out["converted_to_repeat_load"] == [101]
    assert "material_yield_strength" in out
    setup = run(server.get_analysis_setup)
    assert setup["analysis_commands"] == ["PERFORM DIRECT ANALYSIS LRFD PDITER 15"]
    assert setup["direct_analysis_definition"][0] == "DEFINE DIRECT ANALYSIS"


def test_direct_analysis_needs_the_designers_table(env):
    out = run(server.set_analysis_type, analysis="direct")
    assert out["error"]["code"] == "invalid_input" and "direct_definition" in out["error"]["message"]
    out = run(server.set_analysis_type, analysis="direct", direct_definition={"flex": {"value": 0}})
    assert out["error"]["code"] == "invalid_input"
    for moved in ({"fyld": {"value": 345000}}, {"notional_load_factor": 0.002}):
        out = run(server.set_analysis_type, analysis="direct",
                  direct_definition={"flex": {"value": 1}, **moved})
        assert out["error"]["code"] == "invalid_input"
        assert "drops FYLD" in out["error"]["message"] and "material" in out["error"]["hint"]
    out = run(server.set_analysis_type, analysis="direct",
              direct_definition={"flex": {"value": 1, "members": [99]}})
    assert out["error"]["code"] == "invalid_input" and "99" in out["error"]["message"]
    out = run(server.set_analysis_type, analysis="direct",
              direct_definition={"flex": {"value": 1}}, direct_options={"iterations": 3})
    assert out["error"]["code"] == "invalid_input"
    out = run(server.set_analysis_type, analysis="pdelta", direct_definition={"axial": {}})
    assert out["error"]["code"] == "invalid_input"


def test_material_strengths_for_the_direct_analysis():
    body = ("UNIT METER KN\nDEFINE MATERIAL START\nISOTROPIC S275\nE 2.05e+08\nTYPE STEEL\n"
            "STRENGTH FY 275000 FU 410000\nISOTROPIC CONCRETE\nE 2.17e+07\n"
            "END DEFINE MATERIAL\n")
    assert std_file.material_strengths(body) == {"S275": "275000 (UNIT METER KN)",
                                                 "CONCRETE": None}


def test_direct_analysis_warns_about_the_default_yield(env):
    out = run(server.set_analysis_type, analysis="direct",
              direct_definition={"flex": {"value": 1}})
    assert out["status"] == "ok", out
    missing = [m for m, fy in out["material_yield_strength"].items() if fy is None]
    if missing:
        assert any("36 ksi" in w for w in out["warnings"])


# ------------------------------------------------------------------ analysis command by API
def test_api_route_writes_and_reads_back(env):
    app, _, path = env
    out = run(server.set_analysis_type, analysis="pdelta", iterations=20, route="api")
    assert out["status"] == "ok", out
    assert out["route"] == "api" and out["analysis_command"] == "PDELTA 20 ANALYSIS SMALLDELTA"
    assert out["replaced"] == "PERFORM ANALYSIS"
    assert "Command.DeleteAllAnalysisCommands" in out["api"]["calls"]
    assert std_file.describe(text(path))["analysis_commands"] == ["PDELTA 20 ANALYSIS SMALLDELTA"]


def test_api_route_falls_back_to_the_input_file(env):
    app, _, path = env
    app.api_pdelta_text = "PDELTA 5 ANALYSIS"            # STAAD.Pro writes something else
    out = run(server.set_analysis_type, analysis="pdelta", iterations=20, route="api")
    assert out["status"] == "ok", out
    assert out["route"] == "input_file"
    assert any("API route was not used" in w for w in out["warnings"])
    assert std_file.describe(text(path))["analysis_commands"] == ["PDELTA 20 ANALYSIS SMALLDELTA"]


def test_api_route_hands_modal_and_repeat_load_to_the_input_file(env):
    out = run(server.set_analysis_type, analysis="pdelta", combinations="repeat_load", route="api")
    assert out["status"] == "ok" and out["route"] == "input_file"
    assert "REPEAT LOAD" in out["api"]["reason"]


def test_api_route_dry_run_stops_before_the_first_change(env):
    from actions import execute
    import asyncio
    _, _, path = env
    before = text(path)
    out = asyncio.run(execute("set_analysis_type", {"analysis": "linear", "route": "api",
                                                    "dry_run": True}))
    assert out["dry_run"] is True and out["changed"] is False
    assert "DeleteAllAnalysisCommands" in out["would_call"]
    assert text(path) == before


# ------------------------------------------------------------------ REPEAT LOAD by API
def test_define_repeat_load(env):
    app, _, _ = env
    out = run(server.define_repeat_load, title="1.2D+1.6L PD",
              terms=[{"load_case": "DEAD", "factor": 1.2}, {"load_case": 2, "factor": 1.6}])
    assert out["status"] == "ok", out
    number = out["load_case"]["number"]
    assert app.repeat_loads[number] == [(1, 1.2), (2, 1.6)]
    assert out["api_form"] == "arrays by value"
    out = run(server.define_repeat_load, title="1.2D+1.6L PD", terms=[{"load_case": 1,
                                                                       "factor": 1.0}])
    assert out["error"]["code"] == "invalid_input"           # title already used
    out = run(server.define_repeat_load, title="X", terms=[{"load_case": 101, "factor": 1.0}])
    assert out["error"]["code"] == "invalid_input"           # combinations are not primary
    out = run(server.define_repeat_load, title="Y", terms=[{"load_case": 1, "factor": True}])
    assert out["error"]["code"] == "invalid_input"


# ------------------------------------------------------------------ design results by API
def test_design_results_cross_checked_through_the_api(env):
    app = analysed_with(env, "design_aisc360.anl")
    app.steel_ratios = dict(AISC_RATIOS)
    app.design_api = {m: ["AISC 360-16", "ST IPE300", r, 0.0, 1, 0.0, "Cl.F2.2", "PASS",
                          [0.0] * 12, 0.0] for m, r in AISC_RATIOS.items()}
    app.design_api[5][2] = 0.5                               # disagrees with the output file
    app.design_sections = {6: "IPE330"}
    out = run(server.get_steel_design_results, view="table")
    assert out["status"] == "ok", out
    rows = {r["member"]: r for r in out["rows"]}
    assert out["api_design_results"] == "used"
    assert rows[6]["design_section"] == "IPE330"
    assert [m["member"] for m in out["api_mismatches"]] == [5]
    summary = run(server.get_steel_design_results)
    assert summary["summary"]["governing"]["design_section"] == "IPE330"


def test_design_results_without_the_api_functions(env):
    app = analysed_with(env, "design_aisc360.anl")
    app.steel_ratios = dict(AISC_RATIOS)
    app.disabled_methods.update({"GetMemberSteelDesignResults", "GetMemberDesignSectionName"})
    out = run(server.get_steel_design_results)
    assert out["status"] == "ok", out
    assert out["api_design_results"] == "not available in this STAAD.Pro"
    assert "design_section" not in out["summary"]["governing"]
