"""
phase4b_test.py  (roadmap Phase 4B exit gate)
=============================================

On copies of the Phase 1 frame (DEAD, LIVE, WIND X; LOAD COMB 101-103; rafters IPE300, columns
HE200B, S275):
* set_analysis_type route='api' (P-Delta 20): the command in the input file is PDELTA 20 ANALYSIS
  whichever route made it; the route taken is recorded.
* define_repeat_load 1.2 DEAD + 1.6 LIVE through Load.AddRepeatLoad: after a linear analysis its
  vertical reaction equals the LOAD COMB 1.2D+1.6L reaction (linear superposition) within 0.1 %.
* The Phase 4 gate again after the Phase 4B changes: P-Delta with REPEAT LOAD, AISC 360-16 check;
  highest ratio, member and clause match the output file; the design results through
  GetMemberSteelDesignResults agree with the output file where STAAD.Pro answers.
* AISC 360 Direct Analysis Method (test inputs: FLEX 1, AXIAL, all members; LRFD): FYLD and the
  notional load factor are refused with the reason (STAAD.Pro 2025 drops them from the table and
  takes Fy from the material); STAAD.Pro keeps every line of the table that is written; the answer
  states the materials' yield strengths (S275 here has none: the 36 ksi warning); the analysis
  completes without errors, the output file echoes FLEX and AXIAL, and the AISC 360-16 check that
  follows reads back as in the Phase 4 gate.
"""
from __future__ import annotations

import faulthandler
import os
import re
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
from harness import WORK_DIR, Run, clean_work_folder, latest, write_bench_section  # noqa: E402

STAMP = time.strftime("%Y%m%d_%H%M%S")
r = Run("phase4b")
FY = 275000.0


def anl_design(path: str) -> dict[int, dict]:
    """Independent read of the AISC 360-16 boxed report (as in phase4_test; not anl_reader)."""
    text = open(os.path.splitext(path)[0] + ".ANL", encoding="latin-1").read()
    out: dict[int, dict] = {}
    for mo in re.finditer(r"Member No:\s*(\d+).*?Status:\s*(\w+)\s+Ratio:\s*([\d.]+)\s+"
                          r"Loadcase:\s*(\d+).*?Ref:\s*(\S+(?: \S+)*?)\s{2,}", text, re.S):
        out[int(mo.group(1))] = {"status": mo.group(2), "ratio": float(mo.group(3)),
                                 "load_case": int(mo.group(4)), "clause": mo.group(5)}
    return out


def copy(name: str) -> str | None:
    src = latest("phase1_")
    if not r.check(f"{name}: Phase 1 frame found", bool(src)):
        return None
    path = os.path.join(WORK_DIR, f"phase4b_{name}_{STAMP}.std")
    shutil.copyfile(src, path)
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    return path if r.check(f"{name}: opened", out.get("status") == "ok") else None


def api_route() -> None:
    if not copy("api"):
        return
    out = r.tool("set_analysis_type", analysis="pdelta", iterations=20, route="api",
                 confirm_invalidate_results=True)
    r.check("set_analysis_type route=api answered", out.get("status") == "ok", str(out.get("error")))
    r.log(f"route taken: {out.get('route')}; api: {out.get('api')}; warnings: {out.get('warnings')}")
    setup = r.tool("get_analysis_setup")
    r.check("GATE input file holds PDELTA 20 ANALYSIS (either route)",
            (setup.get("analysis_commands") or [""])[0].startswith("PDELTA 20 ANALYSIS"),
            str(setup.get("analysis_commands")))
    r.check("route recorded", out.get("route") in ("api", "input_file"), str(out.get("route")))


def repeat_load() -> None:
    if not copy("repeat"):
        return
    out = r.tool("define_repeat_load", title="1.2D+1.6L RL",
                 terms=[{"load_case": "DEAD", "factor": 1.2}, {"load_case": "LIVE", "factor": 1.6}],
                 confirm_invalidate_results=True)
    if not r.check("define_repeat_load", out.get("status") == "ok", str(out.get("error"))):
        return
    number = out["load_case"]["number"]
    r.tool("open_or_save_model", action="save")
    setup = r.tool("get_analysis_setup")
    r.check("the input file has the REPEAT LOAD", (setup.get("repeat_loads") or 0) >= 1, str(setup))
    run = r.tool("run_analysis", confirm_overwrite_results=True)
    if not r.check("analysis completed", run.get("outcome") == "completed"):
        return
    totals = r.tool("get_analysis_summary", result_type="support_reactions",
                    load_cases=[str(number), "1.2D+1.6L"], units="kN_m")
    rows = {x.get("load_case"): x for x in totals.get("summary", {}).get("totals_per_load_case", [])}
    combo = next((x for x in rows.values() if x.get("load_case") != number), {})
    r.bench("GATE REPEAT LOAD 1.2D+1.6L sum FY = LOAD COMB sum FY (kN)",
            combo.get("sum_FY") or 0.0, (rows.get(number) or {}).get("sum_FY"), 0.001)


