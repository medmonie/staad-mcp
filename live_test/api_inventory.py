"""
api_inventory.py  (roadmap Phase 0)
===================================

Dumps the OpenSTAAD API that the installed STAAD.Pro actually exposes, and
compares it with what the MCP uses today and what the roadmap plans to use.

Run it with STAAD.Pro open (any model; nothing is changed):

    .venv\\Scripts\\python live_test\\api_inventory.py

Writes, next to this script:

* api_inventory_2025.json - every interface in the OpenSTAAD type library,
  each method with its argument names, types and direction (in / out / retval),
  plus which interface each OpenSTAAD sub-object (Root, Geometry, ...) uses.
* coverage.md - per sub-object: methods the bridge already calls, methods
  available but not wrapped, and the status of every method the roadmap names
  for Phases 1-4 (confirmed / missing, with the closest real names).
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT_JSON = os.path.join(HERE, "api_inventory_2025.json")
OUT_MD = os.path.join(HERE, "coverage.md")
PROGID = "StaadPro.OpenSTAAD"
GROUPS = ("Geometry", "Property", "Load", "Support", "Output", "Command", "Design", "View", "Table")

#: Methods the roadmap names for Phases 1-4, per sub-object.
ROADMAP = {
    1: {
        "Root": ["NewSTAADFile", "SetFullJobInfo"],
        "Support": ["CreateSupportFixed", "CreateSupportPinned", "CreateSupportFixedBut",
                    "AssignSupportToNode"],
        "Property": ["CreateIsotropicMaterialProperties", "CreateMemberReleaseSpec",
                     "CreateMemberTrussSpec", "CreateMemberTensionSpec",
                     "CreateMemberCompressionSpec", "AssignMemberSpecToBeam", "AssignBetaAngle"],
        "Load": ["CreateNewPrimaryLoadEx", "SetLoadType", "AddSelfWeightInXYZ",
                 "CreateNewLoadCombination", "AddLoadAndFactorToCombination"],
        "Root ": ["GetAnalysisWarningMessages"],
    },
    2: {
        "Geometry": ["AddMultipleNodes", "AddMultipleBeams", "AddPlate", "AddMultiplePlates",
                     "DeleteNode", "DeleteBeam", "DeletePlate", "SplitBeam", "SplitBeamInEqlParts"],
        "Property": ["CreatePlateThicknessProperty", "AssignPlateThickness"],
        "Load": ["AddElementPressure", "AddElementTrapPressure"],
    },
    3: {
        "Output": ["GetIntermediateMemberForcesAtDistance", "GetMinMaxBendingMoment",
                   "GetMinMaxShearForce", "GetMinMaxAxialForce", "GetMemberEndDisplacements",
                   "GetPlateCenterVonMisesStresses", "GetPlateCenterNormalPrincipalStresses"],
    },
    4: {
        "Command": ["PerformPDeltaAnalysisConverge", "PerformPDeltaAnalysisNoConverge",
                    "PerformBucklingAnalysis", "CreateSteelDesignCommand"],
        "Output": ["GetMemberSteelDesignRatio"],
    },
}

# VARTYPE names (oaidl.h).
VT = {0: "EMPTY", 1: "NULL", 2: "I2", 3: "I4", 4: "R4", 5: "R8", 6: "CY", 7: "DATE", 8: "BSTR",
      9: "DISPATCH", 10: "ERROR", 11: "BOOL", 12: "VARIANT", 13: "UNKNOWN", 14: "DECIMAL",
      16: "I1", 17: "UI1", 18: "UI2", 19: "UI4", 20: "I8", 21: "UI8", 22: "INT", 23: "UINT",
      24: "VOID", 25: "HRESULT", 26: "PTR", 27: "SAFEARRAY", 28: "CARRAY", 29: "USERDEFINED",
      30: "LPSTR", 31: "LPWSTR"}
PARAMFLAG_FIN, PARAMFLAG_FOUT, PARAMFLAG_FRETVAL, PARAMFLAG_FOPT = 1, 2, 8, 16
INVOKE = {1: "method", 2: "propget", 4: "propput", 8: "propputref"}
TKIND = {0: "enum", 1: "record", 2: "module", 3: "interface", 4: "dispatch", 5: "coclass",
         6: "alias", 7: "union"}
IUNKNOWN_IDISPATCH = {"QueryInterface", "AddRef", "Release", "GetTypeInfoCount", "GetTypeInfo",
                      "GetIDsOfNames", "Invoke"}


def type_name(tinfo, tdesc) -> str:
    """Readable name of a TYPEDESC (pointers, safearrays and user types resolved)."""
    vt = tdesc.vt
    if vt == 26:                                    # VT_PTR
        return type_name(tinfo, tdesc._.lptdesc.contents) + "*"
    if vt == 27:                                    # VT_SAFEARRAY
        return "SAFEARRAY(" + type_name(tinfo, tdesc._.lptdesc.contents) + ")"
    if vt == 29:                                    # VT_USERDEFINED
        try:
            ref = tinfo.GetRefTypeInfo(tdesc._.hreftype)
            return ref.GetDocumentation(-1)[0]
        except Exception:                           # noqa: BLE001
            return "USERDEFINED"
    return VT.get(vt & 0x0FFF, f"VT{vt}")


def dump_typeinfo(tinfo) -> dict:
    attr = tinfo.GetTypeAttr()
    name, doc = tinfo.GetDocumentation(-1)[:2]
    entry = {"name": name, "kind": TKIND.get(attr.typekind, str(attr.typekind)),
             "guid": str(attr.guid), "doc": doc or "", "methods": []}
    for i in range(attr.cFuncs):
        fd = tinfo.GetFuncDesc(i)
        names = tinfo.GetNames(fd.memid, fd.cParams + 1)
        if not names or names[0] in IUNKNOWN_IDISPATCH:
            continue
        params = []
        for j in range(fd.cParams):
            ed = fd.lprgelemdescParam[j]
            flags = ed._.paramdesc.wParamFlags
            direction = ("retval" if flags & PARAMFLAG_FRETVAL else
                         "in/out" if flags & PARAMFLAG_FIN and flags & PARAMFLAG_FOUT else
                         "out" if flags & PARAMFLAG_FOUT else "in")
            params.append({"name": names[j + 1] if j + 1 < len(names) else f"arg{j}",
                           "type": type_name(tinfo, ed.tdesc), "direction": direction,
                           "optional": bool(flags & PARAMFLAG_FOPT)})
        method = {"name": names[0], "invoke": INVOKE.get(fd.invkind, str(fd.invkind)),
                  "dispid": fd.memid, "returns": type_name(tinfo, fd.elemdescFunc.tdesc),
                  "params": params}
        try:
            method_doc = tinfo.GetDocumentation(fd.memid)[1]
            if method_doc:
                method["doc"] = method_doc
        except Exception:                           # noqa: BLE001
            pass
        entry["methods"].append(method)
    return entry


def find_typelib_files(log: list[str]) -> list[str]:
    """Candidate files holding the OpenSTAAD type library."""
    import glob                                     # noqa: PLC0415
    import winreg                                   # noqa: PLC0415

    found: list[str] = []

    def read(key, sub, value=""):
        try:
            with winreg.OpenKey(key, sub) as handle:
                return winreg.QueryValueEx(handle, value)[0]
        except OSError:
            return None

    hkcr = winreg.HKEY_CLASSES_ROOT
    clsid = read(hkcr, rf"{PROGID}\CLSID")
    log.append(f"registry: {PROGID} CLSID = {clsid}")
    if clsid:
        for sub in ("LocalServer32", "InprocServer32"):
            server = read(hkcr, rf"CLSID\{clsid}\{sub}")
            if server:
                found.append(server.strip('"').split('" ')[0].split(" /")[0].strip('"'))
                log.append(f"registry: {sub} = {server}")
        libid = read(hkcr, rf"CLSID\{clsid}\TypeLib")
        log.append(f"registry: TypeLib = {libid}")
        if libid:
            try:
                with winreg.OpenKey(hkcr, rf"TypeLib\{libid}") as lib_key:
                    i = 0
                    while True:
                        try:
                            version = winreg.EnumKey(lib_key, i)
                        except OSError:
                            break
                        i += 1
                        for arch in ("win64", "win32"):
                            path = read(hkcr, rf"TypeLib\{libid}\{version}\0\{arch}")
                            if path:
                                found.append(path)
            except OSError:
                pass
    roots = [r"C:\Program Files\Bentley\Engineering", r"C:\Program Files\Bentley"]
    for base in roots:
        for pattern in ("STAAD.Pro*\\STAAD\\*.tlb", "STAAD.Pro*\\STAAD\\*.olb",
                        "STAAD.Pro*\\STAAD\\*OpenSTAAD*.dll", "STAAD.Pro*\\STAAD\\*OS*.dll",
                        "STAAD.Pro*\\STAAD\\Bentley.Staad.exe"):
            found.extend(glob.glob(os.path.join(base, pattern)))
    unique = []
    for path in found:
        path = os.path.expandvars(path)
        if os.path.isfile(path) and path.lower() not in {u.lower() for u in unique}:
            unique.append(path)
    log.append(f"type library candidates: {unique}")
    return unique


def bridge_methods() -> dict[str, set[str]]:
    """OpenSTAAD methods staad_bridge.py calls, per group (static scan of the source)."""
    with open(os.path.join(ROOT, "server", "staad_bridge.py"), encoding="utf-8") as handle:
        source = handle.read()
    groups = "Root|" + "|".join(GROUPS)
    used: dict[str, set[str]] = defaultdict(set)
    pattern = rf'(?:_call|_try|_supports|_count|_id_list|call_openstaad)\(\s*"({groups})",\s*"([A-Za-z]\w+)"'
    for group, method in re.findall(pattern, source):
        used[group].add(method)
    for group, method in re.findall(rf'\(\s*"({groups})",\s*"([A-Z]\w+)"\s*\)', source):
        used[group].add(method)                     # RESULT_CATALOGUE "requires" pairs
    for second in re.findall(r'_id_list\(\s*"(\w+)",\s*"\w+",\s*"(\w+)"', source):
        used[second[0]].add(second[1])
    return used


def main() -> int:
    import comtypes                                 # noqa: PLC0415
    import comtypes.client                          # noqa: PLC0415
    import comtypes.typeinfo                        # noqa: PLC0415

    log = []
    try:
        root = comtypes.client.GetActiveObject(PROGID, dynamic=True)
    except Exception as exc:                        # noqa: BLE001
        print(f"STAAD.Pro is not running ({exc}). Start it, open any model, and retry.")
        return 1

    def comobj(obj):
        return getattr(obj, "_comobj", obj)

    # 1. The live sub-objects (STAAD.Pro 2025 gives them no runtime type information).
    objects = {"Root": comobj(root)}
    for group in GROUPS:
        try:
            sub = getattr(root, group)
            if callable(sub) and not hasattr(sub, "_comobj"):
                sub = sub()
            objects[group] = comobj(sub)
        except Exception as exc:                    # noqa: BLE001
            log.append(f"{group}: not available ({type(exc).__name__}: {exc})")

    def has_name(group: str, name: str) -> bool:
        try:
            objects[group].GetIDsOfNames(name)
            return True
        except Exception:                           # noqa: BLE001
            return False

    # 2. Type libraries: registry entries for the OpenSTAAD class, then files in the install.
    candidates = find_typelib_files(log)
    interfaces: dict[str, dict] = {}
    libraries = []
    for path in candidates:
        try:
            lib = comtypes.typeinfo.LoadTypeLibEx(path)
        except Exception:                           # noqa: BLE001
            continue
        lattr = lib.GetLibAttr()
        found = 0
        for i in range(lib.GetTypeInfoCount()):
            try:
                entry = dump_typeinfo(lib.GetTypeInfo(i))
            except Exception as exc:                # noqa: BLE001
                log.append(f"type {i} in {path}: {exc}")
                continue
            if entry["methods"]:
                entry["library"] = path
                interfaces.setdefault(entry["name"], entry)
                found += 1
        if found:
            libraries.append({"file": path, "name": lib.GetDocumentation(-1)[0],
                              "guid": str(lattr.guid),
                              "version": f"{lattr.wMajorVerNum}.{lattr.wMinorVerNum}",
                              "interfaces_with_methods": found})

    # 3. Match each live sub-object to the interface whose methods it answers to.
    group_interface: dict[str, str] = {}
    for group in objects:
        best, best_score = None, 0
        for name, entry in interfaces.items():
            sample = [m["name"] for m in entry["methods"]][:12]
            if not sample:
                continue
            score = sum(has_name(group, m) for m in sample) / len(sample)
            if score > best_score:
                best, best_score = name, score
        if best is not None and best_score >= 0.8:
            group_interface[group] = best

    # 4. Without a type library, confirm names directly (presence only, no signatures).
    probed: dict[str, dict[str, bool]] = defaultdict(dict)
    wanted: dict[str, set[str]] = defaultdict(set)
    for groups in ROADMAP.values():
        for g, methods in groups.items():
            wanted[g.strip()].update(methods)
    for g, methods in bridge_methods().items():
        wanted[g].update(methods)
    for g, methods in wanted.items():
        if g in objects:
            for m in sorted(methods):
                probed[g][m] = has_name(g, m)

    # Application version (best effort, for traceability).
    app_version = None
    try:
        root._FlagAsMethod("GetApplicationVersion")
        import ctypes                               # noqa: PLC0415
        from comtypes.automation import VARIANT, VT_BYREF, VT_I4  # noqa: PLC0415
        bufs = [ctypes.c_long() for _ in range(4)]
        refs = []
        for buf in bufs:
            var = VARIANT()
            var._.c_void_p = ctypes.addressof(buf)
            var.vt = VT_I4 | VT_BYREF
            refs.append(var)
        root.GetApplicationVersion(*refs)
        app_version = ".".join(str(b.value) for b in bufs)
    except Exception as exc:                        # noqa: BLE001
        log.append(f"GetApplicationVersion failed: {exc}")

    inventory = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "staad_version": app_version,
        "type_libraries": libraries,
        "group_interface": group_interface,
        "probed_names": probed,
        "interfaces": interfaces,
        "notes": log,
    }
    with open(OUT_JSON, "w", encoding="utf-8") as handle:
        json.dump(inventory, handle, indent=1)

    # 3. Coverage report.
    available = {g: {m["name"] for m in interfaces.get(i, {}).get("methods", [])}
                 for g, i in group_interface.items()}
    for g, names in probed.items():                 # names confirmed on the live object
        available.setdefault(g, set()).update(m for m, ok in names.items() if ok)
    signature = {}
    for g, i in group_interface.items():
        for m in interfaces.get(i, {}).get("methods", []):
            args = ", ".join(f"{p['name']}: {p['type']}{' [out]' if p['direction'] != 'in' else ''}"
                             for p in m["params"])
            signature[(g, m["name"])] = f"{m['name']}({args}) -> {m['returns']}"
    used = bridge_methods()
    lines = [f"# OpenSTAAD coverage - STAAD.Pro {app_version}", "",
             f"Generated {inventory['generated']} by live_test/api_inventory.py.", "",
             "| Sub-object | Interface | Methods available | Wrapped by the MCP | Not wrapped |",
             "|---|---|---|---|---|"]
    for g in ("Root", *GROUPS):
        if g not in available:
            lines.append(f"| {g} | not available | 0 | 0 | 0 |")
            continue
        wrapped = used.get(g, set()) & available[g]
        lines.append(f"| {g} | {group_interface.get(g, '(names probed)')} | {len(available[g])} | "
                     f"{len(wrapped)} | "
                     f"{len(available[g]) - len(wrapped)} |")

    missing_used = [(g, m) for g, ms in used.items() for m in sorted(ms)
                    if m not in available.get(g, set())]
    lines += ["", "## Methods the MCP calls that this build does not list", ""]
    lines += [f"- `{g}.{m}`" for g, m in missing_used] or ["None."]

    lines += ["", "## Roadmap methods, Phases 1-4", "",
              "| Phase | Method | Status | Signature or closest names |", "|---|---|---|---|"]
    gate = []
    for phase, groups in ROADMAP.items():
        for g, methods in groups.items():
            g = g.strip()
            for m in methods:
                if m in available.get(g, set()):
                    sig = signature.get((g, m), "name confirmed on the live object; no signature")
                    lines.append(f"| {phase} | `{g}.{m}` | confirmed | `{sig}` |")
                else:
                    owners = [h for h, ms in available.items() if m in ms]
                    if owners:
                        sig = signature.get((owners[0], m), "")
                        lines.append(f"| {phase} | `{g}.{m}` | on {', '.join(owners)} | `{sig}` |")
                        continue
                    pool = sorted(available.get(g, set()))
                    close = difflib.get_close_matches(m, pool, n=4, cutoff=0.55)
                    gate.append(f"{g}.{m}")
                    lines.append(f"| {phase} | `{g}.{m}` | MISSING | "
                                 f"{', '.join(f'`{c}`' for c in close) or 'no close name'} |")
    lines += ["", f"Exit gate: {'PASS' if not gate else 'FAIL'} - "
              f"{len(gate)} roadmap method(s) without a confirmed name."]
    for g in ("Root", *GROUPS):
        rest = sorted(available.get(g, set()) - used.get(g, set()))
        if rest:
            lines += ["", f"## {g}: available, not wrapped ({len(rest)})", "",
                      ", ".join(f"`{m}`" for m in rest)]
    if log:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in log]
    with open(OUT_MD, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    print(f"Wrote {OUT_JSON} and {OUT_MD}; {sum(len(v) for v in available.values())} methods.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
