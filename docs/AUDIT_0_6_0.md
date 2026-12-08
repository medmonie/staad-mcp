# STAAD.Pro MCP server 0.6.0: code audit

Date: 7 December 2026. Scope: `server\` (11 modules, about 9,600 lines), `tests\`, `package\`, `tools\`, the build and publish scripts.
Patch: `staad-mcp-0.6.0-audit-fixes.patch` (5 files, +562 / -163, 22 new regression tests).

## 1. Executive summary

**Verdict: not ready to release as it stands; ready after the patch plus one live run on STAAD.Pro.**
The protocol layer is sound. The blockers are in the safety guarantees the README promises (dry run, reads that do not write, controlled input-file edits), each of which could be broken in a way I reproduced.

Top blockers:

| # | Severity | Defect | Status |
|---|---|---|---|
| C1 | Critical | A `dry_run` call became a real edit when the client disconnected while it was running | Fixed in patch |
| H1 | High | Read actions `get_analysis_setup` and `get_design_settings` saved the model to disk | Fixed in patch |
| H2 | High | A failed input-file write left a truncated `.std` and a closed model, with no rollback | Fixed in patch |
| H3 | High | Long calls outlive client timeouts, cancellation is ignored, and a retry duplicates plates and loads | Open: design decision needed |

What is compliant (checked over stdio against the pinned `mcp==1.30.0`): handshake order and state machine, version negotiation (2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25 echoed; unknown version answered with 2025-11-25), capabilities (tools only), JSON-RPC error codes (-32700, -32600, -32601, -32602), `isError: true` on tool errors, batches accepted only for 2025-03-26, nothing but protocol frames on stdout (fd 1 is redirected to stderr before any import), clean exit on end of input, bounded frames and a rate limit.

## 2. Method, inputs and tools

- **Reading:** every file in `server\` in full; `tests\conftest.py`, `tests\fake_openstaad.py` (structure), `package\*.bat`, `tools\*.py`, the root `.bat` files, `requirements.*`, `CHANGELOG.md`, the project README.
- **Static checks:** `pyflakes`, `vulture`.
- **Offline suite:** `pytest tests` on Python 3.13 (Linux), with `mcp 1.30.0`, `pydantic 2.14.4`, `anyio 4.16.0`, `pandas 3.1.2`: 99 passed before the patch, 121 after.
- **Reproductions:** each confirmed defect was reproduced against `FakeStaad`, through `actions.execute` or through `server.py` over real stdio pipes. 20 of the 22 new tests fail on the original code; the other two are "still works" checks.
- **Specification:** MCP revisions 2024-11-05 to 2025-11-25 (lifecycle, cancellation, tools, stdio transport), JSON-RPC 2.0.

**Not verified, and why:**

- Nothing was run against a live STAAD.Pro. Findings that depend on what STAAD.Pro or OpenSTAAD does are marked "depends on STAAD.Pro".
- Windows-only code was read, not run: `ComMarshal`, `windows_lock.exclusive`, the `SetStdHandle` block, the PyInstaller exe, `install.bat`.
- `live_test\*.py`, `_old_layout\` and `docs\ACTIONS.md` were not audited.
- The tool-call timeout of Claude Desktop or Codex is not in the code; H3 does not depend on its value.

## 3. Findings: confirmed bugs and spec issues

Line numbers refer to the files as they were before the patch.

### Critical

**C1. A dry run can turn into a real edit**
- *Category and location:* shared mutable state across threads. `actions.py` `execute` L383-387; read in `staad_bridge.py` `_call` L1338.
- *What is wrong:* `bridge.dry_run` was set and cleared by the asyncio task, while the operation runs on the COM thread. When the task is cancelled (the client closes the pipe; the SDK cancels the handler), the `finally` clears the flag while the COM job is still working, and its next `_call` is a real write. Reproduced over stdio: `create_nodes` with `dry_run: true`, pipe closed during validation, log shows `AddNode dry_run=False`.
- *Fix (in patch):* the flag travels with the job. `actions.execute` sets a `ContextVar` (`tools_impl.DRY_RUN`); `_staad` passes it to `STAADBridge.submit(..., _dry_run=...)`, which sets and clears `self.dry_run` on the COM thread around the operation.

### High

**H1. Read actions save the model**
- *Location:* `staad_bridge.py` `get_analysis_setup` L5185 (`self._save_active()`), reached from the read actions `get_analysis_setup` and `get_design_settings` (`actions.py` L165) and from `run_design` (L181).
- *What is wrong:* a read calls `Root.SaveModel(1)`, so unsaved changes in STAAD.Pro are committed to disk without anyone asking. This contradicts the tool description ("READ ACTIONS never change the model") and the README guardrail "Edits are not saved automatically". Side effect: `run_design(save_before_run=false)` saved anyway.
- *Fix (in patch):* `get_analysis_setup(save_first=False)` reads the file as last saved and says so in a new `source` field; `run_design` passes `save_first=save_before_run`.

**H2. A failed input-file write corrupts the model file and leaves the model closed**
- *Location:* `staad_bridge.py` `_write_std` L5036-5039 (`open(path, "wb")`), `_reopen_model` L5056, `_edit_std` L5150.
- *What is wrong:* the write truncates the `.std` in place. Only `PermissionError` was handled. Any other `OSError` (disk full, share lost) escaped as `internal_error` after the model had been closed. Reproduced with an injected `ENOSPC`: file 12 bytes long, model closed, `.mcp.bak` present but not restored.
- *Fix (in patch):* write a sibling `.mcp.tmp`, `fsync`, `os.replace`; `_reopen_model` always reopens the model before raising; `_edit_std` reports "was not made ... The model is open and unchanged". The `"did not reopen" in problem` string test is replaced by the error code `reload_blocked`.

**H3. Long calls, ignored cancellation and no idempotency: a retry duplicates edits**
- *Location:* `server.py` `may_cancel` L54-60; `actions.py` `execute`; `staad_bridge.py` `create_plates` L4121, `_add_plate` L4229, `assign_load` L2421, `_wait_for_analysis` L3349.
- *What is wrong:* ignoring a cancellation for work that cannot be stopped is allowed by the spec, and the server does it correctly. The gap is what follows. The client has given up, the edit completes anyway, and its result is discarded. When the assistant repeats the call, `create_plates` creates a second set of plates on the same nodes (`create_members` skips existing pairs; plates have no such check), and `assign_point_or_member_load` applies the load a second time. Both are silent and both change the structural result. Reproduced on the fake: the same region sent twice gives 8 plates on 9 nodes; whether STAAD.Pro's `AddPlate` refuses a duplicate depends on STAAD.Pro, and the server does not check. The README gives about ten minutes for a 10,496-plate tank and up to 3,600 s for an analysis; no progress notification is ever sent.
- *Fix (not in patch, needs your decision):*
  1. Duplicate check in `create_plates` (set of `frozenset(incidence)` built from `GetPlateIncidence`), reported as `skipped`, like `create_members`.
  2. Progress notifications from `run_tool` while a call runs, when the request carries `_meta.progressToken` (`ctx.report_progress`); the spec lets a client reset its timeout on progress.
  3. For loads, a caller-supplied `request_key` remembered per model for the session, so a repeat answers with the first outcome.

### Medium

**M1. `dry_run` reported "every check passed" for calls that then fail; refused calls left artefacts**
- *Location:* `assign_load` L2472-2574 (load case created at L2473, shape checks after `SetLoadActive` at L2488); `create_members` L3866 (section property created before the pairs are checked at L3869-3880); `create_plates` L4181-4187 (plate *i* is added before row *i+1* is checked).
- *What is wrong:* reproduced. `assign_point_or_member_load(direction="NOPE", dry_run=true)` answered `checks_passed: true`; the real call answered `invalid_input`. With `create_load_case_if_missing` a refused call left a new load case; a refused `create_members` left a section property.
- *Fix (in patch):* `_load_plan()` validates the load shape with no COM call and runs first; pairs are checked before the section is resolved; all incidences are checked before the first `AddPlate`.

**M2. Stack traces in tool answers**
- *Location:* `staad_bridge.py` `ComWorker._run` L731-737 (`details={"traceback": ...}`).
- *What is wrong:* file paths and source lines went to the client. Fix (in patch): traceback to stderr only.

**M3. Nested inputs not validated: `internal_error` instead of `invalid_input`**
- *Location:* `create_plates` regions L4134-4158 (`int(d)`, `float(size)`, `len(div)`), `_points` L3717.
- *What is wrong:* `regions`, `terms` and `parameters` are typed `list[dict[str, Any]]`, so the strict Pydantic model does not look inside them. Fix (in patch) for regions and points. Recommended: typed sub-models (`Region`, `CombinationTerm`, `DesignParameter`), so `help` also shows their fields.

**M4. No guard against editing while an analysis runs**
- *Location:* `run_analysis(wait_for_completion=false)` returns `started` and releases the lock; `_guard_results` L1520, `_edit_std` L5090.
- *What is wrong:* the next edit goes straight to OpenSTAAD. What STAAD.Pro then does depends on STAAD.Pro. Fix (in patch): `_refuse_while_analyzing()` (`Root.IsAnalyzing`) in `_guard_results`, `_edit_std` and `run_analysis`; error code `analysis_running`.

**M5. Group names are normalised three different ways**
- *Location:* `_create_group` L3913-3914 (sanitise, upper, 24 characters), `manage_groups` L4510 and `_plate_set` L4074 (upper only), `define_steel_design.member_list` L5342 (a name starting with `_` is not upper-cased).
- *What is wrong:* reproduced. `set_group("wall north")` creates `_WALL_NORTH`; a second `set_group("wall north")` passes the "already exists" check; `get_groups("wall north")` answers "does not exist". Fix (in patch): one `_group_label()` for all four.

**M6. Titles and job information reach the `.std` unchecked**
- *Location:* `define_load_case` L3183, `define_combination` L3235, `assign_load` L2474, `new_model` L2890.
- *What is wrong:* a title containing a line break is passed to OpenSTAAD, which writes it into the command file; a second line would be read as an input command. Whether OpenSTAAD strips it depends on STAAD.Pro. Fix (in patch): `_one_line()` refuses control characters.

**M7. Shutdown cuts a write off after 5 s**
- *Location:* `ComWorker.stop` L755 (`timeout=5.0`), `server.py` `main` L171-174.
- *What is wrong:* reproduced. Pipe closed during an edit: the process exits after 5 s, `SetSilentMode(1)` is never undone and the input units stay pinned to base units. Fix (in patch): wait `STAAD_MCP_SHUTDOWN_WAIT` seconds (default 30) for the job in progress. A client that kills the process cannot be covered; consider resetting silent mode at the first attach of the next session.

**M8. The busy fallback repeats a load call**
- *Location:* `_add_load` L2416.
- *What is wrong:* any `STAADCallError`, including "STAAD.Pro is busy" after six retries, falls back to the per-entity form. The array call may already have been started, so the load can be applied twice. Fix (in patch): `STAADBusyError` is re-raised; only a signature mismatch falls back.

**M9. One blocked COM call blocks the server for good**
- *Location:* `_call` L1334; `actions.py` busy answer L361-367.
- *What is wrong:* there is no timeout on a COM call. A modal dialog in STAAD.Pro holds the single COM thread; later calls answer `busy` after 120 s, and the blocked call never returns. The README documents this. Recommended: a message filter (`IMessageFilter`) or a watchdog that reports which call is blocked in `get_model_status` without touching COM.

**M10. Protocol ceiling: 2025-11-25**
- *Location:* `requirements.txt` (`mcp==1.30.0`); `stdio_transport.py` L176-180.
- *What is wrong:* nothing against the revisions implemented. The 2026-07-28 revision removes the `initialize` handshake and `ping`; a client that speaks only that revision is refused with "Invalid request for the current initialization state". Depends on the client. README section 11 says `server.py` imports `FastMCP` or `MCPServer`, whichever exists; it imports only `FastMCP` (L39).

**M11. `.ANL` is read whole, with no size limit, up to three times per call**
- *Location:* `_anl_messages` L3288, `_anl_text` L5470, `analysis_log` L5574. `safety.check_input_file` (64 MiB limit) exists and is never called.
- *Fix:* one bounded, line-by-line reader shared by the three.

**M12. File paths are not restricted**
- *Location:* `open_model` L1748, `new_model` L2823, `save_model` L1867.
- *What is wrong:* any path is accepted, including UNC (`\\host\share\x.std`). `os.path.isfile` on a UNC path makes Windows authenticate to the named host, which a prompt injected through a document could exploit. Recommended: refuse UNC and device paths unless `STAAD_MCP_ALLOW_UNC=1`; optional `STAAD_MCP_ALLOWED_ROOTS`.

### Low

| # | Location | Defect | Fix |
|---|---|---|---|
| L1 | `actions.py` L388 | `except ValueError` reported any `ValueError` under the lock as `busy` | In patch: `windows_lock.LockBusy` |
| L2 | `server.py` L124 | `staad_read` has `readOnlyHint=False`, so a client cannot auto-allow it, which is the purpose of `STAAD_MCP_SPLIT` | Move `snapshot_model` to the edit tool, then set `readOnlyHint=True` |
| L3 | `server.py` L131; `tools_impl.py` L62-115 | No `instructions` in the `initialize` result; `SERVER_INSTRUCTIONS` is unused and out of date (old parameter names, CSV "next to the model") | Pass a short, current text or delete it |
| L4 | `tools_impl.py` L891 | `export_csv` help named the wrong folder | In patch |
| L5 | `actions.py` L363; README section 3 | README lists a `busy` status; the code answers `status: error`, `code: busy` | Align one of them |
| L6 | `staad_bridge.py` L5679 | `summary_tool` is true for 4 of the 9 types `get_analysis_summary` takes | Derive it from `_SUMMARISERS` |
| L7 | `staad_bridge.py` L5130 | `.mcp.bak` holds one generation; the second edit overwrites the first backup | Time-stamp it or use the snapshot folder |
| L8 | `actions.py` L361, L370 | Busy timing uses `time.time()` | `time.monotonic()` |
| L9 | `staad_bridge.py` L3162 | Beta-angle read-back accepts the value in degrees or in radians | Establish the unit once in the live test, then check one |
| L10 | `staad_bridge.py` L3246 and similar | `isinstance(x, (int, float))` accepts `true`; `factor: true` is stored as 1.0 | Exclude `bool` |
| L11 | `safety.py` L190, L138; `actions.py` L396 | Change log is written and rotated outside the cross-process mutex (`install.bat` configures two clients) | Log inside the `exclusive` block |
| L12 | `requirements.txt` | `pydantic`, `pydantic_core`, `anyio` are imported directly but not listed; the lock carries `openpyxl`, `reportlab`, `pillow`, which nothing imports | List direct imports; prune the lock |
| L13 | `package\install.bat` | `Unblock-File` with `-ExecutionPolicy Bypass` on an unsigned exe; the first `*-mcp-server.exe` in the folder is run | Sign the exe; match the exact name |
| L14 | `server.py`, `stdio_transport.py` | Depends on SDK internals (`_mcp_server`, `request_handlers`, `model_fields["method"].default`) | Keep the pin; run the stdio gate on every SDK change |

## 4. Redundancies and clean-up (behaviour-preserving; none of it is in the patch)

**Duplicated logic**
- Three unit tables with different precision: `staad_bridge.py` L211-238, `std_file.py` L399-405, `anl_reader.py` L31-34 (kip = 4.4482216152605 in one, 4.4482216 in two).
- Two "is this an analysis command" patterns that differ: `staad_bridge._ANALYSIS_COMMAND` L1060 and `std_file._ANALYSIS` L37.
- `STAADBridge._compact` L3729 and `std_file.compact_ids` L327.
- `_node_set`, `_member_set`, `_plate_set`: the same existence check three times.
- The "send request, poll `GetSTAADFile` until the path matches" loop three times: `open_model`, `new_model`, `_reopen_model`; the `.std` path checks twice.
- `_simple_support` repeats the fixed/pinned branch of `assign_supports`; `create_beam_element` repeats `_material_name` and `_assign_section_and_material`; `_stored_load` repeats `_all_loads`.
- "params must be an object" is checked in `server.py` L85, `actions.py` L347 and by Pydantic.

**Repeated or dead parameters**
- The `confirm_invalidate_results` description is written out 12 times in `tools_impl.py` and taken from the `CONFIRM` alias (L1208) 8 times; `actions.py` replaces the description in every case.
- `std_file.carry_parameters(old_code)` is never used.
- `_NON_EDITING_PREFIXES` L363 contains `"Set Silent"`, which matches nothing.

**Dead code**
- `tools_impl._Registry`, the `@mcp.tool(annotations=...)` decorators, `READ_ONLY`, `MODIFIES_MODEL`: these annotations never reach MCP.
- `SERVER_INSTRUCTIONS`; `STAADBridge.call_openstaad` (no allowlist, used by tests only); `client_config.codex_lines`; `safety.check_input_file`; the `xlsx` and `json` branches of `safety.export_frame` with `literal_cells`.
- Unused imports: `json` (`server.py` L35), `UnitPreset` (`actions.py` L23), `nonlocal init_id` (`stdio_transport.py` L235).

**Structure**
- `staad_bridge.py` is 5,724 lines and holds COM marshalling, units, the worker thread, 38 operations, result collection and input-file orchestration. Suggested split: `com_marshal.py`, `units.py`, `worker.py`, `ops_model.py`, `ops_loads.py`, `ops_plates.py`, `results.py`, `std_edit.py`, with `STAADBridge` as a thin facade. The offline suite makes this safe to do in steps.

## 5. Patch

`staad-mcp-0.6.0-audit-fixes.patch` applies with `git apply` from the repository root.

| File | Change |
|---|---|
| `server\staad_bridge.py` | C1 (job-owned dry run), H1, H2, M1, M2, M3, M4, M5, M6, M7, M8 |
| `server\actions.py` | C1 (`DRY_RUN` context variable), H1 (`run_design`), L1 |
| `server\tools_impl.py` | C1 (`_staad`), L4 |
| `server\windows_lock.py` | L1 (`LockBusy`) |
| `tests\test_audit_fixes.py` | 22 regression tests |

Behaviour changes to expect:
- `get_analysis_setup` and `get_design_settings` now describe the file as last saved; design commands typed in STAAD.Pro and not saved are not shown until the model is saved.
- New error code `analysis_running`; new environment variable `STAAD_MCP_SHUTDOWN_WAIT`.
- Some invalid calls now fail earlier and with a different message (shape of a load before the node or member check).

**Before release:** run `live_test\run_all.bat` and `live_test\run_mcp_tool.bat` on STAAD.Pro 2025. The `IsAnalyzing` guard, the group-name rule and the atomic write are verified only against the fake.

## 6. Sources

- MCP specification, cancellation: https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation
- MCP specification, 2025-06-18 changelog (batching removed): https://modelcontextprotocol.io/specification/2025-06-18/changelog
- MCP specification, latest changelog (handshake removed): https://modelcontextprotocol.io/specification/latest/changelog
