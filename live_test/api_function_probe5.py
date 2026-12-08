"""
api_function_probe5.py  (functional probe, round 5: diagram scales)
===================================================================

On the latest Phase 5 column (analysed: WIND X, 10 m, base moment 50 kN-m): reads
View.GetScaleCount / GetScaleValues, then for each scale index sets that one value to a tenth
(STAAD.Pro scales are "units per drawing unit": smaller draws larger) and exports a bending-Z BMP;
counts the pixels that differ from the picture at the original scales. Records GetScaleValueByType
for types 0-12 too. Pictures: live_test/work/probe5_views; report function_probe5_2025.md/.json.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("STAAD_MCP_OPEN_TIMEOUT", "300")
from harness import WORK_DIR, Run, latest  # noqa: E402

import tools_impl as server  # noqa: E402

r = Run("api_function_probe5")
OUT: dict = {"rows": []}
VIEWS = os.path.join(WORK_DIR, "probe5_views")


def com(job):
    bridge = server.get_bridge()
    bridge.get_model_status()
    return bridge._worker.submit(job, bridge).result()


def bmp_pixels(path: str) -> bytes:
    with open(path, "rb") as handle:
        data = handle.read()
    offset = int.from_bytes(data[10:14], "little")
    return data[offset:]


def differing(a: str, b: str) -> int:
    pa, pb = bmp_pixels(a), bmp_pixels(b)
    n = min(len(pa), len(pb)) // 3
    return sum(1 for i in range(0, n * 3, 3) if pa[i:i + 3] != pb[i:i + 3])


def shot(name: str, show) -> str:
    out = server.get_bridge().capture_view(view="front", show=show, load_case=1,
                                           image_format="bmp", file_name=name)
    dst = os.path.join(VIEWS, name + ".bmp")
    shutil.copyfile(out["image_file"], dst)
    return dst


def main() -> int:
    shutil.rmtree(VIEWS, ignore_errors=True)
    os.makedirs(VIEWS, exist_ok=True)
    src = latest("phase5_column_")
    if not r.check("Phase 5 column found", bool(src)):
        return r.finish("FUNCTIONAL PROBE 5")
    path = os.path.join(WORK_DIR, f"probe5_column_{time.strftime('%Y%m%d_%H%M%S')}.std")
    shutil.copyfile(src, path)
    r.tool("open_or_save_model", action="open", file_path=path, if_model_open="switch_without_saving")
    r.tool("run_analysis", confirm_overwrite_results=True)
    try:
        def scales(b):
            n = int(b._call("View", "GetScaleCount"))
            o = b._m.out_double_array(n)
            b._call("View", "GetScaleValues", o.ref)
            by_type = {}
            for t in range(0, 13):
                try:
                    by_type[t] = b._call("View", "GetScaleValueByType", t)
                except Exception as exc:                # noqa: BLE001
                    by_type[t] = f"error {str(exc)[:80]}"
            return n, list(o.value), by_type
        n, original, by_type = com(scales)
        OUT.update({"count": n, "values": original, "by_type": by_type})
        r.log(f"scale count {n}: {original}; by type {by_type}")
        plain = shot("plain", [])
        base = shot("bending_original", ["bending_z"])
        OUT["bending_vs_plain_pixels"] = differing(plain, base)
        for i in range(n):
            values = list(original)
            values[i] = values[i] / 10 if values[i] else 0.1

            def set_scales(b, values=values):
                try:
                    return b._call("View", "SetScaleValues", b._m.double_array(values))
                except Exception:                       # noqa: BLE001
                    return b._call("View", "SetScaleValues", b._m.double_array_ref(values).ref)
            rc = com(set_scales)
            img = shot(f"bending_index{i}", ["bending_z"])
            row = {"index": i, "set_return": repr(rc), "value": values[i],
                   "pixels_vs_original": differing(base, img)}
            OUT["rows"].append(row)
            r.log(json.dumps(row))
            com(lambda b: b._call("View", "SetScaleValues", b._m.double_array(original)))
        for t in range(0, 13):
            if isinstance(by_type.get(t), (int, float)) and by_type[t]:
                def set_type(b, t=t):
                    return b._call("View", "SetScaleValueByType", t, float(by_type[t]) / 10)
                rc = com(set_type)
                img = shot(f"bending_type{t}", ["bending_z"])
                row = {"type": t, "set_return": repr(rc), "pixels_vs_original": differing(base, img)}
                OUT["rows"].append(row)
                r.log(json.dumps(row))
                com(lambda b, t=t: b._call("View", "SetScaleValueByType", t, float(by_type[t])))
    except Exception:                                   # noqa: BLE001
        r.check("probe ran", False, traceback.format_exc())
    with open(os.path.join(HERE, "function_probe5_2025.json"), "w", encoding="utf-8") as handle:
        json.dump(OUT, handle, indent=1, default=str)
    with open(os.path.join(HERE, "function_probe5_2025.md"), "w", encoding="utf-8") as handle:
        handle.write("# Functional probe round 5 (diagram scales)\n\n```\n" +
                     json.dumps(OUT, indent=1, default=str) + "\n```\n")
    r.check("report written", True)
    return r.finish("FUNCTIONAL PROBE 5")


if __name__ == "__main__":
    sys.exit(main())
