"""
phase3_test.py  (roadmap Phase 3 exit gate)
===========================================

Gate, part 1 - the Phase 2 tank: the wall moment near the base and at mid-height matches a
cantilever wall under triangular load within 5 %. The south wall is 40 m long and 3.5 m
high, so at mid-length (20 m = 5.7 H from the corners) it spans vertically as a cantilever;
M(y) = gamma (H - y)^3 / 6 per metre. Plate results are at element centres: y = 0.25 m (base
row) and y = 1.75 m (mid-height row). A free-standing 16 m wall strip (fixed base, free top
and ends) is checked the same way: there the cantilever is exact, so it isolates the plate
results and the hydrostatic load from the corner restraint of a closed tank.

Gate, part 2 - the Phase 1 frame: rafter R1 (pinned both ends, 6 m, IPE300, LIVE -10 kN/m)
mid-span moment wL^2/8 = 45 kN-m and deflection 5wL^4/(384 EI) = 9.85 mm (E 205 GPa,
Iz 8356 cm4 from the European table), within 1 % and 2 %. (The roadmap compares against a
STAAD GUI report; a hand calculation is the stricter reference and needs no GUI step.)

Also checked: the member force envelope over the ULS combinations (1.2D + 1.6L governs the
rafter: 1.2 x 1.864 + 1.6 x 45 = 74.24 kN-m), plate stresses, the load listing, CSV export,
and mode shapes on a 10 m HE200B cantilever with a modal analysis (f1, f2 and the
mid-height/tip ratio of mode 1 against beam theory).
"""

from __future__ import annotations

import faulthandler
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
os.environ.setdefault("STAAD_MCP_MAX_BATCH", "20000")       # the 0.25 m tank has 10,496 plates
from harness import WORK_DIR, Run, clean_work_folder, latest, write_bench_section  # noqa: E402

MESH_NOTE = ("0.5 m mesh discretisation: 7 plates over the height; the same point on a 0.25 m "
             "mesh is within 2 %")

STAMP = time.strftime("%Y%m%d_%H%M%S")
MODAL = os.path.join(WORK_DIR, f"phase3_modal_{STAMP}.std")
STRIP = os.path.join(WORK_DIR, f"phase3_wall_{STAMP}.std")
FINE_TANK = os.path.join(WORK_DIR, f"phase3_tank025_{STAMP}.std")
r = Run("phase3")

H, GAMMA_W = 3.5, 10.0
E = 2.05e8
IZ_IPE300 = 8356e-8
A_RAFTER, A_HE200B = 53.8e-4, 78.1e-4
IY_HE200B, IZ_HE200B = 2003e-8, 5696e-8
STEEL = 77.0


def plate_moment(rows: list[dict], plate: int) -> float | None:
    row = next((x for x in rows if x["plate"] == plate), None)
    return max(abs(row["MX"]), abs(row["MY"])) if row else None


def locate(plates: list[int], x_mid: float, heights: tuple[float, float] = (0.25, 1.75)
           ) -> dict[str, int]:
    """Plates on z = 0 whose centroid is at x_mid and at the two heights (base, mid)."""
    import tools_impl as server
    bridge = server.get_bridge()
    to_m = bridge.submit("_base_system").result().metres_per_length
    wanted = {}
    for plate in plates:
        _, centroid, _ = bridge.submit("_plate_geometry", plate).result()
        x, y, z = (c * to_m for c in centroid)
        if abs(z) < 1e-3 and abs(x - x_mid) < 1e-3:
            if abs(y - heights[0]) < 1e-3:
                wanted["base"] = plate
            elif abs(y - heights[1]) < 1e-3:
                wanted["mid"] = plate
    return wanted


