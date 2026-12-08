# Live benchmarks

<!-- phase1 -->
## Phase 1 exit gate: two-bay portal frame

Run 2026-12-08 12:16 on phase1_20261208_121507.std. Hand values from the frame description in live_test/phase1_test.py (HE200B A = 78.1 cm2, IPE300 A = 53.8 cm2, 77.0 kN/m3).

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| DEAD FY at base 1 (node 1), kN | 3.6483 | 3.6483 | 0.000% | 1% | PASS |
| DEAD FY at base 2 (node 3), kN | 4.891 | 4.891 | 0.000% | 1% | PASS |
| DEAD FY at base 3 (node 5), kN | 3.6483 | 3.6483 | 0.000% | 1% | PASS |
| DEAD total FY, kN | 12.188 | 12.188 | 0.000% | 1% | PASS |
| LIVE FY at base 1 (node 1), kN | 30 | 30 | 0.000% | 1% | PASS |
| LIVE FY at base 2 (node 3), kN | 60 | 60 | 0.000% | 1% | PASS |
| LIVE FY at base 3 (node 5), kN | 30 | 30 | 0.000% | 1% | PASS |
| LIVE total FY, kN | 120 | 120 | 0.000% | 1% | PASS |
| WIND total FX, kN | -10 | -10 | 0.000% | 1% | PASS |
| WIND FX at base 1, kN | -3.3333 | -3.3496 | 0.487% | 1% | PASS |
| WIND |MZ| at base 1, kN-m | 13.333 | 13.398 | 0.487% | 1% | PASS |
| WIND FX at base 2, kN | -3.3333 | -3.3301 | 0.098% | 1% | PASS |
| WIND |MZ| at base 2, kN-m | 13.333 | 13.32 | 0.098% | 1% | PASS |
| WIND FX at base 3, kN | -3.3333 | -3.3203 | 0.390% | 1% | PASS |
| WIND |MZ| at base 3, kN-m | 13.333 | 13.281 | 0.390% | 1% | PASS |
| 1.4D FY at base 1, kN | 5.1076 | 5.1076 | 0.000% | 1% | PASS |
| 1.4D FY at base 2, kN | 6.8475 | 6.8475 | 0.000% | 1% | PASS |
| 1.4D FY at base 3, kN | 5.1076 | 5.1076 | 0.000% | 1% | PASS |
| 1.2D+1.6L FY at base 1, kN | 52.378 | 52.378 | 0.000% | 1% | PASS |
| 1.2D+1.6L FY at base 2, kN | 101.87 | 101.87 | 0.000% | 1% | PASS |
| 1.2D+1.6L FY at base 3, kN | 52.378 | 52.378 | 0.000% | 1% | PASS |
| 1.2D+1.0L+1.6W FY at base 1, kN | 34.378 | 34.378 | 0.000% | 1% | PASS |
| 1.2D+1.0L+1.6W FY at base 2, kN | 65.869 | 65.869 | 0.000% | 1% | PASS |
| 1.2D+1.0L+1.6W FY at base 3, kN | 34.378 | 34.378 | 0.000% | 1% | PASS |
| 1.2D+1.0L+1.6W total FX, kN | -16 | -16 | 0.000% | 1% | PASS |
<!-- /phase1 -->

<!-- phase2 -->
## Phase 2: tank and frame grid

Run 2026-12-08 12:18 on phase2_tank_20261208_121627.std and phase2_grid_20261208_121627.std. Plate-load equilibrium and a self-weight sum (HE200B 78.1 cm2, IPE300 53.8 cm2, 77 kN/m3).

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| Tank: 10 kN/m2 on the south wall, sum FZ (kN) | 1400 | 1400 | 0.000% | 0% | PASS |
| Tank: hydrostatic on the south wall, sum FZ (kN) | 2450 | 2450 | 0.000% | 0% | PASS |
| Grid: self-weight, sum FY (kN) | 59.374 | 59.374 | 0.000% | 0% | PASS |
<!-- /phase2 -->

