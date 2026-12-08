"""
api_function_probe2.py  (functional probe, round 2)
==================================================

Round 1 (api_function_probe.py, 7 Dec 2026) found on STAAD.Pro 2025:
* GetPlateCornerForces: DISP_E_TYPEMISMATCH with an 8-value output, every corner code;
* GetResultantForceAlongLineForPlateList: accepted, returned False and zeros with node numbers;
* CreateDesignBrief: -1 for codes 0-12.
An independent OpenSTAAD wrapper declares a 6-value corner output, start/end POINTS (double
arrays) for the line resultant, and a brief reference that AssignDesignCommand /
AssignDesignParameter take. This round tries exactly those forms and compares the numbers with
the exact cantilever (wall strip 16 x 3.5 m, fixed base, hydrostatic 10 kN/m3, 0.5 m mesh):
base moment gamma H^3 / 6 = 71.46 kN-m/m, base shear gamma H^2 / 2 = 61.25 kN/m.

Output: live_test/function_probe2_2025.json and function_probe2_2025.md.

    server\\.venv\\Scripts\\python live_test\\api_function_probe2.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
from harness import WORK_DIR, Run, clean_work_folder, latest  # noqa: E402

import tools_impl as server  # noqa: E402

STAMP = time.strftime("%Y%m%d_%H%M%S")
r = Run("api_function_probe2")
RESULTS: list[dict] = []
H, GAMMA_W, STRIP_L, MESH = 3.5, 10.0, 16.0, 0.5
IN, KIP = 0.0254, 4.4482216152605        # m per inch, kN per kip
HAND_M = GAMMA_W * H ** 3 / 6           # kN-m/m
HAND_V = GAMMA_W * H ** 2 / 2           # kN/m


def com(job):
    bridge = server.get_bridge()
    bridge.get_model_status()
    return bridge._worker.submit(job, bridge).result()


def attempt(function: str, form: str, build, compare=None) -> dict:
    def job(b):
        try:
            rc, values = build(b)
            return {"ok": True, "return": rc if isinstance(rc, (int, float, str, bool, type(None)))
                    else repr(rc), "outputs": values}
        except Exception as exc:                        # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {getattr(exc, 'message', exc)}"}
    started = time.perf_counter()
    try:
        row = com(job)
    except Exception:                                   # noqa: BLE001
        row = {"ok": False, "error": traceback.format_exc(limit=2)}
    row.update({"function": function, "form": form,
                "seconds": round(time.perf_counter() - started, 3)})
    if row["ok"] and compare is not None:
        try:
            row["comparison"] = compare(row)
        except Exception as exc:                        # noqa: BLE001
            row["comparison"] = f"comparison failed: {exc}"
    RESULTS.append(row)
    r.log(json.dumps(row, default=str)[:1500])
    return row


def analyse() -> bool:
    out = r.tool("run_analysis", confirm_overwrite_results=True,
                 add_perform_analysis_if_missing=True)
    return r.check("analysis completed", out.get("outcome") == "completed",
                   str(out.get("analysis_status")))


def std_lines(path: str, pattern: str) -> list[str]:
    with open(path, encoding="latin-1") as handle:
        return [x.strip() for x in handle if re.search(pattern, x, re.I)]


# ---------------------------------------------------------------- plates
def plates() -> None:
    path = os.path.join(WORK_DIR, f"probe2_strip_{STAMP}.std")
    out = r.tool("new_model", file_path=path, units="kN_m", if_model_open="switch_without_saving")
    if not r.check("strip model", out.get("status") == "ok"):
        return
    r.tool("define_material", name="C30", elasticity=3.0e7, poisson=0.2, density=25.0)
    wall = r.tool("create_plates", regions=[{"corners": [[0, 0, 0], [STRIP_L, 0, 0],
                                                         [STRIP_L, H, 0], [0, H, 0]],
                                             "mesh_size": MESH}], thickness=0.3, material_name="C30")
    base_nodes = wall["regions"][0]["edge_AB_nodes"]
    r.tool("assign_supports", node_ids=base_nodes, support_type="fixed")
    r.tool("define_load_case", title="HYDRO", load_type="fluids")
    r.tool("assign_plate_pressure", load_case="HYDRO", plate_ids=[wall["plate_ids"]],
           mode="hydrostatic", fluid_unit_weight=GAMMA_W, free_surface=H,
           push_away_from=[8, H / 2, 1])
    if not analyse():
        return
    from staad_bridge import parse_id_list
    all_plates = parse_id_list(wall["plate_ids"], "plate")
    n_row = round(STRIP_L / MESH)
    base_row = all_plates[:n_row]
    mid = base_row[n_row // 2]

    def centre(b, plate):
        o = b._m.out_double_array(8)
        b._call("Output", "GetAllPlateCenterStressesAndMoments", plate, 1, o.ref)
        return list(o.value)

    hand_kipin = HAND_M / KIP                           # kN-m/m == kN; kip-in/in == kip
    for size in (6, 8, 4, 12):
        for label, code in (("0", 0), ("1", 1), ("2", 2), ("3", 3), ("4", 4)):
            def build(b, size=size, code=code):
                o = b._m.out_double_array(size)
                rc = b._call("Output", "GetPlateCornerForces", mid, code, 1, o.ref)
                return rc, [list(o.value), centre(b, mid), b._plate_incidence(mid)]
            row = attempt("GetPlateCornerForces", f"(plate {mid}, code {label}, case 1, out[{size}])",
                          build, lambda row: {"hand_base_moment_kipin_per_in": hand_kipin,
                                              "note": "outputs base units; centre = "
                                                      "GetAllPlateCenterStressesAndMoments"})
            if not row["ok"] and code == 0:
                break                                   # the size is wrong; skip its other codes

    # node-number corner codes (incidence nodes)
    def by_node(b):
        inc = b._plate_incidence(mid)
        rows = []
        for n in inc:
            o = b._m.out_double_array(6)
            b._call("Output", "GetPlateCornerForces", mid, int(n), 1, o.ref)
            rows.append([n, list(o.value)])
        return None, rows
    attempt("GetPlateCornerForces", f"(plate {mid}, node number, case 1, out[6])", by_node)

    # line resultants: start/end as POINTS (double arrays, base units)
    def line(plist, y_m, transform, facing, size):
        def build(b):
            o = b._m.out_double_array(size)
            pl = b._m.long_array_ref(plist)
            cs = b._m.long_array_ref([1])
            p1 = b._m.double_array_ref([0.0, y_m / IN, 0.0])
            p2 = b._m.double_array_ref([STRIP_L / IN, y_m / IN, 0.0])
            rc = b._call("Output", "GetResultantForceAlongLineForPlateList", pl.ref, len(plist),
                         cs.ref, p1.ref, p2.ref, transform, *facing, o.ref)
            return rc, [list(o.value)]
        return build
    hand = {"hand_total_moment_at_base_kNm": HAND_M * STRIP_L,
            "hand_total_shear_at_base_kN": HAND_V * STRIP_L,
            "hand_total_moment_at_y0.5_kNm": GAMMA_W * (H - 0.5) ** 3 / 6 * STRIP_L,
            "note": "outputs base units (kip, kip-in)"}
    facing_sets = (("facing 0 0 0", (0, 0, 0)),
                   ("facing nodes A B D", (base_nodes[0], base_nodes[-1],
                                           wall["regions"][0]["edge_DA_nodes"][0])))
    for plist_label, plist in (("base row", base_row), ("all plates", all_plates)):
        for y in (0.0, 0.5):
            for transform in (0, 1):
                for flabel, facing in facing_sets:
                    for size in (6, 12):
                        attempt("GetResultantForceAlongLineForPlateList",
                                f"{plist_label}, line y={y} m, global={transform}, {flabel}, "
                                f"points as doubles, out[{size}]",
                                line(plist, y, transform, facing, size), lambda row: hand)


# ---------------------------------------------------------------- design brief
def design_brief() -> None:
    src = latest("phase1_")
    if not src:
        r.check("phase1 model found", False)
        return
    path = os.path.join(WORK_DIR, f"probe2_brief_{STAMP}.std")
    shutil.copyfile(src, path)
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    if not r.check("brief copy opened", out.get("status") == "ok"):
        return
    before = set(std_lines(path, r"^\s*(CODE|CHECK|PARAMETER|FYLD|TRACK|SELECT)\b"))

    def sweep(b):
        hits = []
        b._set_silent(True)
        try:
            for code in list(range(-2, 400)) + list(range(1000, 1100)) + list(range(2000, 2050)):
                try:
                    ref = b._call("Design", "CreateDesignBrief", code)
                except Exception as exc:                # noqa: BLE001
                    hits.append([code, f"error {exc}"])
                    continue
                if ref not in (-1, None):
                    brief = b._try("Design", "GetDesignBriefCode", ref)
                    hits.append([code, ref, brief])
                    if len(hits) >= 40:
                        break
        finally:
            b._set_silent(False)
        return None, hits
    row = attempt("CreateDesignBrief", "sweep -2..399, 1000..1099, 2000..2049", sweep)
    hits = [h for h in row.get("outputs", []) if len(h) == 3]
    if not hits:
        return

    def assign(ref):
        def build(b):
            members = b._m.long_array_ref([1, 2, 3, 4, 5, 6])
            got = []
            b._set_silent(True)
            try:
                for name, value in (("CHECK CODE", ""), ("CHECKCODE", ""), ("CHECK", ""),
                                    ("TRACK", "2")):
                    try:
                        got.append([name, b._call("Design", "AssignDesignCommand", ref, name,
                                                  value, members.ref)])
                    except Exception as exc:            # noqa: BLE001
                        got.append([name, f"error {exc}"])
                for name, value in (("TRACK", "2"), ("RATIO", "1.0")):
                    try:
                        got.append(["param " + name, b._call("Design", "AssignDesignParameter",
                                                             ref, name, value, members.ref)])
                    except Exception as exc:            # noqa: BLE001
                        got.append(["param " + name, f"error {exc}"])
            finally:
                b._set_silent(False)
            b._save_active()
            return None, got
        return build
    for code, ref, _ in hits[:3]:
        row = attempt("AssignDesignCommand/Parameter", f"brief code {code} ref {ref}", assign(ref))
        row["new_lines"] = sorted(set(std_lines(path, r"^\s*(CODE|CHECK|PARAMETER|FYLD|TRACK|"
                                                      r"SELECT|RATIO)\b")) - before)
        r.log("new design lines: " + json.dumps(row["new_lines"]))


# ---------------------------------------------------------------- member ends vs nodes
def member_ends() -> None:
    src = latest("phase1_")
    if not src:
        return
    path = os.path.join(WORK_DIR, f"probe2_frame_{STAMP}.std")
    shutil.copyfile(src, path)
    r.tool("open_or_save_model", action="open", file_path=path,
           if_model_open="switch_without_saving")
    if not analyse():
        return
    for member in (1, 4):
        for end in (0, 1):
            def build(b, member=member, end=end):
                o = b._m.out_double_array(6)
                b._call("Output", "GetMemberEndDisplacements", member, end, 2, o.ref)
                n = b._member_incidence(member)[end]
                node = b._m.out_double_array(6)
                b._call("Output", "GetNodeDisplacements", n, 2, node.ref)
                return None, [list(o.value), list(node.value), n]
            attempt("GetMemberEndDisplacements", f"member {member} end {end} vs node", build)


def write_report() -> None:
    with open(os.path.join(HERE, "function_probe2_2025.json"), "w", encoding="utf-8") as handle:
        json.dump({"run": STAMP, "results": RESULTS}, handle, indent=1, default=str)
    lines = ["# OpenSTAAD functional probe round 2, STAAD.Pro 2025", "",
             f"Run {time.strftime('%Y-%m-%d %H:%M')}; details in function_probe2_2025.json.", "",
             "| Function | Form | Accepted | Returned |", "|---|---|---|---|"]
    for row in RESULTS:
        what = row.get("error") or {"return": row.get("return"), "out": row.get("outputs")}
        text = json.dumps(what, default=str)[:300].replace("|", "/")
        if row.get("new_lines") is not None:
            text += " / file: " + json.dumps(row["new_lines"])[:200].replace("|", "/")
        lines.append(f"| {row['function']} | {row['form']} | {'yes' if row['ok'] else 'no'} | {text} |")
    with open(os.path.join(HERE, "function_probe2_2025.md"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main() -> int:
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("probe2_",))
    r.log(f"OpenSTAAD functional probe round 2 - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    for step in (plates, member_ends, design_brief):
        try:
            step()
        except Exception:                               # noqa: BLE001
            r.check(f"{step.__name__} ran", False, traceback.format_exc())
        write_report()
    return r.finish("FUNCTIONAL PROBE 2")


if __name__ == "__main__":
    sys.exit(main())