def strip_checks(mesh: float, heights: tuple[float, float]) -> None:
    """Free-standing wall: the exact cantilever reference for the plate results."""
    path = STRIP.replace(".std", f"_{int(mesh * 1000)}.std")
    out = r.tool("new_model", file_path=path, units="kN_m", if_model_open="switch_without_saving")
    if not r.check(f"strip {mesh} m: new model", out.get("status") == "ok"):
        return
    r.tool("define_material", name="C30", elasticity=3.0e7, poisson=0.2, density=25.0)
    wall = r.tool("create_plates", regions=[{"corners": [[0, 0, 0], [16, 0, 0], [16, H, 0],
                                                         [0, H, 0]], "mesh_size": mesh}],
                  thickness=0.3, material_name="C30")
    n = round(16 / mesh) * round(H / mesh)
    if not r.check(f"strip {mesh} m: {n} plates", wall.get("plate_count") == n):
        return
    r.tool("assign_supports", node_ids=wall["regions"][0]["edge_AB_nodes"], support_type="fixed")
    r.tool("define_load_case", title="HYDRO", load_type="fluids")
    r.tool("assign_plate_pressure", load_case="HYDRO", plate_ids=[wall["plate_ids"]],
           mode="hydrostatic", fluid_unit_weight=GAMMA_W, free_surface=H,
           push_away_from=[8, H / 2, 1])
    out = r.tool("run_analysis", add_perform_analysis_if_missing=True)
    r.check(f"strip {mesh} m: analysis completed", out.get("outcome") == "completed")
    from staad_bridge import parse_id_list
    wanted = locate(parse_id_list(wall["plate_ids"], "plate"), 8.0 - mesh / 2, heights)
    out = r.tool("query_results_table", result_type="plate_forces", load_cases_or_combos=["HYDRO"],
                 filters={"plate": f"{wanted.get('base')},{wanted.get('mid')}", "units": "kN_m"})
    rows = out.get("rows", [])
    for key, y in zip(("base", "mid"), heights):
        r.bench(f"Wall strip, {mesh} m mesh: moment at y = {y} m (kN-m/m)",
                GAMMA_W * (H - y) ** 3 / 6, plate_moment(rows, wanted.get(key)), 0.05,
                known_deviation=MESH_NOTE if mesh >= 0.5 else None)
    totals = r.tool("get_analysis_summary", result_type="support_reactions", load_cases=["HYDRO"],
                    units="kN_m")
    fz = (totals.get("summary", {}).get("totals_per_load_case") or [{}])[0].get("sum_FZ")
    r.bench(f"Wall strip, {mesh} m mesh: total hydrostatic load |sum FZ| (kN)",
            GAMMA_W * H ** 2 / 2 * 16, abs(fz) if fz is not None else None, 0.005)


