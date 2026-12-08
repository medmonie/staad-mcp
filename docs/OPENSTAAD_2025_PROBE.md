# OpenSTAAD on STAAD.Pro 2025: functional probe findings

Runs: `live_test/api_function_probe.py` and `api_function_probe2.py`, 7 December 2026, STAAD.Pro
Advanced 2025 (25.0.0.539). Raw output: `live_test/function_probe_2025.*`, `function_probe2_2025.*`.
Bentley documents these functions by name and argument type only. This page records what the build
actually accepts and returns, checked against hand values and against the same quantity read another way.

## Results (Phase 3B)

| Function | Works? | Form STAAD.Pro 2025 accepts, and what it returns | How the server uses it |
|---|---|---|---|
| `GetStaticCheckResult` | yes | `(case, applied[6], reactions[6])`, base units; reactions = -applied | `static_check` |
| `GetMemberEndDisplacements` | partly | `(member, end 0/1, case, out[6])`: translations rounded to about 1.5e-5 in, **rotations always 0** | not used; `member_displacements` end rows come from `GetNodeDisplacements` |
| `GetIntermediateMemberTransDisplacements` | yes | `(member, distance, case, out[6])`: **distance in base length units, not a ratio** (0.5 gives about zero); first 3 values = displacement relative to the member chord | `member_displacements` `local_*` |
| `GetIntermediateMemberAbsTransDisplacements` | yes | same form; absolute displacement (chord + relative) | `member_displacements` `abs_*` |
| `GetPlateCornerForces` | yes | `(plate, corner NODE NUMBER, case, out[6])`: **the plate's nodal forces FX FY FZ MX MY MZ in global axes**, not moments per width. Corner codes 0-4 give `DISP_E_TYPEMISMATCH`, with out[4/6/8/12] alike | `plate_corner_forces`; summed for `plate_line_resultants` |
| `GetResultantForceAlongLineForPlateList` | **no** | Every form tried (nodes as numbers or arrays, points as double arrays, 7 or 10 arguments, local or global, base line or inner line, row of plates or all plates) is accepted and returns **False with zeros** | not used |
| `GetMaxBeamStresses` | yes | `(member, case, max, loc, min, loc)` | (not yet exposed) |

Check on a 16 x 3.5 m wall strip (fixed base, hydrostatic 10 kN/m3), against exact values:

- **Plate nodal forces:** at a mid base node, FZ = 15.31 kN and MX = 17.88 kN-m per plate (two plates meet there). By hand: 61.25 x 0.5 / 2 = 15.31 kN and 71.46 x 0.5 / 2 = 17.87 kN-m. The sum over both plates equals the support reaction exactly.
- **Server-side line resultant:** along the base, 1143.33 kN-m and 980.0 kN, 0.000 % from gamma H^3/6 x 16 and gamma H^2/2 x 16 (Phase 3B gate, 0.25 m mesh).

## Analysis and loads (Phase 4B)

| Function | Works? | Notes |
|---|---|---|
| `Command.DeleteAllAnalysisCommands` | yes | |
| `Command.PerformAnalysis(0)` | yes | writes `PERFORM ANALYSIS` |
| `Command.PerformPDeltaAnalysisEx(20, 0, 1, 0)` | yes | writes `PDELTA 20 ANALYSIS` |
| `Command.PerformBucklingAnalysisEx(0, 10, 0)` | yes | writes `PERFORM BUCKLING ANALYSIS MAXSTEP 10` |
| `Load.CreateNewPrimaryLoadEx` + `AddRepeatLoad` (arrays by value) | yes | writes `REPEAT LOAD` with the terms; the gate matches LOAD COMB to 0.000 % |
| `Output.GetMemberSteelDesignResults` | yes | 10 outputs (code, status, ratio, allowable, load case, location, clause, section, forces[12], ...); agrees with the output file |
| `Output.GetMemberDesignSectionName(member)` | yes | returns the name; the out-parameter form is DISP_E_BADPARAMCOUNT |

## Direct Analysis Method: STAAD.Pro 2025 drops FYLD and NOTIONAL LOAD FACTOR

STAAD.Pro 2025 reads a `DEFINE DIRECT ANALYSIS` table that contains `FYLD f list` or `NOTIONAL LOAD
FACTOR f` as follows:

- **On reload:** it reports one warning ("(0) Errors, (1) Warnings found in input file") in a modal question.
- **On the next save:** it rewrites the table with only FLEX and AXIAL.
- **In the analysis:** the yield strength comes from the material definition (STRENGTH FY), and is 36 ksi (248 MPa) when the material gives none. Bentley's CONNECT help states the same.

The server therefore:

- **Refuses** `fyld` and `notional_load_factor` in `direct_definition`, and says where each belongs.
- **Verifies** that every line it wrote survives STAAD.Pro's reload and save. If any line is lost, it undoes the edit.
- **Reports** each material's `STRENGTH FY`, and warns when STAAD.Pro would fall back to 36 ksi.

## Design briefs (OpenSTAAD Design)

These are the calls:

