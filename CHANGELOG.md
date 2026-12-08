# Changelog

## 0.8.1 - 2026-12-08

Fixes from the two code audits of 0.8.0 made on 8 December 2026, and Gemini CLI and Google Antigravity as
clients. The first audit is `docs/AUDIT_0_8_0.md` (its patch is applied in full); the
second, by Gemini, was reviewed change by change: `docs/AUDIT_2_REVIEW.md` lists what was taken, what was
changed on the way in and what was left out. Offline suite 237 tests. Full live regression on STAAD.Pro 2025
(`live_test\run_all.bat`, 8 Dec 2026 12:13-12:32): Phase 1 57/57, Phase 2 35/35, Phase 3 48/48, Phase 4 54/54,
3B 21/21, 4B 29/29, Phase 5 24/24, single-tool gate 27/27, original regression 34/34: 329 checks, 0 failed. The single-tool gate on the
packaged exe (`live_test\run_mcp_tool_exe.bat`, after `build_package.bat`): 27/27.

- **Published on GitHub** (github.com/medmonie/staad-mcp), as the Civil 3D, Revit, CSI and Navisworks MCPs:
  `publish_to_github.bat` creates the public repository when it does not exist (`tools\create_repo.ps1`, with the
  GitHub sign-in Git Credential Manager stores) and pushes; `publish_release.bat` publishes the release with
  `StaadMcp.zip` and `StaadMcp-source.zip`. The two code audits are in `docs/AUDIT_0_6_0.md` and
  `docs/AUDIT_0_8_0.md`. `.gitignore` covers the check logs and working folders (first audit L13).

- **Gemini CLI and Antigravity**: `--configure-clients` (and `install.bat`) add `staad` to Gemini CLI
  (`~/.gemini/settings.json`, or `$GEMINI_CLI_HOME/.gemini`) and to Antigravity (`~/.gemini/config/mcp_config.json`
  for 2.x; `~/.gemini/antigravity/mcp_config.json` for 1.x) with `STAAD_MCP_SPLIT=1`, as for Codex;
  `--remove-clients` removes it. The tool's `inputSchema` describes `params` as a plain optional object (no
  `anyOf` with `null` and a default, which clients built on Gemini's function calling refuse).
- **`apply_std_commands` holds its allowlist** (first audit H1): inside a definition or the concrete design
  block, a line that starts another part of the input file is refused (properties, constants, supports,
  specifications, load cases, analysis, steel design; matched by word stem). From the second audit: the same
  checks apply to every command on a line, so nothing passes behind a `;`. Network paths in these lines are
  refused unless `STAAD_MCP_ALLOW_UNC=1`.
- **The edit after an input-file edit is watched for STAAD.Pro's reload** and the base units are pinned again
  (H2; one live check is still open, see the audit).
- Input-file edits: a `UNIT` line is never left in force (M1); a restore that failed is reported as failed,
  `details.restored` (M2); `set_design_settings` makes its refusals (analysis running, results without
  `allow_unlock`) before it saves the model; omitting `members` keeps the current members also when the
  command changes (`[]` asks for all), as its description says.
- Nothing changes the model while an analysis runs: `set_job_info`, save, switching models, `run_design`'s
  save (M4). A busy `REPEAT LOAD` call is not tried again in another form (M3). `route='api'` falls back to the
  input file when a `Perform*` call fails (M5). A dry run's stop is no longer taken for a missing optional
  call or a refused argument form.
- A queued call answers `busy` when the call ahead of it has used up its time (M7). `set_units` with
  `dry_run` gives the refusals of the real call.
- Results: the `plate_forces` summary reports MX, MY, MXY, QX, QY, NX, NY, NXY (it reported MX and MY only);
  the `member_deflections` summary no longer fails on a member that does not deflect; `nan` and `inf` are not
  numbers in filters; a deflection `limit` must be positive; `plate_line_resultants` refuses two nodes at one
  point; `get_design_results` keeps to its OpenSTAAD call limit for every per-member call;
  `list_available_results`: `summary_tool` is right for all 11 summarised types and `mode_shapes` says when no
  modes were extracted.
- `export_report`: the design table in the report's units with the design summary above it, entries of
  `tables` and `views` checked against the limits of the actions they call, modal tables no longer refused
  for the `units` filter, every error inside the standard answer (M6).
