"""
fake_openstaad.py
=================

An in-memory stand-in for the OpenSTAAD COM object, used by the offline tests.

It reproduces the behaviours the bridge depends on, so the bridge logic can be
exercised without Windows or STAAD.Pro:

* by-reference output parameters and typed arrays (through ``FakeMarshal``);
* **unit semantics** - values written through the API are interpreted in the
  current *input* units, values read back are always in *base* units;
* any model edit discards analysis results;
* inconsistent return conventions (Boolean, 0 for success, new entity number);
* a 1-based material index and an analysis that only produces results when the
  saved .std contains ``PERFORM ANALYSIS``.

This validates the bridge and server logic. It does not validate the real COM
marshalling - only a run against STAAD.Pro can do that (see live_smoke_test.py).
"""

from __future__ import annotations

import math
import os
import re
from typing import Any

from staad_bridge import (
    _FORCE_UNITS,
    _LENGTH_UNITS,
    OpenSTAADNotRegisteredError,
    STAADNotRunningError,
)

DISP_E_UNKNOWNNAME = -2147352570
E_INVALIDARG = -2147024809
DISP_E_TYPEMISMATCH = -2147352571       # 0x8002000D
DISP_E_BADPARAMCOUNT = -2147352562      # 0x8002000E
RPC_E_CALL_REJECTED = -2147418111
RPC_SERVER_UNAVAILABLE = -2147023174


class FakeComError(Exception):
    def __init__(self, hresult: int, text: str = "fake COM error"):
        super().__init__(hresult, text)
        self.hresult = hresult


class FakeOut:
    """By-reference argument: the fake COM methods write into ``value``."""

    def __init__(self, value: Any = None):
        self.value = value

    @property
    def ref(self) -> "FakeOut":
        return self


class FakeMarshal:
    """Drop-in replacement for ``staad_bridge.ComMarshal``."""

    name = "fake"
    com_errors = (FakeComError,)

    def __init__(self, app: "FakeStaad"):
        self.app = app
        self.initialised = 0

    def co_initialize(self) -> None:
        self.initialised += 1

    def co_uninitialize(self) -> None:
        self.initialised -= 1

    def get_active_object(self, progid: str) -> Any:
        if not self.app.registered:
            raise OpenSTAADNotRegisteredError("not registered")
        if not self.app.running:
            raise STAADNotRunningError("STAAD.Pro is not running")
        return self.app.root

    def child(self, obj: Any, name: str) -> Any:
        return getattr(obj, name)

    def call(self, obj: Any, method: str, *args: Any) -> Any:
        if not self.app.running:
            raise FakeComError(RPC_SERVER_UNAVAILABLE)
        fn = getattr(obj, method, None)
        if fn is None or method in self.app.disabled_methods:
            raise FakeComError(DISP_E_UNKNOWNNAME)
        self.app.calls.append(method)
        return fn(*args)

    def has_method(self, obj: Any, method: str) -> bool:
        return hasattr(obj, method) and method not in self.app.disabled_methods

    @staticmethod
    def hresult(exc: BaseException) -> int | None:
        return getattr(exc, "hresult", None)

    # outputs / arrays ---------------------------------------------------------
    def out_long(self) -> FakeOut:
        return FakeOut(0)

    def out_double(self) -> FakeOut:
        return FakeOut(0.0)

    def out_bstr(self) -> FakeOut:
        return FakeOut("")

    def out_long_array(self, size: int) -> FakeOut:
        return FakeOut([0] * size)

    def out_double_array(self, size: int) -> FakeOut:
        return FakeOut([0.0] * size)

    def out_bstr_array(self, size: int) -> FakeOut:
        return FakeOut([""] * size)

    def long_array(self, values: Any) -> list[int]:
        return [int(v) for v in values]

    def double_array(self, values: Any) -> list[float]:
        return [float(v) for v in values]

    def double_array_ref(self, values: Any) -> FakeOut:
        return FakeOut([float(v) for v in values])

    def long_array_ref(self, values: Any) -> FakeOut:
        return FakeOut([int(v) for v in values])


def _ids(arg: Any) -> list[int]:
    """Accept an id, a list of ids or a FakeOut wrapping a list."""
    if isinstance(arg, FakeOut):
        arg = arg.value
    return [int(arg)] if isinstance(arg, (int, float)) else [int(v) for v in arg]


_ANALYSIS_LINE = re.compile(r"^\s*(PERFORM\s+(BUCKLING\s+)?ANALYSIS|PDELTA\b.*\bANALYSIS)",
                            re.IGNORECASE)


