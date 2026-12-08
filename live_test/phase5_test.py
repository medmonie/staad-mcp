"""
phase5_test.py  (roadmap Phase 5 exit gate: command fallback, pictures, reports)
================================================================================

Model: one 10 m concrete column, RECT 0.5 x 0.5 m (prismatic), fixed base, load case WIND X.
* set_job_info writes the job information and reads it back; the input file shows it.
* apply_std_commands adds DEFINE WIND LOAD (TYPE 1, INT 2 kN/m2 up to 10 m) and WIND LOAD X 1
  TYPE 1 OPEN to WIND X; the model reloads, every line is kept, the analysis runs without errors.
  Open-structure wind = intensity x member width facing the wind (Bentley verification "Wind On
  Open Structure"): w = 2 x 0.5 = 1 kN/m, base shear 10 kN, base moment 50 kN-m (GATE, 1 %).
* replace_definition to INT 3: base shear 15 kN (1 %), after the results confirmation.
* Refusals: geometry through apply_std_commands; job info on an analysed model without
  confirmation; with it, the change is made in silent mode (no dialog).
* capture_view: plain model, bending Z of WIND X at STAAD.Pro's scale and at scale_factor 10,
  rendered sections. GATE: the wind's effect is visible - the region where the x10 bending picture
  (BMP) differs from the plain one is at least 5 times as wide as at the default scale and over
  30 px; STAAD.Pro's scales are back afterwards. (Wind loads STAAD.Pro generates in the analysis are not drawn by the
  'loads' diagram; the result diagrams show them.) export_report writes one HTML file.
* set_concrete_design: a test START CONCRETE DESIGN block is kept through reload and analysis.
"""
from __future__ import annotations

import faulthandler
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
from harness import WORK_DIR, Run, clean_work_folder, write_bench_section  # noqa: E402

STAMP = time.strftime("%Y%m%d_%H%M%S")
MODEL = os.path.join(WORK_DIR, f"phase5_column_{STAMP}.std")
r = Run("phase5")
H, B, INT1, INT2 = 10.0, 0.5, 2.0, 3.0


def _bmp(path: str) -> tuple[int, int, int, bytes]:
    """(width, height, row stride, pixel bytes) of a 24-bit BMP."""
    with open(path, "rb") as handle:
        data = handle.read()
    offset = int.from_bytes(data[10:14], "little")
    width = int.from_bytes(data[18:22], "little", signed=True)
    height = abs(int.from_bytes(data[22:26], "little", signed=True))
    stride = (width * 3 + 3) // 4 * 4
    return width, height, stride, data[offset:]


def diff_extent(a: str, b: str, skip_bottom: int = 40) -> tuple[int, int]:
    """(pixels that differ, horizontal extent in pixels of the differing region), leaving out the
    bottom rows where STAAD.Pro writes its caption and the axis triad (BMP rows run bottom-up)."""
    wa, ha, sa, pa = _bmp(a)
    wb, hb, sb, pb = _bmp(b)
    if (wa, ha) != (wb, hb):
        return 0, 0
    count, left, right = 0, wa, -1
    for row in range(skip_bottom, ha):
        ra, rb = pa[row * sa:row * sa + wa * 3], pb[row * sb:row * sb + wb * 3]
        if ra == rb:
            continue
        for x in range(wa):
            if ra[x * 3:x * 3 + 3] != rb[x * 3:x * 3 + 3]:
                count += 1
                left, right = min(left, x), max(right, x)
    return count, (right - left + 1) if right >= 0 else 0


def scales() -> list:
    bridge = __import__("tools_impl").get_bridge()

    def job(b):
        n = int(b._call("View", "GetScaleCount"))
        out = b._m.out_double_array(n)
        b._call("View", "GetScaleValues", out.ref)
        return list(out.value)
    return bridge._worker.submit(job, bridge).result()


def reactions() -> dict:
    out = r.tool("query_results_table", result_type="support_reactions",
                 load_cases_or_combos=["WIND X"], filters={"units": "kN_m"})
    return (out.get("rows") or [{}])[0]


