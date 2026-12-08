# Roadmap

The detailed roadmap (phases, exit gates, results) is kept in the project's roadmap document.

| Phase | Scope | Status |
|---|---|---|
| 0 | API inventory on STAAD.Pro 2025 | done |
| 1 | Model from no file: nodes, members, supports, materials, loads, combinations | done, gate 57/57 |
| 2 | Plates, frame grids, geometry edits, groups | done, gate 35/35 |
| 3 | Result tables, envelopes, deflections, plate results, modal | done, gate 48/48 (0.25 m mesh) |
| 4 | P-Delta, buckling, modal setup; STAAD.Pro steel design, code switching | done, gate 41/41 |
| 0.6.0 | Port to the CSI / Revit / Civil 3D method: one tool, help, dry run, snapshots, change log, package | done, gate 27/27 |
| 0.6.1 | Code-audit fixes (C1, H1-H3, M1-M8, M12, L1-L5, L8, L10-L12) | done, all live gates pass |
| Next step | Functional probe of the new OpenSTAAD functions | done, two rounds (`docs/OPENSTAAD_2025_PROBE.md`) |
| 3B | Results through the full API: static check, member displacements, plate corner forces, cut-line resultants | done, gate 21/21 (line resultants summed from plate nodal forces) |
| 4B | Direct Analysis Method, API route for analysis commands, repeat loads by API, design results by API | done, gate 29/29; DAM FYLD comes from the material; design briefs mapped (1001-1067), route not built |
| 5 | Command fallback (read_input_file, apply_std_commands), set_job_info, capture_view, export_report | done, gate 24/24 (open-structure wind 0.000 %) |
| 0.8.1 | Fixes of the two code audits of 0.8.0 (8 Dec 2026); Gemini CLI and Antigravity as clients | offline 237 tests; full live regression 329/329 (8 Dec 2026); on GitHub |

Open from the audit: M9 (blocked COM call watchdog), M11 (bounded .ANL reader), per-call keys for loads (H3 item 3),
the section 4 clean-up. Open: whether EN 1993-1-1 checks need a national annex setting; concrete design; other STAAD.Pro versions.
