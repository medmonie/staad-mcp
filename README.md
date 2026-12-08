# STAAD.Pro MCP server

Connects an MCP client (Claude Desktop, Codex, Gemini CLI, Google Antigravity or any other) to a **locally
running Bentley STAAD.Pro** through **OpenSTAAD**: read the model, build frames and plate models, assign loads, run the analysis,
read results, and run **STAAD.Pro's own steel design** with the code you choose (default AISC 360-16).

Version 0.6 uses the same method as the author's CSI (ETABS, SAP2000, SAFE), Revit and Civil 3D MCP
servers: **one tool, `staad(action, params)`**, with `help`, strict parameters, `dry_run`, snapshots, a
change log, `call_api_read`, and a one-exe package with `install.bat`.

> **Validation status (0.6.1, 7 Dec 2026).** Tested live on STAAD.Pro 2025 (25.0.0.539) after the code-audit
> fixes; hand checks and tolerances are in `live_test\benchmarks.md`.
> - Phase 1 gate passed; Phase 2 gate 35/35 (40 x 8 x 3.5 m tank, loads balance exactly, groups); Phase 3
>   gate 48/48 on a 0.25 m mesh (10,496 plates with the duplicate-plate check; wall moment within
>   0.4-1.5%; modal 0.65%); Phase 4 54/54 (P-Delta 0.34%, buckling 0.14%, AISC check matches the output
>   file and OpenSTAAD; code switching); original regression 34/34.
> - Single-tool gate (`live_test\mcp_tool_test.py`), the server started over stdio as Claude does: 27/27 on
>   both `server.py` and the packaged exe (reactions exact, AISC check matches the output file, progress
>   notifications during the analysis, network path refused). Offline suite: 128 tests.
>
> **0.8.1 (audit fixes; Gemini CLI and Antigravity), 8 Dec 2026:** the fixes of two code audits of 0.8.0 and
> two more clients (`CHANGELOG.md`, `docs/AUDIT_2_REVIEW.md`). Offline suite: 237 tests. Full regression on 0.8.1
> (`run_all.bat`, 8 Dec 2026 12:13-12:32): Phases 1-5, 3B, 4B, the single-tool gate and the original regression,
> 329 checks, 0 failed.
>
> **0.8.0 (Phase 5), 7 Dec 2026:** Phase 5 gate 24/24 (wind definition and loading through
> `apply_std_commands`, STAAD.Pro's generator 0.000 % from the hand values, pictures and HTML report).
> Offline suite: 166 tests. Full regression on 0.8.0 (`run_all.bat`, 7 Dec 2026 21:45-22:06): Phases 1-5,
> 3B, 4B, the single-tool gate and the original regression, 329 checks, 0 failed.
>
> **0.7.0 (Phases 3B and 4B), 7 Dec 2026:** Phase 3B gate 21/21 (wall-strip base line 1143.3 kN-m and
> 980 kN, 0.000 %; plate nodal moment = support reaction; rafter section displacement 0.56 %), Phase 4B
> gate 29/29 (API route, REPEAT LOAD = LOAD COMB 0.000 %, design through the API agrees with the output
> file, DAM). Offline suite: 150 tests. Full regression after these changes (`run_all.bat`, 7 Dec 2026
> 20:29-20:46): Phase 1 57/57, Phase 2 35/35, Phase 3 48/48, Phase 4 54/54, 3B 21/21, 4B 29/29,
> single-tool gate 27/27, original regression 34/34. What OpenSTAAD 2025 accepts: `docs/OPENSTAAD_2025_PROBE.md`.
>
> Other STAAD.Pro versions are untested: run `tools\smoke_check.py`, `live_test\api_inventory.py` and
> the live tests there first.

## Contents

1. Install (package)  2. Development setup  3. Using the tool  4. Actions  5. Design: STAAD.Pro's engine
6. Repository layout  7. Units  8. Guardrails  9. Connection  10. Settings  11. Troubleshooting
12. STAAD.Pro 2025 behaviours  13. Known limits  14. Version history  15. Licence

## 1. Install (package)

Needs: Windows, STAAD.Pro (licensed; tested on 2025) and an MCP client: Claude Desktop, Codex, Gemini CLI
or Google Antigravity. No Python.

1. Quit Claude Desktop completely (tray icon > Quit).
2. Unzip `StaadMcp.zip`, double-click `install.bat` (as yourself, not as administrator). It installs
   `%LOCALAPPDATA%\StaadMcp\staad\staad-mcp-server.exe`, adds `staad` to every client it finds (other
   servers are kept; the old file is saved as `.bak-<id>`), and removes the old `staad-pro` entry:
   - Claude Desktop: `claude_desktop_config.json`, one tool `staad`;
   - Codex: `~/.codex/config.toml`;
   - Gemini CLI: `~/.gemini/settings.json` (when that file exists or `gemini` is on PATH);
   - Antigravity: `~/.gemini/config/mcp_config.json` (2.x) and `~/.gemini/antigravity/mcp_config.json` (1.x).

   Codex, Gemini CLI and Antigravity get `STAAD_MCP_SPLIT=1`: two tools, `staad_read` and `staad_edit`, so
   reading can be allowed once and each change confirmed. A value you set yourself is kept.
3. Start the client again. Open STAAD.Pro with a model and ask: "Check the STAAD model status."
   In Gemini CLI, `/mcp` lists the server and its tools; in Antigravity, see Manage MCP Servers.

`uninstall.bat` removes it again. Build the package yourself with `build_package.bat` (below).

## 2. Development setup

```
setup_server.bat                         creates server\.venv (64-bit Python 3.10+) and installs the packages
server\.venv\Scripts\python -m pytest -q tests          offline tests (no STAAD.Pro needed)
live_test\run_all.bat                    every live gate against STAAD.Pro (about 25 minutes)
live_test\run_mcp_tool.bat [exe]         the single-tool gate, over stdio, on server.py or the built exe
server\.venv\Scripts\python server\server.py --configure-clients   point the installed clients at this checkout
build_package.bat                        tests, exe (PyInstaller, pinned by server\requirements.lock), dist\StaadMcp.zip
publish_to_github.bat                    one commit to github.com/medmonie/staad-mcp
```

Coming from 0.5.x (server files in the folder root)? Run `migrate_layout.bat` once: it moves the old
root files and `.venv` to `_old_layout\` (nothing is deleted), then run `setup_server.bat`.

## 3. Using the tool

```json
{"action": "help"}                                         every action, grouped, read or edit
{"action": "help", "params": {"topic": "get_results"}}     one action's parameters
{"action": "get_model_status"}
{"action": "assign_supports", "params": {"node_ids": [1, 4], "support_type": "fixed", "dry_run": true}}
```

- Parameters are strict: an unknown or mistyped parameter is refused (`invalid_parameters`) with a
  pointer to `help`.
- Edit actions take `dry_run` (checks only, nothing changes) and `allow_unlock` (needed when the
  model has analysis results). Most take `snapshot`.
- `call_api_read` calls any OpenSTAAD `Get*` / `Is*` / `Are*` / `Count*` method of one object
  (Root, Geometry, Property, Load, Support, Output, Command, View, Table) for what no action covers;
  output arguments are declared as `{"out": "double"}` etc.
- Answers carry `status` (`ok`, `error`, `confirmation_required`); errors carry a `code` (for example
  `invalid_parameters`, `busy`, `analysis_running`), a
  `message` and a `hint`.
- With `STAAD_MCP_SPLIT=1` the server serves `staad_read` and `staad_edit` instead, so a client can
  allow reads without asking and ask before edits (the installer sets it for Codex, Gemini CLI and
  Antigravity).

## 4. Actions

Full parameters: `docs\ACTIONS.md` (generated from the code by `tools\gen_docs.py`) or `help`.

| Group | Action | Kind | What it does |
|---|---|---|---|
| Model | `get_model_status` | read | Connect to the active STAAD.Pro model and report its state. |
| Model | `open_or_save_model` | edit | Open a .std model file or save the active model. |
| Model | `new_model` | edit | Create a blank STAAD.Pro model (.std) and make it the active model. |
| Model | `set_units` | edit | Set STAAD.Pro's active working (input) units and confirm the resulting state. |
| Model | `call_api_read` | read | Read-only raw OpenSTAAD call: any Get* / Is* / Are* / Count* method no other action covers. |
| Model reading | `list_definitions` | read | List what is defined in the active model. |
| Model reading | `get_groups` | read | Groups in the model (node, member, plate, solid) with their entities on request. |
| Model reading | `get_selected` | read | Return the nodes, members and plates currently selected in the STAAD.Pro window. |
| Model reading | `inspect_topology` | read | Topology checks: members at nodes, unconnected nodes, free plate edges, duplicate nodes. |
| Definitions | `define_material` | edit | Define an isotropic material and optionally assign it to members. |
| Definitions | `define_load_case` | edit | Create a primary load case with a load type and return its number. |
| Definitions | `add_self_weight` | edit | Add a self-weight load to a primary load case (SELFWEIGHT Y -1 by default). |
| Definitions | `define_combination` | edit | Create a load combination from primary load cases and factors. |
| Definitions | `define_repeat_load` | edit | Create a primary load case that is a REPEAT LOAD of other primary cases (Load.AddRepeatLoad). |
| Objects | `create_nodes` | edit | Create many nodes in one call and return their numbers, in input order. |
| Objects | `create_members` | edit | Create many members in one call; one section and material are assigned to all. |
| Objects | `create_beam_element` | edit | Create one beam/member between two points and assign its section (and material). |
| Objects | `generate_frame_grid` | edit | Build a regular frame: bays x storeys (x frames along Z) from spacings. |
| Objects | `create_plates` | edit | Create plates: meshed rectangles/quadrilaterals from 4 corners, or explicit incidences. |
| Objects | `assign_supports` | edit | Create a support and assign it to nodes, replacing any support already there. |
| Objects | `assign_member_specs` | edit | Assign end releases, a member type or a beta angle to members. |
| Objects | `assign_plate_thickness` | edit | Create a plate thickness property (and optionally a material) and assign it; read back. |
| Objects | `set_group` | edit | Create a group of nodes, members, plates or solids, read back. |
| Objects | `select_objects` | edit | Select entities in the STAAD.Pro window so the user can see them. The model is unchanged. |
| Loads | `assign_point_or_member_load` | edit | Assign nodal forces/moments or member point, uniform or trapezoidal loads. |
| Loads | `assign_plate_pressure` | edit | Apply a uniform or hydrostatic pressure to plates in a primary load case. |
| Geometry | `edit_geometry` | edit | Delete nodes, members or plates; split a member; or merge coincident nodes. |
| Analysis | `get_analysis_setup` | read | What the model's input file says about analysis and design: the analysis command, modal settings, LOAD COMB / REPEAT LOAD counts and steel design blocks, and whether the current results are stale (the input was edited after the last analysis). |
| Analysis | `get_analysis_log` | read | Diagnostics of the last analysis from STAAD.Pro's output file (.ANL): instabilities by joint and direction, warnings, errors (for example a missing licence for an analysis option), the analysis status, when the output was written, and whether it is stale (the input was edited after it). Runs nothing. |
| Analysis | `set_analysis_type` | edit | Set the analysis the model runs: linear, P-Delta, buckling or modal. |
| Analysis | `run_analysis` | edit | Run the STAAD.Pro analysis on the active model and report the outcome. |
| Analysis | `check_stability` | edit | Run the analysis and report whether the structure is stable. |
| Results | `list_available_results` | read | Inspect which results and model sections can be queried right now. |
| Results | `get_results` | read | Query analysis results as a bounded table of structured records. |
| Results | `get_analysis_summary` | read | Return a concise, engineering-ready summary of one result category. |
| Results | `get_buckling_factors` | read | Buckling load factors after a buckling analysis (set_analysis_type 'buckling'). |
| Design | `get_design_settings` | read | The steel design set-up in the model: the code, the CHECK CODE / SELECT command and its members, the design parameters, the units they are in, the codes this server can write (with the yield-stress parameter and the parameters each takes) and the default code (AISC 360-16). |
| Design | `set_design_settings` | edit | Set up, change or switch the model's steel design. STAAD.Pro's own design engine does the check when run_analysis runs; this tool only writes the design commands (the PARAMETER block the STAAD.Pro design dialog writes) and never computes a ratio. |
| Design | `run_design` | edit | Run STAAD.Pro's analysis, which runs the steel design set in the model (set_design_settings), and return the design summary: governing member with its ratio, clause and load case, failing members, members over ratio_limit, clauses grouped. In STAAD.Pro the design is part of the analysis run. |
| Design | `get_design_results` | read | Steel code-check results computed by STAAD.Pro's design engine during run_analysis: unity ratio, PASS/FAIL, governing clause, critical load case, location and forces per member. Nothing is recomputed here. |
| Output | `snapshot_model` | edit | Copy the model file as last saved to _staad_mcp_snapshots next to the model (time-stamped). |

## 5. Design: STAAD.Pro's engine

The MCP contains no design: it never computes a ratio or picks a code, combination or parameter.

- `set_design_settings` writes the `PARAMETER` / `CODE` / `CHECK CODE` block that STAAD.Pro's steel
  design dialog writes. With no `code`, it keeps the model's code, or uses **AISC 360-16** if there is
  none. Naming another code switches the check and carries members, command and parameters over (the
  yield stress becomes `FYLD` for AISC, `PY` for EN 1993-1-1 and BS 5950). Each code takes only its own
  parameters; parameters you do not give keep STAAD.Pro's defaults.
- `run_design` runs STAAD.Pro's analysis and design; `get_design_results` reads STAAD.Pro's output
  (governing member, ratio, clause, load case) and cross-checks each ratio with
  `GetMemberSteelDesignRatio`. Where STAAD.Pro answers `GetMemberSteelDesignResults`, its outputs are
  compared with the output file too (`api_check`, `api_mismatches`), and `design_section` names the section
  the design checked or selected (`GetMemberDesignSectionName`). `get_design_settings` shows the current
  block and what each code accepts.
- `set_analysis_type(analysis='direct')` sets up the **AISC 360 Direct Analysis Method**: the
  `DEFINE DIRECT ANALYSIS` table (FLEX and AXIAL, from the designer) and `PERFORM DIRECT ANALYSIS` with
  only the options given. Nothing is defaulted by the server. STAAD.Pro 2025 takes the yield strength from
  the material (STRENGTH FY; 36 ksi when the material has none) and drops FYLD / NOTIONAL LOAD FACTOR from
  the table, so those are refused; the answer lists each material's STRENGTH FY and warns when 36 ksi
  would apply. Notional loads go in the load cases (NOTIONAL LOAD).

## 5a. Results added in 0.7.0 (Phase 3B)

| Result type | What it gives | OpenSTAAD |
|---|---|---|
| `static_check` | Applied load against support reactions per load case, the residual and `residual_pct` | `GetStaticCheckResult` |
| `member_displacements` | End rows: the end nodes' displacements (global, with rotations). Section rows: displacement relative to the chord (`local_*`) and absolute (`abs_*`) at stations | `GetNodeDisplacements`, `GetIntermediateMemberTransDisplacements`, `GetIntermediateMemberAbsTransDisplacements` |
| `plate_corner_forces` | Each plate's nodal forces FX..MZ (global) at its corner nodes; at a support they add up to the reaction | `GetPlateCornerForces` |
| `plate_line_resultants` | Force and moment crossing a line of plate edges: the nodal forces of the plates on one side summed at the line's nodes, moments about its mid-point, `M_about_line`, per-length values (filters `plate`, `start_node`, `end_node`) | `GetPlateCornerForces` (`GetResultantForceAlongLineForPlateList` returns nothing on 2025) |

These functions are documented by name and argument type only. The forms STAAD.Pro 2025 accepts were
found with `live_test\api_function_probe.py` and `api_function_probe2.py` (see
`docs/OPENSTAAD_2025_PROBE.md`); the answer's notes name the form used.
`set_analysis_type(route='api')` replaces the analysis command through `DeleteAllAnalysisCommands` and
the `Perform*` calls, reads the input file back, and uses the input-file route when STAAD.Pro wrote
anything else.

## 5b. Input file, job information, pictures and reports (0.8.0, Phase 5)

| Action | What it does |
|---|---|
| `read_input_file` | The .std file as last saved: an outline of its blocks, one block (`LOAD 3`, `DEFINE WIND LOAD`), or a line range. Reads only. |
| `apply_std_commands` | Writes commands OpenSTAAD has no call for, within an allowlist: wind, seismic, snow, reference-load, time-history and envelope definitions; the loading items that use them (`WIND LOAD X 1 TYPE 1`, `SPECTRUM ...`, `UBC LOAD X 1`, `NOTIONAL LOAD`, ...) added to an existing load case; the concrete design block. The lines are the designer's, written in the stated `units` with the units in force restored after them. There is a backup, a reload and a read-back of every line, and the edit is undone on any loss. Geometry, load cases, analysis commands, FINISH and INCLUDE are refused, and so is any line (or command behind a `;`) that starts another part of the input file: properties, constants, supports, specifications, steel design. |
| `set_job_info` | Job name, client, engineer, checker, approver, dates, revision, comments (Root.SetFullJobInfo), read back. Asks first on an analysed model. |
| `capture_view` | A JPG (or BMP / TIF / TGA) of the model window in `Documents\StaadMcp\views`: a view direction, plus loads, displacement, bending, shear, axial, beam stress, mode shape or rendered sections for a load case, with `scale_factor` to draw the diagrams larger. It does not change the model or the workflow mode. Generated wind or seismic loads are not drawn as loads; their effect shows in the result diagrams. |
| `export_report` | One HTML file in `Documents\StaadMcp\reports` with the job information, model counts, the result summaries and tables asked for, the steel design results and pictures. Every number comes from STAAD.Pro through the other actions; print to PDF from the browser. |

STAAD.Pro's own report tables (`Table` object) save only to its internal `.Rei_Report_Data` format, so
`export_report` builds the file itself. Live gate: `live_test\run_phase5.bat` (24 checks).

## 6. Repository layout

```
server\        server.py (MCP entry), actions.py (actions, parameters, execute), catalog.py (help, notes),
               tools_impl.py (action bodies), staad_bridge.py (OpenSTAAD), std_file.py / anl_reader.py
               (input and output files), safety.py, client_config.py, stdio_transport.py, windows_lock.py
tests\         offline tests (fake OpenSTAAD)
live_test\     live gates against STAAD.Pro, benchmarks.md
package\       install.bat, uninstall.bat, INSTALL.txt
tools\         gen_docs.py, package.py, smoke_check.py
docs\          ACTIONS.md
```

## 7. Units

Units are never implicit.

- OpenSTAAD **returns** values in the model's **base unit system** (kN and metres for Metric,
  kip and inches for English), whatever the current input units are. The server converts them
  and states the units in every response.
- OpenSTAAD **accepts** values in the **current input units**.

So for every write that carries numbers (members, loads, supports with springs, materials) the server:

1. reads the current input units and the base unit system;
2. sets STAAD.Pro's input units to the base system for the duration of the call;
3. converts the numbers you gave, in the `units` preset of the call, to base units;
4. writes them, reads the model back to verify, and restores your previous input units.

Your working units in STAAD.Pro are therefore unchanged by these tools. Only `set_units` changes
them, and it confirms the change by reading the units back.

Result queries report in the model's working units unless the call names a preset
(`filters={"units": ...}` or the `units` argument of `get_analysis_summary`). Rotations are in
radians.

Presets: `kN_m`, `kN_mm`, `MT_m` (metric ton and metre), `kip_ft`, `kip_in`.

## 8. Guardrails

- **Results are never silently invalidated.** If the model has analysis results, every tool that
  changes the model (`set_units`, `create_beam_element`, `assign_point_or_member_load` and every
  Phase 1 and 2 building tool) changes nothing and returns `confirmation_required`. Repeat the
  call with `allow_unlock: true` once you agree.
  `run_analysis` replaces the results without asking: running the analysis is what the call asks for.
- **Input-file edits are controlled.** `set_analysis_type` and `set_design_settings` change
  the saved `.std` (OpenSTAAD cannot): they keep `<model>.std.mcp.bak`, close the model (STAAD.Pro
  locks the open file), write, reopen, check the geometry counts and the total number of load
  cases, save again and confirm STAAD.Pro kept the edit; otherwise the backup is restored. Each
  returns a diff. Only single-stage input is edited (no `CHANGE` / `LOAD LIST`), and each design
  code takes only its own parameters, because an unknown parameter makes STAAD.Pro stop the
  reload with a question that silent mode does not suppress.
- **The design is STAAD.Pro's.** The server never computes a ratio or a clause. It writes the
  `PARAMETER` / `CODE` / `CHECK CODE` commands that STAAD.Pro's steel design dialog writes,
  STAAD.Pro's design engine runs them during `run_analysis`, and the server reads STAAD.Pro's
  output back (cross-checked with `GetMemberSteelDesignRatio`). Parameters you do not give
  keep STAAD.Pro's code defaults.
- **Choosing and switching the code.** With no code named, `set_design_settings` keeps the
  model's current code, or uses AISC 360-16 if there is none. Naming another code switches the
  check: members, command and parameters carry over, the yield stress is renamed (`FYLD` for
  AISC, `PY` for EN 1993-1-1 and BS 5950) with the same value, and parameters the new code does
  not take are dropped and listed. `get_analysis_setup` shows the current code and what each
  code accepts.
- **Stale results are not reported.** After such an edit, results are treated as unavailable
  until the next analysis (`<model>.mcp_std_edit` records the edit), so a code check is never
  read from an output that no longer matches the input.
- **Another open model is never closed silently.** `open_or_save_model` asks unless
  `if_model_open` says `save_then_switch` or `switch_without_saving`.
- **Files are never overwritten by a copy.** Saving with a new `file_path` refuses an existing
  file.
- **Edits are not saved automatically.** Save with `open_or_save_model(action="save")` or
  `run_analysis(save_before_run=true)`.
- **Validation before modification.** Sections, materials, node and member numbers and load
  cases are checked before anything is written.
- **Return codes plus read-back.** OpenSTAAD return values are checked; node coordinates, member
  incidence, assigned section and material, and load counts are then read back from the model.
- **Dry runs, snapshots, change log.** Every edit action takes `dry_run: true` (all checks run, nothing
  changes; an input-file edit returns its diff) and most take `snapshot: true` (a copy of the `.std` in
  `_staad_mcp_snapshots` next to the model before the edit). Every edit that ran is one line of
  `Documents\StaadMcp\change_log.jsonl`.
- **One request at a time.** Calls queue on one lock (and a Windows mutex shared by every staad server
  process on the PC); a call that finds another one running past `STAAD_MCP_BUSY_AFTER` seconds answers
  with error code `busy` instead of waiting. Nothing changes the model while an analysis started with
  `wait_for_completion=false` is still running (error code `analysis_running`).
- **Reads never save.** `get_analysis_setup` and `get_design_settings` read the input file as last saved
  (the answer's `source` says so); only edits save.
- **Input-file writes are atomic.** The new `.std` is written beside the old one and swapped in; if the
  write fails, the file and the open model are as they were.
- **A repeated call does not double the model.** A plate on the same nodes as an existing one is skipped,
  as a member on an existing pair is. Long calls send `notifications/progress` every
  `STAAD_MCP_PROGRESS_EVERY` seconds when the client asks for progress, so a client can keep waiting
  instead of giving up and repeating the call. Loads have no such check: after a timeout, read the loads
  (`get_results` with `load_listing`) before repeating a load call.
- **Local files only.** Network (UNC) and device paths are refused unless `STAAD_MCP_ALLOW_UNC=1`.
- **Shutdown waits for the edit in progress** (`STAAD_MCP_SHUTDOWN_WAIT` seconds), so STAAD.Pro is not
  left in silent mode with base units pinned.
- **One COM thread.** All OpenSTAAD calls run on one dedicated thread that calls `CoInitialize`
  once and `CoUninitialize` at shutdown, so asynchronous MCP requests cannot fail with
  "CoInitialize has not been called" and calls never overlap.

## 9. How the connection works

- The server attaches to the running STAAD.Pro with `GetActiveObject("StaadPro.OpenSTAAD")`. If
  several STAAD.Pro instances are open, Windows decides which one answers (normally the first
  one started); keep one instance open.
- If STAAD.Pro is closed and reopened, the server reattaches on the next call.
- `open_or_save_model(action="open", file_path=...)` starts STAAD.Pro when it is not running. It
  finds `Bentley.Staad.exe` under `C:\Program Files\Bentley\Engineering\STAAD.Pro*\STAAD\`; set
  `STAAD_MCP_EXE` if yours is elsewhere.

## 10. Settings (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `STAAD_MCP_EXE` | auto-detected | Full path of `Bentley.Staad.exe` |
| `STAAD_MCP_DEFAULT_SECTION_TABLE` | none | Steel table used when a section is not in the model |
| `STAAD_MCP_VERTICAL_AXIS` | `Y` | Vertical axis for story drift (`Y` or `Z`) |
| `STAAD_MCP_MAX_COM_QUERIES` | `20000` | Upper limit of OpenSTAAD calls per result query |
| `STAAD_MCP_SCAN_LIMIT` | `20000` | Largest model scanned for coincident nodes and duplicate members |
| `STAAD_MCP_LAUNCH_TIMEOUT` | `120` | Seconds to wait for STAAD.Pro to start |
| `STAAD_MCP_OPEN_TIMEOUT` | `180` | Seconds to wait for a model to open (large analysed plate models load slowly) |
| `STAAD_MCP_ANALYSIS_TIMEOUT` | `3600` | Seconds `run_analysis` waits for the analysis to finish |
| `STAAD_MCP_ANALYSIS_START_GRACE` | `15` | Seconds `run_analysis` allows for the analysis to start before it reads the outcome |
| `STAAD_MCP_HIDE_ANALYSIS_WINDOW` | `0` | `1` hides STAAD.Pro's analysis window during `run_analysis` |
| `STAAD_MCP_VIEW_SETTLE` | `1.0` | Seconds `capture_view` waits for the window to redraw before the first export |
| `STAAD_MCP_MODEL_WAIT` | `20` | Seconds to wait for STAAD.Pro to report the model again after an edit |
| `STAAD_MCP_RELOAD_WINDOW` | `2.5` | Seconds to watch for STAAD.Pro's reload after an edit that discards results |
| `STAAD_MCP_MAX_BATCH` | `5000` | Most nodes, members or plates one batch call may create (each call's `max_items` can lower it) |
| `STAAD_MCP_LOG_LEVEL` | `INFO` | Log level (logs go to stderr) |
| `STAAD_MCP_OUTPUT` | `Documents\StaadMcp` | Change log and exports folder |
| `STAAD_MCP_SPLIT` | `0` | `1` serves two tools, `staad_read` and `staad_edit`, instead of `staad` (set by the installer for Codex, Gemini CLI and Antigravity) |
| `STAAD_MCP_BUSY_AFTER` / `_LONG` | `120` / `1800` | Seconds after which a queued call answers `busy` (long: analysis, plate creation) |
| `STAAD_MCP_KEEP_SNAPSHOTS` | `20` | Snapshots kept per model |
| `STAAD_MCP_KEEP_EXPORT_DAYS` | `30` | Days automatic exports are kept |
| `STAAD_MCP_PROGRESS_EVERY` | `15` | Seconds between progress notifications during a call (when the client asks) |
| `STAAD_MCP_SHUTDOWN_WAIT` | `30` | Seconds the server waits at shutdown for the call in progress |
| `STAAD_MCP_ALLOW_UNC` | `0` | `1` allows network (UNC) model paths |

## 11. Troubleshooting

**`staad_not_running` although STAAD.Pro is open**

- STAAD.Pro and the MCP client must run at the same privilege level. If one is started with
  "Run as administrator" and the other is not, Windows hides the COM object. Start both
  normally.
- STAAD.Pro is still at a licence or sign-in dialog. Finish it and retry.
- Only one user session: the server cannot see a STAAD.Pro running under another Windows user or
  in another remote desktop session.

**`openstaad_not_registered`**

STAAD.Pro is not installed for this machine or its COM registration is damaged. Repair the
installation from Windows Settings > Apps, then start STAAD.Pro once.

**`no_model_open`**

STAAD.Pro is at its start page. Open a `.std` file, or call `open_or_save_model`.

**`openstaad_call_failed` with "STAAD.Pro is busy"**

A dialog is open in STAAD.Pro, or it is running a command. Close the dialog. The server already
retries busy calls for a few seconds.

**`not_supported_by_this_staad_version`**

The named OpenSTAAD function does not exist in your release. Run `list_available_results` to see
what is available; `tools\smoke_check.py` shows the same from the command line.

**comtypes errors that mention `comtypes.gen` or a type library**

This server uses fully dynamic dispatch and does not need generated wrappers. If another script
left a stale wrapper cache behind (typically after upgrading STAAD.Pro or Python), clear it:

```powershell
.venv\Scripts\python -m comtypes.clear_cache -y
```

**`ModuleNotFoundError: No module named 'mcp.server.fastmcp'`**

The server is built for `mcp` 1.30.0 (pinned in `server\requirements.txt`); `mcp` 2.x renamed `FastMCP`.
Run `setup_server.bat` again so `server\.venv` has the pinned version. The package exe carries it.

**The server does not appear in Claude Desktop**

- Check the JSON (doubled backslashes, commas between entries) and restart Claude Desktop fully.
- Read the log: `%APPDATA%\Claude\logs\mcp-server-staad.log`.
- Run the command from the config by hand in PowerShell. The server should start and wait
  silently; press Ctrl+C to stop. An import error shown there is the cause.

**Results look wrong by a constant factor**

Compare one value with the STAAD.Pro table and check the `units` block of the response. If they
disagree, report the STAAD.Pro version and base unit setting: the unit handling assumes results
are returned in base units, as Bentley documents.

**The analysis returns `failed` with "analysis has not been performed"**

The `.std` has no `PERFORM ANALYSIS` command. Add it in STAAD.Pro, or call `run_analysis` with
`add_perform_analysis_if_missing=true`.

**A tool call times out during a long analysis**

MCP clients limit how long a tool call may take. The server sends progress notifications when the
client asks for them; if the client still gives up, use `run_analysis(wait_for_completion=false)` and
poll `get_model_status` until `analysis_status` reports completion. The model cannot be changed meanwhile.

## 12. STAAD.Pro 2025 behaviours the server handles

Found during the live test; listed so they are not mistaken for bugs.

- **Edits on an analysed model raise a prompt** ("delete the result files?") that blocks the
  OpenSTAAD call until answered. The model-changing tools run in STAAD.Pro's silent mode, which
  suppresses it.
- **`AnalyzeEx` with "wait until complete" did not return** after a finished analysis. The server
  starts the analysis without that wait and polls `IsAnalyzing`, the analysis status and the
  `.ANL` file instead. The analysis window stays visible (set `STAAD_MCP_HIDE_ANALYSIS_WINDOW=1`
  to hide it).
- **After an edit, STAAD.Pro reports no open model for about half a second** while it rewrites
  its files, and the reload resets the input units to the file's `UNIT` command. The server
  waits for the model to reappear and re-applies the units chosen with `set_units`.
- **Requests sent during the start-up licence notice are dropped.** When the server launches
  STAAD.Pro it passes the model on the command line and sends no open request (a second request
  for a file still loading only adds an "already opened" notice); otherwise it re-sends the
  request every 20 s.
- **Combination factors are stored in single precision** (1.4 reads back as 1.39999998); they
  are rounded to 6 significant figures.
- **The first edit of a model with results starts a reload a moment later.** A COM call that
  lands inside that reload can take STAAD.Pro down, and `Root.UpdateStructure` starts one too.
  After the first editing call of a confirmed operation the server watches for the reload
  (`STAAD_MCP_RELOAD_WINDOW`), waits for the model to come back and re-pins the base units
  before the next call. The Phase 1 tools do not call `UpdateStructure`.
- **By-reference arrays must outlive the call.** A SAFEARRAY freed before STAAD.Pro reads it
  gave empty member releases, `E_INVALIDARG` and crashes; every by-reference VARIANT now holds
  its buffer.
- **`AssignSupportToNode` returns `False` even when it works.** The server ignores the return
  value and reads every node back.
- **`CreateSupportFixedBut` needs the release flags as doubles** (1 = released). Integer flags
  are accepted but saved as a bare `FIXED BUT`, which STAAD.Pro then rejects when it reads the
  file. `GetSupportInformation` reports a fixed-but support as 1 = released, -1 = spring,
  0 = fixed (for fixed and pinned supports, 1 = restrained).
- **`CreateMemberReleaseSpec` needs the flags as integers** and numbers specs from 0; identical
  specs are merged and return the same number.
- **Plate thickness, pressures and material values are read in the current input units**,
  like every other OpenSTAAD input, so the server pins base units around those writes too.
- **`AddElementPressure` direction codes** are 1/2/3 = local x/y/z and 4/5/6 = GX/GY/GZ (0 is
  rejected); the return value is a boolean.
- **`AddElementHydrostaticPressure(plates, 3, axis, p_at_lowest, p_at_highest)`** writes
  `TRAP JT` corner pressures, interpolated linearly over the extent of the plates in the call.
  These loads cannot be read back through OpenSTAAD 2025 (uniform pressures can); the response
  says so. The live test proves them by equilibrium instead.
- **`GetAllPlateCenterForces` returns stresses** (SQX, SQY, SX, SY, SXY), not forces per width;
  `plate_forces` multiplies by the thickness to report QX, QY, NX, NY, NXY.
- **Member distances and positions are in base length units**;
  `GetIntermediateDeflectionAtDistance` is measured from the chord, `GetMaxSectionDisplacement`
  from the undeformed position, so `member_deflections` uses the first.
- **`AddNode` returns the existing node for a coordinate within STAAD.Pro's node tolerance**,
  even with `reuse_existing=false`; duplicates can only come from an edited `.std` file, and
  `edit_geometry(merge_duplicate_nodes)` merges those.
- **Mode shapes**: `GetModalDisplacementAtNode(mode, node, out[6])`, normalised to 1.
- **OpenSTAAD can add analysis commands but not remove them.** `PerformPDeltaAnalysisNoConverge`
  appends `PDELTA n ANALYSIS` after the existing `PERFORM ANALYSIS`, `PerformBucklingAnalysis(n, 0)`
  appends `PERFORM BUCKLING ANALYSIS MAXSTEP n`, and `CreateSteelDesignCommand` writes nothing
  with any arguments tried. `PerformPDeltaAnalysisConverge` is deprecated (Bentley, CONNECT
  V22 Update 8) and `CONVERGE` is an input warning. Hence the `.std` edits.
- **STAAD.Pro locks the open `.std` file against writing**, and on opening a file with input
  errors or warnings asks whether to edit it, even in silent mode. A second open request while
  that question is up adds an "already opened" notice on top; the reload sends one request only.
- **STAAD.Pro rewrites the design block on save** (drops the `UNIT` line before `PARAMETER`,
  `SMALLDELTA` as the default, and any parameter it does not know for the code).
- **EN 1993-1-1 takes the design strength as `PY`**; `FYLD` is an input error there and is
  silently dropped (the check then used S235). AISC takes `FYLD`, BS 5950 `PY`.
- **`GetMemberSteelDesignRatio(member, out)`** returns 1 and the ratio, or 0 and -1 for a member
  without design. Clause, load case and forces exist only in the `.ANL`: a boxed report for AISC
  360-16, the classic table for EN 1993-1-1 and BS 5950; `anl_reader.py` reads both.
- **Buckling in the standard licence is iterative** (bisection, one factor per primary case,
  `MAXSTEP` = iterations); `PERFORM BUCKLING EIGEN` needs a STAAD.Pro Advanced licence and fails
  in the analysis. OpenSTAAD 2025 has no working buckling getter.
- **STAAD.Pro recommends `PDELTA KG` only for mildly nonlinear cases**; the iterative form is the
  default here.
- **STAAD.Pro registers no type library**, so the server binds late (`IDispatch`) and
  `live_test/api_inventory.py` confirms method names with `GetIDsOfNames`
  (`live_test/coverage.md`). `get_model_status` reports this under `api_version`.

## 13. Known limits

- Batch tools loop single OpenSTAAD calls on the COM thread: `AddMultipleNodes` and its
  relatives take 2-D SAFEARRAYs that comtypes does not pass by reference reliably. One tool call
  still builds the whole batch at about 55 ms per plate: the 2,624-plate tank takes about a
  minute per call, the 10,496-plate tank about ten minutes in all.
- Steel design covers AISC 360-16 / 360-10, EN 1993-1-1 and BS 5950 with the parameters listed
  under `set_design_settings`; other codes and parameters need the Phase 5 command tools.
  Concrete design is not covered. EN 1993-1-1 national annexes and `SGR` are not verified.
- Wind and seismic load definitions are written with `apply_std_commands` (the designer's lines); there
  is no action that builds them from parameters.
- Buckling factors come from STAAD.Pro's iterative solver: one factor per primary load case
  and no buckled shapes.
- Plate meshing covers quadrilateral regions without openings. Solids are counted, not created.
- Partial releases, member offsets, inclined supports and spring-only supports are not covered
  yet; `check_stability` reads instability from the `.ANL` text, not from an API.
- `load_listing` cannot show self-weight, hydrostatic (`TRAP JT`) or floor loads: OpenSTAAD
  2025 has no getters for them.
- Loads go into primary load cases; combinations hold no loads of their own.
- Result queries call OpenSTAAD once per entity and load case, so very large scopes are slow;
  filter them.
- These tools have no "Save As" and no undo. Keep a copy of the model before letting an
  assistant edit it.
- An AI assistant can misread a request. Review what it changed in STAAD.Pro before you rely on
  the model, and treat reported results as a convenience, not as a checked calculation.

## 14. Version history

See `CHANGELOG.md`.

## 15. Licence

PolyForm Noncommercial 1.0.0 (`LICENSE.md`). Copyright (c) 2026 Mohamed Ahmed Hamed.
