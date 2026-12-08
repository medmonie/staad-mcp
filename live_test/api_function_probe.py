"""
api_function_probe.py  (roadmap "Next step: functional probe")
==============================================================

The name probe (api_probe.py) showed which OpenSTAAD functions exist in STAAD.Pro 2025; this one
calls the functions Phases 3B and 4B rely on, in every argument form they are documented in, on
throwaway copies of the earlier gate models, and records per function: the form STAAD.Pro accepts,
what it returns, and a comparison with a value the model already gives another way. Nothing is
decided here: the server tries the same forms at run time; this file shows which one a build takes.

Models (from earlier gates, copied to live_test/work/probe_*):
* the Phase 1 portal frame (frame results, Command calls, REPEAT LOAD, design brief discovery)
* the Phase 4 braced frame with its AISC 360-16 design (design result getters)
* a 16 x 3.5 m wall strip, 0.5 m mesh, fixed base, hydrostatic load (plate corner forces and
  resultants along the base line; exact cantilever: base moment gamma H^3 / 6 per metre)

Output: live_test/function_probe_2025.json and function_probe_2025.md (one row per function).

    server\\.venv\\Scripts\\python live_test\\api_function_probe.py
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

import tools_impl as server  # noqa: E402  (harness put server/ on the path)

STAMP = time.strftime("%Y%m%d_%H%M%S")
r = Run("api_function_probe")
RESULTS: list[dict] = []
H, GAMMA_W, STRIP_L = 3.5, 10.0, 16.0


# ---------------------------------------------------------------- raw calls on the COM thread
def com(job):
    """Run job(bridge) on the bridge's COM thread (out-parameters need it)."""
    bridge = server.get_bridge()
    bridge.get_model_status()                           # attach
    return bridge._worker.submit(job, bridge).result()


def outs(b, spec: str):
    """Out-parameters from a compact spec: d = double, l = long, s = text, D6 = 6 doubles."""
    made = []
    for token in spec.split():
        if token == "d":
            made.append(b._m.out_double())
        elif token == "l":
            made.append(b._m.out_long())
        elif token == "s":
            made.append(b._m.out_bstr())
        elif token.startswith("D"):
            made.append(b._m.out_double_array(int(token[1:])))
        elif token.startswith("L"):
            made.append(b._m.out_long_array(int(token[1:])))
    return made


def attempt(function: str, form: str, build, compare=None) -> dict:
    """Call one form; build(b) returns (return value, list of out values)."""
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


def values(out_list):
    return [o.value for o in out_list]


def copy_model(prefix: str, name: str) -> str | None:
    src = latest(prefix)
    if not src:
        r.check(f"{prefix} model found (run its gate first)", False)
        return None
    dst = os.path.join(WORK_DIR, f"probe_{name}_{STAMP}.std")
    shutil.copyfile(src, dst)
    out = r.tool("open_or_save_model", action="open", file_path=dst,
                 if_model_open="switch_without_saving")
    if not r.check(f"{name} copy opened", out.get("status") == "ok", str(out.get("error"))):
        return None
    return dst


def analyse() -> bool:
    out = r.tool("run_analysis", confirm_overwrite_results=True,
                 add_perform_analysis_if_missing=True)
    return r.check("analysis completed", out.get("outcome") == "completed", str(out.get("analysis_status")))


def std_lines(path: str, pattern: str) -> list[str]:
    with open(path, encoding="latin-1") as handle:
        return [x.strip() for x in handle if re.search(pattern, x, re.I)]


