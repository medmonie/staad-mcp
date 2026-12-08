"""
staad_bridge.py
===============

Windows COM bridge between Python and Bentley STAAD.Pro through the OpenSTAAD
automation API (ProgID ``StaadPro.OpenSTAAD``), built on ``comtypes``.

Design in one page
------------------
* **One COM thread.**  Every OpenSTAAD call runs on a single dedicated worker
  thread (:class:`ComWorker`).  That thread calls ``CoInitialize`` once when it
  starts and ``CoUninitialize`` once when it stops, after every COM reference
  has been released.  MCP requests arrive on asyncio / thread-pool threads and
  are marshalled onto the worker, so no request can ever fail with
  "CoInitialize has not been called", calls are serialised (STAAD.Pro is not
  re-entrant), and no COM proxy is ever released on a foreign thread.

* **Fully dynamic dispatch.**  OpenSTAAD publishes no usable type information
  to late-bound clients, so comtypes cannot tell methods from properties.  The
  bridge wraps every object in comtypes' dynamic dispatch and flags each method
  the first time it is used (the ``_FlagAsMethod`` step Bentley documents), so
  there are no hand-maintained method lists and no ``comtypes.gen`` cache.

* **Units are never implicit.**  Two facts drive the design:

  1. OpenSTAAD *returns* values (coordinates, forces, displacements ...) in the
     model's **base unit system** - kip/inch for English, kN/metre for Metric -
     regardless of the current input units (Bentley KB "Unit System of
     OpenSTAAD"; OpenSTAAD reference, ``GetBaseUnit``).
  2. OpenSTAAD *accepts* values (loads, distances, section dimensions) in the
     **current input units**.

  For every write the bridge therefore pins STAAD's input units to the base
  system for the duration of the operation, converts the caller's numbers to
  base units in Python, and restores the previous input units afterwards.
  Inside that window "input units" and "returned units" are the same thing, so
  the written values and the read-back verification are unambiguous whatever
  the STAAD.Pro version does.  Results are converted from base units to the
  requested preset in Python and every response carries its unit labels.

* **Return codes are checked, then state is read back.**  OpenSTAAD return
  values are not uniform across functions and versions (Boolean in some, 0 or
  a negative error code in others).  Each call is validated, and wherever the
  API allows it the bridge re-reads the model (node coordinates, member
  incidence, assigned section/material, load counts) to confirm the change.

* **Results are never silently invalidated.**  Any operation that modifies the
  model while analysis results exist raises :class:`ConfirmationRequiredError`
  unless the caller confirmed explicitly.

The module imports on any platform (so tooling and tests work on Linux/macOS);
``comtypes`` is imported only when a real COM connection is made.
"""

from __future__ import annotations

import concurrent.futures
from collections import defaultdict
import ctypes
import functools
import gc
import glob
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Sequence

__version__ = "0.8.1"

log = logging.getLogger("staad_mcp.bridge")

PROGID = "StaadPro.OpenSTAAD"

#: Sentinel distinguishing "optional OpenSTAAD call failed" from a real None result.
_MISSING: Any = object()


