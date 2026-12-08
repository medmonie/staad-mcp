"""
live_test.py
============

End-to-end test of the MCP tools against a real STAAD.Pro.

It works on a COPY of live_test/portal_frame.std (written to live_test/work/), so
no user model is touched. It launches STAAD.Pro if needed, opens the copy, and
runs every tool through server.py exactly as Claude would, checking the results
against hand calculations (equilibrium of the portal frame).

Everything is written to live_test/live_test_log.txt as it happens.

If another model is already open in STAAD.Pro, the test stops without touching
it (open_or_save_model is called with if_model_open='refuse').
"""

import asyncio
import faulthandler
import json
import os
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "server"))

import tools_impl as server                       # noqa: E402
from staad_bridge import STAADError              # noqa: E402

LOG = os.path.join(HERE, "live_test_log.txt")
SOURCE = os.path.join(HERE, "portal_frame.std")
WORK_DIR = os.path.join(HERE, "work")
# A new file name per run: STAAD.Pro keeps the previous copy open and locked.
MODEL = os.path.join(WORK_DIR, time.strftime("portal_frame_%Y%m%d_%H%M%S.std"))

_FAULT_FILE = None
passed: list[str] = []
failed: list[str] = []


def log(text: str = "") -> None:
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def dump(obj) -> str:
    return json.dumps(obj, indent=1, default=str)


def tool(name: str, **kwargs) -> dict:
    """Call one MCP tool function and log its full response."""
    started = time.perf_counter()
    log(f"\n--> calling {name}")
    try:
        out = asyncio.run(getattr(server, name)(**kwargs))
    except Exception:                            # noqa: BLE001
        out = {"status": "python_exception", "traceback": traceback.format_exc()}
    elapsed = time.perf_counter() - started
    log(f"\n=== {name}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})  [{elapsed:.2f} s]")
    text = dump(out)
    log(text if len(text) < 6000 else text[:6000] + "\n... (log truncated)")
    return out


def check(label: str, condition: bool, detail: str = "") -> None:
    (passed if condition else failed).append(label)
    log(f"{'PASS' if condition else 'FAIL'}  {label}  {detail}")


def close(a: float, b: float, tol: float = 0.02) -> bool:
    return abs(a - b) <= tol * max(1.0, abs(b))


def raw_probes(bridge) -> None:
    """Log raw OpenSTAAD return values that the bridge depends on."""
    log("\n=== raw OpenSTAAD probes")
    probes = [
        ("GetBaseUnit", lambda: bridge.call_openstaad("Root", "GetBaseUnit")),
        ("Geometry.GetNodeCount", lambda: bridge.call_openstaad("Geometry", "GetNodeCount")),
        ("Load.GetPrimaryLoadCaseCount",
         lambda: bridge.call_openstaad("Load", "GetPrimaryLoadCaseCount")),
        ("Output.AreResultsAvailable", lambda: bridge.call_openstaad("Output", "AreResultsAvailable")),
        ("_input_units", lambda: bridge.submit("_input_units").result()),
        ("_version", lambda: bridge.submit("_version").result()),
        ("_node_xyz(4)", lambda: bridge.submit("_node_xyz", 4).result()),
        ("_member_incidence(5)", lambda: bridge.submit("_member_incidence", 5).result()),
        ("_materials", lambda: bridge.submit("_materials").result()),
        ("_section_properties", lambda: bridge.submit("_section_properties").result()),
        ("GetBeamSectionPropertyRefNo(5)",
         lambda: bridge.call_openstaad("Property", "GetBeamSectionPropertyRefNo", 5)),
        ("GetBeamMaterialName(5)", lambda: bridge.call_openstaad("Property", "GetBeamMaterialName", 5)),
        ("GetUDLLoadCount(5)", lambda: bridge.call_openstaad("Load", "GetUDLLoadCount", 5)),
    ]
    for name, fn in probes:
        try:
            log(f"  {name}: {fn()!r}")
        except STAADError as exc:
            log(f"  {name}: STAADError {exc.to_dict()}")
        except Exception as exc:                 # noqa: BLE001
            log(f"  {name}: {type(exc).__name__}: {exc}")