class FakeStaad:
    """A two-storey, one-bay plane frame in a Metric (kN, m) base-unit model."""

    def __init__(self, model_path: str = "", *, base_unit: int = 2):
        self.running = True
        self.registered = True
        self.disabled_methods: set[str] = set()
        self.calls: list[str] = []
        self.model_path = model_path
        self.base_unit = base_unit               # 1 English (kip, in) / 2 Metric (kN, m)
        self.length_code, self.force_code = (4, 5) if base_unit == 2 else (0, 0)
        self.silent = False
        self.job_info = ["Fake job", "", "Claude", "07-Dec-26"] + [""] * 9
        self.blank_path_reads = 0
        self.file_units = (4, 5)

        self.nodes: dict[int, tuple[float, float, float]] = {
            1: (0.0, 0.0, 0.0), 2: (6.0, 0.0, 0.0), 3: (0.0, 3.0, 0.0),
            4: (6.0, 3.0, 0.0), 5: (0.0, 6.0, 0.0), 6: (6.0, 6.0, 0.0),
        }
        self.beams: dict[int, tuple[int, int]] = {
            1: (1, 3), 2: (2, 4), 3: (3, 5), 4: (4, 6), 5: (3, 4), 6: (5, 6),
        }
        self.sections: dict[int, str] = {1: "IPE300", 2: "HE200B"}
        self.section_country: dict[int, int] = {1: 7, 2: 7}
        self.beam_section: dict[int, int] = {1: 2, 2: 2, 3: 2, 4: 2, 5: 1, 6: 1}
        self.table_catalogue = {7: {"IPE300", "IPE400", "HE200B"}, 1: {"W12X26"}}
        # name -> (E, poisson, G, density, alpha, damping), base units
        self.materials: dict[str, tuple[float, ...]] = {
            name: (2.05e8, 0.3, 7.9e7, 76.82, 1.2e-5, 0.03)
            for name in ("STEEL", "CONCRETE", "ALUMINUM")}
        self.beam_material: dict[int, str] = {b: "STEEL" for b in self.beams}
        self.primary: dict[int, str] = {1: "DEAD", 2: "LIVE", 3: "WIND X"}
        self.combos: dict[int, tuple[str, list[tuple[int, float]]]] = {
            101: ("1.4D+1.6L", [(1, 1.4), (2, 1.6)]),
        }
        self.supports: dict[int, int] = {1: 2, 2: 2}          # node -> support spec
        # support spec -> (type code 1 pinned / 2 fixed / 3 fixed-but, release flags, springs)
        self.support_specs: dict[int, tuple[int, list[float], list[float]]] = {
            2: (2, [0.0] * 6, [0.0] * 6)}
        self.load_types: dict[int, int] = {1: 0, 2: 1, 3: 3}
        self.member_specs: dict[int, tuple[str, Any]] = {}     # spec -> (kind, data)
        self.member_release: dict[tuple[int, int], list[int]] = {}   # (beam, end) -> flags
        self.member_type: dict[int, int] = {}                  # beam -> spec code
        self.beta: dict[int, float] = {}
        self.selfweight: list[tuple[int, int, float]] = []    # (case, direction, factor)
        self.unstable_nodes: list[tuple[int, str]] = []
        self.active_case = 1
        self.loads: list[dict[str, Any]] = []
        self.results_available = True
        self.modes = [(1.25, 62.0, 0.0, 1.0), (1.60, 0.5, 0.0, 70.0), (3.90, 30.0, 0.0, 2.0)]
        self.analysis_status = 2
        # Phase 2 state
        self.plates: dict[int, list[int]] = {}
        self.plate_thickness_props: dict[int, list[float]] = {}   # ref -> 4 thicknesses (base)
        self.plate_thickness: dict[int, int] = {}                 # plate -> ref
        self.plate_material: dict[int, str] = {}
        self.groups: dict[str, tuple[int, list[int]]] = {}        # name -> (type, ids)
        self.selection: dict[str, set[int]] = {"node": set(), "member": set(), "plate": set()}
        self.element_loads: list[dict[str, Any]] = []
        self.udl = 10.0                                           # synthetic beam UDL, kN/m
        self.steel_ratios: dict[int, float] = {}                  # member -> design ratio
        # Phase 4B
        self.api_commands_before_finish = False
        self.api_pdelta_text: str | None = None
        self.repeat_loads: dict[int, list[tuple[int, float]]] = {}
        self.design_api: dict[int, list] = {}                     # member -> 10 outputs
        self.design_sections: dict[int, str] = {}

        self.root = _Root(self)

    # unit helpers: value given in input units -> base units ---------------------
    def _base_codes(self) -> tuple[int, int]:
        return (4, 5) if self.base_unit == 2 else (0, 0)

    def k_len(self) -> float:
        return _LENGTH_UNITS[self.length_code][1] / _LENGTH_UNITS[self._base_codes()[0]][1]

    def k_force(self) -> float:
        return _FORCE_UNITS[self.force_code][1] / _FORCE_UNITS[self._base_codes()[1]][1]

    def touch(self) -> None:
        """Any edit discards results, as STAAD.Pro does.

        STAAD.Pro 2025 shows a modal "delete the result files?" prompt on the first
        edit of an analysed model unless silent mode is on; here that is an error.
        """
        if self.results_available and not self.silent:
            raise RuntimeError("modal prompt shown: edit made outside silent mode")
        self.results_available = False
        self.analysis_status = 5

    def displacement(self, node: int, case: int) -> list[float]:
        """Synthetic displacements in base units: sway grows with elevation and case."""
        x, y, _ = self.nodes[node]
        scale = self.case_scale(case)
        return [0.001 * y * scale, -0.0002 * scale * (1 if y else 0), 0.0,
                0.0, 0.0, -0.0003 * y * scale]

    def case_scale(self, case: int) -> float:
        if case in self.combos:
            return sum(f * self.case_scale(c) for c, f in self.combos[case][1])
        return float(case)


class _Root:
    def __init__(self, app: FakeStaad):
        self._a = app
        self.Geometry = _Geometry(app)
        self.Property = _Property(app)
        self.Load = _Load(app)
        self.Support = _Support(app)
        self.Output = _Output(app)
        self.Command = _Command(app)
        self.View = _View(app)
        self.Table = object()
        self.Design = object()

    def GetSTAADFile(self, out: FakeOut, full: bool) -> None:
        if self._a.blank_path_reads > 0:          # STAAD.Pro 2025 after an edit
            self._a.blank_path_reads -= 1
            if self._a.blank_path_reads == 0:     # ...and the reload resets the units
                self._a.length_code, self._a.force_code = self._a.file_units
            out.value = ""
            return
        out.value = self._a.model_path

    def GetBaseUnit(self) -> int:
        return self._a.base_unit

    # job information: 13 texts (order found by live_test/api_function_probe3.py)
    def GetFullJobInfo(self, *outs: FakeOut) -> None:
        if len(outs) != 13:
            raise FakeComError(DISP_E_BADPARAMCOUNT)
        for out, value in zip(outs, self._a.job_info):
            out.value = value

    def SetFullJobInfo(self, *values: str) -> None:
        if len(values) != 13:
            raise FakeComError(DISP_E_BADPARAMCOUNT)
        if self._a.results_available and not self._a.silent:
            raise FakeComError(RPC_E_CALL_REJECTED)   # STAAD.Pro shows a modal question
        self._a.touch()
        self._a.job_info = [str(v) for v in values]

    def GetInputUnitForLength(self, out: FakeOut) -> None:
        out.value = _LENGTH_UNITS[self._a.length_code][0]

    def GetInputUnitForForce(self, out: FakeOut) -> None:
        out.value = {3: "mton"}.get(self._a.force_code, _FORCE_UNITS[self._a.force_code][0])

    def SetInputUnits(self, length: int, force: int) -> None:
        self._a.length_code, self._a.force_code = int(length), int(force)

    def GetApplicationVersion(self, a: FakeOut, b: FakeOut, c: FakeOut, d: FakeOut) -> None:
        a.value, b.value, c.value, d.value = 23, 0, 1, 25

    def GetAnalysisStatus(self, path: str, warnings: FakeOut, errors: FakeOut, cpu: FakeOut) -> int:
        warnings.value, errors.value, cpu.value = 0, 0, 0.4
        return self._a.analysis_status

    def SetSilentMode(self, flag: int) -> None:
        self._a.silent = bool(flag)

    def SaveModel(self, silent: int) -> None:
        if self._a.model_path:
            with open(self._a.model_path, "a", encoding="utf-8") as handle:
                handle.write("* saved\n")

    def CloseSTAADFile(self) -> None:
        self._a.model_path = ""

    def NewSTAADFile(self, path: str, length: int, force: int) -> None:
        a = self._a
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("STAAD SPACE\nFINISH\n")
        a.model_path = path
        a.nodes, a.beams, a.supports, a.loads = {}, {}, {}, []
        a.primary, a.combos, a.load_types = {}, {}, {}
        a.sections, a.section_country, a.beam_section, a.beam_material = {}, {}, {}, {}
        a.results_available, a.analysis_status = False, 5
        a.length_code, a.force_code = int(length), int(force)

    def OpenSTAADFile(self, path: str) -> None:
        self._a.model_path = path
        self._a.results_available = False

    def UpdateStructure(self) -> None:
        return None

    def AnalyzeEx(self, silent: int, hidden: int, wait: int) -> int:
        with open(self._a.model_path, "r", encoding="utf-8") as handle:
            has_command = any(_ANALYSIS_LINE.match(line) for line in handle)
        self._a.results_available = has_command
        self._a.analysis_status = 2 if has_command else 5
        if has_command:                          # the engine writes the .ANL output file
            anl = os.path.splitext(self._a.model_path)[0] + ".ANL"
            with open(anl, "w", encoding="utf-8") as handle:
                for node, dof in self._a.unstable_nodes:
                    handle.write(f" ***WARNING - INSTABILITY AT JOINT {node:5d} DIRECTION = {dof}\n")
                handle.write("*********** END OF THE STAAD.Pro RUN ***********\n")
        return self._a.analysis_status

    def IsAnalyzing(self) -> int:
        return 0


