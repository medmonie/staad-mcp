"""
api_function_probe4.py  (functional probe, round 4: getting a real picture out of View.ExportView)
=================================================================================================

Round 3 found ExportView codes 0-3 (BMP, JPG, TGA, TIF) write a file in about 30 ms, but the pictures
were blank (axis triad only). This round, on the analysed Phase 1 frame:
* lists the windows (GetWindowCount, GetWindowTitle) and exports a JPG from each after
  SetActiveWindow, with a pause after ZoomExtentsMainView / RefreshView;
* exports after 0.5 s and 2 s pauses;
* tries SetDiagramMode codes 0-25 (on, refresh) with a 1.5 s pause, one JPG each, to be looked at;
* tries SetInterfaceMode / SetModeSectionPage values that open the post-processing page.
Pictures: live_test/work/probe4_views; report live_test/function_probe4_2025.md / .json.
"""
from __future__ import annotations

import glob
import json
import os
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
r = Run("api_function_probe4")
RESULTS: list[dict] = []
VIEWS = os.path.join(WORK_DIR, "probe4_views")


def com(job):
    bridge = server.get_bridge()
    bridge.get_model_status()
    return bridge._worker.submit(job, bridge).result()


def call(label: str, method: str, *args):
    def job(b):
        try:
            return {"ok": True, "return": repr(b._call("View", method, *args))}
        except Exception as exc:                        # noqa: BLE001
            return {"ok": False, "error": str(exc)[:300]}
    row = com(job)
    row.update({"step": label, "call": f"{method}{args}"})
    RESULTS.append(row)
    r.log(json.dumps(row)[:600])
    return row


def export(name: str, pause: float = 1.0) -> dict:
    time.sleep(pause)
    path = os.path.join(VIEWS, name + ".jpg")
    if os.path.exists(path):
        os.remove(path)
    row = call(f"export {name}", "ExportView", VIEWS + os.sep, name, 1, True)
    row["file"] = os.path.getsize(path) if os.path.exists(path) else None
    return row


def main() -> int:
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("probe4_",))
    shutil.rmtree(VIEWS, ignore_errors=True)
    os.makedirs(VIEWS, exist_ok=True)
    src = latest("phase1_")
    if not r.check("Phase 1 frame found", bool(src)):
        return r.finish("FUNCTIONAL PROBE 4")
    path = os.path.join(WORK_DIR, f"probe4_frame_{STAMP}.std")
    shutil.copyfile(src, path)
    r.tool("open_or_save_model", action="open", file_path=path, if_model_open="switch_without_saving")
    r.tool("run_analysis", confirm_overwrite_results=True, add_perform_analysis_if_missing=True)
    try:
        count = com(lambda b: b._call("View", "GetWindowCount"))
        titles = []
        for i in range(0, int(count) + 1):
            row = call(f"title {i}", "GetWindowTitle", i)
            titles.append(row.get("return"))
        call("isometric", "ShowIsometric")
        call("zoom", "ZoomExtentsMainView")
        call("refresh", "RefreshView")
        export("A_now", 0.0)
        export("B_after_0_5s", 0.5)
        export("C_after_2s", 2.0)
        for i in range(0, int(count) + 1):
            call(f"activate {i}", "SetActiveWindow", i)
            call("zoom", "ZoomExtentsMainView")
            export(f"D_window{i}", 1.5)
        call("activate 1", "SetActiveWindow", 1)
        for mode in (0, 1, 2, 3, 4, 5):
            call(f"interface mode {mode}", "SetInterfaceMode", mode)
            export(f"E_interface{mode}", 2.0)
        call("interface mode 0", "SetInterfaceMode", 0)
        call("isometric", "ShowIsometric")
        call("zoom", "ZoomExtentsMainView")
        for code in range(0, 26):
            on = call(f"diagram {code} on", "SetDiagramMode", code, True, True)
            if on.get("ok"):
                export(f"F_diagram{code:02d}", 1.5)
                call(f"diagram {code} off", "SetDiagramMode", code, False, True)
    except Exception:                                   # noqa: BLE001
        r.check("probe ran", False, traceback.format_exc())
    with open(os.path.join(HERE, "function_probe4_2025.json"), "w", encoding="utf-8") as handle:
        json.dump({"run": STAMP, "results": RESULTS}, handle, indent=1, default=str)
    lines = ["# Functional probe round 4 (ExportView pictures)", "", "| Step | Call | Result | File |",
             "|---|---|---|---|"]
    for row in RESULTS:
        lines.append(f"| {row['step']} | {row['call'][:80]} | "
                     f"{row.get('return', row.get('error'))} | {row.get('file', '')} |")
    with open(os.path.join(HERE, "function_probe4_2025.md"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    r.check("report written", True)
    return r.finish("FUNCTIONAL PROBE 4")


if __name__ == "__main__":
    sys.exit(main())
