"""
mcp_tool_test.py  (gate of the 0.6.0 port to the CSI / Revit / Civil 3D method)
===============================================================================

Starts the server the way Claude Desktop does - as a separate process over stdio, either the packaged exe
(argument 1) or server\\server.py with this Python - and drives STAAD.Pro only through the ONE `staad` tool:

* the tool list is exactly one tool, `staad(action, params)`, whose description lists the actions and points to help
* help returns the parameters of an action; unknown parameters are refused
* dry_run changes nothing (model counts unchanged; an input-file edit returns its diff, the file is unchanged)
* snapshot copies the model before an edit; every edit that ran is in Documents\\StaadMcp\\change_log.jsonl
* a one-bay portal frame built through the tool: self-weight and live-load reactions against the hand sum
* allow_unlock: an edit on the analysed model answers confirmation_required without it
* set_design_settings (default AISC 360-16) + run_design: STAAD.Pro's engine checks the frame; the governing
  member, ratio and clause match the output file
* call_api_read and get_analysis_log

    server\\.venv\\Scripts\\python live_test\\mcp_tool_test.py [path of staad-mcp-server.exe]
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from harness import WORK_DIR, Run, clean_work_folder, write_bench_section  # noqa: E402

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

STAMP = time.strftime("%Y%m%d_%H%M%S")
MODEL = os.path.join(WORK_DIR, f"mcptool_{STAMP}.std")
OUTPUT = os.environ.get("STAAD_MCP_OUTPUT") or os.path.join(os.path.expanduser("~"), "Documents", "StaadMcp")
r = Run("mcp_tool")

A_HE200B, A_IPE300, GAMMA = 78.1e-4, 53.8e-4, 77.0


def server_params() -> StdioServerParameters:
    env = {**os.environ, "STAAD_MCP_OPEN_TIMEOUT": "300", "STAAD_MCP_PROGRESS_EVERY": "1"}
    if len(sys.argv) > 1:
        return StdioServerParameters(command=sys.argv[1], args=[], env=env)
    return StdioServerParameters(command=sys.executable, args=[os.path.join(ROOT, "server", "server.py")], env=env)


class Tool:
    def __init__(self, session: ClientSession):
        self.session = session

    async def __call__(self, action: str, /, _progress=None, **params):
        started = time.perf_counter()
        r.log(f"\n--> staad({action}, {json.dumps(params, default=str)[:600]})")
        result = await self.session.call_tool("staad", {"action": action, "params": params},
                                              progress_callback=_progress)
        text = result.content[0].text if result.content else "{}"
        try:
            out = json.loads(text)
        except ValueError:
            out = {"status": "unparsed", "text": text}
        out["_is_error"] = bool(result.isError)
        r.log(f"[{time.perf_counter() - started:.2f} s] " + (text if len(text) < 3000 else text[:3000] + " ..."))
        return out


def change_log_since(t0: float) -> list[dict]:
    path = os.path.join(OUTPUT, "change_log.jsonl")
    if not os.path.exists(path):
        return []
    lines = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if time.mktime(time.strptime(entry["time"], "%Y-%m-%dT%H:%M:%S")) >= t0 - 1:
                lines.append(entry)
    return lines


async def scenario() -> None:
    t0 = time.time()
    async with stdio_client(server_params()) as (read, write):
        async with ClientSession(read, write) as session:
            info = await session.initialize()
            r.log(f"server {info.serverInfo.name} {info.serverInfo.version}")
            tools = (await session.list_tools()).tools
            r.check("one tool named staad", [t.name for t in tools] == ["staad"], str([t.name for t in tools]))
            desc = tools[0].description or ""
            r.check("description lists the actions and points to help",
                    "action='help'" in desc and "- run_design:" in desc and "allow_unlock" in desc,
                    f"{len(desc)} characters")
            staad = Tool(session)

            out = await staad("help", topic="set_design_settings")
            r.check("help gives an action's parameters",
                    "allow_unlock" in (out.get("set_design_settings") or {}).get("params", {}))
            out = await staad("get_model_status", bogus=1)
            r.check("unknown parameter refused", out["_is_error"]
                    and out["error"]["code"] == "invalid_parameters")

            # ---- build a one-bay portal frame through the tool
            out = await staad("new_model", file_path=MODEL, units="kN_m",
                              job_info={"job_name": "MCP 0.6.0 tool gate", "engineer": "Claude"},
                              if_model_open="switch_without_saving")
            if not r.check("new model", out.get("status") == "ok", str(out.get("error"))):
                return
            out = await staad("define_material", name="S275", elasticity=2.05e8, poisson=0.3,
                              density=GAMMA, dry_run=True)
            status = await staad("get_model_status")
            r.check("dry_run: checks passed, nothing changed",
                    out.get("dry_run") is True and out.get("changed") is False
                    and out.get("would_call", "").startswith("Property."), str(out.get("would_call")))
            out = await staad("define_material", name="S275", elasticity=2.05e8, poisson=0.3, density=GAMMA)
            r.check("material defined", out.get("status") == "ok", str(out.get("error")))
            out = await staad("generate_frame_grid", x_spacings=[6.0], storey_heights=[4.0],
                              column_section="HE200B", beam_section="IPE300", section_table="European",
                              material_name="S275", base_support="fixed")
            r.check("frame grid built", out.get("status") == "ok", str(out.get("error")))
            beams = str(out.get("beams_x", "3"))
            beams = int(beams) if beams.isdigit() else beams
            await staad("open_or_save_model", action="save")
            out = await staad("define_load_case", title="DEAD", load_type="dead", snapshot=True)
            snap = (out.get("snapshot") or {}).get("snapshot", "")
            r.check("snapshot taken before the edit", out.get("status") == "ok" and os.path.isfile(snap)
                    and "_staad_mcp_snapshots" in snap, snap)
            await staad("add_self_weight", load_case="DEAD")
            await staad("define_load_case", title="LIVE", load_type="live")
            out = await staad("assign_point_or_member_load", target_type="member", object_ids=[beams],
                              load_case="LIVE", values=[-10.0], direction="GY", load_type="uniform")
            r.check("live load on the beam", out.get("status") == "ok", str(out.get("error")))
            await staad("define_combination", title="1.2D+1.6L",
                        terms=[{"load_case": "DEAD", "factor": 1.2}, {"load_case": "LIVE", "factor": 1.6}])
            heard: list = []

            async def on_progress(progress, total, message):
                heard.append((progress, message))

            out = await staad("check_stability", _progress=on_progress, add_perform_analysis_if_missing=True)
            r.check("stable and analysed through the tool", out.get("stable") is True, str(out.get("error")))
            r.check("progress notifications over stdio while STAAD.Pro works", len(heard) >= 1,
                    f"{len(heard)} notification(s): {heard[:2]}")
            out = await staad("get_analysis_summary", result_type="support_reactions", units="kN_m")
            totals = {row.get("load_case_title"): row for row in
                      (out.get("summary") or {}).get("totals_per_load_case", [])}
            r.bench("Tool gate: DEAD sum FY = self-weight (kN)",
                    GAMMA * (2 * 4 * A_HE200B + 6 * A_IPE300), (totals.get("DEAD") or {}).get("sum_FY"), 0.01)
            r.bench("Tool gate: LIVE sum FY = 10 kN/m x 6 m (kN)", 60.0,
                    (totals.get("LIVE") or {}).get("sum_FY"), 0.005)

            # ---- locked model
            out = await staad("define_load_case", title="WIND", load_type="wind")
            r.check("analysed model answers confirmation_required without allow_unlock",
                    out.get("status") == "confirmation_required")

            # ---- design through STAAD.Pro's engine
            out = await staad("get_design_settings")
            r.check("no design yet; default code AISC 360-16",
                    out.get("steel_design") is None and (out.get("steel_codes") or {}).get("default") == "AISC 360-16")
            before = open(MODEL, encoding="utf-8", errors="ignore").read()
            out = await staad("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000},
                                                                  {"parameter": "TRACK", "value": 2}],
                              dry_run=True, allow_unlock=True)
            r.check("design dry_run returns the diff; file unchanged",
                    out.get("preview") == "complete" and "+CODE AISC UNIFIED 2016" in out.get("diff", [])
                    and open(MODEL, encoding="utf-8", errors="ignore").read() == before, str(out.get("message")))
            out = await staad("set_design_settings", parameters=[{"parameter": "FYLD", "value": 275000},
                                                                  {"parameter": "TRACK", "value": 2}],
                              allow_unlock=True)
            r.check("design defined (default AISC 360-16)", out.get("code") == "AISC 360-16"
                    and out.get("code_source") == "default", str(out.get("error")))
            out = await staad("run_design", snapshot=True)
            design = out.get("design") or {}
            gov = design.get("governing") or {}
            r.check("run_design: STAAD.Pro checked every member", design.get("members_checked") == 3,
                    str(out.get("error", design)))
            anl = open(os.path.splitext(MODEL)[0] + ".ANL", encoding="latin-1").read()
            raw = {int(m.group(1)): (float(m.group(2)), m.group(3)) for m in re.finditer(
                r"Member No:\s*(\d+).*?Ratio:\s*([\d.]+).*?Ref:\s*(\S+(?: \S+)*?)\s{2,}", anl, re.S)}
            top = max(raw, key=lambda k: raw[k][0]) if raw else None
            r.check("governing member, ratio and clause match the output file",
                    top is not None and gov.get("member") == top and abs(gov.get("ratio", -1) - raw[top][0]) < 6e-4
                    and gov.get("clause") == raw[top][1], f"tool {gov}, output {raw.get(top)}")
            r.check("OpenSTAAD ratio agrees with the output file", out.get("mismatches") == [])

            out = await staad("open_or_save_model", action="open", file_path=r"\\localhost\c$\x.std")
            r.check("network path refused", out["_is_error"] and "network" in out["error"]["message"])

            # ---- reads
            out = await staad("call_api_read", object="Geometry", method="GetNodeCount")
            r.check("call_api_read GetNodeCount = 4", out.get("return_value") == 4, str(out))
            out = await staad("call_api_read", object="Geometry", method="GetNodeCoordinates",
                              args=[2, {"out": "double"}, {"out": "double"}, {"out": "double"}])
            r.check("call_api_read with declared outputs", len(out.get("outputs", {})) == 3, str(out))
            out = await staad("get_analysis_log")
            r.check("analysis log read", out.get("status") == "ok" and out.get("instabilities") == [],
                    str(out.get("error")))
            out = await staad("set_analysis_type", analysis="pdelta", iterations=20, dry_run=True,
                              allow_unlock=True)
            r.check("set_analysis_type dry_run diff", "+PDELTA 20 ANALYSIS SMALLDELTA" in out.get("diff", []),
                    str(out.get("message")))
            await staad("open_or_save_model", action="save")

    logged = [e["action"] for e in change_log_since(t0)]
    r.log(f"change log: {logged}")
    r.check("change log has every edit that ran, no dry runs",
            "generate_frame_grid" in logged and "run_design" in logged and "set_design_settings" in logged
            and logged.count("set_design_settings") == 1 and logged.count("define_material") == 1, str(logged))


def main() -> int:
    os.makedirs(WORK_DIR, exist_ok=True)
    clean_work_folder(("mcptool_",))
    r.log(f"MCP tool gate - {time.strftime('%Y-%m-%d %H:%M:%S')}  server: "
          f"{sys.argv[1] if len(sys.argv) > 1 else 'server.py'}")
    try:
        asyncio.run(scenario())
    except Exception:  # noqa: BLE001
        import traceback
        r.check("no unexpected exception", False, traceback.format_exc())
    finally:
        write_bench_section("mcp_tool", "0.6.0: the single staad tool over stdio",
                            f"Run {time.strftime('%Y-%m-%d %H:%M')}. One-bay portal frame 6 x 4 m, HE200B columns, "
                            f"IPE300 beam, S275 ({GAMMA} kN/m3), built and checked through the staad tool only.",
                            r.bench_rows)
    return r.finish("MCP TOOL TEST")


if __name__ == "__main__":
    sys.exit(main())
