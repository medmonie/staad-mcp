"""
phase4_test.py  (roadmap Phase 4 exit gate)
===========================================

Gate: the Phase 1 frame runs a P-Delta analysis and an AISC 360-16 code check, set up
through set_analysis_type and define_steel_design; the highest unity ratio and its clause
from get_steel_design_results match the STAAD.Pro output file (read here with an
independent pattern) and OpenSTAAD's GetMemberSteelDesignRatio.

Hand checks:
* Code check: the same frame with the rafters fully braced (UNT = UNB = 0.1 m), so AISC
  F2.1 yielding governs (STAAD reports it through H1-1b, which with Pr ~ 0 is Mr / Mc):
  ratio = Mu / (0.9 Fy Zx), Zx(IPE300) = 628.4 cm3, Fy 275 MPa,
  Mu from 1.2D + 1.6L (1.2 x 1.864 + 1.6 x 45 = 74.24 kN-m at mid-span).
* P-Delta: 10 m HE200B cantilever, P = 100 kN axial, H = 5 kN at the tip, bending about
  the strong axis (Iz 5696 cm4, E 205 GPa): linear tip deflection H L^3 / 3EI and the exact
  second-order value H / (k P) (tan kL - kL), k = sqrt(P / EI).
* Buckling: the same member pinned at both ends under P = 100 kN; Euler load on the weak
  axis pi^2 E Iy / L^2 = 405.2 kN, so the buckling factor is 4.052.
* Modal through set_analysis_type: the 10 m HE200B cantilever, first two frequencies against
  beam theory (as in Phase 3, where the modal commands were written by hand).

Also checked: backups and diffs, stale-result protection, the results-exist refusal,
REPEAT LOAD conversion, the per-code parameter allowlist.
"""

from __future__ import annotations

import faulthandler
import math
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
FRAME = os.path.join(WORK_DIR, f"phase4_frame_{STAMP}.std")
BRACED = os.path.join(WORK_DIR, f"phase4_braced_{STAMP}.std")
CANT = os.path.join(WORK_DIR, f"phase4_pdelta_{STAMP}.std")
COLUMN = os.path.join(WORK_DIR, f"phase4_buckling_{STAMP}.std")
MODAL = os.path.join(WORK_DIR, f"phase4_modal_{STAMP}.std")
SWITCH = os.path.join(WORK_DIR, f"phase4_switch_{STAMP}.std")
r = Run("phase4")

E = 2.05e8
IZ, IY, AREA = 5696e-8, 2003e-8, 78.1e-4          # HE200B
ZX_IPE300 = 628.4e-6
FY = 275000.0

MEMBER_STD = """STAAD SPACE
START JOB INFORMATION
JOB NAME MCP Phase 4 - {name}
ENGINEER NAME Claude
END JOB INFORMATION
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
{supports}
{loads}
PERFORM ANALYSIS
FINISH
"""


def member_model(path: str, name: str, supports: str, loads: str) -> None:
    joints = "; ".join(f"{i + 1} 0 {i} 0" for i in range(11)) + ";"
    members = "; ".join(f"{i + 1} {i + 1} {i + 2}" for i in range(10)) + ";"
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(MEMBER_STD.format(name=name, joints=joints, members=members,
                                       supports=supports, loads=loads))


def anl_design(path: str) -> dict[int, dict]:
    """Independent read of the AISC 360-16 boxed report (not anl_reader)."""
    text = open(os.path.splitext(path)[0] + ".ANL", encoding="latin-1").read()
    out: dict[int, dict] = {}
    for mo in re.finditer(r"Member No:\s*(\d+).*?Status:\s*(\w+)\s+Ratio:\s*([\d.]+)\s+"
                          r"Loadcase:\s*(\d+).*?Ref:\s*(\S+(?: \S+)*?)\s{2,}", text, re.S):
        out[int(mo.group(1))] = {"status": mo.group(2), "ratio": float(mo.group(3)),
                                 "load_case": int(mo.group(4)), "clause": mo.group(5)}
    return out


