"""Probe AssignSupportToNode and CreateMemberReleaseSpec on the open Phase 1 test copy."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from staad_bridge import STAADBridge  # noqa: E402

out = open(os.path.join(HERE, "diag_phase1_log.txt"), "w", encoding="utf-8")
b = STAADBridge()


def w(text):
    out.write(str(text) + "\n")
    out.flush()


def job():
    b._attach()
    w(f"model: {b._model_path}")
    if "phase1_" not in b._model_path:
        w("not a phase1 test copy - stopping")
        return
    m = b._m
    b._set_silent(True)
    try:
        # supports
        for node in (3, 5):
            w(f"node {node} before: {b._support_state(node)}")
        ref = b._call("Support", "CreateSupportFixed")
        w(f"CreateSupportFixed -> {ref!r}")
        rc = b._call("Support", "AssignSupportToNode", 3, int(ref))
        w(f"AssignSupportToNode(3, {ref}) -> {rc!r}; after: {b._support_state(3)}")
        refp = b._call("Support", "CreateSupportPinned")
        rc = b._call("Support", "AssignSupportToNode", 5, int(refp))
        w(f"CreateSupportPinned -> {refp!r}; AssignSupportToNode(5) -> {rc!r}; after: {b._support_state(5)}")
        for flags_kind in ("double", "long"):
            arr = m.double_array_ref if flags_kind == "double" else m.long_array_ref
            try:
                reffb = b._call("Support", "CreateSupportFixedBut", arr([0, 0, 0, 0, 0, 1]).ref,
                                m.double_array_ref([0.0] * 6).ref)
                w(f"CreateSupportFixedBut({flags_kind} flags, MZ=1) -> {reffb!r}")
            except Exception as exc:  # noqa: BLE001
                w(f"CreateSupportFixedBut({flags_kind}) error {exc}")
        # member releases: member 4 = rafter R1
        w(f"release before m4: start {b._member_release(4, 0)} end {b._member_release(4, 1)}")
        variants = [
            ("long ref + double ref", lambda f: (m.long_array_ref(f).ref, m.double_array_ref([0.0] * 6).ref)),
            ("double ref + double ref", lambda f: (m.double_array_ref(f).ref, m.double_array_ref([0.0] * 6).ref)),
            ("long byval + double byval", lambda f: (m.long_array(f), m._auto._midlSAFEARRAY(__import__('ctypes').c_double).create([0.0] * 6))),
        ]
        for label, make in variants:
            try:
                args = make([0, 0, 0, 0, 0, 1])
                spec = b._call("Property", "CreateMemberReleaseSpec", 0, *args)
                w(f"CreateMemberReleaseSpec[{label}] -> {spec!r}")
                rc = b._call("Property", "AssignMemberSpecToBeam", m.long_array_ref([4]).ref, int(spec))
                w(f"  AssignMemberSpecToBeam([4], {spec}) -> {rc!r}; start now {b._member_release(4, 0)}")
            except Exception as exc:  # noqa: BLE001
                w(f"CreateMemberReleaseSpec[{label}] error {type(exc).__name__}: {exc}")
        b._try("Root", "UpdateStructure")
    finally:
        b._set_silent(False)


import glob  # noqa: E402
latest = sorted(glob.glob(os.path.join(HERE, "work", "phase1_*.std")))[-1]
w(f"opening {latest}")
try:
    report = b.open_model(latest, if_model_open="refuse")
    w(f"open_model: launched={report.get('staad_launched')} already_open={report.get('already_open')}")
except Exception as exc:  # noqa: BLE001
    w(f"open_model ERROR {type(exc).__name__}: {exc}")
try:
    b._worker.submit(job).result()
except Exception as exc:  # noqa: BLE001
    w(f"ERROR {type(exc).__name__}: {exc}")
b.close()
w("DONE")
