# STAAD.Pro MCP server 0.8.0: code audit

Date: 8 December 2026. Scope: `server\` (11 modules, 11,504 lines), the install, build and publish scripts, and the offline tests (run, not reviewed line by line), as they stand in `Desktop\Staad MCP`.
Patch: `staad-mcp-0.8.0-audit-fixes.patch` (6 files, +643 / -80, 45 new regression tests).
This follows the 0.6.0 audit (`claude/staad-mcp-audit-0.6.0.md`). Finding numbers below are new; items of that audit are written as "0.6.0 M9".

## 1. Executive summary

**Verdict: the protocol layer is ready; the release is not, until the patch is applied and the live gates are run again.**
No critical defect was found. Of the two blockers, H1 is in code added in 0.8.0; H2 is older, and the 0.6.0 audit missed it.

| # | Severity | Defect | Status |
|---|---|---|---|
| H1 | High | `apply_std_commands` does not hold its allowlist: a "wind definition" can carry `MEMBER PROPERTY`, `CONSTANTS`, `SUPPORTS`, releases and more into the input file | Fixed in patch |
| H2 | High | After an input-file edit, the next OpenSTAAD edit is not watched for STAAD.Pro's reload and the base units are not pinned again | Fixed in patch; the consequence depends on STAAD.Pro, one live check needed |
| M1 to M7 | Medium | Units left changed in a file without a `UNIT` line; a failed restore reported as a restore; a busy `REPEAT LOAD` tried twice; edits while an analysis runs; the API route leaving no analysis command; the report's design table in the wrong units; queued calls that wait for ever | Fixed in patch |
| M8 | Medium | A refused input-file edit still saves the model | Open, design note in section 3 |

What is compliant, checked over real stdio pipes against the pinned `mcp==1.30.0` (before and after the patch):

- Handshake and state machine: `tools/list` before `initialize` is refused (-32600); `ping` is answered before it; a second `initialize` is refused.
- Version negotiation: a request for 2026-07-28 is answered with 2025-11-25. Capabilities: tools only.
- JSON-RPC: -32700 parse error, -32601 unknown method, -32602 unknown tool; invalid action parameters come back as tool errors with `isError: true`, as the 2025-11-25 revision asks.
- Cancellation: a call still waiting is withdrawn; a call STAAD.Pro is working on ignores the cancellation and answers with its outcome, which the specification allows for a request that cannot be cancelled. The request id is free again afterwards.
- stdout carries protocol frames only (every line parsed as JSON; fd 1 is redirected to stderr before any import; logs go to stderr; `print` exists only in the `--configure-clients` mode). The process exits with code 0 at end of input.

## 2. Method, inputs and tools

- **Governing documents:** MCP specification, revisions 2025-11-25 (lifecycle, tools, cancellation, stdio) and 2026-07-28 (changelog, versioning and compatibility); JSON-RPC 2.0; the project's own guarantees in `README.md` sections 8 and 12, which the code is held to.
- **Input:** the files of `Desktop\Staad MCP` staged on 8 December 2026 at about 06:45 (`__version__ = "0.8.0"`). `staad_bridge.py` is 6,855 lines.
- **Reading:** in full: `server.py`, `stdio_transport.py`, `actions.py`, `catalog.py`, `safety.py`, `windows_lock.py`, `client_config.py`, `std_file.py`, `package\install.bat`, `package\uninstall.bat`, `tools\package.py`, `build_package.bat`, `publish_to_github.bat`. In `tools_impl.py` and `staad_bridge.py`: everything added in 0.7.0 and 0.8.0, the worker, the call path, the guards, the input-file edit path, open, save and run; the rest by targeted search.
- **Static checks:** `pyflakes 4.1.0`, `vulture 2.16`, and an AST pass that lists which bridge operations call the results guard and the analysis-running guard.
- **Offline suite:** `pytest 9.2.0` on Python 3.13.18 (Linux) with `mcp 1.30.0`, `pydantic 2.14.4`, `anyio 4.16.0`, `pandas 3.1.2`: 166 passed before the patch, 211 after.
- **Reproductions:** every finding marked "confirmed" was reproduced against `FakeStaad`, through `actions.execute`, through `std_file` directly, or through `server.py` over stdio pipes. Of the 45 new tests, 34 fail on 0.8.0 as released; the other 11 are "still works" checks.
- **Patch check:** `git apply` on a clean copy of the staged files, then the whole suite there: 211 passed.

**Not verified, and why:**

- Nothing was run against STAAD.Pro. Findings that depend on what STAAD.Pro or OpenSTAAD does say "depends on STAAD.Pro".
- Windows-only code was read, not run: `ComMarshal`, `windows_lock.exclusive`, the `SetStdHandle` block, the PyInstaller exe, the `.bat` files.
- `live_test\`, `_old_layout\`, `docs\ACTIONS.md`, `tools\gen_docs.py`, `tools\smoke_check.py`, `setup_server.bat` and `release_check.bat` were not audited. The parts of `staad_bridge.py` that existed in 0.6.1 were not read line by line again.
- STAAD command abbreviations: the fix for H1 refuses both the full and the abbreviated words, so it does not depend on which abbreviations STAAD.Pro accepts.

## 3. Findings: confirmed bugs and specification issues

Line numbers refer to the 0.8.0 files before the patch.

### Critical

None.

### High

**H1. `apply_std_commands` writes more than the blocks it names**
- *Category and location:* security and hardening, unvalidated input. `std_file.py` `add_definition` L876, `set_concrete_design` L961, `_NEVER` L813, `_refuse_never` L835; tool text `tools_impl.py` L1743-1750.
- *What is wrong:* only the first line of a definition is checked against an allowlist. Every later line is checked against a list of 14 refused commands, written as whole words. Anything else is written. Reproduced: `DEFINE WIND LOAD` followed by `MEMBER PROPERTY AMERICAN / 1 TO 6 TABLE ST W8X10` is accepted and written; so are `CONSTANTS / E 1000 ALL`, `SUPPORTS / 1 2 PINNED`, `MEMBER RELEASE`, `DELETE MEMBERS`, `INACTIVE MEMBERS`, `SOLID INCIDENCES`, `PARAMETER / CHECK CODE ALL`, and abbreviated or alternative spellings of refused commands (`PDEL 10 ANAL`, `LOADING 9`, `MEMB INCI`, `JOINT COOR`). The concrete design block has the same gap. The checks that follow do not catch it: section, stiffness, support type and release changes leave the entity counts unchanged, and the read-back confirms that the lines were kept. The tool description says "geometry, properties, load cases, analysis commands, FINISH and INCLUDE are refused". A second, smaller gap: a line may name a network path (`READ \\host\share\...` in a time-history definition), which the model-path rule of 0.6.0 M12 refuses elsewhere; whether STAAD.Pro then contacts the host depends on STAAD.Pro.
- *Fix (in patch):* a structural rule instead of a longer denylist. `_refuse_top_level()` refuses, inside a definition or the concrete design block, any line that starts another part of the input file (geometry, properties, constants, supports, member and element specifications, load cases, analysis, steel design, nested `DEFINE`), matched by word stem. Lines that belong inside these blocks still pass (`SELFWEIGHT`, `JOINT WEIGHT`, `MEMBER WEIGHT`, `MEMBER LOAD` in reference loads, `CHECK SOFT STORY`, `LOAD R1 ...`, `DESIGN BEAM ...`); six definition types and a concrete block are tested. Network paths are refused unless `STAAD_MCP_ALLOW_UNC=1`.

**H2. The edit that follows an input-file edit is not protected against STAAD.Pro's reload**
- *Category and location:* out-of-order state. `staad_bridge.py` `_results_available` L1635-1640, `_guard_results` L1653-1657; the watch it switches on is in `_call` L1470-1473 and `_base_units_pinned` L1616-1620.
- *What is wrong:* after `set_analysis_type`, `set_design_settings` or `apply_std_commands`, the server treats the results as stale and `_results_available()` answers False. `_guard_results` uses that answer for two different things: whether to ask for confirmation (correct: stale results need none) and whether STAAD.Pro is about to delete result files and reload the model (wrong: that depends on what STAAD.Pro holds, not on the server's marker file). So the next OpenSTAAD edit runs with `_discarding_results = False`: no wait for the reload, and no re-pin of the base units after it. README section 12 records what an unwatched reload does: a COM call inside it "can take STAAD.Pro down", and the reload "resets the input units to the file's `UNIT` command", after which the rest of that operation's numbers would be read in the file's units, not the base units they were converted to. Reproduced on the fake: `set_analysis_type`, STAAD.Pro still reporting results, then `define_load_case`: zero reload watches.
- *Depends on STAAD.Pro:* whether `AreResultsAvailable` is still true after the reload that ends an input-file edit. README section 8 implies it is (that is why the stale marker exists). One read-only live call settles it: on an analysed model, run `set_analysis_type`, then `call_api_read` with `object: "Output"`, `method: "AreResultsAvailable"`.
- *Fix (in patch):* `_results_held()` is what STAAD.Pro reports; `_results_available()` is that and not stale. `_guard_results` asks for confirmation on the second and switches the reload watch on from the first. If STAAD.Pro reports no results after such an edit, nothing changes.

### Medium

**M1. A `UNIT` line is left in force for the rest of the file**
- *Location:* `std_file.py` `_wrap_units` L849-850.
- *What is wrong:* when no `UNIT` line precedes the insertion point there is nothing to restore to, and the code writes the new `UNIT` line and stops. Reproduced: `add_definition(..., "UNIT FEET KIP")` on a file without a `UNIT` line leaves every later load (`5 6 UNI GY -10`) to be read in kip and feet. `set_direct_block` refuses in the same situation (L239-241). STAAD.Pro writes a `UNIT` line near the top of every file it saves, so this needs a hand-written file.
- *Fix (in patch):* refuse, with the reason.

**M2. A restore that failed is reported as a restore**
- *Location:* `staad_bridge.py` `_edit_std` L5737-5753.
- *What is wrong:* both restore branches end in `except ...: pass`, and the message that follows always says "The input file was restored from the backup". Reproduced with the backup copy refused (file in use): the `.std` still holds `PDELTA 20 ANALYSIS`, the answer says it was restored and tells the user to open it again. The restore itself is `shutil.copyfile` onto the model file, which truncates it in place (the write path was made atomic in 0.6.1, the restore path was not).
- *Fix (in patch):* `_restore_std()` copies beside the file and swaps it in; the answer says "could NOT be restored: it still holds the edit", with the backup path and what to do; `details.restored` is true or false.

**M3. A busy `REPEAT LOAD` call is tried again in another form (0.6.0 M8 again, in new code)**
- *Location:* `staad_bridge.py` `_api_form` L5477-5483, used by `define_repeat_load` L3484-3495.
- *What is wrong:* `_api_form` treats every `STAADError` as "this argument form was not accepted" and tries the next form. `STAADBusyError` is one of them, and a busy call may have been started. Reproduced: `AddRepeatLoad` busy by value (and on its retry), then sent by reference. The comment at L3485 states the assumption that breaks ("a form that raises wrote nothing"). Also: the load case is created before the server knows whether `AddRepeatLoad` exists, so a missing method leaves an empty case behind.
- *Fix (in patch):* `_api_form` re-raises `STAADBusyError`; `define_repeat_load` reports the case number and that it must be looked at; `_supports("Load", "AddRepeatLoad")` is checked before the case is created.

**M4. Four ways to change the model while an analysis runs**
- *Location:* `set_job_info` L6532 (its own results check, no `_refuse_while_analyzing`), `save_model` L1993, `_leave_current_model` L1851 (used by `open_model` and `new_model`), `get_analysis_setup(save_first=True)` L5773-5774 (reached from `run_design`).
- *What is wrong:* README section 8 says nothing changes the model while an analysis started with `wait_for_completion=false` is running. Reproduced with `IsAnalyzing` true: `set_job_info` writes; `open_or_save_model save` writes the file the engine is reading; `open` with `switch_without_saving` closes the model; `run_design` saves before `run_analysis` refuses. `set_job_info` also skips the reload watch, although its own text says STAAD.Pro treats the change as a model edit.
- *Fix (in patch):* `set_job_info` goes through `_guard_results` like every other edit; the other three call `_refuse_while_analyzing`.

**M5. `set_analysis_type(route='api')` can leave the model without an analysis command**
- *Location:* `staad_bridge.py` `_analysis_command_by_api` L6052-6064.
- *What is wrong:* `DeleteAllAnalysisCommands` succeeds, the `Perform*` call raises, and the error goes straight to the caller: no fallback, nothing restored. Reproduced: the answer is an error and the model has no analysis command. The fallback to the input-file route exists only for "STAAD.Pro wrote something else".
- *Fix (in patch):* a failed `Perform*` call returns `{"done": False, "reason": ...}`, so the input-file route writes the command. Tested: status ok, route `input_file`, one `PDELTA 20 ANALYSIS SMALLDELTA`.

**M6. `export_report`: wrong units in the design table, no limits on its nested entries, errors outside the envelope**
- *Location:* `tools_impl.py` L1865-1894, L1927-1930.
- *What is wrong:*
  1. The steel design table is fetched with `get_steel_design_results(view="table")` (L1883): forces and moments in kN and m whatever `units` the report states in its header, cut at 100 members with no note; when it is cut, an automatic CSV is written as a side effect.
  2. The entries of `tables` and `views` are `dict[str, Any]`, so the strict model does not look inside them, and the sibling actions are called as plain functions, so their own limits do not apply either. Reproduced: `max_rows: 100000` is accepted (the action's limit is 500); `filters: "abc"` and `max_rows: "many"` raise `TypeError` and `ValueError` out of `actions.execute`. Over stdio that arrives as the SDK's "Error executing tool staad: 'str' object is not a mapping", not as the server's error object.
- *Fix (in patch):* the design table is asked for in the report's units with `export_csv="never"`, and the report says when it is cut; table and view entries are checked against the limits of the action they call and listed under "Not included" when they fail; the body runs inside `_respond`.

**M7. A queued call waits without limit, then runs**
- *Location:* `actions.py` `execute` L367-375.
- *What is wrong:* the `busy` answer is given only to a call that arrives after the running action has passed its limit. A call that arrives earlier waits on the lock for as long as the running action takes. If that action is blocked by a dialog in STAAD.Pro for an hour, the queued call (an edit, perhaps) runs an hour later, when the client and the user have long moved on. A client that cancels on timeout withdraws it; one that does not, does not. Reproduced: the queued call never answers.
- *Fix (in patch):* the wait is bounded by the time the running action has left; then `busy`. **Behaviour change:** a queued call can now answer `busy` where it used to wait.

**M8. A refused input-file edit still saves the model**
- *Location:* `staad_bridge.py` `_edit_std` L5686 (`_save_active()`), before the transform and its checks at L5689-5693 and before the "nothing to change" return at L5699.
- *What is wrong:* `set_analysis_type`, `set_design_settings` and `apply_std_commands` save the model first and validate second. A call that is refused (unknown design parameter, a line off the allowlist, multi-stage file) has by then written the user's unsaved changes to disk. README section 8: "Edits are not saved automatically". Seen in the tests: the file ends in the fake's save mark after an `invalid_input` answer. A dry run does not save.
- *Fix (not in patch):* run the transform once on the file as last saved, for its checks only, before saving. The three transform closures append to `warnings` and `written` as they run, so they need a small change first (return these in `info`), or the warnings appear twice. Your decision whether the extra pass is wanted.

### Low

| # | Location | Defect | Fix |
|---|---|---|---|
| L1 | `staad_bridge.py` `capture_view` L6628-6671 | A read action (and `readOnlyHint: true` under `STAAD_MCP_SPLIT=1`) that leaves STAAD.Pro changed: the active load case is set and not put back (L6630), every diagram the user had on is switched off (L6632-6634), view direction and zoom change. Only the scales are restored and the diagrams it switched on are switched off again. The code comment says "leave the window as it was" | Read the active case first and restore it; record which diagrams were on. Depends on OpenSTAAD offering the getters (`GetActiveLoad`); probe first |
| L2 | `_reopen_model` L5610-5664 | The units chosen with `set_units` are re-applied after a reload only in `_wait_for_model_path` (L1299). The reload that ends an input-file edit does not, so the working units fall back to the file's `UNIT`. Answers still state their units. Depends on STAAD.Pro | Call `_reapply_chosen_units()` after the verification save in `_edit_std`, not before it (STAAD.Pro may write a `UNIT` line on save); check live |
| L3 | `std_file.py` `direct_command` L177 | `direct_options` values are not checked: `tau_tolerance: "abc"` answers `internal_error` | In patch: `invalid_input` |
| L4 | `staad_bridge.py` L1207-1210; 11 other `float(os.environ...)` sites; `tools_impl.py` L55 | A mistyped number in the client's `env` block (`STAAD_MCP_MAX_BATCH=5,000`) raises `ValueError` in `STAADBridge.__init__`, outside the error envelope, on every call. A wrong `STAAD_MCP_LOG_LEVEL` stops the server at import | In patch for the three in `__init__` (`_env_int`, logged, default used). Open for the rest |
| L5 | `build_package.bat` L15-19 | The tests run first, then `pip install -r requirements.lock` changes the libraries, then the exe is built: the build is not the tested set | In patch: lock first, then tests |
| L6 | `std_file.py` `_HEADS` L695-702, `blocks` L749, `_load_case_span` L911 | `SUPPORT DISPLACEMENT LOAD` and `NOTIONAL LOAD` inside a load case are taken as new blocks: `read_input_file(block="LOAD 3")` returns the case without them, and `add_to_load_case` inserts before them | In patch: `_CASE_BODY` |
| L7 | `staad_bridge.py` L5439 | `plate_line_resultants` divides by the full distance between the two nodes even when the plates given do not reach both ends | In patch: a "CHECK THE SCOPE" note. A refusal would be stricter |
| L8 | `staad_bridge.py` L5288 | `static_check`: with no applied force (a moment-only or temperature case) `residual_pct` is 100 x residual / 1.0, a number in base force units presented as per cent | Report `null` and say why |
| L9 | `staad_bridge.py` L6810 | 0.6.0 L6: `summary_tool` true for 4 of the 11 summarised types | In patch: one list, `SUMMARY_RESULT_TYPES` |
| L10 | `capture_view` L6613, `export_report` L1916 | `Documents\StaadMcp\views` and `reports` grow without limit; exports and snapshots have retention | A keep-count like `STAAD_MCP_KEEP_SNAPSHOTS` |
| L11 | `std_file.py` `_DATA_LINE` L816 | `add_to_load_case` accepts any line of the form "word number ..." as data (`E 1000 ALL`, `1 FIXED`). In a load case these are input errors, not edits, so the reload fails and the edit is undone, but through a STAAD.Pro dialog | Tighten per item type when the item syntax is settled |
| L12 | `README.md` section 13; section 10 | Section 13 still says wind and seismic definitions "wait for the Phase 5 command tools" and that concrete design is not covered. `STAAD_MCP_VIEW_SETTLE` and `STAAD_MCP_ANALYSIS_START_GRACE` are read by the code and not in the settings table | Update |
| L13 | `.gitignore`; `publish_to_github.bat` (`git add -A`) | `port_check_log.txt`, `port_check_pytest.txt`, `release_check_log.txt`, `release_check_pytest.txt`, `migrate_result.txt` and `Claude outputs\` are in the folder and not ignored, so the publish script commits them | Add them to `.gitignore` |

### Protocol position (was 0.6.0 M10)

- The current MCP revision is 2026-07-28. It removes the `initialize` handshake and `ping`, and requires `server/discover`. In its terms this server is a legacy server.
- Verified over stdio: `server/discover` sent first is answered at once with -32601. That is the answer the revision expects from a legacy server, so a client that supports both eras falls back to `initialize` and works. A client that speaks only 2026-07-28 cannot use this server. Which kind Claude Desktop and Codex are is outside the code.
- `mcp==1.30.0` is the newest 1.x release listed (1.x is the maintenance line); the current SDK is 2.3.0, and 2.x serves the 2026-07-28 revision and the earlier ones from one server. `server.py` and `stdio_transport.py` use SDK internals (`_mcp_server`, `request_handlers`, `model_fields["method"].default`), so the move to 2.x is a port, not a version bump. Keep the pin until then.
- SDK behaviour, not this code: a withdrawn request is answered with `{"error": {"code": 0, "message": "Request cancelled"}}`. The specification says the receiver should send no response for a cancelled request. `stdio_transport.py` handles the answer correctly (the id is released).
- By design, not a defect: the tool's `inputSchema` describes `params` as a free object. The real parameter schema of each action is served by `help` and enforced at run time, so a client cannot validate `params` before the call.

### Still open from the 0.6.0 audit

| # | State in 0.8.0 |
|---|---|
| H3 item 3 | Per-call keys for load calls: not added. `define_repeat_load` refuses a second case with the same title, which covers that action |
| M9 | No watchdog or message filter for a blocked COM call. M7 above bounds the queue behind it; the blocked call itself still never returns |
| M11 | `.ANL` read whole and unbounded: `_anl_messages` L3513, `_anl_text` L6243, `analysis_log` L6699 (which reads it twice) |
| L7 | One generation of `.mcp.bak` (L5707) |
| L9, L13, L14 | Beta-angle unit; `install.bat` unblocks and runs the first `*-mcp-server.exe`; SDK internals |

## 4. Redundancies and clean-up (behaviour-preserving; none of it is in the patch)

**Duplicated logic**
- The terms loop of `define_combination` (L3401-3411) and `define_repeat_load` (L3455-3466) is the same 11 lines.
- "Send the request, poll `GetSTAADFile` until the path matches" three times: `open_model` L1927, `new_model` L3017, `_reopen_model` L5642.
- The results check is written out by hand in `_edit_std` (L5678-5685) and `run_analysis` (L2851-2856) next to `_guard_results`. H2 and M4 both came from a hand-written copy of a guard drifting from the shared one.
- Still there from 0.6.0: three unit tables (`staad_bridge.py`, `std_file.py` L537-543, `anl_reader.py`); two "is this an analysis command" patterns that differ (`_ANALYSIS_COMMAND` L1167, `std_file._ANALYSIS` L37); `_compact` L3960 and `std_file.compact_ids` L465; `_node_set`, `_member_set`, `_plate_set`.
- After the patch `_NEVER` and `_TOP_LEVEL` overlap: fold `_NEVER` into one list per context.

**Repeated or dead parameters**
- `std_file.carry_parameters(old_code)` is never used (vulture, 100 %).
- `apply_std_commands`: the `isinstance(lines, str)` branch (L6465) cannot be reached through the action (`list[str]`, strict).
- `capture_view`: the `if self.dry_run` branch (L6610) cannot be reached; a read action takes no `dry_run`.
- "params must be an object" is checked in `server.py` L87, `actions.py` L353 and by Pydantic.

**Dead code**
- `tools_impl._Registry`, the `@mcp.tool(annotations=...)` decorators, `READ_ONLY`, `MODIFIES_MODEL`: these annotations never reach MCP.
- `STAADBridge.call_openstaad` (tests only), `_member_end_displacements` (L5505, replaced by `GetNodeDisplacements`), the `properties`, `load` and `support` accessors (L1409-1419).
- `client_config.codex_lines`; `safety.check_input_file`; `safety.literal_cells` and the `xlsx` and `json` branches of `export_frame` (only `csv` is used). The lock still carries `openpyxl` (named only in that unused `xlsx` branch), `reportlab` and `pillow` (named nowhere in `server\`).
- Unused imports (pyflakes): `json` in `server.py`; `UnitPreset` in `actions.py`; `RESULT_CATALOGUE`, `UNIT_PRESETS`, `__version__`, `preload_com` in `tools_impl.py`; `nonlocal init_id` in `stdio_transport.py` L235; `os`, `shutil`, `DATA` in `tests\test_phase4b.py`.

**Structure**
- `staad_bridge.py` grew from 5,724 to 6,855 lines. The split proposed in 0.6.0 stands (`com_marshal.py`, `units.py`, `worker.py`, operations by area, `results.py`, `std_edit.py`); the 211 offline tests make it safe to do in steps.
- `export_report` holds about 90 lines of HTML building inside the action module: move to `report.py`, leave the action as a call.
- Magic numbers worth a name: the ratio tolerance 0.0006 (three places), the 70-character job field, the 79-character line, the 4 open requests at 20 s.

## 5. Patch

`staad-mcp-0.8.0-audit-fixes.patch` applies with `git apply` from the repository root. `build_package.bat` has CRLF line ends and its hunk keeps them; if Git refuses that hunk, apply with `--ignore-whitespace` or move the `pip install` line above the `pytest` line by hand.

| File | Change |
|---|---|
| `server\std_file.py` | H1 (`_TOP_LEVEL`, `_refuse_top_level`, network paths), M1, L3, L6 |
| `server\staad_bridge.py` | H2 (`_results_held`, `_guard_results`), M2 (`_restore_std`), M3, M4, M5, L4 (`_env_int`), L7, L9 |
| `server\tools_impl.py` | M6 (`export_report`), L9 |
| `server\actions.py` | M7 (bounded wait in `execute`) |
| `build_package.bat` | L5 |
| `tests\test_audit_0_8_0.py` | 45 regression tests |

The two High fixes, as they read after the patch:

```python
# std_file.py: inside a definition or the concrete design block
def _refuse_top_level(lines: Sequence[str], inside: str) -> None:
    bad = [x.strip() for x in lines if _TOP_LEVEL.match(x)]
    if bad:
        raise StdEditError(f"These lines do not belong inside {inside}: {bad[:5]}. ...")

