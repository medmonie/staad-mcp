"""
phase3b_test.py  (roadmap Phase 3B exit gate)
=============================================

Gate: a free-standing wall strip, 16 m long and 3.5 m high, 0.25 m mesh (896 plates), fixed base,
hydrostatic load gamma = 10 kN/m3 up to the top (the exact cantilever of Phase 3):
* plate_line_resultants along the base line (sum of the base-row plates' nodal forces): moment
  about the line gamma H^3 / 6 x 16 = 1143.3 kN-m and base shear FZ gamma H^2 / 2 x 16 = 980 kN,
  within 1 %;
* plate_corner_forces (plate nodal forces, global axes): summed over the two base plates at the
  mid-length base node, MX = gamma H^3 / 6 x mesh = 17.87 kN-m within 2 % (equal to that support's
  reaction moment);
* static_check: the load case is in equilibrium (residual under 0.1 %).
On the Phase 1 frame: member_displacements end rows equal the node displacements, and the section
displacement of rafter R1 (member 4, LIVE 10 kN/m, 6 m, IPE300) at mid-span is 5wL^4 / 384EI =
9.85 mm within 2 %.
"""
from __future__ import annotations

import faulthandler
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
from harness import WORK_DIR, Run, clean_work_folder, latest, write_bench_section  # noqa: E402

STAMP = time.strftime("%Y%m%d_%H%M%S")
STRIP = os.path.join(WORK_DIR, f"phase3b_strip_{STAMP}.std")
FRAME = os.path.join(WORK_DIR, f"phase3b_frame_{STAMP}.std")
r = Run("phase3b")
H, GAMMA_W, LENGTH, MESH = 3.5, 10.0, 16.0, 0.25
E, IZ_IPE300 = 2.05e8, 8356e-8


