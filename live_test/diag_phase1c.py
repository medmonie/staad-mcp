"""Probe CreateSupportFixedBut argument forms on a fresh model; the saved .std is the judge."""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from staad_bridge import STAADBridge  # noqa: E402

out = open(os.path.join(HERE, "diag_phase1c_log.txt"), "w", encoding="utf-8")
b = STAADBridge()
PATH = os.path.join(HERE, "work", time.strftime("probe_%Y%m%d_%H%M%S.std"))


def w(text):
    out.write(str(text) + "\n")
    out.flush()


def job():
    b._attach()
    b._groups.clear()
    m = b._m
    b._set_silent(True)
    try:
        variants = [
            (1, "double 1=released MZ", lambda: (m.double_array_ref([0, 0, 0, 0, 0, 1]).ref, m.double_array_ref([0.0] * 6).ref)),
            (3, "long 1=released MZ", lambda: (m.long_array_ref([0, 0, 0, 0, 0, 1]).ref, m.double_array_ref([0.0] * 6).ref)),
            (5, "double MZ released + KFY spring", lambda: (m.double_array_ref([0, 0, 0, 0, 0, 1]).ref, m.double_array_ref([0, 100.0, 0, 0, 0, 0]).ref)),
            (7, "double 1=released FX MZ", lambda: (m.double_array_ref([1, 0, 0, 0, 0, 1]).ref, m.double_array_ref([0.0] * 6).ref)),
        ]
        for node, label, make in variants:
            try:
                ref = b._call("Support", "CreateSupportFixedBut", *make())
                rc = b._call("Support", "AssignSupportToNode", node, int(ref))
                w(f"node {node} [{label}] spec {ref!r} assign {rc!r} -> {b._support_state(node)}")
            except Exception as exc:  # noqa: BLE001
                w(f"node {node} [{label}] error {type(exc).__name__}: {exc}")
    finally:
        b._set_silent(False)


try:
    b.new_model(PATH, units="kN_m", if_model_open="switch_without_saving")
    for x in (0, 3, 6, 9):
        b.create_beam_element([x, 0, 0], [x, 3, 0], "IPE300", section_table="European")
    b._worker.submit(job).result()
    time.sleep(3)
    r = b.save_model()
    w(f"saved: {r.get('saved') or r}")
    time.sleep(2)
    with open(PATH, encoding="utf-8", errors="replace") as fh:
        w(fh.read())
except Exception as exc:  # noqa: BLE001
    import traceback
    w(f"ERROR {type(exc).__name__}: {exc}")
    w(traceback.format_exc())
b.close()
w("DONE")