def gate_frame() -> None:
    src = latest("phase1_")
    if not r.check("Phase 1 frame model found", bool(src)):
        return
    shutil.copyfile(src, FRAME)
    out = r.tool("open_or_save_model", action="open", file_path=FRAME,
                 if_model_open="switch_without_saving")
    if not r.check("frame opened", out.get("status") == "ok", str(out.get("error", ""))):
        return
    setup = r.tool("get_analysis_setup")
    r.check("setup: one PERFORM ANALYSIS and 3 LOAD COMB",
            setup.get("analysis_commands") == ["PERFORM ANALYSIS"]
            and setup.get("load_combinations") == 3, str(setup))

    out = r.tool("set_analysis_type", analysis="pdelta", iterations=20,
                 combinations="repeat_load", confirm_invalidate_results=True)
    r.check("P-Delta set, combinations converted to REPEAT LOAD",
            out.get("status") == "ok" and out.get("converted_to_repeat_load") == [101, 102, 103]
            and out.get("replaced") == "PERFORM ANALYSIS", str(out.get("error", out.get("diff"))))
    r.check("backup written and diff returned",
            os.path.isfile(out.get("backup_file", "")) and any(
                line.startswith("+PDELTA 20 ANALYSIS") for line in out.get("diff", [])))
    out = r.tool("define_steel_design", code="EN 1993-1-1",
                 parameters=[{"parameter": "FYLD", "value": FY}])
    r.check("EC3 refuses FYLD (STAAD.Pro takes PY)", out.get("status") == "error"
            and "PY" in str(out.get("error", {}).get("hint")), str(out.get("error")))
    out = r.tool("define_steel_design", code="AISC 360-16",
                 parameters=[{"parameter": "FYLD", "value": FY},
                             {"parameter": "TRACK", "value": 2}])
    r.check("AISC 360-16 check defined", out.get("status") == "ok"
            and "CHECK CODE ALL" in out.get("design_block", []) and not out.get("warnings"),
            str(out.get("error", "")))
    setup = r.tool("get_analysis_setup")
    r.check("setup now: PDELTA 20, 3 REPEAT LOAD, one AISC block",
            setup.get("analysis_commands", [""])[0].startswith("PDELTA 20 ANALYSIS")
            and setup.get("repeat_loads") == 3 and setup.get("load_combinations") == 0
            and len(setup.get("design_blocks", [])) == 1, str(setup))

    out = r.tool("run_analysis", confirm_overwrite_results=True)
    status = out.get("analysis_status") or {}
    if not r.check("GATE: P-Delta analysis and code check complete without errors",
                   out.get("outcome") == "completed" and status.get("errors") == 0, str(status)):
        return
    anl = open(os.path.splitext(FRAME)[0] + ".ANL", encoding="latin-1").read()
    r.check("output confirms PDELTA 20 ANALYSIS and AISC 360-16",
            "PDELTA 20 ANALYSIS" in anl and "AISC 360-16" in anl)

    summary = r.tool("get_steel_design_results")
    table = r.tool("get_steel_design_results", view="table")
    if not r.check("design results read", summary.get("status") == "ok"
                   and table.get("status") == "ok", str(summary.get("error"))):
        return
    s = summary["summary"]
    raw = anl_design(FRAME)
    top = max(raw, key=lambda m: raw[m]["ratio"]) if raw else None
    gov = s.get("governing") or {}
    r.check(f"every member designed ({len(raw)})",
            s.get("members_checked") == len(raw) and len(raw) >= 5, str(s.get("members_checked")))
    r.check("GATE: highest unity ratio member matches the output file",
            gov.get("member") == top, f"tool {gov.get('member')}, output {top}")
    if top is not None:
        r.check("GATE: highest ratio matches the output file (3 decimals)",
                abs(gov.get("ratio", -1) - raw[top]["ratio"]) <= 0.0006,
                f"tool {gov.get('ratio')}, output {raw[top]['ratio']}")
        r.check("GATE: governing clause matches the output file",
                gov.get("clause") == raw[top]["clause"],
                f"tool {gov.get('clause')!r}, output {raw[top]['clause']!r}")
        r.check("governing load case matches", gov.get("load_case") == raw[top]["load_case"])
    r.check("OpenSTAAD ratio agrees with the output file for every member",
            summary.get("mismatches") == [] and all(
                row.get("ratio_source") == "OpenSTAAD" for row in table.get("rows", [])),
            str(summary.get("mismatches")))
    r.check("summary lists failing members and clauses",
            isinstance(s.get("by_clause"), list) and s.get("count_failing") == sum(
                1 for v in raw.values() if v["status"] == "FAIL"), str(s.get("by_clause")))
    r.log(f"design summary: {s}")

    # stale protection: an edit after the analysis makes the design results unavailable
    out = r.tool("set_analysis_type", analysis="pdelta", iterations=25)
    r.check("results-exist refusal on an input edit", out.get("status") == "confirmation_required")
    out = r.tool("set_analysis_type", analysis="pdelta", iterations=25,
                 confirm_invalidate_results=True)
    r.check("edit after analysis accepted with confirmation", out.get("status") == "ok")
    out = r.tool("get_steel_design_results")
    r.check("design results refused while stale",
            out.get("status") == "error" and out["error"]["code"] == "results_not_available")
    r.tool("open_or_save_model", action="save")


