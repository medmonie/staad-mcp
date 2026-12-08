# Second audit of 0.8.0 (Gemini, 8 December 2026): review and merge

Gemini audited a copy of 0.8.0 (`Staad MCP - Gemini`), changed 15 files there and added Gemini CLI and Google
Antigravity as clients. Its own log is `docs/AUDIT_LOG_2026-12-08.md` in that copy. This file records what was
taken into this repository, what was changed on the way in, and what was left out.

- **Base of the merge:** 0.8.0 with the first audit's patch applied in full
  (`docs/AUDIT_0_8_0.md`; its patch gave 211 tests). Eight of the findings Gemini fixed are ones
  that patch already fixes (H1 in part, M2, M4, M6, M7, L3, L4, L9); there the patch's version is kept and
  anything Gemini's version adds is merged into it.
- **Method:** every hunk of `diff -ru` between 0.8.0 and Gemini's copy was read against the code. Claims were
  reproduced on 0.8.0 (simulated OpenSTAAD, or the server over real stdio pipes) or checked against the MCP
  specification and the clients' documentation. Gemini's 19 tests were run against the merged code; of the 26
  tests kept or added here, 24 fail on 0.8.0 as released (one of them by never answering) and 2 are "still
  works" checks.
- **Result:** offline suite 237 passed (166 of 0.8.0, 45 of the first audit, 26 here: 18 of Gemini's kept, 1
  replaced by 2, 6 added). Python 3.13 on Linux, `mcp` 1.30.0.
- **Not verified:** nothing ran against STAAD.Pro, and nothing ran on Windows (the `.bat` files, the NTFS path
  rule, the client files of a real Gemini CLI or Antigravity install). Run `live_test\run_all.bat` and
  `live_test\run_mcp_tool.bat` before a release.

## Taken as written

| Change | Why it is right |
|---|---|
| `plate_forces` summary columns (MX, MY, MXY, QX, QY, NX, NY, NXY) | Confirmed: the summary looked for FX to MZ, which `plate_forces` does not have, so only MX and MY were ever reported. Twisting moment, shears and membrane forces were dropped without a note. Neither earlier audit saw it |
| Codex uninstall when `staad` is the only server | Reproduced on 0.8.0: `TOML round-trip validation failed`, entry left in `config.toml` |
| `member_deflections` summary: NaN span ratio | A member with no deflection has no ratio; pandas makes it NaN, NaN is true, `round(nan)` raises |
| Design results: API cap (`within_cap`) | Off by one: after the cap was reached, two of the three per-member API calls went on for every member |
| `_try` and `_api_form` re-raise `DryRunStop` | A dry run's stop is not a missing optional call or a refused argument form. No reachable path changes today (checked: every `_try` that writes) |
| `capture_view`: set-up inside the `try` | A view call that fails part-way now restores the scales and the diagrams it switched on |
| `set_design_settings`: `members` omitted keeps the current members when `command` changes | The parameter's description already says so; 0.8.0 widened CHECK CODE MEMB 1 TO 3 to SELECT ALL. `[]` now documented as "all" |
| `"params": null` accepted for methods without parameters | 0.8.0 dropped `notifications/initialized` with `params: null` and the session stayed in `negotiated` |
| Tool `inputSchema`: `params` as a plain optional object | Gemini's function calling validates schemas strictly; `anyOf` [object, null] with `default` and `title` beside it is a form clients built on it refuse. Claude and Codex are unaffected |
| `nan` / `inf` refused in number filters; deflection `limit` must be positive; `plate_line_resultants` on two nodes at one point; `_coincident_clusters` tolerance | Each could end in a division by zero or `int(nan)`, answered as `internal_error` |
| `call_api_read`: `size` must be a whole number, unknown keys refused | `int("abc")` ended the call as `internal_error` |
| Booleans refused as plate thickness, pressure, design values | `float(True)` is 1.0 |
| Log level and timeouts from the environment | Finishes L4 of the first audit for every setting |
| `get_analysis_summary` resolves the result type before choosing the summariser; `define_repeat_load` needs a title and terms; `set_job_info` text names `allow_unlock`; `_html_value` depth limit | Small and correct |
| Exports pruned once a day per folder | A server that runs for weeks never pruned after its first call |
| `list_available_results`: `mode_shapes` without modes | Same state as `modal_frequencies` |
| "The assistant" in the design note; `json` import removed; "A STAAD.Pro call" in a comment | Wording |
| `tests/fake_openstaad.py`: view scales per instance | Shared class attribute leaked between tests |

## Taken with changes

