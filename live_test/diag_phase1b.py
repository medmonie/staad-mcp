"""Probe member releases and FIXED BUT supports on a fresh model; the saved .std is the judge."""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from staad_bridge import STAADBridge  # noqa: E402

out = open(os.path.join(HERE, "diag_phase1b_log.txt"), "w", encoding="utf-8")
b = STAADBridge()
PATH = os.path.join(HERE, "work", time.strftime("probe_%Y%m%d_%H%M%S.std"))


def w(text):
    out.write(str(text) + "\n")
    out.flush()


def section(title):
    w("")
    w("=== " + title)


def std_text():
    with open(PATH, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def job():
    b._attach()
    b._groups.clear()
    w(f"attached to {b._model_path}")
    m = b._m
    b._set_silent(True)
    try:
        # --- releases: four members, one variant each
        variants = {
            1: ("long flags 1=released, spring double", lambda f: (m.long_array_ref(f).ref, m.double_array_ref([0.0] * 6).ref)),
            2: ("long flags, spring long", lambda f: (m.long_array_ref(f).ref, m.long_array_ref([0] * 6).ref)),
            3: ("double flags, spring double", lambda f: (m.double_array_ref(f).ref, m.double_array_ref([0.0] * 6).ref)),
        }
        for member, (label, make) in variants.items():
            try:
                spec = b._call("Property", "CreateMemberReleaseSpec", 0, *make([0, 0, 0, 0, 0, 1]))
                w(f"m{member} [{label}] CreateMemberReleaseSpec(start) -> {spec!r}")
                rc = b._call("Property", "AssignMemberSpecToBeam", m.long_array_ref([member]).ref, int(spec))
                w(f"   AssignMemberSpecToBeam([{member}], {spec}) -> {rc!r}; read start {b._member_release(member, 0)}")
            except Exception as exc:  # noqa: BLE001
                w(f"m{member} [{label}] error {type(exc).__name__}: {exc}")
        # member 4: start and end, created back-to-back, then assigned
        try:
            s0 = b._call("Property", "CreateMemberReleaseSpec", 0, m.long_array_ref([0, 0, 0, 0, 0, 1]).ref,
                         m.double_array_ref([0.0] * 6).ref)
            s1 = b._call("Property", "CreateMemberReleaseSpec", 1, m.long_array_ref([0, 0, 0, 0, 0, 1]).ref,
                         m.double_array_ref([0.0] * 6).ref)
            w(f"m4 start spec {s0!r}, end spec {s1!r}")
            for s in (s0, s1):
                rc = b._call("Property", "AssignMemberSpecToBeam", m.long_array_ref([4]).ref, int(s))
                w(f"   assign {s} -> {rc!r}")
            w(f"   m4 read start {b._member_release(4, 0)} end {b._member_release(4, 1)}")
        except Exception as exc:  # noqa: BLE001
            w(f"m4 error {type(exc).__name__}: {exc}")
        w(f"Property.GetMemberSpecCode-ish counts: {b._try('Property', 'GetCountOfReleaseSpec', default='n/a')!r}")
        b._try("Root", "UpdateStructure")
        for member in (1, 2, 3, 4):
            w(f"after UpdateStructure m{member}: start {b._member_release(member, 0)} end {b._member_release(member, 1)}")

        # --- supports: nodes 1,3,5,7 are member starts at y=0
        sup_variants = [
            (1, "long 1=released MZ", lambda: (m.long_array_ref([0, 0, 0, 0, 0, 1]).ref, m.double_array_ref([0.0] * 6).ref)),
            (3, "long 1=fixed (MZ 0)", lambda: (m.long_array_ref([1, 1, 1, 1, 1, 0]).ref, m.double_array_ref([0.0] * 6).ref)),
            (5, "double 1=released MZ", lambda: (m.double_array_ref([0, 0, 0, 0, 0, 1]).ref, m.double_array_ref([0.0] * 6).ref)),
            (7, "double 1=fixed (MZ 0)", lambda: (m.double_array_ref([1, 1, 1, 1, 1, 0]).ref, m.double_array_ref([0.0] * 6).ref)),
        ]
        for node, label, make in sup_variants:
            try:
                ref = b._call("Support", "CreateSupportFixedBut", *make())
                rc = b._call("Support", "AssignSupportToNode", node, int(ref))
                w(f"node {node} [{label}] spec {ref!r} assign {rc!r} -> {b._support_state(node)}")
            except Exception as exc:  # noqa: BLE001
                w(f"node {node} [{label}] error {type(exc).__name__}: {exc}")
        # spring variant: KMZ 1000 on node 1? use a fresh node of member 2's end instead (node 4)
        try:
            ref = b._call("Support", "CreateSupportFixedBut", m.long_array_ref([0] * 6).ref,
                          m.double_array_ref([0, 0, 0, 0, 0, 1000.0]).ref)
            b._call("Support", "AssignSupportToNode", 4, int(ref))
            w(f"node 4 [spring KMZ 1000, long flags 0] spec {ref!r} -> {b._support_state(4)}")
        except Exception as exc:  # noqa: BLE001
            w(f"node 4 spring error {type(exc).__name__}: {exc}")
    finally:
        b._set_silent(False)


try:
    r = b.new_model(PATH, units="kN_m", if_model_open="switch_without_saving")
    w(f"new_model ok: {r.get('model_file') or PATH}")
    for i, x in enumerate((0, 3, 6, 9)):
        r = b.create_beam_element([x, 0, 0], [x, 3, 0], "IPE300", section_table="European")
        w(f"beam {r.get('member_id')} nodes {r.get('start_node')}-{r.get('end_node')}")
    b._worker.submit(job).result()
    b.save_model()
    time.sleep(2)
    section("saved .std")
    w(std_text())
except Exception as exc:  # noqa: BLE001
    import traceback
    w(f"ERROR {type(exc).__name__}: {exc}")
    w(traceback.format_exc())
b.close()
w("DONE")