def braced_check() -> None:
    src = latest("phase1_")
    shutil.copyfile(src, BRACED)
    out = r.tool("open_or_save_model", action="open", file_path=BRACED,
                 if_model_open="switch_without_saving")
    if not r.check("braced copy opened", out.get("status") == "ok"):
        return
    r.tool("define_steel_design", code="AISC 360-16", confirm_invalidate_results=True,
           members=[4, 5], parameters=[
               {"parameter": "FYLD", "value": FY},
               {"parameter": "UNT", "value": 0.1, "members": [4, 5]},
               {"parameter": "UNB", "value": 0.1, "members": [4, 5]}])
    out = r.tool("run_analysis", confirm_overwrite_results=True)
    if not r.check("braced check analysed", out.get("outcome") == "completed"):
        return
    out = r.tool("get_steel_design_results", view="table", members=[4])
    row = (out.get("rows") or [{}])[0]
    r.log(f"rafter R1 braced: {row}")
    r.bench("Rafter R1 1.2D+1.6L moment in the design output (kN-m)", 1.2 * 1.864 + 1.6 * 45,
            abs(row["MZ"]) if "MZ" in row else None, 0.01)
    mu = abs(row.get("MZ", 74.24))
    r.bench("Rafter R1 braced, AISC F2.1: Mu / (0.9 Fy Zx)", mu / (0.9 * FY * ZX_IPE300),
            row.get("ratio"), 0.01)
    # With Pr ~ 0 the H1-1b interaction reduces to Mr / Mc, so either clause may be reported.
    r.check("braced rafter governed by flexure (F2 or H1-1b with Pr ~ 0)",
            str(row.get("clause", "")).startswith(("Cl.F2", "Eq.H1-1b")), str(row.get("clause")))


def pdelta_check() -> None:
    member_model(CANT, "P-Delta cantilever", "1 FIXED",
                 "LOAD 1 LOADTYPE Dead  TITLE P AND H\nJOINT LOAD\n11 FY -100\n11 FX 5")
    out = r.tool("open_or_save_model", action="open", file_path=CANT,
                 if_model_open="switch_without_saving")
    if not r.check("cantilever opened", out.get("status") == "ok"):
        return
    r.tool("run_analysis")
    P, H, L = 100.0, 5.0, 10.0
    EI = E * IZ

    def tip() -> float | None:
        out = r.tool("query_results_table", result_type="node_displacements",
                     load_cases_or_combos=["P AND H"], filters={"node": "11", "units": "kN_m"})
        rows = out.get("rows") or []
        return rows[0]["DX"] if rows else None

    r.bench("Cantilever linear tip deflection H L^3 / 3EI (m)", H * L ** 3 / (3 * EI), tip(), 0.01)
    out = r.tool("set_analysis_type", analysis="pdelta", iterations=30,
                 confirm_invalidate_results=True)
    r.check("cantilever switched to PDELTA 30", out.get("status") == "ok", str(out.get("error")))
    out = r.tool("run_analysis", confirm_overwrite_results=True)
    r.check("P-Delta run completed", out.get("outcome") == "completed")
    k = math.sqrt(P / EI)
    r.bench("Cantilever P-Delta tip deflection, exact H/(kP)(tan kL - kL) (m)",
            H / (k * P) * (math.tan(k * L) - k * L), tip(), 0.01)


def buckling_check() -> None:
    member_model(COLUMN, "buckling column", "1 PINNED\n11 FIXED BUT FY MX MZ",
                 "LOAD 1 LOADTYPE Dead  TITLE AXIAL\nJOINT LOAD\n11 FY -100")
    out = r.tool("open_or_save_model", action="open", file_path=COLUMN,
                 if_model_open="switch_without_saving")
    if not r.check("column opened", out.get("status") == "ok"):
        return
    out = r.tool("set_analysis_type", analysis="buckling", buckling_steps=40)
    r.check("buckling analysis set", out.get("status") == "ok"
            and out.get("analysis_command") == "PERFORM BUCKLING ANALYSIS MAXSTEP 40",
            str(out.get("error", out.get("analysis_command"))))
    out = r.tool("run_analysis")
    r.check("buckling run completed", out.get("outcome") == "completed")
    out = r.tool("get_buckling_factors")
    case = (out.get("cases") or [{}])[0]
    r.check("buckling converged", case.get("converged") is True, str(case))
    r.bench("Pinned column buckling factor, Euler pi^2 E Iy / L^2 / P",
            math.pi ** 2 * E * IY / 100.0 / 100.0, case.get("buckling_factor"), 0.01)