class _View:
    """View calls as STAAD.Pro 2025 answers them (probes 3 and 4): window 1 is the model view,
    the table windows refuse ExportView with -1, format codes 0-3 are bmp jpg tga tif."""
    _EXT = {0: "bmp", 1: "jpg", 2: "tga", 3: "tif"}

    def __init__(self, app: FakeStaad):
        self._a = app
        self.active = 1
        self.diagrams: set[int] = set()
        self.direction = "isometric"
        self.exports: list[str] = []
        self.scales = [0.1, 0.5, 0.1, 5.0, 0.05, 200.0, 200.0, 1.0, 1.0, 5.0, 1.0, 1.0, 5.0, 0.1]
        self.scale_history: list[list[float]] = []

    def GetWindowCount(self) -> int:
        return 3

    def GetWindowTitle(self, i: int):
        return {1: "Whole Structure", 2: "Nodes", 3: "Beams"}.get(int(i))

    def SetActiveWindow(self, i: int) -> bool:
        if not 1 <= int(i) <= 3:
            return False
        self.active = int(i)
        return True

    def _show(self, name: str) -> None:
        self.direction = name

    def ShowIsometric(self): self._show("isometric")
    def ShowFront(self): self._show("front")
    def ShowBack(self): self._show("back")
    def ShowLeft(self): self._show("left")
    def ShowRight(self): self._show("right")
    def ShowPlan(self): self._show("top")
    def ShowBottom(self): self._show("bottom")
    def ZoomExtentsMainView(self): pass
    def RefreshView(self): pass

    def GetScaleCount(self) -> int:
        return len(self.scales)

    def GetScaleValues(self, out: FakeOut) -> None:
        out.value = list(self.scales)

    def SetScaleValues(self, values: Any) -> int:
        self.scales = [float(v) for v in values]
        self.scale_history.append(list(self.scales))
        return 1

    def SetDiagramMode(self, code: int, on: bool, refresh: bool) -> None:
        (self.diagrams.add if on else self.diagrams.discard)(int(code))

    def ExportView(self, folder: str, name: str, code: int, overwrite: bool) -> int:
        if int(code) not in self._EXT:
            return -100
        if self.active != 1:
            return -1
        path = os.path.join(folder, f"{name}.{self._EXT[int(code)]}")
        with open(path, "wb") as handle:
            handle.write(b"IMG" + repr((self.direction, sorted(self.diagrams),
                                         getattr(self._a, 'active_case', None))).encode())
        self.exports.append(path)
        return 1