| Change | What was changed, and why |
|---|---|
| `;` in `apply_std_commands` lines | The finding is right and the first audit missed it: STAAD.Pro ends a command at `;`, so `WIND LOAD X 1 TYPE 1 ; INCLUDE ...` passed every check. Gemini split the lines for the `_NEVER` list only and made that list longer. Here every command on a line goes through the first audit's structural rule (`_refuse_top_level`) and, in a load case, through the item / data allowlist; the DEFINE line and the START / END CONCRETE DESIGN lines are covered too (Gemini's version left `END CONCRETE DESIGN ; FINISH` open) |
| Gemini CLI and Antigravity in `client_config.py` | Paths checked against the clients' documentation: `~/.gemini/settings.json` (`GEMINI_CLI_HOME`), `~/.gemini/config/mcp_config.json` (Antigravity 2.x), `~/.gemini/antigravity/mcp_config.json` (1.x). Changed: the 1.x file is written only if it exists or there is no 2.x config folder, because 2.x keeps other data in the `antigravity` folder and Gemini's rule created a file there that no client reads. Labels say "Antigravity", not "Gemini (Antigravity)" |
| `set_units` dry run | Gemini's version answered `analysis_running` also when the units asked for were already in force, which the real call does not refuse. The check now follows `STAADBridge.set_units` |
| `set_design_settings` saves after its refusals | Kept, through one guard shared with `_edit_std` instead of a second copy of the message (the first audit's clean-up list names hand-written copies of guards as the source of H2 and M4). This is the locked / analysing part of M8; a call refused by its own parameter checks still saves first |
| `export_report` | The first audit's version is kept (limits per entry, design table in the report's units). From Gemini: the `units` filter only for result types that take it (a `modal_frequencies` table was refused), and the design summary above the table. Not taken: checks for entries that are not objects (the strict parameter model already refuses them) |
| `direct_command` | The first audit's type check, plus Gemini's: finite, and whole numbers for the iteration counts |
| Batch members without a reply free their reserve | Kept, as one helper (`silent`) instead of five copies. Effect is small (at most 32 KiB of an 8 MiB frame) |
| `_local_path`: `:` after the drive letter | Kept, but not applied to device paths allowed by `STAAD_MCP_ALLOW_UNC=1` (`\\?\C:\...` has a colon) |
| `_env_float` / `_env_int` | The first audit's `_env_int` (logs the bad value) is kept; `_env_float` added in the same form |
| README, INSTALL.txt, install.bat, uninstall.bat | Rewritten for this repository (ASCII, the 2.x path first) |

## Already fixed by the first audit (its version kept)

Queued call answers `busy` (M7); atomic restore of the input file, and a failed restore reported as failed (M2);
`set_job_info` through `_guard_results` (M4); `summary_tool` for all 11 types (L9); `export_report` inside the
standard answer (M6).

## Not taken

| Change | Why not |
|---|---|
| Batches accepted for MCP 2024-11-05 | Wrong: the 2025-03-26 changelog lists JSON-RPC batching as added in that revision, and 2025-06-18 removes it. 2024-11-05 never had it. The test written for it is replaced by one that expects -32600 |
| `abandon_on_cancel=True` on the stdin reader ("shutdown deadlock fix") | Measured over real pipes, client stops reading and keeps stdin open: 0.8.0 and Gemini's copy both wait for stdin to close, then exit with code 1. anyio's worker thread is not a daemon thread, so the interpreter joins it at exit and abandoning it changes nothing |
| `await beat` after `beat.cancel()` | No late progress frame is possible without it: the cancellation is delivered before the heartbeat can send again. Catching `CancelledError` around the await can also swallow a cancellation of the request itself |
| Longer `_NEVER` list (DELETE, INACTIVE, SUPPORTS, CONSTANTS, MEMBER PROP, PARAM, CHECK CODE) | The structural rule of the first audit refuses all of these by word stem (so also `SUPP`, `CONS`), which a list of whole words does not |
| `_env_int(minimum=1)`; `min(max_rows, 500)` in the report | The first silently changes a value the user set; the second cuts a table without saying so. The report refuses an entry over 500 rows and lists it under "Not included" |

## Sources

- MCP 2025-03-26 changelog (batching added): https://modelcontextprotocol.io/specification/2025-03-26/changelog
- Gemini CLI, MCP servers and settings: https://www.geminicli.com/docs/tools/mcp-server ,
  https://www.geminicli.com/docs/cli/enterprise (`GEMINI_CLI_HOME`)
- Antigravity, MCP configuration: https://antigravity.google/docs/mcp
