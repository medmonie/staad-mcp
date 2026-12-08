"""Probe the OpenSTAAD calls Phases 2 and 3 need, on STAAD.Pro 2025.

Part A uses the latest analysed Phase 1 frame (read-only): intermediate forces, min/max,
deflections. Part B builds a small plate wall, probes plate thickness, pressures, groups and
selection, analyses it and reads plate results. Every finding goes to diag_phase23_log.txt.
"""
import glob
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from staad_bridge import STAADBridge  # noqa: E402

out = open(os.path.join(HERE, "diag_phase23_log.txt"), "w", encoding="utf-8")
b = STAADBridge()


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


# ----------------------------------------------------------------------------- part A
def part_a():
    m = b._m
    b._attach()
    b._groups.clear()
    w(f"model {b._model_path}; results {b._results_available()}")
    for name in ("GetModeShapeDataAtNode", "GetModeShapeAtNode", "GetNodeModeShape",
                 "GetModeShape", "GetModalDisplacementAtNode", "GetModeShapeDisplacementAtNode",
                 "GetIntermediateMemberForcesAtDistance", "GetMinMaxBendingMoment",
                 "GetMinMaxShearForce", "GetMinMaxAxialForce", "GetIntermediateDeflectionAtDistance",
                 "GetIntermediateMemberTransDisplacements", "GetMaxSectionDisplacement",
                 "GetMemberEndDisplacements", "GetAllPlateCenterForces", "GetAllPlateCenterMoments",
                 "GetPlateCenterVonMisesStresses", "GetPlateCenterNormalPrincipalStresses",
                 "GetAllPlateCenterPrincipalStressesAndAngles", "GetPlateCornerForces"):
        w(f"Output.{name} exists: {b._supports('Output', name)}")
    for group, name in (("Geometry", "AddMultipleNodes"), ("Geometry", "AddMultipleBeams"),
                        ("Geometry", "AddMultiplePlates"), ("Geometry", "CreateGroupEx"),
                        ("Geometry", "GetGroupEntities"), ("Geometry", "SplitBeam"),
                        ("Geometry", "SplitBeamInEqlParts"), ("Geometry", "MergeNodes"),
                        ("Geometry", "GetBeamsConnectedAtNode"), ("Geometry", "IsOrphanNode"),
                        ("Geometry", "SelectMultipleNodes"), ("Geometry", "GetSelectedNodes"),
                        ("Property", "CreatePlateThicknessProperty"), ("Property", "AssignPlateThickness"),
                        ("Property", "GetPlateThickness"), ("Property", "AssignMaterialToPlate"),
                        ("Property", "GetPlateMaterialName"), ("Property", "GetMaterialForPlate"),
                        ("Load", "AddElementPressure"), ("Load", "AddElementTrapPressureEx"),
                        ("Load", "AddElementHydrostaticPressure"), ("Load", "GetElementPressureLoads"),
                        ("Load", "GetElementPressureLoadCount")):
        w(f"{group}.{name} exists: {b._supports(group, name)}")
    for member in (4, 5):
        n1, n2 = b._member_incidence(member)
        x1, x2 = b._node_xyz(n1), b._node_xyz(n2)
        length = sum((a - c) ** 2 for a, c in zip(x1, x2)) ** 0.5
        w(f"member {member}: nodes {n1}-{n2} {x1}->{x2} length(base) {length}")
    case = 2   # LIVE
    member = 4
    n1, n2 = b._member_incidence(member)
    length = sum((a - c) ** 2 for a, c in zip(b._node_xyz(n1), b._node_xyz(n2))) ** 0.5
    w(f"end forces start {b._member_end_forces(member, 0, case, 0)}")
    w(f"end forces end   {b._member_end_forces(member, 1, case, 0)}")
    for d in (0.0, 0.5, 1.0, length / 2, length):
        safe(f"IntermediateForces d={d}", lambda d=d: b._six("Output", "GetIntermediateMemberForcesAtDistance", member, float(d), case))
        def defl(d=d):
            dy, dz = m.out_double(), m.out_double()
            b._call("Output", "GetIntermediateDeflectionAtDistance", member, float(d), case, dy.ref, dz.ref)
            return dy.value, dz.value
        safe(f"IntermediateDeflection d={d}", defl)
        safe(f"IntermediateTransDisp d={d}", lambda d=d: b._six("Output", "GetIntermediateMemberTransDisplacements", member, float(d), case))
    for comp in ("MZ", "MY", "Mz", "FY", "FZ"):
        def mm(comp=comp):
            a, bb, c, d = m.out_double(), m.out_double(), m.out_double(), m.out_double()
            method = "GetMinMaxBendingMoment" if comp.upper().startswith("M") else "GetMinMaxShearForce"
            b._call("Output", method, member, comp, case, a.ref, bb.ref, c.ref, d.ref)
            return a.value, bb.value, c.value, d.value
        safe(f"MinMax {comp}", mm)
    def axial():
        a, bb, c, d = m.out_double(), m.out_double(), m.out_double(), m.out_double()
        b._call("Output", "GetMinMaxAxialForce", member, case, a.ref, bb.ref, c.ref, d.ref)
        return a.value, bb.value, c.value, d.value
    safe("MinMax axial", axial)
    for comp in ("Y", "Z", "y"):
        def mx(comp=comp):
            a, bb = m.out_double(), m.out_double()
            b._call("Output", "GetMaxSectionDisplacement", member, comp, case, a.ref, bb.ref)
            return a.value, bb.value
        safe(f"MaxSectionDisplacement {comp}", mx)
    for end in (0, 1):
        safe(f"MemberEndDisplacements end {end}", lambda end=end: b._six("Output", "GetMemberEndDisplacements", member, end, case))
    for node in (n1, n2):
        safe(f"NodeDisplacements {node}", lambda node=node: b._six("Output", "GetNodeDisplacements", node, case))
    for ref in b._id_list("Property", "GetSectionPropertyCount", "GetSectionPropertyList"):
        def props(ref=ref):
            vals = [m.out_double() for _ in range(8)]
            b._call("Property", "GetSectionPropertyValues", int(ref), *[v.ref for v in vals])
            return [v.value for v in vals]
        safe(f"SectionPropertyValues ref {ref}", props)
    safe("Member 4 property ref", lambda: b._call("Property", "GetBeamSectionPropertyRefNo", member))
    safe("modes extracted", lambda: b._call("Output", "GetNoOfModesExtracted"))


