"""
api_probe.py - which OpenSTAAD functions exist in THIS STAAD.Pro build, and on which sub-object.

STAAD.Pro 2025 registers no type library, so the method list cannot be read; this asks each live sub-object for
every name in api_probe_names.json (the published OpenSTAAD function list by category) with GetIDsOfNames.
Nothing is called: GetIDsOfNames only looks a name up. Read-only, safe on any open model.

    server\\.venv\\Scripts\\python live_test\\api_probe.py      ->  live_test\\api_probe_2025.json
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GROUPS = ("Geometry", "Property", "Load", "Support", "Output", "Command", "Design", "View", "Table")


def main() -> int:
    import comtypes.client  # noqa: PLC0415

    try:
        root = comtypes.client.GetActiveObject("StaadPro.OpenSTAAD", dynamic=True)
    except Exception as exc:  # noqa: BLE001
        print(f"STAAD.Pro is not running ({exc}).")
        return 1
    objects, notes = {"Root": getattr(root, "_comobj", root)}, []
    for group in GROUPS:
        sub = None
        for attempt in ("attr", "call", "GetObject"):
            try:
                if attempt == "attr":
                    sub = getattr(root, group)
                    if callable(sub) and not hasattr(sub, "_comobj"):
                        sub = sub()
                elif attempt == "call":
                    sub = root._comobj.Invoke(root._comobj.GetIDsOfNames(group)[0], _invkind=2)
                if sub is not None:
                    break
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{group} via {attempt}: {type(exc).__name__}: {exc}")
                sub = None
        if sub is not None:
            objects[group] = getattr(sub, "_comobj", sub)
    names = json.load(open(os.path.join(HERE, "api_probe_names.json"), encoding="utf-8"))
    found: dict[str, dict[str, list[str]]] = {}
    for category, items in names.items():
        found[category] = {}
        for name in items:
            where = []
            for group, obj in objects.items():
                try:
                    obj.GetIDsOfNames(name)
                    where.append(group)
                except Exception:  # noqa: BLE001
                    pass
            found[category][name] = where
    out = {"objects": sorted(objects), "notes": notes, "found": found}
    path = os.path.join(HERE, "api_probe_2025.json")
    json.dump(out, open(path, "w", encoding="utf-8"), indent=1)
    total = sum(len(v) for v in found.values())
    present = sum(1 for v in found.values() for w in v.values() if w)
    print(f"{present} of {total} names present; objects: {sorted(objects)}; written {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