def gate() -> None:
    out = r.tool("new_model", file_path=MODEL, units="kN_m", if_model_open="switch_without_saving")
    if not r.check("new model", out.get("status") == "ok", str(out.get("error"))):
        return
    r.tool("define_material", name="C40", elasticity=3.0e7, poisson=0.2, density=25.0)
    out = r.tool("create_beam_element", start_xyz=[0, 0, 0], end_xyz=[0, H, 0],
                 section_name=f"RECT {B}x{B}", material_name="C40")
    r.check("column created", out.get("status") == "ok", str(out.get("error")))
    r.tool("assign_supports", node_ids=[1], support_type="fixed")
    r.tool("define_load_case", title="WIND X", load_type="wind")

    # --- job information
    out = r.tool("set_job_info", fields={"job_name": "MCP Phase 5 gate", "client": "T&I test",
                                          "checker": "M. Hamed", "comments": "wind on open column"})
    r.check("set_job_info read back", out.get("status") == "ok" and
            (out.get("job_info") or {}).get("checker") == "M. Hamed", str(out.get("error")))
    r.tool("open_or_save_model", action="save")
    job = r.tool("read_input_file", block="START JOB")
    r.check("input file holds the job information",
            any("CHECKER NAME M. Hamed" in x for x in job.get("lines", [])), str(job.get("lines")))

    # --- refused
    out = r.tool("apply_std_commands", operation="add_definition",
                 lines=["JOINT COORDINATES", "9 0 0 0"], units="kN_m")
    r.check("GATE geometry through apply_std_commands is refused",
            (out.get("error") or {}).get("code") == "invalid_input", str(out.get("error")))

    # --- wind definition and loading through the input file
    out = r.tool("apply_std_commands", operation="add_definition", units="kN_m",
                 lines=["DEFINE WIND LOAD", "TYPE 1 WIND 1", f"INT {INT1:g} HEIG {H:g}"])
    r.check("GATE DEFINE WIND LOAD written, reloaded and read back", out.get("status") == "ok",
            str(out.get("error")))
    r.log(f"diff: {out.get('diff')}")
    out = r.tool("apply_std_commands", operation="add_to_load_case", load_case="WIND X",
                 lines=["WIND LOAD X 1 TYPE 1 OPEN"])
    r.check("GATE WIND LOAD X ... OPEN added to WIND X", out.get("status") == "ok",
            str(out.get("error")))
    outline = r.tool("read_input_file")
    names = [b["block"] for b in outline.get("blocks", [])]
    r.check("outline shows DEFINE WIND LOAD before LOAD 1",
            "DEFINE WIND LOAD" in names and names.index("DEFINE WIND LOAD") < names.index("LOAD 1"),
            str(names))
    run = r.tool("run_analysis", confirm_overwrite_results=True, add_perform_analysis_if_missing=True)
    status = run.get("analysis_status") or {}
    if not r.check("GATE analysis with the wind generator completes without errors",
                   run.get("outcome") == "completed" and status.get("errors") == 0, str(status)):
        return
    row = reactions()
    r.bench("GATE Open-structure wind: base shear (kN)", INT1 * B * H, abs(row.get("FX", 0.0)), 0.01)
    r.bench("GATE Open-structure wind: base moment (kN-m)", INT1 * B * H ** 2 / 2,
            abs(row.get("MZ", 0.0)), 0.01)
    sc = r.tool("query_results_table", result_type="static_check", load_cases_or_combos=["WIND X"])
    sc_row = (sc.get("rows") or [{}])[0]
    r.check("static check: WIND X in equilibrium", sc_row.get("residual_pct", 99) < 0.1, str(sc_row))

    # --- pictures
    before = scales()
    plain = r.tool("capture_view", view="front", image_format="bmp")
    bend1 = r.tool("capture_view", view="front", show=["bending_z"], load_case="WIND X",
                   image_format="bmp")
    bend10 = r.tool("capture_view", view="front", show=["bending_z"], load_case="WIND X",
                    image_format="bmp", scale_factor=10)
    moment = r.tool("capture_view", view="front", show=["bending_z"], load_case="WIND X",
                    scale_factor=10)
    loads = r.tool("capture_view", view="front", show=["loads"], load_case="WIND X")
    iso = r.tool("capture_view", view="isometric", show=["rendered"])
    shots = (plain, bend1, bend10, moment, loads, iso)
    ok = all(x.get("status") == "ok" for x in shots)
    r.check("capture_view wrote six pictures", ok, str([x.get("error") for x in shots]))
    if ok:
        r.log(f"pictures: {[x['image_file'] for x in shots]}; stable {[x['stable'] for x in shots]}")
        n1, w1 = diff_extent(plain["image_file"], bend1["image_file"])
        n10, w10 = diff_extent(plain["image_file"], bend10["image_file"])
        r.log(f"differing from the plain picture: default scale {n1} px over {w1} px width; "
              f"x10 {n10} px over {w10} px width")
        r.check("GATE the wind's effect is visible: the x10 bending diagram is drawn at least "
                "5 times wider than at STAAD.Pro's scale, and over 30 px wide",
                w10 >= 5 * max(w1, 1) and w10 > 30, f"default {w1} px, x10 {w10} px")
        r.check("STAAD.Pro's diagram scales restored", scales() == before, f"{before} / {scales()}")
        r.check("pictures settled (two equal exports)", all(x["stable"] for x in shots))

    # --- report
    rep = r.tool("export_report", title="Phase 5 gate - wind on an open column",
                 summaries=["support_reactions", "static_check"],
                 tables=[{"result_type": "member_end_forces", "load_cases_or_combos": ["WIND X"]}],
                 views=[{"view": "isometric", "show": ["rendered"]},
                        {"view": "front", "show": ["bending_z"], "load_case": "WIND X",
                         "scale_factor": 10}])
    r.check("export_report wrote one HTML file with two pictures",
            rep.get("status") == "ok" and rep.get("sections", {}).get("pictures") == 2
            and os.path.isfile(rep.get("report_file", "")), str(rep.get("not_included") or rep.get("error")))
    r.log(f"report: {rep.get('report_file')}")
    keep = os.path.join(WORK_DIR, "phase5_outputs")
    os.makedirs(keep, exist_ok=True)
    import shutil
    for path in [x.get("image_file") for x in shots if x.get("image_format") != "bmp"
                 and str(x.get("image_file", "")).endswith(".jpg")] + [rep.get("report_file")]:
        if path and os.path.isfile(path):
            shutil.copy2(path, keep)

    # --- job info on an analysed model
    out = r.tool("set_job_info", fields={"revision": "B"})
    r.check("job info on an analysed model asks first", out.get("status") == "confirmation_required",
            str(out.get("status")))
    out = r.tool("set_job_info", fields={"revision": "B"}, confirm_invalidate_results=True)
    r.check("GATE confirmed job info change made in silent mode (no dialog)",
            out.get("status") == "ok" and (out.get("job_info") or {}).get("revision") == "B",
            str(out.get("error")))

    # --- replace the definition: the generated load follows
    out = r.tool("apply_std_commands", operation="replace_definition", units="kN_m",
                 lines=["DEFINE WIND LOAD", "TYPE 1 WIND 1", f"INT {INT2:g} HEIG {H:g}"],
                 confirm_invalidate_results=True)
    r.check("replace_definition made", out.get("status") == "ok", str(out.get("error")))
    r.tool("run_analysis", confirm_overwrite_results=True)
    row = reactions()
    r.bench("GATE Replaced wind definition: base shear (kN)", INT2 * B * H, abs(row.get("FX", 0.0)), 0.01)

    # --- concrete design block (test inputs) kept through reload and analysis
    block = ["START CONCRETE DESIGN", "CODE ACI", "FYMAIN 420000 ALL", "FC 30000 ALL",
             "DESIGN COLUMN 1", "END CONCRETE DESIGN"]
    out = r.tool("apply_std_commands", operation="set_concrete_design", lines=block, units="kN_m",
                 confirm_invalidate_results=True)
    r.check("concrete design block written and kept", out.get("status") == "ok", str(out.get("error")))
    run = r.tool("run_analysis", confirm_overwrite_results=True)
    status = run.get("analysis_status") or {}
    r.check("analysis with the concrete design block completes without errors",
            run.get("outcome") == "completed" and status.get("errors") == 0, str(status))
    anl = os.path.splitext(MODEL)[0] + ".ANL"
    text = open(anl, encoding="latin-1").read() if os.path.isfile(anl) else ""
    r.check("output file has the concrete design", "CONCRETE" in text.upper() and "ACI" in text.upper())


def main() -> int:
    faulthandler.enable(open(os.path.join(HERE, "phase5_fault.txt"), "w"))
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("phase5_",))
    r.log(f"Phase 5 exit gate - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        gate()
    except Exception:                                   # noqa: BLE001
        import traceback
        r.check("gate ran", False, traceback.format_exc())
    write_bench_section("phase5", "Phase 5: command fallback, pictures and reports",
                        f"Run {time.strftime('%Y-%m-%d %H:%M')}. 10 m column RECT 0.5 x 0.5, fixed base, "
                        "open-structure wind through apply_std_commands.", r.bench_rows)
    return r.finish("PHASE 5 TEST")


if __name__ == "__main__":
    sys.exit(main())
