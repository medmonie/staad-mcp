"""
phase2_test.py  (roadmap Phase 2 exit gate)
===========================================

Gate: a rectangular tank - base raft, four walls, 0.5 m mesh - built in under 10 tool calls,
with hydrostatic pressure on the walls and pinned supports under the raft; the analysis
completes without errors.

Tank (kN, m): 40 m along X, 8 m along Z, walls 3.5 m high (Y up), raft 0.6 m and walls
0.3 m thick, concrete C30 (E 30 GPa, nu 0.2, 25 kN/m3). Water 10 kN/m3 up to the wall top.

After the gate, the same model checks equilibrium of the plate loads:
- HYDRO on all walls is self-balancing: the horizontal reactions sum to zero.
- 10 kN/m2 uniform on the south wall (z = 0) pushed outward: sum FZ = 10 x 40 x 3.5 = 1400 kN.
- hydrostatic on the south wall only: sum FZ = 10 x 3.5^2 / 2 x 40 = 2450 kN.
The tank is long (40 m = 11 H) so that its mid-length acts as a cantilever for Phase 3.
A second model exercises generate_frame_grid, groups, selection, splitting, merging,
deleting and topology queries, and checks its self-weight against a hand sum.
"""

from __future__ import annotations

import faulthandler
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from harness import (WORK_DIR, Run, clean_work_folder, in_work,  # noqa: E402
                     write_bench_section)

STAMP = time.strftime("%Y%m%d_%H%M%S")
TANK = os.path.join(WORK_DIR, f"phase2_tank_{STAMP}.std")
GRID = os.path.join(WORK_DIR, f"phase2_grid_{STAMP}.std")
L, B, H, MESH = 40.0, 8.0, 3.5, 0.5
GAMMA_W = 10.0
CENTRE = [L / 2, H / 2, B / 2]

r = Run("phase2")


def sum_reactions(case: str) -> dict[str, float] | None:
    out = r.tool("query_results_table", result_type="support_reactions",
                 load_cases_or_combos=[case], filters={"units": "kN_m"}, max_rows=1,
                 export_csv="never")
    if out.get("status") != "ok":
        return None
    out = r.tool("get_analysis_summary", result_type="support_reactions", load_cases=[case],
                 units="kN_m")
    if out.get("status") != "ok":
        return None
    row = out["summary"]["totals_per_load_case"][0]
    return {"FX": row["sum_FX"], "FY": row["sum_FY"], "FZ": row["sum_FZ"]}


