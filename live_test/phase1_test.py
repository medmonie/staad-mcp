"""
phase1_test.py  (roadmap Phase 1 exit gate)
===========================================

Builds a two-bay portal frame from no file through the MCP tools, analyses it,
and checks every support reaction against a hand calculation within 1 %.

Frame (kN, m): bays 2 x 6 m, columns 4 m. Columns HE200B, rafters IPE300
(European table), material S275 defined by the test (E 205 GPa, 77.0 kN/m3).
Fixed bases; rafters pinned at both ends (MZ released), so the rafters are
simply supported and the columns are cantilevers.

Load cases: DEAD (self-weight), LIVE (-10 kN/m on both rafters), WIND (10 kN
at the left column top). Combinations: 1.4D, 1.2D+1.6L, 1.2D+1.0L+1.6W.

Hand check
- DEAD: column weight Wc = 4 A_c g; rafter weight Wr = 6 A_r g. Outer bases
  carry Wc + Wr/2, the middle base Wc + Wr.
- LIVE: 30, 60, 30 kN (simply supported rafters).
- WIND: the pinned rafters tie three equal cantilevers, so each base takes
  10/3 kN of shear and 4 x 10/3 kN-m of moment (rafter axial shortening is
  0.3 % of the column flexibility, inside the tolerance).

Writes live_test/phase1_log.txt and live_test/benchmarks.md.
"""

from __future__ import annotations

import asyncio
import faulthandler
import glob
import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "server"))

import tools_impl as server                       # noqa: E402

LOG = os.path.join(HERE, "phase1_log.txt")
BENCH = os.path.join(HERE, "benchmarks.md")
WORK_DIR = os.path.join(HERE, "work")
MODEL = os.path.join(WORK_DIR, time.strftime("phase1_%Y%m%d_%H%M%S.std"))

A_COLUMN = 78.1e-4          # HE200B, m2
A_RAFTER = 53.8e-4          # IPE300, m2
GAMMA = 77.0                # kN/m3 (material defined by this test)
TOL = 0.01                  # 1 %

passed: list[str] = []
failed: list[str] = []
bench_rows: list[str] = []


def log(text: str = "") -> None:
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def tool(tool_name: str, /, **kwargs) -> dict:
    started = time.perf_counter()
    log(f"\n--> {tool_name}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})")
    try:
        out = asyncio.run(getattr(server, tool_name)(**kwargs))
    except Exception:                            # noqa: BLE001
        out = {"status": "python_exception", "traceback": traceback.format_exc()}
    text = json.dumps(out, indent=1, default=str)
    log(f"[{time.perf_counter() - started:.2f} s] " +
        (text if len(text) < 5000 else text[:5000] + "\n... (truncated)"))
    return out


def check(label: str, ok: bool, detail: str = "") -> bool:
    (passed if ok else failed).append(label)
    log(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}")
    return ok


def bench(label: str, expected: float, got: float | None, tol: float = TOL) -> None:
    """Compare against a hand value and record the row for benchmarks.md."""
    if got is None:
        check(label, False, "no value")
        bench_rows.append(f"| {label} | {expected:.4g} | - | - | {tol:.0%} | FAIL |")
        return
    diff = abs(got - expected) / max(abs(expected), 1e-9)
    ok = diff <= tol
    check(label, ok, f"expected {expected:.5g}, STAAD {got:.5g}, diff {diff:.3%}")
    bench_rows.append(f"| {label} | {expected:.5g} | {got:.5g} | {diff:.3%} | {tol:.0%} | "
                      f"{'PASS' if ok else 'FAIL'} |")


def clean_work_folder() -> None:
    """Keep only the latest run per benchmark (files STAAD.Pro holds open are skipped)."""
    for prefix in ("phase1_", "portal_frame_"):
        runs = sorted({os.path.splitext(p)[0] for p in glob.glob(os.path.join(WORK_DIR, prefix + "*"))
                       if os.path.splitext(p)[0][-15:].replace("_", "").isdigit()})
        for stem in runs[:-1]:
            for path in glob.glob(stem + ".*") + glob.glob(stem + "_*"):
                try:
                    os.remove(path)
                except OSError:
                    pass