class _Geometry:
    def __init__(self, app: FakeStaad):
        self._a = app

    def GetNodeCount(self) -> int:
        return len(self._a.nodes)

    def GetNodeList(self, out: FakeOut) -> None:
        out.value = sorted(self._a.nodes)

    def GetNodeCoordinates(self, node: int, x: FakeOut, y: FakeOut, z: FakeOut) -> None:
        x.value, y.value, z.value = self._a.nodes[int(node)]   # always base units

    def GetNodeNumber(self, x: float, y: float, z: float) -> int:
        k = self._a.k_len()
        target = (x * k, y * k, z * k)
        for node, xyz in self._a.nodes.items():
            if math.dist(xyz, target) < 1e-6:
                return node
        return 0

    def AddNode(self, x: float, y: float, z: float) -> int:
        k = self._a.k_len()                       # input units -> base
        for existing, xyz in self._a.nodes.items():   # STAAD.Pro 2025 returns an exact match
            if xyz == (x * k, y * k, z * k):
                return existing
        node = max(self._a.nodes, default=0) + 1
        self._a.nodes[node] = (x * k, y * k, z * k)
        self._a.touch()
        return node

    def GetMemberCount(self) -> int:
        return len(self._a.beams)

    def GetBeamList(self, out: FakeOut) -> None:
        out.value = sorted(self._a.beams)

    def GetMemberIncidence(self, beam: int, a: FakeOut, b: FakeOut) -> None:
        a.value, b.value = self._a.beams[int(beam)]

    def AddBeam(self, a: int, b: int) -> int:
        if a not in self._a.nodes or b not in self._a.nodes:
            return -2001
        beam = max(self._a.beams, default=0) + 1
        self._a.beams[beam] = (int(a), int(b))
        self._a.touch()
        return beam

    def GetBeamLength(self, beam: int) -> float:
        a, b = self._a.beams[int(beam)]
        return math.dist(self._a.nodes[a], self._a.nodes[b])

    def GetSolidCount(self) -> int:
        return 0

    # --- plates -----------------------------------------------------------------
    def GetPlateCount(self) -> int:
        return len(self._a.plates)

    def GetPlateList(self, out: FakeOut) -> None:
        out.value = sorted(self._a.plates)

    def AddPlate(self, a: int, b: int, c: int, d: int) -> int:
        nodes = [int(n) for n in (a, b, c, d) if int(n) > 0]
        if any(n not in self._a.nodes for n in nodes):
            return -1
        plate = max(self._a.plates, default=0) + 1
        self._a.plates[plate] = nodes
        self._a.touch()
        return plate

    def GetPlateIncidence(self, plate: int, *outs: FakeOut) -> None:
        nodes = self._a.plates[int(plate)] + [0] * 4
        for out, node in zip(outs, nodes):
            out.value = node

    def DeletePlate(self, plate: int) -> None:
        self._a.plates.pop(int(plate), None)
        self._a.touch()

    def DeleteBeam(self, beam: int) -> None:
        self._a.beams.pop(int(beam), None)
        self._a.touch()

    def DeleteNode(self, node: int) -> None:
        self._a.nodes.pop(int(node), None)
        self._a.touch()

    def SplitBeamInEqlParts(self, beam: int, parts: int) -> None:
        a, b = self._a.beams[int(beam)]
        pa, pb = self._a.nodes[a], self._a.nodes[b]
        prev = a
        for i in range(1, int(parts)):
            t = i / int(parts)
            node = max(self._a.nodes) + 1
            self._a.nodes[node] = tuple(pa[k] + t * (pb[k] - pa[k]) for k in range(3))
            if prev == a:
                self._a.beams[int(beam)] = (a, node)
            else:
                self._a.beams[max(self._a.beams) + 1] = (prev, node)
            prev = node
        self._a.beams[max(self._a.beams) + 1] = (prev, b)
        self._a.touch()

    def SplitBeam(self, beam: int, count: int, distances: Any) -> None:
        a, b = self._a.beams[int(beam)]
        pa, pb = self._a.nodes[a], self._a.nodes[b]
        length = math.dist(pa, pb)
        prev = a
        for i, d in enumerate(sorted(distances)):
            t = d * self._a.k_len() / length
            node = max(self._a.nodes) + 1
            self._a.nodes[node] = tuple(pa[k] + t * (pb[k] - pa[k]) for k in range(3))
            if i == 0:
                self._a.beams[int(beam)] = (a, node)
            else:
                self._a.beams[max(self._a.beams) + 1] = (prev, node)
            prev = node
        self._a.beams[max(self._a.beams) + 1] = (prev, b)
        self._a.touch()

    def MergeNodes(self, keep: int, nodes: Any) -> bool:
        for node in nodes:
            if int(node) == int(keep):
                continue
            for beam, (a, b) in list(self._a.beams.items()):
                self._a.beams[beam] = (keep if a == node else a, keep if b == node else b)
            for plate, inc in self._a.plates.items():
                self._a.plates[plate] = [keep if n == node else n for n in inc]
            self._a.nodes.pop(int(node), None)
        self._a.touch()
        return True

    def GetNoOfBeamsConnectedAtNode(self, node: int) -> int:
        return sum(1 for a, b in self._a.beams.values() if int(node) in (a, b))

    def GetBeamsConnectedAtNode(self, node: int, out: FakeOut) -> None:
        out.value = [m for m, (a, b) in self._a.beams.items() if int(node) in (a, b)]

    # --- groups -------------------------------------------------------------------
    def CreateGroupEx(self, kind: int, name: str, count: int, ids: FakeOut) -> bool:
        self._a.groups[name] = (int(kind), list(ids.value))
        self._a.touch()
        return True

    def GetGroupCount(self, kind: int) -> int:
        return sum(1 for k, _ in self._a.groups.values() if k == int(kind))

    def GetGroupNames(self, kind: int, out: FakeOut) -> None:
        out.value = [n for n, (k, _) in self._a.groups.items() if k == int(kind)]

    def GetGroupEntityCount(self, name: str) -> int:
        return len(self._a.groups.get(name, (0, []))[1])

    def GetGroupEntities(self, name: str, out: FakeOut) -> None:
        out.value = list(self._a.groups[name][1])

    # --- selection ----------------------------------------------------------------
    def _select(self, kind: str, ids: Any, known: Any) -> bool:
        self._a.selection[kind].update(i for i in ids if i in known)
        return True

    def SelectMultipleNodes(self, ids: Any) -> bool:
        return self._select("node", ids, self._a.nodes)

    def SelectMultipleBeams(self, ids: Any) -> bool:
        return self._select("member", ids, self._a.beams)

    def SelectMultiplePlates(self, ids: Any) -> bool:
        return self._select("plate", ids, self._a.plates)

    def ClearNodeSelection(self) -> None:
        self._a.selection["node"].clear()

    def ClearMemberSelection(self) -> None:
        self._a.selection["member"].clear()

    def ClearPlateSelection(self) -> None:
        self._a.selection["plate"].clear()

    def GetNoOfSelectedNodes(self) -> int:
        return len(self._a.selection["node"])

    def GetNoOfSelectedBeams(self) -> int:
        return len(self._a.selection["member"])

    def GetNoOfSelectedPlates(self) -> int:
        return len(self._a.selection["plate"])

    def GetSelectedNodes(self, out: FakeOut) -> None:
        out.value = sorted(self._a.selection["node"])

    def GetSelectedBeams(self, out: FakeOut, sorted_: bool = False) -> None:
        out.value = sorted(self._a.selection["member"])

    def GetSelectedPlates(self, out: FakeOut, sorted_: bool = False) -> None:
        out.value = sorted(self._a.selection["plate"])