# ---------------------------------------------------------------- Phase 3B: frame results
def frame_results() -> None:
    # The Phase 1 frame: load case 2 is LIVE, member 4 the 6 m rafter under 10 kN/m.
    if not copy_model("phase1_", "frame") or not analyse():
        return
    reactions = r.tool("get_analysis_summary", result_type="support_reactions", load_cases=["LIVE"])
    totals = {(x.get("load_case_title") or ""): x for x in
              reactions.get("summary", {}).get("totals_per_load_case", [])}
    live = totals.get("LIVE", {})

    def static(b):
        a, rx = outs(b, "D6 D6")
        rc = b._call("Output", "GetStaticCheckResult", 2, a.ref, rx.ref)
        return rc, [a.value, rx.value]
    attempt("GetStaticCheckResult", "(case, applied[6], reactions[6])", static,
            lambda row: {"applied_FY_kip": row["outputs"][0][1], "reaction_FY_kip": row["outputs"][1][1],
                         "support_reactions_sum_FY_kN": live.get("sum_FY"),
                         "note": "base units (kip); compare sign and magnitude with sum_FY"})

    def end_disp(end):
        def build(b):
            o, = outs(b, "D6")
            rc = b._call("Output", "GetMemberEndDisplacements", 4, end, 2, o.ref)
            n = b._member_incidence(4)[end]
            node, = outs(b, "D6")
            b._call("Output", "GetNodeDisplacements", n, 2, node.ref)
            return rc, [o.value, node.value]
        return build
    for end in (0, 1):
        attempt("GetMemberEndDisplacements", f"(member 4, end {end}, case 2, out[6])", end_disp(end),
                lambda row: {"equals_node_displacement": all(
                    abs(x - y) < 1e-9 for x, y in zip(row["outputs"][0], row["outputs"][1]))})

    for method in ("GetIntermediateMemberTransDisplacements",
                   "GetIntermediateMemberAbsTransDisplacements"):
        for label, where in (("ratio 0.5", 0.5), ("distance 3 m in base units (in)", 3.0 / 0.0254)):
            def build(b, method=method, where=where):
                o, = outs(b, "D6")
                rc = b._call("Output", method, 4, float(where), 2, o.ref)
                return rc, [o.value]
            attempt(method, f"(member 4, {label}, case 2, out[6])", build,
                    lambda row: {"hand_mid_span_deflection_in": 5 * 10 * 6 ** 4 / (384 * 2.05e8 * 8356e-8)
                                 / 0.0254, "note": "LIVE w = 10 kN/m on the 6 m rafter"})

    def max_stress(b):
        a, b1, c, d = outs(b, "d l d l")
        rc = b._call("Output", "GetMaxBeamStresses", 4, 2, a.ref, b1.ref, c.ref, d.ref)
        return rc, values([a, b1, c, d])
    attempt("GetMaxBeamStresses", "(member, case, 4 outputs)", max_stress)


