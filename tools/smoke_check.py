"""
smoke_check.py
==============

Read-only live check of the bridge against a running STAAD.Pro.

Run it on the Windows machine with STAAD.Pro open on a model:

    uv run smoke_check.py            (or:  .venv\\Scripts\\python smoke_check.py)

It attaches to STAAD.Pro and exercises every read path the MCP tools use:
status, definitions, capability probing and - if the model has been analysed -
a few result queries. It changes nothing in the model. Each step prints PASS
or FAIL with the reason, so a failure pinpoints the OpenSTAAD call that
behaves differently in your STAAD.Pro version.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server"))

from staad_bridge import STAADBridge, STAADError, __version__


def step(title, fn):
    """Run one check and print its outcome; return the result or None."""
    try:
        result = fn()
    except STAADError as exc:
        print(f"FAIL  {title}\n      [{exc.code}] {exc.message}")
        if exc.hint:
            print(f"      hint: {exc.hint}")
        if exc.details:
            print(f"      details: {json.dumps(exc.details, default=str)[:400]}")
        return None
    print(f"PASS  {title}")
    return result


def main() -> int:
    print(f"STAAD.Pro MCP bridge {__version__} - live smoke check (read-only)\n")
    bridge = STAADBridge()
    failures = 0
    try:
        status = step("attach + get_model_status", bridge.get_model_status)
        if status is None:
            return 1
        units = status["input_units"]
        print(f"      STAAD.Pro {status['staad_version']} | {status['model_file']}")
        print(f"      input units {units['force']}-{units['length']} | base "
              f"{status['base_unit_system']['name']} | results available: "
              f"{status['results_available']}")
        print(f"      counts: {status['counts']}")

        definitions = step("list_definitions", lambda: bridge.list_definitions(max_items=5))
        if definitions is None:
            failures += 1
        else:
            materials = definitions["materials"]
            print(f"      materials: {materials.get('count', 'n/a')} | sections: "
                  f"{definitions['section_properties']['count']} | primary cases: "
                  f"{definitions['primary_load_cases']['count']} | combinations: "
                  f"{definitions['load_combinations']['count']} | supported nodes: "
                  f"{definitions['supports']['total_supported_nodes']}")

        outputs = step("list_available_outputs", bridge.list_available_outputs)
        if outputs is None:
            failures += 1
        else:
            for entry in outputs["result_types"]:
                print(f"      {entry['result_type']:<20} {entry['status']}")

        if status["results_available"] and outputs is not None:
            ready = {e["result_type"] for e in outputs["result_types"] if e["ready"]}
            first_case = None
            if definitions and definitions["primary_load_cases"]["items"]:
                first_case = [str(definitions["primary_load_cases"]["items"][0]["number"])]
            for result_type in ("support_reactions", "node_displacements", "member_end_forces",
                                "modal_frequencies"):
                if result_type not in ready:
                    continue
                data = step(f"collect_results {result_type} (load case {first_case})",
                            lambda rt=result_type: bridge.collect_results(rt, load_cases=first_case))
                if data is None:
                    failures += 1
                elif data["records"]:
                    print(f"      {len(data['records'])} rows, units {data['units']}")
                    print(f"      first row: {data['records'][0]}")
        else:
            print("SKIP  result queries (run the analysis in STAAD.Pro to include them)")
    finally:
        bridge.close()

    print("\nAll checks passed." if failures == 0 else f"\n{failures} check(s) failed.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