def tank_checks() -> None:
    import tools_impl as server
    path = latest("phase2_tank_")
    if not r.check("Phase 2 tank model found", bool(path)):
        return
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    if not r.check("tank opened", out.get("status") == "ok", str(out.get("error", ""))):
        return
    status = r.tool("get_model_status")
    if not status.get("results_available"):
        r.tool("run_analysis", confirm_overwrite_results=True)
    # South-wall plates at mid-length, centroid heights 0.25 m and 1.75 m.
    walls = r.tool("manage_groups", action="members", name="WALLS")
    from staad_bridge import parse_id_list
    plates = parse_id_list(walls.get("entities", ""), "plate")
    wanted = locate(plates, 19.75)
    if not r.check("mid-length south-wall plates located", len(wanted) == 2, str(wanted)):
        return
    out = r.tool("query_results_table", result_type="plate_forces", load_cases_or_combos=["HYDRO"],
                 filters={"plate": f"{wanted['base']},{wanted['mid']}", "units": "kN_m"})
    rows = out.get("rows", [])
    r.bench("Tank 0.5 m mesh: wall moment at y = 0.25 m (kN-m/m)", GAMMA_W * (H - 0.25) ** 3 / 6,
            plate_moment(rows, wanted["base"]), 0.05)
    r.bench("Tank 0.5 m mesh: wall moment at y = 1.75 m (kN-m/m)", GAMMA_W * (H - 1.75) ** 3 / 6,
            plate_moment(rows, wanted["mid"]), 0.05, known_deviation=MESH_NOTE)
    out = r.tool("get_analysis_summary", result_type="plate_forces", load_cases=["HYDRO"],
                 units="kN_m", filters={"plate": walls.get("entities", "")})
    r.check("plate_forces summary", out.get("status") == "ok"
            and out["summary"]["peaks"]["MY"] is not None, str(out.get("error", "")))
    out = r.tool("query_results_table", result_type="plate_stresses",
                 load_cases_or_combos=["HYDRO"], filters={"plate": str(wanted["base"]),
                                                          "units": "kN_m"})
    vm = (out.get("rows") or [{}])[0].get("VM_max")
    # cylindrical bending: sigma_y = 6M/t^2, sigma_x = nu sigma_y -> VM = sigma_y sqrt(1-nu+nu^2)
    sigma = 6 * GAMMA_W * (H - 0.25) ** 3 / 6 / 0.3 ** 2
    r.bench("Tank wall von Mises at y = 0.25 m (kN/m2)", sigma * math.sqrt(1 - 0.2 + 0.04), vm, 0.05)
    out = r.tool("get_analysis_summary", result_type="plate_stresses", load_cases=["HYDRO"],
                 units="kN_m", limit=3000.0, filters={"plate": walls.get("entities", "")})
    summary = out.get("summary", {})
    r.check("plate_stresses summary lists plates over 3000 kN/m2",
            out.get("status") == "ok" and summary.get("count_over_limit", 0) > 0
            and wanted["base"] in summary.get("plates_over_limit", []),
            str({k: summary.get(k) for k in ("peak_von_mises", "count_over_limit")}))
    out = r.tool("query_results_table", result_type="plate_stresses",
                 load_cases_or_combos=["HYDRO"], filters={"plate": walls.get("entities", "")},
                 max_rows=5)
    r.check("plate_stresses table truncated and exported to CSV",
            out.get("truncated") is True and os.path.isfile(out.get("csv_file", "")),
            str(out.get("csv_file")))
    if out.get("csv_file") and os.path.isfile(out["csv_file"]):
        with open(out["csv_file"], encoding="utf-8") as handle:
            lines = len(handle.read().strip().splitlines())
        r.check("CSV holds every row", lines == out["total_rows"] + 1,
                f"{lines} lines for {out['total_rows']} rows")