# ---------------------------------------------------------------- Phase 3B: plates
def plate_results() -> None:
    path = os.path.join(WORK_DIR, f"probe_strip_{STAMP}.std")
    out = r.tool("new_model", file_path=path, units="kN_m", if_model_open="switch_without_saving")
    if not r.check("strip model", out.get("status") == "ok"):
        return
    r.tool("define_material", name="C30", elasticity=3.0e7, poisson=0.2, density=25.0)
    wall = r.tool("create_plates", regions=[{"corners": [[0, 0, 0], [STRIP_L, 0, 0],
                                                         [STRIP_L, H, 0], [0, H, 0]],
                                             "mesh_size": 0.5}], thickness=0.3, material_name="C30")
    base_nodes = wall["regions"][0]["edge_AB_nodes"]
    r.tool("assign_supports", node_ids=base_nodes, support_type="fixed")
    r.tool("define_load_case", title="HYDRO", load_type="fluids")
    r.tool("assign_plate_pressure", load_case="HYDRO", plate_ids=[wall["plate_ids"]],
           mode="hydrostatic", fluid_unit_weight=GAMMA_W, free_surface=H, push_away_from=[8, H / 2, 1])
    if not analyse():
        return
    from staad_bridge import parse_id_list
    plates = parse_id_list(wall["plate_ids"], "plate")
    base_row = plates[:round(STRIP_L / 0.5)]           # the region meshes along AB first
    mid = base_row[len(base_row) // 2]
    hand = GAMMA_W * H ** 3 / 6

    def corner(code):
        def build(b):
            o, = outs(b, "D8")
            rc = b._call("Output", "GetPlateCornerForces", mid, code, 1, o.ref)
            centre, = outs(b, "D8")
            b._call("Output", "GetAllPlateCenterStressesAndMoments", mid, 1, centre.ref)
            return rc, [o.value, centre.value, b._plate_incidence(mid)]
        return build
    for code in (0, 1, 3, 4):
        attempt("GetPlateCornerForces", f"(plate, corner code {code}, case, out[8])", corner(code),
                lambda row: {"hand_base_moment_kNm_per_m": hand,
                             "note": "outputs in base units (kip-in/in); compare MY (index 3) "
                                     "with the centre value and with gamma H^3/6"})

    a, b_ = base_nodes[0], base_nodes[-1]
    row_plates = list(base_row)

    def line(arrays: bool, facing: bool, plates_list):
        def build(b):
            o, = outs(b, "D12")
            pl = b._m.long_array_ref(plates_list)
            cs = b._m.long_array_ref([1])
            if arrays:
                n1, n2 = b._m.long_array_ref([a]), b._m.long_array_ref([b_])
                args = [pl.ref, len(plates_list), cs.ref, n1.ref, n2.ref, 1]
            else:
                args = [pl.ref, len(plates_list), cs.ref, a, b_, 1]
            if facing:
                args += [0, 0, 0]
            rc = b._call("Output", "GetResultantForceAlongLineForPlateList", *args, o.ref)
            return rc, [o.value]
        return build
    for arrays in (False, True):
        for facing in (False, True):
            attempt("GetResultantForceAlongLineForPlateList",
                    f"{'10' if facing else '7'} args, nodes as {'arrays' if arrays else 'numbers'}",
                    line(arrays, facing, row_plates),
                    lambda row: {"hand_total_base_moment_kNm": hand * STRIP_L,
                                 "hand_total_base_shear_kN": GAMMA_W * H ** 2 / 2 * STRIP_L,
                                 "note": "base units (kip, in)"})


# ---------------------------------------------------------------- Phase 4B: commands, repeat load
def commands_and_repeat() -> None:
    path = copy_model("phase1_", "commands")
    if not path:
        return
    for label, call in (
            ("DeleteAllAnalysisCommands()", lambda b: b._call("Command", "DeleteAllAnalysisCommands")),
            ("PerformAnalysis(0)", lambda b: b._call("Command", "PerformAnalysis", 0)),
            ("DeleteAllAnalysisCommands() again", lambda b: b._call("Command", "DeleteAllAnalysisCommands")),
            ("PerformPDeltaAnalysisEx(20, 0, 1, 0)",
             lambda b: b._call("Command", "PerformPDeltaAnalysisEx", 20, 0, 1, 0)),
            ("DeleteAllAnalysisCommands() third", lambda b: b._call("Command", "DeleteAllAnalysisCommands")),
            ("PerformBucklingAnalysisEx(0, 10, 0)",
             lambda b: b._call("Command", "PerformBucklingAnalysisEx", 0, 10, 0))):
        def build(b, call=call):
            b._set_silent(True)
            try:
                rc = call(b)
            finally:
                b._set_silent(False)
            b._save_active()
            return rc, []
        row = attempt(label.split("(")[0], label, build)
        row["analysis_lines_after_save"] = std_lines(path, r"^\s*(PERF|PDEL)")
        r.log(f"   analysis lines: {row['analysis_lines_after_save']}")

    def create(b):
        return b._call("Load", "CreateNewPrimaryLoadEx", "PROBE REPEAT", 0), []
    made = attempt("CreateNewPrimaryLoadEx", "(title, type 0)", create)
    number = made.get("return")
    for label, by_ref in (("arrays by value", False), ("arrays by reference", True)):
        def build(b, by_ref=by_ref):
            b._set_silent(True)
            try:
                b._call("Load", "SetLoadActive", int(number))
                if by_ref:
                    c, f = b._m.long_array_ref([1, 2]), b._m.double_array_ref([1.2, 1.6])
                    rc = b._call("Load", "AddRepeatLoad", c.ref, f.ref)
                else:
                    rc = b._call("Load", "AddRepeatLoad", b._m.long_array([1, 2]),
                                 b._m.double_array([1.2, 1.6]))
            finally:
                b._set_silent(False)
            b._save_active()
            return rc, []
        row = attempt("AddRepeatLoad", label, build)
        row["repeat_lines_after_save"] = std_lines(path, r"REPEAT|^\s*1 1\.2")
        if row["ok"]:
            break


# ---------------------------------------------------------------- Phase 4B: design
def design_getters() -> None:
    if not copy_model("phase4_braced_", "design") or not analyse():
        return
    raw = r.tool("get_steel_design_results", view="table")
    rows = {x["member"]: x for x in raw.get("rows", [])}
    member = next(iter(rows), 1)

    def results(b):
        o = outs(b, "s s d d l d s s D12 d")
        rc = b._call("Output", "GetMemberSteelDesignResults", member, *[x.ref for x in o])
        return rc, values(o)
    attempt("GetMemberSteelDesignResults", "(member, 10 outputs)", results,
            lambda row: {"output_file": {k: rows.get(member, {}).get(k)
                                         for k in ("ratio_report", "clause", "load_case", "status")}})
    attempt("GetMemberDesignSectionName", "(member) -> text",
            lambda b: (b._call("Output", "GetMemberDesignSectionName", member), []))

    def name_out(b):
        o, = outs(b, "s")
        rc = b._call("Output", "GetMemberDesignSectionName", member, o.ref)
        return rc, [o.value]
    attempt("GetMemberDesignSectionName", "(member, name out)", name_out)
    attempt("GetSteelDesignParameterBlockCount", "()",
            lambda b: (b._call("Output", "GetSteelDesignParameterBlockCount"), []))
    attempt("IsMultipleMemberSteelDesignResultsAvailable", "()",
            lambda b: (b._call("Output", "IsMultipleMemberSteelDesignResultsAvailable"), []))


def design_brief_codes() -> None:
    """Which integer CreateDesignBrief takes for which code: each brief on a fresh copy, saved,
    and the CODE line it wrote read from the input file."""
    for code in range(0, 13):
        path = copy_model("phase1_", f"brief{code}")
        if not path:
            return
        before = set(std_lines(path, r"^\s*CODE\b|DESIGN BRIEF|BRIEF"))

        def build(b, code=code):
            b._set_silent(True)
            try:
                ref = b._call("Design", "CreateDesignBrief", code)
                brief = b._try("Design", "GetDesignBriefCode", ref)
            finally:
                b._set_silent(False)
            b._save_active()
            return ref, [brief]
        row = attempt("CreateDesignBrief", f"code {code}", build)
        row["new_code_lines"] = sorted(set(std_lines(path, r"^\s*CODE\b|DESIGN BRIEF|BRIEF")) - before)


def write_report() -> None:
    with open(os.path.join(HERE, "function_probe_2025.json"), "w", encoding="utf-8") as handle:
        json.dump({"run": STAMP, "results": RESULTS}, handle, indent=1, default=str)
    lines = ["# OpenSTAAD functional probe, STAAD.Pro 2025", "",
             f"Run {time.strftime('%Y-%m-%d %H:%M')}; details in function_probe_2025.json.", "",
             "| Function | Form | Accepted | Returned / compared |", "|---|---|---|---|"]
    for row in RESULTS:
        what = row.get("comparison") or row.get("error") or row.get("outputs")
        text = json.dumps(what, default=str)[:160].replace("|", "/")
        extra = row.get("analysis_lines_after_save") or row.get("repeat_lines_after_save") or \
            row.get("new_code_lines")
        if extra is not None:
            text += " / file: " + json.dumps(extra)[:120].replace("|", "/")
        lines.append(f"| {row['function']} | {row['form']} | {'yes' if row['ok'] else 'no'} | {text} |")
    with open(os.path.join(HERE, "function_probe_2025.md"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main() -> int:
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("probe_",))
    r.log(f"OpenSTAAD functional probe - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    for step in (frame_results, plate_results, commands_and_repeat, design_getters,
                 design_brief_codes):
        try:
            step()
        except Exception:                               # noqa: BLE001
            r.check(f"{step.__name__} ran", False, traceback.format_exc())
        write_report()                                  # keep what was found if STAAD.Pro stops
    r.check("probe report written", os.path.isfile(os.path.join(HERE, "function_probe_2025.md")))
    return r.finish("FUNCTIONAL PROBE")


if __name__ == "__main__":
    sys.exit(main())