def reactions(case: str) -> dict[int, dict]:
    out = tool("query_results_table", result_type="support_reactions",
               load_cases_or_combos=[case], filters={"units": "kN_m"}, max_rows=50)
    return {r["node"]: r for r in out.get("rows", [])} if out.get("status") == "ok" else {}


def main() -> int:
    if os.path.exists(LOG):
        os.remove(LOG)
    fault = open(os.path.join(HERE, "phase1_fault.txt"), "w", encoding="utf-8")
    faulthandler.enable(fault, all_threads=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder()
    log(f"Phase 1 live test - {time.strftime('%Y-%m-%d %H:%M:%S')} - {MODEL}")
    bridge = server.get_bridge()
    try:
        # ---- 1. new model (an open test copy may be closed; anything else is refused)
        current = tool("get_model_status").get("model_file") or ""
        in_work = bool(current) and os.path.normcase(os.path.dirname(os.path.abspath(current))) \
            == os.path.normcase(WORK_DIR)
        out = tool("new_model", file_path=MODEL, units="kN_m",
                   job_info={"job_name": "MCP Phase 1 gate", "engineer": "Claude"},
                   if_model_open="switch_without_saving" if in_work else "refuse")
        if not check("new_model", out.get("status") == "ok" and out.get("counts", {}).get("nodes") == 0,
                     str(out.get("error") or out.get("message") or "")):
            return 1
        check("api_version reported", bool(out.get("api_version", {}).get("staad_build")))

        # ---- 2. material and geometry
        out = tool("define_material", name="S275", elasticity=2.05e8, poisson=0.3, density=GAMMA,
                   thermal_coefficient=1.2e-5, damping=0.03, units="kN_m")
        check("define_material read back", out.get("status") == "ok"
              and abs(out["stored"]["E"] - 2.05e8) < 1e3 and abs(out["stored"]["density"] - GAMMA) < 1e-3,
              json.dumps(out.get("stored") or out.get("error")))
        geometry = [("C1", (0, 0, 0), (0, 4, 0), "HE200B"), ("C2", (6, 0, 0), (6, 4, 0), "HE200B"),
                    ("C3", (12, 0, 0), (12, 4, 0), "HE200B"), ("R1", (0, 4, 0), (6, 4, 0), "IPE300"),
                    ("R2", (6, 4, 0), (12, 4, 0), "IPE300")]
        member: dict[str, int] = {}
        node_at: dict[tuple, int] = {}
        for name, a, b, section in geometry:
            out = tool("create_beam_element", start_xyz=list(a), end_xyz=list(b),
                       section_name=section, section_table="European", material_name="S275")
            if not check(f"create {name} ({section})", out.get("status") == "ok",
                         str(out.get("error") or "")):
                return 1
            member[name] = out["member_id"]
            node_at[a] = out["start_node"]["id"]
            node_at[b] = out["end_node"]["id"]
        bases = [node_at[(0, 0, 0)], node_at[(6, 0, 0)], node_at[(12, 0, 0)]]
        check("6 nodes and 5 members", len(node_at) == 6 and len(member) == 5)

        # ---- 3. supports and releases
        out = tool("assign_supports", node_ids=bases, support_type="fixed")
        check("fixed supports", out.get("status") == "ok", str(out.get("error") or ""))
        out = tool("assign_member_specs", member_ids=[member["R1"], member["R2"]],
                   release_start=["MZ"], release_end=["MZ"])
        check("rafter end releases read back", out.get("status") == "ok",
              str(out.get("error") or out.get("applied")))

        # ---- 4. load cases, loads, combinations
        cases = {}
        for title, kind in (("DEAD", "dead"), ("LIVE", "live"), ("WIND", "wind")):
            out = tool("define_load_case", title=title, load_type=kind)
            ok = out.get("status") == "ok" and out["load_case"]["load_type"] == kind
            check(f"load case {title} ({kind})", ok, str(out.get("error") or out.get("load_case")))
            if ok:
                cases[title] = out["load_case"]["number"]
        out = tool("add_self_weight", load_case="DEAD", direction="Y", factor=-1.0)
        check("self-weight", out.get("status") == "ok", str(out.get("error") or ""))
        out = tool("assign_point_or_member_load", target_type="member",
                   object_ids=[member["R1"], member["R2"]], load_case="LIVE", values=[-10.0],
                   direction="GY", load_type="uniform")
        check("LIVE UDL", out.get("status") == "ok", out.get("verification", ""))
        stored = out.get("stored_on_first_entity")
        check("LIVE UDL stored value read back", bool(stored) and stored.get("matches_request") is True,
              json.dumps(stored))
        out = tool("assign_point_or_member_load", target_type="node",
                   object_ids=[node_at[(0, 4, 0)]], load_case="WIND", values=[10.0], direction="GX")
        stored = out.get("stored_on_first_entity")
        check("WIND nodal load (value read back)", out.get("status") == "ok"
              and bool(stored) and stored.get("matches_request") is True, json.dumps(stored))
        combos = {}
        for title, terms in (("1.4D", [("DEAD", 1.4)]), ("1.2D+1.6L", [("DEAD", 1.2), ("LIVE", 1.6)]),
                             ("1.2D+1.0L+1.6W", [("DEAD", 1.2), ("LIVE", 1.0), ("WIND", 1.6)])):
            out = tool("define_combination", title=title,
                       terms=[{"load_case": c, "factor": f} for c, f in terms])
            ok = out.get("status") == "ok" and out["combination"]["verified"]
            check(f"combination {title}", ok, str(out.get("error") or out.get("combination")))
            if ok:
                combos[title] = (out["combination"]["number"], terms)

        defs = tool("list_definitions")
        types = {i["title"]: i.get("load_type") for i in defs.get("primary_load_cases", {}).get("items", [])}
        check("list_definitions load types", types == {"DEAD": "dead", "LIVE": "live", "WIND": "wind"},
              str(types))
        attrs = {i["member"]: i for i in defs.get("member_attributes", {}).get("items", [])}
        check("list_definitions member releases",
              attrs.get(member["R1"], {}).get("release_start") == ["MZ"]
              and attrs.get(member["R2"], {}).get("release_end") == ["MZ"], str(attrs))

        # ---- 5. stability + analysis
        out = tool("check_stability", add_perform_analysis_if_missing=True)
        check("check_stability: stable", out.get("status") == "ok" and out.get("stable") is True,
              json.dumps({k: out.get(k) for k in ("stable", "unstable_nodes", "analysis_outcome",
                                                  "warnings", "error")}))

        # ---- 6. hand checks (the exit gate)
        wc, wr = 4 * A_COLUMN * GAMMA, 6 * A_RAFTER * GAMMA
        hand = {
            "DEAD": {bases[0]: wc + wr / 2, bases[1]: wc + wr, bases[2]: wc + wr / 2},
            "LIVE": {bases[0]: 30.0, bases[1]: 60.0, bases[2]: 30.0},
        }
        results = {c: reactions(c) for c in ("DEAD", "LIVE", "WIND")}
        for case in ("DEAD", "LIVE"):
            for i, node in enumerate(bases):
                got = results[case].get(node, {}).get("FY")
                bench(f"{case} FY at base {i + 1} (node {node}), kN", hand[case][node], got)
            bench(f"{case} total FY, kN", sum(hand[case].values()),
                  sum(r["FY"] for r in results[case].values()) if results[case] else None)
        bench("WIND total FX, kN", -10.0,
              sum(r["FX"] for r in results["WIND"].values()) if results["WIND"] else None)
        for i, node in enumerate(bases):
            row = results["WIND"].get(node, {})
            bench(f"WIND FX at base {i + 1}, kN", -10.0 / 3, row.get("FX"))
            bench(f"WIND |MZ| at base {i + 1}, kN-m", 40.0 / 3,
                  abs(row["MZ"]) if "MZ" in row else None)
        for title, (number, terms) in combos.items():
            got = reactions(str(number))
            for i, node in enumerate(bases):
                expected_fy = sum(f * (hand[c][node] if c in hand else 0.0) for c, f in terms)
                bench(f"{title} FY at base {i + 1}, kN", expected_fy, got.get(node, {}).get("FY"))
            if any(c == "WIND" for c, _ in terms):
                bench(f"{title} total FX, kN", -16.0,
                      sum(r["FX"] for r in got.values()) if got else None)

        # ---- 7. after the gate: remaining Phase 1 read-backs on the same model
        out = tool("assign_supports", node_ids=[bases[1]], support_type="fixed_but", released=["MZ"],
                   confirm_invalidate_results=True)
        check("fixed_but (MZ released) read back", out.get("status") == "ok",
              json.dumps(out.get("nodes") or out.get("error")))
        out = tool("assign_supports", node_ids=[bases[2]], support_type="pinned",
                   confirm_invalidate_results=True)
        check("pinned read back", out.get("status") == "ok", json.dumps(out.get("nodes") or out.get("error")))
        out = tool("assign_member_specs", member_ids=[member["C3"]], beta_angle=90.0,
                   confirm_invalidate_results=True)
        check("beta angle read back", out.get("status") == "ok", str(out.get("error") or out.get("applied")))
        out = tool("create_beam_element", start_xyz=[0, 0, 0], end_xyz=[6, 4, 0], section_name="IPE300",
                   material_name="S275", confirm_invalidate_results=True)
        brace = out.get("member_id")
        if brace:
            out = tool("assign_member_specs", member_ids=[brace], member_type="truss",
                       confirm_invalidate_results=True)
            check("truss member read back", out.get("status") == "ok", str(out.get("error") or ""))
        out = tool("check_stability", confirm_overwrite_results=True)
        check("modified frame still stable", out.get("status") == "ok" and out.get("stable") is True,
              json.dumps({k: out.get(k) for k in ("stable", "unstable_nodes", "warnings")}))
        middle = reactions("WIND").get(bases[1], {})
        check("middle base MZ released (|MZ| < 0.01 kN-m)", "MZ" in middle and abs(middle["MZ"]) < 0.01,
              json.dumps(middle))
        right = reactions("WIND").get(bases[2], {})
        check("right base pinned (|MZ| < 0.01 kN-m)", "MZ" in right and abs(right["MZ"]) < 0.01,
              json.dumps(right))

        # ---- 8. guardrail still holds for new tools
        out = tool("define_load_case", title="SNOW", load_type="snow")
        check("new tools refuse while results exist", out.get("status") == "confirmation_required")
        tool("open_or_save_model", action="save")
    except Exception:                            # noqa: BLE001
        log("\n!!! test aborted\n" + traceback.format_exc())
        failed.append("aborted")
    finally:
        bridge.close()
        from harness import write_bench_section
        write_bench_section(
            "phase1", "Phase 1 exit gate: two-bay portal frame",
            f"Run {time.strftime('%Y-%m-%d %H:%M')} on {os.path.basename(MODEL)}. Hand values from "
            "the frame description in live_test/phase1_test.py (HE200B A = "
            f"{A_COLUMN * 1e4:.1f} cm2, IPE300 A = {A_RAFTER * 1e4:.1f} cm2, {GAMMA} kN/m3).",
            list(bench_rows))
        log(f"\nRESULT: {len(passed)} passed, {len(failed)} failed")
        for name in failed:
            log(f"  failed: {name}")
        log("PHASE 1 TEST FINISHED")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