def rows(table: dict) -> list[dict]:
    return table.get("rows", []) if table.get("status") == "ok" else []


def main() -> int:
    if os.path.exists(LOG):
        os.remove(LOG)
    # Record the Python stack of every thread if the process dies inside a COM call.
    global _FAULT_FILE
    _FAULT_FILE = open(os.path.join(HERE, "live_test_fault.txt"), "w", encoding="utf-8")
    faulthandler.enable(_FAULT_FILE, all_threads=True)
    log(f"STAAD.Pro MCP live test - {time.strftime('%Y-%m-%d %H:%M:%S')}")
    log(f"python {sys.version}")
    os.makedirs(WORK_DIR, exist_ok=True)
    shutil.copy2(SOURCE, MODEL)
    log(f"model copy: {MODEL}")

    bridge = server.get_bridge()
    try:
        # 1. open (launches STAAD.Pro if needed) ----------------------------------
        # Only a previous test copy may be closed without saving; anything else is refused.
        current = tool("get_model_status").get("model_file") or ""
        in_work = os.path.normcase(os.path.dirname(os.path.abspath(current))) == \
            os.path.normcase(WORK_DIR) if current else False
        out = tool("open_or_save_model", action="open", file_path=MODEL,
                   if_model_open="switch_without_saving" if in_work else "refuse")
        if out.get("status") != "ok":
            check("open model", False, out.get("status"))
            return 1
        check("open model", True)

        status = tool("get_model_status")
        check("status counts", status.get("counts", {}).get("nodes") == 6
              and status["counts"].get("members") == 6
              and status["counts"].get("primary_load_cases") == 3
              and status["counts"].get("load_combinations") == 1
              and status["counts"].get("supports") == 2, dump(status.get("counts")))
        check("input units read as kN-m", status.get("input_units", {}).get("preset") == "kN_m",
              dump(status.get("input_units")))
        check("base unit system reported", "base_unit_system" in status)

        raw_probes(bridge)

        defs = tool("list_definitions")
        names = [m["name"] for m in defs.get("materials", {}).get("items", [])]
        check("materials listed", any(n.upper() == "STEEL" for n in names), str(names))
        sections = [s["name"] for s in defs.get("section_properties", {}).get("items", [])]
        check("sections listed", len(sections) >= 2, str(sections))
        combos = defs.get("load_combinations", {}).get("items", [])
        check("combination terms", bool(combos) and combos[0].get("terms") ==
              [{"load_case": 1, "factor": 1.4}, {"load_case": 2, "factor": 1.6}], dump(combos))
        check("support groups", defs.get("supports", {}).get("total_supported_nodes") == 2)

        # 2. analysis -----------------------------------------------------------
        out = tool("run_analysis", confirm_overwrite_results=True)
        check("analysis completed", out.get("outcome") == "completed" and out.get("results_available"),
              f"{out.get('outcome')} {out.get('analysis_status')}")

        tool("list_available_outputs")

        # 3. results checked by equilibrium --------------------------------------
        live = tool("query_results_table", result_type="support_reactions",
                    load_cases_or_combos=["LIVE"])
        fy = sum(r["FY"] for r in rows(live))
        check("LIVE reactions sum FY = 60 kN (5 kN/m x 12 m)", close(fy, 60.0), f"sum FY = {fy}")

        wind = tool("query_results_table", result_type="support_reactions",
                    load_cases_or_combos=["3"])
        fx = sum(r["FX"] for r in rows(wind))
        check("WIND reactions sum FX = -20 kN", close(fx, -20.0), f"sum FX = {fx}")

        combo = tool("query_results_table", result_type="support_reactions",
                     load_cases_or_combos=["101"])
        dead = tool("query_results_table", result_type="support_reactions",
                    load_cases_or_combos=["DEAD"])
        fy_dead = sum(r["FY"] for r in rows(dead))
        fy_combo = sum(r["FY"] for r in rows(combo))
        check("combination 101 = 1.4 DEAD + 1.6 LIVE", close(fy_combo, 1.4 * fy_dead + 1.6 * 60.0),
              f"combo {fy_combo} vs {1.4 * fy_dead + 1.6 * 60.0}")
        check("DEAD reactions >= 120 kN (UDL + self-weight)", fy_dead > 120.0, f"{fy_dead}")

        disp_m = tool("query_results_table", result_type="node_displacements",
                      load_cases_or_combos=["3"], filters={"node": "5"})
        disp_mm = tool("query_results_table", result_type="node_displacements",
                       load_cases_or_combos=["3"], filters={"node": "5", "units": "kN_mm"})
        dx_m = rows(disp_m)[0]["DX"] if rows(disp_m) else None
        dx_mm = rows(disp_mm)[0]["DX"] if rows(disp_mm) else None
        check("wind sway positive at node 5", dx_m is not None and dx_m > 0, f"DX = {dx_m} m")
        check("display units convert m -> mm", dx_m is not None and dx_mm is not None
              and close(dx_mm, dx_m * 1000, 1e-4), f"{dx_m} m / {dx_mm} mm")

        forces = tool("query_results_table", result_type="beam_end_forces",
                      load_cases_or_combos=["2"], filters={"member": "5"})
        check("member end forces returned", len(rows(forces)) == 2)
        tool("query_results_table", result_type="node_displacements", max_rows=3,
             filters={"sort_by": "RES"})

        summary = tool("get_analysis_summary", result_type="support_reactions")
        check("reaction summary", summary.get("status") == "ok")
        drift = tool("get_analysis_summary", result_type="story_drifts", load_cases=["3"])
        check("story drift derived", drift.get("status") == "ok")
        tool("get_analysis_summary", result_type="node_displacements")
        tool("get_analysis_summary", result_type="modal_frequencies")   # expected: no modes

        # 4. guardrail: edits refused while results exist ------------------------
        out = tool("create_beam_element", start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
                   section_name="IPE300")
        check("edit refused while results exist", out.get("status") == "confirmation_required")

        # 5. working units kN_mm, then write in other units ----------------------
        out = tool("set_units", unit_preset="kN_mm", confirm_invalidate_results=True)
        check("set_units kN_mm", out.get("input_units", {}).get("preset") == "kN_mm",
              dump(out.get("input_units")))

        out = tool("create_beam_element", start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
                   section_name="IPE300", material_name="STEEL", units="kN_m",
                   confirm_invalidate_results=True)
        ok = out.get("status") == "ok"
        check("create beam (reuses node 5)", ok and out["start_node"] == {"id": 5, "created": False},
              dump({k: out.get(k) for k in ("member_id", "start_node", "end_node", "section",
                                             "material", "warnings")}))
        new_member = out.get("member_id")
        new_node = out.get("end_node", {}).get("id")
        if new_node:
            st0 = bridge.get_model_status()      # (re)attach, as every tool call does
            xyz = bridge.submit("_node_xyz", new_node).result()
            base_len = 0.0254 if st0.get("base_unit_system", {}).get("length") == "in" else 1.0
            xyz_m = [v * base_len for v in xyz]
            check("new node stored at (3, 9, 0) m", all(close(a, b, 1e-4)
                  for a, b in zip(xyz_m, (3.0, 9.0, 0.0))), f"{xyz} base units = {xyz_m} m")
        st = tool("get_model_status")
        check("working units restored to kN_mm after write",
              st.get("input_units", {}).get("preset") == "kN_mm", dump(st.get("input_units")))

        out = tool("create_beam_element", start_xyz=[6000, 6000, 0], end_xyz=[3000, 9000, 0],
                   section_name="European:HE200B", units="kN_mm", confirm_invalidate_results=True)
        check("create beam from table section in mm",
              out.get("status") == "ok" and out.get("end_node", {}).get("created") is False,
              dump({k: out.get(k) for k in ("member_id", "start_node", "end_node", "section")}))

        out = tool("create_beam_element", start_xyz=[0, 6, 0], end_xyz=[3, 9, 0],
                   section_name="IPE300", confirm_invalidate_results=True)
        check("duplicate member refused", out.get("status") == "error")

        # 6. loads ---------------------------------------------------------------
        if new_member:
            out = tool("assign_point_or_member_load", target_type="member",
                       object_ids=[new_member], load_case="LIVE", values=[-2.0],
                       direction="GY", load_type="uniform", units="kN_m",
                       confirm_invalidate_results=True)
            check("member UDL", out.get("status") == "ok", out.get("verification", ""))
            out = tool("assign_point_or_member_load", target_type="member",
                       object_ids=[new_member], load_case="LIVE", values=[-3.0, 1000],
                       direction="GY", load_type="concentrated", units="kN_mm",
                       confirm_invalidate_results=True)
            check("member point load", out.get("status") == "ok", out.get("verification", ""))
            out = tool("assign_point_or_member_load", target_type="member",
                       object_ids=[5], load_case="LIVE", values=[-1.0, -4.0],
                       direction="GY", load_type="distributed", confirm_invalidate_results=True)
            check("member trapezoidal load", out.get("status") == "ok", out.get("verification", ""))
        if new_node:
            out = tool("assign_point_or_member_load", target_type="node", object_ids=[new_node],
                       load_case="WIND X", values=[2.248089], direction="GX", units="kip_ft",
                       confirm_invalidate_results=True)       # 2.248089 kip = 10.0 kN
            check("nodal load in kip", out.get("status") == "ok", out.get("verification", ""))
        out = tool("assign_point_or_member_load", target_type="node", object_ids=[6],
                   load_case="NOTIONAL", values=[1.0], direction="GX",
                   create_load_case_if_missing=True, confirm_invalidate_results=True)
        check("new load case created", out.get("load_case", {}).get("created") is True)

        # 7. save, re-analyse, verify equilibrium with the new loads -------------
        tool("open_or_save_model", action="save")
        out = tool("run_analysis", confirm_overwrite_results=True)
        check("re-analysis completed", out.get("outcome") == "completed",
              f"{out.get('outcome')} {out.get('analysis_status')}")

        # LIVE now: 60 + 2 kN/m x 3*sqrt(2) m + 3 kN + trapezoid (1+4)/2 x 6 m
        expected_live = 60 + 2 * 3 * 2 ** 0.5 + 3 + 2.5 * 6
        live = tool("query_results_table", result_type="support_reactions",
                    load_cases_or_combos=["LIVE"])
        fy = sum(r["FY"] for r in rows(live))
        check(f"LIVE equilibrium after edits = {expected_live:.3f} kN", close(fy, expected_live, 0.005),
              f"sum FY = {fy}")
        wind = tool("query_results_table", result_type="support_reactions",
                    load_cases_or_combos=["WIND X"])
        fx = sum(r["FX"] for r in rows(wind))
        check("WIND equilibrium after kip load = -30 kN", close(fx, -30.0, 0.005), f"sum FX = {fx}")
        st = tool("get_model_status")
        check("units still kN_mm at the end", st.get("input_units", {}).get("preset") == "kN_mm")
        raw_probes(bridge)
    except Exception:                            # noqa: BLE001
        log("\n!!! test aborted\n" + traceback.format_exc())
        failed.append("aborted")
    finally:
        bridge.close()
        log(f"\nRESULT: {len(passed)} passed, {len(failed)} failed")
        for name in failed:
            log(f"  failed: {name}")
        log("LIVE TEST FINISHED")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
