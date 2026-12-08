"""Phase 4 probe: P-Delta, buckling and steel-design paths on STAAD.Pro 2025.

Nothing here is kept: every model is a new file in live_test/work named probe4_*.
Writes live_test/diag_phase4_log.txt.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
from harness import WORK_DIR, Run, latest  # noqa: E402
import server  # noqa: E402

r = Run("diag_phase4")
b = server.get_bridge()
STAMP = time.strftime("%Y%m%d_%H%M%S")
w = r.log


def raw(group, method, *args):
    return b.submit("_call", group, method, *args).result()


def safe(label, fn):
    try:
        value = fn()
        w(f"{label}: {value!r}")
        return value
    except Exception as exc:  # noqa: BLE001
        w(f"{label}: ERROR {type(exc).__name__}: {exc}")
        return None


def dump_std(path, label, start_pattern=r"^(LOAD COMB|PERFORM|PDELTA|PARAMETER|REPEAT)"):
    w(f"\n===== {label}: {os.path.basename(path)}")
    try:
        lines = open(path, encoding="utf-8", errors="ignore").read().splitlines()
    except OSError as exc:
        w(f"cannot read: {exc}")
        return
    first = next((i for i, x in enumerate(lines) if re.match(start_pattern, x.strip(), re.I)), 0)
    for line in lines[first:]:
        w("   | " + line)


def dump_anl(path, patterns=("BUCK", "RATIO", "CODE CHECK", "STEEL", "ERROR", "WARNING", "PDELTA",
                             "P-DELTA", "CONVERG", "ITERATION"), context=4, tail=40, design_lines=160):
    anl = os.path.splitext(path)[0] + ".ANL"
    w(f"\n----- ANL {os.path.basename(anl)}")
    try:
        lines = open(anl, encoding="latin-1", errors="ignore").read().splitlines()
    except OSError as exc:
        w(f"cannot read: {exc}")
        return
    shown = set()
    for i, line in enumerate(lines):
        up = line.upper()
        if any(p in up for p in patterns):
            for j in range(max(0, i - 1), min(len(lines), i + context)):
                if j not in shown:
                    shown.add(j)
                    w(f"{j:5d}: {lines[j]}")
        if len(shown) > 400:
            break
    # The whole design block, if any.
    start = next((i for i, x in enumerate(lines) if "MEMBER     TABLE" in x.upper()
                  or "STAAD.PRO CODE CHECKING" in x.upper() or "STAAD.PRO MEMBER SELECTION" in x.upper()), None)
    if start is not None:
        w("\n----- design block")
        for j in range(start, min(len(lines), start + design_lines)):
            w(f"{j:5d}: {lines[j]}")
    w("\n----- tail")
    for j in range(max(0, len(lines) - tail), len(lines)):
        w(f"{j:5d}: {lines[j]}")


def typeinfo(group, names):
    """Parameter names and counts from IDispatch type info, when STAAD exposes it."""
    def work():
        obj = b._group(group)
        com = obj._comobj
        ti = com.GetTypeInfo(0)
        attr = ti.GetTypeAttr()
        found = {}
        for i in range(attr.cFuncs):
            fd = ti.GetFuncDesc(i)
            nm = ti.GetNames(fd.memid, fd.cParams + 1)
            if nm and nm[0] in names:
                types = [fd.lprgelemdescParam[k].tdesc.vt for k in range(fd.cParams)]
                flags = [fd.lprgelemdescParam[k]._.paramdesc.wParamFlags for k in range(fd.cParams)]
                found[nm[0]] = {"params": nm[1:], "vt": types, "flags": flags,
                                "ret_vt": fd.elemdescFunc.tdesc.vt}
        return attr.cFuncs, found
    return b._worker.submit(work).result()


def has(group, name):
    return b.submit("_supports", group, name).result()


def open_model(path):
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    return out.get("status") == "ok"


def write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


COLUMN = """STAAD SPACE
START JOB INFORMATION
JOB NAME probe4 {name}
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
LOAD 1 LOADTYPE Dead  TITLE AXIAL
JOINT LOAD
11 FY -{p}{lateral}
{analysis}
FINISH
"""


def column(name, supports, p, lateral, analysis):
    joints = "; ".join(f"{i + 1} 0 {i} 0" for i in range(11)) + ";"
    members = "; ".join(f"{i + 1} {i + 1} {i + 2}" for i in range(10)) + ";"
    path = os.path.join(WORK_DIR, f"probe4_{name}_{STAMP}.std")
    write(path, COLUMN.format(name=name, joints=joints, members=members, supports=supports, p=p,
                              lateral=f"\n11 FX {lateral}" if lateral else "", analysis=analysis))
    return path


def node_disp(case, node):
    out = r.tool("query_results_table", result_type="node_displacements",
                 load_cases_or_combos=[case], filters={"node": str(node), "units": "kN_m"})
    return (out.get("rows") or [None])[0]


def run(path, label):
    ok = open_model(path)
    out = r.tool("run_analysis", confirm_overwrite_results=True)
    w(f"[{label}] open {ok}, outcome {out.get('outcome')}, status {out.get('analysis_status')}")
    return out


def main():
    os.makedirs(WORK_DIR, exist_ok=True)
    for old in glob.glob(os.path.join(WORK_DIR, "probe4_*")):
        try:
            os.remove(old)
        except OSError:
            pass
    w(f"Phase 4 probe {time.strftime('%Y-%m-%d %H:%M:%S')}")

    # ---------------------------------------------------------------- names
    names = {
        "Command": ["PerformAnalysis", "PerformPDeltaAnalysisConverge",
                    "PerformPDeltaAnalysisNoConverge", "PerformBucklingAnalysis",
                    "PerformBucklingAnalysisEx", "CreateSteelDesignCommand",
                    "PerformDirectAnalysis", "PerformNonlinearAnalysis", "PerformCableAnalysis",
                    "PerformModalAnalysis", "SetModalCalculation", "PerformImperfectionAnalysis",
                    "PerformPDeltaKGAnalysis", "PerformPDeltaAnalysisKG", "AddAnalysisCommand",
                    "CreateDesignBrief", "PerformSteelDesign", "CheckCode", "DeleteAnalysisCommand"],
        "Output": ["GetMemberSteelDesignRatio", "GetMemberSteelDesignResults",
                   "GetMemberDesignRatio", "GetSteelDesignResults", "GetBucklingFactor",
                   "GetBucklingFactors", "GetNoOfBucklingModes", "GetBucklingLoadFactor",
                   "GetMemberSteelDesignResult", "GetSteelDesignParameters",
                   "GetMemberCriticalClause", "GetDesignResults", "GetNodeDisplacements",
                   "GetModalMassParticipationFactors", "GetAnalysisResultsFlag"],
        "Design": ["CreateSteelDesignParameter", "AssignDesignParameter", "SetDesignCode"],
        "Property": ["AssignDesignParameter", "CreateDesignParameter"],
        "Load": ["AddResponseSpectrumLoadEx", "AddResponseSpectrumLoad", "AddWindLoad",
                 "AddWindDefinition", "CreateNewReferenceLoad", "AddRepeatLoad",
                 "AddLoadAndFactorToRepeatLoad", "SetReferenceLoadActive", "AddSeismicLoad",
                 "AddUBCLoad", "AddIBCLoad", "CreateRepeatLoad", "AddNotionalLoad"],
        "Root": ["GetFullJobInfo", "SetFullJobInfo", "CloseSTAADFile", "OpenSTAADFile",
                 "GetSTAADFileFolder", "GetMainWindowHandle", "RunMacro", "ReloadModel"],
    }

    # ---------------------------------------------------------------- frame (API path)
    src = latest("phase1_")
    w(f"phase1 frame: {src}")
    frame = os.path.join(WORK_DIR, f"probe4_frameapi_{STAMP}.std")
    shutil.copyfile(src, frame)
    if open_model(frame):
        for group, items in names.items():
            w(f"\n{group}: " + ", ".join(f"{n}={has(group, n)}" for n in items))
        for group in ("Command", "Output"):
            safe(f"typeinfo {group}", lambda group=group: typeinfo(group, set(names[group])))
        dump_std(frame, "frame as copied", start_pattern=r"^LOAD COMB")
        safe("PerformPDeltaAnalysisNoConverge(5, 0)",
             lambda: raw("Command", "PerformPDeltaAnalysisNoConverge", 5, 0))
        safe("save", lambda: b.submit("_save_active").result())
        dump_std(frame, "after NoConverge(5,0)", start_pattern=r"^LOAD COMB")
        safe("PerformPDeltaAnalysisConverge(5, 0)",
             lambda: raw("Command", "PerformPDeltaAnalysisConverge", 5, 0))
        for args in ((), (0,), (1, 0), (4, 0), (4, 0, 0), (1, 4, 0)):
            safe(f"PerformBucklingAnalysis{args}",
                 lambda args=args: raw("Command", "PerformBucklingAnalysis", *args))
        safe("save", lambda: b.submit("_save_active").result())
        dump_std(frame, "after buckling attempts", start_pattern=r"^LOAD COMB")

        m = b._m
        for args in (
                (0, 0, m.long_array([0]), m.double_array([0.0]), "", m.long_array([1, 2, 3])),
                (1, 1, m.long_array([0]), m.double_array([275000.0]), "", m.long_array([1, 2, 3])),
                (7, 1, m.long_array([0]), m.double_array([275000.0]), "", m.long_array([1, 2, 3]))):
            safe(f"CreateSteelDesignCommand code={args[0]} cmd={args[1]}",
                 lambda args=args: raw("Command", "CreateSteelDesignCommand", *args))
        safe("save", lambda: b.submit("_save_active").result())
        dump_std(frame, "after CreateSteelDesignCommand attempts", start_pattern=r"^LOAD COMB")

    # ---------------------------------------------------------------- frame (.std path)
    base_text = open(src, encoding="utf-8", errors="ignore").read()
    body = base_text[:base_text.upper().rfind("PERFORM ANALYSIS")]
    designs = {
        "aisc": "UNIT METER KN\nPARAMETER 1\nCODE AISC UNIFIED 2016\nFYLD 275000 ALL\n"
                "TRACK 2 ALL\nCHECK CODE ALL\n",
        "ec3": "UNIT METER KN\nPARAMETER 1\nCODE EN 1993-1-1:2005\nFYLD 275000 ALL\n"
               "TRACK 2 ALL\nCHECK CODE ALL\n",
        "bs": "UNIT METER KN\nPARAMETER 1\nCODE BS5950\nPY 275000 ALL\nTRACK 2 ALL\n"
              "CHECK CODE ALL\n",
    }
    for key, block in designs.items():
        path = os.path.join(WORK_DIR, f"probe4_frame{key}_{STAMP}.std")
        write(path, body + "PERFORM ANALYSIS\n" + block + "FINISH\n")
        run(path, f"frame {key}")
        for member in range(1, 8):
            def ratio(member=member):
                out = b._m.out_double()
                rv = raw("Output", "GetMemberSteelDesignRatio", member, out.ref)
                return rv, out.value
            safe(f"{key} GetMemberSteelDesignRatio({member})", ratio)
        dump_anl(path, patterns=("ERROR", "WARNING", "**"))

    # REPEAT LOAD conversion + PDELTA 10 + design
    rep = re.sub(r"LOAD COMB (\d+) (.*)\n", lambda mo: f"LOAD {mo.group(1)} TITLE {mo.group(2)}\nREPEAT LOAD\n",
                 body)
    path = os.path.join(WORK_DIR, f"probe4_framerepeat_{STAMP}.std")
    write(path, rep + "PDELTA 10 ANALYSIS SMALLDELTA\n" + designs["aisc"] + "FINISH\n")
    dump_std(path, "repeat-load frame", start_pattern=r"^LOAD 1")
    run(path, "frame repeat pdelta aisc")
    dump_anl(path, patterns=("ERROR", "WARNING", "PDELTA", "P-DELTA", "CONVERG", "ITERAT"))

    # ---------------------------------------------------------------- buckling column
    pin = "1 PINNED\n11 FIXED BUT FY MX MZ"
    for key, analysis in (("buck", "PERFORM BUCKLING ANALYSIS"),
                          ("buckmax", "PERFORM BUCKLING ANALYSIS MAXSIGN 4"),
                          ("buckeig", "PERFORM BUCKLING EIGEN")):
        path = column(key, pin, 100, None, analysis)
        run(path, key)
        dump_anl(path, patterns=("BUCK", "FACTOR", "ERROR", "WARNING", "MODE"))
        for name in ("GetBucklingFactor", "GetNoOfBucklingModes", "GetBucklingFactors"):
            if has("Output", name):
                safe(f"{key} {name}(1)", lambda name=name: raw("Output", name, 1))
        safe(f"{key} GetNoOfModesExtracted", lambda: raw("Output", "GetNoOfModesExtracted"))

    # ---------------------------------------------------------------- P-Delta cantilever
    fixed = "1 FIXED"
    for key, analysis in (("lin", "PERFORM ANALYSIS"), ("pd30", "PDELTA 30 ANALYSIS SMALLDELTA"),
                          ("pdkg", "PDELTA KG ANALYSIS"), ("pd30l", "PDELTA 30 ANALYSIS LARGEDELTA"),
                          ("pdconv", "PDELTA 30 ANALYSIS CONVERGE 30")):
        path = column(key, fixed, 100, 5, analysis)
        run(path, key)
        w(f"{key} tip: {node_disp('AXIAL', 11)}")
        dump_anl(path, patterns=("ERROR", "WARNING", "PDELTA", "P-DELTA", "CONVERG", "ITERAT"),
                 tail=15)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        w(traceback.format_exc())
    finally:
        try:
            b.close()
        except Exception:  # noqa: BLE001
            pass
    w("PROBE DONE")
