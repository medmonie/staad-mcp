"""
api_function_probe3.py  (functional probe, round 3: Phase 5 View, Table and job info)
=====================================================================================

On a copy of the Phase 1 frame (analysed), records on STAAD.Pro 2025:
* Root.GetFullJobInfo / SetFullJobInfo: the 13 fields, and the JOB INFORMATION lines they write;
* View.ExportView(folder, name, format code, overwrite): which codes write a file, and its type;
* View.SetDiagramMode(code, on, refresh) and View.SetLabel(code, on): which codes change the exported
  picture (each picture is kept in live_test/work/probe3_views for a look);
* Table.CreateReport / AddTable / SetCellValue / SaveReport / SaveTable: what they return and which
  files they write.
Output: live_test/function_probe3_2025.json and .md.

    server\\.venv\\Scripts\\python live_test\\api_function_probe3.py
"""
from __future__ import annotations

import glob
import hashlib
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
r = Run("api_function_probe3")
RESULTS: list[dict] = []
VIEWS = os.path.join(WORK_DIR, "probe3_views")
IMAGE_EXT = (".png", ".bmp", ".jpg", ".jpeg", ".tif", ".tiff", ".gif", ".emf", ".wmf", ".dxf",
             ".pdf", ".svg")


def com(job):
    bridge = server.get_bridge()
    bridge.get_model_status()
    return bridge._worker.submit(job, bridge).result()


def record(function: str, form: str, build) -> dict:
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
    RESULTS.append(row)
    r.log(json.dumps(row, default=str)[:1500])
    return row


def files_since(folders, since: float) -> list[list]:
    found = []
    for folder in folders:
        for path in glob.glob(os.path.join(folder, "**", "*"), recursive=True):
            try:
                if os.path.isfile(path) and os.path.getmtime(path) >= since - 1:
                    found.append([path, os.path.getsize(path)])
            except OSError:
                pass
    return found