# staad_bridge.py: _guard_results
held = self._results_held()                       # what STAAD.Pro reports
available = held and not self._results_stale()    # what this server still reports
self._discarding_results = bool(held and (confirmed or not available))
if available and not confirmed:
    raise ConfirmationRequiredError(...)
```

Behaviour changes to expect:
- `apply_std_commands` refuses lines it used to write; the error names them and the block they were in.
- A queued call can answer `busy` (M7).
- `set_job_info`, `open_or_save_model` and `run_design` answer `analysis_running` while an analysis runs.
- On a model whose results are stale, the first OpenSTAAD edit waits up to `STAAD_MCP_RELOAD_WINDOW` seconds (2.5) for STAAD.Pro's reload, as it does on a model with current results. `set_job_info` on a model with results does the same.
- A failed input-file edit that could not be restored says so; `details.restored` is new.
- `export_report`: the design table is in the report's units; a bad table or view entry is listed under "Not included".

Not done by the patch: the version number, `CHANGELOG.md`, `README.md`, `docs\ACTIONS.md` (the tool text of `apply_std_commands` is unchanged, so the generated file is still correct).

**Before release:**
1. Apply the patch, run `pytest tests` (211 expected).
2. The H2 check from section 3, one read-only call.
3. `live_test\run_all.bat` and `live_test\run_mcp_tool.bat`. The Phase 5 gate writes a wind definition through `apply_std_commands`, and README lists the API route and REPEAT LOAD under the Phase 4B gate: these two gates exercise most of what the patch touches.
4. If Phase 5 refuses a line it used to write, send me the line: the stem list in `_TOP_LEVEL` is the one place where the fix can be too strict.

## 6. Sources

- MCP specification 2026-07-28, changelog: https://modelcontextprotocol.io/specification/2026-07-28/changelog
- MCP specification 2026-07-28, versioning and compatibility: https://modelcontextprotocol.io/specification/2026-07-28/basic/lifecycle
- MCP specification 2025-11-25, cancellation: https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation
- MCP specification 2025-11-25, changelog: https://modelcontextprotocol.io/specification/2025-11-25/changelog
- MCP Python SDK on PyPI (2.3.0 current, 1.30.0 maintenance line): https://pypi.org/project/mcp/