# =============================================================================
# Errors
# =============================================================================
class STAADError(Exception):
    """Base class for every error the bridge raises.

    ``code`` is a stable machine-readable identifier, ``hint`` tells the caller
    (usually an AI assistant) what to do next, ``details`` carries structured
    context.  Subclasses only change ``code``.
    """

    code = "staad_error"

    def __init__(self, message: str, *, hint: str | None = None,
                 details: dict[str, Any] | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details = details or {}
        if code:
            self.code = code

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        if self.details:
            out["details"] = self.details
        return out

    def detached(self) -> "STAADError":
        """Copy without traceback/cause, safe to hand to another thread.

        Tracebacks keep frames alive, and frames can hold COM proxies; those
        must only ever be released on the COM thread.
        """
        clone = type(self)(self.message, hint=self.hint, details=dict(self.details))
        clone.code = self.code
        return clone


class STAADNotRunningError(STAADError):
    code = "staad_not_running"


class OpenSTAADNotRegisteredError(STAADError):
    code = "openstaad_not_registered"


class NoModelOpenError(STAADError):
    code = "no_model_open"


class STAADCallError(STAADError):
    code = "openstaad_call_failed"


class STAADBusyError(STAADCallError):
    """STAAD.Pro rejected the call because it is busy (same code as STAADCallError). The call may
    or may not have been started, so it must not be repeated in another form."""


class UnsupportedError(STAADError):
    code = "not_supported_by_this_staad_version"


class ResultsNotAvailableError(STAADError):
    code = "results_not_available"


class ConfirmationRequiredError(STAADError):
    code = "confirmation_required"


class ValidationError(STAADError):
    code = "invalid_input"


class DryRunStop(STAADError):
    """A dry run reached its first change: every check before it passed, nothing was changed.
    details: {"complete": bool, "would_call": "Group.Method" ...} (complete = the whole change was
    worked out, e.g. the diff of an input-file edit)."""
    code = "dry_run_stop"


class ScopeTooLargeError(STAADError):
    code = "scope_too_large"


# HRESULTs worth explaining to the user.  Values are the signed 32-bit form
# that comtypes / ctypes report.
_HRESULT_INFO: dict[int, str] = {
    -2147221021: "MK_E_UNAVAILABLE - no running STAAD.Pro instance is registered",
    -2147221005: "CO_E_CLASSSTRING - the OpenSTAAD COM class is not registered",
    -2147023174: "RPC server unavailable - STAAD.Pro was closed or crashed",
    -2147417848: "RPC_E_DISCONNECTED - the STAAD.Pro session was closed",
    -2147023170: "RPC call failed - STAAD.Pro stopped responding during the call",
    -2147418111: "RPC_E_CALL_REJECTED - STAAD.Pro is busy (modal dialog or running task)",
    -2147417846: "RPC_E_SERVERCALL_RETRYLATER - STAAD.Pro is busy, retry later",
    -2147352570: "DISP_E_UNKNOWNNAME - this STAAD.Pro version does not expose the function",
    -2147352562: "DISP_E_BADPARAMCOUNT - wrong number of arguments for this STAAD.Pro version",
    -2147352571: "DISP_E_TYPEMISMATCH - an argument has the wrong type",
    -2147352567: "DISP_E_EXCEPTION - STAAD.Pro raised an internal exception",
    -2147024891: "E_ACCESSDENIED - STAAD.Pro and this process run at different privilege levels",
    -2147467259: "E_FAIL - STAAD.Pro reported an unspecified failure",
}
_HR_NOT_RUNNING = {-2147221021}
_HR_NOT_REGISTERED = {-2147221005}
_HR_DEAD = {-2147023174, -2147417848, -2147023170}
_HR_BUSY = {-2147418111, -2147417846}
_HR_UNKNOWN_NAME = {-2147352570}
_HR_BAD_PARAM_COUNT = {-2147352562}


def describe_hresult(hr: int | None) -> str:
    if hr is None:
        return "unknown COM error"
    return f"0x{hr & 0xFFFFFFFF:08X} ({_HRESULT_INFO.get(hr, 'COM error')})"


# =============================================================================
# Units
# =============================================================================
# OpenSTAAD unit codes (OpenSTAAD reference, SetInputUnits):
#   length: 0 inch, 1 feet, 2 feet, 3 centimetre, 4 metre, 5 millimetre,
#           6 decimetre, 7 kilometre
#   force : 0 kilopound, 1 pound, 2 kilogram, 3 metric ton, 4 newton,
#           5 kilonewton, 6 meganewton, 7 decanewton
_LENGTH_UNITS: dict[int, tuple[str, float]] = {      # code -> (label, metres per unit)
    0: ("in", 0.0254), 1: ("ft", 0.3048), 2: ("ft", 0.3048), 3: ("cm", 0.01),
    4: ("m", 1.0), 5: ("mm", 0.001), 6: ("dm", 0.1), 7: ("km", 1000.0),
}
_FORCE_UNITS: dict[int, tuple[str, float]] = {       # code -> (label, kN per unit)
    0: ("kip", 4.4482216152605), 1: ("lb", 0.0044482216152605),
    2: ("kg", 0.00980665), 3: ("MT", 9.80665), 4: ("N", 0.001),
    5: ("kN", 1.0), 6: ("MN", 1000.0), 7: ("dN", 0.01),
}
_LENGTH_ALIASES: dict[str, int] = {
    "in": 0, "inch": 0, "inches": 0, "inc": 0,
    "ft": 1, "feet": 1, "foot": 1, "fee": 1,
    "cm": 3, "cms": 3, "centimeter": 3, "centimetre": 3,
    "m": 4, "me": 4, "met": 4, "meter": 4, "metre": 4, "meters": 4, "metres": 4,
    "mm": 5, "mms": 5, "millimeter": 5, "millimetre": 5,
    "dm": 6, "dme": 6, "decimeter": 6, "decimetre": 6,
    "km": 7, "kilometer": 7, "kilometre": 7,
}
_FORCE_ALIASES: dict[str, int] = {
    "kip": 0, "kips": 0, "ki": 0, "kilopound": 0,
    "lb": 1, "lbs": 1, "po": 1, "pound": 1, "pounds": 1,
    "kg": 2, "kgs": 2, "kilogram": 2,
    "mton": 3, "mt": 3, "mto": 3, "metricton": 3, "tonne": 3, "t": 3,
    "n": 4, "ne": 4, "new": 4, "newton": 4,
    "kn": 5, "kns": 5, "kilonewton": 5,
    "mn": 6, "mns": 6, "meganewton": 6,
    "dn": 7, "dns": 7, "decanewton": 7,
}


def _parse_unit(raw: Any, aliases: dict[str, int]) -> int | None:
    """Map whatever GetInputUnitFor* returned (label or numeric code) to a code."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        code = int(raw)
        return code if 0 <= code <= 7 else None
    text = re.sub(r"[\s_\-.]", "", str(raw)).lower()
    if not text:
        return None
    if text.isdigit():
        code = int(text)
        return code if 0 <= code <= 7 else None
    return aliases.get(text)


@dataclass(frozen=True)
class UnitSystem:
    """A length unit + force unit pair, identified by OpenSTAAD codes."""

    length_code: int
    force_code: int

    @property
    def length(self) -> str:
        return _LENGTH_UNITS[self.length_code][0]

    @property
    def force(self) -> str:
        return _FORCE_UNITS[self.force_code][0]

    @property
    def metres_per_length(self) -> float:
        return _LENGTH_UNITS[self.length_code][1]

    @property
    def kn_per_force(self) -> float:
        return _FORCE_UNITS[self.force_code][1]

    def same_as(self, other: "UnitSystem") -> bool:
        return (self.length == other.length) and (self.force == other.force)

    def labels(self) -> dict[str, str]:
        return {
            "length": self.length,
            "force": self.force,
            "moment": f"{self.force}-{self.length}",
            "distributed_force": f"{self.force}/{self.length}",
            "rotation": "rad",
        }


def unit_factor(kind: str, src: UnitSystem, dst: UnitSystem) -> float:
    """Multiplier converting a quantity of ``kind`` from ``src`` to ``dst``."""
    length = src.metres_per_length / dst.metres_per_length
    force = src.kn_per_force / dst.kn_per_force
    if kind == "length":
        return length
    if kind == "force":
        return force
    if kind == "moment":
        return force * length
    if kind == "force_per_length":
        return force / length
    if kind in ("rotation", "none"):
        return 1.0
    raise ValueError(f"unknown quantity kind: {kind}")


# Presets required by the MCP tools: name -> (length code, force code).
UNIT_PRESETS: dict[str, UnitSystem] = {
    "kN_m": UnitSystem(4, 5),
    "kN_mm": UnitSystem(5, 5),
    "MT_m": UnitSystem(4, 3),
    "kip_ft": UnitSystem(1, 0),
    "kip_in": UnitSystem(0, 0),
}
_PRESET_LOOKUP = {name.lower(): name for name in UNIT_PRESETS}


def resolve_preset(name: str) -> tuple[str, UnitSystem]:
    """Return ``(canonical_name, UnitSystem)`` for a preset name (case-insensitive)."""
    key = re.sub(r"[\s\-/]", "_", str(name).strip()).lower()
    canonical = _PRESET_LOOKUP.get(key)
    if canonical is None:
        raise ValidationError(
            f"Unknown unit preset '{name}'.",
            hint=f"Use one of: {', '.join(UNIT_PRESETS)}.",
            details={"supported_presets": list(UNIT_PRESETS)},
        )
    return canonical, UNIT_PRESETS[canonical]


def preset_name_for(system: UnitSystem) -> str | None:
    for name, preset in UNIT_PRESETS.items():
        if preset.same_as(system):
            return name
    return None


# Section tables accepted by Property.CreateBeamPropertyFromTable (country code).
SECTION_TABLES: dict[str, int] = {
    "american": 1, "australian": 2, "british": 3, "canadian": 4, "chinese": 5,
    "dutch": 6, "european": 7, "french": 8, "german": 9, "indian": 10,
    "japanese": 11, "russian": 12, "southafrican": 13, "spanish": 14,
    "venezuelan": 15, "korean": 16, "aluminum": 17, "uscoldformed": 18,
    "iscoldformed": 19,
}

# Member load direction codes (OpenSTAAD reference, AddMemberUniformForce etc.).
MEMBER_DIRECTIONS: dict[str, int] = {
    "X": 1, "Y": 2, "Z": 3, "GX": 4, "GY": 5, "GZ": 6, "PX": 7, "PY": 8, "PZ": 9,
}
_NODE_COMPONENTS: dict[str, int] = {
    "X": 0, "GX": 0, "FX": 0, "Y": 1, "GY": 1, "FY": 1, "Z": 2, "GZ": 2, "FZ": 2,
    "MX": 3, "MY": 4, "MZ": 5,
}
# OpenSTAAD calls that do not edit the model (so do not trigger the post-edit reload).
#: Calls a dry run lets through: they read, or (silent mode, the input units pinned around a write and
#: restored after it) leave the model as it was.
_DRY_RUN_ALLOWED = ("Get", "Is", "Are", "Count", "SetSilentMode", "SetInputUnits")

_NON_EDITING_PREFIXES = ("Get", "Is", "Are", "Set Silent", "SetSilentMode", "SetInputUnits",
                         "UpdateStructure", "Analyze", "Close", "Open", "New", "Save")

_SUPPORT_TYPES = {1: "pinned", 2: "fixed", 3: "fixed_but"}
DOFS = ("FX", "FY", "FZ", "MX", "MY", "MZ")

# Geometry.CreateGroupEx / GetGroupNames type codes (1 and 3 confirmed live on STAAD.Pro 2025).
GROUP_TYPES = {"node": 1, "member": 2, "plate": 3, "solid": 4}

# Load.AddElementPressure direction codes, confirmed live on STAAD.Pro 2025 from the saved
# .std file (0 is rejected): 1/2/3 local x/y/z ("PR LX", "PR LY", "PR"), 4/5/6 = GX/GY/GZ.
PLATE_PRESSURE_DIRECTIONS = {"LX": 1, "LY": 2, "LZ": 3, "GX": 4, "GY": 5, "GZ": 6}


def _sub(a: Sequence[float], b: Sequence[float]) -> list[float]:
    return [x - y for x, y in zip(a, b)]


def _cross(a: Sequence[float], b: Sequence[float]) -> list[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(v: Sequence[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n > 0 else [0.0, 0.0, 0.0]

#: Primary load case types (Load.CreateNewPrimaryLoadEx / GetLoadType codes).
LOAD_TYPES: dict[str, int] = {
    "dead": 0, "live": 1, "roof_live": 2, "wind": 3, "seismic_h": 4, "seismic_v": 5, "snow": 6,
    "fluids": 7, "soil": 8, "rain": 9, "ponding": 10, "dust": 11, "traffic": 12,
    "temperature": 13, "imperfection": 14, "accidental": 15, "flood": 16, "ice": 17,
    "wind_ice": 18, "crane_hook": 19, "mass": 20, "gravity": 21, "push": 22, "none": 23,
}
_LOAD_TYPE_NAMES = {v: k for k, v in LOAD_TYPES.items()}
#: Property.GetMemberSpecCode results.
_MEMBER_SPEC_CODES = {0: "truss", 1: "tension_only", 2: "compression_only", 3: "cable",
                      4: "joist", -1: "none"}


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_dofs(values: Any, what: str) -> list[str]:
    """Normalise a list of degrees of freedom ('FX'..'MZ'); 'ALL', 'MOMENTS', 'FORCES' expand."""
    if not values:
        return []
    if isinstance(values, str):
        values = re.split(r"[\s,;]+", values.strip())
    out: list[str] = []
    for value in values:
        key = str(value).strip().upper()
        expanded = {"ALL": DOFS, "MOMENTS": DOFS[3:], "FORCES": DOFS[:3]}.get(key, (key,))
        for dof in expanded:
            if dof not in DOFS:
                raise ValidationError(f"Unknown degree of freedom '{value}' in {what}.",
                                      hint="Use FX, FY, FZ, MX, MY, MZ (or ALL, FORCES, MOMENTS).")
            if dof not in out:
                out.append(dof)
    return out
_ANALYSIS_STATUS = {
    -2: "invalid model path",
    -1: "analysis terminated",
    0: "general error",
    1: "analysis in progress",
    2: "completed without errors or warnings",
    3: "completed with warnings, no errors",
    4: "completed with errors",
    5: "analysis has not been performed",
}


# =============================================================================
# COM marshalling (the only code that touches comtypes)
# =============================================================================
class OutParam:
    """A by-reference argument that owns its backing buffer.

    ``ref`` is what goes into the COM call; ``value`` reads the result back.
    The buffer lives as long as this object, so COM never sees a dangling
    pointer.
    """

    __slots__ = ("_buffer", "ref", "_reader")

    def __init__(self, buffer: Any, ref: Any, reader: Callable[[], Any]):
        self._buffer = buffer
        self.ref = ref
        self._reader = reader

    @property
    def value(self) -> Any:
        return self._reader()


class ComMarshal:
    """comtypes-backed marshalling: COM lifetime, dispatch, VARIANT/SAFEARRAY.

    Out-parameters follow the pattern Bentley documents for Python: a buffer
    wrapped in a ``VARIANT`` flagged ``VT_BYREF`` (scalar) or
    ``VT_ARRAY | VT_BYREF`` (SAFEARRAY).
    """

    name = "comtypes"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise STAADError(
                "OpenSTAAD is a Windows COM API; this bridge can only connect on Windows.",
                code="unsupported_platform",
                hint="Run the MCP server on the Windows machine where STAAD.Pro is installed.",
            )
        try:
            import comtypes                      # noqa: PLC0415 - Windows-only, lazy
            import comtypes.automation
            import comtypes.client
            import comtypes.client.dynamic
        except ImportError as exc:
            raise STAADError(
                f"The 'comtypes' package is not installed ({exc}).",
                code="missing_dependency",
                hint="Install the project dependencies: `uv sync` or `pip install -r requirements.txt`.",
            ) from None
        self._ct = comtypes
        self._auto = comtypes.automation
        self._client = comtypes.client
        self._dynamic = comtypes.client.dynamic
        self.com_errors: tuple[type[BaseException], ...] = (comtypes.COMError, OSError)
        self._uninitialize: Callable[[], Any] | None = None

    # ---- COM apartment lifetime ------------------------------------------
    def co_initialize(self) -> None:
        """Initialise COM on the calling thread (pywin32 if present, else comtypes)."""
        try:
            import pythoncom                     # noqa: PLC0415 - optional (pywin32)
            pythoncom.CoInitialize()
            self._uninitialize = pythoncom.CoUninitialize
        except ImportError:
            self._ct.CoInitialize()
            self._uninitialize = self._ct.CoUninitialize

    def co_uninitialize(self) -> None:
        if self._uninitialize is not None:
            try:
                self._uninitialize()
            finally:
                self._uninitialize = None

    # ---- object access ----------------------------------------------------
    def _as_dynamic(self, obj: Any) -> Any:
        """Force fully dynamic dispatch so ``_FlagAsMethod`` is always available."""
        dispatch_cls = self._dynamic._Dispatch
        if isinstance(obj, dispatch_cls):
            return obj
        comobj = getattr(obj, "_comobj", None)
        if comobj is not None:
            return dispatch_cls(comobj)
        if isinstance(obj, ctypes.POINTER(self._auto.IDispatch)):
            return dispatch_cls(obj)
        return obj

    def get_active_object(self, progid: str) -> Any:
        """Attach to the running instance; the bridge adds the user-facing guidance."""
        try:
            obj = self._client.GetActiveObject(progid, dynamic=True)
        except self.com_errors as exc:
            hr = self.hresult(exc)
            details = {"hresult": describe_hresult(hr)}
            if hr in _HR_NOT_REGISTERED:
                raise OpenSTAADNotRegisteredError("OpenSTAAD is not registered.",
                                                  details=details) from None
            raise STAADNotRunningError("STAAD.Pro is not running.", details=details) from None
        return self._as_dynamic(obj)

    def child(self, obj: Any, name: str) -> Any:
        """Fetch a sub-object exposed as a property (``root.Geometry`` etc.)."""
        value = getattr(obj, name)
        if isinstance(value, self._dynamic.MethodCaller):
            value = value()                      # exposed as a zero-argument method instead
        return self._as_dynamic(value)

    def call(self, obj: Any, method: str, *args: Any) -> Any:
        flag = getattr(obj, "_FlagAsMethod", None)
        if flag is not None:
            flag(method)
        return getattr(obj, method)(*args)

    def has_method(self, obj: Any, method: str) -> bool | None:
        """True/False if the dispatch interface knows ``method``; None if unknowable."""
        comobj = getattr(obj, "_comobj", None)
        if comobj is None:
            return None
        try:
            comobj.GetIDsOfNames(method)
            return True
        except self.com_errors:
            return False

    @staticmethod
    def hresult(exc: BaseException) -> int | None:
        for attr in ("hresult", "winerror"):
            value = getattr(exc, attr, None)
            if isinstance(value, int):
                # Normalise to signed 32-bit.
                value &= 0xFFFFFFFF
                return value - 0x100000000 if value & 0x80000000 else value
        if exc.args and isinstance(exc.args[0], int):
            value = exc.args[0] & 0xFFFFFFFF
            return value - 0x100000000 if value & 0x80000000 else value
        return None

    # ---- by-reference outputs --------------------------------------------
    def _byref_variant(self, buffer: Any, vartype: int) -> Any:
        variant = self._auto.VARIANT()
        variant._.c_void_p = ctypes.addressof(buffer)
        variant.vt = vartype | self._auto.VT_BYREF
        # The VARIANT only holds the buffer's address. Keep the buffer alive for as long as
        # the VARIANT is: code such as ``call(m.long_array_ref(ids).ref)`` drops the OutParam
        # before the COM call runs, and a SAFEARRAY destroyed at that point hands STAAD.Pro
        # freed memory (empty releases, E_INVALIDARG, or a crash).
        variant._keepalive = buffer
        return variant

    def out_long(self) -> OutParam:
        buf = ctypes.c_long(0)
        return OutParam(buf, self._byref_variant(buf, self._auto.VT_I4), lambda: int(buf.value))

    def out_double(self) -> OutParam:
        buf = ctypes.c_double(0.0)
        return OutParam(buf, self._byref_variant(buf, self._auto.VT_R8), lambda: float(buf.value))

    def out_bstr(self) -> OutParam:
        buf = self._auto.BSTR()                  # NULL BSTR; freed when the object dies
        return OutParam(buf, self._byref_variant(buf, self._auto.VT_BSTR),
                        lambda: buf.value or "")

    def _out_array(self, ctype: Any, vartype: int, initial: list[Any],
                   convert: Callable[[Any], Any]) -> OutParam:
        safearray = self._auto._midlSAFEARRAY(ctype).create(initial)
        safearray._needsfree = True              # we created it: destroy it with the OutParam
        variant = self._byref_variant(safearray, self._auto.VT_ARRAY | vartype)
        return OutParam(safearray, variant, lambda: [convert(v) for v in variant[0]])

    def out_long_array(self, size: int) -> OutParam:
        return self._out_array(ctypes.c_long, self._auto.VT_I4, [0] * size, int)

    def out_double_array(self, size: int) -> OutParam:
        return self._out_array(ctypes.c_double, self._auto.VT_R8, [0.0] * size, float)

    def out_bstr_array(self, size: int) -> OutParam:
        return self._out_array(self._auto.BSTR, self._auto.VT_BSTR, [""] * size,
                               lambda v: "" if v is None else str(v))

    # ---- array inputs ------------------------------------------------------
    def long_array(self, values: Sequence[int]) -> Any:
        """Typed SAFEARRAY(long) passed by value (load functions)."""
        safearray = self._auto._midlSAFEARRAY(ctypes.c_long).create([int(v) for v in values])
        safearray._needsfree = True              # comtypes passes a copy; free our original
        return safearray

    def double_array(self, values: Sequence[float]) -> Any:
        """Typed SAFEARRAY(double) passed by value (Geometry.SplitBeam)."""
        safearray = self._auto._midlSAFEARRAY(ctypes.c_double).create([float(v) for v in values])
        safearray._needsfree = True
        return safearray

    def long_array_ref(self, values: Sequence[int]) -> OutParam:
        """SAFEARRAY(long) wrapped in a by-reference VARIANT (property functions)."""
        return self._out_array(ctypes.c_long, self._auto.VT_I4, [int(v) for v in values], int)

    def double_array_ref(self, values: Sequence[float]) -> OutParam:
        """SAFEARRAY(double) wrapped in a by-reference VARIANT (release/spring vectors)."""
        return self._out_array(ctypes.c_double, self._auto.VT_R8, [float(v) for v in values], float)


def preload_com() -> None:
    """Import comtypes on the calling (main) thread.

    comtypes initialises COM for the thread that first imports it and registers
    the matching CoUninitialize with ``atexit``.  Importing it on the main
    thread at start-up keeps that pair balanced; the worker thread then manages
    its own apartment explicitly.  A no-op off Windows or without comtypes.
    """
    if sys.platform != "win32":
        return
    try:
        import comtypes                          # noqa: F401, PLC0415
    except ImportError:
        log.warning("comtypes is not installed; OpenSTAAD calls will fail until it is.")
    try:
        import pythoncom                         # noqa: F401, PLC0415 - optional (pywin32)
    except ImportError:
        pass


# =============================================================================
# The COM worker thread
# =============================================================================
class ComWorker:
    """A single thread that owns the COM apartment and runs every OpenSTAAD call."""

    def __init__(self, marshal_factory: Callable[[], Any], name: str = "staad-com"):
        self._marshal_factory = marshal_factory
        self._name = name
        self._queue: "queue.Queue[tuple[concurrent.futures.Future, Callable, tuple, dict] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._cleanup: list[Callable[[], None]] = []
        self.marshal: Any = None
        self._startup_error: STAADError | None = None

    def add_cleanup(self, callback: Callable[[], None]) -> None:
        """Register a callable run on the worker thread just before CoUninitialize."""
        self._cleanup.append(callback)

    def on_worker_thread(self) -> bool:
        return self._thread is not None and threading.current_thread() is self._thread

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ready = threading.Event()
            self._startup_error = None
            self._thread = threading.Thread(target=self._run, args=(ready,), name=self._name,
                                            daemon=True)
            self._thread.start()
            ready.wait()
            if self._startup_error is not None:
                error = self._startup_error
                self._thread = None
                raise error

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> concurrent.futures.Future:
        self._ensure_started()
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((future, fn, args, kwargs))
        return future

    def _run(self, ready: threading.Event) -> None:
        try:
            self.marshal = self._marshal_factory()
            self.marshal.co_initialize()
        except STAADError as exc:
            self._startup_error = exc.detached()
            ready.set()
            return
        except Exception as exc:                 # noqa: BLE001 - reported to the caller
            self._startup_error = STAADError(f"Could not initialise COM: {type(exc).__name__}: {exc}",
                                             code="com_initialisation_failed")
            ready.set()
            return
        ready.set()
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                future, fn, args, kwargs = item
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    result = fn(*args, **kwargs)
                except STAADError as exc:
                    future.set_exception(exc.detached())
                except Exception as exc:         # noqa: BLE001 - converted to a clean error
                    # The traceback goes to the log (stderr) only: file paths and source lines
                    # do not belong in a tool answer.
                    log.exception("Unexpected error in %s", getattr(fn, "__name__", fn))
                    future.set_exception(STAADError(
                        f"Internal error: {type(exc).__name__}: {exc}",
                        code="internal_error",
                        hint="The server log (stderr) has the traceback.",
                    ))
                else:
                    future.set_result(result)
                finally:
                    # Drop references to arguments/results before the next job.
                    del item, future, fn, args, kwargs
        finally:
            for callback in self._cleanup:
                try:
                    callback()
                except Exception:                # noqa: BLE001 - shutdown must continue
                    log.debug("cleanup callback failed", exc_info=True)
            gc.collect()                         # release COM proxies on this thread
            try:
                self.marshal.co_uninitialize()
            except Exception:                    # noqa: BLE001
                log.debug("CoUninitialize failed", exc_info=True)

    def stop(self, timeout: float | None = None) -> None:
        """Stop after the job in progress. A write that is cut off leaves STAAD.Pro in silent mode
        with the input units pinned to the base system, so the job gets STAAD_MCP_SHUTDOWN_WAIT
        seconds (default 30) to finish and restore both."""
        if timeout is None:
            timeout = _env_float("STAAD_MCP_SHUTDOWN_WAIT", 30.0)
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return
            self._queue.put(None)
        thread.join(timeout)


def _operation(*, attach: bool = True, require_model: bool = True,
               silent: bool = False) -> Callable:
    """Decorator for public bridge operations.

    Runs the method on the COM worker thread (dispatching to it when called
    from anywhere else) and attaches to STAAD.Pro before the body executes.
    ``silent=True`` puts STAAD.Pro in silent mode for the duration: model edits
    otherwise raise modal prompts (for example "delete the result files?") that
    block the COM call until someone answers them.
    """

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(self: "STAADBridge", *args: Any, **kwargs: Any) -> Any:
            if not self._worker.on_worker_thread():
                return self._worker.submit(wrapper, self, *args, **kwargs).result()
            if attach:
                self._attach(require_model=require_model)
            self._discarding_results = False
            try:
                if not silent:
                    return fn(self, *args, **kwargs)
                self._set_silent(True)
                try:
                    return fn(self, *args, **kwargs)
                finally:
                    self._set_silent(False)
            finally:
                self._discarding_results = False
                self._pinned_base = None

        return wrapper

    return decorate


# =============================================================================
# Result catalogue (what query_results_table / list_available_outputs know)
# =============================================================================
@dataclass(frozen=True)
class ResultSpec:
    name: str
    aliases: tuple[str, ...]
    description: str
    requires: tuple[tuple[str, str], ...]        # (OpenSTAAD group, method) that must exist
    id_columns: tuple[str, ...]
    value_columns: tuple[str, ...]
    per_load_case: bool = True
    derived: bool = False
    filters: tuple[str, ...] = ()


RESULT_CATALOGUE: tuple[ResultSpec, ...] = (
    ResultSpec(
        name="node_displacements",
        aliases=("displacements", "nodal_displacements", "joint_displacements"),
        description="Global nodal translations and rotations per load case/combination. "
                    "RES is the resultant translation.",
        requires=(("Output", "GetNodeDisplacements"),),
        id_columns=("node", "load_case"),
        value_columns=("DX", "DY", "DZ", "RX", "RY", "RZ", "RES"),
        filters=("node", "load_case", "component", "min_abs", "sort_by", "order", "units"),
    ),
    ResultSpec(
        name="support_reactions",
        aliases=("reactions", "support_reaction"),
        description="Global support reactions (forces and moments) at supported nodes "
                    "per load case/combination.",
        requires=(("Support", "GetSupportNodes"), ("Output", "GetSupportReactions")),
        id_columns=("node", "load_case"),
        value_columns=("FX", "FY", "FZ", "MX", "MY", "MZ"),
        filters=("node", "load_case", "component", "min_abs", "sort_by", "order", "units"),
    ),
    ResultSpec(
        name="member_end_forces",
        aliases=("beam_end_forces", "beam_forces", "member_forces", "beam_end_forces_moments",
                 "member_end_forces_moments"),
        description="Member end forces and moments at the start and end node, in the member "
                    "local axes (default) or global axes (filter frame=global).",
        requires=(("Output", "GetMemberEndForces"),),
        id_columns=("member", "end", "node", "load_case"),
        value_columns=("FX", "FY", "FZ", "MX", "MY", "MZ"),
        filters=("member", "load_case", "end", "frame", "component", "min_abs", "sort_by",
                 "order", "units"),
    ),
    ResultSpec(
        name="modal_frequencies",
        aliases=("modes", "modal", "frequencies", "modal_mass_participation", "mode_frequencies"),
        description="Extracted vibration modes: frequency, period and modal mass participation "
                    "(per cent) in global X, Y, Z with cumulative sums.",
        requires=(("Output", "GetNoOfModesExtracted"), ("Output", "GetModeFrequency")),
        id_columns=("mode",),
        value_columns=("frequency_hz", "period_s", "participation_x_pct", "participation_y_pct",
                       "participation_z_pct", "cumulative_x_pct", "cumulative_y_pct",
                       "cumulative_z_pct"),
        per_load_case=False,
        filters=("mode", "sort_by", "order"),
    ),
    ResultSpec(
        name="story_drifts",
        aliases=("story_drift", "storey_drifts", "storey_drift", "drifts", "interstory_drifts",
                 "interstorey_drifts"),
        description="Inter-storey drift DERIVED by this server from nodal displacements: nodes are "
                    "grouped by elevation, lateral displacements are averaged per level, and the "
                    "difference between consecutive levels is divided by the storey height. "
                    "OpenSTAAD exposes no native storey-drift query, so this is not STAAD.Pro's "
                    "PRINT STORY DRIFT table.",
        requires=(("Output", "GetNodeDisplacements"), ("Geometry", "GetNodeCoordinates")),
        id_columns=("load_case", "level", "elevation"),
        value_columns=(),                        # axis-dependent, filled at run time
        derived=True,
        filters=("load_case", "levels", "vertical_axis", "min_nodes_per_level", "sort_by",
                 "order", "units"),
    ),
    ResultSpec(
        name="member_forces_along_length",
        aliases=("intermediate_forces", "member_forces_along", "forces_along_length",
                 "section_forces"),
        description="Member forces and moments (local axes) at equal stations along each member "
                    "(filter 'stations', default 11) or at given distances ('distances').",
        requires=(("Output", "GetIntermediateMemberForcesAtDistance"),),
        id_columns=("member", "load_case", "distance"),
        value_columns=("FX", "FY", "FZ", "MX", "MY", "MZ"),
        filters=("member", "load_case", "stations", "distances", "component", "min_abs",
                 "sort_by", "order", "units"),
    ),
    ResultSpec(
        name="member_force_envelope",
        aliases=("force_envelope", "member_envelope", "min_max_forces", "envelope"),
        description="Maximum and minimum bending moment (MZ, MY), shear (FY, FZ) and axial force "
                    "(FX) per member and load case, with their positions along the member.",
        requires=(("Output", "GetMinMaxBendingMoment"), ("Output", "GetMinMaxShearForce"),
                  ("Output", "GetMinMaxAxialForce")),
        id_columns=("member", "load_case", "quantity"),
        value_columns=("min", "min_at", "max", "max_at", "abs_max"),
        filters=("member", "load_case", "quantity", "component", "min_abs", "sort_by", "order",
                 "units"),
    ),
    ResultSpec(
        name="member_deflections",
        aliases=("deflections", "section_displacements", "member_deflection", "local_deflections"),
        description="Maximum local deflection of each member relative to its chord, where it "
                    "occurs, the span/deflection ratio, and a check against L/'limit' if given.",
        requires=(("Output", "GetIntermediateDeflectionAtDistance"),),
        id_columns=("member", "load_case"),
        value_columns=("length", "max_dy", "dy_at", "max_dz", "dz_at", "max_local", "span_ratio"),
        filters=("member", "load_case", "stations", "limit", "component", "min_abs", "sort_by",
                 "order", "units"),
    ),
    ResultSpec(
        name="plate_forces",
        aliases=("plate_moments", "plate_centre_forces", "plate_center_forces", "shell_forces"),
        description="Plate centre moments per unit width (MX, MY, MXY), shears and membrane forces "
                    "per unit width (QX, QY, NX, NY, NXY) and the stresses STAAD.Pro reports.",
        requires=(("Output", "GetAllPlateCenterStressesAndMoments"),),
        id_columns=("plate", "load_case"),
        value_columns=("MX", "MY", "MXY", "QX", "QY", "NX", "NY", "NXY", "SQX", "SQY", "SX",
                       "SY", "SXY"),
        filters=("plate", "load_case", "component", "min_abs", "sort_by", "order", "units"),
    ),
    ResultSpec(
        name="plate_stresses",
        aliases=("von_mises", "plate_von_mises", "principal_stresses", "shell_stresses"),
        description="Plate centre von Mises and normal principal stresses, top and bottom.",
        requires=(("Output", "GetPlateCenterVonMisesStresses"),
                  ("Output", "GetPlateCenterNormalPrincipalStresses")),
        id_columns=("plate", "load_case"),
        value_columns=("VM_top", "VM_bottom", "VM_max", "SMAX_top", "SMIN_top", "SMAX_bottom",
                       "SMIN_bottom"),
        filters=("plate", "load_case", "component", "min_abs", "sort_by", "order", "units"),
    ),
    ResultSpec(
        name="mode_shapes",
        aliases=("mode_shape", "modal_displacements", "eigenvectors"),
        description="Normalised nodal displacements per vibration mode (filter 'mode'; default "
                    "the first six).",
        requires=(("Output", "GetModalDisplacementAtNode"), ("Output", "GetModeFrequency")),
        id_columns=("mode", "node"),
        value_columns=("frequency_hz", "DX", "DY", "DZ", "RX", "RY", "RZ"),
        per_load_case=False,
        filters=("mode", "node", "component", "min_abs", "sort_by", "order"),
    ),
    ResultSpec(
        name="load_listing",
        aliases=("loads", "load_list", "applied_loads"),
        description="Every readable load in the chosen primary load cases: nodal loads, member "
                    "loads and plate pressures, with values and positions, for audit.",
        requires=(("Load", "SetLoadActive"),),
        id_columns=("load_case", "entity_type", "entity", "kind", "direction"),
        value_columns=("value",),
        filters=("node", "member", "plate", "load_case", "component", "min_abs", "sort_by",
                 "order", "units"),
    ),
    ResultSpec(
        name="static_check",
        aliases=("statics_check", "equilibrium", "equilibrium_check", "load_balance"),
        description="STAAD.Pro's static equilibrium check per load case: the applied load summed "
                    "about the origin against the support reactions, and the residual. "
                    "(OpenSTAAD GetStaticCheckResult.)",
        requires=(("Output", "GetStaticCheckResult"),),
        id_columns=("load_case",),
        value_columns=("applied_FX", "applied_FY", "applied_FZ", "applied_MX", "applied_MY",
                       "applied_MZ", "reaction_FX", "reaction_FY", "reaction_FZ", "reaction_MX",
                       "reaction_MY", "reaction_MZ", "residual_FX", "residual_FY", "residual_FZ",
                       "residual_MX", "residual_MY", "residual_MZ", "residual_pct"),
        filters=("load_case", "component", "min_abs", "sort_by", "order", "units"),
    ),
    ResultSpec(
        name="member_displacements",
        aliases=("member_end_displacements", "member_section_displacements",
                 "deflected_shape", "member_displaced_shape"),
        description="Member end displacements (global DX..RZ of the end nodes) and section "
                    "displacements at stations along each member: local translations from "
                    "GetIntermediateMemberTransDisplacements and absolute ones from "
                    "GetIntermediateMemberAbsTransDisplacements.",
        requires=(("Output", "GetNodeDisplacements"),
                  ("Output", "GetIntermediateMemberTransDisplacements")),
        id_columns=("member", "load_case", "position"),
        value_columns=("distance", "DX", "DY", "DZ", "RX", "RY", "RZ", "local_dx", "local_dy",
                       "local_dz", "abs_dx", "abs_dy", "abs_dz"),
        filters=("member", "load_case", "stations", "component", "min_abs", "sort_by", "order",
                 "units"),
    ),
    ResultSpec(
        name="plate_corner_forces",
        aliases=("plate_corner_moments", "plate_nodal_forces", "corner_forces"),
        description="Plate nodal forces at each corner node, in global axes: FX, FY, FZ, MX, "
                    "MY, MZ that the plate exerts at the node (OpenSTAAD GetPlateCornerForces). "
                    "Summed over the plates on one side of a line they give the exact force "
                    "crossing the line (see plate_line_resultants); they are forces, not "
                    "moments per unit width.",
        requires=(("Output", "GetPlateCornerForces"),),
        id_columns=("plate", "corner", "node", "load_case"),
        value_columns=("FX", "FY", "FZ", "MX", "MY", "MZ"),
        filters=("plate", "node", "load_case", "component", "min_abs", "sort_by", "order",
                 "units"),
    ),
    ResultSpec(
        name="plate_line_resultants",
        aliases=("line_resultants", "cut_line_forces", "section_cut", "plate_cut_forces",
                 "resultants_along_line"),
        description="Resultant force and moment crossing a line of plate edges: the plate "
                    "nodal forces (GetPlateCornerForces) of the given plates, summed at the "
                    "nodes on the straight line from start_node to end_node, with moments "
                    "about the line's mid-point; totals in global axes, the moment about the "
                    "line itself (M_about_line) and values per unit length. Needs filters "
                    "'plate' (the plates on ONE side of the line), 'start_node' and 'end_node'.",
        requires=(("Output", "GetPlateCornerForces"),),
        id_columns=("load_case",),
        value_columns=("FX", "FY", "FZ", "MX", "MY", "MZ", "M_about_line", "FX_per_length",
                       "FY_per_length", "FZ_per_length", "MX_per_length", "MY_per_length",
                       "MZ_per_length", "M_about_line_per_length", "line_length",
                       "nodes_on_line"),
        filters=("plate", "start_node", "end_node", "load_case", "component", "min_abs",
                 "sort_by", "order", "units"),
    ),
)
_RESULT_LOOKUP: dict[str, ResultSpec] = {}
for _spec in RESULT_CATALOGUE:
    _RESULT_LOOKUP[_spec.name] = _spec
    for _alias in _spec.aliases:
        _RESULT_LOOKUP[_alias] = _spec


#: Result types get_analysis_summary summarises (tools_impl._SUMMARISERS has one entry each).
SUMMARY_RESULT_TYPES = ("support_reactions", "story_drifts", "modal_frequencies",
                        "node_displacements", "member_force_envelope", "member_deflections",
                        "member_forces_along_length", "plate_forces", "plate_stresses",
                        "plate_corner_forces", "static_check")


def resolve_result_type(name: str) -> ResultSpec:
    key = re.sub(r"[\s\-]+", "_", str(name).strip()).lower()
    spec = _RESULT_LOOKUP.get(key)
    if spec is None:
        raise ValidationError(
            f"Unknown result_type '{name}'.",
            hint="Call list_available_results to see the supported result types.",
            details={"supported_result_types": [s.name for s in RESULT_CATALOGUE]},
        )
    return spec


# =============================================================================
# Small helpers
# =============================================================================
def parse_id_list(expr: Any, what: str = "id") -> list[int]:
    """Parse ``"1,2,5-10"``, ``"1 2 3"``, ``"1 TO 10"``, ``"5 TO 20 BY 5"`` or a list."""
    if expr is None:
        return []
    if isinstance(expr, (list, tuple, set)):
        out: list[int] = []
        for item in expr:
            out.extend(parse_id_list(item, what))
        return list(dict.fromkeys(out))          # de-duplicate, keep order
    if isinstance(expr, bool):
        raise ValidationError(f"{what} must be an integer, not a boolean.")
    if isinstance(expr, int):
        return [expr]
    if isinstance(expr, float):
        if expr != int(expr):
            raise ValidationError(f"{what} must be an integer, got {expr}.")
        return [int(expr)]
    text = str(expr).strip().upper()
    if not text:
        return []
    text = re.sub(r"\s*-\s*", " TO ", text) if re.fullmatch(r"[\d\s,;\-]+", text) else text
    tokens = [t for t in re.split(r"[\s,;]+", text) if t]
    out = []
    i = 0
    try:
        while i < len(tokens):
            start = int(tokens[i])
            if i + 2 < len(tokens) and tokens[i + 1] == "TO":
                end = int(tokens[i + 2])
                step = 1
                i += 3
                if i + 1 < len(tokens) and tokens[i] == "BY":
                    step = int(tokens[i + 1])
                    i += 2
                if step <= 0 or end < start:
                    raise ValueError
                out.extend(range(start, end + 1, step))
            else:
                out.append(start)
                i += 1
    except (ValueError, IndexError):
        raise ValidationError(
            f"Could not parse {what} list '{expr}'.",
            hint="Use forms such as '12', '1,2,5-10', '1 TO 10' or '5 TO 20 BY 5'.",
        ) from None
    return list(dict.fromkeys(out))


def _clean_name(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).upper()


def _no_booleans(value: Any, name: str) -> None:
    """True is an int to Python (float(True) == 1.0): refuse it where a quantity is expected."""
    if isinstance(value, bool) or (isinstance(value, (list, tuple))
                                   and any(isinstance(v, bool) for v in value)):
        raise ValidationError(f"{name} must be a number, not true or false.")


def _local_path(file_path: str) -> str:
    """Absolute path of a model file on this PC. Network (UNC) and device paths are refused unless
    STAAD_MCP_ALLOW_UNC=1: checking a \\\\host\\share path makes Windows sign in to that host, and a
    path can reach this server from a document or page the assistant read."""
    raw = os.path.expandvars(os.path.expanduser(str(file_path or "").strip()))
    if not raw:
        raise ValidationError("file_path is required.")
    path = os.path.abspath(raw)
    remote = raw.replace("/", "\\").startswith("\\\\") or path.replace("/", "\\").startswith("\\\\")
    if remote and os.environ.get("STAAD_MCP_ALLOW_UNC", "").strip().lower() not in ("1", "true", "yes"):
        raise ValidationError(
            f"'{file_path}' is a network or device path; this server opens and saves models on this PC only.",
            hint="Copy the model to a local folder, or set STAAD_MCP_ALLOW_UNC=1 in the server's environment.")
    if os.name == "nt" and not remote and ":" in path[2:]:
        # C:\folder\model.std:name is an NTFS alternate data stream: a file hidden behind another file
        raise ValidationError(f"'{file_path}' has a ':' after the drive letter; give the path of a file.")
    return path


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _one_line(text: Any, what: str) -> str:
    """Text that STAAD.Pro writes into the .std command file (titles, job information).

    It must stay on one line: a line break in it would start a new input command."""
    value = str(text or "").strip()
    if _CONTROL_CHARS.search(value):
        raise ValidationError(f"{what} must be one line of plain text (no line breaks, tabs or "
                              "other control characters).")
    return value


def _env_int(name: str, default: int) -> int:
    """A whole-number setting from the environment; a value that is not one is logged and the
    default is used (a typing mistake in the client's config must not fail every call)."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        log.warning("%s=%r is not a whole number; using %d", name, raw, default)
        return default


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    """A number of seconds from the environment, never below ``minimum``; a value that is not a
    finite number is logged and the default is used (see _env_int)."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        log.warning("%s=%r is not a number; using %g", name, raw, default)
        return default
    return max(minimum, value)


def _capped(items: list[Any], limit: int) -> tuple[list[Any], bool]:
    return (items[:limit], True) if len(items) > limit else (items, False)


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def find_staad_executable() -> str | None:
    """Locate Bentley.Staad.exe: ``STAAD_MCP_EXE`` first, then standard folders."""
    override = os.environ.get("STAAD_MCP_EXE")
    if override:
        return override if os.path.isfile(override) else None
    roots = [os.environ.get("ProgramFiles", r"C:\Program Files"),
             os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
    patterns = (r"Bentley\Engineering\STAAD.Pro*\STAAD\Bentley.Staad.exe",
                r"Bentley\STAAD.Pro*\STAAD\Bentley.Staad.exe")
    found: list[str] = []
    for root in roots:
        if not root:
            continue
        for pattern in patterns:
            found.extend(glob.glob(os.path.join(root, pattern)))
    if not found:
        return None
    return max(found, key=os.path.getmtime)      # newest installation wins


_ANALYSIS_COMMAND = re.compile(r"^\s*(PERF\w*|PDEL\w*|NONL\w*)\b.*\bANAL\w*", re.IGNORECASE)


def std_has_analysis_command(path: str) -> bool | None:
    """True/False if the saved .std contains an analysis command; None if unreadable."""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return any(_ANALYSIS_COMMAND.match(line) for line in handle)
    except OSError:
        return None


# =============================================================================
# The bridge
# =============================================================================
class STAADBridge:
    """High-level, thread-safe access to a running STAAD.Pro through OpenSTAAD.

    Public methods can be called from any thread; they execute on the COM
    worker thread.  Async callers use :meth:`submit` and await the future.
    """

    #: OpenSTAAD sub-objects exposed as properties of the root object.
    GROUPS = ("Geometry", "Property", "Load", "Support", "Output", "Command", "View",
              "Table", "Design")

    def __init__(self, marshal_factory: Callable[[], Any] | None = None, *,
                 max_com_queries: int | None = None, busy_retries: int = 6):
        self._worker = ComWorker(marshal_factory or ComMarshal)
        self._worker.add_cleanup(self._detach)
        self._root: Any = None
        self._groups: dict[str, Any] = {}
        self._model_path: str = ""
        self._title_cache: dict[int, str] = {}
        # Working units chosen with set_units, per model file (see _wait_for_model_path).
        self._chosen_units: dict[str, UnitSystem] = {}
        self._discarding_results = False   # set by _guard_results for the current write
        self._pinned_base: UnitSystem | None = None   # base units pinned for a write
        self.dry_run = False               # set by actions.py around a dry_run call (see _call)
        self._busy_retries = busy_retries
        self._api_forms: dict[str, str] = {}   # OpenSTAAD function -> the argument form it accepted
        self.max_com_queries = int(max_com_queries or _env_int("STAAD_MCP_MAX_COM_QUERIES", 20000))
        self.scan_limit = _env_int("STAAD_MCP_SCAN_LIMIT", 20000)
        self.max_batch_items = _env_int("STAAD_MCP_MAX_BATCH", 5000)

    # ------------------------------------------------------------------ plumbing
    @property
    def _m(self) -> Any:
        return self._worker.marshal

    def submit(self, method: str, *args: Any, _dry_run: bool = False,
               **kwargs: Any) -> concurrent.futures.Future:
        """Schedule a public operation on the COM thread and return its future.

        ``_dry_run`` belongs to the job: it is set and cleared on the COM thread around the
        operation. The caller's task can be cancelled (the client went away) while the job
        is still running; a flag owned by that task would then be cleared under the job and
        turn the rest of a dry run into real edits."""
        fn = getattr(self, method)

        def job() -> Any:
            self.dry_run = bool(_dry_run)
            try:
                return fn(*args, **kwargs)
            finally:
                self.dry_run = False

        job.__name__ = method
        return self._worker.submit(job)

    def close(self) -> None:
        """Release COM references and stop the worker (CoUninitialize)."""
        self._worker.stop()

    def _detach(self) -> None:
        """Drop every COM reference (runs on the COM thread)."""
        self._groups.clear()
        self._root = None
        self._title_cache.clear()
        gc.collect()

    def _read_model_path(self) -> str:
        out = self._m.out_bstr()
        self._call("Root", "GetSTAADFile", out.ref, True)
        return (out.value or "").strip()

    def _acquire(self) -> Any:
        """Get the running OpenSTAAD object, with actionable errors when it is absent."""
        try:
            return self._m.get_active_object(PROGID)
        except OpenSTAADNotRegisteredError as exc:
            raise OpenSTAADNotRegisteredError(
                "The OpenSTAAD COM class 'StaadPro.OpenSTAAD' is not registered on this machine.",
                hint="Install or repair STAAD.Pro so OpenSTAAD is registered, then start "
                     "STAAD.Pro once as a normal user.",
                details=exc.details) from None
        except STAADNotRunningError as exc:
            raise STAADNotRunningError(
                "STAAD.Pro is not running, so there is no OpenSTAAD session to attach to.",
                hint="Start STAAD.Pro and open a .std model, or call open_or_save_model with "
                     "action='open' and a file_path so the server launches STAAD.Pro. If STAAD.Pro "
                     "is already open, run it and this server at the same privilege level (both "
                     "as a normal user, or both 'Run as administrator').",
                details=exc.details) from None

    def _wait_for_model_path(self) -> str:
        """Wait for a model that was open a moment ago to be reported again.

        Right after an edit that discards analysis results, STAAD.Pro 2025 reports
        no active file for a few seconds while it rewrites its files. Poll (with a
        fresh OpenSTAAD object each time) instead of concluding that no model is open.
        """
        started = time.monotonic()
        deadline = started + _env_float("STAAD_MCP_MODEL_WAIT", 20.0)
        path = ""
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                path = self._read_model_path()
                if not path:
                    self._detach()
                    self._root = self._acquire()
                    path = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                path = ""
            if path:
                log.info("STAAD.Pro reported the model again after %.1f s",
                         time.monotonic() - started)
                self._groups.clear()             # sub-objects may have been replaced too
                self._model_path = path
                self._reapply_chosen_units()
                break
        return path

    def _settle_after_reload(self) -> bool:
        """Watch for the reload STAAD.Pro does after the first edit of a model with results.

        STAAD.Pro deletes the result files and reloads the model a moment after that edit;
        while it reloads, the model path reads blank. Poll for that blank (up to
        STAAD_MCP_RELOAD_WINDOW seconds), then wait for the model to come back and re-pin the
        base units. Returns True once the reload has been seen; until then every further
        edit of the operation is followed by another watch, because not every OpenSTAAD
        call that changes the model starts the reload (creating a spec, for example).
        """
        window = _env_float("STAAD_MCP_RELOAD_WINDOW", 2.5)
        deadline = time.monotonic() + window
        seen = False
        while True:
            try:
                path = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                path = ""
            if not path:
                seen = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if not seen:
            return False
        self._discarding_results = False
        self._wait_for_model_path()
        if self._pinned_base is not None:
            # The reload falls back to the file's UNIT; the write in progress needs base units.
            self._set_input_units(self._pinned_base)
        return True

    def _reapply_chosen_units(self) -> None:
        """Restore the set_units choice: STAAD.Pro's reload falls back to the file's UNIT."""
        chosen = self._chosen_units.get(os.path.normcase(self._model_path))
        if chosen is None:
            return
        current = self._input_units()["system"]
        if current is None or not current.same_as(chosen):
            try:
                self._set_input_units(chosen)
                log.info("Re-applied working units %s-%s after STAAD.Pro reloaded the model",
                         chosen.force, chosen.length)
            except STAADError as exc:
                log.warning("Could not re-apply working units: %s", exc.message)

    def _attach(self, *, require_model: bool = True) -> str:
        """Attach to the active STAAD.Pro instance, re-attaching if the session died."""
        path: str | None = None
        if self._root is not None:
            try:
                path = self._read_model_path()
            except STAADError:
                self._detach()                   # stale proxy: STAAD.Pro was restarted
            else:
                if not path and self._model_path:
                    path = self._wait_for_model_path()
        if self._root is None:
            self._root = self._acquire()
            self._groups.clear()
            self._title_cache.clear()
            try:
                path = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                path = ""                        # some builds fail here when no model is open
        if path != self._model_path:
            self._groups.clear()                 # model switched: refresh sub-objects
            self._title_cache.clear()
        self._model_path = path or ""
        if require_model and not self._model_path:
            raise NoModelOpenError(
                "STAAD.Pro is running but no .std model is open.",
                hint="Open a model in STAAD.Pro, or call open_or_save_model with action='open' "
                     "and the full path of a .std file.",
            )
        return self._model_path

    def _group(self, name: str) -> Any:
        """Return the root object ('Root') or a cached OpenSTAAD sub-object."""
        if self._root is None:
            raise STAADNotRunningError("Not attached to STAAD.Pro.")
        if name == "Root":
            return self._root
        obj = self._groups.get(name)
        if obj is None:
            try:
                obj = self._m.child(self._root, name)
            except self._m.com_errors as exc:
                raise self._translate(f"{name} (sub-object)", exc) from None
            if obj is None:
                raise UnsupportedError(f"This STAAD.Pro version exposes no OpenSTAAD '{name}' object.")
            self._groups[name] = obj
        return obj

    # Named accessors for the core OpenSTAAD interfaces.  COM proxies belong to
    # the COM thread: use these inside bridge operations, or go through
    # :meth:`call_openstaad` from other threads.
    @property
    def geometry(self) -> Any:
        return self._group("Geometry")

    @property
    def properties(self) -> Any:
        return self._group("Property")

    @property
    def load(self) -> Any:
        return self._group("Load")

    @property
    def support(self) -> Any:
        return self._group("Support")

    @property
    def output(self) -> Any:
        return self._group("Output")

    @property
    def command(self) -> Any:
        return self._group("Command")

    def _translate(self, label: str, exc: BaseException) -> STAADError:
        """Turn a raw COM exception into a descriptive STAADError."""
        hr = self._m.hresult(exc)
        if hr in _HR_DEAD:
            self._detach()
            return STAADNotRunningError(
                f"The connection to STAAD.Pro was lost while calling OpenSTAAD {label}.",
                hint="STAAD.Pro was closed or crashed. Restart it, reopen the model and retry.",
                details={"hresult": describe_hresult(hr)},
            )
        if hr in _HR_UNKNOWN_NAME:
            return UnsupportedError(
                f"OpenSTAAD {label} is not available in this STAAD.Pro version.",
                hint="Call list_available_results to see what this installation supports.",
                details={"hresult": describe_hresult(hr)},
            )
        if hr in _HR_BUSY:
            return STAADBusyError(
                f"STAAD.Pro is busy and rejected OpenSTAAD {label}.",
                hint="Close any open dialog in STAAD.Pro (or wait for the running task) and retry.",
                details={"hresult": describe_hresult(hr)},
            )
        return STAADCallError(
            f"OpenSTAAD {label} failed: {describe_hresult(hr)}.",
            details={"hresult": describe_hresult(hr), "com_message": str(exc)[:300]},
        )

    def _call(self, group: str, method: str, *args: Any) -> Any:
        """Invoke ``group.method(*args)`` with busy-retry and error translation."""
        obj = self._group(group)
        label = method if group == "Root" else f"{group}.{method}"
        if self.dry_run and not method.startswith(_DRY_RUN_ALLOWED):
            raise DryRunStop(
                f"Dry run: every check passed; the first change would be {label}.",
                details={"complete": False, "would_call": label,
                         "arguments": [a if isinstance(a, (int, float, str, bool)) else type(a).__name__
                                       for a in args][:12]})
        attempt = 0
        while True:
            try:
                value = self._m.call(obj, method, *args)
                if self._discarding_results and not method.startswith(_NON_EDITING_PREFIXES):
                    # First edit of a model with results: STAAD.Pro now deletes the result
                    # files and reloads the model. Let that finish before the next call.
                    self._settle_after_reload()
                return value
            except self._m.com_errors as exc:
                if self._m.hresult(exc) in _HR_BUSY and attempt < self._busy_retries:
                    attempt += 1
                    time.sleep(0.5)
                    continue
                raise self._translate(label, exc) from None

    def _try(self, group: str, method: str, *args: Any, default: Any = None) -> Any:
        """Call an optional API; return ``default`` if this version lacks it or it fails."""
        try:
            return self._call(group, method, *args)
        except (STAADNotRunningError, DryRunStop):
            # DryRunStop: an optional call that changes the model is still the dry run's first change,
            # not a call this version lacks
            raise
        except STAADError:
            return default

    def _supports(self, group: str, method: str) -> bool | None:
        try:
            return self._m.has_method(self._group(group), method)
        except STAADNotRunningError:
            raise
        except STAADError:
            return False

    # ---- return-code validation ---------------------------------------------
    @staticmethod
    def _rc_state(rc: Any) -> str:
        """Classify an OpenSTAAD return value: 'ok', 'failed' or 'ambiguous'.

        Booleans: True ok / False failed.  Integers: negative = error code,
        positive = ok, zero is 'ambiguous' because some functions use 0 for
        success and others for failure - those are settled by a read-back.
        """
        if rc is True:
            return "ok"
        if rc is False:
            return "failed"
        if isinstance(rc, (int, float)):
            if rc < 0:
                return "failed"
            return "ok" if rc > 0 else "ambiguous"
        return "ambiguous"

    def _require_ok(self, label: str, rc: Any) -> str:
        state = self._rc_state(rc)
        if state == "failed":
            raise STAADCallError(
                f"OpenSTAAD {label} reported failure (return value {rc!r}).",
                details={"return_value": repr(rc)},
            )
        return state

    def _require_id(self, label: str, rc: Any, minimum: int = 1) -> int:
        """Validate a function that returns a new entity number (>= minimum).

        Member specification numbers are zero-based in STAAD.Pro 2025, so the spec
        creators pass minimum=0; geometry, loads and supports start at 1."""
        if isinstance(rc, bool) or not isinstance(rc, (int, float)) or int(rc) < minimum:
            raise STAADCallError(
                f"OpenSTAAD {label} did not return a valid number (return value {rc!r}).",
                details={"return_value": repr(rc)},
            )
        return int(rc)

    # ------------------------------------------------------------------ units
    def _base_system(self) -> UnitSystem:
        rc = self._call("Root", "GetBaseUnit")
        try:
            code = int(rc)
        except (TypeError, ValueError):
            code = 0
        if code == 1:
            return UnitSystem(0, 0)              # English: inch, kip
        if code == 2:
            return UnitSystem(4, 5)              # Metric: metre, kN
        raise STAADCallError(f"GetBaseUnit returned an unexpected value ({rc!r}).")

    def _input_units(self) -> dict[str, Any]:
        """Current input units as codes (None when unrecognised) plus the raw strings."""
        length = self._m.out_bstr()
        force = self._m.out_bstr()
        self._try("Root", "GetInputUnitForLength", length.ref)
        self._try("Root", "GetInputUnitForForce", force.ref)
        l_code = _parse_unit(length.value, _LENGTH_ALIASES)
        f_code = _parse_unit(force.value, _FORCE_ALIASES)
        system = UnitSystem(l_code, f_code) if l_code is not None and f_code is not None else None
        return {"raw_length": length.value, "raw_force": force.value, "system": system}

    def _set_input_units(self, target: UnitSystem) -> None:
        """Set STAAD's input units and verify the change by reading them back."""
        self._call("Root", "SetInputUnits", int(target.length_code), int(target.force_code))
        current = self._input_units()["system"]
        if current is not None and not current.same_as(target):
            raise STAADCallError(
                f"SetInputUnits did not take effect: requested {target.force}-{target.length}, "
                f"STAAD.Pro reports {current.force}-{current.length}.",
            )

    def _units_report(self, base: UnitSystem | None = None) -> dict[str, Any]:
        base = base or self._base_system()
        current = self._input_units()
        system: UnitSystem | None = current["system"]
        return {
            "input_units": {
                "length": system.length if system else current["raw_length"],
                "force": system.force if system else current["raw_force"],
                "preset": preset_name_for(system) if system else None,
                "recognised": system is not None,
            },
            "base_unit_system": {
                "name": "Metric" if base.length == "m" else "English",
                "length": base.length,
                "force": base.force,
                "note": "OpenSTAAD returns all values in base units; this server converts them.",
            },
        }

    def _display_system(self, units: str | None, base: UnitSystem) -> tuple[str | None, UnitSystem]:
        """Units for reporting: explicit preset, else the model's input units, else base."""
        if units:
            return resolve_preset(units)
        system = self._input_units()["system"]
        if system is not None:
            return preset_name_for(system), system
        return preset_name_for(base), base

    @contextmanager
    def _base_units_pinned(self) -> Iterator[dict[str, Any]]:
        """Pin input units to the base system for a write; restore them afterwards."""
        base = self._base_system()
        before = self._input_units()
        previous: UnitSystem | None = before["system"]
        switched = previous is None or not previous.same_as(base)
        if switched:
            self._set_input_units(base)
        state: dict[str, Any] = {"base": base, "previous": previous, "warnings": []}
        self._pinned_base = base
        try:
            yield state
        finally:
            self._pinned_base = None
            if self._discarding_results:
                # STAAD.Pro deletes the result files and reloads the model ~0.5 s after the
                # first edit. A COM call that lands inside that reload can take STAAD.Pro
                # down, so let the reload finish before touching the units again.
                self._settle_after_reload()
            if switched:
                if previous is None:
                    state["warnings"].append(
                        "The previous input units could not be identified "
                        f"('{before['raw_length']}', '{before['raw_force']}') and were left at the "
                        f"base units ({base.force}-{base.length}).")
                else:
                    try:
                        self._set_input_units(previous)
                    except STAADError as exc:
                        state["warnings"].append(
                            f"Could not restore the previous input units: {exc.message}")

    # ------------------------------------------------------------ model inquiry
    def _results_held(self) -> bool:
        """What STAAD.Pro itself reports: it holds result files for the open model, whether or
        not they still match the input file."""
        rc = self._try("Output", "AreResultsAvailable", default=False)
        if isinstance(rc, str):
            rc = rc.strip().lower() == "true"
        return bool(rc)

    def _results_available(self) -> bool:
        # Results read before an edit of the input file by this server no longer match it.
        return self._results_held() and not self._results_stale()

    def _refuse_while_analyzing(self, action: str) -> None:
        """run_analysis(wait_for_completion=false) returns while the engine is still running;
        nothing may change the model or its input file until it has finished."""
        if self._try("Root", "IsAnalyzing", default=False):
            raise STAADError(
                f"STAAD.Pro is running an analysis; '{action}' did not start.",
                code="analysis_running",
                hint="Poll get_model_status until analysis_status reports completion, then repeat "
                     "the call.",
                details={"model_file": self._model_path})

    def _guard_results(self, action: str, confirmed: bool) -> bool:
        """Refuse to modify a model that has results unless explicitly confirmed."""
        self._refuse_while_analyzing(action)
        held = self._results_held()
        available = held and not self._results_stale()
        # The reload watch follows what STAAD.Pro holds, not what this server still reports:
        # results that are stale after an input-file edit are deleted by STAAD.Pro on the next
        # edit exactly like current ones, with the same reload and the same loss of the pinned
        # base units. They need no confirmation (they are already reported as unavailable).
        self._discarding_results = bool(held and (confirmed or not available))
        if available and not confirmed:
            raise ConfirmationRequiredError(
                f"The model has analysis results and '{action}' modifies it; STAAD.Pro will "
                "discard or outdate those results.",
                hint="Extract any results you still need, then repeat the call with "
                     "allow_unlock: true.",
                details={"action": action, "results_available": True,
                         "model_file": self._model_path},
            )
        return available

    def _count(self, group: str, method: str) -> int | None:
        value = self._try(group, method)
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _id_list(self, group: str, count_method: str, list_method: str) -> list[int]:
        count = self._count(group, count_method) or 0
        if count <= 0:
            return []
        out = self._m.out_long_array(count)
        self._call(group, list_method, out.ref)
        return [int(v) for v in out.value]

    def _node_ids(self) -> list[int]:
        return self._id_list("Geometry", "GetNodeCount", "GetNodeList")

    def _beam_ids(self) -> list[int]:
        return self._id_list("Geometry", "GetMemberCount", "GetBeamList")

    def _support_nodes(self) -> list[int]:
        return self._id_list("Support", "GetSupportCount", "GetSupportNodes")

    def _primary_cases(self) -> list[int]:
        return self._id_list("Load", "GetPrimaryLoadCaseCount", "GetPrimaryLoadCaseNumbers")

    def _combination_cases(self) -> list[int]:
        return self._id_list("Load", "GetLoadCombinationCaseCount", "GetLoadCombinationCaseNumbers")

    def _case_title(self, number: int) -> str:
        if number not in self._title_cache:
            title = self._try("Load", "GetLoadCaseTitle", int(number), default="")
            self._title_cache[number] = str(title or "").strip()
        return self._title_cache[number]

    def _node_xyz(self, node: int) -> tuple[float, float, float]:
        """Node coordinates in base units."""
        x, y, z = self._m.out_double(), self._m.out_double(), self._m.out_double()
        self._call("Geometry", "GetNodeCoordinates", int(node), x.ref, y.ref, z.ref)
        return (x.value, y.value, z.value)

    def _member_incidence(self, member: int) -> tuple[int, int]:
        a, b = self._m.out_long(), self._m.out_long()
        self._call("Geometry", "GetMemberIncidence", int(member), a.ref, b.ref)
        return (a.value, b.value)

    def _version(self) -> str | None:
        outs = [self._m.out_long() for _ in range(4)]
        try:
            self._call("Root", "GetApplicationVersion", *[o.ref for o in outs])
        except STAADNotRunningError:
            raise
        except STAADError:
            return None
        return ".".join(str(o.value) for o in outs)

    def _analysis_status(self, max_messages: int = 0) -> dict[str, Any] | None:
        """GetAnalysisStatus for the open model (None if this version lacks it)."""
        warnings, errors, cpu = self._m.out_long(), self._m.out_long(), self._m.out_double()
        try:
            rc = self._call("Root", "GetAnalysisStatus", self._model_path, warnings.ref,
                            errors.ref, cpu.ref)
        except STAADNotRunningError:
            raise
        except STAADError:
            return None
        try:
            code = int(rc)
        except (TypeError, ValueError):
            code = 0
        status: dict[str, Any] = {
            "code": code,
            "description": _ANALYSIS_STATUS.get(code, "unknown status"),
            "warnings": warnings.value,
            "errors": errors.value,
            "cpu_time_seconds": round(cpu.value, 3),
        }
        if max_messages > 0:
            for key, count, method in (("error_messages", errors.value, "GetAnalysisErrorMessages"),
                                       ("warning_messages", warnings.value,
                                        "GetAnalysisWarningMessages")):
                if count and count > 0:
                    out = self._m.out_bstr_array(int(count))
                    if self._try("Root", method, self._model_path, out.ref, default=_MISSING) \
                            is not _MISSING:
                        messages = [m for m in out.value if m]
                        status[key], cut = _capped(messages, max_messages)
                        if cut:
                            status[f"{key}_truncated"] = True
        return status

    def _counts(self) -> dict[str, int | None]:
        return {
            "nodes": self._count("Geometry", "GetNodeCount"),
            "members": self._count("Geometry", "GetMemberCount"),
            "plates": self._count("Geometry", "GetPlateCount"),
            "solids": self._count("Geometry", "GetSolidCount"),
            "primary_load_cases": self._count("Load", "GetPrimaryLoadCaseCount"),
            "load_combinations": self._count("Load", "GetLoadCombinationCaseCount"),
            "supports": self._count("Support", "GetSupportCount"),
        }

    def _status_dict(self) -> dict[str, Any]:
        base = self._base_system()
        version = self._version()
        report: dict[str, Any] = {
            "staad_version": version,
            "api_version": {"staad_build": version, "bridge": __version__,
                            "openstaad_binding": "late-bound IDispatch (STAAD.Pro registers no "
                                                 "type library; see live_test/coverage.md)"},
            "model_file": self._model_path,
            "model_folder": os.path.dirname(self._model_path),
        }
        report.update(self._units_report(base))
        report["results_available"] = self._results_available()
        report["analysis_status"] = self._analysis_status()
        report["counts"] = self._counts()
        return report

    # =========================================================================
    # Public operations
    # =========================================================================
    @_operation()
    def call_openstaad(self, group: str, method: str, *args: Any) -> Any:
        """Call any OpenSTAAD function with plain arguments (int, float, str, bool).

        ``group`` is 'Root' or a sub-object name ('Geometry', 'Property', 'Load',
        'Support', 'Output', 'Command', ...).  The call runs on the COM thread
        with busy-retry and error translation, e.g.
        ``bridge.call_openstaad("Geometry", "GetNodeCount")``.  Functions with
        by-reference outputs need a dedicated bridge method.
        """
        if group != "Root" and group not in self.GROUPS:
            raise ValidationError(f"Unknown OpenSTAAD group '{group}'.",
                                  details={"groups": ["Root", *self.GROUPS]})
        return self._call(group, str(method), *args)

    @_operation()
    def get_model_status(self) -> dict[str, Any]:
        """Version, active model, units, results availability and model counts."""
        report = self._status_dict()
        report["bridge_version"] = __version__
        return report

    # ---------------------------------------------------------------- open/save
    def _launch(self, model_path: str | None = None) -> str:
        """Start STAAD.Pro (opening ``model_path`` directly) and wait for OpenSTAAD."""
        if self.dry_run:
            raise DryRunStop("Dry run: STAAD.Pro is not running; it would be started"
                             + (f" with {model_path}." if model_path else "."),
                             details={"complete": False, "would_call": "start STAAD.Pro"})
        exe = find_staad_executable()
        if exe is None:
            raise STAADError(
                "STAAD.Pro is not running and its executable could not be located.",
                code="staad_executable_not_found",
                hint="Start STAAD.Pro manually, or set the STAAD_MCP_EXE environment variable to "
                     "the full path of Bentley.Staad.exe.",
            )
        log.info("Launching STAAD.Pro: %s", exe)
        # DEVNULL handles: the child must never inherit the MCP stdio pipes.
        # The model goes on the command line: STAAD.Pro opens it itself once any start-up
        # dialog (licence notice, sign-in) is dismissed, so nothing is lost to a dialog.
        subprocess.Popen([exe, model_path] if model_path else [exe], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
        timeout = _env_float("STAAD_MCP_LAUNCH_TIMEOUT", 120.0, minimum=1.0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self._root = self._m.get_active_object(PROGID)
                self._groups.clear()
                return exe
            except STAADNotRunningError:
                time.sleep(1.5)
        raise STAADError(
            f"STAAD.Pro was started but did not register its OpenSTAAD object within {timeout:.0f} s.",
            code="staad_launch_timeout",
            hint="Check for a licence or sign-in dialog in STAAD.Pro, then retry. Raise "
                 "STAAD_MCP_LAUNCH_TIMEOUT if STAAD.Pro simply needs longer to start.",
        )

    def _leave_current_model(self, current: str, requested: str, if_model_open: str) -> None:
        """Close the open model before opening/creating another, as the caller chose."""
        if if_model_open not in ("refuse", "save_then_switch", "switch_without_saving"):
            raise ValidationError("if_model_open must be 'refuse', 'save_then_switch' or "
                                  "'switch_without_saving'.")
        if if_model_open == "refuse":
            raise ConfirmationRequiredError(
                f"Another model is open in STAAD.Pro: {current}",
                hint="Repeat the call with if_model_open='save_then_switch' to save it first, "
                     "or 'switch_without_saving' to close it and discard unsaved changes.",
                details={"open_model": current, "requested_model": requested,
                         "results_available": self._results_available()},
            )
        self._refuse_while_analyzing("closing the open model")
        if if_model_open == "save_then_switch":
            self._model_path = current
            self._save_active()
        self._set_silent(True)
        try:
            self._call("Root", "CloseSTAADFile")
        finally:
            self._set_silent(False)
        self._model_path = ""
        self._groups.clear()
        self._title_cache.clear()

    @_operation(attach=False)
    def open_model(self, file_path: str, if_model_open: str = "refuse",
                   launch_if_not_running: bool = True) -> dict[str, Any]:
        """Open a .std file, launching STAAD.Pro if needed."""
        if not file_path:
            raise ValidationError("file_path is required to open a model.")
        path = _local_path(file_path)
        if not path.lower().endswith(".std"):
            raise ValidationError(f"'{path}' is not a .std file.")
        if not os.path.isfile(path):
            raise ValidationError(f"Model file not found: {path}")
        if if_model_open not in ("refuse", "save_then_switch", "switch_without_saving"):
            raise ValidationError("if_model_open must be 'refuse', 'save_then_switch' or "
                                  "'switch_without_saving'.")

        launched: str | None = None
        try:
            current = self._attach(require_model=False)
        except STAADNotRunningError:
            if not launch_if_not_running:
                raise
            launched = self._launch(path)
            try:
                current = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                current = ""

        if current and _same_path(current, path):
            self._model_path = current
            report = self._status_dict()
            report.update({"action": "open", "already_open": True, "staad_launched": False})
            return report

        if current:
            self._leave_current_model(current, path, if_model_open)

        self._groups.clear()
        self._title_cache.clear()
        timeout = _env_float("STAAD_MCP_OPEN_TIMEOUT", 180.0, minimum=1.0)
        if launched:
            timeout += _env_float("STAAD_MCP_LAUNCH_TIMEOUT", 120.0, minimum=1.0)
        deadline = time.monotonic() + timeout
        # A freshly launched STAAD.Pro opens the file from its command line, so never send
        # OpenSTAADFile then: a second request for a file that is still loading behind a
        # dialog only adds an "is already opened" notice. Otherwise send it, and resend
        # every 20 s: STAAD.Pro drops the request while a modal dialog is showing.
        next_request = time.monotonic()
        requests = 4 if launched else 0
        opened = ""
        while time.monotonic() < deadline:
            if time.monotonic() >= next_request and requests < 4:
                self._call("Root", "OpenSTAADFile", path)
                requests += 1
                next_request = time.monotonic() + 20.0
            time.sleep(0.5)
            try:
                opened = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                opened = ""                      # STAAD.Pro is still loading the file
            if opened and _same_path(opened, path):
                break
        if not opened or not _same_path(opened, path):
            raise STAADCallError(
                f"STAAD.Pro did not open '{path}' within {timeout:.0f} s.",
                hint="Look for a dialog in STAAD.Pro (licence notice, file conversion prompt), "
                     "dismiss it and retry.",
                details={"active_model_reported": opened,
                         "open_requests_sent": 0 if launched else requests},
            )
        self._model_path = opened
        self._groups.clear()
        report = self._status_dict()
        report.update({"action": "open", "already_open": False,
                       "staad_launched": bool(launched), "staad_executable": launched})
        return report

    def _set_silent(self, silent: bool) -> None:
        """Suppress / restore STAAD.Pro dialogs (best effort; older versions lack it)."""
        self._try("Root", "SetSilentMode", 1 if silent else 0)

    def _save_active(self) -> dict[str, Any]:
        path = self._model_path
        if self.dry_run:                         # a dry run reads the file as last saved, never saves it
            return {"model_file": path, "file_written": False,
                    "note": "Dry run: the model was not saved; the file as last saved was used."}

        def stamp() -> tuple[int, int] | None:
            try:
                info = os.stat(path)
            except OSError:
                return None
            return (info.st_mtime_ns, info.st_size)

        before = stamp()
        self._call("Root", "SaveModel", 1)       # 1 = save silently
        after = before
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            after = stamp()
            if after is not None and after != before:
                break
            time.sleep(0.25)
        written = after is not None and after != before
        return {
            "model_file": path,
            "file_written": written,
            "file_modified_time": time.strftime("%Y-%m-%d %H:%M:%S",
                                                time.localtime(after[0] / 1e9)) if after else None,
            "note": None if written else "The file on disk did not change; STAAD.Pro had no "
                                         "unsaved changes to write.",
        }

    @_operation(silent=True)
    def save_model(self, file_path: str | None = None) -> dict[str, Any]:
        """Save the active model; optionally also write a copy to ``file_path``."""
        self._refuse_while_analyzing("open_or_save_model save")   # the engine is reading this file
        if self.dry_run and not file_path:
            raise DryRunStop("Dry run: the active model would be saved in place.",
                             details={"complete": True, "would_save": self._model_path})
        report = self._save_active()
        report["action"] = "save"
        if file_path:
            target = _local_path(file_path)
            if not _same_path(target, self._model_path):
                if not target.lower().endswith(".std"):
                    raise ValidationError(f"'{target}' is not a .std file path.")
                if os.path.exists(target):
                    raise ValidationError(
                        f"'{target}' already exists; it was not overwritten.",
                        hint="Choose a new file name for the copy.")
                if not os.path.isdir(os.path.dirname(target)):
                    raise ValidationError(f"Folder does not exist: {os.path.dirname(target)}")
                if self.dry_run:
                    raise DryRunStop(f"Dry run: the model would be saved and copied to {target}.",
                                     details={"complete": True, "would_save": self._model_path,
                                              "would_copy_to": target})
                shutil.copy2(self._model_path, target)
                report["copy_written_to"] = target
                report["copy_note"] = ("This is not a 'Save As': the active model was saved and "
                                       "copied; STAAD.Pro remains on the original file.")
        return report

    # -------------------------------------------------------------------- units
    @_operation(silent=True)
    def set_units(self, unit_preset: str, confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Set STAAD.Pro's working (input) units to a preset and confirm the state."""
        name, target = resolve_preset(unit_preset)
        before = self._input_units()["system"]
        if before is not None and before.same_as(target):
            self._chosen_units[os.path.normcase(self._model_path)] = target
            report = self._units_report()
            report.update({"requested_preset": name, "changed": False,
                           "results_available": self._results_available()})
            return report
        had_results = self._guard_results("set_units", confirm_invalidate_results)
        self._set_input_units(target)
        self._chosen_units[os.path.normcase(self._model_path)] = target
        report = self._units_report()
        still = self._results_available()
        report.update({
            "requested_preset": name,
            "changed": True,
            "previous_input_units": ({"length": before.length, "force": before.force}
                                     if before else None),
            "results_available": still,
            "results_invalidated": bool(had_results and not still),
        })
        return report

    # -------------------------------------------------------------- definitions
    def _materials(self) -> list[dict[str, Any]] | None:
        """Isotropic materials (None if the API is unavailable)."""
        count = self._count("Property", "GetIsotropicMaterialCount")
        if count is None:
            return None
        found: dict[str, dict[str, Any]] = {}
        # The index base differs between releases; probe 0..count and keep named hits.
        for index in range(0, count + 1):
            if len(found) >= count:
                break
            outs = [self._m.out_double() for _ in range(6)]
            name = self._try("Property", "GetIsotropicMaterialProperties", index,
                             *[o.ref for o in outs])
            name = str(name or "").strip()
            if not name or name in found:
                continue
            e, poisson, g, density, alpha, damping = (o.value for o in outs)
            found[name] = {"name": name, "E": e, "poisson": poisson, "G": g, "density": density,
                           "alpha": alpha, "damping": damping}
        return list(found.values())

    def _section_properties(self) -> list[dict[str, Any]]:
        refs = self._id_list("Property", "GetSectionPropertyCount", "GetSectionPropertyList")
        sections = []
        for ref in refs:
            name = self._m.out_bstr()
            self._try("Property", "GetSectionPropertyName", int(ref), name.ref)
            entry: dict[str, Any] = {"ref": int(ref), "name": (name.value or "").strip()}
            country = self._try("Property", "GetSectionPropertyCountry", int(ref))
            if isinstance(country, (int, float)) and not isinstance(country, bool):
                entry["table_code"] = int(country)
                entry["table"] = next((k for k, v in SECTION_TABLES.items() if v == int(country)),
                                      None)
            assigned = self._try("Property", "GetSectionPropertyAssignedBeamCount", int(ref))
            if isinstance(assigned, (int, float)) and not isinstance(assigned, bool):
                entry["members_assigned"] = int(assigned)
            sections.append(entry)
        return sections

    def _combination_terms(self, number: int) -> list[dict[str, Any]] | None:
        count = self._try("Load", "GetNoOfLoadAndFactorPairsForCombination", int(number))
        try:
            n = int(count)
        except (TypeError, ValueError):
            return None
        if n <= 0:
            return []
        cases = self._m.out_long_array(n + 1)    # one spare slot: some builds write n+1 values
        factors = self._m.out_double_array(n + 1)
        if self._try("Load", "GetLoadAndFactorForCombination", int(number), cases.ref,
                     factors.ref, default=_MISSING) is _MISSING:
            return None
        # STAAD stores factors in single precision (1.4 comes back as 1.39999998).
        return [{"load_case": int(c), "factor": float(f"{float(f):.6g}")}
                for c, f in zip(cases.value[:n], factors.value[:n])]

    def _support_groups(self, limit: int) -> dict[str, Any]:
        nodes = self._support_nodes()
        groups: dict[tuple, dict[str, Any]] = {}
        for node in nodes:
            release = self._m.out_long_array(6)
            spring = self._m.out_double_array(6)
            kind = self._try("Support", "GetSupportInformation", int(node), release.ref,
                             spring.ref, default=_MISSING)
            if kind is _MISSING:
                kind = self._try("Support", "GetSupportType", int(node))
                key: tuple = (kind,)
                detail: dict[str, Any] = {}
            else:
                rel = tuple(int(v) for v in release.value)
                spr = tuple(round(float(v), 6) for v in spring.value)
                key = (kind, rel, spr)
                # GetSupportInformation flags mean "restrained" for FIXED / PINNED but
                # "released" for FIXED BUT (STAAD.Pro 2025, confirmed live).
                if _SUPPORT_TYPES.get(_as_int(kind)) == "fixed_but":
                    detail = {"released": [d for d, f in zip(DOFS, rel) if f == 1]}
                else:
                    detail = {"restrained_FX_FY_FZ_MX_MY_MZ": list(rel)}  # 1 = restrained
                if any(spr):
                    detail["springs_base_units"] = list(spr)
            try:
                kind_name = _SUPPORT_TYPES.get(int(kind), f"type_{kind}")
            except (TypeError, ValueError):
                kind_name = "unknown"
            group = groups.setdefault(key, {"type": kind_name, **detail, "nodes": []})
            group["nodes"].append(int(node))
        out = []
        for group in groups.values():
            shown, cut = _capped(group["nodes"], limit)
            entry = {k: v for k, v in group.items() if k != "nodes"}
            entry.update({"node_count": len(group["nodes"]), "nodes": shown})
            if cut:
                entry["nodes_truncated"] = True
            out.append(entry)
        return {"total_supported_nodes": len(nodes), "groups": out}

    @_operation()
    def list_definitions(self, max_items: int = 100) -> dict[str, Any]:
        """Materials, section properties, load cases, combinations and support groups."""
        max_items = max(1, int(max_items))
        base = self._base_system()
        report: dict[str, Any] = {"model_file": self._model_path}
        report.update(self._units_report(base))

        materials = self._materials()
        if materials is None:
            report["materials"] = {"available": False,
                                   "note": "This STAAD.Pro version does not expose material lists."}
        else:
            _, display = self._display_system(None, base)
            k_stress = unit_factor("force", base, display) / unit_factor("length", base, display) ** 2
            k_density = k_stress / unit_factor("length", base, display)
            converted = []
            for material in materials:
                item = dict(material)
                for key in ("E", "G"):
                    item[key] = float(f"{item[key] * k_stress:.6g}")
                item["density"] = float(f"{item['density'] * k_density:.6g}")
                for key in ("poisson", "alpha", "damping"):
                    item[key] = float(f"{item[key]:.6g}")
                converted.append(item)
            shown, cut = _capped(converted, max_items)
            report["materials"] = {
                "count": len(materials), "items": shown, "truncated": cut,
                "units": {"E_G": f"{display.force}/{display.length}^2",
                          "density": f"{display.force}/{display.length}^3",
                          "alpha": "per degree"},
            }

        sections = self._section_properties()
        shown, cut = _capped(sections, max_items)
        report["section_properties"] = {"count": len(sections), "items": shown, "truncated": cut}

        primary = self._primary_cases()
        shown_ids, cut = _capped(primary, max_items)
        report["primary_load_cases"] = {
            "count": len(primary), "truncated": cut,
            "items": [{"number": n, "title": self._case_title(n),
                       "load_type": self._load_type_of(n)} for n in shown_ids],
        }

        combos = self._combination_cases()
        shown_ids, cut = _capped(combos, max_items)
        combo_items = []
        for number in shown_ids:
            item: dict[str, Any] = {"number": number, "title": self._case_title(number)}
            terms = self._combination_terms(number)
            if terms is not None:
                item["terms"] = terms
            combo_items.append(item)
        report["load_combinations"] = {"count": len(combos), "truncated": cut, "items": combo_items}

        report["supports"] = self._support_groups(max_items)
        report["member_attributes"] = self._member_attributes(max_items)
        report["plates"] = self._plate_summary(max_items)
        report["groups"] = {kind: self._group_names(kind) for kind in GROUP_TYPES}
        return report

    def _member_attributes(self, limit: int) -> dict[str, Any]:
        """Members with end releases, a member type or a beta angle (non-default only)."""
        members = self._beam_ids()
        if len(members) > 2000:
            return {"scanned": False,
                    "note": f"{len(members)} members; scan skipped (more than 2000)."}
        items = []
        for member in members:
            entry: dict[str, Any] = {}
            for end, label in ((0, "release_start"), (1, "release_end")):
                flags = self._member_release(member, end)
                if flags and any(flags):
                    entry[label] = [d for d, f in zip(DOFS, flags) if f]
            kind = self._member_spec_code(member)
            if kind and kind != "none":
                entry["member_type"] = kind
            beta = self._try("Property", "GetBetaAngle", int(member))
            if isinstance(beta, (int, float)) and not isinstance(beta, bool) and abs(beta) > 1e-9:
                entry["beta_angle"] = float(f"{beta:.6g}")
            if entry:
                items.append({"member": member, **entry})
        shown, cut = _capped(items, limit)
        return {"scanned": True, "count": len(items), "items": shown, "truncated": cut}

    # ------------------------------------------------------------ beam creation
    def _find_node(self, xyz: tuple[float, float, float], tol: float) -> tuple[int | None, bool]:
        """Find an existing node at ``xyz`` (base units). Returns (node, search_was_complete)."""
        def close(node: int) -> bool:
            try:
                return math.dist(self._node_xyz(node), xyz) <= tol
            except STAADNotRunningError:
                raise
            except STAADError:
                return False

        hit = self._try("Geometry", "GetNodeNumber", float(xyz[0]), float(xyz[1]), float(xyz[2]))
        if isinstance(hit, (int, float)) and not isinstance(hit, bool) and int(hit) > 0 \
                and close(int(hit)):
            return int(hit), True
        nodes = self._node_ids()
        if len(nodes) > self.scan_limit:
            return None, False
        for node in nodes:
            if close(node):
                return node, True
        return None, True

    def _add_node(self, xyz: tuple[float, float, float], tol: float) -> int:
        node = self._require_id("Geometry.AddNode",
                                self._call("Geometry", "AddNode", float(xyz[0]), float(xyz[1]),
                                           float(xyz[2])))
        actual = self._node_xyz(node)
        if math.dist(actual, xyz) > tol:
            raise STAADCallError(
                f"Node {node} was created but STAAD.Pro reports it at {actual}, not at {xyz} "
                "(base units).",
                hint="Do not rely on this node; inspect the model in STAAD.Pro before continuing.",
                details={"node": node, "requested_base": list(xyz), "reported_base": list(actual)},
            )
        return node

    def _member_between(self, n1: int, n2: int) -> int | None:
        beams = self._beam_ids()
        if len(beams) > self.scan_limit:
            return None
        wanted = {n1, n2}
        for beam in beams:
            if set(self._member_incidence(beam)) == wanted:
                return beam
        return None

    def _resolve_section(self, section_name: str, section_table: str | None,
                         to_base_length: float) -> tuple[int, dict[str, Any]]:
        """Return (property reference number, info) for a section name.

        Order: (1) a section already defined in the model, (2) a prismatic
        shorthand ``RECT <yd>x<zd>`` / ``CIRC <d>`` in the caller's length
        unit, (3) a steel table section, table given as ``section_table`` or
        as a ``Table:Name`` prefix.
        """
        text = str(section_name or "").strip()
        if not text:
            raise ValidationError("section_name is required.")
        table = section_table
        if ":" in text and not table:
            prefix, _, rest = text.partition(":")
            if _clean_name(prefix).lower() in SECTION_TABLES:
                table, text = prefix, rest.strip()

        explicit_table = bool(table)             # named by the caller, not the default
        table = table or os.environ.get("STAAD_MCP_DEFAULT_SECTION_TABLE")
        table_code: int | None = None
        if table:
            table_code = SECTION_TABLES.get(_clean_name(table).lower())
            if table_code is None:
                raise ValidationError(
                    f"Unknown section table '{table}'.",
                    details={"supported_tables": list(SECTION_TABLES)})

        # Reuse a property already in the model: same name and, when the caller
        # named a table, the same table.
        existing = self._section_properties()
        wanted = _clean_name(text)
        for entry in existing:
            if _clean_name(entry["name"]) != wanted:
                continue
            entry_table = entry.get("table_code") or None
            if not explicit_table or entry_table in (None, table_code):
                return entry["ref"], {"source": "existing_model_property", "name": entry["name"]}

        rect = re.fullmatch(r"(?:RECT\w*|PRIS\w*)\s*([\d.]+)\s*[xX*]\s*([\d.]+)", text, re.IGNORECASE)
        circ = re.fullmatch(r"CIRC\w*\s*([\d.]+)", text, re.IGNORECASE)
        if rect:
            yd, zd = float(rect.group(1)) * to_base_length, float(rect.group(2)) * to_base_length
            if yd <= 0 or zd <= 0:
                raise ValidationError("Rectangular section dimensions must be positive.")
            ref = self._require_id("Property.CreatePrismaticRectangleProperty",
                                   self._call("Property", "CreatePrismaticRectangleProperty", yd, zd))
            return ref, {"source": "created_prismatic_rectangle", "YD_base": yd, "ZD_base": zd}
        if circ:
            dia = float(circ.group(1)) * to_base_length
            if dia <= 0:
                raise ValidationError("Circular section diameter must be positive.")
            ref = self._require_id("Property.CreatePrismaticCircleProperty",
                                   self._call("Property", "CreatePrismaticCircleProperty", dia))
            return ref, {"source": "created_prismatic_circle", "diameter_base": dia}

        if table_code is not None:
            # TypeSpec 0 = ST (single section from the standard table).
            rc = self._call("Property", "CreateBeamPropertyFromTable", table_code, text, 0, 0.0, 0.0)
            if isinstance(rc, bool) or not isinstance(rc, (int, float)) or int(rc) <= 0:
                raise ValidationError(
                    f"Section '{text}' was not found in the {table} steel table "
                    f"(OpenSTAAD returned {rc!r}).",
                    hint="Check the exact STAAD designation (for example 'IPE300', 'W12X26', "
                         "'UB305X165X40') and the table name.")
            return int(rc), {"source": "created_from_table", "table": table.lower(), "name": text}

        names, cut = _capped([e["name"] for e in existing if e["name"]], 40)
        raise ValidationError(
            f"Section '{text}' is not defined in the model and no steel table was given.",
            hint="Use the name of an existing section, pass section_table (for example "
                 "'European', 'American', 'British', 'Indian'), prefix the name as "
                 "'European:IPE300', or use a prismatic shorthand 'RECT 0.5x0.3' / 'CIRC 0.4' "
                 "in the units of the call.",
            details={"sections_in_model": names, "sections_truncated": cut,
                     "supported_tables": list(SECTION_TABLES)},
        )

    @_operation(silent=True)
    def create_beam_element(self, start_xyz: Sequence[float], end_xyz: Sequence[float],
                            section_name: str, material_name: str | None = None,
                            units: str = "kN_m", section_table: str | None = None,
                            confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a beam between two points, reusing coincident nodes, and assign its section."""
        preset_name, preset = resolve_preset(units)
        points = []
        for label, raw in (("start_xyz", start_xyz), ("end_xyz", end_xyz)):
            if raw is None or len(raw) != 3:
                raise ValidationError(f"{label} must contain exactly three numbers [x, y, z].")
            try:
                point = tuple(float(v) for v in raw)
            except (TypeError, ValueError):
                raise ValidationError(f"{label} must contain numbers only.") from None
            if not all(math.isfinite(v) for v in point):
                raise ValidationError(f"{label} contains a non-finite value.")
            points.append(point)

        had_results = self._guard_results("create_beam_element", confirm_invalidate_results)
        warnings: list[str] = []

        with self._base_units_pinned() as pin:
            base: UnitSystem = pin["base"]
            k_len = unit_factor("length", preset, base)
            start = tuple(v * k_len for v in points[0])
            end = tuple(v * k_len for v in points[1])
            tol = 0.001 / base.metres_per_length  # 1 mm, expressed in base length units
            length = math.dist(start, end)
            if length <= tol:
                raise ValidationError("start_xyz and end_xyz coincide; a beam needs a non-zero length.")

            # Validate everything that can fail before touching the geometry.
            if material_name:
                materials = self._materials()
                if materials is not None and _clean_name(material_name) not in {
                        _clean_name(m["name"]) for m in materials}:
                    raise ValidationError(
                        f"Material '{material_name}' is not defined in the model.",
                        hint="Use one of the listed materials or define it in STAAD.Pro first.",
                        details={"materials_in_model": [m["name"] for m in materials][:40]})
                if materials is not None:
                    material_name = next(m["name"] for m in materials
                                         if _clean_name(m["name"]) == _clean_name(material_name))
            prop_ref, section_info = self._resolve_section(section_name, section_table, k_len)

            node_a, complete_a = self._find_node(start, tol)
            node_b, complete_b = self._find_node(end, tol)
            if not (complete_a and complete_b):
                warnings.append(
                    f"The model has more than {self.scan_limit} nodes, so the search for existing "
                    "coincident nodes was limited; a duplicate node may have been created.")
            if node_a is not None and node_b is not None:
                duplicate = self._member_between(node_a, node_b)
                if duplicate is not None:
                    raise ValidationError(
                        f"Member {duplicate} already connects nodes {node_a} and {node_b}.",
                        details={"existing_member": duplicate, "nodes": [node_a, node_b]})
            created_a = node_a is None
            created_b = node_b is None
            if created_a:
                node_a = self._add_node(start, tol)
            if created_b:
                node_b = self._add_node(end, tol)

            beam = self._require_id("Geometry.AddBeam",
                                    self._call("Geometry", "AddBeam", int(node_a), int(node_b)))
            incidence = self._member_incidence(beam)
            if set(incidence) != {node_a, node_b}:
                raise STAADCallError(
                    f"Member {beam} was created but STAAD.Pro reports incidence {incidence} instead "
                    f"of ({node_a}, {node_b}).",
                    details={"member": beam, "reported_incidence": list(incidence)})

            result: dict[str, Any] = {
                "member_id": beam,
                "start_node": {"id": node_a, "created": created_a},
                "end_node": {"id": node_b, "created": created_b},
                "length": round(length / k_len, 6),
                "units": {"preset": preset_name, **preset.labels()},
                "section": {"requested": section_name, "property_ref": prop_ref, **section_info},
            }

            # --- section property: return code, then read-back ----------------
            ids = self._m.long_array_ref([beam])
            rc = self._call("Property", "AssignBeamProperty", ids.ref, int(prop_ref))
            assigned_ref = self._try("Property", "GetBeamSectionPropertyRefNo", int(beam))
            if isinstance(assigned_ref, (int, float)) and not isinstance(assigned_ref, bool):
                if int(assigned_ref) != int(prop_ref):
                    raise STAADCallError(
                        f"Member {beam} was created but section property {prop_ref} was not "
                        f"assigned (STAAD.Pro reports property {int(assigned_ref)}; return value "
                        f"{rc!r}).",
                        hint="The member exists without the requested section; assign it in "
                             "STAAD.Pro or delete the member.",
                        details={"member": beam, "nodes": [node_a, node_b]})
                result["section"]["verified"] = True
            else:
                if self._rc_state(rc) == "failed":
                    raise STAADCallError(
                        f"Property.AssignBeamProperty failed for member {beam} (return value {rc!r}).",
                        details={"member": beam, "nodes": [node_a, node_b]})
                result["section"]["verified"] = False
                warnings.append("The section assignment could not be read back in this "
                                "STAAD.Pro version; check member properties in STAAD.Pro.")

            # --- material -------------------------------------------------------
            if material_name:
                ids = self._m.long_array_ref([beam])
                rc = self._call("Property", "AssignMaterialToMember", str(material_name), ids.ref)
                assigned = self._try("Property", "GetBeamMaterialName", int(beam))
                if isinstance(assigned, str) and assigned.strip():
                    if _clean_name(assigned) != _clean_name(material_name):
                        raise STAADCallError(
                            f"Member {beam} was created but material '{material_name}' was not "
                            f"assigned (STAAD.Pro reports '{assigned}'; return value {rc!r}).",
                            details={"member": beam, "nodes": [node_a, node_b]})
                    result["material"] = {"name": assigned.strip(), "verified": True}
                else:
                    if self._rc_state(rc) == "failed":
                        raise STAADCallError(
                            f"Property.AssignMaterialToMember failed for member {beam} "
                            f"(return value {rc!r}).",
                            details={"member": beam, "nodes": [node_a, node_b]})
                    result["material"] = {"name": material_name, "verified": False}
            else:
                result["material"] = None
                if section_info["source"].startswith("created_prismatic"):
                    warnings.append("No material was assigned; a prismatic section needs a material "
                                    "(or explicit constants) before analysis.")

            self._try("Root", "UpdateStructure")

        warnings.extend(pin["warnings"])         # includes any unit-restore warning
        still = self._results_available()
        result.update({
            "results_were_available": had_results,
            "results_invalidated": bool(had_results and not still),
            "model_saved": False,
            "warnings": warnings,
        })
        return result

    # -------------------------------------------------------------------- loads
    def _match_case(self, text: str, known: list[int]) -> int | None:
        """Find a load case by number or title; None if absent, error if ambiguous."""
        text = str(text).strip()
        if re.fullmatch(r"\d+", text) and int(text) in known:
            return int(text)
        matches = [n for n in known if self._case_title(n).lower() == text.lower()]
        if not matches and not re.fullmatch(r"\d+", text):
            matches = [n for n in known if text.lower() in self._case_title(n).lower()]
        if len(matches) > 1:
            raise ValidationError(
                f"Load case '{text}' is ambiguous.",
                hint="Use the load case number instead of the title.",
                details={"matches": [{"number": n, "title": self._case_title(n)}
                                     for n in matches[:20]]})
        return matches[0] if matches else None

    def _resolve_cases(self, requested: Sequence[Any] | None, *, primary_only: bool = False
                       ) -> list[int]:
        """Map load case numbers/titles to case numbers (all cases when None)."""
        primary = self._primary_cases()
        known = primary if primary_only else primary + self._combination_cases()
        if not requested:
            return known
        resolved: list[int] = []
        for item in requested:
            number = self._match_case(str(item), known)
            if number is None:
                shown, cut = _capped(known, 60)
                raise ValidationError(
                    f"Load case '{item}' was not found"
                    f"{' among the primary load cases' if primary_only else ''}.",
                    hint="Use a load case number or its exact title; list_definitions shows them.",
                    details={"available": [{"number": n, "title": self._case_title(n)}
                                           for n in shown], "truncated": cut})
            if number not in resolved:
                resolved.append(number)
        return resolved

    def _load_count(self, method: str, entity: int) -> int | None:
        value = self._try("Load", method, int(entity))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
        return None

    def _add_load(self, method: str, ids: list[int], *args: Any) -> list[Any]:
        """Add a load to ``ids``: one array call, falling back to one call per entity."""
        try:
            return [self._call("Load", method, self._m.long_array(ids), *args)]
        except (STAADNotRunningError, UnsupportedError, STAADBusyError):
            raise                                # busy: the array call may have been started
        except STAADCallError:
            if len(ids) == 1:
                return [self._call("Load", method, int(ids[0]), *args)]
            return [self._call("Load", method, int(entity), *args) for entity in ids]

    @staticmethod
    def _load_plan(target: str, kind: str, vals: list[float], direction_key: str,
                   direction: str) -> dict[str, Any]:
        """Check the shape of a nodal or member load; no OpenSTAAD call is made.

        Returns the OpenSTAAD method and its load counter, the arguments as (quantity, value)
        pairs in the units of the call ('code' values go through as they are), what the answer
        reports, and ``full_length``: the member's own length completes the arguments."""
        def plan(method: str, counter: str, args: list[tuple[str, float]],
                 described: dict[str, Any], full_length: bool = False) -> dict[str, Any]:
            return {"method": method, "counter": counter, "args": args, "described": described,
                    "full_length": full_length}

        if target == "node":
            if kind != "concentrated":
                raise ValidationError("Nodes accept load_type 'concentrated' only.")
            if len(vals) == 6:
                vector = list(vals)
            elif len(vals) == 1:
                index = _NODE_COMPONENTS.get(direction_key)
                if index is None:
                    raise ValidationError(
                        f"Unknown nodal direction '{direction}'.",
                        hint="Use GX/GY/GZ (forces) or MX/MY/MZ (moments), or pass six values "
                             "[FX, FY, FZ, MX, MY, MZ].")
                vector = [0.0] * 6
                vector[index] = vals[0]
            else:
                raise ValidationError(
                    "Nodal loads take one value (applied along 'direction') or six values "
                    "[FX, FY, FZ, MX, MY, MZ].")
            return plan("AddNodalLoad", "GetNodalLoadCount",
                        [("force", v) for v in vector[:3]] + [("moment", v) for v in vector[3:]],
                        dict(zip(DOFS, vector)))

        if direction_key not in MEMBER_DIRECTIONS:
            raise ValidationError(
                f"Unknown member load direction '{direction}'.",
                hint="Use X, Y, Z (local), GX, GY, GZ (global) or PX, PY, PZ (projected).")
        code = MEMBER_DIRECTIONS[direction_key]
        if kind in ("concentrated_moment", "uniform_moment") and code > 6:
            raise ValidationError("Moments cannot use projected directions (PX/PY/PZ).")
        if kind == "concentrated":
            if len(vals) not in (2, 3):
                raise ValidationError(
                    "A member point load takes [P, d1] or [P, d1, d2]: magnitude, distance "
                    "from the member start, and optional perpendicular offset.")
            p, d1, d2 = vals[0], vals[1], (vals[2] if len(vals) == 3 else 0.0)
            return plan("AddMemberConcForce", "GetConcForceCount",
                        [("code", code), ("force", p), ("length", d1), ("length", d2)],
                        {"P": p, "d1": d1, "d2": d2})
        if kind == "concentrated_moment":
            if len(vals) not in (2, 3):
                raise ValidationError("A member point moment takes [M, d1] or [M, d1, d2].")
            mom, d1, d2 = vals[0], vals[1], (vals[2] if len(vals) == 3 else 0.0)
            return plan("AddMemberConcMoment", "GetConcMomentCount",
                        [("code", code), ("moment", mom), ("length", d1), ("length", d2)],
                        {"M": mom, "d1": d1, "d2": d2})
        if kind in ("uniform", "uniform_moment"):
            if len(vals) not in (1, 3, 4):
                raise ValidationError(
                    "A uniform load takes [w] (full length), [w, d1, d2] or "
                    "[w, d1, d2, d3]: intensity, start and end distances from the member "
                    "start, and optional perpendicular offset.")
            w = vals[0]
            d1 = vals[1] if len(vals) >= 3 else 0.0
            d2 = vals[2] if len(vals) >= 3 else 0.0
            d3 = vals[3] if len(vals) == 4 else 0.0
            described = {"w": w, "d1": d1, "d2": d2, "d3": d3,
                         "extent": "full length" if len(vals) == 1 else "partial"}
            distances = [("length", d1), ("length", d2), ("length", d3)]
            if kind == "uniform":
                return plan("AddMemberUniformForce", "GetUDLLoadCount",
                            [("code", code), ("force_per_length", w), *distances], described)
            # moment per unit length has the dimension of force
            return plan("AddMemberUniformMoment", "GetUNIMomentCount",
                        [("code", code), ("force", w), *distances], described)
        # trapezoidal
        if len(vals) not in (2, 4):
            raise ValidationError(
                "A distributed (trapezoidal) load takes [w1, w2] (full length) or "
                "[w1, w2, d1, d2]: start/end intensity and start/end distances.")
        w1, w2 = vals[0], vals[1]
        intensities = [("code", code), ("force_per_length", w1), ("force_per_length", w2)]
        if len(vals) == 4:
            return plan("AddMemberTrapezoidal", "GetTrapLoadCount",
                        [*intensities, ("length", vals[2]), ("length", vals[3])],
                        {"w1": w1, "w2": w2, "d1": vals[2], "d2": vals[3]})
        return plan("AddMemberTrapezoidal", "GetTrapLoadCount", [*intensities, ("length", 0.0)],
                    {"w1": w1, "w2": w2, "extent": "full length"}, full_length=True)

    @_operation(silent=True)
    def assign_load(self, target_type: str, object_ids: Sequence[Any], load_case: str,
                    values: Sequence[float], direction: str = "GY",
                    load_type: str = "concentrated", units: str = "kN_m",
                    create_load_case_if_missing: bool = False,
                    confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Assign nodal loads or member point/uniform/trapezoidal loads to a primary case."""
        preset_name, preset = resolve_preset(units)
        target = str(target_type).strip().lower()
        if target not in ("node", "member"):
            raise ValidationError("target_type must be 'node' or 'member'.")
        ids = parse_id_list(list(object_ids), f"{target} id")
        if not ids:
            raise ValidationError("object_ids is empty.")
        try:
            vals = [float(v) for v in values]
        except (TypeError, ValueError):
            raise ValidationError("values must contain numbers only.") from None
        if not vals or not all(math.isfinite(v) for v in vals):
            raise ValidationError("values must contain at least one finite number.")
        direction_key = str(direction).strip().upper()
        kind = {
            "concentrated": "concentrated", "point": "concentrated", "conc": "concentrated",
            "concentrated_force": "concentrated", "nodal": "concentrated",
            "concentrated_moment": "concentrated_moment", "moment": "concentrated_moment",
            "uniform": "uniform", "udl": "uniform", "uniform_force": "uniform",
            "uniform_moment": "uniform_moment",
            "distributed": "trapezoidal", "trapezoidal": "trapezoidal", "trap": "trapezoidal",
            "linear": "trapezoidal", "varying": "trapezoidal",
        }.get(re.sub(r"[\s\-]+", "_", str(load_type).strip().lower()))
        if kind is None:
            raise ValidationError(
                f"Unknown load_type '{load_type}'.",
                hint="Use 'concentrated', 'concentrated_moment', 'uniform', 'uniform_moment' "
                     "or 'distributed' (trapezoidal).")

        # Every check that needs no write comes first: a call that is refused must leave no new
        # load case behind, and a dry run must reach its first change only after all of them.
        plan = self._load_plan(target, kind, vals, direction_key, direction)
        method, counter, described = plan["method"], plan["counter"], plan["described"]

        known = set(self._node_ids() if target == "node" else self._beam_ids())
        missing = [i for i in ids if i not in known]
        if missing:
            raise ValidationError(
                f"These {target} numbers do not exist in the model: {missing[:30]}",
                details={"missing": missing[:200]})

        # Loads can only be added to primary load cases.
        primary = self._primary_cases()
        matched = self._match_case(str(load_case), primary)
        create_case = matched is None and create_load_case_if_missing \
            and not re.fullmatch(r"\d+", str(load_case).strip())
        if create_case:
            new_title = _one_line(load_case, "load_case")
        elif matched is None:
            matched = self._resolve_cases([load_case], primary_only=True)[0]   # raises with the list

        had_results = self._guard_results("assign_point_or_member_load", confirm_invalidate_results)

        created_case = False
        if create_case:
            case = self._require_id("Load.CreateNewPrimaryLoad",
                                    self._call("Load", "CreateNewPrimaryLoad", new_title))
            self._title_cache.pop(case, None)
            created_case = True
        else:
            case = matched

        warnings: list[str] = []
        with self._base_units_pinned() as pin:
            base: UnitSystem = pin["base"]
            factors = {kind_: unit_factor(kind_, preset, base)
                       for kind_ in ("force", "length", "moment", "force_per_length")}

            def to_base(args: Sequence[tuple[str, float]]) -> tuple[Any, ...]:
                return tuple(int(v) if q == "code" else v * factors[q] for q, v in args)

            self._require_ok("Load.SetLoadActive", self._call("Load", "SetLoadActive", int(case)))
            if plan["full_length"]:
                # The end distance is each member's own length (base units while pinned).
                call_sets = [([member], to_base(plan["args"])
                              + (float(self._call("Geometry", "GetBeamLength", int(member))),))
                             for member in ids]
            else:
                call_sets = [(ids, to_base(plan["args"]))]

            before = {i: self._load_count(counter, i) for i in ids}
            return_values: list[Any] = []
            for id_set, args in call_sets:
                return_values.extend(self._add_load(method, list(id_set), *args))
            states = [self._require_ok(f"Load.{method}", rc) for rc in return_values]
            after = {i: self._load_count(counter, i) for i in ids}

            countable = [i for i in ids if before[i] is not None and after[i] is not None]
            not_increased = [i for i in countable if after[i] <= before[i]]
            if countable and not_increased and "ambiguous" in states:
                raise STAADCallError(
                    f"Load.{method} returned {return_values!r} and no new load was found on "
                    f"{target}(s) {not_increased[:30]}.",
                    hint="Check that the load case is a primary case and the model is not "
                         "read-only, then retry.",
                    details={"not_loaded": not_increased[:200], "load_case": case})
            if not countable:
                verification = "no error return code (this STAAD.Pro version has no load-count query)"
            elif not_increased:
                verification = "no error return code, but the load count did not increase on some entities"
                warnings.append(f"Load count did not increase on {target}(s) {not_increased[:30]}; "
                                "verify in STAAD.Pro.")
            else:
                verification = "no error return code; load count increased on every entity"

            # Read the newest load on the first entity back, in the units of the call.
            stored = self._stored_load(method, ids[0], base, preset)
            if stored is not None:
                if method == "AddNodalLoad":
                    expected = list(described.items())
                else:
                    expected = [(k, v) for k, v in described.items()
                                if k in ("P", "M", "w", "w1", "w2") and isinstance(v, (int, float))]
                off = [k for k, v in expected
                       if k in stored and abs(stored[k] - v) > 5e-3 * max(1.0, abs(v))]
                stored["matches_request"] = not off
                if off:
                    warnings.append(f"STAAD.Pro stored {', '.join(off)} differently from the "
                                    f"request on {target} {ids[0]}: {stored}")

            self._try("Root", "UpdateStructure")

        warnings.extend(pin["warnings"])         # includes any unit-restore warning
        still = self._results_available()
        return {
            "load_case": {"number": case, "title": self._case_title(case), "created": created_case},
            "target_type": target,
            "object_ids": ids,
            "object_count": len(ids),
            "load_type": kind,
            "direction": direction_key if target == "member" or len(vals) == 1 else "vector",
            "applied": described,
            "units": {"preset": preset_name, **preset.labels()},
            "openstaad_function": f"Load.{method}",
            "return_values": [repr(rc) for rc in return_values[:20]],
            "verification": verification,
            "stored_on_first_entity": stored,
            "results_were_available": had_results,
            "results_invalidated": bool(had_results and not still),
            "model_saved": False,
            "warnings": warnings,
        }

    #: Load getters per add-method: (getter, columns); column kinds drive unit conversion.
    _LOAD_GETTERS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
        "AddNodalLoad": ("GetNodalLoads", (("FX", "force"), ("FY", "force"), ("FZ", "force"),
                                           ("MX", "moment"), ("MY", "moment"), ("MZ", "moment"))),
        "AddMemberUniformForce": ("GetUDLLoads", (("direction", "code"), ("w", "force_per_length"),
                                                  ("d1", "length"), ("d2", "length"),
                                                  ("d3", "length"))),
        "AddMemberUniformMoment": ("GetUNIMoments", (("direction", "code"), ("w", "force"),
                                                     ("d1", "length"), ("d2", "length"),
                                                     ("d3", "length"))),
        "AddMemberConcForce": ("GetConcForces", (("direction", "code"), ("P", "force"),
                                                 ("d1", "length"), ("d2", "length"))),
        "AddMemberConcMoment": ("GetConcMoments", (("direction", "code"), ("M", "moment"),
                                                   ("d1", "length"), ("d2", "length"))),
        "AddMemberTrapezoidal": ("GetTrapLoads", (("direction", "code"), ("w1", "force_per_length"),
                                                  ("w2", "force_per_length"), ("d1", "length"),
                                                  ("d2", "length"))),
    }
    _COUNTERS = {"AddNodalLoad": "GetNodalLoadCount", "AddMemberUniformForce": "GetUDLLoadCount",
                 "AddMemberUniformMoment": "GetUNIMomentCount",
                 "AddMemberConcForce": "GetConcForceCount", "AddMemberConcMoment": "GetConcMomentCount",
                 "AddMemberTrapezoidal": "GetTrapLoadCount"}

    def _stored_load(self, method: str, entity: int, base: UnitSystem,
                     display: UnitSystem) -> dict[str, Any] | None:
        """Newest load of this kind on ``entity`` in the active case, in display units."""
        getter, columns = self._LOAD_GETTERS[method]
        count = self._load_count(self._COUNTERS[method], entity)
        if not count:
            return None
        outs = [self._m.out_long_array(count) if kind == "code" else self._m.out_double_array(count)
                for _, kind in columns]
        if self._try("Load", getter, int(entity), *[o.ref for o in outs],
                     default=_MISSING) is _MISSING:
            return None
        record: dict[str, Any] = {}
        for (name, kind), out in zip(columns, outs):
            values = out.value
            if not values:
                return None
            value = values[-1]
            if kind == "code":
                record[name] = next((k for k, v in MEMBER_DIRECTIONS.items() if v == int(value)),
                                    int(value))
            else:
                record[name] = float(f"{value * unit_factor(kind, base, display):.6g}")
        return record

    # ----------------------------------------------------------------- analysis
    @_operation()
    def run_analysis(self, save_before_run: bool = True, confirm_overwrite_results: bool = False,
                     wait_for_completion: bool = True,
                     add_perform_analysis_if_missing: bool = False) -> dict[str, Any]:
        """Save (optionally), run the STAAD.Pro analysis and report its outcome."""
        self._refuse_while_analyzing("run_analysis")
        had_results = self._results_available()
        if had_results and not confirm_overwrite_results:
            raise ConfirmationRequiredError(
                "The model already has analysis results; running the analysis replaces them.",
                hint="Repeat the call with confirm_overwrite_results=true to re-run (the run_analysis action does this itself).",
                details={"results_available": True, "model_file": self._model_path})

        notes: list[str] = []
        saved: dict[str, Any] | None = None
        if save_before_run:
            saved = self._save_active()

        has_command = std_has_analysis_command(self._model_path)
        command_added = False
        if has_command is False:
            if add_perform_analysis_if_missing:
                self._call("Command", "PerformAnalysis", 0)   # 0 = no print option
                command_added = True
                saved = self._save_active()      # the engine reads the file on disk
                notes.append("A PERFORM ANALYSIS command was added and the model was saved.")
            else:
                notes.append(
                    "No PERFORM ANALYSIS command was found in the saved .std file, so STAAD.Pro "
                    "will produce no results. Add one in STAAD.Pro, or repeat the call with "
                    "add_perform_analysis_if_missing=true.")
        elif has_command is None:
            notes.append("The .std file could not be read to check for an analysis command.")
        if not save_before_run:
            notes.append("save_before_run=false: the analysis engine uses the file on disk, so "
                         "unsaved changes are not analysed.")

        started = time.perf_counter()
        started_wall = time.time()
        return_value: Any = None
        mode = "AnalyzeEx"
        hidden = 1 if os.environ.get("STAAD_MCP_HIDE_ANALYSIS_WINDOW", "0") == "1" else 0
        timed_out = False
        self._set_silent(True)
        try:
            # AnalyzeEx(silentMode, hiddenMode, waitTillComplete). STAAD.Pro's own wait
            # (waitTillComplete=1) was seen not to return after a finished run in STAAD.Pro
            # 2025, so the analysis is started without it and completion is polled here.
            try:
                return_value = self._call("Root", "AnalyzeEx", 1, hidden, 0)
            except UnsupportedError:
                mode = "Analyze"
                return_value = self._call("Root", "Analyze")
            if wait_for_completion:
                timed_out = not self._wait_for_analysis(started_wall)
        finally:
            self._set_silent(False)
        elapsed = time.perf_counter() - started
        if timed_out:
            notes.append("The analysis did not finish within STAAD_MCP_ANALYSIS_TIMEOUT; it may "
                         "still be running. Poll get_model_status.")

        status = self._analysis_status(max_messages=15) if wait_for_completion else \
            self._analysis_status()
        results_now = self._results_available()
        code = status["code"] if status else None
        if not wait_for_completion:
            outcome = "started"
        elif code in (2, 3) or (code is None and results_now):
            outcome = "completed"
        elif code == 1:
            outcome = "still_running"
        else:
            outcome = "failed"
        if outcome == "failed" and code == 5 and has_command is False and not command_added:
            notes.append("STAAD.Pro reports that no analysis was performed - consistent with the "
                         "missing PERFORM ANALYSIS command.")

        return {
            "outcome": outcome,
            "openstaad_function": mode,
            "return_value": repr(return_value),
            "runtime_seconds": round(elapsed, 2),
            "analysis_status": status,
            "results_available": results_now,
            "previous_results_replaced": bool(had_results and outcome == "completed"),
            "saved_before_run": saved,
            "perform_analysis_command_present": bool(has_command) or command_added,
            "model_file": self._model_path,
            "notes": notes,
        }

    # =========================================================================
    # Phase 1: build a stable frame from scratch
    # =========================================================================
    def _node_set(self, node_ids: Sequence[Any]) -> list[int]:
        ids = parse_id_list(list(node_ids), "node id")
        if not ids:
            raise ValidationError("node_ids is empty.")
        known = set(self._node_ids())
        missing = [i for i in ids if i not in known]
        if missing:
            raise ValidationError(f"These node numbers do not exist in the model: {missing[:30]}",
                                  details={"missing": missing[:200]})
        return ids

    def _member_set(self, member_ids: Sequence[Any]) -> list[int]:
        ids = parse_id_list(list(member_ids), "member id")
        if not ids:
            raise ValidationError("member_ids is empty.")
        known = set(self._beam_ids())
        missing = [i for i in ids if i not in known]
        if missing:
            raise ValidationError(f"These member numbers do not exist in the model: {missing[:30]}",
                                  details={"missing": missing[:200]})
        return ids

    def _finish_write(self, had_results: bool, warnings: list[str]) -> dict[str, Any]:
        """Common tail of every model-changing operation.

        No Root.UpdateStructure here: on STAAD.Pro 2025 it starts a reload of the model, and a
        COM call that lands inside that reload took STAAD.Pro down in live tests."""
        still = self._results_available()
        return {"results_were_available": had_results,
                "results_invalidated": bool(had_results and not still),
                "model_saved": False, "warnings": warnings}

    # ---------------------------------------------------------------- new model
    @_operation(attach=False)
    def new_model(self, file_path: str, units: str = "kN_m", job_info: dict[str, str] | None = None,
                  if_model_open: str = "refuse", launch_if_not_running: bool = True
                  ) -> dict[str, Any]:
        """Create a blank .std model with the given input units, and optional job info."""
        preset_name, preset = resolve_preset(units)
        if not file_path:
            raise ValidationError("file_path is required.")
        path = _local_path(file_path)
        if not path.lower().endswith(".std"):
            raise ValidationError(f"'{path}' must end in .std.")
        if os.path.exists(path):
            raise ValidationError(f"'{path}' already exists; it was not overwritten.",
                                  hint="Choose a new file name, or open the existing model.")
        if not os.path.isdir(os.path.dirname(path)):
            raise ValidationError(f"Folder does not exist: {os.path.dirname(path)}")
        fields = ("job_name", "client", "engineer", "engineer_date", "job_number", "revision",
                  "part", "reference", "checker", "checker_date", "approver", "approval_date",
                  "comments")
        unknown = sorted(set(job_info or {}) - set(fields))
        if unknown:
            raise ValidationError(f"Unknown job_info field(s): {unknown}",
                                  details={"fields": list(fields)})
        job_info = {key: _one_line(value, f"job_info.{key}") for key, value in (job_info or {}).items()}

        launched: str | None = None
        try:
            current = self._attach(require_model=False)
        except STAADNotRunningError:
            if not launch_if_not_running:
                raise
            launched = self._launch()
            current = ""
        if current:
            self._leave_current_model(current, path, if_model_open)

        timeout = _env_float("STAAD_MCP_OPEN_TIMEOUT", 180.0, minimum=1.0)
        if launched:
            timeout += _env_float("STAAD_MCP_LAUNCH_TIMEOUT", 120.0, minimum=1.0)
        deadline = time.monotonic() + timeout
        # After a fresh launch, wait for the start-up notice to be dismissed before asking;
        # a request sent while it shows is dropped. Never resend once the file exists.
        next_request = time.monotonic() + (20.0 if launched else 0.0)
        requests, opened = 0, ""
        while time.monotonic() < deadline:
            if time.monotonic() >= next_request and requests < 3 and not os.path.exists(path):
                self._call("Root", "NewSTAADFile", path, int(preset.length_code),
                           int(preset.force_code))
                requests += 1
                next_request = time.monotonic() + 20.0
            time.sleep(0.5)
            try:
                opened = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                opened = ""
            if opened and _same_path(opened, path):
                break
        if not opened or not _same_path(opened, path):
            raise STAADCallError(
                f"STAAD.Pro did not create '{path}' within {timeout:.0f} s.",
                hint="Look for a dialog in STAAD.Pro, dismiss it and retry.",
                details={"active_model_reported": opened, "requests_sent": requests})
        self._model_path = opened
        self._groups.clear()
        self._title_cache.clear()

        warnings: list[str] = []
        self._set_silent(True)
        try:
            current_units = self._input_units()["system"]
            if current_units is None or not current_units.same_as(preset):
                self._set_input_units(preset)
            self._chosen_units[os.path.normcase(self._model_path)] = preset
            if job_info:
                values = [str((job_info or {}).get(f, "")) for f in fields]
                if self._try("Root", "SetFullJobInfo", *values, default=_MISSING) is _MISSING:
                    warnings.append("Job information could not be set in this STAAD.Pro version.")
            saved = self._save_active()
        finally:
            self._set_silent(False)
        report = self._status_dict()
        report.update({"action": "new_model", "created": True, "units_preset": preset_name,
                       "staad_launched": bool(launched), "saved": saved, "warnings": warnings})
        return report

    # ----------------------------------------------------------------- supports
    def _support_state(self, node: int) -> tuple[str, list[int] | None]:
        release = self._m.out_long_array(6)
        spring = self._m.out_double_array(6)
        kind = self._try("Support", "GetSupportInformation", int(node), release.ref, spring.ref,
                         default=_MISSING)
        flags: list[int] | None = [int(v) for v in release.value]
        if kind is _MISSING:
            kind = self._try("Support", "GetSupportType", int(node))
            flags = None
        try:
            return _SUPPORT_TYPES.get(int(kind), f"type_{kind}"), flags
        except (TypeError, ValueError):
            return "none", flags

    @_operation(silent=True)
    def assign_supports(self, node_ids: Sequence[Any], support_type: str,
                        released: Sequence[str] | None = None,
                        springs: dict[str, float] | None = None, units: str = "kN_m",
                        confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a support specification and assign it to nodes, then verify each node."""
        preset_name, preset = resolve_preset(units)
        kind = str(support_type).strip().lower().replace(" ", "_").replace("-", "_")
        if kind not in ("fixed", "pinned", "fixed_but"):
            raise ValidationError("support_type must be 'fixed', 'pinned' or 'fixed_but'.")
        released_dofs = parse_dofs(released, "released")
        spring_values: dict[str, float] = {}
        for dof, value in (springs or {}).items():
            key = parse_dofs([dof], "springs")[0]
            try:
                spring_values[key] = float(value)
            except (TypeError, ValueError):
                raise ValidationError(f"Spring constant for {key} must be a number.") from None
            if not math.isfinite(spring_values[key]) or spring_values[key] <= 0:
                raise ValidationError(f"Spring constant for {key} must be positive.")
        if kind != "fixed_but" and (released_dofs or spring_values):
            raise ValidationError("released and springs apply only to support_type='fixed_but'.")
        if kind == "fixed_but" and not (released_dofs or spring_values):
            raise ValidationError("fixed_but needs at least one released DOF or spring.")
        overlap = sorted(set(released_dofs) & set(spring_values))
        if overlap:
            raise ValidationError(f"{overlap} cannot be both fully released and a spring.")
        ids = self._node_set(node_ids)
        had_results = self._guard_results("assign_supports", confirm_invalidate_results)
        previous = {n: self._support_state(n)[0] for n in ids if n in set(self._support_nodes())}

        warnings: list[str] = []
        with self._base_units_pinned() as pin:
            base: UnitSystem = pin["base"]
            if kind == "fixed":
                ref = self._call("Support", "CreateSupportFixed")
            elif kind == "pinned":
                ref = self._call("Support", "CreateSupportPinned")
            else:
                k_tr = unit_factor("force_per_length", preset, base)
                k_rot = unit_factor("moment", preset, base)
                # Doubles, 1 = released (STAAD.Pro 2025, confirmed live: integer flags are
                # accepted but saved as a bare "FIXED BUT", which the file reader rejects).
                release_vec = [1.0 if d in released_dofs else 0.0 for d in DOFS]
                spring_vec = [spring_values.get(d, 0.0) * (k_tr if i < 3 else k_rot)
                              for i, d in enumerate(DOFS)]
                ref = self._call("Support", "CreateSupportFixedBut",
                                 self._m.double_array_ref(release_vec).ref,
                                 self._m.double_array_ref(spring_vec).ref)
            ref = self._require_id(f"Support.CreateSupport{kind.title().replace('_', '')}", ref)
            # AssignSupportToNode returns False in STAAD.Pro 2025 even when it works, so the
            # read-back below is the check, not the return value.
            for node in ids:
                self._call("Support", "AssignSupportToNode", int(node), int(ref))
            # For FIXED BUT, GetSupportInformation reports 1 = released, -1 = spring, 0 = fixed.
            expected_flags = [1 if d in released_dofs else -1 if d in spring_values else 0
                              for d in DOFS]
            # Read back: type on every node, and the released DOFs for fixed_but.
            nodes_out, wrong = [], []
            for node in ids:
                state, flags = self._support_state(node)
                entry: dict[str, Any] = {"node": node, "support": state}
                if node in previous:
                    entry["replaced"] = previous[node]
                if flags is not None and kind == "fixed_but":
                    entry["released"] = [d for d, f in zip(DOFS, flags) if f == 1]
                    if any(f == -1 for f in flags):
                        entry["springs"] = [d for d, f in zip(DOFS, flags) if f == -1]
                    if flags != expected_flags:
                        wrong.append(node)
                if kind == "fixed_but":
                    # The type code STAAD reports for FIXED BUT varies; the flags decide.
                    if flags is None and state != kind:
                        wrong.append(node)
                    entry["support"] = kind
                    entry["staad_type_code"] = state
                elif state != kind:
                    wrong.append(node)
                nodes_out.append(entry)
            if wrong:
                raise STAADCallError(
                    f"STAAD.Pro reports a different support on node(s) {sorted(set(wrong))[:20]} "
                    "than the one requested.",
                    details={"requested": kind, "expected_released": released_dofs,
                         "expected_springs": sorted(spring_values),
                             "reported": nodes_out[:20]})
        warnings.extend(pin["warnings"])
        shown, cut = _capped(nodes_out, 100)
        result = {"support_spec": int(ref), "support_type": kind, "nodes": shown,
                  "nodes_truncated": cut, "node_count": len(ids),
                  "released": released_dofs,
                  "springs": spring_values or None,
                  "units": {"preset": preset_name, **preset.labels(),
                            "translational_spring": f"{preset.force}/{preset.length}",
                            "rotational_spring": f"{preset.force}-{preset.length}/rad"}}
        result.update(self._finish_write(had_results, warnings))
        return result

    # ----------------------------------------------------------------- material
    @_operation(silent=True)
    def define_material(self, name: str, elasticity: float, poisson: float, density: float,
                        thermal_coefficient: float = 1.2e-5, damping: float = 0.05,
                        shear_modulus: float | None = None, units: str = "kN_m",
                        member_ids: Sequence[Any] | None = None,
                        confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create an isotropic material (and optionally assign it to members)."""
        preset_name, preset = resolve_preset(units)
        label = str(name or "").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_\-]{0,23}", label):
            raise ValidationError("Material name must start with a letter and use letters, digits, "
                                  "'_' or '-' (24 characters at most).")
        values = {"elasticity": elasticity, "poisson": poisson, "density": density,
                  "thermal_coefficient": thermal_coefficient, "damping": damping}
        for key, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValidationError(f"{key} must be a number.")
        if elasticity <= 0 or density < 0 or not 0 <= poisson < 0.5 or not 0 <= damping < 1:
            raise ValidationError("Check the values: E > 0, density >= 0, 0 <= poisson < 0.5, "
                                  "0 <= damping < 1.")
        g = shear_modulus if shear_modulus is not None else elasticity / (2 * (1 + poisson))
        existing = self._materials() or []
        if _clean_name(label) in {_clean_name(m["name"]) for m in existing}:
            raise ValidationError(f"Material '{label}' already exists in the model.",
                                  details={"materials_in_model": [m["name"] for m in existing]})
        members = self._member_set(member_ids) if member_ids else []
        had_results = self._guard_results("define_material", confirm_invalidate_results)

        warnings: list[str] = []
        with self._base_units_pinned() as pin:
            base: UnitSystem = pin["base"]
            k_stress = unit_factor("force", preset, base) / unit_factor("length", preset, base) ** 2
            k_density = k_stress / unit_factor("length", preset, base)
            rc = self._call("Property", "CreateIsotropicMaterialProperties", label,
                            elasticity * k_stress, float(poisson), g * k_stress,
                            density * k_density, float(thermal_coefficient), float(damping))
            self._require_ok("Property.CreateIsotropicMaterialProperties", rc)
            stored = next((m for m in self._materials() or []
                           if _clean_name(m["name"]) == _clean_name(label)), None)
            if stored is None:
                raise STAADCallError(f"Material '{label}' was not found after creating it "
                                     f"(return value {rc!r}).")
            if abs(stored["E"] - elasticity * k_stress) > 1e-3 * elasticity * k_stress:
                raise STAADCallError(
                    f"Material '{label}' was stored with E = {stored['E']} (base units) instead of "
                    f"{elasticity * k_stress}.")
            assigned: list[int] = []
            if members:
                self._call("Property", "AssignMaterialToMember", label,
                           self._m.long_array_ref(members).ref)
                for member in members:
                    got = self._try("Property", "GetBeamMaterialName", int(member))
                    if isinstance(got, str) and _clean_name(got) != _clean_name(label):
                        raise STAADCallError(f"Material was not assigned to member {member} "
                                             f"(STAAD.Pro reports '{got}').")
                    assigned.append(member)
        warnings.extend(pin["warnings"])
        back = 1 / k_stress
        result = {
            "material": label,
            "stored": {"E": float(f"{stored['E'] * back:.6g}"),
                       "G": float(f"{stored['G'] * back:.6g}"),
                       "poisson": float(f"{stored['poisson']:.6g}"),
                       "density": float(f"{stored['density'] / k_density:.6g}"),
                       "thermal_coefficient": stored["alpha"], "damping": stored["damping"]},
            "units": {"preset": preset_name, "E_G": f"{preset.force}/{preset.length}^2",
                      "density": f"{preset.force}/{preset.length}^3"},
            "assigned_to_members": assigned,
        }
        result.update(self._finish_write(had_results, warnings))
        return result

    # ------------------------------------------------------------ member specs
    def _member_release(self, member: int, end: int) -> list[int] | None:
        arrays = [self._m.out_long_array(6) for _ in range(4)]
        if self._try("Property", "GetMemberReleaseSpecEx", int(member), int(end),
                     *[a.ref for a in arrays], default=_MISSING) is _MISSING:
            return None
        return [int(v) for v in arrays[0].value]

    def _member_spec_code(self, member: int) -> str | None:
        out = self._m.out_long()
        if self._try("Property", "GetMemberSpecCode", int(member), out.ref,
                     default=_MISSING) is _MISSING:
            return None
        return _MEMBER_SPEC_CODES.get(out.value, f"code_{out.value}")

    @_operation(silent=True)
    def assign_member_specs(self, member_ids: Sequence[Any],
                            release_start: Sequence[str] | None = None,
                            release_end: Sequence[str] | None = None,
                            member_type: str | None = None, beta_angle: float | None = None,
                            confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """End releases, truss / tension-only / compression-only, and beta angle."""
        start_dofs = parse_dofs(release_start, "release_start")
        end_dofs = parse_dofs(release_end, "release_end")
        kind = None
        if member_type:
            kind = str(member_type).strip().lower().replace("-", "_").replace(" ", "_")
            if kind not in ("truss", "tension_only", "compression_only"):
                raise ValidationError("member_type must be 'truss', 'tension_only' or "
                                      "'compression_only'.")
        if beta_angle is not None and not (isinstance(beta_angle, (int, float))
                                           and not isinstance(beta_angle, bool)
                                           and math.isfinite(beta_angle)):
            raise ValidationError("beta_angle must be a number of degrees.")
        if not (start_dofs or end_dofs or kind or beta_angle is not None):
            raise ValidationError("Give at least one of release_start, release_end, member_type, "
                                  "beta_angle.")
        if kind and (start_dofs or end_dofs):
            raise ValidationError("Releases do not apply to truss / tension / compression members.")
        ids = self._member_set(member_ids)
        had_results = self._guard_results("assign_member_specs", confirm_invalidate_results)

        applied: dict[str, Any] = {}
        problems: list[str] = []
        for end, dofs in ((0, start_dofs), (1, end_dofs)):
            if not dofs:
                continue
            flags = [1 if d in dofs else 0 for d in DOFS]
            spec = self._require_id("Property.CreateMemberReleaseSpec", self._call(
                "Property", "CreateMemberReleaseSpec", end, self._m.long_array_ref(flags).ref,
                self._m.double_array_ref([0.0] * 6).ref), minimum=0)
            self._call("Property", "AssignMemberSpecToBeam", self._m.long_array_ref(ids).ref, spec)
            label = "release_start" if end == 0 else "release_end"
            applied[label] = {"dofs": dofs, "spec": spec}
            for member in ids:
                got = self._member_release(member, end)
                if got is not None and got != flags:
                    problems.append(f"member {member} {label}: STAAD.Pro reports {got}, sent {flags}")
            applied[label]["verified"] = not problems
        if kind:
            method = {"truss": "CreateMemberTrussSpec", "tension_only": "CreateMemberTensionSpec",
                      "compression_only": "CreateMemberCompressionSpec"}[kind]
            spec = self._require_id(f"Property.{method}", self._call("Property", method), minimum=0)
            self._call("Property", "AssignMemberSpecToBeam", self._m.long_array_ref(ids).ref, spec)
            for member in ids:
                got = self._member_spec_code(member)
                if got is not None and got != kind:
                    problems.append(f"member {member}: STAAD.Pro reports type '{got}'")
            applied["member_type"] = {"type": kind, "spec": spec}
        if beta_angle is not None:
            self._call("Property", "AssignBetaAngle", self._m.long_array_ref(ids).ref,
                       float(beta_angle))
            for member in ids:
                got = self._try("Property", "GetBetaAngle", int(member))
                if isinstance(got, (int, float)) and not isinstance(got, bool):
                    as_deg = float(got)
                    if abs(as_deg - beta_angle) > 1e-3 and abs(math.degrees(as_deg) - beta_angle) > 1e-3:
                        problems.append(f"member {member}: beta angle reads {got}")
            applied["beta_angle_deg"] = float(beta_angle)
        if problems:
            raise STAADCallError("STAAD.Pro stored different member specifications than requested.",
                                 details={"problems": problems[:30], "applied": applied})
        result = {"members": ids[:200], "member_count": len(ids), "applied": applied}
        result.update(self._finish_write(had_results, []))
        return result

    # --------------------------------------------------------------- load cases
    def _load_type_of(self, case: int) -> str | None:
        code = self._try("Load", "GetLoadType", int(case))
        if isinstance(code, (int, float)) and not isinstance(code, bool):
            return _LOAD_TYPE_NAMES.get(int(code), f"type_{int(code)}")
        return None

    @_operation(silent=True)
    def define_load_case(self, title: str, load_type: str,
                         confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a primary load case with a load type (Dead, Live, Wind, ...)."""
        label = _one_line(title, "title")
        if not label:
            raise ValidationError("title is required.")
        key = str(load_type).strip().lower().replace(" ", "_").replace("-", "_")
        if key not in LOAD_TYPES:
            raise ValidationError(f"Unknown load_type '{load_type}'.",
                                  details={"load_types": list(LOAD_TYPES)})
        known = self._primary_cases() + self._combination_cases()
        if any(self._case_title(n).strip().lower() == label.lower() for n in known):
            raise ValidationError(f"A load case titled '{label}' already exists.")
        had_results = self._guard_results("define_load_case", confirm_invalidate_results)
        number = self._require_id("Load.CreateNewPrimaryLoadEx", self._call(
            "Load", "CreateNewPrimaryLoadEx", label, LOAD_TYPES[key]))
        self._title_cache.pop(number, None)
        stored = self._load_type_of(number)
        if stored is not None and stored != key:
            self._call("Load", "SetLoadType", number, LOAD_TYPES[key])
            stored = self._load_type_of(number)
            if stored != key:
                raise STAADCallError(f"Load case {number} has type '{stored}' instead of '{key}'.")
        result = {"load_case": {"number": number, "title": self._case_title(number),
                                "load_type": stored or key, "type_verified": stored is not None}}
        result.update(self._finish_write(had_results, []))
        return result

    @_operation(silent=True)
    def add_self_weight(self, load_case: str, direction: str = "Y", factor: float = -1.0,
                        confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Add a SELFWEIGHT command to a primary load case."""
        axis = str(direction).strip().upper().lstrip("G")
        if axis not in ("X", "Y", "Z"):
            raise ValidationError("direction must be X, Y or Z (global).")
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not math.isfinite(factor) \
                or factor == 0:
            raise ValidationError("factor must be a non-zero number (-1 = full weight downward "
                                  "when Y is up).")
        case = self._resolve_cases([load_case], primary_only=True)[0]
        had_results = self._guard_results("add_self_weight", confirm_invalidate_results)
        self._require_ok("Load.SetLoadActive", self._call("Load", "SetLoadActive", int(case)))
        rc = self._call("Load", "AddSelfWeightInXYZ", {"X": 1, "Y": 2, "Z": 3}[axis], float(factor))
        self._require_ok("Load.AddSelfWeightInXYZ", rc)
        result = {"load_case": {"number": case, "title": self._case_title(case)},
                  "direction": axis, "factor": float(factor),
                  "verification": "return code only; OpenSTAAD has no self-weight getter. "
                                  "Check the total reaction after analysis."}
        result.update(self._finish_write(had_results, []))
        return result

    @_operation(silent=True)
    def define_combination(self, title: str, terms: Sequence[dict[str, Any]],
                           number: int | None = None,
                           confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a load combination from (primary case, factor) pairs."""
        label = _one_line(title, "title")
        if not label:
            raise ValidationError("title is required.")
        if not terms:
            raise ValidationError("terms is empty.")
        pairs: list[tuple[int, float]] = []
        for term in terms:
            if not isinstance(term, dict) or "load_case" not in term or "factor" not in term:
                raise ValidationError("Each term needs 'load_case' and 'factor'.")
            case = self._resolve_cases([term["load_case"]], primary_only=True)[0]
            factor = term["factor"]
            if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not math.isfinite(factor):
                raise ValidationError(f"Factor for load case {case} must be a number.")
            if case in {c for c, _ in pairs}:
                raise ValidationError(f"Load case {case} appears twice in the combination.")
            pairs.append((case, float(factor)))
        existing = self._primary_cases() + self._combination_cases()
        if number is None:
            number = max([100, *existing]) + 1
        if not isinstance(number, int) or number <= 0:
            raise ValidationError("number must be a positive integer.")
        if number in existing:
            raise ValidationError(f"Load case number {number} is already used.")
        had_results = self._guard_results("define_combination", confirm_invalidate_results)
        self._require_ok("Load.CreateNewLoadCombination",
                         self._call("Load", "CreateNewLoadCombination", label, int(number)))
        for case, factor in pairs:
            self._require_ok("Load.AddLoadAndFactorToCombination", self._call(
                "Load", "AddLoadAndFactorToCombination", int(number), int(case), factor))
        self._title_cache.pop(number, None)
        stored = self._combination_terms(number)
        if stored is not None:
            got = sorted((t["load_case"], t["factor"]) for t in stored)
            if got != sorted((c, float(f"{f:.6g}")) for c, f in pairs):
                raise STAADCallError(f"Combination {number} was stored as {got}, not as requested.",
                                     details={"requested": pairs, "stored": got})
        result = {"combination": {"number": number, "title": self._case_title(number) or label,
                                  "terms": stored if stored is not None else
                                  [{"load_case": c, "factor": f} for c, f in pairs],
                                  "verified": stored is not None}}
        result.update(self._finish_write(had_results, []))
        return result

    @_operation(silent=True)
    def define_repeat_load(self, title: str, terms: Sequence[dict[str, Any]],
                           load_type: str = "none",
                           confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a primary load case that holds a REPEAT LOAD of (load case, factor) pairs
        through OpenSTAAD (Load.AddRepeatLoad). Unlike a LOAD COMB, STAAD.Pro solves a REPEAT
        LOAD case as one load case, so P-Delta and buckling analyses act on the combined load."""
        label = _one_line(title, "title")
        if not label:
            raise ValidationError("title is required.")
        key = str(load_type).strip().lower().replace(" ", "_").replace("-", "_")
        if key not in LOAD_TYPES:
            raise ValidationError(f"Unknown load_type '{load_type}'.",
                                  details={"load_types": list(LOAD_TYPES)})
        if not terms:
            raise ValidationError("terms is empty.")
        pairs: list[tuple[int, float]] = []
        for term in terms:
            if not isinstance(term, dict) or "load_case" not in term or "factor" not in term:
                raise ValidationError("Each term needs 'load_case' and 'factor'.")
            case = self._resolve_cases([term["load_case"]], primary_only=True)[0]
            factor = term["factor"]
            if isinstance(factor, bool) or not isinstance(factor, (int, float)) or \
                    not math.isfinite(factor):
                raise ValidationError(f"Factor for load case {case} must be a number.")
            if case in {c for c, _ in pairs}:
                raise ValidationError(f"Load case {case} appears twice in the repeat load.")
            pairs.append((case, float(factor)))
        known = self._primary_cases() + self._combination_cases()
        if any(self._case_title(n).strip().lower() == label.lower() for n in known):
            raise ValidationError(f"A load case titled '{label}' already exists.")
        if self._supports("Load", "AddRepeatLoad") is False:
            raise UnsupportedError(
                "This STAAD.Pro has no Load.AddRepeatLoad; no load case was created.",
                hint="Use set_analysis_type with combinations='repeat_load', which writes REPEAT "
                     "LOAD cases into the input file.")
        had_results = self._guard_results("define_repeat_load", confirm_invalidate_results)
        number = self._require_id("Load.CreateNewPrimaryLoadEx", self._call(
            "Load", "CreateNewPrimaryLoadEx", label, LOAD_TYPES[key]))
        self._title_cache.pop(number, None)
        self._require_ok("Load.SetLoadActive", self._call("Load", "SetLoadActive", int(number)))
        cases, factors = [c for c, _ in pairs], [f for _, f in pairs]

        def by_value() -> Any:
            return self._call("Load", "AddRepeatLoad", self._m.long_array(cases),
                              self._m.double_array(factors))

        def by_reference() -> Any:
            c, f = self._m.long_array_ref(cases), self._m.double_array_ref(factors)
            return self._call("Load", "AddRepeatLoad", c.ref, f.ref)
        try:
            # A form that raises wrote nothing; a form that returns is not retried, so the
            # repeat load is never added twice.
            rc = self._api_form("AddRepeatLoad", [("arrays by value", by_value),
                                                  ("arrays by reference", by_reference)])
            if self._rc_state(rc) == "failed":
                raise UnsupportedError("AddRepeatLoad returned a failure code.",
                                       details={"return_value": rc})
        except STAADBusyError as exc:
            raise STAADCallError(
                f"Load case {number} '{label}' was created, but STAAD.Pro was busy when its REPEAT "
                "LOAD was added, so the case may or may not hold it.",
                hint="Close any dialog in STAAD.Pro and look at that load case there before "
                     "repeating the call: delete it if it is empty.",
                details={"load_case": number, **exc.details}) from None
        except UnsupportedError as exc:
            raise STAADCallError(
                f"Load case {number} '{label}' was created but STAAD.Pro did not accept its "
                "REPEAT LOAD.",
                hint="Delete that load case in STAAD.Pro, or use set_analysis_type with "
                     "combinations='repeat_load', which writes REPEAT LOAD cases into the input "
                     "file.", details={"load_case": number, **exc.details}) from None
        result = {"load_case": {"number": number, "title": self._case_title(number) or label,
                                "load_type": key,
                                "repeat_load": [{"load_case": c, "factor": f} for c, f in pairs]},
                  "verification": "return code; after saving, get_analysis_setup lists the REPEAT "
                                  "LOAD cases of the input file.",
                  "api_form": self._api_forms.get("AddRepeatLoad"),
                  "return_value": rc if isinstance(rc, (int, float, bool)) else None}
        result.update(self._finish_write(had_results, []))
        return result

    # ----------------------------------------------------------- stability check
    _INSTABILITY = re.compile(r"INSTABILITY\s+AT\s+JOINT\s+(\d+)\s+DIRECTION\s*=\s*([A-Z]+)",
                              re.IGNORECASE)

    def _anl_messages(self, limit: int = 30) -> dict[str, Any]:
        """Warnings, errors and instabilities from the .ANL output (STAAD.Pro 2025 has no
        GetAnalysisWarningMessages)."""
        anl = os.path.splitext(self._model_path)[0] + ".ANL"
        out: dict[str, Any] = {"anl_file": anl, "instabilities": [], "warnings": [], "errors": []}
        try:
            with open(anl, "r", encoding="latin-1", errors="ignore") as handle:
                lines = handle.read().splitlines()
        except OSError:
            out["note"] = "The .ANL output file could not be read."
            return out
        seen = set()
        for line in lines:
            text = line.strip()
            for node, dof in self._INSTABILITY.findall(text):
                key = (int(node), dof.upper())
                if key not in seen:
                    seen.add(key)
                    out["instabilities"].append({"node": key[0], "direction": key[1]})
            upper = text.upper()
            if "WARNING" in upper and len(out["warnings"]) < limit:
                out["warnings"].append(text)
            elif "ERROR" in upper and "ERRORS" not in upper.split("ERROR", 1)[0] \
                    and len(out["errors"]) < limit and "**" in text:
                out["errors"].append(text)
        return out

    @_operation()
    def check_stability(self, save_before_run: bool = True, confirm_overwrite_results: bool = False,
                        add_perform_analysis_if_missing: bool = False) -> dict[str, Any]:
        """Run the analysis and report instabilities by node."""
        run = self.run_analysis(save_before_run=save_before_run,
                                confirm_overwrite_results=confirm_overwrite_results,
                                wait_for_completion=True,
                                add_perform_analysis_if_missing=add_perform_analysis_if_missing)
        messages = self._anl_messages()
        by_node: dict[int, list[str]] = defaultdict(list)
        for item in messages["instabilities"]:
            by_node[item["node"]].append(item["direction"])
        stable = run["outcome"] == "completed" and not by_node
        return {
            "stable": stable,
            "unstable_nodes": [{"node": n, "directions": d} for n, d in sorted(by_node.items())],
            "analysis_outcome": run["outcome"],
            "analysis_status": run["analysis_status"],
            "warnings": messages["warnings"],
            "errors": messages["errors"],
            "anl_file": messages["anl_file"],
            "hint": None if stable else "Add or fix supports, releases or member types at the "
                                        "nodes listed, then run check_stability again.",
            "notes": run["notes"],
        }

    def _anl_finished(self, since: float) -> bool:
        """True when the .ANL output was rewritten after ``since`` and ends the run."""
        anl = os.path.splitext(self._model_path)[0] + ".ANL"
        try:
            if os.path.getmtime(anl) < since - 1:
                return False
            with open(anl, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 4096))
                tail = handle.read().decode("latin-1", errors="ignore").upper()
        except OSError:
            return False
        return "END OF THE STAAD.PRO RUN" in tail

    def _wait_for_analysis(self, since: float) -> bool:
        """Poll until the analysis has finished and results are loaded; False on timeout."""
        deadline = time.monotonic() + _env_float("STAAD_MCP_ANALYSIS_TIMEOUT", 3600.0, minimum=1.0)
        grace = time.monotonic() + _env_float("STAAD_MCP_ANALYSIS_START_GRACE", 15.0)
        finished_at: float | None = None
        while time.monotonic() < deadline:
            time.sleep(1.0)
            running = bool(self._try("Root", "IsAnalyzing", default=False))
            if running:
                finished_at = None
                continue
            status = self._analysis_status() or {}
            code = status.get("code")
            done = self._anl_finished(since) or code in (-1, 0, 2, 3, 4)
            if not done and time.monotonic() < grace:
                continue
            if finished_at is None:
                finished_at = time.monotonic()
            # After the engine stops, STAAD.Pro reloads the results; give it up to 30 s.
            if self._results_available() or code in (-1, 0, 4, 5) or \
                    time.monotonic() - finished_at > 30.0:
                return True
        return False

    # ------------------------------------------------------------------ results
    def _require_results(self) -> None:
        if not self._results_available():
            raise ResultsNotAvailableError(
                "The active model has no analysis results.",
                hint="Run the analysis first (run_analysis), then query the results again.",
                details={"model_file": self._model_path,
                         "analysis_status": self._analysis_status()})

    def _budget(self, queries: int, description: str) -> None:
        if queries > self.max_com_queries:
            raise ScopeTooLargeError(
                f"This request needs about {queries:,} OpenSTAAD queries ({description}); the "
                f"limit is {self.max_com_queries:,}.",
                hint="Narrow the scope with load_cases_or_combos and node/member filters, or raise "
                     "STAAD_MCP_MAX_COM_QUERIES if the wait is acceptable.",
                details={"queries_needed": queries, "limit": self.max_com_queries})

    def _six(self, group: str, method: str, *args: Any) -> list[float]:
        out = self._m.out_double_array(6)
        self._call(group, method, *args, out.ref)
        return [float(v) for v in out.value]

    def _select_entities(self, requested: Sequence[int] | None, available: list[int],
                         what: str) -> list[int]:
        if not requested:
            return available
        known = set(available)
        missing = [i for i in requested if i not in known]
        if missing:
            raise ValidationError(
                f"These {what} numbers are not in the result scope: {missing[:30]}",
                hint=f"Check the {what} numbers (for support reactions only supported nodes apply).",
                details={"missing": missing[:200]})
        return list(requested)

    def _member_end_forces(self, member: int, end: int, case: int, frame: int) -> list[float]:
        out = self._m.out_double_array(6)
        try:
            # (member, end 0/1, load case, forces[6], 0 = local / 1 = global)
            self._call("Output", "GetMemberEndForces", int(member), int(end), int(case), out.ref,
                       int(frame))
        except STAADCallError:
            if frame != 0:
                raise UnsupportedError(
                    "This STAAD.Pro version returns member end forces in local axes only.") from None
            out = self._m.out_double_array(6)    # older signature without the frame argument
            self._call("Output", "GetMemberEndForces", int(member), int(end), int(case), out.ref)
        return [float(v) for v in out.value]

    @_operation()
    def collect_results(self, result_type: str, load_cases: Sequence[Any] | None = None,
                        node_ids: Sequence[int] | None = None,
                        member_ids: Sequence[int] | None = None,
                        options: dict[str, Any] | None = None,
                        units: str | None = None,
                        plate_ids: Sequence[int] | None = None) -> dict[str, Any]:
        """Read raw result records for one result type, converted to the display units."""
        spec = resolve_result_type(result_type)
        options = dict(options or {})
        self._require_results()
        base = self._base_system()
        preset_name, display = self._display_system(units, base)
        k_len = unit_factor("length", base, display)
        k_force = unit_factor("force", base, display)
        k_mom = unit_factor("moment", base, display)
        labels = display.labels()
        notes: list[str] = []
        records: list[dict[str, Any]] = []
        value_columns = list(spec.value_columns)
        column_units: dict[str, str] = {}

        cases: list[int] = []
        if spec.per_load_case:
            cases = self._resolve_cases(load_cases)
            if options.get("restrict_cases"):
                allowed = set(self._resolve_cases(options["restrict_cases"]))
                cases = [c for c in cases if c in allowed]
            if not cases:
                raise ValidationError(
                    "No load case is left in scope.",
                    hint="Check load_cases_or_combos and the 'load_case' filter; the filter can "
                         "only narrow the requested list.")

        if spec.name == "node_displacements":
            nodes = self._select_entities(node_ids, self._node_ids(), "node")
            self._budget(len(nodes) * len(cases), f"{len(nodes)} nodes x {len(cases)} load cases")
            for node in nodes:
                for case in cases:
                    d = self._six("Output", "GetNodeDisplacements", int(node), int(case))
                    dx, dy, dz = (v * k_len for v in d[:3])
                    records.append({"node": node, "load_case": case, "DX": dx, "DY": dy, "DZ": dz,
                                    "RX": d[3], "RY": d[4], "RZ": d[5],
                                    "RES": math.sqrt(dx * dx + dy * dy + dz * dz)})
            column_units = {**{c: labels["length"] for c in ("DX", "DY", "DZ", "RES")},
                            **{c: "rad" for c in ("RX", "RY", "RZ")}}

        elif spec.name == "support_reactions":
            nodes = self._select_entities(node_ids, self._support_nodes(), "supported node")
            if not nodes:
                raise ValidationError("The model has no supports, so there are no reactions.")
            self._budget(len(nodes) * len(cases), f"{len(nodes)} supports x {len(cases)} load cases")
            for node in nodes:
                for case in cases:
                    r = self._six("Output", "GetSupportReactions", int(node), int(case))
                    records.append({"node": node, "load_case": case,
                                    "FX": r[0] * k_force, "FY": r[1] * k_force, "FZ": r[2] * k_force,
                                    "MX": r[3] * k_mom, "MY": r[4] * k_mom, "MZ": r[5] * k_mom})
            column_units = {**{c: labels["force"] for c in ("FX", "FY", "FZ")},
                            **{c: labels["moment"] for c in ("MX", "MY", "MZ")}}

        elif spec.name == "member_end_forces":
            members = self._select_entities(member_ids, self._beam_ids(), "member")
            frame_name = str(options.get("frame", "local")).strip().lower()
            if frame_name not in ("local", "global"):
                raise ValidationError("frame must be 'local' or 'global'.")
            ends = {"start": [0], "end": [1], "both": [0, 1]}.get(
                str(options.get("end", "both")).strip().lower())
            if ends is None:
                raise ValidationError("end must be 'start', 'end' or 'both'.")
            self._budget(len(members) * len(cases) * len(ends) + len(members),
                         f"{len(members)} members x {len(cases)} load cases x {len(ends)} ends")
            frame = 0 if frame_name == "local" else 1
            for member in members:
                incidence = self._member_incidence(member)
                for end in ends:
                    for case in cases:
                        f = self._member_end_forces(member, end, case, frame)
                        records.append({"member": member, "end": "start" if end == 0 else "end",
                                        "node": incidence[end], "load_case": case,
                                        "FX": f[0] * k_force, "FY": f[1] * k_force,
                                        "FZ": f[2] * k_force, "MX": f[3] * k_mom,
                                        "MY": f[4] * k_mom, "MZ": f[5] * k_mom})
            column_units = {**{c: labels["force"] for c in ("FX", "FY", "FZ")},
                            **{c: labels["moment"] for c in ("MX", "MY", "MZ")}}
            notes.append(f"Member end forces are in {frame_name} axes; FX is axial in local axes.")

        elif spec.name == "modal_frequencies":
            count = self._count("Output", "GetNoOfModesExtracted") or 0
            if count <= 0:
                raise ResultsNotAvailableError(
                    "No vibration modes were extracted for this model.",
                    hint="Add a modal/eigen extraction (MODAL CALCULATION REQUESTED or a response "
                         "spectrum/time-history case) and re-run the analysis.")
            cumulative = [0.0, 0.0, 0.0]
            has_participation = self._supports("Output", "GetModalMassParticipationFactors")
            for mode in range(1, count + 1):
                freq = self._m.out_double()
                self._call("Output", "GetModeFrequency", mode, freq.ref)
                record: dict[str, Any] = {
                    "mode": mode, "frequency_hz": freq.value,
                    "period_s": (1.0 / freq.value) if freq.value > 0 else None}
                if has_participation is not False:
                    px, py, pz = self._m.out_double(), self._m.out_double(), self._m.out_double()
                    if self._try("Output", "GetModalMassParticipationFactors", mode, px.ref, py.ref,
                                 pz.ref, default=_MISSING) is not _MISSING:
                        for i, part in enumerate((px.value, py.value, pz.value)):
                            cumulative[i] += part
                        record.update({
                            "participation_x_pct": px.value, "participation_y_pct": py.value,
                            "participation_z_pct": pz.value, "cumulative_x_pct": cumulative[0],
                            "cumulative_y_pct": cumulative[1], "cumulative_z_pct": cumulative[2]})
                records.append(record)
            value_columns = [c for c in spec.value_columns if any(c in r for r in records)]
            column_units = {"frequency_hz": "Hz", "period_s": "s",
                            **{c: "%" for c in value_columns if c.endswith("_pct")}}
            wanted_modes = options.get("modes")
            if wanted_modes:
                records = [r for r in records if r["mode"] in set(wanted_modes)]

        elif spec.name == "story_drifts":
            records, value_columns, column_units, drift_notes = self._story_drifts(
                cases, options, base, display)
            notes.extend(drift_notes)

        else:
            records, value_columns, column_units, more = self._collect_phase3(
                spec.name, cases, node_ids, member_ids, plate_ids, options, base, display)
            notes.extend(more)

        titles = {str(c): self._case_title(c) for c in cases}
        return {
            "result_type": spec.name,
            "derived": spec.derived,
            "records": records,
            "id_columns": list(spec.id_columns),
            "value_columns": value_columns,
            "column_units": column_units,
            "units": {"preset": preset_name, **labels},
            "load_cases": cases,
            "load_case_titles": titles,
            "notes": notes,
            "model_file": self._model_path,
        }

    def _story_drifts(self, cases: list[int], options: dict[str, Any], base: UnitSystem,
                      display: UnitSystem) -> tuple[list[dict[str, Any]], list[str],
                                                    dict[str, str], list[str]]:
        """Inter-storey drift derived from nodal displacements (see RESULT_CATALOGUE)."""
        axis = str(options.get("vertical_axis")
                   or os.environ.get("STAAD_MCP_VERTICAL_AXIS", "Y")).strip().upper()
        if axis not in ("Y", "Z"):
            raise ValidationError("vertical_axis must be 'Y' (STAAD default) or 'Z' (SET Z UP).")
        names = ("X", "Y", "Z")
        v = names.index(axis)
        h1, h2 = [i for i in range(3) if i != v]
        k_len = unit_factor("length", base, display)
        tol = 0.005 / base.metres_per_length     # 5 mm elevation tolerance, in base length

        nodes = self._node_ids()
        self._budget(len(nodes), f"coordinates of {len(nodes)} nodes")
        buckets: dict[int, list[int]] = {}
        elevations: dict[int, float] = {}
        for node in nodes:
            elevation = self._node_xyz(node)[v]
            key = int(round(elevation / tol))
            # merge with a neighbouring bucket so nodes straddling a rounding edge stay together
            key = next((k for k in (key, key - 1, key + 1) if k in buckets), key)
            buckets.setdefault(key, []).append(node)
            elevations.setdefault(key, elevation)

        explicit = options.get("levels")
        if explicit:
            wanted = [float(x) / k_len for x in explicit]      # display units -> base
            keys = [k for k in buckets
                    if any(abs(elevations[k] - w) <= 2 * tol for w in wanted)]
            min_nodes = 1
        else:
            min_nodes = int(options.get("min_nodes_per_level") or 2)
            keys = [k for k in buckets if len(buckets[k]) >= min_nodes]
        keys.sort(key=lambda k: elevations[k])
        if len(keys) < 2:
            raise ValidationError(
                "Fewer than two storey levels were identified, so drift cannot be derived.",
                hint="Pass filters={'levels': '<elev1>,<elev2>,...'} with the storey elevations, "
                     "or set 'vertical_axis' to 'Z' if the model uses SET Z UP.",
                details={"elevations_found": [round(elevations[k] * k_len, 4)
                                              for k in sorted(buckets, key=lambda k: elevations[k])
                                              ][:60]})
        level_nodes = sum(len(buckets[k]) for k in keys)
        self._budget(level_nodes * len(cases),
                     f"{level_nodes} storey nodes x {len(cases)} load cases")

        c1, c2 = names[h1], names[h2]
        columns = [f"avg_D{c1}", f"avg_D{c2}", f"drift_{c1}", f"drift_{c2}",
                   f"drift_ratio_{c1}", f"drift_ratio_{c2}", "storey_height", "nodes_at_level"]
        records: list[dict[str, Any]] = []
        for case in cases:
            previous: tuple[float, float] | None = None
            for index, key in enumerate(keys):
                sums = [0.0, 0.0]
                for node in buckets[key]:
                    d = self._six("Output", "GetNodeDisplacements", int(node), int(case))
                    sums[0] += d[h1]
                    sums[1] += d[h2]
                count = len(buckets[key])
                average = (sums[0] / count, sums[1] / count)
                if previous is not None:
                    height = elevations[key] - elevations[keys[index - 1]]
                    drift = (average[0] - previous[0], average[1] - previous[1])
                    records.append({
                        "load_case": case, "level": index,
                        "elevation": elevations[key] * k_len,
                        f"avg_D{c1}": average[0] * k_len, f"avg_D{c2}": average[1] * k_len,
                        f"drift_{c1}": drift[0] * k_len, f"drift_{c2}": drift[1] * k_len,
                        f"drift_ratio_{c1}": abs(drift[0]) / height if height > 0 else None,
                        f"drift_ratio_{c2}": abs(drift[1]) / height if height > 0 else None,
                        "storey_height": height * k_len, "nodes_at_level": count,
                    })
                previous = average
        length = display.length
        units = {f"avg_D{c1}": length, f"avg_D{c2}": length, f"drift_{c1}": length,
                 f"drift_{c2}": length, f"drift_ratio_{c1}": "-", f"drift_ratio_{c2}": "-",
                 "storey_height": length, "nodes_at_level": "count"}
        notes = [
            "Drift is derived by this server: average lateral displacement of all nodes at each "
            f"elevation (vertical axis {axis}), differenced between consecutive levels and divided "
            "by the storey height. It is elastic analysis drift with no code amplification "
            "(Cd, R, 0.7R ...) and is not STAAD.Pro's PRINT STORY DRIFT output.",
            f"{len(keys)} levels used ({'explicit' if explicit else f'>= {min_nodes} nodes each'}); "
            "'level' is the index of the upper level of each storey, 0 being the lowest level.",
        ]
        return records, columns, units, notes

    # ------------------------------------------------------- capability listing
    # =========================================================================
    # Phase 2: batch geometry, plates, plate loads, editing, groups, selection
    # =========================================================================
    def _batch_limit(self, max_items: int | None, needed: int, what: str) -> None:
        """Refuse a batch that is larger than the caller allowed or the server allows."""
        cap = self.max_batch_items
        allowed = cap if max_items is None else min(int(max_items), cap)
        if needed > allowed:
            raise ScopeTooLargeError(
                f"This call would create {needed} {what}; the limit for this call is {allowed}.",
                hint="Raise max_items (up to STAAD_MCP_MAX_BATCH) if the size is intended, or "
                     "split the call.",
                details={"requested": needed, "allowed": allowed,
                         "server_cap": cap})

    def _node_index(self, tol: float) -> tuple[dict[tuple[int, int, int], int], bool]:
        """Existing nodes hashed on a ``tol`` grid (base units). Returns (index, complete)."""
        nodes = self._node_ids()
        if len(nodes) > self.scan_limit:
            return {}, False
        index: dict[tuple[int, int, int], int] = {}
        for node in nodes:
            xyz = self._node_xyz(node)
            index.setdefault(tuple(int(round(v / tol)) for v in xyz), node)
        return index, True

    @staticmethod
    def _index_lookup(index: dict[tuple[int, int, int], int], xyz: Sequence[float],
                      tol: float) -> int | None:
        key = tuple(int(round(v / tol)) for v in xyz)
        hit = index.get(key)
        if hit is not None:
            return hit
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    hit = index.get((key[0] + dx, key[1] + dy, key[2] + dz))
                    if hit is not None:
                        return hit
        return None

    def _node_at(self, xyz: Sequence[float], tol: float, index: dict, reuse: bool,
                 created: list[int]) -> int:
        """Node at ``xyz`` (base units): reuse a coincident one or create and verify it."""
        if reuse:
            hit = self._index_lookup(index, xyz, tol)
            if hit is not None:
                return hit
        before = set(index.values())
        node = self._add_node(tuple(float(v) for v in xyz), tol)
        index[tuple(int(round(v / tol)) for v in xyz)] = node
        if node not in before and node not in created:
            created.append(node)              # STAAD.Pro returns the existing node for an
        return node                           # exact coordinate match, even when asked not to reuse

    @staticmethod
    def _points(raw: Any, label: str) -> list[tuple[float, float, float]]:
        points = []
        for i, item in enumerate(raw or []):
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValidationError(f"{label}[{i}] must be [x, y, z].")
            try:
                point = tuple(float(v) for v in item)
            except (TypeError, ValueError):
                raise ValidationError(f"{label}[{i}] must contain numbers only.") from None
            if not all(math.isfinite(v) for v in point):
                raise ValidationError(f"{label}[{i}] contains a non-finite value.")
            points.append(point)
        return points

    @staticmethod
    def _compact(ids: Sequence[int]) -> str:
        """'1 TO 5 7 9 TO 10' style text for long id lists."""
        ids = sorted(set(int(i) for i in ids))
        parts, start, prev = [], None, None
        for i in ids:
            if start is None:
                start = prev = i
            elif i == prev + 1:
                prev = i
            else:
                parts.append(f"{start}" if start == prev else f"{start} TO {prev}")
                start = prev = i
        if start is not None:
            parts.append(f"{start}" if start == prev else f"{start} TO {prev}")
        return " ".join(parts)

    @_operation(silent=True)
    def create_nodes(self, coordinates: Sequence[Sequence[float]], units: str = "kN_m",
                     reuse_existing: bool = True, max_items: int | None = None,
                     confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create many nodes in one call; coincident nodes (1 mm) are reused unless told not to."""
        preset_name, preset = resolve_preset(units)
        points = self._points(coordinates, "coordinates")
        if not points:
            raise ValidationError("coordinates is empty.")
        self._batch_limit(max_items, len(points), "nodes")
        had_results = self._guard_results("create_nodes", confirm_invalidate_results)
        warnings: list[str] = []
        created: list[int] = []
        with self._base_units_pinned() as pin:
            base = pin["base"]
            k = unit_factor("length", preset, base)
            tol = 0.001 / base.metres_per_length
            index, complete = self._node_index(tol)
            if not complete:
                warnings.append(f"The model has more than {self.scan_limit} nodes; coincident "
                                "nodes were not searched, so duplicates are possible.")
            ids = [self._node_at([v * k for v in p], tol, index, reuse_existing, created)
                   for p in points]
        warnings.extend(pin["warnings"])
        if not reuse_existing and len(created) < len(ids):
            warnings.append("STAAD.Pro returned an existing node for a coordinate within its own "
                            "node tolerance; OpenSTAAD AddNode never creates a duplicate there.")
        return {"node_ids": ids, "created": len(created), "reused": len(ids) - len(created),
                "created_ids": self._compact(created), "units": {"preset": preset_name,
                                                                  **preset.labels()},
                **self._finish_write(had_results, warnings)}

    def _material_name(self, material_name: str | None) -> str | None:
        if not material_name:
            return None
        materials = self._materials()
        if materials is None:
            return material_name
        for m in materials:
            if _clean_name(m["name"]) == _clean_name(material_name):
                return m["name"]
        raise ValidationError(
            f"Material '{material_name}' is not defined in the model.",
            hint="Define it with define_material first.",
            details={"materials_in_model": [m["name"] for m in materials][:40]})

    def _assign_section_and_material(self, members: list[int], prop_ref: int | None,
                                     material: str | None, warnings: list[str]) -> dict[str, Any]:
        """One AssignBeamProperty / AssignMaterialToMember call for all members, then read back."""
        report: dict[str, Any] = {}
        if prop_ref is not None and members:
            ids = self._m.long_array_ref(members)
            self._call("Property", "AssignBeamProperty", ids.ref, int(prop_ref))
            wrong = [mb for mb in members
                     if _as_int(self._try("Property", "GetBeamSectionPropertyRefNo", int(mb)))
                     not in (None, int(prop_ref))]
            if wrong:
                raise STAADCallError(f"Section property {prop_ref} did not reach members "
                                     f"{wrong[:20]}.", details={"members": wrong[:200]})
            report["section_verified"] = True
        if material and members:
            ids = self._m.long_array_ref(members)
            self._call("Property", "AssignMaterialToMember", str(material), ids.ref)
            wrong = []
            for mb in members:
                got = self._try("Property", "GetBeamMaterialName", int(mb))
                if isinstance(got, str) and got.strip() and _clean_name(got) != _clean_name(material):
                    wrong.append(mb)
            if wrong:
                raise STAADCallError(f"Material '{material}' did not reach members {wrong[:20]}.",
                                     details={"members": wrong[:200]})
            report["material_verified"] = True
        return report

    def _existing_member_pairs(self) -> dict[frozenset, int] | None:
        beams = self._beam_ids()
        if len(beams) > self.scan_limit:
            return None
        return {frozenset(self._member_incidence(b)): b for b in beams}

    def _add_members(self, pairs: list[tuple[int, int]], existing: dict[frozenset, int] | None
                     ) -> tuple[list[int], list[dict[str, Any]]]:
        """AddBeam for each node pair, skipping pairs that already have a member."""
        created, skipped = [], []
        for a, b in pairs:
            if a == b:
                raise ValidationError(f"A member cannot start and end at node {a}.")
            key = frozenset((a, b))
            if existing is not None and key in existing:
                skipped.append({"nodes": [a, b], "existing_member": existing[key]})
                continue
            beam = self._require_id("Geometry.AddBeam",
                                    self._call("Geometry", "AddBeam", int(a), int(b)))
            if set(self._member_incidence(beam)) != {a, b}:
                raise STAADCallError(f"Member {beam} does not connect nodes {a} and {b}.",
                                     details={"member": beam})
            if existing is not None:
                existing[key] = beam
            created.append(beam)
        return created, skipped

    @_operation(silent=True)
    def create_members(self, node_pairs: Sequence[Sequence[int]] | None = None,
                       point_pairs: Sequence[Sequence[Sequence[float]]] | None = None,
                       section_name: str | None = None, section_table: str | None = None,
                       material_name: str | None = None, units: str = "kN_m",
                       max_items: int | None = None,
                       confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create many members between node pairs or point pairs; one section/material for all."""
        preset_name, preset = resolve_preset(units)
        if bool(node_pairs) == bool(point_pairs):
            raise ValidationError("Give either node_pairs or point_pairs (not both, not neither).")
        count = len(node_pairs or point_pairs or [])
        self._batch_limit(max_items, count, "members")
        had_results = self._guard_results("create_members", confirm_invalidate_results)
        warnings: list[str] = []
        with self._base_units_pinned() as pin:
            base = pin["base"]
            k = unit_factor("length", preset, base)
            tol = 0.001 / base.metres_per_length
            material = self._material_name(material_name)
            # Check every pair before the first change: resolving a table section creates a
            # property and point pairs create nodes.
            created_nodes: list[int] = []
            pairs: list[tuple[int, int]] = []
            point_ends: list[tuple[tuple[float, ...], tuple[float, ...]]] = []
            if node_pairs:
                known = set(self._node_ids())
                for i, pair in enumerate(node_pairs):
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        raise ValidationError(f"node_pairs[{i}] must be [start_node, end_node].")
                    a, b = (int(v) for v in pair)
                    missing = [n for n in (a, b) if n not in known]
                    if missing:
                        raise ValidationError(f"node_pairs[{i}] uses nodes that do not exist: "
                                              f"{missing}.")
                    if a == b:
                        raise ValidationError(f"node_pairs[{i}]: a member cannot start and end at "
                                              f"node {a}.")
                    pairs.append((a, b))
            else:
                for i, pair in enumerate(point_pairs or []):
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        raise ValidationError(f"point_pairs[{i}] must be [[x,y,z],[x,y,z]].")
                    p1, p2 = self._points(pair, f"point_pairs[{i}]")
                    if math.dist(p1, p2) * k <= tol:
                        raise ValidationError(f"point_pairs[{i}] has zero length.")
                    point_ends.append((p1, p2))
            prop_ref, section_info = (self._resolve_section(section_name, section_table, k)
                                      if section_name else (None, None))
            if point_ends:
                index, complete = self._node_index(tol)
                if not complete:
                    warnings.append("Coincident-node search skipped (model too large); "
                                    "duplicate nodes are possible.")
                pairs = [(self._node_at([v * k for v in p1], tol, index, True, created_nodes),
                          self._node_at([v * k for v in p2], tol, index, True, created_nodes))
                         for p1, p2 in point_ends]
            existing = self._existing_member_pairs()
            if existing is None:
                warnings.append("Duplicate-member search skipped (model too large).")
            members, skipped = self._add_members(pairs, existing)
            report = self._assign_section_and_material(members, prop_ref, material, warnings)
        warnings.extend(pin["warnings"])
        if skipped:
            warnings.append(f"{len(skipped)} pair(s) already had a member and were skipped.")
        return {"member_ids": members, "member_ids_compact": self._compact(members),
                "nodes_created": len(created_nodes), "skipped": skipped[:50],
                "section": ({"requested": section_name, "property_ref": prop_ref, **section_info}
                            if section_name else None),
                "material": material, **report,
                "units": {"preset": preset_name, **preset.labels()},
                **self._finish_write(had_results, warnings)}

    @staticmethod
    def _group_label(name: str) -> str:
        """The name STAAD.Pro stores for a group: leading '_', upper case, letters, digits and
        '_' only, 24 characters. Used to create a group and to find it again."""
        label = str(name).strip()
        label = label if label.startswith("_") else "_" + label
        return re.sub(r"[^A-Za-z0-9_]", "_", label).upper()[:24]

    def _create_group(self, kind: str, name: str, ids: list[int]) -> str:
        code = GROUP_TYPES[kind]
        label = self._group_label(name)
        if not ids:
            raise ValidationError(f"Group {label} would be empty.")
        ok = self._call("Geometry", "CreateGroupEx", code, label, len(ids),
                        self._m.long_array_ref(ids).ref)
        stored = self._group_entities(label)
        if sorted(stored) != sorted(set(ids)):
            raise STAADCallError(f"Group {label} reads back {len(stored)} entities, expected "
                                 f"{len(set(ids))} (return value {ok!r}).",
                                 details={"group": label})
        return label

    def _group_entities(self, name: str) -> list[int]:
        count = _as_int(self._try("Geometry", "GetGroupEntityCount", name)) or 0
        if count <= 0:
            return []
        out = self._m.out_long_array(count)
        self._call("Geometry", "GetGroupEntities", name, out.ref)
        return [int(v) for v in out.value]

    def _group_names(self, kind: str) -> list[str]:
        code = GROUP_TYPES[kind]
        count = _as_int(self._try("Geometry", "GetGroupCount", code)) or 0
        if count <= 0:
            return []
        out = self._m.out_bstr_array(count)
        self._call("Geometry", "GetGroupNames", code, out.ref)
        return [str(v).strip() for v in out.value]

    def _simple_support(self, nodes: list[int], kind: str) -> int:
        """Fixed or pinned support on nodes, verified by read-back."""
        ref = self._require_id(f"Support.CreateSupport{kind.title()}",
                               self._call("Support", "CreateSupportFixed" if kind == "fixed"
                                          else "CreateSupportPinned"))
        for node in nodes:
            self._call("Support", "AssignSupportToNode", int(node), int(ref))
        wrong = [n for n in nodes if self._support_state(n)[0] != kind]
        if wrong:
            raise STAADCallError(f"STAAD.Pro reports another support on nodes {wrong[:20]}.",
                                 details={"nodes": wrong[:200]})
        return ref

    @_operation(silent=True)
    def generate_frame_grid(self, x_spacings: Sequence[float], storey_heights: Sequence[float],
                            z_spacings: Sequence[float] | None = None,
                            origin: Sequence[float] = (0.0, 0.0, 0.0),
                            column_section: str | None = None, beam_section: str | None = None,
                            section_table: str | None = None, material_name: str | None = None,
                            base_support: str | None = "fixed", group_prefix: str = "",
                            units: str = "kN_m", max_items: int | None = None,
                            confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Regular bays x storeys (x frames) built from spacings; Y is vertical."""
        preset_name, preset = resolve_preset(units)
        def positives(values: Any, label: str, allow_empty: bool) -> list[float]:
            try:
                out = [float(v) for v in (values or [])]
            except (TypeError, ValueError):
                raise ValidationError(f"{label} must be numbers.") from None
            if not out and not allow_empty:
                raise ValidationError(f"{label} needs at least one value.")
            if any(not math.isfinite(v) or v <= 0 for v in out):
                raise ValidationError(f"{label} must be positive.")
            return out
        xs = positives(x_spacings, "x_spacings", False)
        hs = positives(storey_heights, "storey_heights", False)
        zs = positives(z_spacings, "z_spacings", True)
        if base_support not in (None, "fixed", "pinned"):
            raise ValidationError("base_support must be 'fixed', 'pinned' or null.")
        o = self._points([origin], "origin")[0]
        nx, ny, nz = len(xs) + 1, len(hs) + 1, len(zs) + 1
        n_nodes = nx * ny * nz
        n_members = (nx * nz * len(hs)) + len(hs) * (len(xs) * nz + len(zs) * nx)
        self._batch_limit(max_items, n_nodes + n_members, "nodes and members")
        had_results = self._guard_results("generate_frame_grid", confirm_invalidate_results)
        warnings: list[str] = []
        with self._base_units_pinned() as pin:
            base = pin["base"]
            k = unit_factor("length", preset, base)
            tol = 0.001 / base.metres_per_length
            material = self._material_name(material_name)
            col_ref = self._resolve_section(column_section, section_table, k)[0] \
                if column_section else None
            beam_ref = self._resolve_section(beam_section, section_table, k)[0] \
                if beam_section else None
            X = [0.0]
            for s in xs:
                X.append(X[-1] + s)
            Y = [0.0]
            for s in hs:
                Y.append(Y[-1] + s)
            Z = [0.0]
            for s in zs:
                Z.append(Z[-1] + s)
            index, complete = self._node_index(tol)
            if not complete:
                warnings.append("Coincident-node search skipped (model too large).")
            created: list[int] = []
            grid: dict[tuple[int, int, int], int] = {}
            for j, y in enumerate(Y):
                for kz, z in enumerate(Z):
                    for i, x in enumerate(X):
                        xyz = [(o[0] + x) * k, (o[1] + y) * k, (o[2] + z) * k]
                        grid[(i, j, kz)] = self._node_at(xyz, tol, index, True, created)
            existing = self._existing_member_pairs()
            columns, _ = self._add_members(
                [(grid[(i, j, kz)], grid[(i, j + 1, kz)]) for j in range(ny - 1)
                 for kz in range(nz) for i in range(nx)], existing)
            beams_x, _ = self._add_members(
                [(grid[(i, j, kz)], grid[(i + 1, j, kz)]) for j in range(1, ny)
                 for kz in range(nz) for i in range(nx - 1)], existing)
            beams_z, _ = self._add_members(
                [(grid[(i, j, kz)], grid[(i, j, kz + 1)]) for j in range(1, ny)
                 for kz in range(nz - 1) for i in range(nx)], existing)
            report = {"columns": self._assign_section_and_material(columns, col_ref, material,
                                                                   warnings),
                      "beams": self._assign_section_and_material(beams_x + beams_z, beam_ref,
                                                                 material, warnings)}
            base_nodes = [grid[(i, 0, kz)] for kz in range(nz) for i in range(nx)]
            support_ref = self._simple_support(base_nodes, base_support) if base_support else None
            prefix = re.sub(r"[^A-Za-z0-9]", "", group_prefix or "").upper()
            groups = {}
            for kind, name, ids in (("member", f"{prefix}COLUMNS", columns),
                                    ("member", f"{prefix}BEAMS_X", beams_x),
                                    ("member", f"{prefix}BEAMS_Z", beams_z),
                                    ("node", f"{prefix}BASE", base_nodes)):
                if ids:
                    groups[name] = {"group": self._create_group(kind, name, ids),
                                    "type": kind, "count": len(ids)}
        warnings.extend(pin["warnings"])
        if not (column_section and beam_section):
            warnings.append("Members without a section need one (create_members / "
                            "create_beam_element sections, or assign in STAAD.Pro) before analysis.")
        return {"nodes": n_nodes, "nodes_created": len(created),
                "columns": self._compact(columns), "beams_x": self._compact(beams_x),
                "beams_z": self._compact(beams_z),
                "member_count": len(columns) + len(beams_x) + len(beams_z),
                "base_nodes": self._compact(base_nodes), "base_support": base_support,
                "support_spec": support_ref, "groups": groups, "assignments": report,
                "levels": [round(y, 6) for y in Y],
                "units": {"preset": preset_name, **preset.labels()},
                **self._finish_write(had_results, warnings)}

    # ------------------------------------------------------------------ plates
    def _plate_ids(self) -> list[int]:
        return self._id_list("Geometry", "GetPlateCount", "GetPlateList")

    def _existing_plates(self) -> dict[frozenset, int] | None:
        plates = self._plate_ids()
        if len(plates) > self.scan_limit:
            return None
        return {frozenset(self._plate_incidence(p)): p for p in plates}

    def _plate_incidence(self, plate: int) -> list[int]:
        outs = [self._m.out_long() for _ in range(4)]
        self._call("Geometry", "GetPlateIncidence", int(plate), *[o.ref for o in outs])
        return [int(o.value) for o in outs if int(o.value) > 0]

    def _plate_thickness(self, plate: int) -> list[float] | None:
        out = self._m.out_double_array(4)
        if self._try("Property", "GetPlateThickness", int(plate), out.ref,
                     default=_MISSING) is _MISSING:
            return None
        return [float(v) for v in out.value]

    def _plate_set(self, plate_ids: Sequence[Any] | None, group: str | None) -> list[int]:
        if group:
            label = self._group_label(group)
            ids = self._group_entities(label)
            if not ids:
                raise ValidationError(f"Group {label} has no entities or does not exist.",
                                      details={"plate_groups": self._group_names("plate")})
        else:
            ids = parse_id_list(list(plate_ids or []), "plate id")
        if not ids:
            raise ValidationError("Give plate_ids or a plate group.")
        known = set(self._plate_ids())
        missing = [i for i in ids if i not in known]
        if missing:
            raise ValidationError(f"These plate numbers do not exist: {missing[:30]}",
                                  details={"missing": missing[:200]})
        return ids

    def _assign_plate_props(self, plates: list[int], thickness_base: list[float] | None,
                            material: str | None) -> dict[str, Any]:
        report: dict[str, Any] = {}
        if thickness_base is not None:
            ref = self._require_id("Property.CreatePlateThicknessProperty", self._call(
                "Property", "CreatePlateThicknessProperty",
                self._m.double_array_ref(thickness_base).ref))
            self._call("Property", "AssignPlateThickness", self._m.long_array_ref(plates).ref,
                       int(ref))
            wrong = []
            sample = plates if len(plates) <= self.scan_limit else plates[:: max(1, len(plates) // 200)]
            for plate in sample:
                got = self._plate_thickness(plate)
                if got is not None and any(abs(a - b) > 1e-6 * max(1.0, abs(b))
                                           for a, b in zip(got, thickness_base)):
                    wrong.append({"plate": plate, "stored_base": got})
            if wrong:
                raise STAADCallError("Plate thickness reads back differently on some plates.",
                                     details={"examples": wrong[:10]})
            report["thickness_property"] = int(ref)
            report["thickness_verified_on"] = len(sample)
        if material:
            self._call("Property", "AssignMaterialToPlate", str(material),
                       self._m.long_array_ref(plates).ref)
            got = self._try("Property", "GetPlateMaterialName", int(plates[0]))
            if isinstance(got, str) and got.strip() and _clean_name(got) != _clean_name(material):
                raise STAADCallError(f"Material '{material}' did not reach plate {plates[0]} "
                                     f"(STAAD.Pro reports '{got}').")
            report["material"] = material
        return report

    @_operation(silent=True)
    def create_plates(self, regions: Sequence[dict[str, Any]] | None = None,
                      incidences: Sequence[Sequence[int]] | None = None,
                      thickness: float | Sequence[float] | None = None,
                      material_name: str | None = None, group: str | None = None,
                      units: str = "kN_m", max_items: int | None = None,
                      confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Meshed quadrilateral regions (4 corners) or explicit plate incidences."""
        preset_name, preset = resolve_preset(units)
        if bool(regions) == bool(incidences):
            raise ValidationError("Give either regions or incidences (not both, not neither).")
        plans = []
        total = 0
        def whole(value: Any) -> bool:
            return isinstance(value, int) and not isinstance(value, bool)

        for r_i, region in enumerate(regions or []):
            if not isinstance(region, dict):
                raise ValidationError(f"regions[{r_i}] must be an object with 'corners' and "
                                      "'mesh_size' or 'divisions'.")
            if not isinstance(region.get("corners"), (list, tuple)):
                raise ValidationError(f"regions[{r_i}].corners must be a list of 4 points.")
            corners = self._points(region.get("corners"), f"regions[{r_i}].corners")
            if len(corners) != 4:
                raise ValidationError(f"regions[{r_i}].corners needs exactly 4 points A, B, C, D "
                                      "in order around the region.")
            div = region.get("divisions")
            size = region.get("mesh_size")
            ab = math.dist(corners[0], corners[1])
            ad = math.dist(corners[0], corners[3])
            if div is not None:
                if not isinstance(div, (list, tuple)) or len(div) != 2 \
                        or not all(whole(d) and d >= 1 for d in div):
                    raise ValidationError(f"regions[{r_i}].divisions must be [n_AB, n_AD], whole "
                                          "numbers >= 1.")
                n1, n2 = int(div[0]), int(div[1])
            elif size is not None:
                if isinstance(size, bool) or not isinstance(size, (int, float)) \
                        or not math.isfinite(size) or size <= 0:
                    raise ValidationError(f"regions[{r_i}].mesh_size must be a positive number.")
                size = float(size)
                n1 = max(1, math.ceil(round(ab / size, 9)))
                n2 = max(1, math.ceil(round(ad / size, 9)))
            else:
                raise ValidationError(f"regions[{r_i}] needs divisions or mesh_size.")
            if ab <= 0 or ad <= 0:
                raise ValidationError(f"regions[{r_i}] has coincident corners.")
            plans.append((corners, n1, n2, region.get("name")))
            total += n1 * n2
        if incidences:
            total = len(incidences)
        self._batch_limit(max_items, total, "plates")
        t_values: list[float] | None = None
        if thickness is not None:
            _no_booleans(thickness, "thickness")
            t_values = [float(thickness)] * 4 if isinstance(thickness, (int, float)) \
                else [float(v) for v in thickness]
            if len(t_values) != 4 or any(not math.isfinite(v) or v <= 0 for v in t_values):
                raise ValidationError("thickness must be one positive number or four "
                                      "(one per corner).")
        had_results = self._guard_results("create_plates", confirm_invalidate_results)
        warnings: list[str] = []
        regions_out: list[dict[str, Any]] = []
        with self._base_units_pinned() as pin:
            base = pin["base"]
            k = unit_factor("length", preset, base)
            tol = 0.001 / base.metres_per_length
            material = self._material_name(material_name)
            plates: list[int] = []
            created_nodes: list[int] = []
            # A plate on the same nodes as an existing one is skipped, as create_members skips an
            # existing pair: a call repeated after a client timeout must not double the plates.
            existing = self._existing_plates()
            if existing is None:
                warnings.append("Duplicate-plate search skipped (model too large).")
            skipped: list[dict[str, Any]] = []

            def add(nodes: list[int]) -> int | None:
                key = frozenset(nodes)
                if existing is not None and key in existing:
                    skipped.append({"nodes": nodes, "existing_plate": existing[key]})
                    return None
                plate = self._add_plate(nodes)
                if existing is not None:
                    existing[key] = plate
                return plate

            if incidences:
                known = set(self._node_ids())
                checked: list[list[int]] = []
                for i, inc in enumerate(incidences):       # all rows first, then the plates
                    nodes = [int(v) for v in inc]
                    if len(nodes) not in (3, 4) or len(set(nodes)) != len(nodes):
                        raise ValidationError(f"incidences[{i}] needs 3 or 4 distinct nodes.")
                    if any(n not in known for n in nodes):
                        raise ValidationError(f"incidences[{i}] uses nodes that do not exist.")
                    checked.append(nodes)
                plates.extend(p for p in (add(nodes) for nodes in checked) if p is not None)
            else:
                index, complete = self._node_index(tol)
                if not complete:
                    warnings.append("Coincident-node search skipped (model too large).")
                for corners, n1, n2, name in plans:
                    A, B, C, D = ([v * k for v in c] for c in corners)
                    grid: dict[tuple[int, int], int] = {}
                    for j in range(n2 + 1):
                        v = j / n2
                        for i in range(n1 + 1):
                            u = i / n1
                            xyz = [(1 - u) * (1 - v) * A[a] + u * (1 - v) * B[a] + u * v * C[a]
                                   + (1 - u) * v * D[a] for a in range(3)]
                            grid[(i, j)] = self._node_at(xyz, tol, index, True, created_nodes)
                    region_skipped = len(skipped)
                    region_plates = [p for p in (add([grid[(i, j)], grid[(i + 1, j)],
                                                      grid[(i + 1, j + 1)], grid[(i, j + 1)]])
                                                 for j in range(n2) for i in range(n1)) if p is not None]
                    region_skipped = len(skipped) - region_skipped
                    plates.extend(region_plates)
                    normal = _unit(_cross(_sub(B, A), _sub(D, A)))
                    regions_out.append({
                        "name": name, "plates": self._compact(region_plates),
                        "plate_count": len(region_plates), "plates_skipped": region_skipped,
                        "divisions": [n1, n2],
                        "local_z": [round(c, 6) for c in normal],
                        "nodes": self._compact(grid.values()),
                        "edge_AB_nodes": [grid[(i, 0)] for i in range(n1 + 1)],
                        "edge_BC_nodes": [grid[(n1, j)] for j in range(n2 + 1)],
                        "edge_CD_nodes": [grid[(i, n2)] for i in range(n1, -1, -1)],
                        "edge_DA_nodes": [grid[(0, j)] for j in range(n2, -1, -1)]})
            if skipped:
                warnings.append(f"{len(skipped)} plate(s) already existed on the same nodes and were "
                                "skipped (not given the thickness, material or group of this call).")
            if not plates:
                raise ValidationError(
                    "Every plate of this call already exists on the same nodes; nothing was created.",
                    hint="If an earlier identical call timed out, it completed: read the plates with "
                         "list_definitions or inspect_topology.",
                    details={"skipped": skipped[:50], "skipped_count": len(skipped)})
            props = self._assign_plate_props(plates, [v * k for v in t_values]
                                             if t_values else None, material)
            group_label = self._create_group("plate", group, plates) if group else None
        warnings.extend(pin["warnings"])
        if t_values is None:
            warnings.append("No thickness assigned; plates need one (assign_plate_thickness) "
                            "before analysis.")
        return {"plate_ids": self._compact(plates), "plate_count": len(plates),
                "plates_skipped": len(skipped), "skipped": skipped[:50],
                "nodes_created": len(created_nodes), "regions": regions_out, "group": group_label,
                "thickness": t_values, **props,
                "units": {"preset": preset_name, **preset.labels()},
                **self._finish_write(had_results, warnings)}

    def _add_plate(self, nodes: list[int]) -> int:
        padded = nodes + [0] * (4 - len(nodes))
        plate = self._require_id("Geometry.AddPlate",
                                 self._call("Geometry", "AddPlate", *[int(n) for n in padded]))
        stored = self._plate_incidence(plate)
        if stored != nodes:
            raise STAADCallError(f"Plate {plate} reads back incidence {stored}, expected {nodes}.",
                                 details={"plate": plate})
        return plate

    @_operation(silent=True)
    def assign_plate_thickness(self, plate_ids: Sequence[Any] | None = None,
                               group: str | None = None,
                               thickness: float | Sequence[float] = 0.2,
                               material_name: str | None = None, units: str = "kN_m",
                               confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a thickness property (and optionally a material) and assign it to plates."""
        preset_name, preset = resolve_preset(units)
        _no_booleans(thickness, "thickness")
        t_values = [float(thickness)] * 4 if isinstance(thickness, (int, float)) \
            else [float(v) for v in thickness]
        if len(t_values) != 4 or any(not math.isfinite(v) or v <= 0 for v in t_values):
            raise ValidationError("thickness must be one positive number or four.")
        plates = self._plate_set(plate_ids, group)
        had_results = self._guard_results("assign_plate_thickness", confirm_invalidate_results)
        with self._base_units_pinned() as pin:
            k = unit_factor("length", preset, pin["base"])
            material = self._material_name(material_name)
            props = self._assign_plate_props(plates, [v * k for v in t_values], material)
        return {"plates": self._compact(plates), "plate_count": len(plates),
                "thickness": t_values, **props, "units": {"preset": preset_name, **preset.labels()},
                **self._finish_write(had_results, list(pin["warnings"]))}

    def _plate_geometry(self, plate: int) -> tuple[list[list[float]], list[float], list[float]]:
        """Corner coordinates, centroid and unit local-z (base units) of a plate."""
        nodes = self._plate_incidence(plate)
        pts = [list(self._node_xyz(n)) for n in nodes]
        centroid = [sum(p[a] for p in pts) / len(pts) for a in range(3)]
        if len(pts) == 4:
            normal = _cross(_sub(pts[2], pts[0]), _sub(pts[3], pts[1]))
        else:
            normal = _cross(_sub(pts[1], pts[0]), _sub(pts[2], pts[0]))
        return pts, centroid, _unit(normal)

    def _element_pressures(self, plate: int) -> list[tuple[int, float]]:
        count = _as_int(self._try("Load", "GetElementPressureLoadCount", int(plate))) or 0
        if count <= 0:
            return []
        direction = self._m.out_long_array(count)
        cols = [self._m.out_double_array(count) for _ in range(5)]
        self._call("Load", "GetElementPressureLoads", int(plate), direction.ref,
                   *[c.ref for c in cols])
        return [(int(d), float(p)) for d, p in zip(direction.value, cols[0].value)]

    @_operation(silent=True)
    def assign_plate_pressure(self, load_case: str, plate_ids: Sequence[Any] | None = None,
                              group: str | None = None, mode: str = "uniform",
                              pressure: float | None = None, direction: str = "local_z",
                              push_away_from: Sequence[float] | None = None,
                              fluid_unit_weight: float | None = None,
                              free_surface: float | None = None, vertical_axis: str = "Y",
                              units: str = "kN_m",
                              confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Uniform pressure, or hydrostatic pressure varying linearly with depth."""
        preset_name, preset = resolve_preset(units)
        mode = str(mode).strip().lower()
        if mode not in ("uniform", "hydrostatic"):
            raise ValidationError("mode must be 'uniform' or 'hydrostatic'.")
        key = str(direction).strip().upper().replace("LOCAL_", "L")
        if key not in PLATE_PRESSURE_DIRECTIONS:
            raise ValidationError("direction must be local_x, local_y, local_z, GX, GY or GZ.")
        code = PLATE_PRESSURE_DIRECTIONS[key]
        axis = str(vertical_axis).strip().upper()
        if axis not in ("X", "Y", "Z"):
            raise ValidationError("vertical_axis must be X, Y or Z.")
        for label, quantity in (("pressure", pressure), ("fluid_unit_weight", fluid_unit_weight),
                                ("free_surface", free_surface)):
            _no_booleans(quantity, label)
        if mode == "uniform":
            if pressure is None or not math.isfinite(float(pressure)) or float(pressure) == 0:
                raise ValidationError("mode='uniform' needs a non-zero pressure.")
        else:
            if key != "LZ":
                raise ValidationError("Hydrostatic pressure acts normal to the plates: use "
                                      "direction='local_z'.")
            if fluid_unit_weight is None or not math.isfinite(float(fluid_unit_weight)) \
                    or float(fluid_unit_weight) <= 0 or free_surface is None \
                    or not math.isfinite(float(free_surface)):
                raise ValidationError("mode='hydrostatic' needs fluid_unit_weight (> 0) and "
                                      "free_surface (the liquid level on vertical_axis).")
        point = self._points([push_away_from], "push_away_from")[0] if push_away_from else None
        if point is not None and key != "LZ":
            raise ValidationError("push_away_from orients local_z pressures only.")
        plates = self._plate_set(plate_ids, group)
        case = self._resolve_cases([load_case], primary_only=True)[0]
        had_results = self._guard_results("assign_plate_pressure", confirm_invalidate_results)
        warnings: list[str] = []
        with self._base_units_pinned() as pin:
            base = pin["base"]
            k_len = unit_factor("length", preset, base)
            k_p = unit_factor("force", preset, base) / k_len ** 2
            a = "XYZ".index(axis)
            sets: dict[int, list[int]] = {1: [], -1: []}
            extent: dict[int, list[float]] = {1: [math.inf, -math.inf], -1: [math.inf, -math.inf]}
            skipped_dry: list[int] = []
            surface = float(free_surface) * k_len if free_surface is not None else None
            tol = 0.001 / base.metres_per_length
            for plate in plates:
                pts, centroid, normal = self._plate_geometry(plate)
                sign = 1
                if point is not None:
                    away = _sub(centroid, [v * k_len for v in point])
                    sign = 1 if sum(n * d for n, d in zip(normal, away)) >= 0 else -1
                if mode == "hydrostatic":
                    low = min(p[a] for p in pts)
                    high = max(p[a] for p in pts)
                    if low >= surface - tol:
                        skipped_dry.append(plate)
                        continue
                    if high > surface + tol:
                        raise ValidationError(
                            f"Plate {plate} crosses the free surface; the hydrostatic load is "
                            "linear over whole plates.",
                            hint="Put the free surface on a mesh line, or refine the mesh there.",
                            details={"plate": plate})
                    extent[sign][0] = min(extent[sign][0], low)
                    extent[sign][1] = max(extent[sign][1], high)
                sets[sign].append(plate)
            self._call("Load", "SetLoadActive", int(case))
            applied = []
            for sign, ids in sets.items():
                if not ids:
                    continue
                if mode == "uniform":
                    value = sign * float(pressure) * k_p
                    ok = self._call("Load", "AddElementPressure", self._m.long_array(ids), code,
                                    value, 0.0, 0.0, 0.0, 0.0)
                    applied.append({"plates": self._compact(ids), "count": len(ids),
                                    "pressure": sign * float(pressure), "return_value": ok})
                else:
                    gamma = float(fluid_unit_weight) * unit_factor("force", preset, base) / k_len ** 3
                    low, high = extent[sign]
                    p_low = sign * gamma * (surface - low)
                    p_high = sign * gamma * (surface - high)
                    ok = self._call("Load", "AddElementHydrostaticPressure",
                                    self._m.long_array(ids), 3, "XYZ".index(axis) + 1,
                                    p_low, p_high)
                    if ok is False:
                        raise STAADCallError("Load.AddElementHydrostaticPressure returned False.")
                    applied.append({
                        "plates": self._compact(ids), "count": len(ids),
                        "pressure_at_lowest": round(p_low / k_p, 6),
                        "pressure_at_highest": round(p_high / k_p, 6),
                        "lowest": round(low / k_len, 6), "highest": round(high / k_len, 6)})
            if mode == "uniform":
                wrong = []
                sample = plates if len(plates) <= 2000 else plates[:: len(plates) // 500]
                for plate in sample:
                    stored = self._element_pressures(plate)
                    if not stored or stored[-1][0] != code:
                        wrong.append(plate)
                if wrong:
                    raise STAADCallError(f"The pressure does not read back on plates {wrong[:20]}.",
                                         details={"plates": wrong[:200], "load_case": case})
                verification = {"read_back": "ok", "plates_checked": len(sample)}
            else:
                verification = {"read_back": "not available",
                                "note": "OpenSTAAD 2025 cannot read hydrostatic (TRAP JT) element "
                                        "loads back; check them with load_listing after saving, "
                                        "or in STAAD.Pro."}
        warnings.extend(pin["warnings"])
        if skipped_dry:
            warnings.append(f"{len(skipped_dry)} plate(s) above the free surface got no load.")
        if mode == "hydrostatic" and point is None:
            warnings.append("No push_away_from point: the sign follows each plate's local z.")
        return {"load_case": case, "load_case_title": self._case_title(case), "mode": mode,
                "direction": direction, "applied": applied, "skipped_above_surface":
                self._compact(skipped_dry), **verification,
                "units": {"preset": preset_name, **preset.labels(),
                          "pressure": f"{preset.force}/{preset.length}^2"},
                **self._finish_write(had_results, warnings)}

    # ------------------------------------------------------------ edit geometry
    @_operation(silent=True)
    def edit_geometry(self, action: str, ids: Sequence[Any] | None = None,
                      distances: Sequence[float] | None = None, parts: int | None = None,
                      tolerance: float = 0.001, units: str = "kN_m",
                      confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Delete nodes/members/plates, split a member, or merge coincident nodes."""
        preset_name, preset = resolve_preset(units)
        action = str(action).strip().lower()
        valid = ("delete_nodes", "delete_members", "delete_plates", "split_member",
                 "split_member_equal", "merge_duplicate_nodes")
        if action not in valid:
            raise ValidationError(f"action must be one of {', '.join(valid)}.")
        had_results = self._guard_results(f"edit_geometry:{action}", confirm_invalidate_results)
        warnings: list[str] = []
        result: dict[str, Any] = {"action": action}
        with self._base_units_pinned() as pin:
            base = pin["base"]
            k = unit_factor("length", preset, base)
            if action.startswith("delete_"):
                kind = action.split("_", 1)[1]
                lists = {"nodes": self._node_ids, "members": self._beam_ids,
                         "plates": self._plate_ids}
                methods = {"nodes": "DeleteNode", "members": "DeleteBeam", "plates": "DeletePlate"}
                targets = parse_id_list(list(ids or []), kind[:-1])
                if not targets:
                    raise ValidationError("ids is empty.")
                self._batch_limit(None, len(targets), kind)
                known = set(lists[kind]())
                missing = [i for i in targets if i not in known]
                if missing:
                    raise ValidationError(f"These {kind} do not exist: {missing[:30]}")
                if kind == "nodes":
                    used = set()
                    for beam in self._beam_ids():
                        used.update(self._member_incidence(beam))
                    for plate in self._plate_ids():
                        used.update(self._plate_incidence(plate))
                    busy = [n for n in targets if n in used]
                    if busy:
                        raise ValidationError(f"Nodes {busy[:20]} are still used by members or "
                                              "plates; delete those first.",
                                              details={"nodes_in_use": busy[:200]})
                for target in targets:
                    self._call("Geometry", methods[kind], int(target))
                left = set(lists[kind]()) & set(targets)
                if left:
                    raise STAADCallError(f"{len(left)} {kind} are still in the model after "
                                         "deletion.", details={"still_present": sorted(left)[:200]})
                result.update({"deleted": self._compact(targets), "count": len(targets)})
            elif action in ("split_member", "split_member_equal"):
                members = self._member_set(ids or [])
                if len(members) != 1:
                    raise ValidationError("Split one member per call (ids = [member]).")
                member = members[0]
                n1, n2 = self._member_incidence(member)
                length = math.dist(self._node_xyz(n1), self._node_xyz(n2))
                before = set(self._beam_ids())
                if action == "split_member_equal":
                    if not parts or int(parts) < 2:
                        raise ValidationError("parts must be 2 or more.")
                    self._call("Geometry", "SplitBeamInEqlParts", int(member), int(parts))
                    expected = int(parts) - 1
                else:
                    ds = sorted(float(d) * k for d in (distances or []))
                    if not ds or ds[0] <= 0 or ds[-1] >= length:
                        raise ValidationError("distances must lie strictly inside the member "
                                              f"(0 < d < {length / k:.6g}).")
                    self._call("Geometry", "SplitBeam", int(member), len(ds),
                               self._m.double_array(ds))
                    expected = len(ds)
                new = sorted(set(self._beam_ids()) - before)
                if len(new) != expected:
                    raise STAADCallError(f"Split produced {len(new)} new members, expected "
                                         f"{expected}.", details={"new_members": new})
                result.update({"member": member, "new_members": new,
                               "members_now": [member] + new})
            else:
                clusters = self._coincident_clusters(float(tolerance) * k)
                merged = []
                for cluster in clusters:
                    keep = cluster[0]
                    self._call("Geometry", "MergeNodes", int(keep),
                               self._m.long_array(cluster))
                    left = set(self._node_ids()) & set(cluster[1:])
                    if left:
                        raise STAADCallError(f"Nodes {sorted(left)} were not merged into {keep}.")
                    merged.append({"kept": keep, "removed": cluster[1:]})
                result.update({"clusters_merged": len(merged), "merges": merged[:100]})
        warnings.extend(pin["warnings"])
        result["units"] = {"preset": preset_name, **preset.labels()}
        result.update(self._finish_write(had_results, warnings))
        return result

    # ------------------------------------------------------------------ groups
    @_operation(silent=True)
    def manage_groups(self, action: str, name: str | None = None,
                      entity_type: str | None = None, ids: Sequence[Any] | None = None,
                      confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Create a group, list groups, or read a group's entities."""
        action = str(action).strip().lower()
        if action == "list":
            return {"groups": {kind: self._group_names(kind) for kind in GROUP_TYPES}}
        if not name:
            raise ValidationError("name is required.")
        label = self._group_label(name)
        if action == "members":
            entities = self._group_entities(label)
            kind = next((k for k in GROUP_TYPES if label in self._group_names(k)), None)
            if kind is None:
                raise ValidationError(f"Group {label} does not exist.",
                                      details={"groups": {k: self._group_names(k)
                                                          for k in GROUP_TYPES}})
            return {"group": label, "type": kind, "count": len(entities),
                    "entities": self._compact(entities)}
        if action != "create":
            raise ValidationError("action must be 'create', 'list' or 'members'.")
        kind = str(entity_type or "").strip().lower()
        if kind not in GROUP_TYPES:
            raise ValidationError(f"entity_type must be one of {', '.join(GROUP_TYPES)}.")
        targets = parse_id_list(list(ids or []), kind)
        known = {"node": self._node_ids, "member": self._beam_ids, "plate": self._plate_ids,
                 "solid": lambda: self._id_list("Geometry", "GetSolidCount", "GetSolidList")}[kind]()
        missing = [i for i in targets if i not in set(known)]
        if missing:
            raise ValidationError(f"These {kind}s do not exist: {missing[:30]}")
        if any(label in self._group_names(k) for k in GROUP_TYPES):
            raise ValidationError(f"Group {label} already exists.")
        had_results = self._guard_results("manage_groups:create", confirm_invalidate_results)
        created = self._create_group(kind, label, targets)
        return {"group": created, "type": kind, "count": len(targets),
                **self._finish_write(had_results, [])}

    # --------------------------------------------------------------- selection
    _SELECTION = {"node": ("GetNoOfSelectedNodes", "GetSelectedNodes", "SelectMultipleNodes",
                           "ClearNodeSelection"),
                  "member": ("GetNoOfSelectedBeams", "GetSelectedBeams", "SelectMultipleBeams",
                             "ClearMemberSelection"),
                  "plate": ("GetNoOfSelectedPlates", "GetSelectedPlates", "SelectMultiplePlates",
                            "ClearPlateSelection")}

    def _selected(self, kind: str) -> list[int]:
        count_m, list_m, _, _ = self._SELECTION[kind]
        count = _as_int(self._try("Geometry", count_m)) or 0
        if count <= 0:
            return []
        out = self._m.out_long_array(count)
        if kind == "node":
            self._call("Geometry", list_m, out.ref)
        else:
            self._call("Geometry", list_m, out.ref, False)
        return sorted(int(v) for v in out.value)

    @_operation()
    def get_selection(self) -> dict[str, Any]:
        """What is selected in the STAAD.Pro window, per entity type."""
        report = {}
        for kind in self._SELECTION:
            ids = self._selected(kind)
            report[kind + "s"] = {"count": len(ids), "ids": self._compact(ids)}
        return {"selection": report, "model_file": self._model_path}

    @_operation()
    def set_selection(self, entity_type: str, ids: Sequence[Any] | None = None,
                      mode: str = "replace") -> dict[str, Any]:
        """Select entities in the STAAD.Pro window (replace, add, or clear)."""
        kind = str(entity_type).strip().lower()
        if kind not in self._SELECTION:
            raise ValidationError("entity_type must be node, member or plate.")
        mode = str(mode).strip().lower()
        if mode not in ("replace", "add", "clear"):
            raise ValidationError("mode must be replace, add or clear.")
        _, _, select_m, clear_m = self._SELECTION[kind]
        targets = parse_id_list(list(ids or []), kind) if mode != "clear" else []
        if mode != "clear" and not targets:
            raise ValidationError("ids is empty.")
        if mode in ("replace", "clear"):
            self._call("Geometry", clear_m)
        if targets:
            self._call("Geometry", select_m, self._m.long_array(targets))
        now = self._selected(kind)
        missing = sorted(set(targets) - set(now))
        if missing:
            raise STAADCallError(f"STAAD.Pro did not select {kind}s {missing[:20]} (do they "
                                 "exist?).", details={"not_selected": missing[:200]})
        return {"entity_type": kind, "mode": mode, "selected_count": len(now),
                "selected": self._compact(now)}

    # ---------------------------------------------------------------- topology
    @_operation()
    def inspect_topology(self, query: str, ids: Sequence[Any] | None = None,
                         tolerance: float = 0.001, units: str = "kN_m",
                         max_items: int = 200) -> dict[str, Any]:
        """Members at nodes, orphan nodes, free plate edges, or coincident nodes."""
        preset_name, preset = resolve_preset(units)
        query = str(query).strip().lower()
        base = self._base_system()
        if query == "members_at_node":
            nodes = self._node_set(ids or [])
            out = []
            for node in nodes[:max_items]:
                count = _as_int(self._try("Geometry", "GetNoOfBeamsConnectedAtNode", int(node))) or 0
                beams: list[int] = []
                if count:
                    arr = self._m.out_long_array(count)
                    self._call("Geometry", "GetBeamsConnectedAtNode", int(node), arr.ref)
                    beams = sorted(int(v) for v in arr.value)
                out.append({"node": node, "members": beams})
            return {"query": query, "items": out, "truncated": len(nodes) > max_items}
        if query == "orphan_nodes":
            used: set[int] = set()
            for beam in self._beam_ids():
                used.update(self._member_incidence(beam))
            for plate in self._plate_ids():
                used.update(self._plate_incidence(plate))
            orphans = [n for n in self._node_ids() if n not in used]
            return {"query": query, "count": len(orphans), "nodes": self._compact(orphans)}
        if query == "free_plate_edges":
            plates = self._plate_set(ids, None) if ids else self._plate_ids()
            edges: dict[frozenset, list[int]] = {}
            for plate in plates:
                inc = self._plate_incidence(plate)
                for i in range(len(inc)):
                    edges.setdefault(frozenset((inc[i], inc[(i + 1) % len(inc)])), []).append(plate)
            free = [{"nodes": sorted(e), "plate": p[0]} for e, p in edges.items() if len(p) == 1]
            free_nodes = sorted({n for f in free for n in f["nodes"]})
            return {"query": query, "plates_checked": len(plates), "free_edges": len(free),
                    "items": free[:max_items], "truncated": len(free) > max_items,
                    "free_edge_nodes": self._compact(free_nodes)}
        if query == "duplicate_nodes":
            clusters = self._coincident_clusters(float(tolerance)
                                                 * unit_factor("length", preset, base))
            return {"query": query, "clusters": clusters[:max_items], "count": len(clusters),
                    "tolerance": tolerance, "units": {"preset": preset_name, **preset.labels()}}
        raise ValidationError("query must be members_at_node, orphan_nodes, free_plate_edges or "
                              "duplicate_nodes.")

    def _coincident_clusters(self, tol: float) -> list[list[int]]:
        """Groups of nodes closer than ``tol`` (base units), found through a hash grid."""
        if not math.isfinite(tol) or tol <= 0:
            raise ValidationError("tolerance must be a positive number.")
        cells: dict[tuple[int, int, int], list[int]] = {}
        coords: dict[int, tuple[float, float, float]] = {}
        parent: dict[int, int] = {}

        def root(n: int) -> int:
            while parent[n] != n:
                parent[n] = parent[parent[n]]
                n = parent[n]
            return n

        for node in self._node_ids():
            xyz = self._node_xyz(node)
            coords[node] = xyz
            parent[node] = node
            key = tuple(int(math.floor(v / tol)) for v in xyz)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for other in cells.get((key[0] + dx, key[1] + dy, key[2] + dz), []):
                            if math.dist(xyz, coords[other]) <= tol:
                                parent[root(node)] = root(other)
            cells.setdefault(key, []).append(node)
        groups: dict[int, list[int]] = {}
        for node in coords:
            groups.setdefault(root(node), []).append(node)
        return [sorted(g) for g in groups.values() if len(g) > 1]

    def _plate_summary(self, limit: int) -> dict[str, Any]:
        plates = self._plate_ids()
        if not plates:
            return {"count": 0}
        report: dict[str, Any] = {"count": len(plates), "ids": self._compact(plates)}
        if len(plates) > self.scan_limit:
            report["note"] = "Thickness scan skipped (more plates than STAAD_MCP_SCAN_LIMIT)."
            return report
        base = self._base_system()
        _, display = self._display_system(None, base)
        k = unit_factor("length", base, display)
        groups: dict[str, list[int]] = {}
        for plate in plates:
            t = self._plate_thickness(plate)
            label = "none" if not t or not any(t) else \
                ", ".join(f"{v * k:.6g}" for v in sorted(set(round(x, 9) for x in t)))
            groups.setdefault(label, []).append(plate)
        items = [{"thickness": t, "plates": self._compact(ids), "count": len(ids)}
                 for t, ids in groups.items()]
        shown, cut = _capped(items, limit)
        report.update({"thickness_groups": shown, "truncated": cut,
                       "thickness_unit": display.length})
        return report

    # =========================================================================
    # Phase 3: review-grade results (called from collect_results)
    # =========================================================================
    def _member_length(self, member: int) -> float:
        n1, n2 = self._member_incidence(member)
        return math.dist(self._node_xyz(n1), self._node_xyz(n2))

    def _stations(self, length: float, options: dict[str, Any], k_len: float) -> list[float]:
        """Distances (base units) along a member: n equal stations or given distances."""
        if options.get("distances"):
            ds = sorted({min(max(float(d) / k_len, 0.0), length) for d in options["distances"]})
            return ds
        n = int(options.get("stations") or 11)
        if n < 2 or n > 101:
            raise ValidationError("stations must be between 2 and 101.")
        return [length * i / (n - 1) for i in range(n)]

    def _min_max(self, method: str, member: int, quantity: str | None, case: int
                 ) -> tuple[float, float, float, float]:
        outs = [self._m.out_double() for _ in range(4)]
        args: list[Any] = [int(member)] + ([quantity] if quantity else []) + [int(case)]
        self._call("Output", method, *args, *[o.ref for o in outs])
        return tuple(float(o.value) for o in outs)          # min, min_at, max, max_at

    def _collect_phase3(self, name: str, cases: list[int], node_ids: Sequence[int] | None,
                        member_ids: Sequence[int] | None, plate_ids: Sequence[int] | None,
                        options: dict[str, Any], base: UnitSystem, display: UnitSystem
                        ) -> tuple[list[dict[str, Any]], list[str], dict[str, str], list[str]]:
        k_len = unit_factor("length", base, display)
        k_force = unit_factor("force", base, display)
        k_mom = unit_factor("moment", base, display)
        k_stress = k_force / k_len ** 2
        labels = display.labels()
        stress_unit = f"{display.force}/{display.length}^2"
        records: list[dict[str, Any]] = []
        notes: list[str] = []
        units: dict[str, str] = {}

        if name == "member_forces_along_length":
            members = self._select_entities(member_ids, self._beam_ids(), "member")
            lengths = {m: self._member_length(m) for m in members}
            stations = {m: self._stations(lengths[m], options, k_len) for m in members}
            self._budget(sum(len(s) for s in stations.values()) * len(cases),
                         f"{len(members)} members x stations x {len(cases)} load cases")
            for member in members:
                for case in cases:
                    for d in stations[member]:
                        f = self._six("Output", "GetIntermediateMemberForcesAtDistance",
                                      int(member), float(d), int(case))
                        records.append({"member": member, "load_case": case,
                                        "distance": d * k_len, "FX": f[0] * k_force,
                                        "FY": f[1] * k_force, "FZ": f[2] * k_force,
                                        "MX": f[3] * k_mom, "MY": f[4] * k_mom,
                                        "MZ": f[5] * k_mom})
            columns = ["distance", "FX", "FY", "FZ", "MX", "MY", "MZ"]
            units = {"distance": labels["length"], **{c: labels["force"] for c in ("FX", "FY", "FZ")},
                     **{c: labels["moment"] for c in ("MX", "MY", "MZ")}}
            notes.append("Local member axes; distance is measured from the member start. Signs "
                         "follow STAAD.Pro (sagging MZ is negative for a member along +X with "
                         "gravity in -Y).")
            return records, columns, units, notes

        if name == "member_force_envelope":
            members = self._select_entities(member_ids, self._beam_ids(), "member")
            wanted = options.get("quantities") or ["MZ", "MY", "FY", "FZ", "FX"]
            self._budget(len(members) * len(cases) * len(wanted),
                         f"{len(members)} members x {len(cases)} cases x {len(wanted)} quantities")
            for member in members:
                for case in cases:
                    for q in wanted:
                        if q in ("MZ", "MY"):
                            lo, lo_at, hi, hi_at = self._min_max("GetMinMaxBendingMoment",
                                                                 member, q, case)
                            k = k_mom
                        elif q in ("FY", "FZ"):
                            lo, lo_at, hi, hi_at = self._min_max("GetMinMaxShearForce",
                                                                 member, q, case)
                            k = k_force
                        else:
                            lo, lo_at, hi, hi_at = self._min_max("GetMinMaxAxialForce",
                                                                 member, None, case)
                            k = k_force
                        records.append({"member": member, "load_case": case, "quantity": q,
                                        "min": lo * k, "min_at": lo_at * k_len, "max": hi * k,
                                        "max_at": hi_at * k_len,
                                        "abs_max": max(abs(lo), abs(hi)) * k})
            columns = ["min", "min_at", "max", "max_at", "abs_max"]
            units = {"min_at": labels["length"], "max_at": labels["length"],
                     "min": "moment (MZ, MY) or force (FY, FZ, FX)", "max": "as min",
                     "abs_max": "as min", "moment": labels["moment"], "force": labels["force"]}
            notes.append(f"MZ/MY in {labels['moment']}, FY/FZ/FX in {labels['force']}; positions "
                         f"in {labels['length']} from the member start. One row per member, load "
                         "case and quantity.")
            return records, columns, units, notes

        if name == "member_deflections":
            members = self._select_entities(member_ids, self._beam_ids(), "member")
            limit = None
            if options.get("limit") is not None:
                limit = float(options["limit"])
                if not math.isfinite(limit) or limit <= 0:
                    raise ValidationError("limit must be a positive number (360 for L/360).")
            lengths = {m: self._member_length(m) for m in members}
            stations = {m: self._stations(lengths[m], {"stations": options.get("stations") or 21},
                                          k_len) for m in members}
            self._budget(sum(len(s) for s in stations.values()) * len(cases),
                         f"{len(members)} members x stations x {len(cases)} load cases")
            for member in members:
                length = lengths[member]
                for case in cases:
                    best = {"dy": (0.0, 0.0), "dz": (0.0, 0.0)}
                    for d in stations[member]:
                        dy, dz = self._m.out_double(), self._m.out_double()
                        self._call("Output", "GetIntermediateDeflectionAtDistance", int(member),
                                   float(d), int(case), dy.ref, dz.ref)
                        if abs(dy.value) > abs(best["dy"][0]):
                            best["dy"] = (float(dy.value), d)
                        if abs(dz.value) > abs(best["dz"][0]):
                            best["dz"] = (float(dz.value), d)
                    governing = max(abs(best["dy"][0]), abs(best["dz"][0]))
                    record = {"member": member, "load_case": case, "length": length * k_len,
                              "max_dy": best["dy"][0] * k_len, "dy_at": best["dy"][1] * k_len,
                              "max_dz": best["dz"][0] * k_len, "dz_at": best["dz"][1] * k_len,
                              "max_local": governing * k_len,
                              "span_ratio": (length / governing) if governing > 0 else None}
                    if limit:
                        allowed = length / limit
                        record["utilisation"] = (governing / allowed) if allowed > 0 else None
                        record["passes"] = governing <= allowed
                    records.append(record)
            columns = ["length", "max_dy", "dy_at", "max_dz", "dz_at", "max_local", "span_ratio"]
            if limit:
                columns += ["utilisation", "passes"]
            units = {c: labels["length"] for c in ("length", "max_dy", "dy_at", "max_dz", "dz_at",
                                                    "max_local")}
            units["span_ratio"] = "L / deflection"
            notes.append("Local deflection measured from the chord between the member ends "
                         "(OpenSTAAD GetIntermediateDeflectionAtDistance), sampled at "
                         f"{len(next(iter(stations.values()), []))} stations per member."
                         + (f" Limit L/{limit:g}." if limit else ""))
            return records, columns, units, notes

        if name in ("plate_forces", "plate_stresses"):
            plates = self._select_entities(plate_ids, self._plate_ids(), "plate")
            per = 1 if name == "plate_forces" else 2
            self._budget(len(plates) * len(cases) * per,
                         f"{len(plates)} plates x {len(cases)} load cases")
            thickness = {p: self._plate_thickness(p) for p in plates} if name == "plate_forces" \
                else {}
            for plate in plates:
                t_list = thickness.get(plate) or []
                t = sum(t_list) / len(t_list) if t_list else None
                for case in cases:
                    if name == "plate_forces":
                        v = self._m.out_double_array(8)
                        self._call("Output", "GetAllPlateCenterStressesAndMoments", int(plate),
                                   int(case), v.ref)
                        sqx, sqy, mx, my, mxy, sx, sy, sxy = (float(x) for x in v.value)
                        rec = {"plate": plate, "load_case": case, "MX": mx * k_force,
                               "MY": my * k_force, "MXY": mxy * k_force,
                               "SQX": sqx * k_stress, "SQY": sqy * k_stress,
                               "SX": sx * k_stress, "SY": sy * k_stress, "SXY": sxy * k_stress}
                        if t:
                            rec.update({"QX": sqx * t * k_force / k_len,
                                        "QY": sqy * t * k_force / k_len,
                                        "NX": sx * t * k_force / k_len,
                                        "NY": sy * t * k_force / k_len,
                                        "NXY": sxy * t * k_force / k_len})
                        records.append(rec)
                    else:
                        top, bottom = self._m.out_double(), self._m.out_double()
                        self._call("Output", "GetPlateCenterVonMisesStresses", int(plate),
                                   int(case), top.ref, bottom.ref)
                        pr = [self._m.out_double() for _ in range(4)]
                        self._call("Output", "GetPlateCenterNormalPrincipalStresses", int(plate),
                                   int(case), *[x.ref for x in pr])
                        s = [float(x.value) * k_stress for x in pr]
                        records.append({"plate": plate, "load_case": case,
                                        "VM_top": top.value * k_stress,
                                        "VM_bottom": bottom.value * k_stress,
                                        "VM_max": max(top.value, bottom.value) * k_stress,
                                        "SMAX_top": s[0], "SMIN_top": s[1],
                                        "SMAX_bottom": s[2], "SMIN_bottom": s[3]})
            if name == "plate_forces":
                columns = ["MX", "MY", "MXY", "QX", "QY", "NX", "NY", "NXY", "SQX", "SQY",
                           "SX", "SY", "SXY"]
                per_width = f"{labels['moment']}/{display.length}"
                units = {**{c: per_width for c in ("MX", "MY", "MXY")},
                         **{c: labels["distributed_force"] for c in ("QX", "QY", "NX", "NY", "NXY")},
                         **{c: stress_unit for c in ("SQX", "SQY", "SX", "SY", "SXY")}}
                notes.append("Plate centre values in local axes. MX/MY/MXY are moments per unit "
                             "width (MX bends about local y, so it carries stress along local x). "
                             "STAAD.Pro returns SQX/SQY and SX/SY/SXY as stresses; QX/QY and "
                             "NX/NY/NXY are those stresses times the plate thickness.")
            else:
                columns = ["VM_top", "VM_bottom", "VM_max", "SMAX_top", "SMIN_top", "SMAX_bottom",
                           "SMIN_bottom"]
                units = {c: stress_unit for c in columns}
                notes.append("Plate centre stresses: von Mises and normal principal stresses on "
                             "the top and bottom surfaces.")
            return records, columns, units, notes

        if name == "mode_shapes":
            count = self._count("Output", "GetNoOfModesExtracted") or 0
            if count <= 0:
                raise ResultsNotAvailableError(
                    "No vibration modes were extracted for this model.",
                    hint="Run a modal analysis (MODAL CALCULATION REQUESTED) first.")
            modes = options.get("modes") or list(range(1, min(count, 6) + 1))
            bad = [m for m in modes if m < 1 or m > count]
            if bad:
                raise ValidationError(f"Modes {bad} do not exist; {count} were extracted.")
            nodes = self._select_entities(node_ids, self._node_ids(), "node")
            self._budget(len(nodes) * len(modes), f"{len(nodes)} nodes x {len(modes)} modes")
            for mode in modes:
                freq = self._m.out_double()
                self._call("Output", "GetModeFrequency", int(mode), freq.ref)
                for node in nodes:
                    d = self._six("Output", "GetModalDisplacementAtNode", int(mode), int(node))
                    records.append({"mode": mode, "node": node, "frequency_hz": freq.value,
                                    "DX": d[0], "DY": d[1], "DZ": d[2], "RX": d[3], "RY": d[4],
                                    "RZ": d[5]})
            columns = ["frequency_hz", "DX", "DY", "DZ", "RX", "RY", "RZ"]
            units = {"frequency_hz": "Hz", **{c: "normalised" for c in columns[1:]}}
            notes.append("Mode shapes as STAAD.Pro normalises them (largest translation = 1).")
            return records, columns, units, notes

        if name == "load_listing":
            primary = set(self._primary_cases())
            cases = [c for c in cases if c in primary]
            if not cases:
                raise ValidationError("load_listing covers primary load cases only.")
            nodes = self._select_entities(node_ids, self._node_ids(), "node") \
                if node_ids or not (member_ids or plate_ids) else []
            members = self._select_entities(member_ids, self._beam_ids(), "member") \
                if member_ids or not (node_ids or plate_ids) else []
            plates = self._select_entities(plate_ids, self._plate_ids(), "plate") \
                if plate_ids or not (node_ids or member_ids) else []
            self._budget(len(cases) * (len(nodes) + 6 * len(members) + len(plates)),
                         "load getters per entity")
            k_fpl = unit_factor("force_per_length", base, display)
            for case in cases:
                self._call("Load", "SetLoadActive", int(case))
                for node in nodes:
                    for rec in self._all_loads("AddNodalLoad", node):
                        records.append({"load_case": case, "entity_type": "node", "entity": node,
                                        "kind": "nodal", "direction": "",
                                        "value": None, "unit": labels["force"] + " / "
                                        + labels["moment"],
                                        "detail": ", ".join(
                                            f"{c}={rec[c] * (k_force if c.startswith('F') else k_mom):.6g}"
                                            for c in ("FX", "FY", "FZ", "MX", "MY", "MZ")
                                            if abs(rec[c]) > 0)})
                for member in members:
                    for method, kind in (("AddMemberUniformForce", "uniform"),
                                         ("AddMemberConcForce", "concentrated"),
                                         ("AddMemberTrapezoidal", "trapezoidal"),
                                         ("AddMemberUniformMoment", "uniform_moment"),
                                         ("AddMemberConcMoment", "concentrated_moment")):
                        for rec in self._all_loads(method, member):
                            first = next(c for c, _ in self._LOAD_GETTERS[method][1] if c != "direction")
                            factor = {"uniform": k_fpl, "trapezoidal": k_fpl, "concentrated": k_force,
                                      "uniform_moment": k_force, "concentrated_moment": k_mom}[kind]
                            unit = {"uniform": labels["distributed_force"],
                                    "trapezoidal": labels["distributed_force"],
                                    "concentrated": labels["force"],
                                    "uniform_moment": labels["force"],
                                    "concentrated_moment": labels["moment"]}[kind]
                            extra = [f"{c}={rec[c] * (factor if c.startswith(('w', 'P', 'M')) else k_len):.6g}"
                                     for c, _ in self._LOAD_GETTERS[method][1]
                                     if c not in ("direction", first)]
                            records.append({"load_case": case, "entity_type": "member",
                                            "entity": member, "kind": kind,
                                            "direction": rec["direction"],
                                            "value": rec[first] * factor, "unit": unit,
                                            "detail": ", ".join(extra)})
                for plate in plates:
                    for code, p in self._element_pressures(plate):
                        records.append({"load_case": case, "entity_type": "plate", "entity": plate,
                                        "kind": "pressure",
                                        "direction": next((k for k, v in
                                                           PLATE_PRESSURE_DIRECTIONS.items()
                                                           if v == code), str(code)),
                                        "value": p * k_stress, "unit": stress_unit, "detail": ""})
            columns = ["value"]
            units = {"value": "see the unit column"}
            notes.append("Self-weight, hydrostatic (TRAP JT) element loads and floor/area loads are "
                         "not readable through OpenSTAAD 2025 and are not listed.")
            return records, columns, units, notes

        if name == "static_check":
            labels_f, labels_m = labels["force"], labels["moment"]
            self._budget(len(cases), f"{len(cases)} load cases")
            for case in cases:
                applied, reaction = self._static_check(case)
                plus = max(abs(a + r) for a, r in zip(applied, reaction))
                minus = max(abs(a - r) for a, r in zip(applied, reaction))
                # STAAD.Pro reports the reactions either with their own sign (they oppose the
                # load: residual = applied + reaction) or as the balancing load (residual =
                # applied - reaction). The smaller residual identifies the convention.
                sign = 1.0 if plus <= minus else -1.0
                residual = [a + sign * r for a, r in zip(applied, reaction)]
                force_scale = max(abs(v) for v in applied[:3]) or 1.0
                rec: dict[str, Any] = {"load_case": case}
                for i, comp in enumerate(("FX", "FY", "FZ", "MX", "MY", "MZ")):
                    k = k_force if i < 3 else k_mom
                    rec[f"applied_{comp}"] = applied[i] * k
                    rec[f"reaction_{comp}"] = reaction[i] * k
                    rec[f"residual_{comp}"] = residual[i] * k
                rec["residual_pct"] = 100.0 * max(abs(v) for v in residual[:3]) / force_scale
                rec["reaction_sign"] = "opposes the load" if sign > 0 else "balancing load"
                records.append(rec)
            columns = list(_RESULT_LOOKUP["static_check"].value_columns)
            units = {**{c: labels_f for c in columns if c[-2:] in ("FX", "FY", "FZ")},
                     **{c: labels_m for c in columns if c[-2:] in ("MX", "MY", "MZ")},
                     "residual_pct": "% of the largest applied force component"}
            notes.append("STAAD.Pro's statics check: applied loads and support reactions summed "
                         "about the origin in global axes. residual_pct is the largest force "
                         "residual over the largest applied force component; near zero means "
                         "the load case is in equilibrium. Moments are about the global origin.")
            return records, columns, units, notes

        if name == "member_displacements":
            members = self._select_entities(member_ids, self._beam_ids(), "member")
            count = int(options.get("stations") or 11)
            if not 2 <= count <= 101:
                raise ValidationError("stations must be 2 to 101 for member_displacements.")
            ratios = [i / (count - 1) for i in range(count)]
            self._budget(len(members) * len(cases) * (2 + 2 * len(ratios)),
                         f"{len(members)} members x {len(cases)} load cases x stations")
            has_abs = self._supports("Output", "GetIntermediateMemberAbsTransDisplacements")
            for member in members:
                length = self._member_length(member)
                for case in cases:
                    for end, label in ((0, "start"), (1, "end")):
                        d = self._six("Output", "GetNodeDisplacements",
                                      self._member_incidence(member)[end], int(case))
                        records.append({"member": member, "load_case": case, "position": label,
                                        "distance": (0.0 if end == 0 else length) * k_len,
                                        "DX": d[0] * k_len, "DY": d[1] * k_len,
                                        "DZ": d[2] * k_len, "RX": d[3], "RY": d[4], "RZ": d[5]})
                    for ratio in ratios:
                        rel = self._section_displacement("GetIntermediateMemberTransDisplacements",
                                                         member, ratio * length, case)
                        rec = {"member": member, "load_case": case,
                               "position": f"{ratio:.4g} L", "distance": ratio * length * k_len,
                               "local_dx": rel[0] * k_len, "local_dy": rel[1] * k_len,
                               "local_dz": rel[2] * k_len}
                        if has_abs is not False:
                            ab = self._section_displacement(
                                "GetIntermediateMemberAbsTransDisplacements", member,
                                ratio * length, case, optional=True)
                            if ab is not None:
                                rec.update({"abs_dx": ab[0] * k_len, "abs_dy": ab[1] * k_len,
                                            "abs_dz": ab[2] * k_len})
                        records.append(rec)
            columns = [c for c in _RESULT_LOOKUP["member_displacements"].value_columns
                       if any(c in r for r in records)]
            units = {**{c: labels["length"] for c in columns if c not in ("RX", "RY", "RZ")},
                     "RX": "rad", "RY": "rad", "RZ": "rad"}
            notes.append("Rows 'start' and 'end': displacements of the member's end nodes in "
                         "global axes (GetNodeDisplacements; on STAAD.Pro 2025 "
                         "GetMemberEndDisplacements returns no rotations and rounded "
                         "translations, so it is not used). Rows 'r L': section displacements "
                         "at that fraction of the length; local_* are STAAD.Pro's section "
                         "displacements relative to the member chord (local axes), abs_* its "
                         "absolute displacements. distance is from the member start.")
            return records, columns, units, notes

        if name == "plate_corner_forces":
            plates = self._select_entities(plate_ids, self._plate_ids(), "plate")
            wanted_nodes = set(node_ids or [])
            self._budget(len(plates) * len(cases) * 4, f"{len(plates)} plates x 4 corners x "
                                                        f"{len(cases)} load cases")
            for plate in plates:
                for corner, node in enumerate(self._plate_incidence(plate)):
                    if wanted_nodes and node not in wanted_nodes:
                        continue
                    for case in cases:
                        f = self._plate_corner(plate, node, case)
                        records.append({"plate": plate, "corner": corner + 1, "node": node,
                                        "load_case": case,
                                        "FX": f[0] * k_force, "FY": f[1] * k_force,
                                        "FZ": f[2] * k_force, "MX": f[3] * k_mom,
                                        "MY": f[4] * k_mom, "MZ": f[5] * k_mom})
            columns = list(_RESULT_LOOKUP["plate_corner_forces"].value_columns)
            units = {**{c: labels["force"] for c in ("FX", "FY", "FZ")},
                     **{c: labels["moment"] for c in ("MX", "MY", "MZ")}}
            notes.append("Nodal forces of each plate at its corner nodes, global axes (corner n "
                         "is the n-th node of the plate's incidence). They are forces and "
                         "moments at a node, not per unit width: at a support line they add up "
                         "to the reactions, and plate_line_resultants sums them along a line. "
                         "For moments per unit width use plate_forces (plate centres).")
            notes.extend(self._form_notes("GetPlateCornerForces"))
            return records, columns, units, notes

        if name == "plate_line_resultants":
            plates = self._select_entities(plate_ids, self._plate_ids(), "plate")
            if not plate_ids:
                raise ValidationError(
                    "plate_line_resultants needs the plates on one side of the line (filter "
                    "'plate').",
                    hint="Give the plates whose edges lie on the line, on one side of it, for "
                         "example the bottom row of a wall for its base line.")
            start, end = options.get("start_node"), options.get("end_node")
            if not start or not end or start == end:
                raise ValidationError("plate_line_resultants needs filters 'start_node' and "
                                      "'end_node' (two different nodes on the cut line).")
            known = set(self._node_ids())
            missing = [n for n in (start, end) if n not in known]
            if missing:
                raise ValidationError(f"Nodes {missing} do not exist.")
            a, b = self._node_xyz(start), self._node_xyz(end)
            line = math.dist(a, b)
            if line <= 0:
                raise ValidationError(f"start_node {start} and end_node {end} are at the same point; "
                                      "the line has no length.")
            axis = [(b[i] - a[i]) / line for i in range(3)]
            mid = [(a[i] + b[i]) / 2 for i in range(3)]
            tol = 1e-6 * line + 1e-9
            on_line: dict[int, list[float]] = {}
            pairs: list[tuple[int, int]] = []
            for plate in plates:
                for node in self._plate_incidence(plate):
                    if node not in on_line:
                        p = self._node_xyz(node)
                        rel = [p[i] - a[i] for i in range(3)]
                        t = sum(rel[i] * axis[i] for i in range(3))
                        off = math.sqrt(max(sum(r * r for r in rel) - t * t, 0.0))
                        on_line[node] = p if (off <= tol and -tol <= t <= line + tol) else []
                    if on_line[node]:
                        pairs.append((plate, node))
            if not pairs:
                raise ValidationError(
                    f"None of the given plates has a node on the line from node {start} to "
                    f"node {end}.",
                    hint="The line must run along plate edges (through their corner nodes).")
            nodes_used = sorted({n for _, n in pairs})
            self._budget(len(pairs) * len(cases), f"{len(pairs)} plate corners x "
                                                  f"{len(cases)} load cases")
            for case in cases:
                total = [0.0] * 6
                for plate, node in pairs:
                    f = self._plate_corner(plate, node, case)
                    r = [on_line[node][i] - mid[i] for i in range(3)]
                    total[0] += f[0]
                    total[1] += f[1]
                    total[2] += f[2]
                    total[3] += f[3] + r[1] * f[2] - r[2] * f[1]
                    total[4] += f[4] + r[2] * f[0] - r[0] * f[2]
                    total[5] += f[5] + r[0] * f[1] - r[1] * f[0]
                rec: dict[str, Any] = {"load_case": case, "line_length": line * k_len,
                                       "nodes_on_line": len(nodes_used)}
                for i, comp in enumerate(("FX", "FY", "FZ", "MX", "MY", "MZ")):
                    k = k_force if i < 3 else k_mom
                    rec[comp] = total[i] * k
                    rec[f"{comp}_per_length"] = total[i] * k / (line * k_len)
                m_line = sum(total[3 + i] * axis[i] for i in range(3)) * k_mom
                rec["M_about_line"] = m_line
                rec["M_about_line_per_length"] = m_line / (line * k_len)
                records.append(rec)
            columns = list(_RESULT_LOOKUP["plate_line_resultants"].value_columns)
            per = f"/{display.length}"
            units = {**{c: labels["force"] for c in ("FX", "FY", "FZ")},
                     **{c: labels["moment"] for c in ("MX", "MY", "MZ", "M_about_line")},
                     **{f"{c}_per_length": labels["force"] + per for c in ("FX", "FY", "FZ")},
                     **{f"{c}_per_length": labels["moment"] + per
                        for c in ("MX", "MY", "MZ", "M_about_line")},
                     "line_length": labels["length"], "nodes_on_line": "count"}
            notes.append(f"Sum of the nodal forces of {len(plates)} plates at the "
                         f"{len(nodes_used)} nodes on the line from node {start} to node {end} "
                         "(global axes; moments about the line's mid-point; M_about_line is "
                         "the component along the line, start to end). These are the forces "
                         "the listed plates exert on the line; the plates on the other side "
                         "give the same values with opposite signs. *_per_length divides by "
                         "the line length. Computed from GetPlateCornerForces because "
                         "GetResultantForceAlongLineForPlateList returns no values on "
                         "STAAD.Pro 2025 (functional probe, 7 Dec 2026).")
            uncovered = [n for n in (start, end) if n not in nodes_used]
            if uncovered:
                notes.append(f"CHECK THE SCOPE: the plates given have no corner at node(s) "
                             f"{uncovered}, an end of the line, so they may not cover its whole "
                             "length; the *_per_length values still divide by the full distance "
                             f"from node {start} to node {end}.")
            notes.extend(self._form_notes("GetPlateCornerForces"))
            return records, columns, units, notes

        raise ValidationError(f"Unknown result type {name}.")

    # ------------------------------------------------------------------ Phase 3B API calls
    # Several OpenSTAAD functions are documented only by name and type (no argument meanings),
    # so each is called in the forms it is known in; the first form that STAAD.Pro accepts is
    # remembered for the session and named in the answer's notes. live_test/api_function_probe.py
    # records which form works on a given build.
    def _api_form(self, method: str, forms: Sequence[tuple[str, Callable[[], Any]]],
                  accept: Callable[[Any], bool] | None = None) -> Any:
        cache = self._api_forms
        ordered = sorted(forms, key=lambda f: 0 if f[0] == cache.get(method) else 1)
        problems: list[str] = []
        for label, call in ordered:
            try:
                value = call()
            except (STAADNotRunningError, STAADBusyError, DryRunStop):
                # Busy says nothing about the argument form, and the call may have been started:
                # a write tried again in another form could be applied twice. A dry run's stop is
                # its answer, not a refused form.
                raise
            except STAADError as exc:
                problems.append(f"{label}: {exc.message}")
                continue
            if accept is not None and not accept(value):
                problems.append(f"{label}: STAAD.Pro returned no result")
                continue
            cache[method] = label
            return value
        raise UnsupportedError(
            f"STAAD.Pro did not accept {method} in any known argument form.",
            hint="Run live_test/run_api_function_probe.bat to record how this build answers it.",
            details={"forms_tried": problems[:6]})

    def _form_notes(self, method: str) -> list[str]:
        form = self._api_forms.get(method)
        return [f"{method} answered in the form {form}."] if form else []

    def _static_check(self, case: int) -> tuple[list[float], list[float]]:
        def call() -> tuple[list[float], list[float]]:
            applied, reaction = self._m.out_double_array(6), self._m.out_double_array(6)
            self._call("Output", "GetStaticCheckResult", int(case), applied.ref, reaction.ref)
            return [float(v) for v in applied.value], [float(v) for v in reaction.value]
        return self._api_form("GetStaticCheckResult", [("(case, applied[6], reactions[6])", call)])

    def _member_end_displacements(self, member: int, end: int, case: int) -> list[float]:
        return self._api_form("GetMemberEndDisplacements", [
            ("(member, end 0/1, case, displacements[6])",
             lambda: self._six("Output", "GetMemberEndDisplacements", int(member), int(end),
                               int(case)))])

    def _section_displacement(self, method: str, member: int, distance: float, case: int,
                              optional: bool = False) -> list[float] | None:
        """Section displacement at `distance` (base length units) from the member start.
        The 2025 probe showed the argument is a distance, not a ratio; only the first three
        outputs are translations."""
        def call() -> list[float]:
            out = self._m.out_double_array(6)
            self._call("Output", method, int(member), float(distance), int(case), out.ref)
            return [float(v) for v in out.value]
        try:
            return self._api_form(method, [("(member, distance in base units, case, "
                                            "displacements)", call)])
        except UnsupportedError:
            if optional:
                return None
            raise

    def _plate_corner(self, plate: int, node: int, case: int) -> list[float]:
        """Nodal forces (global FX..MZ, base units) of one plate at one of its corner nodes.
        STAAD.Pro 2025 takes the node number as the corner (functional probe, 7 Dec 2026);
        corner positions 0-4 answer DISP_E_TYPEMISMATCH."""
        def call() -> list[float]:
            out = self._m.out_double_array(6)
            self._call("Output", "GetPlateCornerForces", int(plate), int(node), int(case),
                       out.ref)
            return [float(v) for v in out.value]
        return self._api_form("GetPlateCornerForces", [
            ("(plate, corner node number, case, forces[6] global)", call)])

    def _all_loads(self, method: str, entity: int) -> list[dict[str, Any]]:
        """Every load of one kind on an entity in the active case, in base units."""
        getter, columns = self._LOAD_GETTERS[method]
        count = self._load_count(self._COUNTERS[method], entity)
        if not count:
            return []
        outs = [self._m.out_long_array(count) if kind == "code" else self._m.out_double_array(count)
                for _, kind in columns]
        if self._try("Load", getter, int(entity), *[o.ref for o in outs],
                     default=_MISSING) is _MISSING:
            return []
        rows = []
        for i in range(count):
            row: dict[str, Any] = {}
            for (name, kind), out in zip(columns, outs):
                value = out.value[i]
                row[name] = (next((k for k, v in MEMBER_DIRECTIONS.items() if v == int(value)),
                                  int(value)) if kind == "code" else float(value))
            rows.append(row)
        return rows

    # =========================================================================
    # Phase 4: analysis type and steel design (controlled .std edits)
    # =========================================================================
    # OpenSTAAD 2025 can add an analysis command but cannot remove or replace one, and has
    # no working calls for design parameter blocks. These operations edit the saved input
    # file through std_file.py, keep a backup, reload the model, check the entity counts are
    # unchanged and that STAAD.Pro kept the edit when it saved the file again; on any
    # failure the backup is restored.
    def _edit_marker(self) -> str:
        return os.path.splitext(self._model_path)[0] + ".mcp_std_edit"

    def _results_stale(self) -> bool:
        """True when the input file was edited by this server after the last analysis."""
        if not self._model_path:
            return False
        marker = self._edit_marker()
        anl = os.path.splitext(self._model_path)[0] + ".ANL"
        try:
            edited = os.path.getmtime(marker)
        except OSError:
            return False
        try:
            return os.path.getmtime(anl) < edited
        except OSError:
            return True

    def _read_std(self) -> tuple[str, str]:
        with open(self._model_path, "rb") as handle:
            raw = handle.read()
        newline = "\r\n" if b"\r\n" in raw else "\n"
        return raw.decode("latin-1"), newline

    def _write_std(self, text: str, newline: str) -> None:
        data = text.replace("\r\n", "\n").replace("\n", newline).encode("latin-1", "replace")
        # Write a sibling file and swap it in: a failed write (disk full, share lost) must never
        # leave a truncated model file.
        tmp = self._model_path + ".mcp.tmp"
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._model_path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass                             # swapped in already, or never created

    def _restore_std(self, backup: str, path: str) -> None:
        """Put the backup back over the input file, whole or not at all (as _write_std)."""
        tmp = path + ".mcp.tmp"
        try:
            shutil.copyfile(backup, tmp)
            os.replace(tmp, path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _reopen_model(self, while_closed: Callable[[], None] | None = None) -> None:
        """Close the active model, run ``while_closed`` (STAAD.Pro holds the open .std file
        locked against writing), and open it again."""
        path = self._model_path
        self._set_silent(True)
        try:
            self._call("Root", "CloseSTAADFile")
        finally:
            self._set_silent(False)
        failure: OSError | None = None
        if while_closed is not None:
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    while_closed()
                    break
                except PermissionError as exc:   # STAAD.Pro has not released the file yet
                    if time.monotonic() > deadline:
                        failure = exc
                        break
                    time.sleep(0.5)
                except OSError as exc:           # disk full, share lost: retrying will not help
                    failure = exc
                    break
        # Whatever happened to the file, the model is opened again before anything is raised.
        self._groups.clear()
        self._title_cache.clear()
        timeout = _env_float("STAAD_MCP_OPEN_TIMEOUT", 180.0, minimum=1.0)
        deadline = time.monotonic() + timeout
        # One request only: while STAAD.Pro shows its "errors/warnings found in input file"
        # question (silent mode does not suppress it), every further OpenSTAADFile adds an
        # "is already opened" notice on top of it.
        self._call("Root", "OpenSTAADFile", path)
        opened = ""
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                opened = self._read_model_path()
            except STAADNotRunningError:
                raise
            except STAADError:
                opened = ""
            if opened and _same_path(opened, path):
                break
        if not opened or not _same_path(opened, path):
            raise STAADCallError(
                f"STAAD.Pro did not reopen '{path}' within {timeout:.0f} s.",
                code="reload_blocked",
                hint="STAAD.Pro is probably asking whether to edit an input file with errors or "
                     "warnings. Answer No in STAAD.Pro, then open the model again with "
                     "open_or_save_model.")
        self._model_path = opened
        self._groups.clear()
        if failure is not None:
            raise failure

    def _guard_std_edit(self, action: str, confirmed: bool) -> bool:
        """The refusals of an input-file edit, made before anything is saved: no model, an
        analysis in progress, or results without the confirmation. Returns whether the model
        has results."""
        if not self._model_path:
            raise ValidationError("No model is open.")
        self._refuse_while_analyzing(action)
        had_results = self._results_available()
        if had_results and not confirmed:
            raise ConfirmationRequiredError(
                f"The model has analysis results and '{action}' changes its input file; the "
                "results will no longer match the model until the analysis is run again.",
                hint="Extract any results you still need, then repeat the call with "
                     "allow_unlock: true.",
                details={"results_available": True, "model_file": self._model_path})
        return had_results

    def _edit_std(self, action: str, transform: Callable[[str], tuple[str, dict[str, Any]]],
                  verify: Callable[[str], str | None], confirm_invalidate_results: bool
                  ) -> dict[str, Any]:
        """Apply ``transform`` to the saved input file with backup, reload and verification.

        ``transform(text) -> (new_text, info)``; ``verify(saved_text) -> problem or None`` is
        run on the file after STAAD.Pro has reloaded and saved it again."""
        import difflib
        import std_file
        had_results = self._guard_std_edit(action, confirm_invalidate_results)
        self._save_active()
        before_counts = self._counts()
        text, newline = self._read_std()
        try:
            new_text, info = transform(text)
        except std_file.StdEditError as exc:
            raise ValidationError(str(exc), hint="Edit this part of the input file in STAAD.Pro "
                                  "(or with the Phase 5 command tools) instead.") from None
        old_lines = text.replace("\r\n", "\n").split("\n")
        new_lines = new_text.replace("\r\n", "\n").split("\n")
        diff = [line for line in difflib.unified_diff(old_lines, new_lines, "before", "after",
                                                      n=1, lineterm="")][2:]
        if new_text.replace("\r\n", "\n").rstrip() == text.replace("\r\n", "\n").rstrip():
            return {"changed": False, "diff": [], **info,
                    "results_were_available": had_results, "results_invalidated": False}
        if self.dry_run:
            raise DryRunStop(
                f"Dry run: '{action}' would change the input file as shown in the diff, then reload the "
                "model; nothing was changed.",
                details={"complete": True, "diff": diff[:200], **info,
                         "results_would_be_invalidated": bool(had_results)})
        text_path = self._model_path
        backup = text_path + ".mcp.bak"
        shutil.copyfile(text_path, backup)
        problem: str | None = None
        blocked = False
        try:
            self._reopen_model(lambda: self._write_std(new_text, newline))
            after_counts = self._counts()
            geometry = ("nodes", "members", "plates", "solids", "supports")
            changed = {k: (before_counts[k], after_counts[k]) for k in geometry
                       if before_counts[k] != after_counts[k]}
            cases = ("primary_load_cases", "load_combinations")
            if None not in [before_counts[k] for k in cases] + [after_counts[k] for k in cases] \
                    and sum(before_counts[k] for k in cases) != sum(after_counts[k] for k in cases):
                changed["load_cases_total"] = (sum(before_counts[k] for k in cases),
                                               sum(after_counts[k] for k in cases))
            if changed:
                problem = f"entity counts changed on reload: {changed}"
            else:
                self._save_active()
                saved, _ = self._read_std()
                problem = verify(saved)
        except STAADError as exc:
            problem = f"reload failed: {exc}"
            blocked = exc.code == "reload_blocked"
        except OSError as exc:
            # _write_std swaps the new file in whole or not at all and _reopen_model opened the
            # model again, so the input file and the open model are as they were.
            raise STAADCallError(
                f"'{action}' was not made: the input file could not be written ({exc}). The model "
                "is open and unchanged.", details={"backup": backup}) from None
        if problem:
            target = text_path                       # one path for the backup, the restore and the messages
            reopened = restored = False
            restore_error = ""

            def put_back() -> None:
                nonlocal restored
                self._restore_std(backup, target)
                restored = True
            if blocked:                              # a blocked reload would block again
                try:
                    put_back()
                except OSError as exc:
                    restore_error = str(exc)
            else:
                try:
                    self._reopen_model(put_back)
                    reopened = True
                except (STAADError, OSError) as exc:
                    restore_error = str(exc)
            details = {"backup": backup, "diff": diff[:60], "reloaded": reopened,
                       "restored": restored, "model_file": target}
            if not restored:
                # Say so: the file on disk still holds the edit, whatever STAAD.Pro shows.
                raise STAADCallError(
                    f"'{action}' failed ({problem}) and the input file could NOT be restored "
                    f"({restore_error or 'the copy did not run'}): it still holds the edit.",
                    hint=f"Close the model in STAAD.Pro, copy '{backup}' over '{target}', and "
                         "open it again with open_or_save_model.", details=details)
            raise STAADCallError(
                f"'{action}' was undone: {problem}. The input file was restored from the backup"
                + ("." if reopened else "; open it again with open_or_save_model once "
                   "STAAD.Pro is free."), details=details)
        with open(self._edit_marker(), "w", encoding="utf-8") as handle:
            handle.write(f"{action} {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        return {"changed": True, "diff": diff[:200], "diff_truncated": len(diff) > 200,
                "backup_file": backup, **info, "counts": before_counts,
                "results_were_available": had_results,
                "results_invalidated": bool(had_results),
                "reloaded": True}

    def _case_number(self, case: Any) -> int:
        return int(self._resolve_cases([case], primary_only=True)[0])

    @_operation()
    def get_analysis_setup(self, save_first: bool = False) -> dict[str, Any]:
        """Analysis commands, modal settings, combinations and design blocks in the input file.

        A read: the file is read as last saved. ``save_first`` is for edit actions that save
        anyway (run_design with save_before_run)."""
        import std_file
        if save_first:
            self._refuse_while_analyzing("run_design")
            self._save_active()
        try:
            text, _ = self._read_std()
        except OSError as exc:
            raise ValidationError(f"The input file cannot be read: {exc}",
                                  hint="Save the model first (open_or_save_model).") from None
        info = std_file.describe(text)
        block = std_file.read_design_block(text)
        info["steel_design"] = None if block is None else {
            "code": block["code"] or block["code_line"], "command": block["command"],
            "members": block["command_target"],
            "parameters": [f"{p['parameter']} {p['value_text']} {p['target']}"
                           for p in block["parameters"]],
            "units_in_force": block.get("unit_line")}
        info["steel_codes"] = {
            "supported": {c: {"yield_parameter": y,
                              "parameters": sorted(std_file.CODE_PARAMETERS[c])}
                          for c, (_, y) in std_file.STEEL_CODES.items()},
            "default": std_file.DEFAULT_STEEL_CODE}
        info["results_stale"] = self._results_stale()
        info["model_file"] = self._model_path
        info["source"] = ("the input file as saved just now" if save_first and not self.dry_run else
                          "the input file as last saved; changes not yet saved in STAAD.Pro are "
                          "not in it")
        return info

    @_operation()
    def set_analysis_type(self, analysis: str, iterations: int = 10, delta: str = "small",
                          geometric_stiffness: bool = False, buckling_steps: int | None = None,
                          modes: int = 6, mass_case: Any = None,
                          combinations: str = "keep", clear_modal: bool = False,
                          print_option: str | None = None,
                          direct_method: str | None = None,
                          direct_options: dict[str, Any] | None = None,
                          direct_definition: dict[str, Any] | None = None,
                          units: str = "kN_m", route: str = "input_file",
                          confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Set the model's analysis: linear, pdelta, buckling, modal or direct (AISC 360
        Direct Analysis Method)."""
        import std_file
        kind = str(analysis).strip().lower().replace("-", "").replace("_", "")
        kind = {"pdelta": "pdelta", "linear": "linear", "static": "linear",
                "buckling": "buckling", "modal": "modal", "frequency": "modal",
                "direct": "direct", "directanalysis": "direct", "dam": "direct"}.get(kind)
        if kind is None:
            raise ValidationError("analysis must be linear, pdelta, buckling, modal or direct.")
        if combinations not in ("keep", "repeat_load"):
            raise ValidationError("combinations must be 'keep' or 'repeat_load'.")
        if route not in ("input_file", "api"):
            raise ValidationError("route must be 'input_file' or 'api'.")
        if kind == "pdelta" and not geometric_stiffness and not 1 <= int(iterations) <= 100:
            raise ValidationError("iterations must be 1 to 100.")
        if kind == "modal" and not 1 <= int(modes) <= 500:
            raise ValidationError("modes must be 1 to 500.")
        if print_option and print_option.upper() not in ("LOAD DATA", "STATICS CHECK",
                                                         "STATICS LOAD", "BOTH", "ALL"):
            raise ValidationError("print_option must be LOAD DATA, STATICS CHECK, STATICS LOAD, "
                                  "BOTH or ALL.")
        mass = None
        if kind == "modal":
            if mass_case is None:
                raise ValidationError(
                    "mass_case is required for a modal analysis.",
                    hint="Name a primary load case whose loads are the masses, applied in each "
                         "direction they should act (for example SELFWEIGHT X 1, Y 1, Z 1).")
            mass = self._case_number(mass_case)
        direct_block: list[str] | None = None
        unit_command = None
        if kind == "direct":
            direct_block = self._direct_table(direct_definition, units)
            unit_command = std_file.UNIT_COMMANDS[resolve_preset(units)[0]]
            allowed = {"tau_tolerance", "displacement_tolerance", "direct_iterations",
                       "reduced_ei", "pdelta_iterations", "tau_b_iterations"}
            unknown = set(direct_options or {}) - allowed
            if unknown:
                raise ValidationError(f"Unknown direct_options {sorted(unknown)}.",
                                      details={"allowed": sorted(allowed)})
        elif direct_definition or direct_options or direct_method:
            raise ValidationError("direct_method, direct_options and direct_definition apply to "
                                  "analysis='direct' only.")
        try:
            command = std_file.analysis_command(
                kind, iterations=int(iterations), delta=delta,
                geometric_stiffness=geometric_stiffness, buckling_steps=buckling_steps,
                print_option=print_option,
                direct={"method": direct_method, **(direct_options or {})})
        except std_file.StdEditError as exc:
            raise ValidationError(str(exc)) from None
        warnings: list[str] = []
        api_note: dict[str, Any] | None = None
        if route == "api":
            api_note = self._analysis_command_by_api(kind, iterations, delta, geometric_stiffness,
                                                     buckling_steps, print_option, combinations,
                                                     command, confirm_invalidate_results)
            if api_note.get("done"):
                result = api_note.pop("result")
                result.update({"analysis": kind, "route": "api", "api": api_note,
                               "warnings": warnings + api_note.pop("warnings", []),
                               "next_step": "run_analysis (the previous results, if any, are "
                                            "now outdated)."})
                return result
            warnings.append("The API route was not used: " + api_note["reason"] +
                            " The input-file route made the change instead.")

        def transform(text: str) -> tuple[str, dict[str, Any]]:
            info: dict[str, Any] = {"analysis_command": command}
            current = std_file.layout(text).analysis_commands
            if kind == "modal" and current and "BUCK" not in current[0].upper():
                old = None                       # modal runs with a linear or P-Delta analysis
                info["analysis_command"] = current[0]
            else:
                text, old = std_file.set_analysis(text, command)
            info["replaced"] = old
            if kind == "direct":
                text, old_table = std_file.set_direct_block(text, direct_block, unit_command)
                info["direct_analysis_definition"] = direct_block
                info["replaced_definition"] = old_table
            elif std_file.read_direct_block(text):
                warnings.append("The DEFINE DIRECT ANALYSIS table stays in the input file; "
                                "STAAD.Pro uses it only with PERFORM DIRECT ANALYSIS.")
            combos = std_file.combinations(text)
            if combinations == "repeat_load":
                text, done = std_file.combinations_to_repeat_loads(text)
                info["converted_to_repeat_load"] = done
            elif combos and kind in ("pdelta", "buckling", "direct"):
                warnings.append(
                    f"The model has {len(combos)} LOAD COMB cases. STAAD.Pro adds the results of "
                    "separately solved primary cases for these, which is not a second-order "
                    "result. Repeat with combinations='repeat_load' to solve each combination "
                    "as a REPEAT LOAD case.")
            if kind == "modal":
                text = std_file.set_modal(text, mass, int(modes))
                info["modal"] = {"mass_case": mass, "modes": int(modes)}
            elif clear_modal:
                text = std_file.set_modal(text, None, 0)
                info["modal"] = "removed"
            return text, info

        def verify(saved: str) -> str | None:
            desc = std_file.describe(saved)
            cmds = [c.upper().split() for c in desc["analysis_commands"]]
            want = command.upper().split()
            if kind == "modal":
                if not desc["modal"]["mass_requested"] or desc["modal"]["cut_off_modes"] != int(modes):
                    return "STAAD.Pro did not keep the modal settings"
                return None if cmds else "no analysis command after reload"
            if kind == "direct":
                if not cmds or cmds[0][:3] != ["PERFORM", "DIRECT", "ANALYSIS"]:
                    return f"STAAD.Pro saved the analysis command as {desc['analysis_commands']}"
                kept = [" ".join(x.upper().split()) for x in desc["direct_analysis_definition"] or []]
                wanted = [" ".join(x.upper().split()) for x in direct_block or []]
                if not kept:
                    return "STAAD.Pro did not keep the DEFINE DIRECT ANALYSIS table"
                lost = [x for x in wanted if x not in kept]
                if lost:
                    return f"STAAD.Pro dropped {lost} from the DEFINE DIRECT ANALYSIS table"
                return None
            if not cmds or cmds[0][:len(want) - (1 if kind == "pdelta" else 0)] != \
                    want[:len(want) - (1 if kind == "pdelta" else 0)]:
                return f"STAAD.Pro saved the analysis command as {desc['analysis_commands']}"
            if combinations == "repeat_load" and desc["load_combinations"]:
                return "LOAD COMB cases are still present after the conversion"
            return None

        result = self._edit_std("set_analysis_type", transform, verify, confirm_invalidate_results)
        if kind == "buckling":
            warnings.append("STAAD.Pro's buckling analysis gives a load factor per primary load "
                            "case and no member forces; read the factors with "
                            "get_buckling_factors after run_analysis.")
        if kind == "pdelta" and geometric_stiffness:
            warnings.append("STAAD.Pro recommends PDELTA KG only for mildly nonlinear cases; "
                            "for most frames use the iterative P-Delta (geometric_stiffness "
                            "false, 20-30 iterations).")
        if kind == "direct":
            saved_text, _ = self._read_std()
            strengths = std_file.material_strengths(saved_text)
            result["material_yield_strength"] = strengths
            missing = sorted(name for name, fy in strengths.items() if fy is None)
            if missing:
                warnings.append(
                    f"Materials {missing} have no STRENGTH FY: STAAD.Pro's Direct Analysis "
                    "uses Fy = 36 ksi (248 MPa) for their members. Set the designer's yield "
                    "strength in the material definition if that is not intended.")
            warnings.append("STAAD.Pro's Direct Analysis Method reduces the stiffness of the "
                            "members in the DEFINE DIRECT ANALYSIS table and iterates P-Delta; "
                            "the steel design that follows should use the same code (AISC 360).")
        result["analysis"] = kind
        result["route"] = "input_file"
        if api_note is not None:
            result["api"] = api_note
        result["warnings"] = warnings
        result["next_step"] = "run_analysis (the previous results, if any, are now outdated)."
        return result

    def _direct_table(self, definition: dict[str, Any] | None, units: str) -> list[str]:
        """The DEFINE DIRECT ANALYSIS table from the designer's entries (nothing defaulted)."""
        import std_file
        resolve_preset(units)
        if not isinstance(definition, dict) or not definition:
            raise ValidationError(
                "direct_definition is required for analysis='direct': the members whose "
                "stiffness STAAD.Pro reduces (flex / axial) and their yield stress (fyld).",
                hint="Example: {'flex': {'value': 1}, 'axial': {}}; members omitted = ALL. The "
                     "values come from the designer; the yield strength comes from the "
                     "material.")
        moved = [k for k in ("fyld", "notional_load_factor") if k in definition]
        if moved:
            raise ValidationError(
                f"direct_definition.{moved[0]} is not written: STAAD.Pro 2025 drops FYLD and "
                "NOTIONAL LOAD FACTOR from the DEFINE DIRECT ANALYSIS table when it reads the "
                "file (live test, 7 Dec 2026), and takes the yield strength from the material "
                "definition (36 ksi when the material gives none).",
                hint="Give flex and axial only. The yield strength belongs in the material "
                     "(STRENGTH FY in DEFINE MATERIAL, set in STAAD.Pro); notional loads go in "
                     "each load case as NOTIONAL LOAD. Both values come from the designer.")
        allowed = {"flex", "axial"}
        unknown = set(definition) - allowed
        if unknown:
            raise ValidationError(f"Unknown direct_definition entries {sorted(unknown)}.",
                                  details={"allowed": sorted(allowed)})
        beams = set(self._beam_ids())
        parts: dict[str, Any] = {}
        for key in ("flex", "axial"):
            entry = definition.get(key)
            if entry is None:
                continue
            if not isinstance(entry, dict):
                raise ValidationError(f"direct_definition.{key} must be an object "
                                      "({'value': ..., 'members': [...]}).")
            extra = set(entry) - ({"members"} if key == "axial" else {"value", "members"})
            if extra:
                raise ValidationError(f"direct_definition.{key} does not take {sorted(extra)}.")
            members = parse_id_list(entry.get("members"), "member") or None
            missing = sorted(set(members or []) - beams)
            if missing:
                raise ValidationError(f"Members {missing[:20]} do not exist.")
            item: dict[str, Any] = {"members": members}
            if key != "axial":
                value = entry.get("value")
                if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                        not math.isfinite(value) or value <= 0:
                    raise ValidationError(f"direct_definition.{key}.value must be a positive "
                                          "number.")
                item["value"] = float(value)
            parts[key] = item
        if not parts:
            raise ValidationError("direct_definition needs flex or axial.")
        return std_file.direct_block(flex=parts.get("flex"), axial=parts.get("axial"))

    def _analysis_command_by_api(self, kind: str, iterations: int, delta: str,
                                 geometric_stiffness: bool, buckling_steps: int | None,
                                 print_option: str | None, combinations: str, command: str,
                                 confirmed: bool) -> dict[str, Any]:
        """Replace the analysis command through Command.DeleteAllAnalysisCommands and the
        Perform* calls, then save and read the input file back. Returns {"done": False,
        "reason": ...} when this route cannot make the change, so the caller edits the file."""
        import std_file
        if kind in ("modal", "direct"):
            return {"done": False, "reason": f"OpenSTAAD has no call that writes a {kind} "
                                             "analysis as this server writes it."}
        if combinations == "repeat_load":
            return {"done": False, "reason": "converting LOAD COMB cases to REPEAT LOAD edits the "
                                             "input file."}
        if print_option:
            return {"done": False, "reason": "the PRINT option codes of the Perform* calls are "
                                             "undocumented."}
        if kind == "buckling" and not buckling_steps:
            return {"done": False, "reason": "PerformBucklingAnalysisEx needs a step count "
                                             "(buckling_steps)."}
        missing = [m for m in ("DeleteAllAnalysisCommands", {
            "linear": "PerformAnalysis", "pdelta": "PerformPDeltaAnalysisEx",
            "buckling": "PerformBucklingAnalysisEx"}[kind]) if self._supports("Command", m) is False]
        if missing:
            return {"done": False, "reason": f"this STAAD.Pro has no {', '.join(missing)}."}
        before = std_file.describe(self._read_std()[0])["analysis_commands"]
        if len(before) > 1:
            return {"done": False, "reason": f"the model has {len(before)} analysis commands."}
        had_results = self._guard_results("set_analysis_type", confirmed)
        self._set_silent(True)                   # an edit of an analysed model prompts otherwise
        try:
            self._call("Command", "DeleteAllAnalysisCommands")
            try:
                if kind == "linear":
                    self._call("Command", "PerformAnalysis", 0)
                elif kind == "pdelta":
                    self._call("Command", "PerformPDeltaAnalysisEx", int(iterations), 0,
                               1 if str(delta).lower() == "small" else 0,
                               1 if geometric_stiffness else 0)
                else:
                    self._call("Command", "PerformBucklingAnalysisEx", 0, int(buckling_steps), 0)
            except STAADNotRunningError:
                raise
            except STAADError as exc:
                # The old command is gone and the new one was not written: the model must not
                # be left without an analysis command, so the input-file route writes it.
                return {"done": False, "reason": "DeleteAllAnalysisCommands removed the analysis "
                                                 f"command and the call that writes the new one "
                                                 f"failed ({exc.message})."}
        finally:
            self._set_silent(False)
        saved = self._save_active()
        after = std_file.describe(self._read_std()[0])["analysis_commands"]
        want = command.upper().split()
        trim = 1 if kind == "pdelta" else 0
        got = after[0].upper().split() if len(after) == 1 else []
        if not got or got[:len(want) - trim] != want[:len(want) - trim]:
            return {"done": False, "reason": f"STAAD.Pro wrote {after or 'no analysis command'} "
                                             f"for {command}.", "written": after}
        result = {"changed": True, "analysis_command": after[0],
                  "replaced": before[0] if before else None, "saved": saved}
        result.update(self._finish_write(had_results, []))
        return {"done": True, "result": result, "calls": [
            "Command.DeleteAllAnalysisCommands",
            {"linear": "Command.PerformAnalysis", "pdelta": "Command.PerformPDeltaAnalysisEx",
             "buckling": "Command.PerformBucklingAnalysisEx"}[kind]]}

    @_operation()
    def define_steel_design(self, code: str | None = None,
                            parameters: Sequence[dict[str, Any]] | None = None,
                            command: str | None = None, members: Sequence[Any] | None = None,
                            units: str = "kN_m", keep_existing_parameters: bool = True,
                            replace_existing: bool = True,
                            confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Write or switch the steel design block (code, parameters, CHECK CODE or SELECT)
        after the analysis command. STAAD.Pro's own design engine runs it during the analysis.

        code None keeps the code of the model's current design block, or uses AISC 360-16 if
        it has none. With keep_existing_parameters, the current block's parameters, members and
        command carry over to the new code: the yield stress is renamed (FYLD <-> PY), and
        parameters the new code does not take are dropped and listed."""
        import std_file
        preset_name, preset = resolve_preset(units)
        # refused before the save below: a call that is going to be refused (an analysis running, results
        # without allow_unlock) must not write the user's unsaved changes to disk first
        self._guard_std_edit("set_design_settings", confirm_invalidate_results)
        self._save_active()
        current_text, _ = self._read_std()
        existing = std_file.read_design_block(current_text)
        if code is None:
            if existing and existing.get("code"):
                canonical, code_source = existing["code"], "kept from the model"
            elif existing and existing.get("code_line"):
                raise ValidationError(
                    f"The model's design block uses '{existing['code_line']}', which this server "
                    "does not edit.", hint="Name the code to replace it with.",
                    details={"supported_codes": list(std_file.STEEL_CODES)})
            else:
                canonical, code_source = std_file.DEFAULT_STEEL_CODE, "default"
        else:
            try:
                canonical = std_file.steel_code(code)
            except std_file.StdEditError as exc:
                raise ValidationError(str(exc), details={
                    "supported_codes": list(std_file.STEEL_CODES)}) from None
            code_source = "requested"
        all_members = set(self._beam_ids())

        def member_list(spec: Any, label: str) -> list[int] | None:
            if spec in (None, "", "ALL", "all", []):
                return None
            ids: list[int] = []
            for item in (spec if isinstance(spec, (list, tuple)) else [spec]):
                if isinstance(item, str) and not re.fullmatch(r"[\d\s,\-]+(TO[\d\s]+)?", item.upper()):
                    found = self._group_entities(self._group_label(item))
                    if not found:
                        raise ValidationError(f"{label}: group '{item}' is empty or does not exist.")
                    ids += found
                else:
                    ids += parse_id_list([item], "member id")
            missing = sorted(set(ids) - all_members)
            if missing:
                raise ValidationError(f"{label}: members {missing[:20]} are not in the model.")
            return sorted(set(ids))

        # ---- parameters given in this call (in `units`)
        given = []
        for item in parameters or []:
            if not isinstance(item, dict) or "parameter" not in item or "value" not in item:
                raise ValidationError("Each parameter needs 'parameter' and 'value' (and optional "
                                      "'members': ids or group names).")
            name = str(item["parameter"]).upper()
            if name not in std_file.CODE_PARAMETERS[canonical]:
                hint = None
                if name in ("FYLD", "PY") and std_file.STEEL_CODES[canonical][1] != name:
                    hint = (f"{canonical} takes the yield (design) strength as "
                            f"{std_file.STEEL_CODES[canonical][1]}.")
                raise ValidationError(
                    f"Design parameter '{name}' is not on the allowlist for {canonical}.",
                    hint=hint, details={"allowed": sorted(std_file.CODE_PARAMETERS[canonical])})
            value = item["value"]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValidationError(f"{name}: value must be a number.")
            if std_file.STEEL_PARAMETERS[name] in ("stress", "length") and value <= 0:
                raise ValidationError(f"{name} must be positive.")
            given.append({"parameter": name, "value": float(value),
                          "members": member_list(item.get("members"), name)})

        # ---- carry the current block over
        carried: list[dict] = []
        carry_report: dict[str, Any] = {}
        command_target = None
        unit_line = None
        if existing and keep_existing_parameters and replace_existing:
            if existing.get("code") is None and existing.get("code_line"):
                raise ValidationError(
                    f"The model's design block uses '{existing['code_line']}', which this server "
                    "does not carry over.",
                    hint="Repeat with keep_existing_parameters=false to replace it.")
            kept, renamed, dropped = std_file.carry_parameters(
                existing["parameters"], existing.get("code"), canonical)
            carried = kept + renamed
            carry_report = {"from_code": existing.get("code"),
                            "kept": [f"{p['parameter']} {p['value_text']} {p['target']}" for p in kept],
                            "renamed": [f"{p['renamed_from']} -> {p['parameter']} {p['value_text']} "
                                        f"{p['target']}" for p in renamed],
                            "dropped": dropped}
            if command is None and existing.get("command"):
                command = existing["command"]
            if members is None:
                # "omit members to keep the current ones" holds when the command changes too: a switch from
                # CHECK CODE to SELECT must not widen the members it applies to (members=[] asks for all)
                command_target = existing.get("command_target")
            unit_line = existing.get("unit_line")
        command = command or "check_code"
        targets = member_list(members, "members")

        # Carried lines keep the units in force in the file; new values are converted to them.
        write_units: str | None = preset_name
        if carried:
            write_units = None
            factors = std_file.unit_factors(unit_line) if unit_line else None
            if given and factors is None:
                raise ValidationError(
                    "The current design block's units cannot be read, so new values cannot be "
                    "added to the carried-over parameters.",
                    hint="Repeat with keep_existing_parameters=false and give every parameter.")
            for item in given:
                kind = std_file.STEEL_PARAMETERS[item["parameter"]]
                if kind == "length":
                    item["value"] *= preset.metres_per_length / factors[0]
                elif kind == "stress":
                    item["value"] *= (preset.kn_per_force / preset.metres_per_length ** 2) / \
                        (factors[1] / factors[0] ** 2)
        def same(a: dict, b: dict) -> bool:
            target = "ALL" if not b.get("members") else "MEMB " + std_file.compact_ids(b["members"])
            return a["parameter"] == b["parameter"] and \
                a["target"].upper().replace(" ", "") == target.upper().replace(" ", "")
        carried = [c for c in carried if not any(same(c, g) for g in given)]
        assignments = carried + given

        warnings: list[str] = []
        yield_name = std_file.STEEL_CODES[canonical][1]
        if yield_name not in {a["parameter"] for a in assignments}:
            warnings.append(f"No {yield_name} given: STAAD.Pro uses the code's default yield "
                            "stress (36 ksi for AISC, S235 for EN 1993-1-1), which may not be "
                            "your steel grade.")
        if carry_report.get("dropped"):
            warnings.append(f"{canonical} does not take {', '.join(carry_report['dropped'])}; those "
                            "lines were dropped. Set the equivalent parameters of the new code if "
                            "they matter (for example the unbraced lengths).")
        block = std_file.design_block(canonical, write_units, assignments, command, targets,
                                      command_target=command_target)

        def transform(text: str) -> tuple[str, dict[str, Any]]:
            new, removed = std_file.set_design_block(text, block, replace_existing)
            return new, {"design_block": block, "earlier_blocks_removed": removed}

        def verify(saved: str) -> str | None:
            blocks = std_file.describe(saved)["design_blocks"]
            if not any(b.get("code_name") == canonical for b in blocks):
                return f"STAAD.Pro did not keep the design block (found {blocks})"
            return None

        result = self._edit_std("set_design_settings", transform, verify,
                                confirm_invalidate_results)
        result.update({"code": canonical, "code_source": code_source, "command": command,
                       "units": preset_name if write_units else unit_line,
                       "carried_over": carry_report or None, "warnings": warnings,
                       "design_engine": "STAAD.Pro (runs during run_analysis)",
                       "next_step": "run_design (or run_analysis), then get_design_results."})
        return result

    # ---------------------------------------------------------------- Phase 4 results
    def _anl_text(self) -> str:
        if not self._results_available():
            raise ResultsNotAvailableError(
                "The model has no current analysis results"
                + (" (its input was edited after the last analysis)" if self._results_stale()
                   else "") + ".",
                hint="Run run_analysis first.")
        anl = os.path.splitext(self._model_path)[0] + ".ANL"
        try:
            with open(anl, "r", encoding="latin-1", errors="ignore") as handle:
                return handle.read()
        except OSError:
            raise ResultsNotAvailableError(f"The output file {anl} cannot be read.") from None

    @_operation()
    def steel_design_results(self, members: Sequence[Any] | None = None,
                             units: str = "kN_m", ratio_limit: float = 0.9,
                             max_api_checks: int = 2000) -> dict[str, Any]:
        """Governing steel design result per member: ratio, PASS/FAIL, clause, load case,
        forces. Clause, load case and forces come from the .ANL output (OpenSTAAD has no
        getter for them); the ratio is cross-checked with Output.GetMemberSteelDesignRatio."""
        import anl_reader
        preset_name, preset = resolve_preset(units)
        text = self._anl_text()
        parsed = anl_reader.parse_steel_design(text)
        rows = parsed["members"]
        if not rows:
            raise ResultsNotAvailableError(
                "The output file has no steel design results.",
                hint="Define a code check with set_design_settings, then run_design.")
        wanted = None
        if members:
            wanted = set(parse_id_list(list(members), "member id"))
        records = []
        mismatches = []
        api_checked = 0
        api_state: dict[str, Any] = {}
        for member in sorted(rows):
            if wanted is not None and member not in wanted:
                continue
            row = dict(rows[member])
            factors = anl_reader.design_unit_factors(row.pop("units", None))
            if factors:
                kn, m = factors
                for col in ("FX", "FY", "FZ"):
                    if col in row:
                        row[col] = float(f"{row[col] * kn / preset.kn_per_force:.6g}")
                for col in ("MX", "MY", "MZ"):
                    if col in row:
                        row[col] = float(f"{row[col] * kn * m / (preset.kn_per_force * preset.metres_per_length):.6g}")
                if "location" in row:
                    row["location"] = float(f"{row['location'] * m / preset.metres_per_length:.6g}")
            row["ratio_report"] = row.pop("ratio")
            row.pop("flagged", None)
            ratio = None
            within_cap = api_checked < max_api_checks
            if within_cap:
                api_checked += 1
                out = self._m.out_double()
                rc = self._try("Output", "GetMemberSteelDesignRatio", int(member), out.ref)
                if rc not in (None, 0, False) and out.value is not None and out.value >= 0:
                    ratio = float(out.value)
            row["ratio"] = float(f"{ratio:.6g}") if ratio is not None else row["ratio_report"]
            row["ratio_source"] = "OpenSTAAD" if ratio is not None else "output file"
            if within_cap and api_state.get("results") is not False:
                api = self._design_results_by_api(member, row["ratio_report"], api_state)
                if api:
                    row["api_check"] = api
            if within_cap and api_state.get("section") is not False:
                name = self._design_section_name(member, api_state)
                if name:
                    row["design_section"] = name
            if ratio is not None and abs(ratio - row["ratio_report"]) > 0.0006:
                mismatches.append({"member": member, "openstaad": ratio,
                                   "output_file": row["ratio_report"]})
            records.append(row)
        if wanted is not None:
            missing = sorted(wanted - set(rows))
        else:
            missing = []
        api_mismatches = [{"member": r["member"], "output_file": r["ratio_report"],
                           "api_values": r["api_check"]["numbers"]}
                          for r in records if r.get("api_check", {}).get("ratio_found") is False]
        return {"result_type": "steel_design", "records": records, "codes": parsed["codes"],
                "units": preset_name, "ratio_limit": ratio_limit, "mismatches": mismatches,
                "api_design_results": ("used" if api_state.get("results") else
                                       "not available in this STAAD.Pro" if
                                       api_state.get("results") is False else "not checked"),
                "api_mismatches": api_mismatches,
                "members_without_design": missing,
                "output_file": os.path.splitext(self._model_path)[0] + ".ANL",
                "model_file": self._model_path}

    def _design_results_by_api(self, member: int, ratio_report: float,
                               state: dict[str, Any]) -> dict[str, Any] | None:
        """Output.GetMemberSteelDesignResults for one member, as a cross-check of the output
        file. Its ten outputs are documented by type only (text, text, number, number, whole
        number, number, text, text, numbers, number), so they are returned as found and the ratio
        the output file reports is looked for among the numbers."""
        def call() -> list[Any]:
            outs = [self._m.out_bstr(), self._m.out_bstr(), self._m.out_double(),
                    self._m.out_double(), self._m.out_long(), self._m.out_double(),
                    self._m.out_bstr(), self._m.out_bstr(), self._m.out_double_array(12),
                    self._m.out_double()]
            self._call("Output", "GetMemberSteelDesignResults", int(member), *[o.ref for o in outs])
            return [o.value for o in outs]
        try:
            values = self._api_form("GetMemberSteelDesignResults",
                                    [("(member, 10 outputs)", call)])
        except UnsupportedError:
            # One member without an answer is skipped; three in a row before any answer means
            # this STAAD.Pro does not offer it, and the remaining members are not asked.
            if not state.get("results"):
                state["result_failures"] = state.get("result_failures", 0) + 1
                if state["result_failures"] >= 3:
                    state["results"] = False
            return None
        state["results"] = True
        numbers = [float(v) for v in values if isinstance(v, (int, float)) and not
                   isinstance(v, bool)]
        texts = [str(v).strip() for v in values if isinstance(v, str) and str(v).strip()]
        return {"numbers": [float(f"{v:.6g}") for v in numbers],
                "texts": texts,
                "forces": [float(f"{v:.6g}") for v in (values[8] or [])],
                "ratio_found": any(abs(v - ratio_report) <= 0.0006 for v in numbers)}

    def _design_section_name(self, member: int, state: dict[str, Any]) -> str | None:
        """The section STAAD.Pro's design chose or checked (Output.GetMemberDesignSectionName)."""
        def as_return() -> str:
            value = self._call("Output", "GetMemberDesignSectionName", int(member))
            if not isinstance(value, str):
                raise STAADCallError("GetMemberDesignSectionName returned no text.")
            return value

        def as_output() -> str:
            name = self._m.out_bstr()
            self._call("Output", "GetMemberDesignSectionName", int(member), name.ref)
            return name.value
        try:
            name = self._api_form("GetMemberDesignSectionName",
                                  [("(member) -> text", as_return), ("(member, name out)", as_output)])
        except UnsupportedError:
            if not state.get("section"):
                state["section_failures"] = state.get("section_failures", 0) + 1
                if state["section_failures"] >= 3:
                    state["section"] = False
            return None
        state["section"] = True
        return str(name).strip() or None

    @_operation()
    def buckling_factors(self) -> dict[str, Any]:
        """Buckling load factors per load case from the .ANL output."""
        import anl_reader
        text = self._anl_text()
        cases = anl_reader.parse_buckling(text)
        errors = anl_reader.analysis_errors(text)
        if not cases:
            raise ResultsNotAvailableError(
                "The output file has no buckling results.",
                hint="Set the analysis with set_analysis_type(analysis='buckling') and run it.",
                details={"errors": errors})
        for case in cases:
            case["load_case_title"] = self._case_title(case["load_case"])
        return {"cases": cases, "errors": errors,
                "output_file": os.path.splitext(self._model_path)[0] + ".ANL",
                "model_file": self._model_path}

    # ---------------------------------------------------------------- Phase 5: the input file
    JOB_FIELDS = ("job_name", "client", "engineer", "engineer_date", "job_number", "revision",
                  "part", "reference", "checker", "checker_date", "approver", "approval_date",
                  "comments")

    @_operation()
    def read_input_file(self, block: str | None = None, occurrence: int = 1,
                        start_line: int | None = None, max_lines: int = 200) -> dict[str, Any]:
        """The input file as last saved: its outline (block, first line, length), one block's
        lines, or lines from start_line. A read: nothing is saved."""
        import std_file
        try:
            text, _ = self._read_std()
        except OSError as exc:
            raise ValidationError(f"The input file cannot be read: {exc}",
                                  hint="Save the model first (open_or_save_model).") from None
        lines = text.replace("\r\n", "\n").split("\n")
        max_lines = max(1, min(int(max_lines), 2000))
        out: dict[str, Any] = {"model_file": self._model_path, "total_lines": len(lines),
                               "source": "the input file as last saved"}
        if block:
            try:
                first, body = std_file.block_lines(text, block, int(occurrence))
            except std_file.StdEditError as exc:
                raise ValidationError(str(exc), hint="read_input_file without 'block' lists "
                                      "the blocks.") from None
            out.update({"block": " ".join(block.upper().split()), "first_line": first,
                        "lines": body[:max_lines], "truncated": len(body) > max_lines})
            return out
        if start_line:
            i = max(1, int(start_line))
            body = lines[i - 1:i - 1 + max_lines]
            out.update({"first_line": i, "lines": body,
                        "truncated": i - 1 + max_lines < len(lines)})
            return out
        rows = std_file.outline(text)
        out.update({"blocks": rows[:max_lines], "truncated": len(rows) > max_lines})
        return out

    @_operation()
    def apply_std_commands(self, operation: str, lines: Sequence[str] | None = None,
                           load_case: Any = None, block: str | None = None,
                           occurrence: int = 1, units: str | None = None,
                           confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Write commands OpenSTAAD has no call for into the input file, within an allowlist
        (wind / seismic / snow definitions, the loading items that use them, the concrete
        design block), with backup, reload, every written line read back, and restore on
        failure. The text is the designer's; nothing is filled in by the server."""
        import std_file
        op = str(operation or "").strip().lower()
        allowed = ("add_definition", "replace_definition", "add_to_load_case",
                   "set_concrete_design", "remove_block")
        if op not in allowed:
            raise ValidationError(f"Unknown operation '{operation}'.",
                                  details={"operations": list(allowed)})
        if isinstance(lines, str):
            lines = lines.replace("\r\n", "\n").split("\n")
        unit_command = None
        if units:
            unit_command = std_file.UNIT_COMMANDS[resolve_preset(units)[0]]
        if op != "remove_block" and not lines:
            raise ValidationError("lines is required: the STAAD commands to write, one "
                                  "statement per line, values from the designer.")
        if op in ("add_definition", "replace_definition", "set_concrete_design") and \
                not units and any(re.search(r"\d", x or "") for x in lines or []):
            raise ValidationError(
                "units is required: the numbers in these lines are read in the units of the "
                "UNIT line in force, so state them (kN_m, kN_mm, MT_m, kip_ft or kip_in).")
        case = None
        if op == "add_to_load_case":
            if load_case is None:
                raise ValidationError("load_case is required for add_to_load_case.")
            case = self._case_number(load_case)
        written: list[str] = []

        def transform(text: str) -> tuple[str, dict[str, Any]]:
            if op in ("add_definition", "replace_definition"):
                new, info = std_file.add_definition(text, lines or [], unit_command,
                                                    replace=op == "replace_definition")
            elif op == "add_to_load_case":
                new, info = std_file.add_to_load_case(text, case, lines or [], unit_command)
            elif op == "set_concrete_design":
                new, info = std_file.set_concrete_design(text, lines or [], unit_command)
            else:
                if not block:
                    raise std_file.StdEditError("block is required for remove_block (a name "
                                                "from read_input_file's outline).")
                new, info = std_file.remove_block(text, block, int(occurrence))
            written[:] = info.get("written") or []
            info["operation"] = op
            if unit_command:
                info["units"] = unit_command
            return new, info

        def verify(saved: str) -> str | None:
            lost = std_file.lines_kept(saved, written)
            if lost:
                return f"STAAD.Pro did not keep {lost[:5]}"
            return None

        result = self._edit_std("apply_std_commands", transform, verify,
                                confirm_invalidate_results)
        result["next_step"] = ("run_analysis; STAAD.Pro reads these commands only when it "
                               "analyses the model.")
        return result

    @_operation(silent=True)
    def set_job_info(self, fields: dict[str, Any],
                     confirm_invalidate_results: bool = False) -> dict[str, Any]:
        """Job information (Root.SetFullJobInfo): fields not given keep their current text."""
        if not isinstance(fields, dict) or not fields:
            raise ValidationError("fields is required, for example {'job_name': ..., "
                                  "'engineer': ...}.", details={"fields": list(self.JOB_FIELDS)})
        unknown = sorted(set(fields) - set(self.JOB_FIELDS))
        if unknown:
            raise ValidationError(f"Unknown job info fields {unknown}.",
                                  details={"fields": list(self.JOB_FIELDS)})
        clean = {k: _one_line(v, k) for k, v in fields.items()}
        too_long = [k for k, v in clean.items() if len(v) > 70]
        if too_long:
            raise ValidationError(f"Fields {too_long} are longer than 70 characters (the input "
                                  "file is 79 wide).")
        # STAAD.Pro treats a job information change as a change to the model (it asks to delete
        # the result files), so this is guarded like every other edit: no change while an
        # analysis runs, confirmation on a model with results, and the reload watched.
        had_results = self._guard_results("set_job_info", confirm_invalidate_results)

        def read() -> dict[str, str]:
            outs = [self._m.out_bstr() for _ in self.JOB_FIELDS]
            self._call("Root", "GetFullJobInfo", *[o.ref for o in outs])
            return {k: str(o.value or "") for k, o in zip(self.JOB_FIELDS, outs)}
        before = read()
        after_wanted = {**before, **clean}
        if self.dry_run:
            raise DryRunStop("Dry run: set_job_info would write the job information shown; "
                             "nothing was changed.",
                             details={"complete": True, "before": before, "after": after_wanted})
        self._call("Root", "SetFullJobInfo", *[after_wanted[k] for k in self.JOB_FIELDS])
        after = read()
        mismatch = {k: after[k] for k in clean if after[k] != clean[k]}
        if mismatch:
            raise STAADCallError(f"STAAD.Pro did not keep job information {mismatch}.",
                                 details={"before": before, "after": after})
        return {"changed": sorted(k for k in clean if before[k] != clean[k]),
                "job_info": after, "previous": before,
                "results_were_available": had_results,
                "results_invalidated": bool(had_results), "model_saved": False,
                "note": "Saved with the model (open_or_save_model save or run_analysis); it is "
                        "written as the START JOB INFORMATION block of the input file."}

    # ---------------------------------------------------------------- Phase 5: pictures
    #: View.SetDiagramMode codes on STAAD.Pro 2025 (functional probe round 4, 7 Dec 2026,
    #: read from the caption STAAD.Pro draws in each picture).
    DIAGRAMS = {"loads": 0, "displacement": 1, "bending_y": 2, "bending_z": 3, "shear_y": 4,
                "shear_z": 5, "axial": 6, "rendered": 9, "sections": 10, "beam_stress": 11,
                "mode_shape": 22}
    RESULT_DIAGRAMS = {"displacement", "bending_y", "bending_z", "shear_y", "shear_z", "axial",
                       "beam_stress", "mode_shape"}
    VIEWS = {"isometric": "ShowIsometric", "front": "ShowFront", "back": "ShowBack",
             "left": "ShowLeft", "right": "ShowRight", "top": "ShowPlan", "plan": "ShowPlan",
             "bottom": "ShowBottom"}
    IMAGE_FORMATS = {"bmp": 0, "jpg": 1, "tga": 2, "tif": 3}

    @_operation()
    def capture_view(self, view: str = "isometric", show: Sequence[str] | None = None,
                     load_case: Any = None, image_format: str = "jpg",
                     file_name: str | None = None, scale_factor: float = 1.0) -> dict[str, Any]:
        """Export a picture of the model window (View.ExportView): a view direction, the
        diagrams to show (loads of the active case, displacement, forces, rendered sections),
        and the load case they show. The STAAD.Pro window must not be minimised; the workflow
        mode is never changed (other workflows open dialogs)."""
        import safety
        key = str(view or "isometric").strip().lower()
        if key not in self.VIEWS:
            raise ValidationError(f"Unknown view '{view}'.", details={"views": list(self.VIEWS)})
        wanted = [str(x).strip().lower() for x in (show or [])]
        unknown = [x for x in wanted if x not in self.DIAGRAMS]
        if unknown:
            raise ValidationError(f"Unknown diagrams {unknown}.",
                                  details={"show": list(self.DIAGRAMS)})
        fmt = str(image_format or "jpg").strip().lower().lstrip(".")
        if fmt not in self.IMAGE_FORMATS:
            raise ValidationError(f"Unknown image_format '{image_format}'.",
                                  details={"formats": list(self.IMAGE_FORMATS)})
        if set(wanted) & self.RESULT_DIAGRAMS and not self._results_available():
            raise ValidationError("Result diagrams need analysis results; run_analysis first.",
                                  details={"asked": sorted(set(wanted) & self.RESULT_DIAGRAMS)})
        try:
            factor = float(scale_factor)
        except (TypeError, ValueError):
            raise ValidationError("scale_factor must be a number.") from None
        if not math.isfinite(factor) or not 0.01 <= factor <= 1000:
            raise ValidationError("scale_factor must be between 0.01 and 1000 (1 = STAAD.Pro's "
                                  "own diagram scales).")
        case = None
        if load_case is not None:
            case = int(self._resolve_cases([load_case])[0])
        if self.dry_run:
            raise DryRunStop("Dry run: capture_view would export the picture described; "
                             "nothing was written.", details={"complete": True})
        folder = safety.output_root() / "views"
        folder.mkdir(parents=True, exist_ok=True)
        model_stem = os.path.splitext(os.path.basename(self._model_path or "model"))[0]
        stem = safety.safe_stem(file_name or f"{model_stem}_{key}"
                                f"{'_' + '_'.join(wanted) if wanted else ''}"
                                f"{'_lc' + str(case) if case else ''}") + "_" + safety.stamp()
        # the model window: the first window whose title is not a table
        count = int(self._try("View", "GetWindowCount", default=0) or 0)
        window = None
        for i in range(1, count + 1):
            title = str(self._try("View", "GetWindowTitle", i, default="") or "")
            if title and title.strip().lower() not in ("nodes", "beams", "plates", "solids"):
                window = (i, title)
                break
        if window:
            self._try("View", "SetActiveWindow", window[0])
        if case is not None:
            self._try("Load", "SetLoadActive", case)
        original_scales: list[float] | None = None
        switched_on: list[str] = []
        settle = _env_float("STAAD_MCP_VIEW_SETTLE", 1.0)
        target = folder / f"{stem}.{fmt}"
        sizes: list[int] = []
        try:
            # every change to the window is made inside the try: a view call that fails part-way
            # still gets the scales and the diagrams it switched on put back
            self._call("View", self.VIEWS[key])
            for name, code in self.DIAGRAMS.items():
                if name not in wanted:
                    self._try("View", "SetDiagramMode", code, False, False)
            for name in wanted:
                self._call("View", "SetDiagramMode", self.DIAGRAMS[name], True, False)
                switched_on.append(name)
            if factor != 1.0:
                # View.GetScaleValues / SetScaleValues (probe 5): STAAD.Pro's diagram scales are
                # "value per drawing unit", so dividing them by the factor draws the diagrams larger
                count_s = int(self._try("View", "GetScaleCount", default=0) or 0)
                if count_s:
                    out = self._m.out_double_array(count_s)
                    self._call("View", "GetScaleValues", out.ref)
                    original_scales = [float(v) for v in out.value]
                    self._call("View", "SetScaleValues",
                               self._m.double_array([v / factor for v in original_scales]))
            self._call("View", "ZoomExtentsMainView")
            self._call("View", "RefreshView")
            for attempt in range(4):
                time.sleep(settle if attempt == 0 else 0.6)
                rc = self._call("View", "ExportView", str(folder) + os.sep, stem,
                                self.IMAGE_FORMATS[fmt], True)
                if rc is not None and not isinstance(rc, bool) and int(rc) < 0:
                    raise STAADCallError(f"View.ExportView answered {rc}: the active window "
                                         "is not a model view.",
                                         hint="Show the model window in STAAD.Pro (not a table "
                                              "or report) and repeat.")
                size = target.stat().st_size if target.is_file() else 0
                sizes.append(size)
                if size and len(sizes) >= 2 and sizes[-1] == sizes[-2]:
                    break
        finally:
            if original_scales is not None:
                self._try("View", "SetScaleValues", self._m.double_array(original_scales))
            for name in switched_on:                 # leave the window as it was
                self._try("View", "SetDiagramMode", self.DIAGRAMS[name], False, True)
        if not target.is_file():
            raise STAADCallError("STAAD.Pro wrote no picture.",
                                 hint="Make sure the STAAD.Pro window is not minimised.")
        stable = len(sizes) >= 2 and sizes[-1] == sizes[-2]
        return {"image_file": str(target), "bytes": target.stat().st_size, "format": fmt,
                "view": key, "shown": wanted, "load_case": case, "scale_factor": factor,
                "window": window[1] if window else None, "stable": stable,
                "note": ("STAAD.Pro draws the diagrams of the active load case; its caption in "
                         "the bottom-right corner names the load case and the diagram. Loads that "
                         "STAAD.Pro generates during the analysis (wind, seismic) are not drawn by "
                         "'loads'; their effect shows in the result diagrams."
                         + ("" if stable else " The picture size kept changing between exports; "
                            "look at it before relying on it."))}

    # ---------------------------------------------------------------- shared with the other MCP servers
    @_operation()
    def snapshot_model(self, label: str = "") -> dict[str, Any]:
        """Copy the model file as last saved to _staad_mcp_snapshots next to the model."""
        import safety
        if not self._model_path:
            raise ValidationError("No model is open.")
        try:
            return safety.snapshot_file(self._model_path, label)
        except FileNotFoundError as exc:
            raise ValidationError(f"{exc}", hint="Save the model first (open_or_save_model).") from None

    @_operation()
    def analysis_log(self, limit: int = 30) -> dict[str, Any]:
        """Warnings, errors and instabilities from the last analysis output (.ANL), without running it."""
        import anl_reader
        out = self._anl_messages(limit=limit)
        out["analysis_status"] = self._analysis_status(max_messages=limit)
        try:
            with open(out["anl_file"], "r", encoding="latin-1", errors="ignore") as handle:
                text = handle.read()
            out["errors_from_engine"] = anl_reader.analysis_errors(text, limit)
            out["output_written"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                                  time.localtime(os.path.getmtime(out["anl_file"])))
        except OSError:
            pass
        out["results_stale"] = self._results_stale()
        return out

    #: OpenSTAAD sub-objects call_api_read may reach (late-bound: there is no type library).
    API_READ_GROUPS = ("Root", "Geometry", "Property", "Load", "Support", "Output", "Command", "View",
                       "Table")
    _API_READ_NAME = re.compile(r"^(Get|Is|Are|Count)[A-Za-z0-9_]*$")
    _API_FILE_WORDS = re.compile(r"(File|Export|Save|Print|Report)", re.IGNORECASE)

    @_operation()
    def call_api_read(self, group: str, api_method: str, args: Sequence[Any] = (),
                      max_items: int = 200) -> dict[str, Any]:
        """One read-only OpenSTAAD call: a Get* / Is* / Are* / Count* method of a sub-object.

        OpenSTAAD registers no type library, so outputs are declared in ``args``: an output is
        {"out": "long" | "double" | "string" | "long_array" | "double_array" | "string_array",
        "size": n (arrays)}; anything else is an input. Values are in OpenSTAAD's base units."""
        method = api_method
        if group not in self.API_READ_GROUPS:
            raise ValidationError(f"Unknown OpenSTAAD object '{group}'.",
                                  details={"groups": list(self.API_READ_GROUPS)})
        if not self._API_READ_NAME.fullmatch(method or "") or \
                (self._API_FILE_WORDS.search(method) and method not in ("GetSTAADFile",
                                                                        "GetSTAADFileFolder")):
            raise ValidationError(
                f"'{method}' is not a read-only method: only Get*, Is*, Are* and Count* methods that "
                "write no file are called.")
        if self._supports(group, method) is False:
            raise UnsupportedError(f"OpenSTAAD {group} has no method '{method}' in this version.")
        call_args: list[Any] = []
        outs: list[tuple[int, str, Any]] = []
        for i, arg in enumerate(args):
            if isinstance(arg, dict):
                extra = sorted(set(arg) - {"out", "size"})
                size = arg.get("size") or 0
                if extra or isinstance(size, bool) or not isinstance(size, int):
                    # int("abc") would end the call outside the error envelope; a mistyped key
                    # ('sise') would silently give an array of no length
                    raise ValidationError(
                        f"args[{i}]: an output takes 'out' and, for arrays, 'size' (a whole number)"
                        + (f"; not {extra}." if extra else "."))
                kind = str(arg.get("out", "")).lower()
                factory = {"long": lambda: self._m.out_long(), "double": lambda: self._m.out_double(),
                           "string": lambda: self._m.out_bstr(),
                           "long_array": lambda: self._m.out_long_array(size),
                           "double_array": lambda: self._m.out_double_array(size),
                           "string_array": lambda: self._m.out_bstr_array(size)}.get(kind)
                if factory is None or (kind.endswith("array") and not 0 < size <= 100000):
                    raise ValidationError(
                        f"args[{i}]: an output is {{'out': long | double | string | long_array | "
                        "double_array | string_array, 'size': n for arrays (1-100000)}.")
                param = factory()
                outs.append((i, kind, param))
                call_args.append(param.ref)
            elif isinstance(arg, (int, float, str, bool)):
                call_args.append(arg)
            else:
                raise ValidationError(f"args[{i}] must be a number, text, true/false or an output spec.")
        value = self._call(group, method, *call_args)

        def plain(v: Any) -> Any:
            if isinstance(v, (list, tuple)):
                items = [plain(x) for x in v]
                return {"length": len(items), "items": items[:max_items],
                        "truncated": len(items) > max_items} if len(items) > max_items else items
            if isinstance(v, float) and not math.isfinite(v):
                return None
            return v if isinstance(v, (int, float, str, bool)) or v is None else repr(v)

        return {"call": f"{group}.{method}", "return_value": plain(value),
                "outputs": {f"args[{i}]": {"kind": kind, "value": plain(p.value)} for i, kind, p in outs},
                "units": "OpenSTAAD base units of the model (see get_model_status base_unit_system)",
                "changed": False}

    @_operation()
    def list_available_outputs(self, search_term: str = "") -> dict[str, Any]:
        """Result types this installation/model supports, plus model sections."""
        term = str(search_term or "").strip().lower()
        results_available = self._results_available()
        modes = self._count("Output", "GetNoOfModesExtracted") if results_available else None

        result_types = []
        for spec in RESULT_CATALOGUE:
            missing = [f"{g}.{m}" for g, m in spec.requires if self._supports(g, m) is False]
            supported = not missing
            if not supported:
                state = "unsupported by this STAAD.Pro version"
            elif not results_available:
                state = "supported; run the analysis first"
            elif spec.name in ("modal_frequencies", "mode_shapes") and not modes:
                state = "supported; no modes were extracted in this analysis"
            else:
                state = "ready"
            entry = {
                "result_type": spec.name,
                "aliases": list(spec.aliases),
                "description": spec.description,
                "derived_by_server": spec.derived,
                "openstaad_functions": [f"{g}.{m}" for g, m in spec.requires],
                "missing_functions": missing,
                "status": state,
                "ready": state == "ready",
                "id_columns": list(spec.id_columns),
                "value_columns": list(spec.value_columns) or "depends on the vertical axis",
                "filters": list(spec.filters),
                "summary_tool": spec.name in SUMMARY_RESULT_TYPES,
            }
            haystack = " ".join([spec.name, *spec.aliases, spec.description,
                                 *entry["openstaad_functions"]]).lower()
            if not term or term in haystack:
                result_types.append(entry)

        counts = self._counts()
        sections = [
            ("nodes", "Geometry", counts["nodes"]),
            ("members", "Geometry", counts["members"]),
            ("plates", "Geometry", counts["plates"]),
            ("solids", "Geometry", counts["solids"]),
            ("supports", "Support", counts["supports"]),
            ("primary_load_cases", "Load", counts["primary_load_cases"]),
            ("load_combinations", "Load", counts["load_combinations"]),
            ("section_properties", "Property", self._count("Property", "GetSectionPropertyCount")),
            ("materials", "Property", self._count("Property", "GetIsotropicMaterialCount")),
            ("modes_extracted", "Output", modes),
        ]
        model_sections = [{"section": name, "openstaad_group": group, "count": count}
                          for name, group, count in sections
                          if not term or term in name or term in group.lower()]

        groups = {}
        for group in self.GROUPS:
            try:
                self._group(group)
                groups[group] = True
            except STAADNotRunningError:
                raise
            except STAADError:
                groups[group] = False

        return {
            "search_term": search_term,
            "model_file": self._model_path,
            "results_available": results_available,
            "analysis_status": self._analysis_status(),
            "result_types": result_types,
            "model_sections": model_sections,
            "openstaad_groups": groups,
            "unit_presets": list(UNIT_PRESETS),
        }