<!-- phase3 -->
## Phase 3: review-grade results

Run 2026-12-08 12:25. Tank: cantilever wall M = gamma (H - y)^3 / 6 at plate centres. Frame: R1 pinned-pinned, w = 10 kN/m, L = 6 m, E 205 GPa, Iz 8356 cm4. Cantilever: 10 m HE200B, 10 elements, beam-theory frequencies and mode shape.

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| GATE Tank 0.25 m mesh: wall moment near the base, y = 0.125 m (kN-m/m) | 64.072 | 64.316 | 0.381% | 5% | PASS |
| GATE Tank 0.25 m mesh: wall moment mid-height (lower row), y = 1.625 m (kN-m/m) | 10.986 | 11.111 | 1.138% | 5% | PASS |
| GATE Tank 0.25 m mesh: wall moment mid-height (upper row), y = 1.875 m (kN-m/m) | 7.1517 | 7.2587 | 1.497% | 5% | PASS |
| Tank 0.5 m mesh: wall moment at y = 0.25 m (kN-m/m) | 57.214 | 58.208 | 1.738% | 5% | PASS |
| Tank 0.5 m mesh: wall moment at y = 1.75 m (kN-m/m) | 8.9323 | 9.458 | 5.885% | 5% | DEVIATION: 0.5 m mesh discretisation: 7 plates over the height; the same point on a 0.25 m mesh is within 2 % |
| Tank wall von Mises at y = 0.25 m (kN/m2) | 3495.8 | 3556.9 | 1.747% | 5% | PASS |
| Wall strip, 0.5 m mesh: moment at y = 0.25 m (kN-m/m) | 57.214 | 58.299 | 1.897% | 5% | PASS |
| Wall strip, 0.5 m mesh: moment at y = 1.75 m (kN-m/m) | 8.9323 | 9.523 | 6.613% | 5% | DEVIATION: 0.5 m mesh discretisation: 7 plates over the height; the same point on a 0.25 m mesh is within 2 % |
| Wall strip, 0.5 m mesh: total hydrostatic load |sum FZ| (kN) | 980 | 980 | 0.000% | 0% | PASS |
| Wall strip, 0.25 m mesh: moment at y = 0.125 m (kN-m/m) | 64.072 | 64.416 | 0.536% | 5% | PASS |
| Wall strip, 0.25 m mesh: moment at y = 1.625 m (kN-m/m) | 10.986 | 11.186 | 1.820% | 5% | PASS |
| Wall strip, 0.25 m mesh: total hydrostatic load |sum FZ| (kN) | 980 | 980 | 0.000% | 0% | PASS |
| GATE Frame R1 LIVE mid-span MZ (kN-m) | 45 | 45 | 0.000% | 1% | PASS |
| GATE Frame R1 LIVE mid-span deflection (mm) | 9.8513 | 9.7963 | 0.558% | 2% | PASS |
| Frame R1 LIVE envelope |MZ| (kN-m) | 45 | 45 | 0.000% | 1% | PASS |
| Frame R1 LIVE envelope |FY| (kN) | 30 | 30 | 0.000% | 1% | PASS |
| Frame rafters ULS envelope |MZ| (kN-m), 1.2D+1.6L governs | 74.237 | 74.237 | 0.001% | 1% | PASS |
| Cantilever f1, weak axis (Hz) | 1.4497 | 1.4427 | 0.486% | 2% | PASS |
| Cantilever f2, strong axis (Hz) | 2.4447 | 2.429 | 0.645% | 2% | PASS |
| Cantilever mode 1, mid-height / tip | 0.33952 | 0.33908 | 0.132% | 2% | PASS |
<!-- /phase3 -->

<!-- phase4 -->
## Phase 4: advanced analysis and steel design