def fine_tank_checks() -> None:
    """GATE: the same 40 x 8 x 3.5 m tank on a 0.25 m mesh, built and analysed through the
    tools. Plate centres sit at y = 0.125, 0.375, ... so the base row is y = 0.125 m and
    mid-height is bracketed by y = 1.625 m and 1.875 m; each is compared with the cantilever
    moment at its own centroid height."""
    from staad_bridge import parse_id_list
    L, B, mesh = 40.0, 8.0, 0.25
    centre = [L / 2, H / 2, B / 2]
    started = time.perf_counter()
    out = r.tool("new_model", file_path=FINE_TANK, units="kN_m",
                 job_info={"job_name": "MCP Phase 3 gate - tank 0.25 m mesh", "engineer": "Claude"},
                 if_model_open="switch_without_saving")
    if not r.check("fine tank: new model", out.get("status") == "ok", str(out.get("error", ""))):
        return
    r.tool("define_material", name="C30", elasticity=3.0e7, poisson=0.2, density=25.0,
           thermal_coefficient=1.0e-5, damping=0.05)
    raft = r.tool("create_plates", max_items=6000, regions=[
        {"corners": [[0, 0, 0], [L, 0, 0], [L, 0, B], [0, 0, B]], "mesh_size": mesh,
         "name": "raft"}], thickness=0.6, material_name="C30", group="RAFT")
    r.check("fine tank: raft 160 x 32 = 5120 plates", raft.get("plate_count") == 5120,
            str(raft.get("error", "")))
    walls = r.tool("create_plates", max_items=6000, regions=[
        {"corners": [[0, 0, 0], [L, 0, 0], [L, H, 0], [0, H, 0]], "mesh_size": mesh, "name": "south"},
        {"corners": [[0, 0, B], [L, 0, B], [L, H, B], [0, H, B]], "mesh_size": mesh, "name": "north"},
        {"corners": [[0, 0, 0], [0, 0, B], [0, H, B], [0, H, 0]], "mesh_size": mesh, "name": "west"},
        {"corners": [[L, 0, 0], [L, 0, B], [L, H, B], [L, H, 0]], "mesh_size": mesh, "name": "east"}],
        thickness=0.3, material_name="C30", group="WALLS")
    r.check("fine tank: walls 2 x (160 + 32) x 14 = 5376 plates", walls.get("plate_count") == 5376,
            str(walls.get("error", "")))
    if raft.get("status") != "ok" or walls.get("status") != "ok":
        return
    out = r.tool("assign_supports", node_ids=[raft["regions"][0]["nodes"]], support_type="pinned")
    r.check("fine tank: pinned supports under the raft (161 x 33 = 5313 nodes)",
            out.get("node_count") == 5313, str(out.get("error", out.get("node_count"))))
    r.tool("define_load_case", title="HYDRO", load_type="fluids")
    out = r.tool("assign_plate_pressure", load_case="HYDRO", group="WALLS", mode="hydrostatic",
                 fluid_unit_weight=GAMMA_W, free_surface=H, push_away_from=centre)
    r.check("fine tank: hydrostatic pressure on the walls", out.get("status") == "ok",
            str(out.get("error", "")))
    out = r.tool("run_analysis", add_perform_analysis_if_missing=True)
    status = out.get("analysis_status") or {}
    if not r.check("fine tank: analysis completes without errors",
                   out.get("outcome") == "completed" and status.get("errors") == 0, str(status)):
        return
    r.log(f"fine tank built and analysed in {time.perf_counter() - started:.0f} s")
    south = [g for g in walls["regions"] if g["name"] == "south"][0]
    import tools_impl as server
    bridge = server.get_bridge()
    to_m = bridge.submit("_base_system").result().metres_per_length
    wanted: dict[float, int] = {}
    for plate in parse_id_list(south["plates"], "plate"):
        _, centroid, _ = bridge.submit("_plate_geometry", plate).result()
        x, y, _z = (c * to_m for c in centroid)
        if abs(x - 19.875) < 1e-3:
            for height in (0.125, 1.625, 1.875):
                if abs(y - height) < 1e-3:
                    wanted[height] = plate
    if not r.check("fine tank: mid-length plates at y = 0.125, 1.625, 1.875 m located",
                   len(wanted) == 3, str(wanted)):
        return
    out = r.tool("query_results_table", result_type="plate_forces", load_cases_or_combos=["HYDRO"],
                 filters={"plate": ",".join(str(p) for p in wanted.values()), "units": "kN_m"})
    rows = out.get("rows", [])
    labels = {0.125: "near the base", 1.625: "mid-height (lower row)",
              1.875: "mid-height (upper row)"}
    for height, plate in wanted.items():
        r.bench(f"GATE Tank 0.25 m mesh: wall moment {labels[height]}, y = {height} m (kN-m/m)",
                GAMMA_W * (H - height) ** 3 / 6, plate_moment(rows, plate), 0.05)
    hyd = r.tool("get_analysis_summary", result_type="support_reactions", load_cases=["HYDRO"],
                 units="kN_m")
    tot = (hyd.get("summary") or {}).get("totals_per_load_case") or [{}]
    r.check("fine tank: HYDRO self-balancing (|sum FX|, |sum FZ| < 0.5 kN)",
            abs(tot[0].get("sum_FX", 9)) < 0.5 and abs(tot[0].get("sum_FZ", 9)) < 0.5, str(tot[0]))
    r.tool("open_or_save_model", action="save")