def tank() -> None:
    calls = 0

    def call(tool_name, /, **kw):
        nonlocal calls
        calls += 1
        return r.tool(tool_name, **kw)

    current = r.tool("get_model_status").get("model_file") or ""
    out = call("new_model", file_path=TANK, units="kN_m",
               job_info={"job_name": "MCP Phase 2 gate - tank", "engineer": "Claude"},
               if_model_open="switch_without_saving" if in_work(current) else "refuse")
    if not r.check("tank: new_model", out.get("status") == "ok", str(out.get("error", ""))):
        raise SystemExit(1)
    out = call("define_material", name="C30", elasticity=3.0e7, poisson=0.2, density=25.0,
               thermal_coefficient=1.0e-5, damping=0.05)
    r.check("tank: material", out.get("status") == "ok", str(out.get("error", "")))
    raft = call("create_plates", max_items=5000, regions=[{"corners": [[0, 0, 0], [L, 0, 0], [L, 0, B], [0, 0, B]],
                                           "mesh_size": MESH, "name": "raft"}],
                thickness=0.6, material_name="C30", group="RAFT")
    r.check("tank: raft 80 x 16 plates", raft.get("plate_count") == 1280, str(raft.get("error", "")))
    walls = call("create_plates", regions=[
        {"corners": [[0, 0, 0], [L, 0, 0], [L, H, 0], [0, H, 0]], "mesh_size": MESH, "name": "south"},
        {"corners": [[0, 0, B], [L, 0, B], [L, H, B], [0, H, B]], "mesh_size": MESH, "name": "north"},
        {"corners": [[0, 0, 0], [0, 0, B], [0, H, B], [0, H, 0]], "mesh_size": MESH, "name": "west"},
        {"corners": [[L, 0, 0], [L, 0, B], [L, H, B], [L, H, 0]], "mesh_size": MESH, "name": "east"}],
        thickness=0.3, material_name="C30", group="WALLS")
    r.check("tank: walls 1344 plates sharing the raft edge nodes",
            walls.get("plate_count") == 1344 and walls.get("nodes_created") == 1344,
            f"{walls.get('plate_count')} plates, {walls.get('nodes_created')} new nodes")
    raft_nodes = raft["regions"][0]["nodes"] if raft.get("status") == "ok" else ""
    out = call("assign_supports", node_ids=[raft_nodes], support_type="pinned")
    r.check("tank: pinned supports under the raft (1377 nodes)",
            out.get("status") == "ok" and out.get("node_count") == 1377,
            str(out.get("error", "")))
    out = call("define_load_case", title="HYDRO", load_type="fluids")
    r.check("tank: load case", out.get("status") == "ok")
    out = call("assign_plate_pressure", load_case="HYDRO", group="WALLS", mode="hydrostatic",
               fluid_unit_weight=GAMMA_W, free_surface=H, push_away_from=CENTRE)
    r.check("tank: hydrostatic pressure on the walls", out.get("status") == "ok",
            str(out.get("error", "")))
    out = call("run_analysis", add_perform_analysis_if_missing=True)
    status = out.get("analysis_status") or {}
    r.check("GATE: tank analysis completes without errors",
            out.get("status") == "ok" and out.get("outcome") == "completed"
            and status.get("errors") == 0, str(status))
    r.check(f"GATE: tank built and analysed in {calls} tool calls (< 10)", calls < 10)

    # ---- equilibrium of plate loads
    hydro = sum_reactions("HYDRO")
    if r.check("HYDRO reactions read", hydro is not None):
        r.check("HYDRO self-balancing: |sum FX| and |sum FZ| < 0.5 kN",
                abs(hydro["FX"]) < 0.5 and abs(hydro["FZ"]) < 0.5, str(hydro))
    south = [p for p in walls["regions"] if p["name"] == "south"][0]["plates"] \
        if walls.get("status") == "ok" else ""
    out = r.tool("define_load_case", title="SOUTH UNIFORM", load_type="fluids",
                 confirm_invalidate_results=True)
    out = r.tool("assign_plate_pressure", load_case="SOUTH UNIFORM", plate_ids=[south],
                 pressure=10.0, push_away_from=CENTRE, confirm_invalidate_results=True)
    r.check("uniform pressure read back on every plate",
            out.get("status") == "ok" and out.get("read_back") == "ok", str(out.get("error", "")))
    r.tool("define_load_case", title="SOUTH HYDRO", load_type="fluids",
           confirm_invalidate_results=True)
    out = r.tool("assign_plate_pressure", load_case="SOUTH HYDRO", plate_ids=[south],
                 mode="hydrostatic", fluid_unit_weight=GAMMA_W, free_surface=H,
                 push_away_from=CENTRE, confirm_invalidate_results=True)
    r.check("south-wall hydrostatic applied", out.get("status") == "ok")
    r.tool("run_analysis", confirm_overwrite_results=True)
    uni = sum_reactions("SOUTH UNIFORM")
    r.bench("Tank: 10 kN/m2 on the south wall, sum FZ (kN)", 10 * L * H,
            uni["FZ"] if uni else None, 0.005)
    hyd = sum_reactions("SOUTH HYDRO")
    r.bench("Tank: hydrostatic on the south wall, sum FZ (kN)", GAMMA_W * H ** 2 / 2 * L,
            hyd["FZ"] if hyd else None, 0.005)
    out = r.tool("inspect_topology", query="free_plate_edges", max_items=5)
    r.check("free plate edges are only the wall tops (2 x (40 + 8) / 0.5 = 192)",
            out.get("free_edges") == 192, str(out.get("free_edges")))
    out = r.tool("list_definitions", max_items=10)
    plates = out.get("plates", {})
    r.check("list_definitions: 2624 plates in two thickness groups",
            plates.get("count") == 2624 and len(plates.get("thickness_groups", [])) == 2,
            str(plates))
    r.check("list_definitions: plate groups _RAFT and _WALLS",
            set(out.get("groups", {}).get("plate", [])) >= {"_RAFT", "_WALLS"})
    r.tool("open_or_save_model", action="save")


