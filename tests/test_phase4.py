"""
Offline tests for roadmap Phase 4 (analysis type, steel design, buckling), run through the
MCP tool functions against the simulated OpenSTAAD and a real .std file on disk.
"""

import asyncio
import os

import pytest

import tools_impl as server
import std_file
from fake_openstaad import FakeMarshal, FakeStaad
from staad_bridge import STAADBridge

FRAME = """STAAD SPACE
START JOB INFORMATION
JOB NAME phase4 offline
END JOB INFORMATION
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
MEMBER LOAD
5 6 UNI GY -10
LOAD 3 LOADTYPE Wind  TITLE WIND X
JOINT LOAD
5 FX 10
LOAD COMB 101 1.4D+1.6L
1 1.4 2 1.6
PERFORM ANALYSIS
FINISH
"""


def run(tool, **kwargs):
    return asyncio.run(tool(**kwargs))


@pytest.fixture(autouse=True)
def short_analysis_grace(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")


@pytest.fixture
def env(tmp_path):
    path = str(tmp_path / "frame.std")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(FRAME)
    app = FakeStaad(os.path.abspath(path))
    app.results_available = False
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    yield app, bridge, path
    bridge.close()
    server.set_bridge(None)


def text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def test_set_analysis_type_pdelta_with_backup_and_diff(env):
    app, _, path = env
    out = run(server.set_analysis_type, analysis="pdelta", iterations=20)
    assert out["status"] == "ok", out
    assert out["changed"] and out["replaced"] == "PERFORM ANALYSIS"
    assert "+PDELTA 20 ANALYSIS SMALLDELTA" in out["diff"]
    assert "-PERFORM ANALYSIS" in out["diff"]
    assert os.path.isfile(out["backup_file"]) and "PERFORM ANALYSIS" in text(out["backup_file"])
    assert "PDELTA 20 ANALYSIS SMALLDELTA" in text(path)
    assert any("LOAD COMB" in w and "repeat_load" in w for w in out["warnings"])
    setup = run(server.get_analysis_setup)
    assert setup["analysis_commands"] == ["PDELTA 20 ANALYSIS SMALLDELTA"]
    assert setup["load_combinations"] == 1


def test_repeat_load_conversion(env):
    _, _, path = env
    out = run(server.set_analysis_type, analysis="pdelta", combinations="repeat_load")
    assert out["status"] == "ok", out
    assert out["converted_to_repeat_load"] == [101] and not out["warnings"]
    body = text(path)
    assert "LOAD COMB" not in body and "LOAD 101 LOADTYPE None TITLE 1.4D+1.6L\nREPEAT LOAD" in body


def test_same_analysis_is_no_change(env):
    out = run(server.set_analysis_type, analysis="linear")
    assert out["status"] == "ok" and out["changed"] is False


def test_results_guard_and_stale_results(env):
    app, bridge, path = env
    out = run(server.run_analysis)
    assert out["status"] == "ok" and out["results_available"] is True
    out = run(server.set_analysis_type, analysis="pdelta")
    assert out["status"] == "confirmation_required"
    out = run(server.set_analysis_type, analysis="pdelta", confirm_invalidate_results=True)
    assert out["status"] == "ok" and out["results_invalidated"] is True
    app.results_available = True                  # STAAD.Pro reloads the old result files...
    status = run(server.get_model_status)
    assert status["results_available"] is False   # ...but they no longer match the input
    assert run(server.get_analysis_setup)["results_stale"] is True
    out = run(server.run_analysis)
    assert out["status"] == "ok" and out["results_available"] is True


def test_modal_settings_need_a_mass_case(env):
    _, _, path = env
    out = run(server.set_analysis_type, analysis="modal")
    assert out["status"] == "error" and "mass_case" in out["error"]["message"]
    out = run(server.set_analysis_type, analysis="modal", mass_case="DEAD", modes=8)
    assert out["status"] == "ok", out
    body = text(path)
    assert "CUT OFF MODE SHAPE 8" in body and "MODAL CALCULATION REQUESTED" in body
    assert "PERFORM ANALYSIS" in body                       # kept: modal runs with it
    out = run(server.set_analysis_type, analysis="linear", clear_modal=True)
    assert out["status"] == "ok" and "CUT OFF" not in text(path)


def test_multi_stage_input_refused(env):
    _, _, path = env
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(FRAME.replace("FINISH", "CHANGE\nLOAD LIST 1\nPERFORM ANALYSIS\nFINISH"))
    before = text(path)
    out = run(server.set_analysis_type, analysis="pdelta")
    assert out["status"] == "error" and "multi-stage" in out["error"]["message"]
    assert text(path).startswith(before.rstrip("\n").rsplit("FINISH", 1)[0])


def test_failed_verification_restores_backup(env, monkeypatch):
    _, _, path = env
    original = text(path)
    real = std_file.describe

    def drop_commands(saved):
        info = real(saved)
        info["analysis_commands"] = []
        return info

    monkeypatch.setattr(std_file, "describe", drop_commands)
    out = run(server.set_analysis_type, analysis="pdelta")
    assert out["status"] == "error" and "undone" in out["error"]["message"]
    assert "PDELTA" not in text(path) and text(path).startswith(original.rstrip("\n"))


def test_define_steel_design(env):
    _, _, path = env
    out = run(server.define_steel_design, code="AISC 360-16", parameters=[
        {"parameter": "FYLD", "value": 275000},
        {"parameter": "TRACK", "value": 2},
        {"parameter": "UNT", "value": 1.5, "members": [5, 6]}])
    assert out["status"] == "ok", out
    assert out["design_block"] == ["UNIT METER KN", "PARAMETER 1", "CODE AISC UNIFIED 2016",
                                   "FYLD 275000 ALL", "TRACK 2 ALL", "UNT 1.5 MEMB 5 6",
                                   "CHECK CODE ALL"]
    assert not out["warnings"]
    lines = text(path).splitlines()
    assert lines.index("PERFORM ANALYSIS") < lines.index("CHECK CODE ALL") < lines.index("FINISH")
    out = run(server.define_steel_design, code="EC3", members=[1, 2, 3, 4])
    assert out["status"] == "ok" and out["earlier_blocks_removed"] == 1
    assert out["carried_over"]["renamed"] == ["FYLD -> PY 275000 ALL"]
    assert out["carried_over"]["dropped"] == ["UNT"]
    assert any("UNT" in w for w in out["warnings"])
    body = text(path)
    assert "AISC" not in body and "CHECK CODE MEMB 1 TO 4" in body
    assert "PY 275000 ALL" in body and "TRACK 2 ALL" in body


def test_default_code_is_aisc_and_switching_keeps_parameters(env):
    _, _, path = env
    out = run(server.define_steel_design, parameters=[{"parameter": "FYLD", "value": 355000}],
              members=[5, 6])
    assert out["status"] == "ok", out
    assert out["code"] == "AISC 360-16" and out["code_source"] == "default"
    setup = run(server.get_analysis_setup)
    assert setup["steel_design"]["code"] == "AISC 360-16"
    assert setup["steel_design"]["members"] == "MEMB 5 6"
    assert setup["steel_codes"]["default"] == "AISC 360-16"
    assert set(setup["steel_codes"]["supported"]) == {"AISC 360-16", "AISC 360-10",
                                                      "EN 1993-1-1", "BS 5950"}
    # switch: members and the yield stress follow
    out = run(server.define_steel_design, code="BS 5950")
    assert out["status"] == "ok", out
    assert out["code_source"] == "requested" and out["design_block"][-1] == "CHECK CODE MEMB 5 6"
    assert "PY 355000 ALL" in out["design_block"] and not out["warnings"]
    # no code: the current code is kept, a new value is added in the file's units
    out = run(server.define_steel_design, units="kN_mm",
              parameters=[{"parameter": "LY", "value": 3000, "members": [5]}])
    assert out["status"] == "ok", out
    assert out["code"] == "BS 5950" and out["code_source"] == "kept from the model"
    assert "LY 3 MEMB 5" in out["design_block"]          # 3000 mm written in metres
    assert "UNIT" not in " ".join(out["design_block"])
    # back to AISC from scratch
    out = run(server.define_steel_design, code="AISC 360-16", keep_existing_parameters=False)
    assert out["status"] == "ok" and out["carried_over"] is None
    assert out["design_block"][-1] == "CHECK CODE ALL"
    assert any("FYLD" in w for w in out["warnings"])
    assert "BS5950" not in text(path)


def test_define_steel_design_refusals(env):
    out = run(server.define_steel_design, code="ACI 318")
    assert out["status"] == "error" and "supported_codes" in out["error"]["details"]
    out = run(server.define_steel_design, code="AISC", parameters=[{"parameter": "FOO", "value": 1}])
    assert out["status"] == "error" and "allowlist" in out["error"]["message"]
    out = run(server.define_steel_design, code="AISC", members=[99])
    assert out["status"] == "error" and "99" in out["error"]["message"]
    out = run(server.define_steel_design, code="AISC",
              parameters=[{"parameter": "FYLD", "value": -5}])
    assert out["status"] == "error"


DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def analysed_with(env, sample):
    """Run the fake analysis, then put a real STAAD.Pro 2025 output file in place."""
    app, _, path = env
    assert run(server.run_analysis)["status"] == "ok"
    anl = os.path.splitext(path)[0] + ".ANL"
    with open(os.path.join(DATA, sample), encoding="latin-1") as src, \
            open(anl, "w", encoding="latin-1") as dst:
        dst.write(src.read())
    return app


AISC_RATIOS = {1: 0.0386417, 2: 0.0764315, 3: 0.0386418, 4: 0.935335, 5: 0.935348, 6: 1.07608}


def test_steel_design_summary_from_real_output(env):
    app = analysed_with(env, "design_aisc360.anl")
    app.steel_ratios = dict(AISC_RATIOS)
    out = run(server.get_steel_design_results)
    assert out["status"] == "ok", out
    s = out["summary"]
    assert s["codes"] == ["AISC 360-16 LRFD (V1.2)"]
    assert s["members_checked"] == 6 and s["count_failing"] == 1
    assert s["governing"] == {"member": 6, "profile": "ST IPE300", "ratio": 1.07608,
                              "status": "FAIL", "clause": "Slenderness (C)", "load_case": 1}
    assert [m["member"] for m in s["members_over_limit"]] == [6, 5, 4]
    assert s["by_clause"][0]["clause"] == "Slenderness (C)"
    assert {c["clause"]: c["members"] for c in s["by_clause"]}["Cl.F2.2"] == 2
    assert out["mismatches"] == []


def test_steel_design_table_units_and_mismatch(env):
    app = analysed_with(env, "design_aisc360.anl")
    app.steel_ratios = {**AISC_RATIOS, 4: 0.80}
    out = run(server.get_steel_design_results, view="table", units="kip_ft")
    assert out["status"] == "ok", out
    rows = out["rows"]
    assert [r["member"] for r in rows][:3] == [6, 5, 4]
    four = next(r for r in rows if r["member"] == 4)
    assert four["clause"] == "Cl.F2.2" and four["load_case"] == 102
    assert four["MZ"] == pytest.approx(-74.24 / 4.4482216 / 0.3048, rel=1e-4)
    assert four["location"] == pytest.approx(3.0 / 0.3048, rel=1e-4)
    assert out["mismatches"] == [{"member": 4, "openstaad": 0.8, "output_file": 0.935}]
    out = run(server.get_steel_design_results, view="table", only_failing=True)
    assert [r["member"] for r in out["rows"]] == [6]


@pytest.mark.parametrize("sample,governing,clause", [
    ("design_ec3.anl", 4, "EC-6.3.2 LTB"), ("design_bs5950.anl", 4, "BS-4.3.6")])
def test_classic_table_codes(env, sample, governing, clause):
    analysed_with(env, sample)
    out = run(server.get_steel_design_results)
    assert out["status"] == "ok", out
    gov = out["summary"]["governing"]
    assert gov["member"] in (governing, governing + 1) and gov["clause"] == clause
    assert gov["status"] == "FAIL" and out["summary"]["count_failing"] == 2
    assert all(r == "output file" for r in [x["ratio_source"] for x in run(
        server.get_steel_design_results, view="table")["rows"]])


def test_buckling_factors_from_real_output(env):
    analysed_with(env, "buckling.anl")
    out = run(server.get_buckling_factors)
    assert out["status"] == "ok", out
    case = out["cases"][0]
    assert case["load_case"] == 1 and case["converged"] is True
    assert case["buckling_factor"] == pytest.approx(4.046875)
    assert case["lower_bound"] <= 4.0525 <= case["upper_bound"] + 0.002


def test_design_results_refused_when_stale(env):
    analysed_with(env, "design_aisc360.anl")
    out = run(server.set_analysis_type, analysis="pdelta", confirm_invalidate_results=True)
    assert out["status"] == "ok"
    out = run(server.get_steel_design_results)
    assert out["status"] == "error" and out["error"]["code"] == "results_not_available"
    assert "edited after the last analysis" in out["error"]["message"]


def test_no_design_in_output(env):
    analysed_with(env, "buckling.anl")
    out = run(server.get_steel_design_results)
    assert out["status"] == "error" and "set_design_settings" in out["error"]["hint"]


def test_input_file_written_only_while_model_closed(env, monkeypatch):
    """STAAD.Pro locks the open .std file against writing."""
    app, bridge, path = env
    real = bridge._write_std
    seen = []

    def guarded(text, newline):
        seen.append(app.model_path)
        if app.model_path:
            raise PermissionError(13, "Permission denied", path)
        real(text, newline)

    monkeypatch.setattr(bridge, "_write_std", guarded)
    out = run(server.set_analysis_type, analysis="pdelta")
    assert out["status"] == "ok", out
    assert seen == [""] and "PDELTA" in text(path)
    assert os.path.normcase(app.model_path) == os.path.normcase(os.path.abspath(path))