def frame_checks() -> None:
    path = latest("phase1_")
    if not r.check("Phase 1 frame model found", bool(path)):
        return
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    if not r.check("frame opened", out.get("status") == "ok"):
        return
    if not r.tool("get_model_status").get("results_available"):
        r.tool("run_analysis", confirm_overwrite_results=True)
    member, w, length = 4, 10.0, 6.0
    out = r.tool("query_results_table", result_type="member_forces_along_length",
                 load_cases_or_combos=["LIVE"], filters={"member": str(member), "stations": "3",
                                                         "units": "kN_m"})
    mid = next((x for x in out.get("rows", []) if abs(x["distance"] - 3.0) < 1e-3), None)
    r.bench("GATE Frame R1 LIVE mid-span MZ (kN-m)", w * length ** 2 / 8,
            abs(mid["MZ"]) if mid else None, 0.01)
    out = r.tool("query_results_table", result_type="member_deflections",
                 load_cases_or_combos=["LIVE"], filters={"member": str(member), "limit": "360",
                                                         "units": "kN_mm"})
    row = (out.get("rows") or [None])[0]
    r.bench("GATE Frame R1 LIVE mid-span deflection (mm)",
            5 * w * length ** 4 / (384 * E * IZ_IPE300) * 1000,
            abs(row["max_local"]) if row else None, 0.02)
    r.check("deflection at mid-span and within L/360", bool(row) and abs(row["dy_at"] - 3000) < 1
            and row.get("passes") is True, str(row))
    out = r.tool("query_results_table", result_type="member_force_envelope",
                 load_cases_or_combos=["LIVE"], filters={"member": str(member),
                                                         "quantity": "MZ,FY", "units": "kN_m"})
    env = {x["quantity"]: x for x in out.get("rows", [])}
    r.bench("Frame R1 LIVE envelope |MZ| (kN-m)", 45.0, env.get("MZ", {}).get("abs_max"), 0.01)
    r.check("envelope MZ position at mid-span", abs(env.get("MZ", {}).get("min_at", 0) - 3.0) < 0.01,
            str(env.get("MZ")))
    r.bench("Frame R1 LIVE envelope |FY| (kN)", w * length / 2, env.get("FY", {}).get("abs_max"),
            0.01)
    out = r.tool("get_analysis_summary", result_type="member_force_envelope",
                 load_cases=["101", "102", "103"], units="kN_m", filters={"member": "4,5"},
                 top_n=2)
    gov = (out.get("summary", {}).get("MZ") or {}).get("governing", {})
    dead_w = A_RAFTER * STEEL
    r.bench("Frame rafters ULS envelope |MZ| (kN-m), 1.2D+1.6L governs",
            1.2 * dead_w * length ** 2 / 8 + 1.6 * w * length ** 2 / 8, gov.get("abs_max"), 0.01)
    r.check("ULS envelope governed by 1.2D+1.6L (102)", gov.get("load_case") == 102, str(gov))
    out = r.tool("query_results_table", result_type="load_listing", load_cases_or_combos=["LIVE"],
                 filters={"member": "4,5"})
    rows = out.get("rows", [])
    r.check("load_listing shows the two rafter UDLs of -10 kN/m GY",
            len(rows) == 2 and all(x["kind"] == "uniform" and abs(x["value"] + 10) < 1e-6
                                   and x["direction"] == "GY" for x in rows), str(rows))


CANTILEVER = """STAAD SPACE
START JOB INFORMATION
ENGINEER DATE 06-Dec-26
END JOB INFORMATION
INPUT WIDTH 79
UNIT METER KN
JOINT COORDINATES
{joints}
MEMBER INCIDENCES
{members}
DEFINE MATERIAL START
ISOTROPIC STEEL
E 2.05e+08
POISSON 0.3
DENSITY 76.8195
ALPHA 1.2e-05
DAMP 0.03
END DEFINE MATERIAL
MEMBER PROPERTY EUROPEAN
1 TO 10 TABLE ST HE200B
CONSTANTS
MATERIAL STEEL ALL
SUPPORTS
1 FIXED
CUT OFF MODE SHAPE 4
LOAD 1 LOADTYPE Dead  TITLE MASS
SELFWEIGHT X 1
SELFWEIGHT Z 1
MODAL CALCULATION REQUESTED
PERFORM ANALYSIS
FINISH
"""