# ----------------------------------------------------------------------------- part B
WALL = os.path.join(HERE, "work", time.strftime("probe23_%Y%m%d_%H%M%S.std"))


def part_b_build():
    m = b._m
    b._attach()
    b._groups.clear()
    b._set_silent(True)
    try:
        # 1 m wide x 2 m tall wall in the XY plane, 0.5 m mesh: nodes 3 x 5
        ids = {}
        for j in range(5):
            for i in range(3):
                xyz = (i * 0.5 / 0.0254, j * 0.5 / 0.0254, 0.0)   # base units are inches
                ids[(i, j)] = int(b._call("Geometry", "AddNode", *xyz))
        w(f"nodes {sorted(ids.values())}")
        plates = []
        for j in range(4):
            for i in range(2):
                a, c2, c3, c4 = ids[(i, j)], ids[(i + 1, j)], ids[(i + 1, j + 1)], ids[(i, j + 1)]
                p = b._call("Geometry", "AddPlate", a, c2, c3, c4)
                plates.append(int(p))
        w(f"plates {plates}")
        w(f"plate count {b._call('Geometry', 'GetPlateCount')}")
        inc = [m.out_long() for _ in range(4)]
        b._call("Geometry", "GetPlateIncidence", plates[0], *[v.ref for v in inc])
        w(f"plate {plates[0]} incidence {[v.value for v in inc]}")
        # thickness 0.25 m in inches
        t = 0.25 / 0.0254
        ref = safe("CreatePlateThicknessProperty(ref)", lambda: b._call("Property", "CreatePlateThicknessProperty", m.double_array_ref([t] * 4).ref))
        safe("AssignPlateThickness(ref ids)", lambda: b._call("Property", "AssignPlateThickness", m.long_array_ref(plates).ref, int(ref)))
        def thick():
            vals = m.out_double_array(4)
            b._call("Property", "GetPlateThickness", plates[0], vals.ref)
            return vals.value
        safe("GetPlateThickness", thick)
        # material
        e = 2.5e7 * 0.0254 ** 2 / 4.448222   # kN/m2 -> kip/in2
        dens = 25.0 / 4.448222 * 0.0254 ** 3  # kN/m3 -> kip/in3
        safe("CreateIsotropicMaterialProperties", lambda: b._call("Property", "CreateIsotropicMaterialProperties", "CONC25", e, 0.2, e / 2.4, dens, 1e-5, 0.05))
        safe("AssignMaterialToPlate(ref)", lambda: b._call("Property", "AssignMaterialToPlate", "CONC25", m.long_array_ref(plates).ref))
        safe("GetPlateMaterialName", lambda: b._call("Property", "GetPlateMaterialName", plates[0]))
        # supports: fixed at y = 0
        sup = b._call("Support", "CreateSupportFixed")
        for i in range(3):
            b._call("Support", "AssignSupportToNode", ids[(i, 0)], int(sup))
        # groups
        safe("CreateGroupEx(1 node)", lambda: b._call("Geometry", "CreateGroupEx", 1, "_BASE", 3, m.long_array_ref([ids[(i, 0)] for i in range(3)]).ref))
        safe("CreateGroupEx(3 plate)", lambda: b._call("Geometry", "CreateGroupEx", 3, "_WALL", len(plates), m.long_array_ref(plates).ref))
        for gt in (1, 2, 3, 4, 5):
            def names(gt=gt):
                n = b._call("Geometry", "GetGroupCount", gt)
                arr = m.out_bstr_array(int(n or 0))
                if n:
                    b._call("Geometry", "GetGroupNames", gt, arr.ref)
                return n, arr.value if n else []
            safe(f"GetGroupNames type {gt}", names)
        def ents(name="_WALL"):
            n = int(b._call("Geometry", "GetGroupEntityCount", name))
            arr = m.out_long_array(n)
            b._call("Geometry", "GetGroupEntities", name, arr.ref)
            return n, arr.value
        safe("GetGroupEntities _WALL", ents)
        # load cases: one per pressure form, so the saved file shows what each call wrote
        lc = []
        for title in ("PR DIR 0", "PR DIR 1", "PR DIR 2", "PR DIR 3", "TRAPEX", "HYDRO", "UNIFORM GZ"):
            lc.append(int(b._call("Load", "CreateNewPrimaryLoadEx", title, 0)))
        w(f"load cases {lc}")
        p = 10.0 * 0.0254 ** 2 / 4.448222   # 10 kN/m2 -> kip/in2
        for k, direction in enumerate((0, 1, 2, 3)):
            b._call("Load", "SetLoadActive", lc[k])
            safe(f"AddElementPressure dir {direction} (by value ids)", lambda direction=direction: b._call("Load", "AddElementPressure", m.long_array([plates[0]]), direction, p, 0.0, 0.0, 0.0, 0.0))
        b._call("Load", "SetLoadActive", lc[4])
        safe("AddElementTrapPressureEx(ids, 0, 1, 1,2,3,4)", lambda: b._call("Load", "AddElementTrapPressureEx", m.long_array([plates[1]]), 0, 1, p, 2 * p, 3 * p, 4 * p))
        b._call("Load", "SetLoadActive", lc[5])
        safe("AddElementHydrostaticPressure(ids, 3, 2, 0, 20)", lambda: b._call("Load", "AddElementHydrostaticPressure", m.long_array(plates), 3, 2, 0.0, 2 * p))
        b._call("Load", "SetLoadActive", lc[6])
        safe("AddElementPressure GZ all", lambda: b._call("Load", "AddElementPressure", m.long_array(plates), 3, p, 0.0, 0.0, 0.0, 0.0))
        b._call("Load", "SetLoadActive", lc[0])
        safe("GetElementPressureLoadCount plate0 (case 1)", lambda: b._call("Load", "GetElementPressureLoadCount", plates[0]))
        def pr():
            n = int(b._call("Load", "GetElementPressureLoadCount", plates[0]) or 0)
            d = m.out_long_array(n)
            cols = [m.out_double_array(n) for _ in range(5)]
            b._call("Load", "GetElementPressureLoads", plates[0], d.ref, *[c.ref for c in cols])
            return d.value, [c.value for c in cols]
        safe("GetElementPressureLoads plate0", pr)
        # selection
        safe("SelectMultiplePlates", lambda: b._call("Geometry", "SelectMultiplePlates", m.long_array(plates[:3])))
        def sel():
            n = int(b._call("Geometry", "GetNoOfSelectedPlates") or 0)
            arr = m.out_long_array(n)
            b._call("Geometry", "GetSelectedPlates", arr.ref, False)
            return n, arr.value
        safe("GetSelectedPlates", sel)
        safe("ClearPlateSelection", lambda: b._call("Geometry", "ClearPlateSelection"))
        return plates, ids, lc
    finally:
        b._set_silent(False)