class _Property:
    def __init__(self, app: FakeStaad):
        self._a = app

    def GetSectionPropertyCount(self) -> int:
        return len(self._a.sections)

    def GetSectionPropertyList(self, out: FakeOut) -> None:
        out.value = sorted(self._a.sections)

    def GetSectionPropertyName(self, ref: int, out: FakeOut) -> None:
        out.value = self._a.sections[int(ref)]

    def GetSectionPropertyCountry(self, ref: int) -> int:
        return self._a.section_country.get(int(ref), 0)

    def GetSectionPropertyAssignedBeamCount(self, ref: int) -> int:
        return sum(1 for r in self._a.beam_section.values() if r == int(ref))

    def CreateBeamPropertyFromTable(self, country: int, name: str, type_spec: int,
                                    spec1: float, spec2: float) -> int:
        if name.upper() not in self._a.table_catalogue.get(int(country), set()):
            return 0
        ref = max(self._a.sections, default=0) + 1
        self._a.sections[ref] = name.upper()
        self._a.section_country[ref] = int(country)
        self._a.touch()
        return ref

    def CreatePrismaticRectangleProperty(self, yd: float, zd: float) -> int:
        k = self._a.k_len()
        ref = max(self._a.sections, default=0) + 1
        self._a.sections[ref] = f"Rect {yd * k:.3f}x{zd * k:.3f}"
        self._a.touch()
        return ref

    def AssignBeamProperty(self, beams: Any, ref: int) -> int:
        for beam in _ids(beams):
            self._a.beam_section[beam] = int(ref)
        self._a.touch()
        return 0                                  # 0 = success for this function

    def GetBeamSectionPropertyRefNo(self, beam: int) -> int:
        return self._a.beam_section.get(int(beam), 0)

    def AssignMaterialToMember(self, name: str, beams: Any) -> int:
        for beam in _ids(beams):
            self._a.beam_material[beam] = name
        self._a.touch()
        return 0

    def GetBeamMaterialName(self, beam: int) -> str:
        return self._a.beam_material.get(int(beam), "")

    def GetIsotropicMaterialCount(self) -> int:
        return len(self._a.materials)

    def GetIsotropicMaterialProperties(self, index: int, e: FakeOut, poisson: FakeOut,
                                       g: FakeOut, density: FakeOut, alpha: FakeOut,
                                       damping: FakeOut) -> str:
        names = list(self._a.materials)
        if not 1 <= int(index) <= len(names):              # 1-based in this fake
            return ""
        name = names[int(index) - 1]
        (e.value, poisson.value, g.value, density.value, alpha.value,
         damping.value) = self._a.materials[name]
        return name

    def CreateIsotropicMaterialProperties(self, name: str, e: float, poisson: float, g: float,
                                          density: float, alpha: float, damping: float) -> int:
        kf, kl = self._a.k_force(), self._a.k_len()
        self._a.touch()
        self._a.materials[name] = (e * kf / kl ** 2, poisson, g * kf / kl ** 2,
                                   density * kf / kl ** 3, alpha, damping)
        return 1

    def _new_spec(self, kind: str, data: Any) -> int:
        # STAAD.Pro 2025 numbers member specs from 0.
        number = max(self._a.member_specs, default=-1) + 1
        self._a.member_specs[number] = (kind, data)
        return number

    def CreateMemberReleaseSpec(self, end: int, flags: FakeOut, springs: FakeOut) -> int:
        # Like STAAD.Pro 2025: flags sent as doubles are not read (an empty release).
        values = flags.value if all(isinstance(v, int) for v in flags.value) else [0] * 6
        return self._new_spec("release", (int(end), [int(v) for v in values]))

    def CreateMemberTrussSpec(self) -> int:
        return self._new_spec("type", 0)

    def CreateMemberTensionSpec(self) -> int:
        return self._new_spec("type", 1)

    def CreateMemberCompressionSpec(self) -> int:
        return self._new_spec("type", 2)

    def AssignMemberSpecToBeam(self, beams: Any, spec: int) -> int:
        kind, data = self._a.member_specs[int(spec)]
        self._a.touch()
        for beam in _ids(beams):
            if kind == "release":
                self._a.member_release[(beam, data[0])] = data[1]
            else:
                self._a.member_type[beam] = data
        return 0

    def GetMemberReleaseSpecEx(self, beam: int, end: int, n1: FakeOut, n2: FakeOut,
                               n3: FakeOut, n4: FakeOut) -> int:
        n1.value = self._a.member_release.get((int(beam), int(end)), [0] * 6)
        return 1

    def GetMemberSpecCode(self, beam: int, out: FakeOut) -> int:
        out.value = self._a.member_type.get(int(beam), -1)
        return 1

    def AssignBetaAngle(self, beams: Any, angle: float) -> int:
        self._a.touch()
        for beam in _ids(beams):
            self._a.beta[beam] = float(angle)
        return 1

    def CreatePlateThicknessProperty(self, values: FakeOut) -> int:
        ref = max(self._a.plate_thickness_props, default=0) + 1
        self._a.plate_thickness_props[ref] = [float(v) * self._a.k_len() for v in values.value]
        return ref

    def AssignPlateThickness(self, plates: Any, ref: int) -> int:
        for plate in _ids(plates):
            self._a.plate_thickness[plate] = int(ref)
        self._a.touch()
        return 0

    def GetPlateThickness(self, plate: int, out: FakeOut) -> None:
        ref = self._a.plate_thickness.get(int(plate))
        out.value = list(self._a.plate_thickness_props.get(ref, [0.0] * 4))

    def AssignMaterialToPlate(self, name: str, plates: Any) -> int:
        for plate in _ids(plates):
            self._a.plate_material[plate] = name
        self._a.touch()
        return 0

    def GetPlateMaterialName(self, plate: int) -> str:
        return self._a.plate_material.get(int(plate), "")

    def GetBetaAngle(self, beam: int) -> float:
        return self._a.beta.get(int(beam), 0.0)