- `capture_view` puts the scales and the diagrams it switched on back when a view call fails part-way.
- `call_api_read`: an output's `size` must be a whole number and unknown keys are refused.
- Codex: uninstalling when `staad` was its only MCP server failed and left the entry.
- `read_input_file` and `add_to_load_case` keep `SUPPORT DISPLACEMENT LOAD` and `NOTIONAL LOAD` inside their
  load case (L6); `plate_line_resultants` notes when the plates do not reach both ends of the line (L7).
- MCP: `"params": null` is accepted where a method takes no parameters (`notifications/initialized`,
  `tools/list`, `ping`); a batch member that sends no reply frees its reserved share of the response frame.
- Settings: a mistyped number or log level in the environment is logged and the default used, for every
  setting. Model paths with an NTFS alternate data stream are refused. Booleans are not numbers for plate
  thickness, pressure and design parameters. Automatic exports are pruned once a day per folder, not once
  per process. The design note of the tool description says "the assistant", not "Claude".
- `build_package.bat` installs the locked libraries before the tests, so the build is the tested set (L5).
- Not taken from the second audit: batches for MCP 2024-11-05 (batching was added in 2025-03-26 and removed
  in 2025-06-18), `abandon_on_cancel` on the stdin reader (measured: the process still waits for stdin),
  awaiting the cancelled heartbeat, and a longer `_NEVER` list (the structural rule above covers it).
- Still open: M8 (a refused edit that fails its own checks still saves first), M9, M11, L1, L2, L8, L10 to
  L12 of the first audit.

## 0.8.0 - 2026-12-07

Roadmap Phase 5: the command fallback, pictures and reports. Offline suite 166 tests; live Phase 5 gate
24/24 on STAAD.Pro 2025, and every earlier gate again in `run_all.bat` (329 checks, 0 failed; 7 Dec 2026). What the View, Table and job-information calls do on 2025:
`docs/OPENSTAAD_2025_PROBE.md` (probes 3 and 4).

- `read_input_file`: the .std file as last saved, as an outline of blocks, one block, or a line range.
- `apply_std_commands`: writes what OpenSTAAD has no call for, within an allowlist. It covers wind,
  seismic, snow, reference-load, time-history and envelope definitions (placed before the first load
  case), the loading items that use them (`WIND LOAD`, `SPECTRUM`, `<code> LOAD X`, `NOTIONAL LOAD`, ...)
  added to an existing load case, and the concrete design block. Each edit is written in a stated UNIT
  and the units in force are restored. The edit runs through the same backup and reload path as
  `set_analysis_type`, and is undone if any written line is missing after STAAD.Pro saves the file.
  Geometry, load cases, units, analysis commands, FINISH and INCLUDE are refused.
- `set_job_info`: Root.SetFullJobInfo, read back; silent mode; needs the results confirmation on an
  analysed model (STAAD.Pro otherwise asks to delete the result files).
- `capture_view`: a picture of the model window (`Documents\StaadMcp\views`). It takes a view
  direction, optional loads, result diagrams or rendered sections, the load case shown, and a
  `scale_factor` that draws the diagrams N times larger (View.SetScaleValues; STAAD.Pro's scales are
  restored afterwards). It exports until the picture is stable and never changes the workflow mode.
  Loads that STAAD.Pro generates during the analysis (wind, seismic) are not drawn by the loads
  diagram; their effect shows in the result diagrams.
- `export_report`: one self-contained HTML file (`Documents\StaadMcp\reports`). It holds the job
  information, model counts, the summaries and tables asked for, the steel design results and
  pictures, all read from STAAD.Pro; print to PDF from the browser.
- Live gate (`live_test/phase5_test.py`): STAAD.Pro's open-structure wind generator on a 10 m
  RECT 0.5 x 0.5 column gives a base shear of 10 kN and a base moment of 50 kN-m, both 0.000 % from
  the hand values. With the definition replaced to INT 3, the base shear is 15 kN.

## 0.7.0 - 2026-12-07

