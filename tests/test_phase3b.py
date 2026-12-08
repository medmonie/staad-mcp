"""
Offline tests for roadmap Phase 3B (results through the full OpenSTAAD API), run through the MCP tool
functions against the simulated OpenSTAAD. The fake answers the documented argument forms; which form a
real STAAD.Pro build accepts is recorded by live_test/api_function_probe.py.
"""

import asyncio

import pytest

import tools_impl as server
from fake_openstaad import FakeMarshal, FakeStaad, write_std
from staad_bridge import STAADBridge


def run(tool, **kwargs):
    return asyncio.run(tool(**kwargs))


@pytest.fixture
def analysed(tmp_path):
    path = write_std(str(tmp_path / "frame.std"))
    app = FakeStaad(path)
    app.plates = {1: [1, 2, 4, 3], 2: [3, 4, 6, 5]}
    app.plate_thickness_props = {1: [0.25] * 4}
    app.plate_thickness = {1: 1, 2: 1}
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    yield app, bridge
    bridge.close()
    server.set_bridge(None)


def test_static_check_balances_and_summarises(analysed):
    out = run(server.query_results_table, result_type="static_check",
              load_cases_or_combos=["1", "2", "101"])
    assert out["status"] == "ok", out
    rows = {r["load_case"]: r for r in out["rows"]}
    assert rows[2]["applied_FY"] == pytest.approx(-400.0)
    assert rows[2]["reaction_FY"] == pytest.approx(400.0)
    assert rows[2]["residual_FY"] == pytest.approx(0.0)
    assert rows[101]["residual_pct"] == pytest.approx(0.0)
    assert out["column_units"]["applied_FY"] == "kN" and out["column_units"]["residual_MZ"] == "kN-m"
    summary = run(server.get_analysis_summary, result_type="static_check")
    assert summary["summary"]["all_in_balance"] is True


def test_static_check_reports_out_of_balance(analysed):
    app, _ = analysed
    original = app.root.Output.GetStaticCheckResult

    def leaky(case, applied, reactions):
        original(case, applied, reactions)
        reactions.value = [v * 0.9 for v in reactions.value]

    app.root.Output.GetStaticCheckResult = leaky
    summary = run(server.get_analysis_summary, result_type="static_check", load_cases=["1"])
    assert summary["summary"]["all_in_balance"] is False
    assert summary["summary"]["cases_out_of_balance"] == [1]
    assert summary["summary"]["worst_case"]["residual_pct"] == pytest.approx(10.0)


def test_member_displacements_ends_and_sections(analysed):
    out = run(server.query_results_table, result_type="member_displacements",
              load_cases_or_combos=["1"], filters={"member": "5", "stations": "3"}, max_rows=50)
    assert out["status"] == "ok", out
    rows = out["rows"]
    start = next(r for r in rows if r["position"] == "start")
    end = next(r for r in rows if r["position"] == "end")
    assert start["DX"] == pytest.approx(0.003) and end["distance"] == pytest.approx(6.0)
    mid = next(r for r in rows if r["position"] == "0.5 L")
    assert mid["local_dy"] == pytest.approx(-0.004) and mid["distance"] == pytest.approx(3.0)
    assert mid["abs_dx"] == pytest.approx(0.003)
    assert out["column_units"]["RZ"] == "rad" and out["column_units"]["local_dy"] == "m"


def test_member_displacement_ends_come_from_the_nodes(analysed):
    out = run(server.query_results_table, result_type="member_displacements",
              load_cases_or_combos=["1"], filters={"member": "5", "stations": "2"})
    start = next(r for r in out["rows"] if r["position"] == "start")
    assert start["RZ"] == pytest.approx(-0.0009)          # GetMemberEndDisplacements has none
    assert any("GetNodeDisplacements" in n for n in out["notes"])


def test_plate_corner_forces_by_node(analysed):
    out = run(server.query_results_table, result_type="plate_corner_forces",
              load_cases_or_combos=["1"], filters={"plate": "2"})
    assert out["status"] == "ok", out
    rows = {r["node"]: r for r in out["rows"]}
    assert set(rows) == {3, 4, 6, 5} and rows[3]["corner"] == 1
    assert rows[4]["FZ"] == pytest.approx(2.5) and rows[4]["MX"] == pytest.approx(-5.0)
    assert rows[4]["FX"] == pytest.approx(0.25)
    assert out["column_units"]["FZ"] == "kN" and out["column_units"]["MX"] == "kN-m"
    assert any("node number" in n for n in out["notes"])
    out = run(server.query_results_table, result_type="plate_corner_forces",
              load_cases_or_combos=["1"], filters={"plate": "1,2", "node": "4"})
    assert sorted(r["plate"] for r in out["rows"]) == [1, 2]


def test_plate_line_resultants_sum_corner_forces(analysed):
    out = run(server.query_results_table, result_type="plate_line_resultants",
              load_cases_or_combos=["2"],
              filters={"plate": "1", "start_node": "3", "end_node": "4"})
    assert out["status"] == "ok", out
    row = out["rows"][0]
    assert row["line_length"] == pytest.approx(6.0) and row["nodes_on_line"] == 2
    assert row["FZ"] == pytest.approx(6.5) and row["FX"] == pytest.approx(0.65)
    assert row["MX"] == pytest.approx(-13.0) and row["MY"] == pytest.approx(4.75)
    assert row["M_about_line"] == pytest.approx(-13.0)
    assert row["M_about_line_per_length"] == pytest.approx(-13.0 / 6, rel=1e-5)
    assert any("GetResultantForceAlongLineForPlateList returns no values" in n
               for n in out["notes"])


def test_plate_line_resultants_line_off_the_plates(analysed):
    out = run(server.query_results_table, result_type="plate_line_resultants",
              load_cases_or_combos=["2"],
              filters={"plate": "2", "start_node": "1", "end_node": "2"})
    assert out["error"]["code"] == "invalid_input" and "node on the line" in out["error"]["message"]


def test_plate_line_resultants_needs_its_filters(analysed):
    out = run(server.query_results_table, result_type="plate_line_resultants",
              load_cases_or_combos=["1"], filters={"start_node": "3", "end_node": "4"})
    assert out["error"]["code"] == "invalid_input" and "plate" in out["error"]["message"]
    out = run(server.query_results_table, result_type="plate_line_resultants",
              load_cases_or_combos=["1"], filters={"plate": "1", "start_node": "3"})
    assert out["error"]["code"] == "invalid_input"
    out = run(server.query_results_table, result_type="plate_line_resultants",
              load_cases_or_combos=["1"], filters={"plate": "1", "start_node": "3,4",
                                                    "end_node": "4"})
    assert out["error"]["code"] == "invalid_input"


def test_unsupported_form_names_the_probe(analysed):
    app, _ = analysed
    app.root.Output.GetPlateCornerForces = lambda *a: (_ for _ in ()).throw(
        __import__("fake_openstaad").FakeComError(-2147024809))
    out = run(server.query_results_table, result_type="plate_corner_forces",
              load_cases_or_combos=["1"], filters={"plate": "1"})
    assert out["error"]["code"] == "not_supported_by_this_staad_version"
    assert "api_function_probe" in out["error"]["hint"]