class _Load:
    def __init__(self, app: FakeStaad):
        self._a = app

    def AddRepeatLoad(self, cases: Any, factors: Any) -> int:
        return _add_repeat_load(self, cases, factors)

    def GetPrimaryLoadCaseCount(self) -> int:
        return len(self._a.primary)

    def GetPrimaryLoadCaseNumbers(self, out: FakeOut) -> None:
        out.value = sorted(self._a.primary)

    def GetLoadCombinationCaseCount(self) -> int:
        return len(self._a.combos)

    def GetLoadCombinationCaseNumbers(self, out: FakeOut) -> None:
        out.value = sorted(self._a.combos)

    def GetLoadCaseTitle(self, number: int) -> str:
        number = int(number)
        if number in self._a.primary:
            return self._a.primary[number]
        return self._a.combos[number][0]

    def GetNoOfLoadAndFactorPairsForCombination(self, number: int) -> int:
        return len(self._a.combos[int(number)][1])

    def GetLoadAndFactorForCombination(self, number: int, cases: FakeOut, factors: FakeOut) -> None:
        terms = self._a.combos[int(number)][1]
        cases.value = [c for c, _ in terms] + [0]
        factors.value = [f for _, f in terms] + [0.0]

    def SetLoadActive(self, number: int) -> bool:
        if int(number) not in self._a.primary:
            return False
        self._a.active_case = int(number)
        return True

    def CreateNewPrimaryLoad(self, title: str) -> int:
        number = max(self._a.primary, default=0) + 1
        self._a.primary[number] = title
        self._a.touch()
        return number

    def CreateNewPrimaryLoadEx(self, title: str, load_type: int) -> int:
        number = self.CreateNewPrimaryLoad(title)
        self._a.load_types[number] = int(load_type)
        return number

    def GetLoadType(self, number: int) -> int:
        return self._a.load_types.get(int(number), 23)

    def SetLoadType(self, number: int, load_type: int) -> bool:
        self._a.load_types[int(number)] = int(load_type)
        return True

    def AddSelfWeightInXYZ(self, direction: int, factor: float) -> int:
        self._a.touch()
        self._a.selfweight.append((self._a.active_case, int(direction), float(factor)))
        return 0

    def CreateNewLoadCombination(self, title: str, number: int) -> int:
        self._a.touch()
        self._a.combos[int(number)] = (title, [])
        return 1

    def AddLoadAndFactorToCombination(self, number: int, case: int, factor: float) -> int:
        self._a.touch()
        # STAAD stores factors in single precision
        import struct
        f32 = struct.unpack("f", struct.pack("f", float(factor)))[0]
        self._a.combos[int(number)][1].append((int(case), f32))
        return 1

    def _rows(self, kind: str, entity: int) -> list[dict[str, Any]]:
        return [load for load in self._a.loads if load["kind"] == kind and load["entity"] == int(entity)]

    def GetNodalLoads(self, node: int, *cols: FakeOut) -> int:
        rows = self._rows("nodal", node)
        for i, col in enumerate(cols):
            col.value = [r["vector"][i] for r in rows]
        return 1

    def GetUDLLoads(self, beam: int, direction: FakeOut, w: FakeOut, d1: FakeOut, d2: FakeOut,
                    d3: FakeOut) -> int:
        rows = self._rows("udl", beam)
        direction.value = [r["direction"] for r in rows]
        w.value = [r["w"] for r in rows]
        d1.value, d2.value, d3.value = ([r["d"][i] for r in rows] for i in range(3))
        return 1

    def GetConcForces(self, beam: int, direction: FakeOut, p: FakeOut, d1: FakeOut,
                      d2: FakeOut) -> int:
        rows = self._rows("conc", beam)
        direction.value = [r["direction"] for r in rows]
        p.value = [r["p"] for r in rows]
        d1.value, d2.value = ([r["d"][i] for r in rows] for i in range(2))
        return 1

    def GetTrapLoads(self, beam: int, direction: FakeOut, w1: FakeOut, w2: FakeOut, d1: FakeOut,
                     d2: FakeOut) -> int:
        rows = self._rows("trap", beam)
        direction.value = [r["direction"] for r in rows]
        w1.value, w2.value = ([r["w"][i] for r in rows] for i in range(2))
        d1.value, d2.value = ([r["d"][i] for r in rows] for i in range(2))
        return 1

    def _add(self, kind: str, ids: Any, **data: Any) -> None:
        for entity in _ids(ids):
            self._a.loads.append({"kind": kind, "case": self._a.active_case, "entity": entity,
                                  **data})
        self._a.touch()

    def _count(self, kind: str, entity: int) -> int:
        return sum(1 for load in self._a.loads
                   if load["kind"] == kind and load["entity"] == int(entity))

    def AddNodalLoad(self, nodes: Any, fx: float, fy: float, fz: float,
                     mx: float, my: float, mz: float) -> bool:
        kf, kl = self._a.k_force(), self._a.k_len()
        self._add("nodal", nodes, vector=[fx * kf, fy * kf, fz * kf,
                                          mx * kf * kl, my * kf * kl, mz * kf * kl])
        return True

    def GetNodalLoadCount(self, node: int) -> int:
        return self._count("nodal", node)

    def AddMemberUniformForce(self, beams: Any, direction: int, w: float, d1: float,
                              d2: float, d3: float) -> int:
        kf, kl = self._a.k_force(), self._a.k_len()
        self._add("udl", beams, direction=direction, w=w * kf / kl, d=[d1 * kl, d2 * kl, d3 * kl])
        return 0                                  # ambiguous return, settled by the count

    def GetUDLLoadCount(self, beam: int) -> int:
        return self._count("udl", beam)

    def AddMemberConcForce(self, beams: Any, direction: int, p: float, d1: float, d2: float) -> bool:
        kf, kl = self._a.k_force(), self._a.k_len()
        self._add("conc", beams, direction=direction, p=p * kf, d=[d1 * kl, d2 * kl])
        return True

    def GetConcForceCount(self, beam: int) -> int:
        return self._count("conc", beam)

    def AddMemberTrapezoidal(self, beams: Any, direction: int, w1: float, w2: float,
                             d1: float, d2: float) -> bool:
        kf, kl = self._a.k_force(), self._a.k_len()
        self._add("trap", beams, direction=direction, w=[w1 * kf / kl, w2 * kf / kl],
                  d=[d1 * kl, d2 * kl])
        return True

    def AddElementPressure(self, plates: Any, direction: int, p: float, x1: float, y1: float,
                           x2: float, y2: float) -> bool:
        if int(direction) not in (1, 2, 3, 4, 5, 6, 7):
            return False
        k = self._a.k_force() / self._a.k_len() ** 2
        for plate in _ids(plates):
            self._a.element_loads.append({"case": self._a.active_case, "plate": plate,
                                          "kind": "pressure", "direction": int(direction),
                                          "p": p * k})
        self._a.touch()
        return True

    def AddElementHydrostaticPressure(self, plates: Any, direction: int, axis: int,
                                      p_min: float, p_max: float) -> bool:
        k = self._a.k_force() / self._a.k_len() ** 2
        for plate in _ids(plates):
            self._a.element_loads.append({"case": self._a.active_case, "plate": plate,
                                          "kind": "hydro", "axis": int(axis),
                                          "range": (p_min * k, p_max * k)})
        self._a.touch()
        return True

    def GetElementPressureLoadCount(self, plate: int) -> int:
        return sum(1 for e in self._a.element_loads if e["plate"] == int(plate)
                   and e["case"] == self._a.active_case and e["kind"] == "pressure")

    def GetElementPressureLoads(self, plate: int, direction: FakeOut, *cols: FakeOut) -> None:
        rows = [e for e in self._a.element_loads if e["plate"] == int(plate)
                and e["case"] == self._a.active_case and e["kind"] == "pressure"]
        direction.value = [r["direction"] for r in rows]
        cols[0].value = [r["p"] for r in rows]
        for col in cols[1:]:
            col.value = [0.0] * len(rows)

    def GetTrapLoadCount(self, beam: int) -> int:
        return self._count("trap", beam)