Roadmap Phases 3B and 4B, and the functional probe. Offline suite 150 tests; live on STAAD.Pro 2025:
Phase 3B gate 21/21, Phase 4B gate 29/29, and every earlier gate again in `run_all.bat` (305 checks, 0 failed;
7 Dec 2026). Probe findings: `docs/OPENSTAAD_2025_PROBE.md`.

- Phase 3B result types in `get_results`: `static_check` (STAAD.Pro's equilibrium check),
  `member_displacements` (end rows from the end nodes' displacements; section displacements by
  distance), `plate_corner_forces` (the plate's nodal forces in global axes, corner = node number),
  `plate_line_resultants` (sum of those nodal forces along a line of plate edges, moments about the
  line's mid-point, `M_about_line`; filters `plate`, `start_node`, `end_node`).
  `GetResultantForceAlongLineForPlateList` returns no values on 2025 in any form, so it is not used.
  `get_analysis_summary` summarises `static_check` and `plate_corner_forces`.
- These OpenSTAAD functions are documented by type only: each is called in its known argument forms,
  the first form STAAD.Pro accepts is kept for the session and named in the notes; a function no form
  answers gives `not_supported_by_this_staad_version` with a pointer to the probe.
- Phase 4B: `set_analysis_type(analysis='direct')` for the AISC 360 Direct Analysis Method
  (DEFINE DIRECT ANALYSIS table with FLEX and AXIAL, and PERFORM DIRECT ANALYSIS, through the input file;
  every value from the designer). STAAD.Pro 2025 drops FYLD and NOTIONAL LOAD FACTOR from that table and
  takes Fy from the material (36 ksi if none): both are refused with the reason, every written line is
  verified after STAAD.Pro's reload and save, and the answer lists each material's STRENGTH FY with a
  warning when the 36 ksi default would apply. `route='api'` for linear, P-Delta and buckling through `DeleteAllAnalysisCommands` and the
  `Perform*` calls, read back from the file, with the input-file route as fallback.
- New action `define_repeat_load` (Load.AddRepeatLoad): a primary case that is a REPEAT LOAD.
- `get_design_results` cross-checks through `GetMemberSteelDesignResults` (`api_check`,
  `api_mismatches`, `api_design_results`) and reports `design_section` (`GetMemberDesignSectionName`).
- `live_test/api_function_probe.py` and `api_function_probe2.py`: call each new function in each form on
  copies of the gate models and record what STAAD.Pro returns against hand values; `CreateDesignBrief`
  takes codes from 1001 (1067 = AISC 360-16), mapped in `docs/OPENSTAAD_2025_PROBE.md`. Design set-up
  through briefs is not built (EN 1993 not yet mapped).
- New gates `live_test/phase3b_test.py` and `phase4b_test.py`, added to `run_all.bat`.
- `live_test/api_probe.py`: looks every published OpenSTAAD name up on the running STAAD.Pro
  (687 of 714 present in 2025).

## 0.6.1 - 2026-12-07

Fixes from the code audit of 7 December 2026 (`claude/staad-mcp-audit-0.6.0.md`) and its patch, plus the
open items that needed no design decision.

- **Dry run stays a dry run** if the client disconnects mid-call: the flag belongs to the COM job (C1).
- **Reads do not save**: `get_analysis_setup` / `get_design_settings` read the file as last saved; `run_design`
  saves only with `save_before_run` (H1).
- **Atomic input-file writes**: write beside, fsync, swap; on any failure the model is reopened unchanged (H2).
- **Repeated calls**: `create_plates` skips plates that already exist on the same nodes (reported as
  `plates_skipped`); progress notifications every `STAAD_MCP_PROGRESS_EVERY` s when the client sends a
  progress token (H3, items 1 and 2). Per-call keys for loads (item 3) are not added.
- Checks before the first change: load shape before the load case is created, member pairs before the
  section, every plate incidence before the first plate; malformed regions and points answer `invalid_input` (M1, M3).
- No traceback in answers (M2); no edit while an analysis runs, error code `analysis_running` (M4); one
  group-name rule (M5); titles and job information must be one line (M6); shutdown waits
  `STAAD_MCP_SHUTDOWN_WAIT` s for the running edit (M7); a busy load call is not repeated per entity (M8).
- Network (UNC) and device paths refused unless `STAAD_MCP_ALLOW_UNC=1` (M12).
- `LockBusy` for the cross-process lock (L1); `staad_read` is `readOnlyHint` and `snapshot_model` moved to
  the edit actions (L2); short server instructions in `initialize`, stale text removed (L3); export folder
  text (L4); README `busy` wording (L5); monotonic busy clock (L8); `true` is not a number (L10); change log
  written inside the cross-process lock (L11); `pydantic` and `anyio` listed (L12); README `mcp` version note (M10).
- Not changed (recommendations kept open): M9 blocked COM call watchdog, M11 bounded `.ANL` reader, L6, L7,
  L9, L13, L14, and the clean-up of section 4 of the audit.
- Offline suite: 128 tests.

## 0.6.0 - 2026-12-07

Ported to the method of the CSI (ETABS / SAP2000 / SAFE), Revit and Civil 3D MCP servers.

- **One tool, `staad(action, params)`**, replacing 34 separate tools. `action="help"` lists the 40 actions
  by group; `help` with a `topic` gives one action's parameters. With `STAAD_MCP_SPLIT=1`: `staad_read`
  and `staad_edit`.
- **Strict parameters** (Pydantic, `extra="forbid"`): a mistyped parameter is refused with
  `invalid_parameters` and a pointer to `help`.
- **`dry_run`** on every edit: all checks run and nothing changes; OpenSTAAD calls stop at the first
  write, input-file edits return their diff.
- **`snapshot`**: a copy of the `.std` in `_staad_mcp_snapshots` before the edit; `snapshot_model` on demand.
- **Change log** `Documents\StaadMcp\change_log.jsonl`; CSV exports to `Documents\StaadMcp\exports`.
- **`allow_unlock`** replaces `confirm_invalidate_results`; `run_analysis` replaces existing results
  without asking.
- New actions: `call_api_read` (any OpenSTAAD Get/Is/Are/Count method), `get_analysis_log`,
  `get_design_settings`, `run_design`, `get_groups`, `set_group`, `snapshot_model`.
- Renamed: `query_results_table` -> `get_results`, `list_available_outputs` -> `list_available_results`,
  `get_selection` / `set_selection` -> `get_selected` / `select_objects`, `define_steel_design` ->
  `set_design_settings`, `get_steel_design_results` -> `get_design_results`.
- One request at a time, with a `busy` answer after `STAAD_MCP_BUSY_AFTER` seconds; Windows mutex across
  server processes; cancellation of a call that has not started.
- **Package**: `build_package.bat` builds `dist\StaadMcp.zip` (one exe, no Python) with `install.bat`,
  which configures Claude Desktop and Codex and removes the old `staad-pro` entry.
- Repository layout `server\ tests\ live_test\ package\ tools\ docs\`; `migrate_layout.bat` moves a
  0.5.x checkout; `setup_server.bat` creates `server\.venv`.
- New live gate `live_test\mcp_tool_test.py`: the server over stdio, STAAD.Pro driven only through `staad`.
- Licence: PolyForm Noncommercial 1.0.0.

## 0.5.1

Steel design code choice: AISC 360-16 by default, switching between codes in one call with parameters
carried over, current code and available codes in `get_analysis_setup`.

## 0.5.0

Phase 4: `get_analysis_setup`, `set_analysis_type` (linear, P-Delta, buckling, modal; LOAD COMB to REPEAT
LOAD), steel design (AISC 360-16/360-10, EN 1993-1-1, BS 5950) by STAAD.Pro's engine, design results,
buckling factors; controlled `.std` edits with backup, reload, verification and rollback; stale-result
protection. Phase 3 gate passed on a 0.25 m mesh.

## 0.4.0

Phase 3: member forces along length, envelopes, deflections (L/limit), plate forces and stresses, mode
shapes, load listing; summaries; CSV export of cut tables.

## 0.3.0

Phase 2: nodes, members, frame grids, plates, plate thickness and pressure (uniform, hydrostatic), geometry
edits, groups, selection, topology checks; `STAAD_MCP_MAX_BATCH`.

## 0.2.0

Phases 0 and 1: API inventory, `api_version`; new model, supports, materials, member specs, load cases,
self-weight, combinations, stability check. Phase 1 gate 57/57, regression 34/34.

## 0.1.0

First release: ten tools, live regression 34/34 on STAAD.Pro 2025.
