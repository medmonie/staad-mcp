# OpenSTAAD functional probe, STAAD.Pro 2025

Run 2026-12-07 20:10; details in function_probe_2025.json.

| Function | Form | Accepted | Returned / compared |
|---|---|---|---|
| GetStaticCheckResult | (case, applied[6], reactions[6]) | yes | {"applied_FY_kip": -26.977088928222656, "reaction_FY_kip": 26.977088928222656, "support_reactions_sum_FY_kN": 120.0, "note": "base units (kip); compare sign and |
| GetMemberEndDisplacements | (member 4, end 0, case 2, out[6]) | yes | {"equals_node_displacement": false} |
| GetMemberEndDisplacements | (member 4, end 1, case 2, out[6]) | yes | {"equals_node_displacement": false} |
| GetIntermediateMemberTransDisplacements | (member 4, ratio 0.5, case 2, out[6]) | yes | {"hand_mid_span_deflection_in": 0.3878446209180244, "note": "LIVE w = 10 kN/m on the 6 m rafter"} |
| GetIntermediateMemberTransDisplacements | (member 4, distance 3 m in base units (in), case 2, out[6]) | yes | {"hand_mid_span_deflection_in": 0.3878446209180244, "note": "LIVE w = 10 kN/m on the 6 m rafter"} |
| GetIntermediateMemberAbsTransDisplacements | (member 4, ratio 0.5, case 2, out[6]) | yes | {"hand_mid_span_deflection_in": 0.3878446209180244, "note": "LIVE w = 10 kN/m on the 6 m rafter"} |
| GetIntermediateMemberAbsTransDisplacements | (member 4, distance 3 m in base units (in), case 2, out[6]) | yes | {"hand_mid_span_deflection_in": 0.3878446209180244, "note": "LIVE w = 10 kN/m on the 6 m rafter"} |
| GetMaxBeamStresses | (member, case, 4 outputs) | yes | [11.714706420898438, 1, -11.717586517333984, 3] |
| GetPlateCornerForces | (plate, corner code 0, case, out[8]) | no | "STAADCallError: OpenSTAAD Output.GetPlateCornerForces failed: 0x8002000D (COM error)." |
| GetPlateCornerForces | (plate, corner code 1, case, out[8]) | no | "STAADCallError: OpenSTAAD Output.GetPlateCornerForces failed: 0x8002000D (COM error)." |
| GetPlateCornerForces | (plate, corner code 3, case, out[8]) | no | "STAADCallError: OpenSTAAD Output.GetPlateCornerForces failed: 0x8002000D (COM error)." |
| GetPlateCornerForces | (plate, corner code 4, case, out[8]) | no | "STAADCallError: OpenSTAAD Output.GetPlateCornerForces failed: 0x8002000D (COM error)." |
| GetResultantForceAlongLineForPlateList | 7 args, nodes as numbers | yes | {"hand_total_base_moment_kNm": 1143.3333333333333, "hand_total_base_shear_kN": 980.0, "note": "base units (kip, in)"} |
| GetResultantForceAlongLineForPlateList | 10 args, nodes as numbers | yes | {"hand_total_base_moment_kNm": 1143.3333333333333, "hand_total_base_shear_kN": 980.0, "note": "base units (kip, in)"} |
| GetResultantForceAlongLineForPlateList | 7 args, nodes as arrays | yes | {"hand_total_base_moment_kNm": 1143.3333333333333, "hand_total_base_shear_kN": 980.0, "note": "base units (kip, in)"} |
| GetResultantForceAlongLineForPlateList | 10 args, nodes as arrays | yes | {"hand_total_base_moment_kNm": 1143.3333333333333, "hand_total_base_shear_kN": 980.0, "note": "base units (kip, in)"} |
| DeleteAllAnalysisCommands | DeleteAllAnalysisCommands() | yes | [] |
| PerformAnalysis | PerformAnalysis(0) | yes | [] / file: ["PERFORM ANALYSIS"] |
| DeleteAllAnalysisCommands | DeleteAllAnalysisCommands() again | yes | [] |
| PerformPDeltaAnalysisEx | PerformPDeltaAnalysisEx(20, 0, 1, 0) | yes | [] / file: ["PDELTA 20 ANALYSIS"] |
| DeleteAllAnalysisCommands | DeleteAllAnalysisCommands() third | yes | [] |
| PerformBucklingAnalysisEx | PerformBucklingAnalysisEx(0, 10, 0) | yes | [] / file: ["PERFORM BUCKLING ANALYSIS MAXSTEP 10"] |
| CreateNewPrimaryLoadEx | (title, type 0) | yes | [] |
| AddRepeatLoad | arrays by value | yes | [] / file: ["LOAD 4 LOADTYPE Dead  TITLE PROBE REPEAT", "REPEAT LOAD", "1 1.2 2 1.6", "1 1.2 2 1.6", "1 1.2 2 1.0 3 1.6"] |
| GetMemberSteelDesignResults | (member, 10 outputs) | yes | {"output_file": {"ratio_report": 0.478, "clause": "Eq.H1-1b", "load_case": 102, "status": "PASS"}} |
| GetMemberDesignSectionName | (member) -> text | yes | [] |
| GetMemberDesignSectionName | (member, name out) | no | "STAADCallError: OpenSTAAD Output.GetMemberDesignSectionName failed: 0x8002000E (DISP_E_BADPARAMCOUNT - wrong number of arguments for this STAAD.Pro version)." |
| GetSteelDesignParameterBlockCount | () | yes | [] |
| IsMultipleMemberSteelDesignResultsAvailable | () | yes | [] |
| CreateDesignBrief | code 0 | yes | [0] / file: [] |
| CreateDesignBrief | code 1 | yes | [0] / file: [] |
| CreateDesignBrief | code 2 | yes | [0] / file: [] |
| CreateDesignBrief | code 3 | yes | [0] / file: [] |
| CreateDesignBrief | code 4 | yes | [0] / file: [] |
| CreateDesignBrief | code 5 | yes | [0] / file: [] |
| CreateDesignBrief | code 6 | yes | [0] / file: [] |
| CreateDesignBrief | code 7 | yes | [0] / file: [] |
| CreateDesignBrief | code 8 | yes | [0] / file: [] |
| CreateDesignBrief | code 9 | yes | [0] / file: [] |
| CreateDesignBrief | code 10 | yes | [0] / file: [] |
| CreateDesignBrief | code 11 | yes | [0] / file: [] |
| CreateDesignBrief | code 12 | yes | [0] / file: [] |