def part_b_results(plates, lc):
    m = b._m
    b._attach()
    b._groups.clear()
    w(f"results {b._results_available()}")
    case = lc[6]
    for plate in plates[:4]:
        def forces(plate=plate):
            f = m.out_double_array(5)
            b._call("Output", "GetAllPlateCenterForces", plate, case, f.ref)
            mo = m.out_double_array(3)
            b._call("Output", "GetAllPlateCenterMoments", plate, case, mo.ref)
            return f.value, mo.value
        safe(f"plate {plate} forces/moments (base units)", forces)
        def vm(plate=plate):
            t, bt = m.out_double(), m.out_double()
            b._call("Output", "GetPlateCenterVonMisesStresses", plate, case, t.ref, bt.ref)
            return t.value, bt.value
        safe(f"plate {plate} von Mises", vm)
        def pr(plate=plate):
            v = [m.out_double() for _ in range(4)]
            b._call("Output", "GetPlateCenterNormalPrincipalStresses", plate, case, *[x.ref for x in v])
            return [x.value for x in v]
        safe(f"plate {plate} principal", pr)
        def sm(plate=plate):
            v = m.out_double_array(8)
            b._call("Output", "GetAllPlateCenterStressesAndMoments", plate, case, v.ref)
            return v.value
        safe(f"plate {plate} stresses+moments", sm)


try:
    latest = max(glob.glob(os.path.join(HERE, "work", "phase1_*.std")), key=os.path.getmtime)
    w(f"=== part A on {latest}")
    b.open_model(latest, if_model_open="switch_without_saving")
    on_worker(part_a)
except Exception as exc:  # noqa: BLE001
    w(f"part A ERROR {type(exc).__name__}: {exc}")
    w(traceback.format_exc())

try:
    w("")
    w(f"=== part B on {WALL}")
    b.new_model(WALL, units="kN_m", if_model_open="switch_without_saving")
    plates, ids, lc = on_worker(part_b_build)
    b.save_model()
    time.sleep(2)
    w("--- saved file")
    with open(WALL, encoding="utf-8", errors="replace") as fh:
        w(fh.read())
    r = b.run_analysis(add_perform_analysis_if_missing=True)
    w(f"analysis: {r.get('analysis_outcome') or r}")
    on_worker(lambda: part_b_results(plates, lc))
except Exception as exc:  # noqa: BLE001
    w(f"part B ERROR {type(exc).__name__}: {exc}")
    w(traceback.format_exc())
b.close()
w("DONE")