def strip() -> None:
    out = r.tool("new_model", file_path=STRIP, units="kN_m", if_model_open="switch_without_saving")
    if not r.check("strip: new model", out.get("status") == "ok"):
        return
    r.tool("define_material", name="C30", elasticity=3.0e7, poisson=0.2, density=25.0)
    wall = r.tool("create_plates", regions=[{"corners": [[0, 0, 0], [LENGTH, 0, 0], [LENGTH, H, 0],
                                                         [0, H, 0]], "mesh_size": MESH}],
                  thickness=0.3, material_name="C30")
    n = round(LENGTH / MESH) * round(H / MESH)
    if not r.check(f"strip: {n} plates", wall.get("plate_count") == n, str(wall.get("error"))):
        return
    base_nodes = wall["regions"][0]["edge_AB_nodes"]
    r.tool("assign_supports", node_ids=base_nodes, support_type="fixed")
    r.tool("define_load_case", title="HYDRO", load_type="fluids")
    r.tool("assign_plate_pressure", load_case="HYDRO", plate_ids=[wall["plate_ids"]],
           mode="hydrostatic", fluid_unit_weight=GAMMA_W, free_surface=H,
           push_away_from=[LENGTH / 2, H / 2, 1])
    out = r.tool("run_analysis", add_perform_analysis_if_missing=True)
    if not r.check("strip: analysis completed", out.get("outcome") == "completed"):
        return

    out = r.tool("query_results_table", result_type="static_check", load_cases_or_combos=["HYDRO"])
    row = (out.get("rows") or [{}])[0]
    r.check("GATE static_check: HYDRO in equilibrium (residual < 0.1 %)",
            out.get("status") == "ok" and row.get("residual_pct", 99) < 0.1, str(out.get("error", row)))
    r.bench("static_check: applied |FZ| = gamma H^2 / 2 x L (kN)", GAMMA_W * H ** 2 / 2 * LENGTH,
            abs(row["applied_FZ"]) if "applied_FZ" in row else None, 0.005)

    from staad_bridge import parse_id_list
    plates = parse_id_list(wall["plate_ids"], "plate")
    bridge = __import__("tools_impl").get_bridge()
    to_m = bridge.submit("_base_system").result().metres_per_length
    base_row, mid_plate = [], None
    for plate in plates:
        _, centroid, _ = bridge.submit("_plate_geometry", plate).result()
        x, y, _z = (c * to_m for c in centroid)
        if abs(y - MESH / 2) < 1e-3:
            base_row.append(plate)
            if abs(x - (LENGTH / 2 - MESH / 2)) < 1e-3:
                mid_plate = plate
    r.check(f"strip: base row of {round(LENGTH / MESH)} plates located",
            len(base_row) == round(LENGTH / MESH) and mid_plate is not None, str(len(base_row)))

    out = r.tool("query_results_table", result_type="plate_line_resultants",
                 load_cases_or_combos=["HYDRO"],
                 filters={"plate": ",".join(map(str, base_row)), "start_node": str(base_nodes[0]),
                          "end_node": str(base_nodes[-1]), "units": "kN_m"})
    row = (out.get("rows") or [None])[0]
    r.check("plate_line_resultants answered", out.get("status") == "ok", str(out.get("error")))
    r.log(f"line resultant notes: {out.get('notes')}")
    if row:
        moment = abs(row["M_about_line"])
        shear = abs(row["FZ"])
        r.log(f"line resultant row: {row}")
        r.bench("GATE Wall strip base line: total moment (kN-m)", GAMMA_W * H ** 3 / 6 * LENGTH,
                moment, 0.01)
        r.bench("GATE Wall strip base line: total shear (kN)", GAMMA_W * H ** 2 / 2 * LENGTH,
                shear, 0.01)
        r.bench("Wall strip base line length (m)", LENGTH, row.get("line_length"), 1e-6)
        r.bench("Wall strip base line: moment per metre (kN-m/m)", GAMMA_W * H ** 3 / 6,
                abs(row["M_about_line_per_length"]), 0.01)
    else:
        r.bench("GATE Wall strip base line: total moment (kN-m)", GAMMA_W * H ** 3 / 6 * LENGTH,
                None, 0.01)

    if mid_plate is not None:
        out = r.tool("query_results_table", result_type="plate_corner_forces",
                     load_cases_or_combos=["HYDRO"],
                     filters={"plate": str(mid_plate), "node": ",".join(map(str, base_nodes)),
                              "units": "kN_m"})
        r.check("plate_corner_forces answered", out.get("status") == "ok", str(out.get("error")))
        r.log(f"corner notes: {out.get('notes')}")
        rows = out.get("rows", [])
        r.check("two base corners returned", len(rows) == 2, str([x.get("node") for x in rows]))
        mid_node = base_nodes[len(base_nodes) // 2]
        out = r.tool("query_results_table", result_type="plate_corner_forces",
                     load_cases_or_combos=["HYDRO"],
                     filters={"plate": ",".join(map(str, base_row)), "node": str(mid_node),
                              "units": "kN_m"})
        rows = out.get("rows", [])
        r.log(f"corner rows at node {mid_node}: {rows}")
        r.check("two plates meet at the mid base node", len(rows) == 2, str(len(rows)))
        node_mx = abs(sum(x["MX"] for x in rows)) if rows else None
        r.bench("GATE Wall strip: plate nodal moment at a mid base node (kN-m)",
                GAMMA_W * H ** 3 / 6 * MESH, node_mx, 0.02)
        reac = r.tool("query_results_table", result_type="support_reactions",
                      load_cases_or_combos=["HYDRO"], filters={"node": str(mid_node),
                                                               "units": "kN_m"})
        rr = (reac.get("rows") or [{}])[0]
        r.bench("Wall strip: support reaction MX at that node (kN-m)", GAMMA_W * H ** 3 / 6 * MESH,
                abs(rr.get("MX", 0.0)) if rr else None, 0.02)


def frame() -> None:
    src = latest("phase1_")
    if not r.check("Phase 1 frame model found", bool(src)):
        return
    shutil.copyfile(src, FRAME)
    out = r.tool("open_or_save_model", action="open", file_path=FRAME,
                 if_model_open="switch_without_saving")
    if not r.check("frame opened", out.get("status") == "ok"):
        return
    r.tool("run_analysis", confirm_overwrite_results=True, add_perform_analysis_if_missing=True)
    disp = r.tool("query_results_table", result_type="member_displacements",
                  load_cases_or_combos=["LIVE"], filters={"member": "4", "stations": "3",
                                                          "units": "kN_mm"})
    r.check("member_displacements answered", disp.get("status") == "ok", str(disp.get("error")))
    rows = disp.get("rows", [])
    ends = {x["position"]: x for x in rows if x["position"] in ("start", "end")}
    nodes = r.tool("query_results_table", result_type="node_displacements",
                   load_cases_or_combos=["LIVE"], filters={"units": "kN_mm"}, max_rows=500)
    by_node = {x["node"]: x for x in nodes.get("rows", [])}
    incidence = __import__("tools_impl").get_bridge().submit("_member_incidence", 4).result()
    same = all(abs(ends[p][c] - by_node[n][c]) < 1e-6 for p, n in zip(("start", "end"), incidence)
               for c in ("DX", "DY", "DZ")) if len(ends) == 2 else False
    r.check("GATE member end displacements equal the node displacements", same,
            str({p: {c: ends[p].get(c) for c in ("DX", "DY", "DZ")} for p in ends}))
    mid = next((x for x in rows if x["position"] == "0.5 L"), None)
    r.bench("GATE Frame R1 LIVE section displacement at mid-span (mm)",
            5 * 10 * 6 ** 4 / (384 * E * IZ_IPE300) * 1000,
            abs(mid.get("local_dy")) if mid and mid.get("local_dy") is not None else None, 0.02)


def main() -> int:
    faulthandler.enable(open(os.path.join(HERE, "phase3b_fault.txt"), "w"))
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("phase3b_",))
    r.log(f"Phase 3B exit gate - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    for step in (strip, frame):
        try:
            step()
        except Exception:                               # noqa: BLE001
            import traceback
            r.check(f"{step.__name__} ran", False, traceback.format_exc())
    write_bench_section("phase3b", "Phase 3B: results through the full API",
                        f"Run {time.strftime('%Y-%m-%d %H:%M')}. Wall strip 16 x 3.5 m, 0.25 m mesh, "
                        "fixed base, hydrostatic gamma 10 kN/m3; Phase 1 frame rafter R1.",
                        r.bench_rows)
    return r.finish("PHASE 3B TEST")


if __name__ == "__main__":
    sys.exit(main())