Run 2026-12-08 12:28. Steel S275 (Fy 275 MPa), E 205 GPa. Code check AISC 360-16 LRFD. Cantilever and column: 10 m HE200B, 10 elements.

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| Rafter R1 1.2D+1.6L moment in the design output (kN-m) | 74.237 | 74.24 | 0.004% | 1% | PASS |
| Rafter R1 braced, AISC F2.1: Mu / (0.9 Fy Zx) | 0.47734 | 0.47766 | 0.066% | 1% | PASS |
| Cantilever linear tip deflection H L^3 / 3EI (m) | 0.14273 | 0.14308 | 0.246% | 1% | PASS |
| Cantilever P-Delta tip deflection, exact H/(kP)(tan kL - kL) (m) | 0.21759 | 0.21833 | 0.341% | 1% | PASS |
| Pinned column buckling factor, Euler pi^2 E Iy / L^2 / P | 4.0526 | 4.0469 | 0.141% | 1% | PASS |
| Modal via set_analysis_type: f1 weak axis (Hz) | 1.4497 | 1.4427 | 0.486% | 2% | PASS |
| Modal via set_analysis_type: f2 strong axis (Hz) | 2.4447 | 2.429 | 0.645% | 2% | PASS |
<!-- /phase4 -->

<!-- mcp_tool -->
## 0.6.0: the single staad tool over stdio

Run 2026-12-08 12:39. One-bay portal frame 6 x 4 m, HE200B columns, IPE300 beam, S275 (77.0 kN/m3), built and checked through the staad tool only.

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| Tool gate: DEAD sum FY = self-weight (kN) | 7.2965 | 7.2965 | 0.000% | 1% | PASS |
| Tool gate: LIVE sum FY = 10 kN/m x 6 m (kN) | 60 | 60 | 0.000% | 0% | PASS |
<!-- /mcp_tool -->

<!-- phase3b -->
## Phase 3B: results through the full API

Run 2026-12-08 12:28. Wall strip 16 x 3.5 m, 0.25 m mesh, fixed base, hydrostatic gamma 10 kN/m3; Phase 1 frame rafter R1.

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| static_check: applied |FZ| = gamma H^2 / 2 x L (kN) | 980 | 980 | 0.000% | 0% | PASS |
| GATE Wall strip base line: total moment (kN-m) | 1143.3 | 1143.3 | 0.000% | 1% | PASS |
| GATE Wall strip base line: total shear (kN) | 980 | 980 | 0.000% | 1% | PASS |
| Wall strip base line length (m) | 16 | 16 | 0.000% | 0% | PASS |
| Wall strip base line: moment per metre (kN-m/m) | 71.458 | 71.458 | 0.000% | 1% | PASS |
| GATE Wall strip: plate nodal moment at a mid base node (kN-m) | 17.865 | 17.884 | 0.111% | 2% | PASS |
| Wall strip: support reaction MX at that node (kN-m) | 17.865 | 17.884 | 0.111% | 2% | PASS |
| GATE Frame R1 LIVE section displacement at mid-span (mm) | 9.8513 | 9.7963 | 0.558% | 2% | PASS |
<!-- /phase3b -->

<!-- phase4b -->
## Phase 4B: analysis and design through the API

Run 2026-12-08 12:29. Phase 1 frame copies.

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| GATE REPEAT LOAD 1.2D+1.6L sum FY = LOAD COMB sum FY (kN) | 210.21 | 210.21 | 0.000% | 0% | PASS |
<!-- /phase4b -->

<!-- phase5 -->
## Phase 5: command fallback, pictures and reports

Run 2026-12-08 12:30. 10 m column RECT 0.5 x 0.5, fixed base, open-structure wind through apply_std_commands.

| Check | Hand | STAAD.Pro | Difference | Tolerance | Result |
|---|---|---|---|---|---|
| GATE Open-structure wind: base shear (kN) | 10 | 10 | 0.000% | 1% | PASS |
| GATE Open-structure wind: base moment (kN-m) | 50 | 50 | 0.000% | 1% | PASS |
| GATE Replaced wind definition: base shear (kN) | 15 | 15 | 0.000% | 1% | PASS |
<!-- /phase5 -->