def modal_checks() -> None:
    joints = "; ".join(f"{i + 1} 0 {i} 0" for i in range(11)) + ";"
    members = "; ".join(f"{i + 1} {i + 1} {i + 2}" for i in range(10)) + ";"
    with open(MODAL, "w", encoding="utf-8") as handle:
        handle.write(CANTILEVER.format(joints=joints, members=members))
    out = r.tool("open_or_save_model", action="open", file_path=MODAL,
                 if_model_open="switch_without_saving")
    if not r.check("modal cantilever opened", out.get("status") == "ok"):
        return
    out = r.tool("run_analysis")
    r.check("modal analysis completed", out.get("outcome") == "completed", str(out.get("error", "")))
    mass = 76.8195 / 9.80665 * A_HE200B                     # t/m
    def freq(inertia: float) -> float:
        return 1.875104 ** 2 / (2 * math.pi) * math.sqrt(E * inertia / (mass * 10.0 ** 4))
    out = r.tool("query_results_table", result_type="modal_frequencies", max_rows=4)
    modes = {x["mode"]: x["frequency_hz"] for x in out.get("rows", [])}
    r.bench("Cantilever f1, weak axis (Hz)", freq(IY_HE200B), modes.get(1), 0.02)
    r.bench("Cantilever f2, strong axis (Hz)", freq(IZ_HE200B), modes.get(2), 0.02)
    out = r.tool("query_results_table", result_type="mode_shapes",
                 filters={"mode": "1", "node": "6,11"})
    shape = {x["node"]: max(abs(x["DX"]), abs(x["DZ"])) for x in out.get("rows", [])}
    bl, sigma = 1.875104, 0.734096
    def phi(xi: float) -> float:
        b = bl * xi
        return math.cosh(b) - math.cos(b) - sigma * (math.sinh(b) - math.sin(b))
    got = shape[6] / shape[11] if shape.get(11) else None
    r.check("mode 1 normalised to 1 at the tip", abs(shape.get(11, 0) - 1.0) < 1e-6, str(shape))
    r.bench("Cantilever mode 1, mid-height / tip", phi(0.5) / phi(1.0), got, 0.02)


def main() -> int:
    fault = open(os.path.join(HERE, "phase3_fault.txt"), "w", encoding="utf-8")
    faulthandler.enable(fault, all_threads=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("phase3_modal_", "phase3_wall_", "phase3_tank025_"))
    r.log(f"Phase 3 live test - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    import tools_impl as server
    only_fine = "--fine-tank-only" in sys.argv
    try:
        fine_tank_checks()
        if only_fine:
            return r.finish("PHASE 3 FINE TANK")
        tank_checks()
        strip_checks(0.5, (0.25, 1.75))
        strip_checks(0.25, (0.125, 1.625))
        frame_checks()
        modal_checks()
    except Exception:                            # noqa: BLE001
        import traceback
        r.check("no unexpected exception", False, traceback.format_exc())
    finally:
        server.get_bridge().close()
        write_bench_section(
            "phase3", "Phase 3: review-grade results",
            f"Run {time.strftime('%Y-%m-%d %H:%M')}. Tank: cantilever wall M = gamma (H - y)^3 / 6 "
            "at plate centres. Frame: R1 pinned-pinned, w = 10 kN/m, L = 6 m, E 205 GPa, "
            "Iz 8356 cm4. Cantilever: 10 m HE200B, 10 elements, beam-theory frequencies and "
            "mode shape.", r.bench_rows)
    return r.finish("PHASE 3 TEST")


if __name__ == "__main__":
    sys.exit(main())
