"""
Offline tests for roadmap Phase 2 (batch geometry and plates) and Phase 3 (review-grade
results), run through the MCP tool functions against the simulated OpenSTAAD.
"""

import asyncio
import os

import pytest

import tools_impl as server
from fake_openstaad import FakeMarshal, FakeStaad, write_std
from staad_bridge import STAADBridge


def run(tool, **kwargs):
    return asyncio.run(tool(**kwargs))


@pytest.fixture(autouse=True)
def short_analysis_grace(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")


@pytest.fixture
def env(tmp_path):
    path = write_std(str(tmp_path / "frame.std"))
    app = FakeStaad(path)
    app.results_available = False
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    yield app, bridge
    bridge.close()
    server.set_bridge(None)


@pytest.fixture
def analysed(tmp_path):
    path = write_std(str(tmp_path / "frame.std"))
    app = FakeStaad(path)
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    yield app, bridge
    bridge.close()
    server.set_bridge(None)


# ===================================================================== Phase 2
def test_create_nodes_reuses_and_converts(env):
    app, _ = env
    out = run(server.create_nodes, coordinates=[[0, 0, 0], [12000, 0, 0], [12000, 0, 0.0004]],
              units="kN_mm")
    assert out["status"] == "ok", out
    assert out["node_ids"][0] == 1                       # existing node reused
    assert out["node_ids"][1] == out["node_ids"][2]      # within 1 mm: reused
    assert out["created"] == 1 and app.nodes[out["node_ids"][1]] == (12.0, 0.0, 0.0)

    out = run(server.create_nodes, coordinates=[[0, 0, 0]], reuse_existing=False)
    assert out["created"] == 0 and "never creates a duplicate" in out["warnings"][0]
    out = run(server.create_nodes, coordinates=[[0, 0, 0.0004]], reuse_existing=False)
    assert out["created"] == 1

    out = run(server.create_nodes, coordinates=[[i, 9, 0] for i in range(6)], max_items=5)
    assert out["error"]["code"] == "scope_too_large"


def test_batch_refuses_with_results(analysed):
    out = run(server.create_nodes, coordinates=[[1, 9, 0]])
    assert out["status"] == "confirmation_required"


def test_create_members_point_and_node_pairs(env):
    app, _ = env
    out = run(server.create_members, point_pairs=[[[0, 6, 0], [6, 9, 0]], [[6, 9, 0], [12, 6, 0]]],
              section_name="IPE300", material_name="steel")
    assert out["status"] == "ok", out
    members = out["member_ids"]
    assert len(members) == 2 and out["nodes_created"] == 2
    assert all(app.beam_section[m] == 1 and app.beam_material[m] == "STEEL" for m in members)
    assert out["section_verified"] and out["material_verified"]

    out = run(server.create_members, node_pairs=[[1, 3], [1, 6]])
    assert len(out["skipped"]) == 1 and out["skipped"][0]["existing_member"] == 1
    assert len(out["member_ids"]) == 1

    out = run(server.create_members, node_pairs=[[1, 99]])
    assert "do not exist" in out["error"]["message"]
    out = run(server.create_members, node_pairs=[[1, 3]], point_pairs=[[[0, 0, 0], [1, 1, 1]]])
    assert out["error"]["code"] == "invalid_input"


def test_generate_frame_grid(env):
    app, _ = env
    out = run(server.generate_frame_grid, x_spacings=[5, 5], storey_heights=[3, 3],
              z_spacings=[4], origin=[20, 0, 0], column_section="HE200B", beam_section="IPE300",
              material_name="STEEL", group_prefix="b1")
    assert out["status"] == "ok", out
    # 3 x 3 x 2 nodes; columns 3*2*2 = 12; beams x 2*2*2 = 8; beams z 2*3 = 6
    assert out["nodes"] == 18 and out["member_count"] == 26
    assert out["groups"]["B1COLUMNS"]["count"] == 12 and app.groups["_B1BASE"][0] == 1
    assert app.groups["_B1COLUMNS"][0] == 2
    base = [n for n, xyz in app.nodes.items() if xyz[1] == 0.0 and xyz[0] >= 20]
    assert all(app.support_specs[app.supports[n]][0] == 2 for n in base)
    out = run(server.generate_frame_grid, x_spacings=[5] * 60, storey_heights=[3] * 60,
              z_spacings=[5] * 10)
    assert out["error"]["code"] == "scope_too_large"


def test_create_plates_mesh_thickness_group(env):
    app, _ = env
    out = run(server.define_material, name="C30", elasticity=3.0e7, poisson=0.2, density=25.0)
    assert out["status"] == "ok", out
    raft = {"corners": [[0, 0, 0], [4, 0, 0], [4, 0, 2], [0, 0, 2]], "mesh_size": 1, "name": "raft"}
    wall = {"corners": [[0, 0, 0], [4, 0, 0], [4, 2, 0], [0, 2, 0]], "divisions": [4, 2]}
    out = run(server.create_plates, regions=[raft, wall], thickness=0.3, material_name="C30",
              group="tank")
    assert out["status"] == "ok", out
    assert out["plate_count"] == 16
    # the raft/wall edge at z = 0 is shared: 4x2 raft (15 nodes) + wall adds 10 nodes
    assert len(app.plates) == 16 and out["nodes_created"] == 25 - 1   # node 1 exists
    raft_out = out["regions"][0]
    assert raft_out["divisions"] == [4, 2] and raft_out["local_z"] == [0.0, -1.0, 0.0]
    assert len(raft_out["edge_AB_nodes"]) == 5
    assert app.plate_thickness_props[app.plate_thickness[1]] == [0.3] * 4
    assert app.plate_material[16] == "C30" and app.groups["_TANK"][1] == list(range(1, 17))

    out = run(server.assign_plate_thickness, group="tank", thickness=250, units="kN_mm")
    assert out["status"] == "ok", out
    assert app.plate_thickness_props[app.plate_thickness[3]] == [0.25] * 4

    out = run(server.create_plates, incidences=[[1, 2, 99]])
    assert "do not exist" in out["error"]["message"]


def _tank(app):
    """Raft 4 x 2 and two 2 m walls on its long sides, 1 m mesh (Y up)."""
    regions = [
        {"corners": [[0, 0, 0], [4, 0, 0], [4, 0, 2], [0, 0, 2]], "mesh_size": 1},
        {"corners": [[0, 0, 0], [4, 0, 0], [4, 2, 0], [0, 2, 0]], "mesh_size": 1},
        {"corners": [[0, 0, 2], [4, 0, 2], [4, 2, 2], [0, 2, 2]], "mesh_size": 1},
    ]
    out = run(server.create_plates, regions=regions, thickness=0.3)
    assert out["status"] == "ok", out
    return out


def test_assign_plate_pressure_uniform_and_hydrostatic(env):
    app, _ = env
    _tank(app)
    walls = list(range(9, 25))                          # 9-16 at z = 0, 17-24 at z = 2
    res = run(server.assign_plate_pressure, load_case="LIVE", plate_ids=walls, pressure=5.0,
              push_away_from=[2, 1, 1])
    assert res["status"] == "ok", res
    assert res["read_back"] == "ok"
    signs = {e["plate"]: e["p"] for e in app.element_loads}
    # wall at z = 0: local z = AB x AD = +z (into the tank), so outward needs a negative pressure
    assert signs[9] == -5.0 and signs[17] == 5.0

    res = run(server.assign_plate_pressure, load_case="DEAD", plate_ids=walls, mode="hydrostatic",
              fluid_unit_weight=10, free_surface=1.5, push_away_from=[2, 1, 1])
    assert res["status"] == "error" and "crosses the free surface" in res["error"]["message"]

    res = run(server.assign_plate_pressure, load_case="DEAD", plate_ids=walls, mode="hydrostatic",
              fluid_unit_weight=10, free_surface=1.0, push_away_from=[2, 1, 1])
    assert res["status"] == "ok", res
    assert res["read_back"] == "not available"
    hydro = [e for e in app.element_loads if e["kind"] == "hydro"]
    assert len(hydro) == 8                               # top-row plates are dry
    applied = {a["pressure_at_lowest"] for a in res["applied"]}
    assert applied == {-10.0, 10.0}
    assert all(e["range"][1] == 0.0 for e in hydro)
    assert res["skipped_above_surface"] == "13 TO 16 21 TO 24"

    res = run(server.assign_plate_pressure, load_case="DEAD", plate_ids=walls, mode="hydrostatic",
              fluid_unit_weight=10, free_surface=2, direction="GX")
    assert "local_z" in res["error"]["message"]


def test_edit_geometry(env):
    app, _ = env
    out = run(server.edit_geometry, action="split_member_equal", ids=[5], parts=3)
    assert out["status"] == "ok", out
    assert len(out["new_members"]) == 2
    out = run(server.edit_geometry, action="split_member", ids=[6], distances=[1.5, 4.5])
    assert out["status"] == "ok", out
    assert len(out["new_members"]) == 2
    out = run(server.edit_geometry, action="split_member", ids=[6], distances=[9])
    assert "inside the member" in out["error"]["message"]

    run(server.create_nodes, coordinates=[[0, 6, 0.0004]], reuse_existing=False)
    out = run(server.inspect_topology, query="duplicate_nodes")
    assert out["count"] == 1
    out = run(server.edit_geometry, action="merge_duplicate_nodes")
    assert out["status"] == "ok" and out["clusters_merged"] == 1

    out = run(server.edit_geometry, action="delete_nodes", ids=[1])
    assert "still used" in out["error"]["message"]
    out = run(server.edit_geometry, action="delete_members", ids=[1])
    assert out["status"] == "ok" and 1 not in app.beams
    out = run(server.inspect_topology, query="orphan_nodes")
    assert out["nodes"] == "1"
    out = run(server.edit_geometry, action="delete_nodes", ids=[1])
    assert out["status"] == "ok" and 1 not in app.nodes


def test_groups_selection_topology(env):
    app, _ = env
    out = run(server.manage_groups, action="create", name="columns", entity_type="member",
              ids=["1-4"])
    assert out["status"] == "ok" and out["group"] == "_COLUMNS"
    out = run(server.manage_groups, action="create", name="columns", entity_type="member", ids=[1])
    assert "already exists" in out["error"]["message"]
    out = run(server.manage_groups, action="members", name="COLUMNS")
    assert out["entities"] == "1 TO 4" and out["type"] == "member"
    out = run(server.manage_groups, action="list")
    assert out["groups"]["member"] == ["_COLUMNS"]

    out = run(server.set_selection, entity_type="member", ids=[1, 2])
    assert out["selected"] == "1 TO 2"
    out = run(server.set_selection, entity_type="member", ids=[5], mode="add")
    assert out["selected_count"] == 3
    out = run(server.get_selection)
    assert out["selection"]["members"]["ids"] == "1 TO 2 5"
    out = run(server.set_selection, entity_type="member", ids=[99])
    assert "did not select" in out["error"]["message"]

    out = run(server.inspect_topology, query="members_at_node", ids=[3])
    assert out["items"] == [{"node": 3, "members": [1, 3, 5]}]
    _tank(app)
    out = run(server.inspect_topology, query="free_plate_edges")
    assert out["status"] == "ok" and out["free_edges"] > 0

    out = run(server.list_definitions)
    assert out["plates"]["count"] == 24
    assert out["groups"]["member"] == ["_COLUMNS"]


# ===================================================================== Phase 3
def test_member_forces_along_length(analysed):
    out = run(server.query_results_table, result_type="member_forces_along_length",
              load_cases_or_combos=["1"], filters={"member": "5", "stations": "5"})
    assert out["status"] == "ok", out
    mz = [r["MZ"] for r in out["rows"]]
    assert len(mz) == 5 and mz[2] == pytest.approx(-45.0)          # w L^2 / 8, L = 6, w = 10
    out = run(server.query_results_table, result_type="member_forces_along_length",
              load_cases_or_combos=["1"], filters={"member": "5", "distances": "3000", "units": "kN_mm"})
    assert out["rows"][0]["distance"] == pytest.approx(3000.0)
    assert out["rows"][0]["MZ"] == pytest.approx(-45.0e3)


def test_member_force_envelope_and_summary(analysed):
    out = run(server.query_results_table, result_type="member_force_envelope",
              load_cases_or_combos=["1", "2"], filters={"member": "5,6", "quantity": "MZ"})
    assert out["status"] == "ok", out
    assert out["total_rows"] == 4
    assert out["summary"]["abs_max"]["max"]["value"] == pytest.approx(90.0)   # case 2 scales x2
    out = run(server.get_analysis_summary, result_type="member_force_envelope",
              load_cases=["1", "2"], filters={"member": "5,6"}, top_n=1)
    assert out["status"] == "ok", out
    mz = out["summary"]["MZ"]
    assert mz["governing"]["abs_max"] == pytest.approx(90.0) and mz["governing"]["load_case"] == 2
    assert len(mz["critical_members"]) == 1


def test_member_deflections_limit(analysed):
    out = run(server.query_results_table, result_type="member_deflections",
              load_cases_or_combos=["1"], filters={"member": "5", "limit": "360"})
    assert out["status"] == "ok", out
    row = out["rows"][0]
    expected = 5 * 10 * 6 ** 4 / (384 * 1e4)
    assert row["max_local"] == pytest.approx(expected, rel=1e-3)
    assert row["max_dy"] == pytest.approx(-expected, rel=1e-3)
    assert row["dy_at"] == pytest.approx(3.0)
    assert row["passes"] is False and row["utilisation"] > 1
    out = run(server.get_analysis_summary, result_type="member_deflections", load_cases=["1"],
              limit=360, filters={"member": "5,6"})
    assert out["summary"]["count_over_limit"] == 2


def test_plate_results(analysed):
    app, _ = analysed
    app.plates = {1: [1, 2, 4, 3], 2: [3, 4, 6, 5]}
    app.plate_thickness_props = {1: [0.25] * 4}
    app.plate_thickness = {1: 1, 2: 1}
    out = run(server.query_results_table, result_type="plate_forces", load_cases_or_combos=["1"],
              filters={"plate": "2"})
    assert out["status"] == "ok", out
    row = out["rows"][0]
    assert row["MY"] == pytest.approx(-4.0) and row["QX"] == pytest.approx(0.2 * 0.25)
    assert out["column_units"]["MX"] == "kN-m/m"
    out = run(server.get_analysis_summary, result_type="plate_stresses", load_cases=["1", "2"],
              limit=250)
    assert out["summary"]["peak_von_mises"]["value"] == pytest.approx(400.0)
    assert out["summary"]["plates_over_limit"] == [2]


def test_mode_shapes_and_load_listing(analysed):
    app, _ = analysed
    out = run(server.query_results_table, result_type="mode_shapes",
              filters={"mode": "1", "node": "5,3"})
    assert out["status"] == "ok", out
    assert {r["node"]: r["DX"] for r in out["rows"]} == {5: 1.0, 3: 0.5}

    app.loads.append({"kind": "udl", "case": 2, "entity": 5, "direction": 5, "w": -10.0,
                      "d": [0.0, 0.0, 0.0]})
    out = run(server.query_results_table, result_type="load_listing",
              load_cases_or_combos=["LIVE"], filters={"member": "5"})
    assert out["status"] == "ok", out
    assert out["rows"][0]["kind"] == "uniform" and out["rows"][0]["value"] == -10.0


def test_csv_export(analysed, tmp_path):
    out = run(server.query_results_table, result_type="node_displacements", max_rows=2)
    assert out["truncated"] and os.path.isfile(out["csv_file"])
    with open(out["csv_file"], encoding="utf-8") as fh:
        assert len(fh.read().strip().splitlines()) == out["total_rows"] + 1
    out = run(server.query_results_table, result_type="node_displacements", max_rows=2,
              export_csv="never")
    assert "csv_file" not in out


def test_every_summary_is_json_native(analysed):
    import json
    app, _ = analysed
    app.plates = {1: [1, 2, 4, 3], 2: [3, 4, 6, 5]}
    app.plate_thickness_props = {1: [0.25] * 4}
    app.plate_thickness = {1: 1, 2: 1}
    for result_type in server._SUMMARY_TYPES:
        out = run(server.get_analysis_summary, result_type=result_type, limit=100)
        assert out["status"] == "ok", (result_type, out)
        json.dumps(out)                          # numpy scalars would raise here
