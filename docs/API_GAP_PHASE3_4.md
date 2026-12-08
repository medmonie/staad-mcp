# STAAD MCP 0.6.1: OpenSTAAD vs MCP gap, Phases 3 and 4

7 December 2026. Compares the published OpenSTAAD function list (714 names by category, from openstaad.com/docs, which mirrors Bentley's reference) with every OpenSTAAD name `server/staad_bridge.py` calls (147 used). It extends the modelling / analysis gap list of the "API-to-MCP gap analysis" chat with the results (Phase 3) and analysis / design (Phase 4) side.

**Verified on STAAD.Pro 2025 (25.0.0.539), 7 Dec 2026, 12:26.** `live_test\run_api_probe.bat` looked every name up on the running STAAD.Pro (read-only, `GetIDsOfNames`; result in `live_test\api_probe_2025.json`): **687 of 714 names present.** All ten sub-objects answer, including Design, View and Table, which the Phase 0 inventory had reported as unavailable. Every function named in the Phase 3 and Phase 4 tables below is present. Absent: `GetAnalysisErrorMessages`, `GetAnalysisWarningMessages`, `AddResponseSpectrumLoad`, `AssignSupportToNodes`, `GetMemberCountByAttributeIndex`, `GetMemberListByAttributeIndex`, and all 21 guessed names (no concrete-design, story-drift or base-shear function exists).

A name being present does not mean it works: the probe does not call anything, and argument lists are undocumented. Known cases: `CreateSteelDesignCommand` exists but writes nothing, `PerformPDeltaAnalysisConverge` is deprecated, the buckling getters returned nothing in an earlier test. Each item needs a short functional probe before it is built.

**Already reachable without new code:** `call_api_read` can call any `Get*` / `Is*` / `Are*` / `Count*` method raw. The gap below is structured, unit-converted, tested actions; and every non-Get function (Command, Design, View, Load writes), which `call_api_read` cannot reach.

## Coverage by area

| Area | Used / published | Comment |
|---|---|---|
| Member results | 6 / 12 | end forces, intermediate forces, min/max, chord deflection |
| Plate results | 3 / 10 | centre forces/moments, principal, von Mises |
| Global results (modal, buckling, time history) | 4 / 11 | modal only |
| Analysis commands | 7 / 26 | linear run + status; P-Delta, buckling, modal written by editing the .std |
| Steel design | 1 / 18 | design block by .std edit; results parsed from the .ANL |
| Load combinations / envelopes / repeat | 6 / 24 | combinations only |
| Environmental loads | 1 / 17 | self-weight only |
| Solids | 2 / 27 | counted only |
| View (diagrams, pictures) | 0 / 47 | none |
| Table / report | 0 / 21 | none |

## Phase 3 gaps (results)

| Priority | Function(s) | What it gives | Why it matters |
|---|---|---|---|
| **A** | `GetResultantForceAlongLineForPlateList` | Resultant forces and moments along a cut line through plates | Wall-base moment and shear per metre, slab strip moments: the design numbers for tanks and rafts, now only approximated from plate centres |
| **A** | `GetPlateCornerForces` | Plate forces at the four corner nodes | Wall-base and support moments at the node line, not half a mesh element away |
| **A** | `GetStaticCheckResult` | STAAD.Pro's static equilibrium check (applied load vs reactions per case) | Automatic QA of every analysis; today the live tests do this by hand sums |
| **A** | `GetMemberEndDisplacements`, `GetIntermediateMemberTransDisplacements`, `GetIntermediateMemberAbsTransDisplacements` | Member end and section displacements (global) | Deflected shape and absolute deflection; 2025 fixed the rotations in `GetMemberEndDisplacements` (revision 1602703) |
| B | `GetMaxBeamStresses` | Max combined stress per member | Quick stress check of members without a code check |
| B | `GetAllPlateCenterPrincipalStressesAndAngles(Ex)`, `GetPlateStressAtPoint` | Principal stresses with angle; stress at any point of a plate | Crack direction, local stress at openings |
| B | `GetBucklingModeDisplacementAtNode`, `GetBucklingFactor`, `GetNoOfBucklingFactors`, `IsBucklingAnalysisResultsAvailable` | Buckled shapes and factors through the API | Replace the .ANL parsing; earlier attempt returned nothing, recheck in the probe |
| B | `GetBeamPropertyAll`, `GetSectionPropertyValuesEx`, `GetBeamConstants`, `GetMemberDesignParameters` | Section properties and design parameters per member | Reporting A, I, Z with results and design; the audit's "read back" gap |
| B | Load reading: `GetLinearVaryingLoads`, `GetElementConcLoads`, `GetMemberLoadInfo`, `GetElementLoadInfo`, `GetNodalLoadInfo`, `GetRepeatLoadCount` / `ByIndex`, `GetEnvelopeIDs` / `GetLoadEnvelopeDetails`, reference loads | Complete load listing | `load_listing` misses self-weight, hydrostatic and floor loads; repeat loads and envelopes are invisible |
| C | `GetAllSolid*Stresses`, `GetSolidIncidence` | Solid results | Existing models with solids (anchor blocks, thick footings) |
| C | `GetNLNodeDisplacements`, `GetTimeHistoryResponse*` | Nonlinear and time-history results | Only after the matching analyses exist |
| C | `GetPMemberEndForces`, `GetPMemberIntermediateForcesAtDistance` | Physical-member results | Models built with physical members |

## Phase 4 gaps (analysis and design)

| Priority | Function(s) | What it gives | Why it matters |
|---|---|---|---|
| **A** | `DeleteAllAnalysisCommands` + `PerformAnalysis` / `PerformPDeltaAnalysisEx` / `PerformBucklingAnalysisEx` | Replace the analysis command through the API | Removes the close-write-reopen .std edit for `set_analysis_type`, if `DeleteAllAnalysisCommands` works in 2025 (the reason for the .std edit was that commands could be added but not removed) |
| **A** | `AddRepeatLoad` | REPEAT LOAD cases through the API | Replaces the LOAD COMB to REPEAT LOAD file conversion |
| **A** | `GetMemberSteelDesignResults`, `GetMultipleMemberSteelDesignResults`, `GetMultipleMemberSteelDesignRatio` / `MaxRatio`, `GetMemberSteelDesignMax/MinFailureRatio`, `GetMemberDesignSectionName`, `IsMultipleMemberSteelDesignResultsAvailable` | STAAD.Pro's design results through the API | Ratio, clause, load case without parsing the .ANL (which needs one parser per code layout); `GetMemberDesignSectionName` gives SELECT results |
| **A** | `CreateDesignBrief`, `GetDesignBriefCode`, `AssignDesignParameter`, `AssignDesignCommand`, `AssignDesignGroup`, `GetSteelDesignParameterBlockCount` / `NameByIndex` | Steel design set-up through the API (design briefs and parameter blocks) | May replace the .std edit for `set_design_settings` and add codes beyond the four supported; `CreateSteelDesignCommand` is known not to work |
| **A** | `PerformDirectAnalysis`, `AddDirectAnalysisDefinitionParameter`, `DeleteDirectAnalysisDefinition(Parameter)` | AISC 360 Direct Analysis Method (Chapter C) | AISC 360-16 is the default code; DAM is its stability method (reduced stiffness, notional loads). Today only P-Delta is offered |
| B | `AddNotionalLoad`, `GetNotionalLoadCount` / `ByIndex` | Notional loads | Needed for DAM and EN 1993-1-1 5.3 imperfections |
| B | `CreateLoadEnvelop`, `AddLoadCasesToEnvelop`, `GetEnvelopeIDs`, `GetLoadEnvelopeDetails` | Load envelopes | STAAD.Pro's newer design workflow designs for envelopes |
| B | `AddAutoLoadCombinations`, `AddAutoCombinationRepeat` | STAAD.Pro's code-generated combinations | Only when the user names the code (the MCP never chooses) |
| B | `PerformNonlinearAnalysisEx`, `PerformCableAnalysis(Ex)` | Geometric nonlinear and cable analysis | Tension-only and cable systems |
| B | `AddResponseSpectrumLoad` (+ mass definition), `GetModalMassParticipationFactors` (used) | Response-spectrum analysis | Seismic design; depends on the dynamic definitions of Phase 5 |
| C | `SetFloorDiaphragmBaseCommand`, `SetCheckSoftStoryCommand`, `SetCheckIrregularitiesCommand` | Diaphragms and seismic regularity checks | Buildings, not your WWTP structures |
| C | `CreateLoadList` / `GetLoadsInLoadList` | LOAD LIST | Multi-stage models (currently refused by design) |
| - | Concrete design | No OpenSTAAD function exists | Must stay a .std edit if wanted |

## Diagrams (View) - carried over from the other chat

`SetInterfaceMode`, `SetModeSectionPage`, `SetDiagramMode`, `SetScaleValueByType`, `ExportView`, `CopyPicture` can make STAAD.Pro draw its own diagrams and save them. The integer codes are undocumented and no function picks the displayed load case; a live probe decides between a `capture_result_view` action and plotting from `get_results` data.

## Suggested order

1. Done: names confirmed present (above). Next, a functional probe of each A item on the portal frame and the tank (signature, units, values against a hand check).
2. Phase 3 A items: cut-line resultants, corner forces, static check, member displacements. They need no new analysis features and directly serve tank and raft design.
3. Phase 4 A items: try the API route (delete commands, repeat load, design brief, design results); keep the .std edits as fallback where the API fails. Add the Direct Analysis Method.
4. B items as projects need them.
