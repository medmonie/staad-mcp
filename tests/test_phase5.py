"""
Offline tests for roadmap Phase 5: read_input_file, apply_std_commands (allowlist, units, backup,
reload, read-back), set_job_info, capture_view and export_report, against the simulated OpenSTAAD
(which answers the View and job-information calls as STAAD.Pro 2025 did in
live_test/api_function_probe3.py and probe4.py).
"""

import os

import pytest

import std_file
import tools_impl as server
from test_phase4 import FRAME, env, run, text  # noqa: F401

WIND = ["DEFINE WIND LOAD", "TYPE 1 WIND 1", "INT 0.8 1.0 HEIG 0 4"]


@pytest.fixture(autouse=True)
def output_root(tmp_path, monkeypatch):
    monkeypatch.setenv("STAAD_MCP_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("STAAD_MCP_VIEW_SETTLE", "0")


# ------------------------------------------------------------------ std_file blocks
def test_outline_and_blocks():
    rows = std_file.outline(FRAME)
    names = [r["block"] for r in rows]
    assert names[:4] == ["STAAD", "START JOB", "UNIT", "JOINT COORDINATES"]
    assert "LOAD 2" in names and "LOAD COMB 101" in names and names[-1] == "FINISH"
    load2 = next(r for r in rows if r["block"] == "LOAD 2")
    assert load2["lines"] == 3                         # MEMBER LOAD and its data stay inside
    first, lines = std_file.block_lines(FRAME, "load 3")
    assert lines[0].startswith("LOAD 3") and lines[-1] == "5 FX 10"
    with pytest.raises(std_file.StdEditError):
        std_file.block_lines(FRAME, "DEFINE UBC LOAD")


def test_definition_goes_before_the_first_load_in_its_units():
    new, info = std_file.add_definition(FRAME, WIND, "UNIT FEET KIP")
    lines = new.splitlines()
    at = lines.index("DEFINE WIND LOAD")
    assert lines[at - 1] == "UNIT FEET KIP" and lines[at + 3] == "UNIT METER KN"
    assert lines[at + 4].startswith("LOAD 1 ")
    with pytest.raises(std_file.StdEditError, match="already has"):
        std_file.add_definition(new, WIND, None)
    again, info = std_file.add_definition(new, ["DEFINE WIND LOAD", "TYPE 1 WIND 1",
                                                "INT 1.2 HEIG 0"], None, replace=True)
    assert "INT 1.2 HEIG 0" in again and "INT 0.8 1.0 HEIG 0 4" not in again
    assert info["replaced"][0] == "DEFINE WIND LOAD"


def test_allowlist_refuses_other_commands():
    for bad in (["DEFINE MATERIAL START", "ISOTROPIC X"], ["JOINT COORDINATES", "7 0 0 0"],
                ["DEFINE DIRECT ANALYSIS", "FLEX 1 ALL", "END"]):
        with pytest.raises(std_file.StdEditError):
            std_file.add_definition(FRAME, bad, None)
    with pytest.raises(std_file.StdEditError, match="not written"):
        std_file.add_definition(FRAME, ["DEFINE WIND LOAD", "TYPE 1", "INCLUDE C:\\x.std"], None)
    with pytest.raises(std_file.StdEditError, match="not a load item"):
        std_file.add_to_load_case(FRAME, 3, ["JOINT LOAD", "2 FX 5"], None)
    with pytest.raises(std_file.StdEditError, match="not written"):
        std_file.add_to_load_case(FRAME, 3, ["WIND LOAD X 1 TYPE 1", "FINISH"], None)
    with pytest.raises(std_file.StdEditError, match="79"):
        std_file.add_definition(FRAME, ["DEFINE WIND LOAD", "INT " + "1 " * 40], None)


def test_load_case_items_and_concrete_design():
    new, info = std_file.add_to_load_case(FRAME, 3, ["WIND LOAD X 1 TYPE 1"], None)
    _, body = std_file.block_lines(new, "LOAD 3")
    assert body[-1] == "WIND LOAD X 1 TYPE 1" and info["load_case"] == 3
    spectrum = ["SPECTRUM SRSS X 1 ACC SCALE 9.81 DAMP 0.05", "0 0.2; 0.5 0.6; 1 0.3;"]
    new, _ = std_file.add_to_load_case(FRAME, 1, spectrum, None)
    _, body = std_file.block_lines(new, "LOAD 1")
    assert body[-2:] == spectrum
    design = ["START CONCRETE DESIGN", "CODE ACI", "DESIGN BEAM 5", "END CONCRETE DESIGN"]
    new, info = std_file.set_concrete_design(FRAME, design, "UNIT METER KN")
    lines = new.splitlines()
    assert lines.index("START CONCRETE DESIGN") > lines.index("PERFORM ANALYSIS")
    assert lines.index("END CONCRETE DESIGN") < lines.index("FINISH")
    removed, info = std_file.remove_block(new, "START CONCRETE DESIGN")
    assert "START CONCRETE" not in removed and info["replaced"][0] == "START CONCRETE DESIGN"


def test_lines_kept_compares_numbers_as_numbers():
    saved = "DEFINE WIND LOAD\nTYPE 1 WIND 1\nINT 0.80 1.000 HEIG 0.0 4.0\n"
    assert std_file.lines_kept(saved, WIND) == []
    assert std_file.lines_kept(saved, ["INT 0.9 HEIG 0 4"]) == ["INT 0.9 HEIG 0 4"]


# ------------------------------------------------------------------ the tools
def test_read_input_file_outline_and_block(env):
    out = run(server.read_input_file)
    assert out["status"] == "ok" and out["blocks"][0]["block"] == "STAAD"
    out = run(server.read_input_file, block="LOAD 2")
    assert out["lines"][0].startswith("LOAD 2") and out["first_line"] > 1
    out = run(server.read_input_file, block="DEFINE WIND LOAD")
    assert out["error"]["code"] == "invalid_input"


def test_apply_std_commands_adds_a_wind_definition_and_loading(env):
    app, _, path = env
    out = run(server.apply_std_commands, operation="add_definition", lines=WIND, units="kN_m")
    assert out["status"] == "ok", out
    assert any(line.startswith("+DEFINE WIND LOAD") for line in out["diff"])
    assert os.path.isfile(out["backup_file"])
    out = run(server.apply_std_commands, operation="add_to_load_case", load_case="WIND X",
              lines=["WIND LOAD X 1 TYPE 1"])
    assert out["status"] == "ok", out
    body = text(path)
    assert body.index("DEFINE WIND LOAD") < body.index("LOAD 1 ")
    assert body.index("WIND LOAD X 1 TYPE 1") > body.index("LOAD 3 ")


def test_apply_std_commands_needs_units_for_numbers_and_refuses_the_rest(env):
    out = run(server.apply_std_commands, operation="add_definition", lines=WIND)
    assert out["error"]["code"] == "invalid_input" and "units" in out["error"]["message"]
    out = run(server.apply_std_commands, operation="add_definition",
              lines=["JOINT COORDINATES", "9 0 0 0"], units="kN_m")
    assert out["error"]["code"] == "invalid_input"
    out = run(server.apply_std_commands, operation="remove_block", block="SUPPORTS")
    assert out["error"]["code"] == "invalid_input"


def test_apply_std_commands_undone_when_staad_drops_a_line(env, monkeypatch):
    app, bridge, path = env
    before = text(path)
    original = std_file.lines_kept
    monkeypatch.setattr(std_file, "lines_kept", lambda saved, written: written[-1:])
    out = run(server.apply_std_commands, operation="add_definition", lines=WIND, units="kN_m")
    monkeypatch.setattr(std_file, "lines_kept", original)
    assert out["status"] == "error" and "was undone" in out["error"]["message"]
    assert "DEFINE WIND" not in text(path) and text(path).startswith(before.split("FINISH")[0])


def test_apply_std_commands_on_a_model_with_results_asks_first(env):
    app, _, _ = env
    app.results_available = True
    out = run(server.apply_std_commands, operation="add_definition", lines=WIND, units="kN_m")
    assert out["status"] == "confirmation_required"


def test_set_job_info_reads_back(env):
    app, _, _ = env
    out = run(server.set_job_info, fields={"job_name": "Tank T1", "checker": "M. Hamed"})
    assert out["status"] == "ok", out
    assert out["job_info"]["job_name"] == "Tank T1" and out["job_info"]["engineer"] == "Claude"
    assert sorted(out["changed"]) == ["checker", "job_name"]
    assert app.job_info[8] == "M. Hamed"
    out = run(server.set_job_info, fields={"engineer_name": "x"})
    assert out["error"]["code"] == "invalid_input"


def test_set_job_info_with_results_needs_confirmation_and_silent_mode(env):
    app, _, _ = env
    app.results_available = True
    out = run(server.set_job_info, fields={"job_name": "A"})
    assert out["status"] == "confirmation_required"
    out = run(server.set_job_info, fields={"job_name": "A"}, confirm_invalidate_results=True)
    assert out["status"] == "ok" and out["results_invalidated"] is True


def test_capture_view_writes_the_picture_and_resets_the_diagrams(env, tmp_path):
    app, _, _ = env
    app.results_available = True
    out = run(server.capture_view, view="front", show=["loads", "bending_z"], load_case="LIVE")
    assert out["status"] == "ok", out
    assert out["image_file"].endswith(".jpg") and os.path.isfile(out["image_file"])
    with open(out["image_file"], "rb") as handle:
        content = handle.read()
    assert b"front" in content and b"[0, 3]" in content and b", 2)" in content
    assert app.root.View.diagrams == set() and out["window"] == "Whole Structure"
    assert out["stable"] is True


def test_capture_view_scale_factor_draws_larger_and_restores(env):
    app, _, _ = env
    app.results_available = True
    view = app.root.View
    before = list(view.scales)
    out = run(server.capture_view, show=["bending_z"], scale_factor=10)
    assert out["status"] == "ok", out
    assert view.scale_history[0][6] == pytest.approx(before[6] / 10)
    assert view.scales == before and out["scale_factor"] == 10


def test_capture_view_refuses_result_diagrams_without_results(env):
    out = run(server.capture_view, show=["displacement"])
    assert out["error"]["code"] == "invalid_input"


def test_export_report_is_one_html_file(env):
    app, _, _ = env
    app.results_available = True
    out = run(server.export_report, title="Frame check",
              summaries=["support_reactions"],
              tables=[{"result_type": "node_displacements", "load_cases_or_combos": ["1"]}],
              views=[{"view": "isometric", "show": ["loads"], "load_case": "1"}])
    assert out["status"] == "ok", out
    with open(out["report_file"], encoding="utf-8") as handle:
        page = handle.read()
    assert page.startswith("<!DOCTYPE html>") and "Frame check" in page
    assert "Summary: support_reactions" in page and "Table: node_displacements" in page
    assert "data:image/jpeg;base64," in page and out["sections"]["pictures"] == 1
    assert "JOB NAME phase4 offline" in page