def design_again() -> None:
    path = copy("design")
    if not path:
        return
    out = r.tool("set_analysis_type", analysis="pdelta", iterations=20, combinations="repeat_load",
                 confirm_invalidate_results=True)
    r.check("P-Delta with REPEAT LOAD set", out.get("status") == "ok", str(out.get("error")))
    out = r.tool("define_steel_design", code="AISC 360-16",
                 parameters=[{"parameter": "FYLD", "value": FY}, {"parameter": "TRACK", "value": 2}])
    r.check("AISC 360-16 check defined", out.get("status") == "ok", str(out.get("error")))
    run = r.tool("run_analysis", confirm_overwrite_results=True)
    if not r.check("analysis and design completed", run.get("outcome") == "completed"):
        return
    summary = r.tool("get_steel_design_results")
    table = r.tool("get_steel_design_results", view="table")
    raw = anl_design(path)
    top = max(raw, key=lambda m: raw[m]["ratio"]) if raw else None
    gov = (summary.get("summary") or {}).get("governing") or {}
    r.check("GATE highest ratio member matches the output file", gov.get("member") == top,
            f"tool {gov.get('member')}, output {top}")
    if top is not None:
        r.check("GATE ratio and clause match the output file",
                abs(gov.get("ratio", -1) - raw[top]["ratio"]) <= 0.0006
                and gov.get("clause") == raw[top]["clause"], f"{gov} vs {raw[top]}")
    r.log(f"api_design_results: {table.get('api_design_results')}; "
          f"api_mismatches: {table.get('api_mismatches')}")
    r.check("design results through the API agree with the output file where answered",
            table.get("api_mismatches") == [], str(table.get("api_mismatches")))
    sections = {x["member"]: x.get("design_section") for x in table.get("rows", [])}
    r.log(f"design sections: {sections}")


def direct() -> None:
    path = copy("direct")
    if not path:
        return
    refused = r.tool("set_analysis_type", analysis="direct", direct_method="LRFD",
                     direct_definition={"flex": {"value": 1}, "fyld": {"value": FY}, "axial": {}},
                     units="kN_m", confirm_invalidate_results=True)
    r.check("GATE FYLD in the DAM table is refused with the reason",
            (refused.get("error") or {}).get("code") == "invalid_input"
            and "material" in (refused.get("error") or {}).get("hint", ""), str(refused.get("error")))
    out = r.tool("set_analysis_type", analysis="direct", direct_method="LRFD",
                 direct_definition={"flex": {"value": 1}, "axial": {}},
                 combinations="repeat_load", units="kN_m", confirm_invalidate_results=True)
    r.check("direct analysis set (STAAD.Pro kept every line of the table)",
            out.get("status") == "ok", str(out.get("error")))
    r.log(f"material yield strengths: {out.get('material_yield_strength')}; "
          f"warnings: {out.get('warnings')}")
    r.check("the answer states the materials' yield strengths and the 36 ksi default",
            "material_yield_strength" in out and (
                all(v for v in out["material_yield_strength"].values())
                or any("36 ksi" in w for w in out.get("warnings", []))),
            str(out.get("material_yield_strength")))
    setup = r.tool("get_analysis_setup")
    table = [" ".join(x.split()) for x in setup.get("direct_analysis_definition") or []]
    r.check("input file: PERFORM DIRECT ANALYSIS LRFD and the DEFINE DIRECT table",
            (setup.get("analysis_commands") or [""])[0].startswith("PERFORM DIRECT ANALYSIS LRFD")
            and table == ["DEFINE DIRECT ANALYSIS", "FLEX 1 ALL", "AXIAL ALL", "END"], str(table))
    out = r.tool("define_steel_design", code="AISC 360-16",
                 parameters=[{"parameter": "FYLD", "value": FY}, {"parameter": "TRACK", "value": 2}])
    run = r.tool("run_analysis", confirm_overwrite_results=True)
    status = run.get("analysis_status") or {}
    if not r.check("GATE direct analysis completes without errors",
                   run.get("outcome") == "completed" and status.get("errors") == 0, str(status)):
        return
    anl = open(os.path.splitext(path)[0] + ".ANL", encoding="latin-1").read()
    r.check("output file reports the direct analysis", bool(re.search(r"DIRECT\s+ANALYSIS", anl)))
    r.check("output file echoes FLEX and AXIAL in the table",
            bool(re.search(r"FLEX 1 ALL", anl)) and bool(re.search(r"AXIAL ALL", anl)))
    summary = r.tool("get_steel_design_results")
    raw = anl_design(path)
    top = max(raw, key=lambda m: raw[m]["ratio"]) if raw else None
    gov = (summary.get("summary") or {}).get("governing") or {}
    r.check("GATE AISC check after DAM reads back (member and ratio match the output file)",
            top is not None and gov.get("member") == top
            and abs(gov.get("ratio", -1) - raw[top]["ratio"]) <= 0.0006, f"{gov} vs {raw.get(top)}")


def main() -> int:
    faulthandler.enable(open(os.path.join(HERE, "phase4b_fault.txt"), "w"))
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("phase4b_",))
    r.log(f"Phase 4B exit gate - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    for step in (api_route, repeat_load, design_again, direct):
        try:
            step()
        except Exception:                               # noqa: BLE001
            import traceback
            r.check(f"{step.__name__} ran", False, traceback.format_exc())
    write_bench_section("phase4b", "Phase 4B: analysis and design through the API",
                        f"Run {time.strftime('%Y-%m-%d %H:%M')}. Phase 1 frame copies.",
                        r.bench_rows)
    return r.finish("PHASE 4B TEST")


if __name__ == "__main__":
    sys.exit(main())