def _add_repeat_load(load: "_Load", cases: Any, factors: Any) -> int:
    cases = cases.value if isinstance(cases, FakeOut) else cases
    factors = factors.value if isinstance(factors, FakeOut) else factors
    if not isinstance(cases, list) or len(cases) != len(factors):
        raise FakeComError(E_INVALIDARG)
    app = load._a
    app.touch()
    app.repeat_loads[app.active_case] = [(int(c), float(f)) for c, f in zip(cases, factors)]
    return 1


class _Support:
    def __init__(self, app: FakeStaad):
        self._a = app

    def GetSupportCount(self) -> int:
        return len(self._a.supports)

    def GetSupportNodes(self, out: FakeOut) -> None:
        out.value = sorted(self._a.supports)

    def _spec(self, node: int) -> tuple[int, list[float], list[float]]:
        return self._a.support_specs[self._a.supports[int(node)]]

    def GetSupportInformation(self, node: int, release: FakeOut, spring: FakeOut) -> int:
        kind, released, springs = self._spec(node)
        if kind == 2:
            release.value = [1] * 6
        elif kind == 1:
            release.value = [1, 1, 1, 0, 0, 0]
        else:                    # FIXED BUT: 1 = released, -1 = spring, 0 = fixed
            release.value = [1 if r else -1 if k else 0 for r, k in zip(released, springs)]
        spring.value = list(springs)
        return kind

    def GetSupportType(self, node: int) -> int:
        return self._spec(node)[0]

    def _create(self, kind: int, released: list[float], springs: list[float]) -> int:
        number = max(self._a.support_specs, default=0) + 1
        self._a.support_specs[number] = (kind, released, springs)
        return number

    def CreateSupportFixed(self) -> int:
        return self._create(2, [0.0] * 6, [0.0] * 6)

    def CreateSupportPinned(self) -> int:
        return self._create(1, [0.0] * 6, [0.0] * 6)

    def CreateSupportFixedBut(self, released: FakeOut, springs: FakeOut) -> int:
        # Like STAAD.Pro 2025: integer release flags are lost (saved as a bare "FIXED BUT").
        flags = released.value if all(isinstance(v, float) for v in released.value) else [0.0] * 6
        return self._create(3, [float(v) for v in flags], list(springs.value))

    def AssignSupportToNode(self, node: int, spec: int) -> int:
        if int(node) not in self._a.nodes or int(spec) not in self._a.support_specs:
            return 0
        self._a.touch()
        self._a.supports[int(node)] = int(spec)
        return False   # STAAD.Pro 2025 returns False even when the support is assigned