- **Create a brief:** `CreateDesignBrief(code)` returns a brief reference, or -1 if the code is unknown. Codes 0-400 give -1; valid codes start at 1001.
- **Read its code:** `GetDesignBriefCode(ref)` returns the code number.
- **Add the check command:** `AssignDesignCommand(ref, "CHECK CODE", "", members)` returns 0. The names "CHECKCODE", "CHECK" and "TRACK" return -1.
- **Add a parameter:** `AssignDesignParameter(ref, name, value, members)` returns 0 for TRACK and RATIO.

Each brief writes `PARAMETER n` / `DESIGN BRIEF n` / `CODE ...` and then its parameter and command lines.

Code numbers found (the sweep stopped at 40 hits, so codes above 1067 are not yet mapped):

| Code | CODE line | Code | CODE line | Code | CODE line |
|---|---|---|---|---|---|
| 1001 | AASHTO | 1014 | NPD | 1047 | NF3000 1998 |
| 1002 | AISC (ASD 9th) | 1016 | API | 1048 | NF3000 1974 |
| 1003 | AS4100 1998 | 1020 | ASCE 1997 | 1049 | NF3000 1977 |
| 1004 | BS5950 | 1025 | RUSSIAN 1985 | 1050 | NORSOK |
| 1005 | BS5400 | 1027 | S136 | 1051 | NF3000 2004 |
| 1006 | CANADIAN 2001 | 1028 | IS801 | 1052 | IS800 WSD |
| 1007 | FRENCH | 1029 | IS802 | 1053 | NF3000 2001 |
| 1008 | DIN18800 | 1030 | MEXICAN | 1061 | AISC UNIFIED 2010 |
| 1009 | INDIAN | 1032 | IS800 LSD | 1062 | CANADIAN 2009 |
| 1010 | JAPANESE 2002 | 1033 | BS5950 COLD | 1063 | RUSSIAN 2012 |
| 1011 | LRFD | 1034 | SANS10162-1: 2011 | 1064 | SANS10162-1: 1993 |
| 1012 | NS3472 | 1044 | AASHTO LRFD | 1065 | CANADIAN 2014 |
| | | 1045 | AISC UNIFIED 2005 | 1066 | NZS3404 1997 |
| | | 1046 | NF3000 1989 | **1067** | **AISC UNIFIED 2016** |

Not yet found: EN 1993-1-1 (EC3) and the other codes numbered above 1067. Design set-up through
briefs is not built. `set_design_settings` keeps the input-file route, which the Phase 4 gate has proven.

## Phase 5: job information, pictures and report tables (probes 3 and 4)

Runs: `live_test/api_function_probe3.py` and `api_function_probe4.py`, 7 December 2026.

| Function | Finding | How the server uses it |
|---|---|---|
| `Root.GetFullJobInfo` / `SetFullJobInfo` | 13 texts, in this order: job name, client, engineer, engineer date, job no., revision, part, reference, checker, checker date, approver, approval date, comments. On a model with results, `SetFullJobInfo` opens STAAD.Pro's modal "delete the result files?" question unless silent mode is on. | `set_job_info`: silent mode; on an analysed model it needs the results confirmation |
| `View.ExportView(folder, name, code, overwrite)` | Codes: 0 = BMP, 1 = JPG, 2 = TGA, 3 = TIF. 4 and up return -100. It returns 1 on success, and -1 when the active window is a table. **Exported straight after a view change, the picture is blank** (axis triad only); 0.5 s later it is complete. | `capture_view`: waits, then exports until two exports in a row are the same size |
| `View.GetWindowCount` / `GetWindowTitle(i)` / `SetActiveWindow(i)` | Windows are numbered from 1: 1 = Whole Structure; the Nodes and Beams tables come after it | `capture_view` picks the first window that is not a table |
| `View.SetDiagramMode(code, on, refresh)` | Read from STAAD.Pro's caption in each picture: 0 loads, 1 displacement, 2 bending Y, 3 bending Z, 4 shear Y, 5 shear Z, 6 axial, 9 rendered sections, 10 section outlines, 11 beam stress, 22 mode shape | `capture_view(show=[...])`; each diagram is switched off again afterwards |
| `View.SetInterfaceMode(mode)` | Selects the workflow: 0 analytical modeling, 1 physical modeling (a modal message on an analytical-only model), 2 piping, 3 post-processing (opens the modal Results Setup dialog) | **never called** |
| `Table.CreateReport` / `AddTable` / `SetCellValue` / `SaveReport` | These calls build a report table inside STAAD.Pro. `SaveReport` writes `<model>.<report> - <table>.Rei_Report_Data` (STAAD.Pro's internal format), not a PDF | not used; `export_report` writes its own HTML |
| `View.GetScaleCount` / `GetScaleValues(out[14])` / `SetScaleValues(array by value)` | 14 diagram scales; the 2025 defaults are `0.1 0.5 0.1 5 0.05 200 200 1 1 5 1 1 5 0.1`. Index 6 (200) is the bending scale: a tenth of it draws the bending diagram about 9 times wider (probe 5). `SetScaleValues` returns 1. `GetScaleValueByType` gives DISP_E_PARAMNOTFOUND for types 0-12. | `capture_view(scale_factor=N)` divides every scale by N and restores them afterwards |