def grid() -> None:
    out = r.tool("new_model", file_path=GRID, units="kN_m", if_model_open="switch_without_saving")
    if not r.check("grid: new_model", out.get("status") == "ok"):
        return
    r.tool("define_material", name="S275", elasticity=2.05e8, poisson=0.3, density=77.0,
           thermal_coefficient=1.2e-5, damping=0.03)
    out = r.tool("generate_frame_grid", x_spacings=[6, 6], storey_heights=[4, 3.5], z_spacings=[5],
                 column_section="HE200B", beam_section="IPE300", section_table="European",
                 material_name="S275", base_support="fixed")
    r.check("grid: 18 nodes, 26 members, groups", out.get("status") == "ok"
            and out.get("nodes") == 18 and out.get("member_count") == 26
            and out.get("groups", {}).get("COLUMNS", {}).get("count") == 12,
            str(out.get("error") or out.get("groups")))
    out = r.tool("manage_groups", action="members", name="BEAMS_X")
    beams_x = out.get("entities", "")
    r.check("grid: group _BEAMS_X has 8 members", out.get("count") == 8, str(out))
    out = r.tool("set_selection", entity_type="member", ids=[beams_x])
    sel = r.tool("get_selection")
    r.check("grid: selection set and read back",
            out.get("status") == "ok" and sel.get("selection", {}).get("members", {}).get("count") == 8)
    r.tool("set_selection", entity_type="member", mode="clear")
    first_beam = int(beams_x.split()[0])
    out = r.tool("inspect_topology", query="members_at_node", ids=[13])
    r.check("grid: members at a top-corner node", out.get("status") == "ok"
            and len(out.get("items", [{}])[0].get("members", [])) == 3, str(out.get("items")))
    out = r.tool("edit_geometry", action="split_member_equal", ids=[first_beam], parts=2)
    r.check("grid: split a beam into 2 equal parts", out.get("status") == "ok"
            and len(out.get("new_members", [])) == 1, str(out.get("error", "")))
    second = int(beams_x.split()[-1]) if len(beams_x.split()) > 1 else first_beam + 1
    out = r.tool("edit_geometry", action="split_member", ids=[second], distances=[1.5])
    r.check("grid: split a beam at 1.5 m", out.get("status") == "ok"
            and len(out.get("new_members", [])) == 1, str(out.get("error", "")))
    out = r.tool("create_nodes", coordinates=[[0, 4, 0.0004]], reuse_existing=False)
    r.check("grid: AddNode within STAAD's tolerance reuses the node and says so",
            out.get("created") == 0 and "never creates a duplicate" in " ".join(out.get("warnings", [])))
    out = r.tool("create_members", point_pairs=[[[0, 0, 0], [6, 4, 0]]], section_name="IPE300",
                 section_table="European", material_name="S275")
    brace = (out.get("member_ids") or [None])[0]
    r.check("grid: brace created by point pair", out.get("status") == "ok" and brace,
            str(out.get("error", "")))
    out = r.tool("edit_geometry", action="delete_members", ids=[brace])
    r.check("grid: brace deleted", out.get("status") == "ok")
    out = r.tool("inspect_topology", query="orphan_nodes")
    r.check("grid: no orphan nodes", out.get("count") == 0, str(out))
    r.tool("define_load_case", title="DEAD", load_type="dead")
    r.tool("add_self_weight", load_case="DEAD")
    out = r.tool("check_stability", add_perform_analysis_if_missing=True)
    r.check("grid: stable", out.get("status") == "ok" and out.get("stable") is True,
            str(out.get("unstable_nodes")))
    weight = (6 * 4.0 + 6 * 3.5) * 78.1e-4 * 77.0 + (8 * 6.0 + 6 * 5.0) * 53.8e-4 * 77.0
    totals = sum_reactions("DEAD")
    r.bench("Grid: self-weight, sum FY (kN)", weight, totals["FY"] if totals else None, 0.005)
    r.tool("open_or_save_model", action="save")


DUPLICATES = """STAAD SPACE
START JOB INFORMATION
ENGINEER DATE 07-Dec-26
END JOB INFORMATION
INPUT WIDTH 79
UNIT METER KN
JOINT COORDINATES
1 0 0 0; 2 0 3 0; 3 0 3 0; 4 6 3 0; 5 6 0 0;
MEMBER INCIDENCES
1 1 2; 2 3 4; 3 4 5;
FINISH
"""


def duplicates() -> None:
    """A model with two coincident nodes (2 and 3) can only come from a file; merge them."""
    path = os.path.join(WORK_DIR, f"phase2_dup_{STAMP}.std")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(DUPLICATES)
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    if not r.check("dup: model with coincident nodes 2 and 3 opened", out.get("status") == "ok"):
        return
    out = r.tool("inspect_topology", query="duplicate_nodes")
    r.check("dup: one cluster [2, 3] found", out.get("clusters") == [[2, 3]], str(out.get("clusters")))
    out = r.tool("edit_geometry", action="merge_duplicate_nodes")
    r.check("dup: merged into node 2", out.get("status") == "ok"
            and out.get("merges") == [{"kept": 2, "removed": [3]}], str(out.get("error") or out))
    out = r.tool("inspect_topology", query="members_at_node", ids=[2])
    r.check("dup: node 2 now joins members 1 and 2",
            (out.get("items") or [{}])[0].get("members") == [1, 2], str(out.get("items")))
    r.tool("open_or_save_model", action="save")


def main() -> int:
    fault = open(os.path.join(HERE, "phase2_fault.txt"), "w", encoding="utf-8")
    faulthandler.enable(fault, all_threads=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("phase2_tank_", "phase2_grid_", "phase2_dup_"))
    r.log(f"Phase 2 live test - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    import tools_impl as server
    try:
        tank()
        grid()
        duplicates()
    except SystemExit:
        pass
    except Exception:                            # noqa: BLE001
        import traceback
        r.check("no unexpected exception", False, traceback.format_exc())
    finally:
        server.get_bridge().close()
        write_bench_section(
            "phase2", "Phase 2: tank and frame grid",
            f"Run {time.strftime('%Y-%m-%d %H:%M')} on {os.path.basename(TANK)} and "
            f"{os.path.basename(GRID)}. Plate-load equilibrium and a self-weight sum "
            "(HE200B 78.1 cm2, IPE300 53.8 cm2, 77 kN/m3).", r.bench_rows)
    return r.finish("PHASE 2 TEST")


if __name__ == "__main__":
    sys.exit(main())
