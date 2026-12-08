"""Second Phase 2/3 probe: global pressure codes, reversed hydrostatic, pressure read-back,
and mode shapes on a cantilever with a modal analysis."""
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from staad_bridge import STAADBridge  # noqa: E402

out = open(os.path.join(HERE, "diag_phase23b_log.txt"), "w", encoding="utf-8")
b = STAADBridge()
STAMP = time.strftime("%Y%m%d_%H%M%S")
WALL = os.path.join(HERE, "work", f"probe23b_{STAMP}.std")
CANT = os.path.join(HERE, "work", f"probe23b_modal_{STAMP}.std")


def w(text=""):
    out.write(str(text) + "\n")
    out.flush()


def safe(label, fn):
    try:
        value = fn()
        w(f"{label}: {value!r}")
        return value
    except Exception as exc:  # noqa: BLE001
        w(f"{label}: ERROR {type(exc).__name__}: {exc}")
        return None


def on_worker(fn):
    return b._worker.submit(fn).result()


def build_wall():
    m = b._m
    b._attach()
    b._groups.clear()
    b._set_silent(True)
    b._set_input_units(b._base_system())            # every value below is in base units
    try:
        ids = {}
        for j in range(5):
            for i in range(3):
                ids[(i, j)] = int(b._call("Geometry", "AddNode", i * 0.5 / 0.0254, j * 0.5 / 0.0254, 0.0))
        plates = []
        for j in range(4):
            for i in range(2):
                plates.append(int(b._call("Geometry", "AddPlate", ids[(i, j)], ids[(i + 1, j)],
                                          ids[(i + 1, j + 1)], ids[(i, j + 1)])))
        p = 10.0 * 0.0254 ** 2 / 4.448222   # 10 kN/m2 in kip/in2
        titles = ("DIR 4", "DIR 5", "DIR 6", "DIR 7", "DIR 3", "HYDRO REV", "HYDRO 0 MIN")
        lc = [int(b._call("Load", "CreateNewPrimaryLoadEx", t, 0)) for t in titles]
        for k, direction in enumerate((4, 5, 6, 7, 3)):
            b._call("Load", "SetLoadActive", lc[k])
            safe(f"AddElementPressure dir {direction}", lambda direction=direction: b._call(
                "Load", "AddElementPressure", m.long_array([plates[0]]), direction, p, 0.0, 0.0, 0.0, 0.0))
        b._call("Load", "SetLoadActive", lc[5])
        safe("Hydrostatic(min=2p at low Y, max=0)", lambda: b._call(
            "Load", "AddElementHydrostaticPressure", m.long_array(plates), 3, 2, 2 * p, 0.0))
        b._call("Load", "SetLoadActive", lc[6])
        safe("Hydrostatic(0, 2p) on plates 3-8 only", lambda: b._call(
            "Load", "AddElementHydrostaticPressure", m.long_array(plates[2:]), 3, 2, 0.0, 2 * p))
        for case in (lc[4], lc[5]):
            b._call("Load", "SetLoadActive", case)
            for plate in (plates[0], plates[7]):
                def pr(plate=plate):
                    n = int(b._call("Load", "GetElementPressureLoadCount", plate) or 0)
                    if n == 0:
                        return 0
                    d = m.out_long_array(n)
                    cols = [m.out_double_array(n) for _ in range(5)]
                    b._call("Load", "GetElementPressureLoads", plate, d.ref, *[c.ref for c in cols])
                    return n, d.value, [c.value for c in cols]
                safe(f"case {case} plate {plate} pressure read-back", pr)
            for name in ("GetElementLoadCount", "GetElementTrapPressureLoadCount",
                         "GetElementJointLoadCount", "GetElementHydrostaticLoadCount"):
                safe(f"case {case} Load.{name} exists", lambda name=name: b._supports("Load", name))
        return plates
    finally:
        b._set_silent(False)


CANTILEVER = """STAAD SPACE
START JOB INFORMATION
ENGINEER DATE 06-Dec-26
END JOB INFORMATION
INPUT WIDTH 79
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
1 FIXED
CUT OFF MODE SHAPE 4
LOAD 1 LOADTYPE Dead  TITLE MASS
SELFWEIGHT X 1
SELFWEIGHT Z 1
MODAL CALCULATION REQUESTED
PERFORM ANALYSIS
FINISH
"""


def modal_probe():
    m = b._m
    b._attach()
    b._groups.clear()
    n = safe("modes", lambda: b._call("Output", "GetNoOfModesExtracted"))
    for mode in range(1, (n or 0) + 1):
        def fr(mode=mode):
            f = m.out_double()
            b._call("Output", "GetModeFrequency", mode, f.ref)
            return f.value
        safe(f"mode {mode} frequency", fr)
    for args_label, make in (
            ("(mode, node, out6)", lambda mode, node, o: (mode, node, o.ref)),
            ("(node, mode, out6)", lambda mode, node, o: (node, mode, o.ref))):
        for node in (6, 11):
            def md(node=node, make=make):
                o = m.out_double_array(6)
                b._call("Output", "GetModalDisplacementAtNode", *make(1, node, o))
                return o.value
            safe(f"GetModalDisplacementAtNode{args_label} mode 1 node {node}", md)


try:
    w(f"=== wall {WALL}")
    b.new_model(WALL, units="kN_m", if_model_open="switch_without_saving")
    on_worker(build_wall)
    b.save_model()
    time.sleep(2)
    with open(WALL, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    w(text[text.find("LOAD 1"):])
except Exception as exc:  # noqa: BLE001
    w(f"wall ERROR {type(exc).__name__}: {exc}")
    w(traceback.format_exc())

try:
    w("")
    w(f"=== modal cantilever {CANT}")
    joints = "; ".join(f"{i + 1} 0 {i} 0" for i in range(11)) + ";"
    members = "; ".join(f"{i + 1} {i + 1} {i + 2}" for i in range(10)) + ";"
    with open(CANT, "w", encoding="utf-8") as fh:
        fh.write(CANTILEVER.format(joints=joints, members=members))
    b.open_model(CANT, if_model_open="switch_without_saving")
    r = b.run_analysis()
    w(f"analysis: {r.get('outcome')} {r.get('analysis_status')}")
    on_worker(modal_probe)
except Exception as exc:  # noqa: BLE001
    w(f"modal ERROR {type(exc).__name__}: {exc}")
    w(traceback.format_exc())
b.close()
w("DONE")