def digest(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.md5(handle.read()).hexdigest()


def open_frame() -> str | None:
    src = latest("phase1_")
    if not r.check("Phase 1 frame found", bool(src)):
        return None
    path = os.path.join(WORK_DIR, f"probe3_frame_{STAMP}.std")
    shutil.copyfile(src, path)
    out = r.tool("open_or_save_model", action="open", file_path=path,
                 if_model_open="switch_without_saving")
    if not r.check("frame copy opened", out.get("status") == "ok"):
        return None
    out = r.tool("run_analysis", confirm_overwrite_results=True, add_perform_analysis_if_missing=True)
    r.check("analysis completed", out.get("outcome") == "completed")
    return path


# ---------------------------------------------------------------- job info
def job_info(path: str) -> None:
    def get(b):
        outs = [b._m.out_bstr() for _ in range(13)]
        rc = b._call("Root", "GetFullJobInfo", *[o.ref for o in outs])
        return rc, [o.value for o in outs]
    record("GetFullJobInfo", "13 text outputs (before)", get)
    values = [f"F{i:02d} probe" for i in range(1, 14)]
    values[3] = "07-Dec-26"
    values[9] = "08-Dec-26"
    values[11] = "09-Dec-26"
    record("SetFullJobInfo", "13 texts", lambda b: (b._call("Root", "SetFullJobInfo", *values), []))
    record("GetFullJobInfo", "13 text outputs (after)", get)

    def save(b):
        b._save_active()
        return None, []
    record("save", "after SetFullJobInfo", save)
    with open(path, encoding="latin-1") as handle:
        text = handle.read()
    block = re.search(r"START JOB INFORMATION(.*?)END JOB INFORMATION", text, re.S | re.I)
    RESULTS.append({"function": "JOB INFORMATION block", "form": "after save", "ok": True,
                    "outputs": block.group(1).strip().splitlines() if block else None})


# ---------------------------------------------------------------- view export
def views() -> None:
    os.makedirs(VIEWS, exist_ok=True)
    for f in glob.glob(os.path.join(VIEWS, "*")):
        try:
            os.remove(f)
        except OSError:
            pass
    record("ShowIsometric+ZoomExtentsMainView", "()", lambda b: (
        [b._call("View", "ShowIsometric"), b._call("View", "ZoomExtentsMainView"),
         b._call("View", "RefreshView")], []))
    record("GetInterfaceMode", "()", lambda b: (b._call("View", "GetInterfaceMode"), []))
    record("GetWindowCount", "()", lambda b: (b._call("View", "GetWindowCount"), []))
    good: dict[int, str] = {}
    folder = VIEWS if VIEWS.endswith(os.sep) else VIEWS + os.sep
    for code in range(0, 10):
        since = time.time()

        def export(b, code=code):
            return b._call("View", "ExportView", folder, f"fmt{code}", code, True), []
        row = record("ExportView", f"(folder\\, 'fmt{code}', {code}, True)", export)
        made = files_since([VIEWS], since)
        row["files"] = made
        if made:
            good[code] = made[0][0]
    # without the trailing separator, and a name with an extension
    since = time.time()
    record("ExportView", "(folder without separator, 'nosep', 0, True)",
           lambda b: (b._call("View", "ExportView", VIEWS, "nosep", 0, True), []))
    RESULTS[-1]["files"] = files_since([VIEWS], since)
    RESULTS.append({"function": "ExportView summary", "form": "codes that wrote a file", "ok": True,
                    "outputs": {str(k): v for k, v in good.items()}})
    if not good:
        return
    code = next((c for c, p in good.items() if p.lower().endswith(".png")), next(iter(good)))
    ext = os.path.splitext(good[code])[1]

    def shot(name: str) -> str | None:
        since = time.time()
        com(lambda b: (b._call("View", "RefreshView"),
                       b._call("View", "ExportView", folder, name, code, True)))
        made = files_since([VIEWS], since)
        return made[0][0] if made else None

    base = shot("base")
    base_hash = digest(base) if base else None
    for group, method, args_on, args_off in (
            ("diagram", "SetDiagramMode", lambda c: (c, True, True), lambda c: (c, False, True)),
            ("label", "SetLabel", lambda c: (c, True), lambda c: (c, False))):
        changed = []
        for c in range(0, 40):
            try:
                com(lambda b, c=c: b._call("View", method, *args_on(c)))
            except Exception as exc:                    # noqa: BLE001
                RESULTS.append({"function": method, "form": f"code {c} on", "ok": False,
                                "error": str(exc)[:200]})
                continue
            img = shot(f"{group}{c:02d}")
            if img and base_hash and digest(img) != base_hash:
                changed.append([c, os.path.basename(img), os.path.getsize(img)])
            elif img:
                try:
                    os.remove(img)
                except OSError:
                    pass
            try:
                com(lambda b, c=c: b._call("View", method, *args_off(c)))
            except Exception:                           # noqa: BLE001
                pass
        RESULTS.append({"function": method, "form": "codes 0-39 that change the picture",
                        "ok": True, "outputs": changed, "format_code": code, "ext": ext})
        r.log(f"{method} changed: {changed}")
    for name, method in (("front", "ShowFront"), ("plan", "ShowPlan"), ("right", "ShowRight")):
        com(lambda b, m=method: (b._call("View", m), b._call("View", "ZoomExtentsMainView")))
        shot(f"dir_{name}")


# ---------------------------------------------------------------- table report
def table_report(path: str) -> None:
    folders = [os.path.dirname(path), os.path.join(os.path.expanduser("~"), "Documents")]
    since = time.time()
    row = record("CreateReport", "('MCP probe report')",
                 lambda b: (b._call("Table", "CreateReport", "MCP probe report"), []))
    rep = row.get("return")
    if not isinstance(rep, int):
        return
    row = record("AddTable", f"({rep}, 'Probe table', 2, 2)",
                 lambda b: (b._call("Table", "AddTable", rep, "Probe table", 2, 2), []))
    tab = row.get("return")
    if isinstance(tab, int):
        record("SetColumnHeader/SetCellValue", "headers and 4 cells", lambda b: (
            [b._call("Table", "SetColumnHeader", rep, tab, 1, "Item"),
             b._call("Table", "SetColumnHeader", rep, tab, 2, "Value"),
             b._call("Table", "SetCellValue", rep, tab, 1, 1, "a"),
             b._call("Table", "SetCellValue", rep, tab, 1, 2, "1.0"),
             b._call("Table", "SetCellValue", rep, tab, 2, 1, "b"),
             b._call("Table", "SetCellValue", rep, tab, 2, 2, "2.0")], []))

        def cell(b):
            o = b._m.out_bstr()
            b._call("Table", "GetCellValue", rep, tab, 2, 2, o.ref)
            return None, [o.value]
        record("GetCellValue", "(rep, tab, 2, 2)", cell)
        record("SaveTable", f"({rep}, {tab})", lambda b: (b._call("Table", "SaveTable", rep, tab), []))
    record("SaveReport", f"({rep})", lambda b: (b._call("Table", "SaveReport", rep), []))
    record("GetReportCount", "()", lambda b: (b._call("Table", "GetReportCount"), []))
    time.sleep(2)
    RESULTS.append({"function": "Table files", "form": "files written since CreateReport",
                    "ok": True, "outputs": files_since(folders, since)[:40]})


def write_report() -> None:
    with open(os.path.join(HERE, "function_probe3_2025.json"), "w", encoding="utf-8") as handle:
        json.dump({"run": STAMP, "results": RESULTS}, handle, indent=1, default=str)
    lines = ["# OpenSTAAD functional probe round 3 (View, Table, job info), STAAD.Pro 2025", "",
             f"Run {time.strftime('%Y-%m-%d %H:%M')}; pictures in live_test/work/probe3_views.", "",
             "| Function | Form | Accepted | Returned |", "|---|---|---|---|"]
    for row in RESULTS:
        what = row.get("error") or {"return": row.get("return"), "out": row.get("outputs"),
                                    "files": row.get("files")}
        text = json.dumps(what, default=str)[:400].replace("|", "/")
        lines.append(f"| {row['function']} | {row['form']} | {'yes' if row.get('ok') else 'no'} | "
                     f"{text} |")
    with open(os.path.join(HERE, "function_probe3_2025.md"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main() -> int:
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("probe3_",))
    r.log(f"OpenSTAAD functional probe round 3 - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    path = open_frame()
    if path:
        for step in (lambda: job_info(path), views, lambda: table_report(path)):
            try:
                step()
            except Exception:                           # noqa: BLE001
                r.check("step ran", False, traceback.format_exc())
            write_report()
    return r.finish("FUNCTIONAL PROBE 3")


if __name__ == "__main__":
    sys.exit(main())
