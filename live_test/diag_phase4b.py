"""Phase 4 probe 2: does silent mode stop the 'errors found in input file' dialog on open,
which EC3 parameter sets the yield stress, and is 'LOAD n LOADTYPE None TITLE t' accepted
with REPEAT LOAD. Writes live_test/diag_phase4b_log.txt."""
from __future__ import annotations

import glob
import os
import re
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from harness import WORK_DIR, Run, latest  # noqa: E402
import server  # noqa: E402

r = Run("diag_phase4b")
b = server.get_bridge()
STAMP = time.strftime("%Y%m%d_%H%M%S")
w = r.log


def raw(group, method, *args):
    return b.submit("_call", group, method, *args).result()


def silent_open(path, wait=45):
    """Open with silent mode on, a single request, and report whether it opened."""
    def work():
        b._attach(require_model=False)
        b._set_silent(True)
        try:
            b._call("Root", "OpenSTAADFile", path)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                time.sleep(0.5)
                try:
                    current = b._read_model_path()
                except Exception:  # noqa: BLE001
                    current = ""
                if current and os.path.normcase(os.path.abspath(current)) == \
                        os.path.normcase(os.path.abspath(path)):
                    b._model_path = current
                    return True, round(wait - (deadline - time.monotonic()), 1)
            return False, wait
        finally:
            b._set_silent(False)
    return b._worker.submit(work).result()


def write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def main():
    for old in glob.glob(os.path.join(WORK_DIR, "probe4b_*")):
        try:
            os.remove(old)
        except OSError:
            pass
    src = latest("phase1_")
    base = open(src, encoding="utf-8", errors="ignore").read()
    body = base[:base.upper().rfind("PERFORM ANALYSIS")]
    w(f"probe 4b {time.strftime('%H:%M:%S')} from {src}")

    # (a) a file with an input warning, opened in silent mode
    path = os.path.join(WORK_DIR, f"probe4b_warn_{STAMP}.std")
    write(path, body + "PDELTA 30 ANALYSIS CONVERGE 30\nFINISH\n")
    r.tool("new_model", file_path=os.path.join(WORK_DIR, f"probe4b_blank_{STAMP}.std"),
           units="kN_m", if_model_open="switch_without_saving")
    raw("Root", "CloseSTAADFile")
    w(f"(a) silent open of a file with an input warning: {silent_open(path)}")

    # (b) EC3 yield parameter candidates
    for key, lines in (("py", "PY 275000 ALL"), ("sgr", "SGR 1 ALL"),
                       ("fyld", "FYLD 275000 ALL")):
        path = os.path.join(WORK_DIR, f"probe4b_ec3{key}_{STAMP}.std")
        write(path, body + "PERFORM ANALYSIS\nUNIT METER KN\nPARAMETER 1\nCODE EN 1993-1-1:2005\n"
              + lines + "\nTRACK 2 ALL\nCHECK CODE ALL\nFINISH\n")
        b.submit("_set_silent", True).result()
        opened = silent_open(path)
        w(f"(b) EC3 {key}: silent open {opened}")
        if not opened[0]:
            continue
        b.submit("_save_active").result()
        saved = open(path, encoding="utf-8", errors="ignore").read()
        w(f"    saved design block: {saved[saved.find('PARAMETER'):].splitlines()}")
        out = r.tool("run_analysis", confirm_overwrite_results=True)
        w(f"    analysis: {out.get('outcome')} {out.get('analysis_status')}")
        anl = open(os.path.splitext(path)[0] + ".ANL", encoding="latin-1").read()
        for pat in (r"Grade of steel\s*=.*", r"Design Strength\s*\(py\)\s*=.*", r"\*\*\*\*.*ERROR.*",
                    r"\*\*WARNING.*"):
            w(f"    {pat}: {re.findall(pat, anl)[:3]}")

    # (c) LOADTYPE None + REPEAT LOAD
    rep = re.sub(r"LOAD COMB (\d+) (.*)\n",
                 lambda mo: f"LOAD {mo.group(1)} LOADTYPE None TITLE {mo.group(2)}\nREPEAT LOAD\n",
                 body)
    path = os.path.join(WORK_DIR, f"probe4b_repeat_{STAMP}.std")
    write(path, rep + "PDELTA 10 ANALYSIS\nFINISH\n")
    opened = silent_open(path)
    w(f"(c) LOADTYPE None repeat: silent open {opened}")
    if opened[0]:
        out = r.tool("get_model_status")
        w(f"    counts {out.get('counts')}")
        out = r.tool("list_definitions", max_items=20)
        w(f"    load cases {out.get('load_cases')}")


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