def modal_check() -> None:
    member_model(MODAL, "modal cantilever", "1 FIXED",
                 "LOAD 1 LOADTYPE Dead  TITLE MASS\nSELFWEIGHT X 1\nSELFWEIGHT Z 1")
    out = r.tool("open_or_save_model", action="open", file_path=MODAL,
                 if_model_open="switch_without_saving")
    if not r.check("modal cantilever opened", out.get("status") == "ok"):
        return
    out = r.tool("set_analysis_type", analysis="modal", mass_case="MASS", modes=4)
    r.check("modal set through the tool", out.get("status") == "ok"
            and out.get("modal") == {"mass_case": 1, "modes": 4}, str(out.get("error")))
    out = r.tool("run_analysis")
    r.check("modal run completed", out.get("outcome") == "completed")
    out = r.tool("query_results_table", result_type="modal_frequencies", max_rows=4)
    modes = {x["mode"]: x["frequency_hz"] for x in out.get("rows", [])}
    mass = 76.8195 / 9.80665 * AREA

    def freq(inertia: float) -> float:
        return 1.875104 ** 2 / (2 * math.pi) * math.sqrt(E * inertia / (mass * 10.0 ** 4))

    r.bench("Modal via set_analysis_type: f1 weak axis (Hz)", freq(IY), modes.get(1), 0.02)
    r.bench("Modal via set_analysis_type: f2 strong axis (Hz)", freq(IZ), modes.get(2), 0.02)


def switch_check() -> None:
    """Default code, then switching AISC -> EN 1993-1-1 -> BS 5950 -> AISC on one model, each
    run by STAAD.Pro's design engine; the yield stress follows every switch."""
    shutil.copyfile(latest("phase1_"), SWITCH)
    out = r.tool("open_or_save_model", action="open", file_path=SWITCH,
                 if_model_open="switch_without_saving")
    if not r.check("switch model opened", out.get("status") == "ok"):
        return
    out = r.tool("define_steel_design", parameters=[{"parameter": "FYLD", "value": FY},
                                                    {"parameter": "TRACK", "value": 2}])
    r.check("no code named: AISC 360-16 by default",
            out.get("code") == "AISC 360-16" and out.get("code_source") == "default",
            str(out.get("error", out.get("code"))))
    steps = [("EN 1993-1-1", "EN 1993-1-1:2005", r"Design Strength\s*\(py\)\s*=\s*275\b",
              "FYLD -> PY"),
             ("BS 5950", "BSI", r"Design Strength\s*\(py\)\s*=\s*275\b", None),
             ("AISC 360-16", "AISC 360-16", r"Fyld:\s*275000", "PY -> FYLD")]
    for code, title, yield_pattern, renamed in [(None, "AISC 360-16", r"Fyld:\s*275000", None)] + steps:
        if code is not None:
            out = r.tool("define_steel_design", code=code, confirm_invalidate_results=True)
            ok = out.get("status") == "ok" and out.get("code") == code
            if renamed:
                ok = ok and any(x.startswith(renamed) for x in
                                (out.get("carried_over") or {}).get("renamed", []))
            r.check(f"switched to {code}, yield stress carried over", ok,
                    str(out.get("error", out.get("carried_over"))))
        out = r.tool("run_analysis", confirm_overwrite_results=True)
        anl = open(os.path.splitext(SWITCH)[0] + ".ANL", encoding="latin-1").read()
        r.check(f"{title}: STAAD.Pro ran the {code or 'default'} check with fy 275 MPa",
                out.get("outcome") == "completed"
                and re.search(r"CODE CHECKING\s*-\s*\(?\s*" + re.escape(title), anl) is not None
                and re.search(yield_pattern, anl) is not None,
                str(out.get("analysis_status")))
        res = r.tool("get_steel_design_results")
        summary = res.get("summary") or {}
        r.check(f"{title}: results read ({summary.get('members_checked')} members)",
                res.get("status") == "ok" and summary.get("members_checked", 0) >= 5
                and res.get("mismatches") == [], str(res.get("error", summary.get("governing"))))
        r.log(f"{title} governing: {summary.get('governing')}")


def main() -> int:
    fault = open(os.path.join(HERE, "phase4_fault.txt"), "w", encoding="utf-8")
    faulthandler.enable(fault, all_threads=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("phase4_frame_", "phase4_braced_", "phase4_pdelta_", "phase4_buckling_",
                       "phase4_modal_", "phase4_switch_"))
    r.log(f"Phase 4 live test - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    import tools_impl as server
    try:
        gate_frame()
        braced_check()
        pdelta_check()
        buckling_check()
        modal_check()
        switch_check()
    except Exception:                            # noqa: BLE001
        import traceback
        r.check("no unexpected exception", False, traceback.format_exc())
    finally:
        server.get_bridge().close()
        write_bench_section(
            "phase4", "Phase 4: advanced analysis and steel design",
            f"Run {time.strftime('%Y-%m-%d %H:%M')}. Steel S275 (Fy 275 MPa), E 205 GPa. "
            "Code check AISC 360-16 LRFD. Cantilever and column: 10 m HE200B, 10 elements.",
            r.bench_rows)
    return r.finish("PHASE 4 TEST")


if __name__ == "__main__":
    sys.exit(main())