class _Output:
    def __init__(self, app: FakeStaad):
        self._a = app

    def AreResultsAvailable(self) -> bool:
        return self._a.results_available

    def GetMemberSteelDesignRatio(self, member: int, out: FakeOut) -> int:
        ratio = self._a.steel_ratios.get(int(member))
        out.value = -1.0 if ratio is None else ratio
        return 0 if ratio is None else 1

    def GetNodeDisplacements(self, node: int, case: int, out: FakeOut) -> None:
        out.value = self._a.displacement(int(node), int(case))

    def GetSupportReactions(self, node: int, case: int, out: FakeOut) -> None:
        scale = self._a.case_scale(int(case))
        sign = 1 if int(node) == 1 else -1
        out.value = [-5.0 * scale, 100.0 * scale + 10 * sign, 0.0, 0.0, 0.0, 15.0 * scale * sign]

    def GetMemberEndForces(self, member: int, end: int, case: int, out: FakeOut,
                           frame: int = 0) -> None:
        scale = self._a.case_scale(int(case))
        sign = 1 if int(end) == 0 else -1
        out.value = [10.0 * member * scale * sign, 2.0 * scale * sign, 0.0,
                     0.0, 0.0, 7.5 * member * scale * sign * (2 if frame else 1)]

    # --- members: each beam behaves as simply supported under udl x case scale ------
    def _beam(self, member: int, case: int) -> tuple[float, float]:
        a, b = self._a.beams[int(member)]
        return math.dist(self._a.nodes[a], self._a.nodes[b]), self._a.udl * self._a.case_scale(case)

    def GetIntermediateMemberForcesAtDistance(self, member: int, d: float, case: int,
                                              out: FakeOut) -> None:
        length, w = self._beam(member, case)
        out.value = [0.0, w * (length / 2 - d), 0.0, 0.0, 0.0, -w * d * (length - d) / 2]

    def GetMinMaxBendingMoment(self, member: int, q: str, case: int, *outs: FakeOut) -> None:
        length, w = self._beam(member, case)
        values = [-w * length ** 2 / 8, length / 2, 0.0, 0.0] if q.upper() == "MZ" else [0.0] * 4
        for out, v in zip(outs, values):
            out.value = v

    def GetMinMaxShearForce(self, member: int, q: str, case: int, *outs: FakeOut) -> None:
        length, w = self._beam(member, case)
        values = [-w * length / 2, length, w * length / 2, 0.0] if q.upper() == "FY" else [0.0] * 4
        for out, v in zip(outs, values):
            out.value = v

    def GetMinMaxAxialForce(self, member: int, case: int, *outs: FakeOut) -> None:
        for out, v in zip(outs, [-1.0 * member, 0.0, 0.0, 0.0]):
            out.value = v

    def GetIntermediateDeflectionAtDistance(self, member: int, d: float, case: int,
                                            dy: FakeOut, dz: FakeOut) -> None:
        length, w = self._beam(member, case)
        ei = 1.0e4
        dy.value = -w * d * (length ** 3 - 2 * length * d ** 2 + d ** 3) / (24 * ei)
        dz.value = 0.0

    # --- plates: synthetic but deterministic ---------------------------------------
    def GetMemberSteelDesignResults(self, member: int, *outs: FakeOut) -> None:
        values = self._a.design_api.get(int(member))
        if values is None or len(outs) != 10:
            raise FakeComError(E_INVALIDARG)
        for out, value in zip(outs, values):
            out.value = value

    def GetMemberDesignSectionName(self, member: int, *outs: FakeOut) -> str:
        if outs:                                       # the fake answers the return-value form
            raise FakeComError(E_INVALIDARG)
        return self._a.design_sections.get(int(member), "")

    # ---- Phase 3B -------------------------------------------------------------
    def GetStaticCheckResult(self, case: int, applied: FakeOut, reactions: FakeOut) -> None:
        # The fake reports reactions with their own sign (opposing the load), as a support does.
        scale = self._a.case_scale(int(case))
        applied.value = [5.0 * scale, -200.0 * scale, 0.0, 0.0, 0.0, -30.0 * scale]
        reactions.value = [-5.0 * scale, 200.0 * scale, 0.0, 0.0, 0.0, 30.0 * scale]

    # The 2025 behaviour found by live_test/api_function_probe*.py (7 Dec 2026):
    # member end displacements come without rotations; section displacements take a distance
    # in base units; plate corners are addressed by node number and give 6 global nodal
    # forces; GetResultantForceAlongLineForPlateList returns False with zeros.
    def GetMemberEndDisplacements(self, member: int, end: int, case: int, out: FakeOut) -> None:
        a, b = self._a.beams[int(member)]
        node = a if int(end) == 0 else b
        out.value = list(self._a.displacement(int(node), int(case)))[:3] + [0.0, 0.0, 0.0]

    def _distance_ratio(self, member: int, distance: float) -> float:
        a, b = self._a.beams[int(member)]
        length = math.dist(self._a.nodes[a], self._a.nodes[b])
        if not -1e-9 <= float(distance) <= length + 1e-9:
            raise FakeComError(E_INVALIDARG)
        return float(distance) / length

    def GetIntermediateMemberTransDisplacements(self, member: int, distance: float, case: int,
                                                out: FakeOut) -> None:
        r = self._distance_ratio(member, distance)
        out.value = [0.0, -0.004 * r * (1 - r) * 4 * self._a.case_scale(int(case)), 0.0, 0.0, 0.0,
                     0.0]

    def GetIntermediateMemberAbsTransDisplacements(self, member: int, distance: float, case: int,
                                                   out: FakeOut) -> None:
        r = self._distance_ratio(member, distance)
        a, b = self._a.beams[int(member)]
        da = self._a.displacement(int(a), int(case))
        db = self._a.displacement(int(b), int(case))
        out.value = [da[i] + (db[i] - da[i]) * r for i in range(3)] + [0.0, 0.0, 0.0]

    def GetPlateCornerForces(self, plate: int, node: int, case: int, out: FakeOut) -> None:
        incidence = self._a.plates[int(plate)]
        if int(node) not in incidence or len(out.value) != 6:
            raise FakeComError(DISP_E_TYPEMISMATCH)
        k = incidence.index(int(node))
        s = self._a.case_scale(int(case)) * int(plate) * (1 + 0.25 * k)
        out.value = [0.1 * s, 0.0, 1.0 * s, -2.0 * s, 0.5 * s, 0.0]

    def GetResultantForceAlongLineForPlateList(self, *args: Any) -> bool:
        out = args[-1]
        out.value = [0.0] * len(out.value)
        return False

    def GetAllPlateCenterStressesAndMoments(self, plate: int, case: int, out: FakeOut) -> None:
        s = self._a.case_scale(int(case)) * int(plate)
        out.value = [0.1 * s, 0.2 * s, 1.0 * s, -2.0 * s, 0.5 * s, 3.0 * s, 4.0 * s, 0.0]

    def GetPlateCenterVonMisesStresses(self, plate: int, case: int, top: FakeOut,
                                       bottom: FakeOut) -> None:
        s = self._a.case_scale(int(case)) * int(plate)
        top.value, bottom.value = 100.0 * s, 90.0 * s

    def GetPlateCenterNormalPrincipalStresses(self, plate: int, case: int, *outs: FakeOut) -> None:
        s = self._a.case_scale(int(case)) * int(plate)
        for out, v in zip(outs, [50.0 * s, -10.0 * s, 10.0 * s, -45.0 * s]):
            out.value = v

    def GetModalDisplacementAtNode(self, mode: int, node: int, out: FakeOut) -> None:
        top = max(xyz[1] for xyz in self._a.nodes.values()) or 1.0
        ratio = self._a.nodes[int(node)][1] / top
        out.value = [ratio if mode == 1 else 0.0, 0.0, ratio if mode == 2 else 0.0, 0.0, 0.0, 0.0]

    def GetNoOfModesExtracted(self) -> int:
        return len(self._a.modes)

    def GetModeFrequency(self, mode: int, out: FakeOut) -> None:
        out.value = self._a.modes[int(mode) - 1][0]

    def GetModalMassParticipationFactors(self, mode: int, x: FakeOut, y: FakeOut,
                                         z: FakeOut) -> None:
        _, x.value, y.value, z.value = self._a.modes[int(mode) - 1]


class _Command:
    def __init__(self, app: FakeStaad):
        self._a = app

    def PerformAnalysis(self, print_option: int) -> None:
        if self._a.api_commands_before_finish:
            self._write_before_finish("PERFORM ANALYSIS")
            return
        with open(self._a.model_path, "a", encoding="utf-8") as handle:
            handle.write("PERFORM ANALYSIS\n")
        self._a.touch()

    # ---- Phase 4B: the Command calls write the analysis command into the input file -------
    def _lines(self) -> list[str]:
        with open(self._a.model_path, encoding="utf-8") as handle:
            return handle.read().splitlines()

    def _store(self, lines: list[str]) -> None:
        with open(self._a.model_path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        self._a.touch()

    def _write_before_finish(self, command: str) -> None:
        lines = self._lines()
        at = next(i for i, x in enumerate(lines) if x.strip().upper().startswith("FINISH"))
        lines.insert(at, command)
        self._store(lines)

    def DeleteAllAnalysisCommands(self) -> None:
        self._a.api_commands_before_finish = True
        self._store([x for x in self._lines() if not _ANALYSIS_LINE.match(x)])

    def PerformPDeltaAnalysisEx(self, iterations: int, print_option: int, small_delta: int,
                                geometric: int) -> None:
        if self._a.api_pdelta_text is not None:      # simulate STAAD.Pro writing something else
            self._write_before_finish(self._a.api_pdelta_text)
            return
        self._write_before_finish(
            "PDELTA KG ANALYSIS" if geometric else
            f"PDELTA {int(iterations)} ANALYSIS {'SMALLDELTA' if small_delta else 'LARGEDELTA'}")

    def PerformBucklingAnalysisEx(self, method: int, steps: int, print_option: int) -> None:
        self._write_before_finish(f"PERFORM BUCKLING ANALYSIS MAXSTEP {int(steps)}")


def write_std(path: str, with_analysis_command: bool = True) -> str:
    """Write a minimal .std text file for the fake to 'open'."""
    lines = ["STAAD SPACE", "UNIT METER KN", "JOINT COORDINATES", "1 0 0 0; 2 6 0 0;"]
    if with_analysis_command:
        lines.append("PERFORM ANALYSIS")
    lines.append("FINISH")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return os.path.abspath(path)
